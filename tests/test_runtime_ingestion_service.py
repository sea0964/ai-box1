from __future__ import annotations

import hashlib
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select, text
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

from app.evidence_normalizer import (
    EvidenceNormalizationError,
    NormalizationErrorCode,
    PptxLocator,
    make_evidence_chunk,
)
from app.models import (
    CitationEvidenceMapping,
    Document,
    DocumentVersion,
    Deployment,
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
    UploadedFile,
    User,
    secret_records,
)
from app.runtime_adapter import (
    RuntimeAdapterError,
    RuntimeAdapterErrorCode,
    RuntimeIngestResult,
    RuntimeRetrievalCandidate,
    RuntimeSegmentRef,
)
from app.runtime_ingestion_service import (
    ExternalSourceRuntimeReconcileGuard,
    RuntimeIngestionFailed,
    RuntimeIngestionRejectCode,
    RuntimeIngestionRejected,
    RuntimeIngestionRequest,
    RuntimeIngestionService,
    _StageFailure,
)


ORIGINAL = b"%PDF-1.7\nimmutable original"
STORAGE_KEY = "tenants/t/documents/d/versions/v/original"


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)


def credential_metadata_fingerprint(session: Session, secret_id) -> str:
    row = session.execute(
        select(
            secret_records.c.secret_id,
            secret_records.c.secret_type,
            secret_records.c.status,
            secret_records.c.key_version,
            secret_records.c.created_at,
            secret_records.c.updated_at,
        ).where(secret_records.c.secret_id == secret_id)
    ).mappings().one()
    return hashlib.sha256(
        json.dumps(
            {
                "secret_id": str(row["secret_id"]),
                "secret_type": str(row["secret_type"]),
                "status": str(row["status"]),
                "key_version": str(row["key_version"]),
                "created_at": row["created_at"].isoformat(),
                "updated_at": row["updated_at"].isoformat(),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")
    ).hexdigest()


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


class MemoryOriginalStore:
    def __init__(self, payload: bytes = ORIGINAL) -> None:
        self.payload = payload

    def open(self, storage_key: str) -> io.BytesIO:
        return io.BytesIO(self.payload)

    def store(self, storage_key: str, binary_stream: object, max_bytes: int) -> object:
        raise AssertionError("store must not be called")

    def delete(self, storage_key: str) -> None:
        raise AssertionError("delete must not be called")


class RecordingNormalizer:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[bytes, str, object]] = []
        self.chunks = (
            make_evidence_chunk("第一段證據", PptxLocator(slide=1)),
            make_evidence_chunk("第二段證據", PptxLocator(slide=2)),
        )

    def normalize(self, original_path: Path, media_type: str, document_version_id: object):
        self.calls.append((original_path.read_bytes(), media_type, document_version_id))
        if self.error is not None:
            raise self.error
        return self.chunks


class RecordingRuntimeAdapter:
    def __init__(
        self,
        *,
        error: Exception | None = None,
        invalid_result: bool = False,
        retrieval_responses: list[object] | None = None,
        candidate_overrides: dict[str, object] | None = None,
    ) -> None:
        self.error = error
        self.invalid_result = invalid_result
        self.retrieval_responses = list(retrieval_responses or [])
        self.candidate_overrides = dict(candidate_overrides or {})
        self.ingest_calls: list[object] = []
        self.retrieve_calls: list[object] = []
        self.retire_calls: list[tuple[str, str]] = []

    def ingest(self, request: object) -> RuntimeIngestResult:
        self.ingest_calls.append(request)
        if self.error is not None:
            raise self.error
        chunks = request.chunks
        return RuntimeIngestResult(
            runtime_document_id="runtime-document-1",
            segments=tuple(
                RuntimeSegmentRef(
                    runtime_segment_id=f"segment-{position}",
                    position=position,
                    content_hash=(
                        "0" * 64
                        if self.invalid_result and position == 1
                        else chunk.content_hash
                    ),
                )
                for position, chunk in enumerate(chunks, start=1)
            ),
        )

    def retrieve(self, request: object) -> tuple[RuntimeRetrievalCandidate, ...]:
        self.retrieve_calls.append(request)
        if self.retrieval_responses:
            response = self.retrieval_responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        values = {
            "runtime_mapping_id": request.allowed_runtime_mapping_ids[0],
            "runtime_document_id": "runtime-document-1",
            "runtime_segment_id": "segment-1",
            "text": "第一段證據",
            "score": 1.0,
        }
        values.update(self.candidate_overrides)
        return (RuntimeRetrievalCandidate(**values),)

    def retire_document(self, runtime_dataset_id: str, runtime_document_id: str) -> None:
        self.retire_calls.append((runtime_dataset_id, runtime_document_id))


def seed_target(session: Session, *, active_ready: bool = False) -> dict[str, object]:
    tenant = Tenant(name="Tenant A", status="ACTIVE")
    other_tenant = Tenant(name="Tenant B", status="ACTIVE")
    user = User(primary_display_name="Uploader", status="ACTIVE")
    session.add_all([tenant, other_tenant, user])
    session.flush()
    deployment = Deployment(
        tenant_id=tenant.tenant_id,
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        environment="TEST",
        lifecycle_status="ACTIVE",
        health_status="UNKNOWN",
    )
    session.add(deployment)
    session.flush()
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        membership_status="ACTIVE",
    )
    session.add(membership)
    session.flush()
    knowledge_base = KnowledgeBase(
        tenant_id=tenant.tenant_id,
        name="Knowledge Base",
        status="ACTIVE",
    )
    session.add(knowledge_base)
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
        knowledge_base_id=knowledge_base.knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-1",
        runtime_dataset_id="dataset-1",
        credential_ref=credential_ref,
        status="ACTIVE",
        last_validated_at=now,
    )
    document = Document(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        title="Document",
        lifecycle_status="ACTIVE",
        created_by_membership_id=membership.membership_id,
    )
    session.add_all([binding, document])
    session.flush()
    digest = hashlib.sha256(ORIGINAL).hexdigest()
    version = DocumentVersion(
        document_id=document.document_id,
        version_number=1,
        content_hash=digest,
        readiness_status="READY" if active_ready else "PROCESSING",
    )
    session.add(version)
    session.flush()
    if active_ready:
        document.active_document_version_id = version.document_version_id
    uploaded = UploadedFile(
        tenant_id=tenant.tenant_id,
        document_id=document.document_id,
        document_version_id=version.document_version_id,
        storage_key=STORAGE_KEY,
        original_filename="customer-secret-name.pdf",
        mime_type="application/pdf",
        size_bytes=len(ORIGINAL),
        sha256=digest,
    )
    acl = KnowledgeAclEntry(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        document_id=document.document_id,
        subject_type="MEMBERSHIP",
        membership_id=membership.membership_id,
        created_by_membership_id=membership.membership_id,
    )
    session.add_all([uploaded, acl])
    session.commit()
    return locals()


def make_request(target: dict[str, object], **overrides: object) -> RuntimeIngestionRequest:
    values = {
        "tenant_id": target["tenant"].tenant_id,
        "document_version_id": target["version"].document_version_id,
        "runtime_type": "DIFY",
        "runtime_generation_id": "generation-1",
        "runtime_dataset_id": "dataset-1",
    }
    values.update(overrides)
    return RuntimeIngestionRequest(**values)


def make_external_target(session: Session) -> dict[str, object]:
    target = seed_target(session)
    source_credential_ref = uuid4()
    source_credential_now = datetime.now(timezone.utc)
    session.execute(
        secret_records.insert().values(
            secret_id=source_credential_ref,
            tenant_id=target["tenant"].tenant_id,
            secret_type="GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH",
            status="ACTIVE",
            key_version="v1",
            ciphertext=b"fixture",
            data_nonce=b"fixture",
            wrapped_dek=b"fixture",
            wrap_nonce=b"fixture",
            created_at=source_credential_now,
            updated_at=source_credential_now,
        )
    )
    source = KnowledgeSource(
        tenant_id=target["tenant"].tenant_id,
        knowledge_base_id=target["knowledge_base"].knowledge_base_id,
        source_type="GOOGLE_DRIVE",
        source_name="Hero Drive",
        credential_ref=str(source_credential_ref),
        health_status="UNKNOWN",
        freshness_status="UNKNOWN",
    )
    session.add(source)
    session.flush()
    target["document"].source_id = source.source_id
    session.delete(target["uploaded"])
    session.commit()
    target["source"] = source
    target["source_credential_ref"] = source_credential_ref
    target["source_credential_now"] = source_credential_now
    return target


def count_rows(session: Session, model: type[object]) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0


def test_external_material_uses_same_ready_pipeline_without_uploaded_file(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = make_external_target(session)
        material = tmp_path / "drive-original.pdf"
        material.write_bytes(ORIGINAL)
        normalizer = RecordingNormalizer()
        adapter = RecordingRuntimeAdapter()

        result = RuntimeIngestionService.process_external_material(
            session,
            request=make_request(target),
            original_path=material,
            media_type="application/pdf",
            expected_size=len(ORIGINAL),
            expected_sha256=hashlib.sha256(ORIGINAL).hexdigest(),
            normalizer=normalizer,
            runtime_adapter=adapter,
            activation_poll_interval_seconds=0,
        )

        session.expire_all()
        mapping = session.get(KnowledgeRuntimeMapping, result.runtime_mapping_id)
        document = session.get(Document, target["document"].document_id)
        assert count_rows(session, UploadedFile) == 0
        assert mapping.status == "READY"
        assert result.product_status == "READY"
        assert document.active_document_version_id == target["version"].document_version_id
        assert normalizer.calls[0][0] == ORIGINAL
        assert len(adapter.retrieve_calls) == 1


def test_external_runtime_reconcile_preserves_active_version_timestamps(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = make_external_target(session)
        original_active_from = datetime(2026, 8, 1, tzinfo=timezone.utc)
        target["source"].health_status = "HEALTHY"
        target["source"].freshness_status = "CURRENT"
        target["version"].readiness_status = "READY"
        target["version"].active_from = original_active_from
        target["document"].active_document_version_id = target["version"].document_version_id
        source_item = KnowledgeSourceItem(
            tenant_id=target["tenant"].tenant_id,
            source_id=target["source"].source_id,
            source_item_id="drive-file-1",
            document_id=target["document"].document_id,
            source_path="/customer.pdf",
            source_version="source-version-1",
            source_modified_at=original_active_from,
            mime_type="application/pdf",
            last_seen_at=original_active_from,
            status="ACTIVE",
        )
        source_state = KnowledgeSourceSyncState(
            tenant_id=target["tenant"].tenant_id,
            source_id=target["source"].source_id,
            scope_kind="GOOGLE_DRIVE_FOLDER",
            scope_ref="folder-1",
            change_cursor="cursor-1",
            sync_generation=1,
            status="HEALTHY",
            last_successful_sync_at=original_active_from,
        )
        previous = KnowledgeRuntimeMapping(
            tenant_id=target["tenant"].tenant_id,
            knowledge_base_id=target["knowledge_base"].knowledge_base_id,
            document_id=target["document"].document_id,
            document_version_id=target["version"].document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-0",
            runtime_dataset_id="dataset-0",
            runtime_document_id="runtime-document-0",
            status="READY",
            last_validated_at=original_active_from,
        )
        session.add_all([source_item, source_state, previous])
        session.flush()
        normalizer = RecordingNormalizer()
        for position, chunk in enumerate(normalizer.chunks, start=1):
            session.add(
                CitationEvidenceMapping(
                    runtime_mapping_id=previous.mapping_id,
                    runtime_segment_id=f"previous-segment-{position}",
                    locator_json=chunk.locator.model_dump(mode="json"),
                    content_hash=chunk.content_hash,
                )
            )
        session.commit()
        material = tmp_path / "drive-original.pdf"
        material.write_bytes(ORIGINAL)

        result = RuntimeIngestionService.process_external_material(
            session,
            request=make_request(target),
            original_path=material,
            media_type="application/pdf",
            expected_size=len(ORIGINAL),
            expected_sha256=hashlib.sha256(ORIGINAL).hexdigest(),
            normalizer=normalizer,
            runtime_adapter=RecordingRuntimeAdapter(),
            activation_poll_interval_seconds=0,
            reconcile_guard=ExternalSourceRuntimeReconcileGuard(
                tenant_id=target["tenant"].tenant_id,
                knowledge_base_id=target["knowledge_base"].knowledge_base_id,
                source_id=target["source"].source_id,
                source_type="GOOGLE_DRIVE",
                source_credential_ref=target["source_credential_ref"],
                source_credential_metadata_fingerprint=(
                    credential_metadata_fingerprint(
                        session, target["source_credential_ref"]
                    )
                ),
                source_item_mapping_id=source_item.source_item_mapping_id,
                source_sync_state_id=source_state.source_sync_state_id,
                source_scope_kind="GOOGLE_DRIVE_FOLDER",
                source_scope_ref="folder-1",
                source_sync_generation=1,
                source_change_cursor_sha256=hashlib.sha256(
                    b"cursor-1"
                ).hexdigest(),
                source_path="/customer.pdf",
                source_modified_at=original_active_from,
                media_type="application/pdf",
                acl_fingerprint=hashlib.sha256(
                    json.dumps(
                        [
                            {
                                "acl_entry_id": str(target["acl"].acl_entry_id),
                                "subject_type": "MEMBERSHIP",
                                "membership_id": str(
                                    target["membership"].membership_id
                                ),
                                "department_id": None,
                                "role_id": None,
                            }
                        ],
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=True,
                    ).encode("ascii")
                ).hexdigest(),
                previous_runtime_mapping_id=previous.mapping_id,
                citation_fingerprint=hashlib.sha256(
                    json.dumps(
                        [
                            {
                                "runtime_segment_id": f"previous-segment-{position}",
                                "locator_json": chunk.locator.model_dump(mode="json"),
                                "content_hash": chunk.content_hash,
                            }
                            for position, chunk in enumerate(
                                normalizer.chunks, start=1
                            )
                        ],
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=True,
                    ).encode("ascii")
                ).hexdigest(),
                evidence_fingerprint=hashlib.sha256(
                    json.dumps(
                        sorted(
                            (
                                {
                                    "locator_json": chunk.locator.model_dump(
                                        mode="json"
                                    ),
                                    "content_hash": chunk.content_hash,
                                }
                                for chunk in normalizer.chunks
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
                ).hexdigest(),
                document_id=target["document"].document_id,
                document_version_id=target["version"].document_version_id,
                source_version="source-version-1",
                content_hash=hashlib.sha256(ORIGINAL).hexdigest(),
                runtime_binding_id=target["binding"].binding_id,
                runtime_credential_ref=target["credential_ref"],
                runtime_credential_metadata_fingerprint=(
                    credential_metadata_fingerprint(session, target["credential_ref"])
                ),
                runtime_type="DIFY",
                runtime_generation_id="generation-1",
                runtime_dataset_id="dataset-1",
            ),
        )

        session.expire_all()
        document = session.get(Document, target["document"].document_id)
        version = session.get(DocumentVersion, target["version"].document_version_id)
        assert session.get(KnowledgeRuntimeMapping, previous.mapping_id).status == "RETIRED"
        assert session.get(KnowledgeRuntimeMapping, result.runtime_mapping_id).status == "READY"
        assert document.active_document_version_id == version.document_version_id
        assert version.active_from == original_active_from


def test_external_material_integrity_failure_never_normalizes_or_activates(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = make_external_target(session)
        material = tmp_path / "drive-original.pdf"
        material.write_bytes(b"tampered")
        normalizer = RecordingNormalizer()

        with pytest.raises(RuntimeIngestionFailed) as error:
            RuntimeIngestionService.process_external_material(
                session,
                request=make_request(target),
                original_path=material,
                media_type="application/pdf",
                expected_size=len(ORIGINAL),
                expected_sha256=hashlib.sha256(ORIGINAL).hexdigest(),
                normalizer=normalizer,
                runtime_adapter=RecordingRuntimeAdapter(),
                activation_poll_interval_seconds=0,
            )

        session.expire_all()
        mapping = session.get(KnowledgeRuntimeMapping, error.value.runtime_mapping_id)
        document = session.get(Document, target["document"].document_id)
        assert error.value.code == "ORIGINAL:INTEGRITY"
        assert mapping.status == "FAILED"
        assert document.active_document_version_id is None
        assert normalizer.calls == []


def test_external_material_cross_tenant_target_fails_closed(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = make_external_target(session)
        material = tmp_path / "drive-original.pdf"
        material.write_bytes(ORIGINAL)
        adapter = RecordingRuntimeAdapter()

        with pytest.raises(RuntimeIngestionRejected) as error:
            RuntimeIngestionService.process_external_material(
                session,
                request=make_request(
                    target,
                    tenant_id=target["other_tenant"].tenant_id,
                ),
                original_path=material,
                media_type="application/pdf",
                expected_size=len(ORIGINAL),
                expected_sha256=hashlib.sha256(ORIGINAL).hexdigest(),
                normalizer=RecordingNormalizer(),
                runtime_adapter=adapter,
                activation_poll_interval_seconds=0,
            )

        assert error.value.code is RuntimeIngestionRejectCode.TARGET_NOT_FOUND
        assert adapter.ingest_calls == []


def test_success_promotes_only_after_exact_acl_scoped_retrieval_and_citation_probe(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        normalizer = RecordingNormalizer()
        adapter = RecordingRuntimeAdapter()

        result = RuntimeIngestionService.process(
            session,
            request=make_request(target),
            file_store=MemoryOriginalStore(),
            normalizer=normalizer,
            runtime_adapter=adapter,
            scratch_directory=tmp_path,
        )

        session.expire_all()
        mapping = session.get(KnowledgeRuntimeMapping, result.runtime_mapping_id)
        citations = session.scalars(
            select(CitationEvidenceMapping)
            .where(CitationEvidenceMapping.runtime_mapping_id == mapping.mapping_id)
            .order_by(CitationEvidenceMapping.runtime_segment_id)
        ).all()
        version = session.get(DocumentVersion, target["version"].document_version_id)
        document = session.get(Document, target["document"].document_id)

        assert result.product_status == "READY"
        assert result.runtime_mapping_status == "READY"
        assert result.segment_count == 2
        assert mapping.status == "READY"
        assert mapping.runtime_document_id == "runtime-document-1"
        assert mapping.last_validated_at is not None
        assert mapping.last_error is None
        assert version.readiness_status == "READY"
        assert version.active_from is not None
        assert version.document_id == target["document"].document_id
        assert document.active_document_version_id == version.document_version_id
        assert adapter.ingest_calls[0].runtime_mapping_id == mapping.mapping_id
        assert adapter.ingest_calls[0].runtime_dataset_id == "dataset-1"
        assert len(adapter.retrieve_calls) == 1
        assert adapter.retrieve_calls[0].runtime_dataset_id == "dataset-1"
        assert adapter.retrieve_calls[0].allowed_runtime_mapping_ids == (
            mapping.mapping_id,
        )
        assert adapter.retrieve_calls[0].query == "第一段證據"
        assert [citation.runtime_segment_id for citation in citations] == [
            "segment-1",
            "segment-2",
        ]
        assert citations[0].locator_json == {"kind": "pptx", "slide": 1}
        assert citations[0].content_hash == normalizer.chunks[0].content_hash
        assert count_rows(session, Event) == 3
        assert list(tmp_path.iterdir()) == []


def test_cross_tenant_target_is_rejected_before_external_calls(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        normalizer = RecordingNormalizer()
        adapter = RecordingRuntimeAdapter()

        with pytest.raises(RuntimeIngestionRejected) as exc_info:
            RuntimeIngestionService.process(
                session,
                request=make_request(target, tenant_id=target["other_tenant"].tenant_id),
                file_store=MemoryOriginalStore(),
                normalizer=normalizer,
                runtime_adapter=adapter,
                scratch_directory=tmp_path,
            )

        assert exc_info.value.code is RuntimeIngestionRejectCode.TARGET_NOT_FOUND
        assert normalizer.calls == []
        assert adapter.ingest_calls == []
        assert count_rows(session, KnowledgeRuntimeMapping) == 0


def test_tw_insufficient_evidence_blocks_ingest_before_external_calls(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        target["deployment"].compliance_profile = "TW_GOV_ELIGIBLE"
        target["deployment"].compliance_policy_version = "TW_MOEA_IDA_2026_V1"
        session.commit()
        normalizer = RecordingNormalizer()
        adapter = RecordingRuntimeAdapter()

        with pytest.raises(RuntimeIngestionFailed) as exc_info:
            RuntimeIngestionService.process(
                session,
                request=make_request(target),
                file_store=MemoryOriginalStore(),
                normalizer=normalizer,
                runtime_adapter=adapter,
                scratch_directory=tmp_path,
            )

        assert exc_info.value.code == "MODEL_COMPLIANCE:BLOCKED"
        assert normalizer.calls == []
        assert adapter.ingest_calls == []


def test_original_integrity_failure_is_persisted_before_normalization(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        normalizer = RecordingNormalizer()

        with pytest.raises(RuntimeIngestionFailed) as exc_info:
            RuntimeIngestionService.process(
                session,
                request=make_request(target),
                file_store=MemoryOriginalStore(b"X" * len(ORIGINAL)),
                normalizer=normalizer,
                runtime_adapter=RecordingRuntimeAdapter(),
                scratch_directory=tmp_path,
            )

        mapping = session.get(KnowledgeRuntimeMapping, exc_info.value.runtime_mapping_id)
        assert exc_info.value.code == "ORIGINAL:INTEGRITY"
        assert mapping.status == "FAILED"
        assert mapping.last_error == "ORIGINAL:INTEGRITY"
        assert normalizer.calls == []
        assert list(tmp_path.iterdir()) == []


def test_normalizer_failure_marks_attempt_and_product_failed(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        normalizer = RecordingNormalizer(
            error=EvidenceNormalizationError(NormalizationErrorCode.CONVERSION_FAILED)
        )
        adapter = RecordingRuntimeAdapter()

        with pytest.raises(RuntimeIngestionFailed) as exc_info:
            RuntimeIngestionService.process(
                session,
                request=make_request(target),
                file_store=MemoryOriginalStore(),
                normalizer=normalizer,
                runtime_adapter=adapter,
                scratch_directory=tmp_path,
            )

        session.expire_all()
        mapping = session.get(KnowledgeRuntimeMapping, exc_info.value.runtime_mapping_id)
        version = session.get(DocumentVersion, target["version"].document_version_id)
        assert exc_info.value.code == "NORMALIZER:CONVERSION_FAILED"
        assert mapping.status == "FAILED"
        assert mapping.last_error == "NORMALIZER:CONVERSION_FAILED"
        assert version.readiness_status == "FAILED"
        assert adapter.ingest_calls == []


def test_runtime_failure_keeps_active_last_known_good_ready(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session, active_ready=True)
        adapter = RecordingRuntimeAdapter(
            error=RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE)
        )

        with pytest.raises(RuntimeIngestionFailed) as exc_info:
            RuntimeIngestionService.process(
                session,
                request=make_request(target),
                file_store=MemoryOriginalStore(),
                normalizer=RecordingNormalizer(),
                runtime_adapter=adapter,
                scratch_directory=tmp_path,
            )

        session.expire_all()
        mapping = session.get(KnowledgeRuntimeMapping, exc_info.value.runtime_mapping_id)
        version = session.get(DocumentVersion, target["version"].document_version_id)
        document = session.get(Document, target["document"].document_id)
        assert exc_info.value.code == "RUNTIME:AMBIGUOUS_WRITE"
        assert mapping.status == "FAILED"
        assert version.readiness_status == "READY"
        assert document.active_document_version_id == version.document_version_id


def test_invalid_runtime_result_is_retired_and_failed(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        adapter = RecordingRuntimeAdapter(invalid_result=True)

        with pytest.raises(RuntimeIngestionFailed) as exc_info:
            RuntimeIngestionService.process(
                session,
                request=make_request(target),
                file_store=MemoryOriginalStore(),
                normalizer=RecordingNormalizer(),
                runtime_adapter=adapter,
                scratch_directory=tmp_path,
            )

        mapping = session.get(KnowledgeRuntimeMapping, exc_info.value.runtime_mapping_id)
        assert exc_info.value.code == "RUNTIME_RESULT:INVALID"
        assert mapping.status == "FAILED"
        assert adapter.retire_calls == [("dataset-1", "runtime-document-1")]
        assert count_rows(session, CitationEvidenceMapping) == 0


def test_mapping_persistence_failure_retires_remote_document(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        adapter = RecordingRuntimeAdapter()

        def fail_persistence(*args: object, **kwargs: object) -> None:
            raise _StageFailure("PERSISTENCE:FAILED")

        monkeypatch.setattr(
            RuntimeIngestionService,
            "_persist_success",
            staticmethod(fail_persistence),
        )

        with pytest.raises(RuntimeIngestionFailed) as exc_info:
            RuntimeIngestionService.process(
                session,
                request=make_request(target),
                file_store=MemoryOriginalStore(),
                normalizer=RecordingNormalizer(),
                runtime_adapter=adapter,
                scratch_directory=tmp_path,
            )

        mapping = session.get(KnowledgeRuntimeMapping, exc_info.value.runtime_mapping_id)
        assert exc_info.value.code == "PERSISTENCE:FAILED"
        assert mapping.status == "FAILED"
        assert mapping.runtime_document_id == "runtime-document-1"
        assert adapter.retire_calls == [("dataset-1", "runtime-document-1")]


def test_duplicate_building_attempt_is_rejected_without_remote_write(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        request = make_request(target)
        session.add(
            KnowledgeRuntimeMapping(
                mapping_id=uuid4(),
                tenant_id=request.tenant_id,
                knowledge_base_id=target["knowledge_base"].knowledge_base_id,
                document_id=target["document"].document_id,
                document_version_id=request.document_version_id,
                runtime_type=request.runtime_type,
                runtime_generation_id=request.runtime_generation_id,
                runtime_dataset_id=request.runtime_dataset_id,
                status="BUILDING",
            )
        )
        session.commit()
        adapter = RecordingRuntimeAdapter()

        with pytest.raises(RuntimeIngestionRejected) as exc_info:
            RuntimeIngestionService.process(
                session,
                request=request,
                file_store=MemoryOriginalStore(),
                normalizer=RecordingNormalizer(),
                runtime_adapter=adapter,
                scratch_directory=tmp_path,
            )

        assert exc_info.value.code is RuntimeIngestionRejectCode.ALREADY_BUILDING
        assert adapter.ingest_calls == []
        assert count_rows(session, KnowledgeRuntimeMapping) == 1


def test_worker_recovery_fences_stalled_building_attempt_before_replacement(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        request = make_request(target)
        stalled = RuntimeIngestionService._claim(session, request)

        result = RuntimeIngestionService.process(
            session,
            request=request,
            file_store=MemoryOriginalStore(),
            normalizer=RecordingNormalizer(),
            runtime_adapter=RecordingRuntimeAdapter(),
            scratch_directory=tmp_path,
            recover_stalled_attempt=True,
        )

        session.expire_all()
        stalled_mapping = session.get(KnowledgeRuntimeMapping, stalled.mapping_id)
        replacement = session.get(KnowledgeRuntimeMapping, result.runtime_mapping_id)
        version = session.get(DocumentVersion, request.document_version_id)
        assert stalled_mapping.status == "FAILED"
        assert stalled_mapping.last_error == "WORKER:RECOVERED_STALLED_ATTEMPT"
        assert replacement.status == "READY"
        assert replacement.runtime_document_id == "runtime-document-1"
        assert version.readiness_status == "READY"
        assert result.runtime_mapping_id != stalled.mapping_id


def test_worker_retry_after_committed_ingest_is_idempotent(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        request = make_request(target)
        first = RuntimeIngestionService.process(
            session,
            request=request,
            file_store=MemoryOriginalStore(),
            normalizer=RecordingNormalizer(),
            runtime_adapter=RecordingRuntimeAdapter(),
            scratch_directory=tmp_path,
        )
        retry_normalizer = RecordingNormalizer()
        retry_adapter = RecordingRuntimeAdapter()

        recovered = RuntimeIngestionService.process(
            session,
            request=request,
            file_store=MemoryOriginalStore(),
            normalizer=retry_normalizer,
            runtime_adapter=retry_adapter,
            scratch_directory=tmp_path,
            recover_stalled_attempt=True,
        )

        assert recovered == first
        assert retry_normalizer.calls == []
        assert retry_adapter.ingest_calls == []
        assert count_rows(session, KnowledgeRuntimeMapping) == 1


def test_fenced_old_worker_cannot_persist_after_replacement_wins(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        request = make_request(target)
        stalled = RuntimeIngestionService._claim(session, request)
        normalizer = RecordingNormalizer()

        RuntimeIngestionService.process(
            session,
            request=request,
            file_store=MemoryOriginalStore(),
            normalizer=normalizer,
            runtime_adapter=RecordingRuntimeAdapter(),
            scratch_directory=tmp_path,
            recover_stalled_attempt=True,
        )

        stale_result = RuntimeIngestResult(
            runtime_document_id="stale-runtime-document",
            segments=tuple(
                RuntimeSegmentRef(
                    runtime_segment_id=f"stale-segment-{position}",
                    position=position,
                    content_hash=chunk.content_hash,
                )
                for position, chunk in enumerate(normalizer.chunks, start=1)
            ),
        )
        with pytest.raises(_StageFailure) as exc_info:
            RuntimeIngestionService._persist_success(
                session,
                request=request,
                target=stalled,
                chunks=normalizer.chunks,
                ingest_result=stale_result,
            )

        assert exc_info.value.code == "PERSISTENCE:FAILED"
        session.expire_all()
        stalled_mapping = session.get(KnowledgeRuntimeMapping, stalled.mapping_id)
        assert stalled_mapping.status == "FAILED"
        assert stalled_mapping.runtime_document_id is None
        assert session.scalar(
            select(func.count())
            .select_from(CitationEvidenceMapping)
            .where(CitationEvidenceMapping.runtime_mapping_id == stalled.mapping_id)
        ) == 0


def test_worker_recovery_preserves_last_known_good_product_ready(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session, active_ready=True)
        request = make_request(target)
        stalled = RuntimeIngestionService._claim(session, request)

        RuntimeIngestionService.process(
            session,
            request=request,
            file_store=MemoryOriginalStore(),
            normalizer=RecordingNormalizer(),
            runtime_adapter=RecordingRuntimeAdapter(),
            scratch_directory=tmp_path,
            recover_stalled_attempt=True,
        )

        session.expire_all()
        version = session.get(DocumentVersion, request.document_version_id)
        document = session.get(Document, target["document"].document_id)
        stalled_mapping = session.get(KnowledgeRuntimeMapping, stalled.mapping_id)
        assert stalled_mapping.status == "FAILED"
        assert version.readiness_status == "READY"
        assert document.active_document_version_id == version.document_version_id


def test_empty_probe_fails_candidate_and_preserves_old_active_version(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        target["version"].version_number = 2
        old_version = DocumentVersion(
            document_id=target["document"].document_id,
            version_number=1,
            content_hash="f" * 64,
            readiness_status="READY",
            active_from=datetime.now(timezone.utc),
        )
        session.add(old_version)
        session.flush()
        target["document"].active_document_version_id = old_version.document_version_id
        old_mapping = KnowledgeRuntimeMapping(
            tenant_id=target["tenant"].tenant_id,
            knowledge_base_id=target["knowledge_base"].knowledge_base_id,
            document_id=target["document"].document_id,
            document_version_id=old_version.document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-1",
            runtime_dataset_id="dataset-1",
            runtime_document_id="old-runtime-document",
            status="READY",
            last_validated_at=datetime.now(timezone.utc),
        )
        session.add(old_mapping)
        session.commit()
        adapter = RecordingRuntimeAdapter(retrieval_responses=[(), ()])

        with pytest.raises(RuntimeIngestionFailed) as exc_info:
            RuntimeIngestionService.process(
                session,
                request=make_request(target),
                file_store=MemoryOriginalStore(),
                normalizer=RecordingNormalizer(),
                runtime_adapter=adapter,
                scratch_directory=tmp_path,
                activation_probe_attempts=2,
                activation_poll_interval_seconds=0,
            )

        session.expire_all()
        candidate = session.get(
            KnowledgeRuntimeMapping,
            exc_info.value.runtime_mapping_id,
        )
        assert exc_info.value.code == "RUNTIME_VALIDATION:EMPTY"
        assert candidate.status == "FAILED"
        assert session.get(DocumentVersion, target["version"].document_version_id).readiness_status == "FAILED"
        assert session.get(Document, target["document"].document_id).active_document_version_id == old_version.document_version_id
        assert session.get(KnowledgeRuntimeMapping, old_mapping.mapping_id).status == "READY"
        assert adapter.retire_calls == [("dataset-1", "runtime-document-1")]


@pytest.mark.parametrize(
    ("candidate_field", "candidate_value"),
    [
        ("runtime_mapping_id", uuid4()),
        ("runtime_document_id", "wrong-document"),
        ("runtime_segment_id", "unknown-segment"),
        ("text", "內容已漂移"),
    ],
)
def test_probe_candidate_integrity_mismatch_fails_closed(
    tmp_path: Path,
    candidate_field: str,
    candidate_value: object,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        adapter = RecordingRuntimeAdapter(
            candidate_overrides={candidate_field: candidate_value}
        )

        with pytest.raises(RuntimeIngestionFailed) as exc_info:
            RuntimeIngestionService.process(
                session,
                request=make_request(target),
                file_store=MemoryOriginalStore(),
                normalizer=RecordingNormalizer(),
                runtime_adapter=adapter,
                scratch_directory=tmp_path,
                activation_probe_attempts=1,
                activation_poll_interval_seconds=0,
            )

        mapping = session.get(KnowledgeRuntimeMapping, exc_info.value.runtime_mapping_id)
        assert exc_info.value.code == "RUNTIME_VALIDATION:INTEGRITY"
        assert mapping.status == "FAILED"
        assert mapping.last_validated_at is None


def test_post_ingest_recovery_revalidates_original_and_promotes_without_reingest(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        request = make_request(target)
        claimed = RuntimeIngestionService._claim(session, request)
        normalizer = RecordingNormalizer()
        ingest_result = RecordingRuntimeAdapter().ingest(
            type(
                "Request",
                (),
                {
                    "chunks": normalizer.chunks,
                    "runtime_mapping_id": claimed.mapping_id,
                },
            )()
        )
        RuntimeIngestionService._persist_success(
            session,
            request=request,
            target=claimed,
            chunks=normalizer.chunks,
            ingest_result=ingest_result,
        )
        retry_normalizer = RecordingNormalizer()
        retry_adapter = RecordingRuntimeAdapter()

        recovered = RuntimeIngestionService.process(
            session,
            request=request,
            file_store=MemoryOriginalStore(),
            normalizer=retry_normalizer,
            runtime_adapter=retry_adapter,
            scratch_directory=tmp_path,
            recover_stalled_attempt=True,
        )

        session.expire_all()
        mapping = session.get(KnowledgeRuntimeMapping, claimed.mapping_id)
        assert recovered.runtime_mapping_id == claimed.mapping_id
        assert recovered.product_status == "READY"
        assert mapping.status == "READY"
        assert len(retry_normalizer.calls) == 1
        assert retry_adapter.ingest_calls == []
        assert len(retry_adapter.retrieve_calls) == 1


def test_transient_probe_failures_retry_inside_bound_then_promote(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        adapter = RecordingRuntimeAdapter(
            retrieval_responses=[
                RuntimeAdapterError(RuntimeAdapterErrorCode.UNAVAILABLE),
                (),
            ]
        )

        result = RuntimeIngestionService.process(
            session,
            request=make_request(target),
            file_store=MemoryOriginalStore(),
            normalizer=RecordingNormalizer(),
            runtime_adapter=adapter,
            scratch_directory=tmp_path,
            activation_probe_attempts=3,
            activation_poll_interval_seconds=0,
        )

        assert result.product_status == "READY"
        assert len(adapter.retrieve_calls) == 3


def test_external_probe_does_not_hold_product_database_transaction(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        adapter = RecordingRuntimeAdapter()
        original_retrieve = adapter.retrieve

        def assert_no_transaction(request: object):
            assert session.in_transaction() is False
            return original_retrieve(request)

        adapter.retrieve = assert_no_transaction

        result = RuntimeIngestionService.process(
            session,
            request=make_request(target),
            file_store=MemoryOriginalStore(),
            normalizer=RecordingNormalizer(),
            runtime_adapter=adapter,
            scratch_directory=tmp_path,
        )

        assert result.product_status == "READY"


def test_acl_revoked_after_probe_is_rechecked_before_atomic_promotion(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        adapter = RecordingRuntimeAdapter()
        original_retrieve = adapter.retrieve

        def revoke_then_return(request: object):
            with Session(ENGINE, autoflush=False, expire_on_commit=False) as other:
                acl = other.get(KnowledgeAclEntry, target["acl"].acl_entry_id)
                acl.status = "REVOKED"
                acl.revoked_at = datetime.now(timezone.utc)
                other.commit()
            return original_retrieve(request)

        adapter.retrieve = revoke_then_return

        with pytest.raises(RuntimeIngestionFailed) as exc_info:
            RuntimeIngestionService.process(
                session,
                request=make_request(target),
                file_store=MemoryOriginalStore(),
                normalizer=RecordingNormalizer(),
                runtime_adapter=adapter,
                scratch_directory=tmp_path,
            )

        session.expire_all()
        mapping = session.get(KnowledgeRuntimeMapping, exc_info.value.runtime_mapping_id)
        document = session.get(Document, target["document"].document_id)
        assert exc_info.value.code == "PERMISSION_SCOPE:DENIED"
        assert mapping.status == "FAILED"
        assert document.active_document_version_id is None
        assert adapter.retire_calls == [("dataset-1", "runtime-document-1")]


@pytest.mark.parametrize(
    "drift",
    [
        None,
        "evidence",
        "content_hash",
        "storage_key",
        "acl",
        "kb_acl",
        "old_citation",
        "citation_created_at",
        "binding",
        "missing_active_from",
        "wrong_prior_binding",
    ],
)
def test_upload_ready_replay_preserves_product_and_is_idempotent(
    tmp_path: Path, drift: str | None
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        normalizer = RecordingNormalizer()
        first = RuntimeIngestionService.process(
            session,
            request=make_request(target),
            file_store=MemoryOriginalStore(),
            normalizer=normalizer,
            runtime_adapter=RecordingRuntimeAdapter(),
            scratch_directory=tmp_path,
        )
        session.refresh(target["version"])
        active_from = target["version"].active_from

        def product_snapshot():
            session.expire_all()
            old_citations = tuple(session.scalars(
                select(CitationEvidenceMapping).where(
                    CitationEvidenceMapping.runtime_mapping_id == first.runtime_mapping_id
                )
            ))
            rows = (
                target["document"], target["version"], target["uploaded"],
                target["acl"], *old_citations,
            )
            return sorted(
                json.dumps(
                    {column.name: getattr(row, column.name) for column in row.__table__.columns},
                    sort_keys=True, default=str,
                )
                for row in rows
            )

        before_product = product_snapshot()
        target["binding"].status = "RETIRED"
        session.flush()
        session.add(
            KnowledgeRuntimeBinding(
                tenant_id=target["tenant"].tenant_id,
                knowledge_base_id=target["knowledge_base"].knowledge_base_id,
                runtime_type="DIFY",
                runtime_generation_id="generation-2",
                runtime_dataset_id="dataset-2",
                credential_ref=target["credential_ref"],
                status="ACTIVE",
                last_validated_at=datetime.now(timezone.utc),
            )
        )
        session.commit()
        request = make_request(
            target, runtime_generation_id="generation-2", runtime_dataset_id="dataset-2"
        )
        adapter = RecordingRuntimeAdapter()
        if drift == "missing_active_from":
            target["version"].active_from = None
            session.commit()
        elif drift == "wrong_prior_binding":
            target["binding"].runtime_dataset_id = "wrong-prior-dataset"
            session.commit()
        elif drift == "evidence":
            normalizer.chunks = (
                make_evidence_chunk("變更的證據", PptxLocator(slide=1)),
            )
        elif drift is not None:
            original_retrieve = adapter.retrieve

            def mutate_then_return(probe):
                with Session(ENGINE) as other:
                    if drift == "content_hash":
                        other.get(
                            DocumentVersion, target["version"].document_version_id
                        ).content_hash = "0" * 64
                    elif drift == "storage_key":
                        row = other.scalar(
                            select(UploadedFile).where(
                                UploadedFile.document_version_id
                                == target["version"].document_version_id
                            )
                        )
                        row.storage_key = "changed/original"
                    elif drift == "acl":
                        acl = other.get(KnowledgeAclEntry, target["acl"].acl_entry_id)
                        acl.status = "REVOKED"
                        acl.revoked_at = datetime.now(timezone.utc)
                    elif drift == "kb_acl":
                        other.add(
                            KnowledgeAclEntry(
                                tenant_id=target["tenant"].tenant_id,
                                knowledge_base_id=target[
                                    "knowledge_base"
                                ].knowledge_base_id,
                                document_id=None,
                                subject_type="MEMBERSHIP",
                                membership_id=target["membership"].membership_id,
                                created_by_membership_id=target[
                                    "membership"
                                ].membership_id,
                            )
                        )
                    elif drift in {"old_citation", "citation_created_at"}:
                        row = other.scalar(
                            select(CitationEvidenceMapping).where(
                                CitationEvidenceMapping.runtime_mapping_id
                                == first.runtime_mapping_id
                            )
                        )
                        if drift == "old_citation":
                            row.content_hash = "0" * 64
                        else:
                            row.created_at += timedelta(seconds=1)
                    elif drift == "binding":
                        row = other.scalar(
                            select(KnowledgeRuntimeBinding).where(
                                KnowledgeRuntimeBinding.runtime_generation_id
                                == "generation-2"
                            )
                        )
                        row.status = "RETIRED"
                    other.commit()
                return original_retrieve(probe)

            adapter.retrieve = mutate_then_return
        kwargs = dict(
            request=request,
            file_store=MemoryOriginalStore(),
            normalizer=normalizer,
            runtime_adapter=adapter,
            scratch_directory=tmp_path,
            replay_active_ready=True,
            recover_stalled_attempt=True,
        )
        if drift in {"missing_active_from", "wrong_prior_binding"}:
            with pytest.raises(RuntimeIngestionRejected):
                RuntimeIngestionService.process(session, **kwargs)
            assert adapter.ingest_calls == []
            return
        if drift is not None:
            with pytest.raises(RuntimeIngestionFailed) as error:
                RuntimeIngestionService.process(session, **kwargs)
            assert error.value.code == (
                "EVIDENCE:DRIFT" if drift == "evidence" else "ACTIVATION:STALE"
            )
            session.expire_all()
            assert target["version"].readiness_status == "READY"
            assert target["version"].active_from == active_from
            assert (
                session.get(KnowledgeRuntimeMapping, first.runtime_mapping_id).status
                == "READY"
            )
            if drift == "evidence":
                assert adapter.ingest_calls == []
            return
        result = RuntimeIngestionService.process(session, **kwargs)
        session.expire_all()
        assert target["version"].active_from == active_from
        assert (
            session.get(KnowledgeRuntimeMapping, first.runtime_mapping_id).status
            == "RETIRED"
        )
        assert RuntimeIngestionService.process(session, **kwargs) == result
        assert len(adapter.ingest_calls) == 1
        assert product_snapshot() == before_product


def test_generation_rebuild_retires_same_version_mapping_before_promotion(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session, active_ready=True)
        previous = KnowledgeRuntimeMapping(
            tenant_id=target["tenant"].tenant_id,
            knowledge_base_id=target["knowledge_base"].knowledge_base_id,
            document_id=target["document"].document_id,
            document_version_id=target["version"].document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-0",
            runtime_dataset_id="old-dataset",
            runtime_document_id="old-runtime-document",
            status="READY",
            last_validated_at=datetime.now(timezone.utc),
        )
        session.add(previous)
        session.commit()

        result = RuntimeIngestionService.process(
            session,
            request=make_request(target),
            file_store=MemoryOriginalStore(),
            normalizer=RecordingNormalizer(),
            runtime_adapter=RecordingRuntimeAdapter(),
            scratch_directory=tmp_path,
        )

        session.expire_all()
        assert session.get(KnowledgeRuntimeMapping, previous.mapping_id).status == "RETIRED"
        assert session.get(KnowledgeRuntimeMapping, result.runtime_mapping_id).status == "READY"
        assert session.get(Document, target["document"].document_id).active_document_version_id == target["version"].document_version_id


@pytest.mark.parametrize(
    ("attempts", "interval"),
    [(0, 0), (True, 0), (1.5, 0), (1, -1), (1, float("inf"))],
)
def test_invalid_activation_retry_policy_is_rejected_before_runtime_work(
    tmp_path: Path,
    attempts: object,
    interval: object,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed_target(session)
        adapter = RecordingRuntimeAdapter()

        with pytest.raises(ValueError, match="activation probe retry policy"):
            RuntimeIngestionService.process(
                session,
                request=make_request(target),
                file_store=MemoryOriginalStore(),
                normalizer=RecordingNormalizer(),
                runtime_adapter=adapter,
                scratch_directory=tmp_path,
                activation_probe_attempts=attempts,
                activation_poll_interval_seconds=interval,
            )

        assert adapter.ingest_calls == []
        assert adapter.retrieve_calls == []
        assert count_rows(session, KnowledgeRuntimeMapping) == 0
