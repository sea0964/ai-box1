from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import ContextManager, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.evidence_normalizer import (
    EvidenceChunk,
    EvidenceNormalizationError,
    EvidenceNormalizer,
    NormalizationErrorCode,
)
from app.background_jobs import RuntimeIngestionProcessFailed
from app.compliance_service import (
    ComplianceContextUnavailable,
    ComplianceService,
    ModelCapabilityUnavailable,
)
from app.config import DeploymentMode
from app.knowledge_permission_scope import KnowledgePermissionScopeService
from app.models import (
    CitationEvidenceMapping,
    Document,
    DocumentVersion,
    Event,
    KnowledgeAclEntry,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    KnowledgeSourceItem,
    KnowledgeSourceSyncState,
    TenantMembership,
    UploadedFile,
    secret_records,
)
from app.original_file_store import OriginalFileStore
from app.runtime_adapter import (
    KnowledgeRuntimeAdapter,
    RuntimeAdapterError,
    RuntimeAdapterErrorCode,
    RuntimeIngestRequest,
    RuntimeIngestResult,
    RuntimeRetrievalCandidate,
    RuntimeRetrievalRequest,
)


logger = logging.getLogger(__name__)
_COPY_CHUNK_SIZE = 1024 * 1024


def _normalized_identifier(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError("identifier must not be empty")
    return normalized


class RuntimeIngestionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: UUID
    document_version_id: UUID
    runtime_type: str = Field(min_length=1, max_length=64)
    runtime_generation_id: str = Field(min_length=1, max_length=255)
    runtime_dataset_id: str = Field(min_length=1, max_length=255)

    @field_validator("runtime_type")
    @classmethod
    def normalize_runtime_type(cls, value: str) -> str:
        return _normalized_identifier(value).upper()

    _normalize_runtime_generation_id = field_validator("runtime_generation_id")(
        _normalized_identifier
    )
    _normalize_runtime_dataset_id = field_validator("runtime_dataset_id")(
        _normalized_identifier
    )


class ExternalSourceRuntimeReconcileGuard(BaseModel):
    """Exact Product graph expected during an external Runtime rebuild."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: UUID
    knowledge_base_id: UUID
    source_id: UUID
    source_type: Literal["GOOGLE_DRIVE", "NAS_SMB"]
    source_credential_ref: UUID
    source_credential_metadata_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_item_mapping_id: UUID
    source_sync_state_id: UUID
    source_scope_kind: str = Field(min_length=1, max_length=64)
    source_scope_ref: str = Field(min_length=1, max_length=255)
    source_sync_generation: int = Field(ge=0)
    source_change_cursor_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_path: str = Field(min_length=1, max_length=2048)
    source_modified_at: datetime
    media_type: str = Field(min_length=1, max_length=255)
    acl_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    previous_runtime_mapping_id: UUID
    citation_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    document_id: UUID
    document_version_id: UUID
    source_version: str = Field(min_length=1, max_length=255)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    runtime_binding_id: UUID
    runtime_credential_ref: UUID
    runtime_credential_metadata_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    runtime_type: str = Field(min_length=1, max_length=64)
    runtime_generation_id: str = Field(min_length=1, max_length=255)
    runtime_dataset_id: str = Field(min_length=1, max_length=255)

    @field_validator("runtime_type")
    @classmethod
    def normalize_runtime_type(cls, value: str) -> str:
        return _normalized_identifier(value).upper()

    _normalize_source_version = field_validator("source_version")(
        _normalized_identifier
    )
    _normalize_source_scope_kind = field_validator("source_scope_kind")(
        _normalized_identifier
    )
    _normalize_source_scope_ref = field_validator("source_scope_ref")(
        _normalized_identifier
    )
    _normalize_source_path = field_validator("source_path")(_normalized_identifier)
    _normalize_media_type = field_validator("media_type")(_normalized_identifier)
    _normalize_runtime_generation_id = field_validator("runtime_generation_id")(
        _normalized_identifier
    )
    _normalize_runtime_dataset_id = field_validator("runtime_dataset_id")(
        _normalized_identifier
    )


@dataclass(frozen=True)
class RuntimeIngestionResult:
    runtime_mapping_id: UUID
    document_version_id: UUID
    runtime_document_id: str
    segment_count: int
    runtime_mapping_status: Literal["BUILDING", "READY"] = "BUILDING"
    product_status: Literal["PROCESSING", "READY"] = "PROCESSING"


class RuntimeIngestionRejectCode(StrEnum):
    TARGET_NOT_FOUND = "TARGET_NOT_FOUND"
    ALREADY_BUILDING = "ALREADY_BUILDING"
    INVALID_TARGET_STATE = "INVALID_TARGET_STATE"


_REJECTION_MESSAGES = {
    RuntimeIngestionRejectCode.TARGET_NOT_FOUND: "Runtime ingestion target is unavailable.",
    RuntimeIngestionRejectCode.ALREADY_BUILDING: "Runtime ingestion is already in progress.",
    RuntimeIngestionRejectCode.INVALID_TARGET_STATE: "Runtime ingestion target state is invalid.",
}


class RuntimeIngestionRejected(RuntimeError):
    def __init__(self, code: RuntimeIngestionRejectCode) -> None:
        self.code = code
        super().__init__(_REJECTION_MESSAGES[code])


class RuntimeIngestionFailed(RuntimeIngestionProcessFailed):
    def __init__(self, code: str, runtime_mapping_id: UUID) -> None:
        super().__init__(code)
        self.runtime_mapping_id = runtime_mapping_id


class RuntimeIngestionPersistenceError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Runtime ingestion state could not be persisted.")


class _StageFailure(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("Runtime ingestion stage failed.")


@dataclass(frozen=True)
class _UploadReplayGuard:
    product_snapshot: str
    authority_snapshot: str
    citation_snapshot: str
    evidence_fingerprint: str
    citation_fingerprint: str
    citation_count: int


@dataclass(frozen=True)
class _ClaimedTarget:
    mapping_id: UUID
    tenant_id: UUID
    knowledge_base_id: UUID
    document_id: UUID
    document_version_id: UUID
    storage_key: str | None
    media_type: str
    expected_size: int
    expected_sha256: str
    document_content_hash: str | None
    product_status: Literal["PROCESSING", "READY"]
    persisted_runtime_document_id: str | None = None
    persisted_segment_count: int | None = None
    upload_replay_guard: _UploadReplayGuard | None = None


@contextmanager
def _materialized_original(
    *,
    file_store: OriginalFileStore,
    storage_key: str,
    expected_size: int,
    expected_sha256: str,
    scratch_directory: Path,
) -> Iterator[Path]:
    try:
        scratch_root = scratch_directory.resolve(strict=True)
        if not scratch_root.is_dir():
            raise OSError("scratch path is not a directory")
        descriptor, temporary_name = tempfile.mkstemp(
            dir=scratch_root,
            prefix=".aibox-normalize-",
            suffix=".original",
        )
    except Exception:
        raise _StageFailure("SCRATCH:UNAVAILABLE") from None

    temporary_path = Path(temporary_name)
    source = None
    try:
        try:
            os.fchmod(descriptor, 0o600)
        except OSError:
            raise _StageFailure("SCRATCH:UNAVAILABLE") from None
        try:
            source = file_store.open(storage_key)
            digest = hashlib.sha256()
            actual_size = 0
            with os.fdopen(descriptor, "wb") as destination:
                descriptor = -1
                while True:
                    chunk = source.read(_COPY_CHUNK_SIZE)
                    if not chunk:
                        break
                    if not isinstance(chunk, bytes):
                        raise TypeError("original stream must return bytes")
                    actual_size += len(chunk)
                    if actual_size > expected_size:
                        raise _StageFailure("ORIGINAL:INTEGRITY")
                    digest.update(chunk)
                    destination.write(chunk)
                destination.flush()
        except _StageFailure:
            raise
        except Exception:
            raise _StageFailure("ORIGINAL:UNAVAILABLE") from None
        finally:
            if source is not None:
                try:
                    source.close()
                except Exception:
                    pass

        if actual_size != expected_size or digest.hexdigest() != expected_sha256:
            raise _StageFailure("ORIGINAL:INTEGRITY")
        yield temporary_path
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            logger.error("runtime ingestion scratch cleanup failed")


@contextmanager
def _validated_external_material(
    *,
    original_path: Path,
    expected_size: int,
    expected_sha256: str,
) -> Iterator[Path]:
    try:
        path = original_path.resolve(strict=True)
        if not path.is_file():
            raise OSError("external material is not a regular file")
        digest = hashlib.sha256()
        actual_size = 0
        with path.open("rb") as source:
            while True:
                chunk = source.read(_COPY_CHUNK_SIZE)
                if not chunk:
                    break
                actual_size += len(chunk)
                if actual_size > expected_size:
                    raise _StageFailure("ORIGINAL:INTEGRITY")
                digest.update(chunk)
    except _StageFailure:
        raise
    except Exception:
        raise _StageFailure("ORIGINAL:UNAVAILABLE") from None
    if actual_size != expected_size or digest.hexdigest() != expected_sha256:
        raise _StageFailure("ORIGINAL:INTEGRITY")
    yield path


def _validate_ingest_result(
    chunks: Sequence[EvidenceChunk],
    result: RuntimeIngestResult,
) -> None:
    if not isinstance(result, RuntimeIngestResult) or len(result.segments) != len(chunks):
        raise _StageFailure("RUNTIME_RESULT:INVALID")
    for expected_position, (chunk, segment) in enumerate(
        zip(chunks, result.segments, strict=True),
        start=1,
    ):
        if (
            segment.position != expected_position
            or segment.content_hash != chunk.content_hash
        ):
            raise _StageFailure("RUNTIME_RESULT:INVALID")


def _evidence_fingerprint(chunks: Sequence[EvidenceChunk]) -> str:
    canonical = sorted(
        (
            {
                "locator_json": chunk.locator.model_dump(mode="json"),
                "content_hash": chunk.content_hash,
            }
            for chunk in chunks
        ),
        key=lambda item: json.dumps(
            item,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ),
    )
    return hashlib.sha256(
        json.dumps(
            canonical,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")
    ).hexdigest()


def _persisted_evidence_fingerprint(
    citations: Sequence[CitationEvidenceMapping],
) -> str:
    canonical = sorted(
        (
            {
                "locator_json": citation.locator_json,
                "content_hash": citation.content_hash,
            }
            for citation in citations
        ),
        key=lambda item: json.dumps(
            item,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ),
    )
    return hashlib.sha256(
        json.dumps(
            canonical,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")
    ).hexdigest()


def _persisted_citation_fingerprint(
    citations: Sequence[CitationEvidenceMapping],
) -> str:
    canonical = [
        {
            "runtime_segment_id": citation.runtime_segment_id,
            "locator_json": citation.locator_json,
            "content_hash": citation.content_hash,
        }
        for citation in sorted(citations, key=lambda item: item.runtime_segment_id)
    ]
    return hashlib.sha256(
        json.dumps(
            canonical,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")
    ).hexdigest()


def _secret_metadata_fingerprint(row: Mapping[str, object]) -> str:
    canonical = {
        "secret_id": str(row["secret_id"]),
        "secret_type": str(row["secret_type"]),
        "status": str(row["status"]),
        "key_version": str(row["key_version"]),
        "created_at": row["created_at"].isoformat(),
        "updated_at": row["updated_at"].isoformat(),
    }
    return hashlib.sha256(
        json.dumps(
            canonical,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")
    ).hexdigest()


class RuntimeIngestionService:
    @staticmethod
    def _validate_retry_policy(
        activation_probe_attempts: int,
        activation_poll_interval_seconds: float,
    ) -> None:
        if (
            not isinstance(activation_probe_attempts, int)
            or isinstance(activation_probe_attempts, bool)
            or activation_probe_attempts < 1
            or not isinstance(activation_poll_interval_seconds, (int, float))
            or isinstance(activation_poll_interval_seconds, bool)
            or not 0 <= activation_poll_interval_seconds <= 30
        ):
            raise ValueError("activation probe retry policy is invalid")

    @staticmethod
    def process(
        db: Session,
        *,
        request: RuntimeIngestionRequest,
        file_store: OriginalFileStore,
        normalizer: EvidenceNormalizer,
        runtime_adapter: KnowledgeRuntimeAdapter,
        scratch_directory: Path,
        configured_deployment_mode: DeploymentMode = "CUSTOMER_OWNED_CLOUD_PRIVATE",
        app_version: str = "0.1.0",
        source_commit_sha: str | None = None,
        recover_stalled_attempt: bool = False,
        replay_active_ready: bool = False,
        activation_probe_attempts: int = 5,
        activation_poll_interval_seconds: float = 1.0,
    ) -> RuntimeIngestionResult:
        RuntimeIngestionService._validate_retry_policy(
            activation_probe_attempts,
            activation_poll_interval_seconds,
        )

        target = RuntimeIngestionService._claim(
            db,
            request,
            recover_stalled_attempt=recover_stalled_attempt,
            replay_active_ready=replay_active_ready,
        )
        if isinstance(target, RuntimeIngestionResult):
            return target

        if target.storage_key is None:
            raise RuntimeIngestionPersistenceError
        materialized = _materialized_original(
            file_store=file_store,
            storage_key=target.storage_key,
            expected_size=target.expected_size,
            expected_sha256=target.expected_sha256,
            scratch_directory=scratch_directory,
        )
        return RuntimeIngestionService._process_claimed(
            db,
            request=request,
            target=target,
            materialized=materialized,
            normalizer=normalizer,
            runtime_adapter=runtime_adapter,
            configured_deployment_mode=configured_deployment_mode,
            app_version=app_version,
            source_commit_sha=source_commit_sha,
            activation_probe_attempts=activation_probe_attempts,
            activation_poll_interval_seconds=activation_poll_interval_seconds,
        )

    @staticmethod
    def process_external_material(
        db: Session,
        *,
        request: RuntimeIngestionRequest,
        original_path: Path,
        media_type: str,
        expected_size: int,
        expected_sha256: str,
        normalizer: EvidenceNormalizer,
        runtime_adapter: KnowledgeRuntimeAdapter,
        configured_deployment_mode: DeploymentMode = "CUSTOMER_OWNED_CLOUD_PRIVATE",
        app_version: str = "0.1.0",
        source_commit_sha: str | None = None,
        recover_stalled_attempt: bool = False,
        activation_probe_attempts: int = 5,
        activation_poll_interval_seconds: float = 1.0,
        reconcile_guard: ExternalSourceRuntimeReconcileGuard | None = None,
    ) -> RuntimeIngestionResult:
        RuntimeIngestionService._validate_retry_policy(
            activation_probe_attempts,
            activation_poll_interval_seconds,
        )
        normalized_media_type = media_type.strip()
        if (
            not normalized_media_type
            or len(normalized_media_type) > 255
            or isinstance(expected_size, bool)
            or not isinstance(expected_size, int)
            or expected_size < 0
            or not isinstance(expected_sha256, str)
            or len(expected_sha256) != 64
            or any(character not in "0123456789abcdef" for character in expected_sha256)
        ):
            raise ValueError("external material metadata is invalid")
        target = RuntimeIngestionService._claim(
            db,
            request,
            recover_stalled_attempt=recover_stalled_attempt,
            external_material=(normalized_media_type, expected_size, expected_sha256),
            reconcile_guard=reconcile_guard,
        )
        if isinstance(target, RuntimeIngestionResult):
            return target
        materialized = _validated_external_material(
            original_path=original_path,
            expected_size=expected_size,
            expected_sha256=expected_sha256,
        )
        return RuntimeIngestionService._process_claimed(
            db,
            request=request,
            target=target,
            materialized=materialized,
            normalizer=normalizer,
            runtime_adapter=runtime_adapter,
            configured_deployment_mode=configured_deployment_mode,
            app_version=app_version,
            source_commit_sha=source_commit_sha,
            activation_probe_attempts=activation_probe_attempts,
            activation_poll_interval_seconds=activation_poll_interval_seconds,
            reconcile_guard=reconcile_guard,
        )

    @staticmethod
    def _process_claimed(
        db: Session,
        *,
        request: RuntimeIngestionRequest,
        target: _ClaimedTarget,
        materialized: ContextManager[Path],
        normalizer: EvidenceNormalizer,
        runtime_adapter: KnowledgeRuntimeAdapter,
        configured_deployment_mode: DeploymentMode,
        app_version: str,
        source_commit_sha: str | None,
        activation_probe_attempts: int,
        activation_poll_interval_seconds: float,
        reconcile_guard: ExternalSourceRuntimeReconcileGuard | None = None,
    ) -> RuntimeIngestionResult:

        runtime_document_id = target.persisted_runtime_document_id

        try:
            try:
                ComplianceService.require_model_capability(
                    db,
                    tenant_id=target.tenant_id,
                    configured_deployment_mode=configured_deployment_mode,
                    app_version=app_version,
                    source_commit_sha=source_commit_sha,
                )
            except (ComplianceContextUnavailable, ModelCapabilityUnavailable):
                raise _StageFailure("MODEL_COMPLIANCE:BLOCKED") from None
            if target.document_content_hash != target.expected_sha256:
                raise _StageFailure("ORIGINAL:INTEGRITY")
            with materialized as original_path:
                chunks = RuntimeIngestionService._normalize(
                    normalizer,
                    original_path=original_path,
                    media_type=target.media_type,
                    document_version_id=target.document_version_id,
                )
            if (
                reconcile_guard is not None
                and _evidence_fingerprint(chunks)
                != reconcile_guard.evidence_fingerprint
            ):
                raise _StageFailure("EVIDENCE:DRIFT")
            if (
                target.upload_replay_guard is not None
                and _evidence_fingerprint(chunks)
                != target.upload_replay_guard.evidence_fingerprint
            ):
                raise _StageFailure("EVIDENCE:DRIFT")
            if target.persisted_runtime_document_id is None:
                ingest_result = RuntimeIngestionService._ingest(
                    runtime_adapter,
                    RuntimeIngestRequest(
                        runtime_dataset_id=request.runtime_dataset_id,
                        runtime_mapping_id=target.mapping_id,
                        document_version_id=target.document_version_id,
                        chunks=chunks,
                    ),
                )
                runtime_document_id = ingest_result.runtime_document_id
                _validate_ingest_result(chunks, ingest_result)
                RuntimeIngestionService._persist_success(
                    db,
                    request=request,
                    target=target,
                    chunks=chunks,
                    ingest_result=ingest_result,
                )
                segment_count = len(ingest_result.segments)
            else:
                RuntimeIngestionService._validate_recovered_evidence(
                    db,
                    target=target,
                    chunks=chunks,
                )
                segment_count = target.persisted_segment_count or 0

            if runtime_document_id is None:
                raise _StageFailure("RUNTIME_VALIDATION:INTEGRITY")

            RuntimeIngestionService._probe_and_validate(
                db,
                request=request,
                target=target,
                chunks=chunks,
                runtime_adapter=runtime_adapter,
                attempts=activation_probe_attempts,
                poll_interval_seconds=float(activation_poll_interval_seconds),
            )
            RuntimeIngestionService._activate(
                db,
                request=request,
                target=target,
                segment_count=segment_count,
                reconcile_guard=reconcile_guard,
            )
            return RuntimeIngestionResult(
                runtime_mapping_id=target.mapping_id,
                document_version_id=target.document_version_id,
                runtime_document_id=runtime_document_id,
                segment_count=segment_count,
                runtime_mapping_status="READY",
                product_status="READY",
            )
        except _StageFailure as failure:
            if runtime_document_id is not None:
                RuntimeIngestionService._retire_best_effort(
                    runtime_adapter,
                    runtime_dataset_id=request.runtime_dataset_id,
                    runtime_document_id=runtime_document_id,
                )
            RuntimeIngestionService._mark_failed(
                db,
                target=target,
                code=failure.code,
                runtime_document_id=runtime_document_id,
            )
            raise RuntimeIngestionFailed(failure.code, target.mapping_id) from None

    @staticmethod
    def _claim(
        db: Session,
        request: RuntimeIngestionRequest,
        *,
        recover_stalled_attempt: bool = False,
        replay_active_ready: bool = False,
        external_material: tuple[str, int, str] | None = None,
        reconcile_guard: ExternalSourceRuntimeReconcileGuard | None = None,
    ) -> _ClaimedTarget | RuntimeIngestionResult:
        try:
            if external_material is None:
                row = db.execute(
                    select(DocumentVersion, Document, UploadedFile, KnowledgeBase)
                    .join(Document, Document.document_id == DocumentVersion.document_id)
                    .join(
                        UploadedFile,
                        UploadedFile.document_version_id
                        == DocumentVersion.document_version_id,
                    )
                    .join(
                        KnowledgeBase,
                        KnowledgeBase.knowledge_base_id == Document.knowledge_base_id,
                    )
                    .where(
                        DocumentVersion.document_version_id
                        == request.document_version_id,
                        Document.tenant_id == request.tenant_id,
                        UploadedFile.tenant_id == request.tenant_id,
                        UploadedFile.deleted_at.is_(None),
                        Document.lifecycle_status == "ACTIVE",
                        KnowledgeBase.tenant_id == request.tenant_id,
                        KnowledgeBase.status == "ACTIVE",
                    )
                    .with_for_update(of=(DocumentVersion, Document))
                ).one_or_none()
            else:
                row = db.execute(
                    select(DocumentVersion, Document, KnowledgeBase)
                    .join(Document, Document.document_id == DocumentVersion.document_id)
                    .join(
                        KnowledgeBase,
                        KnowledgeBase.knowledge_base_id == Document.knowledge_base_id,
                    )
                    .where(
                        DocumentVersion.document_version_id
                        == request.document_version_id,
                        Document.tenant_id == request.tenant_id,
                        Document.source_id.is_not(None),
                        Document.lifecycle_status == "ACTIVE",
                        KnowledgeBase.tenant_id == request.tenant_id,
                        KnowledgeBase.status == "ACTIVE",
                    )
                    .with_for_update(of=(DocumentVersion, Document))
                ).one_or_none()
            if row is None:
                db.rollback()
                raise RuntimeIngestionRejected(
                    RuntimeIngestionRejectCode.TARGET_NOT_FOUND
                )

            if external_material is None:
                version, document, uploaded, knowledge_base = row
                storage_key = uploaded.storage_key
                media_type = uploaded.mime_type
                expected_size = uploaded.size_bytes
                expected_sha256 = uploaded.sha256
            else:
                version, document, knowledge_base = row
                storage_key = None
                media_type, expected_size, expected_sha256 = external_material
            if (
                reconcile_guard is not None
                and not RuntimeIngestionService._guard_matches(
                    db,
                    request=request,
                    guard=reconcile_guard,
                    document=document,
                    version=version,
                    knowledge_base=knowledge_base,
                )
            ):
                db.rollback()
                raise RuntimeIngestionRejected(
                    RuntimeIngestionRejectCode.TARGET_NOT_FOUND
                )
            if version.readiness_status not in {"PROCESSING", "FAILED", "READY"}:
                db.rollback()
                raise RuntimeIngestionRejected(
                    RuntimeIngestionRejectCode.INVALID_TARGET_STATE
                )

            if replay_active_ready and (
                external_material is not None
                or version.readiness_status != "READY"
                or document.active_document_version_id != version.document_version_id
                or version.active_from is None
                or RuntimeIngestionService._upload_replay_binding(db, request, document)
                is None
            ):
                db.rollback()
                raise RuntimeIngestionRejected(
                    RuntimeIngestionRejectCode.INVALID_TARGET_STATE
                )

            if recover_stalled_attempt:
                ready_mapping = db.scalar(
                    select(KnowledgeRuntimeMapping).where(
                        KnowledgeRuntimeMapping.tenant_id == request.tenant_id,
                        KnowledgeRuntimeMapping.document_version_id
                        == request.document_version_id,
                        KnowledgeRuntimeMapping.runtime_type == request.runtime_type,
                        KnowledgeRuntimeMapping.runtime_generation_id
                        == request.runtime_generation_id,
                        KnowledgeRuntimeMapping.runtime_dataset_id
                        == request.runtime_dataset_id,
                        KnowledgeRuntimeMapping.status == "READY",
                        KnowledgeRuntimeMapping.runtime_document_id.is_not(None),
                        KnowledgeRuntimeMapping.last_validated_at.is_not(None),
                    )
                )
                if (
                    ready_mapping is not None
                    and document.active_document_version_id
                    == version.document_version_id
                ):
                    segment_count = db.scalar(
                        select(func.count())
                        .select_from(CitationEvidenceMapping)
                        .where(
                            CitationEvidenceMapping.runtime_mapping_id
                            == ready_mapping.mapping_id
                        )
                    )
                    if segment_count:
                        result = RuntimeIngestionResult(
                            runtime_mapping_id=ready_mapping.mapping_id,
                            document_version_id=version.document_version_id,
                            runtime_document_id=ready_mapping.runtime_document_id,
                            segment_count=segment_count,
                            runtime_mapping_status="READY",
                            product_status="READY",
                        )
                        db.rollback()
                        return result

            upload_replay_guard = None
            if replay_active_ready:
                upload_replay_guard = RuntimeIngestionService._upload_replay_guard(
                    db, request, document, version
                )
                if upload_replay_guard is None:
                    db.rollback()
                    raise RuntimeIngestionRejected(
                        RuntimeIngestionRejectCode.INVALID_TARGET_STATE
                    )

            existing = tuple(
                db.scalars(
                    select(KnowledgeRuntimeMapping)
                    .where(
                        KnowledgeRuntimeMapping.tenant_id == request.tenant_id,
                        KnowledgeRuntimeMapping.document_version_id
                        == request.document_version_id,
                        KnowledgeRuntimeMapping.runtime_type == request.runtime_type,
                        KnowledgeRuntimeMapping.runtime_generation_id
                        == request.runtime_generation_id,
                        KnowledgeRuntimeMapping.status == "BUILDING",
                    )
                    .with_for_update()
                )
            )
            if existing and not recover_stalled_attempt:
                db.rollback()
                raise RuntimeIngestionRejected(
                    RuntimeIngestionRejectCode.ALREADY_BUILDING
                )

            if (
                recover_stalled_attempt
                and len(existing) == 1
                and version.readiness_status != "FAILED"
                and existing[0].runtime_dataset_id == request.runtime_dataset_id
                and existing[0].runtime_document_id is not None
            ):
                completed_mapping = existing[0]
                segment_count = db.scalar(
                    select(func.count())
                    .select_from(CitationEvidenceMapping)
                    .where(
                        CitationEvidenceMapping.runtime_mapping_id
                        == completed_mapping.mapping_id
                    )
                )
                if segment_count:
                    target = _ClaimedTarget(
                        mapping_id=completed_mapping.mapping_id,
                        tenant_id=request.tenant_id,
                        knowledge_base_id=knowledge_base.knowledge_base_id,
                        document_id=document.document_id,
                        document_version_id=version.document_version_id,
                        storage_key=storage_key,
                        media_type=media_type,
                        expected_size=expected_size,
                        expected_sha256=expected_sha256,
                        document_content_hash=version.content_hash,
                        product_status=(
                            "READY"
                            if version.readiness_status == "READY"
                            else "PROCESSING"
                        ),
                        persisted_runtime_document_id=(
                            completed_mapping.runtime_document_id
                        ),
                        persisted_segment_count=segment_count,
                        upload_replay_guard=upload_replay_guard,
                    )
                    db.rollback()
                    return target

            for stalled_mapping in existing:
                stalled_mapping.status = "FAILED"
                stalled_mapping.last_error = "WORKER:RECOVERED_STALLED_ATTEMPT"
                db.add(
                    Event(
                        event_type="document.runtime_ingestion_failed",
                        tenant_id=request.tenant_id,
                        actor_type="SYSTEM",
                        source="gateway.runtime_ingestion",
                        severity="ERROR",
                        sensitivity="STANDARD",
                        resource_type="document",
                        resource_id=str(document.document_id),
                        payload={
                            "document_version_id": str(version.document_version_id),
                            "runtime_mapping_id": str(stalled_mapping.mapping_id),
                            "failure_code": "WORKER:RECOVERED_STALLED_ATTEMPT",
                            "status": "FAILED",
                        },
                    )
                )

            if version.readiness_status == "FAILED":
                version.readiness_status = "PROCESSING"
            product_status: Literal["PROCESSING", "READY"] = (
                "READY" if version.readiness_status == "READY" else "PROCESSING"
            )
            mapping = KnowledgeRuntimeMapping(
                tenant_id=request.tenant_id,
                knowledge_base_id=knowledge_base.knowledge_base_id,
                document_id=document.document_id,
                document_version_id=version.document_version_id,
                runtime_type=request.runtime_type,
                runtime_generation_id=request.runtime_generation_id,
                runtime_dataset_id=request.runtime_dataset_id,
                status="BUILDING",
            )
            db.add(mapping)
            db.flush()
            db.add(
                Event(
                    event_type="document.runtime_ingestion_started",
                    tenant_id=request.tenant_id,
                    actor_type="SYSTEM",
                    source="gateway.runtime_ingestion",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="document",
                    resource_id=str(document.document_id),
                    payload={
                        "document_version_id": str(version.document_version_id),
                        "runtime_mapping_id": str(mapping.mapping_id),
                        "status": "BUILDING",
                    },
                )
            )
            target = _ClaimedTarget(
                mapping_id=mapping.mapping_id,
                tenant_id=request.tenant_id,
                knowledge_base_id=knowledge_base.knowledge_base_id,
                document_id=document.document_id,
                document_version_id=version.document_version_id,
                storage_key=storage_key,
                media_type=media_type,
                expected_size=expected_size,
                expected_sha256=expected_sha256,
                document_content_hash=version.content_hash,
                product_status=product_status,
                upload_replay_guard=upload_replay_guard,
            )
            db.commit()
            return target
        except RuntimeIngestionRejected:
            raise
        except Exception:
            db.rollback()
            raise RuntimeIngestionPersistenceError from None

    @staticmethod
    def _normalize(
        normalizer: EvidenceNormalizer,
        *,
        original_path: Path,
        media_type: str,
        document_version_id: UUID,
    ) -> tuple[EvidenceChunk, ...]:
        try:
            chunks = tuple(
                normalizer.normalize(original_path, media_type, document_version_id)
            )
        except EvidenceNormalizationError as exc:
            raise _StageFailure(f"NORMALIZER:{exc.code.value}") from None
        except Exception:
            raise _StageFailure("NORMALIZER:UNEXPECTED") from None
        if not chunks:
            raise _StageFailure(
                f"NORMALIZER:{NormalizationErrorCode.EMPTY_EVIDENCE.value}"
            )
        if any(not isinstance(chunk, EvidenceChunk) for chunk in chunks):
            raise _StageFailure(
                f"NORMALIZER:{NormalizationErrorCode.INVALID_EVIDENCE.value}"
            )
        return chunks

    @staticmethod
    def _ingest(
        runtime_adapter: KnowledgeRuntimeAdapter,
        request: RuntimeIngestRequest,
    ) -> RuntimeIngestResult:
        try:
            return runtime_adapter.ingest(request)
        except RuntimeAdapterError as exc:
            raise _StageFailure(f"RUNTIME:{exc.code.value}") from None
        except Exception:
            raise _StageFailure("RUNTIME:UNEXPECTED") from None

    @staticmethod
    def _persist_success(
        db: Session,
        *,
        request: RuntimeIngestionRequest,
        target: _ClaimedTarget,
        chunks: tuple[EvidenceChunk, ...],
        ingest_result: RuntimeIngestResult,
    ) -> None:
        try:
            mapping = db.scalar(
                select(KnowledgeRuntimeMapping)
                .where(
                    KnowledgeRuntimeMapping.mapping_id == target.mapping_id,
                    KnowledgeRuntimeMapping.tenant_id == request.tenant_id,
                    KnowledgeRuntimeMapping.document_version_id
                    == request.document_version_id,
                    KnowledgeRuntimeMapping.status == "BUILDING",
                )
                .with_for_update()
            )
            if (
                mapping is None
                or mapping.runtime_document_id is not None
                or mapping.runtime_type != request.runtime_type
                or mapping.runtime_generation_id != request.runtime_generation_id
                or mapping.runtime_dataset_id != request.runtime_dataset_id
            ):
                raise ValueError("runtime mapping is no longer writable")
            mapping.runtime_document_id = ingest_result.runtime_document_id
            for chunk, segment in zip(chunks, ingest_result.segments, strict=True):
                db.add(
                    CitationEvidenceMapping(
                        runtime_mapping_id=mapping.mapping_id,
                        runtime_segment_id=segment.runtime_segment_id,
                        locator_json=chunk.locator.model_dump(mode="json"),
                        content_hash=chunk.content_hash,
                    )
                )
            db.add(
                Event(
                    event_type="document.runtime_ingested",
                    tenant_id=target.tenant_id,
                    actor_type="SYSTEM",
                    source="gateway.runtime_ingestion",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="document",
                    resource_id=str(target.document_id),
                    payload={
                        "document_version_id": str(target.document_version_id),
                        "runtime_mapping_id": str(target.mapping_id),
                        "segment_count": len(ingest_result.segments),
                        "status": "BUILDING",
                    },
                )
            )
            db.commit()
        except Exception:
            db.rollback()
            raise _StageFailure("PERSISTENCE:FAILED") from None

    @staticmethod
    def _validate_recovered_evidence(
        db: Session,
        *,
        target: _ClaimedTarget,
        chunks: tuple[EvidenceChunk, ...],
    ) -> None:
        persisted = tuple(
            db.scalars(
                select(CitationEvidenceMapping).where(
                    CitationEvidenceMapping.runtime_mapping_id == target.mapping_id
                )
            )
        )
        expected = Counter(
            (
                chunk.content_hash,
                json.dumps(
                    chunk.locator.model_dump(mode="json"),
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            )
            for chunk in chunks
        )
        actual = Counter(
            (
                row.content_hash,
                json.dumps(
                    row.locator_json,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            )
            for row in persisted
        )
        db.rollback()
        if (
            not persisted
            or len(persisted) != target.persisted_segment_count
            or actual != expected
        ):
            raise _StageFailure("RUNTIME_VALIDATION:RECOVERY_MISMATCH")

    @staticmethod
    def _probe_and_validate(
        db: Session,
        *,
        request: RuntimeIngestionRequest,
        target: _ClaimedTarget,
        chunks: tuple[EvidenceChunk, ...],
        runtime_adapter: KnowledgeRuntimeAdapter,
        attempts: int,
        poll_interval_seconds: float,
    ) -> None:
        permission_target = KnowledgePermissionScopeService.resolve_activation_target(
            db,
            tenant_id=request.tenant_id,
            runtime_mapping_id=target.mapping_id,
        )
        mapping = db.scalar(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.mapping_id == target.mapping_id,
                KnowledgeRuntimeMapping.tenant_id == request.tenant_id,
                KnowledgeRuntimeMapping.status == "BUILDING",
            )
        )
        citations = tuple(
            db.scalars(
                select(CitationEvidenceMapping).where(
                    CitationEvidenceMapping.runtime_mapping_id == target.mapping_id
                )
            )
        )
        runtime_document_id = (
            mapping.runtime_document_id if mapping is not None else None
        )
        evidence_hashes = {
            citation.runtime_segment_id: citation.content_hash
            for citation in citations
        }
        db.rollback()
        if (
            permission_target is None
            or mapping is None
            or runtime_document_id is None
            or permission_target.runtime_type != request.runtime_type
            or permission_target.runtime_generation_id
            != request.runtime_generation_id
            or permission_target.runtime_dataset_id != request.runtime_dataset_id
            or permission_target.allowed_runtime_mapping_ids != (target.mapping_id,)
        ):
            raise _StageFailure("PERMISSION_SCOPE:DENIED")
        if not citations:
            raise _StageFailure("RUNTIME_VALIDATION:INTEGRITY")

        retrieval_request = RuntimeRetrievalRequest(
            runtime_dataset_id=request.runtime_dataset_id,
            query=chunks[0].text[:250],
            allowed_runtime_mapping_ids=(target.mapping_id,),
            top_k=min(50, max(1, len(chunks))),
        )
        transient_codes = {
            RuntimeAdapterErrorCode.RATE_LIMITED,
            RuntimeAdapterErrorCode.UNAVAILABLE,
            RuntimeAdapterErrorCode.TIMEOUT,
        }
        for attempt in range(1, attempts + 1):
            try:
                candidates = runtime_adapter.retrieve(retrieval_request)
            except RuntimeAdapterError as exc:
                if exc.code in transient_codes and attempt < attempts:
                    time.sleep(poll_interval_seconds)
                    continue
                raise _StageFailure(
                    f"RUNTIME_VALIDATION:{exc.code.value}"
                ) from None
            except Exception:
                raise _StageFailure("RUNTIME_VALIDATION:UNEXPECTED") from None
            if candidates:
                RuntimeIngestionService._validate_candidates(
                    candidates,
                    mapping_id=target.mapping_id,
                    runtime_document_id=runtime_document_id,
                    evidence_hashes=evidence_hashes,
                    top_k=retrieval_request.top_k,
                )
                return
            if attempt < attempts:
                time.sleep(poll_interval_seconds)
        raise _StageFailure("RUNTIME_VALIDATION:EMPTY")

    @staticmethod
    def _validate_candidates(
        candidates: Sequence[RuntimeRetrievalCandidate],
        *,
        mapping_id: UUID,
        runtime_document_id: str,
        evidence_hashes: dict[str, str],
        top_k: int,
    ) -> None:
        if not candidates or len(candidates) > top_k:
            raise _StageFailure("RUNTIME_VALIDATION:INTEGRITY")
        seen_segments: set[str] = set()
        for candidate in candidates:
            if not isinstance(candidate, RuntimeRetrievalCandidate):
                raise _StageFailure("RUNTIME_VALIDATION:INTEGRITY")
            expected_hash = evidence_hashes.get(candidate.runtime_segment_id)
            actual_hash = hashlib.sha256(candidate.text.encode("utf-8")).hexdigest()
            if (
                candidate.runtime_mapping_id != mapping_id
                or candidate.runtime_document_id != runtime_document_id
                or expected_hash is None
                or expected_hash != actual_hash
                or candidate.runtime_segment_id in seen_segments
            ):
                raise _StageFailure("RUNTIME_VALIDATION:INTEGRITY")
            seen_segments.add(candidate.runtime_segment_id)

    @staticmethod
    def _activate(
        db: Session,
        *,
        request: RuntimeIngestionRequest,
        target: _ClaimedTarget,
        segment_count: int,
        reconcile_guard: ExternalSourceRuntimeReconcileGuard | None = None,
    ) -> None:
        try:
            db.rollback()
            row = db.execute(
                select(KnowledgeRuntimeMapping, DocumentVersion, Document)
                .join(
                    DocumentVersion,
                    DocumentVersion.document_version_id
                    == KnowledgeRuntimeMapping.document_version_id,
                )
                .join(
                    Document,
                    Document.document_id == KnowledgeRuntimeMapping.document_id,
                )
                .where(
                    KnowledgeRuntimeMapping.mapping_id == target.mapping_id,
                    KnowledgeRuntimeMapping.tenant_id == request.tenant_id,
                    KnowledgeRuntimeMapping.document_version_id
                    == request.document_version_id,
                    KnowledgeRuntimeMapping.runtime_type == request.runtime_type,
                    KnowledgeRuntimeMapping.runtime_generation_id
                    == request.runtime_generation_id,
                    KnowledgeRuntimeMapping.runtime_dataset_id
                    == request.runtime_dataset_id,
                    KnowledgeRuntimeMapping.runtime_document_id.is_not(None),
                    KnowledgeRuntimeMapping.status == "BUILDING",
                    DocumentVersion.readiness_status.in_(("PROCESSING", "READY")),
                    Document.tenant_id == request.tenant_id,
                    Document.lifecycle_status == "ACTIVE",
                )
                .with_for_update()
            ).one_or_none()
            if row is None:
                raise _StageFailure("ACTIVATION:STALE")
            mapping, version, document = row

            if (
                target.upload_replay_guard is not None
                and RuntimeIngestionService._upload_replay_guard(
                    db, request, document, version
                )
                != target.upload_replay_guard
            ):
                raise _StageFailure("ACTIVATION:STALE")

            if (
                reconcile_guard is not None
                and not RuntimeIngestionService._guard_matches(
                    db,
                    request=request,
                    guard=reconcile_guard,
                    document=document,
                    version=version,
                    knowledge_base=db.get(KnowledgeBase, target.knowledge_base_id),
                )
            ):
                raise _StageFailure("ACTIVATION:STALE")

            permission_target = (
                KnowledgePermissionScopeService.resolve_activation_target(
                    db,
                    tenant_id=request.tenant_id,
                    runtime_mapping_id=target.mapping_id,
                )
            )
            if (
                permission_target is None
                or permission_target.runtime_type != request.runtime_type
                or permission_target.runtime_generation_id
                != request.runtime_generation_id
                or permission_target.runtime_dataset_id
                != request.runtime_dataset_id
                or permission_target.allowed_runtime_mapping_ids
                != (target.mapping_id,)
            ):
                raise _StageFailure("PERMISSION_SCOPE:DENIED")
            persisted_count = db.scalar(
                select(func.count())
                .select_from(CitationEvidenceMapping)
                .where(
                    CitationEvidenceMapping.runtime_mapping_id == target.mapping_id
                )
            )
            if not persisted_count or persisted_count != segment_count:
                raise _StageFailure("RUNTIME_VALIDATION:INTEGRITY")

            previous_mappings = tuple(
                db.scalars(
                    select(KnowledgeRuntimeMapping)
                    .where(
                        KnowledgeRuntimeMapping.tenant_id == request.tenant_id,
                        KnowledgeRuntimeMapping.document_version_id
                        == request.document_version_id,
                        KnowledgeRuntimeMapping.runtime_type == request.runtime_type,
                        KnowledgeRuntimeMapping.mapping_id != target.mapping_id,
                        KnowledgeRuntimeMapping.status == "READY",
                    )
                    .with_for_update()
                )
            )
            for previous in previous_mappings:
                previous.status = "RETIRED"
            if previous_mappings:
                db.flush()

            activated_at = datetime.now(timezone.utc)
            mapping.status = "READY"
            mapping.last_validated_at = activated_at
            mapping.last_error = None
            version.readiness_status = "READY"
            if reconcile_guard is None and target.upload_replay_guard is None:
                version.active_from = activated_at
                version.retired_at = None
                document.active_document_version_id = version.document_version_id
            db.add(
                Event(
                    event_type="document.ready",
                    tenant_id=request.tenant_id,
                    actor_type="SYSTEM",
                    source="gateway.runtime_ingestion",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="document",
                    resource_id=str(document.document_id),
                    payload={
                        "document_version_id": str(version.document_version_id),
                        "runtime_mapping_id": str(mapping.mapping_id),
                        "segment_count": segment_count,
                        "status": "READY",
                    },
                )
            )
            db.commit()
        except _StageFailure:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise _StageFailure("ACTIVATION:PERSISTENCE_FAILED") from None

    @staticmethod
    def _upload_replay_binding(
        db: Session, request: RuntimeIngestionRequest, document: Document
    ):
        return db.scalar(
            select(KnowledgeRuntimeBinding)
            .where(
                KnowledgeRuntimeBinding.tenant_id == request.tenant_id,
                KnowledgeRuntimeBinding.knowledge_base_id == document.knowledge_base_id,
                KnowledgeRuntimeBinding.runtime_type == request.runtime_type,
                KnowledgeRuntimeBinding.runtime_generation_id
                == request.runtime_generation_id,
                KnowledgeRuntimeBinding.runtime_dataset_id
                == request.runtime_dataset_id,
                KnowledgeRuntimeBinding.status == "ACTIVE",
            )
            .with_for_update()
        )

    @staticmethod
    def _upload_replay_guard(
        db: Session,
        request: RuntimeIngestionRequest,
        document: Document,
        version: DocumentVersion,
    ) -> _UploadReplayGuard | None:
        if (
            version.readiness_status != "READY"
            or document.active_document_version_id != version.document_version_id
            or version.active_from is None
        ):
            return None
        binding = RuntimeIngestionService._upload_replay_binding(db, request, document)
        kb = db.get(KnowledgeBase, document.knowledge_base_id)
        uploaded = db.scalar(
            select(UploadedFile)
            .where(
                UploadedFile.tenant_id == request.tenant_id,
                UploadedFile.document_id == document.document_id,
                UploadedFile.document_version_id == version.document_version_id,
                UploadedFile.deleted_at.is_(None),
            )
            .with_for_update()
        )
        previous = tuple(
            db.scalars(
                select(KnowledgeRuntimeMapping)
                .where(
                    KnowledgeRuntimeMapping.tenant_id == request.tenant_id,
                    KnowledgeRuntimeMapping.knowledge_base_id
                    == document.knowledge_base_id,
                    KnowledgeRuntimeMapping.document_id == document.document_id,
                    KnowledgeRuntimeMapping.document_version_id
                    == version.document_version_id,
                    KnowledgeRuntimeMapping.runtime_type == request.runtime_type,
                    KnowledgeRuntimeMapping.status == "READY",
                )
                .with_for_update()
            )
        )
        if (
            binding is None
            or uploaded is None
            or kb is None
            or kb.status != "ACTIVE"
            or len(previous) != 1
        ):
            return None
        old = previous[0]
        retired = tuple(
            db.scalars(
                select(KnowledgeRuntimeBinding)
                .where(
                    KnowledgeRuntimeBinding.tenant_id == request.tenant_id,
                    KnowledgeRuntimeBinding.knowledge_base_id
                    == document.knowledge_base_id,
                    KnowledgeRuntimeBinding.runtime_type == request.runtime_type,
                    KnowledgeRuntimeBinding.runtime_generation_id
                    == old.runtime_generation_id,
                    KnowledgeRuntimeBinding.runtime_dataset_id
                    == old.runtime_dataset_id,
                    KnowledgeRuntimeBinding.status == "RETIRED",
                )
                .with_for_update()
            )
        )
        if len(retired) != 1:
            return None
        citations = tuple(
            db.scalars(
                select(CitationEvidenceMapping)
                .where(
                    CitationEvidenceMapping.runtime_mapping_id == old.mapping_id,
                )
                .with_for_update()
            )
        )
        if not citations:
            return None
        acl = tuple(
            db.scalars(
                select(KnowledgeAclEntry)
                .where(
                    KnowledgeAclEntry.tenant_id == request.tenant_id,
                    KnowledgeAclEntry.knowledge_base_id == document.knowledge_base_id,
                    or_(
                        KnowledgeAclEntry.document_id == document.document_id,
                        KnowledgeAclEntry.document_id.is_(None),
                    ),
                )
                .with_for_update()
            )
        )

        def snapshot(rows):
            return json.dumps(
                sorted(
                    (
                        json.dumps(
                            {
                                column.name: getattr(row, column.name)
                                for column in row.__table__.columns
                            },
                            sort_keys=True,
                            default=str,
                        )
                        for row in rows
                    )
                ),
                separators=(",", ":"),
            )

        return _UploadReplayGuard(
            product_snapshot=snapshot((document, version, uploaded, *acl)),
            authority_snapshot=snapshot((binding, retired[0], old)),
            citation_snapshot=snapshot(citations),
            evidence_fingerprint=_persisted_evidence_fingerprint(citations),
            citation_fingerprint=_persisted_citation_fingerprint(citations),
            citation_count=len(citations),
        )

    @staticmethod
    def _guard_matches(
        db: Session,
        *,
        request: RuntimeIngestionRequest,
        guard: ExternalSourceRuntimeReconcileGuard,
        document: Document,
        version: DocumentVersion,
        knowledge_base: KnowledgeBase | None,
    ) -> bool:
        if (
            request.tenant_id != guard.tenant_id
            or request.document_version_id != guard.document_version_id
            or request.runtime_type != guard.runtime_type
            or request.runtime_generation_id != guard.runtime_generation_id
            or request.runtime_dataset_id != guard.runtime_dataset_id
            or knowledge_base is None
            or knowledge_base.knowledge_base_id != guard.knowledge_base_id
            or knowledge_base.tenant_id != guard.tenant_id
            or knowledge_base.status != "ACTIVE"
            or document.tenant_id != guard.tenant_id
            or document.knowledge_base_id != guard.knowledge_base_id
            or document.source_id != guard.source_id
            or document.document_id != guard.document_id
            or document.lifecycle_status != "ACTIVE"
            or document.active_document_version_id != guard.document_version_id
            or version.document_id != guard.document_id
            or version.document_version_id != guard.document_version_id
            or version.readiness_status != "READY"
            or version.content_hash != guard.content_hash
        ):
            return False
        source_item = db.scalar(
            select(KnowledgeSourceItem).where(
                KnowledgeSourceItem.source_item_mapping_id
                == guard.source_item_mapping_id,
                KnowledgeSourceItem.tenant_id == guard.tenant_id,
                KnowledgeSourceItem.source_id == guard.source_id,
                KnowledgeSourceItem.document_id == guard.document_id,
                KnowledgeSourceItem.source_version == guard.source_version,
                KnowledgeSourceItem.source_path == guard.source_path,
                KnowledgeSourceItem.source_modified_at == guard.source_modified_at,
                KnowledgeSourceItem.mime_type == guard.media_type,
                KnowledgeSourceItem.status == "ACTIVE",
            )
        )
        source = db.scalar(
            select(KnowledgeSource).where(
                KnowledgeSource.source_id == guard.source_id,
                KnowledgeSource.tenant_id == guard.tenant_id,
                KnowledgeSource.knowledge_base_id == guard.knowledge_base_id,
                KnowledgeSource.source_type == guard.source_type,
                KnowledgeSource.credential_ref == str(guard.source_credential_ref),
                KnowledgeSource.health_status == "HEALTHY",
                KnowledgeSource.freshness_status == "CURRENT",
            )
        )
        acl_entries = tuple(
            db.scalars(
                select(KnowledgeAclEntry)
                .where(
                    KnowledgeAclEntry.tenant_id == guard.tenant_id,
                    KnowledgeAclEntry.knowledge_base_id == guard.knowledge_base_id,
                    KnowledgeAclEntry.document_id == guard.document_id,
                    KnowledgeAclEntry.status == "ACTIVE",
                )
                .order_by(KnowledgeAclEntry.acl_entry_id)
            )
        )
        creator = db.scalar(
            select(TenantMembership.membership_id).where(
                TenantMembership.membership_id
                == document.created_by_membership_id,
                TenantMembership.tenant_id == guard.tenant_id,
                TenantMembership.membership_status == "ACTIVE",
            )
        )
        acl_fingerprint = hashlib.sha256(
            json.dumps(
                [
                    {
                        "acl_entry_id": str(entry.acl_entry_id),
                        "subject_type": entry.subject_type,
                        "membership_id": (
                            None
                            if entry.membership_id is None
                            else str(entry.membership_id)
                        ),
                        "department_id": (
                            None
                            if entry.department_id is None
                            else str(entry.department_id)
                        ),
                        "role_id": (
                            None if entry.role_id is None else str(entry.role_id)
                        ),
                    }
                    for entry in acl_entries
                ],
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("ascii")
        ).hexdigest()
        sync_state = db.scalar(
            select(KnowledgeSourceSyncState).where(
                KnowledgeSourceSyncState.source_sync_state_id
                == guard.source_sync_state_id,
                KnowledgeSourceSyncState.tenant_id == guard.tenant_id,
                KnowledgeSourceSyncState.source_id == guard.source_id,
                KnowledgeSourceSyncState.scope_kind == guard.source_scope_kind,
                KnowledgeSourceSyncState.scope_ref == guard.source_scope_ref,
                KnowledgeSourceSyncState.sync_generation
                == guard.source_sync_generation,
                KnowledgeSourceSyncState.status == "HEALTHY",
            )
        )
        binding = db.scalar(
            select(KnowledgeRuntimeBinding).where(
                KnowledgeRuntimeBinding.binding_id == guard.runtime_binding_id,
                KnowledgeRuntimeBinding.tenant_id == guard.tenant_id,
                KnowledgeRuntimeBinding.knowledge_base_id
                == guard.knowledge_base_id,
                KnowledgeRuntimeBinding.runtime_type == guard.runtime_type,
                KnowledgeRuntimeBinding.runtime_generation_id
                == guard.runtime_generation_id,
                KnowledgeRuntimeBinding.runtime_dataset_id
                == guard.runtime_dataset_id,
                KnowledgeRuntimeBinding.credential_ref
                == guard.runtime_credential_ref,
                KnowledgeRuntimeBinding.status == "ACTIVE",
            )
        )
        source_secret = db.execute(
            select(
                secret_records.c.secret_id,
                secret_records.c.secret_type,
                secret_records.c.status,
                secret_records.c.key_version,
                secret_records.c.created_at,
                secret_records.c.updated_at,
            ).where(
                secret_records.c.secret_id == guard.source_credential_ref,
                secret_records.c.tenant_id == guard.tenant_id,
                secret_records.c.secret_type
                == (
                    "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
                    if guard.source_type == "GOOGLE_DRIVE"
                    else "NAS_SMB_USERNAME_PASSWORD"
                ),
                secret_records.c.status == "ACTIVE",
            )
        ).mappings().one_or_none()
        runtime_secret = db.execute(
            select(
                secret_records.c.secret_id,
                secret_records.c.secret_type,
                secret_records.c.status,
                secret_records.c.key_version,
                secret_records.c.created_at,
                secret_records.c.updated_at,
            ).where(
                secret_records.c.secret_id == guard.runtime_credential_ref,
                secret_records.c.tenant_id == guard.tenant_id,
                secret_records.c.secret_type == "DIFY_DATASET_SERVICE_TOKEN",
                secret_records.c.status == "ACTIVE",
            )
        ).mappings().one_or_none()
        previous_mapping = db.scalar(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.mapping_id
                == guard.previous_runtime_mapping_id,
                KnowledgeRuntimeMapping.tenant_id == guard.tenant_id,
                KnowledgeRuntimeMapping.knowledge_base_id
                == guard.knowledge_base_id,
                KnowledgeRuntimeMapping.document_id == guard.document_id,
                KnowledgeRuntimeMapping.document_version_id
                == guard.document_version_id,
                KnowledgeRuntimeMapping.runtime_type == guard.runtime_type,
                KnowledgeRuntimeMapping.status == "READY",
            )
        )
        previous_citations = (
            ()
            if previous_mapping is None
            else tuple(
                db.scalars(
                    select(CitationEvidenceMapping).where(
                        CitationEvidenceMapping.runtime_mapping_id
                        == guard.previous_runtime_mapping_id
                    )
                )
            )
        )
        cursor_digest = (
            None
            if sync_state is None or sync_state.change_cursor is None
            else hashlib.sha256(sync_state.change_cursor.encode("utf-8")).hexdigest()
        )
        return (
            source is not None
            and source_item is not None
            and creator is not None
            and acl_entries
            and acl_fingerprint == guard.acl_fingerprint
            and sync_state is not None
            and cursor_digest == guard.source_change_cursor_sha256
            and binding is not None
            and source_secret is not None
            and _secret_metadata_fingerprint(source_secret)
            == guard.source_credential_metadata_fingerprint
            and runtime_secret is not None
            and _secret_metadata_fingerprint(runtime_secret)
            == guard.runtime_credential_metadata_fingerprint
            and previous_mapping is not None
            and previous_citations
            and _persisted_citation_fingerprint(previous_citations)
            == guard.citation_fingerprint
            and _persisted_evidence_fingerprint(previous_citations)
            == guard.evidence_fingerprint
        )

    @staticmethod
    def _mark_failed(
        db: Session,
        *,
        target: _ClaimedTarget,
        code: str,
        runtime_document_id: str | None,
    ) -> None:
        try:
            db.rollback()
            mapping = db.scalar(
                select(KnowledgeRuntimeMapping)
                .where(KnowledgeRuntimeMapping.mapping_id == target.mapping_id)
                .with_for_update()
            )
            version = db.scalar(
                select(DocumentVersion)
                .where(
                    DocumentVersion.document_version_id
                    == target.document_version_id
                )
                .with_for_update()
            )
            if mapping is None or version is None:
                raise ValueError("runtime ingestion attempt disappeared")
            if mapping.status != "BUILDING":
                raise ValueError("runtime ingestion attempt is no longer writable")
            mapping.status = "FAILED"
            mapping.last_error = code[:2000]
            if mapping.runtime_document_id is None:
                mapping.runtime_document_id = runtime_document_id
            if version.readiness_status != "READY":
                version.readiness_status = "FAILED"
            db.add(
                Event(
                    event_type="document.runtime_ingestion_failed",
                    tenant_id=target.tenant_id,
                    actor_type="SYSTEM",
                    source="gateway.runtime_ingestion",
                    severity="ERROR",
                    sensitivity="STANDARD",
                    resource_type="document",
                    resource_id=str(target.document_id),
                    payload={
                        "document_version_id": str(target.document_version_id),
                        "runtime_mapping_id": str(target.mapping_id),
                        "failure_code": code[:2000],
                        "status": "FAILED",
                    },
                )
            )
            db.commit()
        except Exception:
            db.rollback()
            raise RuntimeIngestionPersistenceError from None

    @staticmethod
    def _retire_best_effort(
        runtime_adapter: KnowledgeRuntimeAdapter,
        *,
        runtime_dataset_id: str,
        runtime_document_id: str,
    ) -> None:
        try:
            runtime_adapter.retire_document(
                runtime_dataset_id,
                runtime_document_id,
            )
        except Exception:
            logger.error(
                "runtime ingestion remote retirement failed runtime_document_id=%s",
                runtime_document_id,
            )
