from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "restore_auth_smoke",
    ROOT / "scripts" / "restore-auth-smoke.py",
)
assert SPEC and SPEC.loader
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


def test_restore_auth_probe_uses_confidential_client_not_password_grant(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    credential = tmp_path / "oidc.json"
    credential.write_text(
        json.dumps(
            {
                "realm": "aibox",
                "client_id": "ai-box-restore-test",
                "client_secret": "test-client-secret-not-real",
            }
        ),
        encoding="utf-8",
    )
    calls: list[dict[str, str]] = []
    receipts = tmp_path / "receipts"
    receipts.mkdir(mode=0o700)
    receipt = receipts / "identity-auth.json"
    restore_test_id = str(uuid4())

    def post_form(_url: str, values: dict[str, str]):
        calls.append(values)
        return {"access_token": "test-token-never-printed"}

    monkeypatch.setattr(module, "post_form", post_form)
    monkeypatch.setattr(
        module,
        "get_json",
        lambda url, _token=None: {
            "status": "HEALTHY",
            "checks": {"database": True, "keycloak": True},
        }
        if url.endswith("/health")
        else {"tenant_id": "tenant-1"},
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "restore-auth-smoke.py",
            str(credential),
            "--keycloak-origin",
            "http://keycloak:8080",
            "--gateway-origin",
            "http://gateway:8000",
            "--expected-tenant-id",
            "tenant-1",
            "--receipt",
            str(receipt),
            "--restore-test-id",
            restore_test_id,
        ],
    )

    assert module.main() == 0
    assert calls == [
        {
            "grant_type": "client_credentials",
            "client_id": "ai-box-restore-test",
            "client_secret": "test-client-secret-not-real",
        }
    ]
    output = capsys.readouterr().out
    assert output == "RESTORE_OIDC_AND_PRODUCT_AUTHORIZATION:PASS\n"
    assert "test-token" not in output
    assert "client-secret" not in output
    assert json.loads(receipt.read_bytes())["probe_type"] == "IDENTITY_AUTH"


def test_restore_auth_probe_rejects_user_password_credential_shape(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    credential = tmp_path / "oidc.json"
    credential.write_text(
        json.dumps(
            {
                "realm": "aibox",
                "client_id": "ai-box-web",
                "username": "user",
                "password": "must-not-be-used",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "restore-auth-smoke.py",
            str(credential),
            "--keycloak-origin",
            "http://keycloak:8080",
            "--gateway-origin",
            "http://gateway:8000",
            "--expected-tenant-id",
            "tenant-1",
            "--receipt",
            str(tmp_path / "unused.json"),
            "--restore-test-id",
            str(uuid4()),
        ],
    )

    assert module.main() == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "must-not-be-used" not in output.err
    assert "RESTORE_OIDC_CREDENTIAL_CONTRACT_INVALID" not in output.err
