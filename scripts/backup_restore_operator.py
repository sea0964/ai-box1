#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import stat
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path


TARGET_FORMAT = "AI_BOX_CUSTOMER_BACKUP_TARGET"
TARGET_VERSION = 1
BACKUP_FORMAT = "AI_BOX_AUTHORITATIVE_BACKUP"
BACKUP_VERSION = 1
RECEIPT_FORMAT = "AI_BOX_BACKUP_RECEIPT"
MAX_JSON_BYTES = 1024 * 1024
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
SOURCE_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
UUID_FIELDS = {"target_id", "backup_run_id", "tenant_id", "deployment_id"}
BACKUP_RUN_ROOT = Path("/var/lib/aibox/recovery-results/backup-runs")
BACKUP_EXPECTED_SCOPE = Path("/etc/ai-box/backup-expected-scope.json")
BACKUP_START_KEYS = frozenset({
    "handoff_schema_version", "fact_schema_version", "backup_run_id", "tenant_id",
    "deployment_id", "target_id", "started_at", "backup_type", "source_commit_sha",
    "release", "status",
})
TARGET_KEYS = frozenset(
    {
        "format",
        "version",
        "target_id",
        "target_kind",
        "vendor_management_payload_allowed",
    }
)
MANIFEST_KEYS = frozenset(
    {
        "format",
        "backup_version",
        "backup_run_id",
        "tenant_id",
        "deployment_id",
        "deployment_mode",
        "created_at",
        "source_commit_sha",
        "source_release",
        "schema_revision",
        "product_postgres",
        "originals",
        "keycloak",
        "secret_recovery",
        "release_metadata",
        "runtime",
    }
)
RECEIPT_KEYS = frozenset(
    {
        "format",
        "version",
        "backup_run_id",
        "target_id",
        "restic_version",
        "restic_snapshot_id",
        "backup_manifest_sha256",
        "source_commit_sha",
        "source_release",
        "finished_at",
        "restic_integrity_status",
    }
)
RECOVERY_KEYRING_KEYS = frozenset({"current_key_version", "keys"})
PROBE_RECEIPT_KEYS = frozenset({"completed_at", "probe_type", "restore_test_id", "status"})
REQUIRED_PROBE_RECEIPTS = {
    "identity-auth.json": "IDENTITY_AUTH",
    "product-state.json": "PRODUCT_STATE",
    "secret-rebind.json": "SECRET_REBIND",
}
RESULT_KEYS = frozenset(
    {
        "format", "version", "restore_test_id", "backup_run_id", "tenant_id",
        "deployment_id", "deployment_mode", "source_commit_sha", "source_release", "policy_version",
        "backup_manifest_sha256", "restic_snapshot_id", "postgres_restore",
        "schema_integrity", "original_integrity", "secret_rebind_probe",
        "keycloak_restore", "oidc_login_probe", "gateway_health",
        "product_authorization_probe", "pgqueuer_state", "line_replay_fence",
        "runtime_backup_used", "runtime_rebuild_required", "runtime_rebuild_status",
        "status", "started_at", "finished_at",
    }
)


class OperatorContractError(RuntimeError):
    pass


def _read_backup_private(path: Path, keys: frozenset[str], expected_uid: int) -> dict:
    """Fixed deployment-local custody; bounded read from one descriptor."""
    try:
        if not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents)):
            raise OperatorContractError("Invalid backup handoff custody.")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            metadata = os.fstat(fd)
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != expected_uid
                    or stat.S_IMODE(metadata.st_mode) not in (0o400, 0o600)
                    or not 0 < metadata.st_size <= MAX_JSON_BYTES):
                raise OperatorContractError("Invalid backup handoff custody.")
            raw = bytearray()
            while len(raw) <= MAX_JSON_BYTES:
                block = os.read(fd, min(65536, MAX_JSON_BYTES + 1 - len(raw)))
                if not block:
                    break
                raw.extend(block)
        finally:
            os.close(fd)
        def closed(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise OperatorContractError("Invalid backup handoff.")
                result[key] = value
            return result
        value = json.loads(bytes(raw), object_pairs_hook=closed)
        if (not isinstance(value, dict) or set(value) != keys
                or bytes(raw) != canonical_json_bytes(value) or len(raw) > MAX_JSON_BYTES):
            raise OperatorContractError("Invalid backup handoff.")
        return value
    except (OSError, ValueError, RecursionError) as exc:
        raise OperatorContractError("Invalid backup handoff.") from exc


def read_backup_run_handoff(run_id: str, *, expected_uid: int = 0) -> dict:
    """Read committed frozen facts, never rebuild them from environment or DB."""
    try:
        canonical_uuid(run_id, "backup_run_id")
        root = BACKUP_RUN_ROOT
        if not root.is_absolute() or any(p.is_symlink() for p in (root, *root.parents)):
            raise OperatorContractError("Invalid backup handoff custody.")
        metadata = root.stat()
        if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != expected_uid
                or stat.S_IMODE(metadata.st_mode) != 0o700):
            raise OperatorContractError("Invalid backup handoff custody.")
        scope = _read_backup_private(BACKUP_EXPECTED_SCOPE,
                                    frozenset({"tenant_id", "deployment_id", "target_id"}), expected_uid)
        value = _read_backup_private(root / f"{run_id}.start.json", BACKUP_START_KEYS, expected_uid)
        for field in UUID_FIELDS:
            canonical_uuid(value[field], field)
        for field in scope:
            canonical_uuid(scope[field], field)
            if value[field] != scope[field]:
                raise OperatorContractError("Backup handoff scope mismatch.")
        if (value["backup_run_id"] != run_id
                or any(type(value[k]) is not int or value[k] != 1
                       for k in ("handoff_schema_version", "fact_schema_version"))
                or value["status"] != "RUNNING" or value["backup_type"] != "AUTHORITATIVE"
                or not isinstance(value["source_commit_sha"], str)
                or re.fullmatch(r"[0-9a-f]{40}", value["source_commit_sha"]) is None
                or not isinstance(value["release"], str) or not value["release"]):
            raise OperatorContractError("Invalid backup handoff.")
        started = value["started_at"]
        if not isinstance(started, str) or not started.endswith("Z"):
            raise OperatorContractError("Invalid backup handoff time.")
        if datetime.fromisoformat(started[:-1] + "+00:00").isoformat().replace("+00:00", "Z") != started:
            raise OperatorContractError("Invalid backup handoff time.")
        return value
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise OperatorContractError("Invalid backup handoff.") from exc


def freeze_backup_run_terminal(run_id: str, observed: dict, *, expected_uid: int = 0) -> dict:
    """Freeze once; replay the same facts without regenerating finish time.

    Shape validation is the existing Product contract, not a second operator
    schema. This only writes a private transport artifact, never DB or core.
    """
    from app.backup_run_service import FACT_KEYS, BackupFactError, validate_terminal_fact

    frozen = read_backup_run_handoff(run_id, expected_uid=expected_uid)
    observation_keys = frozenset({"status", "size_bytes", "restore_point_id",
        "integrity_check_status", "encryption_status", "error_class", "error_code"})
    if not isinstance(observed, dict) or set(observed) != observation_keys:
        raise OperatorContractError("Invalid terminal observation.")
    path = BACKUP_RUN_ROOT / f"{run_id}.terminal.json"
    previous = None
    if path.exists() or path.is_symlink():
        previous = _read_backup_private(path, FACT_KEYS, expected_uid)
        if stat.S_IMODE(path.stat(follow_symlinks=False).st_mode) != 0o600:
            raise OperatorContractError("Invalid terminal custody.")
    value = {key: frozen[key] for key in FACT_KEYS - observation_keys - {"finished_at"}}
    value.update(observed)
    value["finished_at"] = previous["finished_at"] if previous else canonical_utc_now()
    try:
        raw = canonical_json_bytes(value)
        validate_terminal_fact(raw)
        if previous is not None:
            if canonical_json_bytes(previous) != raw:
                raise OperatorContractError("Conflicting terminal fact.")
            return value
    except (BackupFactError, ValueError, TypeError) as exc:
        raise OperatorContractError("Invalid terminal observation.") from exc

    # Publish through an opened private directory, never overwrite a result.
    directory = os.open(BACKUP_RUN_ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    pending = f".{uuid.uuid4().hex}.pending"
    pending_created = False
    try:
        metadata = os.fstat(directory)
        if metadata.st_uid != expected_uid or stat.S_IMODE(metadata.st_mode) != 0o700:
            raise OperatorContractError("Invalid terminal custody.")
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        pending_created = True
        try:
            os.fchmod(fd, 0o600)
            remaining = memoryview(raw)
            while remaining:
                written = os.write(fd, remaining)
                if written <= 0:
                    raise OSError("write failed")
                remaining = remaining[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(pending, path.name, src_dir_fd=directory, dst_dir_fd=directory,
                    follow_symlinks=False)
            os.fsync(directory)
        except FileExistsError:
            # Concurrent first freeze may have won. Keep its original finish
            # only when all other facts and custody match the validated input.
            existing = _read_backup_private(path, FACT_KEYS, expected_uid)
            validate_terminal_fact(canonical_json_bytes(existing))
            if (stat.S_IMODE(path.stat(follow_symlinks=False).st_mode) != 0o600
                    or {k: v for k, v in existing.items() if k != "finished_at"}
                       != {k: v for k, v in value.items() if k != "finished_at"}):
                raise OperatorContractError("Conflicting terminal fact.")
            value = existing
        return value
    except (OSError, BackupFactError) as exc:
        raise OperatorContractError("Terminal artifact unavailable.") from exc
    finally:
        if pending_created:
            os.unlink(pending, dir_fd=directory)
        os.close(directory)


def canonical_json_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def sha256_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def write_private_json(path: Path, value: object) -> None:
    payload = canonical_json_bytes(value)
    if len(payload) > MAX_JSON_BYTES:
        raise OperatorContractError("JSON artifact exceeds its bounded size.")
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb", closefd=True) as target:
        target.write(payload)
        target.flush()
        os.fsync(target.fileno())


def write_private_bytes(path: Path, payload: bytes) -> None:
    if not path.is_absolute() or path.is_symlink() or not 1 <= len(payload) <= MAX_JSON_BYTES:
        raise OperatorContractError("Private artifact path or size is invalid.")
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    with os.fdopen(descriptor, "wb", closefd=True) as target:
        target.write(payload)
        target.flush()
        os.fsync(target.fileno())


def canonical_uuid(value: str, field: str) -> str:
    try:
        parsed = uuid.UUID(value)
    except ValueError as exc:
        raise OperatorContractError(f"{field} must be a canonical UUID.") from exc
    if str(parsed) != value:
        raise OperatorContractError(f"{field} must be a canonical UUID.")
    return value


def canonical_utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def validate_canonical_utc(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise OperatorContractError(f"{field} must be a canonical UTC timestamp.")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise OperatorContractError(f"{field} must be a canonical UTC timestamp.") from exc
    canonical = parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if canonical != value:
        raise OperatorContractError(f"{field} must be a canonical UTC timestamp.")
    return value


def _validate_target_path(path: Path, forbidden_roots: list[Path], *, must_be_empty: bool) -> Path:
    if not path.is_absolute() or path == Path("/") or path.is_symlink():
        raise OperatorContractError("Backup target must be a safe absolute non-symlink path.")
    unresolved = path
    resolved = path.resolve(strict=False)
    if unresolved != resolved:
        raise OperatorContractError("Backup target path must already be canonical.")
    for forbidden in forbidden_roots:
        root = forbidden.resolve(strict=False)
        if resolved == root or resolved.is_relative_to(root) or root.is_relative_to(resolved):
            raise OperatorContractError("Backup target overlaps a forbidden Product path.")
    if path.exists():
        if not path.is_dir():
            raise OperatorContractError("Backup target must be a directory.")
        metadata = path.stat(follow_symlinks=False)
        if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o022:
            raise OperatorContractError("Backup target ownership or mode is unsafe.")
        if must_be_empty and any(path.iterdir()):
            raise OperatorContractError("Backup target must be empty before initialization.")
    return path


def init_target(path: Path, forbidden_roots: list[Path]) -> dict[str, object]:
    target = _validate_target_path(path, forbidden_roots, must_be_empty=True)
    target.mkdir(parents=True, mode=0o700, exist_ok=True)
    marker = {
        "format": TARGET_FORMAT,
        "version": TARGET_VERSION,
        "target_id": str(uuid.uuid4()),
        "target_kind": "LOCAL_OR_MOUNTED_CUSTOMER_FILESYSTEM",
        "vendor_management_payload_allowed": False,
    }
    write_private_json(target / ".aibox-customer-backup-target.json", marker)
    (target / "restic").mkdir(mode=0o700)
    (target / "receipts").mkdir(mode=0o700)
    return marker


def load_json(path: Path, expected_keys: frozenset[str]) -> dict[str, object]:
    if path.is_symlink():
        raise OperatorContractError("JSON artifact path is a symlink.")
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            metadata = os.fstat(descriptor)
            raw = os.read(descriptor, MAX_JSON_BYTES + 1)
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise OperatorContractError("JSON artifact is unavailable.") from exc
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or stat.S_IMODE(metadata.st_mode) & 0o077
        or not 1 <= len(raw) <= MAX_JSON_BYTES
    ):
        raise OperatorContractError("JSON artifact metadata is invalid.")

    def reject_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise OperatorContractError("JSON artifact has a duplicate key.")
            result[key] = value
        return result

    try:
        parsed = json.loads(raw, object_pairs_hook=reject_duplicates)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError) as exc:
        raise OperatorContractError("JSON artifact is invalid.") from exc
    if not isinstance(parsed, dict) or set(parsed) != expected_keys or raw != canonical_json_bytes(parsed):
        raise OperatorContractError("JSON artifact violates its closed canonical contract.")
    return parsed


def validate_target(path: Path, forbidden_roots: list[Path]) -> dict[str, object]:
    target = _validate_target_path(path, forbidden_roots, must_be_empty=False)
    for child_name in ("restic", "receipts"):
        child = target / child_name
        if child.is_symlink() or not child.is_dir():
            raise OperatorContractError("Backup target structure is unsafe.")
        metadata = child.stat(follow_symlinks=False)
        if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o022:
            raise OperatorContractError("Backup target structure ownership or mode is unsafe.")
    marker = load_json(target / ".aibox-customer-backup-target.json", TARGET_KEYS)
    if (
        marker["format"] != TARGET_FORMAT
        or marker["version"] != TARGET_VERSION
        or marker["target_kind"] != "LOCAL_OR_MOUNTED_CUSTOMER_FILESYSTEM"
        or marker["vendor_management_payload_allowed"] is not False
    ):
        raise OperatorContractError("Backup target marker is invalid.")
    canonical_uuid(str(marker["target_id"]), "target_id")
    return marker


def write_release_metadata(args: argparse.Namespace) -> dict[str, object]:
    if SOURCE_SHA.fullmatch(args.source_commit_sha) is None:
        raise OperatorContractError("Source commit SHA is invalid.")
    files: list[dict[str, object]] = []
    for raw_path in args.file:
        path = Path(raw_path)
        size, digest = sha256_file(path)
        files.append({"path": raw_path, "size_bytes": size, "sha256": digest})
    value = {
        "format": "AI_BOX_RELEASE_METADATA",
        "version": 1,
        "source_commit_sha": args.source_commit_sha,
        "source_release": args.source_release,
        "schema_revision": args.schema_revision,
        "postgres_image": args.postgres_image,
        "keycloak_image": args.keycloak_image,
        "restic_image": args.restic_image,
        "dify_version": args.dify_version,
        "dify_commit": args.dify_commit,
        "files": sorted(files, key=lambda item: str(item["path"])),
    }
    write_private_json(Path(args.output), value)
    return value


def write_manifest(args: argparse.Namespace) -> dict[str, object]:
    for field in ("backup_run_id", "tenant_id", "deployment_id"):
        canonical_uuid(getattr(args, field), field)
    if SOURCE_SHA.fullmatch(args.source_commit_sha) is None:
        raise OperatorContractError("Source commit SHA is invalid.")
    dump_size, dump_sha = sha256_file(Path(args.product_dump))
    _, release_sha = sha256_file(Path(args.release_metadata))
    versions = sorted({item for item in args.required_key_version if re.fullmatch(r"[A-Za-z0-9_-]{1,32}", item)})
    if len(versions) != len(set(args.required_key_version)):
        raise OperatorContractError("Secret key version inventory is invalid.")
    value = {
        "format": BACKUP_FORMAT,
        "backup_version": BACKUP_VERSION,
        "backup_run_id": args.backup_run_id,
        "tenant_id": args.tenant_id,
        "deployment_id": args.deployment_id,
        "deployment_mode": args.deployment_mode,
        "created_at": args.created_at,
        "source_commit_sha": args.source_commit_sha,
        "source_release": args.source_release,
        "schema_revision": args.schema_revision,
        "product_postgres": {
            "path": "metadata/product.pgdump",
            "size_bytes": dump_size,
            "sha256": dump_sha,
            "pgqueuer_included": True,
        },
        "originals": {"authoritative": True, "path": "originals"},
        "keycloak": {
            "backup_mode": "COLD_VOLUME_SNAPSHOT",
            "image_reference": args.keycloak_image,
            "path": "keycloak-data",
        },
        "secret_recovery": {
            "ciphertext_in_product_db": True,
            "master_key_material_in_backup": False,
            "recovery_mode": "EXTERNAL_MASTER_KEY_REBIND",
            "required_key_versions": versions,
        },
        "release_metadata": {
            "path": "metadata/release-metadata.json",
            "sha256": release_sha,
        },
        "runtime": {
            "dify_backup_included": False,
            "runtime_rebuild_required": True,
        },
    }
    if set(value) != MANIFEST_KEYS:
        raise OperatorContractError("Backup manifest implementation is incomplete.")
    write_private_json(Path(args.output), value)
    return value


def write_receipt(args: argparse.Namespace) -> dict[str, object]:
    marker = validate_target(Path(args.target), [Path(item) for item in args.forbidden_root])
    manifest_size, manifest_sha = sha256_file(Path(args.manifest))
    if manifest_size > MAX_JSON_BYTES:
        raise OperatorContractError("Backup manifest is oversized.")
    value = {
        "format": RECEIPT_FORMAT,
        "version": 1,
        "backup_run_id": canonical_uuid(args.backup_run_id, "backup_run_id"),
        "target_id": marker["target_id"],
        "restic_version": args.restic_version,
        "restic_snapshot_id": args.restic_snapshot_id,
        "backup_manifest_sha256": manifest_sha,
        "source_commit_sha": args.source_commit_sha,
        "source_release": args.source_release,
        "finished_at": canonical_utc_now(),
        "restic_integrity_status": "PASS",
    }
    if set(value) != RECEIPT_KEYS or SHA256.fullmatch(args.restic_snapshot_id) is None:
        raise OperatorContractError("Backup receipt identity is invalid.")
    write_private_json(Path(args.target) / "receipts" / f"{args.backup_run_id}.json", value)
    return value


def validate_backup(args: argparse.Namespace) -> dict[str, object]:
    marker = validate_target(Path(args.target), [Path(item) for item in args.forbidden_root])
    receipt_path = Path(args.target) / "receipts" / f"{canonical_uuid(args.backup_run_id, 'backup_run_id')}.json"
    receipt = load_json(receipt_path, RECEIPT_KEYS)
    if (
        receipt["target_id"] != marker["target_id"]
        or receipt["restic_integrity_status"] != "PASS"
        or not isinstance(receipt["restic_version"], str)
        or not receipt["restic_version"].startswith("restic 0.18.1 ")
        or not isinstance(receipt["restic_snapshot_id"], str)
        or SHA256.fullmatch(receipt["restic_snapshot_id"]) is None
        or not isinstance(receipt["source_commit_sha"], str)
        or SOURCE_SHA.fullmatch(receipt["source_commit_sha"]) is None
    ):
        raise OperatorContractError("Backup receipt does not match its target.")
    manifest = load_json(Path(args.manifest), MANIFEST_KEYS)
    postgres_contract = manifest["product_postgres"]
    originals_contract = manifest["originals"]
    keycloak_contract = manifest["keycloak"]
    secret_contract = manifest["secret_recovery"]
    release_contract = manifest["release_metadata"]
    runtime_contract = manifest["runtime"]
    if (
        manifest["format"] != BACKUP_FORMAT
        or manifest["backup_version"] != BACKUP_VERSION
        or manifest["deployment_mode"] not in {"CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"}
        or not isinstance(postgres_contract, dict)
        or set(postgres_contract) != {"path", "size_bytes", "sha256", "pgqueuer_included"}
        or postgres_contract.get("path") != "metadata/product.pgdump"
        or postgres_contract.get("pgqueuer_included") is not True
        or not isinstance(originals_contract, dict)
        or originals_contract != {"authoritative": True, "path": "originals"}
        or not isinstance(keycloak_contract, dict)
        or set(keycloak_contract) != {"backup_mode", "image_reference", "path"}
        or keycloak_contract.get("backup_mode") != "COLD_VOLUME_SNAPSHOT"
        or keycloak_contract.get("path") != "keycloak-data"
        or not isinstance(secret_contract, dict)
        or set(secret_contract) != {
            "ciphertext_in_product_db", "master_key_material_in_backup",
            "recovery_mode", "required_key_versions",
        }
        or secret_contract.get("ciphertext_in_product_db") is not True
        or secret_contract.get("master_key_material_in_backup") is not False
        or secret_contract.get("recovery_mode") != "EXTERNAL_MASTER_KEY_REBIND"
        or not isinstance(secret_contract.get("required_key_versions"), list)
        or not isinstance(release_contract, dict)
        or set(release_contract) != {"path", "sha256"}
        or release_contract.get("path") != "metadata/release-metadata.json"
        or not isinstance(runtime_contract, dict)
        or runtime_contract != {"dify_backup_included": False, "runtime_rebuild_required": True}
    ):
        raise OperatorContractError("Backup manifest nested contract is invalid.")
    for field in UUID_FIELDS - {"target_id"}:
        canonical_uuid(str(manifest[field]), field)
    if SOURCE_SHA.fullmatch(str(manifest["source_commit_sha"])) is None:
        raise OperatorContractError("Backup manifest source identity is invalid.")
    for digest in (postgres_contract.get("sha256"), release_contract.get("sha256")):
        if not isinstance(digest, str) or SHA256.fullmatch(digest) is None:
            raise OperatorContractError("Backup manifest component digest is invalid.")
    if not isinstance(postgres_contract.get("size_bytes"), int) or postgres_contract["size_bytes"] <= 0:
        raise OperatorContractError("Backup manifest PostgreSQL size is invalid.")
    versions = secret_contract["required_key_versions"]
    if versions != sorted(set(versions)) or any(
        not isinstance(item, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,32}", item) is None
        for item in versions
    ):
        raise OperatorContractError("Backup manifest key-version inventory is invalid.")
    _, manifest_sha = sha256_file(Path(args.manifest))
    if (
        manifest["backup_run_id"] != args.backup_run_id
        or receipt["backup_run_id"] != args.backup_run_id
        or receipt["backup_manifest_sha256"] != manifest_sha
        or receipt["source_commit_sha"] != manifest["source_commit_sha"]
        or receipt["source_release"] != manifest["source_release"]
    ):
        raise OperatorContractError("Backup manifest and receipt identities do not match.")
    metadata_root = Path(args.manifest).parent
    dump_size, dump_sha = sha256_file(metadata_root / "product.pgdump")
    _, release_sha = sha256_file(metadata_root / "release-metadata.json")
    if (
        dump_size != postgres_contract["size_bytes"]
        or dump_sha != postgres_contract["sha256"]
        or release_sha != release_contract["sha256"]
    ):
        raise OperatorContractError("Restored backup component digest is invalid.")
    return {
        "backup_run_id": args.backup_run_id,
        "restic_snapshot_id": receipt["restic_snapshot_id"],
        "backup_manifest_sha256": manifest_sha,
        "tenant_id": manifest["tenant_id"],
        "deployment_id": manifest["deployment_id"],
        "deployment_mode": manifest["deployment_mode"],
        "source_commit_sha": manifest["source_commit_sha"],
        "source_release": manifest["source_release"],
        "schema_revision": manifest["schema_revision"],
        "policy_version": args.policy_version,
    }


def _validated_master_key(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9_-]{43}", value) is None:
        raise OperatorContractError("Recovery key material is malformed.")
    try:
        decoded = base64.b64decode(value + "=", altchars=b"-_", validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise OperatorContractError("Recovery key material is malformed.") from exc
    if len(decoded) != 32:
        raise OperatorContractError("Recovery key material has an invalid length.")
    return value


def render_recovery_env(manifest_path: Path, recovery_path: Path, output_path: Path) -> dict[str, str]:
    manifest = load_json(manifest_path, MANIFEST_KEYS)
    secret_contract = manifest.get("secret_recovery")
    if not isinstance(secret_contract, dict) or set(secret_contract) != {
        "ciphertext_in_product_db",
        "master_key_material_in_backup",
        "recovery_mode",
        "required_key_versions",
    }:
        raise OperatorContractError("Backup secret recovery contract is invalid.")
    required = secret_contract.get("required_key_versions")
    if (
        secret_contract.get("master_key_material_in_backup") is not False
        or secret_contract.get("recovery_mode") != "EXTERNAL_MASTER_KEY_REBIND"
        or not isinstance(required, list)
        or not 1 <= len(required) <= 32
        or required != sorted(set(required))
        or any(not isinstance(item, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,32}", item) is None for item in required)
    ):
        raise OperatorContractError("Backup required key inventory is invalid.")

    recovery = load_json(recovery_path, RECOVERY_KEYRING_KEYS)
    current = recovery.get("current_key_version")
    keys = recovery.get("keys")
    if (
        not isinstance(current, str)
        or re.fullmatch(r"[A-Za-z0-9_-]{1,32}", current) is None
        or not isinstance(keys, dict)
        or set(keys) != set(required)
        or current not in keys
        or len(keys) > 32
    ):
        raise OperatorContractError("Recovery keyring does not exactly cover the backup inventory.")
    validated = {version: _validated_master_key(value) for version, value in keys.items()}
    previous = {version: validated[version] for version in sorted(validated) if version != current}
    payload = (
        f"SECRETSTORE_MASTER_KEY={validated[current]}\n"
        f"SECRETSTORE_KEY_VERSION={current}\n"
        "SECRETSTORE_PREVIOUS_KEYS_JSON="
        + json.dumps(previous, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("ascii")
    write_private_bytes(output_path, payload)
    return {"status": "PASS"}


def validate_probe_receipts(probe_root: Path, restore_test_id: str) -> dict[str, dict[str, object]]:
    canonical_uuid(restore_test_id, "restore_test_id")
    if (
        not probe_root.is_absolute()
        or probe_root.is_symlink()
        or not probe_root.is_dir()
        or probe_root.resolve(strict=True) != probe_root
    ):
        raise OperatorContractError("Restore probe receipt directory is unsafe.")
    metadata = probe_root.stat(follow_symlinks=False)
    if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) & 0o077:
        raise OperatorContractError("Restore probe receipt directory ownership or mode is unsafe.")
    actual_names = {item.name for item in probe_root.iterdir()}
    if actual_names != set(REQUIRED_PROBE_RECEIPTS):
        raise OperatorContractError("Restore probe receipt set is incomplete or contains unknown files.")
    receipts: dict[str, dict[str, object]] = {}
    for filename, expected_type in REQUIRED_PROBE_RECEIPTS.items():
        receipt = load_json(probe_root / filename, PROBE_RECEIPT_KEYS)
        if (
            receipt["probe_type"] != expected_type
            or receipt["restore_test_id"] != restore_test_id
            or receipt["status"] != "PASS"
        ):
            raise OperatorContractError("Restore probe receipt identity or result is invalid.")
        validate_canonical_utc(receipt["completed_at"], "completed_at")
        receipts[expected_type] = receipt
    return receipts


def write_pass_result(args: argparse.Namespace) -> dict[str, object]:
    identity = validate_backup(args)
    restore_test_id = canonical_uuid(args.restore_test_id, "restore_test_id")
    validate_probe_receipts(Path(args.probe_root), restore_test_id)
    value: dict[str, object] = {
        "format": "AI_BOX_ACTUAL_RESTORE_TEST_RESULT",
        "version": 1,
        "restore_test_id": restore_test_id,
        **{key: identity[key] for key in (
            "backup_run_id", "tenant_id", "deployment_id", "deployment_mode", "source_commit_sha",
        )},
        "source_release": identity["source_release"],
        "policy_version": args.policy_version,
        "backup_manifest_sha256": identity["backup_manifest_sha256"],
        "restic_snapshot_id": identity["restic_snapshot_id"],
        "postgres_restore": "PASS",
        "schema_integrity": "PASS",
        "original_integrity": "PASS",
        "secret_rebind_probe": "PASS",
        "keycloak_restore": "PASS",
        "oidc_login_probe": "PASS",
        "gateway_health": "PASS",
        "product_authorization_probe": "PASS",
        "pgqueuer_state": "PASS",
        "line_replay_fence": "PASS",
        "runtime_backup_used": False,
        "runtime_rebuild_required": True,
        "runtime_rebuild_status": "REQUIRED_NOT_EXECUTED",
        "status": "PASS",
        "started_at": args.started_at,
        "finished_at": canonical_utc_now(),
    }
    if set(value) != RESULT_KEYS:
        raise OperatorContractError("Restore result implementation is incomplete.")
    output_root = Path(args.result_root)
    if not output_root.is_absolute() or output_root.is_symlink():
        raise OperatorContractError("Restore result root is unsafe.")
    output = output_root / restore_test_id / "result.json"
    write_private_json(output, value)
    return value


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    commands = result.add_subparsers(dest="command", required=True)
    handoff = commands.add_parser("validate-run-handoff")
    handoff.add_argument("--run-id", required=True)
    terminal = commands.add_parser("freeze-run-terminal")
    for name in ("run-id", "status", "integrity-check-status", "encryption-status"):
        terminal.add_argument(f"--{name}", required=True)
    terminal.add_argument("--size-bytes", type=int)
    for name in ("restore-point-id", "error-class", "error-code"):
        terminal.add_argument(f"--{name}")
    for name in ("init-target", "validate-target"):
        command = commands.add_parser(name)
        command.add_argument("target")
        command.add_argument("--forbidden-root", action="append", default=[])
    release = commands.add_parser("write-release-metadata")
    for name in (
        "output", "source-commit-sha", "source-release", "schema-revision",
        "postgres-image", "keycloak-image", "restic-image", "dify-version", "dify-commit",
    ):
        release.add_argument(f"--{name}", required=True)
    release.add_argument("--file", action="append", default=[])
    manifest = commands.add_parser("write-manifest")
    for name in (
        "output", "backup-run-id", "tenant-id", "deployment-id", "deployment-mode",
        "created-at", "source-commit-sha", "source-release", "schema-revision",
        "product-dump", "release-metadata", "keycloak-image",
    ):
        manifest.add_argument(f"--{name}", required=True)
    manifest.add_argument("--required-key-version", action="append", default=[])
    receipt = commands.add_parser("write-receipt")
    for name in (
        "target", "manifest", "backup-run-id", "restic-version", "restic-snapshot-id",
        "source-commit-sha", "source-release",
    ):
        receipt.add_argument(f"--{name}", required=True)
    receipt.add_argument("--forbidden-root", action="append", default=[])
    validate = commands.add_parser("validate-backup")
    for name in ("target", "manifest", "backup-run-id", "policy-version"):
        validate.add_argument(f"--{name}", required=True)
    validate.add_argument("--forbidden-root", action="append", default=[])
    recovery = commands.add_parser("render-recovery-env")
    for name in ("manifest", "recovery-keyring", "output"):
        recovery.add_argument(f"--{name}", required=True)
    result_parser = commands.add_parser("finalize-result")
    for name in (
        "target", "manifest", "backup-run-id", "policy-version", "restore-test-id",
        "started-at", "result-root",
    ):
        result_parser.add_argument(f"--{name}", required=True)
    result_parser.add_argument("--probe-root", required=True)
    result_parser.add_argument("--forbidden-root", action="append", default=[])
    return result


def main() -> int:
    args = parser().parse_args()
    try:
        if args.command == "validate-run-handoff":
            frozen = read_backup_run_handoff(args.run_id)
            value = {"backup_run_id": frozen["backup_run_id"], "status": frozen["status"]}
        elif args.command == "freeze-run-terminal":
            frozen = freeze_backup_run_terminal(args.run_id, {
                key: getattr(args, key) for key in ("status", "size_bytes", "restore_point_id",
                    "integrity_check_status", "encryption_status", "error_class", "error_code")
            })
            value = {"backup_run_id": frozen["backup_run_id"], "status": frozen["status"]}
        elif args.command == "init-target":
            value = init_target(Path(args.target), [Path(item) for item in args.forbidden_root])
        elif args.command == "validate-target":
            value = validate_target(Path(args.target), [Path(item) for item in args.forbidden_root])
        elif args.command == "write-release-metadata":
            value = write_release_metadata(args)
        elif args.command == "write-manifest":
            value = write_manifest(args)
        elif args.command == "write-receipt":
            value = write_receipt(args)
        elif args.command == "validate-backup":
            value = validate_backup(args)
        elif args.command == "render-recovery-env":
            value = render_recovery_env(
                Path(args.manifest), Path(args.recovery_keyring), Path(args.output)
            )
        else:
            value = write_pass_result(args)
    except OperatorContractError as exc:
        print(f"BACKUP_CONTRACT_DENIED:{type(exc).__name__}", file=sys.stderr)
        return 2
    print(canonical_json_bytes(value).decode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
