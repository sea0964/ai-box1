from __future__ import annotations

import math
import hashlib
import logging
import secrets
import uuid
from dataclasses import dataclass
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.auth import ExternalIdentity
from app.config import Settings
from app.context_services import AIBoxIdentityContext, IdentityContextService
from app.db import get_line_account_link_session_factory
from app.line_account_link_auth import (
    LineAccountLinkAuthError,
    LineAccountLinkAuthErrorCode,
    LineAccountLinkJwksCache,
    build_line_account_link_jwks_cache,
    decode_handoff_external_identity,
    parse_handoff_authorization_headers,
)
from app.line_account_link_confirmation import (
    LineAccountLinkConfirmationService,
    LineAccountLinkV2ConfirmCallbackResult,
    LineAccountLinkV2InspectCallbackResult,
)
from app.line_account_link_initiation import LineAccountLinkInitiationService
from app.line_account_link_intent_service import (
    LineAccountLinkIntentError,
    LineAccountLinkIntentErrorCode,
    LineAccountLinkIntentService,
    ProviderCallDisposition,
    ProviderSessionCommitDisposition,
    RequestLocalLineSubject,
    VerifiedV2RedirectEvidence,
)
from app.line_account_link_gateway import LineAccountLinkGatewayHandler
from app.line_account_link_handoff import (
    HandoffKeyPolicy,
    HandoffKeyUnavailableError,
    LineAccountLinkHandoffCodec,
)
from app.line_account_link_service import (
    LineAccountLinkError,
    LineAccountLinkErrorCode,
    LineAccountLinkService,
    VerifiedLineAccountLinkHandoff,
    VerifiedLineAccountLinkRedirect,
)
from app.models import LineAccountLinkSession, LineChannelBinding
from app.line_messaging_adapter import (
    LineMessagingAdapter,
    LineProviderOutcome,
)
from app.secret_store import (
    EnvironmentMasterKeyProvider,
    LocalEncryptedSecretStore,
    MasterKeyProvider,
)


_DEDICATED_MODES = {"CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"}
logger = logging.getLogger(__name__)


@dataclass
class BackwardClockGuard:
    last_seen_epoch: int | None = None
    unsafe_latched: bool = False

    def observe(self, epoch: int) -> bool:
        if self.unsafe_latched:
            return False
        if self.last_seen_epoch is not None and epoch < self.last_seen_epoch:
            self.unsafe_latched = True
            return False
        self.last_seen_epoch = epoch
        return True


class _JwksCache(Protocol):
    async def resolve_signing_key(self, requested_kid: str): ...

    async def aclose(self) -> None: ...


class _UnavailableConfirmation:
    def _raise(self):
        raise HandoffKeyUnavailableError("LINE handoff key cache is unavailable")

    def bootstrap(self, capsule: str):
        self._raise()

    def inspect(self, browser_token: str, *, flow_id: str, validate_binding):
        self._raise()

    def cancel(self, browser_token: str, *, flow_id: str) -> None:
        self._raise()

    def confirm(self, browser_token: str, *, flow_id: str, start):
        self._raise()

    def redirect(
        self,
        redirect_token: str,
        *,
        flow_id: str,
        mark_redirect_committed,
    ):
        self._raise()


def _epoch(clock: Callable[[], datetime]) -> int:
    value = clock()
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise HandoffKeyUnavailableError("LINE handoff clock is unavailable")
    return math.floor(value.astimezone(timezone.utc).timestamp())


def line_account_link_capability_state(
    settings: Settings | Any,
    *,
    key_cache_available: bool,
    now_epoch: int,
) -> tuple[int, str]:
    if settings.deployment_mode not in _DEDICATED_MODES:
        return 503, "KEY_CACHE_UNAVAILABLE"
    if not key_cache_available:
        return 503, "KEY_CACHE_UNAVAILABLE"
    if not settings.line_handoff_enabled:
        return 200, "DISABLED_READY"
    recovery_not_before = settings.line_handoff_recovery_not_before
    if recovery_not_before is None or now_epoch < recovery_not_before:
        return 503, "RECOVERY_FENCED"
    return 200, "HANDOFF_PRIMITIVE_READY"


def _begin_context_transaction(db: Session) -> None:
    db.rollback()
    db.execute(text("SET LOCAL lock_timeout = '1000ms'"))
    db.execute(text("SET LOCAL statement_timeout = '2000ms'"))


def _close_session(db: Session) -> None:
    try:
        db.rollback()
    finally:
        db.close()


def _run_product_operation(
    session_factory: Callable[[], Session],
    operation: Callable[[Session], Any],
) -> Any:
    """Keep a returned Product commit authoritative if cleanup itself fails."""

    db = session_factory()
    try:
        result = operation(db)
    except BaseException:
        try:
            db.close()
        except Exception:
            pass
        raise
    try:
        db.close()
    except Exception:
        # The Product method returned only after commit/rollback. NullPool
        # cleanup failure must not turn a committed challenge/redirect into a
        # pre-commit retry classification or erase the returned raw nonce.
        pass
    return result


def _resolve_detached_context(
    *,
    session_factory: Callable[[], Session],
    external_identity: ExternalIdentity,
    deployment_mode: str,
) -> AIBoxIdentityContext:
    db = session_factory()
    try:
        _begin_context_transaction(db)
        context = IdentityContextService.resolve(
            db,
            external_identity,
            deployment_mode,
        )
        # Product only carries these IDs across the transaction boundary and
        # re-locks every authoritative row. Expunge first so rollback/close
        # cannot expire the bounded request-local snapshot.
        for entity in (context.tenant, context.user, context.membership):
            db.expunge(entity)
        return context
    finally:
        _close_session(db)


def _validate_active_binding(
    *,
    session_factory: Callable[[], Session],
    external_identity: ExternalIdentity,
    deployment_mode: str,
    binding_id: UUID,
) -> None:
    db = session_factory()
    try:
        _begin_context_transaction(db)
        context = IdentityContextService.resolve(
            db,
            external_identity,
            deployment_mode,
        )
        binding = db.scalar(
            select(LineChannelBinding).where(
                LineChannelBinding.tenant_id == context.tenant.tenant_id,
                LineChannelBinding.binding_id == binding_id,
                LineChannelBinding.status == "ACTIVE",
            )
        )
        if binding is None:
            raise LineAccountLinkError(LineAccountLinkErrorCode.NOT_FOUND)
    finally:
        _close_session(db)


class LineAccountLinkRuntime:
    def __init__(
        self,
        *,
        handler: LineAccountLinkGatewayHandler,
        jwks_cache: _JwksCache | None,
        initiator: LineAccountLinkInitiationService | None,
        issuer_mode: str,
    ) -> None:
        self.handler = handler
        self._jwks_cache = jwks_cache
        self.initiator = initiator
        self.issuer_mode = issuer_mode

    @classmethod
    def build(
        cls,
        *,
        settings: Settings | Any,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        master_key_provider: MasterKeyProvider | None = None,
        jwks_cache_builder: Callable[[str], _JwksCache] = build_line_account_link_jwks_cache,
        session_factory: Callable[[], Session] | None = None,
    ) -> LineAccountLinkRuntime:
        provider: MasterKeyProvider | None = None
        codec: LineAccountLinkHandoffCodec | None = None
        if settings.deployment_mode in _DEDICATED_MODES:
            provider = master_key_provider or EnvironmentMasterKeyProvider()
            try:
                policy = HandoffKeyPolicy.from_canonical_json(
                    settings.ai_box_line_handoff_key_policy_json,
                    provider=provider,
                )
                codec = LineAccountLinkHandoffCodec.build(
                    public_origin=settings.ai_box_public_origin,
                    master_key_provider=provider,
                    key_policy=policy,
                    clock=clock,
                    enabled=settings.line_handoff_enabled,
                    allow_test_loopback_http=settings.deployment_environment
                    in {"TEST", "DEVELOPMENT"},
                    v2_key_version=settings.line_handoff_v2_key_version,
                    v2_recovery_generation=(
                        settings.line_handoff_v2_recovery_generation
                    ),
                )
                confirmation = LineAccountLinkConfirmationService(
                    codec=codec,
                    clock=clock,
                    flow_id_source=lambda: secrets.token_urlsafe(16),
                )
                key_cache_available = True
            except Exception:  # noqa: BLE001 - capability health is bounded/redacted
                confirmation = _UnavailableConfirmation()
                key_cache_available = False
            try:
                jwks_cache = jwks_cache_builder(settings.keycloak_jwks_url)
            except Exception:  # noqa: BLE001 - no partial runtime publication
                jwks_cache = None
                key_cache_available = False
        else:  # Settings rejects this; keep the runtime fail closed for injected tests.
            key_cache_available = False
            confirmation = _UnavailableConfirmation()
            jwks_cache = None

        effective_session_factory = (
            session_factory or get_line_account_link_session_factory()
        )
        clock_guard = BackwardClockGuard()

        def capability_state() -> tuple[int, str]:
            if not key_cache_available:
                return 503, "KEY_CACHE_UNAVAILABLE"
            if not settings.line_handoff_enabled:
                return 200, "DISABLED_READY"
            try:
                now_epoch = _epoch(clock)
            except Exception:  # noqa: BLE001 - public health state is bounded
                return 503, "KEY_CACHE_UNAVAILABLE"
            if not clock_guard.observe(now_epoch):
                return 503, "RECOVERY_FENCED"
            return line_account_link_capability_state(
                settings,
                key_cache_available=key_cache_available,
                now_epoch=now_epoch,
            )

        def operation_available() -> bool:
            return capability_state() == (200, "HANDOFF_PRIMITIVE_READY")

        async def authenticate(raw: bytes) -> ExternalIdentity:
            if not operation_available() or jwks_cache is None:
                raise LineAccountLinkAuthError(
                    LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE
                )
            parsed = parse_handoff_authorization_headers([raw])
            signing_key = await jwks_cache.resolve_signing_key(parsed.kid)
            return await run_in_threadpool(
                decode_handoff_external_identity,
                parsed,
                signing_key=signing_key,
                issuer=settings.keycloak_issuer,
                audience=settings.keycloak_audience,
            )

        def validate_binding(identity: ExternalIdentity, binding_id: UUID) -> None:
            _validate_active_binding(
                session_factory=effective_session_factory,
                external_identity=identity,
                deployment_mode=settings.deployment_mode,
                binding_id=binding_id,
            )

        product_service = LineAccountLinkService(clock=clock)
        intent_service: LineAccountLinkIntentService | None = None
        messaging_adapter: LineMessagingAdapter | None = None
        initiator = None
        if (
            key_cache_available
            and codec is not None
            and provider is not None
        ):
            intent_service = LineAccountLinkIntentService(
                clock=clock,
                subject_commitment_factory=codec.subject_commitment_v2,
            )
            messaging_adapter = LineMessagingAdapter(
                secret_store=LocalEncryptedSecretStore(provider),
                clock=clock,
            )
            initiator = LineAccountLinkInitiationService(
                product_service=product_service,
                intent_service=intent_service,
                messaging_adapter=messaging_adapter,
                codec=codec,
                public_origin=settings.ai_box_public_origin,
                clock=clock,
                operation_available=operation_available,
                issuer_mode=settings.line_account_link_issuer_mode,
                recovery_generation=settings.line_handoff_v2_recovery_generation,
            )

        def start(
            identity: ExternalIdentity,
            handoff: VerifiedLineAccountLinkHandoff,
        ):
            context = _resolve_detached_context(
                session_factory=effective_session_factory,
                external_identity=identity,
                deployment_mode=settings.deployment_mode,
            )
            return _run_product_operation(
                effective_session_factory,
                lambda db: product_service.start(
                    db,
                    context=context,
                    handoff=handoff,
                ),
            )

        def mark_redirect_committed(
            redirect: VerifiedLineAccountLinkRedirect,
        ) -> None:
            _run_product_operation(
                effective_session_factory,
                lambda db: product_service.mark_redirect_committed(
                    db,
                    redirect=redirect,
                ),
            )

        def _v2_ids(payload: Any) -> tuple[UUID, UUID, UUID]:
            try:
                tenant_id = UUID(payload.tenant_id)
                binding_id = UUID(payload.binding_id)
                intent_id = UUID(payload.intent_id)
            except (AttributeError, TypeError, ValueError):
                raise LineAccountLinkIntentError(
                    LineAccountLinkIntentErrorCode.INVALID_INPUT
                ) from None
            if any(
                str(value) != raw
                for value, raw in (
                    (tenant_id, payload.tenant_id),
                    (binding_id, payload.binding_id),
                    (intent_id, payload.intent_id),
                )
            ):
                raise LineAccountLinkIntentError(
                    LineAccountLinkIntentErrorCode.INVALID_INPUT
                )
            return tenant_id, binding_id, intent_id

        activate_v2 = None
        inspect_v2 = None
        cancel_v2 = None
        confirm_once_v2 = None
        commit_redirect_v2 = None
        if (
            intent_service is not None
            and messaging_adapter is not None
            and settings.line_handoff_v2_recovery_generation is not None
        ):
            trusted_generation = settings.line_handoff_v2_recovery_generation

            def activate_v2(payload: Any):
                tenant_id, binding_id, _ = _v2_ids(payload)
                digest = hashlib.sha256(payload.handoff_id.encode("ascii")).hexdigest()
                return _run_product_operation(
                    effective_session_factory,
                    lambda db: intent_service.activate_human_window(
                        db,
                        tenant_id=tenant_id,
                        binding_id=binding_id,
                        handoff_digest=digest,
                    ),
                )

            def _context_for_v2(identity: ExternalIdentity, payload: Any):
                tenant_id, binding_id, intent_id = _v2_ids(payload)
                context = _resolve_detached_context(
                    session_factory=effective_session_factory,
                    external_identity=identity,
                    deployment_mode=settings.deployment_mode,
                )
                if context.tenant.tenant_id != tenant_id:
                    raise LineAccountLinkIntentError(
                        LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
                    )
                return context, tenant_id, binding_id, intent_id

            def inspect_v2(
                identity: ExternalIdentity,
                payload: Any,
                evidence: VerifiedV2RedirectEvidence | None,
            ):
                context, tenant_id, binding_id, intent_id = _context_for_v2(
                    identity, payload
                )
                if (payload.target_user_id is None) != (
                    payload.target_membership_id is None
                ) or (
                    payload.target_user_id is not None
                    and (
                        payload.target_user_id != str(context.user.user_id)
                        or payload.target_membership_id
                        != str(context.membership.membership_id)
                    )
                ):
                    raise LineAccountLinkIntentError(
                        LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
                    )
                snapshot = _run_product_operation(
                    effective_session_factory,
                    lambda db: intent_service.inspect(
                        db,
                        tenant_id=tenant_id,
                        binding_id=binding_id,
                        intent_id=intent_id,
                        verified_redirect_evidence=evidence,
                        trusted_current_generation=(
                            trusted_generation if evidence is not None else None
                        ),
                        authenticated_user_id=context.user.user_id,
                        authenticated_membership_id=context.membership.membership_id,
                    ),
                )
                return LineAccountLinkV2InspectCallbackResult(
                    snapshot=snapshot,
                    authenticated_user_id=context.user.user_id,
                    authenticated_membership_id=context.membership.membership_id,
                )

            def cancel_v2(payload: Any):
                tenant_id, binding_id, intent_id = _v2_ids(payload)
                digest = hashlib.sha256(payload.handoff_id.encode("ascii")).hexdigest()
                return _run_product_operation(
                    effective_session_factory,
                    lambda db: intent_service.cancel(
                        db,
                        tenant_id=tenant_id,
                        binding_id=binding_id,
                        intent_id=intent_id,
                        handoff_digest=digest,
                    ),
                )

            def confirm_once_v2(
                identity: ExternalIdentity,
                payload: Any,
                flow_digest: str,
            ) -> LineAccountLinkV2ConfirmCallbackResult:
                context, tenant_id, binding_id, intent_id = _context_for_v2(
                    identity, payload
                )
                target_user_id = context.user.user_id
                target_membership_id = context.membership.membership_id
                if (
                    payload.target_user_id is None
                    or payload.target_membership_id is None
                    or payload.target_user_id != str(target_user_id)
                    or payload.target_membership_id != str(target_membership_id)
                ):
                    raise LineAccountLinkIntentError(
                        LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
                    )
                line_subject = RequestLocalLineSubject(payload.line_user_id)

                def reserve(db: Session):
                    current = intent_service.inspect(
                        db,
                        tenant_id=tenant_id,
                        binding_id=binding_id,
                        intent_id=intent_id,
                        authenticated_user_id=target_user_id,
                        authenticated_membership_id=target_membership_id,
                    )
                    return intent_service.reserve_issuance(
                        db,
                        tenant_id=tenant_id,
                        binding_id=binding_id,
                        intent_id=intent_id,
                        target_user_id=target_user_id,
                        target_membership_id=target_membership_id,
                        line_subject=line_subject,
                        reserved_flow_digest=flow_digest,
                        expected_state_version=current.state_version,
                    )

                reserved = _run_product_operation(effective_session_factory, reserve)
                if reserved.attempt_id is None or reserved.reservation_at is None:
                    return LineAccountLinkV2ConfirmCallbackResult(
                        disposition=ProviderSessionCommitDisposition.TERMINAL,
                        snapshot=reserved,
                    )
                authorization = _run_product_operation(
                    effective_session_factory,
                    lambda db: intent_service.mark_provider_call_started(
                        db,
                        tenant_id=tenant_id,
                        binding_id=binding_id,
                        intent_id=intent_id,
                        attempt_id=reserved.attempt_id,
                        deterministic_no_side_effect=True,
                    ),
                )
                if authorization.disposition is not ProviderCallDisposition.ISSUE_NOW:
                    return LineAccountLinkV2ConfirmCallbackResult(
                        disposition=ProviderSessionCommitDisposition.TERMINAL,
                        snapshot=authorization.snapshot,
                    )

                provider_db = effective_session_factory()
                try:
                    outcome = messaging_adapter.issue_account_link_token_v2(
                        provider_db,
                        tenant_id=tenant_id,
                        binding_id=binding_id,
                        line_user_id=payload.line_user_id,
                        reservation_at=reserved.reservation_at,
                    )
                finally:
                    _close_session(provider_db)
                if outcome.outcome is not LineProviderOutcome.ISSUED:
                    terminal = _run_product_operation(
                        effective_session_factory,
                        lambda db: intent_service.mark_provider_unknown(
                            db,
                            tenant_id=tenant_id,
                            binding_id=binding_id,
                            intent_id=intent_id,
                            attempt_id=reserved.attempt_id,
                            deterministic_no_side_effect=(
                                outcome.outcome
                                is LineProviderOutcome.REJECTED_NO_SIDE_EFFECT
                            ),
                        ),
                    )
                    return LineAccountLinkV2ConfirmCallbackResult(
                        disposition=ProviderSessionCommitDisposition.TERMINAL,
                        snapshot=terminal,
                    )
                if (
                    outcome.token is None
                    or outcome.request_started_at is None
                    or outcome.response_received_at is None
                ):
                    raise LineAccountLinkIntentError(
                        LineAccountLinkIntentErrorCode.INVALID_STATE
                    )
                raw_nonce = secrets.token_urlsafe(32)
                link_session_id = uuid.uuid4()
                nonce_digest = hashlib.sha256(raw_nonce.encode("ascii")).hexdigest()

                def commit(db: Session):
                    db.add(
                        LineAccountLinkSession(
                            link_session_id=link_session_id,
                            tenant_id=tenant_id,
                            binding_id=binding_id,
                            membership_id=target_membership_id,
                            user_id=target_user_id,
                            nonce_digest=nonce_digest,
                            handoff_digest=hashlib.sha256(
                                payload.handoff_id.encode("ascii")
                            ).hexdigest(),
                            status="PENDING",
                            expires_at=outcome.response_received_at
                            + timedelta(seconds=660),
                            created_at=outcome.response_received_at,
                            updated_at=outcome.response_received_at,
                        )
                    )
                    return intent_service.commit_provider_result_with_session(
                        db,
                        tenant_id=tenant_id,
                        binding_id=binding_id,
                        intent_id=intent_id,
                        attempt_id=reserved.attempt_id,
                        target_user_id=target_user_id,
                        target_membership_id=target_membership_id,
                        line_subject=line_subject,
                        trusted_provider_request_started_at=outcome.request_started_at,
                        trusted_provider_response_received_at=outcome.response_received_at,
                        link_session_id=link_session_id,
                    )

                committed = _run_product_operation(effective_session_factory, commit)
                if committed.disposition is not ProviderSessionCommitDisposition.COMMITTED_NOW:
                    return LineAccountLinkV2ConfirmCallbackResult(
                        disposition=committed.disposition,
                        snapshot=committed.snapshot,
                    )
                return LineAccountLinkV2ConfirmCallbackResult(
                    disposition=committed.disposition,
                    snapshot=committed.snapshot,
                    link_token=outcome.token.value,
                    raw_nonce=raw_nonce,
                    provider_response_received_at=outcome.response_received_at,
                )

            def commit_redirect_v2(evidence: VerifiedV2RedirectEvidence):
                return _run_product_operation(
                    effective_session_factory,
                    lambda db: intent_service.commit_redirect(
                        db,
                        evidence=evidence,
                        trusted_current_generation=trusted_generation,
                    ),
                )

        activate_direct = None
        complete_direct = None
        if (
            settings.line_account_link_issuer_mode == "V3"
            and intent_service is not None
            and messaging_adapter is not None
            and settings.line_handoff_v2_recovery_generation is not None
        ):
            direct_generation = settings.line_handoff_v2_recovery_generation

            def activate_direct(payload: Any):
                tenant_id, binding_id, _ = _v2_ids(payload)
                if payload.recovery_generation != direct_generation:
                    raise LineAccountLinkIntentError(
                        LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
                    )
                digest = hashlib.sha256(payload.handoff_id.encode("ascii")).hexdigest()
                return _run_product_operation(
                    effective_session_factory,
                    lambda db: intent_service.activate_direct_window(
                        db,
                        tenant_id=tenant_id,
                        binding_id=binding_id,
                        handoff_digest=digest,
                        trusted_current_generation=direct_generation,
                    ),
                )

            def complete_direct(identity: ExternalIdentity, payload: Any, flow_id: str):
                tenant_id, binding_id, intent_id = _v2_ids(payload)
                if payload.recovery_generation != direct_generation:
                    raise LineAccountLinkIntentError(
                        LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
                    )
                context = _resolve_detached_context(
                    session_factory=effective_session_factory,
                    external_identity=identity,
                    deployment_mode=settings.deployment_mode,
                )
                if context.tenant.tenant_id != tenant_id:
                    raise LineAccountLinkIntentError(
                        LineAccountLinkIntentErrorCode.CONTEXT_MISMATCH
                    )
                digest = hashlib.sha256(payload.handoff_id.encode("ascii")).hexdigest()
                result = _run_product_operation(
                    effective_session_factory,
                    lambda db: intent_service.complete_direct(
                        db, tenant_id=tenant_id, binding_id=binding_id,
                        intent_id=intent_id, handoff_digest=digest,
                        trusted_current_generation=direct_generation,
                        issuer=payload.issuer,
                        line_subject=RequestLocalLineSubject(payload.line_user_id),
                        target_user_id=context.user.user_id,
                        target_membership_id=context.membership.membership_id,
                        trace_id=uuid.uuid4().hex,
                    ),
                )
                # Product completion is authoritative before any Provider I/O.
                # UNKNOWN remains retryable using the durable deterministic key.
                try:
                    task = _run_product_operation(
                        effective_session_factory,
                        lambda db: intent_service.pending_direct_notification(
                            db, tenant_id=tenant_id, binding_id=binding_id,
                            intent_id=intent_id, trusted_current_generation=direct_generation,
                        ),
                    )
                    if task is not None:
                        db = effective_session_factory()
                        try:
                            messaging_adapter.push_account_link_success(
                                db, tenant_id=tenant_id, binding_id=binding_id,
                                line_user_id=task.line_user_id,
                                account_display_name=task.account_display_name,
                                retry_key=task.retry_key,
                            )
                        finally:
                            _close_session(db)
                        _run_product_operation(
                            effective_session_factory,
                            lambda db: intent_service.mark_direct_notification_sent(
                                db, tenant_id=tenant_id, binding_id=binding_id,
                                intent_id=intent_id, trusted_current_generation=direct_generation,
                                retry_key=task.retry_key,
                            ),
                        )
                except Exception:
                    logger.warning("line_account_link_direct_notification_pending")
                return result

        handler = LineAccountLinkGatewayHandler(
            public_origin=settings.ai_box_public_origin,
            clock=clock,
            confirmation=confirmation,
            authenticate=authenticate,
            validate_binding=validate_binding,
            start=start,
            mark_redirect_committed=mark_redirect_committed,
            capability_state=capability_state,
            operation_available=operation_available,
            activate_v2=activate_v2,
            inspect_v2=inspect_v2,
            cancel_v2=cancel_v2,
            confirm_once_v2=confirm_once_v2,
            commit_redirect_v2=commit_redirect_v2,
            activate_direct=activate_direct,
            complete_direct=complete_direct,
        )
        return cls(
            handler=handler,
            jwks_cache=jwks_cache,
            initiator=initiator,
            issuer_mode=settings.line_account_link_issuer_mode,
        )

    async def aclose(self) -> None:
        if self._jwks_cache is not None:
            await self._jwks_cache.aclose()
