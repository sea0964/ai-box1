from __future__ import annotations

import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")

from app import main as main_module
from app.models import KnowledgeBase


class ScalarRows:
    def __init__(self, values: list[KnowledgeBase]) -> None:
        self._values = values

    def all(self) -> list[KnowledgeBase]:
        return self._values


class RecordingDB:
    def __init__(self, values: list[KnowledgeBase]) -> None:
        self.values = values
        self.statement = None

    def scalars(self, statement):
        self.statement = statement
        return ScalarRows(self.values)


def identity_context(tenant_id):
    return SimpleNamespace(tenant=SimpleNamespace(tenant_id=tenant_id))


def test_current_knowledge_base_returns_the_single_active_tenant_base() -> None:
    tenant_id = uuid4()
    base = KnowledgeBase(
        knowledge_base_id=uuid4(),
        tenant_id=tenant_id,
        name="Enterprise Knowledge",
        status="ACTIVE",
    )
    db = RecordingDB([base])

    response = main_module.get_current_knowledge_base(
        context=identity_context(tenant_id),
        db=db,
    )

    assert response.knowledge_base_id == base.knowledge_base_id
    assert response.name == "Enterprise Knowledge"
    assert response.status == "ACTIVE"
    assert db.statement is not None
    compiled = str(db.statement.compile(compile_kwargs={"literal_binds": True}))
    assert "knowledge_bases.tenant_id" in compiled
    assert tenant_id.hex in compiled
    assert "knowledge_bases.status = 'ACTIVE'" in compiled
    assert "LIMIT 2" in compiled


@pytest.mark.parametrize("bases", [[], [KnowledgeBase(), KnowledgeBase()]])
def test_current_knowledge_base_fails_closed_without_exactly_one_active_base(
    bases: list[KnowledgeBase],
) -> None:
    with pytest.raises(HTTPException) as exc_info:
        main_module.get_current_knowledge_base(
            context=identity_context(uuid4()),
            db=RecordingDB(bases),
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == {
        "code": "knowledge_base_unavailable",
        "message": "目前無法確認唯一可用的知識庫。",
    }


def test_current_knowledge_base_contract_exposes_no_tenant_or_runtime_selector() -> None:
    operation = main_module.app.openapi()["paths"]["/api/v1/knowledge-bases/current"]["get"]
    assert {parameter["name"] for parameter in operation.get("parameters", [])}.isdisjoint(
        {"tenant_id", "runtime_type", "runtime_dataset_id"}
    )
    response_schema = main_module.app.openapi()["components"]["schemas"][
        "CurrentKnowledgeBaseResponse"
    ]["properties"]
    assert set(response_schema) == {"knowledge_base_id", "name", "status"}
