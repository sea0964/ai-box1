from __future__ import annotations

import io
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, select, text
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
from app.background_jobs import RuntimeIngestionJobPayload
from app.context_services import AIBoxIdentityContext
from app.conversation_query_service import (
    ConversationQueryRequest,
    ConversationQueryService,
)
from app.evidence_normalizer import PdfLocator, make_evidence_chunk
from app.knowledge_permission_scope import KnowledgeScopeDecision
from app.manual_upload_service import ManualUploadService
from app.models import (
    CitationEvidenceMapping,
    Deployment,
    Document,
    DocumentVersion,
    Event,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    Tenant,
    TenantMembership,
    User,
    secret_records,
)
from app.original_file_store import LocalOriginalFileStore
from app.runtime_adapter import (
    RuntimeAdapterError,
    RuntimeAdapterErrorCode,
    RuntimeIngestResult,
    RuntimeRetrievalCandidate,
    RuntimeSegmentRef,
)
from app.runtime_ingestion_service import (
    RuntimeIngestionFailed,
    RuntimeIngestionRequest,
    RuntimeIngestionService,
)
from app.secure_retrieval_service import (
    SecureRetrievalRequest,
    SecureRetrievalService,
)


V1 = b"%PDF-1.7\nmanual upload version one"
V2 = b"%PDF-1.7\nmanual upload version two"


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


@dataclass
class RecordingDispatcher:
    payloads: list[RuntimeIngestionJobPayload] = field(default_factory=list)

    def enqueue_runtime_ingestion(self, payload: RuntimeIngestionJobPayload) -> bool:
        self.payloads.append(payload)
        return True


class VersionAwareNormalizer:
    def normalize(
        self,
        original_path: Path,
        media_type: str,
        document_version_id: UUID,
    ) -> tuple[object, ...]:
        payload = original_path.read_bytes()
        assert media_type == "application/pdf"
        text_value = "版本二的新證據" if payload == V2 else "版本一的舊證據"
        page = 2 if payload == V2 else 1
        return (make_evidence_chunk(text_value, PdfLocator(page=page)),)


class StatefulRuntimeAdapter:
    def __init__(self) -> None:
        self.evidence_by_mapping: dict[UUID, object] = {}
        self.retrieve_calls: list[object] = []
        self.fail_next_ingest = False

    def ingest(self, request: object) -> RuntimeIngestResult:
        if self.fail_next_ingest:
            self.fail_next_ingest = False
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.UNAVAILABLE)
        chunk = request.chunks[0]
        self.evidence_by_mapping[request.runtime_mapping_id] = chunk
        return RuntimeIngestResult(
            runtime_document_id=f"runtime-document-{request.runtime_mapping_id}",
            segments=(
                RuntimeSegmentRef(
                    runtime_segment_id="segment-1",
                    position=1,
                    content_hash=chunk.content_hash,
                ),
            ),
        )

    def retrieve(self, request: object) -> tuple[RuntimeRetrievalCandidate, ...]:
        self.retrieve_calls.append(request)
        mapping_id = request.allowed_runtime_mapping_ids[0]
        chunk = self.evidence_by_mapping[mapping_id]
        return (
            RuntimeRetrievalCandidate(
                runtime_mapping_id=mapping_id,
                runtime_document_id=f"runtime-document-{mapping_id}",
                runtime_segment_id="segment-1",
                text=chunk.text,
                score=1.0,
            ),
        )

    def retire_document(self, runtime_dataset_id: str, runtime_document_id: str) -> None:
        return None


class RuntimeProvider:
    def __init__(self, adapter: StatefulRuntimeAdapter) -> None:
        self.adapter = adapter
        self.targets: list[object] = []

    def resolve(self, db: Session, *, tenant_id: UUID, target: object) -> object:
        self.targets.append(target)
        return self.adapter


class NeverProvider:
    def resolve(self, *args: object, **kwargs: object) -> object:
        raise AssertionError("denied query must not resolve an external runtime")


def identity(subject: str) -> ExternalIdentity:
    return ExternalIdentity(
        provider="KEYCLOAK",
        issuer="https://identity.example.test/realms/aibox",
        subject=subject,
        username=subject,
        email=None,
        assurance="STANDARD",
    )


def seed_contexts(session: Session) -> dict[str, object]:
    tenant = Tenant(name="Hero Tenant", status="ACTIVE")
    creator = User(primary_display_name="Uploader", status="ACTIVE")
    denied_user = User(primary_display_name="Denied User", status="ACTIVE")
    session.add_all([tenant, creator, denied_user])
    session.flush()
    session.add(
        Deployment(
            tenant_id=tenant.tenant_id,
            deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
            environment="TEST",
            lifecycle_status="ACTIVE",
            health_status="UNKNOWN",
        )
    )
    creator_membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=creator.user_id,
        membership_status="ACTIVE",
    )
    denied_membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=denied_user.user_id,
        membership_status="ACTIVE",
    )
    knowledge_base = KnowledgeBase(
        tenant_id=tenant.tenant_id,
        name="Hero Knowledge",
        status="ACTIVE",
    )
    session.add_all([creator_membership, denied_membership, knowledge_base])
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
    session.add(
        KnowledgeRuntimeBinding(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=knowledge_base.knowledge_base_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-1",
            runtime_dataset_id="dataset-1",
            credential_ref=credential_ref,
            status="ACTIVE",
            last_validated_at=now,
        )
    )
    session.commit()
    creator_context = AIBoxIdentityContext(
        external_identity=identity("creator"),
        user=creator,
        membership=creator_membership,
        tenant=tenant,
        roles=[],
    )
    denied_context = AIBoxIdentityContext(
        external_identity=identity("denied"),
        user=denied_user,
        membership=denied_membership,
        tenant=tenant,
        roles=[],
    )
    return locals()


def process_payload(
    session: Session,
    *,
    payload: RuntimeIngestionJobPayload,
    file_store: LocalOriginalFileStore,
    adapter: StatefulRuntimeAdapter,
    scratch_directory: Path,
) -> object:
    return RuntimeIngestionService.process(
        session,
        request=RuntimeIngestionRequest(**payload.model_dump(exclude={"schema_version"})),
        file_store=file_store,
        normalizer=VersionAwareNormalizer(),
        runtime_adapter=adapter,
        scratch_directory=scratch_directory,
        activation_poll_interval_seconds=0,
    )


def test_manual_upload_v1_to_v2_ready_retrieval_denial_and_audit(
    tmp_path: Path,
) -> None:
    store = LocalOriginalFileStore(tmp_path / "originals")
    dispatcher = RecordingDispatcher()
    adapter = StatefulRuntimeAdapter()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_contexts(session)
        v1 = ManualUploadService.create(
            session,
            context=data["creator_context"],
            knowledge_base_id=data["knowledge_base"].knowledge_base_id,
            file_stream=io.BytesIO(V1),
            original_filename="hero.pdf",
            title="Hero Manual Upload",
            file_store=store,
            max_bytes=1024,
            dispatcher=dispatcher,
        )
        process_payload(
            session,
            payload=dispatcher.payloads.pop(0),
            file_store=store,
            adapter=adapter,
            scratch_directory=tmp_path,
        )
        v1_mapping = session.scalar(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.document_version_id == v1.document_version_id
            )
        )
        assert v1_mapping is not None

        v2 = ManualUploadService.create_version(
            session,
            context=data["creator_context"],
            knowledge_base_id=data["knowledge_base"].knowledge_base_id,
            document_id=v1.document_id,
            file_stream=io.BytesIO(V2),
            original_filename="hero-updated.pdf",
            file_store=store,
            max_bytes=1024,
            dispatcher=dispatcher,
        )
        document = session.get(Document, v1.document_id)
        assert document is not None
        assert document.active_document_version_id == v1.document_version_id
        assert session.get(DocumentVersion, v2.document_version_id).readiness_status == (
            "PROCESSING"
        )

        process_payload(
            session,
            payload=dispatcher.payloads.pop(0),
            file_store=store,
            adapter=adapter,
            scratch_directory=tmp_path,
        )
        session.expire_all()
        document = session.get(Document, v1.document_id)
        v2_mapping = session.scalar(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.document_version_id == v2.document_version_id
            )
        )
        assert document is not None
        assert v2_mapping is not None
        assert document.active_document_version_id == v2.document_version_id
        assert v2_mapping.status == "READY"
        v2_citation = session.scalar(
            select(CitationEvidenceMapping).where(
                CitationEvidenceMapping.runtime_mapping_id == v2_mapping.mapping_id
            )
        )
        assert v2_citation is not None
        assert v2_citation.locator_json["kind"] == "pdf"
        assert v2_citation.locator_json["page"] == 2

        provider = RuntimeProvider(adapter)
        retrieval = SecureRetrievalService.retrieve(
            session,
            context=data["creator_context"],
            request=SecureRetrievalRequest(
                knowledge_base_id=data["knowledge_base"].knowledge_base_id,
                question="新版內容是什麼？",
            ),
            adapter_provider=provider,
        )
        assert retrieval.decision is KnowledgeScopeDecision.AUTHORIZED
        assert retrieval.context.items[0].document_version_id == v2.document_version_id
        assert retrieval.context.items[0].runtime_mapping_id == v2_mapping.mapping_id
        assert provider.targets[0].allowed_runtime_mapping_ids == (v2_mapping.mapping_id,)
        assert v1_mapping.mapping_id not in provider.targets[0].allowed_runtime_mapping_ids

        denied = ConversationQueryService.execute(
            session,
            context=data["denied_context"],
            request=ConversationQueryRequest(
                knowledge_base_id=data["knowledge_base"].knowledge_base_id,
                question="新版內容是什麼？",
            ),
            retrieval_provider=NeverProvider(),
            workflow_provider=NeverProvider(),
        )
        assert denied.message.answer_status == "DENIED"
        assert denied.citations == ()
        denial_event = session.scalar(
            select(Event).where(Event.event_type == "permission.denied")
        )
        assert denial_event is not None
        assert denial_event.payload["requested_scope"] == "KNOWLEDGE_QUERY"


def test_failed_v2_ingestion_preserves_v1_active_mapping_and_citation(
    tmp_path: Path,
) -> None:
    store = LocalOriginalFileStore(tmp_path / "originals")
    dispatcher = RecordingDispatcher()
    adapter = StatefulRuntimeAdapter()

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_contexts(session)
        v1 = ManualUploadService.create(
            session,
            context=data["creator_context"],
            knowledge_base_id=data["knowledge_base"].knowledge_base_id,
            file_stream=io.BytesIO(V1),
            original_filename="hero.pdf",
            title="Hero Manual Upload",
            file_store=store,
            max_bytes=1024,
            dispatcher=dispatcher,
        )
        process_payload(
            session,
            payload=dispatcher.payloads.pop(0),
            file_store=store,
            adapter=adapter,
            scratch_directory=tmp_path,
        )
        v1_mapping = session.scalar(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.document_version_id == v1.document_version_id
            )
        )
        assert v1_mapping is not None

        v2 = ManualUploadService.create_version(
            session,
            context=data["creator_context"],
            knowledge_base_id=data["knowledge_base"].knowledge_base_id,
            document_id=v1.document_id,
            file_stream=io.BytesIO(V2),
            original_filename="hero-updated.pdf",
            file_store=store,
            max_bytes=1024,
            dispatcher=dispatcher,
        )
        adapter.fail_next_ingest = True
        with pytest.raises(RuntimeIngestionFailed):
            process_payload(
                session,
                payload=dispatcher.payloads.pop(0),
                file_store=store,
                adapter=adapter,
                scratch_directory=tmp_path,
            )

        session.expire_all()
        document = session.get(Document, v1.document_id)
        failed_version = session.get(DocumentVersion, v2.document_version_id)
        assert document is not None
        assert failed_version is not None
        assert document.active_document_version_id == v1.document_version_id
        assert failed_version.readiness_status == "FAILED"
        assert session.get(KnowledgeRuntimeMapping, v1_mapping.mapping_id).status == "READY"
        assert session.scalar(
            select(CitationEvidenceMapping).where(
                CitationEvidenceMapping.runtime_mapping_id == v1_mapping.mapping_id
            )
        ) is not None
