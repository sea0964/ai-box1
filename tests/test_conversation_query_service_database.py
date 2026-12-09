from __future__ import annotations

import os
from types import SimpleNamespace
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
    AnswerStatus,
    AnswerTargetNotFound,
    RequestLocalAnswerResult,
    RequestLocalAnswerService,
)
from app.auth import ExternalIdentity
from app.context_services import AIBoxIdentityContext
from app.conversation_persistence import ConversationPersistenceService
from app.conversation_query_service import (
    ConversationQueryError,
    ConversationQueryErrorCode,
    ConversationQueryRequest,
    ConversationQueryService,
)
from app.knowledge_permission_scope import KnowledgeScopeDecision
from app.models import (
    Conversation,
    Event,
    KnowledgeBase,
    Message,
    Tenant,
    TenantMembership,
    User,
)
from app.retrieval_context import RetrievalContextBuilder
from app.secure_retrieval_service import (
    SecureRetrievalError,
    SecureRetrievalErrorCode,
    SecureRetrievalResult,
    SecureRetrievalService,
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


def seed_context(session: Session) -> tuple[AIBoxIdentityContext, KnowledgeBase]:
    tenant = Tenant(name="Tenant A", status="ACTIVE")
    user = User(primary_display_name="User A", status="ACTIVE")
    session.add_all([tenant, user])
    session.flush()
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        membership_status="ACTIVE",
    )
    knowledge_base = KnowledgeBase(
        tenant_id=tenant.tenant_id,
        name="Knowledge A",
        status="ACTIVE",
    )
    session.add_all([membership, knowledge_base])
    session.commit()
    context = AIBoxIdentityContext(
        external_identity=ExternalIdentity(
            provider="KEYCLOAK",
            issuer="https://identity.example.test/realms/aibox",
            subject="query-user",
            username="query-user",
            email=None,
            assurance="STANDARD",
        ),
        user=user,
        membership=membership,
        tenant=tenant,
        roles=[],
    )
    return context, knowledge_base


def empty_retrieval(decision: KnowledgeScopeDecision) -> SecureRetrievalResult:
    return SecureRetrievalResult(
        decision=decision,
        context=RetrievalContextBuilder.build(
            (),
            top_k=10,
            max_context_chars=12_000,
        ),
    )


def authorized_retrieval() -> SecureRetrievalResult:
    return SecureRetrievalResult(
        decision=KnowledgeScopeDecision.AUTHORIZED,
        context=SimpleNamespace(is_empty=False, formatted_context="[E1] evidence"),
    )


class NeverWorkflowProvider:
    def __init__(self) -> None:
        self.calls = 0

    def resolve(self, *args: object, **kwargs: object) -> object:
        self.calls += 1
        raise AssertionError("workflow provider must not be resolved")


class RecordingWorkflow:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.calls = 0

    def run(self, request: object) -> dict[str, object]:
        self.calls += 1
        assert self.db.in_transaction() is False
        return {
            "answer_text": "回答",
            "used_evidence_ids": ["E1"],
            "insufficient_evidence": False,
        }


class RecordingWorkflowProvider:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.workflow = RecordingWorkflow(db)
        self.calls: list[tuple[object, object]] = []

    def resolve(
        self,
        db: Session,
        *,
        tenant_id: object,
        runtime_type: object,
    ) -> RecordingWorkflow:
        assert db is self.db
        assert db.in_transaction() is False
        self.calls.append((tenant_id, runtime_type))
        return self.workflow


@pytest.mark.parametrize(
    ("decision", "expected_status", "question", "expected_top_k"),
    [
        (KnowledgeScopeDecision.DENIED, AnswerStatus.DENIED, "保固多久？", 10),
        (
            KnowledgeScopeDecision.AUTHORIZED,
            AnswerStatus.NO_SOURCE,
            "請比較多份文件各自記載的保固期間。",
            20,
        ),
    ],
)
def test_denied_and_no_source_persist_without_resolving_workflow(
    monkeypatch: pytest.MonkeyPatch,
    decision: KnowledgeScopeDecision,
    expected_status: AnswerStatus,
    question: str,
    expected_top_k: int,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, knowledge_base = seed_context(session)
        provider = NeverWorkflowProvider()

        def retrieve(*args: object, **kwargs: object) -> SecureRetrievalResult:
            assert session.in_transaction() is False
            assert kwargs["request"].top_k == expected_top_k
            persisted = session.scalars(select(Message).order_by(Message.ordinal)).all()
            assert [(row.role, row.answer_status) for row in persisted] == [
                ("USER", None),
                ("ASSISTANT", "UNANSWERED"),
            ]
            session.rollback()
            return empty_retrieval(decision)

        monkeypatch.setattr(
            SecureRetrievalService,
            "retrieve",
            staticmethod(retrieve),
        )
        result = ConversationQueryService.execute(
            session,
            context=context,
            request=ConversationQueryRequest(
                knowledge_base_id=knowledge_base.knowledge_base_id,
                question=question,
            ),
            retrieval_provider=SimpleNamespace(),
            workflow_provider=provider,
        )

        assert result.message.answer_status is expected_status
        assert provider.calls == 0
        rows = session.scalars(
            select(Message)
            .where(Message.conversation_id == result.conversation_id)
            .order_by(Message.ordinal)
        ).all()
        assert [row.answer_status for row in rows] == [None, expected_status.value]
        if expected_status is AnswerStatus.DENIED:
            assert session.scalar(select(Event.event_id)) is not None


def test_line_query_uses_internal_line_conversation_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, knowledge_base = seed_context(session)
        monkeypatch.setattr(
            SecureRetrievalService,
            "retrieve",
            staticmethod(
                lambda *args, **kwargs: empty_retrieval(
                    KnowledgeScopeDecision.DENIED
                )
            ),
        )

        result = ConversationQueryService.execute(
            session,
            context=context,
            request=ConversationQueryRequest(
                knowledge_base_id=knowledge_base.knowledge_base_id,
                question="LINE 問題",
            ),
            retrieval_provider=SimpleNamespace(),
            workflow_provider=NeverWorkflowProvider(),
            channel="LINE",
        )

        conversation = session.get(Conversation, result.conversation_id)
        messages = session.scalars(
            select(Message)
            .where(Message.conversation_id == result.conversation_id)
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


def test_initial_not_found_returns_uniform_error_without_creating_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, _knowledge_base = seed_context(session)
        monkeypatch.setattr(
            SecureRetrievalService,
            "retrieve",
            staticmethod(
                lambda *args, **kwargs: pytest.fail(
                    "Runtime retrieval must not run for preflight NOT_FOUND"
                )
            ),
        )

        with pytest.raises(ConversationQueryError) as exc_info:
            ConversationQueryService.execute(
                session,
                context=context,
                request=ConversationQueryRequest(
                    knowledge_base_id=UUID(int=1),
                    question="不存在？",
                ),
                retrieval_provider=SimpleNamespace(),
                workflow_provider=NeverWorkflowProvider(),
            )

        assert exc_info.value.code is ConversationQueryErrorCode.NOT_FOUND
        assert session.scalar(select(Conversation.conversation_id)) is None
        assert session.scalar(select(Message.message_id)) is None


def test_missing_conversation_is_rejected_before_runtime_retrieval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, knowledge_base = seed_context(session)
        monkeypatch.setattr(
            SecureRetrievalService,
            "retrieve",
            staticmethod(
                lambda *args, **kwargs: pytest.fail(
                    "Runtime retrieval must not run for a missing Conversation"
                )
            ),
        )

        with pytest.raises(ConversationQueryError) as exc_info:
            ConversationQueryService.execute(
                session,
                context=context,
                request=ConversationQueryRequest(
                    knowledge_base_id=knowledge_base.knowledge_base_id,
                    conversation_id=UUID(int=2),
                    question="保固多久？",
                ),
                retrieval_provider=SimpleNamespace(),
                workflow_provider=NeverWorkflowProvider(),
            )

        assert exc_info.value.code is ConversationQueryErrorCode.NOT_FOUND
        assert session.scalar(select(Message.message_id)) is None


def test_retrieval_failure_persists_tool_failed_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, knowledge_base = seed_context(session)

        def fail(*args: object, **kwargs: object) -> None:
            raise SecureRetrievalError(SecureRetrievalErrorCode.RUNTIME_UNAVAILABLE)

        monkeypatch.setattr(
            SecureRetrievalService,
            "retrieve",
            staticmethod(fail),
        )
        result = ConversationQueryService.execute(
            session,
            context=context,
            request=ConversationQueryRequest(
                knowledge_base_id=knowledge_base.knowledge_base_id,
                question="保固多久？",
            ),
            retrieval_provider=SimpleNamespace(),
            workflow_provider=NeverWorkflowProvider(),
        )

        assert result.message.answer_status is AnswerStatus.TOOL_FAILED
        assert result.message.content == "知識回答服務暫時無法使用，請稍後再試。"


def test_authorized_query_resolves_workflow_outside_transaction_and_finalizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, knowledge_base = seed_context(session)
        provider = RecordingWorkflowProvider(session)
        observed: dict[str, object] = {}

        monkeypatch.setattr(
            SecureRetrievalService,
            "retrieve",
            staticmethod(lambda *args, **kwargs: authorized_retrieval()),
        )

        def answer(
            db: Session,
            **kwargs: object,
        ) -> RequestLocalAnswerResult:
            assert db.in_transaction() is False
            observed.update(kwargs)
            kwargs["workflow"].run(SimpleNamespace())
            return RequestLocalAnswerResult(
                status=AnswerStatus.UNVERIFIED,
                content="目前無法驗證這個回答，請稍後重試。",
            )

        monkeypatch.setattr(
            RequestLocalAnswerService,
            "answer",
            staticmethod(answer),
        )
        result = ConversationQueryService.execute(
            session,
            context=context,
            request=ConversationQueryRequest(
                knowledge_base_id=knowledge_base.knowledge_base_id,
                question="保固多久？",
            ),
            retrieval_provider=SimpleNamespace(),
            workflow_provider=provider,
        )

        assert result.message.answer_status is AnswerStatus.UNVERIFIED
        assert provider.calls == [(context.tenant.tenant_id, "DIFY")]
        assert provider.workflow.calls == 1
        assert observed["context"] is context
        assert observed["retrieval"].decision is KnowledgeScopeDecision.AUTHORIZED
        assert observed["request"].conversation_context is None


def test_workflow_provider_failure_is_persisted_as_tool_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, knowledge_base = seed_context(session)
        monkeypatch.setattr(
            SecureRetrievalService,
            "retrieve",
            staticmethod(lambda *args, **kwargs: authorized_retrieval()),
        )

        class FailedProvider:
            def resolve(self, *args: object, **kwargs: object) -> None:
                raise RuntimeError("token=provider-secret")

        result = ConversationQueryService.execute(
            session,
            context=context,
            request=ConversationQueryRequest(
                knowledge_base_id=knowledge_base.knowledge_base_id,
                question="保固多久？",
            ),
            retrieval_provider=SimpleNamespace(),
            workflow_provider=FailedProvider(),
        )

        assert result.message.answer_status is AnswerStatus.TOOL_FAILED
        assert "provider-secret" not in result.message.content


def test_post_begin_target_removal_becomes_stale_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, knowledge_base = seed_context(session)
        monkeypatch.setattr(
            SecureRetrievalService,
            "retrieve",
            staticmethod(lambda *args, **kwargs: authorized_retrieval()),
        )

        def removed(*args: object, **kwargs: object) -> None:
            raise AnswerTargetNotFound

        monkeypatch.setattr(
            RequestLocalAnswerService,
            "answer",
            staticmethod(removed),
        )
        result = ConversationQueryService.execute(
            session,
            context=context,
            request=ConversationQueryRequest(
                knowledge_base_id=knowledge_base.knowledge_base_id,
                question="保固多久？",
            ),
            retrieval_provider=SimpleNamespace(),
            workflow_provider=RecordingWorkflowProvider(session),
        )

        assert result.message.answer_status is AnswerStatus.UNVERIFIED
        assert result.message.content == "資料狀態已變更，請重新提問。"


def test_retrieval_not_found_after_begin_becomes_stale_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, knowledge_base = seed_context(session)
        monkeypatch.setattr(
            SecureRetrievalService,
            "retrieve",
            staticmethod(
                lambda *args, **kwargs: empty_retrieval(
                    KnowledgeScopeDecision.NOT_FOUND
                )
            ),
        )

        result = ConversationQueryService.execute(
            session,
            context=context,
            request=ConversationQueryRequest(
                knowledge_base_id=knowledge_base.knowledge_base_id,
                question="保固多久？",
            ),
            retrieval_provider=SimpleNamespace(),
            workflow_provider=NeverWorkflowProvider(),
        )

        assert result.message.answer_status is AnswerStatus.UNVERIFIED
        assert result.message.content == "資料狀態已變更，請重新提問。"


def test_finalize_failure_returns_neutral_unavailable_and_keeps_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, knowledge_base = seed_context(session)
        monkeypatch.setattr(
            SecureRetrievalService,
            "retrieve",
            staticmethod(
                lambda *args, **kwargs: empty_retrieval(
                    KnowledgeScopeDecision.AUTHORIZED
                )
            ),
        )

        original_finalize = ConversationPersistenceService.finalize_turn

        def fail_finalize(*args: object, **kwargs: object) -> None:
            raise RuntimeError("database password=secret")

        monkeypatch.setattr(
            ConversationPersistenceService,
            "finalize_turn",
            staticmethod(fail_finalize),
        )
        with pytest.raises(ConversationQueryError) as exc_info:
            ConversationQueryService.execute(
                session,
                context=context,
                request=ConversationQueryRequest(
                    knowledge_base_id=knowledge_base.knowledge_base_id,
                    question="保固多久？",
                ),
                retrieval_provider=SimpleNamespace(),
                workflow_provider=NeverWorkflowProvider(),
            )
        monkeypatch.setattr(
            ConversationPersistenceService,
            "finalize_turn",
            original_finalize,
        )

        assert exc_info.value.code is ConversationQueryErrorCode.UNAVAILABLE
        assert "password=secret" not in str(exc_info.value)
        assistant = session.scalar(select(Message).where(Message.role == "ASSISTANT"))
        assert assistant is not None
        assert assistant.answer_status == "UNANSWERED"
        assert assistant.content == "回答處理中。"
