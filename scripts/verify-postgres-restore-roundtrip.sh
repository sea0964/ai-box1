#!/usr/bin/env bash
set -euo pipefail

SOURCE_CONTAINER="${AI_BOX_TEST_POSTGRES_CONTAINER:-aibox-slice-b-postgres}"
POSTGRES_IMAGE="${POSTGRES_IMAGE:-postgres:16.10-bookworm@sha256:38471f330eb885e04de130b768d6db4e10469e2311879c7e5c699f6d2d8a1c74}"
test_id="$(python3 -c 'import uuid; print(uuid.uuid4())')"
test_root="$(mktemp -d /tmp/aibox-pg-restore.XXXXXXXX)"
target="aibox-pg-restore-${test_id}"
volume="aibox-pg-restore-${test_id}"

cleanup() {
  docker rm -f "${target}" >/dev/null 2>&1 || true
  docker volume rm "${volume}" >/dev/null 2>&1 || true
  case "${test_root}" in
    /tmp/aibox-pg-restore.*) rm -rf -- "${test_root}" ;;
  esac
}
trap cleanup EXIT INT TERM

docker exec "${SOURCE_CONTAINER}" pg_dump \
  -U aibox -d aibox -Fc --no-owner --no-privileges > "${test_root}/product.pgdump"
[[ -s "${test_root}/product.pgdump" ]]

if docker container inspect "${target}" >/dev/null 2>&1; then
  printf 'Refusing to reuse existing restore container %s\n' "${target}" >&2
  exit 2
fi
if docker volume inspect "${volume}" >/dev/null 2>&1; then
  printf 'Refusing to reuse existing restore volume %s\n' "${volume}" >&2
  exit 2
fi
docker volume create "${volume}" >/dev/null
docker run -d --name "${target}" \
  -e POSTGRES_DB=aibox_restore \
  -e POSTGRES_USER=aibox_restore \
  -e POSTGRES_PASSWORD=test-only-restore \
  -v "${volume}:/var/lib/postgresql/data" \
  "${POSTGRES_IMAGE}" >/dev/null

# pg_isready can briefly pass against the bootstrap server that the official
# entrypoint intentionally stops before its final server. Wait for that phase
# boundary first, then require the final server to be ready.
for _ in $(seq 1 40); do
  postgres_logs="$(docker logs "${target}" 2>&1)"
  if [[ "${postgres_logs}" == *'PostgreSQL init process complete; ready for start up.'* ]] \
    && docker exec "${target}" pg_isready \
      -U aibox_restore -d aibox_restore >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
postgres_logs="$(docker logs "${target}" 2>&1)"
[[ "${postgres_logs}" == *'PostgreSQL init process complete; ready for start up.'* ]]
docker exec "${target}" pg_isready -U aibox_restore -d aibox_restore >/dev/null

docker cp "${test_root}/product.pgdump" "${target}:/tmp/product.pgdump" >/dev/null
docker exec "${target}" pg_restore \
  --exit-on-error --single-transaction --no-owner --no-privileges \
  -U aibox_restore -d aibox_restore /tmp/product.pgdump

schema_revision="$(docker exec "${target}" psql -Atq -U aibox_restore -d aibox_restore \
  -c 'SELECT version_num FROM alembic_version')"
tenant_fk="$(docker exec "${target}" psql -Atq -U aibox_restore -d aibox_restore \
  -c "SELECT 1 FROM pg_constraint WHERE conname='fk_compliance_evidence_tenant_deployment' LIMIT 1")"
queue_schema="$(docker exec "${target}" psql -Atq -U aibox_restore -d aibox_restore \
  -c "SELECT 1 FROM pg_namespace WHERE nspname='aibox_queue' LIMIT 1")"

if [[ -z "${schema_revision}" || "${tenant_fk}" != "1" || "${queue_schema}" != "1" ]]; then
  printf 'POSTGRES_REAL_ISOLATED_RESTORE=FAIL\n' >&2
  printf 'SCHEMA_REVISION=%s\nTENANT_FK=%s\nPGQUEUER_SCHEMA=%s\n' \
    "${schema_revision}" "${tenant_fk}" "${queue_schema}" >&2
  exit 2
fi
printf 'POSTGRES_REAL_ISOLATED_RESTORE=PASS\n'
printf 'SCHEMA_REVISION=%s\nTENANT_FK=%s\nPGQUEUER_SCHEMA=%s\n' \
  "${schema_revision}" "${tenant_fk}" "${queue_schema}"
