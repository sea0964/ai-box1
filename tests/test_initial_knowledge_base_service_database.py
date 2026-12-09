from __future__ import annotations

import importlib
import importlib.util
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, delete, func, select
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip("requires isolated PostgreSQL integration database", allow_module_level=True)

from app.models import Base, Deployment, KnowledgeBase, Tenant

ENGINE = create_engine(URL.create(
    "postgresql+psycopg", username=os.environ["POSTGRES_USER"],
    password=os.environ["POSTGRES_PASSWORD"], host=os.environ["POSTGRES_HOST"],
    port=int(os.environ["POSTGRES_PORT"]), database=os.environ["POSTGRES_DB"],
))


@pytest.fixture
def target():
    with Session(ENGINE) as db:
        tenant = Tenant(name="Initial KB isolated test", status="ACTIVE")
        db.add(tenant)
        db.flush()
        deployment = Deployment(tenant_id=tenant.tenant_id,
            deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE", environment="TEST",
            lifecycle_status="ACTIVE")
        db.add(deployment)
        db.flush()
        pair = tenant.tenant_id, deployment.deployment_id
        db.commit()
    yield pair
    with ENGINE.begin() as connection:
        connection.execute(delete(Deployment).where(Deployment.tenant_id == pair[0]))
        connection.execute(delete(Tenant).where(Tenant.tenant_id == pair[0]))


def invoke(db, target):
    module_name = "app.initial_knowledge_base_service"
    assert importlib.util.find_spec(module_name) is not None, "standard first-KB provisioning service is missing"
    return importlib.import_module(module_name).provision_initial_knowledge_base(
        db, tenant_id=target[0], deployment_id=target[1],
        configured_deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        deployment_environment="TEST",
    )


def snapshot(target):
    with Session(ENGINE) as db:
        return list(db.execute(select(KnowledgeBase.knowledge_base_id, KnowledgeBase.name,
            KnowledgeBase.status, KnowledgeBase.default_acl_scope,
            KnowledgeBase.created_at, KnowledgeBase.updated_at)
            .where(KnowledgeBase.tenant_id == target[0])
            .order_by(KnowledgeBase.knowledge_base_id)).all())


def seed(target, statuses):
    with Session(ENGINE) as db:
        db.add_all([KnowledgeBase(tenant_id=target[0], name=f"Existing {i}", status=status)
                    for i, status in enumerate(statuses)])
        db.commit()


def test_initial_knowledge_base_creation_and_exact_retry(target):
    with Session(ENGINE) as db:
        result = invoke(db, target)
        assert result.mode == "CREATED"
        identifier = result.knowledge_base_id
        db.commit()
    before = snapshot(target)
    assert len(before) == 1
    assert before[0][:4] == (identifier, "Enterprise Knowledge", "ACTIVE", "PRIVATE_TO_CREATOR")
    with Session(ENGINE) as db:
        result = invoke(db, target)
        assert (result.mode, result.knowledge_base_id) == ("REUSED", identifier)
        db.commit()
    assert snapshot(target) == before


@pytest.mark.parametrize("statuses", [("ACTIVE",), ("ARCHIVED", "ACTIVE")])
def test_initial_knowledge_base_reuses_custom_active_without_mutation(target, statuses):
    seed(target, statuses)
    before = snapshot(target)
    expected = next(row[0] for row in before if row[2] == "ACTIVE")
    with Session(ENGINE) as db:
        result = invoke(db, target)
        assert (result.mode, result.knowledge_base_id) == ("REUSED", expected)
        db.commit()
    assert snapshot(target) == before


@pytest.mark.parametrize("statuses,code", [
    (("ACTIVE", "ACTIVE"), "INITIAL_KNOWLEDGE_BASE_ACTIVE_AMBIGUOUS"),
    (("ARCHIVED",), "INITIAL_KNOWLEDGE_BASE_HISTORICAL_STATE_PRESENT"),
    (("DELETED",), "INITIAL_KNOWLEDGE_BASE_HISTORICAL_STATE_PRESENT"),
])
def test_initial_knowledge_base_rejects_ambiguous_or_historical_state(target, statuses, code):
    seed(target, statuses)
    before = snapshot(target)
    with Session(ENGINE) as db:
        with pytest.raises(ValueError, match=code):
            invoke(db, target)
        db.rollback()
    assert snapshot(target) == before


@pytest.mark.parametrize("field,value", [
    ("lifecycle_status", "SUSPENDED"), ("environment", "PRODUCTION"),
    ("deployment_mode", "ON_SITE"),
])
def test_initial_knowledge_base_rejects_deployment_mismatch(target, field, value):
    with Session(ENGINE) as db:
        setattr(db.get(Deployment, target[1]), field, value)
        db.commit()
    with Session(ENGINE) as db:
        with pytest.raises(ValueError, match="INITIAL_KNOWLEDGE_BASE_TARGET_INVALID"):
            invoke(db, target)
        db.rollback()
    assert snapshot(target) == []


def test_initial_knowledge_base_rejects_wrong_deployment(target):
    with Session(ENGINE) as db:
        with pytest.raises(ValueError, match="INITIAL_KNOWLEDGE_BASE_TARGET_INVALID"):
            invoke(db, (target[0], uuid.uuid4()))
        db.rollback()
    assert snapshot(target) == []


def test_initial_knowledge_base_rejects_missing_tenant(target):
    with Session(ENGINE) as db:
        with pytest.raises(ValueError, match="INITIAL_KNOWLEDGE_BASE_TARGET_INVALID"):
            invoke(db, (uuid.uuid4(), target[1]))
        db.rollback()
    assert snapshot(target) == []


def test_initial_knowledge_base_rejects_inactive_tenant(target):
    with Session(ENGINE) as db:
        db.get(Tenant, target[0]).status = "SUSPENDED"
        db.commit()
    with Session(ENGINE) as db:
        with pytest.raises(ValueError, match="INITIAL_KNOWLEDGE_BASE_TARGET_INVALID"):
            invoke(db, target)
        db.rollback()
    assert snapshot(target) == []


def test_initial_knowledge_base_rejects_cross_tenant_deployment(target):
    with Session(ENGINE) as db:
        other = Tenant(name="Other isolated KB tenant", status="ACTIVE")
        db.add(other)
        db.flush()
        other_id = other.tenant_id
        db.commit()
    try:
        with Session(ENGINE) as db:
            with pytest.raises(ValueError, match="INITIAL_KNOWLEDGE_BASE_TARGET_INVALID"):
                invoke(db, (other_id, target[1]))
            db.rollback()
        assert snapshot(target) == []
        assert snapshot((other_id, target[1])) == []
    finally:
        with ENGINE.begin() as connection:
            connection.execute(delete(Tenant).where(Tenant.tenant_id == other_id))


def test_initial_knowledge_base_creates_no_ancillary_tenant_records(target):
    def counts():
        with Session(ENGINE) as db:
            return {table.name: db.scalar(select(func.count()).select_from(table)
                    .where(table.c.tenant_id == target[0]))
                    for table in Base.metadata.tables.values()
                    if "tenant_id" in table.c and table.name != "knowledge_bases"}

    before = counts()
    with Session(ENGINE) as db:
        invoke(db, target)
        db.commit()
    assert counts() == before


def test_initial_knowledge_base_concurrent_calls_converge(target):
    barrier = threading.Barrier(2)

    def run():
        with Session(ENGINE) as db:
            barrier.wait(timeout=10)
            result = invoke(db, target)
            db.commit()
            return result.mode, result.knowledge_base_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run(), range(2)))
    assert sorted(mode for mode, _ in results) == ["CREATED", "REUSED"]
    assert len({identifier for _, identifier in results}) == 1
    assert len(snapshot(target)) == 1
