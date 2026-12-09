from __future__ import annotations

import hashlib
import os
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Callable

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
from app.google_drive_adapter import (
    GoogleDriveAdapter,
    GoogleDriveAdapterError,
    GoogleDriveChange,
    GoogleDriveErrorCode,
    GoogleDriveFile,
)
from app.models import (
    Document,
    DocumentVersion,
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
from app.runtime_adapter import KnowledgeRuntimeAdapter
from app.runtime_ingestion_service import (
    RuntimeIngestionFailed,
    RuntimeIngestionRequest,
    RuntimeIngestionRejected,
    RuntimeIngestionService,
)
from app.secret_store import SecretStore


_GOOGLE_DRIVE_SECRET_TYPE = "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
_SUPPORTED_MEDIA_TYPES = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }
)
_MAX_PAGES = 10_000


class GoogleDriveSyncErrorCode(StrEnum):
    TARGET_NOT_FOUND = "TARGET_NOT_FOUND"
    SCOPE_MISMATCH = "SCOPE_MISMATCH"
    CREDENTIAL_INVALID = "CREDENTIAL_INVALID"
    OAUTH_REFRESH_REVOKED = "OAUTH_REFRESH_REVOKED"
    PROVIDER_UNAUTHORIZED = "PROVIDER_UNAUTHORIZED"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    PROVIDER_INVALID = "PROVIDER_INVALID"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    RUNTIME_FAILED = "RUNTIME_FAILED"
    CONCURRENT_SYNC = "CONCURRENT_SYNC"
    CLEANUP_QUEUE_FAILED = "CLEANUP_QUEUE_FAILED"
    PERSISTENCE_FAILED = "PERSISTENCE_FAILED"


_SAFE_MESSAGES = {
    GoogleDriveSyncErrorCode.TARGET_NOT_FOUND: "Google Drive sync target is unavailable.",
    GoogleDriveSyncErrorCode.SCOPE_MISMATCH: "Google Drive selected folder does not match the registered scope.",
    GoogleDriveSyncErrorCode.CREDENTIAL_INVALID: "Google Drive credential reference is invalid.",
    GoogleDriveSyncErrorCode.OAUTH_REFRESH_REVOKED: (
        "Google Drive OAuth authorization was revoked."
    ),
    GoogleDriveSyncErrorCode.PROVIDER_UNAUTHORIZED: "Google Drive authorization failed.",
    GoogleDriveSyncErrorCode.PROVIDER_UNAVAILABLE: "Google Drive is temporarily unavailable.",
    GoogleDriveSyncErrorCode.PROVIDER_INVALID: "Google Drive returned invalid source state.",
    GoogleDriveSyncErrorCode.FILE_TOO_LARGE: "Google Drive file exceeds the configured limit.",
    GoogleDriveSyncErrorCode.RUNTIME_FAILED: "Knowledge runtime ingestion failed.",
    GoogleDriveSyncErrorCode.CONCURRENT_SYNC: "Google Drive sync state changed concurrently.",
    GoogleDriveSyncErrorCode.CLEANUP_QUEUE_FAILED: "Google Drive cleanup could not be queued.",
    GoogleDriveSyncErrorCode.PERSISTENCE_FAILED: "Google Drive sync state could not be persisted.",
}


class GoogleDriveSyncFailed(RuntimeError):
    def __init__(self, code: GoogleDriveSyncErrorCode) -> None:
        self.code = code
        super().__init__(_SAFE_MESSAGES[code])


@dataclass(frozen=True)
class GoogleDriveSyncResult:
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
    credential_ref: uuid.UUID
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


def _map_adapter_error(error: GoogleDriveAdapterError) -> GoogleDriveSyncErrorCode:
    if error.code == GoogleDriveErrorCode.CREDENTIAL_INVALID:
        return GoogleDriveSyncErrorCode.CREDENTIAL_INVALID
    if error.code == GoogleDriveErrorCode.OAUTH_REFRESH_REVOKED:
        return GoogleDriveSyncErrorCode.OAUTH_REFRESH_REVOKED
    if error.code == GoogleDriveErrorCode.UNAUTHORIZED:
        return GoogleDriveSyncErrorCode.PROVIDER_UNAUTHORIZED
    if error.code == GoogleDriveErrorCode.FILE_TOO_LARGE:
        return GoogleDriveSyncErrorCode.FILE_TOO_LARGE
    if error.code == GoogleDriveErrorCode.INVALID_RESPONSE:
        return GoogleDriveSyncErrorCode.PROVIDER_INVALID
    return GoogleDriveSyncErrorCode.PROVIDER_UNAVAILABLE


def _canonical_uuid(value: object) -> uuid.UUID:
    if not isinstance(value, str):
        raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.CREDENTIAL_INVALID)
    try:
        parsed = uuid.UUID(value)
    except (TypeError, ValueError, AttributeError):
        raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.CREDENTIAL_INVALID) from None
    if str(parsed) != value:
        raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.CREDENTIAL_INVALID)
    return parsed


class GoogleDriveSyncService:
    @staticmethod
    def refresh_selected_folder_once(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        source_id: uuid.UUID,
        selected_folder_id: str,
        actor_membership_id: uuid.UUID,
        secret_store: SecretStore,
        normalizer: EvidenceNormalizer,
        runtime_adapter: KnowledgeRuntimeAdapter,
        cleanup_dispatcher: BackgroundJobDispatcher,
        scratch_directory: Path,
        max_file_bytes: int,
        configured_deployment_mode: DeploymentMode = "CUSTOMER_OWNED_CLOUD_PRIVATE",
        app_version: str = "0.1.0",
        source_commit_sha: str | None = None,
        activation_probe_attempts: int = 5,
        activation_poll_interval_seconds: float = 1.0,
        adapter_factory: Callable[..., GoogleDriveAdapter] = GoogleDriveAdapter.from_secret_store,
    ) -> GoogleDriveSyncResult:
        if (
            not isinstance(tenant_id, uuid.UUID)
            or not isinstance(source_id, uuid.UUID)
            or not isinstance(actor_membership_id, uuid.UUID)
            or not isinstance(selected_folder_id, str)
            or not selected_folder_id
            or len(selected_folder_id) > 255
            or isinstance(max_file_bytes, bool)
            or not isinstance(max_file_bytes, int)
            or max_file_bytes <= 0
        ):
            raise ValueError("Google Drive sync request is invalid")

        context, prior_cursor, prior_generation = GoogleDriveSyncService._load_context(
            db,
            tenant_id=tenant_id,
            source_id=source_id,
            selected_folder_id=selected_folder_id,
            actor_membership_id=actor_membership_id,
        )
        if prior_cursor is None:
            raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.CONCURRENT_SYNC)

        try:
            pending_cleanup = db.scalar(
                select(Document.document_id)
                .join(
                    KnowledgeSourceItem,
                    (KnowledgeSourceItem.tenant_id == Document.tenant_id)
                    & (KnowledgeSourceItem.document_id == Document.document_id),
                )
                .where(
                    Document.tenant_id == tenant_id,
                    Document.source_id == source_id,
                    Document.lifecycle_status == "DELETING",
                    KnowledgeSourceItem.tenant_id == tenant_id,
                    KnowledgeSourceItem.source_id == source_id,
                    KnowledgeSourceItem.status == "RECONCILE_REQUIRED",
                )
                .limit(1)
            )
            db.rollback()
            if pending_cleanup is not None:
                raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.CONCURRENT_SYNC)
            drive = adapter_factory(
                db,
                tenant_id=tenant_id,
                credential_ref=context.credential_ref,
                secret_store=secret_store,
            )
            counters = _Counters()
            GoogleDriveSyncService._scan_initial(
                db,
                drive=drive,
                context=context,
                selected_folder_id=selected_folder_id,
                normalizer=normalizer,
                runtime_adapter=runtime_adapter,
                scratch_directory=scratch_directory,
                max_file_bytes=max_file_bytes,
                counters=counters,
                configured_deployment_mode=configured_deployment_mode,
                app_version=app_version,
                source_commit_sha=source_commit_sha,
                activation_probe_attempts=activation_probe_attempts,
                activation_poll_interval_seconds=activation_poll_interval_seconds,
            )
            confirmed_deleted_ids = GoogleDriveSyncService._confirmed_deletion_candidates(
                db,
                drive=drive,
                context=context,
                selected_folder_id=selected_folder_id,
            )
            next_generation = GoogleDriveSyncService._commit_success(
                db,
                context=context,
                selected_folder_id=selected_folder_id,
                prior_cursor=prior_cursor,
                prior_generation=prior_generation,
                final_cursor=prior_cursor,
                counters=counters,
                cleanup_dispatcher=cleanup_dispatcher,
                confirmed_deleted_ids=confirmed_deleted_ids,
            )
            return GoogleDriveSyncResult(
                source_id=source_id,
                sync_generation=next_generation,
                change_cursor=prior_cursor,
                processed_files=counters.processed_files,
                ready_files=counters.ready_files,
                unchanged_files=counters.unchanged_files,
                skipped_files=counters.skipped_files,
                reconcile_required=counters.reconcile_required,
            )
        except GoogleDriveSyncFailed as error:
            if error.code != GoogleDriveSyncErrorCode.CONCURRENT_SYNC:
                GoogleDriveSyncService._commit_failure(
                    db,
                    context=context,
                    code=error.code,
                )
            raise
        except GoogleDriveAdapterError as error:
            code = _map_adapter_error(error)
            GoogleDriveSyncService._commit_failure(db, context=context, code=code)
            raise GoogleDriveSyncFailed(code) from None
        except (RuntimeIngestionFailed, RuntimeIngestionRejected):
            code = GoogleDriveSyncErrorCode.RUNTIME_FAILED
            GoogleDriveSyncService._commit_failure(db, context=context, code=code)
            raise GoogleDriveSyncFailed(code) from None
        except Exception:
            code = GoogleDriveSyncErrorCode.PERSISTENCE_FAILED
            GoogleDriveSyncService._commit_failure(db, context=context, code=code)
            raise GoogleDriveSyncFailed(code) from None

    @staticmethod
    def sync_once(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        source_id: uuid.UUID,
        selected_folder_id: str,
        actor_membership_id: uuid.UUID,
        secret_store: SecretStore,
        normalizer: EvidenceNormalizer,
        runtime_adapter: KnowledgeRuntimeAdapter,
        scratch_directory: Path,
        max_file_bytes: int,
        configured_deployment_mode: DeploymentMode = "CUSTOMER_OWNED_CLOUD_PRIVATE",
        app_version: str = "0.1.0",
        source_commit_sha: str | None = None,
        activation_probe_attempts: int = 5,
        activation_poll_interval_seconds: float = 1.0,
        adapter_factory: Callable[..., GoogleDriveAdapter] = GoogleDriveAdapter.from_secret_store,
    ) -> GoogleDriveSyncResult:
        if (
            not isinstance(tenant_id, uuid.UUID)
            or not isinstance(source_id, uuid.UUID)
            or not isinstance(actor_membership_id, uuid.UUID)
            or not isinstance(selected_folder_id, str)
            or not selected_folder_id
            or len(selected_folder_id) > 255
            or isinstance(max_file_bytes, bool)
            or not isinstance(max_file_bytes, int)
            or max_file_bytes <= 0
        ):
            raise ValueError("Google Drive sync request is invalid")

        context, prior_cursor, prior_generation = GoogleDriveSyncService._load_context(
            db,
            tenant_id=tenant_id,
            source_id=source_id,
            selected_folder_id=selected_folder_id,
            actor_membership_id=actor_membership_id,
        )

        try:
            drive = adapter_factory(
                db,
                tenant_id=tenant_id,
                credential_ref=context.credential_ref,
                secret_store=secret_store,
            )
            counters = _Counters()
            if prior_cursor is None:
                start_cursor = drive.get_start_page_token()
                GoogleDriveSyncService._scan_initial(
                    db,
                    drive=drive,
                    context=context,
                    selected_folder_id=selected_folder_id,
                    normalizer=normalizer,
                    runtime_adapter=runtime_adapter,
                    scratch_directory=scratch_directory,
                    max_file_bytes=max_file_bytes,
                    counters=counters,
                    configured_deployment_mode=configured_deployment_mode,
                    app_version=app_version,
                    source_commit_sha=source_commit_sha,
                    activation_probe_attempts=activation_probe_attempts,
                    activation_poll_interval_seconds=activation_poll_interval_seconds,
                )
            else:
                start_cursor = prior_cursor

            final_cursor = GoogleDriveSyncService._consume_changes(
                db,
                drive=drive,
                context=context,
                selected_folder_id=selected_folder_id,
                start_cursor=start_cursor,
                normalizer=normalizer,
                runtime_adapter=runtime_adapter,
                scratch_directory=scratch_directory,
                max_file_bytes=max_file_bytes,
                counters=counters,
                configured_deployment_mode=configured_deployment_mode,
                app_version=app_version,
                source_commit_sha=source_commit_sha,
                activation_probe_attempts=activation_probe_attempts,
                activation_poll_interval_seconds=activation_poll_interval_seconds,
            )
            next_generation = GoogleDriveSyncService._commit_success(
                db,
                context=context,
                selected_folder_id=selected_folder_id,
                prior_cursor=prior_cursor,
                prior_generation=prior_generation,
                final_cursor=final_cursor,
                counters=counters,
            )
            return GoogleDriveSyncResult(
                source_id=source_id,
                sync_generation=next_generation,
                change_cursor=final_cursor,
                processed_files=counters.processed_files,
                ready_files=counters.ready_files,
                unchanged_files=counters.unchanged_files,
                skipped_files=counters.skipped_files,
                reconcile_required=counters.reconcile_required,
            )
        except GoogleDriveSyncFailed as error:
            if error.code != GoogleDriveSyncErrorCode.CONCURRENT_SYNC:
                GoogleDriveSyncService._commit_failure(
                    db,
                    context=context,
                    code=error.code,
                )
            raise
        except GoogleDriveAdapterError as error:
            code = _map_adapter_error(error)
            GoogleDriveSyncService._commit_failure(db, context=context, code=code)
            raise GoogleDriveSyncFailed(code) from None
        except (RuntimeIngestionFailed, RuntimeIngestionRejected):
            code = GoogleDriveSyncErrorCode.RUNTIME_FAILED
            GoogleDriveSyncService._commit_failure(db, context=context, code=code)
            raise GoogleDriveSyncFailed(code) from None
        except Exception:
            code = GoogleDriveSyncErrorCode.PERSISTENCE_FAILED
            GoogleDriveSyncService._commit_failure(db, context=context, code=code)
            raise GoogleDriveSyncFailed(code) from None

    @staticmethod
    def _load_context(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        source_id: uuid.UUID,
        selected_folder_id: str,
        actor_membership_id: uuid.UUID,
    ) -> tuple[_SyncContext, str | None, int]:
        try:
            row = db.execute(
                select(KnowledgeSource, KnowledgeBase, TenantMembership)
                .join(
                    KnowledgeBase,
                    KnowledgeBase.knowledge_base_id == KnowledgeSource.knowledge_base_id,
                )
                .join(
                    TenantMembership,
                    TenantMembership.membership_id == actor_membership_id,
                )
                .join(Tenant, Tenant.tenant_id == KnowledgeSource.tenant_id)
                .where(
                    KnowledgeSource.source_id == source_id,
                    KnowledgeSource.tenant_id == tenant_id,
                    KnowledgeSource.source_type == "GOOGLE_DRIVE",
                    KnowledgeBase.tenant_id == tenant_id,
                    KnowledgeBase.status == "ACTIVE",
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.membership_status == "ACTIVE",
                    Tenant.status == "ACTIVE",
                )
                .with_for_update(of=KnowledgeSource)
            ).one_or_none()
            if row is None:
                raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.TARGET_NOT_FOUND)
            source, knowledge_base, _membership = row
            credential_ref = _canonical_uuid(source.credential_ref)
            secret_id = db.scalar(
                select(secret_records.c.secret_id).where(
                    secret_records.c.tenant_id == tenant_id,
                    secret_records.c.secret_id == credential_ref,
                    secret_records.c.secret_type == _GOOGLE_DRIVE_SECRET_TYPE,
                    secret_records.c.status == "ACTIVE",
                )
            )
            bindings = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(
                        KnowledgeRuntimeBinding.tenant_id == tenant_id,
                        KnowledgeRuntimeBinding.knowledge_base_id
                        == knowledge_base.knowledge_base_id,
                        KnowledgeRuntimeBinding.status == "ACTIVE",
                    )
                )
            )
            if secret_id != credential_ref:
                raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.CREDENTIAL_INVALID)
            if len(bindings) != 1 or bindings[0].runtime_dataset_id is None:
                raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.TARGET_NOT_FOUND)
            binding = bindings[0]
            state = db.scalar(
                select(KnowledgeSourceSyncState)
                .where(
                    KnowledgeSourceSyncState.tenant_id == tenant_id,
                    KnowledgeSourceSyncState.source_id == source_id,
                )
                .with_for_update()
            )
            if state is None:
                state = KnowledgeSourceSyncState(
                    tenant_id=tenant_id,
                    source_id=source_id,
                    scope_kind="GOOGLE_DRIVE_FOLDER",
                    scope_ref=selected_folder_id,
                    change_cursor=None,
                    sync_generation=0,
                    status="NEVER_SYNCED",
                )
                db.add(state)
                db.flush()
            elif (
                state.scope_kind != "GOOGLE_DRIVE_FOLDER"
                or state.scope_ref != selected_folder_id
            ):
                raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.SCOPE_MISMATCH)
            prior_cursor = state.change_cursor
            prior_generation = state.sync_generation
            context = _SyncContext(
                tenant_id=tenant_id,
                source_id=source_id,
                knowledge_base_id=knowledge_base.knowledge_base_id,
                actor_membership_id=actor_membership_id,
                credential_ref=credential_ref,
                runtime_type=binding.runtime_type,
                runtime_generation_id=binding.runtime_generation_id,
                runtime_dataset_id=binding.runtime_dataset_id,
            )
            db.commit()
            return context, prior_cursor, prior_generation
        except GoogleDriveSyncFailed:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PERSISTENCE_FAILED) from None

    @staticmethod
    def _scan_initial(
        db: Session,
        *,
        drive: GoogleDriveAdapter,
        context: _SyncContext,
        selected_folder_id: str,
        normalizer: EvidenceNormalizer,
        runtime_adapter: KnowledgeRuntimeAdapter,
        scratch_directory: Path,
        max_file_bytes: int,
        counters: _Counters,
        configured_deployment_mode: DeploymentMode,
        app_version: str,
        source_commit_sha: str | None,
        activation_probe_attempts: int,
        activation_poll_interval_seconds: float,
    ) -> None:
        page_token: str | None = None
        seen: set[str] = set()
        observed_supported_ids: set[str] = set()
        for _page_number in range(_MAX_PAGES):
            page = drive.list_selected_folder_page(
                selected_folder_id,
                page_token=page_token,
            )
            for file in page.files:
                if (
                    not file.trashed
                    and selected_folder_id in file.parents
                    and file.mime_type in _SUPPORTED_MEDIA_TYPES
                ):
                    observed_supported_ids.add(file.file_id)
                GoogleDriveSyncService._process_file(
                    db,
                    drive=drive,
                    context=context,
                    selected_folder_id=selected_folder_id,
                    file=file,
                    normalizer=normalizer,
                    runtime_adapter=runtime_adapter,
                    scratch_directory=scratch_directory,
                    max_file_bytes=max_file_bytes,
                    counters=counters,
                    configured_deployment_mode=configured_deployment_mode,
                    app_version=app_version,
                    source_commit_sha=source_commit_sha,
                    activation_probe_attempts=activation_probe_attempts,
                    activation_poll_interval_seconds=activation_poll_interval_seconds,
                )
            if page.next_page_token is None:
                GoogleDriveSyncService._reconcile_unobserved_initial_items(
                    db,
                    context=context,
                    observed_supported_ids=observed_supported_ids,
                    counters=counters,
                )
                return
            if page.next_page_token in seen:
                raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PROVIDER_INVALID)
            seen.add(page.next_page_token)
            page_token = page.next_page_token
        raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PROVIDER_INVALID)

    @staticmethod
    def _reconcile_unobserved_initial_items(
        db: Session,
        *,
        context: _SyncContext,
        observed_supported_ids: set[str],
        counters: _Counters,
    ) -> None:
        try:
            active_ids = tuple(
                db.scalars(
                    select(KnowledgeSourceItem.source_item_id).where(
                        KnowledgeSourceItem.tenant_id == context.tenant_id,
                        KnowledgeSourceItem.source_id == context.source_id,
                        KnowledgeSourceItem.status == "ACTIVE",
                    )
                )
            )
            db.rollback()
            for file_id in active_ids:
                if file_id not in observed_supported_ids:
                    GoogleDriveSyncService._mark_reconcile(
                        db,
                        context=context,
                        file_id=file_id,
                        counters=counters,
                    )
        except GoogleDriveSyncFailed:
            raise
        except Exception:
            db.rollback()
            raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PERSISTENCE_FAILED) from None

    @staticmethod
    def _confirmed_deletion_candidates(
        db: Session,
        *,
        drive: GoogleDriveAdapter,
        context: _SyncContext,
        selected_folder_id: str,
    ) -> tuple[str, ...]:
        try:
            candidates = tuple(
                db.scalars(
                    select(KnowledgeSourceItem.source_item_id).where(
                        KnowledgeSourceItem.tenant_id == context.tenant_id,
                        KnowledgeSourceItem.source_id == context.source_id,
                        KnowledgeSourceItem.status == "RECONCILE_REQUIRED",
                    )
                )
            )
            db.rollback()
            confirmed: list[str] = []
            for file_id in candidates:
                try:
                    file = drive.get_file_metadata(file_id)
                except GoogleDriveAdapterError as exc:
                    if exc.code == GoogleDriveErrorCode.NOT_FOUND:
                        continue
                    raise
                if file.file_id != file_id:
                    raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PROVIDER_INVALID)
                if file.trashed:
                    confirmed.append(file_id)
                    continue
                if (
                    selected_folder_id in file.parents
                    and file.mime_type in _SUPPORTED_MEDIA_TYPES
                ):
                    raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PROVIDER_INVALID)
            return tuple(confirmed)
        except (GoogleDriveSyncFailed, GoogleDriveAdapterError):
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PERSISTENCE_FAILED) from None

    @staticmethod
    def _consume_changes(
        db: Session,
        *,
        drive: GoogleDriveAdapter,
        context: _SyncContext,
        selected_folder_id: str,
        start_cursor: str,
        normalizer: EvidenceNormalizer,
        runtime_adapter: KnowledgeRuntimeAdapter,
        scratch_directory: Path,
        max_file_bytes: int,
        counters: _Counters,
        configured_deployment_mode: DeploymentMode,
        app_version: str,
        source_commit_sha: str | None,
        activation_probe_attempts: int,
        activation_poll_interval_seconds: float,
    ) -> str:
        page_token = start_cursor
        seen = {page_token}
        for _page_number in range(_MAX_PAGES):
            page = drive.list_changes_page(page_token)
            for change in page.changes:
                GoogleDriveSyncService._process_change(
                    db,
                    drive=drive,
                    context=context,
                    selected_folder_id=selected_folder_id,
                    change=change,
                    normalizer=normalizer,
                    runtime_adapter=runtime_adapter,
                    scratch_directory=scratch_directory,
                    max_file_bytes=max_file_bytes,
                    counters=counters,
                    configured_deployment_mode=configured_deployment_mode,
                    app_version=app_version,
                    source_commit_sha=source_commit_sha,
                    activation_probe_attempts=activation_probe_attempts,
                    activation_poll_interval_seconds=activation_poll_interval_seconds,
                )
            if page.next_page_token is not None:
                if page.new_start_page_token is not None or page.next_page_token in seen:
                    raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PROVIDER_INVALID)
                seen.add(page.next_page_token)
                page_token = page.next_page_token
                continue
            if page.new_start_page_token is None:
                raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PROVIDER_INVALID)
            return page.new_start_page_token
        raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PROVIDER_INVALID)

    @staticmethod
    def _process_change(
        db: Session,
        *,
        drive: GoogleDriveAdapter,
        context: _SyncContext,
        change: GoogleDriveChange,
        selected_folder_id: str,
        normalizer: EvidenceNormalizer,
        runtime_adapter: KnowledgeRuntimeAdapter,
        scratch_directory: Path,
        max_file_bytes: int,
        counters: _Counters,
        configured_deployment_mode: DeploymentMode,
        app_version: str,
        source_commit_sha: str | None,
        activation_probe_attempts: int,
        activation_poll_interval_seconds: float,
    ) -> None:
        existing = db.scalar(
            select(KnowledgeSourceItem).where(
                KnowledgeSourceItem.tenant_id == context.tenant_id,
                KnowledgeSourceItem.source_id == context.source_id,
                KnowledgeSourceItem.source_item_id == change.file_id,
            )
        )
        db.rollback()
        if change.removed or change.file is None:
            if existing is not None:
                GoogleDriveSyncService._mark_reconcile(
                    db,
                    context=context,
                    file_id=change.file_id,
                    counters=counters,
                )
            return
        if (
            change.file.trashed
            or selected_folder_id not in change.file.parents
            or change.file.mime_type not in _SUPPORTED_MEDIA_TYPES
        ):
            if existing is not None:
                GoogleDriveSyncService._mark_reconcile(
                    db,
                    context=context,
                    file_id=change.file_id,
                    counters=counters,
                )
            else:
                counters.skipped_files += 1
            return
        GoogleDriveSyncService._process_file(
            db,
            drive=drive,
            context=context,
            selected_folder_id=selected_folder_id,
            file=change.file,
            normalizer=normalizer,
            runtime_adapter=runtime_adapter,
            scratch_directory=scratch_directory,
            max_file_bytes=max_file_bytes,
            counters=counters,
            configured_deployment_mode=configured_deployment_mode,
            app_version=app_version,
            source_commit_sha=source_commit_sha,
            activation_probe_attempts=activation_probe_attempts,
            activation_poll_interval_seconds=activation_poll_interval_seconds,
        )

    @staticmethod
    def _process_file(
        db: Session,
        *,
        drive: GoogleDriveAdapter,
        context: _SyncContext,
        selected_folder_id: str,
        file: GoogleDriveFile,
        normalizer: EvidenceNormalizer,
        runtime_adapter: KnowledgeRuntimeAdapter,
        scratch_directory: Path,
        max_file_bytes: int,
        counters: _Counters,
        configured_deployment_mode: DeploymentMode,
        app_version: str,
        source_commit_sha: str | None,
        activation_probe_attempts: int,
        activation_poll_interval_seconds: float,
    ) -> None:
        if (
            file.trashed
            or selected_folder_id not in file.parents
            or file.mime_type not in _SUPPORTED_MEDIA_TYPES
        ):
            counters.skipped_files += 1
            return
        if (
            file.size_bytes is None
            or file.version is None
            or file.modified_at is None
        ):
            raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PROVIDER_INVALID)
        if file.size_bytes > max_file_bytes:
            raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.FILE_TOO_LARGE)
        try:
            scratch_root = scratch_directory.resolve(strict=True)
            if not scratch_root.is_dir():
                raise OSError
            descriptor, temporary_name = tempfile.mkstemp(
                dir=scratch_root,
                prefix=".aibox-drive-",
                suffix=".original",
            )
            os.fchmod(descriptor, 0o600)
        except Exception:
            raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PERSISTENCE_FAILED) from None
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as destination:
                descriptor = -1
                downloaded_size = drive.download_file(
                    file.file_id,
                    destination,
                    max_bytes=max_file_bytes,
                )
                destination.flush()
            if downloaded_size != file.size_bytes:
                raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PROVIDER_INVALID)
            digest_builder = hashlib.sha256()
            with temporary_path.open("rb") as downloaded:
                while chunk := downloaded.read(1024 * 1024):
                    digest_builder.update(chunk)
            digest = digest_builder.hexdigest()
            version, unchanged = GoogleDriveSyncService._prepare_version(
                db,
                context=context,
                file=file,
                content_hash=digest,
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
                original_path=temporary_path,
                media_type=file.mime_type,
                expected_size=downloaded_size,
                expected_sha256=digest,
                normalizer=normalizer,
                runtime_adapter=runtime_adapter,
                configured_deployment_mode=configured_deployment_mode,
                app_version=app_version,
                source_commit_sha=source_commit_sha,
                activation_probe_attempts=activation_probe_attempts,
                activation_poll_interval_seconds=activation_poll_interval_seconds,
            )
            counters.ready_files += 1
        finally:
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _prepare_version(
        db: Session,
        *,
        context: _SyncContext,
        file: GoogleDriveFile,
        content_hash: str,
    ) -> tuple[DocumentVersion, bool]:
        try:
            return ExternalSourceDocumentService.prepare_version(
                db,
                context=ExternalSourceDocumentContext(
                    tenant_id=context.tenant_id,
                    source_id=context.source_id,
                    knowledge_base_id=context.knowledge_base_id,
                    actor_membership_id=context.actor_membership_id,
                ),
                source_object=ExternalSourceObject(
                    source_item_id=file.file_id,
                    source_path=f"/{file.name}",
                    source_version=file.version,
                    source_modified_at=file.modified_at,
                    media_type=file.mime_type,
                    title=file.name,
                    content_hash=content_hash,
                ),
            )
        except ExternalSourceDocumentError as exc:
            code = (
                GoogleDriveSyncErrorCode.TARGET_NOT_FOUND
                if exc.code in {"TARGET_NOT_FOUND", "SOURCE_ITEM_RECREATE_OUT_OF_SCOPE"}
                else GoogleDriveSyncErrorCode.PERSISTENCE_FAILED
            )
            raise GoogleDriveSyncFailed(code) from None

    @staticmethod
    def _mark_reconcile(
        db: Session,
        *,
        context: _SyncContext,
        file_id: str,
        counters: _Counters,
    ) -> None:
        try:
            item = db.scalar(
                select(KnowledgeSourceItem)
                .where(
                    KnowledgeSourceItem.tenant_id == context.tenant_id,
                    KnowledgeSourceItem.source_id == context.source_id,
                    KnowledgeSourceItem.source_item_id == file_id,
                )
                .with_for_update()
            )
            if item is None:
                db.rollback()
                return
            if item.status in {"RECONCILE_REQUIRED", "DELETED"}:
                db.rollback()
                return
            item.status = "RECONCILE_REQUIRED"
            item.updated_at = datetime.now(timezone.utc)
            db.add(
                Event(
                    event_type="knowledge_source.item_reconcile_required",
                    tenant_id=context.tenant_id,
                    actor_type="SYSTEM",
                    source="gateway.google_drive_sync",
                    severity="WARNING",
                    sensitivity="STANDARD",
                    resource_type="knowledge_source",
                    resource_id=str(context.source_id),
                    payload={"source_item_mapping_id": str(item.source_item_mapping_id)},
                )
            )
            db.commit()
            counters.reconcile_required += 1
        except Exception:
            db.rollback()
            raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PERSISTENCE_FAILED) from None

    @staticmethod
    def _commit_success(
        db: Session,
        *,
        context: _SyncContext,
        selected_folder_id: str,
        prior_cursor: str | None,
        prior_generation: int,
        final_cursor: str,
        counters: _Counters,
        cleanup_dispatcher: BackgroundJobDispatcher | None = None,
        confirmed_deleted_ids: tuple[str, ...] = (),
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
                or state.scope_kind != "GOOGLE_DRIVE_FOLDER"
                or state.scope_ref != selected_folder_id
                or state.change_cursor != prior_cursor
                or state.sync_generation != prior_generation
                or source.credential_ref != str(context.credential_ref)
            ):
                raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.CONCURRENT_SYNC)
            normalized_retired_ids: set[str] = set()
            retired_pending_items = tuple(
                db.scalars(
                    select(KnowledgeSourceItem)
                    .where(
                        KnowledgeSourceItem.tenant_id == context.tenant_id,
                        KnowledgeSourceItem.source_id == context.source_id,
                        KnowledgeSourceItem.status == "RECONCILE_REQUIRED",
                    )
                    .with_for_update()
                )
            )
            for item in retired_pending_items:
                document = db.scalar(
                    select(Document)
                    .where(
                        Document.tenant_id == context.tenant_id,
                        Document.document_id == item.document_id,
                        Document.source_id == context.source_id,
                    )
                    .with_for_update()
                )
                if (
                    document is None
                    or document.lifecycle_status != "DELETED"
                    or document.active_document_version_id is not None
                ):
                    continue
                unretired_mapping = db.scalar(
                    select(KnowledgeRuntimeMapping.mapping_id).where(
                        KnowledgeRuntimeMapping.tenant_id == context.tenant_id,
                        KnowledgeRuntimeMapping.document_id == document.document_id,
                        KnowledgeRuntimeMapping.status != "RETIRED",
                    )
                )
                if unretired_mapping is None:
                    item.status = "DELETED"
                    normalized_retired_ids.add(item.source_item_id)
            if normalized_retired_ids:
                db.flush()
            delete_pending = 0
            for file_id in confirmed_deleted_ids:
                item = db.scalar(
                    select(KnowledgeSourceItem)
                    .where(
                        KnowledgeSourceItem.tenant_id == context.tenant_id,
                        KnowledgeSourceItem.source_id == context.source_id,
                        KnowledgeSourceItem.source_item_id == file_id,
                        KnowledgeSourceItem.status == "RECONCILE_REQUIRED",
                    )
                    .with_for_update()
                )
                if item is None:
                    if file_id in normalized_retired_ids:
                        continue
                    raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.CONCURRENT_SYNC)
                document = db.scalar(
                    select(Document)
                    .where(
                        Document.tenant_id == context.tenant_id,
                        Document.document_id == item.document_id,
                        Document.source_id == context.source_id,
                    )
                    .with_for_update()
                )
                if document is None:
                    raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PERSISTENCE_FAILED)
                if document.lifecycle_status == "DELETING":
                    delete_pending += 1
                    continue
                if document.lifecycle_status != "ACTIVE":
                    raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.CONCURRENT_SYNC)
                building_mapping = db.scalar(
                    select(KnowledgeRuntimeMapping.mapping_id).where(
                        KnowledgeRuntimeMapping.tenant_id == context.tenant_id,
                        KnowledgeRuntimeMapping.document_id == document.document_id,
                        KnowledgeRuntimeMapping.status == "BUILDING",
                    )
                )
                if building_mapping is not None:
                    raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.CONCURRENT_SYNC)
                if cleanup_dispatcher is None:
                    raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.CLEANUP_QUEUE_FAILED)
                document.lifecycle_status = "DELETING"
                document.active_document_version_id = None
                payload = DocumentCleanupJobPayload(
                    tenant_id=context.tenant_id,
                    document_id=document.document_id,
                )
                if cleanup_dispatcher.enqueue_document_cleanup(payload) is not True:
                    raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.CLEANUP_QUEUE_FAILED)
                db.add(
                    Event(
                        event_type="knowledge_source.item_delete_pending",
                        tenant_id=context.tenant_id,
                        actor_type="SYSTEM",
                        source="gateway.google_drive_sync",
                        severity="INFO",
                        sensitivity="STANDARD",
                        resource_type="knowledge_source_item",
                        resource_id=str(item.source_item_mapping_id),
                        payload={
                            "source_type": "GOOGLE_DRIVE",
                            "reason": "PROVIDER_TRASHED",
                        },
                    )
                )
                delete_pending += 1
            pending_reconcile = db.scalar(
                select(func.count())
                .select_from(KnowledgeSourceItem)
                .where(
                    KnowledgeSourceItem.tenant_id == context.tenant_id,
                    KnowledgeSourceItem.source_id == context.source_id,
                    KnowledgeSourceItem.status == "RECONCILE_REQUIRED",
                )
            )
            pending_reconcile = int(pending_reconcile or 0)
            counters.reconcile_required = pending_reconcile
            completed_at = datetime.now(timezone.utc)
            state.change_cursor = final_cursor
            state.sync_generation = prior_generation + 1
            state.status = "DEGRADED" if pending_reconcile else "HEALTHY"
            state.last_successful_sync_at = completed_at
            state.last_error_code = (
                "GOOGLE_DRIVE:DELETE_PENDING"
                if delete_pending
                else "GOOGLE_DRIVE:RECONCILE_REQUIRED"
                if pending_reconcile
                else None
            )
            state.updated_at = completed_at
            source.health_status = state.status
            source.freshness_status = "STALE" if pending_reconcile else "CURRENT"
            db.add(
                Event(
                    event_type="knowledge_source.sync_completed",
                    tenant_id=context.tenant_id,
                    actor_type="SYSTEM",
                    source="gateway.google_drive_sync",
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
                        "reconcile_required": counters.reconcile_required,
                        "status": state.status,
                    },
                )
            )
            db.commit()
            return state.sync_generation
        except GoogleDriveSyncFailed:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PERSISTENCE_FAILED) from None

    @staticmethod
    def _commit_failure(
        db: Session,
        *,
        context: _SyncContext,
        code: GoogleDriveSyncErrorCode,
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
            if source.credential_ref != str(context.credential_ref):
                db.rollback()
                return
            auth_failure = code in {
                GoogleDriveSyncErrorCode.CREDENTIAL_INVALID,
                GoogleDriveSyncErrorCode.OAUTH_REFRESH_REVOKED,
                GoogleDriveSyncErrorCode.PROVIDER_UNAUTHORIZED,
            }
            state.status = "AUTH_REQUIRED" if auth_failure else "DEGRADED"
            state.last_error_code = f"GOOGLE_DRIVE:{code.value}"
            state.updated_at = datetime.now(timezone.utc)
            source.health_status = state.status
            source.freshness_status = "STALE"
            db.add(
                Event(
                    event_type="knowledge_source.sync_failed",
                    tenant_id=context.tenant_id,
                    actor_type="SYSTEM",
                    source="gateway.google_drive_sync",
                    severity="ERROR",
                    sensitivity="STANDARD",
                    resource_type="knowledge_source",
                    resource_id=str(context.source_id),
                    payload={
                        "failure_code": state.last_error_code,
                        "status": state.status,
                    },
                )
            )
            db.commit()
        except Exception:
            db.rollback()
