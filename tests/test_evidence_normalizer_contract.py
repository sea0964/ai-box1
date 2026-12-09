from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.evidence_normalizer import (
    DocxLocator,
    EvidenceChunk,
    EvidenceNormalizationError,
    EvidenceNormalizer,
    NormalizationErrorCode,
    PdfBoundingBox,
    PdfLocator,
    PptxLocator,
    XlsxLocator,
    canonicalize_text,
    make_evidence_chunk,
)


def test_pdf_locator_uses_one_based_page_and_top_left_finite_bbox() -> None:
    locator = PdfLocator(
        page=2,
        bbox=PdfBoundingBox(left=1, top=2, right=30, bottom=40),
    )

    assert locator.kind == "pdf"
    assert locator.page == 2
    assert locator.bbox is not None
    assert locator.bbox.coord_origin == "TOPLEFT"
    assert locator.bbox.model_dump() == {
        "left": 1.0,
        "top": 2.0,
        "right": 30.0,
        "bottom": 40.0,
        "coord_origin": "TOPLEFT",
    }


@pytest.mark.parametrize("page", [0, -1, True])
def test_pdf_page_must_be_a_strict_positive_integer(page: object) -> None:
    with pytest.raises(ValidationError):
        PdfLocator(page=page)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("left", float("nan")),
        ("top", float("inf")),
        ("right", float("-inf")),
        ("bottom", float("nan")),
    ],
)
def test_pdf_bbox_rejects_non_finite_values(field: str, value: float) -> None:
    values = {"left": 1.0, "top": 2.0, "right": 30.0, "bottom": 40.0}
    values[field] = value

    with pytest.raises(ValidationError):
        PdfBoundingBox(**values)


@pytest.mark.parametrize(
    "values",
    [
        {"left": 1, "top": 2, "right": 1, "bottom": 40},
        {"left": 2, "top": 2, "right": 1, "bottom": 40},
        {"left": 1, "top": 2, "right": 30, "bottom": 2},
        {"left": 1, "top": 3, "right": 30, "bottom": 2},
    ],
)
def test_pdf_bbox_rejects_empty_or_inverted_ranges(values: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        PdfBoundingBox(**values)


def test_pptx_locator_uses_one_based_slide() -> None:
    assert PptxLocator(slide=3).model_dump() == {"kind": "pptx", "slide": 3}

    with pytest.raises(ValidationError):
        PptxLocator(slide=0)


def test_xlsx_locator_uses_trimmed_sheet_and_one_based_inclusive_range() -> None:
    locator = XlsxLocator(
        sheet="  營收表  ",
        row_start=2,
        row_end=20,
        column_start=1,
        column_end=6,
    )

    assert locator.model_dump() == {
        "kind": "xlsx",
        "sheet": "營收表",
        "row_start": 2,
        "row_end": 20,
        "column_start": 1,
        "column_end": 6,
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"sheet": "   "},
        {"row_start": 0},
        {"row_start": 3, "row_end": 2},
        {"column_start": 0},
        {"column_start": 7, "column_end": 6},
    ],
)
def test_xlsx_locator_rejects_missing_or_invalid_ranges(overrides: dict[str, object]) -> None:
    values: dict[str, object] = {
        "sheet": "營收表",
        "row_start": 2,
        "row_end": 20,
        "column_start": 1,
        "column_end": 6,
    }
    values.update(overrides)

    with pytest.raises(ValidationError):
        XlsxLocator(**values)  # type: ignore[arg-type]


def test_docx_locator_normalizes_heading_path_and_validates_block_range() -> None:
    locator = DocxLocator(
        heading_path=("  員工手冊 ", " 請假規則 "),
        block_start=42,
        block_end=45,
    )

    assert locator.model_dump() == {
        "kind": "docx",
        "heading_path": ("員工手冊", "請假規則"),
        "block_start": 42,
        "block_end": 45,
    }

    with pytest.raises(ValidationError):
        DocxLocator(heading_path=("員工手冊", "   "), block_start=42, block_end=45)
    with pytest.raises(ValidationError):
        DocxLocator(heading_path=(), block_start=0, block_end=1)
    with pytest.raises(ValidationError):
        DocxLocator(heading_path=(), block_start=4, block_end=3)


def test_locator_union_discriminates_kind_and_forbids_extra_fields() -> None:
    chunk = EvidenceChunk.model_validate(
        {
            "text": "evidence",
            "locator": {"kind": "pptx", "slide": 2},
            "content_hash": hashlib.sha256(b"evidence").hexdigest(),
        }
    )

    assert isinstance(chunk.locator, PptxLocator)

    with pytest.raises(ValidationError):
        EvidenceChunk.model_validate(
            {
                "text": "evidence",
                "locator": {"kind": "pptx", "slide": 2, "page": 9},
                "content_hash": hashlib.sha256(b"evidence").hexdigest(),
            }
        )


def test_text_canonicalization_preserves_internal_newlines_and_hashes_exact_output() -> None:
    locator = PptxLocator(slide=2)

    chunk = make_evidence_chunk("  第一行\r\n第二行\r第三行  ", locator)

    assert chunk.text == "第一行\n第二行\n第三行"
    assert chunk.content_hash == hashlib.sha256(chunk.text.encode("utf-8")).hexdigest()
    assert canonicalize_text("  keep  internal  spaces  ") == "keep  internal  spaces"


@pytest.mark.parametrize("text", ["", "   ", "\r\n\t"])
def test_empty_canonical_text_fails_with_neutral_error(text: str) -> None:
    with pytest.raises(EvidenceNormalizationError) as exc_info:
        make_evidence_chunk(text, PptxLocator(slide=1))

    assert exc_info.value.code is NormalizationErrorCode.EMPTY_EVIDENCE
    assert str(exc_info.value) == "Evidence normalization produced no usable content."


def test_evidence_chunk_rejects_hash_that_does_not_match_exact_text() -> None:
    with pytest.raises(ValidationError):
        EvidenceChunk(
            text="evidence",
            locator=PptxLocator(slide=1),
            content_hash="0" * 64,
        )


class FakeNormalizer:
    def normalize(
        self,
        original_path: Path,
        media_type: str,
        document_version_id: object,
    ) -> list[EvidenceChunk]:
        return [make_evidence_chunk("fixture", PptxLocator(slide=1))]


def test_evidence_normalizer_is_a_runtime_checkable_neutral_protocol() -> None:
    normalizer = FakeNormalizer()

    assert isinstance(normalizer, EvidenceNormalizer)
    assert normalizer.normalize(Path("fixture.pptx"), "test", uuid4())[0].text == "fixture"


def test_error_contract_exposes_only_neutral_code_and_message() -> None:
    error = EvidenceNormalizationError(NormalizationErrorCode.MODEL_UNAVAILABLE)

    assert error.code is NormalizationErrorCode.MODEL_UNAVAILABLE
    assert str(error) == "Evidence normalization dependency is unavailable."
    assert error.__cause__ is None
