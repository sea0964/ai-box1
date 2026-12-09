"""Bounded once-only Reminder: durable Product records, no external notification."""
from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator
from sqlalchemy import inspect as sa_inspect, select
from sqlalchemy.orm.attributes import NO_VALUE
from sqlalchemy.orm import Session

from app.models import Event, ReminderRun, ReminderSchedule, Tenant, TenantMembership, User
from app.background_jobs import ReminderPayload
from app.schedule_recurrence import ScheduleRecurrence

REMINDER_ENTRYPOINT = "aibox.reminder_run.v1"
_SAFE_RESULT_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SAFE_REASON = frozenset({
    "INVALID_REQUEST", "BINDING_NOT_ACTIVE", "BINDING_CHANGED", "CREDENTIAL_NOT_ACTIVE",
    "CREDENTIAL_CHANGED", "TRANSPORT_UNCERTAIN", "MISSING_ACCEPTANCE_EVIDENCE",
    "PROVIDER_5XX", "PROVIDER_REJECTION",
})


@dataclass(frozen=True, slots=True, repr=False)
class ReminderPushClaim:
    claim_token: UUID
    request: ReminderLinePushRequest


def _pending_reminder_target(db, tenant_id: UUID, reminder_id: UUID, run_id: UUID) -> bool:
    """Reject only caller-pending changes to this Schedule or Run before refresh."""
    for row in (*db.new, *db.dirty, *db.deleted):
        if not isinstance(row, (ReminderSchedule, ReminderRun)):
            continue

        state = sa_inspect(row)
        if state.identity == ((reminder_id,) if isinstance(row, ReminderSchedule) else (run_id,)):
            return True

        def matches(key: str, expected: UUID) -> bool:
            attribute = state.attrs[key]
            history = attribute.history
            return (expected in (*history.added, *history.unchanged, *history.deleted)
                    or attribute.loaded_value is not NO_VALUE and attribute.loaded_value == expected)

        if (matches("tenant_id", tenant_id) and matches("reminder_id", reminder_id)
                and (isinstance(row, ReminderSchedule) or matches("run_id", run_id))):
            return True
    return False


def _frozen_push_authority_matches(run: ReminderRun, snapshot) -> bool:
    facts = run.push_action_facts
    if not isinstance(facts, dict):
        return False
    current = {
        "version": 1,
        "action_id": str(run.run_id),
        "external_system": "LINE_MESSAGING_API",
        "owner_user_id": str(snapshot.owner_user_id),
        "owner_membership_id": str(snapshot.owner_membership_id),
        "identity_link_id": str(snapshot.identity_link_id),
        "lifecycle_event_id": str(snapshot.lifecycle_event_id),
        "line_subject": snapshot.line_subject,
        "issuer": snapshot.issuer,
        "line_provider_id": snapshot.line_provider_id,
        "binding_id": str(snapshot.binding_id),
        "line_channel_id": snapshot.line_channel_id,
        "credential_ref": str(snapshot.credential_ref),
        "credential_updated_at": snapshot.credential_updated_at.isoformat(),
    }
    return all(facts.get(key) == value for key, value in current.items())


class ReminderPushActionService:
    """Run-local Action facts; the caller owns commit, rollback and any SDK call."""

    @staticmethod
    def claim(db, *, tenant_id: UUID, reminder_id: UUID, run_id: UUID,
              now: datetime, claim_expires_at: datetime) -> ReminderPushClaim | None:
        from app.line_account_link_service import LineAccountLinkError, LineAccountLinkService
        from app.line_messaging_adapter import ReminderLinePushRequest
        if not all(isinstance(value, UUID) for value in (tenant_id, reminder_id, run_id)):
            raise ValueError("REMINDER_PUSH:INVALID_ID")
        if (not isinstance(now, datetime) or now.utcoffset() is None
                or not isinstance(claim_expires_at, datetime)
                or claim_expires_at.utcoffset() is None or claim_expires_at <= now):
            raise ValueError("REMINDER_PUSH:INVALID_CLAIM_WINDOW")
        with db.no_autoflush:
            if _pending_reminder_target(db, tenant_id, reminder_id, run_id):
                return None
            # Read IDs only before locking; the resolver locks current authority
            # context first, then this method locks schedule and Run in that order.
            owner = db.execute(select(TenantMembership.user_id, ReminderSchedule.owner_membership_id)
                .join(ReminderSchedule, (ReminderSchedule.tenant_id == TenantMembership.tenant_id) &
                      (ReminderSchedule.owner_membership_id == TenantMembership.membership_id))
                .join(ReminderRun, (ReminderRun.tenant_id == ReminderSchedule.tenant_id) &
                      (ReminderRun.reminder_id == ReminderSchedule.reminder_id))
                .where(ReminderRun.tenant_id == tenant_id, ReminderRun.reminder_id == reminder_id,
                       ReminderRun.run_id == run_id)).one_or_none()
            if owner is None:
                return None
            try:
                snapshot = LineAccountLinkService().resolve_reminder_line_recipient(
                    db, tenant_id=tenant_id, owner_user_id=owner.user_id,
                    owner_membership_id=owner.owner_membership_id,
                )
            except LineAccountLinkError:
                return None
            schedule = db.scalar(select(ReminderSchedule).where(
                ReminderSchedule.tenant_id == tenant_id,
                ReminderSchedule.reminder_id == reminder_id,
            ).with_for_update().execution_options(populate_existing=True))
            run = db.scalar(select(ReminderRun).where(
                ReminderRun.tenant_id == tenant_id, ReminderRun.reminder_id == reminder_id,
                ReminderRun.run_id == run_id,
            ).with_for_update().execution_options(populate_existing=True))
        if (schedule is None or run is None or run.status != "PENDING"
                or schedule.owner_membership_id != snapshot.owner_membership_id
                or not schedule.enabled or run.scheduled_for > now
                or (run.push_next_attempt_at is not None and run.push_next_attempt_at > now)
                or run.push_reserved_attempt_count >= 3
                or (run.push_claim_token is not None
                    and (run.push_claim_expires_at is None
                         or run.push_claim_expires_at > now))):
            return None
        current = {
            "version": 1,
            "action_id": str(run.run_id),
            "external_system": "LINE_MESSAGING_API",
            "owner_user_id": str(snapshot.owner_user_id),
            "owner_membership_id": str(snapshot.owner_membership_id),
            "identity_link_id": str(snapshot.identity_link_id),
            "lifecycle_event_id": str(snapshot.lifecycle_event_id),
            "line_subject": snapshot.line_subject,
            "issuer": snapshot.issuer,
            "line_provider_id": snapshot.line_provider_id,
            "binding_id": str(snapshot.binding_id),
            "line_channel_id": snapshot.line_channel_id,
            "credential_ref": str(snapshot.credential_ref),
            "credential_updated_at": snapshot.credential_updated_at.isoformat(),
        }
        facts = run.push_action_facts
        if facts is None:
            # No Action exists before the first reservation. Keep the text private
            # in JSONB and the returned request; never put it in repr or an Event.
            facts = current | {
                "body": schedule.reminder_text,
                "retry_key": str(uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"aibox.reminder.line_push.v1:{run.run_id}:{run.idempotency_key}",
                )),
            }
        elif not isinstance(facts, dict) or any(facts.get(key) != value for key, value in current.items()):
            return None
        history = list(run.push_attempt_history or [])
        if history and history[-1].get("reconciliation_status") in {
            "ACCEPTED", "REJECTED", "RETRY_EXHAUSTED",
        }:
            return None
        if len(history) != run.push_reserved_attempt_count:
            return None
        token = uuid.uuid4()
        history.append({
            "execution_attempt": run.push_reserved_attempt_count + 1,
            "claim_token": str(token),
            "reserved_at": now.isoformat(),
            "finished_at": None,
            "last_execution_status": "RESERVED",
            "typed_outcome": None,
            "external_result_id": None,
            "http_status": None,
            "result_summary": None,
            "error_class": None,
            "error_code": None,
            "reconciliation_status": "PENDING",
        })
        run.push_action_facts = facts
        run.push_claim_token = token
        run.push_claim_expires_at = claim_expires_at
        run.push_next_attempt_at = None
        run.push_reserved_attempt_count += 1
        run.push_first_reserved_at = run.push_first_reserved_at or now
        run.push_attempt_history = history
        db.flush([run])
        return ReminderPushClaim(token, ReminderLinePushRequest(
            tenant_id=tenant_id,
            binding_id=UUID(facts["binding_id"]),
            line_provider_id=facts["line_provider_id"],
            line_channel_id=facts["line_channel_id"],
            channel_access_token_ref=UUID(facts["credential_ref"]),
            expected_credential_metadata_marker=datetime.fromisoformat(facts["credential_updated_at"]),
            line_subject=facts["line_subject"], body=facts["body"],
            retry_key=UUID(facts["retry_key"]),
        ))

    @staticmethod
    def admit(db, *, tenant_id: UUID, reminder_id: UUID, run_id: UUID,
              claim_token: UUID, now: datetime) -> bool:
        """Recheck committed Product authority immediately before an SDK call.

        The caller must close this short transaction before calling the adapter.
        A later revocation remains a residual race; no lock crosses the network.
        """
        from app.line_account_link_service import LineAccountLinkError, LineAccountLinkService

        if (not all(isinstance(value, UUID) for value in (tenant_id, reminder_id, run_id, claim_token))
                or not isinstance(now, datetime) or now.utcoffset() is None):
            raise ValueError("REMINDER_PUSH:INVALID_ADMISSION")
        with db.no_autoflush:
            if _pending_reminder_target(db, tenant_id, reminder_id, run_id):
                return False
            owner = db.execute(select(TenantMembership.user_id, ReminderSchedule.owner_membership_id)
                .join(ReminderSchedule, (ReminderSchedule.tenant_id == TenantMembership.tenant_id) &
                      (ReminderSchedule.owner_membership_id == TenantMembership.membership_id))
                .join(ReminderRun, (ReminderRun.tenant_id == ReminderSchedule.tenant_id) &
                      (ReminderRun.reminder_id == ReminderSchedule.reminder_id))
                .where(ReminderRun.tenant_id == tenant_id, ReminderRun.reminder_id == reminder_id,
                       ReminderRun.run_id == run_id)).one_or_none()
            if owner is None:
                return False
            try:
                snapshot = LineAccountLinkService().resolve_reminder_line_recipient(
                    db, tenant_id=tenant_id, owner_user_id=owner.user_id,
                    owner_membership_id=owner.owner_membership_id,
                )
            except LineAccountLinkError:
                return False
            schedule = db.scalar(select(ReminderSchedule).where(
                ReminderSchedule.tenant_id == tenant_id,
                ReminderSchedule.reminder_id == reminder_id,
            ).with_for_update().execution_options(populate_existing=True))
            run = db.scalar(select(ReminderRun).where(
                ReminderRun.tenant_id == tenant_id, ReminderRun.reminder_id == reminder_id,
                ReminderRun.run_id == run_id,
            ).with_for_update().execution_options(populate_existing=True))
        if (schedule is None or run is None or not schedule.enabled
                or schedule.owner_membership_id != snapshot.owner_membership_id
                or run.status != "PENDING" or run.scheduled_for > now
                or run.push_claim_token != claim_token
                or run.push_claim_expires_at is None or run.push_claim_expires_at <= now
                or run.push_next_attempt_at is not None):
            return False
        history = run.push_attempt_history or []
        if (not history or history[-1].get("claim_token") != str(claim_token)
                or history[-1].get("finished_at") is not None):
            return False
        return _frozen_push_authority_matches(run, snapshot)

    @staticmethod
    def record_result(db, *, tenant_id: UUID, reminder_id: UUID, run_id: UUID,
                      claim_token: UUID, result: ReminderLinePushResult, now: datetime) -> bool:
        from app.line_messaging_adapter import ReminderLinePushKind, ReminderLinePushResult
        if (not isinstance(claim_token, UUID) or not isinstance(result, ReminderLinePushResult)
                or not isinstance(result.kind, ReminderLinePushKind)
                or not isinstance(now, datetime) or now.utcoffset() is None):
            raise ValueError("REMINDER_PUSH:INVALID_RESULT")
        with db.no_autoflush:
            if _pending_reminder_target(db, tenant_id, reminder_id, run_id):
                return False
            owner_id = db.scalar(select(ReminderSchedule.owner_membership_id).where(
                ReminderSchedule.tenant_id == tenant_id,
                ReminderSchedule.reminder_id == reminder_id,
            ))
            if owner_id is None:
                return False
            db.scalar(select(TenantMembership).where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.membership_id == owner_id,
            ).with_for_update())
            schedule = db.scalar(select(ReminderSchedule).where(
                ReminderSchedule.tenant_id == tenant_id,
                ReminderSchedule.reminder_id == reminder_id,
            ).with_for_update())
            if schedule is None:
                return False
            run = db.scalar(select(ReminderRun).where(
                ReminderRun.tenant_id == tenant_id, ReminderRun.reminder_id == reminder_id,
                ReminderRun.run_id == run_id,
            ).with_for_update().execution_options(populate_existing=True))
        if run is None or run.push_claim_token != claim_token:
            return False
        history = list(run.push_attempt_history or [])
        if not history or history[-1].get("claim_token") != str(claim_token) or history[-1].get("finished_at") is not None:
            return False
        if result.kind in {ReminderLinePushKind.ACCEPTED, ReminderLinePushKind.ALREADY_ACCEPTED}:
            reconciliation = "ACCEPTED"
        elif result.kind is ReminderLinePushKind.UNKNOWN_TRANSIENT:
            reconciliation = "PENDING" if run.push_reserved_attempt_count < 3 else "RETRY_EXHAUSTED"
        else:
            reconciliation = "REJECTED"
        safe_id = result.accepted_request_id or result.request_id
        if not isinstance(safe_id, str) or _SAFE_RESULT_ID.fullmatch(safe_id) is None:
            safe_id = None
        reason = result.reason if isinstance(result.reason, str) and result.reason in _SAFE_REASON else None
        http_status = result.http_status if type(result.http_status) is int and 100 <= result.http_status <= 599 else None
        history[-1] = history[-1] | {
            "finished_at": now.isoformat(),
            "last_execution_status": "FINISHED",
            "typed_outcome": result.kind.value,
            "external_result_id": safe_id,
            "http_status": http_status,
            "result_summary": result.kind.value,
            "error_class": None if reconciliation == "ACCEPTED" else result.kind.value,
            "error_code": reason,
            "reconciliation_status": reconciliation,
        }
        run.push_attempt_history = history
        run.push_claim_token = None
        run.push_claim_expires_at = None
        if reconciliation == "PENDING":
            delay = timedelta(minutes=1 if run.push_reserved_attempt_count == 1 else 5)
            run.push_next_attempt_at = now + delay
        else:
            run.push_next_attempt_at = None
        db.flush([run])
        return True


class ReminderPushWorker:
    """Action-only LINE delivery seam; deliberately not in the production factory."""

    def __init__(self, session_factory, sender, *, claim_lease: timedelta,
                 clock: Callable[[], datetime] | None = None):
        from app.line_messaging_adapter import LineMessagingAdapter
        if not isinstance(sender, LineMessagingAdapter):
            raise ValueError("REMINDER_PUSH:INVALID_SENDER")
        if not isinstance(claim_lease, timedelta) or claim_lease <= timedelta(0):
            raise ValueError("REMINDER_PUSH:INVALID_CLAIM_LEASE")
        self.session_factory = session_factory
        self.sender = sender
        self.claim_lease = claim_lease
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _defer_or_finish(self, payload: ReminderPayload, *, now: datetime) -> None:
        from pgqueuer.errors import RetryRequested

        with self.session_factory() as db:
            run = db.scalar(select(ReminderRun).where(
                ReminderRun.tenant_id == payload.tenant_id,
                ReminderRun.reminder_id == payload.reminder_id,
                ReminderRun.run_id == payload.run_id,
            ))
            if run is None or run.status != "PENDING":
                return
            history = run.push_attempt_history or []
            if history and history[-1].get("reconciliation_status") in {
                "ACCEPTED", "REJECTED", "RETRY_EXHAUSTED",
            }:
                return
            if run.push_claim_token is not None and run.push_claim_expires_at is not None:
                if run.push_claim_expires_at > now:
                    raise RetryRequested(
                        delay=run.push_claim_expires_at - now,
                        reason="REMINDER_PUSH:CLAIM_ACTIVE",
                    )
            if run.push_next_attempt_at is not None and run.push_next_attempt_at > now:
                raise RetryRequested(
                    delay=run.push_next_attempt_at - now,
                    reason="REMINDER_PUSH:NOT_DUE",
                )
            if run.push_reserved_attempt_count >= 3 and history and history[-1].get("finished_at") is None:
                # A third committed reservation has no trustworthy provider result.
                # Hold the original job; no fourth slot or invented terminal state.
                raise RuntimeError("REMINDER_PUSH:UNRESOLVED_THIRD_RESERVATION")
            if run.push_claim_token is not None and run.push_claim_expires_at is not None:
                raise RetryRequested(delay=timedelta(seconds=1), reason="REMINDER_PUSH:CLAIM_EXPIRED")
            if history:
                # A previous UNKNOWN still needs an explicit disposition. If
                # fresh authority now refuses a new claim, keep the job held.
                raise RuntimeError("REMINDER_PUSH:UNRESOLVED_AUTHORITY")

    def process(self, payload: ReminderPayload) -> None:
        from app.line_messaging_adapter import ReminderLinePushKind, ReminderLinePushResult
        from pgqueuer.errors import RetryRequested

        if not isinstance(payload, ReminderPayload):
            raise ValueError("REMINDER_PUSH:INVALID_PAYLOAD")
        now = self.clock()
        with self.session_factory() as db:
            claim = ReminderPushActionService.claim(
                db, tenant_id=payload.tenant_id, reminder_id=payload.reminder_id,
                run_id=payload.run_id, now=now,
                claim_expires_at=now + self.claim_lease,
            )
            if claim is not None:
                db.commit()
        if claim is None:
            self._defer_or_finish(payload, now=now)
            return

        # This transaction closes before the adapter opens its credential
        # transaction or calls the SDK. A later revoke is a residual race.
        admission_now = self.clock()
        with self.session_factory() as db:
            admitted = ReminderPushActionService.admit(
                db, tenant_id=payload.tenant_id, reminder_id=payload.reminder_id,
                run_id=payload.run_id, claim_token=claim.claim_token, now=admission_now,
            )
            db.commit()
        if not admitted:
            with self.session_factory() as db:
                run = db.get(ReminderRun, payload.run_id)
                current = (run is not None and run.push_claim_token == claim.claim_token
                           and run.push_claim_expires_at is not None
                           and run.push_claim_expires_at > admission_now)
                prior_unknown = (current and any(
                    entry.get("typed_outcome") == "UNKNOWN_TRANSIENT"
                    and entry.get("reconciliation_status") == "PENDING"
                    for entry in (run.push_attempt_history or [])[:-1]
                ))
            if current:
                if prior_unknown:
                    # This claim made no SDK call, but cannot settle an older
                    # UNKNOWN provider result. Keep the original job held.
                    raise RuntimeError("REMINDER_PUSH:UNRESOLVED_PRIOR_UNKNOWN")
                with self.session_factory() as db:
                    recorded = ReminderPushActionService.record_result(
                        db, tenant_id=payload.tenant_id, reminder_id=payload.reminder_id,
                        run_id=payload.run_id, claim_token=claim.claim_token,
                        result=ReminderLinePushResult(ReminderLinePushKind.PERMISSION_REJECTED),
                        now=admission_now,
                    )
                    db.commit()
                if recorded:
                    return
            self._defer_or_finish(payload, now=self.clock())
            return

        result = self.sender.push_reminder(claim.request)
        result_now = self.clock()
        with self.session_factory() as db:
            recorded = ReminderPushActionService.record_result(
                db, tenant_id=payload.tenant_id, reminder_id=payload.reminder_id,
                run_id=payload.run_id, claim_token=claim.claim_token,
                result=result, now=result_now,
            )
            db.commit()
        if result.kind is ReminderLinePushKind.UNKNOWN_TRANSIENT or not recorded:
            self._defer_or_finish(payload, now=self.clock())


class ReminderAcceptedFinalizer:
    """Settle one durable Provider acceptance in the Product transaction."""

    def __init__(self, session_factory, dispatcher_factory=None, *,
                 clock: Callable[[], datetime] | None = None):
        self.session_factory = session_factory
        if dispatcher_factory is None:
            from app.pgqueuer_runtime import PgQueuerBackgroundJobDispatcher
            dispatcher_factory = PgQueuerBackgroundJobDispatcher
        self.dispatcher_factory = dispatcher_factory
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def process(self, payload: ReminderPayload) -> bool:
        with self.session_factory() as db:
            # Match set_enabled's Tenant -> Schedule lock order. Event's tenant
            # FK also takes a key-share lock during commit; locking Tenant first
            # avoids a cycle with disable while preserving historic acceptance.
            tenant_id = db.scalar(select(Tenant.tenant_id).where(
                Tenant.tenant_id == payload.tenant_id,
            ).with_for_update())
            if tenant_id is None:
                return False
            # Schedule -> Run serializes the terminal fence with enable changes
            # and concurrent finalizers. Historic acceptance needs no fresh ACL.
            schedule = db.scalar(select(ReminderSchedule).where(
                ReminderSchedule.tenant_id == payload.tenant_id,
                ReminderSchedule.reminder_id == payload.reminder_id,
            ).with_for_update())
            if schedule is None:
                return False
            run = db.scalar(select(ReminderRun).where(
                ReminderRun.tenant_id == payload.tenant_id,
                ReminderRun.reminder_id == payload.reminder_id,
                ReminderRun.run_id == payload.run_id,
            ).with_for_update())
            if run is None or run.status != "PENDING":
                return False
            history = run.push_attempt_history or []
            if (not history or history[-1].get("reconciliation_status") != "ACCEPTED"
                    or history[-1].get("typed_outcome") not in {"ACCEPTED", "ALREADY_ACCEPTED"}
                    or history[-1].get("finished_at") is None):
                return False
            now = self.clock()
            run.started_at = run.started_at or now
            run.execution_attempt += 1
            run.status = "SUCCEEDED"
            run.error_code = None
            run.finished_at = now
            db.add(Event(tenant_id=run.tenant_id, event_type="reminder.run_succeeded",
                source="gateway.reminder_worker", resource_type="reminder",
                resource_id=str(schedule.reminder_id), trace_id=str(run.run_id), payload={
                    "reminder_id": str(schedule.reminder_id), "run_id": str(run.run_id),
                    "trigger": run.trigger,
                }))
            if run.trigger == "SCHEDULED":
                if schedule.mode == "ONCE":
                    schedule.status = "COMPLETED"
                    schedule.next_run_at = None
                elif schedule.enabled and schedule.next_run_at == run.scheduled_for:
                    rule = ScheduleRecurrence(mode=schedule.mode, timezone=schedule.timezone,
                        local_time=schedule.local_time, weekday=schedule.weekday,
                        monthday=schedule.monthday, cron_expression=schedule.cron_expression)
                    next_due = rule.next_occurrence(run.scheduled_for)
                    schedule.next_run_at = next_due
                    if next_due > now:
                        next_run = ReminderRun(tenant_id=run.tenant_id, reminder_id=run.reminder_id,
                            trigger="SCHEDULED",
                            idempotency_key=f"scheduled:{schedule.reminder_id}:{next_due.isoformat()}",
                            scheduled_for=next_due)
                        db.add(next_run)
                        db.flush()
                        self.dispatcher_factory(db).enqueue_reminder(
                            ReminderPayload(run.tenant_id, run.reminder_id, next_run.run_id),
                            execute_after=max(timedelta(0), next_due - datetime.now(timezone.utc)))
            db.commit()
            return True


class ReminderDeliveryProcessor:
    """Production Reminder job: durable Action first, accepted-only settlement."""

    def __init__(self, session_factory, sender, *, claim_lease: timedelta,
                 dispatcher_factory=None, clock: Callable[[], datetime] | None = None):
        self.action = ReminderPushWorker(session_factory, sender,
            claim_lease=claim_lease, clock=clock)
        self.finalizer = ReminderAcceptedFinalizer(session_factory,
            dispatcher_factory, clock=clock)

    def process(self, payload: ReminderPayload) -> None:
        self.action.process(payload)
        self.finalizer.process(payload)


def recover_pending_reminder_pushes(session_factory, dispatcher_factory, *,
                                    has_retained_job: Callable) -> None:
    """Recreate lost derived queue work, retaining the original job if present."""
    from app.line_account_link_service import LineAccountLinkError, LineAccountLinkService

    if not callable(has_retained_job):
        raise ValueError("REMINDER_PUSH:INVALID_RETAINED_JOB_PROBE")
    now = datetime.now(timezone.utc)
    with session_factory() as db:
        dispatcher = dispatcher_factory(db)
        for run in db.scalars(select(ReminderRun).where(ReminderRun.status == "PENDING")).yield_per(100):
            history = run.push_attempt_history or []
            if history and history[-1].get("reconciliation_status") in {
                "ACCEPTED", "REJECTED", "RETRY_EXHAUSTED",
            }:
                continue
            payload = ReminderPayload(run.tenant_id, run.reminder_id, run.run_id)
            retained = has_retained_job(db, payload)
            if type(retained) is not bool:
                raise ValueError("REMINDER_PUSH:INVALID_RETAINED_JOB_PROBE")
            if retained:
                continue
            if (run.push_reserved_attempt_count >= 3 and history
                    and history[-1].get("finished_at") is None):
                # The unresolved third reservation needs a future product
                # decision. Do not reconstruct endless jobs around a held one.
                continue
            if history:
                schedule = db.get(ReminderSchedule, run.reminder_id)
                if schedule is None or not schedule.enabled or schedule.tenant_id != run.tenant_id:
                    continue
                owner = db.get(TenantMembership, schedule.owner_membership_id)
                if owner is None:
                    continue
                try:
                    snapshot = LineAccountLinkService().resolve_reminder_line_recipient(
                        db, tenant_id=run.tenant_id, owner_user_id=owner.user_id,
                        owner_membership_id=owner.membership_id,
                    )
                except LineAccountLinkError:
                    continue
                if not _frozen_push_authority_matches(run, snapshot):
                    continue
            due = run.push_next_attempt_at or run.push_claim_expires_at or run.scheduled_for
            dispatcher.enqueue_reminder(payload,
                execute_after=max(timedelta(0), due - now))
        db.commit()


def recover_pending_reminder_deliveries(session_factory, dispatcher_factory, *,
                                        has_retained_job: Callable,
                                        resume_failed_job: Callable) -> None:
    """Settle accepted queue loss or resume its exact retained failed job."""
    if not callable(has_retained_job) or not callable(resume_failed_job):
        raise ValueError("REMINDER_PUSH:INVALID_RECOVERY_PROBE")
    with session_factory() as db:
        payloads = [ReminderPayload(run.tenant_id, run.reminder_id, run.run_id)
            for run in db.scalars(select(ReminderRun).where(ReminderRun.status == "PENDING"))]
    finalizer = ReminderAcceptedFinalizer(session_factory, dispatcher_factory)
    for payload in payloads:
        with session_factory() as db:
            run = db.scalar(select(ReminderRun).where(
                ReminderRun.tenant_id == payload.tenant_id,
                ReminderRun.reminder_id == payload.reminder_id,
                ReminderRun.run_id == payload.run_id,
            ))
            history = (run.push_attempt_history or []) if run is not None else []
            accepted = (run is not None and run.status == "PENDING" and history
                and history[-1].get("reconciliation_status") == "ACCEPTED"
                and history[-1].get("typed_outcome") in {"ACCEPTED", "ALREADY_ACCEPTED"})
            if not accepted:
                continue
            retained = has_retained_job(db, payload)
            if type(retained) is not bool:
                raise ValueError("REMINDER_PUSH:INVALID_RETAINED_JOB_PROBE")
            if retained:
                resume_failed_job(db, payload)
                db.commit()
                continue
        # No queue identity survived: a committed acceptance can settle without
        # reconstructing a job, reservation, credential read or Provider call.
        finalizer.process(payload)
    recover_pending_reminder_pushes(session_factory, dispatcher_factory,
        has_retained_job=has_retained_job)


def register_reminder_push_entrypoint(
        queue, processor: ReminderPushWorker | ReminderDeliveryProcessor):
    """Register one Reminder topic with its selected processor."""
    @queue.entrypoint(REMINDER_ENTRYPOINT, concurrency_limit=1, on_failure="hold")
    async def reminder_push(job):
        try:
            payload = ReminderPayload.from_bytes(job.payload)
        except Exception:
            raise RuntimeError("REMINDER_PUSH:INVALID_PAYLOAD") from None
        await asyncio.to_thread(processor.process, payload)
    return reminder_push


class ReminderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reminder_text: str
    timezone: str = "Asia/Taipei"
    scheduled_for: datetime

    @field_validator("reminder_text")
    @classmethod
    def text_bounded(cls, value):
        value = value.strip()
        if not 1 <= len(value) <= 2000:
            raise ValueError("提醒文字須為 1 至 2000 字")
        return value

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value):
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("時區須為有效 IANA 名稱") from None
        return value

    @field_validator("scheduled_for")
    @classmethod
    def future_aware(cls, value):
        if value.utcoffset() is None or value <= datetime.now(timezone.utc):
            raise ValueError("提醒時間須包含時區且晚於現在")
        return value.astimezone(timezone.utc)


class RecurringCreate(BaseModel):
    """Service-only recurring rule; no public HTTP target is added here."""

    model_config = ConfigDict(extra="forbid")
    reminder_text: str
    mode: str
    timezone: str = "Asia/Taipei"
    local_time: str | None = None
    weekday: int | None = None
    monthday: int | None = None
    cron_expression: str | None = None

    @field_validator("reminder_text")
    @classmethod
    def text_bounded(cls, value):
        return ReminderCreate.text_bounded(value)

    @field_validator("timezone")
    @classmethod
    def valid_zone(cls, value):
        return ReminderCreate.valid_zone(value)


def require_owner(db, tenant_id, membership_id):
    owner = db.scalar(select(TenantMembership).join(Tenant).join(User).where(
        TenantMembership.tenant_id == tenant_id, TenantMembership.membership_id == membership_id,
        TenantMembership.membership_status == "ACTIVE", Tenant.status == "ACTIVE", User.status == "ACTIVE").with_for_update())
    if owner is None:
        raise HTTPException(403, "提醒擁有者目前無有效權限")
    return owner


def owned_schedule(db, tenant_id, membership_id, reminder_id, *, lock=False):
    require_owner(db, tenant_id, membership_id)
    query = select(ReminderSchedule).where(ReminderSchedule.tenant_id == tenant_id,
        ReminderSchedule.owner_membership_id == membership_id, ReminderSchedule.reminder_id == reminder_id)
    if lock:
        query = query.with_for_update()
    result = db.scalar(query)
    if result is None:
        raise HTTPException(404, "找不到提醒")
    return result


class ReminderService:
    @staticmethod
    def create(db, tenant_id, membership_id, request, dispatcher):
        require_owner(db, tenant_id, membership_id)
        # Revalidate at service admission, including callers bypassing HTTP parsing.
        try:
            request = ReminderCreate.model_validate(request.model_dump())
        except ValidationError:
            raise HTTPException(422, "提醒輸入已失效，請重新確認時間與設定") from None
        schedule = ReminderSchedule(tenant_id=tenant_id, owner_membership_id=membership_id,
            reminder_text=request.reminder_text, timezone=request.timezone,
            scheduled_for=request.scheduled_for, next_run_at=request.scheduled_for)
        db.add(schedule)
        db.flush()
        run = ReminderRun(tenant_id=tenant_id, reminder_id=schedule.reminder_id,
            trigger="SCHEDULED", idempotency_key=f"scheduled:{schedule.reminder_id}:{schedule.scheduled_for.isoformat()}", scheduled_for=schedule.scheduled_for)
        db.add(run)
        db.flush()
        dispatcher.enqueue_reminder(ReminderPayload(tenant_id, schedule.reminder_id, run.run_id),
            execute_after=max(timedelta(0), schedule.scheduled_for - datetime.now(timezone.utc)))
        return schedule

    @staticmethod
    def create_recurring(db, tenant_id, membership_id, request, dispatcher):
        require_owner(db, tenant_id, membership_id)
        try:
            request = RecurringCreate.model_validate(request.model_dump() if isinstance(request, BaseModel) else request)
            rule = ScheduleRecurrence(mode=request.mode, timezone=request.timezone,
                local_time=request.local_time, weekday=request.weekday, monthday=request.monthday,
                cron_expression=request.cron_expression)
            first_due = rule.next_occurrence(datetime.now(timezone.utc))
        except (ValidationError, ValueError):
            raise HTTPException(422, "週期提醒設定無效") from None
        schedule = ReminderSchedule(tenant_id=tenant_id, owner_membership_id=membership_id,
            reminder_text=request.reminder_text, timezone=request.timezone,
            scheduled_for=first_due, mode=request.mode, local_time=request.local_time,
            weekday=request.weekday, monthday=request.monthday,
            cron_expression=request.cron_expression, next_run_at=first_due, enabled=True)
        db.add(schedule)
        db.flush()
        run = ReminderRun(tenant_id=tenant_id, reminder_id=schedule.reminder_id,
            trigger="SCHEDULED", idempotency_key=f"scheduled:{schedule.reminder_id}:{first_due.isoformat()}",
            scheduled_for=first_due)
        db.add(run)
        db.flush()
        dispatcher.enqueue_reminder(ReminderPayload(tenant_id, schedule.reminder_id, run.run_id),
            execute_after=max(timedelta(0), first_due - datetime.now(timezone.utc)))
        return schedule

    @staticmethod
    def set_enabled(db, tenant_id, membership_id, reminder_id, enabled, dispatcher):
        schedule = owned_schedule(db, tenant_id, membership_id, reminder_id, lock=True)
        if schedule.mode == "ONCE":
            raise HTTPException(409, "單次提醒不使用週期啟停")
        if type(enabled) is not bool:
            raise HTTPException(422, "提醒啟停設定無效")
        if schedule.enabled == enabled:
            return schedule
        now = datetime.now(timezone.utc)
        if not enabled:
            schedule.enabled = False
            schedule.next_run_at = None
            pending = db.scalars(select(ReminderRun).where(
                ReminderRun.tenant_id == tenant_id, ReminderRun.reminder_id == reminder_id,
                ReminderRun.trigger == "SCHEDULED", ReminderRun.status == "PENDING").with_for_update()).all()
            for run in pending:
                if (run.execution_attempt == 0 and run.started_at is None
                        and run.push_reserved_attempt_count == 0
                        and not run.push_attempt_history):
                    run.status = "FAILED"
                    run.error_code = "REMINDER:SCHEDULE_DISABLED"
                    run.finished_at = now
            return schedule

        rule = ScheduleRecurrence(mode=schedule.mode, timezone=schedule.timezone,
            local_time=schedule.local_time, weekday=schedule.weekday,
            monthday=schedule.monthday, cron_expression=schedule.cron_expression)
        occupied = set(db.scalars(select(ReminderRun.scheduled_for).where(
            ReminderRun.tenant_id == tenant_id, ReminderRun.reminder_id == reminder_id,
            ReminderRun.trigger == "SCHEDULED", ReminderRun.scheduled_for > now)).all())
        cursor = now
        for _ in range(len(occupied) + 1):
            due = rule.next_occurrence(cursor)
            if due not in occupied:
                break
            cursor = due
        else:
            raise RuntimeError("REMINDER:NO_UNOCCUPIED_FUTURE_SLOT")
        run = ReminderRun(tenant_id=tenant_id, reminder_id=reminder_id,
            trigger="SCHEDULED", idempotency_key=f"scheduled:{reminder_id}:{due.isoformat()}",
            scheduled_for=due)
        db.add(run)
        db.flush()
        dispatcher.enqueue_reminder(ReminderPayload(tenant_id, reminder_id, run.run_id),
            execute_after=max(timedelta(0), due - datetime.now(timezone.utc)))
        schedule.enabled = True
        schedule.next_run_at = due
        return schedule

    @staticmethod
    def list(db, tenant_id, membership_id):
        require_owner(db, tenant_id, membership_id)
        return db.scalars(select(ReminderSchedule).where(ReminderSchedule.tenant_id == tenant_id,
            ReminderSchedule.owner_membership_id == membership_id).order_by(ReminderSchedule.created_at)).all()

    @staticmethod
    def runs(db, tenant_id, membership_id, reminder_id):
        owned_schedule(db, tenant_id, membership_id, reminder_id)
        return db.scalars(select(ReminderRun).where(ReminderRun.tenant_id == tenant_id,
            ReminderRun.reminder_id == reminder_id).order_by(ReminderRun.created_at)).all()

    @staticmethod
    def run_now(db, tenant_id, membership_id, reminder_id, key, dispatcher):
        key = "manual:" + str(UUID(str(key)))
        schedule = owned_schedule(db, tenant_id, membership_id, reminder_id, lock=True)
        # Serializes tenant-wide key reuse, including concurrent different schedules.
        db.execute(select(Tenant.tenant_id).where(Tenant.tenant_id == tenant_id).with_for_update())
        run = db.scalar(select(ReminderRun).where(ReminderRun.tenant_id == tenant_id, ReminderRun.idempotency_key == key))
        if run is not None:
            if run.reminder_id != reminder_id or run.trigger != "MANUAL":
                raise HTTPException(409, "冪等鍵已用於其他提醒執行")
            return run
        if schedule.mode != "ONCE" and not schedule.enabled:
            raise HTTPException(409, "週期提醒已停用")
        run = ReminderRun(tenant_id=tenant_id, reminder_id=schedule.reminder_id, trigger="MANUAL",
            idempotency_key=key, scheduled_for=datetime.now(timezone.utc))
        db.add(run)
        db.flush()
        dispatcher.enqueue_reminder(ReminderPayload(tenant_id, reminder_id, run.run_id), execute_after=timedelta(0))
        return run


class ReminderProcessor:
    def __init__(self, session_factory, dispatcher_factory=None):
        self.session_factory = session_factory
        if dispatcher_factory is None:
            from app.pgqueuer_runtime import PgQueuerBackgroundJobDispatcher
            dispatcher_factory = PgQueuerBackgroundJobDispatcher
        self.dispatcher_factory = dispatcher_factory

    def process(self, payload):
        with self.session_factory() as db:
            # Inspect IDs only, then use the same owner -> schedule -> run lock
            # order as admission. Re-read the exact run after acquiring locks.
            owner_id = db.scalar(select(ReminderSchedule.owner_membership_id).join(ReminderRun,
                (ReminderRun.tenant_id == ReminderSchedule.tenant_id) &
                (ReminderRun.reminder_id == ReminderSchedule.reminder_id)).where(
                ReminderRun.tenant_id == payload.tenant_id, ReminderRun.reminder_id == payload.reminder_id,
                ReminderRun.run_id == payload.run_id, ReminderRun.status == "PENDING"))
            if owner_id is None:
                return
            owner_active = True
            try:
                require_owner(db, payload.tenant_id, owner_id)
            except HTTPException:
                owner_active = False
            schedule = db.scalar(select(ReminderSchedule).where(ReminderSchedule.tenant_id == payload.tenant_id,
                ReminderSchedule.reminder_id == payload.reminder_id).with_for_update())
            run = db.scalar(select(ReminderRun).where(ReminderRun.tenant_id == payload.tenant_id,
                ReminderRun.reminder_id == payload.reminder_id, ReminderRun.run_id == payload.run_id).with_for_update())
            if schedule is None or run is None or run.status != "PENDING":
                return
            now = datetime.now(timezone.utc)
            if run.scheduled_for > now:
                raise RuntimeError("REMINDER:NOT_DUE")
            run.started_at = now
            run.execution_attempt += 1
            if not owner_active or schedule.owner_membership_id != owner_id:
                run.status, run.error_code = "FAILED", "REMINDER:OWNER_INACTIVE"
            else:
                db.add(Event(tenant_id=run.tenant_id, event_type="reminder.run_succeeded",
                    source="gateway.reminder_worker", resource_type="reminder", resource_id=str(schedule.reminder_id),
                    trace_id=str(run.run_id),
                    payload={"reminder_id": str(schedule.reminder_id), "run_id": str(run.run_id), "trigger": run.trigger}))
                run.status = "SUCCEEDED"
                if run.trigger == "SCHEDULED":
                    if schedule.mode == "ONCE":
                        schedule.status = "COMPLETED"
                        schedule.next_run_at = None
                    elif schedule.enabled and schedule.next_run_at == run.scheduled_for:
                        rule = ScheduleRecurrence(mode=schedule.mode, timezone=schedule.timezone,
                            local_time=schedule.local_time, weekday=schedule.weekday,
                            monthday=schedule.monthday, cron_expression=schedule.cron_expression)
                        next_due = rule.next_occurrence(run.scheduled_for)
                        schedule.next_run_at = next_due
                        if next_due > now:
                            next_run = ReminderRun(tenant_id=run.tenant_id, reminder_id=run.reminder_id,
                                trigger="SCHEDULED",
                                idempotency_key=f"scheduled:{schedule.reminder_id}:{next_due.isoformat()}",
                                scheduled_for=next_due)
                            db.add(next_run)
                            db.flush()
                            self.dispatcher_factory(db).enqueue_reminder(
                                ReminderPayload(run.tenant_id, run.reminder_id, next_run.run_id),
                                execute_after=max(timedelta(0), next_due - datetime.now(timezone.utc)))
            run.finished_at = now
            db.commit()


def recover_pending_reminders(session_factory, dispatcher_factory):
    """Rebuild derived queue work, retaining Product run identity and due time.

    Queue dedupe protects concurrent startup; the processor's terminal fence
    handles a Run completing between this read and enqueue. No new Run is made.
    """
    with session_factory() as db:
        dispatcher = dispatcher_factory(db)
        for run in db.scalars(select(ReminderRun).where(ReminderRun.status == "PENDING")).yield_per(100):
            dispatcher.enqueue_reminder(ReminderPayload(run.tenant_id, run.reminder_id, run.run_id),
                execute_after=max(timedelta(0), run.scheduled_for - datetime.now(timezone.utc)))
        db.commit()


def register_reminder_entrypoint(queue, processor):
    @queue.entrypoint(REMINDER_ENTRYPOINT, concurrency_limit=1, on_failure="hold")
    async def reminder(job):
        try:
            payload = ReminderPayload.from_bytes(job.payload)
        except Exception:
            raise RuntimeError("REMINDER:INVALID_PAYLOAD") from None
        await asyncio.to_thread(processor.process, payload)
    return reminder
