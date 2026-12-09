"""250: original PgQueuer job retry and durable Reminder Push due time."""

from __future__ import annotations

import asyncio
import base64
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from threading import Barrier

import pytest
from pgqueuer.adapters.persistence.qb import QueryBuilderEnvironment
from pgqueuer.adapters.persistence.qb import QueryQueueBuilder, QuerySchedulerBuilder
from pgqueuer import PgQueuer
from pgqueuer.adapters.drivers.psycopg import PsycopgDriver
from pgqueuer.types import QueueExecutionMode
from pgqueuer.queries import Queries
from pgqueuer.domain.settings import DBSettings
from pgqueuer.errors import RetryRequested
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
import psycopg

import app.line_messaging_adapter as messaging
from app.background_jobs import ReminderPayload
from app.models import Event, ReminderRun, ReminderSchedule, TenantMembership
from app.pgqueuer_runtime import PgQueuerBackgroundJobDispatcher
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore
from test_reminder_push_run_database import NOW, _state, case, factory


@pytest.fixture
def queue_schema(factory):
    schema = "reminder250_" + uuid.uuid4().hex
    engine = factory.kw["bind"]
    with engine.begin() as db:
        db.exec_driver_sql(QueryBuilderEnvironment(settings=DBSettings(db_schema=schema)).build_install_query())
    try:
        yield schema
    finally:
        with engine.begin() as db:
            db.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture
def sdk(factory, case, monkeypatch):
    with factory() as db:
        product_before = _state(db, case)
    key = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")
    store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider({
        "SECRETSTORE_KEY_VERSION": "v1", "SECRETSTORE_MASTER_KEY": key,
    }))
    with factory() as db:
        store.replace(db, case[0].tenant.tenant_id, case[0].token_ref, "synthetic-local-test-token")
        db.commit()
    calls = []
    responses = [200]

    class ApiClient:
        def __init__(self, configuration):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    class MessagingApi:
        def __init__(self, client):
            pass

        def push_message_with_http_info(self, request, **kwargs):
            # A separate session can lock the committed claim now: no Product
            # row lock or credential transaction spans this SDK callback.
            with factory() as db:
                row = db.execute(text(
                    "SELECT push_reserved_attempt_count FROM reminder_runs "
                    "WHERE run_id = :run FOR UPDATE NOWAIT"
                ), {"run": case[2]}).one()
                assert db.execute(text(
                    "SELECT status FROM line_channel_bindings "
                    "WHERE binding_id = :binding FOR UPDATE NOWAIT"
                ), {"binding": case[0].binding.binding_id}).one() is not None
                assert db.execute(text(
                    "SELECT status FROM secret_records "
                    "WHERE secret_id = :secret FOR UPDATE NOWAIT"
                ), {"secret": case[0].token_ref}).one() is not None
                calls.append((row[0], kwargs["x_line_retry_key"]))
                db.rollback()
            status = responses.pop(0)
            if isinstance(status, BaseException):
                raise status
            headers = {"x-line-request-id": str(uuid.uuid4())}
            if status == 409:
                headers["x-line-accepted-request-id"] = str(uuid.uuid4())
            return SimpleNamespace(status_code=status,
                headers=headers, data=None, raw_data=None)

    monkeypatch.setattr(messaging, "ApiClient", ApiClient)
    monkeypatch.setattr(messaging, "MessagingApi", MessagingApi)
    adapter = messaging.LineMessagingAdapter(
        secret_store=store, credential_session_factory=factory,
    )
    yield adapter, calls, responses
    with factory() as db:
        assert _state(db, case) == product_before


def _worker(factory, sdk, *, now=NOW):
    from app.reminder_service import ReminderPushWorker
    return ReminderPushWorker(factory, sdk[0], claim_lease=timedelta(seconds=30), clock=lambda: now)


@pytest.fixture
def delivery_sdk(factory, case, monkeypatch):
    key = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")
    store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider({
        "SECRETSTORE_KEY_VERSION": "v1", "SECRETSTORE_MASTER_KEY": key,
    }))
    with factory() as db:
        store.replace(db, case[0].tenant.tenant_id, case[0].token_ref, "synthetic-local-test-token")
        db.commit()
    calls = []
    responses = [200]

    class ApiClient:
        def __init__(self, configuration):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    class MessagingApi:
        def __init__(self, client):
            pass

        def push_message_with_http_info(self, request, **kwargs):
            with factory() as db:
                assert db.execute(text(
                    "SELECT push_reserved_attempt_count FROM reminder_runs "
                    "WHERE run_id=:run FOR UPDATE NOWAIT"
                ), {"run": case[2]}).one()[0] == 1
                assert db.execute(text(
                    "SELECT status FROM line_channel_bindings "
                    "WHERE binding_id=:binding FOR UPDATE NOWAIT"
                ), {"binding": case[0].binding.binding_id}).one() is not None
                assert db.execute(text(
                    "SELECT status FROM secret_records "
                    "WHERE secret_id=:secret FOR UPDATE NOWAIT"
                ), {"secret": case[0].token_ref}).one() is not None
                db.rollback()
            calls.append(kwargs["x_line_retry_key"])
            return SimpleNamespace(status_code=responses.pop(0),
                headers={"x-line-request-id": str(uuid.uuid4())}, data=None, raw_data=None)

    monkeypatch.setattr(messaging, "ApiClient", ApiClient)
    monkeypatch.setattr(messaging, "MessagingApi", MessagingApi)
    return messaging.LineMessagingAdapter(secret_store=store,
        credential_session_factory=factory), calls, responses


def test_delivery_processor_commits_acceptance_then_finalizes_and_replays_without_sdk(
        factory, case, delivery_sdk):
    payload = _payload(case)
    from app.reminder_service import ReminderDeliveryProcessor

    processor = ReminderDeliveryProcessor(factory, delivery_sdk[0],
        claim_lease=timedelta(seconds=30), clock=lambda: NOW)
    processor.process(payload)
    processor.process(payload)
    assert len(delivery_sdk[1]) == 1
    with factory() as db:
        assert db.get(ReminderRun, case[2]).status == "SUCCEEDED"
        assert db.query(Event).filter(Event.event_type == "reminder.run_succeeded").count() == 1


def test_accepted_queue_loss_recovery_finishes_without_sdk_or_second_job(
        factory, case, delivery_sdk, queue_schema):
    from app.reminder_service import ReminderPushActionService
    from app.line_messaging_adapter import ReminderLinePushKind, ReminderLinePushResult

    payload = _payload(case)
    with factory() as db:
        claim = ReminderPushActionService.claim(db, tenant_id=payload.tenant_id,
            reminder_id=payload.reminder_id, run_id=payload.run_id,
            now=NOW, claim_expires_at=NOW + timedelta(seconds=30))
        db.commit()
    with factory() as db:
        assert ReminderPushActionService.record_result(db, tenant_id=payload.tenant_id,
            reminder_id=payload.reminder_id, run_id=payload.run_id,
            claim_token=claim.claim_token,
            result=ReminderLinePushResult(ReminderLinePushKind.ACCEPTED), now=NOW)
        db.commit()
    from app.reminder_service import recover_pending_reminder_deliveries
    from app.pgqueuer_runtime import has_retained_reminder_job, resume_accepted_failed_reminder_job
    recover_pending_reminder_deliveries(factory,
        lambda db: PgQueuerBackgroundJobDispatcher(db, schema=queue_schema),
        has_retained_job=lambda db, item: has_retained_reminder_job(db, item, schema=queue_schema),
        resume_failed_job=lambda db, item: resume_accepted_failed_reminder_job(db, item, schema=queue_schema))
    with factory() as db:
        assert db.get(ReminderRun, case[2]).status == "SUCCEEDED"
        assert db.query(Event).filter(Event.event_type == "reminder.run_succeeded").count() == 1
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])}) == 0
    assert delivery_sdk[1] == []


@pytest.mark.parametrize("status", ["queued", "picked", "failed"])
def test_accepted_retained_job_recovery_keeps_exact_identity_and_zero_sdk(
        factory, case, delivery_sdk, queue_schema, status):
    from app.reminder_service import (ReminderDeliveryProcessor,
        ReminderPushActionService, recover_pending_reminder_deliveries)
    from app.line_messaging_adapter import ReminderLinePushKind, ReminderLinePushResult
    from app.pgqueuer_runtime import has_retained_reminder_job, resume_accepted_failed_reminder_job

    payload = _payload(case)
    with factory() as db:
        assert PgQueuerBackgroundJobDispatcher(db, schema=queue_schema).enqueue_reminder(
            payload, execute_after=timedelta(0))
        db.commit()
    with factory() as db:
        claim = ReminderPushActionService.claim(db, tenant_id=payload.tenant_id,
            reminder_id=payload.reminder_id, run_id=payload.run_id,
            now=NOW, claim_expires_at=NOW + timedelta(seconds=30))
        db.commit()
    with factory() as db:
        assert ReminderPushActionService.record_result(db, tenant_id=payload.tenant_id,
            reminder_id=payload.reminder_id, run_id=payload.run_id,
            claim_token=claim.claim_token,
            result=ReminderLinePushResult(ReminderLinePushKind.ACCEPTED), now=NOW)
        db.commit()
    with factory() as db:
        db.execute(text(f'UPDATE "{queue_schema}".pgqueuer SET status=:status '
            'WHERE dedupe_key=:key'), {"status": status, "key": str(case[2])})
        original_id = db.scalar(text(f'SELECT id FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])})
        db.commit()
    recover_pending_reminder_deliveries(factory,
        lambda db: PgQueuerBackgroundJobDispatcher(db, schema=queue_schema),
        has_retained_job=lambda db, item: has_retained_reminder_job(db, item, schema=queue_schema),
        resume_failed_job=lambda db, item: resume_accepted_failed_reminder_job(db, item, schema=queue_schema))
    with factory() as db:
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])}) == 1
        assert db.scalar(text(f'SELECT id FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])}) == original_id
        assert db.scalar(text(f'SELECT status::text FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])}) == (
                "queued" if status == "failed" else status)
    ReminderDeliveryProcessor(factory, delivery_sdk[0],
        claim_lease=timedelta(seconds=30), clock=lambda: NOW).process(payload)
    with factory() as db:
        assert db.get(ReminderRun, case[2]).status == "SUCCEEDED"
        assert db.query(Event).filter(Event.event_type == "reminder.run_succeeded").count() == 1
    assert delivery_sdk[1] == []


def test_accepted_recurring_progression_enqueues_once_in_product_transaction(
        factory, case, delivery_sdk, queue_schema):
    from app.reminder_service import ReminderAcceptedFinalizer, ReminderPushActionService
    from app.line_messaging_adapter import ReminderLinePushKind, ReminderLinePushResult

    payload = _payload(case)
    with factory() as db:
        schedule = db.get(ReminderSchedule, case[1])
        schedule.mode = "DAILY"
        schedule.local_time = "10:00"
        db.commit()
    with factory() as db:
        claim = ReminderPushActionService.claim(db, tenant_id=payload.tenant_id,
            reminder_id=payload.reminder_id, run_id=payload.run_id,
            now=NOW, claim_expires_at=NOW + timedelta(seconds=30))
        db.commit()
    with factory() as db:
        assert ReminderPushActionService.record_result(db, tenant_id=payload.tenant_id,
            reminder_id=payload.reminder_id, run_id=payload.run_id,
            claim_token=claim.claim_token,
            result=ReminderLinePushResult(ReminderLinePushKind.ACCEPTED), now=NOW)
        db.commit()
    finalizer = ReminderAcceptedFinalizer(factory,
        lambda db: PgQueuerBackgroundJobDispatcher(db, schema=queue_schema),
        clock=lambda: NOW)
    assert finalizer.process(payload) is True
    assert finalizer.process(payload) is False
    with factory() as db:
        schedule = db.get(ReminderSchedule, case[1])
        assert schedule.next_run_at > NOW
        runs = db.query(ReminderRun).filter(ReminderRun.reminder_id == case[1]).all()
        assert len(runs) == 2
        next_run = next(run for run in runs if run.run_id != case[2])
        assert next_run.scheduled_for == schedule.next_run_at
        assert db.query(Event).filter(Event.event_type == "reminder.run_succeeded").count() == 1
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(next_run.run_id)}) == 1
    assert delivery_sdk[1] == []


def test_real_pgqueuer_delivery_ack_replay_keeps_one_success_and_one_sdk(
        factory, case, delivery_sdk, queue_schema):
    from app.reminder_service import ReminderDeliveryProcessor, register_reminder_push_entrypoint

    payload = _payload(case)
    with factory() as db:
        assert PgQueuerBackgroundJobDispatcher(db, schema=queue_schema).enqueue_reminder(
            payload, execute_after=timedelta(0))
        db.commit()
    processor = ReminderDeliveryProcessor(factory, delivery_sdk[0],
        claim_lease=timedelta(seconds=30), clock=lambda: NOW)

    async def drain():
        engine = factory.kw["bind"]
        connection = await psycopg.AsyncConnection.connect(
            engine.url.set(drivername="postgresql").render_as_string(hide_password=False),
            autocommit=True)
        try:
            settings = DBSettings(db_schema=queue_schema)
            driver = PsycopgDriver(connection)
            queries = Queries(driver=driver,
                qbe=QueryBuilderEnvironment(settings=settings),
                qbq=QueryQueueBuilder(settings=settings),
                qbs=QuerySchedulerBuilder(settings=settings))
            queue = PgQueuer(driver, channel=settings.channel, queries=queries)
            register_reminder_push_entrypoint(queue, processor)
            async with driver:
                task = asyncio.create_task(queue.qm.run(mode=QueueExecutionMode.drain,
                    dequeue_timeout=timedelta(milliseconds=20),
                    log_aggregation_interval=timedelta(0)))
                try:
                    for _ in range(240):
                        with factory() as db:
                            terminal = db.get(ReminderRun, case[2]).status == "SUCCEEDED"
                            retained = db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer '
                                'WHERE dedupe_key=:key'), {"key": str(case[2])})
                        if terminal and retained == 0:
                            return
                        await asyncio.sleep(0.05)
                    pytest.fail("real PgQueuer did not ACK the accepted Reminder job")
                finally:
                    queue.qm.shutdown.set()
                    await asyncio.wait_for(task, 10)
        finally:
            await connection.close()

    asyncio.run(drain())
    processor.process(payload)
    with factory() as db:
        assert db.query(Event).filter(Event.event_type == "reminder.run_succeeded").count() == 1
    assert len(delivery_sdk[1]) == 1


@pytest.mark.parametrize("status, retry", [(400, False), (500, True)])
def test_nonaccepted_delivery_never_emits_success_or_next(factory, case, delivery_sdk,
                                                            status, retry):
    from app.reminder_service import ReminderDeliveryProcessor

    delivery_sdk[2][:] = [status]
    processor = ReminderDeliveryProcessor(factory, delivery_sdk[0],
        claim_lease=timedelta(seconds=30), clock=lambda: NOW)
    if retry:
        with pytest.raises(RetryRequested):
            processor.process(_payload(case))
    else:
        processor.process(_payload(case))
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.status == "PENDING"
        assert db.get(ReminderSchedule, case[1]).next_run_at == NOW - timedelta(minutes=1)
        assert db.query(Event).filter(Event.event_type == "reminder.run_succeeded").count() == 0
    assert len(delivery_sdk[1]) == 1


def _payload(case):
    return ReminderPayload(case[0].tenant.tenant_id, case[1], case[2])


def _has_retained_job(db, payload, *, schema):
    from app.reminder_service import REMINDER_ENTRYPOINT

    return db.scalar(text(f'SELECT EXISTS (SELECT 1 FROM "{schema}".pgqueuer '
        'WHERE entrypoint=:entrypoint AND dedupe_key=:key '
        "AND status IN ('queued', 'picked', 'failed'))"),
        {"entrypoint": REMINDER_ENTRYPOINT, "key": str(payload.run_id)})


def _recover(factory, schema):
    from app.reminder_service import recover_pending_reminder_pushes

    recover_pending_reminder_pushes(factory,
        lambda db: PgQueuerBackgroundJobDispatcher(db, schema=schema),
        has_retained_job=lambda db, payload: _has_retained_job(db, payload, schema=schema))


def test_sdk_sees_committed_claim_and_acceptance_replay_sends_once(factory, case, sdk):
    before = None
    with factory() as db:
        before = _state(db, case)
    worker = _worker(factory, sdk)
    worker.process(_payload(case))
    worker.process(_payload(case))
    assert len(sdk[1]) == 1 and sdk[1][0][0] == 1
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_attempt_history[-1]["reconciliation_status"] == "ACCEPTED"
        assert _state(db, case) == before


def test_unknown_retries_original_job_from_persistent_one_then_five_minute_due(factory, case, sdk):
    sdk[2][:] = [500, 500, 500]
    payload = _payload(case)
    with factory() as db:
        before = _state(db, case)
    for count, now, delay in (
        (1, NOW, timedelta(minutes=1)),
        (2, NOW + timedelta(minutes=1), timedelta(minutes=5)),
    ):
        worker = _worker(factory, sdk, now=now)
        with pytest.raises(RetryRequested) as caught:
            worker.process(payload)
        assert caught.value.delay == delay
        with factory() as db:
            run = db.get(ReminderRun, case[2])
            assert run.push_reserved_attempt_count == count
            assert run.push_next_attempt_at == now + delay
            assert _state(db, case) == before
        with pytest.raises(RetryRequested) as early:
            _worker(factory, sdk, now=now + timedelta(seconds=1)).process(payload)
        assert early.value.delay > timedelta(0)
        assert len(sdk[1]) == count
    _worker(factory, sdk, now=NOW + timedelta(minutes=6)).process(payload)
    assert len(sdk[1]) == 3
    assert len({key for _, key in sdk[1]}) == 1
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 3
        assert run.push_attempt_history[-1]["reconciliation_status"] == "RETRY_EXHAUSTED"
        assert _state(db, case) == before


def test_active_claim_defers_original_job_without_second_sdk_or_reservation(factory, case, sdk):
    from app.reminder_service import ReminderPushActionService

    payload = _payload(case)
    with factory() as db:
        claim = ReminderPushActionService.claim(db, tenant_id=payload.tenant_id,
            reminder_id=payload.reminder_id, run_id=payload.run_id,
            now=NOW, claim_expires_at=NOW + timedelta(seconds=30))
        db.commit()
    with pytest.raises(RetryRequested) as caught:
        _worker(factory, sdk, now=NOW + timedelta(seconds=2)).process(payload)
    assert caught.value.delay >= timedelta(seconds=28)
    assert sdk[1] == []
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_claim_token == claim.claim_token
        assert run.push_reserved_attempt_count == 1


def test_recovery_keeps_same_run_and_dedupes_two_recoveries(factory, case, queue_schema):
    payload = _payload(case)
    factory_for_queue = lambda db: PgQueuerBackgroundJobDispatcher(db, schema=queue_schema)
    with factory() as db:
        assert factory_for_queue(db).enqueue_reminder(payload, execute_after=timedelta(0))
        db.commit()
    _recover(factory, queue_schema)
    _recover(factory, queue_schema)
    with factory() as db:
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])}) == 1
        assert db.query(ReminderRun).filter(ReminderRun.reminder_id == case[1]).count() == 1
        assert db.query(Event).filter(Event.resource_id == str(case[1])).count() == 0


def test_two_real_workers_same_run_have_one_claim_and_one_sdk(factory, case, sdk):
    barrier = Barrier(2)
    payload = _payload(case)

    def race(_):
        barrier.wait()
        try:
            _worker(factory, sdk).process(payload)
        except RetryRequested:
            pass

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(race, range(2)))
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 1
        assert len(run.push_attempt_history) == 1
        assert run.push_attempt_history[0]["reconciliation_status"] == "ACCEPTED"
    assert len(sdk[1]) == 1


def test_worker_postcommit_schedule_disable_records_only_action_rejection(factory, case, sdk):
    from app.reminder_service import ReminderPushWorker

    payload = _payload(case)
    with factory() as db:
        before = _state(db, case)
    calls = 0

    def interposed_factory():
        nonlocal calls
        calls += 1
        if calls == 2:
            with factory() as db:
                db.get(ReminderSchedule, case[1]).enabled = False
                db.commit()
        return factory()

    ReminderPushWorker(interposed_factory, sdk[0], claim_lease=timedelta(seconds=30),
        clock=lambda: NOW).process(payload)
    assert sdk[1] == []
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 1
        assert run.push_attempt_history[-1]["reconciliation_status"] == "REJECTED"
        assert _state(db, case) == before


def test_fresh_engine_reuses_frozen_key_body_history_and_due(factory, case, sdk):
    from app.line_messaging_adapter import LineMessagingAdapter
    from app.reminder_service import ReminderPushWorker

    sdk[2][:] = [500, 200]
    payload = _payload(case)
    with pytest.raises(RetryRequested):
        _worker(factory, sdk).process(payload)
    with factory() as db:
        first = db.get(ReminderRun, case[2])
        original_facts = dict(first.push_action_facts)
        original_history = list(first.push_attempt_history)
        assert first.push_next_attempt_at == NOW + timedelta(minutes=1)
        db.get(ReminderSchedule, case[1]).reminder_text = "PRIVATE LATER EDIT"
        db.commit()
    engine = create_engine(factory.kw["bind"].url)
    fresh = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    try:
        restarted_adapter = LineMessagingAdapter(
            secret_store=sdk[0]._secret_store, credential_session_factory=fresh)
        ReminderPushWorker(fresh, restarted_adapter, claim_lease=timedelta(seconds=30),
            clock=lambda: NOW + timedelta(minutes=1)).process(payload)
    finally:
        engine.dispose()
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_action_facts == original_facts
        assert run.push_attempt_history[0] == original_history[0]
        assert len(run.push_attempt_history) == 2
        assert run.push_attempt_history[-1]["reconciliation_status"] == "ACCEPTED"
    assert len(sdk[1]) == 2 and sdk[1][0][1] == sdk[1][1][1]


@pytest.mark.parametrize("status, expected", [
    (200, "ACCEPTED"), (409, "ACCEPTED"), (400, "REJECTED"),
    (401, "REJECTED"), (403, "REJECTED"), (429, "REJECTED"),
])
def test_typed_terminal_replay_never_calls_sdk_twice(factory, case, sdk, status, expected):
    sdk[2][:] = [status]
    worker = _worker(factory, sdk)
    worker.process(_payload(case))
    worker.process(_payload(case))
    assert len(sdk[1]) == 1
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_attempt_history[-1]["reconciliation_status"] == expected
        assert run.push_reserved_attempt_count == 1


def test_crash_after_claim_commit_before_sdk_defers_then_reclaims(factory, case, sdk):
    from app.reminder_service import ReminderPushActionService

    payload = _payload(case)
    with factory() as db:
        claim = ReminderPushActionService.claim(db, tenant_id=payload.tenant_id,
            reminder_id=payload.reminder_id, run_id=payload.run_id,
            now=NOW, claim_expires_at=NOW + timedelta(seconds=30))
        db.commit()
    with pytest.raises(RetryRequested):
        _worker(factory, sdk, now=NOW + timedelta(seconds=1)).process(payload)
    assert sdk[1] == []
    _worker(factory, sdk, now=NOW + timedelta(seconds=31)).process(payload)
    assert len(sdk[1]) == 1
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 2
        assert run.push_attempt_history[0]["finished_at"] is None
        assert run.push_attempt_history[-1]["reconciliation_status"] == "ACCEPTED"
        assert run.push_action_facts["retry_key"] == str(claim.request.retry_key)


def test_crash_after_sdk_before_result_commit_reclaims_same_key(factory, case, sdk):
    sdk[2][:] = [SystemExit(7), 200]
    payload = _payload(case)
    with pytest.raises(SystemExit):
        _worker(factory, sdk).process(payload)
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 1
        assert run.push_attempt_history[0]["finished_at"] is None
    with pytest.raises(RetryRequested):
        _worker(factory, sdk, now=NOW + timedelta(seconds=1)).process(payload)
    _worker(factory, sdk, now=NOW + timedelta(seconds=31)).process(payload)
    assert len(sdk[1]) == 2 and sdk[1][0][1] == sdk[1][1][1]


def test_result_commit_before_retry_exception_recovers_from_due(factory, case, sdk):
    sdk[2][:] = [500, 200]
    payload = _payload(case)
    with pytest.raises(RetryRequested):
        _worker(factory, sdk).process(payload)
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_next_attempt_at == NOW + timedelta(minutes=1)
    with pytest.raises(RetryRequested):
        _worker(factory, sdk, now=NOW + timedelta(seconds=10)).process(payload)
    _worker(factory, sdk, now=NOW + timedelta(minutes=1)).process(payload)
    assert len(sdk[1]) == 2


def test_picked_job_skip_and_queue_loss_recover_same_run_due(factory, case, sdk, queue_schema):
    now = datetime.now(timezone.utc)
    sdk[2][:] = [500]
    with pytest.raises(RetryRequested):
        _worker(factory, sdk, now=now).process(_payload(case))
    _recover(factory, queue_schema)
    with factory() as db:
        first = db.execute(text(f'SELECT id, execute_after FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])}).one()
        assert timedelta(seconds=0) < first.execute_after - now <= timedelta(seconds=65)
        db.execute(text(f'UPDATE "{queue_schema}".pgqueuer SET status=\'picked\' WHERE id=:id'),
            {"id": first.id})
        db.commit()
    _recover(factory, queue_schema)
    with factory() as db:
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])}) == 1
        db.execute(text(f'DELETE FROM "{queue_schema}".pgqueuer WHERE id=:id'),
            {"id": first.id})
        db.commit()
    _recover(factory, queue_schema)
    _recover(factory, queue_schema)
    with factory() as db:
        restored = db.execute(text(f'SELECT id, execute_after FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])}).one()
        assert restored.id != first.id
        assert timedelta(seconds=0) < restored.execute_after - now <= timedelta(seconds=65)
        assert db.get(ReminderRun, case[2]).push_reserved_attempt_count == 1


def test_crash_before_claim_commit_rolls_back_and_never_calls_sdk(factory, case, sdk):
    payload = _payload(case)
    with factory() as db:
        before = _state(db, case)

    def crash_before_commit():
        db = factory()

        def stop(_session):
            raise SystemExit(8)

        event.listen(db, "before_commit", stop, once=True)
        return db

    with pytest.raises(SystemExit):
        _worker(crash_before_commit, sdk).process(payload)
    assert sdk[1] == []
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 0
        assert run.push_action_facts is None and run.push_attempt_history == []
        assert _state(db, case) == before


def test_third_unfinished_claim_after_24h_is_held_without_ack_or_fourth_sdk(factory, case, sdk):
    from app.line_messaging_adapter import ReminderLinePushKind, ReminderLinePushResult
    from app.reminder_service import ReminderPushActionService

    payload = _payload(case)
    with factory() as db:
        before = _state(db, case)
    for now in (NOW, NOW + timedelta(minutes=1)):
        with factory() as db:
            claim = ReminderPushActionService.claim(db, tenant_id=payload.tenant_id,
                reminder_id=payload.reminder_id, run_id=payload.run_id,
                now=now, claim_expires_at=now + timedelta(seconds=30))
            assert claim is not None
            assert ReminderPushActionService.record_result(db,
                tenant_id=payload.tenant_id, reminder_id=payload.reminder_id,
                run_id=payload.run_id, claim_token=claim.claim_token,
                result=ReminderLinePushResult(ReminderLinePushKind.UNKNOWN_TRANSIENT), now=now)
            db.commit()
    with factory() as db:
        third = ReminderPushActionService.claim(db, tenant_id=payload.tenant_id,
            reminder_id=payload.reminder_id, run_id=payload.run_id,
            now=NOW + timedelta(minutes=6),
            claim_expires_at=NOW + timedelta(minutes=6, seconds=30))
        assert third is not None
        db.commit()
    with pytest.raises(RetryRequested):
        _worker(factory, sdk, now=NOW + timedelta(minutes=6, seconds=1)).process(payload)
    with pytest.raises(RuntimeError, match="UNRESOLVED_THIRD_RESERVATION"):
        _worker(factory, sdk, now=NOW + timedelta(days=1)).process(payload)
    assert sdk[1] == []
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        frozen = dict(run.push_action_facts)
        history = list(run.push_attempt_history)
        assert run.push_reserved_attempt_count == 3
        assert run.push_action_facts == frozen and run.push_attempt_history == history
        assert _state(db, case) == before


def test_recovery_does_not_requeue_unresolved_third_claim(factory, case, sdk, queue_schema):
    from app.line_messaging_adapter import ReminderLinePushKind, ReminderLinePushResult
    from app.reminder_service import ReminderPushActionService

    payload = _payload(case)
    for now in (NOW, NOW + timedelta(minutes=1)):
        with factory() as db:
            claim = ReminderPushActionService.claim(db, tenant_id=payload.tenant_id,
                reminder_id=payload.reminder_id, run_id=payload.run_id,
                now=now, claim_expires_at=now + timedelta(seconds=30))
            ReminderPushActionService.record_result(db, tenant_id=payload.tenant_id,
                reminder_id=payload.reminder_id, run_id=payload.run_id,
                claim_token=claim.claim_token,
                result=ReminderLinePushResult(ReminderLinePushKind.UNKNOWN_TRANSIENT), now=now)
            db.commit()
    with factory() as db:
        ReminderPushActionService.claim(db, tenant_id=payload.tenant_id,
            reminder_id=payload.reminder_id, run_id=payload.run_id,
            now=NOW + timedelta(minutes=6),
            claim_expires_at=NOW + timedelta(minutes=6, seconds=30))
        db.commit()
    _recover(factory, queue_schema)
    _recover(factory, queue_schema)
    with factory() as db:
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])}) == 0


def _run_real_queue_until(factory, schema, worker, expected_status, expected_attempts, run_id):
    from app.reminder_service import register_reminder_push_entrypoint

    async def run():
        engine = factory.kw["bind"]
        connection = await psycopg.AsyncConnection.connect(
            engine.url.set(drivername="postgresql").render_as_string(hide_password=False),
            autocommit=True)
        try:
            settings = DBSettings(db_schema=schema)
            driver = PsycopgDriver(connection)
            queries = Queries(driver=driver,
                qbe=QueryBuilderEnvironment(settings=settings),
                qbq=QueryQueueBuilder(settings=settings),
                qbs=QuerySchedulerBuilder(settings=settings))
            queue = PgQueuer(driver, channel=settings.channel, queries=queries)
            register_reminder_push_entrypoint(queue, worker)
            async with driver:
                task = asyncio.create_task(queue.qm.run(mode=QueueExecutionMode.drain,
                    dequeue_timeout=timedelta(milliseconds=20),
                    log_aggregation_interval=timedelta(0)))
                try:
                    for _ in range(240):
                        with factory() as db:
                            row = db.execute(text(f'SELECT id, status, attempts FROM "{schema}".pgqueuer '
                                'WHERE dedupe_key=:key'), {"key": str(run_id)}).one_or_none()
                            if row is not None and row.status == expected_status and row.attempts == expected_attempts:
                                return row.id
                        await asyncio.sleep(0.05)
                    pytest.fail("real PgQueuer did not reach the expected same job state")
                finally:
                    queue.qm.shutdown.set()
                    await asyncio.wait_for(task, 10)
        finally:
            await connection.close()

    return asyncio.run(run())


def test_real_pgqueuer_retry_requested_updates_same_picked_job(factory, case, sdk, queue_schema):
    from app.reminder_service import register_reminder_push_entrypoint

    sdk[2][:] = [500]
    payload = _payload(case)
    with factory() as db:
        assert PgQueuerBackgroundJobDispatcher(db, schema=queue_schema).enqueue_reminder(
            payload, execute_after=timedelta(0))
        job_id = db.scalar(text(f'SELECT id FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])})
        db.commit()
    returned_id = _run_real_queue_until(factory, queue_schema, _worker(factory, sdk),
        "queued", 1, case[2])
    assert returned_id == job_id
    with factory() as db:
        row = db.execute(text(f'SELECT id, status, attempts, execute_after FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])}).one()
        assert row.id == job_id and row.status == "queued" and row.attempts == 1
        assert timedelta(seconds=30) < row.execute_after - datetime.now(timezone.utc) <= timedelta(seconds=61)
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 1
        assert run.push_next_attempt_at == NOW + timedelta(minutes=1)
    assert len(sdk[1]) == 1


def test_real_pgqueuer_holds_unresolved_third_job_instead_of_ack(factory, case, sdk, queue_schema):
    from app.line_messaging_adapter import ReminderLinePushKind, ReminderLinePushResult
    from app.reminder_service import ReminderPushActionService, ReminderPushWorker

    payload = _payload(case)
    for now in (NOW, NOW + timedelta(minutes=1)):
        with factory() as db:
            claim = ReminderPushActionService.claim(db, tenant_id=payload.tenant_id,
                reminder_id=payload.reminder_id, run_id=payload.run_id,
                now=now, claim_expires_at=now + timedelta(seconds=30))
            ReminderPushActionService.record_result(db, tenant_id=payload.tenant_id,
                reminder_id=payload.reminder_id, run_id=payload.run_id,
                claim_token=claim.claim_token,
                result=ReminderLinePushResult(ReminderLinePushKind.UNKNOWN_TRANSIENT), now=now)
            db.commit()
    with factory() as db:
        ReminderPushActionService.claim(db, tenant_id=payload.tenant_id,
            reminder_id=payload.reminder_id, run_id=payload.run_id,
            now=NOW + timedelta(minutes=6),
            claim_expires_at=NOW + timedelta(minutes=6, seconds=30))
        assert PgQueuerBackgroundJobDispatcher(db, schema=queue_schema).enqueue_reminder(
            payload, execute_after=timedelta(0))
        job_id = db.scalar(text(f'SELECT id FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])})
        db.commit()
    worker = ReminderPushWorker(factory, sdk[0], claim_lease=timedelta(seconds=30),
        clock=lambda: NOW + timedelta(days=1))
    returned_id = _run_real_queue_until(factory, queue_schema, worker,
        "failed", 0, case[2])
    assert returned_id == job_id and sdk[1] == []
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 3
        assert run.push_attempt_history[-1]["finished_at"] is None
        assert run.status == "PENDING"


def test_real_pgqueuer_holds_prior_unknown_when_authority_drifts_before_due(factory, case, sdk, queue_schema):
    from app.reminder_service import ReminderPushWorker

    sdk[2][:] = [500]
    payload = _payload(case)
    with pytest.raises(RetryRequested):
        _worker(factory, sdk).process(payload)
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        frozen = dict(run.push_action_facts)
        history = list(run.push_attempt_history)
        due = run.push_next_attempt_at
        db.get(TenantMembership, case[0].membership.membership_id).membership_status = "DISABLED"
        db.commit()
    with factory() as db:
        assert PgQueuerBackgroundJobDispatcher(db, schema=queue_schema).enqueue_reminder(
            payload, execute_after=timedelta(0))
        job_id = db.scalar(text(f'SELECT id FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])})
        db.commit()
    worker = ReminderPushWorker(factory, sdk[0], claim_lease=timedelta(seconds=30),
        clock=lambda: NOW + timedelta(minutes=1))
    returned_id = _run_real_queue_until(factory, queue_schema, worker,
        "failed", 0, case[2])
    assert returned_id == job_id and len(sdk[1]) == 1
    _recover(factory, queue_schema)
    with factory() as db:
        row = db.execute(text(f'SELECT id, status FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])}).one()
        assert row.id == job_id and row.status == "failed"
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 1
        assert run.push_action_facts == frozen
        assert run.push_attempt_history == history
        assert run.push_next_attempt_at == due
        assert run.status == "PENDING"
    with factory() as db:
        db.get(TenantMembership, case[0].membership.membership_id).membership_status = "ACTIVE"
        db.commit()
    for _ in range(2):
        _recover(factory, queue_schema)
    with factory() as db:
        retained = db.execute(text(f'SELECT id, status FROM "{queue_schema}".pgqueuer '
            'WHERE entrypoint=:entrypoint AND dedupe_key=:key'),
            {"entrypoint": "aibox.reminder_run.v1", "key": str(case[2])}).all()
        assert [(row.id, row.status) for row in retained] == [(job_id, "failed")]
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 1
        assert run.push_action_facts == frozen
        assert run.push_attempt_history == history
        assert run.push_next_attempt_at == due
        assert run.status == "PENDING"
    assert len(sdk[1]) == 1


def test_recovery_requires_valid_read_only_retained_job_probe(factory, case, queue_schema):
    from app.reminder_service import recover_pending_reminder_pushes

    dispatch = lambda db: PgQueuerBackgroundJobDispatcher(db, schema=queue_schema)
    with pytest.raises(TypeError):
        recover_pending_reminder_pushes(factory, dispatch)
    with pytest.raises(ValueError, match="RETAINED_JOB_PROBE"):
        recover_pending_reminder_pushes(factory, dispatch, has_retained_job=None)
    with pytest.raises(ValueError, match="RETAINED_JOB_PROBE"):
        recover_pending_reminder_pushes(factory, dispatch,
            has_retained_job=lambda db, payload: "not-a-boolean")
    with factory() as db:
        assert db.scalar(text(f'SELECT count(*) FROM "{queue_schema}".pgqueuer '
            'WHERE dedupe_key=:key'), {"key": str(case[2])}) == 0
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 0


def test_real_pgqueuer_holds_second_claim_when_prior_unknown_and_postcommit_authority_revoked(
    factory, case, sdk, queue_schema,
):
    from app.reminder_service import ReminderPushWorker

    sdk[2][:] = [500]
    payload = _payload(case)
    with factory() as db:
        product_before = _state(db, case)
        assert PgQueuerBackgroundJobDispatcher(db, schema=queue_schema).enqueue_reminder(
            payload, execute_after=timedelta(0))
        original_job_id = db.scalar(text(f'SELECT id FROM "{queue_schema}".pgqueuer '
            'WHERE entrypoint=:entrypoint AND dedupe_key=:key'),
            {"entrypoint": "aibox.reminder_run.v1", "key": str(case[2])})
        db.commit()
    assert _run_real_queue_until(factory, queue_schema, _worker(factory, sdk),
        "queued", 1, case[2]) == original_job_id
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        frozen_facts = dict(run.push_action_facts)
        prior_history = list(run.push_attempt_history)
        assert prior_history[0]["typed_outcome"] == "UNKNOWN_TRANSIENT"
        assert prior_history[0]["reconciliation_status"] == "PENDING"
        db.execute(text(f'UPDATE "{queue_schema}".pgqueuer '
            'SET execute_after=now()-interval \'1 second\' WHERE id=:id'),
            {"id": original_job_id})
        db.commit()

    calls = 0

    def interposed_factory():
        nonlocal calls
        calls += 1
        if calls == 2:
            with factory() as db:
                db.get(TenantMembership, case[0].membership.membership_id).membership_status = "DISABLED"
                db.commit()
        return factory()

    worker = ReminderPushWorker(interposed_factory, sdk[0],
        claim_lease=timedelta(seconds=30), clock=lambda: NOW + timedelta(minutes=1))
    assert _run_real_queue_until(factory, queue_schema, worker,
        "failed", 1, case[2]) == original_job_id
    assert len(sdk[1]) == 1
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 2
        assert run.push_action_facts == frozen_facts
        assert run.push_attempt_history[0] == prior_history[0]
        assert len(run.push_attempt_history) == 2
        assert run.push_attempt_history[1]["finished_at"] is None
        assert run.push_attempt_history[1]["typed_outcome"] is None
        assert run.push_attempt_history[1]["reconciliation_status"] == "PENDING"
        assert run.push_claim_token is not None and run.push_next_attempt_at is None
        assert _state(db, case) == product_before
        db.get(TenantMembership, case[0].membership.membership_id).membership_status = "ACTIVE"
        db.commit()
    _recover(factory, queue_schema)
    _recover(factory, queue_schema)
    with factory() as db:
        retained = db.execute(text(f'SELECT id, status FROM "{queue_schema}".pgqueuer '
            'WHERE entrypoint=:entrypoint AND dedupe_key=:key'),
            {"entrypoint": "aibox.reminder_run.v1", "key": str(case[2])}).all()
        assert [(row.id, row.status) for row in retained] == [(original_job_id, "failed")]
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 2
        assert run.push_action_facts == frozen_facts
        assert run.push_attempt_history[0] == prior_history[0]
        assert run.push_attempt_history[1]["finished_at"] is None
        assert _state(db, case) == product_before
    assert len(sdk[1]) == 1
