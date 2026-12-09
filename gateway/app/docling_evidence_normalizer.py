from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from enum import StrEnum
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Callable, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError, field_validator

from app.evidence_normalizer import (
    DocxLocator,
    EvidenceChunk,
    EvidenceLocator,
    EvidenceNormalizationError,
    NormalizationErrorCode,
    PdfBoundingBox,
    PdfLocator,
    PptxLocator,
    XlsxLocator,
    make_evidence_chunk,
)


SUPPORTED_MEDIA_TYPES = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }
)
PDF_MEDIA_TYPE = "application/pdf"
DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
_MEDIA_EXTENSIONS = {
    PDF_MEDIA_TYPE: "pdf",
    DOCX_MEDIA_TYPE: "docx",
    XLSX_MEDIA_TYPE: "xlsx",
    PPTX_MEDIA_TYPE: "pptx",
}


class ConversionStatus(StrEnum):
    SUCCESS = "SUCCESS"
    PARTIAL_SUCCESS = "PARTIAL_SUCCESS"
    FAILED = "FAILED"


@dataclass(frozen=True)
class CandidateEvidence:
    text: str
    locator: EvidenceLocator


@dataclass(frozen=True)
class BackendNormalization:
    status: ConversionStatus
    candidates: tuple[CandidateEvidence, ...]


class NormalizationBackend(Protocol):
    def convert(self, original_path: Path, media_type: str) -> BackendNormalization: ...


class _ArtifactSet(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: StrictStr = Field(min_length=1)
    revision: StrictStr = Field(min_length=1)
    directory: StrictStr = Field(min_length=1)
    files: dict[StrictStr, StrictStr]

    @field_validator("directory")
    @classmethod
    def validate_directory(cls, directory: str) -> str:
        if directory == ".":
            return directory
        path = PurePosixPath(directory)
        if (
            "\\" in directory
            or path.is_absolute()
            or any(part in {"", ".", ".."} for part in path.parts)
        ):
            raise ValueError("artifact directory must be a safe relative POSIX path")
        return directory

    @field_validator("files")
    @classmethod
    def validate_files(cls, files: dict[str, str]) -> dict[str, str]:
        if not files:
            raise ValueError("artifact file list must not be empty")
        for relative_path, digest in files.items():
            path = PurePosixPath(relative_path)
            if (
                not relative_path
                or "\\" in relative_path
                or path.is_absolute()
                or any(part in {"", ".", ".."} for part in path.parts)
            ):
                raise ValueError("artifact path must be a safe relative POSIX path")
            if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
                raise ValueError("artifact digest must be lowercase SHA-256")
        return files


class _ArtifactManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    tokenizer: _ArtifactSet
    layout: _ArtifactSet
    tableformer: _ArtifactSet
    rapidocr: _ArtifactSet


class LocalArtifactPreflight:
    def __init__(
        self,
        *,
        manifest_path: Path,
        tokenizer_root: Path,
        docling_artifacts_root: Path | None,
        dependency_probe: Callable[[str], bool] | None = None,
    ) -> None:
        self.manifest_path = manifest_path
        self.tokenizer_root = tokenizer_root
        self.docling_artifacts_root = docling_artifacts_root
        self.dependency_probe = dependency_probe or (
            lambda module_name: find_spec(module_name) is not None
        )
        self._manifest: _ArtifactManifest | None = None
        self._verified_profiles: set[tuple[str, bool]] = set()

    def verify(self, media_type: str, *, ocr_enabled: bool) -> None:
        profile = (media_type, ocr_enabled)
        if profile in self._verified_profiles:
            return

        manifest = self._load_manifest()
        self._verify_artifact_set(self.tokenizer_root, manifest.tokenizer)
        if media_type == "application/pdf":
            self._verify_artifact_set(self.docling_artifacts_root, manifest.layout)
            self._verify_artifact_set(self.docling_artifacts_root, manifest.tableformer)
        if ocr_enabled:
            self._verify_artifact_set(
                self.docling_artifacts_root,
                manifest.rapidocr,
            )
            try:
                onnxruntime_available = self.dependency_probe("onnxruntime")
            except Exception:
                onnxruntime_available = False
            if not onnxruntime_available:
                raise EvidenceNormalizationError(
                    NormalizationErrorCode.DEPENDENCY_UNAVAILABLE
                )

        self._verified_profiles.add(profile)

    def _load_manifest(self) -> _ArtifactManifest:
        if self._manifest is not None:
            return self._manifest
        try:
            payload = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            manifest = _ArtifactManifest.model_validate(payload)
        except Exception:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.MODEL_UNAVAILABLE
            ) from None
        self._manifest = manifest
        return manifest

    @staticmethod
    def _verify_artifact_set(root: Path | None, artifact_set: _ArtifactSet) -> None:
        if root is None:
            raise EvidenceNormalizationError(NormalizationErrorCode.MODEL_UNAVAILABLE)

        artifact_root = (
            root
            if artifact_set.directory == "."
            else root.joinpath(*PurePosixPath(artifact_set.directory).parts)
        )
        for relative_path, expected_digest in artifact_set.files.items():
            try:
                path = artifact_root.joinpath(*PurePosixPath(relative_path).parts)
                if not path.is_file():
                    raise OSError("artifact is not a regular file")
                digest = hashlib.sha256()
                with path.open("rb") as artifact:
                    while chunk := artifact.read(1024 * 1024):
                        digest.update(chunk)
                if digest.hexdigest() != expected_digest:
                    raise ValueError("artifact digest mismatch")
            except Exception:
                raise EvidenceNormalizationError(
                    NormalizationErrorCode.MODEL_UNAVAILABLE
                ) from None


@dataclass(frozen=True)
class _DoclingRuntime:
    converter: object
    chunker: object
    document_stream_factory: Callable[..., object]
    success_status: object
    partial_status: object


class FixedDoclingBackend:
    def __init__(
        self,
        *,
        preflight: LocalArtifactPreflight,
        tokenizer_root: Path,
        docling_artifacts_root: Path,
        ocr_enabled: bool,
        max_tokens: int = 512,
        num_threads: int = 2,
        runtime_factory: Callable[[], _DoclingRuntime] | None = None,
    ) -> None:
        if max_tokens <= 0 or num_threads <= 0:
            raise ValueError("normalizer limits must be positive")
        self.preflight = preflight
        self.tokenizer_root = tokenizer_root
        self.docling_artifacts_root = docling_artifacts_root
        self.ocr_enabled = ocr_enabled
        self.max_tokens = max_tokens
        self.num_threads = num_threads
        self._runtime_factory = runtime_factory or self._build_runtime
        self._runtime: _DoclingRuntime | None = None

    def convert(self, original_path: Path, media_type: str) -> BackendNormalization:
        if media_type not in SUPPORTED_MEDIA_TYPES:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.UNSUPPORTED_MEDIA_TYPE
            )
        self.preflight.verify(
            media_type,
            ocr_enabled=self.ocr_enabled and media_type == PDF_MEDIA_TYPE,
        )
        runtime = self._get_runtime()
        extension = _MEDIA_EXTENSIONS[media_type]
        source = runtime.document_stream_factory(
            name=f"original.{extension}",
            stream=BytesIO(original_path.read_bytes()),
        )
        conversion = runtime.converter.convert(source, raises_on_error=False)  # type: ignore[attr-defined]

        if conversion.status == runtime.partial_status:
            return BackendNormalization(
                status=ConversionStatus.PARTIAL_SUCCESS,
                candidates=(),
            )
        if conversion.status != runtime.success_status:
            return BackendNormalization(status=ConversionStatus.FAILED, candidates=())

        mapper = DoclingLocatorMapper(conversion.document, media_type)
        candidates = tuple(
            mapper.map_chunk(chunk)
            for chunk in runtime.chunker.chunk(conversion.document)  # type: ignore[attr-defined]
        )
        return BackendNormalization(
            status=ConversionStatus.SUCCESS,
            candidates=candidates,
        )

    def _get_runtime(self) -> _DoclingRuntime:
        if self._runtime is None:
            self._runtime = self._runtime_factory()
        return self._runtime

    def _build_runtime(self) -> _DoclingRuntime:
        from docling.backend.docling_parse_backend import DoclingParseDocumentBackend
        from docling.datamodel.accelerator_options import AcceleratorOptions
        from docling.datamodel.base_models import (
            ConversionStatus as DoclingConversionStatus,
            InputFormat,
        )
        from docling.datamodel.pipeline_options import (
            OcrMode,
            PdfPipelineOptions,
            RapidOcrOptions,
        )
        from docling.document_converter import DocumentConverter, PdfFormatOption
        from docling_core.transforms.chunker import HybridChunker
        from docling_core.transforms.chunker.tokenizer.huggingface import (
            HuggingFaceTokenizer,
        )
        from docling_core.types.io import DocumentStream
        from transformers import AutoTokenizer

        tokenizer = AutoTokenizer.from_pretrained(
            str(self.tokenizer_root),
            local_files_only=True,
        )
        chunker_tokenizer = HuggingFaceTokenizer(
            tokenizer=tokenizer,
            max_tokens=self.max_tokens,
        )
        chunker = HybridChunker(
            tokenizer=chunker_tokenizer,
            merge_peers=False,
        )
        accelerator = AcceleratorOptions(
            device="cpu",
            num_threads=self.num_threads,
        )
        pdf_options = PdfPipelineOptions(
            accelerator_options=accelerator,
            enable_remote_services=False,
            allow_external_plugins=False,
            artifacts_path=self.docling_artifacts_root,
            do_ocr=self.ocr_enabled,
            ocr_options=RapidOcrOptions(
                mode=OcrMode.FULL_PAGE,
                lang=["ch"],
                backend="onnxruntime",
            ),
            do_table_structure=True,
            do_picture_classification=False,
            do_picture_description=False,
            do_chart_extraction=False,
            do_code_enrichment=False,
            do_formula_enrichment=False,
            ocr_batch_size=1,
            layout_batch_size=1,
            table_batch_size=1,
            queue_max_size=10,
        )
        converter = DocumentConverter(
            allowed_formats=[
                InputFormat.PDF,
                InputFormat.DOCX,
                InputFormat.XLSX,
                InputFormat.PPTX,
            ],
            format_options={
                InputFormat.PDF: PdfFormatOption(
                    pipeline_options=pdf_options,
                    backend=DoclingParseDocumentBackend,
                ),
            },
        )
        return _DoclingRuntime(
            converter=converter,
            chunker=chunker,
            document_stream_factory=DocumentStream,
            success_status=DoclingConversionStatus.SUCCESS,
            partial_status=DoclingConversionStatus.PARTIAL_SUCCESS,
        )


class DoclingLocatorMapper:
    def __init__(self, document: object, media_type: str) -> None:
        self.document = document
        self.media_type = media_type
        self._block_index = self._build_block_index() if media_type == DOCX_MEDIA_TYPE else {}

    def map_chunk(self, chunk: object) -> CandidateEvidence:
        try:
            text = getattr(chunk, "text")
            items = self._chunk_items(chunk)
            if self.media_type == PDF_MEDIA_TYPE:
                locator: EvidenceLocator = self._pdf_locator(items)
            elif self.media_type == PPTX_MEDIA_TYPE:
                locator = self._pptx_locator(items)
            elif self.media_type == XLSX_MEDIA_TYPE:
                locator = self._xlsx_locator(items)
            elif self.media_type == DOCX_MEDIA_TYPE:
                locator = self._docx_locator(chunk, items)
            else:
                raise EvidenceNormalizationError(
                    NormalizationErrorCode.UNSUPPORTED_MEDIA_TYPE
                )
            if not isinstance(text, str):
                raise EvidenceNormalizationError(
                    NormalizationErrorCode.INVALID_EVIDENCE
                )
            return CandidateEvidence(text=text, locator=locator)
        except EvidenceNormalizationError:
            raise
        except Exception:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.INVALID_EVIDENCE
            ) from None

    @staticmethod
    def _chunk_items(chunk: object) -> tuple[object, ...]:
        meta = getattr(chunk, "meta", None)
        items = getattr(meta, "doc_items", None)
        if not isinstance(items, (list, tuple)) or not items:
            raise EvidenceNormalizationError(NormalizationErrorCode.LOCATOR_MISSING)
        return tuple(items)

    @staticmethod
    def _provenances(items: tuple[object, ...]) -> tuple[object, ...]:
        provenances: list[object] = []
        for item in items:
            item_provenances = getattr(item, "prov", None)
            if not isinstance(item_provenances, (list, tuple)) or not item_provenances:
                raise EvidenceNormalizationError(
                    NormalizationErrorCode.LOCATOR_MISSING
                )
            provenances.extend(item_provenances)
        return tuple(provenances)

    @staticmethod
    def _unique_page(provenances: tuple[object, ...]) -> int:
        pages: set[int] = set()
        for provenance in provenances:
            page_no = getattr(provenance, "page_no", None)
            if isinstance(page_no, bool) or not isinstance(page_no, int) or page_no <= 0:
                raise EvidenceNormalizationError(
                    NormalizationErrorCode.INVALID_EVIDENCE
                )
            pages.add(page_no)
        if not pages:
            raise EvidenceNormalizationError(NormalizationErrorCode.LOCATOR_MISSING)
        if len(pages) != 1:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.LOCATOR_AMBIGUOUS
            )
        return next(iter(pages))

    def _pdf_locator(self, items: tuple[object, ...]) -> PdfLocator:
        provenances = self._provenances(items)
        page = self._unique_page(provenances)
        boxes = [self._pdf_box(provenance, page) for provenance in provenances]
        try:
            bbox = PdfBoundingBox(
                left=min(box.left for box in boxes),
                top=min(box.top for box in boxes),
                right=max(box.right for box in boxes),
                bottom=max(box.bottom for box in boxes),
            )
            return PdfLocator(page=page, bbox=bbox)
        except ValidationError:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.INVALID_EVIDENCE
            ) from None

    def _pdf_box(self, provenance: object, page: int) -> PdfBoundingBox:
        bbox = getattr(provenance, "bbox", None)
        if bbox is None:
            raise EvidenceNormalizationError(NormalizationErrorCode.LOCATOR_MISSING)
        try:
            left = float(bbox.l)
            top_coordinate = float(bbox.t)
            right = float(bbox.r)
            bottom_coordinate = float(bbox.b)
            origin = self._enum_value(bbox.coord_origin)
        except (AttributeError, TypeError, ValueError):
            raise EvidenceNormalizationError(
                NormalizationErrorCode.INVALID_EVIDENCE
            ) from None
        if not all(
            math.isfinite(value)
            for value in (left, top_coordinate, right, bottom_coordinate)
        ):
            raise EvidenceNormalizationError(
                NormalizationErrorCode.INVALID_EVIDENCE
            )

        if origin == "TOPLEFT":
            top = top_coordinate
            bottom = bottom_coordinate
        elif origin == "BOTTOMLEFT":
            page_height = self._page_height(page)
            top = page_height - top_coordinate
            bottom = page_height - bottom_coordinate
        else:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.INVALID_EVIDENCE
            )

        try:
            return PdfBoundingBox(
                left=left,
                top=top,
                right=right,
                bottom=bottom,
            )
        except ValidationError:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.INVALID_EVIDENCE
            ) from None

    def _page_height(self, page: int) -> float:
        try:
            pages = getattr(self.document, "pages")
            page_height = float(pages[page].size.height)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise EvidenceNormalizationError(
                NormalizationErrorCode.LOCATOR_MISSING
            ) from None
        if not math.isfinite(page_height) or page_height <= 0:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.INVALID_EVIDENCE
            )
        return page_height

    def _pptx_locator(self, items: tuple[object, ...]) -> PptxLocator:
        provenances = self._provenances(items)
        slide = self._unique_page(provenances)
        return PptxLocator(slide=slide)

    def _xlsx_locator(self, items: tuple[object, ...]) -> XlsxLocator:
        sheets = {self._sheet_name(item) for item in items}
        if len(sheets) != 1:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.LOCATOR_AMBIGUOUS
            )
        sheet = next(iter(sheets))
        provenances = self._provenances(items)
        cell_boxes = [self._cell_box(provenance) for provenance in provenances]
        left = min(box[0] for box in cell_boxes)
        top = min(box[1] for box in cell_boxes)
        right = max(box[2] for box in cell_boxes)
        bottom = max(box[3] for box in cell_boxes)
        try:
            return XlsxLocator(
                sheet=sheet,
                row_start=top + 1,
                row_end=bottom,
                column_start=left + 1,
                column_end=right,
            )
        except ValidationError:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.INVALID_EVIDENCE
            ) from None

    def _sheet_name(self, item: object) -> str:
        current = item
        seen: set[int] = set()
        for _ in range(100):
            parent_ref = getattr(current, "parent", None)
            if parent_ref is None:
                break
            try:
                parent = parent_ref.resolve(self.document)
            except Exception:
                raise EvidenceNormalizationError(
                    NormalizationErrorCode.LOCATOR_MISSING
                ) from None
            if id(parent) in seen:
                raise EvidenceNormalizationError(
                    NormalizationErrorCode.INVALID_EVIDENCE
                )
            seen.add(id(parent))
            if self._enum_value(getattr(parent, "label", None)) == "sheet":
                name = getattr(parent, "name", None)
                if not isinstance(name, str) or not name.strip():
                    raise EvidenceNormalizationError(
                        NormalizationErrorCode.INVALID_EVIDENCE
                    )
                return name.strip()
            current = parent
        raise EvidenceNormalizationError(NormalizationErrorCode.LOCATOR_MISSING)

    @staticmethod
    def _cell_box(provenance: object) -> tuple[int, int, int, int]:
        bbox = getattr(provenance, "bbox", None)
        if bbox is None:
            raise EvidenceNormalizationError(NormalizationErrorCode.LOCATOR_MISSING)
        try:
            origin = DoclingLocatorMapper._enum_value(bbox.coord_origin)
            values = tuple(float(value) for value in (bbox.l, bbox.t, bbox.r, bbox.b))
        except (AttributeError, TypeError, ValueError):
            raise EvidenceNormalizationError(
                NormalizationErrorCode.INVALID_EVIDENCE
            ) from None
        if (
            origin != "TOPLEFT"
            or not all(math.isfinite(value) and value.is_integer() for value in values)
        ):
            raise EvidenceNormalizationError(
                NormalizationErrorCode.INVALID_EVIDENCE
            )
        left, top, right, bottom = (int(value) for value in values)
        if left < 0 or top < 0 or right <= left or bottom <= top:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.INVALID_EVIDENCE
            )
        return left, top, right, bottom

    def _docx_locator(self, chunk: object, items: tuple[object, ...]) -> DocxLocator:
        indices: list[int] = []
        refs: set[str] = set()
        for item in items:
            self_ref = getattr(item, "self_ref", None)
            if not isinstance(self_ref, str) or self_ref not in self._block_index:
                raise EvidenceNormalizationError(
                    NormalizationErrorCode.LOCATOR_MISSING
                )
            if self_ref in refs:
                raise EvidenceNormalizationError(
                    NormalizationErrorCode.INVALID_EVIDENCE
                )
            refs.add(self_ref)
            indices.append(self._block_index[self_ref])
        if indices != sorted(indices):
            raise EvidenceNormalizationError(
                NormalizationErrorCode.INVALID_EVIDENCE
            )

        headings = getattr(getattr(chunk, "meta", None), "headings", None) or ()
        if not isinstance(headings, (list, tuple)):
            raise EvidenceNormalizationError(
                NormalizationErrorCode.INVALID_EVIDENCE
            )
        try:
            return DocxLocator(
                heading_path=tuple(headings),
                block_start=min(indices),
                block_end=max(indices),
            )
        except ValidationError:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.INVALID_EVIDENCE
            ) from None

    def _build_block_index(self) -> dict[str, int]:
        try:
            ordered_items = self.document.iterate_items(with_groups=False)
        except Exception:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.LOCATOR_MISSING
            ) from None
        block_index: dict[str, int] = {}
        for item, _ in ordered_items:
            self_ref = getattr(item, "self_ref", None)
            if not isinstance(self_ref, str) or self_ref in block_index:
                raise EvidenceNormalizationError(
                    NormalizationErrorCode.INVALID_EVIDENCE
                )
            block_index[self_ref] = len(block_index) + 1
        if not block_index:
            raise EvidenceNormalizationError(NormalizationErrorCode.LOCATOR_MISSING)
        return block_index

    @staticmethod
    def _enum_value(value: object) -> object:
        return getattr(value, "value", value)


class DoclingEvidenceNormalizer:
    def __init__(self, backend: NormalizationBackend) -> None:
        self.backend = backend

    def normalize(
        self,
        original_path: Path,
        media_type: str,
        document_version_id: UUID,
    ) -> tuple[EvidenceChunk, ...]:
        if not isinstance(document_version_id, UUID):
            raise TypeError("document_version_id must be a UUID")
        if media_type not in SUPPORTED_MEDIA_TYPES:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.UNSUPPORTED_MEDIA_TYPE
            )
        try:
            is_regular_file = original_path.is_file()
        except (OSError, TypeError, ValueError):
            is_regular_file = False
        if not is_regular_file:
            raise EvidenceNormalizationError(NormalizationErrorCode.CONVERSION_FAILED)

        try:
            result = self.backend.convert(original_path, media_type)
        except EvidenceNormalizationError:
            raise
        except Exception:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.CONVERSION_FAILED
            ) from None

        if result.status is ConversionStatus.PARTIAL_SUCCESS:
            raise EvidenceNormalizationError(
                NormalizationErrorCode.PARTIAL_CONVERSION
            )
        if result.status is ConversionStatus.FAILED:
            raise EvidenceNormalizationError(NormalizationErrorCode.CONVERSION_FAILED)
        if result.status is not ConversionStatus.SUCCESS:
            raise EvidenceNormalizationError(NormalizationErrorCode.INVALID_EVIDENCE)
        if not result.candidates:
            raise EvidenceNormalizationError(NormalizationErrorCode.EMPTY_EVIDENCE)

        chunks: list[EvidenceChunk] = []
        identities: set[tuple[str, str]] = set()
        for candidate in result.candidates:
            try:
                chunk = make_evidence_chunk(candidate.text, candidate.locator)
            except EvidenceNormalizationError:
                raise
            except (AttributeError, TypeError, ValidationError, ValueError):
                raise EvidenceNormalizationError(
                    NormalizationErrorCode.INVALID_EVIDENCE
                ) from None

            identity = (chunk.content_hash, chunk.locator.model_dump_json())
            if identity in identities:
                raise EvidenceNormalizationError(
                    NormalizationErrorCode.INVALID_EVIDENCE
                )
            identities.add(identity)
            chunks.append(chunk)

        return tuple(chunks)
