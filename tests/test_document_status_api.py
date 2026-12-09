from __future__ import annotations

import os
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")

from app import main as main_module
from app.document_status_service import (
    DocumentStatusResult,
    DocumentStatusUnavailable,
    DocumentVersionAccessDenied,
    DocumentVersionNotFound,
)


def result() -> DocumentStatusResult:
    now = datetime.now(timezone.utc)
    return DocumentStatusResult(
        document_id=uuid4(),
        document_version_id=uuid4(),
        version_number=1,
        title="董事會資料",
        status="READY",
        is_active=True,
        created_at=now,
        active_from=now,
        failure_category=None,
        message="文件已準備完成，可以開始詢問。",
    )


def test_status_endpoint_returns_only_bounded_product_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = result()
    observed: dict[str, object] = {}

    def get(db: object, **kwargs: object) -> DocumentStatusResult:
        observed["db"] = db
        observed.update(kwargs)
        return expected

    monkeypatch.setattr(main_module.DocumentStatusService, "get", staticmethod(get))
    context = SimpleNamespace(name="authenticated context")
    db = SimpleNamespace(name="database session")
    knowledge_base_id = uuid4()
    response = main_module.get_document_version_status(
        knowledge_base_id=knowledge_base_id,
        document_id=expected.document_id,
        document_version_id=expected.document_version_id,
        context=context,
        db=db,
    )

    assert response.model_dump() == {
        "document_id": expected.document_id,
        "document_version_id": expected.document_version_id,
        "version_number": 1,
        "title": "董事會資料",
        "status": "READY",
        "is_active": True,
        "created_at": expected.created_at,
        "active_from": expected.active_from,
        "failure_category": None,
        "message": "文件已準備完成，可以開始詢問。",
    }
    serialized = str(response.model_dump())
    for forbidden in (
        "storage_key",
        "sha256",
        "runtime_mapping_id",
        "runtime_dataset_id",
        "last_error",
        "credential",
    ):
        assert forbidden not in serialized
    assert observed == {
        "db": db,
        "context": context,
        "knowledge_base_id": knowledge_base_id,
        "document_id": expected.document_id,
        "document_version_id": expected.document_version_id,
    }


@pytest.mark.parametrize(
    "service_error",
    [DocumentVersionNotFound(), DocumentVersionAccessDenied()],
)
def test_missing_and_denied_use_the_same_public_404(
    monkeypatch: pytest.MonkeyPatch,
    service_error: Exception,
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise service_error

    monkeypatch.setattr(main_module.DocumentStatusService, "get", staticmethod(fail))

    with pytest.raises(HTTPException) as exc_info:
        main_module.get_document_version_status(
            knowledge_base_id=uuid4(),
            document_id=uuid4(),
            document_version_id=uuid4(),
            context=SimpleNamespace(),
            db=SimpleNamespace(),
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == {
        "code": "document_version_not_found",
        "message": "找不到可用的文件版本。",
    }


def test_status_persistence_failure_has_bounded_unavailable_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise DocumentStatusUnavailable("database password=secret")

    monkeypatch.setattr(main_module.DocumentStatusService, "get", staticmethod(fail))

    with pytest.raises(HTTPException) as exc_info:
        main_module.get_document_version_status(
            knowledge_base_id=uuid4(),
            document_id=uuid4(),
            document_version_id=uuid4(),
            context=SimpleNamespace(),
            db=SimpleNamespace(),
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == {
        "code": "document_status_unavailable",
        "message": "文件狀態服務暫時無法使用，請稍後再試。",
    }
    assert "password=secret" not in str(exc_info.value.detail)
