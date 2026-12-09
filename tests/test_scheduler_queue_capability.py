"""Bounded PgQueuer capability probe; this is not Scheduler acceptance.

Requires a dedicated test-only database. Queue dedupe is deliberately shown to
end after success: it cannot replace a durable Product effect fence.
"""
from __future__ import annotations

import asyncio
import importlib.metadata
import os
import time
from datetime import timedelta
from uuid import uuid4

import psycopg
import pytest
from pgqueuer import PgQueuer
from pgqueuer.adapters.drivers.psycopg import PsycopgDriver
from pgqueuer.adapters.persistence.qb import (
    QueryBuilderEnvironment,
    QueryQueueBuilder,
    QuerySchedulerBuilder,
)
from pgqueuer.domain.settings import DBSettings, Durability
from pgqueuer.queries import Queries, SyncQueries
from pgqueuer.types import QueueExecutionMode
from psycopg.rows import dict_row
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip("requires RUN_DATABASE_INTEGRATION=1", allow_module_level=True)


class TransactionDriver:
    """Use precisely the psycopg connection owned by the caller's Session."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def fetch(self, query: str, *args: object) -> list[dict]:
        connection = self.session.connection().connection.driver_connection
        assert isinstance(connection, psycopg.Connection)
        with psycopg.RawCursor(connection, row_factory=dict_row) as cursor:
            cursor.execute(query, args or None)
            return cursor.fetchall()


def test_delayed_transaction_restart_dedupe_and_effect_fence_boundary() -> None:
    if "SCHEDULER_PROBE_DATABASE_URL" not in os.environ:
        pytest.skip("requires the dedicated scheduler_probe PostgreSQL (SCHEDULER_PROBE_DATABASE_URL)")
    url = os.environ["SCHEDULER_PROBE_DATABASE_URL"]
    # No implicit product DB/default target; the runner must opt into test isolation.
    assert url.startswith("postgresql+psycopg://scheduler_probe@127.0.0.1:")
    assert url.endswith("/scheduler_probe_145")
    assert importlib.metadata.version("pgqueuer") == "1.3.2"
    engine = create_engine(url, pool_pre_ping=True)
    schema = "scheduler_probe_" + uuid4().hex
    settings = DBSettings(db_schema=schema, durability=Durability.durable)
    calls: list[bytes] = []
    worker_pids: list[int] = []

    def enqueue(session: Session, key: str, delay: timedelta) -> object:
        queries = SyncQueries(
            driver=TransactionDriver(session),
            qbq=QueryQueueBuilder(settings=settings),
        )
        (job_id,) = queries.enqueue(
            "scheduler.capability.probe", b"test-only-effect", execute_after=delay,
            dedupe_key=key, on_conflict="skip",
        )
        return job_id

    def count(session: Session) -> int:
        return int(session.scalar(text(f'SELECT count(*) FROM "{schema}".pgqueuer')))

    async def drain_new_connection(*, observe_before_due: bool = False) -> None:
        connection = await psycopg.AsyncConnection.connect(
            url.replace("postgresql+psycopg://", "postgresql://"), autocommit=True,
        )
        worker_pids.append(connection.info.backend_pid)
        try:
            driver = PsycopgDriver(connection)
            dequeued = asyncio.Event()
            observed_batches: list[list] = []

            class ObservedQueries(Queries):
                async def dequeue(
                    self, batch_size, entrypoints, queue_manager_id,
                    global_concurrency_limit, heartbeat_timeout,
                ):
                    jobs = await super().dequeue(
                        batch_size, entrypoints, queue_manager_id,
                        global_concurrency_limit, heartbeat_timeout,
                    )
                    observed_batches.append(jobs)
                    dequeued.set()
                    return jobs

            queries = ObservedQueries(
                driver=driver,
                qbe=QueryBuilderEnvironment(settings=settings),
                qbq=QueryQueueBuilder(settings=settings),
                qbs=QuerySchedulerBuilder(settings=settings),
            )
            queue = PgQueuer(driver, channel=settings.channel, queries=queries)

            @queue.entrypoint("scheduler.capability.probe")
            async def record(job) -> None:
                calls.append(bytes(job.payload))

            async with driver:
                task = asyncio.create_task(queue.qm.run(
                    mode=QueueExecutionMode.drain,
                    dequeue_timeout=timedelta(milliseconds=20),
                    heartbeat_timeout=timedelta(seconds=30),
                    log_aggregation_interval=timedelta(0),
                ))
                if observe_before_due:
                    # SDK drain waits for deferred queued work too (qm.py:311-333).
                    # Observe a completed real DB dequeue before stopping it.
                    await asyncio.wait_for(dequeued.wait(), timeout=2)
                    assert observed_batches[0] == []
                    assert calls == []
                    queue.qm.shutdown.set()
                await asyncio.wait_for(task, timeout=10)
        finally:
            await connection.close()

    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(QueryBuilderEnvironment(settings=settings).build_install_query())
            version = connection.scalar(text("SHOW server_version"))
            assert str(version).startswith("16.")
            durability = connection.execute(text(
                "SELECT c.relname, c.relpersistence FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema AND c.relkind = 'r'"
            ), {"schema": schema}).all()
            assert {row[1] for row in durability} == {"p"}
        print(f"probe schema={schema} pgqueuer=1.3.2 postgres={version} durability={durability}")

        with Session(engine) as session:
            assert enqueue(session, "rollback", timedelta(seconds=2)) is not None
            assert count(session) == 1
            session.rollback()
            assert count(session) == 0
        with Session(engine) as session:
            assert count(session) == 0
        print("PASS same caller SQLAlchemy transaction: delayed enqueue rollback")

        with Session(engine) as session:
            assert enqueue(session, "same-key", timedelta(seconds=5)) is not None
            assert enqueue(session, "same-key", timedelta(seconds=5)) is None
            assert count(session) == 1
            session.commit()
        # Dispose pooled producer connections before independent worker recovery.
        engine.dispose()
        with Session(engine) as session:
            assert count(session) == 1
            remaining = session.scalar(text(
                f'SELECT EXTRACT(EPOCH FROM (execute_after - clock_timestamp())) FROM "{schema}".pgqueuer'
            ))
            assert float(remaining) > 0
        asyncio.run(drain_new_connection(observe_before_due=True))
        assert calls == []
        with Session(engine) as session:
            assert count(session) == 1
            remaining = session.scalar(text(
                f'SELECT EXTRACT(EPOCH FROM (execute_after - clock_timestamp())) FROM "{schema}".pgqueuer'
            ))
            assert float(remaining) > 0
        print("PASS committed pending survives new connection; queued same-key dedupe; before-due drain has no execution")

        time.sleep(max(0, float(remaining)) + 0.1)
        asyncio.run(drain_new_connection())
        assert calls == [b"test-only-effect"]
        with Session(engine) as session:
            assert count(session) == 0
            assert session.scalar(text(
                f'SELECT count(*) FROM "{schema}".pgqueuer_log WHERE status = \'successful\''
            )) == 1
        assert worker_pids[0] != worker_pids[1]
        print(f"PASS after-due new worker connection executes pending; backend_pids={worker_pids}")

        with Session(engine) as session:
            assert enqueue(session, "same-key", timedelta(0)) is not None
            session.commit()
        asyncio.run(drain_new_connection())
        assert calls == [b"test-only-effect", b"test-only-effect"]
        with Session(engine) as session:
            assert count(session) == 0
            assert session.scalar(text(
                f'SELECT count(*) FROM "{schema}".pgqueuer_log WHERE status = \'successful\''
            )) == 2
        print("PASS boundary: success permits same-key enqueue and second effect; queue has NO permanent Product effect fence / Reminder exactly-once proof")
    finally:
        # UUID-generated schema only; never touch the existing aibox_queue schema.
        with engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            assert connection.scalar(text(
                "SELECT count(*) FROM pg_namespace WHERE nspname = :schema"
            ), {"schema": schema}) == 0
        engine.dispose()
        print(f"cleanup PASS owned schema removed: {schema}")
