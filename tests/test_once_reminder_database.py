import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.engine import make_url
from fastapi import HTTPException
from pgqueuer.adapters.persistence.qb import QueryBuilderEnvironment
from pgqueuer.domain.settings import DBSettings

if os.getenv("RUN_DATABASE_INTEGRATION") != "1" or not os.getenv("REMINDER_TEST_DATABASE_URL"):
    pytest.skip("requires isolated PostgreSQL", allow_module_level=True)

from app.models import Event, ReminderRun, ReminderSchedule, Tenant, TenantMembership, User
from app.reminder_service import ReminderCreate, ReminderPayload, ReminderProcessor, ReminderService
from app.pgqueuer_runtime import PgQueuerBackgroundJobDispatcher


@pytest.fixture(scope="module")
def engine():
    url = os.environ["REMINDER_TEST_DATABASE_URL"]
    parsed = make_url(url)
    assert parsed.drivername == "postgresql+psycopg"
    assert parsed.host in {"127.0.0.1", "localhost"} and parsed.port is not None
    assert parsed.username == "reminder145" and parsed.database == "reminder145"
    engine = create_engine(url)
    with engine.connect() as db:
        assert db.scalar(text("select current_database()")) == "reminder145"
    with engine.begin() as db:
        if db.scalar(text("select to_regclass('aibox_queue.pgqueuer')")) is None:
            db.exec_driver_sql(QueryBuilderEnvironment(settings=DBSettings(db_schema="aibox_queue")).build_install_query())
    yield engine
    engine.dispose()


def seed(db):
    tenant = Tenant(name="Reminder test")
    user = User(primary_display_name="測試")
    db.add_all([tenant, user]); db.flush()
    membership = TenantMembership(tenant_id=tenant.tenant_id, user_id=user.user_id)
    db.add(membership); db.flush()
    return tenant, user, membership


def create(db, tenant, member):
    return ReminderService.create(db, tenant.tenant_id, member.membership_id,
        ReminderCreate(reminder_text="PRIVATE TEXT", scheduled_for=datetime.now(timezone.utc) + timedelta(seconds=60)),
        PgQueuerBackgroundJobDispatcher(db))


def test_rollback_schedule_run_and_queue(engine):
    with Session(engine) as db:
        tenant, _, member = seed(db)
        schedule = create(db, tenant, member)
        rid = schedule.reminder_id
        assert len(ReminderService.runs(db, tenant.tenant_id, member.membership_id, rid)) == 1
        assert db.scalar(text("select count(*) from aibox_queue.pgqueuer where entrypoint='aibox.reminder_run.v1'")) >= 1
        db.rollback()
    with Session(engine) as db:
        assert db.get(ReminderSchedule, rid) is None
        assert db.scalar(select(ReminderRun).where(ReminderRun.reminder_id == rid)) is None
        assert db.scalar(text("select count(*) from aibox_queue.pgqueuer where convert_from(payload, 'UTF8') like :rid"), {"rid": "%" + str(rid) + "%"}) == 0


def test_same_key_manual_original_schedule_and_replay(engine):
    with Session(engine, expire_on_commit=False) as db:
        tenant, _, member = seed(db)
        schedule = create(db, tenant, member)
        due = schedule.scheduled_for
        scheduled = ReminderService.runs(db, tenant.tenant_id, member.membership_id, schedule.reminder_id)[0]
        db.commit()
        dispatcher = PgQueuerBackgroundJobDispatcher(db)
        key = uuid4()
        manual = ReminderService.run_now(db, tenant.tenant_id, member.membership_id, schedule.reminder_id, key, dispatcher)
        db.commit()
        assert ReminderService.run_now(db, tenant.tenant_id, member.membership_id, schedule.reminder_id, key, dispatcher).run_id == manual.run_id
        second = ReminderService.run_now(db, tenant.tenant_id, member.membership_id, schedule.reminder_id, uuid4(), dispatcher)
        assert second.run_id != manual.run_id
        db.commit()
        assert schedule.scheduled_for == due and scheduled.trigger == "SCHEDULED"
        another = create(db, tenant, member); db.commit()
        with pytest.raises(HTTPException) as conflict:
            ReminderService.run_now(db, tenant.tenant_id, member.membership_id, another.reminder_id, key, dispatcher)
        assert conflict.value.status_code == 409
        db.rollback()
        payload = ReminderPayload(tenant.tenant_id, schedule.reminder_id, manual.run_id)
    processor = ReminderProcessor(sessionmaker(engine))
    processor.process(payload); processor.process(payload)
    with Session(engine) as db:
        result = db.get(ReminderRun, payload.run_id)
        assert result.status == "SUCCEEDED" and result.execution_attempt == 1
        assert db.get(ReminderSchedule, payload.reminder_id).status == "SCHEDULED"
        events = db.scalars(select(Event).where(Event.resource_id == str(payload.reminder_id))).all()
        assert len(events) == 1
        assert set(events[0].payload) == {"reminder_id", "run_id", "trigger"}
        assert "PRIVATE" not in str(events[0].payload)


@pytest.mark.parametrize("disable", ["tenant", "user", "membership"])
def test_disabled_owner_fails_without_success_event(engine, disable):
    with Session(engine, expire_on_commit=False) as db:
        tenant, user, member = seed(db)
        schedule = create(db, tenant, member)
        run = ReminderService.run_now(db, tenant.tenant_id, member.membership_id, schedule.reminder_id, uuid4(), PgQueuerBackgroundJobDispatcher(db))
        if disable == "tenant": tenant.status = "DISABLED"
        if disable == "user": user.status = "DISABLED"
        if disable == "membership": member.membership_status = "DISABLED"
        db.commit()
        payload = ReminderPayload(tenant.tenant_id, schedule.reminder_id, run.run_id)
    ReminderProcessor(sessionmaker(engine)).process(payload)
    with Session(engine) as db:
        assert db.get(ReminderRun, payload.run_id).status == "FAILED"
        assert db.get(ReminderRun, payload.run_id).error_code == "REMINDER:OWNER_INACTIVE"
        assert db.scalar(select(Event).where(Event.resource_id == str(payload.reminder_id))) is None


def test_tenant_constraints_own_only_and_early_payload(engine):
    with Session(engine, expire_on_commit=False) as db:
        ta, _, ma = seed(db); tb, _, mb = seed(db)
        schedule = create(db, ta, ma)
        scheduled = ReminderService.runs(db, ta.tenant_id, ma.membership_id, schedule.reminder_id)[0]
        db.commit()
        with pytest.raises(HTTPException): ReminderService.runs(db, tb.tenant_id, mb.membership_id, schedule.reminder_id)
        db.rollback()
        other = TenantMembership(tenant_id=ta.tenant_id, user_id=uuid4())
        schedule.owner_membership_id = mb.membership_id
        with pytest.raises(IntegrityError): db.flush()
        db.rollback()
        invalid = ReminderRun(tenant_id=tb.tenant_id, reminder_id=schedule.reminder_id, trigger="MANUAL", idempotency_key=str(uuid4()), scheduled_for=datetime.now(timezone.utc))
        db.add(invalid)
        with pytest.raises(IntegrityError): db.flush()
        db.rollback()
        payload = ReminderPayload(ta.tenant_id, schedule.reminder_id, scheduled.run_id)
        foreign_payload = ReminderPayload(tb.tenant_id, schedule.reminder_id, scheduled.run_id)
    processor = ReminderProcessor(sessionmaker(engine))
    with pytest.raises(RuntimeError, match="NOT_DUE"): processor.process(payload)
    processor.process(foreign_payload)
    with Session(engine) as db:
        assert db.get(ReminderRun, payload.run_id).status == "PENDING"


def test_real_api_identity_own_scope_and_uuid_header(engine, monkeypatch):
    import asyncio
    import json
    from app.main import app, resolve_identity_context
    from app.db import get_db
    class Client:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def get(self, path): return self.call("GET", path)
        def post(self, path, **kwargs): return self.call("POST", path, **kwargs)
        def call(self, method, path, *, json=None, headers=None):
            import json as codec
            async def invoke():
                sent = []
                async def receive():
                    return {"type": "http.request", "body": codec.dumps(json).encode() if json is not None else b"", "more_body": False}
                async def send(value): sent.append(value)
                await app({"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                    "http_version": "1.1", "method": method, "scheme": "http", "path": path,
                    "raw_path": path.encode(), "root_path": "", "query_string": b"",
                    "headers": [(b"content-type", b"application/json")] + [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
                    "client": ("127.0.0.1", 1234), "server": ("gateway", 80)}, receive, send)
                body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
                return SimpleNamespace(status_code=next(m["status"] for m in sent if m["type"] == "http.response.start"),
                    text=body.decode(), json=lambda: codec.loads(body))
            return asyncio.run(invoke())
    with Session(engine, expire_on_commit=False) as db:
        tenant, user, owner = seed(db)
        other_user = User(primary_display_name="其他管理員")
        db.add(other_user); db.flush()
        other = TenantMembership(tenant_id=tenant.tenant_id, user_id=other_user.user_id)
        db.add(other); db.commit()
        app.dependency_overrides[get_db] = lambda: db
        with Client() as client:
            assert client.get("/api/v1/reminders").status_code == 401
            current = SimpleNamespace(tenant=tenant, user=user, membership=owner, roles=["TENANT_ADMIN"])
            app.dependency_overrides[resolve_identity_context] = lambda: current
            response = client.post("/api/v1/reminders", json={"reminder_text": "PRIVATE API TEXT", "scheduled_for": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()})
            assert response.status_code == 201, response.text
            rid = response.json()["reminder_id"]
            assert response.json()["timezone"] == "Asia/Taipei"
            assert len(client.get("/api/v1/reminders").json()) == 1
            original = client.get(f"/api/v1/reminders/{rid}/runs").json()
            assert len(original) == 1
            from app import reminder_service as service
            before = [db.scalar(text(f"select count(*) from {table}")) for table in ("reminder_schedules", "reminder_runs", "aibox_queue.pgqueuer")]
            expires = datetime.now(timezone.utc) + timedelta(seconds=1)
            real_owner = service.require_owner
            class AdmissionClock(datetime):
                @classmethod
                def now(cls, tz=None): return expires + timedelta(seconds=1)
            def owner_wait(*args):
                result = real_owner(*args)
                monkeypatch.setattr(service, "datetime", AdmissionClock)
                return result
            with monkeypatch.context() as patch:
                patch.setattr(service, "require_owner", owner_wait)
                expired = client.post("/api/v1/reminders", json={"reminder_text": "PRIVATE EXPIRED INPUT", "scheduled_for": expires.isoformat()})
                assert expired.status_code == 422, expired.text
                assert "PRIVATE" not in expired.text and "scheduled_for" not in expired.text
            monkeypatch.setattr(service, "datetime", datetime)
            after = [db.scalar(text(f"select count(*) from {table}")) for table in ("reminder_schedules", "reminder_runs", "aibox_queue.pgqueuer")]
            assert after == before
            assert client.post(f"/api/v1/reminders/{rid}/run-now", headers={"Idempotency-Key": "invalid"}).status_code == 422
            headers = {"Idempotency-Key": str(uuid4())}
            first = client.post(f"/api/v1/reminders/{rid}/run-now", headers=headers)
            assert first.status_code == 200, first.text
            assert client.post(f"/api/v1/reminders/{rid}/run-now", headers=headers).json()["run_id"] == first.json()["run_id"]
            current.membership, current.user = other, other_user
            assert client.get("/api/v1/reminders").json() == []
            assert client.get(f"/api/v1/reminders/{rid}/runs").status_code == 404
            assert client.post(f"/api/v1/reminders/{rid}/run-now", headers=headers).status_code == 404
        app.dependency_overrides.clear()


def test_real_queue_due_restart_ack_and_product_fence(engine):
    import asyncio
    import time
    import psycopg
    from pgqueuer import PgQueuer
    from pgqueuer.adapters.drivers.psycopg import PsycopgDriver
    from pgqueuer.adapters.persistence.qb import QueryQueueBuilder, QuerySchedulerBuilder
    from pgqueuer.queries import Queries
    from pgqueuer.types import QueueExecutionMode
    from app.reminder_service import register_reminder_entrypoint
    schema = "reminder145_" + uuid4().hex
    settings = DBSettings(db_schema=schema)
    with engine.begin() as db:
        db.exec_driver_sql(QueryBuilderEnvironment(settings=settings).build_install_query())
    try:
        with Session(engine, expire_on_commit=False) as db:
            tenant, _, owner = seed(db)
            schedule = ReminderService.create(db, tenant.tenant_id, owner.membership_id,
                ReminderCreate(reminder_text="PRIVATE QUEUE TEXT", scheduled_for=datetime.now(timezone.utc) + timedelta(seconds=2)),
                PgQueuerBackgroundJobDispatcher(db, schema=schema))
            run = ReminderService.runs(db, tenant.tenant_id, owner.membership_id, schedule.reminder_id)[0]
            payload = ReminderPayload(tenant.tenant_id, schedule.reminder_id, run.run_id)
            due = schedule.scheduled_for
            db.commit()
        async def drain(before_due=False):
            connection = await psycopg.AsyncConnection.connect(engine.url.set(drivername="postgresql").render_as_string(hide_password=False), autocommit=True)
            try:
                driver = PsycopgDriver(connection)
                observed = asyncio.Event()
                batches = []
                class ObservedQueries(Queries):
                    async def dequeue(self, *args, **kwargs):
                        jobs = await super().dequeue(*args, **kwargs)
                        batches.append(jobs); observed.set()
                        return jobs
                queries = ObservedQueries(driver=driver, qbe=QueryBuilderEnvironment(settings=settings),
                    qbq=QueryQueueBuilder(settings=settings), qbs=QuerySchedulerBuilder(settings=settings))
                queue = PgQueuer(driver, channel=settings.channel, queries=queries)
                register_reminder_entrypoint(queue, ReminderProcessor(sessionmaker(engine)))
                async with driver:
                    task = asyncio.create_task(queue.qm.run(mode=QueueExecutionMode.drain,
                        dequeue_timeout=timedelta(milliseconds=20), log_aggregation_interval=timedelta(0)))
                    if before_due:
                        await asyncio.wait_for(observed.wait(), 2)
                        assert batches[0] == []
                        queue.qm.shutdown.set()
                    await asyncio.wait_for(task, 10)
            finally:
                await connection.close()
        asyncio.run(drain(before_due=True))
        with Session(engine) as db:
            assert db.get(ReminderRun, payload.run_id).status == "PENDING"
        time.sleep(max(0, (due - datetime.now(timezone.utc)).total_seconds()) + 0.1)
        asyncio.run(drain())
        with Session(engine) as db:
            assert db.get(ReminderRun, payload.run_id).status == "SUCCEEDED"
            assert db.get(ReminderSchedule, payload.reminder_id).status == "COMPLETED"
            assert db.scalar(text(f'SELECT count(*) FROM "{schema}".pgqueuer')) == 0
            assert PgQueuerBackgroundJobDispatcher(db, schema=schema).enqueue_reminder(payload, execute_after=timedelta(0))
            db.commit()
        asyncio.run(drain())
        with Session(engine) as db:
            assert db.get(ReminderRun, payload.run_id).execution_attempt == 1
            assert len(db.scalars(select(Event).where(Event.resource_id == str(payload.reminder_id))).all()) == 1
            assert db.scalar(text(f'SELECT count(*) FROM "{schema}".pgqueuer_log WHERE status=\'successful\'')) == 2
    finally:
        with engine.begin() as db:
            db.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture
def queue_loss_engine(engine):
    """Give startup's global pending scan a fresh, migrated Product database.

    Other cases intentionally leave invalid/future pending fixtures. They are
    not a valid startup baseline and must not enter this recovery scenario.
    """
    import subprocess
    import sys
    from pathlib import Path
    database = "reminder_queue_loss_" + uuid4().hex
    admin = engine.execution_options(isolation_level="AUTOCOMMIT")
    with admin.connect() as db:
        db.exec_driver_sql(f'CREATE DATABASE "{database}"')
    isolated = create_engine(engine.url.set(database=database))
    try:
        env = dict(os.environ, POSTGRES_HOST=engine.url.host,
            POSTGRES_PORT=str(engine.url.port), POSTGRES_USER=engine.url.username,
            POSTGRES_DB=database)
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=Path(__file__).resolve().parents[1] / "gateway", env=env, check=True)
        yield isolated
    finally:
        isolated.dispose()
        with admin.connect() as db:
            db.exec_driver_sql(f'DROP DATABASE "{database}"')


def test_queue_loss_restores_original_pending_run(queue_loss_engine):
    """A lost derived queue row must not strand the authoritative pending Run."""
    engine = queue_loss_engine
    import asyncio
    import psycopg
    from pgqueuer import PgQueuer
    from pgqueuer.adapters.drivers.psycopg import PsycopgDriver
    from pgqueuer.adapters.persistence.qb import QueryQueueBuilder, QuerySchedulerBuilder
    from pgqueuer.queries import Queries
    from pgqueuer.types import QueueExecutionMode
    from app.reminder_service import recover_pending_reminders, register_reminder_entrypoint
    schema = "reminder169_" + uuid4().hex
    settings = DBSettings(db_schema=schema)
    with engine.begin() as db:
        db.exec_driver_sql(QueryBuilderEnvironment(settings=settings).build_install_query())
    try:
        with Session(engine, expire_on_commit=False) as db:
            tenant, _, owner = seed(db)
            schedule = ReminderService.create(db, tenant.tenant_id, owner.membership_id,
                ReminderCreate(reminder_text="QUEUE LOSS FIXTURE", scheduled_for=datetime.now(timezone.utc) + timedelta(minutes=1)),
                PgQueuerBackgroundJobDispatcher(db, schema=schema))
            run = ReminderService.runs(db, tenant.tenant_id, owner.membership_id, schedule.reminder_id)[0]
            run.scheduled_for = datetime.now(timezone.utc) - timedelta(seconds=1)
            payload = ReminderPayload(tenant.tenant_id, schedule.reminder_id, run.run_id)
            db.commit()
            assert db.scalar(text(f'SELECT count(*) FROM "{schema}".pgqueuer WHERE dedupe_key=:key'), {"key": str(run.run_id)}) == 1
            db.execute(text(f'DELETE FROM "{schema}".pgqueuer WHERE dedupe_key=:key'), {"key": str(run.run_id)})
            db.commit()
            assert db.get(ReminderRun, run.run_id).status == "PENDING"
        async def restart_and_drain():
            # Same reconstruction call as worker_factory, bound only to this test's queue.
            recover_pending_reminders(sessionmaker(engine), lambda db: PgQueuerBackgroundJobDispatcher(db, schema=schema))
            recover_pending_reminders(sessionmaker(engine), lambda db: PgQueuerBackgroundJobDispatcher(db, schema=schema))
            with Session(engine) as db:
                expected = 1 if db.get(ReminderRun, payload.run_id).status == "PENDING" else 0
                assert db.scalar(text(f'SELECT count(*) FROM "{schema}".pgqueuer WHERE dedupe_key=:key'), {"key": str(payload.run_id)}) == expected
            connection = await psycopg.AsyncConnection.connect(engine.url.set(drivername="postgresql").render_as_string(hide_password=False), autocommit=True)
            try:
                driver = PsycopgDriver(connection)
                observed = asyncio.Event()
                class ObservedQueries(Queries):
                    async def dequeue(self, *args, **kwargs):
                        jobs = await super().dequeue(*args, **kwargs)
                        observed.set()
                        return jobs
                queries = ObservedQueries(driver=driver, qbe=QueryBuilderEnvironment(settings=settings),
                    qbq=QueryQueueBuilder(settings=settings), qbs=QuerySchedulerBuilder(settings=settings))
                queue = PgQueuer(driver, channel=settings.channel, queries=queries)
                register_reminder_entrypoint(queue, ReminderProcessor(sessionmaker(engine)))
                async with driver:
                    task = asyncio.create_task(queue.qm.run(mode=QueueExecutionMode.drain,
                        dequeue_timeout=timedelta(milliseconds=20), log_aggregation_interval=timedelta(0)))
                    try:
                        await asyncio.wait_for(observed.wait(), 2)
                        async def target_terminal():
                            while True:
                                with Session(engine) as db:
                                    if db.get(ReminderRun, payload.run_id).status != "PENDING":
                                        return
                                await asyncio.sleep(0.05)
                        # Startup recovers every pending Product Run, including future
                        # work from preceding cases. Observe this Run, not global emptiness.
                        await asyncio.wait_for(target_terminal(), 8)
                    finally:
                        queue.qm.shutdown.set()
                        await asyncio.wait_for(task, 10)
            finally:
                await connection.close()
        asyncio.run(restart_and_drain())
        with Session(engine) as db:
            assert db.get(ReminderRun, payload.run_id).status == "SUCCEEDED", "Lost queue entry stranded the original pending Product Run"
            assert len(db.scalars(select(ReminderRun).where(ReminderRun.reminder_id == payload.reminder_id)).all()) == 1
            assert db.get(ReminderRun, payload.run_id).execution_attempt == 1
        asyncio.run(restart_and_drain())
        with Session(engine) as db:
            assert db.get(ReminderRun, payload.run_id).execution_attempt == 1
            assert len(db.scalars(select(Event).where(Event.resource_id == str(payload.reminder_id))).all()) == 1
    finally:
        with engine.begin() as db:
            db.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')


def test_worker_and_run_now_share_owner_first_lock_order(engine):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as ThreadEvent
    from app.reminder_service import require_owner
    with Session(engine, expire_on_commit=False) as db:
        tenant, _, owner = seed(db)
        schedule = create(db, tenant, owner)
        run = ReminderService.run_now(db, tenant.tenant_id, owner.membership_id, schedule.reminder_id,
            uuid4(), PgQueuerBackgroundJobDispatcher(db))
        db.commit()
        payload = ReminderPayload(tenant.tenant_id, schedule.reminder_id, run.run_id)
        owner_id = owner.membership_id
    worker_started = ThreadEvent()
    def worker():
        worker_started.set()
        ReminderProcessor(sessionmaker(engine)).process(payload)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with Session(engine) as db:
            db.execute(text("SET LOCAL lock_timeout = '2s'"))
            require_owner(db, payload.tenant_id, owner_id)
            future = pool.submit(worker)
            assert worker_started.wait(2)
            # The worker must wait on owner before acquiring schedule/run.
            ReminderService.run_now(db, payload.tenant_id, owner_id, payload.reminder_id,
                uuid4(), PgQueuerBackgroundJobDispatcher(db))
            db.commit()
        future.result(timeout=5)
    with Session(engine) as db:
        assert db.get(ReminderRun, payload.run_id).status == "SUCCEEDED"
