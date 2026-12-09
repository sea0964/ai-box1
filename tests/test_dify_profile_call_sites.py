"""Exercise production builders with isolated binding/transport boundaries."""
from importlib import import_module
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.runtime_adapter import RuntimeRetrievalRequest


@pytest.mark.parametrize("module_name", [
    "secure_retrieval_service", "google_drive_sync_worker",
    "nas_smb_host_executor", "connector_runtime_reconciliation",
    "product-google-drive-demo", "product-nas-smb-demo",
])
def test_production_builder_discovers_bound_dataset_before_search(monkeypatch, module_name):
    if module_name.startswith("product-"):
        spec = importlib.util.spec_from_file_location(module_name, Path(__file__).resolve().parents[1] / "scripts" / (module_name + ".py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
    else:
        module = import_module("app." + module_name)
    binding = SimpleNamespace(binding_id=uuid4(), tenant_id=uuid4(), knowledge_base_id=uuid4(),
        runtime_type="DIFY", runtime_generation_id="generation", runtime_dataset_id=str(uuid4()))
    calls = []

    class Transport:
        def request(self, method, path, json_body=None, query=None):
            calls.append((method, path, json_body))
            if method == "GET":
                return {"id": binding.runtime_dataset_id, "provider": "vendor",
                    "permission": "only_me", "indexing_technique": "high_quality",
                    "embedding_model": "bge-m3", "embedding_model_provider": "langgenius/ollama/ollama",
                    "retrieval_model_dict": {"search_method": "semantic_search",
                        "reranking_enable": False, "score_threshold_enabled": False}}
            return {"records": []}

    monkeypatch.setattr(module.RuntimeBindingResolver, "resolve", lambda *a, **kw: binding)
    monkeypatch.setattr(module.RuntimeBindingAdapterFactory, "dify_transport", lambda *a, **kw: Transport())
    db = SimpleNamespace(scalar=lambda _: SimpleNamespace(knowledge_base_id=binding.knowledge_base_id))
    if module_name == "secure_retrieval_service":
        adapter = module.DifyRetrievalAdapterProvider(secret_store=object(), base_url="http://dify").resolve(
            db, tenant_id=binding.tenant_id, target=binding)
    elif module_name == "connector_runtime_reconciliation":
        request = SimpleNamespace(**vars(binding), runtime_binding_id=binding.binding_id)
        adapter = module._build_runtime_adapter(db, request=request, secret_store=object(), runtime_base_url="http://dify")
    elif module_name.startswith("product-"):
        target = SimpleNamespace(tenant=SimpleNamespace(tenant_id=binding.tenant_id), knowledge_base=SimpleNamespace(knowledge_base_id=binding.knowledge_base_id))
        settings = SimpleNamespace(dify_internal_url="http://dify")
        builder = module._build_runtime_adapter if module_name == "product-google-drive-demo" else module._runtime_adapter
        adapter = builder(db, target=target, secret_store=object(), settings=settings)
    else:
        payload = SimpleNamespace(tenant_id=binding.tenant_id, source_id=uuid4())
        adapter = module._runtime_adapter(db, payload, object(), "http://dify")
    assert calls == []  # Builders must not introduce I/O while resolving Product state.
    adapter.retrieve(RuntimeRetrievalRequest(runtime_dataset_id=binding.runtime_dataset_id,
        query="標記？", allowed_runtime_mapping_ids=(uuid4(),), top_k=5))
    assert calls[0][:2] == ("GET", f"/v1/datasets/{binding.runtime_dataset_id}")
    assert calls[1][2]["retrieval_model"]["search_method"] == "semantic_search"
