from __future__ import annotations

import os
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.background_jobs import RuntimeIngestionJobPayload
from app.models import (
    Document,
    DocumentVersion,
    Event,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    Tenant,
    secret_records,
)
from app.runtime_ingestion_worker import (
    BoundRuntimeIngestionJobProcessor,
    RuntimeIngestionPreparationFailed,
    resolve_current_binding,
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
        connection.execute(
            text(
                "TRUNCATE TABLE events, secret_records, citation_evidence_mappings, "
                "knowledge_runtime_mappings, uploaded_files, document_versions, "
                "documents, knowledge_runtime_bindings, knowledge_sources, "
                "knowledge_bases, identity_links, membership_roles, "
                "tenant_memberships, roles, departments, instances, deployments, "
                "users, tenants CASCADE"
            )
        )
    yield
    with ENGINE.begin() as connection:
        connection.execute(
            text(
                "TRUNCATE TABLE events, secret_records, citation_evidence_mappings, "
                "knowledge_runtime_mappings, uploaded_files, document_versions, "
                "documents, knowledge_runtime_bindings, knowledge_sources, "
                "knowledge_bases, identity_links, membership_roles, "
                "tenant_memberships, roles, departments, instances, deployments, "
                "users, tenants CASCADE"
            )
        )


def seed_binding(session: Session, *, active_ready: bool = False) -> dict[str, object]:
    tenant = Tenant(name="Tenant A", status="ACTIVE")
    other_tenant = Tenant(name="Tenant B", status="ACTIVE")
    session.add_all([tenant, other_tenant])
    session.flush()
    knowledge_base = KnowledgeBase(
        tenant_id=tenant.tenant_id,
        name="Knowledge Base",
        status="ACTIVE",
    )
    session.add(knowledge_base)
    session.flush()
    document = Document(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        title="Document",
        lifecycle_status="ACTIVE",
    )
    session.add(document)
    session.flush()
    version = DocumentVersion(
        document_id=document.document_id,
        version_number=1,
        readiness_status="READY" if active_ready else "PROCESSING",
    )
    session.add(version)
    session.flush()
    if active_ready:
        document.active_document_version_id = version.document_version_id
    credential_ref = uuid4()
    now = datetime.now(timezone.utc)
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
    session.add(binding)
    session.commit()
    return locals()


def test_worker_binding_lookup_is_tenant_scoped_and_returns_current_product_binding() -> None:
    with Session(ENGINE, expire_on_commit=False) as session:
        target = seed_binding(session)
        payload = RuntimeIngestionJobPayload(
            tenant_id=target["tenant"].tenant_id,
            document_version_id=target["version"].document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-1",
            runtime_dataset_id="dataset-1",
        )

        resolved = resolve_current_binding(session, payload)

        assert resolved.binding_id == target["binding"].binding_id
        assert resolved.tenant_id == target["tenant"].tenant_id
        assert resolved.knowledge_base_id == target["knowledge_base"].knowledge_base_id

        cross_tenant = payload.model_copy(
            update={"tenant_id": target["other_tenant"].tenant_id}
        )
        with pytest.raises(RuntimeIngestionPreparationFailed) as exc_info:
            resolve_current_binding(session, cross_tenant)

        assert exc_info.value.code == "RUNTIME_BINDING:UNAVAILABLE"


def test_stale_binding_records_bounded_product_failure_before_any_runtime_call(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, expire_on_commit=False) as session:
        target = seed_binding(session)
        payload = RuntimeIngestionJobPayload(
            tenant_id=target["tenant"].tenant_id,
            document_version_id=target["version"].document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-1",
            runtime_dataset_id="dataset-1",
        )
        current = resolve_current_binding(session, payload)

    processor = BoundRuntimeIngestionJobProcessor(
        session_factory=sessionmaker(
            bind=ENGINE,
            autoflush=False,
            expire_on_commit=False,
        ),
        file_store=SimpleNamespace(),
        normalizer=SimpleNamespace(),
        secret_store=SimpleNamespace(
            read=lambda *args: pytest.fail("stale binding read a credential")
        ),
        dify_base_url="http://api:5001",
        scratch_directory=tmp_path,
        binding_lookup=lambda db, job: replace(
            current,
            runtime_generation_id="generation-2",
        ),
        ingestion_process=lambda *args, **kwargs: pytest.fail(
            "stale binding reached ingestion"
        ),
    )

    for _ in range(2):
        with pytest.raises(RuntimeIngestionPreparationFailed) as exc_info:
            processor.process(payload, recover_stalled_attempt=True)
        assert exc_info.value.code == "RUNTIME_BINDING:STALE"
    with Session(ENGINE) as verification:
        version = verification.get(
            DocumentVersion,
            target["version"].document_version_id,
        )
        mapping = verification.scalar(select(KnowledgeRuntimeMapping))
        event = verification.scalar(
            select(Event).where(
                Event.event_type == "document.runtime_ingestion_failed"
            )
        )
        assert version is not None
        assert version.readiness_status == "FAILED"
        assert mapping is not None
        assert mapping.status == "FAILED"
        assert mapping.last_error == "RUNTIME_BINDING:STALE"
        assert mapping.runtime_document_id is None
        assert event is not None
        assert event.payload["failure_code"] == "RUNTIME_BINDING:STALE"
        assert verification.scalar(
            select(func.count()).select_from(KnowledgeRuntimeMapping)
        ) == 1
        assert verification.scalar(select(func.count()).select_from(Event)) == 1


def test_stale_binding_failure_preserves_active_last_known_good(tmp_path: Path) -> None:
    with Session(ENGINE, expire_on_commit=False) as session:
        target = seed_binding(session, active_ready=True)
        payload = RuntimeIngestionJobPayload(
            tenant_id=target["tenant"].tenant_id,
            document_version_id=target["version"].document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-1",
            runtime_dataset_id="dataset-1",
        )
        current = resolve_current_binding(session, payload)

    processor = BoundRuntimeIngestionJobProcessor(
        session_factory=sessionmaker(bind=ENGINE, autoflush=False, expire_on_commit=False),
        file_store=SimpleNamespace(),
        normalizer=SimpleNamespace(),
        secret_store=SimpleNamespace(),
        dify_base_url="http://api:5001",
        scratch_directory=tmp_path,
        binding_lookup=lambda db, job: replace(
            current,
            runtime_dataset_id="dataset-2",
        ),
    )

    with pytest.raises(RuntimeIngestionPreparationFailed):
        processor.process(payload, recover_stalled_attempt=True)

    with Session(ENGINE) as verification:
        document = verification.get(Document, target["document"].document_id)
        version = verification.get(DocumentVersion, target["version"].document_version_id)
        assert document is not None
        assert version is not None
        assert document.active_document_version_id == version.document_version_id
        assert version.readiness_status == "READY"
