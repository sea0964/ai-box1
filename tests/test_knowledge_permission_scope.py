from __future__ import annotations

import os
from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.auth import ExternalIdentity
from app.context_services import AIBoxIdentityContext
from app.knowledge_permission_scope import (
    KnowledgePermissionScopeService,
    KnowledgeScopeDecision,
)
from app.models import (
    Department,
    Document,
    DocumentVersion,
    KnowledgeAclEntry,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    KnowledgeSourceSyncState,
    KnowledgeSourceAclGrantProvenance,
    MembershipRole,
    Role,
    Tenant,
    TenantMembership,
    User,
    secret_records,
)


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


def identity(subject: str) -> ExternalIdentity:
    return ExternalIdentity(
        provider="KEYCLOAK",
        issuer="https://identity.example.test/realms/aibox",
        subject=subject,
        username=subject,
        email=None,
        assurance="STANDARD",
        # Fresh authentication so NAS ACL activation passes the PM79 reauthentication gate.
        auth_time=FRESH_AUTH_TIME,
        issued_at=FRESH_AUTH_TIME,
    )


FRESH_AUTH_TIME = int(__import__("time").time()) + 3600


def seed_ready_runtime(session: Session) -> dict[str, object]:
    tenant = Tenant(name="Tenant A", status="ACTIVE")
    other_tenant = Tenant(name="Tenant B", status="ACTIVE")
    user = User(primary_display_name="User A", status="ACTIVE")
    other_user = User(primary_display_name="User B", status="ACTIVE")
    outsider_user = User(primary_display_name="Outsider", status="ACTIVE")
    session.add_all([tenant, other_tenant, user, other_user, outsider_user])
    session.flush()
    department = Department(tenant_id=tenant.tenant_id, name="Sales", status="ACTIVE")
    role = Role(tenant_id=tenant.tenant_id, name="KNOWLEDGE_READER", status="ACTIVE")
    session.add_all([department, role])
    session.flush()
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        department_id=department.department_id,
        membership_status="ACTIVE",
    )
    other_membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=other_user.user_id,
        membership_status="ACTIVE",
    )
    outsider_membership = TenantMembership(
        tenant_id=other_tenant.tenant_id,
        user_id=outsider_user.user_id,
        membership_status="ACTIVE",
    )
    session.add_all([membership, other_membership, outsider_membership])
    session.flush()
    session.add(
        MembershipRole(
            tenant_id=tenant.tenant_id,
            membership_id=membership.membership_id,
            role_id=role.role_id,
        )
    )
    base = KnowledgeBase(tenant_id=tenant.tenant_id, name="Knowledge", status="ACTIVE")
    session.add(base)
    session.flush()
    now = datetime.now(timezone.utc)
    credential_ref = uuid4()
    session.execute(
        secret_records.insert().values(
            secret_id=credential_ref,
            tenant_id=tenant.tenant_id,
            secret_type="DIFY_DATASET_SERVICE_TOKEN",
            status="ACTIVE",
            key_version="v1",
            ciphertext=b"fixture",
            data_nonce=b"fixture",
            wrapped_dek=b"fixture",
            wrap_nonce=b"fixture",
            created_at=now,
            updated_at=now,
        )
    )
    binding = KnowledgeRuntimeBinding(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-1",
        runtime_dataset_id="dataset-1",
        credential_ref=credential_ref,
        status="ACTIVE",
        last_validated_at=now,
    )
    document = Document(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        title="Private document",
        created_by_membership_id=membership.membership_id,
        lifecycle_status="ACTIVE",
    )
    session.add_all([binding, document])
    session.flush()
    version = DocumentVersion(
        document_id=document.document_id,
        version_number=1,
        content_hash="a" * 64,
        readiness_status="READY",
        active_from=now,
    )
    session.add(version)
    session.flush()
    document.active_document_version_id = version.document_version_id
    mapping = KnowledgeRuntimeMapping(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        document_id=document.document_id,
        document_version_id=version.document_version_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-1",
        runtime_dataset_id="dataset-1",
        runtime_document_id="runtime-document-1",
        status="READY",
        last_validated_at=now,
    )
    session.add(mapping)
    session.commit()
    context = AIBoxIdentityContext(
        external_identity=identity("user-a"),
        user=user,
        membership=membership,
        tenant=tenant,
        roles=["UNTRUSTED_CONTEXT_ROLE_NAME"],
    )
    other_context = AIBoxIdentityContext(
        external_identity=identity("user-b"),
        user=other_user,
        membership=other_membership,
        tenant=tenant,
        roles=[],
    )
    outsider_context = AIBoxIdentityContext(
        external_identity=identity("outsider"),
        user=outsider_user,
        membership=outsider_membership,
        tenant=other_tenant,
        roles=[],
    )
    return locals()


def grant(
    data: dict[str, object],
    *,
    subject_type: str,
    document: bool,
    subject_for_other_membership: bool = False,
) -> KnowledgeAclEntry:
    values: dict[str, object] = {
        "tenant_id": data["tenant"].tenant_id,
        "knowledge_base_id": data["base"].knowledge_base_id,
        "document_id": data["document"].document_id if document else None,
        "subject_type": subject_type,
        "created_by_membership_id": data["membership"].membership_id,
    }
    if subject_type == "MEMBERSHIP":
        subject = (
            data["other_membership"]
            if subject_for_other_membership
            else data["membership"]
        )
        values["membership_id"] = subject.membership_id
    elif subject_type == "DEPARTMENT":
        values["department_id"] = data["department"].department_id
    elif subject_type == "ROLE":
        values["role_id"] = data["role"].role_id
    return KnowledgeAclEntry(**values)


def _activate_nas_policy(session, data):
    from app.nas_smb_source_acl_policy_service import NasSmbSourceAclPolicyService

    attach_external_source(session, data, source_type="NAS_SMB")
    session.add(grant(data, subject_type="TENANT", document=False))
    session.commit()
    service = NasSmbSourceAclPolicyService()
    admin = replace(data["context"], roles=["TENANT_ADMIN"])
    service.save_draft(
        session,
        context=admin,
        expected_version=0,
        subjects=(("MEMBERSHIP", data["other_membership"].membership_id),),
    )
    service.activate(session, context=admin, expected_version=1)
    return service, admin


def test_nas_source_revoke_denies_even_with_tenant_kb_grant():
    with Session(ENGINE, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        service, admin = _activate_nas_policy(session, data)
        service.revoke(session, context=admin, expected_version=1)
        scope = KnowledgePermissionScopeService.resolve(
            session, context=data["other_context"]
        )
        assert scope.decision == KnowledgeScopeDecision.DENIED
        assert scope.targets == ()


def test_nas_source_missing_managed_provenance_denies_document():
    with Session(ENGINE, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        _activate_nas_policy(session, data)
        for provenance in session.scalars(select(KnowledgeSourceAclGrantProvenance)):
            session.delete(provenance)
        session.commit()
        scope = KnowledgePermissionScopeService.resolve(
            session, context=data["other_context"]
        )
        assert scope.decision == KnowledgeScopeDecision.DENIED
        assert scope.targets == ()


def test_nas_source_unmanaged_grant_does_not_expand_policy_authority():
    with Session(ENGINE, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        _activate_nas_policy(session, data)
        session.add(grant(data, subject_type="TENANT", document=True))
        session.commit()
        scope = KnowledgePermissionScopeService.resolve(
            session, context=data["context"]
        )
        assert scope.decision == KnowledgeScopeDecision.DENIED
        assert scope.targets == ()


def test_nas_source_activation_probe_uses_authorized_non_creator_witness():
    with Session(ENGINE, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        _activate_nas_policy(session, data)
        data["mapping"].status = "BUILDING"
        session.commit()
        target = KnowledgePermissionScopeService.resolve_activation_target(
            session,
            tenant_id=data["tenant"].tenant_id,
            runtime_mapping_id=data["mapping"].mapping_id,
        )
        assert target is not None
        assert target.allowed_runtime_mapping_ids == (data["mapping"].mapping_id,)


def attach_external_source(
    session: Session,
    data: dict[str, object],
    *,
    source_type: str = "GOOGLE_DRIVE",
    source_health: str = "HEALTHY",
    sync_status: str | None = "HEALTHY",
) -> tuple[KnowledgeSource, KnowledgeSourceSyncState | None]:
    source = KnowledgeSource(
        tenant_id=data["tenant"].tenant_id,
        knowledge_base_id=data["base"].knowledge_base_id,
        source_type=source_type,
        source_name="External source",
        health_status=source_health,
        freshness_status="STALE" if source_health != "HEALTHY" else "CURRENT",
    )
    session.add(source)
    session.flush()
    data["document"].source_id = source.source_id

    sync_state = None
    if sync_status is not None:
        sync_state = KnowledgeSourceSyncState(
            tenant_id=data["tenant"].tenant_id,
            source_id=source.source_id,
            scope_kind=(
                "GOOGLE_DRIVE_FOLDER" if source_type == "GOOGLE_DRIVE" else "SMB_SHARE"
            ),
            scope_ref="external-scope",
            change_cursor="cursor-1",
            sync_generation=1,
            status=sync_status,
            last_successful_sync_at=datetime.now(timezone.utc),
            last_error_code=(
                "GOOGLE_DRIVE:OAUTH_REFRESH_REVOKED"
                if sync_status == "AUTH_REQUIRED"
                else (
                    "CONNECTOR:TEMPORARILY_UNAVAILABLE"
                    if sync_status == "DEGRADED"
                    else None
                )
            ),
        )
        session.add(sync_state)
    session.commit()
    return source, sync_state


def test_private_membership_scope_returns_only_current_ready_mapping() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        session.add(grant(data, subject_type="MEMBERSHIP", document=True))
        session.commit()

        scope = KnowledgePermissionScopeService.resolve(
            session, context=data["context"]
        )
        denied = KnowledgePermissionScopeService.resolve(
            session,
            context=data["other_context"],
        )
        cross_tenant = KnowledgePermissionScopeService.resolve(
            session,
            context=data["outsider_context"],
        )

        assert scope.tenant_id == data["tenant"].tenant_id
        assert scope.membership_id == data["membership"].membership_id
        assert scope.is_empty is False
        assert len(scope.targets) == 1
        assert scope.targets[0].runtime_type == "DIFY"
        assert scope.targets[0].runtime_generation_id == "generation-1"
        assert scope.targets[0].runtime_dataset_id == "dataset-1"
        assert scope.targets[0].allowed_runtime_mapping_ids == (
            data["mapping"].mapping_id,
        )
        assert denied.is_empty is True
        assert denied.targets == ()
        assert cross_tenant.is_empty is True


def test_knowledge_base_scoped_target_carries_exact_product_binding() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        session.add(grant(data, subject_type="MEMBERSHIP", document=True))
        session.commit()

        scope = KnowledgePermissionScopeService.resolve(
            session,
            context=data["context"],
            knowledge_base_id=data["base"].knowledge_base_id,
        )

        assert scope.decision is KnowledgeScopeDecision.AUTHORIZED
        assert len(scope.targets) == 1
        target = scope.targets[0]
        assert target.knowledge_base_id == data["base"].knowledge_base_id
        assert target.binding_id == data["binding"].binding_id
        assert target.allowed_runtime_mapping_ids == (data["mapping"].mapping_id,)


def test_knowledge_base_scope_never_mixes_another_runtime_dataset() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        second_base = KnowledgeBase(
            tenant_id=data["tenant"].tenant_id,
            name="Second Knowledge",
            status="ACTIVE",
        )
        session.add(second_base)
        session.flush()
        now = datetime.now(timezone.utc)
        second_binding = KnowledgeRuntimeBinding(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=second_base.knowledge_base_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-2",
            runtime_dataset_id="dataset-2",
            credential_ref=data["credential_ref"],
            status="ACTIVE",
            last_validated_at=now,
        )
        second_document = Document(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=second_base.knowledge_base_id,
            title="Second document",
            created_by_membership_id=data["membership"].membership_id,
            lifecycle_status="ACTIVE",
        )
        session.add_all([second_binding, second_document])
        session.flush()
        second_version = DocumentVersion(
            document_id=second_document.document_id,
            version_number=1,
            content_hash="b" * 64,
            readiness_status="READY",
            active_from=now,
        )
        session.add(second_version)
        session.flush()
        second_document.active_document_version_id = second_version.document_version_id
        second_mapping = KnowledgeRuntimeMapping(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=second_base.knowledge_base_id,
            document_id=second_document.document_id,
            document_version_id=second_version.document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-2",
            runtime_dataset_id="dataset-2",
            runtime_document_id="runtime-document-2",
            status="READY",
            last_validated_at=now,
        )
        session.add_all(
            [
                grant(data, subject_type="MEMBERSHIP", document=True),
                second_mapping,
                KnowledgeAclEntry(
                    tenant_id=data["tenant"].tenant_id,
                    knowledge_base_id=second_base.knowledge_base_id,
                    document_id=second_document.document_id,
                    subject_type="MEMBERSHIP",
                    membership_id=data["membership"].membership_id,
                    created_by_membership_id=data["membership"].membership_id,
                ),
            ]
        )
        session.commit()

        first_scope = KnowledgePermissionScopeService.resolve(
            session,
            context=data["context"],
            knowledge_base_id=data["base"].knowledge_base_id,
        )
        second_scope = KnowledgePermissionScopeService.resolve(
            session,
            context=data["context"],
            knowledge_base_id=second_base.knowledge_base_id,
        )

        assert [target.runtime_dataset_id for target in first_scope.targets] == [
            "dataset-1"
        ]
        assert first_scope.targets[0].allowed_runtime_mapping_ids == (
            data["mapping"].mapping_id,
        )
        assert [target.runtime_dataset_id for target in second_scope.targets] == [
            "dataset-2"
        ]
        assert second_scope.targets[0].allowed_runtime_mapping_ids == (
            second_mapping.mapping_id,
        )


def test_knowledge_base_scoped_decision_separates_denied_from_not_found() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)

        denied = KnowledgePermissionScopeService.resolve(
            session,
            context=data["context"],
            knowledge_base_id=data["base"].knowledge_base_id,
        )
        cross_tenant = KnowledgePermissionScopeService.resolve(
            session,
            context=data["outsider_context"],
            knowledge_base_id=data["base"].knowledge_base_id,
        )
        missing = KnowledgePermissionScopeService.resolve(
            session,
            context=data["context"],
            knowledge_base_id=uuid4(),
        )

        assert denied.decision is KnowledgeScopeDecision.DENIED
        assert denied.targets == ()
        assert cross_tenant.decision is KnowledgeScopeDecision.NOT_FOUND
        assert cross_tenant.targets == ()
        assert missing.decision is KnowledgeScopeDecision.NOT_FOUND
        assert missing.targets == ()


@pytest.mark.parametrize("grant_level", ["base", "document"])
def test_matching_grant_is_authorized_even_when_ready_allowlist_is_empty(
    grant_level: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        data["mapping"].status = "FAILED"
        data["mapping"].last_error = "INGEST:FAILED"
        session.add(
            grant(
                data,
                subject_type="MEMBERSHIP",
                document=grant_level == "document",
            )
        )
        session.commit()

        scope = KnowledgePermissionScopeService.resolve(
            session,
            context=data["context"],
            knowledge_base_id=data["base"].knowledge_base_id,
        )

        assert scope.decision is KnowledgeScopeDecision.AUTHORIZED
        assert scope.targets == ()


@pytest.mark.parametrize("subject_type", ["TENANT", "DEPARTMENT", "ROLE"])
def test_knowledge_base_acl_inheritance_supports_active_subjects(
    subject_type: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        session.add(grant(data, subject_type=subject_type, document=False))
        session.commit()

        scope = KnowledgePermissionScopeService.resolve(
            session, context=data["context"]
        )

        assert scope.targets[0].allowed_runtime_mapping_ids == (
            data["mapping"].mapping_id,
        )


def test_active_document_acl_overrides_tenant_wide_base_grant() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        session.add_all(
            [
                grant(data, subject_type="TENANT", document=False),
                grant(
                    data,
                    subject_type="MEMBERSHIP",
                    document=True,
                    subject_for_other_membership=True,
                ),
            ]
        )
        session.commit()

        denied = KnowledgePermissionScopeService.resolve(
            session,
            context=data["context"],
        )
        allowed = KnowledgePermissionScopeService.resolve(
            session,
            context=data["other_context"],
        )

        assert denied.is_empty is True
        assert allowed.targets[0].allowed_runtime_mapping_ids == (
            data["mapping"].mapping_id,
        )


def test_untrusted_context_role_names_do_not_grant_product_acl() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        session.add(grant(data, subject_type="ROLE", document=False))
        session.commit()

        spoofed = replace(
            data["other_context"],
            roles=[data["role"].name],
        )
        scope = KnowledgePermissionScopeService.resolve(session, context=spoofed)

        assert scope.is_empty is True


@pytest.mark.parametrize(
    ("subject_type", "disable"),
    [
        ("TENANT", "tenant"),
        ("TENANT", "user"),
        ("MEMBERSHIP", "membership"),
        ("DEPARTMENT", "department"),
        ("ROLE", "role"),
    ],
)
def test_inactive_identity_subjects_fail_closed(
    subject_type: str, disable: str
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        session.add(grant(data, subject_type=subject_type, document=True))
        if disable == "membership":
            data["membership"].membership_status = "DISABLED"
        else:
            data[disable].status = "INACTIVE"
        session.commit()

        scope = KnowledgePermissionScopeService.resolve(
            session, context=data["context"]
        )

        assert scope.is_empty is True


@pytest.mark.parametrize(
    "failure", ["old_generation", "failed_mapping", "processing_version"]
)
def test_noncurrent_or_nonready_product_state_is_excluded(failure: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        session.add(grant(data, subject_type="MEMBERSHIP", document=True))
        if failure == "old_generation":
            data["binding"].status = "RETIRED"
        elif failure == "failed_mapping":
            data["mapping"].status = "FAILED"
        else:
            data["version"].readiness_status = "PROCESSING"
        session.commit()

        scope = KnowledgePermissionScopeService.resolve(
            session, context=data["context"]
        )

        assert scope.is_empty is True


@pytest.mark.parametrize(
    ("source_health", "sync_status"),
    [
        ("AUTH_REQUIRED", "HEALTHY"),
        ("HEALTHY", "AUTH_REQUIRED"),
        ("AUTH_REQUIRED", "AUTH_REQUIRED"),
        ("HEALTHY", None),
    ],
)
def test_google_drive_authorization_loss_excludes_ready_mapping_without_acl_denial(
    source_health: str,
    sync_status: str | None,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        session.add(grant(data, subject_type="MEMBERSHIP", document=True))
        attach_external_source(
            session,
            data,
            source_health=source_health,
            sync_status=sync_status,
        )

        scope = KnowledgePermissionScopeService.resolve(
            session,
            context=data["context"],
            knowledge_base_id=data["base"].knowledge_base_id,
        )

        assert scope.decision is KnowledgeScopeDecision.AUTHORIZED
        assert scope.targets == ()


def test_google_drive_degraded_last_known_good_remains_retrieval_eligible() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        session.add(grant(data, subject_type="MEMBERSHIP", document=True))
        attach_external_source(
            session,
            data,
            source_health="DEGRADED",
            sync_status="DEGRADED",
        )

        scope = KnowledgePermissionScopeService.resolve(
            session,
            context=data["context"],
            knowledge_base_id=data["base"].knowledge_base_id,
        )

        assert scope.targets[0].allowed_runtime_mapping_ids == (
            data["mapping"].mapping_id,
        )


def test_non_google_connector_authorization_state_keeps_existing_scope_semantics() -> (
    None
):
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        session.add(grant(data, subject_type="MEMBERSHIP", document=True))
        attach_external_source(
            session,
            data,
            source_type="SMB",
            source_health="AUTH_REQUIRED",
            sync_status="AUTH_REQUIRED",
        )

        scope = KnowledgePermissionScopeService.resolve(
            session,
            context=data["context"],
            knowledge_base_id=data["base"].knowledge_base_id,
        )

        assert scope.targets[0].allowed_runtime_mapping_ids == (
            data["mapping"].mapping_id,
        )


def test_revoked_google_drive_mapping_is_removed_while_manual_mapping_survives() -> (
    None
):
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        session.add(grant(data, subject_type="MEMBERSHIP", document=True))
        attach_external_source(
            session,
            data,
            source_health="AUTH_REQUIRED",
            sync_status="AUTH_REQUIRED",
        )
        now = datetime.now(timezone.utc)
        manual_document = Document(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=data["base"].knowledge_base_id,
            title="Manual document",
            created_by_membership_id=data["membership"].membership_id,
            lifecycle_status="ACTIVE",
        )
        session.add(manual_document)
        session.flush()
        manual_version = DocumentVersion(
            document_id=manual_document.document_id,
            version_number=1,
            content_hash="b" * 64,
            readiness_status="READY",
            active_from=now,
        )
        session.add(manual_version)
        session.flush()
        manual_document.active_document_version_id = manual_version.document_version_id
        manual_mapping = KnowledgeRuntimeMapping(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=data["base"].knowledge_base_id,
            document_id=manual_document.document_id,
            document_version_id=manual_version.document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-1",
            runtime_dataset_id="dataset-1",
            runtime_document_id="runtime-document-manual",
            status="READY",
            last_validated_at=now,
        )
        manual_acl = KnowledgeAclEntry(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=data["base"].knowledge_base_id,
            document_id=manual_document.document_id,
            subject_type="MEMBERSHIP",
            membership_id=data["membership"].membership_id,
            created_by_membership_id=data["membership"].membership_id,
            status="ACTIVE",
        )
        session.add_all([manual_mapping, manual_acl])
        session.commit()

        scope = KnowledgePermissionScopeService.resolve(
            session,
            context=data["context"],
            knowledge_base_id=data["base"].knowledge_base_id,
        )

        assert len(scope.targets) == 1
        assert scope.targets[0].allowed_runtime_mapping_ids == (
            manual_mapping.mapping_id,
        )


def test_activation_target_allows_only_exact_acl_scoped_building_mapping() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        data["document"].active_document_version_id = None
        data["version"].readiness_status = "PROCESSING"
        data["version"].active_from = None
        data["mapping"].status = "BUILDING"
        data["mapping"].last_validated_at = None
        session.add(grant(data, subject_type="MEMBERSHIP", document=True))
        session.commit()

        ordinary = KnowledgePermissionScopeService.resolve(
            session,
            context=data["context"],
        )
        target = KnowledgePermissionScopeService.resolve_activation_target(
            session,
            tenant_id=data["tenant"].tenant_id,
            runtime_mapping_id=data["mapping"].mapping_id,
        )

        assert ordinary.is_empty is True
        assert target is not None
        assert target.runtime_type == "DIFY"
        assert target.runtime_generation_id == "generation-1"
        assert target.runtime_dataset_id == "dataset-1"
        assert target.allowed_runtime_mapping_ids == (data["mapping"].mapping_id,)


@pytest.mark.parametrize(
    "deny",
    ["membership_disabled", "acl_revoked", "document_override", "stale_binding"],
)
def test_activation_target_fails_closed_when_product_authorization_is_invalid(
    deny: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_ready_runtime(session)
        data["document"].active_document_version_id = None
        data["version"].readiness_status = "PROCESSING"
        data["version"].active_from = None
        data["mapping"].status = "BUILDING"
        data["mapping"].last_validated_at = None
        base_grant = grant(data, subject_type="TENANT", document=False)
        session.add(base_grant)
        if deny == "membership_disabled":
            data["membership"].membership_status = "DISABLED"
        elif deny == "acl_revoked":
            base_grant.status = "REVOKED"
            base_grant.revoked_at = datetime.now(timezone.utc)
        elif deny == "document_override":
            session.add(
                grant(
                    data,
                    subject_type="MEMBERSHIP",
                    document=True,
                    subject_for_other_membership=True,
                )
            )
        else:
            data["binding"].status = "RETIRED"
        session.commit()

        target = KnowledgePermissionScopeService.resolve_activation_target(
            session,
            tenant_id=data["tenant"].tenant_id,
            runtime_mapping_id=data["mapping"].mapping_id,
        )

        assert target is None
