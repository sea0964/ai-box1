from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "gateway" / "alembic" / "versions" / "0021_nas_smb_source_scope.py"
MODELS = ROOT / "gateway" / "app" / "models.py"


def _literal(name: str) -> str | None:
    tree = ast.parse(MIGRATION.read_text(encoding="utf-8"), filename=str(MIGRATION))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == name and isinstance(node.value, ast.Constant):
                return node.value.value
    return None


def test_nas_scope_migration_extends_only_existing_closed_constraints() -> None:
    assert MIGRATION.exists()
    text = MIGRATION.read_text(encoding="utf-8")
    assert _literal("revision") == "0021_nas_smb_source_scope"
    assert _literal("down_revision") == "0020_external_source_mapping"
    assert "scope_kind IN ('GOOGLE_DRIVE_FOLDER','SMB_SHARE')" in text
    assert "status IN ('ACTIVE','RECONCILE_REQUIRED','DELETED')" in text
    for forbidden in ("create_table", "add_column", "credential_ref", "password", "token"):
        assert forbidden not in text.lower()


def test_orm_constraints_match_migration_without_new_product_tables() -> None:
    text = MODELS.read_text(encoding="utf-8")
    assert "scope_kind IN ('GOOGLE_DRIVE_FOLDER','SMB_SHARE')" in text
    assert "status IN ('ACTIVE','RECONCILE_REQUIRED','DELETED')" in text
    assert "class Nas" not in text
