from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import IntegrityError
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

import app.connector_runtime_reconciliation as reconciliation_module
from app.connector_runtime_reconciliation import (
    ConnectorRuntimeReconcileError,
    ConnectorRuntimeReconcileRequest,
    ConnectorRuntimeReconciliationService,
)
from app.evidence_normalizer import PdfLocator, make_evidence_chunk
from app.external_source_document_service import (
    ExternalSourceDocumentContext,
    ExternalSourceDocumentService,
    ExternalSourceObject,
)
from app.google_drive_adapter import (
    GoogleDriveFile,
    GoogleDriveFilesPage,
    GoogleDriveFolder,
)
from app.nas_smb_mounted_share_adapter import (
    MaterializedShareFile,
    MaterializedShareSnapshot,
)
from app.models import (
    CitationEvidenceMapping,
    Deployment,
    Document,
    DocumentVersion,
    Event,
    KnowledgeAclEntry,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    KnowledgeSourceItem,
    KnowledgeSourceSyncState,
    Tenant,
    TenantMembership,
    User,
    secret_records,
)
from app.runtime_adapter import (
    RuntimeIngestResult,
    RuntimeRetrievalCandidate,
    RuntimeSegmentRef,
)
from app.runtime_ingestion_service import RuntimeIngestionFailed


def integration_database_url() -> str:
    return (
        "postgresql+psycopg://"
        f"{os.environ.get('POSTGRES_USER', 'aibox')}:"
        f"{os.environ['POSTGRES_PASSWORD']}@"
        f"{os.environ.get('POSTGRES_HOST', 'localhost')}:"
        f"{os.environ.get('POSTGRES_PORT', '5432')}/"
        f"{os.environ.get('POSTGRES_DB', 'aibox')}"
    )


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
                    document_versions,
                    knowledge_source_sync_states,
                    knowledge_source_items,
                    documents,
                    knowledge_sources,
                    knowledge_runtime_bindings,
                    knowledge_bases,
                    tenant_memberships,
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


def seed_retired_connector_mapping(
    session: Session,
    *,
    source_type: str = "GOOGLE_DRIVE",
) -> dict[str, object]:
    now = datetime(2026, 9, 11, tzinfo=timezone.utc)
    tenant = Tenant(name="Tenant A", status="ACTIVE")
    other_tenant = Tenant(name="Tenant B", status="ACTIVE")
    user = User(primary_display_name="Connector Owner", status="ACTIVE")
    session.add_all([tenant, other_tenant, user])
    session.flush()
    deployment = Deployment(
        tenant_id=tenant.tenant_id,
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        environment="TEST",
        lifecycle_status="ACTIVE",
        health_status="HEALTHY",
    )
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        membership_status="ACTIVE",
    )
    knowledge_base = KnowledgeBase(
        tenant_id=tenant.tenant_id,
        name="Knowledge Base",
        status="ACTIVE",
    )
    session.add_all([deployment, membership, knowledge_base])
    session.flush()
    credential_ref = uuid4()
    source_credential_ref = uuid4()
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
    session.execute(
        secret_records.insert().values(
            secret_id=source_credential_ref,
            tenant_id=tenant.tenant_id,
            secret_type=(
                "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
                if source_type == "GOOGLE_DRIVE"
                else "NAS_SMB_USERNAME_PASSWORD"
            ),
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
    retired_binding = KnowledgeRuntimeBinding(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-0",
        runtime_dataset_id="dataset-0",
        credential_ref=credential_ref,
        status="RETIRED",
        last_validated_at=now,
    )
    active_binding = KnowledgeRuntimeBinding(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-1",
        runtime_dataset_id="dataset-1",
        credential_ref=credential_ref,
        status="ACTIVE",
        last_validated_at=now,
    )
    source = KnowledgeSource(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        source_type=source_type,
        source_name="Drive" if source_type == "GOOGLE_DRIVE" else "NAS",
        credential_ref=str(source_credential_ref),
        health_status="HEALTHY",
        freshness_status="CURRENT",
    )
    session.add_all([retired_binding, active_binding, source])
    session.flush()
    state = KnowledgeSourceSyncState(
        tenant_id=tenant.tenant_id,
        source_id=source.source_id,
        scope_kind=(
            "GOOGLE_DRIVE_FOLDER" if source_type == "GOOGLE_DRIVE" else "SMB_SHARE"
        ),
        scope_ref=("folder-1" if source_type == "GOOGLE_DRIVE" else "cifs://nas/share"),
        change_cursor="cursor-1",
        sync_generation=2,
        status="HEALTHY",
        last_successful_sync_at=now,
    )
    document = Document(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        source_id=source.source_id,
        title="customer.pdf",
        lifecycle_status="ACTIVE",
        created_by_membership_id=membership.membership_id,
    )
    session.add_all([state, document])
    session.flush()
    content_hash = hashlib.sha256(b"customer evidence").hexdigest()
    source_version = (
        "source-version-1"
        if source_type == "GOOGLE_DRIVE"
        else f"sha256:{content_hash}"
    )
    version = DocumentVersion(
        document_id=document.document_id,
        version_number=1,
        source_version=source_version,
        content_hash=content_hash,
        readiness_status="READY",
        active_from=now,
    )
    session.add(version)
    session.flush()
    document.active_document_version_id = version.document_version_id
    source_item = KnowledgeSourceItem(
        tenant_id=tenant.tenant_id,
        source_id=source.source_id,
        source_item_id="drive-file-1",
        document_id=document.document_id,
        source_path="/customer.pdf",
        source_version=source_version,
        source_modified_at=now,
        mime_type="application/pdf",
        last_seen_at=now,
        status="ACTIVE",
    )
    acl = KnowledgeAclEntry(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        document_id=document.document_id,
        subject_type="MEMBERSHIP",
        membership_id=membership.membership_id,
        created_by_membership_id=membership.membership_id,
    )
    old_mapping = KnowledgeRuntimeMapping(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        document_id=document.document_id,
        document_version_id=version.document_version_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-0",
        runtime_dataset_id="dataset-0",
        runtime_document_id="runtime-document-0",
        status="READY",
        last_validated_at=now,
    )
    session.add_all([source_item, acl, old_mapping])
    session.flush()
    prior_chunk = make_evidence_chunk(
        "customer evidence",
        PdfLocator(page=1),
    )
    session.add(
        CitationEvidenceMapping(
            runtime_mapping_id=old_mapping.mapping_id,
            runtime_segment_id="segment-0",
            locator_json=prior_chunk.locator.model_dump(mode="json"),
            content_hash=prior_chunk.content_hash,
        )
    )
    session.commit()
    return locals()


def add_second_retired_connector_document(
    session: Session,
    target: dict[str, object],
) -> None:
    now = target["now"]
    document = Document(
        tenant_id=target["tenant"].tenant_id,
        knowledge_base_id=target["knowledge_base"].knowledge_base_id,
        source_id=target["source"].source_id,
        title="customer-2.pdf",
        lifecycle_status="ACTIVE",
        created_by_membership_id=target["membership"].membership_id,
    )
    session.add(document)
    session.flush()
    version = DocumentVersion(
        document_id=document.document_id,
        version_number=1,
        source_version="source-version-1",
        content_hash=target["content_hash"],
        readiness_status="READY",
        active_from=now,
    )
    session.add(version)
    session.flush()
    document.active_document_version_id = version.document_version_id
    source_item = KnowledgeSourceItem(
        tenant_id=target["tenant"].tenant_id,
        source_id=target["source"].source_id,
        source_item_id="drive-file-2",
        document_id=document.document_id,
        source_path="/customer-2.pdf",
        source_version="source-version-1",
        source_modified_at=now,
        mime_type="application/pdf",
        last_seen_at=now,
        status="ACTIVE",
    )
    acl = KnowledgeAclEntry(
        tenant_id=target["tenant"].tenant_id,
        knowledge_base_id=target["knowledge_base"].knowledge_base_id,
        document_id=document.document_id,
        subject_type="MEMBERSHIP",
        membership_id=target["membership"].membership_id,
        created_by_membership_id=target["membership"].membership_id,
    )
    old_mapping = KnowledgeRuntimeMapping(
        tenant_id=target["tenant"].tenant_id,
        knowledge_base_id=target["knowledge_base"].knowledge_base_id,
        document_id=document.document_id,
        document_version_id=version.document_version_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-0",
        runtime_dataset_id="dataset-0",
        runtime_document_id="runtime-document-0-second",
        status="READY",
        last_validated_at=now,
    )
    session.add_all([source_item, acl, old_mapping])
    session.flush()
    prior_chunk = make_evidence_chunk("customer evidence", PdfLocator(page=1))
    session.add(
        CitationEvidenceMapping(
            runtime_mapping_id=old_mapping.mapping_id,
            runtime_segment_id="segment-0-second",
            locator_json=prior_chunk.locator.model_dump(mode="json"),
            content_hash=prior_chunk.content_hash,
        )
    )
    session.commit()


def add_runtime_mapping_with_evidence(
    session: Session,
    target: dict[str, object],
    *,
    status: str,
    runtime_document_id: str,
    page: int = 1,
    runtime_generation_id: str = "generation-0",
    runtime_dataset_id: str = "dataset-0",
    runtime_segment_id: str | None = None,
    has_validation_timestamp: bool = True,
) -> KnowledgeRuntimeMapping:
    mapping = KnowledgeRuntimeMapping(
        tenant_id=target["tenant"].tenant_id,
        knowledge_base_id=target["knowledge_base"].knowledge_base_id,
        document_id=target["document"].document_id,
        document_version_id=target["version"].document_version_id,
        runtime_type="DIFY",
        runtime_generation_id=runtime_generation_id,
        runtime_dataset_id=runtime_dataset_id,
        runtime_document_id=runtime_document_id,
        status=status,
        last_validated_at=target["now"] if has_validation_timestamp else None,
    )
    session.add(mapping)
    session.flush()
    chunk = make_evidence_chunk("customer evidence", PdfLocator(page=page))
    session.add(
        CitationEvidenceMapping(
            runtime_mapping_id=mapping.mapping_id,
            runtime_segment_id=(
                runtime_segment_id or f"segment-{runtime_document_id}"
            ),
            locator_json=chunk.locator.model_dump(mode="json"),
            content_hash=chunk.content_hash,
        )
    )
    session.commit()
    return mapping


def add_retired_runtime_binding(
    session: Session,
    target: dict[str, object],
    *,
    runtime_generation_id: str,
    runtime_dataset_id: str,
) -> KnowledgeRuntimeBinding:
    binding = KnowledgeRuntimeBinding(
        tenant_id=target["tenant"].tenant_id,
        knowledge_base_id=target["knowledge_base"].knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id=runtime_generation_id,
        runtime_dataset_id=runtime_dataset_id,
        credential_ref=target["active_binding"].credential_ref,
        status="RETIRED",
        last_validated_at=target["now"],
    )
    session.add(binding)
    session.commit()
    return binding


def citation_evidence_fingerprint(
    session: Session,
    mapping_id: object,
) -> str:
    citations = tuple(
        session.scalars(
            select(CitationEvidenceMapping)
            .where(CitationEvidenceMapping.runtime_mapping_id == mapping_id)
            .order_by(CitationEvidenceMapping.runtime_segment_id)
        )
    )
    return hashlib.sha256(
        json.dumps(
            sorted(
                (
                    {
                        "locator_json": citation.locator_json,
                        "content_hash": citation.content_hash,
                    }
                    for citation in citations
                ),
                key=lambda item: json.dumps(
                    item,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=True,
                ),
            ),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")
    ).hexdigest()


def make_request(target: dict[str, object], **overrides: object):
    values = {
        "operation_id": uuid4(),
        "tenant_id": target["tenant"].tenant_id,
        "deployment_id": target["deployment"].deployment_id,
        "knowledge_base_id": target["knowledge_base"].knowledge_base_id,
        "source_id": target["source"].source_id,
        "source_type": target["source"].source_type,
        "runtime_binding_id": target["active_binding"].binding_id,
        "runtime_type": "DIFY",
        "runtime_generation_id": "generation-1",
        "runtime_dataset_id": "dataset-1",
    }
    values.update(overrides)
    return ConnectorRuntimeReconcileRequest(**values)


class RecordingNormalizer:
    def normalize(self, original_path: Path, media_type: str, document_version_id):
        assert original_path.read_bytes() == b"customer evidence"
        assert media_type == "application/pdf"
        return (make_evidence_chunk("customer evidence", PdfLocator(page=1)),)


class DriftedLocatorNormalizer:
    def normalize(self, original_path: Path, media_type: str, document_version_id):
        assert original_path.read_bytes() == b"customer evidence"
        return (make_evidence_chunk("customer evidence", PdfLocator(page=2)),)


class RecordingRuntimeAdapter:
    def __init__(self) -> None:
        self.ingest_calls: list[object] = []
        self.retrieve_calls: list[object] = []
        self.retire_calls: list[tuple[str, str]] = []

    def ingest(self, request):
        self.ingest_calls.append(request)
        return RuntimeIngestResult(
            runtime_document_id="runtime-document-1",
            segments=(
                RuntimeSegmentRef(
                    runtime_segment_id="segment-1",
                    position=1,
                    content_hash=request.chunks[0].content_hash,
                ),
            ),
        )

    def retrieve(self, request):
        self.retrieve_calls.append(request)
        return (
            RuntimeRetrievalCandidate(
                runtime_mapping_id=request.allowed_runtime_mapping_ids[0],
                runtime_document_id="runtime-document-1",
                runtime_segment_id="segment-1",
                text="customer evidence",
                score=1.0,
            ),
        )

    def retire_document(self, runtime_dataset_id: str, runtime_document_id: str) -> None:
        self.retire_calls.append((runtime_dataset_id, runtime_document_id))


class MultiDocumentRecordingRuntimeAdapter(RecordingRuntimeAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.runtime_document_ids: dict[object, str] = {}

    def ingest(self, request):
        self.ingest_calls.append(request)
        runtime_document_id = f"runtime-document-{request.runtime_mapping_id}"
        self.runtime_document_ids[request.runtime_mapping_id] = runtime_document_id
        return RuntimeIngestResult(
            runtime_document_id=runtime_document_id,
            segments=(
                RuntimeSegmentRef(
                    runtime_segment_id="segment-1",
                    position=1,
                    content_hash=request.chunks[0].content_hash,
                ),
            ),
        )

    def retrieve(self, request):
        self.retrieve_calls.append(request)
        runtime_mapping_id = request.allowed_runtime_mapping_ids[0]
        return (
            RuntimeRetrievalCandidate(
                runtime_mapping_id=runtime_mapping_id,
                runtime_document_id=self.runtime_document_ids[runtime_mapping_id],
                runtime_segment_id="segment-1",
                text="customer evidence",
                score=1.0,
            ),
        )


class ExistingFileDriveAdapter:
    def __init__(
        self,
        modified_at: datetime,
        *,
        file_ids: tuple[str, ...] = ("drive-file-1",),
        version: str = "source-version-1",
        payload: bytes = b"customer evidence",
    ) -> None:
        self.modified_at = modified_at
        self.file_ids = file_ids
        self.version = version
        self.payload = payload
        self.download_calls: list[str] = []

    def inspect_selected_folder(self, folder_id: str) -> GoogleDriveFolder:
        return GoogleDriveFolder(folder_id=folder_id, name="Demo")

    def list_selected_folder_page(self, folder_id: str, *, page_token: str | None):
        assert folder_id == "folder-1"
        assert page_token is None
        return GoogleDriveFilesPage(
            files=tuple(
                GoogleDriveFile(
                    file_id=file_id,
                    name=(
                        "customer.pdf"
                        if file_id == "drive-file-1"
                        else "customer-2.pdf"
                    ),
                    mime_type="application/pdf",
                    modified_at=self.modified_at,
                    version=self.version,
                    parents=("folder-1",),
                    size_bytes=len(self.payload),
                    trashed=False,
                )
                for file_id in self.file_ids
            ),
            next_page_token=None,
        )

    def download_file(self, file_id: str, destination, *, max_bytes: int) -> int:
        assert max_bytes >= len(self.payload)
        self.download_calls.append(file_id)
        return destination.write(self.payload)


def test_inventory_selects_only_active_items_missing_current_generation() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)

        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=make_request(target),
        )

        assert inventory.source_type == "GOOGLE_DRIVE"
        assert inventory.needs_reconcile == 1
        assert inventory.already_ready == 0
        assert len(inventory.request_fingerprint) == 64
        assert inventory.items[0].document_version_id == target["version"].document_version_id
        assert inventory.items[0].previous_runtime_mapping_id == target["old_mapping"].mapping_id
        assert inventory.items[0].guard.runtime_binding_id == target["active_binding"].binding_id
        assert session.scalar(select(func.count()).select_from(KnowledgeRuntimeMapping)) == 1


def test_inventory_fails_closed_when_retired_generation_has_mismatched_mappings() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        duplicate = KnowledgeRuntimeMapping(
            tenant_id=target["tenant"].tenant_id,
            knowledge_base_id=target["knowledge_base"].knowledge_base_id,
            document_id=target["document"].document_id,
            document_version_id=target["version"].document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-0",
            runtime_dataset_id="dataset-0",
            runtime_document_id="runtime-document-0-duplicate",
            status="RETIRED",
            last_validated_at=target["now"],
        )
        session.add(duplicate)
        session.flush()
        prior_chunk = make_evidence_chunk("customer evidence", PdfLocator(page=2))
        session.add(
            CitationEvidenceMapping(
                runtime_mapping_id=duplicate.mapping_id,
                runtime_segment_id="segment-0-duplicate",
                locator_json=prior_chunk.locator.model_dump(mode="json"),
                content_hash=prior_chunk.content_hash,
            )
        )
        session.commit()

        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="RUNTIME_MAPPING_AMBIGUOUS",
        ):
            ConnectorRuntimeReconciliationService.inventory(
                session,
                request=make_request(target),
            )

        assert session.scalar(select(func.count()).select_from(KnowledgeRuntimeMapping)) == 2
        assert session.scalar(select(func.count()).select_from(Event)) == 0


def test_inventory_collapses_equivalent_historical_ready_candidate() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        retired = add_runtime_mapping_with_evidence(
            session,
            target,
            status="RETIRED",
            runtime_document_id="runtime-document-0-equivalent",
            runtime_segment_id="segment-0",
        )

        assert target["old_mapping"].runtime_document_id != retired.runtime_document_id
        assert citation_evidence_fingerprint(
            session,
            target["old_mapping"].mapping_id,
        ) == citation_evidence_fingerprint(session, retired.mapping_id)

        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=make_request(target),
        )

        assert inventory.needs_reconcile == 1
        assert inventory.already_ready == 0
        assert len(inventory.items) == 1
        assert inventory.items[0].previous_runtime_mapping_id == (
            target["old_mapping"].mapping_id
        )
        assert inventory.items[0].current_runtime_mapping_id is None
        assert session.scalar(select(func.count()).select_from(KnowledgeRuntimeMapping)) == 2
        assert session.scalar(select(func.count()).select_from(Event)) == 0


def test_inventory_keeps_single_retired_historical_candidate_ambiguous() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        target["old_mapping"].status = "RETIRED"
        session.commit()

        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="RUNTIME_MAPPING_AMBIGUOUS",
        ):
            ConnectorRuntimeReconciliationService.inventory(
                session,
                request=make_request(target),
            )


def test_inventory_rejects_single_retired_authority_without_validation_timestamp() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        target["old_mapping"].runtime_generation_id = "generation-1"
        target["old_mapping"].runtime_dataset_id = "dataset-1"
        add_runtime_mapping_with_evidence(
            session,
            target,
            status="RETIRED",
            runtime_document_id="runtime-document-0-unvalidated",
            has_validation_timestamp=False,
        )

        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="CITATION_EVIDENCE_INCOMPLETE",
        ):
            ConnectorRuntimeReconciliationService.inventory(
                session,
                request=make_request(target),
            )

        assert session.scalar(select(func.count()).select_from(KnowledgeRuntimeMapping)) == 2
        assert session.scalar(select(func.count()).select_from(Event)) == 0


def test_inventory_ignores_older_retired_group_when_unique_ready_authority_exists() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        add_retired_runtime_binding(
            session, target, runtime_generation_id="generation-history",
            runtime_dataset_id="dataset-history",
        )
        add_runtime_mapping_with_evidence(
            session, target, status="RETIRED",
            runtime_document_id="runtime-document-history",
            runtime_generation_id="generation-history",
            runtime_dataset_id="dataset-history",
        )
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session, request=make_request(target),
        )
        assert len(inventory.items) == 1
        assert session.scalar(select(func.count()).select_from(KnowledgeRuntimeMapping)) == 2
        assert session.scalar(select(func.count()).select_from(Event)) == 0


def test_inventory_fails_closed_for_multiple_historical_retired_groups() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        target["old_mapping"].runtime_generation_id = "generation-1"
        target["old_mapping"].runtime_dataset_id = "dataset-1"
        add_retired_runtime_binding(
            session,
            target,
            runtime_generation_id="generation-2",
            runtime_dataset_id="dataset-2",
        )
        add_runtime_mapping_with_evidence(
            session,
            target,
            status="RETIRED",
            runtime_document_id="runtime-document-0-history",
        )
        add_runtime_mapping_with_evidence(
            session,
            target,
            status="RETIRED",
            runtime_document_id="runtime-document-2-history",
            runtime_generation_id="generation-2",
            runtime_dataset_id="dataset-2",
        )

        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="RUNTIME_MAPPING_AMBIGUOUS",
        ):
            ConnectorRuntimeReconciliationService.inventory(
                session,
                request=make_request(target),
            )

        assert session.scalar(select(func.count()).select_from(KnowledgeRuntimeMapping)) == 3
        assert session.scalar(select(func.count()).select_from(Event)) == 0


def test_runtime_mapping_schema_rejects_second_ready_for_same_document_version() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        duplicate_ready = KnowledgeRuntimeMapping(
            tenant_id=target["tenant"].tenant_id,
            knowledge_base_id=target["knowledge_base"].knowledge_base_id,
            document_id=target["document"].document_id,
            document_version_id=target["version"].document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-0-duplicate-ready",
            runtime_dataset_id="dataset-0-duplicate-ready",
            runtime_document_id="runtime-document-0-duplicate-ready",
            status="READY",
            last_validated_at=target["now"],
        )
        session.add(duplicate_ready)
        with pytest.raises(IntegrityError, match="uq_runtime_mappings_one_ready"):
            session.flush()
        session.rollback()

        assert session.scalar(select(func.count()).select_from(KnowledgeRuntimeMapping)) == 1


def test_runtime_mapping_schema_rejects_duplicate_remote_object() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        duplicate_remote_object = KnowledgeRuntimeMapping(
            tenant_id=target["tenant"].tenant_id,
            knowledge_base_id=target["knowledge_base"].knowledge_base_id,
            document_id=target["document"].document_id,
            document_version_id=target["version"].document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-0-duplicate-object",
            runtime_dataset_id=target["old_mapping"].runtime_dataset_id,
            runtime_document_id=target["old_mapping"].runtime_document_id,
            status="RETIRED",
            last_validated_at=target["now"],
        )
        session.add(duplicate_remote_object)
        with pytest.raises(IntegrityError, match="uq_runtime_mappings_remote_object"):
            session.flush()
        session.rollback()

        assert session.scalar(select(func.count()).select_from(KnowledgeRuntimeMapping)) == 1


def test_inventory_keeps_only_retired_historical_candidates_ambiguous() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        target["old_mapping"].status = "RETIRED"
        session.commit()
        add_runtime_mapping_with_evidence(
            session,
            target,
            status="RETIRED",
            runtime_document_id="runtime-document-0-retired-only",
        )

        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="RUNTIME_MAPPING_AMBIGUOUS",
        ):
            ConnectorRuntimeReconciliationService.inventory(
                session,
                request=make_request(target),
            )


def test_inventory_keeps_mismatched_historical_evidence_ambiguous() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        add_runtime_mapping_with_evidence(
            session,
            target,
            status="RETIRED",
            runtime_document_id="runtime-document-0-drifted",
            page=2,
        )

        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="RUNTIME_MAPPING_AMBIGUOUS",
        ):
            ConnectorRuntimeReconciliationService.inventory(
                session,
                request=make_request(target),
            )


def test_inventory_accepts_current_ready_mapping_without_retired_authority() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        mapping = target["old_mapping"]
        mapping.runtime_generation_id = "generation-1"
        mapping.runtime_dataset_id = "dataset-1"
        session.commit()

        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=make_request(target),
        )

        assert inventory.needs_reconcile == 0
        assert inventory.already_ready == 1
        assert inventory.items == ()
        assert len(inventory.ready_items) == 1


def test_inventory_cross_tenant_request_fails_closed() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)

        with pytest.raises(RuntimeError, match="TARGET_IDENTITY_MISMATCH"):
            ConnectorRuntimeReconciliationService.inventory(
                session,
                request=make_request(target, tenant_id=target["other_tenant"].tenant_id),
            )


def test_inventory_operator_is_read_only_and_does_not_open_secret_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
    monkeypatch.setattr(
        reconciliation_module,
        "get_runtime_ingestion_worker_settings",
        lambda: SimpleNamespace(
            database_url=ENGINE.url,
            source_commit_sha="a" * 40,
        ),
    )

    def secret_store_must_not_open():
        raise AssertionError("inventory must not initialize SecretStore")

    monkeypatch.setattr(
        reconciliation_module,
        "EnvironmentMasterKeyProvider",
        secret_store_must_not_open,
    )

    receipt = reconciliation_module.run_operator(
        [
            "--action",
            "INVENTORY",
            "--operation-id",
            str(request.operation_id),
            "--tenant-id",
            str(request.tenant_id),
            "--deployment-id",
            str(request.deployment_id),
            "--knowledge-base-id",
            str(request.knowledge_base_id),
            "--source-id",
            str(request.source_id),
            "--source-type",
            request.source_type,
            "--runtime-binding-id",
            str(request.runtime_binding_id),
            "--runtime-generation-id",
            request.runtime_generation_id,
            "--runtime-dataset-id",
            request.runtime_dataset_id,
        ]
    )

    assert receipt["status"] == "PASS"
    assert receipt["needs_reconcile"] == 1
    assert receipt["already_ready"] == 0
    assert "credential" not in repr(receipt).lower()


def test_reconcile_operator_requires_exact_authorization_before_secret_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
    monkeypatch.delenv(
        "AI_BOX_CONNECTOR_RUNTIME_RECONCILE_AUTHORIZATION",
        raising=False,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "get_runtime_ingestion_worker_settings",
        lambda: SimpleNamespace(
            database_url=ENGINE.url,
            source_commit_sha="a" * 40,
        ),
    )

    def secret_store_must_not_open():
        raise AssertionError("unauthorized reconcile must not initialize SecretStore")

    monkeypatch.setattr(
        reconciliation_module,
        "EnvironmentMasterKeyProvider",
        secret_store_must_not_open,
    )

    with pytest.raises(
        ConnectorRuntimeReconcileError,
        match="RECONCILE_AUTHORIZATION_REQUIRED",
    ):
        reconciliation_module.run_operator(
            [
                "--action",
                "RECONCILE",
                "--operation-id",
                str(request.operation_id),
                "--tenant-id",
                str(request.tenant_id),
                "--deployment-id",
                str(request.deployment_id),
                "--knowledge-base-id",
                str(request.knowledge_base_id),
                "--source-id",
                str(request.source_id),
                "--source-type",
                request.source_type,
                "--runtime-binding-id",
                str(request.runtime_binding_id),
                "--runtime-generation-id",
                request.runtime_generation_id,
                "--runtime-dataset-id",
                request.runtime_dataset_id,
                "--expected-request-fingerprint",
                inventory.request_fingerprint,
            ]
        )


def test_reconcile_item_promotes_only_mapping_and_preserves_product_graph(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        item = inventory.items[0]
        source_state_before = session.get(
            KnowledgeSourceSyncState,
            target["state"].source_sync_state_id,
        )
        checkpoint_before = (
            source_state_before.change_cursor,
            source_state_before.sync_generation,
            source_state_before.last_successful_sync_at,
        )
        active_from_before = target["version"].active_from
        material = tmp_path / "customer.pdf"
        material.write_bytes(b"customer evidence")
        adapter = RecordingRuntimeAdapter()

        result = ConnectorRuntimeReconciliationService.reconcile_item(
            session,
            inventory=inventory,
            item=item,
            original_path=material,
            normalizer=RecordingNormalizer(),
            runtime_adapter=adapter,
            activation_poll_interval_seconds=0,
        )

        session.expire_all()
        source_state_after = session.get(
            KnowledgeSourceSyncState,
            target["state"].source_sync_state_id,
        )
        version = session.get(DocumentVersion, target["version"].document_version_id)
        document = session.get(Document, target["document"].document_id)
        source_item = session.get(
            KnowledgeSourceItem,
            target["source_item"].source_item_mapping_id,
        )
        assert (
            session.get(
                KnowledgeRuntimeMapping,
                target["old_mapping"].mapping_id,
            ).status
            == "RETIRED"
        )
        assert session.get(KnowledgeRuntimeMapping, result.runtime_mapping_id).status == "READY"
        assert version.active_from == active_from_before
        assert document.active_document_version_id == version.document_version_id
        assert source_item.source_version == "source-version-1"
        assert (
            source_state_after.change_cursor,
            source_state_after.sync_generation,
            source_state_after.last_successful_sync_at,
        ) == checkpoint_before
        assert len(adapter.ingest_calls) == 1
        assert adapter.ingest_calls[0].runtime_dataset_id == "dataset-1"
        assert len(adapter.retrieve_calls) == 1
        completed_event = session.scalar(
            select(Event).where(
                Event.event_type == "knowledge_source.runtime_reconcile_completed",
                Event.correlation_id == str(inventory.operation_id),
            )
        )
        assert completed_event.payload["deployment_id"] == str(
            target["deployment"].deployment_id
        )


def test_reconcile_item_fails_closed_when_source_version_changes_before_activation(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=make_request(target),
        )
        item = inventory.items[0]
        material = tmp_path / "customer.pdf"
        material.write_bytes(b"customer evidence")
        adapter = RecordingRuntimeAdapter()
        original_retrieve = adapter.retrieve

        def change_source_then_retrieve(request):
            with Session(ENGINE, autoflush=False, expire_on_commit=False) as other:
                source_item = other.get(
                    KnowledgeSourceItem,
                    target["source_item"].source_item_mapping_id,
                )
                source_item.source_version = "source-version-2"
                other.commit()
            return original_retrieve(request)

        adapter.retrieve = change_source_then_retrieve

        with pytest.raises(RuntimeIngestionFailed) as error:
            ConnectorRuntimeReconciliationService.reconcile_item(
                session,
                inventory=inventory,
                item=item,
                original_path=material,
                normalizer=RecordingNormalizer(),
                runtime_adapter=adapter,
                activation_poll_interval_seconds=0,
            )

        session.expire_all()
        assert error.value.code == "ACTIVATION:STALE"
        assert (
            session.get(
                KnowledgeRuntimeMapping,
                target["old_mapping"].mapping_id,
            ).status
            == "READY"
        )
        failed = session.get(KnowledgeRuntimeMapping, error.value.runtime_mapping_id)
        assert failed.status == "FAILED"
        assert adapter.retire_calls == [("dataset-1", "runtime-document-1")]
        failure_event = session.scalar(
            select(Event).where(
                Event.event_type == "knowledge_source.runtime_reconcile_failed",
                Event.correlation_id == str(inventory.operation_id),
            )
        )
        assert failure_event.payload["failure_code"] == "ACTIVATION:STALE"


def test_reconcile_item_rejects_normalized_evidence_drift_before_runtime_write(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=make_request(target),
        )
        material = tmp_path / "customer.pdf"
        material.write_bytes(b"customer evidence")
        adapter = RecordingRuntimeAdapter()

        with pytest.raises(RuntimeIngestionFailed) as error:
            ConnectorRuntimeReconciliationService.reconcile_item(
                session,
                inventory=inventory,
                item=inventory.items[0],
                original_path=material,
                normalizer=DriftedLocatorNormalizer(),
                runtime_adapter=adapter,
                activation_poll_interval_seconds=0,
            )

        session.expire_all()
        assert error.value.code == "EVIDENCE:DRIFT"
        assert adapter.ingest_calls == []
        assert (
            session.get(
                KnowledgeRuntimeMapping,
                target["old_mapping"].mapping_id,
            ).status
            == "READY"
        )


def test_google_drive_reconcile_reads_existing_file_without_resetting_cursor(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        drive = ExistingFileDriveAdapter(target["source_item"].source_modified_at)
        runtime = RecordingRuntimeAdapter()

        result = ConnectorRuntimeReconciliationService.reconcile_google_drive(
            session,
            request=request,
            expected_request_fingerprint=inventory.request_fingerprint,
            drive=drive,
            normalizer=RecordingNormalizer(),
            runtime_adapter=runtime,
            scratch_directory=tmp_path,
            max_file_bytes=1024,
            activation_poll_interval_seconds=0,
        )

        assert result.reconciled == 1
        assert result.already_ready == 0
        assert drive.download_calls == ["drive-file-1"]
        session.expire_all()
        state = session.get(
            KnowledgeSourceSyncState,
            target["state"].source_sync_state_id,
        )
        assert state.change_cursor == "cursor-1"
        assert state.sync_generation == 2
        after = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        assert after.needs_reconcile == 0
        assert after.already_ready == 1


def _refresh_drive_metadata_without_changing_bytes(
    session: Session,
    target: dict[str, object],
) -> None:
    version, unchanged = ExternalSourceDocumentService.prepare_version(
        session,
        context=ExternalSourceDocumentContext(
            tenant_id=target["tenant"].tenant_id,
            source_id=target["source"].source_id,
            knowledge_base_id=target["knowledge_base"].knowledge_base_id,
            actor_membership_id=target["membership"].membership_id,
        ),
        source_object=ExternalSourceObject(
            source_item_id="drive-file-1",
            source_path="/customer.pdf",
            source_version="source-version-2",
            source_modified_at=target["now"],
            media_type="application/pdf",
            title="customer.pdf",
            content_hash=target["content_hash"],
        ),
    )
    session.expire_all()
    assert unchanged is True
    assert version.document_version_id == target["version"].document_version_id
    assert session.get(
        KnowledgeSourceItem, target["source_item"].source_item_mapping_id
    ).source_version == "source-version-2"
    assert session.get(
        DocumentVersion, version.document_version_id
    ).source_version == "source-version-1"


def test_google_drive_reconcile_accepts_metadata_only_revision_drift(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        _refresh_drive_metadata_without_changing_bytes(session, target)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session, request=request
        )
        drive = ExistingFileDriveAdapter(
            target["source_item"].source_modified_at,
            version="source-version-2",
        )
        runtime = RecordingRuntimeAdapter()

        result = ConnectorRuntimeReconciliationService.reconcile_google_drive(
            session,
            request=request,
            expected_request_fingerprint=inventory.request_fingerprint,
            drive=drive,
            normalizer=RecordingNormalizer(),
            runtime_adapter=runtime,
            scratch_directory=tmp_path,
            max_file_bytes=1024,
            activation_poll_interval_seconds=0,
        )

        assert result.reconciled == 1
        assert drive.download_calls == ["drive-file-1"]
        session.expire_all()
        assert session.get(
            DocumentVersion, target["version"].document_version_id
        ).source_version == "source-version-1"
        assert session.get(
            KnowledgeRuntimeMapping, target["old_mapping"].mapping_id
        ).status == "RETIRED"
        state = session.get(
            KnowledgeSourceSyncState, target["state"].source_sync_state_id
        )
        assert state.change_cursor == "cursor-1"
        assert state.sync_generation == 2


def test_google_drive_reconcile_rejects_changed_bytes_despite_matching_metadata(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        _refresh_drive_metadata_without_changing_bytes(session, target)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session, request=request
        )
        drive = ExistingFileDriveAdapter(
            target["source_item"].source_modified_at,
            version="source-version-2",
            payload=b"customer evidencf",
        )
        runtime = RecordingRuntimeAdapter()

        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="SOURCE_CONTENT_CHANGED",
        ):
            ConnectorRuntimeReconciliationService.reconcile_google_drive(
                session,
                request=request,
                expected_request_fingerprint=inventory.request_fingerprint,
                drive=drive,
                normalizer=RecordingNormalizer(),
                runtime_adapter=runtime,
                scratch_directory=tmp_path,
                max_file_bytes=1024,
                activation_poll_interval_seconds=0,
            )

        assert drive.download_calls == ["drive-file-1"]
        assert runtime.ingest_calls == []
        session.expire_all()
        assert session.get(
            KnowledgeRuntimeMapping, target["old_mapping"].mapping_id
        ).status == "READY"


def test_nas_inventory_still_rejects_source_revision_mismatch() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session, source_type="NAS_SMB")
        target["source_item"].source_version = "sha256:" + "0" * 64
        session.commit()

        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="SOURCE_DOCUMENT_STATE_INVALID",
        ):
            ConnectorRuntimeReconciliationService.inventory(
                session,
                request=make_request(target),
            )


def test_google_drive_reconcile_rejects_stale_inventory_before_provider_read(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        drive = ExistingFileDriveAdapter(target["source_item"].source_modified_at)

        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="REQUEST_FINGERPRINT_MISMATCH",
        ):
            ConnectorRuntimeReconciliationService.reconcile_google_drive(
                session,
                request=request,
                expected_request_fingerprint="0" * 64,
                drive=drive,
                normalizer=RecordingNormalizer(),
                runtime_adapter=RecordingRuntimeAdapter(),
                scratch_directory=tmp_path,
                max_file_bytes=1024,
                activation_poll_interval_seconds=0,
            )

        assert inventory.request_fingerprint != "0" * 64
        assert drive.download_calls == []
        assert session.scalar(select(func.count()).select_from(KnowledgeRuntimeMapping)) == 1


def test_google_drive_reconcile_rejects_cursor_change_before_provider_read(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        target["state"].change_cursor = "cursor-2"
        session.commit()
        drive = ExistingFileDriveAdapter(target["source_item"].source_modified_at)

        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="REQUEST_FINGERPRINT_MISMATCH",
        ):
            ConnectorRuntimeReconciliationService.reconcile_google_drive(
                session,
                request=request,
                expected_request_fingerprint=inventory.request_fingerprint,
                drive=drive,
                normalizer=RecordingNormalizer(),
                runtime_adapter=RecordingRuntimeAdapter(),
                scratch_directory=tmp_path,
                max_file_bytes=1024,
                activation_poll_interval_seconds=0,
            )

        assert drive.download_calls == []


def test_source_advisory_lock_stays_owned_across_business_session_commit() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        source_id = target["source"].source_id
        lock_id = ConnectorRuntimeReconciliationService._source_lock_id(source_id)

        with ConnectorRuntimeReconciliationService._source_advisory_lock(
            session, source_id
        ):
            session.execute(select(Tenant).where(Tenant.tenant_id == target["tenant"].tenant_id))
            session.commit()
            with ENGINE.connect() as contender:
                assert contender.scalar(
                    text("SELECT pg_try_advisory_lock(:lock_id)"),
                    {"lock_id": lock_id},
                ) is False
                contender.rollback()

        with ENGINE.connect() as contender:
            assert contender.scalar(
                text("SELECT pg_try_advisory_lock(:lock_id)"),
                {"lock_id": lock_id},
            ) is True
            contender.execute(
                text("SELECT pg_advisory_unlock(:lock_id)"),
                {"lock_id": lock_id},
            )
            contender.commit()


@pytest.mark.parametrize("with_older_history,tamper", [(False, None), (True, "missing"), (True, "older")])
def test_google_drive_reconcile_rerun_is_idempotent_without_runtime_write(
    tmp_path: Path,
    with_older_history: bool,
    tamper: str | None,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        if with_older_history:
            add_retired_runtime_binding(
                session, target, runtime_generation_id="generation-history",
                runtime_dataset_id="dataset-history",
            )
            older_mapping = add_runtime_mapping_with_evidence(
                session, target, status="RETIRED",
                runtime_document_id="runtime-document-history",
                runtime_generation_id="generation-history",
                runtime_dataset_id="dataset-history",
            )
        request = make_request(target)
        first_inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        drive = ExistingFileDriveAdapter(target["source_item"].source_modified_at)
        first_runtime = RecordingRuntimeAdapter()
        ConnectorRuntimeReconciliationService.reconcile_google_drive(
            session,
            request=request,
            expected_request_fingerprint=first_inventory.request_fingerprint,
            drive=drive,
            normalizer=RecordingNormalizer(),
            runtime_adapter=first_runtime,
            scratch_directory=tmp_path,
            max_file_bytes=1024,
            activation_poll_interval_seconds=0,
        )
        second_inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        second_runtime = RecordingRuntimeAdapter()
        drive.download_calls.clear()

        assert second_inventory.request_fingerprint == first_inventory.request_fingerprint

        result = ConnectorRuntimeReconciliationService.reconcile_google_drive(
            session,
            request=request,
            expected_request_fingerprint=first_inventory.request_fingerprint,
            drive=drive,
            normalizer=RecordingNormalizer(),
            runtime_adapter=second_runtime,
            scratch_directory=tmp_path,
            max_file_bytes=1024,
            activation_poll_interval_seconds=0,
        )

        assert result.reconciled == 0
        assert result.already_ready == 1
        assert drive.download_calls == []
        assert second_runtime.ingest_calls == []
        assert second_runtime.retrieve_calls == []
        assert session.scalar(select(func.count()).select_from(KnowledgeRuntimeMapping)) == 2 + int(with_older_history)
        if with_older_history:
            missing_predecessor = str(uuid4()) if tamper == "missing" else str(older_mapping.mapping_id)
            for event in session.scalars(select(Event).where(
                Event.correlation_id == str(request.operation_id),
            )):
                event.payload = {**event.payload, "previous_runtime_mapping_id": missing_predecessor}
            session.commit()
            expected_error = "RUNTIME_MAPPING_AMBIGUOUS" if tamper == "missing" else "REQUEST_FINGERPRINT_MISMATCH"
            with pytest.raises(ConnectorRuntimeReconcileError, match=expected_error):
                ConnectorRuntimeReconciliationService.inventory(session, request=request)
        assert session.scalar(
            select(func.count()).select_from(Event).where(
                Event.event_type == "knowledge_source.runtime_reconcile_completed",
                Event.correlation_id == str(request.operation_id),
            )
        ) == 1


def test_multi_document_operation_audit_is_per_item_and_rerun_is_zero_write(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        add_second_retired_connector_document(session, target)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        drive = ExistingFileDriveAdapter(
            target["source_item"].source_modified_at,
            file_ids=("drive-file-1", "drive-file-2"),
        )
        runtime = MultiDocumentRecordingRuntimeAdapter()

        first = ConnectorRuntimeReconciliationService.reconcile_google_drive(
            session,
            request=request,
            expected_request_fingerprint=inventory.request_fingerprint,
            drive=drive,
            normalizer=RecordingNormalizer(),
            runtime_adapter=runtime,
            scratch_directory=tmp_path,
            max_file_bytes=1024,
            activation_poll_interval_seconds=0,
        )
        rerun_inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        drive.download_calls.clear()
        runtime.ingest_calls.clear()
        runtime.retrieve_calls.clear()
        second = ConnectorRuntimeReconciliationService.reconcile_google_drive(
            session,
            request=request,
            expected_request_fingerprint=inventory.request_fingerprint,
            drive=drive,
            normalizer=RecordingNormalizer(),
            runtime_adapter=runtime,
            scratch_directory=tmp_path,
            max_file_bytes=1024,
            activation_poll_interval_seconds=0,
        )

        assert first.reconciled == 2
        assert rerun_inventory.request_fingerprint == inventory.request_fingerprint
        assert second.reconciled == 0
        assert second.already_ready == 2
        assert drive.download_calls == []
        assert runtime.ingest_calls == []
        assert runtime.retrieve_calls == []
        assert session.scalar(
            select(func.count()).select_from(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.status == "READY"
            )
        ) == 2
        assert session.scalar(
            select(func.count()).select_from(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.status == "RETIRED"
            )
        ) == 2
        assert session.scalar(
            select(func.count()).select_from(Event).where(
                Event.correlation_id == str(request.operation_id),
                Event.event_type.in_(
                    (
                        "knowledge_source.runtime_reconcile_started",
                        "knowledge_source.runtime_reconcile_completed",
                    )
                ),
            )
        ) == 4


def test_ready_rerun_repairs_missing_completion_event_without_remote_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        drive = ExistingFileDriveAdapter(target["source_item"].source_modified_at)
        runtime = RecordingRuntimeAdapter()
        original_record = ConnectorRuntimeReconciliationService._record_operation_event

        def fail_completion(*args, **kwargs):
            if kwargs.get("event_type") == "knowledge_source.runtime_reconcile_completed":
                raise ConnectorRuntimeReconcileError("AUDIT_PERSISTENCE_FAILED")
            return original_record(*args, **kwargs)

        monkeypatch.setattr(
            ConnectorRuntimeReconciliationService,
            "_record_operation_event",
            staticmethod(fail_completion),
        )
        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="AUDIT_PERSISTENCE_FAILED",
        ):
            ConnectorRuntimeReconciliationService.reconcile_google_drive(
                session,
                request=request,
                expected_request_fingerprint=inventory.request_fingerprint,
                drive=drive,
                normalizer=RecordingNormalizer(),
                runtime_adapter=runtime,
                scratch_directory=tmp_path,
                max_file_bytes=1024,
                activation_poll_interval_seconds=0,
            )

        monkeypatch.setattr(
            ConnectorRuntimeReconciliationService,
            "_record_operation_event",
            staticmethod(original_record),
        )
        drive.download_calls.clear()
        runtime.ingest_calls.clear()
        runtime.retrieve_calls.clear()
        repaired = ConnectorRuntimeReconciliationService.reconcile_google_drive(
            session,
            request=request,
            expected_request_fingerprint=inventory.request_fingerprint,
            drive=drive,
            normalizer=RecordingNormalizer(),
            runtime_adapter=runtime,
            scratch_directory=tmp_path,
            max_file_bytes=1024,
            activation_poll_interval_seconds=0,
        )
        third = ConnectorRuntimeReconciliationService.reconcile_google_drive(
            session,
            request=request,
            expected_request_fingerprint=inventory.request_fingerprint,
            drive=drive,
            normalizer=RecordingNormalizer(),
            runtime_adapter=runtime,
            scratch_directory=tmp_path,
            max_file_bytes=1024,
            activation_poll_interval_seconds=0,
        )

        assert repaired.reconciled == third.reconciled == 0
        assert drive.download_calls == []
        assert runtime.ingest_calls == []
        assert runtime.retrieve_calls == []
        assert session.scalar(select(func.count()).select_from(KnowledgeRuntimeMapping)) == 2
        assert session.scalar(
            select(func.count()).select_from(Event).where(
                Event.event_type == "knowledge_source.runtime_reconcile_completed",
                Event.correlation_id == str(request.operation_id),
            )
        ) == 1


def test_failed_attempt_reuses_single_started_event_on_same_operation_retry(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        item = inventory.items[0]
        material = tmp_path / "customer.pdf"
        material.write_bytes(b"customer evidence")

        with pytest.raises(RuntimeIngestionFailed):
            ConnectorRuntimeReconciliationService.reconcile_item(
                session,
                inventory=inventory,
                item=item,
                original_path=material,
                normalizer=DriftedLocatorNormalizer(),
                runtime_adapter=RecordingRuntimeAdapter(),
                activation_poll_interval_seconds=0,
            )

        result = ConnectorRuntimeReconciliationService.reconcile_item(
            session,
            inventory=inventory,
            item=item,
            original_path=material,
            normalizer=RecordingNormalizer(),
            runtime_adapter=RecordingRuntimeAdapter(),
            activation_poll_interval_seconds=0,
        )

        assert result.runtime_mapping_status == "READY"
        assert session.scalar(
            select(func.count()).select_from(Event).where(
                Event.event_type
                == "knowledge_source.runtime_reconcile_started",
                Event.correlation_id == str(request.operation_id),
            )
        ) == 1
        assert session.scalar(
            select(func.count()).select_from(Event).where(
                Event.event_type
                == "knowledge_source.runtime_reconcile_completed",
                Event.correlation_id == str(request.operation_id),
            )
        ) == 1
        assert session.scalar(
            select(func.count()).select_from(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.status == "READY"
            )
        ) == 1


def test_started_event_ack_uncertainty_is_reconciled_without_duplicate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        original_record = ConnectorRuntimeReconciliationService._record_operation_event

        def commit_then_lose_ack(*args, **kwargs):
            result = original_record(*args, **kwargs)
            if kwargs.get("event_type") == "knowledge_source.runtime_reconcile_started":
                raise ConnectorRuntimeReconcileError("AUDIT_PERSISTENCE_FAILED")
            return result

        monkeypatch.setattr(
            ConnectorRuntimeReconciliationService,
            "_record_operation_event",
            staticmethod(commit_then_lose_ack),
        )
        result = ConnectorRuntimeReconciliationService.reconcile_google_drive(
            session,
            request=request,
            expected_request_fingerprint=inventory.request_fingerprint,
            drive=ExistingFileDriveAdapter(target["source_item"].source_modified_at),
            normalizer=RecordingNormalizer(),
            runtime_adapter=RecordingRuntimeAdapter(),
            scratch_directory=tmp_path,
            max_file_bytes=1024,
            activation_poll_interval_seconds=0,
        )

        assert result.reconciled == 1
        assert session.scalar(
            select(func.count()).select_from(Event).where(
                Event.event_type
                == "knowledge_source.runtime_reconcile_started",
                Event.correlation_id == str(request.operation_id),
            )
        ) == 1


@pytest.mark.parametrize(
    ("mutation", "expected_error"),
    (
        ("duplicate", "EVENT_AMBIGUOUS"),
        ("metadata", "EVENT_AMBIGUOUS"),
        ("operation_payload", "OPERATION_ID_CONFLICT"),
    ),
)
def test_existing_started_event_must_be_exact_before_runtime_retry(
    tmp_path: Path,
    mutation: str,
    expected_error: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        item = inventory.items[0]
        material = tmp_path / "customer.pdf"
        material.write_bytes(b"customer evidence")
        ConnectorRuntimeReconciliationService._record_operation_event(
            session,
            inventory=inventory,
            item=item,
            event_type="knowledge_source.runtime_reconcile_started",
            status="STARTED",
        )
        started = session.scalar(
            select(Event).where(
                Event.event_type
                == "knowledge_source.runtime_reconcile_started",
                Event.correlation_id == str(request.operation_id),
            )
        )
        if mutation == "duplicate":
            session.add(
                Event(
                    event_type=started.event_type,
                    tenant_id=started.tenant_id,
                    actor_type=started.actor_type,
                    source=started.source,
                    severity=started.severity,
                    sensitivity=started.sensitivity,
                    correlation_id=started.correlation_id,
                    resource_type=started.resource_type,
                    resource_id=started.resource_id,
                    payload=started.payload,
                )
            )
        elif mutation == "metadata":
            started.sensitivity = "STANDARD"
        else:
            started.payload = {**started.payload, "request_fingerprint": "0" * 64}
        session.commit()
        runtime = RecordingRuntimeAdapter()

        with pytest.raises(ConnectorRuntimeReconcileError, match=expected_error):
            ConnectorRuntimeReconciliationService.reconcile_item(
                session,
                inventory=inventory,
                item=item,
                original_path=material,
                normalizer=RecordingNormalizer(),
                runtime_adapter=runtime,
                activation_poll_interval_seconds=0,
            )

        assert runtime.ingest_calls == []


def test_completion_event_ack_uncertainty_is_reconciled_without_duplicate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        original_record = ConnectorRuntimeReconciliationService._record_operation_event

        def commit_then_lose_ack(*args, **kwargs):
            result = original_record(*args, **kwargs)
            if kwargs.get("event_type") == "knowledge_source.runtime_reconcile_completed":
                raise ConnectorRuntimeReconcileError("AUDIT_PERSISTENCE_FAILED")
            return result

        monkeypatch.setattr(
            ConnectorRuntimeReconciliationService,
            "_record_operation_event",
            staticmethod(commit_then_lose_ack),
        )
        result = ConnectorRuntimeReconciliationService.reconcile_google_drive(
            session,
            request=request,
            expected_request_fingerprint=inventory.request_fingerprint,
            drive=ExistingFileDriveAdapter(target["source_item"].source_modified_at),
            normalizer=RecordingNormalizer(),
            runtime_adapter=RecordingRuntimeAdapter(),
            scratch_directory=tmp_path,
            max_file_bytes=1024,
            activation_poll_interval_seconds=0,
        )

        assert result.reconciled == 1
        assert session.scalar(
            select(func.count()).select_from(Event).where(
                Event.event_type == "knowledge_source.runtime_reconcile_completed",
                Event.correlation_id == str(request.operation_id),
            )
        ) == 1


def test_duplicate_completion_event_is_ambiguous_and_fails_closed(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        drive = ExistingFileDriveAdapter(target["source_item"].source_modified_at)
        ConnectorRuntimeReconciliationService.reconcile_google_drive(
            session,
            request=request,
            expected_request_fingerprint=inventory.request_fingerprint,
            drive=drive,
            normalizer=RecordingNormalizer(),
            runtime_adapter=RecordingRuntimeAdapter(),
            scratch_directory=tmp_path,
            max_file_bytes=1024,
            activation_poll_interval_seconds=0,
        )
        completed = session.scalar(
            select(Event).where(
                Event.event_type == "knowledge_source.runtime_reconcile_completed",
                Event.correlation_id == str(request.operation_id),
            )
        )
        session.add(
            Event(
                event_type=completed.event_type,
                tenant_id=completed.tenant_id,
                actor_type=completed.actor_type,
                source=completed.source,
                severity=completed.severity,
                sensitivity=completed.sensitivity,
                correlation_id=completed.correlation_id,
                resource_type=completed.resource_type,
                resource_id=completed.resource_id,
                payload=completed.payload,
            )
        )
        session.commit()
        drive.download_calls.clear()

        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="EVENT_AMBIGUOUS",
        ):
            ConnectorRuntimeReconciliationService.reconcile_google_drive(
                session,
                request=request,
                expected_request_fingerprint=inventory.request_fingerprint,
                drive=drive,
                normalizer=RecordingNormalizer(),
                runtime_adapter=RecordingRuntimeAdapter(),
                scratch_directory=tmp_path,
                max_file_bytes=1024,
                activation_poll_interval_seconds=0,
            )

        assert drive.download_calls == []


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    (
        ("schema_version", "2"),
        ("actor_type", "USER"),
        ("severity", "WARNING"),
        ("sensitivity", "STANDARD"),
    ),
)
def test_ready_operation_rejects_non_restricted_event_metadata(
    tmp_path: Path,
    field_name: str,
    invalid_value: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        drive = ExistingFileDriveAdapter(target["source_item"].source_modified_at)
        ConnectorRuntimeReconciliationService.reconcile_google_drive(
            session,
            request=request,
            expected_request_fingerprint=inventory.request_fingerprint,
            drive=drive,
            normalizer=RecordingNormalizer(),
            runtime_adapter=RecordingRuntimeAdapter(),
            scratch_directory=tmp_path,
            max_file_bytes=1024,
            activation_poll_interval_seconds=0,
        )
        completed = session.scalar(
            select(Event).where(
                Event.event_type == "knowledge_source.runtime_reconcile_completed",
                Event.correlation_id == str(request.operation_id),
            )
        )
        setattr(completed, field_name, invalid_value)
        session.commit()
        drive.download_calls.clear()

        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="EVENT_AMBIGUOUS",
        ):
            ConnectorRuntimeReconciliationService.reconcile_google_drive(
                session,
                request=request,
                expected_request_fingerprint=inventory.request_fingerprint,
                drive=drive,
                normalizer=RecordingNormalizer(),
                runtime_adapter=RecordingRuntimeAdapter(),
                scratch_directory=tmp_path,
                max_file_bytes=1024,
                activation_poll_interval_seconds=0,
            )

        assert drive.download_calls == []


def test_ready_state_without_operation_provenance_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        material = tmp_path / "customer.pdf"
        material.write_bytes(b"customer evidence")
        original_record = ConnectorRuntimeReconciliationService._record_operation_event

        monkeypatch.setattr(
            ConnectorRuntimeReconciliationService,
            "_record_operation_event",
            staticmethod(lambda *args, **kwargs: None),
        )
        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="READY_STATE_OPERATION_AMBIGUOUS",
        ):
            ConnectorRuntimeReconciliationService.reconcile_item(
                session,
                inventory=inventory,
                item=inventory.items[0],
                original_path=material,
                normalizer=RecordingNormalizer(),
                runtime_adapter=RecordingRuntimeAdapter(),
                activation_poll_interval_seconds=0,
            )
        monkeypatch.setattr(
            ConnectorRuntimeReconciliationService,
            "_record_operation_event",
            staticmethod(original_record),
        )
        ready_inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        drive = ExistingFileDriveAdapter(target["source_item"].source_modified_at)

        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="READY_STATE_OPERATION_AMBIGUOUS",
        ):
            ConnectorRuntimeReconciliationService.reconcile_google_drive(
                session,
                request=request,
                expected_request_fingerprint=ready_inventory.request_fingerprint,
                drive=drive,
                normalizer=RecordingNormalizer(),
                runtime_adapter=RecordingRuntimeAdapter(),
                scratch_directory=tmp_path,
                max_file_bytes=1024,
                activation_poll_interval_seconds=0,
            )

        assert drive.download_calls == []


def test_ready_state_cannot_be_adopted_by_a_different_operation(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        first_request = make_request(target)
        first_inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=first_request,
        )
        drive = ExistingFileDriveAdapter(target["source_item"].source_modified_at)
        ConnectorRuntimeReconciliationService.reconcile_google_drive(
            session,
            request=first_request,
            expected_request_fingerprint=first_inventory.request_fingerprint,
            drive=drive,
            normalizer=RecordingNormalizer(),
            runtime_adapter=RecordingRuntimeAdapter(),
            scratch_directory=tmp_path,
            max_file_bytes=1024,
            activation_poll_interval_seconds=0,
        )
        second_request = make_request(target)
        second_inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=second_request,
        )
        drive.download_calls.clear()

        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="OPERATION_ID_CONFLICT",
        ):
            ConnectorRuntimeReconciliationService.reconcile_google_drive(
                session,
                request=second_request,
                expected_request_fingerprint=second_inventory.request_fingerprint,
                drive=drive,
                normalizer=RecordingNormalizer(),
                runtime_adapter=RecordingRuntimeAdapter(),
                scratch_directory=tmp_path,
                max_file_bytes=1024,
                activation_poll_interval_seconds=0,
            )

        assert drive.download_calls == []


def test_inventory_fingerprint_binds_cursor_and_credential_metadata() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
        baseline = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        ).request_fingerprint

        target["state"].change_cursor = "cursor-2"
        session.commit()
        cursor_changed = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        ).request_fingerprint
        assert cursor_changed != baseline

        target["state"].change_cursor = "cursor-1"
        session.execute(
            secret_records.update()
            .where(secret_records.c.secret_id == target["source_credential_ref"])
            .values(updated_at=datetime(2026, 9, 12, tzinfo=timezone.utc))
        )
        session.commit()
        source_credential_changed = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        ).request_fingerprint
        assert source_credential_changed != baseline

        session.execute(
            secret_records.update()
            .where(secret_records.c.secret_id == target["source_credential_ref"])
            .values(updated_at=datetime(2026, 9, 11, tzinfo=timezone.utc))
        )
        session.execute(
            secret_records.update()
            .where(secret_records.c.secret_id == target["credential_ref"])
            .values(updated_at=datetime(2026, 9, 12, tzinfo=timezone.utc))
        )
        session.commit()
        runtime_credential_changed = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        ).request_fingerprint
        assert runtime_credential_changed != baseline


def test_google_drive_reconcile_fails_closed_when_provider_content_changed(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        drive = ExistingFileDriveAdapter(target["source_item"].source_modified_at)
        drive.modified_at = datetime(2026, 9, 12, tzinfo=timezone.utc)
        runtime = RecordingRuntimeAdapter()

        with pytest.raises(
            ConnectorRuntimeReconcileError,
            match="SOURCE_CONTENT_CHANGED",
        ):
            ConnectorRuntimeReconciliationService.reconcile_google_drive(
                session,
                request=request,
                expected_request_fingerprint=inventory.request_fingerprint,
                drive=drive,
                normalizer=RecordingNormalizer(),
                runtime_adapter=runtime,
                scratch_directory=tmp_path,
                max_file_bytes=1024,
                activation_poll_interval_seconds=0,
            )

        assert drive.download_calls == []
        assert runtime.ingest_calls == []
        assert (
            session.get(
                KnowledgeRuntimeMapping,
                target["old_mapping"].mapping_id,
            ).status
            == "READY"
        )


def test_reconcile_item_fails_closed_when_sync_cursor_changes_before_activation(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=make_request(target),
        )
        material = tmp_path / "customer.pdf"
        material.write_bytes(b"customer evidence")
        adapter = RecordingRuntimeAdapter()
        original_retrieve = adapter.retrieve

        def change_cursor_then_retrieve(request):
            with Session(ENGINE, autoflush=False, expire_on_commit=False) as other:
                state = other.get(
                    KnowledgeSourceSyncState,
                    target["state"].source_sync_state_id,
                )
                state.change_cursor = "cursor-2"
                other.commit()
            return original_retrieve(request)

        adapter.retrieve = change_cursor_then_retrieve

        with pytest.raises(RuntimeIngestionFailed) as error:
            ConnectorRuntimeReconciliationService.reconcile_item(
                session,
                inventory=inventory,
                item=inventory.items[0],
                original_path=material,
                normalizer=RecordingNormalizer(),
                runtime_adapter=adapter,
                activation_poll_interval_seconds=0,
            )

        session.expire_all()
        assert error.value.code == "ACTIVATION:STALE"
        assert (
            session.get(
                KnowledgeRuntimeMapping,
                target["old_mapping"].mapping_id,
            ).status
            == "READY"
        )
        assert (
            session.get(
                KnowledgeRuntimeMapping,
                error.value.runtime_mapping_id,
            ).status
            == "FAILED"
        )


def test_reconcile_item_fails_closed_when_prior_segment_identity_changes(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=make_request(target),
        )
        material = tmp_path / "customer.pdf"
        material.write_bytes(b"customer evidence")
        adapter = RecordingRuntimeAdapter()
        original_retrieve = adapter.retrieve

        def change_prior_segment_then_retrieve(request):
            with Session(ENGINE, autoflush=False, expire_on_commit=False) as other:
                citation = other.scalar(
                    select(CitationEvidenceMapping).where(
                        CitationEvidenceMapping.runtime_mapping_id
                        == target["old_mapping"].mapping_id
                    )
                )
                citation.runtime_segment_id = "segment-replaced"
                other.commit()
            return original_retrieve(request)

        adapter.retrieve = change_prior_segment_then_retrieve

        with pytest.raises(RuntimeIngestionFailed) as error:
            ConnectorRuntimeReconciliationService.reconcile_item(
                session,
                inventory=inventory,
                item=inventory.items[0],
                original_path=material,
                normalizer=RecordingNormalizer(),
                runtime_adapter=adapter,
                activation_poll_interval_seconds=0,
            )

        session.expire_all()
        assert error.value.code == "ACTIVATION:STALE"
        assert session.get(
            KnowledgeRuntimeMapping,
            target["old_mapping"].mapping_id,
        ).status == "READY"
        assert session.get(
            KnowledgeRuntimeMapping,
            error.value.runtime_mapping_id,
        ).status == "FAILED"


def test_reconcile_item_fails_closed_when_acl_is_revoked_before_activation(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=make_request(target),
        )
        material = tmp_path / "customer.pdf"
        material.write_bytes(b"customer evidence")
        adapter = RecordingRuntimeAdapter()
        original_retrieve = adapter.retrieve

        def revoke_acl_then_retrieve(request):
            with Session(ENGINE, autoflush=False, expire_on_commit=False) as other:
                acl = other.get(
                    KnowledgeAclEntry,
                    target["acl"].acl_entry_id,
                )
                acl.status = "REVOKED"
                acl.revoked_at = datetime.now(timezone.utc)
                other.commit()
            return original_retrieve(request)

        adapter.retrieve = revoke_acl_then_retrieve

        with pytest.raises(RuntimeIngestionFailed) as error:
            ConnectorRuntimeReconciliationService.reconcile_item(
                session,
                inventory=inventory,
                item=inventory.items[0],
                original_path=material,
                normalizer=RecordingNormalizer(),
                runtime_adapter=adapter,
                activation_poll_interval_seconds=0,
            )

        session.expire_all()
        assert error.value.code == "ACTIVATION:STALE"
        assert (
            session.get(
                KnowledgeRuntimeMapping,
                target["old_mapping"].mapping_id,
            ).status
            == "READY"
        )


def test_nas_reconcile_uses_fixed_snapshot_without_committing_scan(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_retired_connector_mapping(session, source_type="NAS_SMB")
        request = make_request(target)
        inventory = ConnectorRuntimeReconciliationService.inventory(
            session,
            request=request,
        )
        material = tmp_path / "customer.pdf"
        material.write_bytes(b"customer evidence")
        snapshot = MaterializedShareSnapshot(
            scope_ref="cifs://nas/share",
            files=(
                MaterializedShareFile(
                    source_item_id="drive-file-1",
                    basename="customer.pdf",
                    source_path="/customer.pdf",
                    media_type="application/pdf",
                    size_bytes=len(b"customer evidence"),
                    modified_at=target["source_item"].source_modified_at,
                    content_sha256=hashlib.sha256(b"customer evidence").hexdigest(),
                    materialized_path=material,
                ),
            ),
            snapshot_sha256=hashlib.sha256(b"snapshot").hexdigest(),
            root=tmp_path,
        )

        result = ConnectorRuntimeReconciliationService.reconcile_nas_snapshot(
            session,
            request=request,
            expected_request_fingerprint=inventory.request_fingerprint,
            snapshot=snapshot,
            normalizer=RecordingNormalizer(),
            runtime_adapter=RecordingRuntimeAdapter(),
            activation_poll_interval_seconds=0,
        )

        assert result.reconciled == 1
        session.expire_all()
        state = session.get(
            KnowledgeSourceSyncState,
            target["state"].source_sync_state_id,
        )
        assert state.change_cursor == "cursor-1"
        assert state.sync_generation == 2
