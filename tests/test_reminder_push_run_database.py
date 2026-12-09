"""Run-scoped Reminder LINE Push facts against the dedicated 248 PostgreSQL."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.line_messaging_adapter import ReminderLinePushKind, ReminderLinePushResult
from app.models import Event, ReminderRun, ReminderSchedule, Tenant, TenantMembership, secret_records
from app.reminder_service import ReminderPushActionService
from test_reminder_line_recipient_authority_database import _seed

NOW = datetime(2026, 10, 4, 10, tzinfo=timezone.utc)
EXPECTED_PORT = 32818


def _isolated_url() -> str:
    if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
        pytest.skip("248 requires an explicit isolated PostgreSQL fixture")
    raw = os.getenv("REMINDER_TEST_DATABASE_URL")
    if not raw:
        pytest.skip("248 requires REMINDER_TEST_DATABASE_URL for its dedicated database")
    url = make_url(raw)
    if (
        url.drivername != "postgresql+psycopg"
        or url.host != "127.0.0.1"
        or url.port != EXPECTED_PORT
        or url.username != "aibox_reminder248_test"
        or url.database != "aibox_reminder248_test"
        or url.query
    ):
        pytest.fail("248 requires the exact dedicated local database")
    return raw


def _migrate(revision: str, *, downgrade: bool = False) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, POSTGRES_HOST="127.0.0.1", POSTGRES_PORT=str(EXPECTED_PORT),
               POSTGRES_USER="aibox_reminder248_test", POSTGRES_DB="aibox_reminder248_test")
    return subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade" if downgrade else "upgrade", revision],
        cwd=Path(__file__).resolve().parents[1] / "gateway", env=env,
        capture_output=True, text=True,
    )


@pytest.mark.parametrize("override", [
    "host=other-host", "hostaddr=192.0.2.10", "port=5432",
    "dbname=other_database", "user=other_user",
])
def test_url_query_override_denied_without_connection(monkeypatch, override):
    monkeypatch.setenv("RUN_DATABASE_INTEGRATION", "1")
    monkeypatch.setenv(
        "REMINDER_TEST_DATABASE_URL",
        "postgresql+psycopg://aibox_reminder248_test:fixture-only@"
        "127.0.0.1:32818/aibox_reminder248_test?" + override,
    )
    with pytest.raises(pytest.fail.Exception):
        _isolated_url()


@pytest.fixture(scope="module")
def factory():
    engine = create_engine(_isolated_url(), pool_pre_ping=True)
    with engine.connect() as db:
        assert db.scalar(text("select current_database()")) == "aibox_reminder248_test"
        assert db.scalar(text("select current_user")) == "aibox_reminder248_test"
        version = db.scalar(text("select version_num from alembic_version"))
    assert version in {"0028_periodic_reminder_schedules", "0029_reminder_push_action_facts"}
    if version == "0028_periodic_reminder_schedules":
        result = _migrate("0029_reminder_push_action_facts")
        assert result.returncode == 0, result.stderr
    try:
        yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    finally:
        engine.dispose()


@pytest.fixture
def case(factory):
    with factory().bind.begin() as db:
        db.execute(text("TRUNCATE TABLE tenants, users CASCADE"))
    with factory() as db:
        owner = _seed(db)
        schedule = ReminderSchedule(
            tenant_id=owner.tenant.tenant_id,
            owner_membership_id=owner.membership.membership_id,
            reminder_text="PRIVATE ORIGINAL REMINDER", scheduled_for=NOW - timedelta(minutes=1),
            next_run_at=NOW - timedelta(minutes=1),
        )
        db.add(schedule)
        db.flush()
        run = ReminderRun(
            tenant_id=owner.tenant.tenant_id, reminder_id=schedule.reminder_id,
            trigger="SCHEDULED", idempotency_key="scheduled:248:first",
            scheduled_for=schedule.scheduled_for,
        )
        db.add(run)
        db.commit()
        return owner, schedule.reminder_id, run.run_id


def _claim(db, case, *, now=NOW, expiry=None):
    owner, reminder_id, run_id = case
    return ReminderPushActionService.claim(
        db, tenant_id=owner.tenant.tenant_id, reminder_id=reminder_id, run_id=run_id,
        now=now, claim_expires_at=expiry or now + timedelta(seconds=30),
    )


def _record(db, case, claim, kind, *, now=NOW, **kwargs):
    owner, reminder_id, run_id = case
    return ReminderPushActionService.record_result(
        db, tenant_id=owner.tenant.tenant_id, reminder_id=reminder_id, run_id=run_id,
        claim_token=claim.claim_token,
        result=ReminderLinePushResult(kind=kind, **kwargs), now=now,
    )


def _state(db, case):
    owner, reminder_id, run_id = case
    run = db.get(ReminderRun, run_id)
    schedule = db.get(ReminderSchedule, reminder_id)
    events = db.query(Event).filter(Event.tenant_id == owner.tenant.tenant_id).count()
    occurrence_count = db.query(ReminderRun).filter(ReminderRun.reminder_id == reminder_id).count()
    return run.status, schedule.next_run_at, schedule.status, events, occurrence_count


def test_0028_old_run_is_additively_compatible(factory):
    engine = factory.kw["bind"]
    with engine.begin() as db:
        db.execute(text("TRUNCATE TABLE tenants, users CASCADE"))
    result = _migrate("0028_periodic_reminder_schedules", downgrade=True)
    assert result.returncode == 0, result.stderr
    with factory() as db:
        owner = _seed(db)
        reminder_id, run_id = uuid.uuid4(), uuid.uuid4()
        db.execute(text(
            "INSERT INTO reminder_schedules "
            "(reminder_id,tenant_id,owner_membership_id,reminder_text,timezone,scheduled_for,mode,next_run_at,enabled,status,created_at,updated_at) "
            "VALUES (:reminder,:tenant,:owner,'PRIVATE OLD RUN','Asia/Taipei',:due,'ONCE',:due,true,'SCHEDULED',:due,:due)"
        ), {"reminder": reminder_id, "tenant": owner.tenant.tenant_id,
            "owner": owner.membership.membership_id, "due": NOW})
        db.execute(text(
            "INSERT INTO reminder_runs "
            "(run_id,tenant_id,reminder_id,trigger,status,idempotency_key,scheduled_for,execution_attempt,created_at,updated_at) "
            "VALUES (:run,:tenant,:reminder,'SCHEDULED','PENDING','scheduled:248:old',:due,0,:due,:due)"
        ), {"run": run_id, "tenant": owner.tenant.tenant_id,
            "reminder": reminder_id, "due": NOW})
        db.commit()
    result = _migrate("0029_reminder_push_action_facts")
    assert result.returncode == 0, result.stderr
    with factory() as db:
        assert db.scalar(text("select version_num from alembic_version")) == "0029_reminder_push_action_facts"
        columns = {row[0] for row in db.execute(text(
            "select column_name from information_schema.columns where table_name='reminder_runs'"
        ))}
        assert {"push_action_facts", "push_claim_token", "push_claim_expires_at",
                "push_next_attempt_at", "push_reserved_attempt_count",
                "push_first_reserved_at", "push_attempt_history"} <= columns
        constraints = {row[0] for row in db.execute(text(
            "select conname from pg_constraint where conrelid = 'reminder_runs'::regclass"
        ))}
        assert {"ck_reminder_push_reserved_count", "ck_reminder_push_history_bound",
                "ck_reminder_push_claim_pair"} <= constraints
        run = db.get(ReminderRun, run_id)
        assert run.status == "PENDING" and run.execution_attempt == 0
        assert run.push_action_facts is None and run.push_claim_token is None
        assert run.push_next_attempt_at is None and run.push_first_reserved_at is None
        assert run.push_reserved_attempt_count == 0 and run.push_attempt_history == []
        assert db.get(ReminderSchedule, reminder_id).reminder_text == "PRIVATE OLD RUN"


def test_first_claim_freezes_payload_and_reserves_one_slot(factory, case):
    with factory() as db:
        before = _state(db, case)
        claim = _claim(db, case)
        assert claim is not None
        assert claim.request.body == "PRIVATE ORIGINAL REMINDER"
        assert claim.request.retry_key == uuid.uuid5(
            uuid.NAMESPACE_URL, f"aibox.reminder.line_push.v1:{case[2]}:scheduled:248:first"
        )
        assert claim.request.expected_credential_metadata_marker is not None
        db.commit()
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 1
        assert run.push_action_facts["version"] == 1
        assert run.push_action_facts["action_id"] == str(case[2])
        assert run.push_action_facts["external_system"] == "LINE_MESSAGING_API"
        assert len(run.push_attempt_history) == 1
        assert _state(db, case) == before


def test_schedule_text_edit_does_not_change_retry_payload(factory, case):
    with factory() as db:
        first = _claim(db, case)
        _record(db, case, first, ReminderLinePushKind.UNKNOWN_TRANSIENT)
        db.commit()
    with factory() as db:
        db.get(ReminderSchedule, case[1]).reminder_text = "PRIVATE EDITED REMINDER"
        db.commit()
    with factory() as db:
        second = _claim(db, case, now=NOW + timedelta(minutes=1))
        assert second.request.body == first.request.body
        assert second.request.retry_key == first.request.retry_key
        db.rollback()


def test_active_claim_refuses_second_slot(factory, case):
    with factory() as db:
        first = _claim(db, case)
        db.commit()
    with factory() as db:
        before = _state(db, case)
        assert _claim(db, case, now=NOW + timedelta(seconds=1)) is None
        assert db.get(ReminderRun, case[2]).push_reserved_attempt_count == 1
        assert _state(db, case) == before


@pytest.mark.parametrize("change", ["not_due", "disabled", "run_terminal", "owner_inactive"])
def test_invalid_claim_gate_does_not_freeze_or_reserve(factory, case, change):
    with factory() as db:
        schedule = db.get(ReminderSchedule, case[1])
        run = db.get(ReminderRun, case[2])
        if change == "not_due":
            run.scheduled_for = NOW + timedelta(hours=1)
        elif change == "disabled":
            schedule.enabled = False
        elif change == "run_terminal":
            run.status = "SUCCEEDED"
        else:
            owner = db.get(type(case[0].membership), case[0].membership.membership_id)
            owner.membership_status = "DISABLED"
        db.commit()
    with factory() as db:
        before = _state(db, case)
        assert _claim(db, case) is None
        run = db.get(ReminderRun, case[2])
        assert run.push_action_facts is None
        assert run.push_reserved_attempt_count == 0
        assert _state(db, case) == before


def test_expired_committed_claim_consumes_slot_and_stale_result_cannot_overwrite(factory, case):
    with factory() as db:
        first = _claim(db, case)
        db.commit()
    with factory() as db:
        second = _claim(db, case, now=NOW + timedelta(seconds=31))
        assert second.claim_token != first.claim_token
        db.commit()
    with factory() as db:
        assert _record(db, case, first, ReminderLinePushKind.ACCEPTED,
                       now=NOW + timedelta(seconds=32)) is False
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 2
        assert run.push_claim_token == second.claim_token


@pytest.mark.parametrize("kind", [
    ReminderLinePushKind.INPUT_REJECTED,
    ReminderLinePushKind.CREDENTIAL_REJECTED,
    ReminderLinePushKind.PERMISSION_REJECTED,
    ReminderLinePushKind.PROVIDER_REJECTED,
])
def test_deterministic_rejection_is_terminal_without_next_claim(factory, case, kind):
    with factory() as db:
        before = _state(db, case)
        claim = _claim(db, case)
        assert _record(db, case, claim, kind) is True
        db.commit()
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_attempt_history[-1]["reconciliation_status"] == "REJECTED"
        assert run.push_next_attempt_at is None
        assert _claim(db, case, now=NOW + timedelta(days=1)) is None
        assert _state(db, case) == before


@pytest.mark.parametrize("kind", [
    ReminderLinePushKind.ACCEPTED, ReminderLinePushKind.ALREADY_ACCEPTED,
])
def test_provider_acceptance_is_terminal_without_next_claim(factory, case, kind):
    with factory() as db:
        before = _state(db, case)
        claim = _claim(db, case)
        assert _record(db, case, claim, kind) is True
        db.commit()
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_attempt_history[-1]["reconciliation_status"] == "ACCEPTED"
        assert _claim(db, case, now=NOW + timedelta(days=1)) is None
        assert _state(db, case) == before


def test_unknown_delays_one_then_five_minutes_and_exhausts_three(factory, case):
    with factory() as db:
        before = _state(db, case)
        first = _claim(db, case)
        assert _record(db, case, first, ReminderLinePushKind.UNKNOWN_TRANSIENT) is True
        db.commit()
    with factory() as db:
        assert db.get(ReminderRun, case[2]).push_next_attempt_at == NOW + timedelta(minutes=1)
        assert _claim(db, case, now=NOW + timedelta(seconds=59)) is None
        second = _claim(db, case, now=NOW + timedelta(minutes=1))
        assert second.request.body == first.request.body
        _record(db, case, second, ReminderLinePushKind.UNKNOWN_TRANSIENT,
                now=NOW + timedelta(minutes=1))
        db.commit()
    with factory() as db:
        assert db.get(ReminderRun, case[2]).push_next_attempt_at == NOW + timedelta(minutes=6)
        assert _claim(db, case, now=NOW + timedelta(minutes=5)) is None
        third = _claim(db, case, now=NOW + timedelta(minutes=6))
        assert third.request.retry_key == first.request.retry_key
        _record(db, case, third, ReminderLinePushKind.UNKNOWN_TRANSIENT,
                now=NOW + timedelta(minutes=6))
        db.commit()
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_next_attempt_at is None
        assert run.push_attempt_history[-1]["reconciliation_status"] == "RETRY_EXHAUSTED"
        assert len(run.push_attempt_history) == run.push_reserved_attempt_count == 3
        assert _claim(db, case, now=NOW + timedelta(days=1)) is None
        assert _state(db, case) == before


def test_rollback_does_not_consume_attempt_and_new_session_restores_facts(factory, case):
    with factory() as db:
        claim = _claim(db, case)
        db.rollback()
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 0
        assert run.push_action_facts is None
        claim = _claim(db, case)
        db.commit()
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_claim_token == claim.claim_token
        assert run.push_action_facts["body"] == claim.request.body


def test_credential_marker_or_link_authority_drift_denies_new_claim(factory, case):
    with factory() as db:
        first = _claim(db, case)
        _record(db, case, first, ReminderLinePushKind.UNKNOWN_TRANSIENT)
        db.commit()
    with factory() as db:
        db.execute(update(secret_records).where(
            secret_records.c.secret_id == case[0].token_ref,
        ).values(updated_at=NOW + timedelta(seconds=7)))
        db.commit()
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        before = run.push_reserved_attempt_count
        product_before = _state(db, case)
        assert _claim(db, case, now=NOW + timedelta(minutes=1)) is None
        assert run.push_reserved_attempt_count == before
        assert _state(db, case) == product_before


def test_same_subject_rebind_aba_denies_retry_without_consuming_slot(factory, case):
    owner = case[0]
    with factory() as db:
        first = _claim(db, case)
        _record(db, case, first, ReminderLinePushKind.UNKNOWN_TRANSIENT)
        db.commit()
    with factory() as db:
        revoked = Event(
            event_type="identity.link_revoked", schema_version="2",
            occurred_at=NOW + timedelta(seconds=1),
            tenant_id=owner.tenant.tenant_id, actor_type="USER",
            actor_id=owner.user.user_id, source="gateway.line_account_link",
            resource_type="identity_link", resource_id=str(owner.link.identity_link_id),
            payload={"result": "REVOKED", "membership_id": str(owner.membership.membership_id),
                     "binding_id": str(owner.binding.binding_id),
                     "prior_authority_event_id": str(owner.root.event_id)},
        )
        db.add(revoked)
        db.flush()
        db.add(Event(
            event_type="identity.link_rebound", schema_version="1",
            occurred_at=NOW + timedelta(seconds=2),
            tenant_id=owner.tenant.tenant_id, actor_type="USER",
            actor_id=owner.user.user_id, source="gateway.line_account_link",
            resource_type="identity_link", resource_id=str(owner.link.identity_link_id),
            payload={"result": "REBOUND", "membership_id": str(owner.membership.membership_id),
                     "binding_id": str(owner.binding.binding_id),
                     "prior_authority_event_id": str(revoked.event_id)},
        ))
        db.commit()
    with factory() as db:
        before = db.get(ReminderRun, case[2]).push_reserved_attempt_count
        product_before = _state(db, case)
        assert _claim(db, case, now=NOW + timedelta(minutes=1)) is None
        assert db.get(ReminderRun, case[2]).push_reserved_attempt_count == before
        assert _state(db, case) == product_before


def test_untrusted_provider_strings_are_not_persisted(factory, case):
    with factory() as db:
        claim = _claim(db, case)
        assert _record(db, case, claim, ReminderLinePushKind.PROVIDER_REJECTED,
                       reason="Authorization: secret", request_id="private\nheader",
                       http_status=403) is True
        db.commit()
    with factory() as db:
        entry = db.get(ReminderRun, case[2]).push_attempt_history[-1]
        assert entry["external_result_id"] is None
        assert entry["error_code"] is None
        assert entry["http_status"] == 403
        assert "secret" not in str(entry)


def test_claim_does_not_autoflush_pending_owner_revocation(factory, case):
    with Session(factory.kw["bind"], autoflush=True, expire_on_commit=False) as db:
        membership = db.get(TenantMembership, case[0].membership.membership_id)
        run = db.get(ReminderRun, case[2])
        membership.membership_status = "DISABLED"
        assert _claim(db, case) is None
        assert membership in db.dirty and membership.membership_status == "DISABLED"
        assert run.push_reserved_attempt_count == 0 and run.push_action_facts is None
        db.rollback()


def test_claim_does_not_autoflush_new_lifecycle_event(factory, case):
    owner = case[0]
    with Session(factory.kw["bind"], autoflush=True, expire_on_commit=False) as db:
        run = db.get(ReminderRun, case[2])
        pending = Event(
            event_type="identity.link_revoked", schema_version="2",
            occurred_at=NOW + timedelta(seconds=1),
            tenant_id=owner.tenant.tenant_id, actor_type="USER",
            actor_id=owner.user.user_id, source="gateway.line_account_link",
            resource_type="identity_link", resource_id=str(owner.link.identity_link_id),
            payload={"result": "REVOKED", "membership_id": str(owner.membership.membership_id),
                     "binding_id": str(owner.binding.binding_id),
                     "prior_authority_event_id": str(owner.root.event_id)},
        )
        db.add(pending)
        assert _claim(db, case) is None
        assert pending in db.new
        assert run.push_reserved_attempt_count == 0
        db.rollback()


@pytest.mark.parametrize("field,value", [
    ("enabled", False), ("reminder_text", "PRIVATE UNSAVED EDIT"),
])
def test_claim_preserves_target_schedule_pending_change(factory, case, field, value):
    with factory() as db:
        schedule = db.get(ReminderSchedule, case[1])
        run = db.get(ReminderRun, case[2])
        setattr(schedule, field, value)
        assert _claim(db, case) is None
        assert getattr(schedule, field) == value and schedule in db.dirty
        assert run.push_reserved_attempt_count == 0 and run.push_action_facts is None
        db.rollback()


def test_claim_preserves_target_run_pending_change(factory, case):
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        run.status = "FAILED"
        assert _claim(db, case) is None
        assert run.status == "FAILED" and run in db.dirty
        assert run.push_reserved_attempt_count == 0 and run.push_action_facts is None
        db.rollback()


def test_claim_allows_unrelated_new_row_without_flushing_it(factory, case):
    with Session(factory.kw["bind"], autoflush=True, expire_on_commit=False) as db:
        unrelated = Tenant(name="UNRELATED PENDING TENANT")
        db.add(unrelated)
        assert _claim(db, case) is not None
        assert unrelated in db.new and unrelated.tenant_id is None
        db.rollback()


def test_record_result_preserves_target_run_pending_change(factory, case):
    with factory() as db:
        claim = _claim(db, case)
        db.commit()
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        run.status = "FAILED"
        assert _record(db, case, claim, ReminderLinePushKind.ACCEPTED) is False
        assert run.status == "FAILED" and run in db.dirty
        assert run.push_claim_token == claim.claim_token
        db.rollback()


def test_record_result_preserves_target_schedule_pending_change(factory, case):
    with factory() as db:
        claim = _claim(db, case)
        db.commit()
    with factory() as db:
        schedule = db.get(ReminderSchedule, case[1])
        schedule.reminder_text = "PRIVATE UNSAVED EDIT"
        assert _record(db, case, claim, ReminderLinePushKind.ACCEPTED) is False
        assert schedule.reminder_text == "PRIVATE UNSAVED EDIT" and schedule in db.dirty
        db.rollback()


def test_record_result_allows_unrelated_new_row_without_flushing_it(factory, case):
    with factory() as db:
        claim = _claim(db, case)
        db.commit()
    with Session(factory.kw["bind"], autoflush=True, expire_on_commit=False) as db:
        unrelated = Tenant(name="UNRELATED PENDING TENANT")
        db.add(unrelated)
        assert _record(db, case, claim, ReminderLinePushKind.ACCEPTED) is True
        assert unrelated in db.new and unrelated.tenant_id is None
        db.rollback()


def test_claim_rejects_expired_schedule_pending_disable_without_erasing_it(factory, case):
    with factory() as db:
        schedule = db.get(ReminderSchedule, case[1])
        run = db.get(ReminderRun, case[2])
        db.expire(schedule)
        schedule.enabled = False
        assert _claim(db, case) is None
        assert schedule.enabled is False and schedule in db.dirty
        assert run.push_action_facts is None and run.push_reserved_attempt_count == 0
        db.rollback()


def test_claim_rejects_expired_run_pending_status_without_erasing_it(factory, case):
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        db.expire(run)
        run.status = "FAILED"
        assert _claim(db, case) is None
        assert run.status == "FAILED" and run in db.dirty
        assert run.push_action_facts is None and run.push_reserved_attempt_count == 0
        db.rollback()


def test_record_result_rejects_expired_run_pending_status_without_erasing_it(factory, case):
    with factory() as db:
        claim = _claim(db, case)
        db.commit()
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        db.expire(run)
        run.status = "FAILED"
        assert _record(db, case, claim, ReminderLinePushKind.ACCEPTED) is False
        assert run.status == "FAILED" and run in db.dirty
        with factory() as check:
            stored = check.get(ReminderRun, case[2])
            assert stored.push_claim_token == claim.claim_token
            assert stored.push_reserved_attempt_count == 1
            assert stored.push_attempt_history[-1]["finished_at"] is None
        db.rollback()
