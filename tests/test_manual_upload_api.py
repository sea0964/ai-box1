from __future__ import annotations

import io
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException, UploadFile

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")

from app import main as main_module
from app.manual_upload_service import (
    DocumentVersionUpdateInProgress,
    ManualUploadDocumentNotFound,
    KnowledgeBaseNotFound,
    KnowledgeProcessingUnavailable,
    ManualUploadResult,
    UploadCommitFailed,
)
from app.original_file_store import (
    OriginalAlreadyExists,
    OriginalStorageUnavailable,
    OriginalTooLarge,
)
from app.upload_validation import UploadValidationError


def upload_file() -> UploadFile:
    return UploadFile(
        filename="folder/report.pdf",
        file=io.BytesIO(b"%PDF-1.7\nfixture"),
    )


def test_upload_endpoint_forwards_authenticated_context_and_returns_bounded_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = SimpleNamespace(name="authenticated context")
    session = SimpleNamespace(name="database session")
    file_store = SimpleNamespace(name="original store")
    dispatcher = SimpleNamespace(name="background dispatcher")
    knowledge_base_id = uuid4()
    document_id = uuid4()
    document_version_id = uuid4()
    uploaded_file_id = uuid4()
    uploaded = upload_file()
    observed: dict[str, object] = {}

    def create(db: object, **kwargs: object) -> ManualUploadResult:
        observed["db"] = db
        observed.update(kwargs)
        return ManualUploadResult(
            document_id=document_id,
            document_version_id=document_version_id,
            uploaded_file_id=uploaded_file_id,
            original_filename="report.pdf",
            mime_type="application/pdf",
            size_bytes=20,
            sha256="a" * 64,
        )

    monkeypatch.setattr(main_module.ManualUploadService, "create", staticmethod(create))
    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: SimpleNamespace(manual_upload_max_bytes=12345),
    )

    response = main_module.upload_document(
        knowledge_base_id=knowledge_base_id,
        file=uploaded,
        context=context,
        db=session,
        file_store=file_store,
        dispatcher=dispatcher,
        title="Board Pack",
    )

    assert response.model_dump() == {
        "document_id": document_id,
        "document_version_id": document_version_id,
        "uploaded_file_id": uploaded_file_id,
        "original_filename": "report.pdf",
        "mime_type": "application/pdf",
        "size_bytes": 20,
        "sha256": "a" * 64,
        "status": "PROCESSING",
    }
    assert "storage_key" not in response.model_dump()
    assert observed == {
        "db": session,
        "context": context,
        "knowledge_base_id": knowledge_base_id,
        "file_stream": uploaded.file,
        "original_filename": "folder/report.pdf",
        "title": "Board Pack",
        "file_store": file_store,
        "max_bytes": 12345,
        "dispatcher": dispatcher,
    }


@pytest.mark.parametrize(
    ("service_error", "expected_status", "expected_code"),
    [
        (KnowledgeBaseNotFound(), 404, "knowledge_base_not_found"),
        (
            KnowledgeProcessingUnavailable(),
            503,
            "knowledge_processing_unavailable",
        ),
        (UploadValidationError("invalid_filename"), 400, "invalid_filename"),
        (UploadValidationError("unsupported_file_type"), 400, "unsupported_file_type"),
        (UploadValidationError("file_type_mismatch"), 400, "file_type_mismatch"),
        (UploadValidationError("invalid_file_container"), 400, "invalid_file_container"),
        (OriginalAlreadyExists("secret storage key"), 409, "original_already_exists"),
        (OriginalTooLarge("secret file size"), 413, "file_too_large"),
        (
            OriginalStorageUnavailable("/var/lib/aibox/originals/secret"),
            503,
            "original_storage_unavailable",
        ),
        (UploadCommitFailed("database password=secret"), 500, "upload_commit_failed"),
    ],
)
def test_upload_endpoint_maps_only_typed_errors_to_stable_public_contract(
    monkeypatch: pytest.MonkeyPatch,
    service_error: Exception,
    expected_status: int,
    expected_code: str,
) -> None:
    def fail_create(*args: object, **kwargs: object) -> None:
        raise service_error

    monkeypatch.setattr(main_module.ManualUploadService, "create", staticmethod(fail_create))
    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: SimpleNamespace(manual_upload_max_bytes=1024),
    )

    with pytest.raises(HTTPException) as exc_info:
        main_module.upload_document(
            knowledge_base_id=uuid4(),
            file=upload_file(),
            context=SimpleNamespace(),
            db=SimpleNamespace(),
            file_store=SimpleNamespace(),
            dispatcher=SimpleNamespace(),
            title=None,
        )

    assert exc_info.value.status_code == expected_status
    assert exc_info.value.detail["code"] == expected_code
    assert set(exc_info.value.detail) == {"code", "message"}
    assert any("\u4e00" <= character <= "\u9fff" for character in exc_info.value.detail["message"])
    serialized = str(exc_info.value.detail)
    assert "/var/lib/aibox" not in serialized
    assert "password=secret" not in serialized
    assert "secret storage key" not in serialized
    assert "secret file size" not in serialized


def test_upload_document_version_endpoint_forwards_existing_document_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = SimpleNamespace(name="authenticated context")
    session = SimpleNamespace(name="database session")
    file_store = SimpleNamespace(name="original store")
    dispatcher = SimpleNamespace(name="background dispatcher")
    knowledge_base_id = uuid4()
    document_id = uuid4()
    document_version_id = uuid4()
    uploaded_file_id = uuid4()
    uploaded = upload_file()
    observed: dict[str, object] = {}

    def create_version(db: object, **kwargs: object) -> ManualUploadResult:
        observed["db"] = db
        observed.update(kwargs)
        return ManualUploadResult(
            document_id=document_id,
            document_version_id=document_version_id,
            uploaded_file_id=uploaded_file_id,
            original_filename="report.pdf",
            mime_type="application/pdf",
            size_bytes=20,
            sha256="b" * 64,
        )

    monkeypatch.setattr(
        main_module.ManualUploadService,
        "create_version",
        staticmethod(create_version),
        raising=False,
    )
    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: SimpleNamespace(manual_upload_max_bytes=12345),
    )

    response = main_module.upload_document_version(
        knowledge_base_id=knowledge_base_id,
        document_id=document_id,
        file=uploaded,
        context=context,
        db=session,
        file_store=file_store,
        dispatcher=dispatcher,
    )

    assert response.model_dump() == {
        "document_id": document_id,
        "document_version_id": document_version_id,
        "uploaded_file_id": uploaded_file_id,
        "original_filename": "report.pdf",
        "mime_type": "application/pdf",
        "size_bytes": 20,
        "sha256": "b" * 64,
        "status": "PROCESSING",
    }
    assert observed == {
        "db": session,
        "context": context,
        "knowledge_base_id": knowledge_base_id,
        "document_id": document_id,
        "file_stream": uploaded.file,
        "original_filename": "folder/report.pdf",
        "file_store": file_store,
        "max_bytes": 12345,
        "dispatcher": dispatcher,
    }


@pytest.mark.parametrize(
    ("service_error", "expected_status", "expected_code"),
    [
        (ManualUploadDocumentNotFound(), 404, "document_not_found"),
        (
            DocumentVersionUpdateInProgress(),
            409,
            "document_version_update_in_progress",
        ),
        (
            KnowledgeProcessingUnavailable(),
            503,
            "knowledge_processing_unavailable",
        ),
        (UploadValidationError("unsupported_file_type"), 400, "unsupported_file_type"),
        (OriginalTooLarge("secret file size"), 413, "file_too_large"),
        (UploadCommitFailed("database password=secret"), 500, "upload_commit_failed"),
    ],
)
def test_upload_document_version_endpoint_uses_bounded_public_errors(
    monkeypatch: pytest.MonkeyPatch,
    service_error: Exception,
    expected_status: int,
    expected_code: str,
) -> None:
    def fail_create_version(*args: object, **kwargs: object) -> None:
        raise service_error

    monkeypatch.setattr(
        main_module.ManualUploadService,
        "create_version",
        staticmethod(fail_create_version),
        raising=False,
    )
    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: SimpleNamespace(manual_upload_max_bytes=1024),
    )

    with pytest.raises(HTTPException) as exc_info:
        main_module.upload_document_version(
            knowledge_base_id=uuid4(),
            document_id=uuid4(),
            file=upload_file(),
            context=SimpleNamespace(),
            db=SimpleNamespace(),
            file_store=SimpleNamespace(),
            dispatcher=SimpleNamespace(),
        )

    assert exc_info.value.status_code == expected_status
    assert exc_info.value.detail["code"] == expected_code
    assert set(exc_info.value.detail) == {"code", "message"}
    serialized = str(exc_info.value.detail)
    assert "password=secret" not in serialized
    assert "secret file size" not in serialized
