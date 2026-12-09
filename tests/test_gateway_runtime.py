import json
import os
import asyncio
import inspect
import re
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")

from app import auth as auth_module
from app import main as main_module
from app.line_account_link_api import LineAccountLinkASGIMiddleware


def test_required_gateway_routes_are_registered() -> None:
    routes = {
        (route.path, method)
        for route in main_module.app.routes
        for method in getattr(route, "methods", set())
    }
    assert {
        ("/api/v1/health", "GET"),
        ("/api/v1/runtime/health", "GET"),
        ("/api/v1/version", "GET"),
        ("/api/v1/me", "GET"),
        ("/api/v1/identity/line-link", "GET"),
        ("/api/v1/identity/line-link", "DELETE"),
        ("/api/v1/tenant", "GET"),
        ("/api/v1/bootstrap/tenant", "POST"),
        ("/api/v1/chat/query", "POST"),
        ("/api/v1/conversations/{conversation_id}/messages", "GET"),
        ("/api/v1/knowledge-bases/{knowledge_base_id}/documents/uploads", "POST"),
        (
            "/api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}/versions/{document_version_id}",
            "GET",
        ),
    } <= routes


def test_line_identity_link_api_is_current_user_only_and_returns_no_provider_ids() -> None:
    schema = main_module.app.openapi()
    path = schema["paths"]["/api/v1/identity/line-link"]
    response_ref = path["get"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]["$ref"]
    assert response_ref == "#/components/schemas/LineIdentityLinkStatusResponse"
    properties = schema["components"]["schemas"]["LineIdentityLinkStatusResponse"][
        "properties"
    ]
    assert set(properties) == {"linked"}
    assert "requestBody" not in path["get"]
    assert "requestBody" not in path["delete"]
    assert "204" in path["delete"]["responses"]


def test_line_account_link_raw_asgi_middleware_is_registered() -> None:
    assert any(
        middleware.cls is LineAccountLinkASGIMiddleware
        for middleware in main_module.app.user_middleware
    )


def test_line_account_link_openapi_contract_has_exact_operation_ids_and_safe_schemas() -> None:
    expected = {
        ("/api/v1/capabilities/line-account-link", "get"): (
            "get_line_account_link_handoff_capability",
            "LineAccountLinkCapabilityResponse",
        ),
        ("/api/v1/integrations/line/account-links/handoff", "post"): (
            "bootstrap_line_account_link_handoff",
            "LineAccountLinkBootstrapResponse",
        ),
        ("/api/v1/integrations/line/account-links/handoff", "get"): (
            "inspect_line_account_link_handoff",
            "LineAccountLinkInspectResponse",
        ),
        ("/api/v1/integrations/line/account-links/handoff", "delete"): (
            "cancel_line_account_link_handoff",
            None,
        ),
        ("/api/v1/integrations/line/account-links/confirm", "post"): (
            "confirm_line_account_link_handoff",
            None,
        ),
        ("/api/v1/integrations/line/account-links/redirect", "post"): (
            "redirect_line_account_link_handoff",
            None,
        ),
    }
    schema = main_module.app.openapi()
    for (path, method), (operation_id, response_schema) in expected.items():
        operation = schema["paths"][path][method]
        assert operation["operationId"] == operation_id
        if response_schema is not None:
            success = operation["responses"]["200"]
            reference = success["content"]["application/json"]["schema"]["$ref"]
            assert reference == f"#/components/schemas/{response_schema}"

    bootstrap_body = schema["paths"][
        "/api/v1/integrations/line/account-links/handoff"
    ]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert bootstrap_body == {
        "title": "LineAccountLinkBootstrapRequest",
        "type": "object",
        "additionalProperties": False,
        "required": ["handoff"],
        "properties": {
            "handoff": {
                "type": "string",
                "minLength": 1,
                "maxLength": 2048,
                "pattern": r"^lalh[12]\.[A-Za-z0-9_-]{1,32}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?![\s\S])",
            }
        },
    }
    bootstrap_pattern = re.compile(
        r"^lalh[12]\.[A-Za-z0-9_-]{1,32}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?![\s\S])",
        re.ASCII,
    )
    for accepted in (
        "lalh1.v1.iv.ciphertext",
        "lalh2.v1.iv.ciphertext",
    ):
        assert bootstrap_pattern.fullmatch(accepted)
    for rejected in (
        "lalh0.v1.iv.ciphertext",
        "lalh3.v1.iv.ciphertext",
        "lalh01.v1.iv.ciphertext",
        "lalh10.v1.iv.ciphertext",
        "LALH2.v1.iv.ciphertext",
        "lalb2.v1.iv.ciphertext",
        "lalr2.v1.iv.ciphertext",
        "lalh2..iv.ciphertext",
        "lalh2.v1..ciphertext",
        "lalh2.v1.iv.",
        "lalh2.v1.iv.ciphertext.extra",
        f"lalh2.{'k' * 33}.iv.ciphertext",
        "lalh2.v1.iv.ciphertext ",
        "lalh2.v1.iv.ciphertext\n",
        "lalh2.v1.iv.ciphertext\r\n",
        "lalh2.v1.iv.ciphértext",
        "lalh2.v1.iv.ciphertext=",
        "lalh2.v1.iv.ciphertext?x=1",
        "lalh2.v1.iv.ciphertext#fragment",
    ):
        assert bootstrap_pattern.fullmatch(rejected) is None

    operations = schema["paths"]
    expected_parameters = {
        ("/api/v1/integrations/line/account-links/handoff", "post"): {
            "Origin",
            "Sec-Fetch-Site",
            "Sec-Fetch-Mode",
            "Sec-Fetch-Dest",
        },
        ("/api/v1/integrations/line/account-links/handoff", "get"): {
            "Authorization",
            "X-AIBox-Link-Flow",
            "Sec-Fetch-Site",
            "Sec-Fetch-Mode",
            "Sec-Fetch-Dest",
            "Cookie",
        },
        ("/api/v1/integrations/line/account-links/handoff", "delete"): {
            "Origin",
            "X-AIBox-Link-Flow",
            "Sec-Fetch-Site",
            "Sec-Fetch-Mode",
            "Sec-Fetch-Dest",
            "Cookie",
        },
        ("/api/v1/integrations/line/account-links/confirm", "post"): {
            "Authorization",
            "Origin",
            "X-AIBox-Link-Flow",
            "X-AIBox-Link-Confirm",
            "Sec-Fetch-Site",
            "Sec-Fetch-Mode",
            "Sec-Fetch-Dest",
            "Cookie",
        },
        ("/api/v1/integrations/line/account-links/redirect", "post"): {
            "Origin",
            "Sec-Fetch-Site",
            "Sec-Fetch-Mode",
            "Sec-Fetch-Dest",
            "Cookie",
        },
    }
    for (path, method), names in expected_parameters.items():
        parameters = operations[path][method]["parameters"]
        assert {parameter["name"] for parameter in parameters} == names
        optional = {
            parameter["name"]
            for parameter in parameters
            if parameter["required"] is False
        }
        if (path, method) in {
            ("/api/v1/integrations/line/account-links/handoff", "delete"),
            ("/api/v1/integrations/line/account-links/redirect", "post"),
        }:
            assert optional == {"Cookie"}
        else:
            assert optional == set()

    flow_parameters = [
        parameter
        for path, method in (
            ("/api/v1/integrations/line/account-links/handoff", "get"),
            ("/api/v1/integrations/line/account-links/handoff", "delete"),
            ("/api/v1/integrations/line/account-links/confirm", "post"),
        )
        for parameter in operations[path][method]["parameters"]
        if parameter["name"] == "X-AIBox-Link-Flow"
    ]
    assert all(
        parameter["schema"] == {
            "type": "string",
            "minLength": 22,
            "maxLength": 22,
            "pattern": r"^[A-Za-z0-9_-]{22}$",
        }
        for parameter in flow_parameters
    )
    confirm_parameter = next(
        parameter
        for parameter in operations[
            "/api/v1/integrations/line/account-links/confirm"
        ]["post"]["parameters"]
        if parameter["name"] == "X-AIBox-Link-Confirm"
    )
    assert confirm_parameter["schema"] == {"type": "string", "enum": ["1"]}

    redirect_body = operations[
        "/api/v1/integrations/line/account-links/redirect"
    ]["post"]["requestBody"]["content"][
        "application/x-www-form-urlencoded"
    ]["schema"]
    assert redirect_body == {
        "title": "LineAccountLinkRedirectRequest",
        "type": "object",
        "additionalProperties": False,
        "required": ["intent", "flow_id"],
        "properties": {
            "intent": {"type": "string", "enum": ["redirect"]},
            "flow_id": {
                "type": "string",
                "minLength": 22,
                "maxLength": 22,
                "pattern": r"^[A-Za-z0-9_-]{22}$",
            },
        },
    }
    redirect_description = operations[
        "/api/v1/integrations/line/account-links/redirect"
    ]["post"]["requestBody"]["description"]
    assert "order-independent" in redirect_description
    assert "exactly once" in redirect_description

    inspect_component = schema["components"]["schemas"][
        "LineAccountLinkInspectResponse"
    ]
    assert inspect_component["oneOf"] == [
        {"$ref": "#/components/schemas/LineAccountLinkInspectV1Response"},
        {"$ref": "#/components/schemas/LineAccountLinkInspectV2Response"},
    ]
    v1_inspect = schema["components"]["schemas"][
        "LineAccountLinkInspectV1Response"
    ]
    assert v1_inspect["additionalProperties"] is False
    assert v1_inspect["required"] == ["status", "expires_at"]
    assert set(v1_inspect["properties"]) == {"status", "expires_at"}
    assert v1_inspect["properties"]["status"]["const"] == "READY"
    v2_inspect = schema["components"]["schemas"][
        "LineAccountLinkInspectV2Response"
    ]
    assert v2_inspect["additionalProperties"] is False
    assert v2_inspect["required"] == [
        "version", "status", "server_time", "deadline_kind", "expires_at",
        "can_confirm", "can_cancel", "can_redirect",
    ]
    assert set(v2_inspect["properties"]) == {
        "version", "status", "server_time", "deadline_kind", "expires_at",
        "can_confirm", "can_cancel", "can_redirect",
    }
    assert set(inspect.signature(main_module.line_account_link_contract_fallback).parameters) == {
        "request"
    }


def test_line_account_link_lifespan_builds_publishes_and_closes_runtime(
    monkeypatch,
) -> None:
    class FakeRuntime:
        handler = object()

        def __init__(self) -> None:
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    runtime = FakeRuntime()
    observed: list[object] = []

    def build(**kwargs):
        observed.append(kwargs["settings"])
        return runtime

    monkeypatch.setattr(
        main_module.LineAccountLinkRuntime,
        "build",
        staticmethod(build),
    )
    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: SimpleNamespace(ai_box_public_origin="https://box.example.test"),
    )
    main_module._line_account_link_runtime = None

    async def scenario() -> None:
        await main_module.start_line_account_link_runtime()
        assert main_module.get_line_account_link_handler() is runtime.handler
        await main_module.stop_line_account_link_runtime()

    asyncio.run(scenario())

    assert len(observed) == 1
    assert runtime.closed is True
    assert main_module._line_account_link_runtime is None


def test_version_endpoint() -> None:
    payload = main_module.version()
    assert payload.app_name == "AI Box Gateway"
    assert payload.version == "0.1.0"
    assert payload.deployment_mode == "CUSTOMER_OWNED_CLOUD_PRIVATE"


def test_bootstrap_token_verification_accepts_only_configured_secret() -> None:
    main_module.verify_bootstrap_token("test-only")

    for provided in [None, "wrong-bootstrap-secret"]:
        with pytest.raises(HTTPException) as exc_info:
            main_module.verify_bootstrap_token(provided)

        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == "Bootstrap authorization failed"
        assert str(provided) not in exc_info.value.detail


def test_bootstrap_request_authenticates_identity_before_token_comparison(
    monkeypatch,
) -> None:
    for bootstrap_token in ["test-only", "wrong-bootstrap-secret"]:
        with pytest.raises(HTTPException) as exc_info:
            main_module.authenticate_bootstrap_identity(None, bootstrap_token)
        assert exc_info.value.status_code == 401

    monkeypatch.setattr(
        auth_module,
        "_decode_keycloak_token",
        lambda token: {
            "sub": "bootstrap-user",
            "iss": "http://localhost:8081/realms/aibox",
        },
    )

    with pytest.raises(HTTPException) as exc_info:
        main_module.authenticate_bootstrap_identity(
            "Bearer valid-user-token", "wrong-bootstrap-secret"
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Bootstrap authorization failed"

    identity = main_module.authenticate_bootstrap_identity(
        "Bearer valid-user-token", "test-only"
    )
    assert identity.subject == "bootstrap-user"


def test_health_endpoint_when_dependencies_are_healthy(monkeypatch) -> None:
    monkeypatch.setattr(main_module, "probe_database", lambda: True)
    monkeypatch.setattr(main_module, "probe_keycloak", lambda: True)

    response = main_module.health()
    assert response.status_code == 200
    assert json.loads(response.body) == {
        "status": "HEALTHY",
        "checks": {
            "database": True,
            "keycloak": True,
        },
    }


def test_health_endpoint_reports_degraded(monkeypatch) -> None:
    monkeypatch.setattr(main_module, "probe_database", lambda: True)
    monkeypatch.setattr(main_module, "probe_keycloak", lambda: False)

    response = main_module.health()
    payload = json.loads(response.body)
    assert response.status_code == 503
    assert payload["status"] == "DEGRADED"
    assert payload["checks"]["keycloak"] is False


def test_dify_probe_targets_api_health_endpoint(monkeypatch) -> None:
    observed: list[str] = []
    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: SimpleNamespace(dify_internal_url="http://dify-api:5001/"),
    )
    monkeypatch.setattr(
        main_module,
        "probe_http",
        lambda url: observed.append(url) or True,
    )

    assert main_module.probe_dify() is True
    assert observed == ["http://dify-api:5001/health"]


def test_runtime_health_is_independent_from_core_readiness(monkeypatch) -> None:
    monkeypatch.setattr(main_module, "probe_dify", lambda: False)
    monkeypatch.setattr(main_module, "probe_model_compliance", lambda: True)

    response = main_module.runtime_health()

    assert response == {
        "status": "DEGRADED",
        "checks": {"dify": False, "model_compliance": True},
    }


def test_runtime_health_reports_healthy(monkeypatch) -> None:
    monkeypatch.setattr(main_module, "probe_dify", lambda: True)
    monkeypatch.setattr(main_module, "probe_model_compliance", lambda: True)

    response = main_module.runtime_health()

    assert response == {
        "status": "HEALTHY",
        "checks": {"dify": True, "model_compliance": True},
    }


def test_runtime_health_degrades_when_model_compliance_is_blocked(monkeypatch) -> None:
    monkeypatch.setattr(main_module, "probe_dify", lambda: True)
    monkeypatch.setattr(main_module, "probe_model_compliance", lambda: False)

    assert main_module.runtime_health() == {
        "status": "DEGRADED",
        "checks": {"dify": True, "model_compliance": False},
    }


def test_missing_bearer_token_is_rejected() -> None:
    with pytest.raises(HTTPException) as exc_info:
        auth_module.authenticate_external_identity(None)

    assert exc_info.value.status_code == 401


def test_malformed_authorization_header_is_rejected() -> None:
    with pytest.raises(HTTPException) as exc_info:
        auth_module.authenticate_external_identity("Basic abc123")

    assert exc_info.value.status_code == 401


def test_verified_keycloak_claims_become_external_identity(monkeypatch) -> None:
    monkeypatch.setattr(
        auth_module,
        "_decode_keycloak_token",
        lambda token: {
            "sub": "keycloak-user-123",
            "iss": "http://localhost:8081/realms/aibox",
            "preferred_username": "demo.user",
            "email": "demo@example.invalid",
        },
    )

    identity = auth_module.authenticate_external_identity("Bearer test-token")

    assert identity.provider == "KEYCLOAK"
    assert identity.subject == "keycloak-user-123"
    assert identity.username == "demo.user"
    assert identity.assurance == "STANDARD"


def test_pm79_verified_authentication_time_is_preserved(monkeypatch) -> None:
    monkeypatch.setattr(auth_module, "_decode_keycloak_token", lambda token: {
        "sub": "keycloak-user-123", "iss": "http://localhost:8081/realms/aibox",
        "auth_time": 1760000001, "iat": 1760000002,
    })
    identity = auth_module.authenticate_external_identity("Bearer test-token")
    assert getattr(identity, "auth_time", None) == 1760000001
    assert getattr(identity, "issued_at", None) == 1760000002
