from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum

from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.dify_answer_workflow import DifyAnswerWorkflowAdapter
from app.dify_runtime_adapter import UrllibJsonTransport
from app.models import AnswerRuntimeBinding, KnowledgeRuntimeBinding, secret_records
from app.runtime_adapter import RuntimeAdapterError
from app.secret_store import SecretStore


class AnswerRuntimeBindingErrorCode(StrEnum):
    INVALID_REQUEST = "ANSWER_RUNTIME_BINDING:INVALID_REQUEST"
    UNAVAILABLE = "ANSWER_RUNTIME_BINDING:UNAVAILABLE"
    INVALID_STATE = "ANSWER_RUNTIME_BINDING:INVALID_STATE"
    PERSISTENCE = "ANSWER_RUNTIME_BINDING:PERSISTENCE"
    CREDENTIAL_UNAVAILABLE = "ANSWER_RUNTIME_BINDING:CREDENTIAL_UNAVAILABLE"


_ERROR_MESSAGES = {
    AnswerRuntimeBindingErrorCode.INVALID_REQUEST: "Answer runtime binding request is invalid.",
    AnswerRuntimeBindingErrorCode.UNAVAILABLE: "Answer runtime binding is unavailable.",
    AnswerRuntimeBindingErrorCode.INVALID_STATE: "Answer runtime binding state is invalid.",
    AnswerRuntimeBindingErrorCode.PERSISTENCE: "Answer runtime binding state could not be persisted.",
    AnswerRuntimeBindingErrorCode.CREDENTIAL_UNAVAILABLE: "Answer runtime binding credential is unavailable.",
}


class AnswerRuntimeBindingError(RuntimeError):
    def __init__(self, code: AnswerRuntimeBindingErrorCode) -> None:
        self.code = code
        super().__init__(_ERROR_MESSAGES[code])


class AnswerRuntimeBindingFailureCode(StrEnum):
    PROVISIONING_FAILED = "ANSWER_RUNTIME_BINDING:PROVISIONING_FAILED"
    VALIDATION_FAILED = "ANSWER_RUNTIME_BINDING:VALIDATION_FAILED"
    CREDENTIAL_UNAVAILABLE = "ANSWER_RUNTIME_BINDING:CREDENTIAL_UNAVAILABLE"
    UNEXPECTED = "ANSWER_RUNTIME_BINDING:UNEXPECTED"


_ANSWER_APP_TOKEN_SECRET_TYPE = "DIFY_ANSWER_APP_SERVICE_TOKEN"


def _validated_uuid(value: object) -> uuid.UUID:
    if not isinstance(value, uuid.UUID):
        raise AnswerRuntimeBindingError(AnswerRuntimeBindingErrorCode.INVALID_REQUEST)
    return value


def _normalized_identifier(value: object, *, maximum_length: int) -> str:
    if not isinstance(value, str):
        raise AnswerRuntimeBindingError(AnswerRuntimeBindingErrorCode.INVALID_REQUEST)
    normalized = value.strip()
    if (
        not normalized
        or len(normalized) > maximum_length
        or any(ord(character) < 32 or ord(character) == 127 for character in normalized)
    ):
        raise AnswerRuntimeBindingError(AnswerRuntimeBindingErrorCode.INVALID_REQUEST)
    return normalized


def _validated_timestamp(value: object) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise AnswerRuntimeBindingError(AnswerRuntimeBindingErrorCode.INVALID_REQUEST)
    return value.astimezone(timezone.utc)


def _answer_credential_is_available(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    credential_ref: uuid.UUID,
) -> bool:
    secret_id = db.scalar(
        select(secret_records.c.secret_id)
        .where(
            secret_records.c.tenant_id == tenant_id,
            secret_records.c.secret_id == credential_ref,
            secret_records.c.secret_type == _ANSWER_APP_TOKEN_SECRET_TYPE,
            secret_records.c.status == "ACTIVE",
        )
        .limit(1)
    )
    if secret_id != credential_ref:
        return False
    knowledge_binding_id = db.scalar(
        select(KnowledgeRuntimeBinding.binding_id)
        .where(
            KnowledgeRuntimeBinding.tenant_id == tenant_id,
            KnowledgeRuntimeBinding.credential_ref == credential_ref,
        )
        .limit(1)
    )
    return knowledge_binding_id is None


@dataclass(frozen=True)
class AnswerRuntimeBindingDescriptor:
    binding_id: uuid.UUID
    tenant_id: uuid.UUID
    runtime_type: str
    runtime_generation_id: str
    runtime_app_id: str
    runtime_workflow_id: str
    credential_ref: uuid.UUID
    last_validated_at: datetime

    def __post_init__(self) -> None:
        for field_name in ("binding_id", "tenant_id", "credential_ref"):
            object.__setattr__(
                self,
                field_name,
                _validated_uuid(getattr(self, field_name)),
            )
        object.__setattr__(
            self,
            "runtime_type",
            _normalized_identifier(self.runtime_type, maximum_length=64).upper(),
        )
        for field_name in (
            "runtime_generation_id",
            "runtime_app_id",
            "runtime_workflow_id",
        ):
            object.__setattr__(
                self,
                field_name,
                _normalized_identifier(
                    getattr(self, field_name),
                    maximum_length=255,
                ),
            )
        object.__setattr__(
            self,
            "last_validated_at",
            _validated_timestamp(self.last_validated_at),
        )


def _descriptor_from_active(
    binding: AnswerRuntimeBinding,
) -> AnswerRuntimeBindingDescriptor:
    if (
        binding.status != "ACTIVE"
        or binding.runtime_app_id is None
        or binding.runtime_workflow_id is None
        or binding.credential_ref is None
        or binding.last_validated_at is None
    ):
        raise AnswerRuntimeBindingError(AnswerRuntimeBindingErrorCode.UNAVAILABLE)
    try:
        return AnswerRuntimeBindingDescriptor(
            binding_id=binding.binding_id,
            tenant_id=binding.tenant_id,
            runtime_type=binding.runtime_type,
            runtime_generation_id=binding.runtime_generation_id,
            runtime_app_id=binding.runtime_app_id,
            runtime_workflow_id=binding.runtime_workflow_id,
            credential_ref=binding.credential_ref,
            last_validated_at=binding.last_validated_at,
        )
    except AnswerRuntimeBindingError:
        raise AnswerRuntimeBindingError(
            AnswerRuntimeBindingErrorCode.UNAVAILABLE
        ) from None


class AnswerRuntimeBindingResolver:
    @staticmethod
    def resolve(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        runtime_type: str,
    ) -> AnswerRuntimeBindingDescriptor:
        normalized_tenant_id = _validated_uuid(tenant_id)
        normalized_runtime_type = _normalized_identifier(
            runtime_type,
            maximum_length=64,
        ).upper()
        try:
            matches = tuple(
                db.scalars(
                    select(AnswerRuntimeBinding).where(
                        AnswerRuntimeBinding.tenant_id == normalized_tenant_id,
                        AnswerRuntimeBinding.runtime_type == normalized_runtime_type,
                        AnswerRuntimeBinding.status == "ACTIVE",
                    )
                ).all()
            )
        except SQLAlchemyError:
            raise AnswerRuntimeBindingError(
                AnswerRuntimeBindingErrorCode.UNAVAILABLE
            ) from None
        if len(matches) != 1:
            raise AnswerRuntimeBindingError(AnswerRuntimeBindingErrorCode.UNAVAILABLE)
        descriptor = _descriptor_from_active(matches[0])
        try:
            credential_available = _answer_credential_is_available(
                db,
                tenant_id=descriptor.tenant_id,
                credential_ref=descriptor.credential_ref,
            )
        except SQLAlchemyError:
            raise AnswerRuntimeBindingError(
                AnswerRuntimeBindingErrorCode.UNAVAILABLE
            ) from None
        if not credential_available:
            raise AnswerRuntimeBindingError(AnswerRuntimeBindingErrorCode.UNAVAILABLE)
        return descriptor


class AnswerRuntimeBindingService:
    @staticmethod
    def begin(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        runtime_type: str,
        credential_ref: uuid.UUID | None = None,
    ) -> AnswerRuntimeBinding:
        binding = AnswerRuntimeBinding(
            tenant_id=_validated_uuid(tenant_id),
            runtime_type=_normalized_identifier(
                runtime_type,
                maximum_length=64,
            ).upper(),
            runtime_generation_id=uuid.uuid4().hex,
            credential_ref=(
                None if credential_ref is None else _validated_uuid(credential_ref)
            ),
            status="PROVISIONING",
        )
        try:
            db.add(binding)
            db.flush()
        except SQLAlchemyError:
            raise AnswerRuntimeBindingError(
                AnswerRuntimeBindingErrorCode.PERSISTENCE
            ) from None
        return binding

    @staticmethod
    def activate(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        runtime_app_id: str,
        runtime_workflow_id: str,
        credential_ref: uuid.UUID,
        validated_at: datetime,
    ) -> AnswerRuntimeBindingDescriptor:
        normalized_tenant_id = _validated_uuid(tenant_id)
        normalized_binding_id = _validated_uuid(binding_id)
        normalized_app_id = _normalized_identifier(
            runtime_app_id,
            maximum_length=255,
        )
        normalized_workflow_id = _normalized_identifier(
            runtime_workflow_id,
            maximum_length=255,
        )
        normalized_credential_ref = _validated_uuid(credential_ref)
        normalized_validated_at = _validated_timestamp(validated_at)
        now = datetime.now(timezone.utc)
        try:
            binding = db.scalar(
                select(AnswerRuntimeBinding)
                .where(
                    AnswerRuntimeBinding.binding_id == normalized_binding_id,
                    AnswerRuntimeBinding.tenant_id == normalized_tenant_id,
                )
                .with_for_update()
            )
            if binding is None or binding.status != "PROVISIONING":
                raise AnswerRuntimeBindingError(
                    AnswerRuntimeBindingErrorCode.INVALID_STATE
                )
            if not _answer_credential_is_available(
                db,
                tenant_id=normalized_tenant_id,
                credential_ref=normalized_credential_ref,
            ):
                raise AnswerRuntimeBindingError(
                    AnswerRuntimeBindingErrorCode.INVALID_STATE
                )

            db.execute(
                update(AnswerRuntimeBinding)
                .where(
                    AnswerRuntimeBinding.tenant_id == binding.tenant_id,
                    AnswerRuntimeBinding.runtime_type == binding.runtime_type,
                    AnswerRuntimeBinding.status == "ACTIVE",
                    AnswerRuntimeBinding.binding_id != binding.binding_id,
                )
                .values(status="RETIRED", updated_at=now)
                .execution_options(synchronize_session="fetch")
            )
            binding.runtime_app_id = normalized_app_id
            binding.runtime_workflow_id = normalized_workflow_id
            binding.credential_ref = normalized_credential_ref
            binding.status = "ACTIVE"
            binding.last_validated_at = normalized_validated_at
            binding.last_error = None
            binding.updated_at = now
            db.flush()
        except AnswerRuntimeBindingError:
            raise
        except SQLAlchemyError:
            raise AnswerRuntimeBindingError(
                AnswerRuntimeBindingErrorCode.PERSISTENCE
            ) from None
        return _descriptor_from_active(binding)

    @staticmethod
    def fail(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        code: AnswerRuntimeBindingFailureCode,
    ) -> None:
        if not isinstance(code, AnswerRuntimeBindingFailureCode):
            raise AnswerRuntimeBindingError(
                AnswerRuntimeBindingErrorCode.INVALID_REQUEST
            )
        normalized_tenant_id = _validated_uuid(tenant_id)
        normalized_binding_id = _validated_uuid(binding_id)
        try:
            binding = db.scalar(
                select(AnswerRuntimeBinding)
                .where(
                    AnswerRuntimeBinding.binding_id == normalized_binding_id,
                    AnswerRuntimeBinding.tenant_id == normalized_tenant_id,
                )
                .with_for_update()
            )
            if binding is None or binding.status != "PROVISIONING":
                raise AnswerRuntimeBindingError(
                    AnswerRuntimeBindingErrorCode.INVALID_STATE
                )
            binding.status = "FAILED"
            binding.last_error = code.value
            binding.updated_at = datetime.now(timezone.utc)
            db.flush()
        except AnswerRuntimeBindingError:
            raise
        except SQLAlchemyError:
            raise AnswerRuntimeBindingError(
                AnswerRuntimeBindingErrorCode.PERSISTENCE
            ) from None


class AnswerRuntimeBindingAdapterFactory:
    @staticmethod
    def dify_workflow(
        db: Session,
        *,
        binding: AnswerRuntimeBindingDescriptor,
        secret_store: SecretStore,
        base_url: str,
        timeout_seconds: float = 120,
        max_response_bytes: int = 262_144,
    ) -> DifyAnswerWorkflowAdapter:
        if not isinstance(binding, AnswerRuntimeBindingDescriptor):
            raise AnswerRuntimeBindingError(
                AnswerRuntimeBindingErrorCode.INVALID_REQUEST
            )
        try:
            if not _answer_credential_is_available(
                db,
                tenant_id=binding.tenant_id,
                credential_ref=binding.credential_ref,
            ):
                raise AnswerRuntimeBindingError(
                    AnswerRuntimeBindingErrorCode.CREDENTIAL_UNAVAILABLE
                )
            raw_token = secret_store.read(
                db,
                binding.tenant_id,
                binding.credential_ref,
            )
        except AnswerRuntimeBindingError:
            raise
        except Exception:  # noqa: BLE001 - DB/SecretStore is an untrusted backend boundary
            raise AnswerRuntimeBindingError(
                AnswerRuntimeBindingErrorCode.CREDENTIAL_UNAVAILABLE
            ) from None
        if not isinstance(raw_token, str):
            raise AnswerRuntimeBindingError(
                AnswerRuntimeBindingErrorCode.CREDENTIAL_UNAVAILABLE
            )
        token = raw_token.strip()
        if (
            not token
            or len(token) > 4096
            or any(ord(character) < 32 or ord(character) == 127 for character in token)
        ):
            raise AnswerRuntimeBindingError(
                AnswerRuntimeBindingErrorCode.CREDENTIAL_UNAVAILABLE
            )
        try:
            transport = UrllibJsonTransport(
                base_url=base_url,
                api_token=SecretStr(token),
                timeout_seconds=timeout_seconds,
                max_response_bytes=max_response_bytes,
            )
            return DifyAnswerWorkflowAdapter(
                transport,
                workflow_id=binding.runtime_workflow_id,
            )
        except RuntimeAdapterError:
            raise AnswerRuntimeBindingError(
                AnswerRuntimeBindingErrorCode.INVALID_REQUEST
            ) from None


class DifyAnswerWorkflowProvider:
    def __init__(
        self,
        *,
        secret_store: SecretStore,
        base_url: str,
        timeout_seconds: float = 120,
        max_response_bytes: int = 262_144,
    ) -> None:
        self._secret_store = secret_store
        self._base_url = base_url
        self._timeout_seconds = timeout_seconds
        self._max_response_bytes = max_response_bytes

    def resolve(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        runtime_type: str,
    ) -> DifyAnswerWorkflowAdapter:
        try:
            normalized_runtime_type = _normalized_identifier(
                runtime_type,
                maximum_length=64,
            ).upper()
        except AnswerRuntimeBindingError:
            raise AnswerRuntimeBindingError(
                AnswerRuntimeBindingErrorCode.UNAVAILABLE
            ) from None
        if normalized_runtime_type != "DIFY":
            raise AnswerRuntimeBindingError(AnswerRuntimeBindingErrorCode.UNAVAILABLE)
        binding = AnswerRuntimeBindingResolver.resolve(
            db,
            tenant_id=tenant_id,
            runtime_type=normalized_runtime_type,
        )
        return AnswerRuntimeBindingAdapterFactory.dify_workflow(
            db,
            binding=binding,
            secret_store=self._secret_store,
            base_url=self._base_url,
            timeout_seconds=self._timeout_seconds,
            max_response_bytes=self._max_response_bytes,
        )
