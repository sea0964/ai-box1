#!/usr/bin/env python3
"""Provision the initial Product knowledge base for the saved installer target."""
from __future__ import annotations

import json
import os
import sys
import uuid

from app.config import get_settings
from app.db import get_session_factory
from app.initial_knowledge_base_service import provision_initial_knowledge_base

SAFE_CODES = frozenset({
    "INITIAL_KNOWLEDGE_BASE_TARGET_INVALID",
    "INITIAL_KNOWLEDGE_BASE_ACTIVE_AMBIGUOUS",
    "INITIAL_KNOWLEDGE_BASE_HISTORICAL_STATE_PRESENT",
})


def required_uuid(name: str) -> uuid.UUID:
    value = os.environ.get(name, "")
    try:
        identifier = uuid.UUID(value)
    except ValueError:
        raise ValueError("INITIAL_KNOWLEDGE_BASE_TARGET_INVALID") from None
    if str(identifier) != value:
        raise ValueError("INITIAL_KNOWLEDGE_BASE_TARGET_INVALID")
    return identifier


def main() -> int:
    try:
        tenant_id = required_uuid("AI_BOX_INITIAL_ADMIN_TENANT_ID")
        deployment_id = required_uuid("AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID")
        settings = get_settings()
        with get_session_factory()() as db:
            try:
                result = provision_initial_knowledge_base(
                    db, tenant_id=tenant_id, deployment_id=deployment_id,
                    configured_deployment_mode=settings.deployment_mode,
                    deployment_environment=settings.deployment_environment,
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
        print(json.dumps({
            "status": "PASS", "mode": result.mode,
            "tenant_id": str(tenant_id), "deployment_id": str(deployment_id),
            "knowledge_base_id": str(result.knowledge_base_id),
            "knowledge_base_status": "ACTIVE",
        }, sort_keys=True))
        return 0
    except Exception as exc:
        code = str(exc) if isinstance(exc, ValueError) and str(exc) in SAFE_CODES else "INITIAL_KNOWLEDGE_BASE_OPERATION_FAILED"
        print(f"STOP={code}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
