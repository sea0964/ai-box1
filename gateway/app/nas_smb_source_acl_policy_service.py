"""Dedicated NAS data-area policy lifecycle; Product DB authority only.

Plan-Item: DEMO-NAS. No credential, native SMB ACL, or Runtime authority.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.context_services import AIBoxIdentityContext
from app.models import (
    Department,
    Document,
    Event,
    KnowledgeAclEntry,
    KnowledgeSource,
    KnowledgeSourceAclPolicy,
    KnowledgeSourceAclGrantProvenance,
    KnowledgeSourceAclPolicySubject,
    Role,
    Tenant,
    TenantMembership,
    User,
    utcnow,
)


class NasSmbSourceAclPolicyError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("NAS data-area policy operation failed.")


class NasSmbSourceAclPolicyService:
    def status(self, db: Session, *, context: AIBoxIdentityContext) -> dict:
        source = self._lock_source(db, context)
        policies = tuple(
            db.scalars(
                select(KnowledgeSourceAclPolicy).where(
                    KnowledgeSourceAclPolicy.tenant_id == source.tenant_id,
                    KnowledgeSourceAclPolicy.source_id == source.source_id,
                    KnowledgeSourceAclPolicy.status.in_(("DRAFT", "ACTIVE", "REVOKED")),
                )
            )
        )
        effective = next((p for p in policies if p.status != "DRAFT"), None)
        draft = next((p for p in policies if p.status == "DRAFT"), None)

        def view(policy):
            if policy is None:
                return None
            subjects = tuple(
                db.scalars(
                    select(KnowledgeSourceAclPolicySubject)
                    .where(
                        KnowledgeSourceAclPolicySubject.tenant_id == source.tenant_id,
                        KnowledgeSourceAclPolicySubject.policy_id == policy.policy_id,
                    )
                    .order_by(KnowledgeSourceAclPolicySubject.subject_id)
                )
            )
            return dict(
                policy_id=policy.policy_id,
                policy_version=policy.policy_version,
                status=policy.status,
                subjects=[
                    dict(
                        subject_type=s.subject_type,
                        subject_id=s.membership_id or s.department_id or s.role_id,
                    )
                    for s in subjects
                ],
            )

        catalog = [
            dict(subject_type="MEMBERSHIP", subject_id=member_id, display_name=name)
            for member_id, name in db.execute(
                select(TenantMembership.membership_id, User.primary_display_name)
                .join(User, User.user_id == TenantMembership.user_id)
                .where(
                    TenantMembership.tenant_id == source.tenant_id,
                    TenantMembership.membership_status == "ACTIVE",
                    User.status == "ACTIVE",
                )
                .order_by(TenantMembership.membership_id)
                .limit(1001)
            )
        ]
        for model, kind, id_column in (
            (Department, "DEPARTMENT", Department.department_id),
            (Role, "ROLE", Role.role_id),
        ):
            catalog.extend(
                dict(subject_type=kind, subject_id=identifier, display_name=name)
                for identifier, name in db.execute(
                    select(id_column, model.name)
                    .where(
                        model.tenant_id == source.tenant_id, model.status == "ACTIVE"
                    )
                    .order_by(id_column)
                    .limit(1001)
                )
            )
        catalog_truncated = False
        bounded_catalog = []
        for kind in ("MEMBERSHIP", "DEPARTMENT", "ROLE"):
            entries = [entry for entry in catalog if entry["subject_type"] == kind]
            catalog_truncated |= len(entries) > 1000
            bounded_catalog.extend(entries[:1000])
        catalog = bounded_catalog
        _, grants, provenance = self._locked_documents_and_grants(db, source)
        legacy_count = sum(g.acl_entry_id not in provenance for g in grants)
        current = draft or effective
        return dict(
            source_id=source.source_id,
            expected_version=current.policy_version if current else 0,
            effective=view(effective),
            draft=view(draft),
            catalog=catalog,
            catalog_truncated=catalog_truncated,
            legacy_unclassified_grant_count=legacy_count,
            requires_legacy_resolution=effective is None and legacy_count > 0,
        )

    @staticmethod
    def _lock_source(db: Session, context: AIBoxIdentityContext) -> KnowledgeSource:
        if "TENANT_ADMIN" not in context.roles:
            raise NasSmbSourceAclPolicyError("SOURCE_ACL_POLICY_ADMIN_REQUIRED")
        tenant_id = context.tenant.tenant_id
        actor = db.scalar(
            select(TenantMembership.membership_id)
            .join(User, User.user_id == TenantMembership.user_id)
            .join(Tenant, Tenant.tenant_id == TenantMembership.tenant_id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.membership_id == context.membership.membership_id,
                TenantMembership.user_id == context.user.user_id,
                TenantMembership.membership_status == "ACTIVE",
                User.status == "ACTIVE",
                Tenant.status == "ACTIVE",
            )
        )
        if actor is None:
            raise NasSmbSourceAclPolicyError("SOURCE_ACL_POLICY_ADMIN_REQUIRED")
        sources = tuple(
            db.scalars(
                select(KnowledgeSource)
                .where(
                    KnowledgeSource.tenant_id == tenant_id,
                    KnowledgeSource.source_type == "NAS_SMB",
                )
                .order_by(KnowledgeSource.source_id)
                .with_for_update()
            )
        )
        if len(sources) != 1:
            raise NasSmbSourceAclPolicyError("SOURCE_ACL_POLICY_SOURCE_UNAVAILABLE")
        return sources[0]

    @staticmethod
    def _validate_subjects(
        db: Session, *, tenant_id: UUID, subjects: tuple[tuple[str, UUID], ...]
    ) -> None:
        if len(subjects) > 100:
            raise NasSmbSourceAclPolicyError("SOURCE_ACL_POLICY_SUBJECT_INVALID")
        seen = set()
        for kind, subject_id in subjects:
            if kind not in {"MEMBERSHIP", "DEPARTMENT", "ROLE"} or not isinstance(
                subject_id, UUID
            ):
                raise NasSmbSourceAclPolicyError("SOURCE_ACL_POLICY_SUBJECT_INVALID")
            if (kind, subject_id) in seen:
                raise NasSmbSourceAclPolicyError("SOURCE_ACL_POLICY_SUBJECT_INVALID")
            seen.add((kind, subject_id))
            if kind == "MEMBERSHIP":
                query = (
                    select(TenantMembership.membership_id)
                    .join(User, User.user_id == TenantMembership.user_id)
                    .where(
                        TenantMembership.tenant_id == tenant_id,
                        TenantMembership.membership_id == subject_id,
                        TenantMembership.membership_status == "ACTIVE",
                        User.status == "ACTIVE",
                    )
                )
            elif kind == "DEPARTMENT":
                query = select(Department.department_id).where(
                    Department.tenant_id == tenant_id,
                    Department.department_id == subject_id,
                    Department.status == "ACTIVE",
                )
            else:
                query = select(Role.role_id).where(
                    Role.tenant_id == tenant_id,
                    Role.role_id == subject_id,
                    Role.status == "ACTIVE",
                )
            if db.scalar(query) is None:
                raise NasSmbSourceAclPolicyError("SOURCE_ACL_POLICY_SUBJECT_INVALID")

    @staticmethod
    def _policies(
        db: Session, source: KnowledgeSource
    ) -> tuple[KnowledgeSourceAclPolicy, ...]:
        return tuple(
            db.scalars(
                select(KnowledgeSourceAclPolicy)
                .where(
                    KnowledgeSourceAclPolicy.tenant_id == source.tenant_id,
                    KnowledgeSourceAclPolicy.source_id == source.source_id,
                )
                .order_by(KnowledgeSourceAclPolicy.policy_version)
                .with_for_update()
            )
        )

    @staticmethod
    def _locked_documents_and_grants(db: Session, source: KnowledgeSource):
        documents = tuple(
            db.scalars(
                select(Document)
                .where(
                    Document.tenant_id == source.tenant_id,
                    Document.source_id == source.source_id,
                    Document.lifecycle_status == "ACTIVE",
                )
                .order_by(Document.document_id)
                .with_for_update()
            )
        )
        ids = tuple(d.document_id for d in documents)
        grants = tuple(
            db.scalars(
                select(KnowledgeAclEntry)
                .where(
                    KnowledgeAclEntry.tenant_id == source.tenant_id,
                    KnowledgeAclEntry.document_id.in_(ids),
                    KnowledgeAclEntry.status == "ACTIVE",
                )
                .order_by(KnowledgeAclEntry.acl_entry_id)
                .with_for_update()
            )
        )
        provenance = {
            p.acl_entry_id: p
            for p in db.scalars(
                select(KnowledgeSourceAclGrantProvenance)
                .where(
                    KnowledgeSourceAclGrantProvenance.tenant_id == source.tenant_id,
                    KnowledgeSourceAclGrantProvenance.source_id == source.source_id,
                )
                .with_for_update()
            )
        }
        return documents, grants, provenance

    @staticmethod
    def _check_drift(db, documents, grants, provenance, effective) -> None:
        if effective is None:
            return
        if effective is not None and any(
            g.acl_entry_id not in provenance
            or provenance[g.acl_entry_id].kind != "SOURCE_POLICY_MANAGED"
            or provenance[g.acl_entry_id].policy_id != effective.policy_id
            for g in grants
        ):
            raise NasSmbSourceAclPolicyError("SOURCE_ACL_PROVENANCE_DRIFT")
        subjects = (
            {
                (s.subject_type, s.membership_id or s.department_id or s.role_id)
                for s in db.scalars(
                    select(KnowledgeSourceAclPolicySubject).where(
                        KnowledgeSourceAclPolicySubject.tenant_id
                        == effective.tenant_id,
                        KnowledgeSourceAclPolicySubject.policy_id
                        == effective.policy_id,
                    )
                )
            }
            if effective.status == "ACTIVE"
            else set()
        )
        for document in documents:
            current = [g for g in grants if g.document_id == document.document_id]
            actual = {
                (g.subject_type, g.membership_id or g.department_id or g.role_id)
                for g in current
            }
            if actual != subjects or len(current) != len(subjects):
                raise NasSmbSourceAclPolicyError("SOURCE_ACL_PROVENANCE_DRIFT")

    @staticmethod
    def _audit(db, context, source, policy, operation, count):
        db.add(
            Event(
                event_type=f"knowledge_source.acl_policy.{operation}",
                tenant_id=source.tenant_id,
                actor_type="USER",
                actor_id=context.user.user_id,
                source="gateway",
                severity="INFO",
                sensitivity="STANDARD",
                resource_type="knowledge_source",
                resource_id=str(source.source_id),
                payload={
                    "policy_id": str(policy.policy_id),
                    "policy_version": policy.policy_version,
                    "operation": operation.upper(),
                    "result": "SUCCEEDED",
                    "document_count": count,
                },
            )
        )

    def activate(
        self,
        db: Session,
        *,
        context: AIBoxIdentityContext,
        expected_version: int,
        legacy_resolution: str = "NONE",
    ) -> KnowledgeSourceAclPolicy:
        try:
            source = self._lock_source(db, context)
            policies = self._policies(db, source)
            draft = next((p for p in policies if p.status == "DRAFT"), None)
            effective = next(
                (p for p in policies if p.status in {"ACTIVE", "REVOKED"}), None
            )
            if (
                type(expected_version) is not int
                or draft is None
                or draft.policy_version != expected_version
            ):
                raise NasSmbSourceAclPolicyError("SOURCE_ACL_POLICY_VERSION_CONFLICT")
            # Plan-Item: V1-INTEGRATED-DELIVERY. Exact locked DRAFT is the
            # authority: token renewal (iat) cannot replace authentication.
            identity = getattr(context, "external_identity", None)
            auth_time = getattr(identity, "auth_time", None)
            issued_at = getattr(identity, "issued_at", None)
            bound = max(draft.created_at, draft.updated_at)
            if (
                type(auth_time) is not int
                or type(issued_at) is not int
                or auth_time < 0
                or auth_time > issued_at
                or bound.tzinfo is None
                or bound.utcoffset() is None
                or auth_time <= bound.timestamp()
            ):
                raise NasSmbSourceAclPolicyError("SOURCE_ACL_POLICY_REAUTH_REQUIRED")
            if legacy_resolution not in {
                "NONE",
                "SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS",
            }:
                raise NasSmbSourceAclPolicyError(
                    "SOURCE_ACL_POLICY_LEGACY_RESOLUTION_INVALID"
                )
            rows = tuple(
                db.scalars(
                    select(KnowledgeSourceAclPolicySubject).where(
                        KnowledgeSourceAclPolicySubject.tenant_id == source.tenant_id,
                        KnowledgeSourceAclPolicySubject.policy_id == draft.policy_id,
                    )
                )
            )
            subjects = tuple(
                (s.subject_type, s.membership_id or s.department_id or s.role_id)
                for s in rows
            )
            if not subjects:
                raise NasSmbSourceAclPolicyError("SOURCE_ACL_POLICY_SUBJECT_INVALID")
            self._validate_subjects(db, tenant_id=source.tenant_id, subjects=subjects)
            documents, grants, provenance = self._locked_documents_and_grants(
                db, source
            )
            self._check_drift(db, documents, grants, provenance, effective)
            if (
                effective is None
                and grants
                and legacy_resolution != "SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS"
            ):
                raise NasSmbSourceAclPolicyError(
                    "SOURCE_ACL_POLICY_LEGACY_RESOLUTION_REQUIRED"
                )
            now = utcnow()
            for grant in grants:
                if effective is None:
                    if grant.acl_entry_id in provenance:
                        raise NasSmbSourceAclPolicyError("SOURCE_ACL_PROVENANCE_DRIFT")
                    db.add(
                        KnowledgeSourceAclGrantProvenance(
                            tenant_id=source.tenant_id,
                            source_id=source.source_id,
                            policy_id=draft.policy_id,
                            document_id=grant.document_id,
                            acl_entry_id=grant.acl_entry_id,
                            kind="LEGACY_SUPERSEDED",
                        )
                    )
                grant.status = "REVOKED"
                grant.revoked_at = now
                grant.updated_at = now
            if effective is not None:
                effective.status = "SUPERSEDED"
                effective.updated_at = now
                db.flush()  # release effective slot before activating replacement
            field = {
                "MEMBERSHIP": "membership_id",
                "DEPARTMENT": "department_id",
                "ROLE": "role_id",
            }
            for document in documents:
                for kind, subject_id in subjects:
                    grant = KnowledgeAclEntry(
                        tenant_id=source.tenant_id,
                        knowledge_base_id=document.knowledge_base_id,
                        document_id=document.document_id,
                        subject_type=kind,
                        **{field[kind]: subject_id},
                        created_by_membership_id=context.membership.membership_id,
                    )
                    db.add(grant)
                    db.flush()
                    db.add(
                        KnowledgeSourceAclGrantProvenance(
                            tenant_id=source.tenant_id,
                            source_id=source.source_id,
                            policy_id=draft.policy_id,
                            document_id=document.document_id,
                            acl_entry_id=grant.acl_entry_id,
                            kind="SOURCE_POLICY_MANAGED",
                        )
                    )
            draft.status = "ACTIVE"
            draft.activated_at = now
            draft.updated_at = now
            draft.legacy_resolution = legacy_resolution
            self._audit(db, context, source, draft, "activated", len(documents))
            db.commit()
            return draft
        except Exception:
            db.rollback()
            raise

    def revoke(
        self, db: Session, *, context: AIBoxIdentityContext, expected_version: int
    ) -> KnowledgeSourceAclPolicy:
        try:
            source = self._lock_source(db, context)
            policies = self._policies(db, source)
            active = next((p for p in policies if p.status == "ACTIVE"), None)
            if (
                type(expected_version) is not int
                or active is None
                or active.policy_version != expected_version
            ):
                raise NasSmbSourceAclPolicyError("SOURCE_ACL_POLICY_VERSION_CONFLICT")
            documents, grants, provenance = self._locked_documents_and_grants(
                db, source
            )
            self._check_drift(db, documents, grants, provenance, active)
            now = utcnow()
            for grant in grants:
                grant.status = "REVOKED"
                grant.revoked_at = now
                grant.updated_at = now
            for policy in policies:
                if policy.status == "DRAFT":
                    policy.status = "SUPERSEDED"
                    policy.updated_at = now
            active.status = "REVOKED"
            active.revoked_at = now
            active.updated_at = now
            self._audit(db, context, source, active, "revoked", len(documents))
            db.commit()
            return active
        except Exception:
            db.rollback()
            raise

    def save_draft(
        self,
        db: Session,
        *,
        context: AIBoxIdentityContext,
        expected_version: int,
        subjects: tuple[tuple[str, UUID], ...],
    ) -> KnowledgeSourceAclPolicy:
        try:
            source = self._lock_source(db, context)
            policies = self._policies(db, source)
            draft = next((p for p in policies if p.status == "DRAFT"), None)
            effective = next(
                (p for p in policies if p.status in {"ACTIVE", "REVOKED"}), None
            )
            current = draft or effective
            if type(expected_version) is not int or expected_version != (
                current.policy_version if current else 0
            ):
                raise NasSmbSourceAclPolicyError("SOURCE_ACL_POLICY_VERSION_CONFLICT")
            self._validate_subjects(db, tenant_id=source.tenant_id, subjects=subjects)
            if effective is not None:
                documents, grants, provenance = self._locked_documents_and_grants(
                    db, source
                )
                self._check_drift(db, documents, grants, provenance, effective)
            now = utcnow()
            if draft is not None:
                draft.status = "SUPERSEDED"
                draft.updated_at = now
                db.flush()  # release one-DRAFT unique slot before inserting the new version
            policy = KnowledgeSourceAclPolicy(
                tenant_id=source.tenant_id,
                source_id=source.source_id,
                policy_version=max((p.policy_version for p in policies), default=0) + 1,
                status="DRAFT",
                legacy_resolution="NONE",
                created_by_membership_id=context.membership.membership_id,
            )
            db.add(policy)
            db.flush()
            field = {
                "MEMBERSHIP": "membership_id",
                "DEPARTMENT": "department_id",
                "ROLE": "role_id",
            }
            for kind, subject_id in subjects:
                db.add(
                    KnowledgeSourceAclPolicySubject(
                        tenant_id=source.tenant_id,
                        policy_id=policy.policy_id,
                        subject_type=kind,
                        **{field[kind]: subject_id},
                    )
                )
            db.add(
                Event(
                    event_type="knowledge_source.acl_policy.draft_saved",
                    tenant_id=source.tenant_id,
                    actor_type="USER",
                    actor_id=context.user.user_id,
                    source="gateway",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="knowledge_source",
                    resource_id=str(source.source_id),
                    payload={
                        "policy_id": str(policy.policy_id),
                        "policy_version": policy.policy_version,
                        "operation": "SAVE_DRAFT",
                        "result": "SUCCEEDED",
                        "subject_count": len(subjects),
                    },
                )
            )
            db.commit()
            return policy
        except Exception:
            db.rollback()
            raise
