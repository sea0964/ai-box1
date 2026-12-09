from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.context_services import AIBoxIdentityContext
from app.knowledge_permission_scope import KnowledgePermissionScopeService
from app.models import (
    Document,
    DocumentVersion,
    Event,
    KnowledgeBase,
    KnowledgeRuntimeMapping,
)

DocumentProductStatus = Literal["PROCESSING", "READY", "FAILED"]
DocumentFailureCategory = Literal[
    "DOCUMENT_UNREADABLE",
    "PROCESSING_UNAVAILABLE",
    "PROCESSING_FAILED",
]


class DocumentVersionNotFound(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Document version is unavailable.")


class DocumentVersionAccessDenied(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Document version is unavailable.")


class DocumentStatusUnavailable(RuntimeError):
    def __init__(self, _detail: object | None = None) -> None:
        super().__init__("Document status service is unavailable.")


@dataclass(frozen=True)
class DocumentStatusResult:
    document_id: UUID
    document_version_id: UUID
    version_number: int
    title: str
    status: DocumentProductStatus
    is_active: bool
    created_at: datetime
    active_from: datetime | None
    failure_category: DocumentFailureCategory | None
    message: str


_UNREADABLE_FAILURES = frozenset(
    {
        "NORMALIZER:UNSUPPORTED_MEDIA_TYPE",
        "NORMALIZER:CONVERSION_FAILED",
        "NORMALIZER:PARTIAL_CONVERSION",
        "NORMALIZER:EMPTY_EVIDENCE",
        "NORMALIZER:LOCATOR_MISSING",
        "NORMALIZER:LOCATOR_AMBIGUOUS",
        "NORMALIZER:INVALID_EVIDENCE",
    }
)
_UNAVAILABLE_FAILURES = frozenset(
    {
        "NORMALIZER:DEPENDENCY_UNAVAILABLE",
        "NORMALIZER:MODEL_UNAVAILABLE",
        "NORMALIZER:NORMALIZATION_TIMEOUT",
        "SCRATCH:UNAVAILABLE",
        "ORIGINAL:UNAVAILABLE",
        "RUNTIME:RATE_LIMITED",
        "RUNTIME:UNAVAILABLE",
        "RUNTIME:TIMEOUT",
        "RUNTIME:AMBIGUOUS_WRITE",
        "RUNTIME_VALIDATION:RATE_LIMITED",
        "RUNTIME_VALIDATION:UNAVAILABLE",
        "RUNTIME_VALIDATION:TIMEOUT",
    }
)


def classify_document_failure(code: str | None) -> DocumentFailureCategory:
    normalized = (code or "").strip().upper()
    if normalized in _UNREADABLE_FAILURES:
        return "DOCUMENT_UNREADABLE"
    if normalized in _UNAVAILABLE_FAILURES:
        return "PROCESSING_UNAVAILABLE"
    return "PROCESSING_FAILED"


def _status_message(
    status: DocumentProductStatus,
    failure_category: DocumentFailureCategory | None,
    technical_code: str | None,
) -> str:
    if status == "PROCESSING":
        return "正在整理文件，完成後即可提問。"
    if status == "READY":
        return "文件已準備完成，可以開始詢問。"
    if (
        failure_category == "DOCUMENT_UNREADABLE"
        and (technical_code or "").strip().upper() == "NORMALIZER:EMPTY_EVIDENCE"
    ):
        return (
            "文件處理失敗：檔案沒有可讀文字。若是掃描 PDF，請改用可選取文字的檔案，"
            "或請管理員確認是否支援 OCR。"
        )
    if failure_category == "DOCUMENT_UNREADABLE":
        return "文件處理失敗：目前無法讀取此檔案，請更換文件或查看進階資訊。"
    if failure_category == "PROCESSING_UNAVAILABLE":
        return "文件處理失敗：處理服務暫時無法使用，請稍後重試或聯絡管理員。"
    return "文件處理失敗，請稍後重試或查看進階資訊。"


class DocumentStatusService:
    @staticmethod
    def get(
        db: Session,
        *,
        context: AIBoxIdentityContext,
        knowledge_base_id: UUID,
        document_id: UUID,
        document_version_id: UUID,
    ) -> DocumentStatusResult:
        try:
            target = db.execute(
                select(Document, DocumentVersion)
                .join(
                    DocumentVersion,
                    and_(
                        DocumentVersion.document_id == Document.document_id,
                        DocumentVersion.document_version_id
                        == document_version_id,
                    ),
                )
                .join(
                    KnowledgeBase,
                    and_(
                        KnowledgeBase.tenant_id == Document.tenant_id,
                        KnowledgeBase.knowledge_base_id
                        == Document.knowledge_base_id,
                    ),
                )
                .where(
                    Document.tenant_id == context.tenant.tenant_id,
                    Document.knowledge_base_id == knowledge_base_id,
                    Document.document_id == document_id,
                    Document.lifecycle_status == "ACTIVE",
                    KnowledgeBase.status == "ACTIVE",
                )
            ).one_or_none()
        except Exception:
            db.rollback()
            raise DocumentStatusUnavailable from None

        if target is None:
            db.rollback()
            raise DocumentVersionNotFound
        document, version = target

        try:
            allowed = KnowledgePermissionScopeService.can_read_document(
                db,
                context=context,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
            )
        except Exception:
            db.rollback()
            raise DocumentStatusUnavailable from None
        if not allowed:
            db.add(
                Event(
                    event_type="permission.denied",
                    tenant_id=context.tenant.tenant_id,
                    actor_type="USER",
                    actor_id=context.user.user_id,
                    source="gateway.document_status",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="document",
                    resource_id=str(document.document_id),
                    payload={
                        "knowledge_base_id": str(knowledge_base_id),
                        "document_version_id": str(document_version_id),
                        "requested_scope": "KNOWLEDGE_READ_STATUS",
                        "policy": "KNOWLEDGE_ACL",
                        "channel": "WEB_API",
                        "result": "DENIED",
                    },
                )
            )
            try:
                db.commit()
            except Exception:
                db.rollback()
                raise DocumentStatusUnavailable from None
            raise DocumentVersionAccessDenied

        try:
            last_error = db.scalar(
                select(KnowledgeRuntimeMapping.last_error)
                .where(
                    KnowledgeRuntimeMapping.tenant_id
                    == context.tenant.tenant_id,
                    KnowledgeRuntimeMapping.knowledge_base_id
                    == knowledge_base_id,
                    KnowledgeRuntimeMapping.document_id == document_id,
                    KnowledgeRuntimeMapping.document_version_id
                    == document_version_id,
                    KnowledgeRuntimeMapping.status == "FAILED",
                )
                .order_by(
                    KnowledgeRuntimeMapping.updated_at.desc(),
                    KnowledgeRuntimeMapping.created_at.desc(),
                    KnowledgeRuntimeMapping.mapping_id.desc(),
                )
                .limit(1)
            )
            stored_status = version.readiness_status
            exact_active = (
                document.active_document_version_id == version.document_version_id
            )
            if stored_status == "READY" and exact_active:
                product_status: DocumentProductStatus = "READY"
                failure_category = None
                is_active = True
            elif stored_status == "PROCESSING":
                product_status = "PROCESSING"
                failure_category = None
                is_active = False
            elif stored_status == "FAILED":
                product_status = "FAILED"
                failure_category = classify_document_failure(last_error)
                is_active = False
            else:
                product_status = "FAILED"
                failure_category = "PROCESSING_FAILED"
                is_active = False
            result = DocumentStatusResult(
                document_id=document.document_id,
                document_version_id=version.document_version_id,
                version_number=version.version_number,
                title=document.title,
                status=product_status,
                is_active=is_active,
                created_at=version.created_at,
                active_from=version.active_from,
                failure_category=failure_category,
                message=_status_message(product_status, failure_category, last_error),
            )
            db.rollback()
            return result
        except Exception:
            db.rollback()
            raise DocumentStatusUnavailable from None
