from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/provision-initial-knowledge-base.py"


def load():
    assert SCRIPT.exists(), "standard first-KB operator is missing"
    spec = importlib.util.spec_from_file_location("first_kb_operator", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("value", ["", "not-uuid", str(uuid4()).upper(), " " + str(uuid4())])
def test_initial_knowledge_base_operator_requires_canonical_uuid(monkeypatch, value):
    module = load()
    monkeypatch.setenv("AI_BOX_INITIAL_ADMIN_TENANT_ID", value)
    with pytest.raises(ValueError, match="INITIAL_KNOWLEDGE_BASE_TARGET_INVALID"):
        module.required_uuid("AI_BOX_INITIAL_ADMIN_TENANT_ID")


@pytest.mark.parametrize("error", [None, ValueError("INITIAL_KNOWLEDGE_BASE_ACTIVE_AMBIGUOUS"),
                                  RuntimeError("secret-database-details")])
def test_initial_knowledge_base_operator_transaction_and_receipt(monkeypatch, capsys, error):
    module = load()
    tenant, deployment, kb = uuid4(), uuid4(), uuid4()
    monkeypatch.setenv("AI_BOX_INITIAL_ADMIN_TENANT_ID", str(tenant))
    monkeypatch.setenv("AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID", str(deployment))
    monkeypatch.setattr(module, "get_settings", lambda: SimpleNamespace(
        deployment_mode="ON_SITE", deployment_environment="TEST"))

    class DB:
        committed = False
        rolled_back = False
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def commit(self): self.committed = True
        def rollback(self): self.rolled_back = True

    db = DB()
    monkeypatch.setattr(module, "get_session_factory", lambda: lambda: db)

    def provision(session, **kwargs):
        assert session is db
        assert kwargs == dict(tenant_id=tenant, deployment_id=deployment,
                             configured_deployment_mode="ON_SITE", deployment_environment="TEST")
        if error is not None:
            raise error
        return SimpleNamespace(mode="CREATED", knowledge_base_id=kb)

    monkeypatch.setattr(module, "provision_initial_knowledge_base", provision)
    result = module.main()
    captured = capsys.readouterr()
    if error is None:
        assert result == 0 and db.committed and not db.rolled_back
        assert json.loads(captured.out) == dict(status="PASS", mode="CREATED",
            tenant_id=str(tenant), deployment_id=str(deployment),
            knowledge_base_id=str(kb), knowledge_base_status="ACTIVE")
        assert captured.err == ""
    else:
        assert result == 1 and db.rolled_back and not db.committed
        assert captured.out == ""
        expected = str(error) if isinstance(error, ValueError) else "INITIAL_KNOWLEDGE_BASE_OPERATION_FAILED"
        assert captured.err == f"STOP={expected}\n"
        assert "secret-database-details" not in captured.err


def test_initial_knowledge_base_operator_has_no_network_or_other_writers():
    load()
    source = SCRIPT.read_text()
    for token in ("SecretStore", "requests", "httpx", "urllib", "KnowledgeAcl", "Dify"):
        assert token not in source
