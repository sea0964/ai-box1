from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import (
    DeploymentMode,
    RuntimeIngestionWorkerSettings,
    get_runtime_ingestion_worker_settings,
)
from app.dify_runtime_adapter import DifyKnowledgeRuntimeAdapter
from app.docling_evidence_normalizer import (
    DoclingEvidenceNormalizer,
    FixedDoclingBackend,
    LocalArtifactPreflight,
)
from app.evidence_normalizer import EvidenceNormalizer
from app.google_drive_adapter import (
    GoogleDriveAdapter,
    GoogleDriveAdapterError,
    GoogleDriveFile,
)
from app.models import (
    CitationEvidenceMapping,
    Deployment,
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
    Tenant,
    TenantMembership,
    secret_records,
)
from app.nas_smb_cifs_mount import CifsMountProfile, mounted_cifs_share
from app.nas_smb_hero_profile import (
    NAS_SMB_HERO_APPROVED_IPV4,
    NAS_SMB_HERO_SCOPE_REF,
    NAS_SMB_HERO_SHARE_NAME,
)
from app.nas_smb_mounted_share_adapter import (
    MaterializedShareSnapshot,
    MountedShareAdapter,
)
from app.runtime_adapter import KnowledgeRuntimeAdapter
from app.runtime_binding import RuntimeBindingAdapterFactory, RuntimeBindingResolver
from app.runtime_ingestion_service import (
    ExternalSourceRuntimeReconcileGuard,
    RuntimeIngestionFailed,
    RuntimeIngestionPersistenceError,
    RuntimeIngestionRejected,
    RuntimeIngestionRequest,
    RuntimeIngestionResult,
    RuntimeIngestionService,
)
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore


_DEPLOYMENT_MODES = frozenset({"CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"})
_SOURCE_SCOPE_KINDS = {
    "GOOGLE_DRIVE": "GOOGLE_DRIVE_FOLDER",
    "NAS_SMB": "SMB_SHARE",
}
_SOURCE_COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}\Z")
_MAX_SOURCE_FILE_BYTES = 52_428_800
_NAS_MOUNTPOINT = Path("/run/aibox/nas-smb")


def _identifier(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError("identifier must not be empty")
    return normalized


def _is_historical_predecessor_event(
    payload: object,
    *,
    previous_runtime_mapping_id: uuid.UUID,
    current_runtime_mapping_id: uuid.UUID | None,
    historical_runtime_mapping_ids: Sequence[str] | None = None,
) -> bool:
    """Recognize audit rows belonging to the replaced runtime generation.

    A runtime replacement intentionally reuses the Product document/version, so
    older STARTED/READY rows for the predecessor must remain immutable without
    blocking the new generation.  Rows for the current mapping (or malformed
    and unrelated mappings) are never treated as historical.
    """

    if not isinstance(payload, dict):
        return False
    predecessor = str(previous_runtime_mapping_id)
    current = (
        None
        if current_runtime_mapping_id is None
        else str(current_runtime_mapping_id)
    )
    if current == predecessor:
        return False
    known_history = {predecessor}
    if historical_runtime_mapping_ids is not None:
        known_history.update(str(value) for value in historical_runtime_mapping_ids)
    runtime_mapping_id = payload.get("runtime_mapping_id")
    if runtime_mapping_id is not None:
        runtime_mapping_id = str(runtime_mapping_id)
        if runtime_mapping_id == current or runtime_mapping_id not in known_history:
            return False
    event_predecessor = payload.get("previous_runtime_mapping_id")
    if event_predecessor is None:
        return runtime_mapping_id == predecessor
    return str(event_predecessor) in known_history


def _credential_metadata_fingerprint(metadata: dict[str, str]) -> str:
    return hashlib.sha256(
        json.dumps(
            metadata,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")
    ).hexdigest()


def _canonical_evidence_fingerprint(
    citations: Sequence[CitationEvidenceMapping],
) -> str:
    return hashlib.sha256(
        json.dumps(
            sorted(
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
            ),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")
    ).hexdigest()


class ConnectorRuntimeReconcileError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class ConnectorRuntimeReconcileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    operation_id: uuid.UUID
    tenant_id: uuid.UUID
    deployment_id: uuid.UUID
    knowledge_base_id: uuid.UUID
    source_id: uuid.UUID
    source_type: Literal["GOOGLE_DRIVE", "NAS_SMB"]
    runtime_binding_id: uuid.UUID
    runtime_type: str = Field(min_length=1, max_length=64)
    runtime_generation_id: str = Field(min_length=1, max_length=255)
    runtime_dataset_id: str = Field(min_length=1, max_length=255)

    @field_validator("runtime_type")
    @classmethod
    def normalize_runtime_type(cls, value: str) -> str:
        return _identifier(value).upper()

    _normalize_runtime_generation_id = field_validator("runtime_generation_id")(
        _identifier
    )
    _normalize_runtime_dataset_id = field_validator("runtime_dataset_id")(
        _identifier
    )


@dataclass(frozen=True)
class ConnectorRuntimeReconcileItem:
    source_item_mapping_id: uuid.UUID
    source_item_id: str
    source_path: str
    source_version: str
    source_modified_at: datetime
    media_type: str
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    content_hash: str
    previous_runtime_mapping_id: uuid.UUID
    current_runtime_mapping_id: uuid.UUID | None
    guard: ExternalSourceRuntimeReconcileGuard


@dataclass(frozen=True)
class ConnectorRuntimeReconcileInventory:
    operation_id: uuid.UUID
    tenant_id: uuid.UUID
    deployment_id: uuid.UUID
    knowledge_base_id: uuid.UUID
    source_id: uuid.UUID
    source_type: str
    scope_ref: str
    sync_generation: int
    request_fingerprint: str
    all_source_item_ids: tuple[str, ...]
    items: tuple[ConnectorRuntimeReconcileItem, ...]
    ready_items: tuple[ConnectorRuntimeReconcileItem, ...]
    needs_reconcile: int
    already_ready: int


@dataclass(frozen=True)
class ConnectorRuntimeReconcileResult:
    operation_id: uuid.UUID
    source_id: uuid.UUID
    request_fingerprint: str
    reconciled: int
    already_ready: int


class ConnectorRuntimeReconciliationService:
    @staticmethod
    @contextmanager
    def _source_advisory_lock(db: Session, source_id: uuid.UUID) -> Iterator[None]:
        """Hold a PostgreSQL session lock on one dedicated physical connection."""

        bind = db.get_bind()
        if not hasattr(bind, "connect"):
            raise ConnectorRuntimeReconcileError("SOURCE_RECONCILE_LOCK_UNAVAILABLE")
        lock_id = ConnectorRuntimeReconciliationService._source_lock_id(source_id)
        with bind.connect() as lock_connection:
            try:
                locked = lock_connection.scalar(
                    text("SELECT pg_try_advisory_lock(:lock_id)"),
                    {"lock_id": lock_id},
                )
                lock_connection.commit()
                if locked is not True:
                    raise ConnectorRuntimeReconcileError("SOURCE_RECONCILE_BUSY")
                yield
            finally:
                try:
                    lock_connection.execute(
                        text("SELECT pg_advisory_unlock(:lock_id)"),
                        {"lock_id": lock_id},
                    )
                    lock_connection.commit()
                except Exception:
                    lock_connection.rollback()

    @staticmethod
    def reconcile_nas_snapshot(
        db: Session,
        *,
        request: ConnectorRuntimeReconcileRequest,
        expected_request_fingerprint: str,
        snapshot: MaterializedShareSnapshot,
        normalizer: EvidenceNormalizer,
        runtime_adapter: KnowledgeRuntimeAdapter,
        configured_deployment_mode: DeploymentMode = "CUSTOMER_OWNED_CLOUD_PRIVATE",
        app_version: str = "0.1.0",
        source_commit_sha: str | None = None,
        activation_probe_attempts: int = 5,
        activation_poll_interval_seconds: float = 1.0,
    ) -> ConnectorRuntimeReconcileResult:
        if request.source_type != "NAS_SMB":
            raise ConnectorRuntimeReconcileError("SOURCE_TYPE_MISMATCH")
        if (
            not isinstance(expected_request_fingerprint, str)
            or len(expected_request_fingerprint) != 64
            or any(
                character not in "0123456789abcdef"
                for character in expected_request_fingerprint
            )
        ):
            raise ValueError("reconcile execution input is invalid")
        with ConnectorRuntimeReconciliationService._source_advisory_lock(
            db, request.source_id
        ):
            inventory = ConnectorRuntimeReconciliationService.inventory(
                db,
                request=request,
            )
            if inventory.request_fingerprint != expected_request_fingerprint:
                raise ConnectorRuntimeReconcileError("REQUEST_FINGERPRINT_MISMATCH")
            for ready_item in inventory.ready_items:
                if ready_item.current_runtime_mapping_id is None:
                    raise ConnectorRuntimeReconcileError("RUNTIME_MAPPING_AMBIGUOUS")
                ConnectorRuntimeReconciliationService._ensure_ready_operation_audit(
                    db,
                    inventory=inventory,
                    item=ready_item,
                    runtime_mapping_id=ready_item.current_runtime_mapping_id,
                )
            if not inventory.items:
                return ConnectorRuntimeReconcileResult(
                    operation_id=request.operation_id,
                    source_id=request.source_id,
                    request_fingerprint=inventory.request_fingerprint,
                    reconciled=0,
                    already_ready=inventory.already_ready,
                )
            if snapshot.scope_ref != inventory.scope_ref:
                raise ConnectorRuntimeReconcileError("SOURCE_SCOPE_MISMATCH")
            files = {item.source_item_id: item for item in snapshot.files}
            if (
                len(files) != len(snapshot.files)
                or set(files) != set(inventory.all_source_item_ids)
            ):
                raise ConnectorRuntimeReconcileError("SOURCE_CONTENT_CHANGED")
            reconciled = 0
            for item in inventory.items:
                source_file = files[item.source_item_id]
                if (
                    source_file.source_path != item.source_path
                    or source_file.media_type != item.media_type
                    or source_file.modified_at != item.source_modified_at
                    or source_file.content_sha256 != item.content_hash
                    or item.source_version != f"sha256:{source_file.content_sha256}"
                    or source_file.size_bytes < 0
                ):
                    raise ConnectorRuntimeReconcileError("SOURCE_CONTENT_CHANGED")
                ConnectorRuntimeReconciliationService.reconcile_item(
                    db,
                    inventory=inventory,
                    item=item,
                    original_path=source_file.materialized_path,
                    normalizer=normalizer,
                    runtime_adapter=runtime_adapter,
                    configured_deployment_mode=configured_deployment_mode,
                    app_version=app_version,
                    source_commit_sha=source_commit_sha,
                    activation_probe_attempts=activation_probe_attempts,
                    activation_poll_interval_seconds=(
                        activation_poll_interval_seconds
                    ),
                )
                reconciled += 1
            return ConnectorRuntimeReconcileResult(
                operation_id=request.operation_id,
                source_id=request.source_id,
                request_fingerprint=inventory.request_fingerprint,
                reconciled=reconciled,
                already_ready=inventory.already_ready,
            )

    @staticmethod
    def reconcile_google_drive(
        db: Session,
        *,
        request: ConnectorRuntimeReconcileRequest,
        expected_request_fingerprint: str,
        drive: GoogleDriveAdapter,
        normalizer: EvidenceNormalizer,
        runtime_adapter: KnowledgeRuntimeAdapter,
        scratch_directory: Path,
        max_file_bytes: int,
        configured_deployment_mode: DeploymentMode = "CUSTOMER_OWNED_CLOUD_PRIVATE",
        app_version: str = "0.1.0",
        source_commit_sha: str | None = None,
        activation_probe_attempts: int = 5,
        activation_poll_interval_seconds: float = 1.0,
    ) -> ConnectorRuntimeReconcileResult:
        if request.source_type != "GOOGLE_DRIVE":
            raise ConnectorRuntimeReconcileError("SOURCE_TYPE_MISMATCH")
        if (
            not isinstance(expected_request_fingerprint, str)
            or len(expected_request_fingerprint) != 64
            or any(
                character not in "0123456789abcdef"
                for character in expected_request_fingerprint
            )
            or isinstance(max_file_bytes, bool)
            or not isinstance(max_file_bytes, int)
            or max_file_bytes <= 0
        ):
            raise ValueError("reconcile execution input is invalid")
        with ConnectorRuntimeReconciliationService._source_advisory_lock(
            db, request.source_id
        ):
            inventory = ConnectorRuntimeReconciliationService.inventory(
                db,
                request=request,
            )
            if inventory.request_fingerprint != expected_request_fingerprint:
                raise ConnectorRuntimeReconcileError("REQUEST_FINGERPRINT_MISMATCH")
            for ready_item in inventory.ready_items:
                if ready_item.current_runtime_mapping_id is None:
                    raise ConnectorRuntimeReconcileError("RUNTIME_MAPPING_AMBIGUOUS")
                ConnectorRuntimeReconciliationService._ensure_ready_operation_audit(
                    db,
                    inventory=inventory,
                    item=ready_item,
                    runtime_mapping_id=ready_item.current_runtime_mapping_id,
                )
            if not inventory.items:
                return ConnectorRuntimeReconcileResult(
                    operation_id=request.operation_id,
                    source_id=request.source_id,
                    request_fingerprint=inventory.request_fingerprint,
                    reconciled=0,
                    already_ready=inventory.already_ready,
                )
            try:
                folder = drive.inspect_selected_folder(inventory.scope_ref)
                if folder.folder_id != inventory.scope_ref:
                    raise ConnectorRuntimeReconcileError("SOURCE_SCOPE_MISMATCH")
                provider_files = ConnectorRuntimeReconciliationService._drive_files(
                    drive,
                    folder_id=inventory.scope_ref,
                )
                if set(provider_files) != set(inventory.all_source_item_ids):
                    raise ConnectorRuntimeReconcileError("SOURCE_CONTENT_CHANGED")
            except ConnectorRuntimeReconcileError:
                raise
            except GoogleDriveAdapterError as exc:
                raise ConnectorRuntimeReconcileError(
                    f"GOOGLE_DRIVE:{exc.code.value}"
                ) from None

            reconciled = 0
            for item in inventory.items:
                provider_file = provider_files.get(item.source_item_id)
                if (
                    provider_file is None
                    or provider_file.trashed
                    or provider_file.version != item.source_version
                    or provider_file.modified_at != item.source_modified_at
                    or provider_file.mime_type != item.media_type
                    or provider_file.parents != (inventory.scope_ref,)
                    or f"/{provider_file.name}" != item.source_path
                    or provider_file.size_bytes is None
                    or provider_file.size_bytes > max_file_bytes
                ):
                    raise ConnectorRuntimeReconcileError("SOURCE_CONTENT_CHANGED")
                temporary_path = ConnectorRuntimeReconciliationService._download_drive_file(
                    drive,
                    file_id=item.source_item_id,
                    expected_size=provider_file.size_bytes,
                    max_file_bytes=max_file_bytes,
                    scratch_directory=scratch_directory,
                )
                try:
                    ConnectorRuntimeReconciliationService.reconcile_item(
                        db,
                        inventory=inventory,
                        item=item,
                        original_path=temporary_path,
                        normalizer=normalizer,
                        runtime_adapter=runtime_adapter,
                        configured_deployment_mode=configured_deployment_mode,
                        app_version=app_version,
                        source_commit_sha=source_commit_sha,
                        activation_probe_attempts=activation_probe_attempts,
                        activation_poll_interval_seconds=(
                            activation_poll_interval_seconds
                        ),
                    )
                    reconciled += 1
                finally:
                    temporary_path.unlink(missing_ok=True)
            return ConnectorRuntimeReconcileResult(
                operation_id=request.operation_id,
                source_id=request.source_id,
                request_fingerprint=inventory.request_fingerprint,
                reconciled=reconciled,
                already_ready=inventory.already_ready,
            )

    @staticmethod
    def _source_lock_id(source_id: uuid.UUID) -> int:
        return int.from_bytes(
            hashlib.sha256(source_id.bytes).digest()[:8],
            byteorder="big",
            signed=True,
        )

    @staticmethod
    def _drive_files(
        drive: GoogleDriveAdapter,
        *,
        folder_id: str,
    ) -> dict[str, GoogleDriveFile]:
        page_token: str | None = None
        seen: set[str] = set()
        files: dict[str, GoogleDriveFile] = {}
        for _page in range(10_000):
            page = drive.list_selected_folder_page(
                folder_id,
                page_token=page_token,
            )
            for item in page.files:
                if item.file_id in files:
                    raise ConnectorRuntimeReconcileError("SOURCE_RESPONSE_INVALID")
                files[item.file_id] = item
            if page.next_page_token is None:
                return files
            if page.next_page_token in seen:
                raise ConnectorRuntimeReconcileError("SOURCE_RESPONSE_INVALID")
            seen.add(page.next_page_token)
            page_token = page.next_page_token
        raise ConnectorRuntimeReconcileError("SOURCE_RESPONSE_INVALID")

    @staticmethod
    def _download_drive_file(
        drive: GoogleDriveAdapter,
        *,
        file_id: str,
        expected_size: int,
        max_file_bytes: int,
        scratch_directory: Path,
    ) -> Path:
        try:
            scratch = scratch_directory.resolve(strict=True)
            if not scratch.is_dir():
                raise OSError
            descriptor, name = tempfile.mkstemp(
                dir=scratch,
                prefix=".aibox-connector-reconcile-",
                suffix=".original",
            )
            os.fchmod(descriptor, 0o600)
            path = Path(name)
            with os.fdopen(descriptor, "wb") as destination:
                downloaded = drive.download_file(
                    file_id,
                    destination,
                    max_bytes=max_file_bytes,
                )
                destination.flush()
            if downloaded != expected_size or path.stat().st_size != expected_size:
                raise ConnectorRuntimeReconcileError("SOURCE_CONTENT_CHANGED")
            return path
        except ConnectorRuntimeReconcileError:
            if "path" in locals():
                path.unlink(missing_ok=True)
            raise
        except GoogleDriveAdapterError as exc:
            if "path" in locals():
                path.unlink(missing_ok=True)
            raise ConnectorRuntimeReconcileError(
                f"GOOGLE_DRIVE:{exc.code.value}"
            ) from None
        except Exception:
            if "path" in locals():
                path.unlink(missing_ok=True)
            raise ConnectorRuntimeReconcileError("SOURCE_MATERIAL_UNAVAILABLE") from None

    @staticmethod
    def reconcile_item(
        db: Session,
        *,
        inventory: ConnectorRuntimeReconcileInventory,
        item: ConnectorRuntimeReconcileItem,
        original_path: Path,
        normalizer: EvidenceNormalizer,
        runtime_adapter: KnowledgeRuntimeAdapter,
        configured_deployment_mode: DeploymentMode = "CUSTOMER_OWNED_CLOUD_PRIVATE",
        app_version: str = "0.1.0",
        source_commit_sha: str | None = None,
        activation_probe_attempts: int = 5,
        activation_poll_interval_seconds: float = 1.0,
    ) -> RuntimeIngestionResult:
        if item not in inventory.items:
            raise ConnectorRuntimeReconcileError("REQUEST_FINGERPRINT_MISMATCH")
        try:
            path = original_path.resolve(strict=True)
            if not path.is_file():
                raise OSError
            digest = hashlib.sha256()
            size_bytes = 0
            with path.open("rb") as source:
                while chunk := source.read(1024 * 1024):
                    size_bytes += len(chunk)
                    digest.update(chunk)
        except Exception:
            raise ConnectorRuntimeReconcileError("SOURCE_MATERIAL_UNAVAILABLE") from None
        if digest.hexdigest() != item.content_hash:
            raise ConnectorRuntimeReconcileError("SOURCE_CONTENT_CHANGED")

        ConnectorRuntimeReconciliationService._ensure_started_operation_audit(
            db,
            inventory=inventory,
            item=item,
        )
        try:
            result = RuntimeIngestionService.process_external_material(
                db,
                request=RuntimeIngestionRequest(
                    tenant_id=item.guard.tenant_id,
                    document_version_id=item.document_version_id,
                    runtime_type=item.guard.runtime_type,
                    runtime_generation_id=item.guard.runtime_generation_id,
                    runtime_dataset_id=item.guard.runtime_dataset_id,
                ),
                original_path=path,
                media_type=item.media_type,
                expected_size=size_bytes,
                expected_sha256=item.content_hash,
                normalizer=normalizer,
                runtime_adapter=runtime_adapter,
                configured_deployment_mode=configured_deployment_mode,
                app_version=app_version,
                source_commit_sha=source_commit_sha,
                recover_stalled_attempt=True,
                activation_probe_attempts=activation_probe_attempts,
                activation_poll_interval_seconds=activation_poll_interval_seconds,
                reconcile_guard=item.guard,
            )
        except (
            RuntimeIngestionFailed,
            RuntimeIngestionPersistenceError,
            RuntimeIngestionRejected,
        ) as exc:
            failure_code = str(getattr(exc, "code", "PERSISTENCE:FAILED"))
            if not re.fullmatch(r"[A-Z][A-Z0-9_:]{2,127}", failure_code):
                failure_code = "RUNTIME_RECONCILIATION_FAILED"
            ConnectorRuntimeReconciliationService._record_operation_event(
                db,
                inventory=inventory,
                item=item,
                event_type="knowledge_source.runtime_reconcile_failed",
                status="FAILED",
                runtime_mapping_id=getattr(exc, "runtime_mapping_id", None),
                failure_code=failure_code,
            )
            raise
        ConnectorRuntimeReconciliationService._ensure_ready_operation_audit(
            db,
            inventory=inventory,
            item=item,
            runtime_mapping_id=result.runtime_mapping_id,
        )
        return result

    @staticmethod
    def _ready_operation_audit_state(
        db: Session,
        *,
        inventory: ConnectorRuntimeReconcileInventory,
        item: ConnectorRuntimeReconcileItem,
        runtime_mapping_id: uuid.UUID | None,
    ) -> str:
        events = tuple(
            db.scalars(
                select(Event).where(
                    Event.tenant_id == inventory.tenant_id,
                    Event.event_type.in_(
                        (
                            "knowledge_source.runtime_reconcile_started",
                            "knowledge_source.runtime_reconcile_completed",
                        )
                    ),
                )
            )
        )
        relevant: list[Event] = []
        for event in events:
            payload = event.payload
            same_operation = event.correlation_id == str(inventory.operation_id)
            same_document = (
                isinstance(payload, dict)
                and payload.get("document_id") == str(item.document_id)
                and payload.get("document_version_id")
                == str(item.document_version_id)
            )
            if same_operation or same_document:
                relevant.append(event)

        same_started: list[Event] = []
        same_completed: list[Event] = []
        conflicting = False
        expected_common = {
            "operation_id": str(inventory.operation_id),
            "request_fingerprint": inventory.request_fingerprint,
            "deployment_id": str(inventory.deployment_id),
            "knowledge_base_id": str(inventory.knowledge_base_id),
            "source_type": inventory.source_type,
        }
        current_document = (
            str(item.document_id),
            str(item.document_version_id),
        )
        known_documents = {
            (str(candidate.document_id), str(candidate.document_version_id))
            for candidate in (*inventory.items, *inventory.ready_items)
        }
        historical_runtime_mapping_ids = tuple(
            str(mapping_id)
            for mapping_id in db.scalars(
                select(KnowledgeRuntimeMapping.mapping_id).where(
                    KnowledgeRuntimeMapping.tenant_id == inventory.tenant_id,
                    KnowledgeRuntimeMapping.knowledge_base_id
                    == inventory.knowledge_base_id,
                    KnowledgeRuntimeMapping.document_id == item.document_id,
                    KnowledgeRuntimeMapping.document_version_id
                    == item.document_version_id,
                    KnowledgeRuntimeMapping.runtime_type == item.guard.runtime_type,
                )
            )
        )
        for event in relevant:
            payload = event.payload
            if not isinstance(payload, dict):
                raise ConnectorRuntimeReconcileError("EVENT_AMBIGUOUS")
            if (
                event.schema_version != "1"
                or event.actor_type != "SYSTEM"
                or event.source != "gateway.connector_runtime_reconciliation"
                or event.severity != "INFO"
                or event.sensitivity != "RESTRICTED"
                or event.resource_type != "knowledge_source"
                or event.resource_id != str(inventory.source_id)
            ):
                raise ConnectorRuntimeReconcileError("EVENT_AMBIGUOUS")
            if event.correlation_id != str(payload.get("operation_id", "")):
                raise ConnectorRuntimeReconcileError("EVENT_AMBIGUOUS")
            is_same_operation = event.correlation_id == str(inventory.operation_id)
            if is_same_operation and any(
                payload.get(key) != value for key, value in expected_common.items()
            ):
                raise ConnectorRuntimeReconcileError("OPERATION_ID_CONFLICT")
            event_document = (
                str(payload.get("document_id", "")),
                str(payload.get("document_version_id", "")),
            )
            if not is_same_operation:
                if _is_historical_predecessor_event(
                    payload,
                    previous_runtime_mapping_id=item.previous_runtime_mapping_id,
                    current_runtime_mapping_id=item.current_runtime_mapping_id,
                    historical_runtime_mapping_ids=historical_runtime_mapping_ids,
                ):
                    continue
                conflicting = True
                continue
            if event_document != current_document:
                if event_document not in known_documents:
                    raise ConnectorRuntimeReconcileError("OPERATION_ID_CONFLICT")
                continue
            if event.event_type == "knowledge_source.runtime_reconcile_started":
                if payload.get("status") != "STARTED" or payload.get(
                    "runtime_mapping_id"
                ) is not None:
                    raise ConnectorRuntimeReconcileError("EVENT_AMBIGUOUS")
                same_started.append(event)
            else:
                if (
                    runtime_mapping_id is None
                    or payload.get("status") != "READY"
                    or payload.get("runtime_mapping_id")
                    != str(runtime_mapping_id)
                ):
                    raise ConnectorRuntimeReconcileError("EVENT_AMBIGUOUS")
                same_completed.append(event)
        if len(same_started) > 1 or len(same_completed) > 1:
            raise ConnectorRuntimeReconcileError("EVENT_AMBIGUOUS")
        if conflicting:
            raise ConnectorRuntimeReconcileError("OPERATION_ID_CONFLICT")
        if same_completed:
            return "COMPLETED"
        if same_started:
            return "STARTED"
        return "MISSING"

    @staticmethod
    def _ensure_started_operation_audit(
        db: Session,
        *,
        inventory: ConnectorRuntimeReconcileInventory,
        item: ConnectorRuntimeReconcileItem,
    ) -> None:
        state = ConnectorRuntimeReconciliationService._ready_operation_audit_state(
            db,
            inventory=inventory,
            item=item,
            runtime_mapping_id=None,
        )
        if state == "STARTED":
            return
        if state == "COMPLETED":
            raise ConnectorRuntimeReconcileError("EVENT_AMBIGUOUS")
        try:
            ConnectorRuntimeReconciliationService._record_operation_event(
                db,
                inventory=inventory,
                item=item,
                event_type="knowledge_source.runtime_reconcile_started",
                status="STARTED",
            )
        except ConnectorRuntimeReconcileError:
            db.rollback()
            if (
                ConnectorRuntimeReconciliationService._ready_operation_audit_state(
                    db,
                    inventory=inventory,
                    item=item,
                    runtime_mapping_id=None,
                )
                == "STARTED"
            ):
                return
            raise

    @staticmethod
    def _ensure_ready_operation_audit(
        db: Session,
        *,
        inventory: ConnectorRuntimeReconcileInventory,
        item: ConnectorRuntimeReconcileItem,
        runtime_mapping_id: uuid.UUID,
    ) -> None:
        state = ConnectorRuntimeReconciliationService._ready_operation_audit_state(
            db,
            inventory=inventory,
            item=item,
            runtime_mapping_id=runtime_mapping_id,
        )
        if state == "COMPLETED":
            return
        if state == "MISSING":
            raise ConnectorRuntimeReconcileError("READY_STATE_OPERATION_AMBIGUOUS")
        try:
            ConnectorRuntimeReconciliationService._record_operation_event(
                db,
                inventory=inventory,
                item=item,
                event_type="knowledge_source.runtime_reconcile_completed",
                status="READY",
                runtime_mapping_id=runtime_mapping_id,
            )
        except ConnectorRuntimeReconcileError:
            db.rollback()
            if (
                ConnectorRuntimeReconciliationService._ready_operation_audit_state(
                    db,
                    inventory=inventory,
                    item=item,
                    runtime_mapping_id=runtime_mapping_id,
                )
                == "COMPLETED"
            ):
                return
            raise

    @staticmethod
    def _record_operation_event(
        db: Session,
        *,
        inventory: ConnectorRuntimeReconcileInventory,
        item: ConnectorRuntimeReconcileItem,
        event_type: str,
        status: str,
        runtime_mapping_id: uuid.UUID | None = None,
        failure_code: str | None = None,
    ) -> None:
        try:
            db.add(
                Event(
                    event_type=event_type,
                    tenant_id=item.guard.tenant_id,
                    actor_type="SYSTEM",
                    source="gateway.connector_runtime_reconciliation",
                    severity="INFO",
                    sensitivity="RESTRICTED",
                    correlation_id=str(inventory.operation_id),
                    resource_type="knowledge_source",
                    resource_id=str(inventory.source_id),
                    payload={
                        "operation_id": str(inventory.operation_id),
                        "request_fingerprint": inventory.request_fingerprint,
                        "deployment_id": str(inventory.deployment_id),
                        "knowledge_base_id": str(inventory.knowledge_base_id),
                        "source_type": inventory.source_type,
                        "document_id": str(item.document_id),
                        "document_version_id": str(item.document_version_id),
                        "previous_runtime_mapping_id": str(item.previous_runtime_mapping_id),
                        "runtime_mapping_id": (
                            None
                            if runtime_mapping_id is None
                            else str(runtime_mapping_id)
                        ),
                        "status": status,
                        **(
                            {}
                            if failure_code is None
                            else {"failure_code": failure_code}
                        ),
                    },
                )
            )
            db.commit()
        except Exception:
            db.rollback()
            raise ConnectorRuntimeReconcileError("AUDIT_PERSISTENCE_FAILED") from None

    @staticmethod
    def _credential_metadata(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        credential_ref: object,
        expected_secret_type: str,
    ) -> dict[str, str]:
        try:
            secret_id = (
                credential_ref
                if isinstance(credential_ref, uuid.UUID)
                else uuid.UUID(str(credential_ref))
            )
        except (TypeError, ValueError):
            raise ConnectorRuntimeReconcileError(
                "CREDENTIAL_AUTHORITY_INVALID"
            ) from None
        row = db.execute(
            select(
                secret_records.c.secret_id,
                secret_records.c.secret_type,
                secret_records.c.status,
                secret_records.c.key_version,
                secret_records.c.created_at,
                secret_records.c.updated_at,
            ).where(
                secret_records.c.secret_id == secret_id,
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_type == expected_secret_type,
                secret_records.c.status == "ACTIVE",
            )
        ).mappings().one_or_none()
        if row is None:
            raise ConnectorRuntimeReconcileError("CREDENTIAL_AUTHORITY_INVALID")
        return {
            "secret_id": str(row["secret_id"]),
            "secret_type": str(row["secret_type"]),
            "status": str(row["status"]),
            "key_version": str(row["key_version"]),
            "created_at": row["created_at"].isoformat(),
            "updated_at": row["updated_at"].isoformat(),
        }

    @staticmethod
    def inventory(
        db: Session,
        *,
        request: ConnectorRuntimeReconcileRequest,
    ) -> ConnectorRuntimeReconcileInventory:
        try:
            tenant = db.scalar(
                select(Tenant).where(
                    Tenant.tenant_id == request.tenant_id,
                    Tenant.status == "ACTIVE",
                )
            )
            deployment = db.scalar(
                select(Deployment).where(
                    Deployment.deployment_id == request.deployment_id,
                    Deployment.tenant_id == request.tenant_id,
                    Deployment.lifecycle_status == "ACTIVE",
                    Deployment.deployment_mode.in_(_DEPLOYMENT_MODES),
                )
            )
            knowledge_base = db.scalar(
                select(KnowledgeBase).where(
                    KnowledgeBase.knowledge_base_id == request.knowledge_base_id,
                    KnowledgeBase.tenant_id == request.tenant_id,
                    KnowledgeBase.status == "ACTIVE",
                )
            )
            source = db.scalar(
                select(KnowledgeSource).where(
                    KnowledgeSource.source_id == request.source_id,
                    KnowledgeSource.tenant_id == request.tenant_id,
                    KnowledgeSource.knowledge_base_id == request.knowledge_base_id,
                    KnowledgeSource.source_type == request.source_type,
                    KnowledgeSource.health_status == "HEALTHY",
                    KnowledgeSource.freshness_status == "CURRENT",
                )
            )
            state = db.scalar(
                select(KnowledgeSourceSyncState).where(
                    KnowledgeSourceSyncState.tenant_id == request.tenant_id,
                    KnowledgeSourceSyncState.source_id == request.source_id,
                    KnowledgeSourceSyncState.scope_kind
                    == _SOURCE_SCOPE_KINDS[request.source_type],
                    KnowledgeSourceSyncState.status == "HEALTHY",
                )
            )
            binding = db.scalar(
                select(KnowledgeRuntimeBinding).where(
                    KnowledgeRuntimeBinding.binding_id
                    == request.runtime_binding_id,
                    KnowledgeRuntimeBinding.tenant_id == request.tenant_id,
                    KnowledgeRuntimeBinding.knowledge_base_id
                    == request.knowledge_base_id,
                    KnowledgeRuntimeBinding.runtime_type == request.runtime_type,
                    KnowledgeRuntimeBinding.runtime_generation_id
                    == request.runtime_generation_id,
                    KnowledgeRuntimeBinding.runtime_dataset_id
                    == request.runtime_dataset_id,
                    KnowledgeRuntimeBinding.status == "ACTIVE",
                )
            )
            if any(
                value is None
                for value in (
                    tenant,
                    deployment,
                    knowledge_base,
                    source,
                    state,
                    binding,
                )
            ):
                raise ConnectorRuntimeReconcileError("TARGET_IDENTITY_MISMATCH")
            if state.change_cursor is None:
                raise ConnectorRuntimeReconcileError("SOURCE_SYNC_STATE_INVALID")
            source_credential = ConnectorRuntimeReconciliationService._credential_metadata(
                db,
                tenant_id=request.tenant_id,
                credential_ref=source.credential_ref,
                expected_secret_type=(
                    "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
                    if request.source_type == "GOOGLE_DRIVE"
                    else "NAS_SMB_USERNAME_PASSWORD"
                ),
            )
            runtime_credential = ConnectorRuntimeReconciliationService._credential_metadata(
                db,
                tenant_id=request.tenant_id,
                credential_ref=binding.credential_ref,
                expected_secret_type="DIFY_DATASET_SERVICE_TOKEN",
            )

            source_items = tuple(
                db.scalars(
                    select(KnowledgeSourceItem)
                    .where(
                        KnowledgeSourceItem.tenant_id == request.tenant_id,
                        KnowledgeSourceItem.source_id == request.source_id,
                        KnowledgeSourceItem.status == "ACTIVE",
                    )
                    .order_by(KnowledgeSourceItem.source_item_mapping_id)
                )
            )
            if not source_items:
                raise ConnectorRuntimeReconcileError("SOURCE_DOCUMENT_SET_EMPTY")

            items: list[ConnectorRuntimeReconcileItem] = []
            ready_items: list[ConnectorRuntimeReconcileItem] = []
            fingerprint_items: list[dict[str, object]] = []
            already_ready = 0
            for source_item in source_items:
                item, fingerprint, is_ready = (
                    ConnectorRuntimeReconciliationService._inventory_item(
                        db,
                        request=request,
                        source_item=source_item,
                        state=state,
                        source_credential=source_credential,
                        runtime_credential=runtime_credential,
                    )
                )
                fingerprint_items.append(fingerprint)
                if is_ready:
                    already_ready += 1
                    ready_items.append(item)
                else:
                    items.append(item)

            payload = {
                "operation_id": str(request.operation_id),
                "tenant_id": str(request.tenant_id),
                "deployment_id": str(request.deployment_id),
                "knowledge_base_id": str(request.knowledge_base_id),
                "source_id": str(request.source_id),
                "source_type": request.source_type,
                "scope_kind": state.scope_kind,
                "scope_ref": state.scope_ref,
                "sync_generation": state.sync_generation,
                "change_cursor_sha256": hashlib.sha256(
                    state.change_cursor.encode("utf-8")
                ).hexdigest(),
                "source_credential": source_credential,
                "runtime_binding_id": str(request.runtime_binding_id),
                "runtime_type": request.runtime_type,
                "runtime_generation_id": request.runtime_generation_id,
                "runtime_dataset_id": request.runtime_dataset_id,
                "runtime_credential": runtime_credential,
                "items": fingerprint_items,
            }
            fingerprint = hashlib.sha256(
                json.dumps(
                    payload,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=True,
                ).encode("ascii")
            ).hexdigest()
            pinned_fingerprints = {
                event.payload.get("request_fingerprint")
                for event in db.scalars(select(Event).where(
                    Event.tenant_id == request.tenant_id,
                    Event.correlation_id == str(request.operation_id),
                    Event.event_type.in_((
                        "knowledge_source.runtime_reconcile_started",
                        "knowledge_source.runtime_reconcile_completed",
                    )),
                ))
                if isinstance(event.payload, dict)
                and "previous_runtime_mapping_id" in event.payload
                and isinstance(event.payload.get("request_fingerprint"), str)
            }
            if len(pinned_fingerprints) > 1:
                raise ConnectorRuntimeReconcileError("EVENT_AMBIGUOUS")
            if pinned_fingerprints and pinned_fingerprints != {fingerprint}:
                raise ConnectorRuntimeReconcileError("REQUEST_FINGERPRINT_MISMATCH")
            result = ConnectorRuntimeReconcileInventory(
                operation_id=request.operation_id,
                tenant_id=request.tenant_id,
                deployment_id=request.deployment_id,
                knowledge_base_id=request.knowledge_base_id,
                source_id=request.source_id,
                source_type=request.source_type,
                scope_ref=state.scope_ref,
                sync_generation=state.sync_generation,
                request_fingerprint=fingerprint,
                all_source_item_ids=tuple(
                    item.source_item_id for item in source_items
                ),
                items=tuple(items),
                ready_items=tuple(ready_items),
                needs_reconcile=len(items),
                already_ready=already_ready,
            )
            db.rollback()
            return result
        except ConnectorRuntimeReconcileError:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise ConnectorRuntimeReconcileError("INVENTORY_UNAVAILABLE") from None

    @staticmethod
    def _inventory_item(
        db: Session,
        *,
        request: ConnectorRuntimeReconcileRequest,
        source_item: KnowledgeSourceItem,
        state: KnowledgeSourceSyncState,
        source_credential: dict[str, str],
        runtime_credential: dict[str, str],
    ) -> tuple[ConnectorRuntimeReconcileItem, dict[str, object], bool]:
        document = db.scalar(
            select(Document).where(
                Document.document_id == source_item.document_id,
                Document.tenant_id == request.tenant_id,
                Document.knowledge_base_id == request.knowledge_base_id,
                Document.source_id == request.source_id,
                Document.lifecycle_status == "ACTIVE",
            )
        )
        if document is None or document.active_document_version_id is None:
            raise ConnectorRuntimeReconcileError("SOURCE_DOCUMENT_STATE_INVALID")
        version = db.scalar(
            select(DocumentVersion).where(
                DocumentVersion.document_version_id
                == document.active_document_version_id,
                DocumentVersion.document_id == document.document_id,
                DocumentVersion.readiness_status == "READY",
            )
        )
        creator = db.scalar(
            select(TenantMembership.membership_id).where(
                TenantMembership.membership_id
                == document.created_by_membership_id,
                TenantMembership.tenant_id == request.tenant_id,
                TenantMembership.membership_status == "ACTIVE",
            )
        )
        active_acl_entries = tuple(
            db.scalars(
                select(KnowledgeAclEntry)
                .where(
                    KnowledgeAclEntry.tenant_id == request.tenant_id,
                    KnowledgeAclEntry.knowledge_base_id
                    == request.knowledge_base_id,
                    KnowledgeAclEntry.document_id == document.document_id,
                    KnowledgeAclEntry.status == "ACTIVE",
                )
                .order_by(KnowledgeAclEntry.acl_entry_id)
            )
        )
        if (
            version is None
            or creator is None
            or not active_acl_entries
            or version.content_hash is None
            or len(version.content_hash) != 64
            or (
                # Drive metadata can advance without changing the READY bytes.
                request.source_type != "GOOGLE_DRIVE"
                and source_item.source_version != version.source_version
            )
        ):
            raise ConnectorRuntimeReconcileError("SOURCE_DOCUMENT_STATE_INVALID")

        mappings = tuple(
            db.scalars(
                select(KnowledgeRuntimeMapping).where(
                    KnowledgeRuntimeMapping.tenant_id == request.tenant_id,
                    KnowledgeRuntimeMapping.knowledge_base_id
                    == request.knowledge_base_id,
                    KnowledgeRuntimeMapping.document_id == document.document_id,
                    KnowledgeRuntimeMapping.document_version_id
                    == version.document_version_id,
                    KnowledgeRuntimeMapping.runtime_type == request.runtime_type,
                    KnowledgeRuntimeMapping.status.in_(("READY", "RETIRED")),
                )
            )
        )
        target_ready = tuple(
            candidate
            for candidate in mappings
            if candidate.status == "READY"
            and candidate.runtime_generation_id == request.runtime_generation_id
            and candidate.runtime_dataset_id == request.runtime_dataset_id
            and candidate.runtime_document_id is not None
            and candidate.last_validated_at is not None
        )
        authority_groups: dict[
            tuple[str, str], list[KnowledgeRuntimeMapping]
        ] = {}
        predecessor_ids: set[str] = set()
        operation_events = tuple(db.scalars(select(Event).where(
            Event.tenant_id == request.tenant_id,
            Event.correlation_id == str(request.operation_id),
            Event.event_type.in_((
                "knowledge_source.runtime_reconcile_started",
                "knowledge_source.runtime_reconcile_completed",
            )),
        )))
        for event in operation_events:
            payload = event.payload
            if not isinstance(payload, dict):
                raise ConnectorRuntimeReconcileError("EVENT_AMBIGUOUS")
            if payload.get("document_version_id") != str(version.document_version_id):
                continue
            if (
                event.source != "gateway.connector_runtime_reconciliation"
                or event.resource_id != str(request.source_id)
                or payload.get("operation_id") != str(request.operation_id)
                or payload.get("document_id") != str(document.document_id)
                or payload.get("knowledge_base_id") != str(request.knowledge_base_id)
                or payload.get("deployment_id") != str(request.deployment_id)
            ):
                raise ConnectorRuntimeReconcileError("EVENT_AMBIGUOUS")
            predecessor = payload.get("previous_runtime_mapping_id")
            if predecessor is not None:
                try:
                    if str(uuid.UUID(predecessor)) != predecessor:
                        raise ValueError
                except (ValueError, TypeError, AttributeError):
                    raise ConnectorRuntimeReconcileError("EVENT_AMBIGUOUS") from None
                predecessor_ids.add(predecessor)
        if len(predecessor_ids) > 1:
            raise ConnectorRuntimeReconcileError("EVENT_AMBIGUOUS")
        if predecessor_ids and not any(
            str(candidate.mapping_id) in predecessor_ids for candidate in mappings
        ):
            raise ConnectorRuntimeReconcileError("RUNTIME_MAPPING_AMBIGUOUS")
        for candidate in mappings:
            if (
                candidate.runtime_generation_id == request.runtime_generation_id
                and candidate.runtime_dataset_id == request.runtime_dataset_id
            ):
                continue
            retired_binding = db.scalar(
                select(KnowledgeRuntimeBinding.binding_id).where(
                    KnowledgeRuntimeBinding.tenant_id == request.tenant_id,
                    KnowledgeRuntimeBinding.knowledge_base_id
                    == request.knowledge_base_id,
                    KnowledgeRuntimeBinding.runtime_type == request.runtime_type,
                    KnowledgeRuntimeBinding.runtime_generation_id
                    == candidate.runtime_generation_id,
                    KnowledgeRuntimeBinding.runtime_dataset_id
                    == candidate.runtime_dataset_id,
                    KnowledgeRuntimeBinding.status == "RETIRED",
                )
            )
            if retired_binding is not None:
                if predecessor_ids and str(candidate.mapping_id) not in predecessor_ids:
                    continue
                authority_groups.setdefault(
                    (
                        candidate.runtime_generation_id,
                        candidate.runtime_dataset_id,
                    ),
                    [],
                ).append(candidate)
        authority_candidates: list[KnowledgeRuntimeMapping] = []
        historical_ready_count = sum(
            candidate.status == "READY"
            for candidates in authority_groups.values()
            for candidate in candidates
        )
        for candidates in authority_groups.values():
            ready_candidates = [
                candidate for candidate in candidates if candidate.status == "READY"
            ]
            retired_candidates = [
                candidate for candidate in candidates if candidate.status == "RETIRED"
            ]
            if len(ready_candidates) > 1:
                raise ConnectorRuntimeReconcileError("RUNTIME_MAPPING_AMBIGUOUS")
            if not ready_candidates:
                if not target_ready and historical_ready_count == 1:
                    # Earlier generations are history, not competing authority.
                    # The unique READY mapping still undergoes evidence checks.
                    continue
                if len(candidates) == 1 and target_ready:
                    authority_candidates.append(candidates[0])
                    continue
                raise ConnectorRuntimeReconcileError("RUNTIME_MAPPING_AMBIGUOUS")
            if len(retired_candidates) != len(candidates) - 1:
                raise ConnectorRuntimeReconcileError("RUNTIME_MAPPING_AMBIGUOUS")
            if len(candidates) > 1:
                candidate_fingerprints: set[str] = set()
                for candidate in candidates:
                    if (
                        candidate.runtime_document_id is None
                        or candidate.last_validated_at is None
                    ):
                        raise ConnectorRuntimeReconcileError(
                            "CITATION_EVIDENCE_INCOMPLETE"
                        )
                    candidate_citations = tuple(
                        db.scalars(
                            select(CitationEvidenceMapping)
                            .where(
                                CitationEvidenceMapping.runtime_mapping_id
                                == candidate.mapping_id
                            )
                            .order_by(CitationEvidenceMapping.runtime_segment_id)
                        )
                    )
                    if not candidate_citations:
                        raise ConnectorRuntimeReconcileError(
                            "CITATION_EVIDENCE_INCOMPLETE"
                        )
                    candidate_fingerprints.add(
                        _canonical_evidence_fingerprint(candidate_citations)
                    )
                if len(candidate_fingerprints) != 1:
                    raise ConnectorRuntimeReconcileError(
                        "RUNTIME_MAPPING_AMBIGUOUS"
                    )
            authority_candidates.append(ready_candidates[0])
        ready_mapping_ids = {
            candidate.mapping_id for candidate in mappings if candidate.status == "READY"
        }
        if len(target_ready) > 1:
            raise ConnectorRuntimeReconcileError("RUNTIME_MAPPING_AMBIGUOUS")
        if len(target_ready) == 1:
            # A current READY mapping is already authoritative for this item.
            # Preserve a unique retired authority when present so inventory
            # fingerprints remain stable across an idempotent rerun.  A
            # current-only READY item has no retired authority to preserve.
            if len(authority_candidates) > 1:
                raise ConnectorRuntimeReconcileError("RUNTIME_MAPPING_AMBIGUOUS")
            if len(authority_candidates) == 1:
                mapping = authority_candidates[0]
                if ready_mapping_ids != {target_ready[0].mapping_id}:
                    raise ConnectorRuntimeReconcileError("RUNTIME_MAPPING_AMBIGUOUS")
            else:
                mapping = target_ready[0]
                if ready_mapping_ids != {mapping.mapping_id}:
                    raise ConnectorRuntimeReconcileError("RUNTIME_MAPPING_AMBIGUOUS")
            is_ready = True
        else:
            if len(authority_candidates) != 1:
                raise ConnectorRuntimeReconcileError("RUNTIME_MAPPING_AMBIGUOUS")
            mapping = authority_candidates[0]
            if ready_mapping_ids != {mapping.mapping_id}:
                raise ConnectorRuntimeReconcileError("RUNTIME_MAPPING_AMBIGUOUS")
            is_ready = False
        citations = tuple(
            db.scalars(
                select(CitationEvidenceMapping)
                .where(
                    CitationEvidenceMapping.runtime_mapping_id == mapping.mapping_id
                )
                .order_by(CitationEvidenceMapping.runtime_segment_id)
            )
        )
        if (
            not citations
            or mapping.runtime_document_id is None
            or mapping.last_validated_at is None
        ):
            raise ConnectorRuntimeReconcileError("CITATION_EVIDENCE_INCOMPLETE")
        citation_fingerprint = hashlib.sha256(
            json.dumps(
                [
                    {
                        "runtime_segment_id": citation.runtime_segment_id,
                        "locator_json": citation.locator_json,
                        "content_hash": citation.content_hash,
                    }
                    for citation in citations
                ],
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("ascii")
        ).hexdigest()
        evidence_fingerprint = _canonical_evidence_fingerprint(citations)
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
                    for entry in active_acl_entries
                ],
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("ascii")
        ).hexdigest()
        if is_ready:
            target_citations = tuple(
                db.scalars(
                    select(CitationEvidenceMapping).where(
                        CitationEvidenceMapping.runtime_mapping_id
                        == target_ready[0].mapping_id
                    )
                )
            )
            if (
                not target_citations
                or _canonical_evidence_fingerprint(target_citations)
                != evidence_fingerprint
            ):
                raise ConnectorRuntimeReconcileError("CITATION_EVIDENCE_INCOMPLETE")

        fingerprint = {
            "source_item_mapping_id": str(source_item.source_item_mapping_id),
            "source_item_id": source_item.source_item_id,
            "source_path": source_item.source_path,
            "source_version": source_item.source_version,
            "source_modified_at": source_item.source_modified_at.isoformat(),
            "media_type": source_item.mime_type,
            "document_id": str(document.document_id),
            "document_version_id": str(version.document_version_id),
            "content_hash": version.content_hash,
            "runtime_mapping_id": str(mapping.mapping_id),
            "runtime_generation_id": mapping.runtime_generation_id,
            "runtime_dataset_id": mapping.runtime_dataset_id,
            "runtime_document_id": mapping.runtime_document_id,
            "citation_fingerprint": citation_fingerprint,
            "evidence_fingerprint": evidence_fingerprint,
            "acl_fingerprint": acl_fingerprint,
        }
        guard = ExternalSourceRuntimeReconcileGuard(
            tenant_id=request.tenant_id,
            knowledge_base_id=request.knowledge_base_id,
            source_id=request.source_id,
            source_type=request.source_type,
            source_credential_ref=uuid.UUID(source_credential["secret_id"]),
            source_credential_metadata_fingerprint=(
                _credential_metadata_fingerprint(source_credential)
            ),
            source_item_mapping_id=source_item.source_item_mapping_id,
            source_sync_state_id=state.source_sync_state_id,
            source_scope_kind=state.scope_kind,
            source_scope_ref=state.scope_ref,
            source_sync_generation=state.sync_generation,
            source_change_cursor_sha256=hashlib.sha256(
                state.change_cursor.encode("utf-8")
            ).hexdigest(),
            source_path=source_item.source_path,
            source_modified_at=source_item.source_modified_at,
            media_type=source_item.mime_type,
            acl_fingerprint=acl_fingerprint,
            previous_runtime_mapping_id=mapping.mapping_id,
            citation_fingerprint=citation_fingerprint,
            evidence_fingerprint=evidence_fingerprint,
            document_id=document.document_id,
            document_version_id=version.document_version_id,
            source_version=source_item.source_version,
            content_hash=version.content_hash,
            runtime_binding_id=request.runtime_binding_id,
            runtime_credential_ref=uuid.UUID(runtime_credential["secret_id"]),
            runtime_credential_metadata_fingerprint=(
                _credential_metadata_fingerprint(runtime_credential)
            ),
            runtime_type=request.runtime_type,
            runtime_generation_id=request.runtime_generation_id,
            runtime_dataset_id=request.runtime_dataset_id,
        )
        item = ConnectorRuntimeReconcileItem(
                source_item_mapping_id=source_item.source_item_mapping_id,
                source_item_id=source_item.source_item_id,
                source_path=source_item.source_path,
                source_version=source_item.source_version,
                source_modified_at=source_item.source_modified_at,
                media_type=source_item.mime_type,
                document_id=document.document_id,
                document_version_id=version.document_version_id,
                content_hash=version.content_hash,
                previous_runtime_mapping_id=mapping.mapping_id,
                current_runtime_mapping_id=(
                    target_ready[0].mapping_id if is_ready else None
                ),
                guard=guard,
        )
        return item, fingerprint, is_ready


def _inventory_receipt(
    inventory: ConnectorRuntimeReconcileInventory,
) -> dict[str, object]:
    return {
        "schema_version": "ai-box-connector-runtime-reconcile.v1",
        "action": "INVENTORY",
        "operation_id": str(inventory.operation_id),
        "tenant_id": str(inventory.tenant_id),
        "deployment_id": str(inventory.deployment_id),
        "knowledge_base_id": str(inventory.knowledge_base_id),
        "source_id": str(inventory.source_id),
        "source_type": inventory.source_type,
        "scope_ref": inventory.scope_ref,
        "sync_generation": inventory.sync_generation,
        "request_fingerprint": inventory.request_fingerprint,
        "source_item_count": len(inventory.all_source_item_ids),
        "needs_reconcile": inventory.needs_reconcile,
        "already_ready": inventory.already_ready,
        "document_version_ids": [
            str(item.document_version_id) for item in inventory.items
        ],
        "status": "PASS",
    }


def _result_receipt(
    result: ConnectorRuntimeReconcileResult,
) -> dict[str, object]:
    return {
        "schema_version": "ai-box-connector-runtime-reconcile.v1",
        "action": "RECONCILE",
        "operation_id": str(result.operation_id),
        "source_id": str(result.source_id),
        "request_fingerprint": result.request_fingerprint,
        "reconciled": result.reconciled,
        "already_ready": result.already_ready,
        "status": "PASS",
    }


def _build_normalizer(
    settings: RuntimeIngestionWorkerSettings,
) -> DoclingEvidenceNormalizer:
    preflight = LocalArtifactPreflight(
        manifest_path=settings.normalizer_artifact_manifest,
        tokenizer_root=settings.normalizer_tokenizer_root,
        docling_artifacts_root=settings.docling_artifacts_root,
    )
    return DoclingEvidenceNormalizer(
        FixedDoclingBackend(
            preflight=preflight,
            tokenizer_root=settings.normalizer_tokenizer_root,
            docling_artifacts_root=settings.docling_artifacts_root,
            ocr_enabled=settings.normalizer_ocr_enabled,
            max_tokens=settings.normalizer_max_tokens,
            num_threads=settings.normalizer_num_threads,
        )
    )


def _build_runtime_adapter(
    db: Session,
    *,
    request: ConnectorRuntimeReconcileRequest,
    secret_store: LocalEncryptedSecretStore,
    runtime_base_url: str,
) -> DifyKnowledgeRuntimeAdapter:
    binding = RuntimeBindingResolver.resolve(
        db,
        tenant_id=request.tenant_id,
        knowledge_base_id=request.knowledge_base_id,
        runtime_type=request.runtime_type,
    )
    if (
        binding.binding_id != request.runtime_binding_id
        or binding.runtime_generation_id != request.runtime_generation_id
        or binding.runtime_dataset_id != request.runtime_dataset_id
    ):
        raise ConnectorRuntimeReconcileError("TARGET_IDENTITY_MISMATCH")
    transport = RuntimeBindingAdapterFactory.dify_transport(
        db,
        binding=binding,
        secret_store=secret_store,
        base_url=runtime_base_url,
        timeout_seconds=30,
    )
    return DifyKnowledgeRuntimeAdapter(transport, discover_dataset_profile=True)


def _source_credential_ref(
    db: Session,
    *,
    request: ConnectorRuntimeReconcileRequest,
    expected_secret_type: str,
) -> uuid.UUID:
    source = db.scalar(
        select(KnowledgeSource).where(
            KnowledgeSource.source_id == request.source_id,
            KnowledgeSource.tenant_id == request.tenant_id,
            KnowledgeSource.knowledge_base_id == request.knowledge_base_id,
            KnowledgeSource.source_type == request.source_type,
        )
    )
    try:
        credential_ref = uuid.UUID(source.credential_ref or "") if source else None
    except ValueError:
        credential_ref = None
    if credential_ref is None:
        raise ConnectorRuntimeReconcileError("SOURCE_CREDENTIAL_UNAVAILABLE")
    secret_id = db.scalar(
        select(secret_records.c.secret_id).where(
            secret_records.c.secret_id == credential_ref,
            secret_records.c.tenant_id == request.tenant_id,
            secret_records.c.secret_type == expected_secret_type,
            secret_records.c.status == "ACTIVE",
        )
    )
    if secret_id != credential_ref:
        raise ConnectorRuntimeReconcileError("SOURCE_CREDENTIAL_UNAVAILABLE")
    return credential_ref


def _nas_credentials(raw: str) -> tuple[str, str]:
    try:
        payload = json.loads(raw)
        if set(payload) != {"username", "password"}:
            raise ValueError
        username = payload["username"]
        password = payload["password"]
        if (
            not isinstance(username, str)
            or not isinstance(password, str)
            or not username
            or not password
        ):
            raise ValueError
        return username, password
    except (TypeError, ValueError, json.JSONDecodeError):
        raise ConnectorRuntimeReconcileError("SOURCE_CREDENTIAL_UNAVAILABLE") from None


def _require_reconcile_authorization(operation_id: uuid.UUID) -> None:
    expected = f"AUTHORIZE_CONNECTOR_RUNTIME_RECONCILE:{operation_id}"
    if os.environ.get("AI_BOX_CONNECTOR_RUNTIME_RECONCILE_AUTHORIZATION") != expected:
        raise ConnectorRuntimeReconcileError("RECONCILE_AUTHORIZATION_REQUIRED")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inventory or reconcile existing connector runtime mappings.",
    )
    parser.add_argument("--action", required=True, choices=("INVENTORY", "RECONCILE"))
    parser.add_argument("--operation-id", required=True, type=uuid.UUID)
    parser.add_argument("--tenant-id", required=True, type=uuid.UUID)
    parser.add_argument("--deployment-id", required=True, type=uuid.UUID)
    parser.add_argument("--knowledge-base-id", required=True, type=uuid.UUID)
    parser.add_argument("--source-id", required=True, type=uuid.UUID)
    parser.add_argument("--source-type", required=True, choices=tuple(_SOURCE_SCOPE_KINDS))
    parser.add_argument("--runtime-binding-id", required=True, type=uuid.UUID)
    parser.add_argument("--runtime-type", default="DIFY")
    parser.add_argument("--runtime-generation-id", required=True)
    parser.add_argument("--runtime-dataset-id", required=True)
    parser.add_argument("--expected-request-fingerprint")
    parser.add_argument("--runtime-base-url")
    parser.add_argument("--source-commit-sha")
    return parser


def run_operator(argv: Sequence[str] | None = None) -> dict[str, object]:
    args = _parser().parse_args(argv)
    settings = get_runtime_ingestion_worker_settings()
    request = ConnectorRuntimeReconcileRequest(
        operation_id=args.operation_id,
        tenant_id=args.tenant_id,
        deployment_id=args.deployment_id,
        knowledge_base_id=args.knowledge_base_id,
        source_id=args.source_id,
        source_type=args.source_type,
        runtime_binding_id=args.runtime_binding_id,
        runtime_type=args.runtime_type,
        runtime_generation_id=args.runtime_generation_id,
        runtime_dataset_id=args.runtime_dataset_id,
    )
    source_commit_sha = args.source_commit_sha or settings.source_commit_sha
    if (
        not isinstance(source_commit_sha, str)
        or not _SOURCE_COMMIT_PATTERN.fullmatch(source_commit_sha)
    ):
        raise ConnectorRuntimeReconcileError("SOURCE_COMMIT_SHA_INVALID")
    factory = sessionmaker(
        bind=create_engine(settings.database_url, pool_pre_ping=True, future=True),
        autoflush=False,
        expire_on_commit=False,
    )
    with factory() as db:
        inventory = ConnectorRuntimeReconciliationService.inventory(
            db,
            request=request,
        )
        if args.action == "INVENTORY":
            return _inventory_receipt(inventory)
        expected_fingerprint = args.expected_request_fingerprint or ""
        if expected_fingerprint != inventory.request_fingerprint:
            raise ConnectorRuntimeReconcileError("REQUEST_FINGERPRINT_MISMATCH")
        _require_reconcile_authorization(request.operation_id)
        secret_store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
        runtime_adapter = _build_runtime_adapter(
            db,
            request=request,
            secret_store=secret_store,
            runtime_base_url=args.runtime_base_url or settings.dify_internal_url,
        )
        normalizer = _build_normalizer(settings)
        if request.source_type == "GOOGLE_DRIVE":
            credential_ref = _source_credential_ref(
                db,
                request=request,
                expected_secret_type="GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH",
            )
            drive = GoogleDriveAdapter.from_secret_store(
                db,
                tenant_id=request.tenant_id,
                credential_ref=credential_ref,
                secret_store=secret_store,
            )
            result = ConnectorRuntimeReconciliationService.reconcile_google_drive(
                db,
                request=request,
                expected_request_fingerprint=expected_fingerprint,
                drive=drive,
                normalizer=normalizer,
                runtime_adapter=runtime_adapter,
                scratch_directory=settings.runtime_ingestion_scratch_root,
                max_file_bytes=_MAX_SOURCE_FILE_BYTES,
                configured_deployment_mode=settings.deployment_mode,
                app_version=settings.app_version,
                source_commit_sha=source_commit_sha,
            )
        else:
            if inventory.scope_ref != NAS_SMB_HERO_SCOPE_REF:
                raise ConnectorRuntimeReconcileError("SOURCE_SCOPE_UNSUPPORTED")
            credential_ref = _source_credential_ref(
                db,
                request=request,
                expected_secret_type="NAS_SMB_USERNAME_PASSWORD",
            )
            username, password = _nas_credentials(
                secret_store.read(db, request.tenant_id, credential_ref)
            )
            _NAS_MOUNTPOINT.mkdir(mode=0o700, parents=True, exist_ok=True)
            profile = CifsMountProfile(
                NAS_SMB_HERO_APPROVED_IPV4,
                NAS_SMB_HERO_SHARE_NAME,
                _NAS_MOUNTPOINT,
            )
            with mounted_cifs_share(
                profile,
                username=username,
                password=password,
            ) as mounted_root:
                snapshot = MountedShareAdapter(
                    mounted_root,
                    expected_scope_ref=NAS_SMB_HERO_SCOPE_REF,
                    max_file_bytes=_MAX_SOURCE_FILE_BYTES,
                ).materialize_snapshot(settings.runtime_ingestion_scratch_root)
            try:
                result = ConnectorRuntimeReconciliationService.reconcile_nas_snapshot(
                    db,
                    request=request,
                    expected_request_fingerprint=expected_fingerprint,
                    snapshot=snapshot,
                    normalizer=normalizer,
                    runtime_adapter=runtime_adapter,
                    configured_deployment_mode=settings.deployment_mode,
                    app_version=settings.app_version,
                    source_commit_sha=source_commit_sha,
                )
            finally:
                snapshot.cleanup()
        return _result_receipt(result)


def main() -> None:
    try:
        receipt = run_operator()
    except ConnectorRuntimeReconcileError as exc:
        print(
            json.dumps(
                {
                    "schema_version": "ai-box-connector-runtime-reconcile.v1",
                    "status": "BLOCKED",
                    "stop_code": exc.code,
                },
                sort_keys=True,
            )
        )
        raise SystemExit(3) from None
    except Exception:
        print(
            json.dumps(
                {
                    "schema_version": "ai-box-connector-runtime-reconcile.v1",
                    "status": "BLOCKED",
                    "stop_code": "OPERATOR_UNAVAILABLE",
                },
                sort_keys=True,
            )
        )
        raise SystemExit(3) from None
    print(json.dumps(receipt, sort_keys=True))


if __name__ == "__main__":
    main()
