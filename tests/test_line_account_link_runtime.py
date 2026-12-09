from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest

import app.line_account_link_confirmation as confirmation_module
import app.line_account_link_runtime as runtime_module
from app.auth import ExternalIdentity
from app.line_account_link_handoff import (
    BrowserHandoffPayload,
    RedirectTicketPayload,
    SealedEnvelope,
    BrowserHandoffV2Payload,
    V2SealedEnvelope,
)
from app.line_account_link_runtime import (
    BackwardClockGuard,
    LineAccountLinkRuntime,
    _run_product_operation,
    line_account_link_capability_state,
)
from app.line_account_link_intent_service import (
    LineAccountLinkIntentSnapshot,
    ProviderCallAuthorization,
    ProviderCallDisposition,
    ProviderSessionCommitDisposition,
    ProviderSessionCommitResult,
)
from app.line_messaging_adapter import (
    IssuedLineLinkToken,
    LineProviderOutcome,
    LineProviderOutcomeResult,
)
from app.line_account_link_service import (
    LineAccountLinkChallenge,
    LineAccountLinkError,
    LineAccountLinkErrorCode,
)


NOW = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
FLOW_ID = "AAECAwQFBgcICQoLDA0ODw"
BINDING_ID = UUID("01234567-89ab-4cde-8f01-23456789abcd")
SESSION_ID = UUID("12345678-9abc-4def-8012-3456789abcde")
RAW_NONCE = "ICEiIyQlJicoKSorLC0uLzAxMjM0NTY3ODk6Ozw9Pj8"
IDENTITY = ExternalIdentity(
    provider="KEYCLOAK",
    issuer="https://id.example.test/realms/aibox",
    subject="subject-1",
    username="user",
    email="user@example.test",
    assurance="STANDARD",
)


def settings(**overrides):
    values = {
        "deployment_mode": "CUSTOMER_OWNED_CLOUD_PRIVATE",
        "deployment_environment": "TEST",
        "ai_box_public_origin": "https://box.example.test",
        "line_handoff_enabled": False,
        "line_account_link_issuer_mode": "V1",
        "line_handoff_v2_key_version": None,
        "line_handoff_v2_recovery_generation": None,
        "ai_box_line_handoff_key_policy_json": '{"v1":null}',
        "line_handoff_recovery_not_before": 0,
        "keycloak_jwks_url": "https://id.example.test/realms/aibox/protocol/openid-connect/certs",
        "keycloak_issuer": "https://id.example.test/realms/aibox",
        "keycloak_audience": "ai-box-web",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.parametrize(
    ("issuer_mode", "key_version", "generation", "initiator_expected"),
    [
        ("V1", None, None, True),
        ("V2", "v1", 7, True),
        ("DRAIN", "v1", 7, True),
    ],
)
def test_runtime_build_is_single_issuer_point_and_composes_dual_readers(
    monkeypatch: pytest.MonkeyPatch,
    issuer_mode: str,
    key_version: str | None,
    generation: int | None,
    initiator_expected: bool,
) -> None:
    captured: list[dict[str, object]] = []

    class Codec:
        def subject_commitment_v2(self, **kwargs: object) -> str:
            return "a" * 64

    def build_codec(cls, **kwargs):
        captured.append(kwargs)
        return Codec()

    monkeypatch.setattr(
        runtime_module.LineAccountLinkHandoffCodec,
        "build",
        classmethod(build_codec),
    )
    runtime = LineAccountLinkRuntime.build(
        settings=settings(
            line_account_link_issuer_mode=issuer_mode,
            line_handoff_v2_key_version=key_version,
            line_handoff_v2_recovery_generation=generation,
        ),
        clock=lambda: NOW,
        master_key_provider=FakeMasterKeyProvider(),
        jwks_cache_builder=lambda _: FakeJwksCache(),
        session_factory=lambda: SimpleNamespace(),
    )

    assert len(captured) == 1
    assert captured[0]["v2_key_version"] == key_version
    assert captured[0]["v2_recovery_generation"] == generation
    assert runtime.issuer_mode == issuer_mode
    assert (runtime.initiator is not None) is initiator_expected
    if runtime.initiator is not None:
        assert runtime.initiator.issuer_mode == issuer_mode


def test_v2_runtime_injects_only_narrow_transaction_callbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class Codec:
        def subject_commitment_v2(self, **kwargs: object) -> str:
            return "a" * 64

    def build_codec(cls, **kwargs):
        return Codec()

    class Handler:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(
        runtime_module.LineAccountLinkHandoffCodec,
        "build",
        classmethod(build_codec),
    )
    monkeypatch.setattr(runtime_module, "LineAccountLinkGatewayHandler", Handler)
    runtime = LineAccountLinkRuntime.build(
        settings=settings(
            line_handoff_enabled=True,
            line_account_link_issuer_mode="V2",
            line_handoff_v2_key_version="v1",
            line_handoff_v2_recovery_generation=7,
        ),
        clock=lambda: NOW,
        master_key_provider=FakeMasterKeyProvider(),
        jwks_cache_builder=lambda _: FakeJwksCache(),
        session_factory=lambda: SimpleNamespace(),
    )
    assert runtime.handler is not None
    for name in (
        "activate_v2",
        "inspect_v2",
        "cancel_v2",
        "confirm_once_v2",
        "commit_redirect_v2",
    ):
        assert callable(captured[name])


@pytest.mark.parametrize("issuer_mode", ["V1", "V2", "V3"])
def test_direct_activation_runtime_dispatch_and_authority(
    monkeypatch: pytest.MonkeyPatch, issuer_mode: str,
) -> None:
    import hashlib
    captured = {}
    calls = []
    class Codec:
        def subject_commitment_v2(self, **kwargs):
            return "a" * 64
    monkeypatch.setattr(runtime_module.LineAccountLinkHandoffCodec, "build",
                        classmethod(lambda cls, **kwargs: Codec()))
    monkeypatch.setattr(runtime_module, "LineAccountLinkGatewayHandler",
                        lambda **kwargs: captured.update(kwargs) or SimpleNamespace())
    marker = object()
    monkeypatch.setattr(runtime_module.LineAccountLinkIntentService, "activate_direct_window",
                        lambda self, db, **kwargs: calls.append((db, kwargs)) or marker)
    class Session:
        def close(self):
            calls.append("close")
    session = Session()
    LineAccountLinkRuntime.build(
        settings=settings(line_handoff_enabled=True, line_account_link_issuer_mode=issuer_mode,
                          line_handoff_v2_key_version="v1", line_handoff_v2_recovery_generation=7),
        clock=lambda: NOW, master_key_provider=FakeMasterKeyProvider(),
        jwks_cache_builder=lambda _: FakeJwksCache(), session_factory=lambda: session,
    )
    callback = captured["activate_direct"]
    if issuer_mode != "V3":
        assert callback is None
        return
    payload = SimpleNamespace(tenant_id=str(SESSION_ID), binding_id=str(BINDING_ID),
                              intent_id=str(SESSION_ID), handoff_id="A" * 22,
                              recovery_generation=7)
    assert callback(payload) is marker
    assert calls == [(session, {
        "tenant_id": SESSION_ID, "binding_id": BINDING_ID,
        "handoff_digest": hashlib.sha256(payload.handoff_id.encode("ascii")).hexdigest(),
        "trusted_current_generation": 7,
    }), "close"]
    payload.recovery_generation = 8
    with pytest.raises(runtime_module.LineAccountLinkIntentError):
        callback(payload)
    assert len(calls) == 2


def test_v3_runtime_wires_authenticated_direct_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class Codec:
        def subject_commitment_v2(self, **kwargs: object) -> str:
            return "a" * 64

    monkeypatch.setattr(
        runtime_module.LineAccountLinkHandoffCodec,
        "build",
        classmethod(lambda cls, **kwargs: Codec()),
    )
    monkeypatch.setattr(
        runtime_module,
        "LineAccountLinkGatewayHandler",
        lambda **kwargs: captured.update(kwargs) or SimpleNamespace(),
    )
    LineAccountLinkRuntime.build(
        settings=settings(
            line_handoff_enabled=True,
            line_account_link_issuer_mode="V3",
            line_handoff_v2_key_version="v1",
            line_handoff_v2_recovery_generation=7,
        ),
        clock=lambda: NOW,
        master_key_provider=FakeMasterKeyProvider(),
        jwks_cache_builder=lambda _: FakeJwksCache(),
        session_factory=lambda: SimpleNamespace(),
    )

    assert callable(captured["complete_direct"])


@pytest.mark.parametrize("provider_failure,already_sent", ((False, False), (True, False), (False, True)))
def test_v3_completion_closes_product_before_push_and_preserves_commit(monkeypatch, provider_failure, already_sent):
    captured = {}
    calls = []
    sessions = []
    class Session:
        def __init__(self):
            self.closed = False
        def close(self):
            self.closed = True
        def rollback(self):
            pass
    def factory():
        session = Session()
        sessions.append(session)
        return session
    class Codec:
        def subject_commitment_v2(self, **kwargs):
            return "a" * 64
    monkeypatch.setattr(runtime_module.LineAccountLinkHandoffCodec, "build", classmethod(lambda cls, **kwargs: Codec()))
    monkeypatch.setattr(runtime_module, "LineAccountLinkGatewayHandler", lambda **kwargs: captured.update(kwargs) or SimpleNamespace())
    context = SimpleNamespace(tenant=SimpleNamespace(tenant_id=SESSION_ID), user=SimpleNamespace(user_id=BINDING_ID), membership=SimpleNamespace(membership_id=SESSION_ID))
    monkeypatch.setattr(runtime_module, "_resolve_detached_context", lambda **kwargs: context)
    committed = SimpleNamespace(account_display_name="Original name")
    task = SimpleNamespace(line_user_id="U0123456789abcdef0123456789abcdef", account_display_name="Original name", retry_key=UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"))
    def complete(_self, db, **kwargs):
        calls.append(("complete", kwargs))
        return committed
    def pending(_self, db, **kwargs):
        assert sessions[0].closed
        calls.append(("pending", kwargs))
        return None if already_sent else task
    def push(_self, db, **kwargs):
        assert sessions[0].closed and sessions[1].closed
        calls.append(("push", kwargs))
        if provider_failure:
            raise RuntimeError("Provider unavailable")
    def sent(_self, db, **kwargs):
        assert sessions[2].closed
        calls.append(("sent", kwargs))
    monkeypatch.setattr(runtime_module.LineAccountLinkIntentService, "complete_direct", complete)
    monkeypatch.setattr(runtime_module.LineAccountLinkIntentService, "pending_direct_notification", pending)
    monkeypatch.setattr(runtime_module.LineAccountLinkIntentService, "mark_direct_notification_sent", sent)
    monkeypatch.setattr(runtime_module.LineMessagingAdapter, "push_account_link_success", push)
    LineAccountLinkRuntime.build(settings=settings(line_handoff_enabled=True, line_account_link_issuer_mode="V3", line_handoff_v2_key_version="v1", line_handoff_v2_recovery_generation=7), clock=lambda: NOW, master_key_provider=FakeMasterKeyProvider(), jwks_cache_builder=lambda _: FakeJwksCache(), session_factory=factory)
    payload = SimpleNamespace(tenant_id=str(SESSION_ID), binding_id=str(BINDING_ID), intent_id=str(SESSION_ID), handoff_id="A" * 22, recovery_generation=7, issuer="line:provider:LINE", line_user_id=task.line_user_id)
    assert captured["complete_direct"](IDENTITY, payload, FLOW_ID) is committed
    assert [name for name, _ in calls] == (["complete", "pending"] if already_sent else ["complete", "pending", "push"] if provider_failure else ["complete", "pending", "push", "sent"])
    assert calls[0][1]["target_user_id"] == context.user.user_id
    assert calls[0][1]["target_membership_id"] == context.membership.membership_id
    if not already_sent:
        assert calls[2][1]["binding_id"] == BINDING_ID
        assert calls[2][1]["retry_key"] == task.retry_key
    assert all(session.closed for session in sessions)
    before = len(calls)
    payload.recovery_generation = 8
    with pytest.raises(runtime_module.LineAccountLinkIntentError):
        captured["complete_direct"](IDENTITY, payload, FLOW_ID)
    payload.recovery_generation = 7
    context.tenant.tenant_id = BINDING_ID
    with pytest.raises(runtime_module.LineAccountLinkIntentError):
        captured["complete_direct"](IDENTITY, payload, FLOW_ID)
    assert len(calls) == before


def test_v2_runtime_gateway_targets_initial_browser_and_rejects_changed_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = UUID("11111111-1111-4111-8111-111111111111")
    user_id = UUID("44444444-4444-4444-8444-444444444444")
    membership_id = UUID("55555555-5555-4555-8555-555555555555")
    intent_id = UUID("33333333-3333-4333-8333-333333333333")
    browser = BrowserHandoffV2Payload(
        tenant_id=str(tenant_id), binding_id=str(BINDING_ID), intent_id=str(intent_id),
        recovery_generation=7, issuer="line:provider:LINE", handoff_id="A" * 43,
        line_user_id="U0123456789abcdef0123456789abcdef", flow_id=FLOW_ID,
        target_user_id=None, target_membership_id=None,
        created_at="2030-01-02T02:54:05.000000Z",
        ready_at="2030-01-02T02:59:05.000000Z",
        human_expires_at="2030-01-02T04:04:05.000000Z",
        issued_at="2030-01-02T02:59:05.000000Z",
        expires_at="2030-01-02T05:05:38.000000Z",
    )
    sealed: list[BrowserHandoffV2Payload] = []

    class Codec:
        def subject_commitment_v2(self, **_kwargs: object) -> str:
            return "a" * 64

        def open_browser_v2(self, _token: str) -> BrowserHandoffV2Payload:
            return browser

        def seal_browser_v2(self, payload: BrowserHandoffV2Payload) -> V2SealedEnvelope:
            sealed.append(payload)
            return V2SealedEnvelope(
                token=f"lalb2.v1.{'A' * 16}.{'B' * 22}",
                expires_at=payload.expires_at,
            )

    snapshot = LineAccountLinkIntentSnapshot(
        intent_id=intent_id, tenant_id=tenant_id, binding_id=BINDING_ID,
        protocol_version="LINE_ACCOUNT_LINK_V2", recovery_generation=7,
        state="PENDING_HUMAN", created_at=NOW - timedelta(seconds=600),
        cta_dispatch_committed_at=NOW - timedelta(seconds=590),
        activation_expires_at=NOW + timedelta(seconds=3000),
        ready_at=NOW - timedelta(seconds=300),
        human_expires_at=NOW + timedelta(seconds=3600),
        absolute_not_after=NOW + timedelta(seconds=7293),
        target_user_id=None, target_membership_id=None, attempt_id=None,
        reservation_at=None, provider_call_started_at=None,
        provider_result_accepted_at=None, link_session_id=None,
        provider_completion_accept_until=None, completion_status=None,
        redirect_committed_at=None, redirect_eligible=False, state_version=2,
        reason_code=None, audit_event_id=None,
    )
    inspected: list[tuple[UUID, UUID]] = []

    class IntentService:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def inspect(self, _db: object, **kwargs: object) -> LineAccountLinkIntentSnapshot:
            inspected.append((
                kwargs["authenticated_user_id"],
                kwargs["authenticated_membership_id"],
            ))
            return snapshot

    class Db:
        def close(self) -> None:
            pass

        def rollback(self) -> None:
            pass

    class Jwks:
        async def resolve_signing_key(self, _kid: str) -> object:
            return object()

        async def aclose(self) -> None:
            pass

    context = SimpleNamespace(
        tenant=SimpleNamespace(tenant_id=tenant_id),
        user=SimpleNamespace(user_id=user_id),
        membership=SimpleNamespace(membership_id=membership_id),
    )
    monkeypatch.setattr(
        runtime_module.LineAccountLinkHandoffCodec,
        "build",
        classmethod(lambda cls, **_kwargs: Codec()),
    )
    monkeypatch.setattr(runtime_module, "LineAccountLinkIntentService", IntentService)
    monkeypatch.setattr(runtime_module, "LineMessagingAdapter", lambda **_kwargs: object())
    monkeypatch.setattr(runtime_module, "_resolve_detached_context", lambda **_kwargs: context)
    monkeypatch.setattr(
        runtime_module,
        "parse_handoff_authorization_headers",
        lambda _headers: SimpleNamespace(kid="kid-1"),
    )
    monkeypatch.setattr(runtime_module, "decode_handoff_external_identity", lambda *_args, **_kwargs: IDENTITY)

    runtime = LineAccountLinkRuntime.build(
        settings=settings(
            line_handoff_enabled=True,
            line_account_link_issuer_mode="V2",
            line_handoff_v2_key_version="v1",
            line_handoff_v2_recovery_generation=7,
        ),
        clock=lambda: NOW,
        master_key_provider=FakeMasterKeyProvider(),
        jwks_cache_builder=lambda _: Jwks(),
        session_factory=Db,
    )

    first = asyncio.run(runtime.handler.inspect(
        b"Bearer token", FLOW_ID, f"lalb2.v1.{'A' * 16}.{'B' * 22}",
    ))
    assert first.status_code == 200
    assert inspected == [(user_id, membership_id)]
    assert sealed[-1].target_user_id == str(user_id)
    assert sealed[-1].target_membership_id == str(membership_id)
    assert first.set_cookies and "handoff-v2" in first.set_cookies[0]

    browser = BrowserHandoffV2Payload(
        **{
            **browser.__dict__,
            "target_user_id": str(UUID("66666666-6666-4666-8666-666666666666")),
            "target_membership_id": str(UUID("77777777-7777-4777-8777-777777777777")),
        }
    )
    second = asyncio.run(runtime.handler.inspect(
        b"Bearer token", FLOW_ID, f"lalb2.v1.{'A' * 16}.{'B' * 22}",
    ))
    assert second.status_code == 404
    assert inspected == [(user_id, membership_id)]


def test_v2_confirm_callback_closes_claim_before_provider_and_commits_in_new_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = UUID("11111111-1111-4111-8111-111111111111")
    user_id = UUID("44444444-4444-4444-8444-444444444444")
    membership_id = UUID("55555555-5555-4555-8555-555555555555")
    intent_id = UUID("33333333-3333-4333-8333-333333333333")
    attempt_id = UUID("66666666-6666-4666-8666-666666666666")
    session_id = UUID("77777777-7777-4777-8777-777777777777")
    events: list[str] = []
    captured: dict[str, object] = {}

    def snapshot(state: str, **overrides: object) -> LineAccountLinkIntentSnapshot:
        values: dict[str, object] = {
            "intent_id": intent_id, "tenant_id": tenant_id, "binding_id": BINDING_ID,
            "protocol_version": "LINE_ACCOUNT_LINK_V2", "recovery_generation": 7,
            "state": state, "created_at": NOW - timedelta(seconds=600),
            "cta_dispatch_committed_at": NOW - timedelta(seconds=590),
            "activation_expires_at": NOW + timedelta(seconds=3010),
            "ready_at": NOW - timedelta(seconds=300),
            "human_expires_at": NOW + timedelta(seconds=3300),
            "absolute_not_after": NOW + timedelta(seconds=7293),
            "target_user_id": None, "target_membership_id": None,
            "attempt_id": None, "reservation_at": None,
            "provider_call_started_at": None, "provider_result_accepted_at": None,
            "link_session_id": None, "provider_completion_accept_until": None,
            "completion_status": None, "redirect_committed_at": None,
            "redirect_eligible": False, "state_version": 2,
            "reason_code": None, "audit_event_id": None,
        }
        values.update(overrides)
        return LineAccountLinkIntentSnapshot(**values)  # type: ignore[arg-type]

    reserved = snapshot(
        "ISSUANCE_RESERVED", target_user_id=user_id,
        target_membership_id=membership_id, attempt_id=attempt_id,
        reservation_at=NOW,
    )
    started = snapshot(
        "ISSUANCE_RESERVED", target_user_id=user_id,
        target_membership_id=membership_id, attempt_id=attempt_id,
        reservation_at=NOW, provider_call_started_at=NOW + timedelta(seconds=1),
    )
    committed = snapshot(
        "SESSION_COMMITTED", target_user_id=user_id,
        target_membership_id=membership_id, attempt_id=attempt_id,
        reservation_at=NOW, provider_call_started_at=NOW + timedelta(seconds=1),
        provider_result_accepted_at=NOW + timedelta(seconds=3),
        link_session_id=session_id,
        provider_completion_accept_until=NOW + timedelta(seconds=662),
        completion_status="PENDING",
    )

    class IntentService:
        def inspect(self, db, **kwargs):
            events.append(f"{db.label}:inspect")
            return snapshot("PENDING_HUMAN")

        def reserve_issuance(self, db, **kwargs):
            events.append(f"{db.label}:reserve")
            return reserved

        def mark_provider_call_started(self, db, **kwargs):
            events.append(f"{db.label}:claim")
            return ProviderCallAuthorization(ProviderCallDisposition.ISSUE_NOW, started)

        def commit_provider_result_with_session(self, db, **kwargs):
            events.append(f"{db.label}:commit")
            assert db.added and db.added[0].link_session_id == session_id
            return ProviderSessionCommitResult(
                ProviderSessionCommitDisposition.COMMITTED_NOW, committed
            )

    class Messaging:
        def __init__(self, **kwargs):
            pass

        def issue_account_link_token_v2(self, db, **kwargs):
            events.append(f"{db.label}:provider")
            return LineProviderOutcomeResult(
                outcome=LineProviderOutcome.ISSUED,
                request_started_at=NOW + timedelta(seconds=1),
                response_received_at=NOW + timedelta(seconds=2),
                token=IssuedLineLinkToken("provider-token"),
            )

    class Db:
        def __init__(self, label: str):
            self.label = label
            self.added: list[object] = []

        def add(self, value: object) -> None:
            self.added.append(value)
            events.append(f"{self.label}:add")

        def rollback(self) -> None:
            events.append(f"{self.label}:rollback")

        def close(self) -> None:
            events.append(f"{self.label}:close")

    labels = iter(("reserve", "claim", "provider", "commit"))
    monkeypatch.setattr(runtime_module, "LineAccountLinkIntentService", lambda **_: IntentService())
    monkeypatch.setattr(runtime_module, "LineMessagingAdapter", Messaging)
    monkeypatch.setattr(
        runtime_module, "_resolve_detached_context",
        lambda **_: SimpleNamespace(
            tenant=SimpleNamespace(tenant_id=tenant_id),
            user=SimpleNamespace(user_id=user_id),
            membership=SimpleNamespace(membership_id=membership_id),
        ),
    )
    monkeypatch.setattr(runtime_module.uuid, "uuid4", lambda: session_id)
    monkeypatch.setattr(runtime_module.secrets, "token_urlsafe", lambda _: RAW_NONCE)
    monkeypatch.setattr(
        runtime_module.LineAccountLinkHandoffCodec,
        "build",
        classmethod(lambda cls, **_: SimpleNamespace(subject_commitment_v2=lambda **__: "a" * 64)),
    )
    monkeypatch.setattr(
        runtime_module,
        "LineAccountLinkGatewayHandler",
        lambda **kwargs: captured.update(kwargs) or SimpleNamespace(),
    )
    LineAccountLinkRuntime.build(
        settings=settings(
            line_handoff_enabled=True,
            line_account_link_issuer_mode="V2",
            line_handoff_v2_key_version="v1",
            line_handoff_v2_recovery_generation=7,
        ),
        clock=lambda: NOW + timedelta(seconds=3),
        master_key_provider=FakeMasterKeyProvider(),
        jwks_cache_builder=lambda _: FakeJwksCache(),
        session_factory=lambda: Db(next(labels)),
    )
    browser = BrowserHandoffV2Payload(
        tenant_id=str(tenant_id), binding_id=str(BINDING_ID), intent_id=str(intent_id),
        recovery_generation=7, issuer="line:provider:LINE", handoff_id="A" * 43,
        line_user_id="U0123456789abcdef0123456789abcdef", flow_id=FLOW_ID,
        target_user_id=str(user_id), target_membership_id=str(membership_id),
        created_at="2030-01-02T02:54:05.000000Z",
        ready_at="2030-01-02T02:59:05.000000Z",
        human_expires_at="2030-01-02T03:59:05.000000Z",
        issued_at="2030-01-02T02:59:05.000000Z",
        expires_at="2030-01-02T05:05:38.000000Z",
    )
    result = captured["confirm_once_v2"](IDENTITY, browser, "f" * 64)  # type: ignore[operator]
    assert result.disposition is ProviderSessionCommitDisposition.COMMITTED_NOW
    assert result.link_token == "provider-token" and result.raw_nonce == RAW_NONCE
    assert events.index("claim:close") < events.index("provider:provider")
    assert events.index("provider:close") < events.index("commit:add")
    assert "provider-token" not in repr(result) and RAW_NONCE not in repr(result)


def test_v2_response_loss_second_confirm_never_reposts_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = UUID("11111111-1111-4111-8111-111111111111")
    user_id = UUID("44444444-4444-4444-8444-444444444444")
    membership_id = UUID("55555555-5555-4555-8555-555555555555")
    intent_id = UUID("33333333-3333-4333-8333-333333333333")
    attempt_id = UUID("66666666-6666-4666-8666-666666666666")
    calls: list[str] = []
    captured: dict[str, object] = {}
    reserved = LineAccountLinkIntentSnapshot(
        intent_id=intent_id, tenant_id=tenant_id, binding_id=BINDING_ID,
        protocol_version="LINE_ACCOUNT_LINK_V2", recovery_generation=7,
        state="ISSUANCE_RESERVED", created_at=NOW - timedelta(seconds=600),
        cta_dispatch_committed_at=NOW - timedelta(seconds=590),
        activation_expires_at=NOW + timedelta(seconds=3010),
        ready_at=NOW - timedelta(seconds=300),
        human_expires_at=NOW + timedelta(seconds=3300),
        absolute_not_after=NOW + timedelta(seconds=7293),
        target_user_id=user_id, target_membership_id=membership_id,
        attempt_id=attempt_id, reservation_at=NOW,
        provider_call_started_at=NOW + timedelta(seconds=1),
        provider_result_accepted_at=None, link_session_id=None,
        provider_completion_accept_until=None, completion_status=None,
        redirect_committed_at=None, redirect_eligible=False,
        state_version=4, reason_code=None, audit_event_id=None,
    )

    class IntentService:
        def inspect(self, *_args, **_kwargs):
            return reserved

        def reserve_issuance(self, *_args, **_kwargs):
            return reserved

        def mark_provider_call_started(self, *_args, **_kwargs):
            calls.append("already-claimed")
            return ProviderCallAuthorization(
                ProviderCallDisposition.ALREADY_CLAIMED, reserved
            )

    class Messaging:
        def __init__(self, **_kwargs):
            pass

        def issue_account_link_token_v2(self, *_args, **_kwargs):
            pytest.fail("response-loss retry must not call provider")

    class Db:
        def close(self):
            pass

    monkeypatch.setattr(runtime_module, "LineAccountLinkIntentService", lambda **_: IntentService())
    monkeypatch.setattr(runtime_module, "LineMessagingAdapter", Messaging)
    monkeypatch.setattr(
        runtime_module, "_resolve_detached_context",
        lambda **_: SimpleNamespace(
            tenant=SimpleNamespace(tenant_id=tenant_id),
            user=SimpleNamespace(user_id=user_id),
            membership=SimpleNamespace(membership_id=membership_id),
        ),
    )
    monkeypatch.setattr(
        runtime_module.LineAccountLinkHandoffCodec,
        "build",
        classmethod(lambda cls, **_: SimpleNamespace(subject_commitment_v2=lambda **__: "a" * 64)),
    )
    monkeypatch.setattr(
        runtime_module, "LineAccountLinkGatewayHandler",
        lambda **kwargs: captured.update(kwargs) or SimpleNamespace(),
    )
    LineAccountLinkRuntime.build(
        settings=settings(
            line_handoff_enabled=True, line_account_link_issuer_mode="V2",
            line_handoff_v2_key_version="v1", line_handoff_v2_recovery_generation=7,
        ),
        clock=lambda: NOW + timedelta(seconds=2),
        master_key_provider=FakeMasterKeyProvider(),
        jwks_cache_builder=lambda _: FakeJwksCache(),
        session_factory=Db,
    )
    browser = BrowserHandoffV2Payload(
        tenant_id=str(tenant_id), binding_id=str(BINDING_ID), intent_id=str(intent_id),
        recovery_generation=7, issuer="line:provider:LINE", handoff_id="A" * 43,
        line_user_id="U0123456789abcdef0123456789abcdef", flow_id=FLOW_ID,
        target_user_id=str(user_id), target_membership_id=str(membership_id),
        created_at="2030-01-02T02:54:05.000000Z",
        ready_at="2030-01-02T02:59:05.000000Z",
        human_expires_at="2030-01-02T03:59:05.000000Z",
        issued_at="2030-01-02T03:00:05.000000Z",
        expires_at="2030-01-02T05:05:38.000000Z",
    )
    result = captured["confirm_once_v2"](IDENTITY, browser, "f" * 64)  # type: ignore[operator]
    assert result.disposition is ProviderSessionCommitDisposition.TERMINAL
    assert result.link_token is None and result.raw_nonce is None
    assert calls == ["already-claimed"]


def test_capability_state_truth_table_keeps_optional_primitive_separate() -> None:
    now_epoch = int(NOW.timestamp())
    assert line_account_link_capability_state(
        settings(deployment_mode="SAAS"),
        key_cache_available=False,
        now_epoch=now_epoch,
    ) == (503, "KEY_CACHE_UNAVAILABLE")
    assert line_account_link_capability_state(
        settings(), key_cache_available=False, now_epoch=now_epoch
    ) == (503, "KEY_CACHE_UNAVAILABLE")
    assert line_account_link_capability_state(
        settings(), key_cache_available=True, now_epoch=now_epoch
    ) == (200, "DISABLED_READY")
    assert line_account_link_capability_state(
        settings(
            line_handoff_enabled=True,
            line_handoff_recovery_not_before=now_epoch + 1,
        ),
        key_cache_available=True,
        now_epoch=now_epoch,
    ) == (503, "RECOVERY_FENCED")
    assert line_account_link_capability_state(
        settings(
            line_handoff_enabled=True,
            line_handoff_recovery_not_before=now_epoch,
        ),
        key_cache_available=True,
        now_epoch=now_epoch,
    ) == (200, "HANDOFF_PRIMITIVE_READY")


def test_backward_clock_guard_latches_and_never_auto_recovers() -> None:
    guard = BackwardClockGuard()
    assert guard.observe(100) is True
    assert guard.observe(101) is True
    assert guard.observe(100) is False
    assert guard.unsafe_latched is True
    assert guard.observe(102) is False


class FakeMasterKeyProvider:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail

    def current_key_version(self) -> str:
        return "v1"

    def available_key_versions(self) -> tuple[str, ...]:
        return ("v1",)

    def get_key(self, key_version: str) -> bytes:
        if self.fail:
            raise RuntimeError("sensitive provider failure")
        assert key_version == "v1"
        return bytes(range(32))


@dataclass
class FakeJwksCache:
    closed: bool = False

    async def resolve_signing_key(self, requested_kid: str):
        raise AssertionError(f"unexpected network resolution: {requested_kid}")

    async def aclose(self) -> None:
        self.closed = True


def test_disabled_dedicated_runtime_builds_cache_but_never_calls_jwks() -> None:
    async def scenario() -> None:
        jwks = FakeJwksCache()
        runtime = LineAccountLinkRuntime.build(
            settings=settings(),
            clock=lambda: NOW,
            master_key_provider=FakeMasterKeyProvider(),
            jwks_cache_builder=lambda _: jwks,
            session_factory=lambda: (_ for _ in ()).throw(
                AssertionError("disabled runtime must not open DB")
            ),
        )

        health = await runtime.handler.capability_health()
        assert health.status_code == 200
        assert health.body == b'{"status":"DISABLED_READY"}'
        bootstrap = await runtime.handler.bootstrap("lalh1.v1.iv.invalid")
        assert bootstrap.status_code == 503
        assert b"sensitive" not in bootstrap.body

        await runtime.aclose()
        assert jwks.closed is True

    asyncio.run(scenario())


def test_key_cache_failure_is_bounded_health_without_detail_or_partial_publish() -> None:
    async def scenario() -> None:
        jwks = FakeJwksCache()
        runtime = LineAccountLinkRuntime.build(
            settings=settings(),
            clock=lambda: NOW,
            master_key_provider=FakeMasterKeyProvider(fail=True),
            jwks_cache_builder=lambda _: jwks,
            session_factory=lambda: (_ for _ in ()).throw(
                AssertionError("unavailable runtime must not open DB")
            ),
        )

        health = await runtime.handler.capability_health()
        assert health.status_code == 503
        assert health.body == b'{"status":"KEY_CACHE_UNAVAILABLE"}'
        assert b"v1" not in health.body
        assert b"provider" not in health.body

        await runtime.aclose()

    asyncio.run(scenario())


def test_non_current_mode_fails_closed_without_touching_security_dependencies() -> None:
    async def scenario() -> None:
        calls: list[str] = []
        runtime = LineAccountLinkRuntime.build(
            settings=settings(
                deployment_mode="SAAS",
                ai_box_line_handoff_key_policy_json=None,
                line_handoff_recovery_not_before=None,
            ),
            clock=lambda: NOW,
            master_key_provider=SimpleNamespace(
                available_key_versions=lambda: calls.append("provider")
            ),
            jwks_cache_builder=lambda _: calls.append("jwks"),
            session_factory=lambda: calls.append("db"),
        )

        health = await runtime.handler.capability_health()
        assert health.status_code == 503
        assert health.body == b'{"status":"KEY_CACHE_UNAVAILABLE"}'
        assert calls == []
        await runtime.aclose()

    asyncio.run(scenario())


def test_capability_clock_is_ignored_until_an_enabled_runtime_needs_the_fence() -> None:
    class FailAfterStartupClock:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self) -> datetime:
            self.calls += 1
            if self.calls > 1:
                raise RuntimeError("clock-canary")
            return NOW

    async def scenario() -> None:
        for enabled, expected_status, expected_body in (
            (False, 200, b'{"status":"DISABLED_READY"}'),
            (True, 503, b'{"status":"KEY_CACHE_UNAVAILABLE"}'),
        ):
            runtime_clock = FailAfterStartupClock()
            runtime = LineAccountLinkRuntime.build(
                settings=settings(
                    line_handoff_enabled=enabled,
                    line_handoff_recovery_not_before=0,
                ),
                clock=runtime_clock,
                master_key_provider=FakeMasterKeyProvider(),
                jwks_cache_builder=lambda _: FakeJwksCache(),
                session_factory=lambda: (_ for _ in ()).throw(
                    AssertionError("capability probe must not open DB")
                ),
            )
            health = await runtime.handler.capability_health()
            assert health.status_code == expected_status
            assert health.body == expected_body
            assert b"clock-canary" not in health.body
            await runtime.aclose()

    asyncio.run(scenario())


def test_product_return_is_not_overwritten_by_close_failure_after_commit() -> None:
    events: list[str] = []

    class CloseFailSession:
        def close(self) -> None:
            events.append("close")
            raise RuntimeError("close-canary")

    result = _run_product_operation(
        lambda: CloseFailSession(),
        lambda _: events.append("committed") or "challenge",
    )
    assert result == "challenge"
    assert events == ["committed", "close"]

    expected = LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE)
    with pytest.raises(LineAccountLinkError) as raised:
        _run_product_operation(
            lambda: CloseFailSession(),
            lambda _: (_ for _ in ()).throw(expected),
        )
    assert raised.value is expected


def test_enabled_runtime_closes_context_and_product_transactions_before_crypto_or_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    synchronous_threads: list[tuple[str, int]] = []
    session_labels = iter(
        (
            "inspect-context",
            "confirm-context",
            "confirm-product",
            "redirect-product",
        )
    )

    def sync_event(name: str) -> None:
        events.append(name)
        synchronous_threads.append((name, threading.get_ident()))

    class ProbeSession:
        def __init__(self, label: str) -> None:
            self.label = label
            self.closed = False

        def rollback(self) -> None:
            sync_event(f"{self.label}:rollback")

        def execute(self, statement, parameters=None):
            del statement, parameters
            sync_event(f"{self.label}:set-local")
            return None

        def scalar(self, statement):
            del statement
            sync_event(f"{self.label}:binding-select")
            return object()

        def expunge(self, entity: object) -> None:
            del entity
            sync_event(f"{self.label}:expunge")

        def commit(self) -> None:
            sync_event(f"{self.label}:commit")

        def close(self) -> None:
            self.closed = True
            sync_event(f"{self.label}:close")

    def session_factory() -> ProbeSession:
        label = next(session_labels)
        sync_event(f"{label}:open")
        return ProbeSession(label)

    context = SimpleNamespace(
        external_identity=IDENTITY,
        tenant=SimpleNamespace(tenant_id=UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")),
        user=SimpleNamespace(user_id=UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")),
        membership=SimpleNamespace(
            membership_id=UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
        ),
        roles=[],
    )

    def resolve_context(db, external_identity, deployment_mode):
        assert external_identity is IDENTITY
        assert deployment_mode == "CUSTOMER_OWNED_CLOUD_PRIVATE"
        sync_event(f"{db.label}:resolve-context")
        return context

    browser_payload = BrowserHandoffPayload(
        handoff_id="A" * 43,
        flow_id=FLOW_ID,
        binding_id=str(BINDING_ID),
        audience="https://box.example.test",
        link_token="LINE_LINK_TOKEN_TEST",
        provider_deadline=int((NOW + timedelta(seconds=180)).timestamp()),
        issued_at=int((NOW - timedelta(seconds=1)).timestamp()),
        expires_at=int((NOW + timedelta(seconds=90)).timestamp()),
    )
    redirect_payload = RedirectTicketPayload(
        link_session_id=str(SESSION_ID),
        binding_id=str(BINDING_ID),
        audience="https://box.example.test",
        handoff_digest="a" * 64,
        flow_id=FLOW_ID,
        link_token="LINE_LINK_TOKEN_TEST",
        nonce=RAW_NONCE,
        issued_at=int(NOW.timestamp()),
        expires_at=int((NOW + timedelta(seconds=45)).timestamp()),
    )

    class ProbeCodec:
        def __init__(self) -> None:
            self.browser_opens = 0

        def subject_commitment_v2(self, **_values) -> str:
            return "a" * 64

        def open_handoff(self, token: str):
            raise AssertionError(f"unexpected bootstrap: {token}")

        def seal_browser(self, payload):
            raise AssertionError(f"unexpected bootstrap seal: {payload!r}")

        def open_browser(self, token: str) -> BrowserHandoffPayload:
            assert token == "browser-token"
            self.browser_opens += 1
            operation = "inspect" if self.browser_opens == 1 else "confirm"
            sync_event(f"{operation}:codec-open-browser")
            return browser_payload

        def seal_redirect(self, payload: RedirectTicketPayload) -> SealedEnvelope:
            assert payload.flow_id == FLOW_ID
            assert "confirm-product:close" in events
            sync_event("confirm:codec-seal-redirect")
            return SealedEnvelope(
                token=f"lalr1.v1.{'C' * 16}.{'D' * 22}",
                expires_at=payload.expires_at,
            )

        def open_redirect(self, token: str) -> RedirectTicketPayload:
            assert token == "redirect-token"
            sync_event("redirect:codec-open-redirect")
            return redirect_payload

    codec = ProbeCodec()
    auth_decode_calls = 0

    class ProbeProductService:
        def __init__(self, *, clock) -> None:
            assert clock() == NOW

        def start(self, db: ProbeSession, *, context, handoff):
            assert db.label == "confirm-product"
            assert context is not None
            assert handoff.binding_id == BINDING_ID
            assert "confirm-context:close" in events
            sync_event("confirm:product-start")
            db.commit()
            return LineAccountLinkChallenge(
                link_session_id=SESSION_ID,
                binding_id=BINDING_ID,
                line_provider_id="provider-1",
                line_channel_id="channel-1",
                destination="destination-1",
                expires_at=NOW + timedelta(seconds=180),
                raw_nonce=RAW_NONCE,
            )

        def mark_redirect_committed(self, db: ProbeSession, *, redirect) -> None:
            assert db.label == "redirect-product"
            assert redirect.link_session_id == SESSION_ID
            assert "redirect:location-built" in events
            sync_event("redirect:product-mark")
            db.commit()

    @dataclass
    class ProbeJwksCache:
        closed: bool = False

        async def resolve_signing_key(self, requested_kid: str):
            assert requested_kid == "kid-1"
            events.append("auth:jwks-resolved")
            return object()

        async def aclose(self) -> None:
            self.closed = True

    def parse_authorization(headers):
        assert headers == [b"Bearer token"]
        events.append("auth:header-parsed")
        return SimpleNamespace(kid="kid-1")

    def decode_identity(parsed, *, signing_key, issuer, audience):
        nonlocal auth_decode_calls
        assert parsed.kid == "kid-1"
        assert signing_key is not None
        assert issuer == IDENTITY.issuer
        assert audience == "ai-box-web"
        auth_decode_calls += 1
        operation = "inspect" if auth_decode_calls == 1 else "confirm"
        sync_event(f"{operation}:auth-jwt-decoded")
        return IDENTITY

    real_build_location = confirmation_module.build_line_account_link_location

    def build_location(link_token: str, nonce: str) -> str:
        sync_event("redirect:location-built")
        return real_build_location(link_token, nonce)

    monkeypatch.setattr(
        runtime_module.LineAccountLinkHandoffCodec,
        "build",
        classmethod(lambda cls, **kwargs: codec),
    )
    monkeypatch.setattr(runtime_module, "LineAccountLinkService", ProbeProductService)
    monkeypatch.setattr(
        runtime_module.IdentityContextService,
        "resolve",
        staticmethod(resolve_context),
    )
    monkeypatch.setattr(
        runtime_module, "parse_handoff_authorization_headers", parse_authorization
    )
    monkeypatch.setattr(
        runtime_module, "decode_handoff_external_identity", decode_identity
    )
    monkeypatch.setattr(
        confirmation_module, "build_line_account_link_location", build_location
    )

    async def scenario() -> None:
        loop_thread = threading.get_ident()
        jwks = ProbeJwksCache()
        runtime = LineAccountLinkRuntime.build(
            settings=settings(
                line_handoff_enabled=True,
                line_handoff_recovery_not_before=int(NOW.timestamp()),
            ),
            clock=lambda: NOW,
            master_key_provider=FakeMasterKeyProvider(),
            jwks_cache_builder=lambda _: jwks,
            session_factory=session_factory,
        )

        inspected = await runtime.handler.inspect(
            b"Bearer token", FLOW_ID, "browser-token"
        )
        assert inspected.status_code == 200
        events.append("inspect:response")

        confirmed = await runtime.handler.confirm(
            b"Bearer token", FLOW_ID, "browser-token"
        )
        assert confirmed.status_code == 204
        events.append("confirm:response")

        redirected = await runtime.handler.redirect(FLOW_ID, "redirect-token")
        assert redirected.status_code == 303
        events.append("redirect:response")

        assert events.index("inspect:auth-jwt-decoded") < events.index(
            "inspect:codec-open-browser"
        )
        assert events.index("inspect:codec-open-browser") < events.index(
            "inspect-context:open"
        )
        assert events.index("inspect-context:close") < events.index(
            "inspect:response"
        )

        assert events.index("confirm:auth-jwt-decoded") < events.index(
            "confirm:codec-open-browser"
        )
        assert events.index("confirm:codec-open-browser") < events.index(
            "confirm-context:open"
        )
        assert events.index("confirm-context:close") < events.index(
            "confirm:product-start"
        )
        assert events.index("confirm-product:commit") < events.index(
            "confirm-product:close"
        )
        assert events.index("confirm-product:close") < events.index(
            "confirm:codec-seal-redirect"
        )
        assert events.index("confirm:codec-seal-redirect") < events.index(
            "confirm:response"
        )

        assert events.index("redirect:codec-open-redirect") < events.index(
            "redirect:location-built"
        )
        assert events.index("redirect:location-built") < events.index(
            "redirect:product-mark"
        )
        assert events.index("redirect-product:commit") < events.index(
            "redirect-product:close"
        )
        assert events.index("redirect-product:close") < events.index(
            "redirect:response"
        )

        assert synchronous_threads
        assert all(thread_id != loop_thread for _, thread_id in synchronous_threads)
        await runtime.aclose()
        assert jwks.closed is True

    asyncio.run(scenario())
