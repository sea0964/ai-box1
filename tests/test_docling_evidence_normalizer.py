from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.docling_evidence_normalizer import (
    BackendNormalization,
    CandidateEvidence,
    ConversionStatus,
    DoclingEvidenceNormalizer,
    FixedDoclingBackend,
    DoclingLocatorMapper,
    LocalArtifactPreflight,
)
from app.evidence_normalizer import (
    EvidenceNormalizationError,
    NormalizationErrorCode,
    PdfLocator,
    PptxLocator,
)


SUPPORTED_MEDIA_TYPES = (
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
)


class FakeBackend:
    def __init__(
        self,
        result: BackendNormalization | None = None,
        error: Exception | None = None,
    ) -> None:
        self.result = result or successful_result()
        self.error = error
        self.calls: list[tuple[Path, str]] = []

    def convert(self, original_path: Path, media_type: str) -> BackendNormalization:
        self.calls.append((original_path, media_type))
        if self.error is not None:
            raise self.error
        return self.result


def successful_result(
    *candidates: CandidateEvidence,
) -> BackendNormalization:
    return BackendNormalization(
        status=ConversionStatus.SUCCESS,
        candidates=candidates
        or (CandidateEvidence(text="  fixture evidence  ", locator=PptxLocator(slide=1)),),
    )


def write_original(tmp_path: Path, name: str = "original.bin") -> Path:
    path = tmp_path / name
    path.write_bytes(b"immutable fixture")
    return path


def write_artifact_manifest(
    tmp_path: Path,
) -> tuple[Path, Path, Path]:
    tokenizer_root = tmp_path / "tokenizer"
    docling_artifacts_root = tmp_path / "docling-artifacts"
    layout_root = docling_artifacts_root / "fixture--layout"
    tableformer_root = docling_artifacts_root / "fixture--tableformer"
    rapidocr_root = docling_artifacts_root / "RapidOcr"
    tokenizer_root.mkdir()
    layout_root.mkdir(parents=True)
    tableformer_root.mkdir()
    rapidocr_root.mkdir()

    artifacts = {
        "tokenizer": (".", tokenizer_root, {"tokenizer.json": b"tokenizer"}),
        "layout": ("fixture--layout", layout_root, {"model.safetensors": b"layout"}),
        "tableformer": (
            "fixture--tableformer",
            tableformer_root,
            {"model_artifacts/tableformer/accurate/model.safetensors": b"tableformer"},
        ),
        "rapidocr": ("RapidOcr", rapidocr_root, {"det.onnx": b"ocr"}),
    }
    manifest: dict[str, object] = {"schema_version": 1}
    for name, (directory, root, files) in artifacts.items():
        digests: dict[str, str] = {}
        for relative_path, payload in files.items():
            artifact_path = root / relative_path
            artifact_path.parent.mkdir(parents=True, exist_ok=True)
            artifact_path.write_bytes(payload)
            digests[relative_path] = hashlib.sha256(payload).hexdigest()
        manifest[name] = {
            "source": f"fixture/{name}",
            "revision": "a" * 40 if name != "rapidocr" else "3.9.2",
            "directory": directory,
            "files": digests,
        }

    manifest_path = tmp_path / "normalizer-artifacts.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return manifest_path, tokenizer_root, docling_artifacts_root


@pytest.mark.parametrize("media_type", SUPPORTED_MEDIA_TYPES)
def test_supported_media_types_are_forwarded_without_document_version_id(
    tmp_path: Path,
    media_type: str,
) -> None:
    backend = FakeBackend()
    normalizer = DoclingEvidenceNormalizer(backend)
    original = write_original(tmp_path)
    document_version_id = uuid4()

    chunks = list(normalizer.normalize(original, media_type, document_version_id))

    assert backend.calls == [(original, media_type)]
    assert chunks[0].text == "fixture evidence"
    assert str(document_version_id) not in chunks[0].text
    assert str(document_version_id) not in chunks[0].locator.model_dump_json()


def test_unsupported_media_type_fails_before_backend_call(tmp_path: Path) -> None:
    backend = FakeBackend()
    normalizer = DoclingEvidenceNormalizer(backend)

    with pytest.raises(EvidenceNormalizationError) as exc_info:
        normalizer.normalize(write_original(tmp_path), "text/plain", uuid4())

    assert exc_info.value.code is NormalizationErrorCode.UNSUPPORTED_MEDIA_TYPE
    assert backend.calls == []


@pytest.mark.parametrize("invalid_kind", ["missing", "directory"])
def test_invalid_original_path_fails_without_disclosing_path(
    tmp_path: Path,
    invalid_kind: str,
) -> None:
    backend = FakeBackend()
    normalizer = DoclingEvidenceNormalizer(backend)
    original = tmp_path / "customer-secret-name.pdf"
    if invalid_kind == "directory":
        original.mkdir()

    with pytest.raises(EvidenceNormalizationError) as exc_info:
        normalizer.normalize(original, "application/pdf", uuid4())

    assert exc_info.value.code is NormalizationErrorCode.CONVERSION_FAILED
    assert str(original) not in str(exc_info.value)
    assert "customer-secret-name" not in str(exc_info.value)
    assert backend.calls == []


@pytest.mark.parametrize(
    ("status", "expected_code"),
    [
        (ConversionStatus.PARTIAL_SUCCESS, NormalizationErrorCode.PARTIAL_CONVERSION),
        (ConversionStatus.FAILED, NormalizationErrorCode.CONVERSION_FAILED),
    ],
)
def test_non_success_conversion_never_returns_partial_chunks(
    tmp_path: Path,
    status: ConversionStatus,
    expected_code: NormalizationErrorCode,
) -> None:
    result = BackendNormalization(
        status=status,
        candidates=(CandidateEvidence(text="must not escape", locator=PdfLocator(page=1)),),
    )
    normalizer = DoclingEvidenceNormalizer(FakeBackend(result))

    with pytest.raises(EvidenceNormalizationError) as exc_info:
        normalizer.normalize(write_original(tmp_path), "application/pdf", uuid4())

    assert exc_info.value.code is expected_code
    assert "must not escape" not in str(exc_info.value)


def test_backend_exception_is_sanitized_without_path_or_document_text(tmp_path: Path) -> None:
    original = write_original(tmp_path, "private-board-pack.pdf")
    backend_error = RuntimeError(f"{original}: salary=very-secret")
    normalizer = DoclingEvidenceNormalizer(FakeBackend(error=backend_error))

    with pytest.raises(EvidenceNormalizationError) as exc_info:
        normalizer.normalize(original, "application/pdf", uuid4())

    assert exc_info.value.code is NormalizationErrorCode.CONVERSION_FAILED
    assert str(original) not in str(exc_info.value)
    assert "salary" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


@pytest.mark.parametrize(
    "code",
    [
        NormalizationErrorCode.DEPENDENCY_UNAVAILABLE,
        NormalizationErrorCode.MODEL_UNAVAILABLE,
        NormalizationErrorCode.LOCATOR_MISSING,
        NormalizationErrorCode.LOCATOR_AMBIGUOUS,
    ],
)
def test_neutral_backend_errors_are_preserved(tmp_path: Path, code: NormalizationErrorCode) -> None:
    normalizer = DoclingEvidenceNormalizer(
        FakeBackend(error=EvidenceNormalizationError(code))
    )

    with pytest.raises(EvidenceNormalizationError) as exc_info:
        normalizer.normalize(write_original(tmp_path), "application/pdf", uuid4())

    assert exc_info.value.code is code


def test_success_with_no_candidates_fails_closed(tmp_path: Path) -> None:
    normalizer = DoclingEvidenceNormalizer(FakeBackend(successful_result()))
    normalizer.backend.result = BackendNormalization(
        status=ConversionStatus.SUCCESS,
        candidates=(),
    )

    with pytest.raises(EvidenceNormalizationError) as exc_info:
        normalizer.normalize(write_original(tmp_path), "application/pdf", uuid4())

    assert exc_info.value.code is NormalizationErrorCode.EMPTY_EVIDENCE


def test_empty_candidate_fails_entire_normalization(tmp_path: Path) -> None:
    result = successful_result(
        CandidateEvidence(text="valid", locator=PdfLocator(page=1)),
        CandidateEvidence(text="  \r\n ", locator=PdfLocator(page=1)),
    )
    normalizer = DoclingEvidenceNormalizer(FakeBackend(result))

    with pytest.raises(EvidenceNormalizationError) as exc_info:
        normalizer.normalize(write_original(tmp_path), "application/pdf", uuid4())

    assert exc_info.value.code is NormalizationErrorCode.EMPTY_EVIDENCE


def test_exact_duplicate_candidate_fails_instead_of_silent_deduplication(
    tmp_path: Path,
) -> None:
    candidate = CandidateEvidence(text="same evidence", locator=PdfLocator(page=1))
    normalizer = DoclingEvidenceNormalizer(
        FakeBackend(successful_result(candidate, candidate))
    )

    with pytest.raises(EvidenceNormalizationError) as exc_info:
        normalizer.normalize(write_original(tmp_path), "application/pdf", uuid4())

    assert exc_info.value.code is NormalizationErrorCode.INVALID_EVIDENCE


def test_same_text_at_different_locator_is_not_a_duplicate(tmp_path: Path) -> None:
    normalizer = DoclingEvidenceNormalizer(
        FakeBackend(
            successful_result(
                CandidateEvidence(text="repeated footer", locator=PdfLocator(page=1)),
                CandidateEvidence(text="repeated footer", locator=PdfLocator(page=2)),
            )
        )
    )

    chunks = list(
        normalizer.normalize(write_original(tmp_path), "application/pdf", uuid4())
    )

    assert [chunk.locator.page for chunk in chunks if isinstance(chunk.locator, PdfLocator)] == [1, 2]


def test_document_version_id_is_required_to_be_uuid_but_is_not_backend_payload(
    tmp_path: Path,
) -> None:
    backend = FakeBackend()
    normalizer = DoclingEvidenceNormalizer(backend)
    original = write_original(tmp_path)

    with pytest.raises(TypeError):
        normalizer.normalize(original, "application/pdf", "not-a-uuid")  # type: ignore[arg-type]

    assert backend.calls == []

    valid_id: UUID = uuid4()
    list(normalizer.normalize(original, "application/pdf", valid_id))
    assert backend.calls == [(original, "application/pdf")]


def test_office_artifact_preflight_only_requires_local_tokenizer(tmp_path: Path) -> None:
    manifest, tokenizer, _ = write_artifact_manifest(tmp_path)
    preflight = LocalArtifactPreflight(
        manifest_path=manifest,
        tokenizer_root=tokenizer,
        docling_artifacts_root=None,
        dependency_probe=lambda name: False,
    )

    preflight.verify(
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ocr_enabled=False,
    )


def test_pdf_artifact_preflight_requires_local_layout_snapshot(tmp_path: Path) -> None:
    manifest, tokenizer, _ = write_artifact_manifest(tmp_path)
    preflight = LocalArtifactPreflight(
        manifest_path=manifest,
        tokenizer_root=tokenizer,
        docling_artifacts_root=None,
    )

    with pytest.raises(EvidenceNormalizationError) as exc_info:
        preflight.verify("application/pdf", ocr_enabled=False)

    assert exc_info.value.code is NormalizationErrorCode.MODEL_UNAVAILABLE


def test_ocr_preflight_requires_models_and_onnxruntime(tmp_path: Path) -> None:
    manifest, tokenizer, docling_artifacts = write_artifact_manifest(tmp_path)
    without_onnx = LocalArtifactPreflight(
        manifest_path=manifest,
        tokenizer_root=tokenizer,
        docling_artifacts_root=docling_artifacts,
        dependency_probe=lambda name: name != "onnxruntime",
    )

    with pytest.raises(EvidenceNormalizationError) as exc_info:
        without_onnx.verify("application/pdf", ocr_enabled=True)

    assert exc_info.value.code is NormalizationErrorCode.DEPENDENCY_UNAVAILABLE

    with_onnx = LocalArtifactPreflight(
        manifest_path=manifest,
        tokenizer_root=tokenizer,
        docling_artifacts_root=docling_artifacts,
        dependency_probe=lambda name: name == "onnxruntime",
    )
    with_onnx.verify("application/pdf", ocr_enabled=True)


@pytest.mark.parametrize("failure", ["missing_manifest", "missing_file", "wrong_digest"])
def test_artifact_preflight_fails_closed_without_disclosing_paths(
    tmp_path: Path,
    failure: str,
) -> None:
    manifest, tokenizer, docling_artifacts = write_artifact_manifest(tmp_path)
    if failure == "missing_manifest":
        manifest.unlink()
    elif failure == "missing_file":
        (tokenizer / "tokenizer.json").unlink()
    else:
        (tokenizer / "tokenizer.json").write_bytes(b"tampered")

    preflight = LocalArtifactPreflight(
        manifest_path=manifest,
        tokenizer_root=tokenizer,
        docling_artifacts_root=docling_artifacts,
    )

    with pytest.raises(EvidenceNormalizationError) as exc_info:
        preflight.verify("application/pdf", ocr_enabled=False)

    assert exc_info.value.code is NormalizationErrorCode.MODEL_UNAVAILABLE
    assert str(tmp_path) not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def test_artifact_manifest_rejects_parent_traversal(tmp_path: Path) -> None:
    manifest, tokenizer, docling_artifacts = write_artifact_manifest(tmp_path)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["tokenizer"]["files"] = {"../outside": "0" * 64}
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    preflight = LocalArtifactPreflight(
        manifest_path=manifest,
        tokenizer_root=tokenizer,
        docling_artifacts_root=docling_artifacts,
    )

    with pytest.raises(EvidenceNormalizationError) as exc_info:
        preflight.verify("application/pdf", ocr_enabled=False)

    assert exc_info.value.code is NormalizationErrorCode.MODEL_UNAVAILABLE


@pytest.mark.parametrize("directory", ["../outside", "/absolute", r"windows\\path"])
def test_artifact_manifest_rejects_unsafe_directory(
    tmp_path: Path,
    directory: str,
) -> None:
    manifest, tokenizer, docling_artifacts = write_artifact_manifest(tmp_path)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["layout"]["directory"] = directory
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    preflight = LocalArtifactPreflight(
        manifest_path=manifest,
        tokenizer_root=tokenizer,
        docling_artifacts_root=docling_artifacts,
    )

    with pytest.raises(EvidenceNormalizationError) as exc_info:
        preflight.verify("application/pdf", ocr_enabled=False)

    assert exc_info.value.code is NormalizationErrorCode.MODEL_UNAVAILABLE


class FakeValue:
    def __init__(self, value: str) -> None:
        self.value = value


class FakeBoundingBox:
    def __init__(
        self,
        left: float,
        top: float,
        right: float,
        bottom: float,
        origin: str = "TOPLEFT",
    ) -> None:
        self.l = left
        self.t = top
        self.r = right
        self.b = bottom
        self.coord_origin = FakeValue(origin)


class FakeProvenance:
    def __init__(self, page_no: int, bbox: FakeBoundingBox) -> None:
        self.page_no = page_no
        self.bbox = bbox


class FakeReference:
    def __init__(self, target: object) -> None:
        self.target = target

    def resolve(self, document: object) -> object:
        return self.target


class FakeItem:
    def __init__(
        self,
        self_ref: str,
        provenance: list[FakeProvenance] | None = None,
        parent: FakeReference | None = None,
    ) -> None:
        self.self_ref = self_ref
        self.prov = provenance or []
        self.parent = parent


class FakeGroup:
    def __init__(
        self,
        label: str,
        name: str,
        parent: FakeReference | None = None,
    ) -> None:
        self.label = FakeValue(label)
        self.name = name
        self.parent = parent


class FakeSize:
    def __init__(self, height: float) -> None:
        self.height = height


class FakePage:
    def __init__(self, height: float) -> None:
        self.size = FakeSize(height)


class FakeDocument:
    def __init__(
        self,
        ordered_items: list[FakeItem],
        pages: dict[int, FakePage] | None = None,
    ) -> None:
        self.ordered_items = ordered_items
        self.pages = pages or {}

    def iterate_items(self, **kwargs: object) -> list[tuple[FakeItem, int]]:
        return [(item, 0) for item in self.ordered_items]


class FakeMeta:
    def __init__(
        self,
        doc_items: list[FakeItem],
        headings: list[str] | None = None,
    ) -> None:
        self.doc_items = doc_items
        self.headings = headings


class FakeChunk:
    def __init__(
        self,
        text: str,
        doc_items: list[FakeItem],
        headings: list[str] | None = None,
    ) -> None:
        self.text = text
        self.meta = FakeMeta(doc_items, headings)


class FakeArtifactPreflight:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    def verify(self, media_type: str, *, ocr_enabled: bool) -> None:
        self.calls.append((media_type, ocr_enabled))


class FakeConverter:
    def __init__(self, result: object) -> None:
        self.result = result
        self.calls: list[tuple[object, bool]] = []

    def convert(self, source: object, *, raises_on_error: bool) -> object:
        self.calls.append((source, raises_on_error))
        return self.result


class FakeChunker:
    def __init__(self, chunks: tuple[object, ...]) -> None:
        self.chunks = chunks
        self.documents: list[object] = []

    def chunk(self, document: object) -> tuple[object, ...]:
        self.documents.append(document)
        return self.chunks


def test_fixed_docling_backend_is_lazy_and_maps_successful_chunks(tmp_path: Path) -> None:
    media_type = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    original = write_original(tmp_path, "slides.pptx")
    item = FakeItem(
        "#/texts/0",
        [FakeProvenance(2, FakeBoundingBox(0, 0, 1, 1))],
    )
    document = FakeDocument([item])
    converter = FakeConverter(SimpleNamespace(status="success", document=document))
    chunker = FakeChunker((FakeChunk("slide evidence", [item]),))
    runtime = SimpleNamespace(
        converter=converter,
        chunker=chunker,
        document_stream_factory=lambda **kwargs: SimpleNamespace(**kwargs),
        success_status="success",
        partial_status="partial_success",
    )
    runtime_calls: list[None] = []
    preflight = FakeArtifactPreflight()
    backend = FixedDoclingBackend(
        preflight=preflight,  # type: ignore[arg-type]
        tokenizer_root=tmp_path / "tokenizer",
        docling_artifacts_root=tmp_path / "artifacts",
        ocr_enabled=True,
        runtime_factory=lambda: runtime_calls.append(None) or runtime,
    )

    assert runtime_calls == []
    result = backend.convert(original, media_type)

    assert runtime_calls == [None]
    assert preflight.calls == [(media_type, False)]
    converted_source, raises_on_error = converter.calls[0]
    assert raises_on_error is False
    assert converted_source.name == "original.pptx"
    assert converted_source.stream.getvalue() == b"immutable fixture"
    assert chunker.documents == [document]
    assert result == BackendNormalization(
        status=ConversionStatus.SUCCESS,
        candidates=(CandidateEvidence(text="slide evidence", locator=PptxLocator(slide=2)),),
    )


@pytest.mark.parametrize(
    ("docling_status", "expected_status"),
    [
        ("partial_success", ConversionStatus.PARTIAL_SUCCESS),
        ("failure", ConversionStatus.FAILED),
        ("skipped", ConversionStatus.FAILED),
    ],
)
def test_fixed_docling_backend_maps_non_success_without_chunking(
    tmp_path: Path,
    docling_status: str,
    expected_status: ConversionStatus,
) -> None:
    document = object()
    converter = FakeConverter(SimpleNamespace(status=docling_status, document=document))
    chunker = FakeChunker(())
    runtime = SimpleNamespace(
        converter=converter,
        chunker=chunker,
        document_stream_factory=lambda **kwargs: SimpleNamespace(**kwargs),
        success_status="success",
        partial_status="partial_success",
    )
    backend = FixedDoclingBackend(
        preflight=FakeArtifactPreflight(),  # type: ignore[arg-type]
        tokenizer_root=tmp_path / "tokenizer",
        docling_artifacts_root=tmp_path / "artifacts",
        ocr_enabled=True,
        runtime_factory=lambda: runtime,
    )

    result = backend.convert(write_original(tmp_path), "application/pdf")

    assert result == BackendNormalization(status=expected_status, candidates=())
    assert chunker.documents == []


def test_pdf_mapper_unions_same_page_bbox_and_converts_bottom_left_origin() -> None:
    first = FakeItem(
        "#/texts/0",
        [FakeProvenance(1, FakeBoundingBox(10, 90, 30, 60, "BOTTOMLEFT"))],
    )
    second = FakeItem(
        "#/texts/1",
        [FakeProvenance(1, FakeBoundingBox(25, 45, 50, 70))],
    )
    document = FakeDocument([first, second], pages={1: FakePage(height=100)})

    candidate = DoclingLocatorMapper(document, "application/pdf").map_chunk(
        FakeChunk("PDF evidence", [first, second])
    )

    assert candidate.locator.model_dump() == {
        "kind": "pdf",
        "page": 1,
        "bbox": {
            "left": 10.0,
            "top": 10.0,
            "right": 50.0,
            "bottom": 70.0,
            "coord_origin": "TOPLEFT",
        },
    }


def test_pdf_mapper_rejects_cross_page_missing_and_non_finite_provenance() -> None:
    first = FakeItem("#/texts/0", [FakeProvenance(1, FakeBoundingBox(0, 0, 1, 1))])
    second = FakeItem("#/texts/1", [FakeProvenance(2, FakeBoundingBox(0, 0, 1, 1))])
    document = FakeDocument([first, second], pages={1: FakePage(10), 2: FakePage(10)})
    mapper = DoclingLocatorMapper(document, "application/pdf")

    with pytest.raises(EvidenceNormalizationError) as ambiguous:
        mapper.map_chunk(FakeChunk("cross page", [first, second]))
    assert ambiguous.value.code is NormalizationErrorCode.LOCATOR_AMBIGUOUS

    with pytest.raises(EvidenceNormalizationError) as missing:
        mapper.map_chunk(FakeChunk("missing", [FakeItem("#/texts/2")]))
    assert missing.value.code is NormalizationErrorCode.LOCATOR_MISSING

    invalid_item = FakeItem(
        "#/texts/3",
        [FakeProvenance(1, FakeBoundingBox(0, 0, float("nan"), 1))],
    )
    with pytest.raises(EvidenceNormalizationError) as invalid:
        mapper.map_chunk(FakeChunk("invalid", [invalid_item]))
    assert invalid.value.code is NormalizationErrorCode.INVALID_EVIDENCE


def test_pptx_mapper_uses_unique_one_based_slide_and_rejects_cross_slide() -> None:
    first = FakeItem("#/texts/0", [FakeProvenance(2, FakeBoundingBox(0, 0, 1, 1))])
    same_slide = FakeItem("#/texts/1", [FakeProvenance(2, FakeBoundingBox(2, 2, 3, 3))])
    other_slide = FakeItem("#/texts/2", [FakeProvenance(3, FakeBoundingBox(0, 0, 1, 1))])
    media_type = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    mapper = DoclingLocatorMapper(FakeDocument([first, same_slide, other_slide]), media_type)

    candidate = mapper.map_chunk(FakeChunk("slide evidence", [first, same_slide]))
    assert candidate.locator == PptxLocator(slide=2)

    with pytest.raises(EvidenceNormalizationError) as exc_info:
        mapper.map_chunk(FakeChunk("cross slide", [first, other_slide]))
    assert exc_info.value.code is NormalizationErrorCode.LOCATOR_AMBIGUOUS


def test_xlsx_mapper_uses_nearest_sheet_and_converts_half_open_cell_bbox() -> None:
    sheet = FakeGroup("sheet", "  營收表  ")
    nested = FakeGroup("section", "table wrapper", parent=FakeReference(sheet))
    table = FakeItem(
        "#/tables/0",
        [FakeProvenance(1, FakeBoundingBox(0, 1, 6, 20))],
        parent=FakeReference(nested),
    )
    media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    candidate = DoclingLocatorMapper(FakeDocument([table]), media_type).map_chunk(
        FakeChunk("table", [table])
    )

    assert candidate.locator.model_dump() == {
        "kind": "xlsx",
        "sheet": "營收表",
        "row_start": 2,
        "row_end": 20,
        "column_start": 1,
        "column_end": 6,
    }


def test_xlsx_mapper_rejects_cross_sheet_missing_sheet_and_fractional_cells() -> None:
    sheet_a = FakeGroup("sheet", "A")
    sheet_b = FakeGroup("sheet", "B")
    item_a = FakeItem(
        "#/tables/0",
        [FakeProvenance(1, FakeBoundingBox(0, 0, 2, 2))],
        parent=FakeReference(sheet_a),
    )
    item_b = FakeItem(
        "#/tables/1",
        [FakeProvenance(2, FakeBoundingBox(0, 0, 2, 2))],
        parent=FakeReference(sheet_b),
    )
    missing = FakeItem(
        "#/tables/2",
        [FakeProvenance(3, FakeBoundingBox(0, 0, 2, 2))],
    )
    fractional = FakeItem(
        "#/tables/3",
        [FakeProvenance(4, FakeBoundingBox(0.5, 0, 2, 2))],
        parent=FakeReference(sheet_a),
    )
    media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    mapper = DoclingLocatorMapper(
        FakeDocument([item_a, item_b, missing, fractional]),
        media_type,
    )

    with pytest.raises(EvidenceNormalizationError) as cross_sheet:
        mapper.map_chunk(FakeChunk("cross", [item_a, item_b]))
    assert cross_sheet.value.code is NormalizationErrorCode.LOCATOR_AMBIGUOUS

    with pytest.raises(EvidenceNormalizationError) as no_sheet:
        mapper.map_chunk(FakeChunk("missing", [missing]))
    assert no_sheet.value.code is NormalizationErrorCode.LOCATOR_MISSING

    with pytest.raises(EvidenceNormalizationError) as invalid_cells:
        mapper.map_chunk(FakeChunk("fractional", [fractional]))
    assert invalid_cells.value.code is NormalizationErrorCode.INVALID_EVIDENCE


def test_docx_mapper_uses_heading_path_and_document_order_block_range() -> None:
    first = FakeItem("#/texts/0")
    second = FakeItem("#/texts/1")
    third = FakeItem("#/texts/2")
    media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    mapper = DoclingLocatorMapper(FakeDocument([first, second, third]), media_type)

    candidate = mapper.map_chunk(
        FakeChunk("docx evidence", [second, third], [" 員工手冊 ", " 請假規則 "])
    )

    assert candidate.locator.model_dump() == {
        "kind": "docx",
        "heading_path": ("員工手冊", "請假規則"),
        "block_start": 2,
        "block_end": 3,
    }


def test_docx_repeated_heading_is_distinguished_by_block_range() -> None:
    first = FakeItem("#/texts/0")
    second = FakeItem("#/texts/1")
    third = FakeItem("#/texts/2")
    media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    mapper = DoclingLocatorMapper(FakeDocument([first, second, third]), media_type)

    first_occurrence = mapper.map_chunk(FakeChunk("first", [first], ["重複標題"]))
    second_occurrence = mapper.map_chunk(FakeChunk("second", [third], ["重複標題"]))

    assert first_occurrence.locator.heading_path == second_occurrence.locator.heading_path
    assert first_occurrence.locator.block_start == 1
    assert second_occurrence.locator.block_start == 3


def test_docx_mapper_rejects_unknown_or_duplicate_document_items() -> None:
    first = FakeItem("#/texts/0")
    unknown = FakeItem("#/texts/99")
    media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    mapper = DoclingLocatorMapper(FakeDocument([first]), media_type)

    with pytest.raises(EvidenceNormalizationError) as missing:
        mapper.map_chunk(FakeChunk("unknown", [unknown]))
    assert missing.value.code is NormalizationErrorCode.LOCATOR_MISSING

    with pytest.raises(EvidenceNormalizationError) as invalid:
        mapper.map_chunk(FakeChunk("duplicate", [first, first]))
    assert invalid.value.code is NormalizationErrorCode.INVALID_EVIDENCE
