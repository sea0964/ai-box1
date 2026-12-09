from __future__ import annotations

import os
from datetime import datetime, timezone
from uuid import UUID

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")

from app.answer_contract import (
    AnswerCitation,
    AnswerStatus,
    RequestLocalAnswerResult,
)
from app.auth import ExternalIdentity
from app.context_services import AIBoxIdentityContext
from app.conversation_persistence import (
    ConversationPersistenceError,
    ConversationPersistenceErrorCode,
    ConversationPersistenceService,
)
from app.evidence_normalizer import PdfLocator
from app.models import (
    Conversation,
    Document,
    DocumentVersion,
    Event,
    KnowledgeBase,
    KnowledgeSource,
    Message,
    MessageCitation,
    Tenant,
    TenantMembership,
    User,
)


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


def seed_domain(session: Session) -> dict[str, object]:
    tenant_a = Tenant(name="Tenant A", status="ACTIVE")
    tenant_b = Tenant(name="Tenant B", status="ACTIVE")
    user_a = User(primary_display_name="User A", status="ACTIVE")
    user_other = User(primary_display_name="User Other", status="ACTIVE")
    user_b = User(primary_display_name="User B", status="ACTIVE")
    session.add_all([tenant_a, tenant_b, user_a, user_other, user_b])
    session.flush()
    membership_a = TenantMembership(
        tenant_id=tenant_a.tenant_id,
        user_id=user_a.user_id,
        membership_status="ACTIVE",
    )
    membership_other = TenantMembership(
        tenant_id=tenant_a.tenant_id,
        user_id=user_other.user_id,
        membership_status="ACTIVE",
    )
    membership_b = TenantMembership(
        tenant_id=tenant_b.tenant_id,
        user_id=user_b.user_id,
        membership_status="ACTIVE",
    )
    base_a = KnowledgeBase(
        tenant_id=tenant_a.tenant_id,
        name="Knowledge A",
        status="ACTIVE",
    )
    session.add_all([membership_a, membership_other, membership_b, base_a])
    session.flush()
    source_a = KnowledgeSource(
        tenant_id=tenant_a.tenant_id,
        knowledge_base_id=base_a.knowledge_base_id,
        source_type="MANUAL_UPLOAD",
        source_name="產品手冊",
        freshness_status="CURRENT",
    )
    session.add(source_a)
    session.flush()
    document_a = Document(
        tenant_id=tenant_a.tenant_id,
        knowledge_base_id=base_a.knowledge_base_id,
        source_id=source_a.source_id,
        title="保固手冊.pdf",
        created_by_membership_id=membership_a.membership_id,
        lifecycle_status="ACTIVE",
    )
    session.add(document_a)
    session.flush()
    version_a = DocumentVersion(
        document_id=document_a.document_id,
        version_number=1,
        source_version="v1",
        readiness_status="READY",
        active_from=datetime.now(timezone.utc),
    )
    session.add(version_a)
    session.flush()
    document_a.active_document_version_id = version_a.document_version_id
    session.commit()
    return locals()


def identity_context(
    data: dict[str, object], *, other: bool = False
) -> AIBoxIdentityContext:
    membership = data["membership_other"] if other else data["membership_a"]
    user = data["user_other"] if other else data["user_a"]
    return AIBoxIdentityContext(
        external_identity=ExternalIdentity(
            provider="KEYCLOAK",
            issuer="https://identity.example.test/realms/aibox",
            subject="other" if other else "owner",
            username="other" if other else "owner",
            email=None,
            assurance="STANDARD",
        ),
        user=user,
        membership=membership,
        tenant=data["tenant_a"],
        roles=[],
    )


def successful_answer(data: dict[str, object]) -> RequestLocalAnswerResult:
    sync_timestamp = datetime(2026, 9, 4, 1, 2, 3, tzinfo=timezone.utc)
    return RequestLocalAnswerResult(
        status=AnswerStatus.ANSWERED,
        content="保固期限為三年。",
        citations=(
            AnswerCitation(
                label="E1",
                document_id=data["document_a"].document_id,
                document_version_id=data["version_a"].document_version_id,
                source_id=data["source_a"].source_id,
                document_title="保固手冊.pdf",
                source_name="產品手冊",
                source_version="v1",
                freshness_status="CURRENT",
                last_successful_sync_at=sync_timestamp,
                locator=PdfLocator(page=12),
            ),
        ),
    )


def create_owned_conversation(
    session: Session,
    data: dict[str, object],
    *,
    status: str = "ACTIVE",
) -> Conversation:
    conversation = Conversation(
        tenant_id=data["tenant_a"].tenant_id,
        owner_membership_id=data["membership_a"].membership_id,
        origin_channel="WEB",
        visibility="OWNER_ONLY",
        status=status,
    )
    session.add(conversation)
    session.commit()
    return conversation


def test_begin_turn_creates_owner_conversation_and_adjacent_placeholder_pair() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        turn = ConversationPersistenceService.begin_turn(
            session,
            context=identity_context(data),
            conversation_id=None,
            question="保固多久？",
        )
        assert session.in_transaction() is False

        conversation = session.get(Conversation, turn.conversation_id)
        messages = session.scalars(
            select(Message)
            .where(Message.conversation_id == turn.conversation_id)
            .order_by(Message.ordinal)
        ).all()

        assert conversation is not None
        assert conversation.owner_membership_id == data["membership_a"].membership_id
        assert conversation.origin_channel == "WEB"
        assert [(row.ordinal, row.role, row.answer_status) for row in messages] == [
            (1, "USER", None),
            (2, "ASSISTANT", "UNANSWERED"),
        ]
        assert messages[0].content == "保固多久？"
        assert messages[0].membership_id == data["membership_a"].membership_id
        assert messages[1].content == "回答處理中。"
        assert messages[1].membership_id is None
        assert messages[0].trace_id == messages[1].trace_id == turn.trace_id
        session.rollback()


def test_begin_turn_appends_next_adjacent_pair_to_existing_owner_conversation() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        conversation = create_owned_conversation(session, data)
        first = ConversationPersistenceService.begin_turn(
            session,
            context=identity_context(data),
            conversation_id=conversation.conversation_id,
            question="第一題",
        )
        second = ConversationPersistenceService.begin_turn(
            session,
            context=identity_context(data),
            conversation_id=conversation.conversation_id,
            question="第二題",
        )

        assert (first.user_ordinal, first.assistant_ordinal) == (1, 2)
        assert (second.user_ordinal, second.assistant_ordinal) == (3, 4)


@pytest.mark.parametrize("case", ["other_owner", "cross_tenant", "archived"])
def test_begin_turn_hides_unappendable_conversation(case: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        conversation = create_owned_conversation(
            session,
            data,
            status="ARCHIVED" if case == "archived" else "ACTIVE",
        )
        context = identity_context(data, other=case == "other_owner")
        if case == "cross_tenant":
            context = AIBoxIdentityContext(
                external_identity=context.external_identity,
                user=data["user_b"],
                membership=data["membership_b"],
                tenant=data["tenant_b"],
                roles=[],
            )

        with pytest.raises(ConversationPersistenceError) as exc_info:
            ConversationPersistenceService.begin_turn(
                session,
                context=context,
                conversation_id=conversation.conversation_id,
                question="不可加入",
            )

        assert exc_info.value.code is ConversationPersistenceErrorCode.NOT_FOUND


def test_finalize_turn_updates_exact_placeholder_and_persists_safe_citation() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        context = identity_context(data)
        turn = ConversationPersistenceService.begin_turn(
            session,
            context=context,
            conversation_id=None,
            question="保固多久？",
        )

        persisted = ConversationPersistenceService.finalize_turn(
            session,
            context=context,
            turn=turn,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            answer=successful_answer(data),
        )

        assistant = session.get(Message, turn.assistant_message_id)
        citation = session.scalar(
            select(MessageCitation).where(
                MessageCitation.message_id == turn.assistant_message_id
            )
        )
        assert assistant is not None
        assert assistant.answer_status == "ANSWERED"
        assert assistant.content == "保固期限為三年。"
        assert assistant.runtime_metadata_json == {}
        assert citation is not None
        assert citation.locator_json == {"kind": "pdf", "page": 12}
        assert citation.display_snapshot_json == {
            "document_title": "保固手冊.pdf",
            "source_name": "產品手冊",
            "document_version_number": 1,
        }
        assert citation.source_snapshot_json == {
            "source_version": "v1",
            "freshness_status": "CURRENT",
            "last_successful_sync_at": "2026-09-04T01:02:03Z",
        }
        assert persisted.message.message_id == assistant.message_id
        assert persisted.citations[0].citation_id == citation.citation_id
        serialized = str(persisted)
        for forbidden in (
            "runtime_mapping",
            "runtime_segment",
            "evidence_context",
            "content_hash",
            "workflow_run",
        ):
            assert forbidden not in serialized

        with pytest.raises(ConversationPersistenceError) as exc_info:
            ConversationPersistenceService.finalize_turn(
                session,
                context=context,
                turn=turn,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                answer=successful_answer(data),
            )
        assert exc_info.value.code is ConversationPersistenceErrorCode.INVALID_STATE


def test_history_keeps_each_cited_product_version_after_update_and_delete() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        context = identity_context(data)
        first_turn = ConversationPersistenceService.begin_turn(
            session,
            context=context,
            conversation_id=None,
            question="舊版保固多久？",
        )
        ConversationPersistenceService.finalize_turn(
            session,
            context=context,
            turn=first_turn,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            answer=successful_answer(data),
        )

        second_version = DocumentVersion(
            document_id=data["document_a"].document_id,
            version_number=2,
            source_version="v2",
            readiness_status="READY",
            active_from=datetime.now(timezone.utc),
        )
        session.add(second_version)
        session.flush()
        data["document_a"].active_document_version_id = (
            second_version.document_version_id
        )
        session.commit()

        second_turn = ConversationPersistenceService.begin_turn(
            session,
            context=context,
            conversation_id=first_turn.conversation_id,
            question="新版保固多久？",
        )
        first_answer = successful_answer(data)
        second_answer = first_answer.model_copy(update={
            "citations": (first_answer.citations[0].model_copy(update={
                "document_version_id": second_version.document_version_id,
                "source_version": "v2",
            }),),
        })
        ConversationPersistenceService.finalize_turn(
            session,
            context=context,
            turn=second_turn,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            answer=second_answer,
        )

        data["document_a"].lifecycle_status = "DELETED"
        data["document_a"].active_document_version_id = None
        session.commit()
        history = ConversationPersistenceService.read_messages(
            session,
            context=context,
            conversation_id=first_turn.conversation_id,
            after_ordinal=0,
            limit=50,
        )
        historical_citations = [
            message.citations[0]
            for message in history.messages
            if message.role == "ASSISTANT"
        ]
        assert [citation.document_version_id for citation in historical_citations] == [
            data["version_a"].document_version_id,
            second_version.document_version_id,
        ]
        assert [
            citation.display_snapshot["document_version_number"]
            for citation in historical_citations
        ] == [1, 2]
        assert [
            citation.display_snapshot["document_title"]
            for citation in historical_citations
        ] == [
            "保固手冊.pdf",
            "保固手冊.pdf",
        ]


def test_finalize_rejects_a_version_from_another_document() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        other_document = Document(
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            source_id=data["source_a"].source_id,
            title="另一份手冊.pdf",
            created_by_membership_id=data["membership_a"].membership_id,
            lifecycle_status="ACTIVE",
        )
        session.add(other_document)
        session.flush()
        other_version = DocumentVersion(
            document_id=other_document.document_id,
            version_number=7,
            readiness_status="READY",
        )
        session.add(other_version)
        session.commit()

        context = identity_context(data)
        turn = ConversationPersistenceService.begin_turn(
            session,
            context=context,
            conversation_id=None,
            question="保固多久？",
        )
        original_answer = successful_answer(data)
        wrong_answer = original_answer.model_copy(update={
            "citations": (original_answer.citations[0].model_copy(update={
                "document_version_id": other_version.document_version_id,
            }),),
        })
        with pytest.raises(ConversationPersistenceError) as exc_info:
            ConversationPersistenceService.finalize_turn(
                session,
                context=context,
                turn=turn,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                answer=wrong_answer,
            )
        assert exc_info.value.code is ConversationPersistenceErrorCode.INVALID_STATE
        assistant = session.get(Message, turn.assistant_message_id)
        assert assistant is not None
        assert assistant.answer_status == "UNANSWERED"
        assert session.scalars(
            select(MessageCitation).where(
                MessageCitation.message_id == turn.assistant_message_id
            )
        ).all() == []


def test_denied_finalize_records_bounded_permission_event_in_same_trace() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        context = identity_context(data)
        turn = ConversationPersistenceService.begin_turn(
            session,
            context=context,
            conversation_id=None,
            question="秘密薪資是多少？",
        )
        denied = RequestLocalAnswerResult(
            status=AnswerStatus.DENIED,
            content="你沒有權限存取此知識庫。",
        )

        ConversationPersistenceService.finalize_turn(
            session,
            context=context,
            turn=turn,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            answer=denied,
        )

        event = session.scalar(
            select(Event).where(Event.event_type == "permission.denied")
        )
        assert event is not None
        assert event.tenant_id == data["tenant_a"].tenant_id
        assert event.actor_id == data["user_a"].user_id
        assert event.trace_id == turn.trace_id
        assert event.resource_type == "knowledge_base"
        assert event.resource_id == str(data["base_a"].knowledge_base_id)
        assert event.payload == {
            "knowledge_base_id": str(data["base_a"].knowledge_base_id),
            "requested_scope": "KNOWLEDGE_QUERY",
            "policy": "KNOWLEDGE_ACL",
            "channel": "WEB_API",
            "result": "DENIED",
        }
        serialized = str(event.payload)
        assert "秘密薪資" not in serialized
        assert "runtime" not in serialized.lower()


def test_line_turn_persists_line_channel_and_denied_audit_attribution() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        context = identity_context(data)
        turn = ConversationPersistenceService.begin_turn(
            session,
            context=context,
            conversation_id=None,
            question="秘密薪資是多少？",
            channel="LINE",
        )
        ConversationPersistenceService.finalize_turn(
            session,
            context=context,
            turn=turn,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            answer=RequestLocalAnswerResult(
                status=AnswerStatus.DENIED,
                content="你沒有權限存取此知識庫。",
            ),
        )

        conversation = session.get(Conversation, turn.conversation_id)
        messages = session.scalars(
            select(Message)
            .where(Message.conversation_id == turn.conversation_id)
            .order_by(Message.ordinal)
        ).all()
        event = session.scalar(
            select(Event).where(Event.event_type == "permission.denied")
        )
        assert conversation is not None
        assert conversation.origin_channel == "LINE"
        assert [message.channel for message in messages] == ["LINE", "LINE"]
        assert event is not None
        assert event.payload["channel"] == "LINE"


def test_conversation_channel_cannot_be_cross_appended() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        context = identity_context(data)
        web = ConversationPersistenceService.begin_turn(
            session,
            context=context,
            conversation_id=None,
            question="Web 問題",
        )

        with pytest.raises(ConversationPersistenceError) as exc_info:
            ConversationPersistenceService.begin_turn(
                session,
                context=context,
                conversation_id=web.conversation_id,
                question="LINE 問題",
                channel="LINE",
            )

        assert exc_info.value.code is ConversationPersistenceErrorCode.NOT_FOUND


def test_owner_history_is_bounded_ordered_and_includes_product_snapshots() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        context = identity_context(data)
        turn = ConversationPersistenceService.begin_turn(
            session,
            context=context,
            conversation_id=None,
            question="保固多久？",
        )
        ConversationPersistenceService.finalize_turn(
            session,
            context=context,
            turn=turn,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            answer=successful_answer(data),
        )

        page = ConversationPersistenceService.read_messages(
            session,
            context=context,
            conversation_id=turn.conversation_id,
            after_ordinal=1,
            limit=1,
        )

        assert page.conversation_id == turn.conversation_id
        assert page.has_more is False
        assert [message.ordinal for message in page.messages] == [2]
        assert page.messages[0].answer_status is AnswerStatus.ANSWERED
        assert page.messages[0].runtime_metadata_json is None
        assert page.messages[0].citations[0].locator == {
            "kind": "pdf",
            "page": 12,
        }

        with pytest.raises(ConversationPersistenceError) as exc_info:
            ConversationPersistenceService.read_messages(
                session,
                context=identity_context(data, other=True),
                conversation_id=turn.conversation_id,
                after_ordinal=0,
                limit=50,
            )
        assert exc_info.value.code is ConversationPersistenceErrorCode.NOT_FOUND


def test_history_allows_archived_owner_but_rechecks_active_membership() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        context = identity_context(data)
        turn = ConversationPersistenceService.begin_turn(
            session,
            context=context,
            conversation_id=None,
            question="保固多久？",
        )
        conversation = session.get(Conversation, turn.conversation_id)
        assert conversation is not None
        conversation.status = "ARCHIVED"
        session.commit()

        page = ConversationPersistenceService.read_messages(
            session,
            context=context,
            conversation_id=turn.conversation_id,
            after_ordinal=0,
            limit=50,
        )
        assert [message.answer_status for message in page.messages] == [
            None,
            AnswerStatus.UNANSWERED,
        ]

        membership = session.get(
            TenantMembership,
            data["membership_a"].membership_id,
        )
        assert membership is not None
        membership.membership_status = "DISABLED"
        session.commit()
        with pytest.raises(ConversationPersistenceError) as exc_info:
            ConversationPersistenceService.read_messages(
                session,
                context=context,
                conversation_id=turn.conversation_id,
                after_ordinal=0,
                limit=50,
            )
        assert exc_info.value.code is ConversationPersistenceErrorCode.NOT_FOUND


@pytest.mark.parametrize("corruption", ["content", "snapshot", "citation_count"])
def test_history_fails_closed_on_unbounded_persisted_state(corruption: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        context = identity_context(data)
        turn = ConversationPersistenceService.begin_turn(
            session,
            context=context,
            conversation_id=None,
            question="保固多久？",
        )
        ConversationPersistenceService.finalize_turn(
            session,
            context=context,
            turn=turn,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            answer=successful_answer(data),
        )
        assistant = session.get(Message, turn.assistant_message_id)
        citation = session.scalar(
            select(MessageCitation).where(
                MessageCitation.message_id == turn.assistant_message_id
            )
        )
        assert assistant is not None
        assert citation is not None
        if corruption == "content":
            assistant.content = "x" * 20_001
        elif corruption == "snapshot":
            citation.display_snapshot_json = {"document_title": "x" * 9_000}
        else:
            for ordinal in range(2, 22):
                session.add(
                    MessageCitation(
                        tenant_id=citation.tenant_id,
                        message_id=citation.message_id,
                        message_role="ASSISTANT",
                        ordinal=ordinal,
                        document_id=citation.document_id,
                        document_version_id=citation.document_version_id,
                        source_id=citation.source_id,
                        locator_json=citation.locator_json,
                        display_snapshot_json=citation.display_snapshot_json,
                        source_snapshot_json=citation.source_snapshot_json,
                    )
                )
        session.commit()

        with pytest.raises(ConversationPersistenceError) as exc_info:
            ConversationPersistenceService.read_messages(
                session,
                context=context,
                conversation_id=turn.conversation_id,
                after_ordinal=0,
                limit=50,
            )
        assert exc_info.value.code is ConversationPersistenceErrorCode.INVALID_STATE


@pytest.mark.parametrize(
    ("after_ordinal", "limit"),
    [(-1, 50), (0, 0), (0, 101), (True, 50)],
)
def test_history_rejects_unbounded_pagination(
    after_ordinal: int,
    limit: int,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        with pytest.raises(ConversationPersistenceError) as exc_info:
            ConversationPersistenceService.read_messages(
                session,
                context=identity_context(data),
                conversation_id=UUID(int=1),
                after_ordinal=after_ordinal,
                limit=limit,
            )
        assert exc_info.value.code is ConversationPersistenceErrorCode.INVALID_REQUEST
