"""Real challenge construction with capture-only persistence; not PostgreSQL proof."""
from types import SimpleNamespace
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.manual_upload_cleanup_service import (
    DocumentCleanupReauthenticationRequired, _require_reauthentication,
)


class CaptureDB:
    def __init__(self):
        self.added = []
        self.commits = 0

    def add(self, value):
        self.added.append(value)

    def commit(self):
        self.commits += 1


def test_cleanup_challenge_has_server_owned_uuid_trace():
    db = CaptureDB()
    who = SimpleNamespace(
        tenant=SimpleNamespace(tenant_id=uuid4()),
        user=SimpleNamespace(user_id=uuid4()),
        membership=SimpleNamespace(membership_id=uuid4()),
    )
    document = SimpleNamespace(document_id=uuid4(), knowledge_base_id=uuid4())
    with pytest.raises(DocumentCleanupReauthenticationRequired) as caught:
        _require_reauthentication(db, context=who, document=document, supplied_intent=None)
    event = db.added[0]
    assert event.trace_id is not None
    assert UUID(event.trace_id) == event.event_id == caught.value.intent_id
    assert db.commits == 1


def test_cleanup_challenge_response_matches_persisted_trace(monkeypatch):
    from app import main

    intent_id = uuid4()

    def challenge(*args, **kwargs):
        raise DocumentCleanupReauthenticationRequired(intent_id)

    monkeypatch.setattr(main.ManualUploadCleanupService, "request", staticmethod(challenge))
    with pytest.raises(HTTPException) as caught:
        main.delete_manual_upload_document(
            knowledge_base_id=uuid4(), document_id=uuid4(), context=SimpleNamespace(),
            db=SimpleNamespace(), dispatcher=SimpleNamespace(),
        )
    assert caught.value.status_code == 403
    assert caught.value.headers["X-Trace-ID"] == str(intent_id)
    assert caught.value.headers["X-AIBox-Reauth-Intent"] == str(intent_id)


def test_cleanup_request_keeps_validated_intent_trace_without_changing_queue(monkeypatch):
    from app import manual_upload_cleanup_service as service
    from app.background_jobs import DocumentCleanupJobPayload
    from app.models import Event

    tenant_id, document_id, kb_id, membership_id, user_id, intent_id = [uuid4() for _ in range(6)]
    document = SimpleNamespace(
        document_id=document_id, knowledge_base_id=kb_id, created_by_membership_id=membership_id,
        lifecycle_status="ACTIVE", active_document_version_id=uuid4(),
    )
    stamp = datetime.now(timezone.utc) - timedelta(seconds=10)
    intent = Event(
        event_id=intent_id, trace_id=str(intent_id), tenant_id=tenant_id,
        actor_type="USER", actor_id=user_id, event_type="document.cleanup_denied",
        source="gateway.manual_upload_cleanup", resource_type="document", resource_id=str(document_id),
        occurred_at=stamp, payload={"operation":"document_cleanup", "result":"DENIED",
            "safe_reason_code":"REAUTHENTICATION_REQUIRED", "membership_id":str(membership_id),
            "knowledge_base_id":str(kb_id), "document_id":str(document_id)},
    )
    class DB(CaptureDB):
        def __init__(self):
            super().__init__()
            self.results = iter([document, intent, None])
        def scalar(self, statement):
            return next(self.results)
        def scalars(self, statement):
            return []
        def rollback(self):
            pass
    db = DB()
    monkeypatch.setattr(service, "_active_context_exists", lambda *args: True)
    who = SimpleNamespace(tenant=SimpleNamespace(tenant_id=tenant_id), user=SimpleNamespace(user_id=user_id),
        membership=SimpleNamespace(membership_id=membership_id),
        external_identity=SimpleNamespace(auth_time=int(stamp.timestamp())+1, issued_at=int(stamp.timestamp())+1))
    queued = []
    result = service.ManualUploadCleanupService.request(db, context=who, knowledge_base_id=kb_id,
        document_id=document_id, dispatcher=SimpleNamespace(enqueue_document_cleanup=queued.append),
        reauth_intent_id=str(intent_id))
    assert db.added[0].trace_id == str(intent_id)
    assert result.trace_id == str(intent_id)
    assert queued == [DocumentCleanupJobPayload(tenant_id=tenant_id, document_id=document_id)]


@pytest.mark.parametrize("state", ["DELETING", "DELETED"])
def test_cleanup_http_returns_only_server_result_trace(monkeypatch, state):
    from app import main
    from fastapi import Response
    document_id, trace_id = uuid4(), uuid4()
    result = SimpleNamespace(document_id=document_id, status=state, trace_id=str(trace_id))
    monkeypatch.setattr(main.ManualUploadCleanupService, "request", staticmethod(lambda *args, **kwargs: result))
    response = Response()
    body = main.delete_manual_upload_document(knowledge_base_id=uuid4(), document_id=document_id,
        context=SimpleNamespace(), db=SimpleNamespace(), dispatcher=SimpleNamespace(),
        reauth_intent=str(uuid4()), response=response)
    assert response.headers["X-Trace-ID"] == str(trace_id)
    assert body.model_dump() == {"document_id":document_id, "status":state}


def test_real_asgi_delete_injects_response_trace_without_changing_body(monkeypatch):
    from app import main
    from app.manual_upload_cleanup_service import DocumentCleanupResult
    from test_export_usage_api import _call_http
    import json
    document_id, kb_id, trace_id = uuid4(), uuid4(), uuid4()
    monkeypatch.setattr(main.ManualUploadCleanupService, "request", staticmethod(
        lambda *args, **kwargs: DocumentCleanupResult(document_id, "DELETING", str(trace_id))))
    status, headers, body = _call_http(method="DELETE",
        path=f"/api/v1/knowledge-bases/{kb_id}/documents/{document_id}",
        headers=[(b"x-trace-id", b"untrusted-caller-value")], overrides={
            main.resolve_identity_context:lambda:SimpleNamespace(), main.get_db:lambda:SimpleNamespace(),
            main.get_background_job_dispatcher:lambda:SimpleNamespace()})
    assert status == 202
    assert dict(headers)[b"x-trace-id"].decode() == str(trace_id)
    assert json.loads(body) == {"document_id":str(document_id), "status":"DELETING"}


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_worker_result_keeps_request_trace(outcome):
    from app.background_jobs import DocumentCleanupJobPayload
    from app.document_cleanup_worker import BoundDocumentCleanupJobProcessor
    tenant_id, document_id, trace_id = [uuid4() for _ in range(3)]
    document = SimpleNamespace(lifecycle_status="DELETING", source_id=None,
                               active_document_version_id=None)
    class DB(CaptureDB):
        def __init__(self):
            super().__init__()
            self.results = iter([document, str(trace_id)])
        def scalar(self, statement):
            return next(self.results)
        def scalars(self, statement):
            return []
        def rollback(self):
            pass
    db = DB()
    @contextmanager
    def session():
        yield db
    processor = BoundDocumentCleanupJobProcessor(session_factory=session, file_store=None,
        secret_store=None, dify_base_url="https://runtime.invalid")
    payload = DocumentCleanupJobPayload(tenant_id=tenant_id, document_id=document_id)
    if outcome == "success":
        processor._finalize(payload, deleted_original_count=0)
    else:
        processor.record_terminal_failure(payload, "ORIGINAL:UNAVAILABLE")
    assert len(db.added) == 1
    assert db.added[0].trace_id == str(trace_id)
