from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.line_account_link_handoff import SealedEnvelope, V2SealedEnvelope
from app.line_account_link_initiation import (
    ACCOUNT_LINK_COMMAND,
    LineAccountLinkInitiationService,
)
from app.line_account_link_intent_service import (
    PendingDeliveryCreationDisposition,
    PendingDeliveryCreationResult,
)
from app.line_messaging_adapter import IssuedLineLinkToken
from app.line_messaging_adapter import LineMessagingAdapter
from app.line_webhook_adapter import VerifiedLineTextEvent


def _v2_event() -> VerifiedLineTextEvent:
    event = VerifiedLineTextEvent(
        line_user_id="U" + ("a" * 32),
        reply_token="reply-token",
        question=ACCOUNT_LINK_COMMAND,
        is_account_link_command=True,
    )
    object.__setattr__(event, "source_event_digest", "1" * 64)
    return event


def test_v3_signed_private_message_issues_only_direct_ai_box_handoff() -> None:
    tenant_id, binding_id, intent_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    now = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    calls: list[tuple[str, object]] = []
    snapshot = SimpleNamespace(intent_id=intent_id, created_at=now)

    class ProductService:
        def cleanup_expired_sessions(self, db: object, **kwargs: object) -> int:
            return 0

        def line_subject_link_state(self, db: object, **kwargs: object) -> object:
            return SimpleNamespace(status="UNLINKED", linked_account_display_name=None)

    class IntentService:
        def create_pending_delivery(self, db: object, **kwargs: object) -> object:
            calls.append(("create", kwargs))
            return PendingDeliveryCreationResult(
                disposition=PendingDeliveryCreationDisposition.CREATED_NOW,
                snapshot=snapshot,
            )

        def commit_cta_dispatch(self, db: object, **kwargs: object) -> object:
            calls.append(("dispatch", kwargs))
            return snapshot

        def activate_direct_window(self, db: object, **kwargs: object) -> object:
            calls.append(("activate", kwargs))
            return snapshot

    class Codec:
        def subject_commitment_v2(self, **kwargs: object) -> str:
            return "2" * 64

        def seal_direct_v3(self, payload: object) -> V2SealedEnvelope:
            calls.append(("seal", payload))
            return V2SealedEnvelope(token="lald3.v1.opaque", expires_at="2030-01-01T01:00:15.000000Z")

        def build_outbound_uri_direct_v3(self, token: str) -> str:
            return "https://ai-box.example/line/account-link#handoff=lald3.v1.opaque"

    class Messaging:
        def issue_account_link_token(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("V3 must not issue a LINE provider accountLink token")

        def reply_account_link_cta(self, db: object, **kwargs: object) -> None:
            calls.append(("reply", kwargs))

    service = LineAccountLinkInitiationService(
        product_service=ProductService(),
        intent_service=IntentService(),
        messaging_adapter=Messaging(),
        codec=Codec(),
        public_origin="https://ai-box.example",
        clock=lambda: now,
        handoff_id_source=lambda: "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA",
        operation_available=lambda: True,
        issuer_mode="V3",
        recovery_generation=7,
    )
    assert service.process(
        object(), tenant_id=tenant_id, binding_id=binding_id,
        line_provider_id="provider/1", event=_v2_event(),
    ) is True
    assert [name for name, _ in calls] == ["create", "seal", "reply", "dispatch", "activate"]
    assert calls[0][1]["protocol_version"] == "LINE_DIRECT_LINK_V3"
    payload = calls[1][1]
    assert payload.issuer == "line:provider:provider%2F1"
    assert payload.line_user_id == "U" + ("a" * 32)
    assert payload.recovery_generation == 7


def test_v2_created_now_is_the_only_initiation_authorized_to_send_cta() -> None:
    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    intent_id = uuid.uuid4()
    now = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    calls: list[tuple[str, object]] = []
    snapshot = SimpleNamespace(intent_id=intent_id, created_at=now)

    class ProductService:
        def cleanup_expired_sessions(self, db: object, **kwargs: object) -> int:
            calls.append(("cleanup", kwargs))
            return 0

        def line_subject_link_state(self, db: object, **kwargs: object) -> object:
            calls.append(("state", kwargs))
            return SimpleNamespace(status="UNLINKED", linked_account_display_name=None)

    class IntentService:
        def create_pending_delivery(self, db: object, **kwargs: object):
            calls.append(("create", kwargs))
            return PendingDeliveryCreationResult(
                disposition=PendingDeliveryCreationDisposition.CREATED_NOW,
                snapshot=snapshot,
            )

        def commit_cta_dispatch(self, db: object, **kwargs: object):
            calls.append(("commit_dispatch", kwargs))
            return snapshot

    class Codec:
        def subject_commitment_v2(self, **kwargs: object) -> str:
            calls.append(("subject", kwargs))
            return "2" * 64

        def seal_handoff_v2(self, payload: object) -> V2SealedEnvelope:
            calls.append(("seal_v2", payload))
            return V2SealedEnvelope(
                token="lalh2.v1.opaque", expires_at="2026-09-10T13:00:15.000000Z"
            )

        def build_outbound_uri_v2(self, token: str) -> str:
            calls.append(("uri_v2", token))
            return "https://ai-box.example/line/account-link#handoff=lalh2.v1.opaque"

    class Messaging:
        def issue_account_link_token(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("V2 initiation must not issue a provider token")

        def reply_account_link_cta(self, db: object, **kwargs: object) -> None:
            calls.append(("reply", kwargs))

    service = LineAccountLinkInitiationService(
        product_service=ProductService(),
        intent_service=IntentService(),
        messaging_adapter=Messaging(),
        codec=Codec(),
        public_origin="https://ai-box.example",
        clock=lambda: now,
        handoff_id_source=lambda: "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA",
        operation_available=lambda: True,
        issuer_mode="V2",
        recovery_generation=7,
    )

    assert service.process(
        object(),
        tenant_id=tenant_id,
        binding_id=binding_id,
        line_provider_id="provider/1",
        event=_v2_event(),
    ) is True

    assert [name for name, _ in calls] == [
        "cleanup",
        "state",
        "subject",
        "create",
        "seal_v2",
        "uri_v2",
        "reply",
        "commit_dispatch",
    ]
    create = calls[3][1]
    assert create["protocol_version"] == "LINE_ACCOUNT_LINK_V2"
    assert create["recovery_generation"] == 7
    assert create["source_event_digest"] == "1" * 64
    assert create["subject_commitment"] == "2" * 64
    payload = calls[4][1]
    assert payload.tenant_id == str(tenant_id)
    assert payload.binding_id == str(binding_id)
    assert payload.intent_id == str(intent_id)
    assert payload.issuer == "line:provider:provider%2F1"
    assert payload.issued_at == "2026-09-10T12:00:00.000000Z"
    assert payload.expires_at == "2026-09-10T13:00:15.000000Z"
    assert calls[-1][1]["deterministic_no_side_effect"] is False


@pytest.mark.parametrize("issuer_mode", ["V2", "V3"])
def test_same_source_redelivery_returns_existing_without_cta_resend(issuer_mode: str) -> None:
    now = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    calls: list[str] = []

    class ProductService:
        def cleanup_expired_sessions(self, db: object, **kwargs: object) -> int:
            return 0

        def line_subject_link_state(self, db: object, **kwargs: object) -> object:
            return SimpleNamespace(status="UNLINKED", linked_account_display_name=None)

    class IntentService:
        def create_pending_delivery(self, db: object, **kwargs: object):
            calls.append("create")
            return PendingDeliveryCreationResult(
                disposition=PendingDeliveryCreationDisposition.EXISTING,
                snapshot=SimpleNamespace(intent_id=uuid.uuid4(), created_at=now),
            )

        def commit_cta_dispatch(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("replay must not commit another dispatch")

        def activate_direct_window(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("replay must not reactivate the direct window")

    class Codec:
        def subject_commitment_v2(self, **kwargs: object) -> str:
            return "2" * 64

        def seal_handoff_v2(self, payload: object) -> None:
            raise AssertionError("redelivery is not authorized to mint another CTA")

        def seal_direct_v3(self, payload: object) -> None:
            raise AssertionError("redelivery is not authorized to mint another CTA")

    class Messaging:
        def reply_account_link_cta(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("redelivery is not authorized to resend CTA")

    service = LineAccountLinkInitiationService(
        product_service=ProductService(),
        intent_service=IntentService(),
        messaging_adapter=Messaging(),
        codec=Codec(),
        public_origin="https://ai-box.example",
        clock=lambda: now,
        handoff_id_source=lambda: "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA",
        operation_available=lambda: True,
        issuer_mode=issuer_mode,
        recovery_generation=7,
    )
    assert service.process(
        object(),
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_provider_id="provider-1",
        event=_v2_event(),
    ) is True
    assert calls == ["create"]


def test_v2_pre_cta_failure_is_recorded_as_proven_no_side_effect() -> None:
    now = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    intent_id = uuid.uuid4()
    outcomes: list[bool] = []

    class ProductService:
        def cleanup_expired_sessions(self, db: object, **kwargs: object) -> int:
            return 0

        def line_subject_link_state(self, db: object, **kwargs: object) -> object:
            return SimpleNamespace(status="UNLINKED", linked_account_display_name=None)

    class IntentService:
        def create_pending_delivery(self, db: object, **kwargs: object):
            return PendingDeliveryCreationResult(
                disposition=PendingDeliveryCreationDisposition.CREATED_NOW,
                snapshot=SimpleNamespace(intent_id=intent_id, created_at=now),
            )

        def commit_cta_dispatch(self, db: object, **kwargs: object):
            outcomes.append(kwargs["deterministic_no_side_effect"])

    class Codec:
        def subject_commitment_v2(self, **kwargs: object) -> str:
            return "2" * 64

        def seal_handoff_v2(self, payload: object) -> None:
            raise ValueError("redacted preflight failure")

    service = LineAccountLinkInitiationService(
        product_service=ProductService(),
        intent_service=IntentService(),
        messaging_adapter=SimpleNamespace(),
        codec=Codec(),
        public_origin="https://ai-box.example",
        clock=lambda: now,
        handoff_id_source=lambda: "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA",
        operation_available=lambda: True,
        issuer_mode="V2",
        recovery_generation=7,
    )
    try:
        service.process(
            object(),
            tenant_id=uuid.uuid4(),
            binding_id=uuid.uuid4(),
            line_provider_id="provider-1",
            event=_v2_event(),
        )
    except RuntimeError as exc:
        assert str(exc) == "LINE account-link initiation is unavailable."
    else:  # pragma: no cover - fail closed assertion
        raise AssertionError("pre-CTA failure must remain closed")
    assert outcomes == [True]


def test_drain_consumes_exact_command_without_intent_or_cta() -> None:
    replies: list[str] = []

    class Messaging:
        def reply_account_link_status(self, db: object, **kwargs: object) -> None:
            replies.append(kwargs["text"])

    service = LineAccountLinkInitiationService(
        product_service=SimpleNamespace(),
        intent_service=SimpleNamespace(),
        messaging_adapter=Messaging(),
        codec=SimpleNamespace(),
        public_origin="https://ai-box.example",
        clock=lambda: datetime.now(timezone.utc),
        operation_available=lambda: True,
        issuer_mode="DRAIN",
        recovery_generation=7,
    )
    assert service.process(
        object(),
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_provider_id="provider-1",
        event=_v2_event(),
    ) is True
    assert replies == ["LINE 帳號連結服務暫時無法使用，請稍後再試。"]


def test_drain_status_text_is_accepted_by_the_real_messaging_adapter(
    monkeypatch,
) -> None:
    replies: list[str] = []

    def capture_reply(self, db: object, **kwargs: object) -> None:
        replies.append(kwargs["text"])

    monkeypatch.setattr(LineMessagingAdapter, "_reply_text", capture_reply)
    service = LineAccountLinkInitiationService(
        product_service=SimpleNamespace(),
        intent_service=SimpleNamespace(),
        messaging_adapter=LineMessagingAdapter(secret_store=SimpleNamespace()),
        codec=SimpleNamespace(),
        public_origin="https://ai-box.example",
        clock=lambda: datetime.now(timezone.utc),
        operation_available=lambda: True,
        issuer_mode="DRAIN",
        recovery_generation=7,
    )
    assert service.process(
        object(),
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_provider_id="provider-1",
        event=_v2_event(),
    ) is True
    assert replies == ["LINE 帳號連結服務暫時無法使用，請稍後再試。"]


def test_already_active_subject_confirms_the_verified_ai_box_account_name() -> None:
    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    calls: list[tuple[str, object]] = []

    class ProductService:
        def cleanup_expired_sessions(self, db: object, **kwargs: object) -> int:
            calls.append(("cleanup", kwargs))
            return 0

        def line_subject_link_state(self, db: object, **kwargs: object) -> object:
            calls.append(("state", kwargs))
            return SimpleNamespace(
                status="ACTIVE",
                linked_account_display_name="AI Box Demo 管理員",
            )

    class Messaging:
        def reply_account_link_success(self, db: object, **kwargs: object) -> None:
            calls.append(("success", kwargs))

        def issue_account_link_token(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("an already-linked subject must not receive another token")

    service = LineAccountLinkInitiationService(
        product_service=ProductService(),
        messaging_adapter=Messaging(),
        codec=SimpleNamespace(),
        public_origin="https://ai-box.example",
        clock=lambda: datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc),
        handoff_id_source=lambda: "h" * 43,
        operation_available=lambda: True,
    )

    assert service.process(
        object(),
        tenant_id=tenant_id,
        binding_id=binding_id,
        line_provider_id="provider-1",
        event=VerifiedLineTextEvent(
            line_user_id="U" + ("a" * 32),
            reply_token="reply-token",
            question=ACCOUNT_LINK_COMMAND,
            is_account_link_command=True,
        ),
    ) is True

    assert [name for name, _ in calls] == ["cleanup", "state", "success"]
    assert calls[-1][1] == {
        "tenant_id": tenant_id,
        "binding_id": binding_id,
        "reply_token": "reply-token",
        "account_display_name": "AI Box Demo 管理員",
    }


def test_verified_exact_command_issues_seals_and_replies_without_product_mutation() -> None:
    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    now = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    calls: list[tuple[str, object]] = []

    class ProductService:
        def cleanup_expired_sessions(self, db: object, **kwargs: object) -> int:
            calls.append(("cleanup", kwargs))
            return 2

        def line_subject_link_state(self, db: object, **kwargs: object) -> object:
            calls.append(("state", kwargs))
            return SimpleNamespace(status="UNLINKED", linked_account_display_name=None)

    class Messaging:
        def issue_account_link_token(self, db: object, **kwargs: object) -> IssuedLineLinkToken:
            calls.append(("issue", kwargs))
            return IssuedLineLinkToken("provider-token")

        def reply_account_link_cta(self, db: object, **kwargs: object) -> None:
            calls.append(("reply", kwargs))

    class Codec:
        def seal_handoff(self, payload: object) -> SealedEnvelope:
            calls.append(("seal", payload))
            return SealedEnvelope(token="opaque-capsule", expires_at=1_789_041_900)

        def build_outbound_uri(self, token: str) -> str:
            calls.append(("uri", token))
            return "https://ai-box.example/line/account-link#handoff=opaque-capsule"

    service = LineAccountLinkInitiationService(
        product_service=ProductService(),
        messaging_adapter=Messaging(),
        codec=Codec(),
        public_origin="https://ai-box.example",
        clock=lambda: now,
        handoff_id_source=lambda: "h" * 43,
        operation_available=lambda: True,
    )
    processed = service.process(
        object(),
        tenant_id=tenant_id,
        binding_id=binding_id,
        line_provider_id="provider-1",
        event=VerifiedLineTextEvent(
            line_user_id="U" + ("a" * 32),
            reply_token="reply-token",
            question=ACCOUNT_LINK_COMMAND,
            is_account_link_command=True,
        ),
    )

    assert processed is True
    assert [name for name, _ in calls] == ["cleanup", "state", "issue", "seal", "uri", "reply"]
    payload = calls[3][1]
    assert payload.provider_deadline == int(now.timestamp()) + 600 - 30 - 5
    assert payload.expires_at == int(now.timestamp()) + 300
    assert calls[-1][1]["product_uri"].endswith("#handoff=opaque-capsule")


def test_non_command_is_not_consumed() -> None:
    service = LineAccountLinkInitiationService(
        product_service=SimpleNamespace(),
        messaging_adapter=SimpleNamespace(),
        codec=SimpleNamespace(),
        public_origin="https://ai-box.example",
        clock=lambda: datetime.now(timezone.utc),
        handoff_id_source=lambda: "h" * 43,
        operation_available=lambda: True,
    )
    assert service.process(
        object(),
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_provider_id="provider-1",
        event=VerifiedLineTextEvent(
            line_user_id="U" + ("a" * 32),
            reply_token="reply-token",
            question="保固多久？",
            is_account_link_command=False,
        ),
    ) is False


def test_verified_exact_command_allows_reviewed_revoked_same_user_rebind() -> None:
    calls: list[str] = []

    class ProductService:
        def cleanup_expired_sessions(self, db: object, **kwargs: object) -> int:
            calls.append("cleanup")
            return 0

        def line_subject_link_state(self, db: object, **kwargs: object) -> object:
            calls.append("state")
            return SimpleNamespace(
                status="REVOKED_REBIND_ELIGIBLE",
                linked_account_display_name=None,
            )

    class Messaging:
        def issue_account_link_token(self, db: object, **kwargs: object) -> IssuedLineLinkToken:
            calls.append("issue")
            return IssuedLineLinkToken("provider-token")

        def reply_account_link_cta(self, db: object, **kwargs: object) -> None:
            calls.append("reply_cta")

    class Codec:
        def seal_handoff(self, payload: object) -> SealedEnvelope:
            calls.append("seal")
            return SealedEnvelope(token="opaque-capsule", expires_at=1_789_041_900)

        def build_outbound_uri(self, token: str) -> str:
            calls.append("uri")
            return "https://ai-box.example/line/account-link#handoff=opaque-capsule"

    now = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)
    service = LineAccountLinkInitiationService(
        product_service=ProductService(),
        messaging_adapter=Messaging(),
        codec=Codec(),
        public_origin="https://ai-box.example",
        clock=lambda: now,
        handoff_id_source=lambda: "h" * 43,
        operation_available=lambda: True,
    )

    assert service.process(
        object(),
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_provider_id="provider-1",
        event=VerifiedLineTextEvent(
            line_user_id="U" + ("a" * 32),
            reply_token="reply-token",
            question=ACCOUNT_LINK_COMMAND,
            is_account_link_command=True,
        ),
    ) is True
    assert calls == ["cleanup", "state", "issue", "seal", "uri", "reply_cta"]


def test_verified_exact_command_blocks_non_authoritative_rebind_without_issuance() -> None:
    calls: list[tuple[str, object]] = []

    class ProductService:
        def cleanup_expired_sessions(self, db: object, **kwargs: object) -> int:
            return 0

        def line_subject_link_state(self, db: object, **kwargs: object) -> object:
            return SimpleNamespace(status="BLOCKED", linked_account_display_name=None)

    class Messaging:
        def reply_account_link_status(self, db: object, **kwargs: object) -> None:
            calls.append(("status", kwargs))

        def issue_account_link_token(self, db: object, **kwargs: object) -> IssuedLineLinkToken:
            raise AssertionError("blocked rebind must not issue a provider token")

    service = LineAccountLinkInitiationService(
        product_service=ProductService(),
        messaging_adapter=Messaging(),
        codec=SimpleNamespace(),
        public_origin="https://ai-box.example",
        clock=lambda: datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc),
        handoff_id_source=lambda: "h" * 43,
        operation_available=lambda: True,
    )

    assert service.process(
        object(),
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_provider_id="provider-1",
        event=VerifiedLineTextEvent(
            line_user_id="U" + ("a" * 32),
            reply_token="reply-token",
            question=ACCOUNT_LINK_COMMAND,
            is_account_link_command=True,
        ),
    ) is True
    assert len(calls) == 1
    assert calls[0][0] == "status"
    assert calls[0][1]["reply_token"] == "reply-token"
    assert calls[0][1]["text"] == "此 LINE 帳號目前無法重新連結，請聯絡管理員。"
