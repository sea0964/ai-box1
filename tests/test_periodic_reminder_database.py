"""Bounded recurring Reminder integration against an isolated real PostgreSQL."""

import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from pgqueuer.adapters.persistence.qb import QueryBuilderEnvironment
from pgqueuer.domain.settings import DBSettings
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.background_jobs import ReminderPayload
from app.models import Event, ReminderRun, ReminderSchedule, Tenant, TenantMembership, User
from app.pgqueuer_runtime import PgQueuerBackgroundJobDispatcher
from app.reminder_service import ReminderProcessor, ReminderService


@pytest.fixture(scope="module")
def engine():
    url = os.getenv("REMINDER_TEST_DATABASE_URL")
    if os.getenv("RUN_DATABASE_INTEGRATION") != "1" or not url:
        pytest.skip("235 requires an explicit isolated PostgreSQL fixture (REMINDER_TEST_DATABASE_URL)")
    parsed = make_url(url)
    assert parsed.drivername == "postgresql+psycopg"
    assert parsed.host in {"127.0.0.1", "localhost"} and parsed.port is not None
    assert parsed.username == "reminder145" and parsed.database == "reminder145"
    engine = create_engine(url)
    with engine.connect() as db:
        assert db.scalar(text("select current_database()")) == "reminder145"
    yield engine
    engine.dispose()


@pytest.fixture
def queue_schema(engine):
    schema = "reminder235_" + uuid4().hex
    with engine.begin() as db:
        db.exec_driver_sql(QueryBuilderEnvironment(settings=DBSettings(db_schema=schema)).build_install_query())
    try:
        yield schema
    finally:
        with engine.begin() as db:
            db.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')


def seed(db):
    tenant = Tenant(name="Periodic reminder test")
    user = User(primary_display_name="週期測試")
    db.add_all([tenant, user])
    db.flush()
    membership = TenantMembership(tenant_id=tenant.tenant_id, user_id=user.user_id)
    db.add(membership)
    db.flush()
    return tenant, user, membership


def migrate(engine, revision):
    env = dict(os.environ, POSTGRES_HOST=engine.url.host,
               POSTGRES_PORT=str(engine.url.port), POSTGRES_USER=engine.url.username,
               POSTGRES_DB=engine.url.database)
    return subprocess.run([sys.executable, "-m", "alembic", "upgrade", revision],
                          cwd=Path(__file__).resolve().parents[1] / "gateway", env=env,
                          capture_output=True, text=True)


@pytest.fixture
def migration_database(engine):
    database = "reminder235_migration_" + uuid4().hex
    admin = engine.execution_options(isolation_level="AUTOCOMMIT")
    with admin.connect() as db:
        db.exec_driver_sql(f'CREATE DATABASE "{database}"')
    isolated = create_engine(engine.url.set(database=database))
    try:
        result = migrate(isolated, "0027_backup_runs")
        assert result.returncode == 0, result.stderr
        yield isolated
    finally:
        isolated.dispose()
        with admin.connect() as db:
            db.exec_driver_sql(f'DROP DATABASE "{database}"')


def old_once_row(db, tenant_id, owner_id, due, *, status="SCHEDULED", run_status="PENDING"):
    reminder_id, run_id = uuid4(), uuid4()
    db.execute(text("INSERT INTO reminder_schedules "
        "(reminder_id,tenant_id,owner_membership_id,reminder_text,timezone,scheduled_for,status,created_at,updated_at) "
        "VALUES (:rid,:tid,:mid,'PRIVATE OLD ONCE','Asia/Taipei',:due,:status,now(),now())"),
        {"rid": reminder_id, "tid": tenant_id, "mid": owner_id, "due": due, "status": status})
    db.execute(text("INSERT INTO reminder_runs "
        "(run_id,tenant_id,reminder_id,trigger,status,idempotency_key,scheduled_for,execution_attempt,created_at,updated_at) "
        "VALUES (:run,:tid,:rid,'SCHEDULED',:status,:key,:due,0,now(),now())"),
        {"run": run_id, "tid": tenant_id, "rid": reminder_id, "status": run_status,
         "key": str(run_id), "due": due})
    return reminder_id, run_id


def test_0027_to_0028_keeps_old_once_due_history_and_backfills_only_pending(migration_database):
    old_db = migration_database
    due = datetime(2027, 1, 2, 9, tzinfo=timezone.utc)
    with Session(old_db) as db:
        tenant, _, owner = seed(db)
        active, active_run = old_once_row(db, tenant.tenant_id, owner.membership_id, due)
        completed, completed_run = old_once_row(db, tenant.tenant_id, owner.membership_id,
            due + timedelta(days=1), status="COMPLETED", run_status="SUCCEEDED")
        db.commit()
    # Exercise exactly the 0027 -> 0028 step; later revisions are covered by their own tests.
    result = migrate(old_db, "0028_periodic_reminder_schedules")
    assert result.returncode == 0, result.stderr
    with old_db.connect() as db:
        assert db.scalar(text("select version_num from alembic_version")) == "0028_periodic_reminder_schedules"
        rows = db.execute(text("SELECT reminder_id, mode, scheduled_for, next_run_at, enabled "
            "FROM reminder_schedules WHERE reminder_id IN (:active,:completed)"),
            {"active": active, "completed": completed}).mappings().all()
        by_id = {row["reminder_id"]: row for row in rows}
        assert by_id[active]["mode"] == "ONCE" and by_id[active]["scheduled_for"] == due
        assert by_id[active]["next_run_at"] == due and by_id[active]["enabled"] is True
        assert by_id[completed]["scheduled_for"] == due + timedelta(days=1)
        assert by_id[completed]["next_run_at"] is None
        assert {row[0] for row in db.execute(text("SELECT run_id FROM reminder_runs WHERE run_id IN (:a,:b)"),
                                                {"a": active_run, "b": completed_run})} == {active_run, completed_run}


def test_0028_rejects_preexisting_duplicate_scheduled_history_without_deleting_it(migration_database):
    old_db = migration_database
    due = datetime(2027, 1, 2, 9, tzinfo=timezone.utc)
    with Session(old_db) as db:
        tenant, _, owner = seed(db)
        rid, _ = old_once_row(db, tenant.tenant_id, owner.membership_id, due)
        db.execute(text("INSERT INTO reminder_runs "
            "(run_id,tenant_id,reminder_id,trigger,status,idempotency_key,scheduled_for,execution_attempt,created_at,updated_at) "
            "VALUES (:run,:tid,:rid,'SCHEDULED','FAILED',:key,:due,0,now(),now())"),
            {"run": uuid4(), "tid": tenant.tenant_id, "rid": rid, "key": str(uuid4()), "due": due})
        db.commit()
    result = migrate(old_db, "head")
    assert result.returncode != 0
    with old_db.connect() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0027_backup_runs"
        assert db.scalar(text("SELECT count(*) FROM reminder_runs WHERE reminder_id=:rid"), {"rid": rid}) == 2


@pytest.mark.parametrize("rule_input, field, expected", [
    ({"mode": "DAILY", "local_time": "09:00"}, "local_time", "09:00"),
    ({"mode": "WEEKLY", "local_time": "09:00", "weekday": 1}, "weekday", 1),
    ({"mode": "MONTHLY", "local_time": "09:00", "monthday": 31}, "monthday", 31),
    ({"mode": "CRON", "cron_expression": "5 9 * * *"}, "cron_expression", "5 9 * * *"),
])
def test_four_recurring_modes_persist_rule_and_future_due(engine, queue_schema, rule_input, field, expected):
    with Session(engine) as db:
        tenant, _, owner = seed(db)
        schedule = ReminderService.create_recurring(db, tenant.tenant_id, owner.membership_id,
            {"reminder_text": "PRIVATE PERIODIC TEXT", **rule_input},
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        db.commit()
        db.refresh(schedule)
        assert schedule.mode == rule_input["mode"] and getattr(schedule, field) == expected
        assert schedule.timezone == "Asia/Taipei"
        assert schedule.next_run_at == schedule.scheduled_for
        assert schedule.next_run_at > datetime.now(timezone.utc)


@pytest.mark.parametrize("now, rule_input, due", [
    (datetime(2026, 6, 1, tzinfo=timezone.utc),
     {"mode": "MONTHLY", "local_time": "09:00", "monthday": 31},
     datetime(2026, 7, 31, 1, tzinfo=timezone.utc)),
    (datetime(2026, 3, 8, tzinfo=timezone.utc),
     {"mode": "DAILY", "local_time": "02:30", "timezone": "America/New_York"},
     datetime(2026, 3, 8, 7, tzinfo=timezone.utc)),
    (datetime(2026, 11, 1, tzinfo=timezone.utc),
     {"mode": "DAILY", "local_time": "01:30", "timezone": "America/New_York"},
     datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)),
])
def test_persisted_rule_calls_234_month_gap_and_fold_adapter(engine, queue_schema, monkeypatch, now, rule_input, due):
    from app import reminder_service as service

    class RuleClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz or timezone.utc)

    with monkeypatch.context() as patch, Session(engine) as db:
        patch.setattr(service, "datetime", RuleClock)
        tenant, _, owner = seed(db)
        schedule = ReminderService.create_recurring(db, tenant.tenant_id, owner.membership_id,
            {"reminder_text": "PRIVATE PERIODIC TEXT", **rule_input},
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        db.commit()
        db.refresh(schedule)
        assert schedule.next_run_at == due


def test_scheduled_occurrence_is_permanently_unique_but_manual_same_due_is_allowed(engine):
    with Session(engine) as db:
        tenant, _, owner = seed(db)
        due = datetime(2027, 1, 2, 9, tzinfo=timezone.utc)
        schedule = ReminderSchedule(tenant_id=tenant.tenant_id, owner_membership_id=owner.membership_id,
            reminder_text="PRIVATE", scheduled_for=due)
        db.add(schedule)
        db.flush()
        db.add(ReminderRun(tenant_id=tenant.tenant_id, reminder_id=schedule.reminder_id,
            trigger="SCHEDULED", status="SUCCEEDED", idempotency_key=str(uuid4()), scheduled_for=due))
        db.flush()
        db.add(ReminderRun(tenant_id=tenant.tenant_id, reminder_id=schedule.reminder_id,
            trigger="MANUAL", idempotency_key=str(uuid4()), scheduled_for=due))
        db.flush()
        with db.begin_nested():
            db.add(ReminderRun(tenant_id=tenant.tenant_id, reminder_id=schedule.reminder_id,
                trigger="SCHEDULED", idempotency_key=str(uuid4()), scheduled_for=due))
            with pytest.raises(IntegrityError):
                db.flush()
        db.rollback()


@pytest.mark.parametrize("mode", ["WEEKLY", "MONTHLY"])
def test_database_rejects_named_mode_without_required_ordinal(engine, mode):
    with Session(engine) as db:
        tenant, _, owner = seed(db)
        due = datetime(2027, 1, 2, 9, tzinfo=timezone.utc)
        schedule = ReminderSchedule(tenant_id=tenant.tenant_id, owner_membership_id=owner.membership_id,
            reminder_text="PRIVATE", scheduled_for=due, mode=mode, local_time="09:00")
        db.add(schedule)
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()


def test_disable_cancels_only_unstarted_scheduled_pending_and_replay_is_inert(engine, queue_schema, monkeypatch):
    with Session(engine, expire_on_commit=False) as db:
        tenant, _, owner = seed(db)
        schedule = ReminderService.create_recurring(db, tenant.tenant_id, owner.membership_id,
            {"reminder_text": "PRIVATE PERIODIC TEXT", "mode": "CRON", "cron_expression": "* * * * *"},
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        first = db.scalar(select(ReminderRun).where(ReminderRun.reminder_id == schedule.reminder_id))
        payload = ReminderPayload(tenant.tenant_id, schedule.reminder_id, first.run_id)
        due = first.scheduled_for
        db.commit()
    with Session(engine) as db:
        ReminderService.set_enabled(db, payload.tenant_id, owner.membership_id,
            payload.reminder_id, False, PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        db.commit()
    with Session(engine) as db:
        schedule = db.get(ReminderSchedule, payload.reminder_id)
        run = db.get(ReminderRun, payload.run_id)
        assert schedule.enabled is False and schedule.next_run_at is None
        assert run.status == "FAILED" and run.error_code == "REMINDER:SCHEDULE_DISABLED"
        assert run.execution_attempt == 0 and run.started_at is None
        assert db.scalar(select(Event).where(Event.resource_id == str(payload.reminder_id))) is None
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer WHERE dedupe_key=:key'),
                         {"key": str(payload.run_id)}) == 1
    from app import reminder_service as service

    class DueClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (due + timedelta(seconds=1)).astimezone(tz or timezone.utc)

    with monkeypatch.context() as patch:
        patch.setattr(service, "datetime", DueClock)
        ReminderProcessor(sessionmaker(engine)).process(payload)
    with Session(engine) as db:
        assert db.get(ReminderRun, payload.run_id).status == "FAILED"
        assert len(db.scalars(select(ReminderRun).where(ReminderRun.reminder_id == payload.reminder_id)).all()) == 1
        assert db.scalar(select(Event).where(Event.resource_id == str(payload.reminder_id))) is None


def test_reenable_skips_cancelled_future_slot_but_not_manual_and_is_idempotent(engine, queue_schema):
    local_time = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%H:%M")
    with Session(engine, expire_on_commit=False) as db:
        tenant, _, owner = seed(db)
        schedule = ReminderService.create_recurring(db, tenant.tenant_id, owner.membership_id,
            {"reminder_text": "PRIVATE PERIODIC TEXT", "mode": "DAILY", "timezone": "UTC", "local_time": local_time},
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        first = db.scalar(select(ReminderRun).where(ReminderRun.reminder_id == schedule.reminder_id))
        rid, owner_id, tenant_id = schedule.reminder_id, owner.membership_id, tenant.tenant_id
        first_id, first_due = first.run_id, first.scheduled_for
        db.commit()
    with Session(engine) as db:
        ReminderService.set_enabled(db, tenant_id, owner_id, rid, False,
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        # A MANUAL execution at T2 must not occupy the scheduled occurrence.
        db.add(ReminderRun(tenant_id=tenant_id, reminder_id=rid, trigger="MANUAL",
            idempotency_key="manual:" + str(uuid4()), scheduled_for=first_due + timedelta(days=1)))
        db.commit()
    with Session(engine) as db:
        ReminderService.set_enabled(db, tenant_id, owner_id, rid, True,
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        db.commit()
        ReminderService.set_enabled(db, tenant_id, owner_id, rid, True,
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        db.commit()
    with Session(engine) as db:
        runs = db.scalars(select(ReminderRun).where(ReminderRun.reminder_id == rid,
            ReminderRun.trigger == "SCHEDULED").order_by(ReminderRun.scheduled_for)).all()
        assert len(runs) == 2
        assert runs[0].run_id == first_id and runs[0].status == "FAILED"
        assert runs[1].status == "PENDING" and runs[1].scheduled_for == first_due + timedelta(days=1)
        assert db.get(ReminderSchedule, rid).next_run_at == runs[1].scheduled_for
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer WHERE dedupe_key=:key'),
                         {"key": str(runs[1].run_id)}) == 1


def test_disable_preserves_started_pending_and_its_completion_does_not_advance(engine, queue_schema, monkeypatch):
    with Session(engine, expire_on_commit=False) as db:
        tenant, _, owner = seed(db)
        schedule = ReminderService.create_recurring(db, tenant.tenant_id, owner.membership_id,
            {"reminder_text": "PRIVATE PERIODIC TEXT", "mode": "CRON", "cron_expression": "* * * * *"},
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        run = db.scalar(select(ReminderRun).where(ReminderRun.reminder_id == schedule.reminder_id))
        run.started_at = datetime.now(timezone.utc)
        run.execution_attempt = 1
        payload = ReminderPayload(tenant.tenant_id, schedule.reminder_id, run.run_id)
        due = run.scheduled_for
        db.commit()
    with Session(engine) as db:
        ReminderService.set_enabled(db, payload.tenant_id, owner.membership_id,
            payload.reminder_id, False, PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        db.commit()
    with Session(engine) as db:
        assert db.get(ReminderRun, payload.run_id).status == "PENDING"
    from app import reminder_service as service

    class DueClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (due + timedelta(seconds=1)).astimezone(tz or timezone.utc)

    with monkeypatch.context() as patch:
        patch.setattr(service, "datetime", DueClock)
        ReminderProcessor(sessionmaker(engine)).process(payload)
    with Session(engine) as db:
        assert db.get(ReminderRun, payload.run_id).status == "SUCCEEDED"
        assert db.get(ReminderSchedule, payload.reminder_id).next_run_at is None
        assert len(db.scalars(select(ReminderRun).where(ReminderRun.reminder_id == payload.reminder_id)).all()) == 1


def test_disabled_recurring_manual_replay_keeps_terminal_but_rejects_new_key(engine, queue_schema):
    from fastapi import HTTPException
    with Session(engine, expire_on_commit=False) as db:
        tenant, _, owner = seed(db)
        dispatcher = PgQueuerBackgroundJobDispatcher(db, schema=queue_schema)
        schedule = ReminderService.create_recurring(db, tenant.tenant_id, owner.membership_id,
            {"reminder_text": "PRIVATE PERIODIC TEXT", "mode": "DAILY", "local_time": "09:00"}, dispatcher)
        key = uuid4()
        manual = ReminderService.run_now(db, tenant.tenant_id, owner.membership_id,
            schedule.reminder_id, key, dispatcher)
        payload = ReminderPayload(tenant.tenant_id, schedule.reminder_id, manual.run_id)
        db.commit()
    ReminderProcessor(sessionmaker(engine)).process(payload)
    with Session(engine) as db:
        ReminderService.set_enabled(db, payload.tenant_id, owner.membership_id,
            payload.reminder_id, False, PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        db.commit()
        replay = ReminderService.run_now(db, payload.tenant_id, owner.membership_id,
            payload.reminder_id, key, PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        assert replay.run_id == payload.run_id and replay.status == "SUCCEEDED"
        with pytest.raises(HTTPException) as denied:
            ReminderService.run_now(db, payload.tenant_id, owner.membership_id,
                payload.reminder_id, uuid4(), PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        assert denied.value.status_code == 409
        db.rollback()


def test_parallel_reenable_converges_on_one_unoccupied_future_run(engine, queue_schema):
    from concurrent.futures import ThreadPoolExecutor
    local_time = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%H:%M")
    with Session(engine, expire_on_commit=False) as db:
        tenant, _, owner = seed(db)
        schedule = ReminderService.create_recurring(db, tenant.tenant_id, owner.membership_id,
            {"reminder_text": "PRIVATE PERIODIC TEXT", "mode": "DAILY", "timezone": "UTC", "local_time": local_time},
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        rid, tid, mid, first_due = (schedule.reminder_id, tenant.tenant_id,
                                     owner.membership_id, schedule.next_run_at)
        db.commit()
    with Session(engine) as db:
        ReminderService.set_enabled(db, tid, mid, rid, False,
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        db.commit()

    def enable():
        with Session(engine) as db:
            ReminderService.set_enabled(db, tid, mid, rid, True,
                PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
            db.commit()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(enable) for _ in range(2)]
        for future in futures:
            future.result(timeout=10)
    with Session(engine) as db:
        runs = db.scalars(select(ReminderRun).where(ReminderRun.reminder_id == rid,
            ReminderRun.trigger == "SCHEDULED").order_by(ReminderRun.scheduled_for)).all()
        assert [(run.status, run.scheduled_for) for run in runs] == [
            ("FAILED", first_due), ("PENDING", first_due + timedelta(days=1))]
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer WHERE dedupe_key=:key'),
                         {"key": str(runs[1].run_id)}) == 1


def test_past_uncreated_next_slot_is_retained_without_catch_up_or_skip(engine, queue_schema, monkeypatch):
    with Session(engine, expire_on_commit=False) as db:
        tenant, _, owner = seed(db)
        schedule = ReminderService.create_recurring(db, tenant.tenant_id, owner.membership_id,
            {"reminder_text": "PRIVATE PERIODIC TEXT", "mode": "CRON", "cron_expression": "* * * * *"},
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        first = db.scalar(select(ReminderRun).where(ReminderRun.reminder_id == schedule.reminder_id))
        payload = ReminderPayload(tenant.tenant_id, schedule.reminder_id, first.run_id)
        due = first.scheduled_for
        db.commit()
    from app import reminder_service as service

    class LateClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (due + timedelta(minutes=2, seconds=1)).astimezone(tz or timezone.utc)

    with monkeypatch.context() as patch:
        patch.setattr(service, "datetime", LateClock)
        ReminderProcessor(sessionmaker(engine),
            lambda db: PgQueuerBackgroundJobDispatcher(db, schema=queue_schema)).process(payload)
    with Session(engine) as db:
        assert db.get(ReminderRun, payload.run_id).status == "SUCCEEDED"
        assert db.get(ReminderSchedule, payload.reminder_id).next_run_at == due + timedelta(minutes=1)
        assert len(db.scalars(select(ReminderRun).where(ReminderRun.reminder_id == payload.reminder_id)).all()) == 1
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer WHERE '
                              "convert_from(payload,'UTF8') LIKE :rid"),
                         {"rid": "%" + str(payload.reminder_id) + "%"}) == 1


def test_queue_loss_restart_recovers_same_pending_id_without_new_event_or_run(migration_database):
    from app.reminder_service import recover_pending_reminders
    fresh = migration_database
    assert migrate(fresh, "head").returncode == 0
    schema = "reminder235_" + uuid4().hex
    with fresh.begin() as db:
        db.exec_driver_sql(QueryBuilderEnvironment(settings=DBSettings(db_schema=schema)).build_install_query())
    try:
        with Session(fresh, expire_on_commit=False) as db:
            tenant, _, owner = seed(db)
            schedule = ReminderService.create_recurring(db, tenant.tenant_id, owner.membership_id,
                {"reminder_text": "PRIVATE PERIODIC TEXT", "mode": "DAILY", "local_time": "09:00"},
                PgQueuerBackgroundJobDispatcher(db, schema=schema))
            run = db.scalar(select(ReminderRun).where(ReminderRun.reminder_id == schedule.reminder_id))
            rid, run_id, due = schedule.reminder_id, run.run_id, run.scheduled_for
            db.commit()
        with Session(fresh) as db:
            assert db.scalar(text(f'SELECT count(*) FROM "{schema}".pgqueuer WHERE dedupe_key=:key'),
                             {"key": str(run_id)}) == 1
            db.execute(text(f'DELETE FROM "{schema}".pgqueuer WHERE dedupe_key=:key'),
                       {"key": str(run_id)})
            db.commit()
        factory = lambda db: PgQueuerBackgroundJobDispatcher(db, schema=schema)
        recover_pending_reminders(sessionmaker(fresh), factory)
        recover_pending_reminders(sessionmaker(fresh), factory)
        with Session(fresh) as db:
            recovered = db.get(ReminderRun, run_id)
            assert recovered.status == "PENDING" and recovered.scheduled_for == due
            assert len(db.scalars(select(ReminderRun).where(ReminderRun.reminder_id == rid)).all()) == 1
            assert db.scalar(select(Event).where(Event.resource_id == str(rid))) is None
            assert db.scalar(text(f'SELECT count(*) FROM "{schema}".pgqueuer WHERE dedupe_key=:key'),
                             {"key": str(run_id)}) == 1
    finally:
        with fresh.begin() as db:
            db.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')


def test_process_then_disable_serializes_on_owner_lock_and_preserves_current_terminal(engine, queue_schema, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as ThreadEvent
    from app import reminder_service as service
    with Session(engine, expire_on_commit=False) as db:
        tenant, _, owner = seed(db)
        schedule = ReminderService.create_recurring(db, tenant.tenant_id, owner.membership_id,
            {"reminder_text": "PRIVATE PERIODIC TEXT", "mode": "CRON", "cron_expression": "* * * * *"},
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        run = db.scalar(select(ReminderRun).where(ReminderRun.reminder_id == schedule.reminder_id))
        payload = ReminderPayload(tenant.tenant_id, schedule.reminder_id, run.run_id)
        owner_id, due = owner.membership_id, run.scheduled_for
        db.commit()

    class DueClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (due + timedelta(seconds=1)).astimezone(tz or timezone.utc)

    at_next_enqueue = ThreadEvent()
    allow_commit = ThreadEvent()
    disable_started = ThreadEvent()
    disable_done = ThreadEvent()

    class HoldAfterRealEnqueue(PgQueuerBackgroundJobDispatcher):
        def enqueue_reminder(self, payload, *, execute_after):
            result = super().enqueue_reminder(payload, execute_after=execute_after)
            at_next_enqueue.set()
            if not allow_commit.wait(5):
                raise RuntimeError("TEST:PROCESSOR_BARRIER_TIMEOUT")
            return result

    def process():
        ReminderProcessor(sessionmaker(engine),
            lambda db: HoldAfterRealEnqueue(db, schema=queue_schema)).process(payload)

    def disable():
        disable_started.set()
        with Session(engine) as db:
            ReminderService.set_enabled(db, payload.tenant_id, owner_id, payload.reminder_id,
                False, PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
            db.commit()
        disable_done.set()

    with monkeypatch.context() as patch:
        patch.setattr(service, "datetime", DueClock)
        with ThreadPoolExecutor(max_workers=2) as pool:
            processing = pool.submit(process)
            try:
                assert at_next_enqueue.wait(5)
                stopping = pool.submit(disable)
                assert disable_started.wait(2)
                assert not disable_done.wait(0.15)
            finally:
                allow_commit.set()
            processing.result(timeout=10)
            stopping.result(timeout=10)
    with Session(engine) as db:
        runs = db.scalars(select(ReminderRun).where(ReminderRun.reminder_id == payload.reminder_id)
                          .order_by(ReminderRun.scheduled_for)).all()
        assert [(run.status, run.execution_attempt) for run in runs] == [("SUCCEEDED", 1), ("FAILED", 0)]
        assert runs[1].error_code == "REMINDER:SCHEDULE_DISABLED" and runs[1].started_at is None
        assert db.get(ReminderSchedule, payload.reminder_id).enabled is False
        assert db.get(ReminderSchedule, payload.reminder_id).next_run_at is None
        assert len(db.scalars(select(Event).where(Event.resource_id == str(payload.reminder_id))).all()) == 1


def test_real_pgqueuer_dequeues_due_recurring_and_leaves_next_day_queued(engine, queue_schema, monkeypatch):
    import asyncio
    import psycopg
    from pgqueuer import PgQueuer
    from pgqueuer.adapters.drivers.psycopg import PsycopgDriver
    from pgqueuer.adapters.persistence.qb import QueryQueueBuilder, QuerySchedulerBuilder
    from pgqueuer.queries import Queries
    from pgqueuer.types import QueueExecutionMode
    from app import reminder_service as service
    from app.reminder_service import register_reminder_entrypoint

    due = datetime.now(timezone.utc).replace(second=0, microsecond=0)

    class JustBeforeDueClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (due - timedelta(seconds=1)).astimezone(tz or timezone.utc)

    with monkeypatch.context() as patch, Session(engine, expire_on_commit=False) as db:
        patch.setattr(service, "datetime", JustBeforeDueClock)
        tenant, _, owner = seed(db)
        schedule = ReminderService.create_recurring(db, tenant.tenant_id, owner.membership_id,
            {"reminder_text": "PRIVATE PERIODIC TEXT", "mode": "DAILY", "timezone": "UTC",
             "local_time": due.strftime("%H:%M")},
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        first = db.scalar(select(ReminderRun).where(ReminderRun.reminder_id == schedule.reminder_id))
        payload = ReminderPayload(tenant.tenant_id, schedule.reminder_id, first.run_id)
        db.commit()
    with Session(engine) as db:
        assert db.get(ReminderRun, payload.run_id).status == "PENDING"
        assert db.scalar(select(Event).where(Event.resource_id == str(payload.reminder_id))) is None

    async def drain_one():
        connection = await psycopg.AsyncConnection.connect(
            engine.url.set(drivername="postgresql").render_as_string(hide_password=False), autocommit=True)
        try:
            settings = DBSettings(db_schema=queue_schema)
            driver = PsycopgDriver(connection)
            queries = Queries(driver=driver, qbe=QueryBuilderEnvironment(settings=settings),
                qbq=QueryQueueBuilder(settings=settings), qbs=QuerySchedulerBuilder(settings=settings))
            queue = PgQueuer(driver, channel=settings.channel, queries=queries)
            register_reminder_entrypoint(queue, ReminderProcessor(sessionmaker(engine),
                lambda db: PgQueuerBackgroundJobDispatcher(db, schema=queue_schema)))
            async with driver:
                task = asyncio.create_task(queue.qm.run(mode=QueueExecutionMode.drain,
                    dequeue_timeout=timedelta(milliseconds=20), log_aggregation_interval=timedelta(0)))
                try:
                    async def current_terminal():
                        while True:
                            with Session(engine) as db:
                                if db.get(ReminderRun, payload.run_id).status == "SUCCEEDED":
                                    return
                            await asyncio.sleep(0.05)
                    await asyncio.wait_for(current_terminal(), 12)
                finally:
                    queue.qm.shutdown.set()
                    await asyncio.wait_for(task, 10)
        finally:
            await connection.close()

    asyncio.run(drain_one())
    with Session(engine) as db:
        runs = db.scalars(select(ReminderRun).where(ReminderRun.reminder_id == payload.reminder_id)
                          .order_by(ReminderRun.scheduled_for)).all()
        assert len(runs) == 2
        assert runs[0].run_id == payload.run_id and runs[0].status == "SUCCEEDED"
        assert runs[1].scheduled_for == due + timedelta(days=1) and runs[1].status == "PENDING"
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer WHERE dedupe_key=:key'),
                         {"key": str(runs[1].run_id)}) == 1
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer_log WHERE status=\'successful\'')) == 1


def test_daily_create_persists_future_pending_run_and_queue_in_one_transaction(engine, queue_schema):
    with Session(engine, expire_on_commit=False) as db:
        tenant, _, owner = seed(db)
        schedule = ReminderService.create_recurring(
            db, tenant.tenant_id, owner.membership_id,
            {"reminder_text": "PRIVATE PERIODIC TEXT", "mode": "DAILY", "local_time": "09:00"},
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema),
        )
        runs = db.scalars(select(ReminderRun).where(ReminderRun.reminder_id == schedule.reminder_id)).all()
        assert len(runs) == 1
        run = runs[0]
        assert schedule.mode == "DAILY" and schedule.enabled is True
        assert schedule.next_run_at == run.scheduled_for
        assert run.trigger == "SCHEDULED" and run.status == "PENDING"
        assert run.execution_attempt == 0 and run.started_at is None
        assert run.scheduled_for > datetime.now(timezone.utc)
        assert db.scalar(select(Event).where(Event.resource_id == str(schedule.reminder_id))) is None
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer WHERE dedupe_key=:key'),
                         {"key": str(run.run_id)}) == 1
        reminder_id, run_id = schedule.reminder_id, run.run_id
        db.rollback()
    with Session(engine) as db:
        assert db.get(ReminderSchedule, reminder_id) is None
        assert db.get(ReminderRun, run_id) is None
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer WHERE dedupe_key=:key'),
                         {"key": str(run_id)}) == 0


def test_success_advances_from_previous_due_once_and_enqueues_in_same_transaction(engine, queue_schema, monkeypatch):
    with Session(engine, expire_on_commit=False) as db:
        tenant, _, owner = seed(db)
        schedule = ReminderService.create_recurring(
            db, tenant.tenant_id, owner.membership_id,
            {"reminder_text": "PRIVATE PERIODIC TEXT", "mode": "CRON", "cron_expression": "* * * * *"},
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema),
        )
        first = db.scalar(select(ReminderRun).where(ReminderRun.reminder_id == schedule.reminder_id))
        payload = ReminderPayload(tenant.tenant_id, schedule.reminder_id, first.run_id)
        due = first.scheduled_for
        db.commit()
    from app import reminder_service as service
    class DueClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (due + timedelta(seconds=1)).astimezone(tz or timezone.utc)

    with monkeypatch.context() as patch:
        patch.setattr(service, "datetime", DueClock)
        processor = ReminderProcessor(sessionmaker(engine),
            lambda db: PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        processor.process(payload)
        processor.process(payload)
    with Session(engine) as db:
        runs = db.scalars(select(ReminderRun).where(ReminderRun.reminder_id == payload.reminder_id)
                          .order_by(ReminderRun.scheduled_for)).all()
        assert len(runs) == 2
        assert runs[0].run_id == payload.run_id and runs[0].status == "SUCCEEDED"
        assert runs[0].execution_attempt == 1
        assert runs[1].status == "PENDING" and runs[1].scheduled_for == due + timedelta(minutes=1)
        assert db.get(ReminderSchedule, payload.reminder_id).next_run_at == runs[1].scheduled_for
        assert len(db.scalars(select(Event).where(Event.resource_id == str(payload.reminder_id))).all()) == 1
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer WHERE dedupe_key=:key'),
                         {"key": str(runs[1].run_id)}) == 1


def test_failed_next_enqueue_rolls_back_current_terminal_event_run_and_queue(engine, queue_schema, monkeypatch):
    with Session(engine, expire_on_commit=False) as db:
        tenant, _, owner = seed(db)
        schedule = ReminderService.create_recurring(
            db, tenant.tenant_id, owner.membership_id,
            {"reminder_text": "PRIVATE PERIODIC TEXT", "mode": "CRON", "cron_expression": "* * * * *"},
            PgQueuerBackgroundJobDispatcher(db, schema=queue_schema),
        )
        first = db.scalar(select(ReminderRun).where(ReminderRun.reminder_id == schedule.reminder_id))
        payload = ReminderPayload(tenant.tenant_id, schedule.reminder_id, first.run_id)
        due = first.scheduled_for
        db.commit()
    from app import reminder_service as service

    class DueClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (due + timedelta(seconds=1)).astimezone(tz or timezone.utc)

    class FailingAfterRealEnqueue(PgQueuerBackgroundJobDispatcher):
        def enqueue_reminder(self, payload, *, execute_after):
            super().enqueue_reminder(payload, execute_after=execute_after)
            raise RuntimeError("TEST:AFTER_REAL_QUEUE_INSERT")

    with monkeypatch.context() as patch:
        patch.setattr(service, "datetime", DueClock)
        processor = ReminderProcessor(sessionmaker(engine),
            lambda db: FailingAfterRealEnqueue(db, schema=queue_schema))
        with pytest.raises(RuntimeError, match="TEST:AFTER_REAL_QUEUE_INSERT"):
            processor.process(payload)
    with Session(engine) as db:
        assert db.get(ReminderRun, payload.run_id).status == "PENDING"
        assert db.get(ReminderRun, payload.run_id).execution_attempt == 0
        assert db.get(ReminderSchedule, payload.reminder_id).next_run_at == due
        assert db.scalar(select(Event).where(Event.resource_id == str(payload.reminder_id))) is None
        assert len(db.scalars(select(ReminderRun).where(ReminderRun.reminder_id == payload.reminder_id)).all()) == 1
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer')) == 1


def test_cross_tenant_recurring_access_and_run_fk_fail_without_side_effects(engine, queue_schema):
    from fastapi import HTTPException
    from app.reminder_service import owned_schedule

    local_time = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%H:%M")
    rule = {"reminder_text": "PRIVATE PERIODIC TEXT", "mode": "DAILY",
            "timezone": "UTC", "local_time": local_time}
    with Session(engine, expire_on_commit=False) as db:
        tenant_a, _, owner_a = seed(db)
        tenant_b, _, owner_b = seed(db)
        dispatcher = PgQueuerBackgroundJobDispatcher(db, schema=queue_schema)
        schedule_a = ReminderService.create_recurring(
            db, tenant_a.tenant_id, owner_a.membership_id, rule, dispatcher)
        schedule_b = ReminderService.create_recurring(
            db, tenant_b.tenant_id, owner_b.membership_id, rule, dispatcher)
        tenant_a_id, tenant_b_id = tenant_a.tenant_id, tenant_b.tenant_id
        owner_b_id = owner_b.membership_id
        schedule_a_id, schedule_b_id = schedule_a.reminder_id, schedule_b.reminder_id
        assert schedule_a.next_run_at == schedule_b.next_run_at
        due = schedule_a.next_run_at
        db.commit()

    with Session(engine) as db:
        baseline_runs = db.scalar(text("SELECT count(*) FROM reminder_runs WHERE reminder_id IN (:a,:b)"),
                                  {"a": schedule_a_id, "b": schedule_b_id})
        baseline_queue = db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer'))
        assert baseline_runs == baseline_queue == 2

        for forbidden in (
            lambda: owned_schedule(db, tenant_b_id, owner_b_id, schedule_a_id),
            lambda: ReminderService.run_now(db, tenant_b_id, owner_b_id, schedule_a_id,
                uuid4(), PgQueuerBackgroundJobDispatcher(db, schema=queue_schema)),
            lambda: ReminderService.set_enabled(db, tenant_b_id, owner_b_id, schedule_a_id,
                False, PgQueuerBackgroundJobDispatcher(db, schema=queue_schema)),
        ):
            with pytest.raises(HTTPException) as denied:
                forbidden()
            assert denied.value.status_code == 404
            db.rollback()

        with pytest.raises(IntegrityError):
            with db.begin_nested():
                db.add(ReminderRun(tenant_id=tenant_b_id, reminder_id=schedule_a_id,
                    trigger="SCHEDULED", idempotency_key=str(uuid4()), scheduled_for=due))
                db.flush()

        assert db.scalar(text("SELECT count(*) FROM reminder_runs WHERE reminder_id IN (:a,:b)"),
                         {"a": schedule_a_id, "b": schedule_b_id}) == baseline_runs
        assert db.scalar(select(Event).where(Event.tenant_id.in_((tenant_a_id, tenant_b_id)),
                                              Event.event_type == "reminder.run_succeeded")) is None
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer')) == baseline_queue
        assert db.get(ReminderSchedule, schedule_a_id).enabled is True
        assert db.get(ReminderSchedule, schedule_b_id).enabled is True
        assert db.get(ReminderSchedule, schedule_a_id).next_run_at == due
        assert db.get(ReminderSchedule, schedule_b_id).next_run_at == due


def test_started_t1_completion_keeps_reenabled_existing_t2_run_and_queue(engine, queue_schema, monkeypatch):
    from app import reminder_service as service

    local_time = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%H:%M")
    with Session(engine, expire_on_commit=False) as db:
        tenant, _, owner = seed(db)
        schedule = ReminderService.create_recurring(db, tenant.tenant_id, owner.membership_id,
            {"reminder_text": "PRIVATE PERIODIC TEXT", "mode": "DAILY", "timezone": "UTC",
             "local_time": local_time}, PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        current = db.scalar(select(ReminderRun).where(ReminderRun.reminder_id == schedule.reminder_id))
        current.started_at = datetime.now(timezone.utc)
        current.execution_attempt = 1
        payload = ReminderPayload(tenant.tenant_id, schedule.reminder_id, current.run_id)
        owner_id, t1 = owner.membership_id, current.scheduled_for
        db.commit()
    with Session(engine) as db:
        dispatcher = PgQueuerBackgroundJobDispatcher(db, schema=queue_schema)
        ReminderService.set_enabled(db, payload.tenant_id, owner_id, payload.reminder_id, False, dispatcher)
        ReminderService.set_enabled(db, payload.tenant_id, owner_id, payload.reminder_id, True, dispatcher)
        db.commit()
        runs = db.scalars(select(ReminderRun).where(ReminderRun.reminder_id == payload.reminder_id,
            ReminderRun.trigger == "SCHEDULED").order_by(ReminderRun.scheduled_for)).all()
        assert len(runs) == 2 and runs[0].status == runs[1].status == "PENDING"
        t2_id, t2 = runs[1].run_id, runs[1].scheduled_for
        assert t2 == t1 + timedelta(days=1)
        future_queue_before = db.execute(text(f'SELECT id, execute_after, payload FROM "{queue_schema}".pgqueuer '
            "WHERE dedupe_key=:key"), {"key": str(t2_id)}).one()

    class T1DueClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (t1 + timedelta(seconds=1)).astimezone(tz or timezone.utc)

    integrity_failure = False
    with monkeypatch.context() as patch:
        patch.setattr(service, "datetime", T1DueClock)
        try:
            processor = ReminderProcessor(sessionmaker(engine),
                lambda db: PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
            processor.process(payload)
            processor.process(payload)
        except IntegrityError:
            integrity_failure = True
    with Session(engine) as db:
        current = db.get(ReminderRun, payload.run_id)
        next_run = db.get(ReminderRun, t2_id)
        next_at = db.get(ReminderSchedule, payload.reminder_id).next_run_at
        run_count = db.scalar(text("SELECT count(*) FROM reminder_runs WHERE reminder_id=:rid"),
                              {"rid": payload.reminder_id})
        events = db.scalars(select(Event).where(Event.resource_id == str(payload.reminder_id),
                                                Event.event_type == "reminder.run_succeeded")).all()
        event_count = len(events)
        queue_count = db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer WHERE dedupe_key=:key'),
                                {"key": str(t2_id)})
        future_queue_after = db.execute(text(f'SELECT id, execute_after, payload FROM "{queue_schema}".pgqueuer '
            "WHERE dedupe_key=:key"), {"key": str(t2_id)}).one()
        assert (not integrity_failure and current.status == "SUCCEEDED" and event_count == 1
                and next_run.status == "PENDING" and next_run.scheduled_for == t2
                and next_at == t2 and run_count == 2 and queue_count == 1
                and future_queue_after == future_queue_before
                and events[0].payload["run_id"] == str(payload.run_id)
                and events[0].payload["run_id"] != str(t2_id)), (
                    f"integrity_failure={integrity_failure} current={current.status} "
                    f"event_count={event_count} next_at={next_at} t2={t2} "
                    f"next_run={next_run.status} run_count={run_count} queue_count={queue_count} "
                    f"future_queue_identity_unchanged={future_queue_after == future_queue_before}")


def test_late_started_t1_completion_does_not_overwrite_reenabled_future_next(engine, queue_schema, monkeypatch):
    from app import reminder_service as service

    local_time = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%H:%M")
    with Session(engine, expire_on_commit=False) as db:
        tenant, _, owner = seed(db)
        schedule = ReminderService.create_recurring(db, tenant.tenant_id, owner.membership_id,
            {"reminder_text": "PRIVATE PERIODIC TEXT", "mode": "DAILY", "timezone": "UTC",
             "local_time": local_time}, PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        current = db.scalar(select(ReminderRun).where(ReminderRun.reminder_id == schedule.reminder_id))
        current.started_at = datetime.now(timezone.utc)
        current.execution_attempt = 1
        payload = ReminderPayload(tenant.tenant_id, schedule.reminder_id, current.run_id)
        owner_id, t1 = owner.membership_id, current.scheduled_for
        db.commit()
    with Session(engine) as db:
        ReminderService.set_enabled(db, payload.tenant_id, owner_id, payload.reminder_id,
            False, PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        db.commit()

    class AfterT2Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (t1 + timedelta(days=1, seconds=1)).astimezone(tz or timezone.utc)

    with monkeypatch.context() as patch, Session(engine) as db:
        patch.setattr(service, "datetime", AfterT2Clock)
        ReminderService.set_enabled(db, payload.tenant_id, owner_id, payload.reminder_id,
            True, PgQueuerBackgroundJobDispatcher(db, schema=queue_schema))
        db.commit()
        next_run = db.scalar(select(ReminderRun).where(ReminderRun.reminder_id == payload.reminder_id,
            ReminderRun.trigger == "SCHEDULED", ReminderRun.run_id != payload.run_id))
        t3_id, t3 = next_run.run_id, next_run.scheduled_for
        assert t3 == t1 + timedelta(days=2)
        future_queue_before = db.execute(text(f'SELECT id, execute_after, payload FROM "{queue_schema}".pgqueuer '
            "WHERE dedupe_key=:key"), {"key": str(t3_id)}).one()
        processor = ReminderProcessor(sessionmaker(engine),
            lambda session: PgQueuerBackgroundJobDispatcher(session, schema=queue_schema))
        processor.process(payload)
        processor.process(payload)
    with Session(engine) as db:
        current = db.get(ReminderRun, payload.run_id)
        next_run = db.get(ReminderRun, t3_id)
        next_at = db.get(ReminderSchedule, payload.reminder_id).next_run_at
        run_count = db.scalar(text("SELECT count(*) FROM reminder_runs WHERE reminder_id=:rid"),
                              {"rid": payload.reminder_id})
        events = db.scalars(select(Event).where(Event.resource_id == str(payload.reminder_id),
                                                Event.event_type == "reminder.run_succeeded")).all()
        event_count = len(events)
        queue_count = db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer WHERE dedupe_key=:key'),
                                {"key": str(t3_id)})
        future_queue_after = db.execute(text(f'SELECT id, execute_after, payload FROM "{queue_schema}".pgqueuer '
            "WHERE dedupe_key=:key"), {"key": str(t3_id)}).one()
        assert (current.status == "SUCCEEDED" and event_count == 1
                and next_run.status == "PENDING" and next_run.scheduled_for == t3
                and next_at == t3 and run_count == 2 and queue_count == 1
                and future_queue_after == future_queue_before
                and events[0].payload["run_id"] == str(payload.run_id)
                and events[0].payload["run_id"] != str(t3_id)), (
                    f"current={current.status} event_count={event_count} next_at={next_at} "
                    f"t3={t3} next_run={next_run.status} run_count={run_count} queue_count={queue_count} "
                    f"future_queue_identity_unchanged={future_queue_after == future_queue_before}")
