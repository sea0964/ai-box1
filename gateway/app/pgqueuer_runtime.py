from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Protocol

from pgqueuer.adapters.persistence.qb import QueryQueueBuilder
from pgqueuer.domain.settings import DBSettings
from pgqueuer.errors import RetryRequested
from pgqueuer.models import Job
from pgqueuer.queries import SyncQueries
from psycopg import Connection, RawCursor
from psycopg.rows import dict_row
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.background_jobs import (
    DocumentCleanupJobPayload,
    GoogleDriveSyncJobPayload,
    ModelProviderAdminJobPayload,
    NasSmbSyncJobPayload,
    RuntimeIngestionJobPayload,
    RuntimeIngestionProcessFailed,
    ReminderPayload,
)


RUNTIME_INGESTION_ENTRYPOINT = "aibox.runtime_ingestion.v1"
DOCUMENT_CLEANUP_ENTRYPOINT = "aibox.document_cleanup.v1"
MODEL_PROVIDER_ADMIN_ENTRYPOINT = "aibox.model_provider_admin.v1"
GOOGLE_DRIVE_SYNC_ENTRYPOINT = "aibox.google_drive_sync.v1"
NAS_SMB_SYNC_ENTRYPOINT = "aibox.nas_smb_sync.v1"
PGQUEUER_SCHEMA = "aibox_queue"
_TRANSIENT_RUNTIME_FAILURES = {
    "RUNTIME:RATE_LIMITED",
    "RUNTIME:UNAVAILABLE",
    "RUNTIME:TIMEOUT",
}
_SAFE_CODE_PATTERN = re.compile(r"^[A-Z0-9_:-]{1,200}$")


def _reminder_queue_table(schema: str) -> str:
    if not isinstance(schema, str) or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema) is None:
        raise ValueError("REMINDER_PUSH:INVALID_QUEUE_SCHEMA")
    return f'"{schema}".pgqueuer'


def has_retained_reminder_job(db: Session, payload: ReminderPayload, *,
                              schema: str = PGQUEUER_SCHEMA) -> bool:
    """Read only the exact Reminder job identity and retained queue states."""
    table = _reminder_queue_table(schema)
    return bool(db.scalar(text(f"SELECT EXISTS (SELECT 1 FROM {table} "
        "WHERE entrypoint=:entrypoint AND dedupe_key=:key AND payload=:payload "
        "AND status IN ('queued', 'picked', 'failed'))"), {
            "entrypoint": "aibox.reminder_run.v1", "key": str(payload.run_id),
            "payload": payload.to_bytes(),
        }))


def resume_accepted_failed_reminder_job(db: Session, payload: ReminderPayload, *,
                                        schema: str = PGQUEUER_SCHEMA) -> bool:
    """Requeue the same held job only for a durable accepted, pending Run."""
    table = _reminder_queue_table(schema)
    log_table = f'"{schema}".pgqueuer_log'
    job_id = db.scalar(text(f"""
        WITH requeued AS (
            UPDATE {table} AS q
            SET status='queued', execute_after=NOW(), updated=NOW(),
                attempts=0, queue_manager_id=NULL
            WHERE q.id = (
                SELECT id FROM {table}
                WHERE entrypoint=:entrypoint AND dedupe_key=:key
                  AND payload=:payload AND status='failed'
                ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED
            )
              AND EXISTS (SELECT 1 FROM reminder_runs AS r
                  WHERE r.tenant_id=:tenant AND r.reminder_id=:reminder
                    AND r.run_id=:run AND r.status='PENDING'
                    AND r.push_attempt_history->-1->>'reconciliation_status'='ACCEPTED')
              AND NOT EXISTS (SELECT 1 FROM {table} AS active
                  WHERE active.entrypoint=:entrypoint AND active.dedupe_key=:key
                    AND active.status IN ('queued', 'picked'))
            RETURNING id, entrypoint, priority
        ), logged AS (
            INSERT INTO {log_table} (job_id, status, entrypoint, priority)
            SELECT id, 'queued', entrypoint, priority FROM requeued
            RETURNING job_id
        ) SELECT job_id FROM logged
    """), {"entrypoint": "aibox.reminder_run.v1", "key": str(payload.run_id),
        "payload": payload.to_bytes(), "tenant": payload.tenant_id,
        "reminder": payload.reminder_id, "run": payload.run_id})
    return job_id is not None


@dataclass
class _SQLAlchemyTransactionDriver:
    db: Session

    def fetch(self, query: str, *args: Any) -> list[dict]:
        connection = self.db.connection().connection.driver_connection
        if not isinstance(connection, Connection):
            raise RuntimeError("PgQueuer requires the SQLAlchemy psycopg driver")
        with RawCursor(connection, row_factory=dict_row) as cursor:
            cursor.execute(query, args or None)
            return cursor.fetchall()


class PgQueuerBackgroundJobDispatcher:
    def __init__(self, db: Session, *, schema: str = PGQUEUER_SCHEMA) -> None:
        settings = DBSettings(db_schema=schema)
        self._queries = SyncQueries(
            driver=_SQLAlchemyTransactionDriver(db),
            qbq=QueryQueueBuilder(settings=settings),
        )

    def enqueue_reminder(self, payload: ReminderPayload, *, execute_after: timedelta) -> bool:
        (job_id,) = self._queries.enqueue(
            "aibox.reminder_run.v1", payload.to_bytes(), execute_after=execute_after,
            dedupe_key=str(payload.run_id), on_conflict="skip",
        )
        return job_id is not None

    def enqueue_runtime_ingestion(
        self,
        payload: RuntimeIngestionJobPayload,
    ) -> bool:
        (job_id,) = self._queries.enqueue(
            RUNTIME_INGESTION_ENTRYPOINT,
            payload.to_bytes(),
            dedupe_key=payload.dedupe_key,
            on_conflict="skip",
        )
        return job_id is not None

    def enqueue_document_cleanup(
        self,
        payload: DocumentCleanupJobPayload,
    ) -> bool:
        (job_id,) = self._queries.enqueue(
            DOCUMENT_CLEANUP_ENTRYPOINT,
            payload.to_bytes(),
            dedupe_key=payload.dedupe_key,
            on_conflict="skip",
        )
        return job_id is not None

    def enqueue_model_provider_admin(
        self,
        payload: ModelProviderAdminJobPayload,
    ) -> bool:
        (job_id,) = self._queries.enqueue(
            MODEL_PROVIDER_ADMIN_ENTRYPOINT,
            payload.to_bytes(),
            dedupe_key=payload.dedupe_key,
            on_conflict="skip",
        )
        return job_id is not None

    def enqueue_google_drive_sync(
        self,
        payload: GoogleDriveSyncJobPayload,
    ) -> bool:
        (job_id,) = self._queries.enqueue(
            GOOGLE_DRIVE_SYNC_ENTRYPOINT,
            payload.to_bytes(),
            dedupe_key=payload.dedupe_key,
            on_conflict="skip",
        )
        return job_id is not None

    def enqueue_nas_smb_sync(
        self,
        payload: NasSmbSyncJobPayload,
    ) -> bool:
        (job_id,) = self._queries.enqueue(
            NAS_SMB_SYNC_ENTRYPOINT,
            payload.to_bytes(),
            dedupe_key=payload.dedupe_key,
            on_conflict="skip",
        )
        return job_id is not None


class RuntimeIngestionJobProcessor(Protocol):
    def process(
        self,
        payload: RuntimeIngestionJobPayload,
        *,
        recover_stalled_attempt: bool,
    ) -> None: ...


class RuntimeIngestionWorkerError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = (
            code
            if _SAFE_CODE_PATTERN.fullmatch(code)
            else "WORKER:INVALID_FAILURE_CODE"
        )
        super().__init__("Runtime ingestion worker failed.")


class RuntimeIngestionJobHandler:
    def __init__(
        self,
        processor: RuntimeIngestionJobProcessor,
        *,
        max_attempts: int = 3,
        initial_retry_delay: timedelta = timedelta(seconds=5),
        maximum_retry_delay: timedelta = timedelta(minutes=5),
    ) -> None:
        if max_attempts < 0:
            raise ValueError("max_attempts must be nonnegative")
        if initial_retry_delay < timedelta(0):
            raise ValueError("initial_retry_delay must be nonnegative")
        if maximum_retry_delay < initial_retry_delay:
            raise ValueError(
                "maximum_retry_delay must not be less than initial_retry_delay"
            )
        self._processor = processor
        self._max_attempts = max_attempts
        self._initial_retry_delay = initial_retry_delay
        self._maximum_retry_delay = maximum_retry_delay

    async def __call__(self, job: Job) -> None:
        try:
            if job.payload is None:
                raise ValueError("payload is required")
            payload = RuntimeIngestionJobPayload.from_bytes(job.payload)
        except Exception:
            raise RuntimeIngestionWorkerError("WORKER:INVALID_PAYLOAD") from None

        try:
            await asyncio.to_thread(
                self._processor.process,
                payload,
                recover_stalled_attempt=True,
            )
        except RuntimeIngestionProcessFailed as exc:
            code = (
                exc.code
                if _SAFE_CODE_PATTERN.fullmatch(exc.code)
                else "WORKER:INVALID_FAILURE_CODE"
            )
            if (
                code in _TRANSIENT_RUNTIME_FAILURES
                and job.attempts < self._max_attempts
            ):
                retry_delay = min(
                    self._initial_retry_delay * (2**job.attempts),
                    self._maximum_retry_delay,
                )
                raise RetryRequested(delay=retry_delay, reason=code) from None
            raise RuntimeIngestionWorkerError(code) from None
        except Exception:
            raise RuntimeIngestionWorkerError("WORKER:UNEXPECTED") from None


def register_runtime_ingestion_entrypoint(
    pgqueuer: Any,
    handler: RuntimeIngestionJobHandler,
) -> Any:
    @pgqueuer.entrypoint(
        RUNTIME_INGESTION_ENTRYPOINT,
        concurrency_limit=1,
        on_failure="hold",
    )
    async def runtime_ingestion(job: Job) -> None:
        await handler(job)

    return runtime_ingestion
