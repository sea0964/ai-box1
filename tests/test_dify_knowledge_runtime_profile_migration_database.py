"""Real PostgreSQL scope contract for the upload-only profile migration."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.parse import quote
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip("requires RUN_DATABASE_INTEGRATION=1", allow_module_level=True)

from app.models import Document, KnowledgeBase, KnowledgeSource, Tenant


def _migration():
    path = Path(__file__).parents[1] / "scripts/migrate-dify-knowledge-runtime-profile.py"
    spec = importlib.util.spec_from_file_location("profile_migration_database", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _database_url() -> str:
    user = quote(os.environ.get("POSTGRES_USER", "aibox"), safe="")
    password = quote(os.environ["POSTGRES_PASSWORD"], safe="")
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


def test_upload_only_source_scope_uses_active_documents_and_rejects_connector() -> None:
    migration = _migration()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    tenant_id, knowledge_base_id, other_base_id = uuid4(), uuid4(), uuid4()
    args = SimpleNamespace(
        tenant_id=tenant_id,
        knowledge_base_id=knowledge_base_id,
        upload_only_count=2,
        source_id=None,
        nas_source_id=None,
        nas_operation_id=None,
        drive_operation_id=None,
    )
    try:
        with Session(engine) as db:
            db.add(Tenant(tenant_id=tenant_id, name=f"Migration {tenant_id}", status="ACTIVE"))
            db.flush()
            db.add_all([
                KnowledgeBase(tenant_id=tenant_id, knowledge_base_id=knowledge_base_id,
                              name=f"Upload {knowledge_base_id}"),
                KnowledgeBase(tenant_id=tenant_id, knowledge_base_id=other_base_id,
                              name=f"Other {other_base_id}"),
            ])
            db.flush()
            db.add_all([
                Document(tenant_id=tenant_id, knowledge_base_id=knowledge_base_id,
                         title="upload-one"),
                Document(tenant_id=tenant_id, knowledge_base_id=knowledge_base_id,
                         title="upload-two"),
                Document(tenant_id=tenant_id, knowledge_base_id=knowledge_base_id,
                         title="old-deleted", lifecycle_status="DELETED"),
                KnowledgeSource(tenant_id=tenant_id, knowledge_base_id=other_base_id,
                                source_type="NAS_SMB", source_name="unrelated"),
            ])
            db.flush()

            migration._validate_scope_mode(args)
            documents = migration._require_source_scope(db, args)
            assert {document.title for document in documents} == {"upload-one", "upload-two"}

            db.add(KnowledgeSource(tenant_id=tenant_id, knowledge_base_id=knowledge_base_id,
                                   source_type="GOOGLE_DRIVE", source_name="unexpected"))
            db.flush()
            with pytest.raises(migration.base.RebuildStop, match="SOURCE_SCOPE_MISMATCH"):
                migration._require_source_scope(db, args)
            db.rollback()
    finally:
        engine.dispose()
