from __future__ import annotations

import hashlib
import math
import secrets
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Protocol

from sqlalchemy.orm import Session

from app.line_account_link_handoff import (
    DirectHandoffV3Payload,
    HandoffPayload,
    HandoffV2Payload,
    LineAccountLinkHandoffCodec,
)
from app.line_account_link_intent_service import (
    LineAccountLinkIntentService,
    PendingDeliveryCreationDisposition,
)
from app.line_account_link_service import (
    LineAccountLinkService,
    LineSubjectLinkState,
    canonical_line_issuer,
)
from app.line_messaging_adapter import IssuedLineLinkToken

ACCOUNT_LINK_COMMAND = "連結帳號"
_PROVIDER_TOKEN_VALIDITY_SECONDS = 600
_ISSUANCE_LATENCY_MARGIN_SECONDS = 30
_CLOCK_MARGIN_SECONDS = 5
_HANDOFF_TTL_SECONDS = 300
_V2_HANDOFF_TTL_SECONDS = 3615
_V2_PROTOCOL = "LINE_ACCOUNT_LINK_V2"
_V3_PROTOCOL = "LINE_DIRECT_LINK_V3"


class _MessagingAdapter(Protocol):
    def issue_account_link_token(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        line_user_id: str,
    ) -> IssuedLineLinkToken: ...

    def reply_account_link_cta(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        reply_token: str,
        product_uri: str,
    ) -> None: ...

    def reply_account_link_status(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        reply_token: str,
        text: str,
    ) -> None: ...

    def reply_account_link_success(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        reply_token: str,
        account_display_name: str,
    ) -> None: ...


class _VerifiedLineTextEvent(Protocol):
    line_user_id: str
    reply_token: str
    question: str
    is_account_link_command: bool
    source_event_digest: str | None


def _v2_timestamp(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise RuntimeError("LINE account-link initiation is unavailable.")
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class LineAccountLinkInitiationService:
    def __init__(
        self,
        *,
        product_service: LineAccountLinkService,
        intent_service: LineAccountLinkIntentService | None = None,
        messaging_adapter: _MessagingAdapter,
        codec: LineAccountLinkHandoffCodec,
        public_origin: str,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        handoff_id_source: Callable[[], str] = lambda: secrets.token_urlsafe(32),
        operation_available: Callable[[], bool],
        issuer_mode: str = "V1",
        recovery_generation: int | None = None,
    ) -> None:
        self._product_service = product_service
        self._intent_service = intent_service
        self._messaging_adapter = messaging_adapter
        self._codec = codec
        self._public_origin = public_origin
        self._clock = clock
        self._handoff_id_source = handoff_id_source
        self._operation_available = operation_available
        if issuer_mode not in {"V1", "V2", "V3", "DRAIN"}:
            raise ValueError("issuer_mode is invalid")
        if issuer_mode in {"V2", "V3", "DRAIN"} and (
            type(recovery_generation) is not int or recovery_generation <= 0
        ):
            raise ValueError("recovery_generation is required for V2, V3 and DRAIN")
        self.issuer_mode = issuer_mode
        self._recovery_generation = recovery_generation

    def process(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        line_provider_id: str,
        event: _VerifiedLineTextEvent,
    ) -> bool:
        if not event.is_account_link_command:
            return False
        if event.question != ACCOUNT_LINK_COMMAND:
            raise RuntimeError("LINE account-link initiation is unavailable.")
        if self.issuer_mode == "DRAIN":
            self._messaging_adapter.reply_account_link_status(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                reply_token=event.reply_token,
                text="LINE 帳號連結服務暫時無法使用，請稍後再試。",
            )
            return True

        self._product_service.cleanup_expired_sessions(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            limit=100,
        )
        link_state: LineSubjectLinkState = (
            self._product_service.line_subject_link_state(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                line_provider_id=line_provider_id,
                line_user_id=event.line_user_id,
            )
        )
        status = link_state.status
        if status == "ACTIVE":
            account_display_name = link_state.linked_account_display_name
            if not isinstance(account_display_name, str):
                self._messaging_adapter.reply_account_link_status(
                    db,
                    tenant_id=tenant_id,
                    binding_id=binding_id,
                    reply_token=event.reply_token,
                    text="LINE 帳號連結服務暫時無法使用，請稍後再試。",
                )
                return True
            self._messaging_adapter.reply_account_link_success(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                reply_token=event.reply_token,
                account_display_name=account_display_name,
            )
            return True
        if status not in ("UNLINKED", "REVOKED_REBIND_ELIGIBLE"):
            self._messaging_adapter.reply_account_link_status(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                reply_token=event.reply_token,
                text="此 LINE 帳號目前無法重新連結，請聯絡管理員。",
            )
            return True
        if not self._operation_available():
            self._messaging_adapter.reply_account_link_status(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                reply_token=event.reply_token,
                text="LINE 帳號連結服務暫時無法使用，請稍後再試。",
            )
            return True

        if self.issuer_mode == "V2":
            return self._process_v2(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                line_provider_id=line_provider_id,
                event=event,
            )
        if self.issuer_mode == "V3":
            return self._process_v3(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                line_provider_id=line_provider_id,
                event=event,
            )

        requested_at = self._clock()
        if not isinstance(requested_at, datetime) or requested_at.tzinfo is None:
            raise RuntimeError("LINE account-link initiation is unavailable.")
        issued_at = math.floor(requested_at.astimezone(timezone.utc).timestamp())
        issued = self._messaging_adapter.issue_account_link_token(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            line_user_id=event.line_user_id,
        )
        provider_deadline = (
            issued_at
            + _PROVIDER_TOKEN_VALIDITY_SECONDS
            - _ISSUANCE_LATENCY_MARGIN_SECONDS
            - _CLOCK_MARGIN_SECONDS
        )
        sealed = self._codec.seal_handoff(
            HandoffPayload(
                handoff_id=self._handoff_id_source(),
                binding_id=str(binding_id),
                audience=self._public_origin,
                link_token=issued.value,
                provider_deadline=provider_deadline,
                issued_at=issued_at,
                expires_at=min(issued_at + _HANDOFF_TTL_SECONDS, provider_deadline - 30),
            )
        )
        product_uri = self._codec.build_outbound_uri(sealed.token)
        self._messaging_adapter.reply_account_link_cta(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            reply_token=event.reply_token,
            product_uri=product_uri,
        )
        return True

    def _process_v2(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        line_provider_id: str,
        event: _VerifiedLineTextEvent,
    ) -> bool:
        if self._intent_service is None or self._recovery_generation is None:
            raise RuntimeError("LINE account-link initiation is unavailable.")
        source_event_digest = event.source_event_digest
        if not isinstance(source_event_digest, str):
            raise RuntimeError("LINE account-link initiation is unavailable.")
        handoff_id = self._handoff_id_source()
        try:
            handoff_digest = hashlib.sha256(handoff_id.encode("ascii")).hexdigest()
            issuer = canonical_line_issuer(line_provider_id)
            subject_commitment = self._codec.subject_commitment_v2(
                tenant_id=str(tenant_id),
                binding_id=str(binding_id),
                issuer=issuer,
                line_user_id=event.line_user_id,
            )
        except Exception:
            raise RuntimeError("LINE account-link initiation is unavailable.") from None
        creation = self._intent_service.create_pending_delivery(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            protocol_version=_V2_PROTOCOL,
            recovery_generation=self._recovery_generation,
            handoff_digest=handoff_digest,
            source_event_digest=source_event_digest,
            subject_commitment=subject_commitment,
        )
        if creation.disposition is not PendingDeliveryCreationDisposition.CREATED_NOW:
            return True
        created_at = creation.snapshot.created_at
        try:
            payload = HandoffV2Payload(
                tenant_id=str(tenant_id),
                binding_id=str(binding_id),
                intent_id=str(creation.snapshot.intent_id),
                recovery_generation=self._recovery_generation,
                issuer=issuer,
                handoff_id=handoff_id,
                line_user_id=event.line_user_id,
                issued_at=_v2_timestamp(created_at),
                expires_at=_v2_timestamp(
                    created_at + timedelta(seconds=_V2_HANDOFF_TTL_SECONDS)
                ),
            )
            sealed = self._codec.seal_handoff_v2(payload)
            product_uri = self._codec.build_outbound_uri_v2(sealed.token)
        except Exception:
            self._intent_service.commit_cta_dispatch(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                intent_id=creation.snapshot.intent_id,
                deterministic_no_side_effect=True,
            )
            raise RuntimeError("LINE account-link initiation is unavailable.") from None

        # LINE network delivery happens only after create_pending_delivery has
        # committed and no Product row/advisory lock remains held.
        self._messaging_adapter.reply_account_link_cta(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            reply_token=event.reply_token,
            product_uri=product_uri,
        )
        self._intent_service.commit_cta_dispatch(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            intent_id=creation.snapshot.intent_id,
            deterministic_no_side_effect=False,
        )
        return True

    def _process_v3(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        line_provider_id: str,
        event: _VerifiedLineTextEvent,
    ) -> bool:
        if self._intent_service is None or self._recovery_generation is None:
            raise RuntimeError("LINE account-link initiation is unavailable.")
        source_event_digest = event.source_event_digest
        if not isinstance(source_event_digest, str):
            raise RuntimeError("LINE account-link initiation is unavailable.")
        handoff_id = self._handoff_id_source()
        try:
            handoff_digest = hashlib.sha256(handoff_id.encode("ascii")).hexdigest()
            issuer = canonical_line_issuer(line_provider_id)
            subject_commitment = self._codec.subject_commitment_v2(
                tenant_id=str(tenant_id),
                binding_id=str(binding_id),
                issuer=issuer,
                line_user_id=event.line_user_id,
            )
        except Exception:
            raise RuntimeError("LINE account-link initiation is unavailable.") from None
        creation = self._intent_service.create_pending_delivery(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            protocol_version=_V3_PROTOCOL,
            recovery_generation=self._recovery_generation,
            handoff_digest=handoff_digest,
            source_event_digest=source_event_digest,
            subject_commitment=subject_commitment,
        )
        if creation.disposition is not PendingDeliveryCreationDisposition.CREATED_NOW:
            return True
        created_at = creation.snapshot.created_at
        try:
            sealed = self._codec.seal_direct_v3(
                DirectHandoffV3Payload(
                    tenant_id=str(tenant_id),
                    binding_id=str(binding_id),
                    intent_id=str(creation.snapshot.intent_id),
                    recovery_generation=self._recovery_generation,
                    issuer=issuer,
                    handoff_id=handoff_id,
                    line_user_id=event.line_user_id,
                    issued_at=_v2_timestamp(created_at),
                    expires_at=_v2_timestamp(
                        created_at + timedelta(seconds=_V2_HANDOFF_TTL_SECONDS)
                    ),
                )
            )
            product_uri = self._codec.build_outbound_uri_direct_v3(sealed.token)
        except Exception:
            self._intent_service.commit_cta_dispatch(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                intent_id=creation.snapshot.intent_id,
                deterministic_no_side_effect=True,
            )
            raise RuntimeError("LINE account-link initiation is unavailable.") from None
        self._messaging_adapter.reply_account_link_cta(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            reply_token=event.reply_token,
            product_uri=product_uri,
        )
        self._intent_service.commit_cta_dispatch(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            intent_id=creation.snapshot.intent_id,
            deterministic_no_side_effect=False,
        )
        self._intent_service.activate_direct_window(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            handoff_digest=handoff_digest,
            trusted_current_generation=self._recovery_generation,
        )
        return True
