#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AI_BOX_COMPOSE="${ROOT_DIR}/deploy/cloud-private/compose.dev.yaml"
RUNTIME_ENV="${ROOT_DIR}/deploy/runtime.env"

read_root_env_value() {
  local key="$1"
  local env_file="${ROOT_DIR}/.env"
  awk -F= -v key="${key}" '$1 == key {sub(/^[^=]*=/, ""); print; exit}' "${env_file}"
}

secure_env_file_permissions() {
  if ! chmod 600 "${ROOT_DIR}/.env"; then
    echo "Unable to restrict ${ROOT_DIR}/.env to owner-only permissions." >&2
    exit 1
  fi
}

require_dev_secret() {
  local key="$1"
  local value
  value="$(read_root_env_value "${key}")"
  if [[ -z "${value}" || "${value}" == replace-with-* || "${value}" == "changeme" ]]; then
    echo "Unsafe or missing development secret: ${key}" >&2
    echo "Replace placeholder credentials in ${ROOT_DIR}/.env before starting the stack." >&2
    exit 1
  fi
}

require_bootstrap_token_strength() {
  local value
  value="$(read_root_env_value BOOTSTRAP_TOKEN)"
  if (( ${#value} < 32 )); then
    echo "Unsafe development secret: BOOTSTRAP_TOKEN must be at least 32 characters." >&2
    exit 1
  fi
}

require_secretstore_key_format() {
  local value python_bin
  value="$(read_root_env_value SECRETSTORE_MASTER_KEY)"

  if command -v python3 >/dev/null 2>&1; then
    python_bin="python3"
  elif command -v python >/dev/null 2>&1; then
    python_bin="python"
  else
    echo "Python 3 is required to validate SECRETSTORE_MASTER_KEY before starting the development stack." >&2
    exit 1
  fi

  SECRETSTORE_KEY_TO_VALIDATE="${value}" "${python_bin}" - <<'PY'
import base64
import os
import sys

value = os.environ["SECRETSTORE_KEY_TO_VALIDATE"].strip()
try:
    padded = value + "=" * ((4 - len(value) % 4) % 4)
    decoded = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
except (ValueError, UnicodeEncodeError):
    print("Unsafe development secret: SECRETSTORE_MASTER_KEY must be base64url encoded.", file=sys.stderr)
    raise SystemExit(1)

if len(decoded) != 32:
    print("Unsafe development secret: SECRETSTORE_MASTER_KEY must decode to exactly 32 bytes.", file=sys.stderr)
    raise SystemExit(1)
PY
}

require_env() {
  if [[ ! -f "${ROOT_DIR}/.env" ]]; then
    echo "Missing ${ROOT_DIR}/.env" >&2
    echo "Run: cp .env.example .env, then replace all development secrets." >&2
    exit 1
  fi
  if [[ ! -f "${RUNTIME_ENV}" ]]; then
    echo "Missing committed runtime manifest: ${RUNTIME_ENV}" >&2
    exit 1
  fi

  secure_env_file_permissions
  require_dev_secret POSTGRES_PASSWORD
  require_dev_secret BOOTSTRAP_TOKEN
  require_dev_secret SECRETSTORE_MASTER_KEY
  require_dev_secret KC_BOOTSTRAP_ADMIN_PASSWORD
  require_dev_secret DIFY_SMOKE_ADMIN_PASSWORD
  require_bootstrap_token_strength
  require_secretstore_key_format
}

ai_box_compose() {
  docker compose \
    --env-file "${ROOT_DIR}/.env" \
    --env-file "${RUNTIME_ENV}" \
    -f "${AI_BOX_COMPOSE}" \
    "$@"
}

verify_worker_liveness() {
  local service container_ids container_id candidate inspect_state
  local container_count

  for service in worker cleanup-worker model-provider-admin-worker; do
    if ! container_ids="$(ai_box_compose ps --all -q "${service}")"; then
      echo "Worker liveness check failed for ${service}: unable to resolve its Compose container." >&2
      return 1
    fi

    container_count=0
    container_id=""
    while IFS= read -r candidate; do
      if [[ -n "${candidate}" ]]; then
        container_id="${candidate}"
        container_count=$((container_count + 1))
      fi
    done <<< "${container_ids}"

    if [[ "${container_count}" -ne 1 ]]; then
      echo "Worker liveness check failed for ${service}: expected exactly one Compose container." >&2
      return 1
    fi

    if ! inspect_state="$(docker inspect --format '{{.State.Status}} {{.RestartCount}}' "${container_id}")"; then
      echo "Worker liveness check failed for ${service}: unable to inspect its container state." >&2
      return 1
    fi

    if [[ "${inspect_state}" != "running 0" ]]; then
      echo "Worker liveness check failed for ${service}: container is not running without restarts." >&2
      return 1
    fi
  done

  echo "AI Box background workers are running without restarts."
}

case "${1:-up}" in
  up)
    require_env
    bash "${ROOT_DIR}/scripts/dify-dev.sh" up
    ai_box_compose up --build -d
    echo
    echo "AI Box Web:  http://127.0.0.1:8080"
    echo "Keycloak:    http://127.0.0.1:8081"
    echo "Dify:        http://127.0.0.1:8082"
    ;;
  down)
    if [[ -f "${ROOT_DIR}/.env" && -f "${RUNTIME_ENV}" ]]; then
      ai_box_compose down
    fi
    bash "${ROOT_DIR}/scripts/dify-dev.sh" down
    ;;
  status)
    require_env
    echo "=== Runtime Pins ==="
    cat "${RUNTIME_ENV}"
    echo
    echo "=== AI Box ==="
    ai_box_compose ps
    echo
    echo "=== Dify ==="
    bash "${ROOT_DIR}/scripts/dify-dev.sh" status || true
    ;;
  config)
    require_env
    # Keep this human-facing diagnostic safe to paste into tickets/chats. Plain
    # `docker compose config` expands environment values and would print local
    # passwords/bootstrap/master keys. Structural inspection does not need them.
    ai_box_compose config --no-interpolate
    ;;
  logs)
    require_env
    echo "=== AI Box logs ==="
    ai_box_compose logs --tail=200
    echo
    echo "=== Dify logs ==="
    bash "${ROOT_DIR}/scripts/dify-dev.sh" logs
    ;;
  runtime-compatibility)
    require_env
    require_dev_secret DIFY_SMOKE_ADMIN_PASSWORD
    dify_smoke_admin_password="$(read_root_env_value DIFY_SMOKE_ADMIN_PASSWORD)"
    ai_box_compose exec -T \
      -e DIFY_COMPAT_BASE_URL=http://api:5001 \
      -e DIFY_SMOKE_ADMIN_PASSWORD="${dify_smoke_admin_password}" \
      aibox-api python - < "${ROOT_DIR}/scripts/dify-runtime-compatibility.py"
    ;;
  product-manual-upload-smoke)
    require_env
    require_dev_secret DIFY_SMOKE_ADMIN_PASSWORD
    dify_smoke_admin_password="$(read_root_env_value DIFY_SMOKE_ADMIN_PASSWORD)"
    ai_box_compose exec -T \
      -e DIFY_COMPAT_BASE_URL=http://api:5001 \
      -e DIFY_SMOKE_ADMIN_PASSWORD="${dify_smoke_admin_password}" \
      aibox-api python - < "${ROOT_DIR}/scripts/product-manual-upload-smoke.py"
    ;;
  worker-liveness)
    require_env
    verify_worker_liveness
    ;;
  *)
    echo "Usage: bash scripts/dev-stack.sh [up|down|status|config|logs|runtime-compatibility|product-manual-upload-smoke|worker-liveness]" >&2
    exit 2
    ;;
esac
