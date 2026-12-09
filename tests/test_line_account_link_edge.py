from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
CADDYFILE = ROOT / "deploy" / "cloud-private" / "Caddyfile.dev"
EDGE_PROBE = ROOT / "scripts" / "verify-line-account-link-edge.py"
EDGE_DRAIN_UPSTREAM = ROOT / "gateway" / "app" / "test_edge_body_probe.py"
COMPOSE = ROOT / "deploy" / "cloud-private" / "compose.dev.yaml"
FULL_STACK_WORKFLOW = ROOT / ".github" / "workflows" / "full-stack-smoke.yml"


def _load_module(path: Path, name: str) -> ModuleType:
    assert path.is_file(), f"missing test-only edge module: {path}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_asgi(
    app: Any,
    *,
    path: str,
    method: str = "POST",
    headers: list[tuple[bytes, bytes]] | None = None,
    body_chunks: tuple[bytes, ...] = (),
) -> list[dict[str, Any]]:
    async def invoke() -> list[dict[str, Any]]:
        requests = [
            {
                "type": "http.request",
                "body": chunk,
                "more_body": index < len(body_chunks) - 1,
            }
            for index, chunk in enumerate(body_chunks)
        ]
        if not requests:
            requests.append({"type": "http.request", "body": b"", "more_body": False})
        sent: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return requests.pop(0)

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "scheme": "http",
                "method": method,
                "path": path,
                "raw_path": path.encode("ascii"),
                "query_string": b"",
                "headers": headers or [],
                "client": ("127.0.0.1", 12345),
                "server": ("testserver", 80),
            },
            receive,
            send,
        )
        return sent

    return asyncio.run(invoke())


def test_caddy_pins_header_timeout_and_binary_header_limit() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")

    assert "read_header 5s" in text
    assert "max_header_size 16KiB" in text
    assert "max_header_size 16KB" not in text
    assert "read_body" not in text


def test_caddy_limits_only_line_account_link_api_bodies_without_buffering() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")

    assert (
        "@line_account_link_api path /api/v1/integrations/line/account-links/*" in text
    )
    assert "request_body {" in text
    assert "max_size 4096" in text
    assert "request_buffers" not in text
    assert text.index("request_body {") < text.index("reverse_proxy aibox-api:8000")


def test_sensitive_browser_paths_receive_exact_security_header_contract() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")

    assert (
        "@line_account_link_page path /line/account-link /line/account-link/result /auth/callback"
        in text
    )
    for expected in [
        'Cache-Control "no-store"',
        'Pragma "no-cache"',
        'Referrer-Policy "same-origin"',
        'X-Frame-Options "DENY"',
        'X-Content-Type-Options "nosniff"',
        'Cross-Origin-Opener-Policy "same-origin"',
        "default-src 'none'",
        "script-src 'self'",
        "connect-src 'self' {$AI_BOX_KEYCLOAK_PUBLIC_ORIGIN}",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "font-src 'self'",
        "worker-src 'none'",
        "frame-src 'none'",
        "object-src 'none'",
        "base-uri 'none'",
        "frame-ancestors 'none'",
        "form-action 'self' https://access.line.me",
    ]:
        assert expected in text

    csp = next(line for line in text.splitlines() if "Content-Security-Policy" in line)
    assert "script-src 'self' 'unsafe-inline'" not in csp
    assert "unsafe-eval" not in csp
    assert "script-src *" not in csp

    header_block_start = text.index("header @line_account_link_page {")
    header_block_end = text.index("\n    }", header_block_start)
    header_block = text[header_block_start:header_block_end]
    assert "\n        defer\n" in header_block


def test_caddy_removes_cookie_only_before_static_web_upstream() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")

    api_block_start = text.index("@line_account_link_api")
    web_block_start = text.index("reverse_proxy web:5173")
    assert "header_up -Cookie" not in text[api_block_start:web_block_start]
    assert "header_up -Cookie" in text[web_block_start:]


def test_full_stack_owns_real_caddy_parser_body_and_upload_negative_controls() -> None:
    workflow = FULL_STACK_WORKFLOW.read_text(encoding="utf-8")
    probe = EDGE_PROBE.read_text(encoding="utf-8")

    assert "timeout-minutes: 40" in workflow
    assert "python3 scripts/verify-line-account-link-edge.py" in workflow
    for marker in (
        "oversize-header-431",
        "slow-header-terminated",
        "oversize-body-413",
        "chunked-oversize-body-413-no-product-work",
        "slow-body-408",
        "manual-upload-50mib-negative-control",
        "flow-path-exact-production-parser",
        "flow-path-query-no-redirect",
        "flow-path-trailing-slash-no-redirect",
        "flow-path-encoded-alias-no-redirect",
        "flow-cookie-forwarding",
    ):
        assert marker in probe
    assert "MANUAL_UPLOAD_BYTES = 50 * 1024 * 1024" in probe
    assert "Transfer-Encoding: chunked" in probe
    assert 'observation["bootstrap_calls"] == 0' in probe


def test_edge_probe_flow_cookie_forwarding_uses_version_bound_v1_wire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _load_module(EDGE_PROBE, "verify_line_account_link_edge_cookie_wire")
    requests: list[bytes] = []

    monkeypatch.setattr(probe, "_reset_edge_observation", lambda _host, _port: None)
    monkeypatch.setattr(
        probe,
        "_exchange",
        lambda _host, _port, request: (
            requests.append(request)
            or b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n"
        ),
    )
    monkeypatch.setattr(
        probe,
        "_edge_observation",
        lambda _host, _port: {"bootstrap_calls": 0, "inspect_calls": 1},
    )

    probe.verify_flow_cookie_forwarding("127.0.0.1", 8080)

    assert requests == [
        b"GET /api/v1/integrations/line/account-links/handoff HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"Sec-Fetch-Site: same-origin\r\n"
        b"Sec-Fetch-Mode: cors\r\n"
        b"Sec-Fetch-Dest: empty\r\n"
        b"Authorization: Bearer test-probe\r\n"
        b"X-AIBox-Link-Flow: A1234567890_B123456789\r\n"
        b"X-AIBox-Test-Edge-Body-Probe: handoff-chunked-v1\r\n"
        b"Cookie: aibox-line-handoff-test-v1-A1234567890_B123456789="
        b"lalb1.v1.iv.edge-probe\r\n"
        b"Connection: close\r\n\r\n"
    ]


def test_edge_probe_uses_final_response_after_any_interim_status() -> None:
    probe = _load_module(EDGE_PROBE, "verify_line_account_link_edge")
    response = (
        b"HTTP/1.1 100 Continue\r\n\r\n"
        b"HTTP/1.1 200 OK\r\nContent-Length: 27\r\n\r\n"
        b'{"bytes_received":52428800}'
    )

    assert probe._status(response) == 200
    assert probe._response_body(response) == b'{"bytes_received":52428800}'


def test_manual_upload_negative_control_requires_exact_upstream_byte_count() -> None:
    probe = _load_module(EDGE_PROBE, "verify_line_account_link_edge_count")
    expected = 50 * 1024 * 1024 + 182
    good = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n" + json.dumps(
        {"bytes_received": expected}, separators=(",", ":")
    ).encode("ascii")

    probe._assert_exact_drain_count(good, expected)
    with pytest.raises(AssertionError):
        probe._assert_exact_drain_count(
            b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n",
            expected,
        )
    with pytest.raises(AssertionError):
        probe._assert_exact_drain_count(
            b"HTTP/1.1 200 OK\r\n\r\n"
            + json.dumps(
                {"bytes_received": expected - 1}, separators=(",", ":")
            ).encode("ascii"),
            expected,
        )


def test_edge_probe_requires_sanitized_flow_errors_without_redirect_or_cookie() -> None:
    probe = _load_module(EDGE_PROBE, "verify_line_account_link_edge_sanitized")
    body = json.dumps(
        {
            "detail": {
                "code": "LINE_ACCOUNT_LINK_INVALID",
                "message": "fixed",
            }
        },
        separators=(",", ":"),
    ).encode("utf-8")
    common_headers = (
        b"Cache-Control: no-store\r\n"
        b"Pragma: no-cache\r\n"
        b"Referrer-Policy: no-referrer\r\n"
        b"Content-Type: application/json\r\n"
    )
    good = b"HTTP/1.1 404 Not Found\r\n" + common_headers + b"\r\n" + body

    probe._assert_sanitized_flow_error(good, 404)
    for forbidden in (
        b"Location: /normalized\r\n",
        b"Set-Cookie: secret=canary\r\n",
    ):
        response = (
            b"HTTP/1.1 404 Not Found\r\n" + common_headers + forbidden + b"\r\n" + body
        )
        with pytest.raises(AssertionError):
            probe._assert_sanitized_flow_error(response, 404)


def test_manual_upload_probe_removes_expect_and_early_auth_success_claim() -> None:
    probe = EDGE_PROBE.read_text(encoding="utf-8")

    assert "Expect: 100-continue" not in probe
    assert "_assert_exact_drain_count(response, content_length)" in probe
    assert "_status(response) == 401" not in probe


def test_test_only_drain_upstream_is_guarded_and_not_part_of_normal_runtime() -> None:
    compose = COMPOSE.read_text(encoding="utf-8")
    workflow = FULL_STACK_WORKFLOW.read_text(encoding="utf-8")
    upstream = EDGE_DRAIN_UPSTREAM.read_text(encoding="utf-8")

    assert (
        "AI_BOX_TEST_EDGE_BODY_PROBE: ${AI_BOX_TEST_EDGE_BODY_PROBE:-false}" in compose
    )
    assert '"$$DEPLOYMENT_ENVIRONMENT" = "TEST"' in compose
    assert "app.test_edge_body_probe:create_app" in compose
    assert "--factory" in compose
    assert "exec uvicorn app.main:app" in compose
    assert compose.index(
        'if [ "$$AI_BOX_TEST_EDGE_BODY_PROBE" = "true" ]'
    ) < compose.index("alembic upgrade head")
    assert "AI_BOX_TEST_EDGE_BODY_PROBE=true" in workflow
    assert "LineAccountLinkASGIMiddleware(" in upstream
    assert "await self._handoff_probe_app(scope, receive, send)" in upstream


def test_test_only_drain_upstream_rejects_non_test_activation() -> None:
    upstream = _load_module(EDGE_DRAIN_UPSTREAM, "test_edge_body_probe_gate")

    async def delegate(scope: Any, receive: Any, send: Any) -> None:
        raise AssertionError("delegate must not be constructed")

    with pytest.raises(RuntimeError, match="TEST"):
        upstream.build_test_edge_body_probe(
            delegate,
            deployment_environment="PRODUCTION",
            enabled="true",
            public_origin="http://localhost:8080",
        )
    with pytest.raises(RuntimeError, match="explicitly enabled"):
        upstream.build_test_edge_body_probe(
            delegate,
            deployment_environment="TEST",
            enabled="false",
            public_origin="http://localhost:8080",
        )


def test_test_only_drain_upstream_counts_chunks_without_echoing_input() -> None:
    upstream = _load_module(EDGE_DRAIN_UPSTREAM, "test_edge_body_probe_count")
    delegated: list[str] = []

    async def delegate(scope: Any, receive: Any, send: Any) -> None:
        delegated.append(scope["path"])

    app = upstream.build_test_edge_body_probe(
        delegate,
        deployment_environment="TEST",
        enabled="true",
        public_origin="http://localhost:8080",
    )
    body_canary = b"body-secret-canary"
    cookie_canary = b"cookie-secret-canary"
    messages = _run_asgi(
        app,
        path=upstream.PROBE_PATH,
        headers=[
            (upstream.PROBE_HEADER_NAME, upstream.PROBE_HEADER_VALUE),
            (b"cookie", cookie_canary),
        ],
        body_chunks=(body_canary, b"-second-chunk"),
    )

    assert delegated == []
    assert messages[0]["type"] == "http.response.start"
    assert messages[0]["status"] == 200
    payload = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    assert json.loads(payload) == {
        "bytes_received": len(body_canary) + len(b"-second-chunk")
    }
    serialized = repr(messages).encode("utf-8")
    assert body_canary not in serialized
    assert cookie_canary not in serialized


def test_test_only_drain_upstream_delegates_without_exact_probe_header() -> None:
    upstream = _load_module(EDGE_DRAIN_UPSTREAM, "test_edge_body_probe_delegate")
    delegated: list[str] = []

    async def delegate(scope: Any, receive: Any, send: Any) -> None:
        delegated.append(scope["path"])

    app = upstream.build_test_edge_body_probe(
        delegate,
        deployment_environment="TEST",
        enabled="true",
        public_origin="http://localhost:8080",
    )
    _run_asgi(app, path=upstream.PROBE_PATH, body_chunks=(b"not-a-probe",))
    _run_asgi(app, path="/api/v1/version", method="GET")
    _run_asgi(app, path=upstream.HANDOFF_PATH, body_chunks=(b"normal-product",))

    assert delegated == [
        upstream.PROBE_PATH,
        "/api/v1/version",
        upstream.HANDOFF_PATH,
    ]


def test_test_only_upstream_runs_handoff_probe_through_production_middleware() -> None:
    upstream = _load_module(EDGE_DRAIN_UPSTREAM, "test_edge_body_probe_handoff")
    delegated: list[str] = []

    async def delegate(scope: Any, receive: Any, send: Any) -> None:
        delegated.append(scope["path"])

    app = upstream.build_test_edge_body_probe(
        delegate,
        deployment_environment="TEST",
        enabled="true",
        public_origin="http://localhost:8080",
    )
    body = b'{"handoff":"lalh1.v1.A.B"}'
    handoff_messages = _run_asgi(
        app,
        path=upstream.HANDOFF_PATH,
        headers=[
            (upstream.PROBE_HEADER_NAME, upstream.HANDOFF_PROBE_HEADER_VALUE),
            (b"origin", b"http://localhost:8080"),
            (b"sec-fetch-site", b"same-origin"),
            (b"sec-fetch-mode", b"cors"),
            (b"sec-fetch-dest", b"empty"),
            (b"content-type", b"application/json"),
            (b"transfer-encoding", b"chunked"),
        ],
        body_chunks=(body,),
    )
    observation_messages = _run_asgi(
        app,
        path=upstream.OBSERVATION_PATH,
        method="GET",
        headers=[
            (upstream.PROBE_HEADER_NAME, upstream.OBSERVE_HEADER_VALUE),
        ],
    )

    assert handoff_messages[0]["status"] == 204
    observation_body = b"".join(
        message.get("body", b"")
        for message in observation_messages
        if message["type"] == "http.response.body"
    )
    assert json.loads(observation_body) == {
        "bootstrap_calls": 1,
        "inspect_calls": 0,
    }
    assert delegated == []


def test_test_only_upstream_chunked_oversize_never_calls_product_handler() -> None:
    upstream = _load_module(EDGE_DRAIN_UPSTREAM, "test_edge_body_probe_oversize")
    delegated: list[str] = []

    async def delegate(scope: Any, receive: Any, send: Any) -> None:
        delegated.append(scope["path"])

    app = upstream.build_test_edge_body_probe(
        delegate,
        deployment_environment="TEST",
        enabled="true",
        public_origin="http://localhost:8080",
    )
    messages = _run_asgi(
        app,
        path=upstream.HANDOFF_PATH,
        headers=[
            (upstream.PROBE_HEADER_NAME, upstream.HANDOFF_PROBE_HEADER_VALUE),
            (b"origin", b"http://localhost:8080"),
            (b"sec-fetch-site", b"same-origin"),
            (b"sec-fetch-mode", b"cors"),
            (b"sec-fetch-dest", b"empty"),
            (b"content-type", b"application/json"),
            (b"transfer-encoding", b"chunked"),
        ],
        body_chunks=(b"x" * 2_048,) * 3,
    )
    observation_messages = _run_asgi(
        app,
        path=upstream.OBSERVATION_PATH,
        method="GET",
        headers=[
            (upstream.PROBE_HEADER_NAME, upstream.OBSERVE_HEADER_VALUE),
        ],
    )
    observation_body = b"".join(
        message.get("body", b"")
        for message in observation_messages
        if message["type"] == "http.response.body"
    )

    assert messages[0]["status"] == 413
    assert json.loads(observation_body) == {
        "bootstrap_calls": 0,
        "inspect_calls": 0,
    }
    assert delegated == []

    reset_messages = _run_asgi(
        app,
        path=upstream.OBSERVATION_PATH,
        method="POST",
        headers=[
            (upstream.PROBE_HEADER_NAME, upstream.RESET_HEADER_VALUE),
        ],
    )
    assert reset_messages[0]["status"] == 204


def test_test_only_upstream_uses_production_cookie_parser_for_inspect_probe() -> None:
    upstream = _load_module(EDGE_DRAIN_UPSTREAM, "test_edge_body_probe_cookie")
    delegated: list[str] = []

    async def delegate(scope: Any, receive: Any, send: Any) -> None:
        delegated.append(scope["path"])

    app = upstream.build_test_edge_body_probe(
        delegate,
        deployment_environment="TEST",
        enabled="true",
        public_origin="http://localhost:8080",
    )
    flow_id = "A1234567890_B123456789"
    cookie_canary = f"aibox-line-handoff-test-v1-{flow_id}=lalb1.v1.iv.edge-probe"
    messages = _run_asgi(
        app,
        path=upstream.HANDOFF_PATH,
        method="GET",
        headers=[
            (upstream.PROBE_HEADER_NAME, upstream.HANDOFF_PROBE_HEADER_VALUE),
            (b"sec-fetch-site", b"same-origin"),
            (b"sec-fetch-mode", b"cors"),
            (b"sec-fetch-dest", b"empty"),
            (b"authorization", b"Bearer test-probe"),
            (b"x-aibox-link-flow", flow_id.encode("ascii")),
            (b"cookie", cookie_canary.encode("ascii")),
        ],
    )
    observation_messages = _run_asgi(
        app,
        path=upstream.OBSERVATION_PATH,
        method="GET",
        headers=[
            (upstream.PROBE_HEADER_NAME, upstream.OBSERVE_HEADER_VALUE),
        ],
    )
    observation_body = b"".join(
        message.get("body", b"")
        for message in observation_messages
        if message["type"] == "http.response.body"
    )

    assert messages[0]["status"] == 204
    assert json.loads(observation_body) == {
        "bootstrap_calls": 0,
        "inspect_calls": 1,
    }
    assert cookie_canary.encode("ascii") not in repr(messages).encode("utf-8")
    assert delegated == []
