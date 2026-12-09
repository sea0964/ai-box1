from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager, asynccontextmanager
from datetime import timedelta
from functools import partial
from pathlib import Path
import re
from typing import AsyncIterator, Protocol

import psycopg
from pgqueuer import PgQueuer
from pgqueuer.adapters.drivers.psycopg import PsycopgDriver
from pgqueuer.adapters.persistence.qb import (
    QueryBuilderEnvironment,
    QueryQueueBuilder,
    QuerySchedulerBuilder,
)
from pgqueuer.domain.settings import DBSettings
from pgqueuer.queries import Queries

from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.background_jobs import (
    RuntimeIngestionJobPayload,
    RuntimeIngestionProcessFailed,
)
from app.dify_runtime_adapter import DifyKnowledgeRuntimeAdapter, JsonTransport
from app.docling_evidence_normalizer import (
    DoclingEvidenceNormalizer,
    FixedDoclingBackend,
    LocalArtifactPreflight,
)
from app.config import (
    DeploymentMode,
    RuntimeIngestionWorkerSettings,
    get_runtime_ingestion_worker_settings,
)
from app.evidence_normalizer import EvidenceNormalizer
from app.models import (
    Document,
    DocumentVersion,
    Event,
    KnowledgeBase,
    KnowledgeRuntimeMapping,
)
from app.google_drive_sync_worker import (
    GoogleDriveSyncJobHandler,
    build_google_drive_sync_processor,
    register_google_drive_sync_entrypoint,
)
from app.original_file_store import LocalOriginalFileStore, OriginalFileStore
from app.pgqueuer_runtime import (
    PGQUEUER_SCHEMA,
    PgQueuerBackgroundJobDispatcher,
    RuntimeIngestionJobHandler,
    has_retained_reminder_job,
    register_runtime_ingestion_entrypoint,
    resume_accepted_failed_reminder_job,
)
from app.runtime_adapter import KnowledgeRuntimeAdapter, RuntimeAdapterError
from app.line_messaging_adapter import LineMessagingAdapter
from app.reminder_service import (
    ReminderDeliveryProcessor,
    recover_pending_reminder_deliveries,
    register_reminder_push_entrypoint,
)
from app.runtime_binding import (
    RuntimeBindingAdapterFactory,
    RuntimeBindingDescriptor,
    RuntimeBindingError,
    RuntimeBindingResolver,
)
from app.runtime_ingestion_service import RuntimeIngestionRequest, RuntimeIngestionService
from app.secret_store import (
    EnvironmentMasterKeyProvider,
    LocalEncryptedSecretStore,
    SecretStore,
)


class RuntimeIngestionPreparationFailed(RuntimeIngestionProcessFailed):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.args = ("Runtime ingestion preparation failed.",)


class SessionFactory(Protocol):
    def __call__(self) -> AbstractContextManager[Session]: ...


BindingLookup = Callable[
    [Session, RuntimeIngestionJobPayload],
    RuntimeBindingDescriptor,
]
TransportFactory = Callable[..., JsonTransport]
RuntimeAdapterFactory = Callable[[JsonTransport], KnowledgeRuntimeAdapter]
IngestionProcess = Callable[..., object]
PreparationFailureRecorder = Callable[
    [Session, RuntimeIngestionJobPayload, str],
    None,
]
_SAFE_FAILURE_CODE = re.compile(r"^[A-Z0-9_:-]{1,200}$")


def resolve_current_binding(
    db: Session,
    payload: RuntimeIngestionJobPayload,
) -> RuntimeBindingDescriptor:
    try:
        knowledge_base_id = db.scalar(
            select(Document.knowledge_base_id)
            .join(
                DocumentVersion,
                DocumentVersion.document_id == Document.document_id,
            )
            .join(
                KnowledgeBase,
                KnowledgeBase.knowledge_base_id == Document.knowledge_base_id,
            )
            .where(
                DocumentVersion.document_version_id == payload.document_version_id,
                Document.tenant_id == payload.tenant_id,
                Document.lifecycle_status == "ACTIVE",
                KnowledgeBase.tenant_id == payload.tenant_id,
                KnowledgeBase.status == "ACTIVE",
            )
        )
    except SQLAlchemyError:
        raise RuntimeIngestionPreparationFailed(
            "RUNTIME_BINDING:UNAVAILABLE"
        ) from None
    if knowledge_base_id is None:
        raise RuntimeIngestionPreparationFailed("RUNTIME_BINDING:UNAVAILABLE")
    try:
        return RuntimeBindingResolver.resolve(
            db,
            tenant_id=payload.tenant_id,
            knowledge_base_id=knowledge_base_id,
            runtime_type=payload.runtime_type,
        )
    except RuntimeBindingError:
        raise RuntimeIngestionPreparationFailed(
            "RUNTIME_BINDING:UNAVAILABLE"
        ) from None


def record_preparation_failure(
    db: Session,
    payload: RuntimeIngestionJobPayload,
    code: str,
) -> None:
    safe_code = code if _SAFE_FAILURE_CODE.fullmatch(code) else "WORKER:PREPARATION_FAILED"
    try:
        db.rollback()
        row = db.execute(
            select(DocumentVersion, Document, KnowledgeBase)
            .join(Document, Document.document_id == DocumentVersion.document_id)
            .join(
                KnowledgeBase,
                KnowledgeBase.knowledge_base_id == Document.knowledge_base_id,
            )
            .where(
                DocumentVersion.document_version_id == payload.document_version_id,
                Document.tenant_id == payload.tenant_id,
                Document.lifecycle_status == "ACTIVE",
                KnowledgeBase.tenant_id == payload.tenant_id,
                KnowledgeBase.status == "ACTIVE",
            )
            .with_for_update(of=DocumentVersion)
        ).one_or_none()
        if row is None:
            db.rollback()
            return
        version, document, knowledge_base = row
        existing = db.scalar(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.tenant_id == payload.tenant_id,
                KnowledgeRuntimeMapping.document_version_id
                == payload.document_version_id,
                KnowledgeRuntimeMapping.runtime_type == payload.runtime_type,
                KnowledgeRuntimeMapping.runtime_generation_id
                == payload.runtime_generation_id,
                KnowledgeRuntimeMapping.runtime_dataset_id
                == payload.runtime_dataset_id,
                KnowledgeRuntimeMapping.runtime_document_id.is_(None),
                KnowledgeRuntimeMapping.status == "FAILED",
                KnowledgeRuntimeMapping.last_error == safe_code,
            )
        )
        if existing is not None:
            db.rollback()
            return

        mapping = KnowledgeRuntimeMapping(
            tenant_id=payload.tenant_id,
            knowledge_base_id=knowledge_base.knowledge_base_id,
            document_id=document.document_id,
            document_version_id=version.document_version_id,
            runtime_type=payload.runtime_type,
            runtime_generation_id=payload.runtime_generation_id,
            runtime_dataset_id=payload.runtime_dataset_id,
            status="FAILED",
            last_error=safe_code,
        )
        db.add(mapping)
        db.flush()
        if not (
            document.active_document_version_id == version.document_version_id
            and version.readiness_status == "READY"
        ):
            version.readiness_status = "FAILED"
        db.add(
            Event(
                event_type="document.runtime_ingestion_failed",
                tenant_id=payload.tenant_id,
                actor_type="SYSTEM",
                source="gateway.runtime_ingestion_worker",
                severity="ERROR",
                sensitivity="STANDARD",
                resource_type="document",
                resource_id=str(document.document_id),
                payload={
                    "document_version_id": str(version.document_version_id),
                    "runtime_mapping_id": str(mapping.mapping_id),
                    "failure_code": safe_code,
                    "status": "FAILED",
                },
            )
        )
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


class BoundRuntimeIngestionJobProcessor:
    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        file_store: OriginalFileStore,
        normalizer: EvidenceNormalizer,
        secret_store: SecretStore,
        dify_base_url: str,
        scratch_directory: Path,
        configured_deployment_mode: DeploymentMode = "CUSTOMER_OWNED_CLOUD_PRIVATE",
        app_version: str = "0.1.0",
        source_commit_sha: str | None = None,
        binding_lookup: BindingLookup = resolve_current_binding,
        transport_factory: TransportFactory = RuntimeBindingAdapterFactory.dify_transport,
        runtime_adapter_factory: RuntimeAdapterFactory = partial(
            DifyKnowledgeRuntimeAdapter, discover_dataset_profile=True
        ),
        ingestion_process: IngestionProcess = RuntimeIngestionService.process,
        preparation_failure_recorder: PreparationFailureRecorder = record_preparation_failure,
    ) -> None:
        self._session_factory = session_factory
        self._file_store = file_store
        self._normalizer = normalizer
        self._secret_store = secret_store
        self._dify_base_url = dify_base_url
        self._scratch_directory = scratch_directory
        self._configured_deployment_mode = configured_deployment_mode
        self._app_version = app_version
        self._source_commit_sha = source_commit_sha
        self._binding_lookup = binding_lookup
        self._transport_factory = transport_factory
        self._runtime_adapter_factory = runtime_adapter_factory
        self._ingestion_process = ingestion_process
        self._preparation_failure_recorder = preparation_failure_recorder

    @staticmethod
    def _require_exact_binding(
        payload: RuntimeIngestionJobPayload,
        binding: RuntimeBindingDescriptor,
    ) -> None:
        if (
            binding.tenant_id != payload.tenant_id
            or binding.runtime_type != payload.runtime_type
            or binding.runtime_generation_id != payload.runtime_generation_id
            or binding.runtime_dataset_id != payload.runtime_dataset_id
        ):
            raise RuntimeIngestionPreparationFailed("RUNTIME_BINDING:STALE")

    def process(
        self,
        payload: RuntimeIngestionJobPayload,
        *,
        recover_stalled_attempt: bool,
        replay_active_ready: bool = False,
    ) -> None:
        with self._session_factory() as db:
            try:
                binding = self._binding_lookup(db, payload)
                self._require_exact_binding(payload, binding)
                transport = self._transport_factory(
                    db,
                    binding=binding,
                    secret_store=self._secret_store,
                    base_url=self._dify_base_url,
                )
                runtime_adapter = self._runtime_adapter_factory(transport)
            except RuntimeBindingError as exc:
                failure = RuntimeIngestionPreparationFailed(exc.code.value)
                self._preparation_failure_recorder(db, payload, failure.code)
                raise failure from None
            except RuntimeAdapterError as exc:
                failure = RuntimeIngestionPreparationFailed(f"RUNTIME:{exc.code.value}")
                self._preparation_failure_recorder(db, payload, failure.code)
                raise failure from None
            except RuntimeIngestionPreparationFailed as failure:
                self._preparation_failure_recorder(db, payload, failure.code)
                raise
            except Exception:
                failure = RuntimeIngestionPreparationFailed(
                    "WORKER:PREPARATION_FAILED"
                )
                self._preparation_failure_recorder(db, payload, failure.code)
                raise failure from None

            self._ingestion_process(
                db,
                request=RuntimeIngestionRequest(
                    tenant_id=payload.tenant_id,
                    document_version_id=payload.document_version_id,
                    runtime_type=payload.runtime_type,
                    runtime_generation_id=payload.runtime_generation_id,
                    runtime_dataset_id=payload.runtime_dataset_id,
                ),
                file_store=self._file_store,
                normalizer=self._normalizer,
                runtime_adapter=runtime_adapter,
                scratch_directory=self._scratch_directory,
                recover_stalled_attempt=recover_stalled_attempt,
                replay_active_ready=replay_active_ready,
                configured_deployment_mode=self._configured_deployment_mode,
                app_version=self._app_version,
                source_commit_sha=self._source_commit_sha,
            )


def build_runtime_ingestion_processor(
    settings: RuntimeIngestionWorkerSettings | None = None,
) -> BoundRuntimeIngestionJobProcessor:
    runtime_settings = settings or get_runtime_ingestion_worker_settings()
    preflight = LocalArtifactPreflight(
        manifest_path=runtime_settings.normalizer_artifact_manifest,
        tokenizer_root=runtime_settings.normalizer_tokenizer_root,
        docling_artifacts_root=runtime_settings.docling_artifacts_root,
    )
    normalizer = DoclingEvidenceNormalizer(
        FixedDoclingBackend(
            preflight=preflight,
            tokenizer_root=runtime_settings.normalizer_tokenizer_root,
            docling_artifacts_root=runtime_settings.docling_artifacts_root,
            ocr_enabled=runtime_settings.normalizer_ocr_enabled,
            max_tokens=runtime_settings.normalizer_max_tokens,
            num_threads=runtime_settings.normalizer_num_threads,
        )
    )
    session_factory = sessionmaker(
        bind=create_engine(
            runtime_settings.database_url,
            pool_pre_ping=True,
            future=True,
        ),
        autoflush=False,
        expire_on_commit=False,
    )
    return BoundRuntimeIngestionJobProcessor(
        session_factory=session_factory,
        file_store=LocalOriginalFileStore(
            runtime_settings.original_filestore_root
        ),
        normalizer=normalizer,
        secret_store=LocalEncryptedSecretStore(EnvironmentMasterKeyProvider()),
        dify_base_url=runtime_settings.dify_internal_url,
        scratch_directory=runtime_settings.runtime_ingestion_scratch_root,
        configured_deployment_mode=runtime_settings.deployment_mode,
        app_version=runtime_settings.app_version,
        source_commit_sha=runtime_settings.source_commit_sha,
    )


def _psycopg_database_url(settings: RuntimeIngestionWorkerSettings) -> str:
    return settings.database_url.render_as_string(hide_password=False).replace(
        "postgresql+psycopg://",
        "postgresql://",
        1,
    )


def build_reminder_delivery_processor(session_factory, *,
                                      secret_store: SecretStore | None = None) -> ReminderDeliveryProcessor:
    store = secret_store or LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
    sender = LineMessagingAdapter(secret_store=store,
        credential_session_factory=session_factory)
    # Engineering lease bounds a single call (SDK connect 3s/read 5s); it is
    # not a customer-facing reminder lifetime or retry schedule.
    return ReminderDeliveryProcessor(session_factory, sender,
        claim_lease=timedelta(seconds=30))


@asynccontextmanager
async def worker_factory() -> AsyncIterator[PgQueuer]:
    settings = get_runtime_ingestion_worker_settings()
    processor = build_runtime_ingestion_processor(settings)
    google_drive_sync_processor = build_google_drive_sync_processor(settings)
    queue_settings = DBSettings(db_schema=PGQUEUER_SCHEMA)
    connection = await psycopg.AsyncConnection.connect(
        _psycopg_database_url(settings),
        autocommit=True,
        application_name="aibox-runtime-ingestion-worker",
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
    register_runtime_ingestion_entrypoint(
        pgqueuer,
        RuntimeIngestionJobHandler(processor),
    )
    register_google_drive_sync_entrypoint(
        pgqueuer,
        GoogleDriveSyncJobHandler(google_drive_sync_processor),
    )
    reminder_engine = None
    try:
        reminder_engine = create_engine(settings.database_url, pool_pre_ping=True)
        reminder_sessions = sessionmaker(
            bind=reminder_engine, expire_on_commit=False,
        )
        await asyncio.to_thread(recover_pending_reminder_deliveries,
            reminder_sessions, PgQueuerBackgroundJobDispatcher,
            has_retained_job=has_retained_reminder_job,
            resume_failed_job=resume_accepted_failed_reminder_job)
        register_reminder_push_entrypoint(pgqueuer,
            build_reminder_delivery_processor(reminder_sessions))
        async with driver:
            yield pgqueuer
    finally:
        try:
            await connection.close()
        finally:
            if reminder_engine is not None:
                reminder_engine.dispose()
