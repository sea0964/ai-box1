from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
import re
from typing import Any, Protocol

from pgqueuer.models import Job
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.background_jobs import GoogleDriveSyncJobPayload
from app.config import DeploymentMode, RuntimeIngestionWorkerSettings
from app.dify_runtime_adapter import DifyKnowledgeRuntimeAdapter
from app.docling_evidence_normalizer import (
    DoclingEvidenceNormalizer,
    FixedDoclingBackend,
    LocalArtifactPreflight,
)
from app.evidence_normalizer import EvidenceNormalizer
from app.google_drive_sync_service import GoogleDriveSyncFailed, GoogleDriveSyncService
from app.models import (
    KnowledgeSource,
    KnowledgeSourceSyncState,
    MembershipRole,
    Role,
    TenantMembership,
)
from app.pgqueuer_runtime import (
    GOOGLE_DRIVE_SYNC_ENTRYPOINT,
    PgQueuerBackgroundJobDispatcher,
)
from app.runtime_adapter import KnowledgeRuntimeAdapter
from app.runtime_binding import RuntimeBindingAdapterFactory, RuntimeBindingResolver
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore, SecretStore


_SAFE_CODE = re.compile(r"^[A-Z0-9_:-]{1,200}$")


class SessionFactory(Protocol):
    def __call__(self) -> AbstractContextManager[Session]: ...


class GoogleDriveSyncJobProcessor(Protocol):
    def process(self, payload: GoogleDriveSyncJobPayload) -> None: ...


class GoogleDriveSyncPreparationFailed(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code if _SAFE_CODE.fullmatch(code) else "WORKER:PREPARATION_FAILED"
        super().__init__("Google Drive sync preparation failed.")


class GoogleDriveSyncWorkerError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code if _SAFE_CODE.fullmatch(code) else "WORKER:INVALID_FAILURE_CODE"
        super().__init__("Google Drive sync worker failed.")


class GoogleDriveSyncJobHandler:
    def __init__(self, processor: GoogleDriveSyncJobProcessor) -> None:
        self._processor = processor

    async def __call__(self, job: Job) -> None:
        try:
            if job.payload is None:
                raise ValueError("payload is required")
            payload = GoogleDriveSyncJobPayload.from_bytes(job.payload)
        except Exception:
            raise GoogleDriveSyncWorkerError("WORKER:INVALID_PAYLOAD") from None
        try:
            await asyncio.to_thread(self._processor.process, payload)
        except GoogleDriveSyncFailed as exc:
            raise GoogleDriveSyncWorkerError(
                f"GOOGLE_DRIVE:{exc.code.value}"
            ) from None
        except GoogleDriveSyncPreparationFailed as exc:
            raise GoogleDriveSyncWorkerError(exc.code) from None
        except Exception:
            raise GoogleDriveSyncWorkerError("WORKER:UNEXPECTED") from None


def register_google_drive_sync_entrypoint(
    pgqueuer: Any,
    handler: GoogleDriveSyncJobHandler,
) -> Any:
    @pgqueuer.entrypoint(
        GOOGLE_DRIVE_SYNC_ENTRYPOINT,
        concurrency_limit=1,
        on_failure="hold",
    )
    async def google_drive_sync(job: Job) -> None:
        await handler(job)

    return google_drive_sync


RuntimeAdapterFactory = Callable[
    [Session, GoogleDriveSyncJobPayload, SecretStore, str],
    KnowledgeRuntimeAdapter,
]
SyncOperation = Callable[..., object]


def _runtime_adapter(
    db: Session,
    payload: GoogleDriveSyncJobPayload,
    secret_store: SecretStore,
    dify_base_url: str,
) -> KnowledgeRuntimeAdapter:
    source = db.scalar(
        select(KnowledgeSource).where(
            KnowledgeSource.tenant_id == payload.tenant_id,
            KnowledgeSource.source_id == payload.source_id,
            KnowledgeSource.source_type == "GOOGLE_DRIVE",
        )
    )
    if source is None:
        raise GoogleDriveSyncPreparationFailed("GOOGLE_DRIVE:TARGET_NOT_FOUND")
    binding = RuntimeBindingResolver.resolve(
        db,
        tenant_id=payload.tenant_id,
        knowledge_base_id=source.knowledge_base_id,
        runtime_type="DIFY",
    )
    transport = RuntimeBindingAdapterFactory.dify_transport(
        db,
        binding=binding,
        secret_store=secret_store,
        base_url=dify_base_url,
        timeout_seconds=30,
    )
    return DifyKnowledgeRuntimeAdapter(transport, discover_dataset_profile=True)


class BoundGoogleDriveSyncJobProcessor:
    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        normalizer: EvidenceNormalizer,
        secret_store: SecretStore,
        dify_base_url: str,
        scratch_directory: Path,
        max_file_bytes: int,
        configured_deployment_mode: DeploymentMode,
        app_version: str,
        source_commit_sha: str | None,
        runtime_adapter_factory: RuntimeAdapterFactory = _runtime_adapter,
        sync_operation: SyncOperation = GoogleDriveSyncService.sync_once,
        refresh_operation: SyncOperation = (
            GoogleDriveSyncService.refresh_selected_folder_once
        ),
    ) -> None:
        self._session_factory = session_factory
        self._normalizer = normalizer
        self._secret_store = secret_store
        self._dify_base_url = dify_base_url
        self._scratch_directory = scratch_directory
        self._max_file_bytes = max_file_bytes
        self._configured_deployment_mode = configured_deployment_mode
        self._app_version = app_version
        self._source_commit_sha = source_commit_sha
        self._runtime_adapter_factory = runtime_adapter_factory
        self._sync_operation = sync_operation
        self._refresh_operation = refresh_operation

    @staticmethod
    def _validate_current_authority(
        db: Session,
        payload: GoogleDriveSyncJobPayload,
    ) -> bool:
        sources = tuple(
            db.scalars(
                select(KnowledgeSource).where(
                    KnowledgeSource.tenant_id == payload.tenant_id,
                    KnowledgeSource.source_type == "GOOGLE_DRIVE",
                )
            ).all()
        )
        if len(sources) != 1 or sources[0].source_id != payload.source_id:
            raise GoogleDriveSyncPreparationFailed("GOOGLE_DRIVE:TARGET_NOT_FOUND")
        state = db.scalar(
            select(KnowledgeSourceSyncState).where(
                KnowledgeSourceSyncState.tenant_id == payload.tenant_id,
                KnowledgeSourceSyncState.source_id == payload.source_id,
            )
        )
        if (
            state is None
            or state.scope_kind != "GOOGLE_DRIVE_FOLDER"
            or state.scope_ref != payload.selected_folder_id
            or state.sync_generation != payload.observed_sync_generation
        ):
            raise GoogleDriveSyncPreparationFailed("GOOGLE_DRIVE:STALE_REQUEST")
        membership = db.scalar(
            select(TenantMembership).where(
                TenantMembership.tenant_id == payload.tenant_id,
                TenantMembership.membership_id == payload.actor_membership_id,
                TenantMembership.membership_status == "ACTIVE",
            )
        )
        is_admin = db.scalar(
            select(MembershipRole.membership_id)
            .join(
                Role,
                (Role.tenant_id == MembershipRole.tenant_id)
                & (Role.role_id == MembershipRole.role_id),
            )
            .where(
                MembershipRole.tenant_id == payload.tenant_id,
                MembershipRole.membership_id == payload.actor_membership_id,
                Role.name == "TENANT_ADMIN",
                Role.status == "ACTIVE",
            )
        )
        if membership is None or is_admin is None:
            raise GoogleDriveSyncPreparationFailed("GOOGLE_DRIVE:ACTOR_UNAUTHORIZED")
        return state.change_cursor is not None

    def process(self, payload: GoogleDriveSyncJobPayload) -> None:
        with self._session_factory() as db:
            has_cursor = self._validate_current_authority(db, payload)
            runtime_adapter = self._runtime_adapter_factory(
                db,
                payload,
                self._secret_store,
                self._dify_base_url,
            )
            operation = self._refresh_operation if has_cursor else self._sync_operation
            operation_kwargs = {
                "tenant_id": payload.tenant_id,
                "source_id": payload.source_id,
                "selected_folder_id": payload.selected_folder_id,
                "actor_membership_id": payload.actor_membership_id,
                "secret_store": self._secret_store,
                "normalizer": self._normalizer,
                "runtime_adapter": runtime_adapter,
                "scratch_directory": self._scratch_directory,
                "max_file_bytes": self._max_file_bytes,
                "configured_deployment_mode": self._configured_deployment_mode,
                "app_version": self._app_version,
                "source_commit_sha": self._source_commit_sha,
            }
            if has_cursor:
                operation_kwargs["cleanup_dispatcher"] = (
                    PgQueuerBackgroundJobDispatcher(db)
                )
            operation(db, **operation_kwargs)


def build_google_drive_sync_processor(
    settings: RuntimeIngestionWorkerSettings,
) -> BoundGoogleDriveSyncJobProcessor:
    preflight = LocalArtifactPreflight(
        manifest_path=settings.normalizer_artifact_manifest,
        tokenizer_root=settings.normalizer_tokenizer_root,
        docling_artifacts_root=settings.docling_artifacts_root,
    )
    normalizer = DoclingEvidenceNormalizer(
        FixedDoclingBackend(
            preflight=preflight,
            tokenizer_root=settings.normalizer_tokenizer_root,
            docling_artifacts_root=settings.docling_artifacts_root,
            ocr_enabled=settings.normalizer_ocr_enabled,
            max_tokens=settings.normalizer_max_tokens,
            num_threads=settings.normalizer_num_threads,
        )
    )
    session_factory = sessionmaker(
        bind=create_engine(settings.database_url, pool_pre_ping=True, future=True),
        autoflush=False,
        expire_on_commit=False,
    )
    return BoundGoogleDriveSyncJobProcessor(
        session_factory=session_factory,
        normalizer=normalizer,
        secret_store=LocalEncryptedSecretStore(EnvironmentMasterKeyProvider()),
        dify_base_url=settings.dify_internal_url,
        scratch_directory=settings.runtime_ingestion_scratch_root,
        max_file_bytes=52_428_800,
        configured_deployment_mode=settings.deployment_mode,
        app_version=settings.app_version,
        source_commit_sha=settings.source_commit_sha,
    )
