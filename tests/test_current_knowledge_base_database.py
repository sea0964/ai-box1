from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app import main as main_module
from app.models import KnowledgeBase, Tenant


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


def context_for(tenant: Tenant) -> SimpleNamespace:
    return SimpleNamespace(tenant=SimpleNamespace(tenant_id=tenant.tenant_id))


def test_current_knowledge_base_never_selects_another_tenants_active_base() -> None:
    with Session(ENGINE) as session:
        tenant = Tenant(name="Tenant A", status="ACTIVE")
        other_tenant = Tenant(name="Tenant B", status="ACTIVE")
        session.add_all([tenant, other_tenant])
        session.flush()
        own_base = KnowledgeBase(
            tenant_id=tenant.tenant_id,
            name="Tenant A Knowledge",
            status="ACTIVE",
        )
        session.add_all([
            own_base,
            KnowledgeBase(
                tenant_id=other_tenant.tenant_id,
                name="Tenant B Knowledge",
                status="ACTIVE",
            ),
        ])
        session.commit()

        response = main_module.get_current_knowledge_base(
            context=context_for(tenant),
            db=session,
        )

        assert response.knowledge_base_id == own_base.knowledge_base_id
        assert response.name == "Tenant A Knowledge"


def test_current_knowledge_base_fails_closed_for_ambiguous_same_tenant_state() -> None:
    with Session(ENGINE) as session:
        tenant = Tenant(name="Tenant A", status="ACTIVE")
        session.add(tenant)
        session.flush()
        session.add_all([
            KnowledgeBase(tenant_id=tenant.tenant_id, name="Knowledge A", status="ACTIVE"),
            KnowledgeBase(tenant_id=tenant.tenant_id, name="Knowledge B", status="ACTIVE"),
        ])
        session.commit()

        with pytest.raises(HTTPException) as exc_info:
            main_module.get_current_knowledge_base(
                context=context_for(tenant),
                db=session,
            )

        assert exc_info.value.status_code == 503
        assert exc_info.value.detail["code"] == "knowledge_base_unavailable"
