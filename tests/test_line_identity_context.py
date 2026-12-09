from __future__ import annotations

import os

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")

from app.auth import ExternalIdentity
from app.context_services import IdentityContextService
from app.models import (
    IdentityLink,
    MembershipRole,
    Role,
    Tenant,
    TenantMembership,
    User,
)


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
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))


def line_identity() -> ExternalIdentity:
    return ExternalIdentity(
        provider="LINE",
        issuer="line:provider:provider-a",
        subject=f"U{7:032x}",
        username=None,
        email=None,
        assurance="STANDARD",
    )


def test_line_identity_resolves_only_membership_and_roles_in_verified_tenant() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant_a = Tenant(name="Tenant A", status="ACTIVE")
        tenant_b = Tenant(name="Tenant B", status="ACTIVE")
        user = User(primary_display_name="LINE User", status="ACTIVE")
        session.add_all([tenant_a, tenant_b, user])
        session.flush()
        membership_a = TenantMembership(
            tenant_id=tenant_a.tenant_id,
            user_id=user.user_id,
            membership_status="ACTIVE",
        )
        membership_b = TenantMembership(
            tenant_id=tenant_b.tenant_id,
            user_id=user.user_id,
            membership_status="ACTIVE",
        )
        role_a = Role(tenant_id=tenant_a.tenant_id, name="TENANT_A", status="ACTIVE")
        role_b = Role(tenant_id=tenant_b.tenant_id, name="TENANT_B", status="ACTIVE")
        session.add_all([membership_a, membership_b, role_a, role_b])
        session.flush()
        session.add_all(
            [
                MembershipRole(
                    tenant_id=tenant_a.tenant_id,
                    membership_id=membership_a.membership_id,
                    role_id=role_a.role_id,
                ),
                MembershipRole(
                    tenant_id=tenant_b.tenant_id,
                    membership_id=membership_b.membership_id,
                    role_id=role_b.role_id,
                ),
                IdentityLink(
                    user_id=user.user_id,
                    provider="LINE",
                    issuer="line:provider:provider-a",
                    provider_subject=line_identity().subject,
                    status="ACTIVE",
                ),
            ]
        )
        session.commit()

        context = IdentityContextService.resolve_for_tenant(
            session,
            line_identity(),
            tenant_a.tenant_id,
        )

        assert context.tenant.tenant_id == tenant_a.tenant_id
        assert context.membership.membership_id == membership_a.membership_id
        assert context.roles == ["TENANT_A"]


@pytest.mark.parametrize("inactive", ["identity", "user", "membership", "tenant"])
def test_line_identity_fails_closed_for_inactive_tenant_bound_state(
    inactive: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant = Tenant(name="Tenant A", status="ACTIVE")
        user = User(primary_display_name="LINE User", status="ACTIVE")
        session.add_all([tenant, user])
        session.flush()
        membership = TenantMembership(
            tenant_id=tenant.tenant_id,
            user_id=user.user_id,
            membership_status="ACTIVE",
        )
        link = IdentityLink(
            user_id=user.user_id,
            provider="LINE",
            issuer="line:provider:provider-a",
            provider_subject=line_identity().subject,
            status="ACTIVE",
        )
        session.add_all([membership, link])
        session.commit()
        if inactive == "identity":
            link.status = "REVOKED"
        elif inactive == "user":
            user.status = "DISABLED"
        elif inactive == "membership":
            membership.membership_status = "DISABLED"
        else:
            tenant.status = "DISABLED"
        session.commit()

        with pytest.raises(HTTPException) as exc_info:
            IdentityContextService.resolve_for_tenant(
                session,
                line_identity(),
                tenant.tenant_id,
            )
        assert exc_info.value.status_code == 403
