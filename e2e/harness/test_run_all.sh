#!/usr/bin/env bash
# Fixture for `run_all.sh run`: the real orchestrator and report code over stub drivers and a stub
# server. A full run must hold every driver to its verdict, and must not start judging without the list.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMPROOT="$(mktemp -d)"; trap 'rm -rf "$TMPROOT"' EXIT
FAILED=0

unset E2E_REQUIRED_SCENARIOS E2E_REQUIRE_REAL
export E2E_SITE_PORT=1 HONUA_SERVER_IMAGE=stub

new_tree() { # name -> a copy of the harness whose drivers report everything they own
  TREE="$TMPROOT/$1"; export E2E_OUT="$TREE/out"
  mkdir -p "$TREE/harness/seed"
  cp "$HERE/run_all.sh" "$TREE/harness/"; cp -r "$HERE/lib" "$TREE/harness/"
  printf 'echo %s > "$E2E_OUT/boot.json"\n' "'{\"booted\":true}'" > "$TREE/harness/boot.sh"
  : > "$TREE/harness/seed/seed.sh"
  driver mcp S1-mcp-handshake S2-mcp-tool-catalog
  driver protocols S-protocol-parity
  driver gp S5-geoprocessing
  driver formats S8-format-coverage
  driver console S4-console-studio
  driver demos S9-demos-one
  echo 'DEMOS=(one)' >> "$TREE/drivers/demos/run.sh"
}

driver() { # name scenario...
  local run="$TREE/drivers/$1/run.sh"; shift
  mkdir -p "$(dirname "$run")"; : > "$run"
  for scenario in "$@"; do
    printf 'echo %s >> "$E2E_OUT/scenarios.jsonl"\n' \
      "'{\"scenario\":\"$scenario\",\"status\":\"pass\",\"why\":\"stub\",\"evidence\":null}'" >> "$run"
  done
}

expect() { # label expected-exit expected-text
  local rc=0 output; output="$(bash "$TREE/harness/run_all.sh" run 2>&1)" || rc=$?
  [ -f "$E2E_OUT/gate-report.json" ] && output+="$(jq -c . "$E2E_OUT/gate-report.json")"
  if [ "$rc" = "$2" ] && [[ "$output" == *"$3"* ]]; then echo "ok: $1"; return; fi
  echo "FAIL: $1 (exit $rc, expected $2 with '$3')" >&2; echo "$output" >&2; FAILED=1
}

new_tree complete
expect "a run in which every driver reports passes" 0 '"status":"pass"'

new_tree silent
driver gp
expect "a driver that exits 0 without its verdict fails the run" 1 "required scenario did not emit a verdict"

new_tree no-list
driver demos S9-demos-one
expect "a run without the list of required scenarios is not judged" 1 "no DEMOS list"

exit "$FAILED"
