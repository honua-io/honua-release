# clients-through-waf

Proves release-promise row `clients-through-waf`: on one installed Launch Stack, reached at its public
HTTPS origin (CDN and WAF in front), each customer client reads a freshly published layer with its own
default user agent, sees zero HTTP 403 responses, and counts exactly the fixture's features (the oracle).

Readers: `gdal` (`ogrinfo` on the `OAPIF:` collection), `pyqgis` (QGIS `oapif` provider, headless),
`python-requests`, `python-sdk` (pinned `honua-sdk` wheel), `node-js-sdk` (pinned `@honua/sdk-js`) and
`node-mcp` (pinned `@honua/mcp-server` proxy: `tools/list`, `honua_list_layers`, `honua_query_features`).
Pinned clients are installed byte-verified with the `installed-clients` helpers. The layer is published
and removed with the `e2e/live-round` admin helpers; the API key travels only in `X-API-Key`.

## Inputs
- `HONUA_GATE_STACK_URL`: the stack's https origin, no path.
- `HONUA_GATE_STACK_KEY`: an admin API key. Children get it by environment, never argv; it is redacted
  from every stored string.
- `--manifest platform-manifest.yaml`: client pins (`clientArtifacts`).
- `--out result.json`: where the result is written.

Host tools: `ogrinfo`, `/usr/bin/python3` with `qgis.core`, Node 22 with npm, pip.

```bash
python certification/clients-through-waf/clients_through_waf.py --manifest platform-manifest.yaml --out result.json
```

Exit 0 when the result was written after the readers ran (read the checks for the verdict); exit 1 when
inputs were missing or the fixture could not be published (the result is still written, all failed).

## Output (`honua.clients-through-waf-result/v1`)
```json
{"schema": "honua.clients-through-waf-result/v1", "stackOrigin": "https://...", "oracle": 7,
 "checks": {"total": 7, "failed": 0},
 "readers": [{"id": "gdal", "client": "GDAL 3.8.4", "userAgent": null, "forbidden403": 0,
              "featureCount": 7, "expectedCount": 7, "status": "pass", "detail": ""}],
 "cleanup": {"id": "cleanup", "status": "pass", "detail": "every created resource was removed"}}
```

Self-test (no network): `python -m pytest certification/clients-through-waf -q`.
