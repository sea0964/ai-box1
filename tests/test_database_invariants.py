from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

# These tests deliberately exercise PostgreSQL-specific constraints and advisory locks.
if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip("database integration tests require RUN_DATABASE_INTEGRATION=1", allow_module_level=True)

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")
os.environ.setdefault("DEPLOYMENT_MODE", "CUSTOMER_OWNED_CLOUD_PRIVATE")
os.environ.setdefault("DEPLOYMENT_ENVIRONMENT", "TEST")

from app.auth import ExternalIdentity
from app.main import bootstrap_tenant
from app.models import (
    CitationEvidenceMapping,
    Conversation,
    Department,
    Deployment,
    Document,
    DocumentVersion,
    Event,
    IdentityLink,
    Instance,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    Message,
    MessageCitation,
    MembershipRole,
    Role,
    Tenant,
    TenantMembership,
    UploadedFile,
    User,
    secret_records,
)
from app.schemas import TenantBootstrapRequest
from app.runtime_binding import (
    RuntimeBindingError,
    RuntimeBindingErrorCode,
    RuntimeBindingFailureCode,
    RuntimeBindingResolver,
    RuntimeBindingService,
)


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)


def reset_domain_state() -> None:
    with ENGINE.begin() as connection:
        connection.execute(
            text(
                """
                TRUNCATE TABLE
                    events,
                    message_citations,
                    messages,
                    conversations,
                    citation_evidence_mappings,
                    knowledge_runtime_mappings,
                    knowledge_runtime_bindings,
                    secret_records,
                    uploaded_files,
                    document_versions,
                    documents,
                    knowledge_sources,
                    knowledge_bases,
                    identity_links,
                    membership_roles,
                    tenant_memberships,
                    roles,
                    departments,
                    instances,
                    deployments,
                    users,
                    tenants
                CASCADE
                """
            )
        )


@pytest.fixture(autouse=True)
def clean_database() -> None:
    reset_domain_state()
    yield
    reset_domain_state()


def seed_two_tenants(session: Session) -> dict[str, object]:
    tenant_a = Tenant(name="Tenant A", status="ACTIVE")
    tenant_b = Tenant(name="Tenant B", status="ACTIVE")
    user_a = User(primary_display_name="User A", status="ACTIVE")
    user_b = User(primary_display_name="User B", status="ACTIVE")
    session.add_all([tenant_a, tenant_b, user_a, user_b])
    session.flush()

    department_a = Department(tenant_id=tenant_a.tenant_id, name="Dept A", status="ACTIVE")
    department_b = Department(tenant_id=tenant_b.tenant_id, name="Dept B", status="ACTIVE")
    role_a = Role(tenant_id=tenant_a.tenant_id, name="Role A", status="ACTIVE")
    role_b = Role(tenant_id=tenant_b.tenant_id, name="Role B", status="ACTIVE")
    membership_a = TenantMembership(
        tenant_id=tenant_a.tenant_id,
        user_id=user_a.user_id,
        membership_status="ACTIVE",
    )
    membership_b = TenantMembership(
        tenant_id=tenant_b.tenant_id,
        user_id=user_b.user_id,
        membership_status="ACTIVE",
    )
    base_a = KnowledgeBase(tenant_id=tenant_a.tenant_id, name="KB A", status="ACTIVE")
    base_b = KnowledgeBase(tenant_id=tenant_b.tenant_id, name="KB B", status="ACTIVE")
    session.add_all(
        [department_a, department_b, role_a, role_b, membership_a, membership_b, base_a, base_b]
    )
    session.flush()

    source_a = KnowledgeSource(
        tenant_id=tenant_a.tenant_id,
        knowledge_base_id=base_a.knowledge_base_id,
        source_type="MANUAL_UPLOAD",
        source_name="Source A",
    )
    source_b = KnowledgeSource(
        tenant_id=tenant_b.tenant_id,
        knowledge_base_id=base_b.knowledge_base_id,
        source_type="MANUAL_UPLOAD",
        source_name="Source B",
    )
    deployment_a = Deployment(
        tenant_id=tenant_a.tenant_id,
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        environment="TEST",
        lifecycle_status="ACTIVE",
        health_status="UNKNOWN",
    )
    session.add_all([source_a, source_b, deployment_a])
    session.flush()

    instance_a = Instance(
        tenant_id=tenant_a.tenant_id,
        deployment_id=deployment_a.deployment_id,
        instance_type="PRIMARY",
        runtime_role="PRIMARY",
        lifecycle_status="ACTIVE",
        health_status="UNKNOWN",
        external_resource_ref={},
    )
    session.add(instance_a)
    session.flush()

    return locals()


def seed_document_versions(session: Session, data: dict[str, object]) -> dict[str, object]:
    base_a_other = KnowledgeBase(
        tenant_id=data["tenant_a"].tenant_id,
        name="KB A Other",
        status="ACTIVE",
    )
    session.add(base_a_other)
    session.flush()

    document_a = Document(
        tenant_id=data["tenant_a"].tenant_id,
        knowledge_base_id=data["base_a"].knowledge_base_id,
        source_id=data["source_a"].source_id,
        title="Document A",
        created_by_membership_id=data["membership_a"].membership_id,
    )
    document_a_other = Document(
        tenant_id=data["tenant_a"].tenant_id,
        knowledge_base_id=base_a_other.knowledge_base_id,
        source_id=None,
        title="Document A Other",
        created_by_membership_id=data["membership_a"].membership_id,
    )
    document_b = Document(
        tenant_id=data["tenant_b"].tenant_id,
        knowledge_base_id=data["base_b"].knowledge_base_id,
        source_id=data["source_b"].source_id,
        title="Document B",
        created_by_membership_id=data["membership_b"].membership_id,
    )
    session.add_all([document_a, document_a_other, document_b])
    session.flush()

    version_a = DocumentVersion(
        document_id=document_a.document_id,
        version_number=1,
        content_hash="a" * 64,
        readiness_status="PROCESSING",
    )
    version_a_other = DocumentVersion(
        document_id=document_a_other.document_id,
        version_number=1,
        content_hash="b" * 64,
        readiness_status="PROCESSING",
    )
    version_b = DocumentVersion(
        document_id=document_b.document_id,
        version_number=1,
        content_hash="c" * 64,
        readiness_status="PROCESSING",
    )
    session.add_all([version_a, version_a_other, version_b])
    session.flush()

    return locals()


def seed_secret_record(session: Session, tenant_id: uuid.UUID) -> uuid.UUID:
    secret_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    session.execute(
        secret_records.insert().values(
            secret_id=secret_id,
            tenant_id=tenant_id,
            secret_type="DIFY_DATASET_SERVICE_TOKEN",
            status="ACTIVE",
            key_version="v1",
            ciphertext=b"ciphertext",
            data_nonce=b"data-nonce-12",
            wrapped_dek=b"wrapped-dek",
            wrap_nonce=b"wrap-nonce12",
            created_at=now,
            updated_at=now,
        )
    )
    return secret_id


def assert_flush_rejected(session: Session, model: object) -> None:
    with pytest.raises(IntegrityError):
        with session.begin_nested():
            session.add(model)
            session.flush()


def test_tenant_bound_foreign_keys_reject_cross_tenant_links() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)

        assert_flush_rejected(
            session,
            TenantMembership(
                tenant_id=data["tenant_a"].tenant_id,
                user_id=data["user_b"].user_id,
                department_id=data["department_b"].department_id,
                membership_status="ACTIVE",
            ),
        )

        assert_flush_rejected(
            session,
            MembershipRole(
                tenant_id=data["tenant_a"].tenant_id,
                membership_id=data["membership_a"].membership_id,
                role_id=data["role_b"].role_id,
            ),
        )

        assert_flush_rejected(
            session,
            KnowledgeSource(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_b"].knowledge_base_id,
                source_type="MANUAL_UPLOAD",
                source_name="Cross Tenant Source",
            ),
        )

        assert_flush_rejected(
            session,
            Document(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                source_id=data["source_b"].source_id,
                title="Cross Tenant Source Document",
                created_by_membership_id=data["membership_a"].membership_id,
            ),
        )

        assert_flush_rejected(
            session,
            Document(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                source_id=data["source_a"].source_id,
                title="Cross Tenant Creator Document",
                created_by_membership_id=data["membership_b"].membership_id,
            ),
        )


def test_event_resource_reference_requires_matching_tenant_context() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)

        assert_flush_rejected(
            session,
            Event(
                event_type="test.invalid_reference",
                tenant_id=None,
                deployment_id=data["deployment_a"].deployment_id,
                source="test",
            ),
        )

        assert_flush_rejected(
            session,
            Event(
                event_type="test.cross_tenant_reference",
                tenant_id=data["tenant_b"].tenant_id,
                instance_id=data["instance_a"].instance_id,
                source="test",
            ),
        )


def test_document_creator_membership_can_be_null_for_system_source() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        document = Document(
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            source_id=data["source_a"].source_id,
            title="System-synced document",
            created_by_membership_id=None,
        )
        session.add(document)
        session.flush()
        assert document.document_id is not None


@pytest.mark.parametrize("lifecycle_status", ["ACTIVE", "DELETING", "DELETED"])
def test_document_cleanup_lifecycle_accepts_only_formal_states(lifecycle_status: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        document = Document(
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            source_id=data["source_a"].source_id,
            title=f"Document {lifecycle_status}",
            lifecycle_status=lifecycle_status,
            created_by_membership_id=data["membership_a"].membership_id,
        )
        session.add(document)
        session.flush()
        assert document.lifecycle_status == lifecycle_status


def test_document_cleanup_lifecycle_rejects_unknown_state() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        assert_flush_rejected(
            session,
            Document(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                source_id=data["source_a"].source_id,
                title="Document invalid lifecycle",
                lifecycle_status="PURGED",
                created_by_membership_id=data["membership_a"].membership_id,
            ),
        )


def test_sprint1_mapping_records_insert_and_citation_cascades() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        records = seed_document_versions(session, data)

        uploaded = UploadedFile(
            tenant_id=data["tenant_a"].tenant_id,
            document_id=records["document_a"].document_id,
            document_version_id=records["version_a"].document_version_id,
            storage_key="tenant-a/originals/document-a/v1",
            original_filename="handbook.pdf",
            mime_type="application/pdf",
            size_bytes=128,
            sha256="d" * 64,
        )
        runtime = KnowledgeRuntimeMapping(
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            document_id=records["document_a"].document_id,
            document_version_id=records["version_a"].document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-a",
            runtime_dataset_id="dataset-a",
            runtime_document_id="runtime-document-a",
            status="READY",
            last_validated_at=datetime.now(timezone.utc),
        )
        session.add_all([uploaded, runtime])
        session.flush()

        citation = CitationEvidenceMapping(
            runtime_mapping_id=runtime.mapping_id,
            runtime_segment_id="segment-a",
            locator_json={"page": 1},
            content_hash="e" * 64,
        )
        session.add(citation)
        session.flush()

        mapping_id = runtime.mapping_id
        session.delete(runtime)
        session.flush()
        assert (
            session.execute(
                text(
                    "SELECT count(*) FROM citation_evidence_mappings "
                    "WHERE runtime_mapping_id = :mapping_id"
                ),
                {"mapping_id": mapping_id},
            ).scalar_one()
            == 0
        )


def test_uploaded_file_rejects_cross_tenant_and_cross_document_links() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        records = seed_document_versions(session, data)

        assert_flush_rejected(
            session,
            UploadedFile(
                tenant_id=data["tenant_a"].tenant_id,
                document_id=records["document_b"].document_id,
                document_version_id=records["version_b"].document_version_id,
                storage_key="invalid/cross-tenant",
                original_filename="invalid.pdf",
                mime_type="application/pdf",
                size_bytes=1,
                sha256="a" * 64,
            ),
        )
        assert_flush_rejected(
            session,
            UploadedFile(
                tenant_id=data["tenant_a"].tenant_id,
                document_id=records["document_a"].document_id,
                document_version_id=records["version_a_other"].document_version_id,
                storage_key="invalid/cross-document",
                original_filename="invalid.pdf",
                mime_type="application/pdf",
                size_bytes=1,
                sha256="a" * 64,
            ),
        )


@pytest.mark.parametrize(
    ("size_bytes", "sha256"),
    [(-1, "a" * 64), (1, "A" * 64), (1, "a" * 63), (1, "g" * 64)],
)
def test_uploaded_file_rejects_invalid_size_and_sha256(size_bytes: int, sha256: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        records = seed_document_versions(session, data)
        assert_flush_rejected(
            session,
            UploadedFile(
                tenant_id=data["tenant_a"].tenant_id,
                document_id=records["document_a"].document_id,
                document_version_id=records["version_a"].document_version_id,
                storage_key=f"invalid/{size_bytes}/{sha256}",
                original_filename="invalid.pdf",
                mime_type="application/pdf",
                size_bytes=size_bytes,
                sha256=sha256,
            ),
        )


def test_runtime_mapping_rejects_cross_tenant_base_and_document_version() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        records = seed_document_versions(session, data)

        assert_flush_rejected(
            session,
            KnowledgeRuntimeMapping(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_b"].knowledge_base_id,
                document_id=records["document_b"].document_id,
                document_version_id=records["version_b"].document_version_id,
                runtime_type="DIFY",
                runtime_generation_id="invalid-cross-tenant",
                status="BUILDING",
            ),
        )
        assert_flush_rejected(
            session,
            KnowledgeRuntimeMapping(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                document_id=records["document_a_other"].document_id,
                document_version_id=records["version_a_other"].document_version_id,
                runtime_type="DIFY",
                runtime_generation_id="invalid-cross-base",
                status="BUILDING",
            ),
        )
        assert_flush_rejected(
            session,
            KnowledgeRuntimeMapping(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                document_id=records["document_a"].document_id,
                document_version_id=records["version_a_other"].document_version_id,
                runtime_type="DIFY",
                runtime_generation_id="invalid-cross-document-version",
                status="BUILDING",
            ),
        )


def test_runtime_binding_rejects_cross_tenant_base_and_credential() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        secret_b = seed_secret_record(session, data["tenant_b"].tenant_id)

        assert_flush_rejected(
            session,
            KnowledgeRuntimeBinding(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_b"].knowledge_base_id,
                runtime_type="DIFY",
                runtime_generation_id="cross-tenant-base",
                status="PROVISIONING",
            ),
        )
        assert_flush_rejected(
            session,
            KnowledgeRuntimeBinding(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                runtime_type="DIFY",
                runtime_generation_id="cross-tenant-secret",
                credential_ref=secret_b,
                status="PROVISIONING",
            ),
        )


@pytest.mark.parametrize(
    "missing_field",
    [
        "runtime_generation_id",
        "runtime_dataset_id",
        "credential_ref",
        "last_validated_at",
    ],
)
def test_active_runtime_binding_requires_complete_identity(missing_field: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        secret_a = seed_secret_record(session, data["tenant_a"].tenant_id)
        values = {
            "runtime_generation_id": "generation-complete",
            "runtime_dataset_id": "dataset-complete",
            "credential_ref": secret_a,
            "last_validated_at": datetime.now(timezone.utc),
        }
        values[missing_field] = None

        assert_flush_rejected(
            session,
            KnowledgeRuntimeBinding(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                runtime_type="DIFY",
                status="ACTIVE",
                **values,
            ),
        )


@pytest.mark.parametrize("last_error", [None, "", "raw provider timeout: token=secret"])
def test_failed_runtime_binding_requires_safe_error_code(last_error: str | None) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        assert_flush_rejected(
            session,
            KnowledgeRuntimeBinding(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                runtime_type="DIFY",
                runtime_generation_id="failed-generation",
                status="FAILED",
                last_error=last_error,
            ),
        )


def test_runtime_binding_allows_replacement_builds_and_shared_tenant_credential() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        secret_a = seed_secret_record(session, data["tenant_a"].tenant_id)
        session.add_all(
            [
                KnowledgeRuntimeBinding(
                    tenant_id=data["tenant_a"].tenant_id,
                    knowledge_base_id=data["base_a"].knowledge_base_id,
                    runtime_type="DIFY",
                    runtime_generation_id=f"provisioning-{number}",
                    credential_ref=secret_a,
                    status="PROVISIONING",
                )
                for number in (1, 2)
            ]
        )
        session.flush()


def test_runtime_binding_allows_only_one_active_and_unique_remote_dataset() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        secret_a = seed_secret_record(session, data["tenant_a"].tenant_id)
        active = KnowledgeRuntimeBinding(
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            runtime_type="DIFY",
            runtime_generation_id="active-1",
            runtime_dataset_id="dataset-1",
            credential_ref=secret_a,
            status="ACTIVE",
            last_validated_at=datetime.now(timezone.utc),
        )
        session.add(active)
        session.flush()

        assert_flush_rejected(
            session,
            KnowledgeRuntimeBinding(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                runtime_type="DIFY",
                runtime_generation_id="active-2",
                runtime_dataset_id="dataset-2",
                credential_ref=secret_a,
                status="ACTIVE",
                last_validated_at=datetime.now(timezone.utc),
            ),
        )
        assert_flush_rejected(
            session,
            KnowledgeRuntimeBinding(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                runtime_type="DIFY",
                runtime_generation_id="duplicate-dataset",
                runtime_dataset_id="dataset-1",
                credential_ref=secret_a,
                status="RETIRED",
            ),
        )

        active.status = "RETIRED"
        replacement = KnowledgeRuntimeBinding(
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            runtime_type="DIFY",
            runtime_generation_id="active-3",
            runtime_dataset_id="dataset-3",
            credential_ref=secret_a,
            status="ACTIVE",
            last_validated_at=datetime.now(timezone.utc),
        )
        session.add(replacement)
        session.flush()


def test_runtime_binding_service_replaces_active_binding_atomically() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        secret_a = seed_secret_record(session, data["tenant_a"].tenant_id)
        first = RuntimeBindingService.begin(
            session,
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            runtime_type=" dify ",
            credential_ref=secret_a,
        )
        second = RuntimeBindingService.begin(
            session,
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            runtime_type="DIFY",
            credential_ref=secret_a,
        )

        first_active = RuntimeBindingService.activate(
            session,
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=first.binding_id,
            runtime_dataset_id=" dataset-first ",
            credential_ref=secret_a,
            validated_at=datetime.now(timezone.utc),
        )
        assert first_active.runtime_dataset_id == "dataset-first"
        assert RuntimeBindingResolver.resolve(
            session,
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            runtime_type="DIFY",
        ).binding_id == first.binding_id

        second_active = RuntimeBindingService.activate(
            session,
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=second.binding_id,
            runtime_dataset_id="dataset-second",
            credential_ref=secret_a,
            validated_at=datetime.now(timezone.utc),
        )
        session.flush()

        assert second_active.binding_id == second.binding_id
        assert first.status == "RETIRED"
        assert second.status == "ACTIVE"
        assert RuntimeBindingResolver.resolve(
            session,
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            runtime_type="dify",
        ).binding_id == second.binding_id


def test_runtime_binding_resolver_fails_closed_for_wrong_scope_and_nonactive_state() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        secret_a = seed_secret_record(session, data["tenant_a"].tenant_id)
        candidate = RuntimeBindingService.begin(
            session,
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            runtime_type="DIFY",
            credential_ref=secret_a,
        )

        for tenant_id, knowledge_base_id in (
            (data["tenant_a"].tenant_id, data["base_a"].knowledge_base_id),
            (data["tenant_b"].tenant_id, data["base_a"].knowledge_base_id),
            (data["tenant_a"].tenant_id, data["base_b"].knowledge_base_id),
        ):
            with pytest.raises(RuntimeBindingError) as exc_info:
                RuntimeBindingResolver.resolve(
                    session,
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    runtime_type="DIFY",
                )
            assert exc_info.value.code is RuntimeBindingErrorCode.UNAVAILABLE

        RuntimeBindingService.fail(
            session,
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=candidate.binding_id,
            code=RuntimeBindingFailureCode.PROVISIONING_FAILED,
        )
        with pytest.raises(RuntimeBindingError) as exc_info:
            RuntimeBindingResolver.resolve(
                session,
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                runtime_type="DIFY",
            )
        assert exc_info.value.code is RuntimeBindingErrorCode.UNAVAILABLE


def test_runtime_binding_failure_stores_only_allowlisted_safe_code() -> None:
    sentinel = "provider timeout token=super-secret"
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        candidate = RuntimeBindingService.begin(
            session,
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            runtime_type="DIFY",
        )

        with pytest.raises(RuntimeBindingError) as exc_info:
            RuntimeBindingService.fail(
                session,
                tenant_id=data["tenant_a"].tenant_id,
                binding_id=candidate.binding_id,
                code=sentinel,  # type: ignore[arg-type]
            )
        assert exc_info.value.code is RuntimeBindingErrorCode.INVALID_REQUEST
        assert sentinel not in repr(exc_info.value)

        RuntimeBindingService.fail(
            session,
            tenant_id=data["tenant_a"].tenant_id,
            binding_id=candidate.binding_id,
            code=RuntimeBindingFailureCode.PROVISIONING_FAILED,
        )
        session.flush()

        assert candidate.status == "FAILED"
        assert candidate.last_error == "RUNTIME_BINDING:PROVISIONING_FAILED"


def test_runtime_mapping_rejects_invalid_status() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        records = seed_document_versions(session, data)
        assert_flush_rejected(
            session,
            KnowledgeRuntimeMapping(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                document_id=records["document_a"].document_id,
                document_version_id=records["version_a"].document_version_id,
                runtime_type="DIFY",
                runtime_generation_id="invalid-status",
                status="PROCESSING",
            ),
        )


@pytest.mark.parametrize(
    "missing_field",
    [
        "runtime_generation_id",
        "runtime_dataset_id",
        "runtime_document_id",
        "last_validated_at",
    ],
)
def test_ready_runtime_mapping_requires_complete_runtime_identity(missing_field: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        records = seed_document_versions(session, data)
        values = {
            "runtime_generation_id": "generation-complete",
            "runtime_dataset_id": "dataset-complete",
            "runtime_document_id": "document-complete",
            "last_validated_at": datetime.now(timezone.utc),
        }
        values[missing_field] = None

        assert_flush_rejected(
            session,
            KnowledgeRuntimeMapping(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                document_id=records["document_a"].document_id,
                document_version_id=records["version_a"].document_version_id,
                runtime_type="DIFY",
                status="READY",
                **values,
            ),
        )


def test_runtime_mapping_allows_replacement_builds_but_only_one_ready() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        records = seed_document_versions(session, data)

        builds = [
            KnowledgeRuntimeMapping(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                document_id=records["document_a"].document_id,
                document_version_id=records["version_a"].document_version_id,
                runtime_type="DIFY",
                runtime_generation_id=f"building-{number}",
                status="BUILDING",
            )
            for number in (1, 2)
        ]
        ready = KnowledgeRuntimeMapping(
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            document_id=records["document_a"].document_id,
            document_version_id=records["version_a"].document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="ready-1",
            runtime_dataset_id="dataset-1",
            runtime_document_id="document-1",
            status="READY",
            last_validated_at=datetime.now(timezone.utc),
        )
        session.add_all([*builds, ready])
        session.flush()

        assert_flush_rejected(
            session,
            KnowledgeRuntimeMapping(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                document_id=records["document_a"].document_id,
                document_version_id=records["version_a"].document_version_id,
                runtime_type="DIFY",
                runtime_generation_id="ready-2",
                runtime_dataset_id="dataset-2",
                runtime_document_id="document-2",
                status="READY",
                last_validated_at=datetime.now(timezone.utc),
            ),
        )


def test_runtime_generation_is_shared_but_remote_object_identity_is_unique() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        records = seed_document_versions(session, data)

        first = KnowledgeRuntimeMapping(
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            document_id=records["document_a"].document_id,
            document_version_id=records["version_a"].document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="shared-generation",
            runtime_dataset_id="shared-dataset",
            runtime_document_id="runtime-document-a",
            status="BUILDING",
        )
        second = KnowledgeRuntimeMapping(
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=records["base_a_other"].knowledge_base_id,
            document_id=records["document_a_other"].document_id,
            document_version_id=records["version_a_other"].document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="shared-generation",
            runtime_dataset_id="shared-dataset",
            runtime_document_id="runtime-document-b",
            status="BUILDING",
        )
        session.add_all([first, second])
        session.flush()

        assert_flush_rejected(
            session,
            KnowledgeRuntimeMapping(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=records["base_a_other"].knowledge_base_id,
                document_id=records["document_a_other"].document_id,
                document_version_id=records["version_a_other"].document_version_id,
                runtime_type="DIFY",
                runtime_generation_id="another-generation",
                runtime_dataset_id="shared-dataset",
                runtime_document_id="runtime-document-a",
                status="BUILDING",
            ),
        )


@pytest.mark.parametrize(
    ("locator_json", "content_hash"),
    [([{"page": 1}], "a" * 64), ({"page": 1}, "A" * 64), ({"page": 1}, "a" * 63)],
)
def test_citation_evidence_rejects_invalid_locator_and_hash(
    locator_json: object, content_hash: str
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_two_tenants(session)
        records = seed_document_versions(session, data)
        runtime = KnowledgeRuntimeMapping(
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            document_id=records["document_a"].document_id,
            document_version_id=records["version_a"].document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="citation-validation",
            status="BUILDING",
        )
        session.add(runtime)
        session.flush()

        assert_flush_rejected(
            session,
            CitationEvidenceMapping(
                runtime_mapping_id=runtime.mapping_id,
                runtime_segment_id="invalid-segment",
                locator_json=locator_json,
                content_hash=content_hash,
            ),
        )


def bootstrap_once(subject: str) -> str:
    identity = ExternalIdentity(
        provider="KEYCLOAK",
        issuer="http://localhost:8081/realms/aibox",
        subject=subject,
        username=subject,
        email=f"{subject}@example.invalid",
        assurance="STANDARD",
    )
    payload = TenantBootstrapRequest(
        tenant_name="Concurrent Bootstrap Tenant",
        admin_display_name=subject,
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
    )
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        try:
            bootstrap_tenant(payload, identity, session)
            return "CREATED"
        except HTTPException as exc:
            if exc.status_code == 409:
                session.rollback()
                return "CONFLICT"
            raise


def test_concurrent_bootstrap_allows_exactly_one_initialization() -> None:
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(bootstrap_once, ["bootstrap-a", "bootstrap-b"]))

    assert sorted(results) == ["CONFLICT", "CREATED"]

    with ENGINE.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM tenants")).scalar_one() == 1
        assert connection.execute(text("SELECT count(*) FROM deployments")).scalar_one() == 1
        assert connection.execute(text("SELECT count(*) FROM instances")).scalar_one() == 1
        assert (
            connection.execute(
                text("SELECT count(*) FROM events WHERE event_type = 'tenant.bootstrap.succeeded'")
            ).scalar_one()
            == 1
        )


def test_completed_bootstrap_rejects_exact_same_request() -> None:
    identity = ExternalIdentity(
        provider="KEYCLOAK",
        issuer="http://localhost:8081/realms/aibox",
        subject="repeat-admin",
        username="repeat-admin",
        email="repeat-admin@example.invalid",
        assurance="STANDARD",
    )
    payload = TenantBootstrapRequest(
        tenant_name="Repeat Tenant",
        admin_display_name="Repeat Admin",
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
    )

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        bootstrap_tenant(payload, identity, session)
        with pytest.raises(HTTPException) as exc_info:
            bootstrap_tenant(payload, identity, session)
        session.rollback()

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "Deployment is already bootstrapped"

    with ENGINE.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM tenants")).scalar_one() == 1
        assert connection.execute(text("SELECT count(*) FROM users")).scalar_one() == 1
        assert connection.execute(text("SELECT count(*) FROM deployments")).scalar_one() == 1
        assert connection.execute(text("SELECT count(*) FROM instances")).scalar_one() == 1
        assert connection.execute(text("SELECT count(*) FROM tenant_memberships")).scalar_one() == 1
        assert connection.execute(text("SELECT count(*) FROM identity_links")).scalar_one() == 1
        assert (
            connection.execute(
                text("SELECT count(*) FROM events WHERE event_type = 'tenant.bootstrap.succeeded'")
            ).scalar_one()
            == 1
        )


def test_bootstrap_rejects_mode_mismatch_before_creating_state(monkeypatch) -> None:
    # The configured deployment mode is CUSTOMER_OWNED_CLOUD_PRIVATE in CI.
    identity = ExternalIdentity(
        provider="KEYCLOAK",
        issuer="http://localhost:8081/realms/aibox",
        subject="mode-mismatch",
        username="mode-mismatch",
        email=None,
        assurance="STANDARD",
    )
    payload = TenantBootstrapRequest(
        tenant_name="Wrong Mode",
        admin_display_name="Wrong Mode",
        deployment_mode="ON_SITE",
    )

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        with pytest.raises(HTTPException) as exc_info:
            bootstrap_tenant(payload, identity, session)
        session.rollback()

    assert exc_info.value.status_code == 409
    with ENGINE.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM tenants")).scalar_one() == 0
