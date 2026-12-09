from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest

from app.line_account_link_confirmation import (
    LineAccountLinkConfirmationInvalidState,
    LineAccountLinkConfirmationRestartRequired,
    LineAccountLinkConfirmationService,
    LineAccountLinkConfirmationTerminalState,
    LineAccountLinkV2ConfirmCallbackResult,
    LineAccountLinkV2InspectCallbackResult,
    LineAccountLinkV2InspectResult,
    _project_v2,
)
from app.line_account_link_handoff import (
    BrowserHandoffPayload,
    HandoffExpiredTokenError,
    HandoffKeyUnavailableError,
    HandoffPayload,
    RedirectTicketPayload,
    SealedEnvelope,
    BrowserHandoffV2Payload,
    DirectHandoffV3Payload,
    HandoffV2Payload,
    HandoffV2ExpiredTokenError,
    RedirectTicketV2Payload,
    V2SealedEnvelope,
)
from app.line_account_link_intent_service import (
    LineAccountLinkIntentSnapshot,
    ProviderSessionCommitDisposition,
    V2RedirectCommitDisposition,
    V2RedirectCommitResult,
    VerifiedV2RedirectEvidence,
)
from app.line_account_link_service import (
    LineAccountLinkChallenge,
    VerifiedLineAccountLinkHandoff,
    VerifiedLineAccountLinkRedirect,
)


NOW = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
NOW_EPOCH = int(NOW.timestamp())
BINDING_ID = UUID("01234567-89ab-4cde-8f01-23456789abcd")
SESSION_ID = UUID("89abcdef-0123-4abc-8def-0123456789ab")
HANDOFF_ID = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"
FLOW_ID = "AAECAwQFBgcICQoLDA0ODw"
NONCE = "ICEiIyQlJicoKSorLC0uLzAxMjM0NTY3ODk6Ozw9Pj8"
LINK_TOKEN = "LINE_LINK_TOKEN_TEST"
ORIGIN = "https://box.example.test"
TENANT_ID = UUID("11111111-1111-4111-8111-111111111111")
USER_ID = UUID("44444444-4444-4444-8444-444444444444")
MEMBERSHIP_ID = UUID("55555555-5555-4555-8555-555555555555")
ATTEMPT_ID = UUID("66666666-6666-4666-8666-666666666666")
ISSUER = "line:provider:LINE"
CREATED = NOW - timedelta(seconds=600)
READY = NOW - timedelta(seconds=300)
HUMAN_EXPIRES = READY + timedelta(seconds=3600)
ABSOLUTE = CREATED + timedelta(seconds=7893)


class FakeCodec:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.handoff = HandoffPayload(
            handoff_id=HANDOFF_ID,
            binding_id=str(BINDING_ID),
            audience=ORIGIN,
            link_token=LINK_TOKEN,
            provider_deadline=NOW_EPOCH + 300,
            issued_at=NOW_EPOCH - 1,
            expires_at=NOW_EPOCH + 270,
        )
        self.browser = BrowserHandoffPayload(
            handoff_id=HANDOFF_ID,
            flow_id=FLOW_ID,
            binding_id=str(BINDING_ID),
            audience=ORIGIN,
            link_token=LINK_TOKEN,
            provider_deadline=NOW_EPOCH + 300,
            issued_at=NOW_EPOCH - 1,
            expires_at=NOW_EPOCH + 270,
        )
        self.redirect = RedirectTicketPayload(
            link_session_id=str(SESSION_ID),
            binding_id=str(BINDING_ID),
            audience=ORIGIN,
            handoff_digest=hashlib.sha256(HANDOFF_ID.encode("ascii")).hexdigest(),
            flow_id=FLOW_ID,
            link_token=LINK_TOKEN,
            nonce=NONCE,
            issued_at=NOW_EPOCH,
            expires_at=NOW_EPOCH + 60,
        )
        self.fail_redirect_seal = False
        self.handoff_v2 = HandoffV2Payload(
            tenant_id=str(TENANT_ID), binding_id=str(BINDING_ID),
            intent_id="33333333-3333-4333-8333-333333333333",
            recovery_generation=7, issuer=ISSUER, handoff_id=HANDOFF_ID,
            line_user_id="U0123456789abcdef0123456789abcdef",
            issued_at="2030-01-02T02:54:05.000000Z",
            expires_at="2030-01-02T03:54:20.000000Z",
        )
        self.direct_handoff_v3 = DirectHandoffV3Payload(
            tenant_id=str(TENANT_ID), binding_id=str(BINDING_ID),
            intent_id=self.handoff_v2.intent_id, recovery_generation=7,
            issuer=ISSUER, handoff_id=HANDOFF_ID,
            line_user_id=self.handoff_v2.line_user_id,
            issued_at="2030-01-02T02:54:05.000000Z",
            expires_at="2030-01-02T03:54:20.000000Z",
        )
        self.browser_v2 = BrowserHandoffV2Payload(
            tenant_id=str(TENANT_ID), binding_id=str(BINDING_ID),
            intent_id=self.handoff_v2.intent_id, recovery_generation=7,
            issuer=ISSUER, handoff_id=HANDOFF_ID,
            line_user_id=self.handoff_v2.line_user_id, flow_id=FLOW_ID,
            target_user_id=None, target_membership_id=None,
            created_at="2030-01-02T02:54:05.000000Z",
            ready_at="2030-01-02T02:59:05.000000Z",
            human_expires_at="2030-01-02T03:59:05.000000Z",
            issued_at="2030-01-02T02:59:05.000000Z",
            expires_at="2030-01-02T05:05:38.000000Z",
        )
        self.redirect_v2: RedirectTicketV2Payload | None = None
        self.expire_redirect_v2 = False

    def open_handoff(self, token: str) -> HandoffPayload:
        self.calls.append(("open_handoff", token))
        return self.handoff

    def seal_browser(self, payload: BrowserHandoffPayload) -> SealedEnvelope:
        self.calls.append(("seal_browser", payload))
        return SealedEnvelope(token="lalb1.v1.iv.browser", expires_at=payload.expires_at)

    def open_browser(self, token: str) -> BrowserHandoffPayload:
        self.calls.append(("open_browser", token))
        return self.browser

    def seal_redirect(self, payload: RedirectTicketPayload) -> SealedEnvelope:
        self.calls.append(("seal_redirect", payload))
        if self.fail_redirect_seal:
            raise HandoffKeyUnavailableError("canary must not escape")
        return SealedEnvelope(token="lalr1.v1.iv.redirect", expires_at=payload.expires_at)

    def open_redirect(self, token: str) -> RedirectTicketPayload:
        self.calls.append(("open_redirect", token))
        return self.redirect

    def open_handoff_v2(self, token: str) -> HandoffV2Payload:
        self.calls.append(("open_handoff_v2", token))
        return self.handoff_v2

    def open_direct_v3(self, token: str) -> DirectHandoffV3Payload:
        self.calls.append(("open_direct_v3", token))
        return self.direct_handoff_v3

    def seal_browser_v2(self, payload: BrowserHandoffV2Payload) -> V2SealedEnvelope:
        self.calls.append(("seal_browser_v2", payload))
        self.browser_v2 = payload
        return V2SealedEnvelope(token="lalb2.v1.iv.browser", expires_at=payload.expires_at)

    def open_browser_v2(self, token: str) -> BrowserHandoffV2Payload:
        self.calls.append(("open_browser_v2", token))
        return self.browser_v2

    def seal_redirect_v2(self, payload: RedirectTicketV2Payload) -> V2SealedEnvelope:
        self.calls.append(("seal_redirect_v2", payload))
        self.redirect_v2 = payload
        return V2SealedEnvelope(token="lalr2.v1.iv.redirect", expires_at=payload.expires_at)

    def open_redirect_v2(self, token: str) -> RedirectTicketV2Payload:
        self.calls.append(("open_redirect_v2", token))
        if self.expire_redirect_v2:
            raise HandoffV2ExpiredTokenError(flow_id=FLOW_ID)
        assert self.redirect_v2 is not None
        return self.redirect_v2

    def subject_commitment_v2(self, **_: str) -> str:
        return "e" * 64


def make_service(codec: FakeCodec | None = None) -> tuple[LineAccountLinkConfirmationService, FakeCodec]:
    actual_codec = codec or FakeCodec()
    service = LineAccountLinkConfirmationService(
        codec=actual_codec,
        clock=lambda: NOW,
        flow_id_source=lambda: FLOW_ID,
    )
    return service, actual_codec


def target_browser(codec: FakeCodec) -> None:
    codec.browser_v2 = replace(
        codec.browser_v2,
        target_user_id=str(USER_ID),
        target_membership_id=str(MEMBERSHIP_ID),
    )


def make_challenge(*, expires_at: datetime | None = None) -> LineAccountLinkChallenge:
    return LineAccountLinkChallenge(
        link_session_id=SESSION_ID,
        binding_id=BINDING_ID,
        line_provider_id="LINE",
        line_channel_id="channel-id",
        destination="U0123456789abcdef0123456789abcdef",
        expires_at=expires_at or NOW + timedelta(seconds=180),
        raw_nonce=NONCE,
    )


def v2_snapshot(state: str = "PENDING_HUMAN", **overrides: object) -> LineAccountLinkIntentSnapshot:
    values: dict[str, object] = {
        "intent_id": UUID("33333333-3333-4333-8333-333333333333"),
        "tenant_id": TENANT_ID, "binding_id": BINDING_ID,
        "protocol_version": "LINE_ACCOUNT_LINK_V2", "recovery_generation": 7,
        "state": state, "created_at": CREATED,
        "cta_dispatch_committed_at": CREATED, "activation_expires_at": CREATED + timedelta(seconds=3600),
        "ready_at": READY, "human_expires_at": HUMAN_EXPIRES,
        "absolute_not_after": ABSOLUTE, "target_user_id": None,
        "target_membership_id": None, "attempt_id": None,
        "reservation_at": None, "provider_call_started_at": None,
        "provider_result_accepted_at": None, "link_session_id": None,
        "provider_completion_accept_until": None, "completion_status": None,
        "redirect_committed_at": None, "redirect_eligible": False,
        "state_version": 2, "reason_code": None, "audit_event_id": None,
    }
    values.update(overrides)
    return LineAccountLinkIntentSnapshot(**values)  # type: ignore[arg-type]


def test_v2_bootstrap_activates_once_and_seals_absolute_browser_capability() -> None:
    service, codec = make_service()
    observed: list[HandoffV2Payload] = []
    result = service.bootstrap(
        "lalh2.v1.iv.capsule",
        activate_v2=lambda payload: observed.append(payload) or v2_snapshot(),
    )
    assert observed == [codec.handoff_v2]
    assert result.flow_id == FLOW_ID
    assert result.browser_envelope.token.startswith("lalb2.")
    browser = next(value for name, value in codec.calls if name == "seal_browser_v2")
    assert browser.expires_at == "2030-01-02T05:05:38.000000Z"
    assert browser.human_expires_at == "2030-01-02T03:59:05.000000Z"
    assert browser.target_user_id is None and browser.target_membership_id is None
    assert codec.handoff_v2.line_user_id not in repr(result)


def test_v3_confirm_decrypts_original_capsule_without_redirect() -> None:
    service, codec = make_service()
    marker = object()
    received = []
    assert service.confirm_direct(
        "lald3.v1.iv.capsule", flow_id=FLOW_ID,
        complete_direct=lambda payload: received.append(payload) or marker,
    ) is marker
    assert received == [codec.direct_handoff_v3]
    assert codec.calls == [("open_direct_v3", "lald3.v1.iv.capsule")]


def test_v3_direct_bootstrap_uses_direct_codec_and_never_v1_handoff() -> None:
    class DirectDispatchObserved(Exception):
        pass

    class DirectCodec(FakeCodec):
        def open_handoff(self, token: str) -> HandoffPayload:
            pytest.fail("V3 handoff must not enter V1 codec")

        def open_handoff_v2(self, token: str) -> HandoffV2Payload:
            pytest.fail("V3 handoff must not enter V2 codec")

    codec = DirectCodec()
    service, _ = make_service(codec)
    activated: list[DirectHandoffV3Payload] = []

    def stop_after_direct_dispatch(payload: DirectHandoffV3Payload) -> None:
        activated.append(payload)
        raise DirectDispatchObserved

    with pytest.raises(DirectDispatchObserved):
        service.bootstrap(
            "lald3.v1.iv.capsule",
            activate_direct=stop_after_direct_dispatch,
        )

    assert activated == [codec.direct_handoff_v3]
    assert ("open_direct_v3", "lald3.v1.iv.capsule") in codec.calls
    assert not any(name == "open_handoff" for name, _ in codec.calls)


def test_v3_bootstrap_preserves_ciphertext_and_uses_earliest_product_deadline() -> None:
    service, codec = make_service()
    snapshot = v2_snapshot(
        "PENDING_DIRECT", protocol_version="LINE_DIRECT_LINK_V3",
        human_expires_at=NOW + timedelta(seconds=60),
    )
    capsule = "lald3.v1.iv.capsule"
    result = service.bootstrap(capsule, activate_direct=lambda _: snapshot)
    assert result.flow_id == FLOW_ID
    assert result.browser_envelope.token == capsule
    assert result.browser_envelope.expires_at == "2030-01-02T03:05:05.000000Z"
    assert [name for name, _ in codec.calls] == ["open_direct_v3"]


@pytest.mark.parametrize("earliest", ["encrypted", "human", "absolute"])
def test_v3_bootstrap_each_deadline_can_bound_original_cookie(earliest: str) -> None:
    service, codec = make_service()
    deadlines = {name: NOW + timedelta(seconds=180) for name in ("encrypted", "human", "absolute")}
    deadlines[earliest] = NOW + timedelta(seconds=30)
    codec.direct_handoff_v3 = replace(
        codec.direct_handoff_v3,
        expires_at=deadlines["encrypted"].strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    )
    snapshot = v2_snapshot(
        "PENDING_DIRECT", protocol_version="LINE_DIRECT_LINK_V3",
        human_expires_at=deadlines["human"], absolute_not_after=deadlines["absolute"],
    )
    capsule = "lald3.v1.iv.capsule"
    result = service.bootstrap(capsule, activate_direct=lambda _: snapshot)
    assert result.browser_envelope.token == capsule
    assert result.browser_envelope.expires_at == "2030-01-02T03:04:35.000000Z"
    assert [name for name, _ in codec.calls] == ["open_direct_v3"]


@pytest.mark.parametrize("override", [
    {"tenant_id": UUID("99999999-9999-4999-8999-999999999999")},
    {"protocol_version": "LINE_ACCOUNT_LINK_V2"},
    {"state": "PENDING_HUMAN"},
    {"human_expires_at": NOW},
    {"ready_at": None},
    {"recovery_generation": 8},
    {"binding_id": UUID("99999999-9999-4999-8999-999999999999")},
    {"intent_id": UUID("99999999-9999-4999-8999-999999999999")},
    {"target_user_id": USER_ID},
    {"target_membership_id": MEMBERSHIP_ID},
])
def test_v3_bootstrap_rejects_mismatched_or_expired_product_state(override) -> None:
    service, _ = make_service()
    values = {"protocol_version": "LINE_DIRECT_LINK_V3", **override}
    state = values.pop("state", "PENDING_DIRECT")
    snapshot = v2_snapshot(state, **values)
    with pytest.raises(LineAccountLinkConfirmationInvalidState):
        service.bootstrap("lald3.v1.iv.capsule", activate_direct=lambda _: snapshot)


def test_v2_initial_inspect_targets_browser_capability_without_mutating_intent() -> None:
    service, codec = make_service()
    snapshot = v2_snapshot()

    result = service.inspect(
        "lalb2.v1.iv.browser",
        flow_id=FLOW_ID,
        validate_binding=lambda _: pytest.fail("V1 callback must not run"),
        inspect_v2=lambda payload, evidence: LineAccountLinkV2InspectCallbackResult(
            snapshot=snapshot,
            authenticated_user_id=USER_ID,
            authenticated_membership_id=MEMBERSHIP_ID,
        ),
    )

    assert result.browser_envelope is not None
    assert codec.browser_v2.target_user_id == str(USER_ID)
    assert codec.browser_v2.target_membership_id == str(MEMBERSHIP_ID)
    assert codec.browser_v2.expires_at == "2030-01-02T05:05:38.000000Z"
    assert snapshot.target_user_id is None
    assert snapshot.target_membership_id is None

    second = service.inspect(
        "lalb2.v1.iv.browser",
        flow_id=FLOW_ID,
        validate_binding=lambda _: pytest.fail("V1 callback must not run"),
        inspect_v2=lambda payload, evidence: LineAccountLinkV2InspectCallbackResult(
            snapshot=snapshot,
            authenticated_user_id=USER_ID,
            authenticated_membership_id=MEMBERSHIP_ID,
        ),
    )
    assert second.status == "READY"
    assert second.browser_envelope is None
    assert [name for name, _ in codec.calls].count("seal_browser_v2") == 1


def test_v2_confirm_refuses_untargeted_browser_before_product_callback() -> None:
    service, _ = make_service()
    callbacks: list[str] = []

    with pytest.raises(LineAccountLinkConfirmationInvalidState):
        service.confirm(
            "lalb2.v1.iv.browser",
            flow_id=FLOW_ID,
            start=lambda _: pytest.fail("V1 callback must not run"),
            confirm_once_v2=lambda *_: callbacks.append("called"),
        )

    assert callbacks == []


@pytest.mark.parametrize(
    ("state", "kwargs", "expected"),
    [
        ("PENDING_HUMAN", {}, ("READY", "HUMAN", HUMAN_EXPIRES, True, True, False)),
        ("ISSUANCE_RESERVED", {"reservation_at": NOW}, ("ISSUING", "RESULT_ACCESS", ABSOLUTE, False, False, False)),
        ("CANCELLED", {}, ("CANCELLED", "RESULT_ACCESS", ABSOLUTE, False, False, False)),
        ("UNKNOWN", {}, ("UNKNOWN", "RESULT_ACCESS", ABSOLUTE, False, False, False)),
    ],
)
def test_v2_inspect_projects_closed_wire_matrix(state, kwargs, expected) -> None:
    service, _ = make_service()
    result = service.inspect(
        "lalb2.v1.iv.browser", flow_id=FLOW_ID,
        validate_binding=lambda _: pytest.fail("V1 callback must not run"),
        inspect_v2=lambda payload, evidence: LineAccountLinkV2InspectCallbackResult(
            snapshot=v2_snapshot(state, **kwargs),
            authenticated_user_id=USER_ID,
            authenticated_membership_id=MEMBERSHIP_ID,
        ),
    )
    assert isinstance(result, LineAccountLinkV2InspectResult)
    assert (result.status, result.deadline_kind, result.expires_at,
            result.can_confirm, result.can_cancel, result.can_redirect) == expected


@pytest.mark.parametrize(
    ("snapshot", "has_ticket", "expected"),
    [
        (v2_snapshot("PENDING_DELIVERY"), False, ("UNAVAILABLE", "NONE", None, False, False, False)),
        (v2_snapshot(), False, ("READY", "HUMAN", HUMAN_EXPIRES, True, True, False)),
        (v2_snapshot("EXPIRED", reason_code="HUMAN_WINDOW_EXPIRED"), False, ("EXPIRED", "HUMAN", HUMAN_EXPIRES, False, False, False)),
        (v2_snapshot("ISSUANCE_RESERVED", reservation_at=NOW), False, ("ISSUING", "RESULT_ACCESS", ABSOLUTE, False, False, False)),
        (v2_snapshot("SESSION_COMMITTED", completion_status="PENDING", provider_completion_accept_until=NOW + timedelta(seconds=660), redirect_eligible=True), True, ("WAITING_LINE", "PROVIDER_COMPLETION", NOW + timedelta(seconds=660), False, False, True)),
        (v2_snapshot("SESSION_COMMITTED", completion_status="PENDING", provider_completion_accept_until=NOW + timedelta(seconds=660), redirect_committed_at=NOW), True, ("WAITING_LINE", "PROVIDER_COMPLETION", NOW + timedelta(seconds=660), False, False, False)),
        (v2_snapshot("SESSION_COMMITTED", completion_status="PENDING", provider_completion_accept_until=NOW + timedelta(seconds=660)), False, ("UNKNOWN", "RESULT_ACCESS", ABSOLUTE, False, False, False)),
        (v2_snapshot("CONSUMED"), False, ("COMPLETED", "RESULT_ACCESS", ABSOLUTE, False, False, False)),
        (v2_snapshot("CANCELLED"), False, ("CANCELLED", "RESULT_ACCESS", ABSOLUTE, False, False, False)),
        (v2_snapshot("EXPIRED", reason_code="COMPLETION_SESSION_EXPIRED", completion_status="EXPIRED", provider_completion_accept_until=NOW + timedelta(seconds=660), human_expires_at=None), False, ("EXPIRED", "PROVIDER_COMPLETION", NOW + timedelta(seconds=660), False, False, False)),
        (v2_snapshot("FAILED", reason_code="COMPLETION_SESSION_FAILED", completion_status="FAILED", failure_reason_proven=True, provider_rejection_proven=True), False, ("PROVIDER_REJECTED", "RESULT_ACCESS", ABSOLUTE, False, False, False)),
        (v2_snapshot("FAILED"), False, ("UNAVAILABLE", "NONE", None, False, False, False)),
        (v2_snapshot("UNKNOWN"), False, ("UNKNOWN", "RESULT_ACCESS", ABSOLUTE, False, False, False)),
        (v2_snapshot("INVALID", human_expires_at=None), False, ("UNAVAILABLE", "NONE", None, False, False, False)),
    ],
)
def test_v2_projection_covers_exact_fourteen_row_contract(snapshot, has_ticket, expected) -> None:
    result = _project_v2(snapshot, has_ticket=has_ticket)
    assert (result.status, result.deadline_kind, result.expires_at,
            result.can_confirm, result.can_cancel, result.can_redirect) == expected


def test_v2_projection_requires_exact_terminal_reason_and_proven_provider_failure() -> None:
    completion_expired_without_session = _project_v2(
        v2_snapshot(
            "EXPIRED",
            reason_code="COMPLETION_SESSION_EXPIRED",
            completion_status=None,
            provider_completion_accept_until=None,
        ),
        has_ticket=False,
    )
    human_expired = _project_v2(
        v2_snapshot("EXPIRED", reason_code="HUMAN_WINDOW_EXPIRED"),
        has_ticket=False,
    )
    unproven_failure = _project_v2(
        v2_snapshot(
            "FAILED",
            reason_code="COMPLETION_SESSION_FAILED",
            completion_status="FAILED",
            failure_reason_proven=False,
            provider_rejection_proven=False,
        ),
        has_ticket=False,
    )
    proven_failure = _project_v2(
        v2_snapshot(
            "FAILED",
            reason_code="COMPLETION_SESSION_FAILED",
            completion_status="FAILED",
            failure_reason_proven=True,
            provider_rejection_proven=True,
        ),
        has_ticket=False,
    )
    known_non_provider_failure = _project_v2(
        v2_snapshot(
            "FAILED",
            reason_code="COMPLETION_SESSION_FAILED",
            completion_status="FAILED",
            failure_reason_proven=True,
            provider_rejection_proven=False,
        ),
        has_ticket=False,
    )

    assert completion_expired_without_session.__dict__ == {
        "status": "UNAVAILABLE",
        "deadline_kind": "NONE",
        "expires_at": None,
        "can_confirm": False,
        "can_cancel": False,
        "can_redirect": False,
        "browser_envelope": None,
    }
    assert (human_expired.status, human_expired.deadline_kind, human_expired.expires_at) == (
        "EXPIRED", "HUMAN", HUMAN_EXPIRES,
    )
    assert (
        unproven_failure.status,
        unproven_failure.deadline_kind,
        unproven_failure.expires_at,
    ) == ("UNAVAILABLE", "NONE", None)
    assert (
        known_non_provider_failure.status,
        known_non_provider_failure.deadline_kind,
        known_non_provider_failure.expires_at,
    ) == ("UNAVAILABLE", "RESULT_ACCESS", ABSOLUTE)
    assert proven_failure.status == "PROVIDER_REJECTED"


def test_v2_confirm_only_winner_seals_target_browser_and_redirect() -> None:
    service, codec = make_service()
    target_browser(codec)
    callback_result = LineAccountLinkV2ConfirmCallbackResult(
        disposition=ProviderSessionCommitDisposition.COMMITTED_NOW,
        snapshot=v2_snapshot(
            "SESSION_COMMITTED", target_user_id=USER_ID,
            target_membership_id=MEMBERSHIP_ID, attempt_id=ATTEMPT_ID,
            reservation_at=NOW - timedelta(seconds=4),
            provider_call_started_at=NOW - timedelta(seconds=3),
            provider_result_accepted_at=NOW - timedelta(seconds=1),
            link_session_id=SESSION_ID,
            provider_completion_accept_until=NOW + timedelta(seconds=667),
            completion_status="PENDING",
        ),
        link_token=LINK_TOKEN,
        raw_nonce=NONCE,
        provider_response_received_at=NOW - timedelta(seconds=2),
    )
    result = service.confirm(
        "lalb2.v1.iv.browser", flow_id=FLOW_ID,
        start=lambda _: pytest.fail("V1 callback must not run"),
        confirm_once_v2=lambda payload, digest: callback_result,
    )
    assert result.redirect_envelope.token.startswith("lalr2.")
    assert result.browser_envelope.token.startswith("lalb2.")
    ticket = codec.redirect_v2
    assert ticket is not None
    assert ticket.provider_response_received_at == "2030-01-02T03:04:03.000000Z"
    assert ticket.session_expires_at == "2030-01-02T03:15:12.000000Z"
    assert LINK_TOKEN not in repr(result) and NONCE not in repr(result)


def test_v2_nonwinner_callback_result_cannot_carry_partial_raw_material() -> None:
    for fields in (
        {"link_token": LINK_TOKEN},
        {"raw_nonce": NONCE},
        {"provider_response_received_at": NOW},
    ):
        with pytest.raises(ValueError):
            LineAccountLinkV2ConfirmCallbackResult(
                disposition=ProviderSessionCommitDisposition.TERMINAL,
                snapshot=v2_snapshot("UNKNOWN"),
                **fields,
            )


def test_v2_redirect_forwards_only_digest_evidence_and_requires_commit_winner() -> None:
    service, codec = make_service()
    target_browser(codec)
    callback_result = LineAccountLinkV2ConfirmCallbackResult(
        disposition=ProviderSessionCommitDisposition.COMMITTED_NOW,
        snapshot=v2_snapshot(
            "SESSION_COMMITTED", target_user_id=USER_ID,
            target_membership_id=MEMBERSHIP_ID, attempt_id=ATTEMPT_ID,
            reservation_at=NOW - timedelta(seconds=4),
            provider_call_started_at=NOW - timedelta(seconds=3),
            provider_result_accepted_at=NOW - timedelta(seconds=1),
            link_session_id=SESSION_ID,
            provider_completion_accept_until=NOW + timedelta(seconds=667),
            completion_status="PENDING",
        ), link_token=LINK_TOKEN, raw_nonce=NONCE,
        provider_response_received_at=NOW - timedelta(seconds=2),
    )
    service.confirm("lalb2.v1.iv.browser", flow_id=FLOW_ID,
                    start=lambda _: pytest.fail("V1"),
                    confirm_once_v2=lambda *_: callback_result)
    seen: list[VerifiedV2RedirectEvidence] = []
    result = service.redirect(
        "lalr2.v1.iv.redirect", flow_id=FLOW_ID,
        mark_redirect_committed=lambda _: pytest.fail("V1"),
        commit_redirect_v2=lambda evidence: seen.append(evidence) or V2RedirectCommitResult(
            disposition=V2RedirectCommitDisposition.COMMITTED_NOW,
            snapshot=callback_result.snapshot,
        ),
    )
    assert result.location == (
        "https://access.line.me/dialog/bot/accountLink?"
        f"linkToken={LINK_TOKEN}&nonce={NONCE}"
    )
    assert len(seen) == 1 and seen[0].nonce_digest == hashlib.sha256(NONCE.encode("ascii")).hexdigest()
    assert NONCE not in repr(seen[0])


def test_v2_inspect_treats_authenticated_expired_redirect_as_missing_without_reseal() -> None:
    service, codec = make_service()
    codec.expire_redirect_v2 = True
    seen: list[object] = []
    result = service.inspect(
        "lalb2.v1.iv.browser", flow_id=FLOW_ID,
        validate_binding=lambda _: pytest.fail("V1"),
        redirect_token="lalr2.v1.iv.expired",
        inspect_v2=lambda payload, evidence: LineAccountLinkV2InspectCallbackResult(
            snapshot=(seen.append(evidence) or v2_snapshot(
                "SESSION_COMMITTED", completion_status="PENDING",
                provider_completion_accept_until=NOW + timedelta(seconds=660),
            )),
            authenticated_user_id=USER_ID,
            authenticated_membership_id=MEMBERSHIP_ID,
        ),
    )
    assert seen == [None]
    assert result.status == "UNKNOWN"
    assert result.deadline_kind == "RESULT_ACCESS"
    assert not any(name == "seal_redirect_v2" for name, _ in codec.calls)


def test_bootstrap_opens_capsule_and_reseals_browser_envelope_without_extending_deadlines() -> None:
    service, codec = make_service()

    result = service.bootstrap("lalh1.v1.iv.capsule")

    assert result.flow_id == FLOW_ID
    assert result.browser_envelope.token == "lalb1.v1.iv.browser"
    assert [name for name, _ in codec.calls] == ["open_handoff", "seal_browser"]
    browser = codec.calls[1][1]
    assert isinstance(browser, BrowserHandoffPayload)
    assert browser.handoff_id == HANDOFF_ID
    assert browser.flow_id == FLOW_ID
    assert browser.provider_deadline == codec.handoff.provider_deadline
    assert browser.issued_at == codec.handoff.issued_at
    assert browser.expires_at == codec.handoff.expires_at
    assert LINK_TOKEN not in repr(browser)
    assert "lalb1.v1.iv.browser" not in repr(result)


def test_inspect_validates_exact_flow_then_binding_and_returns_only_safe_state() -> None:
    service, codec = make_service()
    observed: list[UUID] = []

    result = service.inspect(
        "lalb1.v1.iv.browser",
        flow_id=FLOW_ID,
        validate_binding=lambda binding_id: observed.append(binding_id),
    )

    assert observed == [BINDING_ID]
    assert result.status == "READY"
    assert result.expires_at == NOW + timedelta(seconds=270)
    assert result.__dict__ == {"status": "READY", "expires_at": NOW + timedelta(seconds=270)}
    assert [name for name, _ in codec.calls] == ["open_browser"]


def test_flow_mismatch_fails_before_identity_or_product_callback() -> None:
    service, codec = make_service()
    callbacks: list[str] = []

    with pytest.raises(LineAccountLinkConfirmationInvalidState):
        service.inspect(
            "lalb1.v1.iv.browser",
            flow_id="AQEBAQEBAQEBAQEBAQEBAQ",
            validate_binding=lambda _: callbacks.append("binding"),
        )

    assert callbacks == []
    assert [name for name, _ in codec.calls] == ["open_browser"]


def test_cancel_decrypts_and_matches_flow_without_product_callback() -> None:
    service, codec = make_service()

    service.cancel("lalb1.v1.iv.browser", flow_id=FLOW_ID)

    assert [name for name, _ in codec.calls] == ["open_browser"]


def test_cancel_flow_mismatch_is_invalid_and_cannot_authorize_cookie_deletion() -> None:
    service, codec = make_service()

    with pytest.raises(LineAccountLinkConfirmationInvalidState):
        service.cancel(
            "lalb1.v1.iv.browser",
            flow_id="AQEBAQEBAQEBAQEBAQEBAQ",
        )

    assert [name for name, _ in codec.calls] == ["open_browser"]


def test_confirm_commits_product_before_sealing_bounded_redirect_ticket() -> None:
    service, codec = make_service()
    call_order: list[str] = []
    verified: list[VerifiedLineAccountLinkHandoff] = []

    def start(handoff: VerifiedLineAccountLinkHandoff) -> LineAccountLinkChallenge:
        call_order.append("start")
        verified.append(handoff)
        return make_challenge()

    result = service.confirm(
        "lalb1.v1.iv.browser",
        flow_id=FLOW_ID,
        start=start,
    )
    call_order.extend(name for name, _ in codec.calls if name == "seal_redirect")

    assert call_order == ["start", "seal_redirect"]
    assert verified == [
        VerifiedLineAccountLinkHandoff(
            binding_id=BINDING_ID,
            handoff_digest=hashlib.sha256(HANDOFF_ID.encode("ascii")).hexdigest(),
            capsule_expires_at=NOW + timedelta(seconds=270),
            provider_deadline=NOW + timedelta(seconds=300),
        )
    ]
    ticket = next(value for name, value in codec.calls if name == "seal_redirect")
    assert isinstance(ticket, RedirectTicketPayload)
    assert ticket.link_session_id == str(SESSION_ID)
    assert ticket.flow_id == FLOW_ID
    assert ticket.issued_at == NOW_EPOCH
    assert ticket.expires_at == NOW_EPOCH + 60
    assert result.redirect_envelope.token == "lalr1.v1.iv.redirect"
    assert "lalr1.v1.iv.redirect" not in repr(result)


def test_confirm_post_commit_seal_failure_is_restart_required_not_retryable() -> None:
    codec = FakeCodec()
    codec.fail_redirect_seal = True
    service, _ = make_service(codec)
    starts: list[str] = []

    with pytest.raises(LineAccountLinkConfirmationRestartRequired) as exc_info:
        service.confirm(
            "lalb1.v1.iv.browser",
            flow_id=FLOW_ID,
            start=lambda _: starts.append("committed") or make_challenge(),
        )

    assert starts == ["committed"]
    assert "canary" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


@pytest.mark.parametrize("remaining", [14, 15])
def test_confirm_requires_at_least_fifteen_whole_seconds_after_product_commit(
    remaining: int,
) -> None:
    service, codec = make_service()

    if remaining == 14:
        with pytest.raises(LineAccountLinkConfirmationRestartRequired):
            service.confirm(
                "lalb1.v1.iv.browser",
                flow_id=FLOW_ID,
                start=lambda _: make_challenge(expires_at=NOW + timedelta(seconds=74)),
            )
        assert not any(name == "seal_redirect" for name, _ in codec.calls)
    else:
        result = service.confirm(
            "lalb1.v1.iv.browser",
            flow_id=FLOW_ID,
            start=lambda _: make_challenge(expires_at=NOW + timedelta(seconds=75)),
        )
        assert result.redirect_envelope.expires_at == NOW_EPOCH + 15


def test_redirect_precomputes_fixed_location_before_product_transition() -> None:
    service, codec = make_service()
    observed: list[VerifiedLineAccountLinkRedirect] = []

    result = service.redirect(
        "lalr1.v1.iv.redirect",
        flow_id=FLOW_ID,
        mark_redirect_committed=lambda redirect: observed.append(redirect),
    )

    assert len(observed) == 1
    verified = observed[0]
    assert verified.link_session_id == SESSION_ID
    assert verified.binding_id == BINDING_ID
    assert verified.ticket_expires_at == NOW + timedelta(seconds=60)
    assert verified.official_location == result.location
    assert result.location == (
        "https://access.line.me/dialog/bot/accountLink?"
        "linkToken=LINE_LINK_TOKEN_TEST&"
        f"nonce={NONCE}"
    )
    for canary in (LINK_TOKEN, NONCE, result.location):
        assert canary not in repr(verified)


def test_redirect_flow_mismatch_never_calls_product() -> None:
    service, _ = make_service()
    callbacks: list[str] = []

    with pytest.raises(LineAccountLinkConfirmationInvalidState):
        service.redirect(
            "lalr1.v1.iv.redirect",
            flow_id="AQEBAQEBAQEBAQEBAQEBAQ",
            mark_redirect_committed=lambda _: callbacks.append("mark"),
        )

    assert callbacks == []


def test_authenticated_expired_redirect_is_terminal_only_after_exact_flow_match() -> None:
    service, codec = make_service()
    callbacks: list[str] = []

    def expired(_: str) -> RedirectTicketPayload:
        raise HandoffExpiredTokenError(flow_id=FLOW_ID)

    codec.open_redirect = expired  # type: ignore[method-assign]
    with pytest.raises(LineAccountLinkConfirmationTerminalState):
        service.redirect(
            "lalr1.v1.iv.expired",
            flow_id=FLOW_ID,
            mark_redirect_committed=lambda _: callbacks.append("mark"),
        )
    assert callbacks == []

    with pytest.raises(LineAccountLinkConfirmationInvalidState):
        service.redirect(
            "lalr1.v1.iv.expired",
            flow_id="AQEBAQEBAQEBAQEBAQEBAQ",
            mark_redirect_committed=lambda _: callbacks.append("mark"),
        )
    assert callbacks == []
