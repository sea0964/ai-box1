#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_FILE="${ROOT_DIR}/deploy/cloud-private/compose.preprod.yaml"
PROJECT_NAME="${AI_BOX_COMBINED_PROJECT_NAME:-aibox-customer-preprod}"
if [[ -n "${AI_BOX_COMBINED_PROJECT_NAME:-}" ]] &&
   [[ ! "${PROJECT_NAME}" =~ ^aibox-restore-drill-[a-z0-9]{6,24}$ ]]; then
  printf 'AI_BOX_COMBINED_RESTORE:FAIL:AI_BOX_COMBINED_PROJECT_NAME_INVALID\n' >&2
  exit 2
fi
RUNTIME_ENV="${ROOT_DIR}/deploy/runtime.env"
TEST_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/aibox-combined-restore.XXXXXXXX")"
TEST_ROOT="$(cd "${TEST_ROOT}" && pwd -P)"
SOURCE_STATE_ROOT="${TEST_ROOT}/source-state"
POSTGRES_SOCKET_DIR="${SOURCE_STATE_ROOT}/postgres-socket"
if [[ -n "${AI_BOX_COMBINED_RESULT_ROOT:-}" ]]; then
  [[ ! -e "${AI_BOX_COMBINED_RESULT_ROOT}" ]] || {
    printf 'AI_BOX_COMBINED_RESTORE:FAIL:RESULT_ROOT_EXISTS\n' >&2
    exit 2
  }
  mkdir -m 700 "${AI_BOX_COMBINED_RESULT_ROOT}"
  RESULT_ROOT="$(cd "${AI_BOX_COMBINED_RESULT_ROOT}" && pwd -P)"
else
  RESULT_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/aibox-combined-result.XXXXXXXX")"
  RESULT_ROOT="$(cd "${RESULT_ROOT}" && pwd -P)"
fi
ENV_FILE="${TEST_ROOT}/source.env"
TARGET="${TEST_ROOT}/customer-target"
RECOVERY_DIR="${TEST_ROOT}/independent-recovery"
LOCK_FILE="${TEST_ROOT}/operator.lock"
RESTIC_PASSWORD_FILE="${RECOVERY_DIR}/restic-password"
RECOVERY_KEYRING_FILE="${RECOVERY_DIR}/secret-recovery-keyring.json"
OIDC_CREDENTIAL_FILE="${RECOVERY_DIR}/restore-oidc.json"
HUMAN_CREDENTIAL_FILE="${RECOVERY_DIR}/restore-human.json"
SENTINEL_FILE="${RECOVERY_DIR}/restore-sentinel.json"
CREATED_DIFY_NETWORK=0
SOURCE_PROJECT_OWNED=0

fail() {
  printf 'AI_BOX_COMBINED_RESTORE:FAIL:%s\n' "$1" >&2
  exit 2
}

source_compose() {
  local compose_env="$1"
  shift
  AI_BOX_POSTGRES_SOCKET_DIR="${POSTGRES_SOCKET_DIR}" \
  AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${PROJECT_NAME}-dify" \
    docker compose --env-file "${compose_env}" -p "${PROJECT_NAME}" -f "${COMPOSE_FILE}" "$@"
}

cleanup() {
  local cleanup_env="${ENV_FILE}"
  [[ -f "${cleanup_env}" ]] || cleanup_env="${TEST_ROOT}/source.env.deliberately-unavailable"
  if [[ "${SOURCE_PROJECT_OWNED}" == "1" ]]; then
    if [[ -f "${cleanup_env}" ]]; then
      source_compose "${cleanup_env}" down -v --remove-orphans >/dev/null 2>&1 || true
    fi
  fi
  if [[ "${CREATED_DIFY_NETWORK}" == "1" ]]; then
    docker network rm "${PROJECT_NAME}-dify_default" >/dev/null 2>&1 || true
  fi
  case "${TEST_ROOT}" in
    /private/var/folders/*/T/aibox-combined-restore.*|/private/tmp/aibox-combined-restore.*|/tmp/aibox-combined-restore.*)
      chmod -R u+rwX "${TEST_ROOT}" >/dev/null 2>&1 || true
      rm -rf -- "${TEST_ROOT}"
      ;;
    *) printf 'AI_BOX_COMBINED_RESTORE:REFUSED_UNSAFE_TEMP_CLEANUP\n' >&2 ;;
  esac
  printf 'AI_BOX_COMBINED_RESTORE:RESULT_ROOT:%s\n' "${RESULT_ROOT}"
}
trap cleanup EXIT INT TERM

# shellcheck disable=SC1090
source "${RUNTIME_ENV}"
for command in docker openssl jq python3 git; do
  command -v "${command}" >/dev/null 2>&1 || fail "MISSING_COMMAND_${command}"
done
install -d -m 0700 "${SOURCE_STATE_ROOT}"
docker run --rm --network none \
  -v "${SOURCE_STATE_ROOT}:/state" \
  --entrypoint sh "${POSTGRES_IMAGE}" \
  -c 'install -d -m 0770 -o "$(id -u postgres)" -g "$(id -g postgres)" /state/postgres-socket'
[[ -d "${POSTGRES_SOCKET_DIR}" && ! -L "${POSTGRES_SOCKET_DIR}" ]] \
  || fail "POSTGRES_SOCKET_DIR_INVALID"
if docker ps -a --format '{{.Names}}' | grep -q "^${PROJECT_NAME}-"; then
  fail "SOURCE_PROJECT_ALREADY_EXISTS"
fi
if docker volume ls --format '{{.Name}}' | grep -q "^${PROJECT_NAME}_"; then
  fail "SOURCE_VOLUME_ALREADY_EXISTS"
fi
SOURCE_PROJECT_OWNED=1

mkdir -m 700 "${RECOVERY_DIR}"
MASTER_KEY="$(openssl rand -base64 32 | tr '+/' '-_' | tr -d '=\n')"
POSTGRES_PASSWORD="$(openssl rand -hex 32)"
BOOTSTRAP_TOKEN="$(openssl rand -hex 32)"
KEYCLOAK_ADMIN_PASSWORD="$(openssl rand -hex 32)"
OIDC_CLIENT_SECRET="$(openssl rand -hex 32)"
HUMAN_PASSWORD="$(openssl rand -hex 32)"
DIFY_SMOKE_ADMIN_PASSWORD="$(openssl rand -hex 32)"
GOOGLE_OAUTH_CLIENT_SECRET="$(openssl rand -hex 32)"
TENANT_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
DEPLOYMENT_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
SOURCE_COMMIT_SHA="$(git -C "${ROOT_DIR}" rev-parse HEAD)"

install -m 600 /dev/null "${ENV_FILE}"
{
  printf 'APP_VERSION=0.1.0-restore-drill\n'
  printf 'POSTGRES_IMAGE=%s\nKEYCLOAK_IMAGE=%s\nCADDY_IMAGE=%s\nRESTIC_IMAGE=%s\n' \
    "${POSTGRES_IMAGE}" "${KEYCLOAK_IMAGE}" "${CADDY_IMAGE}" "${RESTIC_IMAGE}"
  printf 'POSTGRES_DB=aibox\nPOSTGRES_USER=aibox\nPOSTGRES_PASSWORD=%s\n' "${POSTGRES_PASSWORD}"
  printf 'BOOTSTRAP_TOKEN=%s\nSECRETSTORE_MASTER_KEY=%s\n' "${BOOTSTRAP_TOKEN}" "${MASTER_KEY}"
  printf 'KC_BOOTSTRAP_ADMIN_USERNAME=aibox-admin\nKC_BOOTSTRAP_ADMIN_PASSWORD=%s\n' "${KEYCLOAK_ADMIN_PASSWORD}"
  printf 'KEYCLOAK_PUBLIC_ORIGIN=http://localhost:8081\n'
  printf 'KEYCLOAK_ISSUER=http://localhost:8081/realms/aibox\n'
  printf 'AI_BOX_PUBLIC_ORIGIN=http://localhost:8080\n'
  printf 'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN=http://localhost:8081\n'
  printf 'AI_BOX_SOURCE_COMMIT_SHA=%s\n' "${SOURCE_COMMIT_SHA}"
  printf 'AI_BOX_LINE_HANDOFF_ENABLED=false\n'
  printf 'AI_BOX_LINE_HANDOFF_KEY_POLICY_JSON={"v1":null}\n'
  printf 'AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE=0\nAI_BOX_LINE_HANDOFF_CONFIG_GENERATION=1\n'
  printf 'GOOGLE_OAUTH_CLIENT_ID=combined-restore.invalid.apps.googleusercontent.com\n'
  printf 'GOOGLE_OAUTH_CLIENT_SECRET=%s\n' "${GOOGLE_OAUTH_CLIENT_SECRET}"
  printf 'DIFY_SMOKE_ADMIN_PASSWORD=%s\n' "${DIFY_SMOKE_ADMIN_PASSWORD}"
  printf 'CADDY_HTTP_PORT=%s\nKEYCLOAK_HTTP_PORT=%s\nDIFY_HTTP_PORT=%s\n' \
    "${AI_BOX_COMBINED_CADDY_HTTP_PORT:-18080}" \
    "${AI_BOX_COMBINED_KEYCLOAK_HTTP_PORT:-18081}" \
    "${AI_BOX_COMBINED_DIFY_HTTP_PORT:-18082}"
  printf 'AI_BOX_RECOVERY_RESULT_ROOT=%s\n' "${RESULT_ROOT}"
} >> "${ENV_FILE}"

install -m 600 /dev/null "${RESTIC_PASSWORD_FILE}"
openssl rand -hex 32 > "${RESTIC_PASSWORD_FILE}"
python3 - "${RECOVERY_KEYRING_FILE}" "${MASTER_KEY}" <<'PY'
import json, os, sys
path, key = sys.argv[1:]
payload = json.dumps(
    {"current_key_version": "v1", "keys": {"v1": key}},
    sort_keys=True,
    separators=(",", ":"),
).encode("ascii")
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "wb") as target:
    target.write(payload)
PY

if ! docker network inspect "${PROJECT_NAME}-dify_default" >/dev/null 2>&1; then
  docker network create "${PROJECT_NAME}-dify_default" >/dev/null
  CREATED_DIFY_NETWORK=1
fi
source_compose "${ENV_FILE}" build aibox-api queue-init >/dev/null
source_compose "${ENV_FILE}" up -d postgres keycloak queue-init aibox-api >/dev/null
bash "${ROOT_DIR}/scripts/verify-restore-cleanup-ownership.sh"

KC_CONTAINER="$(source_compose "${ENV_FILE}" ps -q keycloak)"
API_CONTAINER="$(source_compose "${ENV_FILE}" ps -q aibox-api)"
[[ -n "${KC_CONTAINER}" && -n "${API_CONTAINER}" ]] || fail "SOURCE_CONTAINERS_MISSING"
for _ in $(seq 1 90); do
  docker exec "${API_CONTAINER}" python -c \
    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=3).read()" \
    >/dev/null 2>&1 && break
  sleep 1
done
docker exec "${API_CONTAINER}" python -c \
  "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=3).read()" \
  >/dev/null || fail "SOURCE_GATEWAY_NOT_HEALTHY"

docker exec "${KC_CONTAINER}" /opt/keycloak/bin/kcadm.sh config credentials \
  --server http://127.0.0.1:8080 --realm master --user aibox-admin \
  --password "${KEYCLOAK_ADMIN_PASSWORD}" >/dev/null
docker exec "${KC_CONTAINER}" /opt/keycloak/bin/kcadm.sh create clients -r aibox \
  -s clientId=ai-box-restore-test -s enabled=true -s publicClient=false \
  -s serviceAccountsEnabled=true -s standardFlowEnabled=false \
  -s directAccessGrantsEnabled=false -s secret="${OIDC_CLIENT_SECRET}" >/dev/null
CLIENT_UUID="$(docker exec "${KC_CONTAINER}" /opt/keycloak/bin/kcadm.sh get clients -r aibox \
  -q clientId=ai-box-restore-test --fields id | jq -r '.[0].id')"
[[ "${CLIENT_UUID}" =~ ^[0-9a-f-]{36}$ ]] || fail "OIDC_CLIENT_UUID_INVALID"
docker exec "${KC_CONTAINER}" /opt/keycloak/bin/kcadm.sh create \
  "clients/${CLIENT_UUID}/protocol-mappers/models" -r aibox \
  -s name=restore-test-audience -s protocol=openid-connect \
  -s protocolMapper=oidc-audience-mapper \
  -s 'config."included.client.audience"=ai-box-web' \
  -s 'config."access.token.claim"=true' >/dev/null
SERVICE_SUBJECT="$(docker exec "${KC_CONTAINER}" /opt/keycloak/bin/kcadm.sh get \
  "clients/${CLIENT_UUID}/service-account-user" -r aibox | jq -r '.id')"
[[ "${SERVICE_SUBJECT}" =~ ^[0-9a-f-]{36}$ ]] || fail "SERVICE_SUBJECT_INVALID"
docker exec "${KC_CONTAINER}" /opt/keycloak/bin/kcadm.sh create users -r aibox \
  -s username=restore-human -s enabled=true \
  -s email=restore-human@example.invalid -s firstName=Restore -s lastName=Human \
  -s emailVerified=true >/dev/null
HUMAN_SUBJECT="$(docker exec "${KC_CONTAINER}" /opt/keycloak/bin/kcadm.sh get users \
  -r aibox -q username=restore-human --fields id | jq -r '.[0].id')"
[[ "${HUMAN_SUBJECT}" =~ ^[0-9a-f-]{36}$ ]] || fail "HUMAN_SUBJECT_INVALID"
docker exec "${KC_CONTAINER}" /opt/keycloak/bin/kcadm.sh set-password -r aibox \
  --userid "${HUMAN_SUBJECT}" --new-password "${HUMAN_PASSWORD}" >/dev/null
python3 - "${OIDC_CREDENTIAL_FILE}" "${OIDC_CLIENT_SECRET}" <<'PY'
import json, os, sys
path, secret = sys.argv[1:]
payload = json.dumps(
    {"client_id": "ai-box-restore-test", "client_secret": secret, "realm": "aibox"},
    sort_keys=True,
    separators=(",", ":"),
).encode("ascii")
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "wb") as target:
    target.write(payload)
PY

FIXTURE_RESULT="$(docker exec -i "${API_CONTAINER}" python /dev/stdin \
  --tenant-id "${TENANT_ID}" --deployment-id "${DEPLOYMENT_ID}" \
  --provider-subject "${SERVICE_SUBJECT}" --issuer http://localhost:8081/realms/aibox \
  --human-provider-subject "${HUMAN_SUBJECT}" \
  < "${ROOT_DIR}/scripts/prepare-restore-drill-fixture.py")"
HUMAN_USER_ID="$(jq -er '.human_user_id' <<<"${FIXTURE_RESULT}")"
KNOWLEDGE_BASE_ID="$(jq -er '.knowledge_base_id' <<<"${FIXTURE_RESULT}")"
python3 - "${HUMAN_CREDENTIAL_FILE}" "${HUMAN_PASSWORD}" "${HUMAN_USER_ID}" "${KNOWLEDGE_BASE_ID}" <<'PY'
import json, os, sys
path, password, user_id, knowledge_base_id = sys.argv[1:]
payload = json.dumps(
    {"username": "restore-human", "password": password,
     "expected_user_id": user_id, "expected_knowledge_base_id": knowledge_base_id},
    sort_keys=True, separators=(",", ":"),
).encode("ascii")
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "wb") as target:
    target.write(payload)
PY
install -m 600 "${HUMAN_CREDENTIAL_FILE}" "${RESULT_ROOT}/restore-human-credentials.json"

COMMON_ENV=(
  AI_BOX_PREPROD_ENV_FILE="${ENV_FILE}"
  AI_BOX_PREPROD_STATE_ROOT="${SOURCE_STATE_ROOT}"
  AI_BOX_PREPROD_COMPOSE_PROJECT_NAME="${PROJECT_NAME}"
  AI_BOX_PREPROD_DIFY_COMPOSE_PROJECT_NAME="${PROJECT_NAME}-dify"
  AI_BOX_BACKUP_LOCK_FILE="${LOCK_FILE}"
  RESTIC_PASSWORD_FILE="${RESTIC_PASSWORD_FILE}"
  AI_BOX_RECOVERY_RESULT_ROOT="${RESULT_ROOT}"
)
env "${COMMON_ENV[@]}" bash "${ROOT_DIR}/scripts/cloud-private-backup.sh" \
  init-target "${TARGET}" >/dev/null
env "${COMMON_ENV[@]}" bash "${ROOT_DIR}/scripts/cloud-private-backup.sh" \
  prepare-sentinel "${TENANT_ID}" "${SENTINEL_FILE}" >/dev/null
env "${COMMON_ENV[@]}" \
  AI_BOX_TENANT_ID="${TENANT_ID}" AI_BOX_DEPLOYMENT_ID="${DEPLOYMENT_ID}" \
  AI_BOX_DEPLOYMENT_MODE=CUSTOMER_OWNED_CLOUD_PRIVATE \
  AI_BOX_SOURCE_COMMIT_SHA="${SOURCE_COMMIT_SHA}" \
  AI_BOX_RESTORE_SENTINEL_PROBE_FILE="${SENTINEL_FILE}" \
  bash "${ROOT_DIR}/scripts/cloud-private-backup.sh" backup "${TARGET}" >/dev/null

BACKUP_RUN_ID="$(find "${TARGET}/receipts" -maxdepth 1 -type f -name '*.json' -exec basename {} .json \;)"
[[ "${BACKUP_RUN_ID}" =~ ^[0-9a-f-]{36}$ ]] || fail "BACKUP_RUN_ID_INVALID"
GATEWAY_IMAGE="$(docker image inspect "${PROJECT_NAME}-aibox-api" --format '{{.Id}}')"
[[ -n "${GATEWAY_IMAGE}" ]] || fail "GATEWAY_IMAGE_MISSING"

mv "${ENV_FILE}" "${TEST_ROOT}/source.env.deliberately-unavailable"
env \
  AI_BOX_PREPROD_ENV_FILE="${ENV_FILE}" \
  AI_BOX_PREPROD_COMPOSE_PROJECT_NAME="${PROJECT_NAME}" \
  AI_BOX_PREPROD_DIFY_COMPOSE_PROJECT_NAME="${PROJECT_NAME}-dify" \
  AI_BOX_BACKUP_LOCK_FILE="${LOCK_FILE}" \
  RESTIC_PASSWORD_FILE="${RESTIC_PASSWORD_FILE}" \
  AI_BOX_RECOVERY_RESULT_ROOT="${RESULT_ROOT}" \
  AI_BOX_RESTORE_SENTINEL_PROBE_FILE="${SENTINEL_FILE}" \
  AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE="${OIDC_CREDENTIAL_FILE}" \
  AI_BOX_RESTORE_HUMAN_CREDENTIAL_FILE="${HUMAN_CREDENTIAL_FILE}" \
  AI_BOX_SECRET_RECOVERY_KEYRING_FILE="${RECOVERY_KEYRING_FILE}" \
  AI_BOX_RESTORE_GATEWAY_IMAGE="${GATEWAY_IMAGE}" \
  bash "${ROOT_DIR}/scripts/cloud-private-backup.sh" restore-test \
  "${TARGET}" "${BACKUP_RUN_ID}"

RESULT_FILE="$(find "${RESULT_ROOT}" -mindepth 2 -maxdepth 2 -type f -name result.json)"
[[ -n "${RESULT_FILE}" ]] || fail "RESTORE_RESULT_MISSING"
jq -e '
  .status == "PASS" and
  .deployment_mode == "CUSTOMER_OWNED_CLOUD_PRIVATE" and
  .postgres_restore == "PASS" and
  .schema_integrity == "PASS" and
  .original_integrity == "PASS" and
  .secret_rebind_probe == "PASS" and
  .keycloak_restore == "PASS" and
  .oidc_login_probe == "PASS" and
  .gateway_health == "PASS" and
  .product_authorization_probe == "PASS" and
  .pgqueuer_state == "PASS" and
  .line_replay_fence == "PASS" and
  .runtime_backup_used == false and
  .runtime_rebuild_status == "REQUIRED_NOT_EXECUTED"
' "${RESULT_FILE}" >/dev/null || fail "RESTORE_RESULT_INVALID"
printf 'SOURCE_RUNTIME_ENV_UNAVAILABLE=PASS\n'
printf 'INDEPENDENT_RECOVERY_KEYRING=PASS\n'
printf 'AI_BOX_COMBINED_RESTORE:PASS:%s\n' "${RESULT_FILE}"
