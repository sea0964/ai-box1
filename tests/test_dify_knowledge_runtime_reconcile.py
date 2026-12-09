from __future__ import annotations

import importlib.util
import pathlib
import uuid
from argparse import Namespace
from contextlib import contextmanager
from types import ModuleType, SimpleNamespace

import pytest

from app.runtime_adapter import RuntimeAdapterError, RuntimeAdapterErrorCode


def _load_script() -> ModuleType:
    path = pathlib.Path(__file__).parents[1] / "scripts" / "reconcile-dify-knowledge-runtime.py"
    spec = importlib.util.spec_from_file_location("reconcile_dify_knowledge_runtime", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_first_reconcile_factory_creates_multilingual_dataset(monkeypatch) -> None:
    module = _load_script()
    calls = []

    class Transport:
        def __init__(self, **kwargs):
            pass

        def request(self, method, path, json_body=None, **kwargs):
            calls.append(dict(json_body))
            return {
                **json_body,
                "id": str(uuid.uuid4()),
                "retrieval_model_dict": json_body.get("retrieval_model"),
            }

    monkeypatch.setattr(module, "UrllibJsonTransport", Transport)
    adapter = module._adapter_factory(Namespace(
        runtime_base_url="http://api:5001", timeout_seconds=30,
    ))("synthetic-test-token")
    adapter._create_or_reconcile_dataset("first-reconcile-regression")
    assert calls[0]["indexing_technique"] == "high_quality"
    assert calls[0]["embedding_model"] == "bge-m3"
    assert calls[0]["retrieval_model"]["search_method"] == "semantic_search"


def _binding(
    *,
    status: str,
    credential_ref: uuid.UUID,
    binding_id: uuid.UUID | None = None,
    generation: str = "generation-1",
    dataset_id: str | None = None,
    last_validated_at: object | None = None,
    last_error: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        binding_id=binding_id or uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        runtime_type="DIFY",
        runtime_generation_id=generation,
        runtime_dataset_id=dataset_id,
        credential_ref=credential_ref,
        status=status,
        last_validated_at=last_validated_at,
        last_error=last_error,
    )


def test_binding_planner_starts_resumes_and_validates_exact_states() -> None:
    module = _load_script()
    credential_ref = uuid.uuid4()
    terminal = _binding(status="FAILED", credential_ref=credential_ref, last_error="FAILED")
    provisioning = _binding(status="PROVISIONING", credential_ref=credential_ref)
    active = _binding(
        status="ACTIVE",
        credential_ref=credential_ref,
        dataset_id=str(uuid.uuid4()),
        last_validated_at=object(),
    )

    assert module._binding_plan((terminal,), credential_ref)[0] == "START"
    assert module._binding_plan((terminal, provisioning), credential_ref) == (
        "RESUME",
        provisioning,
    )
    assert module._binding_plan((terminal, active), credential_ref) == (
        "VALIDATE",
        active,
    )


@pytest.mark.parametrize(
    "rows",
    [
        lambda ref: (
            _binding(status="ACTIVE", credential_ref=ref, dataset_id=str(uuid.uuid4()), last_validated_at=object()),
            _binding(status="PROVISIONING", credential_ref=ref),
        ),
        lambda ref: (
            _binding(status="PROVISIONING", credential_ref=ref),
            _binding(status="PROVISIONING", credential_ref=ref),
        ),
        lambda ref: (_binding(status="PROVISIONING", credential_ref=uuid.uuid4()),),
        lambda ref: (_binding(status="PROVISIONING", credential_ref=ref, dataset_id=str(uuid.uuid4())),),
        lambda ref: (_binding(status="ACTIVE", credential_ref=ref, dataset_id=None, last_validated_at=object()),),
    ],
)
def test_binding_planner_fails_closed_on_ambiguous_or_malformed_state(rows) -> None:
    module = _load_script()
    credential_ref = uuid.uuid4()

    with pytest.raises(module.KnowledgeRuntimeReconcileStop) as exc_info:
        module._binding_plan(rows(credential_ref), credential_ref)

    assert exc_info.value.code == "KNOWLEDGE_RUNTIME_BINDING_AMBIGUOUS"


class _Session:
    def __init__(self, events: list[object]) -> None:
        self.events = events

    def commit(self) -> None:
        self.events.append("commit")

    def rollback(self) -> None:
        self.events.append("rollback")


def _factory(events: list[object]):
    @contextmanager
    def factory():
        yield _Session(events)

    return factory


class _Store:
    def __init__(self, events: list[object], credential_ref: uuid.UUID) -> None:
        self.events = events
        self.credential_ref = credential_ref

    def read(self, _db: object, tenant_id: uuid.UUID, credential_ref: uuid.UUID) -> str:
        assert isinstance(tenant_id, uuid.UUID)
        assert credential_ref == self.credential_ref
        self.events.append("secret-read")
        return "synthetic-service-token"


class _Adapter:
    def __init__(self, events: list[object], *, remote_error: RuntimeAdapterError | None = None) -> None:
        self.events = events
        self.remote_error = remote_error

    def validate_embedding_capability(self):
        self.events.append("embedding-preflight")

    def provision_dataset(self, *, knowledge_base_id: uuid.UUID, runtime_generation_id: str):
        self.events.append(("provision", knowledge_base_id, runtime_generation_id))
        if self.remote_error is not None:
            raise self.remote_error
        return SimpleNamespace(runtime_dataset_id=str(uuid.uuid4()))

    def validate_existing_provisioned_dataset(self, **kwargs):
        self.events.append(("validate", kwargs))
        if self.remote_error is not None:
            raise self.remote_error
        return SimpleNamespace(runtime_dataset_id=kwargs["runtime_dataset_id"])


def _args() -> Namespace:
    return Namespace(
        tenant_id=uuid.uuid4(),
        deployment_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        environment="DEVELOPMENT",
        runtime="DIFY",
        runtime_version="1.17.0",
        runtime_base_url="http://api:5001",
        timeout_seconds=20.0,
    )


def _prepare(module: ModuleType, monkeypatch: pytest.MonkeyPatch, *, bindings: list[object], credential_ref: uuid.UUID, events: list[object]) -> None:
    monkeypatch.setattr(module, "_preflight_target", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_acquire_workspace_lock", lambda *_args, **_kwargs: events.append("workspace-lock"))
    monkeypatch.setattr(module, "_lock_target", lambda *_args, **_kwargs: events.append("target-lock"))
    monkeypatch.setattr(module, "_assert_dify_workspace_ownership", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_active_service_credential_ref", lambda *_args, **_kwargs: credential_ref)
    monkeypatch.setattr(module, "_load_bindings", lambda *_args, **_kwargs: tuple(bindings))


def test_start_commits_provisioning_before_remote_and_activates_once(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script()
    events: list[object] = []
    credential_ref = uuid.uuid4()
    candidate = _binding(status="PROVISIONING", credential_ref=credential_ref)
    bindings: list[object] = []
    _prepare(module, monkeypatch, bindings=bindings, credential_ref=credential_ref, events=events)

    def begin(*_args, **_kwargs):
        events.append("begin")
        bindings.append(candidate)
        return candidate

    def activate(*_args, **kwargs):
        events.append("activate")
        candidate.status = "ACTIVE"
        candidate.runtime_dataset_id = kwargs["runtime_dataset_id"]
        candidate.last_validated_at = kwargs["validated_at"]
        return candidate

    monkeypatch.setattr(module.RuntimeBindingService, "begin", begin)
    monkeypatch.setattr(module.RuntimeBindingService, "activate", activate)
    adapter = _Adapter(events)

    result = module._execute(
        _args(),
        session_factory=_factory(events),
        secret_store=_Store(events, credential_ref),
        adapter_factory=lambda _token: adapter,
    )

    assert result["mode"] == "CREATED"
    assert events.index("begin") < events.index("commit") < next(
        index for index, event in enumerate(events) if isinstance(event, tuple) and event[0] == "provision"
    )
    assert events.count("begin") == 1
    assert events.count("activate") == 1
    assert events.index("embedding-preflight") < events.index("begin")


def test_missing_embedding_never_begins_binding(monkeypatch):
    module = _load_script()
    events = []
    credential_ref = uuid.uuid4()
    _prepare(module, monkeypatch, bindings=[], credential_ref=credential_ref, events=events)
    monkeypatch.setattr(module.RuntimeBindingService, "begin", lambda *a, **kw: pytest.fail("unexpected binding write"))

    class MissingEmbedding(_Adapter):
        def validate_embedding_capability(self):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)

    with pytest.raises(module.KnowledgeRuntimeReconcileStop) as error:
        module._execute(_args(), session_factory=_factory(events),
            secret_store=_Store(events, credential_ref),
            adapter_factory=lambda token: MissingEmbedding(events))
    assert error.value.code == "KNOWLEDGE_RUNTIME_EMBEDDING_UNAVAILABLE"
    assert "commit" not in events


def test_resume_uses_same_generation_without_begin(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script()
    events: list[object] = []
    credential_ref = uuid.uuid4()
    candidate = _binding(status="PROVISIONING", credential_ref=credential_ref, generation="same-generation")
    bindings: list[object] = [candidate]
    _prepare(module, monkeypatch, bindings=bindings, credential_ref=credential_ref, events=events)
    monkeypatch.setattr(module.RuntimeBindingService, "begin", lambda *_args, **_kwargs: pytest.fail("begin must not run"))

    def activate(*_args, **kwargs):
        candidate.status = "ACTIVE"
        candidate.runtime_dataset_id = kwargs["runtime_dataset_id"]
        candidate.last_validated_at = kwargs["validated_at"]
        events.append("activate")
        return candidate

    monkeypatch.setattr(module.RuntimeBindingService, "activate", activate)

    result = module._execute(
        _args(),
        session_factory=_factory(events),
        secret_store=_Store(events, credential_ref),
        adapter_factory=lambda _token: _Adapter(events),
    )

    assert result["mode"] == "RESUMED"
    provision = next(event for event in events if isinstance(event, tuple) and event[0] == "provision")
    assert provision[2] == "same-generation"


def test_active_path_is_read_only_and_remote_failure_keeps_provisioning(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script()
    credential_ref = uuid.uuid4()
    active = _binding(
        status="ACTIVE",
        credential_ref=credential_ref,
        dataset_id=str(uuid.uuid4()),
        last_validated_at=object(),
    )
    events: list[object] = []
    _prepare(module, monkeypatch, bindings=[active], credential_ref=credential_ref, events=events)
    monkeypatch.setattr(module.RuntimeBindingService, "begin", lambda *_args, **_kwargs: pytest.fail("begin must not run"))
    monkeypatch.setattr(module.RuntimeBindingService, "activate", lambda *_args, **_kwargs: pytest.fail("activate must not run"))
    monkeypatch.setattr(module.RuntimeBindingService, "fail", lambda *_args, **_kwargs: pytest.fail("fail must not run"))

    result = module._execute(
        _args(),
        session_factory=_factory(events),
        secret_store=_Store(events, credential_ref),
        adapter_factory=lambda _token: _Adapter(events),
    )

    assert result["mode"] == "VALIDATED"
    assert not any(isinstance(event, tuple) and event[0] == "provision" for event in events)

    provisioning = _binding(status="PROVISIONING", credential_ref=credential_ref)
    failure_events: list[object] = []
    _prepare(module, monkeypatch, bindings=[provisioning], credential_ref=credential_ref, events=failure_events)
    error = RuntimeAdapterError(RuntimeAdapterErrorCode.UNAVAILABLE)
    with pytest.raises(module.KnowledgeRuntimeReconcileStop) as exc_info:
        module._execute(
            _args(),
            session_factory=_factory(failure_events),
            secret_store=_Store(failure_events, credential_ref),
            adapter_factory=lambda _token: _Adapter(failure_events, remote_error=error),
        )
    assert exc_info.value.code == "KNOWLEDGE_RUNTIME_RECONCILIATION_INCOMPLETE"
    assert provisioning.status == "PROVISIONING"


def test_receipts_are_bounded_and_share_slice_a_workspace_lock() -> None:
    module = _load_script()
    bootstrap_path = pathlib.Path(__file__).parents[1] / "scripts" / "reconcile-dify-integrated-bootstrap.py"
    bootstrap_source = bootstrap_path.read_text(encoding="utf-8")

    receipt = module._pass_receipt(mode="VALIDATED")
    serialized = module._serialize_receipt(receipt)

    assert module._DIFY_BOOTSTRAP_ADVISORY_LOCK_ID == 1_017_215_496_789_451_139
    assert "1_017_215_496_789_451_139" in bootstrap_source
    assert set(receipt) == {"format", "version", "status", "runtime", "runtime_version", "mode", "binding"}
    assert "synthetic-service-token" not in serialized
    assert "tenant_id" not in serialized
    assert "dataset_id" not in serialized
