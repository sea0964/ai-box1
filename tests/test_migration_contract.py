from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSIONS_DIR = ROOT / "gateway" / "alembic" / "versions"
ALEMBIC_VERSION_COLUMN_LENGTH = 32


def _literal_assignment(path: Path, name: str) -> str | tuple[str, ...] | None:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        target_name: str | None = None
        value = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_name = node.target.id
            value = node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target_name = node.targets[0].id
            value = node.value
        if target_name == name:
            literal = ast.literal_eval(value)
            assert literal is None or isinstance(literal, str) or (
                isinstance(literal, tuple) and literal
                and all(isinstance(parent, str) for parent in literal)
            ), f"{path.name}: unsupported {name} value"
            return literal
    return None


def test_alembic_revision_ids_fit_version_table_and_form_single_head_graph() -> None:
    migrations: dict[str, tuple[str, ...]] = {}
    paths = sorted(VERSIONS_DIR.glob("*.py"))
    assert paths, "No Alembic migration files found"

    for path in paths:
        revision = _literal_assignment(path, "revision")
        assert isinstance(revision, str) and revision, f"{path.name} is missing a literal revision id"
        assert len(revision) <= ALEMBIC_VERSION_COLUMN_LENGTH, (
            f"{path.name} revision {revision!r} exceeds alembic_version.version_num "
            f"VARCHAR({ALEMBIC_VERSION_COLUMN_LENGTH})"
        )
        assert revision not in migrations, f"Duplicate Alembic revision id: {revision}"
        parents = _literal_assignment(path, "down_revision")
        migrations[revision] = () if parents is None else (parents,) if isinstance(parents, str) else parents

    roots = [revision for revision, parents in migrations.items() if not parents]
    assert len(roots) == 1, f"Expected exactly one migration root, found: {roots}"

    for revision, parents in migrations.items():
        assert len(set(parents)) == len(parents), f"{revision} has duplicate parents"
        for parent in parents:
            assert parent in migrations, f"{revision} references missing down_revision {parent}"

    children: dict[str, list[str]] = {revision: [] for revision in migrations}
    for revision, parents in migrations.items():
        for parent in parents:
            children[parent].append(revision)

    heads = [revision for revision, child_revisions in children.items() if not child_revisions]
    assert len(heads) == 1, f"Expected exactly one migration head, found: {heads}"

    visited: set[str] = set()
    visiting: set[str] = set()

    def walk(revision: str) -> None:
        assert revision not in visiting, f"Cycle detected in Alembic revision graph at {revision}"
        if revision in visited:
            return
        visiting.add(revision)
        for parent in migrations[revision]:
            walk(parent)
        visiting.remove(revision)
        visited.add(revision)

    walk(heads[0])
    assert visited == set(migrations), "Migration graph is disconnected or cyclic"


def test_compliance_profile_migration_is_tenant_safe_and_contains_no_provider_brand_policy() -> None:
    path = VERSIONS_DIR / "0019_compliance_profile_provider_evidence.py"
    text = path.read_text(encoding="utf-8")

    assert _literal_assignment(path, "down_revision") == "0018_narrow_deployment_modes"
    for value in (
        "STANDARD",
        "TW_GOV_ELIGIBLE",
        "model_provider_compliance_metadata",
        "compliance_evidence_records",
        "fk_model_provider_compliance_tenant_deployment",
        "fk_compliance_evidence_tenant_deployment",
    ):
        assert value in text
    for brand in ("OpenAI", "Azure", "Google", "Anthropic"):
        assert brand not in text


def test_product_schema_has_no_vector_extension_or_runtime_stage_columns() -> None:
    migration_text = "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(VERSIONS_DIR.glob("*.py"))
    )
    assert "CREATE EXTENSION IF NOT EXISTS vector" not in migration_text
    assert '"parse_status"' not in migration_text
    assert '"index_status"' not in migration_text
    assert '"readiness_status"' in migration_text


def test_sprint1_ingestion_mapping_migration_contract() -> None:
    path = VERSIONS_DIR / "0009_sprint1_ingestion_mappings.py"
    assert path.exists()
    migration_text = path.read_text(encoding="utf-8")

    assert _literal_assignment(path, "down_revision") == "0008_deploy_instance_states"
    for table_name in (
        "uploaded_files",
        "knowledge_runtime_mappings",
        "citation_evidence_mappings",
    ):
        assert f'"{table_name}"' in migration_text

    for status in ("BUILDING", "READY", "FAILED", "RETIRED"):
        assert f"'{status}'" in migration_text

    assert 'postgresql_where=sa.text("status = \'READY\'")' in migration_text
    for banned_column in ("chunk_text", "embedding", "vector", "credential", "api_token"):
        assert f'"{banned_column}"' not in migration_text


def test_runtime_generation_identity_correction_migration_contract() -> None:
    path = VERSIONS_DIR / "0010_runtime_generation_identity.py"
    assert path.exists()
    migration_text = path.read_text(encoding="utf-8")

    assert _literal_assignment(path, "down_revision") == "0009_sprint1_ingestion"
    assert '"uq_runtime_mappings_runtime_object"' in migration_text
    assert '"uq_runtime_mappings_remote_object"' in migration_text
    assert '"runtime_dataset_id"' in migration_text
    assert '"runtime_document_id"' in migration_text
    assert "runtime_generation_id IS NOT NULL" not in migration_text


def test_runtime_binding_migration_contract() -> None:
    path = VERSIONS_DIR / "0011_runtime_binding.py"
    assert path.exists()
    migration_text = path.read_text(encoding="utf-8")

    assert _literal_assignment(path, "down_revision") == "0010_runtime_generation_identity"
    assert '"knowledge_runtime_bindings"' in migration_text
    assert '"uq_secret_records_tenant_secret"' in migration_text
    for constraint_name in (
        "fk_runtime_bindings_tenant_base",
        "fk_runtime_bindings_tenant_credential",
        "ck_runtime_bindings_status",
        "ck_runtime_bindings_active_complete",
        "ck_runtime_bindings_failed_error",
        "ck_runtime_bindings_error_code",
        "uq_runtime_bindings_one_active",
        "uq_runtime_bindings_remote_dataset",
    ):
        assert f'"{constraint_name}"' in migration_text
    for status in ("PROVISIONING", "ACTIVE", "FAILED", "RETIRED"):
        assert f"'{status}'" in migration_text
    assert "token" not in migration_text.lower()
    assert "password" not in migration_text.lower()


def test_knowledge_acl_readiness_prerequisite_migration_contract() -> None:
    path = VERSIONS_DIR / "0012_knowledge_acl.py"
    assert path.exists()
    migration_text = path.read_text(encoding="utf-8")

    assert _literal_assignment(path, "down_revision") == "0011_runtime_binding"
    assert '"knowledge_acl_entries"' in migration_text
    for constraint_name in (
        "fk_knowledge_acl_tenant_base",
        "fk_knowledge_acl_tenant_document",
        "fk_knowledge_acl_tenant_membership",
        "fk_knowledge_acl_tenant_department",
        "fk_knowledge_acl_tenant_role",
        "fk_knowledge_acl_tenant_actor",
        "ck_knowledge_acl_subject_shape",
        "ck_knowledge_acl_status",
        "ck_knowledge_acl_revocation_state",
    ):
        assert f'"{constraint_name}"' in migration_text
    for value in (
        "TENANT",
        "DEPARTMENT",
        "ROLE",
        "MEMBERSHIP",
        "ACTIVE",
        "REVOKED",
    ):
        assert f"'{value}'" in migration_text


def test_document_cleanup_lifecycle_migration_contract() -> None:
    path = VERSIONS_DIR / "0013_document_cleanup.py"
    assert path.exists()
    migration_text = path.read_text(encoding="utf-8")

    assert _literal_assignment(path, "down_revision") == "0012_knowledge_acl"
    assert '"ck_documents_lifecycle_status"' in migration_text
    for value in ("ACTIVE", "DELETING", "DELETED"):
        assert f"'{value}'" in migration_text


def test_sprint2_conversation_schema_migration_contract() -> None:
    path = VERSIONS_DIR / "0014_conversation_message_cite.py"
    assert path.exists()
    migration_text = path.read_text(encoding="utf-8")

    assert _literal_assignment(path, "down_revision") == "0013_document_cleanup"
    for table_name in ("conversations", "messages", "message_citations"):
        assert f'"{table_name}"' in migration_text
    for constraint_name in (
        "fk_conversations_tenant_owner",
        "fk_messages_tenant_conversation",
        "fk_messages_tenant_membership",
        "fk_messages_conversation_owner",
        "fk_message_citations_tenant_message_role",
        "fk_message_citations_tenant_document",
        "fk_message_citations_document_version",
        "fk_message_citations_tenant_source",
        "fk_message_citations_tenant_document_source",
        "uq_documents_tenant_document_source",
        "uq_conversations_tenant_conversation_owner",
        "ck_messages_role_shape",
        "ck_message_citations_assistant",
    ):
        assert f'"{constraint_name}"' in migration_text
    for status in (
        "ANSWERED",
        "PARTIAL",
        "UNVERIFIED",
        "NO_SOURCE",
        "TOOL_FAILED",
        "DENIED",
        "UNANSWERED",
    ):
        assert f"'{status}'" in migration_text
    for banned_column in (
        "runtime_segment_id",
        "runtime_mapping_id",
        "chunk_text",
        "embedding",
        "token",
    ):
        assert f'"{banned_column}"' not in migration_text


def test_sprint3_line_linking_foundation_migration_contract() -> None:
    path = VERSIONS_DIR / "0016_line_linking_foundation.py"
    assert path.exists()
    migration_text = path.read_text(encoding="utf-8")

    assert _literal_assignment(path, "down_revision") == "0015_answer_runtime_binding"
    for table_name in ("line_channel_bindings", "line_account_link_sessions"):
        assert f'"{table_name}"' in migration_text
    for constraint_name in (
        "uq_memberships_tenant_membership_user",
        "uq_identity_links_user_link",
        "fk_line_channel_bindings_tenant_secret",
        "fk_line_channel_bindings_tenant_access_token",
        "uq_line_channel_bindings_destination",
        "ck_line_channel_bindings_credentials_distinct",
        "ck_line_channel_bindings_active_complete",
        "fk_line_link_sessions_tenant_binding",
        "fk_line_link_sessions_tenant_membership_user",
        "fk_line_link_sessions_user_identity_link",
        "uq_line_link_sessions_nonce_digest",
        "ck_line_link_sessions_expiry_window",
        "ck_line_link_sessions_completion_window",
        "ck_line_link_sessions_state_shape",
        "uq_line_link_sessions_one_pending",
    ):
        assert f'"{constraint_name}"' in migration_text
    for status in (
        "PROVISIONING",
        "ACTIVE",
        "FAILED",
        "RETIRED",
        "PENDING",
        "CONSUMED",
        "EXPIRED",
    ):
        assert f"'{status}'" in migration_text
    for banned_column in (
        "raw_nonce",
        "link_token",
        "line_user_id",
        "webhook_body",
        "reply_token",
    ):
        assert f'"{banned_column}"' not in migration_text


def test_sprint3_line_link_handoff_migration_contract() -> None:
    path = VERSIONS_DIR / "0017_line_link_handoff.py"
    assert path.exists()
    migration_text = path.read_text(encoding="utf-8")

    assert _literal_assignment(path, "down_revision") == "0016_line_linking_foundation"
    for column_name in ("handoff_digest", "redirect_committed_at"):
        assert f'"{column_name}"' in migration_text
    for constraint_name in (
        "ck_line_link_sessions_handoff_digest",
        "ck_line_link_sessions_pending_handoff",
        "ck_line_link_sessions_redirect_requires_handoff",
        "ck_line_link_sessions_redirect_window",
        "ck_line_link_sessions_handoff_terminal_authorized",
        "ck_line_link_sessions_handoff_terminal_commit",
        "uq_line_link_sessions_handoff_digest",
    ):
        assert f'"{constraint_name}"' in migration_text

    assert "status <> 'PENDING' OR handoff_digest IS NOT NULL" in migration_text
    assert "handoff_digest ~ '^[0-9a-f]{64}$'" in migration_text
    assert 'postgresql_where=sa.text("handoff_digest IS NOT NULL")' in migration_text
    assert "status = 'PENDING' AND handoff_digest IS NULL" in migration_text
    assert "status = 'PENDING' AND handoff_digest IS NOT NULL" in migration_text
    assert "GREATEST(created_at, transaction_timestamp())" in migration_text
    assert migration_text.index("status = 'PENDING' AND handoff_digest IS NULL") < (
        migration_text.index('"ck_line_link_sessions_pending_handoff"')
    )


def test_current_delivery_mode_narrowing_migration_contract() -> None:
    path = VERSIONS_DIR / "0018_narrow_deployment_modes.py"
    assert path.exists()
    migration_text = path.read_text(encoding="utf-8")

    assert _literal_assignment(path, "down_revision") == "0017_line_link_handoff"
    assert "cannot narrow deployment modes while SAAS deployments exist" in migration_text
    assert migration_text.index("WHERE deployment_mode = 'SAAS'") < migration_text.index(
        'op.drop_constraint("ck_deployments_deployment_mode"'
    )
    assert "deployment_mode IN ('CUSTOMER_OWNED_CLOUD_PRIVATE', 'ON_SITE')" in migration_text
    assert "deployment_mode IN ('SAAS', 'CUSTOMER_OWNED_CLOUD_PRIVATE', 'ON_SITE')" in migration_text
    assert "UPDATE deployments" not in migration_text
    assert "DELETE FROM deployments" not in migration_text


def test_line_cross_identity_rebind_migration_contract() -> None:
    path = VERSIONS_DIR / "0023_line_cross_identity_rebind.py"
    assert path.exists()
    migration_text = path.read_text(encoding="utf-8")

    assert _literal_assignment(path, "down_revision") == "0022_line_account_link_intents"
    assert "fk_line_link_sessions_user_identity_link" in migration_text
    assert "fk_line_link_sessions_identity_link" in migration_text
    assert "cross-user rebind history exists" in migration_text
    assert "identity_link_id IS NOT NULL" in migration_text
