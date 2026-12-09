#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))

from sqlalchemy import select, text, update  # noqa: E402

from app.db import get_session_factory  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.line_restore_fence import expire_pending_direct_intents  # noqa: E402
from app.models import Deployment, LineAccountLinkIntent, LineAccountLinkSession, UploadedFile  # noqa: E402
from app.original_file_store import LocalOriginalFileStore  # noqa: E402
from app.restore_probe_receipt import write_probe_receipt  # noqa: E402


def digest_file(store: LocalOriginalFileStore, storage_key: str) -> tuple[int, str]:
    size = 0
    digest = hashlib.sha256()
    with store.open(storage_key) as source:
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--original-root", type=Path, required=True)
    parser.add_argument("--expected-schema-revision", required=True)
    parser.add_argument("--expire-line-pending", action="store_true")
    parser.add_argument("--expected-tenant-id", type=UUID, required=True)
    parser.add_argument("--expected-deployment-id", type=UUID, required=True)
    parser.add_argument(
        "--expected-deployment-mode",
        choices=("CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"),
        required=True,
    )
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--restore-test-id", required=True)
    args = parser.parse_args()
    store = LocalOriginalFileStore(args.original_root)
    try:
        with get_session_factory()() as db:
            if get_settings().deployment_mode != args.expected_deployment_mode:
                raise RuntimeError("RESTORE_RUNTIME_DEPLOYMENT_MODE_MISMATCH")
            deployment = db.execute(
                select(Deployment).where(
                    Deployment.tenant_id == args.expected_tenant_id,
                    Deployment.deployment_id == args.expected_deployment_id,
                )
            ).scalars().one_or_none()
            if (
                deployment is None
                or deployment.deployment_mode != args.expected_deployment_mode
                or deployment.lifecycle_status != "ACTIVE"
            ):
                raise RuntimeError("RESTORE_PRODUCT_DEPLOYMENT_IDENTITY_MISMATCH")
            revision = db.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            if revision != args.expected_schema_revision:
                raise RuntimeError("RESTORE_SCHEMA_REVISION_MISMATCH")
            if db.execute(text("SELECT to_regnamespace('aibox_queue')")).scalar_one() is None:
                raise RuntimeError("RESTORE_PGQUEUER_SCHEMA_MISSING")
            if args.expire_line_pending:
                now = datetime.now(timezone.utc)
                db.execute(
                    update(LineAccountLinkSession)
                    .where(LineAccountLinkSession.status == "PENDING")
                    .values(status="EXPIRED", completed_at=now, updated_at=now)
                )
                expire_pending_direct_intents(db, now=now)
                db.commit()
            elif (
                db.execute(
                    select(LineAccountLinkSession.link_session_id).where(
                        LineAccountLinkSession.status == "PENDING"
                    ).limit(1)
                ).first() is not None
                or db.execute(
                    select(LineAccountLinkIntent.intent_id).where(
                        LineAccountLinkIntent.protocol_version == "LINE_DIRECT_LINK_V3",
                        LineAccountLinkIntent.state.in_(("PENDING_DELIVERY", "PENDING_DIRECT")),
                    ).limit(1)
                ).first() is not None
            ):
                raise RuntimeError("RESTORE_LINE_PENDING_NOT_EXPIRED")
            rows = db.execute(
                select(UploadedFile).where(UploadedFile.deleted_at.is_(None))
            ).scalars()
            for row in rows:
                size, digest = digest_file(store, row.storage_key)
                if size != row.size_bytes or digest != row.sha256:
                    raise RuntimeError("RESTORE_ORIGINAL_INTEGRITY_FAILED")
        write_probe_receipt(args.receipt, args.restore_test_id, "PRODUCT_STATE")
        print("RESTORE_PRODUCT_SMOKE:PASS")
        return 0
    except Exception as exc:
        print(f"RESTORE_PRODUCT_SMOKE:FAIL:{type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
