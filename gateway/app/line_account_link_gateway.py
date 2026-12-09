from __future__ import annotations

import logging
import math
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Protocol
from uuid import UUID

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from app.auth import ExternalIdentity
from app.line_account_link_api import LineAccountLinkHttpResult
from app.line_account_link_auth import (
    LineAccountLinkAuthError,
    LineAccountLinkAuthErrorCode,
)
from app.line_account_link_confirmation import (
    LineAccountLinkConfirmationInvalidState,
    LineAccountLinkConfirmationRestartRequired,
    LineAccountLinkConfirmationService,
    LineAccountLinkConfirmationTerminalState,
    LineAccountLinkV2InspectResult,
)
from app.line_account_link_handoff import (
    HandoffDisabledError,
    HandoffInvalidTokenError,
    HandoffKeyUnavailableError,
    SealedEnvelope,
    V2SealedEnvelope,
)
from app.line_account_link_intent_service import (
    LineAccountLinkIntentError,
    LineAccountLinkIntentErrorCode,
)
from app.line_account_link_service import (
    LineAccountLinkChallenge,
    LineAccountLinkError,
    LineAccountLinkErrorCode,
    VerifiedLineAccountLinkHandoff,
    VerifiedLineAccountLinkRedirect,
)


logger = logging.getLogger(__name__)


_COOKIE_PATH = "/api/v1/integrations/line/account-links"
_ALLOWED_CAPABILITY_RESULTS = {
    (200, "HANDOFF_PRIMITIVE_READY"),
    (200, "DISABLED_READY"),
    (503, "RECOVERY_FENCED"),
    (503, "KEY_CACHE_UNAVAILABLE"),
}
_COOKIE_WIRE_SEGMENT = re.compile(r"[A-Za-z0-9_-]+\Z", re.ASCII)
_FLOW_ID = re.compile(r"[A-Za-z0-9_-]{22}\Z", re.ASCII)
_LINE_ACCOUNT_LINK_LOCATION_BASE = (
    "https://access.line.me/dialog/bot/accountLink?linkToken="
)
_LINE_ACCOUNT_LINK_LOCATION_COMPONENT = re.compile(
    r"(?:[A-Za-z0-9_.~-]|%[0-9A-F]{2})+\Z",
    re.ASCII,
)
_MESSAGES = {
    "LINE_ACCOUNT_LINK_INVALID": "連結狀態無效，請回到 LINE 重新開始。",
    "LINE_ACCOUNT_LINK_RESTART_REQUIRED": "連結狀態已失效，請回到 LINE 重新開始。",
    "LINE_ACCOUNT_LINK_UNAVAILABLE": "目前無法使用這個 LINE 帳號連結。",
    "AUTHENTICATION_REQUIRED": "請重新登入後再開始 LINE 帳號連結。",
    "TEMPORARILY_UNAVAILABLE": "LINE 帳號連結服務暫時無法使用，請稍後重新開始。",
}


def _log_diagnostic(operation: str, reason: str, *, success: bool = False) -> None:
    log = logger.info if success else logger.warning
    log("line_account_link_%s diagnostic=%s", operation, reason)


class _Confirmation(Protocol):
    def bootstrap(self, capsule: str, **kwargs): ...

    def inspect(self, browser_token: str, *, flow_id: str, validate_binding, **kwargs): ...

    def cancel(self, browser_token: str, *, flow_id: str, **kwargs): ...

    def confirm(self, browser_token: str, *, flow_id: str, start, **kwargs): ...

    def confirm_direct(self, browser_token: str, *, flow_id: str, complete_direct): ...

    def redirect(
        self,
        redirect_token: str,
        *,
        flow_id: str,
        mark_redirect_committed,
        **kwargs,
    ): ...


def _json_error(status_code: int, code: str) -> LineAccountLinkHttpResult:
    return LineAccountLinkHttpResult.json(
        status_code,
        {"detail": {"code": code, "message": _MESSAGES[code]}},
    )


def _restart_redirect(
    *, set_cookies: tuple[str, ...] = ()
) -> LineAccountLinkHttpResult:
    return LineAccountLinkHttpResult.empty(
        303,
        headers=((b"location", b"/line/account-link/result?status=restart"),),
        set_cookies=set_cookies,
    )


def _v2_readback_redirect(
    *, set_cookies: tuple[str, ...] = ()
) -> LineAccountLinkHttpResult:
    return LineAccountLinkHttpResult.empty(
        303,
        headers=((b"location", b"/line/account-link"),),
        set_cookies=set_cookies,
    )


def _require_utc_now(clock: Callable[[], datetime]) -> datetime:
    now = clock()
    if (
        not isinstance(now, datetime)
        or now.tzinfo is None
        or now.utcoffset() != timedelta(0)
    ):
        raise HandoffKeyUnavailableError("LINE handoff clock is unavailable")
    return now.astimezone(timezone.utc)


def _cookie_name(
    *, public_origin: str, flow_id: str, redirect: bool, version: int = 1
) -> str:
    purpose = "redirect" if redirect else "handoff"
    if public_origin.startswith("https://"):
        return f"__Secure-aibox-line-{purpose}-v{version}-{flow_id}"
    return f"aibox-line-{purpose}-test-v{version}-{flow_id}"


def _cookie_attributes(*, secure: bool) -> str:
    attributes = f"Path={_COOKIE_PATH}; HttpOnly"
    if secure:
        attributes += "; Secure"
    return attributes + "; SameSite=Strict"


def _set_cookie(
    *,
    public_origin: str,
    flow_id: str,
    redirect: bool,
    envelope: SealedEnvelope | V2SealedEnvelope,
    clock: Callable[[], datetime],
) -> str:
    try:
        token = envelope.token
        raw_token = token.encode("ascii")
        parts = token.split(".")
        version = 3 if parts and parts[0] == "lald3" else (
            2 if parts and parts[0] in {"lalb2", "lalr2"} else 1
        )
        expected_prefix = "lald3" if version == 3 and not redirect else f"lal{'r' if redirect else 'b'}{version}"
        maximum = 1_102 if version == 3 else (
            (3_491 if redirect else 1_784) if version == 2 else 2_048
        )
        ciphertext_maximum = 1_046 if version == 3 else (
            maximum if version == 2 else 1_728
        )
        if version in {2, 3}:
            expiry = datetime.strptime(
                envelope.expires_at, "%Y-%m-%dT%H:%M:%S.%fZ"
            ).replace(tzinfo=timezone.utc)
            expiry_valid = (
                isinstance(envelope.expires_at, str)
                and len(envelope.expires_at) == 27
                and expiry.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                == envelope.expires_at
            )
        else:
            expiry = envelope.expires_at
            expiry_valid = type(expiry) is int
        valid_wire = (
            1 <= len(raw_token) <= maximum
            and len(parts) == 4
            and parts[0] == expected_prefix
            and 1 <= len(parts[1]) <= 32
            and _COOKIE_WIRE_SEGMENT.fullmatch(parts[1]) is not None
            and len(parts[2]) == 16
            and _COOKIE_WIRE_SEGMENT.fullmatch(parts[2]) is not None
            and 22 <= len(parts[3]) <= ciphertext_maximum
            and _COOKIE_WIRE_SEGMENT.fullmatch(parts[3]) is not None
            and expiry_valid
            and isinstance(flow_id, str)
            and _FLOW_ID.fullmatch(flow_id) is not None
        )
    except (AttributeError, TypeError, UnicodeEncodeError, ValueError):
        valid_wire = False
    if not valid_wire:
        raise HandoffInvalidTokenError("LINE handoff cookie envelope is invalid")
    now = _require_utc_now(clock)
    remaining = math.floor(
        (expiry - now).total_seconds()
        if version in {2, 3}
        else expiry - now.timestamp()
    )
    if remaining < 1:
        raise HandoffInvalidTokenError("LINE handoff is expired")
    name = _cookie_name(
        public_origin=public_origin,
        flow_id=flow_id,
        redirect=redirect,
        version=version,
    )
    attributes = _cookie_attributes(secure=public_origin.startswith("https://"))
    result = f"{name}={token}; {attributes}; Max-Age={remaining}"
    if len(result.encode("ascii")) > 4_096:
        raise HandoffInvalidTokenError("LINE handoff cookie is too large")
    return result


def _delete_cookie(
    *, public_origin: str, flow_id: str, redirect: bool, version: int = 1
) -> str:
    name = _cookie_name(
        public_origin=public_origin,
        flow_id=flow_id,
        redirect=redirect,
        version=version,
    )
    attributes = _cookie_attributes(secure=public_origin.startswith("https://"))
    return (
        f"{name}=; {attributes}; Max-Age=0; "
        "Expires=Thu, 01 Jan 1970 00:00:00 GMT"
    )


def _line_account_link_location_header(location: str) -> bytes:
    try:
        encoded = location.encode("ascii")
    except (AttributeError, UnicodeEncodeError):
        raise HandoffInvalidTokenError(
            "LINE account-link Location is invalid"
        ) from None
    if not (1 <= len(encoded) <= 2_048) or not location.startswith(
        _LINE_ACCOUNT_LINK_LOCATION_BASE
    ):
        raise HandoffInvalidTokenError("LINE account-link Location is invalid")
    components = location[len(_LINE_ACCOUNT_LINK_LOCATION_BASE) :].split("&nonce=")
    if len(components) != 2 or any(
        _LINE_ACCOUNT_LINK_LOCATION_COMPONENT.fullmatch(component) is None
        for component in components
    ):
        raise HandoffInvalidTokenError("LINE account-link Location is invalid")
    return encoded


def _format_utc_second(value: datetime) -> str:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() != timedelta(0)
        or value.microsecond != 0
    ):
        raise HandoffKeyUnavailableError("LINE handoff timestamp is unavailable")
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_utc_microsecond(value: datetime) -> str:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() != timedelta(0)
    ):
        raise HandoffKeyUnavailableError("LINE handoff timestamp is unavailable")
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class LineAccountLinkGatewayHandler:
    """HTTP mapping for the reviewed account-link confirmation primitive.

    Every synchronous codec, URL, identity and Product callback is dispatched
    through Starlette's threadpool. Callback implementations own and close
    their database transaction before returning.
    """

    def __init__(
        self,
        *,
        public_origin: str,
        clock: Callable[[], datetime],
        confirmation: LineAccountLinkConfirmationService | _Confirmation,
        authenticate: Callable[[bytes], Awaitable[ExternalIdentity]],
        validate_binding: Callable[[ExternalIdentity, UUID], None],
        start: Callable[
            [ExternalIdentity, VerifiedLineAccountLinkHandoff],
            LineAccountLinkChallenge,
        ],
        mark_redirect_committed: Callable[[VerifiedLineAccountLinkRedirect], None],
        capability_state: Callable[[], tuple[int, str]],
        operation_available: Callable[[], bool] | None = None,
        activate_v2: Callable[[object], object] | None = None,
        inspect_v2: Callable[[ExternalIdentity, object, object | None], object] | None = None,
        cancel_v2: Callable[[object], object] | None = None,
        confirm_once_v2: Callable[[ExternalIdentity, object, str], object] | None = None,
        commit_redirect_v2: Callable[[object], object] | None = None,
        activate_direct: Callable[[object], object] | None = None,
        complete_direct: Callable[[ExternalIdentity, object, str], object] | None = None,
    ) -> None:
        self._public_origin = public_origin
        self._clock = clock
        self._confirmation = confirmation
        self._authenticate = authenticate
        self._validate_binding = validate_binding
        self._start = start
        self._mark_redirect_committed = mark_redirect_committed
        self._capability_state = capability_state
        self._operation_available = operation_available or (lambda: True)
        self._activate_v2 = activate_v2
        self._inspect_v2 = inspect_v2
        self._cancel_v2 = cancel_v2
        self._confirm_once_v2 = confirm_once_v2
        self._commit_redirect_v2 = commit_redirect_v2
        self._activate_direct = activate_direct
        self._complete_direct = complete_direct

    async def capability_health(self) -> LineAccountLinkHttpResult:
        status_code, state = self._capability_state()
        if (status_code, state) not in _ALLOWED_CAPABILITY_RESULTS:
            return LineAccountLinkHttpResult.json(
                503, {"status": "KEY_CACHE_UNAVAILABLE"}
            )
        return LineAccountLinkHttpResult.json(status_code, {"status": state})

    async def bootstrap(self, capsule: str) -> LineAccountLinkHttpResult:
        if not self._operation_available():
            return _json_error(503, "TEMPORARILY_UNAVAILABLE")
        try:
            if capsule.startswith("lald3."):
                if self._activate_direct is None:
                    raise HandoffKeyUnavailableError("V3 runtime unavailable")
                result = await run_in_threadpool(
                    self._confirmation.bootstrap,
                    capsule,
                    activate_direct=self._activate_direct,
                )
            elif capsule.startswith("lalh2."):
                if self._activate_v2 is None:
                    raise HandoffKeyUnavailableError("V2 runtime unavailable")
                result = await run_in_threadpool(
                    self._confirmation.bootstrap,
                    capsule,
                    activate_v2=self._activate_v2,
                )
            else:
                result = await run_in_threadpool(self._confirmation.bootstrap, capsule)
            cookie = _set_cookie(
                public_origin=self._public_origin,
                flow_id=result.flow_id,
                redirect=False,
                envelope=result.browser_envelope,
                clock=self._clock,
            )
            return LineAccountLinkHttpResult.json(
                200,
                {"status": "BOOTSTRAPPED", "flow_id": result.flow_id},
                set_cookies=(cookie,),
            )
        except (HandoffInvalidTokenError, LineAccountLinkConfirmationInvalidState):
            return _json_error(400, "LINE_ACCOUNT_LINK_INVALID")
        except LineAccountLinkIntentError as exc:
            if not capsule.startswith("lald3."):
                raise
            if exc.code in {
                LineAccountLinkIntentErrorCode.NOT_FOUND,
                LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE,
                LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH,
            }:
                return _json_error(404, "LINE_ACCOUNT_LINK_UNAVAILABLE")
            if exc.code is LineAccountLinkIntentErrorCode.STORAGE_FAILURE:
                return _json_error(503, "TEMPORARILY_UNAVAILABLE")
            return _json_error(400, "LINE_ACCOUNT_LINK_INVALID")
        except (HandoffDisabledError, HandoffKeyUnavailableError):
            return _json_error(503, "TEMPORARILY_UNAVAILABLE")

    async def inspect(
        self,
        authorization: bytes,
        flow_id: str,
        cookie: str,
        redirect_cookie: str | None = None,
    ) -> LineAccountLinkHttpResult:
        if not self._operation_available():
            return _json_error(503, "TEMPORARILY_UNAVAILABLE")
        try:
            identity = await self._authenticate(authorization)

            def inspect_sync():
                if cookie.startswith("lalb2."):
                    if self._inspect_v2 is None:
                        raise HandoffKeyUnavailableError("V2 runtime unavailable")
                    return self._confirmation.inspect(
                        cookie,
                        flow_id=flow_id,
                        validate_binding=lambda _: None,
                        inspect_v2=lambda payload, evidence: self._inspect_v2(
                            identity, payload, evidence
                        ),
                        redirect_token=redirect_cookie,
                    )
                return self._confirmation.inspect(
                    cookie,
                    flow_id=flow_id,
                    validate_binding=lambda binding_id: self._validate_binding(
                        identity, binding_id
                    ),
                )

            result = await run_in_threadpool(inspect_sync)
            if isinstance(result, LineAccountLinkV2InspectResult):
                server_time = _format_utc_microsecond(_require_utc_now(self._clock))
                set_cookies = ()
                if result.browser_envelope is not None:
                    set_cookies = (
                        _set_cookie(
                            public_origin=self._public_origin,
                            flow_id=flow_id,
                            redirect=False,
                            envelope=result.browser_envelope,
                            clock=self._clock,
                        ),
                    )
                return LineAccountLinkHttpResult.json(
                    200,
                    {
                        "version": "V2",
                        "status": result.status,
                        "server_time": server_time,
                        "deadline_kind": result.deadline_kind,
                        "expires_at": (
                            _format_utc_microsecond(result.expires_at)
                            if result.expires_at is not None
                            else None
                        ),
                        "can_confirm": result.can_confirm,
                        "can_cancel": result.can_cancel,
                        "can_redirect": result.can_redirect,
                    },
                    set_cookies=set_cookies,
                )
            return LineAccountLinkHttpResult.json(
                200,
                {
                    "status": result.status,
                    "expires_at": _format_utc_second(result.expires_at),
                },
            )
        except LineAccountLinkAuthError as exc:
            return self._map_auth_error(exc)
        except HTTPException:
            return _json_error(403, "AUTHENTICATION_REQUIRED")
        except (HandoffInvalidTokenError, LineAccountLinkConfirmationInvalidState):
            return _json_error(400, "LINE_ACCOUNT_LINK_INVALID")
        except LineAccountLinkError as exc:
            if exc.code in {
                LineAccountLinkErrorCode.NOT_FOUND,
                LineAccountLinkErrorCode.INACTIVE_CONTEXT,
            }:
                return _json_error(404, "LINE_ACCOUNT_LINK_UNAVAILABLE")
            if exc.code is LineAccountLinkErrorCode.PERSISTENCE:
                return _json_error(503, "TEMPORARILY_UNAVAILABLE")
            return _json_error(400, "LINE_ACCOUNT_LINK_INVALID")
        except LineAccountLinkIntentError as exc:
            if exc.code in {
                LineAccountLinkIntentErrorCode.NOT_FOUND,
                LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE,
                LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH,
            }:
                return _json_error(404, "LINE_ACCOUNT_LINK_UNAVAILABLE")
            if exc.code is LineAccountLinkIntentErrorCode.STORAGE_FAILURE:
                return _json_error(503, "TEMPORARILY_UNAVAILABLE")
            return _json_error(400, "LINE_ACCOUNT_LINK_INVALID")
        except (HandoffDisabledError, HandoffKeyUnavailableError):
            return _json_error(503, "TEMPORARILY_UNAVAILABLE")

    async def cancel(
        self,
        flow_id: str,
        cookie: str | None,
    ) -> LineAccountLinkHttpResult:
        if not self._operation_available():
            return _json_error(503, "TEMPORARILY_UNAVAILABLE")
        if cookie is None:
            return LineAccountLinkHttpResult.empty(204)
        try:
            is_v2 = cookie.startswith("lalb2.")
            if is_v2:
                if self._cancel_v2 is None:
                    raise HandoffKeyUnavailableError("V2 runtime unavailable")
                await run_in_threadpool(
                    self._confirmation.cancel, cookie, flow_id=flow_id,
                    cancel_v2=self._cancel_v2,
                )
            else:
                await run_in_threadpool(
                    self._confirmation.cancel, cookie, flow_id=flow_id,
                )
            return LineAccountLinkHttpResult.empty(
                204,
                set_cookies=() if is_v2 else (
                    _delete_cookie(
                        public_origin=self._public_origin,
                        flow_id=flow_id,
                        redirect=False,
                    ),
                ),
            )
        except (HandoffInvalidTokenError, LineAccountLinkConfirmationInvalidState):
            return _json_error(400, "LINE_ACCOUNT_LINK_INVALID")
        except LineAccountLinkIntentError as exc:
            if exc.code is LineAccountLinkIntentErrorCode.STORAGE_FAILURE:
                return _json_error(503, "TEMPORARILY_UNAVAILABLE")
            return _json_error(400, "LINE_ACCOUNT_LINK_INVALID")
        except (HandoffDisabledError, HandoffKeyUnavailableError):
            return _json_error(503, "TEMPORARILY_UNAVAILABLE")

    async def confirm(
        self,
        authorization: bytes,
        flow_id: str,
        cookie: str,
    ) -> LineAccountLinkHttpResult:
        if not self._operation_available():
            return _json_error(503, "TEMPORARILY_UNAVAILABLE")
        if cookie.startswith("lald3."):
            return await self._confirm_direct(authorization, flow_id, cookie)
        is_v2 = cookie.startswith("lalb2.")
        handoff_delete = _delete_cookie(
            public_origin=self._public_origin,
            flow_id=flow_id,
            redirect=False,
            version=2 if is_v2 else 1,
        )
        failure_cookies = () if is_v2 else (handoff_delete,)
        product_committed = False
        try:
            identity = await self._authenticate(authorization)

            def confirm_sync():
                if cookie.startswith("lalb2."):
                    if self._confirm_once_v2 is None:
                        raise HandoffKeyUnavailableError("V2 runtime unavailable")
                    return self._confirmation.confirm(
                        cookie,
                        flow_id=flow_id,
                        start=lambda _: None,
                        confirm_once_v2=lambda payload, digest: self._confirm_once_v2(
                            identity, payload, digest
                        ),
                    )
                return self._confirmation.confirm(
                    cookie,
                    flow_id=flow_id,
                    start=lambda handoff: self._start(identity, handoff),
                )

            result = await run_in_threadpool(confirm_sync)
            # Returning from confirmation means Product start committed. Every
            # subsequent clock/cookie/response-build failure is restart-only,
            # never a retryable pre-commit error.
            product_committed = True
            if result.flow_id != flow_id:
                raise HandoffInvalidTokenError("LINE handoff flow is invalid")
            redirect_cookie = _set_cookie(
                public_origin=self._public_origin,
                flow_id=result.flow_id,
                redirect=True,
                envelope=result.redirect_envelope,
                clock=self._clock,
            )
            _log_diagnostic(
                "confirm",
                "CONFIRM_REDIRECT_COOKIE_EMITTED",
                success=True,
            )
            return LineAccountLinkHttpResult.empty(
                204,
                set_cookies=(
                    (
                        _set_cookie(
                            public_origin=self._public_origin,
                            flow_id=result.flow_id,
                            redirect=False,
                            envelope=result.browser_envelope,
                            clock=self._clock,
                        )
                        if is_v2
                        else handoff_delete
                    ),
                    redirect_cookie,
                ),
            )
        except LineAccountLinkAuthError as exc:
            return self._map_auth_error(exc)
        except HTTPException:
            return _json_error(403, "AUTHENTICATION_REQUIRED")
        except (HandoffInvalidTokenError, LineAccountLinkConfirmationInvalidState):
            if product_committed:
                _log_diagnostic(
                    "confirm",
                    "CONFIRM_POST_COMMIT_RESPONSE_BUILD_FAILED",
                )
                return _json_error_with_cookies(
                    409,
                    "LINE_ACCOUNT_LINK_RESTART_REQUIRED",
                    failure_cookies,
                )
            return _json_error(400, "LINE_ACCOUNT_LINK_INVALID")
        except LineAccountLinkConfirmationRestartRequired:
            _log_diagnostic("confirm", "CONFIRM_POST_COMMIT_RESTART_REQUIRED")
            return _json_error_with_cookies(
                409,
                "LINE_ACCOUNT_LINK_RESTART_REQUIRED",
                failure_cookies,
            )
        except LineAccountLinkError as exc:
            if exc.code is LineAccountLinkErrorCode.PERSISTENCE:
                _log_diagnostic("confirm", "CONFIRM_PRODUCT_PERSISTENCE")
                return _json_error(503, "TEMPORARILY_UNAVAILABLE")
            if exc.code in {
                LineAccountLinkErrorCode.NOT_FOUND,
                LineAccountLinkErrorCode.INACTIVE_CONTEXT,
            }:
                return _json_error_with_cookies(
                    404,
                    "LINE_ACCOUNT_LINK_UNAVAILABLE",
                    failure_cookies,
                )
            return _json_error_with_cookies(
                409,
                "LINE_ACCOUNT_LINK_RESTART_REQUIRED",
                failure_cookies,
            )
        except LineAccountLinkIntentError as exc:
            if exc.code is LineAccountLinkIntentErrorCode.STORAGE_FAILURE:
                return _json_error(503, "TEMPORARILY_UNAVAILABLE")
            return _json_error_with_cookies(
                409,
                "LINE_ACCOUNT_LINK_RESTART_REQUIRED",
                failure_cookies,
            )
        except (HandoffDisabledError, HandoffKeyUnavailableError):
            if product_committed:
                _log_diagnostic(
                    "confirm",
                    "CONFIRM_POST_COMMIT_RESPONSE_BUILD_FAILED",
                )
                return _json_error_with_cookies(
                    409,
                    "LINE_ACCOUNT_LINK_RESTART_REQUIRED",
                    failure_cookies,
                )
            return _json_error(503, "TEMPORARILY_UNAVAILABLE")
        except Exception:
            if product_committed:
                _log_diagnostic(
                    "confirm",
                    "CONFIRM_POST_COMMIT_RESPONSE_BUILD_FAILED",
                )
                return _json_error_with_cookies(
                    409,
                    "LINE_ACCOUNT_LINK_RESTART_REQUIRED",
                    failure_cookies,
                )
            raise

    async def _confirm_direct(
        self, authorization: bytes, flow_id: str, cookie: str,
    ) -> LineAccountLinkHttpResult:
        if self._complete_direct is None:
            return _json_error(503, "TEMPORARILY_UNAVAILABLE")
        deletion = _delete_cookie(
            public_origin=self._public_origin, flow_id=flow_id, redirect=False, version=3,
        )
        try:
            identity = await self._authenticate(authorization)
            result = await run_in_threadpool(
                self._confirmation.confirm_direct,
                cookie, flow_id=flow_id,
                complete_direct=lambda payload: self._complete_direct(identity, payload, flow_id),
            )
            if not isinstance(result.account_display_name, str) or not result.account_display_name.strip():
                return _json_error(503, "TEMPORARILY_UNAVAILABLE")
            return LineAccountLinkHttpResult.json(
                200,
                {"version": "V3", "status": "COMPLETED", "account_display_name": result.account_display_name},
                set_cookies=(deletion,),
            )
        except LineAccountLinkAuthError as exc:
            return self._map_auth_error(exc)
        except HTTPException:
            return _json_error(403, "AUTHENTICATION_REQUIRED")
        except (HandoffInvalidTokenError, LineAccountLinkConfirmationInvalidState):
            return _json_error_with_cookies(400, "LINE_ACCOUNT_LINK_INVALID", (deletion,))
        except LineAccountLinkIntentError as exc:
            if exc.code is LineAccountLinkIntentErrorCode.STORAGE_FAILURE:
                return _json_error(503, "TEMPORARILY_UNAVAILABLE")
            if exc.code in {
                LineAccountLinkIntentErrorCode.NOT_FOUND,
                LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE,
                LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH,
            }:
                return _json_error_with_cookies(404, "LINE_ACCOUNT_LINK_UNAVAILABLE", (deletion,))
            return _json_error_with_cookies(400, "LINE_ACCOUNT_LINK_INVALID", (deletion,))
        except (HandoffDisabledError, HandoffKeyUnavailableError):
            return _json_error(503, "TEMPORARILY_UNAVAILABLE")
        except Exception:
            _log_diagnostic("confirm", "DIRECT_COMPLETION_RETRYABLE_FAILURE")
            return _json_error(503, "TEMPORARILY_UNAVAILABLE")

    async def redirect(
        self,
        flow_id: str,
        cookie: str | None,
    ) -> LineAccountLinkHttpResult:
        if not self._operation_available():
            _log_diagnostic("redirect", "REDIRECT_GATEWAY_RUNTIME_UNAVAILABLE")
            return _restart_redirect()
        if cookie is None:
            _log_diagnostic("redirect", "REDIRECT_GATEWAY_COOKIE_ABSENT")
            return _restart_redirect()
        is_v2 = cookie.startswith("lalr2.")
        redirect_delete = _delete_cookie(
            public_origin=self._public_origin,
            flow_id=flow_id,
            redirect=True,
            version=2 if is_v2 else 1,
        )
        product_committed = False
        try:
            def redirect_sync():
                if is_v2:
                    if self._commit_redirect_v2 is None:
                        raise HandoffKeyUnavailableError("V2 runtime unavailable")
                    return self._confirmation.redirect(
                        cookie,
                        flow_id=flow_id,
                        mark_redirect_committed=lambda _: None,
                        commit_redirect_v2=self._commit_redirect_v2,
                    )
                def mark_redirect_committed(
                    verified: VerifiedLineAccountLinkRedirect,
                ) -> None:
                    nonlocal product_committed
                    self._mark_redirect_committed(verified)
                    product_committed = True

                return self._confirmation.redirect(
                    cookie,
                    flow_id=flow_id,
                    mark_redirect_committed=mark_redirect_committed,
                )

            result = await run_in_threadpool(redirect_sync)
            if is_v2:
                product_committed = True
            location = _line_account_link_location_header(result.location)
            _log_diagnostic(
                "redirect",
                "REDIRECT_GATEWAY_OFFICIAL_COMMITTED",
                success=True,
            )
            return LineAccountLinkHttpResult.empty(
                303,
                headers=((b"location", location),),
                set_cookies=(redirect_delete,),
            )
        except HandoffInvalidTokenError:
            _log_diagnostic("redirect", "REDIRECT_GATEWAY_TICKET_INVALID")
            if is_v2:
                return _v2_readback_redirect(set_cookies=(redirect_delete,))
            if product_committed:
                return _restart_redirect(set_cookies=(redirect_delete,))
            return _restart_redirect()
        except LineAccountLinkConfirmationInvalidState:
            _log_diagnostic("redirect", "REDIRECT_GATEWAY_PRODUCT_REJECTED")
            if is_v2:
                return _v2_readback_redirect(set_cookies=(redirect_delete,))
            if product_committed:
                return _restart_redirect(set_cookies=(redirect_delete,))
            return _restart_redirect()
        except LineAccountLinkConfirmationTerminalState:
            _log_diagnostic("redirect", "REDIRECT_GATEWAY_TICKET_EXPIRED")
            if is_v2:
                return _v2_readback_redirect(set_cookies=(redirect_delete,))
            return _restart_redirect(set_cookies=(redirect_delete,))
        except (HandoffDisabledError, HandoffKeyUnavailableError):
            _log_diagnostic("redirect", "REDIRECT_GATEWAY_KEY_UNAVAILABLE")
            if is_v2:
                return _v2_readback_redirect(set_cookies=(redirect_delete,))
            if product_committed:
                return _restart_redirect(set_cookies=(redirect_delete,))
            return _restart_redirect()
        except LineAccountLinkError as exc:
            if exc.code is LineAccountLinkErrorCode.PERSISTENCE:
                _log_diagnostic("redirect", "REDIRECT_GATEWAY_PRODUCT_PERSISTENCE")
                return (
                    _v2_readback_redirect()
                    if is_v2
                    else _restart_redirect()
                )
            _log_diagnostic("redirect", "REDIRECT_GATEWAY_PRODUCT_REJECTED")
            return (
                _v2_readback_redirect(set_cookies=(redirect_delete,))
                if is_v2
                else _restart_redirect(set_cookies=(redirect_delete,))
            )
        except LineAccountLinkIntentError:
            _log_diagnostic(
                "redirect",
                "REDIRECT_GATEWAY_V2_COMMIT_READBACK_REQUIRED",
            )
            return _v2_readback_redirect()
        except Exception:
            if product_committed:
                _log_diagnostic(
                    "redirect",
                    "REDIRECT_GATEWAY_POST_COMMIT_RESPONSE_FAILED",
                )
                return (
                    _v2_readback_redirect(set_cookies=(redirect_delete,))
                    if is_v2
                    else _restart_redirect(set_cookies=(redirect_delete,))
                )
            _log_diagnostic("redirect", "REDIRECT_GATEWAY_RUNTIME_UNAVAILABLE")
            raise

    @staticmethod
    def _map_auth_error(exc: LineAccountLinkAuthError) -> LineAccountLinkHttpResult:
        if exc.code is LineAccountLinkAuthErrorCode.UNAUTHORIZED:
            return _json_error(401, "AUTHENTICATION_REQUIRED")
        return _json_error(503, "TEMPORARILY_UNAVAILABLE")


def _json_error_with_cookies(
    status_code: int,
    code: str,
    set_cookies: tuple[str, ...],
) -> LineAccountLinkHttpResult:
    return LineAccountLinkHttpResult.json(
        status_code,
        {"detail": {"code": code, "message": _MESSAGES[code]}},
        set_cookies=set_cookies,
    )
