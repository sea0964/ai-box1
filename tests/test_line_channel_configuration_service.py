from types import SimpleNamespace

import pytest

from app import line_messaging_adapter as module
from app.line_messaging_adapter import (
    LineBotInfoErrorCode,
    LineBotInfoValidationError,
    validate_line_channel_access_token,
)
from app.line_channel_configuration_service import LineChannelConfigurationService


DESTINATION = "U" + "a" * 32
TOKEN = "line-access-token-sentinel"


def test_bot_info_validation_uses_pinned_sdk_read_only_primitive(monkeypatch):
    observed = {}

    class Client:
        def __init__(self, configuration):
            observed["configuration"] = configuration

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    class Api:
        def __init__(self, client):
            observed["client"] = client

        def get_bot_info(self, **kwargs):
            observed["called"] = True
            observed["request_timeout"] = kwargs.get("_request_timeout")
            return SimpleNamespace(user_id=DESTINATION)

    monkeypatch.setattr(module, "Configuration", lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr(module, "ApiClient", Client)
    monkeypatch.setattr(module, "MessagingApi", Api)

    assert validate_line_channel_access_token(TOKEN) == DESTINATION
    assert observed["configuration"].access_token == TOKEN
    assert observed["called"] is True
    assert observed["request_timeout"] == (3.0, 5.0)


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (SimpleNamespace(status=401), LineBotInfoErrorCode.UNAUTHORIZED),
        (SimpleNamespace(status=503), LineBotInfoErrorCode.UNAVAILABLE),
        (None, LineBotInfoErrorCode.INVALID_RESPONSE),
    ],
)
def test_bot_info_validation_fails_closed_without_token_leakage(
    monkeypatch, failure, expected
):
    class Client:
        def __init__(self, _configuration):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    class Api:
        def __init__(self, _client):
            pass

        def get_bot_info(self, **_kwargs):
            if failure is None:
                return SimpleNamespace(user_id="not-a-canonical-destination")
            exc = RuntimeError(TOKEN)
            exc.status = failure.status
            raise exc

    monkeypatch.setattr(module, "ApiClient", Client)
    monkeypatch.setattr(module, "MessagingApi", Api)

    with pytest.raises(LineBotInfoValidationError) as exc_info:
        validate_line_channel_access_token(TOKEN)

    assert exc_info.value.code is expected
    assert TOKEN not in str(exc_info.value)
    assert TOKEN not in repr(exc_info.value)


@pytest.mark.parametrize(
    ("provider_code", "service_code"),
    [
        (LineBotInfoErrorCode.UNAUTHORIZED, "LINE_CHANNEL_AUTHORIZATION_INVALID"),
        (LineBotInfoErrorCode.UNAVAILABLE, "LINE_CHANNEL_PROVIDER_UNAVAILABLE"),
        (LineBotInfoErrorCode.INVALID_RESPONSE, "LINE_CHANNEL_PROVIDER_RESPONSE_INVALID"),
    ],
)
def test_service_maps_all_typed_provider_failures(provider_code, service_code):
    assert LineChannelConfigurationService._map_validation_error(
        LineBotInfoValidationError(provider_code)
    ) == service_code


@pytest.mark.parametrize("origin", ["https://customer.example.com", "https://customer.example.com:8443"])
def test_webhook_response_uses_validated_deployment_origin(monkeypatch, origin):
    import uuid

    from app import line_channel_configuration_service as service_module
    from app.config import Settings

    settings = Settings(
        _env_file=None,
        postgres_password="test-only",
        bootstrap_token="test-only",
        deployment_environment="DEVELOPMENT",
        ai_box_public_origin=origin,
        ai_box_keycloak_public_origin="https://login.customer.example.com",
        keycloak_issuer="https://login.customer.example.com/realms/aibox",
        ai_box_line_handoff_enabled="false",
        ai_box_line_handoff_key_policy_json='{"v1":null}',
        ai_box_line_handoff_recovery_not_before="0",
        ai_box_line_handoff_config_generation="1",
    )
    monkeypatch.setattr(service_module, "get_settings", lambda: settings, raising=False)
    binding_id = uuid.uuid4()
    binding = SimpleNamespace(
        binding_id=binding_id,
        status="PROVISIONING",
        line_channel_id="2000000000",
        line_destination=DESTINATION,
        last_validated_at=None,
    )
    service = LineChannelConfigurationService(secret_store=object())

    response = service._response(binding, credentials_configured=True)

    assert response.webhook_url == (
        f"{origin}/api/v1/integrations/line/{binding_id}/webhook"
    )
    assert response.binding_id == binding_id
