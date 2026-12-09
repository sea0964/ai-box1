from __future__ import annotations

import json

import pytest
from pydantic import SecretStr, ValidationError

from app.model_provider_configuration import (
    ModelProviderConfigurationInput,
    build_provider_envelope,
    parse_provider_envelope,
    project_provider_configuration,
)


def configuration(**overrides: object) -> ModelProviderConfigurationInput:
    values: dict[str, object] = {
        "base_url": "https://model.example.invalid/v1",
        "model_name": "ai-box",
        "context_size": 200_000,
        "max_output_tokens": 4096,
        "api_key": SecretStr("provider-secret-sentinel"),
    }
    values.update(overrides)
    return ModelProviderConfigurationInput.model_validate(values)


def test_legacy_envelope_defaults_to_strict_without_changing_wire_shape() -> None:
    encoded = build_provider_envelope(configuration())
    restored = parse_provider_envelope(encoded)
    assert restored.runtime_profile == "STRICT"
    assert json.loads(encoded)["version"] == 1
    assert "runtime_profile" not in json.loads(encoded)


def test_disabled_profile_round_trips_in_versioned_envelope() -> None:
    config = configuration(
        runtime_profile="MIMO_OFFICIAL_THINKING_DISABLED",
        endpoint_model_name="mimo/mimo-v2.5",
    )
    encoded = build_provider_envelope(config)
    payload = json.loads(encoded)
    assert payload["version"] == 2
    assert payload["runtime_profile"] == "MIMO_OFFICIAL_THINKING_DISABLED"
    restored = parse_provider_envelope(encoded)
    assert restored.runtime_profile == config.runtime_profile
    assert restored.api_key == config.api_key
    assert payload["credentials"]["agent_thought_support"] == "supported"
    assert payload["credentials"]["compatibility_mode"] == "extended"
    assert project_provider_configuration(encoded).runtime_profile == config.runtime_profile


def test_disabled_profile_rejects_equivalent_alias_instead_of_exact_upstream_route() -> None:
    with pytest.raises(ValidationError):
        configuration(runtime_profile="MIMO_OFFICIAL_THINKING_DISABLED", endpoint_model_name="auto/best")


def test_disabled_profile_does_not_infer_route_from_model_alias() -> None:
    with pytest.raises(ValueError):
        configuration(runtime_profile="MIMO_OFFICIAL_THINKING_DISABLED", model_name="mimo/mimo-v2.5", endpoint_model_name=None)


def test_disabled_envelope_rejects_legacy_plugin_identity() -> None:
    payload = json.loads(build_provider_envelope(configuration(
        runtime_profile="MIMO_OFFICIAL_THINKING_DISABLED", endpoint_model_name="mimo/mimo-v2.5",
    )))
    payload["plugin"] = {"version": "0.0.65", "package_digest": "e4af62f371120ba389cf315d997a781f0bbfe31c7f48dd465cbc46f5dc591f38"}
    with pytest.raises(ValueError, match="MODEL_PROVIDER_CREDENTIAL_ENVELOPE_INVALID"):
        parse_provider_envelope(json.dumps(payload))


@pytest.mark.parametrize("mutation", ["unknown_profile", "extra_body", "wrong_mode", "wrong_route", "wrong_digest"])
def test_versioned_profile_rejects_tampered_envelope(mutation: str) -> None:
    payload = json.loads(build_provider_envelope(configuration(
        runtime_profile="MIMO_OFFICIAL_THINKING_DISABLED", endpoint_model_name="mimo/mimo-v2.5",
    )))
    if mutation == "unknown_profile":
        payload["runtime_profile"] = "AUTO"
    elif mutation == "extra_body":
        payload["credentials"]["extra_body"] = {}
    elif mutation == "wrong_mode":
        payload["credentials"]["compatibility_mode"] = "strict"
    elif mutation == "wrong_route":
        payload["credentials"]["endpoint_model_name"] = "auto/best"
    else:
        payload["plugin"]["package_digest"] = "0" * 64
    with pytest.raises(ValueError, match="MODEL_PROVIDER_CREDENTIAL_ENVELOPE_INVALID"):
        parse_provider_envelope(json.dumps(payload))


def test_provider_envelope_round_trip_and_safe_projection_never_return_key() -> None:
    encoded = build_provider_envelope(configuration())

    restored = parse_provider_envelope(encoded)
    projection = project_provider_configuration(encoded)

    assert restored.model_name == "ai-box"
    assert restored.api_key.get_secret_value() == "provider-secret-sentinel"
    assert projection.model_dump() == {
        "provider": "OPENAI_COMPATIBLE",
        "configured": True,
        "base_url": "https://model.example.invalid/v1",
        "model_name": "ai-box",
        "endpoint_model_name": "ai-box",
        "context_size": 200_000,
        "max_output_tokens": 4096,
        "api_key_configured": True,
        "runtime_profile": "STRICT",
    }
    rendered = json.dumps(projection.model_dump(mode="json"))
    assert "provider-secret-sentinel" not in rendered
    assert "secret_id" not in rendered


def test_provider_envelope_keeps_dify_alias_and_upstream_model_route_distinct() -> None:
    encoded = build_provider_envelope(
        configuration(endpoint_model_name="auto/best-chat")
    )

    payload = json.loads(encoded)
    restored = parse_provider_envelope(encoded)
    projection = project_provider_configuration(encoded)

    assert payload["model"] == "ai-box"
    assert payload["credentials"]["display_name"] == "ai-box"
    assert payload["credentials"]["endpoint_model_name"] == "auto/best-chat"
    assert restored.model_name == "ai-box"
    assert restored.endpoint_model_name == "auto/best-chat"
    assert projection.endpoint_model_name == "auto/best-chat"
    assert "provider-secret-sentinel" not in json.dumps(projection.model_dump())


@pytest.mark.parametrize(
    "overrides",
    [
        {"base_url": "http://public.example.invalid/v1"},
        {"base_url": "https://user:pass@example.invalid/v1"},
        {"base_url": "https://example.invalid/v1?token=x"},
        {"model_name": " "},
        {"context_size": 0},
        {"context_size": 2_000_001},
        {"max_output_tokens": 200_001},
        {"api_key": SecretStr("")},
    ],
)
def test_invalid_provider_configuration_fails_closed(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        configuration(**overrides)


def test_provider_envelope_rejects_unknown_or_wrong_runtime_contract() -> None:
    encoded = build_provider_envelope(configuration())
    payload = json.loads(encoded)
    payload["runtime_version"] = "future"

    with pytest.raises(ValueError, match="MODEL_PROVIDER_CREDENTIAL_ENVELOPE_INVALID"):
        parse_provider_envelope(json.dumps(payload))


def test_provider_envelope_rejects_explicit_null_upstream_route() -> None:
    payload = json.loads(build_provider_envelope(configuration()))
    payload["credentials"]["endpoint_model_name"] = None

    with pytest.raises(ValueError, match="MODEL_PROVIDER_CREDENTIAL_ENVELOPE_INVALID"):
        parse_provider_envelope(json.dumps(payload))


def test_provider_envelope_rejects_null_api_key_without_string_coercion() -> None:
    payload = json.loads(build_provider_envelope(configuration()))
    payload["credentials"]["api_key"] = None

    with pytest.raises(ValueError, match="MODEL_PROVIDER_CREDENTIAL_ENVELOPE_INVALID"):
        parse_provider_envelope(json.dumps(payload))


def test_provider_envelope_accepts_explicit_previous_plugin_pin_for_upgrade() -> None:
    encoded = build_provider_envelope(configuration())
    payload = json.loads(encoded)
    payload["plugin"] = {
        "version": "0.0.65",
        "package_digest": "e4af62f371120ba389cf315d997a781f0bbfe31c7f48dd465cbc46f5dc591f38",
    }

    restored = parse_provider_envelope(json.dumps(payload))

    assert restored.model_name == "ai-box"
    assert restored.api_key.get_secret_value() == "provider-secret-sentinel"


@pytest.mark.parametrize(
    "plugin",
    [
        {"version": "0.0.65", "package_digest": "wrong-digest"},
        {"version": "0.0.64", "package_digest": "ed082da9060cdaf69127de0f39e7ba5d255d74276feed9c88b2ba5226515728c"},
        {
            "version": "0.0.65",
            "package_digest": "e4af62f371120ba389cf315d997a781f0bbfe31c7f48dd465cbc46f5dc591f38",
            "extra": "not-allowed",
        },
    ],
)
def test_provider_envelope_rejects_unapproved_plugin_pin(plugin: dict[str, str]) -> None:
    encoded = build_provider_envelope(configuration())
    payload = json.loads(encoded)
    payload["plugin"] = plugin

    with pytest.raises(ValueError, match="MODEL_PROVIDER_CREDENTIAL_ENVELOPE_INVALID"):
        parse_provider_envelope(json.dumps(payload))
