from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Literal
from urllib.parse import quote, unquote_to_bytes

from sqlalchemy import inspect as sa_inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import NO_VALUE

from app.context_services import AIBoxIdentityContext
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

_LINE_ID_PATTERN = re.compile(r"^U[0-9a-f]{32}$")
_NONCE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{10,255}$")
_TRACE_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_ENCODED_LINK_TOKEN_PATTERN = re.compile(
    r"^(?:[A-Za-z0-9_.~-]|%[0-9A-F]{2}){1,1536}$"
)
_SESSION_TTL = timedelta(minutes=5)
_PROVIDER_REDIRECT_GRACE = timedelta(seconds=30)
_PROVIDER_WEBHOOK_GRACE = timedelta(seconds=60)
_POST_COMMIT_SEAL_RESERVE = timedelta(seconds=17)
# The signed initiation contract derives provider_deadline from its floored
# issued_at as: 600 second provider validity - 30 second issuance margin -
# 5 second clock margin.  Keeping this derivation here lets Product reject a
# handoff that predates the current durable revoke without changing wire v1.
_PROVIDER_DEADLINE_FROM_ISSUANCE = timedelta(seconds=565)
_OFFICIAL_LINE_ACCOUNT_LINK_BASE = (
    "https://access.line.me/dialog/bot/accountLink?linkToken="
)
_LINE_LIFECYCLE_EVENT_TYPES = (
    "identity.linked",
    "identity.link_revoked",
    "identity.link_rebound",
)


class LineAccountLinkErrorCode(StrEnum):
    INVALID_REQUEST = "INVALID_REQUEST"
    NOT_FOUND = "NOT_FOUND"
    PENDING_EXISTS = "PENDING_EXISTS"
    INVALID_OR_REPLAYED = "INVALID_OR_REPLAYED"
    EXPIRED = "EXPIRED"
    SUBJECT_CONFLICT = "SUBJECT_CONFLICT"
    INACTIVE_CONTEXT = "INACTIVE_CONTEXT"
    PERSISTENCE = "PERSISTENCE"
    AUTHORITY_CONFLICT = "AUTHORITY_CONFLICT"


_ERROR_MESSAGES = {
    LineAccountLinkErrorCode.INVALID_REQUEST: "Account link request is invalid.",
    LineAccountLinkErrorCode.NOT_FOUND: "Account link resource was not found.",
    LineAccountLinkErrorCode.PENDING_EXISTS: "An account link request is pending.",
    LineAccountLinkErrorCode.INVALID_OR_REPLAYED: "Account link result is invalid.",
    LineAccountLinkErrorCode.EXPIRED: "Account link request has expired.",
    LineAccountLinkErrorCode.SUBJECT_CONFLICT: "Account link subject is unavailable.",
    LineAccountLinkErrorCode.INACTIVE_CONTEXT: "Account link context is inactive.",
    LineAccountLinkErrorCode.PERSISTENCE: "Account link persistence is unavailable.",
    LineAccountLinkErrorCode.AUTHORITY_CONFLICT: "Account link authority is unavailable.",
}


class LineAccountLinkError(RuntimeError):
    def __init__(self, code: LineAccountLinkErrorCode) -> None:
        self.code = code
        super().__init__(_ERROR_MESSAGES[code])


class LineAccountLinkCompletionStatus(StrEnum):
    LINKED = "LINKED"
    FAILED = "FAILED"


def _is_canonical_utc_second(value: object) -> bool:
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() == timedelta(0)
        and value.microsecond == 0
    )


def _is_precomputed_official_location(value: object, *, raw_nonce: str) -> bool:
    if not isinstance(value, str) or not (
        1 <= len(value.encode("ascii", "ignore")) <= 2048
    ):
        return False
    try:
        encoded = value.encode("ascii")
    except UnicodeEncodeError:
        return False
    if len(encoded) != len(value) or not value.startswith(
        _OFFICIAL_LINE_ACCOUNT_LINK_BASE
    ):
        return False
    query = value[len(_OFFICIAL_LINE_ACCOUNT_LINK_BASE) :]
    if query.count("&nonce=") != 1:
        return False
    encoded_link_token, nonce = query.split("&nonce=", 1)
    if (
        nonce != raw_nonce
        or _ENCODED_LINK_TOKEN_PATTERN.fullmatch(encoded_link_token) is None
    ):
        return False
    try:
        link_token_bytes = unquote_to_bytes(encoded_link_token)
        link_token = link_token_bytes.decode("ascii")
    except (UnicodeDecodeError, ValueError):
        return False
    if not (1 <= len(link_token_bytes) <= 512) or any(
        byte < 0x21 or byte > 0x7E for byte in link_token_bytes
    ):
        return False
    return quote(link_token, safe="") == encoded_link_token


@dataclass(frozen=True, slots=True)
class VerifiedLineAccountLinkHandoff:
    binding_id: uuid.UUID
    handoff_digest: str = field(repr=False)
    capsule_expires_at: datetime
    provider_deadline: datetime

    def __post_init__(self) -> None:
        if (
            not isinstance(self.binding_id, uuid.UUID)
            or not isinstance(self.handoff_digest, str)
            or _DIGEST_PATTERN.fullmatch(self.handoff_digest) is None
            or not _is_canonical_utc_second(self.capsule_expires_at)
            or not _is_canonical_utc_second(self.provider_deadline)
            or self.capsule_expires_at
            > self.provider_deadline - timedelta(seconds=30)
        ):
            raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_REQUEST)


@dataclass(frozen=True, slots=True)
class VerifiedLineAccountLinkRedirect:
    link_session_id: uuid.UUID
    binding_id: uuid.UUID
    handoff_digest: str = field(repr=False)
    raw_nonce: str = field(repr=False)
    ticket_expires_at: datetime
    official_location: str = field(repr=False)

    def __post_init__(self) -> None:
        valid_shape = (
            isinstance(self.link_session_id, uuid.UUID)
            and isinstance(self.binding_id, uuid.UUID)
            and isinstance(self.handoff_digest, str)
            and _DIGEST_PATTERN.fullmatch(self.handoff_digest) is not None
            and isinstance(self.raw_nonce, str)
            and re.fullmatch(r"[A-Za-z0-9_-]{43}", self.raw_nonce) is not None
            and _is_canonical_utc_second(self.ticket_expires_at)
            and _is_precomputed_official_location(
                self.official_location,
                raw_nonce=self.raw_nonce,
            )
        )
        if not valid_shape:
            raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_REQUEST)


@dataclass(frozen=True)
class LineAccountLinkChallenge:
    link_session_id: uuid.UUID
    binding_id: uuid.UUID
    line_provider_id: str
    line_channel_id: str
    destination: str
    expires_at: datetime
    raw_nonce: str = field(repr=False)


@dataclass(frozen=True)
class LineAccountLinkCompletion:
    status: LineAccountLinkCompletionStatus
    identity_link_id: uuid.UUID | None
    idempotent: bool
    linked_account_display_name: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class LineSubjectLinkState:
    """Verified lifecycle state for one incoming LINE subject.

    The display name is deliberately available only while the exact durable
    lifecycle authority is active.  It is an internal handoff to the LINE
    reply adapter, never a lookup key or a fallback identity.
    """

    status: Literal["UNLINKED", "ACTIVE", "REVOKED_REBIND_ELIGIBLE", "BLOCKED"]
    linked_account_display_name: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.status not in {
            "UNLINKED",
            "ACTIVE",
            "REVOKED_REBIND_ELIGIBLE",
            "BLOCKED",
        }:
            raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_REQUEST)
        if self.status == "ACTIVE":
            if not isinstance(self.linked_account_display_name, str):
                raise LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE)
        elif self.linked_account_display_name is not None:
            raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_REQUEST)


@dataclass(frozen=True, slots=True)
class ReminderLineRecipientSnapshot:
    """Non-secret authority facts for a reminder, valid at this transaction's read."""

    tenant_id: uuid.UUID
    owner_user_id: uuid.UUID
    owner_membership_id: uuid.UUID
    identity_link_id: uuid.UUID
    lifecycle_event_id: uuid.UUID
    line_subject: str = field(repr=False)
    issuer: str
    line_provider_id: str
    binding_id: uuid.UUID
    line_channel_id: str
    credential_ref: uuid.UUID
    credential_updated_at: datetime


def _pending_value_matches(row: object, key: str, expected: object) -> bool:
    attribute = sa_inspect(row).attrs[key]
    history = attribute.history
    return expected in (
        *history.added,
        *history.unchanged,
        *history.deleted,
    ) or (attribute.loaded_value is not NO_VALUE and attribute.loaded_value == expected)


def _pending_primary_key_matches(row: object, expected: object) -> bool:
    identity = sa_inspect(row).identity
    return identity is not None and identity[0] == expected


@dataclass(frozen=True)
class VerifiedLineAccountLinkEvent:
    destination: str = field(repr=False)
    result: Literal["ok", "failed"]
    raw_nonce: str = field(repr=False)
    line_user_id: str | None = field(repr=False)
    trace_id: str

    def __post_init__(self) -> None:
        valid_destination = isinstance(self.destination, str) and bool(
            _LINE_ID_PATTERN.fullmatch(self.destination)
        )
        valid_result = self.result in ("ok", "failed")
        valid_nonce = isinstance(self.raw_nonce, str) and bool(
            _NONCE_PATTERN.fullmatch(self.raw_nonce)
        )
        valid_trace = isinstance(self.trace_id, str) and bool(
            _TRACE_ID_PATTERN.fullmatch(self.trace_id)
        )
        valid_source = (
            self.result == "ok"
            and isinstance(self.line_user_id, str)
            and bool(_LINE_ID_PATTERN.fullmatch(self.line_user_id))
        ) or (self.result == "failed" and self.line_user_id is None)
        if not all(
            (valid_destination, valid_result, valid_nonce, valid_trace, valid_source)
        ):
            raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_REQUEST)


@dataclass(frozen=True)
class _ContextIds:
    tenant_id: uuid.UUID
    user_id: uuid.UUID
    membership_id: uuid.UUID


@dataclass(frozen=True)
class _LineLifecycleAuthority:
    identity_link: IdentityLink
    root_event: Event
    current_event: Event
    binding: LineChannelBinding
    membership_id: uuid.UUID
    state: Literal["ACTIVE", "REVOKED"]


def canonical_line_issuer(line_provider_id: str) -> str:
    if not isinstance(line_provider_id, str) or not line_provider_id.strip():
        raise LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE)
    return f"line:provider:{quote(line_provider_id, safe='')}"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _context_ids(context: AIBoxIdentityContext) -> _ContextIds:
    try:
        tenant_id = context.tenant.tenant_id
        user_id = context.user.user_id
        membership_id = context.membership.membership_id
    except (AttributeError, TypeError):
        raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_REQUEST) from None
    if not all(
        isinstance(value, uuid.UUID) for value in (tenant_id, user_id, membership_id)
    ):
        raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_REQUEST)
    return _ContextIds(
        tenant_id=tenant_id,
        user_id=user_id,
        membership_id=membership_id,
    )


def _normalize_now(clock: Callable[[], datetime]) -> datetime:
    value = clock()
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE)
    return value.astimezone(timezone.utc)


def _utc_second(value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
    return value.astimezone(timezone.utc).replace(microsecond=0)


def _nonce_digest(raw_nonce: str) -> str:
    return hashlib.sha256(raw_nonce.encode("ascii")).hexdigest()


def _advisory_lock_id(domain: str, *values: object) -> int:
    encoded = "\x00".join(
        (f"AIBox.LineAccountLink.{domain}.v1", *(str(value) for value in values))
    ).encode("utf-8")
    return int.from_bytes(
        hashlib.sha256(encoded).digest()[:8],
        byteorder="big",
        signed=True,
    )


def _begin_product_transaction(db: Session) -> None:
    db.rollback()
    db.execute(text("SET LOCAL lock_timeout = '1000ms'"))
    db.execute(text("SET LOCAL statement_timeout = '2000ms'"))


def _lock_handoff_digest(db: Session, handoff_digest: str) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(:lock_id)"),
        {"lock_id": _advisory_lock_id("HandoffDigest", handoff_digest)},
    )


def _lock_context_advisory(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    binding_id: uuid.UUID,
    membership_id: uuid.UUID,
) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(:lock_id)"),
        {
            "lock_id": _advisory_lock_id(
                "Context",
                tenant_id,
                binding_id,
                membership_id,
            )
        },
    )


def _lock_context(
    db: Session, ids: _ContextIds
) -> tuple[Tenant, User, TenantMembership]:
    tenant = db.scalar(
        select(Tenant)
        .where(Tenant.tenant_id == ids.tenant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    user = db.scalar(
        select(User)
        .where(User.user_id == ids.user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    membership = db.scalar(
        select(TenantMembership)
        .where(
            TenantMembership.tenant_id == ids.tenant_id,
            TenantMembership.membership_id == ids.membership_id,
            TenantMembership.user_id == ids.user_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if tenant is None or user is None or membership is None:
        raise LineAccountLinkError(LineAccountLinkErrorCode.INACTIVE_CONTEXT)
    return tenant, user, membership


def _lock_binding(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    binding_id: uuid.UUID,
) -> LineChannelBinding | None:
    return db.scalar(
        select(LineChannelBinding)
        .where(
            LineChannelBinding.tenant_id == tenant_id,
            LineChannelBinding.binding_id == binding_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _lock_link_session(
    db: Session,
    *,
    link_session_id: uuid.UUID,
) -> LineAccountLinkSession | None:
    return db.scalar(
        select(LineAccountLinkSession)
        .where(LineAccountLinkSession.link_session_id == link_session_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _lock_related_v2_intent(
    db: Session,
    *,
    link_session_id: uuid.UUID,
) -> LineAccountLinkIntent | None:
    rows = list(
        db.scalars(
            select(LineAccountLinkIntent)
            .where(LineAccountLinkIntent.link_session_id == link_session_id)
            .order_by(LineAccountLinkIntent.intent_id)
            .limit(2)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    if len(rows) > 1 or (
        rows and rows[0].protocol_version != "LINE_ACCOUNT_LINK_V2"
    ):
        raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_OR_REPLAYED)
    return rows[0] if rows else None


def _v2_intent_matches_session(
    intent: LineAccountLinkIntent,
    session: LineAccountLinkSession,
) -> bool:
    return bool(
        intent.protocol_version == "LINE_ACCOUNT_LINK_V2"
        and intent.state in ("SESSION_COMMITTED", "CONSUMED")
        and intent.provider_result_accepted_at is not None
        and intent.link_session_id == session.link_session_id
        and intent.tenant_id == session.tenant_id
        and intent.binding_id == session.binding_id
        and intent.target_user_id == session.user_id
        and intent.target_membership_id == session.membership_id
        and intent.handoff_digest == session.handoff_digest
    )


def _raise_inactive_context_if_needed(
    tenant: Tenant,
    user: User,
    membership: TenantMembership,
    binding: LineChannelBinding,
) -> None:
    if _inactive_reason(tenant, user, membership, binding) is not None:
        raise LineAccountLinkError(LineAccountLinkErrorCode.INACTIVE_CONTEXT)


def _inactive_reason(
    tenant: Tenant,
    user: User,
    membership: TenantMembership,
    binding: LineChannelBinding,
) -> str | None:
    if tenant.status != "ACTIVE":
        return "INACTIVE_TENANT"
    if user.status != "ACTIVE":
        return "INACTIVE_USER"
    if membership.membership_status != "ACTIVE":
        return "INACTIVE_MEMBERSHIP"
    if binding.status != "ACTIVE":
        return "INACTIVE_BINDING"
    return None


def _failure_event(
    session: LineAccountLinkSession,
    binding: LineChannelBinding,
    event: VerifiedLineAccountLinkEvent,
    *,
    reason: str,
    occurred_at: datetime,
) -> Event:
    return Event(
        event_type="identity.link_failed",
        occurred_at=occurred_at,
        tenant_id=session.tenant_id,
        actor_type="SYSTEM",
        actor_id=None,
        source="gateway.line_account_link",
        severity="INFO",
        sensitivity="STANDARD",
        trace_id=event.trace_id,
        resource_type="line_channel_binding",
        resource_id=str(binding.binding_id),
        payload={
            "link_session_id": str(session.link_session_id),
            "binding_id": str(binding.binding_id),
            "reason": reason,
            "result": "FAILED",
        },
    )


def _payload_uuid(event: Event, key: str) -> uuid.UUID:
    raw_value = event.payload.get(key)
    try:
        return uuid.UUID(raw_value)
    except (AttributeError, TypeError, ValueError):
        raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT) from None


def _validate_line_lifecycle_authority(
    db: Session,
    *,
    identity_link: IdentityLink,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    membership_id: uuid.UUID | None = None,
    binding_id: uuid.UUID | None = None,
) -> _LineLifecycleAuthority:
    if (
        identity_link.provider != "LINE"
        or identity_link.user_id != user_id
        or identity_link.status not in ("ACTIVE", "REVOKED")
    ):
        raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)

    lifecycle_events = list(
        db.scalars(
            select(Event).where(
                Event.source == "gateway.line_account_link",
                Event.resource_type == "identity_link",
                Event.resource_id == str(identity_link.identity_link_id),
                Event.event_type.in_(_LINE_LIFECYCLE_EVENT_TYPES),
            )
        )
    )
    if not lifecycle_events or any(
        event.tenant_id != tenant_id for event in lifecycle_events
    ):
        raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)

    roots = [event for event in lifecycle_events if event.event_type == "identity.linked"]
    if len(roots) != 1:
        raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
    root = roots[0]
    if (
        root.schema_version != "1"
        or root.actor_type != "USER"
        or root.payload.get("result") != "LINKED"
    ):
        raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)

    current_owner = root.actor_id
    current_membership_id = _payload_uuid(root, "membership_id")
    current_binding_id = _payload_uuid(root, "binding_id")
    if current_owner is None:
        raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)

    remaining = {
        event.event_id: event
        for event in lifecycle_events
        if event.event_id != root.event_id
    }
    current = root
    while remaining:
        successors: list[Event] = []
        for event in remaining.values():
            if event.event_type == "identity.link_revoked":
                if event.schema_version == "1":
                    prior = event.payload.get("linked_event_id")
                elif event.schema_version == "2":
                    prior = event.payload.get("prior_authority_event_id")
                else:
                    prior = None
            elif event.event_type == "identity.link_rebound":
                if event.schema_version in ("1", "2"):
                    prior = event.payload.get("prior_authority_event_id")
                else:
                    prior = None
            else:
                raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
            # Validate an event only once its predecessor has been selected.
            # Future events can legitimately have a different actor and
            # membership while they wait behind the current lifecycle edge.
            if prior != str(current.event_id):
                continue
            if event.event_type == "identity.link_revoked":
                if event.schema_version == "1":
                    prior = event.payload.get("linked_event_id")
                elif event.schema_version == "2":
                    prior = event.payload.get("prior_authority_event_id")
                else:
                    raise LineAccountLinkError(
                        LineAccountLinkErrorCode.AUTHORITY_CONFLICT
                    )
                if (
                    event.payload.get("result") != "REVOKED"
                    or event.actor_type != "USER"
                    or event.actor_id != current_owner
                    or _payload_uuid(event, "membership_id") != current_membership_id
                    or _payload_uuid(event, "binding_id") != current_binding_id
                ):
                    raise LineAccountLinkError(
                        LineAccountLinkErrorCode.AUTHORITY_CONFLICT
                    )
            elif event.event_type == "identity.link_rebound":
                if event.schema_version == "1":
                    prior = event.payload.get("prior_authority_event_id")
                    next_owner = current_owner
                    next_membership_id = _payload_uuid(event, "membership_id")
                    next_binding_id = _payload_uuid(event, "binding_id")
                    if (
                        event.payload.get("result") != "REBOUND"
                        or event.actor_type != "USER"
                        or event.actor_id != current_owner
                        or next_membership_id != current_membership_id
                        or next_binding_id != current_binding_id
                    ):
                        raise LineAccountLinkError(
                            LineAccountLinkErrorCode.AUTHORITY_CONFLICT
                        )
                elif event.schema_version == "2":
                    prior = event.payload.get("prior_authority_event_id")
                    prior_owner = event.payload.get("prior_user_id")
                    prior_membership_id = _payload_uuid(
                        event,
                        "prior_membership_id",
                    )
                    prior_binding_id = _payload_uuid(event, "prior_binding_id")
                    next_owner = event.actor_id
                    next_membership_id = _payload_uuid(event, "membership_id")
                    next_binding_id = _payload_uuid(event, "binding_id")
                    if (
                        event.payload.get("result") != "REBOUND"
                        or event.actor_type != "USER"
                        or next_owner is None
                        or prior_owner != str(current_owner)
                        or prior_membership_id != current_membership_id
                        or prior_binding_id != current_binding_id
                        or next_owner == current_owner
                    ):
                        raise LineAccountLinkError(
                            LineAccountLinkErrorCode.AUTHORITY_CONFLICT
                        )
                else:
                    raise LineAccountLinkError(
                        LineAccountLinkErrorCode.AUTHORITY_CONFLICT
                    )
            else:
                raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
            if prior == str(current.event_id):
                successors.append(event)

        if len(successors) != 1:
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
        successor = successors[0]
        if current.event_type in ("identity.linked", "identity.link_rebound"):
            if successor.event_type != "identity.link_revoked":
                raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
            if successor.schema_version == "1" and current.event_id != root.event_id:
                raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
        elif successor.event_type != "identity.link_rebound":
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
        remaining.pop(successor.event_id)
        current = successor
        if successor.event_type == "identity.link_rebound":
            current_owner = next_owner
            current_membership_id = next_membership_id
            current_binding_id = next_binding_id

    if current_owner != user_id:
        raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
    if (
        membership_id is not None
        and current_membership_id != membership_id
        or binding_id is not None
        and current_binding_id != binding_id
    ):
        raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)

    state: Literal["ACTIVE", "REVOKED"]
    if current.event_type in ("identity.linked", "identity.link_rebound"):
        state = "ACTIVE"
        if identity_link.status != "ACTIVE" or identity_link.revoked_at is not None:
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
    else:
        state = "REVOKED"
        if identity_link.status != "REVOKED" or identity_link.revoked_at is None:
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)

    tenant = db.get(Tenant, tenant_id)
    user = db.get(User, user_id)
    membership = db.scalar(
        select(TenantMembership).where(
            TenantMembership.tenant_id == tenant_id,
            TenantMembership.membership_id == current_membership_id,
            TenantMembership.user_id == user_id,
        )
    )
    binding = db.scalar(
        select(LineChannelBinding).where(
            LineChannelBinding.tenant_id == tenant_id,
            LineChannelBinding.binding_id == current_binding_id,
        )
    )
    if (
        tenant is None
        or tenant.status != "ACTIVE"
        or user is None
        or user.status != "ACTIVE"
        or membership is None
        or membership.membership_status != "ACTIVE"
        or binding is None
        or binding.status != "ACTIVE"
        or identity_link.issuer != canonical_line_issuer(binding.line_provider_id)
        or identity_link.provider_tenant_or_org_id != binding.line_provider_id
    ):
        raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)

    return _LineLifecycleAuthority(
        identity_link=identity_link,
        root_event=root,
        current_event=current,
        binding=binding,
        membership_id=current_membership_id,
        state=state,
    )


class LineAccountLinkService:
    def __init__(
        self,
        *,
        clock: Callable[[], datetime] = _utc_now,
        nonce_factory: Callable[[int], str] = secrets.token_urlsafe,
    ) -> None:
        self._clock = clock
        self._nonce_factory = nonce_factory

    def resolve_reminder_line_recipient(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        owner_membership_id: uuid.UUID,
    ) -> ReminderLineRecipientSnapshot:
        """Resolve current authority without managing the caller's transaction."""
        with db.no_autoflush:
            return self._resolve_reminder_line_recipient_no_autoflush(
                db,
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                owner_membership_id=owner_membership_id,
            )

    def _resolve_reminder_line_recipient_no_autoflush(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        owner_user_id: uuid.UUID,
        owner_membership_id: uuid.UUID,
    ) -> ReminderLineRecipientSnapshot:
        """Resolve current authority inside a transaction owned by the caller.

        The returned facts can be compared with a later resolution. They do
        not authorize an eventual provider call without that later check.
        """
        if not all(
            isinstance(value, uuid.UUID)
            for value in (tenant_id, owner_user_id, owner_membership_id)
        ):
            raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_REQUEST)
        pending_rows = tuple(set((*db.new, *db.dirty, *db.deleted)))
        for row in pending_rows:
            if (
                isinstance(row, Tenant)
                and (
                    _pending_primary_key_matches(row, tenant_id)
                    or _pending_value_matches(row, "tenant_id", tenant_id)
                )
                or isinstance(row, User)
                and (
                    _pending_primary_key_matches(row, owner_user_id)
                    or _pending_value_matches(row, "user_id", owner_user_id)
                )
                or isinstance(row, TenantMembership)
                and (
                    _pending_primary_key_matches(row, owner_membership_id)
                    or _pending_value_matches(row, "membership_id", owner_membership_id)
                    or _pending_value_matches(row, "tenant_id", tenant_id)
                    and _pending_value_matches(row, "user_id", owner_user_id)
                )
                or isinstance(row, IdentityLink)
                and _pending_value_matches(row, "user_id", owner_user_id)
                and _pending_value_matches(row, "provider", "LINE")
            ):
                raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
        ids = _ContextIds(tenant_id, owner_user_id, owner_membership_id)
        tenant, user, membership = _lock_context(db, ids)
        if (
            tenant.status != "ACTIVE"
            or user.status != "ACTIVE"
            or membership.membership_status != "ACTIVE"
        ):
            raise LineAccountLinkError(LineAccountLinkErrorCode.INACTIVE_CONTEXT)

        # Scalar locks identify the database row before any ORM refresh can
        # overwrite a caller's pending related change.
        active_link_ids = list(
            db.scalars(
                select(IdentityLink.identity_link_id)
                .where(
                    IdentityLink.user_id == owner_user_id,
                    IdentityLink.provider == "LINE",
                    IdentityLink.status == "ACTIVE",
                )
                .limit(2)
                .with_for_update()
            )
        )
        if len(active_link_ids) != 1:
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
        link_id = active_link_ids[0]
        if any(
            isinstance(row, IdentityLink)
            and _pending_primary_key_matches(row, link_id)
            for row in pending_rows
        ):
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
        lifecycle_event_ids = set(
            db.scalars(
                select(Event.event_id).where(
                    Event.source == "gateway.line_account_link",
                    Event.resource_type == "identity_link",
                    Event.resource_id == str(link_id),
                    Event.event_type.in_(_LINE_LIFECYCLE_EVENT_TYPES),
                )
            )
        )
        for row in pending_rows:
            if isinstance(row, Event) and (
                sa_inspect(row).identity is not None
                and sa_inspect(row).identity[0] in lifecycle_event_ids
                or _pending_value_matches(row, "resource_id", str(link_id))
                and _pending_value_matches(row, "resource_type", "identity_link")
                and _pending_value_matches(row, "source", "gateway.line_account_link")
                and any(
                    _pending_value_matches(row, "event_type", event_type)
                    for event_type in _LINE_LIFECYCLE_EVENT_TYPES
                )
            ):
                raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
        db.scalar(
            select(IdentityLink)
            .where(IdentityLink.identity_link_id == link_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        authority = self._self_link_authority(db, ids=ids, lock=True)
        if authority is None:
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
        identity, _current_event, binding = authority
        if identity.identity_link_id != link_id:
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
        if _LINE_ID_PATTERN.fullmatch(identity.provider_subject) is None:
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)

        if any(
            isinstance(row, LineChannelBinding)
            and (
                _pending_primary_key_matches(row, binding.binding_id)
                or _pending_value_matches(row, "binding_id", binding.binding_id)
            )
            for row in pending_rows
        ):
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)

        refreshed_binding = _lock_binding(
            db, tenant_id=tenant_id, binding_id=binding.binding_id
        )
        if refreshed_binding is None:
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
        lifecycle = _validate_line_lifecycle_authority(
            db,
            identity_link=identity,
            tenant_id=tenant_id,
            user_id=owner_user_id,
            membership_id=owner_membership_id,
            binding_id=refreshed_binding.binding_id,
        )
        if lifecycle.state != "ACTIVE" or lifecycle.binding.status != "ACTIVE":
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
        credential_ref = lifecycle.binding.channel_access_token_ref
        if credential_ref is None:
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
        credential = db.execute(
            select(
                secret_records.c.tenant_id,
                secret_records.c.secret_id,
                secret_records.c.secret_type,
                secret_records.c.status,
                secret_records.c.updated_at,
            )
            .where(
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_id == credential_ref,
            )
            .with_for_update()
        ).one_or_none()
        if (
            credential is None
            or credential.tenant_id != tenant_id
            or credential.secret_id != credential_ref
            or credential.secret_type != "LINE_CHANNEL_ACCESS_TOKEN"
            or credential.status != "ACTIVE"
            or credential.updated_at is None
        ):
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)

        return ReminderLineRecipientSnapshot(
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            owner_membership_id=owner_membership_id,
            identity_link_id=identity.identity_link_id,
            lifecycle_event_id=lifecycle.current_event.event_id,
            line_subject=identity.provider_subject,
            issuer=identity.issuer,
            line_provider_id=lifecycle.binding.line_provider_id,
            binding_id=lifecycle.binding.binding_id,
            line_channel_id=lifecycle.binding.line_channel_id,
            credential_ref=credential_ref,
            credential_updated_at=credential.updated_at,
        )

    def cleanup_expired_sessions(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        limit: int,
    ) -> int:
        if (
            not isinstance(tenant_id, uuid.UUID)
            or not isinstance(binding_id, uuid.UUID)
            or not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= 100
        ):
            raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_REQUEST)
        try:
            _begin_product_transaction(db)
            now = _normalize_now(self._clock)
            rows = list(
                db.scalars(
                    select(LineAccountLinkSession)
                    .where(
                        LineAccountLinkSession.tenant_id == tenant_id,
                        LineAccountLinkSession.binding_id == binding_id,
                        LineAccountLinkSession.expires_at
                        <= now - timedelta(seconds=5),
                        ~select(LineAccountLinkIntent.intent_id)
                        .where(
                            (
                                LineAccountLinkIntent.link_session_id
                                == LineAccountLinkSession.link_session_id
                            )
                            | (
                                (
                                    LineAccountLinkIntent.protocol_version
                                    == "LINE_ACCOUNT_LINK_V2"
                                )
                                & (
                                    LineAccountLinkIntent.tenant_id
                                    == LineAccountLinkSession.tenant_id
                                )
                                & (
                                    LineAccountLinkIntent.binding_id
                                    == LineAccountLinkSession.binding_id
                                )
                                & (
                                    LineAccountLinkIntent.handoff_digest
                                    == LineAccountLinkSession.handoff_digest
                                )
                            )
                        )
                        .exists(),
                    )
                    .order_by(LineAccountLinkSession.expires_at)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            )
            for row in rows:
                db.delete(row)
            db.commit()
            return len(rows)
        except LineAccountLinkError:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE) from None

    def line_subject_link_state(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        line_provider_id: str,
        line_user_id: str,
    ) -> LineSubjectLinkState:
        if (
            not isinstance(tenant_id, uuid.UUID)
            or not isinstance(binding_id, uuid.UUID)
            or not isinstance(line_provider_id, str)
            or not line_provider_id.strip()
            or not isinstance(line_user_id, str)
            or _LINE_ID_PATTERN.fullmatch(line_user_id) is None
        ):
            raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_REQUEST)
        try:
            _begin_product_transaction(db)
            binding = db.scalar(
                select(LineChannelBinding).where(
                    LineChannelBinding.tenant_id == tenant_id,
                    LineChannelBinding.binding_id == binding_id,
                    LineChannelBinding.line_provider_id == line_provider_id,
                    LineChannelBinding.status == "ACTIVE",
                )
            )
            if binding is None:
                raise LineAccountLinkError(LineAccountLinkErrorCode.NOT_FOUND)
            identity = db.scalar(
                select(IdentityLink).where(
                    IdentityLink.provider == "LINE",
                    IdentityLink.issuer == canonical_line_issuer(line_provider_id),
                    IdentityLink.provider_subject == line_user_id,
                )
            )
            if identity is None:
                db.rollback()
                return LineSubjectLinkState(status="UNLINKED")
            try:
                authority = _validate_line_lifecycle_authority(
                    db,
                    identity_link=identity,
                    tenant_id=tenant_id,
                    user_id=identity.user_id,
                    binding_id=binding_id,
                )
            except LineAccountLinkError as exc:
                if exc.code is not LineAccountLinkErrorCode.AUTHORITY_CONFLICT:
                    raise
                db.rollback()
                return LineSubjectLinkState(status="BLOCKED")
            if authority.state == "ACTIVE":
                user = db.get(User, identity.user_id)
                if user is None or not isinstance(user.primary_display_name, str):
                    raise LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE)
                account_display_name = user.primary_display_name
                db.rollback()
                return LineSubjectLinkState(
                    status="ACTIVE",
                    linked_account_display_name=account_display_name,
                )
            db.rollback()
            return LineSubjectLinkState(status="REVOKED_REBIND_ELIGIBLE")
        except LineAccountLinkError:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE) from None

    def line_subject_status(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        line_provider_id: str,
        line_user_id: str,
    ) -> Literal["UNLINKED", "ACTIVE", "REVOKED_REBIND_ELIGIBLE", "BLOCKED"]:
        """Compatibility view for callers that do not render an account name."""
        return self.line_subject_link_state(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            line_provider_id=line_provider_id,
            line_user_id=line_user_id,
        ).status

    def _self_link_authority(
        self,
        db: Session,
        *,
        ids: _ContextIds,
        lock: bool,
    ) -> tuple[IdentityLink, Event, LineChannelBinding] | None:
        active_links_statement = select(IdentityLink).where(
            IdentityLink.user_id == ids.user_id,
            IdentityLink.provider == "LINE",
            IdentityLink.status == "ACTIVE",
        ).limit(2)
        if lock:
            active_links_statement = active_links_statement.with_for_update()
        active_links = list(db.scalars(active_links_statement))
        if not active_links:
            return None
        if len(active_links) != 1:
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
        identity = active_links[0]
        authority = _validate_line_lifecycle_authority(
            db,
            identity_link=identity,
            tenant_id=ids.tenant_id,
            user_id=ids.user_id,
            membership_id=ids.membership_id,
        )
        if authority.state != "ACTIVE":
            raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
        return identity, authority.current_event, authority.binding

    def self_line_link_status(
        self,
        db: Session,
        *,
        context: AIBoxIdentityContext,
    ) -> bool:
        ids = _context_ids(context)
        try:
            _begin_product_transaction(db)
            tenant, user, membership = _lock_context(db, ids)
            if (
                tenant.status != "ACTIVE"
                or user.status != "ACTIVE"
                or membership.membership_status != "ACTIVE"
            ):
                raise LineAccountLinkError(LineAccountLinkErrorCode.INACTIVE_CONTEXT)
            result = self._self_link_authority(db, ids=ids, lock=False) is not None
            db.rollback()
            return result
        except LineAccountLinkError:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE) from None

    def revoke_self_line_link(
        self,
        db: Session,
        *,
        context: AIBoxIdentityContext,
    ) -> bool:
        ids = _context_ids(context)
        try:
            _begin_product_transaction(db)
            tenant, user, membership = _lock_context(db, ids)
            if (
                tenant.status != "ACTIVE"
                or user.status != "ACTIVE"
                or membership.membership_status != "ACTIVE"
            ):
                raise LineAccountLinkError(LineAccountLinkErrorCode.INACTIVE_CONTEXT)
            authority = self._self_link_authority(db, ids=ids, lock=True)
            if authority is None:
                db.rollback()
                return False
            identity, prior_authority_event, binding = authority
            now = _normalize_now(self._clock)
            identity.status = "REVOKED"
            identity.revoked_at = now
            db.add(
                Event(
                    event_type="identity.link_revoked",
                    schema_version="2",
                    occurred_at=now,
                    tenant_id=ids.tenant_id,
                    actor_type="USER",
                    actor_id=ids.user_id,
                    source="gateway.line_account_link",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="identity_link",
                    resource_id=str(identity.identity_link_id),
                    payload={
                        "binding_id": str(binding.binding_id),
                        "membership_id": str(ids.membership_id),
                        "prior_authority_event_id": str(
                            prior_authority_event.event_id
                        ),
                        "result": "REVOKED",
                    },
                )
            )
            db.commit()
            return True
        except LineAccountLinkError:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE) from None

    def start(
        self,
        db: Session,
        *,
        context: AIBoxIdentityContext,
        handoff: VerifiedLineAccountLinkHandoff,
    ) -> LineAccountLinkChallenge:
        if not isinstance(handoff, VerifiedLineAccountLinkHandoff):
            raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_REQUEST)
        ids = _context_ids(context)
        try:
            _begin_product_transaction(db)
            _lock_handoff_digest(db, handoff.handoff_digest)
            _lock_context_advisory(
                db,
                tenant_id=ids.tenant_id,
                binding_id=handoff.binding_id,
                membership_id=ids.membership_id,
            )
            tenant, user, membership = _lock_context(db, ids)
            binding = _lock_binding(
                db,
                tenant_id=ids.tenant_id,
                binding_id=handoff.binding_id,
            )
            if binding is None:
                raise LineAccountLinkError(LineAccountLinkErrorCode.NOT_FOUND)
            _raise_inactive_context_if_needed(tenant, user, membership, binding)

            claimed = db.scalar(
                select(LineAccountLinkSession)
                .where(
                    LineAccountLinkSession.handoff_digest
                    == handoff.handoff_digest
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if claimed is not None:
                raise LineAccountLinkError(
                    LineAccountLinkErrorCode.INVALID_OR_REPLAYED
                )

            pending = db.scalar(
                select(LineAccountLinkSession)
                .where(
                    LineAccountLinkSession.tenant_id == ids.tenant_id,
                    LineAccountLinkSession.binding_id == binding.binding_id,
                    LineAccountLinkSession.membership_id == ids.membership_id,
                    LineAccountLinkSession.status == "PENDING",
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            now = _normalize_now(self._clock)
            redirect_deadline = (
                handoff.provider_deadline - _PROVIDER_REDIRECT_GRACE
            )
            if (
                handoff.capsule_expires_at <= now
                or redirect_deadline - now < _POST_COMMIT_SEAL_RESERVE
            ):
                raise LineAccountLinkError(LineAccountLinkErrorCode.EXPIRED)

            identities = list(
                db.scalars(
                    select(IdentityLink)
                    .where(
                        IdentityLink.user_id == ids.user_id,
                        IdentityLink.provider == "LINE",
                        IdentityLink.issuer
                        == canonical_line_issuer(binding.line_provider_id),
                        IdentityLink.provider_tenant_or_org_id
                        == binding.line_provider_id,
                    )
                    .limit(2)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            )
            if len(identities) > 1:
                raise LineAccountLinkError(LineAccountLinkErrorCode.AUTHORITY_CONFLICT)
            if identities:
                authority = _validate_line_lifecycle_authority(
                    db,
                    identity_link=identities[0],
                    tenant_id=ids.tenant_id,
                    user_id=ids.user_id,
                    membership_id=ids.membership_id,
                    binding_id=binding.binding_id,
                )
                if authority.state == "REVOKED":
                    handoff_issued_at = (
                        handoff.provider_deadline
                        - _PROVIDER_DEADLINE_FROM_ISSUANCE
                    )
                    if handoff_issued_at <= _utc_second(
                        authority.current_event.occurred_at
                    ):
                        raise LineAccountLinkError(
                            LineAccountLinkErrorCode.AUTHORITY_CONFLICT
                        )
            if pending is not None:
                live_pending = pending.expires_at > now
                exact_owner = (
                    pending.tenant_id == ids.tenant_id
                    and pending.binding_id == binding.binding_id
                    and pending.membership_id == ids.membership_id
                    and pending.user_id == ids.user_id
                )
                if live_pending and (
                    pending.redirect_committed_at is not None or not exact_owner
                ):
                    raise LineAccountLinkError(LineAccountLinkErrorCode.PENDING_EXISTS)
                pending.status = "EXPIRED"
                pending.completed_at = now
                pending.updated_at = now
                # Release the partial one-PENDING index inside this transaction
                # before inserting the fresh, explicitly confirmed flow.  A
                # later failure rolls this mutation back with the new insert.
                db.flush()

            raw_nonce = self._nonce_factory(32)
            if not isinstance(raw_nonce, str) or not _NONCE_PATTERN.fullmatch(
                raw_nonce
            ):
                raise LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE)
            row = LineAccountLinkSession(
                tenant_id=ids.tenant_id,
                binding_id=binding.binding_id,
                membership_id=ids.membership_id,
                user_id=ids.user_id,
                handoff_digest=handoff.handoff_digest,
                nonce_digest=_nonce_digest(raw_nonce),
                status="PENDING",
                expires_at=min(
                    now + _SESSION_TTL,
                    handoff.provider_deadline + _PROVIDER_WEBHOOK_GRACE,
                ),
                redirect_committed_at=None,
                completed_at=None,
                identity_link_id=None,
                created_at=now,
                updated_at=now,
            )
            db.add(row)
            db.flush()
            challenge = LineAccountLinkChallenge(
                link_session_id=row.link_session_id,
                binding_id=binding.binding_id,
                line_provider_id=binding.line_provider_id,
                line_channel_id=binding.line_channel_id,
                destination=binding.line_destination,
                expires_at=row.expires_at,
                raw_nonce=raw_nonce,
            )
            db.commit()
            return challenge
        except IntegrityError as exc:
            constraint_name = getattr(getattr(exc, "orig", None), "diag", None)
            constraint_name = getattr(constraint_name, "constraint_name", None)
            db.rollback()
            if constraint_name == "uq_line_link_sessions_handoff_digest":
                raise LineAccountLinkError(
                    LineAccountLinkErrorCode.INVALID_OR_REPLAYED
                ) from None
            if constraint_name == "uq_line_link_sessions_one_pending":
                raise LineAccountLinkError(
                    LineAccountLinkErrorCode.PENDING_EXISTS
                ) from None
            raise LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE) from None
        except LineAccountLinkError:
            db.rollback()
            raise
        except Exception:  # noqa: BLE001 - database/session is a persistence boundary
            db.rollback()
            raise LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE) from None

    def mark_redirect_committed(
        self,
        db: Session,
        *,
        redirect: VerifiedLineAccountLinkRedirect,
    ) -> None:
        if not isinstance(redirect, VerifiedLineAccountLinkRedirect):
            raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_REQUEST)
        try:
            _begin_product_transaction(db)
            candidate = db.scalar(
                select(LineAccountLinkSession).where(
                    LineAccountLinkSession.link_session_id
                    == redirect.link_session_id
                )
            )
            if candidate is None or candidate.handoff_digest is None:
                raise LineAccountLinkError(
                    LineAccountLinkErrorCode.INVALID_OR_REPLAYED
                )
            candidate_ids = _ContextIds(
                tenant_id=candidate.tenant_id,
                user_id=candidate.user_id,
                membership_id=candidate.membership_id,
            )
            candidate_digest = candidate.handoff_digest
            candidate_binding_id = candidate.binding_id

            _lock_handoff_digest(db, candidate_digest)
            _lock_context_advisory(
                db,
                tenant_id=candidate_ids.tenant_id,
                binding_id=candidate_binding_id,
                membership_id=candidate_ids.membership_id,
            )
            related_v2_intent = _lock_related_v2_intent(
                db,
                link_session_id=redirect.link_session_id,
            )
            if related_v2_intent is not None:
                raise LineAccountLinkError(
                    LineAccountLinkErrorCode.INVALID_OR_REPLAYED
                )
            tenant, user, membership = _lock_context(db, candidate_ids)
            binding = _lock_binding(
                db,
                tenant_id=candidate_ids.tenant_id,
                binding_id=candidate_binding_id,
            )
            link_session = _lock_link_session(
                db,
                link_session_id=redirect.link_session_id,
            )
            if binding is None or link_session is None:
                raise LineAccountLinkError(
                    LineAccountLinkErrorCode.INVALID_OR_REPLAYED
                )
            if (
                link_session.tenant_id != candidate_ids.tenant_id
                or link_session.user_id != candidate_ids.user_id
                or link_session.membership_id != candidate_ids.membership_id
                or link_session.binding_id != candidate_binding_id
                or link_session.binding_id != redirect.binding_id
                or link_session.handoff_digest != candidate_digest
                or link_session.handoff_digest != redirect.handoff_digest
                or link_session.nonce_digest != _nonce_digest(redirect.raw_nonce)
            ):
                raise LineAccountLinkError(
                    LineAccountLinkErrorCode.INVALID_OR_REPLAYED
                )
            _raise_inactive_context_if_needed(tenant, user, membership, binding)

            now = _normalize_now(self._clock)
            if (
                link_session.status == "EXPIRED"
                or link_session.expires_at <= now
                or redirect.ticket_expires_at <= now
            ):
                raise LineAccountLinkError(LineAccountLinkErrorCode.EXPIRED)
            if (
                link_session.status != "PENDING"
                or link_session.redirect_committed_at is not None
            ):
                raise LineAccountLinkError(
                    LineAccountLinkErrorCode.INVALID_OR_REPLAYED
                )

            link_session.redirect_committed_at = now
            link_session.updated_at = now
            db.commit()
        except LineAccountLinkError:
            db.rollback()
            raise
        except Exception:  # noqa: BLE001 - database/session is a persistence boundary
            db.rollback()
            raise LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE) from None

    def complete(
        self,
        db: Session,
        *,
        event: VerifiedLineAccountLinkEvent,
    ) -> LineAccountLinkCompletion:
        if not isinstance(event, VerifiedLineAccountLinkEvent):
            raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_REQUEST)
        try:
            _begin_product_transaction(db)
            candidate = db.scalar(
                select(LineAccountLinkSession).where(
                    LineAccountLinkSession.nonce_digest
                    == _nonce_digest(event.raw_nonce)
                )
            )
            if candidate is None or candidate.handoff_digest is None:
                raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_OR_REPLAYED)

            ids = _ContextIds(
                tenant_id=candidate.tenant_id,
                user_id=candidate.user_id,
                membership_id=candidate.membership_id,
            )
            candidate_binding_id = candidate.binding_id
            candidate_session_id = candidate.link_session_id
            candidate_digest = candidate.handoff_digest

            _lock_handoff_digest(db, candidate_digest)
            _lock_context_advisory(
                db,
                tenant_id=ids.tenant_id,
                binding_id=candidate_binding_id,
                membership_id=ids.membership_id,
            )
            related_v2_intent = _lock_related_v2_intent(
                db,
                link_session_id=candidate_session_id,
            )
            tenant, user, membership = _lock_context(db, ids)
            binding = _lock_binding(
                db,
                tenant_id=ids.tenant_id,
                binding_id=candidate_binding_id,
            )
            link_session = _lock_link_session(
                db,
                link_session_id=candidate_session_id,
            )
            if (
                binding is None
                or link_session is None
                or link_session.tenant_id != ids.tenant_id
                or link_session.user_id != ids.user_id
                or link_session.membership_id != ids.membership_id
                or link_session.binding_id != candidate_binding_id
                or link_session.handoff_digest != candidate_digest
                or link_session.nonce_digest != _nonce_digest(event.raw_nonce)
                or link_session.redirect_committed_at is None
                or binding.line_destination != event.destination
                or (
                    related_v2_intent is not None
                    and not _v2_intent_matches_session(
                        related_v2_intent,
                        link_session,
                    )
                )
            ):
                raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_OR_REPLAYED)

            inactive_reason = _inactive_reason(tenant, user, membership, binding)
            if inactive_reason is not None and link_session.status != "PENDING":
                raise LineAccountLinkError(LineAccountLinkErrorCode.INACTIVE_CONTEXT)

            if link_session.status == "CONSUMED":
                return self._complete_duplicate_success(
                    db,
                    link_session=link_session,
                    binding=binding,
                    event=event,
                )
            if link_session.status == "FAILED":
                provider_failure_event = db.scalar(
                    select(Event.event_id)
                    .where(
                        Event.tenant_id == link_session.tenant_id,
                        Event.event_type == "identity.link_failed",
                        Event.source == "gateway.line_account_link",
                        Event.resource_type == "line_channel_binding",
                        Event.resource_id == str(binding.binding_id),
                        Event.payload["link_session_id"].as_string()
                        == str(link_session.link_session_id),
                        Event.payload["reason"].as_string() == "PROVIDER_FAILED",
                    )
                    .limit(1)
                )
                if event.result != "failed" or provider_failure_event is None:
                    raise LineAccountLinkError(
                        LineAccountLinkErrorCode.INVALID_OR_REPLAYED
                    )
                db.rollback()
                return LineAccountLinkCompletion(
                    status=LineAccountLinkCompletionStatus.FAILED,
                    identity_link_id=None,
                    idempotent=True,
                )
            if link_session.status == "EXPIRED":
                raise LineAccountLinkError(LineAccountLinkErrorCode.EXPIRED)
            if link_session.status != "PENDING":
                raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_OR_REPLAYED)

            now = _normalize_now(self._clock)
            if link_session.expires_at <= now:
                link_session.status = "EXPIRED"
                link_session.completed_at = now
                link_session.updated_at = now
                db.commit()
                raise LineAccountLinkError(LineAccountLinkErrorCode.EXPIRED)

            if inactive_reason is not None:
                self._commit_failed(
                    db,
                    link_session=link_session,
                    binding=binding,
                    event=event,
                    reason=inactive_reason,
                    now=now,
                )
                raise LineAccountLinkError(LineAccountLinkErrorCode.INACTIVE_CONTEXT)

            if event.result == "failed":
                self._commit_failed(
                    db,
                    link_session=link_session,
                    binding=binding,
                    event=event,
                    reason="PROVIDER_FAILED",
                    now=now,
                )
                return LineAccountLinkCompletion(
                    status=LineAccountLinkCompletionStatus.FAILED,
                    identity_link_id=None,
                    idempotent=False,
                )

            issuer = canonical_line_issuer(binding.line_provider_id)
            line_user_id = event.line_user_id
            if line_user_id is None:
                raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_REQUEST)
            identity_key = f"LINE:{len(issuer)}:{issuer}:{line_user_id}"
            identity_lock_id = _advisory_lock_id("IdentitySubject", identity_key)
            db.execute(
                text("SELECT pg_advisory_xact_lock(:identity_lock_id)"),
                {"identity_lock_id": identity_lock_id},
            )
            identity_link = db.scalar(
                select(IdentityLink)
                .where(
                    IdentityLink.provider == "LINE",
                    IdentityLink.issuer == issuer,
                    IdentityLink.provider_subject == line_user_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            now = _normalize_now(self._clock)
            if link_session.expires_at <= now:
                link_session.status = "EXPIRED"
                link_session.completed_at = now
                link_session.updated_at = now
                db.commit()
                raise LineAccountLinkError(LineAccountLinkErrorCode.EXPIRED)
            completion_event: Event | None = None
            idempotent = False
            if identity_link is None:
                existing_user_line_links = list(
                    db.scalars(
                        select(IdentityLink)
                        .where(
                            IdentityLink.user_id == link_session.user_id,
                            IdentityLink.provider == "LINE",
                        )
                        .limit(2)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                )
                if existing_user_line_links:
                    self._commit_failed(
                        db,
                        link_session=link_session,
                        binding=binding,
                        event=event,
                        reason="SUBJECT_CONFLICT",
                        now=now,
                    )
                    raise LineAccountLinkError(
                        LineAccountLinkErrorCode.SUBJECT_CONFLICT
                    )
                identity_link = IdentityLink(
                    user_id=link_session.user_id,
                    provider="LINE",
                    issuer=issuer,
                    provider_subject=line_user_id,
                    provider_tenant_or_org_id=binding.line_provider_id,
                    assurance_capability="STANDARD",
                    status="ACTIVE",
                    linked_at=now,
                    revoked_at=None,
                    metadata_json={},
                )
                db.add(identity_link)
                db.flush()
                completion_event = Event(
                    event_type="identity.linked",
                    schema_version="1",
                    occurred_at=now,
                    tenant_id=link_session.tenant_id,
                    actor_type="USER",
                    actor_id=link_session.user_id,
                    source="gateway.line_account_link",
                    severity="INFO",
                    sensitivity="STANDARD",
                    trace_id=event.trace_id,
                    resource_type="identity_link",
                    resource_id=str(identity_link.identity_link_id),
                    payload={
                        "binding_id": str(binding.binding_id),
                        "membership_id": str(link_session.membership_id),
                        "result": "LINKED",
                    },
                )
            else:
                cross_user_rebind = identity_link.user_id != link_session.user_id
                if cross_user_rebind:
                    # A different user may claim the subject only after the
                    # previous owner explicitly revoked it.  Validate the
                    # historical authority before changing the stable mapping.
                    if identity_link.status != "REVOKED":
                        self._commit_failed(
                            db,
                            link_session=link_session,
                            binding=binding,
                            event=event,
                            reason="SUBJECT_CONFLICT",
                            now=now,
                        )
                        raise LineAccountLinkError(
                            LineAccountLinkErrorCode.SUBJECT_CONFLICT
                        )
                    previous_user_id = identity_link.user_id
                    try:
                        authority = _validate_line_lifecycle_authority(
                            db,
                            identity_link=identity_link,
                            tenant_id=link_session.tenant_id,
                            user_id=previous_user_id,
                            binding_id=binding.binding_id,
                        )
                    except LineAccountLinkError as exc:
                        if exc.code is not LineAccountLinkErrorCode.AUTHORITY_CONFLICT:
                            raise
                        self._commit_failed(
                            db,
                            link_session=link_session,
                            binding=binding,
                            event=event,
                            reason="SUBJECT_CONFLICT",
                            now=now,
                        )
                        raise LineAccountLinkError(
                            LineAccountLinkErrorCode.SUBJECT_CONFLICT
                        ) from None
                    if (
                        authority.state != "REVOKED"
                        or link_session.created_at <= authority.current_event.occurred_at
                    ):
                        self._commit_failed(
                            db,
                            link_session=link_session,
                            binding=binding,
                            event=event,
                            reason="SUBJECT_CONFLICT",
                            now=now,
                        )
                        raise LineAccountLinkError(
                            LineAccountLinkErrorCode.SUBJECT_CONFLICT
                        )
                    target_links = list(
                        db.scalars(
                            select(IdentityLink)
                            .where(
                                IdentityLink.user_id == link_session.user_id,
                                IdentityLink.provider == "LINE",
                                IdentityLink.identity_link_id
                                != identity_link.identity_link_id,
                            )
                            .limit(2)
                            .with_for_update()
                            .execution_options(populate_existing=True)
                        )
                    )
                    if target_links:
                        self._commit_failed(
                            db,
                            link_session=link_session,
                            binding=binding,
                            event=event,
                            reason="SUBJECT_CONFLICT",
                            now=now,
                        )
                        raise LineAccountLinkError(
                            LineAccountLinkErrorCode.SUBJECT_CONFLICT
                        )
                    previous_membership_id = authority.membership_id
                    previous_binding_id = authority.binding.binding_id
                    identity_link.user_id = link_session.user_id
                    identity_link.status = "ACTIVE"
                    identity_link.revoked_at = None
                    # The composite session FK references (user_id, link_id).
                    # Flush the ownership transfer before attaching the session.
                    db.flush()
                    completion_event = Event(
                        event_type="identity.link_rebound",
                        schema_version="2",
                        occurred_at=now,
                        tenant_id=link_session.tenant_id,
                        actor_type="USER",
                        actor_id=link_session.user_id,
                        source="gateway.line_account_link",
                        severity="INFO",
                        sensitivity="STANDARD",
                        trace_id=event.trace_id,
                        resource_type="identity_link",
                        resource_id=str(identity_link.identity_link_id),
                        payload={
                            "binding_id": str(binding.binding_id),
                            "membership_id": str(link_session.membership_id),
                            "prior_authority_event_id": str(
                                authority.current_event.event_id
                            ),
                            "prior_user_id": str(previous_user_id),
                            "prior_membership_id": str(previous_membership_id),
                            "prior_binding_id": str(previous_binding_id),
                            "result": "REBOUND",
                        },
                    )
                else:
                    try:
                        authority = _validate_line_lifecycle_authority(
                            db,
                            identity_link=identity_link,
                            tenant_id=link_session.tenant_id,
                            user_id=link_session.user_id,
                            membership_id=link_session.membership_id,
                            binding_id=binding.binding_id,
                        )
                    except LineAccountLinkError as exc:
                        if exc.code is not LineAccountLinkErrorCode.AUTHORITY_CONFLICT:
                            raise
                        self._commit_failed(
                            db,
                            link_session=link_session,
                            binding=binding,
                            event=event,
                            reason="SUBJECT_CONFLICT",
                            now=now,
                        )
                        raise LineAccountLinkError(
                            LineAccountLinkErrorCode.SUBJECT_CONFLICT
                        ) from None

                    if authority.state == "ACTIVE":
                        idempotent = True
                    else:
                        if link_session.created_at <= authority.current_event.occurred_at:
                            self._commit_failed(
                                db,
                                link_session=link_session,
                                binding=binding,
                                event=event,
                                reason="SUBJECT_CONFLICT",
                                now=now,
                            )
                            raise LineAccountLinkError(
                                LineAccountLinkErrorCode.SUBJECT_CONFLICT
                            )
                        identity_link.status = "ACTIVE"
                        identity_link.revoked_at = None
                        completion_event = Event(
                            event_type="identity.link_rebound",
                            schema_version="1",
                            occurred_at=now,
                            tenant_id=link_session.tenant_id,
                            actor_type="USER",
                            actor_id=link_session.user_id,
                            source="gateway.line_account_link",
                            severity="INFO",
                            sensitivity="STANDARD",
                            trace_id=event.trace_id,
                            resource_type="identity_link",
                            resource_id=str(identity_link.identity_link_id),
                            payload={
                                "binding_id": str(binding.binding_id),
                                "membership_id": str(link_session.membership_id),
                                "prior_authority_event_id": str(
                                    authority.current_event.event_id
                                ),
                                "result": "REBOUND",
                            },
                        )

            link_session.status = "CONSUMED"
            link_session.completed_at = now
            link_session.identity_link_id = identity_link.identity_link_id
            link_session.updated_at = now
            if completion_event is not None:
                db.add(completion_event)
            linked_account_display_name = (
                str(user.primary_display_name) if not idempotent else None
            )
            db.commit()
            return LineAccountLinkCompletion(
                status=LineAccountLinkCompletionStatus.LINKED,
                identity_link_id=identity_link.identity_link_id,
                idempotent=idempotent,
                linked_account_display_name=linked_account_display_name,
            )
        except LineAccountLinkError:
            db.rollback()
            raise
        except Exception:  # noqa: BLE001 - database/session is a persistence boundary
            db.rollback()
            raise LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE) from None

    @staticmethod
    def _commit_failed(
        db: Session,
        *,
        link_session: LineAccountLinkSession,
        binding: LineChannelBinding,
        event: VerifiedLineAccountLinkEvent,
        reason: str,
        now: datetime,
    ) -> None:
        link_session.status = "FAILED"
        link_session.completed_at = now
        link_session.identity_link_id = None
        link_session.updated_at = now
        db.add(
            _failure_event(
                link_session,
                binding,
                event,
                reason=reason,
                occurred_at=now,
            )
        )
        db.commit()

    @staticmethod
    def _complete_duplicate_success(
        db: Session,
        *,
        link_session: LineAccountLinkSession,
        binding: LineChannelBinding,
        event: VerifiedLineAccountLinkEvent,
    ) -> LineAccountLinkCompletion:
        if event.result != "ok" or event.line_user_id is None:
            raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_OR_REPLAYED)
        identity_link = db.get(IdentityLink, link_session.identity_link_id)
        expected_issuer = canonical_line_issuer(binding.line_provider_id)
        if (
            identity_link is None
            or identity_link.identity_link_id != link_session.identity_link_id
            or identity_link.user_id != link_session.user_id
            or identity_link.provider != "LINE"
            or identity_link.issuer != expected_issuer
            or identity_link.provider_subject != event.line_user_id
            or identity_link.status != "ACTIVE"
        ):
            raise LineAccountLinkError(LineAccountLinkErrorCode.INVALID_OR_REPLAYED)
        result = LineAccountLinkCompletion(
            status=LineAccountLinkCompletionStatus.LINKED,
            identity_link_id=identity_link.identity_link_id,
            idempotent=True,
        )
        db.rollback()
        return result
