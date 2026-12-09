#!/usr/bin/env python3
"""Resolve one restored deployment's existing Keycloak issuer without source env."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))

from sqlalchemy import create_engine, select  # noqa: E402
from sqlalchemy.engine import URL  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.config import _canonical_issuer  # noqa: E402
from app.models import Deployment, IdentityLink, TenantMembership, User  # noqa: E402


RESTORE_IDENTITY_PURPOSE = {"purpose": "isolated_restore_test"}


class RestoredIssuerError(RuntimeError):
    """The restored Product identity graph cannot select one trusted issuer."""


def resolve_restored_keycloak_issuer(
    db: Session, *, tenant_id: UUID, deployment_id: UUID
) -> str:
    deployment = db.scalar(
        select(Deployment).where(
            Deployment.tenant_id == tenant_id,
            Deployment.deployment_id == deployment_id,
        )
    )
    if deployment is None or deployment.lifecycle_status != "ACTIVE":
        raise RestoredIssuerError("deployment_not_active")

    links = list(
        db.scalars(
            select(IdentityLink)
            .join(TenantMembership, TenantMembership.user_id == IdentityLink.user_id)
            .join(User, User.user_id == IdentityLink.user_id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.membership_status == "ACTIVE",
                User.status == "ACTIVE",
                IdentityLink.provider == "KEYCLOAK",
                IdentityLink.status == "ACTIVE",
            )
        )
    )
    service_links = [link for link in links if link.metadata_json == RESTORE_IDENTITY_PURPOSE]
    human_issuers = {
        link.issuer for link in links if link.metadata_json != RESTORE_IDENTITY_PURPOSE
    }
    if len(service_links) != 1:
        raise RestoredIssuerError("service_identity_ambiguous")
    if len(human_issuers) > 1:
        raise RestoredIssuerError("human_issuer_ambiguous")

    issuer = service_links[0].issuer
    try:
        _canonical_issuer(issuer, environment="TEST")
    except ValueError as exc:
        raise RestoredIssuerError("issuer_invalid") from exc
    if urlsplit(issuer).path != "/realms/aibox":
        raise RestoredIssuerError("issuer_realm_invalid")
    if human_issuers and human_issuers != {issuer}:
        raise RestoredIssuerError("service_issuer_mismatch")
    return issuer


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant-id", type=UUID, required=True)
    parser.add_argument("--deployment-id", type=UUID, required=True)
    args = parser.parse_args()
    try:
        database_url = URL.create(
            "postgresql+psycopg",
            username=os.environ["POSTGRES_USER"],
            password=os.environ["POSTGRES_PASSWORD"],
            host=os.environ["POSTGRES_HOST"],
            port=int(os.environ["POSTGRES_PORT"]),
            database=os.environ["POSTGRES_DB"],
        )
        engine = create_engine(database_url, pool_pre_ping=True)
        try:
            with Session(engine) as db:
                issuer = resolve_restored_keycloak_issuer(
                    db, tenant_id=args.tenant_id, deployment_id=args.deployment_id
                )
        finally:
            engine.dispose()
    except (KeyError, ValueError, RestoredIssuerError) as exc:
        print(f"RESTORED_ISSUER:FAIL:{type(exc).__name__}", file=sys.stderr)
        return 2
    print(json.dumps({"issuer": issuer}, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
