from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.line_messaging_adapter import (
    LineBotInfoErrorCode,
    LineBotInfoValidationError,
    validate_line_channel_access_token,
)
from app.models import (
    Event,
    LineChannelBinding,
    MembershipRole,
    Role,
    Tenant,
    TenantMembership,
    User,
    secret_records,
)
from app.secret_store import SecretStore


_PROVIDER_ID = "LINE_MESSAGING_API"
_DESTINATION = re.compile(r"^U[0-9a-f]{32}$")
_SECRET_TYPE = "LINE_CHANNEL_SECRET"
_TOKEN_TYPE = "LINE_CHANNEL_ACCESS_TOKEN"


class LineChannelConfigurationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    line_channel_id: str = Field(min_length=1, max_length=255)
    channel_secret: SecretStr = Field(
        min_length=1, max_length=1024, json_schema_extra={"writeOnly": True}
    )
    channel_access_token: SecretStr = Field(
        min_length=1, max_length=16_384, json_schema_extra={"writeOnly": True}
    )

    @field_validator("line_channel_id")
    @classmethod
    def validate_channel_id(cls, value: str) -> str:
        if any(character in value for character in ("\n", "\r", "\x00")):
            raise ValueError("line_channel_id contains invalid characters")
        return value


class LineChannelConfigurationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    binding_id: UUID | None = None
    status: Literal["NOT_CONFIGURED", "PROVISIONING", "ACTIVE"]
    line_channel_id: str | None = None
    line_destination: str | None = None
    webhook_url: str | None = None
    credentials_configured: bool
    last_validated_at: datetime | None = None


class LineChannelConfigurationError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("LINE channel configuration failed.")

    def __repr__(self) -> str:
        return f"LineChannelConfigurationError({self.code})"


TokenValidator = Callable[[str], str]


class LineChannelConfigurationService:
    def __init__(
        self,
        *,
        secret_store: SecretStore,
        token_validator: TokenValidator = validate_line_channel_access_token,
    ) -> None:
        self._secret_store = secret_store
        self._token_validator = token_validator
        self._public_origin = get_settings().ai_box_public_origin

    @staticmethod
    def _binding_rows(db: Session, tenant_id: UUID) -> tuple[LineChannelBinding, ...]:
        return tuple(
            db.scalars(
                select(LineChannelBinding).where(
                    LineChannelBinding.tenant_id == tenant_id,
                    LineChannelBinding.status.in_(("PROVISIONING", "ACTIVE")),
                )
            ).all()
        )

    @staticmethod
    def _credentials_valid(db: Session, binding: LineChannelBinding) -> bool:
        if (
            binding.channel_secret_ref is None
            or binding.channel_access_token_ref is None
            or binding.channel_secret_ref == binding.channel_access_token_ref
        ):
            return False
        rows = db.execute(
            select(secret_records.c.secret_id, secret_records.c.secret_type).where(
                secret_records.c.tenant_id == binding.tenant_id,
                secret_records.c.secret_id.in_(
                    (binding.channel_secret_ref, binding.channel_access_token_ref)
                ),
                secret_records.c.status == "ACTIVE",
            )
        ).all()
        return {(row.secret_id, row.secret_type) for row in rows} == {
            (binding.channel_secret_ref, _SECRET_TYPE),
            (binding.channel_access_token_ref, _TOKEN_TYPE),
        }

    def _response(
        self,
        binding: LineChannelBinding,
        *,
        credentials_configured: bool,
    ) -> LineChannelConfigurationResponse:
        return LineChannelConfigurationResponse(
            binding_id=binding.binding_id,
            status=binding.status,
            line_channel_id=binding.line_channel_id,
            line_destination=binding.line_destination,
            webhook_url=(
                f"{self._public_origin}/api/v1/integrations/line/"
                f"{binding.binding_id}/webhook"
            ),
            credentials_configured=credentials_configured,
            last_validated_at=binding.last_validated_at,
        )

    def status(self, db: Session, *, tenant_id: UUID) -> LineChannelConfigurationResponse:
        rows = self._binding_rows(db, tenant_id)
        if not rows:
            return LineChannelConfigurationResponse(
                status="NOT_CONFIGURED", credentials_configured=False
            )
        if len(rows) != 1 or not self._credentials_valid(db, rows[0]):
            raise LineChannelConfigurationError("LINE_CHANNEL_CONFIGURATION_INCOMPLETE")
        return self._response(rows[0], credentials_configured=True)

    @staticmethod
    def _require_admin_context(db: Session, context: object) -> tuple[UUID, UUID]:
        try:
            tenant_id = context.tenant.tenant_id
            user_id = context.user.user_id
            membership_id = context.membership.membership_id
        except (AttributeError, TypeError):
            raise LineChannelConfigurationError("LINE_CHANNEL_ADMIN_CONTEXT_INVALID") from None
        if not all(isinstance(item, UUID) for item in (tenant_id, user_id, membership_id)):
            raise LineChannelConfigurationError("LINE_CHANNEL_ADMIN_CONTEXT_INVALID")
        match = db.execute(
            select(Tenant.tenant_id, User.user_id, TenantMembership.membership_id)
            .select_from(Tenant)
            .join(User, User.user_id == user_id)
            .join(
                TenantMembership,
                and_(
                    TenantMembership.tenant_id == Tenant.tenant_id,
                    TenantMembership.user_id == User.user_id,
                ),
            )
            .join(
                MembershipRole,
                and_(
                    MembershipRole.tenant_id == TenantMembership.tenant_id,
                    MembershipRole.membership_id == TenantMembership.membership_id,
                ),
            )
            .join(
                Role,
                and_(
                    Role.tenant_id == MembershipRole.tenant_id,
                    Role.role_id == MembershipRole.role_id,
                ),
            )
            .where(
                Tenant.tenant_id == tenant_id,
                Tenant.status == "ACTIVE",
                User.status == "ACTIVE",
                TenantMembership.membership_id == membership_id,
                TenantMembership.membership_status == "ACTIVE",
                Role.name == "TENANT_ADMIN",
                Role.status == "ACTIVE",
            )
            .with_for_update()
        ).one_or_none()
        if match is None:
            raise LineChannelConfigurationError("LINE_CHANNEL_ADMIN_CONTEXT_INVALID")
        return tenant_id, user_id

    @staticmethod
    def _map_validation_error(exc: LineBotInfoValidationError) -> str:
        if exc.code is LineBotInfoErrorCode.UNAUTHORIZED:
            return "LINE_CHANNEL_AUTHORIZATION_INVALID"
        if exc.code is LineBotInfoErrorCode.INVALID_RESPONSE:
            return "LINE_CHANNEL_PROVIDER_RESPONSE_INVALID"
        return "LINE_CHANNEL_PROVIDER_UNAVAILABLE"

    def configure(
        self,
        db: Session,
        *,
        context: object,
        request: LineChannelConfigurationRequest,
    ) -> LineChannelConfigurationResponse:
        try:
            tenant_id = context.tenant.tenant_id
            if not isinstance(tenant_id, UUID):
                raise LineChannelConfigurationError("LINE_CHANNEL_ADMIN_CONTEXT_INVALID")
            db.rollback()
            if self._binding_rows(db, tenant_id):
                raise LineChannelConfigurationError("LINE_CHANNEL_ALREADY_CONFIGURED")
            db.rollback()
            try:
                destination = self._token_validator(
                    request.channel_access_token.get_secret_value()
                )
            except LineBotInfoValidationError as exc:
                raise LineChannelConfigurationError(self._map_validation_error(exc)) from None
            except Exception:
                raise LineChannelConfigurationError("LINE_CHANNEL_PROVIDER_UNAVAILABLE") from None
            if not isinstance(destination, str) or _DESTINATION.fullmatch(destination) is None:
                raise LineChannelConfigurationError("LINE_CHANNEL_PROVIDER_RESPONSE_INVALID")

            tenant_id, actor_id = self._require_admin_context(db, context)
            if self._binding_rows(db, tenant_id):
                raise LineChannelConfigurationError("LINE_CHANNEL_ALREADY_CONFIGURED")
            secret_ref = self._secret_store.store(
                db, tenant_id, _SECRET_TYPE, request.channel_secret.get_secret_value()
            )
            token_ref = self._secret_store.store(
                db, tenant_id, _TOKEN_TYPE, request.channel_access_token.get_secret_value()
            )
            if secret_ref == token_ref:
                raise LineChannelConfigurationError("LINE_CHANNEL_CREDENTIALS_NOT_DISTINCT")
            now = datetime.now(timezone.utc)
            binding = LineChannelBinding(
                tenant_id=tenant_id,
                line_provider_id=_PROVIDER_ID,
                line_channel_id=request.line_channel_id,
                line_destination=destination,
                channel_secret_ref=secret_ref,
                channel_access_token_ref=token_ref,
                status="PROVISIONING",
                last_validated_at=None,
                last_error=None,
                created_at=now,
                updated_at=now,
            )
            db.add(binding)
            db.flush()
            db.add(
                Event(
                    event_type="line_channel.configuration.succeeded",
                    tenant_id=tenant_id,
                    actor_type="USER",
                    actor_id=actor_id,
                    source="gateway",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="line_channel_binding",
                    resource_id=str(binding.binding_id),
                    payload={"result": "PROVISIONING", "provider": _PROVIDER_ID},
                )
            )
            db.commit()
            return self._response(binding, credentials_configured=True)
        except LineChannelConfigurationError:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise LineChannelConfigurationError("LINE_CHANNEL_CONFIGURATION_FAILED") from None
