from __future__ import annotations

import os
import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from starlette.requests import Request

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")

from app import main as main_module
from app.model_provider_configuration_service import ModelProviderConfigurationError
from app.models import Event
from app.schemas import ModelProviderConfigurationRequest


def identity(*, roles: list[str]) -> SimpleNamespace:
    return SimpleNamespace(
        tenant=SimpleNamespace(tenant_id=uuid4()),
        user=SimpleNamespace(user_id=uuid4()),
        roles=roles,
    )


class RecordingDB:
    def __init__(self) -> None:
        self.added: list[object] = []
        self.commits = 0

    def add(self, value: object) -> None:
        self.added.append(value)

    def commit(self) -> None:
        self.commits += 1


class NeverService:
    def __getattr__(self, name: str):
        raise AssertionError(f"service must not be read before admin guard: {name}")


class RaisingService:
    def request_update(self, *_args, **_kwargs):
        raise ModelProviderConfigurationError("MODEL_PROVIDER_API_KEY_REQUIRED")


def test_model_provider_admin_openapi_is_closed_and_api_key_is_write_only() -> None:
    schema = main_module.app.openapi()
    paths = schema["paths"]

    assert set(path for path in paths if path.startswith("/api/v1/admin/model-provider")) == {
        "/api/v1/admin/model-provider",
        "/api/v1/admin/model-provider/validate",
        "/api/v1/admin/model-provider/rebind",
    }
    for path in (
        "/api/v1/admin/model-provider",
        "/api/v1/admin/model-provider/validate",
        "/api/v1/admin/model-provider/rebind",
    ):
        for operation in paths[path].values():
            parameter_names = {item["name"] for item in operation.get("parameters", [])}
            assert parameter_names.isdisjoint({"tenant_id", "deployment_id", "runtime", "provider"})

    request_schema = schema["components"]["schemas"]["ModelProviderConfigurationRequest"]
    assert request_schema["properties"]["api_key"]["writeOnly"] is True
    response_schema = schema["components"]["schemas"]["ModelProviderConfigurationResponse"]
    assert "api_key" not in response_schema["properties"]
    assert "secret_id" not in response_schema["properties"]


@pytest.mark.parametrize(
    "operation",
    ["get_model_provider_configuration", "put_model_provider_configuration", "validate_model_provider", "rebind_model_provider"],
)
def test_non_admin_is_denied_before_secret_or_queue_access(operation: str) -> None:
    db = RecordingDB()
    context = identity(roles=["MEMBER"])
    function = getattr(main_module, operation)
    kwargs: dict[str, object] = {
        "context": context,
        "db": db,
        "service": NeverService(),
    }
    if operation == "put_model_provider_configuration":
        kwargs["payload"] = ModelProviderConfigurationRequest(
            base_url="https://model.example.invalid/v1",
            model_name="ai-box",
            context_size=200_000,
            max_output_tokens=4096,
            api_key="provider-secret-sentinel",
        )

    with pytest.raises(HTTPException) as exc_info:
        function(**kwargs)

    assert exc_info.value.status_code == 403
    assert db.commits == 1
    event = db.added[0]
    assert isinstance(event, Event)
    assert event.event_type == "model_provider.configuration.denied"
    assert event.payload == {
        "action": operation,
        "result": "DENIED",
        "safe_reason_code": "TENANT_ADMIN_REQUIRED",
        "credential_changed": False,
    }
    rendered = str(event.payload).lower()
    assert "provider-secret-sentinel" not in rendered
    assert "base_url" not in rendered


def test_safe_service_error_is_mapped_without_echoing_request() -> None:
    db = RecordingDB()
    payload = ModelProviderConfigurationRequest(
        base_url="https://model.example.invalid/v1",
        model_name="ai-box",
        context_size=200_000,
        max_output_tokens=4096,
        api_key=None,
    )

    with pytest.raises(HTTPException) as exc_info:
        main_module.put_model_provider_configuration(
            payload=payload,
            context=identity(roles=["TENANT_ADMIN"]),
            db=db,
            service=RaisingService(),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == {
        "code": "MODEL_PROVIDER_API_KEY_REQUIRED",
        "message": "首次設定模型 Provider 時必須輸入 API Key。",
    }
    assert "model.example.invalid" not in str(exc_info.value.detail)


def test_active_model_alias_change_has_actionable_safe_conflict_message() -> None:
    with pytest.raises(HTTPException) as exc_info:
        main_module._raise_model_provider_http_error(
            ModelProviderConfigurationError(
                "MODEL_PROVIDER_ALIAS_CHANGE_REQUIRES_REPLACEMENT"
            )
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == {
        "code": "MODEL_PROVIDER_ALIAS_CHANGE_REQUIRES_REPLACEMENT",
        "message": "目前模型名稱已由 Answer Workflow 使用；請保留此名稱，只調整上游模型名稱。",
    }


def test_request_validation_never_echoes_write_only_api_key() -> None:
    sentinel = "provider-secret-sentinel-" * 300
    request = Request(
        {
            "type": "http",
            "method": "PUT",
            "path": "/api/v1/admin/model-provider",
            "headers": [],
            "query_string": b"",
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
            "scheme": "http",
        }
    )
    error = RequestValidationError(
        [
            {
                "type": "too_long",
                "loc": ("body", "api_key"),
                "msg": "Value is too long",
                "input": sentinel,
            }
        ]
    )
    response = asyncio.run(main_module.redact_model_provider_validation_error(request, error))

    assert response.status_code == 422
    assert "provider-secret-sentinel" not in response.body.decode("utf-8")
