from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from sqlalchemy import and_, false, or_, select
from sqlalchemy.orm import Session, aliased

from app.context_services import AIBoxIdentityContext
from app.models import (
    Department,
    Document,
    DocumentVersion,
    KnowledgeAclEntry,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    KnowledgeSourceAclPolicy,
    KnowledgeSourceAclPolicySubject,
    KnowledgeSourceAclGrantProvenance,
    KnowledgeSourceSyncState,
    MembershipRole,
    Role,
    Tenant,
    TenantMembership,
    User,
)


class KnowledgeScopeDecision(StrEnum):
    NOT_FOUND = "NOT_FOUND"
    DENIED = "DENIED"
    AUTHORIZED = "AUTHORIZED"


@dataclass(frozen=True)
class RuntimePermissionTarget:
    knowledge_base_id: UUID
    binding_id: UUID
    runtime_type: str
    runtime_generation_id: str
    runtime_dataset_id: str
    allowed_runtime_mapping_ids: tuple[UUID, ...]


@dataclass(frozen=True)
class KnowledgePermissionScope:
    tenant_id: UUID
    membership_id: UUID
    decision: KnowledgeScopeDecision
    targets: tuple[RuntimePermissionTarget, ...]

    @property
    def is_empty(self) -> bool:
        return not self.targets


def _subject_matches(
    acl: type[KnowledgeAclEntry],
    *,
    membership_id: UUID,
    department_id: UUID | None,
    role_ids: tuple[UUID, ...],
):
    return or_(
        acl.subject_type == "TENANT",
        and_(
            acl.subject_type == "MEMBERSHIP",
            acl.membership_id == membership_id,
        ),
        and_(
            acl.subject_type == "DEPARTMENT",
            acl.department_id == department_id,
        )
        if department_id is not None
        else false(),
        and_(
            acl.subject_type == "ROLE",
            acl.role_id.in_(role_ids),
        )
        if role_ids
        else false(),
    )


class KnowledgePermissionScopeService:
    @staticmethod
    def _source_policy_access(
        db, *, tenant_id, document_id, membership_id, department_id, role_ids
    ):
        """None preserves legacy ACLs; an effective NAS policy never falls back."""
        document = db.get(Document, document_id)
        if document is None or document.tenant_id != tenant_id:
            return False
        policy = db.scalar(
            select(KnowledgeSourceAclPolicy)
            .join(
                KnowledgeSource,
                and_(
                    KnowledgeSource.tenant_id == KnowledgeSourceAclPolicy.tenant_id,
                    KnowledgeSource.source_id == KnowledgeSourceAclPolicy.source_id,
                ),
            )
            .where(
                KnowledgeSourceAclPolicy.tenant_id == tenant_id,
                KnowledgeSourceAclPolicy.source_id == document.source_id,
                KnowledgeSource.source_type == "NAS_SMB",
                KnowledgeSourceAclPolicy.status.in_(("ACTIVE", "REVOKED")),
            )
        )
        if policy is None:
            return None
        if policy.status != "ACTIVE":
            return False
        subjects = tuple(
            db.scalars(
                select(KnowledgeSourceAclPolicySubject).where(
                    KnowledgeSourceAclPolicySubject.tenant_id == tenant_id,
                    KnowledgeSourceAclPolicySubject.policy_id == policy.policy_id,
                )
            )
        )
        grants = tuple(
            db.scalars(
                select(KnowledgeAclEntry)
                .join(
                    KnowledgeSourceAclGrantProvenance,
                    and_(
                        KnowledgeSourceAclGrantProvenance.tenant_id
                        == KnowledgeAclEntry.tenant_id,
                        KnowledgeSourceAclGrantProvenance.acl_entry_id
                        == KnowledgeAclEntry.acl_entry_id,
                        KnowledgeSourceAclGrantProvenance.document_id
                        == KnowledgeAclEntry.document_id,
                    ),
                )
                .where(
                    KnowledgeAclEntry.tenant_id == tenant_id,
                    KnowledgeAclEntry.document_id == document_id,
                    KnowledgeAclEntry.knowledge_base_id == document.knowledge_base_id,
                    KnowledgeAclEntry.status == "ACTIVE",
                    KnowledgeSourceAclGrantProvenance.source_id == document.source_id,
                    KnowledgeSourceAclGrantProvenance.policy_id == policy.policy_id,
                    KnowledgeSourceAclGrantProvenance.kind == "SOURCE_POLICY_MANAGED",
                )
            )
        )

        def key(subject):
            return (
                subject.subject_type,
                subject.membership_id,
                subject.department_id,
                subject.role_id,
            )

        expected = {key(subject) for subject in subjects}
        if (
            not expected
            or len(grants) != len(expected)
            or {key(g) for g in grants} != expected
        ):
            return False
        return any(
            (s.subject_type == "MEMBERSHIP" and s.membership_id == membership_id)
            or (
                s.subject_type == "DEPARTMENT"
                and department_id is not None
                and s.department_id == department_id
            )
            or (s.subject_type == "ROLE" and s.role_id in role_ids)
            for s in subjects
        )

    @staticmethod
    def can_read_document(
        db: Session,
        *,
        context: AIBoxIdentityContext,
        knowledge_base_id: UUID,
        document_id: UUID,
    ) -> bool:
        membership_row = db.execute(
            select(
                TenantMembership.membership_id,
                TenantMembership.department_id,
            )
            .join(Tenant, Tenant.tenant_id == TenantMembership.tenant_id)
            .join(User, User.user_id == TenantMembership.user_id)
            .where(
                TenantMembership.tenant_id == context.tenant.tenant_id,
                TenantMembership.membership_id == context.membership.membership_id,
                TenantMembership.user_id == context.user.user_id,
                TenantMembership.membership_status == "ACTIVE",
                Tenant.status == "ACTIVE",
                User.status == "ACTIVE",
            )
        ).one_or_none()
        if membership_row is None:
            return False
        _, department_id = membership_row

        active_document = db.scalar(
            select(Document.document_id)
            .join(
                KnowledgeBase,
                and_(
                    KnowledgeBase.tenant_id == Document.tenant_id,
                    KnowledgeBase.knowledge_base_id == Document.knowledge_base_id,
                ),
            )
            .where(
                Document.tenant_id == context.tenant.tenant_id,
                Document.knowledge_base_id == knowledge_base_id,
                Document.document_id == document_id,
                Document.lifecycle_status == "ACTIVE",
                KnowledgeBase.status == "ACTIVE",
            )
        )
        if active_document is None:
            return False

        if department_id is not None:
            department_id = db.scalar(
                select(Department.department_id).where(
                    Department.tenant_id == context.tenant.tenant_id,
                    Department.department_id == department_id,
                    Department.status == "ACTIVE",
                )
            )

        role_ids = tuple(
            db.scalars(
                select(Role.role_id)
                .join(
                    MembershipRole,
                    and_(
                        MembershipRole.tenant_id == Role.tenant_id,
                        MembershipRole.role_id == Role.role_id,
                    ),
                )
                .where(
                    Role.tenant_id == context.tenant.tenant_id,
                    Role.status == "ACTIVE",
                    MembershipRole.membership_id == context.membership.membership_id,
                )
            )
        )

        policy_access = KnowledgePermissionScopeService._source_policy_access(
            db,
            tenant_id=context.tenant.tenant_id,
            document_id=document_id,
            membership_id=context.membership.membership_id,
            department_id=department_id,
            role_ids=role_ids,
        )
        if policy_access is not None:
            return policy_access

        document_acl = aliased(KnowledgeAclEntry)
        document_match = aliased(KnowledgeAclEntry)
        base_match = aliased(KnowledgeAclEntry)
        has_document_acl = bool(
            db.scalar(
                select(document_acl.acl_entry_id)
                .where(
                    document_acl.tenant_id == context.tenant.tenant_id,
                    document_acl.knowledge_base_id == knowledge_base_id,
                    document_acl.document_id == document_id,
                    document_acl.status == "ACTIVE",
                )
                .limit(1)
            )
        )
        acl = document_match if has_document_acl else base_match
        return (
            db.scalar(
                select(acl.acl_entry_id)
                .where(
                    acl.tenant_id == context.tenant.tenant_id,
                    acl.knowledge_base_id == knowledge_base_id,
                    (
                        acl.document_id == document_id
                        if has_document_acl
                        else acl.document_id.is_(None)
                    ),
                    acl.status == "ACTIVE",
                    _subject_matches(
                        acl,
                        membership_id=context.membership.membership_id,
                        department_id=department_id,
                        role_ids=role_ids,
                    ),
                )
                .limit(1)
            )
            is not None
        )

    @staticmethod
    def resolve_activation_target(
        db: Session,
        *,
        tenant_id: UUID,
        runtime_mapping_id: UUID,
    ) -> RuntimePermissionTarget | None:
        candidate = db.execute(
            select(
                KnowledgeRuntimeMapping,
                Document.created_by_membership_id,
                KnowledgeRuntimeBinding.binding_id,
            )
            .join(
                Document,
                and_(
                    Document.tenant_id == KnowledgeRuntimeMapping.tenant_id,
                    Document.knowledge_base_id
                    == KnowledgeRuntimeMapping.knowledge_base_id,
                    Document.document_id == KnowledgeRuntimeMapping.document_id,
                ),
            )
            .join(
                DocumentVersion,
                and_(
                    DocumentVersion.document_id == Document.document_id,
                    DocumentVersion.document_version_id
                    == KnowledgeRuntimeMapping.document_version_id,
                ),
            )
            .join(
                KnowledgeBase,
                and_(
                    KnowledgeBase.tenant_id == Document.tenant_id,
                    KnowledgeBase.knowledge_base_id == Document.knowledge_base_id,
                ),
            )
            .join(
                KnowledgeRuntimeBinding,
                and_(
                    KnowledgeRuntimeBinding.tenant_id
                    == KnowledgeRuntimeMapping.tenant_id,
                    KnowledgeRuntimeBinding.knowledge_base_id
                    == KnowledgeRuntimeMapping.knowledge_base_id,
                    KnowledgeRuntimeBinding.runtime_type
                    == KnowledgeRuntimeMapping.runtime_type,
                    KnowledgeRuntimeBinding.runtime_generation_id
                    == KnowledgeRuntimeMapping.runtime_generation_id,
                    KnowledgeRuntimeBinding.runtime_dataset_id
                    == KnowledgeRuntimeMapping.runtime_dataset_id,
                    KnowledgeRuntimeBinding.status == "ACTIVE",
                ),
            )
            .where(
                KnowledgeRuntimeMapping.tenant_id == tenant_id,
                KnowledgeRuntimeMapping.mapping_id == runtime_mapping_id,
                KnowledgeRuntimeMapping.status == "BUILDING",
                KnowledgeRuntimeMapping.runtime_generation_id.is_not(None),
                KnowledgeRuntimeMapping.runtime_dataset_id.is_not(None),
                Document.lifecycle_status == "ACTIVE",
                DocumentVersion.readiness_status.in_(("PROCESSING", "READY")),
                KnowledgeBase.status == "ACTIVE",
            )
        ).one_or_none()
        if candidate is None:
            return None
        mapping, membership_id, binding_id = candidate

        effective_policy = db.scalar(
            select(KnowledgeSourceAclPolicy.policy_id)
            .join(
                Document,
                and_(
                    Document.tenant_id == KnowledgeSourceAclPolicy.tenant_id,
                    Document.source_id == KnowledgeSourceAclPolicy.source_id,
                ),
            )
            .join(
                KnowledgeSource,
                and_(
                    KnowledgeSource.tenant_id == Document.tenant_id,
                    KnowledgeSource.source_id == Document.source_id,
                ),
            )
            .where(
                Document.tenant_id == tenant_id,
                Document.document_id == mapping.document_id,
                KnowledgeSource.source_type == "NAS_SMB",
                KnowledgeSourceAclPolicy.status.in_(("ACTIVE", "REVOKED")),
            )
        )
        if effective_policy is not None:
            witnesses = db.execute(
                select(TenantMembership, User, Tenant)
                .join(User, User.user_id == TenantMembership.user_id)
                .join(Tenant, Tenant.tenant_id == TenantMembership.tenant_id)
                .where(
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.membership_status == "ACTIVE",
                    User.status == "ACTIVE",
                    Tenant.status == "ACTIVE",
                )
                .order_by(TenantMembership.membership_id)
            )
            for witness, user, tenant in witnesses:
                # can_read_document rechecks current membership, subjects and provenance.
                from types import SimpleNamespace

                context = SimpleNamespace(tenant=tenant, membership=witness, user=user)
                if KnowledgePermissionScopeService.can_read_document(
                    db,
                    context=context,
                    knowledge_base_id=mapping.knowledge_base_id,
                    document_id=mapping.document_id,
                ):
                    return RuntimePermissionTarget(
                        knowledge_base_id=mapping.knowledge_base_id,
                        binding_id=binding_id,
                        runtime_type=mapping.runtime_type,
                        runtime_generation_id=mapping.runtime_generation_id,
                        runtime_dataset_id=mapping.runtime_dataset_id,
                        allowed_runtime_mapping_ids=(mapping.mapping_id,),
                    )
            return None
        if membership_id is None:
            return None

        membership = db.execute(
            select(TenantMembership.department_id)
            .join(Tenant, Tenant.tenant_id == TenantMembership.tenant_id)
            .join(User, User.user_id == TenantMembership.user_id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.membership_id == membership_id,
                TenantMembership.membership_status == "ACTIVE",
                Tenant.status == "ACTIVE",
                User.status == "ACTIVE",
            )
        ).one_or_none()
        if membership is None:
            return None
        department_id = membership.department_id
        if department_id is not None:
            department_id = db.scalar(
                select(Department.department_id).where(
                    Department.tenant_id == tenant_id,
                    Department.department_id == department_id,
                    Department.status == "ACTIVE",
                )
            )

        role_ids = tuple(
            db.scalars(
                select(Role.role_id)
                .join(
                    MembershipRole,
                    and_(
                        MembershipRole.tenant_id == Role.tenant_id,
                        MembershipRole.role_id == Role.role_id,
                    ),
                )
                .where(
                    Role.tenant_id == tenant_id,
                    Role.status == "ACTIVE",
                    MembershipRole.membership_id == membership_id,
                )
            )
        )

        document_acl = aliased(KnowledgeAclEntry)
        document_match = aliased(KnowledgeAclEntry)
        base_match = aliased(KnowledgeAclEntry)
        has_document_acl = bool(
            db.scalar(
                select(document_acl.acl_entry_id)
                .where(
                    document_acl.tenant_id == tenant_id,
                    document_acl.knowledge_base_id == mapping.knowledge_base_id,
                    document_acl.document_id == mapping.document_id,
                    document_acl.status == "ACTIVE",
                )
                .limit(1)
            )
        )
        acl = document_match if has_document_acl else base_match
        allowed = db.scalar(
            select(acl.acl_entry_id)
            .where(
                acl.tenant_id == tenant_id,
                acl.knowledge_base_id == mapping.knowledge_base_id,
                (
                    acl.document_id == mapping.document_id
                    if has_document_acl
                    else acl.document_id.is_(None)
                ),
                acl.status == "ACTIVE",
                _subject_matches(
                    acl,
                    membership_id=membership_id,
                    department_id=department_id,
                    role_ids=role_ids,
                ),
            )
            .limit(1)
        )
        if allowed is None:
            return None

        if mapping.runtime_generation_id is None or mapping.runtime_dataset_id is None:
            return None
        return RuntimePermissionTarget(
            knowledge_base_id=mapping.knowledge_base_id,
            binding_id=binding_id,
            runtime_type=mapping.runtime_type,
            runtime_generation_id=mapping.runtime_generation_id,
            runtime_dataset_id=mapping.runtime_dataset_id,
            allowed_runtime_mapping_ids=(mapping.mapping_id,),
        )

    @staticmethod
    def resolve(
        db: Session,
        *,
        context: AIBoxIdentityContext,
        runtime_type: str = "DIFY",
        knowledge_base_id: UUID | None = None,
    ) -> KnowledgePermissionScope:
        normalized_runtime_type = runtime_type.strip().upper()
        if not normalized_runtime_type:
            raise ValueError("runtime_type must not be empty")

        def empty(decision: KnowledgeScopeDecision) -> KnowledgePermissionScope:
            return KnowledgePermissionScope(
                tenant_id=context.tenant.tenant_id,
                membership_id=context.membership.membership_id,
                decision=decision,
                targets=(),
            )

        if knowledge_base_id is not None:
            active_base_id = db.scalar(
                select(KnowledgeBase.knowledge_base_id).where(
                    KnowledgeBase.tenant_id == context.tenant.tenant_id,
                    KnowledgeBase.knowledge_base_id == knowledge_base_id,
                    KnowledgeBase.status == "ACTIVE",
                )
            )
            if active_base_id is None:
                return empty(KnowledgeScopeDecision.NOT_FOUND)
        membership_row = db.execute(
            select(
                TenantMembership.membership_id,
                TenantMembership.department_id,
            )
            .join(Tenant, Tenant.tenant_id == TenantMembership.tenant_id)
            .join(User, User.user_id == TenantMembership.user_id)
            .where(
                TenantMembership.tenant_id == context.tenant.tenant_id,
                TenantMembership.membership_id == context.membership.membership_id,
                TenantMembership.user_id == context.user.user_id,
                TenantMembership.membership_status == "ACTIVE",
                Tenant.status == "ACTIVE",
                User.status == "ACTIVE",
            )
        ).one_or_none()
        if membership_row is None:
            return empty(KnowledgeScopeDecision.DENIED)
        _, department_id = membership_row

        if department_id is not None:
            department_id = db.scalar(
                select(Department.department_id).where(
                    Department.tenant_id == context.tenant.tenant_id,
                    Department.department_id == department_id,
                    Department.status == "ACTIVE",
                )
            )

        role_ids = tuple(
            db.scalars(
                select(Role.role_id)
                .join(
                    MembershipRole,
                    and_(
                        MembershipRole.tenant_id == Role.tenant_id,
                        MembershipRole.role_id == Role.role_id,
                    ),
                )
                .where(
                    Role.tenant_id == context.tenant.tenant_id,
                    Role.status == "ACTIVE",
                    MembershipRole.membership_id == context.membership.membership_id,
                )
                .order_by(Role.role_id)
            )
        )

        if knowledge_base_id is not None:
            query_base_grant = aliased(KnowledgeAclEntry)
            query_document_grant = aliased(KnowledgeAclEntry)
            matching_base_grant = db.scalar(
                select(query_base_grant.acl_entry_id)
                .where(
                    query_base_grant.tenant_id == context.tenant.tenant_id,
                    query_base_grant.knowledge_base_id == knowledge_base_id,
                    query_base_grant.document_id.is_(None),
                    query_base_grant.status == "ACTIVE",
                    _subject_matches(
                        query_base_grant,
                        membership_id=context.membership.membership_id,
                        department_id=department_id,
                        role_ids=role_ids,
                    ),
                )
                .limit(1)
            )
            matching_document_grant = db.scalar(
                select(query_document_grant.acl_entry_id)
                .join(
                    Document,
                    and_(
                        Document.tenant_id == query_document_grant.tenant_id,
                        Document.knowledge_base_id
                        == query_document_grant.knowledge_base_id,
                        Document.document_id == query_document_grant.document_id,
                    ),
                )
                .where(
                    query_document_grant.tenant_id == context.tenant.tenant_id,
                    query_document_grant.knowledge_base_id == knowledge_base_id,
                    query_document_grant.document_id.is_not(None),
                    query_document_grant.status == "ACTIVE",
                    Document.lifecycle_status == "ACTIVE",
                    _subject_matches(
                        query_document_grant,
                        membership_id=context.membership.membership_id,
                        department_id=department_id,
                        role_ids=role_ids,
                    ),
                )
                .limit(1)
            )
            if matching_base_grant is None and matching_document_grant is None:
                return empty(KnowledgeScopeDecision.DENIED)

        document_acl = aliased(KnowledgeAclEntry)
        document_match = aliased(KnowledgeAclEntry)
        base_match = aliased(KnowledgeAclEntry)
        document_acl_exists = (
            select(document_acl.acl_entry_id)
            .where(
                document_acl.tenant_id == Document.tenant_id,
                document_acl.knowledge_base_id == Document.knowledge_base_id,
                document_acl.document_id == Document.document_id,
                document_acl.status == "ACTIVE",
            )
            .exists()
        )
        document_match_exists = (
            select(document_match.acl_entry_id)
            .where(
                document_match.tenant_id == Document.tenant_id,
                document_match.knowledge_base_id == Document.knowledge_base_id,
                document_match.document_id == Document.document_id,
                document_match.status == "ACTIVE",
                _subject_matches(
                    document_match,
                    membership_id=context.membership.membership_id,
                    department_id=department_id,
                    role_ids=role_ids,
                ),
            )
            .exists()
        )
        base_match_exists = (
            select(base_match.acl_entry_id)
            .where(
                base_match.tenant_id == Document.tenant_id,
                base_match.knowledge_base_id == Document.knowledge_base_id,
                base_match.document_id.is_(None),
                base_match.status == "ACTIVE",
                _subject_matches(
                    base_match,
                    membership_id=context.membership.membership_id,
                    department_id=department_id,
                    role_ids=role_ids,
                ),
            )
            .exists()
        )

        mapping_query = (
            select(
                KnowledgeRuntimeMapping,
                KnowledgeRuntimeBinding.binding_id,
            )
            .join(
                Document,
                and_(
                    Document.tenant_id == KnowledgeRuntimeMapping.tenant_id,
                    Document.knowledge_base_id
                    == KnowledgeRuntimeMapping.knowledge_base_id,
                    Document.document_id == KnowledgeRuntimeMapping.document_id,
                ),
            )
            .join(
                DocumentVersion,
                and_(
                    DocumentVersion.document_id == Document.document_id,
                    DocumentVersion.document_version_id
                    == KnowledgeRuntimeMapping.document_version_id,
                ),
            )
            .join(
                KnowledgeBase,
                and_(
                    KnowledgeBase.tenant_id == Document.tenant_id,
                    KnowledgeBase.knowledge_base_id == Document.knowledge_base_id,
                ),
            )
            .join(
                KnowledgeRuntimeBinding,
                and_(
                    KnowledgeRuntimeBinding.tenant_id
                    == KnowledgeRuntimeMapping.tenant_id,
                    KnowledgeRuntimeBinding.knowledge_base_id
                    == KnowledgeRuntimeMapping.knowledge_base_id,
                    KnowledgeRuntimeBinding.runtime_type
                    == KnowledgeRuntimeMapping.runtime_type,
                    KnowledgeRuntimeBinding.runtime_generation_id
                    == KnowledgeRuntimeMapping.runtime_generation_id,
                    KnowledgeRuntimeBinding.runtime_dataset_id
                    == KnowledgeRuntimeMapping.runtime_dataset_id,
                    KnowledgeRuntimeBinding.status == "ACTIVE",
                ),
            )
            .outerjoin(
                KnowledgeSource,
                and_(
                    KnowledgeSource.tenant_id == Document.tenant_id,
                    KnowledgeSource.source_id == Document.source_id,
                ),
            )
            .outerjoin(
                KnowledgeSourceSyncState,
                and_(
                    KnowledgeSourceSyncState.tenant_id == KnowledgeSource.tenant_id,
                    KnowledgeSourceSyncState.source_id == KnowledgeSource.source_id,
                ),
            )
            .where(
                Document.tenant_id == context.tenant.tenant_id,
                Document.lifecycle_status == "ACTIVE",
                Document.active_document_version_id
                == DocumentVersion.document_version_id,
                DocumentVersion.readiness_status == "READY",
                KnowledgeBase.status == "ACTIVE",
                KnowledgeRuntimeMapping.runtime_type == normalized_runtime_type,
                KnowledgeRuntimeMapping.status == "READY",
                or_(
                    Document.source_id.is_(None),
                    KnowledgeSource.source_type != "GOOGLE_DRIVE",
                    and_(
                        KnowledgeSource.source_type == "GOOGLE_DRIVE",
                        KnowledgeSourceSyncState.source_sync_state_id.is_not(None),
                        KnowledgeSource.health_status != "AUTH_REQUIRED",
                        KnowledgeSourceSyncState.status != "AUTH_REQUIRED",
                    ),
                ),
                or_(
                    document_match_exists,
                    and_(~document_acl_exists, base_match_exists),
                ),
            )
            .order_by(
                KnowledgeRuntimeMapping.runtime_generation_id,
                KnowledgeRuntimeMapping.runtime_dataset_id,
                KnowledgeRuntimeMapping.mapping_id,
            )
        )

        if knowledge_base_id is not None:
            mapping_query = mapping_query.where(
                Document.knowledge_base_id == knowledge_base_id
            )

        mappings = tuple(db.execute(mapping_query))

        grouped: dict[tuple[UUID, UUID, str, str, str], list[UUID]] = {}
        policy_denied = False
        for mapping, binding_id in mappings:
            policy_access = KnowledgePermissionScopeService._source_policy_access(
                db,
                tenant_id=context.tenant.tenant_id,
                document_id=mapping.document_id,
                membership_id=context.membership.membership_id,
                department_id=department_id,
                role_ids=role_ids,
            )
            if policy_access is False:
                policy_denied = True
                continue
            if (
                mapping.runtime_generation_id is None
                or mapping.runtime_dataset_id is None
            ):
                continue
            key = (
                mapping.knowledge_base_id,
                binding_id,
                mapping.runtime_type,
                mapping.runtime_generation_id,
                mapping.runtime_dataset_id,
            )
            grouped.setdefault(key, []).append(mapping.mapping_id)

        targets = tuple(
            RuntimePermissionTarget(
                knowledge_base_id=key[0],
                binding_id=key[1],
                runtime_type=key[2],
                runtime_generation_id=key[3],
                runtime_dataset_id=key[4],
                allowed_runtime_mapping_ids=tuple(mapping_ids),
            )
            for key, mapping_ids in grouped.items()
        )
        return KnowledgePermissionScope(
            tenant_id=context.tenant.tenant_id,
            membership_id=context.membership.membership_id,
            decision=(
                KnowledgeScopeDecision.DENIED
                if policy_denied and not targets
                else KnowledgeScopeDecision.AUTHORIZED
            ),
            targets=targets,
        )
