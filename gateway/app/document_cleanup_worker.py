from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from datetime import timedelta
from typing import Any, AsyncIterator, Protocol
from uuid import UUID

import psycopg
from pgqueuer import PgQueuer
from pgqueuer.adapters.drivers.psycopg import PsycopgDriver
from pgqueuer.adapters.persistence.qb import (
    QueryBuilderEnvironment,
    QueryQueueBuilder,
    QuerySchedulerBuilder,
)
from pgqueuer.domain.settings import DBSettings
from pgqueuer.errors import RetryRequested
from pgqueuer.models import Job
from pgqueuer.queries import Queries
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.background_jobs import (
    DocumentCleanupJobPayload,
    DocumentCleanupProcessFailed,
)
from app.config import (
    DocumentCleanupWorkerSettings,
    get_document_cleanup_worker_settings,
)
from app.pgqueuer_runtime import DOCUMENT_CLEANUP_ENTRYPOINT, PGQUEUER_SCHEMA
from app.dify_runtime_adapter import DifyKnowledgeRuntimeAdapter, JsonTransport
from app.models import (
    Document,
    Event,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    KnowledgeSourceItem,
    KnowledgeSourceSyncState,
    UploadedFile,
)
from app.original_file_store import (
    InvalidStorageKey,
    LocalOriginalFileStore,
    OriginalFileStore,
    OriginalFileStoreError,
    OriginalStorageUnavailable,
)
from app.runtime_adapter import (
    KnowledgeRuntimeAdapter,
    RuntimeAdapterError,
)
from app.runtime_binding import (
    RuntimeBindingAdapterFactory,
    RuntimeBindingDescriptor,
    RuntimeBindingError,
)
from app.secret_store import (
    EnvironmentMasterKeyProvider,
    LocalEncryptedSecretStore,
    SecretStore,
)


_SAFE_CODE_PATTERN = re.compile(r"^[A-Z0-9_:-]{1,200}$")
_EXTERNAL_CLEANUP_POLICIES = {
    "NAS_SMB": {
        "scope_kind": "SMB_SHARE",
        "pending_error": "NAS_SMB:DELETE_PENDING",
        "reconcile_error": "NAS_SMB:DELETE_PENDING",
    },
    "GOOGLE_DRIVE": {
        "scope_kind": "GOOGLE_DRIVE_FOLDER",
        "pending_error": "GOOGLE_DRIVE:DELETE_PENDING",
        "reconcile_error": "GOOGLE_DRIVE:RECONCILE_REQUIRED",
    },
}
_TRANSIENT_CLEANUP_FAILURES = frozenset(
    {
        "CLEANUP:INGESTION_IN_PROGRESS",
        "DATABASE:UNAVAILABLE",
        "ORIGINAL:UNAVAILABLE",
        "RUNTIME:RATE_LIMITED",
        "RUNTIME:UNAVAILABLE",
        "RUNTIME:TIMEOUT",
        "RUNTIME:AMBIGUOUS_WRITE",
        "RUNTIME_BINDING:UNAVAILABLE",
        "RUNTIME_BINDING:CREDENTIAL_UNAVAILABLE",
    }
)


class DocumentCleanupJobProcessor(Protocol):
    def process(self, payload: DocumentCleanupJobPayload) -> None: ...

    def record_terminal_failure(
        self,
        payload: DocumentCleanupJobPayload,
        code: str,
    ) -> None: ...


class SessionFactory(Protocol):
    def __call__(self) -> AbstractContextManager[Session]: ...


TransportFactory = Callable[..., JsonTransport]
RuntimeAdapterFactory = Callable[[JsonTransport], KnowledgeRuntimeAdapter]


@dataclass(frozen=True)
class _RuntimeRetirement:
    mapping_id: UUID
    runtime_dataset_id: str
    runtime_document_id: str
    adapter: KnowledgeRuntimeAdapter


@dataclass(frozen=True)
class _CleanupPlan:
    storage_keys: tuple[str, ...]
    retirements: tuple[_RuntimeRetirement, ...]


def _safe_rollback(db: Session) -> None:
    try:
        db.rollback()
    except Exception:
        pass


def _manual_cleanup_trace(db: Session, payload: DocumentCleanupJobPayload) -> str | None:
    """Read the committed product request; never change queue identity for telemetry."""
    return db.scalar(
        select(Event.trace_id).where(
            Event.tenant_id == payload.tenant_id,
            Event.event_type == "document.cleanup_requested",
            Event.source == "gateway.manual_upload_cleanup",
            Event.resource_type == "document",
            Event.resource_id == str(payload.document_id),
        ).order_by(Event.occurred_at.desc(), Event.event_id.desc()).limit(1)
    )


def _historical_binding_descriptor(
    binding: KnowledgeRuntimeBinding,
) -> RuntimeBindingDescriptor:
    if (
        binding.runtime_dataset_id is None
        or binding.credential_ref is None
        or binding.last_validated_at is None
    ):
        raise DocumentCleanupProcessFailed("RUNTIME_BINDING:UNAVAILABLE")
    try:
        return RuntimeBindingDescriptor(
            binding_id=binding.binding_id,
            tenant_id=binding.tenant_id,
            knowledge_base_id=binding.knowledge_base_id,
            runtime_type=binding.runtime_type,
            runtime_generation_id=binding.runtime_generation_id,
            runtime_dataset_id=binding.runtime_dataset_id,
            credential_ref=binding.credential_ref,
            last_validated_at=binding.last_validated_at,
        )
    except RuntimeBindingError:
        raise DocumentCleanupProcessFailed(
            "RUNTIME_BINDING:UNAVAILABLE"
        ) from None


class BoundDocumentCleanupJobProcessor:
    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        file_store: OriginalFileStore,
        secret_store: SecretStore,
        dify_base_url: str,
        transport_factory: TransportFactory = RuntimeBindingAdapterFactory.dify_transport,
        runtime_adapter_factory: RuntimeAdapterFactory = DifyKnowledgeRuntimeAdapter,
    ) -> None:
        self._session_factory = session_factory
        self._file_store = file_store
        self._secret_store = secret_store
        self._dify_base_url = dify_base_url
        self._transport_factory = transport_factory
        self._runtime_adapter_factory = runtime_adapter_factory

    def _prepare(self, payload: DocumentCleanupJobPayload) -> _CleanupPlan | None:
        with self._session_factory() as db:
            try:
                document = db.scalar(
                    select(Document)
                    .where(
                        Document.tenant_id == payload.tenant_id,
                        Document.document_id == payload.document_id,
                    )
                    .with_for_update()
                )
                if document is None or document.lifecycle_status == "DELETED":
                    db.rollback()
                    return None
                if document.lifecycle_status != "DELETING":
                    db.rollback()
                    raise DocumentCleanupProcessFailed("CLEANUP:INVALID_STATE")

                mappings = tuple(
                    db.scalars(
                        select(KnowledgeRuntimeMapping)
                        .where(
                            KnowledgeRuntimeMapping.tenant_id == payload.tenant_id,
                            KnowledgeRuntimeMapping.document_id == payload.document_id,
                        )
                        .order_by(KnowledgeRuntimeMapping.mapping_id)
                    )
                )
                if any(mapping.status == "BUILDING" for mapping in mappings):
                    db.rollback()
                    raise DocumentCleanupProcessFailed(
                        "CLEANUP:INGESTION_IN_PROGRESS"
                    )

                uploaded_files = tuple(
                    db.scalars(
                        select(UploadedFile)
                        .where(
                            UploadedFile.tenant_id == payload.tenant_id,
                            UploadedFile.document_id == payload.document_id,
                        )
                        .order_by(UploadedFile.uploaded_file_id)
                    )
                )
                external_items = tuple(
                    db.scalars(
                        select(KnowledgeSourceItem).where(
                            KnowledgeSourceItem.tenant_id == payload.tenant_id,
                            KnowledgeSourceItem.document_id == payload.document_id,
                        )
                    )
                )
                if document.source_id is None:
                    if not uploaded_files or external_items:
                        db.rollback()
                        raise DocumentCleanupProcessFailed(
                            "ORIGINAL:MISSING_PRODUCT_RECORD"
                        )
                else:
                    source = db.scalar(
                        select(KnowledgeSource).where(
                            KnowledgeSource.tenant_id == payload.tenant_id,
                            KnowledgeSource.source_id == document.source_id,
                        )
                    )
                    policy = (
                        _EXTERNAL_CLEANUP_POLICIES.get(source.source_type)
                        if source is not None
                        else None
                    )
                    sync_state = db.scalar(
                        select(KnowledgeSourceSyncState).where(
                            KnowledgeSourceSyncState.tenant_id == payload.tenant_id,
                            KnowledgeSourceSyncState.source_id == document.source_id,
                            KnowledgeSourceSyncState.scope_kind
                            == (policy["scope_kind"] if policy is not None else ""),
                        )
                    )
                    if (
                        source is None
                        or policy is None
                        or sync_state is None
                        or sync_state.status != "DEGRADED"
                        or sync_state.last_error_code != policy["pending_error"]
                        or uploaded_files
                        or len(external_items) != 1
                        or external_items[0].source_id != document.source_id
                        or external_items[0].status != "RECONCILE_REQUIRED"
                    ):
                        db.rollback()
                        raise DocumentCleanupProcessFailed(
                            "SOURCE_ITEM:INVALID_STATE"
                        )

                adapters: dict[UUID, KnowledgeRuntimeAdapter] = {}
                retirements: list[_RuntimeRetirement] = []
                for mapping in mappings:
                    if mapping.runtime_document_id is None:
                        continue
                    if (
                        mapping.runtime_type != "DIFY"
                        or mapping.runtime_generation_id is None
                        or mapping.runtime_dataset_id is None
                    ):
                        db.rollback()
                        raise DocumentCleanupProcessFailed(
                            "RUNTIME_BINDING:UNAVAILABLE"
                        )
                    matches = tuple(
                        db.scalars(
                            select(KnowledgeRuntimeBinding).where(
                                KnowledgeRuntimeBinding.tenant_id
                                == payload.tenant_id,
                                KnowledgeRuntimeBinding.knowledge_base_id
                                == mapping.knowledge_base_id,
                                KnowledgeRuntimeBinding.runtime_type
                                == mapping.runtime_type,
                                KnowledgeRuntimeBinding.runtime_generation_id
                                == mapping.runtime_generation_id,
                                KnowledgeRuntimeBinding.runtime_dataset_id
                                == mapping.runtime_dataset_id,
                            )
                        )
                    )
                    if len(matches) != 1:
                        db.rollback()
                        raise DocumentCleanupProcessFailed(
                            "RUNTIME_BINDING:UNAVAILABLE"
                        )
                    binding = _historical_binding_descriptor(matches[0])
                    adapter = adapters.get(binding.binding_id)
                    if adapter is None:
                        transport = self._transport_factory(
                            db,
                            binding=binding,
                            secret_store=self._secret_store,
                            base_url=self._dify_base_url,
                        )
                        adapter = self._runtime_adapter_factory(transport)
                        adapters[binding.binding_id] = adapter
                    retirements.append(
                        _RuntimeRetirement(
                            mapping_id=mapping.mapping_id,
                            runtime_dataset_id=mapping.runtime_dataset_id,
                            runtime_document_id=mapping.runtime_document_id,
                            adapter=adapter,
                        )
                    )

                plan = _CleanupPlan(
                    storage_keys=tuple(
                        uploaded.storage_key for uploaded in uploaded_files
                    ),
                    retirements=tuple(retirements),
                )
                db.rollback()
                return plan
            except DocumentCleanupProcessFailed:
                _safe_rollback(db)
                raise
            except RuntimeBindingError as exc:
                _safe_rollback(db)
                raise DocumentCleanupProcessFailed(exc.code.value) from None
            except RuntimeAdapterError as exc:
                _safe_rollback(db)
                raise DocumentCleanupProcessFailed(
                    f"RUNTIME:{exc.code.value}"
                ) from None
            except SQLAlchemyError:
                _safe_rollback(db)
                raise DocumentCleanupProcessFailed("DATABASE:UNAVAILABLE") from None
            except Exception:
                _safe_rollback(db)
                raise DocumentCleanupProcessFailed(
                    "WORKER:PREPARATION_FAILED"
                ) from None

    def _finalize(
        self,
        payload: DocumentCleanupJobPayload,
        *,
        deleted_original_count: int,
    ) -> None:
        with self._session_factory() as db:
            try:
                document = db.scalar(
                    select(Document)
                    .where(
                        Document.tenant_id == payload.tenant_id,
                        Document.document_id == payload.document_id,
                    )
                    .with_for_update()
                )
                if document is None or document.lifecycle_status == "DELETED":
                    db.rollback()
                    return
                if document.lifecycle_status != "DELETING":
                    db.rollback()
                    raise DocumentCleanupProcessFailed("CLEANUP:INVALID_STATE")

                mappings = tuple(
                    db.scalars(
                        select(KnowledgeRuntimeMapping)
                        .where(
                            KnowledgeRuntimeMapping.tenant_id == payload.tenant_id,
                            KnowledgeRuntimeMapping.document_id == payload.document_id,
                        )
                        .with_for_update()
                    )
                )
                if any(mapping.status == "BUILDING" for mapping in mappings):
                    db.rollback()
                    raise DocumentCleanupProcessFailed(
                        "CLEANUP:INGESTION_IN_PROGRESS"
                    )
                uploaded_files = tuple(
                    db.scalars(
                        select(UploadedFile)
                        .where(
                            UploadedFile.tenant_id == payload.tenant_id,
                            UploadedFile.document_id == payload.document_id,
                        )
                        .with_for_update()
                    )
                )
                external_item = None
                external_source = None
                external_sync_state = None
                if document.source_id is not None:
                    external_source = db.scalar(
                        select(KnowledgeSource)
                        .where(
                            KnowledgeSource.tenant_id == payload.tenant_id,
                            KnowledgeSource.source_id == document.source_id,
                        )
                        .with_for_update()
                    )
                    policy = (
                        _EXTERNAL_CLEANUP_POLICIES.get(external_source.source_type)
                        if external_source is not None
                        else None
                    )
                    external_sync_state = db.scalar(
                        select(KnowledgeSourceSyncState)
                        .where(
                            KnowledgeSourceSyncState.tenant_id == payload.tenant_id,
                            KnowledgeSourceSyncState.source_id == document.source_id,
                            KnowledgeSourceSyncState.scope_kind
                            == (policy["scope_kind"] if policy is not None else ""),
                        )
                        .with_for_update()
                    )
                    external_items = tuple(
                        db.scalars(
                            select(KnowledgeSourceItem)
                            .where(
                                KnowledgeSourceItem.tenant_id == payload.tenant_id,
                                KnowledgeSourceItem.document_id == payload.document_id,
                                KnowledgeSourceItem.source_id == document.source_id,
                            )
                            .with_for_update()
                        )
                    )
                    if (
                        external_source is None
                        or policy is None
                        or external_sync_state is None
                        or external_sync_state.status != "DEGRADED"
                        or external_sync_state.last_error_code
                        != policy["pending_error"]
                        or len(external_items) != 1
                        or external_items[0].status != "RECONCILE_REQUIRED"
                    ):
                        db.rollback()
                        raise DocumentCleanupProcessFailed("SOURCE_ITEM:INVALID_STATE")
                    external_item = external_items[0]
                now = datetime.now(timezone.utc)
                for mapping in mappings:
                    mapping.status = "RETIRED"
                for uploaded in uploaded_files:
                    if uploaded.deleted_at is None:
                        uploaded.deleted_at = now
                if external_item is not None:
                    external_item.status = "DELETED"
                    external_item.updated_at = now
                document.lifecycle_status = "DELETED"
                document.active_document_version_id = None
                if external_item is not None:
                    db.add(
                        Event(
                            event_type="knowledge_source.item_delete_confirmed",
                            tenant_id=payload.tenant_id,
                            actor_type="SYSTEM",
                            source="gateway.document_cleanup_worker",
                            severity="INFO",
                            sensitivity="STANDARD",
                            resource_type="knowledge_source_item",
                            resource_id=str(external_item.source_item_mapping_id),
                            payload={
                                "source_type": external_source.source_type,
                                "status": "DELETED",
                            },
                        )
                    )
                    db.flush()
                    pending = int(
                        db.scalar(
                            select(func.count())
                            .select_from(KnowledgeSourceItem)
                            .where(
                                KnowledgeSourceItem.tenant_id == payload.tenant_id,
                                KnowledgeSourceItem.source_id == document.source_id,
                                KnowledgeSourceItem.status == "RECONCILE_REQUIRED",
                            )
                        )
                        or 0
                    )
                    if pending == 0:
                        external_sync_state.status = "HEALTHY"
                        external_sync_state.last_error_code = None
                        external_sync_state.updated_at = now
                        external_source.health_status = "HEALTHY"
                        external_source.freshness_status = "CURRENT"
                    else:
                        remaining_deletes = int(
                            db.scalar(
                                select(func.count())
                                .select_from(KnowledgeSourceItem)
                                .join(
                                    Document,
                                    (Document.tenant_id == KnowledgeSourceItem.tenant_id)
                                    & (Document.document_id == KnowledgeSourceItem.document_id),
                                )
                                .where(
                                    KnowledgeSourceItem.tenant_id == payload.tenant_id,
                                    KnowledgeSourceItem.source_id == document.source_id,
                                    KnowledgeSourceItem.status == "RECONCILE_REQUIRED",
                                    Document.lifecycle_status == "DELETING",
                                )
                            )
                            or 0
                        )
                        external_sync_state.last_error_code = (
                            policy["pending_error"]
                            if remaining_deletes
                            else policy["reconcile_error"]
                        )
                        external_sync_state.updated_at = now
                db.add(
                    Event(
                        event_type="document.cleanup_succeeded",
                        trace_id=_manual_cleanup_trace(db, payload),
                        tenant_id=payload.tenant_id,
                        actor_type="SYSTEM",
                        source="gateway.document_cleanup_worker",
                        severity="INFO",
                        sensitivity="STANDARD",
                        resource_type="document",
                        resource_id=str(payload.document_id),
                        payload={
                            "retired_mapping_count": len(mappings),
                            "deleted_original_count": deleted_original_count,
                            "status": "DELETED",
                        },
                    )
                )
                db.commit()
            except DocumentCleanupProcessFailed:
                _safe_rollback(db)
                raise
            except SQLAlchemyError:
                _safe_rollback(db)
                raise DocumentCleanupProcessFailed("DATABASE:UNAVAILABLE") from None
            except Exception:
                _safe_rollback(db)
                raise DocumentCleanupProcessFailed("DATABASE:UNAVAILABLE") from None

    def process(self, payload: DocumentCleanupJobPayload) -> None:
        plan = self._prepare(payload)
        if plan is None:
            return

        for retirement in plan.retirements:
            try:
                retirement.adapter.retire_document(
                    retirement.runtime_dataset_id,
                    retirement.runtime_document_id,
                )
            except RuntimeAdapterError as exc:
                raise DocumentCleanupProcessFailed(
                    f"RUNTIME:{exc.code.value}"
                ) from None
            except Exception:
                raise DocumentCleanupProcessFailed("RUNTIME:UNEXPECTED") from None

        for storage_key in plan.storage_keys:
            try:
                self._file_store.delete(storage_key)
            except OriginalStorageUnavailable:
                raise DocumentCleanupProcessFailed("ORIGINAL:UNAVAILABLE") from None
            except InvalidStorageKey:
                raise DocumentCleanupProcessFailed("ORIGINAL:INVALID_KEY") from None
            except OriginalFileStoreError:
                raise DocumentCleanupProcessFailed("ORIGINAL:FAILED") from None
            except Exception:
                raise DocumentCleanupProcessFailed("ORIGINAL:UNAVAILABLE") from None

        self._finalize(
            payload,
            deleted_original_count=len(plan.storage_keys),
        )

    def record_terminal_failure(
        self,
        payload: DocumentCleanupJobPayload,
        code: str,
    ) -> None:
        safe_code = (
            code
            if _SAFE_CODE_PATTERN.fullmatch(code)
            else "WORKER:INVALID_FAILURE_CODE"
        )
        with self._session_factory() as db:
            try:
                document = db.scalar(
                    select(Document)
                    .where(
                        Document.tenant_id == payload.tenant_id,
                        Document.document_id == payload.document_id,
                        Document.lifecycle_status == "DELETING",
                    )
                    .with_for_update()
                )
                if document is None:
                    db.rollback()
                    return
                existing = tuple(
                    db.scalars(
                        select(Event).where(
                            Event.tenant_id == payload.tenant_id,
                            Event.event_type == "document.cleanup_failed",
                            Event.resource_type == "document",
                            Event.resource_id == str(payload.document_id),
                        )
                    )
                )
                if any(
                    event.payload.get("failure_code") == safe_code
                    for event in existing
                ):
                    db.rollback()
                    return
                db.add(
                    Event(
                        event_type="document.cleanup_failed",
                        trace_id=_manual_cleanup_trace(db, payload),
                        tenant_id=payload.tenant_id,
                        actor_type="SYSTEM",
                        source="gateway.document_cleanup_worker",
                        severity="ERROR",
                        sensitivity="STANDARD",
                        resource_type="document",
                        resource_id=str(payload.document_id),
                        payload={
                            "failure_code": safe_code,
                            "status": "DELETING",
                        },
                    )
                )
                db.commit()
            except Exception:
                _safe_rollback(db)


class DocumentCleanupWorkerError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = (
            code
            if _SAFE_CODE_PATTERN.fullmatch(code)
            else "WORKER:INVALID_FAILURE_CODE"
        )
        super().__init__("Document cleanup worker failed.")


class DocumentCleanupJobHandler:
    def __init__(
        self,
        processor: DocumentCleanupJobProcessor,
        *,
        max_attempts: int = 8,
        initial_retry_delay: timedelta = timedelta(seconds=5),
        maximum_retry_delay: timedelta = timedelta(minutes=15),
    ) -> None:
        if max_attempts < 0:
            raise ValueError("max_attempts must be nonnegative")
        if initial_retry_delay < timedelta(0):
            raise ValueError("initial_retry_delay must be nonnegative")
        if maximum_retry_delay < initial_retry_delay:
            raise ValueError(
                "maximum_retry_delay must not be less than initial_retry_delay"
            )
        self._processor = processor
        self._max_attempts = max_attempts
        self._initial_retry_delay = initial_retry_delay
        self._maximum_retry_delay = maximum_retry_delay

    def _record_terminal_failure(
        self,
        payload: DocumentCleanupJobPayload,
        code: str,
    ) -> None:
        try:
            self._processor.record_terminal_failure(payload, code)
        except Exception:
            pass

    async def __call__(self, job: Job) -> None:
        try:
            if job.payload is None:
                raise ValueError("payload is required")
            payload = DocumentCleanupJobPayload.from_bytes(job.payload)
        except Exception:
            raise DocumentCleanupWorkerError("WORKER:INVALID_PAYLOAD") from None

        try:
            await asyncio.to_thread(self._processor.process, payload)
        except DocumentCleanupProcessFailed as exc:
            code = (
                exc.code
                if _SAFE_CODE_PATTERN.fullmatch(exc.code)
                else "WORKER:INVALID_FAILURE_CODE"
            )
            if code in _TRANSIENT_CLEANUP_FAILURES and job.attempts < self._max_attempts:
                retry_delay = min(
                    self._initial_retry_delay * (2**job.attempts),
                    self._maximum_retry_delay,
                )
                raise RetryRequested(delay=retry_delay, reason=code) from None
            await asyncio.to_thread(self._record_terminal_failure, payload, code)
            raise DocumentCleanupWorkerError(code) from None
        except Exception:
            code = "WORKER:UNEXPECTED"
            await asyncio.to_thread(self._record_terminal_failure, payload, code)
            raise DocumentCleanupWorkerError(code) from None


def register_document_cleanup_entrypoint(
    pgqueuer: Any,
    handler: DocumentCleanupJobHandler,
) -> Any:
    @pgqueuer.entrypoint(
        DOCUMENT_CLEANUP_ENTRYPOINT,
        concurrency_limit=1,
        on_failure="hold",
    )
    async def document_cleanup(job: Job) -> None:
        await handler(job)

    return document_cleanup


def build_document_cleanup_processor(
    settings: DocumentCleanupWorkerSettings | None = None,
) -> BoundDocumentCleanupJobProcessor:
    cleanup_settings = settings or get_document_cleanup_worker_settings()
    session_factory = sessionmaker(
        bind=create_engine(
            cleanup_settings.database_url,
            pool_pre_ping=True,
            future=True,
        ),
        autoflush=False,
        expire_on_commit=False,
    )
    return BoundDocumentCleanupJobProcessor(
        session_factory=session_factory,
        file_store=LocalOriginalFileStore(
            cleanup_settings.original_filestore_root
        ),
        secret_store=LocalEncryptedSecretStore(EnvironmentMasterKeyProvider()),
        dify_base_url=cleanup_settings.dify_internal_url,
    )


def _psycopg_database_url(settings: DocumentCleanupWorkerSettings) -> str:
    return settings.database_url.render_as_string(hide_password=False).replace(
        "postgresql+psycopg://",
        "postgresql://",
        1,
    )


@asynccontextmanager
async def worker_factory() -> AsyncIterator[PgQueuer]:
    settings = get_document_cleanup_worker_settings()
    processor = build_document_cleanup_processor(settings)
    queue_settings = DBSettings(db_schema=PGQUEUER_SCHEMA)
    connection = await psycopg.AsyncConnection.connect(
        _psycopg_database_url(settings),
        autocommit=True,
        application_name="aibox-document-cleanup-worker",
    )
    driver = PsycopgDriver(connection)
    queries = Queries(
        driver=driver,
        qbe=QueryBuilderEnvironment(settings=queue_settings),
        qbq=QueryQueueBuilder(settings=queue_settings),
        qbs=QuerySchedulerBuilder(settings=queue_settings),
    )
    pgqueuer = PgQueuer(
        driver,
        channel=queue_settings.channel,
        queries=queries,
    )
    register_document_cleanup_entrypoint(
        pgqueuer,
        DocumentCleanupJobHandler(processor),
    )
    try:
        async with driver:
            yield pgqueuer
    finally:
        await connection.close()
