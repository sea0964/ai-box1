from __future__ import annotations

import hashlib
import importlib.util
import io
import os
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from sqlalchemy import create_engine, delete, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app import auth
from app.background_jobs import DocumentCleanupJobPayload
from app.context_services import IdentityContextService
from app.manual_upload_cleanup_service import DocumentCleanupReauthenticationRequired
from app.models import (
    CitationEvidenceMapping,
    Document,
    DocumentVersion,
    Event,
    IdentityLink,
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
from app.nas_smb_hero_profile import NAS_SMB_HERO_SCOPE_REF
from app.original_file_store import LocalOriginalFileStore


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "scripts" / "product-manual-upload-smoke.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location(
        "product_manual_upload_fixture_cleanup_database",
        RUNNER_PATH,
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(_database_url(), pool_pre_ping=True)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


def _seed_secret(
    session: Session,
    tenant_id,
    *,
    created_at: datetime,
    secret_type: str = "DIFY_DATASET_SERVICE_TOKEN",
):
    secret_id = uuid4()
    session.execute(
        secret_records.insert().values(
            secret_id=secret_id,
            tenant_id=tenant_id,
            secret_type=secret_type,
            status="ACTIVE",
            key_version="v1",
            ciphertext=b"fixture",
            data_nonce=b"fixture",
            wrapped_dek=b"fixture",
            wrap_nonce=b"fixture",
            created_at=created_at,
            updated_at=created_at,
        )
    )
    return secret_id


def _seed_nas_product_survivor(
    session: Session,
    *,
    tenant: Tenant,
    created_at: datetime,
) -> KnowledgeBase:
    owner = User(primary_display_name="NAS owner", status="ACTIVE")
    session.add(owner)
    session.flush()
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=owner.user_id,
        membership_status="ACTIVE",
    )
    knowledge_base = KnowledgeBase(
        tenant_id=tenant.tenant_id,
        name="Product Manual Upload Smoke",
        status="ACTIVE",
        default_acl_scope="PRIVATE_TO_CREATOR",
        created_at=created_at,
    )
    session.add_all([membership, knowledge_base])
    session.flush()
    runtime_secret_id = _seed_secret(
        session,
        tenant.tenant_id,
        created_at=created_at,
    )
    nas_secret_id = _seed_secret(
        session,
        tenant.tenant_id,
        created_at=created_at,
        secret_type="NAS_SMB_USERNAME_PASSWORD",
    )
    binding = KnowledgeRuntimeBinding(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id="nas-generation-3",
        runtime_dataset_id=str(uuid4()),
        credential_ref=runtime_secret_id,
        status="ACTIVE",
        last_validated_at=created_at,
        created_at=created_at,
        updated_at=created_at,
    )
    source = KnowledgeSource(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        source_type="NAS_SMB",
        source_name="NAS / SMB",
        credential_ref=str(nas_secret_id),
        health_status="HEALTHY",
        freshness_status="CURRENT",
        created_at=created_at,
        updated_at=created_at,
    )
    session.add_all([binding, source])
    session.flush()
    session.add(
        KnowledgeSourceSyncState(
            tenant_id=tenant.tenant_id,
            source_id=source.source_id,
            scope_kind="SMB_SHARE",
            scope_ref=NAS_SMB_HERO_SCOPE_REF,
            change_cursor="generation-3",
            sync_generation=3,
            status="HEALTHY",
            last_successful_sync_at=created_at,
            created_at=created_at,
            updated_at=created_at,
        )
    )
    for index, (title, item_status, lifecycle_status) in enumerate(
        (
            ("policy.pdf", "ACTIVE", "ACTIVE"),
            ("handbook.docx", "ACTIVE", "ACTIVE"),
            ("terms.xlsx", "ACTIVE", "ACTIVE"),
            ("briefing.pptx", "DELETED", "DELETED"),
        ),
        start=1,
    ):
        document = Document(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=knowledge_base.knowledge_base_id,
            source_id=source.source_id,
            title=title,
            lifecycle_status=lifecycle_status,
            created_by_membership_id=membership.membership_id,
            created_at=created_at,
            updated_at=created_at,
        )
        session.add(document)
        session.flush()
        content_hash = f"{index:02x}".ljust(64, "a")
        version = DocumentVersion(
            document_id=document.document_id,
            version_number=1,
            source_version=f"source-{index}",
            content_hash=content_hash,
            readiness_status="READY",
            active_from=created_at,
            retired_at=created_at if lifecycle_status == "DELETED" else None,
            created_at=created_at,
        )
        session.add(version)
        session.flush()
        if lifecycle_status == "ACTIVE":
            document.active_document_version_id = version.document_version_id
        mapping = KnowledgeRuntimeMapping(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=knowledge_base.knowledge_base_id,
            document_id=document.document_id,
            document_version_id=version.document_version_id,
            runtime_type="DIFY",
            runtime_generation_id=binding.runtime_generation_id,
            runtime_dataset_id=binding.runtime_dataset_id,
            runtime_document_id=f"nas-document-{index}",
            status="READY" if lifecycle_status == "ACTIVE" else "RETIRED",
            last_validated_at=created_at,
            created_at=created_at,
            updated_at=created_at,
        )
        session.add(mapping)
        session.flush()
        session.add_all(
            [
                KnowledgeSourceItem(
                    tenant_id=tenant.tenant_id,
                    source_id=source.source_id,
                    source_item_id=f"item-{index}",
                    document_id=document.document_id,
                    source_path=f"/{title}",
                    source_version=f"source-{index}",
                    source_modified_at=created_at,
                    mime_type="application/octet-stream",
                    last_seen_at=created_at,
                    status=item_status,
                    created_at=created_at,
                    updated_at=created_at,
                ),
                KnowledgeAclEntry(
                    tenant_id=tenant.tenant_id,
                    knowledge_base_id=knowledge_base.knowledge_base_id,
                    document_id=document.document_id,
                    subject_type="MEMBERSHIP",
                    membership_id=membership.membership_id,
                    status="ACTIVE",
                    created_by_membership_id=membership.membership_id,
                    created_at=created_at,
                    updated_at=created_at,
                ),
                CitationEvidenceMapping(
                    runtime_mapping_id=mapping.mapping_id,
                    runtime_segment_id=f"nas-segment-{index}",
                    locator_json={"kind": "source", "item": index},
                    content_hash=content_hash,
                    created_at=created_at,
                ),
            ]
        )
    session.flush()
    return knowledge_base


def _seed_google_drive_component(
    session: Session,
    *,
    tenant: Tenant,
    knowledge_base: KnowledgeBase,
    created_at: datetime,
) -> KnowledgeSource:
    binding = session.scalar(
        select(KnowledgeRuntimeBinding).where(
            KnowledgeRuntimeBinding.tenant_id == tenant.tenant_id,
            KnowledgeRuntimeBinding.knowledge_base_id
            == knowledge_base.knowledge_base_id,
            KnowledgeRuntimeBinding.status == "ACTIVE",
        )
    )
    owner_membership_id = session.scalar(
        select(Document.created_by_membership_id)
        .where(
            Document.tenant_id == tenant.tenant_id,
            Document.knowledge_base_id == knowledge_base.knowledge_base_id,
        )
        .limit(1)
    )
    assert binding is not None
    assert owner_membership_id is not None
    credential_id = _seed_secret(
        session,
        tenant.tenant_id,
        created_at=created_at,
        secret_type="GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH",
    )
    source = KnowledgeSource(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        source_type="GOOGLE_DRIVE",
        source_name="Google Drive",
        credential_ref=str(credential_id),
        health_status="HEALTHY",
        freshness_status="CURRENT",
        created_at=created_at,
        updated_at=created_at,
    )
    session.add(source)
    session.flush()
    session.add(
        KnowledgeSourceSyncState(
            tenant_id=tenant.tenant_id,
            source_id=source.source_id,
            scope_kind="GOOGLE_DRIVE_FOLDER",
            scope_ref="drive-folder-1",
            change_cursor="drive-generation-3",
            sync_generation=3,
            status="HEALTHY",
            last_successful_sync_at=created_at,
            created_at=created_at,
            updated_at=created_at,
        )
    )
    formats = (
        ("demo-gdrive.pdf", "application/pdf"),
        (
            "demo-gdrive.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
        (
            "demo-gdrive.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
        (
            "demo-gdrive.pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ),
    )
    for index, (title, mime_type) in enumerate(formats, start=1):
        document = Document(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=knowledge_base.knowledge_base_id,
            source_id=source.source_id,
            title=title,
            lifecycle_status="ACTIVE",
            created_by_membership_id=owner_membership_id,
            created_at=created_at,
            updated_at=created_at,
        )
        session.add(document)
        session.flush()
        content_hash = f"9{index}".ljust(64, "b")
        version = DocumentVersion(
            document_id=document.document_id,
            version_number=1,
            source_version=f"drive-source-{index}",
            content_hash=content_hash,
            readiness_status="READY",
            active_from=created_at,
            created_at=created_at,
        )
        session.add(version)
        session.flush()
        document.active_document_version_id = version.document_version_id
        mapping = KnowledgeRuntimeMapping(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=knowledge_base.knowledge_base_id,
            document_id=document.document_id,
            document_version_id=version.document_version_id,
            runtime_type="DIFY",
            runtime_generation_id=binding.runtime_generation_id,
            runtime_dataset_id=binding.runtime_dataset_id,
            runtime_document_id=f"drive-document-{index}",
            status="READY",
            last_validated_at=created_at,
            created_at=created_at,
            updated_at=created_at,
        )
        session.add(mapping)
        session.flush()
        session.add_all(
            [
                KnowledgeSourceItem(
                    tenant_id=tenant.tenant_id,
                    source_id=source.source_id,
                    source_item_id=f"drive-item-{index}",
                    document_id=document.document_id,
                    source_path=f"/{title}",
                    source_version=f"drive-source-{index}",
                    source_modified_at=created_at,
                    mime_type=mime_type,
                    last_seen_at=created_at,
                    status="ACTIVE",
                    created_at=created_at,
                    updated_at=created_at,
                ),
                KnowledgeAclEntry(
                    tenant_id=tenant.tenant_id,
                    knowledge_base_id=knowledge_base.knowledge_base_id,
                    document_id=document.document_id,
                    subject_type="MEMBERSHIP",
                    membership_id=owner_membership_id,
                    status="ACTIVE",
                    created_by_membership_id=owner_membership_id,
                    created_at=created_at,
                    updated_at=created_at,
                ),
                CitationEvidenceMapping(
                    runtime_mapping_id=mapping.mapping_id,
                    runtime_segment_id=f"drive-segment-{index}",
                    locator_json={"kind": "source", "item": index},
                    content_hash=content_hash,
                    created_at=created_at,
                ),
            ]
        )
    session.flush()
    return source


def _seed_combined_binding_history(
    session: Session,
    *,
    tenant: Tenant,
    knowledge_base: KnowledgeBase,
    google_source: KnowledgeSource,
    created_at: datetime,
) -> tuple[KnowledgeRuntimeBinding, KnowledgeRuntimeBinding, KnowledgeRuntimeBinding]:
    nas_binding = session.scalar(
        select(KnowledgeRuntimeBinding).where(
            KnowledgeRuntimeBinding.tenant_id == tenant.tenant_id,
            KnowledgeRuntimeBinding.knowledge_base_id
            == knowledge_base.knowledge_base_id,
            KnowledgeRuntimeBinding.status == "ACTIVE",
        )
    )
    assert nas_binding is not None
    nas_binding.status = "RETIRED"
    nas_binding.updated_at = created_at + timedelta(seconds=1)
    session.execute(
        update(secret_records)
        .where(secret_records.c.secret_id == nas_binding.credential_ref)
        .values(status="RETIRED", updated_at=created_at + timedelta(seconds=1))
    )

    google_secret = _seed_secret(
        session,
        tenant.tenant_id,
        created_at=created_at,
    )
    session.execute(
        update(secret_records)
        .where(secret_records.c.secret_id == google_secret)
        .values(status="RETIRED", updated_at=created_at + timedelta(seconds=2))
    )
    google_binding = KnowledgeRuntimeBinding(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id="google-history-generation",
        runtime_dataset_id=str(uuid4()),
        credential_ref=google_secret,
        status="RETIRED",
        last_validated_at=created_at,
        created_at=created_at + timedelta(seconds=2),
        updated_at=created_at + timedelta(seconds=2),
    )
    session.add(google_binding)
    session.flush()
    google_document_ids = select(Document.document_id).where(
        Document.tenant_id == tenant.tenant_id,
        Document.knowledge_base_id == knowledge_base.knowledge_base_id,
        Document.source_id == google_source.source_id,
    )
    session.execute(
        update(KnowledgeRuntimeMapping)
        .where(KnowledgeRuntimeMapping.document_id.in_(google_document_ids))
        .values(
            runtime_generation_id=google_binding.runtime_generation_id,
            runtime_dataset_id=google_binding.runtime_dataset_id,
            updated_at=created_at + timedelta(seconds=2),
        )
    )

    active_secret = _seed_secret(
        session,
        tenant.tenant_id,
        created_at=created_at + timedelta(seconds=3),
    )
    active_binding = KnowledgeRuntimeBinding(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id="manual-upload-active-generation",
        runtime_dataset_id=str(uuid4()),
        credential_ref=active_secret,
        status="ACTIVE",
        last_validated_at=created_at + timedelta(seconds=3),
        created_at=created_at + timedelta(seconds=3),
        updated_at=created_at + timedelta(seconds=3),
    )
    session.add(active_binding)
    session.flush()
    return nas_binding, google_binding, active_binding


def _seed_legacy_root(
    session: Session,
    *,
    tenant: Tenant,
    suffix: int,
    created_at: datetime,
    pdf_conversion_failed: bool = False,
) -> KnowledgeBase:
    uploader = User(primary_display_name="Demo Upload Uploader", status="ACTIVE")
    session.add(uploader)
    session.flush()
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=uploader.user_id,
        membership_status="ACTIVE",
    )
    knowledge_base = KnowledgeBase(
        tenant_id=tenant.tenant_id,
        name=f"Demo Upload {suffix}",
        status="ACTIVE",
        default_acl_scope="PRIVATE_TO_CREATOR",
        created_at=created_at,
    )
    session.add_all([membership, knowledge_base])
    session.flush()
    secret_id = _seed_secret(session, tenant.tenant_id, created_at=created_at)
    binding = KnowledgeRuntimeBinding(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id=f"generation-{suffix}",
        runtime_dataset_id=str(uuid4()),
        credential_ref=secret_id,
        status="ACTIVE",
        last_validated_at=created_at,
        created_at=created_at,
        updated_at=created_at,
    )
    session.add(binding)

    for index, (kind, extension) in enumerate(
        (("PDF", "pdf"), ("DOCX", "docx"), ("XLSX", "xlsx"), ("PPTX", "pptx")),
        start=1,
    ):
        canonical_mime = {
            "PDF": "application/pdf",
            "DOCX": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "XLSX": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "PPTX": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        }[kind]
        document = Document(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=knowledge_base.knowledge_base_id,
            title=f"Demo {kind} Evidence",
            lifecycle_status="DELETED",
            active_document_version_id=None,
            created_by_membership_id=membership.membership_id,
            created_at=created_at,
        )
        session.add(document)
        session.flush()
        versions = 1 if pdf_conversion_failed or kind != "PDF" else 2
        for version_number in range(1, versions + 1):
            failed_version = pdf_conversion_failed and kind == "PDF"
            content_hash = f"{suffix:02x}{index:02x}{version_number:02x}".ljust(
                64, "a"
            )
            version = DocumentVersion(
                document_id=document.document_id,
                version_number=version_number,
                readiness_status="FAILED" if failed_version else "READY",
                content_hash=content_hash,
                retired_at=created_at,
                created_at=created_at,
            )
            session.add(version)
            session.flush()
            filename = (
                "demo-four-format-v2.pdf"
                if kind == "PDF" and version_number == 2
                else f"demo-four-format.{extension}"
            )
            session.add(
                UploadedFile(
                    tenant_id=tenant.tenant_id,
                    document_id=document.document_id,
                    document_version_id=version.document_version_id,
                    storage_key=(
                        f"fixture/{knowledge_base.knowledge_base_id}/"
                        f"{version.document_version_id}"
                    ),
                    original_filename=filename,
                    mime_type=(
                        canonical_mime
                        if pdf_conversion_failed
                        else "application/octet-stream"
                    ),
                    size_bytes=1,
                    sha256=content_hash if pdf_conversion_failed else "a" * 64,
                    deleted_at=created_at,
                    created_at=created_at,
                )
            )
            session.add(
                KnowledgeRuntimeMapping(
                    tenant_id=tenant.tenant_id,
                    knowledge_base_id=knowledge_base.knowledge_base_id,
                    document_id=document.document_id,
                    document_version_id=version.document_version_id,
                    runtime_type="DIFY",
                    runtime_generation_id=f"generation-{suffix}",
                    runtime_dataset_id=(
                        binding.runtime_dataset_id
                        if pdf_conversion_failed
                        else f"dataset-{suffix}"
                    ),
                    runtime_document_id=(
                        None
                        if failed_version
                        else f"document-{suffix}-{index}-{version_number}"
                    ),
                    status="RETIRED",
                    last_validated_at=None if failed_version else created_at,
                    last_error=(
                        "NORMALIZER:CONVERSION_FAILED" if failed_version else None
                    ),
                    created_at=created_at,
                    updated_at=created_at,
                )
            )
    session.flush()
    return knowledge_base


def _seed_historical_product_smoke_root(
    session: Session,
    *,
    runner,
    tenant: Tenant,
    created_at: datetime,
    file_store: LocalOriginalFileStore,
    original: bytes | None = None,
) -> KnowledgeBase:
    original = original or runner._docx_fixture(runner._MARKER)
    original_sha256 = hashlib.sha256(original).hexdigest()
    uploader = User(primary_display_name="Product Smoke Uploader", status="ACTIVE")
    denied_user = User(primary_display_name="Product Smoke Denied", status="ACTIVE")
    session.add_all([uploader, denied_user])
    session.flush()
    uploader_membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=uploader.user_id,
        membership_status="ACTIVE",
    )
    denied_membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=denied_user.user_id,
        membership_status="ACTIVE",
    )
    knowledge_base = KnowledgeBase(
        tenant_id=tenant.tenant_id,
        name="Product Manual Upload Smoke",
        status="ACTIVE",
        default_acl_scope="PRIVATE_TO_CREATOR",
        created_at=created_at,
    )
    session.add_all([uploader_membership, denied_membership, knowledge_base])
    session.flush()
    secret_id = _seed_secret(session, tenant.tenant_id, created_at=created_at)
    binding = KnowledgeRuntimeBinding(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id="historical-product-smoke-generation",
        runtime_dataset_id=str(uuid4()),
        credential_ref=secret_id,
        status="ACTIVE",
        last_validated_at=created_at,
        created_at=created_at,
        updated_at=created_at,
    )
    session.add(binding)
    document = Document(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        title="Product Manual Upload Smoke",
        lifecycle_status="ACTIVE",
        created_by_membership_id=uploader_membership.membership_id,
        created_at=created_at,
    )
    session.add(document)
    session.flush()
    version = DocumentVersion(
        document_id=document.document_id,
        version_number=1,
        readiness_status="READY",
        content_hash=original_sha256,
        active_from=created_at,
        created_at=created_at,
    )
    session.add(version)
    session.flush()
    document.active_document_version_id = version.document_version_id
    storage_key = f"fixture/{knowledge_base.knowledge_base_id}/{version.document_version_id}"
    stored = file_store.store(
        storage_key,
        io.BytesIO(original),
        max_bytes=runner._HISTORICAL_PRODUCT_SMOKE_MAX_BYTES,
    )
    session.add(
        UploadedFile(
            tenant_id=tenant.tenant_id,
            document_id=document.document_id,
            document_version_id=version.document_version_id,
            storage_key=storage_key,
            original_filename="product-smoke.docx",
            mime_type=(
                "application/vnd.openxmlformats-officedocument."
                "wordprocessingml.document"
            ),
            size_bytes=stored.size_bytes,
            sha256=stored.sha256,
            created_at=created_at,
        )
    )
    session.add(
        KnowledgeAclEntry(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=knowledge_base.knowledge_base_id,
            document_id=document.document_id,
            subject_type="MEMBERSHIP",
            membership_id=uploader_membership.membership_id,
            status="ACTIVE",
            created_by_membership_id=uploader_membership.membership_id,
            created_at=created_at,
            updated_at=created_at,
        )
    )
    session.add(
        KnowledgeRuntimeMapping(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=knowledge_base.knowledge_base_id,
            document_id=document.document_id,
            document_version_id=version.document_version_id,
            runtime_type="DIFY",
            runtime_generation_id=binding.runtime_generation_id,
            runtime_dataset_id=binding.runtime_dataset_id,
            runtime_document_id=str(uuid4()),
            status="READY",
            last_validated_at=created_at,
            created_at=created_at,
            updated_at=created_at,
        )
    )
    session.flush()
    return knowledge_base


def _historical_product_smoke_v0_fixture(
    runner,
    *,
    timestamp: tuple[int, int, int, int, int, int],
    parts: dict[str, str] | None = None,
) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, value in (parts or runner._HISTORICAL_PRODUCT_SMOKE_V0_PARTS).items():
            info = zipfile.ZipInfo(name, date_time=timestamp)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, value.encode("utf-8"))
    return output.getvalue()


def _metadata_validation(
    session: Session,
    runner,
    *,
    tenant_id,
    file_store: LocalOriginalFileStore | None = None,
):
    inventory = runner._inventory_fixture_roots(
        session,
        tenant_id=tenant_id,
        file_store=file_store,
    )
    candidates = (
        inventory.product_survivor_candidates
        or inventory.canonical_candidates
        or inventory.legacy_owned_candidates
    )
    assert candidates
    survivor = max(candidates, key=lambda candidate: candidate.created_at)
    binding = runner._active_dify_binding_and_credential(
        session,
        tenant_id=tenant_id,
        knowledge_base_id=survivor.knowledge_base_id,
    )
    assert binding is not None
    assert binding.credential_ref is not None
    assert binding.runtime_dataset_id is not None
    return runner._FixtureSurvivorValidation(
        inventory=inventory,
        knowledge_base_id=survivor.knowledge_base_id,
        survivor_kind=survivor.kind,
        survivor_fingerprint=survivor.ownership_fingerprint,
        survivor_fingerprint_sha256=runner._fingerprint_sha256(
            survivor.ownership_fingerprint
        ),
        binding_id=binding.binding_id,
        credential_ref=binding.credential_ref,
        runtime_generation_id=binding.runtime_generation_id,
        runtime_dataset_id=binding.runtime_dataset_id,
    )


def test_remediation_converges_nine_owned_roots_to_one_and_is_idempotent() -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 6, 1, 0, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        target = Tenant(name="Target", status="ACTIVE")
        other = Tenant(name="Other", status="ACTIVE")
        session.add_all([target, other])
        session.flush()
        roots = [
            _seed_legacy_root(
                session,
                tenant=target,
                suffix=1788701966761504400 + index,
                created_at=started + timedelta(seconds=index),
            )
            for index in range(9)
        ]
        other_root = _seed_legacy_root(
            session,
            tenant=other,
            suffix=1788701966761504999,
            created_at=started,
        )
        session.commit()

        inventory = runner._inventory_fixture_roots(session, tenant_id=target.tenant_id)
        assert inventory.active_kb_count == 9
        assert len(inventory.legacy_owned_candidates) == 9
        assert inventory.unowned_active_count == 0

        first = runner._remediate_fixture_roots(
            session,
            tenant_id=target.tenant_id,
            validation=_metadata_validation(
                session,
                runner,
                tenant_id=target.tenant_id,
            ),
        )
        session.commit()
        second = runner._remediate_fixture_roots(
            session,
            tenant_id=target.tenant_id,
            validation=_metadata_validation(
                session,
                runner,
                tenant_id=target.tenant_id,
            ),
        )
        session.commit()

        active = tuple(
            session.scalars(
                select(KnowledgeBase).where(
                    KnowledgeBase.tenant_id == target.tenant_id,
                    KnowledgeBase.status == "ACTIVE",
                )
            )
        )
        assert len(active) == 1
        assert active[0].name == runner._CANONICAL_KB_NAME
        assert active[0].knowledge_base_id == roots[-1].knowledge_base_id
        assert first.retired_root_count == 8
        assert second.retired_root_count == 0
        assert second.survivor_knowledge_base_id == first.survivor_knowledge_base_id
        assert session.scalar(
            select(func.count()).select_from(KnowledgeRuntimeBinding).where(
                KnowledgeRuntimeBinding.tenant_id == target.tenant_id,
                KnowledgeRuntimeBinding.status == "ACTIVE",
            )
        ) == 1
        assert session.scalar(
            select(func.count()).select_from(secret_records).where(
                secret_records.c.tenant_id == target.tenant_id,
                secret_records.c.status == "ACTIVE",
            )
        ) == 1
        session.refresh(other_root)
        assert other_root.status == "ACTIVE"
        assert other_root.name.startswith("Demo Upload ")


def test_source_bound_product_root_survives_eight_orphan_fixture_root_remediation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 7, 5, 0, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        survivor = _seed_nas_product_survivor(
            session,
            tenant=tenant,
            created_at=started,
        )
        legacy_roots = [
            _seed_legacy_root(
                session,
                tenant=tenant,
                suffix=1788701966761600000 + index,
                created_at=started + timedelta(minutes=index + 1),
            )
            for index in range(8)
        ]
        session.commit()

        bindings = tuple(
            session.scalars(
                select(KnowledgeRuntimeBinding)
                .where(KnowledgeRuntimeBinding.tenant_id == tenant.tenant_id)
                .order_by(KnowledgeRuntimeBinding.created_at)
            )
        )
        binding_by_dataset = {
            binding.runtime_dataset_id: binding for binding in bindings
        }
        survivor_binding = next(
            binding
            for binding in bindings
            if binding.knowledge_base_id == survivor.knowledge_base_id
        )
        remote_reads: list[str] = []

        class SurvivorWorkspaceSecretStore:
            def read(self, db, requested_tenant_id, secret_id):
                assert db is session
                assert requested_tenant_id == tenant.tenant_id
                assert secret_id == survivor_binding.credential_ref
                return "survivor-workspace-token"

        def fake_request(self, method, path, json_body=None, *, query=None):
            del self, json_body, query
            assert method == "GET"
            dataset_id = path.rsplit("/", 1)[-1]
            remote_reads.append(dataset_id)
            binding = binding_by_dataset[dataset_id]
            if binding.knowledge_base_id != survivor.knowledge_base_id:
                raise runner.RuntimeAdapterError(
                    runner.RuntimeAdapterErrorCode.NOT_FOUND
                )
            return {
                "id": dataset_id,
                "name": runner.DifyRuntimeBootstrapAdapter.dataset_name(
                    binding.knowledge_base_id,
                    binding.runtime_generation_id,
                ),
                "provider": "vendor",
                "permission": "only_me",
                "indexing_technique": "economy",
            }

        monkeypatch.setattr(runner.UrllibJsonTransport, "request", fake_request)

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )

        assert inventory.active_kb_count == 9
        assert len(inventory.product_survivor_candidates) == 1
        assert (
            inventory.product_survivor_candidates[0].knowledge_base_id
            == survivor.knowledge_base_id
        )
        assert inventory.product_survivor_candidates[0].kind == (
            "PRODUCT_SOURCE_SURVIVOR_NAS_SMB_V1"
        )
        assert len(inventory.legacy_owned_candidates) == 8
        assert inventory.canonical_candidates == ()
        assert inventory.unowned_active_count == 0
        expected_survivor_fingerprint = runner._fingerprint_sha256(
            inventory.product_survivor_candidates[0].ownership_fingerprint
        )
        validation = runner._validate_fixture_survivor(
            session,
            tenant_id=tenant.tenant_id,
            secret_store=SurvivorWorkspaceSecretStore(),
            base_url="http://api:5001",
            expected_survivor_fingerprint_sha256=expected_survivor_fingerprint,
        )
        assert len(validation.retiring_dataset_probes) == 8
        assert validation.retiring_dataset_probe_sha256
        assert set(remote_reads) == set(binding_by_dataset)
        assert runner._historical_fixture_cleanup_targets(
            session,
            tenant_id=tenant.tenant_id,
            validation=validation,
            file_store=LocalOriginalFileStore(
                Path("/tmp/unused-aibox-fixture-store")
            ),
        ) == ()

        result = runner._remediate_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
            validation=validation,
        )
        session.commit()

        session.refresh(survivor)
        assert survivor.status == "ACTIVE"
        assert survivor.name == "Product Manual Upload Smoke"
        assert result.survivor_kind == "PRODUCT_SOURCE_SURVIVOR_NAS_SMB_V1"
        assert result.survivor_knowledge_base_id == survivor.knowledge_base_id
        assert result.retired_root_count == 8
        assert result.retiring_runtime_dataset_orphan_count == 8
        assert result.document_cleanup_target_count == 0
        assert all(session.get(KnowledgeBase, root.knowledge_base_id).status == "INACTIVE" for root in legacy_roots)
        assert session.scalar(
            select(func.count()).select_from(KnowledgeSource).where(
                KnowledgeSource.tenant_id == tenant.tenant_id,
                KnowledgeSource.knowledge_base_id == survivor.knowledge_base_id,
            )
        ) == 1
        after = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )
        assert len(after.product_survivor_candidates) == 1
        assert runner._fingerprint_sha256(
            after.product_survivor_candidates[0].ownership_fingerprint
        ) == validation.survivor_fingerprint_sha256


@pytest.mark.parametrize(
    ("expected_fingerprint", "expected_error"),
    (
        (None, "DEMO_UPLOAD_EXPECTED_SURVIVOR_FINGERPRINT_REQUIRED"),
        ("0" * 64, "DEMO_UPLOAD_FIXTURE_STATE_DRIFTED"),
    ),
)
def test_product_orphan_validation_requires_exact_expected_survivor_fingerprint_before_runtime_probe(
    expected_fingerprint: str | None,
    expected_error: str,
) -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 7, 5, 30, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        _seed_nas_product_survivor(session, tenant=tenant, created_at=started)
        roots = [
            _seed_legacy_root(
                session,
                tenant=tenant,
                suffix=1788701966761650000 + index,
                created_at=started + timedelta(minutes=index + 1),
            )
            for index in range(8)
        ]
        session.commit()

        class RuntimeMustNotBeCalled:
            def read(self, *args, **kwargs):
                raise AssertionError("runtime credential must not be read")

        with pytest.raises(
            runner.ProductSmokeError,
            match=expected_error,
        ):
            runner._validate_fixture_survivor(
                session,
                tenant_id=tenant.tenant_id,
                secret_store=RuntimeMustNotBeCalled(),
                base_url="http://api:5001",
                expected_survivor_fingerprint_sha256=expected_fingerprint,
            )

        assert all(
            session.get(KnowledgeBase, root.knowledge_base_id).status == "ACTIVE"
            for root in roots
        )


@pytest.mark.parametrize(
    ("legacy_outcome", "expected_error"),
    (
        ("PRESENT", "DEMO_UPLOAD_FIXTURE_RUNTIME_ORPHAN_SET_MISMATCH"),
        *(
            (runner_code, "DEMO_UPLOAD_FIXTURE_RUNTIME_DATASET_UNAVAILABLE")
            for runner_code in (
                "UNAUTHORIZED",
                "TIMEOUT",
                "UNAVAILABLE",
                "RATE_LIMITED",
                "INVALID_RESPONSE",
                "REJECTED",
            )
        ),
    ),
)
def test_product_orphan_validation_accepts_only_exact_not_found_for_every_legacy_dataset(
    legacy_outcome: str,
    expected_error: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 7, 5, 45, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        survivor = _seed_nas_product_survivor(
            session,
            tenant=tenant,
            created_at=started,
        )
        roots = [
            _seed_legacy_root(
                session,
                tenant=tenant,
                suffix=1788701966761660000 + index,
                created_at=started + timedelta(minutes=index + 1),
            )
            for index in range(8)
        ]
        session.commit()
        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )
        bindings = tuple(
            session.scalars(
                select(KnowledgeRuntimeBinding).where(
                    KnowledgeRuntimeBinding.tenant_id == tenant.tenant_id
                )
            )
        )
        binding_by_dataset = {
            binding.runtime_dataset_id: binding for binding in bindings
        }
        survivor_binding = next(
            binding
            for binding in bindings
            if binding.knowledge_base_id == survivor.knowledge_base_id
        )
        first_legacy_dataset_id = next(
            binding.runtime_dataset_id
            for binding in bindings
            if binding.knowledge_base_id != survivor.knowledge_base_id
        )

        class SurvivorWorkspaceSecretStore:
            def read(self, db, requested_tenant_id, secret_id):
                assert db is session
                assert requested_tenant_id == tenant.tenant_id
                assert secret_id == survivor_binding.credential_ref
                return "survivor-workspace-token"

        def valid_dataset(binding):
            return {
                "id": binding.runtime_dataset_id,
                "name": runner.DifyRuntimeBootstrapAdapter.dataset_name(
                    binding.knowledge_base_id,
                    binding.runtime_generation_id,
                ),
                "provider": "vendor",
                "permission": "only_me",
                "indexing_technique": "economy",
            }

        def fake_request(self, method, path, json_body=None, *, query=None):
            del self, json_body, query
            assert method == "GET"
            dataset_id = path.rsplit("/", 1)[-1]
            binding = binding_by_dataset[dataset_id]
            if binding.knowledge_base_id == survivor.knowledge_base_id:
                return valid_dataset(binding)
            if dataset_id == first_legacy_dataset_id:
                if legacy_outcome == "PRESENT":
                    return valid_dataset(binding)
                raise runner.RuntimeAdapterError(
                    runner.RuntimeAdapterErrorCode[legacy_outcome]
                )
            raise runner.RuntimeAdapterError(runner.RuntimeAdapterErrorCode.NOT_FOUND)

        monkeypatch.setattr(runner.UrllibJsonTransport, "request", fake_request)
        with pytest.raises(runner.ProductSmokeError, match=expected_error):
            runner._validate_fixture_survivor(
                session,
                tenant_id=tenant.tenant_id,
                secret_store=SurvivorWorkspaceSecretStore(),
                base_url="http://api:5001",
                expected_survivor_fingerprint_sha256=runner._fingerprint_sha256(
                    inventory.product_survivor_candidates[0].ownership_fingerprint
                ),
            )

        assert all(
            session.get(KnowledgeBase, root.knowledge_base_id).status == "ACTIVE"
            for root in roots
        )


@pytest.mark.parametrize(
    "mutation",
    ("second_source", "wrong_credential_type", "sync_generation_drift"),
)
def test_source_bound_survivor_deviation_blocks_all_root_retirement(
    mutation: str,
) -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 7, 6, 0, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        survivor = _seed_nas_product_survivor(
            session,
            tenant=tenant,
            created_at=started,
        )
        legacy_roots = [
            _seed_legacy_root(
                session,
                tenant=tenant,
                suffix=1788701966761700000 + index,
                created_at=started + timedelta(minutes=index + 1),
            )
            for index in range(8)
        ]
        if mutation == "second_source":
            source = session.scalar(
                select(KnowledgeSource).where(
                    KnowledgeSource.knowledge_base_id == survivor.knowledge_base_id
                )
            )
            assert source is not None
            session.add(
                KnowledgeSource(
                    tenant_id=tenant.tenant_id,
                    knowledge_base_id=survivor.knowledge_base_id,
                    source_type="NAS_SMB",
                    source_name="NAS / SMB",
                    credential_ref=source.credential_ref,
                    health_status="HEALTHY",
                    freshness_status="CURRENT",
                    created_at=started,
                    updated_at=started,
                )
            )
        elif mutation == "wrong_credential_type":
            source = session.scalar(
                select(KnowledgeSource).where(
                    KnowledgeSource.knowledge_base_id == survivor.knowledge_base_id
                )
            )
            assert source is not None
            session.execute(
                update(secret_records)
                .where(secret_records.c.secret_id == source.credential_ref)
                .values(secret_type="DIFY_DATASET_SERVICE_TOKEN")
            )
        else:
            state = session.scalar(select(KnowledgeSourceSyncState))
            assert state is not None
            state.sync_generation = 4
            state.change_cursor = "generation-4"
        session.commit()

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )
        assert inventory.product_survivor_candidates == ()
        assert inventory.unowned_active_count == 1
        validation = _metadata_validation(
            session,
            runner,
            tenant_id=tenant.tenant_id,
        )
        with pytest.raises(
            runner.ProductSmokeError,
            match="DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS",
        ):
            runner._remediate_fixture_roots(
                session,
                tenant_id=tenant.tenant_id,
                validation=validation,
            )
        session.rollback()

        assert survivor.status == "ACTIVE"
        assert all(
            session.get(KnowledgeBase, root.knowledge_base_id).status == "ACTIVE"
            for root in legacy_roots
        )


def test_exact_nas_and_google_drive_product_graph_is_reused_without_source_mutation() -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 11, 1, 0, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        survivor = _seed_nas_product_survivor(
            session,
            tenant=tenant,
            created_at=started,
        )
        _seed_google_drive_component(
            session,
            tenant=tenant,
            knowledge_base=survivor,
            created_at=started,
        )
        session.commit()

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )

        assert inventory.active_kb_count == 1
        assert inventory.tenant_source_count == 2
        assert inventory.canonical_candidates == ()
        assert inventory.legacy_owned_candidates == ()
        assert inventory.unowned_active_count == 0
        assert len(inventory.product_survivor_candidates) == 1
        candidate = inventory.product_survivor_candidates[0]
        assert candidate.kind == "PRODUCT_SOURCE_SURVIVOR_NAS_SMB_GOOGLE_DRIVE_V1"
        assert candidate.knowledge_base_id == survivor.knowledge_base_id

        fixture = runner._resolve_demo_upload_fixture(
            session,
            tenant_id=tenant.tenant_id,
        )
        assert fixture.knowledge_base.knowledge_base_id == survivor.knowledge_base_id
        assert fixture.binding.binding_id == candidate.binding_id
        session.commit()

        after = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )
        assert len(after.product_survivor_candidates) == 1
        assert (
            after.product_survivor_candidates[0].ownership_fingerprint
            == candidate.ownership_fingerprint
        )

        assert session.scalar(
            select(func.count())
            .select_from(KnowledgeSource)
            .where(KnowledgeSource.tenant_id == tenant.tenant_id)
        ) == 2
        assert session.scalar(
            select(func.count())
            .select_from(Document)
            .where(
                Document.tenant_id == tenant.tenant_id,
                Document.knowledge_base_id == survivor.knowledge_base_id,
                Document.source_id.is_not(None),
            )
        ) == 8

        owned = _seed_active_upload(
            session,
            tenant_id=tenant.tenant_id,
            knowledge_base_id=survivor.knowledge_base_id,
            membership_id=fixture.uploader_membership.membership_id,
            title="Demo PDF Evidence",
            filename="demo-four-format.pdf",
        )
        session.commit()
        assert runner._owned_stale_document_ids(
            session,
            tenant_id=tenant.tenant_id,
            knowledge_base_id=survivor.knowledge_base_id,
            uploader_membership_id=fixture.uploader_membership.membership_id,
        ) == (owned.document_id,)


def test_combined_binding_history_is_preserved_while_manual_upload_uses_active_binding() -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 11, 2, 30, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        survivor = _seed_nas_product_survivor(
            session,
            tenant=tenant,
            created_at=started,
        )
        google_source = _seed_google_drive_component(
            session,
            tenant=tenant,
            knowledge_base=survivor,
            created_at=started,
        )
        nas_binding, google_binding, active_binding = _seed_combined_binding_history(
            session,
            tenant=tenant,
            knowledge_base=survivor,
            google_source=google_source,
            created_at=started,
        )
        session.commit()

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )
        assert inventory.active_kb_count == 1
        assert inventory.tenant_source_count == 2
        assert inventory.canonical_candidates == ()
        assert inventory.legacy_owned_candidates == ()
        assert inventory.unowned_active_count == 0
        assert len(inventory.product_survivor_candidates) == 1
        candidate = inventory.product_survivor_candidates[0]
        assert candidate.kind == (
            "PRODUCT_SOURCE_SURVIVOR_NAS_SMB_GOOGLE_DRIVE_BINDING_HISTORY_V1"
        )
        assert candidate.binding_id == active_binding.binding_id
        before_fingerprint = candidate.ownership_fingerprint

        fixture = runner._resolve_demo_upload_fixture(
            session,
            tenant_id=tenant.tenant_id,
        )
        assert fixture.knowledge_base.knowledge_base_id == survivor.knowledge_base_id
        assert fixture.binding.binding_id == active_binding.binding_id
        assert fixture.binding.binding_id not in {
            nas_binding.binding_id,
            google_binding.binding_id,
        }
        session.commit()

        after = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )
        assert len(after.product_survivor_candidates) == 1
        assert after.product_survivor_candidates[0].ownership_fingerprint == before_fingerprint
        assert session.scalar(
            select(func.count())
            .select_from(KnowledgeRuntimeBinding)
            .where(
                KnowledgeRuntimeBinding.tenant_id == tenant.tenant_id,
                KnowledgeRuntimeBinding.knowledge_base_id
                == survivor.knowledge_base_id,
            )
        ) == 3


def test_combined_binding_history_accepts_reviewed_active_generation_replacement() -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 11, 3, 0, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        survivor = _seed_nas_product_survivor(
            session,
            tenant=tenant,
            created_at=started,
        )
        google_source = _seed_google_drive_component(
            session,
            tenant=tenant,
            knowledge_base=survivor,
            created_at=started,
        )
        nas_binding, google_binding, prior_active = _seed_combined_binding_history(
            session,
            tenant=tenant,
            knowledge_base=survivor,
            google_source=google_source,
            created_at=started,
        )
        session.commit()

        before = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )
        assert len(before.product_survivor_candidates) == 1
        before_fingerprint = before.product_survivor_candidates[0].ownership_fingerprint
        source_mapping_before = tuple(
            session.execute(
                select(
                    KnowledgeSource.source_type,
                    KnowledgeRuntimeMapping.mapping_id,
                    KnowledgeRuntimeMapping.runtime_generation_id,
                    KnowledgeRuntimeMapping.runtime_dataset_id,
                )
                .join(Document, Document.source_id == KnowledgeSource.source_id)
                .join(
                    KnowledgeRuntimeMapping,
                    KnowledgeRuntimeMapping.document_id == Document.document_id,
                )
                .where(
                    KnowledgeSource.tenant_id == tenant.tenant_id,
                    KnowledgeSource.source_type.in_(("NAS_SMB", "GOOGLE_DRIVE")),
                    KnowledgeRuntimeMapping.status == "READY",
                )
                .order_by(KnowledgeSource.source_type, KnowledgeRuntimeMapping.mapping_id)
            ).all()
        )

        prior_active.status = "RETIRED"
        prior_active.updated_at = started + timedelta(seconds=4)
        session.execute(
            update(secret_records)
            .where(secret_records.c.secret_id == prior_active.credential_ref)
            .values(status="RETIRED", updated_at=started + timedelta(seconds=4))
        )
        replacement_secret = _seed_secret(
            session,
            tenant.tenant_id,
            created_at=started + timedelta(seconds=5),
        )
        replacement = KnowledgeRuntimeBinding(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=survivor.knowledge_base_id,
            runtime_type="DIFY",
            runtime_generation_id="manual-upload-replacement-generation",
            runtime_dataset_id=str(uuid4()),
            credential_ref=replacement_secret,
            status="ACTIVE",
            last_validated_at=started + timedelta(seconds=5),
            created_at=started + timedelta(seconds=5),
            updated_at=started + timedelta(seconds=5),
        )
        session.add(replacement)
        session.commit()

        after = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )
        assert after.unowned_active_count == 0
        assert len(after.product_survivor_candidates) == 1
        candidate = after.product_survivor_candidates[0]
        assert candidate.kind == (
            "PRODUCT_SOURCE_SURVIVOR_NAS_SMB_GOOGLE_DRIVE_BINDING_HISTORY_V1"
        )
        assert candidate.binding_id == replacement.binding_id
        assert candidate.ownership_fingerprint != before_fingerprint
        assert (
            runner._inventory_fixture_roots(
                session,
                tenant_id=tenant.tenant_id,
            ).product_survivor_candidates[0].ownership_fingerprint
            == candidate.ownership_fingerprint
        )
        assert tuple(
            session.execute(
                select(
                    KnowledgeSource.source_type,
                    KnowledgeRuntimeMapping.mapping_id,
                    KnowledgeRuntimeMapping.runtime_generation_id,
                    KnowledgeRuntimeMapping.runtime_dataset_id,
                )
                .join(Document, Document.source_id == KnowledgeSource.source_id)
                .join(
                    KnowledgeRuntimeMapping,
                    KnowledgeRuntimeMapping.document_id == Document.document_id,
                )
                .where(
                    KnowledgeSource.tenant_id == tenant.tenant_id,
                    KnowledgeSource.source_type.in_(("NAS_SMB", "GOOGLE_DRIVE")),
                    KnowledgeRuntimeMapping.status == "READY",
                )
                .order_by(KnowledgeSource.source_type, KnowledgeRuntimeMapping.mapping_id)
            ).all()
        ) == source_mapping_before
        bindings = tuple(
            session.scalars(
                select(KnowledgeRuntimeBinding).where(
                    KnowledgeRuntimeBinding.tenant_id == tenant.tenant_id,
                    KnowledgeRuntimeBinding.knowledge_base_id
                    == survivor.knowledge_base_id,
                )
            )
        )
        assert len(bindings) == 4
        assert {row.binding_id for row in bindings if row.status == "ACTIVE"} == {
            replacement.binding_id
        }
        assert {
            row.binding_id for row in bindings if row.status == "RETIRED"
        } == {
            nas_binding.binding_id,
            google_binding.binding_id,
            prior_active.binding_id,
        }


@pytest.mark.parametrize(
    "mutation",
    (
        "nas_split",
        "google_split",
        "shared_retired_binding",
        "nas_on_active_binding",
        "mapping_binding_mismatch",
        "matching_binding_other_tenant",
        "matching_binding_other_knowledge_base",
        "binding_provisioning",
        "binding_failed",
        "retired_binding_missing_credential",
        "retired_binding_missing_validation",
        "retired_binding_error",
        "mapping_error",
        "active_binding_missing",
    ),
)
def test_combined_binding_history_deviation_fails_closed_before_identity_creation(
    mutation: str,
) -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 11, 3, 0, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        survivor = _seed_nas_product_survivor(
            session,
            tenant=tenant,
            created_at=started,
        )
        google_source = _seed_google_drive_component(
            session,
            tenant=tenant,
            knowledge_base=survivor,
            created_at=started,
        )
        nas_binding, google_binding, active_binding = _seed_combined_binding_history(
            session,
            tenant=tenant,
            knowledge_base=survivor,
            google_source=google_source,
            created_at=started,
        )
        nas_source = session.scalar(
            select(KnowledgeSource).where(
                KnowledgeSource.tenant_id == tenant.tenant_id,
                KnowledgeSource.source_type == "NAS_SMB",
            )
        )
        assert nas_source is not None
        nas_mappings = tuple(
            session.scalars(
                select(KnowledgeRuntimeMapping)
                .join(Document, Document.document_id == KnowledgeRuntimeMapping.document_id)
                .where(
                    Document.source_id == nas_source.source_id,
                    Document.lifecycle_status == "ACTIVE",
                    KnowledgeRuntimeMapping.status == "READY",
                )
                .order_by(KnowledgeRuntimeMapping.mapping_id)
            )
        )
        google_mappings = tuple(
            session.scalars(
                select(KnowledgeRuntimeMapping)
                .join(Document, Document.document_id == KnowledgeRuntimeMapping.document_id)
                .where(
                    Document.source_id == google_source.source_id,
                    Document.lifecycle_status == "ACTIVE",
                    KnowledgeRuntimeMapping.status == "READY",
                )
                .order_by(KnowledgeRuntimeMapping.mapping_id)
            )
        )
        assert len(nas_mappings) == 3
        assert len(google_mappings) == 4

        if mutation == "nas_split":
            nas_mappings[0].runtime_generation_id = google_binding.runtime_generation_id
            nas_mappings[0].runtime_dataset_id = google_binding.runtime_dataset_id
        elif mutation == "google_split":
            google_mappings[0].runtime_generation_id = nas_binding.runtime_generation_id
            google_mappings[0].runtime_dataset_id = nas_binding.runtime_dataset_id
        elif mutation == "shared_retired_binding":
            for mapping in google_mappings:
                mapping.runtime_generation_id = nas_binding.runtime_generation_id
                mapping.runtime_dataset_id = nas_binding.runtime_dataset_id
        elif mutation == "nas_on_active_binding":
            for mapping in nas_mappings:
                mapping.runtime_generation_id = active_binding.runtime_generation_id
                mapping.runtime_dataset_id = active_binding.runtime_dataset_id
        elif mutation == "mapping_binding_mismatch":
            for mapping in google_mappings:
                mapping.runtime_generation_id = "missing-generation"
        elif mutation == "matching_binding_other_tenant":
            other_tenant = Tenant(name="Other", status="ACTIVE")
            session.add(other_tenant)
            session.flush()
            other_kb = KnowledgeBase(
                tenant_id=other_tenant.tenant_id,
                name="Other",
                status="ACTIVE",
                default_acl_scope="PRIVATE_TO_CREATOR",
                created_at=started,
            )
            session.add(other_kb)
            session.flush()
            other_secret = _seed_secret(
                session,
                other_tenant.tenant_id,
                created_at=started,
            )
            other_binding = KnowledgeRuntimeBinding(
                tenant_id=other_tenant.tenant_id,
                knowledge_base_id=other_kb.knowledge_base_id,
                runtime_type="DIFY",
                runtime_generation_id="other-generation",
                runtime_dataset_id=str(uuid4()),
                credential_ref=other_secret,
                status="RETIRED",
                last_validated_at=started,
                created_at=started,
                updated_at=started,
            )
            session.add(other_binding)
            session.flush()
            for mapping in google_mappings:
                mapping.runtime_generation_id = other_binding.runtime_generation_id
                mapping.runtime_dataset_id = other_binding.runtime_dataset_id
        elif mutation == "matching_binding_other_knowledge_base":
            other_kb = KnowledgeBase(
                tenant_id=tenant.tenant_id,
                name="Other",
                status="ACTIVE",
                default_acl_scope="PRIVATE_TO_CREATOR",
                created_at=started,
            )
            session.add(other_kb)
            session.flush()
            other_binding = KnowledgeRuntimeBinding(
                tenant_id=tenant.tenant_id,
                knowledge_base_id=other_kb.knowledge_base_id,
                runtime_type="DIFY",
                runtime_generation_id="other-kb-generation",
                runtime_dataset_id=str(uuid4()),
                credential_ref=google_binding.credential_ref,
                status="RETIRED",
                last_validated_at=started,
                created_at=started,
                updated_at=started,
            )
            session.add(other_binding)
            session.flush()
            for mapping in google_mappings:
                mapping.runtime_generation_id = other_binding.runtime_generation_id
                mapping.runtime_dataset_id = other_binding.runtime_dataset_id
        elif mutation == "binding_provisioning":
            google_binding.status = "PROVISIONING"
        elif mutation == "binding_failed":
            google_binding.status = "FAILED"
            google_binding.last_error = "RUNTIME:FAILED"
        elif mutation == "retired_binding_missing_credential":
            google_binding.credential_ref = None
        elif mutation == "retired_binding_missing_validation":
            google_binding.last_validated_at = None
        elif mutation == "retired_binding_error":
            google_binding.last_error = "RUNTIME:FAILED"
        elif mutation == "mapping_error":
            google_mappings[0].last_error = "RUNTIME:FAILED"
        else:
            active_binding.status = "RETIRED"
        session.commit()

        identity_count_before = session.scalar(
            select(func.count())
            .select_from(User)
            .where(
                User.primary_display_name.in_(
                    (runner._CANONICAL_UPLOADER_NAME, runner._CANONICAL_DENIED_NAME)
                )
            )
        )
        with pytest.raises(
            runner.ProductSmokeError,
            match="DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS",
        ):
            runner._resolve_demo_upload_fixture(
                session,
                tenant_id=tenant.tenant_id,
            )
        session.rollback()
        assert session.scalar(
            select(func.count())
            .select_from(User)
            .where(
                User.primary_display_name.in_(
                    (runner._CANONICAL_UPLOADER_NAME, runner._CANONICAL_DENIED_NAME)
                )
            )
        ) == identity_count_before


@pytest.mark.parametrize(
    "mutation",
    (
        "mapping_missing_runtime_document",
        "mapping_missing_validation",
        "extra_current_ready_mapping",
    ),
)
def test_combined_binding_history_invalid_ready_mapping_is_rejected_by_database(
    mutation: str,
) -> None:
    started = datetime(2026, 9, 11, 3, 0, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        survivor = _seed_nas_product_survivor(
            session,
            tenant=tenant,
            created_at=started,
        )
        google_source = _seed_google_drive_component(
            session,
            tenant=tenant,
            knowledge_base=survivor,
            created_at=started,
        )
        nas_binding, _, _ = _seed_combined_binding_history(
            session,
            tenant=tenant,
            knowledge_base=survivor,
            google_source=google_source,
            created_at=started,
        )
        original = session.scalar(
            select(KnowledgeRuntimeMapping)
            .join(Document, Document.document_id == KnowledgeRuntimeMapping.document_id)
            .where(
                Document.source_id == google_source.source_id,
                Document.lifecycle_status == "ACTIVE",
                KnowledgeRuntimeMapping.status == "READY",
            )
            .order_by(KnowledgeRuntimeMapping.mapping_id)
        )
        assert original is not None

        if mutation == "mapping_missing_runtime_document":
            original.runtime_document_id = None
        elif mutation == "mapping_missing_validation":
            original.last_validated_at = None
        else:
            session.add(
                KnowledgeRuntimeMapping(
                    tenant_id=tenant.tenant_id,
                    knowledge_base_id=survivor.knowledge_base_id,
                    document_id=original.document_id,
                    document_version_id=original.document_version_id,
                    runtime_type="DIFY",
                    runtime_generation_id=nas_binding.runtime_generation_id,
                    runtime_dataset_id=nas_binding.runtime_dataset_id,
                    runtime_document_id="unexpected-current-document",
                    status="READY",
                    last_validated_at=started,
                    created_at=started,
                    updated_at=started,
                )
            )

        with pytest.raises(IntegrityError):
            session.commit()


@pytest.mark.parametrize(
    "mutation",
    (
        "third_source",
        "duplicate_nas",
        "duplicate_google_drive",
        "google_name",
        "google_missing_credential",
        "google_credential_type",
        "google_credential_status",
        "google_health",
        "google_freshness",
        "google_generation",
        "google_cursor",
        "google_scope",
        "google_scope_ref_url",
        "google_scope_ref_space",
        "google_scope_ref_long",
        "google_scope_ref_empty",
        "google_item_count",
        "google_item_status",
        "google_item_mime",
        "google_document_lifecycle",
        "google_document_active_version",
        "google_mapping_generation",
        "google_mapping_dataset",
        "google_missing_evidence",
        "google_missing_acl",
    ),
)
def test_nas_and_google_drive_product_graph_deviation_fails_closed_before_identity_creation(
    mutation: str,
) -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 11, 1, 30, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        survivor = _seed_nas_product_survivor(
            session,
            tenant=tenant,
            created_at=started,
        )
        google_source = _seed_google_drive_component(
            session,
            tenant=tenant,
            knowledge_base=survivor,
            created_at=started,
        )
        session.flush()
        nas_source = session.scalar(
            select(KnowledgeSource).where(
                KnowledgeSource.tenant_id == tenant.tenant_id,
                KnowledgeSource.source_type == "NAS_SMB",
            )
        )
        google_state = session.scalar(
            select(KnowledgeSourceSyncState).where(
                KnowledgeSourceSyncState.source_id == google_source.source_id
            )
        )
        google_item = session.scalar(
            select(KnowledgeSourceItem).where(
                KnowledgeSourceItem.source_id == google_source.source_id
            )
        )
        google_document = session.scalar(
            select(Document).where(Document.source_id == google_source.source_id)
        )
        assert nas_source is not None
        assert google_state is not None
        assert google_item is not None
        assert google_document is not None
        google_mapping = session.scalar(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.document_id == google_document.document_id,
                KnowledgeRuntimeMapping.document_version_id
                == google_document.active_document_version_id,
            )
        )
        assert google_mapping is not None

        if mutation in {"third_source", "duplicate_nas", "duplicate_google_drive"}:
            template = {
                "third_source": google_source,
                "duplicate_nas": nas_source,
                "duplicate_google_drive": google_source,
            }[mutation]
            session.add(
                KnowledgeSource(
                    tenant_id=tenant.tenant_id,
                    knowledge_base_id=survivor.knowledge_base_id,
                    source_type=(
                        "NAS_SMB" if mutation == "third_source" else template.source_type
                    ),
                    source_name=(
                        "Unexpected Source"
                        if mutation == "third_source"
                        else template.source_name
                    ),
                    credential_ref=template.credential_ref,
                    health_status="HEALTHY",
                    freshness_status="CURRENT",
                    created_at=started,
                    updated_at=started,
                )
            )
        elif mutation == "google_name":
            google_source.source_name = "Drive"
        elif mutation == "google_missing_credential":
            google_source.credential_ref = str(uuid4())
        elif mutation in {"google_credential_type", "google_credential_status"}:
            values = (
                {"secret_type": "DIFY_DATASET_SERVICE_TOKEN"}
                if mutation == "google_credential_type"
                else {"status": "RETIRED"}
            )
            session.execute(
                update(secret_records)
                .where(secret_records.c.secret_id == google_source.credential_ref)
                .values(**values)
            )
        elif mutation == "google_health":
            google_source.health_status = "ERROR"
        elif mutation == "google_freshness":
            google_source.freshness_status = "STALE"
        elif mutation == "google_generation":
            google_state.sync_generation = 4
        elif mutation == "google_cursor":
            google_state.change_cursor = ""
        elif mutation == "google_scope":
            google_state.scope_kind = "SMB_SHARE"
        elif mutation == "google_scope_ref_url":
            google_state.scope_ref = "https://drive.google.com/folder"
        elif mutation == "google_scope_ref_space":
            google_state.scope_ref = "drive folder/1"
        elif mutation == "google_scope_ref_long":
            google_state.scope_ref = "a" * 256
        elif mutation == "google_scope_ref_empty":
            google_state.scope_ref = ""
        elif mutation == "google_item_count":
            session.delete(google_item)
        elif mutation == "google_item_status":
            google_item.status = "DELETED"
        elif mutation == "google_item_mime":
            google_item.mime_type = "text/plain"
        elif mutation == "google_document_lifecycle":
            google_document.lifecycle_status = "DELETED"
        elif mutation == "google_document_active_version":
            google_document.active_document_version_id = None
        elif mutation == "google_mapping_generation":
            google_mapping.runtime_generation_id = "wrong-generation"
        elif mutation == "google_mapping_dataset":
            google_mapping.runtime_dataset_id = str(uuid4())
        elif mutation == "google_missing_evidence":
            session.execute(
                delete(CitationEvidenceMapping).where(
                    CitationEvidenceMapping.runtime_mapping_id
                    == google_mapping.mapping_id
                )
            )
        else:
            session.execute(
                delete(KnowledgeAclEntry).where(
                    KnowledgeAclEntry.document_id == google_document.document_id
                )
            )

        def canonical_identity_count() -> int:
            return int(
                session.scalar(
                    select(func.count())
                    .select_from(User)
                    .where(
                        User.primary_display_name.in_(
                            (
                                runner._CANONICAL_UPLOADER_NAME,
                                runner._CANONICAL_DENIED_NAME,
                            )
                        )
                    )
                )
            )

        if mutation == "google_scope_ref_long":
            # PostgreSQL rejects >255 bytes before persistence. Keep autoflush
            # disabled to exercise the resolver's independent contract guard.
            with session.no_autoflush:
                identity_count_before = canonical_identity_count()
                with pytest.raises(
                    runner.ProductSmokeError,
                    match="DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS",
                ):
                    runner._resolve_demo_upload_fixture(
                        session,
                        tenant_id=tenant.tenant_id,
                    )
        else:
            session.commit()
            identity_count_before = canonical_identity_count()
            with pytest.raises(
                runner.ProductSmokeError,
                match="DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS",
            ):
                runner._resolve_demo_upload_fixture(
                    session,
                    tenant_id=tenant.tenant_id,
                )
        session.rollback()

        assert canonical_identity_count() == identity_count_before


@pytest.mark.parametrize("binding_history", (False, True))
def test_nas_and_google_drive_product_survivor_is_never_a_remediation_authority(
    binding_history: bool,
) -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 11, 2, 0, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        survivor = _seed_nas_product_survivor(
            session,
            tenant=tenant,
            created_at=started,
        )
        google_source = _seed_google_drive_component(
            session,
            tenant=tenant,
            knowledge_base=survivor,
            created_at=started,
        )
        if binding_history:
            _seed_combined_binding_history(
                session,
                tenant=tenant,
                knowledge_base=survivor,
                google_source=google_source,
                created_at=started,
            )
        session.commit()
        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )
        candidate = inventory.product_survivor_candidates[0]
        binding = session.get(KnowledgeRuntimeBinding, candidate.binding_id)
        assert binding is not None
        validation = runner._FixtureSurvivorValidation(
            inventory=inventory,
            knowledge_base_id=candidate.knowledge_base_id,
            survivor_kind=candidate.kind,
            survivor_fingerprint=candidate.ownership_fingerprint,
            survivor_fingerprint_sha256=runner._fingerprint_sha256(
                candidate.ownership_fingerprint
            ),
            binding_id=binding.binding_id,
            credential_ref=binding.credential_ref,
            runtime_generation_id=binding.runtime_generation_id,
            runtime_dataset_id=binding.runtime_dataset_id,
            retiring_dataset_probes=(),
            retiring_dataset_probe_sha256=None,
        )

        with pytest.raises(
            runner.ProductSmokeError,
            match="DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS",
        ):
            runner._remediate_fixture_roots(
                session,
                tenant_id=tenant.tenant_id,
                validation=validation,
            )
        session.rollback()

        assert session.get(KnowledgeBase, survivor.knowledge_base_id).status == "ACTIVE"
        assert session.get(KnowledgeRuntimeBinding, binding.binding_id).status == "ACTIVE"
        assert session.scalar(
            select(func.count())
            .select_from(KnowledgeSource)
            .where(KnowledgeSource.tenant_id == tenant.tenant_id)
        ) == 2


def test_source_bound_survivor_graph_drift_after_validation_blocks_mutation() -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 7, 7, 0, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        survivor = _seed_nas_product_survivor(
            session,
            tenant=tenant,
            created_at=started,
        )
        legacy_roots = [
            _seed_legacy_root(
                session,
                tenant=tenant,
                suffix=1788701966761800000 + index,
                created_at=started + timedelta(minutes=index + 1),
            )
            for index in range(8)
        ]
        session.commit()
        validation = _metadata_validation(
            session,
            runner,
            tenant_id=tenant.tenant_id,
        )
        source_document = session.scalar(
            select(Document).where(
                Document.knowledge_base_id == survivor.knowledge_base_id,
                Document.source_id.is_not(None),
                Document.lifecycle_status == "ACTIVE",
            )
        )
        assert source_document is not None
        source_document.title = "changed-after-runtime-probe.pdf"
        session.commit()

        with pytest.raises(
            runner.ProductSmokeError,
            match="DEMO_UPLOAD_FIXTURE_STATE_DRIFTED",
        ):
            runner._remediate_fixture_roots(
                session,
                tenant_id=tenant.tenant_id,
                validation=validation,
            )
        session.rollback()

        assert session.get(KnowledgeBase, survivor.knowledge_base_id).status == "ACTIVE"
        assert all(
            session.get(KnowledgeBase, root.knowledge_base_id).status == "ACTIVE"
            for root in legacy_roots
        )


def test_source_bound_survivor_requires_exact_one_plus_eight_precondition() -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 7, 8, 0, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        survivor = _seed_nas_product_survivor(
            session,
            tenant=tenant,
            created_at=started,
        )
        legacy_roots = [
            _seed_legacy_root(
                session,
                tenant=tenant,
                suffix=1788701966761900000 + index,
                created_at=started + timedelta(minutes=index + 1),
            )
            for index in range(7)
        ]
        session.commit()

        with pytest.raises(
            runner.ProductSmokeError,
            match="DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS",
        ):
            runner._remediate_fixture_roots(
                session,
                tenant_id=tenant.tenant_id,
                validation=_metadata_validation(
                    session,
                    runner,
                    tenant_id=tenant.tenant_id,
                ),
            )
        session.rollback()

        assert session.get(KnowledgeBase, survivor.knowledge_base_id).status == "ACTIVE"
        assert all(
            session.get(KnowledgeBase, root.knowledge_base_id).status == "ACTIVE"
            for root in legacy_roots
        )


def test_exact_historical_product_smoke_root_is_owned(tmp_path: Path) -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        historical = _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=now,
            file_store=file_store,
        )
        session.commit()

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
            file_store=file_store,
        )

        assert inventory.active_kb_count == 1
        assert inventory.unowned_active_count == 0
        assert len(inventory.legacy_owned_candidates) == 1
        assert (
            inventory.legacy_owned_candidates[0].knowledge_base_id
            == historical.knowledge_base_id
        )
        assert inventory.legacy_owned_candidates[0].kind == "LEGACY_PRODUCT_MANUAL_UPLOAD_V1"


@pytest.mark.parametrize(
    "timestamp",
    (
        (2026, 9, 4, 17, 46, 32),
        (2026, 9, 4, 17, 46, 34),
    ),
)
def test_historical_product_smoke_v0_semantic_zip_is_owned_across_timestamps(
    timestamp: tuple[int, int, int, int, int, int],
    tmp_path: Path,
) -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")
    original = _historical_product_smoke_v0_fixture(
        runner,
        timestamp=timestamp,
    )

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=now,
            file_store=file_store,
            original=original,
        )
        session.commit()

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
            file_store=file_store,
        )

        assert inventory.unowned_active_count == 0
        assert len(inventory.legacy_owned_candidates) == 1
        proof = inventory.legacy_owned_candidates[0].historical_original_proof
        assert proof is not None
        assert proof.profile == "LEGACY_PRODUCT_MANUAL_UPLOAD_ORIGINAL_V0"
        assert proof.size_bytes == len(original)
        assert proof.sha256 == hashlib.sha256(original).hexdigest()


@pytest.mark.parametrize("mutation", ("extra_member", "xml_drift", "corrupt", "missing"))
def test_historical_product_smoke_v0_original_deviation_is_not_owned(
    mutation: str,
    tmp_path: Path,
) -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")
    parts = dict(runner._HISTORICAL_PRODUCT_SMOKE_V0_PARTS)
    if mutation == "extra_member":
        parts["word/customer.xml"] = "<customer/>"
        original = _historical_product_smoke_v0_fixture(
            runner,
            timestamp=(2026, 9, 4, 17, 46, 32),
            parts=parts,
        )
    elif mutation == "xml_drift":
        parts["word/document.xml"] = parts["word/document.xml"].replace(
            "three years",
            "customer data",
        )
        original = _historical_product_smoke_v0_fixture(
            runner,
            timestamp=(2026, 9, 4, 17, 46, 32),
            parts=parts,
        )
    elif mutation == "corrupt":
        original = b"not-a-docx-archive"
    else:
        original = _historical_product_smoke_v0_fixture(
            runner,
            timestamp=(2026, 9, 4, 17, 46, 32),
        )

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=now,
            file_store=file_store,
            original=original,
        )
        upload = session.scalar(select(UploadedFile))
        assert upload is not None
        if mutation == "missing":
            file_store.delete(upload.storage_key)
        session.commit()

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
            file_store=file_store,
        )

        assert inventory.legacy_owned_candidates == ()
        assert inventory.unowned_active_count == 1


def test_historical_product_smoke_deviation_is_not_owned(tmp_path: Path) -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=now,
            file_store=file_store,
        )
        upload = session.scalar(select(UploadedFile))
        assert upload is not None
        upload.original_filename = "customer-document.docx"
        session.commit()

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
            file_store=file_store,
        )

        assert inventory.active_kb_count == 1
        assert inventory.legacy_owned_candidates == ()
        assert inventory.unowned_active_count == 1


@pytest.mark.parametrize(
    "mutation",
    (
        "missing",
        "extra",
        "wrong_membership",
        "wrong_created_by",
        "wrong_subject_type",
        "revoked",
    ),
)
def test_historical_product_smoke_acl_deviation_fails_closed(
    mutation: str,
    tmp_path: Path,
) -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        historical = _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=now,
            file_store=file_store,
        )
        document = session.scalar(
            select(Document).where(
                Document.knowledge_base_id == historical.knowledge_base_id
            )
        )
        assert document is not None
        acl = session.scalar(
            select(KnowledgeAclEntry).where(
                KnowledgeAclEntry.document_id == document.document_id
            )
        )
        assert acl is not None
        other_membership = session.scalar(
            select(TenantMembership).where(
                TenantMembership.tenant_id == tenant.tenant_id,
                TenantMembership.membership_id != document.created_by_membership_id,
            )
        )
        assert other_membership is not None
        if mutation == "missing":
            session.delete(acl)
        elif mutation == "extra":
            session.add(
                KnowledgeAclEntry(
                    tenant_id=tenant.tenant_id,
                    knowledge_base_id=historical.knowledge_base_id,
                    document_id=document.document_id,
                    subject_type="MEMBERSHIP",
                    membership_id=document.created_by_membership_id,
                    status="ACTIVE",
                    created_by_membership_id=document.created_by_membership_id,
                )
            )
        elif mutation == "wrong_membership":
            acl.membership_id = other_membership.membership_id
        elif mutation == "wrong_created_by":
            acl.created_by_membership_id = other_membership.membership_id
        elif mutation == "wrong_subject_type":
            acl.subject_type = "TENANT"
            acl.membership_id = None
        elif mutation == "revoked":
            acl.status = "REVOKED"
            acl.revoked_at = now
        session.commit()

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
            file_store=file_store,
        )
        assert inventory.legacy_owned_candidates == ()
        assert inventory.unowned_active_count == 1
        validation = runner._FixtureSurvivorValidation(
            inventory=inventory,
            knowledge_base_id=uuid4(),
            survivor_kind="UNOWNED",
            survivor_fingerprint=("UNOWNED",),
            survivor_fingerprint_sha256=runner._fingerprint_sha256(("UNOWNED",)),
            binding_id=uuid4(),
            credential_ref=uuid4(),
            runtime_generation_id="unowned",
            runtime_dataset_id="unowned",
        )
        with pytest.raises(
            runner.ProductSmokeError,
            match="DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS",
        ):
            runner._remediate_fixture_roots(
                session,
                tenant_id=tenant.tenant_id,
                validation=validation,
            )
        session.rollback()
        assert session.get(KnowledgeBase, historical.knowledge_base_id).status == "ACTIVE"
        assert session.get(Document, document.document_id).lifecycle_status == "ACTIVE"


@pytest.mark.parametrize(
    "mutation",
    ("mime_type", "size_bytes", "upload_sha256", "version_content_hash"),
)
def test_historical_product_smoke_original_deviation_is_not_owned(
    mutation: str,
    tmp_path: Path,
) -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=now,
            file_store=file_store,
        )
        upload = session.scalar(select(UploadedFile))
        version = session.scalar(select(DocumentVersion))
        assert upload is not None
        assert version is not None
        if mutation == "mime_type":
            upload.mime_type = "text/plain"
        elif mutation == "size_bytes":
            upload.size_bytes += 1
        elif mutation == "upload_sha256":
            upload.sha256 = "e" * 64
        elif mutation == "version_content_hash":
            version.content_hash = "e" * 64
        session.commit()

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
            file_store=file_store,
        )
        assert inventory.legacy_owned_candidates == ()
        assert inventory.unowned_active_count == 1


def test_legacy_four_format_version_deviation_is_not_owned() -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788701966761505190,
            created_at=now,
        )
        version = session.scalar(select(DocumentVersion))
        assert version is not None
        version.readiness_status = "FAILED"
        session.commit()

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )

        assert inventory.active_kb_count == 1
        assert inventory.legacy_owned_candidates == ()
        assert inventory.unowned_active_count == 1


def test_exact_legacy_four_format_pdf_conversion_failure_is_owned() -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        root = _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788662997262943336,
            created_at=now,
            pdf_conversion_failed=True,
        )
        session.commit()

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )

        assert inventory.unowned_active_count == 0
        assert len(inventory.legacy_owned_candidates) == 1
        assert inventory.legacy_owned_candidates[0].knowledge_base_id == root.knowledge_base_id
        assert (
            inventory.legacy_owned_candidates[0].kind
            == "LEGACY_FOUR_FORMAT_V1_PDF_CONVERSION_FAILED"
        )


@pytest.mark.parametrize(
    "mutation",
    (
        "wrong_error",
        "failed_runtime_document",
        "multiple_failed",
        "failed_non_pdf",
        "extra_pdf_v2",
        "nonterminal_document",
        "nonterminal_upload",
        "nonterminal_mapping",
        "ready_missing_runtime_document",
    ),
)
def test_legacy_four_format_pdf_conversion_failure_deviation_is_not_owned(
    mutation: str,
) -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788662997262943336,
            created_at=now,
            pdf_conversion_failed=mutation != "extra_pdf_v2",
        )
        pdf_document = session.scalar(
            select(Document).where(Document.title == "Demo PDF Evidence")
        )
        docx_document = session.scalar(
            select(Document).where(Document.title == "Demo DOCX Evidence")
        )
        assert pdf_document is not None
        assert docx_document is not None
        pdf_version = session.scalar(
            select(DocumentVersion).where(
                DocumentVersion.document_id == pdf_document.document_id,
                DocumentVersion.version_number == 1,
            )
        )
        docx_version = session.scalar(
            select(DocumentVersion).where(
                DocumentVersion.document_id == docx_document.document_id
            )
        )
        assert pdf_version is not None
        assert docx_version is not None
        pdf_mapping = session.scalar(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.document_version_id
                == pdf_version.document_version_id
            )
        )
        docx_mapping = session.scalar(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.document_version_id
                == docx_version.document_version_id
            )
        )
        docx_upload = session.scalar(
            select(UploadedFile).where(
                UploadedFile.document_version_id == docx_version.document_version_id
            )
        )
        assert pdf_mapping is not None
        assert docx_mapping is not None
        assert docx_upload is not None
        if mutation == "wrong_error":
            pdf_mapping.last_error = "RUNTIME:UNAVAILABLE"
        elif mutation == "failed_runtime_document":
            pdf_mapping.runtime_document_id = "unexpected-document"
        elif mutation == "multiple_failed":
            docx_version.readiness_status = "FAILED"
            docx_mapping.last_error = "NORMALIZER:CONVERSION_FAILED"
            docx_mapping.runtime_document_id = None
        elif mutation == "failed_non_pdf":
            pdf_version.readiness_status = "READY"
            pdf_mapping.last_error = None
            pdf_mapping.runtime_document_id = "pdf-document"
            docx_version.readiness_status = "FAILED"
            docx_mapping.last_error = "NORMALIZER:CONVERSION_FAILED"
            docx_mapping.runtime_document_id = None
        elif mutation == "extra_pdf_v2":
            pdf_version.readiness_status = "FAILED"
            pdf_mapping.last_error = "NORMALIZER:CONVERSION_FAILED"
            pdf_mapping.runtime_document_id = None
        elif mutation == "nonterminal_document":
            docx_document.lifecycle_status = "ACTIVE"
        elif mutation == "nonterminal_upload":
            docx_upload.deleted_at = None
        elif mutation == "nonterminal_mapping":
            docx_mapping.status = "READY"
        elif mutation == "ready_missing_runtime_document":
            docx_mapping.runtime_document_id = None
        session.commit()

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )

        assert inventory.legacy_owned_candidates == ()
        assert inventory.unowned_active_count == 1


def test_historical_active_root_requires_formal_cleanup_before_root_retirement(
    tmp_path: Path,
) -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 7, 1, 30, tzinfo=timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        historical = _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=started,
            file_store=file_store,
        )
        _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788701966761505200,
            created_at=started + timedelta(seconds=1),
        )
        session.commit()
        validation = _metadata_validation(
            session,
            runner,
            tenant_id=tenant.tenant_id,
            file_store=file_store,
        )

        with pytest.raises(
            runner.ProductSmokeError,
            match="DEMO_UPLOAD_FIXTURE_HISTORICAL_CLEANUP_REQUIRED",
        ):
            runner._remediate_fixture_roots(
                session,
                tenant_id=tenant.tenant_id,
                validation=validation,
                file_store=file_store,
            )
        session.rollback()

        targets = runner._historical_fixture_cleanup_targets(
            session,
            tenant_id=tenant.tenant_id,
            validation=validation,
            file_store=file_store,
        )
        assert len(targets) == 1
        assert targets[0].knowledge_base_id == historical.knowledge_base_id
        assert session.get(KnowledgeBase, historical.knowledge_base_id).status == "ACTIVE"


def test_historical_cleanup_revalidates_fingerprint_immediately_before_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        historical = _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=now,
            file_store=file_store,
        )
        _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788701966761505210,
            created_at=now + timedelta(seconds=1),
        )
        session.commit()
        validation = _metadata_validation(
            session,
            runner,
            tenant_id=tenant.tenant_id,
            file_store=file_store,
        )
        targets = runner._historical_fixture_cleanup_targets(
            session,
            tenant_id=tenant.tenant_id,
            validation=validation,
            file_store=file_store,
        )
        assert len(targets) == 1
        target_tenant_id = tenant.tenant_id
        acl = session.scalar(
            select(KnowledgeAclEntry).where(
                KnowledgeAclEntry.knowledge_base_id == historical.knowledge_base_id
            )
        )
        assert acl is not None
        acl.status = "REVOKED"
        acl.revoked_at = now + timedelta(minutes=1)
        session.commit()

    def unexpected_cleanup(*args, **kwargs):
        del args, kwargs
        raise AssertionError("cleanup must not be requested after ownership drift")

    monkeypatch.setattr(
        runner.ManualUploadCleanupService,
        "request",
        unexpected_cleanup,
    )
    with pytest.raises(
        runner.ProductSmokeError,
        match="DEMO_UPLOAD_FIXTURE_STATE_DRIFTED",
    ):
        runner._request_historical_fixture_cleanup(
            lambda: Session(ENGINE),
            tenant_id=target_tenant_id,
            target=targets[0],
            file_store=file_store,
        )

    with Session(ENGINE) as session:
        document = session.get(Document, targets[0].document_id)
        assert document is not None
        assert document.lifecycle_status == "ACTIVE"


def test_historical_cleanup_commits_formal_request_before_wait(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=now,
            file_store=file_store,
        )
        session.commit()
        validation = _metadata_validation(
            session,
            runner,
            tenant_id=tenant.tenant_id,
            file_store=file_store,
        )
        target = runner._historical_fixture_cleanup_targets(
            session,
            tenant_id=tenant.tenant_id,
            validation=validation,
            file_store=file_store,
        )[0]
        target_tenant_id = tenant.tenant_id

    def fake_request(db, **kwargs):
        del kwargs
        document = db.get(Document, target.document_id)
        assert document is not None
        document.lifecycle_status = "DELETING"
        document.active_document_version_id = None
        return SimpleNamespace(status="DELETING")

    wait_calls = []
    monkeypatch.setattr(runner.ManualUploadCleanupService, "request", fake_request)
    monkeypatch.setattr(
        runner,
        "_wait_until_deleted",
        lambda *args, **kwargs: wait_calls.append((args, kwargs)),
    )
    runner._request_historical_fixture_cleanup(
        lambda: Session(ENGINE),
        tenant_id=target_tenant_id,
        target=target,
        file_store=file_store,
    )

    with Session(ENGINE) as session:
        document = session.get(Document, target.document_id)
        assert document is not None
        assert document.lifecycle_status == "DELETING"
        assert document.active_document_version_id is None
    assert len(wait_calls) == 1


def test_historical_cleanup_accepts_exact_natural_post_cleanup_transition(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")
    original = _historical_product_smoke_v0_fixture(
        runner,
        timestamp=(2026, 9, 4, 17, 46, 32),
    )

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        historical = _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=now,
            file_store=file_store,
            original=original,
        )
        session.commit()
        validation = _metadata_validation(
            session,
            runner,
            tenant_id=tenant.tenant_id,
            file_store=file_store,
        )
        target = runner._historical_fixture_cleanup_targets(
            session,
            tenant_id=tenant.tenant_id,
            validation=validation,
            file_store=file_store,
        )[0]
        target_tenant_id = tenant.tenant_id
        document = session.get(Document, target.document_id)
        assert document is not None
        upload = session.scalar(
            select(UploadedFile).where(
                UploadedFile.document_id == target.document_id
            )
        )
        mapping = session.scalar(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.document_id == target.document_id
            )
        )
        assert upload is not None
        assert mapping is not None
        document.lifecycle_status = "DELETED"
        document.active_document_version_id = None
        upload.deleted_at = now + timedelta(minutes=1)
        mapping.status = "RETIRED"
        file_store.delete(upload.storage_key)
        session.commit()

    def unexpected_cleanup(*args, **kwargs):
        del args, kwargs
        raise AssertionError("exact post-cleanup transition must not enqueue again")

    wait_calls = []
    monkeypatch.setattr(
        runner.ManualUploadCleanupService,
        "request",
        unexpected_cleanup,
    )
    monkeypatch.setattr(
        runner,
        "_wait_until_deleted",
        lambda *args, **kwargs: wait_calls.append((args, kwargs)),
    )
    runner._request_historical_fixture_cleanup(
        lambda: Session(ENGINE),
        tenant_id=target_tenant_id,
        target=target,
        file_store=file_store,
    )

    assert len(wait_calls) == 1
    with Session(ENGINE) as session:
        document = session.get(Document, target.document_id)
        assert document is not None
        assert document.lifecycle_status == "DELETED"


def _cleanup_events(
    session: Session, tenant_id: UUID, document_id: UUID, event_type: str,
) -> list[Event]:
    return list(session.scalars(select(Event).where(
        Event.tenant_id == tenant_id,
        Event.resource_type == "document",
        Event.resource_id == str(document_id),
        Event.event_type == event_type,
    )))


@pytest.fixture
def authorize_initial_fixture_deletion(monkeypatch: pytest.MonkeyPatch):
    """Use local signed login proof to place one fixture in authorized DELETING."""
    issuer = "https://fixture-cleanup.example.invalid/realms/aibox"
    settings = SimpleNamespace(
        keycloak_issuer=issuer,
        keycloak_audience="fixture-cleanup-web",
        keycloak_jwks_url=f"{issuer}/protocol/openid-connect/certs",
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    jwk.update(kid="fixture-cleanup", use="sig")
    jwks = jwt.PyJWKClient(settings.keycloak_jwks_url)
    # Replace JWKS transport only. Key selection and JWT verification stay real.
    monkeypatch.setattr(jwks, "fetch_data", lambda: {"keys": [jwk]})
    monkeypatch.setattr(auth, "get_jwks_client", lambda url: jwks)
    monkeypatch.setattr(auth, "get_settings", lambda: settings)

    def authorize(runner, *, tenant_id: UUID, document_id: UUID) -> UUID:
        subject = str(uuid4())

        def bearer(signing_key, signed_at: int) -> str:
            claims = {
                "iss": issuer,
                "aud": settings.keycloak_audience,
                "sub": subject,
                "auth_time": signed_at,
                "iat": signed_at,
                "exp": signed_at + 60,
            }
            token = jwt.encode(
                claims, signing_key, algorithm="RS256", headers={"kid": jwk["kid"]},
            )
            return f"Bearer {token}"

        dispatcher = runner._CapturedDocumentCleanupDispatcher(tenant_id, document_id)
        with Session(ENGINE) as session:
            document = session.get(Document, document_id)
            assert document is not None
            creator = session.get(TenantMembership, document.created_by_membership_id)
            assert creator is not None
            session.add(IdentityLink(
                user_id=creator.user_id, provider="KEYCLOAK", issuer=issuer,
                provider_subject=subject,
            ))
            session.commit()
            target = dict(
                knowledge_base_id=document.knowledge_base_id, document_id=document_id,
                dispatcher=dispatcher,
            )
            deployment_mode = "CUSTOMER_OWNED_CLOUD_PRIVATE"
            identity = auth.authenticate_external_identity(bearer(key, int(time.time())))
            context = IdentityContextService.resolve(session, identity, deployment_mode)
            assert context.tenant.tenant_id == tenant_id
            assert context.user.user_id == creator.user_id
            assert context.membership.membership_id == creator.membership_id
            with pytest.raises(DocumentCleanupReauthenticationRequired) as challenge:
                runner.ManualUploadCleanupService.request(session, context=context, **target)
            assert dispatcher.payload is None
            intent_id = challenge.value.intent_id
            intent = session.get(Event, intent_id)
            assert intent is not None
            intent_time = intent.occurred_at.timestamp()

            # auth_time must follow the event and iat cannot be in the verifier's future.
            time.sleep(max(0, int(intent_time) + 1 - time.time()))
            signed_at = int(time.time())
            wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            with pytest.raises(HTTPException) as invalid_signature:
                auth.authenticate_external_identity(bearer(wrong_key, signed_at))
            assert invalid_signature.value.status_code == 401

            identity = auth.authenticate_external_identity(bearer(key, signed_at))
            assert intent_time < identity.auth_time == identity.issued_at == signed_at
            context = IdentityContextService.resolve(session, identity, deployment_mode)
            result = runner.ManualUploadCleanupService.request(
                session, context=context, reauth_intent_id=str(intent_id), **target,
            )
            assert (result.status, result.trace_id) == ("DELETING", str(intent_id))
            assert dispatcher.payload == DocumentCleanupJobPayload(
                tenant_id=tenant_id, document_id=document_id,
            )

        with Session(ENGINE) as session:
            document = session.get(Document, document_id)
            assert document is not None and document.lifecycle_status == "DELETING"
            assert document.active_document_version_id is None
            (event,) = _cleanup_events(session, tenant_id, document_id, "document.cleanup_requested")
            assert event.payload["reauth_intent_id"] == event.trace_id == str(intent_id)
        return intent_id

    return authorize


def test_historical_cleanup_uses_only_survivor_workspace_credential(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    authorize_initial_fixture_deletion,
) -> None:
    """Resume authorized DELETING using the survivor workspace credential."""
    runner = _load_runner()
    started = datetime(2026, 9, 7, 3, 0, tzinfo=timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        historical = _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=started,
            file_store=file_store,
        )
        survivor = _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788701966761505600,
            created_at=started + timedelta(seconds=1),
        )
        session.commit()
        tenant_id = tenant.tenant_id
        historical_document = session.scalar(
            select(Document).where(
                Document.knowledge_base_id == historical.knowledge_base_id
            )
        )
        historical_mapping = session.scalar(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.knowledge_base_id
                == historical.knowledge_base_id
            )
        )
        bindings = tuple(
            session.scalars(
                select(KnowledgeRuntimeBinding)
                .where(KnowledgeRuntimeBinding.tenant_id == tenant_id)
                .order_by(KnowledgeRuntimeBinding.created_at)
            )
        )
        assert historical_document is not None
        assert historical_mapping is not None
        historical_document_id = historical_document.document_id
        upload = session.scalar(select(UploadedFile).where(
            UploadedFile.document_id == historical_document_id,
        ))
        assert upload is not None
        storage_key = upload.storage_key
        historical_runtime_document_id = historical_mapping.runtime_document_id
        original_binding_credentials = {
            binding.binding_id: binding.credential_ref for binding in bindings
        }
        binding_by_dataset = {
            binding.runtime_dataset_id: binding for binding in bindings
        }
        survivor_binding = next(
            binding
            for binding in bindings
            if binding.knowledge_base_id == survivor.knowledge_base_id
        )

    secret_reads = []
    remote_calls = []

    class SurvivorOnlySecretStore:
        def read(self, db, requested_tenant_id, secret_id):
            secret_reads.append((requested_tenant_id, secret_id))
            if secret_id != survivor_binding.credential_ref:
                raise AssertionError("retiring credential plaintext must not be read")
            return "survivor-workspace-token"

    def fake_request(self, method, path, json_body=None, *, query=None):
        del self
        remote_calls.append((method, path, json_body, query))
        dataset_id = path.split("/")[3]
        binding = binding_by_dataset[dataset_id]
        if method == "DELETE":
            return {}
        return {
            "id": dataset_id,
            "name": runner.DifyRuntimeBootstrapAdapter.dataset_name(
                binding.knowledge_base_id,
                binding.runtime_generation_id,
            ),
            "provider": "vendor",
            "permission": "only_me",
            "indexing_technique": "economy",
        }

    monkeypatch.setattr(runner.UrllibJsonTransport, "request", fake_request)
    secret_store = SurvivorOnlySecretStore()
    intent_id = authorize_initial_fixture_deletion(
        runner, tenant_id=tenant_id, document_id=historical_document_id,
    )
    # Capture the target fingerprint after the committed transition to DELETING.
    with Session(ENGINE) as session:
        validation = runner._validate_fixture_survivor(
            session,
            tenant_id=tenant_id,
            secret_store=secret_store,
            base_url="http://api:5001",
            file_store=file_store,
        )
        target = runner._historical_fixture_cleanup_targets(
            session,
            tenant_id=tenant_id,
            validation=validation,
            file_store=file_store,
        )[0]

    runner._request_historical_fixture_cleanup(
        lambda: Session(ENGINE),
        tenant_id=tenant_id,
        target=target,
        file_store=file_store,
        workspace_validation=validation,
        secret_store=secret_store,
        dify_base_url="http://api:5001",
    )

    assert {secret_id for _tenant_id, secret_id in secret_reads} == {
        survivor_binding.credential_ref
    }
    assert [call for call in remote_calls if call[0] == "DELETE"] == [
        ("DELETE", f"/v1/datasets/{bindings[0].runtime_dataset_id}/documents/"
         f"{historical_runtime_document_id}", None, None),
    ]
    assert not (file_store.root / storage_key).exists()
    with Session(ENGINE) as session:
        document = session.get(Document, historical_document_id)
        mapping = session.get(
            KnowledgeRuntimeMapping,
            historical_mapping.mapping_id,
        )
        assert document is not None and document.lifecycle_status == "DELETED"
        assert mapping is not None and mapping.status == "RETIRED"
        (request,) = _cleanup_events(
            session, tenant_id, historical_document_id, "document.cleanup_requested",
        )
        (success,) = _cleanup_events(
            session, tenant_id, historical_document_id, "document.cleanup_succeeded",
        )
        assert request.payload["reauth_intent_id"] == str(intent_id)
        assert request.trace_id == success.trace_id == str(intent_id)
        for binding_id, credential_ref in original_binding_credentials.items():
            assert session.get(KnowledgeRuntimeBinding, binding_id).credential_ref == credential_ref


def test_historical_active_cleanup_without_proof_preserves_fixture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 7, 3, 15, tzinfo=timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")
    original_bytes = runner._docx_fixture(runner._MARKER)
    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        historical = _seed_historical_product_smoke_root(
            session, runner=runner, tenant=tenant, created_at=started,
            file_store=file_store, original=original_bytes,
        )
        _seed_legacy_root(
            session, tenant=tenant, suffix=1788701966761505650,
            created_at=started + timedelta(seconds=1),
        )
        session.commit()
        tenant_id = tenant.tenant_id
        validation = _metadata_validation(session, runner, tenant_id=tenant_id, file_store=file_store)
        (target,) = runner._historical_fixture_cleanup_targets(
            session, tenant_id=tenant_id, validation=validation, file_store=file_store,
        )
        assert target.knowledge_base_id == historical.knowledge_base_id
        document = session.get(Document, target.document_id)
        assert document is not None and document.lifecycle_status == "ACTIVE"
        active_version_id = document.active_document_version_id
        assert active_version_id is not None
        binding = runner._active_dify_binding_and_credential(
            session, tenant_id=tenant_id, knowledge_base_id=target.knowledge_base_id,
        )
        assert binding is not None
        binding_id, credential_ref = binding.binding_id, binding.credential_ref
        dataset_id, generation_id = binding.runtime_dataset_id, binding.runtime_generation_id

    def probe_dataset(self, method, path, json_body=None, *, query=None):
        assert (method, path) == ("GET", f"/v1/datasets/{dataset_id}")
        return {
            "id": dataset_id,
            "name": runner.DifyRuntimeBootstrapAdapter.dataset_name(target.knowledge_base_id, generation_id),
            "provider": "vendor", "permission": "only_me", "indexing_technique": "economy",
        }

    def read_survivor_credential(db, requested_tenant_id, secret_id):
        assert (requested_tenant_id, secret_id) == (tenant_id, validation.credential_ref)
        return "survivor-workspace-token"

    def unexpected_cleanup(*args, **kwargs):
        pytest.fail("A cleanup request missing reauthentication must not dispatch or process a job")

    monkeypatch.setattr(runner.UrllibJsonTransport, "request", probe_dataset)
    monkeypatch.setattr(
        runner._CapturedDocumentCleanupDispatcher, "enqueue_document_cleanup", unexpected_cleanup,
    )
    monkeypatch.setattr(
        runner.PgQueuerBackgroundJobDispatcher, "enqueue_document_cleanup", unexpected_cleanup,
    )
    monkeypatch.setattr(runner, "BoundDocumentCleanupJobProcessor", unexpected_cleanup)
    with pytest.raises(DocumentCleanupReauthenticationRequired) as challenge:
        runner._request_historical_fixture_cleanup(
            lambda: Session(ENGINE), tenant_id=tenant_id, target=target, file_store=file_store,
            workspace_validation=validation, secret_store=SimpleNamespace(read=read_survivor_credential),
            dify_base_url="http://api:5001",
        )

    with Session(ENGINE) as session:
        document = session.get(Document, target.document_id)
        assert document is not None and document.lifecycle_status == "ACTIVE"
        assert document.active_document_version_id == active_version_id
        (upload,) = session.scalars(select(UploadedFile).where(
            UploadedFile.document_id == target.document_id,
        ))
        (mapping,) = session.scalars(select(KnowledgeRuntimeMapping).where(
            KnowledgeRuntimeMapping.document_id == target.document_id,
        ))
        assert upload.deleted_at is None and mapping.status == "READY"
        with file_store.open(upload.storage_key) as original:
            assert original.read() == original_bytes
        assert session.get(KnowledgeBase, target.knowledge_base_id).status == "ACTIVE"
        binding = session.get(KnowledgeRuntimeBinding, binding_id)
        assert (binding.status, binding.credential_ref, binding.runtime_dataset_id) == (
            "ACTIVE", credential_ref, dataset_id,
        )
        assert session.scalar(select(secret_records.c.status).where(
            secret_records.c.tenant_id == tenant_id, secret_records.c.secret_id == credential_ref,
        )) == "ACTIVE"
        assert not _cleanup_events(session, tenant_id, target.document_id, "document.cleanup_requested")
        (denial,) = _cleanup_events(session, tenant_id, target.document_id, "document.cleanup_denied")
        assert denial.event_id == challenge.value.intent_id
        assert denial.trace_id == str(challenge.value.intent_id)
        assert (denial.actor_type, denial.actor_id, denial.source) == (
            "USER", target.uploader_user_id, "gateway.manual_upload_cleanup",
        )
        assert denial.payload == {
            "operation": "document_cleanup",
            "result": "DENIED",
            "safe_reason_code": "REAUTHENTICATION_REQUIRED",
            "membership_id": str(target.uploader_membership_id),
            "knowledge_base_id": str(target.knowledge_base_id),
            "document_id": str(target.document_id),
        }


def test_historical_cleanup_target_dataset_failure_precedes_cleanup_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 7, 3, 30, tzinfo=timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        historical = _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=started,
            file_store=file_store,
        )
        survivor = _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788701966761505700,
            created_at=started + timedelta(seconds=1),
        )
        session.commit()
        tenant_id = tenant.tenant_id
        bindings = tuple(
            session.scalars(
                select(KnowledgeRuntimeBinding).where(
                    KnowledgeRuntimeBinding.tenant_id == tenant_id
                )
            )
        )
        binding_by_dataset = {
            binding.runtime_dataset_id: binding for binding in bindings
        }
        historical_binding = next(
            binding
            for binding in bindings
            if binding.knowledge_base_id == historical.knowledge_base_id
        )
        survivor_binding = next(
            binding
            for binding in bindings
            if binding.knowledge_base_id == survivor.knowledge_base_id
        )

    reject_target = False

    class SurvivorOnlySecretStore:
        def read(self, db, requested_tenant_id, secret_id):
            del db, requested_tenant_id
            if secret_id != survivor_binding.credential_ref:
                raise AssertionError("retiring credential plaintext must not be read")
            return "survivor-workspace-token"

    def fake_request(self, method, path, json_body=None, *, query=None):
        del self, json_body, query
        dataset_id = path.split("/")[3]
        if reject_target and dataset_id == historical_binding.runtime_dataset_id:
            raise runner.RuntimeAdapterError(runner.RuntimeAdapterErrorCode.NOT_FOUND)
        binding = binding_by_dataset[dataset_id]
        return {
            "id": dataset_id,
            "name": runner.DifyRuntimeBootstrapAdapter.dataset_name(
                binding.knowledge_base_id,
                binding.runtime_generation_id,
            ),
            "provider": "vendor",
            "permission": "only_me",
            "indexing_technique": "economy",
        }

    monkeypatch.setattr(runner.UrllibJsonTransport, "request", fake_request)
    secret_store = SurvivorOnlySecretStore()
    with Session(ENGINE) as session:
        validation = runner._validate_fixture_survivor(
            session,
            tenant_id=tenant_id,
            secret_store=secret_store,
            base_url="http://api:5001",
            file_store=file_store,
        )
        target = runner._historical_fixture_cleanup_targets(
            session,
            tenant_id=tenant_id,
            validation=validation,
            file_store=file_store,
        )[0]

    reject_target = True
    with pytest.raises(
        runner.ProductSmokeError,
        match="DEMO_UPLOAD_FIXTURE_RUNTIME_DATASET_UNAVAILABLE",
    ):
        runner._request_historical_fixture_cleanup(
            lambda: Session(ENGINE),
            tenant_id=tenant_id,
            target=target,
            file_store=file_store,
            workspace_validation=validation,
            secret_store=secret_store,
            dify_base_url="http://api:5001",
        )

    with Session(ENGINE) as session:
        document = session.get(Document, target.document_id)
        assert document is not None and document.lifecycle_status == "ACTIVE"
        assert session.scalar(
            select(func.count()).select_from(runner.Event).where(
                runner.Event.tenant_id == tenant_id,
                runner.Event.event_type == "document.cleanup_requested",
            )
        ) == 0


@pytest.mark.parametrize("failure_mode", ("binding_drift", "runtime_delete"))
def test_historical_sync_cleanup_failure_stops_before_root_retirement(
    failure_mode: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    authorize_initial_fixture_deletion,
) -> None:
    """A worker failure while resuming authorized DELETING leaves the root active."""
    runner = _load_runner()
    started = datetime(2026, 9, 7, 4, 0, tzinfo=timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        historical = _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=started,
            file_store=file_store,
        )
        survivor = _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788701966761505800,
            created_at=started + timedelta(seconds=1),
        )
        session.commit()
        tenant_id = tenant.tenant_id
        document = session.scalar(
            select(Document).where(
                Document.knowledge_base_id == historical.knowledge_base_id
            )
        )
        upload = session.scalar(
            select(UploadedFile).where(
                UploadedFile.document_id == document.document_id
            )
        )
        bindings = tuple(
            session.scalars(
                select(KnowledgeRuntimeBinding).where(
                    KnowledgeRuntimeBinding.tenant_id == tenant_id
                )
            )
        )
        assert document is not None and upload is not None
        historical_document_id = document.document_id
        storage_key = upload.storage_key
        historical_binding = next(
            binding
            for binding in bindings
            if binding.knowledge_base_id == historical.knowledge_base_id
        )
        survivor_binding = next(
            binding
            for binding in bindings
            if binding.knowledge_base_id == survivor.knowledge_base_id
        )
        original_historical_credential = historical_binding.credential_ref
        mapping = session.scalar(select(KnowledgeRuntimeMapping).where(
            KnowledgeRuntimeMapping.document_id == historical_document_id,
        ))
        assert mapping is not None
        target_runtime_document_path = (
            f"/v1/datasets/{historical_binding.runtime_dataset_id}/documents/{mapping.runtime_document_id}"
        )
        binding_by_dataset = {
            binding.runtime_dataset_id: binding for binding in bindings
        }

    secret_reads = []
    remote_deletes = []

    class SurvivorOnlySecretStore:
        def read(self, db, requested_tenant_id, secret_id):
            del db
            secret_reads.append((requested_tenant_id, secret_id))
            if secret_id != survivor_binding.credential_ref:
                raise AssertionError("retiring credential plaintext must not be read")
            return "survivor-workspace-token"

    def fake_request(self, method, path, json_body=None, *, query=None):
        del self, json_body, query
        dataset_id = path.split("/")[3]
        if method == "DELETE":
            remote_deletes.append(path)
            if failure_mode == "runtime_delete":
                raise runner.RuntimeAdapterError(
                    runner.RuntimeAdapterErrorCode.UNAUTHORIZED
                )
            return {}
        binding = binding_by_dataset[dataset_id]
        return {
            "id": dataset_id,
            "name": runner.DifyRuntimeBootstrapAdapter.dataset_name(
                binding.knowledge_base_id,
                binding.runtime_generation_id,
            ),
            "provider": "vendor",
            "permission": "only_me",
            "indexing_technique": "economy",
        }

    monkeypatch.setattr(runner.UrllibJsonTransport, "request", fake_request)
    secret_store = SurvivorOnlySecretStore()
    intent_id = authorize_initial_fixture_deletion(
        runner, tenant_id=tenant_id, document_id=historical_document_id,
    )
    with Session(ENGINE) as session:
        validation = runner._validate_fixture_survivor(
            session,
            tenant_id=tenant_id,
            secret_store=secret_store,
            base_url="http://api:5001",
            file_store=file_store,
        )
        target = runner._historical_fixture_cleanup_targets(
            session,
            tenant_id=tenant_id,
            validation=validation,
            file_store=file_store,
        )[0]

    if failure_mode == "binding_drift":
        real_processor = runner.BoundDocumentCleanupJobProcessor

        def drifting_processor(**kwargs):
            processor = real_processor(**kwargs)

            class DriftBeforeProcess:
                def process(self, payload):
                    with Session(ENGINE) as session:
                        binding = session.get(
                            KnowledgeRuntimeBinding,
                            historical_binding.binding_id,
                        )
                        assert binding is not None
                        binding.runtime_dataset_id = str(uuid4())
                        session.commit()
                    processor.process(payload)

                def record_terminal_failure(self, payload, code):
                    processor.record_terminal_failure(payload, code)

            return DriftBeforeProcess()

        monkeypatch.setattr(
            runner,
            "BoundDocumentCleanupJobProcessor",
            drifting_processor,
        )

    with pytest.raises(
        runner.ProductSmokeError,
        match="DEMO_UPLOAD_FIXTURE_HISTORICAL_CLEANUP_FAILED",
    ):
        runner._request_historical_fixture_cleanup(
            lambda: Session(ENGINE),
            tenant_id=tenant_id,
            target=target,
            file_store=file_store,
            workspace_validation=validation,
            secret_store=secret_store,
            dify_base_url="http://api:5001",
        )

    assert {secret_id for _tenant_id, secret_id in secret_reads} == {
        survivor_binding.credential_ref
    }
    assert (remote_deletes == []) if failure_mode == "binding_drift" else (
        remote_deletes == [target_runtime_document_path]
    )
    with file_store.open(storage_key) as original:
        assert original.read(1)
    with Session(ENGINE) as session:
        document = session.get(Document, historical_document_id)
        root = session.get(KnowledgeBase, historical.knowledge_base_id)
        binding = session.get(
            KnowledgeRuntimeBinding,
            historical_binding.binding_id,
        )
        assert document is not None and document.lifecycle_status == "DELETING"
        assert root is not None and root.status == "ACTIVE"
        assert binding is not None and binding.status == "ACTIVE"
        assert binding.credential_ref == original_historical_credential
        (request,) = _cleanup_events(
            session, tenant_id, historical_document_id, "document.cleanup_requested",
        )
        (failure,) = _cleanup_events(
            session, tenant_id, historical_document_id, "document.cleanup_failed",
        )
        assert request.payload["reauth_intent_id"] == str(intent_id)
        assert request.trace_id == failure.trace_id == str(intent_id)
        assert session.execute(
            select(secret_records.c.status).where(
                secret_records.c.secret_id == original_historical_credential
            )
        ).scalar_one() == "ACTIVE"


@pytest.mark.parametrize("mutation", ("modify", "remove"))
def test_historical_v0_cleanup_original_drift_blocks_before_enqueue(
    mutation: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")
    original = _historical_product_smoke_v0_fixture(
        runner,
        timestamp=(2026, 9, 4, 17, 46, 32),
    )

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=now,
            file_store=file_store,
            original=original,
        )
        _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788701966761505300,
            created_at=now + timedelta(seconds=1),
        )
        session.commit()
        validation = _metadata_validation(
            session,
            runner,
            tenant_id=tenant.tenant_id,
            file_store=file_store,
        )
        target = runner._historical_fixture_cleanup_targets(
            session,
            tenant_id=tenant.tenant_id,
            validation=validation,
            file_store=file_store,
        )[0]
        target_tenant_id = tenant.tenant_id
        upload = session.scalar(
            select(UploadedFile).where(
                UploadedFile.document_id == target.document_id
            )
        )
        assert upload is not None
        file_store.delete(upload.storage_key)
        if mutation == "modify":
            file_store.store(
                upload.storage_key,
                io.BytesIO(original + b"drift"),
                max_bytes=runner._HISTORICAL_PRODUCT_SMOKE_MAX_BYTES,
            )

    def unexpected_cleanup(*args, **kwargs):
        del args, kwargs
        raise AssertionError("cleanup must not be requested after Original drift")

    monkeypatch.setattr(
        runner.ManualUploadCleanupService,
        "request",
        unexpected_cleanup,
    )
    with pytest.raises(
        runner.ProductSmokeError,
        match="DEMO_UPLOAD_FIXTURE_STATE_DRIFTED",
    ):
        runner._request_historical_fixture_cleanup(
            lambda: Session(ENGINE),
            tenant_id=target_tenant_id,
            target=target,
            file_store=file_store,
        )

    with Session(ENGINE) as session:
        document = session.get(Document, target.document_id)
        assert document is not None
        assert document.lifecycle_status == "ACTIVE"


def test_post_cleanup_historical_v0_without_captured_proof_fails_closed(
    tmp_path: Path,
) -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")
    original = _historical_product_smoke_v0_fixture(
        runner,
        timestamp=(2026, 9, 4, 17, 46, 32),
    )

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        historical = _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=now,
            file_store=file_store,
            original=original,
        )
        document = session.scalar(
            select(Document).where(
                Document.knowledge_base_id == historical.knowledge_base_id
            )
        )
        upload = session.scalar(
            select(UploadedFile).where(
                UploadedFile.document_id == document.document_id
            )
        )
        mapping = session.scalar(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.document_id == document.document_id
            )
        )
        assert document is not None
        assert upload is not None
        assert mapping is not None
        document.lifecycle_status = "DELETED"
        document.active_document_version_id = None
        upload.deleted_at = now + timedelta(minutes=1)
        mapping.status = "RETIRED"
        file_store.delete(upload.storage_key)
        session.commit()

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
            file_store=file_store,
        )

        assert inventory.legacy_owned_candidates == ()
        assert inventory.unowned_active_count == 1


def test_shared_credential_for_complete_retiring_group_is_allowed_and_retired_once() -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 7, 1, 0, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        roots = [
            _seed_legacy_root(
                session,
                tenant=tenant,
                suffix=1788701966761505100 + index,
                created_at=started + timedelta(seconds=index),
            )
            for index in range(3)
        ]
        session.flush()
        retiring_bindings = tuple(
            session.scalars(
                select(KnowledgeRuntimeBinding)
                .where(
                    KnowledgeRuntimeBinding.knowledge_base_id.in_(
                        (roots[0].knowledge_base_id, roots[1].knowledge_base_id)
                    )
                )
                .order_by(KnowledgeRuntimeBinding.created_at)
            )
        )
        assert len(retiring_bindings) == 2
        shared_credential_ref = retiring_bindings[0].credential_ref
        orphaned_credential_ref = retiring_bindings[1].credential_ref
        retiring_bindings[1].credential_ref = shared_credential_ref
        session.commit()

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )
        assert inventory.unowned_active_count == 0
        assert len(inventory.legacy_owned_candidates) == 3

        result = runner._remediate_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
            validation=_metadata_validation(
                session,
                runner,
                tenant_id=tenant.tenant_id,
            ),
        )
        session.commit()

        assert result.retired_root_count == 2
        assert session.execute(
            select(secret_records.c.status).where(
                secret_records.c.secret_id == shared_credential_ref
            )
        ).scalar_one() == "RETIRED"
        assert session.execute(
            select(secret_records.c.status).where(
                secret_records.c.secret_id == orphaned_credential_ref
            )
        ).scalar_one() == "ACTIVE"


def test_survivor_credential_shared_with_retiring_root_blocks_without_mutation() -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 7, 1, 15, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        roots = [
            _seed_legacy_root(
                session,
                tenant=tenant,
                suffix=1788701966761505150 + index,
                created_at=started + timedelta(seconds=index),
            )
            for index in range(2)
        ]
        bindings = tuple(
            session.scalars(
                select(KnowledgeRuntimeBinding)
                .where(KnowledgeRuntimeBinding.tenant_id == tenant.tenant_id)
                .order_by(KnowledgeRuntimeBinding.created_at)
            )
        )
        retiring_binding, survivor_binding = bindings
        retiring_credential_ref = retiring_binding.credential_ref
        retiring_binding.credential_ref = survivor_binding.credential_ref
        session.commit()

        validation = _metadata_validation(
            session,
            runner,
            tenant_id=tenant.tenant_id,
        )
        with pytest.raises(
            runner.ProductSmokeError,
            match="DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS",
        ):
            runner._remediate_fixture_roots(
                session,
                tenant_id=tenant.tenant_id,
                validation=validation,
            )
        session.rollback()

        assert tuple(
            session.scalars(
                select(KnowledgeBase.status)
                .where(
                    KnowledgeBase.knowledge_base_id.in_(
                        tuple(root.knowledge_base_id for root in roots)
                    )
                )
                .order_by(KnowledgeBase.created_at)
            )
        ) == ("ACTIVE", "ACTIVE")
        assert (
            session.get(KnowledgeRuntimeBinding, retiring_binding.binding_id).status
            == "ACTIVE"
        )
        assert (
            session.get(KnowledgeRuntimeBinding, survivor_binding.binding_id).status
            == "ACTIVE"
        )
        assert session.execute(
            select(secret_records.c.status).where(
                secret_records.c.secret_id == retiring_credential_ref
            )
        ).scalar_one() == "ACTIVE"


def test_post_cleanup_historical_root_can_converge_without_hard_delete(
    tmp_path: Path,
) -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 7, 1, 30, tzinfo=timezone.utc)
    file_store = LocalOriginalFileStore(tmp_path / "originals")

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        historical = _seed_historical_product_smoke_root(
            session,
            runner=runner,
            tenant=tenant,
            created_at=started,
            file_store=file_store,
        )
        survivor = _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788701966761505200,
            created_at=started + timedelta(seconds=1),
        )
        document = session.scalar(
            select(Document).where(
                Document.knowledge_base_id == historical.knowledge_base_id
            )
        )
        assert document is not None
        mapping = session.scalar(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.knowledge_base_id
                == historical.knowledge_base_id
            )
        )
        upload = session.scalar(
            select(UploadedFile).where(
                UploadedFile.document_id == document.document_id
            )
        )
        assert mapping is not None
        assert upload is not None
        document.lifecycle_status = "DELETED"
        document.active_document_version_id = None
        mapping.status = "RETIRED"
        upload.deleted_at = started + timedelta(minutes=1)
        session.commit()

        result = runner._remediate_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
            validation=_metadata_validation(
                session,
                runner,
                tenant_id=tenant.tenant_id,
                file_store=file_store,
            ),
            file_store=file_store,
        )
        session.commit()

        assert result.survivor_knowledge_base_id == survivor.knowledge_base_id
        assert result.retired_root_count == 1
        assert session.get(KnowledgeBase, historical.knowledge_base_id) is not None
        assert session.get(Document, document.document_id) is not None
        assert (
            session.get(KnowledgeBase, historical.knowledge_base_id).status
            == "INACTIVE"
        )


def test_remediation_fails_closed_without_mutation_for_unowned_active_base() -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        legacy = _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788701966761504998,
            created_at=now,
        )
        unowned = KnowledgeBase(
            tenant_id=tenant.tenant_id,
            name="Customer Knowledge",
            status="ACTIVE",
        )
        session.add(unowned)
        session.commit()

        with pytest.raises(
            runner.ProductSmokeError,
            match="DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS",
        ):
            runner._remediate_fixture_roots(
                session,
                tenant_id=tenant.tenant_id,
                validation=_metadata_validation(
                    session,
                    runner,
                    tenant_id=tenant.tenant_id,
                ),
            )
        session.rollback()

        session.refresh(legacy)
        session.refresh(unowned)
        assert legacy.status == "ACTIVE"
        assert unowned.status == "ACTIVE"
        assert legacy.name.startswith("Demo Upload ")


def test_survivor_validation_decrypts_credential_and_reads_exact_dataset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        knowledge_base = _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788701966761504995,
            created_at=now,
        )
        session.commit()
        binding = session.scalar(
            select(KnowledgeRuntimeBinding).where(
                KnowledgeRuntimeBinding.knowledge_base_id
                == knowledge_base.knowledge_base_id
            )
        )
        assert binding is not None
        assert binding.runtime_dataset_id is not None
        expected_name = runner.DifyRuntimeBootstrapAdapter.dataset_name(
            knowledge_base.knowledge_base_id,
            binding.runtime_generation_id,
        )
        secret_reads = []
        remote_reads = []

        class RecordingSecretStore:
            def read(self, db, tenant_id, secret_id):
                secret_reads.append((db, tenant_id, secret_id))
                return "dataset-service-token"

        def fake_request(self, method, path, json_body=None, *, query=None):
            del self
            remote_reads.append((method, path, json_body, query))
            return {
                "id": binding.runtime_dataset_id,
                "name": expected_name,
                "provider": "vendor",
                "permission": "only_me",
                "indexing_technique": "economy",
            }

        monkeypatch.setattr(runner.UrllibJsonTransport, "request", fake_request)
        validation = runner._validate_fixture_survivor(
            session,
            tenant_id=tenant.tenant_id,
            secret_store=RecordingSecretStore(),
            base_url="http://api:5001",
        )

        assert validation.knowledge_base_id == knowledge_base.knowledge_base_id
        assert secret_reads == [(session, tenant.tenant_id, binding.credential_ref)]
        assert remote_reads == [
            (
                "GET",
                f"/v1/datasets/{binding.runtime_dataset_id}",
                None,
                None,
            )
        ]


def test_fixture_validation_uses_survivor_workspace_credential_for_every_owned_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 7, 2, 0, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        roots = [
            _seed_legacy_root(
                session,
                tenant=tenant,
                suffix=1788701966761505300 + index,
                created_at=started + timedelta(seconds=index),
            )
            for index in range(3)
        ]
        session.commit()
        bindings = tuple(
            session.scalars(
                select(KnowledgeRuntimeBinding)
                .where(KnowledgeRuntimeBinding.tenant_id == tenant.tenant_id)
                .order_by(KnowledgeRuntimeBinding.created_at)
            )
        )
        binding_by_dataset = {
            binding.runtime_dataset_id: binding for binding in bindings
        }
        secret_reads = []
        remote_reads = []

        class RecordingSecretStore:
            def read(self, db, tenant_id, secret_id):
                secret_reads.append((db, tenant_id, secret_id))
                if secret_id != bindings[-1].credential_ref:
                    raise AssertionError("retiring credential plaintext must not be read")
                return "dataset-service-token"

        def fake_request(self, method, path, json_body=None, *, query=None):
            del self
            dataset_id = path.rsplit("/", 1)[-1]
            binding = binding_by_dataset[dataset_id]
            remote_reads.append((method, path, json_body, query))
            return {
                "id": dataset_id,
                "name": runner.DifyRuntimeBootstrapAdapter.dataset_name(
                    binding.knowledge_base_id,
                    binding.runtime_generation_id,
                ),
                "provider": "vendor",
                "permission": "only_me",
                "indexing_technique": "economy",
            }

        monkeypatch.setattr(runner.UrllibJsonTransport, "request", fake_request)
        validation = runner._validate_fixture_survivor(
            session,
            tenant_id=tenant.tenant_id,
            secret_store=RecordingSecretStore(),
            base_url="http://api:5001",
        )

        assert validation.knowledge_base_id == roots[-1].knowledge_base_id
        assert secret_reads == [
            (session, tenant.tenant_id, bindings[-1].credential_ref)
        ]
        assert {path.rsplit("/", 1)[-1] for _method, path, _body, _query in remote_reads} == {
            binding.runtime_dataset_id for binding in bindings
        }


def test_fixture_validation_fails_closed_when_retiring_dataset_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 7, 2, 30, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        roots = [
            _seed_legacy_root(
                session,
                tenant=tenant,
                suffix=1788701966761505400 + index,
                created_at=started + timedelta(seconds=index),
            )
            for index in range(3)
        ]
        session.commit()
        bindings = tuple(
            session.scalars(
                select(KnowledgeRuntimeBinding)
                .where(KnowledgeRuntimeBinding.tenant_id == tenant.tenant_id)
                .order_by(KnowledgeRuntimeBinding.created_at)
            )
        )
        binding_by_dataset = {
            binding.runtime_dataset_id: binding for binding in bindings
        }
        retiring_dataset_id = bindings[0].runtime_dataset_id
        secret_reads = []

        class RecordingSecretStore:
            def read(self, db, tenant_id, secret_id):
                secret_reads.append((db, tenant_id, secret_id))
                if secret_id != bindings[-1].credential_ref:
                    raise AssertionError("retiring credential plaintext must not be read")
                return "dataset-service-token"

        def fake_request(self, method, path, json_body=None, *, query=None):
            del self, method, json_body, query
            dataset_id = path.rsplit("/", 1)[-1]
            if dataset_id == retiring_dataset_id:
                raise runner.RuntimeAdapterError(
                    runner.RuntimeAdapterErrorCode.NOT_FOUND
                )
            binding = binding_by_dataset[dataset_id]
            return {
                "id": dataset_id,
                "name": runner.DifyRuntimeBootstrapAdapter.dataset_name(
                    binding.knowledge_base_id,
                    binding.runtime_generation_id,
                ),
                "provider": "vendor",
                "permission": "only_me",
                "indexing_technique": "economy",
            }

        monkeypatch.setattr(runner.UrllibJsonTransport, "request", fake_request)
        with pytest.raises(
            runner.ProductSmokeError,
            match="DEMO_UPLOAD_FIXTURE_RUNTIME_DATASET_UNAVAILABLE",
        ):
            runner._validate_fixture_survivor(
                session,
                tenant_id=tenant.tenant_id,
                secret_store=RecordingSecretStore(),
                base_url="http://api:5001",
            )

        assert secret_reads == [
            (session, tenant.tenant_id, bindings[-1].credential_ref)
        ]
        assert {root.status for root in roots} == {"ACTIVE"}
        assert {binding.status for binding in bindings} == {"ACTIVE"}


def test_fixture_validation_fails_closed_when_survivor_credential_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        knowledge_base = _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788701966761505500,
            created_at=now,
        )
        session.commit()
        remote_reads = []

        class UnavailableSecretStore:
            def read(self, db, tenant_id, secret_id):
                del db, tenant_id, secret_id
                raise RuntimeError("injected survivor credential failure")

        def fake_request(self, method, path, json_body=None, *, query=None):
            remote_reads.append((self, method, path, json_body, query))
            raise AssertionError("runtime must not be called without survivor credential")

        monkeypatch.setattr(runner.UrllibJsonTransport, "request", fake_request)
        with pytest.raises(
            runner.ProductSmokeError,
            match="DEMO_UPLOAD_FIXTURE_SURVIVOR_UNAVAILABLE",
        ):
            runner._validate_fixture_survivor(
                session,
                tenant_id=tenant.tenant_id,
                secret_store=UnavailableSecretStore(),
                base_url="http://api:5001",
            )

        session.refresh(knowledge_base)
        assert knowledge_base.status == "ACTIVE"
        assert remote_reads == []


def test_provisioning_binding_sharing_credential_blocks_without_mutation() -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        legacy = _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788701966761504994,
            created_at=now,
        )
        session.flush()
        active_binding = session.scalar(
            select(KnowledgeRuntimeBinding).where(
                KnowledgeRuntimeBinding.knowledge_base_id == legacy.knowledge_base_id
            )
        )
        assert active_binding is not None
        shared_root = KnowledgeBase(
            tenant_id=tenant.tenant_id,
            name="Inactive provisioning root",
            status="INACTIVE",
        )
        session.add(shared_root)
        session.flush()
        provisioning = KnowledgeRuntimeBinding(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=shared_root.knowledge_base_id,
            runtime_type="DIFY",
            runtime_generation_id="provisioning-shared",
            credential_ref=active_binding.credential_ref,
            status="PROVISIONING",
        )
        session.add(provisioning)
        session.commit()

        inventory = runner._inventory_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
        )
        assert inventory.active_kb_count == 1
        assert len(inventory.legacy_owned_candidates) == 1
        assert inventory.unowned_active_count == 0
        validation = runner._FixtureSurvivorValidation(
            inventory=inventory,
            knowledge_base_id=legacy.knowledge_base_id,
            survivor_kind=inventory.legacy_owned_candidates[0].kind,
            survivor_fingerprint=(
                inventory.legacy_owned_candidates[0].ownership_fingerprint
            ),
            survivor_fingerprint_sha256=runner._fingerprint_sha256(
                inventory.legacy_owned_candidates[0].ownership_fingerprint
            ),
            binding_id=active_binding.binding_id,
            credential_ref=active_binding.credential_ref,
            runtime_generation_id=active_binding.runtime_generation_id,
            runtime_dataset_id=active_binding.runtime_dataset_id,
        )
        with pytest.raises(
            runner.ProductSmokeError,
            match="DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS",
        ):
            runner._remediate_fixture_roots(
                session,
                tenant_id=tenant.tenant_id,
                validation=validation,
            )
        session.rollback()

        session.refresh(legacy)
        session.refresh(active_binding)
        session.refresh(provisioning)
        assert legacy.status == "ACTIVE"
        assert legacy.name.startswith("Demo Upload ")
        assert active_binding.status == "ACTIVE"
        assert provisioning.status == "PROVISIONING"
        assert session.execute(
            select(secret_records.c.status).where(
                secret_records.c.secret_id == active_binding.credential_ref
            )
        ).scalar_one() == "ACTIVE"


def test_failure_after_first_retirement_rolls_back_every_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 6, 2, 0, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        roots = [
            _seed_legacy_root(
                session,
                tenant=tenant,
                suffix=1788701966761504800 + index,
                created_at=started + timedelta(seconds=index),
            )
            for index in range(3)
        ]
        session.commit()
        validation = _metadata_validation(
            session,
            runner,
            tenant_id=tenant.tenant_id,
        )
        original_execute = session.execute

        def fail_during_credential_retirement(statement, *args, **kwargs):
            if getattr(statement, "table", None) is secret_records:
                raise runner.ProductSmokeError("injected credential retirement failure")
            return original_execute(statement, *args, **kwargs)

        monkeypatch.setattr(session, "execute", fail_during_credential_retirement)
        with pytest.raises(
            runner.ProductSmokeError,
            match="injected credential retirement failure",
        ):
            runner._remediate_fixture_roots(
                session,
                tenant_id=tenant.tenant_id,
                validation=validation,
            )
        session.rollback()

        assert tuple(
            session.scalars(
                select(KnowledgeBase.status)
                .where(KnowledgeBase.tenant_id == tenant.tenant_id)
                .order_by(KnowledgeBase.created_at)
            )
        ) == ("ACTIVE", "ACTIVE", "ACTIVE")
        assert all(
            name.startswith("Demo Upload ")
            for name in session.scalars(
                select(KnowledgeBase.name).where(
                    KnowledgeBase.tenant_id == tenant.tenant_id
                )
            )
        )
        assert set(
            session.scalars(
                select(KnowledgeRuntimeBinding.status).where(
                    KnowledgeRuntimeBinding.tenant_id == tenant.tenant_id
                )
            )
        ) == {"ACTIVE"}
        assert set(
            session.scalars(
                select(secret_records.c.status).where(
                    secret_records.c.tenant_id == tenant.tenant_id
                )
            )
        ) == {"ACTIVE"}


def test_retiring_root_binding_drift_after_validation_fails_without_mutation() -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 6, 2, 30, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        roots = [
            _seed_legacy_root(
                session,
                tenant=tenant,
                suffix=1788701966761504700 + index,
                created_at=started + timedelta(seconds=index),
            )
            for index in range(3)
        ]
        session.commit()
        validation = _metadata_validation(
            session,
            runner,
            tenant_id=tenant.tenant_id,
        )

        retiring_root = roots[0]
        old_binding = session.scalar(
            select(KnowledgeRuntimeBinding).where(
                KnowledgeRuntimeBinding.knowledge_base_id
                == retiring_root.knowledge_base_id,
                KnowledgeRuntimeBinding.status == "ACTIVE",
            )
        )
        assert old_binding is not None
        old_binding.status = "RETIRED"
        replacement_secret_id = _seed_secret(
            session,
            tenant.tenant_id,
            created_at=started + timedelta(minutes=1),
        )
        replacement_binding = KnowledgeRuntimeBinding(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=retiring_root.knowledge_base_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-replaced-after-probe",
            runtime_dataset_id=str(uuid4()),
            credential_ref=replacement_secret_id,
            status="ACTIVE",
            last_validated_at=started + timedelta(minutes=1),
            created_at=started + timedelta(minutes=1),
            updated_at=started + timedelta(minutes=1),
        )
        session.add(replacement_binding)
        session.commit()

        with pytest.raises(
            runner.ProductSmokeError,
            match="DEMO_UPLOAD_FIXTURE_STATE_DRIFTED",
        ):
            runner._remediate_fixture_roots(
                session,
                tenant_id=tenant.tenant_id,
                validation=validation,
            )
        session.rollback()

        assert tuple(
            session.scalars(
                select(KnowledgeBase.status)
                .where(KnowledgeBase.tenant_id == tenant.tenant_id)
                .order_by(KnowledgeBase.created_at)
            )
        ) == ("ACTIVE", "ACTIVE", "ACTIVE")
        assert all(
            name.startswith("Demo Upload ")
            for name in session.scalars(
                select(KnowledgeBase.name).where(
                    KnowledgeBase.tenant_id == tenant.tenant_id
                )
            )
        )
        assert session.get(KnowledgeRuntimeBinding, old_binding.binding_id).status == "RETIRED"
        assert (
            session.get(KnowledgeRuntimeBinding, replacement_binding.binding_id).status
            == "ACTIVE"
        )
        assert session.execute(
            select(secret_records.c.status).where(
                secret_records.c.secret_id == replacement_secret_id
            )
        ).scalar_one() == "ACTIVE"


def test_new_credential_reference_after_validation_fails_without_mutation() -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 7, 2, 30, tzinfo=timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        roots = [
            _seed_legacy_root(
                session,
                tenant=tenant,
                suffix=1788701966761505400 + index,
                created_at=started + timedelta(seconds=index),
            )
            for index in range(2)
        ]
        session.commit()
        validation = _metadata_validation(
            session,
            runner,
            tenant_id=tenant.tenant_id,
        )
        retiring_binding = session.scalar(
            select(KnowledgeRuntimeBinding).where(
                KnowledgeRuntimeBinding.knowledge_base_id
                == roots[0].knowledge_base_id
            )
        )
        assert retiring_binding is not None
        outside_root = KnowledgeBase(
            tenant_id=tenant.tenant_id,
            name="Outside fixture root",
            status="INACTIVE",
        )
        session.add(outside_root)
        session.flush()
        outside_binding = KnowledgeRuntimeBinding(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=outside_root.knowledge_base_id,
            runtime_type="DIFY",
            runtime_generation_id="outside-generation",
            runtime_dataset_id=str(uuid4()),
            credential_ref=retiring_binding.credential_ref,
            status="ACTIVE",
            last_validated_at=started + timedelta(minutes=1),
            created_at=started + timedelta(minutes=1),
            updated_at=started + timedelta(minutes=1),
        )
        session.add(outside_binding)
        session.commit()

        with pytest.raises(
            runner.ProductSmokeError,
            match="DEMO_UPLOAD_FIXTURE_STATE_DRIFTED",
        ):
            runner._remediate_fixture_roots(
                session,
                tenant_id=tenant.tenant_id,
                validation=validation,
            )
        session.rollback()

        assert all(
            session.get(KnowledgeBase, root.knowledge_base_id).status == "ACTIVE"
            for root in roots
        )
        assert (
            session.get(KnowledgeRuntimeBinding, retiring_binding.binding_id).status
            == "ACTIVE"
        )
        assert (
            session.get(KnowledgeRuntimeBinding, outside_binding.binding_id).status
            == "ACTIVE"
        )


def test_canonical_fixture_reuses_exact_identities_without_growing_product_roots() -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788701966761504997,
            created_at=now,
        )
        session.commit()
        runner._remediate_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
            validation=_metadata_validation(
                session,
                runner,
                tenant_id=tenant.tenant_id,
            ),
        )
        session.commit()

        first = runner._resolve_demo_upload_fixture(session, tenant_id=tenant.tenant_id)
        session.commit()
        first_ids = (
            first.knowledge_base.knowledge_base_id,
            first.binding.binding_id,
            first.uploader.user_id,
            first.uploader_membership.membership_id,
            first.denied_user.user_id,
            first.denied_membership.membership_id,
        )
        second = runner._resolve_demo_upload_fixture(session, tenant_id=tenant.tenant_id)
        session.commit()
        second_ids = (
            second.knowledge_base.knowledge_base_id,
            second.binding.binding_id,
            second.uploader.user_id,
            second.uploader_membership.membership_id,
            second.denied_user.user_id,
            second.denied_membership.membership_id,
        )

        assert second_ids == first_ids
        assert session.scalar(select(func.count()).select_from(KnowledgeBase)) == 1
        assert session.scalar(select(func.count()).select_from(KnowledgeRuntimeBinding)) == 1
        assert session.scalar(select(func.count()).select_from(secret_records)) == 1
        assert session.scalar(
            select(func.count())
            .select_from(User)
            .join(TenantMembership, TenantMembership.user_id == User.user_id)
            .where(
                TenantMembership.tenant_id == tenant.tenant_id,
                User.primary_display_name.in_(
                    (runner._CANONICAL_UPLOADER_NAME, runner._CANONICAL_DENIED_NAME)
                ),
            )
        ) == 2
        assert session.scalar(
            select(func.count()).select_from(TenantMembership).where(
                TenantMembership.tenant_id == tenant.tenant_id,
                TenantMembership.user_id.in_((first.uploader.user_id, first.denied_user.user_id)),
            )
        ) == 2


def test_canonical_fixture_fails_closed_for_ambiguous_runner_identity() -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788701966761504996,
            created_at=now,
        )
        session.commit()
        runner._remediate_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
            validation=_metadata_validation(
                session,
                runner,
                tenant_id=tenant.tenant_id,
            ),
        )
        session.commit()
        runner._resolve_demo_upload_fixture(session, tenant_id=tenant.tenant_id)
        session.commit()

        duplicate = User(
            primary_display_name=runner._CANONICAL_UPLOADER_NAME,
            status="ACTIVE",
        )
        session.add(duplicate)
        session.flush()
        session.add(
            TenantMembership(
                tenant_id=tenant.tenant_id,
                user_id=duplicate.user_id,
                membership_status="ACTIVE",
            )
        )
        session.commit()

        with pytest.raises(
            runner.ProductSmokeError,
            match="DEMO_UPLOAD_FIXTURE_IDENTITY_AMBIGUOUS",
        ):
            runner._resolve_demo_upload_fixture(session, tenant_id=tenant.tenant_id)
        session.rollback()


def _seed_active_upload(
    session: Session,
    *,
    tenant_id,
    knowledge_base_id,
    membership_id,
    title: str,
    filename: str,
) -> Document:
    now = datetime.now(timezone.utc)
    document = Document(
        tenant_id=tenant_id,
        knowledge_base_id=knowledge_base_id,
        title=title,
        lifecycle_status="ACTIVE",
        created_by_membership_id=membership_id,
    )
    session.add(document)
    session.flush()
    version = DocumentVersion(
        document_id=document.document_id,
        version_number=1,
        readiness_status="READY",
        content_hash="b" * 64,
        active_from=now,
    )
    session.add(version)
    session.flush()
    document.active_document_version_id = version.document_version_id
    session.add(
        UploadedFile(
            tenant_id=tenant_id,
            document_id=document.document_id,
            document_version_id=version.document_version_id,
            storage_key=f"fixture/stale/{version.document_version_id}",
            original_filename=filename,
            mime_type="application/pdf",
            size_bytes=1,
            sha256="b" * 64,
        )
    )
    session.flush()
    return document


def test_stale_document_inventory_selects_only_closed_runner_owned_shape() -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)

    with Session(ENGINE) as session:
        tenant = Tenant(name="Target", status="ACTIVE")
        session.add(tenant)
        session.flush()
        _seed_legacy_root(
            session,
            tenant=tenant,
            suffix=1788701966761504995,
            created_at=now,
        )
        session.commit()
        runner._remediate_fixture_roots(
            session,
            tenant_id=tenant.tenant_id,
            validation=_metadata_validation(
                session,
                runner,
                tenant_id=tenant.tenant_id,
            ),
        )
        session.commit()
        fixture = runner._resolve_demo_upload_fixture(session, tenant_id=tenant.tenant_id)

        owned = _seed_active_upload(
            session,
            tenant_id=tenant.tenant_id,
            knowledge_base_id=fixture.knowledge_base.knowledge_base_id,
            membership_id=fixture.uploader_membership.membership_id,
            title="Demo PDF Evidence",
            filename="demo-four-format.pdf",
        )
        web_user = User(primary_display_name="Real Web User", status="ACTIVE")
        session.add(web_user)
        session.flush()
        web_membership = TenantMembership(
            tenant_id=tenant.tenant_id,
            user_id=web_user.user_id,
            membership_status="ACTIVE",
        )
        session.add(web_membership)
        session.flush()
        unowned = _seed_active_upload(
            session,
            tenant_id=tenant.tenant_id,
            knowledge_base_id=fixture.knowledge_base.knowledge_base_id,
            membership_id=web_membership.membership_id,
            title="Customer PDF",
            filename="customer.pdf",
        )
        session.commit()

        stale = runner._owned_stale_document_ids(
            session,
            tenant_id=tenant.tenant_id,
            knowledge_base_id=fixture.knowledge_base.knowledge_base_id,
            uploader_membership_id=fixture.uploader_membership.membership_id,
        )

        assert stale == (owned.document_id,)
        session.refresh(unowned)
        assert unowned.lifecycle_status == "ACTIVE"
