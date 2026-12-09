from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import uuid
from collections.abc import AsyncIterable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Protocol

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.line_account_link_initiation import ACCOUNT_LINK_COMMAND
from app.line_account_link_service import (
    LineAccountLinkCompletion,
    LineAccountLinkCompletionStatus,
    LineAccountLinkError,
    LineAccountLinkErrorCode,
    LineAccountLinkService,
    VerifiedLineAccountLinkEvent,
)
from app.line_messaging_adapter import LineMessagingError
from app.models import Event, LineChannelBinding, Tenant, secret_records
from app.secret_store import SecretStore

MAX_LINE_WEBHOOK_BODY_BYTES = 256 * 1024
MAX_LINE_WEBHOOK_EVENTS = 50

_LINE_ID_PATTERN = re.compile(r"^U[0-9a-f]{32}$")
_NONCE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{10,255}$")
_EVENT_TYPE_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,63}$")
_TRACE_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_CONTENT_LENGTH_PATTERN = re.compile(r"^[0-9]{1,20}$")
_LINE_CHANNEL_SECRET_TYPE = "LINE_CHANNEL_SECRET"
_LINE_CHANNEL_ACCESS_TOKEN_TYPE = "LINE_CHANNEL_ACCESS_TOKEN"
_MAX_CHANNEL_SECRET_BYTES = 1024
_MAX_WEBHOOK_EVENT_ID_LENGTH = 255
_SOURCE_EVENT_DOMAIN = b"AIBox.LineAccountLink.SourceEvent.v2"


class LineWebhookErrorCode(StrEnum):
    UNAUTHORIZED = "UNAUTHORIZED"
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
    INVALID_REQUEST = "INVALID_REQUEST"
    UNAVAILABLE = "UNAVAILABLE"
    TEMPORARILY_UNAVAILABLE = "TEMPORARILY_UNAVAILABLE"


_ERROR_MESSAGES = {
    LineWebhookErrorCode.UNAUTHORIZED: "LINE webhook authentication failed.",
    LineWebhookErrorCode.PAYLOAD_TOO_LARGE: "LINE webhook payload is too large.",
    LineWebhookErrorCode.INVALID_REQUEST: "LINE webhook request is invalid.",
    LineWebhookErrorCode.UNAVAILABLE: "LINE webhook binding is unavailable.",
    LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE: (
        "LINE webhook processing is temporarily unavailable."
    ),
}


class LineWebhookAdapterError(RuntimeError):
    def __init__(self, code: LineWebhookErrorCode) -> None:
        self.code = code
        super().__init__(_ERROR_MESSAGES[code])


@dataclass(frozen=True)
class ParsedLineSignature:
    digest: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.digest, bytes)
            or len(self.digest) != hashlib.sha256().digest_size
        ):
            raise LineWebhookAdapterError(LineWebhookErrorCode.UNAUTHORIZED)


@dataclass(frozen=True)
class LineWebhookReceipt:
    processed_account_links: int
    ignored_events: int
    processed_messages: int = 0

    def __post_init__(self) -> None:
        if (
            not isinstance(self.processed_account_links, int)
            or isinstance(self.processed_account_links, bool)
            or self.processed_account_links < 0
            or not isinstance(self.ignored_events, int)
            or isinstance(self.ignored_events, bool)
            or self.ignored_events < 0
            or not isinstance(self.processed_messages, int)
            or isinstance(self.processed_messages, bool)
            or self.processed_messages < 0
        ):
            raise LineWebhookAdapterError(LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE)


@dataclass(frozen=True, repr=False)
class _VerifiedLineWebhookBinding:
    tenant_id: uuid.UUID
    binding_id: uuid.UUID
    line_provider_id: str
    destination: str
    status: str
    channel_secret_ref: uuid.UUID
    channel_access_token_ref: uuid.UUID

    def __repr__(self) -> str:
        return "_VerifiedLineWebhookBinding(<redacted>)"


@dataclass(frozen=True)
class _AccountLinkCandidate:
    result: str
    raw_nonce: str = field(repr=False)
    line_user_id: str | None = field(repr=False)
    reply_token: str | None = field(repr=False)


@dataclass(frozen=True, repr=False)
class _VerifiedLineAccountLinkWebhookEvent:
    product_event: VerifiedLineAccountLinkEvent
    reply_token: str | None = field(repr=False)

    def __repr__(self) -> str:
        return "_VerifiedLineAccountLinkWebhookEvent(<redacted>)"


@dataclass(frozen=True)
class _ParsedLineWebhookPayload:
    account_link_events: tuple[_VerifiedLineAccountLinkWebhookEvent, ...]
    text_events: tuple[VerifiedLineTextEvent, ...]
    webhook_event_ids: tuple[str | None, ...] = field(repr=False)
    ignored_events: int


@dataclass(frozen=True, repr=False)
class VerifiedLineTextEvent:
    line_user_id: str = field(repr=False)
    reply_token: str = field(repr=False)
    question: str = field(repr=False)
    is_account_link_command: bool = False
    source_event_digest: str | None = field(
        default=None,
        init=False,
        repr=False,
        compare=False,
    )

    def __repr__(self) -> str:
        return "VerifiedLineTextEvent(<redacted>)"


class _AccountLinkCompleter(Protocol):
    def complete(
        self,
        db: Session,
        *,
        event: VerifiedLineAccountLinkEvent,
    ) -> LineAccountLinkCompletion: ...


class _AccountLinkSuccessReplier(Protocol):
    def reply_account_link_success(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        reply_token: str,
        account_display_name: str,
    ) -> None: ...


class _LineMessageProcessor(Protocol):
    def process(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        line_provider_id: str,
        event: VerifiedLineTextEvent,
    ) -> bool: ...


class _LineAccountLinkInitiator(Protocol):
    def process(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        line_provider_id: str,
        event: VerifiedLineTextEvent,
    ) -> bool: ...


def _default_trace_id() -> str:
    return uuid.uuid4().hex


def parse_line_signature_headers(values: Sequence[str]) -> ParsedLineSignature:
    if isinstance(values, (str, bytes)) or len(values) != 1:
        raise LineWebhookAdapterError(LineWebhookErrorCode.UNAUTHORIZED)
    value = values[0]
    if not isinstance(value, str):
        raise LineWebhookAdapterError(LineWebhookErrorCode.UNAUTHORIZED)
    try:
        encoded = value.encode("ascii")
    except UnicodeEncodeError:
        raise LineWebhookAdapterError(LineWebhookErrorCode.UNAUTHORIZED) from None
    if len(encoded) != 44:
        raise LineWebhookAdapterError(LineWebhookErrorCode.UNAUTHORIZED)
    try:
        digest = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise LineWebhookAdapterError(LineWebhookErrorCode.UNAUTHORIZED) from None
    if (
        len(digest) != hashlib.sha256().digest_size
        or base64.b64encode(digest) != encoded
    ):
        raise LineWebhookAdapterError(LineWebhookErrorCode.UNAUTHORIZED)
    return ParsedLineSignature(digest=digest)


def _channel_secret_bytes(channel_secret: str) -> bytes:
    if not isinstance(channel_secret, str) or not channel_secret:
        raise LineWebhookAdapterError(LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE)
    try:
        encoded = channel_secret.encode("utf-8")
    except UnicodeEncodeError:
        raise LineWebhookAdapterError(
            LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
        ) from None
    if not encoded or len(encoded) > _MAX_CHANNEL_SECRET_BYTES:
        raise LineWebhookAdapterError(LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE)
    return encoded


def verify_line_webhook_signature(
    raw_body: bytes,
    channel_secret: str,
    signature: ParsedLineSignature,
) -> None:
    if not isinstance(raw_body, bytes) or not isinstance(
        signature, ParsedLineSignature
    ):
        raise LineWebhookAdapterError(LineWebhookErrorCode.UNAUTHORIZED)
    expected = hmac.new(
        _channel_secret_bytes(channel_secret),
        raw_body,
        hashlib.sha256,
    ).digest()
    if not hmac.compare_digest(expected, signature.digest):
        raise LineWebhookAdapterError(LineWebhookErrorCode.UNAUTHORIZED)


async def read_bounded_line_webhook_body(
    chunks: AsyncIterable[bytes],
    content_lengths: Sequence[str] = (),
    *,
    max_bytes: int = MAX_LINE_WEBHOOK_BODY_BYTES,
) -> bytes:
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes <= 0:
        raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
    if isinstance(content_lengths, (str, bytes)) or len(content_lengths) > 1:
        raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)

    declared_length: int | None = None
    if content_lengths:
        raw_length = content_lengths[0]
        if not isinstance(raw_length, str) or not _CONTENT_LENGTH_PATTERN.fullmatch(
            raw_length
        ):
            raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
        declared_length = int(raw_length)
        if declared_length > max_bytes:
            raise LineWebhookAdapterError(LineWebhookErrorCode.PAYLOAD_TOO_LARGE)

    body = bytearray()
    try:
        async for chunk in chunks:
            if not isinstance(chunk, bytes):
                raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
            if len(chunk) > max_bytes - len(body):
                raise LineWebhookAdapterError(LineWebhookErrorCode.PAYLOAD_TOO_LARGE)
            body.extend(chunk)
    except LineWebhookAdapterError:
        raise
    except Exception:  # noqa: BLE001 - ASGI stream errors must stay bounded
        raise LineWebhookAdapterError(
            LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
        ) from None

    if declared_length is not None and declared_length != len(body):
        raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
    return bytes(body)


def _reject_duplicate_object_keys(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_non_finite_json_constant(value: str) -> object:
    raise ValueError("non-finite JSON constant")


def _load_strict_json_object(raw_body: bytes) -> dict[str, object]:
    if not isinstance(raw_body, bytes):
        raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
    try:
        decoded = raw_body.decode("utf-8", errors="strict")
        payload = json.loads(
            decoded,
            object_pairs_hook=_reject_duplicate_object_keys,
            parse_constant=_reject_non_finite_json_constant,
        )
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        RecursionError,
        TypeError,
        ValueError,
    ):
        raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST) from None
    if not isinstance(payload, dict):
        raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
    return payload


def _source_event_digest(destination: str, webhook_event_id: str) -> str:
    canonical = json.dumps(
        [
            "message",
            "text",
            destination,
            webhook_event_id,
            ACCOUNT_LINK_COMMAND,
        ],
        ensure_ascii=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(_SOURCE_EVENT_DOMAIN + b"\x00" + canonical).hexdigest()


def _validated_candidates(
    payload: dict[str, object],
    expected_destination: str,
) -> tuple[
    list[_AccountLinkCandidate],
    list[VerifiedLineTextEvent],
    list[str | None],
    int,
]:
    if (
        not isinstance(expected_destination, str)
        or not _LINE_ID_PATTERN.fullmatch(expected_destination)
        or payload.get("destination") != expected_destination
    ):
        raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
    events = payload.get("events")
    if not isinstance(events, list) or len(events) > MAX_LINE_WEBHOOK_EVENTS:
        raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)

    candidates: list[_AccountLinkCandidate] = []
    text_events: list[VerifiedLineTextEvent] = []
    webhook_event_ids: list[str | None] = []
    ignored_events = 0
    for raw_event in events:
        if not isinstance(raw_event, dict):
            raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
        event_type = raw_event.get("type")
        if not isinstance(event_type, str) or not _EVENT_TYPE_PATTERN.fullmatch(
            event_type
        ):
            raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
        if event_type == "message":
            delivery_context = raw_event.get("deliveryContext")
            if not isinstance(delivery_context, dict) or not isinstance(
                delivery_context.get("isRedelivery"), bool
            ):
                raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
            source = raw_event.get("source")
            if not isinstance(source, dict):
                raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
            source_type = source.get("type")
            if source_type in ("group", "room"):
                ignored_events += 1
                continue
            if source_type != "user":
                raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
            line_user_id = source.get("userId")
            if not isinstance(line_user_id, str) or not _LINE_ID_PATTERN.fullmatch(
                line_user_id
            ):
                raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
            message = raw_event.get("message")
            if not isinstance(message, dict):
                raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
            message_type = message.get("type")
            if not isinstance(message_type, str) or not _EVENT_TYPE_PATTERN.fullmatch(
                message_type
            ):
                raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
            if message_type != "text":
                ignored_events += 1
                continue
            reply_token = raw_event.get("replyToken")
            question = message.get("text")
            if (
                not isinstance(reply_token, str)
                or not reply_token
                or len(reply_token) > 255
                or not isinstance(question, str)
            ):
                raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
            normalized_question = question.strip()
            if not normalized_question or len(normalized_question) > 250:
                raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
            if delivery_context["isRedelivery"]:
                ignored_events += 1
                continue
            is_account_link_command = question == ACCOUNT_LINK_COMMAND
            webhook_event_id: str | None = None
            if is_account_link_command:
                webhook_event_id = raw_event.get("webhookEventId")
                if (
                    not isinstance(webhook_event_id, str)
                    or not webhook_event_id
                    or len(webhook_event_id) > _MAX_WEBHOOK_EVENT_ID_LENGTH
                ):
                    raise LineWebhookAdapterError(
                        LineWebhookErrorCode.INVALID_REQUEST
                    )
            text_event = VerifiedLineTextEvent(
                line_user_id=line_user_id,
                reply_token=reply_token,
                question=normalized_question,
                is_account_link_command=is_account_link_command,
            )
            text_events.append(text_event)
            webhook_event_ids.append(webhook_event_id)
            continue
        if event_type != "accountLink":
            ignored_events += 1
            continue

        link = raw_event.get("link")
        if not isinstance(link, dict):
            raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
        result = link.get("result")
        raw_nonce = link.get("nonce")
        if (
            result not in ("ok", "failed")
            or not isinstance(raw_nonce, str)
            or not _NONCE_PATTERN.fullmatch(raw_nonce)
        ):
            raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)

        line_user_id: str | None = None
        reply_token: str | None = None
        if result == "ok":
            source = raw_event.get("source")
            if not isinstance(source, dict) or source.get("type") != "user":
                raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
            candidate_user_id = source.get("userId")
            if not isinstance(candidate_user_id, str) or not _LINE_ID_PATTERN.fullmatch(
                candidate_user_id
            ):
                raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
            line_user_id = candidate_user_id
            candidate_reply_token = raw_event.get("replyToken")
            if (
                isinstance(candidate_reply_token, str)
                and 1 <= len(candidate_reply_token) <= 255
            ):
                reply_token = candidate_reply_token

        candidates.append(
            _AccountLinkCandidate(
                result=result,
                raw_nonce=raw_nonce,
                line_user_id=line_user_id,
                reply_token=reply_token,
            )
        )
    return candidates, text_events, webhook_event_ids, ignored_events


def _parse_line_webhook_payload(
    raw_body: bytes,
    expected_destination: str,
    *,
    trace_id_factory: Callable[[], str],
) -> _ParsedLineWebhookPayload:
    payload = _load_strict_json_object(raw_body)
    candidates, text_events, webhook_event_ids, ignored_events = (
        _validated_candidates(
            payload,
            expected_destination,
        )
    )
    mapped: list[_VerifiedLineAccountLinkWebhookEvent] = []
    try:
        for candidate in candidates:
            trace_id = trace_id_factory()
            if not isinstance(trace_id, str) or not _TRACE_ID_PATTERN.fullmatch(
                trace_id
            ):
                raise LineWebhookAdapterError(
                    LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
                )
            mapped.append(
                _VerifiedLineAccountLinkWebhookEvent(
                    product_event=VerifiedLineAccountLinkEvent(
                        destination=expected_destination,
                        result=candidate.result,
                        raw_nonce=candidate.raw_nonce,
                        line_user_id=candidate.line_user_id,
                        trace_id=trace_id,
                    ),
                    reply_token=candidate.reply_token,
                )
            )
    except LineWebhookAdapterError:
        raise
    except LineAccountLinkError:
        raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST) from None
    except Exception:  # noqa: BLE001 - injected trace source is a runtime boundary
        raise LineWebhookAdapterError(
            LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
        ) from None
    return _ParsedLineWebhookPayload(
        account_link_events=tuple(mapped),
        text_events=tuple(text_events),
        webhook_event_ids=tuple(webhook_event_ids),
        ignored_events=ignored_events,
    )


def parse_line_webhook_payload(
    raw_body: bytes,
    expected_destination: str,
    *,
    trace_id_factory: Callable[[], str] = _default_trace_id,
) -> tuple[VerifiedLineAccountLinkEvent, ...]:
    parsed = _parse_line_webhook_payload(
        raw_body,
        expected_destination,
        trace_id_factory=trace_id_factory,
    ).account_link_events
    return tuple(event.product_event for event in parsed)


def _normalized_binding_id(value: object) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str) or len(value) != 36:
        raise LineWebhookAdapterError(LineWebhookErrorCode.UNAVAILABLE)
    try:
        normalized = uuid.UUID(value)
    except (ValueError, AttributeError):
        raise LineWebhookAdapterError(LineWebhookErrorCode.UNAVAILABLE) from None
    if str(normalized) != value.lower():
        raise LineWebhookAdapterError(LineWebhookErrorCode.UNAVAILABLE)
    return normalized


def _rollback_without_leaking(db: Session) -> bool:
    try:
        db.rollback()
    except Exception:  # noqa: BLE001 - rollback detail can contain database secrets
        return False
    return True


class LineWebhookAdapter:
    def __init__(
        self,
        *,
        secret_store: SecretStore,
        account_link_service: _AccountLinkCompleter | None = None,
        account_link_initiator: _LineAccountLinkInitiator | None = None,
        account_link_success_replier: _AccountLinkSuccessReplier | None = None,
        message_processor: _LineMessageProcessor | None = None,
        trace_id_factory: Callable[[], str] = _default_trace_id,
    ) -> None:
        self._secret_store = secret_store
        self._account_link_service = (
            account_link_service
            if account_link_service is not None
            else LineAccountLinkService()
        )
        self._account_link_initiator = account_link_initiator
        self._account_link_success_replier = account_link_success_replier
        self._message_processor = message_processor
        self._trace_id_factory = trace_id_factory

    def _resolve_and_verify_binding(
        self,
        db: Session,
        binding_id: uuid.UUID,
        raw_body: bytes,
        signature: ParsedLineSignature,
    ) -> _VerifiedLineWebhookBinding:
        channel_secret_record = secret_records.alias("line_webhook_channel_secret")
        access_token_record = secret_records.alias("line_webhook_access_token")
        try:
            db.rollback()
            binding = db.scalar(
                select(LineChannelBinding)
                .join(Tenant, Tenant.tenant_id == LineChannelBinding.tenant_id)
                .join(
                    channel_secret_record,
                    and_(
                        channel_secret_record.c.tenant_id == LineChannelBinding.tenant_id,
                        channel_secret_record.c.secret_id
                        == LineChannelBinding.channel_secret_ref,
                    ),
                )
                .join(
                    access_token_record,
                    and_(
                        access_token_record.c.tenant_id == LineChannelBinding.tenant_id,
                        access_token_record.c.secret_id
                        == LineChannelBinding.channel_access_token_ref,
                    ),
                )
                .where(
                    LineChannelBinding.binding_id == binding_id,
                    LineChannelBinding.status.in_(("PROVISIONING", "ACTIVE")),
                    Tenant.status == "ACTIVE",
                    LineChannelBinding.channel_secret_ref
                    != LineChannelBinding.channel_access_token_ref,
                    channel_secret_record.c.status == "ACTIVE",
                    channel_secret_record.c.secret_type == _LINE_CHANNEL_SECRET_TYPE,
                    access_token_record.c.status == "ACTIVE",
                    access_token_record.c.secret_type
                    == _LINE_CHANNEL_ACCESS_TOKEN_TYPE,
                )
                .with_for_update()
            )
        except Exception:  # noqa: BLE001 - database boundary maps to one safe error
            _rollback_without_leaking(db)
            raise LineWebhookAdapterError(
                LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
            ) from None

        if binding is None or binding.channel_secret_ref is None:
            if not _rollback_without_leaking(db):
                raise LineWebhookAdapterError(
                    LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
                )
            raise LineWebhookAdapterError(LineWebhookErrorCode.UNAVAILABLE)

        tenant_id = binding.tenant_id
        resolved_binding_id = binding.binding_id
        line_provider_id = binding.line_provider_id
        destination = binding.line_destination
        binding_status = binding.status
        secret_ref = binding.channel_secret_ref
        access_token_ref = binding.channel_access_token_ref
        try:
            channel_secret = self._secret_store.read(db, tenant_id, secret_ref)
        except Exception:  # noqa: BLE001 - SecretStore is a replaceable backend boundary
            _rollback_without_leaking(db)
            raise LineWebhookAdapterError(
                LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
            ) from None

        try:
            verify_line_webhook_signature(
                raw_body,
                channel_secret,
                signature,
            )
        except LineWebhookAdapterError:
            if not _rollback_without_leaking(db):
                raise LineWebhookAdapterError(
                    LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
                ) from None
            raise
        except Exception:  # noqa: BLE001 - crypto/runtime failure must release row locks
            _rollback_without_leaking(db)
            raise LineWebhookAdapterError(
                LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
            ) from None

        if not _rollback_without_leaking(db):
            raise LineWebhookAdapterError(LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE)
        return _VerifiedLineWebhookBinding(
            tenant_id=tenant_id,
            binding_id=resolved_binding_id,
            line_provider_id=line_provider_id,
            destination=destination,
            status=binding_status,
            channel_secret_ref=secret_ref,
            channel_access_token_ref=access_token_ref,
        )

    def _activate_provisioning(
        self,
        db: Session,
        resolved: _VerifiedLineWebhookBinding,
        raw_body: bytes,
        signature: ParsedLineSignature,
    ) -> None:
        channel_secret_record = secret_records.alias("line_activation_channel_secret")
        access_token_record = secret_records.alias("line_activation_access_token")
        try:
            binding = db.scalar(
                select(LineChannelBinding)
                .join(Tenant, Tenant.tenant_id == LineChannelBinding.tenant_id)
                .join(
                    channel_secret_record,
                    and_(
                        channel_secret_record.c.tenant_id == LineChannelBinding.tenant_id,
                        channel_secret_record.c.secret_id
                        == LineChannelBinding.channel_secret_ref,
                    ),
                )
                .join(
                    access_token_record,
                    and_(
                        access_token_record.c.tenant_id == LineChannelBinding.tenant_id,
                        access_token_record.c.secret_id
                        == LineChannelBinding.channel_access_token_ref,
                    ),
                )
                .where(
                    LineChannelBinding.tenant_id == resolved.tenant_id,
                    LineChannelBinding.binding_id == resolved.binding_id,
                    LineChannelBinding.line_provider_id == resolved.line_provider_id,
                    LineChannelBinding.line_destination == resolved.destination,
                    LineChannelBinding.channel_secret_ref
                    == resolved.channel_secret_ref,
                    LineChannelBinding.channel_access_token_ref
                    == resolved.channel_access_token_ref,
                    LineChannelBinding.status.in_(("PROVISIONING", "ACTIVE")),
                    Tenant.status == "ACTIVE",
                    LineChannelBinding.channel_secret_ref
                    != LineChannelBinding.channel_access_token_ref,
                    channel_secret_record.c.status == "ACTIVE",
                    channel_secret_record.c.secret_type == _LINE_CHANNEL_SECRET_TYPE,
                    access_token_record.c.status == "ACTIVE",
                    access_token_record.c.secret_type
                    == _LINE_CHANNEL_ACCESS_TOKEN_TYPE,
                )
                .with_for_update()
            )
            if binding is None:
                raise LineWebhookAdapterError(LineWebhookErrorCode.UNAVAILABLE)
            channel_secret = self._secret_store.read(
                db,
                binding.tenant_id,
                binding.channel_secret_ref,
            )
            verify_line_webhook_signature(raw_body, channel_secret, signature)
            if binding.status == "ACTIVE":
                db.rollback()
                return
            now = datetime.now(timezone.utc)
            binding.status = "ACTIVE"
            binding.last_validated_at = now
            binding.updated_at = now
            db.add(
                Event(
                    event_type="line_channel.webhook_validated",
                    tenant_id=binding.tenant_id,
                    actor_type="SYSTEM",
                    source="gateway.line_webhook",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="line_channel_binding",
                    resource_id=str(binding.binding_id),
                    payload={"result": "ACTIVE"},
                )
            )
            db.commit()
        except LineWebhookAdapterError:
            _rollback_without_leaking(db)
            raise
        except Exception:
            _rollback_without_leaking(db)
            raise LineWebhookAdapterError(
                LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
            ) from None

    def process(
        self,
        db: Session,
        *,
        binding_id: object,
        raw_body: bytes,
        signature: ParsedLineSignature,
    ) -> LineWebhookReceipt:
        if not isinstance(raw_body, bytes):
            raise LineWebhookAdapterError(LineWebhookErrorCode.INVALID_REQUEST)
        if len(raw_body) > MAX_LINE_WEBHOOK_BODY_BYTES:
            raise LineWebhookAdapterError(LineWebhookErrorCode.PAYLOAD_TOO_LARGE)
        if not isinstance(signature, ParsedLineSignature):
            raise LineWebhookAdapterError(LineWebhookErrorCode.UNAUTHORIZED)

        normalized_binding_id = _normalized_binding_id(binding_id)
        resolved = self._resolve_and_verify_binding(
            db,
            normalized_binding_id,
            raw_body,
            signature,
        )
        parsed = _parse_line_webhook_payload(
            raw_body,
            resolved.destination,
            trace_id_factory=self._trace_id_factory,
        )
        if resolved.status == "PROVISIONING":
            self._activate_provisioning(db, resolved, raw_body, signature)
            return LineWebhookReceipt(
                processed_account_links=0,
                ignored_events=len(parsed.account_link_events)
                + len(parsed.text_events)
                + parsed.ignored_events,
                processed_messages=0,
            )

        processed_messages = 0
        ignored_events = parsed.ignored_events
        for event, webhook_event_id in zip(
            parsed.text_events,
            parsed.webhook_event_ids,
            strict=True,
        ):
            if event.is_account_link_command:
                if self._account_link_initiator is None:
                    raise LineWebhookAdapterError(
                        LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
                    )
                try:
                    if webhook_event_id is None:
                        raise LineWebhookAdapterError(
                            LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
                        )
                    object.__setattr__(
                        event,
                        "source_event_digest",
                        _source_event_digest(
                            resolved.destination,
                            webhook_event_id,
                        ),
                    )
                    did_initiate = self._account_link_initiator.process(
                        db,
                        tenant_id=resolved.tenant_id,
                        binding_id=resolved.binding_id,
                        line_provider_id=resolved.line_provider_id,
                        event=event,
                    )
                except Exception:  # noqa: BLE001 - Product boundary stays secret-safe
                    _rollback_without_leaking(db)
                    raise LineWebhookAdapterError(
                        LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
                    ) from None
                if did_initiate is True:
                    processed_messages += 1
                    continue
                if did_initiate is not False:
                    _rollback_without_leaking(db)
                    raise LineWebhookAdapterError(
                        LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
                    )
            if self._message_processor is None:
                ignored_events += 1
                continue
            try:
                did_process = self._message_processor.process(
                    db,
                    tenant_id=resolved.tenant_id,
                    binding_id=resolved.binding_id,
                    line_provider_id=resolved.line_provider_id,
                    event=event,
                )
            except Exception:  # noqa: BLE001 - Product boundary stays secret-safe
                _rollback_without_leaking(db)
                raise LineWebhookAdapterError(
                    LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
                ) from None
            if did_process is True:
                processed_messages += 1
            elif did_process is False:
                ignored_events += 1
            else:
                _rollback_without_leaking(db)
                raise LineWebhookAdapterError(
                    LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
                )

        processed = 0
        acknowledged_codes = {
            LineAccountLinkErrorCode.INVALID_OR_REPLAYED,
            LineAccountLinkErrorCode.EXPIRED,
            LineAccountLinkErrorCode.SUBJECT_CONFLICT,
            LineAccountLinkErrorCode.INACTIVE_CONTEXT,
        }
        for webhook_event in parsed.account_link_events:
            try:
                completion = self._account_link_service.complete(
                    db,
                    event=webhook_event.product_event,
                )
            except LineAccountLinkError as exc:
                if exc.code in acknowledged_codes:
                    processed += 1
                    continue
                raise LineWebhookAdapterError(
                    LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
                ) from None
            except Exception:  # noqa: BLE001 - Product boundary must not leak details
                _rollback_without_leaking(db)
                raise LineWebhookAdapterError(
                    LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
                ) from None
            if (
                completion.status == LineAccountLinkCompletionStatus.LINKED
                and completion.idempotent is False
                and completion.linked_account_display_name is not None
                and webhook_event.reply_token is not None
                and self._account_link_success_replier is not None
            ):
                try:
                    self._account_link_success_replier.reply_account_link_success(
                        db,
                        tenant_id=resolved.tenant_id,
                        binding_id=resolved.binding_id,
                        reply_token=webhook_event.reply_token,
                        account_display_name=completion.linked_account_display_name,
                    )
                except LineMessagingError:
                    pass
                except Exception:  # noqa: BLE001 - Product boundary stays secret-safe
                    _rollback_without_leaking(db)
                    raise LineWebhookAdapterError(
                        LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
                    ) from None
            processed += 1

        return LineWebhookReceipt(
            processed_account_links=processed,
            ignored_events=ignored_events,
            processed_messages=processed_messages,
        )
