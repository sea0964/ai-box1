from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

from app.runtime_binding import (
    RuntimeBindingAdapterFactory,
    RuntimeBindingDescriptor,
    RuntimeBindingError,
    RuntimeBindingErrorCode,
)


def descriptor(**overrides: object) -> RuntimeBindingDescriptor:
    values: dict[str, object] = {
        "binding_id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "knowledge_base_id": uuid.uuid4(),
        "runtime_type": " dify ",
        "runtime_generation_id": " generation-1 ",
        "runtime_dataset_id": " dataset-1 ",
        "credential_ref": uuid.uuid4(),
        "last_validated_at": datetime.now(timezone.utc),
    }
    values.update(overrides)
    return RuntimeBindingDescriptor(**values)


def test_descriptor_is_frozen_normalized_and_contains_no_secret_field() -> None:
    binding = descriptor()

    assert binding.runtime_type == "DIFY"
    assert binding.runtime_generation_id == "generation-1"
    assert binding.runtime_dataset_id == "dataset-1"
    assert not hasattr(binding, "api_token")
    with pytest.raises((AttributeError, TypeError)):
        binding.runtime_dataset_id = "mutated"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("runtime_type", " "),
        ("runtime_generation_id", ""),
        ("runtime_dataset_id", "\t"),
    ],
)
def test_descriptor_rejects_empty_runtime_identity(field: str, value: str) -> None:
    with pytest.raises(RuntimeBindingError) as exc_info:
        descriptor(**{field: value})

    assert exc_info.value.code is RuntimeBindingErrorCode.INVALID_REQUEST


def test_descriptor_and_public_errors_do_not_echo_unknown_secret_input() -> None:
    sentinel = "dataset-service-token-super-secret"

    with pytest.raises(TypeError) as exc_info:
        descriptor(api_token=sentinel)
    error = RuntimeBindingError(RuntimeBindingErrorCode.UNAVAILABLE)

    assert sentinel not in repr(exc_info.value)
    assert sentinel not in repr(error)
    assert str(error) == "Runtime binding is unavailable."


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


def test_backend_factory_resolves_secret_only_for_transport_construction() -> None:
    sentinel = "dataset-service-token-super-secret"
    binding = descriptor()
    store = RecordingSecretStore(sentinel)
    session = object()

    transport = RuntimeBindingAdapterFactory.dify_transport(
        session,
        binding=binding,
        secret_store=store,
        base_url="http://runtime.internal:5001",
    )

    assert store.calls == [(session, binding.tenant_id, binding.credential_ref)]
    assert sentinel not in repr(binding)
    assert sentinel not in repr(transport)
    assert not hasattr(binding, "api_token")


@pytest.mark.parametrize(
    "store_value",
    [
        RuntimeError("provider-secret-and-path"),
        "",
        "token\r\nX-Leak: yes",
    ],
)
def test_backend_factory_maps_secret_failures_to_one_neutral_error(
    store_value: str | Exception,
) -> None:
    sentinel = "provider-secret-and-path"

    with pytest.raises(RuntimeBindingError) as exc_info:
        RuntimeBindingAdapterFactory.dify_transport(
            object(),
            binding=descriptor(),
            secret_store=RecordingSecretStore(store_value),
            base_url="http://runtime.internal:5001",
        )

    assert exc_info.value.code is RuntimeBindingErrorCode.CREDENTIAL_UNAVAILABLE
    assert exc_info.value.__cause__ is None
    assert sentinel not in str(exc_info.value)
    assert sentinel not in repr(exc_info.value)
