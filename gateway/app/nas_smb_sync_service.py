from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.background_jobs import BackgroundJobDispatcher, DocumentCleanupJobPayload
from app.config import DeploymentMode
from app.evidence_normalizer import EvidenceNormalizer
from app.external_source_document_service import (
    ExternalSourceDocumentContext,
    ExternalSourceDocumentError,
    ExternalSourceDocumentService,
    ExternalSourceObject,
)
from app.models import (
    Document,
    Event,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    KnowledgeSourceItem,
    KnowledgeSourceSyncState,
    Tenant,
    TenantMembership,
    secret_records,
)
from app.nas_smb_mounted_share_adapter import (
    MaterializedShareFile,
    MaterializedShareSnapshot,
)
from app.runtime_adapter import KnowledgeRuntimeAdapter
from app.runtime_ingestion_service import (
    RuntimeIngestionFailed,
    RuntimeIngestionRejected,
    RuntimeIngestionRequest,
    RuntimeIngestionService,
)


_SECRET_TYPE = "NAS_SMB_USERNAME_PASSWORD"
_SAFE_FAILURE_CODE = re.compile(r"^[A-Z0-9_:-]{1,96}$")


class NasSmbSyncErrorCode(StrEnum):
    TARGET_NOT_FOUND = "TARGET_NOT_FOUND"
    SCOPE_MISMATCH = "SCOPE_MISMATCH"
    CREDENTIAL_INVALID = "CREDENTIAL_INVALID"
    MOUNTED_SHARE_INVALID = "MOUNTED_SHARE_INVALID"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    RUNTIME_FAILED = "RUNTIME_FAILED"
    CONCURRENT_SYNC = "CONCURRENT_SYNC"
    CLEANUP_QUEUE_FAILED = "CLEANUP_QUEUE_FAILED"
    PERSISTENCE_FAILED = "PERSISTENCE_FAILED"


class NasSmbSyncFailed(RuntimeError):
    def __init__(self, code: NasSmbSyncErrorCode) -> None:
        self.code = code
        super().__init__("NAS / SMB sync failed.")


@dataclass(frozen=True)
class NasSmbSyncResult:
    source_id: uuid.UUID
    sync_generation: int
    change_cursor: str
    processed_files: int
    ready_files: int
    unchanged_files: int
    skipped_files: int
    reconcile_required: int


@dataclass(frozen=True)
class _SyncContext:
    tenant_id: uuid.UUID
    source_id: uuid.UUID
    knowledge_base_id: uuid.UUID
    actor_membership_id: uuid.UUID
    scope_ref: str
    runtime_type: str
    runtime_generation_id: str
    runtime_dataset_id: str


@dataclass
class _Counters:
    processed_files: int = 0
    ready_files: int = 0
    unchanged_files: int = 0
    skipped_files: int = 0
    reconcile_required: int = 0


def _canonical_uuid(value: object) -> uuid.UUID:
    if not isinstance(value, str):
        raise NasSmbSyncFailed(NasSmbSyncErrorCode.CREDENTIAL_INVALID)
    try:
        parsed = uuid.UUID(value)
    except (TypeError, ValueError, AttributeError):
        raise NasSmbSyncFailed(NasSmbSyncErrorCode.CREDENTIAL_INVALID) from None
    if str(parsed) != value:
        raise NasSmbSyncFailed(NasSmbSyncErrorCode.CREDENTIAL_INVALID)
    return parsed


class NasSmbSyncService:
    @staticmethod
    def record_pre_reconcile_failure(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        source_id: uuid.UUID,
        code: str,
    ) -> None:
        if not isinstance(code, str) or _SAFE_FAILURE_CODE.fullmatch(code) is None:
            code = "NAS_SMB:PREPARATION_FAILED"
        try:
            row = db.execute(
                select(KnowledgeSource, KnowledgeSourceSyncState)
                .join(
                    KnowledgeSourceSyncState,
                    (KnowledgeSourceSyncState.tenant_id == KnowledgeSource.tenant_id)
                    & (KnowledgeSourceSyncState.source_id == KnowledgeSource.source_id),
                )
                .where(
                    KnowledgeSource.tenant_id == tenant_id,
                    KnowledgeSource.source_id == source_id,
                    KnowledgeSource.source_type == "NAS_SMB",
                    KnowledgeSourceSyncState.scope_kind == "SMB_SHARE",
                )
                .with_for_update(of=KnowledgeSourceSyncState)
            ).one_or_none()
            if row is None:
                db.rollback()
                return
            source, state = row
            source.health_status = "DEGRADED"
            source.freshness_status = "STALE"
            state.status = (
                "AUTH_REQUIRED"
                if code == "NAS_SMB:CREDENTIAL_INVALID"
                else "DEGRADED"
            )
            state.last_error_code = code
            db.add(
                Event(
                    event_type="knowledge_source.sync_failed",
                    tenant_id=tenant_id,
                    actor_type="SYSTEM",
                    source="nas-smb-host-executor",
                    severity="WARNING",
                    sensitivity="STANDARD",
                    resource_type="knowledge_source",
                    resource_id=str(source_id),
                    payload={"source_type": "NAS_SMB", "safe_error_code": code},
                )
            )
            db.commit()
        except Exception:
            db.rollback()
            raise

    @staticmethod
    def sync_once(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        source_id: uuid.UUID,
        actor_membership_id: uuid.UUID,
        snapshot: MaterializedShareSnapshot,
        cleanup_dispatcher: BackgroundJobDispatcher,
        normalizer: EvidenceNormalizer,
        runtime_adapter: KnowledgeRuntimeAdapter,
        configured_deployment_mode: DeploymentMode = "CUSTOMER_OWNED_CLOUD_PRIVATE",
        app_version: str = "0.1.0",
        source_commit_sha: str | None = None,
        activation_probe_attempts: int = 5,
        activation_poll_interval_seconds: float = 1.0,
    ) -> NasSmbSyncResult:
        if not all(
            isinstance(value, uuid.UUID)
            for value in (tenant_id, source_id, actor_membership_id)
        ):
            raise ValueError("NAS / SMB sync request is invalid")
        context, prior_cursor, prior_generation = NasSmbSyncService._load_context(
            db,
            tenant_id=tenant_id,
            source_id=source_id,
            actor_membership_id=actor_membership_id,
        )
        if snapshot.scope_ref != context.scope_ref:
            raise NasSmbSyncFailed(NasSmbSyncErrorCode.SCOPE_MISMATCH)

        try:
            counters = _Counters()
            observed: set[str] = set()
            for item in snapshot.files:
                observed.add(item.source_item_id)
                NasSmbSyncService._process_file(
                    db,
                    context=context,
                    item=item,
                    normalizer=normalizer,
                    runtime_adapter=runtime_adapter,
                    counters=counters,
                    configured_deployment_mode=configured_deployment_mode,
                    app_version=app_version,
                    source_commit_sha=source_commit_sha,
                    activation_probe_attempts=activation_probe_attempts,
                    activation_poll_interval_seconds=activation_poll_interval_seconds,
                )
            final_cursor = f"sha256:{snapshot.snapshot_sha256}"
            next_generation = NasSmbSyncService._commit_complete_scan(
                db,
                context=context,
                observed=observed,
                prior_cursor=prior_cursor,
                prior_generation=prior_generation,
                final_cursor=final_cursor,
                counters=counters,
                cleanup_dispatcher=cleanup_dispatcher,
            )
            return NasSmbSyncResult(
                source_id=source_id,
                sync_generation=next_generation,
                change_cursor=final_cursor,
                processed_files=counters.processed_files,
                ready_files=counters.ready_files,
                unchanged_files=counters.unchanged_files,
                skipped_files=counters.skipped_files,
                reconcile_required=counters.reconcile_required,
            )
        except NasSmbSyncFailed as error:
            if error.code != NasSmbSyncErrorCode.CONCURRENT_SYNC:
                NasSmbSyncService._commit_failure(db, context=context, code=error.code)
            raise
        except ExternalSourceDocumentError as error:
            code = (
                NasSmbSyncErrorCode.TARGET_NOT_FOUND
                if error.code in {"TARGET_NOT_FOUND", "SOURCE_ITEM_RECREATE_OUT_OF_SCOPE"}
                else NasSmbSyncErrorCode.PERSISTENCE_FAILED
            )
            NasSmbSyncService._commit_failure(db, context=context, code=code)
            raise NasSmbSyncFailed(code) from None
        except (RuntimeIngestionFailed, RuntimeIngestionRejected):
            code = NasSmbSyncErrorCode.RUNTIME_FAILED
            NasSmbSyncService._commit_failure(db, context=context, code=code)
            raise NasSmbSyncFailed(code) from None
        except Exception:
            code = NasSmbSyncErrorCode.PERSISTENCE_FAILED
            NasSmbSyncService._commit_failure(db, context=context, code=code)
            raise NasSmbSyncFailed(code) from None

    @staticmethod
    def _load_context(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        source_id: uuid.UUID,
        actor_membership_id: uuid.UUID,
    ) -> tuple[_SyncContext, str | None, int]:
        try:
            row = db.execute(
                select(KnowledgeSource, KnowledgeBase, TenantMembership)
                .join(KnowledgeBase, KnowledgeBase.knowledge_base_id == KnowledgeSource.knowledge_base_id)
                .join(TenantMembership, TenantMembership.membership_id == actor_membership_id)
                .join(Tenant, Tenant.tenant_id == KnowledgeSource.tenant_id)
                .where(
                    KnowledgeSource.source_id == source_id,
                    KnowledgeSource.tenant_id == tenant_id,
                    KnowledgeSource.source_type == "NAS_SMB",
                    KnowledgeBase.tenant_id == tenant_id,
                    KnowledgeBase.status == "ACTIVE",
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.membership_status == "ACTIVE",
                    Tenant.status == "ACTIVE",
                )
                .with_for_update(of=KnowledgeSource)
            ).one_or_none()
            if row is None:
                raise NasSmbSyncFailed(NasSmbSyncErrorCode.TARGET_NOT_FOUND)
            source, knowledge_base, _membership = row
            credential_ref = _canonical_uuid(source.credential_ref)
            secret_id = db.scalar(
                select(secret_records.c.secret_id).where(
                    secret_records.c.tenant_id == tenant_id,
                    secret_records.c.secret_id == credential_ref,
                    secret_records.c.secret_type == _SECRET_TYPE,
                    secret_records.c.status == "ACTIVE",
                )
            )
            if secret_id != credential_ref:
                raise NasSmbSyncFailed(NasSmbSyncErrorCode.CREDENTIAL_INVALID)
            bindings = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(
                        KnowledgeRuntimeBinding.tenant_id == tenant_id,
                        KnowledgeRuntimeBinding.knowledge_base_id == knowledge_base.knowledge_base_id,
                        KnowledgeRuntimeBinding.runtime_type == "DIFY",
                        KnowledgeRuntimeBinding.status == "ACTIVE",
                    )
                )
            )
            state = db.scalar(
                select(KnowledgeSourceSyncState)
                .where(
                    KnowledgeSourceSyncState.tenant_id == tenant_id,
                    KnowledgeSourceSyncState.source_id == source_id,
                )
                .with_for_update()
            )
            if (
                len(bindings) != 1
                or bindings[0].runtime_dataset_id is None
                or state is None
                or state.scope_kind != "SMB_SHARE"
            ):
                raise NasSmbSyncFailed(NasSmbSyncErrorCode.TARGET_NOT_FOUND)
            binding = bindings[0]
            context = _SyncContext(
                tenant_id=tenant_id,
                source_id=source_id,
                knowledge_base_id=knowledge_base.knowledge_base_id,
                actor_membership_id=actor_membership_id,
                scope_ref=state.scope_ref,
                runtime_type=binding.runtime_type,
                runtime_generation_id=binding.runtime_generation_id,
                runtime_dataset_id=binding.runtime_dataset_id,
            )
            prior_cursor = state.change_cursor
            prior_generation = state.sync_generation
            db.commit()
            return context, prior_cursor, prior_generation
        except NasSmbSyncFailed:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise NasSmbSyncFailed(NasSmbSyncErrorCode.PERSISTENCE_FAILED) from None

    @staticmethod
    def _process_file(
        db: Session,
        *,
        context: _SyncContext,
        item: MaterializedShareFile,
        normalizer: EvidenceNormalizer,
        runtime_adapter: KnowledgeRuntimeAdapter,
        counters: _Counters,
        configured_deployment_mode: DeploymentMode,
        app_version: str,
        source_commit_sha: str | None,
        activation_probe_attempts: int,
        activation_poll_interval_seconds: float,
    ) -> None:
        version, unchanged = ExternalSourceDocumentService.prepare_version(
            db,
            context=ExternalSourceDocumentContext(
                tenant_id=context.tenant_id,
                source_id=context.source_id,
                knowledge_base_id=context.knowledge_base_id,
                actor_membership_id=context.actor_membership_id,
            ),
            source_object=ExternalSourceObject(
                source_item_id=item.source_item_id,
                source_path=item.source_path,
                source_version=f"sha256:{item.content_sha256}",
                source_modified_at=item.modified_at,
                media_type=item.media_type,
                title=item.basename,
                content_hash=item.content_sha256,
            ),
        )
        counters.processed_files += 1
        if unchanged:
            counters.unchanged_files += 1
            return
        RuntimeIngestionService.process_external_material(
            db,
            request=RuntimeIngestionRequest(
                tenant_id=context.tenant_id,
                document_version_id=version.document_version_id,
                runtime_type=context.runtime_type,
                runtime_generation_id=context.runtime_generation_id,
                runtime_dataset_id=context.runtime_dataset_id,
            ),
            original_path=item.materialized_path,
            media_type=item.media_type,
            expected_size=item.size_bytes,
            expected_sha256=item.content_sha256,
            normalizer=normalizer,
            runtime_adapter=runtime_adapter,
            configured_deployment_mode=configured_deployment_mode,
            app_version=app_version,
            source_commit_sha=source_commit_sha,
            activation_probe_attempts=activation_probe_attempts,
            activation_poll_interval_seconds=activation_poll_interval_seconds,
        )
        counters.ready_files += 1

    @staticmethod
    def _commit_complete_scan(
        db: Session,
        *,
        context: _SyncContext,
        observed: set[str],
        prior_cursor: str | None,
        prior_generation: int,
        final_cursor: str,
        counters: _Counters,
        cleanup_dispatcher: BackgroundJobDispatcher,
    ) -> int:
        try:
            state = db.scalar(
                select(KnowledgeSourceSyncState)
                .where(
                    KnowledgeSourceSyncState.tenant_id == context.tenant_id,
                    KnowledgeSourceSyncState.source_id == context.source_id,
                )
                .with_for_update()
            )
            source = db.scalar(
                select(KnowledgeSource)
                .where(
                    KnowledgeSource.tenant_id == context.tenant_id,
                    KnowledgeSource.source_id == context.source_id,
                )
                .with_for_update()
            )
            if (
                state is None
                or source is None
                or state.scope_kind != "SMB_SHARE"
                or state.scope_ref != context.scope_ref
                or state.change_cursor != prior_cursor
                or state.sync_generation != prior_generation
            ):
                raise NasSmbSyncFailed(NasSmbSyncErrorCode.CONCURRENT_SYNC)
            missing = tuple(
                db.scalars(
                    select(KnowledgeSourceItem)
                    .where(
                        KnowledgeSourceItem.tenant_id == context.tenant_id,
                        KnowledgeSourceItem.source_id == context.source_id,
                        KnowledgeSourceItem.status == "ACTIVE",
                        KnowledgeSourceItem.source_item_id.not_in(observed),
                    )
                    .with_for_update()
                )
            )
            for item in missing:
                document = db.scalar(
                    select(Document)
                    .where(
                        Document.tenant_id == context.tenant_id,
                        Document.document_id == item.document_id,
                        Document.source_id == context.source_id,
                        Document.lifecycle_status == "ACTIVE",
                    )
                    .with_for_update()
                )
                if document is None:
                    raise NasSmbSyncFailed(NasSmbSyncErrorCode.PERSISTENCE_FAILED)
                building_mapping = db.scalar(
                    select(KnowledgeRuntimeMapping.mapping_id).where(
                        KnowledgeRuntimeMapping.tenant_id == context.tenant_id,
                        KnowledgeRuntimeMapping.document_id == document.document_id,
                        KnowledgeRuntimeMapping.status == "BUILDING",
                    )
                )
                if building_mapping is not None:
                    raise NasSmbSyncFailed(NasSmbSyncErrorCode.CONCURRENT_SYNC)
                item.status = "RECONCILE_REQUIRED"
                item.updated_at = datetime.now(timezone.utc)
                document.lifecycle_status = "DELETING"
                document.active_document_version_id = None
                payload = DocumentCleanupJobPayload(
                    tenant_id=context.tenant_id,
                    document_id=document.document_id,
                )
                if cleanup_dispatcher.enqueue_document_cleanup(payload) is not True:
                    raise NasSmbSyncFailed(NasSmbSyncErrorCode.CLEANUP_QUEUE_FAILED)
            db.flush()
            pending = int(
                db.scalar(
                    select(func.count())
                    .select_from(KnowledgeSourceItem)
                    .where(
                        KnowledgeSourceItem.tenant_id == context.tenant_id,
                        KnowledgeSourceItem.source_id == context.source_id,
                        KnowledgeSourceItem.status == "RECONCILE_REQUIRED",
                    )
                )
                or 0
            )
            counters.reconcile_required = pending
            completed_at = datetime.now(timezone.utc)
            state.change_cursor = final_cursor
            state.sync_generation = prior_generation + 1
            state.status = "DEGRADED" if pending else "HEALTHY"
            state.last_successful_sync_at = completed_at
            state.last_error_code = "NAS_SMB:DELETE_PENDING" if pending else None
            state.updated_at = completed_at
            source.health_status = state.status
            source.freshness_status = "STALE" if pending else "CURRENT"
            db.add(
                Event(
                    event_type="knowledge_source.sync_completed",
                    tenant_id=context.tenant_id,
                    actor_type="SYSTEM",
                    source="gateway.nas_smb_sync",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="knowledge_source",
                    resource_id=str(context.source_id),
                    payload={
                        "sync_generation": state.sync_generation,
                        "processed_files": counters.processed_files,
                        "ready_files": counters.ready_files,
                        "unchanged_files": counters.unchanged_files,
                        "skipped_files": counters.skipped_files,
                        "reconcile_required": pending,
                        "status": state.status,
                    },
                )
            )
            db.commit()
            return state.sync_generation
        except NasSmbSyncFailed:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise NasSmbSyncFailed(NasSmbSyncErrorCode.PERSISTENCE_FAILED) from None

    @staticmethod
    def _commit_failure(
        db: Session, *, context: _SyncContext, code: NasSmbSyncErrorCode
    ) -> None:
        try:
            db.rollback()
            state = db.scalar(
                select(KnowledgeSourceSyncState)
                .where(
                    KnowledgeSourceSyncState.tenant_id == context.tenant_id,
                    KnowledgeSourceSyncState.source_id == context.source_id,
                )
                .with_for_update()
            )
            source = db.scalar(
                select(KnowledgeSource)
                .where(
                    KnowledgeSource.tenant_id == context.tenant_id,
                    KnowledgeSource.source_id == context.source_id,
                )
                .with_for_update()
            )
            if state is None or source is None:
                db.rollback()
                return
            state.status = "AUTH_REQUIRED" if code == NasSmbSyncErrorCode.CREDENTIAL_INVALID else "DEGRADED"
            state.last_error_code = f"NAS_SMB:{code.value}"
            state.updated_at = datetime.now(timezone.utc)
            source.health_status = state.status
            source.freshness_status = "STALE"
            db.add(
                Event(
                    event_type="knowledge_source.sync_failed",
                    tenant_id=context.tenant_id,
                    actor_type="SYSTEM",
                    source="gateway.nas_smb_sync",
                    severity="ERROR",
                    sensitivity="STANDARD",
                    resource_type="knowledge_source",
                    resource_id=str(context.source_id),
                    payload={"failure_code": state.last_error_code, "status": state.status},
                )
            )
            db.commit()
        except Exception:
            db.rollback()
