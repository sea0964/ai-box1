#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_ROOT="${AI_BOX_DIFY_RUNTIME_ROOT:-${ROOT_DIR}/.runtime}"
RUNTIME_ENV="${ROOT_DIR}/deploy/runtime.env"
DIFY_COMPOSE_OVERRIDE="${ROOT_DIR}/deploy/cloud-private/dify.compose.override.yaml"
DIFY_HTTPS_PORT="${DIFY_HTTPS_PORT:-8443}"
DIFY_PLUGIN_DEBUGGING_PORT="${DIFY_PLUGIN_DEBUGGING_PORT:-5003}"
# The AI Box compose joins aibox-dify_default, so this project identity is a
# development network contract rather than a user-tunable option.
DIFY_COMPOSE_PROJECT_NAME="${AI_BOX_DIFY_COMPOSE_PROJECT_NAME:-aibox-dify}"
LEGACY_DIFY_COMPOSE_PROJECT_NAME="docker"
AI_BOX_LOCAL_EMBEDDING_ENABLED="${AI_BOX_LOCAL_EMBEDDING_ENABLED:-false}"

if [[ ! -f "${RUNTIME_ENV}" ]]; then
  echo "Missing committed runtime manifest: ${RUNTIME_ENV}" >&2
  exit 1
fi

# shellcheck disable=SC1090
source "${RUNTIME_ENV}"
: "${DIFY_VERSION:?DIFY_VERSION is required in deploy/runtime.env}"
: "${DIFY_COMMIT:?DIFY_COMMIT is required in deploy/runtime.env}"
: "${AI_BOX_OLLAMA_IMAGE:?AI_BOX_OLLAMA_IMAGE is required in deploy/runtime.env}"
if [[ "${AI_BOX_LOCAL_EMBEDDING_ENABLED}" != "true" && "${AI_BOX_LOCAL_EMBEDDING_ENABLED}" != "false" ]]; then
  echo "AI_BOX_LOCAL_EMBEDDING_ENABLED must be true or false" >&2
  exit 2
fi

DIFY_DIR="${RUNTIME_ROOT}/dify-${DIFY_VERSION}"
DIFY_PIN_FILE="${DIFY_DIR}/.aibox-pinned-commit"
DIFY_ENV_FILE="${DIFY_DIR}/docker/.env"

read_root_env_value() {
  local key="$1"
  local env_file="${ROOT_DIR}/.env"
  if [[ ! -f "${env_file}" ]]; then
    return 0
  fi
  awk -F= -v key="${key}" '$1 == key {sub(/^[^=]*=/, ""); print; exit}' "${env_file}"
}

if [[ -z "${DIFY_HTTP_PORT:-}" ]]; then
  DIFY_HTTP_PORT="$(read_root_env_value DIFY_HTTP_PORT || true)"
fi
DIFY_HTTP_PORT="${DIFY_HTTP_PORT:-8082}"

runtime_matches_pin() {
  [[ -d "${DIFY_DIR}/docker" ]] \
    && [[ -f "${DIFY_PIN_FILE}" ]] \
    && [[ "$(cat "${DIFY_PIN_FILE}")" == "${DIFY_COMMIT}" ]]
}

set_env_value() {
  local file="$1"
  local key="$2"
  local value="$3"
  local tmp_file
  tmp_file="$(mktemp)"

  awk -F= -v key="${key}" -v value="${value}" '
    BEGIN { found = 0 }
    $1 == key {
      if (!found) {
        print key "=" value
      }
      found = 1
      next
    }
    { print }
    END {
      if (!found) {
        print key "=" value
      }
    }
  ' "${file}" > "${tmp_file}"

  mv "${tmp_file}" "${file}"
}

apply_local_overrides() {
  if [[ ! -f "${DIFY_ENV_FILE}" ]]; then
    cp "${DIFY_DIR}/docker/.env.example" "${DIFY_ENV_FILE}"
  fi

  # Re-apply on every start so an existing .runtime created by an older AI Box
  # revision cannot keep publishing Dify services on all host interfaces.
  set_env_value "${DIFY_ENV_FILE}" EXPOSE_NGINX_PORT "127.0.0.1:${DIFY_HTTP_PORT}"
  set_env_value "${DIFY_ENV_FILE}" EXPOSE_NGINX_SSL_PORT "127.0.0.1:${DIFY_HTTPS_PORT}"
  # Dify 1.17 reuses this value as API's PLUGIN_REMOTE_INSTALL_PORT, where it
  # must remain a bare port number. Host loopback binding belongs in the
  # AI Box Compose override instead of this upstream environment variable.
  set_env_value "${DIFY_ENV_FILE}" EXPOSE_PLUGIN_DEBUGGING_PORT "5003"
}

ensure_runtime() {
  if runtime_matches_pin; then
    apply_local_overrides
    return
  fi

  if [[ -d "${DIFY_DIR}" ]]; then
    echo "Existing Dify runtime does not match pinned commit ${DIFY_COMMIT}." >&2
    echo "Run: bash scripts/dify-dev.sh reset, then retry." >&2
    exit 1
  fi

  mkdir -p "${RUNTIME_ROOT}"
  local tmp_dir
  tmp_dir="$(mktemp -d)"

  echo "Downloading Dify ${DIFY_VERSION} (${DIFY_COMMIT})..."
  if ! curl -fL --retry 3 \
    "https://github.com/langgenius/dify/archive/${DIFY_COMMIT}.tar.gz" \
    -o "${tmp_dir}/dify.tar.gz"; then
    rm -rf "${tmp_dir}"
    exit 1
  fi

  if ! tar -xzf "${tmp_dir}/dify.tar.gz" -C "${tmp_dir}"; then
    rm -rf "${tmp_dir}"
    exit 1
  fi

  mv "${tmp_dir}/dify-${DIFY_COMMIT}" "${DIFY_DIR}"
  printf '%s' "${DIFY_COMMIT}" > "${DIFY_PIN_FILE}"
  rm -rf "${tmp_dir}"

  cp "${DIFY_DIR}/docker/.env.example" "${DIFY_ENV_FILE}"
  apply_local_overrides
}

compose_with_project() {
  local project_name="$1"
  shift
  if ! runtime_matches_pin; then
    echo "Dify runtime is missing or does not match ${DIFY_COMMIT}." >&2
    exit 1
  fi
  (
    cd "${DIFY_DIR}/docker"
    DIFY_PLUGIN_DEBUGGING_PORT="${DIFY_PLUGIN_DEBUGGING_PORT}" AI_BOX_OLLAMA_IMAGE="${AI_BOX_OLLAMA_IMAGE}" \
      docker compose \
        -p "${project_name}" \
        -f docker-compose.yaml \
        -f "${DIFY_COMPOSE_OVERRIDE}" \
        "$@"
  )
}

compose() {
  compose_with_project "${DIFY_COMPOSE_PROJECT_NAME}" "$@"
}

ensure_local_embedding_model() {
  if [[ "${AI_BOX_LOCAL_EMBEDDING_ENABLED}" != "true" ]]; then
    return 0
  fi
  for _ in $(seq 1 30); do
    if compose exec -T embedding ollama list >/dev/null 2>&1; then
      break
    fi
    sleep 2
  done
  if ! compose exec -T embedding ollama list >/dev/null 2>&1; then
    echo "Local embedding service did not become ready" >&2
    return 1
  fi
  if ! compose exec -T embedding ollama show bge-m3 >/dev/null 2>&1; then
    compose exec -T embedding ollama pull bge-m3
  fi
  compose exec -T embedding ollama show bge-m3 >/dev/null
}

legacy_project_state_detected() {
  local legacy_id working_dir volume_name

  # `docker` is a generic Compose project name. Only treat legacy containers as
  # AI Box Dify when Compose says their working directory is one of our managed
  # .runtime/dify-*/docker checkouts; unrelated local projects must not block us.
  while IFS= read -r legacy_id; do
    [[ -z "${legacy_id}" ]] && continue
    working_dir="$(docker inspect -f '{{ index .Config.Labels "com.docker.compose.project.working_dir" }}' "${legacy_id}" 2>/dev/null || true)"
    case "${working_dir}" in
      "${RUNTIME_ROOT}"/dify-*/docker)
        return 0
        ;;
    esac
  done < <(docker ps -aq --filter "label=com.docker.compose.project=${LEGACY_DIFY_COMPOSE_PROJECT_NAME}")

  # Older AI Box revisions used the upstream directory name (`docker`) as the
  # Compose project. If the old containers are already gone, detect declared
  # Dify volumes by their previous project-prefixed names. We deliberately do
  # not inspect/delete every Docker volume labelled project=docker because that
  # generic project name may belong to unrelated local software.
  if runtime_matches_pin; then
    while IFS= read -r volume_name; do
      [[ -z "${volume_name}" ]] && continue
      if docker volume inspect "${LEGACY_DIFY_COMPOSE_PROJECT_NAME}_${volume_name}" >/dev/null 2>&1; then
        return 0
      fi
    done < <(compose_with_project "${LEGACY_DIFY_COMPOSE_PROJECT_NAME}" config --volumes 2>/dev/null || true)
  fi

  return 1
}

reject_legacy_project_state() {
  if ! legacy_project_state_detected; then
    return
  fi

  cat >&2 <<EOF
Legacy Dify Compose state for project '${LEGACY_DIFY_COMPOSE_PROJECT_NAME}' was detected.
AI Box will not stop, delete, or silently switch away from that state because the
managed project '${DIFY_COMPOSE_PROJECT_NAME}' uses a different volume namespace.

If the legacy data matters, export/migrate it before continuing.
If it is disposable development state, explicitly remove it from:
  ${DIFY_DIR}/docker
with:
  docker compose -p ${LEGACY_DIFY_COMPOSE_PROJECT_NAME} down -v --remove-orphans
Then retry: bash scripts/dify-dev.sh up
EOF
  exit 1
}

remove_managed_project_resources() {
  # Reset must still work when the local source checkout no longer matches the
  # current pin. Compose labels let us remove only the fixed AI Box Dify project
  # without parsing or executing a stale compose file.
  local -a ids=()

  mapfile -t ids < <(docker ps -aq --filter "label=com.docker.compose.project=${DIFY_COMPOSE_PROJECT_NAME}")
  if (( ${#ids[@]} > 0 )); then
    docker rm -f "${ids[@]}"
  fi

  mapfile -t ids < <(docker network ls -q --filter "label=com.docker.compose.project=${DIFY_COMPOSE_PROJECT_NAME}")
  if (( ${#ids[@]} > 0 )); then
    docker network rm "${ids[@]}" || true
  fi

  mapfile -t ids < <(docker volume ls -q --filter "label=com.docker.compose.project=${DIFY_COMPOSE_PROJECT_NAME}")
  if (( ${#ids[@]} > 0 )); then
    docker volume rm -f "${ids[@]}"
  fi
}

require_existing_dify_storage_root() {
  local service target relative ids container_id actual expected
  local -a mounts=(
    'api|/app/api/storage|volumes/app/storage'
    'api_websocket|/app/api/storage|volumes/app/storage'
    'worker|/app/api/storage|volumes/app/storage'
    'plugin_daemon|/app/storage|volumes/plugin_daemon'
    'db_postgres|/var/lib/postgresql/data|volumes/db/data'
    'weaviate|/var/lib/weaviate|volumes/weaviate'
  )
  for mount in "${mounts[@]}"; do
    IFS='|' read -r service target relative <<< "${mount}"
    ids="$(docker ps -aq \
      --filter "label=com.docker.compose.project=${DIFY_COMPOSE_PROJECT_NAME}" \
      --filter "label=com.docker.compose.service=${service}")"
    expected="${DIFY_DIR}/docker/${relative}"
    while IFS= read -r container_id; do
      [[ -z "${container_id}" ]] && continue
      actual="$(docker inspect "${container_id}" \
        --format "{{range .Mounts}}{{if eq .Destination \"${target}\"}}{{.Source}}{{end}}{{end}}")"
      if [[ "${actual}" != "${expected}" ]]; then
        echo "STOP=DIFY_STATE_ROOT_DRIFT service=${service} expected=${expected} actual=${actual:-missing}" >&2
        return 2
      fi
    done <<< "${ids}"
  done
}

case "${1:-up}" in
  up)
    require_existing_dify_storage_root
    ensure_runtime
    reject_legacy_project_state
    if [[ "${AI_BOX_LOCAL_EMBEDDING_ENABLED}" == "true" ]]; then
      # Keep Dify's .env-selected PostgreSQL/vector profiles active. A global
      # --profile aibox-embedding replaces those profiles in Compose.
      compose up -d
      compose up -d embedding
      ensure_local_embedding_model
    else
      compose up -d --remove-orphans
    fi
    echo "Dify ${DIFY_VERSION} (${DIFY_COMMIT}) is starting at http://127.0.0.1:${DIFY_HTTP_PORT}"
    ;;
  down)
    if runtime_matches_pin; then
      compose down
      if legacy_project_state_detected; then
        echo "Legacy Dify project '${LEGACY_DIFY_COMPOSE_PROJECT_NAME}' state was left untouched." >&2
      fi
    elif [[ -d "${DIFY_DIR}" ]]; then
      echo "Skipping compose down: local Dify runtime does not match the current pin." >&2
    fi
    ;;
  status)
    if ! runtime_matches_pin; then
      echo "Dify runtime is missing or does not match pinned commit ${DIFY_COMMIT}."
      exit 1
    fi
    echo "Dify ${DIFY_VERSION} (${DIFY_COMMIT})"
    compose ps
    if legacy_project_state_detected; then
      echo "WARNING: legacy Dify project '${LEGACY_DIFY_COMPOSE_PROJECT_NAME}' state also exists." >&2
    fi
    ;;
  logs)
    ensure_runtime
    reject_legacy_project_state
    compose logs --tail=200
    ;;
  reset)
    if legacy_project_state_detected; then
      echo "Refusing reset while legacy Dify project '${LEGACY_DIFY_COMPOSE_PROJECT_NAME}' state exists; migrate or explicitly remove it first." >&2
      exit 1
    fi
    remove_managed_project_resources
    rm -rf "${RUNTIME_ROOT}"/dify-*
    echo "Removed local AI Box Dify runtime sources and managed project state."
    ;;
  *)
    echo "Usage: bash scripts/dify-dev.sh [up|down|status|logs|reset]" >&2
    exit 2
    ;;
esac
