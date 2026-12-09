from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.models import Event, TenantMembership, User


class SecurityEventItem(BaseModel):
    event_id: UUID
    user_id: UUID | None
    user_display_name: str | None
    channel: str
    occurred_at: datetime
    resource_class: str
    requested_scope: str
    sensitivity: str
    decision: Literal["DENIED"] = "DENIED"
    count: Literal[1] = 1
    severity: str
    trace_id: UUID | None


class SecurityEventView(BaseModel):
    events: list[SecurityEventItem]
    has_more: bool


def _known(value: object, allowed: set[str]) -> str:
    return value if isinstance(value, str) and value in allowed else "UNKNOWN"


def _trace(value: object) -> UUID | None:
    try:
        return UUID(str(value)) if value else None
    except (ValueError, TypeError):
        return None


class SecurityEventViewService:
    @staticmethod
    def read(db: Session, *, tenant_id: UUID, limit: int = 50) -> SecurityEventView:
        if not 1 <= limit <= 100:
            raise ValueError("Security event page size must be between 1 and 100")
        # A foreign actor reference must never expose another tenant's user name.
        rows = db.execute(
            select(Event, User.user_id, User.primary_display_name)
            .outerjoin(TenantMembership, and_(
                TenantMembership.tenant_id == Event.tenant_id,
                TenantMembership.user_id == Event.actor_id,
                Event.actor_type == "USER",
            ))
            .outerjoin(User, User.user_id == TenantMembership.user_id)
            .where(Event.tenant_id == tenant_id, Event.event_type == "permission.denied")
            .order_by(Event.occurred_at.desc(), Event.event_id.desc())
            .limit(limit + 1)
        ).all()
        items = []
        for event, user_id, display_name in rows[:limit]:
            payload = event.payload if isinstance(event.payload, dict) else {}
            items.append(SecurityEventItem(
                event_id=event.event_id, user_id=user_id, user_display_name=display_name,
                occurred_at=event.occurred_at,
                channel=_known(payload.get("channel"), {"LINE", "WEB_API", "WEB", "SYSTEM"}),
                resource_class=_known(event.resource_type, {
                    "knowledge_base", "document", "document_version", "knowledge_source",
                    "security_event_view",
                }),
                requested_scope=_known(payload.get("requested_scope"), {
                    "KNOWLEDGE_QUERY", "SECURITY_EVENT_READ",
                }),
                sensitivity=_known(event.sensitivity, {"STANDARD", "CONFIDENTIAL", "RESTRICTED", "HIGH"}),
                severity=_known(event.severity, {"INFO", "WARNING", "LOW", "MEDIUM", "HIGH", "CRITICAL"}),
                trace_id=_trace(event.trace_id),
            ))
        return SecurityEventView(events=items, has_more=len(rows) > limit)
