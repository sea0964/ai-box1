"""Backup194 closed terminal fact contract; no provider or database substitutes."""
import hashlib
import importlib
import json
import os
from pathlib import Path

import pytest


def fact():
    return dict(fact_schema_version=1,
                backup_run_id="11111111-1111-4111-8111-111111111111",
                tenant_id="22222222-2222-4222-8222-222222222222",
                deployment_id="33333333-3333-4333-8333-333333333333",
                target_id="44444444-4444-4444-8444-444444444444",
                started_at="2026-10-03T01:00:00Z",
                finished_at="2026-10-03T01:01:00Z", status="SUCCEEDED",
                backup_type="AUTHORITATIVE", size_bytes=None,
                restore_point_id="a" * 64, integrity_check_status="PASSED",
                encryption_status="VERIFIED", error_class=None, error_code=None,
                source_commit_sha="b" * 40, release="v1-test")


def service():
    assert importlib.util.find_spec("app.backup_run_service"), "BackupRun fact validator missing"
    return importlib.import_module("app.backup_run_service")


def test_fact_canonical_digest_is_stable_and_utf8():
    svc = service()
    value = fact()
    value["release"] = "測試-v1"
    expected = json.dumps(value, ensure_ascii=False, allow_nan=False,
                          sort_keys=True, separators=(",", ":")).encode()
    canonical, digest = svc.validate_terminal_fact(expected)
    assert canonical == value
    assert digest == hashlib.sha256(expected).hexdigest()
    assert svc.validate_terminal_fact(expected)[1] == digest


@pytest.mark.parametrize("field,value", [
    ("extra", "secret"), ("fact_schema_version", True),
    ("status", "RUNNING"), ("backup_type", "DERIVED"),
    ("size_bytes", True), ("size_bytes", -1), ("size_bytes", 2**63),
    ("restore_point_id", "A" * 64), ("restore_point_id", None),
    ("integrity_check_status", "PENDING"), ("encryption_status", "PENDING"),
    ("error_code", "OPERATOR_FAILED"), ("source_commit_sha", "unknown"),
    ("tenant_id", "{22222222-2222-4222-8222-222222222222}"),
    ("started_at", "2026-10-03T01:00:00+00:00"),
    ("finished_at", "2026-10-03T00:59:00Z"),
])
def test_fact_rejects_invalid_shape(field, value):
    svc = service()
    payload = fact()
    payload[field] = value
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    with pytest.raises(svc.BackupFactError):
        svc.validate_terminal_fact(raw)


@pytest.mark.parametrize("mutation", ["duplicate", "nan", "newline", "pretty", "missing"])
def test_fact_rejects_noncanonical_serialization(mutation):
    svc = service()
    payload = fact()
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    if mutation == "duplicate":
        raw = b'{"status":"SUCCEEDED",' + raw[1:]
    elif mutation == "nan":
        raw = raw.replace(b'"size_bytes":null', b'"size_bytes":NaN')
    elif mutation == "newline":
        raw += b"\n"
    elif mutation == "pretty":
        raw = json.dumps(payload, indent=2).encode()
    else:
        del payload["size_bytes"]
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    with pytest.raises(svc.BackupFactError):
        svc.validate_terminal_fact(raw)


@pytest.mark.parametrize("code,category", [
    ("DUMP_FAILED", "EXECUTION"), ("SNAPSHOT_FAILED", "EXECUTION"),
    ("OPERATOR_FAILED", "EXECUTION"), ("INTEGRITY_FAILED", "INTEGRITY"),
    ("INTERRUPTED", "INTERRUPTED"),
])
def test_failed_fact_requires_closed_matching_error(code, category):
    svc = service()
    payload = fact()
    payload.update(status="FAILED", restore_point_id=None,
                   integrity_check_status="PENDING", encryption_status="PENDING",
                   error_class=category, error_code=code)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    assert svc.validate_terminal_fact(raw)[0] == payload
    payload["error_class"] = "RAW_EXCEPTION"
    with pytest.raises(svc.BackupFactError):
        svc.validate_terminal_fact(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())


def publisher():
    path = Path(__file__).parents[1] / "scripts/backup_run_publisher.py"
    assert path.exists(), "controlled local publisher is missing"
    spec = importlib.util.spec_from_file_location("backup197_publisher", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("bad", [None, "different", "mode", "owner", "symlink", "parent"])
def test_handoff199_atomic_private_no_clobber(tmp_path, bad):
    pub = publisher()
    writer = getattr(pub, "write_start_handoff", None)
    assert callable(writer), "frozen private start handoff missing"
    root = tmp_path / "runs"
    root.mkdir(mode=0o700)
    payload = b'{"frozen":"test"}'
    run_id = "11111111-1111-4111-8111-111111111111"
    path = root / (run_id + ".start.json")
    assert writer(root, run_id, payload, expected_uid=os.getuid()) == "CREATED"
    assert path.read_bytes() == payload and path.stat().st_mode & 0o777 == 0o600
    assert writer(root, run_id, payload, expected_uid=os.getuid()) == "REUSED"
    if bad is None:
        assert sorted(p.name for p in root.iterdir()) == [path.name]
        return
    if bad == "different":
        payload = b'{"frozen":"different"}'
    if bad == "mode":
        path.chmod(0o400)
    if bad == "symlink":
        original = root / "original"
        path.rename(original)
        path.symlink_to(original)
    if bad == "parent":
        root.chmod(0o755)
    with pytest.raises(service().BackupFactError):
        writer(root, run_id, payload, expected_uid=os.getuid()+1 if bad == "owner" else os.getuid())


@pytest.mark.parametrize("mode", [0o400, 0o600])
def test_custody_private_regular_file_accepts_expected_owner(tmp_path, mode):
    pub = publisher()
    path = tmp_path / "private.json"
    raw = b'{"deployment_id":"33333333-3333-4333-8333-333333333333","target_id":"44444444-4444-4444-8444-444444444444","tenant_id":"22222222-2222-4222-8222-222222222222"}'
    path.write_bytes(raw)
    path.chmod(mode)
    assert pub.read_private(path, expected_uid=os.getuid()) == raw
    assert str(pub.read_scope(path, expected_uid=os.getuid())["tenant_id"]) == "22222222-2222-4222-8222-222222222222"


@pytest.mark.parametrize("bad", ["symlink", "readable", "owner", "extra", "missing", "duplicate", "pretty", "uuid"])
def test_custody_rejects_invalid_file_or_scope(tmp_path, bad):
    pub = publisher()
    path = tmp_path / "private.json"
    value = {k: fact()[k] for k in ("tenant_id", "deployment_id", "target_id")}
    if bad == "extra":
        value["secret"] = "PRIVATE_SENTINEL"
    if bad == "missing":
        del value["target_id"]
    if bad == "uuid":
        value["tenant_id"] = "not-a-uuid"
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    if bad == "duplicate":
        raw = b'{"tenant_id":"duplicate",' + raw[1:]
    if bad == "pretty":
        raw += b"\n"
    path.write_bytes(raw)
    path.chmod(0o644 if bad == "readable" else 0o600)
    if bad == "symlink":
        link = tmp_path / "link"
        link.symlink_to(path)
        path = link
    with pytest.raises(service().BackupFactError):
        pub.read_scope(path, expected_uid=os.getuid() + 1 if bad == "owner" else os.getuid())


def test_custody_cli_no_scope_override_and_safe_error(tmp_path, capsys):
    pub = publisher()
    assert pub.EXPECTED_SCOPE_PATH == Path("/etc/ai-box/backup-expected-scope.json")
    for override in ("--tenant-id", "--deployment-id", "--target-id", "--scope-file"):
        with pytest.raises(SystemExit):
            pub.parser().parse_args(["start", override, "PRIVATE_SENTINEL"])
    capsys.readouterr()
    assert pub.main(["terminal", "--result-file", str(tmp_path / "PRIVATE_SENTINEL")]) == 2
    captured = capsys.readouterr()
    assert "PRIVATE_SENTINEL" not in captured.out + captured.err
    assert "BACKUP_PUBLISHER:FAIL:" in captured.err
