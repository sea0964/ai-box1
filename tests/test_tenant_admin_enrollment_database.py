from __future__ import annotations

import hashlib
import importlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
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
os.environ.setdefault("DEPLOYMENT_ENVIRONMENT", "DEVELOPMENT")
os.environ.setdefault("SOURCE_COMMIT_SHA", "a" * 40)

from app.auth import ExternalIdentity
from app.context_services import IdentityContextService
from app.models import (
    Deployment,
    Event,
    IdentityLink,
    MembershipRole,
    Role,
    Tenant,
    TenantMembership,
    User,
    secret_records,
)
from app.secret_store import LocalEncryptedSecretStore


SOURCE_SHA = "a" * 40
RECOVERY_SHA = "b" * 64
ISSUER = "http://localhost:8081/realms/aibox"
NOW = datetime(2026, 9, 8, 1, 2, 3, tzinfo=timezone.utc)


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)


class FixedMasterKeyProvider:
    def current_key_version(self) -> str:
        return "test"

    def available_key_versions(self) -> tuple[str, ...]:
        return ("test",)

    def get_key(self, key_version: str) -> bytes:
        assert key_version == "test"
        return b"e" * 32


def enrollment_module():
    try:
        return importlib.import_module("app.tenant_admin_enrollment_service")
    except ModuleNotFoundError:
        pytest.fail("tenant admin enrollment service is not implemented")


def reset_domain_state() -> None:
    with ENGINE.begin() as connection:
        connection.execute(
            text(
                """
                TRUNCATE TABLE
                    events,
                    secret_records,
                    identity_links,
                    membership_roles,
                    tenant_memberships,
                    roles,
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


def seed_restore_only_baseline(session: Session) -> SimpleNamespace:
    tenant = Tenant(name="Demo Tenant", status="ACTIVE")
    restore_user = User(primary_display_name="Restore Test Service", status="ACTIVE")
    synthetic_user = User(primary_display_name="Upload Smoke User", status="ACTIVE")
    session.add_all([tenant, restore_user, synthetic_user])
    session.flush()

    deployment = Deployment(
        tenant_id=tenant.tenant_id,
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        environment="DEVELOPMENT",
        lifecycle_status="ACTIVE",
        health_status="HEALTHY",
        platform_version="0.1.0",
    )
    role = Role(
        tenant_id=tenant.tenant_id,
        name="TENANT_ADMIN",
        status="ACTIVE",
    )
    restore_membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=restore_user.user_id,
        membership_status="ACTIVE",
    )
    synthetic_membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=synthetic_user.user_id,
        membership_status="ACTIVE",
    )
    restore_link = IdentityLink(
        user_id=restore_user.user_id,
        provider="KEYCLOAK",
        issuer=ISSUER,
        provider_subject="restore-service-subject",
        assurance_capability="STANDARD",
        status="ACTIVE",
        metadata_json={"purpose": "isolated_restore_test"},
    )
    session.add_all(
        [
            deployment,
            role,
            restore_membership,
            synthetic_membership,
            restore_link,
        ]
    )
    session.flush()
    session.add(
        MembershipRole(
            tenant_id=tenant.tenant_id,
            membership_id=restore_membership.membership_id,
            role_id=role.role_id,
        )
    )
    session.commit()
    return SimpleNamespace(
        tenant=tenant,
        deployment=deployment,
        role=role,
        restore_user=restore_user,
        restore_membership=restore_membership,
        restore_link=restore_link,
        synthetic_user=synthetic_user,
        synthetic_membership=synthetic_membership,
    )


def external_identity(*, subject: str = "human-keycloak-subject", issuer: str = ISSUER) -> ExternalIdentity:
    return ExternalIdentity(
        provider="KEYCLOAK",
        issuer=issuer,
        subject=subject,
        username="human-admin",
        email="human-admin@example.invalid",
        assurance="STANDARD",
    )


def make_service():
    module = enrollment_module()
    return module.TenantAdminEnrollmentService(
        secret_store=LocalEncryptedSecretStore(FixedMasterKeyProvider())
    )


def prepare(session: Session, baseline: SimpleNamespace, **overrides: object):
    values: dict[str, object] = {
        "tenant_id": baseline.tenant.tenant_id,
        "deployment_id": baseline.deployment.deployment_id,
        "provider_subject": "human-keycloak-subject",
        "display_name": "Human Tenant Admin",
        "keycloak_issuer": ISSUER,
        "configured_deployment_mode": "CUSTOMER_OWNED_CLOUD_PRIVATE",
        "deployment_environment": "DEVELOPMENT",
        "source_commit_sha": SOURCE_SHA,
        "recovery_receipt_sha256": RECOVERY_SHA,
        "now": NOW,
    }
    values.update(overrides)
    return make_service().prepare_first_interactive_admin_invitation(session, **values)


def claim(
    session: Session,
    invitation: object,
    *,
    identity: ExternalIdentity | None = None,
    claim_token: str | None = None,
    now: datetime = NOW + timedelta(seconds=10),
):
    return make_service().claim_first_interactive_admin_invitation(
        session,
        invitation_id=invitation.invitation_id,
        claim_token=claim_token or invitation.claim_token,
        external_identity=identity or external_identity(),
        configured_deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        deployment_environment="DEVELOPMENT",
        source_commit_sha=SOURCE_SHA,
        now=now,
    )


def identity_counts(session: Session) -> tuple[int, int, int, int]:
    return (
        session.scalar(select(func.count(User.user_id))) or 0,
        session.scalar(select(func.count(TenantMembership.membership_id))) or 0,
        session.scalar(select(func.count()).select_from(MembershipRole)) or 0,
        session.scalar(select(func.count(IdentityLink.identity_link_id))) or 0,
    )


def test_prepare_creates_only_encrypted_active_invite_and_redacted_audit() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only_baseline(session)
        before = identity_counts(session)

        invitation = prepare(session, baseline)

        assert identity_counts(session) == before
        row = session.execute(
            select(secret_records).where(
                secret_records.c.secret_id == invitation.invitation_id
            )
        ).mappings().one()
        assert row["tenant_id"] == baseline.tenant.tenant_id
        assert row["secret_type"] == "INTERACTIVE_TENANT_ADMIN_ENROLLMENT_INVITE"
        assert row["status"] == "ACTIVE"
        assert invitation.claim_token
        assert invitation.expires_at == NOW + timedelta(seconds=900)
        assert len(invitation.preexisting_identity_graph_sha256) == 64

        event = session.scalar(
            select(Event).where(
                Event.event_type == "tenant_admin.enrollment.invitation_created"
            )
        )
        assert event is not None
        serialized = json.dumps(event.payload, sort_keys=True)
        assert "human-keycloak-subject" not in serialized
        assert "Human Tenant Admin" not in serialized
        assert invitation.claim_token not in serialized
        assert event.tenant_id == baseline.tenant.tenant_id
        assert event.deployment_id == baseline.deployment.deployment_id


def test_claim_atomically_creates_exact_identity_bundle_and_retires_invite() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only_baseline(session)
        invitation = prepare(session, baseline)
        before = identity_counts(session)

        result = claim(session, invitation)

        assert result.status == "ENROLLED"
        assert identity_counts(session) == tuple(value + 1 for value in before)
        human_link = session.scalar(
            select(IdentityLink).where(
                IdentityLink.provider == "KEYCLOAK",
                IdentityLink.issuer == ISSUER,
                IdentityLink.provider_subject == "human-keycloak-subject",
            )
        )
        assert human_link is not None
        assert human_link.metadata_json == {
            "purpose": "interactive_tenant_admin",
            "enrollment_version": 1,
        }
        human_user = session.get(User, human_link.user_id)
        assert human_user is not None
        assert human_user.primary_display_name == "Human Tenant Admin"
        human_membership = session.scalar(
            select(TenantMembership).where(
                TenantMembership.tenant_id == baseline.tenant.tenant_id,
                TenantMembership.user_id == human_user.user_id,
            )
        )
        assert human_membership is not None
        assigned_role = session.scalar(
            select(Role)
            .join(MembershipRole, MembershipRole.role_id == Role.role_id)
            .where(
                MembershipRole.tenant_id == baseline.tenant.tenant_id,
                MembershipRole.membership_id == human_membership.membership_id,
            )
        )
        assert assigned_role is not None
        assert assigned_role.role_id == baseline.role.role_id
        context = IdentityContextService.resolve(
            session,
            external_identity(),
            "CUSTOMER_OWNED_CLOUD_PRIVATE",
        )
        assert context.user.user_id == human_user.user_id
        assert context.membership.membership_id == human_membership.membership_id
        assert context.roles == ["TENANT_ADMIN"]
        assert session.scalar(
            select(secret_records.c.status).where(
                secret_records.c.secret_id == invitation.invitation_id
            )
        ) == "RETIRED"
        success = session.scalar(
            select(Event).where(
                Event.event_type == "tenant_admin.enrollment.succeeded"
            )
        )
        assert success is not None
        assert "human-keycloak-subject" not in json.dumps(success.payload)
        assert invitation.claim_token not in json.dumps(success.payload)


@pytest.mark.parametrize(
    "failure",
    ["wrong-token", "wrong-subject", "wrong-issuer", "expired", "source-drift"],
)
def test_claim_failures_leave_zero_identity_mutation(failure: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only_baseline(session)
        invitation = prepare(session, baseline)
        before = identity_counts(session)
        kwargs: dict[str, object] = {}
        if failure == "wrong-token":
            kwargs["claim_token"] = "wrong-token"
        elif failure == "wrong-subject":
            kwargs["identity"] = external_identity(subject="other-subject")
        elif failure == "wrong-issuer":
            kwargs["identity"] = external_identity(issuer="https://wrong.invalid/realms/aibox")
        elif failure == "expired":
            kwargs["now"] = NOW + timedelta(seconds=901)

        module = enrollment_module()
        with pytest.raises(module.TenantAdminEnrollmentError):
            if failure == "source-drift":
                make_service().claim_first_interactive_admin_invitation(
                    session,
                    invitation_id=invitation.invitation_id,
                    claim_token=invitation.claim_token,
                    external_identity=external_identity(),
                    configured_deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
                    deployment_environment="DEVELOPMENT",
                    source_commit_sha="c" * 40,
                    now=NOW + timedelta(seconds=10),
                )
            else:
                claim(session, invitation, **kwargs)

        assert identity_counts(session) == before
        assert session.scalar(
            select(secret_records.c.status).where(
                secret_records.c.secret_id == invitation.invitation_id
            )
        ) == "ACTIVE"


def test_replay_and_second_prepare_are_rejected_without_duplicate_identity() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only_baseline(session)
        invitation = prepare(session, baseline)
        module = enrollment_module()

        with pytest.raises(module.TenantAdminEnrollmentError):
            prepare(session, baseline)
        session.rollback()

        claim(session, invitation)
        after = identity_counts(session)
        with pytest.raises(module.TenantAdminEnrollmentError):
            claim(session, invitation)
        assert identity_counts(session) == after
        with pytest.raises(module.TenantAdminEnrollmentError):
            prepare(session, baseline)


def test_concurrent_claims_create_exactly_one_interactive_admin() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only_baseline(session)
        invitation = prepare(session, baseline)

    module = enrollment_module()

    def attempt() -> str:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
            try:
                claim(session, invitation)
            except module.TenantAdminEnrollmentError:
                return "REJECTED"
            return "ENROLLED"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = sorted(executor.map(lambda _index: attempt(), range(2)))

    assert results == ["ENROLLED", "REJECTED"]
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        assert identity_counts(session) == (3, 3, 2, 2)
        assert session.scalar(
            select(secret_records.c.status).where(
                secret_records.c.secret_id == invitation.invitation_id
            )
        ) == "RETIRED"


def test_prepare_requires_exact_restore_only_development_cloud_private_shape() -> None:
    module = enrollment_module()
    mutations = (
        ("deployment_mode", "ON_SITE"),
        ("environment", "PRODUCTION"),
        ("lifecycle_status", "SUSPENDED"),
        ("role_status", "DISABLED"),
        ("restore_link_metadata", {}),
    )
    for field, value in mutations:
        reset_domain_state()
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
            baseline = seed_restore_only_baseline(session)
            if field == "role_status":
                baseline.role.status = value
            elif field == "restore_link_metadata":
                baseline.restore_link.metadata_json = value
            else:
                setattr(baseline.deployment, field, value)
            session.commit()

            with pytest.raises(module.TenantAdminEnrollmentError):
                prepare(session, baseline)

            assert identity_counts(session) == (2, 2, 1, 1)
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(secret_records)
                    .where(
                        secret_records.c.secret_type
                        == "INTERACTIVE_TENANT_ADMIN_ENROLLMENT_INVITE"
                    )
                )
                == 0
            )


def test_target_subject_already_linked_anywhere_is_rejected() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only_baseline(session)
        linked_user = User(primary_display_name="Already Linked", status="ACTIVE")
        session.add(linked_user)
        session.flush()
        session.add(
            IdentityLink(
                user_id=linked_user.user_id,
                provider="KEYCLOAK",
                issuer=ISSUER,
                provider_subject="human-keycloak-subject",
                assurance_capability="STANDARD",
                status="DISABLED",
                metadata_json={},
            )
        )
        session.commit()

        module = enrollment_module()
        with pytest.raises(module.TenantAdminEnrollmentError):
            prepare(session, baseline)


def test_prepare_rejects_additional_tenant_admin_role_assignment() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only_baseline(session)
        session.add(
            MembershipRole(
                tenant_id=baseline.tenant.tenant_id,
                membership_id=baseline.synthetic_membership.membership_id,
                role_id=baseline.role.role_id,
            )
        )
        session.commit()
        before = identity_counts(session)

        module = enrollment_module()
        with pytest.raises(module.TenantAdminEnrollmentError) as exc_info:
            prepare(session, baseline)

        assert exc_info.value.code == "RESTORE_ONLY_BASELINE_REJECTED"
        assert identity_counts(session) == before
        assert (
            session.scalar(
                select(func.count())
                .select_from(secret_records)
                .where(secret_records.c.secret_type == module.INVITE_SECRET_TYPE)
            )
            == 0
        )


def test_claim_rejects_tenant_admin_role_assignment_added_after_prepare() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only_baseline(session)
        invitation = prepare(session, baseline)
        session.add(
            MembershipRole(
                tenant_id=baseline.tenant.tenant_id,
                membership_id=baseline.synthetic_membership.membership_id,
                role_id=baseline.role.role_id,
            )
        )
        session.commit()
        before = identity_counts(session)

        module = enrollment_module()
        with pytest.raises(module.TenantAdminEnrollmentError) as exc_info:
            claim(session, invitation)

        assert exc_info.value.code == "RESTORE_ONLY_BASELINE_REJECTED"
        assert identity_counts(session) == before
        assert session.scalar(
            select(secret_records.c.status).where(
                secret_records.c.secret_id == invitation.invitation_id
            )
        ) == "ACTIVE"


@pytest.mark.parametrize("status", ["DISABLED", "REVOKED"])
def test_prepare_rejects_any_historical_interactive_admin_link(status: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only_baseline(session)
        historical_user = User(primary_display_name="Historical Admin", status="DISABLED")
        session.add(historical_user)
        session.flush()
        session.add(
            IdentityLink(
                user_id=historical_user.user_id,
                provider="KEYCLOAK",
                issuer=ISSUER,
                provider_subject=f"historical-{status.lower()}",
                assurance_capability="STANDARD",
                status=status,
                revoked_at=NOW if status == "REVOKED" else None,
                metadata_json={
                    "purpose": "interactive_tenant_admin",
                    "enrollment_version": 1,
                },
            )
        )
        session.commit()
        before = identity_counts(session)

        module = enrollment_module()
        with pytest.raises(module.TenantAdminEnrollmentError) as exc_info:
            prepare(session, baseline)

        assert exc_info.value.code == "INTERACTIVE_ADMIN_ALREADY_EXISTS"
        assert identity_counts(session) == before
        assert (
            session.scalar(
                select(func.count())
                .select_from(secret_records)
                .where(secret_records.c.secret_type == module.INVITE_SECRET_TYPE)
            )
            == 0
        )


def test_expired_exact_invite_is_retired_and_replaced_atomically() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only_baseline(session)
        first = prepare(session, baseline)
        before = identity_counts(session)

        replacement = prepare(session, baseline, now=NOW + timedelta(seconds=901))

        assert replacement.invitation_id != first.invitation_id
        assert identity_counts(session) == before
        rows = session.execute(
            select(secret_records.c.secret_id, secret_records.c.status)
            .where(
                secret_records.c.tenant_id == baseline.tenant.tenant_id,
                secret_records.c.secret_type
                == "INTERACTIVE_TENANT_ADMIN_ENROLLMENT_INVITE",
            )
            .order_by(secret_records.c.created_at)
        ).all()
        assert rows == [
            (first.invitation_id, "RETIRED"),
            (replacement.invitation_id, "ACTIVE"),
        ]
        assert replacement.expires_at == NOW + timedelta(seconds=1801)
        expired_event = session.scalar(
            select(Event).where(
                Event.event_type
                == "tenant_admin.enrollment.invitation_expired"
            )
        )
        assert expired_event is not None
        assert expired_event.tenant_id == baseline.tenant.tenant_id
        assert "invitation_id" not in expired_event.payload


def test_malformed_active_invite_is_not_auto_retired() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only_baseline(session)
        store = LocalEncryptedSecretStore(FixedMasterKeyProvider())
        malformed_id = store.store(
            session,
            baseline.tenant.tenant_id,
            "INTERACTIVE_TENANT_ADMIN_ENROLLMENT_INVITE",
            '{"purpose":"interactive_tenant_admin_v1"}',
        )
        session.commit()
        before = identity_counts(session)

        module = enrollment_module()
        with pytest.raises(module.TenantAdminEnrollmentError) as exc_info:
            prepare(session, baseline, now=NOW + timedelta(seconds=901))

        assert exc_info.value.code == "INVITATION_PAYLOAD_INVALID"
        assert identity_counts(session) == before
        assert session.scalar(
            select(secret_records.c.status).where(
                secret_records.c.secret_id == malformed_id
            )
        ) == "ACTIVE"


def test_multiple_active_invites_are_rejected_without_auto_retirement() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only_baseline(session)
        first = prepare(session, baseline)
        store = LocalEncryptedSecretStore(FixedMasterKeyProvider())
        raw = store.read(session, baseline.tenant.tenant_id, first.invitation_id)
        second_id = store.store(
            session,
            baseline.tenant.tenant_id,
            "INTERACTIVE_TENANT_ADMIN_ENROLLMENT_INVITE",
            raw,
        )
        session.commit()
        before = identity_counts(session)

        module = enrollment_module()
        with pytest.raises(module.TenantAdminEnrollmentError) as exc_info:
            prepare(session, baseline, now=NOW + timedelta(seconds=901))

        assert exc_info.value.code == "ACTIVE_INVITATION_STATE_REJECTED"
        assert identity_counts(session) == before
        assert tuple(
            session.scalars(
                select(secret_records.c.status)
                .where(secret_records.c.secret_id.in_((first.invitation_id, second_id)))
                .order_by(secret_records.c.secret_id)
            ).all()
        ) == ("ACTIVE", "ACTIVE")


def test_claim_rolls_back_user_when_failure_is_injected_after_user_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        baseline = seed_restore_only_baseline(session)
        invitation = prepare(session, baseline)
        before = identity_counts(session)
        module = enrollment_module()

        original_add_all = session.add_all

        def fail_identity_bundle(values: object) -> None:
            materialized = list(values)
            if any(isinstance(value, MembershipRole) for value in materialized):
                raise RuntimeError("injected")
            original_add_all(materialized)

        monkeypatch.setattr(session, "add_all", fail_identity_bundle)
        with pytest.raises(module.TenantAdminEnrollmentError) as exc_info:
            make_service().claim_first_interactive_admin_invitation(
                session,
                invitation_id=invitation.invitation_id,
                claim_token=invitation.claim_token,
                external_identity=external_identity(),
                configured_deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
                deployment_environment="DEVELOPMENT",
                source_commit_sha=SOURCE_SHA,
                now=NOW + timedelta(seconds=10),
            )

        assert exc_info.value.code == "ENROLLMENT_CLAIM_FAILED"
        assert "injected" not in str(exc_info.value)
        assert identity_counts(session) == before
        assert session.scalar(
            select(secret_records.c.status).where(
                secret_records.c.secret_id == invitation.invitation_id
            )
        ) == "ACTIVE"
