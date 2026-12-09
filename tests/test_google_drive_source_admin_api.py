from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from starlette.requests import Request
from starlette.responses import Response

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")

from app import main as main_module
from app.google_drive_source_configuration_service import (
    GoogleDriveSourceConfigurationError,
)
from app.models import Event
from app.schemas import (
    GoogleDriveOAuthStartRequest,
    GoogleDriveOAuthStartResponse,
    GoogleDriveSyncOperationResponse,
    GoogleDriveSourceConfigurationRequest,
    GoogleDriveSourceConfigurationResponse,
    GoogleDriveSourceReauthorizationRequest,
)


def identity(*, roles: list[str]) -> SimpleNamespace:
    return SimpleNamespace(
        tenant=SimpleNamespace(tenant_id=uuid4()),
        user=SimpleNamespace(user_id=uuid4()),
        membership=SimpleNamespace(membership_id=uuid4()),
        roles=roles,
    )


class RecordingDB:
    def __init__(self) -> None:
        self.added: list[object] = []
        self.commits = 0
        self.rollbacks = 0

    def add(self, value: object) -> None:
        self.added.append(value)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


class NeverService:
    def __getattr__(self, name: str):
        raise AssertionError(f"service must not be used before admin guard: {name}")


class RecordingService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.response = GoogleDriveSourceConfigurationResponse(
            configured=False,
            credential_configured=False,
            sync_status="NOT_CONFIGURED",
        )

    def status(self, _db: object, *, tenant_id: object):
        self.calls.append(("status", tenant_id))
        return self.response

    def create(self, _db: object, *, context: object, request: object):
        self.calls.append(("create", (context, request)))
        return self.response

    def reauthorize(self, _db: object, *, context: object, request: object):
        self.calls.append(("reauthorize", (context, request)))
        return self.response


class RecordingDispatcher:
    def __init__(self, *, enqueued: bool = True) -> None:
        self.enqueued = enqueued
        self.payloads: list[object] = []

    def enqueue_google_drive_sync(self, payload: object) -> bool:
        self.payloads.append(payload)
        return self.enqueued


class RecordingOAuthService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def start(self, _db: object, *, context: object, selected_folder_id: str | None):
        self.calls.append(("start", (context, selected_folder_id)))
        return SimpleNamespace(
            authorization_url="https://accounts.google.com/o/oauth2/auth?state=safe",
            cookie_name="__Host-aibox-gdrive-oauth",
            cookie_value=f"{uuid4()}." + "a" * 43,
            max_age=600,
        )

    def callback(self, _db: object, *, flow_cookie: str, state: str, code: str):
        self.calls.append(("callback", (flow_cookie, state, code)))
        return SimpleNamespace(result_path="/google-drive/oauth/result")

    def finalize(self, _db: object, *, context: object, flow_cookie: str):
        self.calls.append(("finalize", (context, flow_cookie)))
        return GoogleDriveSourceConfigurationResponse(
            configured=True,
            source_id=uuid4(),
            knowledge_base_id=uuid4(),
            selected_folder_id="demo-folder-1",
            credential_configured=True,
            sync_status="NEVER_SYNCED",
        )


def payload(secret: str = "oauth-secret-sentinel") -> GoogleDriveSourceConfigurationRequest:
    return GoogleDriveSourceConfigurationRequest(
        knowledge_base_id=uuid4(),
        selected_folder_id="demo-folder-1",
        authorized_user_oauth=secret,
    )


def reauthorization_payload(
    secret: str = "oauth-secret-sentinel",
) -> GoogleDriveSourceReauthorizationRequest:
    return GoogleDriveSourceReauthorizationRequest(authorized_user_oauth=secret)


def test_openapi_exposes_bounded_public_control_without_client_selectors_or_secrets() -> None:
    schema = main_module.app.openapi()
    path = "/api/v1/admin/knowledge-sources/google-drive"
    reauthorize_path = f"{path}/reauthorize"
    public_status = "/api/v1/knowledge-sources/google-drive/status"
    public_sync = "/api/v1/knowledge-sources/google-drive/sync"
    oauth_start = "/api/v1/knowledge-sources/google-drive/oauth/start"
    oauth_callback = "/api/v1/integrations/google-drive/oauth/callback"
    oauth_finalize = "/api/v1/knowledge-sources/google-drive/oauth/finalize"
    assert set(item for item in schema["paths"] if "google-drive" in item) == {
        path,
        reauthorize_path,
        public_status,
        public_sync,
        oauth_start,
        oauth_callback,
        oauth_finalize,
    }
    assert set(schema["paths"][path]) == {"get", "post"}
    assert set(schema["paths"][reauthorize_path]) == {"post"}
    assert set(schema["paths"][public_status]) == {"get"}
    assert set(schema["paths"][public_sync]) == {"post"}
    assert set(schema["paths"][oauth_start]) == {"post"}
    assert set(schema["paths"][oauth_callback]) == {"get"}
    assert set(schema["paths"][oauth_finalize]) == {"post"}
    for operation in (
        *schema["paths"][path].values(),
        *schema["paths"][reauthorize_path].values(),
        *schema["paths"][public_status].values(),
        *schema["paths"][public_sync].values(),
        *schema["paths"][oauth_start].values(),
        *schema["paths"][oauth_callback].values(),
        *schema["paths"][oauth_finalize].values(),
    ):
        parameter_names = {item["name"] for item in operation.get("parameters", [])}
        assert parameter_names.isdisjoint(
            {
                "tenant_id",
                "deployment_id",
                "source_id",
                "knowledge_base_id",
                "selected_folder_id",
                "credential_ref",
                "runtime_type",
            }
        )
    request_schema = schema["components"]["schemas"][
        "GoogleDriveSourceConfigurationRequest"
    ]
    assert request_schema["properties"]["authorized_user_oauth"]["writeOnly"] is True
    reauthorization_schema = schema["components"]["schemas"][
        "GoogleDriveSourceReauthorizationRequest"
    ]
    assert set(reauthorization_schema["properties"]) == {"authorized_user_oauth"}
    assert (
        reauthorization_schema["properties"]["authorized_user_oauth"]["writeOnly"]
        is True
    )
    response_properties = schema["components"]["schemas"][
        "GoogleDriveSourceConfigurationResponse"
    ]["properties"]
    assert "authorized_user_oauth" not in response_properties
    assert "credential_ref" not in response_properties
    for forbidden in ("change_cursor", "runtime_dataset_id", "oauth", "token"):
        assert forbidden not in response_properties
    oauth_start_schema = schema["components"]["schemas"]["GoogleDriveOAuthStartRequest"]
    assert set(oauth_start_schema["properties"]) == {"selected_folder_id"}
    oauth_response = schema["components"]["schemas"]["GoogleDriveOAuthStartResponse"]
    assert set(oauth_response["properties"]) == {"authorization_url"}
    assert "requestBody" not in schema["paths"][oauth_finalize]["post"]
    assert set(
        schema["components"]["schemas"]["GoogleDriveSyncOperationResponse"][
            "properties"
        ]
    ) == {"status"}


@pytest.mark.parametrize(
    "operation",
    [
        "get_google_drive_source_configuration",
        "create_google_drive_source_configuration",
        "reauthorize_google_drive_source_configuration",
    ],
)
def test_non_admin_is_denied_before_service_or_secret_access(operation: str) -> None:
    db = RecordingDB()
    context = identity(roles=["MEMBER"])
    kwargs: dict[str, object] = {
        "context": context,
        "db": db,
        "service": NeverService(),
    }
    if operation.startswith("create"):
        kwargs["payload"] = payload()
    elif operation.startswith("reauthorize"):
        kwargs["payload"] = reauthorization_payload()

    with pytest.raises(HTTPException) as exc_info:
        getattr(main_module, operation)(**kwargs)

    assert exc_info.value.status_code == 403
    assert db.commits == 1
    event = db.added[0]
    assert isinstance(event, Event)
    assert event.event_type == "knowledge_source.configuration.denied"
    assert event.payload == {
        "action": operation,
        "result": "DENIED",
        "safe_reason_code": "TENANT_ADMIN_REQUIRED",
        "source_type": "GOOGLE_DRIVE",
    }
    assert "oauth-secret-sentinel" not in str(event.payload)


def test_admin_status_create_and_reauthorize_derive_tenant_from_identity() -> None:
    db = RecordingDB()
    context = identity(roles=["TENANT_ADMIN"])
    service = RecordingService()
    request = payload()

    status = main_module.get_google_drive_source_configuration(
        context=context,
        db=db,
        service=service,
    )
    created = main_module.create_google_drive_source_configuration(
        payload=request,
        context=context,
        db=db,
        service=service,
    )
    reauthorization = reauthorization_payload()
    reauthorized = main_module.reauthorize_google_drive_source_configuration(
        payload=reauthorization,
        context=context,
        db=db,
        service=service,
    )

    assert status == service.response
    assert created == service.response
    assert reauthorized == service.response
    assert service.calls == [
        ("status", context.tenant.tenant_id),
        ("create", (context, request)),
        ("reauthorize", (context, reauthorization)),
    ]


@pytest.mark.parametrize(
    "operation",
    [
        "get_google_drive_public_status",
        "enqueue_google_drive_public_sync",
    ],
)
def test_public_control_denies_non_admin_before_service_or_dispatch(operation: str) -> None:
    db = RecordingDB()
    kwargs: dict[str, object] = {
        "context": identity(roles=["MEMBER"]),
        "db": db,
        "service": NeverService(),
    }
    if operation == "enqueue_google_drive_public_sync":
        kwargs["dispatcher"] = RecordingDispatcher()

    with pytest.raises(HTTPException) as exc_info:
        getattr(main_module, operation)(**kwargs)

    assert exc_info.value.status_code == 403
    assert db.commits == 1
    assert len(db.added) == 1


@pytest.mark.parametrize(
    "operation",
    ["start_google_drive_oauth", "finalize_google_drive_oauth"],
)
def test_google_oauth_product_mutations_deny_non_admin_before_flow_access(
    operation: str,
) -> None:
    db = RecordingDB()
    response = Response()
    kwargs: dict[str, object] = {
        "response": response,
        "context": identity(roles=["MEMBER"]),
        "db": db,
        "service": NeverService(),
        "flow_cookie": "missing",
    }
    if operation == "start_google_drive_oauth":
        kwargs["payload"] = GoogleDriveOAuthStartRequest(
            selected_folder_id="demo-folder-1"
        )
        kwargs.pop("flow_cookie")

    with pytest.raises(HTTPException) as exc_info:
        getattr(main_module, operation)(**kwargs)

    assert exc_info.value.status_code == 403
    assert db.commits == 1
    assert len(db.added) == 1


def test_google_oauth_start_callback_finalize_keep_credentials_server_side() -> None:
    db = RecordingDB()
    service = RecordingOAuthService()
    context = identity(roles=["TENANT_ADMIN"])
    start_response = Response()

    started = main_module.start_google_drive_oauth(
        payload=GoogleDriveOAuthStartRequest(selected_folder_id="demo-folder-1"),
        response=start_response,
        context=context,
        db=db,
        service=service,
    )
    assert isinstance(started, GoogleDriveOAuthStartResponse)
    assert started.authorization_url.startswith("https://accounts.google.com/")
    cookie = start_response.headers["set-cookie"]
    assert "__Host-aibox-gdrive-oauth=" in cookie
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "SameSite=lax" in cookie
    assert "Path=/" in cookie
    assert "Max-Age=600" in cookie

    callback = main_module.callback_google_drive_oauth(
        state="provider-state",
        code="provider-code",
        flow_cookie="flow-cookie",
        db=db,
        service=service,
    )
    assert callback.status_code == 303
    assert callback.headers["location"] == "/google-drive/oauth/result"
    assert "provider-code" not in str(callback.headers)

    finalize_response = Response()
    finalized = main_module.finalize_google_drive_oauth(
        response=finalize_response,
        flow_cookie="flow-cookie",
        context=context,
        db=db,
        service=service,
    )
    assert finalized.configured is True
    assert service.calls == [
        ("start", (context, "demo-folder-1")),
        ("callback", ("flow-cookie", "provider-state", "provider-code")),
        ("finalize", (context, "flow-cookie")),
    ]
    assert "Max-Age=0" in finalize_response.headers["set-cookie"]
    assert "provider-code" not in finalized.model_dump_json()


def test_public_status_and_sync_derive_exact_target_and_commit_queue_with_audit() -> None:
    db = RecordingDB()
    context = identity(roles=["TENANT_ADMIN"])
    service = RecordingService()
    service.response = GoogleDriveSourceConfigurationResponse(
        configured=True,
        source_id=uuid4(),
        knowledge_base_id=uuid4(),
        selected_folder_id="demo-folder-1",
        credential_configured=True,
        sync_status="HEALTHY",
        freshness_status="CURRENT",
        sync_generation=7,
    )
    dispatcher = RecordingDispatcher()

    observed = main_module.get_google_drive_public_status(
        context=context,
        db=db,
        service=service,
    )
    queued = main_module.enqueue_google_drive_public_sync(
        context=context,
        db=db,
        service=service,
        dispatcher=dispatcher,
    )

    assert observed == service.response
    assert queued == GoogleDriveSyncOperationResponse()
    payload = dispatcher.payloads[0]
    assert payload.tenant_id == context.tenant.tenant_id
    assert payload.source_id == service.response.source_id
    assert payload.selected_folder_id == "demo-folder-1"
    assert payload.actor_membership_id == context.membership.membership_id
    assert payload.observed_sync_generation == 7
    assert db.commits == 1
    event = db.added[0]
    assert isinstance(event, Event)
    assert event.event_type == "knowledge_source.sync_requested"
    assert event.resource_id == str(service.response.source_id)
    assert event.payload == {
        "status": "QUEUED",
        "sync_generation": 7,
        "source_type": "GOOGLE_DRIVE",
    }


def test_public_sync_rejects_required_reauthorization_before_dispatch() -> None:
    db = RecordingDB()
    service = RecordingService()
    service.response = GoogleDriveSourceConfigurationResponse(
        configured=True,
        source_id=uuid4(),
        knowledge_base_id=uuid4(),
        selected_folder_id="demo-folder-1",
        credential_configured=True,
        sync_status="AUTH_REQUIRED",
        sync_generation=7,
    )
    dispatcher = RecordingDispatcher()

    with pytest.raises(HTTPException) as exc_info:
        main_module.enqueue_google_drive_public_sync(
            context=identity(roles=["TENANT_ADMIN"]),
            db=db,
            service=service,
            dispatcher=dispatcher,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "GOOGLE_DRIVE_SOURCE_AUTHORIZATION_REQUIRED"
    assert dispatcher.payloads == []
    assert db.added == []
    assert db.commits == 0


def test_public_sync_rolls_back_and_returns_safe_error_when_queue_is_unavailable() -> None:
    class FailingDispatcher:
        def enqueue_google_drive_sync(self, _payload: object) -> bool:
            raise RuntimeError("oauth-secret-sentinel")

    db = RecordingDB()
    service = RecordingService()
    service.response = GoogleDriveSourceConfigurationResponse(
        configured=True,
        source_id=uuid4(),
        knowledge_base_id=uuid4(),
        selected_folder_id="demo-folder-1",
        credential_configured=True,
        sync_status="HEALTHY",
        sync_generation=7,
    )

    with pytest.raises(HTTPException) as exc_info:
        main_module.enqueue_google_drive_public_sync(
            context=identity(roles=["TENANT_ADMIN"]),
            db=db,
            service=service,
            dispatcher=FailingDispatcher(),
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail["code"] == "GOOGLE_DRIVE_SYNC_QUEUE_UNAVAILABLE"
    assert "oauth-secret-sentinel" not in str(exc_info.value.detail)
    assert db.commits == 0
    assert db.rollbacks == 1


@pytest.mark.parametrize(
    ("code", "status_code"),
    [
        ("GOOGLE_DRIVE_SOURCE_ALREADY_CONFIGURED", 409),
        ("GOOGLE_DRIVE_SOURCE_KNOWLEDGE_BASE_UNAVAILABLE", 404),
        ("GOOGLE_DRIVE_SOURCE_RUNTIME_UNAVAILABLE", 409),
        ("GOOGLE_DRIVE_SOURCE_AUTHORIZATION_INVALID", 400),
        ("GOOGLE_DRIVE_SOURCE_FOLDER_INVALID", 400),
        ("GOOGLE_DRIVE_SOURCE_PROVIDER_UNAVAILABLE", 503),
        ("GOOGLE_DRIVE_SOURCE_REAUTHORIZATION_NOT_REQUIRED", 409),
        ("GOOGLE_DRIVE_SOURCE_CREDENTIAL_CUSTODY_AMBIGUOUS", 503),
        ("GOOGLE_DRIVE_SOURCE_CONFIGURATION_FAILED", 503),
    ],
)
def test_service_errors_are_mapped_to_safe_responses(code: str, status_code: int) -> None:
    class RaisingService:
        def create(self, *_args: object, **_kwargs: object) -> object:
            raise GoogleDriveSourceConfigurationError(code)

    with pytest.raises(HTTPException) as exc_info:
        main_module.create_google_drive_source_configuration(
            payload=payload(),
            context=identity(roles=["TENANT_ADMIN"]),
            db=RecordingDB(),
            service=RaisingService(),
        )

    assert exc_info.value.status_code == status_code
    assert exc_info.value.detail["code"] == code
    assert "oauth-secret-sentinel" not in str(exc_info.value.detail)


def test_request_validation_never_echoes_write_only_oauth_json() -> None:
    sentinel = "oauth-secret-sentinel-" * 1_000
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/admin/knowledge-sources/google-drive",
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
                "loc": ("body", "authorized_user_oauth"),
                "msg": "Value is too long",
                "input": sentinel,
            }
        ]
    )

    response = asyncio.run(
        main_module.redact_model_provider_validation_error(request, error)
    )

    assert response.status_code == 422
    assert "oauth-secret-sentinel" not in response.body.decode("utf-8")


def test_callback_validation_never_echoes_google_authorization_code() -> None:
    sentinel = "google-authorization-code-sentinel-" * 200
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/integrations/google-drive/oauth/callback",
            "headers": [],
            "query_string": b"",
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
            "scheme": "https",
        }
    )
    error = RequestValidationError(
        [
            {
                "type": "too_long",
                "loc": ("query", "code"),
                "msg": "Value is too long",
                "input": sentinel,
            }
        ]
    )

    response = asyncio.run(
        main_module.redact_model_provider_validation_error(request, error)
    )

    assert response.status_code == 422
    assert sentinel not in response.body.decode("utf-8")
