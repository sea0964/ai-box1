from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.context_services import IdentityContextService
from app.context_services import UNLINKED_IDENTITY_DETAIL
from app.conversation_query_service import ConversationQueryService
from app.line_message_service import LineMessageService
from app.line_webhook_adapter import VerifiedLineTextEvent
from app.compliance_service import ComplianceService


class FakeScalars:
    def __init__(self, values: list[object]) -> None:
        self._values = values

    def __iter__(self):
        return iter(self._values)


class FakeDB:
    def __init__(self, knowledge_bases: list[object]) -> None:
        self.knowledge_bases = knowledge_bases
        self.rollbacks = 0

    def rollback(self) -> None:
        self.rollbacks += 1

    def scalars(self, statement: object) -> FakeScalars:
        return FakeScalars(self.knowledge_bases)


class RecordingReply:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.unlinked_account_prompt_calls: list[dict[str, object]] = []

    def reply(self, db: object, **kwargs: object) -> None:
        self.calls.append({"db": db, **kwargs})

    def reply_unlinked_account_prompt(self, db: object, **kwargs: object) -> None:
        self.unlinked_account_prompt_calls.append({"db": db, **kwargs})


def service(reply: RecordingReply) -> LineMessageService:
    return LineMessageService(
        retrieval_provider=SimpleNamespace(),
        workflow_provider=SimpleNamespace(),
        messaging_adapter=reply,
        configured_deployment_mode="ON_SITE",
        app_version="0.1.0",
        source_commit_sha="a" * 40,
    )


def event() -> VerifiedLineTextEvent:
    return VerifiedLineTextEvent(
        line_user_id=f"U{1:032x}",
        reply_token="reply-token-secret",
        question="保固多久？",
    )


def test_line_message_happy_path_reuses_query_service_with_line_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    knowledge_base = SimpleNamespace(knowledge_base_id=uuid.uuid4())
    context = SimpleNamespace(tenant=SimpleNamespace(tenant_id=tenant_id))
    turn = SimpleNamespace(conversation_id=uuid.uuid4())
    db = FakeDB([knowledge_base])
    reply = RecordingReply()
    observed: dict[str, object] = {}
    monkeypatch.setattr(
        IdentityContextService,
        "resolve_for_tenant",
        staticmethod(lambda *args, **kwargs: context),
    )
    monkeypatch.setattr(
        ComplianceService,
        "require_model_capability",
        staticmethod(lambda *args, **kwargs: observed.update(compliance=kwargs)),
    )

    def execute(*args: object, **kwargs: object) -> object:
        observed["query"] = kwargs
        return turn

    monkeypatch.setattr(ConversationQueryService, "execute", staticmethod(execute))

    assert service(reply).process(
        db,
        tenant_id=tenant_id,
        binding_id=binding_id,
        line_provider_id="provider-a",
        event=event(),
    )
    assert observed["compliance"]["tenant_id"] == tenant_id
    assert observed["query"]["channel"] == "LINE"
    assert observed["query"]["request"].knowledge_base_id == knowledge_base.knowledge_base_id
    assert reply.calls[0]["tenant_id"] == tenant_id
    assert reply.calls[0]["binding_id"] == binding_id
    assert reply.calls[0]["turn"] is turn


def test_unlinked_line_identity_gets_generic_actionable_reply_without_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        IdentityContextService,
        "resolve_for_tenant",
        staticmethod(
            lambda *args, **kwargs: (_ for _ in ()).throw(
                HTTPException(status_code=403, detail=UNLINKED_IDENTITY_DETAIL)
            )
        ),
    )
    monkeypatch.setattr(
        ComplianceService,
        "require_model_capability",
        staticmethod(lambda *args, **kwargs: pytest.fail("compliance must not run")),
    )
    monkeypatch.setattr(
        ConversationQueryService,
        "execute",
        staticmethod(lambda *args, **kwargs: pytest.fail("query must not run")),
    )
    reply = RecordingReply()
    db = FakeDB([])
    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    assert service(reply).process(
        db,
        tenant_id=tenant_id,
        binding_id=binding_id,
        line_provider_id="provider-a",
        event=event(),
    ) is True
    assert reply.calls == []
    assert reply.unlinked_account_prompt_calls == [
        {
            "db": db,
            "tenant_id": tenant_id,
            "binding_id": binding_id,
            "reply_token": "reply-token-secret",
        }
    ]


@pytest.mark.parametrize(
    ("status_code", "detail"),
    [
        (403, "Tenant is not active"),
        (403, "AI Box user is not active"),
        (403, "No active tenant membership"),
        (404, UNLINKED_IDENTITY_DETAIL),
    ],
)
def test_other_identity_failures_remain_silent_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    detail: str,
) -> None:
    monkeypatch.setattr(
        IdentityContextService,
        "resolve_for_tenant",
        staticmethod(
            lambda *args, **kwargs: (_ for _ in ()).throw(
                HTTPException(status_code=status_code, detail=detail)
            )
        ),
    )
    monkeypatch.setattr(
        ComplianceService,
        "require_model_capability",
        staticmethod(lambda *args, **kwargs: pytest.fail("compliance must not run")),
    )
    monkeypatch.setattr(
        ConversationQueryService,
        "execute",
        staticmethod(lambda *args, **kwargs: pytest.fail("query must not run")),
    )
    reply = RecordingReply()

    assert service(reply).process(
        FakeDB([]),
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_provider_id="provider-a",
        event=event(),
    ) is False
    assert reply.calls == []
    assert reply.unlinked_account_prompt_calls == []


def test_unlinked_prompt_delivery_failure_is_not_silently_acked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailingReply(RecordingReply):
        def reply_unlinked_account_prompt(self, db: object, **kwargs: object) -> None:
            raise RuntimeError("secret-safe transport failure")

    monkeypatch.setattr(
        IdentityContextService,
        "resolve_for_tenant",
        staticmethod(
            lambda *args, **kwargs: (_ for _ in ()).throw(
                HTTPException(status_code=403, detail=UNLINKED_IDENTITY_DETAIL)
            )
        ),
    )
    monkeypatch.setattr(
        ConversationQueryService,
        "execute",
        staticmethod(lambda *args, **kwargs: pytest.fail("query must not run")),
    )

    with pytest.raises(RuntimeError, match="secret-safe transport failure"):
        service(FailingReply()).process(
            FakeDB([]),
            tenant_id=uuid.uuid4(),
            binding_id=uuid.uuid4(),
            line_provider_id="provider-a",
            event=event(),
        )


@pytest.mark.parametrize("knowledge_base_count", [0, 2])
def test_line_message_requires_exactly_one_active_knowledge_base(
    monkeypatch: pytest.MonkeyPatch,
    knowledge_base_count: int,
) -> None:
    monkeypatch.setattr(
        IdentityContextService,
        "resolve_for_tenant",
        staticmethod(lambda *args, **kwargs: SimpleNamespace()),
    )
    monkeypatch.setattr(
        ComplianceService,
        "require_model_capability",
        staticmethod(lambda *args, **kwargs: None),
    )
    monkeypatch.setattr(
        ConversationQueryService,
        "execute",
        staticmethod(lambda *args, **kwargs: pytest.fail("query must not run")),
    )
    reply = RecordingReply()
    db = FakeDB(
        [SimpleNamespace(knowledge_base_id=uuid.uuid4()) for _ in range(knowledge_base_count)]
    )
    assert service(reply).process(
        db,
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_provider_id="provider-a",
        event=event(),
    ) is False
    assert reply.calls == []
