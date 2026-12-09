#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_ENV="${ROOT_DIR}/deploy/runtime.env"
TEST_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/aibox-restore-cleanup.XXXXXXXX")"
TEST_ROOT="$(cd "${TEST_ROOT}" && pwd -P)"
LOCK_FILE="${TEST_ROOT}/operator.lock"
RESTORE_TEST_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
NETWORK_NAME="aibox-restore-test-${RESTORE_TEST_ID}"
VOLUME_NAME="aibox-restore-test-pg-${RESTORE_TEST_ID}"
PG_NAME="aibox-restore-test-pg-${RESTORE_TEST_ID}"
KC_NAME="aibox-restore-test-kc-${RESTORE_TEST_ID}"
API_NAME="aibox-restore-test-api-${RESTORE_TEST_ID}"

fail() {
  printf 'AI_BOX_RESTORE_CLEANUP_OWNERSHIP:FAIL:%s\n' "$1" >&2
  exit 2
}

remove_fixture() {
  docker rm -f "${API_NAME}" "${KC_NAME}" "${PG_NAME}" >/dev/null 2>&1 || true
  docker network rm "${NETWORK_NAME}" >/dev/null 2>&1 || true
  docker volume rm "${VOLUME_NAME}" >/dev/null 2>&1 || true
}

cleanup() {
  remove_fixture
  case "${TEST_ROOT}" in
    /private/var/folders/*/T/aibox-restore-cleanup.*|/private/tmp/aibox-restore-cleanup.*|/tmp/aibox-restore-cleanup.*)
      rm -rf -- "${TEST_ROOT}"
      ;;
    *) printf 'AI_BOX_RESTORE_CLEANUP_OWNERSHIP:REFUSED_UNSAFE_TEMP_CLEANUP\n' >&2 ;;
  esac
}
trap cleanup EXIT INT TERM

# shellcheck disable=SC1090
source "${RUNTIME_ENV}"
docker image inspect "${POSTGRES_IMAGE}" >/dev/null 2>&1 || fail "POSTGRES_IMAGE_MISSING"

create_fixture() {
  local labeled="$1"
  if [[ "${labeled}" == "true" ]]; then
    local -a labels=(
      --label "com.ctbzai.aibox.restore-test=true"
      --label "com.ctbzai.aibox.restore-test-id=${RESTORE_TEST_ID}"
      --label "com.ctbzai.aibox.owner=cloud-private-backup"
    )
    docker network create "${labels[@]}" "${NETWORK_NAME}" >/dev/null
    docker volume create "${labels[@]}" "${VOLUME_NAME}" >/dev/null
    docker create --name "${PG_NAME}" --network "${NETWORK_NAME}" "${labels[@]}" "${POSTGRES_IMAGE}" true >/dev/null
    docker create --name "${KC_NAME}" --network "${NETWORK_NAME}" "${labels[@]}" "${POSTGRES_IMAGE}" true >/dev/null
    docker create --name "${API_NAME}" --network "${NETWORK_NAME}" "${labels[@]}" "${POSTGRES_IMAGE}" true >/dev/null
  else
    docker network create "${NETWORK_NAME}" >/dev/null
    docker volume create "${VOLUME_NAME}" >/dev/null
    docker create --name "${PG_NAME}" --network "${NETWORK_NAME}" "${POSTGRES_IMAGE}" true >/dev/null
    docker create --name "${KC_NAME}" --network "${NETWORK_NAME}" "${POSTGRES_IMAGE}" true >/dev/null
    docker create --name "${API_NAME}" --network "${NETWORK_NAME}" "${POSTGRES_IMAGE}" true >/dev/null
  fi
}

create_fixture false
if AI_BOX_BACKUP_LOCK_FILE="${LOCK_FILE}" bash "${ROOT_DIR}/scripts/cloud-private-backup.sh" \
  cleanup-restore-test "${RESTORE_TEST_ID}" >/dev/null 2>&1; then
  fail "UNLABELED_RESOURCE_CLEANUP_WAS_ALLOWED"
fi
for name in "${API_NAME}" "${KC_NAME}" "${PG_NAME}"; do
  docker container inspect "${name}" >/dev/null 2>&1 || fail "UNLABELED_CONTAINER_WAS_REMOVED"
done
docker network inspect "${NETWORK_NAME}" >/dev/null 2>&1 || fail "UNLABELED_NETWORK_WAS_REMOVED"
docker volume inspect "${VOLUME_NAME}" >/dev/null 2>&1 || fail "UNLABELED_VOLUME_WAS_REMOVED"
remove_fixture

create_fixture true
AI_BOX_BACKUP_LOCK_FILE="${LOCK_FILE}" bash "${ROOT_DIR}/scripts/cloud-private-backup.sh" \
  cleanup-restore-test "${RESTORE_TEST_ID}" >/dev/null
for name in "${API_NAME}" "${KC_NAME}" "${PG_NAME}"; do
  ! docker container inspect "${name}" >/dev/null 2>&1 || fail "LABELED_CONTAINER_REMAINED"
done
! docker network inspect "${NETWORK_NAME}" >/dev/null 2>&1 || fail "LABELED_NETWORK_REMAINED"
! docker volume inspect "${VOLUME_NAME}" >/dev/null 2>&1 || fail "LABELED_VOLUME_REMAINED"

printf 'AI_BOX_RESTORE_CLEANUP_OWNERSHIP:PASS\n'
