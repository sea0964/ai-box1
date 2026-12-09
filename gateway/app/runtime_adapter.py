from __future__ import annotations

from enum import StrEnum
from typing import Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.evidence_normalizer import EvidenceChunk


class _RuntimeModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _nonempty_identifier(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError("runtime identifier must not be empty")
    return normalized


class RuntimeSegmentRef(_RuntimeModel):
    runtime_segment_id: str
    position: int = Field(ge=1)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")

    _normalize_runtime_segment_id = field_validator("runtime_segment_id")(_nonempty_identifier)


class RuntimeIngestRequest(_RuntimeModel):
    runtime_dataset_id: str
    runtime_mapping_id: UUID
    document_version_id: UUID
    chunks: tuple[EvidenceChunk, ...] = Field(min_length=1)

    _normalize_runtime_dataset_id = field_validator("runtime_dataset_id")(_nonempty_identifier)


class RuntimeIngestResult(_RuntimeModel):
    runtime_document_id: str
    segments: tuple[RuntimeSegmentRef, ...] = Field(min_length=1)

    _normalize_runtime_document_id = field_validator("runtime_document_id")(_nonempty_identifier)

    @model_validator(mode="after")
    def reject_duplicate_segment_ids(self) -> "RuntimeIngestResult":
        segment_ids = [segment.runtime_segment_id for segment in self.segments]
        if len(segment_ids) != len(set(segment_ids)):
            raise ValueError("runtime segment IDs must be unique")
        return self


class RuntimeRetrievalRequest(_RuntimeModel):
    runtime_dataset_id: str
    query: str
    allowed_runtime_mapping_ids: tuple[UUID, ...]
    top_k: int = Field(default=10, ge=1, le=50)

    _normalize_runtime_dataset_id = field_validator("runtime_dataset_id")(_nonempty_identifier)

    @field_validator("query")
    @classmethod
    def normalize_query(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("query must not be empty")
        return normalized

    @field_validator("allowed_runtime_mapping_ids")
    @classmethod
    def deduplicate_mapping_ids(cls, value: tuple[UUID, ...]) -> tuple[UUID, ...]:
        return tuple(dict.fromkeys(value))


class RuntimeRetrievalCandidate(_RuntimeModel):
    runtime_mapping_id: UUID
    runtime_document_id: str
    runtime_segment_id: str
    text: str
    score: float | None = Field(default=None, allow_inf_nan=False)

    _normalize_runtime_document_id = field_validator("runtime_document_id")(_nonempty_identifier)
    _normalize_runtime_segment_id = field_validator("runtime_segment_id")(_nonempty_identifier)

    @field_validator("text")
    @classmethod
    def require_nonempty_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("retrieval candidate text must not be empty")
        return value


class RuntimeAdapterErrorCode(StrEnum):
    CONFIGURATION = "CONFIGURATION"
    UNAUTHORIZED = "UNAUTHORIZED"
    RATE_LIMITED = "RATE_LIMITED"
    NOT_FOUND = "NOT_FOUND"
    REJECTED = "REJECTED"
    UNAVAILABLE = "UNAVAILABLE"
    TIMEOUT = "TIMEOUT"
    INVALID_RESPONSE = "INVALID_RESPONSE"
    AMBIGUOUS_WRITE = "AMBIGUOUS_WRITE"


_ERROR_MESSAGES = {
    RuntimeAdapterErrorCode.CONFIGURATION: "Knowledge runtime configuration is invalid.",
    RuntimeAdapterErrorCode.UNAUTHORIZED: "Knowledge runtime authorization failed.",
    RuntimeAdapterErrorCode.RATE_LIMITED: "Knowledge runtime rate limit was reached.",
    RuntimeAdapterErrorCode.NOT_FOUND: "Knowledge runtime object was not found.",
    RuntimeAdapterErrorCode.REJECTED: "Knowledge runtime rejected the request.",
    RuntimeAdapterErrorCode.UNAVAILABLE: "Knowledge runtime is unavailable.",
    RuntimeAdapterErrorCode.TIMEOUT: "Knowledge runtime request timed out.",
    RuntimeAdapterErrorCode.INVALID_RESPONSE: "Knowledge runtime returned an invalid response.",
    RuntimeAdapterErrorCode.AMBIGUOUS_WRITE: "Knowledge runtime write outcome is unknown.",
}


class RuntimeAdapterError(RuntimeError):
    def __init__(self, code: RuntimeAdapterErrorCode) -> None:
        self.code = code
        super().__init__(_ERROR_MESSAGES[code])


@runtime_checkable
class KnowledgeRuntimeAdapter(Protocol):
    def ingest(self, request: RuntimeIngestRequest) -> RuntimeIngestResult: ...

    def retrieve(self, request: RuntimeRetrievalRequest) -> tuple[RuntimeRetrievalCandidate, ...]: ...

    def retire_document(self, runtime_dataset_id: str, runtime_document_id: str) -> None: ...
