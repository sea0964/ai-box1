from __future__ import annotations

import asyncio
import threading
import traceback
from dataclasses import dataclass, field
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from pgqueuer.errors import RetryRequested

from app.background_jobs import DocumentCleanupJobPayload, DocumentCleanupProcessFailed
from app.document_cleanup_worker import (
    DOCUMENT_CLEANUP_ENTRYPOINT,
    DocumentCleanupJobHandler,
    DocumentCleanupWorkerError,
    register_document_cleanup_entrypoint,
)


TENANT_ID = UUID("11111111-1111-4111-8111-111111111111")
DOCUMENT_ID = UUID("33333333-3333-4333-8333-333333333333")


def make_payload() -> DocumentCleanupJobPayload:
    return DocumentCleanupJobPayload(
        tenant_id=TENANT_ID,
        document_id=DOCUMENT_ID,
    )


def make_job(*, payload: bytes | None = None, attempts: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        payload=make_payload().to_bytes() if payload is None else payload,
        attempts=attempts,
    )


@dataclass
class RecordingProcessor:
    error: Exception | None = None
    calls: list[tuple[DocumentCleanupJobPayload, int]] = field(default_factory=list)
    terminal_failures: list[tuple[DocumentCleanupJobPayload, str]] = field(
        default_factory=list
    )

    def process(self, payload: DocumentCleanupJobPayload) -> None:
        self.calls.append((payload, threading.get_ident()))
        if self.error is not None:
            raise self.error

    def record_terminal_failure(
        self,
        payload: DocumentCleanupJobPayload,
        code: str,
    ) -> None:
        self.terminal_failures.append((payload, code))


def test_handler_runs_blocking_cleanup_off_event_loop() -> None:
    processor = RecordingProcessor()
    caller_thread = threading.get_ident()

    asyncio.run(DocumentCleanupJobHandler(processor)(make_job()))

    assert processor.calls == [(make_payload(), processor.calls[0][1])]
    assert processor.calls[0][1] != caller_thread
    assert processor.terminal_failures == []


@pytest.mark.parametrize(
    "code",
    [
        "CLEANUP:INGESTION_IN_PROGRESS",
        "DATABASE:UNAVAILABLE",
        "ORIGINAL:UNAVAILABLE",
        "RUNTIME:RATE_LIMITED",
        "RUNTIME:UNAVAILABLE",
        "RUNTIME:TIMEOUT",
        "RUNTIME:AMBIGUOUS_WRITE",
        "RUNTIME_BINDING:CREDENTIAL_UNAVAILABLE",
    ],
)
def test_transient_cleanup_failure_requests_bounded_retry_without_failure_event(
    code: str,
) -> None:
    processor = RecordingProcessor(error=DocumentCleanupProcessFailed(code))
    handler = DocumentCleanupJobHandler(
        processor,
        max_attempts=8,
        initial_retry_delay=timedelta(seconds=2),
        maximum_retry_delay=timedelta(seconds=10),
    )

    with pytest.raises(RetryRequested) as exc_info:
        asyncio.run(handler(make_job(attempts=7)))

    assert exc_info.value.delay == timedelta(seconds=10)
    assert exc_info.value.reason == code
    assert processor.terminal_failures == []


def test_attempt_limit_records_bounded_failure_then_holds_safe_error() -> None:
    processor = RecordingProcessor(
        error=DocumentCleanupProcessFailed("RUNTIME:UNAVAILABLE")
    )

    with pytest.raises(DocumentCleanupWorkerError) as exc_info:
        asyncio.run(DocumentCleanupJobHandler(processor, max_attempts=8)(make_job(attempts=8)))

    assert processor.terminal_failures == [(make_payload(), "RUNTIME:UNAVAILABLE")]
    assert exc_info.value.code == "RUNTIME:UNAVAILABLE"
    assert str(exc_info.value) == "Document cleanup worker failed."


def test_permanent_and_unexpected_failures_are_bounded_and_recorded() -> None:
    permanent = RecordingProcessor(
        error=DocumentCleanupProcessFailed("RUNTIME:INVALID_RESPONSE")
    )
    unexpected = RecordingProcessor(error=ValueError("provider token=secret"))

    with pytest.raises(DocumentCleanupWorkerError) as permanent_error:
        asyncio.run(DocumentCleanupJobHandler(permanent)(make_job()))
    with pytest.raises(DocumentCleanupWorkerError) as unexpected_error:
        asyncio.run(DocumentCleanupJobHandler(unexpected)(make_job()))

    assert permanent.terminal_failures == [
        (make_payload(), "RUNTIME:INVALID_RESPONSE")
    ]
    assert unexpected.terminal_failures == [(make_payload(), "WORKER:UNEXPECTED")]
    rendered = "".join(
        traceback.format_exception(
            type(unexpected_error.value),
            unexpected_error.value,
            unexpected_error.value.__traceback__,
        )
    )
    assert "provider token=secret" not in rendered


def test_malformed_payload_is_replaced_without_echo_or_failure_event() -> None:
    processor = RecordingProcessor()
    malicious = b'{"api_token":"provider-secret"}'

    with pytest.raises(DocumentCleanupWorkerError) as exc_info:
        asyncio.run(DocumentCleanupJobHandler(processor)(make_job(payload=malicious)))

    assert exc_info.value.code == "WORKER:INVALID_PAYLOAD"
    assert "provider-secret" not in str(exc_info.value)
    assert processor.calls == []
    assert processor.terminal_failures == []


def test_registration_uses_dedicated_entrypoint_concurrency_one_and_hold() -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    class FakePgQueuer:
        def entrypoint(self, name: str, **options: object):
            calls.append((name, options))

            def decorate(function):
                return function

            return decorate

    registered = register_document_cleanup_entrypoint(
        FakePgQueuer(),
        DocumentCleanupJobHandler(RecordingProcessor()),
    )

    assert callable(registered)
    assert calls == [
        (
            DOCUMENT_CLEANUP_ENTRYPOINT,
            {"concurrency_limit": 1, "on_failure": "hold"},
        )
    ]
