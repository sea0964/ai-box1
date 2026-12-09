from __future__ import annotations

import os
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session


if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")
os.environ.setdefault("DEPLOYMENT_MODE", "CUSTOMER_OWNED_CLOUD_PRIVATE")
os.environ.setdefault("DEPLOYMENT_ENVIRONMENT", "TEST")

from app.auth import ExternalIdentity
from app.config import Settings
from app import context_services as context_module
from app.context_services import DeploymentContextService, IdentityContextService
from app.models import (
    Deployment,
    Event,
    IdentityLink,
    Instance,
    MembershipRole,
    Role,
    Tenant,
    TenantMembership,
    User,
)
from app.schemas import TenantBootstrapRequest


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)


def deployment_settings(origin: str = "https://aibox.example.com") -> Settings:
    return Settings(
        _env_file=None,
        postgres_password="test-only",
        bootstrap_token="test-only",
        deployment_environment="DEVELOPMENT",
        ai_box_public_origin="https://customer.example.com",
        ai_box_keycloak_public_origin=origin,
        keycloak_issuer=f"{origin}/realms/aibox",
        ai_box_line_handoff_enabled="false",
        ai_box_line_handoff_key_policy_json='{"v1":null}',
        ai_box_line_handoff_recovery_not_before="0",
        ai_box_line_handoff_config_generation="1",
    )


@pytest.fixture(autouse=True)
def configured_public_issuer(monkeypatch: pytest.MonkeyPatch):
    settings = deployment_settings()
    monkeypatch.setattr(context_module, "get_settings", lambda: settings)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(
            text(
                """
                TRUNCATE TABLE
                    events,
                    identity_links,
                    membership_roles,
                    tenant_memberships,
                    roles,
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
        connection.execute(
            text(
                """
                TRUNCATE TABLE
                    events,
                    identity_links,
                    membership_roles,
                    tenant_memberships,
                    roles,
                    instances,
                    deployments,
                    users,
                    tenants
                CASCADE
                """
            )
        )


def initial_admin(subject: str = "human-admin") -> ExternalIdentity:
    return ExternalIdentity(
        provider="KEYCLOAK",
        issuer="http://localhost:8081/realms/aibox",
        subject=subject,
        username="aibox-admin",
        email="aibox-admin@example.invalid",
        assurance="STANDARD",
    )


def public_initial_admin(subject: str = "human-admin") -> ExternalIdentity:
    return ExternalIdentity(
        provider="KEYCLOAK",
        issuer="https://aibox.example.com/realms/aibox",
        subject=subject,
        username="aibox-admin",
        email="aibox-admin@example.invalid",
        assurance="STANDARD",
    )


def payload(name: str = "Demo Tenant") -> TenantBootstrapRequest:
    return TenantBootstrapRequest(
        tenant_name=name,
        admin_display_name="AI Box Admin",
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
    )


def provision(
    session: Session,
    *,
    identity: ExternalIdentity | None = None,
    request: TenantBootstrapRequest | None = None,
    target_tenant_id=None,
    target_deployment_id=None,
):
    return DeploymentContextService.provision_initial_admin(
        session,
        payload=request or payload(),
        external_identity=identity or initial_admin(),
        configured_deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        deployment_environment="DEVELOPMENT",
        app_version="0.1.0-test",
        target_tenant_id=target_tenant_id,
        target_deployment_id=target_deployment_id,
    )


def seed_restore_only(
    session: Session,
    *,
    include_instance: bool = True,
    tenant_name: str = "Demo Tenant",
) -> dict[str, object]:
    tenant = Tenant(name=tenant_name, status="ACTIVE")
    session.add(tenant)
    session.flush()
    deployment = Deployment(
        tenant_id=tenant.tenant_id,
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        environment="DEVELOPMENT",
        lifecycle_status="ACTIVE",
        health_status="HEALTHY",
        platform_version="0.1.0-test",
    )
    session.add(deployment)
    session.flush()
    instance = None
    if include_instance:
        instance = Instance(
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
            instance_type="PRIMARY",
            hostname="restore-fixture",
            runtime_role="PRIMARY",
            lifecycle_status="ACTIVE",
            health_status="HEALTHY",
            gateway_version="0.1.0-test",
            external_resource_ref={},
        )
    role = Role(tenant_id=tenant.tenant_id, name="TENANT_ADMIN", status="ACTIVE")
    restore_user = User(primary_display_name="Restore Test Service", status="ACTIVE")
    session.add_all([item for item in (instance, role, restore_user) if item is not None])
    session.flush()
    restore_membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=restore_user.user_id,
        membership_status="ACTIVE",
    )
    session.add(restore_membership)
    session.flush()
    restore_link = IdentityLink(
        user_id=restore_user.user_id,
        provider="KEYCLOAK",
        issuer="http://localhost:8081/realms/aibox",
        provider_subject=f"restore-service-account-{tenant.tenant_id}",
        assurance_capability="STANDARD",
        status="ACTIVE",
        metadata_json={"purpose": "isolated_restore_test"},
    )
    session.add_all(
        [
            MembershipRole(
                tenant_id=tenant.tenant_id,
                membership_id=restore_membership.membership_id,
                role_id=role.role_id,
            ),
            restore_link,
        ]
    )
    session.commit()
    return {
        "tenant": tenant,
        "deployment": deployment,
        "instance": instance,
        "role": role,
        "restore_user": restore_user,
        "restore_membership": restore_membership,
        "restore_link": restore_link,
    }


def target_ids(baseline: dict[str, object]) -> dict[str, object]:
    return {
        "target_tenant_id": baseline["tenant"].tenant_id,
        "target_deployment_id": baseline["deployment"].deployment_id,
    }


def seed_historical_tenants(session: Session, count: int = 6) -> tuple[dict[str, object], ...]:
    rows: list[dict[str, object]] = []
    for index in range(count):
        historical = seed_restore_only(
            session,
            tenant_name=f"Historical smoke {index}",
        )
        rows.append(
            {
                "tenant_id": historical["tenant"].tenant_id,
                "tenant_name": historical["tenant"].name,
                "deployment_id": historical["deployment"].deployment_id,
                "instance_id": historical["instance"].instance_id,
                "user_id": historical["restore_user"].user_id,
                "membership_id": historical["restore_membership"].membership_id,
                "role_id": historical["role"].role_id,
                "identity_link_id": historical["restore_link"].identity_link_id,
            }
        )
    return tuple(rows)


def historical_snapshot(
    session: Session,
    rows: tuple[dict[str, object], ...],
) -> tuple[tuple, ...]:
    snapshot: list[tuple] = []
    for row in rows:
        tenant = session.get(Tenant, row["tenant_id"])
        deployment = session.get(Deployment, row["deployment_id"])
        instance = session.get(Instance, row["instance_id"])
        user = session.get(User, row["user_id"])
        membership = session.get(TenantMembership, row["membership_id"])
        role = session.get(Role, row["role_id"])
        link = session.get(IdentityLink, row["identity_link_id"])
        assignment = session.scalar(
            select(MembershipRole).where(
                MembershipRole.tenant_id == tenant.tenant_id,
                MembershipRole.membership_id == membership.membership_id,
                MembershipRole.role_id == role.role_id,
            )
        )
        snapshot.append(
            (
                str(tenant.tenant_id),
                tenant.name,
                tenant.status,
                str(deployment.deployment_id),
                deployment.deployment_mode,
                deployment.environment,
                deployment.lifecycle_status,
                str(instance.instance_id),
                instance.instance_type,
                instance.lifecycle_status,
                str(user.user_id),
                user.primary_display_name,
                user.status,
                str(membership.membership_id),
                membership.membership_status,
                str(role.role_id),
                role.name,
                role.status,
                str(assignment.membership_id),
                str(assignment.role_id),
                str(link.identity_link_id),
                link.provider,
                link.issuer,
                link.provider_subject,
                link.status,
                link.metadata_json,
            )
        )
    return tuple(snapshot)


def counts(session: Session) -> dict[str, int]:
    return {
        model.__tablename__: session.scalar(select(func.count()).select_from(model))
        for model in (
            Tenant,
            Deployment,
            Instance,
            User,
            TenantMembership,
            Role,
            MembershipRole,
            IdentityLink,
            Event,
        )
    }


def test_empty_deployment_provisions_initial_admin_and_exact_retry_is_a_noop() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        created = provision(session)
        first_counts = counts(session)
        repeated = provision(
            session,
            target_tenant_id=created.tenant.tenant_id,
            target_deployment_id=created.deployment.deployment_id,
        )

        assert repeated.tenant.tenant_id == created.tenant.tenant_id
        assert repeated.deployment.deployment_id == created.deployment.deployment_id
        assert repeated.user.user_id == created.user.user_id
        assert repeated.membership.membership_id == created.membership.membership_id
        assert repeated.identity_link.identity_link_id == created.identity_link.identity_link_id
        assert counts(session) == first_counts == {
            "tenants": 1,
            "deployments": 1,
            "instances": 1,
            "users": 1,
            "tenant_memberships": 1,
            "roles": 1,
            "membership_roles": 1,
            "identity_links": 1,
            "events": 1,
        }


def test_restore_only_deployment_adds_human_admin_without_mutating_restore_identity() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only(session)
        restore_identity_link_id = baseline["restore_link"].identity_link_id
        created = provision(session, **target_ids(baseline))

        assert created.tenant.tenant_id == baseline["tenant"].tenant_id
        assert created.deployment.deployment_id == baseline["deployment"].deployment_id
        assert created.role.role_id == baseline["role"].role_id
        assert created.identity_link.provider_subject == "human-admin"
        assert created.identity_link.metadata_json["bootstrap"] is True
        assert session.get(IdentityLink, restore_identity_link_id).metadata_json == {
            "purpose": "isolated_restore_test"
        }
        assert counts(session) == {
            "tenants": 1,
            "deployments": 1,
            "instances": 1,
            "users": 2,
            "tenant_memberships": 2,
            "roles": 1,
            "membership_roles": 2,
            "identity_links": 2,
            "events": 1,
        }


def test_restore_only_exact_retry_returns_same_human_binding() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only(session)
        created = provision(session, **target_ids(baseline))
        first_counts = counts(session)
        repeated = provision(session, **target_ids(baseline))

        assert repeated.user.user_id == created.user.user_id
        assert repeated.identity_link.identity_link_id == created.identity_link.identity_link_id
        assert counts(session) == first_counts


def test_exact_retry_reconciles_only_legacy_bootstrap_issuer() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only(session)
        created = provision(session, **target_ids(baseline))
        before = counts(session)
        restore_snapshot = historical_snapshot(
            session,
            (
                {
                    "tenant_id": baseline["tenant"].tenant_id,
                    "tenant_name": baseline["tenant"].name,
                    "deployment_id": baseline["deployment"].deployment_id,
                    "instance_id": baseline["instance"].instance_id,
                    "user_id": baseline["restore_user"].user_id,
                    "membership_id": baseline["restore_membership"].membership_id,
                    "role_id": baseline["role"].role_id,
                    "identity_link_id": baseline["restore_link"].identity_link_id,
                },
            ),
        )
        identity_snapshot = (
            created.identity_link.identity_link_id,
            created.identity_link.user_id,
            created.identity_link.provider,
            created.identity_link.provider_subject,
            created.identity_link.provider_tenant_or_org_id,
            created.identity_link.assurance_capability,
            created.identity_link.status,
            created.identity_link.linked_at,
            created.identity_link.revoked_at,
            created.identity_link.metadata_json,
        )

        with pytest.raises(HTTPException) as unresolved:
            IdentityContextService.resolve(
                session,
                public_initial_admin(),
                "CUSTOMER_OWNED_CLOUD_PRIVATE",
            )
        assert unresolved.value.status_code == 403

        reconciled = provision(
            session,
            identity=public_initial_admin(),
            **target_ids(baseline),
        )

        assert reconciled.identity_link.identity_link_id == created.identity_link.identity_link_id
        assert reconciled.user.user_id == created.user.user_id
        assert reconciled.membership.membership_id == created.membership.membership_id
        assert reconciled.instance.instance_id == created.instance.instance_id
        assert reconciled.identity_link.issuer == public_initial_admin().issuer
        assert (
            reconciled.identity_link.identity_link_id,
            reconciled.identity_link.user_id,
            reconciled.identity_link.provider,
            reconciled.identity_link.provider_subject,
            reconciled.identity_link.provider_tenant_or_org_id,
            reconciled.identity_link.assurance_capability,
            reconciled.identity_link.status,
            reconciled.identity_link.linked_at,
            reconciled.identity_link.revoked_at,
            reconciled.identity_link.metadata_json,
        ) == identity_snapshot
        assert historical_snapshot(session, ({
            "tenant_id": baseline["tenant"].tenant_id,
            "tenant_name": baseline["tenant"].name,
            "deployment_id": baseline["deployment"].deployment_id,
            "instance_id": baseline["instance"].instance_id,
            "user_id": baseline["restore_user"].user_id,
            "membership_id": baseline["restore_membership"].membership_id,
            "role_id": baseline["role"].role_id,
            "identity_link_id": baseline["restore_link"].identity_link_id,
        },)) == restore_snapshot
        assert counts(session) == {**before, "events": before["events"] + 1}
        event = session.scalar(
            select(Event).where(
                Event.event_type == "tenant.initial_admin.issuer_reconciled"
            )
        )
        assert event is not None
        assert event.source == "installer.initial_admin"
        assert event.payload == {
            "result": "RECONCILED",
            "reason": "PUBLIC_ISSUER_CUTOVER",
            "identity_provider": "KEYCLOAK",
        }

        context = IdentityContextService.resolve(
            session,
            public_initial_admin(),
            "CUSTOMER_OWNED_CLOUD_PRIVATE",
        )
        assert context.user.user_id == created.user.user_id
        assert context.membership.membership_id == created.membership.membership_id
        assert context.tenant.tenant_id == baseline["tenant"].tenant_id
        assert context.roles == ["TENANT_ADMIN"]


def test_reconciled_retry_is_idempotent() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only(session)
        created = provision(session, **target_ids(baseline))
        reconciled = provision(
            session,
            identity=public_initial_admin(),
            **target_ids(baseline),
        )
        after_reconciliation = counts(session)

        for _ in range(2):
            repeated = provision(
                session,
                identity=public_initial_admin(),
                **target_ids(baseline),
            )
            assert repeated.identity_link.identity_link_id == created.identity_link.identity_link_id
            assert repeated.identity_link.issuer == public_initial_admin().issuer

        assert reconciled.identity_link.identity_link_id == created.identity_link.identity_link_id
        assert counts(session) == after_reconciliation
        assert session.scalar(
            select(func.count()).select_from(Event).where(
                Event.event_type == "tenant.initial_admin.issuer_reconciled"
            )
        ) == 1


@pytest.mark.parametrize(
    "drift",
    (
        "wrong_legacy_issuer",
        "metadata",
        "disabled_link",
        "inactive_user",
        "inactive_membership",
        "missing_assignment",
        "third_admin",
        "third_subject_link",
        "current_collision",
        "restore_metadata",
        "assurance",
        "wrong_current_issuer",
        "wrong_subject",
    ),
)
def test_legacy_bootstrap_issuer_reconciliation_fails_closed_on_graph_drift(
    drift: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only(session)
        created = provision(session, **target_ids(baseline))
        if drift == "wrong_legacy_issuer":
            created.identity_link.issuer = "http://127.0.0.1:8081/realms/aibox"
        elif drift == "metadata":
            created.identity_link.metadata_json = {
                **created.identity_link.metadata_json,
                "unexpected": True,
            }
        elif drift == "disabled_link":
            created.identity_link.status = "DISABLED"
        elif drift == "inactive_user":
            created.user.status = "DISABLED"
        elif drift == "inactive_membership":
            created.membership.membership_status = "DISABLED"
        elif drift == "missing_assignment":
            assignment = session.scalar(
                select(MembershipRole).where(
                    MembershipRole.tenant_id == baseline["tenant"].tenant_id,
                    MembershipRole.membership_id == created.membership.membership_id,
                )
            )
            session.delete(assignment)
        elif drift == "third_admin":
            user = User(primary_display_name="Unexpected Admin", status="ACTIVE")
            session.add(user)
            session.flush()
            membership = TenantMembership(
                tenant_id=baseline["tenant"].tenant_id,
                user_id=user.user_id,
                membership_status="ACTIVE",
            )
            session.add(membership)
            session.flush()
            session.add(
                MembershipRole(
                    tenant_id=baseline["tenant"].tenant_id,
                    membership_id=membership.membership_id,
                    role_id=baseline["role"].role_id,
                )
            )
        elif drift == "third_subject_link":
            session.add(
                IdentityLink(
                    user_id=created.user.user_id,
                    provider="KEYCLOAK",
                    issuer="https://other.invalid/realms/aibox",
                    provider_subject=created.identity_link.provider_subject,
                    assurance_capability="STANDARD",
                    status="ACTIVE",
                    metadata_json={"bootstrap": True},
                )
            )
        elif drift == "current_collision":
            user = User(primary_display_name="Collision", status="ACTIVE")
            session.add(user)
            session.flush()
            session.add(
                IdentityLink(
                    user_id=user.user_id,
                    provider="KEYCLOAK",
                    issuer=public_initial_admin().issuer,
                    provider_subject=created.identity_link.provider_subject,
                    assurance_capability="STANDARD",
                    status="ACTIVE",
                    metadata_json={},
                )
            )
        elif drift == "restore_metadata":
            baseline["restore_link"].metadata_json = {"purpose": "unexpected"}
        elif drift == "assurance":
            created.identity_link.assurance_capability = "HIGH"
        session.commit()
        before = counts(session)
        legacy_issuer = created.identity_link.issuer
        requested_identity = public_initial_admin()
        if drift == "wrong_current_issuer":
            requested_identity = ExternalIdentity(
                provider="KEYCLOAK",
                issuer="https://other.invalid/realms/aibox",
                subject="human-admin",
                username="aibox-admin",
                email="aibox-admin@example.invalid",
                assurance="STANDARD",
            )
        elif drift == "wrong_subject":
            requested_identity = public_initial_admin("other-human")

        with pytest.raises(HTTPException) as exc_info:
            provision(
                session,
                identity=requested_identity,
                **target_ids(baseline),
            )
        session.rollback()

        assert exc_info.value.status_code == 409
        assert session.get(IdentityLink, created.identity_link.identity_link_id).issuer == legacy_issuer
        assert counts(session) == before
        assert session.scalar(
            select(func.count()).select_from(Event).where(
                Event.event_type == "tenant.initial_admin.issuer_reconciled"
            )
        ) == 0


def test_issuer_reconciliation_rolls_back_when_commit_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only(session)
        created = provision(session, **target_ids(baseline))
        identity_link_id = created.identity_link.identity_link_id
        before = counts(session)

        def fail_commit() -> None:
            raise RuntimeError("simulated commit failure")

        monkeypatch.setattr(session, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="simulated commit failure"):
            provision(
                session,
                identity=public_initial_admin(),
                **target_ids(baseline),
            )
        session.rollback()

        stored = session.get(IdentityLink, identity_link_id)
        assert stored is not None
        assert stored.issuer == initial_admin().issuer
        assert counts(session) == before
        assert session.scalar(
            select(func.count()).select_from(Event).where(
                Event.event_type == "tenant.initial_admin.issuer_reconciled"
            )
        ) == 0


def test_completed_state_ignores_a_legitimate_later_tenant_admin() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only(session)
        initial = provision(session, **target_ids(baseline))
        later_user = User(primary_display_name="Later Admin", status="ACTIVE")
        session.add(later_user)
        session.flush()
        later_membership = TenantMembership(
            tenant_id=initial.tenant.tenant_id,
            user_id=later_user.user_id,
            membership_status="ACTIVE",
        )
        session.add(later_membership)
        session.flush()
        session.add_all(
            [
                MembershipRole(
                    tenant_id=initial.tenant.tenant_id,
                    membership_id=later_membership.membership_id,
                    role_id=initial.role.role_id,
                ),
                IdentityLink(
                    user_id=later_user.user_id,
                    provider="KEYCLOAK",
                    issuer="http://localhost:8081/realms/aibox",
                    provider_subject="later-human-admin",
                    assurance_capability="STANDARD",
                    status="ACTIVE",
                    metadata_json={"interactive_tenant_admin": True},
                ),
            ]
        )
        session.commit()
        before = counts(session)

        repeated = provision(session, **target_ids(baseline))

        assert repeated.user.user_id == initial.user.user_id
        assert repeated.identity_link.identity_link_id == initial.identity_link.identity_link_id
        assert counts(session) == before


def test_completed_state_with_disabled_initial_identity_is_rejected() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only(session)
        initial = provision(session, **target_ids(baseline))
        initial.identity_link.status = "DISABLED"
        session.commit()
        before = counts(session)

        with pytest.raises(HTTPException) as exc_info:
            provision(session, **target_ids(baseline))
        session.rollback()

        assert exc_info.value.status_code == 409
        assert counts(session) == before


def test_non_exact_initialized_state_is_rejected_without_mutation() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only(session)
        extra_user = User(primary_display_name="Unexpected Admin", status="ACTIVE")
        session.add(extra_user)
        session.flush()
        extra_membership = TenantMembership(
            tenant_id=baseline["tenant"].tenant_id,
            user_id=extra_user.user_id,
            membership_status="ACTIVE",
        )
        session.add(extra_membership)
        session.flush()
        session.add(
            MembershipRole(
                tenant_id=baseline["tenant"].tenant_id,
                membership_id=extra_membership.membership_id,
                role_id=baseline["role"].role_id,
            )
        )
        session.commit()
        before = counts(session)

        with pytest.raises(HTTPException) as exc_info:
            provision(session, **target_ids(baseline))
        session.rollback()

        assert exc_info.value.status_code == 409
        assert counts(session) == before


def test_existing_target_subject_with_wrong_identity_graph_is_rejected() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only(session)
        unrelated = User(primary_display_name="Unrelated", status="ACTIVE")
        session.add(unrelated)
        session.flush()
        session.add(
            IdentityLink(
                user_id=unrelated.user_id,
                provider="KEYCLOAK",
                issuer="http://localhost:8081/realms/aibox",
                provider_subject="human-admin",
                assurance_capability="STANDARD",
                status="ACTIVE",
                metadata_json={},
            )
        )
        session.commit()
        before = counts(session)

        with pytest.raises(HTTPException) as exc_info:
            provision(session, **target_ids(baseline))
        session.rollback()

        assert exc_info.value.status_code == 409
        assert counts(session) == before


def test_exact_target_ignores_historical_tenants_and_atomically_adds_missing_instance() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        historical = seed_historical_tenants(session)
        historical_before = historical_snapshot(session, historical)
        target = seed_restore_only(session, include_instance=False)
        restore_link_id = target["restore_link"].identity_link_id

        created = provision(session, **target_ids(target))

        assert historical_snapshot(session, historical) == historical_before
        assert created.tenant.tenant_id == target["tenant"].tenant_id
        assert created.deployment.deployment_id == target["deployment"].deployment_id
        assert created.instance.tenant_id == target["tenant"].tenant_id
        assert created.instance.deployment_id == target["deployment"].deployment_id
        assert created.instance.instance_type == "PRIMARY"
        assert created.instance.runtime_role == "PRIMARY"
        assert created.instance.lifecycle_status == "ACTIVE"
        assert created.instance.health_status == "UNKNOWN"
        assert created.instance.gateway_version == "0.1.0-test"
        assert created.instance.external_resource_ref == {}
        assert session.get(IdentityLink, restore_link_id).metadata_json == {
            "purpose": "isolated_restore_test"
        }
        first_counts = counts(session)

        repeated = provision(session, **target_ids(target))

        assert repeated.instance.instance_id == created.instance.instance_id
        assert repeated.user.user_id == created.user.user_id
        assert counts(session) == first_counts == {
            "tenants": 7,
            "deployments": 7,
            "instances": 7,
            "users": 8,
            "tenant_memberships": 8,
            "roles": 7,
            "membership_roles": 8,
            "identity_links": 8,
            "events": 1,
        }
        assert historical_snapshot(session, historical) == historical_before


def test_existing_product_state_requires_an_exact_target_pair() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_restore_only(session)
        before = counts(session)
        attempts = (
            {},
            {"target_tenant_id": target["tenant"].tenant_id},
            {"target_deployment_id": target["deployment"].deployment_id},
            {
                "target_tenant_id": uuid.uuid4(),
                "target_deployment_id": target["deployment"].deployment_id,
            },
            {
                "target_tenant_id": target["tenant"].tenant_id,
                "target_deployment_id": uuid.uuid4(),
            },
        )

        for locator in attempts:
            with pytest.raises(HTTPException) as exc_info:
                provision(session, **locator)
            session.rollback()
            assert exc_info.value.status_code == 409
            assert counts(session) == before


def test_missing_instance_is_not_left_behind_when_restore_graph_is_rejected() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_restore_only(session, include_instance=False)
        target["restore_link"].metadata_json = {"purpose": "unexpected"}
        session.commit()
        before = counts(session)

        with pytest.raises(HTTPException) as exc_info:
            provision(session, **target_ids(target))
        session.rollback()

        assert exc_info.value.status_code == 409
        assert counts(session) == before
        assert session.scalar(
            select(func.count()).select_from(Instance).where(
                Instance.tenant_id == target["tenant"].tenant_id,
                Instance.deployment_id == target["deployment"].deployment_id,
            )
        ) == 0


@pytest.mark.parametrize(
    ("instance_type", "runtime_role", "lifecycle_status", "count"),
    [
        ("SECONDARY", "SECONDARY", "ACTIVE", 1),
        ("PRIMARY", "PRIMARY", "RETIRED", 1),
        ("PRIMARY", "PRIMARY", "ACTIVE", 2),
    ],
)
def test_abnormal_exact_target_instance_state_is_rejected(
    instance_type: str,
    runtime_role: str,
    lifecycle_status: str,
    count: int,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_restore_only(session, include_instance=False)
        for index in range(count):
            session.add(
                Instance(
                    tenant_id=target["tenant"].tenant_id,
                    deployment_id=target["deployment"].deployment_id,
                    instance_type=instance_type,
                    hostname=f"unexpected-{index}",
                    runtime_role=runtime_role,
                    lifecycle_status=lifecycle_status,
                    health_status="UNKNOWN",
                    gateway_version="0.1.0-test",
                    external_resource_ref={},
                )
            )
        session.commit()
        before = counts(session)

        with pytest.raises(HTTPException) as exc_info:
            provision(session, **target_ids(target))
        session.rollback()

        assert exc_info.value.status_code == 409
        assert counts(session) == before


@pytest.mark.parametrize("origin", ["https://login.customer.example.com", "https://identity.example.com:8443"])
def test_custom_configured_issuer_reconciles_preserved_identity_and_rejects_foreign(
    monkeypatch: pytest.MonkeyPatch, origin: str
) -> None:
    settings = deployment_settings(origin)
    monkeypatch.setattr(context_module, "get_settings", lambda: settings)
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only(session)
        created = provision(session, **target_ids(baseline))
        identity_link_id = created.identity_link.identity_link_id
        before = counts(session)
        original = public_initial_admin()
        wrong_identity = ExternalIdentity(
            provider=original.provider,
            issuer="https://foreign.example.com/realms/aibox",
            subject=original.subject,
            username=original.username,
            email=original.email,
            assurance=original.assurance,
        )

        with pytest.raises(HTTPException) as rejected:
            provision(session, identity=wrong_identity, **target_ids(baseline))
        session.rollback()
        assert rejected.value.status_code == 409
        assert session.get(IdentityLink, identity_link_id).issuer == initial_admin().issuer
        assert counts(session) == before

        approved_identity = ExternalIdentity(
            provider=original.provider,
            issuer=settings.keycloak_issuer,
            subject=original.subject,
            username=original.username,
            email=original.email,
            assurance=original.assurance,
        )
        reconciled = provision(session, identity=approved_identity, **target_ids(baseline))

        assert reconciled.identity_link.identity_link_id == identity_link_id
        assert reconciled.identity_link.issuer == settings.keycloak_issuer
        assert counts(session) == {**before, "events": before["events"] + 1}
        assert IdentityContextService.resolve(
            session, approved_identity, "CUSTOMER_OWNED_CLOUD_PRIVATE"
        ).user.user_id == created.user.user_id
