from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import pytest


ROOT = Path(__file__).resolve().parents[1]
SETUP_SCRIPT = ROOT / "scripts" / "cloud-private-restore-test-setup.sh"


def test_restore_setup_uses_selected_compose_project() -> None:
    script = SETUP_SCRIPT.read_text(encoding="utf-8")
    assert 'PROJECT_NAME="${AI_BOX_PREPROD_COMPOSE_PROJECT_NAME:-aibox-customer-preprod}"' in script
    assert 'AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${AI_BOX_PREPROD_DIFY_COMPOSE_PROJECT_NAME:-aibox-customer-preprod-dify}"' in script
IDENTITY_HELPER = ROOT / "scripts" / "prepare-existing-deployment-restore-test-identity.py"
ISSUER_RESOLVER = ROOT / "scripts" / "resolve-restored-keycloak-issuer.py"
README = ROOT / "deploy" / "cloud-private" / "README.md"
AUTHORIZED_TENANT_ID = UUID("fdbbfcd5-e559-4ba7-90c9-93eb2d3d1ef1")
AUTHORIZED_DEPLOYMENT_ID = UUID("e13bc737-839b-4877-8fd3-2782aa75b71d")


def load_identity_helper():
    assert IDENTITY_HELPER.is_file(), "existing-deployment restore identity helper is missing"
    spec = importlib.util.spec_from_file_location("restore_identity_setup", IDENTITY_HELPER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_issuer_resolver():
    assert ISSUER_RESOLVER.is_file(), "restored issuer resolver is missing"
    spec = importlib.util.spec_from_file_location("restore_issuer_resolver", ISSUER_RESOLVER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_existing_deployment_restore_setup_operator_is_fail_closed() -> None:
    assert SETUP_SCRIPT.is_file(), "restore-test setup operator is missing"
    script = SETUP_SCRIPT.read_text(encoding="utf-8")

    for expected in (
        "set -euo pipefail",
        '[[ "$(id -u)" == "0" ]]',
        "AI_BOX_PREPROD_ENV_FILE",
        "AI_BOX_PREPROD_STATE_ROOT",
        'POSTGRES_SOCKET_DIR="${STATE_ROOT}/postgres-socket"',
        'AI_BOX_POSTGRES_SOCKET_DIR="${POSTGRES_SOCKET_DIR}"',
        "AI_BOX_RESTORE_SETUP_RECOVERY_ROOT",
        "AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE",
        "AI_BOX_SECRET_RECOVERY_KEYRING_FILE",
        "require_private_file",
        "require_new_private_path",
        "publicClient=false",
        "serviceAccountsEnabled=true",
        "standardFlowEnabled=false",
        "directAccessGrantsEnabled=false",
        "oidc-audience-mapper",
        "ai-box-web",
        "prepare-existing-deployment-restore-test-identity.py",
        "AI_BOX_RESTORE_TEST_SETUP:PASS",
    ):
        assert expected in script

    for forbidden in (
        "set -x",
        "directAccessGrantsEnabled=true",
        "standardFlowEnabled=true",
        "docker rm",
        "docker volume rm",
        "docker network rm",
        "operations",
        "fleet",
        "management",
    ):
        assert forbidden not in script.lower()

    helper = IDENTITY_HELPER.read_text(encoding="utf-8")
    assert 'RESTORE_IDENTITY_PURPOSE = "isolated_restore_test"' in helper


def test_restore_setup_uses_installer_persisted_target_not_historical_ids() -> None:
    script = SETUP_SCRIPT.read_text(encoding="utf-8")
    helper = IDENTITY_HELPER.read_text(encoding="utf-8")
    assert 'AI_BOX_INITIAL_ADMIN_TENANT_ID' in script
    assert 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID' in script
    assert 'TENANT_ID="fdbbfcd5-e559-4ba7-90c9-93eb2d3d1ef1"' not in script
    assert 'DEPLOYMENT_ID="e13bc737-839b-4877-8fd3-2782aa75b71d"' not in script
    assert 'AUTHORIZED_TENANT_ID = UUID(' not in helper
    assert 'AUTHORIZED_DEPLOYMENT_ID = UUID(' not in helper


def test_restore_setup_target_parser_requires_one_canonical_pair(tmp_path: Path) -> None:
    script = SETUP_SCRIPT.read_text(encoding="utf-8")
    parser = script.split('TARGET_IDS="$(python3 - "${ENV_FILE}" <<\'PY\'\n', 1)[1].split(
        '\nPY\n)"', 1
    )[0]
    env_path = tmp_path / "candidate.env"

    def parse(lines: str) -> subprocess.CompletedProcess[str]:
        env_path.write_text(lines, encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-c", parser, str(env_path)],
            text=True,
            capture_output=True,
            check=False,
        )

    tenant_id = str(uuid4())
    deployment_id = str(uuid4())
    lines = (
        f"AI_BOX_INITIAL_ADMIN_TENANT_ID={tenant_id}\n"
        f"AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID={deployment_id}\n"
    )
    result = parse(lines)
    assert result.returncode == 0
    assert result.stdout.strip() == f"{tenant_id} {deployment_id}"
    assert parse(lines + f"AI_BOX_INITIAL_ADMIN_TENANT_ID={tenant_id}\n").returncode != 0
    assert parse(f"AI_BOX_INITIAL_ADMIN_TENANT_ID={tenant_id}\n").returncode != 0
    assert parse(lines.replace(tenant_id, tenant_id.upper())).returncode != 0


def test_restore_setup_has_fail_closed_partial_state_resume_contract() -> None:
    script = SETUP_SCRIPT.read_text(encoding="utf-8")
    for expected in (
        "FRESH",
        "RESUME_EXISTING",
        "INVALID_PARTIAL_STATE",
        "AI_BOX_RESTORE_SETUP_EXPECT_STATE",
        "client_credentials",
        "RECOVERY_MATERIAL_CHANGED",
        "KEYCLOAK_RESUME_VALIDATION_FAILED",
    ):
        assert expected in script

    assert "RESUME_EXISTING" in script
    assert "secret-recovery-keyring.json" in script
    assert "restore-oidc.json" in script
    assert script.index('SETUP_STATE="RESUME_EXISTING"') < script.index(
        'python3 - "${ENV_FILE}" "${RECOVERY_KEYRING_FILE}" "${SETUP_STATE}"'
    )
    assert script.index("SECRET_RECOVERY_KEYRING_MISMATCH") < script.index(
        'IDENTITY_RESULT="$(compose exec'
    )
    assert "restore_credential_schema_invalid" in script
    assert "restore_credential_contract_mismatch" in script
    assert "restore_credential_not_canonical" in script
    assert 'OIDC_SHA_BEFORE="$(sha256sum' in script
    assert 'KEYRING_SHA_BEFORE="$(sha256sum' in script
    assert 'OIDC_SHA_AFTER="$(sha256sum' in script
    assert 'KEYRING_SHA_AFTER="$(sha256sum' in script

    keycloak_block = script[script.index('KEYCLOAK_SETUP_RESULT="$(python3') :]
    fresh_start = keycloak_block.index('if setup_state == "FRESH":')
    resume_start = keycloak_block.index('elif setup_state == "RESUME_EXISTING":')
    resume_end = keycloak_block.index("\n    else:", resume_start)
    fresh_body = keycloak_block[fresh_start:resume_start]
    resume_body = keycloak_block[resume_start:resume_end]
    assert "/client-secret" in fresh_body
    assert "/client-secret" not in resume_body
    assert "os.open(output_path" in fresh_body
    assert "os.open(output_path" not in resume_body
    assert '"grant_type": "client_credentials"' in resume_body


def test_restore_setup_uses_configured_issuer_not_loopback_port_guess() -> None:
    script = SETUP_SCRIPT.read_text(encoding="utf-8")
    assert 'issuer = env.get("KEYCLOAK_ISSUER", "")' in script
    assert 'discovery["issuer"] != issuer' in script
    assert 'issuer = f"http://localhost:{port}/realms/aibox"' not in script
    assert '_canonical_issuer(candidate, environment="TEST")' in script
    assert script.index('_canonical_issuer(candidate, environment="TEST")') < script.index(
        'KEYCLOAK_SETUP_RESULT="$(python3'
    )


def test_restore_runner_resolves_issuer_from_restored_product_identity() -> None:
    script = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(encoding="utf-8")
    restore_body = script.split("restore_test() {", 1)[1].split("cleanup_restore_test() {", 1)[0]
    assert "resolve-restored-keycloak-issuer.py" in restore_body
    assert "printf 'KEYCLOAK_ISSUER=%s\\n' \"${restored_issuer}\"" in restore_body
    assert '--hostname "${restored_issuer%/realms/aibox}"' in restore_body
    assert 'KEYCLOAK_ISSUER=http://localhost:8081/realms/aibox' not in restore_body


def test_restored_issuer_rejects_mixed_human_and_service_issuers(database_session) -> None:
    from app.models import IdentityLink, TenantMembership, User

    resolver = load_issuer_resolver()
    tenant, deployment, role = seed_deployment(
        database_session,
        tenant_id=AUTHORIZED_TENANT_ID,
        deployment_id=AUTHORIZED_DEPLOYMENT_ID,
    )
    admin = User(primary_display_name="Tenant Admin", status="ACTIVE")
    database_session.add(admin)
    database_session.flush()
    database_session.add(TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=admin.user_id,
        membership_status="ACTIVE",
    ))
    database_session.add(IdentityLink(
        user_id=admin.user_id,
        provider="KEYCLOAK",
        issuer="http://127.0.0.1:18081/realms/aibox",
        provider_subject=str(uuid4()),
        assurance_capability="STANDARD",
        status="ACTIVE",
        metadata_json={"purpose": "initial_admin"},
    ))
    database_session.flush()
    seed_restore_identity(
        database_session,
        tenant_id=tenant.tenant_id,
        role_id=role.role_id,
        provider_subject=str(uuid4()),
    )

    with pytest.raises(resolver.RestoredIssuerError, match="service_issuer_mismatch"):
        resolver.resolve_restored_keycloak_issuer(
            database_session,
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
        )

    service_link = next(
        link for link in database_session.query(IdentityLink)
        if link.metadata_json == {"purpose": "isolated_restore_test"}
    )
    service_link.issuer = "http://127.0.0.1:18081/realms/aibox"
    database_session.flush()
    assert resolver.resolve_restored_keycloak_issuer(
        database_session,
        tenant_id=tenant.tenant_id,
        deployment_id=deployment.deployment_id,
    ) == "http://127.0.0.1:18081/realms/aibox"

    other = User(primary_display_name="Other Admin", status="ACTIVE")
    database_session.add(other)
    database_session.flush()
    database_session.add(TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=other.user_id,
        membership_status="ACTIVE",
    ))
    database_session.add(IdentityLink(
        user_id=other.user_id,
        provider="KEYCLOAK",
        issuer="http://localhost:18081/realms/aibox",
        provider_subject=str(uuid4()),
        assurance_capability="STANDARD",
        status="ACTIVE",
        metadata_json={},
    ))
    database_session.flush()
    with pytest.raises(resolver.RestoredIssuerError, match="human_issuer_ambiguous"):
        resolver.resolve_restored_keycloak_issuer(
            database_session,
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
        )


def test_restored_issuer_supports_existing_service_only_synthetic_fixture(database_session) -> None:
    resolver = load_issuer_resolver()
    tenant, deployment, role = seed_deployment(
        database_session,
        tenant_id=AUTHORIZED_TENANT_ID,
        deployment_id=AUTHORIZED_DEPLOYMENT_ID,
    )
    seed_restore_identity(
        database_session,
        tenant_id=tenant.tenant_id,
        role_id=role.role_id,
        provider_subject=str(uuid4()),
    )
    assert resolver.resolve_restored_keycloak_issuer(
        database_session,
        tenant_id=tenant.tenant_id,
        deployment_id=deployment.deployment_id,
    ) == "http://localhost:8081/realms/aibox"


def test_restore_setup_documentation_preserves_synthetic_and_release_boundaries() -> None:
    readme = README.read_text(encoding="utf-8")
    for expected in (
        "cloud-private-restore-test-setup.sh",
        "existing non-empty Dedicated Deployment",
        "AI_BOX_RESTORE_SETUP_RECOVERY_ROOT",
        "CUSTOMER_ONLY",
        "BACKUP_ACCEPTANCE = DEFERRED",
        "RUNTIME_REBUILD_STATUS = REQUIRED_NOT_EXECUTED",
        "PRODUCTION_SECRET_PREFLIGHT = NOT_EXECUTED",
        "AI_BOX_PREPROD_ENV_FILE=/var/lib/aibox-customer-preprod/candidate.env",
        "AI_BOX_PREPROD_STATE_ROOT=/var/lib/aibox-customer-preprod",
    ):
        assert expected in readme
    assert "/root/aibox-preprod/candidate.env" not in readme


RUN_DATABASE_INTEGRATION = os.getenv("RUN_DATABASE_INTEGRATION") == "1"


@pytest.fixture()
def database_session():
    if not RUN_DATABASE_INTEGRATION:
        pytest.skip("database integration tests require RUN_DATABASE_INTEGRATION=1")

    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session

    password = os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    engine = create_engine(
        f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}",
        pool_pre_ping=True,
    )
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                TRUNCATE TABLE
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
    with Session(engine, autoflush=False, expire_on_commit=False) as session:
        yield session
        session.rollback()
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                TRUNCATE TABLE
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
    engine.dispose()


def seed_deployment(
    session,
    *,
    tenant_id=None,
    deployment_id=None,
    mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
    environment="DEVELOPMENT",
    lifecycle="ACTIVE",
    create_role=True,
):
    from app.models import Deployment, Instance, Role, Tenant

    tenant = Tenant(tenant_id=tenant_id or uuid4(), name=f"Tenant {uuid4()}", status="ACTIVE")
    session.add(tenant)
    session.flush()
    deployment = Deployment(
        deployment_id=deployment_id or uuid4(),
        tenant_id=tenant.tenant_id,
        deployment_mode=mode,
        environment=environment,
        lifecycle_status=lifecycle,
        health_status="UNKNOWN",
    )
    role = (
        Role(tenant_id=tenant.tenant_id, name="TENANT_ADMIN", status="ACTIVE")
        if create_role
        else None
    )
    session.add(deployment)
    if role is not None:
        session.add(role)
    session.flush()
    session.add(
        Instance(
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
            instance_type="PRIMARY",
            runtime_role="PRIMARY",
            lifecycle_status="ACTIVE",
            health_status="UNKNOWN",
            external_resource_ref={},
        )
    )
    session.flush()
    return tenant, deployment, role


def seed_restore_identity(session, *, tenant_id, role_id, provider_subject):
    from app.models import IdentityLink, MembershipRole, TenantMembership, User

    user = User(primary_display_name="Restore Test Service", status="ACTIVE")
    session.add(user)
    session.flush()
    membership = TenantMembership(
        tenant_id=tenant_id,
        user_id=user.user_id,
        membership_status="ACTIVE",
    )
    session.add(membership)
    session.flush()
    rows = [
        IdentityLink(
            user_id=user.user_id,
            provider="KEYCLOAK",
            issuer="http://localhost:8081/realms/aibox",
            provider_subject=provider_subject,
            assurance_capability="STANDARD",
            status="ACTIVE",
            metadata_json={"purpose": "isolated_restore_test"},
        )
    ]
    if role_id is not None:
        rows.append(
            MembershipRole(
                tenant_id=tenant_id,
                membership_id=membership.membership_id,
                role_id=role_id,
            )
        )
    session.add_all(rows)
    session.flush()


def restore_identity_counts(session):
    from sqlalchemy import func, select
    from app.models import IdentityLink, Instance, MembershipRole, Role, TenantMembership, User

    return (
        session.scalar(select(func.count(User.user_id))),
        session.scalar(select(func.count(TenantMembership.membership_id))),
        session.scalar(select(func.count(IdentityLink.identity_link_id))),
        session.scalar(select(func.count(MembershipRole.membership_id))),
        session.scalar(select(func.count(Instance.instance_id))),
        session.scalar(select(func.count(Role.role_id))),
    )


def test_identity_setup_creates_only_missing_exact_tenant_admin_role(database_session) -> None:
    from sqlalchemy import func, select
    from app.models import IdentityLink, Instance, MembershipRole, Role, TenantMembership, User

    helper = load_identity_helper()
    tenant, deployment, role = seed_deployment(
        database_session,
        tenant_id=AUTHORIZED_TENANT_ID,
        deployment_id=AUTHORIZED_DEPLOYMENT_ID,
        create_role=False,
    )
    assert role is None
    instance_count = database_session.scalar(select(func.count(Instance.instance_id)))
    provider_subject = str(uuid4())

    first = helper.reconcile_restore_test_identity(
        database_session,
        tenant_id=tenant.tenant_id,
        deployment_id=deployment.deployment_id,
        issuer="http://localhost:8081/realms/aibox",
        provider_subject=provider_subject,
    )
    database_session.flush()
    second = helper.reconcile_restore_test_identity(
        database_session,
        tenant_id=tenant.tenant_id,
        deployment_id=deployment.deployment_id,
        issuer="http://localhost:8081/realms/aibox",
        provider_subject=provider_subject,
    )
    database_session.flush()

    assert first["created"] is True
    assert second == {**first, "created": False}
    roles = list(database_session.scalars(select(Role)))
    assert len(roles) == 1
    assert roles[0].tenant_id == tenant.tenant_id
    assert roles[0].name == "TENANT_ADMIN"
    assert roles[0].status == "ACTIVE"
    assert database_session.scalar(select(func.count(User.user_id))) == 1
    assert database_session.scalar(select(func.count(TenantMembership.membership_id))) == 1
    assert database_session.scalar(select(func.count(MembershipRole.membership_id))) == 1
    assert database_session.scalar(select(func.count(IdentityLink.identity_link_id))) == 1
    assert database_session.scalar(select(func.count(Instance.instance_id))) == instance_count


def test_identity_setup_accepts_exact_restored_loopback_issuer(database_session) -> None:
    helper = load_identity_helper()
    tenant, deployment, _ = seed_deployment(
        database_session,
        tenant_id=AUTHORIZED_TENANT_ID,
        deployment_id=AUTHORIZED_DEPLOYMENT_ID,
    )
    result = helper.reconcile_restore_test_identity(
        database_session,
        tenant_id=tenant.tenant_id,
        deployment_id=deployment.deployment_id,
        issuer="http://127.0.0.1:18081/realms/aibox",
        provider_subject=str(uuid4()),
    )
    assert result["issuer"] == "http://127.0.0.1:18081/realms/aibox"


def test_existing_nonempty_deployment_identity_setup_is_exact_and_idempotent(database_session) -> None:
    from sqlalchemy import func, select
    from app.models import IdentityLink, Instance, MembershipRole, TenantMembership, User

    helper = load_identity_helper()
    tenant, deployment, _role = seed_deployment(
        database_session,
        tenant_id=AUTHORIZED_TENANT_ID,
        deployment_id=AUTHORIZED_DEPLOYMENT_ID,
    )
    other_tenant, _other_deployment, _other_role = seed_deployment(database_session)
    instance_count = database_session.scalar(select(func.count(Instance.instance_id)))

    first = helper.reconcile_restore_test_identity(
        database_session,
        tenant_id=tenant.tenant_id,
        deployment_id=deployment.deployment_id,
        issuer="http://localhost:8081/realms/aibox",
        provider_subject=str(uuid4()),
    )
    database_session.flush()
    second = helper.reconcile_restore_test_identity(
        database_session,
        tenant_id=tenant.tenant_id,
        deployment_id=deployment.deployment_id,
        issuer=first["issuer"],
        provider_subject=first["provider_subject"],
    )
    database_session.flush()

    assert first["status"] == "PASS"
    assert first["created"] is True
    assert second == {**first, "created": False}
    assert database_session.scalar(select(func.count(User.user_id))) == 1
    assert database_session.scalar(select(func.count(IdentityLink.identity_link_id))) == 1
    assert database_session.scalar(select(func.count(TenantMembership.membership_id))) == 1
    assert database_session.scalar(select(func.count(MembershipRole.membership_id))) == 1
    assert database_session.scalar(select(func.count(Instance.instance_id))) == instance_count
    membership = database_session.scalar(select(TenantMembership))
    assert membership is not None and membership.tenant_id == tenant.tenant_id
    assert membership.tenant_id != other_tenant.tenant_id
    link = database_session.scalar(select(IdentityLink))
    assert link is not None and link.metadata_json == {"purpose": "isolated_restore_test"}


@pytest.mark.parametrize(
    ("mode", "environment", "lifecycle"),
    [
        ("ON_SITE", "DEVELOPMENT", "ACTIVE"),
        ("CUSTOMER_OWNED_CLOUD_PRIVATE", "TEST", "ACTIVE"),
        ("CUSTOMER_OWNED_CLOUD_PRIVATE", "DEVELOPMENT", "SUSPENDED"),
    ],
)
def test_identity_setup_rejects_wrong_deployment_boundary(
    database_session, mode: str, environment: str, lifecycle: str
) -> None:
    helper = load_identity_helper()
    tenant, deployment, _role = seed_deployment(
        database_session,
        tenant_id=AUTHORIZED_TENANT_ID,
        deployment_id=AUTHORIZED_DEPLOYMENT_ID,
        mode=mode,
        environment=environment,
        lifecycle=lifecycle,
    )

    with pytest.raises(helper.RestoreIdentitySetupError):
        helper.reconcile_restore_test_identity(
            database_session,
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
            issuer="http://localhost:8081/realms/aibox",
            provider_subject=str(uuid4()),
        )


def test_identity_setup_rejects_cross_tenant_provider_subject_collision(database_session) -> None:
    from app.models import IdentityLink, TenantMembership, User

    helper = load_identity_helper()
    tenant, deployment, _role = seed_deployment(
        database_session,
        tenant_id=AUTHORIZED_TENANT_ID,
        deployment_id=AUTHORIZED_DEPLOYMENT_ID,
    )
    other_tenant, _other_deployment, _other_role = seed_deployment(database_session)
    user = User(primary_display_name="Existing Other Tenant Service", status="ACTIVE")
    database_session.add(user)
    database_session.flush()
    database_session.add_all(
        [
            TenantMembership(
                tenant_id=other_tenant.tenant_id,
                user_id=user.user_id,
                membership_status="ACTIVE",
            ),
            IdentityLink(
                user_id=user.user_id,
                provider="KEYCLOAK",
                issuer="http://localhost:8081/realms/aibox",
                provider_subject="restore-service-subject",
                assurance_capability="STANDARD",
                status="ACTIVE",
                metadata_json={"purpose": "isolated_restore_test"},
            ),
        ]
    )
    database_session.flush()

    with pytest.raises(helper.RestoreIdentitySetupError):
        helper.reconcile_restore_test_identity(
            database_session,
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
            issuer="http://localhost:8081/realms/aibox",
            provider_subject="restore-service-subject",
        )


def test_identity_setup_rejects_inactive_tenant_admin_role_without_replacement(
    database_session,
) -> None:
    helper = load_identity_helper()
    tenant, deployment, role = seed_deployment(
        database_session,
        tenant_id=AUTHORIZED_TENANT_ID,
        deployment_id=AUTHORIZED_DEPLOYMENT_ID,
    )
    role.status = "DISABLED"
    database_session.flush()
    before = restore_identity_counts(database_session)

    with pytest.raises(helper.RestoreIdentitySetupError):
        helper.reconcile_restore_test_identity(
            database_session,
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
            issuer="http://localhost:8081/realms/aibox",
            provider_subject=str(uuid4()),
        )

    assert restore_identity_counts(database_session) == before


def test_existing_identity_without_role_mapping_fails_without_creating_role(
    database_session,
) -> None:
    helper = load_identity_helper()
    tenant, deployment, role = seed_deployment(
        database_session,
        tenant_id=AUTHORIZED_TENANT_ID,
        deployment_id=AUTHORIZED_DEPLOYMENT_ID,
        create_role=False,
    )
    assert role is None
    seed_restore_identity(
        database_session,
        tenant_id=tenant.tenant_id,
        role_id=None,
        provider_subject="existing-unmapped-restore-subject",
    )
    before = restore_identity_counts(database_session)

    with pytest.raises(helper.RestoreIdentitySetupError):
        helper.reconcile_restore_test_identity(
            database_session,
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
            issuer="http://localhost:8081/realms/aibox",
            provider_subject="existing-unmapped-restore-subject",
        )

    assert restore_identity_counts(database_session) == before


def test_identity_setup_accepts_installer_selected_development_target(database_session) -> None:
    helper = load_identity_helper()
    tenant, deployment, _role = seed_deployment(database_session)

    result = helper.reconcile_restore_test_identity(
        database_session,
        tenant_id=tenant.tenant_id,
        deployment_id=deployment.deployment_id,
        issuer="http://localhost:8081/realms/aibox",
        provider_subject=str(uuid4()),
    )
    assert result["created"] is True


def test_identity_setup_rejects_cross_tenant_deployment(database_session) -> None:
    helper = load_identity_helper()
    tenant, _deployment, _role = seed_deployment(database_session)
    _other_tenant, other_deployment, _other_role = seed_deployment(database_session)

    with pytest.raises(helper.RestoreIdentitySetupError, match="deployment_not_found"):
        helper.reconcile_restore_test_identity(
            database_session,
            tenant_id=tenant.tenant_id,
            deployment_id=other_deployment.deployment_id,
            issuer="http://localhost:8081/realms/aibox",
            provider_subject=str(uuid4()),
        )


def test_identity_setup_rejects_existing_purpose_with_different_subject_without_writes(
    database_session,
) -> None:
    helper = load_identity_helper()
    tenant, deployment, role = seed_deployment(
        database_session,
        tenant_id=AUTHORIZED_TENANT_ID,
        deployment_id=AUTHORIZED_DEPLOYMENT_ID,
    )
    seed_restore_identity(
        database_session,
        tenant_id=tenant.tenant_id,
        role_id=role.role_id,
        provider_subject="old-restore-service-subject",
    )
    before = restore_identity_counts(database_session)

    with pytest.raises(helper.RestoreIdentitySetupError):
        helper.reconcile_restore_test_identity(
            database_session,
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
            issuer="http://localhost:8081/realms/aibox",
            provider_subject="new-restore-service-subject",
        )

    assert restore_identity_counts(database_session) == before


def test_identity_setup_rejects_two_purpose_identities_without_writes(database_session) -> None:
    helper = load_identity_helper()
    tenant, deployment, role = seed_deployment(
        database_session,
        tenant_id=AUTHORIZED_TENANT_ID,
        deployment_id=AUTHORIZED_DEPLOYMENT_ID,
    )
    seed_restore_identity(
        database_session,
        tenant_id=tenant.tenant_id,
        role_id=role.role_id,
        provider_subject="first-restore-service-subject",
    )
    seed_restore_identity(
        database_session,
        tenant_id=tenant.tenant_id,
        role_id=role.role_id,
        provider_subject="second-restore-service-subject",
    )
    before = restore_identity_counts(database_session)

    with pytest.raises(helper.RestoreIdentitySetupError):
        helper.reconcile_restore_test_identity(
            database_session,
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
            issuer="http://localhost:8081/realms/aibox",
            provider_subject="first-restore-service-subject",
        )

    assert restore_identity_counts(database_session) == before


def test_zero_role_identity_setup_rejects_different_purpose_subject_without_writes(
    database_session,
) -> None:
    helper = load_identity_helper()
    tenant, deployment, role = seed_deployment(
        database_session,
        tenant_id=AUTHORIZED_TENANT_ID,
        deployment_id=AUTHORIZED_DEPLOYMENT_ID,
        create_role=False,
    )
    assert role is None
    seed_restore_identity(
        database_session,
        tenant_id=tenant.tenant_id,
        role_id=None,
        provider_subject="old-restore-service-subject",
    )
    before = restore_identity_counts(database_session)

    with pytest.raises(helper.RestoreIdentitySetupError):
        helper.reconcile_restore_test_identity(
            database_session,
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
            issuer="http://localhost:8081/realms/aibox",
            provider_subject="new-restore-service-subject",
        )

    assert restore_identity_counts(database_session) == before


def test_zero_role_identity_setup_rejects_provider_subject_conflict_without_writes(
    database_session,
) -> None:
    from app.models import IdentityLink, TenantMembership, User

    helper = load_identity_helper()
    tenant, deployment, role = seed_deployment(
        database_session,
        tenant_id=AUTHORIZED_TENANT_ID,
        deployment_id=AUTHORIZED_DEPLOYMENT_ID,
        create_role=False,
    )
    assert role is None
    other_tenant, _other_deployment, _other_role = seed_deployment(database_session)
    user = User(primary_display_name="Conflicting Service", status="ACTIVE")
    database_session.add(user)
    database_session.flush()
    database_session.add_all(
        [
            TenantMembership(
                tenant_id=other_tenant.tenant_id,
                user_id=user.user_id,
                membership_status="ACTIVE",
            ),
            IdentityLink(
                user_id=user.user_id,
                provider="KEYCLOAK",
                issuer="http://localhost:8081/realms/aibox",
                provider_subject="conflicting-restore-subject",
                assurance_capability="STANDARD",
                status="ACTIVE",
                metadata_json={"purpose": "other"},
            ),
        ]
    )
    database_session.flush()
    before = restore_identity_counts(database_session)

    with pytest.raises(helper.RestoreIdentitySetupError):
        helper.reconcile_restore_test_identity(
            database_session,
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
            issuer="http://localhost:8081/realms/aibox",
            provider_subject="conflicting-restore-subject",
        )

    assert restore_identity_counts(database_session) == before


def test_missing_role_setup_does_not_grant_unrelated_membership(database_session) -> None:
    from sqlalchemy import func, select
    from app.models import MembershipRole, TenantMembership, User

    helper = load_identity_helper()
    tenant, deployment, role = seed_deployment(
        database_session,
        tenant_id=AUTHORIZED_TENANT_ID,
        deployment_id=AUTHORIZED_DEPLOYMENT_ID,
        create_role=False,
    )
    assert role is None
    unrelated_user = User(primary_display_name="Unrelated Tenant User", status="ACTIVE")
    database_session.add(unrelated_user)
    database_session.flush()
    unrelated_membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=unrelated_user.user_id,
        membership_status="ACTIVE",
    )
    database_session.add(unrelated_membership)
    database_session.flush()

    result = helper.reconcile_restore_test_identity(
        database_session,
        tenant_id=tenant.tenant_id,
        deployment_id=deployment.deployment_id,
        issuer="http://localhost:8081/realms/aibox",
        provider_subject=str(uuid4()),
    )
    database_session.flush()

    assert result["created"] is True
    assert (
        database_session.scalar(
            select(func.count(MembershipRole.membership_id)).where(
                MembershipRole.membership_id == unrelated_membership.membership_id
            )
        )
        == 0
    )
