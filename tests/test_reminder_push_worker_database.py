"""250: real PostgreSQL fences around a committed Reminder LINE action."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event as ThreadEvent
from time import monotonic, sleep

import pytest
from sqlalchemy import text, update

from app.line_messaging_adapter import ReminderLinePushKind, ReminderLinePushResult
from app.models import Event, IdentityLink, LineChannelBinding, ReminderRun, ReminderSchedule, Tenant, TenantMembership, User, secret_records
from app.reminder_service import ReminderPushActionService
from test_reminder_push_worker_queue import queue_schema
from test_reminder_push_run_database import NOW, _claim, _record, _state, case, factory


def test_committed_acceptance_finalizes_once_without_new_provider_action(factory, case):
    from app.background_jobs import ReminderPayload

    payload = ReminderPayload(case[0].tenant.tenant_id, case[1], case[2])
    with factory() as db:
        claim = _claim(db, case)
        db.commit()
    with factory() as db:
        assert _record(db, case, claim, ReminderLinePushKind.ACCEPTED) is True
        db.commit()
    with factory() as db:
        assert db.get(ReminderRun, case[2]).status == "PENDING"
    from app.reminder_service import ReminderAcceptedFinalizer
    finalizer = ReminderAcceptedFinalizer(factory)
    finalizer.process(payload)
    finalizer.process(payload)
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        schedule = db.get(ReminderSchedule, case[1])
        assert (run.status, run.execution_attempt, run.error_code) == ("SUCCEEDED", 1, None)
        assert run.started_at is not None and run.finished_at is not None
        assert (schedule.status, schedule.next_run_at) == ("COMPLETED", None)
        assert db.query(Event).filter(Event.event_type == "reminder.run_succeeded",
            Event.resource_id == str(case[1])).count() == 1
        event = db.query(Event).filter(Event.event_type == "reminder.run_succeeded",
            Event.resource_id == str(case[1])).one()
        assert event.trace_id == str(run.run_id)


@pytest.mark.parametrize("processor_kind", ["accepted", "legacy"])
def test_success_run_trace_is_distinct_and_terminal_replay_is_stable(factory, case, processor_kind):
    from app.background_jobs import ReminderPayload
    from app.reminder_service import ReminderAcceptedFinalizer, ReminderProcessor

    with factory() as db:
        first = db.get(ReminderRun, case[2])
        first.trigger = "MANUAL"
        first.idempotency_key = "manual:" + str(first.run_id)
        second = ReminderRun(tenant_id=case[0].tenant.tenant_id, reminder_id=case[1],
            trigger="MANUAL", idempotency_key="manual:258:second", scheduled_for=first.scheduled_for)
        db.add(second)
        db.commit()
        run_ids = [first.run_id, second.run_id]
    if processor_kind == "accepted":
        for run_id in run_ids:
            _accepted(factory, (case[0], case[1], run_id))
        processor = ReminderAcceptedFinalizer(factory)
    else:
        processor = ReminderProcessor(factory)
    for run_id in run_ids:
        payload = ReminderPayload(case[0].tenant.tenant_id, case[1], run_id)
        processor.process(payload)
        processor.process(payload)
    with factory() as db:
        events = db.query(Event).filter(Event.event_type == "reminder.run_succeeded",
            Event.resource_id == str(case[1])).all()
        assert len(events) == 2
        traces = {event.payload["run_id"]: event.trace_id for event in events}
        assert traces == {str(run_id): str(run_id) for run_id in run_ids}
        assert len(set(traces.values())) == 2
        for run_id in run_ids:
            run = db.get(ReminderRun, run_id)
            assert (run.status, run.execution_attempt) == ("SUCCEEDED", 1)
        schedule = db.get(ReminderSchedule, case[1])
        assert schedule.status == "SCHEDULED"
        assert schedule.next_run_at is not None


def test_disable_does_not_cancel_a_durably_reserved_run(factory, case):
    from app.reminder_service import ReminderService

    with factory() as db:
        schedule = db.get(ReminderSchedule, case[1])
        schedule.mode = "DAILY"
        schedule.local_time = "10:00"
        db.commit()
    with factory() as db:
        assert _claim(db, case) is not None
        db.commit()
    with factory() as db:
        ReminderService.set_enabled(db, case[0].tenant.tenant_id,
            case[0].membership.membership_id, case[1], False,
            dispatcher=None)
        db.commit()
    with factory() as db:
        assert db.get(ReminderRun, case[2]).status == "PENDING"
        assert db.get(ReminderSchedule, case[1]).next_run_at is None


def _accepted(factory, case, kind=ReminderLinePushKind.ACCEPTED):
    with factory() as db:
        claim = _claim(db, case)
        db.commit()
    with factory() as db:
        assert _record(db, case, claim, kind) is True
        db.commit()


def test_accepted_progression_enqueue_failure_rolls_back_only_progression(factory, case):
    from app.background_jobs import ReminderPayload
    from app.reminder_service import ReminderAcceptedFinalizer

    with factory() as db:
        schedule = db.get(ReminderSchedule, case[1])
        schedule.mode = "DAILY"
        schedule.local_time = "10:00"
        db.commit()
    _accepted(factory, case)
    before = None
    with factory() as db:
        before = _state(db, case)

    class FailingDispatcher:
        def __init__(self, db):
            pass

        def enqueue_reminder(self, payload, *, execute_after):
            raise RuntimeError("synthetic queue failure")

    payload = ReminderPayload(case[0].tenant.tenant_id, case[1], case[2])
    with pytest.raises(RuntimeError, match="synthetic queue failure"):
        ReminderAcceptedFinalizer(factory, FailingDispatcher, clock=lambda: NOW).process(payload)
    with factory() as db:
        assert _state(db, case) == before
        assert db.get(ReminderRun, case[2]).push_attempt_history[-1]["reconciliation_status"] == "ACCEPTED"


def test_accepted_after_owner_invalidation_still_finishes(factory, case):
    from app.background_jobs import ReminderPayload
    from app.reminder_service import ReminderAcceptedFinalizer

    _accepted(factory, case, ReminderLinePushKind.ALREADY_ACCEPTED)
    with factory() as db:
        db.get(TenantMembership, case[0].membership.membership_id).membership_status = "DISABLED"
        db.get(IdentityLink, case[0].link.identity_link_id).status = "REVOKED"
        db.commit()
    ReminderAcceptedFinalizer(factory).process(
        ReminderPayload(case[0].tenant.tenant_id, case[1], case[2]))
    with factory() as db:
        assert db.get(ReminderRun, case[2]).status == "SUCCEEDED"
        assert db.query(Event).filter(Event.event_type == "reminder.run_succeeded").count() == 1


def test_nonaccepted_result_never_advances_run_or_schedule(factory, case):
    from app.background_jobs import ReminderPayload
    from app.reminder_service import ReminderAcceptedFinalizer

    _accepted(factory, case, ReminderLinePushKind.PROVIDER_REJECTED)
    with factory() as db:
        before = _state(db, case)
    assert ReminderAcceptedFinalizer(factory).process(
        ReminderPayload(case[0].tenant.tenant_id, case[1], case[2])) is False
    with factory() as db:
        assert _state(db, case) == before


def test_accepted_disabled_schedule_finishes_without_next_run(factory, case):
    from app.background_jobs import ReminderPayload
    from app.reminder_service import ReminderAcceptedFinalizer, ReminderService

    with factory() as db:
        schedule = db.get(ReminderSchedule, case[1])
        schedule.mode = "DAILY"
        schedule.local_time = "10:00"
        db.commit()
    _accepted(factory, case)
    with factory() as db:
        ReminderService.set_enabled(db, case[0].tenant.tenant_id,
            case[0].membership.membership_id, case[1], False, None)
        db.commit()
    assert ReminderAcceptedFinalizer(factory, clock=lambda: NOW).process(
        ReminderPayload(case[0].tenant.tenant_id, case[1], case[2])) is True
    with factory() as db:
        assert db.get(ReminderRun, case[2]).status == "SUCCEEDED"
        assert db.get(ReminderSchedule, case[1]).next_run_at is None
        assert db.query(ReminderRun).filter(ReminderRun.reminder_id == case[1]).count() == 1


def test_old_accepted_run_does_not_overwrite_reenabled_future_pointer(factory, case):
    from app.background_jobs import ReminderPayload
    from app.reminder_service import ReminderAcceptedFinalizer, ReminderService

    with factory() as db:
        schedule = db.get(ReminderSchedule, case[1])
        schedule.mode = "DAILY"
        schedule.local_time = "10:00"
        db.commit()
    _accepted(factory, case)
    with factory() as db:
        ReminderService.set_enabled(db, case[0].tenant.tenant_id,
            case[0].membership.membership_id, case[1], False, None)
        db.commit()

    class RecordingDispatcher:
        def enqueue_reminder(self, payload, *, execute_after):
            return True

    with factory() as db:
        ReminderService.set_enabled(db, case[0].tenant.tenant_id,
            case[0].membership.membership_id, case[1], True, RecordingDispatcher())
        db.commit()
    with factory() as db:
        future = db.get(ReminderSchedule, case[1]).next_run_at
        count = db.query(ReminderRun).filter(ReminderRun.reminder_id == case[1]).count()
    ReminderAcceptedFinalizer(factory, clock=lambda: NOW).process(
        ReminderPayload(case[0].tenant.tenant_id, case[1], case[2]))
    with factory() as db:
        assert db.get(ReminderSchedule, case[1]).next_run_at == future
        assert db.query(ReminderRun).filter(ReminderRun.reminder_id == case[1]).count() == count


def test_accepted_manual_run_does_not_complete_once_schedule(factory, case):
    from app.background_jobs import ReminderPayload
    from app.reminder_service import ReminderAcceptedFinalizer

    with factory() as db:
        run = db.get(ReminderRun, case[2])
        run.trigger = "MANUAL"
        run.idempotency_key = "manual:" + str(case[2])
        db.commit()
    _accepted(factory, case)
    ReminderAcceptedFinalizer(factory).process(
        ReminderPayload(case[0].tenant.tenant_id, case[1], case[2]))
    with factory() as db:
        assert db.get(ReminderRun, case[2]).status == "SUCCEEDED"
        assert db.get(ReminderSchedule, case[1]).status == "SCHEDULED"
        assert db.get(ReminderSchedule, case[1]).next_run_at is not None


def test_two_finalizers_create_only_one_success_event(factory, case):
    from app.background_jobs import ReminderPayload
    from app.reminder_service import ReminderAcceptedFinalizer

    _accepted(factory, case)
    payload = ReminderPayload(case[0].tenant.tenant_id, case[1], case[2])
    barrier = Barrier(2)

    def finalize(_):
        barrier.wait()
        return ReminderAcceptedFinalizer(factory).process(payload)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(finalize, range(2))) == [False, True]
    with factory() as db:
        assert db.get(ReminderRun, case[2]).execution_attempt == 1
        assert db.query(Event).filter(Event.event_type == "reminder.run_succeeded").count() == 1


def test_unfinished_third_reservation_does_not_finalize(factory, case):
    from app.background_jobs import ReminderPayload
    from app.reminder_service import ReminderAcceptedFinalizer

    for now in (NOW, NOW + timedelta(minutes=1)):
        with factory() as db:
            claim = _claim(db, case, now=now)
            assert claim is not None
            db.commit()
        with factory() as db:
            assert _record(db, case, claim, ReminderLinePushKind.UNKNOWN_TRANSIENT,
                now=now) is True
            db.commit()
    with factory() as db:
        assert _claim(db, case, now=NOW + timedelta(minutes=6)) is not None
        db.commit()
    with factory() as db:
        before = _state(db, case)
    assert ReminderAcceptedFinalizer(factory).process(
        ReminderPayload(case[0].tenant.tenant_id, case[1], case[2])) is False
    with factory() as db:
        assert _state(db, case) == before


def test_accepted_past_next_occurrence_does_not_catch_up(factory, case):
    from app.background_jobs import ReminderPayload
    from app.reminder_service import ReminderAcceptedFinalizer

    with factory() as db:
        schedule = db.get(ReminderSchedule, case[1])
        schedule.mode = "DAILY"
        schedule.local_time = "10:00"
        db.commit()
    _accepted(factory, case)

    class NoEnqueue:
        def __init__(self, db):
            pass

        def enqueue_reminder(self, payload, *, execute_after):
            raise AssertionError("past occurrence must not be enqueued")

    far_future = NOW + timedelta(days=3)
    ReminderAcceptedFinalizer(factory, NoEnqueue,
        clock=lambda: far_future).process(
            ReminderPayload(case[0].tenant.tenant_id, case[1], case[2]))
    with factory() as db:
        schedule = db.get(ReminderSchedule, case[1])
        assert schedule.next_run_at < far_future
        assert db.query(ReminderRun).filter(ReminderRun.reminder_id == case[1]).count() == 1


def test_accepted_finalizer_and_disable_use_compatible_tenant_lock_order(factory, case, queue_schema):
    from app.background_jobs import ReminderPayload
    from app.pgqueuer_runtime import PgQueuerBackgroundJobDispatcher
    from app.reminder_service import ReminderAcceptedFinalizer, ReminderService, require_owner

    with factory() as db:
        schedule = db.get(ReminderSchedule, case[1])
        schedule.mode = "DAILY"
        schedule.local_time = "10:00"
        db.commit()
    _accepted(factory, case)
    tenant_id = case[0].tenant.tenant_id
    membership_id = case[0].membership.membership_id
    payload = ReminderPayload(tenant_id, case[1], case[2])
    tenant_locked = ThreadEvent()
    continue_disable = ThreadEvent()
    finalizer_at_clock = ThreadEvent()
    continue_finalizer = ThreadEvent()
    finalizer_pid = []
    disable_pid = []

    def finalizer_factory():
        db = factory()
        finalizer_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
        return db

    def finalizer_clock():
        finalizer_at_clock.set()
        assert continue_finalizer.wait(15), "finalizer test gate timed out"
        return NOW

    def disable():
        with factory() as db:
            disable_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
            require_owner(db, tenant_id, membership_id)
            tenant_locked.set()
            assert continue_disable.wait(15), "disable test gate timed out"
            ReminderService.set_enabled(db, tenant_id, membership_id,
                case[1], False, dispatcher=None)
            db.commit()

    def finalize():
        return ReminderAcceptedFinalizer(finalizer_factory,
            lambda db: PgQueuerBackgroundJobDispatcher(db, schema=queue_schema),
            clock=finalizer_clock).process(payload)

    def lock_waiting(pid, blocker):
        with factory() as db:
            state = db.execute(text("SELECT wait_event_type, pg_blocking_pids(pid) "
                "FROM pg_stat_activity WHERE pid=:pid"), {"pid": pid}).one_or_none()
            return state is not None and state[0] == "Lock" and blocker in state[1]

    with ThreadPoolExecutor(max_workers=2) as pool:
        disabled = pool.submit(disable)
        assert tenant_locked.wait(5), "tenant lock was not acquired"
        finalized = pool.submit(finalize)
        try:
            deadline = monotonic() + 8
            while monotonic() < deadline:
                if finalizer_at_clock.is_set():
                    # Old lock order: finalizer owns Schedule while disable
                    # owns Tenant. Complete the cycle with a real DB wait.
                    continue_disable.set()
                    while monotonic() < deadline and not lock_waiting(
                            disable_pid[0], finalizer_pid[0]):
                        sleep(0.02)
                    assert lock_waiting(disable_pid[0], finalizer_pid[0]), \
                        "disable did not wait for finalizer Schedule lock"
                    break
                if finalizer_pid and lock_waiting(finalizer_pid[0], disable_pid[0]):
                    # Correct lock order: finalizer waits for Tenant before
                    # taking Schedule. Let disable finish first.
                    continue_disable.set()
                    break
                sleep(0.02)
            else:
                pytest.fail("finalizer reached neither observed lock path")
        finally:
            continue_disable.set()
            continue_finalizer.set()
        errors = []
        for future in (disabled, finalized):
            try:
                future.result(timeout=15)
            except Exception as exc:
                errors.append(exc)
    assert not errors, [getattr(getattr(exc, "orig", None), "sqlstate", None)
                        or type(exc).__name__ for exc in errors]
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        schedule = db.get(ReminderSchedule, case[1])
        assert run.status == "SUCCEEDED" and run.push_reserved_attempt_count == 1
        assert schedule.enabled is False and schedule.next_run_at is None
        assert db.query(Event).filter(Event.event_type == "reminder.run_succeeded").count() == 1
        assert db.query(ReminderRun).filter(ReminderRun.reminder_id == case[1]).count() == 1


def _admit(db, case, claim, *, now=NOW):
    owner, reminder_id, run_id = case
    return ReminderPushActionService.admit(
        db, tenant_id=owner.tenant.tenant_id, reminder_id=reminder_id,
        run_id=run_id, claim_token=claim.claim_token, now=now,
    )


def test_claim_commit_visible_to_another_session_and_rollback_not_visible(factory, case):
    with factory() as first:
        claim = _claim(first, case)
        assert claim is not None
        with factory() as other:
            assert other.get(ReminderRun, case[2]).push_reserved_attempt_count == 0
        first.rollback()
    with factory() as other:
        assert other.get(ReminderRun, case[2]).push_reserved_attempt_count == 0
    with factory() as first:
        claim = _claim(first, case)
        first.commit()
    with factory() as other:
        assert other.get(ReminderRun, case[2]).push_claim_token == claim.claim_token
        assert _admit(other, case, claim) is True


@pytest.mark.parametrize("drift", [
    "schedule_disabled", "run_finished", "owner_changed", "membership_disabled",
    "user_disabled", "tenant_disabled", "link_unlinked", "link_rebound",
    "binding_retired", "credential_marker",
])
def test_postcommit_authority_drift_denies_sdk_admission_without_product_progress(factory, case, drift):
    with factory() as db:
        claim = _claim(db, case)
        db.commit()
    owner = case[0]
    with factory() as db:
        if drift == "schedule_disabled":
            db.get(ReminderSchedule, case[1]).enabled = False
        elif drift == "run_finished":
            db.get(ReminderRun, case[2]).status = "FAILED"
        elif drift == "owner_changed":
            second = User(primary_display_name="second")
            db.add(second)
            db.flush()
            membership = TenantMembership(tenant_id=owner.tenant.tenant_id, user_id=second.user_id)
            db.add(membership)
            db.flush()
            db.get(ReminderSchedule, case[1]).owner_membership_id = membership.membership_id
        elif drift == "membership_disabled":
            db.get(TenantMembership, owner.membership.membership_id).membership_status = "DISABLED"
        elif drift == "user_disabled":
            db.get(User, owner.user.user_id).status = "DISABLED"
        elif drift == "tenant_disabled":
            db.get(Tenant, owner.tenant.tenant_id).status = "DISABLED"
        elif drift == "link_unlinked":
            db.get(IdentityLink, owner.link.identity_link_id).status = "REVOKED"
        elif drift == "link_rebound":
            revoked = Event(event_type="identity.link_revoked", schema_version="2",
                occurred_at=NOW + timedelta(seconds=1), tenant_id=owner.tenant.tenant_id,
                actor_type="USER", actor_id=owner.user.user_id,
                source="gateway.line_account_link", resource_type="identity_link",
                resource_id=str(owner.link.identity_link_id),
                payload={"result": "REVOKED", "membership_id": str(owner.membership.membership_id),
                         "binding_id": str(owner.binding.binding_id),
                         "prior_authority_event_id": str(owner.root.event_id)})
            db.add(revoked)
            db.flush()
            db.add(Event(event_type="identity.link_rebound", schema_version="1",
                occurred_at=NOW + timedelta(seconds=2), tenant_id=owner.tenant.tenant_id,
                actor_type="USER", actor_id=owner.user.user_id,
                source="gateway.line_account_link", resource_type="identity_link",
                resource_id=str(owner.link.identity_link_id),
                payload={"result": "REBOUND", "membership_id": str(owner.membership.membership_id),
                         "binding_id": str(owner.binding.binding_id),
                         "prior_authority_event_id": str(revoked.event_id)}))
        elif drift == "binding_retired":
            db.get(LineChannelBinding, owner.binding.binding_id).status = "RETIRED"
        else:
            db.execute(update(secret_records).where(secret_records.c.secret_id == owner.token_ref)
                .values(updated_at=NOW + timedelta(seconds=7)))
        db.commit()
    with factory() as db:
        post_drift = _state(db, case)
    with factory() as db:
        assert _admit(db, case, claim) is False
        db.commit()
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_claim_token == claim.claim_token
        assert run.push_reserved_attempt_count == 1
        assert len(run.push_attempt_history) == 1
        assert _state(db, case) == post_drift


def test_stale_claim_is_fenced_but_expired_unreclaimed_result_can_be_recorded(factory, case):
    with factory() as db:
        first = _claim(db, case)
        db.commit()
    with factory() as db:
        assert _admit(db, case, first, now=NOW + timedelta(seconds=31)) is False
        assert ReminderPushActionService.record_result(db,
            tenant_id=case[0].tenant.tenant_id, reminder_id=case[1], run_id=case[2],
            claim_token=first.claim_token,
            result=ReminderLinePushResult(ReminderLinePushKind.UNKNOWN_TRANSIENT),
            now=NOW + timedelta(seconds=31)) is True
        db.commit()
    with factory() as db:
        second = _claim(db, case, now=NOW + timedelta(seconds=91))
        assert second is not None
        db.commit()
    with factory() as db:
        assert _admit(db, case, first, now=NOW + timedelta(seconds=92)) is False
        assert _admit(db, case, second, now=NOW + timedelta(seconds=92)) is True
        assert ReminderPushActionService.record_result(db,
            tenant_id=case[0].tenant.tenant_id, reminder_id=case[1], run_id=case[2],
            claim_token=first.claim_token,
            result=ReminderLinePushResult(ReminderLinePushKind.ACCEPTED),
            now=NOW + timedelta(seconds=92)) is False


def test_two_real_sessions_racing_for_same_run_reserve_only_once(factory, case):
    barrier = Barrier(2)

    def race():
        barrier.wait()
        with factory() as db:
            claim = _claim(db, case)
            db.commit()
            return claim

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: race(), range(2)))
    assert sum(claim is not None for claim in results) == 1
    with factory() as db:
        run = db.get(ReminderRun, case[2])
        assert run.push_reserved_attempt_count == 1
        assert len(run.push_attempt_history) == 1


def test_third_committed_reservation_without_result_is_unresolved_not_a_fourth_slot(factory, case):
    with factory() as db:
        first = _claim(db, case)
        ReminderPushActionService.record_result(db,
            tenant_id=case[0].tenant.tenant_id, reminder_id=case[1], run_id=case[2],
            claim_token=first.claim_token,
            result=ReminderLinePushResult(ReminderLinePushKind.UNKNOWN_TRANSIENT), now=NOW)
        db.commit()
    with factory() as db:
        second = _claim(db, case, now=NOW + timedelta(minutes=1))
        ReminderPushActionService.record_result(db,
            tenant_id=case[0].tenant.tenant_id, reminder_id=case[1], run_id=case[2],
            claim_token=second.claim_token,
            result=ReminderLinePushResult(ReminderLinePushKind.UNKNOWN_TRANSIENT),
            now=NOW + timedelta(minutes=1))
        db.commit()
    with factory() as db:
        third = _claim(db, case, now=NOW + timedelta(minutes=6))
        db.commit()
    with factory() as db:
        before = _state(db, case)
        run = db.get(ReminderRun, case[2])
        frozen = run.push_action_facts.copy()
        history = list(run.push_attempt_history)
        assert _claim(db, case, now=NOW + timedelta(days=2)) is None
        assert _admit(db, case, third, now=NOW + timedelta(days=2)) is False
        assert run.push_reserved_attempt_count == 3
        assert run.push_action_facts == frozen and run.push_attempt_history == history
        assert _state(db, case) == before
