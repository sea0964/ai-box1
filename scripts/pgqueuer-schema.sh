#!/usr/bin/env bash
set -euo pipefail

QUEUE_SCHEMA="${PGQUEUER_SCHEMA:-aibox_queue}"
ACTION="${1:-}"

case "${ACTION}" in
  install)
    exec pgq --schema "${QUEUE_SCHEMA}" install --durability durable
    ;;
  upgrade)
    exec pgq --schema "${QUEUE_SCHEMA}" upgrade --durability durable
    ;;
  verify)
    exec pgq --schema "${QUEUE_SCHEMA}" verify --expect present
    ;;
  sql-install)
    exec pgq --schema "${QUEUE_SCHEMA}" sql install --durability durable
    ;;
  *)
    echo "usage: $0 {install|upgrade|verify|sql-install}" >&2
    exit 64
    ;;
esac
