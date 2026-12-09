from __future__ import annotations

import os
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")

from app import main as main_module
from app import conversation_query_service as query_service
from app.answer_contract import AnswerStatus
from app.answer_runtime_binding import DifyAnswerWorkflowProvider
from app.conversation_persistence import (
    ConversationMessagePage,
    ConversationPersistenceError,
    ConversationPersistenceErrorCode,
    PersistedCitation,
    PersistedMessage,
    PersistedTurn,
)
from app.conversation_query_service import (
    ConversationQueryError,
    ConversationQueryErrorCode,
    ConversationQueryRequest,
)
from app.schemas import (
    ConversationMessagesResponse,
    ConversationQueryResponse,
)
from app.secret_store import LocalEncryptedSecretStore
from app.secure_retrieval_service import DifyRetrievalAdapterProvider


def persisted_citation() -> PersistedCitation:
    return PersistedCitation(
        citation_id=uuid4(),
        ordinal=1,
        document_id=uuid4(),
        document_version_id=uuid4(),
        source_id=uuid4(),
        locator={"kind": "pdf", "page": 12},
        display_snapshot={
            "document_title": "保固手冊.pdf",
            "source_name": "產品手冊",
        },
        source_snapshot={
            "source_version": "v1",
            "freshness_status": "CURRENT",
        },
    )


def persisted_message(
    *,
    ordinal: int = 2,
    role: str = "ASSISTANT",
    status: AnswerStatus | None = AnswerStatus.ANSWERED,
    citations: tuple[PersistedCitation, ...] | None = None,
) -> PersistedMessage:
    return PersistedMessage(
        message_id=uuid4(),
        ordinal=ordinal,
        role=role,
        content="保固期限為三年。" if role == "ASSISTANT" else "保固多久？",
        answer_status=status,
        trace_id="trace-public",
        created_at=datetime.now(timezone.utc),
        citations=(persisted_citation(),) if citations is None else citations,
    )


def persisted_turn() -> PersistedTurn:
    message = persisted_message()
    return PersistedTurn(
        conversation_id=uuid4(),
        message=message,
        citations=message.citations,
    )


def test_query_request_forbids_client_control_fields_and_unbounded_question() -> None:
    base = {"knowledge_base_id": uuid4(), "question": "保固多久？"}

    request = ConversationQueryRequest.model_validate(base)
    assert request.question == "保固多久？"
    for invalid in (
        {**base, "question": " "},
        {**base, "question": "問" * 251},
        {**base, "tenant_id": uuid4()},
        {**base, "runtime_type": "OTHER"},
        {**base, "citation_locator": {"page": 1}},
    ):
        with pytest.raises(ValidationError):
            ConversationQueryRequest.model_validate(invalid)


@pytest.mark.parametrize(
    ("question", "expected_top_k"),
    [
        (
            "請根據目前有權存取的設備保固與售後文件，替客服草擬一封回覆客戶「設備故障後可以保固多久」的繁體中文訊息。不同文件記載的期限請分別說明並附上各自來源，不要自行選擇一個期限作為承諾；文件未說明的適用條件請標示待確認。",
            20,
        ),
        ("請比較多份文件各自記載的保固期間。", 20),
        ("設備故障後可以保固多久？", 10),
        ("請根據保固文件草擬客服回覆。", 10),
        ("請根據 Google Drive 的售後文件草擬客服回覆。", 20),
        ("比對 Google Drive 的安全條件和 NAS 的期限。", 20),
        ("請問不是 Google Drive 的文件有什麼規定？", 10),
        ("不存在的設備代碼 CAL-20260923T0440CST-164AF23-CONTINUOUS-FINAL 是什麼？", 10),
    ],
)
def test_cross_document_comparison_uses_only_existing_bounded_retrieval_budget(
    question: str,
    expected_top_k: int,
) -> None:
    assert query_service._retrieval_top_k(question) == expected_top_k


def test_query_endpoint_returns_only_persisted_product_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = persisted_turn()
    observed: dict[str, object] = {}

    def execute(db: object, **kwargs: object) -> PersistedTurn:
        observed["db"] = db
        observed.update(kwargs)
        return expected

    monkeypatch.setattr(
        main_module.ConversationQueryService,
        "execute",
        staticmethod(execute),
    )
    payload = ConversationQueryRequest(
        knowledge_base_id=uuid4(),
        question="保固多久？",
    )
    context = SimpleNamespace(name="context")
    db = SimpleNamespace(name="session")
    retrieval_provider = SimpleNamespace(name="retrieval provider")
    workflow_provider = SimpleNamespace(name="workflow provider")

    response = main_module.query_conversation(
        payload=payload,
        context=context,
        db=db,
        retrieval_provider=retrieval_provider,
        workflow_provider=workflow_provider,
    )

    assert isinstance(response, ConversationQueryResponse)
    assert response.model_dump() == {
        "conversation_id": expected.conversation_id,
        "message_id": expected.message.message_id,
        "answer_status": AnswerStatus.ANSWERED,
        "content": "保固期限為三年。",
        "citations": [
            {
                "citation_id": expected.citations[0].citation_id,
                "ordinal": 1,
                "document_id": expected.citations[0].document_id,
                "document_version_id": expected.citations[0].document_version_id,
                "source_id": expected.citations[0].source_id,
                "locator": {"kind": "pdf", "page": 12},
                "display_snapshot": {
                    "document_title": "保固手冊.pdf",
                    "source_name": "產品手冊",
                },
                "source_snapshot": {
                    "source_version": "v1",
                    "freshness_status": "CURRENT",
                },
            }
        ],
        "trace_id": "trace-public",
    }
    serialized = str(response.model_dump())
    for forbidden in (
        "runtime_metadata",
        "runtime_mapping",
        "runtime_segment",
        "workflow_run",
        "content_hash",
        "credential",
    ):
        assert forbidden not in serialized
    assert observed == {
        "db": db,
        "context": context,
        "request": payload,
        "retrieval_provider": retrieval_provider,
        "workflow_provider": workflow_provider,
    }


@pytest.mark.parametrize(
    ("code", "expected_status", "expected_public_code"),
    [
        (ConversationQueryErrorCode.NOT_FOUND, 404, "query_target_not_found"),
        (ConversationQueryErrorCode.INVALID_REQUEST, 400, "query_invalid"),
        (ConversationQueryErrorCode.UNAVAILABLE, 503, "query_unavailable"),
    ],
)
def test_query_endpoint_maps_only_typed_neutral_errors(
    monkeypatch: pytest.MonkeyPatch,
    code: ConversationQueryErrorCode,
    expected_status: int,
    expected_public_code: str,
) -> None:
    monkeypatch.setattr(
        main_module.ConversationQueryService,
        "execute",
        staticmethod(
            lambda *args, **kwargs: (_ for _ in ()).throw(ConversationQueryError(code))
        ),
    )

    with pytest.raises(HTTPException) as exc_info:
        main_module.query_conversation(
            payload=ConversationQueryRequest(
                knowledge_base_id=uuid4(),
                question="保固多久？",
            ),
            context=SimpleNamespace(),
            db=SimpleNamespace(),
            retrieval_provider=SimpleNamespace(),
            workflow_provider=SimpleNamespace(),
        )

    assert exc_info.value.status_code == expected_status
    assert exc_info.value.detail["code"] == expected_public_code
    assert set(exc_info.value.detail) == {"code", "message"}
    assert any(
        "\u4e00" <= character <= "\u9fff"
        for character in exc_info.value.detail["message"]
    )


def test_history_endpoint_returns_bounded_product_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation_id = uuid4()
    user = persisted_message(
        ordinal=1,
        role="USER",
        status=None,
        citations=(),
    )
    assistant = persisted_message()
    page = ConversationMessagePage(
        conversation_id=conversation_id,
        messages=(user, assistant),
        has_more=True,
        next_after_ordinal=2,
    )
    observed: dict[str, object] = {}

    def read_messages(db: object, **kwargs: object) -> ConversationMessagePage:
        observed["db"] = db
        observed.update(kwargs)
        return page

    monkeypatch.setattr(
        main_module.ConversationPersistenceService,
        "read_messages",
        staticmethod(read_messages),
    )
    response = main_module.get_conversation_messages(
        conversation_id=conversation_id,
        context=SimpleNamespace(name="context"),
        db=SimpleNamespace(name="db"),
        after_ordinal=0,
        limit=2,
    )

    assert isinstance(response, ConversationMessagesResponse)
    assert [message.role for message in response.messages] == ["USER", "ASSISTANT"]
    assert response.messages[0].answer_status is None
    assert response.messages[0].citations == []
    assert response.messages[1].answer_status == AnswerStatus.ANSWERED
    assert response.has_more is True
    assert response.next_after_ordinal == 2
    assert observed == {
        "db": SimpleNamespace(name="db"),
        "context": SimpleNamespace(name="context"),
        "conversation_id": conversation_id,
        "after_ordinal": 0,
        "limit": 2,
    }


@pytest.mark.parametrize(
    ("code", "expected_status", "expected_public_code"),
    [
        (
            ConversationPersistenceErrorCode.NOT_FOUND,
            404,
            "conversation_not_found",
        ),
        (
            ConversationPersistenceErrorCode.INVALID_REQUEST,
            400,
            "conversation_request_invalid",
        ),
        (
            ConversationPersistenceErrorCode.UNAVAILABLE,
            503,
            "conversation_unavailable",
        ),
    ],
)
def test_history_endpoint_maps_typed_errors(
    monkeypatch: pytest.MonkeyPatch,
    code: ConversationPersistenceErrorCode,
    expected_status: int,
    expected_public_code: str,
) -> None:
    monkeypatch.setattr(
        main_module.ConversationPersistenceService,
        "read_messages",
        staticmethod(
            lambda *args, **kwargs: (_ for _ in ()).throw(
                ConversationPersistenceError(code)
            )
        ),
    )

    with pytest.raises(HTTPException) as exc_info:
        main_module.get_conversation_messages(
            conversation_id=uuid4(),
            context=SimpleNamespace(),
            db=SimpleNamespace(),
            after_ordinal=0,
            limit=50,
        )

    assert exc_info.value.status_code == expected_status
    assert exc_info.value.detail["code"] == expected_public_code


def test_backend_provider_dependencies_use_private_runtime_and_secret_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = LocalEncryptedSecretStore(SimpleNamespace())
    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: SimpleNamespace(dify_internal_url="http://api:5001"),
    )

    retrieval = main_module.get_query_retrieval_provider(store)
    workflow = main_module.get_query_workflow_provider(store)

    assert isinstance(retrieval, DifyRetrievalAdapterProvider)
    assert isinstance(workflow, DifyAnswerWorkflowProvider)
    assert "token" not in repr(retrieval).lower()
    assert "token" not in repr(workflow).lower()
