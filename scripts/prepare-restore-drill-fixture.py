#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
from uuid import UUID

from sqlalchemy import func, select

from app.db import get_session_factory
from app.models import (
    Deployment,
    Document,
    DocumentVersion,
    IdentityLink,
    Instance,
    KnowledgeBase,
    MembershipRole,
    Role,
    Tenant,
    TenantMembership,
    UploadedFile,
    User,
)
from app.original_file_store import get_original_file_store


ORIGINAL_BYTES = b"AI Box isolated restore test original\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant-id", type=UUID, required=True)
    parser.add_argument("--deployment-id", type=UUID, required=True)
    parser.add_argument("--provider-subject", required=True)
    parser.add_argument("--human-provider-subject")
    parser.add_argument("--issuer", required=True)
    args = parser.parse_args()

    if (
        not args.provider_subject.strip()
        or not args.issuer.startswith("http://")
        or (args.human_provider_subject is not None and (
            not args.human_provider_subject.strip()
            or args.human_provider_subject == args.provider_subject
        ))
    ):
        raise SystemExit("RESTORE_FIXTURE_IDENTITY_INVALID")

    session_factory = get_session_factory()
    with session_factory() as db:
        if db.scalar(select(func.count(Tenant.tenant_id))) != 0:
            raise SystemExit("RESTORE_FIXTURE_DATABASE_NOT_EMPTY")

        tenant = Tenant(tenant_id=args.tenant_id, name="Synthetic Restore Tenant", status="ACTIVE")
        db.add(tenant)
        db.flush()
        deployment = Deployment(
            deployment_id=args.deployment_id,
            tenant_id=args.tenant_id,
            deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
            compliance_profile="STANDARD",
            environment="TEST",
            lifecycle_status="ACTIVE",
            health_status="HEALTHY",
            platform_version="0.1.0-restore-drill",
        )
        instance = Instance(
            tenant_id=args.tenant_id,
            deployment_id=args.deployment_id,
            hostname="synthetic-restore-source",
            lifecycle_status="ACTIVE",
        )
        user = User(primary_display_name="Restore Test Service", status="ACTIVE")
        role = Role(tenant_id=args.tenant_id, name="TENANT_ADMIN", status="ACTIVE")
        db.add_all([deployment, user, role])
        db.flush()
        db.add(instance)
        db.flush()

        membership = TenantMembership(
            tenant_id=args.tenant_id,
            user_id=user.user_id,
            membership_status="ACTIVE",
        )
        db.add(membership)
        db.flush()
        db.add_all(
            [
                MembershipRole(
                    tenant_id=args.tenant_id,
                    membership_id=membership.membership_id,
                    role_id=role.role_id,
                ),
                IdentityLink(
                    user_id=user.user_id,
                    provider="KEYCLOAK",
                    issuer=args.issuer,
                    provider_subject=args.provider_subject,
                    assurance_capability="STANDARD",
                    status="ACTIVE",
                    metadata_json={"purpose": "isolated_restore_test"},
                ),
            ]
        )

        human_user = None
        if args.human_provider_subject is not None:
            human_user = User(primary_display_name="Restore Test Human", status="ACTIVE")
            db.add(human_user)
            db.flush()
            human_membership = TenantMembership(
                tenant_id=args.tenant_id,
                user_id=human_user.user_id,
                membership_status="ACTIVE",
            )
            db.add(human_membership)
            db.flush()
            db.add_all(
                [
                    MembershipRole(
                        tenant_id=args.tenant_id,
                        membership_id=human_membership.membership_id,
                        role_id=role.role_id,
                    ),
                    IdentityLink(
                        user_id=human_user.user_id,
                        provider="KEYCLOAK",
                        issuer=args.issuer,
                        provider_subject=args.human_provider_subject,
                        assurance_capability="STANDARD",
                        status="ACTIVE",
                        metadata_json={"purpose": "synthetic_restore_human"},
                    ),
                ]
            )

        knowledge_base = KnowledgeBase(
            tenant_id=args.tenant_id,
            name="Restore Test Knowledge",
            status="ACTIVE",
            default_acl_scope="PRIVATE_TO_CREATOR",
        )
        db.add(knowledge_base)
        db.flush()
        document = Document(
            tenant_id=args.tenant_id,
            knowledge_base_id=knowledge_base.knowledge_base_id,
            title="restore-evidence.txt",
            lifecycle_status="ACTIVE",
            created_by_membership_id=membership.membership_id,
        )
        db.add(document)
        db.flush()
        version = DocumentVersion(
            document_id=document.document_id,
            version_number=1,
            content_hash=hashlib.sha256(ORIGINAL_BYTES).hexdigest(),
            readiness_status="READY",
        )
        db.add(version)
        db.flush()
        document.active_document_version_id = version.document_version_id
        storage_key = f"restore-drill/{args.tenant_id}/{version.document_version_id}/restore-evidence.txt"
        stored = get_original_file_store().store(storage_key, io.BytesIO(ORIGINAL_BYTES), 1024)
        db.add(
            UploadedFile(
                tenant_id=args.tenant_id,
                document_id=document.document_id,
                document_version_id=version.document_version_id,
                storage_key=storage_key,
                original_filename="restore-evidence.txt",
                mime_type="text/plain",
                size_bytes=stored.size_bytes,
                sha256=stored.sha256,
            )
        )
        db.commit()

    print(
        json.dumps(
            {
                "deployment_id": str(args.deployment_id),
                "human_user_id": str(human_user.user_id) if human_user else None,
                "knowledge_base_id": str(knowledge_base.knowledge_base_id),
                "original_sha256": hashlib.sha256(ORIGINAL_BYTES).hexdigest(),
                "status": "PASS",
                "tenant_id": str(args.tenant_id),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
