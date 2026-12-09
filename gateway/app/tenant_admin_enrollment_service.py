from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.auth import ExternalIdentity
from app.models import (
    Deployment,
    Event,
    IdentityLink,
    MembershipRole,
    Role,
    Tenant,
    TenantMembership,
    User,
    secret_records,
)
from app.secret_store import SecretStore


INVITE_SECRET_TYPE = "INTERACTIVE_TENANT_ADMIN_ENROLLMENT_INVITE"
PURPOSE = "interactive_tenant_admin_v1"
ROLE = "TENANT_ADMIN"
PROVIDER = "KEYCLOAK"
INVITE_TTL_SECONDS = 900

_SOURCE_COMMIT_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


class TenantAdminEnrollmentError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("Tenant Admin enrollment failed.")


@dataclass(frozen=True)
class PreparedTenantAdminInvitation:
    invitation_id: UUID
    claim_token: str
    expires_at: datetime
    preexisting_identity_graph_sha256: str


@dataclass(frozen=True)
class TenantAdminEnrollmentResult:
    status: str = "ENROLLED"


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise TenantAdminEnrollmentError("INVALID_TRUSTED_TIME")
    return value.astimezone(timezone.utc)


def _timestamp(value: datetime) -> str:
    return _utc(value).isoformat().replace("+00:00", "Z")


def _canonical_scalar(value: object) -> object:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return _timestamp(value)
    return value


def _identity_graph_sha256(db: Session) -> str:
    rows: list[dict[str, object]] = []
    model_columns = (
        (
            "users",
            User,
            ("user_id", "primary_display_name", "status", "created_at", "updated_at"),
            User.user_id,
        ),
        (
            "tenant_memberships",
            TenantMembership,
            (
                "membership_id",
                "tenant_id",
                "user_id",
                "department_id",
                "membership_status",
                "created_at",
                "updated_at",
            ),
            TenantMembership.membership_id,
        ),
        (
            "membership_roles",
            MembershipRole,
            ("tenant_id", "membership_id", "role_id"),
            MembershipRole.membership_id,
        ),
        (
            "identity_links",
            IdentityLink,
            (
                "identity_link_id",
                "user_id",
                "provider",
                "issuer",
                "provider_subject",
                "provider_tenant_or_org_id",
                "assurance_capability",
                "status",
                "linked_at",
                "revoked_at",
                "metadata_json",
            ),
            IdentityLink.identity_link_id,
        ),
    )
    for table_name, model, fields, ordering in model_columns:
        for item in db.scalars(select(model).order_by(ordering)).all():
            rows.append(
                {
                    "table": table_name,
                    **{
                        field: _canonical_scalar(getattr(item, field))
                        for field in fields
                    },
                }
            )
    encoded = json.dumps(
        rows,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _strict_json_object(raw: str) -> dict[str, object]:
    def reject_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise TenantAdminEnrollmentError("INVITATION_PAYLOAD_INVALID")
            result[key] = value
        return result

    try:
        value = json.loads(
            raw,
            object_pairs_hook=reject_duplicates,
            parse_constant=lambda _value: (_ for _ in ()).throw(
                TenantAdminEnrollmentError("INVITATION_PAYLOAD_INVALID")
            ),
        )
    except (json.JSONDecodeError, RecursionError, TypeError, ValueError) as exc:
        raise TenantAdminEnrollmentError("INVITATION_PAYLOAD_INVALID") from exc
    if not isinstance(value, dict):
        raise TenantAdminEnrollmentError("INVITATION_PAYLOAD_INVALID")
    return value


def _parse_invitation(raw: str) -> dict[str, object]:
    value = _strict_json_object(raw)
    expected = {
        "version",
        "purpose",
        "tenant_id",
        "deployment_id",
        "issuer",
        "provider_subject",
        "display_name",
        "claim_token_sha256",
        "expires_at",
        "source_commit_sha",
        "recovery_receipt_sha256",
    }
    if set(value) != expected:
        raise TenantAdminEnrollmentError("INVITATION_PAYLOAD_INVALID")
    if value["version"] != 1 or value["purpose"] != PURPOSE:
        raise TenantAdminEnrollmentError("INVITATION_PAYLOAD_INVALID")
    string_fields = expected - {"version"}
    if any(not isinstance(value[name], str) for name in string_fields):
        raise TenantAdminEnrollmentError("INVITATION_PAYLOAD_INVALID")
    try:
        tenant_id = UUID(value["tenant_id"])
        deployment_id = UUID(value["deployment_id"])
        expires_at = datetime.fromisoformat(value["expires_at"].replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError) as exc:
        raise TenantAdminEnrollmentError("INVITATION_PAYLOAD_INVALID") from exc
    if str(tenant_id) != value["tenant_id"] or str(deployment_id) != value["deployment_id"]:
        raise TenantAdminEnrollmentError("INVITATION_PAYLOAD_INVALID")
    if (
        _SHA256.fullmatch(value["claim_token_sha256"]) is None
        or _SHA256.fullmatch(value["recovery_receipt_sha256"]) is None
        or _SOURCE_COMMIT_SHA.fullmatch(value["source_commit_sha"]) is None
        or not value["issuer"]
        or len(value["issuer"]) > 255
        or not value["provider_subject"]
        or len(value["provider_subject"]) > 255
        or not value["display_name"]
        or len(value["display_name"]) > 200
    ):
        raise TenantAdminEnrollmentError("INVITATION_PAYLOAD_INVALID")
    value["tenant_id"] = tenant_id
    value["deployment_id"] = deployment_id
    value["expires_at"] = _utc(expires_at)
    return value


class TenantAdminEnrollmentService:
    def __init__(self, *, secret_store: SecretStore) -> None:
        self._secret_store = secret_store

    @staticmethod
    def _require_prepare_baseline(
        db: Session,
        *,
        tenant_id: UUID,
        deployment_id: UUID,
        provider_subject: str,
        configured_deployment_mode: str,
        deployment_environment: str,
    ) -> tuple[Tenant, Deployment, Role]:
        if (
            configured_deployment_mode != "CUSTOMER_OWNED_CLOUD_PRIVATE"
            or deployment_environment != "DEVELOPMENT"
        ):
            raise TenantAdminEnrollmentError("DEPLOYMENT_PROFILE_REJECTED")

        tenant = db.scalar(
            select(Tenant)
            .where(Tenant.tenant_id == tenant_id, Tenant.status == "ACTIVE")
            .with_for_update()
        )
        if tenant is None:
            raise TenantAdminEnrollmentError("TENANT_UNAVAILABLE")

        deployment = db.scalar(
            select(Deployment)
            .where(
                Deployment.tenant_id == tenant_id,
                Deployment.deployment_id == deployment_id,
                Deployment.deployment_mode == "CUSTOMER_OWNED_CLOUD_PRIVATE",
                Deployment.environment == "DEVELOPMENT",
                Deployment.lifecycle_status == "ACTIVE",
            )
            .with_for_update()
        )
        if deployment is None:
            raise TenantAdminEnrollmentError("DEPLOYMENT_UNAVAILABLE")

        roles = tuple(
            db.scalars(
                select(Role).where(
                    Role.tenant_id == tenant_id,
                    Role.name == ROLE,
                    Role.status == "ACTIVE",
                )
            ).all()
        )
        if len(roles) != 1:
            raise TenantAdminEnrollmentError("TENANT_ADMIN_ROLE_UNAVAILABLE")
        role = roles[0]

        all_keycloak_links = tuple(
            db.scalars(
                select(IdentityLink).where(
                    IdentityLink.provider == PROVIDER,
                )
            ).all()
        )
        if any(
            link.metadata_json.get("purpose") == "interactive_tenant_admin"
            for link in all_keycloak_links
        ):
            raise TenantAdminEnrollmentError("INTERACTIVE_ADMIN_ALREADY_EXISTS")

        active_keycloak_links = tuple(
            link for link in all_keycloak_links if link.status == "ACTIVE"
        )
        if len(active_keycloak_links) != 1:
            raise TenantAdminEnrollmentError("RESTORE_ONLY_BASELINE_REJECTED")
        restore_link = active_keycloak_links[0]
        if restore_link.metadata_json != {"purpose": "isolated_restore_test"}:
            raise TenantAdminEnrollmentError("RESTORE_ONLY_BASELINE_REJECTED")
        restore_user = db.get(User, restore_link.user_id)
        if restore_user is None or restore_user.status != "ACTIVE":
            raise TenantAdminEnrollmentError("RESTORE_ONLY_BASELINE_REJECTED")
        restore_memberships = tuple(
            db.scalars(
                select(TenantMembership).where(
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.user_id == restore_user.user_id,
                    TenantMembership.membership_status == "ACTIVE",
                )
            ).all()
        )
        if len(restore_memberships) != 1:
            raise TenantAdminEnrollmentError("RESTORE_ONLY_BASELINE_REJECTED")
        tenant_admin_assignments = tuple(
            db.scalars(
                select(MembershipRole).where(
                    MembershipRole.tenant_id == tenant_id,
                    MembershipRole.role_id == role.role_id,
                )
            ).all()
        )
        if len(tenant_admin_assignments) != 1 or (
            tenant_admin_assignments[0].membership_id
            != restore_memberships[0].membership_id
        ):
            raise TenantAdminEnrollmentError("RESTORE_ONLY_BASELINE_REJECTED")

        restore_role = db.scalar(
            select(MembershipRole).where(
                MembershipRole.tenant_id == tenant_id,
                MembershipRole.membership_id == restore_memberships[0].membership_id,
                MembershipRole.role_id == role.role_id,
            )
        )
        if restore_role is None:
            raise TenantAdminEnrollmentError("RESTORE_ONLY_BASELINE_REJECTED")

        existing_subject = db.scalar(
            select(IdentityLink.identity_link_id).where(
                IdentityLink.provider == PROVIDER,
                IdentityLink.issuer == restore_link.issuer,
                IdentityLink.provider_subject == provider_subject,
            )
        )
        if existing_subject is not None:
            raise TenantAdminEnrollmentError("TARGET_IDENTITY_ALREADY_LINKED")

        return tenant, deployment, role

    def _reconcile_expired_active_invitation(
        self,
        db: Session,
        *,
        tenant_id: UUID,
        deployment_id: UUID,
        trusted_now: datetime,
    ) -> None:
        active_invites = tuple(
            db.scalars(
                select(secret_records.c.secret_id).where(
                    secret_records.c.tenant_id == tenant_id,
                    secret_records.c.secret_type == INVITE_SECRET_TYPE,
                    secret_records.c.status == "ACTIVE",
                ).with_for_update()
            ).all()
        )
        if not active_invites:
            return
        if len(active_invites) != 1:
            raise TenantAdminEnrollmentError("ACTIVE_INVITATION_STATE_REJECTED")
        invitation_id = active_invites[0]
        invitation = _parse_invitation(
            self._secret_store.read(db, tenant_id, invitation_id)
        )
        if (
            invitation["tenant_id"] != tenant_id
            or invitation["deployment_id"] != deployment_id
        ):
            raise TenantAdminEnrollmentError("INVITATION_BINDING_MISMATCH")
        if trusted_now < invitation["expires_at"]:
            raise TenantAdminEnrollmentError("ACTIVE_INVITATION_ALREADY_EXISTS")

        retired = db.execute(
            update(secret_records)
            .where(
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_id == invitation_id,
                secret_records.c.secret_type == INVITE_SECRET_TYPE,
                secret_records.c.status == "ACTIVE",
            )
            .values(status="RETIRED", updated_at=trusted_now)
        )
        if retired.rowcount != 1:
            raise TenantAdminEnrollmentError("INVITATION_RETIREMENT_FAILED")
        db.add(
            Event(
                event_type="tenant_admin.enrollment.invitation_expired",
                tenant_id=tenant_id,
                deployment_id=deployment_id,
                actor_type="SYSTEM",
                source="operator.tenant_admin_enrollment",
                severity="INFO",
                sensitivity="SECURITY",
                resource_type="tenant_admin_enrollment",
                payload={
                    "purpose": PURPOSE,
                    "result": "RETIRED_EXPIRED",
                },
            )
        )

    @staticmethod
    def _require_exact_active_invitation(
        db: Session,
        *,
        tenant_id: UUID,
        invitation_id: UUID,
    ) -> None:
        active_invites = tuple(
            db.scalars(
                select(secret_records.c.secret_id).where(
                    secret_records.c.tenant_id == tenant_id,
                    secret_records.c.secret_type == INVITE_SECRET_TYPE,
                    secret_records.c.status == "ACTIVE",
                ).with_for_update()
            ).all()
        )
        if active_invites != (invitation_id,):
            raise TenantAdminEnrollmentError("ACTIVE_INVITATION_STATE_REJECTED")

    def prepare_first_interactive_admin_invitation(
        self,
        db: Session,
        *,
        tenant_id: UUID,
        deployment_id: UUID,
        provider_subject: str,
        display_name: str,
        keycloak_issuer: str,
        configured_deployment_mode: str,
        deployment_environment: str,
        source_commit_sha: str,
        recovery_receipt_sha256: str,
        now: datetime | None = None,
    ) -> PreparedTenantAdminInvitation:
        try:
            trusted_now = _utc(now or datetime.now(timezone.utc))
            subject = provider_subject.strip()
            name = display_name.strip()
            issuer = keycloak_issuer.strip()
            if not subject or len(subject) > 255:
                raise TenantAdminEnrollmentError("TARGET_IDENTITY_INVALID")
            if not name or len(name) > 200:
                raise TenantAdminEnrollmentError("DISPLAY_NAME_INVALID")
            if not issuer or len(issuer) > 255:
                raise TenantAdminEnrollmentError("KEYCLOAK_ISSUER_INVALID")
            if _SOURCE_COMMIT_SHA.fullmatch(source_commit_sha) is None:
                raise TenantAdminEnrollmentError("SOURCE_COMMIT_INVALID")
            if _SHA256.fullmatch(recovery_receipt_sha256) is None:
                raise TenantAdminEnrollmentError("RECOVERY_RECEIPT_INVALID")

            _, deployment, _ = self._require_prepare_baseline(
                db,
                tenant_id=tenant_id,
                deployment_id=deployment_id,
                provider_subject=subject,
                configured_deployment_mode=configured_deployment_mode,
                deployment_environment=deployment_environment,
            )
            self._reconcile_expired_active_invitation(
                db,
                tenant_id=tenant_id,
                deployment_id=deployment_id,
                trusted_now=trusted_now,
            )
            if issuer != next(
                link.issuer
                for link in db.scalars(
                    select(IdentityLink).where(
                        IdentityLink.provider == PROVIDER,
                        IdentityLink.status == "ACTIVE",
                    )
                ).all()
            ):
                raise TenantAdminEnrollmentError("KEYCLOAK_ISSUER_MISMATCH")

            graph_digest = _identity_graph_sha256(db)
            claim_token = secrets.token_urlsafe(32)
            expires_at = trusted_now + timedelta(seconds=INVITE_TTL_SECONDS)
            invite_payload = json.dumps(
                {
                    "version": 1,
                    "purpose": PURPOSE,
                    "tenant_id": str(tenant_id),
                    "deployment_id": str(deployment.deployment_id),
                    "issuer": issuer,
                    "provider_subject": subject,
                    "display_name": name,
                    "claim_token_sha256": hashlib.sha256(
                        claim_token.encode("utf-8")
                    ).hexdigest(),
                    "expires_at": _timestamp(expires_at),
                    "source_commit_sha": source_commit_sha,
                    "recovery_receipt_sha256": recovery_receipt_sha256,
                },
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            )
            invitation_id = self._secret_store.store(
                db,
                tenant_id,
                INVITE_SECRET_TYPE,
                invite_payload,
            )
            db.add(
                Event(
                    event_type="tenant_admin.enrollment.invitation_created",
                    tenant_id=tenant_id,
                    deployment_id=deployment_id,
                    actor_type="SYSTEM",
                    source="operator.tenant_admin_enrollment",
                    severity="INFO",
                    sensitivity="SECURITY",
                    resource_type="tenant_admin_enrollment",
                    payload={
                        "purpose": PURPOSE,
                        "ttl_seconds": INVITE_TTL_SECONDS,
                        "source_commit_sha": source_commit_sha,
                        "recovery_receipt_sha256": recovery_receipt_sha256,
                        "preexisting_identity_graph_sha256": graph_digest,
                    },
                )
            )
            db.commit()
            return PreparedTenantAdminInvitation(
                invitation_id=invitation_id,
                claim_token=claim_token,
                expires_at=expires_at,
                preexisting_identity_graph_sha256=graph_digest,
            )
        except TenantAdminEnrollmentError:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            raise TenantAdminEnrollmentError("INVITATION_PREPARATION_FAILED") from exc

    def claim_first_interactive_admin_invitation(
        self,
        db: Session,
        *,
        invitation_id: UUID,
        claim_token: str,
        external_identity: ExternalIdentity,
        configured_deployment_mode: str,
        deployment_environment: str,
        source_commit_sha: str,
        now: datetime | None = None,
    ) -> TenantAdminEnrollmentResult:
        try:
            trusted_now = _utc(now or datetime.now(timezone.utc))
            invitation_candidate = db.execute(
                select(secret_records).where(
                    secret_records.c.secret_id == invitation_id,
                    secret_records.c.secret_type == INVITE_SECRET_TYPE,
                    secret_records.c.status == "ACTIVE",
                )
            ).mappings().one_or_none()
            if invitation_candidate is None:
                raise TenantAdminEnrollmentError("INVITATION_UNAVAILABLE")
            tenant_id = invitation_candidate["tenant_id"]
            if not isinstance(tenant_id, UUID):
                raise TenantAdminEnrollmentError("INVITATION_UNAVAILABLE")

            invitation = _parse_invitation(
                self._secret_store.read(db, tenant_id, invitation_id)
            )
            if invitation["tenant_id"] != tenant_id:
                raise TenantAdminEnrollmentError("INVITATION_BINDING_MISMATCH")

            _, deployment, role = self._require_prepare_baseline(
                db,
                tenant_id=tenant_id,
                deployment_id=invitation["deployment_id"],
                provider_subject=external_identity.subject,
                configured_deployment_mode=configured_deployment_mode,
                deployment_environment=deployment_environment,
            )
            self._require_exact_active_invitation(
                db,
                tenant_id=tenant_id,
                invitation_id=invitation_id,
            )
            invitation = _parse_invitation(
                self._secret_store.read(db, tenant_id, invitation_id)
            )
            if (
                invitation["tenant_id"] != tenant_id
                or invitation["deployment_id"] != deployment.deployment_id
            ):
                raise TenantAdminEnrollmentError("INVITATION_BINDING_MISMATCH")
            if invitation["source_commit_sha"] != source_commit_sha:
                raise TenantAdminEnrollmentError("SOURCE_COMMIT_DRIFTED")
            if trusted_now >= invitation["expires_at"]:
                raise TenantAdminEnrollmentError("INVITATION_EXPIRED")

            provided_token_digest = hashlib.sha256(
                claim_token.encode("utf-8")
            ).hexdigest()
            if not hmac.compare_digest(
                provided_token_digest,
                invitation["claim_token_sha256"],
            ):
                raise TenantAdminEnrollmentError("CLAIM_TOKEN_REJECTED")
            if (
                external_identity.provider != PROVIDER
                or external_identity.issuer != invitation["issuer"]
                or external_identity.subject != invitation["provider_subject"]
            ):
                raise TenantAdminEnrollmentError("EXTERNAL_IDENTITY_REJECTED")

            user = User(
                primary_display_name=invitation["display_name"],
                status="ACTIVE",
            )
            db.add(user)
            db.flush()
            membership = TenantMembership(
                tenant_id=tenant_id,
                user_id=user.user_id,
                membership_status="ACTIVE",
            )
            db.add(membership)
            db.flush()
            db.add_all(
                [
                    MembershipRole(
                        tenant_id=tenant_id,
                        membership_id=membership.membership_id,
                        role_id=role.role_id,
                    ),
                    IdentityLink(
                        user_id=user.user_id,
                        provider=PROVIDER,
                        issuer=external_identity.issuer,
                        provider_subject=external_identity.subject,
                        assurance_capability=external_identity.assurance,
                        status="ACTIVE",
                        metadata_json={
                            "purpose": "interactive_tenant_admin",
                            "enrollment_version": 1,
                        },
                    ),
                ]
            )
            db.flush()
            retired = db.execute(
                update(secret_records)
                .where(
                    secret_records.c.tenant_id == tenant_id,
                    secret_records.c.secret_id == invitation_id,
                    secret_records.c.secret_type == INVITE_SECRET_TYPE,
                    secret_records.c.status == "ACTIVE",
                )
                .values(status="RETIRED", updated_at=trusted_now)
            )
            if retired.rowcount != 1:
                raise TenantAdminEnrollmentError("INVITATION_RETIREMENT_FAILED")
            db.add(
                Event(
                    event_type="tenant_admin.enrollment.succeeded",
                    tenant_id=tenant_id,
                    deployment_id=deployment.deployment_id,
                    actor_type="USER",
                    actor_id=user.user_id,
                    source="gateway.tenant_admin_enrollment",
                    severity="INFO",
                    sensitivity="SECURITY",
                    resource_type="tenant_admin_enrollment",
                    payload={
                        "purpose": PURPOSE,
                        "result": "ENROLLED",
                        "role": ROLE,
                    },
                )
            )
            db.commit()
            return TenantAdminEnrollmentResult()
        except TenantAdminEnrollmentError:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            raise TenantAdminEnrollmentError("ENROLLMENT_CLAIM_FAILED") from exc
