from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import BinaryIO, Literal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.background_jobs import BackgroundJobDispatcher, RuntimeIngestionJobPayload
from app.context_services import AIBoxIdentityContext
from app.knowledge_permission_scope import KnowledgePermissionScopeService
from app.models import (
    Document,
    DocumentVersion,
    Event,
    KnowledgeAclEntry,
    KnowledgeBase,
    UploadedFile,
)
from app.original_file_store import (
    OriginalFileStore,
    OriginalFileStoreError,
    OriginalTooLarge,
)
from app.upload_validation import (
    UploadValidationError,
    normalize_upload_title,
    validate_upload,
)
from app.runtime_binding import RuntimeBindingError, RuntimeBindingResolver


logger = logging.getLogger(__name__)


class KnowledgeBaseNotFound(Exception):
    """The requested active KnowledgeBase is unavailable in this Tenant."""


class KnowledgeProcessingUnavailable(Exception):
    """The approved runtime ingestion target is unavailable."""


class UploadCommitFailed(Exception):
    """The product transaction failed after compensation was attempted."""


class ManualUploadDocumentNotFound(Exception):
    """The requested Manual Upload document is unavailable to this caller."""


class DocumentVersionUpdateInProgress(Exception):
    """The Manual Upload document already has a candidate version in progress."""


@dataclass(frozen=True)
class ManualUploadResult:
    document_id: UUID
    document_version_id: UUID
    uploaded_file_id: UUID
    original_filename: str
    mime_type: str
    size_bytes: int
    sha256: str
    status: Literal["PROCESSING"] = "PROCESSING"


class ManualUploadService:
    @staticmethod
    def create(
        db: Session,
        *,
        context: AIBoxIdentityContext,
        knowledge_base_id: UUID,
        file_stream: BinaryIO,
        original_filename: str | None,
        title: str | None,
        file_store: OriginalFileStore,
        max_bytes: int,
        dispatcher: BackgroundJobDispatcher,
    ) -> ManualUploadResult:
        storage_key: str | None = None
        published = False
        document: Document | None = None
        version: DocumentVersion | None = None

        try:
            knowledge_base = db.scalar(
                select(KnowledgeBase).where(
                    KnowledgeBase.knowledge_base_id == knowledge_base_id,
                    KnowledgeBase.tenant_id == context.tenant.tenant_id,
                    KnowledgeBase.status == "ACTIVE",
                )
            )
            if knowledge_base is None:
                raise KnowledgeBaseNotFound

            try:
                binding = RuntimeBindingResolver.resolve(
                    db,
                    tenant_id=context.tenant.tenant_id,
                    knowledge_base_id=knowledge_base.knowledge_base_id,
                    runtime_type="DIFY",
                )
            except RuntimeBindingError:
                raise KnowledgeProcessingUnavailable from None

            _reject_oversize_stream(file_stream, max_bytes)
            validated = validate_upload(original_filename, file_stream)
            normalized_title = normalize_upload_title(
                title,
                validated.original_filename,
            )

            document = Document(
                tenant_id=context.tenant.tenant_id,
                knowledge_base_id=knowledge_base.knowledge_base_id,
                source_id=None,
                title=normalized_title,
                lifecycle_status="ACTIVE",
                active_document_version_id=None,
                created_by_membership_id=context.membership.membership_id,
            )
            db.add(document)
            db.flush()

            version = DocumentVersion(
                document_id=document.document_id,
                version_number=1,
                readiness_status="PROCESSING",
            )
            db.add(version)
            db.flush()

            storage_key = (
                f"tenants/{context.tenant.tenant_id}/documents/{document.document_id}"
                f"/versions/{version.document_version_id}/original"
            )
            stored = file_store.store(storage_key, file_stream, max_bytes)
            published = True

            version.content_hash = stored.sha256
            uploaded = UploadedFile(
                tenant_id=context.tenant.tenant_id,
                document_id=document.document_id,
                document_version_id=version.document_version_id,
                storage_key=storage_key,
                original_filename=validated.original_filename,
                mime_type=validated.canonical_mime_type,
                size_bytes=stored.size_bytes,
                sha256=stored.sha256,
            )
            db.add(uploaded)
            db.flush()

            acl_entry = KnowledgeAclEntry(
                tenant_id=context.tenant.tenant_id,
                knowledge_base_id=knowledge_base.knowledge_base_id,
                document_id=document.document_id,
                subject_type="MEMBERSHIP",
                membership_id=context.membership.membership_id,
                status="ACTIVE",
                created_by_membership_id=context.membership.membership_id,
            )
            db.add(acl_entry)
            db.flush()

            db.add(
                Event(
                    event_type="knowledge.acl_granted",
                    tenant_id=context.tenant.tenant_id,
                    actor_type="USER",
                    actor_id=context.user.user_id,
                    source="gateway.manual_upload",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="document",
                    resource_id=str(document.document_id),
                    payload={
                        "acl_entry_id": str(acl_entry.acl_entry_id),
                        "knowledge_base_id": str(knowledge_base.knowledge_base_id),
                        "subject_type": "MEMBERSHIP",
                        "subject_id": str(context.membership.membership_id),
                        "status": "ACTIVE",
                    },
                )
            )

            db.add(
                Event(
                    event_type="document.uploaded",
                    tenant_id=context.tenant.tenant_id,
                    actor_type="USER",
                    actor_id=context.user.user_id,
                    source="gateway.manual_upload",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="document",
                    resource_id=str(document.document_id),
                    payload={
                        "document_version_id": str(version.document_version_id),
                        "uploaded_file_id": str(uploaded.uploaded_file_id),
                        "mime_type": validated.canonical_mime_type,
                        "size_bytes": stored.size_bytes,
                        "status": "PROCESSING",
                    },
                )
            )

            payload = RuntimeIngestionJobPayload(
                tenant_id=context.tenant.tenant_id,
                document_version_id=version.document_version_id,
                runtime_type=binding.runtime_type,
                runtime_generation_id=binding.runtime_generation_id,
                runtime_dataset_id=binding.runtime_dataset_id,
            )
            if not dispatcher.enqueue_runtime_ingestion(payload):
                raise RuntimeError("runtime ingestion job was not enqueued")

            result = ManualUploadResult(
                document_id=document.document_id,
                document_version_id=version.document_version_id,
                uploaded_file_id=uploaded.uploaded_file_id,
                original_filename=validated.original_filename,
                mime_type=validated.canonical_mime_type,
                size_bytes=stored.size_bytes,
                sha256=stored.sha256,
            )
            db.commit()
            return result
        except (
            KnowledgeBaseNotFound,
            KnowledgeProcessingUnavailable,
            UploadValidationError,
            OriginalFileStoreError,
        ):
            _safe_rollback(db, document, version)
            raise
        except Exception as exc:
            _safe_rollback(db, document, version)
            if published and storage_key is not None:
                try:
                    file_store.delete(storage_key)
                except Exception:
                    logger.error(
                        "manual upload compensation delete failed document_id=%s "
                        "document_version_id=%s",
                        document.document_id if document is not None else "unassigned",
                        version.document_version_id if version is not None else "unassigned",
                    )
            raise UploadCommitFailed from exc

    @staticmethod
    def create_version(
        db: Session,
        *,
        context: AIBoxIdentityContext,
        knowledge_base_id: UUID,
        document_id: UUID,
        file_stream: BinaryIO,
        original_filename: str | None,
        file_store: OriginalFileStore,
        max_bytes: int,
        dispatcher: BackgroundJobDispatcher,
    ) -> ManualUploadResult:
        storage_key: str | None = None
        published = False
        document: Document | None = None
        version: DocumentVersion | None = None

        try:
            document = db.scalar(
                select(Document)
                .join(
                    KnowledgeBase,
                    (KnowledgeBase.tenant_id == Document.tenant_id)
                    & (
                        KnowledgeBase.knowledge_base_id
                        == Document.knowledge_base_id
                    ),
                )
                .where(
                    Document.tenant_id == context.tenant.tenant_id,
                    Document.knowledge_base_id == knowledge_base_id,
                    Document.document_id == document_id,
                    Document.lifecycle_status == "ACTIVE",
                    Document.source_id.is_(None),
                    KnowledgeBase.status == "ACTIVE",
                )
                .with_for_update(of=Document)
            )
            if document is None:
                raise ManualUploadDocumentNotFound

            is_creator = (
                document.created_by_membership_id
                == context.membership.membership_id
            )
            can_read = KnowledgePermissionScopeService.can_read_document(
                db,
                context=context,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
            )
            if not is_creator or not can_read:
                _record_version_update_denial(
                    db,
                    context=context,
                    document=document,
                )
                try:
                    db.commit()
                except Exception:
                    _safe_rollback(db, document, None)
                    raise UploadCommitFailed from None
                raise ManualUploadDocumentNotFound

            try:
                binding = RuntimeBindingResolver.resolve(
                    db,
                    tenant_id=context.tenant.tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    runtime_type="DIFY",
                )
            except RuntimeBindingError:
                raise KnowledgeProcessingUnavailable from None

            processing_version = db.scalar(
                select(DocumentVersion.document_version_id)
                .where(
                    DocumentVersion.document_id == document.document_id,
                    DocumentVersion.readiness_status == "PROCESSING",
                )
                .limit(1)
                .with_for_update()
            )
            if processing_version is not None:
                raise DocumentVersionUpdateInProgress

            next_version_number = (
                db.scalar(
                    select(func.max(DocumentVersion.version_number)).where(
                        DocumentVersion.document_id == document.document_id
                    )
                )
                or 0
            ) + 1

            _reject_oversize_stream(file_stream, max_bytes)
            validated = validate_upload(original_filename, file_stream)

            version = DocumentVersion(
                document_id=document.document_id,
                version_number=next_version_number,
                readiness_status="PROCESSING",
            )
            db.add(version)
            db.flush()

            storage_key = (
                f"tenants/{context.tenant.tenant_id}/documents/{document.document_id}"
                f"/versions/{version.document_version_id}/original"
            )
            stored = file_store.store(storage_key, file_stream, max_bytes)
            published = True

            version.content_hash = stored.sha256
            uploaded = UploadedFile(
                tenant_id=context.tenant.tenant_id,
                document_id=document.document_id,
                document_version_id=version.document_version_id,
                storage_key=storage_key,
                original_filename=validated.original_filename,
                mime_type=validated.canonical_mime_type,
                size_bytes=stored.size_bytes,
                sha256=stored.sha256,
            )
            db.add(uploaded)
            db.flush()

            db.add(
                Event(
                    event_type="document.uploaded",
                    tenant_id=context.tenant.tenant_id,
                    actor_type="USER",
                    actor_id=context.user.user_id,
                    source="gateway.manual_upload",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="document",
                    resource_id=str(document.document_id),
                    payload={
                        "document_version_id": str(version.document_version_id),
                        "uploaded_file_id": str(uploaded.uploaded_file_id),
                        "mime_type": validated.canonical_mime_type,
                        "size_bytes": stored.size_bytes,
                        "status": "PROCESSING",
                    },
                )
            )

            payload = RuntimeIngestionJobPayload(
                tenant_id=context.tenant.tenant_id,
                document_version_id=version.document_version_id,
                runtime_type=binding.runtime_type,
                runtime_generation_id=binding.runtime_generation_id,
                runtime_dataset_id=binding.runtime_dataset_id,
            )
            if not dispatcher.enqueue_runtime_ingestion(payload):
                raise RuntimeError("runtime ingestion job was not enqueued")

            result = ManualUploadResult(
                document_id=document.document_id,
                document_version_id=version.document_version_id,
                uploaded_file_id=uploaded.uploaded_file_id,
                original_filename=validated.original_filename,
                mime_type=validated.canonical_mime_type,
                size_bytes=stored.size_bytes,
                sha256=stored.sha256,
            )
            db.commit()
            return result
        except (
            ManualUploadDocumentNotFound,
            DocumentVersionUpdateInProgress,
            KnowledgeProcessingUnavailable,
            UploadValidationError,
            OriginalFileStoreError,
            UploadCommitFailed,
        ):
            _safe_rollback(db, document, version)
            raise
        except Exception as exc:
            _safe_rollback(db, document, version)
            if published and storage_key is not None:
                try:
                    file_store.delete(storage_key)
                except Exception:
                    logger.error(
                        "manual upload compensation delete failed document_id=%s "
                        "document_version_id=%s",
                        document.document_id if document is not None else "unassigned",
                        version.document_version_id if version is not None else "unassigned",
                    )
            raise UploadCommitFailed from exc


def _record_version_update_denial(
    db: Session,
    *,
    context: AIBoxIdentityContext,
    document: Document,
) -> None:
    db.add(
        Event(
            event_type="permission.denied",
            tenant_id=context.tenant.tenant_id,
            actor_type="USER",
            actor_id=context.user.user_id,
            source="gateway.manual_upload",
            severity="INFO",
            sensitivity="STANDARD",
            resource_type="document",
            resource_id=str(document.document_id),
            payload={
                "knowledge_base_id": str(document.knowledge_base_id),
                "requested_scope": "KNOWLEDGE_UPDATE_OWN",
                "policy": "DOCUMENT_CREATOR_AND_KNOWLEDGE_ACL",
                "channel": "WEB_API",
                "result": "DENIED",
            },
        )
    )


def _reject_oversize_stream(file_stream: BinaryIO, max_bytes: int) -> None:
    try:
        file_stream.seek(0, 2)
        size_bytes = file_stream.tell()
        file_stream.seek(0)
    except (OSError, ValueError):
        try:
            file_stream.seek(0)
        except (OSError, ValueError):
            pass
        raise UploadValidationError("invalid_file_container") from None

    if size_bytes > max_bytes:
        raise OriginalTooLarge("original exceeds configured byte limit")


def _safe_rollback(
    db: Session,
    document: Document | None,
    version: DocumentVersion | None,
) -> None:
    try:
        db.rollback()
    except Exception:
        logger.error(
            "manual upload rollback failed document_id=%s document_version_id=%s",
            document.document_id if document is not None else "unassigned",
            version.document_version_id if version is not None else "unassigned",
        )
