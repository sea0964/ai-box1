#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_session_factory
from app.config import _canonical_issuer
from app.models import (
    Deployment,
    IdentityLink,
    MembershipRole,
    Role,
    Tenant,
    TenantMembership,
    User,
)


RESTORE_IDENTITY_PURPOSE = "isolated_restore_test"


class RestoreIdentitySetupError(RuntimeError):
    """The declared restore-test identity cannot be reconciled safely."""


def _one_or_error(rows: list, error: str):
    if len(rows) != 1:
        raise RestoreIdentitySetupError(error)
    return rows[0]


def _result(
    *, user: User, membership: TenantMembership, identity_link: IdentityLink, created: bool
) -> dict[str, object]:
    return {
        "created": created,
        "identity_link_id": str(identity_link.identity_link_id),
        "issuer": identity_link.issuer,
        "membership_id": str(membership.membership_id),
        "provider_subject": identity_link.provider_subject,
        "status": "PASS",
        "user_id": str(user.user_id),
    }


def reconcile_restore_test_identity(
    db: Session,
    *,
    tenant_id: UUID,
    deployment_id: UUID,
    issuer: str,
    provider_subject: str,
) -> dict[str, object]:
    issuer = issuer.strip()
    provider_subject = provider_subject.strip()
    try:
        _canonical_issuer(issuer, environment="TEST")
    except ValueError as exc:
        raise RestoreIdentitySetupError("restore_identity_issuer_invalid") from exc
    if urlsplit(issuer).path != "/realms/aibox":
        raise RestoreIdentitySetupError("restore_identity_issuer_invalid")
    if not provider_subject:
        raise RestoreIdentitySetupError("restore_identity_subject_invalid")

    tenant = db.scalar(
        select(Tenant).where(Tenant.tenant_id == tenant_id).with_for_update()
    )
    if tenant is None or tenant.status != "ACTIVE":
        raise RestoreIdentitySetupError("restore_identity_tenant_not_active")

    deployment = db.scalar(
        select(Deployment)
        .where(
            Deployment.tenant_id == tenant_id,
            Deployment.deployment_id == deployment_id,
        )
        .with_for_update()
    )
    if deployment is None:
        raise RestoreIdentitySetupError("restore_identity_deployment_not_found")
    if (
        deployment.deployment_mode != "CUSTOMER_OWNED_CLOUD_PRIVATE"
        or deployment.environment != "DEVELOPMENT"
        or deployment.lifecycle_status != "ACTIVE"
    ):
        raise RestoreIdentitySetupError("restore_identity_deployment_boundary_invalid")

    purpose_links = list(
        db.scalars(
            select(IdentityLink)
            .join(
                TenantMembership,
                TenantMembership.user_id == IdentityLink.user_id,
            )
            .where(
                TenantMembership.tenant_id == tenant_id,
                IdentityLink.provider == "KEYCLOAK",
                IdentityLink.metadata_json == {"purpose": RESTORE_IDENTITY_PURPOSE},
            )
            .with_for_update(of=IdentityLink)
        )
    )
    if len(purpose_links) > 1:
        raise RestoreIdentitySetupError("restore_identity_purpose_ambiguous")

    subject_links = list(
        db.scalars(
            select(IdentityLink)
            .where(
                IdentityLink.provider == "KEYCLOAK",
                IdentityLink.provider_subject == provider_subject,
            )
            .with_for_update()
        )
    )
    if len(subject_links) > 1:
        raise RestoreIdentitySetupError("restore_identity_subject_ambiguous")

    existing_identity: tuple[User, TenantMembership, IdentityLink] | None = None
    if purpose_links:
        identity_link = purpose_links[0]
        if (
            len(subject_links) != 1
            or subject_links[0].identity_link_id != identity_link.identity_link_id
            or identity_link.issuer != issuer
            or identity_link.provider_subject != provider_subject
        ):
            raise RestoreIdentitySetupError("restore_identity_purpose_conflict")
        if (
            identity_link.status != "ACTIVE"
            or identity_link.metadata_json != {"purpose": RESTORE_IDENTITY_PURPOSE}
        ):
            raise RestoreIdentitySetupError("restore_identity_existing_link_invalid")
        user = db.scalar(
            select(User).where(User.user_id == identity_link.user_id).with_for_update()
        )
        if (
            user is None
            or user.status != "ACTIVE"
            or user.primary_display_name != "Restore Test Service"
        ):
            raise RestoreIdentitySetupError("restore_identity_existing_user_invalid")

        memberships = list(
            db.scalars(
                select(TenantMembership)
                .where(TenantMembership.user_id == user.user_id)
                .with_for_update()
            )
        )
        membership = _one_or_error(
            memberships, "restore_identity_existing_membership_ambiguous"
        )
        if membership.tenant_id != tenant_id or membership.membership_status != "ACTIVE":
            raise RestoreIdentitySetupError("restore_identity_existing_membership_invalid")

        existing_identity = (user, membership, identity_link)
    elif subject_links:
        raise RestoreIdentitySetupError("restore_identity_subject_conflict")

    # Inspect the role only after rejecting identity conflicts.  The exact
    # tenant row lock above serializes this one bounded role-zero bootstrap.
    tenant_admin_roles = list(
        db.scalars(
            select(Role)
            .where(
                Role.tenant_id == tenant_id,
                Role.name == "TENANT_ADMIN",
            )
            .with_for_update()
        )
    )

    if existing_identity is not None:
        user, membership, identity_link = existing_identity
        tenant_admin_role = _one_or_error(
            tenant_admin_roles, "restore_identity_tenant_admin_role_ambiguous"
        )
        if tenant_admin_role.status != "ACTIVE":
            raise RestoreIdentitySetupError("restore_identity_tenant_admin_role_inactive")

        role_mappings = list(
            db.scalars(
                select(MembershipRole).where(
                    MembershipRole.tenant_id == tenant_id,
                    MembershipRole.membership_id == membership.membership_id,
                )
            )
        )
        role_mapping = _one_or_error(
            role_mappings, "restore_identity_existing_role_mapping_ambiguous"
        )
        if role_mapping.role_id != tenant_admin_role.role_id:
            raise RestoreIdentitySetupError("restore_identity_existing_role_mapping_invalid")
        return _result(
            user=user,
            membership=membership,
            identity_link=identity_link,
            created=False,
        )

    if len(tenant_admin_roles) > 1:
        raise RestoreIdentitySetupError("restore_identity_tenant_admin_role_ambiguous")
    if tenant_admin_roles:
        tenant_admin_role = tenant_admin_roles[0]
        if tenant_admin_role.status != "ACTIVE":
            raise RestoreIdentitySetupError("restore_identity_tenant_admin_role_inactive")
    else:
        tenant_admin_role = Role(
            tenant_id=tenant_id,
            name="TENANT_ADMIN",
            status="ACTIVE",
        )
        db.add(tenant_admin_role)
        db.flush()

    user = User(primary_display_name="Restore Test Service", status="ACTIVE")
    db.add(user)
    db.flush()
    membership = TenantMembership(
        tenant_id=tenant_id,
        user_id=user.user_id,
        membership_status="ACTIVE",
    )
    db.add(membership)
    db.flush()
    role_mapping = MembershipRole(
        tenant_id=tenant_id,
        membership_id=membership.membership_id,
        role_id=tenant_admin_role.role_id,
    )
    identity_link = IdentityLink(
        user_id=user.user_id,
        provider="KEYCLOAK",
        issuer=issuer,
        provider_subject=provider_subject,
        assurance_capability="STANDARD",
        status="ACTIVE",
        metadata_json={"purpose": RESTORE_IDENTITY_PURPOSE},
    )
    db.add_all([role_mapping, identity_link])
    db.flush()
    return _result(
        user=user,
        membership=membership,
        identity_link=identity_link,
        created=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant-id", type=UUID, required=True)
    parser.add_argument("--deployment-id", type=UUID, required=True)
    parser.add_argument("--issuer", required=True)
    parser.add_argument("--provider-subject", required=True)
    args = parser.parse_args()

    session_factory = get_session_factory()
    with session_factory() as db:
        try:
            result = reconcile_restore_test_identity(
                db,
                tenant_id=args.tenant_id,
                deployment_id=args.deployment_id,
                issuer=args.issuer,
                provider_subject=args.provider_subject,
            )
            db.commit()
        except RestoreIdentitySetupError as exc:
            db.rollback()
            print(f"AI_BOX_RESTORE_IDENTITY:FAIL:{exc}", file=sys.stderr)
            return 2
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
