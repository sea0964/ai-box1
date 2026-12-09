from __future__ import annotations

import asyncio
import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import pytest

from app.auth import ExternalIdentity
from app.line_account_link_auth import (
    LineAccountLinkAuthError,
    LineAccountLinkAuthErrorCode,
)
from app.line_account_link_confirmation import (
    LineAccountLinkBootstrapResult,
    LineAccountLinkConfirmResult,
    LineAccountLinkConfirmationInvalidState,
    LineAccountLinkConfirmationRestartRequired,
    LineAccountLinkConfirmationTerminalState,
    LineAccountLinkInspectResult,
    LineAccountLinkRedirectResult,
    LineAccountLinkV2BootstrapResult,
    LineAccountLinkV2ConfirmResult,
    LineAccountLinkV2InspectResult,
)
from app.line_account_link_api import LineAccountLinkASGIMiddleware
from app.line_account_link_gateway import LineAccountLinkGatewayHandler, _set_cookie
from app.line_account_link_handoff import (
    HandoffInvalidTokenError,
    SealedEnvelope,
    V2SealedEnvelope,
)
from app.line_account_link_intent_service import (
    LineAccountLinkIntentError,
    LineAccountLinkIntentErrorCode,
    V2RedirectCommitDisposition,
    V2RedirectCommitResult,
)
from app.line_account_link_service import (
    LineAccountLinkError,
    LineAccountLinkErrorCode,
)


NOW = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
FLOW_ID = "AAECAwQFBgcICQoLDA0ODw"
HANDOFF_COOKIE = f"__Secure-aibox-line-handoff-v1-{FLOW_ID}"
REDIRECT_COOKIE = f"__Secure-aibox-line-redirect-v1-{FLOW_ID}"
BROWSER_WIRE_TOKEN = f"lalb1.v1.{'A' * 16}.{'B' * 22}"
REDIRECT_WIRE_TOKEN = f"lalr1.v1.{'C' * 16}.{'D' * 22}"
V2_BROWSER_WIRE_TOKEN = f"lalb2.v1.{'A' * 16}.{'B' * 22}"
V2_REDIRECT_WIRE_TOKEN = f"lalr2.v1.{'C' * 16}.{'D' * 22}"
V3_DIRECT_WIRE_TOKEN = f"lald3.v1.{'A' * 16}.{'B' * 22}"
OFFICIAL_LOCATION = (
    "https://access.line.me/dialog/bot/accountLink?"
    "linkToken=LINE_LINK_TOKEN_TEST&"
    "nonce=ICEiIyQlJicoKSorLC0uLzAxMjM0NTY3ODk6Ozw9Pj8"
)
IDENTITY = ExternalIdentity(
    provider="KEYCLOAK",
    issuer="https://id.example.test/realms/aibox",
    subject="subject-1",
    username="user",
    email="user@example.test",
    assurance="STANDARD",
)


@dataclass
class FakeConfirmation:
    calls: list[tuple[str, tuple[Any, ...]]]
    thread_ids: list[int]
    confirm_error: Exception | None = None
    redirect_error: Exception | None = None

    def bootstrap(self, capsule: str) -> LineAccountLinkBootstrapResult:
        self.calls.append(("bootstrap", (capsule,)))
        self.thread_ids.append(threading.get_ident())
        return LineAccountLinkBootstrapResult(
            flow_id=FLOW_ID,
            browser_envelope=SealedEnvelope(
                token=BROWSER_WIRE_TOKEN,
                expires_at=int((NOW + timedelta(seconds=120)).timestamp()),
            ),
        )

    def inspect(self, token: str, *, flow_id: str, validate_binding):
        self.calls.append(("inspect", (token, flow_id)))
        self.thread_ids.append(threading.get_ident())
        validate_binding(UUID("01234567-89ab-4cde-8f01-23456789abcd"))
        return LineAccountLinkInspectResult(
            status="READY",
            expires_at=NOW + timedelta(seconds=120),
        )

    def cancel(self, token: str, *, flow_id: str) -> None:
        self.calls.append(("cancel", (token, flow_id)))
        self.thread_ids.append(threading.get_ident())

    def confirm(self, token: str, *, flow_id: str, start):
        self.calls.append(("confirm", (token, flow_id)))
        self.thread_ids.append(threading.get_ident())
        if self.confirm_error is not None:
            raise self.confirm_error
        start("verified-handoff")
        return LineAccountLinkConfirmResult(
            flow_id=flow_id,
            redirect_envelope=SealedEnvelope(
                token=REDIRECT_WIRE_TOKEN,
                expires_at=int((NOW + timedelta(seconds=45)).timestamp()),
            ),
        )

    def redirect(self, token: str, *, flow_id: str, mark_redirect_committed):
        self.calls.append(("redirect", (token, flow_id)))
        self.thread_ids.append(threading.get_ident())
        if self.redirect_error is not None:
            raise self.redirect_error
        mark_redirect_committed("verified-redirect")
        return LineAccountLinkRedirectResult(location=OFFICIAL_LOCATION)


def make_handler(
    confirmation: FakeConfirmation,
    *,
    auth_error: LineAccountLinkAuthError | None = None,
    start_error: LineAccountLinkError | None = None,
    callback_thread_ids: list[int] | None = None,
    activate_direct=None,
    complete_direct=None,
) -> tuple[LineAccountLinkGatewayHandler, list[tuple[str, Any]]]:
    callbacks: list[tuple[str, Any]] = []

    async def authenticate(raw: bytes) -> ExternalIdentity:
        callbacks.append(("authenticate", raw))
        if auth_error is not None:
            raise auth_error
        return IDENTITY

    def validate_binding(identity: ExternalIdentity, binding_id: UUID) -> None:
        if callback_thread_ids is not None:
            callback_thread_ids.append(threading.get_ident())
        callbacks.append(("validate_binding", (identity, binding_id)))

    def start(identity: ExternalIdentity, verified: object) -> object:
        if callback_thread_ids is not None:
            callback_thread_ids.append(threading.get_ident())
        callbacks.append(("start", (identity, verified)))
        if start_error is not None:
            raise start_error
        return object()

    def mark(verified: object) -> None:
        if callback_thread_ids is not None:
            callback_thread_ids.append(threading.get_ident())
        callbacks.append(("mark", verified))

    return (
        LineAccountLinkGatewayHandler(
            public_origin="https://box.example.test",
            clock=lambda: NOW,
            confirmation=confirmation,
            authenticate=authenticate,
            validate_binding=validate_binding,
            start=start,
            mark_redirect_committed=mark,
            capability_state=lambda: (200, "DISABLED_READY"),
            activate_direct=activate_direct,
            complete_direct=complete_direct,
        ),
        callbacks,
    )


@pytest.mark.parametrize("replay", (False, True))
def test_v3_confirm_returns_named_terminal_without_official_redirect(replay) -> None:
    from app.line_account_link_intent_service import DirectCompletionResult, DirectCompletionDisposition
    class Confirmation:
        def confirm_direct(self, token, *, flow_id, complete_direct):
            assert token == V3_DIRECT_WIRE_TOKEN
            assert flow_id == FLOW_ID
            return complete_direct("verified-direct-payload")
    result = DirectCompletionResult(
        disposition=(DirectCompletionDisposition.ALREADY_CONSUMED if replay else DirectCompletionDisposition.COMMITTED_NOW),
        identity_link_id=UUID("01234567-89ab-4cde-8f01-23456789abcd"),
        account_display_name="測試允許帳號",
    )
    calls = []
    handler, callbacks = make_handler(
        Confirmation(), complete_direct=lambda *args: calls.append(args) or result,
    )
    response = asyncio.run(handler.confirm(b"Bearer test", FLOW_ID, V3_DIRECT_WIRE_TOKEN))
    assert response.status_code == 200
    assert json.loads(response.body) == {"version": "V3", "status": "COMPLETED", "account_display_name": "測試允許帳號"}
    assert calls == [(IDENTITY, "verified-direct-payload", FLOW_ID)]
    assert callbacks == [("authenticate", b"Bearer test")]
    assert len(response.set_cookies) == 1
    assert f"handoff-v3-{FLOW_ID}" in response.set_cookies[0]
    assert "Max-Age=0" in response.set_cookies[0]


@pytest.mark.parametrize("error,status,cleared", [
    (LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH), 404, True),
    (LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.STORAGE_FAILURE), 503, False),
    (HandoffInvalidTokenError("invalid"), 400, True),
    (RuntimeError("response interrupted"), 503, False),
])
def test_v3_confirm_errors_preserve_only_retryable_flow(error, status, cleared):
    class Confirmation:
        def confirm_direct(self, token, *, flow_id, complete_direct):
            return complete_direct("verified-payload")
    def complete(*args):
        raise error
    handler, callbacks = make_handler(Confirmation(), complete_direct=complete)
    response = asyncio.run(handler.confirm(b"Bearer test", FLOW_ID, V3_DIRECT_WIRE_TOKEN))
    assert response.status_code == status
    assert bool(response.set_cookies) is cleared
    assert callbacks == [("authenticate", b"Bearer test")]


def test_v3_confirm_auth_required_keeps_original_cookie_without_completion():
    handler, _ = make_handler(
        FakeConfirmation([], []),
        auth_error=LineAccountLinkAuthError(LineAccountLinkAuthErrorCode.UNAUTHORIZED),
        complete_direct=lambda *args: pytest.fail("must authenticate first"),
    )
    response = asyncio.run(handler.confirm(b"Bearer test", FLOW_ID, V3_DIRECT_WIRE_TOKEN))
    assert response.status_code == 401
    assert response.set_cookies == ()


@dataclass
class FakeV2Confirmation:
    inspect_result: LineAccountLinkV2InspectResult
    calls: list[tuple[str, object]]

    def bootstrap(self, capsule: str, *, activate_v2):
        self.calls.append(("bootstrap", capsule))
        activate_v2("handoff-v2")
        return LineAccountLinkV2BootstrapResult(
            flow_id=FLOW_ID,
            browser_envelope=V2SealedEnvelope(
                token=V2_BROWSER_WIRE_TOKEN,
                expires_at="2030-01-02T03:06:05.123456Z",
            ),
        )

    def inspect(self, token: str, *, flow_id: str, validate_binding, inspect_v2, redirect_token=None):
        self.calls.append(("inspect", (token, redirect_token)))
        inspect_v2("browser-v2", "evidence-v2" if redirect_token else None)
        return self.inspect_result

    def cancel(self, token: str, *, flow_id: str, cancel_v2):
        self.calls.append(("cancel", token))
        return cancel_v2("browser-v2")

    def confirm(self, token: str, *, flow_id: str, start, confirm_once_v2):
        self.calls.append(("confirm", token))
        confirm_once_v2("browser-v2", "f" * 64)
        return LineAccountLinkV2ConfirmResult(
            flow_id=flow_id,
            browser_envelope=V2SealedEnvelope(
                token=V2_BROWSER_WIRE_TOKEN,
                expires_at="2030-01-02T05:00:00.000000Z",
            ),
            redirect_envelope=V2SealedEnvelope(
                token=V2_REDIRECT_WIRE_TOKEN,
                expires_at="2030-01-02T03:04:50.000000Z",
            ),
        )

    def redirect(self, token: str, *, flow_id: str, mark_redirect_committed, commit_redirect_v2):
        self.calls.append(("redirect", token))
        commit_redirect_v2("evidence-v2")
        return LineAccountLinkRedirectResult(location=OFFICIAL_LOCATION)


def make_v2_handler(
    confirmation: FakeV2Confirmation,
    *,
    clock=lambda: NOW.replace(microsecond=123456),
) -> tuple[LineAccountLinkGatewayHandler, list[tuple[str, object]]]:
    calls: list[tuple[str, object]] = []

    async def authenticate(_: bytes) -> ExternalIdentity:
        return IDENTITY

    return LineAccountLinkGatewayHandler(
        public_origin="https://box.example.test",
        clock=clock,
        confirmation=confirmation,
        authenticate=authenticate,
        validate_binding=lambda *_: pytest.fail("V1 validate"),
        start=lambda *_: pytest.fail("V1 start"),
        mark_redirect_committed=lambda *_: pytest.fail("V1 redirect"),
        activate_v2=lambda value: calls.append(("activate", value)) or object(),
        inspect_v2=lambda identity, payload, evidence: calls.append(("inspect", (identity, payload, evidence))) or object(),
        cancel_v2=lambda payload: calls.append(("cancel", payload)) or object(),
        confirm_once_v2=lambda identity, payload, digest: calls.append(("confirm", (identity, payload, digest))) or object(),
        commit_redirect_v2=lambda evidence: calls.append(("redirect", evidence)) or V2RedirectCommitResult(
            disposition=V2RedirectCommitDisposition.COMMITTED_NOW,
            snapshot=object(),  # type: ignore[arg-type]
        ),
        capability_state=lambda: (200, "HANDOFF_PRIMITIVE_READY"),
    ), calls


def test_v3_direct_handoff_bootstrap_activates_without_v1_fallback() -> None:
    activated: list[object] = []
    direct_payload = object()

    class FakeDirectConfirmation:
        def bootstrap(self, capsule: str, *, activate_direct) -> LineAccountLinkV2BootstrapResult:
            assert capsule == V3_DIRECT_WIRE_TOKEN
            activate_direct(direct_payload)
            return LineAccountLinkV2BootstrapResult(
                flow_id=FLOW_ID,
                browser_envelope=V2SealedEnvelope(
                    token=V3_DIRECT_WIRE_TOKEN,
                    expires_at="2030-01-02T03:06:05.123456Z",
                ),
            )

    handler, callbacks = make_handler(
        FakeDirectConfirmation(), activate_direct=activated.append
    )  # type: ignore[arg-type]

    result = asyncio.run(handler.bootstrap(V3_DIRECT_WIRE_TOKEN))

    assert result.status_code == 200
    assert json.loads(result.body)["status"] == "BOOTSTRAPPED"
    assert activated == [direct_payload]
    assert len(result.set_cookies) == 1
    assert V3_DIRECT_WIRE_TOKEN in result.set_cookies[0]
    assert V2_BROWSER_WIRE_TOKEN not in result.set_cookies[0]
    assert callbacks == []


@pytest.mark.parametrize("code, expected_status", [
    (LineAccountLinkIntentErrorCode.NOT_FOUND, 404),
    (LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH, 404),
    (LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE, 404),
    (LineAccountLinkIntentErrorCode.STORAGE_FAILURE, 503),
    (LineAccountLinkIntentErrorCode.INVALID_STATE, 400),
])
def test_direct_bootstrap_activation_errors_return_bounded_response(code, expected_status) -> None:
    class Confirmation:
        def bootstrap(self, capsule, *, activate_direct):
            return activate_direct(object())
    def activate(payload):
        raise LineAccountLinkIntentError(code)
    handler, callbacks = make_handler(Confirmation(), activate_direct=activate)
    response = asyncio.run(handler.bootstrap(V3_DIRECT_WIRE_TOKEN))
    assert response.status_code == expected_status
    assert response.set_cookies == ()
    assert callbacks == []


def test_v3_bootstrap_without_runtime_callback_never_falls_back_to_v1() -> None:
    confirmation = FakeConfirmation([], [])
    handler, callbacks = make_handler(confirmation)
    result = asyncio.run(handler.bootstrap(V3_DIRECT_WIRE_TOKEN))
    assert result.status_code == 503
    assert result.set_cookies == ()
    assert confirmation.calls == []
    assert callbacks == []


def test_v2_gateway_bootstrap_inspect_cancel_confirm_and_redirect_contract() -> None:
    async def scenario() -> None:
        inspect_result = LineAccountLinkV2InspectResult(
            status="READY", deadline_kind="HUMAN",
            expires_at=NOW + timedelta(seconds=3600),
            can_confirm=True, can_cancel=True, can_redirect=False,
            browser_envelope=V2SealedEnvelope(
                token=V2_BROWSER_WIRE_TOKEN,
                expires_at="2030-01-02T05:00:00.000000Z",
            ),
        )
        confirmation = FakeV2Confirmation(inspect_result, [])
        handler, calls = make_v2_handler(confirmation)

        bootstrap = await handler.bootstrap("lalh2.v1.iv.capsule")
        assert bootstrap.status_code == 200
        assert bootstrap.set_cookies[0].startswith(
            f"__Secure-aibox-line-handoff-v2-{FLOW_ID}={V2_BROWSER_WIRE_TOKEN};"
        )

        inspect = await handler.inspect(
            b"Bearer token", FLOW_ID, V2_BROWSER_WIRE_TOKEN,
            V2_REDIRECT_WIRE_TOKEN,
        )
        assert json.loads(inspect.body) == {
            "version": "V2", "status": "READY",
            "server_time": "2030-01-02T03:04:05.123456Z",
            "deadline_kind": "HUMAN",
            "expires_at": "2030-01-02T04:04:05.000000Z",
            "can_confirm": True, "can_cancel": True, "can_redirect": False,
        }
        assert inspect.set_cookies[0].startswith(
            f"__Secure-aibox-line-handoff-v2-{FLOW_ID}={V2_BROWSER_WIRE_TOKEN};"
        )

        cancel = await handler.cancel(FLOW_ID, V2_BROWSER_WIRE_TOKEN)
        assert cancel.status_code == 204 and cancel.set_cookies == ()

        confirm = await handler.confirm(b"Bearer token", FLOW_ID, V2_BROWSER_WIRE_TOKEN)
        assert confirm.status_code == 204
        assert len(confirm.set_cookies) == 2
        assert confirm.set_cookies[0].startswith("__Secure-aibox-line-handoff-v2-")
        assert confirm.set_cookies[1].startswith("__Secure-aibox-line-redirect-v2-")
        assert all(len(value.encode("ascii")) <= 4096 for value in confirm.set_cookies)

        redirect = await handler.redirect(FLOW_ID, V2_REDIRECT_WIRE_TOKEN)
        assert redirect.status_code == 303
        assert (b"location", OFFICIAL_LOCATION.encode("ascii")) in redirect.headers
        assert calls[0] == ("activate", "handoff-v2")

    asyncio.run(scenario())


def test_v2_cookie_builder_accepts_exact_per_purpose_wire_maxima() -> None:
    for prefix, maximum, redirect, expiry, full_maximum in (
        ("lalb2", 1784, False, "2030-01-02T05:15:38.000000Z", 1933),
        ("lalr2", 3491, True, "2030-01-02T03:05:05.000000Z", 3639),
    ):
        fixed = f"{prefix}.v1.{'A' * 16}."
        token = fixed + ("B" * (maximum - len(fixed)))
        assert len(token.encode("ascii")) == maximum
        cookie = _set_cookie(
            public_origin="https://box.example.test",
            flow_id=FLOW_ID,
            redirect=redirect,
            envelope=V2SealedEnvelope(token=token, expires_at=expiry),
            clock=lambda: NOW,
        )
        assert len(cookie.encode("ascii")) == full_maximum < 4096

        with pytest.raises(HandoffInvalidTokenError):
            _set_cookie(
                public_origin="https://box.example.test",
                flow_id=FLOW_ID,
                redirect=redirect,
                envelope=V2SealedEnvelope(token=token + "B", expires_at=expiry),
                clock=lambda: NOW,
            )


def test_bootstrap_runs_codec_off_event_loop_and_sets_exact_flow_cookie() -> None:
    async def scenario() -> None:
        loop_thread = threading.get_ident()
        confirmation = FakeConfirmation([], [])
        handler, _ = make_handler(confirmation)

        result = await handler.bootstrap("lalh1.v1.iv.capsule")

        assert result.status_code == 200
        assert result.body == (
            b'{"status":"BOOTSTRAPPED","flow_id":"AAECAwQFBgcICQoLDA0ODw"}'
        )
        assert confirmation.thread_ids and confirmation.thread_ids[0] != loop_thread
        assert result.set_cookies == (
            f"{HANDOFF_COOKIE}={BROWSER_WIRE_TOKEN}; "
            "Path=/api/v1/integrations/line/account-links; HttpOnly; Secure; "
            "SameSite=Strict; Max-Age=120",
        )

    asyncio.run(scenario())


def test_every_synchronous_handoff_operation_runs_off_the_event_loop_thread() -> None:
    async def scenario() -> None:
        loop_thread = threading.get_ident()
        confirmation = FakeConfirmation([], [])
        callback_thread_ids: list[int] = []
        handler, _ = make_handler(
            confirmation,
            callback_thread_ids=callback_thread_ids,
        )

        assert (await handler.bootstrap("lalh1.v1.iv.capsule")).status_code == 200
        assert (
            await handler.inspect(b"Bearer token", FLOW_ID, "browser-token")
        ).status_code == 200
        assert (await handler.cancel(FLOW_ID, "browser-token")).status_code == 204
        assert (
            await handler.confirm(b"Bearer token", FLOW_ID, "browser-token")
        ).status_code == 204
        assert (await handler.redirect(FLOW_ID, "redirect-token")).status_code == 303

        assert len(confirmation.thread_ids) == 5
        assert callback_thread_ids
        assert all(thread_id != loop_thread for thread_id in confirmation.thread_ids)
        assert all(thread_id != loop_thread for thread_id in callback_thread_ids)

    asyncio.run(scenario())


def test_inspect_authenticates_then_returns_only_exact_redacted_state() -> None:
    async def scenario() -> None:
        confirmation = FakeConfirmation([], [])
        handler, callbacks = make_handler(confirmation)

        result = await handler.inspect(b"Bearer token", FLOW_ID, "browser-token")

        assert result.status_code == 200
        assert result.body == (
            b'{"status":"READY","expires_at":"2030-01-02T03:06:05Z"}'
        )
        assert result.set_cookies == ()
        assert callbacks[0] == ("authenticate", b"Bearer token")
        assert callbacks[1][0] == "validate_binding"

    asyncio.run(scenario())


def test_confirm_success_clears_only_handoff_and_sets_flow_redirect_cookie() -> None:
    async def scenario() -> None:
        confirmation = FakeConfirmation([], [])
        handler, callbacks = make_handler(confirmation)

        result = await handler.confirm(b"Bearer token", FLOW_ID, "browser-token")

        assert result.status_code == 204
        assert result.body == b""
        assert callbacks[-1][0] == "start"
        assert result.set_cookies == (
            f"{HANDOFF_COOKIE}=; Path=/api/v1/integrations/line/account-links; "
            "HttpOnly; Secure; SameSite=Strict; Max-Age=0; "
            "Expires=Thu, 01 Jan 1970 00:00:00 GMT",
            f"{REDIRECT_COOKIE}={REDIRECT_WIRE_TOKEN}; "
            "Path=/api/v1/integrations/line/account-links; HttpOnly; Secure; "
            "SameSite=Strict; Max-Age=45",
        )

    asyncio.run(scenario())


def test_confirm_auth_failure_keeps_cookies_and_product_conflict_clears_handoff_only() -> None:
    async def scenario() -> None:
        unauthorized = LineAccountLinkAuthError(
            LineAccountLinkAuthErrorCode.UNAUTHORIZED
        )
        confirmation = FakeConfirmation([], [])
        handler, _ = make_handler(confirmation, auth_error=unauthorized)
        result = await handler.confirm(b"Bearer bad", FLOW_ID, "browser-token")
        assert result.status_code == 401
        assert result.set_cookies == ()
        assert b"AUTHENTICATION_REQUIRED" in result.body

        conflict = LineAccountLinkError(
            LineAccountLinkErrorCode.INVALID_OR_REPLAYED
        )
        confirmation = FakeConfirmation([], [])
        handler, _ = make_handler(confirmation, start_error=conflict)
        result = await handler.confirm(b"Bearer token", FLOW_ID, "browser-token")
        assert result.status_code == 409
        assert b"LINE_ACCOUNT_LINK_RESTART_REQUIRED" in result.body
        assert len(result.set_cookies) == 1
        assert result.set_cookies[0].startswith(f"{HANDOFF_COOKIE}=;")
        assert REDIRECT_COOKIE not in result.set_cookies[0]

    asyncio.run(scenario())


def test_confirm_post_commit_restart_is_409_and_never_tombstones_redirect() -> None:
    async def scenario() -> None:
        confirmation = FakeConfirmation(
            [], [], confirm_error=LineAccountLinkConfirmationRestartRequired()
        )
        handler, _ = make_handler(confirmation)

        result = await handler.confirm(b"Bearer token", FLOW_ID, "browser-token")

        assert result.status_code == 409
        assert len(result.set_cookies) == 1
        assert result.set_cookies[0].startswith(f"{HANDOFF_COOKIE}=;")
        assert REDIRECT_COOKIE not in "".join(result.set_cookies)

    asyncio.run(scenario())


def test_copied_same_flow_success_and_conflict_response_orders_preserve_redirect() -> None:
    async def scenario() -> None:
        confirmation = FakeConfirmation([], [])
        handler, _ = make_handler(confirmation)
        starts = 0

        def copied_flow_start(identity: ExternalIdentity, verified: object) -> object:
            nonlocal starts
            assert identity is IDENTITY
            assert verified == "verified-handoff"
            starts += 1
            if starts == 2:
                raise LineAccountLinkError(
                    LineAccountLinkErrorCode.INVALID_OR_REPLAYED
                )
            return object()

        handler._start = copied_flow_start  # type: ignore[attr-defined]
        success = await handler.confirm(b"Bearer token", FLOW_ID, "browser-token")
        conflict = await handler.confirm(b"Bearer token", FLOW_ID, "browser-token")

        assert success.status_code == 204
        assert conflict.status_code == 409
        assert len(conflict.set_cookies) == 1
        assert conflict.set_cookies[0].startswith(f"{HANDOFF_COOKIE}=;")
        assert REDIRECT_COOKIE not in "".join(conflict.set_cookies)

        def apply_response(jar: dict[str, str], result: Any) -> dict[str, str]:
            updated = dict(jar)
            for set_cookie in result.set_cookies:
                name_value = set_cookie.split(";", 1)[0]
                name, value = name_value.split("=", 1)
                if value:
                    updated[name] = value
                else:
                    updated.pop(name, None)
            return updated

        initial = {HANDOFF_COOKIE: "browser-token"}
        for response_order in ((success, conflict), (conflict, success)):
            jar = dict(initial)
            for response in response_order:
                jar = apply_response(jar, response)
            assert HANDOFF_COOKIE not in jar
            assert jar[REDIRECT_COOKIE] == REDIRECT_WIRE_TOKEN

    asyncio.run(scenario())


def test_confirm_cookie_clock_failure_after_commit_is_restart_not_400_or_503() -> None:
    async def scenario() -> None:
        confirmation = FakeConfirmation([], [])
        handler, _ = make_handler(confirmation)
        handler._clock = lambda: NOW + timedelta(seconds=46)  # type: ignore[attr-defined]

        result = await handler.confirm(b"Bearer token", FLOW_ID, "browser-token")

        assert result.status_code == 409
        assert b"LINE_ACCOUNT_LINK_RESTART_REQUIRED" in result.body
        assert len(result.set_cookies) == 1
        assert result.set_cookies[0].startswith(f"{HANDOFF_COOKIE}=;")
        assert REDIRECT_COOKIE not in "".join(result.set_cookies)

    asyncio.run(scenario())


def test_confirm_diagnostics_distinguish_cookie_emission_from_post_commit_failure(
    caplog,
) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.INFO)
        confirmation = FakeConfirmation([], [])
        handler, _ = make_handler(confirmation)

        success = await handler.confirm(b"Bearer token", FLOW_ID, "browser-token")
        assert success.status_code == 204
        assert "diagnostic=CONFIRM_REDIRECT_COOKIE_EMITTED" in caplog.text
        assert FLOW_ID not in caplog.text
        assert REDIRECT_WIRE_TOKEN not in caplog.text

        caplog.clear()
        handler._clock = lambda: NOW + timedelta(seconds=46)  # type: ignore[attr-defined]
        failed = await handler.confirm(b"Bearer token", FLOW_ID, "browser-token")
        assert failed.status_code == 409
        assert "diagnostic=CONFIRM_POST_COMMIT_RESPONSE_BUILD_FAILED" in caplog.text
        assert FLOW_ID not in caplog.text
        assert REDIRECT_WIRE_TOKEN not in caplog.text

    asyncio.run(scenario())


def test_redirect_gateway_diagnostics_are_fixed_and_secret_free(caplog) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.INFO)
        confirmation = FakeConfirmation([], [])
        handler, _ = make_handler(confirmation)

        missing = await handler.redirect(FLOW_ID, None)
        assert missing.status_code == 303
        assert "diagnostic=REDIRECT_GATEWAY_COOKIE_ABSENT" in caplog.text

        caplog.clear()
        success = await handler.redirect(FLOW_ID, "redirect-token")
        assert success.status_code == 303
        assert success.headers == ((b"location", OFFICIAL_LOCATION.encode()),)
        assert "diagnostic=REDIRECT_GATEWAY_OFFICIAL_COMMITTED" in caplog.text
        assert FLOW_ID not in caplog.text
        assert "redirect-token" not in caplog.text
        assert "LINE_LINK_TOKEN_TEST" not in caplog.text

        caplog.clear()
        confirmation.redirect_error = HandoffInvalidTokenError("secret-exception-canary")
        rejected = await handler.redirect(FLOW_ID, "secret-cookie-canary")
        assert rejected.status_code == 303
        assert "diagnostic=REDIRECT_GATEWAY_TICKET_INVALID" in caplog.text
        assert "secret-exception-canary" not in caplog.text
        assert "secret-cookie-canary" not in caplog.text

    asyncio.run(scenario())


def test_confirm_corrupt_post_commit_envelope_is_bounded_before_raw_header_send() -> None:
    async def scenario() -> None:
        confirmation = FakeConfirmation([], [])

        def corrupt_confirm(token: str, *, flow_id: str, start):
            start("verified-handoff")
            return LineAccountLinkConfirmResult(
                flow_id=flow_id,
                redirect_envelope=SealedEnvelope(
                    token="lalr1.v1.AAAAAAAAAAAAAAAA.non-ascii-\u975eASCII\r\n",
                    expires_at=int((NOW + timedelta(seconds=45)).timestamp()),
                ),
            )

        confirmation.confirm = corrupt_confirm  # type: ignore[method-assign]
        handler, callbacks = make_handler(confirmation)

        result = await handler.confirm(b"Bearer token", FLOW_ID, "browser-token")

        assert callbacks[-1][0] == "start"
        assert result.status_code == 409
        assert b"LINE_ACCOUNT_LINK_RESTART_REQUIRED" in result.body
        assert len(result.set_cookies) == 1
        assert result.set_cookies[0].startswith(f"{HANDOFF_COOKIE}=;")
        assert "\u975eASCII" not in repr(result)

        sent: list[dict[str, Any]] = []

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await LineAccountLinkASGIMiddleware._send(
            {"method": "POST"},
            send,
            result,
        )
        assert sent[0]["status"] == 409
        for name, value in sent[0]["headers"]:
            name.decode("ascii")
            value.decode("ascii")
        assert "\u975eASCII" not in repr(sent)

        confirmation = FakeConfirmation([], [])

        def corrupt_flow_confirm(token: str, *, flow_id: str, start):
            start("verified-handoff")
            return LineAccountLinkConfirmResult(
                flow_id=flow_id + "\r\nx-injected",
                redirect_envelope=SealedEnvelope(
                    token=REDIRECT_WIRE_TOKEN,
                    expires_at=int((NOW + timedelta(seconds=45)).timestamp()),
                ),
            )

        confirmation.confirm = corrupt_flow_confirm  # type: ignore[method-assign]
        handler, callbacks = make_handler(confirmation)
        corrupt_flow = await handler.confirm(
            b"Bearer token",
            FLOW_ID,
            "browser-token",
        )
        assert callbacks[-1][0] == "start"
        assert corrupt_flow.status_code == 409
        assert len(corrupt_flow.set_cookies) == 1
        assert corrupt_flow.set_cookies[0].startswith(f"{HANDOFF_COOKIE}=;")
        assert "x-injected" not in repr(corrupt_flow)

    asyncio.run(scenario())


def test_cancel_is_idempotent_and_only_matched_cookie_is_deleted() -> None:
    async def scenario() -> None:
        confirmation = FakeConfirmation([], [])
        handler, _ = make_handler(confirmation)
        missing = await handler.cancel(FLOW_ID, None)
        assert missing.status_code == 204
        assert missing.set_cookies == ()
        assert confirmation.calls == []

        matched = await handler.cancel(FLOW_ID, "browser-token")
        assert matched.status_code == 204
        assert len(matched.set_cookies) == 1
        assert matched.set_cookies[0].startswith(f"{HANDOFF_COOKIE}=;")

        def invalid_cancel(token: str, *, flow_id: str) -> None:
            raise LineAccountLinkConfirmationInvalidState()

        confirmation.cancel = invalid_cancel  # type: ignore[method-assign]
        invalid = await handler.cancel(FLOW_ID, "tampered")
        assert invalid.status_code == 400
        assert invalid.set_cookies == ()

    asyncio.run(scenario())


def test_redirect_success_commits_then_deletes_ticket_and_failure_never_leaks_state() -> None:
    async def scenario() -> None:
        confirmation = FakeConfirmation([], [])
        handler, callbacks = make_handler(confirmation)
        result = await handler.redirect(FLOW_ID, "redirect-token")
        assert result.status_code == 303
        assert result.body == b""
        assert result.headers == ((b"location", OFFICIAL_LOCATION.encode()),)
        assert callbacks[-1][0] == "mark"
        assert len(result.set_cookies) == 1
        assert result.set_cookies[0].startswith(f"{REDIRECT_COOKIE}=;")

        confirmation = FakeConfirmation(
            [], [], redirect_error=LineAccountLinkConfirmationInvalidState()
        )
        handler, _ = make_handler(confirmation)
        invalid = await handler.redirect(FLOW_ID, "tampered")
        assert invalid.status_code == 303
        assert invalid.headers == (
            (b"location", b"/line/account-link/result?status=restart"),
        )
        assert invalid.set_cookies == ()

        confirmation = FakeConfirmation(
            [], [], redirect_error=LineAccountLinkError(LineAccountLinkErrorCode.EXPIRED)
        )
        handler, _ = make_handler(confirmation)
        terminal = await handler.redirect(FLOW_ID, "valid-but-expired")
        assert terminal.status_code == 303
        assert len(terminal.set_cookies) == 1
        assert terminal.set_cookies[0].startswith(f"{REDIRECT_COOKIE}=;")

    asyncio.run(scenario())


def test_redirect_exact_expired_ticket_and_post_commit_response_failure_clear_only_redirect() -> None:
    async def scenario() -> None:
        confirmation = FakeConfirmation(
            [], [], redirect_error=LineAccountLinkConfirmationTerminalState()
        )
        handler, _ = make_handler(confirmation)
        expired = await handler.redirect(FLOW_ID, "authenticated-expired-ticket")
        assert expired.status_code == 303
        assert expired.headers == (
            (b"location", b"/line/account-link/result?status=restart"),
        )
        assert len(expired.set_cookies) == 1
        assert expired.set_cookies[0].startswith(f"{REDIRECT_COOKIE}=;")

        confirmation = FakeConfirmation([], [])

        def fail_after_commit(token: str, *, flow_id: str, mark_redirect_committed):
            mark_redirect_committed("verified-redirect")
            raise RuntimeError("response-build-canary")

        confirmation.redirect = fail_after_commit  # type: ignore[method-assign]
        handler, callbacks = make_handler(confirmation)
        failed = await handler.redirect(FLOW_ID, "authenticated-ticket")
        assert callbacks[-1][0] == "mark"
        assert failed.status_code == 303
        assert failed.headers == (
            (b"location", b"/line/account-link/result?status=restart"),
        )
        assert len(failed.set_cookies) == 1
        assert failed.set_cookies[0].startswith(f"{REDIRECT_COOKIE}=;")
        assert b"response-build-canary" not in failed.body

        confirmation = FakeConfirmation([], [])

        def corrupt_location(token: str, *, flow_id: str, mark_redirect_committed):
            mark_redirect_committed("verified-redirect")
            return LineAccountLinkRedirectResult(
                location=OFFICIAL_LOCATION + "\r\nx-injected: sensitive-canary"
            )

        confirmation.redirect = corrupt_location  # type: ignore[method-assign]
        handler, callbacks = make_handler(confirmation)
        corrupt = await handler.redirect(FLOW_ID, "authenticated-ticket")
        assert callbacks[-1][0] == "mark"
        assert corrupt.status_code == 303
        assert corrupt.headers == (
            (b"location", b"/line/account-link/result?status=restart"),
        )
        assert len(corrupt.set_cookies) == 1
        assert corrupt.set_cookies[0].startswith(f"{REDIRECT_COOKIE}=;")
        assert b"sensitive-canary" not in corrupt.body

        confirmation = FakeConfirmation([], [])
        long_location = (
            "https://access.line.me/dialog/bot/accountLink?linkToken="
            + "%3F" * 350
            + "&nonce="
            + "A" * 43
        )

        def valid_long_location(token: str, *, flow_id: str, mark_redirect_committed):
            mark_redirect_committed("verified-redirect")
            return LineAccountLinkRedirectResult(location=long_location)

        confirmation.redirect = valid_long_location  # type: ignore[method-assign]
        handler, callbacks = make_handler(confirmation)
        long_result = await handler.redirect(FLOW_ID, "authenticated-ticket")
        assert callbacks[-1][0] == "mark"
        assert 1_024 < len(long_location.encode("ascii")) <= 2_048
        assert long_result.status_code == 303
        assert long_result.headers == ((b"location", long_location.encode("ascii")),)
        assert len(long_result.set_cookies) == 1

    asyncio.run(scenario())


def test_redirect_persistence_failure_keeps_exact_flow_cookie_for_bounded_retry() -> None:
    async def scenario() -> None:
        confirmation = FakeConfirmation(
            [],
            [],
            redirect_error=LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE),
        )
        handler, _ = make_handler(confirmation)

        result = await handler.redirect(FLOW_ID, "authenticated-ticket")

        assert result.status_code == 303
        assert result.headers == (
            (b"location", b"/line/account-link/result?status=restart"),
        )
        assert result.set_cookies == ()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error_code",
    (
        LineAccountLinkIntentErrorCode.STORAGE_FAILURE,
        LineAccountLinkIntentErrorCode.NOT_FOUND,
        LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH,
        LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE,
        LineAccountLinkIntentErrorCode.INVALID_STATE,
        LineAccountLinkIntentErrorCode.UNSUPPORTED_PROTOCOL,
        LineAccountLinkIntentErrorCode.VERSION_CONFLICT,
    ),
)
def test_v2_redirect_intent_failure_is_fixed_readback_without_retry_or_detail(
    error_code: LineAccountLinkIntentErrorCode,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        confirmation = FakeV2Confirmation(
            LineAccountLinkV2InspectResult(
                status="READY",
                deadline_kind="HUMAN",
                expires_at=NOW + timedelta(seconds=3600),
                can_confirm=True,
                can_cancel=True,
                can_redirect=False,
            ),
            [],
        )
        handler, _ = make_v2_handler(confirmation)
        callbacks: list[object] = []

        def reject_once(evidence: object) -> object:
            callbacks.append(evidence)
            raise LineAccountLinkIntentError(error_code)

        handler._commit_redirect_v2 = reject_once  # type: ignore[attr-defined]
        caplog.set_level(logging.WARNING)

        result = await handler.redirect(FLOW_ID, V2_REDIRECT_WIRE_TOKEN)

        assert result.status_code == 303
        assert result.headers == (
            (b"location", b"/line/account-link"),
        )
        assert result.body == b""
        assert callbacks == ["evidence-v2"]
        assert confirmation.calls == [("redirect", V2_REDIRECT_WIRE_TOKEN)]
        assert result.set_cookies == ()
        assert error_code.value not in caplog.text
        assert "evidence-v2" not in caplog.text
        assert "diagnostic=REDIRECT_GATEWAY_V2_COMMIT_READBACK_REQUIRED" in caplog.text

    asyncio.run(scenario())


def test_v2_terminal_redirect_returns_to_same_flow_readback_and_deletes_only_ticket() -> None:
    async def scenario() -> None:
        class TerminalConfirmation(FakeV2Confirmation):
            def redirect(self, *args, **kwargs):
                self.calls.append(("redirect", args[0]))
                raise LineAccountLinkConfirmationTerminalState()

        confirmation = TerminalConfirmation(
            LineAccountLinkV2InspectResult(
                status="WAITING_LINE",
                deadline_kind="PROVIDER_COMPLETION",
                expires_at=NOW + timedelta(seconds=660),
                can_confirm=False,
                can_cancel=False,
                can_redirect=False,
            ),
            [],
        )
        handler, _ = make_v2_handler(confirmation)

        result = await handler.redirect(FLOW_ID, V2_REDIRECT_WIRE_TOKEN)

        assert result.status_code == 303
        assert result.headers == ((b"location", b"/line/account-link"),)
        assert len(result.set_cookies) == 1
        assert "redirect-v2" in result.set_cookies[0]
        assert "handoff-v2" not in result.set_cookies[0]

    asyncio.run(scenario())


def test_capability_probe_exposes_only_bounded_state() -> None:
    async def scenario() -> None:
        confirmation = FakeConfirmation([], [])
        handler, callbacks = make_handler(confirmation)

        result = await handler.capability_health()

        assert result.status_code == 200
        assert result.body == b'{"status":"DISABLED_READY"}'
        assert callbacks == []
        assert confirmation.calls == []

    asyncio.run(scenario())


def test_capability_probe_rejects_invalid_status_state_pairs() -> None:
    async def scenario() -> None:
        for invalid_pair in (
            (200, "KEY_CACHE_UNAVAILABLE"),
            (503, "DISABLED_READY"),
            (200, "UNKNOWN"),
            (418, "HANDOFF_PRIMITIVE_READY"),
        ):
            confirmation = FakeConfirmation([], [])
            handler, _ = make_handler(confirmation)
            handler._capability_state = lambda pair=invalid_pair: pair  # type: ignore[attr-defined]

            result = await handler.capability_health()

            assert result.status_code == 503
            assert result.body == b'{"status":"KEY_CACHE_UNAVAILABLE"}'

    asyncio.run(scenario())
