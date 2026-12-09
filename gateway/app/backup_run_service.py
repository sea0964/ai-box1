"""Product BackupRun terminal facts (Backup194); no transport authority here."""
import hashlib
import json
import re
from datetime import datetime, timezone
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from .models import BackupRun, Deployment, Event, utcnow


class BackupFactError(ValueError):
    """Safe operator error; never expose untrusted payloads."""


FACT_KEYS = frozenset({
    "fact_schema_version", "backup_run_id", "tenant_id", "deployment_id",
    "target_id", "started_at", "finished_at", "status", "backup_type",
    "size_bytes", "restore_point_id", "integrity_check_status",
    "encryption_status", "error_class", "error_code", "source_commit_sha", "release",
})
ERROR_CLASSES = {
    "DUMP_FAILED": "EXECUTION", "SNAPSHOT_FAILED": "EXECUTION",
    "OPERATOR_FAILED": "EXECUTION", "INTEGRITY_FAILED": "INTEGRITY",
    "INTERRUPTED": "INTERRUPTED",
}


def _closed_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BackupFactError("INVALID_FACT")
        result[key] = value
    return result


def _reject_constant(_value):
    raise BackupFactError("INVALID_FACT")


def _utc(value):
    if not isinstance(value, str) or not value.endswith("Z"):
        raise BackupFactError("INVALID_FACT")
    parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    if parsed.isoformat().replace("+00:00", "Z") != value:
        raise BackupFactError("INVALID_FACT")
    return parsed.astimezone(timezone.utc)


def _hex(value, length):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{%d}" % length, value) is not None


def validate_terminal_fact(raw: bytes) -> tuple[dict, str]:
    """Validate canonical bytes and shape, returning value and exact SHA256.

    Scope, start time, source SHA and release must additionally match the locked
    existing Run in the persistence service. A valid fact does not prove custody,
    provider execution, permission, or repository integrity.
    """
    try:
        if not isinstance(raw, bytes):
            raise BackupFactError("INVALID_FACT")
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_closed_object,
                           parse_constant=_reject_constant)
        if not isinstance(value, dict) or set(value) != FACT_KEYS:
            raise BackupFactError("INVALID_FACT")
        if type(value["fact_schema_version"]) is not int or value["fact_schema_version"] != 1:
            raise BackupFactError("INVALID_FACT")
        for key in ("backup_run_id", "tenant_id", "deployment_id", "target_id"):
            text = value[key]
            if not isinstance(text, str) or str(UUID(text)) != text:
                raise BackupFactError("INVALID_FACT")
        start, finish = _utc(value["started_at"]), _utc(value["finished_at"])
        if finish < start or value["backup_type"] != "AUTHORITATIVE":
            raise BackupFactError("INVALID_FACT")
        size = value["size_bytes"]
        if size is not None and (type(size) is not int or not 0 <= size < 2**63):
            raise BackupFactError("INVALID_FACT")
        snapshot = value["restore_point_id"]
        if snapshot is not None and not _hex(snapshot, 64):
            raise BackupFactError("INVALID_FACT")
        if not _hex(value["source_commit_sha"], 40):
            raise BackupFactError("INVALID_FACT")
        if not isinstance(value["release"], str) or not value["release"]:
            raise BackupFactError("INVALID_FACT")
        integrity, encryption = value["integrity_check_status"], value["encryption_status"]
        if integrity not in ("PENDING", "PASSED", "FAILED") or encryption not in ("PENDING", "VERIFIED", "FAILED"):
            raise BackupFactError("INVALID_FACT")
        if value["status"] == "SUCCEEDED":
            if (snapshot is None or integrity != "PASSED" or encryption != "VERIFIED"
                    or value["error_class"] is not None or value["error_code"] is not None):
                raise BackupFactError("INVALID_FACT")
        elif value["status"] == "FAILED":
            code = value["error_code"]
            if not isinstance(code, str) or code not in ERROR_CLASSES or value["error_class"] != ERROR_CLASSES[code]:
                raise BackupFactError("INVALID_FACT")
        else:
            raise BackupFactError("INVALID_FACT")
        canonical = json.dumps(value, ensure_ascii=False, allow_nan=False,
                               sort_keys=True, separators=(",", ":")).encode("utf-8")
        if raw != canonical:
            raise BackupFactError("INVALID_FACT")
        return value, hashlib.sha256(canonical).hexdigest()
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise BackupFactError("INVALID_FACT") from None


def _event(db, run, kind):
    payload = dict(run_id=str(run.backup_run_id), target_id=str(run.target_id),
                   status=run.status, fact_schema_version=1,
                   started_at=run.started_at.isoformat().replace("+00:00", "Z"),
                   finished_at=run.finished_at.isoformat().replace("+00:00", "Z") if run.finished_at else None,
                   integrity_check_status=run.integrity_check_status, encryption_status=run.encryption_status,
                   error_class=run.error_class, error_code=run.error_code, terminal_digest=run.terminal_digest)
    db.add(Event(tenant_id=run.tenant_id, deployment_id=run.deployment_id,
                 event_type="backup." + kind, actor_type="SYSTEM", source="backup_run.publisher",
                 severity="MEDIUM" if kind == "failed" else "INFO", sensitivity="STANDARD",
                 resource_type="backup_run", resource_id=str(run.backup_run_id), payload=payload))
    db.flush()


def start_run(db, *, expected_scope, backup_run_id, source_commit_sha, release):
    """Caller owns transaction; scope is supplied only by controlled local publisher."""
    tenant, deployment, target = (expected_scope[k] for k in ("tenant_id", "deployment_id", "target_id"))
    # Serialize starts within this deployment before checking the stable run key.
    parent = db.scalar(select(Deployment).where(Deployment.tenant_id == tenant,
                       Deployment.deployment_id == deployment).with_for_update().execution_options(populate_existing=True))
    if parent is None:
        raise BackupFactError("SCOPE_MISMATCH")
    row = db.scalar(select(BackupRun).where(BackupRun.backup_run_id == backup_run_id,
                    BackupRun.tenant_id == tenant, BackupRun.deployment_id == deployment).execution_options(populate_existing=True))
    if row is not None:
        if row.target_id != target or row.source_commit_sha != source_commit_sha or row.release != release:
            raise BackupFactError("SCOPE_MISMATCH")
        return row
    if parent.lifecycle_status != "ACTIVE":
        raise BackupFactError("DEPLOYMENT_NOT_ACTIVE")
    if not _hex(source_commit_sha, 40) or not isinstance(release, str) or not release:
        raise BackupFactError("INVALID_FACT")
    created = db.execute(insert(BackupRun).values(backup_run_id=backup_run_id,
        tenant_id=tenant, deployment_id=deployment, target_id=target, started_at=utcnow(),
        status="RUNNING", backup_type="AUTHORITATIVE", integrity_check_status="PENDING",
        encryption_status="PENDING", source_commit_sha=source_commit_sha, release=release)
        .on_conflict_do_nothing(index_elements=[BackupRun.backup_run_id]).returning(BackupRun.backup_run_id)).scalar_one_or_none()
    if created is None:
        raise BackupFactError("SCOPE_MISMATCH")
    row = db.get(BackupRun, created)
    _event(db, row, "started")
    return row


def publish_terminal(db, *, expected_scope, raw):
    """Lock existing Run; update Run and terminal Event in caller's transaction."""
    fact, digest = validate_terminal_fact(raw)
    row = db.scalar(select(BackupRun).where(BackupRun.backup_run_id == UUID(fact["backup_run_id"]),
                    BackupRun.tenant_id == expected_scope["tenant_id"],
                    BackupRun.deployment_id == expected_scope["deployment_id"]).with_for_update().execution_options(populate_existing=True))
    if row is None:
        raise BackupFactError("UNKNOWN_RUN")
    if (row.target_id != expected_scope["target_id"] or any(fact[k] != str(getattr(row, k))
            for k in ("tenant_id", "deployment_id", "target_id"))
            or fact["started_at"] != row.started_at.isoformat().replace("+00:00", "Z")
            or fact["source_commit_sha"] != row.source_commit_sha or fact["release"] != row.release):
        raise BackupFactError("SCOPE_MISMATCH")
    if row.status != "RUNNING":
        if row.terminal_digest != digest:
            raise BackupFactError("TERMINAL_FACT_MISMATCH")
        return row
    for key in ("status", "size_bytes", "restore_point_id", "integrity_check_status",
                "encryption_status", "error_class", "error_code"):
        setattr(row, key, fact[key])
    row.finished_at = _utc(fact["finished_at"])
    row.terminal_digest = digest
    _event(db, row, "succeeded" if row.status == "SUCCEEDED" else "failed")
    return row


CONFLICT_NAMESPACE = UUID("acbf4657-723f-4ae4-9b18-f16cbdcb5adb")


def record_terminal_conflict(db, *, expected_scope, raw):
    """Separate controlled transaction; only validated facts for known scope.

    Never changes the Run. The publisher rolls back the rejected terminal
    transaction before invoking this operation in a new transaction.
    """
    fact, digest = validate_terminal_fact(raw)
    row = db.scalar(select(BackupRun).where(BackupRun.backup_run_id == UUID(fact["backup_run_id"]),
                    BackupRun.tenant_id == expected_scope["tenant_id"],
                    BackupRun.deployment_id == expected_scope["deployment_id"])
                    .with_for_update().execution_options(populate_existing=True))
    if row is None or row.target_id != expected_scope["target_id"]:
        return None
    if (any(fact[k] != str(getattr(row, k)) for k in ("tenant_id", "deployment_id", "target_id"))
            or fact["started_at"] != row.started_at.isoformat().replace("+00:00", "Z")
            or fact["source_commit_sha"] != row.source_commit_sha or fact["release"] != row.release):
        reason = "SCOPE_MISMATCH"
    elif row.status != "RUNNING" and row.terminal_digest != digest:
        reason = "TERMINAL_FACT_MISMATCH"
    else:
        return None
    event_id = uuid5(CONFLICT_NAMESPACE, f"{row.backup_run_id}:{reason}:{digest}")
    db.execute(insert(Event).values(event_id=event_id, tenant_id=row.tenant_id,
        deployment_id=row.deployment_id, event_type="backup.run_conflict", schema_version="1",
        occurred_at=utcnow(), actor_type="SYSTEM", source="backup_run.publisher", severity="MEDIUM",
        sensitivity="STANDARD", resource_type="backup_run", resource_id=str(row.backup_run_id),
        payload=dict(run_id=str(row.backup_run_id), reason=reason, attempt_digest=digest))
        .on_conflict_do_nothing(index_elements=[Event.event_id]))
    return event_id
