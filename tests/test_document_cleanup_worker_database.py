from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from threading import Event as ThreadEvent
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.background_jobs import DocumentCleanupJobPayload, DocumentCleanupProcessFailed
from app.document_cleanup_worker import BoundDocumentCleanupJobProcessor
from app.models import (
    Conversation,
    Document,
    DocumentVersion,
    Event,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    KnowledgeSourceItem,
    KnowledgeSourceSyncState,
    Message,
    MessageCitation,
    Tenant,
    TenantMembership,
    UploadedFile,
    User,
    secret_records,
)
from app.original_file_store import OriginalStorageUnavailable
from app.runtime_adapter import RuntimeAdapterError, RuntimeAdapterErrorCode
from app.runtime_ingestion_service import (
    RuntimeIngestionRejectCode,
    RuntimeIngestionRejected,
    RuntimeIngestionRequest,
    RuntimeIngestionService,
)


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)
SESSION_FACTORY = sessionmaker(
    bind=ENGINE,
    autoflush=False,
    expire_on_commit=False,
)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


def seed_cleanup_state(
    session: Session,
    *,
    mapping_status: str = "READY",
    document_status: str = "DELETING",
    include_binding: bool = True,
) -> dict[str, object]:
    now = datetime.now(timezone.utc)
    tenant = Tenant(name="Tenant A", status="ACTIVE")
    session.add(tenant)
    session.flush()
    base = KnowledgeBase(
        tenant_id=tenant.tenant_id,
        name="Knowledge",
        status="ACTIVE",
    )
    session.add(base)
    session.flush()
    document = Document(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        title="Cleanup target",
        lifecycle_status=document_status,
    )
    session.add(document)
    session.flush()
    version = DocumentVersion(
        document_id=document.document_id,
        version_number=1,
        readiness_status="READY",
        content_hash="a" * 64,
        active_from=now,
    )
    session.add(version)
    session.flush()
    if document_status == "ACTIVE":
        document.active_document_version_id = version.document_version_id

    uploaded = UploadedFile(
        tenant_id=tenant.tenant_id,
        document_id=document.document_id,
        document_version_id=version.document_version_id,
        storage_key=f"tenants/{tenant.tenant_id}/documents/{document.document_id}/original",
        original_filename="private.pdf",
        mime_type="application/pdf",
        size_bytes=1,
        sha256="a" * 64,
    )
    session.add(uploaded)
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
    historical_binding = None
    if include_binding:
        historical_binding = KnowledgeRuntimeBinding(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=base.knowledge_base_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-old",
            runtime_dataset_id=str(UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")),
            credential_ref=credential_ref,
            status="RETIRED",
            last_validated_at=now,
        )
        session.add(historical_binding)
    mapping = KnowledgeRuntimeMapping(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        document_id=document.document_id,
        document_version_id=version.document_version_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-old",
        runtime_dataset_id=str(UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")),
        runtime_document_id=(
            str(UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"))
            if mapping_status != "BUILDING"
            else None
        ),
        status=mapping_status,
        last_validated_at=now if mapping_status == "READY" else None,
        last_error="NORMALIZER:FAILED" if mapping_status == "FAILED" else None,
    )
    session.add(mapping)
    session.commit()
    return locals()


@dataclass
class RecordingSecretStore:
    calls: list[tuple[UUID, UUID]] = field(default_factory=list)

    def read(self, db: object, tenant_id: UUID, secret_id: UUID) -> str:
        self.calls.append((tenant_id, secret_id))
        return "dataset-service-token"


@dataclass
class RecordingRuntimeAdapter:
    order: list[str]
    error: Exception | None = None
    calls: list[tuple[str, str]] = field(default_factory=list)

    def retire_document(self, runtime_dataset_id: str, runtime_document_id: str) -> None:
        self.order.append("runtime")
        self.calls.append((runtime_dataset_id, runtime_document_id))
        if self.error is not None:
            raise self.error


@dataclass
class RecordingFileStore:
    order: list[str]
    error: Exception | None = None
    deleted: list[str] = field(default_factory=list)

    def delete(self, storage_key: str) -> None:
        self.order.append("original")
        self.deleted.append(storage_key)
        if self.error is not None:
            raise self.error


def build_processor(
    *,
    adapter: RecordingRuntimeAdapter,
    file_store: RecordingFileStore,
    secret_store: RecordingSecretStore | None = None,
    binding_calls: list[object] | None = None,
) -> BoundDocumentCleanupJobProcessor:
    secrets = secret_store or RecordingSecretStore()
    observed_bindings = binding_calls if binding_calls is not None else []

    def transport_factory(db: object, *, binding: object, secret_store: object, base_url: str):
        observed_bindings.append(binding)
        secret_store.read(db, binding.tenant_id, binding.credential_ref)
        assert base_url == "http://api:5001"
        return SimpleNamespace(binding=binding)

    return BoundDocumentCleanupJobProcessor(
        session_factory=SESSION_FACTORY,
        file_store=file_store,
        secret_store=secrets,
        dify_base_url="http://api:5001",
        transport_factory=transport_factory,
        runtime_adapter_factory=lambda transport: adapter,
    )


def payload(data: dict[str, object]) -> DocumentCleanupJobPayload:
    return DocumentCleanupJobPayload(
        tenant_id=data["tenant"].tenant_id,
        document_id=data["document"].document_id,
    )


def test_worker_uses_exact_historical_binding_then_runtime_original_and_finalizes() -> None:
    order: list[str] = []
    adapter = RecordingRuntimeAdapter(order)
    file_store = RecordingFileStore(order)
    secret_store = RecordingSecretStore()
    binding_calls: list[object] = []
    with Session(ENGINE, expire_on_commit=False) as session:
        data = seed_cleanup_state(session)
        job = payload(data)
        document_id = data["document"].document_id
        mapping_id = data["mapping"].mapping_id
        uploaded_id = data["uploaded"].uploaded_file_id
        credential_ref = data["credential_ref"]
        historical_binding_id = data["historical_binding"].binding_id

    processor = build_processor(
        adapter=adapter,
        file_store=file_store,
        secret_store=secret_store,
        binding_calls=binding_calls,
    )
    processor.process(job)

    assert order == ["runtime", "original"]
    assert adapter.calls == [
        (
            str(UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")),
            str(UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")),
        )
    ]
    assert len(binding_calls) == 1
    assert binding_calls[0].binding_id == historical_binding_id
    assert binding_calls[0].runtime_generation_id == "generation-old"
    assert secret_store.calls == [(job.tenant_id, credential_ref)]

    with Session(ENGINE) as verification:
        document = verification.get(Document, document_id)
        mapping = verification.get(KnowledgeRuntimeMapping, mapping_id)
        uploaded = verification.get(UploadedFile, uploaded_id)
        event = verification.scalar(
            select(Event).where(Event.event_type == "document.cleanup_succeeded")
        )
        assert document.lifecycle_status == "DELETED"
        assert document.active_document_version_id is None
        assert mapping.status == "RETIRED"
        assert uploaded.deleted_at is not None
        assert event.payload == {
            "retired_mapping_count": 1,
            "deleted_original_count": 1,
            "status": "DELETED",
        }


def test_external_source_cleanup_requires_reconcile_item_and_deletes_without_file_store() -> None:
    order: list[str] = []
    with Session(ENGINE, expire_on_commit=False) as session:
        data = seed_cleanup_state(session)
        uploaded = data["uploaded"]
        session.delete(uploaded)
        source = KnowledgeSource(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=data["base"].knowledge_base_id,
            source_type="NAS_SMB",
            source_name="NAS / SMB",
            health_status="DEGRADED",
            freshness_status="STALE",
        )
        session.add(source)
        session.flush()
        data["document"].source_id = source.source_id
        item = KnowledgeSourceItem(
            tenant_id=data["tenant"].tenant_id,
            source_id=source.source_id,
            source_item_id="hero.pdf",
            document_id=data["document"].document_id,
            source_path="/hero.pdf",
            source_version="sha256:" + "a" * 64,
            source_modified_at=datetime.now(timezone.utc),
            mime_type="application/pdf",
            last_seen_at=datetime.now(timezone.utc),
            status="RECONCILE_REQUIRED",
        )
        session.add(item)
        state = KnowledgeSourceSyncState(
            tenant_id=data["tenant"].tenant_id,
            source_id=source.source_id,
            scope_kind="SMB_SHARE",
            scope_ref="cifs://127.0.0.1:14445/aibox-demo-nas",
            change_cursor="sha256:before-delete",
            sync_generation=3,
            status="DEGRADED",
            last_successful_sync_at=datetime.now(timezone.utc),
            last_error_code="NAS_SMB:DELETE_PENDING",
        )
        session.add(state)
        session.commit()
        job = payload(data)
        item_id = item.source_item_mapping_id
        source_id = source.source_id

    adapter = RecordingRuntimeAdapter(order)
    file_store = RecordingFileStore(order)
    build_processor(adapter=adapter, file_store=file_store).process(job)

    assert order == ["runtime"]
    assert file_store.deleted == []
    with Session(ENGINE) as verification:
        assert verification.get(KnowledgeSourceItem, item_id).status == "DELETED"
        assert verification.get(Document, job.document_id).lifecycle_status == "DELETED"
        restored_source = verification.get(KnowledgeSource, source_id)
        restored_state = verification.scalar(
            select(KnowledgeSourceSyncState).where(
                KnowledgeSourceSyncState.source_id == source_id
            )
        )
        assert restored_source.health_status == "HEALTHY"
        assert restored_source.freshness_status == "CURRENT"
        assert restored_state.status == "HEALTHY"
        assert restored_state.last_error_code is None
        assert restored_state.sync_generation == 3
        assert restored_state.change_cursor == "sha256:before-delete"
        assert verification.scalar(
            select(Event).where(
                Event.event_type == "knowledge_source.item_delete_confirmed"
            )
        ) is not None


def test_external_source_cleanup_fails_closed_without_reconcile_state() -> None:
    order: list[str] = []
    with Session(ENGINE, expire_on_commit=False) as session:
        data = seed_cleanup_state(session)
        session.delete(data["uploaded"])
        source = KnowledgeSource(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=data["base"].knowledge_base_id,
            source_type="NAS_SMB",
            source_name="NAS / SMB",
        )
        session.add(source)
        session.flush()
        data["document"].source_id = source.source_id
        session.add(
            KnowledgeSourceItem(
                tenant_id=data["tenant"].tenant_id,
                source_id=source.source_id,
                source_item_id="hero.pdf",
                document_id=data["document"].document_id,
                source_path="/hero.pdf",
                source_version="sha256:" + "a" * 64,
                source_modified_at=datetime.now(timezone.utc),
                mime_type="application/pdf",
                last_seen_at=datetime.now(timezone.utc),
                status="ACTIVE",
            )
        )
        session.commit()
        job = payload(data)

    with pytest.raises(DocumentCleanupProcessFailed) as exc_info:
        build_processor(
            adapter=RecordingRuntimeAdapter(order),
            file_store=RecordingFileStore(order),
        ).process(job)
    assert exc_info.value.code == "SOURCE_ITEM:INVALID_STATE"
    assert order == []


def test_google_drive_source_uses_closed_confirmed_delete_cleanup_policy() -> None:
    order: list[str] = []
    with Session(ENGINE, expire_on_commit=False) as session:
        data = seed_cleanup_state(session)
        session.delete(data["uploaded"])
        source = KnowledgeSource(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=data["base"].knowledge_base_id,
            source_type="GOOGLE_DRIVE",
            source_name="Google Drive",
            health_status="DEGRADED",
            freshness_status="STALE",
        )
        session.add(source)
        session.flush()
        data["document"].source_id = source.source_id
        item = KnowledgeSourceItem(
                tenant_id=data["tenant"].tenant_id,
                source_id=source.source_id,
                source_item_id="drive-file-id",
                document_id=data["document"].document_id,
                source_path="/hero.pdf",
                source_version="1",
                source_modified_at=datetime.now(timezone.utc),
                mime_type="application/pdf",
                last_seen_at=datetime.now(timezone.utc),
                status="RECONCILE_REQUIRED",
            )
        session.add(item)
        session.add(
            KnowledgeSourceSyncState(
                tenant_id=data["tenant"].tenant_id,
                source_id=source.source_id,
                scope_kind="GOOGLE_DRIVE_FOLDER",
                scope_ref="folder-1",
                change_cursor="cursor-1",
                sync_generation=4,
                status="DEGRADED",
                last_successful_sync_at=datetime.now(timezone.utc),
                last_error_code="GOOGLE_DRIVE:DELETE_PENDING",
            )
        )
        user = User(primary_display_name="Historical Reader", status="ACTIVE")
        session.add(user)
        session.flush()
        membership = TenantMembership(
            tenant_id=data["tenant"].tenant_id,
            user_id=user.user_id,
            membership_status="ACTIVE",
        )
        session.add(membership)
        session.flush()
        conversation = Conversation(
            tenant_id=data["tenant"].tenant_id,
            owner_membership_id=membership.membership_id,
            origin_channel="WEB",
            visibility="OWNER_ONLY",
            status="ACTIVE",
        )
        session.add(conversation)
        session.flush()
        message = Message(
            tenant_id=data["tenant"].tenant_id,
            conversation_id=conversation.conversation_id,
            ordinal=1,
            role="ASSISTANT",
            membership_id=None,
            channel="WEB",
            content="歷史引用",
            answer_status="ANSWERED",
            trace_id="gdrive-delete-history",
            runtime_metadata_json={},
        )
        session.add(message)
        session.flush()
        citation = MessageCitation(
            tenant_id=data["tenant"].tenant_id,
            message_id=message.message_id,
            message_role="ASSISTANT",
            ordinal=1,
            document_id=data["document"].document_id,
            document_version_id=data["version"].document_version_id,
            source_id=source.source_id,
            locator_json={"kind": "pdf", "page": 1},
            display_snapshot_json={"title": "Cleanup target", "location": "第 1 頁"},
            source_snapshot_json={"source_version": "1", "freshness": "CURRENT"},
        )
        session.add(citation)
        session.commit()
        job = payload(data)
        item_id = item.source_item_mapping_id
        source_id = source.source_id
        citation_id = citation.citation_id
        document_version_id = data["version"].document_version_id
        citation_snapshot = {
            "locator_json": dict(citation.locator_json),
            "display_snapshot_json": dict(citation.display_snapshot_json),
            "source_snapshot_json": dict(citation.source_snapshot_json),
        }

    build_processor(
        adapter=RecordingRuntimeAdapter(order),
        file_store=RecordingFileStore(order),
    ).process(job)

    assert order == ["runtime"]
    with Session(ENGINE) as verification:
        assert verification.get(KnowledgeSourceItem, item_id).status == "DELETED"
        assert verification.get(Document, job.document_id).lifecycle_status == "DELETED"
        restored_source = verification.get(KnowledgeSource, source_id)
        restored_state = verification.scalar(
            select(KnowledgeSourceSyncState).where(
                KnowledgeSourceSyncState.source_id == source_id
            )
        )
        assert restored_source.health_status == "HEALTHY"
        assert restored_source.freshness_status == "CURRENT"
        assert restored_state.status == "HEALTHY"
        assert restored_state.last_error_code is None
        event = verification.scalar(
            select(Event).where(
                Event.event_type == "knowledge_source.item_delete_confirmed"
            )
        )
        assert event.payload == {"source_type": "GOOGLE_DRIVE", "status": "DELETED"}
        historical_citation = verification.get(MessageCitation, citation_id)
        assert historical_citation is not None
        assert historical_citation.document_id == job.document_id
        assert historical_citation.document_version_id == document_version_id
        assert historical_citation.locator_json == citation_snapshot["locator_json"]
        assert (
            historical_citation.display_snapshot_json
            == citation_snapshot["display_snapshot_json"]
        )
        assert (
            historical_citation.source_snapshot_json
            == citation_snapshot["source_snapshot_json"]
        )


def test_building_mapping_fences_runtime_and_original_cleanup() -> None:
    order: list[str] = []
    adapter = RecordingRuntimeAdapter(order)
    file_store = RecordingFileStore(order)
    with Session(ENGINE, expire_on_commit=False) as session:
        data = seed_cleanup_state(session, mapping_status="BUILDING")
        job = payload(data)
        document_id = data["document"].document_id

    with pytest.raises(DocumentCleanupProcessFailed) as exc_info:
        build_processor(adapter=adapter, file_store=file_store).process(job)

    assert exc_info.value.code == "CLEANUP:INGESTION_IN_PROGRESS"
    assert order == []
    with Session(ENGINE) as verification:
        assert verification.get(Document, document_id).lifecycle_status == "DELETING"


def test_runtime_failure_leaves_original_and_product_deleting_for_retry() -> None:
    order: list[str] = []
    adapter = RecordingRuntimeAdapter(
        order,
        error=RuntimeAdapterError(RuntimeAdapterErrorCode.UNAVAILABLE),
    )
    file_store = RecordingFileStore(order)
    with Session(ENGINE, expire_on_commit=False) as session:
        data = seed_cleanup_state(session)
        job = payload(data)
        document_id = data["document"].document_id
        mapping_id = data["mapping"].mapping_id

    with pytest.raises(DocumentCleanupProcessFailed) as exc_info:
        build_processor(adapter=adapter, file_store=file_store).process(job)

    assert exc_info.value.code == "RUNTIME:UNAVAILABLE"
    assert order == ["runtime"]
    assert file_store.deleted == []
    with Session(ENGINE) as verification:
        assert verification.get(Document, document_id).lifecycle_status == "DELETING"
        assert verification.get(KnowledgeRuntimeMapping, mapping_id).status == "READY"


def test_original_failure_happens_only_after_runtime_and_leaves_retryable_state() -> None:
    order: list[str] = []
    adapter = RecordingRuntimeAdapter(order)
    file_store = RecordingFileStore(
        order,
        error=OriginalStorageUnavailable("disk unavailable"),
    )
    with Session(ENGINE, expire_on_commit=False) as session:
        data = seed_cleanup_state(session)
        job = payload(data)
        document_id = data["document"].document_id

    with pytest.raises(DocumentCleanupProcessFailed) as exc_info:
        build_processor(adapter=adapter, file_store=file_store).process(job)

    assert exc_info.value.code == "ORIGINAL:UNAVAILABLE"
    assert order == ["runtime", "original"]
    with Session(ENGINE) as verification:
        assert verification.get(Document, document_id).lifecycle_status == "DELETING"


def test_missing_historical_binding_fails_before_runtime_or_original() -> None:
    order: list[str] = []
    with Session(ENGINE, expire_on_commit=False) as session:
        data = seed_cleanup_state(session, include_binding=False)
        job = payload(data)

    with pytest.raises(DocumentCleanupProcessFailed) as exc_info:
        build_processor(
            adapter=RecordingRuntimeAdapter(order),
            file_store=RecordingFileStore(order),
        ).process(job)

    assert exc_info.value.code == "RUNTIME_BINDING:UNAVAILABLE"
    assert order == []


@pytest.mark.parametrize("target", ["missing", "deleted"])
def test_missing_or_already_deleted_product_target_is_idempotent_noop(target: str) -> None:
    order: list[str] = []
    adapter = RecordingRuntimeAdapter(order)
    file_store = RecordingFileStore(order)
    with Session(ENGINE, expire_on_commit=False) as session:
        data = seed_cleanup_state(
            session,
            document_status="DELETED" if target == "deleted" else "DELETING",
        )
        job = payload(data)
        if target == "missing":
            job = job.model_copy(update={"document_id": uuid4()})

    build_processor(adapter=adapter, file_store=file_store).process(job)

    assert order == []


@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_manual_cleanup_trace_is_resource_and_tenant_bound(outcome) -> None:
    order = []
    with Session(ENGINE, expire_on_commit=False) as db:
        data = seed_cleanup_state(db)
        job = payload(data)
        trace_id = str(uuid4())
        other = Tenant(name="Trace isolation", status="ACTIVE")
        db.add(other)
        db.flush()
        for tenant_id, document_id, source, value in [
            (job.tenant_id, job.document_id, "gateway.manual_upload_cleanup", trace_id),
            (other.tenant_id, job.document_id, "gateway.manual_upload_cleanup", str(uuid4())),
            (job.tenant_id, uuid4(), "gateway.manual_upload_cleanup", str(uuid4())),
            (job.tenant_id, job.document_id, "untrusted.other_source", str(uuid4())),
        ]:
            db.add(Event(event_type="document.cleanup_requested", tenant_id=tenant_id,
                actor_type="SYSTEM", source=source, severity="INFO", sensitivity="STANDARD",
                resource_type="document", resource_id=str(document_id), trace_id=value, payload={}))
        db.commit()
    processor = build_processor(adapter=RecordingRuntimeAdapter(order), file_store=RecordingFileStore(order))
    if outcome == "success":
        processor.process(job)
        event_type = "document.cleanup_succeeded"
    else:
        processor.record_terminal_failure(job, "RUNTIME:INVALID_RESPONSE")
        processor.record_terminal_failure(job, "RUNTIME:INVALID_RESPONSE")
        event_type = "document.cleanup_failed"
    with Session(ENGINE) as db:
        events = list(db.scalars(select(Event).where(Event.event_type == event_type)))
        assert len(events) == 1
        assert events[0].trace_id == trace_id


def test_terminal_failure_event_is_bounded_and_idempotent() -> None:
    order: list[str] = []
    with Session(ENGINE, expire_on_commit=False) as session:
        data = seed_cleanup_state(session)
        job = payload(data)

    processor = build_processor(
        adapter=RecordingRuntimeAdapter(order),
        file_store=RecordingFileStore(order),
    )
    processor.record_terminal_failure(job, "RUNTIME:INVALID_RESPONSE")
    processor.record_terminal_failure(job, "RUNTIME:INVALID_RESPONSE")

    with Session(ENGINE) as verification:
        event = verification.scalar(
            select(Event).where(Event.event_type == "document.cleanup_failed")
        )
        assert event.payload == {
            "failure_code": "RUNTIME:INVALID_RESPONSE",
            "status": "DELETING",
        }
        assert verification.scalar(
            select(func.count()).select_from(Event).where(
                Event.event_type == "document.cleanup_failed"
            )
        ) == 1
        serialized = str(event.payload)
        assert "private.pdf" not in serialized
        assert "dataset-service-token" not in serialized


def test_cleanup_document_lock_fences_a_concurrent_ingestion_claim() -> None:
    with Session(ENGINE, expire_on_commit=False) as seed_session:
        data = seed_cleanup_state(
            seed_session,
            mapping_status="BUILDING",
            document_status="ACTIVE",
        )
        seed_session.delete(data["mapping"])
        seed_session.commit()
        tenant_id = data["tenant"].tenant_id
        document_id = data["document"].document_id
        version_id = data["version"].document_version_id

    request = RuntimeIngestionRequest(
        tenant_id=tenant_id,
        document_version_id=version_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-old",
        runtime_dataset_id=str(UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")),
    )
    started = ThreadEvent()

    def claim() -> str:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as worker_db:
            started.set()
            try:
                RuntimeIngestionService._claim(
                    worker_db,
                    request,
                    recover_stalled_attempt=True,
                )
                return "CLAIMED"
            except RuntimeIngestionRejected as exc:
                return exc.code.value

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as cleanup_db:
        document = cleanup_db.scalar(
            select(Document)
            .where(Document.document_id == document_id)
            .with_for_update()
        )
        document.lifecycle_status = "DELETING"
        document.active_document_version_id = None
        cleanup_db.flush()

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(claim)
            assert started.wait(timeout=1)
            with pytest.raises(FutureTimeout):
                future.result(timeout=0.2)
            cleanup_db.commit()
            assert future.result(timeout=5) == RuntimeIngestionRejectCode.TARGET_NOT_FOUND.value

    with Session(ENGINE) as verification:
        assert verification.scalar(
            select(func.count()).select_from(KnowledgeRuntimeMapping)
        ) == 0
