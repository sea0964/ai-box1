from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from app.answer_runtime_binding import (
    AnswerRuntimeBindingAdapterFactory,
    AnswerRuntimeBindingDescriptor,
    AnswerRuntimeBindingError,
    AnswerRuntimeBindingErrorCode,
    DifyAnswerWorkflowProvider,
)
from app.dify_answer_workflow import DifyAnswerWorkflowAdapter


def descriptor(**overrides: object) -> AnswerRuntimeBindingDescriptor:
    values: dict[str, object] = {
        "binding_id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "runtime_type": " dify ",
        "runtime_generation_id": " generation-1 ",
        "runtime_app_id": " app-1 ",
        "runtime_workflow_id": " workflow-1 ",
        "credential_ref": uuid.uuid4(),
        "last_validated_at": datetime.now(timezone.utc),
    }
    values.update(overrides)
    return AnswerRuntimeBindingDescriptor(**values)


def test_descriptor_is_frozen_normalized_and_contains_no_secret() -> None:
    binding = descriptor()

    assert binding.runtime_type == "DIFY"
    assert binding.runtime_generation_id == "generation-1"
    assert binding.runtime_app_id == "app-1"
    assert binding.runtime_workflow_id == "workflow-1"
    assert not hasattr(binding, "api_token")
    with pytest.raises((AttributeError, TypeError)):
        binding.runtime_workflow_id = "mutated"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("runtime_type", " "),
        ("runtime_generation_id", ""),
        ("runtime_app_id", "\t"),
        ("runtime_workflow_id", "\n"),
    ],
)
def test_descriptor_rejects_empty_runtime_identity(field: str, value: str) -> None:
    with pytest.raises(AnswerRuntimeBindingError) as exc_info:
        descriptor(**{field: value})

    assert exc_info.value.code is AnswerRuntimeBindingErrorCode.INVALID_REQUEST


class RecordingSecretStore:
    def __init__(self, value: str | Exception) -> None:
        self.value = value
        self.calls: list[tuple[object, uuid.UUID, uuid.UUID]] = []

    def read(
        self,
        session: object,
        tenant_id: uuid.UUID,
        secret_id: uuid.UUID,
    ) -> str:
        self.calls.append((session, tenant_id, secret_id))
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


class RecordingSession:
    def __init__(self, *scalar_values: object) -> None:
        self.scalar_values = list(scalar_values)

    def scalar(self, _statement: object) -> object:
        return self.scalar_values.pop(0)


def test_factory_reads_exact_secret_and_builds_version_pinned_adapter() -> None:
    sentinel = "app-service-token-super-secret"
    binding = descriptor()
    store = RecordingSecretStore(sentinel)
    session = RecordingSession(binding.credential_ref, None)

    adapter = AnswerRuntimeBindingAdapterFactory.dify_workflow(
        session,
        binding=binding,
        secret_store=store,
        base_url="http://runtime.internal:5001",
        timeout_seconds=45,
        max_response_bytes=262_144,
    )

    assert isinstance(adapter, DifyAnswerWorkflowAdapter)
    assert store.calls == [(session, binding.tenant_id, binding.credential_ref)]
    assert sentinel not in repr(binding)
    assert sentinel not in repr(adapter)


def test_factory_rejects_unapproved_credential_metadata_before_secret_read() -> None:
    binding = descriptor()
    store = RecordingSecretStore("must-not-be-read")

    with pytest.raises(AnswerRuntimeBindingError) as exc_info:
        AnswerRuntimeBindingAdapterFactory.dify_workflow(
            RecordingSession(None),
            binding=binding,
            secret_store=store,
            base_url="http://runtime.internal:5001",
        )

    assert exc_info.value.code is AnswerRuntimeBindingErrorCode.CREDENTIAL_UNAVAILABLE
    assert store.calls == []


@pytest.mark.parametrize(
    "store_value",
    [RuntimeError("provider-secret-and-path"), "", "token\r\nX-Leak: yes"],
)
def test_factory_maps_secret_failures_to_neutral_error(
    store_value: str | Exception,
) -> None:
    binding = descriptor()
    with pytest.raises(AnswerRuntimeBindingError) as exc_info:
        AnswerRuntimeBindingAdapterFactory.dify_workflow(
            RecordingSession(binding.credential_ref, None),
            binding=binding,
            secret_store=RecordingSecretStore(store_value),
            base_url="http://runtime.internal:5001",
        )

    assert exc_info.value.code is AnswerRuntimeBindingErrorCode.CREDENTIAL_UNAVAILABLE
    assert exc_info.value.__cause__ is None
    assert "provider-secret-and-path" not in str(exc_info.value)
    assert "provider-secret-and-path" not in repr(exc_info.value)


def test_provider_resolves_exact_binding_and_builds_workflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binding = descriptor()
    sentinel = object()
    observed: dict[str, object] = {}

    def resolve(db: object, **kwargs: object) -> AnswerRuntimeBindingDescriptor:
        observed["resolve"] = (db, kwargs)
        return binding

    def build(db: object, **kwargs: object) -> object:
        observed["build"] = (db, kwargs)
        return sentinel

    monkeypatch.setattr(
        "app.answer_runtime_binding.AnswerRuntimeBindingResolver.resolve",
        resolve,
    )
    monkeypatch.setattr(
        "app.answer_runtime_binding.AnswerRuntimeBindingAdapterFactory.dify_workflow",
        build,
    )
    session = object()
    store = RecordingSecretStore("unused")
    provider = DifyAnswerWorkflowProvider(
        secret_store=store,
        base_url="http://api:5001",
        timeout_seconds=33,
        max_response_bytes=123_456,
    )

    workflow = provider.resolve(
        session,  # type: ignore[arg-type]
        tenant_id=binding.tenant_id,
        runtime_type=" dify ",
    )

    assert workflow is sentinel
    assert observed["resolve"] == (
        session,
        {"tenant_id": binding.tenant_id, "runtime_type": "DIFY"},
    )
    assert observed["build"] == (
        session,
        {
            "binding": binding,
            "secret_store": store,
            "base_url": "http://api:5001",
            "timeout_seconds": 33,
            "max_response_bytes": 123_456,
        },
    )


def test_provider_rejects_non_dify_runtime_without_database_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.answer_runtime_binding.AnswerRuntimeBindingResolver.resolve",
        lambda *args, **kwargs: pytest.fail("resolver must not be called"),
    )
    provider = DifyAnswerWorkflowProvider(
        secret_store=RecordingSecretStore("unused"),
        base_url="http://api:5001",
    )

    with pytest.raises(AnswerRuntimeBindingError) as exc_info:
        provider.resolve(
            object(),  # type: ignore[arg-type]
            tenant_id=descriptor().tenant_id,
            runtime_type="OTHER",
        )

    assert exc_info.value.code is AnswerRuntimeBindingErrorCode.UNAVAILABLE
