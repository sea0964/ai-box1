from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip("database integration tests require RUN_DATABASE_INTEGRATION=1", allow_module_level=True)

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")
os.environ.setdefault("DEPLOYMENT_MODE", "CUSTOMER_OWNED_CLOUD_PRIVATE")
os.environ.setdefault("DEPLOYMENT_ENVIRONMENT", "TEST")

from app.auth import ExternalIdentity
from app.main import bootstrap_tenant
from app.models import Deployment, IdentityLink, Instance, Tenant, TenantMembership, User
from app.schemas import TenantBootstrapRequest


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)


@pytest.fixture(autouse=True)
def clean_domain_state() -> None:
    with ENGINE.begin() as connection:
        connection.execute(
            text(
                """
                TRUNCATE TABLE
                    events,
                    secret_records,
                    document_versions,
                    documents,
                    knowledge_sources,
                    knowledge_bases,
                    identity_links,
                    membership_roles,
                    tenant_memberships,
                    roles,
                    departments,
                    instances,
                    deployments,
                    users,
                    tenants
                CASCADE
                """
            )
        )
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


def test_bootstrap_stable_ids_survive_new_runtime_database_session() -> None:
    identity = ExternalIdentity(
        provider="KEYCLOAK",
        issuer="http://localhost:8081/realms/aibox",
        subject="stable-runtime-admin",
        username="stable-runtime-admin",
        email="stable-runtime-admin@example.invalid",
        assurance="STANDARD",
    )
    payload = TenantBootstrapRequest(
        tenant_name="Stable Identity Tenant",
        admin_display_name="Stable Admin",
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
    )

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as first_runtime_session:
        created = bootstrap_tenant(payload, identity, first_runtime_session)
        expected = {
            "tenant_id": created.tenant_id,
            "deployment_id": created.deployment_id,
            "instance_id": created.instance_id,
            "user_id": created.user_id,
            "membership_id": created.membership_id,
            "identity_link_id": created.identity_link_id,
        }

    # A brand-new Session represents the persistence boundary used after an API
    # process/container restart. Stable product IDs must come back from PostgreSQL,
    # not be recomputed from hostname, container identity, or Keycloak subject.
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as restarted_runtime_session:
        tenant_id = restarted_runtime_session.execute(select(Tenant.tenant_id)).scalar_one()
        deployment_id = restarted_runtime_session.execute(select(Deployment.deployment_id)).scalar_one()
        instance_id = restarted_runtime_session.execute(select(Instance.instance_id)).scalar_one()
        user_id = restarted_runtime_session.execute(select(User.user_id)).scalar_one()
        membership_id = restarted_runtime_session.execute(
            select(TenantMembership.membership_id)
        ).scalar_one()
        identity_link_id = restarted_runtime_session.execute(
            select(IdentityLink.identity_link_id)
        ).scalar_one()

        assert {
            "tenant_id": tenant_id,
            "deployment_id": deployment_id,
            "instance_id": instance_id,
            "user_id": user_id,
            "membership_id": membership_id,
            "identity_link_id": identity_link_id,
        } == expected
