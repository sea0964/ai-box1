from __future__ import annotations

import hashlib
import io
import stat
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app import runtime_ingestion_service as service_module
from app.evidence_normalizer import PptxLocator, make_evidence_chunk
from app.runtime_adapter import RuntimeIngestResult, RuntimeSegmentRef
from app.runtime_ingestion_service import (
    RuntimeIngestionFailed,
    RuntimeIngestionRequest,
    _StageFailure,
    _materialized_original,
    _validate_ingest_result,
)


class MemoryOriginalStore:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def open(self, storage_key: str) -> io.BytesIO:
        return io.BytesIO(self.payload)

    def store(self, storage_key: str, binary_stream: object, max_bytes: int) -> object:
        raise AssertionError("store must not be called")

    def delete(self, storage_key: str) -> None:
        raise AssertionError("delete must not be called")


class ExplodingOriginalStore(MemoryOriginalStore):
    def open(self, storage_key: str) -> io.BytesIO:
        raise RuntimeError("provider path and sensitive detail")


def test_materialized_original_is_private_and_always_removed(tmp_path: Path) -> None:
    payload = b"authoritative original bytes"
    expected_hash = hashlib.sha256(payload).hexdigest()
    materialized_path: Path | None = None

    with _materialized_original(
        file_store=MemoryOriginalStore(payload),
        storage_key="tenants/t/documents/d/versions/v/original",
        expected_size=len(payload),
        expected_sha256=expected_hash,
        scratch_directory=tmp_path,
    ) as original_path:
        materialized_path = original_path
        assert original_path.read_bytes() == payload
        assert stat.S_IMODE(original_path.stat().st_mode) == 0o600
        assert "customer" not in original_path.name

    assert materialized_path is not None
    assert not materialized_path.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("expected_size", "expected_sha256"),
    [
        (2, hashlib.sha256(b"payload").hexdigest()),
        (7, "0" * 64),
    ],
)
def test_materialized_original_fails_closed_on_integrity_mismatch(
    tmp_path: Path,
    expected_size: int,
    expected_sha256: str,
) -> None:
    with pytest.raises(_StageFailure) as exc_info:
        with _materialized_original(
            file_store=MemoryOriginalStore(b"payload"),
            storage_key="tenants/t/documents/d/versions/v/original",
            expected_size=expected_size,
            expected_sha256=expected_sha256,
            scratch_directory=tmp_path,
        ):
            raise AssertionError("integrity mismatch must fail before yielding")

    assert exc_info.value.code == "ORIGINAL:INTEGRITY"
    assert list(tmp_path.iterdir()) == []


def test_materialized_original_maps_private_scratch_setup_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_permissions(descriptor: int, mode: int) -> None:
        raise OSError("sensitive operating system detail")

    monkeypatch.setattr(service_module.os, "fchmod", fail_permissions)

    with pytest.raises(_StageFailure) as exc_info:
        with _materialized_original(
            file_store=MemoryOriginalStore(b"payload"),
            storage_key="tenants/t/documents/d/versions/v/original",
            expected_size=7,
            expected_sha256=hashlib.sha256(b"payload").hexdigest(),
            scratch_directory=tmp_path,
        ):
            raise AssertionError("scratch setup failure must not yield")

    assert exc_info.value.code == "SCRATCH:UNAVAILABLE"
    assert "sensitive" not in str(exc_info.value)
    assert list(tmp_path.iterdir()) == []


def test_materialized_original_maps_unexpected_store_failure(tmp_path: Path) -> None:
    with pytest.raises(_StageFailure) as exc_info:
        with _materialized_original(
            file_store=ExplodingOriginalStore(b"payload"),
            storage_key="tenants/t/documents/d/versions/v/original",
            expected_size=7,
            expected_sha256=hashlib.sha256(b"payload").hexdigest(),
            scratch_directory=tmp_path,
        ):
            raise AssertionError("store failure must not yield")

    assert exc_info.value.code == "ORIGINAL:UNAVAILABLE"
    assert "provider" not in str(exc_info.value)
    assert list(tmp_path.iterdir()) == []


def test_runtime_result_requires_exact_position_and_content_hash_mapping() -> None:
    chunks = (
        make_evidence_chunk("第一段", PptxLocator(slide=1)),
        make_evidence_chunk("第二段", PptxLocator(slide=2)),
    )
    valid = RuntimeIngestResult(
        runtime_document_id="runtime-document",
        segments=(
            RuntimeSegmentRef(
                runtime_segment_id="segment-1",
                position=1,
                content_hash=chunks[0].content_hash,
            ),
            RuntimeSegmentRef(
                runtime_segment_id="segment-2",
                position=2,
                content_hash=chunks[1].content_hash,
            ),
        ),
    )

    _validate_ingest_result(chunks, valid)

    invalid = RuntimeIngestResult(
        runtime_document_id=str(uuid4()),
        segments=(
            RuntimeSegmentRef(
                runtime_segment_id="segment-1",
                position=2,
                content_hash=chunks[0].content_hash,
            ),
            RuntimeSegmentRef(
                runtime_segment_id="segment-2",
                position=1,
                content_hash=chunks[1].content_hash,
            ),
        ),
    )
    with pytest.raises(_StageFailure) as exc_info:
        _validate_ingest_result(chunks, invalid)

    assert exc_info.value.code == "RUNTIME_RESULT:INVALID"

    with pytest.raises(_StageFailure) as wrong_type:
        _validate_ingest_result(chunks, object())  # type: ignore[arg-type]
    assert wrong_type.value.code == "RUNTIME_RESULT:INVALID"


def test_ingestion_request_normalizes_identifiers_and_errors_are_neutral() -> None:
    request = RuntimeIngestionRequest(
        tenant_id=uuid4(),
        document_version_id=uuid4(),
        runtime_type=" dify ",
        runtime_generation_id=" generation-1 ",
        runtime_dataset_id=" dataset-1 ",
    )
    assert request.runtime_type == "DIFY"
    assert request.runtime_generation_id == "generation-1"
    assert request.runtime_dataset_id == "dataset-1"

    with pytest.raises(ValidationError):
        RuntimeIngestionRequest(
            tenant_id=uuid4(),
            document_version_id=uuid4(),
            runtime_type=" ",
            runtime_generation_id="generation-1",
            runtime_dataset_id="dataset-1",
        )

    secret = "provider-secret-body"
    error = RuntimeIngestionFailed(secret, uuid4())
    assert secret not in str(error)
    assert secret not in repr(error)
