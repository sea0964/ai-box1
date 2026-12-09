from __future__ import annotations

import asyncio
import base64
import json
import os
import uuid
from collections.abc import Sequence
from threading import get_ident
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")

from app import main as main_module
from app.line_webhook_adapter import (
    LineWebhookAdapterError,
    LineWebhookErrorCode,
    LineWebhookReceipt,
    ParsedLineSignature,
)

VALID_SIGNATURE = base64.b64encode(b"s" * 32).decode("ascii")


class ReceiveStream:
    def __init__(self, chunks: Sequence[bytes]) -> None:
        self._messages = [
            {
                "type": "http.request",
                "body": chunk,
                "more_body": index < len(chunks) - 1,
            }
            for index, chunk in enumerate(chunks)
        ]
        if not self._messages:
            self._messages.append(
                {"type": "http.request", "body": b"", "more_body": False}
            )
        self.calls = 0

    async def __call__(self) -> dict[str, object]:
        self.calls += 1
        if self._messages:
            return self._messages.pop(0)
        return {"type": "http.disconnect"}


def request_for(
    chunks: Sequence[bytes],
    *,
    headers: Sequence[tuple[str, str]] = (("x-line-signature", VALID_SIGNATURE),),
) -> tuple[Request, ReceiveStream]:
    receive = ReceiveStream(chunks)
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/api/v1/integrations/line/binding/webhook",
        "raw_path": b"/api/v1/integrations/line/binding/webhook",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (name.lower().encode("ascii"), value.encode("ascii"))
            for name, value in headers
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("gateway", 443),
    }
    return Request(scope, receive), receive


class RecordingAdapter:
    def __init__(
        self,
        *,
        receipt: LineWebhookReceipt | None = None,
        error: LineWebhookAdapterError | None = None,
    ) -> None:
        self.receipt = receipt or LineWebhookReceipt(
            processed_account_links=1,
            ignored_events=0,
        )
        self.error = error
        self.calls: list[dict[str, object]] = []
        self.thread_ids: list[int] = []

    def process(self, db: object, **kwargs: object) -> LineWebhookReceipt:
        self.thread_ids.append(get_ident())
        self.calls.append({"db": db, **kwargs})
        if self.error is not None:
            raise self.error
        return self.receipt


def invoke(
    request: Request,
    adapter: RecordingAdapter,
    *,
    binding_id: str | None = None,
) -> dict[str, object]:
    return asyncio.run(
        main_module.receive_line_webhook(
            binding_id=binding_id or str(uuid.uuid4()),
            request=request,
            db=object(),
            adapter=adapter,
        )
    )


def test_line_webhook_route_is_public_per_binding_without_identity_dependency() -> None:
    route = next(
        route
        for route in main_module.app.routes
        if route.path == "/api/v1/integrations/line/{binding_id}/webhook"
    )

    assert route.methods == {"POST"}
    dependency_names = {
        dependency.call.__name__
        for dependency in route.dependant.dependencies
        if hasattr(dependency.call, "__name__")
    }
    assert "resolve_identity_context" not in dependency_names
    assert "get_db" in dependency_names
    assert "get_line_webhook_adapter" in dependency_names


def test_production_factory_reuses_one_messaging_adapter_for_link_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_store = object()
    runtime = SimpleNamespace(initiator=object())
    settings = SimpleNamespace(
        dify_internal_url="http://dify-api",
        deployment_mode="ON_SITE",
        app_version="test",
        source_commit_sha="a" * 40,
    )
    observed: dict[str, object] = {}

    class RecordingMessagingAdapter:
        def __init__(self, *, secret_store: object) -> None:
            observed["messaging_secret_store"] = secret_store

    class RecordingMessageService:
        def __init__(self, **kwargs: object) -> None:
            observed["message_service_kwargs"] = kwargs

    class RecordingWebhookAdapter:
        def __init__(self, **kwargs: object) -> None:
            observed["webhook_kwargs"] = kwargs

    monkeypatch.setattr(main_module, "_line_account_link_runtime", runtime)
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    monkeypatch.setattr(main_module, "LineMessagingAdapter", RecordingMessagingAdapter)
    monkeypatch.setattr(main_module, "LineMessageService", RecordingMessageService)
    monkeypatch.setattr(main_module, "LineWebhookAdapter", RecordingWebhookAdapter)
    monkeypatch.setattr(
        main_module,
        "DifyRetrievalAdapterProvider",
        lambda **kwargs: SimpleNamespace(**kwargs),
    )
    monkeypatch.setattr(
        main_module,
        "DifyAnswerWorkflowProvider",
        lambda **kwargs: SimpleNamespace(**kwargs),
    )

    result = main_module.get_line_webhook_adapter(secret_store)

    assert isinstance(result, RecordingWebhookAdapter)
    messaging_adapter = observed["message_service_kwargs"]["messaging_adapter"]
    assert observed["messaging_secret_store"] is secret_store
    assert observed["webhook_kwargs"]["account_link_success_replier"] is messaging_adapter
    assert observed["webhook_kwargs"]["account_link_initiator"] is runtime.initiator


def test_route_streams_exact_limit_and_returns_bounded_acknowledgement() -> None:
    event_loop_thread = get_ident()
    body = b"x" * (256 * 1024)
    request, receive = request_for(
        [body[:100_000], body[100_000:]],
        headers=(
            ("content-length", str(len(body))),
            ("X-Line-Signature", VALID_SIGNATURE),
        ),
    )
    adapter = RecordingAdapter(
        receipt=LineWebhookReceipt(
            processed_account_links=2,
            ignored_events=7,
            processed_messages=3,
        )
    )

    response = invoke(request, adapter)

    assert response == {"status": "ACCEPTED", "processed_account_links": 2}
    assert receive.calls == 2
    assert len(adapter.calls) == 1
    assert adapter.thread_ids != [event_loop_thread]
    call = adapter.calls[0]
    assert call["raw_body"] == body
    assert isinstance(call["signature"], ParsedLineSignature)
    assert VALID_SIGNATURE not in repr(call["signature"])


def test_provisioning_ack_response_cannot_expose_binding_or_secret_material() -> None:
    request, _receive = request_for([b"{}"])
    adapter = RecordingAdapter(
        receipt=LineWebhookReceipt(
            processed_account_links=0,
            ignored_events=0,
            processed_messages=0,
        )
    )
    response = invoke(request, adapter)
    assert response == {"status": "ACCEPTED", "processed_account_links": 0}
    rendered = str(response)
    assert "secret" not in rendered.lower()
    assert "token" not in rendered.lower()
    assert "destination" not in rendered.lower()


@pytest.mark.parametrize(
    ("chunks", "content_length"),
    [
        ([b"x" * (256 * 1024 + 1)], None),
        ([b"x" * 200_000, b"x" * 62_145], None),
        ([b"{}"], str(256 * 1024 + 1)),
        ([b"x" * (256 * 1024 + 1)], "1"),
    ],
)
def test_route_rejects_declared_or_actual_oversize_before_adapter(
    chunks: Sequence[bytes],
    content_length: str | None,
) -> None:
    headers = [("x-line-signature", VALID_SIGNATURE)]
    if content_length is not None:
        headers.insert(0, ("content-length", content_length))
    request, receive = request_for(chunks, headers=headers)
    adapter = RecordingAdapter()

    with pytest.raises(HTTPException) as exc_info:
        invoke(request, adapter)

    assert exc_info.value.status_code == 413
    assert exc_info.value.detail == {
        "code": "line_webhook_payload_too_large",
        "message": "LINE Webhook 內容超過允許大小。",
    }
    assert adapter.calls == []
    if content_length == str(256 * 1024 + 1):
        assert receive.calls == 0


@pytest.mark.parametrize(
    "headers",
    [
        (),
        (("x-line-signature", VALID_SIGNATURE), ("x-line-signature", VALID_SIGNATURE)),
        (("x-line-signature", "not-base64"),),
    ],
)
def test_route_rejects_missing_duplicate_or_invalid_signature_before_body_read(
    headers: Sequence[tuple[str, str]],
) -> None:
    request, receive = request_for([b'{"secret":"body"}'], headers=headers)
    adapter = RecordingAdapter()

    with pytest.raises(HTTPException) as exc_info:
        invoke(request, adapter)

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail["code"] == "line_webhook_unauthorized"
    assert "secret" not in str(exc_info.value.detail)
    assert receive.calls == 0
    assert adapter.calls == []


@pytest.mark.parametrize(
    ("code", "expected_status", "public_code"),
    [
        (LineWebhookErrorCode.UNAUTHORIZED, 401, "line_webhook_unauthorized"),
        (
            LineWebhookErrorCode.PAYLOAD_TOO_LARGE,
            413,
            "line_webhook_payload_too_large",
        ),
        (
            LineWebhookErrorCode.INVALID_REQUEST,
            400,
            "line_webhook_invalid_request",
        ),
        (LineWebhookErrorCode.UNAVAILABLE, 404, "line_webhook_unavailable"),
        (
            LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE,
            503,
            "line_webhook_temporarily_unavailable",
        ),
    ],
)
def test_route_maps_only_typed_errors_to_fixed_secret_safe_contract(
    code: LineWebhookErrorCode,
    expected_status: int,
    public_code: str,
) -> None:
    request, _receive = request_for([b"{}"])
    adapter = RecordingAdapter(error=LineWebhookAdapterError(code))

    with pytest.raises(HTTPException) as exc_info:
        invoke(request, adapter)

    assert exc_info.value.status_code == expected_status
    assert exc_info.value.detail["code"] == public_code
    assert set(exc_info.value.detail) == {"code", "message"}
    assert any(
        "\u4e00" <= character <= "\u9fff"
        for character in exc_info.value.detail["message"]
    )
    serialized = json.dumps(exc_info.value.detail, ensure_ascii=False)
    for sensitive in (
        VALID_SIGNATURE,
        "channel-secret",
        "nonce",
        "userId",
        "destination",
        "raw exception",
    ):
        assert sensitive not in serialized


def test_route_rejects_ambiguous_content_length() -> None:
    request, _receive = request_for(
        [b"{}"],
        headers=(
            ("content-length", "2"),
            ("content-length", "2"),
            ("x-line-signature", VALID_SIGNATURE),
        ),
    )

    with pytest.raises(HTTPException) as exc_info:
        invoke(request, RecordingAdapter())

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["code"] == "line_webhook_invalid_request"
