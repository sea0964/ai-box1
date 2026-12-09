from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID


RESTORE_TEST_RESULT_FORMAT = "AI_BOX_ACTUAL_RESTORE_TEST_RESULT"
RESTORE_TEST_RESULT_VERSION = 1
MAX_RESULT_BYTES = 65_536
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_SOURCE_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_SNAPSHOT_ID = re.compile(r"[0-9a-f]{64}\Z")
_PASS_FIELDS = (
    "postgres_restore",
    "schema_integrity",
    "original_integrity",
    "secret_rebind_probe",
    "keycloak_restore",
    "oidc_login_probe",
    "gateway_health",
    "product_authorization_probe",
    "pgqueuer_state",
    "line_replay_fence",
)
RESTORE_TEST_RESULT_KEYS = frozenset(
    {
        "format",
        "version",
        "restore_test_id",
        "backup_run_id",
        "tenant_id",
        "deployment_id",
        "deployment_mode",
        "source_commit_sha",
        "source_release",
        "policy_version",
        "backup_manifest_sha256",
        "restic_snapshot_id",
        *_PASS_FIELDS,
        "runtime_backup_used",
        "runtime_rebuild_required",
        "runtime_rebuild_status",
        "status",
        "started_at",
        "finished_at",
    }
)


class RestoreTestResultError(RuntimeError):
    """The operator result cannot be trusted as passing restore evidence."""


def canonical_json_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _reject_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise RestoreTestResultError("Restore result contains a duplicate key.")
        result[key] = value
    return result


def _uuid(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise RestoreTestResultError(f"Restore result {field} is invalid.")
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise RestoreTestResultError(f"Restore result {field} is invalid.") from exc
    if str(parsed) != value:
        raise RestoreTestResultError(f"Restore result {field} is not canonical.")
    return value


def _utc_timestamp(value: object, field: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise RestoreTestResultError(f"Restore result {field} is invalid.")
    try:
        parsed = datetime.fromisoformat(value.removesuffix("Z") + "+00:00")
    except ValueError as exc:
        raise RestoreTestResultError(f"Restore result {field} is invalid.") from exc
    if parsed.tzinfo != timezone.utc or parsed.isoformat().replace("+00:00", "Z") != value:
        raise RestoreTestResultError(f"Restore result {field} is not canonical UTC.")
    return parsed


@dataclass(frozen=True)
class RestoreTestResult:
    restore_test_id: str
    backup_run_id: str
    tenant_id: str
    deployment_id: str
    deployment_mode: str
    source_commit_sha: str
    source_release: str
    policy_version: str
    backup_manifest_sha256: str
    restic_snapshot_id: str
    started_at: datetime
    finished_at: datetime
    artifact_sha256: str
    raw: dict[str, object]


def validate_restore_test_result(
    value: object,
    *,
    expected_restore_test_id: str,
    raw_bytes: bytes,
) -> RestoreTestResult:
    if not isinstance(value, dict) or set(value) != RESTORE_TEST_RESULT_KEYS:
        raise RestoreTestResultError("Restore result does not match the closed contract.")
    if raw_bytes != canonical_json_bytes(value):
        raise RestoreTestResultError("Restore result is not canonical JSON.")
    if value["format"] != RESTORE_TEST_RESULT_FORMAT or value["version"] != 1:
        raise RestoreTestResultError("Restore result format is unsupported.")

    restore_test_id = _uuid(value["restore_test_id"], "restore_test_id")
    if restore_test_id != expected_restore_test_id:
        raise RestoreTestResultError("Restore result identity does not match its fixed path.")
    backup_run_id = _uuid(value["backup_run_id"], "backup_run_id")
    tenant_id = _uuid(value["tenant_id"], "tenant_id")
    deployment_id = _uuid(value["deployment_id"], "deployment_id")
    deployment_mode = value["deployment_mode"]
    if deployment_mode not in {"CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"}:
        raise RestoreTestResultError("Restore result deployment mode is invalid.")

    source_commit_sha = value["source_commit_sha"]
    source_release = value["source_release"]
    policy_version = value["policy_version"]
    backup_manifest_sha256 = value["backup_manifest_sha256"]
    restic_snapshot_id = value["restic_snapshot_id"]
    if not isinstance(source_commit_sha, str) or _SOURCE_SHA.fullmatch(source_commit_sha) is None:
        raise RestoreTestResultError("Restore result source commit is invalid.")
    if not isinstance(source_release, str) or not 1 <= len(source_release) <= 64:
        raise RestoreTestResultError("Restore result release is invalid.")
    if not isinstance(policy_version, str) or not 1 <= len(policy_version) <= 96:
        raise RestoreTestResultError("Restore result policy is invalid.")
    if not isinstance(backup_manifest_sha256, str) or _SHA256.fullmatch(backup_manifest_sha256) is None:
        raise RestoreTestResultError("Restore result manifest digest is invalid.")
    if not isinstance(restic_snapshot_id, str) or _SNAPSHOT_ID.fullmatch(restic_snapshot_id) is None:
        raise RestoreTestResultError("Restore result restic snapshot identity is invalid.")
    if value["status"] != "PASS" or any(value[field] != "PASS" for field in _PASS_FIELDS):
        raise RestoreTestResultError("Restore result has not passed every required probe.")
    if (
        value["runtime_backup_used"] is not False
        or value["runtime_rebuild_required"] is not True
        or value["runtime_rebuild_status"] != "REQUIRED_NOT_EXECUTED"
    ):
        raise RestoreTestResultError("Restore result runtime boundary is invalid.")

    started_at = _utc_timestamp(value["started_at"], "started_at")
    finished_at = _utc_timestamp(value["finished_at"], "finished_at")
    if finished_at < started_at:
        raise RestoreTestResultError("Restore result time interval is invalid.")

    return RestoreTestResult(
        restore_test_id=restore_test_id,
        backup_run_id=backup_run_id,
        tenant_id=tenant_id,
        deployment_id=deployment_id,
        deployment_mode=deployment_mode,
        source_commit_sha=source_commit_sha,
        source_release=source_release,
        policy_version=policy_version,
        backup_manifest_sha256=backup_manifest_sha256,
        restic_snapshot_id=restic_snapshot_id,
        started_at=started_at,
        finished_at=finished_at,
        artifact_sha256=hashlib.sha256(raw_bytes).hexdigest(),
        raw=value,
    )


def load_restore_test_result(
    result_root: Path,
    restore_test_id: str,
    *,
    expected_owner_uid: int = 0,
) -> RestoreTestResult:
    canonical_id = _uuid(restore_test_id, "restore_test_id")
    if (
        not result_root.is_absolute()
        or result_root.is_symlink()
        or result_root.resolve(strict=True) != result_root
    ):
        raise RestoreTestResultError("Restore result root is unsafe.")
    candidate_dir = result_root / canonical_id
    candidate = candidate_dir / "result.json"
    if candidate_dir.is_symlink() or candidate.is_symlink():
        raise RestoreTestResultError("Restore result path is unsafe.")
    try:
        metadata = candidate.stat(follow_symlinks=False)
    except OSError as exc:
        raise RestoreTestResultError("Restore result is unavailable.") from exc
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != expected_owner_uid
        or stat.S_IMODE(metadata.st_mode) & 0o077
        or metadata.st_size < 2
        or metadata.st_size > MAX_RESULT_BYTES
    ):
        raise RestoreTestResultError("Restore result file metadata is unsafe.")
    try:
        descriptor = os.open(candidate, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            opened_metadata = os.fstat(descriptor)
            if (
                opened_metadata.st_dev != metadata.st_dev
                or opened_metadata.st_ino != metadata.st_ino
                or opened_metadata.st_uid != expected_owner_uid
                or stat.S_IMODE(opened_metadata.st_mode) & 0o077
            ):
                raise RestoreTestResultError("Restore result changed during secure open.")
            raw_bytes = os.read(descriptor, MAX_RESULT_BYTES + 1)
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise RestoreTestResultError("Restore result cannot be read safely.") from exc
    if len(raw_bytes) > MAX_RESULT_BYTES:
        raise RestoreTestResultError("Restore result is oversized.")
    try:
        parsed = json.loads(raw_bytes, object_pairs_hook=_reject_duplicate_pairs)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError, TypeError) as exc:
        raise RestoreTestResultError("Restore result JSON is invalid.") from exc
    return validate_restore_test_result(
        parsed,
        expected_restore_test_id=canonical_id,
        raw_bytes=raw_bytes,
    )
