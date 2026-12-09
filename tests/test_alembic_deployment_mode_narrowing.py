from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")
os.environ.setdefault("AI_BOX_PUBLIC_ORIGIN", "http://localhost:5173")
os.environ.setdefault("AI_BOX_KEYCLOAK_PUBLIC_ORIGIN", "http://localhost:8081")
os.environ.setdefault("AI_BOX_LINE_HANDOFF_ENABLED", "false")
os.environ.setdefault("AI_BOX_LINE_HANDOFF_KEY_POLICY_JSON", '{"v1":null}')
os.environ.setdefault("AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE", "0")
os.environ.setdefault("AI_BOX_LINE_HANDOFF_CONFIG_GENERATION", "1")

ROOT = Path(__file__).resolve().parents[1]
GATEWAY_DIR = ROOT / "gateway"
NOW = datetime(2026, 9, 3, tzinfo=timezone.utc)


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(
    integration_database_url(),
    pool_pre_ping=True,
    poolclass=NullPool,
)


def alembic_config() -> Config:
    config = Config(str(GATEWAY_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(GATEWAY_DIR / "alembic"))
    config.set_main_option("prepend_sys_path", str(GATEWAY_DIR))
    config.set_main_option("path_separator", "os")
    return config


def current_revision() -> str:
    with ENGINE.connect() as connection:
        return connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def deployment_mode_constraint() -> str:
    with ENGINE.connect() as connection:
        return connection.execute(
            text(
                """
                SELECT pg_get_constraintdef(oid)
                FROM pg_constraint
                WHERE conrelid = 'deployments'::regclass
                  AND conname = 'ck_deployments_deployment_mode'
                """
            )
        ).scalar_one()


def seed_deployment(mode: str) -> uuid.UUID:
    tenant_id = uuid.uuid4()
    deployment_id = uuid.uuid4()
    with ENGINE.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO tenants
                    (tenant_id, name, status, created_at, updated_at)
                VALUES
                    (:tenant_id, 'Mode Migration Tenant', 'ACTIVE', :now, :now)
                """
            ),
            {"tenant_id": tenant_id, "now": NOW},
        )
        connection.execute(
            text(
                """
                INSERT INTO deployments
                    (deployment_id, tenant_id, deployment_mode, environment,
                     lifecycle_status, health_status, created_at, updated_at)
                VALUES
                    (:deployment_id, :tenant_id, :mode, 'TEST',
                     'ACTIVE', 'UNKNOWN', :now, :now)
                """
            ),
            {
                "deployment_id": deployment_id,
                "tenant_id": tenant_id,
                "mode": mode,
                "now": NOW,
            },
        )
    return deployment_id


@pytest.fixture(autouse=True)
def restore_head() -> None:
    config = alembic_config()
    command.upgrade(config, "head")
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))
    yield
    with ENGINE.begin() as connection:
        deployments_exists = connection.execute(
            text("SELECT to_regclass('deployments') IS NOT NULL")
        ).scalar_one()
        if deployments_exists:
            connection.execute(text("DELETE FROM deployments WHERE deployment_mode = 'SAAS'"))
    command.upgrade(config, "head")
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))


def test_fresh_database_upgrades_to_narrowed_head() -> None:
    config = alembic_config()
    command.downgrade(config, "base")
    command.upgrade(config, "head")

    from alembic.script import ScriptDirectory

    assert current_revision() == ScriptDirectory.from_config(config).get_current_head()
    definition = deployment_mode_constraint()
    assert "CUSTOMER_OWNED_CLOUD_PRIVATE" in definition
    assert "ON_SITE" in definition
    assert "SAAS" not in definition


def test_0017_without_saas_rows_upgrades_without_rewriting_current_rows() -> None:
    config = alembic_config()
    command.downgrade(config, "0017_line_link_handoff")
    deployment_id = seed_deployment("CUSTOMER_OWNED_CLOUD_PRIVATE")

    command.upgrade(config, "head")

    with ENGINE.connect() as connection:
        mode = connection.execute(
            text(
                "SELECT deployment_mode FROM deployments "
                "WHERE deployment_id = :deployment_id"
            ),
            {"deployment_id": deployment_id},
        ).scalar_one()
    assert mode == "CUSTOMER_OWNED_CLOUD_PRIVATE"


def test_0017_with_saas_row_aborts_and_preserves_legacy_constraint() -> None:
    config = alembic_config()
    command.downgrade(config, "0017_line_link_handoff")
    seed_deployment("SAAS")
    before = deployment_mode_constraint()

    with pytest.raises(
        DBAPIError,
        match="cannot narrow deployment modes while SAAS deployments exist",
    ):
        command.upgrade(config, "head")

    assert current_revision() == "0017_line_link_handoff"
    assert deployment_mode_constraint() == before
    assert "SAAS" in before


def test_downgrade_restores_three_value_schema_without_rewriting_data() -> None:
    config = alembic_config()
    deployment_id = seed_deployment("ON_SITE")

    command.downgrade(config, "0017_line_link_handoff")

    definition = deployment_mode_constraint()
    assert "SAAS" in definition
    with ENGINE.connect() as connection:
        mode = connection.execute(
            text(
                "SELECT deployment_mode FROM deployments "
                "WHERE deployment_id = :deployment_id"
            ),
            {"deployment_id": deployment_id},
        ).scalar_one()
    assert mode == "ON_SITE"
    seed_deployment("SAAS")
