from __future__ import annotations

import hashlib
import inspect
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from threading import Barrier
from threading import Event as ThreadEvent
from types import SimpleNamespace

import pytest
from sqlalchemy import Engine, create_engine, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

import app.line_account_link_intent_service as intent_service_module
from app.auth import ExternalIdentity
from app.context_services import AIBoxIdentityContext
from app.line_account_link_intent_service import (
    LineAccountLinkIntentError,
    LineAccountLinkIntentErrorCode,
    LineAccountLinkIntentSnapshot,
    LineAccountLinkIntentService,
)
from app.line_account_link_service import LineAccountLinkService, _advisory_lock_id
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

NOW = datetime(2026, 9, 15, 1, 0, tzinfo=timezone.utc)
PROTOCOL = "LINE_ACCOUNT_LINK_V2"
HANDOFF = hashlib.sha256(b"handoff").hexdigest()
SOURCE_EVENT = hashlib.sha256(b"source-event").hexdigest()
LINE_USER = "U" + ("a" * 32)
SUBJECT = hashlib.sha256(LINE_USER.encode("ascii")).hexdigest()
FLOW_ID = "MDAwMDAwMDAwMDAwMDAwMA"
FLOW = hashlib.sha256(FLOW_ID.encode("ascii")).hexdigest()
ProviderCallDisposition = getattr(intent_service_module, "ProviderCallDisposition", None)
ProviderSessionCommitDisposition = getattr(
    intent_service_module, "ProviderSessionCommitDisposition", None
)
PendingDeliveryCreationDisposition = getattr(
    intent_service_module, "PendingDeliveryCreationDisposition", None
)
VerifiedV2RedirectEvidence = getattr(
    intent_service_module, "VerifiedV2RedirectEvidence", None
)
V2RedirectCommitDisposition = getattr(
    intent_service_module, "V2RedirectCommitDisposition", None
)
V2RedirectCommitResult = getattr(
    intent_service_module, "V2RedirectCommitResult", None
)
RequestLocalLineSubject = getattr(
    intent_service_module, "RequestLocalLineSubject", None
)


def test_provider_call_disposition_is_a_closed_public_result() -> None:
    assert ProviderCallDisposition is not None


def test_provider_session_commit_disposition_is_a_closed_public_result() -> None:
    assert ProviderSessionCommitDisposition is not None


def test_pending_delivery_creation_disposition_is_a_closed_public_result() -> None:
    assert PendingDeliveryCreationDisposition is not None


def test_v2_redirect_contract_is_closed_and_winner_only() -> None:
    assert VerifiedV2RedirectEvidence is not None
    assert V2RedirectCommitDisposition is not None
    assert V2RedirectCommitResult is not None
    assert {
        disposition.value for disposition in V2RedirectCommitDisposition
    } == {"COMMITTED_NOW", "ALREADY_COMMITTED", "NOT_REDIRECTABLE"}
    assert "trusted_current_generation" in inspect.signature(
        LineAccountLinkIntentService.commit_redirect
    ).parameters
    snapshot = SimpleNamespace()
    assert V2RedirectCommitResult(
        disposition=V2RedirectCommitDisposition.COMMITTED_NOW,
        snapshot=snapshot,
    ).location_use_authorized
    assert not V2RedirectCommitResult(
        disposition=V2RedirectCommitDisposition.ALREADY_COMMITTED,
        snapshot=snapshot,
    ).location_use_authorized
    assert not V2RedirectCommitResult(
        disposition=V2RedirectCommitDisposition.NOT_REDIRECTABLE,
        snapshot=snapshot,
    ).location_use_authorized


def test_v2_redirect_evidence_and_snapshot_are_secret_safe() -> None:
    assert VerifiedV2RedirectEvidence is not None
    raw_values = {
        "handoff_digest": "1" * 64,
        "subject_commitment": "2" * 64,
        "flow_id": "MDAwMDAwMDAwMDAwMDAwMA",
        "nonce_digest": "3" * 64,
    }
    evidence = VerifiedV2RedirectEvidence(
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        intent_id=uuid.uuid4(),
        recovery_generation=7,
        issuer="line:provider:provider-1",
        target_user_id=uuid.uuid4(),
        target_membership_id=uuid.uuid4(),
        attempt_id=uuid.uuid4(),
        link_session_id=uuid.uuid4(),
        **raw_values,
        created_at=NOW,
        reservation_at=NOW + timedelta(seconds=1),
        provider_request_started_at=NOW + timedelta(seconds=2),
        provider_response_received_at=NOW + timedelta(seconds=3),
        provider_admission_deadline=NOW + timedelta(seconds=567),
        session_expires_at=NOW + timedelta(seconds=663),
        issued_at=NOW + timedelta(seconds=4),
        expires_at=NOW + timedelta(seconds=64),
    )
    rendered = repr(evidence)
    for raw_value in raw_values.values():
        assert raw_value not in rendered
    snapshot_fields = LineAccountLinkIntentSnapshot.__dataclass_fields__
    assert "completion_status" in snapshot_fields
    assert "redirect_committed_at" in snapshot_fields
    assert "redirect_eligible" in snapshot_fields


@pytest.mark.parametrize(
    ("provider_reasons", "trigger_matches", "expected_reason", "expected_provider"),
    [
        (("PROVIDER_FAILED",), None, True, True),
        (("SUBJECT_CONFLICT",), None, True, False),
        (("PROVIDER_FAILED",), True, True, True),
        (("PROVIDER_FAILED",), False, False, False),
        ((), None, False, False),
        (("PROVIDER_FAILED", "SUBJECT_CONFLICT"), None, False, False),
        (("UNKNOWN_REASON",), None, False, False),
    ],
)
def test_terminal_failed_projection_requires_exact_provider_failure_event(
    provider_reasons: tuple[str, ...],
    trigger_matches: bool | None,
    expected_reason: bool,
    expected_provider: bool,
) -> None:
    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    intent_id = uuid.uuid4()
    user_id = uuid.uuid4()
    membership_id = uuid.uuid4()
    attempt_id = uuid.uuid4()
    session_id = uuid.uuid4()
    terminal_event_id = uuid.uuid5(
        intent_id,
        "identity.line_link_intent.failed:9",
    )
    provider_event_id = uuid.uuid4()
    wrong_trigger_id = uuid.uuid4()
    intent = SimpleNamespace(
        intent_id=intent_id,
        tenant_id=tenant_id,
        binding_id=binding_id,
        state="FAILED",
        reason_code="COMPLETION_SESSION_FAILED",
        state_version=9,
        audit_event_id=terminal_event_id,
        target_user_id=user_id,
        target_membership_id=membership_id,
        attempt_id=attempt_id,
        handoff_digest="a" * 64,
    )
    completion = SimpleNamespace(
        link_session_id=session_id,
        tenant_id=tenant_id,
        binding_id=binding_id,
        user_id=user_id,
        membership_id=membership_id,
        status="FAILED",
        completed_at=NOW + timedelta(seconds=4),
        identity_link_id=None,
        handoff_digest="a" * 64,
        expires_at=NOW + timedelta(seconds=660),
        created_at=NOW,
        redirect_committed_at=NOW + timedelta(seconds=1),
    )
    terminal_payload = {
        "intent_id": str(intent_id),
        "state": "FAILED",
        "state_version": 9,
        "attempt_id": str(attempt_id),
        "link_session_id": str(session_id),
    }
    if trigger_matches is not None:
        terminal_payload["trigger_audit_event_id"] = str(
            provider_event_id if trigger_matches else wrong_trigger_id
        )
    terminal_event = SimpleNamespace(
        event_id=terminal_event_id,
        tenant_id=tenant_id,
        resource_type="LINE_ACCOUNT_LINK_INTENT",
        resource_id=str(intent_id),
        source="gateway",
        schema_version="1",
        event_type="identity.line_link_intent.failed",
        payload=terminal_payload,
    )
    provider_events = [
        SimpleNamespace(
            event_id=provider_event_id if index == 0 else uuid.uuid4(),
            tenant_id=tenant_id,
            event_type="identity.link_failed",
            source="gateway.line_account_link",
            resource_type="line_channel_binding",
            resource_id=str(binding_id),
            payload={
                "binding_id": str(binding_id),
                "link_session_id": str(session_id),
                "result": "FAILED",
                "reason": provider_reason,
            },
        )
        for index, provider_reason in enumerate(provider_reasons)
    ]

    class EvidenceDb:
        def __init__(self) -> None:
            self.results = iter((str(session_id), completion, terminal_event))

        def scalar(self, _statement):
            return next(self.results)

        def scalars(self, _statement):
            return provider_events

    facts = LineAccountLinkIntentService._resolve_terminal_completion(
        EvidenceDb(),
        intent,
    )

    assert facts is not None
    assert facts.failure_reason_proven is expected_reason
    assert facts.provider_rejection_proven is expected_provider


def test_inspect_accepts_only_paired_verified_redirect_projection_inputs() -> None:
    parameters = inspect.signature(LineAccountLinkIntentService.inspect).parameters
    assert "verified_redirect_evidence" in parameters
    assert "trusted_current_generation" in parameters


def _redirect_evidence(
    *,
    tenant_id: uuid.UUID,
    binding_id: uuid.UUID,
    intent_id: uuid.UUID,
    target_user_id: uuid.UUID,
    target_membership_id: uuid.UUID,
    attempt_id: uuid.UUID,
    link_session_id: uuid.UUID,
    created_at: datetime,
    reservation_at: datetime,
    provider_request_started_at: datetime,
    provider_response_received_at: datetime,
    provider_result_accepted_at: datetime,
    nonce_digest: str,
) -> object:
    issued_at = provider_result_accepted_at + timedelta(microseconds=1)
    admission = provider_request_started_at + timedelta(seconds=565)
    session_expires = provider_response_received_at + timedelta(seconds=660)
    return VerifiedV2RedirectEvidence(
        tenant_id=tenant_id,
        binding_id=binding_id,
        intent_id=intent_id,
        recovery_generation=3,
        issuer="line:provider:provider-1",
        target_user_id=target_user_id,
        target_membership_id=target_membership_id,
        attempt_id=attempt_id,
        link_session_id=link_session_id,
        handoff_digest=HANDOFF,
        subject_commitment=SUBJECT,
        flow_id=FLOW_ID,
        nonce_digest=nonce_digest,
        created_at=created_at,
        reservation_at=reservation_at,
        provider_request_started_at=provider_request_started_at,
        provider_response_received_at=provider_response_received_at,
        provider_admission_deadline=admission,
        session_expires_at=session_expires,
        issued_at=issued_at,
        expires_at=min(
            issued_at + timedelta(seconds=60),
            admission,
            session_expires - timedelta(seconds=60),
        ),
    )


def test_provider_commit_api_names_the_two_trusted_provider_times() -> None:
    parameters = inspect.signature(
        LineAccountLinkIntentService.commit_provider_result_with_session
    ).parameters
    assert "trusted_provider_request_started_at" in parameters
    assert "trusted_provider_response_received_at" in parameters
    assert "provider_result_at" not in parameters


def test_request_local_line_subject_repr_is_always_redacted() -> None:
    assert RequestLocalLineSubject is not None
    raw_subject = "U" + ("a" * 32)
    capsule = RequestLocalLineSubject(raw_subject)
    assert raw_subject not in repr(capsule)


def test_provider_timeline_validator_keeps_request_and_response_distinct() -> None:
    validator = getattr(
        LineAccountLinkIntentService, "_validated_provider_timeline", None
    )
    assert validator is not None
    reservation = NOW
    claim = reservation + timedelta(seconds=1)
    request_started = reservation + timedelta(seconds=4, microseconds=999999)
    response_received = reservation + timedelta(seconds=5)
    accepted = reservation + timedelta(seconds=7, microseconds=999999)
    assert validator(
        reservation_at=reservation,
        claim_at=claim,
        request_started_at=request_started,
        response_received_at=response_received,
        accepted_at=accepted,
    ) == (request_started, response_received)

    invalid_timelines = (
        (reservation + timedelta(seconds=5), response_received, accepted),
        (request_started, response_received, reservation + timedelta(seconds=8)),
        (claim - timedelta(microseconds=1), response_received, accepted),
        (request_started, request_started - timedelta(microseconds=1), accepted),
        (request_started, accepted + timedelta(microseconds=1), accepted),
    )
    for invalid_request, invalid_response, invalid_accepted in invalid_timelines:
        with pytest.raises(LineAccountLinkIntentError) as rejected:
            validator(
                reservation_at=reservation,
                claim_at=claim,
                request_started_at=invalid_request,
                response_received_at=invalid_response,
                accepted_at=invalid_accepted,
            )
        assert rejected.value.code is LineAccountLinkIntentErrorCode.INVALID_INPUT


class MutableClock:
    def __init__(self, value: datetime = NOW) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


class AdvancingClock(MutableClock):
    def __init__(
        self,
        value: datetime = NOW,
        *,
        step: timedelta = timedelta(microseconds=250),
    ) -> None:
        super().__init__(value)
        self.step = step

    def __call__(self) -> datetime:
        current = self.value
        self.value += self.step
        return current


def test_inspect_enforces_bound_owner_without_assigning_an_unbound_intent() -> None:
    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    intent_id = uuid.uuid4()
    owner_user_id = uuid.uuid4()
    owner_membership_id = uuid.uuid4()
    other_user_id = uuid.uuid4()
    other_membership_id = uuid.uuid4()
    active_binding = SimpleNamespace(status="ACTIVE")

    def pending_intent(
        *,
        target_user_id: uuid.UUID | None,
        target_membership_id: uuid.UUID | None,
    ) -> LineAccountLinkIntent:
        return LineAccountLinkIntent(
            intent_id=intent_id,
            tenant_id=tenant_id,
            binding_id=binding_id,
            protocol_version=PROTOCOL,
            recovery_generation=3,
            handoff_digest=HANDOFF,
            source_event_digest=SOURCE_EVENT,
            subject_commitment=SUBJECT,
            created_at=NOW,
            cta_dispatch_committed_at=NOW + timedelta(seconds=1),
            activation_expires_at=NOW + timedelta(seconds=3601),
            ready_at=NOW + timedelta(seconds=2),
            human_expires_at=NOW + timedelta(seconds=3602),
            absolute_not_after=NOW + timedelta(seconds=7893),
            target_user_id=target_user_id,
            target_membership_id=target_membership_id,
            state="PENDING_HUMAN",
            state_version=4,
            updated_at=NOW + timedelta(seconds=2),
        )

    class InspectHarness(LineAccountLinkIntentService):
        def __init__(self, intent: LineAccountLinkIntent) -> None:
            super().__init__(clock=lambda: NOW + timedelta(seconds=3))
            self.intent = intent
            self.calls: list[str] = []

        def _locked_intent(self, *_args: object, **_kwargs: object) -> LineAccountLinkIntent:
            self.calls.append("locked_intent")
            return self.intent

        def _active_full_authority(self, *_args: object, **_kwargs: object) -> object:
            self.calls.append("active_full_authority")
            return active_binding

        def _binding_is_active(self, *_args: object, **_kwargs: object) -> bool:
            self.calls.append("binding_is_active")
            return True

        def _resolve_terminal_completion(self, *_args: object, **_kwargs: object) -> object:
            self.calls.append("resolve_terminal_completion")
            raise AssertionError("pending human inspection must not resolve a completion")

        def _locked_committed_completion(self, *_args: object, **_kwargs: object) -> object:
            self.calls.append("locked_committed_completion")
            raise AssertionError("pending human inspection must not read a completion session")

        def _record_event(self, *_args: object, **_kwargs: object) -> None:
            self.calls.append("record_event")
            raise AssertionError("read-only inspection must not create an event")

    assigned = pending_intent(
        target_user_id=owner_user_id,
        target_membership_id=owner_membership_id,
    )
    assigned_service = InspectHarness(assigned)
    with Session() as db:
        with pytest.raises(LineAccountLinkIntentError) as rejected:
            assigned_service.inspect(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                intent_id=intent_id,
                authenticated_user_id=other_user_id,
                authenticated_membership_id=other_membership_id,
            )
        assert rejected.value.code is LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
        assert assigned_service.calls == ["locked_intent"]
        assert assigned.state == "PENDING_HUMAN"
        assert assigned.state_version == 4
        assert assigned.target_user_id == owner_user_id
        assert assigned.target_membership_id == owner_membership_id

        assigned_service.calls.clear()
        snapshot = assigned_service.inspect(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            intent_id=intent_id,
            authenticated_user_id=owner_user_id,
            authenticated_membership_id=owner_membership_id,
        )
        assert snapshot.state == "PENDING_HUMAN"
        assert snapshot.target_user_id == owner_user_id
        assert snapshot.target_membership_id == owner_membership_id
        assert assigned_service.calls == [
            "locked_intent",
            "active_full_authority",
            "binding_is_active",
        ]

    unassigned = pending_intent(target_user_id=None, target_membership_id=None)
    unassigned_service = InspectHarness(unassigned)
    with Session() as db:
        snapshot = unassigned_service.inspect(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            intent_id=intent_id,
            authenticated_user_id=owner_user_id,
            authenticated_membership_id=owner_membership_id,
        )
        assert snapshot.state == "PENDING_HUMAN"
        assert snapshot.target_user_id is None
        assert snapshot.target_membership_id is None
        assert unassigned.target_user_id is None
        assert unassigned.target_membership_id is None
        assert unassigned.reserved_flow_digest is None
        assert unassigned.attempt_id is None
        assert unassigned.link_session_id is None
        assert unassigned.state_version == 4
        assert unassigned_service.calls == [
            "locked_intent",
            "active_full_authority",
            "binding_is_active",
        ]


def _database_url() -> str:
    return (
        "postgresql+psycopg://"
        f"{os.environ.get('POSTGRES_USER', 'aibox')}:"
        f"{os.environ.get('POSTGRES_PASSWORD', 'test-only')}@"
        f"{os.environ.get('POSTGRES_HOST', '127.0.0.1')}:"
        f"{os.environ.get('POSTGRES_PORT', '5432')}/"
        f"{os.environ.get('POSTGRES_DB', 'aibox')}"
    )


@pytest.fixture(scope="session")
def engine() -> Engine:
    if os.environ.get("RUN_DATABASE_INTEGRATION") != "1":
        pytest.skip("requires an explicitly isolated PostgreSQL test database")
    value = create_engine(_database_url(), pool_pre_ping=True)
    yield value
    value.dispose()


@pytest.fixture(scope="session")
def factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture(autouse=True)
def clean_database(request: pytest.FixtureRequest) -> None:
    if os.environ.get("RUN_DATABASE_INTEGRATION") != "1":
        return
    engine = request.getfixturevalue("engine")
    with engine.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))


def test_authority_lock_helper_uses_the_reviewed_entity_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[type[object]] = []
    rows = {
        Tenant: SimpleNamespace(status="ACTIVE"),
        User: SimpleNamespace(status="ACTIVE"),
        TenantMembership: SimpleNamespace(membership_status="ACTIVE"),
        LineChannelBinding: SimpleNamespace(status="ACTIVE"),
    }

    def scalar(_session: Session, statement):
        entity = statement.column_descriptions[0]["entity"]
        observed.append(entity)
        return rows[entity]

    monkeypatch.setattr(Session, "scalar", scalar)
    db = Session()
    LineAccountLinkIntentService._locked_full_authority(
        db,
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        membership_id=uuid.uuid4(),
    )
    assert observed == [Tenant, User, TenantMembership, LineChannelBinding]


def test_v2_uses_the_existing_shared_handoff_and_context_advisory_domains() -> None:
    observed: list[int] = []

    class FakeDatabase:
        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def execute(self, statement):
            parameters = statement.compile().params
            observed.append(next(iter(parameters.values())))

    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    membership_id = uuid.uuid4()
    LineAccountLinkIntentService._shared_advisory_lock(
        FakeDatabase(), "HandoffDigest", HANDOFF
    )
    LineAccountLinkIntentService._shared_advisory_lock(
        FakeDatabase(), "Context", tenant_id, binding_id, membership_id
    )
    issuer = "line:provider:provider-1"
    identity_key = f"LINE:{len(issuer)}:{issuer}:U" + ("a" * 32)
    LineAccountLinkIntentService._shared_advisory_lock(
        FakeDatabase(), "IdentitySubject", identity_key
    )
    assert observed == [
        _advisory_lock_id("HandoffDigest", HANDOFF),
        _advisory_lock_id("Context", tenant_id, binding_id, membership_id),
        _advisory_lock_id("IdentitySubject", identity_key),
    ]


def test_intent_lock_is_preceded_by_shared_handoff_and_known_context_locks() -> None:
    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    membership_id = uuid.uuid4()
    intent_id = uuid.uuid4()
    operations: list[object] = []
    intent = SimpleNamespace(
        protocol_version=PROTOCOL,
        handoff_digest=HANDOFF,
        target_membership_id=membership_id,
    )

    class CandidateResult:
        def __init__(self, target_membership_id):
            self._target_membership_id = target_membership_id

        def one_or_none(self):
            return HANDOFF, self._target_membership_id

    class FakeDatabase:
        read_count = 0

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def execute(self, statement):
            if self.read_count == 0:
                self.read_count += 1
                operations.append("candidate")
                return CandidateResult(None)
            if self.read_count == 1 and len(operations) == 2:
                self.read_count += 1
                operations.append("reread")
                return CandidateResult(membership_id)
            lock_id = next(iter(statement.compile().params.values()))
            operations.append(lock_id)
            return None

        def scalar(self, statement):
            operations.append("intent")
            return intent

    assert LineAccountLinkIntentService._locked_intent(
        FakeDatabase(),
        tenant_id=tenant_id,
        binding_id=binding_id,
        intent_id=intent_id,
        target_membership_id_for_lock=uuid.uuid4(),
    ) is intent
    assert operations == [
        "candidate",
        _advisory_lock_id("HandoffDigest", HANDOFF),
        "reread",
        _advisory_lock_id("Context", tenant_id, binding_id, membership_id),
        "intent",
    ]


def test_first_reservation_context_lock_allows_unassigned_intent_target() -> None:
    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    membership_id = uuid.uuid4()
    intent_id = uuid.uuid4()
    operations: list[object] = []
    intent = SimpleNamespace(
        protocol_version=PROTOCOL,
        handoff_digest=HANDOFF,
        target_membership_id=None,
    )

    class CandidateResult:
        def one_or_none(self):
            return HANDOFF, None

    class FakeDatabase:
        read_count = 0

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def execute(self, statement):
            if self.read_count == 0:
                self.read_count += 1
                operations.append("candidate")
                return CandidateResult()
            if self.read_count == 1 and len(operations) == 2:
                self.read_count += 1
                operations.append("reread")
                return CandidateResult()
            lock_id = next(iter(statement.compile().params.values()))
            operations.append(lock_id)
            return None

        def scalar(self, _statement):
            operations.append("intent")
            return intent

    assert LineAccountLinkIntentService._locked_intent(
        FakeDatabase(),
        tenant_id=tenant_id,
        binding_id=binding_id,
        intent_id=intent_id,
        target_membership_id_for_lock=membership_id,
    ) is intent
    assert operations == [
        "candidate",
        _advisory_lock_id("HandoffDigest", HANDOFF),
        "reread",
        _advisory_lock_id("Context", tenant_id, binding_id, membership_id),
        "intent",
    ]


def test_multi_intent_collision_lock_query_has_stable_order() -> None:
    builder = getattr(
        LineAccountLinkIntentService, "_conflicting_intents_statement", None
    )
    assert builder is not None
    statement = builder(
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        handoff_digest=HANDOFF,
        source_event_digest=SOURCE_EVENT,
        subject_commitment=SUBJECT,
        lock=True,
    )
    normalized = " ".join(str(statement).lower().split())
    assert "order by line_account_link_intents.intent_id" in normalized


def test_committed_completion_lookup_also_locks_consumed_session() -> None:
    completion = SimpleNamespace(identity_link_id=None)

    class FakeDatabase:
        def scalar(self, _statement):
            return completion

    intent = SimpleNamespace(
        state="CONSUMED",
        target_user_id=uuid.uuid4(),
        target_membership_id=uuid.uuid4(),
        link_session_id=uuid.uuid4(),
        provider_result_accepted_at=NOW,
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
    )
    assert LineAccountLinkIntentService._locked_committed_completion(
        FakeDatabase(), intent
    ) == (completion, None)


def test_terminal_completion_resolver_uses_session_then_fresh_event_lock() -> None:
    resolver = getattr(
        LineAccountLinkIntentService, "_resolve_terminal_completion", None
    )
    assert resolver is not None
    source = inspect.getsource(resolver)
    candidate_event_read = source.index('Event.payload["link_session_id"]')
    session_lock = source.index("select(LineAccountLinkSession)")
    fresh_event_lock = source.index("select(Event)")
    assert candidate_event_read < session_lock < fresh_event_lock
    assert ".execution_options(populate_existing=True)" in source
    assert ".with_for_update()" in source


def test_terminal_inspect_locks_full_authority_before_completion_resolution() -> None:
    source = inspect.getsource(LineAccountLinkIntentService.inspect)
    terminal_authority = source.index("_locked_full_authority")
    resolver = source.index("_resolve_terminal_completion")
    assert terminal_authority < resolver


def test_provider_winner_flushes_new_session_before_identity_subject_lock() -> None:
    source = inspect.getsource(
        LineAccountLinkIntentService.commit_provider_result_with_session
    )
    assert "db.flush([completion])" in source
    winner_flush = source.index("db.flush([completion])")
    winner_identity_lock = source.index(
        "subject_eligible = self._revalidate_subject_eligibility"
    )
    assert winner_flush < winner_identity_lock

    loser = source.index('if intent.state in ("SESSION_COMMITTED", "CONSUMED")')
    loser_expunge = source.index("db.expunge(candidate)", loser)
    existing_session_lock = source.index("_locked_committed_completion", loser)
    loser_identity_lock = source.index("_revalidate_subject_eligibility", loser)
    assert loser_expunge < existing_session_lock < loser_identity_lock


def test_v2_redirect_commit_uses_global_lock_order_and_trusted_post_lock_clock(
) -> None:
    source = inspect.getsource(LineAccountLinkIntentService.commit_redirect)
    intent_lock = source.index("self._locked_intent")
    authority_lock = source.index("self._locked_full_authority")
    session_lock = source.index("self._locked_committed_completion")
    trusted_clock = source.index("self._now()")
    assert intent_lock < authority_lock < session_lock < trusted_clock
    assert "human_expires_at" not in source


def test_v1_redirect_and_signed_completion_lock_related_v2_intent_in_order() -> None:
    mark_source = inspect.getsource(LineAccountLinkService.mark_redirect_committed)
    mark_context_advisory = mark_source.index("_lock_context_advisory")
    mark_intent = mark_source.index("_lock_related_v2_intent")
    mark_tenant = mark_source.index("tenant, user, membership = _lock_context")
    mark_session = mark_source.index("_lock_link_session")
    assert mark_context_advisory < mark_intent < mark_tenant < mark_session
    assert "if related_v2_intent is not None" in mark_source

    complete_source = inspect.getsource(LineAccountLinkService.complete)
    complete_context_advisory = complete_source.index("_lock_context_advisory")
    complete_intent = complete_source.index("_lock_related_v2_intent")
    complete_tenant = complete_source.index(
        "tenant, user, membership = _lock_context"
    )
    complete_session = complete_source.index("_lock_link_session")
    assert (
        complete_context_advisory
        < complete_intent
        < complete_tenant
        < complete_session
    )
    assert "_v2_intent_matches_session" in complete_source


def _secret(db: Session, tenant_id: uuid.UUID, kind: str) -> uuid.UUID:
    secret_id = uuid.uuid4()
    db.execute(
        secret_records.insert().values(
            secret_id=secret_id,
            tenant_id=tenant_id,
            secret_type=kind,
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


def _seed_authority(
    db: Session, *, suffix: int = 1
) -> tuple[Tenant, User, TenantMembership, LineChannelBinding]:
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
    binding = LineChannelBinding(
        tenant_id=tenant.tenant_id,
        line_provider_id=f"provider-{suffix}",
        line_channel_id=f"channel-{suffix}",
        line_destination=f"U{suffix:032x}",
        channel_secret_ref=_secret(db, tenant.tenant_id, "LINE_CHANNEL_SECRET"),
        channel_access_token_ref=_secret(
            db, tenant.tenant_id, "LINE_CHANNEL_ACCESS_TOKEN"
        ),
        status="ACTIVE",
        last_validated_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )
    db.add(binding)
    db.commit()
    return tenant, user, membership, binding


def _service(clock: MutableClock, *attempts: uuid.UUID) -> LineAccountLinkIntentService:
    attempt_values = iter(attempts)
    first_call = True

    def next_uuid() -> uuid.UUID:
        nonlocal first_call
        if first_call:
            first_call = False
            return uuid.uuid4()
        return next(attempt_values, uuid.uuid4())

    return LineAccountLinkIntentService(
        clock=clock,
        uuid_source=next_uuid,
        subject_commitment_factory=lambda **values: hashlib.sha256(
            values["line_user_id"].encode("ascii")
        ).hexdigest(),
    )


def _create(
    service: LineAccountLinkIntentService,
    db: Session,
    tenant: Tenant,
    binding: LineChannelBinding,
    *,
    handoff_digest: str = HANDOFF,
    source_event_digest: str = SOURCE_EVENT,
    subject_commitment: str = SUBJECT,
):
    return service.create_pending_delivery(
        db,
        tenant_id=tenant.tenant_id,
        binding_id=binding.binding_id,
        protocol_version=PROTOCOL,
        recovery_generation=3,
        handoff_digest=handoff_digest,
        source_event_digest=source_event_digest,
        subject_commitment=subject_commitment,
    ).snapshot


def _activate(
    service: LineAccountLinkIntentService,
    clock: MutableClock,
    db: Session,
    tenant: Tenant,
    binding: LineChannelBinding,
):
    created = _create(service, db, tenant, binding)
    clock.value = NOW + timedelta(seconds=15, microseconds=-1)
    dispatched = service.commit_cta_dispatch(
        db,
        tenant_id=tenant.tenant_id,
        binding_id=binding.binding_id,
        intent_id=created.intent_id,
        deterministic_no_side_effect=False,
    )
    clock.value = dispatched.activation_expires_at - timedelta(microseconds=1)
    return service.activate_human_window(
        db,
        tenant_id=tenant.tenant_id,
        binding_id=binding.binding_id,
        handoff_digest=HANDOFF,
    )


def _reserve(
    service: LineAccountLinkIntentService,
    clock: MutableClock,
    db: Session,
    tenant: Tenant,
    user: User,
    membership: TenantMembership,
    binding: LineChannelBinding,
):
    ready = _activate(service, clock, db, tenant, binding)
    clock.value = ready.human_expires_at - timedelta(microseconds=1)
    return service.reserve_issuance(
        db,
        tenant_id=tenant.tenant_id,
        binding_id=binding.binding_id,
        intent_id=ready.intent_id,
        target_user_id=user.user_id,
        target_membership_id=membership.membership_id,
        line_subject=RequestLocalLineSubject(LINE_USER),
        reserved_flow_digest=FLOW,
        expected_state_version=ready.state_version,
    )


def _session(reserved, *, created_at: datetime) -> LineAccountLinkSession:
    return LineAccountLinkSession(
        link_session_id=uuid.uuid4(),
        tenant_id=reserved.tenant_id,
        binding_id=reserved.binding_id,
        membership_id=reserved.target_membership_id,
        user_id=reserved.target_user_id,
        nonce_digest=hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
        handoff_digest=HANDOFF,
        status="PENDING",
        expires_at=created_at + timedelta(seconds=660),
        created_at=created_at,
        updated_at=created_at,
    )


def _committed_redirect_setup(
    service: LineAccountLinkIntentService,
    clock: MutableClock,
    db: Session,
    tenant: Tenant,
    user: User,
    membership: TenantMembership,
    binding: LineChannelBinding,
):
    reserved = _reserve(service, clock, db, tenant, user, membership, binding)
    clock.value = reserved.reservation_at + timedelta(seconds=1)
    started = service.mark_provider_call_started(
        db,
        tenant_id=tenant.tenant_id,
        binding_id=binding.binding_id,
        intent_id=reserved.intent_id,
        attempt_id=reserved.attempt_id,
        deterministic_no_side_effect=False,
    ).snapshot
    response_received_at = reserved.reservation_at + timedelta(seconds=2)
    clock.value = reserved.reservation_at + timedelta(seconds=3)
    completion = _session(started, created_at=clock.value)
    db.add(completion)
    committed = service.commit_provider_result_with_session(
        db,
        tenant_id=tenant.tenant_id,
        binding_id=binding.binding_id,
        intent_id=reserved.intent_id,
        attempt_id=reserved.attempt_id,
        target_user_id=user.user_id,
        target_membership_id=membership.membership_id,
        line_subject=RequestLocalLineSubject(LINE_USER),
        trusted_provider_request_started_at=started.provider_call_started_at,
        trusted_provider_response_received_at=response_received_at,
        link_session_id=completion.link_session_id,
    ).snapshot
    evidence = _redirect_evidence(
        tenant_id=tenant.tenant_id,
        binding_id=binding.binding_id,
        intent_id=committed.intent_id,
        target_user_id=user.user_id,
        target_membership_id=membership.membership_id,
        attempt_id=committed.attempt_id,
        link_session_id=completion.link_session_id,
        created_at=committed.created_at,
        reservation_at=committed.reservation_at,
        provider_request_started_at=committed.provider_call_started_at,
        provider_response_received_at=response_received_at,
        provider_result_accepted_at=committed.provider_result_accepted_at,
        nonce_digest=completion.nonce_digest,
    )
    clock.value = evidence.issued_at
    return committed, completion, evidence


def test_failed_completion_is_proven_without_caller_trigger_and_survives_restart(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        committed, completion, evidence = _committed_redirect_setup(
            service, clock, db, tenant, user, membership, binding
        )
        redirected = service.commit_redirect(
            db,
            evidence=evidence,
            trusted_current_generation=3,
        )
        assert redirected.disposition is V2RedirectCommitDisposition.COMMITTED_NOW
        assert completion.redirect_committed_at is not None
        clock.value += timedelta(seconds=1)
        completion.status = "FAILED"
        completion.completed_at = clock.value
        completion.updated_at = clock.value
        provider_event = Event(
            event_type="identity.link_failed",
            occurred_at=clock.value,
            tenant_id=tenant.tenant_id,
            actor_type="SYSTEM",
            source="gateway.line_account_link",
            severity="INFO",
            sensitivity="STANDARD",
            resource_type="line_channel_binding",
            resource_id=str(binding.binding_id),
            payload={
                "link_session_id": str(completion.link_session_id),
                "binding_id": str(binding.binding_id),
                "reason": "PROVIDER_FAILED",
                "result": "FAILED",
            },
        )
        db.add(provider_event)
        db.commit()

        first = service.inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=committed.intent_id,
            authenticated_user_id=user.user_id,
            authenticated_membership_id=membership.membership_id,
        )
        event_count = db.scalar(select(func.count(Event.event_id)))
        state_version = first.state_version

        restarted = _service(clock).inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=committed.intent_id,
            authenticated_user_id=user.user_id,
            authenticated_membership_id=membership.membership_id,
        )

        assert first.state == restarted.state == "FAILED"
        assert first.failure_reason_proven and restarted.failure_reason_proven
        assert first.provider_rejection_proven and restarted.provider_rejection_proven
        assert restarted.state_version == state_version
        assert db.scalar(select(func.count(Event.event_id))) == event_count


def test_v2_redirect_commit_is_atomic_idempotent_and_does_not_recheck_human_window(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        committed, completion, evidence = _committed_redirect_setup(
            service, clock, db, tenant, user, membership, binding
        )
        assert clock.value > committed.human_expires_at
        initial_version = committed.state_version
        result = service.commit_redirect(
            db,
            evidence=evidence,
            trusted_current_generation=3,
        )
        assert result.disposition is V2RedirectCommitDisposition.COMMITTED_NOW
        assert result.location_use_authorized
        assert result.snapshot.state == "SESSION_COMMITTED"
        assert result.snapshot.state_version == initial_version
        assert result.snapshot.completion_status == "PENDING"
        assert result.snapshot.redirect_committed_at == clock.value
        first_committed_at = completion.redirect_committed_at

        clock.value += timedelta(seconds=1)
        repeated = service.commit_redirect(
            db,
            evidence=evidence,
            trusted_current_generation=3,
        )
        assert repeated.disposition is V2RedirectCommitDisposition.ALREADY_COMMITTED
        assert not repeated.location_use_authorized
        assert repeated.snapshot.redirect_committed_at == first_committed_at


def test_inspect_redirect_projection_requires_exact_original_evidence(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        _committed, _completion, evidence = _committed_redirect_setup(
            service, clock, db, tenant, user, membership, binding
        )
        projected = service.inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=evidence.intent_id,
            verified_redirect_evidence=evidence,
            trusted_current_generation=3,
        )
        assert projected.redirect_eligible
        assert projected.completion_status == "PENDING"
        assert projected.redirect_committed_at is None

        tampered = replace(evidence, nonce_digest="f" * 64)
        rejected_projection = service.inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=evidence.intent_id,
            verified_redirect_evidence=tampered,
            trusted_current_generation=3,
        )
        assert not rejected_projection.redirect_eligible


@pytest.mark.parametrize(
    "field_name",
    [
        "tenant_id",
        "binding_id",
        "intent_id",
        "target_user_id",
        "target_membership_id",
        "attempt_id",
        "link_session_id",
        "handoff_digest",
        "subject_commitment",
        "flow_id",
        "nonce_digest",
        "issuer",
        "recovery_generation",
        "created_at",
        "reservation_at",
        "provider_request_started_at",
        "provider_response_received_at",
        "provider_admission_deadline",
        "session_expires_at",
        "issued_at",
        "expires_at",
    ],
)
def test_v2_redirect_commit_rejects_field_tampering_without_mutation(
    factory: sessionmaker[Session], field_name: str
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        _committed, completion, evidence = _committed_redirect_setup(
            service, clock, db, tenant, user, membership, binding
        )
        replacement: object
        if field_name.endswith("_id") and field_name != "flow_id":
            replacement = uuid.uuid4()
        elif field_name in {
            "handoff_digest",
            "subject_commitment",
            "nonce_digest",
        }:
            replacement = "f" * 64
        elif field_name == "flow_id":
            replacement = "MTExMTExMTExMTExMTExMQ"
        elif field_name == "issuer":
            replacement = "line:provider:other"
        elif field_name == "recovery_generation":
            replacement = 4
        else:
            replacement = getattr(evidence, field_name) + timedelta(microseconds=1)
        tampered = replace(evidence, **{field_name: replacement})
        with pytest.raises(LineAccountLinkIntentError) as rejected:
            service.commit_redirect(
                db,
                evidence=tampered,
                trusted_current_generation=3,
            )
        assert rejected.value.code in {
            LineAccountLinkIntentErrorCode.NOT_FOUND,
            LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH,
        }
        assert db.get(
            LineAccountLinkSession, completion.link_session_id
        ).redirect_committed_at is None


@pytest.mark.parametrize("deadline", ["ticket", "admission", "session", "absolute"])
def test_v2_redirect_commit_uses_strict_machine_deadlines(
    factory: sessionmaker[Session], deadline: str
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        committed, completion, evidence = _committed_redirect_setup(
            service, clock, db, tenant, user, membership, binding
        )
        deadlines = {
            "ticket": evidence.expires_at,
            "admission": evidence.provider_admission_deadline,
            "session": evidence.session_expires_at,
            "absolute": committed.absolute_not_after,
        }
        clock.value = deadlines[deadline]
        result = service.commit_redirect(
            db,
            evidence=evidence,
            trusted_current_generation=3,
        )
        assert result.disposition is V2RedirectCommitDisposition.NOT_REDIRECTABLE
        assert not result.location_use_authorized
        assert db.get(
            LineAccountLinkSession, completion.link_session_id
        ).redirect_committed_at is None


@pytest.mark.parametrize("authority", ["tenant", "binding", "user", "membership"])
def test_v2_redirect_commit_revalidates_all_active_authority(
    factory: sessionmaker[Session], authority: str
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        _committed, completion, evidence = _committed_redirect_setup(
            service, clock, db, tenant, user, membership, binding
        )
        target = {
            "tenant": tenant,
            "binding": binding,
            "user": user,
            "membership": membership,
        }[authority]
        if authority == "membership":
            target.membership_status = "DISABLED"
        elif authority == "binding":
            target.status = "RETIRED"
        else:
            target.status = "DISABLED"
        db.commit()
        result = service.commit_redirect(
            db,
            evidence=evidence,
            trusted_current_generation=3,
        )
        assert result.disposition is V2RedirectCommitDisposition.NOT_REDIRECTABLE
        assert db.get(
            LineAccountLinkSession, completion.link_session_id
        ).redirect_committed_at is None


def test_v2_redirect_commit_rejects_stale_generation_and_terminal_completion(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        _committed, completion, evidence = _committed_redirect_setup(
            service, clock, db, tenant, user, membership, binding
        )
        with pytest.raises(LineAccountLinkIntentError) as stale:
            service.commit_redirect(
                db,
                evidence=evidence,
                trusted_current_generation=4,
            )
        assert stale.value.code is LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
        assert completion.redirect_committed_at is None

        completion.status = "EXPIRED"
        completion.completed_at = clock.value
        db.commit()
        terminal = service.commit_redirect(
            db,
            evidence=evidence,
            trusted_current_generation=3,
        )
        assert terminal.disposition is V2RedirectCommitDisposition.NOT_REDIRECTABLE
        assert not terminal.location_use_authorized
        assert terminal.snapshot.completion_status == "EXPIRED"
        assert terminal.snapshot.redirect_committed_at is None


def test_two_v2_redirect_workers_have_one_location_winner(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        _committed, _completion, evidence = _committed_redirect_setup(
            service, clock, db, tenant, user, membership, binding
        )
    barrier = Barrier(2)

    def commit() -> V2RedirectCommitDisposition:
        with factory() as db:
            barrier.wait()
            return service.commit_redirect(
                db,
                evidence=evidence,
                trusted_current_generation=3,
            ).disposition

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            future.result()
            for future in (pool.submit(commit), pool.submit(commit))
        ]
    assert results.count(V2RedirectCommitDisposition.COMMITTED_NOW) == 1
    assert results.count(V2RedirectCommitDisposition.ALREADY_COMMITTED) == 1


def _complete_line_link(
    db: Session,
    completion: LineAccountLinkSession,
    user: User,
    *,
    status: str = "ACTIVE",
) -> IdentityLink:
    identity_link = IdentityLink(
        user_id=user.user_id,
        provider="LINE",
        issuer="https://access.line.me",
        provider_subject=f"U{uuid.uuid4().hex}",
        status=status,
        linked_at=completion.created_at,
        revoked_at=(completion.created_at if status != "ACTIVE" else None),
        metadata_json={},
    )
    db.add(identity_link)
    db.flush()
    completion.status = "CONSUMED"
    completion.redirect_committed_at = completion.created_at
    completion.completed_at = completion.created_at
    completion.identity_link_id = identity_link.identity_link_id
    db.commit()
    return identity_link


def _trigger_event(db: Session, tenant: Tenant) -> Event:
    event = Event(
        event_type="identity.line_link_intent.user_trigger",
        schema_version="1",
        occurred_at=NOW,
        tenant_id=tenant.tenant_id,
        actor_type="USER",
        actor_id=uuid.uuid4(),
        source="gateway",
        severity="INFO",
        sensitivity="STANDARD",
        correlation_id=str(uuid.uuid4()),
        resource_type="LINE_ACCOUNT_LINK_INTENT",
        resource_id="user-trigger",
        payload={},
    )
    db.add(event)
    db.commit()
    return event


def test_create_is_bounded_and_deduplicates_event_or_live_subject(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, _, _, binding = _seed_authority(db)
        first = _create(service, db, tenant, binding)
        by_event = _create(service, db, tenant, binding, handoff_digest="a" * 64)
        by_subject = _create(
            service,
            db,
            tenant,
            binding,
            handoff_digest="b" * 64,
            source_event_digest="c" * 64,
        )
        assert first.intent_id == by_event.intent_id == by_subject.intent_id
        assert first.absolute_not_after == NOW + timedelta(seconds=7893)
        assert first.state_version == 1
        assert db.scalar(select(func.count()).select_from(LineAccountLinkIntent)) == 1


def test_direct_pending_window_starts_at_dispatch_and_does_not_extend_on_replay(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, _, _, binding = _seed_authority(db)
        created = service.create_pending_delivery(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            protocol_version="LINE_DIRECT_LINK_V3",
            recovery_generation=3,
            handoff_digest=HANDOFF,
            source_event_digest=SOURCE_EVENT,
            subject_commitment=SUBJECT,
        ).snapshot
        clock.value = NOW + timedelta(seconds=1)
        dispatched = service.commit_cta_dispatch(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            deterministic_no_side_effect=False,
        )
        clock.value = NOW + timedelta(seconds=2)
        ready = service.activate_direct_window(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            handoff_digest=HANDOFF,
            trusted_current_generation=3,
        )
        assert ready.state == "PENDING_DIRECT"
        assert ready.ready_at == dispatched.cta_dispatch_committed_at
        assert ready.human_expires_at == ready.ready_at + timedelta(hours=1)
        clock.value = ready.ready_at + timedelta(minutes=59)
        replay = service.activate_direct_window(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            handoff_digest=HANDOFF,
            trusted_current_generation=3,
        )
        assert replay == ready
        same_subject = service.create_pending_delivery(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            protocol_version="LINE_DIRECT_LINK_V3",
            recovery_generation=3,
            handoff_digest="b" * 64,
            source_event_digest="c" * 64,
            subject_commitment=SUBJECT,
        )
        assert same_subject.disposition is PendingDeliveryCreationDisposition.EXISTING
        assert same_subject.snapshot.intent_id == ready.intent_id
        with pytest.raises(LineAccountLinkIntentError) as stale_generation:
            service.activate_direct_window(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                handoff_digest=HANDOFF,
                trusted_current_generation=4,
            )
        assert stale_generation.value.code is LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
        clock.value = ready.human_expires_at
        expired = service.activate_direct_window(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            handoff_digest=HANDOFF,
            trusted_current_generation=3,
        )
        assert expired.state == "EXPIRED"
        assert expired.reason_code == "HUMAN_WINDOW_EXPIRED"


@pytest.mark.parametrize("offset_seconds", [-1, 0, 1])
@pytest.mark.parametrize("request_kind", ["fresh", "same_event", "same_handoff"])
def test_direct_expiry_reissue_preserves_exact_replay(
    factory: sessionmaker[Session], request_kind: str, offset_seconds: int,
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, _, _, binding = _seed_authority(db)
        args = dict(
            tenant_id=tenant.tenant_id, binding_id=binding.binding_id,
            protocol_version="LINE_DIRECT_LINK_V3", recovery_generation=3,
            subject_commitment=SUBJECT,
        )
        old = service.create_pending_delivery(
            db, **args, handoff_digest=HANDOFF, source_event_digest=SOURCE_EVENT,
        ).snapshot
        clock.value = NOW + timedelta(seconds=1)
        service.commit_cta_dispatch(
            db, tenant_id=tenant.tenant_id, binding_id=binding.binding_id,
            intent_id=old.intent_id, deterministic_no_side_effect=False,
        )
        ready = service.activate_direct_window(
            db, tenant_id=tenant.tenant_id, binding_id=binding.binding_id,
            handoff_digest=HANDOFF, trusted_current_generation=3,
        )
        clock.value = ready.human_expires_at + timedelta(seconds=offset_seconds)
        result = service.create_pending_delivery(
            db, **args,
            handoff_digest=HANDOFF if request_kind == "same_handoff" else "b" * 64,
            source_event_digest=SOURCE_EVENT if request_kind == "same_event" else "c" * 64,
        )
        old_row = db.get(LineAccountLinkIntent, old.intent_id)
        if request_kind == "fresh" and offset_seconds >= 0:
            assert result.disposition is PendingDeliveryCreationDisposition.CREATED_NOW
            assert result.snapshot.intent_id != old.intent_id
            assert result.snapshot.state == "PENDING_DELIVERY"
            assert old_row.state == "EXPIRED"
            assert old_row.reason_code == "HUMAN_WINDOW_EXPIRED"
            assert old_row.state_version == ready.state_version + 1
            assert db.get(Event, old_row.audit_event_id).event_type == "identity.line_link_intent.expired"
            assert db.scalar(select(func.count()).select_from(LineAccountLinkIntent)) == 2
        else:
            assert result.disposition is PendingDeliveryCreationDisposition.EXISTING
            assert result.snapshot.intent_id == old.intent_id
            assert old_row.state == "PENDING_DIRECT"
            assert old_row.state_version == ready.state_version
            assert db.scalar(select(func.count()).select_from(LineAccountLinkIntent)) == 1
        assert db.scalar(select(func.count()).select_from(LineAccountLinkIntent).where(
            LineAccountLinkIntent.subject_commitment == SUBJECT,
            LineAccountLinkIntent.state.in_(["PENDING_DIRECT", "PENDING_DELIVERY"]),
        )) == 1


def test_restore_fence_expires_pending_direct_link_without_consuming_it(
    factory: sessionmaker[Session],
) -> None:
    from app.line_restore_fence import expire_pending_direct_intents

    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        created = service.create_pending_delivery(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            protocol_version="LINE_DIRECT_LINK_V3",
            recovery_generation=3,
            handoff_digest=HANDOFF,
            source_event_digest=SOURCE_EVENT,
            subject_commitment=SUBJECT,
        ).snapshot
        clock.value = NOW + timedelta(seconds=1)
        service.commit_cta_dispatch(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            deterministic_no_side_effect=False,
        )
        clock.value = NOW + timedelta(seconds=2)
        ready = service.activate_direct_window(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            handoff_digest=HANDOFF,
            trusted_current_generation=3,
        )
        assert ready.state == "PENDING_DIRECT"

        assert expire_pending_direct_intents(db, now=clock.value) == 1
        db.commit()
        db.expire_all()
        fenced = db.get(LineAccountLinkIntent, created.intent_id)
        assert fenced is not None
        assert fenced.state == "EXPIRED"
        assert fenced.reason_code == "RECOVERY_REPLAY_FENCE"
        assert fenced.state_version == ready.state_version + 1
        assert expire_pending_direct_intents(db, now=clock.value) == 0
        with pytest.raises(LineAccountLinkIntentError) as replay:
            service.complete_direct(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=created.intent_id,
                handoff_digest=HANDOFF,
                trusted_current_generation=3,
                issuer=f"line:provider:{binding.line_provider_id}",
                line_subject=RequestLocalLineSubject(LINE_USER),
                target_user_id=user.user_id,
                target_membership_id=membership.membership_id,
                trace_id="restored-replay",
            )
        assert replay.value.code is LineAccountLinkIntentErrorCode.INVALID_STATE
        assert db.scalar(select(func.count()).select_from(IdentityLink)) == 0


def test_restore_fence_expires_undispatched_v3_handoff(
    factory: sessionmaker[Session],
) -> None:
    from app.line_restore_fence import expire_pending_direct_intents

    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, _, _, binding = _seed_authority(db)
        created = service.create_pending_delivery(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            protocol_version="LINE_DIRECT_LINK_V3",
            recovery_generation=3,
            handoff_digest=HANDOFF,
            source_event_digest=SOURCE_EVENT,
            subject_commitment=SUBJECT,
        ).snapshot
        assert created.state == "PENDING_DELIVERY"

        assert expire_pending_direct_intents(db, now=NOW + timedelta(seconds=1)) == 1
        db.commit()
        db.expire_all()
        fenced = db.get(LineAccountLinkIntent, created.intent_id)
        assert fenced is not None
        assert fenced.state == "EXPIRED"
        assert fenced.reason_code == "RECOVERY_REPLAY_FENCE"


def test_restore_fence_preserves_completed_direct_binding(
    factory: sessionmaker[Session],
) -> None:
    from app.line_restore_fence import expire_pending_direct_intents

    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        created = service.create_pending_delivery(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            protocol_version="LINE_DIRECT_LINK_V3",
            recovery_generation=3,
            handoff_digest=HANDOFF,
            source_event_digest=SOURCE_EVENT,
            subject_commitment=SUBJECT,
        ).snapshot
        clock.value = NOW + timedelta(seconds=1)
        service.commit_cta_dispatch(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            deterministic_no_side_effect=False,
        )
        clock.value = NOW + timedelta(seconds=2)
        service.activate_direct_window(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            handoff_digest=HANDOFF,
            trusted_current_generation=3,
        )
        completed = service.complete_direct(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            handoff_digest=HANDOFF,
            trusted_current_generation=3,
            issuer=f"line:provider:{binding.line_provider_id}",
            line_subject=RequestLocalLineSubject(LINE_USER),
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            trace_id="completed-before-restore",
        )
        db.commit()

        assert expire_pending_direct_intents(db, now=clock.value) == 0
        db.commit()
        db.expire_all()
        intent = db.get(LineAccountLinkIntent, created.intent_id)
        link = db.get(IdentityLink, completed.identity_link_id)
        assert intent is not None and intent.state == "DIRECT_CONSUMED"
        assert intent.identity_link_id == completed.identity_link_id
        assert link is not None and link.status == "ACTIVE"
        assert link.user_id == user.user_id
        assert db.get(Event, intent.audit_event_id) is not None


def test_direct_completion_commits_link_intent_and_audit_once(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        created = service.create_pending_delivery(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            protocol_version="LINE_DIRECT_LINK_V3",
            recovery_generation=3,
            handoff_digest=HANDOFF,
            source_event_digest=SOURCE_EVENT,
            subject_commitment=SUBJECT,
        ).snapshot
        clock.value = NOW + timedelta(seconds=1)
        service.commit_cta_dispatch(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            deterministic_no_side_effect=False,
        )
        clock.value = NOW + timedelta(seconds=2)
        service.activate_direct_window(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            handoff_digest=HANDOFF,
            trusted_current_generation=3,
        )
        arguments = dict(
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            handoff_digest=HANDOFF,
            trusted_current_generation=3,
            issuer=f"line:provider:{binding.line_provider_id}",
            line_subject=RequestLocalLineSubject(LINE_USER),
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            trace_id="direct-link-test",
        )
        first = service.complete_direct(db, **arguments)
        assert first.disposition.value == "COMMITTED_NOW"
        assert not hasattr(first, "notification_allowed")
        persisted = db.get(LineAccountLinkIntent, created.intent_id)
        assert persisted.state == "DIRECT_CONSUMED"
        assert persisted.identity_link_id == first.identity_link_id
        assert persisted.target_user_id == user.user_id
        assert persisted.target_membership_id == membership.membership_id
        assert persisted.link_session_id is None
        assert persisted.notification_state == "UNKNOWN"
        link = db.get(IdentityLink, first.identity_link_id)
        assert link.provider == "LINE"
        assert link.issuer == arguments["issuer"]
        assert link.provider_subject == LINE_USER
        assert link.user_id == user.user_id
        assert link.status == "ACTIVE"
        assert db.get(Event, persisted.audit_event_id) is not None
        pending = service.pending_direct_notification(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            trusted_current_generation=3,
        )
        assert pending is not None
        assert pending.line_user_id == LINE_USER
        assert pending.account_display_name == user.primary_display_name
        assert pending.retry_key == uuid.uuid5(created.intent_id, "line-direct-link-success-push")
        # A process may stop after the Product commit but before its Provider call.
        assert service.pending_direct_notification(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            trusted_current_generation=3,
        ) == pending
        user.primary_display_name = "Renamed after first Provider attempt"
        db.commit()
        assert service.pending_direct_notification(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            trusted_current_generation=3,
        ) == pending
        before = (
            db.scalar(select(func.count()).select_from(IdentityLink)),
            db.scalar(select(func.count()).select_from(Event)),
        )
        replay = service.complete_direct(db, **arguments)
        assert replay.disposition.value == "ALREADY_CONSUMED"
        assert replay.identity_link_id == first.identity_link_id
        assert replay.account_display_name == first.account_display_name
        assert replay.account_display_name != user.primary_display_name
        assert before == (
            db.scalar(select(func.count()).select_from(IdentityLink)),
            db.scalar(select(func.count()).select_from(Event)),
        )
        service.mark_direct_notification_sent(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            trusted_current_generation=3,
            retry_key=pending.retry_key,
        )
        assert db.get(LineAccountLinkIntent, created.intent_id).notification_state == "SENT"
        assert service.pending_direct_notification(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            trusted_current_generation=3,
        ) is None


@pytest.mark.parametrize("mismatch", ("issuer", "subject"))
def test_direct_completion_rejects_wrong_line_authority_without_writes(
    factory: sessionmaker[Session], mismatch: str,
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        created = service.create_pending_delivery(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            protocol_version="LINE_DIRECT_LINK_V3",
            recovery_generation=3,
            handoff_digest=HANDOFF,
            source_event_digest=SOURCE_EVENT,
            subject_commitment=SUBJECT,
        ).snapshot
        clock.value = NOW + timedelta(seconds=1)
        service.commit_cta_dispatch(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            deterministic_no_side_effect=False,
        )
        clock.value = NOW + timedelta(seconds=2)
        service.activate_direct_window(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            handoff_digest=HANDOFF,
            trusted_current_generation=3,
        )
        issuer = f"line:provider:{binding.line_provider_id}"
        subject = LINE_USER
        if mismatch == "issuer":
            issuer = "line:provider:other"
        else:
            subject = "U" + ("b" * 32)
        event_count = db.scalar(select(func.count()).select_from(Event))
        with pytest.raises(LineAccountLinkIntentError) as rejected:
            service.complete_direct(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=created.intent_id,
                handoff_digest=HANDOFF,
                trusted_current_generation=3,
                issuer=issuer,
                line_subject=RequestLocalLineSubject(subject),
                target_user_id=user.user_id,
                target_membership_id=membership.membership_id,
                trace_id="direct-authority-negative",
            )
        assert rejected.value.code is LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
        db.expire_all()
        assert db.get(LineAccountLinkIntent, created.intent_id).state == "PENDING_DIRECT"
        assert db.scalar(select(func.count()).select_from(IdentityLink)) == 0
        assert db.scalar(select(func.count()).select_from(Event)) == event_count


def test_direct_notification_will_not_retry_beyond_provider_retry_key_lifetime(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        created = service.create_pending_delivery(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            protocol_version="LINE_DIRECT_LINK_V3",
            recovery_generation=3,
            handoff_digest=HANDOFF,
            source_event_digest=SOURCE_EVENT,
            subject_commitment=SUBJECT,
        ).snapshot
        clock.value = NOW + timedelta(seconds=1)
        service.commit_cta_dispatch(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            deterministic_no_side_effect=False,
        )
        clock.value = NOW + timedelta(seconds=2)
        service.activate_direct_window(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            handoff_digest=HANDOFF,
            trusted_current_generation=3,
        )
        service.complete_direct(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            handoff_digest=HANDOFF,
            trusted_current_generation=3,
            issuer=f"line:provider:{binding.line_provider_id}",
            line_subject=RequestLocalLineSubject(LINE_USER),
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            trace_id="direct-notification-window",
        )
        clock.value = NOW + timedelta(hours=23, seconds=3)
        assert service.pending_direct_notification(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            trusted_current_generation=3,
        ) is None
        assert db.get(LineAccountLinkIntent, created.intent_id).notification_state == "FAILED"


def test_direct_completion_rebinds_revoked_subject_to_second_user(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, first_user, first_membership, binding = _seed_authority(db)
        second_user = User(primary_display_name="Second user", status="ACTIVE")
        db.add(second_user)
        db.flush()
        second_membership = TenantMembership(
            tenant_id=tenant.tenant_id,
            user_id=second_user.user_id,
            membership_status="ACTIVE",
        )
        db.add(second_membership)
        db.commit()

        def ready_intent(handoff: str, source: str) -> uuid.UUID:
            created = service.create_pending_delivery(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                protocol_version="LINE_DIRECT_LINK_V3",
                recovery_generation=3,
                handoff_digest=handoff,
                source_event_digest=source,
                subject_commitment=SUBJECT,
            ).snapshot
            clock.value += timedelta(seconds=1)
            service.commit_cta_dispatch(
                db, tenant_id=tenant.tenant_id, binding_id=binding.binding_id,
                intent_id=created.intent_id, deterministic_no_side_effect=False,
            )
            clock.value += timedelta(seconds=1)
            service.activate_direct_window(
                db, tenant_id=tenant.tenant_id, binding_id=binding.binding_id,
                handoff_digest=handoff, trusted_current_generation=3,
            )
            return created.intent_id

        first_intent = ready_intent(HANDOFF, SOURCE_EVENT)
        common = dict(
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            trusted_current_generation=3,
            issuer=f"line:provider:{binding.line_provider_id}",
            line_subject=RequestLocalLineSubject(LINE_USER),
            trace_id="direct-rebind-test",
        )
        first = service.complete_direct(
            db, **common, intent_id=first_intent, handoff_digest=HANDOFF,
            target_user_id=first_user.user_id,
            target_membership_id=first_membership.membership_id,
        )
        clock.value += timedelta(seconds=1)
        assert LineAccountLinkService(clock=clock).revoke_self_line_link(
            db,
            context=AIBoxIdentityContext(
                external_identity=ExternalIdentity(
                    provider="KEYCLOAK",
                    issuer="https://identity.example.test/realms/aibox",
                    subject="first-user",
                    username="first-user",
                    email=None,
                    assurance="STANDARD",
                ),
                user=first_user,
                membership=first_membership,
                tenant=tenant,
                roles=[],
            ),
        )
        clock.value += timedelta(seconds=1)
        second_intent = ready_intent("b" * 64, "c" * 64)
        rebound = service.complete_direct(
            db, **common, intent_id=second_intent, handoff_digest="b" * 64,
            target_user_id=second_user.user_id,
            target_membership_id=second_membership.membership_id,
        )
        assert rebound.disposition.value == "COMMITTED_NOW"
        assert rebound.identity_link_id == first.identity_link_id
        link = db.get(IdentityLink, first.identity_link_id)
        assert link.user_id == second_user.user_id
        assert link.status == "ACTIVE"
        assert db.get(LineAccountLinkIntent, first_intent).target_user_id == first_user.user_id
        assert db.get(LineAccountLinkIntent, second_intent).target_user_id == second_user.user_id
        assert db.scalar(select(func.count()).select_from(IdentityLink)) == 1
        with pytest.raises(LineAccountLinkIntentError) as old_replay:
            service.complete_direct(
                db, **common, intent_id=first_intent, handoff_digest=HANDOFF,
                target_user_id=first_user.user_id,
                target_membership_id=first_membership.membership_id,
            )
        assert old_replay.value.code is LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH


def test_create_cross_context_collision_is_closed_and_utc_is_strict(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant_a, _, _, binding_a = _seed_authority(db, suffix=1)
        tenant_b, _, _, binding_b = _seed_authority(db, suffix=2)
        _create(service, db, tenant_a, binding_a)
        with pytest.raises(LineAccountLinkIntentError) as collision:
            _create(service, db, tenant_b, binding_b)
        assert collision.value.code is LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
        assert str(tenant_a.tenant_id) not in repr(collision.value)
        clock.value = NOW.replace(tzinfo=None)
        with pytest.raises(LineAccountLinkIntentError) as invalid_clock:
            _create(
                service,
                db,
                tenant_b,
                binding_b,
                handoff_digest="d" * 64,
                source_event_digest="e" * 64,
                subject_commitment="f" * 64,
            )
        assert invalid_clock.value.code is LineAccountLinkIntentErrorCode.INVALID_INPUT


@pytest.mark.parametrize(
    "protocol_version", ["LINE_ACCOUNT_LINK_V1", "LINE_ACCOUNT_LINK_V3"]
)
def test_create_rejects_unreviewed_protocol_versions(
    factory: sessionmaker[Session], protocol_version: str
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, _, _, binding = _seed_authority(db)
        with pytest.raises(LineAccountLinkIntentError) as rejected:
            service.create_pending_delivery(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                protocol_version=protocol_version,
                recovery_generation=3,
                handoff_digest=HANDOFF,
                source_event_digest=SOURCE_EVENT,
                subject_commitment=SUBJECT,
            )
        assert rejected.value.code.value == "UNSUPPORTED_PROTOCOL"
        assert db.scalar(select(func.count()).select_from(LineAccountLinkIntent)) == 0


def test_service_refuses_existing_v1_intent_without_mutating_it(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, _, _, binding = _seed_authority(db)
        legacy = LineAccountLinkIntent(
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            protocol_version="LINE_ACCOUNT_LINK_V1",
            recovery_generation=1,
            handoff_digest=HANDOFF,
            source_event_digest=SOURCE_EVENT,
            subject_commitment=SUBJECT,
            state="PENDING_DELIVERY",
            state_version=1,
            created_at=NOW,
            updated_at=NOW,
            absolute_not_after=NOW + timedelta(seconds=7893),
        )
        db.add(legacy)
        db.commit()
        with pytest.raises(LineAccountLinkIntentError) as rejected:
            service.inspect(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=legacy.intent_id,
            )
        assert rejected.value.code.value == "UNSUPPORTED_PROTOCOL"
        persisted = db.get(LineAccountLinkIntent, legacy.intent_id)
        assert persisted.protocol_version == "LINE_ACCOUNT_LINK_V1"
        assert persisted.state == "PENDING_DELIVERY"
        assert persisted.state_version == 1


def test_duplicate_create_race_returns_one_intent(
    factory: sessionmaker[Session],
) -> None:
    with factory() as db:
        tenant, _, _, binding = _seed_authority(db)
        tenant_id = tenant.tenant_id
        binding_id = binding.binding_id
    barrier = Barrier(2)

    def create() -> tuple[str, uuid.UUID]:
        with factory() as db:
            barrier.wait()
            result = LineAccountLinkIntentService().create_pending_delivery(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                protocol_version=PROTOCOL,
                recovery_generation=3,
                handoff_digest=HANDOFF,
                source_event_digest=SOURCE_EVENT,
                subject_commitment=SUBJECT,
            )
            return result.disposition.value, result.snapshot.intent_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = (pool.submit(create), pool.submit(create))
        outcomes = [future.result() for future in futures]
    assert {disposition for disposition, _ in outcomes} == {
        "CREATED_NOW",
        "EXISTING",
    }
    assert len({intent_id for _, intent_id in outcomes}) == 1
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(LineAccountLinkIntent)) == 1


def test_same_source_redelivery_is_existing_and_cannot_claim_creation_winner(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, _, _, binding = _seed_authority(db)
        first = service.create_pending_delivery(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            protocol_version=PROTOCOL,
            recovery_generation=3,
            handoff_digest=HANDOFF,
            source_event_digest=SOURCE_EVENT,
            subject_commitment=SUBJECT,
        )
        repeated = service.create_pending_delivery(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            protocol_version=PROTOCOL,
            recovery_generation=3,
            handoff_digest=HANDOFF,
            source_event_digest=SOURCE_EVENT,
            subject_commitment=SUBJECT,
        )
        assert first.disposition.value == "CREATED_NOW"
        assert repeated.disposition.value == "EXISTING"
        assert repeated.snapshot == first.snapshot
        assert not hasattr(repeated, "cta_dispatch_authorized")
        assert HANDOFF not in repr(repeated)
        assert SUBJECT not in repr(repeated)


def test_stale_identity_map_cannot_overwrite_a_concurrent_terminal_state(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as session_a:
        tenant, user, membership, binding = _seed_authority(session_a)
        ready = _activate(service, clock, session_a, tenant, binding)
        cached = session_a.get(LineAccountLinkIntent, ready.intent_id)
        assert cached.state == "PENDING_HUMAN"
        with factory() as session_b:
            cancelled = service.cancel(
                session_b,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=ready.intent_id,
                handoff_digest=HANDOFF,
            )
            assert cancelled.state == "CANCELLED"
        with pytest.raises(LineAccountLinkIntentError) as rejected:
            service.reserve_issuance(
                session_a,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=ready.intent_id,
                target_user_id=user.user_id,
                target_membership_id=membership.membership_id,
                line_subject=RequestLocalLineSubject(LINE_USER),
                reserved_flow_digest=FLOW,
                expected_state_version=ready.state_version,
            )
        assert rejected.value.code is LineAccountLinkIntentErrorCode.INVALID_STATE
        session_a.expire_all()
        assert session_a.get(LineAccountLinkIntent, ready.intent_id).state == "CANCELLED"


def test_stale_identity_map_cannot_bypass_concurrent_membership_revocation(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as session_a:
        tenant, user, membership, binding = _seed_authority(session_a)
        ready = _activate(service, clock, session_a, tenant, binding)
        assert session_a.get(User, user.user_id).status == "ACTIVE"
        assert (
            session_a.get(TenantMembership, membership.membership_id).membership_status
            == "ACTIVE"
        )
        with factory() as session_b:
            revoked = session_b.get(TenantMembership, membership.membership_id)
            revoked.membership_status = "DISABLED"
            session_b.commit()
        with pytest.raises(LineAccountLinkIntentError) as rejected:
            service.reserve_issuance(
                session_a,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=ready.intent_id,
                target_user_id=user.user_id,
                target_membership_id=membership.membership_id,
                line_subject=RequestLocalLineSubject(LINE_USER),
                reserved_flow_digest=FLOW,
                expected_state_version=ready.state_version,
            )
        assert rejected.value.code is LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE
        assert session_a.get(LineAccountLinkIntent, ready.intent_id).state == "PENDING_HUMAN"


@pytest.mark.parametrize(
    ("offset", "deterministic", "expected_state"),
    [
        (timedelta(0), True, "FAILED"),
        (timedelta(seconds=15, microseconds=-1), False, "PENDING_DELIVERY"),
        (timedelta(seconds=15), False, "UNKNOWN"),
        (timedelta(seconds=15, microseconds=1), True, "FAILED"),
        (timedelta(seconds=15, microseconds=1), False, "UNKNOWN"),
    ],
)
def test_cta_dispatch_15_second_boundary(
    factory: sessionmaker[Session],
    offset: timedelta,
    deterministic: bool,
    expected_state: str,
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, _, _, binding = _seed_authority(db)
        intent = _create(service, db, tenant, binding)
        clock.value = NOW + offset
        result = service.commit_cta_dispatch(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=intent.intent_id,
            deterministic_no_side_effect=deterministic,
        )
        assert result.state == expected_state
        assert result.state_version == 2
        if expected_state == "PENDING_DELIVERY":
            assert result.cta_dispatch_committed_at == clock.value
            assert result.activation_expires_at == clock.value + timedelta(seconds=3600)
            clock.value += timedelta(days=1)
            assert service.commit_cta_dispatch(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=intent.intent_id,
                deterministic_no_side_effect=False,
            ) == result
        else:
            assert result.reason_code in {
                "CTA_DISPATCH_NO_SIDE_EFFECT",
                "CTA_DISPATCH_TIMEOUT",
                "CTA_DISPATCH_UNKNOWN",
            }
            assert service.commit_cta_dispatch(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=intent.intent_id,
                deterministic_no_side_effect=deterministic,
            ) == result


@pytest.mark.parametrize(
    ("deterministic_no_side_effect", "expected_state", "expected_reason"),
    [
        (True, "FAILED", "CTA_DISPATCH_TIMEOUT"),
        (False, "UNKNOWN", "CTA_DISPATCH_UNKNOWN"),
    ],
)
def test_dispatch_deadline_uses_clock_after_waiting_for_intent_lock(
    factory: sessionmaker[Session],
    deterministic_no_side_effect: bool,
    expected_state: str,
    expected_reason: str,
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as setup:
        tenant, _, _, binding = _seed_authority(setup)
        created = _create(service, setup, tenant, binding)
    clock.value = created.created_at + timedelta(
        seconds=15, microseconds=-1
    )
    worker_started = ThreadEvent()
    worker_pid: list[int] = []

    def dispatch():
        with factory() as worker:
            worker_pid.append(worker.scalar(select(func.pg_backend_pid())))
            worker_started.set()
            return service.commit_cta_dispatch(
                worker,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=created.intent_id,
                deterministic_no_side_effect=deterministic_no_side_effect,
            )

    with factory() as locker:
        locker.scalar(
            select(LineAccountLinkIntent)
            .where(LineAccountLinkIntent.intent_id == created.intent_id)
            .with_for_update()
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(dispatch)
            assert worker_started.wait(timeout=5)
            wait_deadline = time.monotonic() + 5
            observed_lock_wait = False
            with factory() as observer:
                while time.monotonic() < wait_deadline:
                    wait_type = observer.scalar(
                        text(
                            "SELECT wait_event_type FROM pg_stat_activity "
                            "WHERE pid = :pid"
                        ),
                        {"pid": worker_pid[0]},
                    )
                    observer.rollback()
                    if wait_type == "Lock":
                        observed_lock_wait = True
                        break
                    time.sleep(0.01)
            assert observed_lock_wait
            clock.value = created.created_at + timedelta(
                seconds=15, microseconds=1
            )
            locker.commit()
            result = future.result(timeout=5)
    assert result.state == expected_state
    assert result.reason_code == expected_reason
    assert result.cta_dispatch_committed_at is None
    assert result.activation_expires_at is None
    with factory() as verify:
        event_count = verify.scalar(select(func.count(Event.event_id)))
        repeated = service.commit_cta_dispatch(
            verify,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=created.intent_id,
            deterministic_no_side_effect=not deterministic_no_side_effect,
        )
        assert repeated == result
        assert verify.scalar(select(func.count(Event.event_id))) == event_count


@pytest.mark.parametrize("entrypoint", ["activate", "inspect", "cancel", "restart"])
def test_undurable_cta_at_exact_delivery_deadline_converges_unknown(
    factory: sessionmaker[Session], entrypoint: str
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, _, _, binding = _seed_authority(db)
        intent = _create(service, db, tenant, binding)
        clock.value = intent.created_at + timedelta(seconds=15)
        active_service = _service(clock) if entrypoint == "restart" else service
        if entrypoint == "activate":
            result = active_service.activate_human_window(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                handoff_digest=HANDOFF,
            )
        elif entrypoint == "cancel":
            result = active_service.cancel(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=intent.intent_id,
                handoff_digest=HANDOFF,
            )
        else:
            result = active_service.inspect(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=intent.intent_id,
            )
        assert result.state == "UNKNOWN"
        assert result.reason_code == "CTA_DELIVERY_UNKNOWN"
        assert result.cta_dispatch_committed_at is None
        event = db.get(Event, result.audit_event_id)
        assert event.event_type == "identity.line_link_intent.unknown"
        assert active_service.inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=intent.intent_id,
        ) == result


def test_activation_is_strict_and_refresh_never_extends_deadline(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, _, _, binding = _seed_authority(db)
        ready = _activate(service, clock, db, tenant, binding)
        assert ready.human_expires_at == ready.ready_at + timedelta(seconds=3600)
        original_version = ready.state_version
        clock.value = ready.ready_at + timedelta(minutes=59)
        refreshed = service.activate_human_window(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            handoff_digest=HANDOFF,
        )
        assert refreshed.human_expires_at == ready.human_expires_at
        assert refreshed.state_version == original_version

        other = _create(
            service,
            db,
            tenant,
            binding,
            handoff_digest="1" * 64,
            source_event_digest="2" * 64,
            subject_commitment="3" * 64,
        )
        clock.value = other.created_at
        dispatched = service.commit_cta_dispatch(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=other.intent_id,
            deterministic_no_side_effect=False,
        )
        clock.value = dispatched.activation_expires_at
        expired = service.activate_human_window(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            handoff_digest="1" * 64,
        )
        assert expired.state == "EXPIRED"


def test_inspect_converges_expiry_with_inclusive_human_deadline(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, _, _, binding = _seed_authority(db)
        ready = _activate(service, clock, db, tenant, binding)
        clock.value = ready.human_expires_at
        at_deadline = service.inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=ready.intent_id,
        )
        assert at_deadline.state == "EXPIRED"
        assert at_deadline.human_expires_at == ready.human_expires_at


def test_cancel_at_exact_human_expiry_converges_to_expired(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, _, _, binding = _seed_authority(db)
        ready = _activate(service, clock, db, tenant, binding)
        clock.value = ready.human_expires_at
        result = service.cancel(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=ready.intent_id,
            handoff_digest=HANDOFF,
        )
        assert result.state == "EXPIRED"
        assert result.reason_code == "HUMAN_WINDOW_EXPIRED"


def test_reservation_is_versioned_idempotent_and_revalidates_user_tuple(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    attempt = uuid.UUID("00000000-0000-4000-8000-000000000123")
    service = _service(clock, attempt)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        ready = _activate(service, clock, db, tenant, binding)
        clock.value = ready.human_expires_at - timedelta(microseconds=1)
        reserved = service.reserve_issuance(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=ready.intent_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            reserved_flow_digest=FLOW,
            expected_state_version=ready.state_version,
        )
        assert reserved.attempt_id == attempt
        assert reserved.state_version == ready.state_version + 1
        assert service.reserve_issuance(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=ready.intent_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            reserved_flow_digest=FLOW,
            expected_state_version=ready.state_version,
        ) == reserved
        with pytest.raises(LineAccountLinkIntentError) as changed_flow:
            service.reserve_issuance(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=ready.intent_id,
                target_user_id=user.user_id,
                target_membership_id=membership.membership_id,
                line_subject=RequestLocalLineSubject(LINE_USER),
                reserved_flow_digest="9" * 64,
                expected_state_version=reserved.state_version,
            )
        assert changed_flow.value.code is LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH


def test_reservation_recomputes_subject_commitment_from_request_local_value(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        ready = _activate(service, clock, db, tenant, binding)
        with pytest.raises(LineAccountLinkIntentError) as rejected:
            service.reserve_issuance(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=ready.intent_id,
                target_user_id=user.user_id,
                target_membership_id=membership.membership_id,
                line_subject=RequestLocalLineSubject("U" + ("b" * 32)),
                reserved_flow_digest=FLOW,
                expected_state_version=ready.state_version,
            )
        assert rejected.value.code is LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
        persisted = db.get(LineAccountLinkIntent, ready.intent_id)
        assert persisted.state == "PENDING_HUMAN"
        assert persisted.target_user_id is None


def test_reservation_at_exact_human_expiry_is_rejected(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        ready = _activate(service, clock, db, tenant, binding)
        clock.value = ready.human_expires_at
        result = service.reserve_issuance(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=ready.intent_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            reserved_flow_digest=FLOW,
            expected_state_version=ready.state_version,
        )
        assert result.state == "EXPIRED"


def test_reservation_rejects_inactive_and_cross_tenant_context(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant_a, user_a, membership_a, binding_a = _seed_authority(db, suffix=1)
        tenant_b, user_b, membership_b, binding_b = _seed_authority(db, suffix=2)
        ready = _activate(service, clock, db, tenant_a, binding_a)
        membership_a.membership_status = "DISABLED"
        db.commit()
        with pytest.raises(LineAccountLinkIntentError) as inactive:
            service.reserve_issuance(
                db,
                tenant_id=tenant_a.tenant_id,
                binding_id=binding_a.binding_id,
                intent_id=ready.intent_id,
                target_user_id=user_a.user_id,
                target_membership_id=membership_a.membership_id,
                line_subject=RequestLocalLineSubject(LINE_USER),
                reserved_flow_digest=FLOW,
                expected_state_version=ready.state_version,
            )
        assert inactive.value.code is LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE
        with pytest.raises(LineAccountLinkIntentError) as cross_tenant:
            service.reserve_issuance(
                db,
                tenant_id=tenant_b.tenant_id,
                binding_id=binding_b.binding_id,
                intent_id=ready.intent_id,
                target_user_id=user_b.user_id,
                target_membership_id=membership_b.membership_id,
                line_subject=RequestLocalLineSubject(LINE_USER),
                reserved_flow_digest=FLOW,
                expected_state_version=ready.state_version,
            )
        assert cross_tenant.value.code is LineAccountLinkIntentErrorCode.NOT_FOUND


@pytest.mark.parametrize("revoked_authority", ["user", "membership"])
def test_provider_start_after_authority_revocation_is_terminal_without_issue_right(
    factory: sessionmaker[Session], revoked_authority: str
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        if revoked_authority == "user":
            user.status = "DISABLED"
        else:
            membership.membership_status = "DISABLED"
        db.commit()
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        authorization = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        )
        assert authorization.disposition is ProviderCallDisposition.TERMINAL
        assert authorization.snapshot.state == "UNKNOWN"
        assert authorization.snapshot.provider_call_started_at is None


@pytest.mark.parametrize("revoked_authority", ["tenant", "binding"])
def test_provider_start_converges_inactive_tenant_or_binding_to_unknown(
    factory: sessionmaker[Session], revoked_authority: str
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        if revoked_authority == "tenant":
            tenant.status = "SUSPENDED"
        else:
            binding.status = "RETIRED"
        db.commit()
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        authorization = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        )
        assert authorization.disposition is ProviderCallDisposition.TERMINAL
        assert authorization.snapshot.state == "UNKNOWN"
        assert authorization.snapshot.reason_code == "AUTHORITY_REVOKED"
        event = db.get(Event, authorization.snapshot.audit_event_id)
        assert event is not None
        assert event.event_type == "identity.line_link_intent.unknown"


def test_provider_result_after_membership_revocation_rolls_back_session_and_is_unknown(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        membership.membership_status = "DISABLED"
        db.commit()
        clock.value += timedelta(seconds=1)
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        session_id = completion.link_session_id
        result = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=session_id,
        ).snapshot
        assert result.state == "UNKNOWN"
        assert result.reason_code == "AUTHORITY_REVOKED"
        assert db.get(LineAccountLinkSession, session_id) is None


@pytest.mark.parametrize("revoked_authority", ["tenant", "binding"])
def test_provider_result_after_tenant_or_binding_revocation_is_unknown(
    factory: sessionmaker[Session], revoked_authority: str
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        if revoked_authority == "tenant":
            tenant.status = "SUSPENDED"
        else:
            binding.status = "RETIRED"
        db.commit()
        clock.value += timedelta(seconds=1)
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        session_id = completion.link_session_id
        result = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=session_id,
        ).snapshot
        assert result.state == "UNKNOWN"
        assert result.reason_code == "AUTHORITY_REVOKED"
        assert db.get(LineAccountLinkSession, session_id) is None


def test_provider_commit_rechecks_identity_subject_eligibility_atomically(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        _, other_user, _, _ = _seed_authority(db, suffix=2)
        db.add(
            IdentityLink(
                user_id=other_user.user_id,
                provider="LINE",
                issuer="line:provider:provider-1",
                provider_subject=LINE_USER,
                provider_tenant_or_org_id=binding.line_provider_id,
                status="ACTIVE",
                linked_at=clock.value,
                metadata_json={},
            )
        )
        db.commit()
        clock.value += timedelta(seconds=1)
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        session_id = completion.link_session_id
        result = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=session_id,
        )
        assert result.disposition is ProviderSessionCommitDisposition.TERMINAL
        assert result.snapshot.state == "UNKNOWN"
        assert result.snapshot.reason_code == "IDENTITY_ELIGIBILITY_CHANGED"
        assert db.get(LineAccountLinkSession, session_id) is None


def test_provider_start_waits_for_concurrent_membership_revocation_and_fails_closed(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
    clock.value = reserved.reservation_at + timedelta(seconds=1)
    revoked_row_locked = ThreadEvent()
    allow_revoke_commit = ThreadEvent()

    def revoke() -> None:
        with factory() as db:
            current = db.scalar(
                select(TenantMembership)
                .where(TenantMembership.membership_id == membership.membership_id)
                .with_for_update()
            )
            current.membership_status = "DISABLED"
            db.flush()
            revoked_row_locked.set()
            assert allow_revoke_commit.wait(timeout=5)
            db.commit()

    def start():
        with factory() as db:
            return service.mark_provider_call_started(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=reserved.intent_id,
                attempt_id=reserved.attempt_id,
                deterministic_no_side_effect=False,
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        revoke_future = pool.submit(revoke)
        assert revoked_row_locked.wait(timeout=5)
        start_future = pool.submit(start)
        allow_revoke_commit.set()
        revoke_future.result()
        authorization = start_future.result()
    assert authorization.disposition is ProviderCallDisposition.TERMINAL
    assert authorization.snapshot.state == "UNKNOWN"
    assert authorization.snapshot.reason_code == "AUTHORITY_REVOKED"


@pytest.mark.parametrize(
    ("offset", "deterministic", "expected_state"),
    [
        (timedelta(seconds=5, microseconds=-1), False, "ISSUANCE_RESERVED"),
        (timedelta(seconds=5), False, "UNKNOWN"),
        (timedelta(seconds=5, microseconds=1), True, "FAILED"),
        (timedelta(seconds=5, microseconds=1), False, "UNKNOWN"),
    ],
)
def test_provider_start_five_second_boundary(
    factory: sessionmaker[Session],
    offset: timedelta,
    deterministic: bool,
    expected_state: str,
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + offset
        authorization = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=deterministic,
        )
        result = authorization.snapshot
        assert result.state == expected_state
        if expected_state == "ISSUANCE_RESERVED":
            assert authorization.disposition is ProviderCallDisposition.ISSUE_NOW
            assert result.provider_call_started_at == clock.value
            clock.value += timedelta(seconds=30)
            repeated = service.mark_provider_call_started(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=reserved.intent_id,
                attempt_id=reserved.attempt_id,
                deterministic_no_side_effect=False,
            )
            assert repeated.disposition is ProviderCallDisposition.ALREADY_CLAIMED
            assert repeated.snapshot == result
        else:
            assert authorization.disposition is ProviderCallDisposition.TERMINAL


def test_two_workers_receive_exactly_one_provider_issue_authorization(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
    clock.value = reserved.reservation_at + timedelta(seconds=1)
    barrier = Barrier(2)

    def start() -> ProviderCallDisposition:
        with factory() as db:
            barrier.wait()
            return service.mark_provider_call_started(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=reserved.intent_id,
                attempt_id=reserved.attempt_id,
                deterministic_no_side_effect=False,
            ).disposition

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = (pool.submit(start), pool.submit(start))
        dispositions = [future.result() for future in futures]
    assert dispositions.count(ProviderCallDisposition.ISSUE_NOW) == 1
    assert dispositions.count(ProviderCallDisposition.ALREADY_CLAIMED) == 1


@pytest.mark.parametrize(
    ("offset", "expected_state", "session_persisted"),
    [
        (timedelta(seconds=7, microseconds=999999), "SESSION_COMMITTED", True),
        (timedelta(seconds=8), "UNKNOWN", False),
    ],
)
def test_result_session_commit_is_atomic_at_strict_eight_second_deadline(
    factory: sessionmaker[Session],
    offset: timedelta,
    expected_state: str,
    session_persisted: bool,
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        clock.value = reserved.reservation_at + offset
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        session_id = completion.link_session_id
        result = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=session_id,
        ).snapshot
        assert result.state == expected_state
        assert (db.get(LineAccountLinkSession, session_id) is not None) is session_persisted
        if session_persisted:
            assert result.link_session_id == session_id
            assert result.provider_redirect_admission_deadline == (
                started.provider_call_started_at + timedelta(seconds=565)
            )
            assert result.provider_completion_accept_until == clock.value + timedelta(
                seconds=660
            )
        else:
            assert result.link_session_id is None


def test_response_at_five_seconds_is_allowed_when_request_started_before_five(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        claim_at = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot.provider_call_started_at
        request_started_at = reserved.reservation_at + timedelta(
            seconds=4, microseconds=999999
        )
        response_received_at = reserved.reservation_at + timedelta(seconds=5)
        clock.value = response_received_at + timedelta(microseconds=1)
        completion = _session(reserved, created_at=clock.value)
        db.add(completion)
        result = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=request_started_at,
            trusted_provider_response_received_at=response_received_at,
            link_session_id=completion.link_session_id,
        )
        assert claim_at <= result.snapshot.provider_call_started_at
        assert result.snapshot.provider_call_started_at == request_started_at
        assert result.snapshot.provider_redirect_admission_deadline == (
            request_started_at + timedelta(seconds=565)
        )
        assert completion.expires_at == response_received_at + timedelta(seconds=660)


def test_service_owns_completion_timestamps_with_an_advancing_clock(
    factory: sessionmaker[Session],
) -> None:
    clock = AdvancingClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        client_placeholder = started.provider_call_started_at - timedelta(days=1)
        completion = _session(started, created_at=client_placeholder)
        db.add(completion)
        committed = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=started.provider_call_started_at,
            link_session_id=completion.link_session_id,
        ).snapshot
        assert completion.created_at == committed.provider_result_accepted_at
        assert completion.updated_at == committed.provider_result_accepted_at
        assert completion.expires_at == started.provider_call_started_at + timedelta(
            seconds=660
        )
        assert completion.created_at != client_placeholder


def test_completion_expiry_uses_trusted_provider_response_received_time(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        response_received_at = reserved.reservation_at + timedelta(seconds=2)
        clock.value = reserved.reservation_at + timedelta(seconds=3)
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        result = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=response_received_at,
            link_session_id=completion.link_session_id,
        )
        assert result.snapshot.provider_result_accepted_at == clock.value
        assert response_received_at != result.snapshot.provider_result_accepted_at
        assert completion.created_at == result.snapshot.provider_result_accepted_at
        assert (
            result.snapshot.provider_completion_accept_until
            == completion.expires_at
            == response_received_at + timedelta(seconds=660)
        )
        assert service.inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
        ).provider_completion_accept_until == completion.expires_at


@pytest.mark.parametrize("invalid_evidence", ["future", "stale", "late_start"])
def test_provider_timeline_rejects_future_stale_or_late_evidence(
    factory: sessionmaker[Session], invalid_evidence: str
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        clock.value = reserved.reservation_at + timedelta(seconds=3)
        request_started_at = started.provider_call_started_at
        if invalid_evidence == "future":
            response_received_at = clock.value + timedelta(microseconds=1)
        elif invalid_evidence == "stale":
            response_received_at = started.provider_call_started_at - timedelta(
                microseconds=1
            )
        else:
            request_started_at = reserved.reservation_at + timedelta(seconds=5)
            response_received_at = reserved.reservation_at + timedelta(seconds=5)
            clock.value = response_received_at + timedelta(seconds=1)
        completion = _session(started, created_at=clock.value)
        session_id = completion.link_session_id
        db.add(completion)
        with pytest.raises(LineAccountLinkIntentError) as rejected:
            service.commit_provider_result_with_session(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=reserved.intent_id,
                attempt_id=reserved.attempt_id,
                target_user_id=user.user_id,
                target_membership_id=membership.membership_id,
                line_subject=RequestLocalLineSubject(LINE_USER),
                trusted_provider_request_started_at=request_started_at,
                trusted_provider_response_received_at=response_received_at,
                link_session_id=session_id,
            )
        assert rejected.value.code is LineAccountLinkIntentErrorCode.INVALID_INPUT
        assert db.get(LineAccountLinkSession, session_id) is None
        assert db.get(LineAccountLinkIntent, reserved.intent_id).state == "ISSUANCE_RESERVED"


def test_late_provider_response_received_evidence_cannot_bypass_attempt_deadline(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        clock.value = reserved.reservation_at + timedelta(seconds=8)
        completion = _session(started, created_at=clock.value)
        session_id = completion.link_session_id
        db.add(completion)
        result = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=session_id,
        )
        assert result.disposition.value == "TERMINAL"
        assert result.snapshot.state == "UNKNOWN"
        assert db.get(LineAccountLinkSession, session_id) is None


def test_completion_result_grants_nonce_use_only_to_the_committing_winner(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        clock.value += timedelta(seconds=1)
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        winner = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=completion.link_session_id,
        )
        assert winner.disposition is ProviderSessionCommitDisposition.COMMITTED_NOW
        assert winner.raw_nonce_use_authorized is True
        replay = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=completion.link_session_id,
        )
        assert replay.disposition is ProviderSessionCommitDisposition.ALREADY_COMMITTED
        assert replay.raw_nonce_use_authorized is False
        assert replay.snapshot == winner.snapshot


def test_trusted_clock_prevents_stale_result_timestamp_from_bypassing_deadline(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        evidence_at = reserved.reservation_at + timedelta(seconds=7)
        clock.value = reserved.reservation_at + timedelta(seconds=8)
        completion = _session(started, created_at=evidence_at)
        db.add(completion)
        session_id = completion.link_session_id
        result = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=evidence_at,
            link_session_id=session_id,
        ).snapshot
        assert result.state == "UNKNOWN"
        assert db.get(LineAccountLinkSession, session_id) is None


def test_future_provider_result_evidence_is_rejected_and_rolled_back(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        evidence_at = clock.value + timedelta(seconds=1)
        completion = _session(started, created_at=evidence_at)
        db.add(completion)
        session_id = completion.link_session_id
        with pytest.raises(LineAccountLinkIntentError) as future:
            service.commit_provider_result_with_session(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=reserved.intent_id,
                attempt_id=reserved.attempt_id,
                target_user_id=user.user_id,
                target_membership_id=membership.membership_id,
                line_subject=RequestLocalLineSubject(LINE_USER),
                trusted_provider_request_started_at=started.provider_call_started_at,
                trusted_provider_response_received_at=evidence_at,
                link_session_id=session_id,
            )
        assert future.value.code is LineAccountLinkIntentErrorCode.INVALID_INPUT
        assert db.get(LineAccountLinkSession, session_id) is None
        persisted = db.get(LineAccountLinkIntent, reserved.intent_id)
        assert persisted.state == "ISSUANCE_RESERVED"


def test_completion_lookup_does_not_reveal_cross_tenant_session_existence(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        missing_id = uuid.uuid4()
        with pytest.raises(LineAccountLinkIntentError) as missing:
            service.commit_provider_result_with_session(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=reserved.intent_id,
                attempt_id=reserved.attempt_id,
                target_user_id=user.user_id,
                target_membership_id=membership.membership_id,
                line_subject=RequestLocalLineSubject(LINE_USER),
                trusted_provider_request_started_at=started.provider_call_started_at,
                trusted_provider_response_received_at=clock.value,
                link_session_id=missing_id,
            )

        other_tenant, other_user, other_membership, other_binding = _seed_authority(
            db, suffix=2
        )
        foreign = LineAccountLinkSession(
            tenant_id=other_tenant.tenant_id,
            binding_id=other_binding.binding_id,
            membership_id=other_membership.membership_id,
            user_id=other_user.user_id,
            nonce_digest=hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
            handoff_digest="9" * 64,
            status="PENDING",
            expires_at=clock.value + timedelta(seconds=660),
            created_at=clock.value,
            updated_at=clock.value,
        )
        db.add(foreign)
        db.commit()
        with pytest.raises(LineAccountLinkIntentError) as cross_tenant:
            service.commit_provider_result_with_session(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=reserved.intent_id,
                attempt_id=reserved.attempt_id,
                target_user_id=user.user_id,
                target_membership_id=membership.membership_id,
                line_subject=RequestLocalLineSubject(LINE_USER),
                trusted_provider_request_started_at=started.provider_call_started_at,
                trusted_provider_response_received_at=clock.value,
                link_session_id=foreign.link_session_id,
            )
        assert missing.value.code is cross_tenant.value.code
        assert missing.value.code is LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH


def test_completion_rejects_preexisting_pending_session_without_mutation(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        clock.value += timedelta(seconds=1)
        legacy = _session(started, created_at=clock.value)
        legacy_id = legacy.link_session_id
        original_created_at = legacy.created_at
        original_expires_at = legacy.expires_at
        db.add(legacy)
        db.commit()
        assert legacy not in db.new

        with pytest.raises(LineAccountLinkIntentError) as rejected:
            service.commit_provider_result_with_session(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=reserved.intent_id,
                attempt_id=reserved.attempt_id,
                target_user_id=user.user_id,
                target_membership_id=membership.membership_id,
                line_subject=RequestLocalLineSubject(LINE_USER),
                trusted_provider_request_started_at=started.provider_call_started_at,
                trusted_provider_response_received_at=clock.value,
                link_session_id=legacy_id,
            )
        assert rejected.value.code in {
            LineAccountLinkIntentErrorCode.NOT_FOUND,
            LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH,
        }
        persisted_intent = db.get(LineAccountLinkIntent, reserved.intent_id)
        assert persisted_intent.state == "ISSUANCE_RESERVED"
        assert persisted_intent.provider_result_accepted_at is None
        assert persisted_intent.link_session_id is None
        persisted_legacy = db.get(LineAccountLinkSession, legacy_id)
        assert persisted_legacy.status == "PENDING"
        assert persisted_legacy.created_at == original_created_at
        assert persisted_legacy.expires_at == original_expires_at


def test_second_session_and_cancel_after_reservation_fail_closed(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        with pytest.raises(LineAccountLinkIntentError) as cancelled:
            service.cancel(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=reserved.intent_id,
                handoff_digest=HANDOFF,
            )
        assert cancelled.value.code is LineAccountLinkIntentErrorCode.INVALID_STATE

        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        clock.value += timedelta(seconds=1)
        first = _session(started, created_at=clock.value)
        db.add(first)
        committed = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=first.link_session_id,
        )
        exact_replay = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=first.link_session_id,
        )
        assert exact_replay.disposition is ProviderSessionCommitDisposition.ALREADY_COMMITTED
        assert exact_replay.snapshot == committed.snapshot
        second = _session(started, created_at=clock.value)
        db.add(second)
        second_id = second.link_session_id
        repeated = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=second_id,
        )
        assert repeated.disposition is ProviderSessionCommitDisposition.ALREADY_COMMITTED
        assert repeated.snapshot == committed.snapshot
        assert second not in db
        assert db.get(LineAccountLinkSession, second_id) is None


def test_two_concurrent_completion_sessions_have_one_winner(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
    clock.value = reserved.reservation_at + timedelta(seconds=2)
    barrier = Barrier(2)
    autoflush_factory = sessionmaker(
        bind=factory.kw["bind"],
        autoflush=True,
        expire_on_commit=False,
    )

    def commit_session() -> tuple[str, bool, uuid.UUID, uuid.UUID | None]:
        with autoflush_factory() as db:
            completion = _session(started, created_at=clock.value)
            session_id = completion.link_session_id
            db.add(completion)
            barrier.wait()
            try:
                result = service.commit_provider_result_with_session(
                    db,
                    tenant_id=tenant.tenant_id,
                    binding_id=binding.binding_id,
                    intent_id=reserved.intent_id,
                    attempt_id=reserved.attempt_id,
                    target_user_id=user.user_id,
                    target_membership_id=membership.membership_id,
                    line_subject=RequestLocalLineSubject(LINE_USER),
                    trusted_provider_request_started_at=started.provider_call_started_at,
                    trusted_provider_response_received_at=clock.value,
                    link_session_id=session_id,
                )
                return (
                    result.disposition.value,
                    result.raw_nonce_use_authorized,
                    session_id,
                    result.snapshot.link_session_id,
                )
            except LineAccountLinkIntentError as exc:
                return exc.code.value, False, session_id, None

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = (pool.submit(commit_session), pool.submit(commit_session))
        outcomes = [future.result() for future in futures]
    assert {disposition for disposition, _, _, _ in outcomes} == {
        "COMMITTED_NOW",
        "ALREADY_COMMITTED",
    }
    assert sum(authorized for _, authorized, _, _ in outcomes) == 1
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(LineAccountLinkSession)) == 1
        persisted = db.get(LineAccountLinkIntent, reserved.intent_id)
        assert persisted.link_session_id in {
            session_id for _, _, session_id, _ in outcomes
        }
        assert {
            winner_id for _, _, _, winner_id in outcomes
        } == {persisted.link_session_id}
        assert all(
            db.get(LineAccountLinkSession, session_id) is None
            for _, _, session_id, _ in outcomes
            if session_id != persisted.link_session_id
        )


def test_winner_flushes_session_unique_lock_before_identity_subject_wait(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
    clock.value = reserved.reservation_at + timedelta(seconds=2)
    identity_key = (
        "LINE:24:line:provider:provider-1:" + LINE_USER
    )
    identity_lock_id = _advisory_lock_id("IdentitySubject", identity_key)
    winner_pid: list[int] = []
    conflicting_pid: list[int] = []
    winner_ready = ThreadEvent()
    conflicting_ready = ThreadEvent()

    def wait_for_lock(pid: int) -> bool:
        deadline = time.monotonic() + 5
        with factory() as observer:
            while time.monotonic() < deadline:
                wait_type = observer.scalar(
                    text(
                        "SELECT wait_event_type FROM pg_stat_activity "
                        "WHERE pid = :pid"
                    ),
                    {"pid": pid},
                )
                observer.rollback()
                if wait_type == "Lock":
                    return True
                time.sleep(0.01)
        return False

    def commit_winner():
        with factory() as db:
            winner_pid.append(db.scalar(select(func.pg_backend_pid())))
            completion = _session(started, created_at=clock.value)
            db.add(completion)
            winner_ready.set()
            return service.commit_provider_result_with_session(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=reserved.intent_id,
                attempt_id=reserved.attempt_id,
                target_user_id=user.user_id,
                target_membership_id=membership.membership_id,
                line_subject=RequestLocalLineSubject(LINE_USER),
                trusted_provider_request_started_at=started.provider_call_started_at,
                trusted_provider_response_received_at=clock.value,
                link_session_id=completion.link_session_id,
            )

    def flush_conflicting_pending() -> str:
        with factory() as db:
            conflicting_pid.append(db.scalar(select(func.pg_backend_pid())))
            duplicate = _session(started, created_at=clock.value)
            duplicate.handoff_digest = "9" * 64
            db.add(duplicate)
            conflicting_ready.set()
            try:
                db.flush()
            except IntegrityError:
                db.rollback()
                return "UNIQUE_CONFLICT"
            db.rollback()
            return "UNEXPECTED_SUCCESS"

    with factory() as identity_locker:
        identity_locker.execute(
            select(func.pg_advisory_xact_lock(identity_lock_id))
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            winner_future = pool.submit(commit_winner)
            assert winner_ready.wait(timeout=5)
            try:
                assert wait_for_lock(winner_pid[0])
                conflict_future = pool.submit(flush_conflicting_pending)
                assert conflicting_ready.wait(timeout=5)
                assert wait_for_lock(conflicting_pid[0])
            finally:
                identity_locker.commit()
            winner = winner_future.result(timeout=5)
            assert conflict_future.result(timeout=5) == "UNIQUE_CONFLICT"
    assert winner.disposition is ProviderSessionCommitDisposition.COMMITTED_NOW


def test_cancel_and_reserve_race_has_one_winner(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock, uuid.UUID("00000000-0000-4000-8000-000000000abc"))
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        ready = _activate(service, clock, db, tenant, binding)
    barrier = Barrier(2)

    def reserve() -> str:
        with factory() as db:
            barrier.wait()
            try:
                return service.reserve_issuance(
                    db,
                    tenant_id=tenant.tenant_id,
                    binding_id=binding.binding_id,
                    intent_id=ready.intent_id,
                    target_user_id=user.user_id,
                    target_membership_id=membership.membership_id,
                    line_subject=RequestLocalLineSubject(LINE_USER),
                    reserved_flow_digest=FLOW,
                    expected_state_version=ready.state_version,
                ).state
            except LineAccountLinkIntentError as exc:
                return exc.code.value

    def cancel() -> str:
        with factory() as db:
            barrier.wait()
            try:
                return service.cancel(
                    db,
                    tenant_id=tenant.tenant_id,
                    binding_id=binding.binding_id,
                    intent_id=ready.intent_id,
                    handoff_digest=HANDOFF,
                ).state
            except LineAccountLinkIntentError as exc:
                return exc.code.value

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = (pool.submit(reserve), pool.submit(cancel))
        outcomes = {future.result() for future in futures}
    assert outcomes in (
        {"ISSUANCE_RESERVED", LineAccountLinkIntentErrorCode.INVALID_STATE.value},
        {"CANCELLED", LineAccountLinkIntentErrorCode.INVALID_STATE.value},
        {"CANCELLED", LineAccountLinkIntentErrorCode.VERSION_CONFLICT.value},
    )


def test_unknown_survives_restart_and_never_reserves_again(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        unknown = service.mark_provider_unknown(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
        )
        restarted = _service(clock, uuid.uuid4())
        with pytest.raises(LineAccountLinkIntentError) as retry:
            restarted.reserve_issuance(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=reserved.intent_id,
                target_user_id=user.user_id,
                target_membership_id=membership.membership_id,
                line_subject=RequestLocalLineSubject(LINE_USER),
                reserved_flow_digest=FLOW,
                expected_state_version=unknown.state_version,
            )
        assert retry.value.code is LineAccountLinkIntentErrorCode.INVALID_STATE
        assert restarted.mark_provider_unknown(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
        ) == unknown
        recreated = _create(
            restarted,
            db,
            tenant,
            binding,
            handoff_digest="a" * 64,
            source_event_digest="b" * 64,
        )
        assert recreated == unknown
        assert db.scalar(select(func.count()).select_from(LineAccountLinkIntent)) == 1


def test_restart_inspect_converges_stale_reservation_and_reconcile_can_prove_failure(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=8)
        restarted = LineAccountLinkIntentService(clock=clock)
        stale = restarted.inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
        )
        assert stale.state == "UNKNOWN"
        assert stale.reason_code == "PROVIDER_ATTEMPT_EXPIRED_UNKNOWN"

        replacement_line_user = "U" + ("c" * 32)
        replacement = _create(
            service,
            db,
            tenant,
            binding,
            handoff_digest="a" * 64,
            source_event_digest="b" * 64,
            subject_commitment=hashlib.sha256(
                replacement_line_user.encode("ascii")
            ).hexdigest(),
        )
        clock.value = replacement.created_at
        dispatched = service.commit_cta_dispatch(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=replacement.intent_id,
            deterministic_no_side_effect=False,
        )
        clock.value = dispatched.cta_dispatch_committed_at
        ready = service.activate_human_window(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            handoff_digest="a" * 64,
        )
        failed = service.reserve_issuance(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=ready.intent_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(replacement_line_user),
            reserved_flow_digest="d" * 64,
            expected_state_version=ready.state_version,
        )
        failed = service.mark_provider_unknown(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=failed.intent_id,
            attempt_id=failed.attempt_id,
            deterministic_no_side_effect=True,
        )
        assert failed.state == "FAILED"
        assert failed.reason_code == "PROVIDER_REJECTED_NO_SIDE_EFFECT"


@pytest.mark.parametrize(
    "revoked_authority", ["tenant", "binding", "user", "membership"]
)
def test_restart_inspect_converges_inactive_authority_to_unknown(
    factory: sessionmaker[Session], revoked_authority: str
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        if revoked_authority == "tenant":
            tenant.status = "SUSPENDED"
        elif revoked_authority == "binding":
            binding.status = "RETIRED"
        elif revoked_authority == "user":
            user.status = "DISABLED"
        else:
            membership.membership_status = "DISABLED"
        db.commit()
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        restarted = _service(clock)
        inspected = restarted.inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
        )
        assert inspected.state == "UNKNOWN"
        assert inspected.reason_code == "AUTHORITY_REVOKED"


@pytest.mark.parametrize(
    "revoked_authority", ["tenant", "binding", "user", "membership"]
)
def test_inspect_session_committed_converges_inactive_authority_to_unknown(
    factory: sessionmaker[Session], revoked_authority: str
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        clock.value += timedelta(seconds=1)
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        committed = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=completion.link_session_id,
        ).snapshot
        if revoked_authority == "tenant":
            tenant.status = "SUSPENDED"
        elif revoked_authority == "binding":
            binding.status = "RETIRED"
        elif revoked_authority == "user":
            user.status = "DISABLED"
        else:
            membership.membership_status = "DISABLED"
        db.commit()
        clock.value += timedelta(seconds=1)
        inspected = service.inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
        )
        assert inspected.state == "UNKNOWN"
        assert inspected.reason_code == "AUTHORITY_REVOKED"
        assert inspected.state_version == committed.state_version + 1
        assert inspected.provider_result_accepted_at is None
        assert inspected.link_session_id is None
        expired_session = db.get(LineAccountLinkSession, committed.link_session_id)
        assert expired_session.status == "EXPIRED"
        assert expired_session.completed_at == clock.value
        event = db.get(Event, inspected.audit_event_id)
        assert event.event_type == "identity.line_link_intent.unknown"
        assert event.payload["link_session_id"] == str(committed.link_session_id)


def test_restart_inspect_recovers_consumed_completion_exactly_once(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        clock.value += timedelta(seconds=1)
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        committed = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=completion.link_session_id,
        ).snapshot
        _complete_line_link(db, completion, user)
        restarted = _service(clock)
        recovered = restarted.inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
        )
        assert recovered.state == "CONSUMED"
        assert recovered.state_version == committed.state_version + 1
        assert recovered.provider_completion_accept_until == completion.expires_at
        assert restarted.inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
        ) == recovered


@pytest.mark.parametrize("completion_status", ["FAILED", "EXPIRED"])
def test_restart_inspect_recovers_terminal_completion_session(
    factory: sessionmaker[Session], completion_status: str
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        clock.value += timedelta(seconds=1)
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        committed = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=completion.link_session_id,
        ).snapshot
        completion.status = completion_status
        completion.completed_at = clock.value
        if completion_status == "FAILED":
            completion.redirect_committed_at = completion.created_at
        db.commit()
        recovered = _service(clock).inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
        )
        assert recovered.state == completion_status
        assert recovered.state_version == committed.state_version + 1
        assert recovered.provider_result_accepted_at is None
        assert recovered.link_session_id is None
        assert recovered.provider_completion_accept_until == completion.expires_at
        assert recovered.completion_status == completion_status
        assert recovered.redirect_committed_at == completion.redirect_committed_at
        assert recovered.redirect_eligible is False
        assert _service(clock).inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
        ) == recovered


@pytest.mark.parametrize(
    "tamper",
    [
        "event_tenant",
        "event_resource_type",
        "event_resource_id",
        "event_type",
        "event_source",
        "event_schema",
        "event_payload_intent",
        "event_payload_state",
        "event_state_version",
        "event_attempt",
        "event_session",
        "session_tenant",
        "session_binding",
        "session_user",
        "session_membership",
        "session_handoff",
        "session_status",
    ],
)
def test_restart_terminal_completion_projection_fails_closed_on_tamper(
    factory: sessionmaker[Session], tamper: str
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        response_received_at = clock.value + timedelta(microseconds=123456)
        clock.value = response_received_at
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        committed = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=response_received_at,
            link_session_id=completion.link_session_id,
        ).snapshot
        completion.status = "EXPIRED"
        completion.completed_at = clock.value
        db.commit()
        transitioned = service.inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
        )
        assert transitioned.provider_completion_accept_until == (
            response_received_at + timedelta(seconds=660)
        )
        event = db.get(Event, transitioned.audit_event_id)
        assert event is not None
        terminal_intent = db.get(LineAccountLinkIntent, transitioned.intent_id)
        assert terminal_intent is not None
        terminal_version = terminal_intent.state_version
        terminal_event_id = terminal_intent.audit_event_id
        event_count = db.scalar(select(func.count(Event.event_id)))
        resolver_only_tampers = {
            "event_tenant",
            "session_tenant",
            "session_binding",
            "session_user",
            "session_membership",
        }
        if tamper == "event_tenant":
            event.tenant_id = uuid.uuid4()
        elif tamper == "event_resource_type":
            event.resource_type = "OTHER_RESOURCE"
        elif tamper == "event_resource_id":
            event.resource_id = str(uuid.uuid4())
        elif tamper == "event_type":
            event.event_type = "identity.line_link_intent.failed"
        elif tamper == "event_source":
            event.source = "gateway.line_account_link"
        elif tamper == "event_schema":
            event.schema_version = "2"
        elif tamper == "event_payload_intent":
            event.payload = {**event.payload, "intent_id": str(uuid.uuid4())}
        elif tamper == "event_payload_state":
            event.payload = {**event.payload, "state": "FAILED"}
        elif tamper == "event_state_version":
            event.payload = {**event.payload, "state_version": committed.state_version}
        elif tamper == "event_attempt":
            event.payload = {**event.payload, "attempt_id": str(uuid.uuid4())}
        elif tamper == "event_session":
            event.payload = {**event.payload, "link_session_id": str(uuid.uuid4())}
        elif tamper == "session_tenant":
            completion.tenant_id = uuid.uuid4()
        elif tamper == "session_binding":
            completion.binding_id = uuid.uuid4()
        elif tamper == "session_user":
            completion.user_id = uuid.uuid4()
        elif tamper == "session_membership":
            completion.membership_id = uuid.uuid4()
        elif tamper == "session_handoff":
            completion.handoff_digest = "f" * 64
        else:
            completion.status = "FAILED"
            completion.redirect_committed_at = completion.created_at
        if tamper in resolver_only_tampers:
            class TamperedTerminalEvidenceDatabase:
                def __init__(self) -> None:
                    self._results = iter(
                        (str(completion.link_session_id), completion, event)
                    )

                def scalar(self, _statement):
                    return next(self._results)

            facts = service._resolve_terminal_completion(
                TamperedTerminalEvidenceDatabase(),
                terminal_intent,
            )
            assert facts is None
            recovered = intent_service_module._snapshot(
                db,
                terminal_intent,
                terminal_completion=facts,
            )
        else:
            db.commit()
            recovered = _service(clock).inspect(
                db,
                tenant_id=tenant.tenant_id,
                binding_id=binding.binding_id,
                intent_id=reserved.intent_id,
            )
        assert recovered.state == "EXPIRED"
        assert recovered.reason_code == "COMPLETION_SESSION_EXPIRED"
        assert recovered.state_version == terminal_version
        assert recovered.audit_event_id == terminal_event_id
        assert recovered.provider_result_accepted_at is None
        assert recovered.link_session_id is None
        assert recovered.provider_completion_accept_until is None
        assert recovered.completion_status is None
        assert recovered.redirect_committed_at is None
        assert recovered.redirect_eligible is False
        assert db.scalar(select(func.count(Event.event_id))) == event_count


@pytest.mark.parametrize(
    ("durable_state", "expected_intent_state", "expected_disposition"),
    [
        ("CONSUMED", "CONSUMED", "ALREADY_COMMITTED"),
        ("FAILED", "FAILED", "TERMINAL"),
        ("EXPIRED", "EXPIRED", "TERMINAL"),
        ("AUTHORITY_REVOKED", "UNKNOWN", "TERMINAL"),
    ],
)
def test_completion_disposition_follows_reconciled_durable_state(
    factory: sessionmaker[Session],
    durable_state: str,
    expected_intent_state: str,
    expected_disposition: str,
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        clock.value += timedelta(seconds=1)
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=completion.link_session_id,
        )
        if durable_state == "CONSUMED":
            _complete_line_link(db, completion, user)
        elif durable_state in ("FAILED", "EXPIRED"):
            completion.status = durable_state
            completion.completed_at = clock.value
            if durable_state == "FAILED":
                completion.redirect_committed_at = completion.created_at
            db.commit()
        else:
            user.status = "DISABLED"
            db.commit()
        loser = _session(started, created_at=clock.value)
        loser_id = loser.link_session_id
        db.add(loser)
        result = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=loser_id,
        )
        assert result.disposition.value == expected_disposition
        assert result.snapshot.state == expected_intent_state
        assert result.raw_nonce_use_authorized is False
        assert db.get(LineAccountLinkSession, loser_id) is None


def test_pending_completion_exact_expiry_converges_once_with_terminal_disposition(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        clock.value += timedelta(seconds=1)
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        committed = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=completion.link_session_id,
        )
        clock.value = completion.expires_at - timedelta(microseconds=1)
        before = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=committed.snapshot.provider_result_accepted_at,
            link_session_id=completion.link_session_id,
        )
        assert before.disposition.value == "ALREADY_COMMITTED"
        assert before.snapshot.state == "SESSION_COMMITTED"
        clock.value = completion.expires_at
        expired = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=committed.snapshot.provider_result_accepted_at,
            link_session_id=completion.link_session_id,
        )
        assert expired.disposition.value == "TERMINAL"
        assert expired.snapshot.state == "EXPIRED"
        assert expired.raw_nonce_use_authorized is False
        assert expired.snapshot.provider_result_accepted_at is None
        assert expired.snapshot.link_session_id is None
        assert expired.snapshot.provider_completion_accept_until == completion.expires_at
        assert expired.snapshot.completion_status == "EXPIRED"
        assert expired.snapshot.redirect_eligible is False
        persisted_completion = db.get(
            LineAccountLinkSession, completion.link_session_id
        )
        assert persisted_completion.status == "EXPIRED"
        event = db.get(Event, expired.snapshot.audit_event_id)
        assert event.payload["link_session_id"] == str(completion.link_session_id)
        assert service.inspect(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
        ) == expired.snapshot


def test_consumed_is_idempotent_and_snapshot_is_secret_safe_and_frozen(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        clock.value += timedelta(seconds=1)
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        committed = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=completion.link_session_id,
        ).snapshot
        _complete_line_link(db, completion, user)
        consumed = service.mark_consumed(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            link_session_id=completion.link_session_id,
        )
        assert consumed.state_version == committed.state_version + 1
        assert service.mark_consumed(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            link_session_id=completion.link_session_id,
        ) == consumed
        events = list(
            db.scalars(
                select(Event).where(
                    Event.tenant_id == tenant.tenant_id,
                    Event.resource_type == "LINE_ACCOUNT_LINK_INTENT",
                    Event.resource_id == str(reserved.intent_id),
                )
            )
        )
        assert {
            "identity.line_link_intent.issuance_reserved",
            "identity.line_link_intent.provider_call_started",
            "identity.line_link_intent.provider_result_accepted",
            "identity.line_link_intent.session_committed",
            "identity.line_link_intent.consumed",
        } <= {event.event_type for event in events}
        assert consumed.audit_event_id in {event.event_id for event in events}
        rendered = repr(consumed)
        assert HANDOFF not in rendered and SUBJECT not in rendered
        assert "provider-token" not in rendered and "raw-nonce" not in rendered
        with pytest.raises(FrozenInstanceError):
            consumed.state = "PENDING_HUMAN"  # type: ignore[misc]


def test_consumption_revalidates_authority_and_consumed_reissue_follows_identity_link(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        clock.value += timedelta(seconds=1)
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        committed = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=completion.link_session_id,
        ).snapshot
        identity_link = _complete_line_link(db, completion, user)
        consumed = service.mark_consumed(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            link_session_id=completion.link_session_id,
        )
        blocked = _create(
            service,
            db,
            tenant,
            binding,
            handoff_digest="a" * 64,
            source_event_digest="b" * 64,
        )
        assert blocked == consumed

        identity_link.status = "REVOKED"
        identity_link.revoked_at = clock.value
        db.commit()
        replacement = _create(
            service,
            db,
            tenant,
            binding,
            handoff_digest="c" * 64,
            source_event_digest="d" * 64,
        )
        assert replacement.intent_id != consumed.intent_id
        assert replacement.state == "PENDING_DELIVERY"


def test_consumption_converges_concurrent_authority_revocation_to_unknown(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        reserved = _reserve(service, clock, db, tenant, user, membership, binding)
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
        ).snapshot
        clock.value += timedelta(seconds=1)
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        committed = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=completion.link_session_id,
        ).snapshot
        _complete_line_link(db, completion, user)
        user.status = "DISABLED"
        db.commit()
        converged = service.mark_consumed(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            link_session_id=completion.link_session_id,
        )
        assert converged.state == "UNKNOWN"
        assert converged.reason_code == "AUTHORITY_REVOKED"
        assert converged.state_version == committed.state_version + 1


def test_terminal_transition_creates_same_tenant_audit_event(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, _, _, binding = _seed_authority(db)
        intent = _create(service, db, tenant, binding)
        trigger = _trigger_event(db, tenant)
        cancelled = service.cancel(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=intent.intent_id,
            handoff_digest=HANDOFF,
            audit_event_id=trigger.event_id,
        )
        assert cancelled.state == "CANCELLED"
        assert cancelled.reason_code == "CANCELLED_BY_USER"
        event = db.get(Event, cancelled.audit_event_id)
        assert event is not None
        assert event.tenant_id == tenant.tenant_id
        assert event.resource_id == str(intent.intent_id)
        assert event.event_type == "identity.line_link_intent.cancelled"
        assert event.payload["trigger_audit_event_id"] == str(trigger.event_id)
        assert HANDOFF not in repr(event.payload)
        assert SUBJECT not in repr(event.payload)


def test_success_events_preserve_trigger_audit_actor_chain(
    factory: sessionmaker[Session],
) -> None:
    clock = MutableClock()
    service = _service(clock)
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        trigger = _trigger_event(db, tenant)
        intent = _create(service, db, tenant, binding)
        dispatched = service.commit_cta_dispatch(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=intent.intent_id,
            deterministic_no_side_effect=False,
            audit_event_id=trigger.event_id,
        )
        ready = service.activate_human_window(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            handoff_digest=HANDOFF,
            audit_event_id=trigger.event_id,
        )
        reserved = service.reserve_issuance(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=ready.intent_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            reserved_flow_digest=FLOW,
            expected_state_version=ready.state_version,
            audit_event_id=trigger.event_id,
        )
        clock.value = reserved.reservation_at + timedelta(seconds=1)
        started = service.mark_provider_call_started(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            deterministic_no_side_effect=False,
            audit_event_id=trigger.event_id,
        ).snapshot
        clock.value += timedelta(seconds=1)
        completion = _session(started, created_at=clock.value)
        db.add(completion)
        committed = service.commit_provider_result_with_session(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=reserved.intent_id,
            attempt_id=reserved.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            line_subject=RequestLocalLineSubject(LINE_USER),
            trusted_provider_request_started_at=started.provider_call_started_at,
            trusted_provider_response_received_at=clock.value,
            link_session_id=completion.link_session_id,
            audit_event_id=trigger.event_id,
        ).snapshot
        _complete_line_link(db, completion, user)
        service.mark_consumed(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            intent_id=committed.intent_id,
            attempt_id=committed.attempt_id,
            target_user_id=user.user_id,
            target_membership_id=membership.membership_id,
            link_session_id=completion.link_session_id,
            audit_event_id=trigger.event_id,
        )
        events = list(
            db.scalars(
                select(Event).where(
                    Event.resource_type == "LINE_ACCOUNT_LINK_INTENT",
                    Event.resource_id == str(intent.intent_id),
                )
            )
        )
        assert dispatched.cta_dispatch_committed_at is not None
        assert len(events) == 7
        assert all(
            event.payload["trigger_audit_event_id"] == str(trigger.event_id)
            for event in events
        )
        assert HANDOFF not in repr([event.payload for event in events])
        assert SUBJECT not in repr([event.payload for event in events])
