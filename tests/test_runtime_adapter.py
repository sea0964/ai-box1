from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.evidence_normalizer import PptxLocator, make_evidence_chunk
from app.runtime_adapter import (
    KnowledgeRuntimeAdapter,
    RuntimeAdapterError,
    RuntimeAdapterErrorCode,
    RuntimeIngestRequest,
    RuntimeIngestResult,
    RuntimeRetrievalCandidate,
    RuntimeRetrievalRequest,
    RuntimeSegmentRef,
)


def make_ingest_request() -> RuntimeIngestRequest:
    return RuntimeIngestRequest(
        runtime_dataset_id="dataset-1",
        runtime_mapping_id=uuid4(),
        document_version_id=uuid4(),
        chunks=(
            make_evidence_chunk("第一段證據", PptxLocator(slide=1)),
            make_evidence_chunk("第二段證據", PptxLocator(slide=2)),
        ),
    )


def test_ingest_request_keeps_only_neutral_stable_ids_and_evidence_chunks() -> None:
    request = make_ingest_request()

    assert request.runtime_dataset_id == "dataset-1"
    assert len(request.chunks) == 2
    assert request.chunks[0].locator == PptxLocator(slide=1)
    assert "filename" not in request.model_dump()
    assert "api_token" not in request.model_dump()


@pytest.mark.parametrize("runtime_dataset_id", ["", "   "])
def test_ingest_request_rejects_empty_runtime_dataset_id(runtime_dataset_id: str) -> None:
    with pytest.raises(ValidationError):
        RuntimeIngestRequest(
            runtime_dataset_id=runtime_dataset_id,
            runtime_mapping_id=uuid4(),
            document_version_id=uuid4(),
            chunks=(make_evidence_chunk("證據", PptxLocator(slide=1)),),
        )


def test_ingest_request_rejects_empty_chunks() -> None:
    with pytest.raises(ValidationError):
        RuntimeIngestRequest(
            runtime_dataset_id="dataset-1",
            runtime_mapping_id=uuid4(),
            document_version_id=uuid4(),
            chunks=(),
        )


def test_ingest_result_rejects_duplicate_segment_ids_and_invalid_hashes() -> None:
    content_hash = hashlib.sha256("證據".encode("utf-8")).hexdigest()

    with pytest.raises(ValidationError):
        RuntimeIngestResult(
            runtime_document_id="document-1",
            segments=(
                RuntimeSegmentRef(
                    runtime_segment_id="segment-1",
                    position=1,
                    content_hash=content_hash,
                ),
                RuntimeSegmentRef(
                    runtime_segment_id="segment-1",
                    position=2,
                    content_hash=content_hash,
                ),
            ),
        )

    with pytest.raises(ValidationError):
        RuntimeSegmentRef(
            runtime_segment_id="segment-2",
            position=1,
            content_hash="not-a-sha256",
        )


def test_retrieval_request_normalizes_mapping_allowlist_and_allows_empty_scope() -> None:
    first = uuid4()
    second = uuid4()

    request = RuntimeRetrievalRequest(
        runtime_dataset_id=" dataset-1 ",
        query="  退貨期限  ",
        allowed_runtime_mapping_ids=(first, second, first),
        top_k=5,
    )

    assert request.runtime_dataset_id == "dataset-1"
    assert request.query == "退貨期限"
    assert request.allowed_runtime_mapping_ids == (first, second)
    assert RuntimeRetrievalRequest(
        runtime_dataset_id="dataset-1",
        query="查詢",
        allowed_runtime_mapping_ids=(),
    ).allowed_runtime_mapping_ids == ()


@pytest.mark.parametrize("top_k", [0, 51])
def test_retrieval_request_bounds_top_k(top_k: int) -> None:
    with pytest.raises(ValidationError):
        RuntimeRetrievalRequest(
            runtime_dataset_id="dataset-1",
            query="查詢",
            allowed_runtime_mapping_ids=(uuid4(),),
            top_k=top_k,
        )


def test_retrieval_candidate_requires_runtime_ids_nonempty_text_and_finite_score() -> None:
    candidate = RuntimeRetrievalCandidate(
        runtime_mapping_id=uuid4(),
        runtime_document_id="document-1",
        runtime_segment_id="segment-1",
        text="證據",
        score=0.9,
    )

    assert candidate.text == "證據"

    with pytest.raises(ValidationError):
        RuntimeRetrievalCandidate(
            runtime_mapping_id=uuid4(),
            runtime_document_id="document-1",
            runtime_segment_id="segment-1",
            text="   ",
            score=0.9,
        )
    with pytest.raises(ValidationError):
        RuntimeRetrievalCandidate(
            runtime_mapping_id=uuid4(),
            runtime_document_id="document-1",
            runtime_segment_id="segment-1",
            text="證據",
            score=float("nan"),
        )


class FakeRuntimeAdapter:
    def ingest(self, request: RuntimeIngestRequest) -> RuntimeIngestResult:
        return RuntimeIngestResult(
            runtime_document_id="document-1",
            segments=tuple(
                RuntimeSegmentRef(
                    runtime_segment_id=f"segment-{position}",
                    position=position,
                    content_hash=chunk.content_hash,
                )
                for position, chunk in enumerate(request.chunks, start=1)
            ),
        )

    def retrieve(self, request: RuntimeRetrievalRequest) -> tuple[RuntimeRetrievalCandidate, ...]:
        return ()

    def retire_document(self, runtime_dataset_id: str, runtime_document_id: str) -> None:
        return None


def test_runtime_adapter_is_a_runtime_checkable_neutral_protocol() -> None:
    adapter = FakeRuntimeAdapter()

    assert isinstance(adapter, KnowledgeRuntimeAdapter)
    assert adapter.ingest(make_ingest_request()).runtime_document_id == "document-1"


@pytest.mark.parametrize("code", list(RuntimeAdapterErrorCode))
def test_runtime_errors_expose_only_neutral_code_and_message(code: RuntimeAdapterErrorCode) -> None:
    secret = "dataset-super-secret-token"
    error = RuntimeAdapterError(code)

    assert error.code is code
    assert secret not in str(error)
    assert secret not in repr(error)
    assert "Dify" not in str(error)
