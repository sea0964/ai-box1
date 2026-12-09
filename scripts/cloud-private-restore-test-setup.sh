#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${AI_BOX_PREPROD_ENV_FILE:-${ROOT_DIR}/.env.preprod}"
COMPOSE_FILE="${ROOT_DIR}/deploy/cloud-private/compose.preprod.yaml"
RUNTIME_ENV="${ROOT_DIR}/deploy/runtime.env"
PROJECT_NAME="${AI_BOX_PREPROD_COMPOSE_PROJECT_NAME:-aibox-customer-preprod}"
AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${AI_BOX_PREPROD_DIFY_COMPOSE_PROJECT_NAME:-aibox-customer-preprod-dify}"
IDENTITY_HELPER="${ROOT_DIR}/scripts/prepare-existing-deployment-restore-test-identity.py"
TENANT_ID=""
DEPLOYMENT_ID=""
RECOVERY_ROOT="${AI_BOX_RESTORE_SETUP_RECOVERY_ROOT:?AI_BOX_RESTORE_SETUP_RECOVERY_ROOT is required}"
OIDC_CREDENTIAL_FILE="${AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE:-${RECOVERY_ROOT}/restore-oidc.json}"
RECOVERY_KEYRING_FILE="${AI_BOX_SECRET_RECOVERY_KEYRING_FILE:-${RECOVERY_ROOT}/secret-recovery-keyring.json}"
SETUP_EXPECT_STATE="${AI_BOX_RESTORE_SETUP_EXPECT_STATE:-}"
STATE_ROOT="${AI_BOX_PREPROD_STATE_ROOT:-}"
POSTGRES_SOCKET_DIR=""

# Exact Keycloak contract: publicClient=false serviceAccountsEnabled=true
# standardFlowEnabled=false directAccessGrantsEnabled=false, oidc-audience-mapper=ai-box-web.

fail() {
  printf 'AI_BOX_RESTORE_TEST_SETUP:FAIL:%s\n' "$1" >&2
  exit 2
}

require_command() {
  command -v "$1" >/dev/null 2>&1 || fail "MISSING_COMMAND_$1"
}

file_mode() {
  stat -c '%a' "$1"
}

file_owner() {
  stat -c '%u' "$1"
}

require_private_file() {
  local path="$1" mode
  [[ "${path}" = /* && -f "${path}" && ! -L "${path}" ]] || fail "PRIVATE_FILE_INVALID"
  mode="$(file_mode "${path}")"
  [[ "${mode}" == "600" || "${mode}" == "400" ]] || fail "PRIVATE_FILE_MODE_INVALID"
  [[ "$(file_owner "${path}")" == "0" ]] || fail "PRIVATE_FILE_OWNER_INVALID"
}

require_private_dir() {
  local path="$1"
  [[ "${path}" = /* && -d "${path}" && ! -L "${path}" ]] || fail "PRIVATE_DIR_INVALID"
  [[ "$(file_mode "${path}")" == "700" ]] || fail "PRIVATE_DIR_MODE_INVALID"
  [[ "$(file_owner "${path}")" == "0" ]] || fail "PRIVATE_DIR_OWNER_INVALID"
}

require_new_private_path() {
  local path="$1" parent
  [[ "${path}" = /* && ! -e "${path}" && ! -L "${path}" ]] || fail "PRIVATE_PATH_INVALID"
  parent="$(dirname "${path}")"
  [[ -d "${parent}" && ! -L "${parent}" ]] || fail "PRIVATE_PATH_PARENT_INVALID"
  [[ "$(file_owner "${parent}")" == "0" ]] || fail "PRIVATE_PATH_PARENT_OWNER_INVALID"
}

compose() {
  AI_BOX_POSTGRES_SOCKET_DIR="${POSTGRES_SOCKET_DIR}" \
  AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${AI_BOX_DIFY_COMPOSE_PROJECT_NAME}" \
    docker compose --env-file "${ENV_FILE}" -p "${PROJECT_NAME}" -f "${COMPOSE_FILE}" "$@"
}

[[ "$(id -u)" == "0" ]] || fail "ROOT_REQUIRED"
for command in docker python3 jq sha256sum; do
  require_command "${command}"
done
[[ -f "${RUNTIME_ENV}" && -f "${IDENTITY_HELPER}" ]] || fail "REPOSITORY_INPUT_MISSING"
require_private_file "${ENV_FILE}"
TARGET_IDS="$(python3 - "${ENV_FILE}" <<'PY'
import sys
from uuid import UUID

values = {}
keys = ("AI_BOX_INITIAL_ADMIN_TENANT_ID", "AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID")
with open(sys.argv[1], encoding="utf-8") as source:
    for line in source:
        key, separator, value = line.rstrip("\n").partition("=")
        if separator and key in keys:
            values.setdefault(key, []).append(value)
try:
    if any(len(values.get(key, [])) != 1 for key in keys):
        raise ValueError("missing_or_duplicate_target")
    ids = [values[key][0] for key in keys]
    if any(str(UUID(value)) != value for value in ids):
        raise ValueError("noncanonical_target")
except ValueError:
    raise SystemExit(2)
print(" ".join(ids))
PY
)" || fail "DEPLOYMENT_IDENTITY_INVALID"
read -r TENANT_ID DEPLOYMENT_ID <<< "${TARGET_IDS}"
[[ -n "${STATE_ROOT}" ]] || fail "STATE_ROOT_REQUIRED"
[[ "${STATE_ROOT}" = /* && "${STATE_ROOT}" != "/" ]] || fail "STATE_ROOT_INVALID"
CANONICAL_STATE_ROOT="$(cd "${STATE_ROOT}" 2>/dev/null && pwd -P)" \
  || fail "STATE_ROOT_INVALID"
[[ "${STATE_ROOT}" == "${CANONICAL_STATE_ROOT}" ]] || fail "STATE_ROOT_NONCANONICAL"
case "${STATE_ROOT}/" in
  "${ROOT_DIR}/"*) fail "STATE_ROOT_REPOSITORY_CONTAINED" ;;
esac
POSTGRES_SOCKET_DIR="${STATE_ROOT}/postgres-socket"
[[ -d "${POSTGRES_SOCKET_DIR}" && ! -L "${POSTGRES_SOCKET_DIR}" ]] \
  || fail "POSTGRES_SOCKET_DIR_INVALID"
[[ "${RECOVERY_ROOT}" = /* ]] || fail "PRIVATE_PATH_INVALID"
RECOVERY_PARENT="$(dirname "${RECOVERY_ROOT}")"
RECOVERY_BASENAME="$(basename "${RECOVERY_ROOT}")"
[[ -d "${RECOVERY_PARENT}" && ! -L "${RECOVERY_PARENT}" ]] \
  || fail "PRIVATE_PATH_PARENT_INVALID"
[[ "$(file_owner "${RECOVERY_PARENT}")" == "0" ]] || fail "PRIVATE_PATH_PARENT_OWNER_INVALID"
RECOVERY_PARENT="$(cd "${RECOVERY_PARENT}" && pwd -P)"
[[ "${RECOVERY_ROOT}" == "${RECOVERY_PARENT}/${RECOVERY_BASENAME}" ]] \
  || fail "PRIVATE_PATH_NOT_CANONICAL"
[[ "${OIDC_CREDENTIAL_FILE}" == "${RECOVERY_ROOT}/restore-oidc.json" ]] \
  || fail "OIDC_CREDENTIAL_PATH_OUTSIDE_RECOVERY_ROOT"
[[ "${RECOVERY_KEYRING_FILE}" == "${RECOVERY_ROOT}/secret-recovery-keyring.json" ]] \
  || fail "KEYRING_PATH_OUTSIDE_RECOVERY_ROOT"

if [[ ! -e "${RECOVERY_ROOT}" && ! -L "${RECOVERY_ROOT}" ]]; then
  SETUP_STATE="FRESH"
  mkdir -m 700 -- "${RECOVERY_ROOT}"
  require_private_dir "${RECOVERY_ROOT}"
  require_new_private_path "${OIDC_CREDENTIAL_FILE}"
  require_new_private_path "${RECOVERY_KEYRING_FILE}"
elif [[ -d "${RECOVERY_ROOT}" && ! -L "${RECOVERY_ROOT}" ]]; then
  SETUP_STATE="RESUME_EXISTING"
  require_private_dir "${RECOVERY_ROOT}"
  shopt -s dotglob nullglob
  RECOVERY_ENTRIES=("${RECOVERY_ROOT}"/*)
  shopt -u dotglob nullglob
  [[ "${#RECOVERY_ENTRIES[@]}" == "2" ]] || fail "INVALID_PARTIAL_STATE"
  [[ -e "${OIDC_CREDENTIAL_FILE}" && -e "${RECOVERY_KEYRING_FILE}" ]] \
    || fail "INVALID_PARTIAL_STATE"
  require_private_file "${OIDC_CREDENTIAL_FILE}"
  require_private_file "${RECOVERY_KEYRING_FILE}"
else
  fail "INVALID_PARTIAL_STATE"
fi

if [[ -n "${SETUP_EXPECT_STATE}" ]]; then
  [[ "${SETUP_EXPECT_STATE}" == "FRESH" || "${SETUP_EXPECT_STATE}" == "RESUME_EXISTING" ]] \
    || fail "EXPECTED_STATE_INVALID"
  [[ "${SETUP_STATE}" == "${SETUP_EXPECT_STATE}" ]] || fail "EXPECTED_STATE_MISMATCH"
fi

OIDC_SHA_BEFORE=""
KEYRING_SHA_BEFORE=""
if [[ "${SETUP_STATE}" == "RESUME_EXISTING" ]]; then
  OIDC_SHA_BEFORE="$(sha256sum "${OIDC_CREDENTIAL_FILE}")"
  OIDC_SHA_BEFORE="${OIDC_SHA_BEFORE%% *}"
  KEYRING_SHA_BEFORE="$(sha256sum "${RECOVERY_KEYRING_FILE}")"
  KEYRING_SHA_BEFORE="${KEYRING_SHA_BEFORE%% *}"
fi

# Read and validate the current customer-custodied v1 key directly from the
# root-only candidate file. RESUME_EXISTING validates byte identity and never
# rewrites recovery material. The key is never copied into argv, stdout, or logs.
python3 - "${ENV_FILE}" "${RECOVERY_KEYRING_FILE}" "${SETUP_STATE}" <<'PY'
import base64
import json
import os
import sys

env_path, output_path, setup_state = sys.argv[1:]
values = []
with open(env_path, "r", encoding="utf-8") as source:
    for raw_line in source:
        line = raw_line.rstrip("\n")
        if line.startswith("SECRETSTORE_MASTER_KEY="):
            values.append(line.split("=", 1)[1])
if len(values) != 1 or not values[0]:
    raise SystemExit("SECRET_RECOVERY_SOURCE_INVALID")
key = values[0]
try:
    decoded = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))
except Exception as exc:
    raise SystemExit("SECRET_RECOVERY_KEY_INVALID") from exc
if len(decoded) != 32:
    raise SystemExit("SECRET_RECOVERY_KEY_INVALID")
payload = json.dumps(
    {"current_key_version": "v1", "keys": {"v1": key}},
    sort_keys=True,
    separators=(",", ":"),
).encode("ascii")
if setup_state == "FRESH":
    fd = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as target:
        target.write(payload)
        target.flush()
        os.fsync(target.fileno())
elif setup_state == "RESUME_EXISTING":
    with open(output_path, "rb") as source:
        existing = source.read()
    try:
        decoded_payload = json.loads(existing)
    except Exception as exc:
        raise SystemExit("SECRET_RECOVERY_KEYRING_INVALID") from exc
    if decoded_payload != {"current_key_version": "v1", "keys": {"v1": key}}:
        raise SystemExit("SECRET_RECOVERY_KEYRING_MISMATCH")
    if existing != payload:
        raise SystemExit("SECRET_RECOVERY_KEYRING_NOT_CANONICAL")
else:
    raise SystemExit("INVALID_PARTIAL_STATE")
PY
require_private_file "${RECOVERY_KEYRING_FILE}"

KEYCLOAK_CONTAINER="$(compose ps -q keycloak)"
API_CONTAINER="$(compose ps -q aibox-api)"
[[ -n "${KEYCLOAK_CONTAINER}" && -n "${API_CONTAINER}" ]] || fail "SOURCE_CONTAINERS_MISSING"
[[ "$(docker inspect -f '{{.State.Running}}' "${KEYCLOAK_CONTAINER}")" == "true" ]] \
  || fail "KEYCLOAK_NOT_RUNNING"
[[ "$(docker inspect -f '{{.State.Running}}' "${API_CONTAINER}")" == "true" ]] \
  || fail "API_NOT_RUNNING"

CONFIGURED_ISSUER="$(python3 - "${ENV_FILE}" <<'PY'
import sys

values = []
with open(sys.argv[1], encoding="utf-8") as source:
    for line in source:
        if line.startswith("KEYCLOAK_ISSUER="):
            values.append(line.rstrip("\n").split("=", 1)[1])
if len(values) != 1 or not values[0]:
    raise SystemExit("candidate_keycloak_issuer_invalid")
print(values[0])
PY
)" || fail "CANDIDATE_KEYCLOAK_ISSUER_INVALID"
docker exec -e AI_BOX_RESTORE_EXPECTED_ISSUER="${CONFIGURED_ISSUER}" "${API_CONTAINER}" python -c '
import os
from urllib.parse import urlsplit
from app.config import _canonical_issuer

candidate = os.environ["AI_BOX_RESTORE_EXPECTED_ISSUER"]
_canonical_issuer(candidate, environment="TEST")
if urlsplit(candidate).path != "/realms/aibox":
    raise SystemExit("candidate_keycloak_realm_invalid")
if os.environ.get("KEYCLOAK_ISSUER") != candidate:
    raise SystemExit("candidate_gateway_issuer_mismatch")
' >/dev/null || fail "CANDIDATE_KEYCLOAK_ISSUER_INVALID"

# Use the Admin REST API so passwords and generated client secrets travel in
# request bodies or private files, never command arguments or ordinary output.
KEYCLOAK_SETUP_RESULT="$(python3 - "${ENV_FILE}" "${OIDC_CREDENTIAL_FILE}" "${SETUP_STATE}" <<'PY'
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

env_path, output_path, setup_state = sys.argv[1:]


def read_env():
    values = {}
    with open(env_path, "r", encoding="utf-8") as source:
        for raw_line in source:
            line = raw_line.rstrip("\n")
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key in values:
                raise RuntimeError("candidate_env_duplicate_key")
            values[key] = value
    return values


def request(url, *, method="GET", token=None, payload=None, form=None):
    headers = {"Accept": "application/json"}
    body = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    elif form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urllib.parse.urlencode(form).encode("ascii")
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


try:
    env = read_env()
    admin_password = env.get("KC_BOOTSTRAP_ADMIN_PASSWORD", "")
    admin_user = env.get("KC_BOOTSTRAP_ADMIN_USERNAME", "aibox-admin")
    port = env.get("KEYCLOAK_HTTP_PORT", "8081")
    if not admin_password or not port.isdigit():
        raise RuntimeError("candidate_keycloak_config_invalid")
    base = f"http://127.0.0.1:{port}"
    issuer = env.get("KEYCLOAK_ISSUER", "")
    discovery = request(f"{base}/realms/aibox/.well-known/openid-configuration")
    if discovery["issuer"] != issuer:
        raise RuntimeError("candidate_keycloak_issuer_mismatch")
    token_payload = request(
        f"{base}/realms/master/protocol/openid-connect/token",
        method="POST",
        form={
            "client_id": "admin-cli",
            "grant_type": "password",
            "username": admin_user,
            "password": admin_password,
        },
    )
    token = token_payload["access_token"]
    clients_url = f"{base}/admin/realms/aibox/clients"
    clients = request(
        f"{clients_url}?{urllib.parse.urlencode({'clientId': 'ai-box-restore-test'})}",
        token=token,
    )
    if len(clients) > 1:
        raise RuntimeError("restore_client_ambiguous")
    desired = {
        "clientId": "ai-box-restore-test",
        "enabled": True,
        "publicClient": False,
        "serviceAccountsEnabled": True,
        "standardFlowEnabled": False,
        "directAccessGrantsEnabled": False,
    }
    if not clients and setup_state == "FRESH":
        request(clients_url, method="POST", token=token, payload=desired)
        clients = request(
            f"{clients_url}?{urllib.parse.urlencode({'clientId': 'ai-box-restore-test'})}",
            token=token,
        )
    if len(clients) != 1:
        raise RuntimeError("restore_client_missing")
    client = request(f"{clients_url}/{clients[0]['id']}", token=token)
    if any(client.get(key) != value for key, value in desired.items()):
        raise RuntimeError("restore_client_contract_mismatch")
    client_uuid = client["id"]
    mappers_url = f"{clients_url}/{client_uuid}/protocol-mappers/models"
    named_mappers = [
        mapper for mapper in request(mappers_url, token=token)
        if mapper.get("name") == "restore-test-audience"
    ]
    mapper_payload = {
        "name": "restore-test-audience",
        "protocol": "openid-connect",
        "protocolMapper": "oidc-audience-mapper",
        "config": {
            "included.client.audience": "ai-box-web",
            "access.token.claim": "true",
        },
    }
    if not named_mappers and setup_state == "FRESH":
        request(mappers_url, method="POST", token=token, payload=mapper_payload)
        named_mappers = [
            mapper for mapper in request(mappers_url, token=token)
            if mapper.get("name") == "restore-test-audience"
        ]
    if len(named_mappers) != 1:
        raise RuntimeError("restore_audience_mapper_ambiguous")
    existing_mapper = named_mappers[0]
    existing_config = existing_mapper.get("config", {})
    if (
        existing_mapper.get("protocol") != "openid-connect"
        or existing_mapper.get("protocolMapper") != "oidc-audience-mapper"
        or existing_config.get("included.client.audience") != "ai-box-web"
        or existing_config.get("access.token.claim") != "true"
    ):
        raise RuntimeError("restore_audience_mapper_mismatch")
    service_user = request(
        f"{clients_url}/{client_uuid}/service-account-user", token=token
    )
    provider_subject = service_user.get("id", "")
    if not provider_subject:
        raise RuntimeError("restore_client_material_missing")
    if setup_state == "FRESH":
        secret_payload = request(f"{clients_url}/{client_uuid}/client-secret", token=token)
        client_secret = secret_payload.get("value", "")
        if not client_secret:
            raise RuntimeError("restore_client_material_missing")
        credential_payload = {
            "client_id": "ai-box-restore-test",
            "client_secret": client_secret,
            "realm": "aibox",
        }
        credential = json.dumps(
            credential_payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        fd = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as target:
            target.write(credential)
            target.flush()
            os.fsync(target.fileno())
    elif setup_state == "RESUME_EXISTING":
        with open(output_path, "rb") as source:
            credential = source.read()

        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise RuntimeError("restore_credential_duplicate_key")
                result[key] = value
            return result

        try:
            credential_payload = json.loads(credential, object_pairs_hook=unique_object)
        except Exception as exc:
            raise RuntimeError("restore_credential_invalid") from exc
        if set(credential_payload) != {"client_id", "client_secret", "realm"}:
            raise RuntimeError("restore_credential_schema_invalid")
        if (
            credential_payload.get("client_id") != "ai-box-restore-test"
            or credential_payload.get("realm") != "aibox"
            or not isinstance(credential_payload.get("client_secret"), str)
            or not credential_payload["client_secret"]
        ):
            raise RuntimeError("restore_credential_contract_mismatch")
        canonical_credential = json.dumps(
            credential_payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if credential != canonical_credential:
            raise RuntimeError("restore_credential_not_canonical")
        client_token = request(
            f"{base}/realms/aibox/protocol/openid-connect/token",
            method="POST",
            form={
                "client_id": credential_payload["client_id"],
                "client_secret": credential_payload["client_secret"],
                "grant_type": "client_credentials",
            },
        )
        if not isinstance(client_token.get("access_token"), str) or not client_token["access_token"]:
            raise RuntimeError("restore_client_credentials_invalid")
    else:
        raise RuntimeError("invalid_partial_state")
    print(json.dumps(
        {"issuer": issuer, "provider_subject": provider_subject, "status": "PASS"},
        sort_keys=True,
        separators=(",", ":"),
    ))
except Exception:
    raise SystemExit("KEYCLOAK_RESTORE_CLIENT_SETUP_FAILED")
PY
)" || {
  if [[ "${SETUP_STATE}" == "RESUME_EXISTING" ]]; then
    fail "KEYCLOAK_RESUME_VALIDATION_FAILED"
  fi
  fail "KEYCLOAK_RESTORE_CLIENT_SETUP_FAILED"
}
require_private_file "${OIDC_CREDENTIAL_FILE}"

ISSUER="$(printf '%s' "${KEYCLOAK_SETUP_RESULT}" | jq -er '.issuer')" \
  || fail "KEYCLOAK_SETUP_RESULT_INVALID"
PROVIDER_SUBJECT="$(printf '%s' "${KEYCLOAK_SETUP_RESULT}" | jq -er '.provider_subject')" \
  || fail "KEYCLOAK_SETUP_RESULT_INVALID"
[[ "$(printf '%s' "${KEYCLOAK_SETUP_RESULT}" | jq -er '.status')" == "PASS" ]] \
  || fail "KEYCLOAK_SETUP_RESULT_INVALID"

IDENTITY_RESULT="$(compose exec -T aibox-api python /dev/stdin \
  --tenant-id "${TENANT_ID}" \
  --deployment-id "${DEPLOYMENT_ID}" \
  --issuer "${ISSUER}" \
  --provider-subject "${PROVIDER_SUBJECT}" \
  < "${IDENTITY_HELPER}")" || fail "PRODUCT_IDENTITY_SETUP_FAILED"
[[ "$(printf '%s' "${IDENTITY_RESULT}" | jq -er '.status')" == "PASS" ]] \
  || fail "PRODUCT_IDENTITY_SETUP_RESULT_INVALID"

require_private_file "${OIDC_CREDENTIAL_FILE}"
require_private_file "${RECOVERY_KEYRING_FILE}"
if [[ "${SETUP_STATE}" == "RESUME_EXISTING" ]]; then
  OIDC_SHA_AFTER="$(sha256sum "${OIDC_CREDENTIAL_FILE}")"
  OIDC_SHA_AFTER="${OIDC_SHA_AFTER%% *}"
  KEYRING_SHA_AFTER="$(sha256sum "${RECOVERY_KEYRING_FILE}")"
  KEYRING_SHA_AFTER="${KEYRING_SHA_AFTER%% *}"
  [[ "${OIDC_SHA_AFTER}" == "${OIDC_SHA_BEFORE}" ]] \
    || fail "RECOVERY_MATERIAL_CHANGED"
  [[ "${KEYRING_SHA_AFTER}" == "${KEYRING_SHA_BEFORE}" ]] \
    || fail "RECOVERY_MATERIAL_CHANGED"
fi
printf 'AI_BOX_RESTORE_TEST_SETUP:PASS:%s\n' "${SETUP_STATE}"
