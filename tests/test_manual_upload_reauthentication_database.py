"""PM79 task-owned PostgreSQL: real Event locks, JSONB and transactional PgQueuer."""
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from pgqueuer.adapters.persistence.qb import QueryBuilderEnvironment
from pgqueuer.domain.settings import DBSettings, Durability
from sqlalchemy import select, text
from sqlalchemy.orm import Session

if os.environ.get("RUN_PM79_DELETE_DATABASE") != "1":
    pytest.skip("requires isolated delete88 PostgreSQL", allow_module_level=True)
assert os.environ.get("POSTGRES_DB") == "aibox_pm79_delete88", "never use Product DB"

from app.manual_upload_cleanup_service import (
    DocumentCleanupReauthenticationRequired, DocumentCleanupUnavailable,
    ManualUploadCleanupService,
)
from app.models import Base, Document, Event
from app.pgqueuer_runtime import PgQueuerBackgroundJobDispatcher
from test_manual_upload_cleanup_service import ENGINE, seed_cleanup_target


@pytest.fixture(scope="module", autouse=True)
def isolated_schema():
    Base.metadata.create_all(ENGINE)
    with ENGINE.begin() as conn:
        conn.exec_driver_sql(QueryBuilderEnvironment(settings=DBSettings(
            db_schema="aibox_queue", durability=Durability.durable,
        )).build_install_query())
    yield
    ENGINE.dispose()


def seed():
    with Session(ENGINE, expire_on_commit=False) as db:
        data = seed_cleanup_target(db)
        context = data["context"]
        doc = data["document"]
        with pytest.raises(DocumentCleanupReauthenticationRequired) as challenge:
            ManualUploadCleanupService.request(db, context=context,
                knowledge_base_id=doc.knowledge_base_id, document_id=doc.document_id,
                dispatcher=PgQueuerBackgroundJobDispatcher(db))
        intent = db.get(Event, challenge.value.intent_id)
        # Synthetic signed-claim projection only; no JWT/IdP claim is made here.
        fresh = int(intent.occurred_at.timestamp()) + 1
        context = replace(context, external_identity=replace(
            context.external_identity, auth_time=fresh, issued_at=fresh,
        ))
        return context, doc.knowledge_base_id, doc.document_id, intent.event_id


def request(db, values, dispatcher=None):
    who, kb, doc, intent = values
    return ManualUploadCleanupService.request(db, context=who, knowledge_base_id=kb,
        document_id=doc, reauth_intent_id=str(intent),
        dispatcher=dispatcher or PgQueuerBackgroundJobDispatcher(db))


def readback(values):
    who, _, doc, intent = values
    with Session(ENGINE) as db:
        target = db.get(Document, doc)
        events = list(db.scalars(select(Event).where(
            Event.tenant_id == who.tenant.tenant_id,
            Event.event_type == "document.cleanup_requested",
            Event.payload["reauth_intent_id"].as_string() == str(intent),
        )))
        jobs = db.scalar(text("SELECT count(*) FROM aibox_queue.pgqueuer "
            "WHERE entrypoint='aibox.document_cleanup.v1' "
            "AND convert_from(payload, 'UTF8')::jsonb->>'document_id'=:doc"), {"doc":str(doc)})
        return target.lifecycle_status, target.active_document_version_id, len(events), jobs


def test_real_pg_success_and_consumed_replay():
    values = seed()
    assert readback(values)[0::2] == ("ACTIVE", 0)
    with Session(ENGINE) as db:
        assert request(db, values).status == "DELETING"
    assert readback(values) == ("DELETING", None, 1, 1)
    with Session(ENGINE) as db:
        assert request(db, values).status == "DELETING"
    assert readback(values) == ("DELETING", None, 1, 1)


@pytest.mark.parametrize("failure", ["enqueue", "commit"])
def test_real_pg_rollback_preserves_intent_and_retry(failure):
    values = seed()
    before = readback(values)
    with Session(ENGINE) as db:
        class FailingDispatcher(PgQueuerBackgroundJobDispatcher):
            def enqueue_document_cleanup(self, payload):
                super().enqueue_document_cleanup(payload)
                raise RuntimeError("synthetic failure after real queue insert")
        if failure == "commit":
            def failed_commit():
                raise RuntimeError("synthetic failure before DB commit")
            db.commit = failed_commit
        with pytest.raises(DocumentCleanupUnavailable):
            request(db, values, FailingDispatcher(db) if failure == "enqueue" else None)
    assert readback(values) == before
    with Session(ENGINE) as db:
        assert request(db, values).status == "DELETING"
    assert readback(values) == ("DELETING", None, 1, 1)


def test_real_pg_concurrent_same_intent_locks_and_commits_once():
    values = seed()
    entered, release = threading.Event(), threading.Event()
    def invoke(first):
        with Session(ENGINE) as db:
            class GatedDispatcher(PgQueuerBackgroundJobDispatcher):
                def enqueue_document_cleanup(self, payload):
                    entered.set()
                    assert release.wait(10)
                    return super().enqueue_document_cleanup(payload)
            return request(db, values, GatedDispatcher(db) if first else None).status
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(invoke, True)
        assert entered.wait(5)
        second = pool.submit(invoke, False)
        locked = False
        try:
            for _ in range(100):
                with ENGINE.connect() as observer:
                    locked = bool(observer.scalar(text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                        "WHERE datname='aibox_pm79_delete88' AND wait_event_type='Lock' "
                        "AND query LIKE '%FOR UPDATE%')")))
                if locked:
                    break
                time.sleep(0.02)
            assert locked, "must observe actual PostgreSQL row-lock wait"
        finally:
            release.set()
        assert first.result(10) == second.result(10) == "DELETING"
    assert readback(values) == ("DELETING", None, 1, 1)
