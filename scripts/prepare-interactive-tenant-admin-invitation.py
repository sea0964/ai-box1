#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from uuid import UUID

from app.config import get_settings
from app.db import get_session_factory
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore
from app.tenant_admin_enrollment_service import (
    TenantAdminEnrollmentError,
    TenantAdminEnrollmentService,
)


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value or value.strip() != value:
        raise SystemExit(f"{name}_INVALID")
    return value


def _canonical_uuid(name: str) -> UUID:
    raw = _required(name)
    try:
        value = UUID(raw)
    except ValueError as exc:
        raise SystemExit(f"{name}_INVALID") from exc
    if str(value) != raw:
        raise SystemExit(f"{name}_INVALID")
    return value


def _exclusive_envelope_fd() -> tuple[int, Path]:
    path = Path(_required("AI_BOX_ENROLLMENT_ENVELOPE_PATH"))
    if (
        not path.is_absolute()
        or path.parent != Path("/tmp")
        or not path.name.startswith("aibox-tenant-admin-enrollment-")
        or path.suffix != ".json"
    ):
        raise SystemExit("AI_BOX_ENROLLMENT_ENVELOPE_PATH_INVALID")
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), path


def main() -> int:
    settings = get_settings()
    if settings.source_commit_sha is None:
        raise SystemExit("AI_BOX_SOURCE_COMMIT_SHA_REQUIRED")

    fd, output_path = _exclusive_envelope_fd()
    try:
        service = TenantAdminEnrollmentService(
            secret_store=LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
        )
        with get_session_factory()() as db:
            invitation = service.prepare_first_interactive_admin_invitation(
                db,
                tenant_id=_canonical_uuid("AI_BOX_ENROLLMENT_TENANT_ID"),
                deployment_id=_canonical_uuid("AI_BOX_ENROLLMENT_DEPLOYMENT_ID"),
                provider_subject=_required("AI_BOX_ENROLLMENT_KEYCLOAK_SUBJECT"),
                display_name=_required("AI_BOX_ENROLLMENT_ADMIN_DISPLAY_NAME"),
                keycloak_issuer=settings.keycloak_issuer,
                configured_deployment_mode=settings.deployment_mode,
                deployment_environment=settings.deployment_environment,
                source_commit_sha=settings.source_commit_sha,
                recovery_receipt_sha256=_required(
                    "AI_BOX_ENROLLMENT_RECOVERY_RECEIPT_SHA256"
                ),
            )
        with os.fdopen(fd, "w", encoding="utf-8", closefd=True) as stream:
            fd = -1
            json.dump(
                {
                    "invitation_id": str(invitation.invitation_id),
                    "claim_token": invitation.claim_token,
                },
                stream,
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            )
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if output_path.stat().st_mode & 0o777 != 0o600:
            raise SystemExit("ENROLLMENT_ENVELOPE_MODE_INVALID")
    except TenantAdminEnrollmentError as exc:
        if fd >= 0:
            os.close(fd)
        output_path.unlink(missing_ok=True)
        raise SystemExit("ENROLLMENT_INVITATION_PREPARATION_REJECTED") from exc
    except BaseException:
        if fd >= 0:
            os.close(fd)
        output_path.unlink(missing_ok=True)
        raise

    print("ENROLLMENT_INVITATION_PREPARED=PASS")
    print(
        "PREEXISTING_IDENTITY_GRAPH_SHA256="
        f"{invitation.preexisting_identity_graph_sha256}"
    )
    print(f"ENROLLMENT_EXPIRES_AT={invitation.expires_at.isoformat()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
