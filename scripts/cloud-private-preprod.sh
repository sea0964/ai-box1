#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${AI_BOX_PREPROD_ENV_FILE:-${ROOT_DIR}/.env.preprod}"
COMPOSE_FILE="${ROOT_DIR}/deploy/cloud-private/compose.preprod.yaml"
LINE_PUBLIC_COMPOSE_FILE="${ROOT_DIR}/deploy/cloud-private/compose.line-public.yaml"
RUNTIME_ENV="${ROOT_DIR}/deploy/runtime.env"
PROCESS_STATE_ROOT_PRESENT=0
PROCESS_STATE_ROOT_VALUE=""
if [[ "${AI_BOX_PREPROD_STATE_ROOT+x}" == "x" ]]; then
  PROCESS_STATE_ROOT_PRESENT=1
  PROCESS_STATE_ROOT_VALUE="${AI_BOX_PREPROD_STATE_ROOT}"
fi
STATE_ROOT="${PROCESS_STATE_ROOT_VALUE}"
if [[ -z "${STATE_ROOT}" ]]; then
  STATE_ROOT="${ROOT_DIR}/.runtime-preprod"
fi
AI_BOX_COMPOSE_PROJECT_NAME="${AI_BOX_PREPROD_COMPOSE_PROJECT_NAME:-aibox-customer-preprod}"
AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${AI_BOX_PREPROD_DIFY_COMPOSE_PROJECT_NAME:-aibox-customer-preprod-dify}"
AI_BOX_LINE_PUBLIC_PROJECT_NAME="aibox-line-public"

command_requires_explicit_state_root() {
  local command="$1"
  case "${command}" in
    provision-initial-knowledge-base)
      return 0
      ;;
    config|up|down|status|logs|runtime-compatibility|integrated-runtime-bootstrap|integrated-initial-knowledge-runtime-reconcile|integrated-knowledge-runtime-reconcile|integrated-answer-runtime-reconcile|product-manual-upload-smoke|product-manual-upload-fixture-remediate|product-demo-upload-runtime-rebuild|product-google-drive-demo|product-connector-runtime-reconcile|nas-smb-host-worker-install|nas-smb-host-worker-status|nas-smb-host-worker-disable)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

require_formal_candidate_state_root() {
  local authority_file configured_root resolved_root
  if [[ ! -f "${ROOT_DIR}/candidate-manifest.txt" ]]; then
    return 0
  fi
  for authority_file in "${ENV_FILE}" "${RUNTIME_ENV}"; do
    if [[ -f "${authority_file}" ]] && grep -q '^AI_BOX_PREPROD_STATE_ROOT=' "${authority_file}"; then
      echo "STOP=DIFY_STATE_ROOT_SOURCE_AMBIGUOUS" >&2
      return 2
    fi
  done
  if [[ "${PROCESS_STATE_ROOT_PRESENT}" != "1" || -z "${PROCESS_STATE_ROOT_VALUE}" ]]; then
    echo "STOP=DIFY_STATE_ROOT_REQUIRED" >&2
    return 2
  fi
  configured_root="${PROCESS_STATE_ROOT_VALUE}"
  if [[ "${configured_root}" != /* ]]; then
    echo "STOP=DIFY_STATE_ROOT_INVALID" >&2
    return 2
  fi
  if ! resolved_root="$(python3 -c '
import os
import sys

value = sys.argv[1]
if any(ord(character) < 32 or ord(character) == 127 for character in value):
    raise SystemExit(2)
print(os.path.realpath(value))
' "${configured_root}")"; then
    echo "STOP=DIFY_STATE_ROOT_INVALID" >&2
    return 2
  fi
  if [[ "${configured_root}" != "${resolved_root}" ]]; then
    echo "STOP=DIFY_STATE_ROOT_INVALID" >&2
    return 2
  fi
  case "${resolved_root}" in
    /|"${ROOT_DIR}"|"${ROOT_DIR}"/*)
      echo "STOP=DIFY_STATE_ROOT_INVALID" >&2
      return 2
      ;;
  esac
}

if [[ ! -f "${RUNTIME_ENV}" ]]; then
  echo "Missing runtime manifest: ${RUNTIME_ENV}" >&2
  exit 1
fi

COMMAND="${1:-status}"
if command_requires_explicit_state_root "${COMMAND}"; then
  require_formal_candidate_state_root || exit $?
fi

# shellcheck disable=SC1090
source "${RUNTIME_ENV}"

random_password() {
  openssl rand -hex 32
}

random_master_key() {
  openssl rand -base64 32 | tr '+/' '-_' | tr -d '=\n'
}

validate_generated_master_key() {
  SECRETSTORE_MASTER_KEY="$(read_env_value SECRETSTORE_MASTER_KEY)" python3 -c '
import base64
import os

value = os.environ["SECRETSTORE_MASTER_KEY"]
padded = value + "=" * ((4 - len(value) % 4) % 4)
key = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
if len(key) != 32:
    raise SystemExit("candidate master key must decode to exactly 32 bytes")
'
  echo "candidate secret configuration: PASS"
}

candidate_source_commit_sha() {
  if [[ -f "${ROOT_DIR}/candidate-manifest.txt" ]]; then
    awk -F= '$1 == "base_head" {print $2; exit}' \
      "${ROOT_DIR}/candidate-manifest.txt"
    return
  fi
  if git -C "${ROOT_DIR}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    git -C "${ROOT_DIR}" rev-parse HEAD
    return
  fi
  return 1
}

sha256_file() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    shasum -a 256 "$1" | awk '{print $1}'
  fi
}

bundle_candidate() {
  local output_dir="${1:-}"
  local list_file checksum_file path source_git_root private_head changed_path normalized_path
  if [[ -z "${output_dir}" ]]; then
    echo "bundle requires a new output directory" >&2
    exit 2
  fi
  if [[ -e "${output_dir}" ]]; then
    echo "Refusing to overwrite existing bundle path ${output_dir}" >&2
    exit 1
  fi
  # A transitional checkout may have removed private files whose original bytes
  # would otherwise be copied back into candidate-tracked.diff. Bundle only an
  # independently initialized Customer Data Plane source checkout.
  if ! source_git_root="$(git -C "${ROOT_DIR}" rev-parse --show-toplevel 2>/dev/null)" \
    || [[ "$(cd "${source_git_root}" && pwd -P)" != "$(cd "${ROOT_DIR}" && pwd -P)" ]] \
    || ! git -C "${ROOT_DIR}" rev-parse --verify 'HEAD^{commit}' >/dev/null 2>&1; then
    echo "PUBLIC_BUNDLE_REQUIRES_CLEAN_CUSTOMER_SOURCE: bundle requires its own Git source checkout" >&2
    exit 2
  fi
  if ! private_head="$(git -C "${ROOT_DIR}" ls-tree -r --name-only HEAD -- operations operations-web operations-safety operations-contracts archives)" \
    || [[ -n "${private_head}" ]]; then
    echo "PUBLIC_BUNDLE_REQUIRES_CLEAN_CUSTOMER_SOURCE: public bundle refuses private history in source HEAD" >&2
    exit 2
  fi
  # Excluded files must not re-enter through the provenance diff. Disable rename
  # detection here so renaming an excluded file cannot hide its original path.
  while IFS= read -r -d '' changed_path; do
    normalized_path="$(printf '%s' "${changed_path}" | LC_ALL=C tr '[:upper:]' '[:lower:]')"
    case "${normalized_path}" in
      .env|.env.*|*/.env|*/.env.*|*.pem|*.key|*.p12|*.pfx|*.log|*.sqlite|*.sqlite3|*.db|*.bundle|*/id_rsa|*/id_ed25519|operations|operations/*|operations-web|operations-web/*|operations-safety|operations-safety/*|operations-contracts|operations-contracts/*|archives|archives/*)
        echo "PUBLIC_BUNDLE_REQUIRES_CLEAN_CUSTOMER_SOURCE: excluded tracked changes cannot enter provenance diff" >&2
        exit 2
        ;;
    esac
  done < <(git -C "${ROOT_DIR}" diff HEAD --name-only --no-renames --no-ext-diff -z)
  list_file="$(mktemp)"
  checksum_file="$(mktemp)"

  while IFS= read -r -d '' path; do
    case "${path}" in
      operations|operations/*|operations-web|operations-web/*|operations-safety|operations-safety/*|operations-contracts|operations-contracts/*|archives|archives/*)
        echo "PUBLIC_BUNDLE_REQUIRES_CLEAN_CUSTOMER_SOURCE: private payload cannot be bundled" >&2
        rm -f "${list_file}" "${checksum_file}"
        exit 2
        ;;
      .env|.env.*|*/.env|*/.env.*|*.pem|*.key|*.log|*/id_rsa|*/id_ed25519)
        continue
        ;;
    esac
    if [[ "${path}" == *$'\n'* ]]; then
      echo "Candidate bundle refuses paths containing newlines" >&2
      exit 1
    fi
    if [[ -L "${ROOT_DIR}/${path}" ]]; then
      echo "PUBLIC_BUNDLE_REQUIRES_CLEAN_CUSTOMER_SOURCE: symlink cannot be bundled" >&2
      rm -f "${list_file}" "${checksum_file}"
      exit 2
    fi
    # A deleted tracked file is represented by the tracked diff, not by an
    # attempt to read a now-missing working-tree file into the archive.
    [[ -f "${ROOT_DIR}/${path}" ]] || continue
    printf '%s\n' "${path}" >> "${list_file}"
  done < <(git -C "${ROOT_DIR}" ls-files --cached --others --exclude-standard -z)

  LC_ALL=C sort -u -o "${list_file}" "${list_file}"
  mkdir "${output_dir}"
  # The caller may use umask 077, but Docker runs the copied gateway as uid 10001.
  # Preserve the source file modes instead of silently stripping world-read bits.
  tar -C "${ROOT_DIR}" -cf - -T "${list_file}" | (umask 022; tar -C "${output_dir}" -xf -)
  git -C "${ROOT_DIR}" status --short --untracked-files=all > "${output_dir}/candidate-git-status.txt"
  git -C "${ROOT_DIR}" diff HEAD --binary --no-ext-diff > "${output_dir}/candidate-tracked.diff"

  (
    cd "${output_dir}"
    find . -type f \
      ! -name candidate-files.sha256 \
      ! -name candidate-manifest.txt \
      -print | sed 's#^./##' | LC_ALL=C sort | while IFS= read -r path; do
        printf '%s  %s\n' "$(sha256_file "${path}")" "${path}"
      done
  ) > "${checksum_file}"
  mv "${checksum_file}" "${output_dir}/candidate-files.sha256"

  {
    printf 'format=aibox-candidate-bundle-v1\n'
    printf 'base_head=%s\n' "$(git -C "${ROOT_DIR}" rev-parse HEAD)"
    printf 'git_status_sha256=%s\n' "$(sha256_file "${output_dir}/candidate-git-status.txt")"
    printf 'tracked_diff_sha256=%s\n' "$(sha256_file "${output_dir}/candidate-tracked.diff")"
    printf 'file_manifest_sha256=%s\n' "$(sha256_file "${output_dir}/candidate-files.sha256")"
    for path in deploy/runtime.env gateway/constraints.txt web/package-lock.json gateway/normalizer-artifacts.json; do
      printf '%s_sha256=%s\n' "${path//\//_}" "$(sha256_file "${output_dir}/${path}")"
    done
  } > "${output_dir}/candidate-manifest.txt"
  rm -f "${list_file}"
  echo "Candidate bundle created at ${output_dir}"
  echo "candidate manifest SHA-256: $(sha256_file "${output_dir}/candidate-manifest.txt")"
}

validate_candidate_manifest() {
  local bundle_root="$1"
  local manifest="${bundle_root}/candidate-manifest.txt"
  local key expected actual path
  awk -F= '
    BEGIN {
      required["format"] = "format"
      required["base_head"] = "head"
      required["git_status_sha256"] = "sha"
      required["tracked_diff_sha256"] = "sha"
      required["file_manifest_sha256"] = "sha"
      required["deploy_runtime.env_sha256"] = "sha"
      required["gateway_constraints.txt_sha256"] = "sha"
      required["web_package-lock.json_sha256"] = "sha"
      required["gateway_normalizer-artifacts.json_sha256"] = "sha"
    }
    {
      key = $1
      value = substr($0, length(key) + 2)
      if (!(key in required)) {
        print "Candidate manifest contains unknown key: " key > "/dev/stderr"
        failed = 1
        next
      }
      if (seen[key]++) {
        print "Candidate manifest contains duplicate key: " key > "/dev/stderr"
        failed = 1
        next
      }
      if (required[key] == "format" && value != "aibox-candidate-bundle-v1") {
        print "Candidate manifest has invalid format" > "/dev/stderr"
        failed = 1
      } else if (required[key] == "head" && (length(value) != 40 || value !~ /^[0-9a-fA-F]+$/)) {
        print "Candidate manifest has invalid base_head" > "/dev/stderr"
        failed = 1
      } else if (required[key] == "sha" && (length(value) != 64 || value !~ /^[0-9a-fA-F]+$/)) {
        print "Candidate manifest has invalid SHA-256: " key > "/dev/stderr"
        failed = 1
      }
    }
    END {
      for (key in required) {
        if (!seen[key]) {
          print "Candidate manifest is missing mandatory key: " key > "/dev/stderr"
          failed = 1
        }
      }
      exit failed
    }
  ' "${manifest}" || return 1

  for key in \
    git_status_sha256 \
    tracked_diff_sha256 \
    file_manifest_sha256 \
    deploy_runtime.env_sha256 \
    gateway_constraints.txt_sha256 \
    web_package-lock.json_sha256 \
    gateway_normalizer-artifacts.json_sha256; do
    case "${key}" in
      git_status_sha256) path="candidate-git-status.txt" ;;
      tracked_diff_sha256) path="candidate-tracked.diff" ;;
      file_manifest_sha256) path="candidate-files.sha256" ;;
      deploy_runtime.env_sha256) path="deploy/runtime.env" ;;
      gateway_constraints.txt_sha256) path="gateway/constraints.txt" ;;
      web_package-lock.json_sha256) path="web/package-lock.json" ;;
      gateway_normalizer-artifacts.json_sha256) path="gateway/normalizer-artifacts.json" ;;
    esac
    expected="$(awk -F= -v key="${key}" '$1 == key {sub(/^[^=]*=/, ""); print; exit}' "${manifest}")"
    actual="$(sha256_file "${bundle_root}/${path}")"
    if [[ "${actual}" != "${expected}" ]]; then
      echo "Candidate manifest ${key} mismatch" >&2
      return 1
    fi
  done
}

verify_bundle() {
  local bundle_root="${1:-${ROOT_DIR}}"
  local expected path actual expected_files actual_files unexpected
  if [[ ! -f "${bundle_root}/candidate-manifest.txt" || ! -f "${bundle_root}/candidate-files.sha256" ]]; then
    echo "Candidate bundle provenance files are missing" >&2
    return 1
  fi
  validate_candidate_manifest "${bundle_root}" || return 1
  expected_files="$(mktemp)"
  actual_files="$(mktemp)"
  sed 's/^[0-9a-fA-F]\{64\}  //' "${bundle_root}/candidate-files.sha256" > "${expected_files}"
  printf '%s\n' candidate-files.sha256 candidate-manifest.txt >> "${expected_files}"
  LC_ALL=C sort -u -o "${expected_files}" "${expected_files}"
  (
    cd "${bundle_root}"
    find . -type f -print | sed 's#^./##' | LC_ALL=C sort > "${actual_files}"
  )
  unexpected="$(comm -13 "${expected_files}" "${actual_files}" | head -n 1)"
  rm -f "${expected_files}" "${actual_files}"
  if [[ -n "${unexpected}" ]]; then
    echo "Candidate bundle contains unmanifested file: ${unexpected}" >&2
    return 1
  fi
  while IFS='  ' read -r expected path; do
    path="${path# }"
    if [[ -z "${expected}" || -z "${path}" || "${path}" = /* || "${path}" == *".."* ]]; then
      echo "Candidate bundle manifest contains an unsafe path" >&2
      return 1
    fi
    if [[ ! -f "${bundle_root}/${path}" ]]; then
      echo "Candidate bundle file missing: ${path}" >&2
      return 1
    fi
    actual="$(sha256_file "${bundle_root}/${path}")"
    if [[ "${actual}" != "${expected}" ]]; then
      echo "Candidate bundle digest mismatch: ${path}" >&2
      return 1
    fi
  done < "${bundle_root}/candidate-files.sha256"
  if ! python3 - "${bundle_root}" <<'PY'
import os
import stat
import sys
from pathlib import Path

root = Path(sys.argv[1])
for relative in ("gateway/app", "gateway/alembic"):
    tree = root / relative
    for directory, _, files in os.walk(tree):
        current = Path(directory)
        if not stat.S_IMODE(current.stat().st_mode) & stat.S_IXOTH:
            print(f"Candidate bundle runtime directory is not traversable by non-root: {current.relative_to(root)}", file=sys.stderr)
            sys.exit(1)
        for name in files:
            path = current / name
            if not stat.S_IMODE(path.stat().st_mode) & stat.S_IROTH:
                print(f"Candidate bundle runtime file is not readable by non-root: {path.relative_to(root)}", file=sys.stderr)
                sys.exit(1)
PY
  then
    return 1
  fi
  echo "candidate bundle verification: PASS"
}

archive_candidate() {
  local bundle_root="${1:-}"
  local archive_path="${2:-}"
  local verify_root
  if [[ -z "${bundle_root}" || -z "${archive_path}" ]]; then
    echo "archive requires a verified bundle directory and a new tar path" >&2
    exit 2
  fi
  if [[ -e "${archive_path}" ]]; then
    echo "Refusing to overwrite existing archive path ${archive_path}" >&2
    exit 1
  fi
  verify_bundle "${bundle_root}"
  COPYFILE_DISABLE=1 tar -C "${bundle_root}" -cf "${archive_path}" .
  verify_root="$(mktemp -d)"
  if ! (umask 022; COPYFILE_DISABLE=1 tar -C "${verify_root}" -xf "${archive_path}") || ! verify_bundle "${verify_root}"; then
    rm -rf "${verify_root}"
    echo "Candidate archive round-trip verification failed" >&2
    return 1
  fi
  rm -rf "${verify_root}"
  echo "Candidate archive created at ${archive_path}"
  echo "candidate archive SHA-256: $(sha256_file "${archive_path}")"
}

init_env() {
  local source_commit_sha oauth_configuration
  if [[ -e "${ENV_FILE}" ]]; then
    echo "Refusing to overwrite existing ${ENV_FILE}" >&2
    exit 1
  fi
  oauth_configuration="$(python3 -c '
import os
import re
import runpy
import sys

helper = runpy.run_path(sys.argv[1])
try:
    for key in ("AI_BOX_PUBLIC_ORIGIN", "AI_BOX_KEYCLOAK_PUBLIC_ORIGIN"):
        helper["validate_public_origin"](os.environ.get(key, ""))
    admin_email = os.environ.get("AI_BOX_INITIAL_ADMIN_EMAIL", "")
    if not re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+", admin_email):
        raise ValueError
    keys = ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET")
    values = [os.environ.get(key, "") for key in keys]
    if any(values):
        if not all(values):
            raise ValueError
        for value in values:
            if (value.strip() != value or value == "changeme"
                or value.startswith("replace-with-")
                or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                raise ValueError
except (ValueError, helper["ReconciliationError"]):
    raise SystemExit("Invalid install configuration: provide exact public origins, AI_BOX_INITIAL_ADMIN_EMAIL, and paired optional Google OAuth credentials") from None
if all(values):
    quote = chr(39)
    for key, value in zip(keys, values):
        escaped = value.replace(quote, chr(92) + quote)
        print(key + "=" + quote + escaped + quote)
' "${ROOT_DIR}/scripts/reconcile-keycloak-browser-client.py")" || return 2
  source_commit_sha="$(candidate_source_commit_sha)" || {
    echo "Cannot resolve candidate source commit identity" >&2
    exit 1
  }
  umask 077
  # shellcheck disable=SC2174 # only the env file's own directory needs mode 700
  mkdir -p -m 700 "$(dirname "${ENV_FILE}")"
  install -m 600 /dev/null "${ENV_FILE}"
  {
    printf 'APP_VERSION=0.1.0\n'
    printf 'POSTGRES_IMAGE=%s\n' "${POSTGRES_IMAGE}"
    printf 'KEYCLOAK_IMAGE=%s\n' "${KEYCLOAK_IMAGE}"
    printf 'CADDY_IMAGE=%s\n' "${CADDY_IMAGE}"
    printf 'RESTIC_IMAGE=%s\n' "${RESTIC_IMAGE}"
    printf 'POSTGRES_DB=aibox\nPOSTGRES_USER=aibox\n'
    printf 'POSTGRES_PASSWORD=%s\n' "$(random_password)"
    printf 'BOOTSTRAP_TOKEN=%s\n' "$(random_password)"
    printf 'SECRETSTORE_MASTER_KEY=%s\n' "$(random_master_key)"
    printf 'KC_BOOTSTRAP_ADMIN_USERNAME=aibox-admin\n'
    printf 'KC_BOOTSTRAP_ADMIN_PASSWORD=%s\n' "$(random_password)"
    printf 'AI_BOX_INITIAL_ADMIN_TENANT_NAME=AI Box\n'
    printf 'AI_BOX_INITIAL_ADMIN_USERNAME=tenant-admin\n'
    printf 'AI_BOX_INITIAL_ADMIN_DISPLAY_NAME=AI Box 管理員\n'
    printf 'AI_BOX_INITIAL_ADMIN_EMAIL=%s\n' "${AI_BOX_INITIAL_ADMIN_EMAIL}"
    printf 'AI_BOX_INITIAL_ADMIN_PASSWORD=%s\n' "$(random_password)"
    printf 'DIFY_SMOKE_ADMIN_PASSWORD=%s\n' "$(random_password)"
    printf 'AI_BOX_LOCAL_EMBEDDING_ENABLED=false\n'
    printf 'AI_BOX_DIFY_EMBEDDING_BASE_URL=\n'
    printf 'AI_BOX_PUBLIC_ORIGIN=%s\n' "${AI_BOX_PUBLIC_ORIGIN}"
    printf 'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN=%s\n' "${AI_BOX_KEYCLOAK_PUBLIC_ORIGIN}"
    printf 'KEYCLOAK_PUBLIC_ORIGIN=%s\n' "${AI_BOX_KEYCLOAK_PUBLIC_ORIGIN}"
    printf 'KEYCLOAK_ISSUER=%s/realms/aibox\n' "${AI_BOX_KEYCLOAK_PUBLIC_ORIGIN}"
    if [[ -n "${oauth_configuration}" ]]; then
      printf '%s\n' "${oauth_configuration}"
    fi
    printf 'AI_BOX_SOURCE_COMMIT_SHA=%s\n' "${source_commit_sha}"
    printf 'AI_BOX_LINE_HANDOFF_ENABLED=false\n'
    printf 'AI_BOX_LINE_HANDOFF_KEY_POLICY_JSON={"v1":null}\n'
    printf 'AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE=0\n'
    printf 'AI_BOX_LINE_HANDOFF_CONFIG_GENERATION=1\n'
    printf 'CADDY_HTTP_PORT=8080\nKEYCLOAK_HTTP_PORT=8081\nDIFY_HTTP_PORT=8082\n'
  } >> "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  validate_generated_master_key
  echo "Created root-only candidate environment at ${ENV_FILE}"
}

require_env() {
  if [[ ! -f "${ENV_FILE}" ]]; then
    echo "Missing ${ENV_FILE}; run: bash scripts/cloud-private-preprod.sh init-env" >&2
    exit 1
  fi
  chmod 600 "${ENV_FILE}"
}

read_env_value() {
  local key="$1"
  awk -F= -v key="${key}" '$1 == key {sub(/^[^=]*=/, ""); print; exit}' "${ENV_FILE}"
}

require_candidate_source_commit_sha() {
  local expected actual count
  expected="$(candidate_source_commit_sha)" || {
    echo "STOP=CANDIDATE_SOURCE_COMMIT_SHA_UNAVAILABLE" >&2
    return 2
  }
  count="$(grep -c '^AI_BOX_SOURCE_COMMIT_SHA=' "${ENV_FILE}" || true)"
  actual="$(read_env_value AI_BOX_SOURCE_COMMIT_SHA)"
  if [[ "${count}" -ne 1 || ! "${expected}" =~ ^[0-9a-f]{40}$ || "${actual}" != "${expected}" ]]; then
    echo "STOP=CANDIDATE_SOURCE_COMMIT_SHA_MISMATCH" >&2
    return 2
  fi
}

ensure_initial_admin_configuration() {
  local key count present=0
  local tenant_name username display_name email
  local target_tenant_id target_deployment_id configured_tenant_id configured_deployment_id
  local target_present=0
  local -a keys=(
    AI_BOX_INITIAL_ADMIN_TENANT_NAME
    AI_BOX_INITIAL_ADMIN_USERNAME
    AI_BOX_INITIAL_ADMIN_DISPLAY_NAME
    AI_BOX_INITIAL_ADMIN_EMAIL
    AI_BOX_INITIAL_ADMIN_PASSWORD
  )
  for key in "${keys[@]}"; do
    count="$(grep -c "^${key}=" "${ENV_FILE}" || true)"
    if [[ "${count}" -gt 1 ]]; then
      echo "Duplicate ${key} in ${ENV_FILE}" >&2
      return 2
    fi
    present=$((present + count))
  done
  if [[ "${present}" -ne 0 && "${present}" -ne "${#keys[@]}" ]]; then
    echo "Partial initial admin configuration in ${ENV_FILE}" >&2
    return 2
  fi
  if [[ "${present}" -eq 0 ]]; then
    tenant_name="${AI_BOX_INITIAL_ADMIN_TENANT_NAME:-}"
    username="${AI_BOX_INITIAL_ADMIN_USERNAME:-}"
    display_name="${AI_BOX_INITIAL_ADMIN_DISPLAY_NAME:-}"
    email="${AI_BOX_INITIAL_ADMIN_EMAIL:-}"
    if [[ -z "${tenant_name}" || -z "${username}" || -z "${display_name}" || -z "${email}" \
      || "${tenant_name}" == *$'\n'* || "${username}" == *$'\n'* \
      || "${display_name}" == *$'\n'* || "${email}" == *$'\n'* ]]; then
      echo "Legacy candidate env requires exact non-secret initial admin identity inputs" >&2
      return 2
    fi
    {
      printf 'AI_BOX_INITIAL_ADMIN_TENANT_NAME=%s\n' "${tenant_name}"
      printf 'AI_BOX_INITIAL_ADMIN_USERNAME=%s\n' "${username}"
      printf 'AI_BOX_INITIAL_ADMIN_DISPLAY_NAME=%s\n' "${display_name}"
      printf 'AI_BOX_INITIAL_ADMIN_EMAIL=%s\n' "${email}"
      printf 'AI_BOX_INITIAL_ADMIN_PASSWORD=%s\n' "$(random_password)"
    } >> "${ENV_FILE}"
    chmod 600 "${ENV_FILE}"
    echo "Added initial admin configuration to the existing root-only candidate env."
  fi

  for key in AI_BOX_INITIAL_ADMIN_TENANT_ID AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID; do
    count="$(grep -c "^${key}=" "${ENV_FILE}" || true)"
    if [[ "${count}" -gt 1 ]]; then
      echo "Duplicate ${key} in ${ENV_FILE}" >&2
      return 2
    fi
    target_present=$((target_present + count))
  done
  if [[ "${target_present}" -eq 1 ]]; then
    echo "Partial initial admin target configuration in ${ENV_FILE}" >&2
    return 2
  fi

  target_tenant_id="${AI_BOX_INITIAL_ADMIN_TENANT_ID:-}"
  target_deployment_id="${AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID:-}"
  if [[ "${target_present}" -eq 2 ]]; then
    configured_tenant_id="$(read_env_value AI_BOX_INITIAL_ADMIN_TENANT_ID)"
    configured_deployment_id="$(read_env_value AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID)"
    require_canonical_uuid "${configured_tenant_id}" "AI_BOX_INITIAL_ADMIN_TENANT_ID" || return 2
    require_canonical_uuid "${configured_deployment_id}" "AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID" || return 2
    if [[ -n "${target_tenant_id}" && "${target_tenant_id}" != "${configured_tenant_id}" ]] \
      || [[ -n "${target_deployment_id}" && "${target_deployment_id}" != "${configured_deployment_id}" ]]; then
      echo "Initial admin target inputs do not match ${ENV_FILE}" >&2
      return 2
    fi
    return 0
  fi

  if [[ -z "${target_tenant_id}" && -z "${target_deployment_id}" ]]; then
    return 0
  fi
  if [[ -z "${target_tenant_id}" || -z "${target_deployment_id}" ]]; then
    echo "Initial admin target tenant and deployment must be provided together" >&2
    return 2
  fi
  require_canonical_uuid "${target_tenant_id}" "AI_BOX_INITIAL_ADMIN_TENANT_ID" || return 2
  require_canonical_uuid "${target_deployment_id}" "AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID" || return 2
  {
    printf 'AI_BOX_INITIAL_ADMIN_TENANT_ID=%s\n' "${target_tenant_id}"
    printf 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID=%s\n' "${target_deployment_id}"
  } >> "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  echo "Added exact initial admin target to the existing root-only candidate env."
}

require_canonical_uuid() {
  local value="$1"
  local name="$2"
  if [[ ! "${value}" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]]; then
    echo "${name} must be a canonical UUID" >&2
    return 2
  fi
}

persist_initial_admin_target_pair() {
  local tenant_id="$1"
  local deployment_id="$2"
  local configured_tenant_id configured_deployment_id
  require_canonical_uuid "${tenant_id}" "initial admin result tenant_id" || return 2
  require_canonical_uuid "${deployment_id}" "initial admin result deployment_id" || return 2
  configured_tenant_id="$(read_env_value AI_BOX_INITIAL_ADMIN_TENANT_ID)"
  configured_deployment_id="$(read_env_value AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID)"
  if [[ -n "${configured_tenant_id}" || -n "${configured_deployment_id}" ]]; then
    if [[ "${configured_tenant_id}" != "${tenant_id}" || "${configured_deployment_id}" != "${deployment_id}" ]]; then
      echo "Initial admin result does not match the configured target" >&2
      return 2
    fi
    return 0
  fi
  {
    printf 'AI_BOX_INITIAL_ADMIN_TENANT_ID=%s\n' "${tenant_id}"
    printf 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID=%s\n' "${deployment_id}"
  } >> "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  echo "Saved the exact initial admin target in the root-only candidate env."
}

postgres_socket_dir() {
  printf '%s\n' "${STATE_ROOT}/postgres-socket"
}

ensure_postgres_socket_dir() {
  local socket_dir postgres_identity postgres_uid postgres_gid
  socket_dir="$(postgres_socket_dir)"
  postgres_identity="$(docker run --rm --network none --entrypoint sh "${POSTGRES_IMAGE}" -c 'printf "%s:%s\\n" "$(id -u postgres)" "$(id -g postgres)"')"
  if [[ ! "${postgres_identity}" =~ ^[0-9]+:[0-9]+$ ]]; then
    echo "Cannot resolve the pinned PostgreSQL runtime identity" >&2
    return 1
  fi
  postgres_uid="${postgres_identity%%:*}"
  postgres_gid="${postgres_identity##*:}"
  install -d -m 0770 "${socket_dir}"
  chown "${postgres_uid}:${postgres_gid}" "${socket_dir}"
  chmod 0770 "${socket_dir}"
}

candidate_compose() {
  AI_BOX_POSTGRES_SOCKET_DIR="$(postgres_socket_dir)" \
  AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${AI_BOX_DIFY_COMPOSE_PROJECT_NAME}" \
    docker compose --env-file "${ENV_FILE}" -p "${AI_BOX_COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" "$@"
}

line_public_compose() {
  docker compose --env-file "${ENV_FILE}" -p "${AI_BOX_LINE_PUBLIC_PROJECT_NAME}" -f "${LINE_PUBLIC_COMPOSE_FILE}" "$@"
}

sanitized_candidate_compose() {
  env -i PATH="${PATH}" \
    AI_BOX_POSTGRES_SOCKET_DIR="$(postgres_socket_dir)" \
    AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${AI_BOX_DIFY_COMPOSE_PROJECT_NAME}" \
    docker compose --env-file "${ENV_FILE}" -p "${AI_BOX_COMPOSE_PROJECT_NAME}" -f "${COMPOSE_FILE}" "$@"
}

sanitized_line_public_compose() {
  env -i PATH="${PATH}" docker compose --env-file "${ENV_FILE}" -p "${AI_BOX_LINE_PUBLIC_PROJECT_NAME}" -f "${LINE_PUBLIC_COMPOSE_FILE}" "$@"
}

require_line_public_dependencies() {
  local running_services
  running_services="$(candidate_compose ps --status running --services aibox-api keycloak)"
  if ! grep -qx 'aibox-api' <<<"${running_services}" || ! grep -qx 'keycloak' <<<"${running_services}"; then
    echo "LINE public edge requires the existing API and Identity services to be running" >&2
    return 1
  fi
}

require_line_public_origin_configuration() {
  local key expected actual count
  while IFS='|' read -r key expected; do
    count="$(grep -c "^${key}=" "${ENV_FILE}" || true)"
    if [[ "${count}" -gt 1 ]]; then
      echo "Duplicate ${key} in ${ENV_FILE}" >&2
      return 1
    fi
    if [[ "${count}" -ne 1 ]]; then
      echo "LINE public origin configuration ${key} is invalid" >&2
      return 1
    fi
    if printenv "${key}" >/dev/null 2>&1; then
      echo "Process environment shadows ${key}" >&2
      return 1
    fi
    actual="$(read_env_value "${key}")"
    if [[ "${actual}" != "${expected}" ]]; then
      echo "LINE public origin configuration ${key} is invalid" >&2
      return 1
    fi
  done <<'EOF'
AI_BOX_PUBLIC_ORIGIN|https://aibox.example.com
AI_BOX_KEYCLOAK_PUBLIC_ORIGIN|https://aibox.example.com
KEYCLOAK_PUBLIC_ORIGIN|https://aibox.example.com
KEYCLOAK_ISSUER|https://aibox.example.com/realms/aibox
EOF
}

require_line_handoff_activation_configuration() {
  local key count enabled policy recovery_not_before generation source_commit_sha manifest_sha ntp utc_now
  for key in \
    AI_BOX_SOURCE_COMMIT_SHA \
    AI_BOX_LINE_HANDOFF_ENABLED \
    AI_BOX_LINE_HANDOFF_KEY_POLICY_JSON \
    AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE \
    AI_BOX_LINE_HANDOFF_CONFIG_GENERATION; do
    count="$(grep -c "^${key}=" "${ENV_FILE}" || true)"
    if [[ "${count}" -ne 1 ]]; then
      echo "LINE handoff activation configuration ${key} is invalid" >&2
      return 1
    fi
    if printenv "${key}" >/dev/null 2>&1; then
      echo "Process environment shadows ${key}" >&2
      return 1
    fi
  done

  enabled="$(read_env_value AI_BOX_LINE_HANDOFF_ENABLED)"
  policy="$(read_env_value AI_BOX_LINE_HANDOFF_KEY_POLICY_JSON)"
  recovery_not_before="$(read_env_value AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE)"
  generation="$(read_env_value AI_BOX_LINE_HANDOFF_CONFIG_GENERATION)"
  source_commit_sha="$(read_env_value AI_BOX_SOURCE_COMMIT_SHA)"
  manifest_sha="$(candidate_source_commit_sha)" || {
    echo "LINE handoff activation cannot resolve candidate source identity" >&2
    return 1
  }
  utc_now="$(date -u +%s 2>/dev/null || true)"

  if [[ "${enabled}" != "true" ]] \
    || [[ ! "${recovery_not_before}" =~ ^[0-9]+$ ]] \
    || [[ ! "${generation}" =~ ^[1-9][0-9]*$ ]] \
    || (( generation <= 1 )) \
    || [[ ! "${source_commit_sha}" =~ ^[0-9a-f]{40}$ ]] \
    || [[ "${source_commit_sha}" != "${manifest_sha}" ]] \
    || [[ ! "${utc_now}" =~ ^[0-9]+$ ]] \
    || (( recovery_not_before > utc_now )); then
    echo "LINE handoff activation security bundle is invalid" >&2
    return 1
  fi
  if ! python3 - "${policy}" <<'PY'
import json
import re
import sys

try:
    value = json.loads(sys.argv[1])
except (json.JSONDecodeError, TypeError, ValueError):
    raise SystemExit(1)
if not isinstance(value, dict) or not value:
    raise SystemExit(1)
if any(re.fullmatch(r"[A-Za-z0-9._-]{1,32}", key) is None for key in value):
    raise SystemExit(1)
PY
  then
    echo "LINE handoff key policy is invalid" >&2
    return 1
  fi

  ntp="$(timedatectl show --property=NTPSynchronized --value 2>/dev/null || true)"
  if [[ "${ntp}" != "yes" ]]; then
    echo "LINE handoff activation requires synchronized NTP" >&2
    return 1
  fi
}

require_line_public_resolved_configuration() {
  if ! sanitized_candidate_compose config --format json | python3 -c '
import json
import sys

try:
    config = json.load(sys.stdin)
    checks = (
        (("services", "aibox-api", "environment", "AI_BOX_PUBLIC_ORIGIN"), "https://aibox.example.com", "AI_BOX_PUBLIC_ORIGIN"),
        (("services", "aibox-api", "environment", "AI_BOX_KEYCLOAK_PUBLIC_ORIGIN"), "https://aibox.example.com", "AI_BOX_KEYCLOAK_PUBLIC_ORIGIN"),
        (("services", "aibox-api", "environment", "KEYCLOAK_ISSUER"), "https://aibox.example.com/realms/aibox", "KEYCLOAK_ISSUER"),
        (("services", "keycloak", "environment", "KC_HOSTNAME"), "https://aibox.example.com", "KC_HOSTNAME"),
        (("services", "web", "build", "args", "VITE_AI_BOX_PUBLIC_ORIGIN"), "https://aibox.example.com", "internal VITE_AI_BOX_PUBLIC_ORIGIN"),
        (("services", "web", "build", "args", "VITE_OIDC_AUTHORITY"), "https://aibox.example.com/realms/aibox", "internal VITE_OIDC_AUTHORITY"),
        (("services", "web", "build", "args", "VITE_OIDC_CLIENT_ID"), "ai-box-web", "internal VITE_OIDC_CLIENT_ID"),
    )
    for path, expected, label in checks:
        value = config
        for part in path:
            value = value[part]
        if value != expected:
            print(f"LINE public resolved configuration {label} is invalid", file=sys.stderr)
            raise SystemExit(1)
except (KeyError, TypeError, ValueError, json.JSONDecodeError):
    print("LINE public resolved base Compose configuration is invalid", file=sys.stderr)
    raise SystemExit(1)
'; then
    return 1
  fi

  if ! sanitized_line_public_compose config --format json | python3 -c '
import json
import sys

try:
    config = json.load(sys.stdin)
    checks = (
        (("services", "line-public-web", "build", "args", "VITE_AI_BOX_PUBLIC_ORIGIN"), "https://aibox.example.com", "public VITE_AI_BOX_PUBLIC_ORIGIN"),
        (("services", "line-public-web", "build", "args", "VITE_OIDC_AUTHORITY"), "https://aibox.example.com/realms/aibox", "public VITE_OIDC_AUTHORITY"),
        (("services", "line-public-web", "build", "args", "VITE_OIDC_CLIENT_ID"), "ai-box-web", "public VITE_OIDC_CLIENT_ID"),
        (("services", "line-public-web", "build", "args", "VITE_PUBLIC_DEMO_MODE"), "true", "public VITE_PUBLIC_DEMO_MODE"),
    )
    for path, expected, label in checks:
        value = config
        for part in path:
            value = value[part]
        if value != expected:
            print(f"LINE public resolved configuration {label} is invalid", file=sys.stderr)
            raise SystemExit(1)
except (KeyError, TypeError, ValueError, json.JSONDecodeError):
    print("LINE public resolved edge Compose configuration is invalid", file=sys.stderr)
    raise SystemExit(1)
'; then
    return 1
  fi
}

running_service_setting() {
  local service="$1"
  local key="$2"
  local container_id
  container_id="$(candidate_compose ps -q "${service}")"
  if [[ -z "${container_id}" ]]; then
    return 1
  fi
  docker exec "${container_id}" printenv "${key}" 2>/dev/null
}

require_running_line_public_base_configuration() {
  local key expected actual
  while IFS='|' read -r key expected; do
    actual="$(running_service_setting aibox-api "${key}" || true)"
    if [[ "${actual}" != "${expected}" ]]; then
      echo "LINE public running API configuration ${key} is stale" >&2
      return 1
    fi
  done <<'EOF'
AI_BOX_PUBLIC_ORIGIN|https://aibox.example.com
AI_BOX_KEYCLOAK_PUBLIC_ORIGIN|https://aibox.example.com
KEYCLOAK_ISSUER|https://aibox.example.com/realms/aibox
EOF

  for key in \
    AI_BOX_SOURCE_COMMIT_SHA \
    AI_BOX_LINE_HANDOFF_ENABLED \
    AI_BOX_LINE_HANDOFF_KEY_POLICY_JSON \
    AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE \
    AI_BOX_LINE_HANDOFF_CONFIG_GENERATION; do
    expected="$(read_env_value "${key}")"
    actual="$(running_service_setting aibox-api "${key}" || true)"
    if [[ "${actual}" != "${expected}" ]]; then
      echo "LINE public running API configuration ${key} is stale" >&2
      return 1
    fi
  done

  actual="$(running_service_setting keycloak KC_HOSTNAME || true)"
  if [[ "${actual}" != "https://aibox.example.com" ]]; then
    echo "LINE public running Identity configuration KC_HOSTNAME is stale" >&2
    return 1
  fi
}

require_service_running_without_restart() {
  local compose_kind="$1"
  local service="$2"
  local container_id state
  if [[ "${compose_kind}" == "candidate" ]]; then
    container_id="$(candidate_compose ps -q "${service}")"
  else
    container_id="$(line_public_compose ps -q "${service}")"
  fi
  if [[ -z "${container_id}" ]]; then
    echo "LINE live activation is missing ${service}" >&2
    return 1
  fi
  state="$(docker inspect -f '{{.State.Status}} {{.RestartCount}}' "${container_id}")"
  if [[ "${state}" != "running 0" ]]; then
    echo "LINE live activation ${service} liveness failed: ${state}" >&2
    return 1
  fi
}

require_line_binding_metadata_ready() {
  local state
  state="$(candidate_compose exec -T aibox-api python -c '
from sqlalchemy import and_, func, select

from app.db import get_session_factory
from app.models import LineChannelBinding, secret_records

channel_secret = secret_records.alias("channel_secret")
access_token = secret_records.alias("access_token")
statement = (
    select(func.count())
    .select_from(LineChannelBinding)
    .join(
        channel_secret,
        and_(
            channel_secret.c.tenant_id == LineChannelBinding.tenant_id,
            channel_secret.c.secret_id == LineChannelBinding.channel_secret_ref,
        ),
    )
    .join(
        access_token,
        and_(
            access_token.c.tenant_id == LineChannelBinding.tenant_id,
            access_token.c.secret_id == LineChannelBinding.channel_access_token_ref,
        ),
    )
    .where(
        LineChannelBinding.status == "ACTIVE",
        LineChannelBinding.channel_secret_ref
        != LineChannelBinding.channel_access_token_ref,
        channel_secret.c.status == "ACTIVE",
        channel_secret.c.secret_type == "LINE_CHANNEL_SECRET",
        access_token.c.status == "ACTIVE",
        access_token.c.secret_type == "LINE_CHANNEL_ACCESS_TOKEN",
    )
)
with get_session_factory()() as db:
    print("READY" if db.scalar(statement) == 1 else "NOT_READY")
' 2>/dev/null || true)"
  if [[ "${state}" != "READY" ]]; then
    echo "LINE live activation requires exactly one complete ACTIVE binding" >&2
    return 1
  fi
}

require_line_handoff_capability_ready() {
  local port capability_file capability_code
  port="$(read_env_value CADDY_HTTP_PORT)"
  if [[ ! "${port}" =~ ^[0-9]+$ ]] || (( port < 1 || port > 65535 )); then
    echo "LINE live activation CADDY_HTTP_PORT is invalid" >&2
    return 1
  fi
  capability_file="$(mktemp)"
  capability_code="$(curl --silent --show-error --connect-timeout 5 --max-time 15 \
    --request GET --output "${capability_file}" --write-out '%{http_code}' \
    "http://127.0.0.1:${port}/api/v1/capabilities/line-account-link" || true)"
  if [[ "${capability_code}" != "200" ]] || ! python3 - "${capability_file}" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    value = json.load(handle)
if value != {"status": "HANDOFF_PRIMITIVE_READY"}:
    raise SystemExit(1)
PY
  then
    rm -f "${capability_file}"
    echo "LINE live activation capability is not HANDOFF_PRIMITIVE_READY" >&2
    return 1
  fi
  rm -f "${capability_file}"
}

line_live_activation_preflight() {
  require_env
  require_line_public_origin_configuration
  require_line_handoff_activation_configuration
  require_line_public_resolved_configuration
  require_line_public_dependencies
  require_running_line_public_base_configuration
  require_service_running_without_restart candidate aibox-api
  require_line_binding_metadata_ready
  require_line_handoff_capability_ready
  echo "LINE live activation preflight: PASS"
}

reconcile_base_keycloak_browser_client() {
  local public_origin
  public_origin="$(read_env_value AI_BOX_PUBLIC_ORIGIN)"
  reconcile_line_public_keycloak_browser_client --public-origin "${public_origin}" --browser-only
}

reconcile_line_public_keycloak_browser_client() {
  local key count keycloak_admin_username keycloak_admin_password keycloak_port
  for key in KC_BOOTSTRAP_ADMIN_USERNAME KC_BOOTSTRAP_ADMIN_PASSWORD KEYCLOAK_HTTP_PORT; do
    count="$(grep -c "^${key}=" "${ENV_FILE}" || true)"
    if [[ "${count}" -ne 1 ]]; then
      echo "LINE public Keycloak reconciliation configuration ${key} is ambiguous" >&2
      return 1
    fi
  done
  keycloak_admin_username="$(read_env_value KC_BOOTSTRAP_ADMIN_USERNAME)"
  keycloak_admin_password="$(read_env_value KC_BOOTSTRAP_ADMIN_PASSWORD)"
  keycloak_port="$(read_env_value KEYCLOAK_HTTP_PORT)"
  if [[ -z "${keycloak_admin_username}" || -z "${keycloak_admin_password}" \
    || ! "${keycloak_port}" =~ ^[0-9]+$ || "${keycloak_port}" -lt 1 \
    || "${keycloak_port}" -gt 65535 ]]; then
    echo "LINE public Keycloak reconciliation configuration is invalid" >&2
    return 1
  fi
  {
    printf '%s\n' "http://127.0.0.1:${keycloak_port}"
    printf '%s\n' aibox
    printf '%s\n' "${keycloak_admin_username}"
    printf '%s\n' "${keycloak_admin_password}"
  } | env -i PATH="${PATH}" python3 \
    "${ROOT_DIR}/scripts/reconcile-keycloak-browser-client.py" "$@"
}

line_public_probe() {
  local capability_code discovery_code login_code asset_code root_code userinfo_preflight_code
  local internal_login_code loopback_login_code
  local probe_root capability_file discovery_file login_file internal_login_file loopback_login_file app_root_file
  local asset_path asset_file userinfo_preflight_headers userinfo_disallowed_preflight_headers
  local login_path internal_login_path loopback_login_path
  local development_login_path
  probe_root="$(mktemp -d)"
  capability_file="${probe_root}/capability.json"
  discovery_file="${probe_root}/discovery.json"
  login_file="${probe_root}/login.html"
  internal_login_file="${probe_root}/login-localhost-8080.html"
  loopback_login_file="${probe_root}/login-loopback-8080.html"
  app_root_file="${probe_root}/app-root.html"
  asset_file="${probe_root}/asset"
  userinfo_preflight_headers="${probe_root}/userinfo-preflight.headers"
  userinfo_disallowed_preflight_headers="${probe_root}/userinfo-preflight-disallowed.headers"
  capability_code="$(line_public_fetch_code \
    "GET" "/api/v1/capabilities/line-account-link" "${capability_file}")"
  if [[ "${capability_code}" != "200" ]] || ! python3 - "${capability_file}" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    value = json.load(handle)
if value != {"status": "HANDOFF_PRIMITIVE_READY"}:
    raise SystemExit(1)
PY
  then
    echo "LINE public capability probe is not HANDOFF_PRIMITIVE_READY" >&2
    rm -rf "${probe_root}"
    return 1
  fi
  root_code="$(line_public_fetch_code "GET" "/" "${app_root_file}")"
  if [[ "${root_code}" != "200" ]] || ! python3 - "${app_root_file}" <<'PY'
from html.parser import HTMLParser
import sys
from urllib.parse import urlsplit


class AppRootParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.assets = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "script" and values.get("src"):
            self.assets.append(values["src"])
        if tag == "link" and values.get("href"):
            self.assets.append(values["href"])


parser = AppRootParser()
with open(sys.argv[1], encoding="utf-8") as handle:
    parser.feed(handle.read())
if not parser.assets:
    raise SystemExit("public app root has no static assets")
for candidate in parser.assets:
    asset = urlsplit(candidate)
    if asset.netloc and (asset.scheme, asset.netloc) != (
        "https",
        "aibox.example.com",
    ):
        raise SystemExit("public app root references a foreign origin")
    if not asset.path.startswith("/assets/"):
        raise SystemExit("public app root references a non-allowlisted asset")
PY
  then
    echo "LINE public AI Box Web root probe failed" >&2
    rm -rf "${probe_root}"
    return 1
  fi
  discovery_code="$(line_public_fetch_code \
    "GET" "/realms/aibox/.well-known/openid-configuration" "${discovery_file}")"
  if [[ "${discovery_code}" != "200" ]] || ! python3 - "${discovery_file}" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    metadata = json.load(handle)

expected = {
    "issuer": "https://aibox.example.com/realms/aibox",
    "authorization_endpoint": "https://aibox.example.com/realms/aibox/protocol/openid-connect/auth",
    "token_endpoint": "https://aibox.example.com/realms/aibox/protocol/openid-connect/token",
    "userinfo_endpoint": "https://aibox.example.com/realms/aibox/protocol/openid-connect/userinfo",
    "jwks_uri": "https://aibox.example.com/realms/aibox/protocol/openid-connect/certs",
}
if any(metadata.get(key) != value for key, value in expected.items()):
    raise SystemExit("OIDC discovery contains a noncanonical public endpoint")
if "S256" not in metadata.get("code_challenge_methods_supported", []):
    raise SystemExit("OIDC discovery does not advertise PKCE S256")
PY
  then
    echo "LINE public OIDC discovery probe failed" >&2
    rm -rf "${probe_root}"
    return 1
  fi
  userinfo_preflight_code="$(curl --silent --show-error --connect-timeout 5 --max-time 15 \
    --request OPTIONS --output /dev/null --dump-header "${userinfo_preflight_headers}" \
    --header 'Origin: http://localhost:8080' \
    --header 'Access-Control-Request-Method: GET' \
    --header 'Access-Control-Request-Headers: authorization' \
    'https://aibox.example.com/realms/aibox/protocol/openid-connect/userinfo' \
    --write-out '%{http_code}')"
  curl --silent --show-error --connect-timeout 5 --max-time 15 \
    --request OPTIONS --output /dev/null --dump-header "${userinfo_disallowed_preflight_headers}" \
    --header 'Origin: https://evil.invalid' \
    --header 'Access-Control-Request-Method: GET' \
    --header 'Access-Control-Request-Headers: authorization' \
    'https://aibox.example.com/realms/aibox/protocol/openid-connect/userinfo'
  if [[ "${userinfo_preflight_code}" != "200" && "${userinfo_preflight_code}" != "204" ]] \
    || ! python3 - "${userinfo_preflight_headers}" "${userinfo_disallowed_preflight_headers}" <<'PY'
from pathlib import Path
import sys


def response_headers(path: str) -> dict[str, list[str]]:
    blocks: list[dict[str, list[str]]] = []
    current: dict[str, list[str]] | None = None
    for raw_line in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw_line.rstrip("\r")
        if line.startswith("HTTP/"):
            current = {}
            blocks.append(current)
        elif current is not None and ":" in line:
            name, value = line.split(":", 1)
            current.setdefault(name.strip().lower(), []).append(value.strip())
    if not blocks:
        raise SystemExit("userinfo preflight response headers are missing")
    return blocks[-1]


def header_tokens(headers: dict[str, list[str]], name: str) -> set[str]:
    return {
        token.strip().lower()
        for value in headers.get(name, [])
        for token in value.split(",")
        if token.strip()
    }


positive = response_headers(sys.argv[1])
disallowed = response_headers(sys.argv[2])
if positive.get("access-control-allow-origin") != ["http://localhost:8080"]:
    raise SystemExit("userinfo preflight did not allow the exact internal Web origin")
if "get" not in header_tokens(positive, "access-control-allow-methods"):
    raise SystemExit("userinfo preflight did not allow GET")
if "authorization" not in header_tokens(positive, "access-control-allow-headers"):
    raise SystemExit("userinfo preflight did not allow the Authorization header")
if any(
    value.strip().lower() in {"*", "https://evil.invalid"}
    for value in disallowed.get("access-control-allow-origin", [])
):
    raise SystemExit("userinfo preflight allowed a disallowed origin")
PY
  then
    echo "LINE public internal Web userinfo CORS preflight failed" >&2
    rm -rf "${probe_root}"
    return 1
  fi
  login_path='/realms/aibox/protocol/openid-connect/auth?client_id=ai-box-web&redirect_uri=https%3A%2F%2Faibox.example.com%2Fauth%2Fcallback&response_type=code&scope=openid&state=line-public-probe&nonce=line-public-probe&code_challenge=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA&code_challenge_method=S256'
  login_code="$(line_public_fetch_code "GET" "${login_path}" "${login_file}")"
  if [[ "${login_code}" != "200" ]]; then
    echo "LINE public PKCE login probe returned unexpected HTTP ${login_code}" >&2
    rm -rf "${probe_root}"
    return 1
  fi
  if ! asset_path="$(python3 - "${login_file}" <<'PY'
from html import unescape
from html.parser import HTMLParser
import sys
from urllib.parse import urlsplit


class LoginParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.form_actions = []
        self.assets = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "form" and values.get("action"):
            self.form_actions.append(unescape(values["action"]))
        for name in ("src", "href"):
            if values.get(name):
                self.assets.append(unescape(values[name]))


parser = LoginParser()
with open(sys.argv[1], encoding="utf-8") as handle:
    parser.feed(handle.read())
if not parser.form_actions:
    raise SystemExit("PKCE login page has no form action")
form = urlsplit(parser.form_actions[0])
if form.netloc and (form.scheme, form.netloc) != ("https", "aibox.example.com"):
    raise SystemExit("PKCE form action has a noncanonical origin")
if not form.path.startswith("/realms/aibox/login-actions/"):
    raise SystemExit("PKCE form action escaped the reviewed route")
for candidate in parser.assets:
    asset = urlsplit(candidate)
    if asset.netloc and (asset.scheme, asset.netloc) != ("https", "aibox.example.com"):
        continue
    if asset.path.startswith("/resources/"):
        print(asset.path)
        break
else:
    raise SystemExit("PKCE login page has no reviewed static asset")
PY
)"; then
    echo "LINE public PKCE login form probe failed" >&2
    rm -rf "${probe_root}"
    return 1
  fi
  asset_code="$(line_public_fetch_code "GET" "${asset_path}" "${asset_file}")"
  if [[ "${asset_code}" != "200" ]]; then
    echo "LINE public OIDC asset probe returned unexpected HTTP ${asset_code}" >&2
    rm -rf "${probe_root}"
    return 1
  fi
  internal_login_path='/realms/aibox/protocol/openid-connect/auth?client_id=ai-box-web&redirect_uri=http%3A%2F%2Flocalhost%3A8080%2Fauth%2Fcallback&response_type=code&scope=openid&state=line-public-probe&nonce=line-public-probe&code_challenge=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA&code_challenge_method=S256'
  loopback_login_path='/realms/aibox/protocol/openid-connect/auth?client_id=ai-box-web&redirect_uri=http%3A%2F%2F127.0.0.1%3A8080%2Fauth%2Fcallback&response_type=code&scope=openid&state=line-public-probe&nonce=line-public-probe&code_challenge=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA&code_challenge_method=S256'
  internal_login_code="$(line_public_fetch_code "GET" "${internal_login_path}" "${internal_login_file}")"
  loopback_login_code="$(line_public_fetch_code "GET" "${loopback_login_path}" "${loopback_login_file}")"
  if [[ "${internal_login_code}" != "200" || "${loopback_login_code}" != "200" ]] \
    || ! python3 - "${internal_login_file}" "${loopback_login_file}" <<'PY'
from html import unescape
from html.parser import HTMLParser
import sys
from urllib.parse import urlsplit


class LoginFormParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.form_actions = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "form" and values.get("action"):
            self.form_actions.append(unescape(values["action"]))


for login_file in sys.argv[1:]:
    parser = LoginFormParser()
    with open(login_file, encoding="utf-8") as handle:
        parser.feed(handle.read())
    if not parser.form_actions:
        raise SystemExit("internal callback PKCE login page has no form action")
    form = urlsplit(parser.form_actions[0])
    if form.netloc and (form.scheme, form.netloc) != (
        "https",
        "aibox.example.com",
    ):
        raise SystemExit("internal callback PKCE form has a noncanonical origin")
    if not form.path.startswith("/realms/aibox/login-actions/"):
        raise SystemExit("internal callback PKCE form escaped the reviewed route")
PY
  then
    echo "LINE public internal callback PKCE login probe failed" >&2
    rm -rf "${probe_root}"
    return 1
  fi
  development_login_path='/realms/aibox/protocol/openid-connect/auth?client_id=ai-box-web&redirect_uri=http%3A%2F%2Flocalhost%3A5173%2Fauth%2Fcallback&response_type=code&scope=openid&state=line-public-probe&nonce=line-public-probe&code_challenge=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA&code_challenge_method=S256'
  line_public_expect_404 "GET" "${development_login_path}"
  line_public_expect_html_root
  line_public_expect_auth_rejected "GET" "/api/v1/me"
  line_public_expect_auth_rejected "GET" "/api/v1/identity/line-link"
  line_public_expect_auth_rejected "DELETE" "/api/v1/identity/line-link"
  line_public_expect_404 "POST" "/api/v1/identity/line-link"
  line_public_expect_auth_rejected "GET" "/api/v1/tenant"
  line_public_expect_auth_rejected "GET" "/api/v1/knowledge-bases/current"
  line_public_expect_auth_rejected "POST" "/api/v1/chat/query"
  line_public_expect_404 "GET" "/api/v1/health"
  line_public_expect_404 "GET" "/api/v1/anything"
  line_public_expect_404 "GET" "/api/v1/admin/line-channel"
  line_public_expect_404 "GET" "/api/v1/admin/model-provider"
  line_public_expect_404 "POST" "/api/v1/admin/model-provider/validate"
  line_public_expect_404 "GET" "/api/v1/runtime/health"
  line_public_expect_404 "POST" "/api/v1/bootstrap/tenant"
  line_public_expect_404 "POST" "/api/v1/identity/tenant-admin-enrollment/claim"
  line_public_expect_404 "GET" "/dify"
  line_public_expect_404 "GET" "/fleet"
  line_public_expect_404 "GET" "/operations"
  line_public_expect_404 "GET" "/api/v1/integrations/line/00000000-0000-0000-0000-000000000000/webhook"
  line_public_expect_404 "POST" "/api/v1/capabilities/line-account-link"
  line_public_expect_404 "PUT" "/api/v1/integrations/line/account-links/handoff"
  line_public_expect_404 "GET" "/api/v1/integrations/line/account-links/confirm"
  line_public_expect_404 "GET" "/api/v1/integrations/line/account-links/redirect"
  line_public_expect_404 "POST" "/line/account-link"
  line_public_expect_404 "POST" "/line/account-link/result"
  line_public_expect_404 "POST" "/auth/callback"
  line_public_expect_404 "POST" "/assets/probe.js"
  line_public_expect_404 "GET" "/realms/aibox"
  line_public_expect_404 "GET" "/realms/master/.well-known/openid-configuration"
  line_public_expect_404 "GET" "/admin/"
  line_public_expect_404 "GET" "/realms/aibox/account"
  line_public_expect_404 "POST" "/realms/aibox/.well-known/openid-configuration"
  line_public_expect_404 "GET" "/realms/aibox/protocol/openid-connect/token"
  rm -rf "${probe_root}"
  echo "LINE public HTTPS allowlist and deny probe: PASS"
}

line_public_fetch_code() {
  local method="$1"
  local path="$2"
  local output_file="$3"
  curl --silent --show-error --connect-timeout 5 --max-time 15 \
    --request "${method}" --output "${output_file}" --write-out '%{http_code}' \
    "https://aibox.example.com${path}"
}

line_public_request_code() {
  local method="$1"
  local path="$2"
  curl --silent --show-error --connect-timeout 5 --max-time 15 \
    --request "${method}" --output /dev/null --write-out '%{http_code}' \
    "https://aibox.example.com${path}"
}

line_public_expect_404() {
  local method="$1"
  local path="$2"
  local denied_code
  denied_code="$(line_public_request_code "${method}" "${path}")"
  if [[ "${denied_code}" != "404" ]]; then
    echo "LINE public deny probe ${method} ${path} returned unexpected HTTP ${denied_code}" >&2
    return 1
  fi
}

line_public_expect_html_root() {
  local root_code
  root_code="$(line_public_request_code "GET" "/")"
  if [[ "${root_code}" != "200" ]]; then
    echo "LINE public Web root returned unexpected HTTP ${root_code}" >&2
    return 1
  fi
}

line_public_expect_auth_rejected() {
  local method="$1"
  local path="$2"
  local rejected_code
  rejected_code="$(line_public_request_code "${method}" "${path}")"
  case "${rejected_code}" in
    401|403) ;;
    *)
      echo "LINE public unauthenticated probe ${method} ${path} returned unexpected HTTP ${rejected_code}" >&2
      return 1
      ;;
  esac
}

dify() {
  local local_embedding_enabled
  local_embedding_enabled="$(read_env_value AI_BOX_LOCAL_EMBEDDING_ENABLED)"
  case "${local_embedding_enabled:-false}" in
    true|false) ;;
    *) echo "AI_BOX_LOCAL_EMBEDDING_ENABLED must be true or false" >&2; return 2 ;;
  esac
  DIFY_HTTP_PORT="$(read_env_value DIFY_HTTP_PORT)" \
  DIFY_HTTPS_PORT="$(read_env_value DIFY_HTTPS_PORT)" \
  DIFY_PLUGIN_DEBUGGING_PORT="$(read_env_value DIFY_PLUGIN_DEBUGGING_PORT)" \
  AI_BOX_DIFY_RUNTIME_ROOT="${STATE_ROOT}/dify" \
  AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${AI_BOX_DIFY_COMPOSE_PROJECT_NAME}" \
  AI_BOX_LOCAL_EMBEDDING_ENABLED="${local_embedding_enabled:-false}" \
    bash "${ROOT_DIR}/scripts/dify-dev.sh" "$@"
}

wait_for_candidate_api() {
  local container_id health
  for _attempt in $(seq 1 60); do
    container_id="$(candidate_compose ps -q aibox-api)"
    if [[ -n "${container_id}" ]]; then
      health="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "${container_id}")"
      if [[ "${health}" == "healthy" ]]; then
        return 0
      fi
      if [[ "${health}" == "unhealthy" || "$(docker inspect -f '{{.State.Status}}' "${container_id}")" == "exited" ]]; then
        echo "Candidate API failed before initial admin provisioning" >&2
        return 1
      fi
    fi
    sleep 2
  done
  echo "Candidate API did not become healthy before initial admin provisioning" >&2
  return 1
}

provision_initial_admin() {
  local tenant_name username display_name email password target_tenant_id target_deployment_id
  local keycloak_admin_username keycloak_admin_password keycloak_port subject
  local provisioning_result result_tenant_id result_deployment_id
  tenant_name="$(read_env_value AI_BOX_INITIAL_ADMIN_TENANT_NAME)"
  username="$(read_env_value AI_BOX_INITIAL_ADMIN_USERNAME)"
  display_name="$(read_env_value AI_BOX_INITIAL_ADMIN_DISPLAY_NAME)"
  email="$(read_env_value AI_BOX_INITIAL_ADMIN_EMAIL)"
  password="$(read_env_value AI_BOX_INITIAL_ADMIN_PASSWORD)"
  target_tenant_id="$(read_env_value AI_BOX_INITIAL_ADMIN_TENANT_ID)"
  target_deployment_id="$(read_env_value AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID)"
  keycloak_admin_username="$(read_env_value KC_BOOTSTRAP_ADMIN_USERNAME)"
  keycloak_admin_password="$(read_env_value KC_BOOTSTRAP_ADMIN_PASSWORD)"
  keycloak_port="$(read_env_value KEYCLOAK_HTTP_PORT)"
  if [[ -z "${tenant_name}" || -z "${username}" || -z "${display_name}" \
    || -z "${password}" || -z "${keycloak_admin_username}" \
    || -z "${keycloak_admin_password}" || ! "${keycloak_port}" =~ ^[0-9]+$ ]]; then
    echo "Initial admin configuration is incomplete in ${ENV_FILE}" >&2
    return 2
  fi

  subject="$(
    AI_BOX_KEYCLOAK_ADMIN_BASE_URL="http://127.0.0.1:${keycloak_port}" \
    AI_BOX_KEYCLOAK_REALM=aibox \
    AI_BOX_KEYCLOAK_ADMIN_USERNAME="${keycloak_admin_username}" \
    AI_BOX_KEYCLOAK_ADMIN_PASSWORD="${keycloak_admin_password}" \
    AI_BOX_INITIAL_ADMIN_USERNAME="${username}" \
    AI_BOX_INITIAL_ADMIN_PASSWORD="${password}" \
    AI_BOX_INITIAL_ADMIN_DISPLAY_NAME="${display_name}" \
    AI_BOX_INITIAL_ADMIN_EMAIL="${email}" \
      python3 "${ROOT_DIR}/scripts/resolve-or-create-keycloak-user.py"
  )"
  if [[ -z "${subject}" || "${subject}" == *$'\n'* ]]; then
    echo "Initial admin Keycloak subject is invalid" >&2
    return 1
  fi

  provisioning_result="$(candidate_compose exec -T \
    -e AI_BOX_INITIAL_ADMIN_TENANT_NAME="${tenant_name}" \
    -e AI_BOX_INITIAL_ADMIN_USERNAME="${username}" \
    -e AI_BOX_INITIAL_ADMIN_DISPLAY_NAME="${display_name}" \
    -e AI_BOX_INITIAL_ADMIN_EMAIL="${email}" \
    -e AI_BOX_INITIAL_ADMIN_PROVIDER_SUBJECT="${subject}" \
    -e AI_BOX_INITIAL_ADMIN_TENANT_ID="${target_tenant_id}" \
    -e AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID="${target_deployment_id}" \
    aibox-api python - < "${ROOT_DIR}/scripts/bootstrap-initial-tenant-admin.py")"
  result_tenant_id="$(printf '%s' "${provisioning_result}" | python3 -c 'import json,sys; print(json.load(sys.stdin)["tenant_id"])')"
  result_deployment_id="$(printf '%s' "${provisioning_result}" | python3 -c 'import json,sys; print(json.load(sys.stdin)["deployment_id"])')"
  persist_initial_admin_target_pair "${result_tenant_id}" "${result_deployment_id}"
  printf '%s\n' "${provisioning_result}"
}

provision_initial_knowledge_base() {
  local key count tenant_id deployment_id
  for key in AI_BOX_INITIAL_ADMIN_TENANT_ID AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID; do
    count="$(grep -c "^${key}=" "${ENV_FILE}" || true)"
    if [[ "${count}" -gt 1 ]]; then
      echo "Duplicate ${key} in ${ENV_FILE}" >&2
      return 2
    fi
    if [[ "${count}" -ne 1 ]]; then
      echo "Missing ${key} in ${ENV_FILE}" >&2
      return 2
    fi
  done
  tenant_id="$(read_env_value AI_BOX_INITIAL_ADMIN_TENANT_ID)"
  deployment_id="$(read_env_value AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID)"
  require_canonical_uuid "${tenant_id}" "AI_BOX_INITIAL_ADMIN_TENANT_ID" || return 2
  require_canonical_uuid "${deployment_id}" "AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID" || return 2
  candidate_compose exec -T \
    -e AI_BOX_INITIAL_ADMIN_TENANT_ID="${tenant_id}" \
    -e AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID="${deployment_id}" \
    aibox-api python - < "${ROOT_DIR}/scripts/provision-initial-knowledge-base.py"
}

ensure_pinned_dify_plugin() {
  local password
  password="$(read_env_value DIFY_SMOKE_ADMIN_PASSWORD)"
  if [[ ${#password} -lt 32 || ${#password} -gt 1024 ]]; then
    echo "DIFY_SMOKE_ADMIN_PASSWORD is unavailable" >&2
    return 2
  fi
  DIFY_SMOKE_ADMIN_PASSWORD="${password}" candidate_compose exec -T \
    -e DIFY_SMOKE_ADMIN_PASSWORD \
    aibox-api python - < "${ROOT_DIR}/scripts/ensure-pinned-dify-plugin.py"
}

ensure_pinned_dify_embedding() {
  local password base_url local_embedding_enabled
  password="$(read_env_value DIFY_SMOKE_ADMIN_PASSWORD)"
  base_url="$(read_env_value AI_BOX_DIFY_EMBEDDING_BASE_URL)"
  local_embedding_enabled="$(read_env_value AI_BOX_LOCAL_EMBEDDING_ENABLED)"
  if [[ "${local_embedding_enabled:-false}" == "true" ]]; then
    if [[ -n "${base_url}" && "${base_url}" != "http://embedding:11434" ]]; then
      echo "Local embedding conflicts with AI_BOX_DIFY_EMBEDDING_BASE_URL" >&2
      return 2
    fi
    base_url="http://embedding:11434"
  fi
  if [[ ${#password} -lt 32 || ${#password} -gt 1024 ]]; then
    echo "DIFY_SMOKE_ADMIN_PASSWORD is unavailable" >&2
    return 2
  fi
  DIFY_SMOKE_ADMIN_PASSWORD="${password}" AI_BOX_DIFY_EMBEDDING_BASE_URL="${base_url}" \
    candidate_compose exec -T \
      -e DIFY_SMOKE_ADMIN_PASSWORD \
      -e AI_BOX_DIFY_EMBEDDING_BASE_URL \
      aibox-api python - < "${ROOT_DIR}/scripts/ensure-pinned-dify-embedding.py"
}

reconcile_dify_integrated_bootstrap() {
  local tenant_id deployment_id password
  tenant_id="$(read_env_value AI_BOX_INITIAL_ADMIN_TENANT_ID)"
  deployment_id="$(read_env_value AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID)"
  require_canonical_uuid "${tenant_id}" "AI_BOX_INITIAL_ADMIN_TENANT_ID" || return 2
  require_canonical_uuid "${deployment_id}" "AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID" || return 2
  password="$(read_env_value DIFY_SMOKE_ADMIN_PASSWORD)"
  if [[ ${#password} -lt 32 || ${#password} -gt 1024 ]]; then
    echo "DIFY_SMOKE_ADMIN_PASSWORD is unavailable" >&2
    return 2
  fi

  DIFY_SMOKE_ADMIN_PASSWORD="${password}" candidate_compose exec -T \
    -e DIFY_SMOKE_ADMIN_PASSWORD \
    aibox-api python - \
      --tenant-id "${tenant_id}" \
      --deployment-id "${deployment_id}" \
      --deployment-mode CUSTOMER_OWNED_CLOUD_PRIVATE \
      --environment DEVELOPMENT \
      --runtime DIFY \
      --runtime-version 1.17.0 \
      --runtime-base-url http://api:5001 \
      < "${ROOT_DIR}/scripts/reconcile-dify-integrated-bootstrap.py"
}

reconcile_dify_knowledge_runtime() {
  local tenant_id="${1:-${AI_BOX_DEMO_TENANT_ID:-}}"
  local deployment_id="${2:-${AI_BOX_DEMO_DEPLOYMENT_ID:-}}"
  local knowledge_base_id="${3:-${AI_BOX_DEMO_KNOWLEDGE_BASE_ID:-}}"

  require_canonical_uuid "${tenant_id}" "AI_BOX_DEMO_TENANT_ID" || return 2
  require_canonical_uuid "${deployment_id}" "AI_BOX_DEMO_DEPLOYMENT_ID" || return 2
  require_canonical_uuid "${knowledge_base_id}" "AI_BOX_DEMO_KNOWLEDGE_BASE_ID" || return 2

  candidate_compose exec -T aibox-api python - \
    --tenant-id "${tenant_id}" \
    --deployment-id "${deployment_id}" \
    --knowledge-base-id "${knowledge_base_id}" \
    --deployment-mode CUSTOMER_OWNED_CLOUD_PRIVATE \
    --environment DEVELOPMENT \
    --runtime DIFY \
    --runtime-version 1.17.0 \
    --runtime-base-url http://api:5001 \
      < "${ROOT_DIR}/scripts/reconcile-dify-knowledge-runtime.py"
}

reconcile_dify_answer_runtime() {
  local tenant_id="${1:-${AI_BOX_DEMO_TENANT_ID:-}}"
  local deployment_id="${2:-${AI_BOX_DEMO_DEPLOYMENT_ID:-}}"
  local password remote_dsl_path command_status cleanup_status
  local -a replacement_args=()

  require_canonical_uuid "${tenant_id}" "AI_BOX_DEMO_TENANT_ID" || return 2
  require_canonical_uuid "${deployment_id}" "AI_BOX_DEMO_DEPLOYMENT_ID" || return 2
  case "${AI_BOX_ANSWER_RUNTIME_REPLACE_ACTIVE_IF_DSL_CHANGED:-0}" in
    0) ;;
    1) replacement_args=(--replace-active-if-dsl-changed) ;;
    *) echo "Invalid Answer Runtime replacement option" >&2; return 2 ;;
  esac
  password="$(read_env_value DIFY_SMOKE_ADMIN_PASSWORD)"
  if [[ ${#password} -lt 32 || ${#password} -gt 1024 ]]; then
    echo "DIFY_SMOKE_ADMIN_PASSWORD is unavailable" >&2
    return 2
  fi
  remote_dsl_path="/tmp/aibox-answer-runtime-${RANDOM}-$$.yml"
  # shellcheck disable=SC2016 # $1 is intentionally expanded by the nested sh.
  if ! candidate_compose exec -T aibox-api sh -c \
    'umask 077; cat > "$1"; chmod 600 "$1"' sh "${remote_dsl_path}" \
      < "${ROOT_DIR}/deploy/dify/enterprise-knowledge-answer-v1.yml"; then
    cleanup_status=0
    candidate_compose exec -T aibox-api rm -f -- "${remote_dsl_path}" || cleanup_status=$?
    if [[ "${cleanup_status}" -ne 0 ]]; then
      echo "Answer Runtime temporary DSL cleanup failed after copy failure" >&2
    fi
    return 1
  fi

  command_status=0
  DIFY_SMOKE_ADMIN_PASSWORD="${password}" candidate_compose exec -T \
    -e DIFY_SMOKE_ADMIN_PASSWORD \
    aibox-api python - \
      --tenant-id "${tenant_id}" \
      --deployment-id "${deployment_id}" \
      --deployment-mode CUSTOMER_OWNED_CLOUD_PRIVATE \
      --environment DEVELOPMENT \
      --runtime DIFY \
      --runtime-version 1.17.0 \
      --runtime-base-url http://api:5001 \
      --dsl-path "${remote_dsl_path}" \
      "${replacement_args[@]}" \
      < "${ROOT_DIR}/scripts/provision-dify-answer-runtime.py" || command_status=$?
  cleanup_status=0
  candidate_compose exec -T aibox-api rm -f -- "${remote_dsl_path}" || cleanup_status=$?
  if [[ "${cleanup_status}" -ne 0 ]]; then
    echo "Answer Runtime temporary DSL cleanup failed" >&2
    return 1
  fi
  return "${command_status}"
}

provision_initial_knowledge_runtime() {
  local tenant_id deployment_id provisioning_result knowledge_base_id
  tenant_id="$(read_env_value AI_BOX_INITIAL_ADMIN_TENANT_ID)"
  deployment_id="$(read_env_value AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID)"
  require_canonical_uuid "${tenant_id}" "AI_BOX_INITIAL_ADMIN_TENANT_ID" || return 2
  require_canonical_uuid "${deployment_id}" "AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID" || return 2
  ensure_pinned_dify_plugin
  ensure_pinned_dify_embedding
  provisioning_result="$(provision_initial_knowledge_base)"
  knowledge_base_id="$(printf '%s' "${provisioning_result}" | python3 -c '
import json
import sys
payload = json.load(sys.stdin)
if payload.get("status") != "PASS" or payload.get("tenant_id") != sys.argv[1] or payload.get("deployment_id") != sys.argv[2]:
    raise SystemExit("INITIAL_KNOWLEDGE_BASE_RECEIPT_INVALID")
print(payload["knowledge_base_id"])
' "${tenant_id}" "${deployment_id}")"
  require_canonical_uuid "${knowledge_base_id}" "knowledge_base_id" || return 2
  printf '%s\n' "${provisioning_result}"
  reconcile_dify_knowledge_runtime "${tenant_id}" "${deployment_id}" "${knowledge_base_id}"
  reconcile_dify_answer_runtime "${tenant_id}" "${deployment_id}"
}

run_api_probe() {
  local script_path="$1"
  local password
  password="$(read_env_value DIFY_SMOKE_ADMIN_PASSWORD)"
  candidate_compose exec -T \
    -e DIFY_COMPAT_BASE_URL=http://api:5001 \
    -e DIFY_SMOKE_ADMIN_PASSWORD="${password}" \
    aibox-api python - < "${script_path}"
}

run_demo_upload_probe() {
  local tenant_id="${AI_BOX_DEMO_TENANT_ID:-}"
  local deployment_id="${AI_BOX_DEMO_DEPLOYMENT_ID:-}"
  local source_commit_sha="${AI_BOX_DEMO_SOURCE_COMMIT_SHA:-}"
  local password
  if [[ -z "${tenant_id}" || -z "${deployment_id}" ]]; then
    echo "AI_BOX_DEMO_TENANT_ID and AI_BOX_DEMO_DEPLOYMENT_ID are required" >&2
    return 2
  fi
  if [[ -z "${source_commit_sha}" && -f "${ROOT_DIR}/candidate-manifest.txt" ]]; then
    source_commit_sha="$(awk -F= '$1 == "base_head" {print $2; exit}' "${ROOT_DIR}/candidate-manifest.txt")"
  fi
  if [[ ! "${source_commit_sha}" =~ ^[0-9a-f]{40}$ ]]; then
    echo "AI_BOX_DEMO_SOURCE_COMMIT_SHA or candidate base_head must be an exact lowercase SHA-1" >&2
    return 2
  fi
  password="$(read_env_value DIFY_SMOKE_ADMIN_PASSWORD)"
  candidate_compose exec -T \
    -e DIFY_COMPAT_BASE_URL=http://api:5001 \
    -e DIFY_SMOKE_ADMIN_PASSWORD="${password}" \
    -e AI_BOX_DEMO_TENANT_ID="${tenant_id}" \
    -e AI_BOX_DEMO_DEPLOYMENT_ID="${deployment_id}" \
    -e AI_BOX_SOURCE_COMMIT_SHA="${source_commit_sha}" \
    aibox-api python - < "${ROOT_DIR}/scripts/product-manual-upload-smoke.py"
}

run_demo_upload_fixture_maintenance() {
  local action="$1"
  local tenant_id="${AI_BOX_DEMO_TENANT_ID:-}"
  local deployment_id="${AI_BOX_DEMO_DEPLOYMENT_ID:-}"
  local recovery_point_receipt_sha256="${AI_BOX_DEMO_RECOVERY_POINT_RECEIPT_SHA256:-}"
  local expected_survivor_fingerprint_sha256="${AI_BOX_DEMO_EXPECTED_SURVIVOR_FINGERPRINT_SHA256:-}"
  if [[ -z "${tenant_id}" || -z "${deployment_id}" ]]; then
    echo "AI_BOX_DEMO_TENANT_ID and AI_BOX_DEMO_DEPLOYMENT_ID are required" >&2
    return 2
  fi
  if [[ "${action}" == "REMEDIATE" \
    && ! "${recovery_point_receipt_sha256}" =~ ^[0-9a-f]{64}$ ]]; then
    echo "AI_BOX_DEMO_RECOVERY_POINT_RECEIPT_SHA256 must be an exact lowercase SHA-256" >&2
    return 2
  fi
  if [[ "${action}" == "REMEDIATE" \
    && -n "${expected_survivor_fingerprint_sha256}" \
    && ! "${expected_survivor_fingerprint_sha256}" =~ ^[0-9a-f]{64}$ ]]; then
    echo "AI_BOX_DEMO_EXPECTED_SURVIVOR_FINGERPRINT_SHA256 must be an exact lowercase SHA-256" >&2
    return 2
  fi
  candidate_compose exec -T \
    -e AI_BOX_DEMO_TENANT_ID="${tenant_id}" \
    -e AI_BOX_DEMO_DEPLOYMENT_ID="${deployment_id}" \
    -e AI_BOX_DEMO_FIXTURE_ACTION="${action}" \
    -e AI_BOX_DEMO_RECOVERY_POINT_RECEIPT_SHA256="${recovery_point_receipt_sha256}" \
    -e AI_BOX_DEMO_EXPECTED_SURVIVOR_FINGERPRINT_SHA256="${expected_survivor_fingerprint_sha256}" \
    aibox-api python - < "${ROOT_DIR}/scripts/product-manual-upload-smoke.py"
}

run_dify_knowledge_runtime_rebuild() {
  local tenant_id="${AI_BOX_DEMO_TENANT_ID:-}"
  local deployment_id="${AI_BOX_DEMO_DEPLOYMENT_ID:-}"
  local knowledge_base_id="${AI_BOX_DEMO_KNOWLEDGE_BASE_ID:-}"
  local expected_binding_id="${AI_BOX_DEMO_EXPECTED_RUNTIME_BINDING_ID:-}"
  local expected_generation_id="${AI_BOX_DEMO_EXPECTED_RUNTIME_GENERATION_ID:-}"
  local expected_dataset_id="${AI_BOX_DEMO_EXPECTED_RUNTIME_DATASET_ID:-}"
  local expected_credential_ref="${AI_BOX_DEMO_EXPECTED_RUNTIME_CREDENTIAL_REF:-}"
  local password

  require_canonical_uuid "${tenant_id}" "AI_BOX_DEMO_TENANT_ID" || return 2
  require_canonical_uuid "${deployment_id}" "AI_BOX_DEMO_DEPLOYMENT_ID" || return 2
  require_canonical_uuid "${knowledge_base_id}" "AI_BOX_DEMO_KNOWLEDGE_BASE_ID" || return 2
  require_canonical_uuid "${expected_binding_id}" "AI_BOX_DEMO_EXPECTED_RUNTIME_BINDING_ID" || return 2
  require_canonical_uuid "${expected_credential_ref}" "AI_BOX_DEMO_EXPECTED_RUNTIME_CREDENTIAL_REF" || return 2
  if [[ -z "${expected_generation_id}" || -z "${expected_dataset_id}" \
    || "${expected_generation_id}" == *$'\n'* || "${expected_dataset_id}" == *$'\n'* ]]; then
    echo "Exact expected Runtime generation and dataset IDs are required" >&2
    return 2
  fi

  password="$(read_env_value DIFY_SMOKE_ADMIN_PASSWORD)"
  DIFY_SMOKE_ADMIN_PASSWORD="${password}" candidate_compose exec -T \
    -e DIFY_SMOKE_ADMIN_PASSWORD \
    aibox-api python - \
      --tenant-id "${tenant_id}" \
      --deployment-id "${deployment_id}" \
      --knowledge-base-id "${knowledge_base_id}" \
      --expected-active-binding-id "${expected_binding_id}" \
      --expected-active-generation-id "${expected_generation_id}" \
      --expected-active-dataset-id "${expected_dataset_id}" \
      --expected-active-credential-ref "${expected_credential_ref}" \
      --runtime DIFY \
      --runtime-version 1.17.0 \
      --runtime-base-url http://api:5001 \
      --deployment-mode CUSTOMER_OWNED_CLOUD_PRIVATE \
      --environment DEVELOPMENT \
      < "${ROOT_DIR}/scripts/rebuild-dify-knowledge-runtime-binding.py"
}

run_demo_google_drive_probe() {
  local tenant_id="${AI_BOX_DEMO_TENANT_ID:-}"
  local deployment_id="${AI_BOX_DEMO_DEPLOYMENT_ID:-}"
  local source_id="${AI_BOX_DEMO_GDRIVE_SOURCE_ID:-}"
  local folder_id="${AI_BOX_DEMO_GDRIVE_FOLDER_ID:-}"
  local owner_membership_id="${AI_BOX_DEMO_OWNER_MEMBERSHIP_ID:-}"
  local denied_membership_id="${AI_BOX_DEMO_DENIED_MEMBERSHIP_ID:-}"
  local phase="${AI_BOX_DEMO_GDRIVE_PHASE:-}"
  local changed_file_id="${AI_BOX_DEMO_GDRIVE_CHANGED_FILE_ID:-}"
  local source_commit_sha="${AI_BOX_DEMO_SOURCE_COMMIT_SHA:-}"
  if [[ -z "${tenant_id}" || -z "${deployment_id}" || -z "${source_id}" \
    || -z "${folder_id}" || -z "${owner_membership_id}" \
    || -z "${denied_membership_id}" ]]; then
    echo "Explicit DEMO-GDRIVE target, source, folder and membership IDs are required" >&2
    return 2
  fi
  if [[ "${phase}" != "initial" && "${phase}" != "incremental" \
    && "${phase}" != "auth-failure" && "${phase}" != "current" \
    && "${phase}" != "current-incremental" ]]; then
    echo "AI_BOX_DEMO_GDRIVE_PHASE must be initial, incremental, auth-failure, current or current-incremental" >&2
    return 2
  fi
  if [[ "${phase}" == "current-incremental" && ! "${changed_file_id}" =~ ^[A-Za-z0-9_-]{1,255}$ ]]; then
    echo "AI_BOX_DEMO_GDRIVE_CHANGED_FILE_ID must identify one existing Drive item" >&2
    return 2
  fi
  if [[ -z "${source_commit_sha}" && -f "${ROOT_DIR}/candidate-manifest.txt" ]]; then
    source_commit_sha="$(awk -F= '$1 == "base_head" {print $2; exit}' "${ROOT_DIR}/candidate-manifest.txt")"
  fi
  if [[ ! "${source_commit_sha}" =~ ^[0-9a-f]{40}$ ]]; then
    echo "AI_BOX_DEMO_SOURCE_COMMIT_SHA or candidate base_head must be an exact lowercase SHA-1" >&2
    return 2
  fi
  candidate_compose exec -T \
    -e AI_BOX_DEMO_TENANT_ID="${tenant_id}" \
    -e AI_BOX_DEMO_DEPLOYMENT_ID="${deployment_id}" \
    -e AI_BOX_DEMO_GDRIVE_SOURCE_ID="${source_id}" \
    -e AI_BOX_DEMO_GDRIVE_FOLDER_ID="${folder_id}" \
    -e AI_BOX_DEMO_OWNER_MEMBERSHIP_ID="${owner_membership_id}" \
    -e AI_BOX_DEMO_DENIED_MEMBERSHIP_ID="${denied_membership_id}" \
    -e AI_BOX_DEMO_GDRIVE_PHASE="${phase}" \
    -e AI_BOX_DEMO_GDRIVE_CHANGED_FILE_ID="${changed_file_id}" \
    -e AI_BOX_DEMO_SOURCE_COMMIT_SHA="${source_commit_sha}" \
    worker python - < "${ROOT_DIR}/scripts/product-google-drive-demo.py"
}

run_connector_runtime_reconcile() {
  local action="${AI_BOX_CONNECTOR_RUNTIME_RECONCILE_ACTION:-}"
  local operation_id="${AI_BOX_CONNECTOR_RUNTIME_RECONCILE_OPERATION_ID:-}"
  local tenant_id="${AI_BOX_CONNECTOR_RUNTIME_RECONCILE_TENANT_ID:-}"
  local deployment_id="${AI_BOX_CONNECTOR_RUNTIME_RECONCILE_DEPLOYMENT_ID:-}"
  local knowledge_base_id="${AI_BOX_CONNECTOR_RUNTIME_RECONCILE_KNOWLEDGE_BASE_ID:-}"
  local source_id="${AI_BOX_CONNECTOR_RUNTIME_RECONCILE_SOURCE_ID:-}"
  local source_type="${AI_BOX_CONNECTOR_RUNTIME_RECONCILE_SOURCE_TYPE:-}"
  local runtime_binding_id="${AI_BOX_CONNECTOR_RUNTIME_RECONCILE_RUNTIME_BINDING_ID:-}"
  local runtime_generation_id="${AI_BOX_CONNECTOR_RUNTIME_RECONCILE_RUNTIME_GENERATION_ID:-}"
  local runtime_dataset_id="${AI_BOX_CONNECTOR_RUNTIME_RECONCILE_RUNTIME_DATASET_ID:-}"
  local expected_fingerprint="${AI_BOX_CONNECTOR_RUNTIME_RECONCILE_EXPECTED_FINGERPRINT:-}"
  local authorization="${AI_BOX_CONNECTOR_RUNTIME_RECONCILE_AUTHORIZATION:-}"
  local source_commit_sha
  local -a operator_args

  if [[ "${action}" != "INVENTORY" && "${action}" != "RECONCILE" ]]; then
    echo "AI_BOX_CONNECTOR_RUNTIME_RECONCILE_ACTION must be INVENTORY or RECONCILE" >&2
    return 2
  fi
  for target in operation_id tenant_id deployment_id knowledge_base_id source_id runtime_binding_id; do
    require_canonical_uuid "${!target}" "AI_BOX_CONNECTOR_RUNTIME_RECONCILE_${target^^}" || return 2
  done
  if [[ "${source_type}" != "GOOGLE_DRIVE" && "${source_type}" != "NAS_SMB" ]]; then
    echo "AI_BOX_CONNECTOR_RUNTIME_RECONCILE_SOURCE_TYPE must be GOOGLE_DRIVE or NAS_SMB" >&2
    return 2
  fi
  if [[ -z "${runtime_generation_id}" || -z "${runtime_dataset_id}" ]]; then
    echo "Exact Runtime generation and dataset IDs are required" >&2
    return 2
  fi
  if [[ "${action}" == "RECONCILE" ]]; then
    if [[ ! "${expected_fingerprint}" =~ ^[0-9a-f]{64}$ ]]; then
      echo "RECONCILE requires the exact INVENTORY request fingerprint" >&2
      return 2
    fi
    if [[ "${authorization}" != "AUTHORIZE_CONNECTOR_RUNTIME_RECONCILE:${operation_id}" ]]; then
      echo "RECONCILE requires exact operation authorization" >&2
      return 2
    fi
  fi
  source_commit_sha="$(candidate_source_commit_sha)"
  if [[ ! "${source_commit_sha}" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Candidate source commit must be an exact lowercase SHA-1" >&2
    return 2
  fi
  operator_args=(
    --action "${action}"
    --operation-id "${operation_id}"
    --tenant-id "${tenant_id}"
    --deployment-id "${deployment_id}"
    --knowledge-base-id "${knowledge_base_id}"
    --source-id "${source_id}"
    --source-type "${source_type}"
    --runtime-binding-id "${runtime_binding_id}"
    --runtime-type DIFY
    --runtime-generation-id "${runtime_generation_id}"
    --runtime-dataset-id "${runtime_dataset_id}"
    --source-commit-sha "${source_commit_sha}"
  )
  if [[ "${action}" == "RECONCILE" ]]; then
    operator_args+=(--expected-request-fingerprint "${expected_fingerprint}")
  fi

  if [[ "${source_type}" == "NAS_SMB" && "${action}" == "RECONCILE" ]]; then
    AI_BOX_CONNECTOR_RUNTIME_RECONCILE_AUTHORIZATION="${authorization}" \
      PYTHONPATH="${ROOT_DIR}/gateway" \
      "${ROOT_DIR}/gateway/.venv/bin/python" \
      -m app.connector_runtime_reconciliation \
      "${operator_args[@]}" \
      --runtime-base-url "http://127.0.0.1:${DIFY_HTTP_PORT:-8082}"
    return
  fi

  candidate_compose exec -T \
    -e AI_BOX_CONNECTOR_RUNTIME_RECONCILE_AUTHORIZATION="${authorization}" \
    worker python -m app.connector_runtime_reconciliation \
      "${operator_args[@]}" \
      --runtime-base-url http://api:5001
}

prepare_interactive_tenant_admin_invitation() {
  local tenant_id="${AI_BOX_ENROLLMENT_TENANT_ID:-}"
  local deployment_id="${AI_BOX_ENROLLMENT_DEPLOYMENT_ID:-}"
  local keycloak_subject="${AI_BOX_ENROLLMENT_KEYCLOAK_SUBJECT:-}"
  local admin_display_name="${AI_BOX_ENROLLMENT_ADMIN_DISPLAY_NAME:-}"
  local recovery_receipt_sha256="${AI_BOX_ENROLLMENT_RECOVERY_RECEIPT_SHA256:-}"
  local output_path="${AI_BOX_ENROLLMENT_CLAIM_ENVELOPE_OUTPUT:-}"
  local source_commit_sha="${AI_BOX_DEMO_SOURCE_COMMIT_SHA:-}"
  local container_id container_path
  if [[ -z "${tenant_id}" || -z "${deployment_id}" || -z "${keycloak_subject}" \
    || -z "${admin_display_name}" || -z "${output_path}" ]]; then
    echo "Exact enrollment target, Keycloak subject, display name and output path are required" >&2
    return 2
  fi
  if [[ ! "${recovery_receipt_sha256}" =~ ^[0-9a-f]{64}$ ]]; then
    echo "AI_BOX_ENROLLMENT_RECOVERY_RECEIPT_SHA256 must be an exact lowercase SHA-256" >&2
    return 2
  fi
  if [[ -e "${output_path}" || ! -d "$(dirname "${output_path}")" ]]; then
    echo "Claim envelope output must be a new file in an existing directory" >&2
    return 2
  fi
  if [[ -z "${source_commit_sha}" && -f "${ROOT_DIR}/candidate-manifest.txt" ]]; then
    source_commit_sha="$(awk -F= '$1 == "base_head" {print $2; exit}' "${ROOT_DIR}/candidate-manifest.txt")"
  fi
  if [[ ! "${source_commit_sha}" =~ ^[0-9a-f]{40}$ ]]; then
    echo "AI_BOX_DEMO_SOURCE_COMMIT_SHA or candidate base_head must be an exact lowercase SHA-1" >&2
    return 2
  fi
  container_id="$(candidate_compose ps -q aibox-api)"
  if [[ -z "${container_id}" ]]; then
    echo "Candidate aibox-api container is not running" >&2
    return 1
  fi
  container_path="/tmp/aibox-tenant-admin-enrollment-${RANDOM}-${RANDOM}.json"
  if ! candidate_compose exec -T \
    -e AI_BOX_ENROLLMENT_TENANT_ID="${tenant_id}" \
    -e AI_BOX_ENROLLMENT_DEPLOYMENT_ID="${deployment_id}" \
    -e AI_BOX_ENROLLMENT_KEYCLOAK_SUBJECT="${keycloak_subject}" \
    -e AI_BOX_ENROLLMENT_ADMIN_DISPLAY_NAME="${admin_display_name}" \
    -e AI_BOX_ENROLLMENT_RECOVERY_RECEIPT_SHA256="${recovery_receipt_sha256}" \
    -e AI_BOX_ENROLLMENT_ENVELOPE_PATH="${container_path}" \
    -e AI_BOX_SOURCE_COMMIT_SHA="${source_commit_sha}" \
    aibox-api python - < "${ROOT_DIR}/scripts/prepare-interactive-tenant-admin-invitation.py"; then
    candidate_compose exec -T aibox-api rm -f "${container_path}" >/dev/null 2>&1 || true
    return 1
  fi
  umask 077
  if ! docker cp "${container_id}:${container_path}" "${output_path}"; then
    candidate_compose exec -T aibox-api rm -f "${container_path}" >/dev/null 2>&1 || true
    return 1
  fi
  candidate_compose exec -T aibox-api rm -f "${container_path}" >/dev/null
  chmod 600 "${output_path}"
  if [[ "$(stat -c '%a' "${output_path}" 2>/dev/null || stat -f '%Lp' "${output_path}")" != "600" ]]; then
    echo "Claim envelope output mode is not 0600" >&2
    return 1
  fi
  echo "Enrollment claim envelope written to ${output_path} with mode 0600."
}

verify_worker_liveness() {
  local service container state
  for service in worker cleanup-worker model-provider-admin-worker; do
    container="$(candidate_compose ps -q "${service}")"
    if [[ -z "${container}" ]]; then
      echo "Missing candidate ${service} container" >&2
      return 1
    fi
    state="$(docker inspect -f '{{.State.Status}} {{.RestartCount}}' "${container}")"
    if [[ "${state}" != "running 0" ]]; then
      echo "Candidate ${service} liveness failed: ${state}" >&2
      return 1
    fi
  done
  echo "Candidate background workers are running with RestartCount=0."
}

append_systemd_environment_value() {
  local output_file="$1"
  local key="$2"
  local value="$3"
  if [[ ! "${key}" =~ ^[A-Z][A-Z0-9_]*$ || "${value}" =~ [[:cntrl:]] ]]; then
    echo "Refusing unsafe NAS host executor environment value for ${key}" >&2
    return 2
  fi
  value="${value//\\/\\\\}"
  value="${value//\"/\\\"}"
  printf '%s="%s"\n' "${key}" "${value}" >> "${output_file}"
}

require_nas_smb_host_runtime_tools() {
  local -a packages=(python3 python3-venv libgl1 libglib2.0-0 libxcb1 cifs-utils util-linux)
  local -a missing=()
  local package
  for package in "${packages[@]}"; do
    if ! dpkg-query -W -f='${Status}' "${package}" 2>/dev/null | grep -q '^install ok installed$'; then
      missing+=("${package}")
    fi
  done
  if (( ${#missing[@]} > 0 )); then
    DEBIAN_FRONTEND=noninteractive apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install --yes --no-install-recommends "${missing[@]}"
  fi
  for command in python3 mount.cifs cifs.upcall unshare systemctl; do
    command -v "${command}" >/dev/null || {
      echo "Missing NAS host runtime command: ${command}" >&2
      return 1
    }
  done
  python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' || {
    echo "NAS host runtime requires Python 3.12 or newer" >&2
    return 1
  }
}

nas_smb_host_worker_install() {
  local source_commit_sha configured_commit_sha postgres_socket_dir dify_http_port
  local runtime_parent runtime_root staging_root executor_env dependency_digest
  local service_template timer_template service_target timer_target service_staging
  local app_version postgres_db postgres_user postgres_password secretstore_master_key
  local secretstore_key_version secretstore_previous_keys

  if [[ "$(id -u)" != "0" ]]; then
    echo "NAS host worker installation must run as root" >&2
    return 1
  fi
  require_env
  verify_bundle "${ROOT_DIR}"
  source_commit_sha="$(candidate_source_commit_sha)"
  configured_commit_sha="$(read_env_value AI_BOX_SOURCE_COMMIT_SHA)"
  if [[ ! "${source_commit_sha}" =~ ^[0-9a-f]{40}$ || "${configured_commit_sha}" != "${source_commit_sha}" ]]; then
    echo "NAS host runtime candidate SHA does not match deployment environment" >&2
    return 2
  fi
  postgres_socket_dir="$(postgres_socket_dir)"
  dify_http_port="$(read_env_value DIFY_HTTP_PORT)"
  if [[ ! "${dify_http_port}" =~ ^[0-9]{2,5}$ ]]; then
    echo "NAS host runtime loopback ports are invalid" >&2
    return 2
  fi
  if (( dify_http_port > 65535 )); then
    echo "NAS host runtime loopback ports are invalid" >&2
    return 2
  fi
  if [[ ! "${ROOT_DIR}" =~ ^/[A-Za-z0-9._/-]+$ || ! "${STATE_ROOT}" =~ ^/[A-Za-z0-9._/-]+$ ]]; then
    echo "NAS host runtime paths must use an installer-safe absolute form" >&2
    return 2
  fi

  require_nas_smb_host_runtime_tools
  runtime_parent="${STATE_ROOT}/nas-smb-host-runtime"
  runtime_root="${runtime_parent}/${source_commit_sha}"
  install -d -m 0700 "${runtime_parent}"
  if [[ ! -e "${runtime_root}" ]]; then
    staging_root="$(mktemp -d "${runtime_parent}/.${source_commit_sha}.XXXXXX")"
    install -d -m 0700 \
      "${staging_root}/normalizer/tokenizer" \
      "${staging_root}/normalizer/docling" \
      "${staging_root}/scratch"
    python3 -m venv "${staging_root}/venv"
    "${staging_root}/venv/bin/python" -m pip install --no-cache-dir --upgrade pip==26.2.1
    "${staging_root}/venv/bin/python" -m pip install --no-cache-dir uv==0.11.7
    "${staging_root}/venv/bin/uv" pip install \
      --python "${staging_root}/venv/bin/python" \
      --constraint "${ROOT_DIR}/gateway/constraints-normalizer.txt" \
      --torch-backend cpu \
      "${ROOT_DIR}/gateway[normalizer]"
    PYTHONPATH="${ROOT_DIR}/gateway" \
      HF_HUB_OFFLINE=0 \
      TRANSFORMERS_OFFLINE=1 \
      NORMALIZER_ARTIFACT_MANIFEST="${ROOT_DIR}/gateway/normalizer-artifacts.json" \
      NORMALIZER_TOKENIZER_ROOT="${staging_root}/normalizer/tokenizer" \
      DOCLING_ARTIFACTS_ROOT="${staging_root}/normalizer/docling" \
      "${staging_root}/venv/bin/python" -m app.normalizer_artifact_provisioner

    executor_env="${staging_root}/executor.env"
    install -m 0600 /dev/null "${executor_env}"
    app_version="$(read_env_value APP_VERSION)"
    postgres_db="$(read_env_value POSTGRES_DB)"
    postgres_user="$(read_env_value POSTGRES_USER)"
    postgres_password="$(read_env_value POSTGRES_PASSWORD)"
    secretstore_master_key="$(read_env_value SECRETSTORE_MASTER_KEY)"
    secretstore_key_version="$(read_env_value SECRETSTORE_KEY_VERSION)"
    secretstore_previous_keys="$(read_env_value SECRETSTORE_PREVIOUS_KEYS_JSON)"
    [[ -n "${app_version}" ]] || app_version="0.1.0"
    [[ -n "${postgres_db}" ]] || postgres_db="aibox"
    [[ -n "${postgres_user}" ]] || postgres_user="aibox"
    [[ -n "${secretstore_key_version}" ]] || secretstore_key_version="v1"
    [[ -n "${secretstore_previous_keys}" ]] || secretstore_previous_keys="{}"
    if [[ -z "${postgres_password}" || -z "${secretstore_master_key}" ]]; then
      echo "NAS host runtime secret inputs are incomplete" >&2
      return 2
    fi
    append_systemd_environment_value "${executor_env}" APP_VERSION "${app_version}"
    append_systemd_environment_value "${executor_env}" DEPLOYMENT_MODE CUSTOMER_OWNED_CLOUD_PRIVATE
    append_systemd_environment_value "${executor_env}" AI_BOX_SOURCE_COMMIT_SHA "${source_commit_sha}"
    append_systemd_environment_value "${executor_env}" POSTGRES_DB "${postgres_db}"
    append_systemd_environment_value "${executor_env}" POSTGRES_USER "${postgres_user}"
    append_systemd_environment_value "${executor_env}" POSTGRES_PASSWORD "${postgres_password}"
    append_systemd_environment_value "${executor_env}" POSTGRES_HOST "${postgres_socket_dir}"
    append_systemd_environment_value "${executor_env}" POSTGRES_PORT 5432
    append_systemd_environment_value "${executor_env}" SECRETSTORE_MASTER_KEY "${secretstore_master_key}"
    append_systemd_environment_value "${executor_env}" SECRETSTORE_KEY_VERSION "${secretstore_key_version}"
    append_systemd_environment_value "${executor_env}" SECRETSTORE_PREVIOUS_KEYS_JSON "${secretstore_previous_keys}"
    append_systemd_environment_value "${executor_env}" DIFY_INTERNAL_URL "http://127.0.0.1:${dify_http_port}"
    append_systemd_environment_value "${executor_env}" RUNTIME_INGESTION_SCRATCH_ROOT "${runtime_root}/scratch"
    append_systemd_environment_value "${executor_env}" NORMALIZER_ARTIFACT_MANIFEST "${ROOT_DIR}/gateway/normalizer-artifacts.json"
    append_systemd_environment_value "${executor_env}" NORMALIZER_TOKENIZER_ROOT "${runtime_root}/normalizer/tokenizer"
    append_systemd_environment_value "${executor_env}" DOCLING_ARTIFACTS_ROOT "${runtime_root}/normalizer/docling"
    append_systemd_environment_value "${executor_env}" NORMALIZER_OCR_ENABLED false
    append_systemd_environment_value "${executor_env}" NORMALIZER_MAX_TOKENS 512
    append_systemd_environment_value "${executor_env}" NORMALIZER_NUM_THREADS 2
    chmod 0600 "${executor_env}"

    dependency_digest="$("${staging_root}/venv/bin/python" -m pip freeze | sha256sum | awk '{print $1}')"
    {
      printf 'source_commit_sha=%s\n' "${source_commit_sha}"
      printf 'candidate_manifest_sha256=%s\n' "$(sha256_file "${ROOT_DIR}/candidate-manifest.txt")"
      printf 'constraints_normalizer_sha256=%s\n' "$(sha256_file "${ROOT_DIR}/gateway/constraints-normalizer.txt")"
      printf 'normalizer_artifacts_manifest_sha256=%s\n' "$(sha256_file "${ROOT_DIR}/gateway/normalizer-artifacts.json")"
      printf 'python_version=%s\n' "$("${staging_root}/venv/bin/python" --version 2>&1)"
      printf 'dependency_inventory_sha256=%s\n' "${dependency_digest}"
      printf 'artifact_preflight=PASS\n'
    } > "${staging_root}/provenance.txt"
    chmod 0600 "${staging_root}/provenance.txt"
    mv "${staging_root}" "${runtime_root}"
  fi

  if ! grep -Fxq "source_commit_sha=${source_commit_sha}" "${runtime_root}/provenance.txt" \
    || [[ ! -x "${runtime_root}/venv/bin/python" ]] \
    || [[ "$(stat -c '%a' "${runtime_root}/executor.env")" != "600" ]]; then
    echo "NAS host runtime provenance or permissions are invalid" >&2
    return 1
  fi

  PYTHONPATH="${ROOT_DIR}/gateway" \
    "${runtime_root}/venv/bin/python" -c 'import app.nas_smb_host_executor'
  PGHOST="${postgres_socket_dir}" PGPORT=5432 PGDATABASE="${postgres_db}" \
    PGUSER="${postgres_user}" PGPASSWORD="${postgres_password}" \
    "${runtime_root}/venv/bin/python" -m pgqueuer --schema aibox_queue verify --expect present
  PYTHONPATH="${ROOT_DIR}/gateway" \
    HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
    NORMALIZER_ARTIFACT_MANIFEST="${ROOT_DIR}/gateway/normalizer-artifacts.json" \
    NORMALIZER_TOKENIZER_ROOT="${runtime_root}/normalizer/tokenizer" \
    DOCLING_ARTIFACTS_ROOT="${runtime_root}/normalizer/docling" \
    "${runtime_root}/venv/bin/python" -c \
      'from pathlib import Path; from app.docling_evidence_normalizer import LocalArtifactPreflight, PDF_MEDIA_TYPE; LocalArtifactPreflight(manifest_path=Path(__import__("os").environ["NORMALIZER_ARTIFACT_MANIFEST"]), tokenizer_root=Path(__import__("os").environ["NORMALIZER_TOKENIZER_ROOT"]), docling_artifacts_root=Path(__import__("os").environ["DOCLING_ARTIFACTS_ROOT"])).verify(PDF_MEDIA_TYPE, ocr_enabled=True)'
  DIFY_COMPAT_BASE_URL="http://127.0.0.1:${dify_http_port}" \
    DIFY_SMOKE_ADMIN_PASSWORD="$(read_env_value DIFY_SMOKE_ADMIN_PASSWORD)" \
    PYTHONPATH="${ROOT_DIR}/gateway" \
    "${runtime_root}/venv/bin/python" "${ROOT_DIR}/scripts/dify-runtime-compatibility.py"
  PYTHONPATH="${ROOT_DIR}/gateway" \
    "${runtime_root}/venv/bin/python" -c \
      'from app.nas_smb_cifs_mount import verify_reviewed_cifs_tools; verify_reviewed_cifs_tools()'

  service_template="${ROOT_DIR}/deploy/cloud-private/systemd/aibox-nas-smb-sync-drain.service.in"
  timer_template="${ROOT_DIR}/deploy/cloud-private/systemd/aibox-nas-smb-sync-drain.timer"
  service_target="/etc/systemd/system/aibox-nas-smb-sync-drain.service"
  timer_target="/etc/systemd/system/aibox-nas-smb-sync-drain.timer"
  service_staging="$(mktemp)"
  sed \
    -e "s|@NAS_HOST_EXECUTOR_ENV@|${runtime_root}/executor.env|g" \
    -e "s|@EXACT_CANDIDATE_ROOT@|${ROOT_DIR}|g" \
    -e "s|@NAS_HOST_RUNTIME_ROOT@|${runtime_root}|g" \
    -e "s|@NAS_HOST_VENV@|${runtime_root}/venv|g" \
    "${service_template}" > "${service_staging}"
  install -m 0644 "${service_staging}" "${service_target}"
  install -m 0644 "${timer_template}" "${timer_target}"
  rm -f "${service_staging}"
  systemctl daemon-reload
  systemctl enable --now aibox-nas-smb-sync-drain.timer
  systemctl is-enabled --quiet aibox-nas-smb-sync-drain.timer
  systemctl is-active --quiet aibox-nas-smb-sync-drain.timer
  grep -Fq "${runtime_root}/venv/bin/python -m pgqueuer" "${service_target}"
  grep -Fq "WorkingDirectory=${ROOT_DIR}" "${service_target}"
  echo "NAS / SMB host worker installed for exact candidate ${source_commit_sha}."
}

nas_smb_host_worker_status() {
  local source_commit_sha runtime_root service_target
  source_commit_sha="$(candidate_source_commit_sha)"
  runtime_root="${STATE_ROOT}/nas-smb-host-runtime/${source_commit_sha}"
  service_target="/etc/systemd/system/aibox-nas-smb-sync-drain.service"
  grep -Fxq "source_commit_sha=${source_commit_sha}" "${runtime_root}/provenance.txt"
  grep -Fq "${runtime_root}/venv/bin/python -m pgqueuer" "${service_target}"
  systemctl is-enabled --quiet aibox-nas-smb-sync-drain.timer
  systemctl is-active --quiet aibox-nas-smb-sync-drain.timer
  systemctl status --no-pager aibox-nas-smb-sync-drain.timer
}

nas_smb_host_worker_disable() {
  if [[ "$(id -u)" != "0" ]]; then
    echo "NAS host worker disable must run as root" >&2
    return 1
  fi
  systemctl disable --now aibox-nas-smb-sync-drain.timer 2>/dev/null || true
  systemctl stop aibox-nas-smb-sync-drain.service 2>/dev/null || true
  rm -f \
    /etc/systemd/system/aibox-nas-smb-sync-drain.service \
    /etc/systemd/system/aibox-nas-smb-sync-drain.timer
  systemctl daemon-reload
  echo "NAS / SMB host worker disabled; immutable SHA runtimes were preserved."
}

case "${COMMAND}" in
  provision-initial-knowledge-base)
    require_env
    provision_initial_knowledge_base
    ;;
  bundle) bundle_candidate "${2:-}" ;;
  archive) archive_candidate "${2:-}" "${3:-}" ;;
  verify-bundle) verify_bundle "${2:-${ROOT_DIR}}" ;;
  init-env) init_env ;;
  config)
    require_env
    require_candidate_source_commit_sha
    candidate_compose config --quiet
    echo "Candidate Compose configuration is valid."
    ;;
  up)
    require_env
    require_candidate_source_commit_sha
    ensure_initial_admin_configuration
    verify_bundle "${ROOT_DIR}"
    mkdir -p "${STATE_ROOT}"
    ensure_postgres_socket_dir
    dify up
    candidate_compose up --build -d
    wait_for_candidate_api
    provision_initial_admin
    reconcile_base_keycloak_browser_client
    reconcile_dify_integrated_bootstrap
    ensure_pinned_dify_plugin
    echo "Candidate edge: http://127.0.0.1:$(read_env_value CADDY_HTTP_PORT)"
    echo "Candidate Keycloak debug: http://127.0.0.1:$(read_env_value KEYCLOAK_HTTP_PORT)"
    echo "Candidate Dify debug: http://127.0.0.1:$(read_env_value DIFY_HTTP_PORT)"
    ;;
  line-public-up)
    line_live_activation_preflight
    reconcile_line_public_keycloak_browser_client
    line_public_compose up --build -d
    require_service_running_without_restart line-public line-public-web
    require_service_running_without_restart line-public line-public
    echo "LINE public edge: https://aibox.example.com"
    ;;
  line-live-activation-preflight)
    line_live_activation_preflight
    ;;
  line-public-probe)
    require_env
    line_public_probe
    ;;
  down)
    require_env
    candidate_compose down
    dify down
    ;;
  status)
    require_env
    candidate_compose ps
    dify status
    ;;
  logs)
    require_env
    candidate_compose logs --tail=200
    dify logs
    ;;
  runtime-compatibility)
    require_env
    run_api_probe "${ROOT_DIR}/scripts/dify-runtime-compatibility.py"
    ;;
  integrated-runtime-bootstrap)
    require_env
    reconcile_dify_integrated_bootstrap
    ;;
  integrated-initial-knowledge-runtime-reconcile)
    require_env
    provision_initial_knowledge_runtime
    ;;
  integrated-knowledge-runtime-reconcile)
    require_env
    reconcile_dify_knowledge_runtime
    ;;
  integrated-answer-runtime-reconcile)
    require_env
    reconcile_dify_answer_runtime
    ;;
  product-manual-upload-smoke)
    require_env
    run_demo_upload_probe
    ;;
  product-manual-upload-fixture-inventory)
    require_env
    run_demo_upload_fixture_maintenance INVENTORY
    ;;
  product-manual-upload-fixture-remediate)
    require_env
    run_demo_upload_fixture_maintenance REMEDIATE
    ;;
  product-demo-upload-runtime-rebuild)
    require_env
    run_dify_knowledge_runtime_rebuild
    ;;
  product-google-drive-demo)
    require_env
    run_demo_google_drive_probe
    ;;
  product-connector-runtime-reconcile)
    require_env
    run_connector_runtime_reconcile
    ;;
  nas-smb-host-worker-install)
    nas_smb_host_worker_install
    ;;
  nas-smb-host-worker-status)
    nas_smb_host_worker_status
    ;;
  nas-smb-host-worker-disable)
    nas_smb_host_worker_disable
    ;;
  bootstrap-initial-admin)
    require_env
    ensure_initial_admin_configuration
    provision_initial_admin
    ;;
  prepare-interactive-tenant-admin-invitation)
    require_env
    prepare_interactive_tenant_admin_invitation
    ;;
  worker-liveness)
    require_env
    verify_worker_liveness
    ;;
  *)
    echo "Usage: bash scripts/cloud-private-preprod.sh [bundle <new-dir>|archive <bundle-dir> <new-tar>|verify-bundle [dir]|init-env|config|up|line-live-activation-preflight|line-public-up|line-public-probe|down|status|logs|runtime-compatibility|integrated-runtime-bootstrap|integrated-initial-knowledge-runtime-reconcile|integrated-knowledge-runtime-reconcile|integrated-answer-runtime-reconcile|product-manual-upload-smoke|product-manual-upload-fixture-inventory|product-manual-upload-fixture-remediate|product-demo-upload-runtime-rebuild|product-google-drive-demo|product-connector-runtime-reconcile|nas-smb-host-worker-install|nas-smb-host-worker-status|nas-smb-host-worker-disable|bootstrap-initial-admin|prepare-interactive-tenant-admin-invitation|worker-liveness]" >&2
    echo "Additional command: provision-initial-knowledge-base" >&2
    exit 2
    ;;
esac
