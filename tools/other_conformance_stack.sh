#!/usr/bin/env bash
# Shared Docker Compose bootstrap and fixture seeding helpers for other-conformance-suites.yml.
set -euo pipefail

wait_ready() {
  local url="$1"
  for _ in $(seq 1 60); do
    curl -sfm 5 "$url" >/dev/null && return 0
    sleep 5
  done
  curl -sfm 5 "$url" >/dev/null
}

start_seeded_compose() {
  local ready_url="$1" db_name="$2" seed_sql="$3" extra_sql="$4"
  shift 4
  local compose_args=("$@")
  docker compose "${compose_args[@]}" up -d postgres honua-server
  wait_ready "$ready_url"
  docker compose "${compose_args[@]}" stop honua-server
  docker compose "${compose_args[@]}" exec -T postgres \
    psql -v ON_ERROR_STOP=1 -U postgres -d "$db_name" < "$seed_sql" >/dev/null
  if [[ -n "$extra_sql" ]]; then
    docker compose "${compose_args[@]}" exec -T postgres \
      psql -v ON_ERROR_STOP=1 -U postgres -d "$db_name" -c "$extra_sql" >/dev/null
  fi
  docker compose "${compose_args[@]}" up -d honua-server
  wait_ready "$ready_url"
}

write_geotiff_override() {
  local override_file="$1"
  cat > "$override_file" <<'YAML'
services:
  honua-server:
    environment:
      - FileStorage__Provider=AwsS3
      - FileStorage__AwsS3__BucketName=honua-geotiff-fixtures
      - FileStorage__AwsS3__Region=us-east-1
      - FileStorage__AwsS3__ServiceUrl=http://localstack:4566
      - FileStorage__AwsS3__ForcePathStyle=true
      - FileStorage__AwsS3__AccessKeyId=test
      - FileStorage__AwsS3__SecretAccessKey=test
      - FileStorage__AwsS3__EnableServerSideEncryption=false
    depends_on:
      postgres:
        condition: service_healthy
      localstack:
        condition: service_healthy
  localstack:
    image: localstack/localstack:3.6.0
    environment:
      SERVICES: s3
      DEFAULT_REGION: us-east-1
      AWS_DEFAULT_REGION: us-east-1
      AWS_ACCESS_KEY_ID: test
      AWS_SECRET_ACCESS_KEY: test
    networks:
      - cite-wcs20-network
    healthcheck:
      test: ["CMD-SHELL", "curl -fsS http://localhost:4566/_localstack/health | grep -Eq '\"s3\"[[:space:]]*:[[:space:]]*\"(available|running)\"'"]
      interval: 5s
      timeout: 5s
      retries: 24
YAML
}

run_geotiff() {
  local results_dir="$1" ets_jar="$2" observed_ets_sha="$3"
  local tmp_dir="${RUNNER_TEMP:-/tmp}/geotiff-suite"
  local override_file="$tmp_dir/localstack-override.yml"
  local base_url="http://127.0.0.1:8092"
  local admin_key="CiteAdminPassword123!"
  local compose_args=(-f docker/cite/wcs20/compose.yml -f "$override_file")
  mkdir -p "$tmp_dir" "$results_dir"
  write_geotiff_override "$override_file"
  trap 'docker compose "${compose_args[@]}" down --remove-orphans --volumes >/dev/null 2>&1 || true' EXIT

  docker compose "${compose_args[@]}" up -d postgres localstack
  for _ in $(seq 1 30); do
    docker compose "${compose_args[@]}" ps localstack | grep -q healthy && break
    sleep 2
  done
  docker compose "${compose_args[@]}" exec -T localstack \
    awslocal s3api create-bucket --bucket honua-geotiff-fixtures >/dev/null

  local extra_sql="UPDATE honua.services SET metadata = '{\"accessPolicy\":{\"allowAnonymous\":true},\"enabledProtocols\":[\"Wcs\",\"ImageServer\",\"OGC-API-Coverages\"]}'::jsonb WHERE service_name = 'cite'; UPDATE honua.layers SET metadata = '{\"accessPolicy\":{\"allowAnonymous\":true},\"enabledProtocols\":[\"Wcs\",\"ImageServer\",\"OGC-API-Coverages\"]}'::jsonb WHERE layer_id IN (101, 102);"
  start_seeded_compose "$base_url/healthz/ready" honua_cite_wcs docker/cite/wcs20/seed.sql "$extra_sql" "${compose_args[@]}"

  local cog_artifact_id
  cog_artifact_id="$(curl -fsS -X POST -H 'Content-Type: application/json' -H "X-API-Key: $admin_key" \
    -d '{"layerId":101}' "$base_url/api/v1/admin/raster-artifacts/cog" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["artifactId"])')"

  docker compose "${compose_args[@]}" exec -T postgres psql -At -U postgres -d honua_cite_wcs -c \
    "SELECT encode(ST_AsGDALRaster(ST_AddBand(ST_MakeEmptyRaster(512, 512, -20037508.342789244, 20037508.342789244, 78271.51696402048, -78271.51696402048, 0, 0, 3857), '32BF'::text, 125.0, -9999.0), 'COG', ARRAY['BLOCKSIZE=256','COMPRESS=DEFLATE']), 'base64')" \
    | base64 -d > "$tmp_dir/canonical.webmercator.cog.tif"
  local ls_cid
  ls_cid="$(docker compose "${compose_args[@]}" ps -q localstack)"
  docker cp "$tmp_dir/canonical.webmercator.cog.tif" "$ls_cid:/tmp/canonical.webmercator.cog.tif"
  docker compose "${compose_args[@]}" exec -T localstack awslocal s3api put-object \
    --bucket honua-geotiff-fixtures --key rasters/canonical.webmercator.cog.tif \
    --body /tmp/canonical.webmercator.cog.tif >/dev/null

  local cloud_raster_id
  cloud_raster_id="$(curl -fsS -X POST -H 'Content-Type: application/json' -H "X-API-Key: $admin_key" \
    -d '{"layerId":101,"name":"geotiff-cite-cog","provider":"AwsS3","bucket":"honua-geotiff-fixtures","objectKey":"rasters/canonical.webmercator.cog.tif"}' \
    "$base_url/api/v1/admin/cloud-rasters" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')"
  curl -fsS -X POST -H "X-API-Key: $admin_key" "$base_url/api/v1/admin/cloud-rasters/$cloud_raster_id/refresh" >/dev/null

  HONUA_GEOTIFF_SERVICE_ID="cite" \
  HONUA_GEOTIFF_COVERAGE_ID="101" \
  HONUA_GEOTIFF_COLLECTION_ID="101" \
  HONUA_GEOTIFF_LAYER_ID="101" \
  HONUA_GEOTIFF_CLOUD_RASTER_ID="$cloud_raster_id" \
  HONUA_GEOTIFF_COG_ARTIFACT_ID="$cog_artifact_id" \
  bash scripts/conformance/geotiff/run-geotiff11-nightly.sh \
    --output-dir "$results_dir" \
    --observed-ets-sha "$observed_ets_sha" \
    --ets-jar "$ets_jar" \
    --base-url "$base_url"
}

case "${1:-}" in
  start-seeded)
    shift
    compose_file="$1" ready_url="$2" db_name="$3" seed_sql="$4"
    start_seeded_compose "$ready_url" "$db_name" "$seed_sql" "" -f "$compose_file"
    ;;
  run-geotiff)
    shift
    run_geotiff "$@"
    ;;
  *)
    echo "Usage: $0 {start-seeded <compose> <ready_url> <db> <seed_sql>|run-geotiff <results_dir> <ets_jar> <ets_sha>}" >&2
    exit 2
    ;;
esac
