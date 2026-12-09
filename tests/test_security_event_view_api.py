import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

from app import main


class ViewDB:
    def __init__(self):
        self.added = []
        self.reads = 0
        self.commits = 0

    def execute(self, statement):
        self.reads += 1
        return SimpleNamespace(all=lambda: [])

    def add(self, event):
        self.added.append(event)

    def commit(self):
        self.commits += 1


def call(roles, query="", *, db=None, context=None):
    db = db if db is not None else ViewDB()
    context = context if context is not None else SimpleNamespace(
        roles=roles,
        tenant=SimpleNamespace(tenant_id=uuid4()),
        user=SimpleNamespace(user_id=uuid4()),
    )
    previous = dict(main.app.dependency_overrides)
    main.app.dependency_overrides.update({
        main.resolve_identity_context: lambda: context,
        main.get_db: lambda: db,
    })
    try:
        async def invoke():
            sent = []
            async def receive():
                return {"type": "http.request", "body": b"", "more_body": False}
            async def send(message):
                sent.append(message)
            await main.app({
                "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
                "http_version": "1.1", "method": "GET", "scheme": "https",
                "path": "/api/v1/admin/security/events",
                "raw_path": b"/api/v1/admin/security/events", "root_path": "",
                "query_string": query.removeprefix("?").encode(), "headers": [],
                "client": ("127.0.0.1", 1234), "server": ("gateway", 443),
            }, receive, send)
            code = next(m["status"] for m in sent if m["type"] == "http.response.start")
            body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
            return SimpleNamespace(status_code=code, json=lambda: json.loads(body))
        response = asyncio.run(invoke())
    finally:
        main.app.dependency_overrides.clear()
        main.app.dependency_overrides.update(previous)
    return response, db, context


def test_admin_get_records_safe_view_audit():
    response, db, context = call(["TENANT_ADMIN"])
    assert response.status_code == 200
    assert response.json() == {"events": [], "has_more": False}
    assert db.reads == 1
    assert db.commits == 1
    assert len(db.added) == 1
    event = db.added[0]
    assert event.event_type == "security.event_viewed"
    assert event.tenant_id == context.tenant.tenant_id
    assert event.actor_id == context.user.user_id
    assert event.resource_type == "security_event_view"
    assert event.payload == {"result": "SUCCESS", "returned_count": 0}


def test_member_is_denied_before_read_and_audited():
    response, db, context = call(["MEMBER"])
    assert response.status_code == 403
    assert "events" not in response.json()
    assert db.reads == 0
    assert db.commits == 1
    assert len(db.added) == 1
    event = db.added[0]
    assert event.event_type == "permission.denied"
    assert event.tenant_id == context.tenant.tenant_id
    assert event.payload == {
        "result": "DENIED", "requested_scope": "SECURITY_EVENT_READ", "channel": "WEB_API",
    }


def test_limit_is_bounded_and_no_tenant_override_is_exposed():
    for query in ("?limit=0", "?limit=101"):
        response, db, _ = call(["TENANT_ADMIN"], query)
        assert response.status_code == 422
        assert db.reads == 0
    operation = main.app.openapi()["paths"]["/api/v1/admin/security/events"]["get"]
    assert {p["name"] for p in operation["parameters"]} == {"limit", "authorization"}
