from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app.dify_answer_runtime_bootstrap import (
    DifyAnswerRuntimeBootstrapError,
    DifyAnswerRuntimeBootstrapErrorCode,
)


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ensure-pinned-dify-embedding.py"
PLUGIN = "langgenius/ollama:1.0.2@ef203a332d1b2b8952dbaa012be70be3e0a2d576b001489fb3b070efc970ffbe"
INVENTORY = "/console/api/workspaces/current/models/model-types/text-embedding"
CREDENTIALS = "/console/api/workspaces/current/model-providers/langgenius/ollama/ollama/models/credentials"


def operator():
    spec = importlib.util.spec_from_file_location("ensure_pinned_dify_embedding", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeClient:
    def __init__(self, *, installed: bool = False, active: bool = False,
                 validation: str = "success", task_status: str = "success",
                 base_url: str = "http://aibox-dev-ollama:11434",
                 credential_name: str = "aibox-initial-bge-m3") -> None:
        self.installed = installed
        self.active = active
        self.validation = validation
        self.task_status = task_status
        self.base_url = base_url
        self.credential_name = credential_name
        self.calls: list[tuple[str, str, object]] = []

    def validate_model_provider_plugin_identity(self, **kwargs: str) -> None:
        self.calls.append(("VALIDATE", kwargs["plugin_unique_identifier"], None))
        if not self.installed:
            raise DifyAnswerRuntimeBootstrapError(
                DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED
            )

    def _request(self, method: str, path: str, body: object = None, query: object = None):
        self.calls.append((method, path, body))
        if path.endswith("/plugin/install/marketplace"):
            assert body == {"plugin_unique_identifiers": [PLUGIN]}
            return {"task_id": "install-task"}
        if path.endswith("/plugin/tasks/install-task"):
            if self.task_status == "success":
                self.installed = True
            return {"task": {"status": self.task_status, "completed_plugins": 1, "total_plugins": 1}}
        if path == INVENTORY:
            return {"data": [{"provider": "langgenius/ollama/ollama", "status": "active",
                              "models": [{"model": "bge-m3", "model_type": "text-embedding",
                                          "status": "active" if self.active else "unavailable"}]}]}
        if path == CREDENTIALS + "/validate":
            return {"result": self.validation}
        if path == CREDENTIALS and method == "GET":
            assert query == {"model": "bge-m3", "model_type": "text-embedding",
                             "config_from": "custom-model"}
            return {"current_credential_id": "6bb938c0-45e4-4316-a8fd-9786457fb8d1",
                    "current_credential_name": self.credential_name,
                    "available_credentials": [{"credential_id": "6bb938c0-45e4-4316-a8fd-9786457fb8d1",
                                               "credential_name": self.credential_name}],
                    "credentials": {"base_url": self.base_url, "context_size": "8192"}}
        if path == CREDENTIALS and method == "PUT":
            assert isinstance(body, dict)
            self.base_url = body["credentials"]["base_url"]
            return {"result": "success"}
        if path == CREDENTIALS:
            self.active = True
            self.base_url = body["credentials"]["base_url"]
            return {"result": "success"}
        raise AssertionError((method, path))


def test_existing_active_model_is_read_only_without_endpoint() -> None:
    client = FakeClient(installed=True, active=True)
    assert operator().ensure_pinned_embedding(client, base_url="", sleep=lambda _: None) == "ALREADY_CONFIGURED"
    assert not any(call[0] == "POST" for call in client.calls)


def test_existing_active_model_rebinds_managed_credential_to_requested_local_endpoint() -> None:
    client = FakeClient(installed=True, active=True)
    assert operator().ensure_pinned_embedding(
        client, base_url="http://embedding:11434", sleep=lambda _: None
    ) == "UPDATED"
    assert client.base_url == "http://embedding:11434"
    assert any(method == "PUT" and path == CREDENTIALS for method, path, _ in client.calls)


def test_existing_active_model_at_requested_endpoint_does_not_mutate() -> None:
    client = FakeClient(installed=True, active=True, base_url="http://embedding:11434")
    assert operator().ensure_pinned_embedding(
        client, base_url="http://embedding:11434", sleep=lambda _: None
    ) == "ALREADY_CONFIGURED"
    assert any(method == "GET" and path == CREDENTIALS for method, path, _ in client.calls)
    assert not any(method in ("POST", "PUT") for method, _, _ in client.calls)


def test_existing_unmanaged_active_credential_is_not_overwritten() -> None:
    client = FakeClient(installed=True, active=True, credential_name="other-model")
    with pytest.raises(ValueError, match="PINNED_EMBEDDING_ACTIVE_CREDENTIAL_UNMANAGED"):
        operator().ensure_pinned_embedding(
            client, base_url="http://embedding:11434", sleep=lambda _: None
        )
    assert not any(method in ("POST", "PUT") for method, _, _ in client.calls)


def test_fresh_dify_installs_exact_plugin_and_configures_model() -> None:
    client = FakeClient()
    assert operator().ensure_pinned_embedding(
        client, base_url="http://ollama:11434", sleep=lambda _: None
    ) == "CONFIGURED"
    assert client.installed and client.active
    assert ("POST", CREDENTIALS + "/validate", {
        "model": "bge-m3", "model_type": "text-embedding",
        "credentials": {"base_url": "http://ollama:11434", "context_size": "8192"},
    }) in client.calls
    assert operator().ensure_pinned_embedding(
        client, base_url="", sleep=lambda _: None
    ) == "ALREADY_CONFIGURED"


def test_missing_endpoint_stops_before_mutation() -> None:
    client = FakeClient()
    with pytest.raises(ValueError, match="PINNED_EMBEDDING_BASE_URL_REQUIRED"):
        operator().ensure_pinned_embedding(client, base_url="", sleep=lambda _: None)
    assert not any(call[0] == "POST" for call in client.calls)


@pytest.mark.parametrize("url", ["http://user:password@ollama:11434", "http://ollama:11434/path", "ftp://ollama:11434", "http://ollama:11434?x=1", "http://olla ma:11434"])
def test_invalid_endpoint_stops_before_mutation(url: str) -> None:
    client = FakeClient()
    with pytest.raises(ValueError, match="PINNED_EMBEDDING_BASE_URL_INVALID"):
        operator().ensure_pinned_embedding(client, base_url=url, sleep=lambda _: None)
    assert not any(call[0] == "POST" for call in client.calls)


def test_failed_native_validation_does_not_configure() -> None:
    client = FakeClient(installed=True, validation="error")
    with pytest.raises(ValueError, match="PINNED_EMBEDDING_CAPABILITY_UNAVAILABLE"):
        operator().ensure_pinned_embedding(client, base_url="http://ollama:11434", sleep=lambda _: None)
    assert not any(call[1] == CREDENTIALS for call in client.calls)


def test_wrong_plugin_pin_does_not_mutate_model() -> None:
    class WrongPinClient(FakeClient):
        def validate_model_provider_plugin_identity(self, **kwargs: str) -> None:
            raise DifyAnswerRuntimeBootstrapError(
                DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED
            )

    client = WrongPinClient(installed=True)
    with pytest.raises(DifyAnswerRuntimeBootstrapError):
        operator().ensure_pinned_embedding(client, base_url="http://ollama:11434", sleep=lambda _: None)
    assert not any(call[1] == CREDENTIALS for call in client.calls)


def test_install_timeout_is_bounded() -> None:
    client = FakeClient(task_status="pending")
    with pytest.raises(ValueError, match="PINNED_EMBEDDING_INSTALL_TIMEOUT"):
        operator().ensure_pinned_embedding(client, base_url="http://ollama:11434", sleep=lambda _: None, max_polls=2)
