from __future__ import annotations

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models import LineAccountLinkIntent


def expire_pending_direct_intents(db: Session, *, now: datetime) -> int:
    """Invalidate unconsumed V3 handoffs in an isolated restored Product DB."""
    result = db.execute(
        update(LineAccountLinkIntent)
        .where(
            LineAccountLinkIntent.protocol_version == "LINE_DIRECT_LINK_V3",
            LineAccountLinkIntent.state.in_(("PENDING_DELIVERY", "PENDING_DIRECT")),
        )
        .values(
            state="EXPIRED",
            reason_code="RECOVERY_REPLAY_FENCE",
            state_version=LineAccountLinkIntent.state_version + 1,
            updated_at=now,
        )
    )
    return result.rowcount
