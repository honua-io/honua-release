#!/usr/bin/env bash
# Slice-1 orchestrator — the single entrypoint (humans + the release train both use it).
#
#   boot candidate stack -> seed deterministic contracts -> run every driver -> assemble gate-report.json
#
# Honesty (AGENTS.md): if the candidate server can't boot (unpullable image, or a container that
# exits before binding a port), that is a hard FAIL of this gate on EVERY trigger - a green check on
# a stack that never served a request is a lie, not an honest BLOCKED (honua-release#303).
# E2E_REQUIRE_REAL keeps its own, narrower meaning: it promotes SCENARIO-level BLOCKED/SKIPPED on a
# live stack to FAIL (nightly / real release cut). Static checks in `check` always run and can fail
# with no image.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
E2E_DIR="$(cd "$HERE/.." && pwd)"

export E2E_OUT="${E2E_OUT:-$E2E_DIR/out}"
export E2E_BASE="${E2E_BASE:-http://localhost:${E2E_SERVER_PORT:-8080}}"
export E2E_API_KEY="${E2E_API_KEY:-honua-console-dev-key}"
export E2E_COMPOSE_FILE="$HERE/compose.candidate.yml"
# S3 approves its governed publish proposals as a person does: a builtin password session over HTTPS
# (lib/human_approval.py). boot.sh adds the server's TLS endpoint (compose.https.yml) next to plain
# HTTP; every other driver keeps E2E_BASE.
export E2E_HTTPS="${E2E_HTTPS:-on}"
export E2E_TLS_DIR="${E2E_TLS_DIR:-${RUNNER_TEMP:-${TMPDIR:-/tmp}}/honua-e2e-tls}"
export E2E_HTTPS_BASE="${E2E_HTTPS_BASE:-https://localhost:${E2E_HTTPS_PORT:-8444}}"
# S9 serves a local copy of honua-site on its own origin and drives the demos against the candidate
# cross-origin (exactly as honua.io -> demo.honua.io is in production). The candidate has to allow
# that origin, and CORS is read at BOOT, so the port is chosen here — before boot.sh runs.
if [ -z "${E2E_SITE_PORT:-}" ]; then
  E2E_SITE_PORT="$(python3 -c 'import socket;s=socket.socket();s.bind(("127.0.0.1",0));print(s.getsockname()[1]);s.close()')"
fi
export E2E_SITE_PORT
export E2E_SITE_CORS_ORIGINS="${E2E_SITE_CORS_ORIGINS:-http://127.0.0.1:${E2E_SITE_PORT},http://localhost:${E2E_SITE_PORT}}"
# Resolve the pinned server image and immutable index digest for report evidence
# (READ-ONLY from the manifest; never edited).
resolve_pin() {
  [ -n "${HONUA_SERVER_IMAGE:-}" ] && { echo "$HONUA_SERVER_IMAGE"; return; }
  awk '
    $0 ~ /^  honua-server:/ {inblk=1; next}
    inblk && $0 ~ /^  [a-zA-Z]/ {exit}
    # Only the component own 4-space keys: nested blocks (composeExecutor) carry their own
    # image/digest, and the last match would otherwise boot the executor as the server.
    inblk && /^    image:/ {gsub(/"/,"",$2); image=$2}
    inblk && /^    digest:/ {gsub(/"/,"",$2); digest=$2}
    END {
      if (image != "") {
        if (digest != "" && image !~ /@sha256:/) print image "@" digest
        else print image
      }
    }
  ' \
    "$E2E_DIR/../platform-manifest.yaml" 2>/dev/null || true
}
export E2E_SERVER_IMAGE="$(resolve_pin)"; [ -z "$E2E_SERVER_IMAGE" ] && E2E_SERVER_IMAGE="ghcr.io/honua-io/honua-server:nightly-aot"
export HONUA_SERVER_IMAGE="$E2E_SERVER_IMAGE"
rm -rf "$E2E_OUT" 2>/dev/null || true; mkdir -p "$E2E_OUT"
# shellcheck source=lib/report.sh
source "$HERE/lib/report.sh"

# The local stack has one topology: the durable control plane on PostgreSQL.
export E2E_REPORT_TOPOLOGY=postgresql
DRIVERS=(mcp protocols gp formats console demos)
# A driver that exits 0 without a verdict on one of these fails the gate.
export E2E_REQUIRED_SCENARIOS="${E2E_REQUIRED_SCENARIOS:-S1-mcp-handshake,S2-mcp-tool-catalog,S-protocol-parity,S5-geoprocessing,S8-format-coverage,S4-console-studio,S9-demos-shim-security,S9-demos-two-protocols,S9-demos-esri-leaflet,S9-demos-geoprocessing,S9-demos-editing,S9-demos-analyst-workbench}"

cmd_check() {
  echo "== static checks =="
  docker compose -f "$HERE/compose.candidate.yml" config >/dev/null && echo "compose config: OK"
  # The product runs without the retired cache, so the candidate stack must not compose it: no cache
  # service, no dependency on one and no cache connection string on the server.
  # `|| exit 1`, not `&& echo`: a failed command on the left of && never trips set -e.
  docker compose -f "$HERE/compose.candidate.yml" config --format json \
    | jq -e '(.services | has("redis") | not)
             and (.services.server.depends_on | has("redis") | not)
             and (.services.server.depends_on | has("db"))
             and (.services.server.environment | has("ConnectionStrings__Redis") | not)
             and (.services.server.environment | has("ConnectionStrings__DefaultConnection"))' >/dev/null \
    || { echo "compose config: the candidate stack composes the retired cache" >&2; exit 1; }
  echo "compose config (cache-free): OK"
  # Drivers share one source address and the interop scenario sends revoked keys on purpose, so
  # the stack must exempt the container ranges from the failed-authentication lockout.
  docker compose -f "$HERE/compose.candidate.yml" config --format json \
    | jq -e '.services.server.environment as $e
             | [range(4) | $e["Authentication__FailedAttempts__ExemptNetworks__\(.)"]]
               == ["172.16.0.0/12", "127.0.0.0/8", "10.0.0.0/8", "192.168.0.0/16"]' >/dev/null \
    || { echo "compose config: the candidate stack must exempt the bridge network from the auth lockout" >&2; exit 1; }
  echo "compose config (auth lockout exemption): OK"
  # The HTTPS overlay adds TLS next to plain HTTP: 8080 stays published, redirection stays off.
  E2E_TLS_DIR=/nonexistent docker compose -f "$HERE/compose.candidate.yml" -f "$HERE/compose.https.yml" config --format json \
    | jq -e '(.services.server.ports | map(.target) | index(8080) != null and index(8443) != null)
             and (.services.server.environment.Security__DisableHttpsRedirection == "true")
             and (.services.server.environment.Kestrel__Endpoints__Https__Url == "https://+:8443")' >/dev/null \
    || { echo "compose config: the HTTPS overlay must add TLS next to plain HTTP" >&2; exit 1; }
  echo "compose config (https overlay): OK"
  bash -n "$HERE/boot.sh" "$HERE/run_all.sh" "$HERE/seed/seed.sh" "$HERE/lib/tls-cert.sh"
  for d in "${DRIVERS[@]}"; do bash -n "$E2E_DIR/drivers/$d/run.sh"; done
  python3 -m py_compile "$E2E_DIR/drivers/formats/formats.py"
  command -v node >/dev/null && node --check "$E2E_DIR/drivers/demos/drive.mjs" && echo "demos driver: parses"
  jq -e . "$E2E_DIR/drivers/mcp/expected-tools.json" >/dev/null && echo "mcp snapshot: valid"
  # The verdict logic is the gate. Fixture-test it here, in the static tier, so a regression that
  # would let a non-booting candidate go green fails on the PR that introduces it - with no images.
  bash "$HERE/test_report.sh"
  # S4 used to exit under set -e before emit_scenario, which left the gate green. This fixture
  # runs with no images: a refused realm render must be a failing scenario, and a stale project
  # must be removed before the port check.
  bash "$HERE/test_console_s4_driver.sh"
  # The human approval helper against a fake TLS server: a session approves and an API-key approval returns 403.
  python3 "$HERE/test_human_approval.py"
  echo "static checks: OK"
}

cmd_run() {
  export E2E_SERVER_BOOTED=false
  local booted=1
  if bash "$HERE/boot.sh" up; then
    booted=0; export E2E_SERVER_BOOTED=true
    echo "== seeding =="
    bash "$HERE/seed/seed.sh" || echo "::warning:: seed failed — data-dependent drivers will block/fail"
  else
    echo "::error:: candidate server did not boot — drivers will report BLOCKED and this gate FAILS (see boot.json)"
  fi

  for d in "${DRIVERS[@]}"; do
    echo "== driver: $d =="
    if ! bash "$E2E_DIR/drivers/$d/run.sh"; then
      echo "::error:: driver $d exited non-zero"
      jq -nc --arg s "S-driver-$d" --arg why "driver $d exited non-zero" \
        '{scenario:$s, status:"fail", why:$why, evidence:null}' >> "$E2E_OUT/scenarios.jsonl"
    fi
  done

  [ "$booted" = 0 ] && bash "$HERE/boot.sh" down || true

  echo "== assembling gate-report.json =="
  if assemble_report "$E2E_OUT"; then
    echo "== formatCoverage[] =="; jq -r '.formatCoverage[] | "  \(.format): read=\(.read) write=\(.write) roundtrip=\(.roundtrip)"' "$E2E_OUT/gate-report.json" || true
    cp "$E2E_OUT/gate-report.json" "$E2E_DIR/gate-report.json"
    exit 0
  else
    cp "$E2E_OUT/gate-report.json" "$E2E_DIR/gate-report.json"
    exit 1
  fi
}

case "${1:-run}" in
  check) cmd_check ;;
  run)   cmd_run ;;
  *) echo "usage: run_all.sh check|run" >&2; exit 2 ;;
esac
