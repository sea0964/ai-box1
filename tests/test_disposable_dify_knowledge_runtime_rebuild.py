from __future__ import annotations

import importlib.util
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import shlex
import subprocess
import sys
import threading
import time
from types import ModuleType

import pytest


ROOT = Path(__file__).resolve().parents[1]
PYTHON_VALIDATOR = ROOT / "scripts" / "validate-dify-knowledge-runtime-rebuild.py"
SHELL_VALIDATOR = ROOT / "scripts" / "verify-dify-knowledge-runtime-rebuild.sh"


def test_stale_rebuild_wrapper_does_not_select_target_profile():
    script = SHELL_VALIDATOR.read_text()
    assert "--runtime-profile" not in script
    assert "AI_BOX_RUNTIME_REBUILD_RUNTIME_PROFILE" not in script


def test_bootstrap_and_reconcile_preserve_distinct_failure_receipts():
    script = SHELL_VALIDATOR.read_text()
    assert '|| fail_operator_receipt "${BOOTSTRAP_RESULT}" "BOOTSTRAP_FAILED"' in script
    assert '|| fail_operator_receipt "${RECONCILE_RESULT}" "RECONCILE_FAILED"' in script


@pytest.mark.parametrize("stderr,expected", [
    ("STOP=DIFY_CONSOLE_CREDENTIAL_UNAVAILABLE\n", "DIFY_CONSOLE_CREDENTIAL_UNAVAILABLE"),
    ("STOP=unsafe/value\n", "BOOTSTRAP_FAILED"),
    ("STOP=ONE\nSTOP=TWO\n", "BOOTSTRAP_FAILED"),
])
def test_bootstrap_stderr_safe_code(tmp_path, stderr, expected):
    receipt = tmp_path / "receipt.json"
    receipt.write_text("")
    error = tmp_path / "error.txt"
    error.write_text(stderr)
    result = _run_bash(tmp_path, _shell_functions("fail_operator_receipt") + '\n'
        + 'fail() { printf "%s\\n" "$1"; exit 2; }\n'
        + f'fail_operator_receipt {shlex.quote(str(receipt))} BOOTSTRAP_FAILED {shlex.quote(str(error))}\n')
    assert result.returncode == 2
    assert result.stdout.strip() == expected


def test_owner_readiness_timeout_preserves_sanitized_disposable_service_status(tmp_path):
    diagnostic = tmp_path / "result" / "runtime-id.dify-status.tsv"
    diagnostic.parent.mkdir(mode=0o700)
    result = _run_bash(
        tmp_path,
        _shell_functions("capture_dify_failure_status", "fail_operator_receipt")
        + "\n"
        + "docker() {\n"
        + '  [[ "$1" == inspect ]] || return 1\n'
        + '  case "${@: -1}" in\n'
        + '    *-api-1) printf "running 0 false 0 healthy\\n" ;;\n'
        + '    *-plugin_daemon-1) printf "restarting 1 false 17 none\\n" ;;\n'
        + '    *) return 1 ;;\n'
        + "  esac\n"
        + "}\n"
        + 'fail() { printf "%s\\n" "$1"; exit 2; }\n'
        + f"RESULT_ROOT={shlex.quote(str(diagnostic.parent))}\n"
        + "TEST_ID=runtime-id\n"
        + "PROJECT_NAME=aibox-rr-runtime-id\n"
        + f"printf '' > {shlex.quote(str(tmp_path / 'receipt.json'))}\n"
        + f"printf 'STOP=DIFY_OWNER_READINESS_TIMEOUT\\n' > {shlex.quote(str(tmp_path / 'stderr.txt'))}\n"
        + f"fail_operator_receipt {shlex.quote(str(tmp_path / 'receipt.json'))} BOOTSTRAP_FAILED {shlex.quote(str(tmp_path / 'stderr.txt'))}\n",
    )
    assert result.returncode == 2
    assert result.stdout.strip() == "DIFY_OWNER_READINESS_TIMEOUT"
    assert diagnostic.exists()
    assert diagnostic.stat().st_mode & 0o777 == 0o600
    rows = diagnostic.read_text(encoding="ascii").splitlines()
    assert rows[0] == "service status exit_code oom_killed restarts health"
    assert "api running 0 false 0 healthy" in rows
    assert "plugin_daemon restarting 1 false 17 none" in rows
    assert "password" not in diagnostic.read_text(encoding="ascii").lower()


@pytest.mark.parametrize("payload,expected", [
    ('{"status":"BLOCKED","stop_code":"OPERATOR_UNAVAILABLE"}', "OPERATOR_UNAVAILABLE"),
    ('{"status":"BLOCKED","stop_code":"GOOGLE_DRIVE:AUTH_FAILED"}', "GOOGLE_DRIVE:AUTH_FAILED"),
    ('{"stop_code":"secret/value"}', "RECONCILE_INVENTORY_FAILED"),
    ('not json', "RECONCILE_INVENTORY_FAILED"),
])
def test_operator_failure_preserves_safe_code(tmp_path, payload, expected):
    receipt = tmp_path / "receipt.json"
    receipt.write_text(payload)
    result = _run_bash(tmp_path, _shell_functions("fail_operator_receipt") + '\n'
        + 'fail() { printf "%s\\n" "$1"; exit 2; }\n'
        + f'fail_operator_receipt {shlex.quote(str(receipt))} RECONCILE_INVENTORY_FAILED\n')
    assert result.returncode == 2
    assert result.stdout.strip() == expected


def _shell_functions(*names: str) -> str:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    chunks: list[str] = []
    for name in names:
        match = re.search(
            rf"(?ms)^{re.escape(name)}\(\) \{{\n.*?(?=^[A-Za-z_][A-Za-z0-9_]*\(\) \{{|^\[\[ \"\$\(id -u\))",
            script,
        )
        assert match is not None, f"missing shell function: {name}"
        chunks.append(match.group(0).rstrip())
    return "\n\n".join(chunks)


def _run_bash(
    tmp_path: Path,
    body: str,
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    script = tmp_path / "probe.sh"
    script.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body, encoding="utf-8")
    script.chmod(0o700)
    clean_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LC_ALL": "C",
    }
    clean_env.update(env or {})
    return subprocess.run(
        ["bash", str(script)],
        cwd=tmp_path,
        env=clean_env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_rebuild_stages_restored_authoritative_original_for_upload_replay(tmp_path: Path) -> None:
    restored = tmp_path / "restore" / "backup-set" / "originals" / "tenant" / "file.pdf"
    restored.parent.mkdir(parents=True)
    restored.write_bytes(b"original upload bytes")
    staged = tmp_path / "staged"
    staged.mkdir()
    result = _run_bash(
        tmp_path,
        _shell_functions("stage_authoritative_originals")
        + '\nfail() { printf "%s\\n" "$1" >&2; exit 2; }\n'
        + f"RESTORE_ROOT={shlex.quote(str(tmp_path / 'restore'))}\n"
        + f"ORIGINAL_ROOT={shlex.quote(str(staged))}\n"
        + "stage_authoritative_originals\n",
        env={"AI_BOX_RUNTIME_REBUILD_REQUIRE_ORIGINALS": "1"},
    )
    assert result.returncode == 0, result.stderr
    assert (staged / "tenant" / "file.pdf").read_bytes() == b"original upload bytes"
    assert restored.read_bytes() == b"original upload bytes"


@pytest.mark.parametrize("source_state", ["missing", "symlink", "empty"])
def test_rebuild_stops_before_replay_without_safe_originals(
    tmp_path: Path, source_state: str
) -> None:
    source = tmp_path / "restore" / "backup-set" / "originals"
    source.parent.mkdir(parents=True)
    if source_state == "symlink":
        outside = tmp_path / "outside"
        outside.mkdir()
        source.symlink_to(outside, target_is_directory=True)
    elif source_state == "empty":
        source.mkdir()
    staged = tmp_path / "staged"
    staged.mkdir()
    result = _run_bash(
        tmp_path,
        _shell_functions("stage_authoritative_originals")
        + '\nfail() { printf "%s\\n" "$1" >&2; exit 2; }\n'
        + f"RESTORE_ROOT={shlex.quote(str(tmp_path / 'restore'))}\n"
        + f"ORIGINAL_ROOT={shlex.quote(str(staged))}\n"
        + "stage_authoritative_originals\n",
        env={"AI_BOX_RUNTIME_REBUILD_REQUIRE_ORIGINALS": "1"},
    )
    assert result.returncode == 2
    assert (
        "RESTORED_ORIGINALS_UNSAFE" if source_state == "symlink"
        else "RESTORED_ORIGINALS_UNAVAILABLE"
    ) in result.stderr


def test_external_source_only_rebuild_allows_no_originals(tmp_path: Path) -> None:
    restored = tmp_path / "restore" / "backup-set" / "originals"
    restored.mkdir(parents=True)
    staged = tmp_path / "staged"
    staged.mkdir()
    result = _run_bash(
        tmp_path,
        _shell_functions("stage_authoritative_originals")
        + '\nfail() { printf "%s\\n" "$1" >&2; exit 2; }\n'
        + f"RESTORE_ROOT={shlex.quote(str(tmp_path / 'restore'))}\n"
        + f"ORIGINAL_ROOT={shlex.quote(str(staged))}\n"
        + "stage_authoritative_originals\n",
    )
    assert result.returncode == 0, result.stderr


def test_rebuild_stages_originals_before_creating_disposable_resources() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    restored = script.index('CURRENT_STAGE="BACKUP_PAYLOAD_RESTORE"')
    staged = script.index("stage_authoritative_originals", restored)
    created = script.index('CURRENT_STAGE="DISPOSABLE_RESOURCE_CREATE"', staged)
    assert restored < staged < created


def _private_file_initialization_commands(*variable_names: str) -> str:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    commands = [
        line
        for line in script.splitlines()
        if line.startswith("install -m 600 /dev/null ")
        and any(f'"${{{name}}}"' in line for name in variable_names)
    ]
    for name in variable_names:
        assert sum(f'"${{{name}}}"' in command for command in commands) == 1
    return "\n".join(commands)


def _target_profile_assignments() -> str:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    variable_names = (
        "BACKUP_RUN_ID",
        "RESTIC_SNAPSHOT_ID",
        "BACKUP_MANIFEST_SHA256",
        "BACKED_UP_PRODUCT_SHA",
        "LIVE_DEPLOYED_SHA",
        "EXPECTED_SCHEMA",
    )
    assignments = [
        line
        for line in script.splitlines()
        if any(line.startswith(f"{name}=") for name in variable_names)
    ]
    for name in variable_names:
        assert sum(line.startswith(f"{name}=") for line in assignments) == 1
    return "\n".join(assignments)


def _live_project_assignments() -> str:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    names = ("LIVE_PRODUCT_PROJECT", "LIVE_DIFY_PROJECT")
    assignments = [
        line for line in script.splitlines()
        if any(line.startswith(f"{name}=") for name in names)
    ]
    for name in names:
        assert sum(line.startswith(f"{name}=") for line in assignments) == 1
    return "\n".join(assignments)


def test_isolated_rebuild_uses_one_explicit_live_project_pair(tmp_path: Path) -> None:
    body = (
        _live_project_assignments()
        + "\n"
        + _shell_functions("validate_live_project_pair")
        + '\nfail() { printf "%s\\n" "$1"; exit 2; }\n'
        + 'validate_live_project_pair\nprintf "%s|%s\\n" '
        + '"$LIVE_PRODUCT_PROJECT" "$LIVE_DIFY_PROJECT"\n'
    )
    result = _run_bash(
        tmp_path,
        body,
        env={"AI_BOX_RUNTIME_REBUILD_LIVE_PRODUCT_PROJECT": "aibox-e11-initial"},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "aibox-e11-initial|aibox-e11-initial-dify"


@pytest.mark.parametrize("project", ["", "../../other", "Other_Project", "aibox-e11-initial-dify"])
def test_isolated_rebuild_rejects_invalid_live_project_before_mutation(
    tmp_path: Path, project: str
) -> None:
    body = (
        _live_project_assignments()
        + "\n"
        + _shell_functions("validate_live_project_pair")
        + '\nfail() { printf "%s\\n" "$1"; exit 2; }\n'
        + "validate_live_project_pair\n"
    )
    result = _run_bash(
        tmp_path,
        body,
        env={"AI_BOX_RUNTIME_REBUILD_LIVE_PRODUCT_PROJECT": project},
    )
    assert result.returncode == 2
    assert result.stdout.strip() == "LIVE_PRODUCT_PROJECT_INVALID"


def _current_release_profile() -> dict[str, str]:
    return {
        "AI_BOX_RUNTIME_REBUILD_BACKUP_RUN_ID": (
            "dc2993cb-822f-4f48-b74a-8ebaebe37f73"
        ),
        "AI_BOX_RUNTIME_REBUILD_RESTIC_SNAPSHOT_ID": (
            "e0911a12f85be2b5458b881fffd126c3aae0f2100435b2f386260dfa8afc2b02"
        ),
        "AI_BOX_RUNTIME_REBUILD_BACKUP_MANIFEST_SHA256": "a" * 64,
        "AI_BOX_RUNTIME_REBUILD_BACKED_UP_PRODUCT_SHA": (
            "04df348e3a8de1440438d35df5679574c1944788"
        ),
        "AI_BOX_RUNTIME_REBUILD_LIVE_DEPLOYED_SHA": (
            "04df348e3a8de1440438d35df5679574c1944788"
        ),
        "AI_BOX_RUNTIME_REBUILD_EXPECTED_SCHEMA": (
            "0022_line_account_link_intents"
        ),
    }


def _load_validator() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "validate_dify_knowledge_runtime_rebuild",
        PYTHON_VALIDATOR,
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_validator_receipt_is_closed_and_contains_no_sensitive_values() -> None:
    module = _load_validator()

    receipt = module.closed_receipt(
        action="PROBE",
        active_document_version_count=3,
        authorized_retrieval="PASS",
        same_tenant_denied="PASS_RUNTIME_NOT_CALLED",
        cross_tenant_denied="PASS_RUNTIME_NOT_CALLED",
        citation_integrity="PASS",
        idempotent_reconcile="PASS",
    )

    assert receipt == {
        "action": "PROBE",
        "active_document_version_count": 3,
        "authorized_retrieval": "PASS",
        "citation_integrity": "PASS",
        "cross_tenant_denied": "PASS_RUNTIME_NOT_CALLED",
        "format": "AI_BOX_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD",
        "idempotent_reconcile": "PASS",
        "plan_item": "PILOT-RC",
        "same_tenant_denied": "PASS_RUNTIME_NOT_CALLED",
        "schema_version": 1,
        "status": "PASS",
    }
    serialized = json.dumps(receipt, sort_keys=True).lower()
    for forbidden in (
        "token",
        "password",
        "client_secret",
        "customer_content",
        "master_key",
        "oauth",
    ):
        assert forbidden not in serialized


@pytest.mark.parametrize(
    "project_name",
    (
        "aibox-customer-preprod-dify",
        "aibox-dify",
        "docker",
        "aibox-runtime-rebuild-not-a-uuid",
        "aibox-runtime-rebuild-123e4567-e89b-42d3-a456-426614174000",
    ),
)
def test_live_or_ambiguous_dify_project_names_are_rejected(project_name: str) -> None:
    module = _load_validator()

    with pytest.raises(module.ValidationStop, match="DISPOSABLE_PROJECT_INVALID"):
        module.validate_disposable_project_name(project_name)


def test_uuid_derived_disposable_project_name_is_bounded_and_accepted() -> None:
    module = _load_validator()

    project_name = "aibox-rr-123e4567-e89b-42d3-a456-426614174000"
    assert (
        module.validate_disposable_project_name(project_name)
        == project_name
    )
    assert len(project_name) <= 63
    assert 'PREFIX="aibox-rr-${TEST_ID}"' in SHELL_VALIDATOR.read_text(
        encoding="utf-8"
    )


def test_product_sot_fingerprint_is_stable_and_runtime_independent() -> None:
    module = _load_validator()
    product_state = {
        "tenant": {"status": "ACTIVE"},
        "documents": [{"id": "b", "version": 2}, {"id": "a", "version": 1}],
        "acl": [{"subject": "TENANT", "status": "ACTIVE"}],
    }
    reordered = {
        "acl": [{"status": "ACTIVE", "subject": "TENANT"}],
        "documents": [{"version": 2, "id": "b"}, {"version": 1, "id": "a"}],
        "tenant": {"status": "ACTIVE"},
    }

    assert module.canonical_fingerprint(product_state) == module.canonical_fingerprint(
        reordered
    )
    assert len(module.canonical_fingerprint(product_state)) == 64


def test_unexpected_validator_failure_is_closed_and_redacts_detail(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _load_validator()

    def fail() -> dict[str, object]:
        raise RuntimeError("password=must-not-appear")

    monkeypatch.setattr(module, "run", fail)

    assert module.main() == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "AI_BOX_RUNTIME_REBUILD:STOP:UNEXPECTED_VALIDATION_FAILURE\n"
    )
    assert "must-not-appear" not in captured.err


def test_validator_inventory_selects_only_non_secret_credential_metadata() -> None:
    script = PYTHON_VALIDATOR.read_text(encoding="utf-8")

    assert "select(secret_records)" not in script
    selected_columns = (
        "secret_records.c.secret_id",
        "secret_records.c.tenant_id",
        "secret_records.c.secret_type",
        "secret_records.c.status",
        "secret_records.c.key_version",
        "secret_records.c.created_at",
        "secret_records.c.updated_at",
    )
    for column in selected_columns:
        assert column in script

    selection = script[
        script.index("source_credentials = db.execute(") : script.index(
            "bindings = db.scalars("
        )
    ]
    for forbidden_column in (
        "ciphertext",
        "data_nonce",
        "wrapped_dek",
        "wrap_nonce",
    ):
        assert forbidden_column not in selection

    source_metadata = script[
        script.index("source_metadata = {") : script.index(
            '"source_credential_metadata_fingerprint"'
        )
    ]
    assert '"created_at": source_credential["created_at"]' in source_metadata
    assert '"updated_at": source_credential["updated_at"]' in source_metadata


def test_validator_upload_only_mode_requires_exact_one_and_no_source_id() -> None:
    module = _load_validator()
    parser = module._parser()
    common = [
        "--action", "INVENTORY", "--tenant-id", "123e4567-e89b-42d3-a456-426614174000",
        "--deployment-id", "123e4567-e89b-42d3-a456-426614174001",
        "--knowledge-base-id", "123e4567-e89b-42d3-a456-426614174002",
        "--disposable-project-name", "aibox-rr-123e4567-e89b-42d3-a456-426614174003",
    ]
    args = parser.parse_args([*common, "--upload-only-count", "1"])
    assert module._validate_source_mode(args) == "UPLOAD"
    with pytest.raises(module.ValidationStop, match="SOURCE_SCOPE_INVALID"):
        module._validate_source_mode(parser.parse_args([
            *common, "--upload-only-count", "1", "--source-id",
            "123e4567-e89b-42d3-a456-426614174004",
        ]))
    with pytest.raises(module.ValidationStop, match="SOURCE_SCOPE_INVALID"):
        module._validate_source_mode(parser.parse_args([*common, "--upload-only-count", "2"]))
    with pytest.raises(module.ValidationStop, match="SOURCE_SCOPE_INVALID"):
        module._validate_source_mode(parser.parse_args(common))


def test_upload_inventory_rejects_source_or_extra_active_document(monkeypatch) -> None:
    module = _load_validator()
    from types import SimpleNamespace
    doc = SimpleNamespace(source_id=None, document_id="doc", active_document_version_id="version")
    version = SimpleNamespace(document_version_id="version", document_id="doc", readiness_status="READY")
    uploaded = SimpleNamespace(document_version_id="version", deleted_at=None)
    class _Result:
        def __init__(self, rows): self.rows = rows
        def all(self): return self.rows
    class _Db:
        def __init__(self, sources=(), docs=(doc,), uploads=(uploaded,)):
            self.values = [sources, docs, (version,), uploads]
        def scalars(self, query):
            return _Result(self.values.pop(0))
    args = SimpleNamespace(tenant_id="tenant", knowledge_base_id="kb", upload_only_count=1)
    assert module._upload_inventory_rows(_Db(), args) == ((doc, version, uploaded),)
    with pytest.raises(module.ValidationStop, match="UPLOAD_SCOPE_MISMATCH"):
        module._upload_inventory_rows(_Db(sources=(object(),)), args)
    with pytest.raises(module.ValidationStop, match="UPLOAD_SCOPE_MISMATCH"):
        module._upload_inventory_rows(_Db(docs=(doc, doc)), args)


def test_upload_rebuild_wires_replay_without_google_reconcile() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    assert 'UPLOAD_ONLY_COUNT="${AI_BOX_RUNTIME_REBUILD_UPLOAD_ONLY_COUNT:-}"' in script
    assert 'COMMON_ARGS+=(--upload-only-count "${UPLOAD_ONLY_COUNT}")' in script
    assert '"${ROOT_DIR}/scripts/replay-restored-upload-runtime.py:/run/aibox-tools/replay-restored-upload-runtime.py:ro"' in script
    assert '"${ROOT_DIR}/scripts/migrate-dify-knowledge-runtime-profile.py:/run/aibox-tools/migrate-dify-knowledge-runtime-profile.py:ro"' in script
    assert 'if [[ "${UPLOAD_ONLY_COUNT}" == "1" ]]; then' in script
    assert 'python /run/aibox-tools/replay-restored-upload-runtime.py' in script
    assert 'UPLOAD_DERIVED_MAPPING_REBUILD=PASS' in script


def test_upload_rebuild_seeds_cross_tenant_actor_only_after_isolated_restore() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    restored = script.index('CURRENT_STAGE="PRODUCT_DATABASE_RESTORE"')
    seeded = script.index('seed_disposable_cross_tenant_actor', restored)
    preflight = script.index('CURRENT_STAGE="SOURCE_ACTOR_SCOPE_PREFLIGHT"', seeded)
    assert restored < seeded < preflight
    assert 'require_uuid "${CROSS_TENANT_MEMBERSHIP_ID}" "CROSS_TENANT_MEMBERSHIP_ID_INVALID"' in script


def test_upload_rebuild_seeds_denied_actor_only_after_isolated_restore() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    restored = script.index('CURRENT_STAGE="PRODUCT_DATABASE_RESTORE"')
    seeded = script.index('seed_disposable_denied_actor', restored)
    preflight = script.index('CURRENT_STAGE="SOURCE_ACTOR_SCOPE_PREFLIGHT"', seeded)
    assert restored < seeded < preflight
    assert 'require_uuid "${DENIED_MEMBERSHIP_ID}" "DENIED_MEMBERSHIP_ID_INVALID"' in script


def test_disposable_denied_fixture_only_writes_isolated_database(tmp_path: Path) -> None:
    captured = tmp_path / "docker-args"
    body = (
        _shell_functions("seed_disposable_denied_actor")
        + '\nfail() { printf "%s\\n" "$1" >&2; exit 2; }\n'
        + 'require_uuid() { [[ "$1" =~ ^[0-9a-f-]{36}$ ]] || fail "$2"; }\n'
        + 'docker_mutate() { printf "%s\\n" "$@" > "$CAPTURED"; }\n'
        + 'UPLOAD_ONLY_COUNT=1\n'
        + 'TENANT_ID=6210c199-aa01-4daa-9357-688bc5cd024c\n'
        + 'DENIED_MEMBERSHIP_ID=\n'
        + 'PREFIX=aibox-rr-00000000-0000-4000-8000-000000000001\n'
        + 'PG_NAME=aibox-rr-00000000-0000-4000-8000-000000000001-postgres\n'
        + 'seed_disposable_denied_actor\n'
        + 'printf "%s\\n" "$DENIED_MEMBERSHIP_ID"\n'
    )
    result = _run_bash(tmp_path, body, env={"CAPTURED": str(captured)})
    assert result.returncode == 0, result.stderr
    assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", result.stdout.strip())
    arguments = captured.read_text()
    assert "aibox-rr-00000000-0000-4000-8000-000000000001-postgres" in arguments
    assert "INSERT INTO users" in arguments
    assert "INSERT INTO tenant_memberships" in arguments
    assert "INSERT INTO membership_roles" not in arguments


def test_disposable_denied_fixture_rejects_non_isolated_target(tmp_path: Path) -> None:
    body = (
        _shell_functions("seed_disposable_denied_actor")
        + '\nfail() { printf "%s\\n" "$1" >&2; exit 2; }\n'
        + 'require_uuid() { :; }\n'
        + 'docker_mutate() { printf "unexpected write\\n"; }\n'
        + 'UPLOAD_ONLY_COUNT=1\n'
        + 'TENANT_ID=6210c199-aa01-4daa-9357-688bc5cd024c\n'
        + 'DENIED_MEMBERSHIP_ID=\n'
        + 'PREFIX=aibox-rr-00000000-0000-4000-8000-000000000001\n'
        + 'PG_NAME=aibox-e11-initial-postgres-1\n'
        + 'seed_disposable_denied_actor\n'
    )
    result = _run_bash(tmp_path, body)
    assert result.returncode == 2
    assert "DISPOSABLE_POSTGRES_TARGET_INVALID" in result.stderr
    assert "unexpected write" not in result.stdout


def test_disposable_denied_fixture_preserves_supplied_actor(tmp_path: Path) -> None:
    body = (
        _shell_functions("seed_disposable_denied_actor")
        + '\nfail() { printf "%s\\n" "$1" >&2; exit 2; }\n'
        + 'require_uuid() { [[ "$1" =~ ^[0-9a-f-]{36}$ ]] || fail "$2"; }\n'
        + 'docker_mutate() { printf "unexpected write\\n"; }\n'
        + 'DENIED_MEMBERSHIP_ID=6210c199-aa01-4daa-9357-688bc5cd024c\n'
        + 'seed_disposable_denied_actor\n'
        + 'printf "%s\\n" "$DENIED_MEMBERSHIP_ID"\n'
    )
    result = _run_bash(tmp_path, body)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "6210c199-aa01-4daa-9357-688bc5cd024c"
    assert "unexpected write" not in result.stdout


def test_postgres_readiness_failure_keeps_private_diagnostics_before_cleanup(tmp_path: Path) -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    assert 'capture_disposable_postgres_failure || true\n  fail "ISOLATED_POSTGRES_UNAVAILABLE"' in script
    body = (
        _shell_functions("capture_disposable_postgres_failure")
        + '\ndocker() { if [[ "$1" == "inspect" ]]; then printf "status=exited exit=1 oom=false error=\\n"; else printf "database initialization failed\\n"; fi; }\n'
        + f'RESULT_ROOT={tmp_path}\n'
        + 'TEST_ID=6210c199-aa01-4daa-9357-688bc5cd024c\n'
        + 'PG_NAME=aibox-rr-6210c199-aa01-4daa-9357-688bc5cd024c-postgres\n'
        + 'capture_disposable_postgres_failure\n'
    )
    result = _run_bash(tmp_path, body)
    assert result.returncode == 0, result.stderr
    report = tmp_path / "6210c199-aa01-4daa-9357-688bc5cd024c.postgres-diagnostic.txt"
    assert report.stat().st_mode & 0o777 == 0o600
    assert "status=exited exit=1 oom=false" in report.read_text()
    assert "database initialization failed" in report.read_text()


def test_disposable_postgres_wait_covers_slow_clean_host_initialization() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    assert "for _ in $(seq 1 180); do" in script
    assert 'docker exec "${PG_NAME}" pg_isready -U aibox_rebuild -d aibox_rebuild' in script


def test_disposable_cross_tenant_fixture_only_writes_isolated_database(tmp_path: Path) -> None:
    captured = tmp_path / "docker-args"
    body = (
        _shell_functions("seed_disposable_cross_tenant_actor")
        + '\nfail() { printf "%s\\n" "$1" >&2; exit 2; }\n'
        + 'require_uuid() { [[ "$1" =~ ^[0-9a-f-]{36}$ ]] || fail "$2"; }\n'
        + 'docker_mutate() { printf "%s\\n" "$@" > "$CAPTURED"; }\n'
        + 'UPLOAD_ONLY_COUNT=1\n'
        + 'TENANT_ID=6210c199-aa01-4daa-9357-688bc5cd024c\n'
        + 'CROSS_TENANT_MEMBERSHIP_ID=\n'
        + 'PREFIX=aibox-rr-00000000-0000-4000-8000-000000000001\n'
        + 'PG_NAME=aibox-rr-00000000-0000-4000-8000-000000000001-postgres\n'
        + 'seed_disposable_cross_tenant_actor\n'
        + 'printf "%s\\n" "$CROSS_TENANT_MEMBERSHIP_ID"\n'
    )
    result = _run_bash(tmp_path, body, env={"CAPTURED": str(captured)})
    assert result.returncode == 0, result.stderr
    assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", result.stdout.strip())
    arguments = captured.read_text()
    assert "aibox-rr-00000000-0000-4000-8000-000000000001-postgres" in arguments
    assert "INSERT INTO tenants" in arguments
    assert "INSERT INTO users" in arguments
    assert "INSERT INTO tenant_memberships" in arguments
    assert "6210c199-aa01-4daa-9357-688bc5cd024c" in arguments


def test_disposable_cross_tenant_fixture_rejects_non_isolated_target(tmp_path: Path) -> None:
    body = (
        _shell_functions("seed_disposable_cross_tenant_actor")
        + '\nfail() { printf "%s\\n" "$1" >&2; exit 2; }\n'
        + 'require_uuid() { :; }\n'
        + 'docker_mutate() { printf "unexpected write\\n"; }\n'
        + 'UPLOAD_ONLY_COUNT=1\n'
        + 'TENANT_ID=6210c199-aa01-4daa-9357-688bc5cd024c\n'
        + 'CROSS_TENANT_MEMBERSHIP_ID=\n'
        + 'PREFIX=aibox-rr-00000000-0000-4000-8000-000000000001\n'
        + 'PG_NAME=aibox-e11-initial-postgres-1\n'
        + 'seed_disposable_cross_tenant_actor\n'
    )
    result = _run_bash(tmp_path, body)
    assert result.returncode == 2
    assert "DISPOSABLE_POSTGRES_TARGET_INVALID" in result.stderr
    assert "unexpected write" not in result.stdout


@pytest.mark.parametrize("profile,upload_only,expected_code,expected_enabled", [
    ("multilingual-v1", "", 0, "true"),
    ("multilingual-v1", "1", 0, "true"),
    ("economy", "", 0, "false"),
    ("unknown", "", 2, None),
])
def test_rebuild_profile_admission_preserves_multilingual_connector_retrieval(
    tmp_path: Path, profile: str, upload_only: str,
    expected_code: int, expected_enabled: str | None,
) -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    start = script.index('[[ "${DATASET_PROFILE}" == "economy"')
    end = script.index('require_uuid "${AUTHORIZED_MEMBERSHIP_ID}"', start)
    result = _run_bash(tmp_path,
        'fail() { printf "%s\\n" "$1" >&2; exit 2; }\n'
        + script[start:end]
        + 'printf "%s\\n" "$LOCAL_EMBEDDING_ENABLED"\n',
        env={"DATASET_PROFILE": profile, "UPLOAD_ONLY_COUNT": upload_only})
    assert result.returncode == expected_code, result.stderr
    if expected_enabled is not None:
        assert result.stdout.strip() == expected_enabled
    else:
        assert "DATASET_PROFILE_INVALID" in result.stderr


def test_multilingual_upload_rebuild_uses_pinned_embedding_before_dataset_replacement() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    assert 'DATASET_PROFILE="${AI_BOX_RUNTIME_REBUILD_DATASET_PROFILE:-economy}"' in script
    assert '[[ "${DATASET_PROFILE}" == "economy" || "${DATASET_PROFILE}" == "multilingual-v1" ]]' in script
    assert 'AI_BOX_LOCAL_EMBEDDING_ENABLED="${LOCAL_EMBEDDING_ENABLED}"' in script
    assert 'ensure-pinned-dify-embedding.py:/run/aibox-tools/ensure-pinned-dify-embedding.py:ro' in script
    plugin = script.index('ensure-pinned-dify-plugin.py')
    embedding = script.index('python /run/aibox-tools/ensure-pinned-dify-embedding.py', plugin)
    replacement = script.index('python /run/aibox-tools/rebuild-dify-knowledge-runtime-binding.py', embedding)
    assert plugin < embedding < replacement
    assert '--dataset-profile "${DATASET_PROFILE}"' in script


def test_upload_inventory_has_stable_product_and_derived_baseline() -> None:
    module = _load_validator()
    from types import SimpleNamespace as N
    tenant = N(tenant_id="tenant", status="ACTIVE")
    deployment = N(deployment_id="deployment", deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
                   environment="DEVELOPMENT", lifecycle_status="ACTIVE")
    base = N(knowledge_base_id="kb", status="ACTIVE", default_acl_scope="DENY")
    binding = N(binding_id="binding", runtime_generation_id="generation",
                runtime_dataset_id="dataset", credential_ref="credential", last_validated_at="now")
    document = N(document_id="document", source_id=None, active_document_version_id="version")
    version = N(document_version_id="version", source_version=None, content_hash="digest",
                readiness_status="READY")
    upload = N(uploaded_file_id="upload", storage_key="tenant/upload", mime_type="application/pdf",
               size_bytes=7, sha256="digest", deleted_at=None)
    mapping = N(mapping_id="mapping")
    citation = N(runtime_mapping_id="mapping")
    acl = N(acl_entry_id="acl", document_id="document", subject_type="MEMBERSHIP",
            membership_id="member", department_id=None, role_id=None, status="ACTIVE", revoked_at=None)

    class Result:
        def __init__(self, rows): self.rows = rows
        def all(self): return self.rows

    class Db:
        def __init__(self):
            self.scalar_values = iter((tenant, deployment, base, None))
            self.scalars_values = iter(((binding,), (), (document,), (version,), (upload,),
                                        (mapping,), (citation,), (acl,)))
        def scalar(self, query): return next(self.scalar_values)
        def scalars(self, query): return Result(next(self.scalars_values))

    args = N(tenant_id="tenant", deployment_id="deployment", knowledge_base_id="kb",
             source_id=None, upload_only_count=1, allow_no_ready_mappings=False)
    baseline = module._inventory(Db(), args)
    assert baseline["source_id"] is None
    assert baseline["source_credential_ref"] is None
    assert baseline["active_document_version_ids"] == ["version"]
    assert baseline["ready_mapping_ids"] == ["mapping"]
    assert len(baseline["product_sot_fingerprint"]) == 64


def test_shell_orchestration_is_disposable_ordered_and_fail_closed() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")

    for expected in (
        "AUTHORIZE_PILOT_RC_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD",
        "a2e23758-2dfa-4126-9347-db904541ace8",
        "71a003235cfb16e32d45e319ef1d5aacfef3b22bc222e07898dbb16fc4f5ad58",
        "4fb0de230c56dc462ac8c4b81261db4af15b118fadf751434725c35112253098",
        "85cd7eae55e08534e1d7ed3c8a5d44caec726d31",
        'EXPECTED_SCHEMA="${AI_BOX_RUNTIME_REBUILD_EXPECTED_SCHEMA-0021_nas_smb_source_scope}"',
        '"${BACKUP_OPERATOR}" validate-backup',
        "check --no-lock --read-data",
        "reconcile-dify-integrated-bootstrap.py",
        "rebuild-dify-knowledge-runtime-binding.py",
        "app.connector_runtime_reconciliation",
        "validate-dify-knowledge-runtime-rebuild.py",
        "AI_BOX_DIFY_RUNTIME_ROOT",
        "AI_BOX_DIFY_COMPOSE_PROJECT_NAME",
        "com.ctbzai.aibox.runtime-rebuild-test=true",
        "docker system prune",
        "BOOTSTRAP_FAILED",
        "RECONCILE_FAILED",
        "PASS_RUNTIME_NOT_CALLED",
        "RUNTIME_REBUILD_ACCEPTANCE=NOT_CLAIMED",
        'POLICY_VERSION="TW_MOEA_IDA_2026_V1"',
        'LIVE_WORKER_CONTAINER="${LIVE_PRODUCT_PROJECT}-worker-1"',
        "DIFY_RESOURCE_STATE",
        "verify_disposable_dify_resources",
        "DISPOSABLE_DIFY_RESOURCE_FINGERPRINT",
        "ISOLATED_OWNED_RESOURCE_REMAINS",
        "BACKUP_IDENTITY",
        "RESTORED_SOURCE_COMMIT_SHA",
        "RESTORED_SOURCE_RELEASE",
        "RUNTIME_INGESTION_SCRATCH_ROOT=/run/rebuild/scratch",
        "require_root_private_directory",
        "stat -c '%u:%g:%a'",
        "{{.Image}}",
        ".RestartCount",
        ".State.StartedAt",
        ".Mounts",
        ".NetworkSettings.Networks",
        ".State.Health.Status",
    ):
        if expected == "docker system prune":
            assert expected not in script
        else:
            assert expected in script

    ordered = (
        "validate-backup",
        "check --no-lock --read-data",
        "--action INVENTORY",
        'docker_mutate exec "${HELPER_NAME}" python /run/aibox-tools/reconcile-dify-integrated-bootstrap.py',
        'docker_mutate exec "${HELPER_NAME}" python /run/aibox-tools/rebuild-dify-knowledge-runtime-binding.py',
        "--action RECONCILE",
        "--action PROBE",
    )
    positions = [script.index(marker) for marker in ordered]
    assert positions == sorted(positions)

    preflight_position = script.index("--action PREFLIGHT")
    fresh_dify_position = script.index('bash "${ROOT_DIR}/scripts/dify-dev.sh" up')
    assert preflight_position < fresh_dify_position

    for live_path in (
        "/var/lib/aibox-customer-preprod/dify",
        "AI_BOX_DIFY_COMPOSE_PROJECT_NAME=aibox-customer-preprod-dify",
        '-v "${ROOT_DIR}:/run/aibox-candidate:ro"',
        '--env-file "${LIVE_ENV_FILE}"',
    ):
        assert live_path not in script


def test_shell_runtime_rebuild_uses_explicit_complete_current_release_profile(
    tmp_path: Path,
) -> None:
    env = _current_release_profile()
    body = (
        _target_profile_assignments()
        + '\nprintf "%s\\n" "$BACKUP_RUN_ID" "$RESTIC_SNAPSHOT_ID" '
        + '"$BACKUP_MANIFEST_SHA256" "$BACKED_UP_PRODUCT_SHA" '
        + '"$LIVE_DEPLOYED_SHA" "$EXPECTED_SCHEMA"\n'
    )

    result = _run_bash(tmp_path, body, env=env)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        env["AI_BOX_RUNTIME_REBUILD_BACKUP_RUN_ID"],
        env["AI_BOX_RUNTIME_REBUILD_RESTIC_SNAPSHOT_ID"],
        env["AI_BOX_RUNTIME_REBUILD_BACKUP_MANIFEST_SHA256"],
        env["AI_BOX_RUNTIME_REBUILD_BACKED_UP_PRODUCT_SHA"],
        env["AI_BOX_RUNTIME_REBUILD_LIVE_DEPLOYED_SHA"],
        env["AI_BOX_RUNTIME_REBUILD_EXPECTED_SCHEMA"],
    ]


def test_shell_runtime_rebuild_rejects_partial_release_profile_before_side_effects(
    tmp_path: Path,
) -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    validation = _shell_functions("validate_target_profile")
    body = (
        _target_profile_assignments()
        + '\nfail() { printf "%s\\n" "$1" >&2; exit 2; }\n'
        + validation
        + "\nvalidate_target_profile\n"
    )

    result = _run_bash(
        tmp_path,
        body,
        env={
            "AI_BOX_RUNTIME_REBUILD_LIVE_DEPLOYED_SHA": (
                "04df348e3a8de1440438d35df5679574c1944788"
            )
        },
    )

    assert "validate_target_profile()" in script
    assert result.returncode == 2
    assert result.stderr == "TARGET_PROFILE_OVERRIDE_INCOMPLETE\n"


@pytest.mark.parametrize(
    ("variable", "value", "expected_error"),
    (
        (
            "AI_BOX_RUNTIME_REBUILD_BACKUP_RUN_ID",
            "not-a-uuid",
            "BACKUP_RUN_ID_INVALID",
        ),
        (
            "AI_BOX_RUNTIME_REBUILD_RESTIC_SNAPSHOT_ID",
            "not-a-snapshot",
            "RESTIC_SNAPSHOT_ID_INVALID",
        ),
        (
            "AI_BOX_RUNTIME_REBUILD_BACKUP_MANIFEST_SHA256",
            "not-a-digest",
            "BACKUP_MANIFEST_DIGEST_INVALID",
        ),
        (
            "AI_BOX_RUNTIME_REBUILD_BACKED_UP_PRODUCT_SHA",
            "not-a-sha",
            "BACKED_UP_PRODUCT_SHA_INVALID",
        ),
        (
            "AI_BOX_RUNTIME_REBUILD_LIVE_DEPLOYED_SHA",
            "not-a-sha",
            "LIVE_DEPLOYED_SHA_INVALID",
        ),
        (
            "AI_BOX_RUNTIME_REBUILD_EXPECTED_SCHEMA",
            "invalid schema name",
            "EXPECTED_SCHEMA_INVALID",
        ),
    ),
)
def test_shell_runtime_rebuild_rejects_malformed_current_release_profile(
    tmp_path: Path,
    variable: str,
    value: str,
    expected_error: str,
) -> None:
    profile = _current_release_profile()
    profile[variable] = value
    body = (
        _target_profile_assignments()
        + '\nfail() { printf "%s\\n" "$1" >&2; exit 2; }\n'
        + _shell_functions("validate_target_profile")
        + "\nvalidate_target_profile\n"
    )

    result = _run_bash(tmp_path, body, env=profile)

    assert result.returncode == 2
    assert result.stderr == f"{expected_error}\n"


def test_shell_runtime_rebuild_rejects_backup_and_live_sha_mismatch(
    tmp_path: Path,
) -> None:
    profile = _current_release_profile()
    profile["AI_BOX_RUNTIME_REBUILD_BACKED_UP_PRODUCT_SHA"] = (
        "03df348e3a8de1440438d35df5679574c1944788"
    )
    body = (
        _target_profile_assignments()
        + '\nfail() { printf "%s\\n" "$1" >&2; exit 2; }\n'
        + _shell_functions("validate_target_profile")
        + "\nvalidate_target_profile\n"
    )

    result = _run_bash(tmp_path, body, env=profile)

    assert result.returncode == 2
    assert result.stderr == "TARGET_PROFILE_SOURCE_SHA_MISMATCH\n"


def test_target_profile_validation_precedes_lock_and_all_runner_side_effects() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")

    main_start = script.index("main() {")
    main_end = script.index('\n}\n\nif [[ "${BASH_SOURCE[0]}" == "$0" ]]', main_start)
    public_entry = script[main_start:main_end]
    public_validation = public_entry.index("validate_target_profile")
    lock_entry = public_entry.index("run_under_authoritative_backup_lock")

    locked_start = script.index("run_locked_runtime_rebuild() {")
    locked_end = script.index("\n}\n\nmain() {", locked_start)
    locked_body = script[locked_start:locked_end]
    locked_validation = locked_body.index("validate_target_profile")
    side_effect_markers = (
        "pin_local_docker_target",
        '"${BACKUP_OPERATOR}" validate-target',
        '"${RESTIC_IMAGE}" restore',
        '"${RESTIC_IMAGE}" check',
        "docker_mutate network create",
        "docker_mutate run -d",
        "docker_mutate cp",
        'bash "${ROOT_DIR}/scripts/dify-dev.sh" up',
        "docker_mutate exec",
        "--action RECONCILE",
        "--action PROBE",
    )

    assert public_validation < lock_entry
    for marker in side_effect_markers:
        assert locked_body.index(marker) > locked_validation, marker


def test_actual_public_entry_rejects_partial_profile_before_lock_acquisition(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_id = fake_bin / "id"
    fake_id.write_text("#!/usr/bin/env bash\nprintf '0\\n'\n", encoding="utf-8")
    fake_id.chmod(0o700)
    lock_file = tmp_path / "must-not-be-created.lock"

    attempted = subprocess.run(
        ["bash", str(SHELL_VALIDATOR)],
        cwd=ROOT,
        env={
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "LC_ALL": "C",
            "AI_BOX_BACKUP_LOCK_FILE": str(lock_file),
            "AI_BOX_RUNTIME_REBUILD_AUTHORIZATION": (
                "AUTHORIZE_PILOT_RC_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD"
            ),
            "AI_BOX_RUNTIME_REBUILD_LIVE_DEPLOYED_SHA": (
                "04df348e3a8de1440438d35df5679574c1944788"
            ),
        },
        text=True,
        capture_output=True,
        check=False,
    )

    assert attempted.returncode == 2
    assert (
        "AI_BOX_RUNTIME_REBUILD:STOP:TARGET_PROFILE_OVERRIDE_INCOMPLETE\n"
        in attempted.stderr
    )
    assert not lock_file.exists()


def test_shell_checks_root_and_authorization_before_first_host_mutation() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")

    main_start = script.index("main() {")
    arguments_gate = script.index('[[ $# -eq 0 ]] || fail "ARGUMENTS_INVALID"', main_start)
    public_root_gate = script.index(
        '[[ "$(id -u)" == "0" ]] || fail "ROOT_REQUIRED"', main_start
    )
    public_authorization_gate = script.index(
        '|| fail "AUTHORIZATION_REQUIRED"', public_root_gate
    )
    public_lock_entry = script.index("run_under_authoritative_backup_lock", main_start)
    locked_body_start = script.index("run_locked_runtime_rebuild() {")
    locked_root_gate = script.index(
        '[[ "$(id -u)" == "0" ]] || fail "ROOT_REQUIRED"', locked_body_start
    )
    locked_authorization_gate = script.index(
        '|| fail "AUTHORIZATION_REQUIRED"', locked_root_gate
    )
    test_root_mutation = script.index('TEST_ROOT="$(mktemp -d')
    first_install = script.index("install -d")
    first_docker_mutation = min(
        script.index("docker_mutate network create"),
        script.index("docker_mutate volume create"),
    )
    trap_position = script.index("trap on_exit EXIT")
    dependent_paths = script.index('DIFY_RESOURCE_STATE="${TEST_ROOT}/')

    assert (
        arguments_gate
        < public_root_gate
        < public_authorization_gate
        < public_lock_entry
    )
    assert locked_root_gate < locked_authorization_gate < test_root_mutation
    assert test_root_mutation < dependent_paths < trap_position
    assert trap_position < first_install < first_docker_mutation


def test_backup_target_contract_precedes_every_restic_mount() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")

    validate_target = script.index(
        '"${BACKUP_OPERATOR}" validate-target "${BACKUP_TARGET}"'
    )
    first_restic_mount = script.index(
        '-v "${BACKUP_TARGET}/restic:/repository:ro"'
    )
    first_restic_operation = min(
        script.index('"${RESTIC_IMAGE}" restore'),
        script.index('"${RESTIC_IMAGE}" check'),
    )

    assert validate_target < first_restic_mount
    assert validate_target < first_restic_operation
    assert 'BACKUP_FORBIDDEN_ARGS=(' in script
    assert '--forbidden-root "${ROOT_DIR}"' in script
    assert script.count('"${BACKUP_FORBIDDEN_ARGS[@]}"') == 2

    validate_backup = script[
        script.index('"${BACKUP_OPERATOR}" validate-backup') : script.index(
            '> "${BACKUP_IDENTITY}"'
        )
    ]
    assert '"${BACKUP_FORBIDDEN_ARGS[@]}"' in validate_backup


def test_metadata_preflight_restores_every_component_required_by_backup_validation() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    preflight_restore = script[
        script.index('"${RESTIC_IMAGE}" restore "${RESTIC_SNAPSHOT_ID}"') : script.index(
            'python3 "${BACKUP_OPERATOR}" validate-backup'
        )
    ]

    for expected in (
        "/backup-set/metadata/aibox-backup-manifest-v1.json",
        "/backup-set/metadata/product.pgdump",
        "/backup-set/metadata/release-metadata.json",
    ):
        assert expected in preflight_restore


def test_read_only_restic_operations_use_no_lock_and_deterministic_failure_codes() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    restic_start = script.index('CURRENT_STAGE="BACKUP_METADATA_PREFLIGHT"')
    restic_end = script.index('CURRENT_STAGE="DISPOSABLE_RESOURCE_CREATE"')
    restic_flow = script[restic_start:restic_end]

    assert restic_flow.count('-v "${BACKUP_TARGET}/restic:/repository:ro"') == 3
    assert ":/repository:rw" not in restic_flow
    assert restic_flow.count("--no-lock") == 3
    assert 'restore "${RESTIC_SNAPSHOT_ID}" --no-lock --target /restore' in restic_flow
    assert 'check --no-lock --read-data' in restic_flow
    for stage, error_code in (
        ("BACKUP_METADATA_PREFLIGHT", "BACKUP_METADATA_RESTORE_FAILED"),
        ("BACKUP_REPOSITORY_INTEGRITY_CHECK", "BACKUP_REPOSITORY_INTEGRITY_CHECK_FAILED"),
        ("BACKUP_PAYLOAD_RESTORE", "BACKUP_PAYLOAD_RESTORE_FAILED"),
    ):
        assert f'CURRENT_STAGE="{stage}"' in restic_flow
        assert f'|| fail "{error_code}"' in restic_flow


def test_runner_uses_authoritative_backup_lock_helper_and_clears_inherited_marker() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")

    for expected in (
        'BACKUP_LOCK_HELPER="${ROOT_DIR}/scripts/backup_restore_lock.py"',
        'BACKUP_LOCK_FILE="${AI_BOX_BACKUP_LOCK_FILE:-/var/lock/aibox-authoritative-backup.lock}"',
        "run_under_authoritative_backup_lock() {",
        "unset AI_BOX_OPERATOR_LOCK_HELD",
        'python3 "${BACKUP_LOCK_HELPER}" --lock-file "${BACKUP_LOCK_FILE}"',
        "bash -c 'source \"$1\"; run_locked_runtime_rebuild' bash \"${RUNNER_PATH}\"",
        "main() {",
        '[[ $# -eq 0 ]] || fail "ARGUMENTS_INVALID"',
        '[[ "${AI_BOX_OPERATOR_LOCK_HELD:-0}" == "1" ]]',
    ):
        assert expected in script


def test_actual_public_entry_rejects_legacy_inner_flag_even_with_forged_marker() -> None:
    attempted = subprocess.run(
        [
            "bash",
            str(SHELL_VALIDATOR),
            "--aibox-runtime-rebuild-under-authoritative-backup-lock",
        ],
        cwd=ROOT,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LC_ALL": "C",
            "AI_BOX_OPERATOR_LOCK_HELD": "1",
        },
        text=True,
        capture_output=True,
        check=False,
    )

    assert attempted.returncode == 2
    assert "AI_BOX_RUNTIME_REBUILD:STOP:ARGUMENTS_INVALID" in attempted.stderr
    assert "BACKUP_LOCK_NOT_HELD" not in attempted.stderr


@pytest.mark.parametrize(
    ("effective_uid", "authorization", "expected_error"),
    (
        ("1000", "AUTHORIZE_PILOT_RC_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD", "ROOT_REQUIRED"),
        ("0", "", "AUTHORIZATION_REQUIRED"),
    ),
)
def test_actual_public_entry_rejects_before_creating_lock_file(
    tmp_path: Path,
    effective_uid: str,
    authorization: str,
    expected_error: str,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_id = fake_bin / "id"
    fake_id.write_text(
        f"#!/usr/bin/env bash\nprintf '%s\\n' {shlex.quote(effective_uid)}\n",
        encoding="utf-8",
    )
    fake_id.chmod(0o700)
    lock_file = tmp_path / "must-not-be-created.lock"
    attempted = subprocess.run(
        ["bash", str(SHELL_VALIDATOR)],
        cwd=ROOT,
        env={
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "LC_ALL": "C",
            "AI_BOX_BACKUP_LOCK_FILE": str(lock_file),
            "AI_BOX_RUNTIME_REBUILD_AUTHORIZATION": authorization,
        },
        text=True,
        capture_output=True,
        check=False,
    )

    assert attempted.returncode == 2
    assert f"AI_BOX_RUNTIME_REBUILD:STOP:{expected_error}" in attempted.stderr
    assert not lock_file.exists()


def test_actual_public_entry_does_not_trust_inherited_marker_during_contention(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_id = fake_bin / "id"
    fake_id.write_text(
        "#!/usr/bin/env bash\nprintf '0\\n'\n",
        encoding="utf-8",
    )
    fake_id.chmod(0o700)
    lock_file = tmp_path / "authoritative-backup.lock"
    helper = ROOT / "scripts" / "backup_restore_lock.py"
    ready = tmp_path / "holder-ready"
    release = tmp_path / "holder-release"
    holder = subprocess.Popen(
        [
            sys.executable,
            str(helper),
            "--lock-file",
            str(lock_file),
            "--",
            sys.executable,
            "-c",
            (
                "import pathlib,time\n"
                f"pathlib.Path({str(ready)!r}).write_text('ready')\n"
                f"release=pathlib.Path({str(release)!r})\n"
                "while not release.exists():\n"
                "    time.sleep(0.02)\n"
            ),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(100):
            if ready.exists():
                break
            time.sleep(0.02)
        assert ready.exists()
        attempted = subprocess.run(
            ["bash", str(SHELL_VALIDATOR)],
            cwd=ROOT,
            env={
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "LC_ALL": "C",
                "AI_BOX_OPERATOR_LOCK_HELD": "1",
                "AI_BOX_BACKUP_LOCK_FILE": str(lock_file),
                "AI_BOX_RUNTIME_REBUILD_AUTHORIZATION": (
                    "AUTHORIZE_PILOT_RC_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD"
                ),
            },
            text=True,
            capture_output=True,
            check=False,
        )
        assert attempted.returncode == 2
        assert "BACKUP_OPERATION_ALREADY_RUNNING" in attempted.stderr
        assert "ROOT_REQUIRED" not in attempted.stderr
    finally:
        release.write_text("release", encoding="utf-8")
        holder.wait(timeout=5)


def test_runner_authoritative_backup_lock_rejects_contention_and_releases_after_exit(
    tmp_path: Path,
) -> None:
    lock_file = tmp_path / "authoritative-backup.lock"
    helper = ROOT / "scripts" / "backup_restore_lock.py"
    fake_runner = tmp_path / "fake runtime runner.sh"
    sentinel = tmp_path / "runner-called"
    fake_runner.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
run_locked_runtime_rebuild() {
  [[ "${AI_BOX_OPERATOR_LOCK_HELD:-0}" == "1" ]]
  printf called > "${AI_BOX_LOCK_TEST_SENTINEL}"
  if [[ -n "${AI_BOX_LOCK_TEST_READY:-}" ]]; then
    printf ready > "${AI_BOX_LOCK_TEST_READY}"
    while [[ ! -e "${AI_BOX_LOCK_TEST_RELEASE}" ]]; do
      sleep 0.02
    done
  fi
  exit "${AI_BOX_LOCK_TEST_EXIT:-0}"
}
""",
        encoding="utf-8",
    )
    fake_runner.chmod(0o700)
    lock_function = _shell_functions("run_under_authoritative_backup_lock")
    common_env = {
        "BACKUP_LOCK_HELPER": str(helper),
        "BACKUP_LOCK_FILE": str(lock_file),
        "RUNNER_PATH": str(fake_runner),
        "AI_BOX_LOCK_TEST_SENTINEL": str(sentinel),
        "AI_BOX_OPERATOR_LOCK_HELD": "1",
    }

    success = _run_bash(
        tmp_path,
        f"{lock_function}\nrun_under_authoritative_backup_lock",
        env=common_env,
    )
    assert success.returncode == 0, success.stderr
    assert sentinel.read_text(encoding="utf-8") == "called"

    sentinel.unlink()
    failed = _run_bash(
        tmp_path,
        f"{lock_function}\nrun_under_authoritative_backup_lock",
        env={**common_env, "AI_BOX_LOCK_TEST_EXIT": "7"},
    )
    assert failed.returncode == 7
    assert sentinel.read_text(encoding="utf-8") == "called"

    sentinel.unlink()
    released = _run_bash(
        tmp_path,
        f"{lock_function}\nrun_under_authoritative_backup_lock",
        env=common_env,
    )
    assert released.returncode == 0, released.stderr
    assert sentinel.read_text(encoding="utf-8") == "called"

    sentinel.unlink()
    child_ready = tmp_path / "child-ready"
    child_release = tmp_path / "child-release"
    child_probe = tmp_path / "locked-child-probe.sh"
    child_probe.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        f"{lock_function}\nrun_under_authoritative_backup_lock\n",
        encoding="utf-8",
    )
    child_probe.chmod(0o700)
    child = subprocess.Popen(
        ["bash", str(child_probe)],
        cwd=tmp_path,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            **common_env,
            "AI_BOX_LOCK_TEST_READY": str(child_ready),
            "AI_BOX_LOCK_TEST_RELEASE": str(child_release),
        },
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(100):
            if child_ready.exists():
                break
            time.sleep(0.02)
        assert child_ready.exists()
        while_child_runs = _run_bash(
            tmp_path,
            f"{lock_function}\nrun_under_authoritative_backup_lock",
            env=common_env,
        )
        assert while_child_runs.returncode == 2
        assert "BACKUP_OPERATION_ALREADY_RUNNING" in while_child_runs.stderr
    finally:
        child_release.write_text("release", encoding="utf-8")
        assert child.wait(timeout=5) == 0

    sentinel.unlink()
    ready = tmp_path / "holder-ready"
    release = tmp_path / "holder-release"
    holder = subprocess.Popen(
        [
            sys.executable,
            str(helper),
            "--lock-file",
            str(lock_file),
            "--",
            sys.executable,
            "-c",
            (
                "import pathlib,time\n"
                f"pathlib.Path({str(ready)!r}).write_text('ready')\n"
                f"release=pathlib.Path({str(release)!r})\n"
                "while not release.exists():\n"
                "    time.sleep(0.02)\n"
            ),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        for _ in range(100):
            if ready.exists():
                break
            time.sleep(0.02)
        assert ready.exists()
        contended = _run_bash(
            tmp_path,
            f"{lock_function}\nrun_under_authoritative_backup_lock",
            env=common_env,
        )
        assert contended.returncode == 2
        assert "BACKUP_OPERATION_ALREADY_RUNNING" in contended.stderr
        assert not sentinel.exists()
    finally:
        release.write_text("release", encoding="utf-8")
        holder.wait(timeout=5)


@pytest.mark.parametrize(
    ("stage", "next_marker", "error_code"),
    (
        (
            "BACKUP_METADATA_PREFLIGHT",
            'MANIFEST="${METADATA_ROOT}/backup-set/metadata/aibox-backup-manifest-v1.json"',
            "BACKUP_METADATA_RESTORE_FAILED",
        ),
        (
            "BACKUP_REPOSITORY_INTEGRITY_CHECK",
            'CURRENT_STAGE="BACKUP_PAYLOAD_RESTORE"',
            "BACKUP_REPOSITORY_INTEGRITY_CHECK_FAILED",
        ),
        (
            "BACKUP_PAYLOAD_RESTORE",
            'MANIFEST="${RESTORE_ROOT}/backup-set/metadata/aibox-backup-manifest-v1.json"',
            "BACKUP_PAYLOAD_RESTORE_FAILED",
        ),
    ),
)
def test_each_restic_failure_stops_runs_cleanup_and_writes_sanitized_receipt(
    tmp_path: Path,
    stage: str,
    next_marker: str,
    error_code: str,
) -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    start = script.index(f'CURRENT_STAGE="{stage}"')
    end = script.index(next_marker, start)
    command = script[start:end]
    cleanup_marker = tmp_path / "cleanup-ran"
    receipt = tmp_path / "receipt.json"
    sentinel = tmp_path / "must-not-run"
    injected_secret = "injected-secret-must-not-enter-receipt"

    result = _run_bash(
        tmp_path,
        f"""
CURRENT_STAGE=INITIALIZATION
FAILURE_CODE=UNEXPECTED_EXIT
cleanup() {{ printf cleaned > {shlex.quote(str(cleanup_marker))}; }}
on_exit() {{
  status=$?
  cleanup
  jq -cn --arg stage "${{CURRENT_STAGE}}" --arg error_code "${{FAILURE_CODE}}" \
    '{{status:"FAIL",stage:$stage,error_code:$error_code,cleanup:"PASS"}}' \
    > {shlex.quote(str(receipt))}
  return "${{status}}"
}}
fail() {{ FAILURE_CODE="$1"; exit 2; }}
run_owned_short_lived() {{ printf '%s\\n' {shlex.quote(injected_secret)} >&2; return 9; }}
trap on_exit EXIT
LABELS=(test-owned-label)
BACKUP_TARGET={shlex.quote(str(tmp_path / "backup"))}
METADATA_ROOT={shlex.quote(str(tmp_path / "metadata"))}
RESTORE_ROOT={shlex.quote(str(tmp_path / "restore"))}
RESTIC_PASSWORD_FILE={shlex.quote(str(tmp_path / "password"))}
RESTIC_IMAGE=restic:fixed
RESTIC_SNAPSHOT_ID={'a' * 64}
RESTIC_CHECK_NAME=restic-check
METADATA_RESTORE_NAME=metadata-restore
BACKUP_RESTORE_NAME=payload-restore
{command}
printf reached > {shlex.quote(str(sentinel))}
""",
    )

    assert result.returncode == 2
    assert cleanup_marker.read_text(encoding="utf-8") == "cleaned"
    assert not sentinel.exists()
    payload = json.loads(receipt.read_text(encoding="utf-8"))
    assert payload == {
        "cleanup": "PASS",
        "error_code": error_code,
        "stage": stage,
        "status": "FAIL",
    }
    assert injected_secret not in receipt.read_text(encoding="utf-8")


def test_backup_identity_preflight_is_bound_to_exact_product_target_and_schema() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    identity_gate = script[
        script.index('jq -e --arg sha "${BACKED_UP_PRODUCT_SHA}"') : script.index(
            'RESTIC_REPOSITORY=/repository RESTIC_PASSWORD_FILE=/run/secrets/restic_password',
            script.index('jq -e --arg sha "${BACKED_UP_PRODUCT_SHA}"'),
        )
    ]

    for expected in (
        '--arg tenant_id "${TENANT_ID}"',
        '--arg deployment_id "${DEPLOYMENT_ID}"',
        '--arg schema "${EXPECTED_SCHEMA}"',
        ".tenant_id == $tenant_id",
        ".deployment_id == $deployment_id",
        ".schema_revision == $schema",
    ):
        assert expected in identity_gate


def test_short_lived_containers_are_named_owned_and_cleanup_registered() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")

    for suffix in (
        "backup-metadata-restore",
        "restic-check",
        "backup-restore",
        "normalizer-artifacts-init",
    ):
        assert f'"${{PREFIX}}-{suffix}"' in script
    assert 'SHORT_LIVED_CONTAINERS=(' in script
    assert 'for name in "${SHORT_LIVED_CONTAINERS[@]}"' in script
    assert script.count('"${LABELS[@]}"') >= 8


@pytest.mark.parametrize(
    ("path", "expected_checks", "http_status", "payload", "expected_status"),
    [
        (
            "/api/v1/health",
            "database,keycloak",
            200,
            {"status": "HEALTHY", "checks": {"database": True, "keycloak": True}},
            0,
        ),
        (
            "/api/v1/runtime/health",
            "dify,model_compliance",
            200,
            {"status": "HEALTHY", "checks": {"dify": True, "model_compliance": True}},
            0,
        ),
        (
            "/api/v1/runtime/health",
            "dify,model_compliance",
            200,
            {"status": "DEGRADED", "checks": {"dify": True, "model_compliance": False}},
            1,
        ),
        (
            "/api/v1/health",
            "database,keycloak",
            200,
            {"status": "HEALTHY", "checks": {"database": True}},
            1,
        ),
        (
            "/api/v1/health",
            "database,keycloak",
            503,
            {"status": "DEGRADED", "checks": {"database": True, "keycloak": False}},
            1,
        ),
        (
            "/api/v1/runtime/health",
            "dify,model_compliance",
            200,
            ["HEALTHY", {"dify": True, "model_compliance": True}],
            1,
        ),
    ],
)
def test_runtime_rebuild_health_probe_requires_http_200_and_complete_healthy_checks(
    tmp_path: Path,
    path: str,
    expected_checks: str,
    http_status: int,
    payload: dict[str, object],
    expected_status: int,
) -> None:
    observed_paths: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib handler contract
            observed_paths.append(self.path)
            body = json.dumps(payload, sort_keys=True).encode("utf-8")
            self.send_response(http_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        functions = _shell_functions("probe_health_endpoint")
        base_url = f"http://127.0.0.1:{server.server_port}"
        result = _run_bash(
            tmp_path,
            f"""
API_HEALTH_NAME=api-health
docker_mutate() {{
  [[ "$1" == "exec" && "$2" == "${{API_HEALTH_NAME}}" ]] || return 99
  shift 2
  "$@"
}}
{functions}
set +e
probe_health_endpoint {shlex.quote(base_url)} {shlex.quote(path)} \
  {shlex.quote(expected_checks)} 0.2 0.01
status=$?
printf 'STATUS=%s\\n' "${{status}}"
exit 0
""",
        )
        assert result.returncode == 0, result.stderr
        assert f"STATUS={expected_status}" in result.stdout
        assert observed_paths
        assert set(observed_paths) == {path}
        if expected_status == 0:
            assert json.loads(result.stdout.splitlines()[0]) == {
                check: True for check in expected_checks.split(",")
            }
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_runtime_rebuild_health_services_are_owned_and_cleaned_before_receipt() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")

    for expected in (
        'KEYCLOAK_HEALTH_NAME="${PREFIX}-keycloak-health"',
        'API_HEALTH_NAME="${PREFIX}-api-health"',
        '"${API_HEALTH_NAME}"',
        '"${KEYCLOAK_HEALTH_NAME}"',
        '--network "${PRODUCT_NETWORK}" --network-alias keycloak "${LABELS[@]}"',
        '"${LIVE_KEYCLOAK_IMAGE}" start-dev --import-realm',
        '"${LIVE_API_IMAGE}"',
        '"${CANDIDATE_APP_DIR}:/app/app:ro"',
        'docker_mutate network connect "${DIFY_NETWORK}" "${API_HEALTH_NAME}"',
        'verify_candidate_product_code_provenance "${API_HEALTH_NAME}"',
        'product_health: "PASS"',
        'product_health_checks: $product_health_checks',
        'runtime_health: "PASS"',
        'runtime_health_checks: $runtime_health_checks',
    ):
        assert expected in script

    short_lived_start = script.index("SHORT_LIVED_CONTAINERS=(")
    short_lived_end = script.index(")", short_lived_start)
    owned_containers = script[short_lived_start:short_lived_end]
    assert '"${API_HEALTH_NAME}"' in owned_containers
    assert '"${KEYCLOAK_HEALTH_NAME}"' in owned_containers
    cleanup = script[script.index("cleanup() {") :]
    assert 'for name in "${SHORT_LIVED_CONTAINERS[@]}"' in cleanup

    health_stage = script.index('CURRENT_STAGE="PRODUCT_RUNTIME_HEALTH"')
    start_position = script.index("start_health_services", health_stage)
    probe_position = script.index(
        'PRODUCT_HEALTH_CHECKS="$(probe_health_endpoint', start_position
    )
    runtime_probe_position = script.index(
        'RUNTIME_HEALTH_CHECKS="$(probe_health_endpoint', probe_position
    )
    result_position = script.index("write_success_pending_result", runtime_probe_position)
    cleanup_position = script.index('cleanup || fail "CLEANUP_OWNERSHIP_INVALID"', result_position)
    assert health_stage < start_position < probe_position < runtime_probe_position
    assert runtime_probe_position < result_position < cleanup_position


def test_validator_has_read_only_actor_and_scope_preflight() -> None:
    script = PYTHON_VALIDATOR.read_text(encoding="utf-8")

    assert 'choices=("INVENTORY", "PREFLIGHT", "PROBE")' in script
    assert "def _actor_scope_preflight(" in script
    assert 'action="PREFLIGHT"' in script
    assert 'authorized_scope="PASS"' in script
    assert 'same_tenant_denied="PASS"' in script
    assert 'cross_tenant_actor="PASS"' in script


def test_shell_mounts_only_reviewed_candidate_scripts_and_fresh_normalizer_state() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")

    for expected in (
        '${VALIDATOR}:/run/aibox-tools/validate-dify-knowledge-runtime-rebuild.py:ro',
        '${ROOT_DIR}/scripts/reconcile-dify-integrated-bootstrap.py:/run/aibox-tools/reconcile-dify-integrated-bootstrap.py:ro',
        '${ROOT_DIR}/scripts/rebuild-dify-knowledge-runtime-binding.py:/run/aibox-tools/rebuild-dify-knowledge-runtime-binding.py:ro',
        "normalizer-artifacts-init",
        "NORMALIZER_TOKENIZER_ROOT=/opt/aibox-normalizer/tokenizer",
        "DOCLING_ARTIFACTS_ROOT=/opt/aibox-normalizer/docling",
        'ORIGINAL_FILESTORE_ROOT=/run/rebuild/originals',
    ):
        assert expected in script

    for forbidden in (
        "AI_BOX_RUNTIME_INGESTION_SCRATCH_ROOT",
        "{{.Config.Image}}",
        "AI_BOX_SOURCE_COMMIT_SHA=%s\\n' \"${LIVE_DEPLOYED_SHA}\"",
        '--source-commit-sha "${LIVE_DEPLOYED_SHA}"',
    ):
        assert forbidden not in script


def test_candidate_product_code_is_readonly_mounted_and_verified_before_inventory() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")

    assert '-v "${CANDIDATE_APP_DIR}:/app/app:ro"' in script
    assert '-v "${CANDIDATE_APP_DIR}:/app/app"' not in script
    assert "CANDIDATE_PRODUCT_CODE_PROVENANCE_MISMATCH" in script
    assert 'candidate_product_code_source: "VERIFIED_BUNDLE_READONLY_MOUNT"' in script
    assert (
        'candidate_connector_runtime_reconciliation_sha256: $candidate_connector_runtime_reconciliation_sha256'
        in script
    )

    helper_start = script.index('HELPER_CONTAINER_ID="$(docker_mutate run')
    provenance_check = script.index(
        'verify_candidate_product_code_provenance || fail "CANDIDATE_PRODUCT_CODE_PROVENANCE_MISMATCH"',
        helper_start,
    )
    first_inventory = script.index("--action INVENTORY", helper_start)
    assert helper_start < provenance_check < first_inventory
    assert 'docker_mutate exec "${LIVE_WORKER_CONTAINER}"' not in script
    assert 'docker_mutate exec "${LIVE_API_CONTAINER}"' not in script

    main = script[script.index("main() {") :]
    assert main.index("validate_candidate_product_code") < main.index(
        "run_under_authoritative_backup_lock"
    )


@pytest.mark.parametrize("layout", ["missing", "symlink", "outside_root"])
def test_candidate_product_code_path_fails_closed_before_mutation(
    tmp_path: Path, layout: str
) -> None:
    root = tmp_path / "candidate"
    root.mkdir()
    (root / "gateway").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_app = outside / "app"
    outside_app.mkdir()
    (outside_app / "connector_runtime_reconciliation.py").write_text(
        "# candidate fixture\n", encoding="utf-8"
    )

    if layout == "symlink":
        (root / "gateway" / "app").symlink_to(
            outside_app, target_is_directory=True
        )
    elif layout == "outside_root":
        (root / "gateway").rmdir()
        (root / "gateway").symlink_to(outside, target_is_directory=True)

    docker_log = tmp_path / "docker-mutations.log"
    functions = _shell_functions("validate_candidate_product_code")
    result = _run_bash(
        tmp_path,
        f"""
ROOT_DIR={shlex.quote(str(root))}
fail() {{ printf '%s\\n' "$1" >&2; exit 42; }}
sha256_file() {{ printf '%064d\\n' 1; }}
docker_mutate() {{ printf '%s\\n' "$*" >> {shlex.quote(str(docker_log))}; }}
{functions}
validate_candidate_product_code
docker_mutate run should-not-run
""",
    )

    assert result.returncode == 42
    assert "CANDIDATE_PRODUCT_CODE_PATH_INVALID" in result.stderr
    assert not docker_log.exists()


def test_candidate_product_code_path_is_canonicalized_and_hashed(tmp_path: Path) -> None:
    root = tmp_path / "candidate"
    app = root / "gateway" / "app"
    app.mkdir(parents=True)
    source = app / "connector_runtime_reconciliation.py"
    source.write_text("# candidate code\n", encoding="utf-8")
    functions = _shell_functions("validate_candidate_product_code")
    result = _run_bash(
        tmp_path,
        f"""
ROOT_DIR={shlex.quote(str(root))}
fail() {{ printf '%s\\n' "$1" >&2; exit 42; }}
sha256_file() {{ [[ "$1" == {shlex.quote(str(source))} ]] || exit 43; printf '%064d\\n' 1; }}
{functions}
validate_candidate_product_code
printf 'APP=%s\\nSHA=%s\\n' "${{CANDIDATE_APP_DIR}}" "${{CANDIDATE_CONNECTOR_RUNTIME_RECONCILIATION_SHA256}}"
""",
    )

    assert result.returncode == 0, result.stderr
    assert f"APP={app.resolve()}" in result.stdout
    assert f"SHA={'0' * 63}1" in result.stdout


@pytest.mark.parametrize(
    ("reported_module", "reported_sha", "expected_returncode"),
    [
        ("/app/app/connector_runtime_reconciliation.py", "a" * 64, 0),
        ("/app/app/old_connector_runtime_reconciliation.py", "a" * 64, 42),
        ("/app/app/connector_runtime_reconciliation.py", "b" * 64, 42),
    ],
)
def test_helper_import_provenance_requires_exact_path_and_candidate_digest(
    tmp_path: Path,
    reported_module: str,
    reported_sha: str,
    expected_returncode: int,
) -> None:
    functions = _shell_functions("verify_candidate_product_code_provenance")
    report = json.dumps({"module_file": reported_module, "sha256": reported_sha})
    result = _run_bash(
        tmp_path,
        f"""
HELPER_NAME=helper
CANDIDATE_CONNECTOR_RUNTIME_RECONCILIATION_SHA256={'a' * 64}
MOCK_REPORT={shlex.quote(report)}
fail() {{ printf '%s\\n' "$1" >&2; exit 42; }}
docker_mutate() {{ printf '%s\\n' "${{MOCK_REPORT}}"; }}
{functions}
verify_candidate_product_code_provenance
printf 'PROVENANCE=PASS\\n'
""",
    )

    assert result.returncode == expected_returncode
    if expected_returncode == 0:
        assert "PROVENANCE=PASS" in result.stdout
    else:
        assert "CANDIDATE_PRODUCT_CODE_PROVENANCE_MISMATCH" in result.stderr


def test_shell_binds_restored_release_identity_and_closed_provenance() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")

    for expected in (
        'AI_BOX_SOURCE_COMMIT_SHA=%s\\n\' "${RESTORED_SOURCE_COMMIT_SHA}"',
        'APP_VERSION=%s\\n\' "${RESTORED_SOURCE_RELEASE}"',
        '--source-commit-sha "${RESTORED_SOURCE_COMMIT_SHA}"',
        '.deployment_mode == "CUSTOMER_OWNED_CLOUD_PRIVATE"',
        "orchestrator_sha256",
        "validator_sha256",
        "backup_run_id",
        "restic_snapshot_id",
        "backup_manifest_sha256",
        "backed_up_product_sha",
        "restored_source_release",
        "live_deployed_sha",
        "dify_version",
        "dify_commit",
        "worker_image_id",
        'scope: "TECHNICAL_VALIDATION_ONLY"',
        'runtime_rebuild_acceptance: "NOT_CLAIMED"',
        'paid_pilot_ready: "NOT_CLAIMED"',
    ):
        assert expected in script


def test_pass_receipt_is_persisted_only_after_cleanup_and_invariant_checks() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")

    cleanup_position = script.rindex('cleanup || fail "CLEANUP_OWNERSHIP_INVALID"')
    live_check_position = script.rindex('fail "LIVE_RESOURCE_IDENTITY_CHANGED"')
    result_write_position = script.rindex("finalize_success_result")

    assert cleanup_position < live_check_position < result_write_position
    assert 'install -m 600 "${PROBE_RESULT}" "${RESULT_FILE}"' not in script


def test_docker_target_is_local_pinned_and_drift_stops_before_mutation(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "${FAKE_DOCKER_LOG}"
if [[ "$1" == "info" ]]; then
  count=0
  [[ ! -f "${FAKE_DOCKER_COUNT}" ]] || count="$(cat "${FAKE_DOCKER_COUNT}")"
  count=$((count + 1))
  printf '%s\\n' "${count}" > "${FAKE_DOCKER_COUNT}"
  if [[ "${count}" == "1" ]]; then
    printf '%s\\n' "expected-daemon"
  else
    printf '%s\\n' "drifted-daemon"
  fi
  exit 0
fi
exit 0
""",
        encoding="utf-8",
    )
    docker.chmod(0o700)
    socket_path = tmp_path / "docker.sock"
    socket_path.touch()

    functions = _shell_functions(
        "pin_local_docker_target",
        "verify_pinned_docker_target",
        "docker_mutate",
    )
    result = _run_bash(
        tmp_path,
        f"""
{functions}
export DOCKER_CONTEXT=remote-context
export DOCKER_TLS_VERIFY=1
export DOCKER_CERT_PATH=/tmp/remote-certificates
pin_local_docker_target "{socket_path}" expected-daemon
[[ -z "${{DOCKER_CONTEXT+x}}" ]]
[[ -z "${{DOCKER_TLS_VERIFY+x}}" ]]
[[ -z "${{DOCKER_CERT_PATH+x}}" ]]
[[ "${{DOCKER_HOST}}" == "unix://{socket_path}" ]]
docker_mutate network create must-not-run
""",
        env={
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "FAKE_DOCKER_LOG": str(tmp_path / "docker.log"),
            "FAKE_DOCKER_COUNT": str(tmp_path / "docker.count"),
        },
    )

    assert result.returncode != 0
    calls = (tmp_path / "docker.log").read_text(encoding="utf-8")
    assert calls.count("info --format") == 2
    assert "network create must-not-run" not in calls

    (tmp_path / "docker.log").write_text("", encoding="utf-8")
    (tmp_path / "docker.count").unlink()
    result = _run_bash(
        tmp_path,
        f"""
{functions}
pin_local_docker_target "{socket_path}" wrong-daemon
docker_mutate network create must-not-run
""",
        env={
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "FAKE_DOCKER_LOG": str(tmp_path / "docker.log"),
            "FAKE_DOCKER_COUNT": str(tmp_path / "docker.count"),
        },
    )
    assert result.returncode != 0
    calls = (tmp_path / "docker.log").read_text(encoding="utf-8")
    assert calls.count("info --format") == 1
    assert "network create must-not-run" not in calls

    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    socket_gate = script.index('require_local_docker_socket "/var/run/docker.sock"')
    pin_gate = script.index('pin_local_docker_target "/var/run/docker.sock"')
    assert socket_gate < pin_gate
    assert 'pin_local_docker_target "/var/run/docker.sock"' in script


def test_docker_query_failure_is_not_treated_as_resource_absence(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
exit 70
""",
        encoding="utf-8",
    )
    docker.chmod(0o700)
    functions = _shell_functions("owned_resource_identity", "assert_no_owned_resources")
    result = _run_bash(
        tmp_path,
        f"""
{functions}
TEST_ID=123e4567-e89b-42d3-a456-426614174000
owned_resource_identity container missing
""",
        env={"PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"},
    )
    assert result.returncode == 2

    result = _run_bash(
        tmp_path,
        f"""
{functions}
TEST_ID=123e4567-e89b-42d3-a456-426614174000
assert_no_owned_resources
""",
        env={"PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"},
    )
    assert result.returncode != 0


def test_remove_owned_resource_handles_absent_present_and_query_error(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
case "${FAKE_MODE}:$1" in
  absent:ps) exit 0 ;;
  error:ps) exit 70 ;;
  present:ps) printf '%s\\n' engine-1 ;;
  present:inspect) printf '%s\\n' "true|${TEST_ID}|${OWNER_LABEL}" ;;
  *) exit 71 ;;
esac
""",
        encoding="utf-8",
    )
    docker.chmod(0o700)
    functions = _shell_functions(
        "owned_resource_identity",
        "verify_owned_resource",
        "ledger_contains_resource",
        "remove_owned_resource",
    )
    ledger = tmp_path / "ledger.txt"
    ledger.write_text("container|disposable|engine-1\n", encoding="utf-8")
    mutation_log = tmp_path / "mutations.log"
    body = f"""
TEST_ID=123e4567-e89b-42d3-a456-426614174000
OWNER_LABEL=pilot-rc-runtime-rebuild
export TEST_ID OWNER_LABEL
RESOURCE_LEDGER={ledger}
docker_mutate() {{ printf '%s\\n' "$*" >> {mutation_log}; }}
{functions}
remove_owned_resource container disposable
"""

    result = _run_bash(
        tmp_path,
        body,
        env={
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "FAKE_MODE": "absent",
        },
    )
    assert result.returncode == 0, result.stderr
    assert not mutation_log.exists()

    result = _run_bash(
        tmp_path,
        body,
        env={
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "FAKE_MODE": "present",
        },
    )
    assert result.returncode == 0, result.stderr
    assert mutation_log.read_text(encoding="utf-8") == "rm -f disposable\n"
    mutation_log.unlink()

    result = _run_bash(
        tmp_path,
        body,
        env={
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "FAKE_MODE": "error",
        },
    )
    assert result.returncode != 0
    assert not mutation_log.exists()


def test_cleanup_failure_state_and_failure_receipt_survive_scratch_cleanup() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")

    assert 'CLEANUP_STATE="PENDING"' in script
    assert 'CLEANUP_STATE="FAILED"' in script
    assert '[[ "${CLEANUP_STATE}" != "FAILED" ]] || return 1' in script
    cleanup = script[script.index("cleanup() {") : script.index("on_exit() {")]
    assert "rm -rf" not in cleanup
    on_exit = script[script.index("on_exit() {") : script.index('[[ "$(id -u)"')]
    assert on_exit.index("write_failure_result") < on_exit.index("cleanup")
    assert on_exit.index("cleanup") < on_exit.index("finalize_failure_result")
    assert on_exit.index("finalize_failure_result") < on_exit.index("remove_test_root")
    failure_writer = script[
        script.index("write_failure_result() {") : script.index(
            "finalize_failure_result() {"
        )
    ]
    assert "error_code" in failure_writer
    assert "stage" in failure_writer
    assert "error_detail" not in failure_writer


def test_cleanup_query_failure_remains_failed_across_repeated_cleanup(
    tmp_path: Path,
) -> None:
    cleanup_function = _shell_functions("cleanup")
    result = _run_bash(
        tmp_path,
        f"""
verify_pinned_docker_target() {{ return 0; }}
remove_owned_resource() {{ return 0; }}
dify_resource_inventory() {{ return 70; }}
verify_disposable_dify_resources() {{ return 0; }}
SHORT_LIVED_CONTAINERS=(short-lived)
HELPER_NAME=helper
PG_NAME=postgres
PG_VOLUME=postgres-volume
NORMALIZER_TOKENIZER_VOLUME=tokenizer-volume
DOCLING_ARTIFACTS_VOLUME=docling-volume
PRODUCT_NETWORK=product-network
DIFY_RESOURCE_STATE={tmp_path / 'dify.txt'}
CLEANUP_STATE=PENDING
{cleanup_function}
cleanup_status=0
cleanup || cleanup_status=$?
[[ "${{cleanup_status}}" == "1" ]]
[[ "${{CLEANUP_STATE}}" == "FAILED" ]]
cleanup_status=0
cleanup || cleanup_status=$?
[[ "${{cleanup_status}}" == "1" ]]
[[ "${{CLEANUP_STATE}}" == "FAILED" ]]
""",
    )
    assert result.returncode == 0, result.stderr


def test_full_cleanup_succeeds_when_all_planned_resources_are_already_absent(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
case "$1" in
  ps|network|volume) exit 0 ;;
  *) exit 70 ;;
esac
""",
        encoding="utf-8",
    )
    docker.chmod(0o700)
    functions = _shell_functions(
        "owned_resource_identity",
        "remove_owned_resource",
        "cleanup",
    )
    result = _run_bash(
        tmp_path,
        f"""
verify_pinned_docker_target() {{ return 0; }}
ledger_contains_resource() {{ return 1; }}
verify_owned_resource() {{ return 1; }}
docker_mutate() {{ return 70; }}
dify_resource_inventory() {{ return 0; }}
verify_disposable_dify_resources() {{ return 1; }}
SHORT_LIVED_CONTAINERS=(already-removed)
HELPER_NAME=helper
PG_NAME=postgres
PG_VOLUME=postgres-volume
NORMALIZER_TOKENIZER_VOLUME=tokenizer-volume
DOCLING_ARTIFACTS_VOLUME=docling-volume
PRODUCT_NETWORK=product-network
DIFY_RESOURCE_STATE={tmp_path / 'dify.txt'}
CLEANUP_STATE=PENDING
{functions}
cleanup
[[ "${{CLEANUP_STATE}}" == "PASS" ]]
""",
        env={"PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"},
    )
    assert result.returncode == 0, result.stderr


def test_cleanup_refuses_delete_when_ledger_or_label_identity_mismatches(
    tmp_path: Path,
) -> None:
    remove_function = _shell_functions("remove_owned_resource")
    for failing_check in ("ledger_contains_resource", "verify_owned_resource"):
        log = tmp_path / f"{failing_check}.log"
        result = _run_bash(
            tmp_path,
            f"""
owned_resource_identity() {{ printf '%s\\n' engine-1; }}
ledger_contains_resource() {{ [[ "{failing_check}" != "ledger_contains_resource" ]]; }}
verify_owned_resource() {{ [[ "{failing_check}" != "verify_owned_resource" ]]; }}
docker_mutate() {{ printf '%s\\n' "$*" >> {log}; }}
{remove_function}
status=0
remove_owned_resource container disposable || status=$?
[[ "${{status}}" != "0" ]]
[[ ! -e {log} ]]
""",
        )
        assert result.returncode == 0, result.stderr


def test_failure_receipt_is_saved_before_cleanup_and_finalized_without_detail(
    tmp_path: Path,
) -> None:
    result_file = tmp_path / "result.json"
    functions = _shell_functions(
        "write_closed_result",
        "replace_closed_result",
        "write_failure_result",
        "finalize_failure_result",
    )
    result = _run_bash(
        tmp_path,
        f"""
RESULT_FILE={result_file}
TEST_ID=123e4567-e89b-42d3-a456-426614174000
CURRENT_STAGE=FRESH_DIFY_START
FAILURE_CODE=DOCKER_TARGET_IDENTITY_MISMATCH
{functions}
write_failure_result PENDING
finalize_failure_result FAILED
""",
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result_file.read_text(encoding="ascii"))
    assert payload == {
        "cleanup": "FAILED",
        "error_code": "DOCKER_TARGET_IDENTITY_MISMATCH",
        "format": "AI_BOX_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD",
        "paid_pilot_ready": "NOT_CLAIMED",
        "plan_item": "PILOT-RC",
        "runtime_rebuild_acceptance": "NOT_CLAIMED",
        "schema_version": 1,
        "scope": "TECHNICAL_VALIDATION_ONLY",
        "stage": "FRESH_DIFY_START",
        "status": "FAIL",
        "test_id": "123e4567-e89b-42d3-a456-426614174000",
    }
    assert "password" not in result_file.read_text(encoding="ascii").lower()


def test_success_result_uses_pending_record_and_atomic_final_publish(
    tmp_path: Path,
) -> None:
    result_file = tmp_path / "result.json"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "ledger.txt").write_text("evidence", encoding="utf-8")
    functions = _shell_functions(
        "write_closed_result",
        "replace_closed_result",
        "write_success_pending_result",
        "finalize_success_result",
    )
    valid_result = {
        "cleanup": "PASS",
        "format": "AI_BOX_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD",
        "paid_pilot_ready": "NOT_CLAIMED",
        "plan_item": "PILOT-RC",
        "runtime_rebuild_acceptance": "NOT_CLAIMED",
        "schema_version": 1,
        "scope": "TECHNICAL_VALIDATION_ONLY",
        "status": "PASS",
        "test_id": "123e4567-e89b-42d3-a456-426614174000",
    }
    result = _run_bash(
        tmp_path,
        f"""
RESULT_FILE={result_file}
TEST_ID=123e4567-e89b-42d3-a456-426614174000
{functions}
write_success_pending_result
status=0
finalize_success_result '{{"status":"PASS"}}' || status=$?
[[ "${{status}}" != "0" ]]
""",
    )
    assert result.returncode == 0, result.stderr
    pending = json.loads(result_file.read_text(encoding="ascii"))
    assert pending["status"] == "IN_PROGRESS"
    assert pending["cleanup"] == "PENDING"
    assert (scratch / "ledger.txt").is_file()

    result = _run_bash(
        tmp_path,
        f"""
RESULT_FILE={result_file}
TEST_ID=123e4567-e89b-42d3-a456-426614174000
{functions}
finalize_success_result '{json.dumps(valid_result, separators=(',', ':'))}'
""",
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result_file.read_text(encoding="ascii")) == valid_result

    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    write_closed_result = script[
        script.index("write_closed_result() {") : script.index(
            "write_success_pending_result() {"
        )
    ]
    assert "os.link(" in write_closed_result
    pending_position = script.rindex("write_success_pending_result")
    cleanup_position = script.rindex('cleanup || fail "CLEANUP_OWNERSHIP_INVALID"')
    scratch_position = script.rindex('remove_test_root || fail "SCRATCH_CLEANUP_FAILED"')
    final_position = script.rindex("finalize_success_result")
    assert pending_position < cleanup_position < scratch_position < final_position


def test_success_finalize_fsync_failure_restores_non_pass_record(
    tmp_path: Path,
) -> None:
    result_file = tmp_path / "result.json"
    injector = tmp_path / "injector"
    injector.mkdir()
    (injector / "sitecustomize.py").write_text(
        """import os
_real_fsync = os.fsync
_calls = 0
def _injected_fsync(fd):
    global _calls
    _calls += 1
    if _calls == int(os.environ.get("AI_BOX_FAIL_FSYNC_AT", "0")):
        raise OSError("injected fsync failure")
    return _real_fsync(fd)
os.fsync = _injected_fsync
""",
        encoding="utf-8",
    )
    functions = _shell_functions(
        "write_closed_result",
        "replace_closed_result",
        "write_success_pending_result",
        "finalize_success_result",
    )
    valid_result = {
        "cleanup": "PASS",
        "format": "AI_BOX_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD",
        "paid_pilot_ready": "NOT_CLAIMED",
        "plan_item": "PILOT-RC",
        "runtime_rebuild_acceptance": "NOT_CLAIMED",
        "schema_version": 1,
        "scope": "TECHNICAL_VALIDATION_ONLY",
        "status": "PASS",
        "test_id": "123e4567-e89b-42d3-a456-426614174000",
    }
    result = _run_bash(
        tmp_path,
        f"""
RESULT_FILE={result_file}
TEST_ID=123e4567-e89b-42d3-a456-426614174000
{functions}
write_success_pending_result
AI_BOX_FAIL_FSYNC_AT=2 PYTHONPATH={injector} \
  finalize_success_result '{json.dumps(valid_result, separators=(',', ':'))}'
""",
    )
    assert result.returncode != 0
    payload = json.loads(result_file.read_text(encoding="ascii"))
    assert payload["status"] == "IN_PROGRESS"
    assert payload["cleanup"] == "PENDING"
    assert not list(tmp_path.glob("result.json.tmp-*"))
    assert not list(tmp_path.glob("result.json.rollback-*"))


def test_success_finalize_repeated_post_publish_fsync_failure_restores_non_pass(
    tmp_path: Path,
) -> None:
    result_file = tmp_path / "result.json"
    injector = tmp_path / "injector"
    injector.mkdir()
    (injector / "sitecustomize.py").write_text(
        """import os
_real_fsync = os.fsync
_real_replace = os.replace
_pass_published = False
def _tracked_replace(source, target):
    global _pass_published
    result = _real_replace(source, target)
    if ".tmp-" in source and target.endswith("result.json"):
        _pass_published = True
    return result
def _injected_fsync(fd):
    if _pass_published:
        raise OSError("injected persistent post-publish fsync failure")
    return _real_fsync(fd)
os.replace = _tracked_replace
os.fsync = _injected_fsync
""",
        encoding="utf-8",
    )
    functions = _shell_functions(
        "write_closed_result",
        "replace_closed_result",
        "write_success_pending_result",
        "finalize_success_result",
    )
    valid_result = {
        "cleanup": "PASS",
        "format": "AI_BOX_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD",
        "paid_pilot_ready": "NOT_CLAIMED",
        "plan_item": "PILOT-RC",
        "runtime_rebuild_acceptance": "NOT_CLAIMED",
        "schema_version": 1,
        "scope": "TECHNICAL_VALIDATION_ONLY",
        "status": "PASS",
        "test_id": "123e4567-e89b-42d3-a456-426614174000",
    }
    result = _run_bash(
        tmp_path,
        f"""
RESULT_FILE={result_file}
TEST_ID=123e4567-e89b-42d3-a456-426614174000
{functions}
write_success_pending_result
PYTHONPATH={injector} \
  finalize_success_result '{json.dumps(valid_result, separators=(',', ':'))}'
""",
    )
    assert result.returncode != 0
    payload = json.loads(result_file.read_text(encoding="ascii"))
    assert payload["status"] == "IN_PROGRESS"
    assert payload["cleanup"] == "PENDING"


def test_success_finalize_backup_prepare_failure_does_not_publish_pass(
    tmp_path: Path,
) -> None:
    result_file = tmp_path / "result.json"
    injector = tmp_path / "injector"
    injector.mkdir()
    (injector / "sitecustomize.py").write_text(
        """import os
def _injected_link(*args, **kwargs):
    raise OSError("injected backup preparation failure")
os.link = _injected_link
""",
        encoding="utf-8",
    )
    functions = _shell_functions(
        "write_closed_result",
        "replace_closed_result",
        "write_success_pending_result",
        "finalize_success_result",
    )
    valid_result = {
        "cleanup": "PASS",
        "format": "AI_BOX_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD",
        "paid_pilot_ready": "NOT_CLAIMED",
        "plan_item": "PILOT-RC",
        "runtime_rebuild_acceptance": "NOT_CLAIMED",
        "schema_version": 1,
        "scope": "TECHNICAL_VALIDATION_ONLY",
        "status": "PASS",
        "test_id": "123e4567-e89b-42d3-a456-426614174000",
    }
    result = _run_bash(
        tmp_path,
        f"""
RESULT_FILE={result_file}
TEST_ID=123e4567-e89b-42d3-a456-426614174000
{functions}
write_success_pending_result
PYTHONPATH={injector} \
  finalize_success_result '{json.dumps(valid_result, separators=(',', ':'))}'
""",
    )
    assert result.returncode != 0
    payload = json.loads(result_file.read_text(encoding="ascii"))
    assert payload["status"] == "IN_PROGRESS"
    assert payload["cleanup"] == "PENDING"


def test_success_finalize_unconfirmed_restore_removes_pass_and_keeps_backup(
    tmp_path: Path,
) -> None:
    result_file = tmp_path / "result.json"
    injector = tmp_path / "injector"
    injector.mkdir()
    (injector / "sitecustomize.py").write_text(
        """import os
_real_fsync = os.fsync
_real_replace = os.replace
_pass_published = False
def _tracked_replace(source, target):
    global _pass_published
    if ".rollback-" in source:
        raise OSError("injected restore failure")
    result = _real_replace(source, target)
    if ".tmp-" in source and target.endswith("result.json"):
        _pass_published = True
    return result
def _injected_fsync(fd):
    if _pass_published:
        raise OSError("injected post-publish fsync failure")
    return _real_fsync(fd)
os.replace = _tracked_replace
os.fsync = _injected_fsync
""",
        encoding="utf-8",
    )
    functions = _shell_functions(
        "write_closed_result",
        "replace_closed_result",
        "write_success_pending_result",
        "finalize_success_result",
    )
    valid_result = {
        "cleanup": "PASS",
        "format": "AI_BOX_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD",
        "paid_pilot_ready": "NOT_CLAIMED",
        "plan_item": "PILOT-RC",
        "runtime_rebuild_acceptance": "NOT_CLAIMED",
        "schema_version": 1,
        "scope": "TECHNICAL_VALIDATION_ONLY",
        "status": "PASS",
        "test_id": "123e4567-e89b-42d3-a456-426614174000",
    }
    result = _run_bash(
        tmp_path,
        f"""
RESULT_FILE={result_file}
TEST_ID=123e4567-e89b-42d3-a456-426614174000
{functions}
write_success_pending_result
PYTHONPATH={injector} \
  finalize_success_result '{json.dumps(valid_result, separators=(',', ':'))}'
""",
    )
    assert result.returncode != 0
    assert not result_file.exists()
    backups = list(tmp_path.glob("result.json.rollback-*"))
    assert len(backups) == 1
    payload = json.loads(backups[0].read_text(encoding="ascii"))
    assert payload["status"] == "IN_PROGRESS"
    assert payload["cleanup"] == "PENDING"


def test_success_finalize_rollback_unlink_failure_restores_non_pass(
    tmp_path: Path,
) -> None:
    result_file = tmp_path / "result.json"
    injector = tmp_path / "injector"
    injector.mkdir()
    (injector / "sitecustomize.py").write_text(
        """import os
_real_unlink = os.unlink
_failed = False
def _injected_unlink(path, *args, **kwargs):
    global _failed
    if ".rollback-" in path and not _failed:
        _failed = True
        raise OSError("injected rollback unlink failure")
    return _real_unlink(path, *args, **kwargs)
os.unlink = _injected_unlink
""",
        encoding="utf-8",
    )
    functions = _shell_functions(
        "write_closed_result",
        "replace_closed_result",
        "write_success_pending_result",
        "finalize_success_result",
    )
    valid_result = {
        "cleanup": "PASS",
        "format": "AI_BOX_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD",
        "paid_pilot_ready": "NOT_CLAIMED",
        "plan_item": "PILOT-RC",
        "runtime_rebuild_acceptance": "NOT_CLAIMED",
        "schema_version": 1,
        "scope": "TECHNICAL_VALIDATION_ONLY",
        "status": "PASS",
        "test_id": "123e4567-e89b-42d3-a456-426614174000",
    }
    result = _run_bash(
        tmp_path,
        f"""
RESULT_FILE={result_file}
TEST_ID=123e4567-e89b-42d3-a456-426614174000
{functions}
write_success_pending_result
PYTHONPATH={injector} \
  finalize_success_result '{json.dumps(valid_result, separators=(',', ':'))}'
""",
    )
    assert result.returncode != 0
    payload = json.loads(result_file.read_text(encoding="ascii"))
    assert payload["status"] == "IN_PROGRESS"
    assert payload["cleanup"] == "PENDING"


def test_disposable_helper_env_initializes_settings_from_clean_environment(
    tmp_path: Path,
) -> None:
    helper_env = tmp_path / "helper.env"
    functions = _shell_functions("write_helper_env")
    result = _run_bash(
        tmp_path,
        f"""
{functions}
HELPER_ENV={helper_env}
PG_NAME=disposable-postgres
POSTGRES_PASSWORD=local-test-password
DIFY_ADMIN_PASSWORD=local-dify-password
RESTORED_SOURCE_COMMIT_SHA=85cd7eae55e08534e1d7ed3c8a5d44caec726d31
RESTORED_SOURCE_RELEASE=85cd7ea
write_helper_env
""",
    )
    assert result.returncode == 0, result.stderr

    settings_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(ROOT / "gateway"),
    }
    for line in helper_env.read_text(encoding="utf-8").splitlines():
        key, value = line.split("=", 1)
        settings_env[key] = value
    validation = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from app.config import Settings; "
                "s=Settings(_env_file=None); "
                "assert s.ai_box_line_handoff_enabled == 'false'; "
                "assert s.deployment_environment == 'TEST'"
            ),
        ],
        cwd=tmp_path,
        env=settings_env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert validation.returncode == 0, validation.stderr


@pytest.mark.parametrize(
    "variable_names",
    (
        ("RESOURCE_LEDGER", "LIVE_PROVENANCE_ACTUAL"),
        ("POSTGRES_ENV", "HELPER_ENV"),
    ),
)
def test_private_runtime_files_are_initialized_independently(
    tmp_path: Path,
    variable_names: tuple[str, str],
) -> None:
    first_path = tmp_path / "private files" / "first file"
    second_path = tmp_path / "private files" / "second file"
    first_path.parent.mkdir()
    commands = _private_file_initialization_commands(*variable_names)
    result = _run_bash(
        tmp_path,
        f"""
{variable_names[0]}={shlex.quote(str(first_path))}
{variable_names[1]}={shlex.quote(str(second_path))}
{commands}
""",
    )

    assert result.returncode == 0, result.stderr
    for path in (first_path, second_path):
        assert path.is_file()
        assert not path.is_symlink()
        stat_result = path.stat()
        assert stat_result.st_size == 0
        assert stat_result.st_mode & 0o777 == 0o600
        assert stat_result.st_uid == os.getuid()


@pytest.mark.parametrize(
    "variable_names",
    (
        ("RESOURCE_LEDGER", "LIVE_PROVENANCE_ACTUAL"),
        ("POSTGRES_ENV", "HELPER_ENV"),
    ),
)
def test_private_runtime_file_initialization_stops_on_creation_failure(
    tmp_path: Path,
    variable_names: tuple[str, str],
) -> None:
    first_path = tmp_path / "private files" / "first file"
    second_path = tmp_path / "missing parent" / "second file"
    sentinel = tmp_path / "must-not-run"
    first_path.parent.mkdir()
    commands = _private_file_initialization_commands(*variable_names)
    result = _run_bash(
        tmp_path,
        f"""
{variable_names[0]}={shlex.quote(str(first_path))}
{variable_names[1]}={shlex.quote(str(second_path))}
{commands}
printf reached > {shlex.quote(str(sentinel))}
""",
    )

    assert result.returncode != 0
    assert not sentinel.exists()


def test_live_provenance_rejects_wrong_image_manifest_or_schema(
    tmp_path: Path,
) -> None:
    expected = {
        "format": "AI_BOX_RUNTIME_REBUILD_LIVE_PROVENANCE_V1",
        "schema_version": 1,
        "source_commit_sha": "85cd7eae55e08534e1d7ed3c8a5d44caec726d31",
        "running_manifest_sha256": "a" * 64,
        "api_image_id": f"sha256:{'b' * 64}",
        "worker_image_id": f"sha256:{'c' * 64}",
        "schema_revision": "0021_nas_smb_source_scope",
        "docker_daemon_id": "daemon-1",
    }
    expected_path = tmp_path / "expected.json"
    actual_path = tmp_path / "actual.json"
    expected_path.write_text(json.dumps(expected), encoding="utf-8")
    functions = _shell_functions("validate_live_provenance")

    for key, wrong_value in (
        ("running_manifest_sha256", "d" * 64),
        ("worker_image_id", f"sha256:{'e' * 64}"),
        ("schema_revision", "wrong-schema"),
    ):
        actual = dict(expected)
        actual[key] = wrong_value
        actual_path.write_text(json.dumps(actual), encoding="utf-8")
        result = _run_bash(
            tmp_path,
            f"""
{functions}
validate_live_provenance {expected_path} {actual_path}
""",
        )
        assert result.returncode != 0, key

    actual_path.write_text(json.dumps(expected), encoding="utf-8")
    result = _run_bash(
        tmp_path,
        f"""
{functions}
validate_live_provenance {expected_path} {actual_path}
""",
    )
    assert result.returncode == 0, result.stderr

    script = SHELL_VALIDATOR.read_text(encoding="utf-8")
    provenance_gate = script.index('validate_live_provenance "${LIVE_PROVENANCE_FILE}"')
    first_disposable_write = min(
        script.index("docker_mutate network create"),
        script.index("docker_mutate volume create"),
        script.index('run_owned_short_lived "${METADATA_RESTORE_NAME}"'),
    )
    assert provenance_gate < first_disposable_write


def test_restored_database_schema_is_checked_before_product_preflight() -> None:
    script = SHELL_VALIDATOR.read_text(encoding="utf-8")

    restore = script.index('pg_restore --exit-on-error --single-transaction')
    actual_schema = script.index('RESTORED_SCHEMA_REVISION="$(docker_mutate exec')
    schema_gate = script.index('fail "RESTORED_SCHEMA_MISMATCH"')
    product_preflight = script.index('--action PREFLIGHT "${COMMON_ARGS[@]}"')
    assert restore < actual_schema < schema_gate < product_preflight
