from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from starlette.requests import Request

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")

from app import main as module
from app.line_channel_configuration_service import LineChannelConfigurationRequest, LineChannelConfigurationResponse
from app.models import Event


def identity(roles):
    return SimpleNamespace(
        tenant=SimpleNamespace(tenant_id=uuid4()), user=SimpleNamespace(user_id=uuid4()),
        membership=SimpleNamespace(membership_id=uuid4()), roles=roles,
    )


class DB:
    def __init__(self): self.added, self.commits = [], 0
    def add(self, value): self.added.append(value)
    def commit(self): self.commits += 1


class Never:
    def __getattr__(self, name): raise AssertionError(name)


def payload():
    return LineChannelConfigurationRequest(
        line_channel_id="2000000000", channel_secret="secret-sentinel",
        channel_access_token="token-sentinel",
    )


def response():
    return LineChannelConfigurationResponse(
        binding_id=uuid4(), status="PROVISIONING", line_channel_id="2000000000",
        line_destination="U" + "c" * 32,
        webhook_url="https://aibox.example.com/api/v1/integrations/line/11111111-1111-1111-1111-111111111111/webhook",
        credentials_configured=True, last_validated_at=None,
    )


def test_openapi_has_only_get_put_and_write_only_secret_inputs():
    schema = module.app.openapi()
    path = "/api/v1/admin/line-channel"
    assert set(schema["paths"][path]) == {"get", "put"}
    request_schema = schema["components"]["schemas"]["LineChannelConfigurationRequest"]
    assert request_schema["additionalProperties"] is False
    for name in ("channel_secret", "channel_access_token"):
        assert request_schema["properties"][name]["writeOnly"] is True
    response_fields = set(schema["components"]["schemas"]["LineChannelConfigurationResponse"]["properties"])
    assert response_fields == {
        "binding_id", "status", "line_channel_id", "line_destination", "webhook_url",
        "credentials_configured", "last_validated_at",
    }


@pytest.mark.parametrize("operation", ["get_line_channel_configuration", "put_line_channel_configuration"])
def test_non_admin_denied_before_service_with_redacted_audit(operation):
    db, context = DB(), identity(["MEMBER"])
    kwargs = {"context": context, "db": db, "service": Never()}
    if operation.startswith("put_"): kwargs["payload"] = payload()
    with pytest.raises(HTTPException) as exc_info:
        getattr(module, operation)(**kwargs)
    assert exc_info.value.status_code == 403
    assert db.commits == 1
    event = db.added[0]
    assert isinstance(event, Event)
    assert "secret-sentinel" not in str(event.payload)
    assert "token-sentinel" not in str(event.payload)


def test_admin_api_derives_context_and_never_returns_secret_material():
    expected = response()
    expected_context = identity(["TENANT_ADMIN"])
    request_payload = payload()
    class Service:
        def status(self, _db, *, tenant_id):
            assert tenant_id == expected_context.tenant.tenant_id
            return expected
        def configure(self, _db, *, context: object, request: object):
            assert context is expected_context and request is request_payload
            return expected
    assert module.get_line_channel_configuration(context=expected_context, db=DB(), service=Service()) == expected
    result = module.put_line_channel_configuration(payload=request_payload, context=expected_context, db=DB(), service=Service())
    rendered = str(result.model_dump())
    assert "secret-sentinel" not in rendered and "token-sentinel" not in rendered and "ref" not in rendered.lower()


def test_validation_error_redacts_write_only_values():
    request = Request({"type":"http", "method":"PUT", "path":"/api/v1/admin/line-channel", "headers":[], "query_string":b"", "server":("x",80), "client":("x",1), "scheme":"http"})
    error = RequestValidationError([{"type":"too_long", "loc":("body","channel_secret"), "msg":"too long", "input":"secret-sentinel"}])
    response_value = asyncio.run(module.redact_model_provider_validation_error(request, error))
    assert response_value.status_code == 422
    assert "secret-sentinel" not in response_value.body.decode()
