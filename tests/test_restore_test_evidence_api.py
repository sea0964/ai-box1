from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import main as main_module
from app.models import Event


class RecordingDB:
    def __init__(self) -> None:
        self.added: list[object] = []
        self.commits = 0
        self.rollbacks = 0

    def add(self, value: object) -> None:
        self.added.append(value)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


class RecordingService:
    def __init__(self, *, failure: Exception | None = None) -> None:
        self.calls: list[dict[str, object]] = []
        self.failure = failure

    def commit_evidence(self, **kwargs: object):
        self.calls.append(kwargs)
        if self.failure is not None:
            raise self.failure
        return SimpleNamespace(
            evidence_record_id=uuid4(),
            restore_test_id=kwargs["restore_test_id"],
            status="RECORDED",
            replayed=False,
        )


def identity(*, roles: list[str]):
    return SimpleNamespace(
        tenant=SimpleNamespace(tenant_id=uuid4()),
        user=SimpleNamespace(user_id=uuid4()),
        roles=roles,
    )


def test_route_has_no_body_or_path_destination_override() -> None:
    operation = main_module.app.openapi()["paths"][
        "/api/v1/admin/recovery/restore-tests/{restore_test_id}/commit-evidence"
    ]["post"]
    assert "requestBody" not in operation
    assert {parameter["name"] for parameter in operation["parameters"]} == {
        "authorization",
        "restore_test_id",
    }


def test_non_admin_is_denied_before_result_service_read() -> None:
    db = RecordingDB()
    service = RecordingService()

    with pytest.raises(HTTPException) as exc_info:
        main_module.commit_restore_test_evidence(
            restore_test_id=uuid4(),
            context=identity(roles=["MEMBER"]),
            db=db,
            service=service,
        )

    assert exc_info.value.status_code == 403
    assert service.calls == []
    event = next(item for item in db.added if isinstance(item, Event))
    assert event.event_type == "restore_test.denied"
    assert event.payload == {"operation": "restore_test", "result": "DENIED"}


def test_tenant_admin_commits_only_service_verified_result() -> None:
    db = RecordingDB()
    service = RecordingService()
    context = identity(roles=["TENANT_ADMIN"])
    restore_test_id = uuid4()

    response = main_module.commit_restore_test_evidence(
        restore_test_id=restore_test_id,
        context=context,
        db=db,
        service=service,
    )

    assert response.restore_test_id == restore_test_id
    assert response.status == "RECORDED"
    assert service.calls == [
        {
            "db": db,
            "tenant_id": context.tenant.tenant_id,
            "actor_id": context.user.user_id,
            "restore_test_id": restore_test_id,
        }
    ]
    assert db.commits == 1
