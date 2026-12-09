from __future__ import annotations

import json
import re
from typing import Literal, Mapping
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator


RUNTIME_TYPE = "DIFY"
RUNTIME_VERSION = "1.17.0"
PROVIDER_ID = "langgenius/openai_api_compatible/openai_api_compatible"
PROVIDER_LABEL = "OPENAI_COMPATIBLE"
MODEL_TYPE = "llm"
PLUGIN_VERSION = "0.0.66"
PLUGIN_PACKAGE_DIGEST = "51801b51069b2578c3fcf6d38edc45c45efd8b7ef4fdb25f096bd84d4f95a53d"
PLUGIN_UNIQUE_IDENTIFIER = (
    f"langgenius/openai_api_compatible:{PLUGIN_VERSION}@{PLUGIN_PACKAGE_DIGEST}"
)
_READABLE_PLUGIN_IDENTITIES = frozenset(
    {
        (PLUGIN_VERSION, PLUGIN_PACKAGE_DIGEST),
        (
            "0.0.65",
            "e4af62f371120ba389cf315d997a781f0bbfe31c7f48dd465cbc46f5dc591f38",
        ),
    }
)
ACTIVE_SECRET_TYPE = "DIFY_MODEL_PROVIDER_CREDENTIAL"
CANDIDATE_SECRET_TYPE = "DIFY_MODEL_PROVIDER_CREDENTIAL_CANDIDATE"
MAX_ENVELOPE_BYTES = 16_384
RuntimeProfile = Literal["STRICT", "MIMO_OFFICIAL_THINKING_DISABLED"]
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")


def _invalid() -> ValueError:
    return ValueError("MODEL_PROVIDER_CREDENTIAL_ENVELOPE_INVALID")


class ModelProviderConfigurationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    base_url: str = Field(min_length=1, max_length=2048)
    model_name: str = Field(min_length=1, max_length=128)
    endpoint_model_name: str | None = Field(default=None, min_length=1, max_length=128)
    context_size: int = Field(ge=1, le=2_000_000)
    max_output_tokens: int = Field(ge=1, le=2_000_000)
    api_key: SecretStr
    runtime_profile: RuntimeProfile = "STRICT"

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("base_url must be canonical")
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("base_url is invalid") from exc
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or port is not None and not 1 <= port <= 65535
        ):
            raise ValueError("base_url must be a credential-free HTTPS URL")
        return value.rstrip("/")

    @field_validator("model_name", "endpoint_model_name")
    @classmethod
    def validate_model_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if _MODEL_NAME.fullmatch(value) is None:
            raise ValueError("model_name is invalid")
        return value

    @field_validator("api_key")
    @classmethod
    def validate_api_key(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if (
            not raw
            or len(raw) > 4096
            or any(ord(character) < 32 or ord(character) == 127 for character in raw)
        ):
            raise ValueError("api_key is invalid")
        return SecretStr(raw)

    @model_validator(mode="after")
    def validate_token_bounds(self) -> "ModelProviderConfigurationInput":
        if self.max_output_tokens > self.context_size:
            raise ValueError("max_output_tokens must not exceed context_size")
        if self.runtime_profile != "STRICT" and self.endpoint_model_name != "mimo/mimo-v2.5":
            raise ValueError("runtime_profile requires exact endpoint_model_name")
        return self


class ModelProviderSafeProjection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = PROVIDER_LABEL
    configured: bool = True
    base_url: str
    model_name: str
    endpoint_model_name: str
    context_size: int
    max_output_tokens: int
    api_key_configured: bool = True
    runtime_profile: RuntimeProfile = "STRICT"


def _envelope(configuration: ModelProviderConfigurationInput) -> dict[str, object]:
    upstream_model_name = configuration.endpoint_model_name or configuration.model_name
    envelope = {
        "version": 1,
        "provider": PROVIDER_ID,
        "plugin": {
            "version": PLUGIN_VERSION,
            "package_digest": PLUGIN_PACKAGE_DIGEST,
        },
        "model": configuration.model_name,
        "model_type": MODEL_TYPE,
        "credentials": {
            "display_name": configuration.model_name,
            "api_key": configuration.api_key.get_secret_value(),
            "endpoint_url": configuration.base_url,
            "endpoint_model_name": upstream_model_name,
            "mode": "chat",
            "context_size": str(configuration.context_size),
            "max_tokens_to_sample": str(configuration.max_output_tokens),
            "structured_output_support": "supported",
        },
    }
    if configuration.runtime_profile != "STRICT":
        envelope["version"] = 2
        envelope["runtime_profile"] = configuration.runtime_profile
        envelope["credentials"].update({
            "agent_thought_support": "supported",
            "compatibility_mode": "extended",
        })
    return envelope


def build_provider_envelope(configuration: ModelProviderConfigurationInput) -> str:
    try:
        encoded = json.dumps(
            _envelope(configuration),
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise _invalid() from exc
    if not encoded or len(encoded.encode("utf-8")) > MAX_ENVELOPE_BYTES:
        raise _invalid()
    return encoded


def parse_provider_envelope(encoded: str) -> ModelProviderConfigurationInput:
    try:
        if not isinstance(encoded, str) or not 0 < len(encoded.encode("utf-8")) <= MAX_ENVELOPE_BYTES:
            raise _invalid()
        envelope = json.loads(encoded)
        if not isinstance(envelope, Mapping):
            raise _invalid()
        version = envelope.get("version")
        if type(version) is not int or version not in (1, 2):
            raise _invalid()
        profile = envelope.get("runtime_profile", "STRICT")
        if version == 2 and profile != "MIMO_OFFICIAL_THINKING_DISABLED":
            raise _invalid()
        if set(envelope) != {
            "version",
            "provider",
            "plugin",
            "model",
            "model_type",
            "credentials",
        } | ({"runtime_profile"} if version == 2 else set()):
            raise _invalid()
        plugin = envelope.get("plugin")
        if (
            envelope.get("provider") != PROVIDER_ID
            or envelope.get("model_type") != MODEL_TYPE
            or not isinstance(plugin, Mapping)
            or set(plugin) != {"version", "package_digest"}
            or (plugin.get("version"), plugin.get("package_digest"))
            not in _READABLE_PLUGIN_IDENTITIES
        ):
            raise _invalid()
        if version == 2 and (plugin.get("version"), plugin.get("package_digest")) != (PLUGIN_VERSION, PLUGIN_PACKAGE_DIGEST):
            raise _invalid()
        credentials = envelope.get("credentials")
        if not isinstance(credentials, Mapping) or set(credentials) != {
            "display_name",
            "api_key",
            "endpoint_url",
            "endpoint_model_name",
            "mode",
            "context_size",
            "max_tokens_to_sample",
            "structured_output_support",
        } | ({"agent_thought_support", "compatibility_mode"} if version == 2 else set()):
            raise _invalid()
        if version == 2 and (
            credentials.get("agent_thought_support") != "supported"
            or credentials.get("compatibility_mode") != "extended"
            or credentials.get("endpoint_model_name") != "mimo/mimo-v2.5"
        ):
            raise _invalid()
        model_name = envelope.get("model")
        if (
            credentials.get("display_name") != model_name
            or not isinstance(credentials.get("endpoint_model_name"), str)
            or not isinstance(credentials.get("api_key"), str)
            or credentials.get("mode") != "chat"
            or credentials.get("structured_output_support") != "supported"
        ):
            raise _invalid()
        return ModelProviderConfigurationInput(
            base_url=credentials.get("endpoint_url"),
            model_name=model_name,
            endpoint_model_name=credentials.get("endpoint_model_name"),
            context_size=int(credentials.get("context_size", "")),
            max_output_tokens=int(credentials.get("max_tokens_to_sample", "")),
            api_key=SecretStr(credentials["api_key"]),
            runtime_profile=profile,
        )
    except (TypeError, ValueError, json.JSONDecodeError, UnicodeEncodeError) as exc:
        if isinstance(exc, ValueError) and str(exc) == "MODEL_PROVIDER_CREDENTIAL_ENVELOPE_INVALID":
            raise
        raise _invalid() from exc


def project_provider_configuration(encoded: str) -> ModelProviderSafeProjection:
    configuration = parse_provider_envelope(encoded)
    return ModelProviderSafeProjection(
        base_url=configuration.base_url,
        model_name=configuration.model_name,
        endpoint_model_name=configuration.endpoint_model_name or configuration.model_name,
        context_size=configuration.context_size,
        max_output_tokens=configuration.max_output_tokens,
        runtime_profile=configuration.runtime_profile,
    )


def dify_credentials(configuration: ModelProviderConfigurationInput) -> dict[str, str]:
    return dict(_envelope(configuration)["credentials"])  # type: ignore[arg-type]
