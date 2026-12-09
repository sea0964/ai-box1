"""The distributable Customer Data Plane stays independent of private management."""
from __future__ import annotations

import ast
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_ROOTS = ("operations", "operations-web", "operations-safety", "operations-contracts", "archives")
PRIVATE_MODULES = {"operations_app", "safety_authority", "dify_dataset_service_authority_recovery"}
PRIVATE_OPERATOR_FILES = (
    "gateway/app/dify_dataset_service_authority_recovery.py",
    "scripts/demo-gdrive-zero-role-identity-fixture.py",
    "scripts/provision-demo-line-human-identity.py",
    "scripts/vps1-remediate-dify-product-ownership.py",
    "tests/test_demo_gdrive_zero_role_identity_fixture.py",
    "tests/test_demo_line_human_identity_database.py",
    "tests/test_demo_line_human_identity_operator.py",
    "tests/test_demo_line_keycloak_loopback_topology.py",
    "tests/test_dify_dataset_service_authority_recovery.py",
    "tests/test_vps1_dify_product_ownership_remediation_database.py",
)


def test_private_management_payloads_are_not_in_customer_tree() -> None:
    assert all(not (ROOT / name).exists() for name in PRIVATE_ROOTS)


def test_private_operator_payloads_are_not_in_customer_tree() -> None:
    present = [name for name in PRIVATE_OPERATOR_FILES if (ROOT / name).exists() or (ROOT / name).is_symlink()]
    assert not present


def test_public_preprod_has_no_private_recovery_metadata() -> None:
    source = (ROOT / "scripts/cloud-private-preprod.sh").read_text(encoding="utf-8")
    assert "DIFY_DATASET_SERVICE_AUTHORITY_" not in source
    assert "PROCESS_DIFY_AUTHORITY_" not in source


def test_customer_gateway_has_no_private_imports() -> None:
    for source in (ROOT / "gateway/app").rglob("*.py"):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [part for alias in node.names for part in alias.name.split(".")]
            elif isinstance(node, ast.ImportFrom):
                modules = (node.module or "").split(".")
                modules.extend(alias.name for alias in node.names)
            else:
                continue
            assert not PRIVATE_MODULES.intersection(modules), source.relative_to(ROOT)


def test_customer_compose_does_not_require_management_services() -> None:
    for path in (ROOT / "deploy/cloud-private").glob("compose*.yaml"):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        services = document.get("services", {})
        for name, service in services.items():
            assert name not in PRIVATE_ROOTS
            depends_on = service.get("depends_on", {})
            assert not set(PRIVATE_ROOTS).intersection(depends_on)
            for volume in service.get("volumes", []):
                assert not any(part in str(volume) for part in PRIVATE_ROOTS)


def test_public_compliance_policy_keeps_its_canonical_source() -> None:
    name = "TW_MOEA_IDA_2026_V1.policy.json"
    canonical = ROOT / "compliance-evidence/tw-gov" / name
    runtime = ROOT / "gateway/app/compliance_policies" / name
    assert canonical.read_bytes() == runtime.read_bytes()
