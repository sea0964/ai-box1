from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")

from app.customer_data_export_service import CustomerDataExportService
from app.export_artifact import ArtifactGenerationError
from app.models import (
    Conversation,
    Deployment,
    Document,
    DocumentVersion,
    Event,
    KnowledgeBase,
    KnowledgeSource,
    Message,
    MessageCitation,
    Tenant,
    TenantMembership,
    UploadedFile,
    User,
    secret_records,
)
from app.original_file_store import LocalOriginalFileStore
from app.usage_evidence_service import UsageEvidenceService


SHA = "a" * 40
NOW = datetime(2028, 3, 1, 12, 0, tzinfo=timezone.utc)

FORBIDDEN_EXPORT_KEYS = {
    "ciphertext",
    "data_nonce",
    "wrapped_dek",
    "wrap_nonce",
    "storage_key",
    "provider_subject",
    "access_token",
    "refresh_token",
    "runtime_metadata_json",
    "runtime_document_id",
    "runtime_segment_id",
}
FORBIDDEN_EXPORT_SENTINELS = {
    "CIPHERTEXT-SECRET-MARKER",
    "NONCE-SECRET-MARKER",
    "WRAPPED-DEK-SECRET-MARKER",
    "WRAP-NONCE-SECRET-MARKER",
    "DIFY-RUNTIME-SECRET-MARKER",
}


def _assert_no_forbidden_export_keys(value: object) -> None:
    if isinstance(value, dict):
        assert FORBIDDEN_EXPORT_KEYS.isdisjoint(value)
        for child in value.values():
            _assert_no_forbidden_export_keys(child)
    elif isinstance(value, list):
        for child in value:
            _assert_no_forbidden_export_keys(child)
    elif isinstance(value, str):
        assert value not in FORBIDDEN_EXPORT_SENTINELS


def _assert_export_relationships(
    *,
    rows: dict[str, list[dict[str, object]]],
    manifest: dict[str, object],
    originals: dict[str, bytes],
    tenant_id: str,
    deployment_id: str,
    expected_originals: dict[str, bytes],
) -> None:
    assert manifest["tenant_id"] == tenant_id
    assert manifest["deployment_id"] == deployment_id
    assert manifest["secret_recovery_material_included"] is False
    assert manifest["runtime_state_included"] is False
    assert {"secret_ciphertext", "wrapped_dek", "runtime_derived_state"} <= set(
        manifest["exclusions"]
    )
    assert {
        "identity_links",
        "line_account_link_sessions",
        "runtime_mappings",
        "runtime_segments",
    }.isdisjoint(rows)
    _assert_no_forbidden_export_keys(manifest)
    _assert_no_forbidden_export_keys(rows)

    for category, category_rows in rows.items():
        for row in category_rows:
            if "tenant_id" in row:
                assert row["tenant_id"] == tenant_id, category
            if row.get("deployment_id") is not None:
                assert row["deployment_id"] == deployment_id, category

    membership_user_ids = {row["user_id"] for row in rows["tenant_memberships"]}
    assert {row["user_id"] for row in rows["users"]} <= membership_user_ids
    knowledge_base_ids = {row["knowledge_base_id"] for row in rows["knowledge_bases"]}
    source_ids = {row["source_id"] for row in rows["knowledge_sources"]}
    document_ids = {row["document_id"] for row in rows["documents"]}
    version_ids = {row["document_version_id"] for row in rows["document_versions"]}
    assert {
        row["knowledge_base_id"] for row in rows["knowledge_sources"]
    } <= knowledge_base_ids
    assert {row["knowledge_base_id"] for row in rows["documents"]} <= knowledge_base_ids
    assert {
        row["source_id"] for row in rows["documents"] if row["source_id"]
    } <= source_ids
    assert {row["document_id"] for row in rows["document_versions"]} <= document_ids
    assert {row["document_id"] for row in rows["uploaded_files"]} <= document_ids
    assert {
        row["document_version_id"] for row in rows["uploaded_files"]
    } <= version_ids
    assert set(originals) == set(expected_originals)
    assert originals == expected_originals
    assert all(
        set(row) == {"secret_id", "secret_type", "status", "key_version"}
        for row in rows["secret_metadata"]
    )


def _read_export_archive(archive_bytes: bytes) -> tuple[
    dict[str, list[dict[str, object]]],
    dict[str, object],
    dict[str, bytes],
]:
    rows: dict[str, list[dict[str, object]]] = {}
    originals: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        names = archive.namelist()
        assert len(names) == len(set(names))
        manifest = json.loads(archive.read("manifest.json"))
        for name in names:
            if name.startswith("data/") and name.endswith(".ndjson"):
                category = name.removeprefix("data/").removesuffix(".ndjson")
                payload = archive.read(name)
                rows[category] = [json.loads(line) for line in payload.splitlines()]
            elif name.startswith("originals/"):
                originals[name] = archive.read(name)
    return rows, manifest, originals


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)
FACTORY = sessionmaker(bind=ENGINE, autoflush=False, expire_on_commit=False)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))


def _seed(session: Session, root: Path) -> dict[str, object]:
    tenant = Tenant(name="Export Tenant", status="ACTIVE")
    other_tenant = Tenant(name="OTHER-TENANT-MARKER", status="ACTIVE")
    user = User(primary_display_name="Export User", status="ACTIVE")
    other_user = User(primary_display_name="OTHER-USER-MARKER", status="ACTIVE")
    session.add_all([tenant, other_tenant, user, other_user])
    session.flush()
    deployment = Deployment(
        tenant_id=tenant.tenant_id,
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        environment="TEST",
        lifecycle_status="ACTIVE",
        health_status="HEALTHY",
    )
    other_deployment = Deployment(
        tenant_id=other_tenant.tenant_id,
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        environment="TEST",
        lifecycle_status="ACTIVE",
        health_status="HEALTHY",
    )
    session.add_all([deployment, other_deployment])
    session.flush()
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        membership_status="ACTIVE",
    )
    other_membership = TenantMembership(
        tenant_id=other_tenant.tenant_id,
        user_id=other_user.user_id,
        membership_status="ACTIVE",
    )
    base = KnowledgeBase(tenant_id=tenant.tenant_id, name="Customer KB", status="ACTIVE")
    other_base = KnowledgeBase(
        tenant_id=other_tenant.tenant_id, name="OTHER-KB-MARKER", status="ACTIVE"
    )
    session.add_all([membership, other_membership, base, other_base])
    session.flush()
    source = KnowledgeSource(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        source_type="MANUAL_UPLOAD",
        source_name="Customer source",
        health_status="HEALTHY",
        freshness_status="FRESH",
    )
    other_source = KnowledgeSource(
        tenant_id=other_tenant.tenant_id,
        knowledge_base_id=other_base.knowledge_base_id,
        source_type="MANUAL_UPLOAD",
        source_name="OTHER-SOURCE-MARKER",
        health_status="HEALTHY",
        freshness_status="FRESH",
    )
    session.add_all([source, other_source])
    session.flush()
    document = Document(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        source_id=source.source_id,
        title="Customer document",
        created_by_membership_id=membership.membership_id,
    )
    other_document = Document(
        tenant_id=other_tenant.tenant_id,
        knowledge_base_id=other_base.knowledge_base_id,
        source_id=other_source.source_id,
        title="OTHER-DOCUMENT-MARKER",
        created_by_membership_id=other_membership.membership_id,
    )
    session.add_all([document, other_document])
    session.flush()
    version = DocumentVersion(
        document_id=document.document_id,
        version_number=1,
        content_hash="c" * 64,
        readiness_status="READY",
    )
    other_version = DocumentVersion(
        document_id=other_document.document_id,
        version_number=1,
        content_hash="d" * 64,
        readiness_status="READY",
    )
    session.add_all([version, other_version])
    session.flush()
    document.active_document_version_id = version.document_version_id
    other_document.active_document_version_id = other_version.document_version_id

    original = b"authoritative customer original"
    store = LocalOriginalFileStore(root)
    stored = store.store("tenant/original.bin", __import__("io").BytesIO(original), 1024)
    uploaded = UploadedFile(
        tenant_id=tenant.tenant_id,
        document_id=document.document_id,
        document_version_id=version.document_version_id,
        storage_key="tenant/original.bin",
        original_filename="../../do-not-use-this-name.pdf",
        mime_type="application/pdf",
        size_bytes=stored.size_bytes,
        sha256=stored.sha256,
    )
    session.add(uploaded)
    other_original = b"OTHER-ORIGINAL-MARKER"
    other_stored = store.store("other/original.bin", io.BytesIO(other_original), 1024)
    other_uploaded = UploadedFile(
        tenant_id=other_tenant.tenant_id,
        document_id=other_document.document_id,
        document_version_id=other_version.document_version_id,
        storage_key="other/original.bin",
        original_filename="other-document.pdf",
        mime_type="application/pdf",
        size_bytes=other_stored.size_bytes,
        sha256=other_stored.sha256,
    )
    session.add(other_uploaded)

    conversation = Conversation(
        tenant_id=tenant.tenant_id,
        owner_membership_id=membership.membership_id,
        origin_channel="WEB",
        visibility="OWNER_ONLY",
        status="ACTIVE",
    )
    session.add(conversation)
    session.flush()
    question = Message(
        tenant_id=tenant.tenant_id,
        conversation_id=conversation.conversation_id,
        ordinal=1,
        role="USER",
        membership_id=membership.membership_id,
        channel="WEB",
        content="Customer question",
        answer_status=None,
        trace_id="trace-question",
        runtime_metadata_json={"runtime_document_id": "DIFY-RUNTIME-SECRET-MARKER"},
        created_at=NOW - timedelta(hours=2),
    )
    partial = Message(
        tenant_id=tenant.tenant_id,
        conversation_id=conversation.conversation_id,
        ordinal=2,
        role="ASSISTANT",
        membership_id=None,
        channel="WEB",
        content="Bounded answer",
        answer_status="PARTIAL",
        trace_id="trace-answer",
        runtime_metadata_json={"runtime_segment_id": "DIFY-RUNTIME-SECRET-MARKER"},
        created_at=NOW - timedelta(hours=1),
    )
    no_source = Message(
        tenant_id=tenant.tenant_id,
        conversation_id=conversation.conversation_id,
        ordinal=3,
        role="ASSISTANT",
        membership_id=None,
        channel="WEB",
        content="No source",
        answer_status="NO_SOURCE",
        trace_id="trace-no-source",
        runtime_metadata_json={},
        created_at=NOW - timedelta(minutes=30),
    )
    session.add_all([question, partial, no_source])
    session.flush()
    session.add(
        MessageCitation(
            tenant_id=tenant.tenant_id,
            message_id=partial.message_id,
            message_role="ASSISTANT",
            ordinal=1,
            document_id=document.document_id,
            document_version_id=version.document_version_id,
            source_id=source.source_id,
            locator_json={"page": 1},
            display_snapshot_json={"title": "Customer document"},
            source_snapshot_json={"source": "Customer source"},
            created_at=NOW - timedelta(hours=1),
        )
    )
    session.add_all(
        [
            Event(
                event_type="permission.denied",
                occurred_at=NOW - timedelta(minutes=10),
                tenant_id=tenant.tenant_id,
                deployment_id=deployment.deployment_id,
                source="test",
                payload={
                    "reason_code": "ACL_DENIED",
                    "detail": "OWN-EVENT-AUDIT-MARKER",
                },
            ),
            Event(
                event_type="customer_data_export.generated",
                occurred_at=NOW - timedelta(minutes=9),
                tenant_id=tenant.tenant_id,
                deployment_id=deployment.deployment_id,
                source="test",
                payload={},
            ),
            Event(
                event_type="permission.denied",
                occurred_at=NOW - timedelta(minutes=8),
                tenant_id=other_tenant.tenant_id,
                deployment_id=other_deployment.deployment_id,
                source="test",
                payload={"marker": "OTHER-EVENT-MARKER"},
            ),
        ]
    )
    secret_id = __import__("uuid").uuid4()
    session.execute(
        secret_records.insert().values(
            secret_id=secret_id,
            tenant_id=tenant.tenant_id,
            secret_type="MODEL_API_KEY",
            status="ACTIVE",
            key_version="v1",
            ciphertext=b"CIPHERTEXT-SECRET-MARKER",
            data_nonce=b"NONCE-SECRET-MARKER",
            wrapped_dek=b"WRAPPED-DEK-SECRET-MARKER",
            wrap_nonce=b"WRAP-NONCE-SECRET-MARKER",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    session.commit()
    return {
        "tenant": tenant,
        "deployment": deployment,
        "uploaded": uploaded,
        "original": original,
        "other_document_id": other_document.document_id,
        "other_uploaded_id": other_uploaded.uploaded_file_id,
        "store": store,
    }


def test_real_customer_export_is_tenant_safe_and_secret_runtime_free(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        seeded = _seed(session, tmp_path)
        assert session.get(Document, seeded["other_document_id"]) is not None
        assert session.get(UploadedFile, seeded["other_uploaded_id"]) is not None
    service = CustomerDataExportService(session_factory=FACTORY, file_store=seeded["store"])

    artifact = service.generate(
        tenant_id=seeded["tenant"].tenant_id,
        configured_deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        source_commit_sha=SHA,
        release_version="1.2.3",
        clock=lambda: NOW,
    )
    try:
        archive_bytes = artifact.stream.read()
        assert hashlib.sha256(archive_bytes).hexdigest() == artifact.sha256
        expected_original_path = f"originals/{seeded['uploaded'].uploaded_file_id}.bin"
        rows, manifest, originals = _read_export_archive(archive_bytes)
        _assert_export_relationships(
            rows=rows,
            manifest=manifest,
            originals=originals,
            tenant_id=str(seeded["tenant"].tenant_id),
            deployment_id=str(seeded["deployment"].deployment_id),
            expected_originals={expected_original_path: seeded["original"]},
        )
        assert {row["title"] for row in rows["documents"]} == {"Customer document"}
        assert len(rows["document_versions"]) == 1
        assert len(rows["uploaded_files"]) == 1
        assert b"OTHER-ORIGINAL-MARKER" not in originals.values()
        denied = next(
            row for row in rows["events"] if row["event_type"] == "permission.denied"
        )
        assert denied["payload"] == {
            "detail": "OWN-EVENT-AUDIT-MARKER",
            "reason_code": "ACL_DENIED",
        }

        polluted = deepcopy(rows)
        polluted["events"][0]["tenant_id"] = "00000000-0000-4000-8000-000000000099"
        with pytest.raises(AssertionError):
            _assert_export_relationships(
                rows=polluted,
                manifest=manifest,
                originals=originals,
                tenant_id=str(seeded["tenant"].tenant_id),
                deployment_id=str(seeded["deployment"].deployment_id),
                expected_originals={expected_original_path: seeded["original"]},
            )

        runtime_polluted = deepcopy(rows)
        runtime_polluted["messages"][0]["runtime_metadata_json"] = {
            "runtime_document_id": "DIFY-RUNTIME-SECRET-MARKER"
        }
        with pytest.raises(AssertionError):
            _assert_export_relationships(
                rows=runtime_polluted,
                manifest=manifest,
                originals=originals,
                tenant_id=str(seeded["tenant"].tenant_id),
                deployment_id=str(seeded["deployment"].deployment_id),
                expected_originals={expected_original_path: seeded["original"]},
            )

        secret_polluted = deepcopy(rows)
        secret_polluted["secret_metadata"][0]["ciphertext"] = (
            "CIPHERTEXT-SECRET-MARKER"
        )
        with pytest.raises(AssertionError):
            _assert_export_relationships(
                rows=secret_polluted,
                manifest=manifest,
                originals=originals,
                tenant_id=str(seeded["tenant"].tenant_id),
                deployment_id=str(seeded["deployment"].deployment_id),
                expected_originals={expected_original_path: seeded["original"]},
            )
    finally:
        artifact.close()


def test_original_integrity_failure_produces_no_artifact(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        seeded = _seed(session, tmp_path)
        uploaded = session.get(UploadedFile, seeded["uploaded"].uploaded_file_id)
        uploaded.sha256 = "f" * 64
        session.commit()
    service = CustomerDataExportService(session_factory=FACTORY, file_store=seeded["store"])

    with pytest.raises(ArtifactGenerationError):
        service.generate(
            tenant_id=seeded["tenant"].tenant_id,
            configured_deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
            source_commit_sha=SHA,
            release_version="1.2.3",
            clock=lambda: NOW,
        )


def test_real_usage_evidence_has_exact_tenant_scoped_metrics(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        seeded = _seed(session, tmp_path)
    service = UsageEvidenceService(session_factory=FACTORY)

    artifact = service.generate(
        tenant_id=seeded["tenant"].tenant_id,
        configured_deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        period_start=NOW - timedelta(days=1),
        period_end=NOW,
        source_commit_sha=SHA,
        release_version="1.2.3",
        clock=lambda: NOW,
    )
    try:
        report = json.loads(artifact.stream.read())
    finally:
        artifact.close()
    metrics = report["metrics"]
    assert metrics["active_user_count"] == 1
    assert metrics["question_count"] == 1
    assert metrics["answer_count"] == 2
    assert metrics["answer_status_counts"]["PARTIAL"] == 1
    assert metrics["answer_status_counts"]["NO_SOURCE"] == 1
    assert metrics["insufficient_evidence_answer_count"] == 1
    assert metrics["permission_denied_event_count"] == 1
    assert metrics["prior_admin_export_event_count"] == 1
    assert metrics["citation_count"] == 1
    assert metrics["cited_knowledge_base_count"] == 1
    assert metrics["cited_source_count"] == 1
    assert metrics["cited_document_count"] == 1
    assert "knowledge_source_health_status_counts" not in metrics
    assert "knowledge_source_freshness_status_counts" not in metrics
    assert metrics["knowledge_source_status_snapshot"] == {
        "as_of": NOW.isoformat(),
        "health_status_distribution": {
            "counts": {"HEALTHY": 1},
            "overflow_count": 0,
        },
        "freshness_status_distribution": {
            "counts": {"FRESH": 1},
            "overflow_count": 0,
        },
    }


def test_historical_usage_period_labels_source_state_as_generation_time_snapshot(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        seeded = _seed(session, tmp_path)
        source = session.scalar(
            select(KnowledgeSource).where(
                KnowledgeSource.tenant_id == seeded["tenant"].tenant_id
            )
        )
        assert source is not None
        source.health_status = "WARNING"
        source.freshness_status = "STALE"
        session.commit()
    service = UsageEvidenceService(session_factory=FACTORY)

    artifact = service.generate(
        tenant_id=seeded["tenant"].tenant_id,
        configured_deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        period_start=NOW - timedelta(days=365),
        period_end=NOW - timedelta(days=364),
        source_commit_sha=SHA,
        release_version="1.2.3",
        clock=lambda: NOW,
    )
    try:
        report = json.loads(artifact.stream.read())
    finally:
        artifact.close()
    metrics = report["metrics"]
    assert metrics["question_count"] == 0
    assert metrics["answer_count"] == 0
    assert metrics["citation_count"] == 0
    assert metrics["knowledge_source_status_snapshot"] == {
        "as_of": NOW.isoformat(),
        "health_status_distribution": {
            "counts": {"WARNING": 1},
            "overflow_count": 0,
        },
        "freshness_status_distribution": {
            "counts": {"STALE": 1},
            "overflow_count": 0,
        },
    }
