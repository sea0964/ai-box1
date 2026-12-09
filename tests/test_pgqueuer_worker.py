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

from app.background_jobs import RuntimeIngestionJobPayload, RuntimeIngestionProcessFailed
from app.pgqueuer_runtime import (
    RUNTIME_INGESTION_ENTRYPOINT,
    RuntimeIngestionJobHandler,
    RuntimeIngestionWorkerError,
    register_runtime_ingestion_entrypoint,
)
from app.runtime_ingestion_service import RuntimeIngestionFailed


def make_payload() -> RuntimeIngestionJobPayload:
    return RuntimeIngestionJobPayload(
        tenant_id=UUID("11111111-1111-4111-8111-111111111111"),
        document_version_id=UUID("22222222-2222-4222-8222-222222222222"),
        runtime_type="DIFY",
        runtime_generation_id="generation-1",
        runtime_dataset_id="dataset-1",
    )


@dataclass
class RecordingProcessor:
    error: Exception | None = None
    calls: list[tuple[RuntimeIngestionJobPayload, bool, int]] = field(
        default_factory=list
    )

    def process(
        self,
        payload: RuntimeIngestionJobPayload,
        *,
        recover_stalled_attempt: bool,
    ) -> None:
        self.calls.append((payload, recover_stalled_attempt, threading.get_ident()))
        if self.error is not None:
            raise self.error


def make_job(*, payload: bytes | None = None, attempts: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        payload=make_payload().to_bytes() if payload is None else payload,
        attempts=attempts,
    )


def test_handler_runs_blocking_processor_off_event_loop_in_recovery_mode() -> None:
    processor = RecordingProcessor()
    caller_thread = threading.get_ident()

    asyncio.run(RuntimeIngestionJobHandler(processor)(make_job()))

    assert processor.calls == [(make_payload(), True, processor.calls[0][2])]
    assert processor.calls[0][2] != caller_thread


@pytest.mark.parametrize(
    "code",
    ["RUNTIME:RATE_LIMITED", "RUNTIME:UNAVAILABLE", "RUNTIME:TIMEOUT"],
)
def test_transient_runtime_failure_requests_bounded_database_retry(code: str) -> None:
    processor = RecordingProcessor(
        error=RuntimeIngestionFailed(code, UUID("33333333-3333-4333-8333-333333333333"))
    )
    handler = RuntimeIngestionJobHandler(
        processor,
        max_attempts=3,
        initial_retry_delay=timedelta(seconds=2),
        maximum_retry_delay=timedelta(seconds=5),
    )

    with pytest.raises(RetryRequested) as exc_info:
        asyncio.run(handler(make_job(attempts=2)))

    assert exc_info.value.delay == timedelta(seconds=5)
    assert exc_info.value.reason == code


def test_transient_failure_becomes_safe_terminal_error_at_attempt_limit() -> None:
    secret = "provider-secret-body"
    processor = RecordingProcessor(
        error=RuntimeIngestionFailed(
            "RUNTIME:UNAVAILABLE",
            UUID("33333333-3333-4333-8333-333333333333"),
        )
    )
    handler = RuntimeIngestionJobHandler(processor, max_attempts=3)

    with pytest.raises(RuntimeIngestionWorkerError) as exc_info:
        asyncio.run(handler(make_job(attempts=3)))

    rendered = "".join(
        traceback.format_exception(
            type(exc_info.value), exc_info.value, exc_info.value.__traceback__
        )
    )
    assert exc_info.value.code == "RUNTIME:UNAVAILABLE"
    assert str(exc_info.value) == "Runtime ingestion worker failed."
    assert secret not in rendered


def test_permanent_and_unexpected_failures_never_expose_original_exception() -> None:
    async def capture(error: Exception) -> RuntimeIngestionWorkerError:
        with pytest.raises(RuntimeIngestionWorkerError) as exc_info:
            await RuntimeIngestionJobHandler(RecordingProcessor(error=error))(
                make_job()
            )
        return exc_info.value

    permanent = asyncio.run(
        capture(
            RuntimeIngestionFailed(
                "ORIGINAL:INTEGRITY",
                UUID("33333333-3333-4333-8333-333333333333"),
            )
        )
    )
    unexpected = asyncio.run(capture(ValueError("provider-secret-body")))

    assert permanent.code == "ORIGINAL:INTEGRITY"
    assert unexpected.code == "WORKER:UNEXPECTED"
    assert "provider-secret-body" not in "".join(
        traceback.format_exception(
            type(unexpected), unexpected, unexpected.__traceback__
        )
    )


def test_preparation_failure_uses_the_same_bounded_terminal_worker_boundary() -> None:
    processor = RecordingProcessor(
        error=RuntimeIngestionProcessFailed("RUNTIME_BINDING:STALE")
    )

    with pytest.raises(RuntimeIngestionWorkerError) as exc_info:
        asyncio.run(RuntimeIngestionJobHandler(processor)(make_job()))

    assert exc_info.value.code == "RUNTIME_BINDING:STALE"
    assert str(exc_info.value) == "Runtime ingestion worker failed."


def test_malformed_payload_is_replaced_with_safe_error_without_echo() -> None:
    malicious = b'{"api_token":"provider-secret-body"}'

    with pytest.raises(RuntimeIngestionWorkerError) as exc_info:
        asyncio.run(
            RuntimeIngestionJobHandler(RecordingProcessor())(
                make_job(payload=malicious)
            )
        )

    rendered = "".join(
        traceback.format_exception(
            type(exc_info.value), exc_info.value, exc_info.value.__traceback__
        )
    )
    assert exc_info.value.code == "WORKER:INVALID_PAYLOAD"
    assert "provider-secret-body" not in rendered


def test_registration_uses_stable_entrypoint_concurrency_one_and_terminal_hold(
) -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    class FakePgQueuer:
        def entrypoint(self, name: str, **options: object):
            calls.append((name, options))

            def decorate(function):
                return function

            return decorate

    registered = register_runtime_ingestion_entrypoint(
        FakePgQueuer(),
        RuntimeIngestionJobHandler(RecordingProcessor()),
    )

    assert callable(registered)
    assert calls == [
        (
            RUNTIME_INGESTION_ENTRYPOINT,
            {"concurrency_limit": 1, "on_failure": "hold"},
        )
    ]
