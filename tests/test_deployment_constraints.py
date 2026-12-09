from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip("database integration tests require RUN_DATABASE_INTEGRATION=1", allow_module_level=True)

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")

from app.models import Deployment, Instance, Tenant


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
        connection.execute(text("TRUNCATE TABLE deployments, tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE deployments, tenants CASCADE"))


def add_tenant_and_deployment(
    session: Session,
    *,
    deployment_mode: str = "CUSTOMER_OWNED_CLOUD_PRIVATE",
    lifecycle_status: str = "ACTIVE",
    health_status: str = "UNKNOWN",
) -> tuple[Tenant, Deployment]:
    tenant = Tenant(name="Constraint Tenant", status="ACTIVE")
    session.add(tenant)
    session.flush()
    deployment = Deployment(
        tenant_id=tenant.tenant_id,
        deployment_mode=deployment_mode,
        environment="TEST",
        lifecycle_status=lifecycle_status,
        health_status=health_status,
    )
    session.add(deployment)
    session.flush()
    return tenant, deployment


@pytest.mark.parametrize("mode", ["CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"])
def test_database_accepts_formal_deployment_modes(mode: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        add_tenant_and_deployment(session, deployment_mode=mode)


@pytest.mark.parametrize("mode", ["SAAS", "UNKNOWN"])
def test_database_rejects_non_current_deployment_mode(mode: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        with pytest.raises(IntegrityError):
            add_tenant_and_deployment(session, deployment_mode=mode)


@pytest.mark.parametrize(
    "lifecycle_status",
    ["PROVISIONING", "ACTIVE", "MAINTENANCE", "MIGRATING", "SUSPENDED", "RETIRED"],
)
def test_database_accepts_formal_deployment_lifecycle_statuses(lifecycle_status: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        add_tenant_and_deployment(session, lifecycle_status=lifecycle_status)


@pytest.mark.parametrize("health_status", ["HEALTHY", "WARNING", "CRITICAL", "OFFLINE", "UNKNOWN"])
def test_database_accepts_formal_deployment_health_statuses(health_status: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        add_tenant_and_deployment(session, health_status=health_status)


def test_database_rejects_unknown_deployment_lifecycle_and_health() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        with pytest.raises(IntegrityError):
            add_tenant_and_deployment(session, lifecycle_status="BROKEN123")
        session.rollback()

        with pytest.raises(IntegrityError):
            add_tenant_and_deployment(session, health_status="BROKEN123")


def test_database_rejects_unknown_instance_lifecycle_and_health() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant, deployment = add_tenant_and_deployment(session)
        session.add(
            Instance(
                tenant_id=tenant.tenant_id,
                deployment_id=deployment.deployment_id,
                instance_type="PRIMARY",
                runtime_role="PRIMARY",
                lifecycle_status="BROKEN123",
                health_status="UNKNOWN",
                external_resource_ref={},
            )
        )
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

        tenant, deployment = add_tenant_and_deployment(session)
        session.add(
            Instance(
                tenant_id=tenant.tenant_id,
                deployment_id=deployment.deployment_id,
                instance_type="PRIMARY",
                runtime_role="PRIMARY",
                lifecycle_status="ACTIVE",
                health_status="BROKEN123",
                external_resource_ref={},
            )
        )
        with pytest.raises(IntegrityError):
            session.flush()
