#!/usr/bin/env python3
"""Ensure the exact Dify model plugin through Dify's native Console API."""
from __future__ import annotations

import os
import re
import sys
import time
import uuid
from collections.abc import Callable, Mapping

from pydantic import SecretStr

from app.dify_answer_runtime_bootstrap import (
    DifyAnswerRuntimeBootstrapClient,
    DifyAnswerRuntimeBootstrapError,
    DifyAnswerRuntimeBootstrapErrorCode,
)
from app.model_provider_configuration import (
    PLUGIN_UNIQUE_IDENTIFIER,
    PLUGIN_VERSION,
    PROVIDER_ID,
    RUNTIME_VERSION,
)


_ADMIN_EMAIL = "runtime-smoke@aibox.invalid"
_INSTALL_PATH = "/console/api/workspaces/current/plugin/install/marketplace"
_LIST_PATH = "/console/api/workspaces/current/plugin/list"
_SUMMARY_PATH = "/console/api/workspaces/current/model-providers/summary"
_TASK_PATH = "/console/api/workspaces/current/plugin/tasks/"
_UNINSTALL_PATH = "/console/api/workspaces/current/plugin/uninstall"


def remove_drifted_plugin(client: DifyAnswerRuntimeBootstrapClient) -> None:
    """Replace only an unambiguous installation of the pinned provider."""
    plugin_id = PROVIDER_ID.rsplit("/", 1)[0]
    summary = client._request("GET", _SUMMARY_PATH)
    if not isinstance(summary, Mapping):
        raise ValueError("PINNED_PLUGIN_DRIFT_AMBIGUOUS")
    providers = summary.get("data")
    plugins = summary.get("plugins")
    if not isinstance(providers, list) or not isinstance(plugins, Mapping):
        raise ValueError("PINNED_PLUGIN_DRIFT_AMBIGUOUS")
    matches = [
        item for item in providers
        if isinstance(item, Mapping) and item.get("provider") == PROVIDER_ID
    ]
    current = plugins.get(plugin_id)
    if not matches and current is None:
        return
    if (
        len(matches) != 1
        or matches[0].get("plugin_id") != plugin_id
        or not isinstance(current, Mapping)
    ):
        raise ValueError("PINNED_PLUGIN_DRIFT_AMBIGUOUS")
    old_identifier = current.get("plugin_unique_identifier")
    old_version = current.get("version")
    if (
        current.get("plugin_id") != plugin_id
        or not isinstance(old_identifier, str)
        or not isinstance(old_version, str)
    ):
        raise ValueError("PINNED_PLUGIN_DRIFT_AMBIGUOUS")
    if old_identifier == PLUGIN_UNIQUE_IDENTIFIER:
        return
    prefix = f"{plugin_id}:{old_version}@"
    if not old_identifier.startswith(prefix) or not re.fullmatch(
        r"[0-9a-f]{64}", old_identifier[len(prefix):]
    ):
        raise ValueError("PINNED_PLUGIN_DRIFT_AMBIGUOUS")
    inventory = client._request("GET", _LIST_PATH, query={"page": 1, "page_size": 256})
    if not isinstance(inventory, Mapping) or not isinstance(inventory.get("plugins"), list):
        raise ValueError("PINNED_PLUGIN_DRIFT_AMBIGUOUS")
    if type(inventory.get("total")) is not int or inventory["total"] != len(inventory["plugins"]):
        raise ValueError("PINNED_PLUGIN_DRIFT_AMBIGUOUS")
    installed = [
        item for item in inventory["plugins"]
        if isinstance(item, Mapping) and item.get("plugin_id") == plugin_id
    ]
    if len(installed) != 1 or installed[0].get("plugin_unique_identifier") != old_identifier:
        raise ValueError("PINNED_PLUGIN_DRIFT_AMBIGUOUS")
    installation_id = installed[0].get("installation_id")
    if not isinstance(installation_id, str):
        raise ValueError("PINNED_PLUGIN_DRIFT_AMBIGUOUS")
    try:
        if str(uuid.UUID(installation_id)) != installation_id:
            raise ValueError("PINNED_PLUGIN_DRIFT_AMBIGUOUS")
    except ValueError as exc:
        raise ValueError("PINNED_PLUGIN_DRIFT_AMBIGUOUS") from exc
    result = client._request(
        "POST", _UNINSTALL_PATH,
        {"plugin_installation_id": installation_id, "preserve_credentials": True},
    )
    if not isinstance(result, Mapping) or result.get("success") is not True:
        raise ValueError("PINNED_PLUGIN_UNINSTALL_NOT_CONFIRMED")


def ensure_pinned_plugin(
    client: DifyAnswerRuntimeBootstrapClient,
    *,
    sleep: Callable[[float], None] = time.sleep,
    max_polls: int = 60,
) -> str:
    def validate() -> None:
        client.validate_model_provider_plugin_identity(
            provider=PROVIDER_ID,
            version=PLUGIN_VERSION,
            plugin_unique_identifier=PLUGIN_UNIQUE_IDENTIFIER,
        )

    try:
        validate()
    except DifyAnswerRuntimeBootstrapError as exc:
        if exc.code is not DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED:
            raise
    else:
        return "ALREADY_INSTALLED"

    remove_drifted_plugin(client)
    started = client._request(
        "POST", _INSTALL_PATH,
        {"plugin_unique_identifiers": [PLUGIN_UNIQUE_IDENTIFIER]},
    )
    if not isinstance(started, Mapping):
        raise ValueError("PINNED_PLUGIN_INSTALL_RESPONSE_INVALID")
    task_id = started.get("task_id")
    if not isinstance(task_id, str) or not task_id or "/" in task_id:
        # Dify can report an already-installed plugin without scheduling a task.
        if started.get("all_installed") is True:
            validate()
            return "ALREADY_INSTALLED"
        raise ValueError("PINNED_PLUGIN_INSTALL_TASK_MISSING")

    for _ in range(max_polls):
        sleep(3)
        result = client._request("GET", _TASK_PATH + task_id)
        if not isinstance(result, Mapping) or not isinstance(result.get("task"), Mapping):
            raise ValueError("PINNED_PLUGIN_INSTALL_RESPONSE_INVALID")
        task = result["task"]
        raw_status = task.get("status")
        status = raw_status.lower() if isinstance(raw_status, str) else None
        if status in ("failed", "error"):
            raise ValueError("PINNED_PLUGIN_INSTALL_FAILED")
        if status in ("success", "completed"):
            if task.get("completed_plugins") != 1 or task.get("total_plugins") != 1:
                raise ValueError("PINNED_PLUGIN_INSTALL_RESPONSE_INVALID")
            validate()
            return "INSTALLED"
        if status not in ("pending", "running", "installing"):
            raise ValueError("PINNED_PLUGIN_INSTALL_RESPONSE_INVALID")
    raise ValueError("PINNED_PLUGIN_INSTALL_TIMEOUT")


def main() -> int:
    password = os.environ.get("DIFY_SMOKE_ADMIN_PASSWORD", "")
    if not 32 <= len(password) <= 1024:
        print("STOP=PINNED_PLUGIN_ADMIN_CREDENTIAL_MISSING", file=sys.stderr)
        return 2
    try:
        client = DifyAnswerRuntimeBootstrapClient(
            runtime_version=RUNTIME_VERSION, base_url="http://api:5001"
        )
        client.login(_ADMIN_EMAIL, SecretStr(password))
        result = ensure_pinned_plugin(client)
    except DifyAnswerRuntimeBootstrapError as exc:
        print(f"STOP=PINNED_PLUGIN_{exc.code.value}", file=sys.stderr)
        return 2
    except ValueError as exc:
        code = str(exc)
        if not code.startswith("PINNED_PLUGIN_"):
            code = "PINNED_PLUGIN_OPERATION_FAILED"
        print(f"STOP={code}", file=sys.stderr)
        return 2
    except Exception:
        print("STOP=PINNED_PLUGIN_OPERATION_FAILED", file=sys.stderr)
        return 2
    print(f"PINNED_PLUGIN={result}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
