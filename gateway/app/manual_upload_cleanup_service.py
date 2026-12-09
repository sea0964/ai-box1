from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.background_jobs import BackgroundJobDispatcher, DocumentCleanupJobPayload
from app.context_services import AIBoxIdentityContext
from app.models import Document, Event, Tenant, TenantMembership, UploadedFile, User


class DocumentCleanupNotFound(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Document is unavailable for cleanup.")


class DocumentRetentionActive(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Document retention is active.")


class DocumentCleanupUnavailable(RuntimeError):
    def __init__(self, _detail: object | None = None) -> None:
        super().__init__("Document cleanup service is unavailable.")


class DocumentCleanupReauthenticationRequired(RuntimeError):
    def __init__(self, intent_id: UUID) -> None:
        self.intent_id = intent_id
        super().__init__("Document cleanup requires reauthentication.")


@dataclass(frozen=True)
class DocumentCleanupResult:
    document_id: UUID
    status: Literal["DELETING", "DELETED"]
    trace_id: str | None = field(default=None, compare=False)


def _stored_request_trace(db: Session, *, context: AIBoxIdentityContext, document: Document) -> str | None:
    value = db.scalar(select(Event.trace_id).where(
        Event.tenant_id == context.tenant.tenant_id,
        Event.actor_type == "USER", Event.actor_id == context.user.user_id,
        Event.event_type == "document.cleanup_requested",
        Event.source == "gateway.manual_upload_cleanup",
        Event.resource_type == "document", Event.resource_id == str(document.document_id),
    ).order_by(Event.occurred_at.desc(), Event.event_id.desc()).limit(1))
    try:
        return str(UUID(value)) if value else None
    except (ValueError, TypeError, AttributeError):
        return None


def _active_context_exists(db: Session, context: AIBoxIdentityContext) -> bool:
    return (
        db.execute(
            select(TenantMembership.membership_id)
            .join(
                Tenant,
                Tenant.tenant_id == TenantMembership.tenant_id,
            )
            .join(
                User,
                User.user_id == TenantMembership.user_id,
            )
            .where(
                Tenant.tenant_id == context.tenant.tenant_id,
                Tenant.status == "ACTIVE",
                User.user_id == context.user.user_id,
                User.status == "ACTIVE",
                TenantMembership.tenant_id == context.tenant.tenant_id,
                TenantMembership.membership_id
                == context.membership.membership_id,
                TenantMembership.user_id == context.user.user_id,
                TenantMembership.membership_status == "ACTIVE",
            )
        ).scalar_one_or_none()
        is not None
    )


def _record_creator_denial(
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
            source="gateway.manual_upload_cleanup",
            severity="INFO",
            sensitivity="STANDARD",
            resource_type="document",
            resource_id=str(document.document_id),
            payload={
                "knowledge_base_id": str(document.knowledge_base_id),
                "requested_scope": "KNOWLEDGE_DELETE_OWN",
                "policy": "DOCUMENT_CREATOR",
                "channel": "WEB_API",
                "result": "DENIED",
            },
        )
    )


def _require_reauthentication(
    db: Session, *, context: AIBoxIdentityContext, document: Document,
    supplied_intent: str | None,
) -> tuple[UUID, bool]:
    """Lock resource-bound proof; cleanup_requested consumes it in the caller's transaction."""
    try:
        intent_id = UUID(supplied_intent) if supplied_intent else None
    except (ValueError, TypeError, AttributeError):
        intent_id = None
    expected_payload = {
        "operation": "document_cleanup", "result": "DENIED",
        "safe_reason_code": "REAUTHENTICATION_REQUIRED",
        "membership_id": str(context.membership.membership_id),
        "knowledge_base_id": str(document.knowledge_base_id),
        "document_id": str(document.document_id),
    }
    intent = None
    if intent_id is not None:
        intent = db.scalar(select(Event).where(
            Event.event_id == intent_id,
            Event.tenant_id == context.tenant.tenant_id,
            Event.actor_type == "USER", Event.actor_id == context.user.user_id,
            Event.event_type == "document.cleanup_denied",
            Event.source == "gateway.manual_upload_cleanup",
            Event.resource_type == "document",
            Event.resource_id == str(document.document_id),
        ).with_for_update())
    bound = (
        intent is not None and intent.event_id == intent_id
        and intent.tenant_id == context.tenant.tenant_id
        and intent.actor_type == "USER" and intent.actor_id == context.user.user_id
        and intent.event_type == "document.cleanup_denied"
        and intent.source == "gateway.manual_upload_cleanup"
        and intent.resource_type == "document"
        and intent.resource_id == str(document.document_id)
        and intent.payload == expected_payload
    )
    if bound:
        consumed = db.scalar(select(Event.event_id).where(
            Event.tenant_id == context.tenant.tenant_id,
            Event.actor_type == "USER", Event.actor_id == context.user.user_id,
            Event.event_type == "document.cleanup_requested",
            Event.source == "gateway.manual_upload_cleanup",
            Event.resource_type == "document",
            Event.resource_id == str(document.document_id),
            Event.payload["reauth_intent_id"].as_string() == str(intent.event_id),
        ).limit(1))
        if consumed is not None:
            if document.lifecycle_status == "ACTIVE":
                db.rollback()
                raise DocumentCleanupUnavailable
            return intent.event_id, True
        external = getattr(context, "external_identity", None)
        auth_time = getattr(external, "auth_time", None)
        issued_at = getattr(external, "issued_at", None)
        if (
            type(auth_time) is int and type(issued_at) is int
            and 0 <= auth_time <= issued_at
            and isinstance(intent.occurred_at, datetime)
            and intent.occurred_at.tzinfo is not None
            and auth_time > intent.occurred_at.timestamp()
        ):
            return intent.event_id, False
    challenge_id = uuid4()
    challenge = Event(
        event_id=challenge_id, trace_id=str(challenge_id), occurred_at=datetime.now(timezone.utc),
        event_type="document.cleanup_denied", tenant_id=context.tenant.tenant_id,
        actor_type="USER", actor_id=context.user.user_id,
        source="gateway.manual_upload_cleanup", severity="INFO", sensitivity="STANDARD",
        resource_type="document", resource_id=str(document.document_id),
        payload=expected_payload,
    )
    db.add(challenge)
    db.commit()
    raise DocumentCleanupReauthenticationRequired(challenge.event_id)


class ManualUploadCleanupService:
    @staticmethod
    def request(
        db: Session,
        *,
        context: AIBoxIdentityContext,
        knowledge_base_id: UUID,
        document_id: UUID,
        dispatcher: BackgroundJobDispatcher,
        reauth_intent_id: str | None = None,
    ) -> DocumentCleanupResult:
        try:
            if not _active_context_exists(db, context):
                db.rollback()
                raise DocumentCleanupNotFound

            document = db.scalar(
                select(Document)
                .join(
                    UploadedFile,
                    and_(
                        UploadedFile.tenant_id == Document.tenant_id,
                        UploadedFile.document_id == Document.document_id,
                    ),
                )
                .where(
                    Document.tenant_id == context.tenant.tenant_id,
                    Document.knowledge_base_id == knowledge_base_id,
                    Document.document_id == document_id,
                    Document.source_id.is_(None),
                )
                .limit(1)
                .with_for_update(of=Document)
            )
            if document is None:
                db.rollback()
                raise DocumentCleanupNotFound

            if (
                document.created_by_membership_id
                != context.membership.membership_id
            ):
                _record_creator_denial(db, context=context, document=document)
                try:
                    db.commit()
                except Exception:
                    db.rollback()
                    raise DocumentCleanupUnavailable from None
                raise DocumentCleanupNotFound

            if document.lifecycle_status == "DELETED":
                result = DocumentCleanupResult(
                    document_id=document.document_id,
                    status="DELETED",
                    trace_id=_stored_request_trace(db, context=context, document=document),
                )
                db.rollback()
                return result

            uploaded_files = list(
                db.scalars(
                    select(UploadedFile)
                    .where(
                        UploadedFile.tenant_id == context.tenant.tenant_id,
                        UploadedFile.document_id == document.document_id,
                    )
                    .with_for_update()
                )
            )
            now = datetime.now(timezone.utc)
            if any(
                uploaded.retention_until is not None
                and uploaded.retention_until > now
                for uploaded in uploaded_files
            ):
                db.rollback()
                raise DocumentRetentionActive

            first_request = document.lifecycle_status == "ACTIVE"
            validated_intent = None
            if first_request or reauth_intent_id is not None:
                validated_intent, consumed = _require_reauthentication(
                    db, context=context, document=document,
                    supplied_intent=reauth_intent_id,
                )
                if consumed:
                    result = DocumentCleanupResult(
                        document_id=document.document_id, status="DELETING",
                        trace_id=str(validated_intent),
                    )
                    db.rollback()
                    return result
            if first_request:
                document.lifecycle_status = "DELETING"
                db.add(
                    Event(
                        event_type="document.cleanup_requested",
                        trace_id=str(validated_intent),
                        tenant_id=context.tenant.tenant_id,
                        actor_type="USER",
                        actor_id=context.user.user_id,
                        source="gateway.manual_upload_cleanup",
                        severity="INFO",
                        sensitivity="STANDARD",
                        resource_type="document",
                        resource_id=str(document.document_id),
                        payload={
                            "knowledge_base_id": str(knowledge_base_id),
                            "requested_by_membership_id": str(
                                context.membership.membership_id
                            ),
                            "status": "DELETING",
                            "reauth_intent_id": str(validated_intent),
                        },
                    )
                )
            document.active_document_version_id = None

            dispatcher.enqueue_document_cleanup(
                DocumentCleanupJobPayload(
                    tenant_id=context.tenant.tenant_id,
                    document_id=document.document_id,
                )
            )
            result = DocumentCleanupResult(
                document_id=document.document_id,
                status="DELETING",
                trace_id=(str(validated_intent) if validated_intent else
                          _stored_request_trace(db, context=context, document=document)),
            )
            db.commit()
            return result
        except (
            DocumentCleanupNotFound,
            DocumentRetentionActive,
            DocumentCleanupUnavailable,
            DocumentCleanupReauthenticationRequired,
        ):
            raise
        except Exception:
            db.rollback()
            raise DocumentCleanupUnavailable from None
