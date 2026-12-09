"""Plan-Item: V1-INTEGRATED-DELIVERY; disposable PG only, not deployment acceptance."""
import os
from copy import deepcopy
from datetime import datetime, timezone
from uuid import UUID, uuid4
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

if os.environ.get("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip("explicit isolated PostgreSQL required", allow_module_level=True)
if os.environ.get("POSTGRES_DB") != "aibox_security67":
    pytest.skip("requires the dedicated aibox_security67 PostgreSQL", allow_module_level=True)

from app.models import Base, Department, Deployment, Event, Instance, Tenant, TenantMembership, User
from app.security_event_view_service import SecurityEventViewService


@pytest.fixture(scope="module")
def engine():
    assert os.environ.get("POSTGRES_DB") == "aibox_security67"
    value = create_engine(URL.create(
        "postgresql+psycopg", username="aibox_security67",
        password=os.environ["POSTGRES_PASSWORD"], host="127.0.0.1",
        port=int(os.environ["POSTGRES_PORT"]), database="aibox_security67",
    ))
    with value.connect() as db:
        assert db.scalar(text("select current_database()")) == "aibox_security67"
    Base.metadata.create_all(value, tables=[m.__table__ for m in (
        Tenant, Deployment, Instance, User, Department, TenantMembership, Event,
    )])
    yield value
    value.dispose()


def seed(db):
    a, b, ua, ub = [uuid4() for _ in range(4)]
    db.add_all([Tenant(tenant_id=a, name="Fixture A"), Tenant(tenant_id=b, name="Fixture B"),
                User(user_id=ua, primary_display_name="同租戶使用者"),
                User(user_id=ub, primary_display_name="FOREIGN-NAME")])
    db.flush()
    db.add_all([TenantMembership(tenant_id=a, user_id=ua), TenantMembership(tenant_id=b, user_id=ub)])
    db.flush()
    now = datetime(2026, 10, 1, tzinfo=timezone.utc)
    common = dict(event_type="permission.denied", occurred_at=now, actor_type="USER",
                  resource_type="knowledge_base", resource_id="PROTECTED-RESOURCE",
                  sensitivity="STANDARD", severity="INFO", summary="PROTECTED-SUMMARY",
                  payload={"channel": "LINE", "requested_scope": "KNOWLEDGE_QUERY",
                           "query": "PROTECTED-QUERY", "document_title": "PROTECTED-TITLE"})
    first = Event(event_id=UUID(int=10), tenant_id=a, actor_id=ua, trace_id=str(uuid4()), **common)
    second = Event(event_id=UUID(int=20), tenant_id=a, actor_id=ub, trace_id="PROTECTED-TRACE", **common)
    # Per-test IDs remain unique without affecting the deterministic tie ordering.
    first.event_id, second.event_id = uuid4(), uuid4()
    db.add_all([first, second, Event(tenant_id=b, actor_id=ub, **common),
                Event(tenant_id=a, event_type="security.event_viewed", payload={})])
    db.commit()
    return a, b, first, second


def test_tenant_projection_stable_order_safe_actor_and_original_unchanged(engine):
    with Session(engine) as db:
        a, b, first, second = seed(db)
        original = deepcopy(first.payload)
        result = SecurityEventViewService.read(db, tenant_id=a)
        assert len(result.events) == 2
        assert [e.event_id for e in result.events] == sorted([first.event_id, second.event_id], reverse=True)
        assert all(e.count == 1 and e.decision == "DENIED" for e in result.events)
        visible = next(e for e in result.events if e.event_id == first.event_id)
        assert visible.user_id == first.actor_id
        assert visible.user_display_name == "同租戶使用者"
        foreign = next(e for e in result.events if e.event_id == second.event_id)
        assert foreign.user_id is None and foreign.user_display_name is None and foreign.trace_id is None
        output = result.model_dump_json()
        assert "PROTECTED" not in output and "FOREIGN-NAME" not in output
        for forbidden in ("resource_id", "payload", "summary", "query", "document_title", "citation"):
            assert forbidden not in output
        assert len(SecurityEventViewService.read(db, tenant_id=b).events) == 1
        db.expire_all()
        assert db.get(Event, first.event_id).payload == original
        assert db.get(Event, first.event_id).resource_id == "PROTECTED-RESOURCE"


def test_page_limit_and_unknown_payload_never_echo_raw_text(engine):
    with Session(engine) as db:
        a, _, first, _ = seed(db)
        first.payload = {"channel": "PROTECTED-CHANNEL", "requested_scope": "PROTECTED-SCOPE"}
        db.commit()
        page = SecurityEventViewService.read(db, tenant_id=a, limit=1)
        assert len(page.events) == 1 and page.has_more
        item = next(e for e in SecurityEventViewService.read(db, tenant_id=a).events if e.event_id == first.event_id)
        assert item.channel == "UNKNOWN" and item.requested_scope == "UNKNOWN"
        assert "PROTECTED" not in item.model_dump_json()
        with pytest.raises(ValueError):
            SecurityEventViewService.read(db, tenant_id=a, limit=101)


def test_real_api_transaction_persists_one_access_audit_and_denial(engine):
    from test_security_event_view_api import call
    with Session(engine) as db:
        a, _, first, _ = seed(db)
        context = SimpleNamespace(roles=["TENANT_ADMIN"],
            tenant=SimpleNamespace(tenant_id=a), user=SimpleNamespace(user_id=first.actor_id))
        response, _, _ = call(context.roles, db=db, context=context)
        assert response.status_code == 200
        assert len(response.json()["events"]) == 2
        assert "PROTECTED" not in str(response.json())
        audits = db.scalars(select(Event).where(Event.tenant_id == a,
            Event.event_type == "security.event_viewed", Event.actor_id == first.actor_id)).all()
        assert len(audits) == 1
        assert audits[0].payload == {"result": "SUCCESS", "returned_count": 2}
        context.roles = ["MEMBER"]
        denied, _, _ = call(context.roles, db=db, context=context)
        assert denied.status_code == 403
        assert "events" not in denied.json()
        denials = db.scalars(select(Event).where(Event.tenant_id == a,
            Event.resource_type == "security_event_view", Event.event_type == "permission.denied")).all()
        assert len(denials) == 1
        assert denials[0].payload["requested_scope"] == "SECURITY_EVENT_READ"
        assert db.get(Event, first.event_id).payload["query"] == "PROTECTED-QUERY"
