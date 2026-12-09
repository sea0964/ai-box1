from __future__ import annotations

import importlib.util
import base64
from contextlib import contextmanager
import hashlib
import json
import os
import re
import selectors
import signal
import subprocess
import sys
import time
from argparse import Namespace
from pathlib import Path
from typing import Callable
from uuid import uuid4

import pytest

from app import restore_probe_receipt as probe_receipt


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "backup_restore_operator",
    ROOT / "scripts" / "backup_restore_operator.py",
)
assert SPEC and SPEC.loader
operator = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(operator)


SHA = "a" * 40


def write_probe_receipts(root: Path, restore_test_id: str) -> None:
    root.mkdir(mode=0o700)
    for filename, probe_type in operator.REQUIRED_PROBE_RECEIPTS.items():
        operator.write_private_json(
            root / filename,
            {
                "completed_at": "2028-03-01T00:04:00Z",
                "probe_type": probe_type,
                "restore_test_id": restore_test_id,
                "status": "PASS",
            },
        )


def encoded_key(byte: int) -> str:
    return base64.urlsafe_b64encode(bytes([byte]) * 32).decode("ascii").rstrip("=")


def test_operator_shell_supports_only_current_private_delivery_modes() -> None:
    script = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(encoding="utf-8")
    assert re.search(
        r'"\$\{deployment_mode\}" == "?CUSTOMER_OWNED_CLOUD_PRIVATE"? '
        r'\|\| "\$\{deployment_mode\}" == "?ON_SITE"?',
        script,
    )
    assert "SAAS" not in script
    assert "VENDOR" not in script


def test_backup_operator_targets_the_selected_compose_project() -> None:
    script = ROOT / "scripts" / "cloud-private-backup.sh"
    command = f'source "{script}"; printf "%s" "$PROJECT_NAME"'
    selected = subprocess.run(
        ["bash", "-c", command],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "AI_BOX_PREPROD_COMPOSE_PROJECT_NAME": "aibox-e11-initial"},
    )
    assert selected.stdout == "aibox-e11-initial"


def test_backup_operator_uses_the_selected_dify_network() -> None:
    script = ROOT / "scripts" / "cloud-private-backup.sh"
    command = (
        f'source "{script}"; POSTGRES_SOCKET_DIR=/tmp; RESTIC_IMAGE=restic-test; '
        'docker() { printf "%s" "$AI_BOX_DIFY_COMPOSE_PROJECT_NAME"; }; compose ps'
    )
    selected = subprocess.run(
        ["bash", "-c", command],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "AI_BOX_PREPROD_DIFY_COMPOSE_PROJECT_NAME": "aibox-e11-initial-dify",
        },
    )
    assert selected.stdout == "aibox-e11-initial-dify"


def test_source_compose_uses_explicit_state_root_postgres_socket_boundary() -> None:
    script = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(encoding="utf-8")
    dispatch = script.split('case "${1:-}" in', 1)[1]
    prepare_case = dispatch.split("prepare-sentinel)", 1)[1].split(";;", 1)[0]
    backup_case = dispatch.split("backup)", 1)[1].split(";;", 1)[0]
    restore_case = dispatch.split("restore-test)", 1)[1].split(";;", 1)[0]

    assert "require_source_compose_state_root()" in script
    assert 'SOURCE_STATE_ROOT="${AI_BOX_PREPROD_STATE_ROOT:-}"' in script
    assert 'POSTGRES_SOCKET_DIR="${SOURCE_STATE_ROOT}/postgres-socket"' in script
    assert '[[ "${SOURCE_STATE_ROOT}" = /* && "${SOURCE_STATE_ROOT}" != "/" ]]' in script
    assert '[[ "${SOURCE_STATE_ROOT}" == "${canonical_root}" ]]' in script
    assert '[[ -d "${POSTGRES_SOCKET_DIR}" && ! -L "${POSTGRES_SOCKET_DIR}" ]]' in script
    assert 'AI_BOX_POSTGRES_SOCKET_DIR="${POSTGRES_SOCKET_DIR}"' in script
    source_body = script.split("restore_test() {", 1)[0]
    assert "POSTGRES_HOST" not in source_body
    assert "POSTGRES_PORT" not in source_body
    assert "require_source_compose_state_root" in prepare_case
    assert "require_source_compose_state_root" in backup_case
    assert "require_source_compose_state_root" not in restore_case


def test_combined_restore_verifier_uses_synthetic_source_socket_boundary() -> None:
    script = (ROOT / "scripts" / "verify-backup-restore-combined.sh").read_text(
        encoding="utf-8"
    )
    common_env = script.split("COMMON_ENV=(", 1)[1].split(")", 1)[0]

    assert 'SOURCE_STATE_ROOT="${TEST_ROOT}/source-state"' in script
    assert 'POSTGRES_SOCKET_DIR="${SOURCE_STATE_ROOT}/postgres-socket"' in script
    assert "source_compose()" in script
    assert 'AI_BOX_POSTGRES_SOCKET_DIR="${POSTGRES_SOCKET_DIR}"' in script
    assert 'AI_BOX_PREPROD_STATE_ROOT="${SOURCE_STATE_ROOT}"' in common_env
    assert '-v "${SOURCE_STATE_ROOT}:/state"' in script
    assert "/state/postgres-socket" in script
    assert 'chown "${POSTGRES_IDENTITY}"' not in script
    for required_source_env in (
        "AI_BOX_SOURCE_COMMIT_SHA",
        "AI_BOX_LINE_HANDOFF_ENABLED",
        "AI_BOX_LINE_HANDOFF_KEY_POLICY_JSON",
        "AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE",
        "AI_BOX_LINE_HANDOFF_CONFIG_GENERATION",
        "GOOGLE_OAUTH_CLIENT_ID",
        "GOOGLE_OAUTH_CLIENT_SECRET",
        "DIFY_SMOKE_ADMIN_PASSWORD",
    ):
        assert f"{required_source_env}=" in script
    assert 'POSTGRES_HOST="127.0.0.1"' not in script
    assert 'POSTGRES_PORT="' not in common_env


def test_combined_restore_can_avoid_occupied_disposable_host_ports() -> None:
    script = (ROOT / "scripts" / "verify-backup-restore-combined.sh").read_text(
        encoding="utf-8"
    )
    assert '${AI_BOX_COMBINED_CADDY_HTTP_PORT:-18080}' in script
    assert '${AI_BOX_COMBINED_KEYCLOAK_HTTP_PORT:-18081}' in script
    assert '${AI_BOX_COMBINED_DIFY_HTTP_PORT:-18082}' in script
    for required_origin in (
        "KEYCLOAK_PUBLIC_ORIGIN",
        "KEYCLOAK_ISSUER",
        "AI_BOX_PUBLIC_ORIGIN",
        "AI_BOX_KEYCLOAK_PUBLIC_ORIGIN",
    ):
        assert f"printf '{required_origin}=" in script


def test_combined_restore_keeps_a_disposable_project_out_of_existing_stacks() -> None:
    script = (ROOT / "scripts" / "verify-backup-restore-combined.sh").read_text(
        encoding="utf-8"
    )
    source_compose = script.split("source_compose() {", 1)[1].split("cleanup() {", 1)[0]
    common_env = script.split("COMMON_ENV=(", 1)[1].split(")", 1)[0]
    restore_call = script.split('mv "${ENV_FILE}"', 1)[1].split("RESULT_FILE=", 1)[0]

    assert 'PROJECT_NAME="${AI_BOX_COMBINED_PROJECT_NAME:-aibox-customer-preprod}"' in script
    assert 'AI_BOX_COMBINED_PROJECT_NAME_INVALID' in script.split('TEST_ROOT="$(mktemp', 1)[0]
    assert 'AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${PROJECT_NAME}-dify"' in source_compose
    assert 'AI_BOX_PREPROD_COMPOSE_PROJECT_NAME="${PROJECT_NAME}"' in common_env
    assert 'AI_BOX_PREPROD_DIFY_COMPOSE_PROJECT_NAME="${PROJECT_NAME}-dify"' in common_env
    assert 'AI_BOX_PREPROD_COMPOSE_PROJECT_NAME="${PROJECT_NAME}"' in restore_call
    assert 'AI_BOX_PREPROD_DIFY_COMPOSE_PROJECT_NAME="${PROJECT_NAME}-dify"' in restore_call


def test_combined_restore_refuses_to_cleanup_a_project_it_did_not_create() -> None:
    script = (ROOT / "scripts" / "verify-backup-restore-combined.sh").read_text(
        encoding="utf-8"
    )
    cleanup = script.split("cleanup() {", 1)[1].split("trap cleanup", 1)[0]
    preflight = script.split('if docker ps -a', 1)[1].split('mkdir -m 700 "${RECOVERY_DIR}"', 1)[0]

    assert 'SOURCE_PROJECT_OWNED=0' in script.split("cleanup() {", 1)[0]
    assert '[[ "${SOURCE_PROJECT_OWNED}" == "1" ]]' in cleanup
    assert 'SOURCE_PROJECT_OWNED=1' in preflight


def test_combined_restore_checks_existing_web_identity_in_same_clone() -> None:
    combined = (ROOT / "scripts" / "verify-backup-restore-combined.sh").read_text(
        encoding="utf-8"
    )
    restore = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(
        encoding="utf-8"
    )
    fixture = (ROOT / "scripts" / "prepare-restore-drill-fixture.py").read_text(
        encoding="utf-8"
    )

    assert (ROOT / "scripts" / "restore-human-auth-smoke.py").is_file()
    assert "--human-provider-subject" in fixture
    assert "--human-provider-subject" in combined
    assert "AI_BOX_RESTORE_HUMAN_CREDENTIAL_FILE" in combined
    assert "AI_BOX_RESTORE_HUMAN_CREDENTIAL_FILE" in restore
    assert "restore-human-auth-smoke.py" in restore
    assert "RESTORE_HUMAN_WEB_OIDC:PASS" in (
        ROOT / "scripts" / "restore-human-auth-smoke.py"
    ).read_text(encoding="utf-8")


def test_combined_restore_human_has_required_keycloak_profile() -> None:
    combined = (ROOT / "scripts" / "verify-backup-restore-combined.sh").read_text(
        encoding="utf-8"
    )

    assert "-s email=restore-human@example.invalid" in combined
    assert "-s firstName=Restore" in combined
    assert "-s lastName=Human" in combined
    assert "-s emailVerified=true" in combined


def test_restore_human_login_form_rewrites_only_same_realm_action() -> None:
    spec = importlib.util.spec_from_file_location(
        "restore_human_auth_smoke", ROOT / "scripts" / "restore-human-auth-smoke.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    html = '<form id="kc-form-login" action="http://localhost:8081/realms/aibox/login-actions/authenticate?x=1">'
    assert module.resolve_login_action(html, "http://keycloak:8080") == (
        "http://keycloak:8080/realms/aibox/login-actions/authenticate?x=1"
    )
    with pytest.raises(ValueError, match="LOGIN_ACTION_INVALID"):
        module.resolve_login_action(
            '<form id="kc-form-login" action="https://other.invalid/realms/other/login-actions/authenticate">',
            "http://keycloak:8080",
        )

    assert module.safe_failure_code(ValueError("RESTORE_HUMAN_CALLBACK_INVALID")) == (
        "RESTORE_HUMAN_CALLBACK_INVALID"
    )
    assert module.safe_failure_code(ValueError("password=secret")) == "ValueError"

    assert module.callback_code(
        302, "http://localhost:8080/auth/callback?state=abc&code=one", "abc"
    ) == "one"
    with pytest.raises(ValueError, match="RESTORE_HUMAN_LOGIN_NOT_REDIRECTED"):
        module.callback_code(200, "", "abc")
    with pytest.raises(ValueError, match="RESTORE_HUMAN_REDIRECT_INVALID"):
        module.callback_code(302, "http://localhost:8081/realms/aibox/action", "abc")
    with pytest.raises(ValueError, match="RESTORE_HUMAN_STATE_INVALID"):
        module.callback_code(
            302, "http://localhost:8080/auth/callback?state=wrong&code=one", "abc"
        )
    with pytest.raises(ValueError, match="RESTORE_HUMAN_CODE_MISSING"):
        module.callback_code(302, "http://localhost:8080/auth/callback?state=abc", "abc")


def test_restore_runner_requires_independent_recovery_keyring_and_full_restic_check() -> None:
    script = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(encoding="utf-8")
    restore_body = script.split("restore_test() {", 1)[1].split("cleanup_restore_test() {", 1)[0]

    assert "AI_BOX_SECRET_RECOVERY_KEYRING_FILE" in restore_body
    assert "render-recovery-env" in restore_body
    assert "AI_BOX_RESTORE_GATEWAY_IMAGE" in restore_body
    assert "read_env_value SECRETSTORE_MASTER_KEY" not in restore_body
    assert "read_env_value SECRETSTORE_PREVIOUS_KEYS_JSON" not in restore_body
    assert "compose images" not in restore_body
    assert "--read-data-subset" not in script
    assert script.count("check --read-data") == 1
    assert "backup_restore_lock.py" in script
    assert "flock -n" not in script
    assert "mapfile" not in script


def test_restore_resources_are_labeled_and_cleanup_is_fail_closed() -> None:
    script = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(encoding="utf-8")

    assert "com.ctbzai.aibox.restore-test=true" in script
    assert "com.ctbzai.aibox.restore-test-id=${restore_test_id}" in script
    assert "com.ctbzai.aibox.owner=cloud-private-backup" in script
    assert "verify_restore_resource_labels" in script
    assert "RESTORE_TEST_RESOURCE_OWNERSHIP_MISMATCH" in script
    combined = (ROOT / "scripts" / "verify-backup-restore-combined.sh").read_text(
        encoding="utf-8"
    )
    assert "verify-restore-cleanup-ownership.sh" in combined


def test_restore_probe_receipts_use_image_user_then_return_to_root_custody() -> None:
    script = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(encoding="utf-8")
    restore_body = script.split("restore_test() {", 1)[1].split("cleanup_restore_test() {", 1)[0]

    assert 'probe_uid="$(docker run --rm --network none --entrypoint id "${gateway_image}" -u)"' in restore_body
    assert 'probe_gid="$(docker run --rm --network none --entrypoint id "${gateway_image}" -g)"' in restore_body
    assert 'chown "${probe_uid}:${probe_gid}" "${probe_root}"' in restore_body
    for receipt_name in ("product-state.json", "secret-rebind.json", "identity-auth.json"):
        assert receipt_name in restore_body
    assert 'chown root:root "${probe_root}/${receipt_name}"' in restore_body
    assert 'chmod 600 "${probe_root}/${receipt_name}"' in restore_body
    assert 'chown root:root "${probe_root}"' in restore_body
    assert 'chmod 700 "${probe_root}"' in restore_body
    assert '"${probe_root}"/*.json' not in restore_body
    assert "chown -R" not in restore_body
    assert "chmod 777" not in restore_body
    assert "chmod 755 \"${probe_root}\"" not in restore_body
    ordered_markers = (
        'docker image inspect "${gateway_image}"',
        'probe_uid="$(docker run --rm --network none --entrypoint id',
        'probe_gid="$(docker run --rm --network none --entrypoint id',
        'chown "${probe_uid}:${probe_gid}" "${probe_root}"',
        "python /tmp/restore-product-smoke.py",
        "python /tmp/backup-restore-sentinel.py probe",
        "python /tmp/restore-auth-smoke.py",
        '[[ "${#probe_entries[@]}" == "${#probe_receipt_names[@]}" ]]',
        'chown root:root "${probe_root}/${receipt_name}"',
        'chown root:root "${probe_root}"',
        "finalize-result",
    )
    positions = [restore_body.index(marker) for marker in ordered_markers]
    assert positions == sorted(positions)


def test_restore_private_inputs_use_exact_ephemeral_gateway_copies() -> None:
    script = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(encoding="utf-8")
    restore_body = script.split("restore_test() {", 1)[1].split("cleanup_restore_test() {", 1)[0]

    assert 'require_root_private_file "${AI_BOX_RESTORE_SENTINEL_PROBE_FILE}"' in restore_body
    assert 'require_root_private_file "${AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE}"' in restore_body
    assert 'ephemeral_sentinel="${restore_root}/restore-sentinel.gateway.json"' in restore_body
    assert 'ephemeral_oidc="${restore_root}/restore-oidc.gateway.json"' in restore_body
    assert (
        'prepare_ephemeral_restore_private_copy "${AI_BOX_RESTORE_SENTINEL_PROBE_FILE}" \\'
        in restore_body
    )
    assert '"${ephemeral_sentinel}" "${probe_uid}" "${probe_gid}"' in restore_body
    assert (
        'prepare_ephemeral_restore_private_copy "${AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE}" \\'
        in restore_body
    )
    assert '"${ephemeral_oidc}" "${probe_uid}" "${probe_gid}"' in restore_body
    assert (
        '-v "${ephemeral_sentinel}:/run/secrets/restore-sentinel.json:ro"'
        in restore_body
    )
    assert (
        '-v "${AI_BOX_RESTORE_SENTINEL_PROBE_FILE}:/run/secrets/restore-sentinel.json:ro"'
        not in restore_body
    )
    assert '-v "${ephemeral_oidc}:/run/secrets/restore-oidc.json:ro"' in restore_body
    assert (
        '-v "${AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE}:/run/secrets/restore-oidc.json:ro"'
        not in restore_body
    )
    assert 'chown "${AI_BOX_RESTORE_SENTINEL_PROBE_FILE}"' not in restore_body
    assert 'chmod "${AI_BOX_RESTORE_SENTINEL_PROBE_FILE}"' not in restore_body
    assert 'cp "${AI_BOX_RESTORE_SENTINEL_PROBE_FILE}"' not in restore_body
    assert 'cp -p "${AI_BOX_RESTORE_SENTINEL_PROBE_FILE}"' not in restore_body
    assert 'chown "${AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE}"' not in restore_body
    assert 'chmod "${AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE}"' not in restore_body
    assert 'cp "${AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE}"' not in restore_body
    assert 'cp -p "${AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE}"' not in restore_body
    api_block = restore_body.split('docker run -d --name "${api_name}"', 1)[1].split(
        'for _ in $(seq 1 40)', 1
    )[0]
    for forbidden in (
        "restore-oidc.json",
        "AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE",
        "ephemeral_oidc",
    ):
        assert forbidden not in api_block
    ordered_markers = (
        'require_root_private_file "${AI_BOX_RESTORE_SENTINEL_PROBE_FILE}"',
        'require_root_private_file "${AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE}"',
        'restore_root="$(mktemp -d',
        'probe_uid="$(docker run --rm --network none --entrypoint id',
        'probe_gid="$(docker run --rm --network none --entrypoint id',
        'prepare_ephemeral_restore_private_copy "${AI_BOX_RESTORE_SENTINEL_PROBE_FILE}"',
        'prepare_ephemeral_restore_private_copy "${AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE}"',
        "python /tmp/restore-product-smoke.py",
        "python /tmp/backup-restore-sentinel.py probe",
    )
    positions = [restore_body.index(marker) for marker in ordered_markers]
    assert positions == sorted(positions)

    copy_body = script.split("# EPHEMERAL_RESTORE_PRIVATE_COPY_PY_BEGIN", 1)[1].split(
        "# EPHEMERAL_RESTORE_PRIVATE_COPY_PY_END", 1
    )[0]
    for marker in (
        "os.O_RDONLY | os.O_NOFOLLOW",
        "os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW",
        "stat.S_ISREG",
        "hashlib.sha256",
        "os.fchown",
        "os.fchmod",
        "source_before",
        "source_after",
        "source_digest",
        "destination_digest",
        "restore-sentinel.gateway.json",
        "restore-oidc.gateway.json",
    ):
        assert marker in copy_body


def _ephemeral_restore_private_copy_program() -> str:
    script = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(encoding="utf-8")
    section = script.split("# EPHEMERAL_RESTORE_PRIVATE_COPY_PY_BEGIN", 1)[1].split(
        "# EPHEMERAL_RESTORE_PRIVATE_COPY_PY_END", 1
    )[0]
    return section.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]


def _run_ephemeral_restore_private_copy(
    source: Path, destination: Path
) -> subprocess.CompletedProcess[str]:
    uid = os.geteuid()
    gid = os.getegid()
    return subprocess.run(
        [
            sys.executable,
            "-",
            str(source),
            str(destination),
            str(uid),
            str(gid),
            str(uid),
            str(gid),
        ],
        input=_ephemeral_restore_private_copy_program(),
        text=True,
        capture_output=True,
        check=False,
    )


def test_ephemeral_restore_private_copies_are_exclusive_private_and_byte_exact(
    tmp_path: Path,
) -> None:
    restore_root = tmp_path / "aibox-restore-test.00000000-0000-4000-8000-000000000000.test"
    restore_root.mkdir(mode=0o700)
    restore_root.chmod(0o700)
    source = tmp_path / "restore-sentinel.json"
    source.write_bytes(b'{"expected_value":"test-only"}')
    source.chmod(0o600)
    source_before = (source.read_bytes(), source.stat().st_mode & 0o777)
    for filename in ("restore-sentinel.gateway.json", "restore-oidc.gateway.json"):
        destination = restore_root / filename
        completed = _run_ephemeral_restore_private_copy(source, destination)

        assert completed.returncode == 0, completed.stderr
        assert destination.read_bytes() == source.read_bytes()
        assert destination.stat().st_uid == os.geteuid()
        assert destination.stat().st_gid == os.getegid()
        assert destination.stat().st_mode & 0o777 == 0o400
        assert (source.read_bytes(), source.stat().st_mode & 0o777) == source_before

        repeated = _run_ephemeral_restore_private_copy(source, destination)
        assert repeated.returncode != 0

    assert (
        _run_ephemeral_restore_private_copy(
            source, restore_root / "secret.gateway.json"
        ).returncode
        != 0
    )


def test_ephemeral_restore_private_copy_rejects_symlinks_and_unsafe_source_mode(
    tmp_path: Path,
) -> None:
    restore_root = tmp_path / "aibox-restore-test.00000000-0000-4000-8000-000000000000.test"
    restore_root.mkdir(mode=0o700)
    restore_root.chmod(0o700)
    source = tmp_path / "restore-sentinel.json"
    source.write_bytes(b"private")
    source.chmod(0o600)

    source_link = tmp_path / "source-link.json"
    source_link.symlink_to(source)
    assert (
        _run_ephemeral_restore_private_copy(
            source_link, restore_root / "restore-sentinel.gateway.json"
        ).returncode
        != 0
    )

    destination_link = restore_root / "restore-sentinel.gateway.json"
    destination_link.symlink_to(source)
    assert _run_ephemeral_restore_private_copy(source, destination_link).returncode != 0
    destination_link.unlink()

    source.chmod(0o640)
    assert _run_ephemeral_restore_private_copy(source, destination_link).returncode != 0


def test_restore_cleanup_trap_captures_identity_before_function_scope_exits() -> None:
    script = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(encoding="utf-8")
    restore_body = script.split("restore_test() {", 1)[1].split("cleanup_restore_test() {", 1)[0]

    assert 'local cleanup_restore_test_id="$1" cleanup_restore_root="$2"' in restore_body
    assert "printf -v cleanup_trap_command" in restore_body
    assert 'trap "${cleanup_trap_command}" EXIT INT TERM' in restore_body
    assert 'cleanup_isolated "${restore_test_id}" "${restore_root}"' in restore_body
    assert "trap - EXIT INT TERM" in restore_body
    cleanup_body = restore_body.split("cleanup_isolated() {", 1)[1].split("\n  }", 1)[0]
    assert '${restore_test_id}' not in cleanup_body
    assert '${restore_root}' not in cleanup_body
    assert 'cleanup_labeled_restore_resources "${cleanup_restore_test_id}"' in cleanup_body
    assert '/tmp/aibox-restore-test."${cleanup_restore_test_id}".*' in cleanup_body
    assert '/private/tmp/aibox-restore-test."${cleanup_restore_test_id}".*' in cleanup_body
    assert '/private/var/folders/*/T/aibox-restore-test."${cleanup_restore_test_id}".*' in cleanup_body


def test_probe_receipt_writer_enforces_private_owner_and_canonical_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe_root = tmp_path / "probe-root"
    probe_root.mkdir(mode=0o700)
    probe_root.chmod(0o700)
    output = probe_root / "product-state.json"
    restore_test_id = str(uuid4())

    probe_receipt.write_probe_receipt(output, restore_test_id, "PRODUCT_STATE")

    value = json.loads(output.read_bytes())
    assert output.read_bytes() == json.dumps(
        value,
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")
    assert output.stat().st_mode & 0o777 == 0o600

    other_root = tmp_path / "other-root"
    other_root.mkdir(mode=0o700)
    other_root.chmod(0o700)
    actual_uid = os.geteuid()
    monkeypatch.setattr(probe_receipt.os, "geteuid", lambda: actual_uid + 1)
    with pytest.raises(probe_receipt.ProbeReceiptError):
        probe_receipt.write_probe_receipt(
            other_root / "secret-rebind.json", restore_test_id, "SECRET_REBIND"
        )


def test_recovery_keyring_renders_isolated_gateway_env_without_exposing_keys(
    tmp_path: Path,
) -> None:
    _, _, manifest, _ = build_artifacts(tmp_path)
    recovery_file = tmp_path / "recovery-keyring.json"
    operator.write_private_json(
        recovery_file,
        {
            "current_key_version": "v2",
            "keys": {"v1": encoded_key(1), "v2": encoded_key(2)},
        },
    )
    output = tmp_path / "isolated-secret.env"

    summary = operator.render_recovery_env(manifest, recovery_file, output)

    assert summary == {"status": "PASS"}
    assert output.read_text(encoding="utf-8") == (
        f"SECRETSTORE_MASTER_KEY={encoded_key(2)}\n"
        "SECRETSTORE_KEY_VERSION=v2\n"
        f'SECRETSTORE_PREVIOUS_KEYS_JSON={{"v1":"{encoded_key(1)}"}}\n'
    )
    assert output.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize(
    "payload",
    [
        {"current_key_version": "v2", "keys": {"v2": encoded_key(2)}},
        {
            "current_key_version": "v2",
            "keys": {"v1": encoded_key(1), "v2": encoded_key(2), "v3": encoded_key(3)},
        },
        {"current_key_version": "v2", "keys": {"v1": "not-base64", "v2": encoded_key(2)}},
        {"current_key_version": "v3", "keys": {"v1": encoded_key(1), "v2": encoded_key(2)}},
    ],
)
def test_recovery_keyring_rejects_missing_extra_malformed_or_unknown_current_version(
    tmp_path: Path,
    payload: dict[str, object],
) -> None:
    _, _, manifest, _ = build_artifacts(tmp_path)
    recovery_file = tmp_path / "recovery-keyring.json"
    operator.write_private_json(recovery_file, payload)

    with pytest.raises(operator.OperatorContractError):
        operator.render_recovery_env(manifest, recovery_file, tmp_path / "isolated-secret.env")


def test_recovery_keyring_rejects_noncanonical_duplicate_and_permissive_file(
    tmp_path: Path,
) -> None:
    _, _, manifest, _ = build_artifacts(tmp_path)
    recovery_file = tmp_path / "recovery-keyring.json"
    recovery_file.write_text(
        '{"current_key_version":"v2","keys":{"v1":"%s","v1":"%s","v2":"%s"}}'
        % (encoded_key(1), encoded_key(1), encoded_key(2)),
        encoding="utf-8",
    )
    recovery_file.chmod(0o600)
    with pytest.raises(operator.OperatorContractError):
        operator.render_recovery_env(manifest, recovery_file, tmp_path / "first.env")

    recovery_file.unlink()
    operator.write_private_json(
        recovery_file,
        {"current_key_version": "v2", "keys": {"v1": encoded_key(1), "v2": encoded_key(2)}},
    )
    recovery_file.chmod(0o644)
    with pytest.raises(operator.OperatorContractError):
        operator.render_recovery_env(manifest, recovery_file, tmp_path / "second.env")


def test_portable_operator_lock_executes_under_private_lock_file(tmp_path: Path) -> None:
    lock_file = tmp_path / "operator.lock"
    completed = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "backup_restore_lock.py"),
            "--lock-file",
            str(lock_file),
            "--",
            sys.executable,
            "-c",
            "import os; assert os.environ['AI_BOX_OPERATOR_LOCK_HELD'] == '1'",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert lock_file.stat().st_mode & 0o077 == 0

    lock_file.chmod(0o644)
    rejected = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "backup_restore_lock.py"),
            "--lock-file",
            str(lock_file),
            "--",
            sys.executable,
            "-c",
            "raise SystemExit(0)",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert rejected.returncode == 2
    assert "LOCK_UNAVAILABLE" in rejected.stderr


def test_target_initialization_is_closed_customer_controlled_and_non_overwriting(
    tmp_path: Path,
) -> None:
    target = tmp_path / "customer-target"
    marker = operator.init_target(target, [ROOT])

    assert marker == operator.validate_target(target, [ROOT])
    assert marker["target_kind"] == "LOCAL_OR_MOUNTED_CUSTOMER_FILESYSTEM"
    assert marker["vendor_management_payload_allowed"] is False
    assert (target / "restic").is_dir()
    assert (target / "receipts").is_dir()
    assert oct((target / ".aibox-customer-backup-target.json").stat().st_mode & 0o777) == "0o600"

    with pytest.raises(operator.OperatorContractError):
        operator.init_target(target, [ROOT])


def test_target_rejects_relative_symlink_forbidden_and_nonempty_paths(tmp_path: Path) -> None:
    with pytest.raises(operator.OperatorContractError):
        operator.init_target(Path("relative"), [])
    with pytest.raises(operator.OperatorContractError):
        operator.init_target(ROOT / "backup-inside-repo", [ROOT])

    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(operator.OperatorContractError):
        operator.init_target(link, [])

    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    (nonempty / "customer-file").write_text("preserve", encoding="utf-8")
    with pytest.raises(operator.OperatorContractError):
        operator.init_target(nonempty, [])
    assert (nonempty / "customer-file").read_text(encoding="utf-8") == "preserve"


def build_artifacts(
    tmp_path: Path,
    deployment_mode: str = "CUSTOMER_OWNED_CLOUD_PRIVATE",
) -> tuple[Path, Path, Path, Namespace]:
    dump = tmp_path / "product.pgdump"
    release = tmp_path / "release-metadata.json"
    manifest = tmp_path / "aibox-backup-manifest-v1.json"
    dump.write_bytes(b"real-postgres-custom-dump-placeholder")
    release.write_bytes(b'{"closed":"release"}')
    args = Namespace(
        output=str(manifest),
        backup_run_id=str(uuid4()),
        tenant_id=str(uuid4()),
        deployment_id=str(uuid4()),
        deployment_mode=deployment_mode,
        created_at="2028-03-01T00:00:00Z",
        source_commit_sha=SHA,
        source_release="1.2.3",
        schema_revision="0019_compliance_profile_provider_evidence",
        product_dump=str(dump),
        release_metadata=str(release),
        keycloak_image="quay.io/keycloak/keycloak:26.7.2",
        required_key_version=["v2", "v1"],
    )
    operator.write_manifest(args)
    return dump, release, manifest, args


def test_manifest_separates_recovery_keys_and_excludes_runtime_backup(tmp_path: Path) -> None:
    _, _, manifest, _ = build_artifacts(tmp_path)
    value = operator.load_json(manifest, operator.MANIFEST_KEYS)

    assert value["secret_recovery"] == {
        "ciphertext_in_product_db": True,
        "master_key_material_in_backup": False,
        "recovery_mode": "EXTERNAL_MASTER_KEY_REBIND",
        "required_key_versions": ["v1", "v2"],
    }
    assert value["runtime"] == {
        "dify_backup_included": False,
        "runtime_rebuild_required": True,
    }
    assert value["keycloak"]["backup_mode"] == "COLD_VOLUME_SNAPSHOT"
    rendered = manifest.read_text(encoding="utf-8").lower()
    for forbidden in ("master_key\"", "restic_password", ".env.preprod"):
        assert forbidden not in rendered


def test_manifest_loader_rejects_unknown_duplicate_noncanonical_and_tampered_json(
    tmp_path: Path,
) -> None:
    _, _, manifest, _ = build_artifacts(tmp_path)
    value = json.loads(manifest.read_bytes())
    value["unknown"] = True
    manifest.write_bytes(operator.canonical_json_bytes(value))
    with pytest.raises(operator.OperatorContractError):
        operator.load_json(manifest, operator.MANIFEST_KEYS)

    manifest.write_text('{"format":"a","format":"b"}', encoding="utf-8")
    with pytest.raises(operator.OperatorContractError):
        operator.load_json(manifest, operator.MANIFEST_KEYS)


@pytest.mark.parametrize(
    "deployment_mode", ["CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"]
)
def test_pass_result_requires_matching_receipt_manifest_and_fixed_new_output(
    tmp_path: Path,
    deployment_mode: str,
) -> None:
    target = tmp_path / "customer-target"
    marker = operator.init_target(target, [])
    _, _, manifest, manifest_args = build_artifacts(tmp_path, deployment_mode)
    _, manifest_sha = operator.sha256_file(manifest)
    receipt = {
        "format": operator.RECEIPT_FORMAT,
        "version": 1,
        "backup_run_id": manifest_args.backup_run_id,
        "target_id": marker["target_id"],
        "restic_version": "restic 0.18.1 compiled with go1.24.6 on linux/arm64",
        "restic_snapshot_id": "c" * 64,
        "backup_manifest_sha256": manifest_sha,
        "source_commit_sha": SHA,
        "source_release": "1.2.3",
        "finished_at": "2028-03-01T00:01:00Z",
        "restic_integrity_status": "PASS",
    }
    operator.write_private_json(
        target / "receipts" / f"{manifest_args.backup_run_id}.json",
        receipt,
    )
    result_root = tmp_path / "results"
    result_root.mkdir(mode=0o700)
    restore_test_id = str(uuid4())
    probe_root = tmp_path / "probes"
    write_probe_receipts(probe_root, restore_test_id)
    args = Namespace(
        target=str(target),
        manifest=str(manifest),
        backup_run_id=manifest_args.backup_run_id,
        policy_version="TW_MOEA_IDA_2026_V1",
        forbidden_root=[],
        restore_test_id=restore_test_id,
        started_at="2028-03-01T00:02:00Z",
        result_root=str(result_root),
        probe_root=str(probe_root),
    )
    value = operator.write_pass_result(args)
    assert value["status"] == "PASS"
    assert value["runtime_backup_used"] is False
    assert value["deployment_mode"] == deployment_mode
    output = result_root / restore_test_id / "result.json"
    assert output.read_bytes() == operator.canonical_json_bytes(value)
    assert os.stat(output).st_mode & 0o077 == 0

    with pytest.raises(FileExistsError):
        operator.write_pass_result(args)

    receipt["backup_manifest_sha256"] = "d" * 64
    (target / "receipts" / f"{manifest_args.backup_run_id}.json").unlink()
    operator.write_private_json(
        target / "receipts" / f"{manifest_args.backup_run_id}.json",
        receipt,
    )
    args.restore_test_id = str(uuid4())
    with pytest.raises(operator.OperatorContractError):
        operator.write_pass_result(args)


def test_restore_result_requires_exact_probe_receipt_set_and_matching_id(tmp_path: Path) -> None:
    restore_test_id = str(uuid4())
    probe_root = tmp_path / "probes"

    with pytest.raises(operator.OperatorContractError):
        operator.validate_probe_receipts(probe_root, restore_test_id)

    write_probe_receipts(probe_root, restore_test_id)
    missing = probe_root / "secret-rebind.json"
    missing.unlink()
    with pytest.raises(operator.OperatorContractError):
        operator.validate_probe_receipts(probe_root, restore_test_id)

    operator.write_private_json(
        missing,
        {
            "completed_at": "2028-03-01T00:04:00Z",
            "probe_type": "SECRET_REBIND",
            "restore_test_id": str(uuid4()),
            "status": "PASS",
        },
    )
    with pytest.raises(operator.OperatorContractError):
        operator.validate_probe_receipts(probe_root, restore_test_id)


def test_old_direct_pass_result_command_is_not_public() -> None:
    with pytest.raises(SystemExit):
        operator.parser().parse_args(["write-pass-result"])


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value["runtime"].update(dify_backup_included=True),
        lambda value: value["secret_recovery"].update(master_key_material_in_backup=True),
        lambda value: value["product_postgres"].update(pgqueuer_included=False),
        lambda value: value["keycloak"].update(backup_mode="REALM_BASELINE_ONLY"),
    ],
)
def test_validate_backup_rejects_nested_boundary_mutation(
    tmp_path: Path,
    mutate,
) -> None:
    target = tmp_path / "customer-target"
    marker = operator.init_target(target, [])
    _, _, manifest, manifest_args = build_artifacts(tmp_path)
    value = json.loads(manifest.read_bytes())
    mutate(value)
    manifest.unlink()
    operator.write_private_json(manifest, value)
    _, manifest_sha = operator.sha256_file(manifest)
    receipt = {
        "format": operator.RECEIPT_FORMAT,
        "version": 1,
        "backup_run_id": manifest_args.backup_run_id,
        "target_id": marker["target_id"],
        "restic_version": "restic 0.18.1 compiled with go1.25.1 on linux/arm64",
        "restic_snapshot_id": "c" * 64,
        "backup_manifest_sha256": manifest_sha,
        "source_commit_sha": SHA,
        "source_release": "1.2.3",
        "finished_at": "2028-03-01T00:01:00Z",
        "restic_integrity_status": "PASS",
    }
    operator.write_private_json(
        target / "receipts" / f"{manifest_args.backup_run_id}.json",
        receipt,
    )
    args = Namespace(
        target=str(target),
        manifest=str(manifest),
        backup_run_id=manifest_args.backup_run_id,
        policy_version="TW_MOEA_IDA_2026_V1",
        forbidden_root=[],
    )
    with pytest.raises(operator.OperatorContractError):
        operator.validate_backup(args)


def test_validate_backup_rejects_restored_dump_digest_mismatch(tmp_path: Path) -> None:
    target = tmp_path / "customer-target"
    marker = operator.init_target(target, [])
    dump, _, manifest, manifest_args = build_artifacts(tmp_path)
    _, manifest_sha = operator.sha256_file(manifest)
    operator.write_private_json(
        target / "receipts" / f"{manifest_args.backup_run_id}.json",
        {
            "format": operator.RECEIPT_FORMAT,
            "version": 1,
            "backup_run_id": manifest_args.backup_run_id,
            "target_id": marker["target_id"],
            "restic_version": "restic 0.18.1 compiled with go1.25.1 on linux/arm64",
            "restic_snapshot_id": "c" * 64,
            "backup_manifest_sha256": manifest_sha,
            "source_commit_sha": SHA,
            "source_release": "1.2.3",
            "finished_at": "2028-03-01T00:01:00Z",
            "restic_integrity_status": "PASS",
        },
    )
    dump.write_bytes(b"tampered-after-manifest")
    with pytest.raises(operator.OperatorContractError):
        operator.validate_backup(
            Namespace(
                target=str(target),
                manifest=str(manifest),
                backup_run_id=manifest_args.backup_run_id,
                policy_version="TW_MOEA_IDA_2026_V1",
                forbidden_root=[],
            )
        )


def _write_synthetic_receipt(
    target: Path,
    marker: dict[str, object],
    manifest: Path,
    manifest_args: Namespace,
) -> None:
    _, manifest_sha = operator.sha256_file(manifest)
    operator.write_private_json(
        target / "receipts" / f"{manifest_args.backup_run_id}.json",
        {
            "format": operator.RECEIPT_FORMAT,
            "version": 1,
            "backup_run_id": manifest_args.backup_run_id,
            "target_id": marker["target_id"],
            "restic_version": "restic 0.18.1 synthetic-fixture",
            "restic_snapshot_id": "c" * 64,
            "backup_manifest_sha256": manifest_sha,
            "source_commit_sha": manifest_args.source_commit_sha,
            "source_release": manifest_args.source_release,
            "finished_at": "2028-03-01T00:01:00Z",
            "restic_integrity_status": "PASS",
        },
    )


def _separated_recovery_fixture(tmp_path: Path) -> tuple[Path, Path, Namespace]:
    tmp_path.mkdir(mode=0o700, parents=True, exist_ok=True)
    source_root = tmp_path / "source-artifacts"
    source_root.mkdir(mode=0o700)
    dump, release, manifest, manifest_args = build_artifacts(source_root)
    target = tmp_path / "customer-target"
    marker = operator.init_target(target, [])
    metadata_root = tmp_path / "isolated-restore" / "backup-set" / "metadata"
    metadata_root.mkdir(mode=0o700, parents=True)
    for filename, source in (
        ("aibox-backup-manifest-v1.json", manifest),
        ("product.pgdump", dump),
        ("release-metadata.json", release),
    ):
        operator.write_private_bytes(metadata_root / filename, source.read_bytes())
    _write_synthetic_receipt(target, marker, metadata_root / "aibox-backup-manifest-v1.json", manifest_args)
    args = Namespace(
        target=str(target),
        manifest=str(metadata_root / "aibox-backup-manifest-v1.json"),
        backup_run_id=manifest_args.backup_run_id,
        policy_version="TW_MOEA_IDA_2026_V1",
        forbidden_root=[],
        expected_tenant_id=manifest_args.tenant_id,
        expected_deployment_id=manifest_args.deployment_id,
        expected_deployment_mode=manifest_args.deployment_mode,
    )
    return target, metadata_root, args


def _snapshot_files(root: Path) -> dict[str, tuple[int, bytes]]:
    return {
        str(path.relative_to(root)): (path.stat().st_mode & 0o777, path.read_bytes())
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_synthetic_recovery_input_uses_separated_metadata_root_and_operator_validation(
    tmp_path: Path,
) -> None:
    target, metadata_root, args = _separated_recovery_fixture(tmp_path)
    assert not (target / "aibox-backup-manifest-v1.json").exists()
    assert not (target / "product.pgdump").exists()
    assert not (target / "release-metadata.json").exists()
    before_target = _snapshot_files(target)
    before_metadata = _snapshot_files(metadata_root)

    result = operator.validate_backup(args)

    assert result["tenant_id"]
    assert result["deployment_id"]
    assert result["deployment_mode"] == "CUSTOMER_OWNED_CLOUD_PRIVATE"
    assert _snapshot_files(target) == before_target
    assert _snapshot_files(metadata_root) == before_metadata


def test_synthetic_recovery_input_rejects_target_root_metadata_lookup(tmp_path: Path) -> None:
    target, _, args = _separated_recovery_fixture(tmp_path)
    wrong_args = Namespace(**vars(args))
    wrong_args.manifest = str(target / "aibox-backup-manifest-v1.json")
    with pytest.raises(operator.OperatorContractError):
        operator.validate_backup(wrong_args)


def test_synthetic_recovery_input_receipt_only_never_validates_or_writes_result(
    tmp_path: Path,
) -> None:
    target, metadata_root, args = _separated_recovery_fixture(tmp_path)
    for path in metadata_root.iterdir():
        path.unlink()
    before_target = _snapshot_files(target)
    with pytest.raises(operator.OperatorContractError):
        operator.validate_backup(args)
    assert _snapshot_files(target) == before_target
    assert not list(tmp_path.rglob("result.json"))


@pytest.mark.parametrize(
    "filename",
    ["aibox-backup-manifest-v1.json", "product.pgdump", "release-metadata.json"],
)
def test_synthetic_recovery_input_rejects_each_missing_component(
    tmp_path: Path,
    filename: str,
) -> None:
    _, metadata_root, args = _separated_recovery_fixture(tmp_path)
    (metadata_root / filename).unlink()
    with pytest.raises((operator.OperatorContractError, FileNotFoundError)):
        operator.validate_backup(args)


@pytest.mark.parametrize(
    "filename",
    ["aibox-backup-manifest-v1.json", "product.pgdump", "release-metadata.json"],
)
def test_synthetic_recovery_input_rejects_each_tampered_component(
    tmp_path: Path,
    filename: str,
) -> None:
    _, metadata_root, args = _separated_recovery_fixture(tmp_path)
    component = metadata_root / filename
    original = component.read_bytes()
    component.unlink()
    operator.write_private_bytes(component, original + b"tampered")
    with pytest.raises(operator.OperatorContractError):
        operator.validate_backup(args)


def test_synthetic_recovery_input_rejects_receipt_manifest_hash_mismatch(tmp_path: Path) -> None:
    target, _, args = _separated_recovery_fixture(tmp_path)
    receipt = target / "receipts" / f"{args.backup_run_id}.json"
    value = json.loads(receipt.read_bytes())
    value["backup_manifest_sha256"] = "d" * 64
    receipt.unlink()
    operator.write_private_json(receipt, value)
    with pytest.raises(operator.OperatorContractError):
        operator.validate_backup(args)


def _matches_expected_target(
    identity: dict[str, object],
    expected_pair: tuple[str, str],
) -> bool:
    return (
        identity.get("tenant_id") == expected_pair[0]
        and identity.get("deployment_id") == expected_pair[1]
    )


def test_synthetic_recovery_input_returns_exact_fixture_identity(tmp_path: Path) -> None:
    _, _, args = _separated_recovery_fixture(tmp_path)
    result = operator.validate_backup(args)
    expected_pair = (args.expected_tenant_id, args.expected_deployment_id)
    assert result["tenant_id"] == expected_pair[0]
    assert result["deployment_id"] == expected_pair[1]
    assert result["deployment_mode"] == args.expected_deployment_mode
    assert _matches_expected_target(result, expected_pair)


@pytest.mark.parametrize("changed_field", ["tenant_id", "deployment_id"])
def test_synthetic_recovery_input_outer_target_comparison_rejects_mismatch(
    tmp_path: Path,
    changed_field: str,
) -> None:
    target, metadata_root, args = _separated_recovery_fixture(tmp_path)
    result = operator.validate_backup(args)
    expected_pair = (args.expected_tenant_id, args.expected_deployment_id)
    changed_pair = list(expected_pair)
    changed_pair[0 if changed_field == "tenant_id" else 1] = str(uuid4())
    before_target = _snapshot_files(target)
    before_metadata = _snapshot_files(metadata_root)

    assert not _matches_expected_target(result, tuple(changed_pair))
    assert _snapshot_files(target) == before_target
    assert _snapshot_files(metadata_root) == before_metadata


def test_synthetic_recovery_input_self_consistent_fixture_does_not_match_other_target(
    tmp_path: Path,
) -> None:
    target_a, metadata_a, args_a = _separated_recovery_fixture(tmp_path / "fixture-a")
    target_b, metadata_b, args_b = _separated_recovery_fixture(tmp_path / "fixture-b")
    result_a = operator.validate_backup(args_a)
    result_b = operator.validate_backup(args_b)
    expected_a = (args_a.expected_tenant_id, args_a.expected_deployment_id)
    expected_b = (args_b.expected_tenant_id, args_b.expected_deployment_id)
    before_target_a = _snapshot_files(target_a)
    before_metadata_a = _snapshot_files(metadata_a)
    before_target_b = _snapshot_files(target_b)
    before_metadata_b = _snapshot_files(metadata_b)

    assert _matches_expected_target(result_a, expected_a)
    assert _matches_expected_target(result_b, expected_b)
    assert expected_a != expected_b
    assert not _matches_expected_target(result_b, expected_a)
    assert _snapshot_files(target_a) == before_target_a
    assert _snapshot_files(metadata_a) == before_metadata_a
    assert _snapshot_files(target_b) == before_target_b
    assert _snapshot_files(metadata_b) == before_metadata_b


def test_backup_restore_metadata_locations_are_explicit_in_script_and_compose() -> None:
    script = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(encoding="utf-8")
    backup_body = script.split("backup() {", 1)[1].split("restore_test() {", 1)[0]
    restore_body = script.split("restore_test() {", 1)[1].split("cleanup_restore_test() {", 1)[0]
    compose = (ROOT / "deploy" / "cloud-private" / "compose.preprod.yaml").read_text(
        encoding="utf-8"
    )
    restic_service = compose.split("  restic:\n", 1)[1].split("  restic-restore:\n", 1)[0]

    assert 'dump="${stage}/product.pgdump"' in backup_body
    assert 'manifest="${stage}/aibox-backup-manifest-v1.json"' in backup_body
    assert 'release_metadata="${stage}/release-metadata.json"' in backup_body
    assert 'restic_run "${target}" "${stage}" backup --json' in backup_body
    assert "/backup-set" in backup_body
    assert 'write-receipt' in backup_body
    finish_body = script.split("backup_finish() {", 1)[1].split("\nbackup() {", 1)[0]
    assert 'rm -rf -- "${BACKUP_STAGE}"' in finish_body
    assert 'manifest="${restore_root}/backup-set/metadata/aibox-backup-manifest-v1.json"' in restore_body
    assert (
        'restic_restore_run "${target}" "${restore_root}" --no-lock restore "${snapshot_id}"'
        in restore_body
    )
    assert '${AI_BOX_BACKUP_STAGING_ROOT:-/var/empty/aibox-backup-staging}:/backup-set/metadata:ro' in restic_service
    assert '${AI_BOX_BACKUP_TARGET_ROOT:-/var/empty/aibox-backup-target}/restic:/repository' in restic_service


def test_backup_failure_cleanup_keeps_restart_state_alive_for_exit_trap() -> None:
    script = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(encoding="utf-8")
    backup_body = script.split("backup() {", 1)[1].split("restore_test() {", 1)[0]

    assert "BACKUP_RESTART_REQUIRED=0" in script
    assert 'BACKUP_STAGE=""' in script
    finish_body = script.split("backup_finish() {", 1)[1].split("\nbackup() {", 1)[0]
    assert "trap 'backup_finish \"$?\"' EXIT" in backup_body
    assert '"${TMPDIR:-/tmp}"/aibox-backup-stage.*) rm -rf -- "${BACKUP_STAGE}"' in finish_body
    assert 'BACKUP_STAGE="${stage}"' in backup_body
    assert 'if [[ "${BACKUP_RESTART_REQUIRED}" == 1 ]]; then' in finish_body
    assert "BACKUP_RESTART_REQUIRED=1" in backup_body
    assert "BACKUP_RESTART_REQUIRED=0" in backup_body
    assert "local restart_required=0" not in backup_body


def test_backup_writer_and_restore_reader_have_distinct_repository_mount_contracts() -> None:
    script = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(encoding="utf-8")
    restore_reader = script.split("restic_restore_run() {", 1)[1].split(
        "verify_restore_resource_labels() {", 1
    )[0]
    compose = (ROOT / "deploy" / "cloud-private" / "compose.preprod.yaml").read_text(
        encoding="utf-8"
    )
    writer_service = compose.split("  restic:\n", 1)[1].split("  restic-restore:\n", 1)[0]
    reader_service = compose.split("  restic-restore:\n", 1)[1].split("\nnetworks:\n", 1)[0]
    repository_source = "${AI_BOX_BACKUP_TARGET_ROOT:-/var/empty/aibox-backup-target}/restic"

    assert f'-v "${{target}}/restic:/repository:ro"' in restore_reader
    assert "--network none" in restore_reader
    assert '-v "${RESTIC_PASSWORD_FILE}:/run/secrets/restic_password:ro"' in restore_reader
    assert f"{repository_source}:/repository" in writer_service
    assert f"{repository_source}:/repository:ro" not in writer_service
    assert f"{repository_source}:/repository:ro" in reader_service
    assert f"{repository_source}:/repository" not in reader_service.replace(
        f"{repository_source}:/repository:ro", ""
    )


def test_authoritative_restore_readers_use_no_lock_and_single_integrity_stage() -> None:
    script = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(encoding="utf-8")
    backup_body = script.split("backup() {", 1)[1].split("restore_test() {", 1)[0]
    restore_body = script.split("restore_test() {", 1)[1].split("cleanup_restore_test() {", 1)[0]

    assert script.count("check --read-data") == 1
    assert 'restic_run "${target}" "${stage}" check --read-data' not in backup_body
    assert (
        'restic_restore_run "${target}" "${stage}" --no-lock check --read-data'
        in backup_body
    )
    assert 'restic_restore_run "${target}" "${restore_root}" check --read-data' not in restore_body
    assert (
        'restic_restore_run "${target}" "${restore_root}" --no-lock restore "${snapshot_id}"'
        in restore_body
    )


def test_backup_public_entry_uses_controlled_source_dispatch_and_rejects_forged_lock_marker() -> None:
    script = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(encoding="utf-8")
    wrapper = script.split("run_under_authoritative_backup_lock() {", 1)[1].split(
        "run_locked_backup() {", 1
    )[0]

    assert 'unset AI_BOX_OPERATOR_LOCK_HELD' in wrapper
    assert (
        "bash -c 'source \"$1\"; shift; run_locked_backup \"$@\"' bash \"$0\" \"$@\""
        in wrapper
    )
    assert '[[ "${AI_BOX_OPERATOR_LOCK_HELD:-0}" == "1" ]] || fail "BACKUP_LOCK_NOT_HELD"' in script
    assert 'if [[ "${AI_BOX_OPERATOR_LOCK_HELD:-0}" != "1" ]]; then' not in script
    assert 'if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then' in script
    assert 'run_under_authoritative_backup_lock "$@"' in script


@pytest.mark.parametrize(
    "command_args",
    [
        ("init-target", "target"),
        ("prepare-sentinel", "tenant", "sentinel.json"),
        ("backup", "target"),
        ("restore-test", "target", "backup-run"),
        ("cleanup-restore-test", "11111111-1111-4111-8111-111111111111"),
    ],
)
def test_backup_public_commands_cannot_bypass_lock_with_inherited_marker(
    tmp_path: Path,
    command_args: tuple[str, ...],
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    capture = tmp_path / "python-argv.txt"
    fake_python = fake_bin / "python3"
    fake_python.write_text(
        "#!/bin/sh\n"
        "printf '%s\\n' \"$@\" > \"$AI_BOX_CAPTURE\"\n"
        "exit 42\n",
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    for command in ("docker", "openssl", "jq"):
        stub = fake_bin / command
        stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)

    argv = list(command_args)
    argv[1:] = [str(tmp_path / value) if value in {"target", "sentinel.json"} else value for value in argv[1:]]
    environment = os.environ.copy()
    environment.update(
        {
            "PATH": f"{fake_bin}:/usr/bin:/bin",
            "AI_BOX_OPERATOR_LOCK_HELD": "1",
            "AI_BOX_BACKUP_LOCK_FILE": str(tmp_path / "operator.lock"),
            "AI_BOX_CAPTURE": str(capture),
        }
    )

    completed = subprocess.run(
        ["/bin/bash", str(ROOT / "scripts" / "cloud-private-backup.sh"), *argv],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )

    assert completed.returncode == 42, completed.stderr
    helper_argv = capture.read_text(encoding="utf-8").splitlines()
    assert helper_argv[0] == str(ROOT / "scripts" / "backup_restore_lock.py")
    assert helper_argv[1:3] == ["--lock-file", str(tmp_path / "operator.lock")]
    assert helper_argv[3:5] == ["--", "bash"]
    assert helper_argv[5] == "-c"
    assert helper_argv[6] == 'source "$1"; shift; run_locked_backup "$@"'
    assert helper_argv[8] == str(ROOT / "scripts" / "cloud-private-backup.sh")
    assert helper_argv[9:] == argv


def test_restore_reader_mount_contract_matches_runbook_authority() -> None:
    runbook = (ROOT / "docs" / "VPS_DEPLOYMENT_RUNBOOK.md").read_text(encoding="utf-8")
    script = (ROOT / "scripts" / "cloud-private-backup.sh").read_text(encoding="utf-8")
    compose = (ROOT / "deploy" / "cloud-private" / "compose.preprod.yaml").read_text(
        encoding="utf-8"
    )
    assert "/repository:ro" in runbook
    assert '-v "${target}/restic:/repository:ro"' in script
    assert "${AI_BOX_BACKUP_TARGET_ROOT:-/var/empty/aibox-backup-target}/restic:/repository:ro" in compose


def test_restic_metadata_reader_local_container_policy_is_bounded_and_read_only(
    tmp_path: Path,
) -> None:
    task_root = tmp_path / "task"
    repository = task_root / "repository"
    password = task_root / "credential" / "password"
    repository.mkdir(mode=0o700, parents=True)
    password.parent.mkdir(mode=0o700)
    password.write_bytes(b"synthetic-only-password")
    argv = _local_restic_container_argv(
        endpoint="unix:///tmp/aibox-local-docker.sock",
        task_root=task_root,
        run_id="11111111-1111-4111-8111-111111111111",
        name="aibox-c2c-60m1-11111111-1111-4111-8111-111111111111-reader-1",
        repository=repository,
        password_file=password,
        command=_local_restic_reader_command(
            "dump", "c" * 64, "/backup-set/metadata/release-metadata.json"
        ),
        read_only=True,
    )

    assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
    assert argv.count("--user") == 1
    assert argv[argv.index("--user") + 1] == f"{os.geteuid()}:{os.getegid()}"
    assert "--read-only" in argv
    assert argv.count("--tmpfs") == 1
    assert argv[argv.index("--tmpfs") + 1] == _LOCAL_RESTIC_TMPFS_SPEC
    assert "--pull" in argv and argv[argv.index("--pull") + 1] == "never"
    assert argv.count("--cap-drop") == 1 and "ALL" in argv
    assert "--security-opt" in argv and "no-new-privileges" in argv
    assert "--log-driver" in argv and "none" in argv
    assert "--cpus" in argv and argv[argv.index("--cpus") + 1] == "1"
    assert "--memory" in argv and argv[argv.index("--memory") + 1] == "512m"
    assert "--pids-limit" in argv and argv[argv.index("--pids-limit") + 1] == "128"
    assert "--rm" not in argv
    assert "--privileged" not in argv
    assert not any(value in argv for value in ("-p", "--publish", "--network=host"))
    assert "com.ctbzai.aibox.local-restic-owner=aibox" in argv
    assert "com.ctbzai.aibox.local-restic-task=c2c_60m1" in argv
    assert "com.ctbzai.aibox.local-restic-run=11111111-1111-4111-8111-111111111111" in argv
    command_tail = argv[argv.index(RESTIC_IMAGE) + 1 :]
    assert "--repo" in command_tail and "--password-file" in command_tail
    assert "--no-cache" in command_tail and "--no-lock" in command_tail
    assert RESTIC_IMAGE in argv


def test_restic_metadata_reader_local_rejects_latest_and_unapproved_paths(
    tmp_path: Path,
) -> None:
    task_root = tmp_path / "task"
    repository = task_root / "repository"
    password = task_root / "credential" / "password"
    repository.mkdir(mode=0o700, parents=True)
    password.parent.mkdir(mode=0o700)
    password.write_bytes(b"synthetic-only-password")

    with pytest.raises(ValueError, match="snapshot"):
        _local_restic_reader_command("ls", "latest", "/backup-set/metadata")
    with pytest.raises(ValueError, match="metadata"):
        _local_restic_reader_command("dump", "c" * 64, "/backup-set/product.pgdump")
    assert _local_restic_reader_command("snapshots", "c" * 64, "")[-3:] == (
        "snapshots",
        "--json",
        "c" * 64,
    )
    with pytest.raises(ValueError, match="reader command"):
        _local_restic_reader_command("snapshots", "c" * 64, "/backup-set")
    with pytest.raises(ValueError, match="reader command"):
        _local_restic_reader_command("backup", "c" * 64, "/backup-set")

    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(ValueError, match="task root"):
        _local_restic_container_argv(
            endpoint="unix:///tmp/aibox-local-docker.sock",
            task_root=task_root,
            run_id="11111111-1111-4111-8111-111111111111",
            name="aibox-c2c-60m1-11111111-1111-4111-8111-111111111111-reader-outside",
            repository=outside,
            password_file=password,
            command=("cat", "snapshot", "c" * 64),
            read_only=True,
        )


def test_restic_metadata_reader_local_rejects_truncated_output_and_unsafe_cleanup() -> None:
    with pytest.raises(ValueError, match="stdout"):
        _bounded_local_restic_output("12345", "", stdout_limit=4, stderr_limit=4)
    with pytest.raises(ValueError, match="stderr"):
        _bounded_local_restic_output("", "12345", stdout_limit=4, stderr_limit=4)

    labels = {
        "com.ctbzai.aibox.local-restic-owner": "aibox",
        "com.ctbzai.aibox.local-restic-task": "c2c_60m1",
        "com.ctbzai.aibox.local-restic-run": "11111111-1111-4111-8111-111111111111",
    }
    inspect = {
        "Id": "container-id-1",
        "Name": "/aibox-c2c-60m1-11111111-1111-4111-8111-111111111111-reader-1",
        "Config": {"Image": RESTIC_IMAGE, "Labels": labels, "User": "1001:1001"},
        "HostConfig": {
            "ReadonlyRootfs": True,
            "Tmpfs": {"/tmp": "rw,noexec,nosuid,nodev"},
        },
        "Mounts": [
            {"Source": "/task/repository", "Destination": "/repository", "RW": False},
            {"Source": "/task/credential/password", "Destination": "/credential/password", "RW": False},
        ],
    }
    ledger = {
        "container_id": "container-id-1",
        "daemon_id": "daemon-id-1",
        "repository": "/task/repository",
        "task": "c2c_60m1",
        "run_id": "11111111-1111-4111-8111-111111111111",
        "name": "aibox-c2c-60m1-11111111-1111-4111-8111-111111111111-reader-1",
        "image": RESTIC_IMAGE,
        "user": "1001:1001",
        "readonly_rootfs": True,
        "tmpfs": {"/tmp": "rw,noexec,nosuid,nodev"},
        "mounts": [
            {"Source": "/task/repository", "Destination": "/repository", "RW": False},
            {"Source": "/task/credential/password", "Destination": "/credential/password", "RW": False},
        ],
    }
    assert _validate_local_restic_cleanup_entry(inspect, ledger, "daemon-id-1") is None

    wrong_id = dict(inspect, Id="container-id-2")
    with pytest.raises(ValueError, match="ownership"):
        _validate_local_restic_cleanup_entry(wrong_id, ledger, "daemon-id-1")

    for unexpected_user in ("", "65534:65534"):
        wrong_user = dict(inspect, Config={**inspect["Config"], "User": unexpected_user})
        with pytest.raises(ValueError, match="user mismatch"):
            _validate_local_restic_cleanup_entry(wrong_user, ledger, "daemon-id-1")

    wrong_mount = dict(inspect, Mounts=[{"Source": "/other", "Destination": "/repository", "RW": False}])
    with pytest.raises(ValueError, match="mount"):
        _validate_local_restic_cleanup_entry(wrong_mount, ledger, "daemon-id-1")

    wrong_rootfs = dict(
        inspect,
        HostConfig={"ReadonlyRootfs": False, "Tmpfs": {"/tmp": "rw,noexec,nosuid,nodev"}},
    )
    with pytest.raises(ValueError, match="read-only"):
        _validate_local_restic_cleanup_entry(wrong_rootfs, ledger, "daemon-id-1")

    wrong_tmpfs = dict(
        inspect,
        HostConfig={"ReadonlyRootfs": True, "Tmpfs": {"/tmp": "rw"}},
    )
    with pytest.raises(ValueError, match="tmpfs"):
        _validate_local_restic_cleanup_entry(wrong_tmpfs, ledger, "daemon-id-1")


def test_local_restic_cat_snapshot_document_accepts_expected_shape() -> None:
    snapshot_id = "a" * 64
    document = {
        "time": "2028-03-01T00:00:00Z",
        "tree": "b" * 64,
        "paths": ["/backup-set"],
    }
    selected = _parse_local_restic_cat_snapshot_document(
        json.dumps(document, indent=2).encode(), snapshot_id
    )
    assert selected == document


@pytest.mark.parametrize(
    ("output", "expected_snapshot_id", "error"),
    (
        (b"{\n", "a" * 64, "JSON is invalid"),
        (b"[]\n", "a" * 64, "not a JSON object"),
        (
            json.dumps(
                {
                    "time": "2028-03-01T00:00:00Z",
                    "tree": "b" * 64,
                    "paths": ["/backup-set"],
                }
            ).encode()
            + b"\n{}",
            "a" * 64,
            "JSON is invalid",
        ),
        (
            json.dumps(
                {
                    "time": "2028-03-01T00:00:00Z",
                    "tree": "not-a-tree",
                    "paths": ["/backup-set"],
                }
            ).encode(),
            "a" * 64,
            "tree is invalid",
        ),
        (
            json.dumps(
                {
                    "time": "2028-03-01T00:00:00Z",
                    "tree": "b" * 64,
                    "paths": ["/unrelated"],
                }
            ).encode(),
            "a" * 64,
            "paths are invalid",
        ),
        (
            json.dumps(
                {
                    "time": "2028-03-01T00:00:00Z",
                    "tree": "b" * 64,
                    "paths": ["/backup-set"],
                    "id": "c" * 64,
                }
            ).encode(),
            "a" * 64,
            "id is not expected",
        ),
        (
            json.dumps(
                {
                    "time": "2028-03-01T00:00:00Z",
                    "tree": "b" * 64,
                    "paths": ["/backup-set"],
                    "message_type": "other",
                }
            ).encode(),
            "a" * 64,
            "message type is invalid",
        ),
    ),
)
def test_local_restic_cat_snapshot_document_rejects_unsafe_shape(
    output: bytes,
    expected_snapshot_id: str,
    error: str,
) -> None:
    with pytest.raises(RuntimeError, match=error):
        _parse_local_restic_cat_snapshot_document(output, expected_snapshot_id)


def test_local_restic_snapshot_identity_accepts_exact_one_expected_item() -> None:
    snapshot_id = "a" * 64
    selected = _parse_local_restic_snapshot_identity(
        json.dumps([{"id": snapshot_id, "short_id": snapshot_id[:8]}]).encode(),
        snapshot_id,
    )
    assert selected["id"] == snapshot_id


@pytest.mark.parametrize(
    ("output", "expected_snapshot_id", "error"),
    (
        (b"[]", "a" * 64, "cardinality"),
        (json.dumps([{"id": "a" * 64}, {"id": "a" * 64}]).encode(), "a" * 64, "cardinality"),
        (json.dumps([{}]).encode(), "a" * 64, "id is invalid"),
        (json.dumps([{"id": "b" * 64}]).encode(), "a" * 64, "id is not expected"),
        (b"{not-json}", "a" * 64, "JSON is invalid"),
    ),
)
def test_local_restic_snapshot_identity_rejects_unsafe_shape(
    output: bytes,
    expected_snapshot_id: str,
    error: str,
) -> None:
    with pytest.raises(RuntimeError, match=error):
        _parse_local_restic_snapshot_identity(output, expected_snapshot_id)


def test_local_restic_metadata_listing_accepts_real_restic_shape() -> None:
    snapshot_id = "a" * 64
    rows = [
        {"struct_type": "snapshot", "id": snapshot_id, "paths": ["/backup-set"]},
        {"struct_type": "node", "name": "metadata", "path": "/backup-set/metadata", "type": "dir"},
        {
            "struct_type": "node",
            "name": "aibox-backup-manifest-v1.json",
            "path": "/backup-set/metadata/aibox-backup-manifest-v1.json",
            "type": "file",
        },
        {
            "struct_type": "node",
            "name": "product.pgdump",
            "path": "/backup-set/metadata/product.pgdump",
            "type": "file",
        },
        {
            "struct_type": "node",
            "name": "release-metadata.json",
            "path": "/backup-set/metadata/release-metadata.json",
            "type": "file",
        },
    ]
    output = b"\n".join(json.dumps(row).encode() for row in rows) + b"\n"
    assert _parse_local_restic_metadata_listing(output, snapshot_id) == set(_EXPECTED_METADATA_PATHS)


@pytest.mark.parametrize("mutation", ("missing", "wrong_path", "wrong_type", "foreign", "duplicate"))
def test_local_restic_metadata_listing_rejects_unsafe_paths(mutation: str) -> None:
    snapshot_id = "a" * 64
    rows: list[dict[str, object]] = [
        {"struct_type": "snapshot", "id": snapshot_id, "paths": ["/backup-set"]},
        {"struct_type": "node", "name": "metadata", "path": "/backup-set/metadata", "type": "dir"},
        {
            "struct_type": "node",
            "name": "aibox-backup-manifest-v1.json",
            "path": "/backup-set/metadata/aibox-backup-manifest-v1.json",
            "type": "file",
        },
        {
            "struct_type": "node",
            "name": "product.pgdump",
            "path": "/backup-set/metadata/product.pgdump",
            "type": "file",
        },
        {
            "struct_type": "node",
            "name": "release-metadata.json",
            "path": "/backup-set/metadata/release-metadata.json",
            "type": "file",
        },
    ]
    if mutation == "missing":
        rows.pop()
    elif mutation == "wrong_path":
        rows[-1]["path"] = "/backup-set/metadata/other.json"
    elif mutation == "wrong_type":
        rows[-1]["type"] = "dir"
    elif mutation == "foreign":
        rows.append(
            {
                "struct_type": "node",
                "name": "foreign.txt",
                "path": "/backup-set/foreign.txt",
                "type": "file",
            }
        )
    else:
        rows.append(dict(rows[-1]))
    output = b"\n".join(json.dumps(row).encode() for row in rows)
    with pytest.raises(RuntimeError):
        _parse_local_restic_metadata_listing(output, snapshot_id)


@pytest.mark.parametrize(
    ("output", "expected_snapshot_id"),
    (
        (b"{not-json}", "a" * 64),
        (b"[]\n", "a" * 64),
        (
            json.dumps({"struct_type": "snapshot", "id": "b" * 64}).encode(),
            "a" * 64,
        ),
        (
            json.dumps({"struct_type": "node", "path": "/backup-set/metadata", "type": "dir"}).encode(),
            "a" * 64,
        ),
    ),
)
def test_local_restic_metadata_listing_rejects_malformed_or_wrong_snapshot(
    output: bytes,
    expected_snapshot_id: str,
) -> None:
    with pytest.raises(RuntimeError):
        _parse_local_restic_metadata_listing(output, expected_snapshot_id)


def test_restic_metadata_reader_local_reuses_backup_lock_helper(tmp_path: Path) -> None:
    lock = tmp_path / "operation" / "backup.lock"
    command = (sys.executable, "-c", "print('synthetic')")
    argv = _local_locked_command_argv(lock, command)

    assert argv[:2] == [sys.executable, str(ROOT / "scripts" / "backup_restore_lock.py")]
    assert argv[2:4] == ["--lock-file", str(lock)]
    assert argv[4] == "--"
    assert tuple(argv[5:]) == command


def test_restic_metadata_reader_local_round_trip_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RUN_RESTIC_METADATA_READER_LOCAL", raising=False)
    assert _local_restic_metadata_reader_opt_in() is False


def test_restic_metadata_reader_local_fake_transport_executes_same_orchestration(
    tmp_path: Path,
) -> None:
    transport = _FakeResticTransport()
    result = _local_restic_metadata_reader_opt_in_body(tmp_path, transport=transport)
    assert result["fixture"] == "SYNTHETIC_ONLY"
    assert result["cleanup"] == "PASS"
    assert result["cat_snapshot"] == "PASS"
    assert transport.zero_task_resources()
    restic_commands = [
        argv[argv.index(RESTIC_IMAGE) + 1 :]
        for argv in transport.calls
        if RESTIC_IMAGE in argv and argv[3] == "create"
    ]
    assert [command[-1] for command in restic_commands[:2]] == ["init", "/backup-set"]
    reader_operations = [tuple(command[6:]) for command in restic_commands[2:]]
    assert reader_operations[0][0:2] == ("snapshots", "--json")
    assert reader_operations[0][-1] == transport.snapshot_id
    assert reader_operations[1][0:2] == ("cat", "snapshot")
    assert reader_operations[2][0:3] == ("ls", "--json", transport.snapshot_id)
    assert reader_operations[3][0:2] == ("dump", transport.snapshot_id)
    assert reader_operations[3][-1] == "/backup-set/metadata/aibox-backup-manifest-v1.json"
    assert reader_operations[4][0:2] == ("dump", transport.snapshot_id)
    assert reader_operations[4][-1] == "/backup-set/metadata/release-metadata.json"
    assert all("--no-lock" in command and "--no-cache" in command for command in restic_commands)
    create_argvs = [argv for argv in transport.calls if len(argv) > 3 and argv[3] == "create"]
    assert create_argvs
    assert all(argv[argv.index("--user") + 1] == f"{os.geteuid()}:{os.getegid()}" for argv in create_argvs)
    assert all(
        argv.count("--tmpfs") == 1
        and argv[argv.index("--tmpfs") + 1] == _LOCAL_RESTIC_TMPFS_SPEC
        for argv in create_argvs
    )


def test_restic_metadata_reader_local_fake_transport_cleans_up_after_start_failure(
    tmp_path: Path,
) -> None:
    transport = _FakeResticTransport()
    transport.fail_start_phases.add("reader-cat")
    with pytest.raises(RuntimeError, match="exited non-zero"):
        _local_restic_metadata_reader_opt_in_body(tmp_path, transport=transport)
    assert transport.zero_task_resources()


def test_restic_metadata_reader_local_fake_transport_checks_image_and_platform() -> None:
    transport = _FakeResticTransport()
    transport.image_platform = "linux/arm64"
    with pytest.raises(_LocalResticBlocked, match="linux/amd64"):
        _local_docker_preflight(transport)


def test_restic_metadata_reader_local_fake_transport_guards_daemon_before_create(
    tmp_path: Path,
) -> None:
    transport = _FakeResticTransport()
    transport.info_response_ids = [transport.daemon_id, "drifted-daemon"]
    with pytest.raises(RuntimeError, match="before create"):
        _local_restic_metadata_reader_opt_in_body(tmp_path, transport=transport)
    assert not any(argv[3] == "create" for argv in transport.calls)


def test_restic_metadata_reader_local_fake_transport_retains_known_id_on_inspect_failure(
    tmp_path: Path,
) -> None:
    transport = _FakeResticTransport()
    transport.fail_inspect_once = True
    with pytest.raises(RuntimeError, match="known resource retained"):
        _local_restic_metadata_reader_opt_in_body(tmp_path, transport=transport)
    assert transport.resources
    ledger = json.loads(
        (tmp_path / "aibox-c2c-60m1-local-restic" / "operation" / "ledger.json").read_text()
    )
    assert ledger and ledger[-1]["state"] == "CREATED_UNVERIFIED"
    assert not any(argv[3] == "start" for argv in transport.calls)


def test_restic_metadata_reader_local_fake_transport_retains_known_id_on_pending_write_failure(
    tmp_path: Path,
) -> None:
    transport = _FakeResticTransport()
    transport.fail_pending_ledger_write = True
    with pytest.raises(RuntimeError, match="fake-container-1.*retained"):
        _local_restic_metadata_reader_opt_in_body(tmp_path, transport=transport)
    intent = next(
        (tmp_path / "aibox-c2c-60m1-local-restic" / "operation").glob("local-restic-intent-init.json")
    )
    planned = json.loads(intent.read_text())
    assert planned["state"] == "PLANNED"
    assert planned["container_id"] is None
    assert transport.resources
    assert not any(argv[3] == "start" for argv in transport.calls)


def test_restic_metadata_reader_local_fake_transport_retains_known_id_when_lock_dies_after_create(
    tmp_path: Path,
) -> None:
    transport = _FakeResticTransport()
    transport.sleep_after_pending = 0.2
    holder = (
        sys.executable,
        "-c",
        "import sys,time; print('LOCK_READY', flush=True); time.sleep(0.05)",
    )
    with pytest.raises(RuntimeError, match="holder exited"):
        _local_restic_metadata_reader_opt_in_body(
            tmp_path,
            transport=transport,
            lock_holder_command=holder,
        )
    ledger = json.loads(
        (tmp_path / "aibox-c2c-60m1-local-restic" / "operation" / "ledger.json").read_text()
    )
    assert ledger[-1]["state"] == "CREATED_UNVERIFIED"
    assert transport.resources
    assert not any(argv[3] == "start" for argv in transport.calls)


def test_restic_metadata_reader_local_fake_transport_rejects_cleanup_residue(
    tmp_path: Path,
) -> None:
    transport = _FakeResticTransport()
    transport.remove_leaves_resources = True
    with pytest.raises(RuntimeError, match="residue remains"):
        _local_restic_metadata_reader_opt_in_body(tmp_path, transport=transport)
    assert transport.resources


def test_restic_metadata_reader_local_fake_transport_rejects_cleanup_identity_mutation(
    tmp_path: Path,
) -> None:
    transport = _FakeResticTransport()
    transport.mutate_before_cleanup = True
    with pytest.raises(ValueError, match="labels mismatch"):
        _local_restic_metadata_reader_opt_in_body(tmp_path, transport=transport)
    assert transport.resources


def test_restic_metadata_reader_local_fake_transport_rejects_cleanup_tmpfs_mutation(
    tmp_path: Path,
) -> None:
    transport = _FakeResticTransport()
    transport.mutate_tmpfs_before_cleanup = True
    with pytest.raises(ValueError, match="tmpfs"):
        _local_restic_metadata_reader_opt_in_body(tmp_path, transport=transport)
    assert transport.resources


def test_restic_metadata_reader_local_fake_transport_rejects_metadata_output_mutation(
    tmp_path: Path,
) -> None:
    transport = _FakeResticTransport()
    transport.mutate_manifest_output = True
    with pytest.raises(RuntimeError, match="metadata dump bytes differ"):
        _local_restic_metadata_reader_opt_in_body(tmp_path, transport=transport)
    assert transport.zero_task_resources()


def test_restic_metadata_reader_local_lock_holder_has_bounded_ready_and_liveness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock = tmp_path / "operation" / "backup.lock"
    with pytest.raises(TimeoutError, match="did not become ready"):
        with _local_lock_lease(
            lock,
            holder_command=(sys.executable, "-c", "import time; time.sleep(1)"),
            ready_timeout=0.1,
        ):
            raise AssertionError("unreachable")

    with pytest.raises(TimeoutError, match="did not become ready"):
        with _local_lock_lease(
            lock,
            holder_command=(
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('LOCK_'); sys.stdout.flush(); sys.stdin.read()",
            ),
            ready_timeout=0.1,
        ):
            raise AssertionError("unreachable")

    holder = (
        sys.executable,
        "-c",
        "import sys,time; print('LOCK_READY', flush=True); time.sleep(0.1)",
    )
    with _local_lock_lease(lock, holder_command=holder) as lock_check:
        time.sleep(0.2)
        with pytest.raises(RuntimeError, match="holder exited"):
            lock_check()

    failing_holder = (
        sys.executable,
        "-c",
        "import sys,time; print('LOCK_READY', flush=True); time.sleep(0.05); sys.exit(7)",
    )
    with pytest.raises(ValueError, match="primary") as captured:
        with _local_lock_lease(lock, holder_command=failing_holder):
            raise ValueError("primary")
    assert any("lock helper failed" in note for note in captured.value.__notes__)

    orphan_state_file = tmp_path / "orphan-child-state.json"
    orphaning_code = f"""
import json
import os
import signal
import time

state = {str(orphan_state_file)!r}

def on_term(_sig, _frame):
    with open(state, "a") as stream:
        stream.write("TERM\\n")
        stream.flush()

signal.signal(signal.SIGTERM, on_term)
with open(state, "w") as stream:
    json.dump({{"child_pid": os.getpid(), "helper_pid": os.getppid(), "pgid": os.getpgrp()}}, stream)
    stream.write("\\n")
    stream.flush()
print("LOCK_READY", flush=True)
time.sleep(60)
"""
    orphaning_holder = (
        sys.executable,
        "-c",
        orphaning_code,
    )
    original_killpg = os.killpg
    observed_signals: list[tuple[int, int]] = []

    def observe_killpg(process_group_id: int, sig: int) -> None:
        if sig in (signal.SIGTERM, signal.SIGKILL):
            observed_signals.append((process_group_id, sig))
        original_killpg(process_group_id, sig)

    monkeypatch.setattr(os, "killpg", observe_killpg)
    with pytest.raises(RuntimeError, match="holder exited"):
        with _local_lock_lease(lock, holder_command=orphaning_holder) as lock_check:
            state = json.loads(orphan_state_file.read_text().splitlines()[0])
            assert state["helper_pid"] > 0
            assert state["pgid"] == state["helper_pid"]
            # Kill only the wrapper after READY so its SIGKILL leaves the
            # SIGTERM-resistant command alive for group teardown to handle.
            os.kill(state["helper_pid"], signal.SIGKILL)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                # Poll the real lease state until the externally killed helper
                # is reaped; the eventual lock_check exception must propagate
                # through the lease so teardown diagnostics stay attached.
                lock_check()
                time.sleep(0.01)
            pytest.fail("helper did not become observably dead within watchdog")
    signals = [sig for _pgid, sig in observed_signals]
    assert observed_signals
    assert all(pgid == state["pgid"] for pgid, _sig in observed_signals)
    assert signals[:2] == [signal.SIGTERM, signal.SIGKILL]
    child_pid = state["child_pid"]
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    else:
        pytest.fail("owned SIGTERM-resistant child process did not terminate")
    assert "TERM" in orphan_state_file.read_text()
    process_group_id = state["pgid"]
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.killpg(process_group_id, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    else:
        pytest.fail("owned SIGTERM-resistant child process group did not terminate")


def test_restic_metadata_reader_local_lock_group_check_errors_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        start_new_session=True,
    )
    try:
        def deny_group_operation(_pid: int, _signal: int) -> None:
            raise PermissionError("synthetic permission denial")

        monkeypatch.setattr(os, "killpg", deny_group_operation)
        confirmed, existed, diagnostic = _terminate_local_lock_process_group(process, process.pid)
        assert confirmed is False
        assert existed is False
        assert diagnostic and "permission denied" in diagnostic
    finally:
        process.kill()
        process.wait(timeout=5)


def test_restic_metadata_reader_local_lock_helper_rejects_real_competitor(tmp_path: Path) -> None:
    lock = tmp_path / "operation" / "backup.lock"
    with _local_lock_lease(lock):
        competitor = subprocess.run(
            _local_locked_command_argv(
                lock,
                (sys.executable, "-c", "print('should-not-run')"),
            ),
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert competitor.returncode == 2
        assert "BACKUP_OPERATION_ALREADY_RUNNING" in competitor.stderr


RESTIC_IMAGE = (
    "ghcr.io/restic/restic:0.18.1@"
    "sha256:c1958a2a1c8614f5c317347c2aaddd9f426076f0521430b55509eba43d7516ee"
)
_LOCAL_RESTIC_TMPFS_SPEC = "/tmp:rw,noexec,nosuid,nodev"
_LOCAL_RESTIC_TMPFS = {"/tmp": "rw,noexec,nosuid,nodev"}
_LOCAL_RESTIC_OWNER = "com.ctbzai.aibox.local-restic-owner=aibox"
_LOCAL_RESTIC_TASK = "com.ctbzai.aibox.local-restic-task=c2c_60m1"
_LOCAL_RESTIC_RUN_KEY = "com.ctbzai.aibox.local-restic-run"
_LOCAL_RESTIC_LABELS = (
    "com.ctbzai.aibox.local-restic-owner",
    "com.ctbzai.aibox.local-restic-task",
    _LOCAL_RESTIC_RUN_KEY,
)
_SNAPSHOT_ID = re.compile(r"^[0-9a-f]{64}$")
_METADATA_FILES = {
    "/backup-set/metadata/aibox-backup-manifest-v1.json",
    "/backup-set/metadata/release-metadata.json",
}


class _LocalResticBlocked(RuntimeError):
    """A missing local-only precondition; never a product or VPS PASS."""


def _local_restic_metadata_reader_opt_in() -> bool:
    return os.environ.get("RUN_RESTIC_METADATA_READER_LOCAL") == "1"


def _local_restic_reader_command(
    operation: str,
    snapshot_or_kind: str,
    path: str,
) -> tuple[str, ...]:
    if snapshot_or_kind == "latest" or not _SNAPSHOT_ID.fullmatch(snapshot_or_kind):
        raise ValueError("reader snapshot must be a concrete snapshot id")
    prefix = (
        "--repo",
        "/repository",
        "--password-file",
        "/credential/password",
        "--no-cache",
        "--no-lock",
    )
    if operation == "cat" and path == "snapshot":
        return (*prefix, "cat", "snapshot", snapshot_or_kind)
    if operation == "snapshots" and path == "":
        return (*prefix, "snapshots", "--json", snapshot_or_kind)
    if operation == "ls" and path == "/backup-set/metadata":
        return (*prefix, "ls", "--json", snapshot_or_kind, path)
    if operation == "dump" and path in _METADATA_FILES:
        return (*prefix, "dump", snapshot_or_kind, path)
    raise ValueError("unapproved reader command or metadata path")


def _local_restic_repository_command(*command: str) -> tuple[str, ...]:
    return (
        "--repo",
        "/repository",
        "--password-file",
        "/credential/password",
        "--no-cache",
        "--no-lock",
        *command,
    )


def _task_path(task_root: Path, source: Path) -> Path:
    root = task_root.resolve()
    candidate = source.resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("mount source must remain inside task root") from exc
    return candidate


def _local_restic_container_argv(
    *,
    endpoint: str,
    task_root: Path,
    name: str,
    run_id: str,
    repository: Path,
    password_file: Path,
    command: tuple[str, ...],
    read_only: bool,
    action: str = "run",
    backup_set: Path | None = None,
) -> list[str]:
    if not endpoint.startswith("unix://"):
        raise ValueError("local Docker endpoint must be a unix socket")
    if action not in {"create", "run"}:
        raise ValueError("unsupported container action")
    if not _LOCAL_RESTIC_RUN_KEY or not _SNAPSHOT_ID:
        raise ValueError("local restic labels are not initialized")
    if not re.fullmatch(
        r"aibox-c2c-60m1-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}-(?:init|backup|reader-[a-z0-9-]+)",
        name,
    ):
        raise ValueError("container name must be task-owned")
    if not re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
        run_id,
    ):
        raise ValueError("run id must be a UUID")
    task_root = task_root.resolve()
    repository = _task_path(task_root, repository)
    password_file = _task_path(task_root, password_file)
    if backup_set is not None:
        backup_set = _task_path(task_root, backup_set)
    args = [
        "docker",
        "--host",
        endpoint,
        action,
        "--name",
        name,
        "--label",
        _LOCAL_RESTIC_OWNER,
        "--label",
        _LOCAL_RESTIC_TASK,
        "--label",
        f"{_LOCAL_RESTIC_RUN_KEY}={run_id}",
        "--pull",
        "never",
        "--network",
        "none",
        # The bind-mounted synthetic fixtures are owned by the invoking test process.
        "--user",
        f"{os.geteuid()}:{os.getegid()}",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--log-driver",
        "none",
        "--cpus",
        "1",
        "--memory",
        "512m",
        "--pids-limit",
        "128",
    ]
    # Container rootfs stays read-only for setup and reader alike.  The setup
    # phase only makes the synthetic repository bind writable.
    args.append("--read-only")
    args.extend(["--tmpfs", _LOCAL_RESTIC_TMPFS_SPEC])
    repository_mount = f"type=bind,src={repository},dst=/repository"
    password_mount = f"type=bind,src={password_file},dst=/credential/password,readonly"
    args.extend(["--mount", repository_mount + (",readonly" if read_only else "")])
    args.extend(["--mount", password_mount])
    if backup_set is not None:
        backup_mount = f"type=bind,src={backup_set},dst=/backup-set"
        args.extend(["--mount", backup_mount + ",readonly"])
    args.extend(["--entrypoint", "restic", RESTIC_IMAGE, *command])
    return args


def _local_restic_expected_mounts(argv: list[str]) -> list[dict[str, object]]:
    """Render the exact mount contract from the argv we are about to execute."""

    mounts: list[dict[str, object]] = []
    for index, value in enumerate(argv):
        if value != "--mount":
            continue
        specification = argv[index + 1]
        fields = {
            item.split("=", 1)[0]: item.split("=", 1)[1]
            for item in specification.split(",")
            if "=" in item
        }
        try:
            source = fields["src"]
            destination = fields["dst"]
        except KeyError as exc:
            raise ValueError("local restic mount is missing src/dst") from exc
        mounts.append(
            {
                "Source": source,
                "Destination": destination,
                "RW": "readonly" not in specification.split(","),
            }
        )
    if not mounts:
        raise ValueError("local restic mount contract is empty")
    return mounts


def _bounded_local_restic_output(
    stdout: str | bytes,
    stderr: str | bytes,
    *,
    stdout_limit: int,
    stderr_limit: int,
) -> tuple[bytes, bytes]:
    out = stdout.encode() if isinstance(stdout, str) else stdout
    err = stderr.encode() if isinstance(stderr, str) else stderr
    if len(out) > stdout_limit:
        raise ValueError("restic stdout exceeds bounded reader limit")
    if len(err) > stderr_limit:
        raise ValueError("restic stderr exceeds bounded reader limit")
    return out, err


def _parse_local_restic_cat_snapshot_document(
    output: bytes,
    expected_snapshot_id: str,
) -> dict[str, object]:
    """Validate one bounded pretty-printed restic snapshot document."""

    if not _SNAPSHOT_ID.fullmatch(expected_snapshot_id):
        raise RuntimeError("restic snapshot expected id is invalid")
    try:
        value = json.loads(output.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("restic snapshot document JSON is invalid") from exc
    if not isinstance(value, dict):
        raise RuntimeError("restic snapshot document is not a JSON object")
    timestamp = value.get("time")
    tree = value.get("tree")
    paths = value.get("paths")
    if not isinstance(timestamp, str) or not timestamp:
        raise RuntimeError("restic snapshot document time is invalid")
    if not isinstance(tree, str) or not _SNAPSHOT_ID.fullmatch(tree):
        raise RuntimeError("restic snapshot document tree is invalid")
    if paths != ["/backup-set"]:
        raise RuntimeError("restic snapshot document paths are invalid")
    if "message_type" in value and value["message_type"] != "snapshot":
        raise RuntimeError("restic snapshot document message type is invalid")
    if "id" in value:
        identity = value["id"]
        if not isinstance(identity, str) or not _SNAPSHOT_ID.fullmatch(identity):
            raise RuntimeError("restic snapshot document id is invalid")
        if identity != expected_snapshot_id:
            raise RuntimeError("restic snapshot document id is not expected")
    return value


def _parse_local_restic_snapshot_identity(
    output: bytes,
    expected_snapshot_id: str,
) -> dict[str, object]:
    """Validate the exact-one snapshot identity readback."""

    if not _SNAPSHOT_ID.fullmatch(expected_snapshot_id):
        raise RuntimeError("restic snapshot expected id is invalid")
    try:
        value = json.loads(output.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("restic snapshot identity JSON is invalid") from exc
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict):
        raise RuntimeError("restic snapshot identity result cardinality is invalid")
    identity = value[0].get("id")
    if not isinstance(identity, str) or not _SNAPSHOT_ID.fullmatch(identity):
        raise RuntimeError("restic snapshot identity id is invalid")
    if identity != expected_snapshot_id:
        raise RuntimeError("restic snapshot identity id is not expected")
    return value[0]


_EXPECTED_METADATA_PATHS = frozenset(
    {
        "/backup-set/metadata/aibox-backup-manifest-v1.json",
        "/backup-set/metadata/product.pgdump",
        "/backup-set/metadata/release-metadata.json",
    }
)


def _parse_local_restic_metadata_listing(
    output: bytes,
    expected_snapshot_id: str,
) -> set[str]:
    """Validate restic ls JSON-lines and return the exact allowed file paths."""

    if not _SNAPSHOT_ID.fullmatch(expected_snapshot_id):
        raise RuntimeError("restic listing expected id is invalid")
    seen_snapshot = False
    seen_directory = False
    files: set[str] = set()
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("restic listing contains an invalid JSON line") from exc
        if not isinstance(value, dict):
            raise RuntimeError("restic listing line is not a JSON object")
        struct_type = value.get("struct_type")
        if not seen_snapshot:
            if struct_type != "snapshot":
                raise RuntimeError("restic listing snapshot record is missing")
            identity = value.get("id")
            if not isinstance(identity, str) or not _SNAPSHOT_ID.fullmatch(identity):
                raise RuntimeError("restic listing snapshot id is invalid")
            if identity != expected_snapshot_id:
                raise RuntimeError("restic listing snapshot id is not expected")
            paths = value.get("paths")
            if paths is not None and paths != ["/backup-set"]:
                raise RuntimeError("restic listing snapshot paths are invalid")
            seen_snapshot = True
            continue
        if struct_type == "snapshot":
            raise RuntimeError("restic listing contains multiple snapshot records")
        if struct_type != "node":
            raise RuntimeError("restic listing node record is invalid")
        path = value.get("path")
        node_type = value.get("type")
        if path == "/backup-set/metadata":
            if node_type != "dir" or seen_directory:
                raise RuntimeError("restic listing metadata directory is invalid")
            seen_directory = True
            continue
        if path not in _EXPECTED_METADATA_PATHS:
            raise RuntimeError("restic listing contains a foreign path")
        if node_type != "file":
            raise RuntimeError("restic listing metadata file type is invalid")
        if path in files:
            raise RuntimeError("restic listing contains a duplicate file path")
        files.add(path)
    if not seen_snapshot:
        raise RuntimeError("restic listing snapshot record is missing")
    if files != set(_EXPECTED_METADATA_PATHS):
        raise RuntimeError("restic listing omitted expected files")
    return files


def _validate_local_restic_cleanup_entry(
    inspect: dict[str, object],
    ledger: dict[str, object],
    daemon_id: str,
    *,
    read_only: bool = True,
) -> None:
    if inspect.get("Id") != ledger.get("container_id"):
        raise ValueError("container ownership/id mismatch")
    if ledger.get("daemon_id") != daemon_id or ledger.get("task") != "c2c_60m1":
        raise ValueError("container ownership/daemon mismatch")
    config = inspect.get("Config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    expected_labels = {
        "com.ctbzai.aibox.local-restic-owner": "aibox",
        "com.ctbzai.aibox.local-restic-task": "c2c_60m1",
        _LOCAL_RESTIC_RUN_KEY: str(ledger.get("run_id")),
    }
    if not isinstance(labels, dict) or any(
        labels.get(key) != value for key, value in expected_labels.items()
    ):
        raise ValueError("container ownership labels mismatch")
    if not isinstance(config, dict) or config.get("Image") != ledger.get("image"):
        raise ValueError("container image mismatch")
    expected_user = ledger.get("user")
    if (
        not isinstance(expected_user, str)
        or not re.fullmatch(r"[0-9]+:[0-9]+", expected_user)
        or config.get("User") != expected_user
    ):
        raise ValueError("container user mismatch")
    if str(inspect.get("Name", "")).lstrip("/") != ledger.get("name"):
        raise ValueError("container name mismatch")
    host_config = inspect.get("HostConfig")
    if not isinstance(host_config, dict):
        raise ValueError("container host config missing")
    if ledger.get("readonly_rootfs") is not True or host_config.get("ReadonlyRootfs") is not True:
        raise ValueError("read-only rootfs mismatch")
    if host_config.get("Tmpfs") != ledger.get("tmpfs"):
        raise ValueError("tmpfs mount mismatch")
    mounts = inspect.get("Mounts")
    expected_mounts = ledger.get("mounts")
    normalize = lambda mount: (
        mount.get("Source"),
        mount.get("Destination"),
        mount.get("RW"),
    )
    if not isinstance(mounts, list) or not isinstance(expected_mounts, list):
        raise ValueError("repository mount metadata missing")
    if {
        normalize(mount) for mount in mounts if isinstance(mount, dict)
    } != {
        normalize(mount) for mount in expected_mounts if isinstance(mount, dict)
    }:
        raise ValueError("repository read-only mount mismatch")


def _local_locked_command_argv(lock_file: Path, command: tuple[str, ...]) -> list[str]:
    lock_file = lock_file.resolve()
    if not lock_file.is_absolute() or not command:
        raise ValueError("local lock command requires absolute lock and command")
    return [
        sys.executable,
        str(ROOT / "scripts" / "backup_restore_lock.py"),
        "--lock-file",
        str(lock_file),
        "--",
        *command,
    ]


def _read_bounded_process_stream(
    stream: object,
    *,
    limit: int = 4096,
    timeout: float = 0.2,
) -> str:
    """Sample diagnostics without waiting for descendants to close inherited pipes."""

    if stream is None or limit < 1 or timeout <= 0:
        return ""
    try:
        fd = stream.fileno()  # type: ignore[union-attr]
    except (AttributeError, OSError, ValueError):
        return ""
    try:
        os.set_blocking(fd, False)
    except OSError:
        return ""
    selector = selectors.DefaultSelector()
    buffer = bytearray()
    try:
        selector.register(stream, selectors.EVENT_READ)  # type: ignore[arg-type]
        deadline = time.monotonic() + timeout
        while len(buffer) <= limit and time.monotonic() < deadline:
            events = selector.select(max(0.0, deadline - time.monotonic()))
            if not events:
                break
            chunk = os.read(fd, min(4096, limit + 1 - len(buffer)))
            if not chunk:
                break
            buffer.extend(chunk)
        if len(buffer) > limit:
            return buffer[:limit].decode("utf-8", errors="replace") + "…<truncated>"
        return bytes(buffer).decode("utf-8", errors="replace")
    except (BlockingIOError, OSError, ValueError):
        return bytes(buffer[:limit]).decode("utf-8", errors="replace")
    finally:
        selector.close()


def _local_lock_process_group_state(process_group_id: int) -> tuple[bool | None, str | None]:
    """Return (alive, error), distinguishing a gone group from an uncheckable one."""

    try:
        os.killpg(process_group_id, 0)
    except ProcessLookupError:
        return False, None
    except PermissionError as exc:
        return None, f"process group state permission denied: {exc}"
    except OSError as exc:
        return None, f"process group state check failed: {exc}"
    return True, None


def _terminate_local_lock_process_group(
    process: subprocess.Popen[object], process_group_id: int
) -> tuple[bool, bool, str | None]:
    """Terminate only this dedicated group and verify that it is gone.

    Returns (confirmed_gone, existed, diagnostic).  A signal/check error is not
    treated as proof that the group disappeared.
    """

    state, diagnostic = _local_lock_process_group_state(process_group_id)
    if state is False:
        return True, False, None
    if state is None:
        return False, False, diagnostic
    try:
        os.killpg(process_group_id, signal.SIGTERM)
    except ProcessLookupError:
        return True, True, None
    except (PermissionError, OSError) as exc:
        return False, True, f"SIGTERM failed: {exc}"
    try:
        process.wait(timeout=0.2)
    except subprocess.TimeoutExpired:
        pass

    deadline = time.monotonic() + 0.2
    while time.monotonic() < deadline:
        state, diagnostic = _local_lock_process_group_state(process_group_id)
        if state is False:
            return True, True, None
        if state is None:
            return False, True, diagnostic
        time.sleep(0.02)

    state, diagnostic = _local_lock_process_group_state(process_group_id)
    if state is False:
        return True, True, None
    if state is None:
        return False, True, diagnostic
    try:
        os.killpg(process_group_id, signal.SIGKILL)
    except ProcessLookupError:
        return True, True, None
    except (PermissionError, OSError) as exc:
        return False, True, f"SIGKILL failed: {exc}"
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass

    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        state, diagnostic = _local_lock_process_group_state(process_group_id)
        if state is False:
            return True, True, None
        if state is None:
            return False, True, diagnostic
        time.sleep(0.02)
    return False, True, "owned process group remained after SIGKILL"


@contextmanager
def _local_lock_lease(
    lock_file: Path,
    *,
    holder_command: tuple[str, ...] | None = None,
    ready_timeout: float = 5.0,
):
    """Hold the real backup lock helper across one complete fake/local run."""

    lock_file = lock_file.resolve()
    lock_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    command = holder_command or (
        sys.executable,
        "-c",
        "import sys; print('LOCK_READY', flush=True); sys.stdin.read()",
    )
    process = subprocess.Popen(
        _local_locked_command_argv(lock_file, command),
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    process_group_id = process.pid
    primary_error: BaseException | None = None
    teardown_error: BaseException | None = None

    def assert_held() -> None:
        if process.poll() is not None:
            confirmed, _existed, termination_note = _terminate_local_lock_process_group(
                process, process_group_id
            )
            stderr = _read_bounded_process_stream(process.stderr)
            if not confirmed:
                termination_note = termination_note or "owned process group termination unconfirmed"
            raise RuntimeError(
                f"local backup lock holder exited before operation: {stderr[:256]}"
                + (f" ({termination_note})" if termination_note else "")
            )

    try:
        if process.stdout is None:
            raise RuntimeError("local backup lock helper stdout is unavailable")
        ready_selector = selectors.DefaultSelector()
        stdout_fd = process.stdout.fileno()
        os.set_blocking(stdout_fd, False)
        ready_selector.register(process.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + ready_timeout
        ready_buffer = bytearray()
        ready = ""
        while time.monotonic() < deadline:
            if process.poll() is not None:
                break
            events = ready_selector.select(max(0.0, deadline - time.monotonic()))
            if events:
                chunk = os.read(stdout_fd, min(4096, 4097 - len(ready_buffer)))
                if not chunk:
                    break
                ready_buffer.extend(chunk)
                if len(ready_buffer) > 4096:
                    raise ValueError("local backup lock READY output exceeds bounded limit")
                if b"\n" in ready_buffer:
                    line, _remainder = bytes(ready_buffer).split(b"\n", 1)
                    ready = line.decode("utf-8", errors="replace")
                    break
        ready_selector.close()
        if ready.strip() != "LOCK_READY":
            if process.poll() is None:
                raise TimeoutError("local backup lock helper did not become ready before timeout")
            raise RuntimeError("local backup lock helper exited before becoming ready")
        assert_held()
        yield assert_held
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        if process.stdin:
            try:
                process.stdin.write("\n")
                process.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            try:
                process.stdin.close()
            except OSError:
                pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _terminate_local_lock_process_group(process, process_group_id)
        confirmed_gone, _group_existed, termination_note = _terminate_local_lock_process_group(
            process, process_group_id
        )
        if not confirmed_gone:
            teardown_error = RuntimeError(
                termination_note or "local backup lock child process group termination unconfirmed"
            )
        elif process.returncode != 0:
            stderr = _read_bounded_process_stream(process.stderr)
            teardown_error = RuntimeError(f"local backup lock helper failed: {stderr[:256]}")
        if teardown_error is not None:
            if primary_error is not None:
                primary_error.add_note(str(teardown_error))
            else:
                raise teardown_error


def _run_bounded_local_process(
    argv: list[str], *, timeout: float, stdout_limit: int, stderr_limit: int
) -> subprocess.CompletedProcess[bytes]:
    """Read child pipes incrementally and stop on timeout/size before buffering all output."""

    process = subprocess.Popen(
        argv,
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    selector = selectors.DefaultSelector()
    buffers: dict[int, bytearray] = {}
    stream_limits: dict[int, int] = {}
    stdout_fd = -1
    stderr_fd = -1
    if process.stdout is not None:
        stdout_fd = process.stdout.fileno()
        os.set_blocking(stdout_fd, False)
        selector.register(process.stdout, selectors.EVENT_READ)
        buffers[stdout_fd] = bytearray()
        stream_limits[stdout_fd] = stdout_limit
    if process.stderr is not None:
        stderr_fd = process.stderr.fileno()
        os.set_blocking(stderr_fd, False)
        selector.register(process.stderr, selectors.EVENT_READ)
        buffers[stderr_fd] = bytearray()
        stream_limits[stderr_fd] = stderr_limit
    deadline = time.monotonic() + timeout
    try:
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                process.kill()
                process.wait(timeout=5)
                raise TimeoutError("bounded local restic command timed out")
            events = selector.select(remaining)
            if not events:
                continue
            for key, _ in events:
                stream = key.fileobj
                fd = stream.fileno()
                chunk = os.read(fd, 64 * 1024)
                if not chunk:
                    selector.unregister(stream)
                    stream.close()
                    continue
                buffers[fd].extend(chunk)
                limit = stream_limits[fd]
                if len(buffers[fd]) > limit:
                    process.kill()
                    process.wait(timeout=5)
                    stream.close()
                    raise ValueError("bounded local restic output exceeded limit")
        returncode = process.wait(timeout=max(0.1, deadline - time.monotonic()))
        return subprocess.CompletedProcess(
            argv,
            returncode,
            bytes(buffers.get(stdout_fd, b"")),
            bytes(buffers.get(stderr_fd, b"")),
        )
    finally:
        selector.close()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def _local_subprocess(
    argv: list[str], *, timeout: float = 30.0, stdout_limit: int = 1 << 20
) -> subprocess.CompletedProcess[bytes]:
    result = _run_bounded_local_process(
        argv,
        timeout=timeout,
        stdout_limit=stdout_limit,
        stderr_limit=64 * 1024,
    )
    _bounded_local_restic_output(
        result.stdout,
        result.stderr,
        stdout_limit=stdout_limit,
        stderr_limit=64 * 1024,
    )
    return result


class _FakeResticTransport:
    """A deterministic transport that executes the same argv/orchestration without Docker."""

    endpoint = "unix:///fake/aibox.sock"
    daemon_id = "fake-daemon-c2c-60m1"
    snapshot_id = "e" * 64

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.resources: dict[str, dict[str, object]] = {}
        self._next_id = 0
        self.manifest_bytes = b""
        self.release_bytes = b""
        self.fail_start_phases: set[str] = set()
        self.info_response_ids: list[str] = []
        self.fail_inspect_once = False
        self.mutate_before_cleanup = False
        self.mutate_tmpfs_before_cleanup = False
        self.remove_leaves_resources = False
        self.inspect_counts: dict[str, int] = {}
        self.image_platform = "linux/amd64"
        self.mutate_manifest_output = False
        self.fail_pending_ledger_write = False
        self.sleep_after_pending = 0.0

    def configure(self, manifest: bytes, release: bytes) -> None:
        self.manifest_bytes = manifest
        self.release_bytes = release

    def run(
        self,
        argv: list[str],
        *,
        timeout: float = 30.0,
        stdout_limit: int = 1 << 20,
    ) -> subprocess.CompletedProcess[bytes]:
        del timeout, stdout_limit
        self.calls.append(list(argv))
        action = argv[3] if len(argv) > 3 else ""
        if action == "info":
            daemon_id = (
                self.info_response_ids.pop(0)
                if self.info_response_ids
                else self.daemon_id
            )
            return subprocess.CompletedProcess(argv, 0, f"{daemon_id}\n".encode(), b"")
        if action == "image" and "inspect" in argv:
            rendered = (
                f'"sha256:{RESTIC_IMAGE.split("sha256:", 1)[1]}" '
                f'["ghcr.io/restic/restic@sha256:{RESTIC_IMAGE.split("sha256:", 1)[1]}"] {self.image_platform}\n'
            )
            return subprocess.CompletedProcess(argv, 0, rendered.encode(), b"")
        if action == "create":
            return self._create(argv)
        if action == "inspect":
            container_id = argv[-1]
            self.inspect_counts[container_id] = self.inspect_counts.get(container_id, 0) + 1
            if self.fail_inspect_once:
                self.fail_inspect_once = False
                return subprocess.CompletedProcess(argv, 1, b"", b"synthetic inspect failure")
            value = self.resources.get(container_id)
            if value is None:
                return subprocess.CompletedProcess(argv, 1, b"", b"not found")
            if self.mutate_before_cleanup and self.inspect_counts[container_id] >= 2:
                config = value.get("Config")
                if isinstance(config, dict):
                    labels = config.get("Labels")
                    if isinstance(labels, dict):
                        labels[_LOCAL_RESTIC_RUN_KEY] = "unexpected-run"
            if self.mutate_tmpfs_before_cleanup and self.inspect_counts[container_id] >= 2:
                host_config = value.get("HostConfig")
                if isinstance(host_config, dict):
                    tmpfs = host_config.get("Tmpfs")
                    if isinstance(tmpfs, dict):
                        tmpfs["/tmp"] = "rw"
            return subprocess.CompletedProcess(argv, 0, json.dumps([value]).encode(), b"")
        if action == "start":
            container_id = argv[-1]
            value = self.resources.get(container_id)
            if value is None:
                return subprocess.CompletedProcess(argv, 1, b"", b"not found")
            name = str(value.get("Name", "")).lstrip("/")
            phase = next(
                (candidate for candidate in self.fail_start_phases if name.endswith(f"-{candidate}")),
                "",
            )
            if phase:
                return subprocess.CompletedProcess(
                    argv, 1, b"", f"synthetic start failure: {phase}".encode()
                )
            return subprocess.CompletedProcess(
                argv,
                0,
                self._start_output(value),
                b"",
            )
        if action == "rm":
            container_id = argv[-1]
            if container_id not in self.resources:
                return subprocess.CompletedProcess(argv, 1, b"", b"not found")
            if not self.remove_leaves_resources:
                del self.resources[container_id]
            return subprocess.CompletedProcess(argv, 0, f"{container_id}\n".encode(), b"")
        if action == "ps":
            filter_value = next(
                (
                    argv[index + 1]
                    for index, value in enumerate(argv[:-1])
                    if value == "--filter"
                ),
                "",
            )
            ids: list[str] = []
            if filter_value.startswith("label="):
                label_key, _, label_value = filter_value[len("label=") :].partition("=")
                for container_id, value in self.resources.items():
                    config = value.get("Config")
                    labels = config.get("Labels") if isinstance(config, dict) else None
                    if isinstance(labels, dict) and labels.get(label_key) == label_value:
                        ids.append(container_id)
            return subprocess.CompletedProcess(argv, 0, ("\n".join(ids) + "\n").encode() if ids else b"", b"")
        raise AssertionError(f"unexpected fake Docker command: {argv}")

    def _create(self, argv: list[str]) -> subprocess.CompletedProcess[bytes]:
        self._next_id += 1
        container_id = f"fake-container-{self._next_id}"
        name = argv[argv.index("--name") + 1]
        labels: dict[str, str] = {}
        for index, value in enumerate(argv):
            if value == "--label":
                key, label_value = argv[index + 1].split("=", 1)
                labels[key] = label_value
        mounts: list[dict[str, object]] = []
        for index, value in enumerate(argv):
            if value != "--mount":
                continue
            parts = dict(
                item.split("=", 1) for item in argv[index + 1].split(",") if "=" in item
            )
            mounts.append(
                {
                    "Source": parts["src"],
                    "Destination": parts["dst"],
                    "RW": "readonly" not in argv[index + 1].split(","),
                }
            )
        image_index = argv.index(RESTIC_IMAGE)
        self.resources[container_id] = {
            "Id": container_id,
            "Name": f"/{name}",
            "Config": {"Image": RESTIC_IMAGE, "Labels": labels, "User": argv[argv.index("--user") + 1]},
            "HostConfig": {
                "ReadonlyRootfs": "--read-only" in argv,
                "Tmpfs": {
                    argv[index + 1].split(":", 1)[0]: argv[index + 1].split(":", 1)[1]
                    for index, value in enumerate(argv[:-1])
                    if value == "--tmpfs" and ":" in argv[index + 1]
                },
            },
            "Mounts": mounts,
            "Command": argv[image_index + 1 :],
        }
        return subprocess.CompletedProcess(argv, 0, f"{container_id}\n".encode(), b"")

    def _start_output(self, value: dict[str, object]) -> bytes:
        command = value.get("Command", [])
        if not isinstance(command, list):
            raise AssertionError("fake command missing")
        prefix = ("--repo", "/repository", "--password-file", "/credential/password", "--no-cache", "--no-lock")
        if command[: len(prefix)] == list(prefix):
            command = command[len(prefix) :]
        if command[:1] == ["init"]:
            return b"created new repository\n"
        if command[:2] == ["backup", "--json"]:
            return json.dumps(
                {"message_type": "summary", "snapshot_id": self.snapshot_id}
            ).encode() + b"\n"
        if command[:2] == ["snapshots", "--json"]:
            return json.dumps([{"id": self.snapshot_id, "short_id": self.snapshot_id[:8]}]).encode() + b"\n"
        if "cat" in command and "snapshot" in command:
            return json.dumps(
                {
                    "time": "2028-03-01T00:00:00Z",
                    "tree": "f" * 64,
                    "paths": ["/backup-set"],
                },
                indent=2,
            ).encode() + b"\n"
        if command[:2] == ["ls", "--json"]:
            rows = [
                {
                    "struct_type": "snapshot",
                    "id": self.snapshot_id,
                    "paths": ["/backup-set"],
                },
                {
                    "struct_type": "node",
                    "name": "metadata",
                    "path": "/backup-set/metadata",
                    "type": "dir",
                },
                {
                    "struct_type": "node",
                    "name": "aibox-backup-manifest-v1.json",
                    "path": "/backup-set/metadata/aibox-backup-manifest-v1.json",
                    "type": "file",
                },
                {
                    "struct_type": "node",
                    "name": "product.pgdump",
                    "path": "/backup-set/metadata/product.pgdump",
                    "type": "file",
                },
                {
                    "struct_type": "node",
                    "name": "release-metadata.json",
                    "path": "/backup-set/metadata/release-metadata.json",
                    "type": "file",
                },
            ]
            return b"\n".join(json.dumps(row).encode() for row in rows) + b"\n"
        if command[:1] == ["dump"]:
            if command[-1].endswith("manifest-v1.json"):
                return self.manifest_bytes + (b"tampered" if self.mutate_manifest_output else b"")
            return self.release_bytes
        raise AssertionError(f"unexpected fake restic command: {command}")

    def zero_task_resources(self) -> bool:
        return not self.resources


def _transport_run(
    transport: _FakeResticTransport | None,
    argv: list[str],
    *,
    timeout: float = 30.0,
    stdout_limit: int = 1 << 20,
) -> subprocess.CompletedProcess[bytes]:
    if transport is None:
        return _local_subprocess(argv, timeout=timeout, stdout_limit=stdout_limit)
    return transport.run(argv, timeout=timeout, stdout_limit=stdout_limit)


def _local_docker_preflight(
    transport: _FakeResticTransport | None = None,
) -> tuple[str, str]:
    if transport is not None:
        info = _transport_run(
            transport,
            ["docker", "--host", transport.endpoint, "info", "--format", "{{.ID}}"],
            stdout_limit=64 * 1024,
        )
        if info.returncode != 0 or info.stdout.decode().strip() != transport.daemon_id:
            raise _LocalResticBlocked("BLOCKED_LOCAL_EXECUTOR_PREREQUISITE: fake daemon identity drift")
        image = _transport_run(
            transport,
            [
                "docker",
                "--host",
                transport.endpoint,
                "image",
                "inspect",
                RESTIC_IMAGE,
                "--format",
                "{{json .Id}} {{json .RepoDigests}} {{.Os}}/{{.Architecture}}",
            ],
            stdout_limit=64 * 1024,
        )
        rendered = image.stdout.decode().strip()
        if image.returncode != 0 or RESTIC_IMAGE.split("@", 1)[1] not in rendered:
            raise _LocalResticBlocked("BLOCKED_LOCAL_EXECUTOR_PREREQUISITE: fake pinned restic image missing")
        if "linux/amd64" not in rendered:
            raise _LocalResticBlocked(
                "BLOCKED_LOCAL_EXECUTOR_PREREQUISITE: fake pinned restic image is not linux/amd64"
            )
        return transport.endpoint, transport.daemon_id
    endpoint = os.environ.get("AI_BOX_LOCAL_DOCKER_ENDPOINT", "")
    daemon_id = os.environ.get("AI_BOX_LOCAL_DOCKER_DAEMON_ID", "")
    if not endpoint.startswith("unix://") or not daemon_id:
        raise _LocalResticBlocked("BLOCKED_LOCAL_EXECUTOR_PREREQUISITE: local unix endpoint/daemon id missing")
    info = _local_subprocess(
        ["docker", "--host", endpoint, "info", "--format", "{{.ID}}"],
        stdout_limit=64 * 1024,
    )
    actual_daemon = info.stdout.decode().strip()
    if info.returncode != 0 or actual_daemon != daemon_id:
        raise _LocalResticBlocked("BLOCKED_LOCAL_EXECUTOR_PREREQUISITE: daemon identity drift")
    image = _local_subprocess(
        [
            "docker",
            "--host",
            endpoint,
            "image",
            "inspect",
            RESTIC_IMAGE,
            "--format",
            "{{json .Id}} {{json .RepoDigests}} {{.Os}}/{{.Architecture}}",
        ],
        stdout_limit=64 * 1024,
    )
    rendered = image.stdout.decode().strip()
    if image.returncode != 0 or RESTIC_IMAGE.split("@", 1)[1] not in rendered:
        raise _LocalResticBlocked("BLOCKED_LOCAL_EXECUTOR_PREREQUISITE: pinned restic image missing")
    if "linux/amd64" not in rendered:
        raise _LocalResticBlocked(
            "BLOCKED_LOCAL_EXECUTOR_PREREQUISITE: pinned restic image is not linux/amd64"
        )
    return endpoint, daemon_id


def _local_restic_metadata_reader_opt_in_body(
    tmp_path: Path,
    *,
    transport: _FakeResticTransport | None = None,
    lock_holder_command: tuple[str, ...] | None = None,
) -> dict[str, object]:
    endpoint, daemon_id = _local_docker_preflight(transport)
    task_root = tmp_path / "aibox-c2c-60m1-local-restic"
    metadata = task_root / "backup-set" / "metadata"
    repository = task_root / "repository"
    credential = task_root / "credential"
    operation = task_root / "operation"
    for path in (metadata, repository, credential, operation):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    password_file = credential / "password"
    password_file.write_bytes(os.urandom(32))
    password_file.chmod(0o600)
    dump, release, manifest, manifest_args = build_artifacts(metadata)
    expected_manifest_bytes = manifest.read_bytes()
    expected_release_bytes = release.read_bytes()
    expected_manifest_sha256 = hashlib.sha256(expected_manifest_bytes).hexdigest()
    expected_release_sha256 = hashlib.sha256(expected_release_bytes).hexdigest()
    # build_artifacts() already placed all three synthetic files in metadata.
    if transport is not None:
        transport.configure(expected_manifest_bytes, expected_release_bytes)
    lock_file = operation / "backup.lock"
    ledger_path = operation / "ledger.json"
    ledger: list[dict[str, object]] = []
    run_id = str(uuid4())

    def run_container(
        phase: str,
        command: tuple[str, ...],
        *,
        read_only: bool,
        backup: bool = False,
        lock_check: Callable[[], None],
    ) -> bytes:
        name = f"aibox-c2c-60m1-{run_id}-{phase}"
        argv = _local_restic_container_argv(
            endpoint=endpoint,
            task_root=task_root,
            name=name,
            run_id=run_id,
            repository=repository,
            password_file=password_file,
            command=command,
            read_only=read_only,
            action="create",
            backup_set=metadata.parent if backup else None,
        )
        expected_mounts = _local_restic_expected_mounts(argv)
        expected_user = argv[argv.index("--user") + 1]

        def assert_daemon(stage: str) -> None:
            daemon_check = _transport_run(
                transport,
                ["docker", "--host", endpoint, "info", "--format", "{{.ID}}"],
                stdout_limit=64 * 1024,
            )
            if daemon_check.returncode != 0 or daemon_check.stdout.decode().strip() != daemon_id:
                raise RuntimeError(f"local daemon identity changed {stage}")

        planned_entry = {
            "state": "PLANNED",
            "container_id": None,
            "daemon_id": daemon_id,
            "repository": str(repository),
            "task": "c2c_60m1",
            "run_id": run_id,
            "name": name,
            "image": RESTIC_IMAGE,
            "user": expected_user,
            "readonly_rootfs": True,
            "tmpfs": dict(_LOCAL_RESTIC_TMPFS),
            "mounts": expected_mounts,
        }
        intent_path = operation / f"local-restic-intent-{phase}.json"
        lock_check()
        operator.write_private_json(intent_path, planned_entry)
        assert_daemon("before create")
        create = _transport_run(transport, argv, stdout_limit=64 * 1024)
        if create.returncode != 0:
            raise RuntimeError("local restic container create failed")
        container_ids = create.stdout.decode().split()
        if len(container_ids) != 1:
            raise RuntimeError("local restic create returned an invalid container id")
        container_id = container_ids[0]
        ledger_entry = {
            "container_id": container_id,
            "daemon_id": daemon_id,
            "repository": str(repository),
            "task": "c2c_60m1",
            "run_id": run_id,
            "name": name,
            "image": RESTIC_IMAGE,
            "user": expected_user,
            "readonly_rootfs": True,
            "tmpfs": dict(_LOCAL_RESTIC_TMPFS),
            "mounts": expected_mounts,
        }
        pending_entry = dict(ledger_entry, state="CREATED_UNVERIFIED")
        try:
            if transport is not None and transport.fail_pending_ledger_write:
                transport.fail_pending_ledger_write = False
                raise OSError("synthetic pending ledger write failure")
            ledger_path.write_text(json.dumps([*ledger, pending_entry]), encoding="utf-8")
            ledger_path.chmod(0o600)
        except BaseException as exc:
            raise RuntimeError(
                f"pending ledger write failed; resource {container_id} ({name}) retained"
            ) from exc
        if transport is not None and transport.sleep_after_pending:
            time.sleep(transport.sleep_after_pending)
        lock_check()

        inspect = _transport_run(
            transport,
            ["docker", "--host", endpoint, "inspect", container_id],
            stdout_limit=1 << 20,
        )
        if inspect.returncode != 0:
            raise RuntimeError("local restic container inspect failed; known resource retained")
        try:
            inspect_payload = json.loads(inspect.stdout.decode())
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("local restic container inspect JSON invalid; known resource retained") from exc
        if not isinstance(inspect_payload, list) or len(inspect_payload) != 1 or not isinstance(inspect_payload[0], dict):
            raise RuntimeError("local restic container inspect cardinality invalid; known resource retained")
        inspect_value = inspect_payload[0]
        ownership_proven = False
        result: bytes = b""
        primary_error: BaseException | None = None
        try:
            _validate_local_restic_cleanup_entry(inspect_value, ledger_entry, daemon_id)
            ownership_proven = True
            ledger.append(ledger_entry)
            lock_check()
            ledger_path.write_text(json.dumps(ledger), encoding="utf-8")
            ledger_path.chmod(0o600)
            lock_check()
            assert_daemon("before start")
            start = _transport_run(
                transport,
                ["docker", "--host", endpoint, "start", "-a", container_id],
                stdout_limit=1 << 20,
            )
            result, _ = _bounded_local_restic_output(
                start.stdout,
                start.stderr,
                stdout_limit=1 << 20,
                stderr_limit=64 * 1024,
            )
            if start.returncode != 0:
                raise RuntimeError("local restic container exited non-zero")
        except BaseException as exc:
            primary_error = exc
        cleanup_error: BaseException | None = None
        if ownership_proven:
            try:
                lock_check()
                assert_daemon("before cleanup")
                before_remove = _transport_run(
                    transport,
                    ["docker", "--host", endpoint, "inspect", container_id],
                    stdout_limit=1 << 20,
                )
                if before_remove.returncode != 0:
                    raise RuntimeError("container disappeared before cleanup inspection")
                before_remove_payload = json.loads(before_remove.stdout.decode())
                if not isinstance(before_remove_payload, list) or len(before_remove_payload) != 1:
                    raise RuntimeError("cleanup inspection cardinality invalid")
                _validate_local_restic_cleanup_entry(
                    before_remove_payload[0], ledger_entry, daemon_id
                )
                lock_check()
                assert_daemon("before remove")
                cleanup = _transport_run(
                    transport,
                    ["docker", "--host", endpoint, "rm", "-f", container_id],
                    stdout_limit=64 * 1024,
                )
                if cleanup.returncode != 0:
                    raise RuntimeError("local restic owned cleanup failed")
                residue = _transport_run(
                    transport,
                    [
                        "docker",
                        "--host",
                        endpoint,
                        "ps",
                        "-a",
                        "--filter",
                        "label=com.ctbzai.aibox.local-restic-task=c2c_60m1",
                        "--format",
                        "{{.ID}}",
                    ],
                    stdout_limit=64 * 1024,
                )
                if residue.returncode != 0 or residue.stdout.strip():
                    raise RuntimeError("local restic task resource residue remains")
            except BaseException as exc:
                cleanup_error = exc
        if primary_error is not None:
            if cleanup_error is not None:
                raise RuntimeError(f"reader failed and cleanup failed: {primary_error}; {cleanup_error}")
            raise primary_error
        if cleanup_error is not None:
            raise cleanup_error
        return result

    with _local_lock_lease(lock_file, holder_command=lock_holder_command) as lock_check:
        # Hold the real backup lock across setup, reader, and every cleanup.
        # These two writes are the only writable repository operations in the fixture.
        run_container(
            "init",
            _local_restic_repository_command("init"),
            read_only=False,
            lock_check=lock_check,
        )
        backup_output = run_container(
            "backup",
            _local_restic_repository_command("backup", "--json", "/backup-set"),
            read_only=False,
            backup=True,
            lock_check=lock_check,
        )
        snapshot_id = next(
            value["snapshot_id"]
            for value in (json.loads(line) for line in backup_output.splitlines() if line.strip())
            if isinstance(value, dict) and isinstance(value.get("snapshot_id"), str)
        )
        if not _SNAPSHOT_ID.fullmatch(snapshot_id):
            raise RuntimeError("restic did not return a concrete snapshot id")
        before = _snapshot_files(repository)
        snapshot_identity = run_container(
            "reader-snapshots",
            _local_restic_reader_command("snapshots", snapshot_id, ""),
            read_only=True,
            lock_check=lock_check,
        )
        _parse_local_restic_snapshot_identity(snapshot_identity, snapshot_id)
        snapshot_info = run_container(
            "reader-cat",
            _local_restic_reader_command("cat", snapshot_id, "snapshot"),
            read_only=True,
            lock_check=lock_check,
        )
        listing = run_container(
            "reader-list",
            _local_restic_reader_command("ls", snapshot_id, "/backup-set/metadata"),
            read_only=True,
            lock_check=lock_check,
        )
        manifest_bytes = run_container(
            "reader-manifest",
            _local_restic_reader_command("dump", snapshot_id, "/backup-set/metadata/aibox-backup-manifest-v1.json"),
            read_only=True,
            lock_check=lock_check,
        )
        release_bytes = run_container(
            "reader-release",
            _local_restic_reader_command("dump", snapshot_id, "/backup-set/metadata/release-metadata.json"),
            read_only=True,
            lock_check=lock_check,
        )
        after = _snapshot_files(repository)
    if before != after:
        raise RuntimeError("reader mutated repository")
    _parse_local_restic_cat_snapshot_document(snapshot_info, snapshot_id)
    _parse_local_restic_metadata_listing(listing, snapshot_id)
    if manifest_bytes != expected_manifest_bytes or release_bytes != expected_release_bytes:
        raise RuntimeError("metadata dump bytes differ from source")
    return {
        "daemon_id": daemon_id,
        "snapshot_id": snapshot_id,
        "manifest_sha256": expected_manifest_sha256,
        "release_sha256": expected_release_sha256,
        "fixture": "SYNTHETIC_ONLY",
        "cleanup": "PASS",
        "cat_snapshot": "PASS",
        "deployment_id": manifest_args.deployment_id,
    }


def test_restic_metadata_reader_local_round_trip(tmp_path: Path) -> None:
    if not _local_restic_metadata_reader_opt_in():
        pytest.skip("RUN_RESTIC_METADATA_READER_LOCAL=1 is required for the real Docker reader")
    result = _local_restic_metadata_reader_opt_in_body(tmp_path)
    assert result["fixture"] == "SYNTHETIC_ONLY"
    assert result["cleanup"] == "PASS"


def test_bounded_local_process_reads_incrementally_and_enforces_limits() -> None:
    output_command = (
        sys.executable,
        "-c",
        "import sys; sys.stdout.buffer.write(b'x' * 4096); sys.stdout.flush()",
    )
    with pytest.raises(ValueError, match="output exceeded limit"):
        _run_bounded_local_process(
            list(output_command), timeout=5, stdout_limit=512, stderr_limit=512
        )

    timeout_command = (sys.executable, "-c", "import time; time.sleep(5)")
    with pytest.raises(TimeoutError, match="timed out"):
        _run_bounded_local_process(
            list(timeout_command), timeout=0.1, stdout_limit=512, stderr_limit=512
        )

    success = _run_bounded_local_process(
        [sys.executable, "-c", "print('bounded-ok')"],
        timeout=5,
        stdout_limit=512,
        stderr_limit=512,
    )
    assert success.returncode == 0
    assert success.stdout == b"bounded-ok\n"
