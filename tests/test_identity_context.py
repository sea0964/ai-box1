from __future__ import annotations

import os

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip("database integration tests require RUN_DATABASE_INTEGRATION=1", allow_module_level=True)

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")
os.environ.setdefault("DEPLOYMENT_MODE", "CUSTOMER_OWNED_CLOUD_PRIVATE")
os.environ.setdefault("DEPLOYMENT_ENVIRONMENT", "TEST")

from app.auth import ExternalIdentity
from app.main import BOOTSTRAP_REQUIRED_DETAIL, UNLINKED_IDENTITY_DETAIL, resolve_identity_context
from app.models import IdentityLink, MembershipRole, Role, Tenant, TenantMembership, User


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)


def reset_domain_state() -> None:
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


@pytest.fixture(autouse=True)
def clean_database() -> None:
    reset_domain_state()
    yield
    reset_domain_state()


def external_identity(subject: str = "identity-user") -> ExternalIdentity:
    return ExternalIdentity(
        provider="KEYCLOAK",
        issuer="http://localhost:8081/realms/aibox",
        subject=subject,
        username=subject,
        email=f"{subject}@example.invalid",
        assurance="STANDARD",
    )


def seed_identity_context(session: Session) -> dict[str, object]:
    tenant = Tenant(name="Identity Tenant", status="ACTIVE")
    user = User(primary_display_name="Identity User", status="ACTIVE")
    session.add_all([tenant, user])
    session.flush()

    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        membership_status="ACTIVE",
    )
    active_role = Role(tenant_id=tenant.tenant_id, name="TENANT_ADMIN", status="ACTIVE")
    inactive_role = Role(tenant_id=tenant.tenant_id, name="OLD_ROLE", status="DISABLED")
    identity_link = IdentityLink(
        user_id=user.user_id,
        provider="KEYCLOAK",
        issuer="http://localhost:8081/realms/aibox",
        provider_subject="identity-user",
        assurance_capability="STANDARD",
        status="ACTIVE",
        metadata_json={},
    )
    session.add_all([membership, active_role, inactive_role, identity_link])
    session.flush()

    session.add_all(
        [
            MembershipRole(
                tenant_id=tenant.tenant_id,
                membership_id=membership.membership_id,
                role_id=active_role.role_id,
            ),
            MembershipRole(
                tenant_id=tenant.tenant_id,
                membership_id=membership.membership_id,
                role_id=inactive_role.role_id,
            ),
        ]
    )
    session.flush()

    return {
        "tenant": tenant,
        "user": user,
        "membership": membership,
        "identity_link": identity_link,
    }


def test_unlinked_identity_is_bootstrap_eligible_only_on_empty_dedicated_deployment() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        with pytest.raises(HTTPException) as exc_info:
            resolve_identity_context(external_identity("first-admin"), session)

        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == BOOTSTRAP_REQUIRED_DETAIL


def test_unlinked_identity_on_initialized_deployment_is_not_bootstrap_eligible() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        session.add(Tenant(name="Existing Tenant", status="ACTIVE"))
        session.flush()

        with pytest.raises(HTTPException) as exc_info:
            resolve_identity_context(external_identity("unlinked-user"), session)

        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == UNLINKED_IDENTITY_DETAIL


def test_identity_context_resolves_active_membership_and_only_active_roles() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity_context(session)
        context = resolve_identity_context(external_identity(), session)

        assert context.user.user_id == data["user"].user_id
        assert context.tenant.tenant_id == data["tenant"].tenant_id
        assert context.membership.membership_id == data["membership"].membership_id
        assert context.roles == ["TENANT_ADMIN"]


@pytest.mark.parametrize("disabled_target", ["identity_link", "user", "membership", "tenant"])
def test_identity_context_fails_closed_when_access_state_is_disabled(disabled_target: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity_context(session)

        if disabled_target == "identity_link":
            data["identity_link"].status = "DISABLED"
        elif disabled_target == "user":
            data["user"].status = "DISABLED"
        elif disabled_target == "membership":
            data["membership"].membership_status = "DISABLED"
        else:
            data["tenant"].status = "DISABLED"
        session.flush()

        with pytest.raises(HTTPException) as exc_info:
            resolve_identity_context(external_identity(), session)

        assert exc_info.value.status_code == 403


def test_identity_context_requires_explicit_selection_for_multiple_active_memberships() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity_context(session)
        second_tenant = Tenant(name="Second Tenant", status="ACTIVE")
        session.add(second_tenant)
        session.flush()
        session.add(
            TenantMembership(
                tenant_id=second_tenant.tenant_id,
                user_id=data["user"].user_id,
                membership_status="ACTIVE",
            )
        )
        session.flush()

        with pytest.raises(HTTPException) as exc_info:
            resolve_identity_context(external_identity(), session)

        assert exc_info.value.status_code == 409
        assert "explicit tenant selection" in exc_info.value.detail
