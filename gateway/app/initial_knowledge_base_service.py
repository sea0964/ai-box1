"""First knowledge-base provisioning for an exact installer target."""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Deployment, KnowledgeBase, Tenant


@dataclass(frozen=True)
class InitialKnowledgeBaseResult:
    mode: str
    knowledge_base_id: UUID


def provision_initial_knowledge_base(
    db: Session, *, tenant_id: UUID, deployment_id: UUID,
    configured_deployment_mode: str, deployment_environment: str,
) -> InitialKnowledgeBaseResult:
    """Caller owns commit/rollback; only a genuinely empty tenant is created."""
    invalid = "INITIAL_KNOWLEDGE_BASE_TARGET_INVALID"
    if not isinstance(tenant_id, UUID) or not isinstance(deployment_id, UUID):
        raise ValueError(invalid)
    tenant = db.scalar(select(Tenant).where(Tenant.tenant_id == tenant_id).with_for_update())
    if tenant is None or tenant.status != "ACTIVE":
        raise ValueError(invalid)
    deployment = db.scalar(select(Deployment).where(
        Deployment.deployment_id == deployment_id,
        Deployment.tenant_id == tenant_id,
    ).with_for_update())
    if (deployment is None or deployment.lifecycle_status != "ACTIVE"
            or deployment.deployment_mode != configured_deployment_mode
            or deployment.environment != deployment_environment):
        raise ValueError(invalid)
    bases = list(db.scalars(select(KnowledgeBase).where(KnowledgeBase.tenant_id == tenant_id)))
    active = [base for base in bases if base.status == "ACTIVE"]
    if len(active) > 1:
        raise ValueError("INITIAL_KNOWLEDGE_BASE_ACTIVE_AMBIGUOUS")
    if active:
        return InitialKnowledgeBaseResult("REUSED", active[0].knowledge_base_id)
    if bases:
        raise ValueError("INITIAL_KNOWLEDGE_BASE_HISTORICAL_STATE_PRESENT")
    base = KnowledgeBase(tenant_id=tenant_id, name="Enterprise Knowledge",
                         status="ACTIVE", default_acl_scope="PRIVATE_TO_CREATOR")
    db.add(base)
    db.flush()
    return InitialKnowledgeBaseResult("CREATED", base.knowledge_base_id)
