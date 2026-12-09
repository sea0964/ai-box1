from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")

from app.models import (
    Event,
    IdentityLink,
    LineAccountLinkIntent,
    LineAccountLinkSession,
    LineChannelBinding,
    Tenant,
    TenantMembership,
    User,
    secret_records,
)


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)
NOW = datetime(2026, 8, 31, tzinfo=timezone.utc)
_AUTO_HANDOFF = object()


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))


def seed_identity(session: Session) -> dict[str, object]:
    tenant_a = Tenant(name="Tenant A", status="ACTIVE")
    tenant_b = Tenant(name="Tenant B", status="ACTIVE")
    user_a = User(primary_display_name="User A", status="ACTIVE")
    user_a2 = User(primary_display_name="User A2", status="ACTIVE")
    user_b = User(primary_display_name="User B", status="ACTIVE")
    session.add_all([tenant_a, tenant_b, user_a, user_a2, user_b])
    session.flush()
    membership_a = TenantMembership(
        tenant_id=tenant_a.tenant_id,
        user_id=user_a.user_id,
        membership_status="ACTIVE",
    )
    membership_a2 = TenantMembership(
        tenant_id=tenant_a.tenant_id,
        user_id=user_a2.user_id,
        membership_status="ACTIVE",
    )
    membership_b = TenantMembership(
        tenant_id=tenant_b.tenant_id,
        user_id=user_b.user_id,
        membership_status="ACTIVE",
    )
    session.add_all([membership_a, membership_a2, membership_b])
    session.flush()
    return {
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "user_a": user_a,
        "user_a2": user_a2,
        "user_b": user_b,
        "membership_a": membership_a,
        "membership_a2": membership_a2,
        "membership_b": membership_b,
    }


def seed_secret(session: Session, tenant_id: uuid.UUID, secret_type: str) -> uuid.UUID:
    secret_id = uuid.uuid4()
    session.execute(
        secret_records.insert().values(
            secret_id=secret_id,
            tenant_id=tenant_id,
            secret_type=secret_type,
            status="ACTIVE",
            key_version="v1",
            ciphertext=b"fixture",
            data_nonce=b"fixture",
            wrapped_dek=b"fixture",
            wrap_nonce=b"fixture",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    return secret_id


def channel_binding(
    tenant_id: uuid.UUID,
    *,
    suffix: str = "1",
    status: str = "PROVISIONING",
    channel_secret_ref: uuid.UUID | None = None,
    channel_access_token_ref: uuid.UUID | None = None,
    validated_at: datetime | None = None,
    last_error: str | None = None,
    provider_id: str = "provider-1",
    channel_id: str | None = None,
    destination: str | None = None,
) -> LineChannelBinding:
    return LineChannelBinding(
        tenant_id=tenant_id,
        line_provider_id=provider_id,
        line_channel_id=(
            channel_id if channel_id is not None else f"channel-{suffix}"
        ),
        line_destination=(
            destination if destination is not None else f"U{int(suffix):032x}"
        ),
        channel_secret_ref=channel_secret_ref,
        channel_access_token_ref=channel_access_token_ref,
        status=status,
        last_validated_at=validated_at,
        last_error=last_error,
        created_at=NOW,
        updated_at=NOW,
    )


def link_session(
    *,
    tenant_id: uuid.UUID,
    binding_id: uuid.UUID,
    membership_id: uuid.UUID,
    user_id: uuid.UUID,
    digest: str = "a" * 64,
    handoff_digest: str | None | object = _AUTO_HANDOFF,
    status: str = "PENDING",
    created_at: datetime = NOW,
    expires_at: datetime | None = None,
    completed_at: datetime | None = None,
    redirect_committed_at: datetime | None = None,
    identity_link_id: uuid.UUID | None = None,
) -> LineAccountLinkSession:
    if handoff_digest is _AUTO_HANDOFF:
        handoff_digest = digest
    assert handoff_digest is None or isinstance(handoff_digest, str)
    return LineAccountLinkSession(
        tenant_id=tenant_id,
        binding_id=binding_id,
        membership_id=membership_id,
        user_id=user_id,
        nonce_digest=digest,
        handoff_digest=handoff_digest,
        status=status,
        expires_at=expires_at or created_at + timedelta(minutes=5),
        completed_at=completed_at,
        redirect_committed_at=redirect_committed_at,
        identity_link_id=identity_link_id,
        created_at=created_at,
        updated_at=created_at,
    )


def link_intent(
    *,
    tenant_id: uuid.UUID,
    binding_id: uuid.UUID,
    digest: str = "1" * 64,
    source_event_digest: str = "2" * 64,
    subject_commitment: str = "3" * 64,
    state: str = "PENDING_DELIVERY",
    created_at: datetime = NOW,
    **overrides: object,
) -> LineAccountLinkIntent:
    values: dict[str, object] = {
        "tenant_id": tenant_id,
        "binding_id": binding_id,
        "protocol_version": "LINE_ACCOUNT_LINK_V2",
        "recovery_generation": 1,
        "handoff_digest": digest,
        "source_event_digest": source_event_digest,
        "subject_commitment": subject_commitment,
        "created_at": created_at,
        "absolute_not_after": created_at + timedelta(seconds=7893),
        "state": state,
        "state_version": 1,
        "updated_at": created_at,
    }
    values.update(overrides)
    return LineAccountLinkIntent(**values)


def reserved_intent(
    *,
    tenant_id: uuid.UUID,
    binding_id: uuid.UUID,
    target_user_id: uuid.UUID,
    target_membership_id: uuid.UUID,
    digest: str = "4" * 64,
    source_event_digest: str = "5" * 64,
    subject_commitment: str = "6" * 64,
    reserved_flow_digest: str = "7" * 64,
    attempt_id: uuid.UUID | None = None,
    state: str = "ISSUANCE_RESERVED",
    reason_code: str | None = None,
    **overrides: object,
) -> LineAccountLinkIntent:
    values: dict[str, object] = {
        "target_user_id": target_user_id,
        "target_membership_id": target_membership_id,
        "cta_dispatch_committed_at": NOW + timedelta(seconds=1),
        "activation_expires_at": NOW + timedelta(seconds=3601),
        "ready_at": NOW + timedelta(seconds=2),
        "human_expires_at": NOW + timedelta(seconds=3602),
        "reserved_flow_digest": reserved_flow_digest,
        "attempt_id": attempt_id or uuid.uuid4(),
        "reservation_at": NOW + timedelta(seconds=3),
        "reason_code": reason_code,
    }
    values.update(overrides)
    return link_intent(
        tenant_id=tenant_id,
        binding_id=binding_id,
        digest=digest,
        source_event_digest=source_event_digest,
        subject_commitment=subject_commitment,
        state=state,
        **values,
    )


def line_identity_link(user_id: uuid.UUID, suffix: str = "1") -> IdentityLink:
    return IdentityLink(
        user_id=user_id,
        provider="LINE",
        issuer="line:provider:provider-1",
        provider_subject=f"U{int(suffix):032x}",
        provider_tenant_or_org_id="provider-1",
        assurance_capability="STANDARD",
        status="ACTIVE",
        linked_at=NOW,
        metadata_json={},
    )


def assert_flush_rejected(session: Session, model: object) -> None:
    with pytest.raises(IntegrityError), session.begin_nested():
        session.add(model)
        session.flush()


def assert_constraint_rejected(
    session: Session,
    model: object,
    constraint_name: str,
) -> None:
    with pytest.raises(IntegrityError) as exc_info, session.begin_nested():
        session.add(model)
        session.flush()
    diagnostic = getattr(exc_info.value.orig, "diag", None)
    assert constraint_name in str(exc_info.value.orig) or (
        diagnostic is not None and diagnostic.constraint_name == constraint_name
    )


def test_valid_channel_binding_and_link_session_shapes_persist() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        tenant_a = data["tenant_a"]
        membership_a = data["membership_a"]
        user_a = data["user_a"]
        secret_ref = seed_secret(
            session, tenant_a.tenant_id, "LINE_CHANNEL_SECRET"
        )
        access_ref = seed_secret(
            session, tenant_a.tenant_id, "LINE_CHANNEL_ACCESS_TOKEN"
        )
        binding = channel_binding(
            tenant_a.tenant_id,
            status="ACTIVE",
            channel_secret_ref=secret_ref,
            channel_access_token_ref=access_ref,
            validated_at=NOW,
        )
        session.add(binding)
        session.flush()

        pending = link_session(
            tenant_id=tenant_a.tenant_id,
            binding_id=binding.binding_id,
            membership_id=membership_a.membership_id,
            user_id=user_a.user_id,
        )
        session.add(pending)
        session.flush()

        identity_link = line_identity_link(user_a.user_id)
        session.add(identity_link)
        session.flush()
        consumed = link_session(
            tenant_id=tenant_a.tenant_id,
            binding_id=binding.binding_id,
            membership_id=membership_a.membership_id,
            user_id=user_a.user_id,
            digest="b" * 64,
            handoff_digest=None,
            status="CONSUMED",
            completed_at=NOW + timedelta(minutes=1),
            identity_link_id=identity_link.identity_link_id,
        )
        session.add(consumed)
        session.flush()

        assert pending.status == "PENDING"
        assert consumed.identity_link_id == identity_link.identity_link_id


@pytest.mark.parametrize("handoff_digest", ["", "a" * 63, "A" * 64, "g" * 64])
def test_handoff_digest_requires_lowercase_sha256_hex(
    handoff_digest: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()

        assert_flush_rejected(
            session,
            link_session(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                membership_id=data["membership_a"].membership_id,
                user_id=data["user_a"].user_id,
                handoff_digest=handoff_digest,
            ),
        )


def test_handoff_digest_is_unique_across_all_sessions() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        first_binding = channel_binding(data["tenant_a"].tenant_id, suffix="1")
        second_binding = channel_binding(
            data["tenant_b"].tenant_id,
            suffix="2",
            provider_id="provider-2",
        )
        session.add_all([first_binding, second_binding])
        session.flush()
        session.add(
            link_session(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=first_binding.binding_id,
                membership_id=data["membership_a"].membership_id,
                user_id=data["user_a"].user_id,
                handoff_digest="d" * 64,
            )
        )
        session.flush()

        assert_flush_rejected(
            session,
            link_session(
                tenant_id=data["tenant_b"].tenant_id,
                binding_id=second_binding.binding_id,
                membership_id=data["membership_b"].membership_id,
                user_id=data["user_b"].user_id,
                digest="b" * 64,
                handoff_digest="d" * 64,
            ),
        )


def test_old_style_pending_session_without_handoff_is_rejected() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()

        assert_flush_rejected(
            session,
            link_session(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                membership_id=data["membership_a"].membership_id,
                user_id=data["user_a"].user_id,
                handoff_digest=None,
            ),
        )


def test_redirect_commit_without_handoff_is_rejected() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()

        assert_flush_rejected(
            session,
            link_session(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                membership_id=data["membership_a"].membership_id,
                user_id=data["user_a"].user_id,
                handoff_digest=None,
                status="EXPIRED",
                completed_at=NOW + timedelta(minutes=1),
                redirect_committed_at=NOW + timedelta(seconds=30),
            ),
        )


@pytest.mark.parametrize(
    "redirect_committed_at",
    [NOW - timedelta(microseconds=1), NOW + timedelta(minutes=5, microseconds=1)],
)
def test_redirect_commit_must_be_inside_session_window(
    redirect_committed_at: datetime,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()

        assert_flush_rejected(
            session,
            link_session(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                membership_id=data["membership_a"].membership_id,
                user_id=data["user_a"].user_id,
                redirect_committed_at=redirect_committed_at,
            ),
        )


@pytest.mark.parametrize("status", ["CONSUMED", "FAILED"])
def test_handoff_terminal_session_requires_redirect_commit(status: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        identity_link = line_identity_link(data["user_a"].user_id)
        session.add_all([binding, identity_link])
        session.flush()

        assert_flush_rejected(
            session,
            link_session(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                membership_id=data["membership_a"].membership_id,
                user_id=data["user_a"].user_id,
                status=status,
                completed_at=NOW + timedelta(minutes=1),
                identity_link_id=(
                    identity_link.identity_link_id if status == "CONSUMED" else None
                ),
            ),
        )


@pytest.mark.parametrize("status", ["CONSUMED", "FAILED"])
def test_handoff_terminal_redirect_cannot_follow_completion(status: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        identity_link = line_identity_link(data["user_a"].user_id)
        session.add_all([binding, identity_link])
        session.flush()

        assert_flush_rejected(
            session,
            link_session(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                membership_id=data["membership_a"].membership_id,
                user_id=data["user_a"].user_id,
                status=status,
                completed_at=NOW + timedelta(minutes=1),
                redirect_committed_at=NOW + timedelta(minutes=2),
                identity_link_id=(
                    identity_link.identity_link_id if status == "CONSUMED" else None
                ),
            ),
        )


@pytest.mark.parametrize(
    "completed_at",
    [
        NOW + timedelta(minutes=5),
        NOW + timedelta(minutes=10),
        NOW + timedelta(minutes=20),
    ],
    ids=["pre-confirm-timeout", "maintenance-cutover", "restore"],
)
def test_handoff_pending_may_expire_without_redirect_commit(
    completed_at: datetime,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()
        pending = link_session(
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=binding.binding_id,
            membership_id=data["membership_a"].membership_id,
            user_id=data["user_a"].user_id,
        )
        session.add(pending)
        session.flush()

        pending.status = "EXPIRED"
        pending.completed_at = completed_at
        session.flush()

        assert pending.redirect_committed_at is None


@pytest.mark.parametrize("status", ["CONSUMED", "FAILED"])
def test_handoff_terminal_with_prior_redirect_commit_persists(status: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        identity_link = line_identity_link(data["user_a"].user_id)
        session.add_all([binding, identity_link])
        session.flush()

        terminal = link_session(
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=binding.binding_id,
            membership_id=data["membership_a"].membership_id,
            user_id=data["user_a"].user_id,
            status=status,
            completed_at=NOW + timedelta(minutes=2),
            redirect_committed_at=NOW + timedelta(minutes=1),
            identity_link_id=(
                identity_link.identity_link_id if status == "CONSUMED" else None
            ),
        )
        session.add(terminal)
        session.flush()

        assert terminal.status == status


@pytest.mark.parametrize("foreign_ref", ["channel_secret_ref", "channel_access_token_ref"])
def test_line_binding_rejects_cross_tenant_credentials(foreign_ref: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        tenant_a = data["tenant_a"]
        tenant_b = data["tenant_b"]
        secret_a = seed_secret(session, tenant_a.tenant_id, "LINE_CHANNEL_SECRET")
        token_a = seed_secret(
            session, tenant_a.tenant_id, "LINE_CHANNEL_ACCESS_TOKEN"
        )
        foreign = seed_secret(session, tenant_b.tenant_id, "LINE_CHANNEL_SECRET")
        values = {
            "channel_secret_ref": secret_a,
            "channel_access_token_ref": token_a,
        }
        values[foreign_ref] = foreign

        assert_flush_rejected(
            session,
            channel_binding(tenant_a.tenant_id, status="PROVISIONING", **values),
        )


def test_line_binding_rejects_same_secret_for_both_credential_domains() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        tenant_a = data["tenant_a"]
        credential = seed_secret(session, tenant_a.tenant_id, "LINE_CHANNEL_SECRET")

        assert_flush_rejected(
            session,
            channel_binding(
                tenant_a.tenant_id,
                channel_secret_ref=credential,
                channel_access_token_ref=credential,
            ),
        )


def test_line_binding_rejects_unknown_lifecycle_status() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        assert_flush_rejected(
            session,
            channel_binding(data["tenant_a"].tenant_id, status="READY"),
        )


@pytest.mark.parametrize(
    "missing",
    ["channel_secret_ref", "channel_access_token_ref", "last_validated_at"],
)
def test_active_line_binding_requires_complete_validated_credentials(
    missing: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        tenant_a = data["tenant_a"]
        values: dict[str, object] = {
            "channel_secret_ref": seed_secret(
                session, tenant_a.tenant_id, "LINE_CHANNEL_SECRET"
            ),
            "channel_access_token_ref": seed_secret(
                session, tenant_a.tenant_id, "LINE_CHANNEL_ACCESS_TOKEN"
            ),
            "validated_at": NOW,
        }
        values["validated_at" if missing == "last_validated_at" else missing] = None

        assert_flush_rejected(
            session,
            channel_binding(tenant_a.tenant_id, status="ACTIVE", **values),
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("provider_id", " "),
        ("channel_id", ""),
        ("destination", "not-a-line-user-id"),
        ("destination", "U" + ("A" * 32)),
    ],
)
def test_line_binding_rejects_invalid_external_identifiers(
    field: str,
    value: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        values = {field: value}
        assert_flush_rejected(
            session,
            channel_binding(data["tenant_a"].tenant_id, **values),
        )


@pytest.mark.parametrize("last_error", [None, "", "raw timeout: token=secret"])
def test_failed_line_binding_requires_bounded_machine_error(
    last_error: str | None,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        assert_flush_rejected(
            session,
            channel_binding(
                data["tenant_a"].tenant_id,
                status="FAILED",
                last_error=last_error,
            ),
        )


@pytest.mark.parametrize("duplicate", ["destination", "provider_channel"])
def test_line_binding_external_identity_is_globally_unambiguous(
    duplicate: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        first = channel_binding(data["tenant_a"].tenant_id, suffix="1")
        session.add(first)
        session.flush()
        second_values: dict[str, str] = {
            "provider_id": "provider-2",
            "channel_id": "channel-2",
            "destination": f"U{2:032x}",
        }
        if duplicate == "destination":
            second_values["destination"] = first.line_destination
        else:
            second_values["provider_id"] = first.line_provider_id
            second_values["channel_id"] = first.line_channel_id

        assert_flush_rejected(
            session,
            channel_binding(
                data["tenant_b"].tenant_id,
                suffix="2",
                **second_values,
            ),
        )


@pytest.mark.parametrize("mismatch", ["binding", "membership", "user"])
def test_link_session_rejects_cross_tenant_or_cross_user_relations(
    mismatch: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding_a = channel_binding(data["tenant_a"].tenant_id, suffix="1")
        binding_b = channel_binding(
            data["tenant_b"].tenant_id,
            suffix="2",
            provider_id="provider-2",
        )
        session.add_all([binding_a, binding_b])
        session.flush()
        values = {
            "tenant_id": data["tenant_a"].tenant_id,
            "binding_id": binding_a.binding_id,
            "membership_id": data["membership_a"].membership_id,
            "user_id": data["user_a"].user_id,
        }
        if mismatch == "binding":
            values["binding_id"] = binding_b.binding_id
        elif mismatch == "membership":
            values["membership_id"] = data["membership_b"].membership_id
        else:
            values["user_id"] = data["user_a2"].user_id

        assert_flush_rejected(session, link_session(**values))


def test_consumed_session_rejects_another_users_identity_link() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        wrong_link = line_identity_link(data["user_a2"].user_id, suffix="2")
        session.add_all([binding, wrong_link])
        session.flush()

        assert_flush_rejected(
            session,
            link_session(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                membership_id=data["membership_a"].membership_id,
                user_id=data["user_a"].user_id,
                status="CONSUMED",
                completed_at=NOW + timedelta(minutes=1),
                identity_link_id=wrong_link.identity_link_id,
            ),
        )


def test_link_session_rejects_unknown_lifecycle_status() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()

        assert_flush_rejected(
            session,
            link_session(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                membership_id=data["membership_a"].membership_id,
                user_id=data["user_a"].user_id,
                status="READY",
            ),
        )


@pytest.mark.parametrize("digest", ["", "a" * 63, "A" * 64, "g" * 64])
def test_link_session_requires_lowercase_sha256_digest(digest: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()

        assert_flush_rejected(
            session,
            link_session(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                membership_id=data["membership_a"].membership_id,
                user_id=data["user_a"].user_id,
                digest=digest,
            ),
        )


@pytest.mark.parametrize(
    "expires_at",
    [NOW, NOW - timedelta(seconds=1), NOW + timedelta(minutes=15, seconds=1)],
)
def test_link_session_enforces_short_positive_expiry(expires_at: datetime) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()

        assert_flush_rejected(
            session,
            link_session(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                membership_id=data["membership_a"].membership_id,
                user_id=data["user_a"].user_id,
                expires_at=expires_at,
            ),
        )


@pytest.mark.parametrize(
    "completed_at",
    [
        NOW - timedelta(seconds=1),
        NOW + timedelta(minutes=5, seconds=1),
    ],
)
def test_consumed_link_session_must_complete_within_its_valid_window(
    completed_at: datetime,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        identity_link = line_identity_link(data["user_a"].user_id)
        session.add_all([binding, identity_link])
        session.flush()

        assert_flush_rejected(
            session,
            link_session(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                membership_id=data["membership_a"].membership_id,
                user_id=data["user_a"].user_id,
                status="CONSUMED",
                completed_at=completed_at,
                identity_link_id=identity_link.identity_link_id,
            ),
        )


@pytest.mark.parametrize(
    ("status", "completed", "with_link"),
    [
        ("PENDING", True, False),
        ("PENDING", False, True),
        ("CONSUMED", False, True),
        ("CONSUMED", True, False),
        ("FAILED", False, False),
        ("FAILED", True, True),
        ("EXPIRED", False, False),
        ("EXPIRED", True, True),
    ],
)
def test_link_session_terminal_shape_is_database_enforced(
    status: str,
    completed: bool,
    with_link: bool,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        identity_link = line_identity_link(data["user_a"].user_id)
        session.add_all([binding, identity_link])
        session.flush()

        assert_flush_rejected(
            session,
            link_session(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                membership_id=data["membership_a"].membership_id,
                user_id=data["user_a"].user_id,
                status=status,
                completed_at=(NOW + timedelta(minutes=1) if completed else None),
                identity_link_id=(
                    identity_link.identity_link_id if with_link else None
                ),
            ),
        )


def test_only_one_pending_session_exists_per_binding_membership() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()
        base = {
            "tenant_id": data["tenant_a"].tenant_id,
            "binding_id": binding.binding_id,
            "membership_id": data["membership_a"].membership_id,
            "user_id": data["user_a"].user_id,
        }
        session.add(link_session(**base, digest="a" * 64))
        session.flush()

        assert_flush_rejected(
            session,
            link_session(**base, digest="b" * 64),
        )


def test_nonce_digest_is_unique_across_all_sessions() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        first_binding = channel_binding(data["tenant_a"].tenant_id, suffix="1")
        second_binding = channel_binding(
            data["tenant_b"].tenant_id,
            suffix="2",
            provider_id="provider-2",
        )
        session.add_all([first_binding, second_binding])
        session.flush()
        session.add(
            link_session(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=first_binding.binding_id,
                membership_id=data["membership_a"].membership_id,
                user_id=data["user_a"].user_id,
            )
        )
        session.flush()

        assert_flush_rejected(
            session,
            link_session(
                tenant_id=data["tenant_b"].tenant_id,
                binding_id=second_binding.binding_id,
                membership_id=data["membership_b"].membership_id,
                user_id=data["user_b"].user_id,
            ),
        )


def test_terminal_session_allows_a_new_pending_session() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()
        values = {
            "tenant_id": data["tenant_a"].tenant_id,
            "binding_id": binding.binding_id,
            "membership_id": data["membership_a"].membership_id,
            "user_id": data["user_a"].user_id,
        }
        session.add(
            link_session(
                **values,
                digest="a" * 64,
                status="EXPIRED",
                completed_at=NOW + timedelta(minutes=5),
            )
        )
        session.flush()
        session.add(link_session(**values, digest="b" * 64))
        session.flush()

        assert session.query(LineAccountLinkSession).count() == 2


@pytest.mark.parametrize("committed_state", ["SESSION_COMMITTED", "CONSUMED"])
def test_line_link_intent_accepts_exact_reviewed_deadline_boundaries(
    committed_state: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()

        dispatch_at = NOW + timedelta(seconds=15)
        ready_at = dispatch_at + timedelta(seconds=3599)
        reservation_at = ready_at + timedelta(seconds=3600)
        completion = link_session(
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=binding.binding_id,
            membership_id=data["membership_a"].membership_id,
            user_id=data["user_a"].user_id,
            digest="e" * 64,
            created_at=reservation_at + timedelta(seconds=8),
            expires_at=reservation_at + timedelta(seconds=668),
        )
        session.add(completion)
        session.flush()

        intent = link_intent(
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=binding.binding_id,
            state=committed_state,
            cta_dispatch_committed_at=dispatch_at,
            activation_expires_at=dispatch_at + timedelta(seconds=3600),
            ready_at=ready_at,
            human_expires_at=ready_at + timedelta(seconds=3600),
            target_user_id=data["user_a"].user_id,
            target_membership_id=data["membership_a"].membership_id,
            reserved_flow_digest="4" * 64,
            attempt_id=uuid.uuid4(),
            reservation_at=reservation_at,
            provider_call_started_at=reservation_at + timedelta(seconds=5),
            provider_result_accepted_at=reservation_at + timedelta(seconds=8),
            link_session_id=completion.link_session_id,
        )
        session.add(intent)
        session.flush()

        assert intent.absolute_not_after == NOW + timedelta(seconds=7893)


@pytest.mark.parametrize(
    "overrides",
    [
        {"cta_dispatch_committed_at": NOW + timedelta(seconds=1)},
        {
            "ready_at": NOW + timedelta(seconds=2),
            "human_expires_at": NOW + timedelta(seconds=3602),
        },
        {"target_user_id": uuid.uuid4()},
        {"reserved_flow_digest": "4" * 64},
        {"attempt_id": uuid.uuid4()},
        {"reservation_at": NOW + timedelta(seconds=3)},
        {"provider_call_started_at": NOW + timedelta(seconds=4)},
        {"provider_result_accepted_at": NOW + timedelta(seconds=5)},
        {"link_session_id": uuid.uuid4()},
    ],
)
def test_line_link_intent_rejects_half_filled_stage_tuples(
    overrides: dict[str, object],
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()

        assert_flush_rejected(
            session,
            link_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                **overrides,
            ),
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"absolute_not_after": NOW + timedelta(seconds=7893, microseconds=1)},
        {
            "cta_dispatch_committed_at": NOW + timedelta(seconds=15, microseconds=1),
            "activation_expires_at": NOW + timedelta(seconds=3615, microseconds=1),
        },
        {
            "cta_dispatch_committed_at": NOW + timedelta(seconds=1),
            "activation_expires_at": NOW + timedelta(seconds=3602),
        },
        {
            "cta_dispatch_committed_at": NOW + timedelta(seconds=1),
            "activation_expires_at": NOW + timedelta(seconds=3601),
            "ready_at": NOW + timedelta(seconds=3601),
            "human_expires_at": NOW + timedelta(seconds=7201),
        },
        {
            "cta_dispatch_committed_at": NOW + timedelta(seconds=1),
            "activation_expires_at": NOW + timedelta(seconds=3601),
            "ready_at": NOW + timedelta(seconds=2),
            "human_expires_at": NOW + timedelta(seconds=3602),
            "target_user_id": uuid.uuid4(),
            "target_membership_id": uuid.uuid4(),
            "reserved_flow_digest": "4" * 64,
            "attempt_id": uuid.uuid4(),
            "reservation_at": NOW + timedelta(seconds=3602, microseconds=1),
        },
    ],
)
def test_line_link_intent_rejects_deadlines_beyond_reviewed_windows(
    overrides: dict[str, object],
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()
        if "target_user_id" in overrides:
            overrides = {
                **overrides,
                "state": "ISSUANCE_RESERVED",
                "target_user_id": data["user_a"].user_id,
                "target_membership_id": data["membership_a"].membership_id,
            }

        assert_flush_rejected(
            session,
            link_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                **overrides,
            ),
        )


@pytest.mark.parametrize(
    ("start_delta", "result_delta"),
    [
        (timedelta(seconds=5, microseconds=1), None),
        (timedelta(seconds=1), timedelta(seconds=8, microseconds=1)),
    ],
)
def test_line_link_intent_rejects_late_provider_attempt_timestamps(
    start_delta: timedelta,
    result_delta: timedelta | None,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()
        completion = link_session(
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=binding.binding_id,
            membership_id=data["membership_a"].membership_id,
            user_id=data["user_a"].user_id,
            digest="e" * 64,
        )
        session.add(completion)
        session.flush()
        reservation_at = NOW + timedelta(seconds=3)
        values: dict[str, object] = {
            "state": (
                "SESSION_COMMITTED"
                if result_delta is not None
                else "ISSUANCE_RESERVED"
            ),
            "cta_dispatch_committed_at": NOW + timedelta(seconds=1),
            "activation_expires_at": NOW + timedelta(seconds=3601),
            "ready_at": NOW + timedelta(seconds=2),
            "human_expires_at": NOW + timedelta(seconds=3602),
            "target_user_id": data["user_a"].user_id,
            "target_membership_id": data["membership_a"].membership_id,
            "reserved_flow_digest": "4" * 64,
            "attempt_id": uuid.uuid4(),
            "reservation_at": reservation_at,
            "provider_call_started_at": reservation_at + start_delta,
        }
        if result_delta is not None:
            values.update(
                provider_result_accepted_at=reservation_at + result_delta,
                link_session_id=completion.link_session_id,
            )

        assert_flush_rejected(
            session,
            link_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                **values,
            ),
        )


def test_line_link_intent_rejects_cross_tenant_target_and_cross_session_tuple() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding_a = channel_binding(data["tenant_a"].tenant_id, suffix="1")
        binding_b = channel_binding(
            data["tenant_b"].tenant_id,
            suffix="2",
            provider_id="provider-2",
        )
        session.add_all([binding_a, binding_b])
        session.flush()

        common = {
            "tenant_id": data["tenant_a"].tenant_id,
            "binding_id": binding_a.binding_id,
            "state": "ISSUANCE_RESERVED",
            "cta_dispatch_committed_at": NOW + timedelta(seconds=1),
            "activation_expires_at": NOW + timedelta(seconds=3601),
            "ready_at": NOW + timedelta(seconds=2),
            "human_expires_at": NOW + timedelta(seconds=3602),
            "reserved_flow_digest": "4" * 64,
            "attempt_id": uuid.uuid4(),
            "reservation_at": NOW + timedelta(seconds=3),
        }
        assert_flush_rejected(
            session,
            link_intent(
                **common,
                target_user_id=data["user_b"].user_id,
                target_membership_id=data["membership_b"].membership_id,
            ),
        )

        completion = link_session(
            tenant_id=data["tenant_b"].tenant_id,
            binding_id=binding_b.binding_id,
            membership_id=data["membership_b"].membership_id,
            user_id=data["user_b"].user_id,
            digest="e" * 64,
        )
        session.add(completion)
        session.flush()
        assert_flush_rejected(
            session,
            link_intent(
                **{
                    **common,
                    "state": "SESSION_COMMITTED",
                },
                target_user_id=data["user_a"].user_id,
                target_membership_id=data["membership_a"].membership_id,
                provider_call_started_at=NOW + timedelta(seconds=4),
                provider_result_accepted_at=NOW + timedelta(seconds=5),
                link_session_id=completion.link_session_id,
            ),
        )


def test_line_link_intent_uniqueness_blocks_replay_and_live_subject_duplicates(
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()
        first = link_intent(
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=binding.binding_id,
        )
        session.add(first)
        session.flush()

        for overrides, constraint_name in (
            (
                {"digest": "1" * 64, "source_event_digest": "5" * 64},
                "uq_line_link_intents_handoff_digest",
            ),
            (
                {"digest": "5" * 64, "source_event_digest": "2" * 64},
                "uq_line_link_intents_source_event_digest",
            ),
            ({
                "digest": "5" * 64,
                "source_event_digest": "6" * 64,
                "subject_commitment": "3" * 64,
            }, "uq_line_link_intents_one_live_subject"),
        ):
            assert_constraint_rejected(
                session,
                link_intent(
                    tenant_id=data["tenant_a"].tenant_id,
                    binding_id=binding.binding_id,
                    **overrides,
                ),
                constraint_name,
            )


@pytest.mark.parametrize("terminal_state", ["CANCELLED", "EXPIRED", "FAILED"])
def test_line_link_intent_accepts_reviewed_pre_reservation_terminal_states(
    terminal_state: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()
        intent = link_intent(
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=binding.binding_id,
            state=terminal_state,
            reason_code="INTENT_CLOSED",
        )
        session.add(intent)
        session.flush()

        assert intent.state == terminal_state


def test_line_link_intent_accepts_reviewed_unknown_after_reservation() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()
        intent = reserved_intent(
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=binding.binding_id,
            target_user_id=data["user_a"].user_id,
            target_membership_id=data["membership_a"].membership_id,
            state="UNKNOWN",
            reason_code="PROVIDER_RESULT_UNKNOWN",
        )
        session.add(intent)
        session.flush()

        assert intent.state == "UNKNOWN"


def test_line_link_intent_accepts_unknown_before_reservation() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()
        intent = link_intent(
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=binding.binding_id,
            state="UNKNOWN",
            reason_code="CTA_DISPATCH_RESULT_UNKNOWN",
        )
        session.add(intent)
        session.flush()

        assert intent.state == "UNKNOWN"
        assert intent.target_user_id is None
        assert intent.target_membership_id is None
        assert intent.reserved_flow_digest is None
        assert intent.attempt_id is None
        assert intent.reservation_at is None
        assert intent.provider_call_started_at is None
        assert intent.provider_result_accepted_at is None
        assert intent.link_session_id is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"reserved_flow_digest": "8" * 64},
        {"attempt_id": uuid.uuid4()},
        {"reservation_at": NOW + timedelta(seconds=3)},
    ],
)
def test_line_link_intent_rejects_half_filled_unknown_reservation(
    overrides: dict[str, object],
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()

        assert_flush_rejected(
            session,
            link_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                state="UNKNOWN",
                reason_code="CTA_DISPATCH_RESULT_UNKNOWN",
                **overrides,
            ),
        )


def test_line_link_intent_rejects_unknown_with_accepted_result_and_session(
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()
        completion = link_session(
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=binding.binding_id,
            membership_id=data["membership_a"].membership_id,
            user_id=data["user_a"].user_id,
            digest="e" * 64,
        )
        session.add(completion)
        session.flush()

        assert_constraint_rejected(
            session,
            reserved_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                target_user_id=data["user_a"].user_id,
                target_membership_id=data["membership_a"].membership_id,
                state="UNKNOWN",
                reason_code="PROVIDER_RESULT_UNKNOWN",
                provider_call_started_at=NOW + timedelta(seconds=4),
                provider_result_accepted_at=NOW + timedelta(seconds=5),
                link_session_id=completion.link_session_id,
            ),
            "ck_line_link_intents_state_shape",
        )


def test_line_link_intent_allows_a_shorter_positive_absolute_deadline() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()
        intent = link_intent(
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=binding.binding_id,
            absolute_not_after=NOW + timedelta(seconds=60),
        )
        session.add(intent)
        session.flush()

        assert intent.absolute_not_after == NOW + timedelta(seconds=60)


def test_line_link_intent_rejects_cross_tenant_audit_event() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        foreign_event = Event(
            event_type="identity.link_intent_created",
            tenant_id=data["tenant_b"].tenant_id,
            payload={},
        )
        session.add_all([binding, foreign_event])
        session.flush()

        assert_constraint_rejected(
            session,
            link_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                audit_event_id=foreign_event.event_id,
            ),
            "fk_line_link_intents_audit_event",
        )


def test_line_link_intent_accepts_same_tenant_audit_event() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        audit_event = Event(
            event_type="identity.link_intent_created",
            tenant_id=data["tenant_a"].tenant_id,
            payload={},
        )
        session.add_all([binding, audit_event])
        session.flush()
        intent = link_intent(
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=binding.binding_id,
            audit_event_id=audit_event.event_id,
        )
        session.add(intent)
        session.flush()

        assert intent.audit_event_id == audit_event.event_id


def test_direct_pending_excludes_a_second_v2_pending_for_the_same_subject() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()
        session.add(
            link_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                protocol_version="LINE_DIRECT_LINK_V3",
                state="PENDING_DIRECT",
                cta_dispatch_committed_at=NOW + timedelta(seconds=1),
                activation_expires_at=NOW + timedelta(seconds=3601),
                ready_at=NOW + timedelta(seconds=2),
                human_expires_at=NOW + timedelta(seconds=3602),
            )
        )
        session.flush()
        assert_constraint_rejected(
            session,
            link_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                digest="4" * 64,
                source_event_digest="5" * 64,
            ),
            "uq_line_link_intents_one_live_subject",
        )


def test_direct_completion_requires_durable_link_audit_and_notification_state() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        identity_link = line_identity_link(data["user_a"].user_id)
        audit_event = Event(
            event_type="identity.linked",
            tenant_id=data["tenant_a"].tenant_id,
            payload={},
        )
        session.add_all([binding, identity_link, audit_event])
        session.flush()
        values = {
            "tenant_id": data["tenant_a"].tenant_id,
            "binding_id": binding.binding_id,
            "protocol_version": "LINE_DIRECT_LINK_V3",
            "state": "DIRECT_CONSUMED",
            "cta_dispatch_committed_at": NOW + timedelta(seconds=1),
            "activation_expires_at": NOW + timedelta(seconds=3601),
            "ready_at": NOW + timedelta(seconds=2),
            "human_expires_at": NOW + timedelta(seconds=3602),
            "target_user_id": data["user_a"].user_id,
            "target_membership_id": data["membership_a"].membership_id,
            "identity_link_id": identity_link.identity_link_id,
            "audit_event_id": audit_event.event_id,
            "direct_consumed_at": NOW + timedelta(seconds=3),
        }
        assert_constraint_rejected(
            session,
            link_intent(**values),
            "ck_line_link_intents_direct_completion",
        )
        session.add(link_intent(**values, notification_state="UNKNOWN"))
        session.flush()


def test_direct_completion_rejects_identity_link_owned_by_another_user() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        foreign_link = line_identity_link(data["user_a2"].user_id, suffix="2")
        audit_event = Event(
            event_type="identity.linked",
            tenant_id=data["tenant_a"].tenant_id,
            payload={},
        )
        session.add_all([binding, foreign_link, audit_event])
        session.flush()

        assert_constraint_rejected(
            session,
            link_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                protocol_version="LINE_DIRECT_LINK_V3",
                state="DIRECT_CONSUMED",
                cta_dispatch_committed_at=NOW + timedelta(seconds=1),
                activation_expires_at=NOW + timedelta(seconds=3601),
                ready_at=NOW + timedelta(seconds=2),
                human_expires_at=NOW + timedelta(seconds=3602),
                target_user_id=data["user_a"].user_id,
                target_membership_id=data["membership_a"].membership_id,
                identity_link_id=foreign_link.identity_link_id,
                audit_event_id=audit_event.event_id,
                direct_consumed_at=NOW + timedelta(seconds=3),
                notification_state="UNKNOWN",
            ),
            "fk_line_link_intents_direct_completion_owner",
        )


def test_direct_completion_rejects_same_user_non_line_identity_link() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        non_line_link = IdentityLink(
            user_id=data["user_a"].user_id,
            provider="KEYCLOAK",
            issuer="https://identity.example.test/realms/aibox",
            provider_subject="test-user-a",
            status="ACTIVE",
            linked_at=NOW,
            metadata_json={},
        )
        audit_event = Event(
            event_type="identity.linked",
            tenant_id=data["tenant_a"].tenant_id,
            payload={},
        )
        session.add_all([binding, non_line_link, audit_event])
        session.flush()

        assert_flush_rejected(
            session,
            link_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                protocol_version="LINE_DIRECT_LINK_V3",
                state="DIRECT_CONSUMED",
                cta_dispatch_committed_at=NOW + timedelta(seconds=1),
                activation_expires_at=NOW + timedelta(seconds=3601),
                ready_at=NOW + timedelta(seconds=2),
                human_expires_at=NOW + timedelta(seconds=3602),
                target_user_id=data["user_a"].user_id,
                target_membership_id=data["membership_a"].membership_id,
                identity_link_id=non_line_link.identity_link_id,
                audit_event_id=audit_event.event_id,
                direct_consumed_at=NOW + timedelta(seconds=3),
                notification_state="UNKNOWN",
            ),
        )


def test_direct_completion_history_does_not_block_revoked_cross_user_rebind() -> None:
    """The stable LINE link may move after revoke, while the old intent stays historical."""
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        identity_link = line_identity_link(data["user_a"].user_id)
        audit_event = Event(
            event_type="identity.linked",
            tenant_id=data["tenant_a"].tenant_id,
            payload={},
        )
        session.add_all([binding, identity_link, audit_event])
        session.flush()
        intent = link_intent(
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=binding.binding_id,
            protocol_version="LINE_DIRECT_LINK_V3",
            state="DIRECT_CONSUMED",
            cta_dispatch_committed_at=NOW + timedelta(seconds=1),
            activation_expires_at=NOW + timedelta(seconds=3601),
            ready_at=NOW + timedelta(seconds=2),
            human_expires_at=NOW + timedelta(seconds=3602),
            target_user_id=data["user_a"].user_id,
            target_membership_id=data["membership_a"].membership_id,
            identity_link_id=identity_link.identity_link_id,
            audit_event_id=audit_event.event_id,
            direct_consumed_at=NOW + timedelta(seconds=3),
            notification_state="UNKNOWN",
        )
        session.add(intent)
        session.flush()

        identity_link.status = "REVOKED"
        session.flush()
        identity_link.user_id = data["user_a2"].user_id
        identity_link.status = "ACTIVE"
        session.flush()
        assert intent.target_user_id == data["user_a"].user_id
        assert identity_link.user_id == data["user_a2"].user_id


def test_line_link_intent_rejects_cross_tenant_binding() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        foreign_binding = channel_binding(
            data["tenant_b"].tenant_id,
            suffix="2",
            provider_id="provider-2",
        )
        session.add(foreign_binding)
        session.flush()

        assert_constraint_rejected(
            session,
            link_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=foreign_binding.binding_id,
            ),
            "fk_line_link_intents_tenant_binding",
        )


@pytest.mark.parametrize(
    ("field", "value", "constraint_name"),
    [
        ("protocol_version", "", "ck_line_link_intents_source_fields"),
        ("protocol_version", "   ", "ck_line_link_intents_source_fields"),
        ("recovery_generation", 0, "ck_line_link_intents_source_fields"),
        ("state_version", 0, "ck_line_link_intents_state_version"),
        ("state", "CLOSED", "ck_line_link_intents_state"),
    ],
)
def test_line_link_intent_rejects_invalid_source_version_and_state_fields(
    field: str,
    value: object,
    constraint_name: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()

        assert_constraint_rejected(
            session,
            link_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                **{field: value},
            ),
            constraint_name,
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("handoff_digest", "A" * 64),
        ("source_event_digest", "g" * 64),
        ("subject_commitment", "a" * 63),
        ("reserved_flow_digest", ""),
    ],
)
def test_line_link_intent_rejects_non_lower_hex64_security_digests(
    field: str,
    value: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()
        if field == "reserved_flow_digest":
            intent = reserved_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                target_user_id=data["user_a"].user_id,
                target_membership_id=data["membership_a"].membership_id,
                reserved_flow_digest=value,
            )
        else:
            constructor_field = (
                "digest" if field == "handoff_digest" else field
            )
            intent = link_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                **{constructor_field: value},
            )

        assert_constraint_rejected(
            session,
            intent,
            "ck_line_link_intents_digests",
        )


@pytest.mark.parametrize(
    ("duplicate_field", "constraint_name"),
    [
        ("attempt_id", "uq_line_link_intents_attempt_id"),
        ("reserved_flow_digest", "uq_line_link_intents_reserved_flow_digest"),
    ],
)
def test_line_link_intent_rejects_duplicate_attempt_capabilities(
    duplicate_field: str,
    constraint_name: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()
        shared_attempt = uuid.uuid4()
        shared_flow = "7" * 64
        first = reserved_intent(
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=binding.binding_id,
            target_user_id=data["user_a"].user_id,
            target_membership_id=data["membership_a"].membership_id,
            attempt_id=shared_attempt,
            reserved_flow_digest=shared_flow,
            state="FAILED",
            reason_code="PROVIDER_REJECTED",
        )
        session.add(first)
        session.flush()
        second_values: dict[str, object] = {
            "digest": "8" * 64,
            "source_event_digest": "9" * 64,
            "subject_commitment": "a" * 64,
            "reserved_flow_digest": "b" * 64,
            "attempt_id": uuid.uuid4(),
        }
        second_values[duplicate_field] = (
            shared_attempt if duplicate_field == "attempt_id" else shared_flow
        )

        assert_constraint_rejected(
            session,
            reserved_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                target_user_id=data["user_a"].user_id,
                target_membership_id=data["membership_a"].membership_id,
                state="FAILED",
                reason_code="PROVIDER_REJECTED",
                **second_values,
            ),
            constraint_name,
        )


def test_line_link_intent_uses_uuid_primary_key_and_rejects_duplicate_id() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_identity(session)
        binding = channel_binding(data["tenant_a"].tenant_id)
        session.add(binding)
        session.flush()
        first = link_intent(
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=binding.binding_id,
        )
        session.add(first)
        session.flush()
        assert isinstance(first.intent_id, uuid.UUID)
        session.expunge(first)

        assert_constraint_rejected(
            session,
            link_intent(
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=binding.binding_id,
                intent_id=first.intent_id,
                digest="c" * 64,
                source_event_digest="d" * 64,
                subject_commitment="e" * 64,
            ),
            "line_account_link_intents_pkey",
        )


def test_line_link_intent_has_database_indexes_supporting_all_child_fks() -> None:
    indexes = {
        index["name"]: index
        for index in inspect(ENGINE).get_indexes("line_account_link_intents")
    }
    expected = {
        "ix_line_link_intents_tenant_binding": ["tenant_id", "binding_id"],
        "ix_line_link_intents_target_membership_user": [
            "tenant_id",
            "target_membership_id",
            "target_user_id",
        ],
        "ix_line_link_intents_completion_session": [
            "tenant_id",
            "binding_id",
            "target_user_id",
            "target_membership_id",
            "link_session_id",
        ],
        "ix_line_link_intents_audit_event": ["tenant_id", "audit_event_id"],
    }
    for index_name, columns in expected.items():
        assert index_name in indexes
        assert indexes[index_name]["column_names"] == columns
        assert indexes[index_name]["unique"] is False
