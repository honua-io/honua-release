"""Prove forward-only vocabulary metadata views, history deduplication, and styles survive upgrade."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from compose_upgrade_credentials import Api, ProbeError, preservation_evidence, write_private
from compose_upgrade_maps import snapshot_hash, snapshot_hash_fields
from compose_upgrade_services import FeatureApi, publication, source_identity

CHECKS = (
    "vocabularySchemaInvariants",
    "noDuplicateVocabularyRows",
    "historyFunctionDeduplicatesAliases",
    "serviceLayerStyleUnchanged",
)
HASH_FIELDS = ("metadataSnapshotSha256", "styleSnapshotSha256")
REQUIRED_VIEWS = (
    "metadata_v2_objects_idx",
    "metadata_v2_layers_idx",
    "metadata_v2_object_storage_bindings_idx",
)
COUNT_PAIRS = (
    ("objects", "resources", "distinctObjects"),
    ("layers", "publications", "distinctLayers"),
    ("objectStorageBindings", "storageBindings", "distinctBindings"),
)
EXPECTED_DUAL_ALIAS_KINDS = ["graph", "publications", "resources"]
EXPECTED_HISTORY_ITEM_COUNT = 3
MAPLIBRE_STYLE_VERSION = 8
STYLE_CHANGE_SUMMARY = "forward-only vocabulary metadata probe"


def style_payload(layer_id: int) -> dict:
    source_id = f"layer-{layer_id}"
    return {
        "mapLibreStyle": {
            "version": MAPLIBRE_STYLE_VERSION,
            "sources": {
                source_id: {
                    "type": "vector",
                    "tiles": [f"/tiles/{layer_id}/{{z}}/{{x}}/{{y}}.mvt"],
                    "minzoom": 0,
                    "maxzoom": 22,
                }
            },
            "layers": [
                {
                    "id": f"{source_id}-circle",
                    "type": "circle",
                    "source": source_id,
                    "source-layer": "layer",
                    "paint": {"circle-color": "#2D69A5", "circle-radius": 4},
                }
            ],
        },
        "changedBy": "compose-upgrade-vocabulary",
        "changeSummary": STYLE_CHANGE_SUMMARY,
    }

DB_SNAPSHOT_SQL = """
SELECT json_build_object(
  'schemaVersions', json_build_object(
    'totalRows', (SELECT count(*) FROM public.schema_versions),
    'distinctScripts', (SELECT count(DISTINCT scriptname) FROM public.schema_versions),
    'hasVocabularyMigration', EXISTS (
      SELECT 1 FROM public.schema_versions
      WHERE scriptname LIKE '%186_ExpandMetadataV2Vocabulary.sql'
    )
  ),
  'views', json_build_object(
    'metadata_v2_objects_idx', to_regclass('honua.metadata_v2_objects_idx') IS NOT NULL,
    'metadata_v2_layers_idx', to_regclass('honua.metadata_v2_layers_idx') IS NOT NULL,
    'metadata_v2_object_storage_bindings_idx', to_regclass('honua.metadata_v2_object_storage_bindings_idx') IS NOT NULL
  ),
  'historyFunctionExists', EXISTS (
    SELECT 1
    FROM pg_proc p
    JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = 'honua' AND p.proname = 'metadata_v2_history_items'
  ),
  'counts', json_build_object(
    'objects', (SELECT count(*) FROM honua.metadata_v2_objects_idx),
    'resources', (SELECT count(*) FROM honua.metadata_v2_resources_idx),
    'distinctObjects', (SELECT count(*) FROM (SELECT DISTINCT environment, revision, object_id FROM honua.metadata_v2_objects_idx) t),
    'layers', (SELECT count(*) FROM honua.metadata_v2_layers_idx),
    'publications', (SELECT count(*) FROM honua.metadata_v2_publications_idx),
    'distinctLayers', (SELECT count(*) FROM (SELECT DISTINCT environment, revision, layer_id FROM honua.metadata_v2_layers_idx) t),
    'objectStorageBindings', (SELECT count(*) FROM honua.metadata_v2_object_storage_bindings_idx),
    'storageBindings', (SELECT count(*) FROM honua.metadata_v2_storage_bindings_idx),
    'distinctBindings', (SELECT count(*) FROM (SELECT DISTINCT environment, revision, storage_binding_id FROM honua.metadata_v2_object_storage_bindings_idx) t)
  ),
  'historyAliasCheck', (
    SELECT json_build_object(
      'canonicalOnlyCount', (
        SELECT count(*) FROM honua.metadata_v2_history_items(
          '{"metadata":{"id":"g"},"objects":[{"metadata":{"id":"obj-1"}}],"layers":[{"metadata":{"id":"lay-1"}}]}'::jsonb,
          'default'
        )
      ),
      'dualAliasCount', (
        SELECT count(*) FROM honua.metadata_v2_history_items(
          '{"metadata":{"id":"g"},"resources":[{"metadata":{"id":"obj-1"}}],"objects":[{"metadata":{"id":"obj-1"}}],"publications":[{"metadata":{"id":"lay-1"}}],"layers":[{"metadata":{"id":"lay-1"}}]}'::jsonb,
          'default'
        )
      ),
      'dualAliasKinds', COALESCE((
        SELECT json_agg(item_kind ORDER BY item_kind, item_id)
        FROM honua.metadata_v2_history_items(
          '{"metadata":{"id":"g"},"resources":[{"metadata":{"id":"obj-1"}}],"objects":[{"metadata":{"id":"obj-1"}}],"publications":[{"metadata":{"id":"lay-1"}}],"layers":[{"metadata":{"id":"lay-1"}}]}'::jsonb,
          'default'
        )
      ), '[]'::json)
    )
  )
)::text;
""".strip()


class AdminStyleApi(Api):
    def put(self, path: str, body: dict):
        request = Request(
            self.base + path,
            data=json.dumps(body).encode(),
            headers={"X-API-Key": self.key, "Content-Type": "application/json"},
            method="PUT",
        )
        try:
            with urlopen(request, timeout=30) as response:
                document = json.load(response)
        except HTTPError as error:
            raise ProbeError(f"admin style update rejected (HTTP {error.code})") from None
        except (URLError, TimeoutError, OSError, ValueError):
            raise ProbeError("admin style update failed or returned invalid JSON") from None
        return self.unwrap(document)

    def _parse_style(self, value) -> dict:
        if not isinstance(value, dict):
            raise ProbeError("layer style metadata response is invalid")
        version = value.get("styleVersion")
        if type(version) is not int or version <= 0 or not isinstance(value.get("mapLibreStyle"), dict):
            raise ProbeError("layer style metadata is missing mapLibreStyle or positive styleVersion")
        return {
            "mapLibreStyle": value["mapLibreStyle"],
            "styleVersion": version,
            "changeSummary": value.get("changeSummary"),
        }

    def put_style(self, layer_id: int, payload: dict) -> dict:
        return self._parse_style(self.put(f"/metadata/layers/{layer_id}/style", payload))

    def get_style(self, layer_id: int) -> dict:
        return self._parse_style(self.request(f"/metadata/layers/{layer_id}/style"))


@dataclass(frozen=True)
class ProbeApis:
    admin: AdminStyleApi
    feature: FeatureApi


def _positive_int(value, message: str) -> int:
    if type(value) is not int or value <= 0:
        raise ProbeError(message)
    return value


def _validate_schema_versions(snapshot: dict) -> None:
    versions = snapshot.get("schemaVersions")
    if not isinstance(versions, dict):
        raise ProbeError("schema_versions observation is missing")
    total = _positive_int(versions.get("totalRows"), "schema_versions row count is invalid")
    distinct = _positive_int(versions.get("distinctScripts"), "schema_versions distinct count is invalid")
    if total != distinct:
        raise ProbeError("duplicate script rows detected in public.schema_versions")
    if versions.get("hasVocabularyMigration") is not True:
        raise ProbeError("186_ExpandMetadataV2Vocabulary.sql is missing from public.schema_versions")


def _validate_views_and_history(snapshot: dict) -> None:
    views = snapshot.get("views")
    if not isinstance(views, dict) or any(views.get(name) is not True for name in REQUIRED_VIEWS):
        raise ProbeError("required canonical metadata_v2 vocabulary views are missing")
    if snapshot.get("historyFunctionExists") is not True:
        raise ProbeError("honua.metadata_v2_history_items function is missing")
    alias = snapshot.get("historyAliasCheck")
    if (not isinstance(alias, dict)
            or alias.get("canonicalOnlyCount") != EXPECTED_HISTORY_ITEM_COUNT
            or alias.get("dualAliasCount") != EXPECTED_HISTORY_ITEM_COUNT
            or alias.get("dualAliasKinds") != EXPECTED_DUAL_ALIAS_KINDS):
        raise ProbeError("metadata_v2_history_items failed canonical/legacy alias deduplication")


def validate_db_snapshot(snapshot: dict) -> dict[str, int]:
    if not isinstance(snapshot, dict):
        raise ProbeError("vocabulary metadata database snapshot is invalid")
    _validate_schema_versions(snapshot)
    _validate_views_and_history(snapshot)
    counts = snapshot.get("counts")
    if not isinstance(counts, dict):
        raise ProbeError("vocabulary metadata view counts are missing")
    summary: dict[str, int] = {}
    for canonical, legacy, distinct_key in COUNT_PAIRS:
        canonical_count = _positive_int(counts.get(canonical), f"{canonical} view count must be positive")
        legacy_count = _positive_int(counts.get(legacy), f"{legacy} table count must be positive")
        distinct_count = _positive_int(counts.get(distinct_key), f"{distinct_key} count must be positive")
        if canonical_count != legacy_count:
            raise ProbeError(f"canonical/legacy parity mismatch for {canonical} vs {legacy}")
        if canonical_count != distinct_count:
            raise ProbeError(f"duplicate rows detected in canonical vocabulary view {canonical}")
        summary[canonical] = canonical_count
    return summary


def seed(apis: ProbeApis, manifest: dict, db_snapshot: dict) -> dict:
    source = source_identity(manifest["slice1"]["e2e_src_fs"])
    layer_id = source["layerId"]
    payload = style_payload(layer_id)
    updated = apis.admin.put_style(layer_id, payload)
    style = apis.admin.get_style(layer_id)
    returned_doc = style["mapLibreStyle"]
    sources = returned_doc.get("sources")
    if (style != updated
            or returned_doc.get("version") != MAPLIBRE_STYLE_VERSION
            or returned_doc.get("layers") != payload["mapLibreStyle"]["layers"]
            or not isinstance(sources, dict) or f"layer-{layer_id}" not in sources
            or style.get("changeSummary") != STYLE_CHANGE_SUMMARY):
        raise ProbeError("seeded layer style readback does not match normalized MapLibre payload")
    metadata = publication(apis.feature, source)
    counts = validate_db_snapshot(db_snapshot)
    return {"source": source, "publication": metadata, "style": style, "counts": counts}


def verify(apis: ProbeApis, state: dict, db_snapshot: dict) -> dict:
    source = source_identity(state["source"])
    counts = validate_db_snapshot(db_snapshot)
    before_counts = state.get("counts")
    if not isinstance(before_counts, dict):
        raise ProbeError("seeded vocabulary baseline counts are missing")
    for key in ("objects", "layers", "objectStorageBindings"):
        if counts[key] < _positive_int(before_counts.get(key), f"baseline {key} count is invalid"):
            raise ProbeError(f"canonical vocabulary view {key} lost rows across the upgrade")
    metadata = publication(apis.feature, source)
    if metadata != state.get("publication"):
        raise ProbeError("published service or layer metadata changed across the upgrade")
    style = apis.admin.get_style(source["layerId"])
    if style != state.get("style"):
        raise ProbeError("layer style metadata changed across the upgrade")
    return {
        "schema": 1,
        "status": "pass",
        **source,
        "counts": counts,
        "checks": dict.fromkeys(CHECKS, True),
        "metadataSnapshotSha256": snapshot_hash(metadata),
        "styleSnapshotSha256": snapshot_hash(style),
    }


def vocabulary_fields(value: dict) -> dict:
    counts = value.get("counts")
    if not isinstance(counts, dict):
        raise ProbeError("vocabulary metadata counts are missing")
    normalized = {
        key: _positive_int(counts.get(key), f"vocabulary {key} count is invalid")
        for key in ("objects", "layers", "objectStorageBindings")
    }
    return {**source_identity(value), "counts": normalized, **snapshot_hash_fields(value, HASH_FIELDS)}


def vocabulary_evidence(pair: dict, observed: dict) -> dict:
    return preservation_evidence(pair, observed, {
        "key": "vocabulary", "checks": CHECKS, "fields": vocabulary_fields,
    })


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Verify vocabulary metadata views and styles across upgrade")
    parser.add_argument("mode", choices=("db-sql", "seed", "verify"))
    parser.add_argument("--state", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--db-snapshot", type=Path)
    parser.add_argument("--receipt", type=Path)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.mode == "db-sql":
        print(DB_SNAPSHOT_SQL)
        return 0
    if not args.state or not args.db_snapshot or not args.receipt:
        raise SystemExit("--state, --db-snapshot, and --receipt are required for seed and verify")
    result = {"schema": 1, "status": "fail", "why": "vocabulary metadata probe did not finish"}
    exit_code = 1
    args.receipt.write_text(json.dumps(result) + "\n")
    try:
        base, key = os.environ["E2E_BASE"], os.environ["E2E_API_KEY"]
        apis = ProbeApis(admin=AdminStyleApi(base, key), feature=FeatureApi(base, key))
        db_snapshot = json.loads(args.db_snapshot.read_text())
        if args.mode == "seed":
            state = seed(apis, json.loads(args.manifest.read_text()), db_snapshot)
            write_private(args.state, state)
            result["why"] = "seeded vocabulary metadata on prior; candidate verification is still required"
        else:
            result = verify(apis, json.loads(args.state.read_text()), db_snapshot)
        exit_code = 0
    except ProbeError as error:
        result["why"] = str(error)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        result["why"] = "vocabulary metadata probe input or private state is invalid"
    args.receipt.write_text(json.dumps(result) + "\n")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
