from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.script import ScriptDirectory

# Probe the current schema head (including the V3 restore replay fence) rather than a pinned revision.
CURRENT_SCHEMA_HEAD = ScriptDirectory(
    str(Path(__file__).resolve().parents[1] / "gateway" / "alembic")
).get_current_head()
from pgqueuer.adapters.persistence.qb import QueryBuilderEnvironment
from pgqueuer.domain.settings import DBSettings, Durability
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.models import (
    ComplianceEvidenceRecord,
    Deployment,
    Event,
    LineAccountLinkIntent,
    LineChannelBinding,
    Tenant,
)
from app.restore_test_contract import canonical_json_bytes
from app.restore_test_evidence_service import RestoreTestEvidenceError, RestoreTestEvidenceService


SHA = "a" * 40
NOW = datetime(2028, 3, 1, tzinfo=timezone.utc)


def database_url() -> str:
    return (
        f"postgresql+psycopg://{os.getenv('POSTGRES_USER', 'aibox')}:"
        f"{os.getenv('POSTGRES_PASSWORD', 'test-only')}@{os.getenv('POSTGRES_HOST', '127.0.0.1')}:"
        f"{os.getenv('POSTGRES_PORT', '5432')}/{os.getenv('POSTGRES_DB', 'aibox')}"
    )


ENGINE = create_engine(database_url(), pool_pre_ping=True)


def ensure_queue_schema() -> None:
    settings = DBSettings(db_schema="aibox_queue", durability=Durability.durable)
    with ENGINE.begin() as connection:
        if connection.scalar(text("SELECT to_regnamespace('aibox_queue')")) is None:
            connection.exec_driver_sql(
                QueryBuilderEnvironment(settings=settings).build_install_query()
            )


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))


def seed(
    session: Session,
    name: str = "Restore Tenant",
    deployment_mode: str = "CUSTOMER_OWNED_CLOUD_PRIVATE",
    compliance_profile: str = "TW_GOV_ELIGIBLE",
) -> tuple[Tenant, Deployment]:
    tenant = Tenant(name=name, status="ACTIVE")
    session.add(tenant)
    session.flush()
    deployment = Deployment(
        tenant_id=tenant.tenant_id,
        deployment_mode=deployment_mode,
        compliance_profile=compliance_profile,
        compliance_policy_version=(
            "TW_MOEA_IDA_2026_V1" if compliance_profile == "TW_GOV_ELIGIBLE" else None
        ),
        environment="TEST",
        lifecycle_status="ACTIVE",
        health_status="HEALTHY",
    )
    session.add(deployment)
    session.commit()
    return tenant, deployment


def result(
    *,
    restore_test_id,
    tenant_id,
    deployment_id,
    source_release="1.2.3",
    deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
):
    return {
        "format": "AI_BOX_ACTUAL_RESTORE_TEST_RESULT",
        "version": 1,
        "restore_test_id": str(restore_test_id),
        "backup_run_id": str(uuid4()),
        "tenant_id": str(tenant_id),
        "deployment_id": str(deployment_id),
        "deployment_mode": deployment_mode,
        "source_commit_sha": SHA,
        "source_release": source_release,
        "policy_version": "TW_MOEA_IDA_2026_V1",
        "backup_manifest_sha256": "b" * 64,
        "restic_snapshot_id": "c" * 64,
        "postgres_restore": "PASS",
        "schema_integrity": "PASS",
        "original_integrity": "PASS",
        "secret_rebind_probe": "PASS",
        "keycloak_restore": "PASS",
        "oidc_login_probe": "PASS",
        "gateway_health": "PASS",
        "product_authorization_probe": "PASS",
        "pgqueuer_state": "PASS",
        "line_replay_fence": "PASS",
        "runtime_backup_used": False,
        "runtime_rebuild_required": True,
        "runtime_rebuild_status": "REQUIRED_NOT_EXECUTED",
        "status": "PASS",
        "started_at": "2028-03-01T00:00:00Z",
        "finished_at": "2028-03-01T00:05:00Z",
    }


def write_result(root: Path, value: dict[str, object]) -> None:
    path = root / str(value["restore_test_id"]) / "result.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(canonical_json_bytes(value))
    path.chmod(0o600)


def service(
    root: Path,
    deployment_mode: str = "CUSTOMER_OWNED_CLOUD_PRIVATE",
) -> RestoreTestEvidenceService:
    return RestoreTestEvidenceService(
        result_root=root,
        source_commit_sha=SHA,
        release_version="1.2.3",
        configured_deployment_mode=deployment_mode,
        expected_owner_uid=os.getuid(),
    )


def test_real_postgres_records_bounded_restore_evidence_once(tmp_path: Path) -> None:
    with Session(ENGINE, expire_on_commit=False) as session:
        tenant, deployment = seed(session)
        restore_test_id = uuid4()
        value = result(
            restore_test_id=restore_test_id,
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
        )
        write_result(tmp_path, value)
        first = service(tmp_path).commit_evidence(
            db=session,
            tenant_id=tenant.tenant_id,
            actor_id=uuid4(),
            restore_test_id=restore_test_id,
        )
        session.commit()
        second = service(tmp_path).commit_evidence(
            db=session,
            tenant_id=tenant.tenant_id,
            actor_id=uuid4(),
            restore_test_id=restore_test_id,
        )
        session.commit()

        assert first.replayed is False
        assert second.replayed is True
        assert second.evidence_record_id == first.evidence_record_id
        evidence = session.execute(select(ComplianceEvidenceRecord)).scalar_one()
        event = session.execute(select(Event).where(Event.event_type == "restore_test.passed")).scalar_one()
        assert evidence.evidence_ref == f"RESTORE_TEST:{restore_test_id}"
        assert evidence.artifact_sha256 == __import__("hashlib").sha256(
            canonical_json_bytes(value)
        ).hexdigest()
        assert event.payload == {
            "restore_test_id": str(restore_test_id),
            "backup_run_id": value["backup_run_id"],
            "result": "PASS",
            "source_commit_sha": SHA,
            "release_version": "1.2.3",
            "deployment_mode": "CUSTOMER_OWNED_CLOUD_PRIVATE",
            "runtime_rebuild_required": True,
        }
        assert session.scalar(select(func.count()).select_from(ComplianceEvidenceRecord)) == 1
        assert session.scalar(select(func.count()).select_from(Event)) == 1


def test_standard_deployment_can_record_release_bound_restore_evidence(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, expire_on_commit=False) as session:
        tenant, deployment = seed(session, compliance_profile="STANDARD")
        restore_test_id = uuid4()
        value = result(
            restore_test_id=restore_test_id,
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
        )
        write_result(tmp_path, value)

        outcome = service(tmp_path).commit_evidence(
            db=session,
            tenant_id=tenant.tenant_id,
            actor_id=uuid4(),
            restore_test_id=restore_test_id,
        )
        session.commit()

        evidence = session.execute(select(ComplianceEvidenceRecord)).scalar_one()
        assert outcome.status == "RECORDED"
        assert deployment.compliance_policy_version is None
        assert evidence.policy_version == "TW_MOEA_IDA_2026_V1"
        assert evidence.evidence_ref == f"RESTORE_TEST:{restore_test_id}"


@pytest.mark.parametrize(
    "mismatch", ["tenant", "deployment", "mode", "release", "policy", "failed"]
)
def test_mismatch_or_nonpassing_result_never_creates_evidence(tmp_path: Path, mismatch: str) -> None:
    with Session(ENGINE, expire_on_commit=False) as session:
        tenant, deployment = seed(session)
        other, other_deployment = seed(session, "Other Tenant")
        restore_test_id = uuid4()
        value = result(
            restore_test_id=restore_test_id,
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
        )
        if mismatch == "tenant":
            value["tenant_id"] = str(other.tenant_id)
        elif mismatch == "deployment":
            value["deployment_id"] = str(other_deployment.deployment_id)
        elif mismatch == "mode":
            value["deployment_mode"] = "ON_SITE"
        elif mismatch == "release":
            value["source_release"] = "9.9.9"
        elif mismatch == "policy":
            value["policy_version"] = "TW_OTHER_POLICY"
        else:
            value["gateway_health"] = "FAIL"
        write_result(tmp_path, value)

        with pytest.raises(RestoreTestEvidenceError):
            service(tmp_path).commit_evidence(
                db=session,
                tenant_id=tenant.tenant_id,
                actor_id=uuid4(),
                restore_test_id=restore_test_id,
            )
        session.rollback()
        assert session.scalar(select(func.count()).select_from(ComplianceEvidenceRecord)) == 0
        assert session.scalar(select(func.count()).select_from(Event)) == 0


@pytest.mark.parametrize(
    ("runtime_mode", "expected_success"),
    [("ON_SITE", True), ("CUSTOMER_OWNED_CLOUD_PRIVATE", False)],
)
def test_on_site_product_probe_requires_runtime_and_restored_deployment_mode_match(
    tmp_path: Path,
    runtime_mode: str,
    expected_success: bool,
) -> None:
    # This test is intentionally independent of earlier queue tests, whose
    # isolated fixtures may remove their temporary schema after completion.
    ensure_queue_schema()
    with Session(ENGINE, expire_on_commit=False) as session:
        tenant, deployment = seed(session, deployment_mode="ON_SITE")
    originals = tmp_path / "originals"
    originals.mkdir()
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    receipt = receipts / "product-state.json"
    restore_test_id = uuid4()
    completed = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).resolve().parents[1] / "scripts" / "restore-product-smoke.py"),
            "--original-root",
            str(originals),
            "--expected-schema-revision",
            # Probe the current V3 schema, including its restore replay fence.
            CURRENT_SCHEMA_HEAD,
            "--expected-tenant-id",
            str(tenant.tenant_id),
            "--expected-deployment-id",
            str(deployment.deployment_id),
            "--expected-deployment-mode",
            "ON_SITE",
            "--restore-test-id",
            str(restore_test_id),
            "--receipt",
            str(receipt),
        ],
        env={
            **os.environ,
            "BOOTSTRAP_TOKEN": os.environ.get(
                "BOOTSTRAP_TOKEN", "restore-probe-test-bootstrap-token"
            ),
            "DEPLOYMENT_MODE": runtime_mode,
        },
        check=False,
        capture_output=True,
        text=True,
    )
    assert (completed.returncode == 0) is expected_success, completed.stderr
    assert receipt.exists() is expected_success


def test_product_restore_probe_fences_pending_v3_intent_on_current_schema(
    tmp_path: Path,
) -> None:
    ensure_queue_schema()
    now = datetime.now(timezone.utc)
    with Session(ENGINE, expire_on_commit=False) as session:
        tenant, deployment = seed(session)
        binding = LineChannelBinding(
            tenant_id=tenant.tenant_id,
            line_provider_id="restore-probe-provider",
            line_channel_id="restore-probe-channel",
            line_destination="U" + "a" * 32,
            status="PROVISIONING",
        )
        session.add(binding)
        session.flush()
        intent = LineAccountLinkIntent(
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            protocol_version="LINE_DIRECT_LINK_V3",
            recovery_generation=1,
            handoff_digest="a" * 64,
            source_event_digest="b" * 64,
            subject_commitment="c" * 64,
            created_at=now,
            absolute_not_after=now + timedelta(hours=1),
            state="PENDING_DELIVERY",
            state_version=1,
        )
        session.add(intent)
        session.commit()
        intent_id = intent.intent_id

    originals = tmp_path / "originals"
    originals.mkdir()
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    receipt = receipts / "product-state.json"
    command = [
        sys.executable,
        str(Path(__file__).resolve().parents[1] / "scripts" / "restore-product-smoke.py"),
        "--original-root", str(originals),
        "--expected-schema-revision", CURRENT_SCHEMA_HEAD,
        "--expected-tenant-id", str(tenant.tenant_id),
        "--expected-deployment-id", str(deployment.deployment_id),
        "--expected-deployment-mode", "CUSTOMER_OWNED_CLOUD_PRIVATE",
        "--restore-test-id", str(uuid4()),
        "--receipt", str(receipt),
    ]
    environment = {
        **os.environ,
        "BOOTSTRAP_TOKEN": os.environ.get(
            "BOOTSTRAP_TOKEN", "restore-probe-test-bootstrap-token"
        ),
        "DEPLOYMENT_MODE": "CUSTOMER_OWNED_CLOUD_PRIVATE",
    }
    without_fence = subprocess.run(
        command, env=environment, check=False, capture_output=True, text=True
    )
    assert without_fence.returncode == 2
    assert "RESTORE_PRODUCT_SMOKE:FAIL:RuntimeError" in without_fence.stderr
    assert not receipt.exists()
    with Session(ENGINE) as session:
        pending = session.get(LineAccountLinkIntent, intent_id)
        assert pending is not None
        assert pending.state == "PENDING_DELIVERY"
        assert pending.state_version == 1

    with_fence = subprocess.run(
        [*command, "--expire-line-pending"],
        env=environment, check=False, capture_output=True, text=True,
    )
    assert with_fence.returncode == 0, with_fence.stderr
    assert receipt.exists()
    with Session(ENGINE) as session:
        restored = session.get(LineAccountLinkIntent, intent_id)
        assert restored is not None
        assert restored.state == "EXPIRED"
        assert restored.reason_code == "RECOVERY_REPLAY_FENCE"
        assert restored.state_version == 2
