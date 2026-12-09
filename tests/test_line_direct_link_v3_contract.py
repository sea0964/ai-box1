from pathlib import Path
import os
import pytest
from sqlalchemy import CheckConstraint, Index, create_engine, text
from sqlalchemy.engine import URL
from app.models import LineAccountLinkIntent
ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / 'gateway' / 'alembic' / 'versions' / '0024_line_direct_link_v3_schema.py'

def test_v3_pending_shares_the_subject_unique_index_with_v2() -> None:
    index = next((index for index in LineAccountLinkIntent.__table__.indexes if isinstance(index, Index) and index.name == 'uq_line_link_intents_one_live_subject'))
    predicate = str(index.dialect_options['postgresql']['where'])
    assert "'PENDING_DIRECT'" in predicate
    assert "'PENDING_HUMAN'" in predicate

def test_real_postgres_declares_direct_pending_and_sessionless_completion() -> None:
    if os.getenv('RUN_DATABASE_INTEGRATION') != '1':
        pytest.skip('requires an isolated migrated PostgreSQL test database')
    engine = create_engine(URL.create('postgresql+psycopg', username=os.getenv('POSTGRES_USER', 'aibox'), password=os.getenv('POSTGRES_PASSWORD', 'test-only'), host=os.getenv('POSTGRES_HOST', 'localhost'), port=int(os.getenv('POSTGRES_PORT', '5432')), database=os.getenv('POSTGRES_DB', 'aibox')))
    try:
        with engine.connect() as connection:
            checks = dict(connection.execute(text("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = 'line_account_link_intents'::regclass AND conname IN ('ck_line_link_intents_state', 'ck_line_link_intents_state_shape')")).all())
        assert 'PENDING_DIRECT' in checks['ck_line_link_intents_state']
        assert 'DIRECT_CONSUMED' in checks['ck_line_link_intents_state']
        assert 'DIRECT_CONSUMED' in checks['ck_line_link_intents_state_shape']
    finally:
        engine.dispose()

def test_v3_direct_completion_has_durable_product_and_notification_receipts() -> None:
    columns = LineAccountLinkIntent.__table__.columns
    assert 'identity_link_id' in columns
    assert 'direct_consumed_at' in columns
    assert 'notification_state' in columns
    check = next((constraint for constraint in LineAccountLinkIntent.__table__.constraints if isinstance(constraint, CheckConstraint) and constraint.name == 'ck_line_link_intents_direct_completion'))
    expression = str(check.sqltext)
    for required in ('DIRECT_CONSUMED', 'identity_link_id IS NOT NULL', 'audit_event_id IS NOT NULL', 'direct_consumed_at IS NOT NULL', 'notification_state IS NOT NULL', 'link_session_id IS NULL', 'provider_result_accepted_at IS NULL'):
        assert required in expression

def test_v3_downgrade_locks_intents_before_checking_for_rows() -> None:
    downgrade = MIGRATION.read_text(encoding='utf-8').split('def downgrade() -> None:', 1)[1]
    lock = 'LOCK TABLE line_account_link_intents IN ACCESS EXCLUSIVE MODE'
    check = 'IF EXISTS ('
    assert lock in downgrade
    assert downgrade.index(lock) < downgrade.index(check)
