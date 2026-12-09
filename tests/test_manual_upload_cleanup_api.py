from __future__ import annotations

import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")

from app import main as main_module
from app.manual_upload_cleanup_service import (
    DocumentCleanupNotFound,
    DocumentCleanupResult,
    DocumentCleanupUnavailable,
    DocumentRetentionActive,
)


def test_delete_endpoint_returns_only_bounded_product_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document_id = uuid4()
    knowledge_base_id = uuid4()
    observed: dict[str, object] = {}

    def request(db: object, **kwargs: object) -> DocumentCleanupResult:
        observed["db"] = db
        observed.update(kwargs)
        return DocumentCleanupResult(document_id=document_id, status="DELETING")

    monkeypatch.setattr(
        main_module.ManualUploadCleanupService,
        "request",
        staticmethod(request),
    )
    response = main_module.delete_manual_upload_document(
        knowledge_base_id=knowledge_base_id,
        document_id=document_id,
        context=SimpleNamespace(name="context"),
        db=SimpleNamespace(name="db"),
        dispatcher=SimpleNamespace(name="dispatcher"),
    )

    assert response.model_dump() == {
        "document_id": document_id,
        "status": "DELETING",
    }
    assert observed["knowledge_base_id"] == knowledge_base_id
    assert observed["document_id"] == document_id
    assert observed["dispatcher"].name == "dispatcher"

    route = next(
        route
        for route in main_module.app.routes
        if getattr(route, "path", None)
        == "/api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}"
        and "DELETE" in getattr(route, "methods", set())
    )
    assert route.status_code == 202


@pytest.mark.parametrize(
    ("service_error", "status_code", "detail"),
    [
        (
            DocumentCleanupNotFound(),
            404,
            {"code": "document_not_found", "message": "找不到可刪除的文件。"},
        ),
        (
            DocumentRetentionActive(),
            409,
            {"code": "document_retention_active", "message": "文件仍在保留期限內，無法刪除。"},
        ),
        (
            DocumentCleanupUnavailable("database password=secret"),
            503,
            {"code": "document_cleanup_unavailable", "message": "文件刪除服務暫時無法使用，請稍後再試。"},
        ),
    ],
)
def test_delete_endpoint_maps_typed_failures_without_leaking_details(
    monkeypatch: pytest.MonkeyPatch,
    service_error: Exception,
    status_code: int,
    detail: dict[str, str],
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise service_error

    monkeypatch.setattr(
        main_module.ManualUploadCleanupService,
        "request",
        staticmethod(fail),
    )
    with pytest.raises(HTTPException) as exc_info:
        main_module.delete_manual_upload_document(
            knowledge_base_id=uuid4(),
            document_id=uuid4(),
            context=SimpleNamespace(),
            db=SimpleNamespace(),
            dispatcher=SimpleNamespace(),
        )

    assert exc_info.value.status_code == status_code
    assert exc_info.value.detail == detail
    assert "password=secret" not in str(exc_info.value.detail)
