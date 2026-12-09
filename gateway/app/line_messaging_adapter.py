from __future__ import annotations

import asyncio
import re
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum

from linebot.v3.messaging import (
    ApiClient,
    ButtonsTemplate,
    Configuration,
    MessagingApi,
    PushMessageRequest,
    ReplyMessageRequest,
    TextMessage,
    TemplateMessage,
    URIAction,
)
from linebot.v3.messaging.exceptions import ApiException
from sqlalchemy import and_, select
from sqlalchemy.orm import Session
from urllib3 import exceptions as urllib3_exceptions

from app.answer_contract import AnswerStatus
from app.conversation_persistence import PersistedCitation, PersistedTurn
from app.models import LineChannelBinding, Tenant, secret_records
from app.secret_store import SecretStore, SecretStoreError

_ACCESS_TOKEN_TYPE = "LINE_CHANNEL_ACCESS_TOKEN"
_MAX_TEXT_UTF16_UNITS = 5_000
_LINE_DESTINATION_PATTERN = re.compile(r"^U[0-9a-f]{32}$")
_LINE_USER_PATTERN = _LINE_DESTINATION_PATTERN
_ACCOUNT_LINK_REQUIRED_TEXT = (
    "LINE 帳號尚未連結，請傳送「連結帳號」後依指示完成連結。"
)


@dataclass(frozen=True, slots=True, repr=False)
class ReminderLinePushRequest:
    tenant_id: uuid.UUID
    binding_id: uuid.UUID
    line_provider_id: str
    line_channel_id: str
    channel_access_token_ref: uuid.UUID
    expected_credential_metadata_marker: datetime
    line_subject: str
    body: str
    retry_key: uuid.UUID


class ReminderLinePushKind(StrEnum):
    ACCEPTED = "ACCEPTED"
    ALREADY_ACCEPTED = "ALREADY_ACCEPTED"
    UNKNOWN_TRANSIENT = "UNKNOWN_TRANSIENT"
    INPUT_REJECTED = "INPUT_REJECTED"
    CREDENTIAL_REJECTED = "CREDENTIAL_REJECTED"
    PERMISSION_REJECTED = "PERMISSION_REJECTED"
    PROVIDER_REJECTED = "PROVIDER_REJECTED"


@dataclass(frozen=True, slots=True)
class ReminderLinePushResult:
    kind: ReminderLinePushKind
    http_status: int | None = None
    request_id: str | None = None
    accepted_request_id: str | None = None
    reason: str | None = None


class ReminderLinePushUnexpectedError(RuntimeError):
    """Safe, loud boundary for unexpected SDK/programming failures."""

    def __init__(self, exception_type: str) -> None:
        self.exception_type = exception_type
        super().__init__(f"Unexpected Reminder LINE Push failure: {exception_type}")


def _safe_line_request_id(headers: object, name: str) -> str | None:
    items = getattr(headers, "items", None)
    if not callable(items):
        return None
    for header, value in items():
        if not isinstance(header, str) or header.lower() != name or not isinstance(value, str):
            continue
        try:
            parsed = uuid.UUID(value)
        except ValueError:
            continue
        if str(parsed) == value.lower():
            return str(parsed)
    return None


def _reminder_provider_result(status: int, headers: object) -> ReminderLinePushResult:
    request_id = _safe_line_request_id(headers, "x-line-request-id")
    if 200 <= status <= 299:
        return ReminderLinePushResult(ReminderLinePushKind.ACCEPTED, status, request_id)
    if status == 409:
        accepted_id = _safe_line_request_id(headers, "x-line-accepted-request-id")
        if accepted_id is not None:
            return ReminderLinePushResult(
                ReminderLinePushKind.ALREADY_ACCEPTED, status, request_id, accepted_id,
            )
        return ReminderLinePushResult(
            ReminderLinePushKind.PROVIDER_REJECTED, status, request_id,
            reason="MISSING_ACCEPTANCE_EVIDENCE",
        )
    if status in (500, 502, 503, 504):
        return ReminderLinePushResult(
            ReminderLinePushKind.UNKNOWN_TRANSIENT, status, request_id,
            reason="PROVIDER_5XX",
        )
    if status in (400, 422):
        kind = ReminderLinePushKind.INPUT_REJECTED
    elif status == 401:
        kind = ReminderLinePushKind.CREDENTIAL_REJECTED
    elif status == 403:
        kind = ReminderLinePushKind.PERMISSION_REJECTED
    else:
        kind = ReminderLinePushKind.PROVIDER_REJECTED
    return ReminderLinePushResult(kind, status, request_id, reason="PROVIDER_REJECTION")


@dataclass(frozen=True, slots=True)
class IssuedLineLinkToken:
    value: str = field(repr=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.value, str)
            or not 1 <= len(self.value) <= 512
            or any(ord(character) < 0x21 or ord(character) > 0x7E for character in self.value)
        ):
            raise LineMessagingError

    def __repr__(self) -> str:
        return "IssuedLineLinkToken(<redacted>)"


class LineProviderOutcome(StrEnum):
    ISSUED = "ISSUED"
    REJECTED_NO_SIDE_EFFECT = "REJECTED_NO_SIDE_EFFECT"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class LineProviderOutcomeResult:
    outcome: LineProviderOutcome
    request_started_at: datetime | None = None
    response_received_at: datetime | None = None
    token: IssuedLineLinkToken | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.outcome is LineProviderOutcome.ISSUED:
            if (
                self.token is None
                or self.request_started_at is None
                or self.response_received_at is None
            ):
                raise LineMessagingError
            return
        if (
            self.outcome not in {
                LineProviderOutcome.REJECTED_NO_SIDE_EFFECT,
                LineProviderOutcome.UNKNOWN,
            }
            or self.token is not None
            or self.request_started_at is not None
            or self.response_received_at is not None
        ):
            raise LineMessagingError


class LineBotInfoErrorCode(StrEnum):
    UNAUTHORIZED = "UNAUTHORIZED"
    UNAVAILABLE = "UNAVAILABLE"
    INVALID_RESPONSE = "INVALID_RESPONSE"


class LineBotInfoValidationError(RuntimeError):
    def __init__(self, code: LineBotInfoErrorCode) -> None:
        self.code = code
        super().__init__("LINE channel validation failed.")

    def __repr__(self) -> str:
        return f"LineBotInfoValidationError({self.code.value})"


def validate_line_channel_access_token(channel_access_token: str) -> str:
    """Validate one access token with LINE's read-only bot-info endpoint."""
    if not isinstance(channel_access_token, str) or not channel_access_token:
        raise LineBotInfoValidationError(LineBotInfoErrorCode.UNAUTHORIZED)
    try:
        configuration = Configuration(access_token=channel_access_token)
        with ApiClient(configuration) as api_client:
            bot_info = MessagingApi(api_client).get_bot_info(
                _request_timeout=(3.0, 5.0)
            )
    except Exception as exc:  # noqa: BLE001 - SDK exceptions may contain credentials
        status = getattr(exc, "status", None)
        code = (
            LineBotInfoErrorCode.UNAUTHORIZED
            if status in {401, 403}
            else LineBotInfoErrorCode.UNAVAILABLE
        )
        raise LineBotInfoValidationError(code) from None
    destination = getattr(bot_info, "user_id", None)
    if not isinstance(destination, str) or _LINE_DESTINATION_PATTERN.fullmatch(destination) is None:
        raise LineBotInfoValidationError(LineBotInfoErrorCode.INVALID_RESPONSE)
    return destination


class LineMessagingError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("LINE reply is temporarily unavailable.")

    def __repr__(self) -> str:
        return "LineMessagingError()"


def _truncate_utf16(value: str, max_units: int = _MAX_TEXT_UTF16_UNITS) -> str:
    if not isinstance(value, str) or not value:
        raise LineMessagingError
    encoded = value.encode("utf-16-le")
    if len(encoded) <= max_units * 2:
        return value
    suffix = "…"
    budget = (max_units * 2) - len(suffix.encode("utf-16-le"))
    truncated = encoded[:budget]
    while truncated:
        try:
            return truncated.decode("utf-16-le") + suffix
        except UnicodeDecodeError:
            truncated = truncated[:-2]
    return suffix


def _render_account_link_success(account_display_name: str) -> str:
    if not isinstance(account_display_name, str):
        raise LineMessagingError
    normalized = " ".join(unicodedata.normalize("NFC", account_display_name).split())
    if (
        not 1 <= len(normalized) <= 200
        or any(
            unicodedata.category(character) in {"Cc", "Cf", "Cs"}
            for character in normalized
        )
    ):
        raise LineMessagingError
    escaped = (
        normalized.replace("\\", "\\\\")
        .replace("「", "\\「")
        .replace("」", "\\」")
    )
    return (
        f"LINE 帳號已連結至 AI Box 帳號「{escaped}」。"
        "現在可以直接詢問公司資料。"
    )


def _citation_text(citation: PersistedCitation, ordinal: int) -> str:
    title = citation.display_snapshot.get("document_title")
    if not isinstance(title, str) or not title.strip():
        title = "文件"
    locator = citation.locator
    kind = locator.get("kind")
    if kind == "pdf" and isinstance(locator.get("page"), int):
        location = f"第 {locator['page']} 頁"
    elif kind == "pptx" and isinstance(locator.get("slide"), int):
        location = f"投影片 {locator['slide']}"
    elif kind == "docx" and isinstance(locator.get("heading_path"), (list, tuple)):
        headings = [
            heading.strip()
            for heading in locator["heading_path"]
            if isinstance(heading, str) and heading.strip()
        ]
        location = " > ".join(headings) or "文件內文"
    elif kind == "xlsx" and isinstance(locator.get("sheet"), str):
        location = locator["sheet"]
    else:
        location = "文件內文"
    return f"[{ordinal}] {title.strip()} — {location}"


def _render_messages(turn: PersistedTurn) -> list[TextMessage]:
    if not isinstance(turn, PersistedTurn):
        raise LineMessagingError
    messages = [TextMessage(text=_truncate_utf16(turn.message.content))]
    if turn.message.answer_status in (AnswerStatus.ANSWERED, AnswerStatus.PARTIAL):
        citations = "\n".join(
            _citation_text(citation, ordinal)
            for ordinal, citation in enumerate(turn.citations, start=1)
        )
        if citations:
            messages.append(TextMessage(text=_truncate_utf16("資料來源\n" + citations)))
    return messages


def _require_closed_transaction(db: Session) -> None:
    try:
        db.rollback()
        if db.in_transaction():
            raise LineMessagingError
    except LineMessagingError:
        raise
    except Exception:
        raise LineMessagingError from None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _trusted_utc(value: object) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() != timedelta(0)
    ):
        raise LineMessagingError
    return value.astimezone(timezone.utc)


class LineMessagingAdapter:
    def __init__(
        self,
        *,
        secret_store: SecretStore,
        clock: Callable[[], datetime] = _utcnow,
        credential_session_factory: Callable[[], Session] | None = None,
    ) -> None:
        self._secret_store = secret_store
        self._clock = clock
        self._credential_session_factory = credential_session_factory

    def push_reminder(self, request: ReminderLinePushRequest) -> ReminderLinePushResult:
        """Push one already-authorized Reminder request without owning Product state."""
        if (
            not isinstance(request, ReminderLinePushRequest)
            or not isinstance(request.tenant_id, uuid.UUID)
            or not isinstance(request.binding_id, uuid.UUID)
            or not isinstance(request.line_provider_id, str)
            or not 1 <= len(request.line_provider_id.strip()) <= 255
            or not isinstance(request.line_channel_id, str)
            or not 1 <= len(request.line_channel_id.strip()) <= 255
            or not isinstance(request.channel_access_token_ref, uuid.UUID)
            or not isinstance(request.expected_credential_metadata_marker, datetime)
            or request.expected_credential_metadata_marker.utcoffset() is None
            or not isinstance(request.retry_key, uuid.UUID)
            or not isinstance(request.line_subject, str)
            or _LINE_USER_PATTERN.fullmatch(request.line_subject) is None
            or not isinstance(request.body, str)
            or not request.body.strip()
        ):
            return ReminderLinePushResult(
                kind=ReminderLinePushKind.INPUT_REJECTED,
                reason="INVALID_REQUEST",
            )
        try:
            body_units = len(request.body.encode("utf-16-le")) // 2
        except UnicodeEncodeError:
            body_units = 0
        if body_units > _MAX_TEXT_UTF16_UNITS or body_units == 0:
            return ReminderLinePushResult(
                kind=ReminderLinePushKind.INPUT_REJECTED,
                reason="INVALID_REQUEST",
            )
        if self._credential_session_factory is None:
            raise ReminderLinePushUnexpectedError("CredentialSessionFactoryMissing")
        try:
            db = self._credential_session_factory()
            try:
                tenant = db.get(Tenant, request.tenant_id)
                binding = db.scalar(select(LineChannelBinding).where(
                    LineChannelBinding.tenant_id == request.tenant_id,
                    LineChannelBinding.binding_id == request.binding_id,
                ).with_for_update())
                if (
                    tenant is None or tenant.status != "ACTIVE"
                    or binding is None
                    or binding.tenant_id != request.tenant_id
                    or binding.binding_id != request.binding_id
                    or binding.status != "ACTIVE"
                ):
                    return ReminderLinePushResult(
                        ReminderLinePushKind.PERMISSION_REJECTED,
                        reason="BINDING_NOT_ACTIVE",
                    )
                if not isinstance(binding.channel_access_token_ref, uuid.UUID):
                    return ReminderLinePushResult(
                        ReminderLinePushKind.CREDENTIAL_REJECTED,
                        reason="CREDENTIAL_NOT_ACTIVE",
                    )
                if (
                    binding.line_provider_id != request.line_provider_id
                    or binding.line_channel_id != request.line_channel_id
                    or binding.channel_access_token_ref != request.channel_access_token_ref
                ):
                    return ReminderLinePushResult(
                        ReminderLinePushKind.PERMISSION_REJECTED,
                        reason="BINDING_CHANGED",
                    )
                credential_marker = db.scalar(select(secret_records.c.updated_at).where(
                    secret_records.c.tenant_id == request.tenant_id,
                    secret_records.c.secret_id == request.channel_access_token_ref,
                    secret_records.c.status == "ACTIVE",
                    secret_records.c.secret_type == _ACCESS_TOKEN_TYPE,
                ).with_for_update())
                if credential_marker is None:
                    return ReminderLinePushResult(
                        ReminderLinePushKind.CREDENTIAL_REJECTED,
                        reason="CREDENTIAL_NOT_ACTIVE",
                    )
                if credential_marker != request.expected_credential_metadata_marker:
                    return ReminderLinePushResult(
                        ReminderLinePushKind.CREDENTIAL_REJECTED,
                        reason="CREDENTIAL_CHANGED",
                    )
                access_token = self._secret_store.read(
                    db, request.tenant_id, request.channel_access_token_ref,
                )
                if not isinstance(access_token, str) or not access_token:
                    return ReminderLinePushResult(
                        ReminderLinePushKind.CREDENTIAL_REJECTED,
                        reason="CREDENTIAL_NOT_ACTIVE",
                    )
            finally:
                try:
                    db.rollback()
                finally:
                    db.close()
        except SecretStoreError:
            return ReminderLinePushResult(
                ReminderLinePushKind.CREDENTIAL_REJECTED,
                reason="CREDENTIAL_NOT_ACTIVE",
            )
        except Exception as exc:
            raise ReminderLinePushUnexpectedError(type(exc).__name__) from None
        try:
            configuration = Configuration(access_token=access_token)
            configuration.retries = False
            push = PushMessageRequest(
                to=request.line_subject,
                messages=[TextMessage(text=request.body)],
            )
            with ApiClient(configuration) as api_client:
                response = MessagingApi(api_client).push_message_with_http_info(
                    push,
                    x_line_retry_key=str(request.retry_key),
                    _request_timeout=(3.0, 5.0),
                )
            return _reminder_provider_result(response.status_code, response.headers)
        except ApiException as exc:
            if type(exc.status) is not int or not 100 <= exc.status <= 599:
                raise ReminderLinePushUnexpectedError("ApiExceptionWithoutHttpStatus") from None
            return _reminder_provider_result(exc.status, exc.headers)
        except urllib3_exceptions.MaxRetryError as exc:
            if not isinstance(exc.reason, (
                urllib3_exceptions.TimeoutError,
                urllib3_exceptions.NewConnectionError,
                urllib3_exceptions.ProtocolError,
            )):
                raise ReminderLinePushUnexpectedError("MaxRetryError") from None
            return ReminderLinePushResult(
                ReminderLinePushKind.UNKNOWN_TRANSIENT,
                reason="TRANSPORT_UNCERTAIN",
            )
        except (urllib3_exceptions.TimeoutError, urllib3_exceptions.NewConnectionError,
                urllib3_exceptions.ProtocolError, TimeoutError, ConnectionError):
            return ReminderLinePushResult(
                ReminderLinePushKind.UNKNOWN_TRANSIENT,
                reason="TRANSPORT_UNCERTAIN",
            )
        except Exception as exc:
            raise ReminderLinePushUnexpectedError(type(exc).__name__) from None

    def _access_token(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
    ) -> str:
        try:
            db.rollback()
            binding = db.scalar(
                select(LineChannelBinding)
                .join(Tenant, Tenant.tenant_id == LineChannelBinding.tenant_id)
                .join(
                    secret_records,
                    and_(
                        secret_records.c.tenant_id == LineChannelBinding.tenant_id,
                        secret_records.c.secret_id
                        == LineChannelBinding.channel_access_token_ref,
                    ),
                )
                .where(
                    LineChannelBinding.tenant_id == tenant_id,
                    LineChannelBinding.binding_id == binding_id,
                    LineChannelBinding.status == "ACTIVE",
                    Tenant.status == "ACTIVE",
                    secret_records.c.status == "ACTIVE",
                    secret_records.c.secret_type == _ACCESS_TOKEN_TYPE,
                )
                .limit(1)
            )
            if binding is None or binding.channel_access_token_ref is None:
                raise LineMessagingError
            token = self._secret_store.read(
                db,
                tenant_id,
                binding.channel_access_token_ref,
            )
            if not isinstance(token, str) or not token:
                raise LineMessagingError
            return token
        except LineMessagingError:
            raise
        except Exception:
            raise LineMessagingError from None
        finally:
            _require_closed_transaction(db)

    def reply(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        reply_token: str,
        turn: PersistedTurn,
    ) -> None:
        if (
            not isinstance(tenant_id, uuid.UUID)
            or not isinstance(binding_id, uuid.UUID)
            or not isinstance(reply_token, str)
            or not reply_token
            or len(reply_token) > 255
        ):
            raise LineMessagingError
        access_token = self._access_token(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
        )
        messages = _render_messages(turn)
        request = ReplyMessageRequest(replyToken=reply_token, messages=messages)
        try:
            configuration = Configuration(access_token=access_token)
            with ApiClient(configuration) as api_client:
                MessagingApi(api_client).reply_message_with_http_info(request)
        except Exception:
            raise LineMessagingError from None

    def issue_account_link_token(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        line_user_id: str,
    ) -> IssuedLineLinkToken:
        if (
            not isinstance(line_user_id, str)
            or _LINE_USER_PATTERN.fullmatch(line_user_id) is None
        ):
            raise LineMessagingError
        access_token = self._access_token(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
        )
        try:
            configuration = Configuration(access_token=access_token)
            with ApiClient(configuration) as api_client:
                response = MessagingApi(api_client).issue_link_token(
                    line_user_id,
                    _request_timeout=(3.0, 5.0),
                )
            return IssuedLineLinkToken(response.link_token)
        except LineMessagingError:
            raise
        except Exception:
            raise LineMessagingError from None

    def issue_account_link_token_v2(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        line_user_id: str,
        reservation_at: datetime,
    ) -> LineProviderOutcomeResult:
        try:
            if (
                not isinstance(tenant_id, uuid.UUID)
                or not isinstance(binding_id, uuid.UUID)
                or not isinstance(line_user_id, str)
                or _LINE_USER_PATTERN.fullmatch(line_user_id) is None
            ):
                raise LineMessagingError
            reservation = _trusted_utc(reservation_at)
            access_token = self._access_token(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
            )
            configuration = Configuration(access_token=access_token)
        except (Exception, asyncio.CancelledError):
            return LineProviderOutcomeResult(
                outcome=LineProviderOutcome.REJECTED_NO_SIDE_EFFECT
            )

        call_entered = False
        try:
            with ApiClient(configuration) as api_client:
                messaging_api = MessagingApi(api_client)
                request_started_at = _trusted_utc(self._clock())
                if not (
                    reservation
                    <= request_started_at
                    < reservation + timedelta(seconds=5)
                ):
                    return LineProviderOutcomeResult(
                        outcome=LineProviderOutcome.REJECTED_NO_SIDE_EFFECT
                    )
                call_entered = True
                response = messaging_api.issue_link_token(
                    line_user_id,
                    _request_timeout=(3.0, 5.0),
                )
                response_received_at = _trusted_utc(self._clock())
        except (Exception, asyncio.CancelledError):
            return LineProviderOutcomeResult(
                outcome=(
                    LineProviderOutcome.UNKNOWN
                    if call_entered
                    else LineProviderOutcome.REJECTED_NO_SIDE_EFFECT
                )
            )

        if not (
            request_started_at
            <= response_received_at
            < reservation + timedelta(seconds=8)
        ):
            return LineProviderOutcomeResult(
                outcome=LineProviderOutcome.UNKNOWN
            )
        try:
            token = IssuedLineLinkToken(response.link_token)
        except Exception:
            return LineProviderOutcomeResult(
                outcome=LineProviderOutcome.UNKNOWN
            )
        return LineProviderOutcomeResult(
            outcome=LineProviderOutcome.ISSUED,
            request_started_at=request_started_at,
            response_received_at=response_received_at,
            token=token,
        )

    def _reply_text(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        reply_token: str,
        text: str,
    ) -> None:
        if (
            not isinstance(reply_token, str)
            or not reply_token
            or len(reply_token) > 255
            or not isinstance(text, str)
            or not text
        ):
            raise LineMessagingError
        access_token = self._access_token(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
        )
        request = ReplyMessageRequest(
            replyToken=reply_token,
            messages=[TextMessage(text=_truncate_utf16(text))],
        )
        try:
            configuration = Configuration(access_token=access_token)
            with ApiClient(configuration) as api_client:
                MessagingApi(api_client).reply_message_with_http_info(request)
        except Exception:
            raise LineMessagingError from None

    def reply_account_link_cta(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        reply_token: str,
        product_uri: str,
    ) -> None:
        if (
            not isinstance(product_uri, str)
            or not product_uri.startswith("https://")
            or "#handoff=" not in product_uri
            or len(product_uri) > 1_000
            or not isinstance(reply_token, str)
            or not reply_token
            or len(reply_token) > 255
        ):
            raise LineMessagingError
        access_token = self._access_token(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
        )
        request = ReplyMessageRequest(
            replyToken=reply_token,
            messages=[TemplateMessage(
                altText="請登入 AI Box 完成 LINE 帳號連結。",
                template=ButtonsTemplate(
                    text="請點選下方按鈕，登入 AI Box 後完成 LINE 帳號連結。",
                    actions=[URIAction(label="連結 AI Box 帳號", uri=product_uri)],
                ),
            )],
        )
        try:
            configuration = Configuration(access_token=access_token)
            with ApiClient(configuration) as api_client:
                MessagingApi(api_client).reply_message_with_http_info(request)
        except Exception:
            raise LineMessagingError from None

    def reply_account_link_status(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        reply_token: str,
        text: str,
    ) -> None:
        if text not in {
            "此 LINE 帳號目前無法重新連結，請聯絡管理員。",
            "LINE 帳號連結服務暫時無法使用，請稍後再試。",
        }:
            raise LineMessagingError
        self._reply_text(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            reply_token=reply_token,
            text=text,
        )

    def reply_account_link_success(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        reply_token: str,
        account_display_name: str,
    ) -> None:
        try:
            text = _render_account_link_success(account_display_name)
        except LineMessagingError:
            self.reply_account_link_status(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                reply_token=reply_token,
                text="LINE 帳號連結服務暫時無法使用，請稍後再試。",
            )
            return
        self._reply_text(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            reply_token=reply_token,
            text=text,
        )

    def push_account_link_success(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        line_user_id: str,
        account_display_name: str,
        retry_key: uuid.UUID,
    ) -> None:
        """Notify the linked subject after the Product transaction has committed."""
        if (
            not isinstance(line_user_id, str)
            or _LINE_USER_PATTERN.fullmatch(line_user_id) is None
            or not isinstance(retry_key, uuid.UUID)
        ):
            raise LineMessagingError
        text = _render_account_link_success(account_display_name)
        access_token = self._access_token(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
        )
        request = PushMessageRequest(
            to=line_user_id,
            messages=[TextMessage(text=_truncate_utf16(text))],
        )
        try:
            configuration = Configuration(access_token=access_token)
            with ApiClient(configuration) as api_client:
                MessagingApi(api_client).push_message_with_http_info(
                    request,
                    x_line_retry_key=str(retry_key),
                )
        except ApiException as exc:
            headers = exc.headers or {}
            if exc.status == 409 and any(
                key.lower() == "x-line-accepted-request-id" and value
                for key, value in headers.items()
            ):
                return
            raise LineMessagingError from None
        except Exception:
            raise LineMessagingError from None

    def reply_unlinked_account_prompt(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        reply_token: str,
    ) -> None:
        self._reply_text(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            reply_token=reply_token,
            text=_ACCOUNT_LINK_REQUIRED_TEXT,
        )
