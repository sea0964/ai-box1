"""PM79 isolated real PostgreSQL lock/consumption; synthetic artifact, no IdP."""
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

if os.environ.get("RUN_PM79_DATABASE_INTEGRATION") != "1":
    pytest.skip("requires isolated PM79 PostgreSQL", allow_module_level=True)
assert os.environ.get("POSTGRES_DB") == "aibox_pm79_83", "never run against Product DB"

from app import main
from app.config import get_settings
from app.models import Base, Deployment, Event, Tenant, User
from test_export_usage_api import RecordingService, artifact, settings
from test_customer_export_reauthentication import AUTH, intent_for

ENGINE = create_engine(get_settings().database_url, pool_pre_ping=True)


@pytest.fixture(scope="module", autouse=True)
def isolated_schema():
    # Only the freshly created, task-owned database asserted above is eligible.
    Base.metadata.create_all(ENGINE)
    yield
    ENGINE.dispose()


def seed():
    with Session(ENGINE) as db:
        tenant, user = Tenant(name="PM79 isolated", status="ACTIVE"), User(primary_display_name="PM79 test", status="ACTIVE")
        db.add_all([tenant, user])
        db.flush()
        deployment = Deployment(tenant_id=tenant.tenant_id, deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
                                environment="TEST", lifecycle_status="ACTIVE", health_status="HEALTHY")
        db.add(deployment)
        db.flush()
        who = SimpleNamespace(tenant=SimpleNamespace(tenant_id=tenant.tenant_id),
            user=SimpleNamespace(user_id=user.user_id), roles=["TENANT_ADMIN"],
            external_identity=SimpleNamespace(auth_time=AUTH, issued_at=AUTH))
        intent = intent_for(who)
        db.add(intent)
        db.commit()
        return who, intent.event_id, deployment.deployment_id


def service_for(deployment):
    payload = artifact()
    payload.deployment_id = deployment
    return RecordingService(artifact=payload)


def test_real_pg_success_then_replay_is_rejected(monkeypatch):
    monkeypatch.setattr(main, "get_settings", settings)
    who, intent, deployment = seed()
    service = service_for(deployment)
    with Session(ENGINE) as db:
        response = main.export_customer_data(context=who, db=db, service=service, reauth_intent=str(intent))
        assert response.status_code == 200
        assert response.headers["X-Trace-ID"] == str(intent)
    with Session(ENGINE) as db:
        with pytest.raises(HTTPException) as failure:
            main.export_customer_data(context=who, db=db, service=service, reauth_intent=str(intent))
        assert failure.value.status_code == 403
        generated = list(db.scalars(select(Event).where(
            Event.tenant_id == who.tenant.tenant_id, Event.event_type == "customer_data_export.generated")))
        assert len(generated) == 1
        assert generated[0].payload["reauth_intent_id"] == str(intent)
        assert generated[0].trace_id == str(intent)
    assert len(service.calls) == 1
    service.artifact.close()


def test_real_pg_competing_requests_generate_once(monkeypatch):
    monkeypatch.setattr(main, "get_settings", settings)
    who, intent, deployment = seed()
    generating, release = threading.Event(), threading.Event()

    class GatedService(RecordingService):
        def generate(self, **kwargs):
            generating.set()
            assert release.wait(10), "test must release first transaction"
            return super().generate(**kwargs)

    first_service = GatedService(artifact=service_for(deployment).artifact)
    second_service = service_for(deployment)

    def invoke(service):
        with Session(ENGINE) as db:
            try:
                return main.export_customer_data(context=who, db=db, service=service,
                                                 reauth_intent=str(intent)).status_code
            except HTTPException as exc:
                return exc.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(invoke, first_service)
        assert generating.wait(5)
        second = pool.submit(invoke, second_service)
        locked = False
        try:
            for _ in range(100):
                with ENGINE.connect() as observer:
                    locked = bool(observer.scalar(text(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname=:db "
                        "AND wait_event_type='Lock' AND query LIKE '%FOR UPDATE%')"
                    ), {"db": "aibox_pm79_83"}))
                if locked:
                    break
                time.sleep(0.02)
            assert locked, "second request must actually wait on PostgreSQL row lock"
            assert not second.done()
        finally:
            release.set()
        assert first.result(timeout=5) == 200
        assert second.result(timeout=5) == 403
    assert len(first_service.calls) == 1
    assert second_service.calls == []
    with Session(ENGINE) as db:
        assert len(list(db.scalars(select(Event.event_id).where(
            Event.tenant_id == who.tenant.tenant_id,
            Event.event_type == "customer_data_export.generated")))) == 1
    first_service.artifact.close()
    second_service.artifact.close()
