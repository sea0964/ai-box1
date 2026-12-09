from __future__ import annotations

import hashlib
import json
import stat
import tempfile
import uuid
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import PurePosixPath
from typing import BinaryIO, Iterator, Mapping, Sequence

from sqlalchemy.orm import Session

from app.models import ComplianceEvidenceRecord, Event


CUSTOMER_EXPORT_FORMAT = "AI_BOX_CUSTOMER_DATA_EXPORT"
USAGE_EVIDENCE_FORMAT = "AI_BOX_USAGE_EVIDENCE"
ARTIFACT_SCHEMA_VERSION = 1
STREAM_CHUNK_SIZE = 1024 * 1024
CUSTOMER_EXPORT_MANIFEST_KEYS = frozenset(
    {
        "format", "export_version", "schema_version", "export_id", "tenant_id",
        "deployment_id", "scope", "generated_at", "source_commit_sha", "source_release",
        "data_categories", "object_counts", "entries", "exclusions", "rebind_required",
        "secret_recovery_material_included", "secret_rebind_required",
        "runtime_state_included", "runtime_rebuild_required",
    }
)


class ArtifactGenerationError(RuntimeError):
    pass


class ReleaseIdentityUnavailable(ArtifactGenerationError):
    pass


def require_release_identity(*, source_commit_sha: str | None, release_version: str) -> str:
    if source_commit_sha is None or not release_version.strip():
        raise ReleaseIdentityUnavailable("Release identity is unavailable.")
    return source_commit_sha


def _json_default(value: object) -> object:
    if isinstance(value, (uuid.UUID, date, datetime)):
        if isinstance(value, datetime) and value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.isoformat() if not isinstance(value, uuid.UUID) else str(value)
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"Unsupported canonical JSON value: {type(value).__name__}")


def canonical_json_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        default=_json_default,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def canonical_ndjson(rows: Sequence[Mapping[str, object]]) -> bytes:
    if not rows:
        return b""
    return b"".join(canonical_json_bytes(row) + b"\n" for row in rows)


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def safe_zip_info(path: str) -> zipfile.ZipInfo:
    _validate_archive_path(path)
    info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | 0o600) << 16
    return info


def _validate_archive_path(path: str) -> None:
    pure = PurePosixPath(path)
    if not path or pure.is_absolute() or ".." in pure.parts or "." in pure.parts:
        raise ArtifactGenerationError("Archive entry path is unsafe.")
    if path.endswith("/") or "\\" in path:
        raise ArtifactGenerationError("Archive entry path is unsafe.")


@dataclass(frozen=True)
class ArtifactEntry:
    path: str
    size_bytes: int
    sha256: str

    def as_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


@dataclass
class DownloadArtifact:
    artifact_id: uuid.UUID
    media_type: str
    filename: str
    size_bytes: int
    sha256: str
    generated_at: datetime
    deployment_id: uuid.UUID
    stream: BinaryIO

    def iter_bytes(self, chunk_size: int = STREAM_CHUNK_SIZE) -> Iterator[bytes]:
        try:
            self.stream.seek(0)
            while True:
                chunk = self.stream.read(chunk_size)
                if not chunk:
                    break
                yield chunk
        finally:
            self.close()

    def close(self) -> None:
        if not self.stream.closed:
            self.stream.close()


def new_anonymous_spool() -> BinaryIO:
    return tempfile.TemporaryFile(mode="w+b")


def write_zip_bytes(
    archive: zipfile.ZipFile,
    *,
    path: str,
    payload: bytes,
) -> ArtifactEntry:
    archive.writestr(safe_zip_info(path), payload)
    return ArtifactEntry(path=path, size_bytes=len(payload), sha256=sha256_bytes(payload))


def verify_customer_export_zip(
    stream: BinaryIO,
    *,
    expected_entries: Sequence[ArtifactEntry],
    expected_manifest: Mapping[str, object],
) -> tuple[int, str]:
    expected = {entry.path: entry for entry in expected_entries}
    if len(expected) != len(expected_entries):
        raise ArtifactGenerationError("Archive contains duplicate expected entries.")
    expected_names = set(expected) | {"manifest.json"}
    stream.seek(0)
    try:
        with zipfile.ZipFile(stream, "r") as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            if len(names) != len(set(names)) or set(names) != expected_names:
                raise ArtifactGenerationError("Archive entry set is invalid.")
            for info in infos:
                _validate_archive_path(info.filename)
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode) or info.is_dir():
                    raise ArtifactGenerationError("Archive entry type is invalid.")
                if info.filename == "manifest.json":
                    continue
                digest = hashlib.sha256()
                size_bytes = 0
                with archive.open(info, "r") as source:
                    while True:
                        chunk = source.read(STREAM_CHUNK_SIZE)
                        if not chunk:
                            break
                        size_bytes += len(chunk)
                        digest.update(chunk)
                entry = expected[info.filename]
                if size_bytes != entry.size_bytes or digest.hexdigest() != entry.sha256:
                    raise ArtifactGenerationError("Archive entry digest is invalid.")
            try:
                manifest_payload = archive.read("manifest.json")
                if len(manifest_payload) > 1024 * 1024:
                    raise ArtifactGenerationError("Archive manifest is oversized.")
                manifest = json.loads(manifest_payload)
            except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ArtifactGenerationError("Archive manifest is invalid.") from exc
            if (
                not isinstance(manifest, dict)
                or set(manifest) != CUSTOMER_EXPORT_MANIFEST_KEYS
                or manifest != expected_manifest
                or manifest_payload != canonical_json_bytes(manifest)
            ):
                raise ArtifactGenerationError("Archive manifest closed contract is invalid.")
            expected_entry_contract = [entry.as_dict() for entry in expected_entries]
            if manifest.get("entries") != expected_entry_contract:
                raise ArtifactGenerationError("Archive manifest entry contract is invalid.")
            recomputed_counts: dict[str, int] = {}
            for entry in expected_entries:
                if entry.path.startswith("data/") and entry.path.endswith(".ndjson"):
                    category = entry.path.removeprefix("data/").removesuffix(".ndjson")
                    payload = archive.read(entry.path)
                    if payload and not payload.endswith(b"\n"):
                        raise ArtifactGenerationError("Archive NDJSON framing is invalid.")
                    recomputed_counts[category] = payload.count(b"\n")
                elif entry.path.startswith("originals/"):
                    recomputed_counts["originals"] = recomputed_counts.get("originals", 0) + 1
            recomputed_counts.setdefault("originals", 0)
            if (
                manifest.get("object_counts") != recomputed_counts
                or manifest.get("data_categories") != sorted(recomputed_counts)
            ):
                raise ArtifactGenerationError("Archive manifest counts are invalid.")
            if archive.testzip() is not None:
                raise ArtifactGenerationError("Archive CRC validation failed.")
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        if isinstance(exc, ArtifactGenerationError):
            raise
        raise ArtifactGenerationError("Archive validation failed.") from exc

    stream.seek(0, 2)
    size_bytes = stream.tell()
    stream.seek(0)
    digest = hashlib.sha256()
    while True:
        chunk = stream.read(STREAM_CHUNK_SIZE)
        if not chunk:
            break
        digest.update(chunk)
    stream.seek(0)
    return size_bytes, digest.hexdigest()


def record_generated_artifact(
    db: Session,
    *,
    evidence_type: str,
    artifact_id: uuid.UUID,
    artifact_sha256: str,
    tenant_id: uuid.UUID,
    deployment_id: uuid.UUID,
    actor_id: uuid.UUID,
    policy_version: str,
    source_commit_sha: str,
    release_version: str,
    generated_at: datetime,
    reauth_intent_id: uuid.UUID | None = None,
) -> ComplianceEvidenceRecord:
    evidence_record_id = uuid.uuid4()
    evidence = ComplianceEvidenceRecord(
        evidence_record_id=evidence_record_id,
        tenant_id=tenant_id,
        deployment_id=deployment_id,
        evidence_type=evidence_type,
        policy_version=policy_version,
        source_commit_sha=source_commit_sha,
        release_version=release_version,
        artifact_sha256=artifact_sha256,
        evidence_ref=f"{evidence_type}:{artifact_id}",
        evidence_date=generated_at.date(),
        valid_until=None,
        verified_at=generated_at,
    )
    event_prefix = (
        "customer_data_export" if evidence_type == "CUSTOMER_DATA_EXPORT" else "usage_evidence"
    )
    db.add(evidence)
    db.add(
        Event(
            event_type=f"{event_prefix}.generated",
            occurred_at=generated_at,
            tenant_id=tenant_id,
            deployment_id=deployment_id,
            actor_type="USER",
            actor_id=actor_id,
            source=f"gateway.{event_prefix}",
            severity="INFO",
            sensitivity="STANDARD",
            resource_type="artifact",
            resource_id=str(artifact_id),
            trace_id=str(reauth_intent_id) if reauth_intent_id else None,
            correlation_id=uuid.uuid4().hex,
            payload={
                "operation": event_prefix,
                "result": "GENERATED",
                "artifact_id": str(artifact_id),
                "evidence_record_id": str(evidence_record_id),
                "source_commit_sha": source_commit_sha,
                "release_version": release_version,
                **({"reauth_intent_id": str(reauth_intent_id)} if reauth_intent_id else {}),
            },
        )
    )
    return evidence


def record_artifact_outcome(
    db: Session,
    *,
    event_prefix: str,
    result: str,
    tenant_id: uuid.UUID,
    actor_id: uuid.UUID,
    deployment_id: uuid.UUID | None = None,
    trace_id: uuid.UUID | None = None,
) -> None:
    occurred_at = datetime.now(timezone.utc)
    db.add(
        Event(
            event_type=f"{event_prefix}.{result.lower()}",
            occurred_at=occurred_at,
            tenant_id=tenant_id,
            deployment_id=deployment_id,
            actor_type="USER",
            actor_id=actor_id,
            source=f"gateway.{event_prefix}",
            severity="WARNING",
            sensitivity="STANDARD",
            resource_type="tenant" if deployment_id is None else "deployment",
            resource_id=str(tenant_id if deployment_id is None else deployment_id),
            trace_id=str(trace_id) if trace_id else None,
            correlation_id=uuid.uuid4().hex,
            payload={"operation": event_prefix, "result": result},
        )
    )
