#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import uuid

from fastapi import HTTPException

from app.auth import ExternalIdentity
from app.config import get_settings
from app.context_services import DeploymentContextService
from app.db import get_session_factory
from app.schemas import TenantBootstrapRequest


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value or value.strip() != value:
        raise SystemExit(f"{name}_INVALID")
    return value


def _optional_target_pair() -> tuple[uuid.UUID | None, uuid.UUID | None]:
    tenant_value = os.environ.get("AI_BOX_INITIAL_ADMIN_TENANT_ID", "")
    deployment_value = os.environ.get("AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID", "")
    if bool(tenant_value) != bool(deployment_value):
        raise SystemExit("AI_BOX_INITIAL_ADMIN_TARGET_PAIR_INVALID")
    if not tenant_value:
        return None, None
    try:
        tenant_id = uuid.UUID(tenant_value)
        deployment_id = uuid.UUID(deployment_value)
    except ValueError as exc:
        raise SystemExit("AI_BOX_INITIAL_ADMIN_TARGET_PAIR_INVALID") from exc
    if str(tenant_id) != tenant_value or str(deployment_id) != deployment_value:
        raise SystemExit("AI_BOX_INITIAL_ADMIN_TARGET_PAIR_INVALID")
    return tenant_id, deployment_id


def main() -> int:
    settings = get_settings()
    target_tenant_id, target_deployment_id = _optional_target_pair()
    payload = TenantBootstrapRequest(
        tenant_name=_required("AI_BOX_INITIAL_ADMIN_TENANT_NAME"),
        admin_display_name=_required("AI_BOX_INITIAL_ADMIN_DISPLAY_NAME"),
        deployment_mode=settings.deployment_mode,
    )
    identity = ExternalIdentity(
        provider="KEYCLOAK",
        issuer=settings.keycloak_issuer,
        subject=_required("AI_BOX_INITIAL_ADMIN_PROVIDER_SUBJECT"),
        username=_required("AI_BOX_INITIAL_ADMIN_USERNAME"),
        email=os.environ.get("AI_BOX_INITIAL_ADMIN_EMAIL") or None,
        assurance="STANDARD",
    )
    with get_session_factory()() as db:
        try:
            result = DeploymentContextService.provision_initial_admin(
                db,
                payload=payload,
                external_identity=identity,
                configured_deployment_mode=settings.deployment_mode,
                deployment_environment=settings.deployment_environment,
                app_version=settings.app_version,
                target_tenant_id=target_tenant_id,
                target_deployment_id=target_deployment_id,
            )
        except HTTPException as exc:
            db.rollback()
            raise SystemExit(f"INITIAL_ADMIN_PROVISIONING_REJECTED:{exc.detail}") from exc
    print(
        json.dumps(
            {
                "status": "READY",
                "tenant_id": str(result.tenant.tenant_id),
                "deployment_id": str(result.deployment.deployment_id),
                "user_id": str(result.user.user_id),
                "membership_id": str(result.membership.membership_id),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
