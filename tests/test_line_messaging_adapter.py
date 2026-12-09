from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

import app.line_messaging_adapter as line_messaging_module
from app.answer_contract import AnswerStatus
from app.conversation_persistence import PersistedCitation, PersistedMessage, PersistedTurn
from app.line_messaging_adapter import (
    LineMessagingAdapter,
    LineMessagingError,
    _citation_text,
    _render_account_link_success,
    _truncate_utf16,
)
from app.models import LineChannelBinding, Tenant, secret_records

LineProviderOutcome = getattr(line_messaging_module, "LineProviderOutcome", None)


os.environ.setdefault("POSTGRES_PASSWORD", "test-only")


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)


class FakeDB:
    def __init__(self, binding: object | None) -> None:
        self.binding = binding
        self._in_transaction = True

    def rollback(self) -> None:
        self._in_transaction = False

    def scalar(self, statement: object) -> object | None:
        self._in_transaction = True
        return self.binding

    def in_transaction(self) -> bool:
        return self._in_transaction


class UncloseableTransactionDB(FakeDB):
    def __init__(self, binding: object, *, raises: bool) -> None:
        super().__init__(binding)
        self.raises = raises
        self.rollback_calls = 0

    def rollback(self) -> None:
        self.rollback_calls += 1
        if self.rollback_calls == 1:
            self._in_transaction = False
            return
        self._in_transaction = True
        if self.raises:
            raise RuntimeError("database detail must not escape")


class FakeSecretStore:
    def __init__(self, token: str) -> None:
        self.token = token
        self.calls: list[tuple[object, object]] = []

    def read(self, db: object, tenant_id: object, secret_ref: object) -> str:
        self.calls.append((tenant_id, secret_ref))
        return self.token


class SequenceClock:
    def __init__(self, *values: datetime) -> None:
        self._values = iter(values)

    def __call__(self) -> datetime:
        return next(self._values)


def install_link_token_sdk(
    monkeypatch: pytest.MonkeyPatch,
    *,
    result: object | BaseException,
) -> list[str]:
    calls: list[str] = []

    class FakeApiClient:
        def __init__(self, configuration: object) -> None:
            calls.append("client")

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class FakeMessagingApi:
        def __init__(self, client: object) -> None:
            pass

        def issue_link_token(self, user_id: str, **kwargs: object) -> object:
            calls.append("issue")
            if isinstance(result, BaseException):
                raise result
            return result

    monkeypatch.setattr(
        line_messaging_module,
        "Configuration",
        lambda **kwargs: SimpleNamespace(**kwargs),
    )
    monkeypatch.setattr(line_messaging_module, "ApiClient", FakeApiClient)
    monkeypatch.setattr(line_messaging_module, "MessagingApi", FakeMessagingApi)
    return calls


def persisted_turn(*, citations: bool = True) -> PersistedTurn:
    document_id = uuid.uuid4()
    version_id = uuid.uuid4()
    citation = PersistedCitation(
        citation_id=uuid.uuid4(),
        ordinal=1,
        document_id=document_id,
        document_version_id=version_id,
        source_id=None,
        locator={"kind": "pdf", "page": 12},
        display_snapshot={"document_title": "保固手冊.pdf"},
        source_snapshot={},
    )
    selected = (citation,) if citations else ()
    message = PersistedMessage(
        message_id=uuid.uuid4(),
        ordinal=2,
        role="ASSISTANT",
        content="保固期限為三年。",
        answer_status=AnswerStatus.ANSWERED if citations else AnswerStatus.DENIED,
        trace_id="a" * 32,
        created_at=datetime.now(timezone.utc),
        citations=selected,
    )
    return PersistedTurn(
        conversation_id=uuid.uuid4(),
        message=message,
        citations=selected,
    )


def test_line_citation_renders_docx_heading_without_internal_locator_json() -> None:
    citation = PersistedCitation(
        citation_id=uuid.uuid4(),
        ordinal=1,
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        source_id=None,
        locator={
            "kind": "docx",
            "heading_path": ["售後服務", "保固條件"],
            "block_start": 2,
            "block_end": 4,
        },
        display_snapshot={"document_title": "售後服務.docx"},
        source_snapshot={},
    )

    rendered = _citation_text(citation, 1)

    assert rendered == "[1] 售後服務.docx — 售後服務 > 保固條件"
    assert "block_end" not in rendered


def test_official_reply_uses_access_token_after_database_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import line_messaging_adapter as module

    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    access_ref = uuid.uuid4()
    db = FakeDB(SimpleNamespace(channel_access_token_ref=access_ref))
    store = FakeSecretStore("access-token-secret")
    observed: dict[str, object] = {}

    class FakeApiClient:
        def __init__(self, configuration: object) -> None:
            observed["configuration"] = configuration

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class FakeMessagingApi:
        def __init__(self, client: object) -> None:
            pass

        def reply_message_with_http_info(self, request: object) -> None:
            assert db.in_transaction() is False
            observed["request"] = request

    monkeypatch.setattr(module, "Configuration", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(module, "ApiClient", FakeApiClient)
    monkeypatch.setattr(module, "MessagingApi", FakeMessagingApi)

    LineMessagingAdapter(secret_store=store).reply(
        db,
        tenant_id=tenant_id,
        binding_id=binding_id,
        reply_token="reply-token-secret",
        turn=persisted_turn(),
    )

    assert store.calls == [(tenant_id, access_ref)]
    assert observed["configuration"].access_token == "access-token-secret"
    request = observed["request"]
    assert request.reply_token == "reply-token-secret"
    assert len(request.messages) == 2
    assert request.messages[0].text == "保固期限為三年。"
    assert "保固手冊.pdf" in request.messages[1].text
    assert "第 12 頁" in request.messages[1].text


@pytest.mark.parametrize("prefix", ["lalh1", "lalh2", "lald3"])
def test_official_sdk_issues_link_token_and_replies_with_opaque_product_cta(
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
) -> None:
    from app import line_messaging_adapter as module

    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    access_ref = uuid.uuid4()
    db = FakeDB(SimpleNamespace(channel_access_token_ref=access_ref))
    store = FakeSecretStore("access-token-secret")
    calls: list[tuple[str, object]] = []

    class FakeApiClient:
        def __init__(self, configuration: object) -> None:
            assert configuration.access_token == "access-token-secret"

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class FakeMessagingApi:
        def __init__(self, client: object) -> None:
            pass

        def issue_link_token(self, user_id: str, **kwargs: object) -> object:
            calls.append(("issue", (user_id, kwargs)))
            return SimpleNamespace(link_token="provider-link-token")

        def reply_message_with_http_info(self, request: object) -> None:
            calls.append(("reply", request))

    monkeypatch.setattr(module, "Configuration", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(module, "ApiClient", FakeApiClient)
    monkeypatch.setattr(module, "MessagingApi", FakeMessagingApi)

    adapter = LineMessagingAdapter(secret_store=store)
    issued = adapter.issue_account_link_token(
        db,
        tenant_id=tenant_id,
        binding_id=binding_id,
        line_user_id="U" + ("a" * 32),
    )
    product_uri = "https://ai-box.example/line/account-link#handoff=" + prefix + ".v1." + ("A" * 700)
    adapter.reply_account_link_cta(
        db,
        tenant_id=tenant_id,
        binding_id=binding_id,
        reply_token="reply-token-secret",
        product_uri=product_uri,
    )

    assert issued.value == "provider-link-token"
    assert repr(issued) == "IssuedLineLinkToken(<redacted>)"
    assert calls[0][0] == "issue"
    assert calls[0][1][0] == "U" + ("a" * 32)
    reply_request = calls[1][1]
    assert reply_request.reply_token == "reply-token-secret"
    assert len(reply_request.messages) == 1
    message = reply_request.messages[0]
    assert message.type == "template"
    assert message.template.type == "buttons"
    assert len(message.template.actions) == 1
    action = message.template.actions[0]
    assert action.type == "uri"
    assert action.label == "連結 AI Box 帳號"
    assert action.uri == product_uri
    assert product_uri not in message.alt_text
    assert product_uri not in message.template.text


@pytest.mark.parametrize("product_uri", [
    "http://ai-box.example/line/account-link#handoff=lald3.v1.opaque",
    "https://ai-box.example/line/account-link",
    "https://ai-box.example/line/account-link#handoff=" + ("A" * 1000),
])
def test_account_link_cta_rejects_invalid_uri_before_secret_or_provider_access(
    product_uri: str,
) -> None:
    store = FakeSecretStore("access-token-secret")
    adapter = LineMessagingAdapter(secret_store=store)
    with pytest.raises(LineMessagingError):
        adapter.reply_account_link_cta(
            FakeDB(SimpleNamespace(channel_access_token_ref=uuid.uuid4())),
            tenant_id=uuid.uuid4(), binding_id=uuid.uuid4(),
            reply_token="reply-token-secret", product_uri=product_uri,
        )
    assert store.calls == []


def test_v2_provider_outcome_is_closed_and_issued_token_is_secret_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert LineProviderOutcome is not None
    reservation_at = datetime(2026, 9, 15, 1, 0, tzinfo=timezone.utc)
    request_started_at = reservation_at + timedelta(seconds=4, microseconds=999_999)
    response_received_at = reservation_at + timedelta(seconds=7, microseconds=999_999)
    calls = install_link_token_sdk(
        monkeypatch,
        result=SimpleNamespace(link_token="provider-v2-token-secret"),
    )
    db = FakeDB(SimpleNamespace(channel_access_token_ref=uuid.uuid4()))
    outcome = LineMessagingAdapter(
        secret_store=FakeSecretStore("access-token-secret"),
        clock=SequenceClock(request_started_at, response_received_at),
    ).issue_account_link_token_v2(
        db,
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_user_id="U" + ("a" * 32),
        reservation_at=reservation_at,
    )

    assert outcome.outcome is LineProviderOutcome.ISSUED
    assert outcome.token.value == "provider-v2-token-secret"
    assert outcome.request_started_at == request_started_at
    assert outcome.response_received_at == response_received_at
    assert "provider-v2-token-secret" not in repr(outcome)
    assert calls == ["client", "issue"]


@pytest.mark.parametrize(
    ("request_offset", "expected"),
    [
        (timedelta(seconds=5, microseconds=-1), "ISSUED"),
        (timedelta(seconds=5), "REJECTED_NO_SIDE_EFFECT"),
    ],
)
def test_v2_request_start_deadline_is_strict_and_pre_call(
    monkeypatch: pytest.MonkeyPatch,
    request_offset: timedelta,
    expected: str,
) -> None:
    reservation_at = datetime(2026, 9, 15, 1, 0, tzinfo=timezone.utc)
    request_started_at = reservation_at + request_offset
    clock_values = [request_started_at]
    if expected == "ISSUED":
        clock_values.append(reservation_at + timedelta(seconds=7))
    calls = install_link_token_sdk(
        monkeypatch,
        result=SimpleNamespace(link_token="provider-token"),
    )
    outcome = LineMessagingAdapter(
        secret_store=FakeSecretStore("access-token-secret"),
        clock=SequenceClock(*clock_values),
    ).issue_account_link_token_v2(
        FakeDB(SimpleNamespace(channel_access_token_ref=uuid.uuid4())),
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_user_id="U" + ("b" * 32),
        reservation_at=reservation_at,
    )

    assert outcome.outcome.value == expected
    assert (outcome.token is not None) is (expected == "ISSUED")
    assert calls == (["client", "issue"] if expected == "ISSUED" else ["client"])


@pytest.mark.parametrize(
    "failure",
    [RuntimeError("sdk"), TimeoutError("timeout"), asyncio.CancelledError()],
)
def test_v2_any_exception_after_network_boundary_is_unknown_without_retry(
    monkeypatch: pytest.MonkeyPatch,
    failure: BaseException,
) -> None:
    reservation_at = datetime(2026, 9, 15, 1, 0, tzinfo=timezone.utc)
    calls = install_link_token_sdk(monkeypatch, result=failure)
    outcome = LineMessagingAdapter(
        secret_store=FakeSecretStore("access-token-secret"),
        clock=SequenceClock(reservation_at + timedelta(seconds=1)),
    ).issue_account_link_token_v2(
        FakeDB(SimpleNamespace(channel_access_token_ref=uuid.uuid4())),
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_user_id="U" + ("c" * 32),
        reservation_at=reservation_at,
    )

    assert outcome.outcome is LineProviderOutcome.UNKNOWN
    assert outcome.token is None
    assert outcome.request_started_at is None
    assert outcome.response_received_at is None
    assert calls == ["client", "issue"]


def test_v2_late_provider_token_is_discarded_at_exact_acceptance_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reservation_at = datetime(2026, 9, 15, 1, 0, tzinfo=timezone.utc)
    calls = install_link_token_sdk(
        monkeypatch,
        result=SimpleNamespace(link_token="late-provider-token-secret"),
    )
    outcome = LineMessagingAdapter(
        secret_store=FakeSecretStore("access-token-secret"),
        clock=SequenceClock(
            reservation_at + timedelta(seconds=1),
            reservation_at + timedelta(seconds=8),
        ),
    ).issue_account_link_token_v2(
        FakeDB(SimpleNamespace(channel_access_token_ref=uuid.uuid4())),
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_user_id="U" + ("d" * 32),
        reservation_at=reservation_at,
    )

    assert outcome.outcome is LineProviderOutcome.UNKNOWN
    assert outcome.token is None
    assert outcome.request_started_at is None
    assert outcome.response_received_at is None
    assert "late-provider-token-secret" not in repr(outcome)
    assert calls == ["client", "issue"]


@pytest.mark.parametrize("pre_call_failure", ["validation", "access", "config"])
def test_v2_deterministic_pre_call_failure_is_rejected_without_network(
    monkeypatch: pytest.MonkeyPatch,
    pre_call_failure: str,
) -> None:
    reservation_at = datetime(2026, 9, 15, 1, 0, tzinfo=timezone.utc)
    calls: list[object] = []

    class ForbiddenApiClient:
        def __init__(self, configuration: object) -> None:
            calls.append(configuration)

    monkeypatch.setattr(line_messaging_module, "ApiClient", ForbiddenApiClient)
    if pre_call_failure == "config":
        monkeypatch.setattr(
            line_messaging_module,
            "Configuration",
            lambda **kwargs: (_ for _ in ()).throw(ValueError("config")),
        )
    db = FakeDB(
        None
        if pre_call_failure == "access"
        else SimpleNamespace(channel_access_token_ref=uuid.uuid4())
    )
    outcome = LineMessagingAdapter(
        secret_store=FakeSecretStore("access-token-secret"),
        clock=SequenceClock(reservation_at + timedelta(seconds=1)),
    ).issue_account_link_token_v2(
        db,
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_user_id=("invalid" if pre_call_failure == "validation" else "U" + ("e" * 32)),
        reservation_at=reservation_at,
    )

    assert outcome.outcome is LineProviderOutcome.REJECTED_NO_SIDE_EFFECT
    assert outcome.token is None
    assert outcome.request_started_at is None
    assert outcome.response_received_at is None
    assert calls == []


def test_v2_trusted_clock_samples_tightly_bracket_actual_provider_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reservation_at = datetime(2026, 9, 15, 1, 0, tzinfo=timezone.utc)
    events: list[str] = []
    times = iter(
        [
            reservation_at + timedelta(seconds=1),
            reservation_at + timedelta(seconds=2),
        ]
    )

    def clock() -> datetime:
        events.append("clock")
        return next(times)

    class FakeApiClient:
        def __init__(self, configuration: object) -> None:
            events.append("client_init")

        def __enter__(self):
            events.append("client_enter")
            return self

        def __exit__(self, *args: object) -> None:
            events.append("client_exit")
            return None

    class FakeMessagingApi:
        def __init__(self, client: object) -> None:
            events.append("api_init")

        def issue_link_token(self, user_id: str, **kwargs: object) -> object:
            events.append("issue")
            return SimpleNamespace(link_token="provider-token")

    monkeypatch.setattr(
        line_messaging_module,
        "Configuration",
        lambda **kwargs: SimpleNamespace(**kwargs),
    )
    monkeypatch.setattr(line_messaging_module, "ApiClient", FakeApiClient)
    monkeypatch.setattr(line_messaging_module, "MessagingApi", FakeMessagingApi)
    outcome = LineMessagingAdapter(
        secret_store=FakeSecretStore("access-token-secret"),
        clock=clock,
    ).issue_account_link_token_v2(
        FakeDB(SimpleNamespace(channel_access_token_ref=uuid.uuid4())),
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_user_id="U" + ("f" * 32),
        reservation_at=reservation_at,
    )

    assert outcome.outcome is LineProviderOutcome.ISSUED
    assert events == [
        "client_init",
        "client_enter",
        "api_init",
        "clock",
        "issue",
        "clock",
        "client_exit",
    ]


def test_official_sdk_replies_with_generic_account_link_required_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import line_messaging_adapter as module

    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    access_ref = uuid.uuid4()
    db = FakeDB(SimpleNamespace(channel_access_token_ref=access_ref))
    store = FakeSecretStore("access-token-secret")
    observed: dict[str, object] = {}

    class FakeApiClient:
        def __init__(self, configuration: object) -> None:
            assert configuration.access_token == "access-token-secret"

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class FakeMessagingApi:
        def __init__(self, client: object) -> None:
            pass

        def reply_message_with_http_info(self, request: object) -> None:
            assert db.in_transaction() is False
            observed["request"] = request

    monkeypatch.setattr(module, "Configuration", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(module, "ApiClient", FakeApiClient)
    monkeypatch.setattr(module, "MessagingApi", FakeMessagingApi)

    LineMessagingAdapter(secret_store=store).reply_unlinked_account_prompt(
        db,
        tenant_id=tenant_id,
        binding_id=binding_id,
        reply_token="reply-token-secret",
    )

    assert store.calls == [(tenant_id, access_ref)]
    request = observed["request"]
    assert request.reply_token == "reply-token-secret"
    assert len(request.messages) == 1
    assert request.messages[0].text == (
        "LINE 帳號尚未連結，請傳送「連結帳號」後依指示完成連結。"
    )


def test_account_link_success_names_the_verified_ai_box_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import line_messaging_adapter as module

    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    access_ref = uuid.uuid4()
    db = FakeDB(SimpleNamespace(channel_access_token_ref=access_ref))
    store = FakeSecretStore("access-token-secret")
    observed: dict[str, object] = {}

    class FakeApiClient:
        def __init__(self, configuration: object) -> None:
            assert configuration.access_token == "access-token-secret"

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class FakeMessagingApi:
        def __init__(self, client: object) -> None:
            pass

        def reply_message_with_http_info(self, request: object) -> None:
            assert db.in_transaction() is False
            observed["request"] = request

    monkeypatch.setattr(module, "Configuration", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(module, "ApiClient", FakeApiClient)
    monkeypatch.setattr(module, "MessagingApi", FakeMessagingApi)

    LineMessagingAdapter(secret_store=store).reply_account_link_success(
        db,
        tenant_id=tenant_id,
        binding_id=binding_id,
        reply_token="reply-token-secret",
        account_display_name="  Kevin\t Chen  ",
    )

    assert store.calls == [(tenant_id, access_ref)]
    request = observed["request"]
    assert request.reply_token == "reply-token-secret"
    assert request.messages[0].text == (
        "LINE 帳號已連結至 AI Box 帳號「Kevin Chen」。現在可以直接詢問公司資料。"
    )


def test_account_link_success_display_name_is_bounded_and_escaped() -> None:
    assert _render_account_link_success(' Kevin \\ 「業務」 ') == (
        "LINE 帳號已連結至 AI Box 帳號「Kevin \\\\ \\「業務\\」」。"
        "現在可以直接詢問公司資料。"
    )

    for invalid in ("", "   ", "x" * 201, "Kevin\u202eAdmin", "Kevin\x00Admin"):
        with pytest.raises(LineMessagingError):
            _render_account_link_success(invalid)


def test_direct_link_named_success_push_uses_same_binding_and_stable_retry_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    access_ref = uuid.uuid4()
    retry_key = uuid.uuid4()
    line_user_id = "U" + "a" * 32
    db = FakeDB(SimpleNamespace(channel_access_token_ref=access_ref))
    store = FakeSecretStore("access-token-secret")
    observed: dict[str, object] = {}

    class FakeApiClient:
        def __init__(self, configuration: object) -> None:
            observed["access_token"] = configuration.access_token

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class FakeMessagingApi:
        def __init__(self, client: object) -> None:
            pass

        def push_message_with_http_info(self, request: object, **kwargs: object) -> None:
            assert db.in_transaction() is False
            observed["request"] = request
            observed["kwargs"] = kwargs

    monkeypatch.setattr(line_messaging_module, "Configuration", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(line_messaging_module, "ApiClient", FakeApiClient)
    monkeypatch.setattr(line_messaging_module, "MessagingApi", FakeMessagingApi)

    LineMessagingAdapter(secret_store=store).push_account_link_success(
        db,
        tenant_id=tenant_id,
        binding_id=binding_id,
        line_user_id=line_user_id,
        account_display_name=" Kevin Chen ",
        retry_key=retry_key,
    )

    assert store.calls == [(tenant_id, access_ref)]
    assert observed["access_token"] == "access-token-secret"
    assert observed["request"].to == line_user_id
    assert observed["request"].messages[0].text == (
        "LINE 帳號已連結至 AI Box 帳號「Kevin Chen」。現在可以直接詢問公司資料。"
    )
    assert observed["kwargs"] == {"x_line_retry_key": str(retry_key)}


def test_direct_link_push_treats_provider_retry_key_409_as_already_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from linebot.v3.messaging.exceptions import ApiException

    class FakeApiClient:
        def __init__(self, configuration: object) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class FakeMessagingApi:
        def __init__(self, client: object) -> None:
            pass

        def push_message_with_http_info(self, request: object, **kwargs: object) -> None:
            error = ApiException(status=409, reason="Conflict")
            error.headers = {"x-line-accepted-request-id": "accepted-123"}
            raise error

    monkeypatch.setattr(line_messaging_module, "ApiClient", FakeApiClient)
    monkeypatch.setattr(line_messaging_module, "MessagingApi", FakeMessagingApi)
    LineMessagingAdapter(secret_store=FakeSecretStore("access-token-secret")).push_account_link_success(
        FakeDB(SimpleNamespace(channel_access_token_ref=uuid.uuid4())),
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_user_id="U" + "a" * 32,
        account_display_name="Kevin Chen",
        retry_key=uuid.uuid4(),
    )


def test_direct_link_push_rejects_invalid_destination_and_name_before_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        line_messaging_module,
        "MessagingApi",
        lambda client: pytest.fail("provider must not be called"),
    )
    adapter = LineMessagingAdapter(secret_store=FakeSecretStore("secret"))
    base = {
        "tenant_id": uuid.uuid4(),
        "binding_id": uuid.uuid4(),
        "line_user_id": "U" + "a" * 32,
        "account_display_name": "Kevin",
        "retry_key": uuid.uuid4(),
    }
    for override in (
        {"line_user_id": "not-a-line-subject"},
        {"account_display_name": "Kevin\u202eAdmin"},
        {"retry_key": "not-a-uuid"},
    ):
        with pytest.raises(LineMessagingError):
            adapter.push_account_link_success(FakeDB(None), **(base | override))


def test_account_link_success_with_an_invalid_name_returns_an_availability_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    replies: list[dict[str, object]] = []

    def capture_reply(self, db: object, **kwargs: object) -> None:
        replies.append(kwargs)

    monkeypatch.setattr(LineMessagingAdapter, "_reply_text", capture_reply)
    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()

    LineMessagingAdapter(secret_store=FakeSecretStore("secret")).reply_account_link_success(
        FakeDB(None),
        tenant_id=tenant_id,
        binding_id=binding_id,
        reply_token="reply-token",
        account_display_name="AI Box\u202e管理員",
    )

    assert replies == [
        {
            "tenant_id": tenant_id,
            "binding_id": binding_id,
            "reply_token": "reply-token",
            "text": "LINE 帳號連結服務暫時無法使用，請稍後再試。",
        }
    ]


def test_legacy_generic_account_link_success_status_is_not_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        LineMessagingAdapter,
        "_reply_text",
        lambda *args, **kwargs: None,
    )

    with pytest.raises(LineMessagingError):
        LineMessagingAdapter(
            secret_store=FakeSecretStore("secret")
        ).reply_account_link_status(
            FakeDB(None),
            tenant_id=uuid.uuid4(),
            binding_id=uuid.uuid4(),
            reply_token="reply-token",
            text="LINE 帳號已完成連結。",
        )


def test_missing_access_token_binding_fails_with_secret_safe_error() -> None:
    with pytest.raises(LineMessagingError) as exc_info:
        LineMessagingAdapter(secret_store=FakeSecretStore("secret")).reply(
            FakeDB(None),
            tenant_id=uuid.uuid4(),
            binding_id=uuid.uuid4(),
            reply_token="reply-token-secret",
            turn=persisted_turn(),
        )
    rendered = f"{exc_info.value!s} {exc_info.value!r}"
    assert "reply-token" not in rendered
    assert "secret" not in rendered


@pytest.mark.parametrize("rollback_raises", [False, True])
def test_unclosed_access_token_transaction_never_calls_line_network(
    monkeypatch: pytest.MonkeyPatch,
    rollback_raises: bool,
) -> None:
    from app import line_messaging_adapter as module

    access_ref = uuid.uuid4()
    db = UncloseableTransactionDB(
        SimpleNamespace(channel_access_token_ref=access_ref),
        raises=rollback_raises,
    )
    network_calls: list[object] = []

    class ForbiddenApiClient:
        def __init__(self, configuration: object) -> None:
            network_calls.append(configuration)

    monkeypatch.setattr(module, "ApiClient", ForbiddenApiClient)

    with pytest.raises(LineMessagingError) as exc_info:
        LineMessagingAdapter(secret_store=FakeSecretStore("access-token-secret")).reply(
            db,
            tenant_id=uuid.uuid4(),
            binding_id=uuid.uuid4(),
            reply_token="reply-token-secret",
            turn=persisted_turn(),
        )

    assert network_calls == []
    rendered = f"{exc_info.value!s} {exc_info.value!r}"
    assert "access-token-secret" not in rendered
    assert "reply-token-secret" not in rendered
    assert "database detail" not in rendered


def test_utf16_truncation_respects_provider_limit_and_surrogate_boundary() -> None:
    value = ("a" * 4_998) + "😀" + "tail"
    truncated = _truncate_utf16(value)
    assert len(truncated.encode("utf-16-le")) // 2 <= 5_000
    assert truncated.endswith("…")
    truncated.encode("utf-16-le").decode("utf-16-le")


@pytest.fixture
def database_session() -> Session:
    if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
        pytest.skip("database integration requires RUN_DATABASE_INTEGRATION=1")
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        yield session
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


class RecordingDatabaseSecretStore:
    def __init__(self) -> None:
        self.calls: list[tuple[object, object]] = []

    def read(self, db: Session, tenant_id: object, secret_ref: object) -> str:
        assert db.in_transaction() is True
        self.calls.append((tenant_id, secret_ref))
        return "database-access-token"


def seed_binding(
    session: Session,
    *,
    access_type: str = "LINE_CHANNEL_ACCESS_TOKEN",
    access_status: str = "ACTIVE",
) -> dict[str, object]:
    now = datetime.now(timezone.utc)
    tenant = Tenant(name="Tenant A", status="ACTIVE")
    other_tenant = Tenant(name="Tenant B", status="ACTIVE")
    session.add_all([tenant, other_tenant])
    session.flush()
    channel_secret_ref = uuid.uuid4()
    access_token_ref = uuid.uuid4()
    common = {
        "status": "ACTIVE",
        "key_version": "v1",
        "ciphertext": b"fixture",
        "data_nonce": b"fixture",
        "wrapped_dek": b"fixture",
        "wrap_nonce": b"fixture",
        "created_at": now,
        "updated_at": now,
    }
    session.execute(
        secret_records.insert(),
        [
            {
                **common,
                "secret_id": channel_secret_ref,
                "tenant_id": tenant.tenant_id,
                "secret_type": "LINE_CHANNEL_SECRET",
            },
            {
                **common,
                "secret_id": access_token_ref,
                "tenant_id": tenant.tenant_id,
                "secret_type": access_type,
                "status": access_status,
            },
        ],
    )
    binding = LineChannelBinding(
        tenant_id=tenant.tenant_id,
        line_provider_id="provider-a",
        line_channel_id="channel-a",
        line_destination=f"U{9:032x}",
        channel_secret_ref=channel_secret_ref,
        channel_access_token_ref=access_token_ref,
        status="ACTIVE",
        last_validated_at=now,
    )
    session.add(binding)
    session.commit()
    return locals()


def install_recording_sdk(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
) -> list[object]:
    from app import line_messaging_adapter as module

    requests: list[object] = []

    class FakeApiClient:
        def __init__(self, configuration: object) -> None:
            self.configuration = configuration

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class FakeMessagingApi:
        def __init__(self, client: object) -> None:
            self.client = client

        def reply_message_with_http_info(self, request: object) -> None:
            assert session.in_transaction() is False
            requests.append(request)

    monkeypatch.setattr(module, "ApiClient", FakeApiClient)
    monkeypatch.setattr(module, "MessagingApi", FakeMessagingApi)
    return requests


def test_database_access_token_lookup_is_exact_and_network_is_outside_transaction(
    monkeypatch: pytest.MonkeyPatch,
    database_session: Session,
) -> None:
    data = seed_binding(database_session)
    store = RecordingDatabaseSecretStore()
    requests = install_recording_sdk(monkeypatch, database_session)

    LineMessagingAdapter(secret_store=store).reply(
        database_session,
        tenant_id=data["tenant"].tenant_id,
        binding_id=data["binding"].binding_id,
        reply_token="reply-token",
        turn=persisted_turn(),
    )

    assert store.calls == [
        (data["tenant"].tenant_id, data["access_token_ref"]),
    ]
    assert len(requests) == 1
    assert len(requests[0].messages) == 2


@pytest.mark.parametrize(
    "invalid_case",
    ["WRONG_TYPE", "INACTIVE", "WRONG_TENANT", "WRONG_BINDING"],
)
def test_database_access_token_lookup_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    database_session: Session,
    invalid_case: str,
) -> None:
    data = seed_binding(
        database_session,
        access_type=(
            "LINE_CHANNEL_SECRET"
            if invalid_case == "WRONG_TYPE"
            else "LINE_CHANNEL_ACCESS_TOKEN"
        ),
        access_status="RETIRED" if invalid_case == "INACTIVE" else "ACTIVE",
    )
    store = RecordingDatabaseSecretStore()
    requests = install_recording_sdk(monkeypatch, database_session)
    tenant_id = (
        data["other_tenant"].tenant_id
        if invalid_case == "WRONG_TENANT"
        else data["tenant"].tenant_id
    )
    binding_id = (
        uuid.uuid4()
        if invalid_case == "WRONG_BINDING"
        else data["binding"].binding_id
    )

    with pytest.raises(LineMessagingError):
        LineMessagingAdapter(secret_store=store).reply(
            database_session,
            tenant_id=tenant_id,
            binding_id=binding_id,
            reply_token="reply-token",
            turn=persisted_turn(),
        )

    assert store.calls == []
    assert requests == []
