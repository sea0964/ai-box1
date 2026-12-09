from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.answer_contract import AnswerStatus, RequestLocalAnswerResult
from app.context_services import AIBoxIdentityContext
from app.models import (
    Conversation,
    Document,
    DocumentVersion,
    Event,
    Message,
    MessageCitation,
    Tenant,
    TenantMembership,
    User,
)

_PENDING_CONTENT = "回答處理中。"
_CITABLE_STATUSES = frozenset({AnswerStatus.ANSWERED, AnswerStatus.PARTIAL})
_TRUSTED_CHANNELS = frozenset({"WEB", "LINE"})


class ConversationPersistenceErrorCode(StrEnum):
    INVALID_REQUEST = "CONVERSATION_PERSISTENCE:INVALID_REQUEST"
    NOT_FOUND = "CONVERSATION_PERSISTENCE:NOT_FOUND"
    INVALID_STATE = "CONVERSATION_PERSISTENCE:INVALID_STATE"
    UNAVAILABLE = "CONVERSATION_PERSISTENCE:UNAVAILABLE"


_ERROR_MESSAGES = {
    ConversationPersistenceErrorCode.INVALID_REQUEST: "Conversation request is invalid.",
    ConversationPersistenceErrorCode.NOT_FOUND: "Conversation was not found.",
    ConversationPersistenceErrorCode.INVALID_STATE: "Conversation state is invalid.",
    ConversationPersistenceErrorCode.UNAVAILABLE: "Conversation persistence is unavailable.",
}


class ConversationPersistenceError(RuntimeError):
    def __init__(self, code: ConversationPersistenceErrorCode) -> None:
        self.code = code
        super().__init__(_ERROR_MESSAGES[code])


def _normalize_persisted_citation_labels(
    content: str,
    selected_labels: tuple[str, ...],
) -> str:
    if len(selected_labels) != len(set(selected_labels)):
        raise ConversationPersistenceError(ConversationPersistenceErrorCode.INVALID_STATE)
    display_labels = {
        label: f"[E{ordinal}]"
        for ordinal, label in enumerate(selected_labels, start=1)
    }

    def replace(match: re.Match[str]) -> str:
        original = match.group(0)[1:-1]
        try:
            return display_labels[original]
        except KeyError as exc:
            raise ConversationPersistenceError(
                ConversationPersistenceErrorCode.INVALID_STATE
            ) from exc

    return re.sub(r"\[E[0-9]+\]", replace, content)


@dataclass(frozen=True)
class ConversationTurn:
    conversation_id: uuid.UUID
    user_message_id: uuid.UUID
    assistant_message_id: uuid.UUID
    user_ordinal: int
    assistant_ordinal: int
    trace_id: str
    channel: str


@dataclass(frozen=True)
class PersistedCitation:
    citation_id: uuid.UUID
    ordinal: int
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    source_id: uuid.UUID | None
    locator: dict[str, object]
    display_snapshot: dict[str, object]
    source_snapshot: dict[str, object]


@dataclass(frozen=True)
class PersistedMessage:
    message_id: uuid.UUID
    ordinal: int
    role: str
    content: str
    answer_status: AnswerStatus | None
    trace_id: str
    created_at: datetime
    citations: tuple[PersistedCitation, ...]
    runtime_metadata_json: None = None


@dataclass(frozen=True)
class PersistedTurn:
    conversation_id: uuid.UUID
    message: PersistedMessage
    citations: tuple[PersistedCitation, ...]


@dataclass(frozen=True)
class ConversationMessagePage:
    conversation_id: uuid.UUID
    messages: tuple[PersistedMessage, ...]
    has_more: bool
    next_after_ordinal: int | None


@dataclass(frozen=True)
class _ContextIds:
    tenant_id: uuid.UUID
    user_id: uuid.UUID
    membership_id: uuid.UUID


def _context_ids(context: AIBoxIdentityContext) -> _ContextIds:
    try:
        tenant_id = context.tenant.tenant_id
        user_id = context.user.user_id
        membership_id = context.membership.membership_id
    except (AttributeError, TypeError):
        raise ConversationPersistenceError(
            ConversationPersistenceErrorCode.INVALID_REQUEST
        ) from None
    if not all(
        isinstance(value, uuid.UUID) for value in (tenant_id, user_id, membership_id)
    ):
        raise ConversationPersistenceError(
            ConversationPersistenceErrorCode.INVALID_REQUEST
        )
    return _ContextIds(
        tenant_id=tenant_id,
        user_id=user_id,
        membership_id=membership_id,
    )


def _validated_uuid(value: object) -> uuid.UUID:
    if not isinstance(value, uuid.UUID):
        raise ConversationPersistenceError(
            ConversationPersistenceErrorCode.INVALID_REQUEST
        )
    return value


def _validated_question(value: object) -> str:
    if not isinstance(value, str):
        raise ConversationPersistenceError(
            ConversationPersistenceErrorCode.INVALID_REQUEST
        )
    normalized = value.strip()
    if not normalized or len(normalized) > 250:
        raise ConversationPersistenceError(
            ConversationPersistenceErrorCode.INVALID_REQUEST
        )
    return normalized


def _validated_channel(value: object) -> str:
    if not isinstance(value, str) or value not in _TRUSTED_CHANNELS:
        raise ConversationPersistenceError(
            ConversationPersistenceErrorCode.INVALID_REQUEST
        )
    return value


def _active_membership_exists(db: Session, ids: _ContextIds) -> bool:
    membership_id = db.scalar(
        select(TenantMembership.membership_id)
        .join(Tenant, Tenant.tenant_id == TenantMembership.tenant_id)
        .join(User, User.user_id == TenantMembership.user_id)
        .where(
            Tenant.tenant_id == ids.tenant_id,
            Tenant.status == "ACTIVE",
            User.user_id == ids.user_id,
            User.status == "ACTIVE",
            TenantMembership.tenant_id == ids.tenant_id,
            TenantMembership.membership_id == ids.membership_id,
            TenantMembership.user_id == ids.user_id,
            TenantMembership.membership_status == "ACTIVE",
        )
        .limit(1)
        .with_for_update()
    )
    return membership_id == ids.membership_id


def _persisted_citation(row: MessageCitation) -> PersistedCitation:
    return PersistedCitation(
        citation_id=row.citation_id,
        ordinal=row.ordinal,
        document_id=row.document_id,
        document_version_id=row.document_version_id,
        source_id=row.source_id,
        locator=dict(row.locator_json),
        display_snapshot=dict(row.display_snapshot_json),
        source_snapshot=dict(row.source_snapshot_json),
    )


def _persisted_message(
    row: Message,
    citations: tuple[PersistedCitation, ...],
) -> PersistedMessage:
    return PersistedMessage(
        message_id=row.message_id,
        ordinal=row.ordinal,
        role=row.role,
        content=row.content,
        answer_status=(
            None if row.answer_status is None else AnswerStatus(row.answer_status)
        ),
        trace_id=row.trace_id,
        created_at=row.created_at,
        citations=citations,
    )


class ConversationPersistenceService:
    @staticmethod
    def begin_turn(
        db: Session,
        *,
        context: AIBoxIdentityContext,
        conversation_id: uuid.UUID | None,
        question: str,
        channel: str = "WEB",
    ) -> ConversationTurn:
        ids = _context_ids(context)
        normalized_question = _validated_question(question)
        normalized_channel = _validated_channel(channel)
        normalized_conversation_id = (
            None if conversation_id is None else _validated_uuid(conversation_id)
        )
        db.rollback()
        try:
            if not _active_membership_exists(db, ids):
                raise ConversationPersistenceError(
                    ConversationPersistenceErrorCode.NOT_FOUND
                )

            if normalized_conversation_id is None:
                conversation = Conversation(
                    tenant_id=ids.tenant_id,
                    owner_membership_id=ids.membership_id,
                    origin_channel=normalized_channel,
                    visibility="OWNER_ONLY",
                    status="ACTIVE",
                )
                db.add(conversation)
                db.flush()
            else:
                conversation = db.scalar(
                    select(Conversation)
                    .where(
                        Conversation.tenant_id == ids.tenant_id,
                        Conversation.conversation_id == normalized_conversation_id,
                        Conversation.owner_membership_id == ids.membership_id,
                        Conversation.origin_channel == normalized_channel,
                        Conversation.visibility == "OWNER_ONLY",
                        Conversation.status == "ACTIVE",
                    )
                    .with_for_update()
                )
                if conversation is None:
                    raise ConversationPersistenceError(
                        ConversationPersistenceErrorCode.NOT_FOUND
                    )

            last_ordinal = db.scalar(
                select(func.max(Message.ordinal)).where(
                    Message.tenant_id == ids.tenant_id,
                    Message.conversation_id == conversation.conversation_id,
                )
            )
            user_ordinal = int(last_ordinal or 0) + 1
            assistant_ordinal = user_ordinal + 1
            trace_id = uuid.uuid4().hex
            user_message = Message(
                tenant_id=ids.tenant_id,
                conversation_id=conversation.conversation_id,
                ordinal=user_ordinal,
                role="USER",
                membership_id=ids.membership_id,
                channel=normalized_channel,
                content=normalized_question,
                answer_status=None,
                trace_id=trace_id,
                runtime_metadata_json={},
            )
            assistant_message = Message(
                tenant_id=ids.tenant_id,
                conversation_id=conversation.conversation_id,
                ordinal=assistant_ordinal,
                role="ASSISTANT",
                membership_id=None,
                channel=normalized_channel,
                content=_PENDING_CONTENT,
                answer_status=AnswerStatus.UNANSWERED.value,
                trace_id=trace_id,
                runtime_metadata_json={},
            )
            conversation.updated_at = datetime.now(timezone.utc)
            db.add_all([user_message, assistant_message])
            db.flush()
            turn = ConversationTurn(
                conversation_id=conversation.conversation_id,
                user_message_id=user_message.message_id,
                assistant_message_id=assistant_message.message_id,
                user_ordinal=user_ordinal,
                assistant_ordinal=assistant_ordinal,
                trace_id=trace_id,
                channel=normalized_channel,
            )
            db.commit()
            return turn
        except ConversationPersistenceError:
            db.rollback()
            raise
        except Exception:  # noqa: BLE001 - database/session is a persistence boundary
            db.rollback()
            raise ConversationPersistenceError(
                ConversationPersistenceErrorCode.UNAVAILABLE
            ) from None

    @staticmethod
    def finalize_turn(
        db: Session,
        *,
        context: AIBoxIdentityContext,
        turn: ConversationTurn,
        knowledge_base_id: uuid.UUID,
        answer: RequestLocalAnswerResult,
    ) -> PersistedTurn:
        ids = _context_ids(context)
        normalized_knowledge_base_id = _validated_uuid(knowledge_base_id)
        if not isinstance(turn, ConversationTurn) or not isinstance(
            answer, RequestLocalAnswerResult
        ):
            raise ConversationPersistenceError(
                ConversationPersistenceErrorCode.INVALID_REQUEST
            )
        normalized_channel = _validated_channel(turn.channel)
        if answer.status is AnswerStatus.UNANSWERED:
            raise ConversationPersistenceError(
                ConversationPersistenceErrorCode.INVALID_REQUEST
            )
        if bool(answer.citations) != (answer.status in _CITABLE_STATUSES):
            raise ConversationPersistenceError(
                ConversationPersistenceErrorCode.INVALID_REQUEST
            )

        db.rollback()
        try:
            conversation = db.scalar(
                select(Conversation)
                .where(
                    Conversation.tenant_id == ids.tenant_id,
                    Conversation.conversation_id == turn.conversation_id,
                    Conversation.owner_membership_id == ids.membership_id,
                    Conversation.origin_channel == normalized_channel,
                    Conversation.visibility == "OWNER_ONLY",
                    Conversation.status.in_(("ACTIVE", "ARCHIVED")),
                )
                .with_for_update()
            )
            if conversation is None:
                raise ConversationPersistenceError(
                    ConversationPersistenceErrorCode.NOT_FOUND
                )

            assistant = db.scalar(
                select(Message)
                .where(
                    Message.tenant_id == ids.tenant_id,
                    Message.conversation_id == turn.conversation_id,
                    Message.message_id == turn.assistant_message_id,
                    Message.ordinal == turn.assistant_ordinal,
                    Message.role == "ASSISTANT",
                    Message.membership_id.is_(None),
                    Message.channel == normalized_channel,
                    Message.trace_id == turn.trace_id,
                )
                .with_for_update()
            )
            if assistant is None:
                raise ConversationPersistenceError(
                    ConversationPersistenceErrorCode.NOT_FOUND
                )
            if assistant.answer_status != AnswerStatus.UNANSWERED.value:
                raise ConversationPersistenceError(
                    ConversationPersistenceErrorCode.INVALID_STATE
                )
            existing_citation = db.scalar(
                select(MessageCitation.citation_id)
                .where(
                    MessageCitation.tenant_id == ids.tenant_id,
                    MessageCitation.message_id == assistant.message_id,
                )
                .limit(1)
            )
            if existing_citation is not None:
                raise ConversationPersistenceError(
                    ConversationPersistenceErrorCode.INVALID_STATE
                )

            assistant.content = _normalize_persisted_citation_labels(
                answer.content,
                tuple(citation.label for citation in answer.citations),
            )
            assistant.answer_status = answer.status.value
            assistant.runtime_metadata_json = {}
            citation_rows: list[MessageCitation] = []
            for ordinal, citation in enumerate(answer.citations, start=1):
                document_version_number = db.scalar(
                    select(DocumentVersion.version_number)
                    .join(Document, Document.document_id == DocumentVersion.document_id)
                    .where(
                        Document.tenant_id == ids.tenant_id,
                        Document.knowledge_base_id == normalized_knowledge_base_id,
                        Document.document_id == citation.document_id,
                        DocumentVersion.document_version_id
                        == citation.document_version_id,
                    )
                )
                if document_version_number is None:
                    raise ConversationPersistenceError(
                        ConversationPersistenceErrorCode.INVALID_STATE
                    )
                display_snapshot: dict[str, object] = {
                    "document_title": citation.document_title,
                    "document_version_number": document_version_number,
                }
                if citation.source_name is not None:
                    display_snapshot["source_name"] = citation.source_name
                source_snapshot: dict[str, object] = {}
                if citation.source_version is not None:
                    source_snapshot["source_version"] = citation.source_version
                if citation.freshness_status is not None:
                    source_snapshot["freshness_status"] = citation.freshness_status
                if citation.last_successful_sync_at is not None:
                    source_snapshot["last_successful_sync_at"] = (
                        citation.last_successful_sync_at.astimezone(timezone.utc)
                        .isoformat()
                        .replace("+00:00", "Z")
                    )
                row = MessageCitation(
                    tenant_id=ids.tenant_id,
                    message_id=assistant.message_id,
                    message_role="ASSISTANT",
                    ordinal=ordinal,
                    document_id=citation.document_id,
                    document_version_id=citation.document_version_id,
                    source_id=citation.source_id,
                    locator_json=citation.locator.model_dump(
                        mode="json",
                        exclude_none=True,
                    ),
                    display_snapshot_json=display_snapshot,
                    source_snapshot_json=source_snapshot,
                )
                citation_rows.append(row)
                db.add(row)

            if answer.status is AnswerStatus.DENIED:
                db.add(
                    Event(
                        event_type="permission.denied",
                        tenant_id=ids.tenant_id,
                        actor_type="USER",
                        actor_id=ids.user_id,
                        source="gateway.knowledge_query",
                        severity="INFO",
                        sensitivity="STANDARD",
                        trace_id=turn.trace_id,
                        resource_type="knowledge_base",
                        resource_id=str(normalized_knowledge_base_id),
                        payload={
                            "knowledge_base_id": str(normalized_knowledge_base_id),
                            "requested_scope": "KNOWLEDGE_QUERY",
                            "policy": "KNOWLEDGE_ACL",
                            "channel": (
                                "LINE" if normalized_channel == "LINE" else "WEB_API"
                            ),
                            "result": "DENIED",
                        },
                    )
                )
            conversation.updated_at = datetime.now(timezone.utc)
            db.flush()
            persisted_citations = tuple(
                _persisted_citation(row) for row in citation_rows
            )
            persisted_message = _persisted_message(
                assistant,
                persisted_citations,
            )
            result = PersistedTurn(
                conversation_id=conversation.conversation_id,
                message=persisted_message,
                citations=persisted_citations,
            )
            db.commit()
            return result
        except ConversationPersistenceError:
            db.rollback()
            raise
        except Exception:  # noqa: BLE001 - database/session is a persistence boundary
            db.rollback()
            raise ConversationPersistenceError(
                ConversationPersistenceErrorCode.UNAVAILABLE
            ) from None

    @staticmethod
    def read_messages(
        db: Session,
        *,
        context: AIBoxIdentityContext,
        conversation_id: uuid.UUID,
        after_ordinal: int,
        limit: int,
    ) -> ConversationMessagePage:
        ids = _context_ids(context)
        normalized_conversation_id = _validated_uuid(conversation_id)
        if (
            isinstance(after_ordinal, bool)
            or not isinstance(after_ordinal, int)
            or after_ordinal < 0
            or isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit < 1
            or limit > 100
        ):
            raise ConversationPersistenceError(
                ConversationPersistenceErrorCode.INVALID_REQUEST
            )

        db.rollback()
        try:
            if not _active_membership_exists(db, ids):
                raise ConversationPersistenceError(
                    ConversationPersistenceErrorCode.NOT_FOUND
                )
            conversation = db.scalar(
                select(Conversation).where(
                    Conversation.tenant_id == ids.tenant_id,
                    Conversation.conversation_id == normalized_conversation_id,
                    Conversation.owner_membership_id == ids.membership_id,
                    Conversation.visibility == "OWNER_ONLY",
                    Conversation.status.in_(("ACTIVE", "ARCHIVED")),
                )
            )
            if conversation is None:
                raise ConversationPersistenceError(
                    ConversationPersistenceErrorCode.NOT_FOUND
                )
            rows = tuple(
                db.scalars(
                    select(Message)
                    .where(
                        Message.tenant_id == ids.tenant_id,
                        Message.conversation_id == normalized_conversation_id,
                        Message.ordinal > after_ordinal,
                    )
                    .order_by(Message.ordinal, Message.message_id)
                    .limit(limit + 1)
                )
            )
            has_more = len(rows) > limit
            selected = rows[:limit]
            if any(
                not row.content.strip()
                or len(row.content) > 20_000
                or not row.trace_id.strip()
                or len(row.trace_id) > 128
                for row in selected
            ):
                raise ConversationPersistenceError(
                    ConversationPersistenceErrorCode.INVALID_STATE
                )
            message_ids = tuple(row.message_id for row in selected)
            citations = (
                tuple(
                    db.scalars(
                        select(MessageCitation)
                        .where(
                            MessageCitation.tenant_id == ids.tenant_id,
                            MessageCitation.message_id.in_(message_ids),
                        )
                        .order_by(
                            MessageCitation.message_id,
                            MessageCitation.ordinal,
                        )
                        .limit((limit * 20) + 1)
                    )
                )
                if message_ids
                else ()
            )
            if len(citations) > limit * 20:
                raise ConversationPersistenceError(
                    ConversationPersistenceErrorCode.INVALID_STATE
                )
            citations_by_message: dict[uuid.UUID, list[PersistedCitation]] = {}
            for citation in citations:
                serialized_snapshot = json.dumps(
                    {
                        "locator": citation.locator_json,
                        "display": citation.display_snapshot_json,
                        "source": citation.source_snapshot_json,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                bucket = citations_by_message.setdefault(citation.message_id, [])
                if len(bucket) >= 20 or len(serialized_snapshot) > 8_192:
                    raise ConversationPersistenceError(
                        ConversationPersistenceErrorCode.INVALID_STATE
                    )
                bucket.append(_persisted_citation(citation))
            messages = tuple(
                _persisted_message(
                    row,
                    tuple(citations_by_message.get(row.message_id, ())),
                )
                for row in selected
            )
            page = ConversationMessagePage(
                conversation_id=conversation.conversation_id,
                messages=messages,
                has_more=has_more,
                next_after_ordinal=(messages[-1].ordinal if messages else None),
            )
            db.rollback()
            return page
        except ConversationPersistenceError:
            db.rollback()
            raise
        except Exception:  # noqa: BLE001 - database/session is a persistence boundary
            db.rollback()
            raise ConversationPersistenceError(
                ConversationPersistenceErrorCode.UNAVAILABLE
            ) from None
