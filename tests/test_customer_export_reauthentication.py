"""PM79 real ASGI route with isolated artifact/DB boundaries; not live/PG proof."""
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.models import ComplianceEvidenceRecord, Event
from test_export_usage_api import (
    RecordingDB, RecordingService, _call_http, _dependency_overrides,
    artifact, context, main_module, settings,
)

PATH = "/api/v1/admin/exports/customer-data"
STAMP = datetime(2028, 3, 1, tzinfo=timezone.utc)
AUTH = int(STAMP.timestamp()) + 1


class IntentDB(RecordingDB):
    def __init__(self, intent=None, consumed=None, **kwargs):
        super().__init__(**kwargs)
        self.results = iter([intent, consumed])
        self.queries = []

    def scalar(self, statement):
        self.queries.append(statement)
        return next(self.results)


def identity(auth_time=AUTH, issued_at=AUTH):
    result = context(roles=["TENANT_ADMIN"])
    result.external_identity = SimpleNamespace(auth_time=auth_time, issued_at=issued_at)
    return result


def intent_for(who):
    return Event(
        event_id=uuid4(), occurred_at=STAMP, tenant_id=who.tenant.tenant_id,
        actor_id=who.user.user_id, actor_type="USER",
        event_type="customer_data_export.denied", source="gateway.customer_data_export",
        payload={"operation": "customer_data_export", "result": "DENIED",
                 "safe_reason_code": "REAUTHENTICATION_REQUIRED"},
    )


def request(monkeypatch, who, db, intent=None):
    monkeypatch.setattr(main_module, "get_settings", settings)
    service = RecordingService(artifact=artifact())
    headers = [] if intent is None else [(b"x-aibox-reauth-intent", str(intent).encode())]
    result = _call_http(path=PATH, headers=headers, overrides=_dependency_overrides(
        identity=who, db=db, service=service, route="export",
    ))
    return result, service


def test_missing_intent_challenges_without_reading_customer_data(monkeypatch):
    who, db = identity(None, None), IntentDB()
    (status, headers, body), service = request(monkeypatch, who, db)
    assert status == 403
    assert b"CUSTOMER_DATA_EXPORT_REAUTH_REQUIRED" in body
    new_intent = UUID(dict(headers)[b"x-aibox-reauth-intent"].decode())
    assert service.calls == []
    assert db.queries == []
    assert db.commits == 1
    assert len(db.added) == 1
    event = db.added[0]
    assert event.event_id == new_intent
    assert event.trace_id is not None
    assert UUID(event.trace_id) == new_intent
    assert dict(headers)[b"x-trace-id"].decode() == event.trace_id
    assert event.tenant_id == who.tenant.tenant_id
    assert event.actor_id == who.user.user_id
    assert event.payload == {"operation": "customer_data_export", "result": "DENIED",
                             "safe_reason_code": "REAUTHENTICATION_REQUIRED"}
    assert b"content-disposition" not in dict(headers)


@pytest.mark.parametrize("auth_time,iat", [
    (None, AUTH), (True, AUTH), (str(AUTH), AUTH), (-1, AUTH),
    (AUTH, None), (AUTH, True), (AUTH, str(AUTH)), (AUTH, -1),
    (AUTH + 1, AUTH), (AUTH - 1, AUTH),
])
def test_invalid_or_not_newer_proof_never_generates(monkeypatch, auth_time, iat):
    who = identity(auth_time, iat)
    intent = intent_for(who)
    db = IntentDB(intent)
    (status, headers, _), service = request(monkeypatch, who, db, intent.event_id)
    assert status == 403
    assert service.calls == []
    assert b"content-disposition" not in dict(headers)
    assert all(not isinstance(row, ComplianceEvidenceRecord) for row in db.added)


@pytest.mark.parametrize("field", ["tenant_id", "actor_id", "event_type", "payload"])
def test_foreign_or_wrong_operation_intent_is_rejected(monkeypatch, field):
    who = identity()
    intent = intent_for(who)
    setattr(intent, field, {} if field == "payload" else (
        "usage_evidence.denied" if field == "event_type" else uuid4()
    ))
    db = IntentDB(intent)
    (status, _, _), service = request(monkeypatch, who, db, intent.event_id)
    assert status == 403
    assert service.calls == []


def test_microsecond_ordering_fails_closed(monkeypatch):
    who = identity(AUTH - 1, AUTH)
    intent = intent_for(who)
    intent.occurred_at = STAMP.replace(microsecond=1)
    (status, _, _), service = request(monkeypatch, who, IntentDB(intent), intent.event_id)
    assert status == 403
    assert service.calls == []


@pytest.mark.parametrize("value", ["not-a-uuid", str(uuid4())])
def test_malformed_or_missing_intent_has_uniform_safe_response(monkeypatch, value):
    (status, _, body), service = request(monkeypatch, identity(), IntentDB(), value)
    assert status == 403
    assert b"CUSTOMER_DATA_EXPORT_REAUTH_REQUIRED" in body
    assert service.calls == []


def test_success_records_exact_consumption_and_locks_intent(monkeypatch):
    who = identity()
    intent = intent_for(who)
    db = IntentDB(intent)
    (status, headers, _), service = request(monkeypatch, who, db, intent.event_id)
    assert status == 200
    assert b"content-disposition" in dict(headers)
    assert len(service.calls) == 1
    assert len(db.queries) == 2
    assert db.queries[0]._for_update_arg is not None
    events = [row for row in db.added if isinstance(row, Event)]
    assert len(events) == 1
    assert events[0].event_type == "customer_data_export.generated"
    assert events[0].payload["reauth_intent_id"] == str(intent.event_id)
    assert events[0].trace_id == str(intent.event_id)
    assert dict(headers)[b"x-trace-id"].decode() == events[0].trace_id
    assert len([row for row in db.added if isinstance(row, ComplianceEvidenceRecord)]) == 1
    assert db.commits == 1


def test_generation_failure_retains_validated_intent_trace(monkeypatch):
    who = identity()
    intent = intent_for(who)
    db = IntentDB(intent)
    monkeypatch.setattr(main_module, "get_settings", settings)
    class FailingService:
        def generate(self, **kwargs):
            raise RuntimeError("private provider details")
    service = FailingService()
    status, headers, body = _call_http(
        path=PATH, headers=[(b"x-aibox-reauth-intent", str(intent.event_id).encode())],
        overrides=_dependency_overrides(identity=who, db=db, service=service, route="export"),
    )
    assert status == 503
    event = next(row for row in db.added if isinstance(row, Event))
    assert event.event_type == "customer_data_export.failed"
    assert event.trace_id == str(intent.event_id)
    assert dict(headers)[b"x-trace-id"].decode() == event.trace_id
    assert b"private provider details" not in body


def test_consumed_intent_does_not_generate_again(monkeypatch):
    who = identity()
    intent = intent_for(who)
    (status, _, _), service = request(monkeypatch, who, IntentDB(intent, uuid4()), intent.event_id)
    assert status == 403
    assert service.calls == []


def test_failed_challenge_commit_never_grants_intent(monkeypatch):
    db = IntentDB(fail_commit=True)
    (status, headers, _), service = request(monkeypatch, identity(), db)
    assert status == 503
    assert b"x-aibox-reauth-intent" not in dict(headers)
    assert service.calls == []
    assert db.rollbacks == 1
