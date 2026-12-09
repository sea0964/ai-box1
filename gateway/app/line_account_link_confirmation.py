from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Protocol
from uuid import UUID

from app.line_account_link_handoff import (
    BrowserHandoffPayload,
    BrowserHandoffV2Payload,
    DirectHandoffV3Payload,
    HandoffExpiredTokenError,
    HandoffV2ExpiredTokenError,
    HandoffPayload,
    HandoffV2Payload,
    RedirectTicketPayload,
    RedirectTicketV2Payload,
    SealedEnvelope,
    V2SealedEnvelope,
    build_line_account_link_location,
)
from app.line_account_link_intent_service import (
    DirectCompletionResult,
    LineAccountLinkIntentSnapshot,
    ProviderSessionCommitDisposition,
    V2RedirectCommitDisposition,
    V2RedirectCommitResult,
    VerifiedV2RedirectEvidence,
)
from app.line_account_link_service import (
    LineAccountLinkChallenge,
    VerifiedLineAccountLinkHandoff,
    VerifiedLineAccountLinkRedirect,
)


_FLOW_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{22}\Z", re.ASCII)


class _HandoffCodec(Protocol):
    def open_direct_v3(self, token: str) -> DirectHandoffV3Payload: ...

    def open_handoff(self, token: str) -> HandoffPayload: ...

    def seal_browser(self, payload: BrowserHandoffPayload) -> SealedEnvelope: ...

    def open_browser(self, token: str) -> BrowserHandoffPayload: ...

    def seal_redirect(self, payload: RedirectTicketPayload) -> SealedEnvelope: ...

    def open_redirect(self, token: str) -> RedirectTicketPayload: ...

    def open_handoff_v2(self, token: str) -> HandoffV2Payload: ...

    def seal_browser_v2(self, payload: BrowserHandoffV2Payload) -> V2SealedEnvelope: ...

    def open_browser_v2(self, token: str) -> BrowserHandoffV2Payload: ...

    def seal_redirect_v2(self, payload: RedirectTicketV2Payload) -> V2SealedEnvelope: ...

    def open_redirect_v2(self, token: str) -> RedirectTicketV2Payload: ...

    def subject_commitment_v2(self, **kwargs: str) -> str: ...


class LineAccountLinkConfirmationInvalidState(ValueError):
    def __init__(self) -> None:
        super().__init__("LINE 帳號連結狀態無效，請回到 LINE 重新開始。")


class LineAccountLinkConfirmationRestartRequired(RuntimeError):
    def __init__(self) -> None:
        super().__init__("LINE 帳號連結狀態已變更，請回到 LINE 重新開始。")


class LineAccountLinkConfirmationTerminalState(RuntimeError):
    def __init__(self) -> None:
        super().__init__("LINE 帳號連結狀態已失效，請回到 LINE 重新開始。")


@dataclass(frozen=True)
class LineAccountLinkBootstrapResult:
    flow_id: str
    browser_envelope: SealedEnvelope = field(repr=False)


@dataclass(frozen=True)
class LineAccountLinkInspectResult:
    status: str
    expires_at: datetime


@dataclass(frozen=True)
class LineAccountLinkConfirmResult:
    flow_id: str
    redirect_envelope: SealedEnvelope = field(repr=False)


@dataclass(frozen=True)
class LineAccountLinkRedirectResult:
    location: str = field(repr=False)


@dataclass(frozen=True)
class LineAccountLinkV2BootstrapResult:
    flow_id: str
    browser_envelope: V2SealedEnvelope = field(repr=False)


@dataclass(frozen=True)
class LineAccountLinkV3BootstrapResult:
    flow_id: str
    browser_envelope: V2SealedEnvelope = field(repr=False)


@dataclass(frozen=True)
class LineAccountLinkV2InspectResult:
    status: str
    deadline_kind: str
    expires_at: datetime | None
    can_confirm: bool
    can_cancel: bool
    can_redirect: bool
    browser_envelope: V2SealedEnvelope | None = field(default=None, repr=False)


@dataclass(frozen=True)
class LineAccountLinkV2InspectCallbackResult:
    snapshot: LineAccountLinkIntentSnapshot
    authenticated_user_id: UUID
    authenticated_membership_id: UUID


@dataclass(frozen=True)
class LineAccountLinkV2ConfirmCallbackResult:
    disposition: ProviderSessionCommitDisposition
    snapshot: LineAccountLinkIntentSnapshot
    link_token: str | None = field(default=None, repr=False)
    raw_nonce: str | None = field(default=None, repr=False)
    provider_response_received_at: datetime | None = None

    def __post_init__(self) -> None:
        winner = self.disposition is ProviderSessionCommitDisposition.COMMITTED_NOW
        raw_values = (
            self.link_token,
            self.raw_nonce,
            self.provider_response_received_at,
        )
        if (winner and not all(value is not None for value in raw_values)) or (
            not winner and any(value is not None for value in raw_values)
        ):
            raise ValueError("V2 provider result shape is invalid")


@dataclass(frozen=True)
class LineAccountLinkV2ConfirmResult:
    flow_id: str
    browser_envelope: V2SealedEnvelope = field(repr=False)
    redirect_envelope: V2SealedEnvelope = field(repr=False)


def _utc_second(epoch: int) -> datetime:
    try:
        return datetime.fromtimestamp(epoch, tz=timezone.utc)
    except (OverflowError, OSError, TypeError, ValueError):
        raise LineAccountLinkConfirmationInvalidState() from None


def _utc_microsecond(value: object) -> datetime:
    if not isinstance(value, str) or len(value) != 27:
        raise LineAccountLinkConfirmationInvalidState()
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
            tzinfo=timezone.utc
        )
    except (TypeError, ValueError):
        raise LineAccountLinkConfirmationInvalidState() from None
    if parsed.strftime("%Y-%m-%dT%H:%M:%S.%fZ") != value:
        raise LineAccountLinkConfirmationInvalidState()
    return parsed


def _format_utc_microsecond(value: datetime) -> str:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() != timedelta(0)
    ):
        raise LineAccountLinkConfirmationInvalidState()
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _uuid_value(value: object) -> UUID:
    try:
        result = UUID(value) if isinstance(value, str) else None
    except (AttributeError, TypeError, ValueError):
        result = None
    if result is None or str(result) != value:
        raise LineAccountLinkConfirmationInvalidState()
    return result


def _v2_evidence(payload: RedirectTicketV2Payload) -> VerifiedV2RedirectEvidence:
    return VerifiedV2RedirectEvidence(
        tenant_id=_uuid_value(payload.tenant_id),
        binding_id=_uuid_value(payload.binding_id),
        intent_id=_uuid_value(payload.intent_id),
        recovery_generation=payload.recovery_generation,
        issuer=payload.issuer,
        target_user_id=_uuid_value(payload.target_user_id),
        target_membership_id=_uuid_value(payload.target_membership_id),
        attempt_id=_uuid_value(payload.attempt_id),
        link_session_id=_uuid_value(payload.link_session_id),
        handoff_digest=payload.handoff_digest,
        subject_commitment=payload.subject_commitment,
        flow_id=payload.flow_id,
        nonce_digest=hashlib.sha256(payload.nonce.encode("ascii")).hexdigest(),
        created_at=_utc_microsecond(payload.created_at),
        reservation_at=_utc_microsecond(payload.reservation_at),
        provider_request_started_at=_utc_microsecond(
            payload.provider_request_started_at
        ),
        provider_response_received_at=_utc_microsecond(
            payload.provider_response_received_at
        ),
        provider_admission_deadline=_utc_microsecond(
            payload.provider_admission_deadline
        ),
        session_expires_at=_utc_microsecond(payload.session_expires_at),
        issued_at=_utc_microsecond(payload.issued_at),
        expires_at=_utc_microsecond(payload.expires_at),
    )


def _same_v2_scope(
    browser: BrowserHandoffV2Payload,
    evidence: VerifiedV2RedirectEvidence,
) -> bool:
    return (
        evidence.tenant_id == _uuid_value(browser.tenant_id)
        and evidence.binding_id == _uuid_value(browser.binding_id)
        and evidence.intent_id == _uuid_value(browser.intent_id)
        and evidence.recovery_generation == browser.recovery_generation
        and evidence.issuer == browser.issuer
        and evidence.flow_id == browser.flow_id
        and evidence.handoff_digest
        == hashlib.sha256(browser.handoff_id.encode("ascii")).hexdigest()
        and (
            browser.target_user_id is None
            or evidence.target_user_id == _uuid_value(browser.target_user_id)
        )
        and (
            browser.target_membership_id is None
            or evidence.target_membership_id
            == _uuid_value(browser.target_membership_id)
        )
    )


def _snapshot_matches_v2_browser(
    snapshot: LineAccountLinkIntentSnapshot,
    browser: BrowserHandoffV2Payload,
) -> bool:
    return (
        snapshot.tenant_id == _uuid_value(browser.tenant_id)
        and snapshot.binding_id == _uuid_value(browser.binding_id)
        and snapshot.intent_id == _uuid_value(browser.intent_id)
        and snapshot.recovery_generation == browser.recovery_generation
        and snapshot.protocol_version == "LINE_ACCOUNT_LINK_V2"
        and snapshot.created_at == _utc_microsecond(browser.created_at)
        and snapshot.ready_at == _utc_microsecond(browser.ready_at)
        and snapshot.human_expires_at == _utc_microsecond(browser.human_expires_at)
        and snapshot.absolute_not_after == _utc_microsecond(browser.expires_at)
    )


def _project_v2(snapshot: LineAccountLinkIntentSnapshot, *, has_ticket: bool) -> LineAccountLinkV2InspectResult:
    state = snapshot.state
    if state == "PENDING_HUMAN":
        values = (
            ("READY", "HUMAN", snapshot.human_expires_at, True, True, False)
            if snapshot.human_expires_at is not None
            else ("UNAVAILABLE", "NONE", None, False, False, False)
        )
    elif state == "ISSUANCE_RESERVED":
        values = ("ISSUING", "RESULT_ACCESS", snapshot.absolute_not_after, False, False, False)
    elif state == "SESSION_COMMITTED":
        if (
            snapshot.completion_status != "PENDING"
            or snapshot.provider_completion_accept_until is None
        ):
            values = ("UNAVAILABLE", "NONE", None, False, False, False)
        elif snapshot.redirect_committed_at is not None:
            values = ("WAITING_LINE", "PROVIDER_COMPLETION", snapshot.provider_completion_accept_until, False, False, False)
        elif has_ticket and snapshot.redirect_eligible:
            values = ("WAITING_LINE", "PROVIDER_COMPLETION", snapshot.provider_completion_accept_until, False, False, True)
        else:
            values = ("UNKNOWN", "RESULT_ACCESS", snapshot.absolute_not_after, False, False, False)
    elif state == "CONSUMED":
        values = ("COMPLETED", "RESULT_ACCESS", snapshot.absolute_not_after, False, False, False)
    elif state == "CANCELLED":
        values = ("CANCELLED", "RESULT_ACCESS", snapshot.absolute_not_after, False, False, False)
    elif state == "EXPIRED":
        if (
            snapshot.reason_code == "COMPLETION_SESSION_EXPIRED"
            and snapshot.completion_status == "EXPIRED"
            and snapshot.provider_completion_accept_until is not None
        ):
            values = ("EXPIRED", "PROVIDER_COMPLETION", snapshot.provider_completion_accept_until, False, False, False)
        elif (
            snapshot.reason_code == "HUMAN_WINDOW_EXPIRED"
            and snapshot.human_expires_at is not None
        ):
            values = ("EXPIRED", "HUMAN", snapshot.human_expires_at, False, False, False)
        else:
            values = ("UNAVAILABLE", "NONE", None, False, False, False)
    elif state == "FAILED":
        if (
                snapshot.reason_code == "COMPLETION_SESSION_FAILED"
                and snapshot.completion_status == "FAILED"
                and snapshot.provider_rejection_proven
        ):
            values = ("PROVIDER_REJECTED", "RESULT_ACCESS", snapshot.absolute_not_after, False, False, False)
        elif (
            snapshot.reason_code == "COMPLETION_SESSION_FAILED"
            and snapshot.completion_status == "FAILED"
            and snapshot.failure_reason_proven
        ):
            values = ("UNAVAILABLE", "RESULT_ACCESS", snapshot.absolute_not_after, False, False, False)
        else:
            values = ("UNAVAILABLE", "NONE", None, False, False, False)
    elif state == "UNKNOWN":
        values = ("UNKNOWN", "RESULT_ACCESS", snapshot.absolute_not_after, False, False, False)
    else:
        values = ("UNAVAILABLE", "NONE", None, False, False, False)
    return LineAccountLinkV2InspectResult(*values)


def _require_flow_id(value: object) -> str:
    if not isinstance(value, str) or _FLOW_ID_PATTERN.fullmatch(value) is None:
        raise LineAccountLinkConfirmationInvalidState()
    return value


def _require_matching_flow(expected: str, supplied: object) -> str:
    normalized = _require_flow_id(supplied)
    if normalized != expected:
        raise LineAccountLinkConfirmationInvalidState()
    return normalized


class LineAccountLinkConfirmationService:
    """Pure ordering boundary between browser envelopes and Product transactions.

    Database/session ownership lives in the supplied callbacks. This service keeps
    crypto outside those callbacks and deliberately seals a redirect ticket only
    after ``start`` has returned from its committed Product transaction.
    """

    def __init__(
        self,
        *,
        codec: _HandoffCodec,
        clock: Callable[[], datetime],
        flow_id_source: Callable[[], str],
    ) -> None:
        self._codec = codec
        self._clock = clock
        self._flow_id_source = flow_id_source

    def bootstrap(
        self,
        capsule: str,
        *,
        activate_v2: Callable[[HandoffV2Payload], LineAccountLinkIntentSnapshot] | None = None,
        activate_direct: Callable[[DirectHandoffV3Payload], LineAccountLinkIntentSnapshot] | None = None,
    ) -> LineAccountLinkBootstrapResult | LineAccountLinkV2BootstrapResult | LineAccountLinkV3BootstrapResult:
        if capsule.startswith("lald3."):
            if activate_direct is None:
                raise LineAccountLinkConfirmationInvalidState()
            payload = self._codec.open_direct_v3(capsule)
            snapshot = activate_direct(payload)
            if (
                snapshot.tenant_id != _uuid_value(payload.tenant_id)
                or snapshot.binding_id != _uuid_value(payload.binding_id)
                or snapshot.intent_id != _uuid_value(payload.intent_id)
                or snapshot.recovery_generation != payload.recovery_generation
                or snapshot.protocol_version != "LINE_DIRECT_LINK_V3"
                or snapshot.state != "PENDING_DIRECT"
                or snapshot.ready_at is None
                or snapshot.human_expires_at is None
                or snapshot.target_user_id is not None
                or snapshot.target_membership_id is not None
            ):
                raise LineAccountLinkConfirmationInvalidState()
            now = self._clock()
            _format_utc_microsecond(now)
            _format_utc_microsecond(snapshot.ready_at)
            _format_utc_microsecond(snapshot.human_expires_at)
            _format_utc_microsecond(snapshot.absolute_not_after)
            expiry = min(
                _utc_microsecond(payload.expires_at),
                snapshot.human_expires_at,
                snapshot.absolute_not_after,
            )
            if snapshot.ready_at > now or expiry <= now:
                raise LineAccountLinkConfirmationInvalidState()
            return LineAccountLinkV3BootstrapResult(
                flow_id=_require_flow_id(self._flow_id_source()),
                browser_envelope=V2SealedEnvelope(
                    token=capsule, expires_at=_format_utc_microsecond(expiry)
                ),
            )
        if capsule.startswith("lalh2."):
            if activate_v2 is None:
                raise LineAccountLinkConfirmationInvalidState()
            payload = self._codec.open_handoff_v2(capsule)
            snapshot = activate_v2(payload)
            if (
                snapshot.tenant_id != _uuid_value(payload.tenant_id)
                or snapshot.binding_id != _uuid_value(payload.binding_id)
                or snapshot.intent_id != _uuid_value(payload.intent_id)
                or snapshot.recovery_generation != payload.recovery_generation
                or snapshot.state != "PENDING_HUMAN"
                or snapshot.ready_at is None
                or snapshot.human_expires_at is None
            ):
                raise LineAccountLinkConfirmationInvalidState()
            flow_id = _require_flow_id(self._flow_id_source())
            browser = BrowserHandoffV2Payload(
                tenant_id=payload.tenant_id, binding_id=payload.binding_id,
                intent_id=payload.intent_id,
                recovery_generation=payload.recovery_generation,
                issuer=payload.issuer, handoff_id=payload.handoff_id,
                line_user_id=payload.line_user_id, flow_id=flow_id,
                target_user_id=None, target_membership_id=None,
                created_at=_format_utc_microsecond(snapshot.created_at),
                ready_at=_format_utc_microsecond(snapshot.ready_at),
                human_expires_at=_format_utc_microsecond(snapshot.human_expires_at),
                issued_at=_format_utc_microsecond(snapshot.ready_at),
                expires_at=_format_utc_microsecond(snapshot.absolute_not_after),
            )
            return LineAccountLinkV2BootstrapResult(
                flow_id=flow_id,
                browser_envelope=self._codec.seal_browser_v2(browser),
            )
        payload = self._codec.open_handoff(capsule)
        flow_id = _require_flow_id(self._flow_id_source())
        browser = BrowserHandoffPayload(
            handoff_id=payload.handoff_id,
            flow_id=flow_id,
            binding_id=payload.binding_id,
            audience=payload.audience,
            link_token=payload.link_token,
            provider_deadline=payload.provider_deadline,
            issued_at=payload.issued_at,
            expires_at=payload.expires_at,
        )
        envelope = self._codec.seal_browser(browser)
        return LineAccountLinkBootstrapResult(
            flow_id=flow_id,
            browser_envelope=envelope,
        )

    def inspect(
        self,
        browser_token: str,
        *,
        flow_id: str,
        validate_binding: Callable[[UUID], None],
        inspect_v2: Callable[[BrowserHandoffV2Payload, VerifiedV2RedirectEvidence | None], LineAccountLinkV2InspectCallbackResult] | None = None,
        redirect_token: str | None = None,
    ) -> LineAccountLinkInspectResult | LineAccountLinkV2InspectResult:
        if browser_token.startswith("lalb2."):
            if inspect_v2 is None:
                raise LineAccountLinkConfirmationInvalidState()
            payload = self._codec.open_browser_v2(browser_token)
            _require_matching_flow(payload.flow_id, flow_id)
            evidence = None
            if redirect_token is not None:
                if not redirect_token.startswith("lalr2."):
                    raise LineAccountLinkConfirmationInvalidState()
                try:
                    redirect = self._codec.open_redirect_v2(redirect_token)
                except HandoffV2ExpiredTokenError as exc:
                    if exc.flow_id is not None:
                        _require_matching_flow(exc.flow_id, flow_id)
                else:
                    evidence = _v2_evidence(redirect)
                    if not _same_v2_scope(payload, evidence):
                        raise LineAccountLinkConfirmationInvalidState()
            callback_result = inspect_v2(payload, evidence)
            if not isinstance(callback_result, LineAccountLinkV2InspectCallbackResult):
                raise LineAccountLinkConfirmationInvalidState()
            snapshot = callback_result.snapshot
            if not _snapshot_matches_v2_browser(snapshot, payload):
                raise LineAccountLinkConfirmationInvalidState()
            target_user_id = callback_result.authenticated_user_id
            target_membership_id = callback_result.authenticated_membership_id
            if not isinstance(target_user_id, UUID) or not isinstance(
                target_membership_id, UUID
            ):
                raise LineAccountLinkConfirmationInvalidState()
            browser_envelope = None
            browser_has_target = payload.target_user_id is not None
            if browser_has_target != (payload.target_membership_id is not None):
                raise LineAccountLinkConfirmationInvalidState()
            if browser_has_target:
                if (
                    _uuid_value(payload.target_user_id) != target_user_id
                    or _uuid_value(payload.target_membership_id)
                    != target_membership_id
                ):
                    raise LineAccountLinkConfirmationInvalidState()
            else:
                issued_at = _format_utc_microsecond(self._clock())
                targeted = BrowserHandoffV2Payload(
                    tenant_id=payload.tenant_id,
                    binding_id=payload.binding_id,
                    intent_id=payload.intent_id,
                    recovery_generation=payload.recovery_generation,
                    issuer=payload.issuer,
                    handoff_id=payload.handoff_id,
                    line_user_id=payload.line_user_id,
                    flow_id=payload.flow_id,
                    target_user_id=str(target_user_id),
                    target_membership_id=str(target_membership_id),
                    created_at=payload.created_at,
                    ready_at=payload.ready_at,
                    human_expires_at=payload.human_expires_at,
                    issued_at=issued_at,
                    expires_at=payload.expires_at,
                )
                browser_envelope = self._codec.seal_browser_v2(targeted)
            projected = _project_v2(snapshot, has_ticket=evidence is not None)
            return LineAccountLinkV2InspectResult(
                status=projected.status,
                deadline_kind=projected.deadline_kind,
                expires_at=projected.expires_at,
                can_confirm=projected.can_confirm,
                can_cancel=projected.can_cancel,
                can_redirect=projected.can_redirect,
                browser_envelope=browser_envelope,
            )
        payload = self._codec.open_browser(browser_token)
        _require_matching_flow(payload.flow_id, flow_id)
        try:
            binding_id = UUID(payload.binding_id)
        except (AttributeError, TypeError, ValueError):
            raise LineAccountLinkConfirmationInvalidState() from None
        validate_binding(binding_id)
        return LineAccountLinkInspectResult(
            status="READY",
            expires_at=_utc_second(payload.expires_at),
        )

    def cancel(
        self,
        browser_token: str,
        *,
        flow_id: str,
        cancel_v2: Callable[[BrowserHandoffV2Payload], LineAccountLinkIntentSnapshot] | None = None,
    ) -> LineAccountLinkIntentSnapshot | None:
        if browser_token.startswith("lalb2."):
            if cancel_v2 is None:
                raise LineAccountLinkConfirmationInvalidState()
            payload = self._codec.open_browser_v2(browser_token)
            _require_matching_flow(payload.flow_id, flow_id)
            snapshot = cancel_v2(payload)
            if not _snapshot_matches_v2_browser(snapshot, payload):
                raise LineAccountLinkConfirmationInvalidState()
            return snapshot
        payload = self._codec.open_browser(browser_token)
        _require_matching_flow(payload.flow_id, flow_id)
        return None

    def confirm_direct(
        self,
        browser_token: str,
        *,
        flow_id: str,
        complete_direct: Callable[[DirectHandoffV3Payload], DirectCompletionResult],
    ) -> DirectCompletionResult:
        _require_flow_id(flow_id)
        if not browser_token.startswith("lald3."):
            raise LineAccountLinkConfirmationInvalidState()
        return complete_direct(self._codec.open_direct_v3(browser_token))

    def confirm(
        self,
        browser_token: str,
        *,
        flow_id: str,
        start: Callable[[VerifiedLineAccountLinkHandoff], LineAccountLinkChallenge],
        confirm_once_v2: Callable[[BrowserHandoffV2Payload, str], LineAccountLinkV2ConfirmCallbackResult] | None = None,
    ) -> LineAccountLinkConfirmResult | LineAccountLinkV2ConfirmResult:
        if browser_token.startswith("lalb2."):
            if confirm_once_v2 is None:
                raise LineAccountLinkConfirmationInvalidState()
            browser = self._codec.open_browser_v2(browser_token)
            _require_matching_flow(browser.flow_id, flow_id)
            if (
                browser.target_user_id is None
                or browser.target_membership_id is None
            ):
                raise LineAccountLinkConfirmationInvalidState()
            flow_digest = hashlib.sha256(browser.flow_id.encode("ascii")).hexdigest()
            committed = confirm_once_v2(browser, flow_digest)
            if committed.disposition is not ProviderSessionCommitDisposition.COMMITTED_NOW:
                raise LineAccountLinkConfirmationRestartRequired()
            snapshot = committed.snapshot
            if (
                not _snapshot_matches_v2_browser(snapshot, browser)
                or snapshot.state != "SESSION_COMMITTED"
                or snapshot.target_user_id is None
                or snapshot.target_membership_id is None
                or snapshot.attempt_id is None
                or snapshot.link_session_id is None
                or snapshot.reservation_at is None
                or snapshot.provider_call_started_at is None
                or snapshot.provider_result_accepted_at is None
                or snapshot.provider_completion_accept_until is None
                or committed.provider_response_received_at is None
                or committed.link_token is None
                or committed.raw_nonce is None
            ):
                raise LineAccountLinkConfirmationRestartRequired()
            try:
                issued_at = self._clock()
                issued = _format_utc_microsecond(issued_at)
                admission = snapshot.provider_redirect_admission_deadline
                if admission is None:
                    raise ValueError
                expires_at = min(
                    issued_at + timedelta(seconds=60),
                    admission,
                    snapshot.provider_completion_accept_until - timedelta(seconds=60),
                    snapshot.absolute_not_after,
                )
                if expires_at - issued_at < timedelta(seconds=15):
                    raise ValueError
                digest = hashlib.sha256(browser.handoff_id.encode("ascii")).hexdigest()
                commitment = self._codec.subject_commitment_v2(
                    tenant_id=browser.tenant_id,
                    binding_id=browser.binding_id,
                    issuer=browser.issuer,
                    line_user_id=browser.line_user_id,
                )
                redirect = RedirectTicketV2Payload(
                    tenant_id=browser.tenant_id, binding_id=browser.binding_id,
                    intent_id=browser.intent_id,
                    recovery_generation=browser.recovery_generation,
                    issuer=browser.issuer,
                    target_user_id=str(snapshot.target_user_id),
                    target_membership_id=str(snapshot.target_membership_id),
                    attempt_id=str(snapshot.attempt_id),
                    link_session_id=str(snapshot.link_session_id),
                    handoff_digest=digest, subject_commitment=commitment,
                    flow_id=browser.flow_id, link_token=committed.link_token,
                    nonce=committed.raw_nonce, created_at=browser.created_at,
                    reservation_at=_format_utc_microsecond(snapshot.reservation_at),
                    provider_request_started_at=_format_utc_microsecond(snapshot.provider_call_started_at),
                    provider_response_received_at=_format_utc_microsecond(committed.provider_response_received_at),
                    provider_admission_deadline=_format_utc_microsecond(admission),
                    session_expires_at=_format_utc_microsecond(snapshot.provider_completion_accept_until),
                    issued_at=issued, expires_at=_format_utc_microsecond(expires_at),
                )
                targeted = BrowserHandoffV2Payload(
                    tenant_id=browser.tenant_id, binding_id=browser.binding_id,
                    intent_id=browser.intent_id,
                    recovery_generation=browser.recovery_generation,
                    issuer=browser.issuer, handoff_id=browser.handoff_id,
                    line_user_id=browser.line_user_id, flow_id=browser.flow_id,
                    target_user_id=str(snapshot.target_user_id),
                    target_membership_id=str(snapshot.target_membership_id),
                    created_at=browser.created_at, ready_at=browser.ready_at,
                    human_expires_at=browser.human_expires_at,
                    issued_at=issued, expires_at=browser.expires_at,
                )
                return LineAccountLinkV2ConfirmResult(
                    flow_id=browser.flow_id,
                    browser_envelope=self._codec.seal_browser_v2(targeted),
                    redirect_envelope=self._codec.seal_redirect_v2(redirect),
                )
            except Exception:
                raise LineAccountLinkConfirmationRestartRequired() from None
        payload = self._codec.open_browser(browser_token)
        _require_matching_flow(payload.flow_id, flow_id)
        try:
            binding_id = UUID(payload.binding_id)
        except (AttributeError, TypeError, ValueError):
            raise LineAccountLinkConfirmationInvalidState() from None
        digest = hashlib.sha256(payload.handoff_id.encode("ascii")).hexdigest()
        verified = VerifiedLineAccountLinkHandoff(
            binding_id=binding_id,
            handoff_digest=digest,
            capsule_expires_at=_utc_second(payload.expires_at),
            provider_deadline=_utc_second(payload.provider_deadline),
        )

        # Returning from this callback is the explicit Product commit boundary.
        challenge = start(verified)
        try:
            now = self._clock()
            if (
                not isinstance(now, datetime)
                or now.tzinfo is None
                or now.utcoffset() != timedelta(0)
            ):
                raise ValueError("clock must return an aware UTC datetime")
            issued_at = int(now.timestamp())
            expires_at = min(
                issued_at + 60,
                payload.provider_deadline - 30,
                int(challenge.expires_at.timestamp()) - 60,
            )
            if expires_at - issued_at < 15:
                raise ValueError("insufficient redirect lifetime")
            ticket = RedirectTicketPayload(
                link_session_id=str(challenge.link_session_id),
                binding_id=str(challenge.binding_id),
                audience=payload.audience,
                handoff_digest=digest,
                flow_id=payload.flow_id,
                link_token=payload.link_token,
                nonce=challenge.raw_nonce,
                issued_at=issued_at,
                expires_at=expires_at,
            )
            envelope = self._codec.seal_redirect(ticket)
            return LineAccountLinkConfirmResult(
                flow_id=payload.flow_id,
                redirect_envelope=envelope,
            )
        except Exception:
            # Product may already be committed and the raw nonce is intentionally
            # unrecoverable. Never misclassify this window as a retryable 503.
            raise LineAccountLinkConfirmationRestartRequired() from None

    def redirect(
        self,
        redirect_token: str,
        *,
        flow_id: str,
        mark_redirect_committed: Callable[[VerifiedLineAccountLinkRedirect], None],
        commit_redirect_v2: Callable[[VerifiedV2RedirectEvidence], V2RedirectCommitResult] | None = None,
    ) -> LineAccountLinkRedirectResult:
        if redirect_token.startswith("lalr2."):
            if commit_redirect_v2 is None:
                raise LineAccountLinkConfirmationInvalidState()
            try:
                payload_v2 = self._codec.open_redirect_v2(redirect_token)
            except HandoffV2ExpiredTokenError as exc:
                if exc.flow_id is not None:
                    _require_matching_flow(exc.flow_id, flow_id)
                raise LineAccountLinkConfirmationTerminalState() from None
            _require_matching_flow(payload_v2.flow_id, flow_id)
            evidence = _v2_evidence(payload_v2)
            location = build_line_account_link_location(
                payload_v2.link_token, payload_v2.nonce
            )
            committed = commit_redirect_v2(evidence)
            if committed.disposition is not V2RedirectCommitDisposition.COMMITTED_NOW:
                raise LineAccountLinkConfirmationTerminalState()
            return LineAccountLinkRedirectResult(
                location=location
            )
        try:
            payload = self._codec.open_redirect(redirect_token)
        except HandoffExpiredTokenError as exc:
            _require_matching_flow(exc.flow_id, flow_id)
            raise LineAccountLinkConfirmationTerminalState() from None
        _require_matching_flow(payload.flow_id, flow_id)
        try:
            link_session_id = UUID(payload.link_session_id)
            binding_id = UUID(payload.binding_id)
        except (AttributeError, TypeError, ValueError):
            raise LineAccountLinkConfirmationInvalidState() from None
        location = build_line_account_link_location(payload.link_token, payload.nonce)
        verified = VerifiedLineAccountLinkRedirect(
            link_session_id=link_session_id,
            binding_id=binding_id,
            handoff_digest=payload.handoff_digest,
            raw_nonce=payload.nonce,
            ticket_expires_at=_utc_second(payload.expires_at),
            official_location=location,
        )
        mark_redirect_committed(verified)
        return LineAccountLinkRedirectResult(location=location)
