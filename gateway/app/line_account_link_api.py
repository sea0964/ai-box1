from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import parse_qsl


logger = logging.getLogger(__name__)


_PREFIX = "/api/v1/integrations/line/account-links"
_CAPABILITY_PATH = "/api/v1/capabilities/line-account-link"
_HANDOFF_PATH = f"{_PREFIX}/handoff"
_CONFIRM_PATH = f"{_PREFIX}/confirm"
_REDIRECT_PATH = f"{_PREFIX}/redirect"
_FLOW_ID = re.compile(r"[A-Za-z0-9_-]{22}\Z", re.ASCII)
_HANDOFF_TOKEN = re.compile(
    r"^(?:lalh[12]|lald3)\.[A-Za-z0-9_-]{1,32}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?![\s\S])",
    re.ASCII,
)

_ERRORS = {
    "LINE_ACCOUNT_LINK_INVALID": "連結狀態無效，請回到 LINE 重新開始。",
    "LINE_ACCOUNT_LINK_REQUEST_TIMEOUT": "連結請求逾時，請回到 LINE 重新開始。",
    "LINE_ACCOUNT_LINK_REQUEST_TOO_LARGE": "連結請求內容過大，請回到 LINE 重新開始。",
    "LINE_ACCOUNT_LINK_HEADERS_TOO_LARGE": "連結請求標頭過大，請回到 LINE 重新開始。",
    "LINE_ACCOUNT_LINK_BUSY": "LINE 帳號連結服務忙碌中，請稍後再試。",
    "TEMPORARILY_UNAVAILABLE": "LINE 帳號連結服務暫時無法使用，請稍後重新開始。",
}
_COMMON_HEADERS = (
    (b"cache-control", b"no-store"),
    (b"pragma", b"no-cache"),
    (b"referrer-policy", b"no-referrer"),
)


@dataclass(frozen=True)
class LineAccountLinkHttpResult:
    status_code: int
    body: bytes
    headers: tuple[tuple[bytes, bytes], ...] = ()
    set_cookies: tuple[str, ...] = field(default=(), repr=False)
    content_type: bytes | None = None

    @classmethod
    def json(
        cls,
        status_code: int,
        payload: dict[str, object],
        *,
        headers: tuple[tuple[bytes, bytes], ...] = (),
        set_cookies: tuple[str, ...] = (),
    ) -> LineAccountLinkHttpResult:
        return cls(
            status_code=status_code,
            body=json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8"),
            headers=headers,
            set_cookies=set_cookies,
            content_type=b"application/json",
        )

    @classmethod
    def empty(
        cls,
        status_code: int,
        *,
        headers: tuple[tuple[bytes, bytes], ...] = (),
        set_cookies: tuple[str, ...] = (),
    ) -> LineAccountLinkHttpResult:
        return cls(
            status_code=status_code,
            body=b"",
            headers=headers,
            set_cookies=set_cookies,
        )


class LineAccountLinkOperationHandler(Protocol):
    async def capability_health(self) -> LineAccountLinkHttpResult: ...

    async def bootstrap(self, capsule: str) -> LineAccountLinkHttpResult: ...

    async def inspect(
        self,
        authorization: bytes,
        flow_id: str,
        cookie: str,
        redirect_cookie: str | None = None,
    ) -> LineAccountLinkHttpResult: ...

    async def cancel(self, flow_id: str, cookie: str | None) -> LineAccountLinkHttpResult: ...

    async def confirm(
        self,
        authorization: bytes,
        flow_id: str,
        cookie: str,
    ) -> LineAccountLinkHttpResult: ...

    async def redirect(
        self,
        flow_id: str,
        cookie: str | None,
    ) -> LineAccountLinkHttpResult: ...


class _RequestError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        *,
        diagnostic_reason: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.diagnostic_reason = diagnostic_reason
        super().__init__(code)


class _CookieWireVersionMismatch(_RequestError):
    """Closed admission error for a cookie name/token protocol mismatch."""


class _Admission:
    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._active = 0

    def acquire(self) -> bool:
        # ASGI request admission runs on one event-loop thread and performs no
        # await between this check and increment.
        if self._active >= self._limit:
            return False
        self._active += 1
        return True

    def release(self) -> None:
        self._active -= 1
        if self._active < 0:  # pragma: no cover - programming invariant
            self._active = 0
            raise RuntimeError("LINE account-link admission underflow")


def _error(status_code: int, code: str) -> LineAccountLinkHttpResult:
    return LineAccountLinkHttpResult.json(
        status_code,
        {"detail": {"code": code, "message": _ERRORS[code]}},
        headers=((b"retry-after", b"1"),) if status_code == 429 else (),
    )


def _restart_redirect() -> LineAccountLinkHttpResult:
    return LineAccountLinkHttpResult.empty(
        303,
        headers=(
            (b"location", b"/line/account-link/result?status=restart"),
        ),
    )


def _is_exact_redirect_navigation(scope: dict[str, Any]) -> bool:
    return (
        scope.get("method") == "POST"
        and scope.get("path") == _REDIRECT_PATH
        and scope.get("raw_path") == _REDIRECT_PATH.encode("ascii")
    )


def _headers(scope: dict[str, Any]) -> list[tuple[bytes, bytes]]:
    raw = scope.get("headers")
    if not isinstance(raw, list):
        raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
    result: list[tuple[bytes, bytes]] = []
    total = 0
    for pair in raw:
        if (
            not isinstance(pair, tuple)
            or len(pair) != 2
            or not isinstance(pair[0], bytes)
            or not isinstance(pair[1], bytes)
        ):
            raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
        name, value = pair
        total += len(name) + len(value) + 4
        if total > 16_384:
            raise _RequestError(431, "LINE_ACCOUNT_LINK_HEADERS_TOO_LARGE")
        result.append((name.lower(), value))
    cookie_bytes = sum(len(value) for name, value in result if name == b"cookie")
    if cookie_bytes > 8192:
        raise _RequestError(431, "LINE_ACCOUNT_LINK_HEADERS_TOO_LARGE")
    return result


def _all(headers: Sequence[tuple[bytes, bytes]], name: bytes) -> list[bytes]:
    return [value for candidate, value in headers if candidate == name]


def _exact_one(headers: Sequence[tuple[bytes, bytes]], name: bytes, expected: bytes | None = None) -> bytes:
    values = _all(headers, name)
    if len(values) != 1 or (expected is not None and values[0].strip(b" \t") != expected):
        raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
    return values[0].strip(b" \t")


def _require_absent(headers: Sequence[tuple[bytes, bytes]], name: bytes) -> None:
    if _all(headers, name):
        raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")


def _flow_header(headers: Sequence[tuple[bytes, bytes]]) -> str:
    raw = _exact_one(headers, b"x-aibox-link-flow")
    try:
        value = raw.decode("ascii")
    except UnicodeDecodeError:
        raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID") from None
    if _FLOW_ID.fullmatch(value) is None:
        raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
    return value


def _require_fetch_metadata(
    headers: Sequence[tuple[bytes, bytes]],
    *,
    mode: bytes,
    destination: bytes,
) -> None:
    _exact_one(headers, b"sec-fetch-site", b"same-origin")
    _exact_one(headers, b"sec-fetch-mode", mode)
    _exact_one(headers, b"sec-fetch-dest", destination)


def _require_origin(headers: Sequence[tuple[bytes, bytes]], public_origin: bytes) -> None:
    _exact_one(headers, b"origin", public_origin)


def _validate_content_length(headers: Sequence[tuple[bytes, bytes]], *, maximum: int) -> int | None:
    values = _all(headers, b"content-length")
    transfer_encodings = _all(headers, b"transfer-encoding")
    if len(values) > 1:
        raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
    if transfer_encodings:
        if (
            values
            or len(transfer_encodings) != 1
            or transfer_encodings[0].strip().lower() != b"chunked"
        ):
            raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
        # ASGI servers expose the de-chunked body through receive().  Retain
        # the streamed byte cap while accepting the one unambiguous HTTP/1.1
        # carrier Caddy uses for unknown-length bodies.
        return None
    if not values:
        return None
    try:
        text = values[0].decode("ascii")
    except UnicodeDecodeError:
        raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID") from None
    if not re.fullmatch(r"0|[1-9][0-9]*", text):
        raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
    maximum_text = str(maximum)
    if len(text) > len(maximum_text) or (
        len(text) == len(maximum_text) and text > maximum_text
    ):
        raise _RequestError(413, "LINE_ACCOUNT_LINK_REQUEST_TOO_LARGE")
    value = int(text)
    return value


async def _read_body(
    receive: Callable[[], Awaitable[dict[str, Any]]],
    headers: Sequence[tuple[bytes, bytes]],
    *,
    timeout: float,
    maximum: int = 4096,
) -> bytes:
    expected_length = _validate_content_length(headers, maximum=maximum)
    body = bytearray()
    try:
        async with asyncio.timeout(timeout):
            while True:
                message = await receive()
                if message.get("type") == "http.disconnect":
                    raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
                if message.get("type") != "http.request":
                    raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
                chunk = message.get("body", b"")
                if not isinstance(chunk, bytes):
                    raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
                if len(chunk) > maximum - len(body):
                    raise _RequestError(413, "LINE_ACCOUNT_LINK_REQUEST_TOO_LARGE")
                body.extend(chunk)
                if not message.get("more_body", False):
                    break
    except TimeoutError:
        raise _RequestError(408, "LINE_ACCOUNT_LINK_REQUEST_TIMEOUT") from None
    if expected_length is not None and expected_length != len(body):
        raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
    return bytes(body)


def _parse_json_handoff(body: bytes) -> str:
    def pairs_hook(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate")
            result[key] = value
        return result

    try:
        if body.startswith(b"\xef\xbb\xbf"):
            raise ValueError("BOM")
        parsed = json.loads(
            body.decode("utf-8", errors="strict"),
            object_pairs_hook=pairs_hook,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError("constant")),
        )
        if not isinstance(parsed, dict) or set(parsed) != {"handoff"}:
            raise ValueError("shape")
        token = parsed["handoff"]
        if (
            not isinstance(token, str)
            or len(token.encode("ascii")) > 2048
            or _HANDOFF_TOKEN.fullmatch(token) is None
        ):
            raise ValueError("token")
        return token
    except (UnicodeDecodeError, UnicodeEncodeError, json.JSONDecodeError, ValueError, RecursionError):
        raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID") from None


def _cookie_name(
    *, flow_id: str, public_origin: str, redirect: bool, version: int = 1
) -> str:
    purpose = "redirect" if redirect else "handoff"
    if public_origin.startswith("https://"):
        return f"__Secure-aibox-line-{purpose}-v{version}-{flow_id}"
    return f"aibox-line-{purpose}-test-v{version}-{flow_id}"


def _parse_cookies(
    headers: Sequence[tuple[bytes, bytes]],
    *,
    exact_name: str,
) -> str | None:
    matches: list[str] = []
    for raw in _all(headers, b"cookie"):
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError:
            raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID") from None
        for item in text.split(";"):
            item = item.strip()
            if not item or "=" not in item:
                raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
            name, value = item.split("=", 1)
            if not name or any(character.isspace() for character in name):
                raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
            if name == exact_name:
                matches.append(value)
    if len(matches) > 1:
        raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
    return matches[0] if matches else None


def _parse_account_link_cookies(
    headers: Sequence[tuple[bytes, bytes]],
    *,
    flow_id: str,
    public_origin: str,
) -> tuple[str | None, str | None, int | None]:
    secure = public_origin.startswith("https://")
    pattern = re.compile(
        (
            r"__Secure-aibox-line-(handoff|redirect)-v([^-]+)-([A-Za-z0-9_-]{22})\Z"
            if secure
            else r"aibox-line-(handoff|redirect)-test-v([^-]+)-([A-Za-z0-9_-]{22})\Z"
        ),
        re.ASCII,
    )
    parsed_items: list[tuple[str, str]] = []
    for raw in _all(headers, b"cookie"):
        try:
            text = raw.decode("ascii")
        except UnicodeDecodeError:
            raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID") from None
        for item in text.split(";"):
            item = item.strip()
            if not item or "=" not in item:
                raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
            name, value = item.split("=", 1)
            if not name or any(character.isspace() for character in name):
                raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
            parsed_items.append((name, value))
    found: dict[str, tuple[int, str]] = {}
    for name, value in parsed_items:
        match = pattern.fullmatch(name)
        if match is None:
            continue
        purpose, raw_version, cookie_flow = match.groups()
        if cookie_flow != flow_id:
            continue
        if raw_version not in {"1", "2", "3"}:
            raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
        version = int(raw_version)
        if version == 3 and purpose != "handoff":
            raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
        if purpose in found:
            raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
        expected_token_prefix = (
            "lald3." if version == 3
            else f"lal{'b' if purpose == 'handoff' else 'r'}{version}."
        )
        if not value.startswith(expected_token_prefix):
            raise _CookieWireVersionMismatch(400, "LINE_ACCOUNT_LINK_INVALID")
        found[purpose] = (version, value)
    versions = {version for version, _ in found.values()}
    if len(versions) > 1:
        raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
    version = next(iter(versions), None)
    return (
        found.get("handoff", (0, None))[1],
        found.get("redirect", (0, None))[1],
        version,
    )


def _parse_redirect_form(body: bytes) -> str:
    try:
        text = body.decode("ascii")
        if re.search(r"%(?![0-9A-Fa-f]{2})", text):
            raise ValueError("invalid percent escape")
        pairs = parse_qsl(
            text,
            keep_blank_values=True,
            strict_parsing=True,
            encoding="utf-8",
            errors="strict",
            max_num_fields=2,
            separator="&",
        )
        if len(pairs) != 2 or {key for key, _ in pairs} != {"intent", "flow_id"}:
            raise ValueError("invalid fields")
        fields = dict(pairs)
        if fields["intent"] != "redirect":
            raise ValueError("invalid intent")
        flow_id = fields["flow_id"]
        flow_id.encode("ascii")
        if _FLOW_ID.fullmatch(flow_id) is None:
            raise ValueError("invalid flow")
        return flow_id
    except (UnicodeDecodeError, UnicodeEncodeError, ValueError):
        raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID") from None


def _redirect_check(reason: str, operation: Callable[[], Any]) -> Any:
    try:
        return operation()
    except _CookieWireVersionMismatch as exc:
        raise _CookieWireVersionMismatch(
            exc.status_code,
            exc.code,
            diagnostic_reason=reason,
        ) from None
    except _RequestError as exc:
        raise _RequestError(
            exc.status_code,
            exc.code,
            diagnostic_reason=reason,
        ) from None


def _log_redirect_diagnostic(reason: str, *, accepted: bool = False) -> None:
    log = logger.info if accepted else logger.warning
    log("line_account_link_redirect diagnostic=%s", reason)


class LineAccountLinkASGIMiddleware:
    def __init__(
        self,
        app: Callable[..., Awaitable[None]],
        *,
        handler_provider: Callable[[], LineAccountLinkOperationHandler],
        public_origin: str,
        body_timeout: float = 2.0,
        admission_limit: int = 16,
    ) -> None:
        self._app = app
        self._handler_provider = handler_provider
        self._public_origin = public_origin
        self._public_origin_bytes = public_origin.encode("ascii")
        self._body_timeout = body_timeout
        self._admission = _Admission(admission_limit)

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return
        path = scope.get("path", "")
        if path == _CAPABILITY_PATH or (
            isinstance(path, str) and path.startswith(f"{_CAPABILITY_PATH}/")
        ):
            await self._handle_capability(scope, receive, send)
            return
        if not isinstance(path, str) or not path.startswith(_PREFIX):
            await self._app(scope, receive, send)
            return

        try:
            result = await self._dispatch_flow(scope, receive)
        except _RequestError as exc:
            is_redirect_navigation = _is_exact_redirect_navigation(scope)
            if is_redirect_navigation:
                _log_redirect_diagnostic(
                    exc.diagnostic_reason or "REDIRECT_REJECT_REQUEST_SHAPE"
                )
            restart_redirect = (
                is_redirect_navigation
                and not isinstance(exc, _CookieWireVersionMismatch)
            )
            result = (
                _restart_redirect()
                if restart_redirect
                else _error(exc.status_code, exc.code)
            )
        except Exception:
            if _is_exact_redirect_navigation(scope):
                _log_redirect_diagnostic("REDIRECT_REJECT_INTERNAL")
            result = (
                _restart_redirect()
                if _is_exact_redirect_navigation(scope)
                else _error(503, "TEMPORARILY_UNAVAILABLE")
            )
        await self._send(scope, send, result)

    async def _handle_capability(self, scope, receive, send) -> None:
        try:
            headers = _headers(scope)
            raw_path = scope.get("raw_path", b"")
            if raw_path != _CAPABILITY_PATH.encode("ascii"):
                raise _RequestError(404, "LINE_ACCOUNT_LINK_INVALID")
            if scope.get("method") != "GET":
                raise _RequestError(405, "LINE_ACCOUNT_LINK_INVALID")
            if scope.get("query_string", b""):
                raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
            _require_absent(headers, b"authorization")
            _require_absent(headers, b"cookie")
            _require_absent(headers, b"content-type")
            body = await _read_body(receive, headers, timeout=self._body_timeout)
            if body:
                raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
            result = await self._handler_provider().capability_health()
        except _RequestError as exc:
            result = _error(exc.status_code, exc.code)
        except Exception:
            result = _error(503, "TEMPORARILY_UNAVAILABLE")
        await self._send(scope, send, result)

    async def _dispatch_flow(self, scope, receive) -> LineAccountLinkHttpResult:
        headers = _headers(scope)
        raw_path = scope.get("raw_path", b"")
        path = scope.get("path")
        method = scope.get("method")
        routes = {
            (_HANDOFF_PATH, "POST"): "bootstrap",
            (_HANDOFF_PATH, "GET"): "inspect",
            (_HANDOFF_PATH, "DELETE"): "cancel",
            (_CONFIRM_PATH, "POST"): "confirm",
            (_REDIRECT_PATH, "POST"): "redirect",
        }
        operation = routes.get((path, method))
        if operation is None:
            known_path = path in {_HANDOFF_PATH, _CONFIRM_PATH, _REDIRECT_PATH}
            raise _RequestError(405 if known_path else 404, "LINE_ACCOUNT_LINK_INVALID")
        if raw_path != path.encode("ascii"):
            raise _RequestError(404, "LINE_ACCOUNT_LINK_INVALID")
        if scope.get("query_string", b""):
            raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
        if not self._admission.acquire():
            raise _RequestError(429, "LINE_ACCOUNT_LINK_BUSY")
        try:
            handler = self._handler_provider()
            if operation == "bootstrap":
                _require_origin(headers, self._public_origin_bytes)
                _require_fetch_metadata(headers, mode=b"cors", destination=b"empty")
                _require_absent(headers, b"authorization")
                _require_absent(headers, b"x-aibox-link-flow")
                _require_absent(headers, b"x-aibox-link-confirm")
                _exact_one(headers, b"content-type", b"application/json")
                body = await _read_body(receive, headers, timeout=self._body_timeout)
                return await handler.bootstrap(_parse_json_handoff(body))
            if operation == "inspect":
                _require_fetch_metadata(headers, mode=b"cors", destination=b"empty")
                _require_absent(headers, b"content-type")
                _require_absent(headers, b"x-aibox-link-confirm")
                authorization = _exact_one(headers, b"authorization")
                flow_id = _flow_header(headers)
                body = await _read_body(receive, headers, timeout=self._body_timeout)
                if body:
                    raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
                cookie, redirect_cookie, version = _parse_account_link_cookies(
                    headers, flow_id=flow_id, public_origin=self._public_origin,
                )
                if cookie is None:
                    raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
                if version == 2:
                    return await handler.inspect(
                        authorization, flow_id, cookie, redirect_cookie
                    )
                return await handler.inspect(authorization, flow_id, cookie)
            if operation == "cancel":
                _require_origin(headers, self._public_origin_bytes)
                _require_fetch_metadata(headers, mode=b"cors", destination=b"empty")
                _require_absent(headers, b"authorization")
                _require_absent(headers, b"content-type")
                _require_absent(headers, b"x-aibox-link-confirm")
                flow_id = _flow_header(headers)
                body = await _read_body(receive, headers, timeout=self._body_timeout)
                if body:
                    raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
                cookie, _, _ = _parse_account_link_cookies(
                    headers, flow_id=flow_id, public_origin=self._public_origin,
                )
                return await handler.cancel(flow_id, cookie)
            if operation == "confirm":
                _require_origin(headers, self._public_origin_bytes)
                _require_fetch_metadata(headers, mode=b"cors", destination=b"empty")
                _exact_one(headers, b"x-aibox-link-confirm", b"1")
                _require_absent(headers, b"content-type")
                authorization = _exact_one(headers, b"authorization")
                flow_id = _flow_header(headers)
                body = await _read_body(receive, headers, timeout=self._body_timeout)
                if body:
                    raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
                cookie, _, _ = _parse_account_link_cookies(
                    headers, flow_id=flow_id, public_origin=self._public_origin,
                )
                if cookie is None:
                    raise _RequestError(400, "LINE_ACCOUNT_LINK_INVALID")
                return await handler.confirm(authorization, flow_id, cookie)

            _redirect_check(
                "REDIRECT_REJECT_ORIGIN",
                lambda: _require_origin(headers, self._public_origin_bytes),
            )
            _redirect_check(
                "REDIRECT_REJECT_FETCH_SITE",
                lambda: _exact_one(headers, b"sec-fetch-site", b"same-origin"),
            )
            _redirect_check(
                "REDIRECT_REJECT_FETCH_MODE",
                lambda: _exact_one(headers, b"sec-fetch-mode", b"navigate"),
            )
            _redirect_check(
                "REDIRECT_REJECT_FETCH_DEST",
                lambda: _exact_one(headers, b"sec-fetch-dest", b"document"),
            )
            _redirect_check(
                "REDIRECT_REJECT_AUTHORIZATION_PRESENT",
                lambda: _require_absent(headers, b"authorization"),
            )
            _redirect_check(
                "REDIRECT_REJECT_FLOW_HEADER_PRESENT",
                lambda: _require_absent(headers, b"x-aibox-link-flow"),
            )
            _redirect_check(
                "REDIRECT_REJECT_CONFIRM_HEADER_PRESENT",
                lambda: _require_absent(headers, b"x-aibox-link-confirm"),
            )
            _redirect_check(
                "REDIRECT_REJECT_CONTENT_TYPE",
                lambda: _exact_one(
                    headers,
                    b"content-type",
                    b"application/x-www-form-urlencoded",
                ),
            )
            try:
                body = await _read_body(
                    receive,
                    headers,
                    timeout=self._body_timeout,
                )
            except _RequestError as exc:
                reason = {
                    "LINE_ACCOUNT_LINK_REQUEST_TIMEOUT": "REDIRECT_REJECT_REQUEST_TIMEOUT",
                    "LINE_ACCOUNT_LINK_REQUEST_TOO_LARGE": "REDIRECT_REJECT_REQUEST_TOO_LARGE",
                }.get(exc.code, "REDIRECT_REJECT_BODY")
                raise _RequestError(
                    exc.status_code,
                    exc.code,
                    diagnostic_reason=reason,
                ) from None
            flow_id = _redirect_check(
                "REDIRECT_REJECT_BODY",
                lambda: _parse_redirect_form(body),
            )
            cookie = _redirect_check(
                "REDIRECT_REJECT_COOKIE_INVALID",
                lambda: _parse_account_link_cookies(
                    headers, flow_id=flow_id, public_origin=self._public_origin,
                )[1],
            )
            _log_redirect_diagnostic(
                "REDIRECT_ADMISSION_ACCEPTED_COOKIE_PRESENT"
                if cookie is not None
                else "REDIRECT_ADMISSION_ACCEPTED_COOKIE_ABSENT",
                accepted=True,
            )
            return await handler.redirect(flow_id, cookie)
        finally:
            self._admission.release()

    @staticmethod
    async def _send(scope, send, result: LineAccountLinkHttpResult) -> None:
        try:
            if any(len(value.encode("ascii")) > 4_096 for value in result.set_cookies):
                if scope.get("path") == _CONFIRM_PATH and 200 <= result.status_code < 300:
                    result = LineAccountLinkHttpResult.json(
                        409,
                        {"detail": {"code": "TEMPORARILY_UNAVAILABLE", "message": _ERRORS["TEMPORARILY_UNAVAILABLE"]}},
                    )
                else:
                    result = _error(503, "TEMPORARILY_UNAVAILABLE")
        except (AttributeError, UnicodeEncodeError):
            result = _error(503, "TEMPORARILY_UNAVAILABLE")
        headers = list(_COMMON_HEADERS)
        headers.extend(result.headers)
        if result.content_type is not None and result.body:
            headers.append((b"content-type", result.content_type))
        headers.extend((b"set-cookie", value.encode("ascii")) for value in result.set_cookies)
        headers.append((b"content-length", str(len(result.body)).encode("ascii")))
        await send(
            {
                "type": "http.response.start",
                "status": result.status_code,
                "headers": headers,
            }
        )
        body = b"" if scope.get("method") == "HEAD" else result.body
        await send({"type": "http.response.body", "body": body, "more_body": False})
