from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip("database integration tests require RUN_DATABASE_INTEGRATION=1", allow_module_level=True)

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")

ROOT = Path(__file__).resolve().parents[1]
GATEWAY_DIR = ROOT / "gateway"
NOW = datetime(2026, 9, 3, tzinfo=timezone.utc)


def database_url() -> str:
    return (
        f"postgresql+psycopg://{os.getenv('POSTGRES_USER', 'aibox')}:"
        f"{os.environ['POSTGRES_PASSWORD']}@{os.getenv('POSTGRES_HOST', 'localhost')}:"
        f"{os.getenv('POSTGRES_PORT', '5432')}/{os.getenv('POSTGRES_DB', 'aibox')}"
    )


ENGINE = create_engine(database_url(), pool_pre_ping=True, poolclass=NullPool)


def config() -> Config:
    result = Config(str(GATEWAY_DIR / "alembic.ini"))
    result.set_main_option("script_location", str(GATEWAY_DIR / "alembic"))
    result.set_main_option("prepend_sys_path", str(GATEWAY_DIR))
    result.set_main_option("path_separator", "os")
    return result


def seed_deployment() -> tuple[uuid.UUID, uuid.UUID]:
    tenant_id, deployment_id = uuid.uuid4(), uuid.uuid4()
    with ENGINE.begin() as connection:
        connection.execute(
            text("INSERT INTO tenants (tenant_id,name,status,created_at,updated_at) VALUES (:t,'T','ACTIVE',:n,:n)"),
            {"t": tenant_id, "n": NOW},
        )
        connection.execute(
            text(
                "INSERT INTO deployments (deployment_id,tenant_id,deployment_mode,environment,"
                "lifecycle_status,health_status,created_at,updated_at) "
                "VALUES (:d,:t,'ON_SITE','TEST','ACTIVE','UNKNOWN',:n,:n)"
            ),
            {"d": deployment_id, "t": tenant_id, "n": NOW},
        )
    return tenant_id, deployment_id


@pytest.fixture(autouse=True)
def restore_head() -> None:
    command.upgrade(config(), "head")
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))
    yield
    command.upgrade(config(), "head")
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))


def test_0018_to_head_preserves_deployment_as_standard_null() -> None:
    command.downgrade(config(), "0018_narrow_deployment_modes")
    tenant_id, deployment_id = seed_deployment()

    command.upgrade(config(), "head")

    with ENGINE.connect() as connection:
        row = connection.execute(
            text(
                "SELECT tenant_id, compliance_profile, compliance_policy_version "
                "FROM deployments WHERE deployment_id=:d"
            ),
            {"d": deployment_id},
        ).one()
        revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    assert row == (tenant_id, "STANDARD", None)
    from alembic.script import ScriptDirectory

    script = ScriptDirectory(str(GATEWAY_DIR / "alembic"))
    assert revision == script.get_current_head()


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE deployments SET compliance_profile='UNKNOWN'",
        "UPDATE deployments SET compliance_policy_version='X' WHERE compliance_profile='STANDARD'",
        "UPDATE deployments SET compliance_profile='TW_GOV_ELIGIBLE', compliance_policy_version=NULL",
    ],
)
def test_profile_policy_database_invariants(statement: str) -> None:
    seed_deployment()
    with pytest.raises(IntegrityError), ENGINE.begin() as connection:
        connection.execute(text(statement))


def test_cross_tenant_provider_and_evidence_are_rejected() -> None:
    tenant_a, deployment_a = seed_deployment()
    tenant_b, _ = seed_deployment()
    provider_sql = text(
        """
        INSERT INTO model_provider_compliance_metadata
          (provider_metadata_id,tenant_id,deployment_id,provider_type,model_ref,origin,model_origin,
           processing_region,processing_jurisdiction,storage_region,storage_jurisdiction,
           evidence_version,evidence_ref,evidence_verified_at,provider_ownership_assessment,
           collaborator_ownership_assessment,created_at,updated_at)
        VALUES
          (:id,:tenant,:deployment,'P','M','US','US','TW','TW','TW','TW',
           'TW_MOEA_IDA_2026_V1','evidence://provider',:now,'UNKNOWN','UNKNOWN',:now,:now)
        """
    )
    with pytest.raises(IntegrityError), ENGINE.begin() as connection:
        connection.execute(
            provider_sql,
            {"id": uuid.uuid4(), "tenant": tenant_b, "deployment": deployment_a, "now": NOW},
        )

    evidence_sql = text(
        """
        INSERT INTO compliance_evidence_records
          (evidence_record_id,tenant_id,deployment_id,evidence_type,policy_version,source_commit_sha,
           release_version,artifact_sha256,evidence_ref,evidence_date,verified_at,created_at)
        VALUES
          (:id,:tenant,:deployment,'RESTORE_TEST','TW_MOEA_IDA_2026_V1',:sha,
           '0.1.0',:artifact,'evidence://restore',:day,:now,:now)
        """
    )
    with pytest.raises(IntegrityError), ENGINE.begin() as connection:
        connection.execute(
            evidence_sql,
            {
                "id": uuid.uuid4(),
                "tenant": tenant_b,
                "deployment": deployment_a,
                "sha": "a" * 40,
                "artifact": "b" * 64,
                "day": date(2026, 9, 3),
                "now": NOW,
            },
        )
    assert tenant_a != tenant_b


def test_assessment_metadata_shape_is_type_specific_and_fail_closed() -> None:
    tenant_id, deployment_id = seed_deployment()
    base = {
        "id": uuid.uuid4(),
        "tenant": tenant_id,
        "deployment": deployment_id,
        "sha": "a" * 40,
        "artifact": "b" * 64,
        "day": date(2026, 9, 3),
        "now": NOW,
    }
    assessment_without_metadata = text(
        """
        INSERT INTO compliance_evidence_records
          (evidence_record_id,tenant_id,deployment_id,evidence_type,policy_version,source_commit_sha,
           release_version,artifact_sha256,evidence_ref,evidence_date,verified_at,created_at)
        VALUES
          (:id,:tenant,:deployment,'THIRD_PARTY_SECURITY_ASSESSMENT','TW_MOEA_IDA_2026_V1',:sha,
           '0.1.0',:artifact,'evidence://assessment',:day,:now,:now)
        """
    )
    with pytest.raises(IntegrityError), ENGINE.begin() as connection:
        connection.execute(assessment_without_metadata, base)

    restore_with_assessment_metadata = text(
        """
        INSERT INTO compliance_evidence_records
          (evidence_record_id,tenant_id,deployment_id,evidence_type,policy_version,source_commit_sha,
           release_version,artifact_sha256,evidence_ref,evidence_date,assessment_assessor,
           assessment_scope,assessment_status,verified_at,created_at)
        VALUES
          (:id,:tenant,:deployment,'RESTORE_TEST','TW_MOEA_IDA_2026_V1',:sha,
           '0.1.0',:artifact,'evidence://restore',:day,'Lab','scope','PASSED',:now,:now)
        """
    )
    with pytest.raises(IntegrityError), ENGINE.begin() as connection:
        connection.execute(restore_with_assessment_metadata, base)

    passed_assessment = text(
        """
        INSERT INTO compliance_evidence_records
          (evidence_record_id,tenant_id,deployment_id,evidence_type,policy_version,source_commit_sha,
           release_version,artifact_sha256,evidence_ref,evidence_date,assessment_assessor,
           assessment_scope,assessment_status,verified_at,created_at)
        VALUES
          (:id,:tenant,:deployment,'THIRD_PARTY_SECURITY_ASSESSMENT','TW_MOEA_IDA_2026_V1',:sha,
           '0.1.0',:artifact,'evidence://assessment',:day,'Independent Lab','release scope','PASSED',:now,:now)
        """
    )
    with ENGINE.begin() as connection:
        connection.execute(passed_assessment, base)


def test_downgrade_removes_only_compliance_schema_and_preserves_deployment() -> None:
    _, deployment_id = seed_deployment()
    command.downgrade(config(), "0018_narrow_deployment_modes")

    inspector = inspect(ENGINE)
    assert "model_provider_compliance_metadata" not in inspector.get_table_names()
    assert "compliance_evidence_records" not in inspector.get_table_names()
    assert "compliance_profile" not in {column["name"] for column in inspector.get_columns("deployments")}
    with ENGINE.connect() as connection:
        assert connection.execute(
            text("SELECT deployment_mode FROM deployments WHERE deployment_id=:d"),
            {"d": deployment_id},
        ).scalar_one() == "ON_SITE"
