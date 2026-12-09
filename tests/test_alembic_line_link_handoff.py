from __future__ import annotations

import importlib.util
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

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
MIGRATION_PATH = (
    GATEWAY_DIR / "alembic" / "versions" / "0017_line_link_handoff.py"
)
NOW = datetime(2026, 8, 31, tzinfo=timezone.utc)


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)


def alembic_config() -> Config:
    config = Config(str(GATEWAY_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(GATEWAY_DIR / "alembic"))
    config.set_main_option("prepend_sys_path", str(GATEWAY_DIR))
    config.set_main_option("path_separator", "os")
    return config


def test_alembic_environment_preserves_existing_application_loggers() -> None:
    application_logger = logging.getLogger("app.manual_upload_service")
    application_logger.disabled = False

    command.current(alembic_config())

    assert application_logger.disabled is False


@pytest.fixture(autouse=True)
def restore_head() -> None:
    config = alembic_config()
    command.upgrade(config, "head")
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))
    yield
    command.upgrade(config, "head")
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))


def seed_line_foundation(connection) -> dict[str, uuid.UUID]:
    values = {
        "tenant_id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "membership_id": uuid.uuid4(),
        "binding_id": uuid.uuid4(),
        "identity_link_id": uuid.uuid4(),
    }
    connection.execute(
        text(
            """
            INSERT INTO tenants
                (tenant_id, name, status, created_at, updated_at)
            VALUES
                (:tenant_id, 'Migration Tenant', 'ACTIVE', :now, :now)
            """
        ),
        {**values, "now": NOW},
    )
    connection.execute(
        text(
            """
            INSERT INTO users
                (user_id, primary_display_name, status, created_at, updated_at)
            VALUES
                (:user_id, 'Migration User', 'ACTIVE', :now, :now)
            """
        ),
        {**values, "now": NOW},
    )
    connection.execute(
        text(
            """
            INSERT INTO tenant_memberships
                (membership_id, tenant_id, user_id, department_id,
                 membership_status, created_at, updated_at)
            VALUES
                (:membership_id, :tenant_id, :user_id, NULL,
                 'ACTIVE', :now, :now)
            """
        ),
        {**values, "now": NOW},
    )
    connection.execute(
        text(
            """
            INSERT INTO line_channel_bindings
                (binding_id, tenant_id, line_provider_id, line_channel_id,
                 line_destination, channel_secret_ref, channel_access_token_ref,
                 status, last_validated_at, last_error, created_at, updated_at)
            VALUES
                (:binding_id, :tenant_id, 'migration-provider', 'migration-channel',
                 'U00000000000000000000000000000001', NULL, NULL,
                 'PROVISIONING', NULL, NULL, :now, :now)
            """
        ),
        {**values, "now": NOW},
    )
    connection.execute(
        text(
            """
            INSERT INTO identity_links
                (identity_link_id, user_id, provider, issuer, provider_subject,
                 provider_tenant_or_org_id, assurance_capability, status,
                 linked_at, revoked_at, metadata_json)
            VALUES
                (:identity_link_id, :user_id, 'LINE', 'line:migration',
                 'U00000000000000000000000000000001', 'migration-provider',
                 'STANDARD', 'ACTIVE', :now, NULL, '{}'::jsonb)
            """
        ),
        {**values, "now": NOW},
    )
    return values


def insert_session(
    connection,
    values: dict[str, uuid.UUID],
    *,
    status: str,
    nonce_digest: str,
    handoff_digest: str | None = None,
    redirect_committed_at: datetime | None = None,
) -> uuid.UUID:
    session_id = uuid.uuid4()
    completed_at = None if status == "PENDING" else NOW + timedelta(minutes=1)
    identity_link_id = values["identity_link_id"] if status == "CONSUMED" else None
    columns = ""
    binds: dict[str, object] = {
        **values,
        "link_session_id": session_id,
        "nonce_digest": nonce_digest,
        "status": status,
        "expires_at": NOW + timedelta(minutes=5),
        "completed_at": completed_at,
        "session_identity_link_id": identity_link_id,
        "now": NOW,
    }
    inserted_values = ""
    if handoff_digest is not None or redirect_committed_at is not None:
        columns = ", handoff_digest, redirect_committed_at"
        inserted_values = ", :handoff_digest, :redirect_committed_at"
        binds.update(
            handoff_digest=handoff_digest,
            redirect_committed_at=redirect_committed_at,
        )
    connection.execute(
        text(
            f"""
            INSERT INTO line_account_link_sessions
                (link_session_id, tenant_id, binding_id, membership_id, user_id,
                 nonce_digest, status, expires_at, completed_at, identity_link_id,
                 created_at, updated_at{columns})
            VALUES
                (:link_session_id, :tenant_id, :binding_id, :membership_id, :user_id,
                 :nonce_digest, :status, :expires_at, :completed_at,
                 :session_identity_link_id, :now, :now{inserted_values})
            """
        ),
        binds,
    )
    return session_id


def test_0016_0017_downgrade_reupgrade_preserves_legacy_terminal_history() -> None:
    config = alembic_config()
    command.downgrade(config, "0016_line_linking_foundation")
    with ENGINE.begin() as connection:
        values = seed_line_foundation(connection)
        session_ids = {
            status: insert_session(
                connection,
                values,
                status=status,
                nonce_digest=character * 64,
            )
            for status, character in (
                ("PENDING", "a"),
                ("EXPIRED", "b"),
                ("CONSUMED", "c"),
                ("FAILED", "d"),
            )
        }

    command.upgrade(config, "0017_line_link_handoff")
    with ENGINE.connect() as connection:
        rows = {
            row.link_session_id: row
            for row in connection.execute(
                text(
                    """
                    SELECT link_session_id, status, completed_at,
                           handoff_digest, redirect_committed_at
                    FROM line_account_link_sessions
                    """
                )
            )
        }
        assert rows[session_ids["PENDING"]].status == "EXPIRED"
        assert rows[session_ids["PENDING"]].completed_at is not None
        for status in ("EXPIRED", "CONSUMED", "FAILED"):
            assert rows[session_ids[status]].status == status
        assert all(row.handoff_digest is None for row in rows.values())
        assert all(row.redirect_committed_at is None for row in rows.values())

    command.downgrade(config, "0016_line_linking_foundation")
    columns = {
        column["name"]
        for column in inspect(ENGINE).get_columns("line_account_link_sessions")
    }
    assert "handoff_digest" not in columns
    assert "redirect_committed_at" not in columns

    command.upgrade(config, "0017_line_link_handoff")
    with ENGINE.connect() as connection:
        statuses = connection.execute(
            text("SELECT status FROM line_account_link_sessions")
        ).scalars().all()
    assert "PENDING" not in statuses


@pytest.mark.parametrize("start_revision", ["0007_saas_deployment_mode", "base"])
def test_historical_or_empty_database_upgrades_to_handoff_head(
    start_revision: str,
) -> None:
    config = alembic_config()
    command.downgrade(config, start_revision)
    command.upgrade(config, "head")

    columns = {
        column["name"]
        for column in inspect(ENGINE).get_columns("line_account_link_sessions")
    }
    assert {"handoff_digest", "redirect_committed_at"} <= columns


def test_failed_0017_upgrade_rolls_back_all_schema_and_data_changes() -> None:
    config = alembic_config()
    command.downgrade(config, "0016_line_linking_foundation")
    with ENGINE.begin() as connection:
        values = seed_line_foundation(connection)
        pending_id = insert_session(
            connection,
            values,
            status="PENDING",
            nonce_digest="e" * 64,
        )

    spec = importlib.util.spec_from_file_location("migration_0017", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    class FailingOperations:
        def __init__(self, operations: Operations) -> None:
            self.operations = operations

        def __getattr__(self, name: str):
            return getattr(self.operations, name)

        def create_check_constraint(self, name: str, *args, **kwargs) -> None:
            if name == "ck_line_link_sessions_redirect_window":
                raise RuntimeError("injected migration failure")
            self.operations.create_check_constraint(name, *args, **kwargs)

    with pytest.raises(RuntimeError, match="injected migration failure"):
        with ENGINE.begin() as connection:
            operations = Operations(MigrationContext.configure(connection))
            migration.op = FailingOperations(operations)
            migration.upgrade()

    columns = {
        column["name"]
        for column in inspect(ENGINE).get_columns("line_account_link_sessions")
    }
    assert "handoff_digest" not in columns
    assert "redirect_committed_at" not in columns
    with ENGINE.connect() as connection:
        row = connection.execute(
            text(
                "SELECT status, completed_at FROM line_account_link_sessions "
                "WHERE link_session_id = :session_id"
            ),
            {"session_id": pending_id},
        ).one()
    assert row.status == "PENDING"
    assert row.completed_at is None


def test_downgrade_expires_accepted_pending_before_replay_columns_drop() -> None:
    config = alembic_config()
    with ENGINE.begin() as connection:
        values = seed_line_foundation(connection)
        pending_id = insert_session(
            connection,
            values,
            status="PENDING",
            nonce_digest="f" * 64,
            handoff_digest="1" * 64,
        )

    command.downgrade(config, "0016_line_linking_foundation")
    with ENGINE.connect() as connection:
        row = connection.execute(
            text(
                "SELECT status, completed_at FROM line_account_link_sessions "
                "WHERE link_session_id = :session_id"
            ),
            {"session_id": pending_id},
        ).one()
    assert row.status == "EXPIRED"
    assert row.completed_at is not None

    command.upgrade(config, "0017_line_link_handoff")
    with ENGINE.begin() as connection:
        row = connection.execute(
            text(
                "SELECT status, handoff_digest, redirect_committed_at "
                "FROM line_account_link_sessions WHERE link_session_id = :session_id"
            ),
            {"session_id": pending_id},
        ).one()
        assert row.status == "EXPIRED"
        assert row.handoff_digest is None
        assert row.redirect_committed_at is None

        with pytest.raises(IntegrityError), connection.begin_nested():
            insert_session(
                connection,
                values,
                status="PENDING",
                nonce_digest="0" * 64,
                handoff_digest=None,
            )


def test_alembic_metadata_has_no_drift_at_handoff_head() -> None:
    command.check(alembic_config())
