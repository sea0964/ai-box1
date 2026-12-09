from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "prepare-interactive-tenant-admin-invitation.py"
WRAPPER = ROOT / "scripts" / "cloud-private-preprod.sh"


def test_operator_script_is_present_and_contains_no_network_or_keycloak_admin_path() -> None:
    assert SCRIPT.is_file()
    text = SCRIPT.read_text(encoding="utf-8")
    ast.parse(text)
    for forbidden in (
        "requests",
        "urllib",
        "keycloak_admin",
        "admin/realms",
        "BOOTSTRAP_TOKEN",
        "DIFY",
        "GOOGLE",
    ):
        assert forbidden not in text


def test_claim_token_is_generated_inside_product_and_written_only_to_exclusive_0600_file() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    wrapper = WRAPPER.read_text(encoding="utf-8")

    assert "prepare_first_interactive_admin_invitation" in text
    assert "invitation.claim_token" in text
    assert "os.O_EXCL" in text
    assert "0o600" in text
    assert "json.dump" in text
    assert '"invitation_id"' in text
    assert '"claim_token"' in text
    assert "AI_BOX_TENANT_ADMIN_CLAIM_TOKEN" not in text + wrapper
    assert "claim_token=" not in wrapper


def test_wrapper_exposes_one_narrow_action_and_redacts_secret_output() -> None:
    text = WRAPPER.read_text(encoding="utf-8")

    assert "prepare-interactive-tenant-admin-invitation" in text
    assert "AI_BOX_ENROLLMENT_TENANT_ID" in text
    assert "AI_BOX_ENROLLMENT_DEPLOYMENT_ID" in text
    assert "AI_BOX_ENROLLMENT_KEYCLOAK_SUBJECT" in text
    assert "AI_BOX_ENROLLMENT_ADMIN_DISPLAY_NAME" in text
    assert "AI_BOX_ENROLLMENT_RECOVERY_RECEIPT_SHA256" in text
    assert "AI_BOX_ENROLLMENT_CLAIM_ENVELOPE_OUTPUT" in text
    assert "AI_BOX_SOURCE_COMMIT_SHA" in text
    assert "ENROLLMENT_INVITATION_PREPARED=PASS" in SCRIPT.read_text(encoding="utf-8")
    assert "CLAIM_TOKEN=" not in text
