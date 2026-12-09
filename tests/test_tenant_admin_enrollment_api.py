from __future__ import annotations

import asyncio
import importlib
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from starlette.requests import Request


os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")
os.environ.setdefault("DEPLOYMENT_MODE", "CUSTOMER_OWNED_CLOUD_PRIVATE")
os.environ.setdefault("DEPLOYMENT_ENVIRONMENT", "DEVELOPMENT")
os.environ.setdefault("AI_BOX_SOURCE_COMMIT_SHA", "a" * 40)

from app import main as main_module
from app.auth import ExternalIdentity


def external_identity() -> ExternalIdentity:
    return ExternalIdentity(
        provider="KEYCLOAK",
        issuer="http://localhost:8081/realms/aibox",
        subject="human-keycloak-subject",
        username="human-admin",
        email="human-admin@example.invalid",
        assurance="STANDARD",
    )


class RecordingService:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def claim_first_interactive_admin_invitation(self, _db: object, **kwargs: object):
        self.calls.append(kwargs)
        return SimpleNamespace(status="ENROLLED")


def claim_request_model():
    try:
        return getattr(
            importlib.import_module("app.schemas"),
            "TenantAdminEnrollmentClaimRequest",
        )
    except AttributeError:
        pytest.fail("tenant admin enrollment claim schema is not implemented")


def payload():
    return claim_request_model()(
        invitation_id=uuid4(),
        claim_token="claim-secret-sentinel",
    )


def test_openapi_exposes_only_claim_and_never_outputs_internal_identity_ids() -> None:
    schema = main_module.app.openapi()
    path = "/api/v1/identity/tenant-admin-enrollment/claim"
    assert set(
        item for item in schema["paths"] if "tenant-admin-enrollment" in item
    ) == {path}
    assert set(schema["paths"][path]) == {"post"}
    request_schema = schema["components"]["schemas"][
        "TenantAdminEnrollmentClaimRequest"
    ]
    assert request_schema["properties"]["claim_token"]["writeOnly"] is True
    assert set(request_schema["properties"]) == {"invitation_id", "claim_token"}
    response_properties = schema["components"]["schemas"][
        "TenantAdminEnrollmentClaimResponse"
    ]["properties"]
    assert set(response_properties) == {"status"}


@pytest.mark.parametrize("authorization", [None, "Bearer test-only"])
def test_claim_authentication_rejects_missing_bearer_and_bootstrap_token(
    authorization: str | None,
) -> None:
    with pytest.raises(HTTPException) as exc_info:
        main_module.authenticate_external_identity(authorization)

    assert exc_info.value.status_code == 401


@pytest.mark.parametrize(
    "extra_field",
    ["tenant_id", "deployment_id", "role", "issuer", "provider_subject", "user_id", "membership_id"],
)
def test_claim_request_rejects_authority_and_identity_fields(extra_field: str) -> None:
    values = {
        "invitation_id": str(uuid4()),
        "claim_token": "claim-secret-sentinel",
        extra_field: "attacker-controlled",
    }
    with pytest.raises(ValidationError):
        claim_request_model().model_validate(values)


def test_claim_uses_authenticated_unlinked_external_identity_without_identity_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = RecordingService()
    request = payload()
    monkeypatch.setattr(
        main_module,
        "get_settings",
        lambda: SimpleNamespace(
            deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
            deployment_environment="DEVELOPMENT",
            source_commit_sha="a" * 40,
        ),
    )

    response = main_module.claim_tenant_admin_enrollment(
        payload=request,
        external_identity=external_identity(),
        db=object(),
        service=service,
    )

    assert response.model_dump() == {"status": "ENROLLED"}
    assert service.calls[0]["external_identity"] == external_identity()
    assert service.calls[0]["invitation_id"] == request.invitation_id
    assert service.calls[0]["claim_token"] == "claim-secret-sentinel"
    assert service.calls[0]["source_commit_sha"] == "a" * 40


def test_claim_service_failure_maps_to_one_safe_forbidden_response() -> None:
    module = pytest.importorskip("app.tenant_admin_enrollment_service")

    class RejectingService:
        def claim_first_interactive_admin_invitation(self, *_args: object, **_kwargs: object):
            raise module.TenantAdminEnrollmentError("WRONG_TOKEN")

    with pytest.raises(HTTPException) as exc_info:
        main_module.claim_tenant_admin_enrollment(
            payload=payload(),
            external_identity=external_identity(),
            db=object(),
            service=RejectingService(),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == {
        "code": "TENANT_ADMIN_ENROLLMENT_REJECTED",
        "message": "Tenant Admin enrollment could not be completed.",
    }
    assert "WRONG_TOKEN" not in str(exc_info.value.detail)
    assert "claim-secret-sentinel" not in str(exc_info.value.detail)


def test_claim_validation_error_never_echoes_claim_token() -> None:
    sentinel = "claim-secret-sentinel-" * 1_000
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/identity/tenant-admin-enrollment/claim",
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
                "loc": ("body", "claim_token"),
                "msg": "Value is too long",
                "input": sentinel,
            }
        ]
    )

    response = asyncio.run(
        main_module.redact_model_provider_validation_error(request, error)
    )

    assert response.status_code == 422
    assert "claim-secret-sentinel" not in response.body.decode("utf-8")
