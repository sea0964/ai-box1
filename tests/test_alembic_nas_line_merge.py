"""Plan-Item: DEMO-LINE — integrate existing NAS schema without rewriting history."""

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[1]
VERSIONS = ROOT / "gateway/alembic/versions"
MERGE = "0025_merge_nas_line_v3"
PARENTS = {"0024_nas_source_acl_policy", "0024_line_direct_link_v3_schema"}


def test_integrated_alembic_has_exact_single_merge_head() -> None:
    config = Config()
    config.set_main_option("script_location", str(ROOT / "gateway/alembic"))
    scripts = ScriptDirectory.from_config(config)
    heads = scripts.get_heads()
    assert len(heads) == 1
    # Later linear revisions may follow the merge; it must remain an ancestor of the single head.
    ancestry = {rev.revision for rev in scripts.walk_revisions("base", heads[0])}
    assert MERGE in ancestry
    assert set(scripts.get_revision(MERGE).down_revision) == PARENTS
    for parent in PARENTS:
        assert scripts.get_revision(parent).down_revision == "0023_line_cross_identity_rebind"


def test_merge_marker_has_no_ddl_or_data_mutation() -> None:
    path = VERSIONS / f"{MERGE}.py"
    assert path.exists(), "Missing integration merge revision"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for name in ("upgrade", "downgrade"):
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
        assert len(function.body) == 1
        assert isinstance(function.body[0], ast.Pass)


def test_real_postgres_merge_head_retains_both_branch_constraints() -> None:
    if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
        pytest.skip("requires explicit isolated migrated PostgreSQL")
    engine = create_engine(URL.create(
        "postgresql+psycopg", username=os.getenv("POSTGRES_USER", "aibox"),
        password=os.environ["POSTGRES_PASSWORD"], host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]), database=os.getenv("POSTGRES_DB", "aibox"),
    ))
    try:
        with engine.connect() as connection:
            versions = connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
            assert len(versions) == 1
            config = Config()
            config.set_main_option("script_location", str(ROOT / "gateway/alembic"))
            scripts = ScriptDirectory.from_config(config)
            assert MERGE in {rev.revision for rev in scripts.walk_revisions("base", versions[0])}
            constraints = set(connection.execute(text("SELECT conname FROM pg_constraint")).scalars())
            assert {
                "ck_source_policy_status", "ck_source_policy_subject_shape",
                "ck_source_policy_provenance_kind", "uq_documents_source_identity",
                "ck_line_link_intents_state", "ck_line_link_intents_state_shape",
            } <= constraints
            state = connection.execute(text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname='ck_line_link_intents_state'"
            )).scalar_one()
            assert "PENDING_DIRECT" in state and "DIRECT_CONSUMED" in state
    finally:
        engine.dispose()


def _authority_fingerprint(connection, columns=None):
    """Compare canonical row hashes; never export rows or private values."""
    if columns is None:
        columns = {}
        for table, column in connection.execute(text(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name <> 'alembic_version' "
            "ORDER BY table_name, ordinal_position"
        )):
            columns.setdefault(table, []).append(column)
    quote = connection.dialect.identifier_preparer.quote
    fingerprints = {}
    for table, names in columns.items():
        projection = ','.join(quote(name) for name in names)
        fingerprints[table] = tuple(connection.execute(text(
            "SELECT count(*), md5(coalesce(string_agg(row_hash, '' ORDER BY row_hash), '')) "
            f"FROM (SELECT md5(to_jsonb(r)::text) AS row_hash FROM "
            f"(SELECT {projection} FROM {quote(table)}) r) hashed"
        )).one())
    return columns, fingerprints


def _seed_line_upgrade_history(engine):
    from datetime import timedelta
    from app.models import IdentityLink, LineAccountLinkSession, User
    from test_line_account_link_intent_service import (
        NOW, HANDOFF, LINE_USER, SOURCE_EVENT, SUBJECT, MutableClock,
        RequestLocalLineSubject, _create, _seed_authority, _service,
    )
    clock = MutableClock()
    service = _service(clock)
    with Session(engine) as db:
        tenant, user, member, binding = _seed_authority(db)
        historical = _create(service, db, tenant, binding)
        service.cancel(db, tenant_id=tenant.tenant_id, binding_id=binding.binding_id,
                       intent_id=historical.intent_id, handoff_digest=HANDOFF)
        db.add(LineAccountLinkSession(
            tenant_id=tenant.tenant_id, binding_id=binding.binding_id,
            user_id=user.user_id, membership_id=member.membership_id,
            nonce_digest='f' * 64, handoff_digest='e' * 64,
            status='EXPIRED', created_at=NOW, expires_at=NOW + timedelta(minutes=10),
            completed_at=NOW + timedelta(minutes=11),
        ))
        historical_user = User(primary_display_name='Historical revoked user', status='ACTIVE')
        db.add(historical_user)
        db.flush()
        db.add(IdentityLink(
            user_id=historical_user.user_id, provider='LINE', issuer=f'line:provider:{binding.line_provider_id}',
            provider_subject='U' + 'b' * 32, status='REVOKED', revoked_at=NOW,
        ))
        db.commit()
        created = service.create_pending_delivery(
            db, tenant_id=tenant.tenant_id, binding_id=binding.binding_id,
            protocol_version='LINE_DIRECT_LINK_V3', recovery_generation=3,
            handoff_digest='d' * 64, source_event_digest='c' * 64,
            subject_commitment=SUBJECT,
        ).snapshot
        clock.value = NOW + timedelta(seconds=1)
        service.commit_cta_dispatch(db, tenant_id=tenant.tenant_id,
                                   binding_id=binding.binding_id, intent_id=created.intent_id,
                                   deterministic_no_side_effect=False)
        clock.value = NOW + timedelta(seconds=2)
        service.activate_direct_window(db, tenant_id=tenant.tenant_id,
                                       binding_id=binding.binding_id, handoff_digest='d' * 64,
                                       trusted_current_generation=3)
        service.complete_direct(
            db, tenant_id=tenant.tenant_id, binding_id=binding.binding_id,
            intent_id=created.intent_id, handoff_digest='d' * 64, trusted_current_generation=3,
            issuer=f'line:provider:{binding.line_provider_id}',
            line_subject=RequestLocalLineSubject(LINE_USER), target_user_id=user.user_id,
            target_membership_id=member.membership_id, trace_id='isolated-merge-history',
        )


@pytest.mark.parametrize('branch', ['nas', 'line'])
def test_populated_branch_upgrade_preserves_all_existing_product_rows(branch):
    variable = f'AI_BOX_MERGE_UPGRADE_{branch.upper()}_DB'
    database = os.getenv(variable)
    if os.getenv('RUN_DATABASE_INTEGRATION') != '1' or not database:
        pytest.skip('requires explicitly prepared disposable branch database')
    assert database.startswith('aibox_merge_'), 'refuse non-test database'
    assert os.environ['POSTGRES_HOST'] == '127.0.0.1', 'isolated local database only'
    engine = create_engine(URL.create(
        'postgresql+psycopg', username='aibox', password=os.environ['POSTGRES_PASSWORD'],
        host='127.0.0.1', port=int(os.environ['POSTGRES_PORT']), database=database,
    ))
    try:
        with engine.connect() as connection:
            expected = '0024_nas_source_acl_policy' if branch == 'nas' else '0024_line_direct_link_v3_schema'
            assert connection.execute(text('SELECT version_num FROM alembic_version')).scalar_one() == expected
        if branch == 'line':
            _seed_line_upgrade_history(engine)
        with engine.connect() as connection:
            columns, before = _authority_fingerprint(connection)
            required = ('knowledge_source_acl_policies', 'knowledge_source_acl_policy_subjects',
                        'knowledge_source_acl_grant_provenance', 'message_citations') if branch == 'nas' else (
                            'line_account_link_intents', 'line_account_link_sessions', 'identity_links', 'events')
            for table in required:
                assert before[table][0] > 0, f'empty acceptance fixture: {table}'
        environment = dict(os.environ, POSTGRES_DB=database)
        result = subprocess.run([sys.executable, '-m', 'alembic', 'upgrade', 'head'],
                                cwd=ROOT / 'gateway', env=environment, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        config = Config()
        config.set_main_option("script_location", str(ROOT / "gateway/alembic"))
        current_head = ScriptDirectory.from_config(config).get_current_head()
        with engine.connect() as connection:
            assert connection.execute(text('SELECT version_num FROM alembic_version')).scalars().all() == [current_head]
            _, after = _authority_fingerprint(connection, columns)
            assert before == after, 'existing Product row fingerprints changed'
            if branch == 'line':
                for table in ('knowledge_source_acl_policies', 'knowledge_source_acl_policy_subjects',
                              'knowledge_source_acl_grant_provenance'):
                    assert connection.execute(text(f'SELECT count(*) FROM {table}')).scalar_one() == 0
            else:
                assert connection.execute(text(
                    'SELECT count(*) FROM line_account_link_intents WHERE direct_consumed_at IS NOT NULL'
                )).scalar_one() == 0
    finally:
        engine.dispose()
