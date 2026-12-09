from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path

import pytest

from app.dify_answer_runtime_bootstrap import (
    DifyAnswerRuntimeBootstrapError,
    DifyAnswerRuntimeBootstrapErrorCode,
)
from app.model_provider_configuration import PLUGIN_UNIQUE_IDENTIFIER


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ensure-pinned-dify-plugin.py"


def load_operator():
    spec = importlib.util.spec_from_file_location("ensure_pinned_dify_plugin", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeClient:
    def __init__(self, *, installed: bool = False, task_status: str = "success") -> None:
        self.installed = installed
        self.task_status = task_status
        self.calls: list[tuple[str, str, object]] = []

    def validate_model_provider_plugin_identity(self, **kwargs: str) -> None:
        self.calls.append(("VALIDATE", kwargs["plugin_unique_identifier"], None))
        if not self.installed:
            raise DifyAnswerRuntimeBootstrapError(
                DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED
            )

    def _request(self, method: str, path: str, body: object = None, **kwargs: object):
        self.calls.append((method, path, body))
        if method == "GET" and path.endswith("/model-providers/summary"):
            return {"data": [], "plugins": {}}
        if method == "POST":
            return {"task_id": "install-task"}
        if self.task_status == "success":
            self.installed = True
        return {"task": {"status": self.task_status, "completed_plugins": 1, "total_plugins": 1}}


def test_already_installed_is_read_only() -> None:
    client = FakeClient(installed=True)
    assert load_operator().ensure_pinned_plugin(client, sleep=lambda _: None) == "ALREADY_INSTALLED"
    assert client.calls == [("VALIDATE", PLUGIN_UNIQUE_IDENTIFIER, None)]


def test_missing_plugin_installs_exact_pin_and_revalidates() -> None:
    client = FakeClient()
    assert load_operator().ensure_pinned_plugin(client, sleep=lambda _: None) == "INSTALLED"
    assert ("POST", "/console/api/workspaces/current/plugin/install/marketplace", {
        "plugin_unique_identifiers": [PLUGIN_UNIQUE_IDENTIFIER],
    }) in client.calls
    assert client.calls[-1] == ("VALIDATE", PLUGIN_UNIQUE_IDENTIFIER, None)


class DriftedClient(FakeClient):
    old_identifier = "langgenius/openai_api_compatible:0.0.68@" + "a" * 64
    installation_id = str(uuid.UUID(int=1))

    def __init__(self, *, duplicate: bool = False) -> None:
        super().__init__()
        self.duplicate = duplicate

    def _request(self, method: str, path: str, body: object = None, **kwargs: object):
        if method == "GET" and path.endswith("/model-providers/summary"):
            self.calls.append((method, path, body))
            return {
                "data": [{
                    "provider": "langgenius/openai_api_compatible/openai_api_compatible",
                    "plugin_id": "langgenius/openai_api_compatible",
                }],
                "plugins": {"langgenius/openai_api_compatible": {
                    "plugin_id": "langgenius/openai_api_compatible",
                    "version": "0.0.68",
                    "plugin_unique_identifier": self.old_identifier,
                }},
            }
        if method == "GET" and path.endswith("/plugin/list"):
            self.calls.append((method, path, body))
            entries = [{
                "plugin_id": "langgenius/openai_api_compatible",
                "plugin_unique_identifier": self.old_identifier,
                "installation_id": self.installation_id,
            }]
            plugins = entries + entries if self.duplicate else entries
            return {"plugins": plugins, "total": len(plugins)}
        if method == "POST" and path.endswith("/plugin/uninstall"):
            self.calls.append((method, path, body))
            return {"success": True}
        return super()._request(method, path, body, **kwargs)


def test_drifted_plugin_is_replaced_once_with_credentials_preserved() -> None:
    client = DriftedClient()
    assert load_operator().ensure_pinned_plugin(client, sleep=lambda _: None) == "INSTALLED"
    uninstall = [call for call in client.calls if call[1].endswith("/plugin/uninstall")]
    assert uninstall == [("POST", "/console/api/workspaces/current/plugin/uninstall", {
        "plugin_installation_id": client.installation_id,
        "preserve_credentials": True,
    })]
    assert client.calls.index(uninstall[0]) < next(
        index for index, call in enumerate(client.calls)
        if call[1].endswith("/plugin/install/marketplace")
    )
    assert client.calls[-1] == ("VALIDATE", PLUGIN_UNIQUE_IDENTIFIER, None)


def test_ambiguous_drifted_plugin_never_mutates_dify() -> None:
    client = DriftedClient(duplicate=True)
    with pytest.raises(ValueError, match="PINNED_PLUGIN_DRIFT_AMBIGUOUS"):
        load_operator().ensure_pinned_plugin(client, sleep=lambda _: None)
    assert not [call for call in client.calls if call[0] == "POST"]


def test_truncated_drifted_inventory_never_uninstalls() -> None:
    class TruncatedClient(DriftedClient):
        def _request(self, method: str, path: str, body: object = None, **kwargs: object):
            result = super()._request(method, path, body, **kwargs)
            if method == "GET" and path.endswith("/plugin/list"):
                return {**result, "total": 257}
            return result

    client = TruncatedClient()
    with pytest.raises(ValueError, match="PINNED_PLUGIN_DRIFT_AMBIGUOUS"):
        load_operator().ensure_pinned_plugin(client, sleep=lambda _: None)
    assert not [call for call in client.calls if call[0] == "POST"]


@pytest.mark.parametrize("status", ["failed", "error"])
def test_failed_install_never_reports_success(status: str) -> None:
    with pytest.raises(ValueError, match="PINNED_PLUGIN_INSTALL_FAILED"):
        load_operator().ensure_pinned_plugin(FakeClient(task_status=status), sleep=lambda _: None)


def test_install_timeout_is_bounded() -> None:
    client = FakeClient(task_status="pending")
    with pytest.raises(ValueError, match="PINNED_PLUGIN_INSTALL_TIMEOUT"):
        load_operator().ensure_pinned_plugin(client, sleep=lambda _: None, max_polls=2)
    assert len([call for call in client.calls if call[1].startswith("/console/api/workspaces/current/plugin/tasks/")]) == 2


def test_unavailable_precheck_does_not_attempt_install() -> None:
    class UnavailableClient(FakeClient):
        def validate_model_provider_plugin_identity(self, **kwargs: str) -> None:
            raise DifyAnswerRuntimeBootstrapError(DifyAnswerRuntimeBootstrapErrorCode.UNAVAILABLE)

    client = UnavailableClient()
    with pytest.raises(DifyAnswerRuntimeBootstrapError):
        load_operator().ensure_pinned_plugin(client, sleep=lambda _: None)
    assert not client.calls


def test_wrong_pin_after_task_does_not_report_success() -> None:
    class WrongPinClient(FakeClient):
        def validate_model_provider_plugin_identity(self, **kwargs: str) -> None:
            raise DifyAnswerRuntimeBootstrapError(
                DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED
            )

    client = WrongPinClient()
    with pytest.raises(DifyAnswerRuntimeBootstrapError):
        load_operator().ensure_pinned_plugin(client, sleep=lambda _: None)
    assert any(call[0] == "POST" for call in client.calls)
