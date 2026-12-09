from __future__ import annotations

import socket
import uuid
from dataclasses import dataclass

from fastapi import HTTPException, status
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.auth import ExternalIdentity
from app.config import get_settings
from app.models import (
    Deployment,
    Event,
    IdentityLink,
    Instance,
    MembershipRole,
    Role,
    Tenant,
    TenantMembership,
    User,
)
from app.schemas import TenantBootstrapRequest

BOOTSTRAP_ADVISORY_LOCK_ID = 4_244_669_912_026_082_028
DEDICATED_BOOTSTRAP_MODES = {"CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"}
BOOTSTRAP_REQUIRED_DETAIL = (
    "Deployment is not bootstrapped; authenticated identity may perform one-time bootstrap"
)
UNLINKED_IDENTITY_DETAIL = "Authenticated identity is not linked to an AI Box user"
LEGACY_INITIAL_ADMIN_ISSUER = "http://localhost:8081/realms/aibox"


@dataclass(frozen=True)
class AIBoxIdentityContext:
    external_identity: ExternalIdentity
    user: User
    membership: TenantMembership
    tenant: Tenant
    roles: list[str]


@dataclass(frozen=True)
class BootstrapResult:
    tenant: Tenant
    deployment: Deployment
    instance: Instance
    user: User
    membership: TenantMembership
    role: Role
    identity_link: IdentityLink


class TenantContextService:
    @staticmethod
    def first_tenant_id(db: Session):
        return db.execute(select(Tenant.tenant_id).limit(1)).scalar_one_or_none()

    @staticmethod
    def require_active_tenant(db: Session, tenant_id) -> Tenant:
        tenant = db.get(Tenant, tenant_id)
        if tenant is None or tenant.status != "ACTIVE":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Tenant is not active",
            )
        return tenant


class IdentityContextService:
    @staticmethod
    def resolve_for_tenant(
        db: Session,
        external_identity: ExternalIdentity,
        tenant_id: uuid.UUID,
    ) -> AIBoxIdentityContext:
        if not isinstance(tenant_id, uuid.UUID):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=UNLINKED_IDENTITY_DETAIL,
            )
        tenant = TenantContextService.require_active_tenant(db, tenant_id)
        identity_link = db.execute(
            select(IdentityLink).where(
                IdentityLink.provider == external_identity.provider,
                IdentityLink.issuer == external_identity.issuer,
                IdentityLink.provider_subject == external_identity.subject,
                IdentityLink.status == "ACTIVE",
            )
        ).scalar_one_or_none()
        if identity_link is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=UNLINKED_IDENTITY_DETAIL,
            )

        user = db.get(User, identity_link.user_id)
        if user is None or user.status != "ACTIVE":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="AI Box user is not active",
            )
        membership = db.execute(
            select(TenantMembership).where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.user_id == user.user_id,
                TenantMembership.membership_status == "ACTIVE",
            )
        ).scalar_one_or_none()
        if membership is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No active tenant membership",
            )
        roles = list(
            db.execute(
                select(Role.name)
                .join(MembershipRole, MembershipRole.role_id == Role.role_id)
                .where(
                    MembershipRole.tenant_id == tenant_id,
                    MembershipRole.membership_id == membership.membership_id,
                    Role.tenant_id == tenant_id,
                    Role.status == "ACTIVE",
                )
                .order_by(Role.name)
            ).scalars()
        )
        return AIBoxIdentityContext(
            external_identity=external_identity,
            user=user,
            membership=membership,
            tenant=tenant,
            roles=roles,
        )

    @staticmethod
    def resolve(
        db: Session,
        external_identity: ExternalIdentity,
        deployment_mode: str,
    ) -> AIBoxIdentityContext:
        identity_link = db.execute(
            select(IdentityLink).where(
                IdentityLink.provider == external_identity.provider,
                IdentityLink.issuer == external_identity.issuer,
                IdentityLink.provider_subject == external_identity.subject,
                IdentityLink.status == "ACTIVE",
            )
        ).scalar_one_or_none()

        if identity_link is None:
            if (
                deployment_mode in DEDICATED_BOOTSTRAP_MODES
                and TenantContextService.first_tenant_id(db) is None
            ):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=BOOTSTRAP_REQUIRED_DETAIL,
                )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=UNLINKED_IDENTITY_DETAIL,
            )

        user = db.get(User, identity_link.user_id)
        if user is None or user.status != "ACTIVE":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="AI Box user is not active",
            )

        memberships = db.execute(
            select(TenantMembership).where(
                TenantMembership.user_id == user.user_id,
                TenantMembership.membership_status == "ACTIVE",
            )
        ).scalars().all()

        if len(memberships) != 1:
            if not memberships:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="No active tenant membership",
                )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Multiple active tenant memberships require explicit tenant selection",
            )

        membership = memberships[0]
        tenant = TenantContextService.require_active_tenant(db, membership.tenant_id)
        roles = list(
            db.execute(
                select(Role.name)
                .join(MembershipRole, MembershipRole.role_id == Role.role_id)
                .where(
                    MembershipRole.tenant_id == membership.tenant_id,
                    MembershipRole.membership_id == membership.membership_id,
                    Role.tenant_id == membership.tenant_id,
                    Role.status == "ACTIVE",
                )
                .order_by(Role.name)
            ).scalars()
        )

        return AIBoxIdentityContext(
            external_identity=external_identity,
            user=user,
            membership=membership,
            tenant=tenant,
            roles=roles,
        )


class EventService:
    @staticmethod
    def record_bootstrap_succeeded(
        db: Session,
        *,
        result: BootstrapResult,
        external_identity: ExternalIdentity,
    ) -> None:
        db.add(
            Event(
                event_type="tenant.bootstrap.succeeded",
                tenant_id=result.tenant.tenant_id,
                deployment_id=result.deployment.deployment_id,
                instance_id=result.instance.instance_id,
                actor_type="USER",
                actor_id=result.user.user_id,
                source="gateway.bootstrap",
                severity="INFO",
                sensitivity="STANDARD",
                resource_type="tenant",
                resource_id=str(result.tenant.tenant_id),
                payload={
                    "bootstrap_version": "3",
                    "identity_provider": external_identity.provider,
                    "deployment_mode": result.deployment.deployment_mode,
                    "deployment_environment": result.deployment.environment,
                },
            )
        )


class DeploymentContextService:
    @staticmethod
    def _initial_admin_conflict(detail: str) -> HTTPException:
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)

    @staticmethod
    def _require_single_deployment_shape(
        db: Session,
        *,
        tenant: Tenant,
        target_deployment_id: uuid.UUID,
        payload: TenantBootstrapRequest,
        configured_deployment_mode: str,
        deployment_environment: str,
    ) -> tuple[Deployment, Instance | None, Role]:
        if (
            tenant.status != "ACTIVE"
            or tenant.name != payload.tenant_name
            or payload.deployment_mode != configured_deployment_mode
        ):
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin target does not match the deployment"
            )

        deployment = db.scalar(
            select(Deployment)
            .where(
                Deployment.tenant_id == tenant.tenant_id,
                Deployment.deployment_id == target_deployment_id,
            )
            .with_for_update()
        )
        if deployment is None:
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin target deployment does not exist"
            )
        if (
            deployment.deployment_mode != configured_deployment_mode
            or deployment.environment != deployment_environment
            or deployment.lifecycle_status != "ACTIVE"
        ):
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin deployment state is incompatible"
            )

        instances = tuple(
            db.scalars(
                select(Instance).where(
                    Instance.tenant_id == tenant.tenant_id,
                    Instance.deployment_id == deployment.deployment_id,
                ).with_for_update()
            ).all()
        )
        if len(instances) > 1:
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin primary instance state is ambiguous"
            )
        instance = instances[0] if instances else None
        if instance is not None and (
            instance.instance_type != "PRIMARY"
            or instance.runtime_role != "PRIMARY"
            or instance.lifecycle_status != "ACTIVE"
        ):
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin primary instance state is incompatible"
            )

        roles = tuple(
            db.scalars(
                select(Role)
                .where(
                    Role.tenant_id == tenant.tenant_id,
                    Role.name == "TENANT_ADMIN",
                    Role.status == "ACTIVE",
                )
                .with_for_update()
            ).all()
        )
        if len(roles) != 1:
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin role state is ambiguous"
            )
        return deployment, instance, roles[0]

    @staticmethod
    def _existing_initial_admin_result(
        db: Session,
        *,
        tenant: Tenant,
        deployment: Deployment,
        instance: Instance,
        role: Role,
        external_identity: ExternalIdentity,
    ) -> BootstrapResult | None:
        links = tuple(
            db.scalars(
                select(IdentityLink)
                .where(
                    IdentityLink.provider == external_identity.provider,
                    IdentityLink.issuer == external_identity.issuer,
                    IdentityLink.provider_subject == external_identity.subject,
                )
                .with_for_update()
            ).all()
        )
        if not links:
            return None
        if len(links) != 1:
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin identity state is ambiguous"
            )
        identity_link = links[0]
        if identity_link.status != "ACTIVE" or identity_link.metadata_json.get("bootstrap") is not True:
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin identity is not installer-owned"
            )
        user = db.get(User, identity_link.user_id)
        if user is None or user.status != "ACTIVE":
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin user is not active"
            )
        memberships = tuple(
            db.scalars(
                select(TenantMembership).where(
                    TenantMembership.tenant_id == tenant.tenant_id,
                    TenantMembership.user_id == user.user_id,
                    TenantMembership.membership_status == "ACTIVE",
                )
            ).all()
        )
        if len(memberships) != 1:
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin membership state is ambiguous"
            )
        membership = memberships[0]
        assignment = db.scalar(
            select(MembershipRole).where(
                MembershipRole.tenant_id == tenant.tenant_id,
                MembershipRole.membership_id == membership.membership_id,
                MembershipRole.role_id == role.role_id,
            )
        )
        if assignment is None:
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin role assignment is missing"
            )

        return BootstrapResult(
            tenant=tenant,
            deployment=deployment,
            instance=instance,
            user=user,
            membership=membership,
            role=role,
            identity_link=identity_link,
        )

    @staticmethod
    def _reconcile_initial_admin_issuer_cutover(
        db: Session,
        *,
        tenant: Tenant,
        deployment: Deployment,
        instance: Instance,
        role: Role,
        external_identity: ExternalIdentity,
        configured_deployment_mode: str,
        deployment_environment: str,
    ) -> BootstrapResult | None:
        """Rebind the one reviewed installer-owned localhost identity to public OIDC."""
        configured_issuer = get_settings().keycloak_issuer
        if (
            configured_deployment_mode != "CUSTOMER_OWNED_CLOUD_PRIVATE"
            or deployment_environment != "DEVELOPMENT"
            or external_identity.provider != "KEYCLOAK"
            or not configured_issuer.startswith("https://")
            or external_identity.issuer != configured_issuer
        ):
            return None

        subject_links = tuple(
            db.scalars(
                select(IdentityLink)
                .where(
                    IdentityLink.provider == "KEYCLOAK",
                    IdentityLink.provider_subject == external_identity.subject,
                )
                .with_for_update()
            ).all()
        )
        if not subject_links:
            return None
        if len(subject_links) != 1:
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin issuer reconciliation identity state is ambiguous"
            )
        legacy_link = subject_links[0]
        expected_metadata = {
            "bootstrap": True,
            "preferred_username": external_identity.username,
            "email": external_identity.email,
        }
        if (
            legacy_link.issuer != LEGACY_INITIAL_ADMIN_ISSUER
            or legacy_link.status != "ACTIVE"
            or legacy_link.assurance_capability != external_identity.assurance
            or legacy_link.metadata_json != expected_metadata
        ):
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin issuer reconciliation identity is incompatible"
            )

        user = db.scalar(
            select(User).where(User.user_id == legacy_link.user_id).with_for_update()
        )
        if user is None or user.status != "ACTIVE":
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin issuer reconciliation user is incompatible"
            )
        user_links = tuple(
            db.scalars(
                select(IdentityLink)
                .where(IdentityLink.user_id == user.user_id)
                .with_for_update()
            ).all()
        )
        memberships = tuple(
            db.scalars(
                select(TenantMembership)
                .where(TenantMembership.user_id == user.user_id)
                .with_for_update()
            ).all()
        )
        if (
            user_links != (legacy_link,)
            or len(memberships) != 1
            or memberships[0].tenant_id != tenant.tenant_id
            or memberships[0].membership_status != "ACTIVE"
        ):
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin issuer reconciliation membership is incompatible"
            )
        membership = memberships[0]

        assignments = tuple(
            db.scalars(
                select(MembershipRole)
                .where(
                    MembershipRole.tenant_id == tenant.tenant_id,
                    MembershipRole.role_id == role.role_id,
                )
                .with_for_update()
            ).all()
        )
        if len(assignments) != 2:
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin issuer reconciliation role graph is incompatible"
            )
        bootstrap_assignments = tuple(
            item for item in assignments if item.membership_id == membership.membership_id
        )
        if len(bootstrap_assignments) != 1:
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin issuer reconciliation assignment is incompatible"
            )
        restore_assignments = tuple(
            item for item in assignments if item.membership_id != membership.membership_id
        )
        if len(restore_assignments) != 1:
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin issuer reconciliation restore graph is incompatible"
            )
        restore_membership = db.scalar(
            select(TenantMembership)
            .where(
                TenantMembership.membership_id
                == restore_assignments[0].membership_id
            )
            .with_for_update()
        )
        if (
            restore_membership is None
            or restore_membership.tenant_id != tenant.tenant_id
            or restore_membership.membership_status != "ACTIVE"
        ):
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin issuer reconciliation restore membership is incompatible"
            )
        restore_user = db.scalar(
            select(User)
            .where(User.user_id == restore_membership.user_id)
            .with_for_update()
        )
        restore_links = tuple(
            db.scalars(
                select(IdentityLink)
                .where(IdentityLink.user_id == restore_membership.user_id)
                .with_for_update()
            ).all()
        )
        if (
            restore_user is None
            or restore_user.status != "ACTIVE"
            or len(restore_links) != 1
            or restore_links[0].provider != "KEYCLOAK"
            or restore_links[0].status != "ACTIVE"
            or restore_links[0].metadata_json
            != {"purpose": "isolated_restore_test"}
        ):
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin issuer reconciliation restore identity is incompatible"
            )

        legacy_link.issuer = external_identity.issuer
        db.flush()
        reconciled = DeploymentContextService._existing_initial_admin_result(
            db,
            tenant=tenant,
            deployment=deployment,
            instance=instance,
            role=role,
            external_identity=external_identity,
        )
        if (
            reconciled is None
            or reconciled.identity_link.identity_link_id
            != legacy_link.identity_link_id
            or reconciled.user.user_id != user.user_id
            or reconciled.membership.membership_id != membership.membership_id
            or reconciled.instance.instance_id != instance.instance_id
        ):
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin issuer reconciliation verification failed"
            )
        db.add(
            Event(
                event_type="tenant.initial_admin.issuer_reconciled",
                tenant_id=tenant.tenant_id,
                deployment_id=deployment.deployment_id,
                instance_id=instance.instance_id,
                actor_type="SYSTEM",
                source="installer.initial_admin",
                severity="INFO",
                sensitivity="SECURITY",
                resource_type="identity_link",
                resource_id=str(legacy_link.identity_link_id),
                payload={
                    "result": "RECONCILED",
                    "reason": "PUBLIC_ISSUER_CUTOVER",
                    "identity_provider": "KEYCLOAK",
                },
            )
        )
        return reconciled

    @staticmethod
    def provision_initial_admin(
        db: Session,
        *,
        payload: TenantBootstrapRequest,
        external_identity: ExternalIdentity,
        configured_deployment_mode: str,
        deployment_environment: str,
        app_version: str,
        target_tenant_id: uuid.UUID | None = None,
        target_deployment_id: uuid.UUID | None = None,
    ) -> BootstrapResult:
        """Provision the first human admin without sending bootstrap secrets to Web."""
        if (
            external_identity.provider != "KEYCLOAK"
            or not external_identity.issuer.strip()
            or not external_identity.subject.strip()
        ):
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin identity is invalid"
            )
        if payload.deployment_mode != configured_deployment_mode:
            raise DeploymentContextService._initial_admin_conflict(
                "Bootstrap deployment_mode does not match the configured deployment mode"
            )
        if (target_tenant_id is None) != (target_deployment_id is None):
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin target tenant and deployment must be provided together"
            )
        if target_tenant_id is not None and (
            not isinstance(target_tenant_id, uuid.UUID)
            or not isinstance(target_deployment_id, uuid.UUID)
        ):
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin target identifiers are invalid"
            )

        db.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": BOOTSTRAP_ADVISORY_LOCK_ID},
        )
        if target_tenant_id is None:
            has_product_state = db.scalar(select(Tenant.tenant_id).limit(1)) is not None
            if has_product_state:
                raise DeploymentContextService._initial_admin_conflict(
                    "Existing Product state requires exact initial admin target identifiers"
                )
            return DeploymentContextService.bootstrap_dedicated(
                db,
                payload=payload,
                external_identity=external_identity,
                configured_deployment_mode=configured_deployment_mode,
                deployment_environment=deployment_environment,
                app_version=app_version,
            )

        tenant = db.scalar(
            select(Tenant)
            .where(Tenant.tenant_id == target_tenant_id)
            .with_for_update()
        )
        if tenant is None:
            raise DeploymentContextService._initial_admin_conflict(
                "Initial admin target tenant does not exist"
            )
        deployment, instance, role = DeploymentContextService._require_single_deployment_shape(
            db,
            tenant=tenant,
            target_deployment_id=target_deployment_id,
            payload=payload,
            configured_deployment_mode=configured_deployment_mode,
            deployment_environment=deployment_environment,
        )
        if instance is not None:
            existing = DeploymentContextService._existing_initial_admin_result(
                db,
                tenant=tenant,
                deployment=deployment,
                instance=instance,
                role=role,
                external_identity=external_identity,
            )
            if existing is not None:
                return existing
            reconciled = DeploymentContextService._reconcile_initial_admin_issuer_cutover(
                db,
                tenant=tenant,
                deployment=deployment,
                instance=instance,
                role=role,
                external_identity=external_identity,
                configured_deployment_mode=configured_deployment_mode,
                deployment_environment=deployment_environment,
            )
            if reconciled is not None:
                db.commit()
                return reconciled

        if (
            configured_deployment_mode != "CUSTOMER_OWNED_CLOUD_PRIVATE"
            or deployment_environment != "DEVELOPMENT"
        ):
            raise DeploymentContextService._initial_admin_conflict(
                "Legacy initial admin recovery is not available for this deployment profile"
            )

        assignments = tuple(
            db.scalars(
                select(MembershipRole)
                .where(
                    MembershipRole.tenant_id == tenant.tenant_id,
                    MembershipRole.role_id == role.role_id,
                )
                .with_for_update()
            ).all()
        )
        if len(assignments) != 1:
            raise DeploymentContextService._initial_admin_conflict(
                "Legacy Tenant Admin state is not restore-only"
            )
        restore_membership = db.get(TenantMembership, assignments[0].membership_id)
        if (
            restore_membership is None
            or restore_membership.tenant_id != tenant.tenant_id
            or restore_membership.membership_status != "ACTIVE"
        ):
            raise DeploymentContextService._initial_admin_conflict(
                "Legacy restore membership is invalid"
            )
        restore_user = db.get(User, restore_membership.user_id)
        if restore_user is None or restore_user.status != "ACTIVE":
            raise DeploymentContextService._initial_admin_conflict(
                "Legacy restore user is invalid"
            )
        restore_links = tuple(
            db.scalars(
                select(IdentityLink)
                .where(IdentityLink.user_id == restore_user.user_id)
                .with_for_update()
            ).all()
        )
        active_keycloak_links = tuple(
            db.scalars(
                select(IdentityLink)
                .join(
                    TenantMembership,
                    TenantMembership.user_id == IdentityLink.user_id,
                )
                .where(
                    TenantMembership.tenant_id == tenant.tenant_id,
                    TenantMembership.membership_status == "ACTIVE",
                    IdentityLink.provider == "KEYCLOAK",
                    IdentityLink.status == "ACTIVE",
                )
                .with_for_update()
            ).all()
        )
        if (
            len(restore_links) != 1
            or restore_links[0].provider != "KEYCLOAK"
            or restore_links[0].issuer != external_identity.issuer
            or restore_links[0].status != "ACTIVE"
            or restore_links[0].metadata_json != {"purpose": "isolated_restore_test"}
            or active_keycloak_links != restore_links
        ):
            raise DeploymentContextService._initial_admin_conflict(
                "Legacy identity state is not restore-only"
            )

        if instance is None:
            instance = Instance(
                tenant_id=tenant.tenant_id,
                deployment_id=deployment.deployment_id,
                instance_type="PRIMARY",
                hostname=socket.gethostname(),
                runtime_role="PRIMARY",
                lifecycle_status="ACTIVE",
                health_status="UNKNOWN",
                gateway_version=app_version,
                external_resource_ref={},
            )
            db.add(instance)
            db.flush()

        user = User(primary_display_name=payload.admin_display_name, status="ACTIVE")
        db.add(user)
        db.flush()
        membership = TenantMembership(
            tenant_id=tenant.tenant_id,
            user_id=user.user_id,
            membership_status="ACTIVE",
        )
        db.add(membership)
        db.flush()
        identity_link = IdentityLink(
            user_id=user.user_id,
            provider="KEYCLOAK",
            issuer=external_identity.issuer,
            provider_subject=external_identity.subject,
            assurance_capability=external_identity.assurance,
            status="ACTIVE",
            metadata_json={
                "bootstrap": True,
                "preferred_username": external_identity.username,
                "email": external_identity.email,
            },
        )
        db.add_all(
            [
                MembershipRole(
                    tenant_id=tenant.tenant_id,
                    membership_id=membership.membership_id,
                    role_id=role.role_id,
                ),
                identity_link,
            ]
        )
        db.flush()
        db.add(
            Event(
                event_type="tenant.initial_admin.provisioned",
                tenant_id=tenant.tenant_id,
                deployment_id=deployment.deployment_id,
                instance_id=instance.instance_id,
                actor_type="SYSTEM",
                source="installer.initial_admin",
                severity="INFO",
                sensitivity="SECURITY",
                resource_type="tenant",
                resource_id=str(tenant.tenant_id),
                payload={
                    "bootstrap_version": "4",
                    "identity_provider": external_identity.provider,
                    "deployment_mode": deployment.deployment_mode,
                },
            )
        )
        result = BootstrapResult(
            tenant=tenant,
            deployment=deployment,
            instance=instance,
            user=user,
            membership=membership,
            role=role,
            identity_link=identity_link,
        )
        db.commit()
        return result

    @staticmethod
    def bootstrap_dedicated(
        db: Session,
        *,
        payload: TenantBootstrapRequest,
        external_identity: ExternalIdentity,
        configured_deployment_mode: str,
        deployment_environment: str,
        app_version: str,
    ) -> BootstrapResult:
        if payload.deployment_mode != configured_deployment_mode:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Bootstrap deployment_mode does not match the configured deployment mode",
            )

        db.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": BOOTSTRAP_ADVISORY_LOCK_ID},
        )

        if TenantContextService.first_tenant_id(db) is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Deployment is already bootstrapped",
            )

        existing_identity = db.execute(
            select(IdentityLink.identity_link_id).where(
                IdentityLink.provider == external_identity.provider,
                IdentityLink.issuer == external_identity.issuer,
                IdentityLink.provider_subject == external_identity.subject,
            )
        ).scalar_one_or_none()
        if existing_identity is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Identity is already linked",
            )

        tenant = Tenant(name=payload.tenant_name, status="ACTIVE")
        user = User(primary_display_name=payload.admin_display_name, status="ACTIVE")
        db.add_all([tenant, user])
        db.flush()

        deployment = Deployment(
            tenant_id=tenant.tenant_id,
            deployment_mode=payload.deployment_mode,
            environment=deployment_environment,
            lifecycle_status="ACTIVE",
            health_status="UNKNOWN",
            platform_version=app_version,
        )
        db.add(deployment)
        db.flush()

        instance = Instance(
            tenant_id=tenant.tenant_id,
            deployment_id=deployment.deployment_id,
            instance_type="PRIMARY",
            hostname=socket.gethostname(),
            runtime_role="PRIMARY",
            lifecycle_status="ACTIVE",
            health_status="UNKNOWN",
            gateway_version=app_version,
            external_resource_ref={},
        )
        role = Role(tenant_id=tenant.tenant_id, name="TENANT_ADMIN", status="ACTIVE")
        membership = TenantMembership(
            tenant_id=tenant.tenant_id,
            user_id=user.user_id,
            membership_status="ACTIVE",
        )
        identity_link = IdentityLink(
            user_id=user.user_id,
            provider=external_identity.provider,
            issuer=external_identity.issuer,
            provider_subject=external_identity.subject,
            assurance_capability=external_identity.assurance,
            status="ACTIVE",
            metadata_json={
                "bootstrap": True,
                "preferred_username": external_identity.username,
                "email": external_identity.email,
            },
        )
        db.add_all([instance, role, membership, identity_link])
        db.flush()

        db.add(
            MembershipRole(
                tenant_id=tenant.tenant_id,
                membership_id=membership.membership_id,
                role_id=role.role_id,
            )
        )

        result = BootstrapResult(
            tenant=tenant,
            deployment=deployment,
            instance=instance,
            user=user,
            membership=membership,
            role=role,
            identity_link=identity_link,
        )
        EventService.record_bootstrap_succeeded(
            db,
            result=result,
            external_identity=external_identity,
        )
        db.commit()
        return result
