from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from uuid import uuid4

import pytest


if os.environ.get("RUN_DOCLING_COMPATIBILITY") != "1":
    pytest.skip(
        "set RUN_DOCLING_COMPATIBILITY=1 in the isolated normalizer environment",
        allow_module_level=True,
    )

from app.docling_evidence_normalizer import (  # noqa: E402
    DOCX_MEDIA_TYPE,
    PDF_MEDIA_TYPE,
    PPTX_MEDIA_TYPE,
    XLSX_MEDIA_TYPE,
    DoclingEvidenceNormalizer,
    FixedDoclingBackend,
    LocalArtifactPreflight,
)
from app.evidence_normalizer import (  # noqa: E402
    DocxLocator,
    EvidenceNormalizationError,
    PdfLocator,
    PptxLocator,
    XlsxLocator,
)
from evidence_fixture_factory import (  # noqa: E402
    write_digital_pdf_fixture,
    write_docx_fixture,
    write_pptx_fixture,
    write_scanned_pdf_fixture,
    write_xlsx_fixture,
)


ROOT = Path(__file__).resolve().parents[1]
TOKENIZER_ROOT = Path(os.environ["AIBOX_NORMALIZER_TOKENIZER_ROOT"])
DOCLING_ARTIFACTS_ROOT = Path(os.environ["AIBOX_DOCLING_ARTIFACTS_ROOT"])


def _load_demo_runner():
    path = ROOT / "scripts" / "product-manual-upload-smoke.py"
    spec = importlib.util.spec_from_file_location(
        "product_manual_upload_docling_compatibility",
        path,
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _normalizer(*, ocr_enabled: bool) -> DoclingEvidenceNormalizer:
    preflight = LocalArtifactPreflight(
        manifest_path=ROOT / "gateway" / "normalizer-artifacts.json",
        tokenizer_root=TOKENIZER_ROOT,
        docling_artifacts_root=DOCLING_ARTIFACTS_ROOT,
    )
    return DoclingEvidenceNormalizer(
        FixedDoclingBackend(
            preflight=preflight,
            tokenizer_root=TOKENIZER_ROOT,
            docling_artifacts_root=DOCLING_ARTIFACTS_ROOT,
            ocr_enabled=ocr_enabled,
            num_threads=2,
        )
    )


@pytest.fixture(scope="module")
def digital_normalizer() -> DoclingEvidenceNormalizer:
    return _normalizer(ocr_enabled=False)


@pytest.fixture(scope="module")
def ocr_normalizer() -> DoclingEvidenceNormalizer:
    return _normalizer(ocr_enabled=True)


def test_real_docx_preserves_heading_and_block_locators(
    tmp_path: Path,
    digital_normalizer: DoclingEvidenceNormalizer,
) -> None:
    original = write_docx_fixture(tmp_path / "fixture.docx")

    chunks = digital_normalizer.normalize(original, DOCX_MEDIA_TYPE, uuid4())

    locators = [chunk.locator for chunk in chunks]
    assert locators and all(isinstance(locator, DocxLocator) for locator in locators)
    repeated = [
        locator
        for locator in locators
        if locator.heading_path and locator.heading_path[-1] == "重複標題"
    ]
    assert len(repeated) >= 2
    assert len({(locator.block_start, locator.block_end) for locator in repeated}) >= 2


def test_real_xlsx_preserves_sheet_and_cell_ranges(
    tmp_path: Path,
    digital_normalizer: DoclingEvidenceNormalizer,
) -> None:
    original = write_xlsx_fixture(tmp_path / "fixture.xlsx")

    chunks = digital_normalizer.normalize(original, XLSX_MEDIA_TYPE, uuid4())

    locators = [chunk.locator for chunk in chunks]
    assert locators and all(isinstance(locator, XlsxLocator) for locator in locators)
    assert {locator.sheet for locator in locators} == {"營收表", "庫存表"}
    assert all(locator.row_start <= locator.row_end for locator in locators)
    assert all(locator.column_start <= locator.column_end for locator in locators)


def test_real_pptx_never_merges_repeated_titles_across_slides(
    tmp_path: Path,
    digital_normalizer: DoclingEvidenceNormalizer,
) -> None:
    original = write_pptx_fixture(tmp_path / "fixture.pptx")

    chunks = digital_normalizer.normalize(original, PPTX_MEDIA_TYPE, uuid4())

    locators = [chunk.locator for chunk in chunks]
    assert locators and all(isinstance(locator, PptxLocator) for locator in locators)
    assert {locator.slide for locator in locators} == {1, 2, 3}


def test_real_digital_pdf_preserves_unique_one_based_pages(
    tmp_path: Path,
    digital_normalizer: DoclingEvidenceNormalizer,
) -> None:
    original = write_digital_pdf_fixture(tmp_path / "fixture.pdf")

    chunks = digital_normalizer.normalize(original, PDF_MEDIA_TYPE, uuid4())

    locators = [chunk.locator for chunk in chunks]
    assert locators and all(isinstance(locator, PdfLocator) for locator in locators)
    assert {locator.page for locator in locators} == {1, 2}


def test_demo_runner_four_format_fixtures_pass_pinned_docling(
    tmp_path: Path,
    digital_normalizer: DoclingEvidenceNormalizer,
) -> None:
    marker = "fixed compatibility marker"
    fixtures = _load_demo_runner().build_demo_fixtures(marker)
    cases = {
        "PDF": ("fixture.pdf", PDF_MEDIA_TYPE, PdfLocator),
        "DOCX": ("fixture.docx", DOCX_MEDIA_TYPE, DocxLocator),
        "XLSX": ("fixture.xlsx", XLSX_MEDIA_TYPE, XlsxLocator),
        "PPTX": ("fixture.pptx", PPTX_MEDIA_TYPE, PptxLocator),
    }

    for format_name, (filename, media_type, locator_type) in cases.items():
        original = tmp_path / filename
        original.write_bytes(fixtures[format_name])
        chunks = digital_normalizer.normalize(original, media_type, uuid4())

        assert chunks
        assert marker in " ".join(chunk.text for chunk in chunks).lower()
        assert all(isinstance(chunk.locator, locator_type) for chunk in chunks)
        marker_chunks = [chunk for chunk in chunks if marker in chunk.text.lower()]
        for chunk in chunks:
            locator = chunk.locator
            if isinstance(locator, PdfLocator):
                assert locator.page >= 1
            elif isinstance(locator, DocxLocator):
                assert locator.block_start <= locator.block_end
            elif isinstance(locator, XlsxLocator):
                assert locator.sheet
                assert locator.row_start <= locator.row_end
                assert locator.column_start <= locator.column_end
            else:
                assert isinstance(locator, PptxLocator)
                assert locator.slide >= 1
        if format_name == "DOCX":
            assert marker_chunks
            assert all(chunk.locator.heading_path for chunk in marker_chunks)


def test_real_scanned_pdf_fails_closed_when_ocr_is_disabled(
    tmp_path: Path,
    digital_normalizer: DoclingEvidenceNormalizer,
) -> None:
    original = write_scanned_pdf_fixture(tmp_path / "scanned.pdf")

    with pytest.raises(EvidenceNormalizationError):
        digital_normalizer.normalize(original, PDF_MEDIA_TYPE, uuid4())


def test_real_scanned_pdf_yields_located_evidence_when_ocr_is_enabled(
    tmp_path: Path,
    ocr_normalizer: DoclingEvidenceNormalizer,
) -> None:
    original = write_scanned_pdf_fixture(tmp_path / "scanned.pdf")

    chunks = ocr_normalizer.normalize(original, PDF_MEDIA_TYPE, uuid4())

    assert chunks
    assert all(isinstance(chunk.locator, PdfLocator) for chunk in chunks)
    assert all(chunk.locator.page == 1 for chunk in chunks)
    assert "OFFLINE OCR" in " ".join(chunk.text for chunk in chunks).upper()
