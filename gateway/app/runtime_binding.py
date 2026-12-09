from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum

from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models import KnowledgeRuntimeBinding
from app.dify_runtime_adapter import UrllibJsonTransport
from app.secret_store import SecretStore


class RuntimeBindingErrorCode(StrEnum):
    INVALID_REQUEST = "RUNTIME_BINDING:INVALID_REQUEST"
    UNAVAILABLE = "RUNTIME_BINDING:UNAVAILABLE"
    INVALID_STATE = "RUNTIME_BINDING:INVALID_STATE"
    PERSISTENCE = "RUNTIME_BINDING:PERSISTENCE"
    CREDENTIAL_UNAVAILABLE = "RUNTIME_BINDING:CREDENTIAL_UNAVAILABLE"


_ERROR_MESSAGES = {
    RuntimeBindingErrorCode.INVALID_REQUEST: "Runtime binding request is invalid.",
    RuntimeBindingErrorCode.UNAVAILABLE: "Runtime binding is unavailable.",
    RuntimeBindingErrorCode.INVALID_STATE: "Runtime binding state is invalid.",
    RuntimeBindingErrorCode.PERSISTENCE: "Runtime binding state could not be persisted.",
    RuntimeBindingErrorCode.CREDENTIAL_UNAVAILABLE: "Runtime binding credential is unavailable.",
}


class RuntimeBindingError(RuntimeError):
    def __init__(self, code: RuntimeBindingErrorCode) -> None:
        self.code = code
        super().__init__(_ERROR_MESSAGES[code])


class RuntimeBindingFailureCode(StrEnum):
    PROVISIONING_FAILED = "RUNTIME_BINDING:PROVISIONING_FAILED"
    VALIDATION_FAILED = "RUNTIME_BINDING:VALIDATION_FAILED"
    REMOTE_AMBIGUOUS = "RUNTIME_BINDING:REMOTE_AMBIGUOUS"
    CREDENTIAL_UNAVAILABLE = "RUNTIME_BINDING:CREDENTIAL_UNAVAILABLE"
    UNEXPECTED = "RUNTIME_BINDING:UNEXPECTED"


def _normalized_identifier(value: object, *, maximum_length: int) -> str:
    if not isinstance(value, str):
        raise RuntimeBindingError(RuntimeBindingErrorCode.INVALID_REQUEST)
    normalized = value.strip()
    if not normalized or len(normalized) > maximum_length:
        raise RuntimeBindingError(RuntimeBindingErrorCode.INVALID_REQUEST)
    return normalized


def _normalized_runtime_type(value: object) -> str:
    return _normalized_identifier(value, maximum_length=64).upper()


def _validated_uuid(value: object) -> uuid.UUID:
    if not isinstance(value, uuid.UUID):
        raise RuntimeBindingError(RuntimeBindingErrorCode.INVALID_REQUEST)
    return value


def _validated_timestamp(value: object) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise RuntimeBindingError(RuntimeBindingErrorCode.INVALID_REQUEST)
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class RuntimeBindingDescriptor:
    binding_id: uuid.UUID
    tenant_id: uuid.UUID
    knowledge_base_id: uuid.UUID
    runtime_type: str
    runtime_generation_id: str
    runtime_dataset_id: str
    credential_ref: uuid.UUID
    last_validated_at: datetime

    def __post_init__(self) -> None:
        for field_name in (
            "binding_id",
            "tenant_id",
            "knowledge_base_id",
            "credential_ref",
        ):
            object.__setattr__(
                self,
                field_name,
                _validated_uuid(getattr(self, field_name)),
            )
        object.__setattr__(
            self,
            "runtime_type",
            _normalized_runtime_type(self.runtime_type),
        )
        object.__setattr__(
            self,
            "runtime_generation_id",
            _normalized_identifier(self.runtime_generation_id, maximum_length=255),
        )
        object.__setattr__(
            self,
            "runtime_dataset_id",
            _normalized_identifier(self.runtime_dataset_id, maximum_length=255),
        )
        object.__setattr__(
            self,
            "last_validated_at",
            _validated_timestamp(self.last_validated_at),
        )


def _descriptor_from_active(binding: KnowledgeRuntimeBinding) -> RuntimeBindingDescriptor:
    if (
        binding.status != "ACTIVE"
        or binding.runtime_dataset_id is None
        or binding.credential_ref is None
        or binding.last_validated_at is None
    ):
        raise RuntimeBindingError(RuntimeBindingErrorCode.UNAVAILABLE)
    try:
        return RuntimeBindingDescriptor(
            binding_id=binding.binding_id,
            tenant_id=binding.tenant_id,
            knowledge_base_id=binding.knowledge_base_id,
            runtime_type=binding.runtime_type,
            runtime_generation_id=binding.runtime_generation_id,
            runtime_dataset_id=binding.runtime_dataset_id,
            credential_ref=binding.credential_ref,
            last_validated_at=binding.last_validated_at,
        )
    except RuntimeBindingError:
        raise RuntimeBindingError(RuntimeBindingErrorCode.UNAVAILABLE) from None


class RuntimeBindingResolver:
    @staticmethod
    def resolve(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        knowledge_base_id: uuid.UUID,
        runtime_type: str,
    ) -> RuntimeBindingDescriptor:
        normalized_tenant_id = _validated_uuid(tenant_id)
        normalized_knowledge_base_id = _validated_uuid(knowledge_base_id)
        normalized_runtime_type = _normalized_runtime_type(runtime_type)
        try:
            matches = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(
                        KnowledgeRuntimeBinding.tenant_id == normalized_tenant_id,
                        KnowledgeRuntimeBinding.knowledge_base_id
                        == normalized_knowledge_base_id,
                        KnowledgeRuntimeBinding.runtime_type == normalized_runtime_type,
                        KnowledgeRuntimeBinding.status == "ACTIVE",
                    )
                ).all()
            )
        except SQLAlchemyError:
            raise RuntimeBindingError(RuntimeBindingErrorCode.UNAVAILABLE) from None
        if len(matches) != 1:
            raise RuntimeBindingError(RuntimeBindingErrorCode.UNAVAILABLE)
        return _descriptor_from_active(matches[0])


class RuntimeBindingAdapterFactory:
    @staticmethod
    def dify_transport(
        db: Session,
        *,
        binding: RuntimeBindingDescriptor,
        secret_store: SecretStore,
        base_url: str,
        timeout_seconds: float = 10,
        max_response_bytes: int = 1_048_576,
    ) -> UrllibJsonTransport:
        if not isinstance(binding, RuntimeBindingDescriptor):
            raise RuntimeBindingError(RuntimeBindingErrorCode.INVALID_REQUEST)
        try:
            raw_token = secret_store.read(
                db,
                binding.tenant_id,
                binding.credential_ref,
            )
        except Exception:
            raise RuntimeBindingError(
                RuntimeBindingErrorCode.CREDENTIAL_UNAVAILABLE
            ) from None
        if not isinstance(raw_token, str):
            raise RuntimeBindingError(RuntimeBindingErrorCode.CREDENTIAL_UNAVAILABLE)
        token = raw_token.strip()
        if (
            not token
            or len(token) > 4096
            or any(ord(character) < 32 or ord(character) == 127 for character in token)
        ):
            raise RuntimeBindingError(RuntimeBindingErrorCode.CREDENTIAL_UNAVAILABLE)
        return UrllibJsonTransport(
            base_url=base_url,
            api_token=SecretStr(token),
            timeout_seconds=timeout_seconds,
            max_response_bytes=max_response_bytes,
        )


class RuntimeBindingService:
    @staticmethod
    def begin(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        knowledge_base_id: uuid.UUID,
        runtime_type: str,
        credential_ref: uuid.UUID | None = None,
    ) -> KnowledgeRuntimeBinding:
        binding = KnowledgeRuntimeBinding(
            tenant_id=_validated_uuid(tenant_id),
            knowledge_base_id=_validated_uuid(knowledge_base_id),
            runtime_type=_normalized_runtime_type(runtime_type),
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
            raise RuntimeBindingError(RuntimeBindingErrorCode.PERSISTENCE) from None
        return binding

    @staticmethod
    def activate(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        runtime_dataset_id: str,
        credential_ref: uuid.UUID,
        validated_at: datetime,
    ) -> RuntimeBindingDescriptor:
        normalized_tenant_id = _validated_uuid(tenant_id)
        normalized_binding_id = _validated_uuid(binding_id)
        normalized_dataset_id = _normalized_identifier(
            runtime_dataset_id,
            maximum_length=255,
        )
        normalized_credential_ref = _validated_uuid(credential_ref)
        normalized_validated_at = _validated_timestamp(validated_at)
        now = datetime.now(timezone.utc)
        try:
            binding = db.scalar(
                select(KnowledgeRuntimeBinding)
                .where(
                    KnowledgeRuntimeBinding.binding_id == normalized_binding_id,
                    KnowledgeRuntimeBinding.tenant_id == normalized_tenant_id,
                )
                .with_for_update()
            )
            if binding is None or binding.status != "PROVISIONING":
                raise RuntimeBindingError(RuntimeBindingErrorCode.INVALID_STATE)

            db.execute(
                update(KnowledgeRuntimeBinding)
                .where(
                    KnowledgeRuntimeBinding.tenant_id == binding.tenant_id,
                    KnowledgeRuntimeBinding.knowledge_base_id
                    == binding.knowledge_base_id,
                    KnowledgeRuntimeBinding.runtime_type == binding.runtime_type,
                    KnowledgeRuntimeBinding.status == "ACTIVE",
                    KnowledgeRuntimeBinding.binding_id != binding.binding_id,
                )
                .values(status="RETIRED", updated_at=now)
                .execution_options(synchronize_session="fetch")
            )
            binding.runtime_dataset_id = normalized_dataset_id
            binding.credential_ref = normalized_credential_ref
            binding.status = "ACTIVE"
            binding.last_validated_at = normalized_validated_at
            binding.last_error = None
            binding.updated_at = now
            db.flush()
        except RuntimeBindingError:
            raise
        except SQLAlchemyError:
            raise RuntimeBindingError(RuntimeBindingErrorCode.PERSISTENCE) from None
        return _descriptor_from_active(binding)

    @staticmethod
    def fail(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        code: RuntimeBindingFailureCode,
    ) -> None:
        if not isinstance(code, RuntimeBindingFailureCode):
            raise RuntimeBindingError(RuntimeBindingErrorCode.INVALID_REQUEST)
        normalized_tenant_id = _validated_uuid(tenant_id)
        normalized_binding_id = _validated_uuid(binding_id)
        try:
            binding = db.scalar(
                select(KnowledgeRuntimeBinding)
                .where(
                    KnowledgeRuntimeBinding.binding_id == normalized_binding_id,
                    KnowledgeRuntimeBinding.tenant_id == normalized_tenant_id,
                )
                .with_for_update()
            )
            if binding is None or binding.status != "PROVISIONING":
                raise RuntimeBindingError(RuntimeBindingErrorCode.INVALID_STATE)
            binding.status = "FAILED"
            binding.last_error = code.value
            binding.updated_at = datetime.now(timezone.utc)
            db.flush()
        except RuntimeBindingError:
            raise
        except SQLAlchemyError:
            raise RuntimeBindingError(RuntimeBindingErrorCode.PERSISTENCE) from None
