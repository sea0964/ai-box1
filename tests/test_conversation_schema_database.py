from __future__ import annotations

import os
from contextlib import contextmanager
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.models import (
    Conversation,
    Document,
    DocumentVersion,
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


@contextmanager
def rejected_flush(session: Session):
    with pytest.raises(IntegrityError):
        with session.begin_nested():
            yield
            session.flush()


def seed_domain(session: Session) -> dict[str, object]:
    tenant_a = Tenant(name="Tenant A", status="ACTIVE")
    tenant_b = Tenant(name="Tenant B", status="ACTIVE")
    user_a = User(primary_display_name="User A", status="ACTIVE")
    user_a_other = User(primary_display_name="User A Other", status="ACTIVE")
    user_b = User(primary_display_name="User B", status="ACTIVE")
    session.add_all([tenant_a, tenant_b, user_a, user_a_other, user_b])
    session.flush()

    membership_a = TenantMembership(
        tenant_id=tenant_a.tenant_id,
        user_id=user_a.user_id,
        membership_status="ACTIVE",
    )
    membership_b = TenantMembership(
        tenant_id=tenant_b.tenant_id,
        user_id=user_b.user_id,
        membership_status="ACTIVE",
    )
    membership_a_other = TenantMembership(
        tenant_id=tenant_a.tenant_id,
        user_id=user_a_other.user_id,
        membership_status="ACTIVE",
    )
    base_a = KnowledgeBase(tenant_id=tenant_a.tenant_id, name="Base A", status="ACTIVE")
    base_b = KnowledgeBase(tenant_id=tenant_b.tenant_id, name="Base B", status="ACTIVE")
    session.add_all(
        [membership_a, membership_a_other, membership_b, base_a, base_b]
    )
    session.flush()

    source_a = KnowledgeSource(
        tenant_id=tenant_a.tenant_id,
        knowledge_base_id=base_a.knowledge_base_id,
        source_type="MANUAL_UPLOAD",
        source_name="Source A",
    )
    source_b = KnowledgeSource(
        tenant_id=tenant_b.tenant_id,
        knowledge_base_id=base_b.knowledge_base_id,
        source_type="MANUAL_UPLOAD",
        source_name="Source B",
    )
    source_a_other = KnowledgeSource(
        tenant_id=tenant_a.tenant_id,
        knowledge_base_id=base_a.knowledge_base_id,
        source_type="MANUAL_UPLOAD",
        source_name="Source A Other",
    )
    session.add_all([source_a, source_a_other, source_b])
    session.flush()

    document_a = Document(
        tenant_id=tenant_a.tenant_id,
        knowledge_base_id=base_a.knowledge_base_id,
        source_id=source_a.source_id,
        title="Document A",
        created_by_membership_id=membership_a.membership_id,
    )
    document_a_other = Document(
        tenant_id=tenant_a.tenant_id,
        knowledge_base_id=base_a.knowledge_base_id,
        source_id=source_a.source_id,
        title="Document A Other",
        created_by_membership_id=membership_a.membership_id,
    )
    document_b = Document(
        tenant_id=tenant_b.tenant_id,
        knowledge_base_id=base_b.knowledge_base_id,
        source_id=source_b.source_id,
        title="Document B",
        created_by_membership_id=membership_b.membership_id,
    )
    session.add_all([document_a, document_a_other, document_b])
    session.flush()

    version_a = DocumentVersion(
        document_id=document_a.document_id,
        version_number=1,
        readiness_status="READY",
    )
    version_a_other = DocumentVersion(
        document_id=document_a_other.document_id,
        version_number=1,
        readiness_status="READY",
    )
    version_b = DocumentVersion(
        document_id=document_b.document_id,
        version_number=1,
        readiness_status="READY",
    )
    session.add_all([version_a, version_a_other, version_b])
    session.flush()
    return locals()


def add_conversation(session: Session, data: dict[str, object]) -> Conversation:
    conversation = Conversation(
        tenant_id=data["tenant_a"].tenant_id,
        owner_membership_id=data["membership_a"].membership_id,
        origin_channel="WEB",
        visibility="OWNER_ONLY",
        status="ACTIVE",
    )
    session.add(conversation)
    session.flush()
    return conversation


def add_user_message(
    session: Session,
    data: dict[str, object],
    conversation: Conversation,
    *,
    ordinal: int = 1,
) -> Message:
    message = Message(
        tenant_id=data["tenant_a"].tenant_id,
        conversation_id=conversation.conversation_id,
        ordinal=ordinal,
        role="USER",
        membership_id=data["membership_a"].membership_id,
        channel="WEB",
        content="保固多久？",
        answer_status=None,
        trace_id="trace-a",
    )
    session.add(message)
    session.flush()
    return message


def add_assistant_message(
    session: Session,
    data: dict[str, object],
    conversation: Conversation,
    *,
    ordinal: int = 2,
) -> Message:
    message = Message(
        tenant_id=data["tenant_a"].tenant_id,
        conversation_id=conversation.conversation_id,
        ordinal=ordinal,
        role="ASSISTANT",
        membership_id=None,
        channel="WEB",
        content="保固一年。",
        answer_status="ANSWERED",
        trace_id="trace-a",
        runtime_metadata_json={"provider": "approved"},
    )
    session.add(message)
    session.flush()
    return message


def add_citation(
    session: Session,
    data: dict[str, object],
    message: Message,
    *,
    ordinal: int = 1,
) -> MessageCitation:
    citation = MessageCitation(
        tenant_id=data["tenant_a"].tenant_id,
        message_id=message.message_id,
        message_role="ASSISTANT",
        ordinal=ordinal,
        document_id=data["document_a"].document_id,
        document_version_id=data["version_a"].document_version_id,
        source_id=data["source_a"].source_id,
        locator_json={"page": 1},
        display_snapshot_json={"title": "保固 SOP", "location": "第 1 頁"},
        source_snapshot_json={"source_version": "v1", "freshness": "CURRENT"},
    )
    session.add(citation)
    session.flush()
    return citation


def test_product_conversation_message_and_citation_round_trip() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        conversation = add_conversation(session, data)
        user_message = add_user_message(session, data, conversation)
        assistant_message = add_assistant_message(session, data, conversation)
        citation = add_citation(session, data, assistant_message)
        session.commit()

        persisted = session.scalar(
            select(MessageCitation).where(
                MessageCitation.citation_id == citation.citation_id
            )
        )
        messages = session.scalars(
            select(Message)
            .where(Message.conversation_id == conversation.conversation_id)
            .order_by(Message.ordinal)
        ).all()

        assert [message.message_id for message in messages] == [
            user_message.message_id,
            assistant_message.message_id,
        ]
        assert persisted is not None
        assert persisted.locator_json == {"page": 1}
        assert persisted.display_snapshot_json["location"] == "第 1 頁"
        assert persisted.source_snapshot_json["source_version"] == "v1"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("origin_channel", "SMS"),
        ("visibility", "TENANT_WIDE"),
        ("status", "DELETED"),
    ],
)
def test_conversation_rejects_unknown_contract_values(field: str, value: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        values = {
            "tenant_id": data["tenant_a"].tenant_id,
            "owner_membership_id": data["membership_a"].membership_id,
            "origin_channel": "WEB",
            "visibility": "OWNER_ONLY",
            "status": "ACTIVE",
        }
        values[field] = value
        with rejected_flush(session):
            session.add(Conversation(**values))


@pytest.mark.parametrize(
    "overrides",
    [
        {"ordinal": 0},
        {"role": "SYSTEM"},
        {"channel": "SMS"},
        {"content": "   "},
        {"trace_id": "   "},
        {"membership_id": None},
        {"answer_status": "ANSWERED"},
        {"runtime_metadata_json": []},
    ],
)
def test_user_message_rejects_invalid_shape(overrides: dict[str, object]) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        conversation = add_conversation(session, data)
        values: dict[str, object] = {
            "tenant_id": data["tenant_a"].tenant_id,
            "conversation_id": conversation.conversation_id,
            "ordinal": 1,
            "role": "USER",
            "membership_id": data["membership_a"].membership_id,
            "channel": "WEB",
            "content": "問題",
            "answer_status": None,
            "trace_id": "trace-user",
            "runtime_metadata_json": {},
        }
        values.update(overrides)
        with rejected_flush(session):
            session.add(Message(**values))


@pytest.mark.parametrize(
    "overrides",
    [
        {"membership_id": uuid4()},
        {"answer_status": None},
        {"answer_status": "CONFIDENT"},
    ],
)
def test_assistant_message_rejects_invalid_actor_or_status(
    overrides: dict[str, object],
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        conversation = add_conversation(session, data)
        values: dict[str, object] = {
            "tenant_id": data["tenant_a"].tenant_id,
            "conversation_id": conversation.conversation_id,
            "ordinal": 1,
            "role": "ASSISTANT",
            "membership_id": None,
            "channel": "WEB",
            "content": "回答",
            "answer_status": "ANSWERED",
            "trace_id": "trace-assistant",
            "runtime_metadata_json": {},
        }
        values.update(overrides)
        with rejected_flush(session):
            session.add(Message(**values))


def test_message_and_citation_ordinals_are_positive_and_unique() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        conversation = add_conversation(session, data)
        user_message = add_user_message(session, data, conversation)
        assistant_message = add_assistant_message(session, data, conversation)
        add_citation(session, data, assistant_message)

        with rejected_flush(session):
            session.add(
                Message(
                    tenant_id=data["tenant_a"].tenant_id,
                    conversation_id=conversation.conversation_id,
                    ordinal=user_message.ordinal,
                    role="USER",
                    membership_id=data["membership_a"].membership_id,
                    channel="WEB",
                    content="重複",
                    trace_id="trace-duplicate",
                )
            )
        with rejected_flush(session):
            session.add(
                MessageCitation(
                    tenant_id=data["tenant_a"].tenant_id,
                    message_id=assistant_message.message_id,
                    message_role="ASSISTANT",
                    ordinal=0,
                    document_id=data["document_a"].document_id,
                    document_version_id=data["version_a"].document_version_id,
                    source_id=data["source_a"].source_id,
                    locator_json={"page": 2},
                    display_snapshot_json={},
                    source_snapshot_json={},
                )
            )
        with rejected_flush(session):
            session.add(
                MessageCitation(
                    tenant_id=data["tenant_a"].tenant_id,
                    message_id=assistant_message.message_id,
                    message_role="ASSISTANT",
                    ordinal=1,
                    document_id=data["document_a"].document_id,
                    document_version_id=data["version_a"].document_version_id,
                    source_id=data["source_a"].source_id,
                    locator_json={"page": 2},
                    display_snapshot_json={},
                    source_snapshot_json={},
                )
            )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("locator_json", []),
        ("display_snapshot_json", "display"),
        ("source_snapshot_json", ["v1"]),
    ],
)
def test_citation_rejects_non_object_snapshots(field: str, value: object) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        conversation = add_conversation(session, data)
        assistant_message = add_assistant_message(
            session, data, conversation, ordinal=1
        )
        values: dict[str, object] = {
            "tenant_id": data["tenant_a"].tenant_id,
            "message_id": assistant_message.message_id,
            "message_role": "ASSISTANT",
            "ordinal": 1,
            "document_id": data["document_a"].document_id,
            "document_version_id": data["version_a"].document_version_id,
            "source_id": data["source_a"].source_id,
            "locator_json": {},
            "display_snapshot_json": {},
            "source_snapshot_json": {},
        }
        values[field] = value
        with rejected_flush(session):
            session.add(MessageCitation(**values))


def test_composite_foreign_keys_reject_cross_tenant_links() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        conversation = add_conversation(session, data)
        assistant_message = add_assistant_message(
            session, data, conversation, ordinal=1
        )

        with rejected_flush(session):
            session.add(
                Conversation(
                    tenant_id=data["tenant_a"].tenant_id,
                    owner_membership_id=data["membership_b"].membership_id,
                    origin_channel="WEB",
                    visibility="OWNER_ONLY",
                    status="ACTIVE",
                )
            )
        with rejected_flush(session):
            session.add(
                Message(
                    tenant_id=data["tenant_b"].tenant_id,
                    conversation_id=conversation.conversation_id,
                    ordinal=2,
                    role="ASSISTANT",
                    channel="WEB",
                    content="跨租戶",
                    answer_status="ANSWERED",
                    trace_id="trace-cross-conversation",
                )
            )
        with rejected_flush(session):
            session.add(
                Message(
                    tenant_id=data["tenant_a"].tenant_id,
                    conversation_id=conversation.conversation_id,
                    ordinal=2,
                    role="USER",
                    membership_id=data["membership_b"].membership_id,
                    channel="WEB",
                    content="跨租戶",
                    trace_id="trace-cross-membership",
                )
            )

        base_citation = {
            "tenant_id": data["tenant_a"].tenant_id,
            "message_id": assistant_message.message_id,
            "message_role": "ASSISTANT",
            "ordinal": 1,
            "document_id": data["document_a"].document_id,
            "document_version_id": data["version_a"].document_version_id,
            "source_id": data["source_a"].source_id,
            "locator_json": {},
            "display_snapshot_json": {},
            "source_snapshot_json": {},
        }
        attempts = [
            {"tenant_id": data["tenant_b"].tenant_id},
            {
                "document_id": data["document_b"].document_id,
                "document_version_id": data["version_b"].document_version_id,
            },
            {"document_version_id": data["version_a_other"].document_version_id},
            {"source_id": data["source_b"].source_id},
        ]
        for override in attempts:
            values = dict(base_citation)
            values.update(override)
            with rejected_flush(session):
                session.add(MessageCitation(**values))


def test_user_message_cannot_own_historical_citation() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        conversation = add_conversation(session, data)
        user_message = add_user_message(session, data, conversation)

        with rejected_flush(session):
            session.add(
                MessageCitation(
                    tenant_id=data["tenant_a"].tenant_id,
                    message_id=user_message.message_id,
                    message_role="ASSISTANT",
                    ordinal=1,
                    document_id=data["document_a"].document_id,
                    document_version_id=data["version_a"].document_version_id,
                    source_id=data["source_a"].source_id,
                    locator_json={},
                    display_snapshot_json={},
                    source_snapshot_json={},
                )
            )


def test_owner_only_conversation_rejects_same_tenant_nonowner_user_message() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        conversation = add_conversation(session, data)

        with rejected_flush(session):
            session.add(
                Message(
                    tenant_id=data["tenant_a"].tenant_id,
                    conversation_id=conversation.conversation_id,
                    ordinal=1,
                    role="USER",
                    membership_id=data["membership_a_other"].membership_id,
                    channel="WEB",
                    content="不屬於我的對話",
                    trace_id="trace-same-tenant-nonowner",
                )
            )


def test_citation_source_must_match_the_cited_document() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        conversation = add_conversation(session, data)
        assistant_message = add_assistant_message(
            session, data, conversation, ordinal=1
        )

        with rejected_flush(session):
            session.add(
                MessageCitation(
                    tenant_id=data["tenant_a"].tenant_id,
                    message_id=assistant_message.message_id,
                    message_role="ASSISTANT",
                    ordinal=1,
                    document_id=data["document_a"].document_id,
                    document_version_id=data["version_a"].document_version_id,
                    source_id=data["source_a_other"].source_id,
                    locator_json={},
                    display_snapshot_json={},
                    source_snapshot_json={},
                )
            )


def test_conversation_retention_delete_cascades_messages_and_citations() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        conversation = add_conversation(session, data)
        assistant_message = add_assistant_message(
            session, data, conversation, ordinal=1
        )
        citation = add_citation(session, data, assistant_message)
        session.commit()

        session.delete(conversation)
        session.commit()

        assert session.scalar(
            select(func.count())
            .select_from(Message)
            .where(Message.conversation_id == conversation.conversation_id)
        ) == 0
        assert session.scalar(
            select(func.count())
            .select_from(MessageCitation)
            .where(MessageCitation.citation_id == citation.citation_id)
        ) == 0


def test_document_lifecycle_delete_preserves_citation_and_hard_delete_fails_closed() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_domain(session)
        conversation = add_conversation(session, data)
        assistant_message = add_assistant_message(
            session, data, conversation, ordinal=1
        )
        citation = add_citation(session, data, assistant_message)
        data["document_a"].lifecycle_status = "DELETED"
        session.commit()

        assert session.get(MessageCitation, citation.citation_id) is not None
        with rejected_flush(session):
            session.delete(data["document_a"])
