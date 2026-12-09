from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from app.restore_test_contract import (
    RestoreTestResultError,
    canonical_json_bytes,
    load_restore_test_result,
)


SHA = "a" * 40


def valid_result(*, restore_test_id: str, tenant_id: str, deployment_id: str) -> dict[str, object]:
    return {
        "format": "AI_BOX_ACTUAL_RESTORE_TEST_RESULT",
        "version": 1,
        "restore_test_id": restore_test_id,
        "backup_run_id": str(uuid4()),
        "tenant_id": tenant_id,
        "deployment_id": deployment_id,
        "deployment_mode": "CUSTOMER_OWNED_CLOUD_PRIVATE",
        "source_commit_sha": SHA,
        "source_release": "1.2.3",
        "policy_version": "TW_MOEA_IDA_2026_V1",
        "backup_manifest_sha256": "b" * 64,
        "restic_snapshot_id": "c" * 64,
        "postgres_restore": "PASS",
        "schema_integrity": "PASS",
        "original_integrity": "PASS",
        "secret_rebind_probe": "PASS",
        "keycloak_restore": "PASS",
        "oidc_login_probe": "PASS",
        "gateway_health": "PASS",
        "product_authorization_probe": "PASS",
        "pgqueuer_state": "PASS",
        "line_replay_fence": "PASS",
        "runtime_backup_used": False,
        "runtime_rebuild_required": True,
        "runtime_rebuild_status": "REQUIRED_NOT_EXECUTED",
        "status": "PASS",
        "started_at": "2028-03-01T00:00:00Z",
        "finished_at": "2028-03-01T00:05:00Z",
    }


def write_result(root: Path, result: dict[str, object]) -> Path:
    path = root / str(result["restore_test_id"]) / "result.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(canonical_json_bytes(result))
    path.chmod(0o600)
    return path


def test_loads_only_closed_canonical_pass_result(tmp_path: Path) -> None:
    restore_test_id = str(uuid4())
    tenant_id = str(uuid4())
    deployment_id = str(uuid4())
    result = valid_result(
        restore_test_id=restore_test_id,
        tenant_id=tenant_id,
        deployment_id=deployment_id,
    )
    write_result(tmp_path, result)

    loaded = load_restore_test_result(
        tmp_path,
        restore_test_id,
        expected_owner_uid=os.getuid(),
    )

    assert loaded.tenant_id == tenant_id
    assert loaded.deployment_id == deployment_id
    assert loaded.artifact_sha256 == __import__("hashlib").sha256(
        canonical_json_bytes(result)
    ).hexdigest()


@pytest.mark.parametrize(
    "mutation",
    [
        lambda value: value.update(extra="forbidden"),
        lambda value: value.update(status="FAIL"),
        lambda value: value.update(runtime_backup_used=True),
        lambda value: value.update(runtime_rebuild_required=False),
        lambda value: value.update(secret_rebind_probe="FAIL"),
        lambda value: value.update(source_commit_sha="not-a-sha"),
        lambda value: value.update(restic_snapshot_id="../snapshot"),
        lambda value: value.update(deployment_mode="SAAS"),
    ],
)
def test_rejects_nonpassing_or_open_result_contract(tmp_path: Path, mutation) -> None:
    restore_test_id = str(uuid4())
    result = valid_result(
        restore_test_id=restore_test_id,
        tenant_id=str(uuid4()),
        deployment_id=str(uuid4()),
    )
    mutation(result)
    write_result(tmp_path, result)

    with pytest.raises(RestoreTestResultError):
        load_restore_test_result(tmp_path, restore_test_id, expected_owner_uid=os.getuid())


def test_rejects_noncanonical_duplicate_and_oversized_result(tmp_path: Path) -> None:
    restore_test_id = str(uuid4())
    result = valid_result(
        restore_test_id=restore_test_id,
        tenant_id=str(uuid4()),
        deployment_id=str(uuid4()),
    )
    path = write_result(tmp_path, result)

    path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    with pytest.raises(RestoreTestResultError):
        load_restore_test_result(tmp_path, restore_test_id, expected_owner_uid=os.getuid())

    path.write_text('{"format":"x","format":"y"}', encoding="utf-8")
    with pytest.raises(RestoreTestResultError):
        load_restore_test_result(tmp_path, restore_test_id, expected_owner_uid=os.getuid())

    path.write_bytes(b"x" * 65_537)
    with pytest.raises(RestoreTestResultError):
        load_restore_test_result(tmp_path, restore_test_id, expected_owner_uid=os.getuid())


def test_rejects_symlink_wrong_owner_mode_and_path_traversal(tmp_path: Path) -> None:
    restore_test_id = str(uuid4())
    result = valid_result(
        restore_test_id=restore_test_id,
        tenant_id=str(uuid4()),
        deployment_id=str(uuid4()),
    )
    path = write_result(tmp_path, result)

    path.chmod(0o640)
    with pytest.raises(RestoreTestResultError):
        load_restore_test_result(tmp_path, restore_test_id, expected_owner_uid=os.getuid())
    path.chmod(0o600)

    with pytest.raises(RestoreTestResultError):
        load_restore_test_result(tmp_path, "../not-a-uuid", expected_owner_uid=os.getuid())
    with pytest.raises(RestoreTestResultError):
        load_restore_test_result(tmp_path, restore_test_id, expected_owner_uid=os.getuid() + 1)

    real = tmp_path / "real.json"
    real.write_bytes(path.read_bytes())
    real.chmod(0o600)
    path.unlink()
    path.symlink_to(real)
    with pytest.raises(RestoreTestResultError):
        load_restore_test_result(tmp_path, restore_test_id, expected_owner_uid=os.getuid())
