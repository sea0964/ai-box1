"""Transactional Product-state boundary for LINE account-link JIT V2 intents.

This module owns no LINE protocol operation.  Every method finishes its Product
transaction before returning. Raw LINE subjects are accepted only through a
repr-redacted request-local capsule and are never persisted; tokens and nonces
remain outside this boundary.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import uuid
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from functools import wraps
from typing import ParamSpec, TypeVar
from urllib.parse import quote

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models import (
    Event,
    IdentityLink,
    LineAccountLinkIntent,
    LineAccountLinkSession,
    LineChannelBinding,
    Tenant,
    TenantMembership,
    User,
)

_DIGEST = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_LINE_USER_ID = re.compile(r"U[0-9a-f]{32}\Z", re.ASCII)
_FLOW_ID = re.compile(r"[A-Za-z0-9_-]{22}\Z", re.ASCII)
_PROTOCOL = re.compile(r"[A-Z][A-Z0-9_]{0,63}\Z", re.ASCII)
_PROTOCOL_VERSION = "LINE_ACCOUNT_LINK_V2"
_DIRECT_PROTOCOL_VERSION = "LINE_DIRECT_LINK_V3"
_LIVE_SUBJECT_STATES = (
    "PENDING_DELIVERY",
    "PENDING_HUMAN",
    "PENDING_DIRECT",
    "ISSUANCE_RESERVED",
    "SESSION_COMMITTED",
)
_NON_REISSUABLE_SUBJECT_STATES = _LIVE_SUBJECT_STATES + ("CONSUMED", "UNKNOWN")
_TERMINAL_STATES = ("CANCELLED", "EXPIRED", "FAILED", "UNKNOWN")
_PENDING_DELIVERY_SECONDS = 15
_HUMAN_WINDOW_SECONDS = 3600
_PROVIDER_START_SECONDS = 5
_PROVIDER_ACCEPT_SECONDS = 8
_PROVIDER_LIFETIME_SECONDS = 600
_PROVIDER_REDIRECT_RESERVE_SECONDS = 30
_CLOCK_MARGIN_SECONDS = 5
_WEBHOOK_GRACE_SECONDS = 60
_ABSOLUTE_HORIZON_SECONDS = 7893
_TERMINAL_COMPLETION_EXPECTATIONS = {
    ("EXPIRED", "COMPLETION_SESSION_EXPIRED"): (
        "identity.line_link_intent.expired",
        "EXPIRED",
    ),
    ("FAILED", "COMPLETION_SESSION_FAILED"): (
        "identity.line_link_intent.failed",
        "FAILED",
    ),
}
_KNOWN_COMPLETION_FAILURE_REASONS = frozenset(
    {
        "PROVIDER_FAILED",
        "SUBJECT_CONFLICT",
        "INACTIVE_TENANT",
        "INACTIVE_USER",
        "INACTIVE_MEMBERSHIP",
        "INACTIVE_BINDING",
    }
)

P = ParamSpec("P")
R = TypeVar("R")


class LineAccountLinkIntentErrorCode(str, Enum):
    INVALID_INPUT = "INVALID_INPUT"
    NOT_FOUND = "NOT_FOUND"
    CONTEXT_MISMATCH = "CONTEXT_MISMATCH"
    AUTHORITY_INACTIVE = "AUTHORITY_INACTIVE"
    INVALID_STATE = "INVALID_STATE"
    VERSION_CONFLICT = "VERSION_CONFLICT"
    UNSUPPORTED_PROTOCOL = "UNSUPPORTED_PROTOCOL"
    STORAGE_FAILURE = "STORAGE_FAILURE"


class LineAccountLinkIntentError(RuntimeError):
    """Closed failure that never includes identifiers or protected material."""

    def __init__(self, code: LineAccountLinkIntentErrorCode) -> None:
        self.code = code
        super().__init__(code.value)


class ProviderCallDisposition(str, Enum):
    ISSUE_NOW = "ISSUE_NOW"
    ALREADY_CLAIMED = "ALREADY_CLAIMED"
    TERMINAL = "TERMINAL"


class ProviderSessionCommitDisposition(str, Enum):
    COMMITTED_NOW = "COMMITTED_NOW"
    ALREADY_COMMITTED = "ALREADY_COMMITTED"
    TERMINAL = "TERMINAL"


class PendingDeliveryCreationDisposition(str, Enum):
    CREATED_NOW = "CREATED_NOW"
    EXISTING = "EXISTING"


class DirectCompletionDisposition(str, Enum):
    COMMITTED_NOW = "COMMITTED_NOW"
    ALREADY_CONSUMED = "ALREADY_CONSUMED"


class V2RedirectCommitDisposition(str, Enum):
    COMMITTED_NOW = "COMMITTED_NOW"
    ALREADY_COMMITTED = "ALREADY_COMMITTED"
    NOT_REDIRECTABLE = "NOT_REDIRECTABLE"


@dataclass(frozen=True, repr=False)
class RequestLocalLineSubject:
    line_user_id: str = field(repr=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.line_user_id, str)
            or _LINE_USER_ID.fullmatch(self.line_user_id) is None
        ):
            raise ValueError("LINE subject is invalid")

    def __repr__(self) -> str:
        return "RequestLocalLineSubject(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class VerifiedV2RedirectEvidence:
    tenant_id: uuid.UUID
    binding_id: uuid.UUID
    intent_id: uuid.UUID
    recovery_generation: int
    issuer: str
    target_user_id: uuid.UUID
    target_membership_id: uuid.UUID
    attempt_id: uuid.UUID
    link_session_id: uuid.UUID
    handoff_digest: str = field(repr=False)
    subject_commitment: str = field(repr=False)
    flow_id: str = field(repr=False)
    nonce_digest: str = field(repr=False)
    created_at: datetime
    reservation_at: datetime
    provider_request_started_at: datetime
    provider_response_received_at: datetime
    provider_admission_deadline: datetime
    session_expires_at: datetime
    issued_at: datetime
    expires_at: datetime

    def __post_init__(self) -> None:
        identifiers = (
            self.tenant_id,
            self.binding_id,
            self.intent_id,
            self.target_user_id,
            self.target_membership_id,
            self.attempt_id,
            self.link_session_id,
        )
        digests = (
            self.handoff_digest,
            self.subject_commitment,
            self.nonce_digest,
        )
        timestamps = (
            self.created_at,
            self.reservation_at,
            self.provider_request_started_at,
            self.provider_response_received_at,
            self.provider_admission_deadline,
            self.session_expires_at,
            self.issued_at,
            self.expires_at,
        )
        canonical_flow = False
        if isinstance(self.flow_id, str) and _FLOW_ID.fullmatch(self.flow_id):
            try:
                raw_flow = urlsafe_b64decode(self.flow_id + "==")
                canonical_flow = (
                    len(raw_flow) == 16
                    and urlsafe_b64encode(raw_flow).rstrip(b"=").decode("ascii")
                    == self.flow_id
                )
            except (ValueError, UnicodeError):
                canonical_flow = False
        if (
            not all(isinstance(value, uuid.UUID) for value in identifiers)
            or type(self.recovery_generation) is not int
            or not 1 <= self.recovery_generation <= (2**63 - 1)
            or not isinstance(self.issuer, str)
            or not self.issuer.startswith("line:provider:")
            or not all(
                isinstance(value, str) and _DIGEST.fullmatch(value) is not None
                for value in digests
            )
            or not canonical_flow
            or not all(
                isinstance(value, datetime)
                and value.tzinfo is not None
                and value.utcoffset() == timedelta(0)
                for value in timestamps
            )
        ):
            raise ValueError("V2 redirect evidence is invalid")

    def __repr__(self) -> str:
        return "VerifiedV2RedirectEvidence(<redacted>)"


@dataclass(frozen=True)
class LineAccountLinkIntentSnapshot:
    intent_id: uuid.UUID
    tenant_id: uuid.UUID
    binding_id: uuid.UUID
    protocol_version: str
    recovery_generation: int
    state: str
    created_at: datetime
    cta_dispatch_committed_at: datetime | None
    activation_expires_at: datetime | None
    ready_at: datetime | None
    human_expires_at: datetime | None
    absolute_not_after: datetime
    target_user_id: uuid.UUID | None
    target_membership_id: uuid.UUID | None
    attempt_id: uuid.UUID | None
    reservation_at: datetime | None
    provider_call_started_at: datetime | None
    provider_result_accepted_at: datetime | None
    link_session_id: uuid.UUID | None
    provider_completion_accept_until: datetime | None
    completion_status: str | None
    redirect_committed_at: datetime | None
    redirect_eligible: bool
    state_version: int
    reason_code: str | None
    audit_event_id: uuid.UUID | None
    failure_reason_proven: bool = False
    provider_rejection_proven: bool = False

    @property
    def provider_attempt_accept_until(self) -> datetime | None:
        if self.reservation_at is None:
            return None
        return self.reservation_at + timedelta(seconds=_PROVIDER_ACCEPT_SECONDS)

    @property
    def provider_redirect_admission_deadline(self) -> datetime | None:
        if self.provider_call_started_at is None:
            return None
        return self.provider_call_started_at + timedelta(
            seconds=(
                _PROVIDER_LIFETIME_SECONDS
                - _PROVIDER_REDIRECT_RESERVE_SECONDS
                - _CLOCK_MARGIN_SECONDS
            )
        )

@dataclass(frozen=True)
class ProviderCallAuthorization:
    disposition: ProviderCallDisposition
    snapshot: LineAccountLinkIntentSnapshot


@dataclass(frozen=True)
class ProviderSessionCommitResult:
    disposition: ProviderSessionCommitDisposition
    snapshot: LineAccountLinkIntentSnapshot

    @property
    def raw_nonce_use_authorized(self) -> bool:
        return self.disposition is ProviderSessionCommitDisposition.COMMITTED_NOW


@dataclass(frozen=True)
class PendingDeliveryCreationResult:
    disposition: PendingDeliveryCreationDisposition
    snapshot: LineAccountLinkIntentSnapshot


@dataclass(frozen=True)
class DirectCompletionResult:
    disposition: DirectCompletionDisposition
    identity_link_id: uuid.UUID
    account_display_name: str | None


@dataclass(frozen=True, repr=False)
class DirectNotificationTask:
    line_user_id: str = field(repr=False)
    account_display_name: str
    retry_key: uuid.UUID


@dataclass(frozen=True)
class V2RedirectCommitResult:
    disposition: V2RedirectCommitDisposition
    snapshot: LineAccountLinkIntentSnapshot

    @property
    def location_use_authorized(self) -> bool:
        return self.disposition is V2RedirectCommitDisposition.COMMITTED_NOW


@dataclass(frozen=True)
class _TerminalCompletionFacts:
    expires_at: datetime
    status: str
    redirect_committed_at: datetime | None
    failure_reason_proven: bool = False
    provider_rejection_proven: bool = False


def _provider_session_commit_result(
    snapshot: LineAccountLinkIntentSnapshot,
    *,
    committed_now: bool = False,
) -> ProviderSessionCommitResult:
    if committed_now:
        disposition = ProviderSessionCommitDisposition.COMMITTED_NOW
    elif snapshot.state in ("SESSION_COMMITTED", "CONSUMED"):
        disposition = ProviderSessionCommitDisposition.ALREADY_COMMITTED
    else:
        disposition = ProviderSessionCommitDisposition.TERMINAL
    return ProviderSessionCommitResult(disposition=disposition, snapshot=snapshot)


def _transactional(method: Callable[P, R]) -> Callable[P, R]:
    @wraps(method)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        db = kwargs.get("db")
        if db is None and len(args) > 1:
            db = args[1]
        if not isinstance(db, Session):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            )
        try:
            return method(*args, **kwargs)
        except LineAccountLinkIntentError:
            db.rollback()
            raise
        except SQLAlchemyError:
            db.rollback()
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.STORAGE_FAILURE
            ) from None
        except Exception:
            db.rollback()
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            ) from None

    return wrapped


def _uuid(value: object) -> uuid.UUID:
    if not isinstance(value, uuid.UUID):
        raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_INPUT)
    return value


def _digest(value: object) -> str:
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_INPUT)
    return value


def _protocol(value: object) -> str:
    if not isinstance(value, str) or _PROTOCOL.fullmatch(value) is None:
        raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_INPUT)
    if value not in {_PROTOCOL_VERSION, _DIRECT_PROTOCOL_VERSION}:
        raise LineAccountLinkIntentError(
            LineAccountLinkIntentErrorCode.UNSUPPORTED_PROTOCOL
        )
    return value


def _aware_utc(value: object) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() != timedelta(0)
    ):
        raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_INPUT)
    return value.astimezone(timezone.utc)


def _v2_redirect_context_matches(
    *,
    intent: LineAccountLinkIntent,
    binding: LineChannelBinding,
    completion: LineAccountLinkSession,
    evidence: VerifiedV2RedirectEvidence,
    trusted_current_generation: int,
) -> bool:
    try:
        expected_issuer = f"line:provider:{quote(binding.line_provider_id, safe='')}"
        expected_flow_digest = hashlib.sha256(
            evidence.flow_id.encode("ascii")
        ).hexdigest()
        expected_admission = evidence.provider_request_started_at + timedelta(
            seconds=(
                _PROVIDER_LIFETIME_SECONDS
                - _PROVIDER_REDIRECT_RESERVE_SECONDS
                - _CLOCK_MARGIN_SECONDS
            )
        )
        expected_session_expiry = (
            evidence.provider_response_received_at
            + timedelta(
                seconds=_PROVIDER_LIFETIME_SECONDS + _WEBHOOK_GRACE_SECONDS
            )
        )
        expected_ticket_expiry = min(
            evidence.issued_at + timedelta(seconds=60),
            expected_admission,
            expected_session_expiry - timedelta(seconds=60),
        )
    except (AttributeError, OverflowError, UnicodeEncodeError, ValueError):
        return False
    accepted_at = intent.provider_result_accepted_at
    return bool(
        type(trusted_current_generation) is int
        and trusted_current_generation > 0
        and intent.protocol_version == _PROTOCOL_VERSION
        and intent.tenant_id == evidence.tenant_id
        and intent.binding_id == evidence.binding_id
        and intent.intent_id == evidence.intent_id
        and intent.recovery_generation == evidence.recovery_generation
        and evidence.recovery_generation == trusted_current_generation
        and binding.tenant_id == evidence.tenant_id
        and expected_issuer == evidence.issuer
        and intent.target_user_id == evidence.target_user_id
        and intent.target_membership_id == evidence.target_membership_id
        and intent.attempt_id == evidence.attempt_id
        and intent.link_session_id == evidence.link_session_id
        and completion.link_session_id == evidence.link_session_id
        and completion.tenant_id == evidence.tenant_id
        and completion.binding_id == evidence.binding_id
        and completion.user_id == evidence.target_user_id
        and completion.membership_id == evidence.target_membership_id
        and hmac.compare_digest(intent.handoff_digest, evidence.handoff_digest)
        and hmac.compare_digest(
            intent.subject_commitment, evidence.subject_commitment
        )
        and intent.reserved_flow_digest is not None
        and hmac.compare_digest(intent.reserved_flow_digest, expected_flow_digest)
        and hmac.compare_digest(completion.nonce_digest, evidence.nonce_digest)
        and completion.handoff_digest is not None
        and hmac.compare_digest(completion.handoff_digest, evidence.handoff_digest)
        and intent.created_at == evidence.created_at
        and intent.reservation_at == evidence.reservation_at
        and intent.provider_call_started_at
        == evidence.provider_request_started_at
        and completion.expires_at == evidence.session_expires_at
        and evidence.provider_admission_deadline == expected_admission
        and evidence.session_expires_at == expected_session_expiry
        and evidence.expires_at == expected_ticket_expiry
        and accepted_at is not None
        and evidence.created_at
        <= evidence.reservation_at
        <= evidence.provider_request_started_at
        <= evidence.provider_response_received_at
        <= accepted_at
        <= evidence.issued_at
        < evidence.expires_at
        and evidence.provider_request_started_at
        < evidence.reservation_at + timedelta(seconds=_PROVIDER_START_SECONDS)
        and accepted_at
        < evidence.reservation_at + timedelta(seconds=_PROVIDER_ACCEPT_SECONDS)
        and timedelta(seconds=15)
        <= evidence.expires_at - evidence.issued_at
        <= timedelta(seconds=60)
        and evidence.expires_at <= intent.absolute_not_after
    )


def _v2_redirect_is_open(
    *,
    intent: LineAccountLinkIntent,
    completion: LineAccountLinkSession,
    evidence: VerifiedV2RedirectEvidence,
    authority_active: bool,
    now: datetime,
) -> bool:
    return bool(
        authority_active
        and intent.state == "SESSION_COMMITTED"
        and completion.status == "PENDING"
        and completion.completed_at is None
        and completion.identity_link_id is None
        and completion.redirect_committed_at is None
        and now < evidence.expires_at
        and now < evidence.provider_admission_deadline
        and now < evidence.session_expires_at
        and now < intent.absolute_not_after
    )


def _snapshot(
    db: Session,
    intent: LineAccountLinkIntent,
    *,
    verified_redirect_evidence: VerifiedV2RedirectEvidence | None = None,
    trusted_current_generation: int | None = None,
    trusted_now: datetime | None = None,
    binding: LineChannelBinding | None = None,
    authority_active: bool = False,
    terminal_completion: _TerminalCompletionFacts | None = None,
) -> LineAccountLinkIntentSnapshot:
    completion = None
    if (
        intent.link_session_id is not None
        and intent.target_user_id is not None
        and intent.target_membership_id is not None
    ):
        completion = db.scalar(
            select(LineAccountLinkSession)
            .where(
                LineAccountLinkSession.link_session_id == intent.link_session_id,
                LineAccountLinkSession.tenant_id == intent.tenant_id,
                LineAccountLinkSession.binding_id == intent.binding_id,
                LineAccountLinkSession.user_id == intent.target_user_id,
                LineAccountLinkSession.membership_id == intent.target_membership_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
    completion_expires_at = completion.expires_at if completion is not None else None
    completion_status = completion.status if completion is not None else None
    completion_redirect_committed_at = (
        completion.redirect_committed_at if completion is not None else None
    )
    if terminal_completion is not None:
        completion_expires_at = terminal_completion.expires_at
        completion_status = terminal_completion.status
        completion_redirect_committed_at = terminal_completion.redirect_committed_at
    redirect_eligible = bool(
        terminal_completion is None
        and completion is not None
        and verified_redirect_evidence is not None
        and trusted_current_generation is not None
        and trusted_now is not None
        and binding is not None
        and _v2_redirect_context_matches(
            intent=intent,
            binding=binding,
            completion=completion,
            evidence=verified_redirect_evidence,
            trusted_current_generation=trusted_current_generation,
        )
        and _v2_redirect_is_open(
            intent=intent,
            completion=completion,
            evidence=verified_redirect_evidence,
            authority_active=authority_active,
            now=trusted_now,
        )
    )
    return LineAccountLinkIntentSnapshot(
        intent_id=intent.intent_id,
        tenant_id=intent.tenant_id,
        binding_id=intent.binding_id,
        protocol_version=intent.protocol_version,
        recovery_generation=intent.recovery_generation,
        state=intent.state,
        created_at=intent.created_at,
        cta_dispatch_committed_at=intent.cta_dispatch_committed_at,
        activation_expires_at=intent.activation_expires_at,
        ready_at=intent.ready_at,
        human_expires_at=intent.human_expires_at,
        absolute_not_after=intent.absolute_not_after,
        target_user_id=intent.target_user_id,
        target_membership_id=intent.target_membership_id,
        attempt_id=intent.attempt_id,
        reservation_at=intent.reservation_at,
        provider_call_started_at=intent.provider_call_started_at,
        provider_result_accepted_at=intent.provider_result_accepted_at,
        link_session_id=intent.link_session_id,
        provider_completion_accept_until=completion_expires_at,
        completion_status=completion_status,
        redirect_committed_at=completion_redirect_committed_at,
        redirect_eligible=redirect_eligible,
        state_version=intent.state_version,
        reason_code=intent.reason_code,
        audit_event_id=intent.audit_event_id,
        failure_reason_proven=(
            terminal_completion.failure_reason_proven
            if terminal_completion is not None
            else False
        ),
        provider_rejection_proven=(
            terminal_completion.provider_rejection_proven
            if terminal_completion is not None
            else False
        ),
    )


class LineAccountLinkIntentService:
    def __init__(
        self,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        uuid_source: Callable[[], uuid.UUID] = uuid.uuid4,
        subject_commitment_factory: Callable[..., str] | None = None,
    ) -> None:
        self._clock = clock
        self._uuid_source = uuid_source
        self._subject_commitment_factory = subject_commitment_factory

    def _now(self) -> datetime:
        try:
            return _aware_utc(self._clock())
        except LineAccountLinkIntentError:
            raise
        except Exception:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            ) from None

    @staticmethod
    def _validated_provider_timeline(
        *,
        reservation_at: datetime,
        claim_at: datetime,
        request_started_at: datetime,
        response_received_at: datetime,
        accepted_at: datetime,
    ) -> tuple[datetime, datetime]:
        (
            reservation_at,
            claim_at,
            request_started_at,
            response_received_at,
            accepted_at,
        ) = tuple(
            _aware_utc(value)
            for value in (
                reservation_at,
                claim_at,
                request_started_at,
                response_received_at,
                accepted_at,
            )
        )
        if not (
            reservation_at
            <= claim_at
            <= request_started_at
            < reservation_at + timedelta(seconds=_PROVIDER_START_SECONDS)
            and request_started_at
            <= response_received_at
            <= accepted_at
            < reservation_at + timedelta(seconds=_PROVIDER_ACCEPT_SECONDS)
        ):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            )
        return request_started_at, response_received_at

    @staticmethod
    def _commit(
        db: Session,
        intent: LineAccountLinkIntent,
        *,
        terminal_completion: _TerminalCompletionFacts | None = None,
    ) -> LineAccountLinkIntentSnapshot:
        db.flush()
        result = _snapshot(db, intent, terminal_completion=terminal_completion)
        db.commit()
        return result

    @classmethod
    def _locked_intent(
        cls,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        intent_id: uuid.UUID,
        target_membership_id_for_lock: uuid.UUID | None = None,
        allowed_protocol_versions: tuple[str, ...] = (_PROTOCOL_VERSION,),
    ) -> LineAccountLinkIntent:
        candidate = db.execute(
            select(
                LineAccountLinkIntent.handoff_digest,
                LineAccountLinkIntent.target_membership_id,
            ).where(
                LineAccountLinkIntent.tenant_id == tenant_id,
                LineAccountLinkIntent.binding_id == binding_id,
                LineAccountLinkIntent.intent_id == intent_id,
            )
        ).one_or_none()
        if candidate is None:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.NOT_FOUND)
        handoff_digest, _initial_target_membership_id = candidate
        cls._shared_advisory_lock(db, "HandoffDigest", handoff_digest)
        reread = db.execute(
            select(
                LineAccountLinkIntent.handoff_digest,
                LineAccountLinkIntent.target_membership_id,
            )
            .where(
                LineAccountLinkIntent.tenant_id == tenant_id,
                LineAccountLinkIntent.binding_id == binding_id,
                LineAccountLinkIntent.intent_id == intent_id,
            )
            .execution_options(populate_existing=True)
        ).one_or_none()
        if reread is None or reread[0] != handoff_digest:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.NOT_FOUND)
        target_membership_id = reread[1]
        context_membership_id = (
            target_membership_id or target_membership_id_for_lock
        )
        if context_membership_id is not None:
            cls._shared_advisory_lock(
                db,
                "Context",
                tenant_id,
                binding_id,
                context_membership_id,
            )
        intent = db.scalar(
            select(LineAccountLinkIntent)
            .where(
                LineAccountLinkIntent.tenant_id == tenant_id,
                LineAccountLinkIntent.binding_id == binding_id,
                LineAccountLinkIntent.intent_id == intent_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        if intent is None:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.NOT_FOUND)
        if intent.protocol_version not in allowed_protocol_versions:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.UNSUPPORTED_PROTOCOL
            )
        allowed_target_membership_ids = {target_membership_id}
        if target_membership_id is None:
            allowed_target_membership_ids.add(target_membership_id_for_lock)
        if (
            intent.handoff_digest != handoff_digest
            or intent.target_membership_id not in allowed_target_membership_ids
        ):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
            )
        return intent

    @staticmethod
    def _conflicting_intents_statement(
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        handoff_digest: str,
        source_event_digest: str,
        subject_commitment: str,
        lock: bool,
    ):
        condition = or_(
            LineAccountLinkIntent.handoff_digest == handoff_digest,
            LineAccountLinkIntent.source_event_digest == source_event_digest,
            and_(
                LineAccountLinkIntent.tenant_id == tenant_id,
                LineAccountLinkIntent.binding_id == binding_id,
                LineAccountLinkIntent.subject_commitment == subject_commitment,
                LineAccountLinkIntent.state.in_(_NON_REISSUABLE_SUBJECT_STATES),
            ),
        )
        statement = select(LineAccountLinkIntent).where(condition).order_by(
            LineAccountLinkIntent.intent_id
        )
        return statement.with_for_update() if lock else statement

    @staticmethod
    def _locked_binding_authority(
        db: Session, *, tenant_id: uuid.UUID, binding_id: uuid.UUID
    ) -> tuple[LineChannelBinding, Tenant]:
        tenant = db.scalar(
            select(Tenant)
            .where(
                Tenant.tenant_id == tenant_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        binding = db.scalar(
            select(LineChannelBinding)
            .where(
                LineChannelBinding.tenant_id == tenant_id,
                LineChannelBinding.binding_id == binding_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        if tenant is None or binding is None:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE
            )
        return binding, tenant

    @classmethod
    def _active_binding(
        cls, db: Session, *, tenant_id: uuid.UUID, binding_id: uuid.UUID
    ) -> LineChannelBinding:
        binding, tenant = cls._locked_binding_authority(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
        )
        if binding.status != "ACTIVE" or tenant.status != "ACTIVE":
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE
            )
        return binding

    @classmethod
    def _binding_is_active(
        cls, db: Session, *, tenant_id: uuid.UUID, binding_id: uuid.UUID
    ) -> bool:
        binding, tenant = cls._locked_binding_authority(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
        )
        return binding.status == "ACTIVE" and tenant.status == "ACTIVE"

    @staticmethod
    def _locked_target_authority(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        user_id: uuid.UUID,
        membership_id: uuid.UUID,
    ) -> tuple[TenantMembership, User]:
        user = db.scalar(
            select(User)
            .where(
                User.user_id == user_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        membership = db.scalar(
            select(TenantMembership)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.membership_id == membership_id,
                TenantMembership.user_id == user_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        if user is None or membership is None:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE
            )
        return membership, user

    @classmethod
    def _locked_full_authority(
        cls,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        user_id: uuid.UUID,
        membership_id: uuid.UUID,
    ) -> tuple[LineChannelBinding, Tenant, TenantMembership, User]:
        tenant = db.scalar(
            select(Tenant)
            .where(Tenant.tenant_id == tenant_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        user = db.scalar(
            select(User)
            .where(User.user_id == user_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        membership = db.scalar(
            select(TenantMembership)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.membership_id == membership_id,
                TenantMembership.user_id == user_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        binding = db.scalar(
            select(LineChannelBinding)
            .where(
                LineChannelBinding.tenant_id == tenant_id,
                LineChannelBinding.binding_id == binding_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        if any(value is None for value in (tenant, user, membership, binding)):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE
            )
        return binding, tenant, membership, user  # type: ignore[return-value]

    @classmethod
    def _full_authority_is_active(
        cls,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        user_id: uuid.UUID,
        membership_id: uuid.UUID,
    ) -> bool:
        binding, tenant, membership, user = cls._locked_full_authority(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            user_id=user_id,
            membership_id=membership_id,
        )
        return (
            tenant.status == "ACTIVE"
            and user.status == "ACTIVE"
            and membership.membership_status == "ACTIVE"
            and binding.status == "ACTIVE"
        )

    @classmethod
    def _active_full_authority(
        cls,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        user_id: uuid.UUID,
        membership_id: uuid.UUID,
    ) -> LineChannelBinding:
        binding, tenant, membership, user = cls._locked_full_authority(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            user_id=user_id,
            membership_id=membership_id,
        )
        if (
            tenant.status != "ACTIVE"
            or user.status != "ACTIVE"
            or membership.membership_status != "ACTIVE"
            or binding.status != "ACTIVE"
        ):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE
            )
        return binding

    @classmethod
    def _active_target(
        cls,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        user_id: uuid.UUID,
        membership_id: uuid.UUID,
    ) -> TenantMembership:
        membership, user = cls._locked_target_authority(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            membership_id=membership_id,
        )
        if membership.membership_status != "ACTIVE" or user.status != "ACTIVE":
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE
            )
        return membership

    @classmethod
    def _target_is_active(
        cls,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        user_id: uuid.UUID,
        membership_id: uuid.UUID,
    ) -> bool:
        membership, user = cls._locked_target_authority(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            membership_id=membership_id,
        )
        return membership.membership_status == "ACTIVE" and user.status == "ACTIVE"

    @staticmethod
    def _new_completion_candidate(
        db: Session, *, link_session_id: uuid.UUID
    ) -> LineAccountLinkSession | None:
        return next(
            (
                candidate
                for candidate in tuple(db.new)
                if isinstance(candidate, LineAccountLinkSession)
                and candidate.link_session_id == link_session_id
            ),
            None,
        )

    @staticmethod
    def _completion_context_matches(
        completion: LineAccountLinkSession,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        target_user_id: uuid.UUID,
        target_membership_id: uuid.UUID,
        handoff_digest: str,
    ) -> bool:
        return (
            completion.tenant_id == tenant_id
            and completion.binding_id == binding_id
            and completion.user_id == target_user_id
            and completion.membership_id == target_membership_id
            and completion.handoff_digest == handoff_digest
            and completion.status == "PENDING"
            and completion.completed_at is None
            and completion.redirect_committed_at is None
            and completion.identity_link_id is None
        )

    @staticmethod
    def _terminal_completion_expectation(
        intent: LineAccountLinkIntent,
    ) -> tuple[str, str] | None:
        return _TERMINAL_COMPLETION_EXPECTATIONS.get(
            (intent.state, intent.reason_code)
        )

    @classmethod
    def _facts_from_locked_terminal_completion(
        cls,
        *,
        intent: LineAccountLinkIntent,
        completion: LineAccountLinkSession,
    ) -> _TerminalCompletionFacts | None:
        expectation = cls._terminal_completion_expectation(intent)
        if (
            expectation is None
            or intent.target_user_id is None
            or intent.target_membership_id is None
            or intent.attempt_id is None
        ):
            return None
        _event_type, expected_status = expectation
        if (
            completion.tenant_id != intent.tenant_id
            or completion.binding_id != intent.binding_id
            or completion.user_id != intent.target_user_id
            or completion.membership_id != intent.target_membership_id
            or completion.status != expected_status
            or completion.completed_at is None
            or completion.identity_link_id is not None
            or completion.handoff_digest is None
            or not hmac.compare_digest(
                completion.handoff_digest, intent.handoff_digest
            )
        ):
            return None
        try:
            expires_at = _aware_utc(completion.expires_at)
            completed_at = _aware_utc(completion.completed_at)
            created_at = _aware_utc(completion.created_at)
            redirect_committed_at = (
                _aware_utc(completion.redirect_committed_at)
                if completion.redirect_committed_at is not None
                else None
            )
        except LineAccountLinkIntentError:
            return None
        if (
            expires_at <= created_at
            or completed_at < created_at
            or (
                redirect_committed_at is not None
                and not created_at <= redirect_committed_at <= expires_at
            )
        ):
            return None
        return _TerminalCompletionFacts(
            expires_at=expires_at,
            status=completion.status,
            redirect_committed_at=redirect_committed_at,
        )

    @staticmethod
    def _canonical_event_session_id(payload: object) -> uuid.UUID | None:
        if not isinstance(payload, dict):
            return None
        return LineAccountLinkIntentService._canonical_session_id(
            payload.get("link_session_id")
        )

    @staticmethod
    def _canonical_session_id(value: object) -> uuid.UUID | None:
        if not isinstance(value, str):
            return None
        try:
            result = uuid.UUID(value)
        except (AttributeError, ValueError):
            return None
        return result if str(result) == value else None

    @classmethod
    def _terminal_event_matches(
        cls,
        *,
        intent: LineAccountLinkIntent,
        event: Event,
        expected_event_type: str,
        link_session_id: uuid.UUID,
    ) -> bool:
        payload = event.payload
        expected_event_id = uuid.uuid5(
            intent.intent_id,
            f"{expected_event_type}:{intent.state_version}",
        )
        return bool(
            event.event_id == expected_event_id
            and event.event_id == intent.audit_event_id
            and event.tenant_id == intent.tenant_id
            and event.resource_type == "LINE_ACCOUNT_LINK_INTENT"
            and event.resource_id == str(intent.intent_id)
            and event.source == "gateway"
            and event.schema_version == "1"
            and event.event_type == expected_event_type
            and isinstance(payload, dict)
            and payload.get("intent_id") == str(intent.intent_id)
            and payload.get("state") == intent.state
            and type(payload.get("state_version")) is int
            and payload.get("state_version") == intent.state_version
            and payload.get("attempt_id") == str(intent.attempt_id)
            and cls._canonical_event_session_id(payload) == link_session_id
        )

    @classmethod
    def _resolve_terminal_completion(
        cls,
        db: Session,
        intent: LineAccountLinkIntent,
    ) -> _TerminalCompletionFacts | None:
        expectation = cls._terminal_completion_expectation(intent)
        if (
            expectation is None
            or intent.audit_event_id is None
            or intent.target_user_id is None
            or intent.target_membership_id is None
            or intent.attempt_id is None
        ):
            return None
        expected_event_type, _expected_status = expectation
        candidate_session_id = db.scalar(
            select(Event.payload["link_session_id"].as_string()).where(
                Event.tenant_id == intent.tenant_id,
                Event.event_id == intent.audit_event_id,
            )
        )
        link_session_id = cls._canonical_session_id(candidate_session_id)
        if link_session_id is None:
            return None
        completion = db.scalar(
            select(LineAccountLinkSession)
            .where(LineAccountLinkSession.link_session_id == link_session_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        event = db.scalar(
            select(Event)
            .where(
                Event.tenant_id == intent.tenant_id,
                Event.event_id == intent.audit_event_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        if (
            completion is None
            or event is None
            or not cls._terminal_event_matches(
                intent=intent,
                event=event,
                expected_event_type=expected_event_type,
                link_session_id=link_session_id,
            )
        ):
            return None
        facts = cls._facts_from_locked_terminal_completion(
            intent=intent,
            completion=completion,
        )
        if facts is None or facts.status != "FAILED":
            return facts
        provider_events = list(
            db.scalars(
            select(Event)
            .where(
                Event.tenant_id == intent.tenant_id,
                    Event.event_type == "identity.link_failed",
                    Event.source == "gateway.line_account_link",
                    Event.resource_type == "line_channel_binding",
                    Event.resource_id == str(intent.binding_id),
                    Event.payload["binding_id"].as_string()
                    == str(intent.binding_id),
                    Event.payload["link_session_id"].as_string()
                    == str(link_session_id),
                    Event.payload["result"].as_string() == "FAILED",
            )
                .order_by(Event.event_id)
                .limit(2)
            .execution_options(populate_existing=True)
            .with_for_update()
            )
        )
        if len(provider_events) != 1:
            return facts
        provider_event = provider_events[0]
        provider_payload = (
            provider_event.payload
            if isinstance(provider_event.payload, dict)
            else {}
        )
        terminal_payload = event.payload if isinstance(event.payload, dict) else {}
        trigger_value = terminal_payload.get("trigger_audit_event_id")
        trigger_id = (
            cls._canonical_session_id(trigger_value)
            if trigger_value is not None
            else None
        )
        trigger_consistent = trigger_value is None or trigger_id == provider_event.event_id
        event_scope_proven = bool(
            trigger_consistent
            and provider_event.tenant_id == intent.tenant_id
            and provider_event.event_type == "identity.link_failed"
            and provider_event.source == "gateway.line_account_link"
            and provider_event.resource_type == "line_channel_binding"
            and provider_event.resource_id == str(intent.binding_id)
            and provider_payload.get("binding_id") == str(intent.binding_id)
            and provider_payload.get("link_session_id") == str(link_session_id)
            and provider_payload.get("result") == "FAILED"
        )
        provider_reason = provider_payload.get("reason")
        failure_reason_proven = bool(
            event_scope_proven
            and provider_reason in _KNOWN_COMPLETION_FAILURE_REASONS
        )
        provider_rejection_proven = bool(
            failure_reason_proven and provider_reason == "PROVIDER_FAILED"
        )
        return _TerminalCompletionFacts(
            expires_at=facts.expires_at,
            status=facts.status,
            redirect_committed_at=facts.redirect_committed_at,
            failure_reason_proven=failure_reason_proven,
            provider_rejection_proven=provider_rejection_proven,
        )

    @staticmethod
    def _audit(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        audit_event_id: uuid.UUID | None,
    ) -> uuid.UUID | None:
        if audit_event_id is None:
            return None
        event_id = _uuid(audit_event_id)
        event = db.scalar(
            select(Event)
            .where(Event.tenant_id == tenant_id, Event.event_id == event_id)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        if event is None:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.NOT_FOUND)
        return event_id

    @staticmethod
    def _advance(intent: LineAccountLinkIntent, *, now: datetime) -> None:
        intent.state_version += 1
        intent.updated_at = now

    @staticmethod
    def _record_event(
        db: Session,
        intent: LineAccountLinkIntent,
        *,
        event_type: str,
        now: datetime,
        related_link_session_id: uuid.UUID | None = None,
        trigger_audit_event_id: uuid.UUID | None = None,
    ) -> Event:
        event_id = uuid.uuid5(
            intent.intent_id,
            f"{event_type}:{intent.state_version}",
        )
        payload = {
            "intent_id": str(intent.intent_id),
            "state": intent.state,
            "state_version": intent.state_version,
        }
        if intent.attempt_id is not None:
            payload["attempt_id"] = str(intent.attempt_id)
        event_link_session_id = related_link_session_id or intent.link_session_id
        if event_link_session_id is not None:
            payload["link_session_id"] = str(event_link_session_id)
        if trigger_audit_event_id is not None:
            payload["trigger_audit_event_id"] = str(trigger_audit_event_id)
        event = Event(
            event_id=event_id,
            event_type=event_type,
            schema_version="1",
            occurred_at=now,
            tenant_id=intent.tenant_id,
            actor_type="SYSTEM",
            source="gateway",
            severity="INFO",
            sensitivity="STANDARD",
            correlation_id=str(intent.attempt_id or intent.intent_id),
            resource_type="LINE_ACCOUNT_LINK_INTENT",
            resource_id=str(intent.intent_id),
            payload=payload,
        )
        db.add(event)
        db.flush()
        intent.audit_event_id = event.event_id
        return event

    def _terminal(
        self,
        db: Session,
        intent: LineAccountLinkIntent,
        *,
        state: str,
        reason: str,
        now: datetime,
        audit_event_id: uuid.UUID | None = None,
        related_link_session_id: uuid.UUID | None = None,
    ) -> None:
        intent.state = state
        intent.reason_code = reason
        trigger_audit_event_id = self._audit(
            db,
            tenant_id=intent.tenant_id,
            audit_event_id=audit_event_id,
        )
        self._advance(intent, now=now)
        self._record_event(
            db,
            intent,
            event_type=f"identity.line_link_intent.{state.lower()}",
            now=now,
            related_link_session_id=related_link_session_id,
            trigger_audit_event_id=trigger_audit_event_id,
        )

    def _rollback_attempt_to_unknown(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        intent_id: uuid.UUID,
        attempt_id: uuid.UUID,
        target_user_id: uuid.UUID,
        target_membership_id: uuid.UUID,
        reason: str,
        audit_event_id: uuid.UUID | None,
    ) -> LineAccountLinkIntentSnapshot:
        db.rollback()
        intent = self._locked_intent(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            intent_id=intent_id,
        )
        if (
            intent.attempt_id != attempt_id
            or intent.target_user_id != target_user_id
            or intent.target_membership_id != target_membership_id
        ):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
            )
        self._locked_full_authority(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            user_id=target_user_id,
            membership_id=target_membership_id,
        )
        now = self._now()
        if intent.state in ("SESSION_COMMITTED", "CONSUMED", "UNKNOWN"):
            result = _snapshot(db, intent)
            db.commit()
            return result
        if intent.state != "ISSUANCE_RESERVED":
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_STATE
            )
        self._terminal(
            db,
            intent,
            state="UNKNOWN",
            reason=reason,
            now=now,
            audit_event_id=audit_event_id,
        )
        return self._commit(db, intent)

    @classmethod
    def _locked_committed_completion(
        cls,
        db: Session,
        intent: LineAccountLinkIntent,
    ) -> tuple[LineAccountLinkSession | None, IdentityLink | None]:
        if (
            intent.state not in ("SESSION_COMMITTED", "CONSUMED")
            or intent.target_user_id is None
            or intent.target_membership_id is None
            or intent.link_session_id is None
            or intent.provider_result_accepted_at is None
        ):
            return None, None
        completion = db.scalar(
            select(LineAccountLinkSession)
            .where(
                LineAccountLinkSession.link_session_id == intent.link_session_id,
                LineAccountLinkSession.tenant_id == intent.tenant_id,
                LineAccountLinkSession.binding_id == intent.binding_id,
                LineAccountLinkSession.user_id == intent.target_user_id,
                LineAccountLinkSession.membership_id
                == intent.target_membership_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        identity_link = None
        if completion is not None and completion.identity_link_id is not None:
            identity_link = cls._locked_identity_link(
                db,
                identity_link_id=completion.identity_link_id,
                user_id=intent.target_user_id,
            )
        return completion, identity_link

    def _reconcile_committed(
        self,
        db: Session,
        intent: LineAccountLinkIntent,
        *,
        completion: LineAccountLinkSession | None,
        identity_link: IdentityLink | None,
        authority_active: bool,
        now: datetime,
        audit_event_id: uuid.UUID | None,
        verified_redirect_evidence: VerifiedV2RedirectEvidence | None = None,
        trusted_current_generation: int | None = None,
        binding: LineChannelBinding | None = None,
    ) -> LineAccountLinkIntentSnapshot:
        related_link_session_id = intent.link_session_id
        if completion is not None and now < completion.created_at:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            )
        if (
            authority_active
            and completion is not None
            and completion.status == "PENDING"
            and completion.completed_at is None
            and completion.identity_link_id is None
            and now < completion.expires_at
        ):
            result = _snapshot(
                db,
                intent,
                verified_redirect_evidence=verified_redirect_evidence,
                trusted_current_generation=trusted_current_generation,
                trusted_now=now,
                binding=binding,
                authority_active=authority_active,
            )
            db.commit()
            return result
        if (
            authority_active
            and completion is not None
            and completion.status == "CONSUMED"
            and completion.completed_at is not None
            and identity_link is not None
            and identity_link.status == "ACTIVE"
            and identity_link.user_id == intent.target_user_id
        ):
            intent.state = "CONSUMED"
            trigger = self._audit(
                db,
                tenant_id=intent.tenant_id,
                audit_event_id=audit_event_id,
            )
            self._advance(intent, now=now)
            self._record_event(
                db,
                intent,
                event_type="identity.line_link_intent.consumed",
                now=now,
                trigger_audit_event_id=trigger,
            )
            return self._commit(db, intent)
        if (
            authority_active
            and completion is not None
            and completion.status == "PENDING"
            and completion.completed_at is None
            and completion.identity_link_id is None
            and now >= completion.expires_at
        ):
            completion.status = "EXPIRED"
            completion.completed_at = now
            completion.updated_at = now
            intent.provider_result_accepted_at = None
            intent.link_session_id = None
            self._terminal(
                db,
                intent,
                state="EXPIRED",
                reason="COMPLETION_SESSION_EXPIRED",
                now=now,
                audit_event_id=audit_event_id,
                related_link_session_id=related_link_session_id,
            )
            terminal_completion = self._resolve_terminal_completion(db, intent)
            return self._commit(
                db,
                intent,
                terminal_completion=terminal_completion,
            )
        if authority_active and completion is not None and completion.status in (
            "FAILED",
            "EXPIRED",
        ):
            terminal = completion.status
            intent.provider_result_accepted_at = None
            intent.link_session_id = None
            self._terminal(
                db,
                intent,
                state=terminal,
                reason=f"COMPLETION_SESSION_{terminal}",
                now=now,
                audit_event_id=audit_event_id,
                related_link_session_id=related_link_session_id,
            )
            terminal_completion = self._resolve_terminal_completion(db, intent)
            return self._commit(
                db,
                intent,
                terminal_completion=terminal_completion,
            )
        if (
            completion is not None
            and completion.status == "PENDING"
            and completion.completed_at is None
            and completion.identity_link_id is None
        ):
            completion.status = "EXPIRED"
            completion.completed_at = now
            completion.updated_at = now
        intent.provider_result_accepted_at = None
        intent.link_session_id = None
        self._terminal(
            db,
            intent,
            state="UNKNOWN",
            reason=(
                "AUTHORITY_REVOKED"
                if not authority_active
                else "COMPLETION_SESSION_INCONSISTENT"
            ),
            now=now,
            audit_event_id=audit_event_id,
            related_link_session_id=related_link_session_id,
        )
        return self._commit(db, intent)

    @staticmethod
    def _advisory_lock(db: Session, *keys: str) -> None:
        bind = db.get_bind()
        if bind.dialect.name != "postgresql":
            return
        lock_ids = {
            int.from_bytes(hashlib.sha256(key.encode("ascii")).digest()[:8], "big", signed=True)
            for key in keys
        }
        for lock_id in sorted(lock_ids):
            db.execute(select(func.pg_advisory_xact_lock(lock_id)))

    @staticmethod
    def _shared_advisory_lock(db: Session, domain: str, *values: object) -> None:
        bind = db.get_bind()
        if bind.dialect.name != "postgresql":
            return
        encoded = "\x00".join(
            (f"AIBox.LineAccountLink.{domain}.v1", *(str(value) for value in values))
        ).encode("utf-8")
        lock_id = int.from_bytes(
            hashlib.sha256(encoded).digest()[:8],
            byteorder="big",
            signed=True,
        )
        db.execute(select(func.pg_advisory_xact_lock(lock_id)))

    @classmethod
    def _locked_identity_link(
        cls,
        db: Session,
        *,
        identity_link_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> IdentityLink | None:
        candidate = db.execute(
            select(
                IdentityLink.provider,
                IdentityLink.issuer,
                IdentityLink.provider_subject,
            ).where(
                IdentityLink.identity_link_id == identity_link_id,
                IdentityLink.user_id == user_id,
            )
        ).one_or_none()
        if candidate is None:
            return None
        provider, issuer, provider_subject = candidate
        identity_key = f"{provider}:{len(issuer)}:{issuer}:{provider_subject}"
        cls._shared_advisory_lock(db, "IdentitySubject", identity_key)
        return db.scalar(
            select(IdentityLink)
            .where(
                IdentityLink.identity_link_id == identity_link_id,
                IdentityLink.user_id == user_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )

    def _revalidate_subject_eligibility(
        self,
        db: Session,
        *,
        intent: LineAccountLinkIntent,
        binding: LineChannelBinding,
        target_user_id: uuid.UUID,
        target_membership_id: uuid.UUID,
        line_subject: RequestLocalLineSubject,
        allow_active_same_target: bool = False,
    ) -> bool:
        if (
            not isinstance(line_subject, RequestLocalLineSubject)
            or self._subject_commitment_factory is None
        ):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            )
        issuer = f"line:provider:{quote(binding.line_provider_id, safe='')}"
        try:
            recomputed = _digest(
                self._subject_commitment_factory(
                    tenant_id=str(intent.tenant_id),
                    binding_id=str(intent.binding_id),
                    issuer=issuer,
                    line_user_id=line_subject.line_user_id,
                )
            )
        except LineAccountLinkIntentError:
            raise
        except Exception:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            ) from None
        if not hmac.compare_digest(recomputed, intent.subject_commitment):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
            )

        identity_key = (
            f"LINE:{len(issuer)}:{issuer}:{line_subject.line_user_id}"
        )
        self._shared_advisory_lock(db, "IdentitySubject", identity_key)
        identities = list(
            db.scalars(
                select(IdentityLink)
                .where(
                    IdentityLink.provider == "LINE",
                    IdentityLink.issuer == issuer,
                    IdentityLink.provider_subject == line_subject.line_user_id,
                )
                .order_by(IdentityLink.identity_link_id)
                .execution_options(populate_existing=True)
                .with_for_update()
            )
        )
        if not identities:
            return True
        if len(identities) != 1 or identities[0].user_id != target_user_id:
            return False
        try:
            from app.line_account_link_service import (
                LineAccountLinkError,
                _validate_line_lifecycle_authority,
            )

            authority = _validate_line_lifecycle_authority(
                db,
                identity_link=identities[0],
                tenant_id=intent.tenant_id,
                user_id=target_user_id,
                membership_id=target_membership_id,
                binding_id=intent.binding_id,
            )
        except LineAccountLinkError:
            return False
        return authority.state == "REVOKED" or (
            allow_active_same_target and authority.state == "ACTIVE"
        )

    @classmethod
    def _consumed_identity_is_active(
        cls,
        db: Session, intent: LineAccountLinkIntent
    ) -> bool:
        if (
            intent.state != "CONSUMED"
            or intent.link_session_id is None
            or intent.target_user_id is None
            or intent.target_membership_id is None
        ):
            return False
        completion = db.scalar(
            select(LineAccountLinkSession)
            .where(
                LineAccountLinkSession.link_session_id == intent.link_session_id,
                LineAccountLinkSession.tenant_id == intent.tenant_id,
                LineAccountLinkSession.binding_id == intent.binding_id,
                LineAccountLinkSession.user_id == intent.target_user_id,
                LineAccountLinkSession.membership_id == intent.target_membership_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        if completion is None or completion.identity_link_id is None:
            return False
        identity_link = cls._locked_identity_link(
            db,
            identity_link_id=completion.identity_link_id,
            user_id=intent.target_user_id,
        )
        return identity_link is not None and identity_link.status == "ACTIVE"

    @_transactional
    def create_pending_delivery(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        protocol_version: str,
        recovery_generation: int,
        handoff_digest: str,
        source_event_digest: str,
        subject_commitment: str,
    ) -> PendingDeliveryCreationResult:
        tenant_id = _uuid(tenant_id)
        binding_id = _uuid(binding_id)
        protocol_version = _protocol(protocol_version)
        handoff_digest = _digest(handoff_digest)
        source_event_digest = _digest(source_event_digest)
        subject_commitment = _digest(subject_commitment)
        if type(recovery_generation) is not int or recovery_generation <= 0:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            )
        self._advisory_lock(
            db,
            f"source:{source_event_digest}",
            f"subject:{tenant_id}:{binding_id}:{subject_commitment}",
        )
        self._shared_advisory_lock(db, "HandoffDigest", handoff_digest)
        conflict_query = self._conflicting_intents_statement(
            tenant_id=tenant_id,
            binding_id=binding_id,
            handoff_digest=handoff_digest,
            source_event_digest=source_event_digest,
            subject_commitment=subject_commitment,
            lock=False,
        )
        conflict_contexts = list(
            db.execute(
                conflict_query.with_only_columns(
                    LineAccountLinkIntent.tenant_id,
                    LineAccountLinkIntent.binding_id,
                    LineAccountLinkIntent.target_membership_id,
                )
            )
        )
        for conflict_tenant_id, conflict_binding_id, membership_id in sorted(
            {
                (candidate_tenant_id, candidate_binding_id, candidate_membership_id)
                for (
                    candidate_tenant_id,
                    candidate_binding_id,
                    candidate_membership_id,
                ) in conflict_contexts
                if candidate_membership_id is not None
            },
            key=lambda value: tuple(str(part) for part in value),
        ):
            self._shared_advisory_lock(
                db,
                "Context",
                conflict_tenant_id,
                conflict_binding_id,
                membership_id,
            )
        conflicts = list(
            db.scalars(
                self._conflicting_intents_statement(
                    tenant_id=tenant_id,
                    binding_id=binding_id,
                    handoff_digest=handoff_digest,
                    source_event_digest=source_event_digest,
                    subject_commitment=subject_commitment,
                    lock=True,
                ).execution_options(populate_existing=True)
            )
        )
        if len({conflict.intent_id for conflict in conflicts}) > 1:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
            )
        effective_conflicts: list[LineAccountLinkIntent] = []
        authority_locked = False
        for conflict in conflicts:
            if (
                conflict.tenant_id != tenant_id
                or conflict.binding_id != binding_id
                or conflict.protocol_version != protocol_version
                or conflict.recovery_generation != recovery_generation
                or conflict.subject_commitment != subject_commitment
            ):
                raise LineAccountLinkIntentError(
                    LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
                )
            if (
                conflict.target_user_id is not None
                and conflict.target_membership_id is not None
            ):
                self._active_full_authority(
                    db,
                    tenant_id=tenant_id,
                    binding_id=binding_id,
                    user_id=conflict.target_user_id,
                    membership_id=conflict.target_membership_id,
                )
                authority_locked = True
            else:
                self._active_binding(
                    db,
                    tenant_id=tenant_id,
                    binding_id=binding_id,
                )
                authority_locked = True
            exact_capability = (
                conflict.handoff_digest == handoff_digest
                or conflict.source_event_digest == source_event_digest
            )
            if (
                not exact_capability
                and conflict.protocol_version == _DIRECT_PROTOCOL_VERSION
                and conflict.state == "PENDING_DIRECT"
                and self._now() >= conflict.human_expires_at
            ):
                # Only a fresh request may retire the expired subject blocker.
                # Exact event/handoff replay remains EXISTING and cannot resend.
                self._terminal(
                    db, conflict, state="EXPIRED", reason="HUMAN_WINDOW_EXPIRED",
                    now=self._now(),
                )
                continue
            if (
                conflict.state == "CONSUMED"
                and not exact_capability
                and not self._consumed_identity_is_active(db, conflict)
            ):
                continue
            effective_conflicts.append(conflict)
        if effective_conflicts:
            result = _snapshot(db, effective_conflicts[0])
            db.commit()
            return PendingDeliveryCreationResult(
                disposition=PendingDeliveryCreationDisposition.EXISTING,
                snapshot=result,
            )
        if not authority_locked:
            self._active_binding(db, tenant_id=tenant_id, binding_id=binding_id)
        now = self._now()
        intent_id = _uuid(self._uuid_source())
        intent = LineAccountLinkIntent(
            intent_id=intent_id,
            tenant_id=tenant_id,
            binding_id=binding_id,
            protocol_version=protocol_version,
            recovery_generation=recovery_generation,
            handoff_digest=handoff_digest,
            source_event_digest=source_event_digest,
            subject_commitment=subject_commitment,
            created_at=now,
            absolute_not_after=now + timedelta(seconds=_ABSOLUTE_HORIZON_SECONDS),
            state="PENDING_DELIVERY",
            state_version=1,
            updated_at=now,
        )
        db.add(intent)
        created = self._commit(db, intent)
        return PendingDeliveryCreationResult(
            disposition=PendingDeliveryCreationDisposition.CREATED_NOW,
            snapshot=created,
        )

    @_transactional
    def commit_cta_dispatch(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        intent_id: uuid.UUID,
        deterministic_no_side_effect: bool,
        audit_event_id: uuid.UUID | None = None,
    ) -> LineAccountLinkIntentSnapshot:
        tenant_id, binding_id, intent_id = map(
            _uuid, (tenant_id, binding_id, intent_id)
        )
        if type(deterministic_no_side_effect) is not bool:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            )
        intent = self._locked_intent(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            intent_id=intent_id,
            allowed_protocol_versions=(_PROTOCOL_VERSION, _DIRECT_PROTOCOL_VERSION),
        )
        self._active_binding(db, tenant_id=tenant_id, binding_id=binding_id)
        now = self._now()
        if intent.cta_dispatch_committed_at is not None:
            result = _snapshot(db, intent)
            db.commit()
            return result
        if (
            intent.state in ("FAILED", "UNKNOWN")
            and intent.reason_code
            in (
                "CTA_DISPATCH_NO_SIDE_EFFECT",
                "CTA_DISPATCH_TIMEOUT",
                "CTA_DISPATCH_UNKNOWN",
            )
        ):
            result = _snapshot(db, intent)
            db.commit()
            return result
        if intent.state != "PENDING_DELIVERY":
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_STATE
            )
        if now >= intent.created_at + timedelta(seconds=_PENDING_DELIVERY_SECONDS):
            self._terminal(
                db,
                intent,
                state="FAILED" if deterministic_no_side_effect else "UNKNOWN",
                reason=(
                    "CTA_DISPATCH_TIMEOUT"
                    if deterministic_no_side_effect
                    else "CTA_DISPATCH_UNKNOWN"
                ),
                now=now,
                audit_event_id=audit_event_id,
            )
        elif deterministic_no_side_effect:
            self._terminal(
                db,
                intent,
                state="FAILED",
                reason="CTA_DISPATCH_NO_SIDE_EFFECT",
                now=now,
                audit_event_id=audit_event_id,
            )
        else:
            intent.cta_dispatch_committed_at = now
            intent.activation_expires_at = now + timedelta(
                seconds=_HUMAN_WINDOW_SECONDS
            )
            trigger_audit_event_id = self._audit(
                db,
                tenant_id=tenant_id,
                audit_event_id=audit_event_id,
            )
            self._advance(intent, now=now)
            self._record_event(
                db,
                intent,
                event_type="identity.line_link_intent.cta_dispatch_committed",
                now=now,
                trigger_audit_event_id=trigger_audit_event_id,
            )
        return self._commit(db, intent)

    @_transactional
    def activate_direct_window(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        handoff_digest: str,
        trusted_current_generation: int,
    ) -> LineAccountLinkIntentSnapshot:
        tenant_id, binding_id = map(_uuid, (tenant_id, binding_id))
        handoff_digest = _digest(handoff_digest)
        if type(trusted_current_generation) is not int or trusted_current_generation <= 0:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_INPUT)
        self._shared_advisory_lock(db, "HandoffDigest", handoff_digest)
        intent = db.scalar(
            select(LineAccountLinkIntent)
            .where(
                LineAccountLinkIntent.tenant_id == tenant_id,
                LineAccountLinkIntent.binding_id == binding_id,
                LineAccountLinkIntent.handoff_digest == handoff_digest,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        if intent is None:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.NOT_FOUND)
        if intent.protocol_version != _DIRECT_PROTOCOL_VERSION:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.UNSUPPORTED_PROTOCOL)
        if intent.recovery_generation != trusted_current_generation:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH)
        self._active_binding(db, tenant_id=tenant_id, binding_id=binding_id)
        now = self._now()
        if intent.state not in {"PENDING_DELIVERY", "PENDING_DIRECT"}:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_STATE)
        if intent.cta_dispatch_committed_at is None:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_STATE)
        if now >= intent.activation_expires_at or now >= intent.absolute_not_after:
            self._terminal(
                db,
                intent,
                state="EXPIRED",
                reason="HUMAN_WINDOW_EXPIRED",
                now=now,
            )
            return self._commit(db, intent)
        if intent.state == "PENDING_DIRECT":
            result = _snapshot(db, intent)
            db.commit()
            return result
        intent.state = "PENDING_DIRECT"
        intent.ready_at = intent.cta_dispatch_committed_at
        intent.human_expires_at = intent.activation_expires_at
        # The pending-direct shape has no completion Audit pointer. The CTA
        # event remains durable under its own resource ID; completion owns the
        # final lifecycle Audit pointer.
        intent.audit_event_id = None
        self._advance(intent, now=now)
        return self._commit(db, intent)

    @_transactional
    def complete_direct(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        intent_id: uuid.UUID,
        handoff_digest: str,
        trusted_current_generation: int,
        issuer: str,
        line_subject: RequestLocalLineSubject,
        target_user_id: uuid.UUID,
        target_membership_id: uuid.UUID,
        trace_id: str,
    ) -> DirectCompletionResult:
        tenant_id, binding_id, intent_id, target_user_id, target_membership_id = map(
            _uuid,
            (tenant_id, binding_id, intent_id, target_user_id, target_membership_id),
        )
        handoff_digest = _digest(handoff_digest)
        if (
            type(trusted_current_generation) is not int
            or trusted_current_generation <= 0
            or not isinstance(line_subject, RequestLocalLineSubject)
            or not isinstance(issuer, str)
            or not isinstance(trace_id, str)
            or not 1 <= len(trace_id) <= 128
            or self._subject_commitment_factory is None
        ):
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_INPUT)
        intent = self._locked_intent(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            intent_id=intent_id,
            target_membership_id_for_lock=target_membership_id,
            allowed_protocol_versions=(_DIRECT_PROTOCOL_VERSION,),
        )
        if (
            intent.handoff_digest != handoff_digest
            or intent.recovery_generation != trusted_current_generation
        ):
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH)
        binding = self._active_full_authority(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            user_id=target_user_id,
            membership_id=target_membership_id,
        )
        expected_issuer = f"line:provider:{quote(binding.line_provider_id, safe='')}"
        if issuer != expected_issuer:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH)
        try:
            commitment = _digest(
                self._subject_commitment_factory(
                    tenant_id=str(tenant_id),
                    binding_id=str(binding_id),
                    issuer=issuer,
                    line_user_id=line_subject.line_user_id,
                )
            )
        except LineAccountLinkIntentError:
            raise
        except Exception:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_INPUT) from None
        if not hmac.compare_digest(commitment, intent.subject_commitment):
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH)

        self._shared_advisory_lock(
            db,
            "IdentitySubject",
            f"LINE:{len(issuer)}:{issuer}:{line_subject.line_user_id}",
        )
        identities = list(
            db.scalars(
                select(IdentityLink)
                .where(
                    IdentityLink.provider == "LINE",
                    IdentityLink.issuer == issuer,
                    IdentityLink.provider_subject == line_subject.line_user_id,
                )
                .execution_options(populate_existing=True)
                .with_for_update()
            )
        )
        if len(identities) > 1:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH)
        if intent.state == "DIRECT_CONSUMED":
            if (
                intent.target_user_id != target_user_id
                or intent.target_membership_id != target_membership_id
                or len(identities) != 1
                or intent.identity_link_id != identities[0].identity_link_id
                or identities[0].user_id != target_user_id
                or identities[0].status != "ACTIVE"
            ):
                raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH)
            receipt = db.get(Event, intent.audit_event_id)
            display_name = (
                receipt.payload.get("account_display_name")
                if receipt is not None and isinstance(receipt.payload, dict)
                else None
            )
            if (
                receipt is None
                or not isinstance(receipt.payload, dict)
                or receipt.tenant_id != tenant_id
                or receipt.event_type != "identity.line_link_intent.direct_consumed"
                or receipt.resource_type != "LINE_ACCOUNT_LINK_INTENT"
                or receipt.resource_id != str(intent_id)
                or receipt.payload.get("intent_id") != str(intent_id)
                or receipt.payload.get("state") != "DIRECT_CONSUMED"
                or not isinstance(display_name, str)
                or not display_name.strip()
            ):
                raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH)
            db.rollback()
            return DirectCompletionResult(
                disposition=DirectCompletionDisposition.ALREADY_CONSUMED,
                identity_link_id=identities[0].identity_link_id,
                account_display_name=display_name,
            )
        now = self._now()
        if (
            intent.state != "PENDING_DIRECT"
            or intent.ready_at is None
            or intent.human_expires_at is None
            or now >= intent.human_expires_at
            or now >= intent.absolute_not_after
        ):
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_STATE)
        link = identities[0] if identities else None
        other_links = list(
            db.scalars(
                select(IdentityLink)
                .where(
                    IdentityLink.user_id == target_user_id,
                    IdentityLink.provider == "LINE",
                    *(
                        (IdentityLink.identity_link_id != link.identity_link_id,)
                        if link is not None
                        else ()
                    ),
                )
                .limit(2)
                .execution_options(populate_existing=True)
                .with_for_update()
            )
        )
        if other_links:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH)
        user = db.get(User, target_user_id)
        if user is None:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE)
        lifecycle_type = "identity.linked"
        lifecycle_schema = "1"
        lifecycle_payload = {
            "binding_id": str(binding_id),
            "membership_id": str(target_membership_id),
            "result": "LINKED",
        }
        if link is None:
            link = IdentityLink(
                user_id=target_user_id,
                provider="LINE",
                issuer=issuer,
                provider_subject=line_subject.line_user_id,
                provider_tenant_or_org_id=binding.line_provider_id,
                assurance_capability="STANDARD",
                status="ACTIVE",
                linked_at=now,
                revoked_at=None,
                metadata_json={},
            )
            db.add(link)
            db.flush()
        else:
            if link.status != "REVOKED":
                raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH)
            previous_user_id = link.user_id
            try:
                from app.line_account_link_service import (
                    LineAccountLinkError,
                    _validate_line_lifecycle_authority,
                )

                authority = _validate_line_lifecycle_authority(
                    db,
                    identity_link=link,
                    tenant_id=tenant_id,
                    user_id=previous_user_id,
                    membership_id=(
                        target_membership_id
                        if previous_user_id == target_user_id
                        else None
                    ),
                    binding_id=binding_id,
                )
            except LineAccountLinkError:
                raise LineAccountLinkIntentError(
                    LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
                ) from None
            if (
                authority.state != "REVOKED"
                or intent.created_at <= authority.current_event.occurred_at
            ):
                raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH)
            link.user_id = target_user_id
            link.status = "ACTIVE"
            link.revoked_at = None
            db.flush()
            lifecycle_type = "identity.link_rebound"
            lifecycle_payload = {
                "binding_id": str(binding_id),
                "membership_id": str(target_membership_id),
                "prior_authority_event_id": str(authority.current_event.event_id),
                "result": "REBOUND",
            }
            if previous_user_id != target_user_id:
                lifecycle_schema = "2"
                lifecycle_payload.update(
                    prior_user_id=str(previous_user_id),
                    prior_membership_id=str(authority.membership_id),
                    prior_binding_id=str(authority.binding.binding_id),
                )
        db.add(
            Event(
                event_type=lifecycle_type,
                schema_version=lifecycle_schema,
                occurred_at=now,
                tenant_id=tenant_id,
                actor_type="USER",
                actor_id=target_user_id,
                source="gateway.line_account_link",
                severity="INFO",
                sensitivity="STANDARD",
                trace_id=trace_id,
                resource_type="identity_link",
                resource_id=str(link.identity_link_id),
                payload=lifecycle_payload,
            )
        )
        audit_id = uuid.uuid5(
            intent.intent_id,
            f"identity.line_link_intent.direct_consumed:{intent.state_version + 1}",
        )
        db.add(
            Event(
                event_id=audit_id,
                event_type="identity.line_link_intent.direct_consumed",
                schema_version="1",
                occurred_at=now,
                tenant_id=tenant_id,
                actor_type="SYSTEM",
                source="gateway",
                severity="INFO",
                sensitivity="STANDARD",
                correlation_id=str(intent.intent_id),
                resource_type="LINE_ACCOUNT_LINK_INTENT",
                resource_id=str(intent.intent_id),
                payload={
                    "intent_id": str(intent.intent_id),
                    "state": "DIRECT_CONSUMED",
                    "state_version": intent.state_version + 1,
                    "account_display_name": str(user.primary_display_name),
                },
            )
        )
        db.flush()
        intent.state = "DIRECT_CONSUMED"
        intent.target_user_id = target_user_id
        intent.target_membership_id = target_membership_id
        intent.identity_link_id = link.identity_link_id
        intent.direct_consumed_at = now
        intent.notification_state = "UNKNOWN"
        self._advance(intent, now=now)
        intent.audit_event_id = audit_id
        self._commit(db, intent)
        return DirectCompletionResult(
            disposition=DirectCompletionDisposition.COMMITTED_NOW,
            identity_link_id=link.identity_link_id,
            account_display_name=str(user.primary_display_name),
        )

    @_transactional
    def pending_direct_notification(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        intent_id: uuid.UUID,
        trusted_current_generation: int,
    ) -> DirectNotificationTask | None:
        tenant_id, binding_id, intent_id = map(_uuid, (tenant_id, binding_id, intent_id))
        if type(trusted_current_generation) is not int or trusted_current_generation <= 0:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_INPUT)
        intent = self._locked_intent(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            intent_id=intent_id,
            allowed_protocol_versions=(_DIRECT_PROTOCOL_VERSION,),
        )
        if intent.recovery_generation != trusted_current_generation:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH)
        if intent.state != "DIRECT_CONSUMED":
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_STATE)
        if intent.notification_state == "SENT":
            db.rollback()
            return None
        if intent.notification_state != "UNKNOWN" or intent.identity_link_id is None:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_STATE)
        now = self._now()
        if intent.direct_consumed_at is None or now >= intent.direct_consumed_at + timedelta(hours=23):
            intent.notification_state = "FAILED"
            intent.updated_at = now
            db.commit()
            return None
        binding = self._active_full_authority(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            user_id=intent.target_user_id,
            membership_id=intent.target_membership_id,
        )
        link = db.get(IdentityLink, intent.identity_link_id)
        receipt = db.get(Event, intent.audit_event_id)
        display_name = (
            receipt.payload.get("account_display_name")
            if receipt is not None and isinstance(receipt.payload, dict)
            else None
        )
        if (
            link is None
            or not isinstance(display_name, str)
            or not display_name.strip()
            or link.status != "ACTIVE"
            or link.user_id != intent.target_user_id
            or link.provider != "LINE"
            or link.issuer != f"line:provider:{quote(binding.line_provider_id, safe='')}"
            or link.provider_tenant_or_org_id != binding.line_provider_id
        ):
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH)
        result = DirectNotificationTask(
            line_user_id=link.provider_subject,
            account_display_name=display_name,
            retry_key=uuid.uuid5(intent_id, "line-direct-link-success-push"),
        )
        db.rollback()
        return result

    @_transactional
    def mark_direct_notification_sent(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        intent_id: uuid.UUID,
        trusted_current_generation: int,
        retry_key: uuid.UUID,
    ) -> None:
        tenant_id, binding_id, intent_id = map(_uuid, (tenant_id, binding_id, intent_id))
        if (
            type(trusted_current_generation) is not int
            or trusted_current_generation <= 0
            or not isinstance(retry_key, uuid.UUID)
            or retry_key != uuid.uuid5(intent_id, "line-direct-link-success-push")
        ):
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_INPUT)
        intent = self._locked_intent(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            intent_id=intent_id,
            allowed_protocol_versions=(_DIRECT_PROTOCOL_VERSION,),
        )
        if intent.recovery_generation != trusted_current_generation:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH)
        if intent.state != "DIRECT_CONSUMED":
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_STATE)
        if intent.notification_state == "SENT":
            db.rollback()
            return
        if intent.notification_state != "UNKNOWN":
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.INVALID_STATE)
        intent.notification_state = "SENT"
        intent.updated_at = self._now()
        db.commit()

    @_transactional
    def activate_human_window(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        handoff_digest: str,
        audit_event_id: uuid.UUID | None = None,
    ) -> LineAccountLinkIntentSnapshot:
        tenant_id, binding_id = map(_uuid, (tenant_id, binding_id))
        handoff_digest = _digest(handoff_digest)
        self._shared_advisory_lock(db, "HandoffDigest", handoff_digest)
        intent = db.scalar(
            select(LineAccountLinkIntent)
            .where(
                LineAccountLinkIntent.tenant_id == tenant_id,
                LineAccountLinkIntent.binding_id == binding_id,
                LineAccountLinkIntent.handoff_digest == handoff_digest,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        if intent is None:
            raise LineAccountLinkIntentError(LineAccountLinkIntentErrorCode.NOT_FOUND)
        if intent.protocol_version != _PROTOCOL_VERSION:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.UNSUPPORTED_PROTOCOL
            )
        self._active_binding(db, tenant_id=tenant_id, binding_id=binding_id)
        now = self._now()
        if intent.state == "PENDING_HUMAN":
            if now >= intent.human_expires_at:
                self._terminal(
                    db,
                    intent,
                    state="EXPIRED",
                    reason="HUMAN_WINDOW_EXPIRED",
                    now=now,
                    audit_event_id=audit_event_id,
                )
                return self._commit(db, intent)
            result = _snapshot(db, intent)
            db.commit()
            return result
        if intent.state != "PENDING_DELIVERY":
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_STATE
            )
        if intent.cta_dispatch_committed_at is None:
            if now >= intent.created_at + timedelta(seconds=_PENDING_DELIVERY_SECONDS):
                self._terminal(
                    db,
                    intent,
                    state="UNKNOWN",
                    reason="CTA_DELIVERY_UNKNOWN",
                    now=now,
                    audit_event_id=audit_event_id,
                )
                return self._commit(db, intent)
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_STATE
            )
        if now >= intent.activation_expires_at or now >= intent.absolute_not_after:
            self._terminal(
                db,
                intent,
                state="EXPIRED",
                reason="ACTIVATION_WINDOW_EXPIRED",
                now=now,
                audit_event_id=audit_event_id,
            )
        else:
            intent.state = "PENDING_HUMAN"
            intent.ready_at = now
            intent.human_expires_at = now + timedelta(seconds=_HUMAN_WINDOW_SECONDS)
            trigger_audit_event_id = self._audit(
                db,
                tenant_id=tenant_id,
                audit_event_id=audit_event_id,
            )
            self._advance(intent, now=now)
            self._record_event(
                db,
                intent,
                event_type="identity.line_link_intent.human_window_activated",
                now=now,
                trigger_audit_event_id=trigger_audit_event_id,
            )
        return self._commit(db, intent)

    @_transactional
    def inspect(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        intent_id: uuid.UUID,
        audit_event_id: uuid.UUID | None = None,
        verified_redirect_evidence: VerifiedV2RedirectEvidence | None = None,
        trusted_current_generation: int | None = None,
        authenticated_user_id: uuid.UUID | None = None,
        authenticated_membership_id: uuid.UUID | None = None,
    ) -> LineAccountLinkIntentSnapshot:
        if (verified_redirect_evidence is None) != (
            trusted_current_generation is None
        ) or (
            verified_redirect_evidence is not None
            and (
                not isinstance(
                    verified_redirect_evidence, VerifiedV2RedirectEvidence
                )
                or type(trusted_current_generation) is not int
                or trusted_current_generation <= 0
            )
        ):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            )
        if (authenticated_user_id is None) != (authenticated_membership_id is None):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            )
        tenant_id, binding_id, intent_id = map(
            _uuid, (tenant_id, binding_id, intent_id)
        )
        if authenticated_user_id is not None and authenticated_membership_id is not None:
            authenticated_user_id = _uuid(authenticated_user_id)
            authenticated_membership_id = _uuid(authenticated_membership_id)
        intent = self._locked_intent(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            intent_id=intent_id,
            target_membership_id_for_lock=authenticated_membership_id,
        )
        if authenticated_user_id is not None and authenticated_membership_id is not None:
            if (
                intent.target_user_id is not None
                and (
                    intent.target_user_id != authenticated_user_id
                    or intent.target_membership_id != authenticated_membership_id
                )
            ):
                raise LineAccountLinkIntentError(
                    LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
                )
            self._active_full_authority(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                user_id=authenticated_user_id,
                membership_id=authenticated_membership_id,
            )
        terminal_completion_expected = (
            self._terminal_completion_expectation(intent) is not None
        )
        target_active = True
        if intent.state in (
            "ISSUANCE_RESERVED",
            "SESSION_COMMITTED",
            "CONSUMED",
        ) or (
            terminal_completion_expected
            and intent.target_user_id is not None
            and intent.target_membership_id is not None
        ):
            if intent.target_user_id is None or intent.target_membership_id is None:
                raise LineAccountLinkIntentError(
                    LineAccountLinkIntentErrorCode.INVALID_STATE
                )
            binding, tenant, membership, user = self._locked_full_authority(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                user_id=intent.target_user_id,
                membership_id=intent.target_membership_id,
            )
            binding_active = tenant.status == "ACTIVE" and binding.status == "ACTIVE"
            target_active = (
                user.status == "ACTIVE"
                and membership.membership_status == "ACTIVE"
            )
        else:
            binding_active = self._binding_is_active(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
            )
        terminal_completion = (
            self._resolve_terminal_completion(db, intent)
            if terminal_completion_expected
            else None
        )
        if intent.state == "SESSION_COMMITTED":
            if (
                intent.target_user_id is None
                or intent.target_membership_id is None
                or intent.link_session_id is None
            ):
                raise LineAccountLinkIntentError(
                    LineAccountLinkIntentErrorCode.INVALID_STATE
                )
            completion, identity_link = self._locked_committed_completion(db, intent)
            now = self._now()
            return self._reconcile_committed(
                db,
                intent,
                completion=completion,
                identity_link=identity_link,
                authority_active=binding_active and target_active,
                now=now,
                audit_event_id=audit_event_id,
                verified_redirect_evidence=verified_redirect_evidence,
                trusted_current_generation=trusted_current_generation,
                binding=binding,
            )
        if intent.state == "CONSUMED" and (
            not binding_active or not target_active
        ):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE
            )
        if not binding_active:
            if intent.state == "ISSUANCE_RESERVED":
                if (
                    intent.target_user_id is None
                    or intent.target_membership_id is None
                ):
                    raise LineAccountLinkIntentError(
                        LineAccountLinkIntentErrorCode.INVALID_STATE
                    )
                now = self._now()
                self._terminal(
                    db,
                    intent,
                    state="UNKNOWN",
                    reason="AUTHORITY_REVOKED",
                    now=now,
                    audit_event_id=audit_event_id,
                )
                return self._commit(db, intent)
            if intent.state in _TERMINAL_STATES:
                result = _snapshot(
                    db,
                    intent,
                    terminal_completion=terminal_completion,
                )
                db.commit()
                return result
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE
            )
        now: datetime | None = None
        terminal_state: str | None = None
        reason: str | None = None
        if intent.state == "ISSUANCE_RESERVED":
            if intent.target_user_id is None or intent.target_membership_id is None:
                raise LineAccountLinkIntentError(
                    LineAccountLinkIntentErrorCode.INVALID_STATE
                )
            now = self._now()
            if not target_active:
                terminal_state, reason = "UNKNOWN", "AUTHORITY_REVOKED"
            elif now >= intent.reservation_at + timedelta(
                seconds=_PROVIDER_ACCEPT_SECONDS
            ):
                terminal_state, reason = (
                    "UNKNOWN",
                    "PROVIDER_ATTEMPT_EXPIRED_UNKNOWN",
                )
        else:
            now = self._now()
        if intent.state == "PENDING_DELIVERY":
            if intent.cta_dispatch_committed_at is None:
                if now >= intent.created_at + timedelta(
                    seconds=_PENDING_DELIVERY_SECONDS
                ):
                    terminal_state, reason = "UNKNOWN", "CTA_DELIVERY_UNKNOWN"
            elif now >= intent.activation_expires_at:
                terminal_state, reason = "EXPIRED", "ACTIVATION_WINDOW_EXPIRED"
        elif intent.state == "PENDING_HUMAN" and now >= intent.human_expires_at:
            terminal_state, reason = "EXPIRED", "HUMAN_WINDOW_EXPIRED"
        if (
            terminal_state is None
            and intent.state in ("PENDING_DELIVERY", "PENDING_HUMAN")
            and now >= intent.absolute_not_after
        ):
            terminal_state, reason = "EXPIRED", "ABSOLUTE_WINDOW_EXPIRED"
        if terminal_state is not None and reason is not None:
            self._terminal(
                db,
                intent,
                state=terminal_state,
                reason=reason,
                now=now,
                audit_event_id=audit_event_id,
            )
            return self._commit(db, intent)
        result = _snapshot(
            db,
            intent,
            terminal_completion=terminal_completion,
        )
        db.commit()
        return result

    @_transactional
    def reserve_issuance(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        intent_id: uuid.UUID,
        target_user_id: uuid.UUID,
        target_membership_id: uuid.UUID,
        line_subject: RequestLocalLineSubject,
        reserved_flow_digest: str,
        expected_state_version: int,
        audit_event_id: uuid.UUID | None = None,
    ) -> LineAccountLinkIntentSnapshot:
        tenant_id, binding_id, intent_id, target_user_id, target_membership_id = map(
            _uuid,
            (
                tenant_id,
                binding_id,
                intent_id,
                target_user_id,
                target_membership_id,
            ),
        )
        reserved_flow_digest = _digest(reserved_flow_digest)
        if type(expected_state_version) is not int or expected_state_version <= 0:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            )
        intent = self._locked_intent(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            intent_id=intent_id,
            target_membership_id_for_lock=target_membership_id,
        )
        exact_reservation = (
            intent.reserved_flow_digest == reserved_flow_digest
            and intent.target_user_id == target_user_id
            and intent.target_membership_id == target_membership_id
        )
        binding = self._active_full_authority(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            user_id=target_user_id,
            membership_id=target_membership_id,
        )
        if not self._revalidate_subject_eligibility(
            db,
            intent=intent,
            binding=binding,
            target_user_id=target_user_id,
            target_membership_id=target_membership_id,
            line_subject=line_subject,
        ):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_STATE
            )
        if intent.state == "ISSUANCE_RESERVED" and exact_reservation:
            result = _snapshot(db, intent)
            db.commit()
            return result
        if intent.state == "ISSUANCE_RESERVED":
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
            )
        if intent.state != "PENDING_HUMAN":
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_STATE
            )
        now = self._now()
        if now >= intent.human_expires_at or now >= intent.absolute_not_after:
            self._terminal(
                db,
                intent,
                state="EXPIRED",
                reason="HUMAN_WINDOW_EXPIRED",
                now=now,
                audit_event_id=audit_event_id,
            )
            return self._commit(db, intent)
        if intent.state_version != expected_state_version:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.VERSION_CONFLICT
            )
        attempt_id = _uuid(self._uuid_source())
        intent.target_user_id = target_user_id
        intent.target_membership_id = target_membership_id
        intent.reserved_flow_digest = reserved_flow_digest
        intent.attempt_id = attempt_id
        intent.reservation_at = now
        intent.state = "ISSUANCE_RESERVED"
        trigger_audit_event_id = self._audit(
            db,
            tenant_id=tenant_id,
            audit_event_id=audit_event_id,
        )
        self._advance(intent, now=now)
        self._record_event(
            db,
            intent,
            event_type="identity.line_link_intent.issuance_reserved",
            now=now,
            trigger_audit_event_id=trigger_audit_event_id,
        )
        return self._commit(db, intent)

    @_transactional
    def mark_provider_call_started(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        intent_id: uuid.UUID,
        attempt_id: uuid.UUID,
        deterministic_no_side_effect: bool,
        audit_event_id: uuid.UUID | None = None,
    ) -> ProviderCallAuthorization:
        tenant_id, binding_id, intent_id, attempt_id = map(
            _uuid, (tenant_id, binding_id, intent_id, attempt_id)
        )
        if type(deterministic_no_side_effect) is not bool:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            )
        intent = self._locked_intent(
            db, tenant_id=tenant_id, binding_id=binding_id, intent_id=intent_id
        )
        if intent.target_user_id is None or intent.target_membership_id is None:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_STATE
            )
        authority_active = self._full_authority_is_active(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            user_id=intent.target_user_id,
            membership_id=intent.target_membership_id,
        )
        if intent.attempt_id != attempt_id:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
            )
        if intent.state in _TERMINAL_STATES:
            result = _snapshot(db, intent)
            db.commit()
            return ProviderCallAuthorization(
                disposition=ProviderCallDisposition.TERMINAL,
                snapshot=result,
            )
        if intent.state != "ISSUANCE_RESERVED":
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_STATE
            )
        now = self._now()
        if not authority_active:
            self._terminal(
                db,
                intent,
                state="UNKNOWN",
                reason="AUTHORITY_REVOKED",
                now=now,
                audit_event_id=audit_event_id,
            )
            result = self._commit(db, intent)
            return ProviderCallAuthorization(
                disposition=ProviderCallDisposition.TERMINAL,
                snapshot=result,
            )
        if intent.provider_call_started_at is not None:
            result = _snapshot(db, intent)
            db.commit()
            return ProviderCallAuthorization(
                disposition=ProviderCallDisposition.ALREADY_CLAIMED,
                snapshot=result,
            )
        if now < intent.reservation_at:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            )
        if now < intent.reservation_at + timedelta(seconds=_PROVIDER_START_SECONDS):
            intent.provider_call_started_at = now
            trigger_audit_event_id = self._audit(
                db,
                tenant_id=tenant_id,
                audit_event_id=audit_event_id,
            )
            self._advance(intent, now=now)
            self._record_event(
                db,
                intent,
                event_type="identity.line_link_intent.provider_call_started",
                now=now,
                trigger_audit_event_id=trigger_audit_event_id,
            )
        else:
            self._terminal(
                db,
                intent,
                state="FAILED" if deterministic_no_side_effect else "UNKNOWN",
                reason=(
                    "PROVIDER_START_TIMEOUT"
                    if deterministic_no_side_effect
                    else "PROVIDER_START_UNKNOWN"
                ),
                now=now,
                audit_event_id=audit_event_id,
            )
        result = self._commit(db, intent)
        return ProviderCallAuthorization(
            disposition=(
                ProviderCallDisposition.ISSUE_NOW
                if result.provider_call_started_at is not None
                else ProviderCallDisposition.TERMINAL
            ),
            snapshot=result,
        )

    @_transactional
    def commit_provider_result_with_session(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        intent_id: uuid.UUID,
        attempt_id: uuid.UUID,
        target_user_id: uuid.UUID,
        target_membership_id: uuid.UUID,
        line_subject: RequestLocalLineSubject,
        trusted_provider_request_started_at: datetime,
        trusted_provider_response_received_at: datetime,
        link_session_id: uuid.UUID,
        audit_event_id: uuid.UUID | None = None,
    ) -> ProviderSessionCommitResult:
        (
            tenant_id,
            binding_id,
            intent_id,
            attempt_id,
            target_user_id,
            target_membership_id,
            link_session_id,
        ) = map(
            _uuid,
            (
                tenant_id,
                binding_id,
                intent_id,
                attempt_id,
                target_user_id,
                target_membership_id,
                link_session_id,
            ),
        )
        request_started_at = _aware_utc(trusted_provider_request_started_at)
        response_received_at = _aware_utc(trusted_provider_response_received_at)
        candidate = self._new_completion_candidate(
            db,
            link_session_id=link_session_id,
        )
        # A caller may use a normal autoflush-enabled Session. Suppress autoflush
        # until the intent and all authority rows are locked and a prior winner is
        # inspected. Only the ISSUANCE_RESERVED winner flushes its new Session;
        # losing candidates are removed before the existing Session is locked.
        with db.no_autoflush:
            intent = self._locked_intent(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                intent_id=intent_id,
            )
            if intent.target_user_id is None or intent.target_membership_id is None:
                raise LineAccountLinkIntentError(
                    LineAccountLinkIntentErrorCode.INVALID_STATE
                )
            binding, tenant, membership, user = self._locked_full_authority(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                user_id=intent.target_user_id,
                membership_id=intent.target_membership_id,
            )
            authority_active = (
                tenant.status == "ACTIVE"
                and user.status == "ACTIVE"
                and membership.membership_status == "ACTIVE"
                and binding.status == "ACTIVE"
            )
            exact = (
                intent.attempt_id == attempt_id
                and intent.target_user_id == target_user_id
                and intent.target_membership_id == target_membership_id
            )
            if not exact:
                raise LineAccountLinkIntentError(
                    LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
                )
            subject_eligible: bool | None = None
            if intent.state == "ISSUANCE_RESERVED":
                if intent.provider_call_started_at is None:
                    raise LineAccountLinkIntentError(
                        LineAccountLinkIntentErrorCode.INVALID_STATE
                    )
                completion = candidate
                if completion is None:
                    raise LineAccountLinkIntentError(
                        LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
                    )
                if not self._completion_context_matches(
                    completion,
                    tenant_id=tenant_id,
                    binding_id=binding_id,
                    target_user_id=target_user_id,
                    target_membership_id=target_membership_id,
                    handoff_digest=intent.handoff_digest,
                ):
                    raise LineAccountLinkIntentError(
                        LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
                    )
                # These provisional trusted values only make the new row valid
                # while its database/unique-index locks are acquired. They are
                # replaced by the post-lock accepted time and response deadline
                # before commit, and rollback removes the row on every rejection.
                completion.created_at = intent.reservation_at
                completion.updated_at = intent.reservation_at
                completion.expires_at = intent.reservation_at + timedelta(
                    seconds=_PROVIDER_LIFETIME_SECONDS + _WEBHOOK_GRACE_SECONDS
                )
                db.flush([completion])
                subject_eligible = self._revalidate_subject_eligibility(
                    db,
                    intent=intent,
                    binding=binding,
                    target_user_id=target_user_id,
                    target_membership_id=target_membership_id,
                    line_subject=line_subject,
                )
            elif intent.state not in ("SESSION_COMMITTED", "CONSUMED"):
                raise LineAccountLinkIntentError(
                    LineAccountLinkIntentErrorCode.INVALID_STATE
                )
        if intent.state in ("SESSION_COMMITTED", "CONSUMED"):
            legitimate_loser = (
                candidate is not None
                and self._completion_context_matches(
                    candidate,
                    tenant_id=tenant_id,
                    binding_id=binding_id,
                    target_user_id=target_user_id,
                    target_membership_id=target_membership_id,
                    handoff_digest=intent.handoff_digest,
                )
            )
            if candidate is not None and not legitimate_loser:
                raise LineAccountLinkIntentError(
                    LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
                )
            if intent.link_session_id != link_session_id and not legitimate_loser:
                raise LineAccountLinkIntentError(
                    LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
                )
            if candidate is not None:
                db.expunge(candidate)
            completion, identity_link = self._locked_committed_completion(db, intent)
            subject_eligible = self._revalidate_subject_eligibility(
                db,
                intent=intent,
                binding=binding,
                target_user_id=target_user_id,
                target_membership_id=target_membership_id,
                line_subject=line_subject,
                allow_active_same_target=True,
            )
            if intent.state == "SESSION_COMMITTED":
                reconciled = self._reconcile_committed(
                    db,
                    intent,
                    completion=completion,
                    identity_link=identity_link,
                    authority_active=authority_active and subject_eligible,
                    now=self._now(),
                    audit_event_id=audit_event_id,
                )
            else:
                now = self._now()
                if not authority_active or not subject_eligible:
                    self._terminal(
                        db,
                        intent,
                        state="UNKNOWN",
                        reason=(
                            "AUTHORITY_REVOKED"
                            if not authority_active
                            else "IDENTITY_ELIGIBILITY_CHANGED"
                        ),
                        now=now,
                        audit_event_id=audit_event_id,
                    )
                    reconciled = self._commit(db, intent)
                else:
                    reconciled = _snapshot(db, intent)
                    db.commit()
            return _provider_session_commit_result(reconciled)
        accepted_at = self._now()
        if not authority_active or not subject_eligible:
            terminal = self._rollback_attempt_to_unknown(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                intent_id=intent_id,
                attempt_id=attempt_id,
                target_user_id=target_user_id,
                target_membership_id=target_membership_id,
                reason=(
                    "AUTHORITY_REVOKED"
                    if not authority_active
                    else "IDENTITY_ELIGIBILITY_CHANGED"
                ),
                audit_event_id=audit_event_id,
            )
            return _provider_session_commit_result(terminal)
        if accepted_at >= intent.reservation_at + timedelta(
            seconds=_PROVIDER_ACCEPT_SECONDS
        ):
            terminal = self._rollback_attempt_to_unknown(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                intent_id=intent_id,
                attempt_id=attempt_id,
                target_user_id=target_user_id,
                target_membership_id=target_membership_id,
                reason="PROVIDER_RESULT_LATE",
                audit_event_id=audit_event_id,
            )
            return _provider_session_commit_result(terminal)
        request_started_at, response_received_at = self._validated_provider_timeline(
            reservation_at=intent.reservation_at,
            claim_at=intent.provider_call_started_at,
            request_started_at=request_started_at,
            response_received_at=response_received_at,
            accepted_at=accepted_at,
        )
        completion.created_at = accepted_at
        completion.updated_at = accepted_at
        completion.expires_at = response_received_at + timedelta(
            seconds=_PROVIDER_LIFETIME_SECONDS + _WEBHOOK_GRACE_SECONDS
        )
        db.flush()
        trigger_audit_event_id = self._audit(
            db,
            tenant_id=tenant_id,
            audit_event_id=audit_event_id,
        )
        intent.provider_result_accepted_at = accepted_at
        intent.provider_call_started_at = request_started_at
        intent.link_session_id = link_session_id
        intent.state = "SESSION_COMMITTED"
        self._advance(intent, now=accepted_at)
        self._record_event(
            db,
            intent,
            event_type="identity.line_link_intent.provider_result_accepted",
            now=accepted_at,
            trigger_audit_event_id=trigger_audit_event_id,
        )
        self._record_event(
            db,
            intent,
            event_type="identity.line_link_intent.session_committed",
            now=accepted_at,
            trigger_audit_event_id=trigger_audit_event_id,
        )
        committed = self._commit(db, intent)
        return _provider_session_commit_result(committed, committed_now=True)

    @_transactional
    def cancel(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        intent_id: uuid.UUID,
        handoff_digest: str,
        audit_event_id: uuid.UUID | None = None,
    ) -> LineAccountLinkIntentSnapshot:
        tenant_id, binding_id, intent_id = map(
            _uuid, (tenant_id, binding_id, intent_id)
        )
        handoff_digest = _digest(handoff_digest)
        intent = self._locked_intent(
            db, tenant_id=tenant_id, binding_id=binding_id, intent_id=intent_id
        )
        self._active_binding(db, tenant_id=tenant_id, binding_id=binding_id)
        now = self._now()
        if intent.handoff_digest != handoff_digest:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
            )
        if intent.state == "CANCELLED":
            result = _snapshot(db, intent)
            db.commit()
            return result
        if intent.state not in ("PENDING_DELIVERY", "PENDING_HUMAN"):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_STATE
            )
        if (
            intent.state == "PENDING_DELIVERY"
            and intent.cta_dispatch_committed_at is None
            and now
            >= intent.created_at + timedelta(seconds=_PENDING_DELIVERY_SECONDS)
        ):
            self._terminal(
                db,
                intent,
                state="UNKNOWN",
                reason="CTA_DELIVERY_UNKNOWN",
                now=now,
                audit_event_id=audit_event_id,
            )
            return self._commit(db, intent)
        expiry_reason: str | None = None
        if now >= intent.absolute_not_after:
            expiry_reason = "ABSOLUTE_WINDOW_EXPIRED"
        elif intent.state == "PENDING_HUMAN" and now >= intent.human_expires_at:
            expiry_reason = "HUMAN_WINDOW_EXPIRED"
        elif (
            intent.state == "PENDING_DELIVERY"
            and intent.cta_dispatch_committed_at is not None
            and now >= intent.activation_expires_at
        ):
            expiry_reason = "ACTIVATION_WINDOW_EXPIRED"
        if expiry_reason is not None:
            self._terminal(
                db,
                intent,
                state="EXPIRED",
                reason=expiry_reason,
                now=now,
                audit_event_id=audit_event_id,
            )
            return self._commit(db, intent)
        self._terminal(
            db,
            intent,
            state="CANCELLED",
            reason="CANCELLED_BY_USER",
            now=now,
            audit_event_id=audit_event_id,
        )
        return self._commit(db, intent)

    @_transactional
    def commit_redirect(
        self,
        db: Session,
        *,
        evidence: VerifiedV2RedirectEvidence,
        trusted_current_generation: int,
    ) -> V2RedirectCommitResult:
        if (
            not isinstance(evidence, VerifiedV2RedirectEvidence)
            or type(trusted_current_generation) is not int
            or trusted_current_generation <= 0
        ):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            )
        intent = self._locked_intent(
            db,
            tenant_id=evidence.tenant_id,
            binding_id=evidence.binding_id,
            intent_id=evidence.intent_id,
            target_membership_id_for_lock=evidence.target_membership_id,
        )
        if intent.target_user_id is None or intent.target_membership_id is None:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
            )
        binding, tenant, membership, user = self._locked_full_authority(
            db,
            tenant_id=intent.tenant_id,
            binding_id=intent.binding_id,
            user_id=intent.target_user_id,
            membership_id=intent.target_membership_id,
        )
        authority_active = (
            tenant.status == "ACTIVE"
            and user.status == "ACTIVE"
            and membership.membership_status == "ACTIVE"
            and binding.status == "ACTIVE"
        )
        completion, _identity_link = self._locked_committed_completion(db, intent)
        now = self._now()
        if completion is None:
            result = _snapshot(db, intent)
            db.commit()
            return V2RedirectCommitResult(
                disposition=V2RedirectCommitDisposition.NOT_REDIRECTABLE,
                snapshot=result,
            )
        if not _v2_redirect_context_matches(
            intent=intent,
            binding=binding,
            completion=completion,
            evidence=evidence,
            trusted_current_generation=trusted_current_generation,
        ):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
            )
        if completion.redirect_committed_at is not None:
            already_committed = bool(
                authority_active
                and intent.state == "SESSION_COMMITTED"
                and completion.status == "PENDING"
                and completion.completed_at is None
                and completion.identity_link_id is None
                and now < evidence.expires_at
                and now < evidence.provider_admission_deadline
                and now < evidence.session_expires_at
                and now < intent.absolute_not_after
            )
            result = _snapshot(db, intent)
            db.commit()
            return V2RedirectCommitResult(
                disposition=(
                    V2RedirectCommitDisposition.ALREADY_COMMITTED
                    if already_committed
                    else V2RedirectCommitDisposition.NOT_REDIRECTABLE
                ),
                snapshot=result,
            )
        if not _v2_redirect_is_open(
            intent=intent,
            completion=completion,
            evidence=evidence,
            authority_active=authority_active,
            now=now,
        ):
            result = _snapshot(db, intent)
            db.commit()
            return V2RedirectCommitResult(
                disposition=V2RedirectCommitDisposition.NOT_REDIRECTABLE,
                snapshot=result,
            )
        completion.redirect_committed_at = now
        completion.updated_at = now
        db.flush()
        result = _snapshot(db, intent)
        db.commit()
        return V2RedirectCommitResult(
            disposition=V2RedirectCommitDisposition.COMMITTED_NOW,
            snapshot=result,
        )

    @_transactional
    def mark_consumed(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        intent_id: uuid.UUID,
        attempt_id: uuid.UUID,
        target_user_id: uuid.UUID,
        target_membership_id: uuid.UUID,
        link_session_id: uuid.UUID,
        audit_event_id: uuid.UUID | None = None,
    ) -> LineAccountLinkIntentSnapshot:
        (
            tenant_id,
            binding_id,
            intent_id,
            attempt_id,
            target_user_id,
            target_membership_id,
            link_session_id,
        ) = map(
            _uuid,
            (
                tenant_id,
                binding_id,
                intent_id,
                attempt_id,
                target_user_id,
                target_membership_id,
                link_session_id,
            ),
        )
        intent = self._locked_intent(
            db, tenant_id=tenant_id, binding_id=binding_id, intent_id=intent_id
        )
        authority_active = self._full_authority_is_active(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            user_id=(intent.target_user_id or target_user_id),
            membership_id=(intent.target_membership_id or target_membership_id),
        )
        if (
            intent.attempt_id != attempt_id
            or intent.target_user_id != target_user_id
            or intent.target_membership_id != target_membership_id
            or intent.link_session_id != link_session_id
        ):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
            )
        completion = db.scalar(
            select(LineAccountLinkSession)
            .where(
                LineAccountLinkSession.link_session_id == link_session_id,
                LineAccountLinkSession.tenant_id == tenant_id,
                LineAccountLinkSession.binding_id == binding_id,
                LineAccountLinkSession.user_id == target_user_id,
                LineAccountLinkSession.membership_id == target_membership_id,
            )
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        identity_link = None
        if completion is not None and completion.identity_link_id is not None:
            identity_link = self._locked_identity_link(
                db,
                identity_link_id=completion.identity_link_id,
                user_id=target_user_id,
            )
        now = self._now()
        if intent.state == "SESSION_COMMITTED" and (
            not authority_active
            or completion is None
            or completion.status != "CONSUMED"
            or completion.completed_at is None
            or identity_link is None
            or identity_link.status != "ACTIVE"
        ):
            return self._reconcile_committed(
                db,
                intent,
                completion=completion,
                identity_link=identity_link,
                authority_active=authority_active,
                now=now,
                audit_event_id=audit_event_id,
            )
        if (
            not authority_active
            or completion is None
            or completion.status != "CONSUMED"
            or identity_link is None
            or identity_link.status != "ACTIVE"
        ):
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.AUTHORITY_INACTIVE
            )
        if intent.state == "CONSUMED":
            result = _snapshot(db, intent)
            db.commit()
            return result
        if intent.state != "SESSION_COMMITTED":
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_STATE
            )
        intent.state = "CONSUMED"
        trigger_audit_event_id = self._audit(
            db,
            tenant_id=tenant_id,
            audit_event_id=audit_event_id,
        )
        self._advance(intent, now=now)
        self._record_event(
            db,
            intent,
            event_type="identity.line_link_intent.consumed",
            now=now,
            trigger_audit_event_id=trigger_audit_event_id,
        )
        return self._commit(db, intent)

    @_transactional
    def mark_provider_unknown(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        intent_id: uuid.UUID,
        attempt_id: uuid.UUID,
        deterministic_no_side_effect: bool = False,
        audit_event_id: uuid.UUID | None = None,
    ) -> LineAccountLinkIntentSnapshot:
        tenant_id, binding_id, intent_id, attempt_id = map(
            _uuid, (tenant_id, binding_id, intent_id, attempt_id)
        )
        if type(deterministic_no_side_effect) is not bool:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_INPUT
            )
        intent = self._locked_intent(
            db, tenant_id=tenant_id, binding_id=binding_id, intent_id=intent_id
        )
        if intent.attempt_id != attempt_id:
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
            )
        expected_terminal = "FAILED" if deterministic_no_side_effect else "UNKNOWN"
        if intent.state == expected_terminal:
            result = _snapshot(db, intent)
            db.commit()
            return result
        if intent.state != "ISSUANCE_RESERVED":
            raise LineAccountLinkIntentError(
                LineAccountLinkIntentErrorCode.INVALID_STATE
            )
        target_present = (
            intent.target_user_id is not None
            and intent.target_membership_id is not None
        )
        authority_active = target_present and self._full_authority_is_active(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            user_id=intent.target_user_id,
            membership_id=intent.target_membership_id,
        )
        now = self._now()
        self._terminal(
            db,
            intent,
            state=(
                expected_terminal
                if authority_active
                else "UNKNOWN"
            ),
            reason=(
                "PROVIDER_REJECTED_NO_SIDE_EFFECT"
                if authority_active and deterministic_no_side_effect
                else "PROVIDER_RESULT_UNKNOWN"
                if authority_active
                else "AUTHORITY_REVOKED"
            ),
            now=now,
            audit_event_id=audit_event_id,
        )
        return self._commit(db, intent)


__all__ = [
    "LineAccountLinkIntentError",
    "LineAccountLinkIntentErrorCode",
    "LineAccountLinkIntentService",
    "LineAccountLinkIntentSnapshot",
    "PendingDeliveryCreationDisposition",
    "PendingDeliveryCreationResult",
    "ProviderCallAuthorization",
    "ProviderCallDisposition",
    "ProviderSessionCommitDisposition",
    "ProviderSessionCommitResult",
    "V2RedirectCommitDisposition",
    "V2RedirectCommitResult",
    "VerifiedV2RedirectEvidence",
]
