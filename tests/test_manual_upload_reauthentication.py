"""PM79 real DELETE route/service with memory persistence/queue boundaries."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app import main
from app.models import Document, Event

STAMP = datetime(2028, 3, 1, tzinfo=timezone.utc)
AUTH = int(STAMP.timestamp()) + 1


def identity(auth_time=AUTH, issued_at=AUTH):
    return SimpleNamespace(tenant=SimpleNamespace(tenant_id=uuid4()),
        user=SimpleNamespace(user_id=uuid4()), membership=SimpleNamespace(membership_id=uuid4()),
        roles=[], external_identity=SimpleNamespace(auth_time=auth_time, issued_at=issued_at))


class MemoryDB:
    def __init__(self, who, *, lifecycle="ACTIVE", fail_commit=False):
        self.document = SimpleNamespace(tenant_id=who.tenant.tenant_id,
            knowledge_base_id=uuid4(), document_id=uuid4(),
            created_by_membership_id=who.membership.membership_id,
            lifecycle_status=lifecycle, active_document_version_id=uuid4())
        self.original = deepcopy(self.document.__dict__)
        self.active = who.membership.membership_id
        self.missing_document = False
        self.intent = None
        self.consumed = None
        self.upload = SimpleNamespace(retention_until=None)
        self.added = []
        self.commits = self.rollbacks = 0
        self.fail_commit = fail_commit
        self.queue = []
        self.fail_enqueue = False
        self.queries = []

    def execute(self, statement):
        return SimpleNamespace(scalar_one_or_none=lambda: self.active)

    def scalar(self, statement):
        self.queries.append(statement)
        if statement.column_descriptions[0]["entity"] is Document:
            return None if self.missing_document else self.document
        return self.intent if "document.cleanup_denied" in statement.compile().params.values() else self.consumed

    def scalars(self, statement):
        return [self.upload]

    def add(self, row):
        self.added.append(row)

    def commit(self):
        if self.fail_commit:
            raise RuntimeError("test transaction failure")
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1
        self.document.__dict__.update(self.original)
        self.queue.clear()

    def enqueue_document_cleanup(self, payload):
        if self.fail_enqueue:
            raise RuntimeError("test queue failure")
        self.queue.append(payload)
        return True


def intent_for(who, db):
    doc = db.document
    return Event(event_id=uuid4(), occurred_at=STAMP, tenant_id=who.tenant.tenant_id,
        actor_id=who.user.user_id, actor_type="USER", source="gateway.manual_upload_cleanup",
        event_type="document.cleanup_denied", resource_type="document", resource_id=str(doc.document_id),
        payload={"operation":"document_cleanup", "result":"DENIED",
                 "safe_reason_code":"REAUTHENTICATION_REQUIRED",
                 "membership_id":str(who.membership.membership_id),
                 "knowledge_base_id":str(doc.knowledge_base_id), "document_id":str(doc.document_id)})


def invoke(who, db, header=None):
    sent = []
    async def call():
        async def receive():
            return {"type":"http.request", "body":b"", "more_body":False}
        async def send(message):
            sent.append(message)
        original = dict(main.app.dependency_overrides)
        main.app.dependency_overrides.update({main.resolve_identity_context:lambda:who,
            main.get_db:lambda:db, main.get_background_job_dispatcher:lambda:db})
        path = f"/api/v1/knowledge-bases/{db.document.knowledge_base_id}/documents/{db.document.document_id}"
        try:
            await main.app({"type":"http", "asgi":{"version":"3.0","spec_version":"2.4"},
                "http_version":"1.1", "method":"DELETE", "scheme":"https", "path":path,
                "raw_path":path.encode(), "query_string":b"", "root_path":"",
                "headers":[] if header is None else [(b"x-aibox-reauth-intent",str(header).encode())],
                "client":("127.0.0.1",12345), "server":("gateway",443)},receive,send)
        finally:
            main.app.dependency_overrides.clear(); main.app.dependency_overrides.update(original)
    asyncio.run(call())
    start = next(m for m in sent if m["type"]=="http.response.start")
    return start["status"], dict(start["headers"]), b"".join(m.get("body",b"") for m in sent if m["type"]=="http.response.body")


def assert_no_delete(db):
    assert db.document.lifecycle_status == "ACTIVE"
    assert db.document.active_document_version_id == db.original["active_document_version_id"]
    assert db.queue == []
    assert all(e.event_type != "document.cleanup_requested" for e in db.added)


def test_missing_proof_challenges_before_destructive_transition():
    who = identity(None,None); db = MemoryDB(who)
    status, headers, body = invoke(who,db)
    assert status == 403
    assert b"document_cleanup_reauth_required" in body
    intent = UUID(headers[b"x-aibox-reauth-intent"].decode())
    assert_no_delete(db)
    assert db.commits == 1
    assert len(db.added) == 1
    event = db.added[0]
    assert event.event_id == intent
    assert event.payload == intent_for(who,db).payload
    assert event.resource_id == str(db.document.document_id)


@pytest.mark.parametrize("auth,iat",[(None,AUTH),(True,AUTH),(str(AUTH),AUTH),(-1,AUTH),
    (AUTH,None),(AUTH,True),(AUTH,str(AUTH)),(AUTH,-1),(AUTH+1,AUTH),(AUTH-1,AUTH)])
def test_invalid_signed_proof_never_deletes(auth,iat):
    who=identity(auth,iat); db=MemoryDB(who); db.intent=intent_for(who,db)
    assert invoke(who,db,db.intent.event_id)[0] == 403
    assert_no_delete(db)


@pytest.mark.parametrize("field",["tenant_id","actor_id","actor_type","resource_id",
    "resource_type","event_type","membership_id","knowledge_base_id","document_id","operation"])
def test_intent_cannot_cross_actor_or_resource(field):
    who=identity(); db=MemoryDB(who); db.intent=intent_for(who,db)
    if field in db.intent.payload:
        db.intent.payload[field]="wrong"
    else:
        setattr(db.intent,field,uuid4() if field in ("tenant_id","actor_id") else "wrong")
    assert invoke(who,db,db.intent.event_id)[0] == 403
    assert_no_delete(db)


@pytest.mark.parametrize("header",["not-a-uuid",""])
def test_malformed_intent_is_not_permission_to_delete(header):
    who=identity(); db=MemoryDB(who)
    assert invoke(who,db,header)[0] == 403
    assert_no_delete(db)


def test_same_second_microsecond_proof_fails_closed():
    who=identity(AUTH-1,AUTH); db=MemoryDB(who); db.intent=intent_for(who,db)
    db.intent.occurred_at=STAMP.replace(microsecond=1)
    assert invoke(who,db,db.intent.event_id)[0] == 403
    assert_no_delete(db)


def test_fresh_creator_success_consumes_exact_intent():
    who=identity(); db=MemoryDB(who); db.intent=intent_for(who,db)
    assert invoke(who,db,db.intent.event_id)[0] == 202
    assert db.document.lifecycle_status == "DELETING"
    assert db.document.active_document_version_id is None
    assert len(db.queue) == 1 and db.commits == 1
    requested=[e for e in db.added if e.event_type=="document.cleanup_requested"]
    assert len(requested)==1
    assert requested[0].payload["reauth_intent_id"]==str(db.intent.event_id)


def test_consumed_intent_replay_is_read_only_but_unheaded_restore_reensures():
    who=identity(); db=MemoryDB(who,lifecycle="DELETING"); db.intent=intent_for(who,db)
    db.consumed=uuid4()
    assert invoke(who,db,db.intent.event_id)[0] == 202
    assert db.queue == [] and db.added == []
    assert invoke(who,db)[0] == 202
    assert len(db.queue)==1 and db.added == []


def test_consumed_intent_with_active_document_fails_closed():
    who=identity(); db=MemoryDB(who); db.intent=intent_for(who,db); db.consumed=uuid4()
    assert invoke(who,db,db.intent.event_id)[0]==503
    assert_no_delete(db)
    assert db.rollbacks == 1


@pytest.mark.parametrize("case,status",[("inactive",404),("noncreator",404),("retention",409),("missing",404)])
def test_original_permission_and_retention_run_before_challenge(case,status):
    who=identity(None,None); db=MemoryDB(who)
    if case=="inactive": db.active=None
    if case=="noncreator": db.document.created_by_membership_id=uuid4()
    if case=="retention": db.upload.retention_until=datetime.now(timezone.utc)+timedelta(days=1)
    if case=="missing": db.missing_document=True
    result,headers,_=invoke(who,db)
    assert result==status and b"x-aibox-reauth-intent" not in headers
    assert all(e.event_type!="document.cleanup_denied" for e in db.added)
    assert db.queue==[]


@pytest.mark.parametrize("failure",["enqueue","commit"])
def test_transaction_failure_does_not_commit_consumption(failure):
    who=identity(); db=MemoryDB(who); db.intent=intent_for(who,db)
    db.fail_enqueue=failure=="enqueue"; db.fail_commit=failure=="commit"
    assert invoke(who,db,db.intent.event_id)[0]==503
    assert db.document.lifecycle_status=="ACTIVE"
    assert db.queue==[] and db.commits==0 and db.rollbacks==1


def test_challenge_persistence_failure_never_releases_intent():
    who=identity(None,None); db=MemoryDB(who,fail_commit=True)
    status,headers,_=invoke(who,db)
    assert status==503 and b"x-aibox-reauth-intent" not in headers
    assert_no_delete(db)


def test_deleted_terminal_retry_is_read_only():
    who=identity(None,None); db=MemoryDB(who,lifecycle="DELETED")
    assert invoke(who,db,"malformed")[0]==202
    assert db.queue==[] and db.added==[] and db.commits==0
