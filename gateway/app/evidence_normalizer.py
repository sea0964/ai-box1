from __future__ import annotations

import hashlib
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Iterable, Literal, Protocol, Union, runtime_checkable
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)


PositiveStrictInt = Annotated[StrictInt, Field(gt=0)]


class _ContractModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=True,
    )


class PdfBoundingBox(_ContractModel):
    left: FiniteFloat
    top: FiniteFloat
    right: FiniteFloat
    bottom: FiniteFloat
    coord_origin: Literal["TOPLEFT"] = "TOPLEFT"

    @model_validator(mode="after")
    def validate_range(self) -> "PdfBoundingBox":
        if self.left >= self.right or self.top >= self.bottom:
            raise ValueError("bbox must have a positive width and height")
        return self


class PdfLocator(_ContractModel):
    kind: Literal["pdf"] = "pdf"
    page: PositiveStrictInt
    bbox: PdfBoundingBox | None = None


class PptxLocator(_ContractModel):
    kind: Literal["pptx"] = "pptx"
    slide: PositiveStrictInt


class XlsxLocator(_ContractModel):
    kind: Literal["xlsx"] = "xlsx"
    sheet: StrictStr = Field(min_length=1)
    row_start: PositiveStrictInt
    row_end: PositiveStrictInt
    column_start: PositiveStrictInt
    column_end: PositiveStrictInt

    @model_validator(mode="after")
    def validate_range(self) -> "XlsxLocator":
        if self.row_start > self.row_end:
            raise ValueError("row_start must not exceed row_end")
        if self.column_start > self.column_end:
            raise ValueError("column_start must not exceed column_end")
        return self


class DocxLocator(_ContractModel):
    kind: Literal["docx"] = "docx"
    heading_path: tuple[StrictStr, ...]
    block_start: PositiveStrictInt
    block_end: PositiveStrictInt

    @field_validator("heading_path", mode="before")
    @classmethod
    def normalize_heading_path(cls, value: object) -> object:
        if isinstance(value, (list, tuple)):
            return tuple(
                heading.strip() if isinstance(heading, str) else heading
                for heading in value
            )
        return value

    @field_validator("heading_path")
    @classmethod
    def reject_empty_headings(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not heading for heading in value):
            raise ValueError("heading_path entries must not be empty")
        return value

    @model_validator(mode="after")
    def validate_range(self) -> "DocxLocator":
        if self.block_start > self.block_end:
            raise ValueError("block_start must not exceed block_end")
        return self


EvidenceLocator = Annotated[
    Union[PdfLocator, PptxLocator, XlsxLocator, DocxLocator],
    Field(discriminator="kind"),
]


class EvidenceChunk(_ContractModel):
    text: StrictStr = Field(min_length=1)
    locator: EvidenceLocator
    content_hash: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def validate_content_hash(self) -> "EvidenceChunk":
        expected = hashlib.sha256(self.text.encode("utf-8")).hexdigest()
        if self.content_hash != expected:
            raise ValueError("content_hash does not match text")
        return self


class NormalizationErrorCode(StrEnum):
    UNSUPPORTED_MEDIA_TYPE = "UNSUPPORTED_MEDIA_TYPE"
    DEPENDENCY_UNAVAILABLE = "DEPENDENCY_UNAVAILABLE"
    MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
    CONVERSION_FAILED = "CONVERSION_FAILED"
    PARTIAL_CONVERSION = "PARTIAL_CONVERSION"
    EMPTY_EVIDENCE = "EMPTY_EVIDENCE"
    LOCATOR_MISSING = "LOCATOR_MISSING"
    LOCATOR_AMBIGUOUS = "LOCATOR_AMBIGUOUS"
    INVALID_EVIDENCE = "INVALID_EVIDENCE"
    NORMALIZATION_TIMEOUT = "NORMALIZATION_TIMEOUT"


PUBLIC_ERROR_MESSAGES: dict[NormalizationErrorCode, str] = {
    NormalizationErrorCode.UNSUPPORTED_MEDIA_TYPE: "The document type is not supported.",
    NormalizationErrorCode.DEPENDENCY_UNAVAILABLE: "Evidence normalization dependency is unavailable.",
    NormalizationErrorCode.MODEL_UNAVAILABLE: "Evidence normalization dependency is unavailable.",
    NormalizationErrorCode.CONVERSION_FAILED: "The document could not be normalized.",
    NormalizationErrorCode.PARTIAL_CONVERSION: "The document could not be normalized completely.",
    NormalizationErrorCode.EMPTY_EVIDENCE: "Evidence normalization produced no usable content.",
    NormalizationErrorCode.LOCATOR_MISSING: "Evidence location is unavailable.",
    NormalizationErrorCode.LOCATOR_AMBIGUOUS: "Evidence location is ambiguous.",
    NormalizationErrorCode.INVALID_EVIDENCE: "Evidence normalization produced invalid content.",
    NormalizationErrorCode.NORMALIZATION_TIMEOUT: "Evidence normalization timed out.",
}


class EvidenceNormalizationError(Exception):
    def __init__(self, code: NormalizationErrorCode) -> None:
        self.code = code
        super().__init__(PUBLIC_ERROR_MESSAGES[code])


@runtime_checkable
class EvidenceNormalizer(Protocol):
    def normalize(
        self,
        original_path: Path,
        media_type: str,
        document_version_id: UUID,
    ) -> Iterable[EvidenceChunk]: ...


def canonicalize_text(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def make_evidence_chunk(text: str, locator: EvidenceLocator) -> EvidenceChunk:
    canonical_text = canonicalize_text(text)
    if not canonical_text:
        raise EvidenceNormalizationError(NormalizationErrorCode.EMPTY_EVIDENCE)
    return EvidenceChunk(
        text=canonical_text,
        locator=locator,
        content_hash=hashlib.sha256(canonical_text.encode("utf-8")).hexdigest(),
    )
