from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from threading import Event as ThreadEvent

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")

import app.line_account_link_service as line_account_link_service_module
from app.auth import ExternalIdentity
from app.context_services import AIBoxIdentityContext
from app.line_account_link_service import (
    LineAccountLinkChallenge,
    LineAccountLinkCompletion,
    LineAccountLinkCompletionStatus,
    LineAccountLinkError,
    LineAccountLinkErrorCode,
    LineAccountLinkService,
    VerifiedLineAccountLinkHandoff,
    VerifiedLineAccountLinkRedirect,
    VerifiedLineAccountLinkEvent,
    _advisory_lock_id,
    canonical_line_issuer,
)
from app.models import (
    Event,
    IdentityLink,
    KnowledgeAclEntry,
    LineAccountLinkIntent,
    LineAccountLinkSession,
    LineChannelBinding,
    MembershipRole,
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
NOW = datetime(2026, 8, 31, 12, 0, tzinfo=timezone.utc)
RAW_NONCE_1 = "A" * 43
RAW_NONCE_2 = "B" * 43
HANDOFF_DIGEST_1 = hashlib.sha256(b"handoff-1").hexdigest()
HANDOFF_DIGEST_2 = hashlib.sha256(b"handoff-2").hexdigest()
HANDOFF_DIGEST_3 = hashlib.sha256(b"handoff-3").hexdigest()
LINE_USER_1 = f"U{101:032x}"
LINE_USER_2 = f"U{102:032x}"


class MutableClock:
    def __init__(self, value: datetime = NOW) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))


def _secret(session: Session, tenant_id: uuid.UUID, secret_type: str) -> uuid.UUID:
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


def seed_context(
    session: Session,
    *,
    provider_id: str = "provider-1",
    destination_index: int = 1,
) -> tuple[AIBoxIdentityContext, LineChannelBinding, User]:
    tenant = Tenant(name="Tenant A", status="ACTIVE")
    user = User(primary_display_name="User A", status="ACTIVE")
    other_user = User(primary_display_name="User B", status="ACTIVE")
    session.add_all([tenant, user, other_user])
    session.flush()
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        membership_status="ACTIVE",
    )
    session.add(membership)
    session.flush()
    binding = LineChannelBinding(
        tenant_id=tenant.tenant_id,
        line_provider_id=provider_id,
        line_channel_id="channel-1",
        line_destination=f"U{destination_index:032x}",
        channel_secret_ref=_secret(session, tenant.tenant_id, "LINE_CHANNEL_SECRET"),
        channel_access_token_ref=_secret(
            session,
            tenant.tenant_id,
            "LINE_CHANNEL_ACCESS_TOKEN",
        ),
        status="ACTIVE",
        last_validated_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )
    session.add(binding)
    session.commit()
    context = AIBoxIdentityContext(
        external_identity=ExternalIdentity(
            provider="KEYCLOAK",
            issuer="https://identity.example.test/realms/aibox",
            subject="user-a",
            username="user-a",
            email=None,
            assurance="STANDARD",
        ),
        user=user,
        membership=membership,
        tenant=tenant,
        roles=[],
    )
    return context, binding, other_user


def service(
    clock: MutableClock,
    *nonces: str,
) -> LineAccountLinkService:
    nonce_values = iter(nonces or (RAW_NONCE_1,))
    return LineAccountLinkService(
        clock=clock,
        nonce_factory=lambda byte_count: next(nonce_values),
    )


def verified_event(
    challenge_nonce: str,
    destination: str,
    *,
    result: str = "ok",
    line_user_id: str | None = LINE_USER_1,
) -> VerifiedLineAccountLinkEvent:
    return VerifiedLineAccountLinkEvent(
        destination=destination,
        result=result,
        raw_nonce=challenge_nonce,
        line_user_id=line_user_id,
        trace_id="f" * 32,
    )


def verified_handoff(
    binding: LineChannelBinding,
    *,
    digest: str = HANDOFF_DIGEST_1,
    capsule_expires_at: datetime = NOW + timedelta(minutes=5),
    provider_deadline: datetime = NOW + timedelta(minutes=5, seconds=30),
) -> VerifiedLineAccountLinkHandoff:
    return VerifiedLineAccountLinkHandoff(
        binding_id=binding.binding_id,
        handoff_digest=digest,
        capsule_expires_at=capsule_expires_at,
        provider_deadline=provider_deadline,
    )


def verified_handoff_issued_at(
    binding: LineChannelBinding,
    *,
    issued_at: datetime,
    digest: str,
) -> VerifiedLineAccountLinkHandoff:
    return verified_handoff(
        binding,
        digest=digest,
        capsule_expires_at=issued_at + timedelta(minutes=5),
        provider_deadline=issued_at + timedelta(seconds=565),
    )


def verified_redirect(
    challenge: LineAccountLinkChallenge,
    binding: LineChannelBinding,
    *,
    digest: str = HANDOFF_DIGEST_1,
    ticket_expires_at: datetime = NOW + timedelta(seconds=60),
) -> VerifiedLineAccountLinkRedirect:
    raw_nonce = challenge.raw_nonce
    return VerifiedLineAccountLinkRedirect(
        link_session_id=challenge.link_session_id,
        binding_id=binding.binding_id,
        handoff_digest=digest,
        raw_nonce=raw_nonce,
        ticket_expires_at=ticket_expires_at,
        official_location=(
            "https://access.line.me/dialog/bot/accountLink?linkToken=fixture-token"
            f"&nonce={raw_nonce}"
        ),
    )


def authorize_redirect(
    link_service: LineAccountLinkService,
    session: Session,
    challenge: LineAccountLinkChallenge,
    binding: LineChannelBinding,
    *,
    digest: str = HANDOFF_DIGEST_1,
    ticket_expires_at: datetime = NOW + timedelta(seconds=60),
) -> None:
    link_service.mark_redirect_committed(
        session,
        redirect=verified_redirect(
            challenge,
            binding,
            digest=digest,
            ticket_expires_at=ticket_expires_at,
        ),
    )


def attach_v2_intent(
    session: Session,
    *,
    context: AIBoxIdentityContext,
    binding: LineChannelBinding,
    challenge: LineAccountLinkChallenge,
    handoff_digest: str = HANDOFF_DIGEST_1,
) -> LineAccountLinkIntent:
    created_at = NOW - timedelta(seconds=10)
    intent = LineAccountLinkIntent(
        tenant_id=context.tenant.tenant_id,
        binding_id=binding.binding_id,
        protocol_version="LINE_ACCOUNT_LINK_V2",
        recovery_generation=7,
        handoff_digest=handoff_digest,
        source_event_digest=hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
        subject_commitment=hashlib.sha256(LINE_USER_1.encode("ascii")).hexdigest(),
        created_at=created_at,
        cta_dispatch_committed_at=created_at,
        activation_expires_at=created_at + timedelta(seconds=3600),
        ready_at=created_at,
        human_expires_at=created_at + timedelta(seconds=3600),
        absolute_not_after=created_at + timedelta(seconds=7893),
        target_user_id=context.user.user_id,
        target_membership_id=context.membership.membership_id,
        reserved_flow_digest=hashlib.sha256(b"v2-flow").hexdigest(),
        attempt_id=uuid.uuid4(),
        reservation_at=created_at + timedelta(seconds=1),
        provider_call_started_at=created_at + timedelta(seconds=2),
        provider_result_accepted_at=created_at + timedelta(seconds=3),
        link_session_id=challenge.link_session_id,
        state="SESSION_COMMITTED",
        state_version=5,
        updated_at=created_at + timedelta(seconds=3),
    )
    session.add(intent)
    session.commit()
    return intent


def run_concurrent_pair(
    left: Callable[[], object],
    right: Callable[[], object],
) -> tuple[object, object]:
    barrier = Barrier(2)

    def run(operation: Callable[[], object]) -> object:
        barrier.wait(timeout=5)
        return operation()

    with ThreadPoolExecutor(max_workers=2) as executor:
        left_future = executor.submit(run, left)
        right_future = executor.submit(run, right)
        return left_future.result(timeout=6), right_future.result(timeout=6)


def test_start_persists_digest_only_and_returns_redacted_challenge() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)

        challenge = service(clock).start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )

        row = session.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.nonce_digest == hashlib.sha256(RAW_NONCE_1.encode()).hexdigest()
        assert row.handoff_digest == HANDOFF_DIGEST_1
        assert row.redirect_committed_at is None
        assert row.expires_at == NOW + timedelta(minutes=5)
        assert challenge.raw_nonce == RAW_NONCE_1
        assert RAW_NONCE_1 not in repr(challenge)
        assert challenge.line_provider_id == "provider-1"
        assert challenge.destination == binding.line_destination
        assert RAW_NONCE_1 not in json.dumps(row.__dict__, default=str)


def test_start_caps_completion_expiry_at_provider_deadline_plus_webhook_grace() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        challenge = service(clock).start(
            session,
            context=context,
            handoff=verified_handoff(
                binding,
                capsule_expires_at=NOW + timedelta(seconds=30),
                provider_deadline=NOW + timedelta(seconds=60),
            ),
        )

        assert challenge.expires_at == NOW + timedelta(seconds=120)
        row = session.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.expires_at == NOW + timedelta(seconds=120)


@pytest.mark.parametrize(
    ("capsule_expires_at", "provider_deadline"),
    [
        (NOW, NOW + timedelta(minutes=5, seconds=30)),
        (NOW + timedelta(seconds=16), NOW + timedelta(seconds=46)),
    ],
)
def test_start_rejects_expired_capsule_or_insufficient_provider_redirect_budget(
    capsule_expires_at: datetime,
    provider_deadline: datetime,
) -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)

        with pytest.raises(LineAccountLinkError) as exc_info:
            service(clock).start(
                session,
                context=context,
                handoff=verified_handoff(
                    binding,
                    capsule_expires_at=capsule_expires_at,
                    provider_deadline=provider_deadline,
                ),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.EXPIRED
        assert (
            session.scalar(select(func.count(LineAccountLinkSession.link_session_id)))
            == 0
        )


def test_redirect_commit_requires_exact_ticket_and_is_one_time() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        redirect = verified_redirect(challenge, binding)

        link_service.mark_redirect_committed(session, redirect=redirect)

        row = session.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.redirect_committed_at == NOW
        with pytest.raises(LineAccountLinkError) as exc_info:
            link_service.mark_redirect_committed(session, redirect=redirect)
        assert exc_info.value.code is LineAccountLinkErrorCode.INVALID_OR_REPLAYED
        session.refresh(row)
        assert row.redirect_committed_at == NOW


def test_v1_redirect_commit_rejects_a_session_owned_by_v2_intent() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        attach_v2_intent(
            session,
            context=context,
            binding=binding,
            challenge=challenge,
        )
        with pytest.raises(LineAccountLinkError) as rejected:
            link_service.mark_redirect_committed(
                session,
                redirect=verified_redirect(challenge, binding),
            )
        assert rejected.value.code is LineAccountLinkErrorCode.INVALID_OR_REPLAYED
        row = session.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.redirect_committed_at is None


def test_signed_completion_locks_and_revalidates_related_v2_intent() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, challenge, binding)
        intent = attach_v2_intent(
            session,
            context=context,
            binding=binding,
            challenge=challenge,
        )
        result = link_service.complete(
            session,
            event=verified_event(challenge.raw_nonce, binding.line_destination),
        )
        assert result.status is LineAccountLinkCompletionStatus.LINKED
        session.refresh(intent)
        assert intent.state == "SESSION_COMMITTED"


def test_signed_completion_rejects_mismatched_related_v2_intent() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, challenge, binding)
        attach_v2_intent(
            session,
            context=context,
            binding=binding,
            challenge=challenge,
            handoff_digest="f" * 64,
        )
        with pytest.raises(LineAccountLinkError) as rejected:
            link_service.complete(
                session,
                event=verified_event(
                    challenge.raw_nonce,
                    binding.line_destination,
                ),
            )
        assert rejected.value.code is LineAccountLinkErrorCode.INVALID_OR_REPLAYED
        row = session.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.status == "PENDING"


@pytest.mark.parametrize(
    "replacement",
    [
        {"link_session_id": uuid.uuid4()},
        {"binding_id": uuid.uuid4()},
        {"handoff_digest": HANDOFF_DIGEST_2},
        {"raw_nonce": RAW_NONCE_2},
    ],
)
def test_redirect_commit_rejects_every_ticket_session_mismatch_without_mutation(
    replacement: dict[str, object],
) -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        values: dict[str, object] = {
            "link_session_id": challenge.link_session_id,
            "binding_id": binding.binding_id,
            "handoff_digest": HANDOFF_DIGEST_1,
            "raw_nonce": challenge.raw_nonce,
            "ticket_expires_at": NOW + timedelta(seconds=60),
            "official_location": (
                "https://access.line.me/dialog/bot/accountLink?linkToken=fixture-token"
                f"&nonce={replacement.get('raw_nonce', challenge.raw_nonce)}"
            ),
        }
        values.update(replacement)

        with pytest.raises(LineAccountLinkError) as exc_info:
            link_service.mark_redirect_committed(
                session,
                redirect=VerifiedLineAccountLinkRedirect(
                    **values  # type: ignore[arg-type]
                ),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.INVALID_OR_REPLAYED
        row = session.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.redirect_committed_at is None


def test_forged_pre_redirect_event_cannot_create_identity_or_event() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        challenge = service(clock).start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )

        with pytest.raises(LineAccountLinkError) as exc_info:
            service(clock).complete(
                session,
                event=verified_event(challenge.raw_nonce, binding.line_destination),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.INVALID_OR_REPLAYED
        assert session.scalar(select(func.count(IdentityLink.identity_link_id))) == 0
        assert session.scalar(select(func.count(Event.event_id))) == 0


@pytest.mark.parametrize("commit_offset", [59, 60])
def test_redirect_commit_accepts_last_whole_second_and_rejects_expiry_equality(
    commit_offset: int,
) -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        clock.value = NOW + timedelta(seconds=commit_offset)

        if commit_offset < 60:
            link_service.mark_redirect_committed(
                session,
                redirect=verified_redirect(challenge, binding),
            )
            row = session.get(LineAccountLinkSession, challenge.link_session_id)
            assert row is not None
            assert row.redirect_committed_at == clock.value
        else:
            with pytest.raises(LineAccountLinkError) as exc_info:
                link_service.mark_redirect_committed(
                    session,
                    redirect=verified_redirect(challenge, binding),
                )
            assert exc_info.value.code is LineAccountLinkErrorCode.EXPIRED
            row = session.get(LineAccountLinkSession, challenge.link_session_id)
            assert row is not None
            assert row.redirect_committed_at is None


@pytest.mark.parametrize("offset_seconds", [-1, 0, 1])
def test_completion_enforces_reserved_session_completion_deadline(
    offset_seconds: int,
) -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(
                binding,
                capsule_expires_at=NOW + timedelta(seconds=30),
                provider_deadline=NOW + timedelta(seconds=60),
            ),
        )
        authorize_redirect(
            link_service,
            session,
            challenge,
            binding,
            ticket_expires_at=NOW + timedelta(seconds=30),
        )
        clock.value = challenge.expires_at + timedelta(seconds=offset_seconds)

        if offset_seconds < 0:
            result = link_service.complete(
                session,
                event=verified_event(challenge.raw_nonce, binding.line_destination),
            )
            assert result.status is LineAccountLinkCompletionStatus.LINKED
            assert session.scalar(select(func.count(Event.event_id))) == 1
        else:
            with pytest.raises(LineAccountLinkError) as exc_info:
                link_service.complete(
                    session,
                    event=verified_event(
                        challenge.raw_nonce,
                        binding.line_destination,
                    ),
                )
            assert exc_info.value.code is LineAccountLinkErrorCode.EXPIRED
            assert (
                session.scalar(select(func.count(IdentityLink.identity_link_id)))
                == 0
            )
            assert session.scalar(select(func.count(Event.event_id))) == 0


def test_start_default_factory_returns_256_bit_urlsafe_challenge() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)

        challenge = LineAccountLinkService(clock=clock).start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )

        assert len(challenge.raw_nonce) == 43
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge.raw_nonce)
        row = session.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert (
            row.nonce_digest
            == hashlib.sha256(challenge.raw_nonce.encode("ascii")).hexdigest()
        )


def test_start_supersedes_only_live_pending_without_redirect_commit() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2)
        first = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        first_row = session.get(LineAccountLinkSession, first.link_session_id)
        assert first_row is not None
        original_expires_at = first_row.expires_at
        original_handoff_digest = first_row.handoff_digest
        original_nonce_digest = first_row.nonce_digest

        second = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding, digest=HANDOFF_DIGEST_2),
        )

        first_row = session.get(LineAccountLinkSession, first.link_session_id)
        assert first_row is not None
        assert first_row.status == "EXPIRED"
        assert first_row.completed_at == clock.value
        assert first_row.expires_at == original_expires_at
        assert first_row.handoff_digest == original_handoff_digest
        assert first_row.nonce_digest == original_nonce_digest
        assert first_row.redirect_committed_at is None
        assert second.raw_nonce == RAW_NONCE_2
        assert second.link_session_id != first.link_session_id
        assert (
            session.scalar(
                select(func.count(LineAccountLinkSession.link_session_id)).where(
                    LineAccountLinkSession.status == "PENDING"
                )
            )
            == 1
        )

        with pytest.raises(LineAccountLinkError) as redirect_info:
            link_service.mark_redirect_committed(
                session,
                redirect=verified_redirect(first, binding),
            )
        assert redirect_info.value.code is LineAccountLinkErrorCode.EXPIRED

        with pytest.raises(LineAccountLinkError) as completion_info:
            link_service.complete(
                session,
                event=verified_event(first.raw_nonce, binding.line_destination),
            )
        assert completion_info.value.code is LineAccountLinkErrorCode.INVALID_OR_REPLAYED
        assert session.scalar(select(func.count(IdentityLink.identity_link_id))) == 0
        assert session.scalar(select(func.count(Event.event_id))) == 0


def test_start_does_not_supersede_live_pending_after_redirect_commit() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2)
        first = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, first, binding)

        with pytest.raises(LineAccountLinkError) as exc_info:
            link_service.start(
                session,
                context=context,
                handoff=verified_handoff(binding, digest=HANDOFF_DIGEST_2),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.PENDING_EXISTS
        first_row = session.get(LineAccountLinkSession, first.link_session_id)
        assert first_row is not None
        assert first_row.status == "PENDING"
        assert first_row.redirect_committed_at == NOW
        assert (
            session.scalar(select(func.count(LineAccountLinkSession.link_session_id)))
            == 1
        )


def test_start_supersession_rolls_back_old_pending_when_new_nonce_is_invalid() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        first = service(clock, RAW_NONCE_1).start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )

        with pytest.raises(LineAccountLinkError) as exc_info:
            service(clock, "invalid nonce").start(
                session,
                context=context,
                handoff=verified_handoff(binding, digest=HANDOFF_DIGEST_2),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.PERSISTENCE

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as verification:
        first_row = verification.get(LineAccountLinkSession, first.link_session_id)
        assert first_row is not None
        assert first_row.status == "PENDING"
        assert first_row.completed_at is None
        assert first_row.redirect_committed_at is None
        assert (
            verification.scalar(
                select(func.count(LineAccountLinkSession.link_session_id))
            )
            == 1
        )


def test_concurrent_fresh_confirms_leave_exactly_one_pending_session() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        original = service(clock, RAW_NONCE_1).start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )

    handoffs = (
        verified_handoff(binding, digest=HANDOFF_DIGEST_2),
        verified_handoff(
            binding,
            digest=hashlib.sha256(b"handoff-3").hexdigest(),
        ),
    )
    nonces = (RAW_NONCE_2, "C" * 43)

    def restart(index: int) -> LineAccountLinkChallenge:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as worker:
            return service(clock, nonces[index]).start(
                worker,
                context=context,
                handoff=handoffs[index],
            )

    results = run_concurrent_pair(lambda: restart(0), lambda: restart(1))

    assert all(isinstance(result, LineAccountLinkChallenge) for result in results)
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as verification:
        rows = verification.scalars(
            select(LineAccountLinkSession).order_by(LineAccountLinkSession.created_at)
        ).all()
        assert len(rows) == 3
        assert sum(row.status == "PENDING" for row in rows) == 1
        assert sum(row.status == "EXPIRED" for row in rows) == 2
        original_row = verification.get(
            LineAccountLinkSession,
            original.link_session_id,
        )
        assert original_row is not None
        assert original_row.status == "EXPIRED"
        assert all(
            row.redirect_committed_at is None
            for row in rows
            if row.status == "EXPIRED"
        )


def test_handoff_digest_rejects_other_users_and_survives_expiry() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, other_user = seed_context(session)
        other_membership = TenantMembership(
            tenant_id=context.tenant.tenant_id,
            user_id=other_user.user_id,
            membership_status="ACTIVE",
        )
        session.add(other_membership)
        session.commit()
        other_context = AIBoxIdentityContext(
            external_identity=ExternalIdentity(
                provider="KEYCLOAK",
                issuer="https://identity.example.test/realms/aibox",
                subject="user-b",
                username="user-b",
                email=None,
                assurance="STANDARD",
            ),
            user=other_user,
            membership=other_membership,
            tenant=context.tenant,
            roles=[],
        )
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2)
        first = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )

        with pytest.raises(LineAccountLinkError) as same_user_info:
            link_service.start(
                session,
                context=context,
                handoff=verified_handoff(binding),
            )
        assert (
            same_user_info.value.code
            is LineAccountLinkErrorCode.INVALID_OR_REPLAYED
        )

        with pytest.raises(LineAccountLinkError) as other_user_info:
            link_service.start(
                session,
                context=other_context,
                handoff=verified_handoff(binding),
            )
        assert (
            other_user_info.value.code
            is LineAccountLinkErrorCode.INVALID_OR_REPLAYED
        )

        clock.value = first.expires_at + timedelta(seconds=1)
        with pytest.raises(LineAccountLinkError) as retained_info:
            link_service.start(
                session,
                context=other_context,
                handoff=verified_handoff(
                    binding,
                    capsule_expires_at=clock.value + timedelta(minutes=5),
                    provider_deadline=clock.value
                    + timedelta(minutes=5, seconds=30),
                ),
            )
        assert retained_info.value.code is LineAccountLinkErrorCode.INVALID_OR_REPLAYED
        assert (
            session.scalar(select(func.count(LineAccountLinkSession.link_session_id)))
            == 1
        )


def test_concurrent_same_handoff_claims_create_exactly_one_session() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, other_user = seed_context(session)
        other_membership = TenantMembership(
            tenant_id=context.tenant.tenant_id,
            user_id=other_user.user_id,
            membership_status="ACTIVE",
        )
        session.add(other_membership)
        session.commit()
        other_context = AIBoxIdentityContext(
            external_identity=ExternalIdentity(
                provider="KEYCLOAK",
                issuer="https://identity.example.test/realms/aibox",
                subject="user-b",
                username="user-b",
                email=None,
                assurance="STANDARD",
            ),
            user=other_user,
            membership=other_membership,
            tenant=context.tenant,
            roles=[],
        )
        handoff = verified_handoff(binding)

    barrier = Barrier(2)

    def claim(
        claim_context: AIBoxIdentityContext,
        raw_nonce: str,
    ) -> LineAccountLinkChallenge | tuple[LineAccountLinkErrorCode, str, str]:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as worker:
            barrier.wait(timeout=5)
            try:
                return service(clock, raw_nonce).start(
                    worker,
                    context=claim_context,
                    handoff=handoff,
                )
            except LineAccountLinkError as exc:
                return exc.code, str(exc), repr(exc)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                lambda args: claim(*args),
                ((context, RAW_NONCE_1), (other_context, RAW_NONCE_2)),
            )
        )

    challenges = [
        result for result in results if isinstance(result, LineAccountLinkChallenge)
    ]
    failures = [
        result for result in results if not isinstance(result, LineAccountLinkChallenge)
    ]
    assert len(challenges) == 1
    assert failures == [
        (
            LineAccountLinkErrorCode.INVALID_OR_REPLAYED,
            "Account link result is invalid.",
            "LineAccountLinkError('Account link result is invalid.')",
        )
    ]
    rejected_text = json.dumps(failures, default=str)
    assert HANDOFF_DIGEST_1 not in rejected_text
    assert str(context.user.user_id) not in rejected_text
    assert str(other_context.user.user_id) not in rejected_text
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as verification:
        rows = verification.scalars(select(LineAccountLinkSession)).all()
        assert len(rows) == 1
        assert rows[0].handoff_digest == HANDOFF_DIGEST_1


def test_start_and_complete_follow_canonical_lock_order_without_deadlock() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        handoff = verified_handoff(binding)
        challenge = service(clock).start(
            session,
            context=context,
            handoff=handoff,
        )
        authorize_redirect(service(clock), session, challenge, binding)
        destination = binding.line_destination

    def start_again() -> tuple[str, LineAccountLinkErrorCode]:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as worker:
            with pytest.raises(LineAccountLinkError) as exc_info:
                service(clock, RAW_NONCE_2).start(
                    worker,
                    context=context,
                    handoff=handoff,
                )
            return "start", exc_info.value.code

    def complete() -> tuple[str, LineAccountLinkCompletionStatus]:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as worker:
            result = service(clock).complete(
                worker,
                event=verified_event(challenge.raw_nonce, destination),
            )
            return "complete", result.status

    results = run_concurrent_pair(start_again, complete)

    assert set(results) == {
        ("start", LineAccountLinkErrorCode.INVALID_OR_REPLAYED),
        ("complete", LineAccountLinkCompletionStatus.LINKED),
    }
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as verification:
        row = verification.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.status == "CONSUMED"
        assert (
            verification.scalar(select(func.count(IdentityLink.identity_link_id)))
            == 1
        )
        assert verification.scalar(select(func.count(Event.event_id))) == 1


def test_start_and_redirect_follow_canonical_lock_order_without_deadlock() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        handoff = verified_handoff(binding)
        challenge = service(clock).start(
            session,
            context=context,
            handoff=handoff,
        )
        redirect = verified_redirect(challenge, binding)

    def start_again() -> tuple[str, LineAccountLinkErrorCode]:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as worker:
            with pytest.raises(LineAccountLinkError) as exc_info:
                service(clock, RAW_NONCE_2).start(
                    worker,
                    context=context,
                    handoff=handoff,
                )
            return "start", exc_info.value.code

    def mark_redirect() -> tuple[str, str]:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as worker:
            service(clock).mark_redirect_committed(worker, redirect=redirect)
            return "redirect", "COMMITTED"

    results = run_concurrent_pair(start_again, mark_redirect)

    assert set(results) == {
        ("start", LineAccountLinkErrorCode.INVALID_OR_REPLAYED),
        ("redirect", "COMMITTED"),
    }
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as verification:
        row = verification.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.status == "PENDING"
        assert row.redirect_committed_at == NOW
        assert verification.scalar(select(func.count(Event.event_id))) == 0


def test_redirect_and_complete_follow_canonical_lock_order_without_deadlock() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        challenge = service(clock).start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        redirect = verified_redirect(challenge, binding)
        destination = binding.line_destination

    def mark_redirect() -> tuple[str, str]:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as worker:
            service(clock).mark_redirect_committed(worker, redirect=redirect)
            return "redirect", "COMMITTED"

    def complete() -> tuple[str, object]:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as worker:
            try:
                result = service(clock).complete(
                    worker,
                    event=verified_event(challenge.raw_nonce, destination),
                )
            except LineAccountLinkError as exc:
                return "complete", exc.code
            return "complete", result.status

    results = run_concurrent_pair(mark_redirect, complete)

    assert ("redirect", "COMMITTED") in results
    complete_result = next(result for result in results if result[0] == "complete")
    assert complete_result[1] in {
        LineAccountLinkCompletionStatus.LINKED,
        LineAccountLinkErrorCode.INVALID_OR_REPLAYED,
    }
    if complete_result[1] is LineAccountLinkErrorCode.INVALID_OR_REPLAYED:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as retry:
            result = service(clock).complete(
                retry,
                event=verified_event(challenge.raw_nonce, destination),
            )
            assert result.status is LineAccountLinkCompletionStatus.LINKED

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as verification:
        row = verification.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.status == "CONSUMED"
        assert (
            verification.scalar(select(func.count(IdentityLink.identity_link_id)))
            == 1
        )
        assert verification.scalar(select(func.count(Event.event_id))) == 1


def test_unique_handoff_backstop_rolls_back_losing_cross_context_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        first_context, first_binding, _other_user = seed_context(
            session,
            provider_id="provider-1",
        )
        second_context, second_binding, _other_user = seed_context(
            session,
            provider_id="provider-2",
            destination_index=2,
        )
        first_handoff = verified_handoff(first_binding)
        second_handoff = verified_handoff(second_binding)

    monkeypatch.setattr(
        line_account_link_service_module,
        "_lock_handoff_digest",
        lambda _db, _digest: None,
    )
    insert_barrier = Barrier(2)

    def claim(
        context: AIBoxIdentityContext,
        handoff: VerifiedLineAccountLinkHandoff,
        raw_nonce: str,
    ) -> tuple[str, object, object]:
        def synchronized_nonce(_byte_count: int) -> str:
            insert_barrier.wait(timeout=5)
            return raw_nonce

        with Session(ENGINE, autoflush=False, expire_on_commit=False) as worker:
            link_service = LineAccountLinkService(
                clock=clock,
                nonce_factory=synchronized_nonce,
            )
            try:
                challenge = link_service.start(
                    worker,
                    context=context,
                    handoff=handoff,
                )
            except LineAccountLinkError as exc:
                reusable = worker.scalar(select(1))
                return "error", exc.code, (str(exc), reusable)
            reusable = worker.scalar(select(1))
            return "created", challenge.link_session_id, reusable

    results = run_concurrent_pair(
        lambda: claim(first_context, first_handoff, RAW_NONCE_1),
        lambda: claim(second_context, second_handoff, RAW_NONCE_2),
    )

    created = [result for result in results if result[0] == "created"]
    rejected = [result for result in results if result[0] == "error"]
    assert len(created) == 1
    assert created[0][2] == 1
    assert rejected == [
        (
            "error",
            LineAccountLinkErrorCode.INVALID_OR_REPLAYED,
            ("Account link result is invalid.", 1),
        )
    ]
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as verification:
        rows = verification.scalars(select(LineAccountLinkSession)).all()
        assert len(rows) == 1
        assert rows[0].handoff_digest == HANDOFF_DIGEST_1
        assert (
            verification.scalar(select(func.count(IdentityLink.identity_link_id)))
            == 0
        )
        assert verification.scalar(select(func.count(Event.event_id))) == 0


def test_start_rechecks_capsule_expiry_after_waiting_for_handoff_lock() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        handoff = verified_handoff(
            binding,
            capsule_expires_at=NOW + timedelta(seconds=5),
            provider_deadline=NOW + timedelta(seconds=60),
        )

    lock_id = _advisory_lock_id("HandoffDigest", handoff.handoff_digest)
    worker_started = ThreadEvent()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as locker:
        locker.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": lock_id},
        )

        def start_after_lock() -> LineAccountLinkErrorCode:
            with Session(ENGINE, autoflush=False, expire_on_commit=False) as worker:
                worker_started.set()
                with pytest.raises(LineAccountLinkError) as exc_info:
                    service(clock).start(
                        worker,
                        context=context,
                        handoff=handoff,
                    )
                return exc_info.value.code

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(start_after_lock)
            assert worker_started.wait(timeout=5)
            time.sleep(0.2)
            assert not future.done()
            clock.value = handoff.capsule_expires_at
            locker.commit()
            assert future.result(timeout=5) is LineAccountLinkErrorCode.EXPIRED

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as verification:
        assert (
            verification.scalar(
                select(func.count(LineAccountLinkSession.link_session_id))
            )
            == 0
        )


def test_redirect_rechecks_ticket_expiry_after_waiting_for_handoff_lock() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        challenge = service(clock).start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        ticket_expires_at = NOW + timedelta(seconds=5)
        redirect = verified_redirect(
            challenge,
            binding,
            ticket_expires_at=ticket_expires_at,
        )

    lock_id = _advisory_lock_id("HandoffDigest", HANDOFF_DIGEST_1)
    worker_started = ThreadEvent()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as locker:
        locker.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": lock_id},
        )

        def redirect_after_lock() -> LineAccountLinkErrorCode:
            with Session(ENGINE, autoflush=False, expire_on_commit=False) as worker:
                worker_started.set()
                with pytest.raises(LineAccountLinkError) as exc_info:
                    service(clock).mark_redirect_committed(
                        worker,
                        redirect=redirect,
                    )
                return exc_info.value.code

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(redirect_after_lock)
            assert worker_started.wait(timeout=5)
            time.sleep(0.2)
            assert not future.done()
            clock.value = ticket_expires_at
            locker.commit()
            assert future.result(timeout=5) is LineAccountLinkErrorCode.EXPIRED

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as verification:
        row = verification.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.status == "PENDING"
        assert row.redirect_committed_at is None
        assert verification.scalar(select(func.count(Event.event_id))) == 0


def test_start_rechecks_active_context_and_same_tenant_binding() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        context.membership.membership_status = "DISABLED"
        session.commit()

        with pytest.raises(LineAccountLinkError) as exc_info:
            service(clock).start(
                session,
                context=context,
                handoff=verified_handoff(binding),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.INACTIVE_CONTEXT
        assert (
            session.scalar(select(func.count(LineAccountLinkSession.link_session_id)))
            == 0
        )


def test_start_does_not_resolve_another_tenants_binding() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, _binding, _other_user = seed_context(session)
        other_tenant = Tenant(name="Tenant B", status="ACTIVE")
        session.add(other_tenant)
        session.flush()
        other_binding = LineChannelBinding(
            tenant_id=other_tenant.tenant_id,
            line_provider_id="provider-2",
            line_channel_id="channel-2",
            line_destination=f"U{2:032x}",
            channel_secret_ref=_secret(
                session,
                other_tenant.tenant_id,
                "LINE_CHANNEL_SECRET",
            ),
            channel_access_token_ref=_secret(
                session,
                other_tenant.tenant_id,
                "LINE_CHANNEL_ACCESS_TOKEN",
            ),
            status="ACTIVE",
            last_validated_at=NOW,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(other_binding)
        session.commit()

        with pytest.raises(LineAccountLinkError) as exc_info:
            service(clock).start(
                session,
                context=context,
                handoff=verified_handoff(other_binding),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.NOT_FOUND
        assert (
            session.scalar(select(func.count(LineAccountLinkSession.link_session_id)))
            == 0
        )


def test_complete_success_is_atomic_idempotent_and_event_safe() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(
            session,
            provider_id="provider:tw/1",
        )
        challenge = service(clock).start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        event = verified_event(challenge.raw_nonce, binding.line_destination)
        link_service = service(clock)
        authorize_redirect(link_service, session, challenge, binding)

        first = link_service.complete(session, event=event)
        duplicate = link_service.complete(session, event=event)

        assert first.status is LineAccountLinkCompletionStatus.LINKED
        assert first.idempotent is False
        assert first.linked_account_display_name == context.user.primary_display_name
        assert context.user.primary_display_name not in repr(first)
        assert duplicate.status is LineAccountLinkCompletionStatus.LINKED
        assert duplicate.idempotent is True
        assert duplicate.linked_account_display_name is None
        assert duplicate.identity_link_id == first.identity_link_id
        identity = session.get(IdentityLink, first.identity_link_id)
        assert identity is not None
        assert identity.user_id == context.user.user_id
        assert identity.provider == "LINE"
        assert identity.issuer == "line:provider:provider%3Atw%2F1"
        assert identity.provider_subject == LINE_USER_1
        assert identity.provider_tenant_or_org_id == "provider:tw/1"
        assert identity.assurance_capability == "STANDARD"
        assert identity.metadata_json == {}
        events = session.scalars(select(Event)).all()
        assert len(events) == 1
        stored_event = events[0]
        assert stored_event.event_type == "identity.linked"
        assert stored_event.actor_type == "USER"
        assert stored_event.actor_id == context.user.user_id
        assert stored_event.resource_type == "identity_link"
        serialized = json.dumps(stored_event.payload, sort_keys=True)
        for secret_value in (
            challenge.raw_nonce,
            LINE_USER_1,
            binding.line_destination,
        ):
            assert secret_value not in serialized


def test_cleanup_waits_for_grace_and_stays_within_tenant_binding() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        challenge = service(clock).start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        row = session.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        row.status = "EXPIRED"
        row.completed_at = NOW + timedelta(seconds=1)
        row.expires_at = NOW + timedelta(seconds=1)
        session.commit()

        clock.value = NOW + timedelta(seconds=5)
        assert service(clock).cleanup_expired_sessions(
            session,
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            limit=100,
        ) == 0
        assert session.get(LineAccountLinkSession, challenge.link_session_id) is not None

        clock.value = NOW + timedelta(seconds=6)
        assert service(clock).cleanup_expired_sessions(
            session,
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            limit=100,
        ) == 1
        assert session.get(LineAccountLinkSession, challenge.link_session_id) is None


def test_v1_cleanup_excludes_every_session_referenced_by_v2_intent() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        challenge = service(clock).start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        row = session.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        row.status = "EXPIRED"
        row.completed_at = NOW + timedelta(seconds=1)
        row.expires_at = NOW + timedelta(seconds=1)
        created_at = NOW - timedelta(seconds=2)
        intent = LineAccountLinkIntent(
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            protocol_version="LINE_ACCOUNT_LINK_V2",
            recovery_generation=7,
            handoff_digest=row.handoff_digest,
            source_event_digest="a" * 64,
            subject_commitment="b" * 64,
            created_at=created_at,
            cta_dispatch_committed_at=created_at,
            activation_expires_at=created_at + timedelta(seconds=3600),
            ready_at=created_at,
            human_expires_at=created_at + timedelta(seconds=3600),
            absolute_not_after=created_at + timedelta(seconds=7893),
            target_user_id=context.user.user_id,
            target_membership_id=context.membership.membership_id,
            reserved_flow_digest="c" * 64,
            attempt_id=uuid.uuid4(),
            reservation_at=created_at,
            provider_call_started_at=created_at,
            provider_result_accepted_at=created_at,
            link_session_id=row.link_session_id,
            state="SESSION_COMMITTED",
            state_version=5,
            updated_at=created_at,
        )
        session.add(intent)
        session.commit()

        clock.value = NOW + timedelta(seconds=10)
        assert service(clock).cleanup_expired_sessions(
            session,
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            limit=100,
        ) == 0
        assert session.get(LineAccountLinkSession, row.link_session_id) is not None


def test_v1_cleanup_conservatively_excludes_terminal_v2_handoff_match() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        challenge = service(clock).start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        row = session.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        row.status = "EXPIRED"
        row.completed_at = NOW + timedelta(seconds=1)
        row.expires_at = NOW + timedelta(seconds=1)
        created_at = NOW - timedelta(seconds=2)
        session.add(
            LineAccountLinkIntent(
                tenant_id=context.tenant.tenant_id,
                binding_id=binding.binding_id,
                protocol_version="LINE_ACCOUNT_LINK_V2",
                recovery_generation=7,
                handoff_digest=row.handoff_digest,
                source_event_digest="a" * 64,
                subject_commitment="b" * 64,
                created_at=created_at,
                cta_dispatch_committed_at=created_at,
                activation_expires_at=created_at + timedelta(seconds=3600),
                ready_at=created_at,
                human_expires_at=created_at + timedelta(seconds=3600),
                absolute_not_after=created_at + timedelta(seconds=7893),
                target_user_id=context.user.user_id,
                target_membership_id=context.membership.membership_id,
                reserved_flow_digest="c" * 64,
                attempt_id=uuid.uuid4(),
                reservation_at=created_at,
                provider_call_started_at=created_at,
                provider_result_accepted_at=None,
                link_session_id=None,
                state="EXPIRED",
                state_version=6,
                reason_code="COMPLETION_SESSION_EXPIRED",
                updated_at=created_at,
            )
        )
        session.commit()

        clock.value = NOW + timedelta(seconds=10)
        assert service(clock).cleanup_expired_sessions(
            session,
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            limit=100,
        ) == 0
        assert session.get(LineAccountLinkSession, row.link_session_id) is not None


def test_cleanup_query_checks_direct_and_scoped_v2_handoff_references() -> None:
    source = inspect.getsource(LineAccountLinkService.cleanup_expired_sessions)
    assert "LineAccountLinkIntent.link_session_id" in source
    assert "LineAccountLinkIntent.protocol_version" in source
    assert "LineAccountLinkIntent.tenant_id" in source
    assert "LineAccountLinkIntent.binding_id" in source
    assert "LineAccountLinkIntent.handoff_digest" in source


def test_cleanup_limit_continues_without_touching_other_scope_or_pregrace() -> None:
    clock = MutableClock(NOW + timedelta(seconds=6))
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        other_binding = LineChannelBinding(
            tenant_id=context.tenant.tenant_id,
            line_provider_id="provider-other-binding",
            line_channel_id="channel-other-binding",
            line_destination=f"U{999:032x}",
            channel_secret_ref=_secret(
                session,
                context.tenant.tenant_id,
                "LINE_CHANNEL_SECRET",
            ),
            channel_access_token_ref=_secret(
                session,
                context.tenant.tenant_id,
                "LINE_CHANNEL_ACCESS_TOKEN",
            ),
            status="ACTIVE",
            last_validated_at=NOW,
            created_at=NOW,
            updated_at=NOW,
        )
        session.add(other_binding)
        session.flush()
        other_context, other_tenant_binding, _ = seed_context(
            session,
            provider_id="provider-other-tenant",
            destination_index=998,
        )

        def expired_row(
            *,
            row_index: int,
            row_context: AIBoxIdentityContext,
            row_binding: LineChannelBinding,
            expires_at: datetime,
        ) -> LineAccountLinkSession:
            return LineAccountLinkSession(
                tenant_id=row_context.tenant.tenant_id,
                binding_id=row_binding.binding_id,
                membership_id=row_context.membership.membership_id,
                user_id=row_context.user.user_id,
                nonce_digest=f"{row_index:064x}",
                handoff_digest=f"{row_index + 10_000:064x}",
                status="EXPIRED",
                expires_at=expires_at,
                completed_at=expires_at,
                created_at=NOW,
                updated_at=expires_at,
            )

        target_rows = [
            expired_row(
                row_index=index,
                row_context=context,
                row_binding=binding,
                expires_at=NOW + timedelta(seconds=1),
            )
            for index in range(1, 102)
        ]
        pregrace = expired_row(
            row_index=1_000,
            row_context=context,
            row_binding=binding,
            expires_at=NOW + timedelta(seconds=2),
        )
        other_binding_row = expired_row(
            row_index=2_000,
            row_context=context,
            row_binding=other_binding,
            expires_at=NOW + timedelta(seconds=1),
        )
        other_tenant_row = expired_row(
            row_index=3_000,
            row_context=other_context,
            row_binding=other_tenant_binding,
            expires_at=NOW + timedelta(seconds=1),
        )
        session.add_all(
            [*target_rows, pregrace, other_binding_row, other_tenant_row]
        )
        session.commit()

        cleanup = service(clock)
        assert cleanup.cleanup_expired_sessions(
            session,
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            limit=100,
        ) == 100
        assert session.get(LineAccountLinkSession, pregrace.link_session_id) is not None
        assert (
            session.get(LineAccountLinkSession, other_binding_row.link_session_id)
            is not None
        )
        assert (
            session.get(LineAccountLinkSession, other_tenant_row.link_session_id)
            is not None
        )
        assert session.scalar(
            select(func.count(LineAccountLinkSession.link_session_id)).where(
                LineAccountLinkSession.tenant_id == context.tenant.tenant_id,
                LineAccountLinkSession.binding_id == binding.binding_id,
                LineAccountLinkSession.expires_at
                <= clock.value - timedelta(seconds=5),
            )
        ) == 1

        assert cleanup.cleanup_expired_sessions(
            session,
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            limit=100,
        ) == 1
        assert session.get(LineAccountLinkSession, pregrace.link_session_id) is not None
        assert (
            session.get(LineAccountLinkSession, other_binding_row.link_session_id)
            is not None
        )
        assert (
            session.get(LineAccountLinkSession, other_tenant_row.link_session_id)
            is not None
        )


def test_subject_status_and_self_revoke_use_durable_link_event_authority() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        assert link_service.line_subject_status(
            session,
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            line_provider_id=binding.line_provider_id,
            line_user_id=LINE_USER_1,
        ) == "UNLINKED"

        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, challenge, binding)
        completion = link_service.complete(
            session,
            event=verified_event(challenge.raw_nonce, binding.line_destination),
        )
        active_state = link_service.line_subject_link_state(
            session,
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            line_provider_id=binding.line_provider_id,
            line_user_id=LINE_USER_1,
        )
        assert active_state.status == "ACTIVE"
        assert (
            active_state.linked_account_display_name
            == context.user.primary_display_name
        )
        assert link_service.line_subject_status(
            session,
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            line_provider_id=binding.line_provider_id,
            line_user_id=LINE_USER_1,
        ) == "ACTIVE"
        assert link_service.self_line_link_status(session, context=context) is True

        assert link_service.revoke_self_line_link(session, context=context) is True
        assert link_service.revoke_self_line_link(session, context=context) is False
        revoked_state = link_service.line_subject_link_state(
            session,
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            line_provider_id=binding.line_provider_id,
            line_user_id=LINE_USER_1,
        )
        assert revoked_state.status == "REVOKED_REBIND_ELIGIBLE"
        assert revoked_state.linked_account_display_name is None
        assert link_service.line_subject_status(
            session,
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            line_provider_id=binding.line_provider_id,
            line_user_id=LINE_USER_1,
        ) == "REVOKED_REBIND_ELIGIBLE"
        identity = session.get(IdentityLink, completion.identity_link_id)
        assert identity is not None
        assert identity.status == "REVOKED"
        assert identity.revoked_at == NOW
        revoke_events = list(
            session.scalars(select(Event).where(Event.event_type == "identity.link_revoked"))
        )
        assert len(revoke_events) == 1
        linked_event = session.scalar(
            select(Event).where(Event.event_type == "identity.linked")
        )
        assert linked_event is not None
        assert revoke_events[0].schema_version == "2"
        assert revoke_events[0].payload["prior_authority_event_id"] == str(
            linked_event.event_id
        )
        assert "linked_event_id" not in revoke_events[0].payload
        serialized = json.dumps(revoke_events[0].payload, sort_keys=True)
        assert LINE_USER_1 not in serialized


def test_same_user_rebind_reactivates_stable_identity_and_emits_rebound_v1() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2)
        first_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, first_challenge, binding)
        first = link_service.complete(
            session,
            event=verified_event(first_challenge.raw_nonce, binding.line_destination),
        )
        identity = session.get(IdentityLink, first.identity_link_id)
        assert identity is not None
        stable_id = identity.identity_link_id
        stable_linked_at = identity.linked_at
        membership_snapshot = (
            context.membership.user_id,
            context.membership.membership_status,
            session.scalar(select(func.count(MembershipRole.role_id))),
            session.scalar(select(func.count(KnowledgeAclEntry.acl_entry_id))),
        )

        assert link_service.revoke_self_line_link(session, context=context) is True
        revoked = session.scalar(
            select(Event).where(Event.event_type == "identity.link_revoked")
        )
        assert revoked is not None

        clock.value = NOW + timedelta(seconds=1)
        second_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff_issued_at(
                binding,
                issued_at=clock.value,
                digest=HANDOFF_DIGEST_2,
            ),
        )
        authorize_redirect(
            link_service,
            session,
            second_challenge,
            binding,
            digest=HANDOFF_DIGEST_2,
        )
        rebound = link_service.complete(
            session,
            event=verified_event(second_challenge.raw_nonce, binding.line_destination),
        )
        duplicate = link_service.complete(
            session,
            event=verified_event(second_challenge.raw_nonce, binding.line_destination),
        )

        session.refresh(identity)
        assert rebound.identity_link_id == stable_id
        assert rebound.idempotent is False
        assert rebound.linked_account_display_name == context.user.primary_display_name
        assert duplicate.identity_link_id == stable_id
        assert duplicate.idempotent is True
        assert duplicate.linked_account_display_name is None
        assert identity.identity_link_id == stable_id
        assert identity.user_id == context.user.user_id
        assert identity.linked_at == stable_linked_at
        assert identity.status == "ACTIVE"
        assert identity.revoked_at is None
        assert session.scalar(select(func.count(IdentityLink.identity_link_id))) == 1
        rebound_events = list(
            session.scalars(
                select(Event).where(Event.event_type == "identity.link_rebound")
            )
        )
        assert len(rebound_events) == 1
        assert rebound_events[0].schema_version == "1"
        assert rebound_events[0].payload == {
            "binding_id": str(binding.binding_id),
            "membership_id": str(context.membership.membership_id),
            "prior_authority_event_id": str(revoked.event_id),
            "result": "REBOUND",
        }
        assert membership_snapshot == (
            context.membership.user_id,
            context.membership.membership_status,
            session.scalar(select(func.count(MembershipRole.role_id))),
            session.scalar(select(func.count(KnowledgeAclEntry.acl_entry_id))),
        )
        serialized = json.dumps(rebound_events[0].payload, sort_keys=True)
        for forbidden in (
            LINE_USER_1,
            second_challenge.raw_nonce,
            hashlib.sha256(second_challenge.raw_nonce.encode("ascii")).hexdigest(),
            HANDOFF_DIGEST_2,
        ):
            assert forbidden not in serialized


def test_revoked_line_subject_can_rebind_to_a_different_active_user() -> None:
    """A deliberately revoked subject may be explicitly claimed by another user."""
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, other_user = seed_context(session)
        other_membership = TenantMembership(
            tenant_id=context.tenant.tenant_id,
            user_id=other_user.user_id,
            membership_status="ACTIVE",
        )
        session.add(other_membership)
        session.commit()
        other_context = AIBoxIdentityContext(
            external_identity=ExternalIdentity(
                provider="KEYCLOAK",
                issuer="https://identity.example.test/realms/aibox",
                subject="user-b",
                username="user-b",
                email=None,
                assurance="STANDARD",
            ),
            user=other_user,
            membership=other_membership,
            tenant=context.tenant,
            roles=[],
        )
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2, "C" * 43)

        first_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, first_challenge, binding)
        first = link_service.complete(
            session,
            event=verified_event(first_challenge.raw_nonce, binding.line_destination),
        )
        assert link_service.revoke_self_line_link(session, context=context) is True

        clock.value = NOW + timedelta(seconds=1)
        second_challenge = link_service.start(
            session,
            context=other_context,
            handoff=verified_handoff_issued_at(
                binding,
                issued_at=clock.value,
                digest=HANDOFF_DIGEST_2,
            ),
        )
        authorize_redirect(
            link_service,
            session,
            second_challenge,
            binding,
            digest=HANDOFF_DIGEST_2,
        )
        rebound = link_service.complete(
            session,
            event=verified_event(second_challenge.raw_nonce, binding.line_destination),
        )

        assert rebound.status is LineAccountLinkCompletionStatus.LINKED
        assert rebound.identity_link_id == first.identity_link_id
        assert rebound.idempotent is False
        session.refresh(session.get(IdentityLink, first.identity_link_id))
        identity = session.get(IdentityLink, first.identity_link_id)
        assert identity is not None
        assert identity.user_id == other_user.user_id
        assert identity.status == "ACTIVE"
        assert identity.revoked_at is None
        assert session.scalar(select(func.count(IdentityLink.identity_link_id))) == 1
        rebound_event = session.scalar(
            select(Event)
            .where(Event.event_type == "identity.link_rebound")
            .order_by(Event.occurred_at.desc())
        )
        assert rebound_event is not None
        assert rebound_event.schema_version == "2"
        assert rebound_event.actor_id == other_user.user_id
        assert rebound_event.payload["prior_user_id"] == str(context.user.user_id)
        assert rebound_event.payload["membership_id"] == str(other_membership.membership_id)

        assert link_service.revoke_self_line_link(session, context=other_context) is True
        clock.value = NOW + timedelta(seconds=2)
        third_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff_issued_at(
                binding,
                issued_at=clock.value,
                digest=HANDOFF_DIGEST_3,
            ),
        )
        authorize_redirect(
            link_service,
            session,
            third_challenge,
            binding,
            digest=HANDOFF_DIGEST_3,
        )
        rebound_back = link_service.complete(
            session,
            event=verified_event(third_challenge.raw_nonce, binding.line_destination),
        )
        identity = session.get(IdentityLink, rebound_back.identity_link_id)
        assert identity is not None
        assert identity.user_id == context.user.user_id
        assert identity.status == "ACTIVE"
        assert session.scalar(select(func.count(IdentityLink.identity_link_id))) == 1


def test_rebind_rejects_handoff_issued_before_current_revoke() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2, "C" * 43)
        first_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, first_challenge, binding)
        first = link_service.complete(
            session,
            event=verified_event(first_challenge.raw_nonce, binding.line_destination),
        )
        assert link_service.revoke_self_line_link(session, context=context) is True

        old_handoff = verified_handoff_issued_at(
            binding,
            issued_at=NOW + timedelta(seconds=1),
            digest=HANDOFF_DIGEST_2,
        )
        clock.value = NOW + timedelta(seconds=2)
        fresh_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff_issued_at(
                binding,
                issued_at=clock.value,
                digest=HANDOFF_DIGEST_3,
            ),
        )
        authorize_redirect(
            link_service,
            session,
            fresh_challenge,
            binding,
            digest=HANDOFF_DIGEST_3,
        )
        rebound = link_service.complete(
            session,
            event=verified_event(fresh_challenge.raw_nonce, binding.line_destination),
        )
        assert rebound.identity_link_id == first.identity_link_id

        clock.value = NOW + timedelta(seconds=3)
        assert link_service.revoke_self_line_link(session, context=context) is True
        sessions_before = session.scalar(
            select(func.count(LineAccountLinkSession.link_session_id))
        )
        rebound_events_before = session.scalar(
            select(func.count(Event.event_id)).where(
                Event.event_type == "identity.link_rebound"
            )
        )

        with pytest.raises(LineAccountLinkError) as exc_info:
            link_service.start(session, context=context, handoff=old_handoff)

        assert exc_info.value.code is LineAccountLinkErrorCode.AUTHORITY_CONFLICT
        identity = session.get(IdentityLink, first.identity_link_id)
        assert identity is not None and identity.status == "REVOKED"
        assert session.scalar(
            select(func.count(LineAccountLinkSession.link_session_id))
        ) == sessions_before
        assert session.scalar(
            select(func.count(Event.event_id)).where(
                Event.event_type == "identity.link_rebound"
            )
        ) == rebound_events_before


def test_pending_session_created_before_later_revoke_cannot_rebound() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2)
        first_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, first_challenge, binding)
        first = link_service.complete(
            session,
            event=verified_event(first_challenge.raw_nonce, binding.line_destination),
        )

        clock.value = NOW + timedelta(seconds=1)
        assert link_service.revoke_self_line_link(session, context=context) is True
        first_revoke = session.scalar(
            select(Event).where(Event.event_type == "identity.link_revoked")
        )
        assert first_revoke is not None

        clock.value = NOW + timedelta(seconds=2)
        pending = link_service.start(
            session,
            context=context,
            handoff=verified_handoff_issued_at(
                binding,
                issued_at=clock.value,
                digest=HANDOFF_DIGEST_2,
            ),
        )
        authorize_redirect(
            link_service,
            session,
            pending,
            binding,
            digest=HANDOFF_DIGEST_2,
        )

        clock.value = NOW + timedelta(seconds=3)
        identity = session.get(IdentityLink, first.identity_link_id)
        assert identity is not None
        identity.status = "ACTIVE"
        identity.revoked_at = None
        session.add(
            Event(
                event_type="identity.link_rebound",
                schema_version="1",
                occurred_at=clock.value,
                tenant_id=context.tenant.tenant_id,
                actor_type="USER",
                actor_id=context.user.user_id,
                source="gateway.line_account_link",
                severity="INFO",
                sensitivity="STANDARD",
                trace_id="e" * 32,
                resource_type="identity_link",
                resource_id=str(identity.identity_link_id),
                payload={
                    "binding_id": str(binding.binding_id),
                    "membership_id": str(context.membership.membership_id),
                    "prior_authority_event_id": str(first_revoke.event_id),
                    "result": "REBOUND",
                },
            )
        )
        session.commit()

        clock.value = NOW + timedelta(seconds=4)
        assert link_service.revoke_self_line_link(session, context=context) is True
        with pytest.raises(LineAccountLinkError) as exc_info:
            link_service.complete(
                session,
                event=verified_event(pending.raw_nonce, binding.line_destination),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.SUBJECT_CONFLICT
        session.refresh(identity)
        assert identity.status == "REVOKED"
        row = session.get(LineAccountLinkSession, pending.link_session_id)
        assert row is not None and row.status == "FAILED"
        assert session.scalar(
            select(func.count(Event.event_id)).where(
                Event.event_type == "identity.link_rebound"
            )
        ) == 1


def test_same_second_post_revoke_handoff_fails_closed_and_next_second_succeeds() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2)
        first_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, first_challenge, binding)
        link_service.complete(
            session,
            event=verified_event(first_challenge.raw_nonce, binding.line_destination),
        )
        assert link_service.revoke_self_line_link(session, context=context) is True

        with pytest.raises(LineAccountLinkError) as exc_info:
            link_service.start(
                session,
                context=context,
                handoff=verified_handoff_issued_at(
                    binding,
                    issued_at=NOW,
                    digest=HANDOFF_DIGEST_2,
                ),
            )
        assert exc_info.value.code is LineAccountLinkErrorCode.AUTHORITY_CONFLICT

        clock.value = NOW + timedelta(seconds=1)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff_issued_at(
                binding,
                issued_at=clock.value,
                digest=HANDOFF_DIGEST_3,
            ),
        )
        assert challenge.binding_id == binding.binding_id


def test_revoked_user_cannot_rebind_with_different_line_subject() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2)
        first_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, first_challenge, binding)
        first = link_service.complete(
            session,
            event=verified_event(first_challenge.raw_nonce, binding.line_destination),
        )
        assert link_service.revoke_self_line_link(session, context=context) is True

        clock.value = NOW + timedelta(seconds=1)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff_issued_at(
                binding,
                issued_at=clock.value,
                digest=HANDOFF_DIGEST_2,
            ),
        )
        authorize_redirect(
            link_service,
            session,
            challenge,
            binding,
            digest=HANDOFF_DIGEST_2,
        )
        with pytest.raises(LineAccountLinkError) as exc_info:
            link_service.complete(
                session,
                event=verified_event(
                    challenge.raw_nonce,
                    binding.line_destination,
                    line_user_id=LINE_USER_2,
                ),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.SUBJECT_CONFLICT
        identity = session.get(IdentityLink, first.identity_link_id)
        assert identity is not None
        assert identity.identity_link_id == first.identity_link_id
        assert identity.status == "REVOKED"
        row = session.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None and row.status == "FAILED"
        assert session.scalar(select(func.count(IdentityLink.identity_link_id))) == 1
        assert session.scalar(
            select(func.count(Event.event_id)).where(
                Event.event_type == "identity.linked"
            )
        ) == 1
        assert session.scalar(
            select(func.count(Event.event_id)).where(
                Event.event_type == "identity.link_rebound"
            )
        ) == 0


def test_existing_active_user_cannot_bind_second_subject_from_old_unlinked_handoff() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2)
        old_unlinked_handoff = verified_handoff_issued_at(
            binding,
            issued_at=NOW,
            digest=HANDOFF_DIGEST_2,
        )
        first_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, first_challenge, binding)
        first = link_service.complete(
            session,
            event=verified_event(first_challenge.raw_nonce, binding.line_destination),
        )

        challenge = link_service.start(
            session,
            context=context,
            handoff=old_unlinked_handoff,
        )
        authorize_redirect(
            link_service,
            session,
            challenge,
            binding,
            digest=HANDOFF_DIGEST_2,
        )
        with pytest.raises(LineAccountLinkError) as exc_info:
            link_service.complete(
                session,
                event=verified_event(
                    challenge.raw_nonce,
                    binding.line_destination,
                    line_user_id=LINE_USER_2,
                ),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.SUBJECT_CONFLICT
        identity = session.get(IdentityLink, first.identity_link_id)
        assert identity is not None
        assert identity.identity_link_id == first.identity_link_id
        assert identity.status == "ACTIVE"
        row = session.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None and row.status == "FAILED"
        assert session.scalar(select(func.count(IdentityLink.identity_link_id))) == 1
        assert session.scalar(
            select(func.count(Event.event_id)).where(
                Event.event_type == "identity.linked"
            )
        ) == 1


@pytest.mark.parametrize(
    "mutation",
    ["disabled", "wrong_prior", "fork", "membership", "binding"],
)
def test_subject_status_blocks_malformed_or_inactive_rebind_authority(
    mutation: str,
) -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, challenge, binding)
        completion = link_service.complete(
            session,
            event=verified_event(challenge.raw_nonce, binding.line_destination),
        )
        assert link_service.revoke_self_line_link(session, context=context) is True
        identity = session.get(IdentityLink, completion.identity_link_id)
        linked = session.scalar(select(Event).where(Event.event_type == "identity.linked"))
        revoked = session.scalar(
            select(Event).where(Event.event_type == "identity.link_revoked")
        )
        assert identity is not None and linked is not None and revoked is not None

        if mutation == "disabled":
            identity.status = "DISABLED"
        elif mutation == "wrong_prior":
            revoked.payload = {
                **revoked.payload,
                "prior_authority_event_id": str(uuid.uuid4()),
            }
        elif mutation == "fork":
            session.add(
                Event(
                    event_type="identity.link_revoked",
                    schema_version="2",
                    occurred_at=NOW,
                    tenant_id=context.tenant.tenant_id,
                    actor_type="USER",
                    actor_id=context.user.user_id,
                    source="gateway.line_account_link",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="identity_link",
                    resource_id=str(identity.identity_link_id),
                    payload={
                        "binding_id": str(binding.binding_id),
                        "membership_id": str(context.membership.membership_id),
                        "prior_authority_event_id": str(linked.event_id),
                        "result": "REVOKED",
                    },
                )
            )
        elif mutation == "membership":
            revoked.payload = {
                **revoked.payload,
                "membership_id": str(uuid.uuid4()),
            }
        else:
            revoked.payload = {
                **revoked.payload,
                "binding_id": str(uuid.uuid4()),
            }
        session.commit()

        assert link_service.line_subject_status(
            session,
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            line_provider_id=binding.line_provider_id,
            line_user_id=LINE_USER_1,
        ) == "BLOCKED"


def test_concurrent_duplicate_rebind_completion_emits_one_rebound() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2)
        first_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, first_challenge, binding)
        first = link_service.complete(
            session,
            event=verified_event(first_challenge.raw_nonce, binding.line_destination),
        )
        assert link_service.revoke_self_line_link(session, context=context) is True
        clock.value = NOW + timedelta(seconds=1)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff_issued_at(
                binding,
                issued_at=clock.value,
                digest=HANDOFF_DIGEST_2,
            ),
        )
        authorize_redirect(
            link_service,
            session,
            challenge,
            binding,
            digest=HANDOFF_DIGEST_2,
        )
        destination = binding.line_destination

    event = verified_event(challenge.raw_nonce, destination)

    def complete_rebind() -> object:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as worker:
            return service(clock).complete(worker, event=event)

    left, right = run_concurrent_pair(complete_rebind, complete_rebind)
    assert isinstance(left, LineAccountLinkCompletion)
    assert isinstance(right, LineAccountLinkCompletion)
    assert sorted((left.idempotent, right.idempotent)) == [False, True]
    assert left.identity_link_id == first.identity_link_id
    assert right.identity_link_id == first.identity_link_id
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as verification:
        assert verification.scalar(
            select(func.count(IdentityLink.identity_link_id))
        ) == 1
        assert verification.scalar(
            select(func.count(Event.event_id)).where(
                Event.event_type == "identity.link_rebound"
            )
        ) == 1


def test_rebind_then_second_unlink_and_second_rebind_preserve_one_identity() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2, "C" * 43)
        first_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, first_challenge, binding)
        first = link_service.complete(
            session,
            event=verified_event(first_challenge.raw_nonce, binding.line_destination),
        )

        for seconds, digest in enumerate(
            (HANDOFF_DIGEST_2, HANDOFF_DIGEST_3),
            start=1,
        ):
            assert link_service.revoke_self_line_link(session, context=context) is True
            clock.value = NOW + timedelta(seconds=seconds)
            challenge = link_service.start(
                session,
                context=context,
                handoff=verified_handoff_issued_at(
                    binding,
                    issued_at=clock.value,
                    digest=digest,
                ),
            )
            authorize_redirect(
                link_service,
                session,
                challenge,
                binding,
                digest=digest,
            )
            result = link_service.complete(
                session,
                event=verified_event(challenge.raw_nonce, binding.line_destination),
            )
            assert result.identity_link_id == first.identity_link_id

        lifecycle = list(
            session.scalars(
                select(Event)
                .where(
                    Event.resource_type == "identity_link",
                    Event.resource_id == str(first.identity_link_id),
                    Event.event_type.in_(
                        ("identity.linked", "identity.link_revoked", "identity.link_rebound")
                    ),
                )
            )
        )
        root = next(event for event in lifecycle if event.event_type == "identity.linked")
        ordered = [root]
        remaining = {event.event_id: event for event in lifecycle if event is not root}
        while remaining:
            current_id = str(ordered[-1].event_id)
            successor = next(
                event
                for event in remaining.values()
                if event.payload.get("prior_authority_event_id") == current_id
            )
            ordered.append(successor)
            remaining.pop(successor.event_id)
        assert [event.event_type for event in ordered] == [
            "identity.linked",
            "identity.link_revoked",
            "identity.link_rebound",
            "identity.link_revoked",
            "identity.link_rebound",
        ]
        assert [event.schema_version for event in ordered] == ["1", "2", "1", "2", "1"]
        assert session.scalar(select(func.count(IdentityLink.identity_link_id))) == 1


@pytest.mark.parametrize(
    "foreign_event_type",
    ["identity.linked", "identity.link_revoked", "identity.link_rebound"],
)
def test_self_revoke_fails_closed_on_any_cross_tenant_durable_authority(
    foreign_event_type: str,
) -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, challenge, binding)
        completion = link_service.complete(
            session,
            event=verified_event(challenge.raw_nonce, binding.line_destination),
        )
        other_tenant = Tenant(name="Tenant B", status="ACTIVE")
        session.add(other_tenant)
        session.flush()
        session.add(
            Event(
                event_type=foreign_event_type,
                occurred_at=NOW,
                tenant_id=other_tenant.tenant_id,
                actor_type="SYSTEM",
                source="gateway.line_account_link",
                severity="INFO",
                sensitivity="STANDARD",
                resource_type="identity_link",
                resource_id=str(completion.identity_link_id),
                payload={"result": "LINKED"},
            )
        )
        session.commit()

        with pytest.raises(LineAccountLinkError) as error:
            link_service.revoke_self_line_link(session, context=context)

        assert error.value.code is LineAccountLinkErrorCode.AUTHORITY_CONFLICT
        identity = session.get(IdentityLink, completion.identity_link_id)
        assert identity is not None
        assert identity.status == "ACTIVE"
        assert session.scalar(
            select(func.count(Event.event_id)).where(
                Event.event_type == "identity.link_revoked",
                Event.tenant_id == context.tenant.tenant_id,
            )
        ) == 0


def test_legacy_first_revoke_v1_can_rebind() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2)
        first_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, first_challenge, binding)
        first = link_service.complete(
            session,
            event=verified_event(first_challenge.raw_nonce, binding.line_destination),
        )
        assert link_service.revoke_self_line_link(session, context=context) is True
        linked = session.scalar(select(Event).where(Event.event_type == "identity.linked"))
        revoked = session.scalar(
            select(Event).where(Event.event_type == "identity.link_revoked")
        )
        assert linked is not None and revoked is not None
        revoked.schema_version = "1"
        revoked.payload = {
            "binding_id": str(binding.binding_id),
            "membership_id": str(context.membership.membership_id),
            "linked_event_id": str(linked.event_id),
            "result": "REVOKED",
        }
        session.commit()

        assert link_service.line_subject_status(
            session,
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            line_provider_id=binding.line_provider_id,
            line_user_id=LINE_USER_1,
        ) == "REVOKED_REBIND_ELIGIBLE"
        clock.value = NOW + timedelta(seconds=1)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff_issued_at(
                binding,
                issued_at=clock.value,
                digest=HANDOFF_DIGEST_2,
            ),
        )
        authorize_redirect(
            link_service,
            session,
            challenge,
            binding,
            digest=HANDOFF_DIGEST_2,
        )
        result = link_service.complete(
            session,
            event=verified_event(challenge.raw_nonce, binding.line_destination),
        )
        assert result.identity_link_id == first.identity_link_id
        assert session.scalar(
            select(func.count(Event.event_id)).where(
                Event.event_type == "identity.link_rebound"
            )
        ) == 1


def test_legacy_revoke_v1_after_rebound_is_blocked() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2)
        first_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, first_challenge, binding)
        link_service.complete(
            session,
            event=verified_event(first_challenge.raw_nonce, binding.line_destination),
        )
        assert link_service.revoke_self_line_link(session, context=context) is True
        clock.value = NOW + timedelta(seconds=1)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff_issued_at(
                binding,
                issued_at=clock.value,
                digest=HANDOFF_DIGEST_2,
            ),
        )
        authorize_redirect(
            link_service,
            session,
            challenge,
            binding,
            digest=HANDOFF_DIGEST_2,
        )
        link_service.complete(
            session,
            event=verified_event(challenge.raw_nonce, binding.line_destination),
        )
        assert link_service.revoke_self_line_link(session, context=context) is True
        linked = session.scalar(select(Event).where(Event.event_type == "identity.linked"))
        revokes = list(
            session.scalars(
                select(Event)
                .where(Event.event_type == "identity.link_revoked")
                .order_by(Event.event_id)
            )
        )
        assert linked is not None and len(revokes) == 2
        second_revoke = next(
            event
            for event in revokes
            if event.payload.get("prior_authority_event_id") != str(linked.event_id)
        )
        second_revoke.schema_version = "1"
        second_revoke.payload = {
            "binding_id": str(binding.binding_id),
            "membership_id": str(context.membership.membership_id),
            "linked_event_id": str(linked.event_id),
            "result": "REVOKED",
        }
        session.commit()

        assert link_service.line_subject_status(
            session,
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            line_provider_id=binding.line_provider_id,
            line_user_id=LINE_USER_1,
        ) == "BLOCKED"


@pytest.mark.parametrize(
    "foreign_event_type",
    ["identity.linked", "identity.link_revoked", "identity.link_rebound"],
)
def test_rebind_fails_closed_on_any_cross_tenant_lifecycle_authority(
    foreign_event_type: str,
) -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2)
        first_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, first_challenge, binding)
        first = link_service.complete(
            session,
            event=verified_event(first_challenge.raw_nonce, binding.line_destination),
        )
        assert link_service.revoke_self_line_link(session, context=context) is True
        other_tenant = Tenant(name="Tenant B", status="ACTIVE")
        session.add(other_tenant)
        session.flush()
        session.add(
            Event(
                event_type=foreign_event_type,
                occurred_at=NOW,
                tenant_id=other_tenant.tenant_id,
                actor_type="SYSTEM",
                source="gateway.line_account_link",
                severity="INFO",
                sensitivity="STANDARD",
                resource_type="identity_link",
                resource_id=str(first.identity_link_id),
                payload={"result": "FOREIGN"},
            )
        )
        session.commit()

        assert link_service.line_subject_status(
            session,
            tenant_id=context.tenant.tenant_id,
            binding_id=binding.binding_id,
            line_provider_id=binding.line_provider_id,
            line_user_id=LINE_USER_1,
        ) == "BLOCKED"
        with pytest.raises(LineAccountLinkError) as exc_info:
            link_service.start(
                session,
                context=context,
                handoff=verified_handoff(binding, digest=HANDOFF_DIGEST_2),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.AUTHORITY_CONFLICT
        identity = session.get(IdentityLink, first.identity_link_id)
        assert identity is not None and identity.status == "REVOKED"
        assert session.scalar(
            select(func.count(LineAccountLinkSession.link_session_id))
        ) == 1
        assert session.scalar(
            select(func.count(Event.event_id)).where(
                Event.event_type == "identity.link_rebound",
                Event.tenant_id == context.tenant.tenant_id,
            )
        ) == 0


def test_consumed_session_rejects_different_subject_without_mutation() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, challenge, binding)
        link_service.complete(
            session,
            event=verified_event(challenge.raw_nonce, binding.line_destination),
        )

        with pytest.raises(LineAccountLinkError) as exc_info:
            link_service.complete(
                session,
                event=verified_event(
                    challenge.raw_nonce,
                    binding.line_destination,
                    line_user_id=LINE_USER_2,
                ),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.INVALID_OR_REPLAYED
        assert session.scalar(select(func.count(IdentityLink.identity_link_id))) == 1
        assert session.scalar(select(func.count(Event.event_id))) == 1


def test_existing_active_same_user_identity_is_reused() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock, RAW_NONCE_1, RAW_NONCE_2)
        first_challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, first_challenge, binding)
        first = link_service.complete(
            session,
            event=verified_event(first_challenge.raw_nonce, binding.line_destination),
        )
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding, digest=HANDOFF_DIGEST_2),
        )
        authorize_redirect(
            link_service,
            session,
            challenge,
            binding,
            digest=HANDOFF_DIGEST_2,
        )

        result = link_service.complete(
            session,
            event=verified_event(challenge.raw_nonce, binding.line_destination),
        )

        assert result.identity_link_id == first.identity_link_id
        assert result.idempotent is True
        assert session.scalar(select(func.count(IdentityLink.identity_link_id))) == 1
        assert session.scalar(select(func.count(Event.event_id))) == 1


@pytest.mark.parametrize("link_status", ["DISABLED", "REVOKED"])
def test_disabled_or_untrusted_revoked_same_user_identity_is_blocked_at_start(
    link_status: str,
) -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        existing = IdentityLink(
            user_id=context.user.user_id,
            provider="LINE",
            issuer="line:provider:provider-1",
            provider_subject=LINE_USER_1,
            provider_tenant_or_org_id="provider-1",
            assurance_capability="STANDARD",
            status=link_status,
            linked_at=NOW - timedelta(days=1),
            revoked_at=(NOW - timedelta(hours=1) if link_status == "REVOKED" else None),
            metadata_json={},
        )
        session.add(existing)
        session.commit()
        with pytest.raises(LineAccountLinkError) as exc_info:
            service(clock).start(
                session,
                context=context,
                handoff=verified_handoff(binding),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.AUTHORITY_CONFLICT
        session.refresh(existing)
        assert existing.status == link_status
        assert session.scalar(
            select(func.count(LineAccountLinkSession.link_session_id))
        ) == 0


def test_existing_other_user_subject_fails_without_silent_rebind() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, other_user = seed_context(session)
        existing = IdentityLink(
            user_id=other_user.user_id,
            provider="LINE",
            issuer="line:provider:provider-1",
            provider_subject=LINE_USER_1,
            provider_tenant_or_org_id="provider-1",
            assurance_capability="STANDARD",
            status="ACTIVE",
            linked_at=NOW,
            metadata_json={},
        )
        session.add(existing)
        session.commit()
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, challenge, binding)

        with pytest.raises(LineAccountLinkError) as exc_info:
            link_service.complete(
                session,
                event=verified_event(challenge.raw_nonce, binding.line_destination),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.SUBJECT_CONFLICT
        row = session.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.status == "FAILED"
        assert row.identity_link_id is None
        session.refresh(existing)
        assert existing.user_id == other_user.user_id
        failure = session.scalar(select(Event))
        assert failure is not None
        assert failure.event_type == "identity.link_failed"
        serialized = json.dumps(failure.payload, sort_keys=True)
        assert LINE_USER_1 not in serialized
        assert challenge.raw_nonce not in serialized

        with pytest.raises(LineAccountLinkError) as replay_info:
            link_service.complete(
                session,
                event=verified_event(
                    challenge.raw_nonce,
                    binding.line_destination,
                    result="failed",
                    line_user_id=None,
                ),
            )
        assert replay_info.value.code is LineAccountLinkErrorCode.INVALID_OR_REPLAYED


def test_failed_result_is_terminal_idempotent_and_has_no_source() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        event = verified_event(
            challenge.raw_nonce,
            binding.line_destination,
            result="failed",
            line_user_id=None,
        )
        authorize_redirect(link_service, session, challenge, binding)

        first = link_service.complete(session, event=event)
        duplicate = link_service.complete(session, event=event)

        assert first.status is LineAccountLinkCompletionStatus.FAILED
        assert first.identity_link_id is None
        assert first.idempotent is False
        assert duplicate.idempotent is True
        assert session.scalar(select(func.count(IdentityLink.identity_link_id))) == 0
        assert session.scalar(select(func.count(Event.event_id))) == 1


def test_expired_and_destination_mismatch_fail_closed() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, challenge, binding)

        with pytest.raises(LineAccountLinkError) as mismatch_info:
            link_service.complete(
                session,
                event=verified_event(
                    challenge.raw_nonce,
                    f"U{2:032x}",
                ),
            )
        assert mismatch_info.value.code is LineAccountLinkErrorCode.INVALID_OR_REPLAYED
        pending = session.get(LineAccountLinkSession, challenge.link_session_id)
        assert pending is not None
        assert pending.status == "PENDING"

        clock.value += timedelta(minutes=6)
        with pytest.raises(LineAccountLinkError) as expired_info:
            link_service.complete(
                session,
                event=verified_event(challenge.raw_nonce, binding.line_destination),
            )
        assert expired_info.value.code is LineAccountLinkErrorCode.EXPIRED
        session.refresh(pending)
        assert pending.status == "EXPIRED"
        assert session.scalar(select(func.count(Event.event_id))) == 0


def test_completion_samples_server_time_after_waiting_for_session_lock() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        challenge = service(clock).start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(service(clock), session, challenge, binding)
        destination = binding.line_destination

    worker_started = ThreadEvent()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as locker:
        locked_row = locker.scalar(
            select(LineAccountLinkSession)
            .where(LineAccountLinkSession.link_session_id == challenge.link_session_id)
            .with_for_update()
        )
        assert locked_row is not None
        clock.value = NOW + timedelta(minutes=4, seconds=59)

        def complete_after_lock() -> LineAccountLinkErrorCode:
            with Session(
                ENGINE,
                autoflush=False,
                expire_on_commit=False,
            ) as worker_session:
                worker_started.set()
                with pytest.raises(LineAccountLinkError) as exc_info:
                    service(clock).complete(
                        worker_session,
                        event=verified_event(
                            challenge.raw_nonce,
                            destination,
                        ),
                    )
                return exc_info.value.code

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(complete_after_lock)
            assert worker_started.wait(timeout=5)
            time.sleep(0.2)
            assert not future.done()
            clock.value = NOW + timedelta(minutes=6)
            locker.commit()
            assert future.result(timeout=5) is LineAccountLinkErrorCode.EXPIRED

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as verification:
        row = verification.get(
            LineAccountLinkSession,
            challenge.link_session_id,
        )
        assert row is not None
        assert row.status == "EXPIRED"
        assert (
            verification.scalar(select(func.count(IdentityLink.identity_link_id))) == 0
        )
        assert verification.scalar(select(func.count(Event.event_id))) == 0


def test_completion_rechecks_expiry_after_waiting_for_identity_lock() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        challenge = service(clock).start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(service(clock), session, challenge, binding)
        destination = binding.line_destination
        issuer = canonical_line_issuer(binding.line_provider_id)

    identity_key = f"LINE:{len(issuer)}:{issuer}:{LINE_USER_1}"
    identity_lock_id = _advisory_lock_id("IdentitySubject", identity_key)
    worker_started = ThreadEvent()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as locker:
        locker.execute(
            text("SELECT pg_advisory_xact_lock(:identity_lock_id)"),
            {"identity_lock_id": identity_lock_id},
        )
        clock.value = NOW + timedelta(minutes=4, seconds=59)

        def complete_after_identity_lock() -> LineAccountLinkErrorCode:
            with Session(
                ENGINE,
                autoflush=False,
                expire_on_commit=False,
            ) as worker_session:
                worker_started.set()
                with pytest.raises(LineAccountLinkError) as exc_info:
                    service(clock).complete(
                        worker_session,
                        event=verified_event(challenge.raw_nonce, destination),
                    )
                return exc_info.value.code

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(complete_after_identity_lock)
            assert worker_started.wait(timeout=5)
            time.sleep(0.2)
            clock.value = NOW + timedelta(minutes=6)
            locker.commit()
            assert future.result(timeout=5) is LineAccountLinkErrorCode.EXPIRED

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as verification:
        row = verification.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.status == "EXPIRED"
        assert (
            verification.scalar(select(func.count(IdentityLink.identity_link_id)))
            == 0
        )
        assert verification.scalar(select(func.count(Event.event_id))) == 0


def test_redirect_row_lock_timeout_rolls_back_without_commit_marker() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        challenge = service(clock).start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        redirect = verified_redirect(challenge, binding)

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as locker:
        locked = locker.scalar(
            select(LineAccountLinkSession)
            .where(
                LineAccountLinkSession.link_session_id
                == challenge.link_session_id
            )
            .with_for_update()
        )
        assert locked is not None

        def commit_while_locked() -> tuple[LineAccountLinkErrorCode, float]:
            started_at = time.monotonic()
            with Session(ENGINE, autoflush=False, expire_on_commit=False) as worker:
                with pytest.raises(LineAccountLinkError) as exc_info:
                    service(clock).mark_redirect_committed(
                        worker,
                        redirect=redirect,
                    )
            return exc_info.value.code, time.monotonic() - started_at

        with ThreadPoolExecutor(max_workers=1) as executor:
            code, elapsed = executor.submit(commit_while_locked).result(timeout=5)
        assert code is LineAccountLinkErrorCode.PERSISTENCE
        assert 0.8 <= elapsed < 3.0
        locker.rollback()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as verification:
        row = verification.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.redirect_committed_at is None
        assert verification.scalar(select(func.count(Event.event_id))) == 0


def test_completion_candidate_statement_timeout_has_no_partial_mutation() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, challenge, binding)
        destination = binding.line_destination

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as locker:
        locker.execute(
            text(
                "LOCK TABLE line_account_link_sessions "
                "IN ACCESS EXCLUSIVE MODE"
            )
        )

        def complete_behind_ddl_lock() -> tuple[LineAccountLinkErrorCode, float]:
            started_at = time.monotonic()
            with Session(ENGINE, autoflush=False, expire_on_commit=False) as worker:
                with pytest.raises(LineAccountLinkError) as exc_info:
                    service(clock).complete(
                        worker,
                        event=verified_event(challenge.raw_nonce, destination),
                    )
            return exc_info.value.code, time.monotonic() - started_at

        with ThreadPoolExecutor(max_workers=1) as executor:
            code, elapsed = executor.submit(complete_behind_ddl_lock).result(
                timeout=6
            )
        assert code is LineAccountLinkErrorCode.PERSISTENCE
        assert 0.8 <= elapsed < 3.0
        locker.rollback()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as verification:
        row = verification.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.status == "PENDING"
        assert row.redirect_committed_at == NOW
        assert (
            verification.scalar(select(func.count(IdentityLink.identity_link_id)))
            == 0
        )
        assert verification.scalar(select(func.count(Event.event_id))) == 0


@pytest.mark.parametrize(
    ("inactive_target", "expected_reason"),
    [
        ("tenant", "INACTIVE_TENANT"),
        ("user", "INACTIVE_USER"),
        ("membership", "INACTIVE_MEMBERSHIP"),
        ("binding", "INACTIVE_BINDING"),
    ],
)
def test_completion_rechecks_active_context_and_records_bounded_failure(
    inactive_target: str,
    expected_reason: str,
) -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, challenge, binding)
        if inactive_target == "tenant":
            context.tenant.status = "DISABLED"
        elif inactive_target == "user":
            context.user.status = "DISABLED"
        elif inactive_target == "membership":
            context.membership.membership_status = "DISABLED"
        else:
            binding.status = "RETIRED"
        session.commit()

        with pytest.raises(LineAccountLinkError) as exc_info:
            link_service.complete(
                session,
                event=verified_event(challenge.raw_nonce, binding.line_destination),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.INACTIVE_CONTEXT
        row = session.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.status == "FAILED"
        failure = session.scalar(select(Event))
        assert failure is not None
        assert failure.payload["reason"] == expected_reason


def test_unknown_nonce_has_no_tenant_mutation_or_event() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _context, binding, _other_user = seed_context(session)

        with pytest.raises(LineAccountLinkError) as exc_info:
            service(clock).complete(
                session,
                event=verified_event(RAW_NONCE_2, binding.line_destination),
            )

        assert exc_info.value.code is LineAccountLinkErrorCode.INVALID_OR_REPLAYED
        assert session.scalar(select(func.count(IdentityLink.identity_link_id))) == 0
        assert session.scalar(select(func.count(Event.event_id))) == 0


def test_concurrent_duplicate_success_creates_one_link_and_one_event() -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        challenge = service(clock).start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(service(clock), session, challenge, binding)
        destination = binding.line_destination

    barrier = Barrier(2)

    def complete_once() -> object:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
            barrier.wait(timeout=5)
            return service(clock).complete(
                session,
                event=verified_event(challenge.raw_nonce, destination),
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _index: complete_once(), range(2)))

    assert sorted(result.idempotent for result in results) == [False, True]
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        assert session.scalar(select(func.count(IdentityLink.identity_link_id))) == 1
        assert session.scalar(select(func.count(Event.event_id))) == 1


def test_commit_failure_rolls_back_link_session_and_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = MutableClock()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        context, binding, _other_user = seed_context(session)
        link_service = service(clock)
        challenge = link_service.start(
            session,
            context=context,
            handoff=verified_handoff(binding),
        )
        authorize_redirect(link_service, session, challenge, binding)

        def fail_commit() -> None:
            raise RuntimeError("sensitive database detail")

        monkeypatch.setattr(session, "commit", fail_commit)
        with pytest.raises(LineAccountLinkError) as exc_info:
            link_service.complete(
                session,
                event=verified_event(challenge.raw_nonce, binding.line_destination),
            )
        assert exc_info.value.code is LineAccountLinkErrorCode.PERSISTENCE
        assert "sensitive" not in str(exc_info.value)

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as verification:
        row = verification.get(LineAccountLinkSession, challenge.link_session_id)
        assert row is not None
        assert row.status == "PENDING"
        assert (
            verification.scalar(select(func.count(IdentityLink.identity_link_id))) == 0
        )
        assert verification.scalar(select(func.count(Event.event_id))) == 0
