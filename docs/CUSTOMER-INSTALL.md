# Customer installation artifact profile

`customer-install-manifest.json` records the published artifacts used by the
Windows PowerShell and Linux customer guides. The public site is required to copy
these bytes to <https://honua.io/data/customer-install-manifest.json>. Until that
URL publishes the file successfully, use the manifest in this repository; do not
represent the site copy as available.

This is an explicitly **pre-cut rehearsal** profile, not a signed release lock
or a change to `components.honua-server` / the certification ledger. The guide's
default server image is the one `platform-manifest.yaml` pins as
`components.honua-server` (`nightly-aot-4b5ae4f`, by digest), which contains the
licensing-disabled mode
([release issue #416](https://github.com/honua-io/honua-release/issues/416)) and the
compiled health probe the Compose example uses. The manifest's preserved rehearsal
record historically names `nightly-87966c3`
(`sha256:069f196bfa5c7201223d4d89868934242c4ace8805a6e48c122a88d84fa6eb1a`,
`linux/arm64`); that older image has no such probe.
The licensing-disabled runtime assertion has not been run against this profile,
so it does not claim candidate or clean-Windows qualification. Both Honua Python clients are pinned in `platform-manifest.yaml`; their wheel identities
and the MCP transport wheel come from the linked version-specific PyPI JSON.
Both Python source revisions are the commit in the PyPI publication certificate of
the pinned wheel. Alternative npm and NuGet pins are copied from the platform manifest;
they are not required by the Python journey and are not new compatibility claims.

Every artifact in this profile is public and requires no package-read credential:
GHCR, npm, PyPI, and the optional .NET client `Honua.Sdk` 2.2.0, which installs
anonymously from nuget.org (`dotnet add package Honua.Sdk --version 2.2.0`; no
GitHub Packages feed, PAT, or `nuget.config` source is needed; the preserved
historical pre-cut rehearsal record retains `Honua.Sdk` 1.10.4). Do not require
GitHub login for any journey.

## Start the pinned server

This quickstart requires Docker with the Compose plugin and Python 3. Save the
following file as `compose.yaml`. It uses the digest-pinned server and the
`supportingImages.postgres` database image from the customer manifest. When
checking a newer signed release lock, set `HONUA_SERVER_IMAGE` to that lock's
digest-pinned server image before starting.

Production 2026.1 qualification targets `linux/arm64` on AWS ECS Fargate (see
`customer-install-manifest.json` and `docs/2026.1-operating-envelope.md`). This
local Compose evaluation quickstart sets `platform: linux/amd64` so an arm64
host pulls that child and runs it under emulation; Compose emulation is
not a supported 2026.1 topology.

<!-- doc-run: file=compose.yaml -->
```yaml
services:
  db:
    image: pgrouting/pgrouting:17-3.5-3.7.3@sha256:5e6767abbd1fd9ead84c9988aa31bac71ca292ef8a1fc2e4a5ee2b613ac6a7bb
    environment:
      POSTGRES_USER: honua
      POSTGRES_PASSWORD: honua
      POSTGRES_DB: honua
    healthcheck:
      # Healthy once the final postmaster (PID 1) accepts TCP, after the image's socket-only init
      # server restarts, so the server's first migration cannot race that restart.
      test: ["CMD-SHELL", "test \"$$(head -n 1 /var/lib/postgresql/data/postmaster.pid 2>/dev/null)\" = \"1\" && pg_isready -h 127.0.0.1 -U honua -d honua"]
      interval: 3s
      timeout: 3s
      retries: 30

  honua:
    image: ${HONUA_SERVER_IMAGE:-ghcr.io/honua-io/honua-server@sha256:6b5ff661bed99fe461f5b2c25177c0eb2dbb7939517c0478154300f0f9063a7d}
    platform: linux/amd64
    depends_on:
      db:
        condition: service_healthy
    environment:
      ASPNETCORE_ENVIRONMENT: Development
      ConnectionStrings__DefaultConnection: Host=db;Port=5432;Database=honua;Username=honua;Password=honua
      HONUA_ADMIN_PASSWORD: ${HONUA_ADMIN_PASSWORD}
      Security__ConnectionEncryption__MasterKey: ${HONUA_MASTER_KEY}
      Licensing__Mode: Disabled
      HostValidation__AllowedHosts: "*"
      AllowedHosts: "*"
    ports:
      - "8080:8080"
    healthcheck:
      # The server image has no shell, wget or curl. Its compiled probe requests
      # GET /healthz/ready on port 8080 and fails unless the answer is 200.
      test: ["CMD", "/app/honua-healthcheck", "--ready"]
      interval: 5s
      timeout: 5s
      retries: 60
      start_period: 20s
```

Generate unique values for both required secrets, start the services, and wait
until both report healthy:

```sh
export HONUA_ADMIN_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
export HONUA_MASTER_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
docker compose up -d --wait
```

Confirm the running server still reports the release's disabled licensing mode.
It needs only the Python 3 used above, not `curl` or `jq`. Only an HTTP 200
whose body reports the mode counts:

```sh
python3 - <<'PY'
import os, re, urllib.request

request = urllib.request.Request("http://localhost:8080/api/v1/admin/license",
                                 headers={"X-API-Key": os.environ["HONUA_ADMIN_PASSWORD"]})
# Ignore proxy settings: the admin key goes only to this host.
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(request, timeout=10) as response:
    status, body = response.status, response.read().decode()
if status != 200 or not re.search(r'"mode"\s*:\s*"disabled"', body):
    raise SystemExit(f"licensing is not disabled: HTTP {status}")
print("licensing mode: disabled")
PY
```

Owner decision 19 preserves the current pre-cut rehearsal until the first certified
rc.3 mint. R25 separately permits advancing published platform client pins after
registry verification. The preserved customer file is not edited to follow those
advances. Its complete content and original client pins are bound by
[`rehearsal-binding.v1.json`](../certification/customer-install/rehearsal-binding.v1.json)
to immutable source `457dd382546c894cfa443dafed020ae98c3f768d`; the validator pins
that record's SHA-256 and source revision. The record was extracted from
`customer-install-manifest.json` and `platform-manifest.yaml` at that commit and
retains both source file digests. It grants no candidate or Windows qualification.

At mint, verify registry bytes and run
`python3 tools/validate_customer_install_manifest.py`. The required `validate` check
runs the same command: it validates the file against
`schemas/customer-install-manifest.v1.schema.json`, rejects qualification flags a
pre-cut rehearsal cannot claim, binds the rehearsal server image to its registry
manifest and never lets it half-match `components.honua-server`, and fails when
any Honua client version, wheel/package digest, filename, repository or source
commit differs from the applicable `clientArtifacts` binding. Only the exact
preserved pre-cut customer content may use the historical record. A missing,
altered, or wrongly sourced record fails closed; changed customer content and all
release-candidate profiles require current platform client pins. The CLI reports
when it used the preserved rehearsal rather than claiming current-candidate
equality. Published package verification and candidate qualification remain
independent release gates. Only a passing commit may be copied
unchanged into the site `data/` directory.
Record this repository's immutable commit and the file SHA-256 in the site's
publication record. Update the literal guide pins in the same delivery.

After the release cut, obtain the signed release lock, update the server and
compatible clients together, and run the complete install/import/publish/query,
diagnostics, restart/recreation and scoped-teardown journey on a **clean Windows
machine in the Windows licensed lane**. Link the rehearsal record on
[server #4300](https://github.com/honua-io/honua-server/issues/4300). That validation
is separate from this docs packet; leave #4300 open until it succeeds.
