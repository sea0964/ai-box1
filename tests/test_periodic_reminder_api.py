"""Plan-Item: V1-SCHEDULER. ASGI/service-spy layer, NOT a real DB test."""
from datetime import datetime, timedelta, timezone
import inspect
import json
import os
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
import pytest
from pydantic import ValidationError

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")

from app import main
from app import reminder_service
from test_line_account_link_edge import _run_asgi

BASE = "/api/v1/reminders"


@pytest.fixture
def boundary(monkeypatch):
    tenant, member, reminder = uuid4(), uuid4(), uuid4()
    calls, effects = [], []
    due = datetime(2099, 11, 1, 1, 30, tzinfo=timezone.utc)
    record = SimpleNamespace(reminder_id=reminder, reminder_text="核對保固文件",
        timezone="Asia/Taipei", scheduled_for=due, status="SCHEDULED",
        created_at=due, updated_at=due, mode="DAILY", local_time="09:30",
        weekday=None, monthday=None, cron_expression=None, next_run_at=due, enabled=True)
    context = SimpleNamespace(tenant=SimpleNamespace(tenant_id=tenant),
        membership=SimpleNamespace(membership_id=member))

    class DB:
        commits = 0
        rollbacks = 0
        fail_commit = False

        def commit(self):
            self.commits += 1
            if self.fail_commit:
                raise RuntimeError("COMMIT_TEST_FAILURE")

        def rollback(self):
            self.rollbacks += 1

    db = DB()
    dispatcher = object()

    class Service:
        failure = None

        @staticmethod
        def admission(name, args):
            calls.append((name, args))
            assert args[:3] == (db, tenant, member)
            if Service.failure:
                raise Service.failure
            effects.append(name)

        @staticmethod
        def create(*args):
            Service.admission("once", args)
            record.mode = "ONCE"
            record.timezone = args[3].timezone
            return record

        @staticmethod
        def create_recurring(*args):
            Service.admission("recurring", args)
            request = args[3]
            for field in ("mode", "timezone", "local_time", "weekday", "monthday", "cron_expression"):
                setattr(record, field, getattr(request, field))
            return record

        @staticmethod
        def set_enabled(*args):
            Service.admission("enabled", args)
            assert args[3] == reminder
            record.enabled = args[4]
            record.next_run_at = due if record.enabled else None
            return record

        @staticmethod
        def list(*args):
            calls.append(("list", args))
            return [record]

    monkeypatch.setattr(main, "ReminderService", Service)
    previous = dict(main.app.dependency_overrides)
    main.app.dependency_overrides.update({main.resolve_identity_context: lambda: context,
        main.get_db: lambda: db, main.get_background_job_dispatcher: lambda: dispatcher})

    def request(method="POST", path=BASE, payload=None):
        messages = _run_asgi(main.app, path=path, method=method,
            headers=[(b"content-type", b"application/json")],
            body_chunks=(json.dumps(payload).encode(),) if payload is not None else ())
        status = next(m["status"] for m in messages if m["type"] == "http.response.start")
        body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        return status, json.loads(body) if body else None

    yield SimpleNamespace(request=request, calls=calls, effects=effects, db=db,
        service=Service, record=record, context=context, dispatcher=dispatcher,
        enabled_path=f"{BASE}/{reminder}/enabled", due=due)
    main.app.dependency_overrides.clear()
    main.app.dependency_overrides.update(previous)


@pytest.mark.parametrize("explicit", [False, True])
def test_legacy_and_explicit_once_reuse_existing_create(boundary, explicit):
    payload = dict(reminder_text="核對保固文件", timezone="America/Los_Angeles",
        scheduled_for="2099-11-01T09:30:00-07:00")
    if explicit:
        payload["mode"] = "ONCE"
    status, body = boundary.request(payload=payload)
    assert status == 201
    assert [name for name, _ in boundary.calls] == ["once"]
    assert boundary.calls[0][1][3].model_dump().keys() == {"reminder_text", "timezone", "scheduled_for"}
    assert boundary.calls[0][1][4] is boundary.dispatcher
    assert body["mode"] == "ONCE" and body["timezone"] == payload["timezone"]
    assert boundary.db.commits == 1 and boundary.db.rollbacks == 0


RULES = [("DAILY", {"local_time": "09:30"}),
    ("WEEKLY", {"local_time": "09:30", "weekday": 0}),
    ("MONTHLY", {"local_time": "09:30", "monthday": 31}),
    ("CRON", {"cron_expression": "30 9 * * MON"})]


@pytest.mark.parametrize("explicit", [False, True])
def test_once_expiring_between_http_validation_and_route_is_422_without_mutation(boundary, monkeypatch, explicit):
    class CrossingClock(datetime):
        reads = 0

        @classmethod
        def now(cls, tz=None):
            cls.reads += 1
            return boundary.due + timedelta(seconds=-1 if cls.reads == 1 else 1)

    monkeypatch.setattr(reminder_service, "datetime", CrossingClock)
    payload = dict(reminder_text="核對保固文件", scheduled_for=boundary.due.isoformat())
    if explicit:
        payload["mode"] = "ONCE"
    status, body = boundary.request(payload=payload)
    assert status == 422
    assert body["detail"] == "提醒輸入已失效，請重新確認時間與設定"
    assert CrossingClock.reads == 2  # HTTP admission passed; legacy route conversion expired.
    assert boundary.calls == [] and boundary.effects == []
    assert boundary.db.commits == 0 and boundary.db.rollbacks == 1


@pytest.mark.parametrize("scheduled_for", ["2020-01-01T00:00:00Z", "2099-01-01T00:00:00"])
def test_ordinary_invalid_once_stays_http_validation_rejection(boundary, scheduled_for):
    status, body = boundary.request(payload=dict(reminder_text="測試", scheduled_for=scheduled_for))
    assert status == 422 and isinstance(body["detail"], list)
    assert boundary.calls == [] and boundary.effects == []
    assert boundary.db.commits == boundary.db.rollbacks == 0


@pytest.mark.parametrize("validation_error", [False, True])
def test_unknown_once_service_failure_is_not_converted_to_422(boundary, validation_error):
    failure = ValidationError.from_exception_data("service", [{"type": "value_error",
        "loc": ("unexpected",), "input": None, "ctx": {"error": ValueError("SERVICE_TEST_FAILURE")}}]) if validation_error else RuntimeError("SERVICE_TEST_FAILURE")
    boundary.service.failure = failure
    with pytest.raises(type(failure), match="SERVICE_TEST_FAILURE"):
        boundary.request(payload=dict(reminder_text="測試", scheduled_for=boundary.due.isoformat()))
    assert [name for name, _ in boundary.calls] == ["once"]
    assert boundary.effects == []
    assert boundary.db.commits == 0 and boundary.db.rollbacks == 1


@pytest.mark.parametrize("mode,fields", RULES)
def test_four_modes_call_existing_recurring_and_project_fields(boundary, mode, fields):
    status, body = boundary.request(payload=dict(reminder_text="核對保固文件", mode=mode, **fields))
    assert status == 201
    assert [name for name, _ in boundary.calls] == ["recurring"]
    assert boundary.calls[0][1][4] is boundary.dispatcher
    assert body["mode"] == mode and body["timezone"] == "Asia/Taipei"
    assert body["next_run_at"] == "2099-11-01T01:30:00Z" and body["enabled"] is True
    assert all(body[field] == value for field, value in fields.items())
    assert boundary.db.commits == 1 and boundary.db.rollbacks == 0


INVALID_RULES = [
    {"mode": "YEARLY"}, {"mode": "DAILY"},
    {"mode": "DAILY", "local_time": "09:30", "weekday": None},
    {"mode": "WEEKLY", "local_time": "09:30"},
    {"mode": "WEEKLY", "local_time": "09:30", "weekday": True},
    {"mode": "WEEKLY", "local_time": "09:30", "weekday": "1"},
    {"mode": "WEEKLY", "local_time": "09:30", "weekday": 7},
    {"mode": "MONTHLY", "local_time": "09:30", "monthday": None},
    {"mode": "MONTHLY", "local_time": "09:30", "monthday": 0},
    {"mode": "CRON"}, {"mode": "CRON", "cron_expression": "0 9 * * *", "local_time": None},
    {"mode": "DAILY", "local_time": "09:30", "scheduled_for": "2099-11-01T01:30:00Z"},
    {"mode": "DAILY", "local_time": "09:30", "tenant_id": str(uuid4())},
    {"mode": "DAILY", "local_time": "09:30", "enabled": False},
]


@pytest.mark.parametrize("fields", INVALID_RULES)
def test_closed_rule_shape_rejects_without_service_mutation(boundary, fields):
    status, _ = boundary.request(payload={"reminder_text": "測試", **fields})
    assert status == 422
    assert boundary.calls == [] and boundary.effects == []
    assert boundary.db.commits == boundary.db.rollbacks == 0


@pytest.mark.parametrize("enabled", [False, True])
def test_enabled_routes_to_owned_service_and_projects_server_result(boundary, enabled):
    status, body = boundary.request(path=boundary.enabled_path, payload={"enabled": enabled})
    assert status == 200
    assert [name for name, _ in boundary.calls] == ["enabled"]
    assert boundary.calls[0][1][4] is enabled and boundary.calls[0][1][5] is boundary.dispatcher
    assert body["enabled"] is enabled
    assert body["next_run_at"] == ("2099-11-01T01:30:00Z" if enabled else None)
    assert boundary.db.commits == 1 and boundary.db.rollbacks == 0


@pytest.mark.parametrize("payload", [{}, {"enabled": 1}, {"enabled": "false"},
    {"enabled": None}, {"enabled": True, "tenant_id": str(uuid4())}])
def test_enabled_body_is_strict_and_closed(boundary, payload):
    status, _ = boundary.request(path=boundary.enabled_path, payload=payload)
    assert status == 422
    assert boundary.calls == [] and boundary.effects == []
    assert boundary.db.commits == boundary.db.rollbacks == 0


@pytest.mark.parametrize("code", [403, 404, 409])
def test_service_owner_missing_once_conflicts_rollback_without_success(boundary, code):
    boundary.service.failure = HTTPException(code, "拒絕測試")
    status, _ = boundary.request(path=boundary.enabled_path, payload={"enabled": False})
    assert status == code
    assert boundary.effects == [] and boundary.db.commits == 0 and boundary.db.rollbacks == 1


def test_unauthenticated_request_never_calls_service(boundary):
    def reject():
        raise HTTPException(401, "未登入")
    main.app.dependency_overrides[main.resolve_identity_context] = reject
    status, _ = boundary.request(path=boundary.enabled_path, payload={"enabled": True})
    assert status == 401
    assert boundary.calls == [] and boundary.effects == [] and boundary.db.commits == 0


@pytest.mark.parametrize("operation", ["create", "enabled"])
def test_commit_failure_rolls_back_and_never_returns_success(boundary, operation):
    boundary.db.fail_commit = True
    kwargs = {"path": boundary.enabled_path, "payload": {"enabled": False}} if operation == "enabled" else {
        "payload": dict(reminder_text="測試", mode="DAILY", local_time="09:30")}
    with pytest.raises(RuntimeError, match="COMMIT_TEST_FAILURE"):
        boundary.request(**kwargs)
    assert boundary.db.commits == 1 and boundary.db.rollbacks == 1


def test_collection_projects_server_periodic_state(boundary):
    status, body = boundary.request(method="GET")
    assert status == 200
    assert body[0]["mode"] == "DAILY" and body[0]["next_run_at"] == "2099-11-01T01:30:00Z"
    assert boundary.db.commits == boundary.db.rollbacks == 0


def test_route_never_reimplements_recurrence_or_queue():
    for name in ("create_reminder", "set_reminder_enabled"):
        source = inspect.getsource(getattr(main, name))
        assert "ReminderService." in source
        for forbidden in ("next_occurrence", "ScheduleRecurrence", "enqueue_reminder", "ReminderRun(", "db.add("):
            assert forbidden not in source
