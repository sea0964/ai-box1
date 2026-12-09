from __future__ import annotations

import hashlib
import io
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO
from uuid import UUID, uuid4

import pytest
from pgqueuer.adapters.persistence.qb import QueryBuilderEnvironment
from pgqueuer.domain.settings import DBSettings, Durability
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")
os.environ.setdefault("DEPLOYMENT_MODE", "CUSTOMER_OWNED_CLOUD_PRIVATE")
os.environ.setdefault("DEPLOYMENT_ENVIRONMENT", "TEST")

from app.auth import ExternalIdentity
from app.context_services import AIBoxIdentityContext
from app import manual_upload_service as service_module
from app.manual_upload_service import (
    DocumentVersionUpdateInProgress,
    ManualUploadDocumentNotFound,
    KnowledgeProcessingUnavailable,
    KnowledgeBaseNotFound,
    ManualUploadService,
    UploadCommitFailed,
)
from app.models import (
    Document,
    DocumentVersion,
    Event,
    KnowledgeAclEntry,
    KnowledgeBase,
    KnowledgeSource,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    Tenant,
    TenantMembership,
    UploadedFile,
    User,
    secret_records,
)
from app.original_file_store import (
    LocalOriginalFileStore,
    OriginalAlreadyExists,
    OriginalFileStore,
    OriginalStorageUnavailable,
    OriginalTooLarge,
    StoredOriginal,
)
from app.upload_validation import UploadValidationError
from app.background_jobs import RuntimeIngestionJobPayload
from app.pgqueuer_runtime import PgQueuerBackgroundJobDispatcher


PDF_BYTES = b"%PDF-1.7\nauthoritative fixture"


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
                    secret_records,
                    citation_evidence_mappings,
                    knowledge_runtime_mappings,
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


class RecordingFileStore:
    def __init__(self, *, store_error: Exception | None = None, delete_error: Exception | None = None) -> None:
        self.store_error = store_error
        self.delete_error = delete_error
        self.stored: dict[str, bytes] = {}
        self.store_calls: list[str] = []
        self.delete_calls: list[str] = []

    def store(self, storage_key: str, binary_stream: BinaryIO, max_bytes: int) -> StoredOriginal:
        self.store_calls.append(storage_key)
        if self.store_error is not None:
            raise self.store_error
        payload = binary_stream.read()
        self.stored[storage_key] = payload
        return StoredOriginal(
            size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )

    def open(self, storage_key: str) -> BinaryIO:
        return io.BytesIO(self.stored[storage_key])

    def delete(self, storage_key: str) -> None:
        self.delete_calls.append(storage_key)
        if self.delete_error is not None:
            raise self.delete_error
        self.stored.pop(storage_key, None)


@dataclass
class RecordingDispatcher:
    enqueue_result: bool = True
    error: Exception | None = None
    payloads: list[RuntimeIngestionJobPayload] = field(default_factory=list)

    def enqueue_runtime_ingestion(self, payload: RuntimeIngestionJobPayload) -> bool:
        self.payloads.append(payload)
        if self.error is not None:
            raise self.error
        return self.enqueue_result


def seed_upload_context(session: Session) -> dict[str, object]:
    tenant_a = Tenant(name="Tenant A", status="ACTIVE")
    tenant_b = Tenant(name="Tenant B", status="ACTIVE")
    user_a = User(primary_display_name="User A", status="ACTIVE")
    user_b = User(primary_display_name="User B", status="ACTIVE")
    session.add_all([tenant_a, tenant_b, user_a, user_b])
    session.flush()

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
    inactive_base_a = KnowledgeBase(
        tenant_id=tenant_a.tenant_id,
        name="Inactive KB A",
        status="INACTIVE",
    )
    base_b = KnowledgeBase(tenant_id=tenant_b.tenant_id, name="KB B", status="ACTIVE")
    session.add_all([membership_a, membership_b, base_a, inactive_base_a, base_b])
    session.flush()
    credential_ref = uuid4()
    now = datetime.now(timezone.utc)
    session.execute(
        secret_records.insert().values(
            secret_id=credential_ref,
            tenant_id=tenant_a.tenant_id,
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
        tenant_id=tenant_a.tenant_id,
        knowledge_base_id=base_a.knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-1",
        runtime_dataset_id="dataset-1",
        credential_ref=credential_ref,
        status="ACTIVE",
        last_validated_at=now,
    )
    session.add(binding)
    session.commit()

    context = AIBoxIdentityContext(
        external_identity=ExternalIdentity(
            provider="KEYCLOAK",
            issuer="https://identity.example.test/realms/aibox",
            subject="user-a",
            username="user.a",
            email=None,
            assurance="STANDARD",
        ),
        user=user_a,
        membership=membership_a,
        tenant=tenant_a,
        roles=[],
    )
    return {
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "user_a": user_a,
        "membership_a": membership_a,
        "base_a": base_a,
        "inactive_base_a": inactive_base_a,
        "base_b": base_b,
        "binding": binding,
        "context": context,
    }


def create_upload(
    session: Session,
    *,
    context: AIBoxIdentityContext,
    knowledge_base_id: UUID,
    file_store: OriginalFileStore,
    dispatcher: RecordingDispatcher | PgQueuerBackgroundJobDispatcher | None = None,
):
    return ManualUploadService.create(
        session,
        context=context,
        knowledge_base_id=knowledge_base_id,
        file_stream=io.BytesIO(PDF_BYTES),
        original_filename="folder/ report.pdf ",
        title="  Quarterly Board Pack  ",
        file_store=file_store,
        max_bytes=1024,
        dispatcher=dispatcher or RecordingDispatcher(),
    )


def create_version_upload(
    session: Session,
    *,
    context: AIBoxIdentityContext,
    knowledge_base_id: UUID,
    document_id: UUID,
    file_store: OriginalFileStore,
    dispatcher: RecordingDispatcher | PgQueuerBackgroundJobDispatcher | None = None,
    payload: bytes = b"%PDF-1.7\nupdated authoritative fixture",
):
    return ManualUploadService.create_version(
        session,
        context=context,
        knowledge_base_id=knowledge_base_id,
        document_id=document_id,
        file_stream=io.BytesIO(payload),
        original_filename="folder/ revised-report.pdf ",
        file_store=file_store,
        max_bytes=1024,
        dispatcher=dispatcher or RecordingDispatcher(),
    )


def mark_upload_ready(session: Session, result: object) -> None:
    document = session.get(Document, result.document_id)
    version = session.get(DocumentVersion, result.document_version_id)
    assert document is not None
    assert version is not None
    version.readiness_status = "READY"
    version.active_from = datetime.now(timezone.utc)
    document.active_document_version_id = version.document_version_id
    session.commit()


def row_count(session: Session, model: type[object]) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0


def assert_no_upload_state() -> None:
    with Session(ENGINE) as verification:
        assert row_count(verification, Document) == 0
        assert row_count(verification, DocumentVersion) == 0
        assert row_count(verification, UploadedFile) == 0
        assert row_count(verification, KnowledgeAclEntry) == 0
        assert row_count(verification, Event) == 0
        assert row_count(verification, KnowledgeRuntimeMapping) == 0


def test_same_tenant_upload_persists_product_state_and_real_original(tmp_path: Path) -> None:
    store = LocalOriginalFileStore(tmp_path, chunk_size=7)
    dispatcher = RecordingDispatcher()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        result = create_upload(
            session,
            context=data["context"],
            knowledge_base_id=data["base_a"].knowledge_base_id,
            file_store=store,
            dispatcher=dispatcher,
        )

        document = session.get(Document, result.document_id)
        version = session.get(DocumentVersion, result.document_version_id)
        uploaded = session.get(UploadedFile, result.uploaded_file_id)
        event = session.scalar(select(Event).where(Event.event_type == "document.uploaded"))
        acl_event = session.scalar(
            select(Event).where(Event.event_type == "knowledge.acl_granted")
        )
        acl = session.scalar(select(KnowledgeAclEntry))

        assert document is not None
        assert document.tenant_id == data["tenant_a"].tenant_id
        assert document.knowledge_base_id == data["base_a"].knowledge_base_id
        assert document.source_id is None
        assert document.title == "Quarterly Board Pack"
        assert document.lifecycle_status == "ACTIVE"
        assert document.created_by_membership_id == data["membership_a"].membership_id
        assert document.active_document_version_id is None

        assert version is not None
        assert version.version_number == 1
        assert version.readiness_status == "PROCESSING"
        assert version.content_hash == hashlib.sha256(PDF_BYTES).hexdigest()

        assert uploaded is not None
        expected_key = (
            f"tenants/{data['tenant_a'].tenant_id}/documents/{document.document_id}"
            f"/versions/{version.document_version_id}/original"
        )
        assert uploaded.storage_key == expected_key
        assert uploaded.original_filename == "report.pdf"
        assert uploaded.mime_type == "application/pdf"
        assert uploaded.size_bytes == len(PDF_BYTES)
        assert uploaded.sha256 == hashlib.sha256(PDF_BYTES).hexdigest()
        with store.open(expected_key) as original:
            assert original.read() == PDF_BYTES

        assert event is not None
        assert event.tenant_id == data["tenant_a"].tenant_id
        assert event.actor_type == "USER"
        assert event.actor_id == data["user_a"].user_id
        assert event.source == "gateway.manual_upload"
        assert event.resource_type == "document"
        assert event.resource_id == str(document.document_id)
        assert event.payload == {
            "document_version_id": str(version.document_version_id),
            "uploaded_file_id": str(uploaded.uploaded_file_id),
            "mime_type": "application/pdf",
            "size_bytes": len(PDF_BYTES),
            "status": "PROCESSING",
        }

        assert acl is not None
        assert acl.tenant_id == data["tenant_a"].tenant_id
        assert acl.knowledge_base_id == data["base_a"].knowledge_base_id
        assert acl.document_id == document.document_id
        assert acl.subject_type == "MEMBERSHIP"
        assert acl.membership_id == data["membership_a"].membership_id
        assert acl.department_id is None
        assert acl.role_id is None
        assert acl.status == "ACTIVE"
        assert acl.created_by_membership_id == data["membership_a"].membership_id
        assert acl.revoked_at is None

        assert acl_event is not None
        assert acl_event.tenant_id == data["tenant_a"].tenant_id
        assert acl_event.actor_id == data["user_a"].user_id
        assert acl_event.resource_id == str(document.document_id)
        assert acl_event.payload == {
            "acl_entry_id": str(acl.acl_entry_id),
            "knowledge_base_id": str(data["base_a"].knowledge_base_id),
            "subject_type": "MEMBERSHIP",
            "subject_id": str(data["membership_a"].membership_id),
            "status": "ACTIVE",
        }

        assert result.original_filename == "report.pdf"
        assert result.status == "PROCESSING"
        assert row_count(session, Document) == 1
        assert row_count(session, DocumentVersion) == 1
        assert row_count(session, UploadedFile) == 1
        assert row_count(session, Event) == 2
        assert row_count(session, KnowledgeAclEntry) == 1
        assert row_count(session, KnowledgeRuntimeMapping) == 0
        assert "knowledge_acl_entries" in Document.metadata.tables
        assert dispatcher.payloads == [
            RuntimeIngestionJobPayload(
                tenant_id=data["tenant_a"].tenant_id,
                document_version_id=version.document_version_id,
                runtime_type="DIFY",
                runtime_generation_id="generation-1",
                runtime_dataset_id="dataset-1",
            )
        ]
        serialized_payload = dispatcher.payloads[0].to_bytes().decode("utf-8")
        assert "report.pdf" not in serialized_payload
        assert "credential" not in serialized_payload
        assert "token" not in serialized_payload


def test_upload_uses_unique_active_binding_and_preserves_retired_history() -> None:
    store = RecordingFileStore()
    dispatcher = RecordingDispatcher()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        active_binding = data["binding"]
        now = datetime.now(timezone.utc)
        retired_bindings = (
            KnowledgeRuntimeBinding(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                runtime_type="DIFY",
                runtime_generation_id="retired-generation-a",
                runtime_dataset_id="retired-dataset-a",
                credential_ref=active_binding.credential_ref,
                status="RETIRED",
                last_validated_at=now,
            ),
            KnowledgeRuntimeBinding(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                runtime_type="DIFY",
                runtime_generation_id="retired-generation-b",
                runtime_dataset_id="retired-dataset-b",
                credential_ref=active_binding.credential_ref,
                status="RETIRED",
                last_validated_at=now,
            ),
        )
        source = KnowledgeSource(
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            source_type="GOOGLE_DRIVE",
            source_name="Preserved source",
        )
        session.add_all([*retired_bindings, source])
        session.flush()
        source_document = Document(
            tenant_id=data["tenant_a"].tenant_id,
            knowledge_base_id=data["base_a"].knowledge_base_id,
            source_id=source.source_id,
            title="Preserved source document",
            lifecycle_status="ACTIVE",
            created_by_membership_id=data["membership_a"].membership_id,
        )
        session.add(source_document)
        session.commit()

        binding_snapshot = tuple(
            (
                binding.binding_id,
                binding.status,
                binding.runtime_generation_id,
                binding.runtime_dataset_id,
            )
            for binding in session.scalars(
                select(KnowledgeRuntimeBinding)
                .where(
                    KnowledgeRuntimeBinding.tenant_id == data["tenant_a"].tenant_id,
                    KnowledgeRuntimeBinding.knowledge_base_id
                    == data["base_a"].knowledge_base_id,
                )
                .order_by(KnowledgeRuntimeBinding.runtime_generation_id)
            )
        )
        source_snapshot = (
            source.source_id,
            source.source_type,
            source.source_name,
            source_document.document_id,
            source_document.source_id,
            source_document.lifecycle_status,
        )

        result = create_upload(
            session,
            context=data["context"],
            knowledge_base_id=data["base_a"].knowledge_base_id,
            file_store=store,
            dispatcher=dispatcher,
        )

        assert dispatcher.payloads == [
            RuntimeIngestionJobPayload(
                tenant_id=data["tenant_a"].tenant_id,
                document_version_id=result.document_version_id,
                runtime_type="DIFY",
                runtime_generation_id=active_binding.runtime_generation_id,
                runtime_dataset_id=active_binding.runtime_dataset_id,
            )
        ]
        payload = dispatcher.payloads[0]
        assert payload.runtime_generation_id not in {
            binding.runtime_generation_id for binding in retired_bindings
        }
        assert payload.runtime_dataset_id not in {
            binding.runtime_dataset_id for binding in retired_bindings
        }
        uploaded_document = session.get(Document, result.document_id)
        assert uploaded_document is not None
        assert uploaded_document.source_id is None

        assert tuple(
            (
                binding.binding_id,
                binding.status,
                binding.runtime_generation_id,
                binding.runtime_dataset_id,
            )
            for binding in session.scalars(
                select(KnowledgeRuntimeBinding)
                .where(
                    KnowledgeRuntimeBinding.tenant_id == data["tenant_a"].tenant_id,
                    KnowledgeRuntimeBinding.knowledge_base_id
                    == data["base_a"].knowledge_base_id,
                )
                .order_by(KnowledgeRuntimeBinding.runtime_generation_id)
            )
        ) == binding_snapshot
        session.refresh(source)
        session.refresh(source_document)
        assert (
            source.source_id,
            source.source_type,
            source.source_name,
            source_document.document_id,
            source_document.source_id,
            source_document.lifecycle_status,
        ) == source_snapshot


def test_creator_can_upload_next_version_without_replacing_active_version() -> None:
    store = RecordingFileStore()
    initial_dispatcher = RecordingDispatcher()
    update_dispatcher = RecordingDispatcher()
    updated_payload = b"%PDF-1.7\nupdated authoritative fixture"

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        initial = create_upload(
            session,
            context=data["context"],
            knowledge_base_id=data["base_a"].knowledge_base_id,
            file_store=store,
            dispatcher=initial_dispatcher,
        )
        mark_upload_ready(session, initial)

        updated = create_version_upload(
            session,
            context=data["context"],
            knowledge_base_id=data["base_a"].knowledge_base_id,
            document_id=initial.document_id,
            file_store=store,
            dispatcher=update_dispatcher,
            payload=updated_payload,
        )

        document = session.get(Document, initial.document_id)
        initial_version = session.get(DocumentVersion, initial.document_version_id)
        updated_version = session.get(DocumentVersion, updated.document_version_id)
        uploaded = session.get(UploadedFile, updated.uploaded_file_id)
        assert document is not None
        assert initial_version is not None
        assert updated_version is not None
        assert uploaded is not None
        assert document.title == "Quarterly Board Pack"
        assert document.active_document_version_id == initial.document_version_id
        assert initial_version.readiness_status == "READY"
        assert updated_version.version_number == 2
        assert updated_version.readiness_status == "PROCESSING"
        assert updated_version.content_hash == hashlib.sha256(updated_payload).hexdigest()
        assert uploaded.document_id == initial.document_id
        assert uploaded.document_version_id == updated.document_version_id
        assert uploaded.original_filename == "revised-report.pdf"
        assert uploaded.storage_key.endswith(
            f"/versions/{updated.document_version_id}/original"
        )
        assert row_count(session, Document) == 1
        assert row_count(session, DocumentVersion) == 2
        assert row_count(session, UploadedFile) == 2
        assert row_count(session, KnowledgeAclEntry) == 1
        assert update_dispatcher.payloads == [
            RuntimeIngestionJobPayload(
                tenant_id=data["tenant_a"].tenant_id,
                document_version_id=updated.document_version_id,
                runtime_type="DIFY",
                runtime_generation_id="generation-1",
                runtime_dataset_id="dataset-1",
            )
        ]


def test_next_version_rejects_a_second_processing_candidate_before_storage() -> None:
    store = RecordingFileStore()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        initial = create_upload(
            session,
            context=data["context"],
            knowledge_base_id=data["base_a"].knowledge_base_id,
            file_store=store,
        )
        existing_originals = dict(store.stored)

        with pytest.raises(DocumentVersionUpdateInProgress):
            create_version_upload(
                session,
                context=data["context"],
                knowledge_base_id=data["base_a"].knowledge_base_id,
                document_id=initial.document_id,
                file_store=store,
            )

    assert store.store_calls == list(existing_originals)
    assert store.stored == existing_originals


def test_next_version_requires_current_creator_read_access_and_records_bounded_denial() -> None:
    store = RecordingFileStore()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        initial = create_upload(
            session,
            context=data["context"],
            knowledge_base_id=data["base_a"].knowledge_base_id,
            file_store=store,
        )
        mark_upload_ready(session, initial)
        acl = session.scalar(select(KnowledgeAclEntry))
        assert acl is not None
        acl.status = "REVOKED"
        acl.revoked_at = datetime.now(timezone.utc)
        session.commit()

        with pytest.raises(ManualUploadDocumentNotFound):
            create_version_upload(
                session,
                context=data["context"],
                knowledge_base_id=data["base_a"].knowledge_base_id,
                document_id=initial.document_id,
                file_store=store,
            )

        denied = session.scalar(
            select(Event).where(Event.event_type == "permission.denied")
        )
        assert denied is not None
        assert denied.resource_id == str(initial.document_id)
        assert denied.payload == {
            "knowledge_base_id": str(data["base_a"].knowledge_base_id),
            "requested_scope": "KNOWLEDGE_UPDATE_OWN",
            "policy": "DOCUMENT_CREATOR_AND_KNOWLEDGE_ACL",
            "channel": "WEB_API",
            "result": "DENIED",
        }

    assert len(store.store_calls) == 1


def test_next_version_rejects_non_creator_even_when_read_acl_is_granted() -> None:
    store = RecordingFileStore()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        initial = create_upload(
            session,
            context=data["context"],
            knowledge_base_id=data["base_a"].knowledge_base_id,
            file_store=store,
        )
        mark_upload_ready(session, initial)
        other_user = User(primary_display_name="Same Tenant Reader", status="ACTIVE")
        session.add(other_user)
        session.flush()
        other_membership = TenantMembership(
            tenant_id=data["tenant_a"].tenant_id,
            user_id=other_user.user_id,
            membership_status="ACTIVE",
        )
        session.add(other_membership)
        session.flush()
        session.add(
            KnowledgeAclEntry(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                document_id=initial.document_id,
                subject_type="MEMBERSHIP",
                membership_id=other_membership.membership_id,
                status="ACTIVE",
                created_by_membership_id=data["membership_a"].membership_id,
            )
        )
        session.commit()
        other_context = AIBoxIdentityContext(
            external_identity=ExternalIdentity(
                provider="KEYCLOAK",
                issuer="https://identity.example.test/realms/aibox",
                subject="same-tenant-reader",
                username="same.tenant.reader",
                email=None,
                assurance="STANDARD",
            ),
            user=other_user,
            membership=other_membership,
            tenant=data["tenant_a"],
            roles=[],
        )

        with pytest.raises(ManualUploadDocumentNotFound):
            create_version_upload(
                session,
                context=other_context,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                document_id=initial.document_id,
                file_store=store,
            )

        denied_count = session.scalar(
            select(func.count()).select_from(Event).where(
                Event.event_type == "permission.denied"
            )
        )
        assert denied_count == 1

    assert len(store.store_calls) == 1


@pytest.mark.parametrize("target_case", ["missing", "cross_tenant", "inactive", "connector"])
def test_next_version_unavailable_targets_fail_closed_without_storage_or_audit(
    target_case: str,
) -> None:
    store = RecordingFileStore()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        initial = create_upload(
            session,
            context=data["context"],
            knowledge_base_id=data["base_a"].knowledge_base_id,
            file_store=store,
        )
        mark_upload_ready(session, initial)
        document = session.get(Document, initial.document_id)
        assert document is not None
        knowledge_base_id = data["base_a"].knowledge_base_id
        document_id = initial.document_id
        if target_case == "missing":
            document_id = uuid4()
        elif target_case == "cross_tenant":
            knowledge_base_id = data["base_b"].knowledge_base_id
        elif target_case == "inactive":
            document.lifecycle_status = "DELETING"
            session.commit()
        else:
            source = KnowledgeSource(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                source_type="GOOGLE_DRIVE",
                source_name="Connector source",
            )
            session.add(source)
            session.flush()
            document.source_id = source.source_id
            session.commit()

        before_calls = list(store.store_calls)
        with pytest.raises(ManualUploadDocumentNotFound):
            create_version_upload(
                session,
                context=data["context"],
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
                file_store=store,
            )

        assert store.store_calls == before_calls
        assert session.scalar(
            select(func.count()).select_from(Event).where(
                Event.event_type == "permission.denied"
            )
        ) == 0


def test_next_version_runtime_unavailable_fails_before_storage() -> None:
    store = RecordingFileStore()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        initial = create_upload(
            session,
            context=data["context"],
            knowledge_base_id=data["base_a"].knowledge_base_id,
            file_store=store,
        )
        mark_upload_ready(session, initial)
        data["binding"].status = "RETIRED"
        session.commit()
        before_calls = list(store.store_calls)

        with pytest.raises(KnowledgeProcessingUnavailable):
            create_version_upload(
                session,
                context=data["context"],
                knowledge_base_id=data["base_a"].knowledge_base_id,
                document_id=initial.document_id,
                file_store=store,
            )

    assert store.store_calls == before_calls


def test_next_version_enqueue_failure_deletes_only_the_new_original() -> None:
    store = RecordingFileStore()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        initial = create_upload(
            session,
            context=data["context"],
            knowledge_base_id=data["base_a"].knowledge_base_id,
            file_store=store,
        )
        mark_upload_ready(session, initial)
        initial_key = next(iter(store.stored))

        with pytest.raises(UploadCommitFailed):
            create_version_upload(
                session,
                context=data["context"],
                knowledge_base_id=data["base_a"].knowledge_base_id,
                document_id=initial.document_id,
                file_store=store,
                dispatcher=RecordingDispatcher(enqueue_result=False),
            )

    assert store.delete_calls == [store.store_calls[-1]]
    assert list(store.stored) == [initial_key]
    with Session(ENGINE) as verification:
        document = verification.get(Document, initial.document_id)
        assert document is not None
        assert document.active_document_version_id == initial.document_version_id
        assert row_count(verification, DocumentVersion) == 1
        assert row_count(verification, UploadedFile) == 1


def test_next_version_commit_failure_deletes_only_the_new_original(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RecordingFileStore()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        initial = create_upload(
            session,
            context=data["context"],
            knowledge_base_id=data["base_a"].knowledge_base_id,
            file_store=store,
        )
        mark_upload_ready(session, initial)
        initial_key = next(iter(store.stored))

        def fail_commit() -> None:
            raise OperationalError("COMMIT", {}, RuntimeError("database unavailable"))

        monkeypatch.setattr(session, "commit", fail_commit)
        with pytest.raises(UploadCommitFailed):
            create_version_upload(
                session,
                context=data["context"],
                knowledge_base_id=data["base_a"].knowledge_base_id,
                document_id=initial.document_id,
                file_store=store,
            )

    assert store.delete_calls == [store.store_calls[-1]]
    assert list(store.stored) == [initial_key]
    with Session(ENGINE) as verification:
        document = verification.get(Document, initial.document_id)
        assert document is not None
        assert document.active_document_version_id == initial.document_version_id
        assert row_count(verification, DocumentVersion) == 1
        assert row_count(verification, UploadedFile) == 1


def test_active_knowledge_base_without_active_binding_fails_before_storage() -> None:
    store = RecordingFileStore()
    dispatcher = RecordingDispatcher()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        data["binding"].status = "RETIRED"
        session.commit()

        with pytest.raises(KnowledgeProcessingUnavailable):
            create_upload(
                session,
                context=data["context"],
                knowledge_base_id=data["base_a"].knowledge_base_id,
                file_store=store,
                dispatcher=dispatcher,
            )

    assert store.store_calls == []
    assert dispatcher.payloads == []
    assert_no_upload_state()


def test_enqueue_rejection_rolls_back_product_rows_and_deletes_original() -> None:
    store = RecordingFileStore()
    dispatcher = RecordingDispatcher(enqueue_result=False)

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        with pytest.raises(UploadCommitFailed):
            create_upload(
                session,
                context=data["context"],
                knowledge_base_id=data["base_a"].knowledge_base_id,
                file_store=store,
                dispatcher=dispatcher,
            )

    assert len(dispatcher.payloads) == 1
    assert store.delete_calls == store.store_calls
    assert store.stored == {}
    assert_no_upload_state()


def test_real_queue_and_upload_rows_commit_in_one_transaction() -> None:
    settings = DBSettings(db_schema="aibox_queue", durability=Durability.durable)
    with ENGINE.begin() as connection:
        connection.execute(text("DROP SCHEMA IF EXISTS aibox_queue CASCADE"))
        connection.exec_driver_sql(
            QueryBuilderEnvironment(settings=settings).build_install_query()
        )
    try:
        store = RecordingFileStore()
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
            data = seed_upload_context(session)
            result = create_upload(
                session,
                context=data["context"],
                knowledge_base_id=data["base_a"].knowledge_base_id,
                file_store=store,
                dispatcher=PgQueuerBackgroundJobDispatcher(session),
            )

        with Session(ENGINE) as verification:
            assert verification.get(DocumentVersion, result.document_version_id) is not None
            queue_row = verification.execute(
                text(
                    "SELECT payload, status FROM aibox_queue.pgqueuer "
                    "WHERE entrypoint = 'aibox.runtime_ingestion.v1'"
                )
            ).one()
            payload = RuntimeIngestionJobPayload.from_bytes(bytes(queue_row[0]))
            assert payload.document_version_id == result.document_version_id
            assert payload.runtime_generation_id == "generation-1"
            assert payload.runtime_dataset_id == "dataset-1"
            assert queue_row[1] == "queued"
    finally:
        with ENGINE.begin() as connection:
            connection.execute(text("DROP SCHEMA IF EXISTS aibox_queue CASCADE"))


@pytest.mark.parametrize("base_case", ["missing", "inactive", "cross_tenant"])
def test_unavailable_knowledge_bases_are_indistinguishable_and_store_nothing(base_case: str) -> None:
    store = RecordingFileStore()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        knowledge_base_id = {
            "missing": uuid4(),
            "inactive": data["inactive_base_a"].knowledge_base_id,
            "cross_tenant": data["base_b"].knowledge_base_id,
        }[base_case]

        with pytest.raises(KnowledgeBaseNotFound):
            create_upload(
                session,
                context=data["context"],
                knowledge_base_id=knowledge_base_id,
                file_store=store,
            )

    assert store.store_calls == []
    assert_no_upload_state()


@pytest.mark.parametrize(
    "store_error",
    [
        OriginalTooLarge("too large"),
        OriginalAlreadyExists("already exists"),
        OriginalStorageUnavailable("unavailable"),
    ],
)
def test_filestore_failure_rolls_back_all_product_rows(store_error: Exception) -> None:
    store = RecordingFileStore(store_error=store_error)

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        with pytest.raises(type(store_error)):
            create_upload(
                session,
                context=data["context"],
                knowledge_base_id=data["base_a"].knowledge_base_id,
                file_store=store,
            )

    assert len(store.store_calls) == 1
    assert_no_upload_state()


def test_container_validation_failure_rolls_back_without_calling_filestore() -> None:
    store = RecordingFileStore()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        with pytest.raises(UploadValidationError) as exc_info:
            ManualUploadService.create(
                session,
                context=data["context"],
                knowledge_base_id=data["base_a"].knowledge_base_id,
                file_stream=io.BytesIO(b"not a PDF"),
                original_filename="report.pdf",
                title=None,
                file_store=store,
                max_bytes=1024,
                dispatcher=RecordingDispatcher(),
            )

    assert exc_info.value.code == "invalid_file_container"
    assert store.store_calls == []
    assert_no_upload_state()


def test_measured_oversize_stream_is_rejected_before_container_inspection_or_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RecordingFileStore()
    validation_called = False

    def unexpected_validation(*args: object, **kwargs: object) -> None:
        nonlocal validation_called
        validation_called = True
        raise AssertionError("oversize stream reached container inspection")

    monkeypatch.setattr(service_module, "validate_upload", unexpected_validation)

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)
        with pytest.raises(OriginalTooLarge):
            ManualUploadService.create(
                session,
                context=data["context"],
                knowledge_base_id=data["base_a"].knowledge_base_id,
                file_stream=io.BytesIO(PDF_BYTES),
                original_filename="report.pdf",
                title=None,
                file_store=store,
                max_bytes=len(PDF_BYTES) - 1,
                dispatcher=RecordingDispatcher(),
            )

    assert validation_called is False
    assert store.store_calls == []
    assert_no_upload_state()


def test_commit_failure_deletes_published_original_and_returns_bounded_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RecordingFileStore()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)

        def fail_commit() -> None:
            raise OperationalError("COMMIT", {}, RuntimeError("database unavailable"))

        monkeypatch.setattr(session, "commit", fail_commit)
        with pytest.raises(UploadCommitFailed):
            create_upload(
                session,
                context=data["context"],
                knowledge_base_id=data["base_a"].knowledge_base_id,
                file_store=store,
            )

    assert len(store.store_calls) == 1
    assert store.delete_calls == store.store_calls
    assert store.stored == {}
    assert_no_upload_state()


def test_rollback_failure_cannot_skip_published_original_compensation(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_marker = "rollback password=secret"
    store = RecordingFileStore()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)

        def fail_commit() -> None:
            raise OperationalError("COMMIT", {}, RuntimeError("database unavailable"))

        def fail_rollback() -> None:
            raise OperationalError("ROLLBACK", {}, RuntimeError(secret_marker))

        monkeypatch.setattr(session, "commit", fail_commit)
        monkeypatch.setattr(session, "rollback", fail_rollback)
        with caplog.at_level(logging.ERROR), pytest.raises(UploadCommitFailed):
            create_upload(
                session,
                context=data["context"],
                knowledge_base_id=data["base_a"].knowledge_base_id,
                file_store=store,
            )

    assert store.delete_calls == store.store_calls
    assert store.stored == {}
    assert "manual upload rollback failed" in caplog.text
    assert secret_marker not in caplog.text
    assert_no_upload_state()


@pytest.mark.parametrize(
    "delete_error",
    [
        OriginalStorageUnavailable("secret-root/credential/file-content"),
        RuntimeError("secret-root/credential/file-content"),
    ],
)
def test_failed_compensation_logs_only_stable_ids(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    delete_error: Exception,
) -> None:
    secret_marker = "secret-root/credential/file-content"
    store = RecordingFileStore(delete_error=delete_error)

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_upload_context(session)

        def fail_commit() -> None:
            raise OperationalError("COMMIT", {}, RuntimeError(secret_marker))

        monkeypatch.setattr(session, "commit", fail_commit)
        with caplog.at_level(logging.ERROR), pytest.raises(UploadCommitFailed):
            create_upload(
                session,
                context=data["context"],
                knowledge_base_id=data["base_a"].knowledge_base_id,
                file_store=store,
            )

    assert len(store.delete_calls) == 1
    assert "manual upload compensation delete failed" in caplog.text
    assert secret_marker not in caplog.text
    assert "report.pdf" not in caplog.text
    assert_no_upload_state()
