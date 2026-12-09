from __future__ import annotations

import asyncio
import io
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app import main as main_module
from app.export_artifact import DownloadArtifact
from app.models import ComplianceEvidenceRecord, Event


NOW = datetime(2028, 3, 1, tzinfo=timezone.utc)
SHA = "a" * 40


def _call_http(
    *,
    path: str,
    method: str = "POST",
    query: str = "",
    headers: list[tuple[bytes, bytes]] | None = None,
    overrides: dict[object, object] | None = None,
) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
    async def invoke() -> tuple[int, list[tuple[bytes, bytes]], bytes]:
        sent: list[dict[str, object]] = []
        received = False

        async def receive() -> dict[str, object]:
            nonlocal received
            if received:
                return {"type": "http.disconnect"}
            received = True
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, object]) -> None:
            sent.append(message)

        original_overrides = dict(main_module.app.dependency_overrides)
        main_module.app.dependency_overrides.update(overrides or {})
        try:
            await main_module.app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0", "spec_version": "2.4"},
                    "http_version": "1.1",
                    "method": method,
                    "scheme": "https",
                    "path": path,
                    "raw_path": path.encode("ascii"),
                    "query_string": query.encode("ascii"),
                    "root_path": "",
                    "headers": headers or [],
                    "client": ("127.0.0.1", 12345),
                    "server": ("gateway", 443),
                },
                receive,
                send,
            )
        finally:
            main_module.app.dependency_overrides.clear()
            main_module.app.dependency_overrides.update(original_overrides)

        start = next(item for item in sent if item["type"] == "http.response.start")
        body = b"".join(
            item.get("body", b"")
            for item in sent
            if item["type"] == "http.response.body"
        )
        return start["status"], start["headers"], body

    return asyncio.run(invoke())


def _dependency_overrides(
    *,
    identity: SimpleNamespace,
    db: "RecordingDB",
    service: "RecordingService",
    route: str,
) -> dict[object, object]:
    def provide_identity() -> SimpleNamespace:
        return identity

    def provide_db():
        yield db

    def provide_service() -> RecordingService:
        return service

    provider = (
        main_module.get_customer_data_export_service
        if route == "export"
        else main_module.get_usage_evidence_service
    )
    return {
        main_module.resolve_identity_context: provide_identity,
        main_module.get_db: provide_db,
        provider: provide_service,
    }


def context(*, roles: list[str]) -> SimpleNamespace:
    return SimpleNamespace(
        tenant=SimpleNamespace(tenant_id=uuid4()),
        user=SimpleNamespace(user_id=uuid4()),
        roles=roles,
    )


class RecordingDB:
    def __init__(self, *, fail_commit: bool = False) -> None:
        self.added: list[object] = []
        self.commits = 0
        self.rollbacks = 0
        self.fail_commit = fail_commit
        self.reauth_results: list[object] = []

    def scalar(self, statement):
        return self.reauth_results.pop(0)

    def add(self, value: object) -> None:
        self.added.append(value)

    def commit(self) -> None:
        self.commits += 1
        if self.fail_commit:
            raise RuntimeError("database unavailable")

    def rollback(self) -> None:
        self.rollbacks += 1


class RecordingService:
    def __init__(self, *, artifact: DownloadArtifact | None = None) -> None:
        self.calls: list[dict[str, object]] = []
        self.artifact = artifact

    def generate(self, **kwargs: object) -> DownloadArtifact:
        self.calls.append(kwargs)
        assert self.artifact is not None
        return self.artifact


def artifact(*, media_type: str = "application/zip") -> DownloadArtifact:
    payload = b"verified-artifact"
    return DownloadArtifact(
        artifact_id=uuid4(),
        media_type=media_type,
        filename="safe-artifact.bin",
        size_bytes=len(payload),
        sha256="b" * 64,
        generated_at=NOW,
        deployment_id=uuid4(),
        stream=io.BytesIO(payload),
    )


def settings() -> SimpleNamespace:
    return SimpleNamespace(
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        source_commit_sha=SHA,
        app_version="1.2.3",
    )


def provide_export_proof(identity: SimpleNamespace, db: RecordingDB) -> str:
    """Isolated verified-identity seam; JWT/SQL semantics need integration tests."""
    identity.external_identity = SimpleNamespace(
        auth_time=int(NOW.timestamp()) + 1, issued_at=int(NOW.timestamp()) + 1,
    )
    intent = Event(
        event_id=uuid4(), occurred_at=NOW, tenant_id=identity.tenant.tenant_id,
        actor_type="USER", actor_id=identity.user.user_id,
        event_type="customer_data_export.denied",
        payload={"operation": "customer_data_export", "result": "DENIED",
                 "safe_reason_code": "REAUTHENTICATION_REQUIRED"},
    )
    db.reauth_results = [intent, None]
    return str(intent.event_id)


def test_artifact_routes_expose_no_tenant_or_destination_override() -> None:
    schema = main_module.app.openapi()
    export_op = schema["paths"]["/api/v1/admin/exports/customer-data"]["post"]
    usage_op = schema["paths"]["/api/v1/admin/reports/usage-evidence"]["post"]
    assert "requestBody" not in export_op
    assert {item["name"] for item in export_op.get("parameters", [])}.isdisjoint(
        {"tenant_id", "deployment_id", "path", "destination", "filename"}
    )
    assert {item["name"] for item in usage_op["parameters"]} == {
        "authorization",
        "period_start",
        "period_end",
    }


@pytest.mark.parametrize(
    ("route", "path", "query"),
    [
        ("export", "/api/v1/admin/exports/customer-data", ""),
        (
            "usage",
            "/api/v1/admin/reports/usage-evidence",
            "period_start=2028-02-01T00%3A00%3A00Z&period_end=2028-03-01T00%3A00%3A00Z",
        ),
    ],
)
def test_artifact_http_requires_authentication_before_generation(
    route: str,
    path: str,
    query: str,
) -> None:
    service = RecordingService(artifact=artifact())
    db = RecordingDB()

    status_code, response_headers, _body = _call_http(
        path=path,
        query=query,
        overrides={
            main_module.get_db: lambda: iter((db,)),
            (
                main_module.get_customer_data_export_service
                if route == "export"
                else main_module.get_usage_evidence_service
            ): lambda: service,
        },
    )

    assert status_code == 401
    assert service.calls == []
    assert b"content-disposition" not in {name for name, _value in response_headers}


@pytest.mark.parametrize(
    ("route", "path", "query"),
    [
        ("export", "/api/v1/admin/exports/customer-data", ""),
        (
            "usage",
            "/api/v1/admin/reports/usage-evidence",
            "period_start=2028-02-01T00%3A00%3A00Z&period_end=2028-03-01T00%3A00%3A00Z",
        ),
    ],
)
def test_artifact_http_denies_non_admin_before_generation(
    route: str,
    path: str,
    query: str,
) -> None:
    identity = context(roles=["MEMBER"])
    service = RecordingService(artifact=artifact())
    db = RecordingDB()

    status_code, response_headers, _body = _call_http(
        path=path,
        query=query,
        headers=[(b"authorization", b"Bearer ignored-by-test-override")],
        overrides=_dependency_overrides(
            identity=identity,
            db=db,
            service=service,
            route=route,
        ),
    )

    assert status_code == 403
    if route == "export":
        trace = dict(response_headers)[b"x-trace-id"].decode()
        assert db.added[0].trace_id == trace
    assert service.calls == []
    assert b"content-disposition" not in {name for name, _value in response_headers}


@pytest.mark.parametrize(
    ("route", "path", "query"),
    [
        (
            "export",
            "/api/v1/admin/exports/customer-data",
            "tenant_id=00000000-0000-4000-8000-000000000099&destination=other",
        ),
        (
            "usage",
            "/api/v1/admin/reports/usage-evidence",
            "period_start=2028-02-01T00%3A00%3A00Z&period_end=2028-03-01T00%3A00%3A00Z"
            "&tenant_id=00000000-0000-4000-8000-000000000099&deployment_id="
            "00000000-0000-4000-8000-000000000098",
        ),
    ],
)
def test_artifact_http_ignores_caller_scope_selectors_and_uses_authenticated_tenant(
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    path: str,
    query: str,
) -> None:
    monkeypatch.setattr(main_module, "get_settings", settings)
    identity = context(roles=["TENANT_ADMIN"])
    service = RecordingService(artifact=artifact())
    db = RecordingDB()
    headers = [(b"authorization", b"Bearer ignored-by-test-override")]
    if route == "export":
        headers.append((b"x-aibox-reauth-intent", provide_export_proof(identity, db).encode()))

    status_code, response_headers, _body = _call_http(
        path=path,
        query=query,
        headers=headers,
        overrides=_dependency_overrides(
            identity=identity,
            db=db,
            service=service,
            route=route,
        ),
    )

    assert status_code == 200
    assert b"content-disposition" in {name for name, _value in response_headers}
    assert len(service.calls) == 1
    assert service.calls[0]["tenant_id"] == identity.tenant.tenant_id
    assert {"tenant_id", "deployment_id", "destination"}.isdisjoint(
        set(service.calls[0]) - {"tenant_id"}
    )


@pytest.mark.parametrize(
    ("route", "prefix"),
    [
        ("export", "customer_data_export"),
        ("usage", "usage_evidence"),
    ],
)
def test_non_admin_is_denied_before_service_or_content_reads(route: str, prefix: str) -> None:
    identity = context(roles=["MEMBER"])
    service = RecordingService(artifact=artifact())
    db = RecordingDB()

    with pytest.raises(HTTPException) as exc_info:
        if route == "export":
            main_module.export_customer_data(context=identity, db=db, service=service)
        else:
            main_module.generate_usage_evidence(
                period_start=NOW,
                period_end=NOW,
                context=identity,
                db=db,
                service=service,
            )

    assert exc_info.value.status_code == 403
    assert service.calls == []
    assert db.commits == 1
    event = db.added[0]
    assert isinstance(event, Event)
    assert event.event_type == f"{prefix}.denied"
    assert event.deployment_id is None
    assert event.payload == {"operation": prefix, "result": "DENIED"}


def test_verified_customer_export_creates_atomic_evidence_and_bounded_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main_module, "get_settings", settings)
    identity = context(roles=["TENANT_ADMIN"])
    expected = artifact()
    service = RecordingService(artifact=expected)
    db = RecordingDB()
    intent = provide_export_proof(identity, db)
    response = main_module.export_customer_data(
        context=identity, db=db, service=service, reauth_intent=intent,
    )

    assert response.headers["content-length"] == str(expected.size_bytes)
    assert db.commits == 1
    evidence = next(value for value in db.added if isinstance(value, ComplianceEvidenceRecord))
    event = next(value for value in db.added if isinstance(value, Event))
    assert evidence.evidence_type == "CUSTOMER_DATA_EXPORT"
    assert evidence.artifact_sha256 == expected.sha256
    assert evidence.source_commit_sha == SHA
    assert event.event_type == "customer_data_export.generated"
    assert set(event.payload) == {
        "operation", "result", "artifact_id", "evidence_record_id",
        "source_commit_sha", "release_version",
        "reauth_intent_id",
    }
    assert event.payload["reauth_intent_id"] == intent
    rendered = str(event.payload).lower()
    for forbidden in ("filename", "storage_key", "secret", "content", "path"):
        assert forbidden not in rendered


def test_evidence_commit_failure_closes_artifact_and_returns_no_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main_module, "get_settings", settings)
    identity = context(roles=["TENANT_ADMIN"])
    expected = artifact()
    service = RecordingService(artifact=expected)
    db = RecordingDB(fail_commit=True)
    intent = provide_export_proof(identity, db)

    with pytest.raises(HTTPException) as exc_info:
        main_module.export_customer_data(
            context=identity, db=db, service=service, reauth_intent=intent,
        )

    assert exc_info.value.status_code == 503
    assert expected.stream.closed
    assert db.rollbacks >= 1
