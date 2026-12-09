from __future__ import annotations

import asyncio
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

from app import background_jobs, main as main_module
from app.models import Event
from app.nas_smb_source_configuration_service import NasSmbSourceConfigurationError
from app.schemas import NasSmbSourceConfigurationRequest, NasSmbSourceConfigurationResponse


def _identity(*, roles: list[str]) -> SimpleNamespace:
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
        self.response = NasSmbSourceConfigurationResponse(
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


class RecordingDispatcher:
    def __init__(self, *, result: bool = True, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.payloads: list[object] = []

    def enqueue_nas_smb_sync(self, payload: object) -> bool:
        self.payloads.append(payload)
        if self.error is not None:
            raise self.error
        return self.result


def _payload() -> NasSmbSourceConfigurationRequest:
    return NasSmbSourceConfigurationRequest(
        knowledge_base_id=uuid4(),
        password="password-secret-sentinel",
    )


def test_openapi_is_bounded_and_never_returns_secret_metadata() -> None:
    schema = main_module.app.openapi()
    path = "/api/v1/admin/knowledge-sources/nas-smb"
    sync_path = f"{path}/sync"
    assert set(item for item in schema["paths"] if "knowledge-sources/nas-smb" in item) == {
        path,
        sync_path,
        f"{path}/acl-policy",
        f"{path}/acl-policy/activate",
        f"{path}/acl-policy/revoke",
    }
    assert set(schema["paths"][path]) == {"get", "post"}
    assert set(schema["paths"][sync_path]) == {"post"}
    assert schema["paths"][sync_path]["post"]["responses"].get("202") is not None
    request = schema["components"]["schemas"]["NasSmbSourceConfigurationRequest"]
    assert set(request["properties"]) == {"knowledge_base_id", "password"}
    assert request["properties"]["password"]["writeOnly"] is True
    response = schema["components"]["schemas"]["NasSmbSourceConfigurationResponse"]["properties"]
    assert {
        "freshness_status",
        "sync_generation",
        "last_successful_sync_at",
        "last_error_code",
    } <= set(response)
    for forbidden in ("username", "password", "credential_ref", "secret_id", "runtime_dataset_id"):
        assert forbidden not in response


def test_sync_payload_contract_is_secret_free_and_generation_deduplicated() -> None:
    payload_type = getattr(background_jobs, "NasSmbSyncJobPayload")
    payload = payload_type(
        tenant_id=uuid4(),
        source_id=uuid4(),
        actor_membership_id=uuid4(),
        observed_sync_generation=4,
    )
    assert set(payload.model_dump()) == {
        "schema_version",
        "tenant_id",
        "source_id",
        "actor_membership_id",
        "observed_sync_generation",
    }
    assert payload.dedupe_key == payload.model_copy(
        update={"actor_membership_id": uuid4()}
    ).dedupe_key
    serialized = payload.to_bytes().decode("utf-8").lower()
    for forbidden in (
        "password",
        "credential",
        "endpoint",
        "share",
        "username",
        "mount",
        "runtime",
        "filename",
        "path",
        "content",
    ):
        assert forbidden not in serialized


def test_non_admin_sync_is_denied_before_service_or_dispatcher() -> None:
    with pytest.raises(HTTPException) as exc_info:
        main_module.enqueue_nas_smb_source_sync(
            context=_identity(roles=["MEMBER"]),
            db=RecordingDB(),
            service=NeverService(),
            dispatcher=NeverService(),
        )
    assert exc_info.value.status_code == 403


def test_admin_sync_derives_authority_and_commits_one_requested_event() -> None:
    context = _identity(roles=["TENANT_ADMIN"])
    service = RecordingService()
    source_id = uuid4()
    service.response = NasSmbSourceConfigurationResponse(
        configured=True,
        source_id=source_id,
        knowledge_base_id=uuid4(),
        credential_configured=True,
        sync_status="HEALTHY",
        freshness_status="CURRENT",
        sync_generation=7,
    )
    db = RecordingDB()
    dispatcher = RecordingDispatcher()

    response = main_module.enqueue_nas_smb_source_sync(
        context=context,
        db=db,
        service=service,
        dispatcher=dispatcher,
    )

    assert response.status == "QUEUED"
    assert len(dispatcher.payloads) == 1
    assert dispatcher.payloads[0].model_dump() == {
        "schema_version": 1,
        "tenant_id": context.tenant.tenant_id,
        "source_id": source_id,
        "actor_membership_id": context.membership.membership_id,
        "observed_sync_generation": 7,
    }
    assert db.commits == 1 and db.rollbacks == 0
    event = db.added[-1]
    assert isinstance(event, Event)
    assert event.event_type == "knowledge_source.sync_requested"
    assert event.resource_id == str(source_id)
    assert event.payload == {
        "status": "QUEUED",
        "sync_generation": 7,
        "source_type": "NAS_SMB",
    }


def test_duplicate_sync_returns_accepted_without_duplicate_event() -> None:
    service = RecordingService()
    service.response = NasSmbSourceConfigurationResponse(
        configured=True,
        source_id=uuid4(),
        knowledge_base_id=uuid4(),
        credential_configured=True,
        sync_status="NEVER_SYNCED",
    )
    db = RecordingDB()
    response = main_module.enqueue_nas_smb_source_sync(
        context=_identity(roles=["TENANT_ADMIN"]),
        db=db,
        service=service,
        dispatcher=RecordingDispatcher(result=False),
    )
    assert response.status == "QUEUED"
    assert db.added == []
    assert db.commits == 1 and db.rollbacks == 0


def test_queue_failure_rolls_back_and_returns_safe_error() -> None:
    service = RecordingService()
    service.response = NasSmbSourceConfigurationResponse(
        configured=True,
        source_id=uuid4(),
        knowledge_base_id=uuid4(),
        credential_configured=True,
        sync_status="NEVER_SYNCED",
    )
    db = RecordingDB()
    with pytest.raises(HTTPException) as exc_info:
        main_module.enqueue_nas_smb_source_sync(
            context=_identity(roles=["TENANT_ADMIN"]),
            db=db,
            service=service,
            dispatcher=RecordingDispatcher(error=RuntimeError("queue detail")),
        )
    assert exc_info.value.status_code == 503
    assert exc_info.value.detail["code"] == "NAS_SMB_SYNC_QUEUE_UNAVAILABLE"
    assert "queue detail" not in str(exc_info.value.detail)
    assert db.commits == 0 and db.rollbacks == 1


@pytest.mark.parametrize("operation", ["get_nas_smb_source_configuration", "create_nas_smb_source_configuration"])
def test_non_admin_is_denied_before_service(operation: str) -> None:
    db = RecordingDB()
    kwargs: dict[str, object] = {
        "context": _identity(roles=["MEMBER"]),
        "db": db,
        "service": NeverService(),
    }
    if operation.startswith("create"):
        kwargs["payload"] = _payload()
    with pytest.raises(HTTPException) as exc_info:
        getattr(main_module, operation)(**kwargs)
    assert exc_info.value.status_code == 403
    event = db.added[0]
    assert isinstance(event, Event)
    assert event.payload["source_type"] == "NAS_SMB"
    assert "password-secret-sentinel" not in str(event.payload)


def test_admin_calls_are_scoped_to_identity_tenant() -> None:
    context = _identity(roles=["TENANT_ADMIN"])
    service = RecordingService()
    request = _payload()
    main_module.get_nas_smb_source_configuration(context=context, db=RecordingDB(), service=service)
    main_module.create_nas_smb_source_configuration(
        payload=request, context=context, db=RecordingDB(), service=service
    )
    assert service.calls == [
        ("status", context.tenant.tenant_id),
        ("create", (context, request)),
    ]


@pytest.mark.parametrize(
    "field,value",
    [
        ("approved_ipv4", "127.0.0.1"),
        ("share_name", "aibox-demo-nas"),
        ("username", "aiboxnasfixture"),
        ("password", "secret\nusername=override"),
    ],
)
def test_request_rejects_unreviewed_scope(field: str, value: str) -> None:
    data = _payload().model_dump(mode="json")
    data[field] = value
    with pytest.raises(ValidationError):
        NasSmbSourceConfigurationRequest.model_validate(data)


def test_validation_error_redacts_write_only_password() -> None:
    sentinel = "password-secret-sentinel-" * 1000
    request = Request({
        "type": "http", "method": "POST", "path": "/api/v1/admin/knowledge-sources/nas-smb",
        "headers": [], "query_string": b"", "server": ("testserver", 80),
        "client": ("testclient", 50000), "scheme": "http",
    })
    error = RequestValidationError([{
        "type": "too_long", "loc": ("body", "password"), "msg": "Value is too long", "input": sentinel,
    }])
    response = asyncio.run(main_module.redact_model_provider_validation_error(request, error))
    assert response.status_code == 422
    assert "password-secret-sentinel" not in response.body.decode("utf-8")


def test_service_errors_are_safe() -> None:
    class RaisingService:
        def create(self, *_args: object, **_kwargs: object) -> object:
            raise NasSmbSourceConfigurationError("NAS_SMB_SOURCE_ALREADY_CONFIGURED")

    with pytest.raises(HTTPException) as exc_info:
        main_module.create_nas_smb_source_configuration(
            payload=_payload(), context=_identity(roles=["TENANT_ADMIN"]), db=RecordingDB(), service=RaisingService()
        )
    assert exc_info.value.status_code == 409
    assert "password-secret-sentinel" not in str(exc_info.value.detail)
