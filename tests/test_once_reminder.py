from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
from uuid import uuid4

import pytest


def test_reminder_service_exists():
    assert find_spec("app.reminder_service") is not None, "一次性 Reminder 服務尚未實作"


def test_input_contract():
    from app.reminder_service import ReminderCreate
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    assert ReminderCreate(reminder_text="提醒", scheduled_for=future).timezone == "Asia/Taipei"
    for values in ({"scheduled_for": future.replace(tzinfo=None)},
                   {"scheduled_for": future - timedelta(days=1)},
                   {"scheduled_for": future, "timezone": "INVALID"},
                   {"scheduled_for": future, "reminder_text": " "},
                   {"scheduled_for": future, "reminder_text": "x" * 2001}):
        with pytest.raises(ValueError):
            ReminderCreate(**({"reminder_text": "提醒"} | values))


def test_queue_payload_ids_only():
    from app.reminder_service import ReminderPayload
    payload = ReminderPayload(uuid4(), uuid4(), uuid4())
    assert ReminderPayload.from_bytes(payload.to_bytes()) == payload
    assert set(__import__("json").loads(payload.to_bytes())) == {"schema_version", "tenant_id", "reminder_id", "run_id"}


def test_create_expiring_while_owner_lock_waits_returns_safe_422(monkeypatch):
    from fastapi import HTTPException
    from app import reminder_service as service
    request = service.ReminderCreate(reminder_text="PRIVATE INPUT", scheduled_for=datetime.now(timezone.utc) + timedelta(seconds=1))
    class AdmissionClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return request.scheduled_for + timedelta(seconds=1)
    def owner_wait(*args):
        monkeypatch.setattr(service, "datetime", AdmissionClock)
    monkeypatch.setattr(service, "require_owner", owner_wait)
    class NoWrites:
        def add(self, value): raise AssertionError("expired admission wrote Product state")
        def enqueue_reminder(self, *args, **kwargs): raise AssertionError("expired admission enqueued")
    with pytest.raises(HTTPException) as caught:
        service.ReminderService.create(NoWrites(), uuid4(), uuid4(), request, NoWrites())
    assert caught.value.status_code == 422
    assert "PRIVATE" not in str(caught.value.detail)


@pytest.mark.parametrize("failure", ["recover", "register", "close"])
def test_worker_reminder_resources_released_on_error(monkeypatch, failure):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app import runtime_ingestion_worker as worker
    disposed = []
    connection = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("close failed") if failure == "close" else None))
    monkeypatch.setattr(worker, "get_runtime_ingestion_worker_settings", lambda: SimpleNamespace(database_url=SimpleNamespace(render_as_string=lambda **kw: "postgresql+psycopg://test")))
    monkeypatch.setattr(worker, "build_runtime_ingestion_processor", lambda settings: object())
    monkeypatch.setattr(worker, "build_google_drive_sync_processor", lambda settings: object())
    monkeypatch.setattr(worker.psycopg.AsyncConnection, "connect", AsyncMock(return_value=connection))
    class Driver:
        def __init__(self, connection): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
    monkeypatch.setattr(worker, "PsycopgDriver", Driver)
    monkeypatch.setattr(worker, "Queries", lambda **kw: object())
    monkeypatch.setattr(worker, "PgQueuer", lambda *args, **kw: object())
    monkeypatch.setattr(worker, "register_runtime_ingestion_entrypoint", lambda *args: None)
    monkeypatch.setattr(worker, "register_google_drive_sync_entrypoint", lambda *args: None)
    engine = SimpleNamespace(dispose=lambda: disposed.append(True))
    monkeypatch.setattr(worker, "create_engine", lambda *args, **kw: engine)
    monkeypatch.setattr(worker, "sessionmaker", lambda **kw: object())
    monkeypatch.setattr(worker, "build_reminder_delivery_processor", lambda factory: object())
    recovered = []
    def recover(*args, **kwargs):
        recovered.append(True)
        if failure == "recover": raise RuntimeError("recover failed")
    monkeypatch.setattr(worker, "recover_pending_reminder_deliveries", recover)
    def register(*args):
        if failure == "register": raise RuntimeError("register failed")
    monkeypatch.setattr(worker, "register_reminder_push_entrypoint", register)
    async def invoke():
        with pytest.raises(RuntimeError, match=failure):
            async with worker.worker_factory(): pass
    asyncio.run(invoke())
    assert connection.close.await_count == 1
    assert disposed == [True]
    assert recovered == [True]
