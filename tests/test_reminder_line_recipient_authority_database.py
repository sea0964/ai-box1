from __future__ import annotations

import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from threading import Event as ThreadEvent
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from app.line_account_link_service import (
    LineAccountLinkError,
    LineAccountLinkErrorCode,
    LineAccountLinkService,
    canonical_line_issuer,
)
from app.models import (
    Event,
    IdentityLink,
    LineChannelBinding,
    Tenant,
    TenantMembership,
    User,
    secret_records,
)

NOW = datetime(2026, 10, 4, 9, 0, tzinfo=timezone.utc)


def _isolated_url() -> str:
    if os.environ.get("RUN_DATABASE_INTEGRATION") != "1":
        pytest.skip("requires explicit isolated PostgreSQL integration")
    raw = os.environ.get("REMINDER_TEST_DATABASE_URL")
    if not raw:
        pytest.skip("requires REMINDER_TEST_DATABASE_URL for its dedicated database; no default database")
    url = make_url(raw)
    if (
        url.drivername != "postgresql+psycopg"
        or url.host != "127.0.0.1"
        or url.port != 32817
        or url.username != "aibox_reminder242_test"
        or url.database != "aibox_reminder242_test"
        or url.query
    ):
        pytest.fail("242 integration requires a local, dedicated test database")
    return raw


class TestIsolatedUrlGuard:
    @pytest.fixture(autouse=True)
    def clean_database(self) -> None:
        """Override the module database fixture for parser-only guard tests."""

    @pytest.mark.parametrize(
        "option",
        [
            "host=other-host",
            "hostaddr=192.0.2.10",
            "port=5432",
            "dbname=other_database",
            "user=other_user",
        ],
    )
    def test_driver_query_override_is_rejected_before_connection(
        self, monkeypatch: pytest.MonkeyPatch, option: str
    ) -> None:
        monkeypatch.setenv("RUN_DATABASE_INTEGRATION", "1")
        monkeypatch.setenv(
            "REMINDER_TEST_DATABASE_URL",
            "postgresql+psycopg://aibox_reminder242_test:fixture-only@"
            "127.0.0.1:32817/aibox_reminder242_test?" + option,
        )
        with pytest.raises(pytest.fail.Exception):
            _isolated_url()

    def test_exact_local_database_url_without_query_is_accepted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        raw = (
            "postgresql+psycopg://aibox_reminder242_test:fixture-only@"
            "127.0.0.1:32817/aibox_reminder242_test"
        )
        monkeypatch.setenv("RUN_DATABASE_INTEGRATION", "1")
        monkeypatch.setenv("REMINDER_TEST_DATABASE_URL", raw)
        assert _isolated_url() == raw


@pytest.fixture(scope="session")
def factory() -> sessionmaker[Session]:
    engine = create_engine(_isolated_url(), pool_pre_ping=True)
    try:
        yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def clean_database(factory: sessionmaker[Session]) -> None:
    with factory().bind.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))


@pytest.fixture
def db(factory: sessionmaker[Session]) -> Session:
    with factory() as session:
        yield session


def _secret(db: Session, tenant_id: uuid.UUID, kind: str) -> uuid.UUID:
    secret_id = uuid.uuid4()
    db.execute(
        secret_records.insert().values(
            secret_id=secret_id,
            tenant_id=tenant_id,
            secret_type=kind,
            status="ACTIVE",
            key_version="v1",
            ciphertext=b"secret-ciphertext-never-read",
            data_nonce=b"secret-nonce-never-read",
            wrapped_dek=b"secret-wrapped-dek-never-read",
            wrap_nonce=b"secret-wrap-nonce-never-read",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    return secret_id


def _root_event(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    membership_id: uuid.UUID,
    binding_id: uuid.UUID,
    link_id: uuid.UUID,
) -> Event:
    event = Event(
        event_type="identity.linked",
        schema_version="1",
        occurred_at=NOW,
        tenant_id=tenant_id,
        actor_type="USER",
        actor_id=user_id,
        source="gateway.line_account_link",
        resource_type="identity_link",
        resource_id=str(link_id),
        payload={
            "result": "LINKED",
            "membership_id": str(membership_id),
            "binding_id": str(binding_id),
        },
    )
    db.add(event)
    db.flush()
    return event


def _seed(db: Session, *, suffix: int = 1) -> SimpleNamespace:
    tenant = Tenant(name=f"Tenant {suffix}", status="ACTIVE")
    user = User(primary_display_name=f"User {suffix}", status="ACTIVE")
    db.add_all([tenant, user])
    db.flush()
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        membership_status="ACTIVE",
    )
    db.add(membership)
    db.flush()
    provider = f"provider-{suffix}"
    token_ref = _secret(db, tenant.tenant_id, "LINE_CHANNEL_ACCESS_TOKEN")
    binding = LineChannelBinding(
        tenant_id=tenant.tenant_id,
        line_provider_id=provider,
        line_channel_id=f"channel-{suffix}",
        line_destination=f"U{suffix:032x}",
        channel_secret_ref=_secret(db, tenant.tenant_id, "LINE_CHANNEL_SECRET"),
        channel_access_token_ref=token_ref,
        status="ACTIVE",
        last_validated_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )
    subject = f"U{suffix + 100:032x}"
    link = IdentityLink(
        user_id=user.user_id,
        provider="LINE",
        issuer=canonical_line_issuer(provider),
        provider_subject=subject,
        provider_tenant_or_org_id=provider,
        status="ACTIVE",
        linked_at=NOW,
    )
    db.add_all([binding, link])
    db.flush()
    root = _root_event(
        db,
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        membership_id=membership.membership_id,
        binding_id=binding.binding_id,
        link_id=link.identity_link_id,
    )
    db.commit()
    return SimpleNamespace(
        tenant=tenant,
        user=user,
        membership=membership,
        binding=binding,
        link=link,
        root=root,
        token_ref=token_ref,
        subject=subject,
    )


def _resolve(db: Session, owner: SimpleNamespace):
    return LineAccountLinkService().resolve_reminder_line_recipient(
        db,
        tenant_id=owner.tenant.tenant_id,
        owner_user_id=owner.user.user_id,
        owner_membership_id=owner.membership.membership_id,
    )


def _denied(db: Session, owner: SimpleNamespace) -> None:
    with pytest.raises(LineAccountLinkError) as caught:
        _resolve(db, owner)
    assert caught.value.code in {
        LineAccountLinkErrorCode.AUTHORITY_CONFLICT,
        LineAccountLinkErrorCode.INACTIVE_CONTEXT,
    }


def test_unique_active_link_returns_frozen_non_secret_authority(db: Session) -> None:
    owner = _seed(db)
    snapshot = _resolve(db, owner)
    assert snapshot.tenant_id == owner.tenant.tenant_id
    assert snapshot.owner_user_id == owner.user.user_id
    assert snapshot.owner_membership_id == owner.membership.membership_id
    assert snapshot.identity_link_id == owner.link.identity_link_id
    assert snapshot.lifecycle_event_id == owner.root.event_id
    assert snapshot.line_subject == owner.subject
    assert snapshot.issuer == owner.link.issuer
    assert snapshot.line_provider_id == owner.binding.line_provider_id
    assert snapshot.binding_id == owner.binding.binding_id
    assert snapshot.line_channel_id == owner.binding.line_channel_id
    assert snapshot.credential_ref == owner.token_ref
    assert snapshot.credential_updated_at == NOW
    assert snapshot.line_subject != owner.binding.line_destination
    with pytest.raises(FrozenInstanceError):
        snapshot.identity_link_id = uuid.uuid4()


def test_resolver_preserves_caller_transaction_and_never_writes_lifecycle(db: Session) -> None:
    owner = _seed(db)
    initial_count = db.scalar(select(func.count()).select_from(Event))
    db.rollback()
    with db.begin():
        with (
            patch.object(db, "begin", side_effect=AssertionError("begin")),
            patch.object(db, "commit", side_effect=AssertionError("commit")),
            patch.object(db, "rollback", side_effect=AssertionError("rollback")),
            patch.object(db, "close", side_effect=AssertionError("close")),
        ):
            assert _resolve(db, owner).identity_link_id == owner.link.identity_link_id
        assert db.in_transaction()
        assert db.scalar(select(func.count()).select_from(Event)) == initial_count
        assert not db.new and not db.dirty and not db.deleted


def test_resolver_does_not_autoflush_unrelated_caller_writes(db: Session) -> None:
    owner = _seed(db)
    pending = Event(
        event_type="caller.pending",
        tenant_id=owner.tenant.tenant_id,
        source="caller",
    )
    db.add(pending)
    db.autoflush = True
    assert _resolve(db, owner).identity_link_id == owner.link.identity_link_id
    assert pending in db.new
    with db.no_autoflush:
        assert db.scalar(select(func.count()).select_from(Event)) == 1


def test_pending_membership_disable_is_denied_without_losing_caller_change(
    db: Session,
) -> None:
    owner = _seed(db)
    owner.membership.membership_status = "DISABLED"
    error = None
    try:
        _resolve(db, owner)
    except LineAccountLinkError as caught:
        error = caught
    assert db.in_transaction()
    assert owner.membership.membership_status == "DISABLED"
    assert owner.membership in db.dirty
    assert error is not None


def test_pending_link_unlink_is_denied_without_losing_caller_change(
    db: Session,
) -> None:
    owner = _seed(db)
    owner.link.status = "REVOKED"
    owner.link.revoked_at = NOW + timedelta(seconds=1)
    error = None
    try:
        _resolve(db, owner)
    except LineAccountLinkError as caught:
        error = caught
    assert db.in_transaction()
    assert owner.link.status == "REVOKED"
    assert owner.link in db.dirty
    assert error is not None


def test_pending_deleted_link_is_denied_without_discarding_delete(
    db: Session,
) -> None:
    owner = _seed(db)
    db.delete(owner.link)
    _denied(db, owner)
    assert db.in_transaction()
    assert owner.link in db.deleted


def test_pending_second_active_link_is_ambiguous_without_flushing(
    db: Session,
) -> None:
    owner = _seed(db)
    second = IdentityLink(
        user_id=owner.user.user_id,
        provider="LINE",
        issuer=owner.link.issuer,
        provider_subject=f"U{998:032x}",
        provider_tenant_or_org_id=owner.binding.line_provider_id,
        status="ACTIVE",
        linked_at=NOW,
    )
    db.add(second)
    _denied(db, owner)
    assert db.in_transaction()
    assert second in db.new


@pytest.mark.parametrize("entity", ["tenant", "user", "binding"])
def test_pending_related_status_change_is_denied_without_losing_change(
    db: Session, entity: str
) -> None:
    owner = _seed(db)
    row = getattr(owner, entity)
    field = "status"
    replacement = "RETIRED" if entity == "binding" else "DISABLED"
    setattr(row, field, replacement)
    error = None
    try:
        _resolve(db, owner)
    except LineAccountLinkError as caught:
        error = caught
    assert db.in_transaction()
    assert getattr(row, field) == replacement
    assert row in db.dirty
    assert error is not None


@pytest.mark.parametrize("entity,field", [
    ("membership", "user_id"),
    ("link", "user_id"),
    ("binding", "tenant_id"),
])
def test_pending_related_key_move_away_is_denied_by_original_identity(
    db: Session, entity: str, field: str
) -> None:
    owner = _seed(db)
    row = getattr(owner, entity)
    replacement = uuid.uuid4()
    setattr(row, field, replacement)
    _denied(db, owner)
    assert db.in_transaction()
    assert getattr(row, field) == replacement
    assert row in db.dirty


@pytest.mark.parametrize("entity", ["membership", "link", "binding"])
def test_pending_related_delete_is_denied_without_discarding_delete(
    db: Session, entity: str
) -> None:
    owner = _seed(db)
    row = getattr(owner, entity)
    db.delete(row)
    _denied(db, owner)
    assert db.in_transaction()
    assert row in db.deleted


def test_other_tenant_pending_authority_change_does_not_block_owner(
    db: Session,
) -> None:
    owner = _seed(db, suffix=1)
    other = _seed(db, suffix=2)
    other.membership.membership_status = "DISABLED"
    assert _resolve(db, owner).identity_link_id == owner.link.identity_link_id
    assert other.membership.membership_status == "DISABLED"
    assert other.membership in db.dirty


def test_pending_same_link_revoke_event_is_denied_without_flushing(
    db: Session,
) -> None:
    owner = _seed(db)
    pending = Event(
        event_type="identity.link_revoked",
        schema_version="2",
        occurred_at=NOW + timedelta(seconds=1),
        tenant_id=owner.tenant.tenant_id,
        actor_type="USER",
        actor_id=owner.user.user_id,
        source="gateway.line_account_link",
        resource_type="identity_link",
        resource_id=str(owner.link.identity_link_id),
        payload={
            "result": "REVOKED",
            "membership_id": str(owner.membership.membership_id),
            "binding_id": str(owner.binding.binding_id),
            "prior_authority_event_id": str(owner.root.event_id),
        },
    )
    db.add(pending)
    _denied(db, owner)
    assert db.in_transaction()
    assert pending in db.new


@pytest.mark.parametrize("field,replacement", [
    ("source", "other.source"),
    ("resource_type", "other_resource"),
    ("resource_id", "other-link"),
    ("event_type", "other.event"),
])
def test_pending_lifecycle_event_key_move_away_is_denied_by_original_identity(
    db: Session, field: str, replacement: str
) -> None:
    owner = _seed(db)
    setattr(owner.root, field, replacement)
    _denied(db, owner)
    assert db.in_transaction()
    assert getattr(owner.root, field) == replacement
    assert owner.root in db.dirty


def test_pending_lifecycle_event_delete_is_denied_without_discarding_delete(
    db: Session,
) -> None:
    owner = _seed(db)
    db.delete(owner.root)
    _denied(db, owner)
    assert db.in_transaction()
    assert owner.root in db.deleted


def test_cross_tenant_owner_is_denied(db: Session) -> None:
    owner = _seed(db, suffix=1)
    other = _seed(db, suffix=2)
    wrong_scope = SimpleNamespace(
        tenant=other.tenant, user=owner.user, membership=owner.membership
    )
    _denied(db, wrong_scope)


def test_inactive_membership_is_denied(db: Session) -> None:
    owner = _seed(db)
    owner.membership.membership_status = "DISABLED"
    db.commit()
    _denied(db, owner)


def test_zero_active_links_is_denied(db: Session) -> None:
    owner = _seed(db)
    owner.link.status = "REVOKED"
    owner.link.revoked_at = NOW + timedelta(seconds=1)
    db.commit()
    _denied(db, owner)


def test_two_active_links_for_one_owner_are_ambiguous(db: Session) -> None:
    owner = _seed(db)
    second = IdentityLink(
        user_id=owner.user.user_id,
        provider="LINE",
        issuer=owner.link.issuer,
        provider_subject=f"U{999:032x}",
        provider_tenant_or_org_id=owner.binding.line_provider_id,
        status="ACTIVE",
        linked_at=NOW,
    )
    db.add(second)
    db.flush()
    _root_event(
        db,
        tenant_id=owner.tenant.tenant_id,
        user_id=owner.user.user_id,
        membership_id=owner.membership.membership_id,
        binding_id=owner.binding.binding_id,
        link_id=second.identity_link_id,
    )
    db.commit()
    _denied(db, owner)


def test_stale_lifecycle_event_is_denied(db: Session) -> None:
    owner = _seed(db)
    db.add(
        Event(
            event_type="identity.link_revoked",
            schema_version="2",
            occurred_at=NOW + timedelta(seconds=1),
            tenant_id=owner.tenant.tenant_id,
            actor_type="USER",
            actor_id=owner.user.user_id,
            source="gateway.line_account_link",
            resource_type="identity_link",
            resource_id=str(owner.link.identity_link_id),
            payload={
                "result": "REVOKED",
                "membership_id": str(owner.membership.membership_id),
                "binding_id": str(owner.binding.binding_id),
                "prior_authority_event_id": str(owner.root.event_id),
            },
        )
    )
    db.commit()
    _denied(db, owner)


def test_same_owner_subject_rebind_changes_lifecycle_snapshot(db: Session) -> None:
    owner = _seed(db)
    first = _resolve(db, owner)
    db.rollback()
    revoked = Event(
        event_type="identity.link_revoked",
        schema_version="2",
        occurred_at=NOW + timedelta(seconds=1),
        tenant_id=owner.tenant.tenant_id,
        actor_type="USER",
        actor_id=owner.user.user_id,
        source="gateway.line_account_link",
        resource_type="identity_link",
        resource_id=str(owner.link.identity_link_id),
        payload={
            "result": "REVOKED",
            "membership_id": str(owner.membership.membership_id),
            "binding_id": str(owner.binding.binding_id),
            "prior_authority_event_id": str(owner.root.event_id),
        },
    )
    db.add(revoked)
    db.flush()
    db.add(
        Event(
            event_type="identity.link_rebound",
            schema_version="1",
            occurred_at=NOW + timedelta(seconds=2),
            tenant_id=owner.tenant.tenant_id,
            actor_type="USER",
            actor_id=owner.user.user_id,
            source="gateway.line_account_link",
            resource_type="identity_link",
            resource_id=str(owner.link.identity_link_id),
            payload={
                "result": "REBOUND",
                "membership_id": str(owner.membership.membership_id),
                "binding_id": str(owner.binding.binding_id),
                "prior_authority_event_id": str(revoked.event_id),
            },
        )
    )
    db.commit()
    second = _resolve(db, owner)
    assert first != second
    assert first.line_subject == second.line_subject
    assert first.owner_user_id == second.owner_user_id
    assert first.lifecycle_event_id != second.lifecycle_event_id


@pytest.mark.parametrize("drift", ["issuer", "provider"])
def test_wrong_issuer_or_provider_is_denied(db: Session, drift: str) -> None:
    owner = _seed(db)
    if drift == "issuer":
        owner.link.issuer = canonical_line_issuer("wrong-provider")
    else:
        owner.link.provider_tenant_or_org_id = "wrong-provider"
    db.commit()
    _denied(db, owner)


def test_malformed_line_subject_is_denied(db: Session) -> None:
    owner = _seed(db)
    owner.link.provider_subject = "not-a-line-user"
    db.commit()
    _denied(db, owner)


@pytest.mark.parametrize("drift", ["wrong", "inactive"])
def test_wrong_or_inactive_binding_is_denied(db: Session, drift: str) -> None:
    owner = _seed(db)
    if drift == "wrong":
        owner.root.payload = {
            **owner.root.payload,
            "binding_id": str(uuid.uuid4()),
        }
    else:
        owner.binding.status = "RETIRED"
    db.commit()
    _denied(db, owner)


def test_credential_reference_or_type_mismatch_is_denied(db: Session) -> None:
    owner = _seed(db)
    owner.binding.channel_access_token_ref = owner.binding.channel_secret_ref
    owner.binding.channel_secret_ref = owner.token_ref
    db.commit()
    _denied(db, owner)


def test_credential_metadata_update_changes_snapshot(db: Session) -> None:
    owner = _seed(db)
    first = _resolve(db, owner)
    db.rollback()
    db.execute(
        update(secret_records)
        .where(secret_records.c.secret_id == owner.token_ref)
        .values(updated_at=NOW + timedelta(microseconds=1))
    )
    db.commit()
    second = _resolve(db, owner)
    assert second.credential_updated_at != first.credential_updated_at
    assert second != first


@pytest.mark.parametrize("drift", ["status", "type"])
def test_inactive_or_wrong_type_token_metadata_is_denied(
    db: Session, drift: str
) -> None:
    owner = _seed(db)
    values = {"status": "RETIRED"} if drift == "status" else {"secret_type": "LINE_CHANNEL_SECRET"}
    db.execute(
        update(secret_records)
        .where(secret_records.c.secret_id == owner.token_ref)
        .values(**values)
    )
    db.commit()
    _denied(db, owner)


def test_same_timestamp_secret_replacement_is_not_a_strict_generation(db: Session) -> None:
    owner = _seed(db)
    before = _resolve(db, owner)
    db.rollback()
    db.execute(
        update(secret_records)
        .where(secret_records.c.secret_id == owner.token_ref)
        .values(ciphertext=b"replacement-with-same-timestamp")
    )
    db.commit()
    after = _resolve(db, owner)
    assert after == before  # Known metadata precision limit, not token equality.


def test_snapshot_repr_hides_subject_and_secret_material(db: Session) -> None:
    owner = _seed(db)
    snapshot = _resolve(db, owner)
    rendered = repr(snapshot)
    assert owner.subject not in rendered
    assert owner.binding.line_destination not in rendered
    for secret in ("secret-ciphertext", "secret-nonce", "secret-wrapped-dek"):
        assert secret not in rendered
    assert not hasattr(snapshot, "channel_access_token")
    assert not hasattr(snapshot, "authorization")
    assert not hasattr(snapshot, "line_destination")


def test_cached_binding_cannot_authorize_retired_database_row(
    db: Session, factory: sessionmaker[Session]
) -> None:
    owner = _seed(db)
    assert _resolve(db, owner).binding_id == owner.binding.binding_id
    db.commit()  # Keep ORM identities cached across the next transaction.
    with factory.begin() as other:
        other.execute(
            update(LineChannelBinding)
            .where(LineChannelBinding.binding_id == owner.binding.binding_id)
            .values(status="RETIRED")
        )
    _denied(db, owner)


def test_resolver_and_revoke_complete_in_existing_lifecycle_lock_order(
    db: Session, factory: sessionmaker[Session]
) -> None:
    owner = _seed(db)
    entered = ThreadEvent()
    context = SimpleNamespace(
        tenant=owner.tenant,
        user=owner.user,
        membership=owner.membership,
    )

    def revoke() -> bool:
        with factory() as other:
            entered.set()
            return LineAccountLinkService().revoke_self_line_link(
                other, context=context
            )

    db.rollback()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.begin():
            first = _resolve(db, owner)
            future = pool.submit(revoke)
            assert entered.wait(timeout=2)
            time.sleep(0.1)
            assert not future.done()
        assert future.result(timeout=5) is True
    assert first.lifecycle_event_id == owner.root.event_id
    _denied(db, owner)
