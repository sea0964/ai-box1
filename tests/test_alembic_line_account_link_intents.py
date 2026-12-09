from __future__ import annotations

import ast
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = (
    ROOT
    / "gateway"
    / "alembic"
    / "versions"
    / "0022_line_account_link_intents.py"
)


def literal_assignment(name: str) -> str | None:
    tree = ast.parse(MIGRATION.read_text(encoding="utf-8"), filename=str(MIGRATION))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == name and isinstance(node.value, ast.Constant):
                return node.value.value
    return None


def test_line_account_link_intent_migration_is_additive_single_head() -> None:
    assert MIGRATION.exists()
    migration = MIGRATION.read_text(encoding="utf-8")

    assert literal_assignment("revision") == "0022_line_account_link_intents"
    assert literal_assignment("down_revision") == "0021_nas_smb_source_scope"
    assert 'op.create_table(\n        "line_account_link_intents"' in migration
    assert "INSERT INTO line_account_link_sessions" not in migration
    assert "UPDATE line_account_link_sessions" not in migration


def test_migration_declares_the_complete_bounded_security_state() -> None:
    migration = MIGRATION.read_text(encoding="utf-8")

    for column in (
        "intent_id",
        "tenant_id",
        "binding_id",
        "protocol_version",
        "recovery_generation",
        "handoff_digest",
        "source_event_digest",
        "subject_commitment",
        "created_at",
        "cta_dispatch_committed_at",
        "activation_expires_at",
        "ready_at",
        "human_expires_at",
        "absolute_not_after",
        "target_user_id",
        "target_membership_id",
        "reserved_flow_digest",
        "attempt_id",
        "reservation_at",
        "provider_call_started_at",
        "provider_result_accepted_at",
        "state",
        "reason_code",
        "link_session_id",
        "state_version",
        "audit_event_id",
        "updated_at",
    ):
        assert f'"{column}"' in migration

    assert migration.count("sa.DateTime(timezone=True)") >= 10
    for forbidden in (
        '"provider_token"',
        '"raw_nonce"',
        '"provider_subject"',
        '"line_user_id"',
    ):
        assert forbidden not in migration


def test_migration_names_fail_closed_relations_checks_and_indexes() -> None:
    migration = MIGRATION.read_text(encoding="utf-8")

    for name in (
        "uq_line_link_sessions_intent_relation",
        "uq_events_tenant_event",
        "fk_line_link_intents_tenant_binding",
        "fk_line_link_intents_target_membership_user",
        "fk_line_link_intents_completion_session",
        "fk_line_link_intents_audit_event",
        "ck_line_link_intents_state",
        "ck_line_link_intents_source_fields",
        "ck_line_link_intents_digests",
        "ck_line_link_intents_dispatch_tuple",
        "ck_line_link_intents_dispatch_window",
        "ck_line_link_intents_ready_tuple",
        "ck_line_link_intents_ready_window",
        "ck_line_link_intents_target_tuple",
        "ck_line_link_intents_reservation_tuple",
        "ck_line_link_intents_reservation_window",
        "ck_line_link_intents_provider_start_window",
        "ck_line_link_intents_provider_result_window",
        "ck_line_link_intents_session_tuple",
        "ck_line_link_intents_absolute_window",
        "ck_line_link_intents_state_version",
        "ck_line_link_intents_reason_code",
        "ck_line_link_intents_state_shape",
        "uq_line_link_intents_handoff_digest",
        "uq_line_link_intents_source_event_digest",
        "uq_line_link_intents_attempt_id",
        "uq_line_link_intents_reserved_flow_digest",
        "uq_line_link_intents_one_live_subject",
        "ix_line_link_intents_absolute_not_after",
        "ix_line_link_intents_tenant_binding",
        "ix_line_link_intents_target_membership_user",
        "ix_line_link_intents_completion_session",
        "ix_line_link_intents_audit_event",
    ):
        assert f'"{name}"' in migration

    assert "interval '15 seconds'" in migration
    assert migration.count("interval '3600 seconds'") >= 2
    assert "interval '5 seconds'" in migration
    assert "interval '8 seconds'" in migration
    assert "interval '7893 seconds'" in migration
    assert "absolute_not_after > created_at" in migration
    assert "absolute_not_after <= created_at + interval '7893 seconds'" in migration
    assert '["tenant_id", "audit_event_id"]' in migration
    assert '["events.tenant_id", "events.event_id"]' in migration
    assert "state = 'UNKNOWN' AND ((target_user_id IS NULL" in migration
    assert "AND provider_call_started_at IS NULL" in migration
    assert "OR (target_user_id IS NOT NULL" in migration
    assert "AND provider_result_accepted_at IS NULL" in migration


def test_downgrade_refuses_to_discard_any_intent_rows() -> None:
    migration = MIGRATION.read_text(encoding="utf-8")
    downgrade = migration[migration.index("def downgrade()") :]

    assert "IF EXISTS (SELECT 1 FROM line_account_link_intents)" in downgrade
    assert "cannot downgrade while " in downgrade
    assert "line_account_link_intents contains rows" in downgrade
    assert "RAISE EXCEPTION" in downgrade
    assert "LOCK TABLE line_account_link_intents IN ACCESS EXCLUSIVE MODE" in downgrade
    assert downgrade.index("LOCK TABLE") < downgrade.index("IF EXISTS")
    assert downgrade.index("RAISE EXCEPTION") < downgrade.index(
        'op.drop_table("line_account_link_intents")'
    )
    drop_table_at = downgrade.index('op.drop_table("line_account_link_intents")')
    drop_session_unique_at = downgrade.index(
        '"uq_line_link_sessions_intent_relation"'
    )
    assert drop_table_at < drop_session_unique_at


DATABASE_TEST = pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)


def database_url() -> str:
    password = os.environ.get("POSTGRES_PASSWORD", "test-only")
    return (
        "postgresql+psycopg://"
        f"{os.environ.get('POSTGRES_USER', 'aibox')}:{password}"
        f"@{os.environ.get('POSTGRES_HOST', 'localhost')}:"
        f"{os.environ.get('POSTGRES_PORT', '5432')}/"
        f"{os.environ.get('POSTGRES_DB', 'aibox')}"
    )


def alembic_config() -> Config:
    config = Config(str(ROOT / "gateway" / "alembic.ini"))
    config.set_main_option(
        "script_location", str(ROOT / "gateway" / "alembic")
    )
    config.set_main_option("prepend_sys_path", str(ROOT / "gateway"))
    config.set_main_option("path_separator", "os")
    return config


LINE_INTENT_REVISION = "0022_line_account_link_intents"


@pytest.fixture(autouse=True)
def _pin_schema_at_line_intent_revision(request):
    """These tests exercise 0021<->0022 transitions; later revisions are rolled back first.

    The schema head has moved past 0022, so start from 0022 and restore head afterwards.
    """
    if request.node.get_closest_marker("skipif") is None or os.getenv("RUN_DATABASE_INTEGRATION") != "1":
        yield
        return
    from alembic.script import ScriptDirectory

    config = alembic_config()
    scripts = ScriptDirectory.from_config(config)
    engine = create_engine(database_url(), poolclass=NullPool)
    with engine.connect() as connection:
        has_version = inspect(connection).has_table("alembic_version")
        current = connection.scalar(text("SELECT version_num FROM alembic_version")) if has_version else None
    engine.dispose()
    if current is not None and current != LINE_INTENT_REVISION:
        ancestors = {rev.revision for rev in scripts.walk_revisions("base", current)}
        if LINE_INTENT_REVISION in ancestors:
            command.downgrade(config, LINE_INTENT_REVISION)
    yield
    command.upgrade(config, "head")


@DATABASE_TEST
def test_real_migration_preserves_v1_and_refuses_destructive_downgrade() -> None:
    engine = create_engine(database_url(), poolclass=NullPool)
    config = alembic_config()
    now = datetime(2026, 9, 15, tzinfo=timezone.utc)
    ids = {
        "tenant_id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "membership_id": uuid.uuid4(),
        "binding_id": uuid.uuid4(),
        "link_session_id": uuid.uuid4(),
        "intent_id": uuid.uuid4(),
    }

    command.upgrade(config, "0021_nas_smb_source_scope")
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO tenants "
                "(tenant_id,name,status,created_at,updated_at) "
                "VALUES (:tenant_id,'V1 preservation','ACTIVE',:now,:now)"
            ),
            {**ids, "now": now},
        )
        connection.execute(
            text(
                "INSERT INTO users "
                "(user_id,primary_display_name,status,created_at,updated_at) "
                "VALUES (:user_id,'V1 user','ACTIVE',:now,:now)"
            ),
            {**ids, "now": now},
        )
        connection.execute(
            text(
                "INSERT INTO tenant_memberships "
                "(membership_id,tenant_id,user_id,membership_status,"
                "created_at,updated_at) "
                "VALUES (:membership_id,:tenant_id,:user_id,'ACTIVE',:now,:now)"
            ),
            {**ids, "now": now},
        )
        connection.execute(
            text(
                "INSERT INTO line_channel_bindings "
                "(binding_id,tenant_id,line_provider_id,line_channel_id,"
                "line_destination,status,created_at,updated_at) "
                "VALUES (:binding_id,:tenant_id,'provider-v1','channel-v1',"
                "'U00000000000000000000000000000001','PROVISIONING',:now,:now)"
            ),
            {**ids, "now": now},
        )
        connection.execute(
            text(
                "INSERT INTO line_account_link_sessions "
                "(link_session_id,tenant_id,binding_id,membership_id,user_id,"
                "nonce_digest,handoff_digest,status,expires_at,created_at,updated_at) "
                "VALUES (:link_session_id,:tenant_id,:binding_id,:membership_id,"
                ":user_id,:nonce,:handoff,'PENDING',:expires_at,:now,:now)"
            ),
            {
                **ids,
                "nonce": "a" * 64,
                "handoff": "b" * 64,
                "expires_at": now + timedelta(minutes=5),
                "now": now,
            },
        )
        before = connection.execute(
            text(
                "SELECT tenant_id,binding_id,membership_id,user_id,nonce_digest,"
                "handoff_digest,status,expires_at,created_at,updated_at "
                "FROM line_account_link_sessions "
                "WHERE link_session_id=:link_session_id"
            ),
            ids,
        ).mappings().one()

    command.upgrade(config, "0022_line_account_link_intents")
    with engine.begin() as connection:
        after = connection.execute(
            text(
                "SELECT tenant_id,binding_id,membership_id,user_id,nonce_digest,"
                "handoff_digest,status,expires_at,created_at,updated_at "
                "FROM line_account_link_sessions "
                "WHERE link_session_id=:link_session_id"
            ),
            ids,
        ).mappings().one()
        assert dict(after) == dict(before)
        connection.execute(
            text(
                "INSERT INTO line_account_link_intents "
                "(intent_id,tenant_id,binding_id,protocol_version,"
                "recovery_generation,handoff_digest,source_event_digest,"
                "subject_commitment,created_at,absolute_not_after,state,"
                "state_version,updated_at) "
                "VALUES (:intent_id,:tenant_id,:binding_id,'LINE_ACCOUNT_LINK_V2',"
                "1,:intent_handoff,:source_event,:subject,:now,:not_after,"
                "'PENDING_DELIVERY',1,:now)"
            ),
            {
                **ids,
                "intent_handoff": "c" * 64,
                "source_event": "d" * 64,
                "subject": "e" * 64,
                "now": now,
                "not_after": now + timedelta(seconds=7893),
            },
        )

    with pytest.raises(
        DBAPIError,
        match="cannot downgrade while line_account_link_intents contains rows",
    ):
        command.downgrade(config, "0021_nas_smb_source_scope")

    with engine.connect() as connection:
        assert connection.scalar(
            text("SELECT version_num FROM alembic_version")
        ) == "0022_line_account_link_intents"
        assert connection.scalar(
            text(
                "SELECT count(*) FROM line_account_link_intents "
                "WHERE intent_id=:intent_id"
            ),
            ids,
        ) == 1
        assert connection.scalar(
            text(
                "SELECT count(*) FROM line_account_link_sessions "
                "WHERE link_session_id=:link_session_id"
            ),
            ids,
        ) == 1

    with engine.begin() as connection:
        connection.execute(
            text("DELETE FROM line_account_link_intents WHERE intent_id=:intent_id"),
            ids,
        )
    command.downgrade(config, "0021_nas_smb_source_scope")

    inspector = inspect(engine)
    assert "line_account_link_intents" not in inspector.get_table_names()
    assert "uq_line_link_sessions_intent_relation" not in {
        constraint["name"]
        for constraint in inspector.get_unique_constraints(
            "line_account_link_sessions"
        )
    }
    assert "uq_events_tenant_event" not in {
        constraint["name"]
        for constraint in inspector.get_unique_constraints("events")
    }
    with engine.connect() as connection:
        assert connection.scalar(
            text(
                "SELECT count(*) FROM line_account_link_sessions "
                "WHERE link_session_id=:link_session_id"
            ),
            ids,
        ) == 1

    command.upgrade(config, "0022_line_account_link_intents")
    inspector = inspect(engine)
    assert "line_account_link_intents" in inspector.get_table_names()
    assert "uq_line_link_sessions_intent_relation" in {
        constraint["name"]
        for constraint in inspector.get_unique_constraints(
            "line_account_link_sessions"
        )
    }
    assert "uq_events_tenant_event" in {
        constraint["name"]
        for constraint in inspector.get_unique_constraints("events")
    }
    with engine.begin() as connection:
        connection.execute(
            text("DELETE FROM tenants WHERE tenant_id=:tenant_id"), ids
        )
    engine.dispose()


@DATABASE_TEST
def test_downgrade_lock_prevents_insert_between_empty_check_and_drop() -> None:
    engine = create_engine(database_url(), poolclass=NullPool)
    config = alembic_config()
    now = datetime(2026, 9, 15, tzinfo=timezone.utc)
    ids = {
        "tenant_id": uuid.uuid4(),
        "binding_id": uuid.uuid4(),
        "intent_id": uuid.uuid4(),
        "provider_id": f"provider-race-{uuid.uuid4()}",
        "channel_id": f"channel-race-{uuid.uuid4()}",
        "destination": f"U{uuid.uuid4().hex}",
    }
    command.upgrade(config, "0022_line_account_link_intents")
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO tenants "
                "(tenant_id,name,status,created_at,updated_at) "
                "VALUES (:tenant_id,'Downgrade race','ACTIVE',:now,:now)"
            ),
            {**ids, "now": now},
        )
        connection.execute(
            text(
                "INSERT INTO line_channel_bindings "
                "(binding_id,tenant_id,line_provider_id,line_channel_id,"
                "line_destination,status,created_at,updated_at) "
                "VALUES (:binding_id,:tenant_id,:provider_id,:channel_id,"
                ":destination,'PROVISIONING',:now,:now)"
            ),
            {**ids, "now": now},
        )
        connection.execute(
            text(
                """
                CREATE FUNCTION test_pause_line_intent_drop()
                RETURNS event_trigger
                LANGUAGE plpgsql
                AS $$
                BEGIN
                    IF TG_TAG = 'DROP TABLE' THEN
                        PERFORM pg_sleep(3);
                    END IF;
                END;
                $$
                """
            )
        )
        connection.execute(
            text(
                "CREATE EVENT TRIGGER test_pause_line_intent_drop "
                "ON ddl_command_start WHEN TAG IN ('DROP TABLE') "
                "EXECUTE FUNCTION test_pause_line_intent_drop()"
            )
        )

    def downgrade() -> None:
        command.downgrade(
            alembic_config(),
            "0021_nas_smb_source_scope",
        )

    def insert_intent() -> None:
        with engine.begin() as connection:
            connection.execute(text("SET LOCAL lock_timeout = '10s'"))
            connection.execute(
                text(
                    "INSERT INTO line_account_link_intents "
                    "(intent_id,tenant_id,binding_id,protocol_version,"
                    "recovery_generation,handoff_digest,source_event_digest,"
                    "subject_commitment,created_at,absolute_not_after,state,"
                    "state_version,updated_at) "
                    "VALUES (:intent_id,:tenant_id,:binding_id,"
                    "'LINE_ACCOUNT_LINK_V2',1,:handoff,:source_event,:subject,"
                    ":now,:not_after,'PENDING_DELIVERY',1,:now)"
                ),
                {
                    **ids,
                    "handoff": "6" * 64,
                    "source_event": "7" * 64,
                    "subject": "8" * 64,
                    "now": now,
                    "not_after": now + timedelta(seconds=60),
                },
            )

    insert_error: DBAPIError | None = None
    insert_finished_during_drop_pause = False
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            downgrade_future = executor.submit(downgrade)
            observed_drop_pause = False
            for _ in range(100):
                with engine.connect() as connection:
                    observed_drop_pause = bool(
                        connection.scalar(
                            text(
                                "SELECT EXISTS ("
                                "SELECT 1 FROM pg_stat_activity "
                                "WHERE datname=current_database() "
                                "AND pid <> pg_backend_pid() "
                                "AND wait_event='PgSleep')"
                            )
                        )
                    )
                if observed_drop_pause:
                    break
                if downgrade_future.done():
                    break
                time.sleep(0.05)
            assert observed_drop_pause

            insert_future = executor.submit(insert_intent)
            time.sleep(0.5)
            insert_finished_during_drop_pause = insert_future.done()
            downgrade_future.result(timeout=10)
            try:
                insert_future.result(timeout=10)
            except DBAPIError as exc:
                insert_error = exc
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DROP EVENT TRIGGER IF EXISTS test_pause_line_intent_drop")
            )
            connection.execute(
                text("DROP FUNCTION IF EXISTS test_pause_line_intent_drop()")
            )

    assert insert_finished_during_drop_pause is False
    assert insert_error is not None
    command.upgrade(config, "0022_line_account_link_intents")
    with engine.begin() as connection:
        connection.execute(
            text("DELETE FROM tenants WHERE tenant_id=:tenant_id"), ids
        )
    engine.dispose()


@DATABASE_TEST
def test_failed_upgrade_is_atomic_and_preserves_revision_and_v1_rows() -> None:
    engine = create_engine(database_url(), poolclass=NullPool)
    config = alembic_config()
    now = datetime(2026, 9, 15, tzinfo=timezone.utc)
    ids = {
        "tenant_id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "membership_id": uuid.uuid4(),
        "binding_id": uuid.uuid4(),
        "link_session_id": uuid.uuid4(),
    }

    command.downgrade(config, "0021_nas_smb_source_scope")
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO tenants "
                "(tenant_id,name,status,created_at,updated_at) "
                "VALUES (:tenant_id,'Atomic migration','ACTIVE',:now,:now)"
            ),
            {**ids, "now": now},
        )
        connection.execute(
            text(
                "INSERT INTO users "
                "(user_id,primary_display_name,status,created_at,updated_at) "
                "VALUES (:user_id,'Atomic user','ACTIVE',:now,:now)"
            ),
            {**ids, "now": now},
        )
        connection.execute(
            text(
                "INSERT INTO tenant_memberships "
                "(membership_id,tenant_id,user_id,membership_status,"
                "created_at,updated_at) "
                "VALUES (:membership_id,:tenant_id,:user_id,'ACTIVE',:now,:now)"
            ),
            {**ids, "now": now},
        )
        connection.execute(
            text(
                "INSERT INTO line_channel_bindings "
                "(binding_id,tenant_id,line_provider_id,line_channel_id,"
                "line_destination,status,created_at,updated_at) "
                "VALUES (:binding_id,:tenant_id,'provider-atomic','channel-atomic',"
                "'U00000000000000000000000000000002','PROVISIONING',:now,:now)"
            ),
            {**ids, "now": now},
        )
        connection.execute(
            text(
                "INSERT INTO line_account_link_sessions "
                "(link_session_id,tenant_id,binding_id,membership_id,user_id,"
                "nonce_digest,handoff_digest,status,expires_at,created_at,updated_at) "
                "VALUES (:link_session_id,:tenant_id,:binding_id,:membership_id,"
                ":user_id,:nonce,:handoff,'PENDING',:expires_at,:now,:now)"
            ),
            {
                **ids,
                "nonce": "1" * 64,
                "handoff": "2" * 64,
                "expires_at": now + timedelta(minutes=5),
                "now": now,
            },
        )
        connection.execute(
            text(
                """
                CREATE FUNCTION test_fail_line_intent_upgrade()
                RETURNS event_trigger
                LANGUAGE plpgsql
                AS $$
                BEGIN
                    RAISE EXCEPTION 'injected line intent upgrade failure';
                END;
                $$
                """
            )
        )
        connection.execute(
            text(
                "CREATE EVENT TRIGGER test_fail_line_intent_upgrade "
                "ON ddl_command_start WHEN TAG IN ('CREATE TABLE') "
                "EXECUTE FUNCTION test_fail_line_intent_upgrade()"
            )
        )

    try:
        with pytest.raises(
            DBAPIError,
            match="injected line intent upgrade failure",
        ):
            command.upgrade(config, "0022_line_account_link_intents")
    finally:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "DROP EVENT TRIGGER IF EXISTS "
                    "test_fail_line_intent_upgrade"
                )
            )
            connection.execute(
                text("DROP FUNCTION IF EXISTS test_fail_line_intent_upgrade()")
            )

    inspector = inspect(engine)
    assert "line_account_link_intents" not in inspector.get_table_names()
    assert "uq_line_link_sessions_intent_relation" not in {
        constraint["name"]
        for constraint in inspector.get_unique_constraints(
            "line_account_link_sessions"
        )
    }
    assert "uq_events_tenant_event" not in {
        constraint["name"]
        for constraint in inspector.get_unique_constraints("events")
    }
    with engine.connect() as connection:
        assert connection.scalar(
            text("SELECT version_num FROM alembic_version")
        ) == "0021_nas_smb_source_scope"
        assert connection.scalar(
            text(
                "SELECT count(*) FROM line_account_link_sessions "
                "WHERE link_session_id=:link_session_id"
            ),
            ids,
        ) == 1

    command.upgrade(config, "0022_line_account_link_intents")
    with engine.begin() as connection:
        connection.execute(
            text("DELETE FROM tenants WHERE tenant_id=:tenant_id"), ids
        )
    engine.dispose()
