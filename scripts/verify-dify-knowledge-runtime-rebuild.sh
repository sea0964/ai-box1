#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_MANIFEST="${ROOT_DIR}/deploy/runtime.env"
BACKUP_OPERATOR="${ROOT_DIR}/scripts/backup_restore_operator.py"
BACKUP_LOCK_HELPER="${ROOT_DIR}/scripts/backup_restore_lock.py"
BACKUP_LOCK_FILE="${AI_BOX_BACKUP_LOCK_FILE:-/var/lock/aibox-authoritative-backup.lock}"
VALIDATOR="${ROOT_DIR}/scripts/validate-dify-knowledge-runtime-rebuild.py"
RUNNER_PATH="${ROOT_DIR}/scripts/verify-dify-knowledge-runtime-rebuild.sh"
BACKUP_RUN_ID="${AI_BOX_RUNTIME_REBUILD_BACKUP_RUN_ID-a2e23758-2dfa-4126-9347-db904541ace8}"
RESTIC_SNAPSHOT_ID="${AI_BOX_RUNTIME_REBUILD_RESTIC_SNAPSHOT_ID-71a003235cfb16e32d45e319ef1d5aacfef3b22bc222e07898dbb16fc4f5ad58}"
BACKUP_MANIFEST_SHA256="${AI_BOX_RUNTIME_REBUILD_BACKUP_MANIFEST_SHA256-4fb0de230c56dc462ac8c4b81261db4af15b118fadf751434725c35112253098}"
BACKED_UP_PRODUCT_SHA="${AI_BOX_RUNTIME_REBUILD_BACKED_UP_PRODUCT_SHA-85cd7eae55e08534e1d7ed3c8a5d44caec726d31}"
LIVE_DEPLOYED_SHA="${AI_BOX_RUNTIME_REBUILD_LIVE_DEPLOYED_SHA-85cd7eae55e08534e1d7ed3c8a5d44caec726d31}"
EXPECTED_SCHEMA="${AI_BOX_RUNTIME_REBUILD_EXPECTED_SCHEMA-0021_nas_smb_source_scope}"
POLICY_VERSION="TW_MOEA_IDA_2026_V1"
AUTHORIZATION="AUTHORIZE_PILOT_RC_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD"
OWNER_LABEL="pilot-rc-runtime-rebuild"
TEST_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
PREFIX="aibox-rr-${TEST_ID}"
PROJECT_NAME="${PREFIX}"
PG_NAME="${PREFIX}-postgres"
HELPER_NAME="${PREFIX}-gateway"
PRODUCT_NETWORK="${PREFIX}-product"
PG_VOLUME="${PREFIX}-postgres"
DEFAULT_RESULT_ROOT="/var/lib/aibox-runtime-rebuild-results"
RESULT_ROOT="${AI_BOX_RUNTIME_REBUILD_RESULT_ROOT:-${DEFAULT_RESULT_ROOT}}"
RESULT_FILE="${RESULT_ROOT}/${TEST_ID}.json"
LIVE_PRODUCT_PROJECT="${AI_BOX_RUNTIME_REBUILD_LIVE_PRODUCT_PROJECT-aibox-customer-preprod}"
LIVE_DIFY_PROJECT="${LIVE_PRODUCT_PROJECT}-dify"
LIVE_KEYCLOAK_CONTAINER="${LIVE_PRODUCT_PROJECT}-keycloak-1"
NORMALIZER_TOKENIZER_VOLUME="${PREFIX}-normalizer-tokenizer"
DOCLING_ARTIFACTS_VOLUME="${PREFIX}-docling-artifacts"
LIVE_API_CONTAINER="${LIVE_PRODUCT_PROJECT}-aibox-api-1"
LIVE_WORKER_CONTAINER="${LIVE_PRODUCT_PROJECT}-worker-1"
KEYCLOAK_HEALTH_NAME="${PREFIX}-keycloak-health"
API_HEALTH_NAME="${PREFIX}-api-health"
METADATA_RESTORE_NAME="${PREFIX}-backup-metadata-restore"
RESTIC_CHECK_NAME="${PREFIX}-restic-check"
BACKUP_RESTORE_NAME="${PREFIX}-backup-restore"
NORMALIZER_INIT_NAME="${PREFIX}-normalizer-artifacts-init"
PREFLIGHT_NAME="${PREFIX}-product-preflight"
SHORT_LIVED_CONTAINERS=(
  "${METADATA_RESTORE_NAME}"
  "${RESTIC_CHECK_NAME}"
  "${BACKUP_RESTORE_NAME}"
  "${NORMALIZER_INIT_NAME}"
  "${PREFLIGHT_NAME}"
  "${API_HEALTH_NAME}"
  "${KEYCLOAK_HEALTH_NAME}"
)
BACKUP_FORBIDDEN_ARGS=(
  --forbidden-root "${ROOT_DIR}"
  --forbidden-root "/var/lib/docker/volumes/${LIVE_PRODUCT_PROJECT}_postgres_data"
  --forbidden-root "/var/lib/docker/volumes/${LIVE_PRODUCT_PROJECT}_original_files"
  --forbidden-root "/var/lib/docker/volumes/${LIVE_PRODUCT_PROJECT}_keycloak_data"
)
CLEANUP_STATE="PENDING"
CURRENT_STAGE="INITIALIZATION"
FAILURE_CODE="UNEXPECTED_EXIT"
PINNED_DOCKER_SOCKET=""
PINNED_DOCKER_DAEMON_ID=""
CANDIDATE_APP_DIR=""
CANDIDATE_CONNECTOR_RUNTIME_RECONCILIATION_SHA256=""

capture_dify_failure_status() {
  local output="${RESULT_ROOT}/${TEST_ID}.dify-status.tsv"
  local service container_name status
  install -m 600 /dev/null "${output}" || return 1
  printf 'service status exit_code oom_killed restarts health\n' > "${output}"
  for service in api plugin_daemon db_postgres worker embedding; do
    container_name="${PROJECT_NAME}-${service}-1"
    if status="$(docker inspect -f \
      '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}} {{.RestartCount}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' \
      "${container_name}" 2>/dev/null)"; then
      printf '%s %s\n' "${service}" "${status}" >> "${output}"
    else
      printf '%s missing - - - -\n' "${service}" >> "${output}"
    fi
  done
}

fail_operator_receipt() {
  local code
  if ! code="$(jq -er '.stop_code | select(type == "string") | select(test("^[A-Z][A-Z0-9_:]{0,95}$"))' "$1" 2>/dev/null)"; then
    code="$2"
    if [[ -n "${3:-}" && -f "$3" ]]; then
      local stderr_code
      stderr_code="$(sed -n 's/^STOP=//p' "$3")"
      if [[ "${stderr_code}" =~ ^[A-Z][A-Z0-9_:]{0,95}$ ]]; then
        code="${stderr_code}"
      fi
    fi
  fi
  if [[ "${code}" == "DIFY_OWNER_READINESS_TIMEOUT" ]]; then
    capture_dify_failure_status || true
  fi
  fail "${code}"
}

fail() {
  FAILURE_CODE="$1"
  printf 'AI_BOX_RUNTIME_REBUILD:STOP:%s\n' "$1" >&2
  exit 2
}

run_under_authoritative_backup_lock() {
  unset AI_BOX_OPERATOR_LOCK_HELD
  # shellcheck disable=SC2016 # expanded by the child bash, not here
  exec python3 "${BACKUP_LOCK_HELPER}" --lock-file "${BACKUP_LOCK_FILE}" -- \
    bash -c 'source "$1"; run_locked_runtime_rebuild' bash "${RUNNER_PATH}"
}

require_uuid() {
  [[ "$1" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$ ]] \
    || fail "$2"
}

validate_live_project_pair() {
  [[ "${LIVE_PRODUCT_PROJECT}" =~ ^aibox-[a-z0-9]+(-[a-z0-9]+)*$ \
    && ${#LIVE_PRODUCT_PROJECT} -le 58 \
    && "${LIVE_PRODUCT_PROJECT}" != *-dify ]] \
    || fail "LIVE_PRODUCT_PROJECT_INVALID"
  [[ "${LIVE_DIFY_PROJECT}" == "${LIVE_PRODUCT_PROJECT}-dify" ]] \
    || fail "LIVE_DIFY_PROJECT_INVALID"
}

validate_target_profile() {
  local override_count=0 name
  for name in \
    AI_BOX_RUNTIME_REBUILD_BACKUP_RUN_ID \
    AI_BOX_RUNTIME_REBUILD_RESTIC_SNAPSHOT_ID \
    AI_BOX_RUNTIME_REBUILD_BACKUP_MANIFEST_SHA256 \
    AI_BOX_RUNTIME_REBUILD_BACKED_UP_PRODUCT_SHA \
    AI_BOX_RUNTIME_REBUILD_LIVE_DEPLOYED_SHA \
    AI_BOX_RUNTIME_REBUILD_EXPECTED_SCHEMA; do
    if declare -p "${name}" >/dev/null 2>&1; then
      override_count=$((override_count + 1))
    fi
  done
  if (( override_count != 0 && override_count != 6 )); then
    fail "TARGET_PROFILE_OVERRIDE_INCOMPLETE"
  fi
  [[ "${BACKUP_RUN_ID}" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$ ]] \
    || fail "BACKUP_RUN_ID_INVALID"
  [[ "${RESTIC_SNAPSHOT_ID}" =~ ^[0-9a-f]{64}$ ]] \
    || fail "RESTIC_SNAPSHOT_ID_INVALID"
  [[ "${BACKUP_MANIFEST_SHA256}" =~ ^[0-9a-f]{64}$ ]] \
    || fail "BACKUP_MANIFEST_DIGEST_INVALID"
  [[ "${BACKED_UP_PRODUCT_SHA}" =~ ^[0-9a-f]{40}$ ]] \
    || fail "BACKED_UP_PRODUCT_SHA_INVALID"
  [[ "${LIVE_DEPLOYED_SHA}" =~ ^[0-9a-f]{40}$ ]] \
    || fail "LIVE_DEPLOYED_SHA_INVALID"
  [[ "${BACKED_UP_PRODUCT_SHA}" == "${LIVE_DEPLOYED_SHA}" ]] \
    || fail "TARGET_PROFILE_SOURCE_SHA_MISMATCH"
  [[ "${EXPECTED_SCHEMA}" =~ ^[a-zA-Z0-9][a-zA-Z0-9_]{0,127}$ ]] \
    || fail "EXPECTED_SCHEMA_INVALID"
}

require_private_file() {
  local file="$1" metadata
  [[ "${file}" = /* && -f "${file}" && ! -L "${file}" ]] || fail "$2"
  [[ "$(realpath -e "${file}")" == "${file}" ]] || fail "$2"
  metadata="$(stat -c '%u:%g:%a' "${file}")" || fail "$2"
  [[ "${metadata}" == "0:0:400" || "${metadata}" == "0:0:600" ]] || fail "$2"
}

require_root_regular_file() {
  local file="$1" owner mode
  [[ "${file}" = /* && -f "${file}" && ! -L "${file}" ]] || fail "$2"
  [[ "$(realpath -e "${file}")" == "${file}" ]] || fail "$2"
  owner="$(stat -c '%u:%g' "${file}")" || fail "$2"
  mode="$(stat -c '%a' "${file}")" || fail "$2"
  [[ "${owner}" == "0:0" && "${mode}" =~ ^[46][04][04]$ ]] || fail "$2"
}

require_root_private_directory() {
  local directory="$1" metadata
  [[ "${directory}" = /* && -d "${directory}" && ! -L "${directory}" ]] \
    || fail "$2"
  [[ "$(realpath -e "${directory}")" == "${directory}" ]] || fail "$2"
  metadata="$(stat -c '%u:%g:%a' "${directory}")" || fail "$2"
  [[ "${metadata}" == "0:0:700" ]] || fail "$2"
}

sha256_file() {
  sha256sum "$1" | awk '{print $1}'
}

validate_candidate_product_code() {
  local candidate_root gateway_dir app_dir module_file real_root real_app real_module digest
  candidate_root="${ROOT_DIR}"
  gateway_dir="${candidate_root}/gateway"
  app_dir="${gateway_dir}/app"
  module_file="${app_dir}/connector_runtime_reconciliation.py"

  [[ -d "${candidate_root}" && ! -L "${candidate_root}" ]] \
    || fail "CANDIDATE_PRODUCT_CODE_PATH_INVALID"
  real_root="$(realpath "${candidate_root}")" \
    || fail "CANDIDATE_PRODUCT_CODE_PATH_INVALID"
  [[ "${real_root}" == "${candidate_root}" ]] \
    || fail "CANDIDATE_PRODUCT_CODE_PATH_INVALID"
  [[ -d "${gateway_dir}" && ! -L "${gateway_dir}" ]] \
    || fail "CANDIDATE_PRODUCT_CODE_PATH_INVALID"
  [[ -d "${app_dir}" && ! -L "${app_dir}" ]] \
    || fail "CANDIDATE_PRODUCT_CODE_PATH_INVALID"
  real_app="$(realpath "${app_dir}")" \
    || fail "CANDIDATE_PRODUCT_CODE_PATH_INVALID"
  [[ "${real_app}" == "${app_dir}" && "${real_app}" == "${real_root}/"* ]] \
    || fail "CANDIDATE_PRODUCT_CODE_PATH_INVALID"
  [[ -f "${module_file}" && ! -L "${module_file}" ]] \
    || fail "CANDIDATE_PRODUCT_CODE_PATH_INVALID"
  real_module="$(realpath "${module_file}")" \
    || fail "CANDIDATE_PRODUCT_CODE_PATH_INVALID"
  [[ "${real_module}" == "${module_file}" && "${real_module}" == "${real_app}/"* ]] \
    || fail "CANDIDATE_PRODUCT_CODE_PATH_INVALID"
  digest="$(sha256_file "${real_module}")" \
    || fail "CANDIDATE_PRODUCT_CODE_PATH_INVALID"
  [[ "${digest}" =~ ^[0-9a-f]{64}$ ]] \
    || fail "CANDIDATE_PRODUCT_CODE_PATH_INVALID"

  CANDIDATE_APP_DIR="${real_app}"
  CANDIDATE_CONNECTOR_RUNTIME_RECONCILIATION_SHA256="${digest}"
}

pin_local_docker_target() {
  local socket="$1" expected_daemon_id="$2" actual_daemon_id
  [[ "${socket}" = /* ]] || return 1
  [[ -n "${expected_daemon_id}" && ${#expected_daemon_id} -le 128 ]] || return 1
  unset DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH
  export DOCKER_HOST="unix://${socket}"
  actual_daemon_id="$(docker info --format '{{.ID}}')" || return 1
  [[ "${actual_daemon_id}" == "${expected_daemon_id}" ]] || return 1
  PINNED_DOCKER_SOCKET="${socket}"
  PINNED_DOCKER_DAEMON_ID="${actual_daemon_id}"
}

require_local_docker_socket() {
  [[ "$1" == "/var/run/docker.sock" && -S "$1" ]]
}

verify_pinned_docker_target() {
  local actual_daemon_id
  [[ -n "${PINNED_DOCKER_SOCKET}" && -n "${PINNED_DOCKER_DAEMON_ID}" ]] || return 1
  [[ "${DOCKER_HOST:-}" == "unix://${PINNED_DOCKER_SOCKET}" ]] || return 1
  [[ -z "${DOCKER_CONTEXT+x}" && -z "${DOCKER_TLS_VERIFY+x}" && -z "${DOCKER_CERT_PATH+x}" ]] \
    || return 1
  actual_daemon_id="$(docker info --format '{{.ID}}')" || return 1
  [[ "${actual_daemon_id}" == "${PINNED_DOCKER_DAEMON_ID}" ]]
}

docker_mutate() {
  verify_pinned_docker_target || return 1
  docker "$@"
}

verify_candidate_product_code_provenance() {
  local container_name="${1:-${HELPER_NAME}}" helper_report
  helper_report="$(docker_mutate exec "${container_name}" python -c '
import hashlib
import importlib
import json
import pathlib
import sys

sys.path.insert(0, "/app")
module = importlib.import_module("app.connector_runtime_reconciliation")
module_path = pathlib.Path(module.__file__).resolve()
print(json.dumps({
    "module_file": str(module_path),
    "sha256": hashlib.sha256(module_path.read_bytes()).hexdigest(),
}))
')" || fail "CANDIDATE_PRODUCT_CODE_PROVENANCE_MISMATCH"
  jq -e \
    --arg expected_module "/app/app/connector_runtime_reconciliation.py" \
    --arg expected_sha256 "${CANDIDATE_CONNECTOR_RUNTIME_RECONCILIATION_SHA256}" \
    '.module_file == $expected_module and .sha256 == $expected_sha256' \
    <<<"${helper_report}" >/dev/null \
    || fail "CANDIDATE_PRODUCT_CODE_PROVENANCE_MISMATCH"
}

probe_health_endpoint() {
  local base_url="$1" endpoint="$2" expected_checks="$3"
  local timeout_seconds="$4" poll_interval_seconds="$5"
  docker_mutate exec "${API_HEALTH_NAME}" python3 -c '
import json
import sys
import time
import urllib.error
import urllib.request

url, expected_raw, timeout_raw, interval_raw = sys.argv[1:5]
expected = set(expected_raw.split(","))
deadline = time.monotonic() + float(timeout_raw)
interval = float(interval_raw)
while True:
    try:
        remaining = max(0.1, deadline - time.monotonic())
        with urllib.request.urlopen(url, timeout=min(5.0, remaining)) as response:
            status = response.status
            body = response.read()
        payload = json.loads(body)
        checks = payload.get("checks") if isinstance(payload, dict) else None
        if (
            status == 200
            and isinstance(payload, dict)
            and payload.get("status") == "HEALTHY"
            and isinstance(checks, dict)
            and set(checks) == expected
            and all(value is True for value in checks.values())
        ):
            print(json.dumps(checks, sort_keys=True, separators=(",", ":")))
            raise SystemExit(0)
    except (urllib.error.URLError, OSError, ValueError):
        pass
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        print("health endpoint did not become healthy", file=sys.stderr)
        raise SystemExit(1)
    time.sleep(min(interval, remaining))
' "${base_url%/}${endpoint}" "${expected_checks}" \
    "${timeout_seconds}" "${poll_interval_seconds}"
}

start_health_services() {
  local container_id
  container_id="$(docker_mutate create --name "${KEYCLOAK_HEALTH_NAME}" \
    --network "${PRODUCT_NETWORK}" --network-alias keycloak "${LABELS[@]}" \
    -v "${ROOT_DIR}/deploy/cloud-private/keycloak/aibox-realm.json:/opt/keycloak/data/import/aibox-realm.json:ro" \
    "${LIVE_KEYCLOAK_IMAGE}" start-dev --import-realm)" \
    || fail "KEYCLOAK_HEALTH_FIXTURE_CREATE_FAILED"
  record_owned_resource container "${KEYCLOAK_HEALTH_NAME}" "${container_id}" \
    || fail "RESOURCE_LEDGER_WRITE_FAILED"
  docker_mutate start "${KEYCLOAK_HEALTH_NAME}" >/dev/null \
    || fail "KEYCLOAK_HEALTH_FIXTURE_START_FAILED"

  container_id="$(docker_mutate create --name "${API_HEALTH_NAME}" \
    --network "${PRODUCT_NETWORK}" "${LABELS[@]}" \
    --env-file "${RECOVERY_ENV}" --env-file "${HELPER_ENV}" \
    -v "${CANDIDATE_APP_DIR}:/app/app:ro" \
    -v "${TEST_ROOT}:/run/rebuild" \
    --entrypoint python "${LIVE_API_IMAGE}" -m uvicorn app.main:app \
    --host 0.0.0.0 --port 8000)" \
    || fail "API_HEALTH_CONTAINER_CREATE_FAILED"
  record_owned_resource container "${API_HEALTH_NAME}" "${container_id}" \
    || fail "RESOURCE_LEDGER_WRITE_FAILED"
  docker_mutate network connect "${DIFY_NETWORK}" "${API_HEALTH_NAME}" \
    || fail "API_HEALTH_DIFY_NETWORK_CONNECT_FAILED"
  docker_mutate start "${API_HEALTH_NAME}" >/dev/null \
    || fail "API_HEALTH_CONTAINER_START_FAILED"
  verify_candidate_product_code_provenance "${API_HEALTH_NAME}" \
    || fail "CANDIDATE_PRODUCT_CODE_PROVENANCE_MISMATCH"
}

owned_resource_identity() {
  local kind="$1" name="$2" output line_count
  case "${kind}" in
    container)
      output="$(docker ps -aq --no-trunc --filter "name=^/${name}$")" || return 2
      ;;
    network)
      output="$(docker network ls -q --no-trunc --filter "name=^${name}$")" || return 2
      ;;
    volume)
      output="$(docker volume ls -q --filter "name=^${name}$")" || return 2
      ;;
    *) return 2 ;;
  esac
  [[ -n "${output}" ]] || return 1
  line_count="$(printf '%s\n' "${output}" | awk 'NF {count++} END {print count+0}')"
  [[ "${line_count}" == "1" ]] || return 2
  printf '%s\n' "${output}"
}

record_owned_resource() {
  local kind="$1" name="$2" engine_id="$3"
  [[ -n "${RESOURCE_LEDGER:-}" && -f "${RESOURCE_LEDGER}" && ! -L "${RESOURCE_LEDGER}" ]] \
    || return 1
  [[ -n "${kind}" && -n "${name}" && -n "${engine_id}" ]] || return 1
  printf '%s|%s|%s\n' "${kind}" "${name}" "${engine_id}" >> "${RESOURCE_LEDGER}"
}

ledger_contains_resource() {
  local kind="$1" name="$2" engine_id="$3"
  [[ -f "${RESOURCE_LEDGER}" && ! -L "${RESOURCE_LEDGER}" ]] || return 1
  grep -Fxq "${kind}|${name}|${engine_id}" "${RESOURCE_LEDGER}"
}

assert_no_owned_resources() {
  local output
  output="$(docker ps -aq --no-trunc \
    --filter "label=com.ctbzai.aibox.runtime-rebuild-test-id=${TEST_ID}")" || return 1
  [[ -z "${output}" ]] || return 1
  output="$(docker network ls -q --no-trunc \
    --filter "label=com.ctbzai.aibox.runtime-rebuild-test-id=${TEST_ID}")" || return 1
  [[ -z "${output}" ]] || return 1
  output="$(docker volume ls -q \
    --filter "label=com.ctbzai.aibox.runtime-rebuild-test-id=${TEST_ID}")" || return 1
  [[ -z "${output}" ]] || return 1
}

validate_live_provenance() {
  local expected_file="$1" actual_file="$2"
  jq -e --slurpfile actual "${actual_file}" '
    ($actual | length) == 1 and
    .format == "AI_BOX_RUNTIME_REBUILD_LIVE_PROVENANCE_V1" and
    .schema_version == 1 and
    (.source_commit_sha | type == "string" and test("^[0-9a-f]{40}$")) and
    (.running_manifest_sha256 | type == "string" and test("^[0-9a-f]{64}$")) and
    (.api_image_id | type == "string" and test("^sha256:[0-9a-f]{64}$")) and
    (.worker_image_id | type == "string" and test("^sha256:[0-9a-f]{64}$")) and
    (.schema_revision | type == "string" and length > 0) and
    (.docker_daemon_id | type == "string" and length > 0) and
    .source_commit_sha == $actual[0].source_commit_sha and
    .running_manifest_sha256 == $actual[0].running_manifest_sha256 and
    .api_image_id == $actual[0].api_image_id and
    .worker_image_id == $actual[0].worker_image_id and
    .schema_revision == $actual[0].schema_revision and
    .docker_daemon_id == $actual[0].docker_daemon_id
  ' "${expected_file}" >/dev/null
}

write_helper_env() {
  {
    printf 'POSTGRES_HOST=%s\nPOSTGRES_PORT=5432\n' "${PG_NAME}"
    printf 'POSTGRES_DB=aibox_rebuild\nPOSTGRES_USER=aibox_rebuild\n'
    printf 'POSTGRES_PASSWORD=%s\n' "${POSTGRES_PASSWORD}"
    printf 'BOOTSTRAP_TOKEN=runtime-rebuild-disabled\n'
    printf 'DIFY_SMOKE_ADMIN_PASSWORD=%s\n' "${DIFY_ADMIN_PASSWORD}"
    printf 'DIFY_INTERNAL_URL=http://api:5001\n'
    printf 'AI_BOX_SOURCE_COMMIT_SHA=%s\n' "${RESTORED_SOURCE_COMMIT_SHA}"
    printf 'APP_VERSION=%s\n' "${RESTORED_SOURCE_RELEASE}"
    printf 'DEPLOYMENT_MODE=CUSTOMER_OWNED_CLOUD_PRIVATE\nDEPLOYMENT_ENVIRONMENT=TEST\n'
    printf 'AI_BOX_PUBLIC_ORIGIN=http://localhost:8080\n'
    printf 'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN=http://localhost:8081\n'
    printf 'KEYCLOAK_ISSUER=http://localhost:8081/realms/aibox\n'
    printf 'KEYCLOAK_JWKS_URL=http://keycloak:8080/realms/aibox/protocol/openid-connect/certs\n'
    printf 'KEYCLOAK_AUDIENCE=ai-box-web\n'
    printf 'AI_BOX_LINE_HANDOFF_ENABLED=false\n'
    printf 'AI_BOX_LINE_HANDOFF_KEY_POLICY_JSON={"v1":null}\n'
    printf 'AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE=253402300739\n'
    printf 'AI_BOX_LINE_HANDOFF_CONFIG_GENERATION=1\n'
    printf 'RUNTIME_INGESTION_SCRATCH_ROOT=/run/rebuild/scratch\n'
    printf 'ORIGINAL_FILESTORE_ROOT=/run/rebuild/originals\n'
    printf 'NORMALIZER_ARTIFACT_MANIFEST=/opt/aibox-normalizer/normalizer-artifacts.json\n'
    printf 'NORMALIZER_TOKENIZER_ROOT=/opt/aibox-normalizer/tokenizer\n'
    printf 'DOCLING_ARTIFACTS_ROOT=/opt/aibox-normalizer/docling\n'
  } >> "${HELPER_ENV}"
}

run_owned_short_lived() {
  local name="$1" container_id status
  shift
  container_id="$(docker_mutate create --name "${name}" "$@")" || return 1
  record_owned_resource container "${name}" "${container_id}" || return 1
  status=0
  docker_mutate start -a "${name}" || status=$?
  if [[ "${status}" == "0" ]]; then
    docker_mutate rm "${name}" >/dev/null || return 1
    return 0
  fi
  return "${status}"
}

seed_disposable_cross_tenant_actor() {
  if [[ -n "${CROSS_TENANT_MEMBERSHIP_ID}" ]]; then
    require_uuid "${CROSS_TENANT_MEMBERSHIP_ID}" "CROSS_TENANT_MEMBERSHIP_ID_INVALID"
    return 0
  fi
  [[ "${UPLOAD_ONLY_COUNT}" == "1" ]] || fail "CROSS_TENANT_MEMBERSHIP_ID_INVALID"
  [[ "${PG_NAME}" == "${PREFIX}-postgres" && "${PREFIX}" =~ ^aibox-rr-[0-9a-f-]+$ ]] \
    || fail "DISPOSABLE_POSTGRES_TARGET_INVALID"
  local fixture_tenant fixture_user fixture_membership
  fixture_tenant="$(python3 -c 'import uuid; print(uuid.uuid4())')"
  fixture_user="$(python3 -c 'import uuid; print(uuid.uuid4())')"
  fixture_membership="$(python3 -c 'import uuid; print(uuid.uuid4())')"
  require_uuid "${fixture_tenant}" "CROSS_TENANT_FIXTURE_ID_INVALID"
  require_uuid "${fixture_user}" "CROSS_TENANT_FIXTURE_ID_INVALID"
  require_uuid "${fixture_membership}" "CROSS_TENANT_FIXTURE_ID_INVALID"
  docker_mutate exec "${PG_NAME}" psql -X -v ON_ERROR_STOP=1 -1 \
    -U aibox_rebuild -d aibox_rebuild -c "
      INSERT INTO tenants (tenant_id, name, status, created_at, updated_at)
      SELECT '${fixture_tenant}'::uuid, 'Runtime Rebuild cross-tenant fixture', 'ACTIVE', NOW(), NOW()
      WHERE EXISTS (SELECT 1 FROM tenants WHERE tenant_id = '${TENANT_ID}'::uuid AND status = 'ACTIVE');
      INSERT INTO users (user_id, primary_display_name, status, created_at, updated_at)
      VALUES ('${fixture_user}'::uuid, 'Runtime Rebuild cross-tenant actor', 'ACTIVE', NOW(), NOW());
      INSERT INTO tenant_memberships
        (membership_id, tenant_id, user_id, membership_status, created_at, updated_at)
      VALUES ('${fixture_membership}'::uuid, '${fixture_tenant}'::uuid,
              '${fixture_user}'::uuid, 'ACTIVE', NOW(), NOW());
    " >/dev/null || fail "DISPOSABLE_CROSS_TENANT_FIXTURE_FAILED"
  CROSS_TENANT_MEMBERSHIP_ID="${fixture_membership}"
}

seed_disposable_denied_actor() {
  if [[ -n "${DENIED_MEMBERSHIP_ID}" ]]; then
    require_uuid "${DENIED_MEMBERSHIP_ID}" "DENIED_MEMBERSHIP_ID_INVALID"
    return 0
  fi
  [[ "${UPLOAD_ONLY_COUNT}" == "1" ]] || fail "DENIED_MEMBERSHIP_ID_INVALID"
  [[ "${PG_NAME}" == "${PREFIX}-postgres" && "${PREFIX}" =~ ^aibox-rr-[0-9a-f-]+$ ]] \
    || fail "DISPOSABLE_POSTGRES_TARGET_INVALID"
  local fixture_user fixture_membership
  fixture_user="$(python3 -c 'import uuid; print(uuid.uuid4())')"
  fixture_membership="$(python3 -c 'import uuid; print(uuid.uuid4())')"
  require_uuid "${fixture_user}" "DENIED_FIXTURE_ID_INVALID"
  require_uuid "${fixture_membership}" "DENIED_FIXTURE_ID_INVALID"
  docker_mutate exec "${PG_NAME}" psql -X -v ON_ERROR_STOP=1 -1 \
    -U aibox_rebuild -d aibox_rebuild -c "
      INSERT INTO users (user_id, primary_display_name, status, created_at, updated_at)
      VALUES ('${fixture_user}'::uuid, 'Runtime Rebuild denied actor', 'ACTIVE', NOW(), NOW());
      INSERT INTO tenant_memberships
        (membership_id, tenant_id, user_id, membership_status, created_at, updated_at)
      SELECT '${fixture_membership}'::uuid, tenant_id, '${fixture_user}'::uuid,
             'ACTIVE', NOW(), NOW()
      FROM tenants WHERE tenant_id = '${TENANT_ID}'::uuid AND status = 'ACTIVE';
    " >/dev/null || fail "DISPOSABLE_DENIED_FIXTURE_FAILED"
  DENIED_MEMBERSHIP_ID="${fixture_membership}"
}

capture_disposable_postgres_failure() {
  local report="${RESULT_ROOT}/${TEST_ID}.postgres-diagnostic.txt"
  install -m 600 /dev/null "${report}" || return 1
  {
    printf 'container=%s\n' "${PG_NAME}"
    docker inspect -f \
      'status={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} error={{.State.Error}}' \
      "${PG_NAME}" || true
    docker logs --tail 60 "${PG_NAME}" 2>&1 || true
  } >> "${report}"
}

allocate_loopback_port() {
  python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()'
}

live_resource_snapshot() {
  local project items item
  {
    for project in "${LIVE_PRODUCT_PROJECT}" "${LIVE_DIFY_PROJECT}"; do
      items="$(docker ps -aq --no-trunc \
        --filter "label=com.docker.compose.project=${project}")" || return 1
      while IFS= read -r item; do
        if [[ -n "${item}" ]]; then
          docker inspect "${item}" | jq -ce '.[0] | {
              kind: "container",
              id: .Id,
              name: .Name,
              image_id: .Image,
              image_reference: .Config.Image,
              restart_count: .RestartCount,
              started_at: .State.StartedAt,
              state: .State.Status,
              health: (.State.Health.Status // "NONE"),
              mounts: ([.Mounts[] | {
                type: .Type,
                name: (.Name // ""),
                source: .Source,
                destination: .Destination,
                rw: .RW
              }] | sort_by(.type, .name, .source, .destination)),
              networks: ((.NetworkSettings.Networks | keys) | sort)
            }' || return 1
        fi
      done <<< "${items}"
      items="$(docker network ls -q --no-trunc \
        --filter "label=com.docker.compose.project=${project}")" || return 1
      while IFS= read -r item; do
        if [[ -n "${item}" ]]; then
          docker network inspect "${item}" \
            | jq -ce '.[0] | {kind: "network", id: .Id, name: .Name, driver: .Driver}' \
            || return 1
        fi
      done <<< "${items}"
      items="$(docker volume ls -q \
        --filter "label=com.docker.compose.project=${project}")" || return 1
      while IFS= read -r item; do
        if [[ -n "${item}" ]]; then
          docker volume inspect "${item}" \
            | jq -ce '.[0] | {kind: "volume", name: .Name, driver: .Driver, mountpoint: .Mountpoint}' \
            || return 1
        fi
      done <<< "${items}"
    done
  } | LC_ALL=C sort | sha256sum | awk '{print $1}'
}

verify_owned_resource() {
  local kind="$1" name="$2" labels
  case "${kind}" in
    container)
      labels="$(docker inspect -f '{{index .Config.Labels "com.ctbzai.aibox.runtime-rebuild-test"}}|{{index .Config.Labels "com.ctbzai.aibox.runtime-rebuild-test-id"}}|{{index .Config.Labels "com.ctbzai.aibox.owner"}}' "${name}" 2>/dev/null)" || return 1
      ;;
    network|volume)
      labels="$(docker "${kind}" inspect -f '{{index .Labels "com.ctbzai.aibox.runtime-rebuild-test"}}|{{index .Labels "com.ctbzai.aibox.runtime-rebuild-test-id"}}|{{index .Labels "com.ctbzai.aibox.owner"}}' "${name}" 2>/dev/null)" || return 1
      ;;
    *) return 1 ;;
  esac
  [[ "${labels}" == "true|${TEST_ID}|${OWNER_LABEL}" ]]
}

dify_resource_inventory() {
  local items item
  items="$(docker ps -aq --no-trunc \
    --filter "label=com.docker.compose.project=${PROJECT_NAME}")" || return 1
  while IFS= read -r item; do
    [[ -z "${item}" ]] || docker inspect -f 'container|{{.Id}}|{{.Name}}|{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "${item}" \
      || return 1
  done <<< "${items}"
  items="$(docker network ls -q --no-trunc \
    --filter "label=com.docker.compose.project=${PROJECT_NAME}")" || return 1
  while IFS= read -r item; do
    [[ -z "${item}" ]] || docker network inspect -f 'network|{{.Id}}|{{.Name}}|' "${item}" \
      || return 1
  done <<< "${items}"
  items="$(docker volume ls -q \
    --filter "label=com.docker.compose.project=${PROJECT_NAME}")" || return 1
  while IFS= read -r item; do
    [[ -z "${item}" ]] || docker volume inspect -f 'volume|{{.Name}}|{{.Name}}|' "${item}" \
      || return 1
  done <<< "${items}"
}

verify_current_dify_project_resources() {
  local kind engine_id name labels count=0 inventory
  inventory="$(dify_resource_inventory)" || return 1
  while IFS='|' read -r kind engine_id name _; do
    [[ -z "${kind}" ]] && continue
    [[ -n "${kind}" && -n "${engine_id}" && -n "${name}" ]] || return 1
    case "${kind}" in
      container)
        labels="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "${engine_id}" 2>/dev/null)" \
          || return 1
        case "${labels}" in
          "${PROJECT_NAME}|${TEST_ROOT}"/dify/dify-*/docker) ;;
          *) return 1 ;;
        esac
        ;;
      network)
        labels="$(docker network inspect -f '{{index .Labels "com.docker.compose.project"}}' "${engine_id}" 2>/dev/null)" \
          || return 1
        [[ "${labels}" == "${PROJECT_NAME}" ]] || return 1
        ;;
      volume)
        labels="$(docker volume inspect -f '{{index .Labels "com.docker.compose.project"}}' "${name}" 2>/dev/null)" \
          || return 1
        [[ "${labels}" == "${PROJECT_NAME}" ]] || return 1
        ;;
      *) return 1 ;;
    esac
    count=$((count + 1))
  done <<< "$(printf '%s\n' "${inventory}" | LC_ALL=C sort)"
  (( count > 0 ))
}

capture_disposable_dify_resources() {
  local kind engine_id name
  install -m 600 /dev/null "${DIFY_RESOURCE_STATE}"
  dify_resource_inventory | LC_ALL=C sort > "${DIFY_RESOURCE_STATE}"
  [[ -s "${DIFY_RESOURCE_STATE}" ]] || return 1
  verify_current_dify_project_resources || return 1
  while IFS='|' read -r kind engine_id name _; do
    record_owned_resource "${kind}" "${name#/}" "${engine_id}" || return 1
  done < "${DIFY_RESOURCE_STATE}"
}

verify_disposable_dify_resources() {
  local current
  [[ -f "${DIFY_RESOURCE_STATE}" && ! -L "${DIFY_RESOURCE_STATE}" ]] || return 1
  current="$(dify_resource_inventory | LC_ALL=C sort | sha256sum | awk '{print $1}')" \
    || return 1
  [[ "${current}" == "$(sha256_file "${DIFY_RESOURCE_STATE}")" ]] \
    && verify_current_dify_project_resources
}

write_closed_result() {
  local payload="$1"
  AI_BOX_CLOSED_RESULT="${payload}" python3 -c '
import json
import os
import sys
import uuid

target = sys.argv[1]
payload = json.dumps(
    json.loads(os.environ["AI_BOX_CLOSED_RESULT"]),
    sort_keys=True,
    separators=(",", ":"),
    ensure_ascii=True,
).encode("ascii") + b"\n"
temporary = f"{target}.tmp-{uuid.uuid4()}"
directory = os.path.dirname(target)
try:
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
    )
    with os.fdopen(descriptor, "wb") as output:
        output.write(payload)
        output.flush()
        os.fsync(output.fileno())
    os.link(temporary, target, follow_symlinks=False)
    directory_descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(directory_descriptor)
    finally:
        os.close(directory_descriptor)
finally:
    try:
        os.unlink(temporary)
    except FileNotFoundError:
        pass
directory_descriptor = os.open(directory, os.O_RDONLY)
try:
    os.fsync(directory_descriptor)
finally:
    os.close(directory_descriptor)
' "${RESULT_FILE}"
}

replace_closed_result() {
  local expected_status="$1" expected_cleanup="$2" payload="$3"
  AI_BOX_CLOSED_RESULT="${payload}" python3 - "${RESULT_FILE}" \
    "${expected_status}" "${expected_cleanup}" "${TEST_ID}" <<'PY'
import json
import os
import stat
import sys
import uuid

target, expected_status, expected_cleanup, test_id = sys.argv[1:]
descriptor = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
with os.fdopen(descriptor, "rb") as source:
    info = os.fstat(source.fileno())
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
        raise SystemExit(2)
    current_bytes = source.read()
    current = json.loads(current_bytes)
if (
    current.get("format") != "AI_BOX_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD"
    or current.get("schema_version") != 1
    or current.get("plan_item") != "PILOT-RC"
    or current.get("test_id") != test_id
    or current.get("status") != expected_status
    or current.get("cleanup") != expected_cleanup
):
    raise SystemExit(2)
replacement = json.loads(os.environ["AI_BOX_CLOSED_RESULT"])
if (
    replacement.get("format") != current["format"]
    or replacement.get("schema_version") != 1
    or replacement.get("plan_item") != "PILOT-RC"
    or replacement.get("test_id") != test_id
    or replacement.get("scope") != "TECHNICAL_VALIDATION_ONLY"
    or replacement.get("runtime_rebuild_acceptance") != "NOT_CLAIMED"
    or replacement.get("paid_pilot_ready") != "NOT_CLAIMED"
):
    raise SystemExit(2)
transition = (
    expected_status,
    expected_cleanup,
    replacement.get("status"),
    replacement.get("cleanup"),
)
if transition not in {
    ("IN_PROGRESS", "PENDING", "PASS", "PASS"),
    ("IN_PROGRESS", "PENDING", "FAIL", "PENDING"),
    ("FAIL", "PENDING", "FAIL", "PASS"),
    ("FAIL", "PENDING", "FAIL", "FAILED"),
}:
    raise SystemExit(2)
encoded = json.dumps(
    replacement, sort_keys=True, separators=(",", ":"), ensure_ascii=True
).encode("ascii") + b"\n"
temporary = f"{target}.tmp-{uuid.uuid4()}"
rollback = f"{target}.rollback-{uuid.uuid4()}"
directory = os.path.dirname(target)
rollback_linked = False
replaced = False

def restore_original_non_pass():
    global rollback_linked
    try:
        os.replace(rollback, target)
        rollback_linked = False
    except BaseException:
        # Preserve the pre-published non-PASS hard link for investigation.
        # Best effort removal prevents a failed PASS from remaining at the
        # canonical result path when restoring the link itself fails.
        try:
            os.unlink(target)
        except BaseException:
            pass
        return False
    # The canonical path already contains the original non-PASS bytes. A
    # repeated fsync error must not remove it or turn the outer failure into
    # success.
    try:
        rollback_directory_descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(rollback_directory_descriptor)
        finally:
            os.close(rollback_directory_descriptor)
    except BaseException:
        pass
    return True

try:
    os.link(target, rollback, follow_symlinks=False)
    rollback_linked = True
    rollback_descriptor = os.open(rollback, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(rollback_descriptor, "rb") as rollback_source:
        rollback_info = os.fstat(rollback_source.fileno())
        if (
            not stat.S_ISREG(rollback_info.st_mode)
            or stat.S_IMODE(rollback_info.st_mode) != 0o600
            or rollback_source.read() != current_bytes
        ):
            raise SystemExit(2)
    rollback_directory_descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(rollback_directory_descriptor)
    finally:
        os.close(rollback_directory_descriptor)
    output_descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
    )
    with os.fdopen(output_descriptor, "wb") as output:
        output.write(encoded)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, target)
    replaced = True
    directory_descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(directory_descriptor)
    finally:
        os.close(directory_descriptor)
except BaseException:
    if replaced:
        restore_original_non_pass()
    raise
else:
    try:
        os.unlink(rollback)
        rollback_linked = False
    except FileNotFoundError:
        rollback_linked = False
    except BaseException:
        restore_original_non_pass()
        raise
finally:
    try:
        os.unlink(temporary)
    except FileNotFoundError:
        pass
    if rollback_linked and not replaced:
        try:
            os.unlink(rollback)
        except FileNotFoundError:
            pass
PY
}

write_success_pending_result() {
  local payload
  payload="$(jq -cn \
    --arg test_id "${TEST_ID}" '
    {
      format: "AI_BOX_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD",
      schema_version: 1,
      plan_item: "PILOT-RC",
      test_id: $test_id,
      status: "IN_PROGRESS",
      stage: "RESULT_PERSISTENCE",
      cleanup: "PENDING",
      scope: "TECHNICAL_VALIDATION_ONLY",
      runtime_rebuild_acceptance: "NOT_CLAIMED",
      paid_pilot_ready: "NOT_CLAIMED"
    }
  ')" || return 1
  write_closed_result "${payload}"
}

finalize_success_result() {
  replace_closed_result "IN_PROGRESS" "PENDING" "$1"
}

write_failure_result() {
  local cleanup_state="$1" payload
  payload="$(jq -cn \
    --arg test_id "${TEST_ID}" \
    --arg stage "${CURRENT_STAGE}" \
    --arg error_code "${FAILURE_CODE}" \
    --arg cleanup "${cleanup_state}" '
    {
      format: "AI_BOX_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD",
      schema_version: 1,
      plan_item: "PILOT-RC",
      test_id: $test_id,
      status: "FAIL",
      stage: $stage,
      error_code: $error_code,
      cleanup: $cleanup,
      scope: "TECHNICAL_VALIDATION_ONLY",
      runtime_rebuild_acceptance: "NOT_CLAIMED",
      paid_pilot_ready: "NOT_CLAIMED"
    }
  ')" || return 1
  if [[ -e "${RESULT_FILE}" ]]; then
    replace_closed_result "IN_PROGRESS" "PENDING" "${payload}"
  else
    write_closed_result "${payload}"
  fi
}

finalize_failure_result() {
  local cleanup_state="$1" payload
  [[ "${cleanup_state}" == "PASS" || "${cleanup_state}" == "FAILED" ]] || return 1
  payload="$(jq -c --arg cleanup "${cleanup_state}" '.cleanup = $cleanup' \
    "${RESULT_FILE}")" || return 1
  replace_closed_result "FAIL" "PENDING" "${payload}"
}

remove_test_root() {
  case "${TEST_ROOT}" in
    /var/tmp/aibox-runtime-rebuild."${TEST_ID}".*)
      rm -rf -- "${TEST_ROOT}"
      ;;
    *) return 1 ;;
  esac
}

remove_owned_resource() {
  local kind="$1" name="$2" engine_id rc
  if engine_id="$(owned_resource_identity "${kind}" "${name}")"; then
    ledger_contains_resource "${kind}" "${name}" "${engine_id}" || return 1
    verify_owned_resource "${kind}" "${name}" || return 1
    case "${kind}" in
      container) docker_mutate rm -f "${name}" >/dev/null ;;
      network) docker_mutate network rm "${name}" >/dev/null ;;
      volume) docker_mutate volume rm "${name}" >/dev/null ;;
      *) return 1 ;;
    esac
    return $?
  else
    rc=$?
    [[ "${rc}" == "1" ]]
  fi
}

cleanup() {
  local status=0 name current_dify
  [[ "${CLEANUP_STATE}" != "FAILED" ]] || return 1
  if [[ "${CLEANUP_STATE}" == "PASS" ]]; then
    return 0
  fi
  [[ "${CLEANUP_STATE}" != "RUNNING" ]] || {
    CLEANUP_STATE="FAILED"
    return 1
  }
  CLEANUP_STATE="RUNNING"
  verify_pinned_docker_target || status=1
  for name in "${SHORT_LIVED_CONTAINERS[@]}"; do
    remove_owned_resource container "${name}" || status=1
  done
  remove_owned_resource container "${HELPER_NAME}" || status=1
  if current_dify="$(dify_resource_inventory)"; then
    if [[ -n "${current_dify}" ]]; then
      if [[ -f "${DIFY_RESOURCE_STATE}" ]] \
        && verify_disposable_dify_resources \
        && verify_pinned_docker_target; then
      AI_BOX_DIFY_RUNTIME_ROOT="${TEST_ROOT}/dify" \
      AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${PROJECT_NAME}" \
        bash "${ROOT_DIR}/scripts/dify-dev.sh" reset >/dev/null 2>&1 || status=1
        verify_pinned_docker_target || status=1
      else
        status=1
      fi
    fi
  else
    status=1
  fi
  remove_owned_resource container "${PG_NAME}" || status=1
  remove_owned_resource volume "${PG_VOLUME}" || status=1
  remove_owned_resource volume "${NORMALIZER_TOKENIZER_VOLUME}" || status=1
  remove_owned_resource volume "${DOCLING_ARTIFACTS_VOLUME}" || status=1
  remove_owned_resource network "${PRODUCT_NETWORK}" || status=1
  if [[ "${status}" == "0" ]]; then
    CLEANUP_STATE="PASS"
    return 0
  fi
  CLEANUP_STATE="FAILED"
  return 1
}

on_exit() {
  local exit_status=$? initial_receipt=0 final_receipt=0
  write_failure_result "PENDING" \
    && initial_receipt=1 \
    || printf 'AI_BOX_RUNTIME_REBUILD:STOP:FAILURE_RECEIPT_WRITE_FAILED\n' >&2
  cleanup || printf 'AI_BOX_RUNTIME_REBUILD:STOP:CLEANUP_OWNERSHIP_INVALID\n' >&2
  if [[ "${initial_receipt}" == "1" ]]; then
    finalize_failure_result "${CLEANUP_STATE}" \
      && final_receipt=1 \
      || printf 'AI_BOX_RUNTIME_REBUILD:STOP:FAILURE_RECEIPT_FINALIZE_FAILED\n' >&2
  fi
  if [[ "${CLEANUP_STATE}" == "PASS" && "${final_receipt}" == "1" ]]; then
    remove_test_root \
      || printf 'AI_BOX_RUNTIME_REBUILD:STOP:SCRATCH_CLEANUP_FAILED\n' >&2
  fi
  return "${exit_status}"
}

stage_authoritative_originals() {
  local source="${RESTORE_ROOT}/backup-set/originals"
  local required="${AI_BOX_RUNTIME_REBUILD_REQUIRE_ORIGINALS:-0}"
  [[ "${required}" == "0" || "${required}" == "1" ]] \
    || fail "REQUIRE_ORIGINALS_INVALID"
  [[ ! -L "${source}" ]] || fail "RESTORED_ORIGINALS_UNSAFE"
  if [[ ! -d "${source}" ]]; then
    [[ "${required}" == "0" ]] || fail "RESTORED_ORIGINALS_UNAVAILABLE"
    return 0
  fi
  [[ -z "$(find "${source}" ! -type d ! -type f -print -quit)" ]] \
    || fail "RESTORED_ORIGINALS_UNSAFE"
  if [[ -z "$(find "${source}" -type f -print -quit)" ]]; then
    [[ "${required}" == "0" ]] || fail "RESTORED_ORIGINALS_UNAVAILABLE"
    return 0
  fi
  cp -R "${source}/." "${ORIGINAL_ROOT}/" \
    || fail "RESTORED_ORIGINALS_STAGE_FAILED"
}

run_locked_runtime_rebuild() {
[[ "${AI_BOX_OPERATOR_LOCK_HELD:-0}" == "1" ]] || fail "BACKUP_LOCK_NOT_HELD"
[[ "$(id -u)" == "0" ]] || fail "ROOT_REQUIRED"
[[ "${AI_BOX_RUNTIME_REBUILD_AUTHORIZATION:-}" == "${AUTHORIZATION}" ]] \
  || fail "AUTHORIZATION_REQUIRED"
validate_live_project_pair
validate_target_profile
for command in docker jq python3 openssl realpath sha256sum stat awk; do
  command -v "${command}" >/dev/null 2>&1 || fail "MISSING_COMMAND_${command}"
done
validate_candidate_product_code
[[ -f "${BACKUP_LOCK_HELPER}" && ! -L "${BACKUP_LOCK_HELPER}" ]] \
  || fail "BACKUP_LOCK_HELPER_INVALID"
[[ -f "${RUNTIME_MANIFEST}" ]] || fail "RUNTIME_MANIFEST_MISSING"
# shellcheck disable=SC1090
source "${RUNTIME_MANIFEST}"
: "${POSTGRES_IMAGE:?POSTGRES_IMAGE is required}"
: "${RESTIC_IMAGE:?RESTIC_IMAGE is required}"
: "${DIFY_VERSION:?DIFY_VERSION is required}"
: "${DIFY_COMMIT:?DIFY_COMMIT is required}"

BACKUP_TARGET="${AI_BOX_RUNTIME_REBUILD_BACKUP_TARGET:-}"
RESTIC_PASSWORD_FILE="${AI_BOX_RUNTIME_REBUILD_RESTIC_PASSWORD_FILE:-}"
RECOVERY_KEYRING_FILE="${AI_BOX_RUNTIME_REBUILD_RECOVERY_KEYRING_FILE:-}"
TENANT_ID="${AI_BOX_RUNTIME_REBUILD_TENANT_ID:-}"
DEPLOYMENT_ID="${AI_BOX_RUNTIME_REBUILD_DEPLOYMENT_ID:-}"
KNOWLEDGE_BASE_ID="${AI_BOX_RUNTIME_REBUILD_KNOWLEDGE_BASE_ID:-}"
SOURCE_ID="${AI_BOX_RUNTIME_REBUILD_GDRIVE_SOURCE_ID:-}"
UPLOAD_ONLY_COUNT="${AI_BOX_RUNTIME_REBUILD_UPLOAD_ONLY_COUNT:-}"
DATASET_PROFILE="${AI_BOX_RUNTIME_REBUILD_DATASET_PROFILE:-economy}"
AUTHORIZED_MEMBERSHIP_ID="${AI_BOX_RUNTIME_REBUILD_AUTHORIZED_MEMBERSHIP_ID:-}"
DENIED_MEMBERSHIP_ID="${AI_BOX_RUNTIME_REBUILD_DENIED_MEMBERSHIP_ID:-}"
CROSS_TENANT_MEMBERSHIP_ID="${AI_BOX_RUNTIME_REBUILD_CROSS_TENANT_MEMBERSHIP_ID:-}"
PROBE_QUERY="${AI_BOX_RUNTIME_REBUILD_PROBE_QUERY:-}"
EXPECTED_DOCKER_DAEMON_ID="${AI_BOX_RUNTIME_REBUILD_EXPECTED_DOCKER_DAEMON_ID:-}"
LIVE_PROVENANCE_FILE="${AI_BOX_RUNTIME_REBUILD_LIVE_PROVENANCE_FILE:-}"
LIVE_RUNNING_MANIFEST_FILE="${AI_BOX_RUNTIME_REBUILD_LIVE_RUNNING_MANIFEST_FILE:-}"
LIVE_POSTGRES_CONTAINER="${AI_BOX_RUNTIME_REBUILD_LIVE_POSTGRES_CONTAINER:-${LIVE_PRODUCT_PROJECT}-postgres-1}"

[[ -d "${BACKUP_TARGET}" && ! -L "${BACKUP_TARGET}" ]] || fail "BACKUP_TARGET_INVALID"
python3 "${BACKUP_OPERATOR}" validate-target "${BACKUP_TARGET}" \
  "${BACKUP_FORBIDDEN_ARGS[@]}" >/dev/null \
  || fail "BACKUP_TARGET_INVALID"
require_private_file "${RESTIC_PASSWORD_FILE}" "RESTIC_PASSWORD_FILE_INVALID"
require_private_file "${RECOVERY_KEYRING_FILE}" "RECOVERY_KEYRING_INVALID"
require_uuid "${TENANT_ID}" "TENANT_ID_INVALID"
require_uuid "${DEPLOYMENT_ID}" "DEPLOYMENT_ID_INVALID"
require_uuid "${KNOWLEDGE_BASE_ID}" "KNOWLEDGE_BASE_ID_INVALID"
if [[ -n "${UPLOAD_ONLY_COUNT}" ]]; then
  [[ "${UPLOAD_ONLY_COUNT}" == "1" && -z "${SOURCE_ID}" ]] || fail "UPLOAD_SCOPE_INVALID"
  [[ "${AI_BOX_RUNTIME_REBUILD_REQUIRE_ORIGINALS:-0}" == "1" ]] \
    || fail "UPLOAD_ORIGINALS_REQUIRED"
else
  require_uuid "${SOURCE_ID}" "SOURCE_ID_INVALID"
fi
[[ "${DATASET_PROFILE}" == "economy" || "${DATASET_PROFILE}" == "multilingual-v1" ]] \
  || fail "DATASET_PROFILE_INVALID"
if [[ "${DATASET_PROFILE}" == "multilingual-v1" ]]; then
  LOCAL_EMBEDDING_ENABLED=true
else
  LOCAL_EMBEDDING_ENABLED=false
fi
require_uuid "${AUTHORIZED_MEMBERSHIP_ID}" "AUTHORIZED_MEMBERSHIP_ID_INVALID"
if [[ -n "${DENIED_MEMBERSHIP_ID}" || -z "${UPLOAD_ONLY_COUNT}" ]]; then
  require_uuid "${DENIED_MEMBERSHIP_ID}" "DENIED_MEMBERSHIP_ID_INVALID"
fi
if [[ -n "${CROSS_TENANT_MEMBERSHIP_ID}" || -z "${UPLOAD_ONLY_COUNT}" ]]; then
  require_uuid "${CROSS_TENANT_MEMBERSHIP_ID}" "CROSS_TENANT_MEMBERSHIP_ID_INVALID"
fi
[[ -n "${PROBE_QUERY}" && ${#PROBE_QUERY} -le 250 ]] || fail "PROBE_QUERY_INVALID"
require_private_file "${LIVE_PROVENANCE_FILE}" "LIVE_PROVENANCE_FILE_INVALID"
require_root_regular_file "${LIVE_RUNNING_MANIFEST_FILE}" "LIVE_RUNNING_MANIFEST_FILE_INVALID"
require_local_docker_socket "/var/run/docker.sock" || fail "LOCAL_DOCKER_SOCKET_INVALID"
pin_local_docker_target "/var/run/docker.sock" "${EXPECTED_DOCKER_DAEMON_ID}" \
  || fail "DOCKER_TARGET_IDENTITY_MISMATCH"
if [[ ! -e "${RESULT_ROOT}" ]]; then
  [[ "${RESULT_ROOT}" == "${DEFAULT_RESULT_ROOT}" ]] || fail "RESULT_ROOT_INVALID"
else
  require_root_private_directory "${RESULT_ROOT}" "RESULT_ROOT_INVALID"
fi
[[ ! -e "${RESULT_FILE}" ]] || fail "RESULT_FILE_EXISTS"

TEST_ROOT="$(mktemp -d "/var/tmp/aibox-runtime-rebuild.${TEST_ID}.XXXXXXXX")"
TEST_ROOT="$(cd "${TEST_ROOT}" && pwd -P)"
DIFY_RESOURCE_STATE="${TEST_ROOT}/dify-resources.txt"
RESOURCE_LEDGER="${TEST_ROOT}/resource-ledger.txt"
LIVE_PROVENANCE_ACTUAL="${TEST_ROOT}/live-provenance-actual.json"
BACKUP_IDENTITY="${TEST_ROOT}/backup-identity.json"
BASELINE_STATE="${TEST_ROOT}/baseline.json"
POST_BINDING_STATE="${TEST_ROOT}/post-binding.json"
RECOVERY_ENV="${TEST_ROOT}/recovery.env"
POSTGRES_ENV="${TEST_ROOT}/postgres.env"
HELPER_ENV="${TEST_ROOT}/helper.env"
RESTORE_ROOT="${TEST_ROOT}/restore"
METADATA_ROOT="${TEST_ROOT}/metadata"
SCRATCH_ROOT="${TEST_ROOT}/scratch"
ORIGINAL_ROOT="${TEST_ROOT}/originals"
BOOTSTRAP_RESULT="${TEST_ROOT}/bootstrap-result.json"
REBUILD_RESULT="${TEST_ROOT}/rebuild-result.json"
RECONCILE_INVENTORY="${TEST_ROOT}/reconcile-inventory.json"
RECONCILE_RESULT="${TEST_ROOT}/reconcile-result.json"
RECONCILE_REPEAT_RESULT="${TEST_ROOT}/reconcile-repeat-result.json"
REPLAY_RESULT="${TEST_ROOT}/upload-replay-result.json"
PROBE_RESULT="${TEST_ROOT}/probe-result.json"
PREFLIGHT_RESULT="${TEST_ROOT}/preflight-result.json"
LABELS=(
  --label "com.ctbzai.aibox.runtime-rebuild-test=true"
  --label "com.ctbzai.aibox.runtime-rebuild-test-id=${TEST_ID}"
  --label "com.ctbzai.aibox.owner=${OWNER_LABEL}"
)
SHORT_LIVED_RESOURCE_PLAN_FINGERPRINT="$(
  printf '%s\n' "${SHORT_LIVED_CONTAINERS[@]}" | LC_ALL=C sort | sha256sum | awk '{print $1}'
)"
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ ! -e "${RESULT_ROOT}" ]]; then
  install -d -o root -g root -m 700 "${RESULT_ROOT}"
fi
require_root_private_directory "${RESULT_ROOT}" "RESULT_ROOT_INVALID"
install -m 600 /dev/null "${RESOURCE_LEDGER}"
install -m 600 /dev/null "${LIVE_PROVENANCE_ACTUAL}"
install -d -m 700 \
  "${RESTORE_ROOT}" "${METADATA_ROOT}" "${SCRATCH_ROOT}" "${ORIGINAL_ROOT}"

CURRENT_STAGE="LIVE_PROVENANCE_PREFLIGHT"
verify_pinned_docker_target || fail "DOCKER_TARGET_IDENTITY_MISMATCH"
LIVE_API_IMAGE="$(docker inspect -f '{{.Image}}' "${LIVE_API_CONTAINER}" 2>/dev/null)" \
  || fail "LIVE_API_UNAVAILABLE"
WORKER_IMAGE="$(docker inspect -f '{{.Image}}' "${LIVE_WORKER_CONTAINER}" 2>/dev/null)" \
  || fail "LIVE_WORKER_UNAVAILABLE"
LIVE_KEYCLOAK_IMAGE="$(docker inspect -f '{{.Image}}' "${LIVE_KEYCLOAK_CONTAINER}" 2>/dev/null)" \
  || fail "LIVE_KEYCLOAK_UNAVAILABLE"
[[ "${LIVE_API_IMAGE}" =~ ^sha256:[0-9a-f]{64}$ ]] || fail "LIVE_API_IMAGE_ID_INVALID"
[[ "${WORKER_IMAGE}" =~ ^sha256:[0-9a-f]{64}$ ]] || fail "LIVE_WORKER_IMAGE_ID_INVALID"
[[ "${LIVE_KEYCLOAK_IMAGE}" =~ ^sha256:[0-9a-f]{64}$ ]] || fail "LIVE_KEYCLOAK_IMAGE_ID_INVALID"
docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "${LIVE_API_CONTAINER}" \
  | grep -Fxq "AI_BOX_SOURCE_COMMIT_SHA=${LIVE_DEPLOYED_SHA}" \
  || fail "LIVE_DEPLOYED_SHA_MISMATCH"
docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "${LIVE_WORKER_CONTAINER}" \
  | grep -Fxq "AI_BOX_SOURCE_COMMIT_SHA=${LIVE_DEPLOYED_SHA}" \
  || fail "LIVE_WORKER_PROVENANCE_MISMATCH"
LIVE_SCHEMA_REVISION="$(docker exec "${LIVE_POSTGRES_CONTAINER}" sh -ec \
  'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atqc "SELECT version_num FROM alembic_version"')" \
  || fail "LIVE_SCHEMA_UNAVAILABLE"
[[ "${LIVE_SCHEMA_REVISION}" == "${EXPECTED_SCHEMA}" ]] || fail "LIVE_SCHEMA_MISMATCH"
LIVE_RUNNING_MANIFEST_SHA256="$(sha256_file "${LIVE_RUNNING_MANIFEST_FILE}")" \
  || fail "LIVE_RUNNING_MANIFEST_DIGEST_UNAVAILABLE"
jq -cn \
  --arg source_commit_sha "${LIVE_DEPLOYED_SHA}" \
  --arg running_manifest_sha256 "${LIVE_RUNNING_MANIFEST_SHA256}" \
  --arg api_image_id "${LIVE_API_IMAGE}" \
  --arg worker_image_id "${WORKER_IMAGE}" \
  --arg schema_revision "${LIVE_SCHEMA_REVISION}" \
  --arg docker_daemon_id "${PINNED_DOCKER_DAEMON_ID}" '
  {
    format: "AI_BOX_RUNTIME_REBUILD_LIVE_PROVENANCE_V1",
    schema_version: 1,
    source_commit_sha: $source_commit_sha,
    running_manifest_sha256: $running_manifest_sha256,
    api_image_id: $api_image_id,
    worker_image_id: $worker_image_id,
    schema_revision: $schema_revision,
    docker_daemon_id: $docker_daemon_id
  }
' > "${LIVE_PROVENANCE_ACTUAL}" || fail "LIVE_PROVENANCE_CAPTURE_FAILED"
jq -e --arg sha "${LIVE_DEPLOYED_SHA}" --arg schema "${EXPECTED_SCHEMA}" '
  .source_commit_sha == $sha and .schema_revision == $schema
' "${LIVE_PROVENANCE_FILE}" >/dev/null || fail "LIVE_PROVENANCE_TARGET_MISMATCH"
validate_live_provenance "${LIVE_PROVENANCE_FILE}" "${LIVE_PROVENANCE_ACTUAL}" \
  || fail "LIVE_PROVENANCE_MISMATCH"
verify_pinned_docker_target || fail "DOCKER_TARGET_IDENTITY_MISMATCH"
LIVE_RESOURCE_BEFORE="$(live_resource_snapshot)" || fail "LIVE_RESOURCE_SNAPSHOT_FAILED"
RESTIC_PASSWORD_SHA_BEFORE="$(sha256_file "${RESTIC_PASSWORD_FILE}")"
RECOVERY_KEYRING_SHA_BEFORE="$(sha256_file "${RECOVERY_KEYRING_FILE}")"

CURRENT_STAGE="BACKUP_METADATA_PREFLIGHT"
# shellcheck disable=SC2097,SC2098 # -e passes the container path; -v intentionally uses the host path
RESTIC_REPOSITORY=/repository RESTIC_PASSWORD_FILE=/run/secrets/restic_password \
run_owned_short_lived "${METADATA_RESTORE_NAME}" "${LABELS[@]}" --network none \
  -e RESTIC_REPOSITORY -e RESTIC_PASSWORD_FILE \
  -v "${BACKUP_TARGET}/restic:/repository:ro" \
  -v "${METADATA_ROOT}:/restore" \
  -v "${RESTIC_PASSWORD_FILE}:/run/secrets/restic_password:ro" \
  "${RESTIC_IMAGE}" restore "${RESTIC_SNAPSHOT_ID}" --no-lock --target /restore \
    --include /backup-set/metadata/aibox-backup-manifest-v1.json \
    --include /backup-set/metadata/product.pgdump \
    --include /backup-set/metadata/release-metadata.json >/dev/null \
  || fail "BACKUP_METADATA_RESTORE_FAILED"
MANIFEST="${METADATA_ROOT}/backup-set/metadata/aibox-backup-manifest-v1.json"
[[ "$(sha256_file "${MANIFEST}")" == "${BACKUP_MANIFEST_SHA256}" ]] \
  || fail "BACKUP_MANIFEST_DIGEST_MISMATCH"
install -m 600 /dev/null "${BACKUP_IDENTITY}"
python3 "${BACKUP_OPERATOR}" validate-backup \
  --target "${BACKUP_TARGET}" --manifest "${MANIFEST}" \
  --backup-run-id "${BACKUP_RUN_ID}" --policy-version "${POLICY_VERSION}" \
  "${BACKUP_FORBIDDEN_ARGS[@]}" \
  > "${BACKUP_IDENTITY}" || fail "BACKUP_IDENTITY_MISMATCH"
jq -e --arg sha "${BACKED_UP_PRODUCT_SHA}" --arg snapshot "${RESTIC_SNAPSHOT_ID}" \
  --arg tenant_id "${TENANT_ID}" --arg deployment_id "${DEPLOYMENT_ID}" \
  --arg schema "${EXPECTED_SCHEMA}" '
  .source_commit_sha == $sha and
  .restic_snapshot_id == $snapshot and
  .tenant_id == $tenant_id and
  .deployment_id == $deployment_id and
  .schema_revision == $schema and
  .deployment_mode == "CUSTOMER_OWNED_CLOUD_PRIVATE"
' "${BACKUP_IDENTITY}" >/dev/null || fail "BACKUP_IDENTITY_MISMATCH"
RESTORED_SOURCE_COMMIT_SHA="$(
  jq -er '.source_commit_sha | select(test("^[0-9a-f]{40}$"))' "${BACKUP_IDENTITY}"
)" || fail "BACKUP_IDENTITY_MISMATCH"
RESTORED_SOURCE_RELEASE="$(
  jq -er '.source_release | select(
    type == "string" and test("^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
  )' \
    "${BACKUP_IDENTITY}"
)" || fail "BACKUP_IDENTITY_MISMATCH"
[[ "${RESTORED_SOURCE_COMMIT_SHA}" == "${BACKED_UP_PRODUCT_SHA}" ]] \
  || fail "BACKUP_IDENTITY_MISMATCH"

CURRENT_STAGE="BACKUP_REPOSITORY_INTEGRITY_CHECK"
# shellcheck disable=SC2097,SC2098 # -e passes the container path; -v intentionally uses the host path
RESTIC_REPOSITORY=/repository RESTIC_PASSWORD_FILE=/run/secrets/restic_password \
run_owned_short_lived "${RESTIC_CHECK_NAME}" "${LABELS[@]}" --network none \
  -e RESTIC_REPOSITORY -e RESTIC_PASSWORD_FILE \
  -v "${BACKUP_TARGET}/restic:/repository:ro" \
  -v "${RESTIC_PASSWORD_FILE}:/run/secrets/restic_password:ro" \
  "${RESTIC_IMAGE}" check --no-lock --read-data >/dev/null \
  || fail "BACKUP_REPOSITORY_INTEGRITY_CHECK_FAILED"
CURRENT_STAGE="BACKUP_PAYLOAD_RESTORE"
# shellcheck disable=SC2097,SC2098 # -e passes the container path; -v intentionally uses the host path
RESTIC_REPOSITORY=/repository RESTIC_PASSWORD_FILE=/run/secrets/restic_password \
run_owned_short_lived "${BACKUP_RESTORE_NAME}" "${LABELS[@]}" --network none \
  -e RESTIC_REPOSITORY -e RESTIC_PASSWORD_FILE \
  -v "${BACKUP_TARGET}/restic:/repository:ro" \
  -v "${RESTORE_ROOT}:/restore" \
  -v "${RESTIC_PASSWORD_FILE}:/run/secrets/restic_password:ro" \
  "${RESTIC_IMAGE}" restore "${RESTIC_SNAPSHOT_ID}" --no-lock --target /restore >/dev/null \
  || fail "BACKUP_PAYLOAD_RESTORE_FAILED"
MANIFEST="${RESTORE_ROOT}/backup-set/metadata/aibox-backup-manifest-v1.json"
[[ "$(sha256_file "${MANIFEST}")" == "${BACKUP_MANIFEST_SHA256}" ]] \
  || fail "RESTORED_MANIFEST_DIGEST_MISMATCH"
CURRENT_STAGE="AUTHORITATIVE_ORIGINALS_STAGE"
stage_authoritative_originals
python3 "${BACKUP_OPERATOR}" render-recovery-env \
  --manifest "${MANIFEST}" --recovery-keyring "${RECOVERY_KEYRING_FILE}" \
  --output "${RECOVERY_ENV}" >/dev/null

POSTGRES_PASSWORD="$(openssl rand -hex 32)"
DIFY_ADMIN_PASSWORD="$(openssl rand -hex 32)"
install -m 600 /dev/null "${POSTGRES_ENV}"
install -m 600 /dev/null "${HELPER_ENV}"
{
  printf 'POSTGRES_DB=aibox_rebuild\nPOSTGRES_USER=aibox_rebuild\n'
  printf 'POSTGRES_PASSWORD=%s\n' "${POSTGRES_PASSWORD}"
} >> "${POSTGRES_ENV}"
write_helper_env
CURRENT_STAGE="DISPOSABLE_RESOURCE_CREATE"
PRODUCT_NETWORK_ID="$(docker_mutate network create --internal "${LABELS[@]}" "${PRODUCT_NETWORK}")" \
  || fail "DISPOSABLE_NETWORK_CREATE_FAILED"
record_owned_resource network "${PRODUCT_NETWORK}" "${PRODUCT_NETWORK_ID}" \
  || fail "RESOURCE_LEDGER_WRITE_FAILED"
PG_VOLUME_ID="$(docker_mutate volume create "${LABELS[@]}" "${PG_VOLUME}")" \
  || fail "DISPOSABLE_VOLUME_CREATE_FAILED"
record_owned_resource volume "${PG_VOLUME}" "${PG_VOLUME_ID}" \
  || fail "RESOURCE_LEDGER_WRITE_FAILED"
NORMALIZER_TOKENIZER_VOLUME_ID="$(docker_mutate volume create "${LABELS[@]}" "${NORMALIZER_TOKENIZER_VOLUME}")" \
  || fail "DISPOSABLE_VOLUME_CREATE_FAILED"
record_owned_resource volume "${NORMALIZER_TOKENIZER_VOLUME}" "${NORMALIZER_TOKENIZER_VOLUME_ID}" \
  || fail "RESOURCE_LEDGER_WRITE_FAILED"
DOCLING_ARTIFACTS_VOLUME_ID="$(docker_mutate volume create "${LABELS[@]}" "${DOCLING_ARTIFACTS_VOLUME}")" \
  || fail "DISPOSABLE_VOLUME_CREATE_FAILED"
record_owned_resource volume "${DOCLING_ARTIFACTS_VOLUME}" "${DOCLING_ARTIFACTS_VOLUME_ID}" \
  || fail "RESOURCE_LEDGER_WRITE_FAILED"
CURRENT_STAGE="NORMALIZER_ARTIFACT_PROVISION"
run_owned_short_lived "${NORMALIZER_INIT_NAME}" "${LABELS[@]}" \
  -e HF_HUB_OFFLINE=0 -e TRANSFORMERS_OFFLINE=1 \
  -e NORMALIZER_ARTIFACT_MANIFEST=/opt/aibox-normalizer/normalizer-artifacts.json \
  -e NORMALIZER_TOKENIZER_ROOT=/opt/aibox-normalizer/tokenizer \
  -e DOCLING_ARTIFACTS_ROOT=/opt/aibox-normalizer/docling \
  -v "${NORMALIZER_TOKENIZER_VOLUME}:/opt/aibox-normalizer/tokenizer" \
  -v "${DOCLING_ARTIFACTS_VOLUME}:/opt/aibox-normalizer/docling" \
  "${WORKER_IMAGE}" python -m app.normalizer_artifact_provisioner >/dev/null \
  || fail "NORMALIZER_ARTIFACT_PROVISION_FAILED"
PG_CONTAINER_ID="$(docker_mutate run -d --name "${PG_NAME}" --network "${PRODUCT_NETWORK}" "${LABELS[@]}" \
  --env-file "${POSTGRES_ENV}" -v "${PG_VOLUME}:/var/lib/postgresql/data" \
  "${POSTGRES_IMAGE}")" || fail "ISOLATED_POSTGRES_START_FAILED"
record_owned_resource container "${PG_NAME}" "${PG_CONTAINER_ID}" \
  || fail "RESOURCE_LEDGER_WRITE_FAILED"
for _ in $(seq 1 180); do
  docker exec "${PG_NAME}" pg_isready -U aibox_rebuild -d aibox_rebuild >/dev/null 2>&1 && break
  sleep 1
done
if ! docker exec "${PG_NAME}" pg_isready -U aibox_rebuild -d aibox_rebuild >/dev/null; then
  capture_disposable_postgres_failure || true
  fail "ISOLATED_POSTGRES_UNAVAILABLE"
fi
CURRENT_STAGE="PRODUCT_DATABASE_RESTORE"
docker_mutate cp "${RESTORE_ROOT}/backup-set/metadata/product.pgdump" "${PG_NAME}:/tmp/product.pgdump"
docker_mutate exec "${PG_NAME}" pg_restore --exit-on-error --single-transaction \
  --no-owner --no-privileges -U aibox_rebuild -d aibox_rebuild /tmp/product.pgdump
RESTORED_SCHEMA_REVISION="$(docker_mutate exec "${PG_NAME}" psql \
  -U aibox_rebuild -d aibox_rebuild -Atqc 'SELECT version_num FROM alembic_version')" \
  || fail "RESTORED_SCHEMA_UNAVAILABLE"
[[ "${RESTORED_SCHEMA_REVISION}" == "${EXPECTED_SCHEMA}" ]] \
  || fail "RESTORED_SCHEMA_MISMATCH"
CURRENT_STAGE="DISPOSABLE_CROSS_TENANT_FIXTURE"
seed_disposable_cross_tenant_actor
require_uuid "${CROSS_TENANT_MEMBERSHIP_ID}" "CROSS_TENANT_MEMBERSHIP_ID_INVALID"
CURRENT_STAGE="DISPOSABLE_DENIED_FIXTURE"
seed_disposable_denied_actor
require_uuid "${DENIED_MEMBERSHIP_ID}" "DENIED_MEMBERSHIP_ID_INVALID"

COMMON_ARGS=(
  --tenant-id "${TENANT_ID}"
  --deployment-id "${DEPLOYMENT_ID}"
  --knowledge-base-id "${KNOWLEDGE_BASE_ID}"
  --disposable-project-name "${PROJECT_NAME}"
)
if [[ "${UPLOAD_ONLY_COUNT}" == "1" ]]; then
  COMMON_ARGS+=(--upload-only-count "${UPLOAD_ONLY_COUNT}")
else
  COMMON_ARGS+=(--source-id "${SOURCE_ID}")
fi
CURRENT_STAGE="SOURCE_ACTOR_SCOPE_PREFLIGHT"
run_owned_short_lived "${PREFLIGHT_NAME}" --user 0:0 \
  --network "${PRODUCT_NETWORK}" "${LABELS[@]}" \
  --env-file "${RECOVERY_ENV}" --env-file "${HELPER_ENV}" \
  -v "${VALIDATOR}:/run/aibox-tools/validate-dify-knowledge-runtime-rebuild.py:ro" \
  --entrypoint python "${WORKER_IMAGE}" \
  /run/aibox-tools/validate-dify-knowledge-runtime-rebuild.py \
  --action PREFLIGHT "${COMMON_ARGS[@]}" \
  --authorized-membership-id "${AUTHORIZED_MEMBERSHIP_ID}" \
  --denied-membership-id "${DENIED_MEMBERSHIP_ID}" \
  --cross-tenant-membership-id "${CROSS_TENANT_MEMBERSHIP_ID}" \
  > "${PREFLIGHT_RESULT}" || fail "SOURCE_ACTOR_SCOPE_PREFLIGHT_FAILED"
jq -e '
  .status == "PASS" and
  .authorized_scope == "PASS" and
  .same_tenant_denied == "PASS" and
  .cross_tenant_actor == "PASS"
' "${PREFLIGHT_RESULT}" >/dev/null || fail "SOURCE_ACTOR_SCOPE_PREFLIGHT_FAILED"

DIFY_HTTP_PORT="$(allocate_loopback_port)"
DIFY_HTTPS_PORT="$(allocate_loopback_port)"
DIFY_PLUGIN_DEBUGGING_PORT="$(allocate_loopback_port)"
CURRENT_STAGE="FRESH_DIFY_START"
verify_pinned_docker_target || fail "DOCKER_TARGET_IDENTITY_MISMATCH"
AI_BOX_DIFY_RUNTIME_ROOT="${TEST_ROOT}/dify" \
AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${PROJECT_NAME}" \
AI_BOX_LOCAL_EMBEDDING_ENABLED="${LOCAL_EMBEDDING_ENABLED}" \
DIFY_HTTP_PORT="${DIFY_HTTP_PORT}" DIFY_HTTPS_PORT="${DIFY_HTTPS_PORT}" \
DIFY_PLUGIN_DEBUGGING_PORT="${DIFY_PLUGIN_DEBUGGING_PORT}" \
  bash "${ROOT_DIR}/scripts/dify-dev.sh" up >/dev/null
verify_pinned_docker_target || fail "DOCKER_TARGET_IDENTITY_MISMATCH"
DIFY_NETWORK="${PROJECT_NAME}_default"
docker network inspect "${DIFY_NETWORK}" >/dev/null 2>&1 || fail "DISPOSABLE_DIFY_NETWORK_UNAVAILABLE"
capture_disposable_dify_resources || fail "DISPOSABLE_DIFY_RESOURCE_OWNERSHIP_INVALID"
DISPOSABLE_DIFY_RESOURCE_FINGERPRINT="$(sha256_file "${DIFY_RESOURCE_STATE}")"

CURRENT_STAGE="PRODUCT_RUNTIME_REBUILD"
HELPER_CONTAINER_ID="$(docker_mutate run -d --name "${HELPER_NAME}" --user 0:0 --network "${PRODUCT_NETWORK}" \
  "${LABELS[@]}" --env-file "${RECOVERY_ENV}" --env-file "${HELPER_ENV}" \
  -v "${VALIDATOR}:/run/aibox-tools/validate-dify-knowledge-runtime-rebuild.py:ro" \
  -v "${ROOT_DIR}/scripts/reconcile-dify-integrated-bootstrap.py:/run/aibox-tools/reconcile-dify-integrated-bootstrap.py:ro" \
  -v "${ROOT_DIR}/scripts/rebuild-dify-knowledge-runtime-binding.py:/run/aibox-tools/rebuild-dify-knowledge-runtime-binding.py:ro" \
  -v "${ROOT_DIR}/scripts/replay-restored-upload-runtime.py:/run/aibox-tools/replay-restored-upload-runtime.py:ro" \
  -v "${ROOT_DIR}/scripts/ensure-pinned-dify-plugin.py:/run/aibox-tools/ensure-pinned-dify-plugin.py:ro" \
  -v "${ROOT_DIR}/scripts/ensure-pinned-dify-embedding.py:/run/aibox-tools/ensure-pinned-dify-embedding.py:ro" \
  -v "${ROOT_DIR}/scripts/migrate-dify-knowledge-runtime-profile.py:/run/aibox-tools/migrate-dify-knowledge-runtime-profile.py:ro" \
  -v "${CANDIDATE_APP_DIR}:/app/app:ro" \
  -v "${TEST_ROOT}:/run/rebuild" \
  -v "${NORMALIZER_TOKENIZER_VOLUME}:/opt/aibox-normalizer/tokenizer:ro" \
  -v "${DOCLING_ARTIFACTS_VOLUME}:/opt/aibox-normalizer/docling:ro" \
  --entrypoint sleep "${WORKER_IMAGE}" infinity)" || fail "REBUILD_HELPER_START_FAILED"
record_owned_resource container "${HELPER_NAME}" "${HELPER_CONTAINER_ID}" \
  || fail "RESOURCE_LEDGER_WRITE_FAILED"
docker_mutate network connect "${DIFY_NETWORK}" "${HELPER_NAME}"
verify_candidate_product_code_provenance || fail "CANDIDATE_PRODUCT_CODE_PROVENANCE_MISMATCH"

docker_mutate exec "${HELPER_NAME}" python /run/aibox-tools/validate-dify-knowledge-runtime-rebuild.py \
  --action INVENTORY "${COMMON_ARGS[@]}" --state-output /run/rebuild/baseline.json \
  >/dev/null || fail "BASELINE_INVENTORY_FAILED"

OLD_BINDING_ID="$(jq -r '.runtime_binding_id' "${BASELINE_STATE}")"
OLD_GENERATION_ID="$(jq -r '.runtime_generation_id' "${BASELINE_STATE}")"
OLD_DATASET_ID="$(jq -r '.runtime_dataset_id' "${BASELINE_STATE}")"
OLD_CREDENTIAL_REF="$(jq -r '.runtime_credential_ref' "${BASELINE_STATE}")"

docker_mutate exec "${HELPER_NAME}" python /run/aibox-tools/reconcile-dify-integrated-bootstrap.py \
  --tenant-id "${TENANT_ID}" --deployment-id "${DEPLOYMENT_ID}" \
  --deployment-mode CUSTOMER_OWNED_CLOUD_PRIVATE --environment DEVELOPMENT \
  --runtime DIFY --runtime-version 1.17.0 --runtime-base-url http://api:5001 \
  > "${BOOTSTRAP_RESULT}" 2> "${BOOTSTRAP_RESULT}.stderr" || fail_operator_receipt "${BOOTSTRAP_RESULT}" "BOOTSTRAP_FAILED" "${BOOTSTRAP_RESULT}.stderr"
if [[ "${DATASET_PROFILE}" == "multilingual-v1" ]]; then
  CURRENT_STAGE="PINNED_EMBEDDING_RESTORE"
  docker_mutate exec "${HELPER_NAME}" python /run/aibox-tools/ensure-pinned-dify-plugin.py \
    >/dev/null || fail "PINNED_MODEL_PLUGIN_RESTORE_FAILED"
  docker_mutate exec -e AI_BOX_DIFY_EMBEDDING_BASE_URL=http://embedding:11434 \
    "${HELPER_NAME}" python /run/aibox-tools/ensure-pinned-dify-embedding.py \
    >/dev/null || fail "PINNED_EMBEDDING_RESTORE_FAILED"
fi
docker_mutate exec "${HELPER_NAME}" python /run/aibox-tools/rebuild-dify-knowledge-runtime-binding.py \
  --tenant-id "${TENANT_ID}" --deployment-id "${DEPLOYMENT_ID}" \
  --knowledge-base-id "${KNOWLEDGE_BASE_ID}" \
  --expected-active-binding-id "${OLD_BINDING_ID}" \
  --expected-active-generation-id "${OLD_GENERATION_ID}" \
  --expected-active-dataset-id "${OLD_DATASET_ID}" \
  --expected-active-credential-ref "${OLD_CREDENTIAL_REF}" \
  --runtime DIFY --runtime-version 1.17.0 --runtime-base-url http://api:5001 \
  --dataset-profile "${DATASET_PROFILE}" \
  --deployment-mode CUSTOMER_OWNED_CLOUD_PRIVATE --environment DEVELOPMENT \
  > "${REBUILD_RESULT}" || fail "REPLACEMENT_OPERATOR_STOPPED"
docker_mutate exec "${HELPER_NAME}" python /run/aibox-tools/validate-dify-knowledge-runtime-rebuild.py \
  --action INVENTORY "${COMMON_ARGS[@]}" --allow-no-ready-mappings \
  --state-output /run/rebuild/post-binding.json >/dev/null || fail "POST_BINDING_INVENTORY_FAILED"

NEW_BINDING_ID="$(jq -r '.runtime_binding_id' "${POST_BINDING_STATE}")"
NEW_GENERATION_ID="$(jq -r '.runtime_generation_id' "${POST_BINDING_STATE}")"
NEW_DATASET_ID="$(jq -r '.runtime_dataset_id' "${POST_BINDING_STATE}")"
NEW_CREDENTIAL_REF="$(jq -r '.runtime_credential_ref' "${POST_BINDING_STATE}")"
if [[ "${UPLOAD_ONLY_COUNT}" == "1" ]]; then
  CURRENT_STAGE="UPLOAD_DERIVED_REPLAY"
  docker_mutate exec "${HELPER_NAME}" python /run/aibox-tools/replay-restored-upload-runtime.py \
    --tenant-id "${TENANT_ID}" --deployment-id "${DEPLOYMENT_ID}" \
    --knowledge-base-id "${KNOWLEDGE_BASE_ID}" \
    --expected-active-binding-id "${OLD_BINDING_ID}" \
    --expected-active-generation-id "${OLD_GENERATION_ID}" \
    --expected-active-dataset-id "${OLD_DATASET_ID}" \
    --expected-active-credential-ref "${OLD_CREDENTIAL_REF}" \
    --replacement-binding-id "${NEW_BINDING_ID}" \
    --replacement-generation-id "${NEW_GENERATION_ID}" \
    --replacement-dataset-id "${NEW_DATASET_ID}" \
    --replacement-credential-ref "${NEW_CREDENTIAL_REF}" \
    --upload-only-count "${UPLOAD_ONLY_COUNT}" \
    > "${REPLAY_RESULT}" || fail_operator_receipt "${REPLAY_RESULT}" "UPLOAD_REPLAY_FAILED"
  jq -e '.status == "UPLOAD_REPLAY_COMPLETE_PENDING_ACL_PROBE" and .replay_count == 2' \
    "${REPLAY_RESULT}" >/dev/null || fail "UPLOAD_REPLAY_RESULT_INVALID"
else
OPERATION_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
RECONCILE_ARGS=(
  --operation-id "${OPERATION_ID}"
  --tenant-id "${TENANT_ID}"
  --deployment-id "${DEPLOYMENT_ID}"
  --knowledge-base-id "${KNOWLEDGE_BASE_ID}"
  --source-id "${SOURCE_ID}"
  --source-type GOOGLE_DRIVE
  --runtime-binding-id "${NEW_BINDING_ID}"
  --runtime-type DIFY
  --runtime-generation-id "${NEW_GENERATION_ID}"
  --runtime-dataset-id "${NEW_DATASET_ID}"
)
docker_mutate exec "${HELPER_NAME}" python -m app.connector_runtime_reconciliation \
  --action INVENTORY "${RECONCILE_ARGS[@]}" > "${RECONCILE_INVENTORY}" \
  || fail_operator_receipt "${RECONCILE_INVENTORY}" "RECONCILE_INVENTORY_FAILED"
REQUEST_FINGERPRINT="$(jq -r '.request_fingerprint' "${RECONCILE_INVENTORY}")"
ACTIVE_COUNT="$(jq -r '.active_document_version_ids | length' "${BASELINE_STATE}")"
jq -e --argjson count "${ACTIVE_COUNT}" \
  '.status == "PASS" and .needs_reconcile == $count and .already_ready == 0' \
  "${RECONCILE_INVENTORY}" >/dev/null || fail "RECONCILE_INVENTORY_INVALID"

docker_mutate exec -e "AI_BOX_CONNECTOR_RUNTIME_RECONCILE_AUTHORIZATION=AUTHORIZE_CONNECTOR_RUNTIME_RECONCILE:${OPERATION_ID}" \
  "${HELPER_NAME}" python -m app.connector_runtime_reconciliation \
  --action RECONCILE "${RECONCILE_ARGS[@]}" \
  --expected-request-fingerprint "${REQUEST_FINGERPRINT}" \
  --runtime-base-url http://api:5001 \
  --source-commit-sha "${RESTORED_SOURCE_COMMIT_SHA}" \
  > "${RECONCILE_RESULT}" || fail_operator_receipt "${RECONCILE_RESULT}" "RECONCILE_FAILED"
docker_mutate exec -e "AI_BOX_CONNECTOR_RUNTIME_RECONCILE_AUTHORIZATION=AUTHORIZE_CONNECTOR_RUNTIME_RECONCILE:${OPERATION_ID}" \
  "${HELPER_NAME}" python -m app.connector_runtime_reconciliation \
  --action RECONCILE "${RECONCILE_ARGS[@]}" \
  --expected-request-fingerprint "${REQUEST_FINGERPRINT}" \
  --runtime-base-url http://api:5001 \
  --source-commit-sha "${RESTORED_SOURCE_COMMIT_SHA}" \
  > "${RECONCILE_REPEAT_RESULT}" || fail "RECONCILE_REPEAT_FAILED"
jq -e --argjson count "${ACTIVE_COUNT}" \
  '.status == "PASS" and .reconciled == 0 and .already_ready == $count' \
  "${RECONCILE_REPEAT_RESULT}" >/dev/null || fail "RECONCILE_NOT_IDEMPOTENT"
fi

CURRENT_STAGE="ACL_CITATION_PROBE"
IDEMPOTENCE_ARG="--idempotent-reconcile-pass"
if [[ "${UPLOAD_ONLY_COUNT}" == "1" ]]; then
  IDEMPOTENCE_ARG="--idempotent-upload-replay-pass"
fi
docker_mutate exec "${HELPER_NAME}" python /run/aibox-tools/validate-dify-knowledge-runtime-rebuild.py \
  --action PROBE "${COMMON_ARGS[@]}" --baseline-state /run/rebuild/baseline.json \
  --authorized-membership-id "${AUTHORIZED_MEMBERSHIP_ID}" \
  --denied-membership-id "${DENIED_MEMBERSHIP_ID}" \
  --cross-tenant-membership-id "${CROSS_TENANT_MEMBERSHIP_ID}" \
  --runtime-base-url http://api:5001 --probe-query "${PROBE_QUERY}" \
  "${IDEMPOTENCE_ARG}" > "${PROBE_RESULT}"
jq -e --arg upload "${UPLOAD_ONLY_COUNT}" '
  if $upload == "1" then .idempotent_upload_replay == "PASS"
  else .idempotent_reconcile == "PASS" end
' "${PROBE_RESULT}" >/dev/null || fail "PROBE_IDEMPOTENCE_INVALID"
jq -e '
  .status == "PASS" and
  .authorized_retrieval == "PASS" and
  .same_tenant_denied == "PASS_RUNTIME_NOT_CALLED" and
  .cross_tenant_denied == "PASS_RUNTIME_NOT_CALLED" and
  .citation_integrity == "PASS" and
  (.idempotent_reconcile == "PASS" or .idempotent_upload_replay == "PASS")
' "${PROBE_RESULT}" >/dev/null || fail "PROBE_RESULT_INVALID"

CURRENT_STAGE="PRODUCT_RUNTIME_HEALTH"
start_health_services
PRODUCT_HEALTH_CHECKS="$(probe_health_endpoint \
  "http://127.0.0.1:8000" "/api/v1/health" "database,keycloak" 180 2)" \
  || fail "PRODUCT_HEALTH_PROBE_FAILED"
RUNTIME_HEALTH_CHECKS="$(probe_health_endpoint \
  "http://127.0.0.1:8000" "/api/v1/runtime/health" "dify,model_compliance" 180 2)" \
  || fail "RUNTIME_HEALTH_PROBE_FAILED"

verify_disposable_dify_resources || fail "DISPOSABLE_DIFY_RESOURCE_OWNERSHIP_INVALID"
ORCHESTRATOR_SHA256="$(sha256_file "${BASH_SOURCE[0]}")"
VALIDATOR_SHA256="$(sha256_file "${VALIDATOR}")"
CLOSED_RESULT="$(jq -c \
  --arg test_id "${TEST_ID}" \
  --arg orchestrator_sha256 "${ORCHESTRATOR_SHA256}" \
  --arg validator_sha256 "${VALIDATOR_SHA256}" \
  --arg backup_run_id "${BACKUP_RUN_ID}" \
  --arg restic_snapshot_id "${RESTIC_SNAPSHOT_ID}" \
  --arg backup_manifest_sha256 "${BACKUP_MANIFEST_SHA256}" \
  --arg backed_up_product_sha "${BACKED_UP_PRODUCT_SHA}" \
  --arg restored_source_release "${RESTORED_SOURCE_RELEASE}" \
  --arg live_deployed_sha "${LIVE_DEPLOYED_SHA}" \
  --arg dify_version "${DIFY_VERSION}" \
  --arg dify_commit "${DIFY_COMMIT}" \
  --arg docker_daemon_id "${PINNED_DOCKER_DAEMON_ID}" \
  --arg running_manifest_sha256 "${LIVE_RUNNING_MANIFEST_SHA256}" \
  --arg api_image_id "${LIVE_API_IMAGE}" \
  --arg worker_image_id "${WORKER_IMAGE}" \
  --arg keycloak_fixture_image_id "${LIVE_KEYCLOAK_IMAGE}" \
  --argjson product_health_checks "${PRODUCT_HEALTH_CHECKS}" \
  --argjson runtime_health_checks "${RUNTIME_HEALTH_CHECKS}" \
  --arg schema_revision "${LIVE_SCHEMA_REVISION}" \
  --arg live_resource_snapshot_sha256 "${LIVE_RESOURCE_BEFORE}" \
  --arg short_lived_resource_plan_fingerprint "${SHORT_LIVED_RESOURCE_PLAN_FINGERPRINT}" \
  --arg dify_resource_fingerprint "${DISPOSABLE_DIFY_RESOURCE_FINGERPRINT}" \
  --arg candidate_connector_runtime_reconciliation_sha256 "${CANDIDATE_CONNECTOR_RUNTIME_RECONCILIATION_SHA256}" '
  . + {
    test_id: $test_id,
    orchestrator_sha256: $orchestrator_sha256,
    validator_sha256: $validator_sha256,
    backup_run_id: $backup_run_id,
    restic_snapshot_id: $restic_snapshot_id,
    backup_manifest_sha256: $backup_manifest_sha256,
    backed_up_product_sha: $backed_up_product_sha,
    restored_source_release: $restored_source_release,
    live_deployed_sha: $live_deployed_sha,
    dify_version: $dify_version,
    dify_commit: $dify_commit,
    docker_daemon_id: $docker_daemon_id,
    running_manifest_sha256: $running_manifest_sha256,
    api_image_id: $api_image_id,
    worker_image_id: $worker_image_id,
    keycloak_fixture_image_id: $keycloak_fixture_image_id,
    product_health: "PASS",
    product_health_checks: $product_health_checks,
    runtime_health: "PASS",
    runtime_health_checks: $runtime_health_checks,
    schema_revision: $schema_revision,
    live_resource_snapshot_sha256: $live_resource_snapshot_sha256,
    short_lived_resource_plan_fingerprint: $short_lived_resource_plan_fingerprint,
    disposable_dify_resource_fingerprint: $dify_resource_fingerprint,
    candidate_connector_runtime_reconciliation_sha256: $candidate_connector_runtime_reconciliation_sha256,
    candidate_product_code_source: "VERIFIED_BUNDLE_READONLY_MOUNT",
    cleanup: "PASS",
    live_resource_identity: "PASS",
    credential_custody: "PASS",
    scope: "TECHNICAL_VALIDATION_ONLY",
    runtime_rebuild_acceptance: "NOT_CLAIMED",
    paid_pilot_ready: "NOT_CLAIMED"
  }
' "${PROBE_RESULT}")"
CURRENT_STAGE="OWNED_RESOURCE_CLEANUP"
write_success_pending_result || fail "RESULT_PENDING_WRITE_FAILED"
cleanup || fail "CLEANUP_OWNERSHIP_INVALID"

CURRENT_STAGE="POST_CLEANUP_INVARIANTS"
LIVE_RESOURCE_AFTER="$(live_resource_snapshot)" || fail "LIVE_RESOURCE_SNAPSHOT_FAILED"
[[ "${LIVE_RESOURCE_AFTER}" == "${LIVE_RESOURCE_BEFORE}" ]] \
  || fail "LIVE_RESOURCE_IDENTITY_CHANGED"
[[ "$(sha256_file "${RESTIC_PASSWORD_FILE}")" == "${RESTIC_PASSWORD_SHA_BEFORE}" ]] \
  || fail "RESTIC_PASSWORD_CUSTODY_CHANGED"
[[ "$(sha256_file "${RECOVERY_KEYRING_FILE}")" == "${RECOVERY_KEYRING_SHA_BEFORE}" ]] \
  || fail "RECOVERY_KEYRING_CUSTODY_CHANGED"
assert_no_owned_resources || fail "ISOLATED_OWNED_RESOURCE_REMAINS"
CURRENT_DIFY_RESOURCES="$(dify_resource_inventory)" \
  || fail "ISOLATED_DIFY_RESOURCE_QUERY_FAILED"
[[ -z "${CURRENT_DIFY_RESOURCES}" ]] || fail "ISOLATED_DIFY_RESOURCE_REMAINS"

CURRENT_STAGE="RESULT_PERSISTENCE"
remove_test_root || fail "SCRATCH_CLEANUP_FAILED"
finalize_success_result "${CLOSED_RESULT}" || fail "RESULT_FINALIZE_FAILED"
trap - EXIT INT TERM

printf 'DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD_TECHNICAL_VALIDATION=PASS\n'
printf 'RESTORED_PRODUCT_TO_FRESH_DIFY_KNOWLEDGE_PATH=PASS\n'
if [[ "${UPLOAD_ONLY_COUNT}" == "1" ]]; then
  printf 'UPLOAD_DERIVED_MAPPING_REBUILD=PASS\n'
else
  printf 'GOOGLE_DRIVE_DERIVED_MAPPING_REBUILD=PASS\n'
fi
printf 'ACL_AND_CITATION_TECHNICAL_REGRESSION=PASS\n'
printf 'RUNTIME_REBUILD_ACCEPTANCE=NOT_CLAIMED\n'
printf 'PAID_PILOT_READY=NOT_CLAIMED\n'
printf 'AI_BOX_RUNTIME_REBUILD_RESULT=%s\n' "${RESULT_FILE}"
}

main() {
  [[ $# -eq 0 ]] || fail "ARGUMENTS_INVALID"
  [[ "$(id -u)" == "0" ]] || fail "ROOT_REQUIRED"
  [[ "${AI_BOX_RUNTIME_REBUILD_AUTHORIZATION:-}" == "${AUTHORIZATION}" ]] \
    || fail "AUTHORIZATION_REQUIRED"
  validate_target_profile
  for command in python3 realpath sha256sum awk; do
    command -v "${command}" >/dev/null 2>&1 || fail "MISSING_COMMAND_${command}"
  done
  validate_candidate_product_code
  [[ -f "${BACKUP_LOCK_HELPER}" && ! -L "${BACKUP_LOCK_HELPER}" ]] \
    || fail "BACKUP_LOCK_HELPER_INVALID"
  run_under_authoritative_backup_lock
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
