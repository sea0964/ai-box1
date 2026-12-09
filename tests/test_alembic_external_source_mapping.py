from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "gateway" / "alembic" / "versions" / "0020_external_source_mapping.py"


def literal_assignment(name: str) -> str | None:
    tree = ast.parse(MIGRATION.read_text(encoding="utf-8"), filename=str(MIGRATION))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == name and isinstance(node.value, ast.Constant):
                return node.value.value
    return None


def test_external_source_mapping_migration_is_single_head_and_bounded() -> None:
    assert MIGRATION.exists()
    migration = MIGRATION.read_text(encoding="utf-8")
    assert literal_assignment("revision") == "0020_external_source_mapping"
    assert literal_assignment("down_revision") == "0019_compliance_profile"
    for table in ("knowledge_source_items", "knowledge_source_sync_states"):
        assert f'"{table}"' in migration
    for constraint in (
        "uq_source_items_tenant_source_item",
        "uq_source_items_tenant_source_document",
        "fk_source_items_tenant_source",
        "fk_source_items_tenant_document_source",
        "ck_source_items_status",
        "uq_source_sync_states_tenant_source",
        "fk_source_sync_states_tenant_source",
        "ck_source_sync_states_scope_kind",
        "ck_source_sync_states_generation",
        "ck_source_sync_states_status",
        "ck_source_sync_states_state_shape",
    ):
        assert f'"{constraint}"' in migration
    for forbidden in ("token", "credential", "file_bytes", "chunk", "embedding", "vector"):
        assert f'"{forbidden}"' not in migration.lower()


DATABASE_TEST = pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)


def database_url() -> str:
    password = os.environ.get("POSTGRES_PASSWORD", "test-only")
    return (
        "postgresql+psycopg://"
        f"{os.environ.get('POSTGRES_USER', 'aibox')}:{password}"
        f"@{os.environ.get('POSTGRES_HOST', 'localhost')}:{os.environ.get('POSTGRES_PORT', '5432')}"
        f"/{os.environ.get('POSTGRES_DB', 'aibox')}"
    )


@DATABASE_TEST
def test_external_source_mapping_database_constraints_fail_closed() -> None:
    engine = create_engine(database_url(), pool_pre_ping=True)
    with engine.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
        tenant_a = connection.scalar(
            text("INSERT INTO tenants (tenant_id,name,status,created_at,updated_at) "
                 "VALUES (gen_random_uuid(),'A','ACTIVE',now(),now()) RETURNING tenant_id")
        )
        tenant_b = connection.scalar(
            text("INSERT INTO tenants (tenant_id,name,status,created_at,updated_at) "
                 "VALUES (gen_random_uuid(),'B','ACTIVE',now(),now()) RETURNING tenant_id")
        )
        base_a = connection.scalar(
            text("INSERT INTO knowledge_bases (knowledge_base_id,tenant_id,name,status,default_acl_scope,created_at,updated_at) "
                 "VALUES (gen_random_uuid(),:tenant,'A','ACTIVE','PRIVATE_TO_CREATOR',now(),now()) RETURNING knowledge_base_id"),
            {"tenant": tenant_a},
        )
        base_b = connection.scalar(
            text("INSERT INTO knowledge_bases (knowledge_base_id,tenant_id,name,status,default_acl_scope,created_at,updated_at) "
                 "VALUES (gen_random_uuid(),:tenant,'B','ACTIVE','PRIVATE_TO_CREATOR',now(),now()) RETURNING knowledge_base_id"),
            {"tenant": tenant_b},
        )
        source_a = connection.scalar(
            text("INSERT INTO knowledge_sources (source_id,tenant_id,knowledge_base_id,source_type,source_name,health_status,freshness_status,created_at,updated_at) "
                 "VALUES (gen_random_uuid(),:tenant,:base,'GOOGLE_DRIVE','A','UNKNOWN','UNKNOWN',now(),now()) RETURNING source_id"),
            {"tenant": tenant_a, "base": base_a},
        )
        source_b = connection.scalar(
            text("INSERT INTO knowledge_sources (source_id,tenant_id,knowledge_base_id,source_type,source_name,health_status,freshness_status,created_at,updated_at) "
                 "VALUES (gen_random_uuid(),:tenant,:base,'GOOGLE_DRIVE','B','UNKNOWN','UNKNOWN',now(),now()) RETURNING source_id"),
            {"tenant": tenant_b, "base": base_b},
        )
        document_a = connection.scalar(
            text("INSERT INTO documents (document_id,tenant_id,knowledge_base_id,source_id,title,lifecycle_status,created_at,updated_at) "
                 "VALUES (gen_random_uuid(),:tenant,:base,:source,'A','ACTIVE',now(),now()) RETURNING document_id"),
            {"tenant": tenant_a, "base": base_a, "source": source_a},
        )
        document_b = connection.scalar(
            text("INSERT INTO documents (document_id,tenant_id,knowledge_base_id,source_id,title,lifecycle_status,created_at,updated_at) "
                 "VALUES (gen_random_uuid(),:tenant,:base,:source,'B','ACTIVE',now(),now()) RETURNING document_id"),
            {"tenant": tenant_b, "base": base_b, "source": source_b},
        )

        insert_item = text(
            "INSERT INTO knowledge_source_items "
            "(source_item_mapping_id,tenant_id,source_id,source_item_id,document_id,source_path,source_version,source_modified_at,mime_type,last_seen_at,status,created_at,updated_at) "
            "VALUES (gen_random_uuid(),:tenant,:source,:item,:document,'file.pdf','1',now(),'application/pdf',now(),'ACTIVE',now(),now())"
        )
        connection.execute(
            insert_item,
            {"tenant": tenant_a, "source": source_a, "item": "file-1", "document": document_a},
        )
        with pytest.raises(IntegrityError):
            with connection.begin_nested():
                connection.execute(
                    insert_item,
                    {"tenant": tenant_a, "source": source_a, "item": "file-1", "document": document_a},
                )
        with pytest.raises(IntegrityError):
            with connection.begin_nested():
                connection.execute(
                    insert_item,
                    {"tenant": tenant_a, "source": source_a, "item": "cross", "document": document_b},
                )

        insert_state = text(
            "INSERT INTO knowledge_source_sync_states "
            "(source_sync_state_id,tenant_id,source_id,scope_kind,scope_ref,sync_generation,status,created_at,updated_at) "
            "VALUES (gen_random_uuid(),:tenant,:source,:kind,'folder-1',0,:status,now(),now())"
        )
        with pytest.raises(IntegrityError):
            with connection.begin_nested():
                connection.execute(
                    insert_state,
                    {"tenant": tenant_a, "source": source_a, "kind": "SHARED_DRIVE", "status": "NEVER_SYNCED"},
                )
        with pytest.raises(IntegrityError):
            with connection.begin_nested():
                connection.execute(
                    insert_state,
                    {"tenant": tenant_a, "source": source_a, "kind": "GOOGLE_DRIVE_FOLDER", "status": "HEALTHY"},
                )
