#!/usr/bin/env python3
"""Reconcile the pinned bge-m3 Dify embedding model for initial knowledge setup."""
from __future__ import annotations

import os
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from urllib.parse import urlsplit

from pydantic import SecretStr

from app.dify_answer_runtime_bootstrap import (
    DifyAnswerRuntimeBootstrapClient,
    DifyAnswerRuntimeBootstrapError,
    DifyAnswerRuntimeBootstrapErrorCode,
)
from app.model_provider_configuration import RUNTIME_VERSION


_ADMIN_EMAIL = "runtime-smoke@aibox.invalid"
_PROVIDER = "langgenius/ollama/ollama"
_PLUGIN_VERSION = "1.0.2"
_PLUGIN = "langgenius/ollama:1.0.2@ef203a332d1b2b8952dbaa012be70be3e0a2d576b001489fb3b070efc970ffbe"
_INSTALL = "/console/api/workspaces/current/plugin/install/marketplace"
_TASKS = "/console/api/workspaces/current/plugin/tasks/"
_INVENTORY = "/console/api/workspaces/current/models/model-types/text-embedding"
_CREDENTIALS = "/console/api/workspaces/current/model-providers/langgenius/ollama/ollama/models/credentials"
_CREDENTIAL_NAME = "aibox-initial-bge-m3"


def _active_model(client: DifyAnswerRuntimeBootstrapClient) -> bool:
    inventory = client._request("GET", _INVENTORY)
    if not isinstance(inventory, Mapping) or not isinstance(inventory.get("data"), list):
        raise ValueError("PINNED_EMBEDDING_INVENTORY_INVALID")
    matches = [provider for provider in inventory["data"]
               if isinstance(provider, Mapping) and provider.get("provider") == _PROVIDER]
    if len(matches) > 1:
        raise ValueError("PINNED_EMBEDDING_INVENTORY_INVALID")
    if not matches:
        return False
    models = matches[0].get("models")
    if not isinstance(models, list):
        raise ValueError("PINNED_EMBEDDING_INVENTORY_INVALID")
    active = [model for model in models if isinstance(model, Mapping)
              and model.get("model") == "bge-m3"
              and model.get("model_type") == "text-embedding"
              and model.get("status") == "active"]
    if len(active) > 1:
        raise ValueError("PINNED_EMBEDDING_INVENTORY_INVALID")
    return matches[0].get("status") == "active" and len(active) == 1


def _valid_base_url(value: str) -> bool:
    if not value or any(c.isspace() or ord(c) == 127 for c in value):
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    return (parsed.scheme in ("http", "https") and bool(parsed.hostname)
            and parsed.username is None and parsed.password is None
            and not parsed.path and not parsed.query and not parsed.fragment
            and (port is None or 1 <= port <= 65535)
            and value == parsed.geturl())


def _managed_credential(client: DifyAnswerRuntimeBootstrapClient) -> tuple[str, str]:
    inventory = client._request("GET", _CREDENTIALS, query={
        "model": "bge-m3", "model_type": "text-embedding", "config_from": "custom-model",
    })
    if not isinstance(inventory, Mapping):
        raise ValueError("PINNED_EMBEDDING_CREDENTIAL_READBACK_FAILED")
    if inventory.get("current_credential_name") != _CREDENTIAL_NAME:
        raise ValueError("PINNED_EMBEDDING_ACTIVE_CREDENTIAL_UNMANAGED")
    credential_id = inventory.get("current_credential_id")
    try:
        if not isinstance(credential_id, str) or str(uuid.UUID(credential_id)) != credential_id:
            raise ValueError
    except ValueError:
        raise ValueError("PINNED_EMBEDDING_CREDENTIAL_READBACK_FAILED") from None
    available = inventory.get("available_credentials")
    matches = [item for item in available if isinstance(item, Mapping)
               and item.get("credential_id") == credential_id
               and item.get("credential_name") == _CREDENTIAL_NAME] if isinstance(available, list) else []
    credentials = inventory.get("credentials")
    if len(matches) != 1 or not isinstance(credentials, Mapping):
        raise ValueError("PINNED_EMBEDDING_CREDENTIAL_READBACK_FAILED")
    current_url = credentials.get("base_url")
    if not isinstance(current_url, str) or not _valid_base_url(current_url):
        raise ValueError("PINNED_EMBEDDING_CREDENTIAL_READBACK_FAILED")
    return credential_id, current_url


def _ensure_active_endpoint(client: DifyAnswerRuntimeBootstrapClient, base_url: str) -> str:
    if not base_url:
        return "ALREADY_CONFIGURED"
    if not _valid_base_url(base_url):
        raise ValueError("PINNED_EMBEDDING_BASE_URL_INVALID")
    credential_id, current_url = _managed_credential(client)
    if current_url == base_url:
        return "ALREADY_CONFIGURED"
    payload = {"model": "bge-m3", "model_type": "text-embedding",
               "credentials": {"base_url": base_url, "context_size": "8192"}}
    checked = client._request("POST", _CREDENTIALS + "/validate", payload)
    if not isinstance(checked, Mapping) or checked.get("result") != "success":
        raise ValueError("PINNED_EMBEDDING_CAPABILITY_UNAVAILABLE")
    updated = client._request("PUT", _CREDENTIALS, {
        **payload, "name": _CREDENTIAL_NAME, "credential_id": credential_id,
    })
    if not isinstance(updated, Mapping) or updated.get("result") != "success":
        raise ValueError("PINNED_EMBEDDING_CONFIGURATION_FAILED")
    if _managed_credential(client) != (credential_id, base_url) or not _active_model(client):
        raise ValueError("PINNED_EMBEDDING_READBACK_FAILED")
    return "UPDATED"


def ensure_pinned_embedding(
    client: DifyAnswerRuntimeBootstrapClient,
    *,
    base_url: str,
    sleep: Callable[[float], None] = time.sleep,
    max_polls: int = 60,
) -> str:
    try:
        client.validate_model_provider_plugin_identity(
            provider=_PROVIDER, version=_PLUGIN_VERSION, plugin_unique_identifier=_PLUGIN
        )
    except DifyAnswerRuntimeBootstrapError as exc:
        if exc.code is not DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED:
            raise
        installed = False
    else:
        installed = True

    if installed and _active_model(client):
        return _ensure_active_endpoint(client, base_url)
    if not base_url:
        raise ValueError("PINNED_EMBEDDING_BASE_URL_REQUIRED")
    if not _valid_base_url(base_url):
        raise ValueError("PINNED_EMBEDDING_BASE_URL_INVALID")

    if not installed:
        started = client._request("POST", _INSTALL, {"plugin_unique_identifiers": [_PLUGIN]})
        if not isinstance(started, Mapping):
            raise ValueError("PINNED_EMBEDDING_INSTALL_RESPONSE_INVALID")
        task_id = started.get("task_id")
        if not isinstance(task_id, str) or not task_id or "/" in task_id:
            if started.get("all_installed") is not True:
                raise ValueError("PINNED_EMBEDDING_INSTALL_TASK_MISSING")
        else:
            for _ in range(max_polls):
                sleep(3)
                result = client._request("GET", _TASKS + task_id)
                if not isinstance(result, Mapping) or not isinstance(result.get("task"), Mapping):
                    raise ValueError("PINNED_EMBEDDING_INSTALL_RESPONSE_INVALID")
                task = result["task"]
                status = task.get("status")
                status = status.lower() if isinstance(status, str) else None
                if status in ("failed", "error"):
                    raise ValueError("PINNED_EMBEDDING_INSTALL_FAILED")
                if status in ("success", "completed"):
                    if task.get("completed_plugins") != 1 or task.get("total_plugins") != 1:
                        raise ValueError("PINNED_EMBEDDING_INSTALL_RESPONSE_INVALID")
                    break
                if status not in ("pending", "running", "installing"):
                    raise ValueError("PINNED_EMBEDDING_INSTALL_RESPONSE_INVALID")
            else:
                raise ValueError("PINNED_EMBEDDING_INSTALL_TIMEOUT")
        client.validate_model_provider_plugin_identity(
            provider=_PROVIDER, version=_PLUGIN_VERSION, plugin_unique_identifier=_PLUGIN
        )

    if _active_model(client):
        return _ensure_active_endpoint(client, base_url)
    payload = {"model": "bge-m3", "model_type": "text-embedding",
               "credentials": {"base_url": base_url, "context_size": "8192"}}
    checked = client._request("POST", _CREDENTIALS + "/validate", payload)
    if not isinstance(checked, Mapping) or checked.get("result") != "success":
        raise ValueError("PINNED_EMBEDDING_CAPABILITY_UNAVAILABLE")
    configured = client._request("POST", _CREDENTIALS, {**payload, "name": _CREDENTIAL_NAME})
    if not isinstance(configured, Mapping) or configured.get("result") != "success":
        raise ValueError("PINNED_EMBEDDING_CONFIGURATION_FAILED")
    if not _active_model(client):
        raise ValueError("PINNED_EMBEDDING_READBACK_FAILED")
    if _managed_credential(client)[1] != base_url:
        raise ValueError("PINNED_EMBEDDING_READBACK_FAILED")
    return "CONFIGURED"


def main() -> int:
    password = os.environ.get("DIFY_SMOKE_ADMIN_PASSWORD", "")
    if not 32 <= len(password) <= 1024:
        print("STOP=PINNED_EMBEDDING_ADMIN_CREDENTIAL_MISSING", file=sys.stderr)
        return 2
    try:
        client = DifyAnswerRuntimeBootstrapClient(
            runtime_version=RUNTIME_VERSION, base_url="http://api:5001"
        )
        client.login(_ADMIN_EMAIL, SecretStr(password))
        result = ensure_pinned_embedding(
            client, base_url=os.environ.get("AI_BOX_DIFY_EMBEDDING_BASE_URL", "")
        )
    except DifyAnswerRuntimeBootstrapError as exc:
        print(f"STOP=PINNED_EMBEDDING_{exc.code.value}", file=sys.stderr)
        return 2
    except ValueError as exc:
        code = str(exc)
        if not code.startswith("PINNED_EMBEDDING_"):
            code = "PINNED_EMBEDDING_OPERATION_FAILED"
        print(f"STOP={code}", file=sys.stderr)
        return 2
    except Exception:
        print("STOP=PINNED_EMBEDDING_OPERATION_FAILED", file=sys.stderr)
        return 2
    print(f"PINNED_EMBEDDING={result}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
