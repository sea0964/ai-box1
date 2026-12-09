#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${AI_BOX_PREPROD_ENV_FILE:-${ROOT_DIR}/.env.preprod}"
COMPOSE_FILE="${ROOT_DIR}/deploy/cloud-private/compose.preprod.yaml"
RUNTIME_ENV="${ROOT_DIR}/deploy/runtime.env"
OPERATOR="${ROOT_DIR}/scripts/backup_restore_operator.py"
LOCK_RUNNER="${ROOT_DIR}/scripts/backup_restore_lock.py"
PROJECT_NAME="${AI_BOX_PREPROD_COMPOSE_PROJECT_NAME:-aibox-customer-preprod}"
AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${AI_BOX_PREPROD_DIFY_COMPOSE_PROJECT_NAME:-aibox-customer-preprod-dify}"
POLICY_VERSION="TW_MOEA_IDA_2026_V1"
LOCK_FILE="${AI_BOX_BACKUP_LOCK_FILE:-/var/lock/aibox-authoritative-backup.lock}"
RESULT_ROOT="${AI_BOX_RECOVERY_RESULT_ROOT:-/var/lib/aibox/recovery-results}"
RESTORE_TEST_OWNER_LABEL_VALUE="cloud-private-backup"
BACKUP_RESTART_REQUIRED=0
BACKUP_STAGE=""
SOURCE_STATE_ROOT=""
POSTGRES_SOCKET_DIR=""

fail() {
  printf 'AI_BOX_BACKUP:FAIL:%s\n' "$1" >&2
  exit 2
}

require_command() {
  command -v "$1" >/dev/null 2>&1 || fail "MISSING_COMMAND_$1"
}

require_private_file() {
  local path="$1" mode
  [[ "${path}" = /* && -f "${path}" && ! -L "${path}" ]] || fail "PRIVATE_FILE_INVALID"
  mode="$(stat -c '%a' "${path}" 2>/dev/null || stat -f '%Lp' "${path}")"
  [[ "${mode}" == "600" || "${mode}" == "400" ]] || fail "PRIVATE_FILE_MODE_INVALID"
}

require_root_private_file() {
  local path="$1" owner
  require_private_file "${path}"
  owner="$(stat -c '%u:%g' "${path}" 2>/dev/null || stat -f '%u:%g' "${path}")"
  [[ "${owner}" == "0:0" ]] || fail "RESTORE_PRIVATE_SOURCE_CUSTODY_INVALID"
}

prepare_ephemeral_restore_private_copy() {
  local source="$1" destination="$2" target_uid="$3" target_gid="$4"
  # EPHEMERAL_RESTORE_PRIVATE_COPY_PY_BEGIN
  if ! python3 - "${source}" "${destination}" "${target_uid}" "${target_gid}" 0 0 <<'PY'
import hashlib
import os
import stat
import sys


source_path, destination_path = sys.argv[1], sys.argv[2]
target_uid, target_gid, custody_uid, custody_gid = map(int, sys.argv[3:7])


def file_digest(descriptor: int) -> bytes:
    os.lseek(descriptor, 0, os.SEEK_SET)
    digest = hashlib.sha256()
    while chunk := os.read(descriptor, 1024 * 1024):
        digest.update(chunk)
    os.lseek(descriptor, 0, os.SEEK_SET)
    return digest.digest()


def source_snapshot(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_uid,
        metadata.st_gid,
        stat.S_IMODE(metadata.st_mode),
    )


def open_valid_source() -> tuple[int, os.stat_result]:
    descriptor = os.open(source_path, os.O_RDONLY | os.O_NOFOLLOW)
    metadata = os.fstat(descriptor)
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != custody_uid
        or metadata.st_gid != custody_gid
        or stat.S_IMODE(metadata.st_mode) not in {0o400, 0o600}
    ):
        os.close(descriptor)
        raise RuntimeError("source custody invalid")
    return descriptor, metadata


try:
    if not os.path.isabs(source_path) or not os.path.isabs(destination_path):
        raise RuntimeError("path invalid")
    if os.path.basename(destination_path) not in {
        "restore-sentinel.gateway.json",
        "restore-oidc.gateway.json",
        "restore-human.gateway.json",
    }:
        raise RuntimeError("destination name invalid")
    destination_parent = os.path.dirname(destination_path)
    parent_fd = os.open(
        destination_parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    )
    try:
        parent_metadata = os.fstat(parent_fd)
        if (
            not stat.S_ISDIR(parent_metadata.st_mode)
            or parent_metadata.st_uid != custody_uid
            or parent_metadata.st_gid != custody_gid
            or stat.S_IMODE(parent_metadata.st_mode) != 0o700
        ):
            raise RuntimeError("destination parent custody invalid")
    finally:
        os.close(parent_fd)

    source_fd, initial_metadata = open_valid_source()
    try:
        source_before = source_snapshot(initial_metadata)
        source_digest = file_digest(source_fd)
        destination_fd = os.open(
            destination_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        destination_hash = hashlib.sha256()
        try:
            while chunk := os.read(source_fd, 1024 * 1024):
                destination_hash.update(chunk)
                view = memoryview(chunk)
                while view:
                    written = os.write(destination_fd, view)
                    view = view[written:]
            os.fsync(destination_fd)
            os.fchown(destination_fd, target_uid, target_gid)
            os.fchmod(destination_fd, 0o400)
            destination_metadata = os.fstat(destination_fd)
        finally:
            os.close(destination_fd)
        destination_digest = destination_hash.digest()
    finally:
        os.close(source_fd)

    destination_lstat = os.lstat(destination_path)
    if (
        not stat.S_ISREG(destination_lstat.st_mode)
        or stat.S_ISLNK(destination_lstat.st_mode)
        or destination_metadata.st_dev != destination_lstat.st_dev
        or destination_metadata.st_ino != destination_lstat.st_ino
        or destination_lstat.st_uid != target_uid
        or destination_lstat.st_gid != target_gid
        or stat.S_IMODE(destination_lstat.st_mode) != 0o400
        or destination_digest != source_digest
    ):
        raise RuntimeError("destination validation failed")

    post_source_fd, post_metadata = open_valid_source()
    try:
        source_after = source_snapshot(post_metadata)
        post_source_digest = file_digest(post_source_fd)
    finally:
        os.close(post_source_fd)
    if source_after != source_before or post_source_digest != source_digest:
        raise RuntimeError("source changed")
except Exception:
    raise SystemExit(2)
PY
  then
    fail "RESTORE_EPHEMERAL_PRIVATE_COPY_INVALID"
  fi
  # EPHEMERAL_RESTORE_PRIVATE_COPY_PY_END
}

read_env_value() {
  local key="$1"
  awk -F= -v key="${key}" '$1 == key {sub(/^[^=]*=/, ""); print; exit}' "${ENV_FILE}"
}

compose() {
  local overlay canonical_overlay
  local -a compose_files=(-f "${COMPOSE_FILE}")
  [[ -n "${POSTGRES_SOCKET_DIR}" ]] || fail "POSTGRES_SOCKET_DIR_NOT_INITIALIZED"
  if [[ -n "${AI_BOX_BACKUP_COMPOSE_OVERLAYS:-}" ]]; then
    while IFS= read -r overlay; do
      [[ "${overlay}" = /* && -f "${overlay}" && ! -L "${overlay}" ]] \
        || fail "BACKUP_OVERLAY_INVALID"
      canonical_overlay="$(python3 -c 'import pathlib,sys; print(pathlib.Path(sys.argv[1]).resolve(strict=True))' "${overlay}")" \
        || fail "BACKUP_OVERLAY_INVALID"
      [[ "${overlay}" == "${canonical_overlay}" ]] || fail "BACKUP_OVERLAY_INVALID"
      compose_files+=(-f "${overlay}")
    done <<< "${AI_BOX_BACKUP_COMPOSE_OVERLAYS}"
  fi
  AI_BOX_POSTGRES_SOCKET_DIR="${POSTGRES_SOCKET_DIR}" \
  AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${AI_BOX_DIFY_COMPOSE_PROJECT_NAME}" \
  RESTIC_IMAGE="${RESTIC_IMAGE}" \
  docker compose --env-file "${ENV_FILE}" -p "${PROJECT_NAME}" "${compose_files[@]}" "$@"
}

FORBIDDEN_ARGS=(
  --forbidden-root "${ROOT_DIR}"
  --forbidden-root "/var/lib/docker/volumes/${PROJECT_NAME}_postgres_data"
  --forbidden-root "/var/lib/docker/volumes/${PROJECT_NAME}_original_files"
  --forbidden-root "/var/lib/docker/volumes/${PROJECT_NAME}_keycloak_data"
)

operator_target() {
  local action="$1" target="$2"
  python3 "${OPERATOR}" "${action}" "${target}" "${FORBIDDEN_ARGS[@]}"
}

ensure_common() {
  [[ -f "${RUNTIME_ENV}" ]] || fail "RUNTIME_MANIFEST_MISSING"
  # shellcheck disable=SC1090
  source "${RUNTIME_ENV}"
  export POSTGRES_IMAGE KEYCLOAK_IMAGE CADDY_IMAGE RESTIC_IMAGE DIFY_VERSION DIFY_COMMIT
  require_command docker
  require_command python3
  require_command openssl
  require_command jq
}

require_source_environment() {
  [[ -f "${ENV_FILE}" ]] || fail "PREPROD_ENV_MISSING"
}

require_source_compose_state_root() {
  local canonical_root
  SOURCE_STATE_ROOT="${AI_BOX_PREPROD_STATE_ROOT:-}"
  [[ "${SOURCE_STATE_ROOT}" = /* && "${SOURCE_STATE_ROOT}" != "/" ]] \
    || fail "PREPROD_STATE_ROOT_INVALID"
  canonical_root="$(cd "${SOURCE_STATE_ROOT}" 2>/dev/null && pwd -P)" \
    || fail "PREPROD_STATE_ROOT_INVALID"
  [[ "${SOURCE_STATE_ROOT}" == "${canonical_root}" ]] \
    || fail "PREPROD_STATE_ROOT_NONCANONICAL"
  case "${SOURCE_STATE_ROOT}/" in
    "${ROOT_DIR}/"*) fail "PREPROD_STATE_ROOT_REPOSITORY_CONTAINED" ;;
  esac
  POSTGRES_SOCKET_DIR="${SOURCE_STATE_ROOT}/postgres-socket"
  [[ -d "${POSTGRES_SOCKET_DIR}" && ! -L "${POSTGRES_SOCKET_DIR}" ]] \
    || fail "POSTGRES_SOCKET_DIR_INVALID"
}

restic_run() {
  local target="$1" staging="$2"
  shift 2
  AI_BOX_BACKUP_TARGET_ROOT="${target}" \
  AI_BOX_BACKUP_STAGING_ROOT="${staging}" \
  RESTIC_PASSWORD_FILE="${RESTIC_PASSWORD_FILE}" \
    compose run --rm --no-deps restic "$@"
}

restic_restore_run() {
  local target="$1" restore_root="$2"
  shift 2
  docker run --rm --network none \
    -e RESTIC_REPOSITORY=/repository \
    -e RESTIC_PASSWORD_FILE=/run/secrets/restic_password \
    -v "${target}/restic:/repository:ro" \
    -v "${restore_root}:/restore" \
    -v "${RESTIC_PASSWORD_FILE}:/run/secrets/restic_password:ro" \
    "${RESTIC_IMAGE}" "$@"
}

verify_restore_resource_labels() {
  local resource_type="$1" name="$2" restore_test_id="$3" labels
  case "${resource_type}" in
    container)
      labels="$(docker container inspect --format '{{ index .Config.Labels "com.ctbzai.aibox.restore-test" }}|{{ index .Config.Labels "com.ctbzai.aibox.restore-test-id" }}|{{ index .Config.Labels "com.ctbzai.aibox.owner" }}' "${name}" 2>/dev/null)" \
        || return 3
      ;;
    network|volume)
      labels="$(docker "${resource_type}" inspect --format '{{ index .Labels "com.ctbzai.aibox.restore-test" }}|{{ index .Labels "com.ctbzai.aibox.restore-test-id" }}|{{ index .Labels "com.ctbzai.aibox.owner" }}' "${name}" 2>/dev/null)" \
        || return 3
      ;;
    *) return 2 ;;
  esac
  [[ "${labels}" == "true|${restore_test_id}|${RESTORE_TEST_OWNER_LABEL_VALUE}" ]]
}

restore_resource_engine_id() {
  local resource_type="$1" name="$2"
  case "${resource_type}" in
    container|network)
      docker "${resource_type}" inspect --format '{{.Id}}' "${name}" 2>/dev/null
      ;;
    volume)
      docker volume inspect --format '{{.Name}}' "${name}" 2>/dev/null
      ;;
    *) return 2 ;;
  esac
}

cleanup_labeled_restore_resources() {
  local restore_test_id="$1" name resource_type resource engine_id current_id
  local -a resources=(
    "container:aibox-restore-test-api-${restore_test_id}"
    "container:aibox-restore-test-kc-${restore_test_id}"
    "container:aibox-restore-test-pg-${restore_test_id}"
    "network:aibox-restore-test-${restore_test_id}"
    "volume:aibox-restore-test-pg-${restore_test_id}"
  )
  local -a owned_resources=()
  for resource in "${resources[@]}"; do
    resource_type="${resource%%:*}"
    name="${resource#*:}"
    if verify_restore_resource_labels "${resource_type}" "${name}" "${restore_test_id}"; then
      engine_id="$(restore_resource_engine_id "${resource_type}" "${name}")" \
        || return 2
      [[ -n "${engine_id}" ]] || return 2
      owned_resources+=("${resource_type}:${name}:${engine_id}")
    elif [[ "$?" == "3" ]]; then
      continue
    else
      printf 'AI_BOX_BACKUP:FAIL:RESTORE_TEST_RESOURCE_OWNERSHIP_MISMATCH:%s\n' "${name}" >&2
      return 2
    fi
  done
  [[ "${#owned_resources[@]}" -gt 0 ]] || return 0
  for resource in "${owned_resources[@]}"; do
    resource_type="${resource%%:*}"
    resource="${resource#*:}"
    name="${resource%%:*}"
    engine_id="${resource#*:}"
    verify_restore_resource_labels "${resource_type}" "${name}" "${restore_test_id}" \
      || return 2
    current_id="$(restore_resource_engine_id "${resource_type}" "${name}")" \
      || return 2
    [[ "${current_id}" == "${engine_id}" ]] || return 2
    case "${resource_type}" in
      container) docker rm -f "${engine_id}" >/dev/null ;;
      network) docker network rm "${engine_id}" >/dev/null ;;
      volume) docker volume rm "${name}" >/dev/null ;;
    esac
  done
}

prepare_sentinel() {
  local tenant_id="$1" probe_file="$2" container_id container_probe
  [[ "${probe_file}" = /* && ! -e "${probe_file}" ]] || fail "SENTINEL_PROBE_TARGET_INVALID"
  container_id="$(compose ps -q aibox-api)"
  [[ -n "${container_id}" ]] || fail "GATEWAY_NOT_RUNNING"
  container_probe="/tmp/aibox-restore-sentinel-$(python3 -c 'import uuid; print(uuid.uuid4())').json"
  compose exec -T aibox-api python - prepare "${tenant_id}" "${container_probe}" \
    < "${ROOT_DIR}/scripts/backup-restore-sentinel.py"
  install -m 600 /dev/null "${probe_file}"
  docker cp "${container_id}:${container_probe}" "${probe_file}"
  chmod 600 "${probe_file}"
  compose exec -T aibox-api rm -f "${container_probe}"
  printf 'RESTORE_SENTINEL_PROBE_FILE_READY\n'
}

backup_runtime() {
  local script="$1"
  shift
  case "${script}" in backup_run_publisher.py|backup_restore_operator.py) ;; *) return 2 ;; esac
  require_root_private_file /etc/ai-box/backup-expected-scope.json
  compose run --rm --no-deps --user 0 --entrypoint python -e PYTHONPATH=/app \
    -v /etc/ai-box/backup-expected-scope.json:/etc/ai-box/backup-expected-scope.json:ro \
    -v /var/lib/aibox/recovery-results/backup-runs:/var/lib/aibox/recovery-results/backup-runs:rw \
    -v "${ROOT_DIR}/scripts/${script}:/operator/${script}:ro" \
    aibox-api "/operator/${script}" "$@"
}
backup_publish_start() { backup_runtime backup_run_publisher.py start --run-id "$1"; }
backup_validate_handoff() { backup_runtime backup_restore_operator.py validate-run-handoff --run-id "$1"; }
backup_publish_terminal() {
  backup_runtime backup_run_publisher.py terminal --result-file "/var/lib/aibox/recovery-results/backup-runs/$1.terminal.json"
}
backup_replay_terminal() { backup_publish_terminal "$1"; }
backup_freeze_terminal() {
  local code="${3:-}" error_class
  local -a args=(--run-id "$1" --status "$2" --integrity-check-status "${BACKUP_INTEGRITY_STATUS}"
    --encryption-status "${BACKUP_ENCRYPTION_STATUS}")
  [[ -z "${BACKUP_SNAPSHOT_ID}" ]] || args+=(--restore-point-id "${BACKUP_SNAPSHOT_ID}")
  if [[ -n "${code}" ]]; then
    case "${code}" in
      INTEGRITY_FAILED) error_class=INTEGRITY ;;
      INTERRUPTED) error_class=INTERRUPTED ;;
      DUMP_FAILED|SNAPSHOT_FAILED|OPERATOR_FAILED) error_class=EXECUTION ;;
      *) return 2 ;;
    esac
    args+=(--error-class "${error_class}" --error-code "${code}")
  fi
  backup_runtime backup_restore_operator.py freeze-run-terminal "${args[@]}"
}
backup_schedule_check() {
  python3 "${ROOT_DIR}/scripts/cloud_private_backup_schedule.py" check \
    --config "${AI_BOX_BACKUP_SCHEDULE_CONFIG}" --digest "${AI_BOX_BACKUP_SCHEDULE_DIGEST}" --target "$1" \
    || fail "BACKUP_SCHEDULE_CONFIG_CHANGED"
  require_source_environment
  require_source_compose_state_root
}
backup_nas_systemctl() {
  local budget=30 remaining
  if [[ "$1" != start ]]; then
    remaining=$((BACKUP_NAS_DEADLINE - SECONDS))
    (( remaining > 0 )) || return 124
    (( remaining >= budget )) || budget="${remaining}"
  fi
  timeout --signal=TERM --kill-after=5s "${budget}s" systemctl "$@"
}
backup_nas_unit_state() {
  local unit="$1" output line load_count=0 active_count=0 job_count=0
  case "${unit}" in aibox-nas-smb-sync-drain.timer|aibox-nas-smb-sync-drain.service) ;; *) fail "NAS_UNIT_INVALID" ;; esac
  if ! output="$(backup_nas_systemctl show --property=LoadState --property=ActiveState --property=Job "${unit}")"; then
    fail "NAS_STATE_QUERY_FAILED"
  fi
  BACKUP_NAS_LOAD_STATE=""; BACKUP_NAS_ACTIVE_STATE=""; BACKUP_NAS_JOB=""
  while IFS= read -r line; do
    case "${line}" in
      LoadState=*) load_count=$((load_count + 1)); BACKUP_NAS_LOAD_STATE="${line#LoadState=}" ;;
      ActiveState=*) active_count=$((active_count + 1)); BACKUP_NAS_ACTIVE_STATE="${line#ActiveState=}" ;;
      Job=*) job_count=$((job_count + 1)); BACKUP_NAS_JOB="${line#Job=}" ;;
      *) fail "NAS_STATE_INVALID" ;;
    esac
  done <<< "${output}"
  [[ "${load_count}" == 1 && "${active_count}" == 1 && "${job_count}" == 1 \
    && "${BACKUP_NAS_LOAD_STATE}" == loaded ]] || fail "NAS_STATE_INVALID"
}
backup_quiesce_nas_timer() {
  BACKUP_NAS_DEADLINE=$((SECONDS + 900))
  [[ "${AI_BOX_OPERATOR_LOCK_HELD:-}" == 1 ]] || fail "AUTHORITATIVE_BACKUP_LOCK_REQUIRED"
  command -v timeout >/dev/null || fail "NAS_COMMAND_TIMEOUT_UNAVAILABLE"
  backup_nas_unit_state aibox-nas-smb-sync-drain.timer
  [[ -z "${BACKUP_NAS_JOB}" ]] || fail "NAS_TIMER_STATE_INVALID"
  case "${BACKUP_NAS_ACTIVE_STATE}" in
    active)
      # Arm recovery before stop: a failed/cancelled stop can have changed the timer.
      BACKUP_NAS_TIMER_RESTART_REQUIRED=1
      backup_nas_systemctl stop aibox-nas-smb-sync-drain.timer >/dev/null || fail "NAS_TIMER_STOP_FAILED"
      ;;
    inactive) ;;
    *) fail "NAS_TIMER_STATE_INVALID" ;;
  esac
  while true; do
    (( SECONDS < BACKUP_NAS_DEADLINE )) || fail "NAS_IDLE_WAIT_TIMEOUT"
    backup_nas_unit_state aibox-nas-smb-sync-drain.service
    case "${BACKUP_NAS_ACTIVE_STATE}" in
      inactive) [[ -n "${BACKUP_NAS_JOB}" ]] || return 0 ;;
      active|activating|deactivating|reloading) ;;
      *) fail "NAS_SERVICE_STATE_INVALID" ;;
    esac
    sleep 1
  done
}
backup_finish() {
  local rc="$1" code=OPERATOR_FAILED cleanup_rc=0
  trap - EXIT INT TERM
  if [[ "${BACKUP_TERMINAL_FROZEN}" == 0 && "${BACKUP_CORE_ENTERED}" == 1 && "${BACKUP_CORE_SUCCEEDED}" == 0 ]]; then
    case "${BACKUP_PHASE}" in DUMP) code=DUMP_FAILED ;; SNAPSHOT) code=SNAPSHOT_FAILED ;; INTEGRITY) code=INTEGRITY_FAILED ;; esac
    [[ "${rc}" != 130 && "${rc}" != 143 ]] || code=INTERRUPTED
    if backup_freeze_terminal "${BACKUP_RUN_ID}" FAILED "${code}" >/dev/null; then
      BACKUP_TERMINAL_FROZEN=1
      backup_publish_terminal "${BACKUP_RUN_ID}" >/dev/null || true
    fi
  fi
  if [[ "${BACKUP_RESTART_REQUIRED}" == 1 ]]; then
    BACKUP_RESTART_REQUIRED=0
    compose start keycloak aibox-api worker cleanup-worker model-provider-admin-worker >/dev/null || cleanup_rc=$?
  fi
  if [[ -n "${BACKUP_STAGE}" ]]; then
    case "${BACKUP_STAGE}" in
      "${TMPDIR:-/tmp}"/aibox-backup-stage.*) rm -rf -- "${BACKUP_STAGE}" || cleanup_rc=$? ;;
      *) cleanup_rc=2 ;;
    esac
    BACKUP_STAGE=""
  fi
  if [[ "${BACKUP_NAS_TIMER_RESTART_REQUIRED}" == 1 ]]; then
    BACKUP_NAS_TIMER_RESTART_REQUIRED=0
    if backup_nas_systemctl start aibox-nas-smb-sync-drain.timer >/dev/null; then
      :
    else
      local nas_rc=$?
      printf 'AI_BOX_BACKUP:FAIL:NAS_TIMER_RESTART_FAILED\n' >&2
      [[ "${cleanup_rc}" != 0 ]] || cleanup_rc="${nas_rc}"
    fi
  fi
  [[ "${rc}" != 0 ]] || rc="${cleanup_rc}"
  if [[ "${rc}" == 0 ]]; then printf 'AI_BOX_BACKUP:PASS:%s\n' "${BACKUP_RUN_ID}"; fi
  exit "${rc}"
}
backup() {
  local target="$1" mode="${2:-manual}" stage app_version created_at deployment_mode
  [[ "${mode}" == manual || "${mode}" == scheduled ]] || fail "BACKUP_MODE_INVALID"
  BACKUP_RESTART_REQUIRED=0
  BACKUP_NAS_TIMER_RESTART_REQUIRED=0
  BACKUP_TERMINAL_FROZEN=0
  BACKUP_CORE_ENTERED=0
  BACKUP_CORE_SUCCEEDED=0
  BACKUP_INTEGRITY_STATUS=PENDING
  BACKUP_ENCRYPTION_STATUS=PENDING
  BACKUP_SNAPSHOT_ID=""
  BACKUP_PHASE=STOP
  trap 'backup_finish "$?"' EXIT
  trap 'backup_finish 130' INT
  trap 'backup_finish 143' TERM
  if [[ "${mode}" == scheduled ]]; then
    backup_quiesce_nas_timer
    # Waiting for an existing NAS job may be long; recheck authority afterwards.
    backup_schedule_check "${target}"
  fi
  [[ -n "${AI_BOX_TENANT_ID:-}" && -n "${AI_BOX_DEPLOYMENT_ID:-}" ]] || fail "DEPLOYMENT_IDENTITY_MISSING"
  [[ -n "${AI_BOX_SOURCE_COMMIT_SHA:-}" ]] || fail "SOURCE_COMMIT_MISSING"
  deployment_mode="${AI_BOX_DEPLOYMENT_MODE:-CUSTOMER_OWNED_CLOUD_PRIVATE}"
  [[ "${deployment_mode}" == CUSTOMER_OWNED_CLOUD_PRIVATE || "${deployment_mode}" == ON_SITE ]] || fail "DEPLOYMENT_MODE_INVALID"
  [[ -n "${RESTIC_PASSWORD_FILE:-}" ]] || fail "BACKUP_PRIVATE_FILE_MISSING"
  require_private_file "${RESTIC_PASSWORD_FILE}"
  operator_target validate-target "${target}" >/dev/null
  app_version="$(read_env_value APP_VERSION)"
  [[ -n "${app_version}" ]] || fail "APP_VERSION_MISSING"
  BACKUP_RUN_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
  backup_publish_start "${BACKUP_RUN_ID}" >/dev/null
  backup_validate_handoff "${BACKUP_RUN_ID}" >/dev/null
  stage="$(mktemp -d "${TMPDIR:-/tmp}/aibox-backup-stage.XXXXXXXX")"
  BACKUP_STAGE="${stage}"
  chmod 700 "${stage}"
  created_at="$(python3 -c 'from datetime import datetime,timezone; print(datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00","Z"))')"
  BACKUP_RESTART_REQUIRED=1
  compose stop aibox-api worker cleanup-worker model-provider-admin-worker keycloak >/dev/null
  BACKUP_CORE_ENTERED=1
  backup_core "${target}" "${stage}" "${BACKUP_RUN_ID}" "${created_at}" "${app_version}"
  BACKUP_CORE_SUCCEEDED=1
  backup_freeze_terminal "${BACKUP_RUN_ID}" SUCCEEDED >/dev/null
  BACKUP_TERMINAL_FROZEN=1
  backup_publish_terminal "${BACKUP_RUN_ID}" >/dev/null
  backup_finish 0
}

backup_core() {
  local target="$1" stage="$2" backup_run_id="$3" created_at="$4" app_version="$5" schema_revision
  local deployment_mode="${AI_BOX_DEPLOYMENT_MODE:-CUSTOMER_OWNED_CLOUD_PRIVATE}"
  local dump manifest release_metadata snapshot_log snapshot_id restic_version
  local -a key_args file_args
  dump="${stage}/product.pgdump"
  manifest="${stage}/aibox-backup-manifest-v1.json"
  release_metadata="${stage}/release-metadata.json"
  snapshot_log="${stage}/restic-backup.jsonl"
  BACKUP_PHASE=DUMP
  compose exec -T postgres pg_dump \
    -U "$(read_env_value POSTGRES_USER)" \
    -d "$(read_env_value POSTGRES_DB)" \
    -Fc --no-owner --no-privileges > "${dump}"
  [[ -s "${dump}" ]] || fail "POSTGRES_DUMP_EMPTY"
  BACKUP_PHASE=OPERATOR
  schema_revision="$(compose exec -T postgres psql -Atq -U "$(read_env_value POSTGRES_USER)" -d "$(read_env_value POSTGRES_DB)" -c 'SELECT version_num FROM alembic_version')"
  [[ -n "${schema_revision}" ]] || fail "SCHEMA_REVISION_MISSING"
  while IFS= read -r value; do
    [[ -n "${value}" ]] && key_args+=(--required-key-version "${value}")
  done < <(
    compose exec -T postgres psql -Atq -U "$(read_env_value POSTGRES_USER)" -d "$(read_env_value POSTGRES_DB)" \
      -c 'SELECT DISTINCT key_version FROM secret_records ORDER BY key_version'
  )
  file_args=(
    --file deploy/runtime.env
    --file gateway/constraints.txt
    --file gateway/normalizer-artifacts.json
    --file deploy/cloud-private/keycloak/aibox-realm.json
    --file deploy/cloud-private/compose.preprod.yaml
  )
  (
    cd "${ROOT_DIR}"
    python3 "${OPERATOR}" write-release-metadata \
      --output "${release_metadata}" \
      --source-commit-sha "${AI_BOX_SOURCE_COMMIT_SHA}" \
      --source-release "${app_version}" \
      --schema-revision "${schema_revision}" \
      --postgres-image "${POSTGRES_IMAGE}" \
      --keycloak-image "${KEYCLOAK_IMAGE}" \
      --restic-image "${RESTIC_IMAGE}" \
      --dify-version "${DIFY_VERSION}" \
      --dify-commit "${DIFY_COMMIT}" \
      "${file_args[@]}" >/dev/null
  )
  python3 "${OPERATOR}" write-manifest \
    --output "${manifest}" \
    --backup-run-id "${backup_run_id}" \
    --tenant-id "${AI_BOX_TENANT_ID}" \
    --deployment-id "${AI_BOX_DEPLOYMENT_ID}" \
    --deployment-mode "${deployment_mode}" \
    --created-at "${created_at}" \
    --source-commit-sha "${AI_BOX_SOURCE_COMMIT_SHA}" \
    --source-release "${app_version}" \
    --schema-revision "${schema_revision}" \
    --product-dump "${dump}" \
    --release-metadata "${release_metadata}" \
    --keycloak-image "${KEYCLOAK_IMAGE}" \
    "${key_args[@]}" >/dev/null

  BACKUP_PHASE=SNAPSHOT
  if [[ ! -f "${target}/restic/config" ]]; then
    restic_run "${target}" "${stage}" init >/dev/null
  fi
  restic_version="$(restic_run "${target}" "${stage}" version | head -n 1)"
  restic_run "${target}" "${stage}" backup --json \
    --host "${AI_BOX_DEPLOYMENT_ID}" --tag aibox-authoritative /backup-set > "${snapshot_log}"
  snapshot_id="$(jq -r 'select(.message_type == "summary") | .snapshot_id // empty' "${snapshot_log}" | tail -n 1)"
  [[ "${snapshot_id}" =~ ^[0-9a-f]{64}$ ]] || fail "RESTIC_SNAPSHOT_ID_INVALID"
  BACKUP_SNAPSHOT_ID="${snapshot_id}"
  BACKUP_PHASE=INTEGRITY
  BACKUP_INTEGRITY_STATUS=FAILED
  restic_restore_run "${target}" "${stage}" --no-lock check --read-data >/dev/null
  BACKUP_INTEGRITY_STATUS=PASSED
  BACKUP_ENCRYPTION_STATUS=VERIFIED
  BACKUP_PHASE=OPERATOR
  python3 "${OPERATOR}" write-receipt \
    --target "${target}" \
    --manifest "${manifest}" \
    --backup-run-id "${backup_run_id}" \
    --restic-version "${restic_version}" \
    --restic-snapshot-id "${snapshot_id}" \
    --source-commit-sha "${AI_BOX_SOURCE_COMMIT_SHA}" \
    --source-release "${app_version}" \
    "${FORBIDDEN_ARGS[@]}" >/dev/null
}

restore_test() {
  local target="$1" backup_run_id="$2" restore_test_id started_at restore_root
  local manifest receipt snapshot_id tenant_id deployment_id deployment_mode schema_revision restored_issuer
  local pg_name kc_name api_name network_name volume_name pg_password env_file recovery_env gateway_image probe_root
  local ephemeral_sentinel ephemeral_oidc ephemeral_human
  local probe_uid probe_gid cleanup_trap_command receipt_name
  [[ -n "${RESTIC_PASSWORD_FILE:-}" ]] || fail "RESTIC_PASSWORD_FILE_MISSING"
  [[ -n "${AI_BOX_RESTORE_SENTINEL_PROBE_FILE:-}" ]] || fail "RESTORE_SENTINEL_PROBE_FILE_MISSING"
  [[ -n "${AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE:-}" ]] || fail "RESTORE_OIDC_CREDENTIAL_FILE_MISSING"
  [[ -n "${AI_BOX_SECRET_RECOVERY_KEYRING_FILE:-}" ]] || fail "SECRET_RECOVERY_KEYRING_FILE_MISSING"
  [[ -n "${AI_BOX_RESTORE_GATEWAY_IMAGE:-}" ]] || fail "RESTORE_GATEWAY_IMAGE_MISSING"
  require_private_file "${RESTIC_PASSWORD_FILE}"
  require_root_private_file "${AI_BOX_RESTORE_SENTINEL_PROBE_FILE}"
  require_root_private_file "${AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE}"
  if [[ -n "${AI_BOX_RESTORE_HUMAN_CREDENTIAL_FILE:-}" ]]; then
    require_root_private_file "${AI_BOX_RESTORE_HUMAN_CREDENTIAL_FILE}"
  fi
  require_private_file "${AI_BOX_SECRET_RECOVERY_KEYRING_FILE}"
  operator_target validate-target "${target}" >/dev/null
  receipt="${target}/receipts/${backup_run_id}.json"
  [[ -f "${receipt}" ]] || fail "BACKUP_RECEIPT_MISSING"
  snapshot_id="$(jq -r '.restic_snapshot_id' "${receipt}")"
  restore_test_id="$(python3 -c 'import uuid; print(uuid.uuid4())')"
  started_at="$(python3 -c 'from datetime import datetime,timezone; print(datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00","Z"))')"
  restore_root="$(mktemp -d "${TMPDIR:-/tmp}/aibox-restore-test.${restore_test_id}.XXXXXXXX")"
  restore_root="$(cd "${restore_root}" && pwd -P)"
  chmod 700 "${restore_root}"
  network_name="aibox-restore-test-${restore_test_id}"
  volume_name="aibox-restore-test-pg-${restore_test_id}"
  pg_name="aibox-restore-test-pg-${restore_test_id}"
  kc_name="aibox-restore-test-kc-${restore_test_id}"
  api_name="aibox-restore-test-api-${restore_test_id}"
  env_file="${restore_root}/isolated.env"
  recovery_env="${restore_root}/isolated-secret.env"
  probe_root="${restore_root}/probe-receipts"
  ephemeral_sentinel="${restore_root}/restore-sentinel.gateway.json"
  ephemeral_oidc="${restore_root}/restore-oidc.gateway.json"
  ephemeral_human="${restore_root}/restore-human.gateway.json"
  mkdir -m 700 "${probe_root}"
  local -a restore_labels=(
    --label "com.ctbzai.aibox.restore-test=true"
    --label "com.ctbzai.aibox.restore-test-id=${restore_test_id}"
    --label "com.ctbzai.aibox.owner=cloud-private-backup"
  )
  local -a probe_receipt_names=(
    product-state.json
    secret-rebind.json
    identity-auth.json
  )
  local -a probe_entries=()

  cleanup_isolated() {
    local cleanup_restore_test_id="$1" cleanup_restore_root="$2"
    cleanup_labeled_restore_resources "${cleanup_restore_test_id}" || \
      printf 'AI_BOX_RESTORE_TEST:REFUSED_UNOWNED_RESOURCE_CLEANUP\n' >&2
    case "${cleanup_restore_root}" in
      /private/var/folders/*/T/aibox-restore-test."${cleanup_restore_test_id}".*|\
      /private/tmp/aibox-restore-test."${cleanup_restore_test_id}".*|\
      /tmp/aibox-restore-test."${cleanup_restore_test_id}".*)
        rm -rf -- "${cleanup_restore_root}"
        ;;
      *) printf 'AI_BOX_RESTORE_TEST:REFUSED_UNSAFE_CLEANUP\n' >&2 ;;
    esac
  }
  printf -v cleanup_trap_command 'cleanup_isolated %q %q' "${restore_test_id}" "${restore_root}"
  # shellcheck disable=SC2064  # Freeze the validated restore ID/root in the trap now.
  trap "${cleanup_trap_command}" EXIT INT TERM

  for resource in "${pg_name}" "${kc_name}" "${api_name}"; do
    ! docker container inspect "${resource}" >/dev/null 2>&1 || fail "RESTORE_TARGET_CONTAINER_EXISTS"
  done
  ! docker network inspect "${network_name}" >/dev/null 2>&1 || fail "RESTORE_TARGET_NETWORK_EXISTS"
  ! docker volume inspect "${volume_name}" >/dev/null 2>&1 || fail "RESTORE_TARGET_VOLUME_EXISTS"

  restic_restore_run "${target}" "${restore_root}" --no-lock restore "${snapshot_id}" --target /restore >/dev/null
  manifest="${restore_root}/backup-set/metadata/aibox-backup-manifest-v1.json"
  [[ -f "${manifest}" ]] || fail "RESTORED_MANIFEST_MISSING"
  local identity
  identity="$(python3 "${OPERATOR}" validate-backup \
    --target "${target}" --manifest "${manifest}" --backup-run-id "${backup_run_id}" \
    --policy-version "${POLICY_VERSION}" "${FORBIDDEN_ARGS[@]}")"
  tenant_id="$(jq -r '.tenant_id' <<<"${identity}")"
  deployment_id="$(jq -r '.deployment_id' <<<"${identity}")"
  deployment_mode="$(jq -r '.deployment_mode' <<<"${identity}")"
  schema_revision="$(jq -r '.schema_revision' <<<"${identity}")"
  python3 "${OPERATOR}" render-recovery-env \
    --manifest "${manifest}" \
    --recovery-keyring "${AI_BOX_SECRET_RECOVERY_KEYRING_FILE}" \
    --output "${recovery_env}" >/dev/null
  pg_password="$(openssl rand -hex 32)"
  install -m 600 /dev/null "${env_file}"
  {
    printf 'POSTGRES_PASSWORD=%s\n' "${pg_password}"
    printf 'POSTGRES_USER=aibox_restore\nPOSTGRES_DB=aibox_restore\n'
  } >> "${env_file}"

  docker network create --internal "${restore_labels[@]}" "${network_name}" >/dev/null
  docker volume create "${restore_labels[@]}" "${volume_name}" >/dev/null
  docker run -d --name "${pg_name}" --network "${network_name}" "${restore_labels[@]}" \
    --env-file "${env_file}" -v "${volume_name}:/var/lib/postgresql/data" "${POSTGRES_IMAGE}" >/dev/null
  local postgres_logs
  for _ in $(seq 1 40); do
    postgres_logs="$(docker logs "${pg_name}" 2>&1)"
    [[ "${postgres_logs}" == *'PostgreSQL init process complete; ready for start up.'* ]] && \
      docker exec "${pg_name}" pg_isready -U aibox_restore -d aibox_restore >/dev/null 2>&1 && break
    sleep 1
  done
  postgres_logs="$(docker logs "${pg_name}" 2>&1)"
  [[ "${postgres_logs}" == *'PostgreSQL init process complete; ready for start up.'* ]]
  docker exec "${pg_name}" pg_isready -U aibox_restore -d aibox_restore >/dev/null
  docker cp "${restore_root}/backup-set/metadata/product.pgdump" "${pg_name}:/tmp/product.pgdump"
  docker exec "${pg_name}" pg_restore --exit-on-error --single-transaction \
    --no-owner --no-privileges -U aibox_restore -d aibox_restore /tmp/product.pgdump

  gateway_image="${AI_BOX_RESTORE_GATEWAY_IMAGE}"
  docker image inspect "${gateway_image}" >/dev/null 2>&1 || fail "RESTORE_GATEWAY_IMAGE_INVALID"
  restored_issuer="$(docker run --rm --network "${network_name}" --env-file "${env_file}" \
    -e POSTGRES_HOST="${pg_name}" -e POSTGRES_PORT=5432 "${restore_labels[@]}" \
    -v "${ROOT_DIR}/scripts/resolve-restored-keycloak-issuer.py:/tmp/resolve-restored-keycloak-issuer.py:ro" \
    "${gateway_image}" python /tmp/resolve-restored-keycloak-issuer.py \
    --tenant-id "${tenant_id}" --deployment-id "${deployment_id}" | jq -er '.issuer')" \
    || fail "RESTORED_ISSUER_INVALID"

  local line_fence
  line_fence="$(python3 -c 'import time; print(int(time.time()) + 305)')"
  probe_uid="$(docker run --rm --network none --entrypoint id "${gateway_image}" -u)"
  probe_gid="$(docker run --rm --network none --entrypoint id "${gateway_image}" -g)"
  [[ "${probe_uid}" =~ ^[1-9][0-9]*$ && "${probe_gid}" =~ ^[1-9][0-9]*$ ]] \
    || fail "RESTORE_GATEWAY_USER_INVALID"
  prepare_ephemeral_restore_private_copy "${AI_BOX_RESTORE_SENTINEL_PROBE_FILE}" \
    "${ephemeral_sentinel}" "${probe_uid}" "${probe_gid}"
  prepare_ephemeral_restore_private_copy "${AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE}" \
    "${ephemeral_oidc}" "${probe_uid}" "${probe_gid}"
  if [[ -n "${AI_BOX_RESTORE_HUMAN_CREDENTIAL_FILE:-}" ]]; then
    prepare_ephemeral_restore_private_copy "${AI_BOX_RESTORE_HUMAN_CREDENTIAL_FILE}" \
      "${ephemeral_human}" "${probe_uid}" "${probe_gid}"
  fi
  chown "${probe_uid}:${probe_gid}" "${probe_root}"
  {
    printf 'POSTGRES_HOST=%s\nPOSTGRES_PORT=5432\n' "${pg_name}"
    printf 'POSTGRES_DB=aibox_restore\nPOSTGRES_USER=aibox_restore\nPOSTGRES_PASSWORD=%s\n' "${pg_password}"
    printf 'BOOTSTRAP_TOKEN=restore-test-disabled\n'
    printf 'AI_BOX_PUBLIC_ORIGIN=http://localhost:8080\nAI_BOX_KEYCLOAK_PUBLIC_ORIGIN=%s\n' "${restored_issuer%/realms/aibox}"
    printf 'KEYCLOAK_ISSUER=%s\n' "${restored_issuer}"
    printf 'KEYCLOAK_JWKS_URL=http://keycloak:8080/realms/aibox/protocol/openid-connect/certs\n'
    printf 'KEYCLOAK_AUDIENCE=ai-box-web\n'
    printf 'AI_BOX_LINE_HANDOFF_ENABLED=false\nAI_BOX_LINE_HANDOFF_KEY_POLICY_JSON={"v1":null}\n'
    printf 'AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE=%s\nAI_BOX_LINE_HANDOFF_CONFIG_GENERATION=1\n' "${line_fence}"
    printf 'DEPLOYMENT_MODE=%s\nDEPLOYMENT_ENVIRONMENT=TEST\n' "${deployment_mode}"
    printf 'APP_VERSION=%s\nAI_BOX_SOURCE_COMMIT_SHA=%s\n' "$(jq -r '.source_release' <<<"${identity}")" "$(jq -r '.source_commit_sha' <<<"${identity}")"
    printf 'DIFY_INTERNAL_URL=http://127.0.0.1:9\nORIGINAL_FILESTORE_ROOT=/var/lib/aibox/originals\n'
  } >> "${env_file}"

  docker run --rm --network "${network_name}" --env-file "${env_file}" "${restore_labels[@]}" \
    -v "${ROOT_DIR}/scripts/restore-product-smoke.py:/tmp/restore-product-smoke.py:ro" \
    -v "${restore_root}/backup-set/originals:/var/lib/aibox/originals:ro" \
    -v "${probe_root}:/run/aibox-restore-probes" \
    "${gateway_image}" python /tmp/restore-product-smoke.py \
    --original-root /var/lib/aibox/originals --expected-schema-revision "${schema_revision}" \
    --expected-tenant-id "${tenant_id}" --expected-deployment-id "${deployment_id}" \
    --expected-deployment-mode "${deployment_mode}" \
    --expire-line-pending --restore-test-id "${restore_test_id}" \
    --receipt /run/aibox-restore-probes/product-state.json

  docker run --rm --network "${network_name}" --env-file "${env_file}" --env-file "${recovery_env}" "${restore_labels[@]}" \
    -v "${ROOT_DIR}/scripts/backup-restore-sentinel.py:/tmp/backup-restore-sentinel.py:ro" \
    -v "${ephemeral_sentinel}:/run/secrets/restore-sentinel.json:ro" \
    -v "${probe_root}:/run/aibox-restore-probes" \
    "${gateway_image}" python /tmp/backup-restore-sentinel.py probe /run/secrets/restore-sentinel.json \
    --restore-test-id "${restore_test_id}" --receipt /run/aibox-restore-probes/secret-rebind.json

  docker run -d --name "${kc_name}" --network "${network_name}" --network-alias keycloak "${restore_labels[@]}" \
    -v "${restore_root}/backup-set/keycloak-data:/opt/keycloak/data" \
    "${KEYCLOAK_IMAGE}" start-dev --hostname "${restored_issuer%/realms/aibox}" >/dev/null
  for _ in $(seq 1 60); do
    docker exec "${kc_name}" bash -c 'exec 3<>/dev/tcp/127.0.0.1/8080' >/dev/null 2>&1 && break
    sleep 1
  done
  docker exec "${kc_name}" bash -c 'exec 3<>/dev/tcp/127.0.0.1/8080'

  docker run -d --name "${api_name}" --network "${network_name}" "${restore_labels[@]}" \
    --env-file "${env_file}" --env-file "${recovery_env}" \
    -v "${restore_root}/backup-set/originals:/var/lib/aibox/originals:ro" \
    "${gateway_image}" uvicorn app.main:app --host 0.0.0.0 --port 8000 >/dev/null
  for _ in $(seq 1 40); do
    docker exec "${api_name}" python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health',timeout=3).read()" >/dev/null 2>&1 && break
    sleep 1
  done
  docker exec "${api_name}" python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health',timeout=3).read()" >/dev/null
  docker run --rm --network "${network_name}" "${restore_labels[@]}" \
    -v "${ROOT_DIR}/scripts/restore-auth-smoke.py:/tmp/restore-auth-smoke.py:ro" \
    -v "${ephemeral_oidc}:/run/secrets/restore-oidc.json:ro" \
    -v "${probe_root}:/run/aibox-restore-probes" \
    "${gateway_image}" python /tmp/restore-auth-smoke.py \
    /run/secrets/restore-oidc.json \
    --keycloak-origin "http://${kc_name}:8080" \
    --gateway-origin "http://${api_name}:8000" \
    --expected-tenant-id "${tenant_id}" \
    --restore-test-id "${restore_test_id}" \
    --receipt /run/aibox-restore-probes/identity-auth.json || fail "RESTORE_AUTH_PROBE_FAILED"

  if [[ -n "${AI_BOX_RESTORE_HUMAN_CREDENTIAL_FILE:-}" ]]; then
    docker run --rm --network "${network_name}" "${restore_labels[@]}" \
      -v "${ROOT_DIR}/scripts/restore-human-auth-smoke.py:/tmp/restore-human-auth-smoke.py:ro" \
      -v "${ephemeral_human}:/run/secrets/restore-human.json:ro" \
      "${gateway_image}" python /tmp/restore-human-auth-smoke.py \
      /run/secrets/restore-human.json \
      --keycloak-origin "http://${kc_name}:8080" \
      --gateway-origin "http://${api_name}:8000" \
      --expected-tenant-id "${tenant_id}" || fail "RESTORE_HUMAN_WEB_OIDC_PROBE_FAILED"
  fi

  shopt -s dotglob nullglob
  probe_entries=("${probe_root}"/*)
  shopt -u dotglob nullglob
  [[ "${#probe_entries[@]}" == "${#probe_receipt_names[@]}" ]] \
    || fail "RESTORE_PROBE_RECEIPT_SET_INVALID"
  for receipt_name in "${probe_receipt_names[@]}"; do
    [[ -f "${probe_root}/${receipt_name}" && ! -L "${probe_root}/${receipt_name}" ]] \
      || fail "RESTORE_PROBE_RECEIPT_SET_INVALID"
    [[ "$(stat -c '%u:%g:%a' "${probe_root}/${receipt_name}")" == "${probe_uid}:${probe_gid}:600" ]] \
      || fail "RESTORE_PROBE_RECEIPT_METADATA_INVALID"
    chown root:root "${probe_root}/${receipt_name}"
    chmod 600 "${probe_root}/${receipt_name}"
  done
  chown root:root "${probe_root}"
  chmod 700 "${probe_root}"
  mkdir -p "${RESULT_ROOT}"
  chmod 700 "${RESULT_ROOT}"
  python3 "${OPERATOR}" finalize-result \
    --target "${target}" --manifest "${manifest}" --backup-run-id "${backup_run_id}" \
    --policy-version "${POLICY_VERSION}" --restore-test-id "${restore_test_id}" \
    --started-at "${started_at}" --result-root "${RESULT_ROOT}" \
    --probe-root "${probe_root}" "${FORBIDDEN_ARGS[@]}" >/dev/null
  cleanup_isolated "${restore_test_id}" "${restore_root}"
  trap - EXIT INT TERM
  printf 'AI_BOX_RESTORE_TEST:PASS:%s\n' "${restore_test_id}"
}

cleanup_restore_test() {
  local restore_test_id="$1"
  [[ "${restore_test_id}" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$ ]] \
    || fail "RESTORE_TEST_ID_INVALID"
  cleanup_labeled_restore_resources "${restore_test_id}" \
    || fail "RESTORE_TEST_RESOURCE_OWNERSHIP_MISMATCH"
  printf 'AI_BOX_RESTORE_TEST_CLEANUP:PASS:%s\n' "${restore_test_id}"
}

run_under_authoritative_backup_lock() {
  unset AI_BOX_OPERATOR_LOCK_HELD
  # shellcheck disable=SC2016 # expanded by the child bash, not here
  exec python3 "${LOCK_RUNNER}" --lock-file "${LOCK_FILE}" -- \
    bash -c 'source "$1"; shift; run_locked_backup "$@"' bash "$0" "$@"
}

run_locked_backup() {
  [[ "${AI_BOX_OPERATOR_LOCK_HELD:-0}" == "1" ]] || fail "BACKUP_LOCK_NOT_HELD"

  case "${1:-}" in
    init-target)
      [[ $# -eq 2 ]] || fail "USAGE_INIT_TARGET"
      operator_target init-target "$2"
      ;;
    prepare-sentinel)
      [[ $# -eq 3 ]] || fail "USAGE_PREPARE_SENTINEL"
      require_source_environment
      require_source_compose_state_root
      prepare_sentinel "$2" "$3"
      ;;
    backup)
      [[ $# -eq 2 ]] || fail "USAGE_BACKUP"
      require_source_environment
      require_source_compose_state_root
      backup "$2"
      ;;
    scheduled-backup)
      [[ $# -eq 2 ]] || fail "USAGE_SCHEDULED_BACKUP"
      [[ -n "${AI_BOX_BACKUP_SCHEDULE_CONFIG:-}" && -n "${AI_BOX_BACKUP_SCHEDULE_DIGEST:-}" ]] \
        || fail "BACKUP_SCHEDULE_CONFIG_MISSING"
      backup_schedule_check "$2"
      backup "$2" scheduled
      ;;
    restore-test)
      [[ $# -eq 3 ]] || fail "USAGE_RESTORE_TEST"
      restore_test "$2" "$3"
      ;;
    cleanup-restore-test)
      [[ $# -eq 2 ]] || fail "USAGE_CLEANUP_RESTORE_TEST"
      cleanup_restore_test "$2"
      ;;
    *) fail "USAGE" ;;
  esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  ensure_common
  run_under_authoritative_backup_lock "$@"
fi
