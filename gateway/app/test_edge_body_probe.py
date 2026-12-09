"""TEST-only upstream that proves Caddy forwarded an entire request body.

This module is not imported by the normal Gateway entrypoint.  The development
Compose command selects ``create_app`` only when the explicit probe flag is
true, and this factory independently refuses every non-TEST deployment.
"""

from __future__ import annotations

__test__ = False

import json
import os
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.line_account_link_api import LineAccountLinkHttpResult

ASGIApp = Callable[
    [
        dict[str, Any],
        Callable[[], Awaitable[dict[str, Any]]],
        Callable[[dict[str, Any]], Awaitable[None]],
    ],
    Awaitable[None],
]

PROBE_PATH = (
    "/api/v1/knowledge-bases/01234567-89ab-4cde-8f01-23456789abcd/documents/uploads"
)
HANDOFF_PATH = "/api/v1/integrations/line/account-links/handoff"
OBSERVATION_PATH = "/api/v1/_test/edge-body-probe"
PROBE_HEADER_NAME = b"x-aibox-test-edge-body-probe"
PROBE_HEADER_VALUE = b"drain-v1"
HANDOFF_PROBE_HEADER_VALUE = b"handoff-chunked-v1"
OBSERVE_HEADER_VALUE = b"observe-v1"
RESET_HEADER_VALUE = b"reset-v1"
_MAX_PROBE_BYTES = 51 * 1024 * 1024


class TestOnlyEdgeBodyProbe:
    """Drain one explicit probe request without retaining or echoing its data."""

    def __init__(self, product_app: ASGIApp, *, public_origin: str) -> None:
        from app.line_account_link_api import (
            LineAccountLinkASGIMiddleware,
            LineAccountLinkHttpResult,
        )

        self._product_app = product_app
        self._counting_handler = _CountingLineAccountLinkHandler(
            LineAccountLinkHttpResult
        )
        self._handoff_probe_app = LineAccountLinkASGIMiddleware(
            product_app,
            handler_provider=lambda: self._counting_handler,
            public_origin=public_origin,
        )

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        headers = scope.get("headers", ())
        probe_values = [
            value for name, value in headers if name.lower() == PROBE_HEADER_NAME
        ]
        is_observation_path = (
            scope.get("type") == "http"
            and scope.get("path") == OBSERVATION_PATH
            and scope.get("query_string", b"") == b""
        )
        if (
            is_observation_path
            and scope.get("method") == "GET"
            and probe_values == [OBSERVE_HEADER_VALUE]
        ):
            await _send_json(
                send,
                200,
                {
                    "bootstrap_calls": self._counting_handler.bootstrap_calls,
                    "inspect_calls": self._counting_handler.inspect_calls,
                },
            )
            return
        if (
            is_observation_path
            and scope.get("method") == "POST"
            and probe_values == [RESET_HEADER_VALUE]
        ):
            self._counting_handler.reset()
            await _send_empty(send, 204)
            return

        if probe_values == [HANDOFF_PROBE_HEADER_VALUE]:
            await self._handoff_probe_app(scope, receive, send)
            return

        is_manual_upload_probe = (
            scope.get("type") == "http"
            and scope.get("method") == "POST"
            and scope.get("path") == PROBE_PATH
            and scope.get("query_string", b"") == b""
            and probe_values == [PROBE_HEADER_VALUE]
        )
        if not is_manual_upload_probe:
            await self._product_app(scope, receive, send)
            return

        bytes_received = await _drain_body(receive)
        if bytes_received is None:
            return
        if bytes_received > _MAX_PROBE_BYTES:
            await _send_json(send, 413, {"error": "probe_body_too_large"})
            return
        await _send_json(send, 200, {"bytes_received": bytes_received})


class _CountingLineAccountLinkHandler:
    """Count only production-middleware operation calls; retain no input."""

    def __init__(self, result_type: type[LineAccountLinkHttpResult]) -> None:
        self._result_type = result_type
        self.bootstrap_calls = 0
        self.inspect_calls = 0

    def reset(self) -> None:
        self.bootstrap_calls = 0
        self.inspect_calls = 0

    async def bootstrap(self, _capsule: str) -> LineAccountLinkHttpResult:
        self.bootstrap_calls += 1
        return self._result_type.empty(204)

    async def capability_health(self) -> LineAccountLinkHttpResult:
        raise RuntimeError("unexpected TEST probe operation")

    async def inspect(
        self,
        _authorization: bytes,
        _flow_id: str,
        _cookie: str,
    ) -> LineAccountLinkHttpResult:
        self.inspect_calls += 1
        return self._result_type.empty(204)

    async def cancel(
        self,
        flow_id: str,
        cookie: str | None,
    ) -> LineAccountLinkHttpResult:
        raise RuntimeError("unexpected TEST probe operation")

    async def confirm(
        self,
        authorization: bytes,
        flow_id: str,
        cookie: str,
    ) -> LineAccountLinkHttpResult:
        raise RuntimeError("unexpected TEST probe operation")

    async def redirect(
        self,
        flow_id: str,
        cookie: str | None,
    ) -> LineAccountLinkHttpResult:
        raise RuntimeError("unexpected TEST probe operation")


async def _drain_body(
    receive: Callable[[], Awaitable[dict[str, Any]]],
) -> int | None:
    bytes_received = 0
    while True:
        message = await receive()
        if message.get("type") == "http.disconnect":
            return None
        if message.get("type") != "http.request":
            continue
        body = message.get("body", b"")
        if type(body) is not bytes:
            return None
        bytes_received += len(body)
        if bytes_received > _MAX_PROBE_BYTES:
            return bytes_received
        if not message.get("more_body", False):
            return bytes_received


async def _send_json(
    send: Callable[[dict[str, Any]], Awaitable[None]],
    status: int,
    payload: dict[str, int | str],
) -> None:
    body = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"cache-control", b"no-store"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})


async def _send_empty(
    send: Callable[[dict[str, Any]], Awaitable[None]],
    status: int,
) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"cache-control", b"no-store"),
                (b"content-length", b"0"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": b"", "more_body": False})


def build_test_edge_body_probe(
    product_app: ASGIApp,
    *,
    deployment_environment: str,
    enabled: str,
    public_origin: str,
) -> TestOnlyEdgeBodyProbe:
    if enabled != "true":
        raise RuntimeError("TEST edge body probe must be explicitly enabled")
    if deployment_environment != "TEST":
        raise RuntimeError("TEST edge body probe cannot run outside TEST")
    if not public_origin:
        raise RuntimeError("TEST edge body probe requires the public origin")
    return TestOnlyEdgeBodyProbe(product_app, public_origin=public_origin)


def create_app() -> TestOnlyEdgeBodyProbe:
    """Uvicorn factory selected only by the guarded Compose TEST command."""

    deployment_environment = os.environ.get("DEPLOYMENT_ENVIRONMENT", "")
    enabled = os.environ.get("AI_BOX_TEST_EDGE_BODY_PROBE", "")
    public_origin = os.environ.get("AI_BOX_PUBLIC_ORIGIN", "")
    if enabled != "true":
        raise RuntimeError("TEST edge body probe must be explicitly enabled")
    if deployment_environment != "TEST":
        raise RuntimeError("TEST edge body probe cannot run outside TEST")
    if not public_origin:
        raise RuntimeError("TEST edge body probe requires the public origin")

    from app.main import app as product_app

    return build_test_edge_body_probe(
        product_app,
        deployment_environment=deployment_environment,
        enabled=enabled,
        public_origin=public_origin,
    )
