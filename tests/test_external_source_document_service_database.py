from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.external_source_document_service import (
    ExternalSourceDocumentContext,
    ExternalSourceDocumentError,
    ExternalSourceDocumentService,
    ExternalSourceObject,
)
from app.models import (
    Document,
    DocumentVersion,
    KnowledgeAclEntry,
    KnowledgeBase,
    KnowledgeSource,
    KnowledgeSourceItem,
    Tenant,
    TenantMembership,
    User,
)


def _database_url() -> str:
    return (
        "postgresql+psycopg://"
        f"{os.environ.get('POSTGRES_USER', 'aibox')}:{os.environ['POSTGRES_PASSWORD']}"
        f"@{os.environ.get('POSTGRES_HOST', 'localhost')}:"
        f"{os.environ.get('POSTGRES_PORT', '5432')}/"
        f"{os.environ.get('POSTGRES_DB', 'aibox')}"
    )


ENGINE = create_engine(_database_url(), pool_pre_ping=True)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


def _seed(db: Session) -> ExternalSourceDocumentContext:
    tenant = Tenant(name="External Source Tenant", status="ACTIVE")
    user = User(primary_display_name="Connector owner", status="ACTIVE")
    db.add_all([tenant, user])
    db.flush()
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        membership_status="ACTIVE",
    )
    base = KnowledgeBase(
        tenant_id=tenant.tenant_id,
        name="External KB",
        status="ACTIVE",
    )
    db.add_all([membership, base])
    db.flush()
    source = KnowledgeSource(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        source_type="NAS_SMB",
        source_name="NAS / SMB",
    )
    db.add(source)
    db.commit()
    return ExternalSourceDocumentContext(
        tenant_id=tenant.tenant_id,
        source_id=source.source_id,
        knowledge_base_id=base.knowledge_base_id,
        actor_membership_id=membership.membership_id,
    )


def _object(content_hash: str, *, version: str = "v1") -> ExternalSourceObject:
    return ExternalSourceObject(
        source_item_id="hero.pdf",
        source_path="/hero.pdf",
        source_version=version,
        source_modified_at=datetime.now(timezone.utc),
        media_type="application/pdf",
        title="hero.pdf",
        content_hash=content_hash,
    )


def test_shared_lifecycle_creates_acl_and_preserves_ready_unchanged_version() -> None:
    with Session(ENGINE, expire_on_commit=False) as db:
        context = _seed(db)
        version, unchanged = ExternalSourceDocumentService.prepare_version(
            db,
            context=context,
            source_object=_object("a" * 64),
        )
        assert unchanged is False
        document = db.scalar(select(Document))
        version.readiness_status = "READY"
        document.active_document_version_id = version.document_version_id
        db.commit()

        same, unchanged = ExternalSourceDocumentService.prepare_version(
            db,
            context=context,
            source_object=_object("a" * 64, version="v2"),
        )
        db.expire_all()
        document = db.scalar(select(Document))
        same = db.get(DocumentVersion, same.document_version_id)
        assert unchanged is True
        assert same.document_version_id == version.document_version_id
        assert same.source_version == "v1"
        assert same.content_hash == "a" * 64
        assert same.readiness_status == "READY"
        assert document.active_document_version_id == same.document_version_id
        assert len(tuple(db.scalars(select(DocumentVersion)))) == 1
        assert db.scalar(select(KnowledgeAclEntry.acl_entry_id)) is not None
        assert db.scalar(select(KnowledgeSourceItem.source_version)) == "v2"


def test_failed_version_is_retried_but_deleted_source_item_is_not_recreated() -> None:
    with Session(ENGINE, expire_on_commit=False) as db:
        context = _seed(db)
        version, _ = ExternalSourceDocumentService.prepare_version(
            db,
            context=context,
            source_object=_object("b" * 64),
        )
        version.readiness_status = "FAILED"
        db.commit()
        retried, unchanged = ExternalSourceDocumentService.prepare_version(
            db,
            context=context,
            source_object=_object("b" * 64, version="v2"),
        )
        assert unchanged is False
        assert retried.document_version_id == version.document_version_id
        assert retried.readiness_status == "PROCESSING"

        item = db.scalar(select(KnowledgeSourceItem))
        item.status = "DELETED"
        db.commit()
        with pytest.raises(ExternalSourceDocumentError) as exc_info:
            ExternalSourceDocumentService.prepare_version(
                db,
                context=context,
                source_object=_object("c" * 64, version="v3"),
            )
        assert exc_info.value.code == "SOURCE_ITEM_RECREATE_OUT_OF_SCOPE"
