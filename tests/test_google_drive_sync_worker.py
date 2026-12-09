from __future__ import annotations

import asyncio
import threading
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.background_jobs import GoogleDriveSyncJobPayload
from app.google_drive_sync_service import GoogleDriveSyncErrorCode, GoogleDriveSyncFailed
from app.google_drive_sync_worker import (
    BoundGoogleDriveSyncJobProcessor,
    GoogleDriveSyncJobHandler,
    GoogleDriveSyncPreparationFailed,
    GoogleDriveSyncWorkerError,
    register_google_drive_sync_entrypoint,
)
from app.pgqueuer_runtime import GOOGLE_DRIVE_SYNC_ENTRYPOINT


def payload() -> GoogleDriveSyncJobPayload:
    return GoogleDriveSyncJobPayload(
        tenant_id=UUID("11111111-1111-4111-8111-111111111111"),
        source_id=UUID("22222222-2222-4222-8222-222222222222"),
        selected_folder_id="demo-folder-1",
        actor_membership_id=UUID("33333333-3333-4333-8333-333333333333"),
        observed_sync_generation=4,
    )


@dataclass
class RecordingProcessor:
    error: Exception | None = None
    calls: list[tuple[GoogleDriveSyncJobPayload, int]] = field(default_factory=list)

    def process(self, value: GoogleDriveSyncJobPayload) -> None:
        self.calls.append((value, threading.get_ident()))
        if self.error is not None:
            raise self.error


def job(*, raw: bytes | None = None) -> SimpleNamespace:
    return SimpleNamespace(payload=payload().to_bytes() if raw is None else raw, attempts=0)


def test_handler_runs_one_blocking_sync_off_event_loop() -> None:
    processor = RecordingProcessor()
    caller = threading.get_ident()

    asyncio.run(GoogleDriveSyncJobHandler(processor)(job()))

    assert processor.calls[0][0] == payload()
    assert processor.calls[0][1] != caller


def test_handler_does_not_retry_known_or_unexpected_failures_and_redacts_details() -> None:
    for error, expected in (
        (GoogleDriveSyncFailed(GoogleDriveSyncErrorCode.PROVIDER_UNAVAILABLE), "GOOGLE_DRIVE:PROVIDER_UNAVAILABLE"),
        (ValueError("oauth-secret-sentinel"), "WORKER:UNEXPECTED"),
    ):
        with pytest.raises(GoogleDriveSyncWorkerError) as exc_info:
            asyncio.run(GoogleDriveSyncJobHandler(RecordingProcessor(error=error))(job()))
        rendered = "".join(
            traceback.format_exception(
                type(exc_info.value), exc_info.value, exc_info.value.__traceback__
            )
        )
        assert exc_info.value.code == expected
        assert "oauth-secret-sentinel" not in rendered


def test_invalid_payload_is_safe_and_entrypoint_is_single_concurrency_hold() -> None:
    with pytest.raises(GoogleDriveSyncWorkerError) as exc_info:
        asyncio.run(GoogleDriveSyncJobHandler(RecordingProcessor())(job(raw=b'{"token":"x"}')))
    assert exc_info.value.code == "WORKER:INVALID_PAYLOAD"

    calls: list[tuple[str, dict[str, object]]] = []

    class FakePgQueuer:
        def entrypoint(self, name: str, **options: object):
            calls.append((name, options))

            def decorate(function):
                return function

            return decorate

    registered = register_google_drive_sync_entrypoint(
        FakePgQueuer(), GoogleDriveSyncJobHandler(RecordingProcessor())
    )
    assert callable(registered)
    assert calls == [
        (GOOGLE_DRIVE_SYNC_ENTRYPOINT, {"concurrency_limit": 1, "on_failure": "hold"})
    ]


class FakeScalarRows:
    def __init__(self, values: list[object]) -> None:
        self.values = values

    def all(self) -> list[object]:
        return self.values


class FakeSession:
    def __init__(
        self,
        *,
        generation: int = 4,
        admin: bool = True,
        cursor: str | None = "cursor-4",
    ) -> None:
        self.source = SimpleNamespace(source_id=payload().source_id)
        self.state = SimpleNamespace(
            scope_kind="GOOGLE_DRIVE_FOLDER",
            scope_ref="demo-folder-1",
            sync_generation=generation,
            change_cursor=cursor,
        )
        self.scalar_values = [
            self.state,
            SimpleNamespace(membership_id=payload().actor_membership_id),
            payload().actor_membership_id if admin else None,
        ]

    def scalars(self, _statement: object) -> FakeScalarRows:
        return FakeScalarRows([self.source])

    def scalar(self, _statement: object) -> object:
        return self.scalar_values.pop(0)


class FakeSessionFactory:
    def __init__(self, session: FakeSession) -> None:
        self.session = session

    def __call__(self):
        session = self.session

        class Context:
            def __enter__(self):
                return session

            def __exit__(self, *_args: object) -> None:
                return None

        return Context()


def bound_processor(
    session: FakeSession,
    sync_calls: list[dict[str, object]],
    refresh_calls: list[dict[str, object]],
) -> BoundGoogleDriveSyncJobProcessor:
    return BoundGoogleDriveSyncJobProcessor(
        session_factory=FakeSessionFactory(session),
        normalizer=SimpleNamespace(),
        secret_store=SimpleNamespace(),
        dify_base_url="http://api:5001",
        scratch_directory=Path("/tmp"),
        max_file_bytes=52_428_800,
        configured_deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        app_version="0.1.0",
        source_commit_sha="a" * 40,
        runtime_adapter_factory=lambda *_args: "runtime-adapter",
        sync_operation=lambda _db, **kwargs: sync_calls.append(kwargs),
        refresh_operation=lambda _db, **kwargs: refresh_calls.append(kwargs),
    )


def test_bound_processor_with_cursor_invokes_selected_folder_refresh() -> None:
    sync_calls: list[dict[str, object]] = []
    refresh_calls: list[dict[str, object]] = []
    bound_processor(FakeSession(), sync_calls, refresh_calls).process(payload())

    assert sync_calls == []
    assert len(refresh_calls) == 1
    assert refresh_calls[0]["tenant_id"] == payload().tenant_id
    assert refresh_calls[0]["source_id"] == payload().source_id
    assert refresh_calls[0]["selected_folder_id"] == payload().selected_folder_id
    assert refresh_calls[0]["actor_membership_id"] == payload().actor_membership_id
    assert refresh_calls[0]["runtime_adapter"] == "runtime-adapter"
    assert refresh_calls[0]["cleanup_dispatcher"].__class__.__name__ == (
        "PgQueuerBackgroundJobDispatcher"
    )


def test_bound_processor_without_cursor_invokes_existing_sync_once() -> None:
    sync_calls: list[dict[str, object]] = []
    refresh_calls: list[dict[str, object]] = []
    bound_processor(FakeSession(cursor=None), sync_calls, refresh_calls).process(payload())

    assert len(sync_calls) == 1
    assert refresh_calls == []
    assert "cleanup_dispatcher" not in sync_calls[0]


@pytest.mark.parametrize(
    ("session", "code"),
    [
        (FakeSession(generation=5), "GOOGLE_DRIVE:STALE_REQUEST"),
        (FakeSession(admin=False), "GOOGLE_DRIVE:ACTOR_UNAUTHORIZED"),
    ],
)
def test_bound_processor_fails_closed_before_sync_when_authority_changed(
    session: FakeSession,
    code: str,
) -> None:
    sync_calls: list[dict[str, object]] = []
    refresh_calls: list[dict[str, object]] = []
    with pytest.raises(GoogleDriveSyncPreparationFailed) as exc_info:
        bound_processor(session, sync_calls, refresh_calls).process(payload())
    assert exc_info.value.code == code
    assert sync_calls == []
    assert refresh_calls == []
