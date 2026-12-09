from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import socket
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from http.cookiejar import CookieJar
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import (
    HTTPRedirectHandler,
    HTTPCookieProcessor,
    OpenerDirector,
    ProxyHandler,
    Request,
    build_opener,
)

from pydantic import SecretStr
from app.model_provider_configuration import (
    ModelProviderConfigurationInput, PROVIDER_ID, PLUGIN_VERSION, PLUGIN_UNIQUE_IDENTIFIER,
)

from app.runtime_adapter import RuntimeAdapterError, RuntimeAdapterErrorCode


_SUPPORTED_DIFY_VERSION = "1.17.0"
_LOGICAL_NAME = "aibox-enterprise-knowledge-answer-v1"
_PROVIDER_MARKER = "__AIBOX_MODEL_PROVIDER__"
_MODEL_MARKER = "__AIBOX_MODEL_NAME__"
_MAX_DSL_BYTES = 1_048_576
_MAX_RESPONSE_BYTES = 1_048_576


class DifyAnswerRuntimeBootstrapErrorCode(StrEnum):
    CONFIGURATION = "CONFIGURATION"
    MODEL_PROVIDER_CONFIGURATION_REQUIRED = "MODEL_PROVIDER_CONFIGURATION_REQUIRED"
    AMBIGUOUS_STATE = "AMBIGUOUS_STATE"
    NOT_FOUND = "NOT_FOUND"
    UNAVAILABLE = "UNAVAILABLE"
    UNAUTHORIZED = "UNAUTHORIZED"
    REJECTED = "REJECTED"
    INVALID_RESPONSE = "INVALID_RESPONSE"


_ERROR_MESSAGES = {
    DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION: "Answer runtime bootstrap configuration is invalid.",
    DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED: (
        "A configured structured-output model is required."
    ),
    DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE: "Answer runtime bootstrap state is ambiguous.",
    DifyAnswerRuntimeBootstrapErrorCode.NOT_FOUND: "Answer runtime bootstrap object was not found.",
    DifyAnswerRuntimeBootstrapErrorCode.UNAVAILABLE: "Answer runtime bootstrap is unavailable.",
    DifyAnswerRuntimeBootstrapErrorCode.UNAUTHORIZED: "Answer runtime bootstrap is unauthorized.",
    DifyAnswerRuntimeBootstrapErrorCode.REJECTED: "Answer runtime bootstrap request was rejected.",
    DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE: "Answer runtime bootstrap returned an invalid response.",
}


class DifyAnswerRuntimeBootstrapError(RuntimeError):
    def __init__(self, code: DifyAnswerRuntimeBootstrapErrorCode) -> None:
        self.code = code
        super().__init__(_ERROR_MESSAGES[code])


class ConsoleJsonTransport(Protocol):
    def request(
        self,
        method: str,
        path: str,
        json_body: Mapping[str, object] | None = None,
        query: Mapping[str, str | int] | None = None,
    ) -> object: ...


@dataclass(frozen=True)
class DifyConfiguredModel:
    provider: str
    model: str


@dataclass(frozen=True)
class DifyModelCredentialTarget:
    provider: str
    model: str
    model_type: str
    credential_name: str


@dataclass(frozen=True)
class DifyModelCredentialMetadata:
    credential_id: str
    credential_name: str


@dataclass(frozen=True)
class DifyModelCredentialInventory:
    current_credential_id: str | None
    current_credential_name: str | None
    available_credentials: tuple[DifyModelCredentialMetadata, ...]


@dataclass(frozen=True)
class DifyRenderedAnswerDsl:
    content: str
    semantic_digest: str
    model: DifyConfiguredModel


@dataclass(frozen=True)
class DifyProvisionedAnswerRuntime:
    runtime_app_id: str
    runtime_workflow_id: str
    runtime_app_key_id: str
    api_token: SecretStr
    logical_name: str
    semantic_digest: str


def _bootstrap_error(code: DifyAnswerRuntimeBootstrapErrorCode) -> DifyAnswerRuntimeBootstrapError:
    return DifyAnswerRuntimeBootstrapError(code)


def _identifier(value: object, *, maximum_length: int = 255) -> str:
    if not isinstance(value, str):
        raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
    normalized = value.strip()
    if (
        not normalized
        or len(normalized) > maximum_length
        or any(ord(character) < 32 or ord(character) == 127 for character in normalized)
    ):
        raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
    return normalized


def _uuid(value: object) -> str:
    try:
        return str(uuid.UUID(_identifier(value, maximum_length=64)))
    except ValueError:
        raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE) from None


def _generation_id(value: object) -> str:
    normalized = _identifier(value, maximum_length=32)
    if len(normalized) != 32 or any(character not in "0123456789abcdef" for character in normalized):
        raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
    return normalized


def _secret(value: object) -> SecretStr:
    token = _identifier(value, maximum_length=4096)
    if not token.startswith("app-"):
        raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
    return SecretStr(token)


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
    return value


def _items(value: object) -> list[Mapping[str, object]]:
    if not isinstance(value, list):
        raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
    return [_mapping(item) for item in value]


def _translate_runtime_error(exc: RuntimeAdapterError) -> DifyAnswerRuntimeBootstrapError:
    if exc.code is RuntimeAdapterErrorCode.AMBIGUOUS_WRITE:
        return _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
    if exc.code is RuntimeAdapterErrorCode.UNAUTHORIZED:
        return _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.UNAUTHORIZED)
    if exc.code is RuntimeAdapterErrorCode.NOT_FOUND:
        return _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.NOT_FOUND)
    if exc.code is RuntimeAdapterErrorCode.INVALID_RESPONSE:
        return _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
    if exc.code in {RuntimeAdapterErrorCode.REJECTED, RuntimeAdapterErrorCode.RATE_LIMITED}:
        return _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.REJECTED)
    return _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.UNAVAILABLE)


class DifyAnswerRuntimeBootstrapClient:
    """Dify 1.17.0-only Console installer; never used by Product query traffic."""

    def __init__(
        self,
        *,
        runtime_version: str,
        transport: ConsoleJsonTransport | None = None,
        base_url: str | None = None,
        timeout_seconds: float = 15,
    ) -> None:
        if not isinstance(runtime_version, str) or runtime_version.strip() != _SUPPORTED_DIFY_VERSION:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        if transport is not None and base_url is not None:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        if transport is None:
            if base_url is None:
                raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
            transport = _UrllibConsoleJsonTransport(
                base_url=base_url,
                timeout_seconds=timeout_seconds,
            )
        self._transport = transport

    def login(self, email: str, password: SecretStr) -> None:
        login = getattr(self._transport, "login", None)
        if not callable(login):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        try:
            login(email, password)
        except RuntimeAdapterError as exc:
            raise _translate_runtime_error(exc) from None

    @staticmethod
    def logical_name(semantic_digest: str, generation_id: str) -> str:
        if (
            not isinstance(semantic_digest, str)
            or len(semantic_digest) != 64
            or any(character not in "0123456789abcdef" for character in semantic_digest)
        ):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        return f"{_LOGICAL_NAME}-{semantic_digest[:12]}-{_generation_id(generation_id)}"

    @staticmethod
    def managed_description(semantic_digest: str, generation_id: str) -> str:
        normalized_generation = _generation_id(generation_id)
        DifyAnswerRuntimeBootstrapClient.logical_name(semantic_digest, normalized_generation)
        return (
            "AI Box managed answer runtime; "
            f"semantic-sha256={semantic_digest}; generation={normalized_generation}"
        )

    def _request(
        self,
        method: str,
        path: str,
        json_body: Mapping[str, object] | None = None,
        query: Mapping[str, str | int] | None = None,
    ) -> object:
        try:
            return self._transport.request(method, path, json_body, query)
        except RuntimeAdapterError:
            raise
        except Exception:  # noqa: BLE001 - Console transport is an untrusted boundary
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.UNAVAILABLE) from None

    def configured_model(self) -> DifyConfiguredModel:
        try:
            default_raw = self._request(
                "GET",
                "/console/api/workspaces/current/default-model",
                query={"model_type": "llm"},
            )
        except RuntimeAdapterError as exc:
            raise _translate_runtime_error(exc) from None
        default_payload = _mapping(default_raw)
        if "data" not in default_payload:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
        if default_payload.get("data") is None:
            raise _bootstrap_error(
                DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED
            )
        default = _mapping(default_payload.get("data"))
        if default.get("model_type") != "llm":
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
        model = _identifier(default.get("model"))
        provider = _identifier(_mapping(default.get("provider")).get("provider"))
        try:
            models_raw = self._request(
                "GET",
                f"/console/api/workspaces/current/model-providers/{quote(provider, safe='')}/models",
            )
        except RuntimeAdapterError as exc:
            raise _translate_runtime_error(exc) from None
        models_payload = _mapping(models_raw)
        if "data" not in models_payload:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
        models = _items(models_payload.get("data"))
        for item in models:
            _identifier(item.get("model"))
            status = item.get("status")
            features = item.get("features")
            if not isinstance(status, str) or not isinstance(features, list) or not all(
                isinstance(feature, str) for feature in features
            ):
                raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
        matches = [item for item in models if item.get("model") == model]
        if not matches:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED) from None
        if len(matches) != 1:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
        match = matches[0]
        if match.get("status") != "active" or "structured-output" not in match.get("features", []):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED)
        return DifyConfiguredModel(provider=provider, model=model)

    def validate_model_provider_plugin_identity(
        self,
        *,
        provider: str,
        version: str,
        plugin_unique_identifier: str,
    ) -> None:
        normalized_provider = _identifier(provider)
        normalized_version = _identifier(version, maximum_length=64)
        normalized_unique_identifier = _identifier(plugin_unique_identifier)
        if normalized_provider.count("/") != 2:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        expected_plugin_id = normalized_provider.rsplit("/", 1)[0]
        try:
            payload = _mapping(
                self._request(
                    "GET",
                    "/console/api/workspaces/current/model-providers/summary",
                )
            )
        except RuntimeAdapterError as exc:
            raise _translate_runtime_error(exc) from None
        provider_matches: list[Mapping[str, object]] = []
        for item in _items(payload.get("data")):
            item_provider = _identifier(item.get("provider"))
            _identifier(item.get("plugin_id"))
            if item_provider == normalized_provider:
                provider_matches.append(item)
        if len(provider_matches) != 1:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED)
        if provider_matches[0].get("plugin_id") != expected_plugin_id:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
        plugins = _mapping(payload.get("plugins"))
        plugin = _mapping(plugins.get(expected_plugin_id))
        if (
            _identifier(plugin.get("plugin_id")) != expected_plugin_id
            or _identifier(plugin.get("version"), maximum_length=64) != normalized_version
            or _identifier(plugin.get("plugin_unique_identifier"))
            != normalized_unique_identifier
        ):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED)

    @staticmethod
    def _model_credential_target(target: DifyModelCredentialTarget) -> DifyModelCredentialTarget:
        provider = _identifier(target.provider)
        model = _identifier(target.model)
        model_type = _identifier(target.model_type, maximum_length=32)
        credential_name = _identifier(target.credential_name, maximum_length=30)
        if model_type != "llm":
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        return DifyModelCredentialTarget(
            provider=provider,
            model=model,
            model_type=model_type,
            credential_name=credential_name,
        )

    @staticmethod
    def _model_credential_payload(credentials: Mapping[str, object]) -> dict[str, str]:
        expected = {
            "display_name",
            "api_key",
            "endpoint_url",
            "endpoint_model_name",
            "mode",
            "context_size",
            "max_tokens_to_sample",
            "structured_output_support",
        }
        disabled_profile = set(credentials) == expected | {"agent_thought_support", "compatibility_mode"}
        if disabled_profile:
            if (
                credentials.get("agent_thought_support") != "supported"
                or credentials.get("compatibility_mode") != "extended"
                or credentials.get("endpoint_model_name") != "mimo/mimo-v2.5"
            ):
                raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
            expected |= {"agent_thought_support", "compatibility_mode"}
        if set(credentials) != expected:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        values = {
            name: _identifier(credentials.get(name), maximum_length=4096)
            for name in sorted(expected)
        }
        if values["mode"] != "chat" or values["structured_output_support"] != "supported":
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        try:
            context_size = int(values["context_size"])
            max_tokens = int(values["max_tokens_to_sample"])
        except ValueError:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION) from None
        if not 1 <= max_tokens <= context_size <= 2_000_000:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        endpoint = urlsplit(values["endpoint_url"])
        if (
            endpoint.scheme not in {"http", "https"}
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.password is not None
            or endpoint.query
            or endpoint.fragment
        ):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        # The pinned OpenAI-compatible plugin must validate through its
        # streaming path. Some compatible gateways return SSE even when the
        # non-streaming validation request is used, which the plugin rejects as
        # invalid JSON. Keep this exact-version quirk inside the Dify adapter.
        values["stream_mode_auth"] = "use"
        return values

    def _model_credential_inventory(
        self,
        target: DifyModelCredentialTarget,
    ) -> DifyModelCredentialInventory:
        target = self._model_credential_target(target)
        try:
            payload = _mapping(
                self._request(
                    "GET",
                    f"/console/api/workspaces/current/model-providers/{quote(target.provider, safe='')}/models/credentials",
                    query={
                        "model": target.model,
                        "model_type": target.model_type,
                        "config_from": "custom-model",
                    },
                )
            )
        except RuntimeAdapterError as exc:
            raise _translate_runtime_error(exc) from None
        current_id_raw = payload.get("current_credential_id")
        current_name_raw = payload.get("current_credential_name")
        if (current_id_raw is None) != (current_name_raw is None):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
        current_id = None if current_id_raw is None else _uuid(current_id_raw)
        current_name = (
            None
            if current_name_raw is None
            else _identifier(current_name_raw, maximum_length=30)
        )
        if not isinstance(payload.get("credentials"), Mapping):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
        available_raw = payload.get("available_credentials")
        available = tuple(
            DifyModelCredentialMetadata(
                credential_id=_uuid(item.get("credential_id")),
                credential_name=_identifier(item.get("credential_name"), maximum_length=30),
            )
            for item in _items(available_raw)
        )
        return DifyModelCredentialInventory(
            current_credential_id=current_id,
            current_credential_name=current_name,
            available_credentials=available,
        )

    def validate_model_credentials(
        self,
        target: DifyModelCredentialTarget,
        credentials: Mapping[str, object],
    ) -> None:
        target = self._model_credential_target(target)
        payload = self._model_credential_payload(credentials)
        self._validate_model_credentials_payload(target, payload)

    def validate_bound_model_credential(
        self,
        target: DifyModelCredentialTarget,
        credentials: Mapping[str, object],
    ) -> None:
        """Validate the exact managed binding without mutating Dify state."""

        target = self._model_credential_target(target)
        payload = self._model_credential_payload(credentials)
        self._validate_model_credentials_payload(target, payload)
        existing, inventory = self._exact_model_credential(target)
        if (
            existing is None
            or inventory.current_credential_id != existing.credential_id
            or inventory.current_credential_name != existing.credential_name
        ):
            raise _bootstrap_error(
                DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED
            )
        configured = self.configured_model()
        if configured.provider != target.provider or configured.model != target.model:
            raise _bootstrap_error(
                DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED
            )

    def _validate_model_credentials_payload(
        self,
        target: DifyModelCredentialTarget,
        payload: Mapping[str, object],
    ) -> None:
        try:
            result = _mapping(
                self._request(
                    "POST",
                    f"/console/api/workspaces/current/model-providers/{quote(target.provider, safe='')}/models/credentials/validate",
                    {
                        "model": target.model,
                        "model_type": target.model_type,
                        "credentials": payload,
                    },
                )
            )
        except RuntimeAdapterError as exc:
            raise _translate_runtime_error(exc) from None
        if result.get("result") == "error":
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.REJECTED)
        if result != {"result": "success", "error": None}:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)

    def _exact_model_credential(
        self,
        target: DifyModelCredentialTarget,
    ) -> tuple[DifyModelCredentialMetadata | None, DifyModelCredentialInventory]:
        inventory = self._model_credential_inventory(target)
        matches = [
            item
            for item in inventory.available_credentials
            if item.credential_name == target.credential_name
        ]
        if len(matches) > 1:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
        return (None if not matches else matches[0], inventory)

    def rebind_model_credential(
        self,
        target: DifyModelCredentialTarget,
        credentials: Mapping[str, object],
    ) -> DifyModelCredentialMetadata:
        target = self._model_credential_target(target)
        payload = self._model_credential_payload(credentials)
        self._validate_model_credentials_payload(target, payload)
        existing, inventory = self._exact_model_credential(target)
        body: dict[str, object] = {
            "model": target.model,
            "model_type": target.model_type,
            "credentials": payload,
            "name": target.credential_name,
        }
        if existing is None:
            try:
                result = _mapping(
                    self._request(
                        "POST",
                        f"/console/api/workspaces/current/model-providers/{quote(target.provider, safe='')}/models/credentials",
                        body,
                    )
                )
                if result != {"result": "success"}:
                    raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
            except RuntimeAdapterError as exc:
                if exc.code is not RuntimeAdapterErrorCode.AMBIGUOUS_WRITE:
                    raise _translate_runtime_error(exc) from None
            existing, inventory = self._exact_model_credential(target)
            if existing is None:
                raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
        else:
            body["credential_id"] = existing.credential_id
            try:
                result = _mapping(
                    self._request(
                        "PUT",
                        f"/console/api/workspaces/current/model-providers/{quote(target.provider, safe='')}/models/credentials",
                        body,
                    )
                )
                if result != {"result": "success"}:
                    raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
            except RuntimeAdapterError as exc:
                raise _translate_runtime_error(exc) from None
            reconciled, inventory = self._exact_model_credential(target)
            if reconciled is None or reconciled.credential_id != existing.credential_id:
                raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
            existing = reconciled

        if inventory.current_credential_id != existing.credential_id:
            switch_body = {
                "model": target.model,
                "model_type": target.model_type,
                "credential_id": existing.credential_id,
            }
            try:
                result = _mapping(
                    self._request(
                        "POST",
                        f"/console/api/workspaces/current/model-providers/{quote(target.provider, safe='')}/models/credentials/switch",
                        switch_body,
                    )
                )
                if result != {"result": "success"}:
                    raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
            except RuntimeAdapterError as exc:
                if exc.code is not RuntimeAdapterErrorCode.AMBIGUOUS_WRITE:
                    raise _translate_runtime_error(exc) from None
                inventory = self._model_credential_inventory(target)
                if inventory.current_credential_id != existing.credential_id:
                    raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE) from None

        try:
            result = _mapping(
                self._request(
                    "POST",
                    "/console/api/workspaces/current/default-model",
                    {
                        "model_settings": [
                            {
                                "model_type": target.model_type,
                                "model": target.model,
                                "provider": target.provider,
                            }
                        ]
                    },
                )
            )
            if result != {"result": "success"}:
                raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
        except RuntimeAdapterError as exc:
            if exc.code is not RuntimeAdapterErrorCode.AMBIGUOUS_WRITE:
                raise _translate_runtime_error(exc) from None

        configured = self.configured_model()
        if configured.provider != target.provider or configured.model != target.model:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
        self._validate_model_credentials_payload(target, payload)
        return existing

    @staticmethod
    def _validate_dsl_template(dsl_template: str) -> str:
        if not isinstance(dsl_template, str):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        try:
            size = len(dsl_template.encode("utf-8"))
        except UnicodeEncodeError:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION) from None
        required = (
            "kind: app",
            "mode: workflow",
            "type: start",
            "type: llm",
            "type: end",
            "structured_output:",
            "answer_text",
            "used_evidence_ids",
            "insufficient_evidence",
            "reviewed_evidence_ids",
            "conflicting_evidence_ids",
            "limited_evidence_ids",
        )
        if (
            size <= 0
            or size > _MAX_DSL_BYTES
            or dsl_template.count(_PROVIDER_MARKER) != 1
            or dsl_template.count(_MODEL_MARKER) != 1
            or any(value not in dsl_template for value in required)
        ):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        return dsl_template

    def render_for_configured_model(
        self, dsl_template: str, *,
        provider_configuration: ModelProviderConfigurationInput | None = None,
    ) -> DifyRenderedAnswerDsl:
        template = self._validate_dsl_template(dsl_template)
        model = self.configured_model()
        if provider_configuration is not None:
            if model.provider != PROVIDER_ID or model.model != provider_configuration.model_name:
                raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED)
            if provider_configuration.runtime_profile == "MIMO_OFFICIAL_THINKING_DISABLED":
                self.validate_model_provider_plugin_identity(
                    provider=PROVIDER_ID, version=PLUGIN_VERSION,
                    plugin_unique_identifier=PLUGIN_UNIQUE_IDENTIFIER,
                )
                marker = "          completion_params:\n            temperature: 0\n"
                if template.count(marker) != 1 or "enable_thinking:" in template:
                    raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
                template = template.replace(marker, marker + "            enable_thinking: false\n")
        if any(character in model.provider + model.model for character in "\r\n\0"):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
        content = template.replace(
            _PROVIDER_MARKER,
            json.dumps(model.provider, ensure_ascii=False),
        ).replace(
            _MODEL_MARKER,
            json.dumps(model.model, ensure_ascii=False),
        )
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return DifyRenderedAnswerDsl(content=content, semantic_digest=digest, model=model)

    def _find_apps(self, *, name: str, description: str) -> list[Mapping[str, object]]:
        try:
            payload = _mapping(
                self._request(
                    "GET",
                    "/console/api/apps",
                    query={"page": 1, "limit": 100, "name": name, "mode": "workflow"},
                )
            )
        except RuntimeAdapterError as exc:
            raise _translate_runtime_error(exc) from None
        if payload.get("has_more") is True:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
        exact_name = [
            item
            for item in _items(payload.get("data"))
            if item.get("name") == name
        ]
        if any(
            item.get("description") != description or item.get("mode") != "workflow"
            for item in exact_name
        ):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
        return exact_name

    def _ensure_app(self, rendered: DifyRenderedAnswerDsl, generation_id: str) -> str:
        name = self.logical_name(rendered.semantic_digest, generation_id)
        description = self.managed_description(rendered.semantic_digest, generation_id)
        matches = self._find_apps(name=name, description=description)
        if matches:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
        try:
            result = _mapping(
                self._request(
                    "POST",
                    "/console/api/apps/imports",
                    {
                        "mode": "yaml-content",
                        "yaml_content": rendered.content,
                        "name": name,
                        "description": description,
                    },
                )
            )
        except RuntimeAdapterError as exc:
            if exc.code is not RuntimeAdapterErrorCode.AMBIGUOUS_WRITE:
                raise _translate_runtime_error(exc) from None
            matches = self._find_apps(name=name, description=description)
            if len(matches) != 1:
                raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE) from None
            return _uuid(matches[0].get("id"))
        if (
            result.get("status") not in {"completed", "completed-with-warnings"}
            or result.get("app_mode") != "workflow"
        ):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.REJECTED)
        return _uuid(result.get("app_id"))

    def _published_workflow_id(self, app_id: str) -> str | None:
        try:
            result = self._request("GET", f"/console/api/apps/{app_id}/workflows/publish")
        except RuntimeAdapterError as exc:
            raise _translate_runtime_error(exc) from None
        if result is None:
            return None
        payload = _mapping(result)
        if "app_id" in payload and _uuid(payload.get("app_id")) != app_id:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
        return _uuid(payload.get("id"))

    def _ensure_published_workflow(self, app_id: str, semantic_digest: str) -> str:
        existing = self._published_workflow_id(app_id)
        if existing is not None:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
        try:
            result = _mapping(
                self._request(
                    "POST",
                    f"/console/api/apps/{app_id}/workflows/publish",
                    {
                        "marked_name": semantic_digest[:12],
                        "marked_comment": "AI Box managed answer runtime",
                    },
                )
            )
            if result.get("result") != "success":
                raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
        except RuntimeAdapterError as exc:
            if exc.code is not RuntimeAdapterErrorCode.AMBIGUOUS_WRITE:
                raise _translate_runtime_error(exc) from None
        published = self._published_workflow_id(app_id)
        if published is None:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
        return published

    def _app_keys(self, app_id: str) -> list[tuple[str, SecretStr]]:
        try:
            payload = _mapping(self._request("GET", f"/console/api/apps/{app_id}/api-keys"))
        except RuntimeAdapterError as exc:
            raise _translate_runtime_error(exc) from None
        keys: list[tuple[str, SecretStr]] = []
        for item in _items(payload.get("data")):
            if item.get("type") != "app":
                raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
            keys.append((_uuid(item.get("id")), _secret(item.get("token"))))
        return keys

    def _ensure_app_key(self, app_id: str) -> tuple[str, SecretStr]:
        keys = self._app_keys(app_id)
        if keys:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
        try:
            created = _mapping(self._request("POST", f"/console/api/apps/{app_id}/api-keys"))
            if created.get("type") != "app":
                raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.INVALID_RESPONSE)
            _uuid(created.get("id"))
            _secret(created.get("token"))
        except RuntimeAdapterError as exc:
            if exc.code is not RuntimeAdapterErrorCode.AMBIGUOUS_WRITE:
                raise _translate_runtime_error(exc) from None
        reconciled = self._app_keys(app_id)
        if len(reconciled) != 1:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
        return reconciled[0]

    def find_app_key_by_token(self, app_id: str, expected_token: SecretStr) -> str:
        normalized_app_id = _uuid(app_id)
        if not isinstance(expected_token, SecretStr):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        expected = expected_token.get_secret_value()
        matches = [
            key_id
            for key_id, token in self._app_keys(normalized_app_id)
            if hmac.compare_digest(token.get_secret_value(), expected)
        ]
        if not matches:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.NOT_FOUND)
        if len(matches) > 1:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
        return matches[0]

    def revoke_exact_app_key(
        self,
        app_id: str,
        key_id: str,
        expected_token: SecretStr,
    ) -> None:
        normalized_app_id = _uuid(app_id)
        normalized_key_id = _uuid(key_id)
        if self.find_app_key_by_token(normalized_app_id, expected_token) != normalized_key_id:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
        try:
            self._request(
                "DELETE",
                f"/console/api/apps/{normalized_app_id}/api-keys/{normalized_key_id}",
            )
        except RuntimeAdapterError as exc:
            if exc.code is not RuntimeAdapterErrorCode.AMBIGUOUS_WRITE:
                raise _translate_runtime_error(exc) from None
        remaining = self._app_keys(normalized_app_id)
        expected = expected_token.get_secret_value()
        if any(
            item_key_id == normalized_key_id
            or hmac.compare_digest(item_token.get_secret_value(), expected)
            for item_key_id, item_token in remaining
        ):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)

    def provision_rendered(
        self,
        rendered: DifyRenderedAnswerDsl,
        *,
        generation_id: str,
    ) -> DifyProvisionedAnswerRuntime:
        if not isinstance(rendered, DifyRenderedAnswerDsl):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        normalized_generation = _generation_id(generation_id)
        if hashlib.sha256(rendered.content.encode("utf-8")).hexdigest() != rendered.semantic_digest:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        app_id = self._ensure_app(rendered, normalized_generation)
        workflow_id = self._ensure_published_workflow(app_id, rendered.semantic_digest)
        key_id, token = self._ensure_app_key(app_id)
        return DifyProvisionedAnswerRuntime(
            runtime_app_id=app_id,
            runtime_workflow_id=workflow_id,
            runtime_app_key_id=key_id,
            api_token=token,
            logical_name=self.logical_name(rendered.semantic_digest, normalized_generation),
            semantic_digest=rendered.semantic_digest,
        )

    def reconcile_rendered(
        self,
        rendered: DifyRenderedAnswerDsl,
        *,
        generation_id: str,
        expected_token: SecretStr | None = None,
    ) -> DifyProvisionedAnswerRuntime:
        """Resume one Product-authorized generation without blind remote writes.

        Unlike ``provision_rendered``, this method may adopt only the single
        deterministic App, published workflow and App key belonging to the
        supplied Product generation.  Callers must establish that Product
        authorization before invoking this exact-version recovery primitive.
        """
        if not isinstance(rendered, DifyRenderedAnswerDsl):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        normalized_generation = _generation_id(generation_id)
        if hashlib.sha256(rendered.content.encode("utf-8")).hexdigest() != rendered.semantic_digest:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        if expected_token is not None and not isinstance(expected_token, SecretStr):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)

        name = self.logical_name(rendered.semantic_digest, normalized_generation)
        description = self.managed_description(rendered.semantic_digest, normalized_generation)
        apps = self._find_apps(name=name, description=description)
        if len(apps) > 1:
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
        app_id = _uuid(apps[0].get("id")) if apps else self._ensure_app(
            rendered,
            normalized_generation,
        )

        workflow_id = self._published_workflow_id(app_id)
        if workflow_id is None:
            workflow_id = self._ensure_published_workflow(app_id, rendered.semantic_digest)

        keys = self._app_keys(app_id)
        if expected_token is None:
            if len(keys) > 1:
                raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
            key_id, token = keys[0] if keys else self._ensure_app_key(app_id)
        else:
            expected = expected_token.get_secret_value()
            matches = [
                (key_id, token)
                for key_id, token in keys
                if hmac.compare_digest(token.get_secret_value(), expected)
            ]
            if len(keys) != 1 or len(matches) != 1:
                raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE)
            key_id, _remote_token = matches[0]
            token = SecretStr(expected)

        return DifyProvisionedAnswerRuntime(
            runtime_app_id=app_id,
            runtime_workflow_id=workflow_id,
            runtime_app_key_id=key_id,
            api_token=token,
            logical_name=name,
            semantic_digest=rendered.semantic_digest,
        )

    def provision(self, dsl_template: str, *, generation_id: str) -> DifyProvisionedAnswerRuntime:
        normalized_generation = _generation_id(generation_id)
        rendered = self.render_for_configured_model(dsl_template)
        return self.provision_rendered(rendered, generation_id=normalized_generation)


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> None:
        return None


class _UrllibConsoleJsonTransport:
    def __init__(
        self,
        *,
        base_url: str,
        timeout_seconds: float,
        opener: OpenerDirector | None = None,
        cookies: CookieJar | None = None,
    ) -> None:
        try:
            parsed = urlsplit(base_url.strip())
            port = parsed.port
        except (AttributeError, ValueError):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION) from None
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise _bootstrap_error(DifyAnswerRuntimeBootstrapErrorCode.CONFIGURATION)
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        self._origin = urlunsplit((parsed.scheme, host if port is None else f"{host}:{port}", "", "", ""))
        self._timeout = float(timeout_seconds)
        self._cookies = cookies if cookies is not None else CookieJar()
        self._opener = opener or build_opener(
            ProxyHandler({}),
            HTTPCookieProcessor(self._cookies),
            _NoRedirectHandler(),
        )

    def _csrf_token(self) -> str | None:
        matches = [cookie.value for cookie in self._cookies if cookie.name == "csrf_token" and cookie.value]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _path(path: str) -> str:
        parsed = urlsplit(path)
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or path.startswith("//")
            or parsed.scheme
            or parsed.netloc
            or parsed.query
            or parsed.fragment
            or any(part == ".." for part in parsed.path.split("/"))
        ):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)
        return parsed.path

    @staticmethod
    def _is_ambiguous_write(method: str, path: str) -> bool:
        provider_credential_mutation = (
            (method == "POST" and path.endswith("/models/credentials"))
            or (method == "PUT" and path.endswith("/models/credentials"))
            or (method == "POST" and path.endswith("/models/credentials/switch"))
            or (method == "POST" and path == "/console/api/workspaces/current/default-model")
        )
        return (
            method == "POST"
            and (
                path == "/console/api/apps/imports"
                or path.endswith("/workflows/publish")
                or path.endswith("/api-keys")
            )
        ) or (
            method == "DELETE"
            and "/api-keys/" in path
        ) or provider_credential_mutation

    def login(self, email: str, password: SecretStr) -> None:
        if not isinstance(email, str) or not email.strip() or len(email.strip()) > 320:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)
        if not isinstance(password, SecretStr):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)
        value = password.get_secret_value()
        if not value or len(value) > 1024:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)
        result = self.request(
            "POST",
            "/console/api/login",
            {
                "email": email.strip(),
                "password": base64.b64encode(value.encode("utf-8")).decode("ascii"),
                "remember_me": False,
            },
        )
        if not isinstance(result, Mapping) or result.get("result") != "success" or self._csrf_token() is None:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)

    def request(
        self,
        method: str,
        path: str,
        json_body: Mapping[str, object] | None = None,
        query: Mapping[str, str | int] | None = None,
    ) -> object:
        normalized_method = method.strip().upper()
        normalized_path = self._path(path)
        if normalized_method not in {"GET", "POST", "PUT", "DELETE"}:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)
        if query is not None:
            if normalized_method != "GET" or not all(
                isinstance(key, str) and isinstance(value, (str, int)) and not isinstance(value, bool)
                for key, value in query.items()
            ):
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)
            encoded_query = urlencode(query)
        else:
            encoded_query = ""
        data = None
        headers = {"Accept": "application/json"}
        if json_body is not None:
            try:
                data = json.dumps(
                    json_body,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
            except (TypeError, ValueError):
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION) from None
            headers["Content-Type"] = "application/json"
        csrf = self._csrf_token()
        if csrf is not None:
            headers["X-CSRF-Token"] = csrf
        target = f"{self._origin}{normalized_path}"
        if encoded_query:
            target = f"{target}?{encoded_query}"
        request = Request(target, data=data, headers=headers, method=normalized_method)
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                status = int(response.status)
                body = response.read(_MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            if exc.code in {401, 403}:
                code = RuntimeAdapterErrorCode.UNAUTHORIZED
            elif exc.code == 404:
                code = RuntimeAdapterErrorCode.NOT_FOUND
            elif exc.code == 429:
                code = RuntimeAdapterErrorCode.RATE_LIMITED
            elif exc.code >= 500 and self._is_ambiguous_write(normalized_method, normalized_path):
                code = RuntimeAdapterErrorCode.AMBIGUOUS_WRITE
            elif exc.code >= 500:
                code = RuntimeAdapterErrorCode.UNAVAILABLE
            else:
                code = RuntimeAdapterErrorCode.REJECTED
            raise RuntimeAdapterError(code) from None
        except (TimeoutError, socket.timeout, URLError, OSError):
            code = (
                RuntimeAdapterErrorCode.AMBIGUOUS_WRITE
                if self._is_ambiguous_write(normalized_method, normalized_path)
                else RuntimeAdapterErrorCode.UNAVAILABLE
            )
            raise RuntimeAdapterError(code) from None
        if status < 200 or status >= 300 or len(body) > _MAX_RESPONSE_BYTES:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
        if not body:
            if normalized_method == "DELETE" and status == 204:
                return {}
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
        try:
            decoded = json.loads(body, parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE) from None
        if decoded is not None and not isinstance(decoded, dict):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
        return decoded
