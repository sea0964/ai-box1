from __future__ import annotations

import asyncio
import importlib.metadata
import os
import time
from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID
from uuid import uuid4

import pytest
import psycopg
from pgqueuer import PgQueuer
from pgqueuer.adapters.drivers.psycopg import PsycopgDriver
from pgqueuer.adapters.persistence.qb import (
    QueryBuilderEnvironment,
    QueryQueueBuilder,
    QuerySchedulerBuilder,
)
from pgqueuer.queries import Queries
from pgqueuer.domain.settings import DBSettings, Durability
from pgqueuer.types import QueueExecutionMode
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.background_jobs import (
    DocumentCleanupJobPayload,
    DocumentCleanupProcessFailed,
    GoogleDriveSyncJobPayload,
    ModelProviderAdminJobPayload,
    NasSmbSyncJobPayload,
    RuntimeIngestionJobPayload,
)
from app.document_cleanup_worker import (
    DocumentCleanupJobHandler,
    register_document_cleanup_entrypoint,
)
from app.pgqueuer_runtime import (
    PgQueuerBackgroundJobDispatcher,
    RuntimeIngestionJobHandler,
    register_runtime_ingestion_entrypoint,
)
from app.runtime_ingestion_service import RuntimeIngestionFailed


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


def psycopg_database_url() -> str:
    return integration_database_url().replace("postgresql+psycopg://", "postgresql://")


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)
QUEUE_SETTINGS = DBSettings(db_schema="aibox_queue", durability=Durability.durable)


def install_queue_schema() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("DROP SCHEMA IF EXISTS aibox_queue CASCADE"))
        connection.exec_driver_sql(
            QueryBuilderEnvironment(settings=QUEUE_SETTINGS).build_install_query()
        )


@pytest.fixture(autouse=True)
def clean_queue_schema() -> None:
    install_queue_schema()
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("DROP SCHEMA IF EXISTS aibox_queue CASCADE"))


def make_payload(dataset: str = "dataset-1") -> RuntimeIngestionJobPayload:
    return RuntimeIngestionJobPayload(
        tenant_id=UUID("11111111-1111-4111-8111-111111111111"),
        document_version_id=UUID("22222222-2222-4222-8222-222222222222"),
        runtime_type="DIFY",
        runtime_generation_id="generation-1",
        runtime_dataset_id=dataset,
    )


def queue_counts(session: Session) -> tuple[int, int]:
    active = session.scalar(text("SELECT count(*) FROM aibox_queue.pgqueuer"))
    logged = session.scalar(text("SELECT count(*) FROM aibox_queue.pgqueuer_log"))
    return int(active or 0), int(logged or 0)


def test_enqueue_uses_caller_transaction_and_rolls_back_atomically() -> None:
    with Session(ENGINE) as session:
        dispatcher = PgQueuerBackgroundJobDispatcher(session)

        assert dispatcher.enqueue_runtime_ingestion(make_payload()) is True
        assert queue_counts(session) == (1, 1)
        session.rollback()
        assert queue_counts(session) == (0, 0)


def test_cleanup_enqueue_uses_caller_transaction_and_exact_secret_free_contract() -> None:
    payload = DocumentCleanupJobPayload(
        tenant_id=UUID("11111111-1111-4111-8111-111111111111"),
        document_id=UUID("33333333-3333-4333-8333-333333333333"),
    )
    with Session(ENGINE) as session:
        dispatcher = PgQueuerBackgroundJobDispatcher(session)
        assert dispatcher.enqueue_document_cleanup(payload) is True
        assert dispatcher.enqueue_document_cleanup(payload) is False
        row = session.execute(
            text(
                "SELECT entrypoint, payload, dedupe_key "
                "FROM aibox_queue.pgqueuer"
            )
        ).one()
        assert row[0] == "aibox.document_cleanup.v1"
        assert bytes(row[1]) == payload.to_bytes()
        assert row[2] == payload.dedupe_key
        serialized = bytes(row[1]).decode("utf-8")
        assert "credential" not in serialized
        assert "storage" not in serialized
        assert "runtime" not in serialized
        session.rollback()
        assert queue_counts(session) == (0, 0)


def test_model_provider_admin_enqueue_is_transactional_and_secret_free() -> None:
    payload = ModelProviderAdminJobPayload(
        action="APPLY",
        tenant_id=UUID("11111111-1111-4111-8111-111111111111"),
        deployment_id=UUID("22222222-2222-4222-8222-222222222222"),
        operation_id=UUID("33333333-3333-4333-8333-333333333333"),
        candidate_secret_id=UUID("44444444-4444-4444-8444-444444444444"),
        actor_id=UUID("55555555-5555-4555-8555-555555555555"),
        credential_changed=True,
    )
    with Session(ENGINE) as session:
        dispatcher = PgQueuerBackgroundJobDispatcher(session)
        assert dispatcher.enqueue_model_provider_admin(payload) is True
        assert dispatcher.enqueue_model_provider_admin(payload) is False
        row = session.execute(
            text(
                "SELECT entrypoint, payload, dedupe_key "
                "FROM aibox_queue.pgqueuer"
            )
        ).one()
        assert row[0] == "aibox.model_provider_admin.v1"
        assert bytes(row[1]) == payload.to_bytes()
        assert row[2] == payload.dedupe_key
        serialized = bytes(row[1]).decode("utf-8")
        for forbidden in ("api_key", "base_url", "model_name", "password", "token"):
            assert forbidden not in serialized
        session.rollback()
        assert queue_counts(session) == (0, 0)


def test_google_drive_sync_enqueue_is_transactional_deduplicated_and_secret_free() -> None:
    payload = GoogleDriveSyncJobPayload(
        tenant_id=UUID("11111111-1111-4111-8111-111111111111"),
        source_id=UUID("22222222-2222-4222-8222-222222222222"),
        selected_folder_id="demo-folder-1",
        actor_membership_id=UUID("33333333-3333-4333-8333-333333333333"),
        observed_sync_generation=4,
    )
    with Session(ENGINE) as session:
        dispatcher = PgQueuerBackgroundJobDispatcher(session)
        assert dispatcher.enqueue_google_drive_sync(payload) is True
        assert dispatcher.enqueue_google_drive_sync(payload) is False
        row = session.execute(
            text("SELECT entrypoint, payload, dedupe_key FROM aibox_queue.pgqueuer")
        ).one()
        assert row[0] == "aibox.google_drive_sync.v1"
        assert bytes(row[1]) == payload.to_bytes()
        assert row[2] == payload.dedupe_key
        serialized = bytes(row[1]).decode("utf-8").lower()
        for forbidden in ("credential", "oauth", "token", "secret", "runtime"):
            assert forbidden not in serialized
        session.rollback()
        assert queue_counts(session) == (0, 0)


def test_nas_smb_sync_enqueue_is_transactional_deduplicated_and_secret_free() -> None:
    payload = NasSmbSyncJobPayload(
        tenant_id=UUID("11111111-1111-4111-8111-111111111111"),
        source_id=UUID("22222222-2222-4222-8222-222222222222"),
        actor_membership_id=UUID("33333333-3333-4333-8333-333333333333"),
        observed_sync_generation=4,
    )
    with Session(ENGINE) as session:
        dispatcher = PgQueuerBackgroundJobDispatcher(session)
        assert dispatcher.enqueue_nas_smb_sync(payload) is True
        assert dispatcher.enqueue_nas_smb_sync(payload) is False
        row = session.execute(
            text("SELECT entrypoint, payload, dedupe_key FROM aibox_queue.pgqueuer")
        ).one()
        assert row[0] == "aibox.nas_smb_sync.v1"
        assert bytes(row[1]) == payload.to_bytes()
        assert row[2] == payload.dedupe_key
        serialized = bytes(row[1]).decode("utf-8").lower()
        for forbidden in (
            "credential",
            "password",
            "endpoint",
            "share",
            "username",
            "mount",
            "runtime",
            "filename",
            "path",
            "content",
        ):
            assert forbidden not in serialized
        session.rollback()
        assert queue_counts(session) == (0, 0)


def test_exact_pgqueuer_version_and_dedicated_schema_are_durable() -> None:
    assert importlib.metadata.version("pgqueuer") == "1.3.2"
    with Session(ENGINE) as session:
        rows = session.execute(
            text(
                "SELECT c.relname, c.relpersistence "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'aibox_queue' "
                "AND c.relname IN "
                "('pgqueuer', 'pgqueuer_log', 'pgqueuer_statistics', "
                "'pgqueuer_schedules')"
            )
        ).all()
    assert {row[0] for row in rows} == {
        "pgqueuer",
        "pgqueuer_log",
        "pgqueuer_statistics",
        "pgqueuer_schedules",
    }
    assert {row[1] for row in rows} == {"p"}


def test_enqueue_commit_persists_exact_secret_free_payload() -> None:
    payload = make_payload()
    with Session(ENGINE) as session:
        dispatcher = PgQueuerBackgroundJobDispatcher(session)
        assert dispatcher.enqueue_runtime_ingestion(payload) is True
        session.commit()

    with Session(ENGINE) as session:
        row = session.execute(
            text(
                "SELECT entrypoint, payload, dedupe_key, status "
                "FROM aibox_queue.pgqueuer"
            )
        ).mappings().one()
        assert row["entrypoint"] == "aibox.runtime_ingestion.v1"
        assert bytes(row["payload"]) == payload.to_bytes()
        assert row["dedupe_key"] == payload.dedupe_key
        assert row["status"] == "queued"
        serialized = bytes(row["payload"]).decode("utf-8")
        assert "filename" not in serialized
        assert "token" not in serialized
        assert "evidence" not in serialized


def test_active_dedupe_is_idempotent_but_distinct_runtime_target_is_allowed() -> None:
    with Session(ENGINE) as session:
        dispatcher = PgQueuerBackgroundJobDispatcher(session)

        assert dispatcher.enqueue_runtime_ingestion(make_payload()) is True
        assert dispatcher.enqueue_runtime_ingestion(make_payload()) is False
        assert dispatcher.enqueue_runtime_ingestion(make_payload("dataset-2")) is True
        session.commit()
        assert queue_counts(session) == (2, 2)


@dataclass
class RecordingProcessor:
    errors: list[Exception] = field(default_factory=list)
    calls: list[tuple[RuntimeIngestionJobPayload, bool]] = field(default_factory=list)

    def process(
        self,
        payload: RuntimeIngestionJobPayload,
        *,
        recover_stalled_attempt: bool,
    ) -> None:
        self.calls.append((payload, recover_stalled_attempt))
        if self.errors:
            raise self.errors.pop(0)


async def run_worker_once(
    processor: RecordingProcessor,
    *,
    max_attempts: int = 3,
    heartbeat_timeout: timedelta = timedelta(seconds=30),
) -> None:
    connection = await psycopg.AsyncConnection.connect(
        psycopg_database_url(),
        autocommit=True,
    )
    try:
        driver = PsycopgDriver(connection)
        queries = Queries(
            driver=driver,
            qbe=QueryBuilderEnvironment(settings=QUEUE_SETTINGS),
            qbq=QueryQueueBuilder(settings=QUEUE_SETTINGS),
            qbs=QuerySchedulerBuilder(settings=QUEUE_SETTINGS),
        )
        pgqueuer = PgQueuer(
            driver,
            channel=QUEUE_SETTINGS.channel,
            queries=queries,
        )
        register_runtime_ingestion_entrypoint(
            pgqueuer,
            RuntimeIngestionJobHandler(
                processor,
                max_attempts=max_attempts,
                initial_retry_delay=timedelta(0),
                maximum_retry_delay=timedelta(0),
            ),
        )
        async with driver:
            await pgqueuer.qm.run(
                mode=QueueExecutionMode.drain,
                dequeue_timeout=timedelta(milliseconds=20),
                heartbeat_timeout=heartbeat_timeout,
                log_aggregation_interval=timedelta(0),
            )
    finally:
        await connection.close()


def enqueue_and_commit(payload: RuntimeIngestionJobPayload) -> None:
    with Session(ENGINE) as session:
        assert PgQueuerBackgroundJobDispatcher(session).enqueue_runtime_ingestion(
            payload
        )
        session.commit()


def test_real_pgqueuer_worker_drains_successful_job() -> None:
    payload = make_payload()
    enqueue_and_commit(payload)
    processor = RecordingProcessor()

    asyncio.run(run_worker_once(processor))

    assert processor.calls == [(payload, True)]
    with Session(ENGINE) as session:
        assert session.scalar(text("SELECT count(*) FROM aibox_queue.pgqueuer")) == 0
        assert session.scalar(
            text(
                "SELECT count(*) FROM aibox_queue.pgqueuer_log "
                "WHERE status = 'successful'"
            )
        ) == 1


def test_real_pgqueuer_database_retry_then_success_preserves_job() -> None:
    payload = make_payload()
    enqueue_and_commit(payload)
    processor = RecordingProcessor(
        errors=[RuntimeIngestionFailed("RUNTIME:UNAVAILABLE", uuid4())]
    )

    asyncio.run(run_worker_once(processor))
    assert processor.calls == [(payload, True), (payload, True)]
    with Session(ENGINE) as session:
        assert session.scalar(text("SELECT count(*) FROM aibox_queue.pgqueuer")) == 0
        assert session.scalar(
            text(
                "SELECT count(*) FROM aibox_queue.pgqueuer_log "
                "WHERE status = 'queued'"
            )
        ) == 2
        assert session.scalar(
            text(
                "SELECT count(*) FROM aibox_queue.pgqueuer_log "
                "WHERE status = 'successful'"
            )
        ) == 1


def test_real_pgqueuer_holds_safe_terminal_failure_without_provider_text() -> None:
    payload = make_payload()
    enqueue_and_commit(payload)
    processor = RecordingProcessor(
        errors=[RuntimeIngestionFailed("ORIGINAL:INTEGRITY", uuid4())]
    )

    asyncio.run(run_worker_once(processor))

    with Session(ENGINE) as session:
        row = session.execute(
            text(
                "SELECT q.status, l.traceback::text "
                "FROM aibox_queue.pgqueuer q "
                "JOIN aibox_queue.pgqueuer_log l ON l.job_id = q.id "
                "WHERE q.status = 'failed' AND l.status = 'failed'"
            )
        ).one()
        assert row[0] == "failed"
        assert "Runtime ingestion worker failed" in row[1]
        assert "ORIGINAL:INTEGRITY" not in row[1]
        assert "provider-secret-body" not in row[1]


def test_real_pgqueuer_recovers_stale_picked_job() -> None:
    payload = make_payload()
    enqueue_and_commit(payload)
    with ENGINE.begin() as connection:
        connection.execute(
            text(
                "UPDATE aibox_queue.pgqueuer "
                "SET status = 'picked', heartbeat = NOW() - INTERVAL '10 minutes', "
                "queue_manager_id = :queue_manager_id"
            ),
            {"queue_manager_id": uuid4()},
        )
    processor = RecordingProcessor()

    asyncio.run(
        run_worker_once(processor, heartbeat_timeout=timedelta(seconds=1))
    )

    assert processor.calls == [(payload, True)]
    with Session(ENGINE) as session:
        assert session.scalar(text("SELECT count(*) FROM aibox_queue.pgqueuer")) == 0
        assert session.scalar(
            text(
                "SELECT count(*) FROM aibox_queue.pgqueuer_log "
                "WHERE status = 'successful'"
            )
        ) == 1


def test_real_pgqueuer_drains_representative_secret_free_batch() -> None:
    payloads = [make_payload(f"dataset-{index}") for index in range(10)]
    with Session(ENGINE) as session:
        dispatcher = PgQueuerBackgroundJobDispatcher(session)
        assert all(
            dispatcher.enqueue_runtime_ingestion(payload) for payload in payloads
        )
        session.commit()
    processor = RecordingProcessor()

    started = time.monotonic()
    asyncio.run(run_worker_once(processor))
    elapsed = time.monotonic() - started

    assert len(processor.calls) == len(payloads)
    assert {call[0] for call in processor.calls} == set(payloads)
    assert all(call[1] is True for call in processor.calls)
    with Session(ENGINE) as session:
        assert session.scalar(text("SELECT count(*) FROM aibox_queue.pgqueuer")) == 0
        assert session.scalar(
            text(
                "SELECT count(*) FROM aibox_queue.pgqueuer_log "
                "WHERE status = 'successful'"
            )
        ) == len(payloads)
        log_rows = session.scalar(
            text("SELECT count(*) FROM aibox_queue.pgqueuer_log")
        )
        assert log_rows == len(payloads) * 3
    print(
        "PgQueuer representative batch:",
        f"jobs={len(payloads)}",
        f"elapsed_seconds={elapsed:.3f}",
        f"log_rows={log_rows}",
    )


@dataclass
class RecordingCleanupProcessor:
    errors: list[Exception] = field(default_factory=list)
    calls: list[DocumentCleanupJobPayload] = field(default_factory=list)
    terminal_failures: list[tuple[DocumentCleanupJobPayload, str]] = field(
        default_factory=list
    )

    def process(self, payload: DocumentCleanupJobPayload) -> None:
        self.calls.append(payload)
        if self.errors:
            raise self.errors.pop(0)

    def record_terminal_failure(
        self,
        payload: DocumentCleanupJobPayload,
        code: str,
    ) -> None:
        self.terminal_failures.append((payload, code))


def cleanup_payload() -> DocumentCleanupJobPayload:
    return DocumentCleanupJobPayload(
        tenant_id=UUID("11111111-1111-4111-8111-111111111111"),
        document_id=UUID("33333333-3333-4333-8333-333333333333"),
    )


async def run_cleanup_worker_once(
    processor: RecordingCleanupProcessor,
    *,
    max_attempts: int = 8,
) -> None:
    connection = await psycopg.AsyncConnection.connect(
        psycopg_database_url(),
        autocommit=True,
    )
    try:
        driver = PsycopgDriver(connection)
        queries = Queries(
            driver=driver,
            qbe=QueryBuilderEnvironment(settings=QUEUE_SETTINGS),
            qbq=QueryQueueBuilder(settings=QUEUE_SETTINGS),
            qbs=QuerySchedulerBuilder(settings=QUEUE_SETTINGS),
        )
        pgqueuer = PgQueuer(
            driver,
            channel=QUEUE_SETTINGS.channel,
            queries=queries,
        )
        register_document_cleanup_entrypoint(
            pgqueuer,
            DocumentCleanupJobHandler(
                processor,
                max_attempts=max_attempts,
                initial_retry_delay=timedelta(0),
                maximum_retry_delay=timedelta(0),
            ),
        )
        async with driver:
            await pgqueuer.qm.run(
                mode=QueueExecutionMode.drain,
                dequeue_timeout=timedelta(milliseconds=20),
                heartbeat_timeout=timedelta(seconds=30),
                log_aggregation_interval=timedelta(0),
            )
    finally:
        await connection.close()


def enqueue_cleanup_and_commit(payload: DocumentCleanupJobPayload) -> None:
    with Session(ENGINE) as session:
        assert PgQueuerBackgroundJobDispatcher(session).enqueue_document_cleanup(
            payload
        )
        session.commit()


def test_real_pgqueuer_cleanup_worker_drains_successful_job() -> None:
    job = cleanup_payload()
    enqueue_cleanup_and_commit(job)
    processor = RecordingCleanupProcessor()

    asyncio.run(run_cleanup_worker_once(processor))

    assert processor.calls == [job]
    assert processor.terminal_failures == []
    with Session(ENGINE) as session:
        assert session.scalar(text("SELECT count(*) FROM aibox_queue.pgqueuer")) == 0
        assert session.scalar(
            text(
                "SELECT count(*) FROM aibox_queue.pgqueuer_log "
                "WHERE status = 'successful'"
            )
        ) == 1


def test_real_pgqueuer_cleanup_worker_retries_then_succeeds() -> None:
    job = cleanup_payload()
    enqueue_cleanup_and_commit(job)
    processor = RecordingCleanupProcessor(
        errors=[DocumentCleanupProcessFailed("RUNTIME:UNAVAILABLE")]
    )

    asyncio.run(run_cleanup_worker_once(processor))

    assert processor.calls == [job, job]
    assert processor.terminal_failures == []
    with Session(ENGINE) as session:
        assert session.scalar(text("SELECT count(*) FROM aibox_queue.pgqueuer")) == 0
        assert session.scalar(
            text(
                "SELECT count(*) FROM aibox_queue.pgqueuer_log "
                "WHERE status = 'queued'"
            )
        ) == 2


def test_real_pgqueuer_cleanup_worker_holds_and_records_terminal_failure() -> None:
    job = cleanup_payload()
    enqueue_cleanup_and_commit(job)
    processor = RecordingCleanupProcessor(
        errors=[DocumentCleanupProcessFailed("RUNTIME:INVALID_RESPONSE")]
    )

    asyncio.run(run_cleanup_worker_once(processor))

    assert processor.calls == [job]
    assert processor.terminal_failures == [(job, "RUNTIME:INVALID_RESPONSE")]
    with Session(ENGINE) as session:
        row = session.execute(
            text(
                "SELECT q.status, l.traceback::text "
                "FROM aibox_queue.pgqueuer q "
                "JOIN aibox_queue.pgqueuer_log l ON l.job_id = q.id "
                "WHERE q.status = 'failed' AND l.status = 'failed'"
            )
        ).one()
        assert row[0] == "failed"
        assert "Document cleanup worker failed" in row[1]
        assert "RUNTIME:INVALID_RESPONSE" not in row[1]
