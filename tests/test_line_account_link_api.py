from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any

import pytest

from app.line_account_link_api import (
    LineAccountLinkASGIMiddleware,
    LineAccountLinkHttpResult,
    _parse_json_handoff,
    _RequestError,
)
from app.schemas import LineAccountLinkInspectResponse


PUBLIC_ORIGIN = "https://box.example.test"
PREFIX = "/api/v1/integrations/line/account-links"
CAPABILITY_PATH = "/api/v1/capabilities/line-account-link"
HANDOFF_PATH = f"{PREFIX}/handoff"
CONFIRM_PATH = f"{PREFIX}/confirm"
REDIRECT_PATH = f"{PREFIX}/redirect"
FLOW_ID = "AAECAwQFBgcICQoLDA0ODw"
HANDOFF_COOKIE = f"__Secure-aibox-line-handoff-v1-{FLOW_ID}"
REDIRECT_COOKIE = f"__Secure-aibox-line-redirect-v1-{FLOW_ID}"
CAPSULE = "lalh1.v1.oKGio6Slpqeoqaqr.ciphertext"
V2_CAPSULE = "lalh2.v1.oKGio6Slpqeoqaqr.ciphertext"
COMMON_RESPONSE_HEADERS = {
    (b"cache-control", b"no-store"),
    (b"pragma", b"no-cache"),
    (b"referrer-policy", b"no-referrer"),
}


@pytest.mark.parametrize("prefix", ["lalh1", "lalh2", "lald3"])
def test_json_handoff_accepts_only_supported_initiation_protocols(prefix):
    token = f"{prefix}.v1.oKGio6Slpqeoqaqr.ciphertext"
    assert _parse_json_handoff(json.dumps({"handoff": token}).encode()) == token


@pytest.mark.parametrize("prefix", ["lalh3", "lald2", "lalb3", "lalr3", "lald4"])
def test_json_handoff_does_not_admit_other_purposes_or_versions(prefix):
    with pytest.raises(_RequestError):
        _parse_json_handoff(json.dumps({"handoff": f"{prefix}.v1.iv.payload"}).encode())


@pytest.mark.parametrize("origin", [PUBLIC_ORIGIN, "http://localhost:8000"])
def test_v3_direct_cookie_parser_selects_exact_flow(origin: str) -> None:
    from app.line_account_link_api import _parse_account_link_cookies

    prefix = "__Secure-aibox-line-handoff" if origin.startswith("https:") else "aibox-line-handoff-test"
    token = "lald3.v1.oKGio6Slpqeoqaqr.ciphertext"
    other_flow = "BBECAwQFBgcICQoLDA0ODw"
    cookies = f"{prefix}-v3-{other_flow}={token}; {prefix}-v3-{FLOW_ID}={token}"
    assert _parse_account_link_cookies(
        [(b"cookie", cookies.encode())], flow_id=FLOW_ID, public_origin=origin
    ) == (token, None, 3)
    assert _parse_account_link_cookies(
        [(b"cookie", f"{prefix}-v3-{other_flow}={token}".encode())],
        flow_id=FLOW_ID, public_origin=origin,
    ) == (None, None, None)


@pytest.mark.parametrize("cookies", [
    f"__Secure-aibox-line-redirect-v3-{FLOW_ID}=lald3.v1.iv.body",
    f"__Secure-aibox-line-handoff-v3-{FLOW_ID}=lalb3.v1.iv.body",
    f"__Secure-aibox-line-handoff-v3-{FLOW_ID}=lalb2.v1.iv.body",
    f"__Secure-aibox-line-handoff-v3-{FLOW_ID}=lald3.v1.iv.body; __Secure-aibox-line-redirect-v2-{FLOW_ID}=lalr2.v1.iv.body",
    f"__Secure-aibox-line-handoff-v3-{FLOW_ID}=lald3.v1.iv.body; __Secure-aibox-line-handoff-v3-{FLOW_ID}=lald3.v1.iv.body",
])
def test_v3_direct_cookie_parser_rejects_invalid_carriers(cookies: str) -> None:
    from app.line_account_link_api import _RequestError, _parse_account_link_cookies

    with pytest.raises(_RequestError):
        _parse_account_link_cookies(
            [(b"cookie", cookies.encode())], flow_id=FLOW_ID, public_origin=PUBLIC_ORIGIN
        )


@dataclass
class FakeHandler:
    calls: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)
    blocker: asyncio.Event | None = None

    async def capability_health(self) -> LineAccountLinkHttpResult:
        self.calls.append(("health", ()))
        return LineAccountLinkHttpResult.json(200, {"status": "DISABLED_READY"})

    async def bootstrap(self, capsule: str) -> LineAccountLinkHttpResult:
        self.calls.append(("bootstrap", (capsule,)))
        if self.blocker is not None:
            await self.blocker.wait()
        return LineAccountLinkHttpResult.json(
            200,
            {"status": "BOOTSTRAPPED", "flow_id": FLOW_ID},
            set_cookies=(
                f"{HANDOFF_COOKIE}=lalb1.v1.iv.browser; Path=/api/v1/integrations/line/account-links; HttpOnly; Secure; SameSite=Strict; Max-Age=120",
            ),
        )

    async def inspect(
        self,
        authorization: bytes,
        flow_id: str,
        cookie: str,
    ) -> LineAccountLinkHttpResult:
        self.calls.append(("inspect", (authorization, flow_id, cookie)))
        return LineAccountLinkHttpResult.json(
            200,
            {"status": "READY", "expires_at": "2030-01-02T03:04:05Z"},
        )

    async def cancel(self, flow_id: str, cookie: str | None) -> LineAccountLinkHttpResult:
        self.calls.append(("cancel", (flow_id, cookie)))
        return LineAccountLinkHttpResult.empty(204)

    async def confirm(
        self,
        authorization: bytes,
        flow_id: str,
        cookie: str,
    ) -> LineAccountLinkHttpResult:
        self.calls.append(("confirm", (authorization, flow_id, cookie)))
        return LineAccountLinkHttpResult.empty(204)

    async def redirect(self, flow_id: str, cookie: str | None) -> LineAccountLinkHttpResult:
        self.calls.append(("redirect", (flow_id, cookie)))
        return LineAccountLinkHttpResult.empty(
            303,
            headers=((b"location", b"/line/account-link/result?status=restart"),),
        )


@dataclass
class FakeV2Handler(FakeHandler):
    async def inspect(
        self,
        authorization: bytes,
        flow_id: str,
        cookie: str,
        redirect_cookie: str | None = None,
    ) -> LineAccountLinkHttpResult:
        self.calls.append(
            ("inspect", (authorization, flow_id, cookie, redirect_cookie))
        )
        return LineAccountLinkHttpResult.json(
            200,
            {
                "version": "V2", "status": "READY",
                "server_time": "2030-01-02T03:04:05.123456Z",
                "deadline_kind": "HUMAN",
                "expires_at": "2030-01-02T04:04:05.123456Z",
                "can_confirm": True, "can_cancel": True, "can_redirect": False,
            },
        )


class OrderedBootstrapHandler(FakeHandler):
    def __init__(
        self,
        *,
        flow_by_capsule: dict[str, str],
        release_by_flow: dict[str, asyncio.Event],
    ) -> None:
        super().__init__()
        self._flow_by_capsule = flow_by_capsule
        self._release_by_flow = release_by_flow

    async def bootstrap(self, capsule: str) -> LineAccountLinkHttpResult:
        flow_id = self._flow_by_capsule[capsule]
        self.calls.append(("bootstrap", (capsule,)))
        await self._release_by_flow[flow_id].wait()
        cookie_name = f"__Secure-aibox-line-handoff-v1-{flow_id}"
        return LineAccountLinkHttpResult.json(
            200,
            {"status": "BOOTSTRAPPED", "flow_id": flow_id},
            set_cookies=(
                f"{cookie_name}=lalb1.v1.iv.browser-{flow_id[0]}; "
                "Path=/api/v1/integrations/line/account-links; HttpOnly; Secure; "
                "SameSite=Strict; Max-Age=120",
            ),
        )


class FailOnceHandler(FakeHandler):
    def __init__(self) -> None:
        super().__init__()
        self._failed = False

    async def bootstrap(self, capsule: str) -> LineAccountLinkHttpResult:
        self.calls.append(("bootstrap", (capsule,)))
        if not self._failed:
            self._failed = True
            raise RuntimeError("SENSITIVE-DOWNSTREAM-EXCEPTION")
        return LineAccountLinkHttpResult.json(
            200,
            {"status": "BOOTSTRAPPED", "flow_id": FLOW_ID},
        )


class SensitiveSlotHandler(FakeHandler):
    browser_token = "lalb1.v1.iv.BROWSERSLOTCANARY"
    redirect_token = "lalr1.v1.iv.REDIRECTSLOTCANARY"
    link_token = "LINKTOKENSLOTCANARY"
    nonce = "NONCESLOTCANARY"

    async def bootstrap(self, capsule: str) -> LineAccountLinkHttpResult:
        self.calls.append(("bootstrap", (capsule,)))
        return LineAccountLinkHttpResult.json(
            200,
            {"status": "BOOTSTRAPPED", "flow_id": FLOW_ID},
            set_cookies=(
                f"{HANDOFF_COOKIE}={self.browser_token}; Path={PREFIX}; "
                "HttpOnly; Secure; SameSite=Strict; Max-Age=120",
            ),
        )

    async def cancel(self, flow_id: str, cookie: str | None) -> LineAccountLinkHttpResult:
        self.calls.append(("cancel", (flow_id, cookie)))
        return LineAccountLinkHttpResult.empty(
            204,
            set_cookies=(
                f"{HANDOFF_COOKIE}=; Path={PREFIX}; HttpOnly; Secure; "
                "SameSite=Strict; Max-Age=0",
            ),
        )

    async def confirm(
        self,
        authorization: bytes,
        flow_id: str,
        cookie: str,
    ) -> LineAccountLinkHttpResult:
        self.calls.append(("confirm", (authorization, flow_id, cookie)))
        return LineAccountLinkHttpResult.empty(
            204,
            set_cookies=(
                f"{HANDOFF_COOKIE}=; Path={PREFIX}; HttpOnly; Secure; "
                "SameSite=Strict; Max-Age=0",
                f"{REDIRECT_COOKIE}={self.redirect_token}; Path={PREFIX}; "
                "HttpOnly; Secure; SameSite=Strict; Max-Age=45",
            ),
        )

    async def redirect(self, flow_id: str, cookie: str | None) -> LineAccountLinkHttpResult:
        self.calls.append(("redirect", (flow_id, cookie)))
        return LineAccountLinkHttpResult.empty(
            303,
            headers=(
                (
                    b"location",
                    (
                        "https://access.line.me/dialog/bot/accountLink?"
                        f"linkToken={self.link_token}&nonce={self.nonce}"
                    ).encode(),
                ),
            ),
            set_cookies=(
                f"{REDIRECT_COOKIE}=; Path={PREFIX}; HttpOnly; Secure; "
                "SameSite=Strict; Max-Age=0",
            ),
        )


def make_scope(
    path: str,
    method: str,
    *,
    headers: list[tuple[bytes, bytes]] | None = None,
    query: bytes = b"",
    raw_path: bytes | None = None,
) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "scheme": "https",
        "method": method,
        "path": path,
        "raw_path": raw_path or path.encode("ascii"),
        "query_string": query,
        "root_path": "",
        "headers": headers or [],
        "client": ("127.0.0.1", 12345),
        "server": ("box.example.test", 443),
    }


def security_headers(*, mode: bytes = b"cors", dest: bytes = b"empty") -> list[tuple[bytes, bytes]]:
    return [
        (b"origin", PUBLIC_ORIGIN.encode()),
        (b"sec-fetch-site", b"same-origin"),
        (b"sec-fetch-mode", mode),
        (b"sec-fetch-dest", dest),
    ]


async def call_app(
    middleware: LineAccountLinkASGIMiddleware,
    scope: dict[str, Any],
    chunks: list[bytes] | None = None,
) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
    body_chunks = list(chunks or [b""])
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        if body_chunks:
            body = body_chunks.pop(0)
            return {"type": "http.request", "body": body, "more_body": bool(body_chunks)}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await middleware(scope, receive, send)
    start = next(message for message in sent if message["type"] == "http.response.start")
    body = b"".join(
        message.get("body", b"")
        for message in sent
        if message["type"] == "http.response.body"
    )
    return start["status"], start["headers"], body


def make_middleware(
    handler: FakeHandler,
    *,
    body_timeout: float = 2.0,
    admission_limit: int = 16,
) -> LineAccountLinkASGIMiddleware:
    async def downstream(scope, receive, send) -> None:
        raise AssertionError(f"unexpected downstream request: {scope['path']}")

    return LineAccountLinkASGIMiddleware(
        downstream,
        handler_provider=lambda: handler,
        public_origin=PUBLIC_ORIGIN,
        body_timeout=body_timeout,
        admission_limit=admission_limit,
    )


def assert_common_response_headers(headers: list[tuple[bytes, bytes]]) -> None:
    assert COMMON_RESPONSE_HEADERS <= set(headers)


def assert_no_cookie_mutation(headers: list[tuple[bytes, bytes]]) -> None:
    assert not any(name == b"set-cookie" for name, _ in headers)


def make_valid_operation_request(
    operation: str,
    *,
    flow_id: str = FLOW_ID,
    cookie_header: bytes | None = None,
) -> tuple[dict[str, Any], list[bytes]]:
    handoff_cookie = f"__Secure-aibox-line-handoff-v1-{flow_id}=lalb1.v1.iv.browser"
    redirect_cookie = f"__Secure-aibox-line-redirect-v1-{flow_id}=lalr1.v1.iv.redirect"
    if operation == "bootstrap":
        body = json.dumps({"handoff": CAPSULE}, separators=(",", ":")).encode()
        return (
            make_scope(
                HANDOFF_PATH,
                "POST",
                headers=security_headers()
                + [(b"content-type", b"application/json")],
            ),
            [body],
        )
    if operation == "inspect":
        return (
            make_scope(
                HANDOFF_PATH,
                "GET",
                headers=[
                    (b"authorization", b"Bearer header.payload.signature"),
                    (b"x-aibox-link-flow", flow_id.encode()),
                    (b"sec-fetch-site", b"same-origin"),
                    (b"sec-fetch-mode", b"cors"),
                    (b"sec-fetch-dest", b"empty"),
                    (b"cookie", cookie_header or handoff_cookie.encode()),
                ],
            ),
            [b""],
        )
    if operation == "cancel":
        return (
            make_scope(
                HANDOFF_PATH,
                "DELETE",
                headers=security_headers()
                + [
                    (b"x-aibox-link-flow", flow_id.encode()),
                    (b"cookie", cookie_header or handoff_cookie.encode()),
                ],
            ),
            [b""],
        )
    if operation == "confirm":
        return (
            make_scope(
                CONFIRM_PATH,
                "POST",
                headers=security_headers()
                + [
                    (b"authorization", b"Bearer header.payload.signature"),
                    (b"x-aibox-link-flow", flow_id.encode()),
                    (b"x-aibox-link-confirm", b"1"),
                    (b"cookie", cookie_header or handoff_cookie.encode()),
                ],
            ),
            [b""],
        )
    if operation == "redirect":
        body = f"intent=redirect&flow_id={flow_id}".encode()
        return (
            make_scope(
                REDIRECT_PATH,
                "POST",
                headers=security_headers(mode=b"navigate", dest=b"document")
                + [
                    (b"content-type", b"application/x-www-form-urlencoded"),
                    (b"cookie", cookie_header or redirect_cookie.encode()),
                ],
            ),
            [body],
        )
    raise AssertionError(f"unknown operation: {operation}")


def test_raw_asgi_bootstrap_preserves_repeated_set_cookie_and_exact_response() -> None:
    async def scenario() -> None:
        handler = FakeHandler()
        app = make_middleware(handler)
        body = json.dumps({"handoff": CAPSULE}, separators=(",", ":")).encode()
        headers = security_headers() + [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ]

        status, response_headers, response_body = await call_app(
            app,
            make_scope("/api/v1/integrations/line/account-links/handoff", "POST", headers=headers),
            [body[:7], body[7:]],
        )

        assert status == 200
        assert json.loads(response_body) == {"status": "BOOTSTRAPPED", "flow_id": FLOW_ID}
        assert handler.calls == [("bootstrap", (CAPSULE,))]
        assert sum(name == b"set-cookie" for name, _ in response_headers) == 1
        assert (b"cache-control", b"no-store") in response_headers
        assert (b"pragma", b"no-cache") in response_headers
        assert (b"referrer-policy", b"no-referrer") in response_headers

    asyncio.run(scenario())


def test_bootstrap_syntax_admits_only_exact_v1_or_v2_handoff_wire() -> None:
    async def scenario() -> None:
        accepted = (CAPSULE, V2_CAPSULE)
        for capsule in accepted:
            handler = FakeHandler()
            app = make_middleware(handler)
            body = json.dumps({"handoff": capsule}, separators=(",", ":")).encode()
            headers = security_headers() + [(b"content-type", b"application/json")]
            status, _, _ = await call_app(
                app,
                make_scope(HANDOFF_PATH, "POST", headers=headers),
                [body],
            )
            assert status == 200, capsule
            assert handler.calls == [("bootstrap", (capsule,))]

        rejected = (
            "lalh0.v1.iv.ciphertext",
            "lalh3.v1.iv.ciphertext",
            "lalh01.v1.iv.ciphertext",
            "lalh10.v1.iv.ciphertext",
            "LALH2.v1.iv.ciphertext",
            "lalb2.v1.iv.ciphertext",
            "lalr2.v1.iv.ciphertext",
            "lalh2..iv.ciphertext",
            "lalh2.v1..ciphertext",
            "lalh2.v1.iv.",
            "lalh2.v1.iv.ciphertext.extra",
            f"lalh2.{'k' * 33}.iv.ciphertext",
            "lalh2.v1.iv.ciphertext ",
            "lalh2.v1.iv.ciphertext\n",
            "lalh2.v1.iv.ciphertext\r\n",
            "lalh2.v1.iv.ciphértext",
            "lalh2.v1.iv.ciphertext=",
            "lalh2.v1.iv.ciphertext?x=1",
            "lalh2.v1.iv.ciphertext#fragment",
            "lalh2.v1.iv." + ("x" * 2048),
        )
        for capsule in rejected:
            handler = FakeHandler()
            app = make_middleware(handler)
            body = json.dumps({"handoff": capsule}, separators=(",", ":")).encode()
            headers = security_headers() + [(b"content-type", b"application/json")]
            status, _, response_body = await call_app(
                app,
                make_scope(HANDOFF_PATH, "POST", headers=headers),
                [body],
            )
            assert status == 400, capsule[:80]
            assert json.loads(response_body)["detail"]["code"] == (
                "LINE_ACCOUNT_LINK_INVALID"
            )
            assert handler.calls == []

    asyncio.run(scenario())


def test_v2_flow_cookies_are_version_bound_and_inspect_receives_original_redirect() -> None:
    async def scenario() -> None:
        browser_name = f"__Secure-aibox-line-handoff-v2-{FLOW_ID}"
        redirect_name = f"__Secure-aibox-line-redirect-v2-{FLOW_ID}"
        browser = "lalb2.v1.iv.browser"
        redirect = "lalr2.v1.iv.redirect"
        headers = security_headers() + [
            (b"authorization", b"Bearer token"),
            (b"x-aibox-link-flow", FLOW_ID.encode()),
            (b"cookie", f"{browser_name}={browser}; {redirect_name}={redirect}".encode()),
        ]
        handler = FakeV2Handler()
        status, _, response_body = await call_app(
            make_middleware(handler),
            make_scope(HANDOFF_PATH, "GET", headers=headers),
        )
        assert status == 200
        assert json.loads(response_body)["version"] == "V2"
        assert handler.calls == [
            ("inspect", (b"Bearer token", FLOW_ID, browser, redirect))
        ]

        invalid_cookie_headers = (
            f"{browser_name}={browser}; {HANDOFF_COOKIE}=lalb1.v1.iv.browser",
            f"{browser_name}={browser}; __Secure-aibox-line-redirect-v1-{FLOW_ID}=lalr1.v1.iv.redirect",
            f"{browser_name}=lalb1.v1.iv.browser",
            f"{browser_name}={browser}; {browser_name}={browser}",
        )
        for raw_cookie in invalid_cookie_headers:
            rejected = FakeV2Handler()
            rejected_headers = security_headers() + [
                (b"authorization", b"Bearer token"),
                (b"x-aibox-link-flow", FLOW_ID.encode()),
                (b"cookie", raw_cookie.encode()),
            ]
            status, _, response_body = await call_app(
                make_middleware(rejected),
                make_scope(HANDOFF_PATH, "GET", headers=rejected_headers),
            )
            assert status == 400, raw_cookie
            assert json.loads(response_body)["detail"]["code"] == "LINE_ACCOUNT_LINK_INVALID"
            assert rejected.calls == []

    asyncio.run(scenario())


def test_cookie_name_version_and_wire_prefix_are_bound_in_both_directions() -> None:
    async def scenario() -> None:
        mismatches = (
            ("inspect", f"__Secure-aibox-line-handoff-v1-{FLOW_ID}", "lalb2.v1.iv.browser"),
            ("inspect", f"__Secure-aibox-line-handoff-v2-{FLOW_ID}", "lalb1.v1.iv.browser"),
            ("redirect", f"__Secure-aibox-line-redirect-v1-{FLOW_ID}", "lalr2.v1.iv.redirect"),
            ("redirect", f"__Secure-aibox-line-redirect-v2-{FLOW_ID}", "lalr1.v1.iv.redirect"),
        )
        for operation, name, token in mismatches:
            handler = FakeV2Handler()
            scope, chunks = make_valid_operation_request(
                operation,
                cookie_header=f"other=allowed; {name}={token}".encode(),
            )
            status, response_headers, response_body = await call_app(
                make_middleware(handler), scope, chunks,
            )
            assert status == 400, (operation, name, token)
            assert json.loads(response_body)["detail"]["code"] == (
                "LINE_ACCOUNT_LINK_INVALID"
            )
            assert handler.calls == []
            assert_no_cookie_mutation(response_headers)

        correct_pairs = (
            (
                "inspect",
                f"__Secure-aibox-line-handoff-v1-{FLOW_ID}",
                "lalb1.v1.iv.browser",
                FakeHandler(),
                200,
            ),
            (
                "inspect",
                f"__Secure-aibox-line-handoff-v2-{FLOW_ID}",
                "lalb2.v1.iv.browser",
                FakeV2Handler(),
                200,
            ),
            (
                "redirect",
                f"__Secure-aibox-line-redirect-v1-{FLOW_ID}",
                "lalr1.v1.iv.redirect",
                FakeHandler(),
                303,
            ),
            (
                "redirect",
                f"__Secure-aibox-line-redirect-v2-{FLOW_ID}",
                "lalr2.v1.iv.redirect",
                FakeHandler(),
                303,
            ),
        )
        for operation, name, token, handler, expected_status in correct_pairs:
            scope, chunks = make_valid_operation_request(
                operation,
                cookie_header=f"application-cookie=allowed; {name}={token}".encode(),
            )
            status, _, _ = await call_app(make_middleware(handler), scope, chunks)
            assert status == expected_status, (operation, name, token)
            assert handler.calls[-1][0] == operation

    asyncio.run(scenario())


def test_current_flow_selects_only_its_v2_pair_while_other_legal_flows_coexist() -> None:
    async def scenario() -> None:
        other_v2_flow = "B" * 22
        other_v1_flow = "C" * 22
        browser_name = f"__Secure-aibox-line-handoff-v2-{FLOW_ID}"
        redirect_name = f"__Secure-aibox-line-redirect-v2-{FLOW_ID}"
        browser = "lalb2.v1.iv.current-browser"
        redirect = "lalr2.v1.iv.current-redirect"
        shared = "; ".join(
            (
                f"__Secure-aibox-line-handoff-v2-{other_v2_flow}=lalb2.v1.iv.other-browser",
                f"__Secure-aibox-line-redirect-v2-{other_v2_flow}=lalr2.v1.iv.other-redirect",
                f"__Secure-aibox-line-handoff-v1-{other_v1_flow}=other-v1-browser",
                f"__Secure-aibox-line-redirect-v1-{other_v1_flow}=other-v1-redirect",
            )
        )
        v2_handler = FakeV2Handler()
        v2_headers = security_headers() + [
            (b"authorization", b"Bearer token"),
            (b"x-aibox-link-flow", FLOW_ID.encode()),
            (
                b"cookie",
                f"{shared}; {browser_name}={browser}; {redirect_name}={redirect}".encode(),
            ),
        ]
        status, _, response_body = await call_app(
            make_middleware(v2_handler),
            make_scope(HANDOFF_PATH, "GET", headers=v2_headers),
        )
        assert status == 200
        assert json.loads(response_body)["version"] == "V2"
        assert v2_handler.calls == [
            ("inspect", (b"Bearer token", FLOW_ID, browser, redirect))
        ]

        v1_handler = FakeHandler()
        v1_headers = security_headers() + [
            (b"authorization", b"Bearer token"),
            (b"x-aibox-link-flow", FLOW_ID.encode()),
            (
                b"cookie",
                (
                    f"{shared}; {HANDOFF_COOKIE}=lalb1.v1.iv.current-v1-browser; "
                    f"{REDIRECT_COOKIE}=lalr1.v1.iv.current-v1-redirect"
                ).encode(),
            ),
        ]
        status, _, response_body = await call_app(
            make_middleware(v1_handler),
            make_scope(HANDOFF_PATH, "GET", headers=v1_headers),
        )
        assert status == 200
        assert json.loads(response_body) == {
            "status": "READY", "expires_at": "2030-01-02T03:04:05Z"
        }
        assert v1_handler.calls == [
            ("inspect", (b"Bearer token", FLOW_ID, "lalb1.v1.iv.current-v1-browser"))
        ]

    asyncio.run(scenario())


@pytest.mark.parametrize("unknown_version", ("0", "3", "01", "10"))
def test_current_flow_unknown_cookie_version_never_falls_back_to_v1(
    unknown_version: str,
) -> None:
    async def scenario() -> None:
        unknown = (
            f"__Secure-aibox-line-handoff-v{unknown_version}-{FLOW_ID}="
            "lalb1.v1.iv.unknown"
        )
        headers = security_headers() + [
            (b"authorization", b"Bearer token"),
            (b"x-aibox-link-flow", FLOW_ID.encode()),
            (b"cookie", f"{HANDOFF_COOKIE}=valid-v1; {unknown}".encode()),
        ]
        handler = FakeHandler()
        status, response_headers, response_body = await call_app(
            make_middleware(handler),
            make_scope(HANDOFF_PATH, "GET", headers=headers),
        )
        assert status == 400
        assert json.loads(response_body)["detail"]["code"] == (
            "LINE_ACCOUNT_LINK_INVALID"
        )
        assert handler.calls == []
        assert_no_cookie_mutation(response_headers)

    asyncio.run(scenario())


def test_inspect_response_schema_accepts_exact_v1_and_full_v2_only() -> None:
    v1 = LineAccountLinkInspectResponse.model_validate(
        {"status": "READY", "expires_at": "2030-01-02T03:04:05Z"}
    )
    assert v1.model_dump(exclude_none=True) == {
        "status": "READY", "expires_at": "2030-01-02T03:04:05Z"
    }
    v2_payload = {
        "version": "V2", "status": "UNKNOWN",
        "server_time": "2030-01-02T03:04:05.123456Z",
        "deadline_kind": "RESULT_ACCESS",
        "expires_at": "2030-01-02T05:04:05.123456Z",
        "can_confirm": False, "can_cancel": False, "can_redirect": False,
    }
    assert LineAccountLinkInspectResponse.model_validate(v2_payload).model_dump(
        exclude_none=True
    ) == v2_payload
    for invalid in (
        {**v2_payload, "server_time": "2030-01-02T03:04:05Z"},
        {key: value for key, value in v2_payload.items() if key != "can_redirect"},
        {"status": "UNKNOWN", "expires_at": "2030-01-02T03:04:05Z"},
    ):
        with pytest.raises(Exception):
            LineAccountLinkInspectResponse.model_validate(invalid)

    schema = LineAccountLinkInspectResponse.model_json_schema()
    assert schema["oneOf"] == [
        {"$ref": "#/$defs/LineAccountLinkInspectV1Response"},
        {"$ref": "#/$defs/LineAccountLinkInspectV2Response"},
    ]
    definitions = schema["$defs"]
    v1_schema = definitions["LineAccountLinkInspectV1Response"]
    assert v1_schema["additionalProperties"] is False
    assert v1_schema["required"] == ["status", "expires_at"]
    assert set(v1_schema["properties"]) == {"status", "expires_at"}
    assert v1_schema["properties"]["status"]["const"] == "READY"
    v2_schema = definitions["LineAccountLinkInspectV2Response"]
    assert v2_schema["additionalProperties"] is False
    assert v2_schema["required"] == [
        "version", "status", "server_time", "deadline_kind", "expires_at",
        "can_confirm", "can_cancel", "can_redirect",
    ]
    assert set(v2_schema["properties"]) == {
        "version", "status", "server_time", "deadline_kind", "expires_at",
        "can_confirm", "can_cancel", "can_redirect",
    }
    assert v2_schema["properties"]["version"]["const"] == "V2"


def test_http_result_repr_never_exposes_cookie_bearer_capabilities() -> None:
    browser_canary = "lalb2.v1.iv.BROWSER-BEARER-CANARY"
    redirect_canary = "lalr2.v1.iv.REDIRECT-BEARER-CANARY"
    result = LineAccountLinkHttpResult.empty(
        204,
        set_cookies=(
            f"{HANDOFF_COOKIE}={browser_canary}; Path={PREFIX}; HttpOnly; Secure",
            f"{REDIRECT_COOKIE}={redirect_canary}; Path={PREFIX}; HttpOnly; Secure",
        ),
    )
    rendered = repr(result)
    assert browser_canary not in rendered
    assert redirect_canary not in rendered
    assert "set_cookies=" not in rendered


def test_outbound_set_cookie_over_4096_is_bounded_post_commit_not_431() -> None:
    class OversizedCookieHandler(FakeHandler):
        async def confirm(self, authorization: bytes, flow_id: str, cookie: str):
            self.calls.append(("confirm", (authorization, flow_id, cookie)))
            return LineAccountLinkHttpResult.empty(
                204,
                set_cookies=("x=" + ("a" * 4095),),
            )

    async def scenario() -> None:
        handler = OversizedCookieHandler()
        app = make_middleware(handler)
        scope, chunks = make_valid_operation_request("confirm")
        status, response_headers, body = await call_app(app, scope, chunks)
        assert status == 409
        assert status != 431
        assert json.loads(body)["detail"]["code"] == "TEMPORARILY_UNAVAILABLE"
        assert not any(name == b"set-cookie" for name, _ in response_headers)
        assert len(handler.calls) == 1

    asyncio.run(scenario())


def test_duplicate_origin_and_unknown_json_field_fail_before_handler_without_echo() -> None:
    async def scenario() -> None:
        handler = FakeHandler()
        app = make_middleware(handler)
        canary = "CANARY-SENSITIVE-CAPSULE"
        body = json.dumps({"handoff": canary, "extra": canary}).encode()
        headers = security_headers() + [
            (b"origin", PUBLIC_ORIGIN.encode()),
            (b"content-type", b"application/json"),
        ]
        status, response_headers, response_body = await call_app(
            app,
            make_scope("/api/v1/integrations/line/account-links/handoff", "POST", headers=headers),
            [body],
        )

        assert status == 400
        assert handler.calls == []
        assert canary.encode() not in response_body
        assert not any(name == b"set-cookie" for name, _ in response_headers)

    asyncio.run(scenario())


def test_streamed_body_limit_accepts_exact_4096_and_rejects_4097_before_parser() -> None:
    async def scenario() -> None:
        handler = FakeHandler()
        app = make_middleware(handler)
        headers = security_headers() + [(b"content-type", b"application/json")]
        canonical = json.dumps({"handoff": CAPSULE}, separators=(",", ":")).encode()
        exact = canonical + (b" " * (4096 - len(canonical)))
        assert len(exact) == 4096

        status, response_headers, response_body = await call_app(
            app,
            make_scope(HANDOFF_PATH, "POST", headers=headers),
            [exact[:2048], exact[2048:]],
        )
        assert status == 200
        assert json.loads(response_body) == {
            "status": "BOOTSTRAPPED",
            "flow_id": FLOW_ID,
        }
        assert_common_response_headers(response_headers)
        assert handler.calls == [("bootstrap", (CAPSULE,))]

        status, response_headers, response_body = await call_app(
            app,
            make_scope(HANDOFF_PATH, "POST", headers=headers),
            [exact, b"x"],
        )
        assert status == 413
        assert json.loads(response_body)["detail"]["code"] == (
            "LINE_ACCOUNT_LINK_REQUEST_TOO_LARGE"
        )
        assert_common_response_headers(response_headers)
        assert_no_cookie_mutation(response_headers)
        assert handler.calls == [("bootstrap", (CAPSULE,))]

    asyncio.run(scenario())


def test_duplicate_conflicting_content_length_and_transfer_encoding_fail_closed() -> None:
    async def scenario() -> None:
        body = json.dumps({"handoff": CAPSULE}, separators=(",", ":")).encode()
        invalid_carriers = {
            "duplicate-same-content-length": [
                (b"content-length", str(len(body)).encode()),
                (b"content-length", str(len(body)).encode()),
            ],
            "duplicate-conflicting-content-length": [
                (b"content-length", str(len(body)).encode()),
                (b"content-length", str(len(body) + 1).encode()),
            ],
            "declared-content-length-mismatch": [
                (b"content-length", str(len(body) + 1).encode()),
            ],
            "content-length-plus-transfer-encoding": [
                (b"content-length", str(len(body)).encode()),
                (b"transfer-encoding", b"chunked"),
            ],
            "duplicate-transfer-encoding": [
                (b"transfer-encoding", b"chunked"),
                (b"transfer-encoding", b"chunked"),
            ],
        }

        for label, carrier_headers in invalid_carriers.items():
            handler = FakeHandler()
            app = make_middleware(handler)
            headers = security_headers() + [
                (b"content-type", b"application/json"),
                *carrier_headers,
            ]
            status, response_headers, response_body = await call_app(
                app,
                make_scope(HANDOFF_PATH, "POST", headers=headers),
                [body],
            )
            assert status == 400, label
            assert json.loads(response_body)["detail"]["code"] == (
                "LINE_ACCOUNT_LINK_INVALID"
            ), label
            assert handler.calls == [], label
            assert_common_response_headers(response_headers)
            assert_no_cookie_mutation(response_headers)

    asyncio.run(scenario())


def test_single_chunked_transfer_encoding_uses_streamed_cap_without_ambiguity() -> None:
    async def scenario() -> None:
        body = json.dumps({"handoff": CAPSULE}, separators=(",", ":")).encode()
        handler = FakeHandler()
        app = make_middleware(handler)
        headers = security_headers() + [
            (b"content-type", b"application/json"),
            (b"transfer-encoding", b"chunked"),
        ]

        status, response_headers, _response_body = await call_app(
            app,
            make_scope(HANDOFF_PATH, "POST", headers=headers),
            [body],
        )
        assert status == 200
        assert handler.calls == [("bootstrap", (CAPSULE,))]
        assert_common_response_headers(response_headers)

        handler = FakeHandler()
        app = make_middleware(handler)
        status, response_headers, response_body = await call_app(
            app,
            make_scope(HANDOFF_PATH, "POST", headers=headers),
            [b"x" * 2_048, b"x" * 2_048, b"x"],
        )
        assert status == 413
        assert json.loads(response_body)["detail"]["code"] == (
            "LINE_ACCOUNT_LINK_REQUEST_TOO_LARGE"
        )
        assert handler.calls == []
        assert_common_response_headers(response_headers)

    asyncio.run(scenario())


def test_oversized_canonical_and_extremely_long_content_length_return_fixed_413() -> None:
    async def scenario() -> None:
        for label, value in (
            ("one-past-body-limit", b"4097"),
            ("integer-conversion-limit", b"9" * 5000),
        ):
            handler = FakeHandler()
            app = make_middleware(handler)
            headers = security_headers() + [
                (b"content-type", b"application/json"),
                (b"content-length", value),
            ]
            status, response_headers, response_body = await call_app(
                app,
                make_scope(HANDOFF_PATH, "POST", headers=headers),
            )
            assert status == 413, label
            assert json.loads(response_body)["detail"]["code"] == (
                "LINE_ACCOUNT_LINK_REQUEST_TOO_LARGE"
            ), label
            assert handler.calls == [], label
            assert_common_response_headers(response_headers)
            assert_no_cookie_mutation(response_headers)

    asyncio.run(scenario())


def test_bootstrap_rejects_ambiguous_or_noncanonical_json_before_handler() -> None:
    async def scenario() -> None:
        capsule = CAPSULE.encode()
        deeply_nested = b'{"handoff":' + (b"[" * 1200) + b"0" + (b"]" * 1200) + b"}"
        cases = {
            "invalid-utf8": b'{"handoff":"\xff"}',
            "utf8-bom": b"\xef\xbb\xbf" + b'{"handoff":"' + capsule + b'"}',
            "duplicate-key": (
                b'{"handoff":"'
                + capsule
                + b'","handoff":"lalh1.v1.other.other"}'
            ),
            "unknown-key": (
                b'{"handoff":"' + capsule + b'","sensitive_canary":true}'
            ),
            "nan": b'{"handoff":NaN}',
            "positive-infinity": b'{"handoff":Infinity}',
            "negative-infinity": b'{"handoff":-Infinity}',
            "excessive-depth": deeply_nested,
        }
        assert all(len(body) <= 4096 for body in cases.values())

        for label, body in cases.items():
            handler = FakeHandler()
            app = make_middleware(handler)
            headers = security_headers() + [(b"content-type", b"application/json")]
            status, response_headers, response_body = await call_app(
                app,
                make_scope(HANDOFF_PATH, "POST", headers=headers),
                [body],
            )
            assert status == 400, label
            assert json.loads(response_body)["detail"]["code"] == (
                "LINE_ACCOUNT_LINK_INVALID"
            ), label
            assert handler.calls == [], label
            assert b"sensitive_canary" not in response_body, label
            assert_common_response_headers(response_headers)
            assert_no_cookie_mutation(response_headers)

    asyncio.run(scenario())


def test_direct_asgi_header_formula_accepts_16384_and_rejects_16385() -> None:
    async def scenario() -> None:
        handler = FakeHandler()
        app = make_middleware(handler)
        base = security_headers() + [(b"content-type", b"application/json")]
        base_size = sum(len(name) + len(value) + 4 for name, value in base)
        body = json.dumps({"handoff": CAPSULE}, separators=(",", ":")).encode()

        accepted = base + [(b"x-filler", b"a" * (16384 - base_size - len(b"x-filler") - 4))]
        status, _, _ = await call_app(
            app,
            make_scope("/api/v1/integrations/line/account-links/handoff", "POST", headers=accepted),
            [body],
        )
        assert status == 200

        rejected = base + [(b"x-filler", b"a" * (16385 - base_size - len(b"x-filler") - 4))]
        status, _, response_body = await call_app(
            app,
            make_scope("/api/v1/integrations/line/account-links/handoff", "POST", headers=rejected),
            [body],
        )
        assert status == 431
        assert json.loads(response_body)["detail"]["code"] == "LINE_ACCOUNT_LINK_HEADERS_TOO_LARGE"
        assert len(handler.calls) == 1

    asyncio.run(scenario())


def test_owned_alias_and_query_apply_header_limit_before_route_sanitization() -> None:
    async def scenario() -> None:
        cases = (
            make_scope(HANDOFF_PATH + "/", "POST"),
            make_scope(HANDOFF_PATH, "POST", query=b"sensitive_canary=1"),
            make_scope(CAPABILITY_PATH + "/", "GET"),
        )
        for scope in cases:
            handler = FakeHandler()
            app = make_middleware(handler)
            filler_name = b"x-filler"
            scope["headers"] = [
                (
                    filler_name,
                    b"a" * (16385 - len(filler_name) - 4),
                )
            ]

            status, response_headers, response_body = await call_app(app, scope)

            assert status == 431
            assert json.loads(response_body)["detail"]["code"] == (
                "LINE_ACCOUNT_LINK_HEADERS_TOO_LARGE"
            )
            assert handler.calls == []
            assert_common_response_headers(response_headers)
            assert_no_cookie_mutation(response_headers)
            assert not any(name == b"location" for name, _ in response_headers)
            assert b"sensitive_canary" not in response_body

    asyncio.run(scenario())


def test_cookie_value_sum_accepts_8192_and_rejects_8193() -> None:
    async def scenario() -> None:
        authorization = b"Bearer header.payload.signature"
        selected = f"{HANDOFF_COOKIE}=lalb1.v1.iv.browser".encode()
        base_headers = [
            (b"authorization", authorization),
            (b"x-aibox-link-flow", FLOW_ID.encode()),
            (b"sec-fetch-site", b"same-origin"),
            (b"sec-fetch-mode", b"cors"),
            (b"sec-fetch-dest", b"empty"),
        ]

        def cookie_fields(total: int) -> list[tuple[bytes, bytes]]:
            filler_prefix = b"padding="
            filler_length = total - len(filler_prefix) - len(selected)
            assert filler_length >= 0
            return [
                (b"cookie", filler_prefix + (b"a" * filler_length)),
                (b"cookie", selected),
            ]

        handler = FakeHandler()
        app = make_middleware(handler)
        status, _, _ = await call_app(
            app,
            make_scope(
                HANDOFF_PATH,
                "GET",
                headers=base_headers + cookie_fields(8192),
            ),
        )
        assert status == 200
        assert handler.calls == [
            ("inspect", (authorization, FLOW_ID, "lalb1.v1.iv.browser"))
        ]

        status, response_headers, response_body = await call_app(
            app,
            make_scope(
                HANDOFF_PATH,
                "GET",
                headers=base_headers + cookie_fields(8193),
            ),
        )
        assert status == 431
        assert json.loads(response_body)["detail"]["code"] == (
            "LINE_ACCOUNT_LINK_HEADERS_TOO_LARGE"
        )
        assert len(handler.calls) == 1
        assert_common_response_headers(response_headers)
        assert_no_cookie_mutation(response_headers)

    asyncio.run(scenario())


def test_four_flow_cookie_header_selects_only_the_exact_operation_flow() -> None:
    async def scenario() -> None:
        flow_ids = ("A" * 22, "B" * 22, "C" * 22, "D" * 22)
        cookie_header = "; ".join(
            [
                *(
                    f"__Secure-aibox-line-handoff-v1-{flow_id}=lalb1.v1.iv.browser-{index}"
                    for index, flow_id in enumerate(flow_ids)
                ),
                *(
                    f"__Secure-aibox-line-redirect-v1-{flow_id}=lalr1.v1.iv.redirect-{index}"
                    for index, flow_id in enumerate(flow_ids)
                ),
            ]
        ).encode()
        handler = FakeHandler()
        app = make_middleware(handler)

        operations = (
            ("inspect", flow_ids[0], 200),
            ("cancel", flow_ids[1], 204),
            ("confirm", flow_ids[2], 204),
            ("redirect", flow_ids[3], 303),
        )
        for operation, flow_id, expected_status in operations:
            scope, chunks = make_valid_operation_request(
                operation,
                flow_id=flow_id,
                cookie_header=cookie_header,
            )
            status, _, _ = await call_app(app, scope, chunks)
            assert status == expected_status, operation

        assert handler.calls == [
            (
                "inspect",
                (
                    b"Bearer header.payload.signature",
                    flow_ids[0],
                    "lalb1.v1.iv.browser-0",
                ),
            ),
            ("cancel", (flow_ids[1], "lalb1.v1.iv.browser-1")),
            (
                "confirm",
                (
                    b"Bearer header.payload.signature",
                    flow_ids[2],
                    "lalb1.v1.iv.browser-2",
                ),
            ),
            ("redirect", (flow_ids[3], "lalr1.v1.iv.redirect-3")),
        ]

    asyncio.run(scenario())


def test_four_concurrent_bootstrap_late_responses_set_only_their_exact_flow_cookie() -> None:
    async def scenario() -> None:
        flow_ids = ("A" * 22, "B" * 22, "C" * 22, "D" * 22)
        capsules = tuple(
            f"lalh1.v1.nonce{index}.ciphertext{index}" for index in range(4)
        )
        flow_by_capsule = dict(zip(capsules, flow_ids, strict=True))
        release_by_flow = {flow_id: asyncio.Event() for flow_id in flow_ids}
        handler = OrderedBootstrapHandler(
            flow_by_capsule=flow_by_capsule,
            release_by_flow=release_by_flow,
        )
        app = make_middleware(handler)
        completion_order: list[str] = []

        async def bootstrap(capsule: str, flow_id: str):
            body = json.dumps({"handoff": capsule}, separators=(",", ":")).encode()
            headers = security_headers() + [(b"content-type", b"application/json")]
            result = await call_app(
                app,
                make_scope(HANDOFF_PATH, "POST", headers=headers),
                [body],
            )
            completion_order.append(flow_id)
            return result

        tasks = [
            asyncio.create_task(bootstrap(capsule, flow_id))
            for capsule, flow_id in zip(capsules, flow_ids, strict=True)
        ]
        while len(handler.calls) < 4:
            await asyncio.sleep(0)

        for flow_id in reversed(flow_ids):
            release_by_flow[flow_id].set()
            while flow_id not in completion_order:
                await asyncio.sleep(0)

        results = await asyncio.gather(*tasks)
        assert completion_order == list(reversed(flow_ids))
        for flow_id, (status, response_headers, response_body) in zip(
            flow_ids,
            results,
            strict=True,
        ):
            assert status == 200
            assert json.loads(response_body) == {
                "status": "BOOTSTRAPPED",
                "flow_id": flow_id,
            }
            set_cookies = [
                value for name, value in response_headers if name == b"set-cookie"
            ]
            assert len(set_cookies) == 1
            assert set_cookies[0].startswith(
                f"__Secure-aibox-line-handoff-v1-{flow_id}=".encode()
            )
            assert b"Max-Age=0" not in set_cookies[0]
            for other_flow_id in flow_ids:
                if other_flow_id != flow_id:
                    assert other_flow_id.encode() not in set_cookies[0]

    asyncio.run(scenario())


def test_inspect_extracts_only_exact_flow_cookie_and_preserves_authorization_bytes() -> None:
    async def scenario() -> None:
        handler = FakeHandler()
        app = make_middleware(handler)
        authorization = b"Bearer header.payload.signature"
        headers = [
            (b"authorization", authorization),
            (b"x-aibox-link-flow", FLOW_ID.encode()),
            (b"sec-fetch-site", b"same-origin"),
            (b"sec-fetch-mode", b"cors"),
            (b"sec-fetch-dest", b"empty"),
            (b"cookie", f"other=ignored; {HANDOFF_COOKIE}=lalb1.v1.iv.browser".encode()),
        ]
        status, _, _ = await call_app(
            app,
            make_scope("/api/v1/integrations/line/account-links/handoff", "GET", headers=headers),
        )

        assert status == 200
        assert handler.calls == [
            ("inspect", (authorization, FLOW_ID, "lalb1.v1.iv.browser"))
        ]

    asyncio.run(scenario())


def test_duplicate_exact_cookie_is_rejected_but_other_flow_cookie_is_ignored() -> None:
    async def scenario() -> None:
        handler = FakeHandler()
        app = make_middleware(handler)
        common = [
            (b"authorization", b"Bearer header.payload.signature"),
            (b"x-aibox-link-flow", FLOW_ID.encode()),
            (b"sec-fetch-site", b"same-origin"),
            (b"sec-fetch-mode", b"cors"),
            (b"sec-fetch-dest", b"empty"),
        ]
        headers = common + [
            (b"cookie", f"{HANDOFF_COOKIE}=one".encode()),
            (b"cookie", f"other-flow=ignored; {HANDOFF_COOKIE}=two".encode()),
        ]
        status, response_headers, _ = await call_app(
            app,
            make_scope("/api/v1/integrations/line/account-links/handoff", "GET", headers=headers),
        )

        assert status == 400
        assert handler.calls == []
        assert not any(name == b"set-cookie" for name, _ in response_headers)

    asyncio.run(scenario())


def test_public_operations_reject_supplied_authorization_before_handler() -> None:
    async def scenario() -> None:
        handler = FakeHandler()
        app = make_middleware(handler)
        body = json.dumps({"handoff": CAPSULE}, separators=(",", ":")).encode()
        headers = security_headers() + [
            (b"authorization", b"Bearer must-not-parse"),
            (b"content-type", b"application/json"),
        ]
        status, _, _ = await call_app(
            app,
            make_scope("/api/v1/integrations/line/account-links/handoff", "POST", headers=headers),
            [body],
        )
        assert status == 400
        assert handler.calls == []

    asyncio.run(scenario())


def test_redirect_accepts_strict_equivalent_form_serializations_and_cookie() -> None:
    async def scenario() -> None:
        bodies = (
            f"intent=redirect&flow_id={FLOW_ID}".encode(),
            f"flow_id={FLOW_ID}&intent=redirect".encode(),
            f"%69ntent=%72edirect&flow_id={FLOW_ID}".encode(),
            f"intent=redirect&flow_id=%41{FLOW_ID[1:]}".encode(),
        )
        for body in bodies:
            handler = FakeHandler()
            headers = security_headers(mode=b"navigate", dest=b"document") + [
                (b"content-type", b"application/x-www-form-urlencoded"),
                (b"cookie", f"{REDIRECT_COOKIE}=lalr1.v1.iv.redirect".encode()),
            ]
            status, response_headers, _ = await call_app(
                make_middleware(handler),
                make_scope(REDIRECT_PATH, "POST", headers=headers),
                [body],
            )
            assert status == 303, body
            assert (
                b"location", b"/line/account-link/result?status=restart"
            ) in response_headers
            assert handler.calls == [
                ("redirect", (FLOW_ID, "lalr1.v1.iv.redirect"))
            ]

    asyncio.run(scenario())


def test_redirect_form_rejects_duplicate_extra_missing_and_ambiguous_fields() -> None:
    async def scenario() -> None:
        invalid_bodies = (
            f"intent=redirect&intent=redirect&flow_id={FLOW_ID}".encode(),
            f"intent=redirect&flow_id={FLOW_ID}&extra=1".encode(),
            b"intent=redirect",
            f"intent=redirect&flow_id={FLOW_ID}&".encode(),
            f"intent=redirect;flow_id={FLOW_ID}".encode(),
            f"intent=redirect&flow_id={FLOW_ID}%".encode(),
            f"intent=redirect&flow_id={FLOW_ID}%0A".encode(),
            f"intent=redirect&flow_id={FLOW_ID}&flow_id={FLOW_ID}".encode(),
            f"intent=redirect&flow_id=%C0%AF{FLOW_ID[2:]}".encode(),
        )
        for body in invalid_bodies:
            handler = FakeHandler()
            headers = security_headers(mode=b"navigate", dest=b"document") + [
                (b"content-type", b"application/x-www-form-urlencoded"),
                (b"cookie", f"{REDIRECT_COOKIE}=lalr1.v1.iv.redirect".encode()),
            ]
            status, response_headers, _ = await call_app(
                make_middleware(handler),
                make_scope(REDIRECT_PATH, "POST", headers=headers),
                [body],
            )
            assert status == 303, body
            assert (
                b"location", b"/line/account-link/result?status=restart"
            ) in response_headers
            assert handler.calls == []

    asyncio.run(scenario())


def test_body_timeout_returns_408_and_releases_admission() -> None:
    async def scenario() -> None:
        handler = FakeHandler()
        app = make_middleware(handler, body_timeout=0.01)
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        headers = security_headers() + [(b"content-type", b"application/json")]
        scope = make_scope(
            "/api/v1/integrations/line/account-links/handoff",
            "POST",
            headers=headers,
        )
        await app(scope, receive, send)
        start = next(message for message in sent if message["type"] == "http.response.start")
        response_body = b"".join(
            message.get("body", b"")
            for message in sent
            if message["type"] == "http.response.body"
        )
        assert start["status"] == 408
        assert json.loads(response_body)["detail"]["code"] == "LINE_ACCOUNT_LINK_REQUEST_TIMEOUT"
        assert handler.calls == []

        body = json.dumps({"handoff": CAPSULE}, separators=(",", ":")).encode()
        status, _, _ = await call_app(app, scope, [body])
        assert status == 200

    asyncio.run(scenario())


def test_shared_sixteen_permit_admission_rejects_seventeenth_then_recovers() -> None:
    async def scenario() -> None:
        blocker = asyncio.Event()
        handler = FakeHandler(blocker=blocker)
        app = make_middleware(handler)
        body = json.dumps({"handoff": CAPSULE}, separators=(",", ":")).encode()
        headers = security_headers() + [(b"content-type", b"application/json")]
        scope = make_scope(
            "/api/v1/integrations/line/account-links/handoff",
            "POST",
            headers=headers,
        )

        tasks = [asyncio.create_task(call_app(app, scope, [body])) for _ in range(16)]
        while len(handler.calls) < 16:
            await asyncio.sleep(0)
        status, response_headers, response_body = await call_app(app, scope, [body])
        assert status == 429
        assert (b"retry-after", b"1") in response_headers
        assert json.loads(response_body)["detail"]["code"] == "LINE_ACCOUNT_LINK_BUSY"

        blocker.set()
        assert all(result[0] == 200 for result in await asyncio.gather(*tasks))
        status, _, _ = await call_app(app, scope, [body])
        assert status == 200

    asyncio.run(scenario())


def test_unexpected_handler_failure_is_redacted_and_releases_the_only_permit() -> None:
    async def scenario() -> None:
        handler = FailOnceHandler()
        app = make_middleware(handler, admission_limit=1)
        scope, chunks = make_valid_operation_request("bootstrap")

        status, response_headers, response_body = await call_app(app, scope, chunks)
        assert status == 503
        assert json.loads(response_body)["detail"]["code"] == (
            "TEMPORARILY_UNAVAILABLE"
        )
        assert b"SENSITIVE-DOWNSTREAM-EXCEPTION" not in response_body
        assert_common_response_headers(response_headers)
        assert_no_cookie_mutation(response_headers)

        status, _, response_body = await call_app(app, scope, chunks)
        assert status == 200
        assert json.loads(response_body) == {
            "status": "BOOTSTRAPPED",
            "flow_id": FLOW_ID,
        }
        assert len(handler.calls) == 2

    asyncio.run(scenario())


def test_redirect_admission_saturation_returns_local_restart_without_cookie_deletion() -> None:
    async def scenario() -> None:
        blocker = asyncio.Event()
        handler = FakeHandler(blocker=blocker)
        app = make_middleware(handler)
        bootstrap_body = json.dumps(
            {"handoff": CAPSULE}, separators=(",", ":")
        ).encode()
        bootstrap_headers = security_headers() + [
            (b"content-type", b"application/json")
        ]
        bootstrap_scope = make_scope(
            "/api/v1/integrations/line/account-links/handoff",
            "POST",
            headers=bootstrap_headers,
        )
        tasks = [
            asyncio.create_task(call_app(app, bootstrap_scope, [bootstrap_body]))
            for _ in range(16)
        ]
        while len(handler.calls) < 16:
            await asyncio.sleep(0)

        redirect_body = f"intent=redirect&flow_id={FLOW_ID}".encode()
        redirect_headers = security_headers(mode=b"navigate", dest=b"document") + [
            (b"content-type", b"application/x-www-form-urlencoded"),
            (b"cookie", f"{REDIRECT_COOKIE}=lalr1.v1.iv.redirect".encode()),
        ]
        status, response_headers, response_body = await call_app(
            app,
            make_scope(
                "/api/v1/integrations/line/account-links/redirect",
                "POST",
                headers=redirect_headers,
            ),
            [redirect_body],
        )

        assert status == 303
        assert response_body == b""
        assert (
            b"location",
            b"/line/account-link/result?status=restart",
        ) in response_headers
        assert not any(name == b"set-cookie" for name, _ in response_headers)

        blocker.set()
        await asyncio.gather(*tasks)

    asyncio.run(scenario())


def test_redirect_body_timeout_returns_local_restart_without_cookie_deletion() -> None:
    async def scenario() -> None:
        handler = FakeHandler()
        app = make_middleware(handler, body_timeout=0.01)
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        headers = security_headers(mode=b"navigate", dest=b"document") + [
            (b"content-type", b"application/x-www-form-urlencoded"),
            (b"cookie", f"{REDIRECT_COOKIE}=lalr1.v1.iv.redirect".encode()),
        ]
        await app(
            make_scope(
                "/api/v1/integrations/line/account-links/redirect",
                "POST",
                headers=headers,
            ),
            receive,
            send,
        )

        start = next(
            message for message in sent if message["type"] == "http.response.start"
        )
        assert start["status"] == 303
        assert (
            b"location",
            b"/line/account-link/result?status=restart",
        ) in start["headers"]
        assert not any(name == b"set-cookie" for name, _ in start["headers"])
        assert handler.calls == []

    asyncio.run(scenario())


def test_sensitive_values_appear_only_in_explicit_cookie_or_location_slots() -> None:
    async def scenario() -> None:
        handler = SensitiveSlotHandler()
        app = make_middleware(handler)
        capsule = "lalh1.v1.CAPSULENONCE.CAPSULESLOTCANARY"

        bootstrap_body = json.dumps(
            {"handoff": capsule}, separators=(",", ":")
        ).encode()
        bootstrap_headers = security_headers() + [
            (b"content-type", b"application/json")
        ]
        status, response_headers, response_body = await call_app(
            app,
            make_scope(HANDOFF_PATH, "POST", headers=bootstrap_headers),
            [bootstrap_body],
        )
        assert status == 200
        assert capsule.encode() not in response_body
        assert not any(capsule.encode() in value for _, value in response_headers)
        browser_slots = [
            name
            for name, value in response_headers
            if handler.browser_token.encode() in value
        ]
        assert browser_slots == [b"set-cookie"]
        assert handler.browser_token.encode() not in response_body

        inspect_scope, inspect_chunks = make_valid_operation_request(
            "inspect",
            cookie_header=f"{HANDOFF_COOKIE}={handler.browser_token}".encode(),
        )
        status, response_headers, response_body = await call_app(
            app,
            inspect_scope,
            inspect_chunks,
        )
        assert status == 200
        assert handler.browser_token.encode() not in response_body
        assert not any(
            handler.browser_token.encode() in value for _, value in response_headers
        )

        cancel_scope, cancel_chunks = make_valid_operation_request(
            "cancel",
            cookie_header=f"{HANDOFF_COOKIE}={handler.browser_token}".encode(),
        )
        status, response_headers, response_body = await call_app(
            app,
            cancel_scope,
            cancel_chunks,
        )
        assert status == 204
        assert response_body == b""
        assert not any(
            handler.browser_token.encode() in value for _, value in response_headers
        )
        assert not any(
            handler.redirect_token.encode() in value for _, value in response_headers
        )

        confirm_scope, confirm_chunks = make_valid_operation_request(
            "confirm",
            cookie_header=f"{HANDOFF_COOKIE}={handler.browser_token}".encode(),
        )
        status, response_headers, response_body = await call_app(
            app,
            confirm_scope,
            confirm_chunks,
        )
        assert status == 204
        assert response_body == b""
        assert not any(
            handler.browser_token.encode() in value for _, value in response_headers
        )
        redirect_slots = [
            name
            for name, value in response_headers
            if handler.redirect_token.encode() in value
        ]
        assert redirect_slots == [b"set-cookie"]

        redirect_scope, redirect_chunks = make_valid_operation_request(
            "redirect",
            cookie_header=f"{REDIRECT_COOKIE}={handler.redirect_token}".encode(),
        )
        status, response_headers, response_body = await call_app(
            app,
            redirect_scope,
            redirect_chunks,
        )
        assert status == 303
        assert response_body == b""
        assert not any(
            handler.redirect_token.encode() in value for _, value in response_headers
        )
        assert [
            name
            for name, value in response_headers
            if handler.link_token.encode() in value
        ] == [b"location"]
        assert [
            name
            for name, value in response_headers
            if handler.nonce.encode() in value
        ] == [b"location"]

        assert handler.calls == [
            ("bootstrap", (capsule,)),
            (
                "inspect",
                (
                    b"Bearer header.payload.signature",
                    FLOW_ID,
                    handler.browser_token,
                ),
            ),
            ("cancel", (FLOW_ID, handler.browser_token)),
            (
                "confirm",
                (
                    b"Bearer header.payload.signature",
                    FLOW_ID,
                    handler.browser_token,
                ),
            ),
            ("redirect", (FLOW_ID, handler.redirect_token)),
        ]

    asyncio.run(scenario())


def test_confirm_set_cookie_can_feed_the_exact_redirect_navigation_chain() -> None:
    async def scenario() -> None:
        handler = SensitiveSlotHandler()
        app = make_middleware(handler)

        confirm_scope, confirm_chunks = make_valid_operation_request(
            "confirm",
            cookie_header=f"{HANDOFF_COOKIE}={handler.browser_token}".encode(),
        )
        status, confirm_headers, response_body = await call_app(
            app,
            confirm_scope,
            confirm_chunks,
        )
        assert status == 204
        assert response_body == b""
        set_cookies = [
            value.decode("ascii")
            for name, value in confirm_headers
            if name == b"set-cookie"
        ]
        redirect_cookie = next(
            value.split(";", 1)[0]
            for value in set_cookies
            if value.startswith(f"{REDIRECT_COOKIE}=")
        )

        redirect_scope, redirect_chunks = make_valid_operation_request(
            "redirect",
            cookie_header=redirect_cookie.encode("ascii"),
        )
        status, redirect_headers, response_body = await call_app(
            app,
            redirect_scope,
            redirect_chunks,
        )

        assert status == 303
        assert response_body == b""
        location = next(
            value.decode("ascii")
            for name, value in redirect_headers
            if name == b"location"
        )
        assert location.startswith(
            "https://access.line.me/dialog/bot/accountLink?"
        )
        assert handler.calls[-1] == (
            "redirect",
            (FLOW_ID, handler.redirect_token),
        )

    asyncio.run(scenario())


def test_redirect_without_the_flow_cookie_is_a_local_restart_not_success() -> None:
    async def scenario() -> None:
        handler = FakeHandler()
        app = make_middleware(handler)
        redirect_scope, redirect_chunks = make_valid_operation_request(
            "redirect",
            cookie_header=b"unrelated=value",
        )

        status, response_headers, response_body = await call_app(
            app,
            redirect_scope,
            redirect_chunks,
        )

        assert status == 303
        assert response_body == b""
        assert (b"location", b"/line/account-link/result?status=restart") in response_headers
        assert not any(
            name == b"location" and value.startswith(b"https://access.line.me/")
            for name, value in response_headers
        )
        assert handler.calls == [("redirect", (FLOW_ID, None))]

    asyncio.run(scenario())


def test_redirect_diagnostics_classify_admission_without_leaking_request_values(
    caplog,
) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.INFO)
        handler = FakeHandler()
        app = make_middleware(handler)
        body = f"intent=redirect&flow_id={FLOW_ID}".encode()
        secret = "lalr1.v1.iv.REDIRECT-COOKIE-SECRET-CANARY"

        base_headers = security_headers(mode=b"navigate", dest=b"document") + [
            (b"content-type", b"application/x-www-form-urlencoded"),
            (b"cookie", f"{REDIRECT_COOKIE}={secret}".encode()),
        ]

        def without(name: bytes) -> list[tuple[bytes, bytes]]:
            return [pair for pair in base_headers if pair[0] != name]

        cases = (
            ("REDIRECT_REJECT_ORIGIN", without(b"origin"), body),
            ("REDIRECT_REJECT_FETCH_SITE", without(b"sec-fetch-site"), body),
            (
                "REDIRECT_REJECT_FETCH_MODE",
                without(b"sec-fetch-mode") + [(b"sec-fetch-mode", b"cors")],
                body,
            ),
            (
                "REDIRECT_REJECT_FETCH_DEST",
                without(b"sec-fetch-dest") + [(b"sec-fetch-dest", b"empty")],
                body,
            ),
            (
                "REDIRECT_REJECT_CONTENT_TYPE",
                without(b"content-type") + [(b"content-type", b"text/plain")],
                body,
            ),
            ("REDIRECT_REJECT_BODY", base_headers, b"intent=invalid"),
            (
                "REDIRECT_REJECT_COOKIE_INVALID",
                base_headers
                + [(b"cookie", f"{REDIRECT_COOKIE}=duplicate-secret".encode())],
                body,
            ),
        )
        for reason, rejected_headers, rejected_body in cases:
            caplog.clear()
            status, response_headers, _ = await call_app(
                app,
                make_scope(REDIRECT_PATH, "POST", headers=rejected_headers),
                [rejected_body],
            )

            assert status == 303
            assert (
                b"location",
                b"/line/account-link/result?status=restart",
            ) in response_headers
            assert handler.calls == []
            assert f"diagnostic={reason}" in caplog.text
            assert secret not in caplog.text
            assert FLOW_ID not in caplog.text
            assert PUBLIC_ORIGIN not in caplog.text

        caplog.clear()
        status, _, _ = await call_app(
            app,
            make_scope(REDIRECT_PATH, "POST", headers=base_headers),
            [body],
        )

        assert status == 303
        assert handler.calls == [("redirect", (FLOW_ID, secret))]
        assert "diagnostic=REDIRECT_ADMISSION_ACCEPTED_COOKIE_PRESENT" in caplog.text
        assert secret not in caplog.text
        assert FLOW_ID not in caplog.text

    asyncio.run(scenario())


def test_redirect_diagnostics_distinguish_missing_flow_cookie_without_exposing_body(
    caplog,
) -> None:
    async def scenario() -> None:
        caplog.set_level(logging.INFO)
        handler = FakeHandler()
        app = make_middleware(handler)
        body = f"intent=redirect&flow_id={FLOW_ID}".encode()
        headers = security_headers(mode=b"navigate", dest=b"document") + [
            (b"content-type", b"application/x-www-form-urlencoded"),
        ]

        status, response_headers, _ = await call_app(
            app,
            make_scope(REDIRECT_PATH, "POST", headers=headers),
            [body],
        )

        assert status == 303
        assert (b"location", b"/line/account-link/result?status=restart") in response_headers
        assert handler.calls == [("redirect", (FLOW_ID, None))]
        assert "diagnostic=REDIRECT_ADMISSION_ACCEPTED_COOKIE_ABSENT" in caplog.text
        assert FLOW_ID not in caplog.text
        assert body.decode() not in caplog.text

    asyncio.run(scenario())


def test_capability_probe_is_public_cookie_path_external_and_rejects_credentials() -> None:
    async def scenario() -> None:
        handler = FakeHandler()
        app = make_middleware(handler)
        status, response_headers, body = await call_app(
            app,
            make_scope(CAPABILITY_PATH, "GET"),
        )
        assert status == 200
        assert json.loads(body) == {"status": "DISABLED_READY"}
        assert_common_response_headers(response_headers)

        rejected_headers = (
            [(b"cookie", b"canary=value")],
            [(b"authorization", b"Bearer must-not-parse")],
            [(b"content-type", b"application/json")],
        )
        for headers in rejected_headers:
            status, response_headers, response_body = await call_app(
                app,
                make_scope(CAPABILITY_PATH, "GET", headers=headers),
            )
            assert status == 400, headers
            assert json.loads(response_body)["detail"]["code"] == (
                "LINE_ACCOUNT_LINK_INVALID"
            )
            assert_common_response_headers(response_headers)
            assert_no_cookie_mutation(response_headers)

        status, response_headers, response_body = await call_app(
            app,
            make_scope(CAPABILITY_PATH, "GET", query=b"tenant=canary"),
        )
        assert status == 400
        assert b"tenant" not in response_body
        assert_common_response_headers(response_headers)
        assert_no_cookie_mutation(response_headers)

        status, response_headers, response_body = await call_app(
            app,
            make_scope(CAPABILITY_PATH, "GET"),
            [b"{}"],
        )
        assert status == 400
        assert json.loads(response_body)["detail"]["code"] == (
            "LINE_ACCOUNT_LINK_INVALID"
        )
        assert_common_response_headers(response_headers)
        assert_no_cookie_mutation(response_headers)

        for method in ("HEAD", "OPTIONS", "POST"):
            status, response_headers, response_body = await call_app(
                app,
                make_scope(CAPABILITY_PATH, method),
            )
            assert status == 405, method
            assert_common_response_headers(response_headers)
            assert not any(
                name in {b"location", b"set-cookie"}
                for name, _ in response_headers
            )
            if method == "HEAD":
                assert response_body == b""
            else:
                assert json.loads(response_body)["detail"]["code"] == (
                    "LINE_ACCOUNT_LINK_INVALID"
                )

        assert handler.calls == [("health", ())]

    asyncio.run(scenario())


def test_exact_method_path_and_raw_path_matrix_is_sanitized_before_handler() -> None:
    async def scenario() -> None:
        exact_paths = (HANDOFF_PATH, CONFIRM_PATH, REDIRECT_PATH)
        for path in exact_paths:
            for method in ("HEAD", "OPTIONS", "PATCH"):
                handler = FakeHandler()
                app = make_middleware(handler)
                status, response_headers, response_body = await call_app(
                    app,
                    make_scope(path, method),
                )
                assert status == 405, (path, method)
                assert handler.calls == [], (path, method)
                assert_common_response_headers(response_headers)
                assert not any(
                    name in {b"location", b"set-cookie"}
                    for name, _ in response_headers
                )
                if method == "HEAD":
                    assert response_body == b""
                else:
                    assert json.loads(response_body)["detail"]["code"] == (
                        "LINE_ACCOUNT_LINK_INVALID"
                    )

        aliases = [
            (path + "/", None)
            for path in exact_paths
        ] + [
            (path, b"%2f" + path.encode().lstrip(b"/"))
            for path in exact_paths
        ]
        for path, raw_path in aliases:
            handler = FakeHandler()
            app = make_middleware(handler)
            status, response_headers, response_body = await call_app(
                app,
                make_scope(path, "POST", raw_path=raw_path),
            )
            assert status == 404, (path, raw_path)
            assert json.loads(response_body)["detail"]["code"] == (
                "LINE_ACCOUNT_LINK_INVALID"
            )
            assert handler.calls == [], (path, raw_path)
            assert_common_response_headers(response_headers)
            assert not any(
                name in {b"location", b"set-cookie"}
                for name, _ in response_headers
            )

    asyncio.run(scenario())


def test_query_string_is_rejected_for_all_five_exact_operations() -> None:
    async def scenario() -> None:
        for operation in ("bootstrap", "inspect", "cancel", "confirm", "redirect"):
            handler = FakeHandler()
            app = make_middleware(handler)
            scope, chunks = make_valid_operation_request(operation)
            scope["query_string"] = b"sensitive_canary=1"
            status, response_headers, response_body = await call_app(app, scope, chunks)
            assert handler.calls == [], operation
            assert_common_response_headers(response_headers)
            assert_no_cookie_mutation(response_headers)
            assert b"sensitive_canary" not in response_body
            if operation == "redirect":
                assert status == 303
                assert response_body == b""
                assert (
                    b"location",
                    b"/line/account-link/result?status=restart",
                ) in response_headers
            else:
                assert status == 400, operation
                assert json.loads(response_body)["detail"]["code"] == (
                    "LINE_ACCOUNT_LINK_INVALID"
                )

    asyncio.run(scenario())


def test_required_origin_and_fetch_metadata_matrix_rejects_missing_duplicate_or_wrong_values() -> None:
    async def scenario() -> None:
        expected_by_operation = {
            "bootstrap": {
                b"origin": PUBLIC_ORIGIN.encode(),
                b"sec-fetch-site": b"same-origin",
                b"sec-fetch-mode": b"cors",
                b"sec-fetch-dest": b"empty",
            },
            "inspect": {
                b"sec-fetch-site": b"same-origin",
                b"sec-fetch-mode": b"cors",
                b"sec-fetch-dest": b"empty",
            },
            "cancel": {
                b"origin": PUBLIC_ORIGIN.encode(),
                b"sec-fetch-site": b"same-origin",
                b"sec-fetch-mode": b"cors",
                b"sec-fetch-dest": b"empty",
            },
            "confirm": {
                b"origin": PUBLIC_ORIGIN.encode(),
                b"sec-fetch-site": b"same-origin",
                b"sec-fetch-mode": b"cors",
                b"sec-fetch-dest": b"empty",
            },
            "redirect": {
                b"origin": PUBLIC_ORIGIN.encode(),
                b"sec-fetch-site": b"same-origin",
                b"sec-fetch-mode": b"navigate",
                b"sec-fetch-dest": b"document",
            },
        }
        wrong_values = {
            b"origin": b"null",
            b"sec-fetch-site": b"cross-site",
            b"sec-fetch-mode": b"no-cors",
            b"sec-fetch-dest": b"iframe",
        }

        for operation, requirements in expected_by_operation.items():
            for required_name, expected_value in requirements.items():
                scope, chunks = make_valid_operation_request(operation)
                base_headers = list(scope["headers"])
                variants = {
                    "missing": [
                        pair for pair in base_headers if pair[0] != required_name
                    ],
                    "duplicate": base_headers + [(required_name, expected_value)],
                    "wrong": [
                        (
                            name,
                            wrong_values[required_name]
                            if name == required_name
                            else value,
                        )
                        for name, value in base_headers
                    ],
                }
                for variant, headers in variants.items():
                    handler = FakeHandler()
                    app = make_middleware(handler)
                    rejected_scope = dict(scope)
                    rejected_scope["headers"] = headers
                    status, response_headers, response_body = await call_app(
                        app,
                        rejected_scope,
                        chunks,
                    )
                    label = (operation, required_name, variant)
                    assert handler.calls == [], label
                    assert_common_response_headers(response_headers)
                    assert_no_cookie_mutation(response_headers)
                    if operation == "redirect":
                        assert status == 303, label
                        assert response_body == b""
                        assert (
                            b"location",
                            b"/line/account-link/result?status=restart",
                        ) in response_headers
                    else:
                        assert status == 400, label
                        assert json.loads(response_body)["detail"]["code"] == (
                            "LINE_ACCOUNT_LINK_INVALID"
                        )

    asyncio.run(scenario())


def test_public_operation_authorization_and_confirm_action_headers_fail_closed() -> None:
    async def scenario() -> None:
        for operation in ("bootstrap", "cancel", "redirect"):
            handler = FakeHandler()
            app = make_middleware(handler)
            scope, chunks = make_valid_operation_request(operation)
            scope["headers"].append((b"authorization", b"Bearer must-not-parse"))
            status, response_headers, _ = await call_app(app, scope, chunks)
            assert status == (303 if operation == "redirect" else 400), operation
            assert handler.calls == [], operation
            assert_common_response_headers(response_headers)
            assert_no_cookie_mutation(response_headers)

        for variant, confirm_header in {
            "missing": [],
            "duplicate": [
                (b"x-aibox-link-confirm", b"1"),
                (b"x-aibox-link-confirm", b"1"),
            ],
            "wrong": [(b"x-aibox-link-confirm", b"true")],
        }.items():
            handler = FakeHandler()
            app = make_middleware(handler)
            scope, chunks = make_valid_operation_request("confirm")
            scope["headers"] = [
                pair
                for pair in scope["headers"]
                if pair[0] != b"x-aibox-link-confirm"
            ] + confirm_header
            status, response_headers, response_body = await call_app(app, scope, chunks)
            assert status == 400, variant
            assert json.loads(response_body)["detail"]["code"] == (
                "LINE_ACCOUNT_LINK_INVALID"
            )
            assert handler.calls == [], variant
            assert_common_response_headers(response_headers)
            assert_no_cookie_mutation(response_headers)

    asyncio.run(scenario())


def test_capability_trailing_slash_is_sanitized_before_downstream_router_redirect() -> None:
    async def scenario() -> None:
        downstream_calls: list[str] = []

        async def downstream(scope, receive, send) -> None:
            downstream_calls.append(scope["path"])
            await send(
                {
                    "type": "http.response.start",
                    "status": 307,
                    "headers": [(b"location", CAPABILITY_PATH.encode())],
                }
            )
            await send({"type": "http.response.body", "body": b""})

        handler = FakeHandler()
        app = LineAccountLinkASGIMiddleware(
            downstream,
            handler_provider=lambda: handler,
            public_origin=PUBLIC_ORIGIN,
        )
        status, response_headers, response_body = await call_app(
            app,
            make_scope(CAPABILITY_PATH + "/", "GET"),
        )
        assert status == 404
        assert json.loads(response_body)["detail"]["code"] == (
            "LINE_ACCOUNT_LINK_INVALID"
        )
        assert downstream_calls == []
        assert handler.calls == []
        assert_common_response_headers(response_headers)
        assert not any(
            name in {b"location", b"set-cookie"}
            for name, _ in response_headers
        )

    asyncio.run(scenario())


def test_trailing_slash_alias_and_unlisted_method_are_sanitized_without_redirect() -> None:
    async def scenario() -> None:
        handler = FakeHandler()
        app = make_middleware(handler)
        base = "/api/v1/integrations/line/account-links/handoff"
        status, headers, _ = await call_app(app, make_scope(base + "/", "POST"))
        assert status == 404
        assert not any(name in {b"location", b"set-cookie"} for name, _ in headers)

        status, headers, _ = await call_app(app, make_scope(base, "PATCH"))
        assert status == 405
        assert not any(name in {b"location", b"set-cookie"} for name, _ in headers)
        assert handler.calls == []

    asyncio.run(scenario())
