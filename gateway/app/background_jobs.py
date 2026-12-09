from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


@dataclass(frozen=True)
class ReminderPayload:
    tenant_id: UUID
    reminder_id: UUID
    run_id: UUID

    def to_bytes(self):
        return json.dumps({"schema_version": 1, "tenant_id": str(self.tenant_id),
                           "reminder_id": str(self.reminder_id), "run_id": str(self.run_id)}).encode()

    @classmethod
    def from_bytes(cls, value):
        data = json.loads(value)
        if set(data) != {"schema_version", "tenant_id", "reminder_id", "run_id"} or type(data["schema_version"]) is not int or data["schema_version"] != 1:
            raise ValueError("無效提醒工作")
        return cls(*(UUID(data[key]) for key in ("tenant_id", "reminder_id", "run_id")))


def _normalized_identifier(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError("identifier must not be empty")
    return normalized


class RuntimeIngestionProcessFailed(RuntimeError):
    """Safe failure contract shared by ingestion orchestration and its worker."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("Runtime ingestion processing failed.")


class DocumentCleanupProcessFailed(RuntimeError):
    """Safe failure contract shared by cleanup orchestration and its worker."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("Document cleanup processing failed.")


class RuntimeIngestionJobPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    tenant_id: UUID
    document_version_id: UUID
    runtime_type: str = Field(min_length=1, max_length=64)
    runtime_generation_id: str = Field(min_length=1, max_length=255)
    runtime_dataset_id: str = Field(min_length=1, max_length=255)

    @field_validator("runtime_type")
    @classmethod
    def normalize_runtime_type(cls, value: str) -> str:
        return _normalized_identifier(value).upper()

    _normalize_runtime_generation_id = field_validator("runtime_generation_id")(
        _normalized_identifier
    )
    _normalize_runtime_dataset_id = field_validator("runtime_dataset_id")(
        _normalized_identifier
    )

    def to_bytes(self) -> bytes:
        return json.dumps(
            self.model_dump(mode="json"),
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")

    @classmethod
    def from_bytes(cls, value: bytes) -> "RuntimeIngestionJobPayload":
        return cls.model_validate_json(value)

    @property
    def dedupe_key(self) -> str:
        digest = hashlib.sha256(self.to_bytes()).hexdigest()
        return f"runtime-ingestion:{self.schema_version}:{digest}"


class DocumentCleanupJobPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    tenant_id: UUID
    document_id: UUID

    def to_bytes(self) -> bytes:
        return json.dumps(
            self.model_dump(mode="json"),
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")

    @classmethod
    def from_bytes(cls, value: bytes) -> "DocumentCleanupJobPayload":
        return cls.model_validate_json(value)

    @property
    def dedupe_key(self) -> str:
        digest = hashlib.sha256(self.to_bytes()).hexdigest()
        return f"document-cleanup:{self.schema_version}:{digest}"


class ModelProviderAdminJobPayload(BaseModel):
    """Secret-free request for the narrow Dify provider administration worker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    action: Literal["APPLY", "VALIDATE", "REBIND"]
    tenant_id: UUID
    deployment_id: UUID
    operation_id: UUID
    candidate_secret_id: UUID | None = None
    actor_id: UUID
    credential_changed: bool

    @field_validator("action", mode="before")
    @classmethod
    def normalize_action(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value

    def to_bytes(self) -> bytes:
        return json.dumps(
            self.model_dump(mode="json"),
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")

    @classmethod
    def from_bytes(cls, value: bytes) -> "ModelProviderAdminJobPayload":
        return cls.model_validate_json(value)

    @property
    def dedupe_key(self) -> str:
        digest = hashlib.sha256(self.to_bytes()).hexdigest()
        return f"model-provider-admin:{self.schema_version}:{digest}"


class GoogleDriveSyncJobPayload(BaseModel):
    """Secret-free, server-derived request for one explicit Google Drive sync."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    tenant_id: UUID
    source_id: UUID
    selected_folder_id: str = Field(
        min_length=1,
        max_length=255,
        pattern=r"^[A-Za-z0-9_-]+$",
    )
    actor_membership_id: UUID
    observed_sync_generation: int = Field(ge=0)

    def to_bytes(self) -> bytes:
        return json.dumps(
            self.model_dump(mode="json"),
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")

    @classmethod
    def from_bytes(cls, value: bytes) -> "GoogleDriveSyncJobPayload":
        return cls.model_validate_json(value)

    @property
    def dedupe_key(self) -> str:
        identity = {
            "schema_version": self.schema_version,
            "tenant_id": str(self.tenant_id),
            "source_id": str(self.source_id),
            "observed_sync_generation": self.observed_sync_generation,
        }
        digest = hashlib.sha256(
            json.dumps(
                identity,
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        return f"google-drive-sync:{self.schema_version}:{digest}"


class NasSmbSyncJobPayload(BaseModel):
    """Secret-free, server-derived request for one explicit NAS / SMB sync."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    tenant_id: UUID
    source_id: UUID
    actor_membership_id: UUID
    observed_sync_generation: int = Field(ge=0)

    def to_bytes(self) -> bytes:
        return json.dumps(
            self.model_dump(mode="json"),
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")

    @classmethod
    def from_bytes(cls, value: bytes) -> "NasSmbSyncJobPayload":
        return cls.model_validate_json(value)

    @property
    def dedupe_key(self) -> str:
        identity = {
            "schema_version": self.schema_version,
            "tenant_id": str(self.tenant_id),
            "source_id": str(self.source_id),
            "observed_sync_generation": self.observed_sync_generation,
        }
        digest = hashlib.sha256(
            json.dumps(
                identity,
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        return f"nas-smb-sync:{self.schema_version}:{digest}"


@runtime_checkable
class BackgroundJobDispatcher(Protocol):
    def enqueue_reminder(
        self,
        payload: ReminderPayload,
        *,
        execute_after: timedelta,
    ) -> bool: ...

    def enqueue_runtime_ingestion(
        self,
        payload: RuntimeIngestionJobPayload,
    ) -> bool: ...

    def enqueue_document_cleanup(
        self,
        payload: DocumentCleanupJobPayload,
    ) -> bool: ...

    def enqueue_model_provider_admin(
        self,
        payload: ModelProviderAdminJobPayload,
    ) -> bool: ...

    def enqueue_google_drive_sync(
        self,
        payload: GoogleDriveSyncJobPayload,
    ) -> bool: ...

    def enqueue_nas_smb_sync(
        self,
        payload: NasSmbSyncJobPayload,
    ) -> bool: ...
