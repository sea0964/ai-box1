"""Bounded real shell failure injection; no Docker/restic/provider execution."""
import os
import subprocess
import importlib.util
import json
from pathlib import Path
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _scheduled_nas215(tmp_path, case):
    """Real scheduled shell; stand-ins only for systemd/Compose/publisher boundaries."""
    command = r'''
source "$BACKUP_SCRIPT"
require_source_environment() { :; }
require_source_compose_state_root() { :; }
require_private_file() { :; }
operator_target() { printf 'target\n' >> "$CALL_LOG"; }
read_env_value() { printf R1; }
python3() {
  if [[ "$1" == */cloud_private_backup_schedule.py ]]; then
    printf 'check\n' >> "$CALL_LOG"
    CHECK_COUNT=$((${CHECK_COUNT:-0} + 1))
    [[ "$CASE" != config_drift || "$CHECK_COUNT" != 2 ]] || return 33
  else
    command "$TEST_PYTHON" "$@"
  fi
}
systemctl() {
  local unit="${@: -1}" count=0
  printf '%s:%s\n' "$1" "$unit" >> "$CALL_LOG"
  if [[ "$1" == show ]]; then
    if [[ "$unit" == aibox-nas-smb-sync-drain.timer ]]; then
      if [[ "$CASE" == inactive || "$CASE" == inactive_busy ]]; then
        printf 'LoadState=loaded\nActiveState=inactive\nJob=\n'
      else
        printf 'LoadState=loaded\nActiveState=active\nJob=\n'
      fi
    elif [[ "$unit" == aibox-nas-smb-sync-drain.service ]]; then
      [[ "$CASE" != query_stall ]] || command sleep 30
      [[ ! -f "$SHOW_COUNT" ]] || read -r count < "$SHOW_COUNT"
      count=$((count + 1)); printf '%s\n' "$count" > "$SHOW_COUNT"
      case "$CASE:$count" in
        query_failure:*) return 31 ;;
        unknown:*) printf 'LoadState=loaded\nActiveState=mystery\nJob=\n' ;;
        failed:*) printf 'LoadState=loaded\nActiveState=failed\nJob=\n' ;;
        not_loaded:*) printf 'LoadState=not-found\nActiveState=inactive\nJob=\n' ;;
        missing_job:*) printf 'LoadState=loaded\nActiveState=inactive\n' ;;
        duplicate_job:*) printf 'LoadState=loaded\nActiveState=inactive\nJob=\nJob=\n' ;;
        timeout:*|term_wait:*|int_wait:*) printf 'LoadState=loaded\nActiveState=active\nJob=3818368\n' ;;
        deactivating:1) printf 'LoadState=loaded\nActiveState=deactivating\nJob=3818368\n' ;;
        active:1) printf 'LoadState=loaded\nActiveState=active\nJob=\n' ;;
        activating:1|inactive_busy:1) printf 'LoadState=loaded\nActiveState=activating\nJob=\n' ;;
        reloading:1) printf 'LoadState=loaded\nActiveState=reloading\nJob=\n' ;;
        queued:1) printf 'LoadState=loaded\nActiveState=inactive\nJob=3818368\n' ;;
        *) printf 'LoadState=loaded\nActiveState=inactive\nJob=\n' ;;
      esac
    else
      return 99
    fi
  elif [[ "$1" == stop && "$CASE" == stop_failure ]]; then
    return 32
  elif [[ "$1" == stop && "$CASE" == term_stop ]]; then
    kill -TERM $$
  elif [[ "$1" == stop && "$CASE" == stop_stall ]]; then
    command sleep 30
  elif [[ "$1" == start && "$CASE" == restore_stall ]]; then
    command sleep 30
  elif [[ "$1" == start && ( "$CASE" == timer_restore_failure || "$CASE" == double_failure || "$CASE" == both_restore_failure ) ]]; then
    return 37
  fi
}
export -f systemctl
timeout() {
  printf '%s\n' "$3" >> "$TIMEOUT_LOG"
  [[ "$1" == --signal=TERM && "$2" == --kill-after=5s ]] || return 98
  shift 3
  if [[ "$CASE" == query_stall || "$CASE" == stop_stall || "$CASE" == restore_stall ]]; then
    command "$TEST_PYTHON" - "$@" <<'PY'
import os, signal, subprocess, sys
process = subprocess.Popen(["bash", "-c", 'systemctl "$@"', "bash", *sys.argv[2:]], start_new_session=True)
try:
    raise SystemExit(process.wait(timeout=0.15))
except subprocess.TimeoutExpired:
    os.killpg(process.pid, signal.SIGKILL)
    process.wait()
    raise SystemExit(124)
PY
  else
    "$@"
  fi
}
sleep() {
  printf 'wait\n' >> "$CALL_LOG"
  case "$CASE" in timeout) SECONDS=$((SECONDS + 900)) ;; term_wait) kill -TERM $$ ;; int_wait) kill -INT $$ ;; esac
}
backup_publish_start() { printf 'publish_start\n' >> "$CALL_LOG"; [[ "$CASE" != publish_failure ]] || return 41; }
backup_validate_handoff() { printf 'validate\n' >> "$CALL_LOG"; [[ "$CASE" != handoff_failure ]] || return 42; }
backup_core() {
  printf 'core\n' >> "$CALL_LOG"
  if [[ "$CASE" == core_failure || "$CASE" == double_failure ]]; then BACKUP_PHASE=DUMP; return 43; fi
  BACKUP_INTEGRITY_STATUS=PASSED; BACKUP_ENCRYPTION_STATUS=VERIFIED
}
backup_freeze_terminal() { printf 'freeze_%s\n' "$2" >> "$CALL_LOG"; }
backup_publish_terminal() { printf 'terminal\n' >> "$CALL_LOG"; }
compose() {
  printf 'compose_%s\n' "$1" >> "$CALL_LOG"
  [[ "$1" != start || ( "$CASE" != writer_restore_failure && "$CASE" != both_restore_failure ) ]] || return 39
}
run_locked_backup scheduled-backup "$TEST_TARGET"
'''
    calls = tmp_path / "calls"
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=10,
        env={**os.environ, "BACKUP_SCRIPT": str(ROOT / "scripts/cloud-private-backup.sh"),
             "CALL_LOG": str(calls), "TIMEOUT_LOG": str(tmp_path / "timeouts"),
             "SHOW_COUNT": str(tmp_path / "show-count"), "CASE": case,
             "TEST_PYTHON": sys.executable, "TEST_TARGET": str(tmp_path / "target"),
             "TMPDIR": str(tmp_path), "AI_BOX_OPERATOR_LOCK_HELD": "1",
             "AI_BOX_BACKUP_SCHEDULE_CONFIG": str(tmp_path / "schedule.json"),
             "AI_BOX_BACKUP_SCHEDULE_DIGEST": "b" * 64,
             "AI_BOX_TENANT_ID": "synthetic-tenant", "AI_BOX_DEPLOYMENT_ID": "synthetic-deployment",
             "AI_BOX_SOURCE_COMMIT_SHA": "a" * 40, "RESTIC_PASSWORD_FILE": str(tmp_path / "password")})
    return result, calls.read_text().splitlines()


def test_scheduled_nas_deactivating_job_waits_before_publisher215(tmp_path):
    result, calls = _scheduled_nas215(tmp_path, "deactivating")
    assert result.returncode == 0, result.stderr
    assert calls == [
        "check", "show:aibox-nas-smb-sync-drain.timer", "stop:aibox-nas-smb-sync-drain.timer",
        "show:aibox-nas-smb-sync-drain.service", "wait", "show:aibox-nas-smb-sync-drain.service",
        "check", "target", "publish_start", "validate", "compose_stop", "core",
        "freeze_SUCCEEDED", "terminal", "compose_start", "start:aibox-nas-smb-sync-drain.timer",
    ]
    assert not list(tmp_path.glob("aibox-backup-stage.*"))


def test_scheduled_nas_all_systemctl_calls_have_bounded_timeout215(tmp_path):
    result, calls = _scheduled_nas215(tmp_path, "idle")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "timeouts").exists(), "systemctl was called without a command-level bound"
    bounds = (tmp_path / "timeouts").read_text().splitlines()
    assert len(bounds) == sum(call.startswith(("show:", "stop:", "start:")) for call in calls)
    assert all(0 < int(bound[:-1]) <= 30 and bound.endswith("s") for bound in bounds)


@pytest.mark.parametrize("case,expected_rc", [("query_stall", 2), ("stop_stall", 2), ("restore_stall", 124)])
def test_scheduled_nas_blocking_command_timeout_returns_and_cleans_up215(tmp_path, case, expected_rc):
    result, calls = _scheduled_nas215(tmp_path, case)
    assert result.returncode == expected_rc, result.stderr
    assert calls[-1] == "start:aibox-nas-smb-sync-drain.timer"
    assert "AI_BOX_BACKUP:PASS:" not in result.stdout
    if case == "restore_stall":
        assert calls.count("freeze_SUCCEEDED") == calls.count("terminal") == 1
        assert "NAS_TIMER_RESTART_FAILED" in result.stderr
    else:
        assert "publish_start" not in calls and "core" not in calls
    assert not list(tmp_path.glob("aibox-backup-stage.*"))


@pytest.mark.parametrize("case", ["idle", "inactive", "active", "activating", "reloading", "queued", "inactive_busy"])
def test_scheduled_nas_only_publishes_after_confirmed_idle215(tmp_path, case):
    result, calls = _scheduled_nas215(tmp_path, case)
    assert result.returncode == 0, result.stderr
    assert calls.count("publish_start") == calls.count("core") == 1
    service_reads = [i for i, call in enumerate(calls) if call == "show:aibox-nas-smb-sync-drain.service"]
    assert service_reads[-1] < calls.index("publish_start")
    assert calls.count("check") == 2
    assert calls.index("check", calls.index("check") + 1) < calls.index("publish_start")
    if case in {"inactive", "inactive_busy"}:
        assert not any(call.startswith(("stop:", "start:")) for call in calls)
    else:
        assert calls.index("stop:aibox-nas-smb-sync-drain.timer") < service_reads[0]
        assert calls.index("compose_start") < calls.index("start:aibox-nas-smb-sync-drain.timer")
    assert calls.count("wait") == (0 if case in {"idle", "inactive"} else 1)
    assert not any(call.startswith(("enable:", "disable:")) for call in calls)
    assert not list(tmp_path.glob("aibox-backup-stage.*"))


@pytest.mark.parametrize("case,expected_rc", [
    ("timeout", 2), ("unknown", 2), ("failed", 2), ("not_loaded", 2),
    ("missing_job", 2), ("duplicate_job", 2), ("query_failure", 2),
    ("stop_failure", 2), ("config_drift", 2), ("term_stop", 143),
    ("term_wait", 143), ("int_wait", 130),
])
def test_scheduled_nas_pre_publisher_failure_restores_original_timer215(tmp_path, case, expected_rc):
    result, calls = _scheduled_nas215(tmp_path, case)
    assert result.returncode == expected_rc, result.stderr
    assert "publish_start" not in calls and "core" not in calls
    assert "compose_stop" not in calls and "compose_start" not in calls
    assert not any(call.startswith("freeze_") for call in calls) and "terminal" not in calls
    assert calls[-1] == "start:aibox-nas-smb-sync-drain.timer"
    assert "AI_BOX_BACKUP:PASS:" not in result.stdout
    assert not any(call.startswith(("enable:", "disable:")) for call in calls)
    assert not list(tmp_path.glob("aibox-backup-stage.*"))


@pytest.mark.parametrize("case,expected_rc", [
    ("publish_failure", 41), ("handoff_failure", 42), ("core_failure", 43),
    ("writer_restore_failure", 39), ("timer_restore_failure", 37), ("double_failure", 43),
    ("both_restore_failure", 39),
])
def test_scheduled_nas_cleanup_preserves_terminal_and_primary_exit215(tmp_path, case, expected_rc):
    result, calls = _scheduled_nas215(tmp_path, case)
    assert result.returncode == expected_rc, result.stderr
    assert calls[-1] == "start:aibox-nas-smb-sync-drain.timer"
    assert "AI_BOX_BACKUP:PASS:" not in result.stdout
    if case in {"publish_failure", "handoff_failure"}:
        assert "core" not in calls and "compose_start" not in calls and "terminal" not in calls
    else:
        assert calls.index("compose_start") < calls.index("start:aibox-nas-smb-sync-drain.timer")
        assert calls.count("terminal") == 1
        assert calls.count("freeze_FAILED" if case in {"core_failure", "double_failure"} else "freeze_SUCCEEDED") == 1
        assert sum(call.startswith("freeze_") for call in calls) == 1
    if case in {"timer_restore_failure", "double_failure"}:
        assert "NAS_TIMER_RESTART_FAILED" in result.stderr
    assert not any(call.startswith(("enable:", "disable:")) for call in calls)
    assert not list(tmp_path.glob("aibox-backup-stage.*"))


def test_backup_without_restore_sentinel214(tmp_path):
    command = r'''
source "$BACKUP_SCRIPT"
require_private_file() { printf '%s\n' "$1" >> "$CALL_LOG"; }
operator_target() { :; }
read_env_value() { printf 'R1'; }
backup_publish_start() { :; }
backup_validate_handoff() { :; }
backup_core() { BACKUP_INTEGRITY_STATUS=PASSED; BACKUP_ENCRYPTION_STATUS=VERIFIED; }
backup_freeze_terminal() { :; }
backup_publish_terminal() { :; }
compose() { :; }
backup "$TEST_TARGET"
'''
    password = tmp_path / "repository-password"
    calls = tmp_path / "calls"
    environment = {**os.environ, "BACKUP_SCRIPT": str(ROOT / "scripts/cloud-private-backup.sh"),
                   "CALL_LOG": str(calls), "TEST_TARGET": str(tmp_path / "target"),
                   "TMPDIR": str(tmp_path), "AI_BOX_TENANT_ID": "synthetic-tenant",
                   "AI_BOX_DEPLOYMENT_ID": "synthetic-deployment", "AI_BOX_SOURCE_COMMIT_SHA": "a" * 40,
                   "RESTIC_PASSWORD_FILE": str(password)}
    environment.pop("AI_BOX_RESTORE_SENTINEL_PROBE_FILE", None)
    result = subprocess.run(["bash", "-c", command], env=environment, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert calls.read_text().splitlines() == [str(password)]
    assert "AI_BOX_BACKUP:PASS:" in result.stdout
    assert not list(tmp_path.glob("aibox-backup-stage.*"))


def test_restore_test_still_requires_sentinel_before_any_execution214(tmp_path):
    command = r'''
source "$BACKUP_SCRIPT"
require_private_file() { printf 'UNEXPECTED_PRIVATE\n' >> "$CALL_LOG"; }
operator_target() { printf 'UNEXPECTED_TARGET\n' >> "$CALL_LOG"; }
docker() { printf 'UNEXPECTED_DOCKER\n' >> "$CALL_LOG"; }
restore_test "$TEST_TARGET" 11111111-1111-4111-8111-111111111111
'''
    calls = tmp_path / "calls"
    environment = {**os.environ, "BACKUP_SCRIPT": str(ROOT / "scripts/cloud-private-backup.sh"),
                   "CALL_LOG": str(calls), "TEST_TARGET": str(tmp_path / "target"),
                   "RESTIC_PASSWORD_FILE": str(tmp_path / "password"), "TMPDIR": str(tmp_path)}
    environment.pop("AI_BOX_RESTORE_SENTINEL_PROBE_FILE", None)
    result = subprocess.run(["bash", "-c", command], env=environment, capture_output=True, text=True)
    assert result.returncode == 2
    assert "RESTORE_SENTINEL_PROBE_FILE_MISSING" in result.stderr
    assert not calls.exists() and not list(tmp_path.glob("aibox-restore-test.*"))


@pytest.mark.parametrize("check_succeeds", [True, False])
def test_scheduled_branch_checks_config_under_lock_before_publisher214(tmp_path, check_succeeds):
    command = r'''
source "$BACKUP_SCRIPT"
require_source_environment() { :; }
require_source_compose_state_root() { :; }
require_private_file() { :; }
operator_target() { :; }
read_env_value() { printf 'R1'; }
python3() {
  if [[ "$1" == */cloud_private_backup_schedule.py ]]; then
    printf 'check\n' >> "$CALL_LOG"
    printf '%s\n' "$@" > "$CHECK_ARGV_LOG"
    [[ "$CHECK_SUCCEEDS" == 1 ]] || return 33
  else
    command "$TEST_PYTHON" "$@"
  fi
}
backup_publish_start() { printf 'publish_start\n' >> "$CALL_LOG"; }
backup_validate_handoff() { :; }
backup_core() { BACKUP_INTEGRITY_STATUS=PASSED; BACKUP_ENCRYPTION_STATUS=VERIFIED; }
backup_freeze_terminal() { :; }
backup_publish_terminal() { :; }
compose() { printf '%s\n' "$1" >> "$CALL_LOG"; }
systemctl() { printf 'LoadState=loaded\nActiveState=inactive\nJob=\n'; }
timeout() { shift 3; "$@"; }
run_locked_backup scheduled-backup "$TEST_TARGET"
'''
    calls, check_argv = tmp_path / "calls", tmp_path / "check-argv"
    config_path = tmp_path / "schedule.json"
    digest = "b" * 64
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True,
        env={**os.environ, "BACKUP_SCRIPT": str(ROOT / "scripts/cloud-private-backup.sh"),
            "CALL_LOG": str(calls), "CHECK_ARGV_LOG": str(check_argv),
            "CHECK_SUCCEEDS": "1" if check_succeeds else "0", "TEST_PYTHON": sys.executable,
            "TEST_TARGET": str(tmp_path / "target"), "TMPDIR": str(tmp_path),
            "AI_BOX_OPERATOR_LOCK_HELD": "1", "AI_BOX_BACKUP_SCHEDULE_CONFIG": str(config_path),
            "AI_BOX_BACKUP_SCHEDULE_DIGEST": digest,
            "AI_BOX_TENANT_ID": "synthetic-tenant", "AI_BOX_DEPLOYMENT_ID": "synthetic-deployment",
            "AI_BOX_SOURCE_COMMIT_SHA": "a" * 40, "RESTIC_PASSWORD_FILE": str(tmp_path / "password")})
    if check_succeeds:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
    assert calls.read_text().splitlines() == (["check", "check", "publish_start", "stop", "start"] if check_succeeds else ["check"])
    assert str(config_path) in check_argv.read_text().splitlines()
    assert digest in check_argv.read_text().splitlines()
    assert not list(tmp_path.glob("aibox-backup-stage.*"))


def test_compose_uses_exact_overlay_argument_array214(tmp_path):
    overlays = [tmp_path / "one.yaml", tmp_path / "two.yaml"]
    for overlay in overlays:
        overlay.write_text("services: {}", encoding="utf-8")
    log = tmp_path / "argv"
    result = subprocess.run(["bash", "-c", r'''
source "$BACKUP_SCRIPT"
POSTGRES_SOCKET_DIR=/test-socket
RESTIC_IMAGE=restic-test
docker() { printf '%s\n' "$@" > "$CALL_LOG"; }
compose config --quiet
'''], env={**os.environ, "BACKUP_SCRIPT": str(ROOT / "scripts/cloud-private-backup.sh"),
           "CALL_LOG": str(log), "AI_BOX_BACKUP_COMPOSE_OVERLAYS": "\n".join(map(str, overlays))},
           capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    args = log.read_text().splitlines()
    assert args.count("-f") == 3
    assert args[-6:] == ["-f", str(overlays[0]), "-f", str(overlays[1]), "config", "--quiet"]


@pytest.mark.parametrize("case,expected_rc,expected", [
    ("start_fail", 11, ["publish_start"]),
    ("handoff_fail", 12, ["publish_start", "validate"]),
    ("dump_fail", 21, ["publish_start", "validate", "stop", "core", "freeze_FAILED_DUMP_FAILED_PENDING_PENDING", "publish_terminal", "start"]),
    ("integrity_fail", 22, ["publish_start", "validate", "stop", "core", "freeze_FAILED_INTEGRITY_FAILED_FAILED_PENDING", "publish_terminal", "start"]),
    ("publish_fail", 23, ["publish_start", "validate", "stop", "core", "freeze_SUCCEEDED_none_PASSED_VERIFIED", "publish_terminal", "start"]),
    ("freeze_fail", 25, ["publish_start", "validate", "stop", "core", "freeze_SUCCEEDED_none_PASSED_VERIFIED", "start"]),
    ("restart_fail", 24, ["publish_start", "validate", "stop", "core", "freeze_SUCCEEDED_none_PASSED_VERIFIED", "publish_terminal", "start"]),
    ("signal", 143, ["publish_start", "validate", "stop", "core", "freeze_SUCCEEDED_none_PASSED_VERIFIED", "publish_terminal", "start"]),
    ("success", 0, ["publish_start", "validate", "stop", "core", "freeze_SUCCEEDED_none_PASSED_VERIFIED", "publish_terminal", "start"]),
])
def test_backup_shell_failure_boundary202(tmp_path, case, expected_rc, expected):
    command = r'''
source "$BACKUP_SCRIPT"
require_private_file() { :; }
operator_target() { :; }
read_env_value() { printf 'R1'; }
backup_publish_start() {
  printf 'publish_start\n' >> "$CALL_LOG"
  [[ "$CASE" != start_fail ]] || return 11
}
backup_validate_handoff() {
  printf 'validate\n' >> "$CALL_LOG"
  [[ "$CASE" != handoff_fail ]] || return 12
}
backup_freeze_terminal() {
  printf 'freeze_%s_%s_%s_%s\n' "$2" "${3:-none}" "$BACKUP_INTEGRITY_STATUS" "$BACKUP_ENCRYPTION_STATUS" >> "$CALL_LOG"
  [[ "$CASE" != freeze_fail ]] || return 25
  [[ ! -f "$FROZEN_LOG" ]] || return 99
  printf '%s' "$2" > "$FROZEN_LOG"
}
backup_publish_terminal() {
  printf 'publish_terminal\n' >> "$CALL_LOG"
  [[ "$CASE" != publish_fail ]] || return 23
  if [[ "$CASE" == signal ]]; then kill -TERM $$; fi
}
backup_core() {
  printf 'core\n' >> "$CALL_LOG"
  BACKUP_PHASE=DUMP
  [[ "$CASE" != dump_fail ]] || return 21
  BACKUP_PHASE=INTEGRITY
  BACKUP_INTEGRITY_STATUS=FAILED
  [[ "$CASE" != integrity_fail ]] || return 22
  BACKUP_INTEGRITY_STATUS=PASSED
  BACKUP_ENCRYPTION_STATUS=VERIFIED
}
compose() {
  printf '%s\n' "$1" >> "$CALL_LOG"
  [[ "$1" != start || "$CASE" != restart_fail ]] || return 24
  [[ "$1" == stop || "$1" == start ]] || return 98
}
backup "$TEST_TARGET"
'''
    calls = tmp_path / "calls"
    frozen = tmp_path / "frozen"
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True,
        env={**os.environ, "BACKUP_SCRIPT": str(ROOT / "scripts/cloud-private-backup.sh"),
            "CASE": case, "CALL_LOG": str(calls), "FROZEN_LOG": str(frozen),
            "TEST_TARGET": str(tmp_path / "target"), "TMPDIR": str(tmp_path),
            "AI_BOX_TENANT_ID": "synthetic-tenant", "AI_BOX_DEPLOYMENT_ID": "synthetic-deployment",
            "AI_BOX_SOURCE_COMMIT_SHA": "a" * 40, "RESTIC_PASSWORD_FILE": str(tmp_path / "password"),
            "AI_BOX_RESTORE_SENTINEL_PROBE_FILE": str(tmp_path / "probe")})
    assert result.returncode == expected_rc, result.stderr
    assert calls.read_text().splitlines() == expected
    assert not list(tmp_path.glob("aibox-backup-stage.*"))
    if case in {"start_fail", "handoff_fail", "freeze_fail"}:
        assert not frozen.exists()
    elif case in {"dump_fail", "integrity_fail"}:
        assert frozen.read_bytes() == b"FAILED"
    else:
        assert frozen.read_bytes() == b"SUCCEEDED"


def test_backup_terminal_replay_never_calls_core202(tmp_path):
    command = r'''
source "$BACKUP_SCRIPT"
backup_publish_terminal() { printf 'publish\n' >> "$CALL_LOG"; }
backup_core() { printf 'UNEXPECTED_CORE\n' >> "$CALL_LOG"; return 99; }
backup_freeze_terminal() { printf 'UNEXPECTED_FREEZE\n' >> "$CALL_LOG"; return 99; }
backup_replay_terminal 11111111-1111-4111-8111-111111111111
'''
    calls = tmp_path / "calls"
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True,
        env={**os.environ, "BACKUP_SCRIPT": str(ROOT / "scripts/cloud-private-backup.sh"), "CALL_LOG": str(calls)})
    assert result.returncode == 0, result.stderr
    assert calls.read_text().splitlines() == ["publish"]


def test_backup_runtime_uses_gateway_and_fixed_custody_paths202(tmp_path):
    command = r'''
source "$BACKUP_SCRIPT"
require_root_private_file() { printf 'private=%s\n' "$1" >> "$CALL_LOG"; }
compose() { printf '%s\n' "$@" >> "$CALL_LOG"; }
backup_publish_start 11111111-1111-4111-8111-111111111111
backup_validate_handoff 11111111-1111-4111-8111-111111111111
'''
    calls = tmp_path / "calls"
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True,
        env={**os.environ, "BACKUP_SCRIPT": str(ROOT / "scripts/cloud-private-backup.sh"), "CALL_LOG": str(calls)})
    assert result.returncode == 0, result.stderr
    args = calls.read_text().splitlines()
    assert args.count("private=/etc/ai-box/backup-expected-scope.json") == 2
    assert args.count("PYTHONPATH=/app") == 2
    assert args.count("/etc/ai-box/backup-expected-scope.json:/etc/ai-box/backup-expected-scope.json:ro") == 2
    assert args.count("/var/lib/aibox/recovery-results/backup-runs:/var/lib/aibox/recovery-results/backup-runs:rw") == 2
    assert args.count("--no-deps") == 2 and args.count("--user") == 2
    assert args.count("aibox-api") == 2 and args.count("python") == 2
    assert "/operator/backup_run_publisher.py" in args and "/operator/backup_restore_operator.py" in args


def terminal_observations201():
    return dict(status="SUCCEEDED", size_bytes=123, restore_point_id="b" * 64,
                integrity_check_status="PASSED", encryption_status="VERIFIED",
                error_class=None, error_code=None)


def test_terminal_inherits_start_and_reuses_exact_bytes201(handoff_operator, monkeypatch):
    operator, root, _, run_id, start = handoff_operator
    assert hasattr(operator, "freeze_backup_run_terminal"), "terminal freeze missing"
    monkeypatch.setenv("AI_BOX_SOURCE_COMMIT_SHA", "c" * 40)
    monkeypatch.setenv("APP_VERSION", "R2")
    value = operator.freeze_backup_run_terminal(run_id, terminal_observations201(), expected_uid=os.geteuid())
    for key in ("fact_schema_version", "backup_run_id", "tenant_id", "deployment_id", "target_id",
                "started_at", "backup_type", "source_commit_sha", "release"):
        assert value[key] == start[key]
    path = root / f"{run_id}.terminal.json"
    raw = path.read_bytes()
    inode = path.stat().st_ino
    assert path.stat().st_mode & 0o777 == 0o600
    assert raw == operator.canonical_json_bytes(value)
    monkeypatch.setattr(operator, "canonical_utc_now", lambda: "2099-01-01T00:00:00Z")
    assert operator.freeze_backup_run_terminal(run_id, terminal_observations201(), expected_uid=os.geteuid()) == value
    assert path.read_bytes() == raw and path.stat().st_ino == inode
    assert not list(root.glob("*.pending"))


def test_terminal_cli_outputs_only_safe_summary201(handoff_operator, monkeypatch, capsys):
    operator, _, _, run_id, _ = handoff_operator
    assert "freeze-run-terminal" in operator.parser().format_help(), "terminal CLI missing"
    real_freeze = operator.freeze_backup_run_terminal
    monkeypatch.setattr(operator, "freeze_backup_run_terminal",
                        lambda run, observed: real_freeze(run, observed, expected_uid=os.geteuid()))
    monkeypatch.setattr("sys.argv", ["operator", "freeze-run-terminal", "--run-id", run_id,
        "--status", "SUCCEEDED", "--size-bytes", "123", "--restore-point-id", "b" * 64,
        "--integrity-check-status", "PASSED", "--encryption-status", "VERIFIED"])
    assert operator.main() == 0
    assert capsys.readouterr().out.strip() == operator.canonical_json_bytes(
        {"backup_run_id": run_id, "status": "SUCCEEDED"}).decode()
    for option in ("--result-path", "--tenant-id", "--finished-at", "--source-commit-sha"):
        with pytest.raises(SystemExit):
            operator.parser().parse_args(["freeze-run-terminal", "--run-id", run_id,
                "--status", "FAILED", "--integrity-check-status", "PENDING",
                "--encryption-status", "PENDING", option, "override"])


def test_terminal_fsync_failure_leaves_no_partial_result201(handoff_operator, monkeypatch):
    operator, root, _, run_id, _ = handoff_operator
    def fail_fsync(_fd):
        raise OSError("synthetic failure")
    monkeypatch.setattr(operator.os, "fsync", fail_fsync)
    with pytest.raises(operator.OperatorContractError):
        operator.freeze_backup_run_terminal(run_id, terminal_observations201(), expected_uid=os.geteuid())
    assert not (root / f"{run_id}.terminal.json").exists()
    assert not list(root.glob("*.pending"))


def test_terminal_rejects_non0600_existing_custody201(handoff_operator):
    operator, root, _, run_id, _ = handoff_operator
    operator.freeze_backup_run_terminal(run_id, terminal_observations201(), expected_uid=os.geteuid())
    path = root / f"{run_id}.terminal.json"
    raw = path.read_bytes()
    path.chmod(0o400)
    with pytest.raises(operator.OperatorContractError):
        operator.freeze_backup_run_terminal(run_id, terminal_observations201(), expected_uid=os.geteuid())
    assert path.read_bytes() == raw


def test_terminal_uses_existing_validator_without_database_calls201(handoff_operator, monkeypatch):
    from app import backup_run_service
    operator, _, _, run_id, _ = handoff_operator
    original = backup_run_service.validate_terminal_fact
    validated = []
    def validate(raw):
        validated.append(raw)
        return original(raw)
    def forbidden(*args, **kwargs):
        pytest.fail("terminal freeze must not publish or query DB")
    monkeypatch.setattr(backup_run_service, "validate_terminal_fact", validate)
    monkeypatch.setattr(backup_run_service, "start_run", forbidden)
    monkeypatch.setattr(backup_run_service, "publish_terminal", forbidden)
    value = operator.freeze_backup_run_terminal(run_id, terminal_observations201(), expected_uid=os.geteuid())
    assert validated == [operator.canonical_json_bytes(value)]


@pytest.mark.parametrize("code,error_class,integrity", [
    ("DUMP_FAILED", "EXECUTION", "PENDING"), ("SNAPSHOT_FAILED", "EXECUTION", "PENDING"),
    ("OPERATOR_FAILED", "EXECUTION", "PENDING"), ("INTEGRITY_FAILED", "INTEGRITY", "FAILED"),
    ("INTERRUPTED", "INTERRUPTED", "PENDING"),
])
def test_terminal_failed_safe_observations201(handoff_operator, code, error_class, integrity):
    operator, root, _, run_id, _ = handoff_operator
    assert hasattr(operator, "freeze_backup_run_terminal"), "terminal freeze missing"
    observed = dict(status="FAILED", size_bytes=None, restore_point_id=None,
                    integrity_check_status=integrity, encryption_status="PENDING",
                    error_class=error_class, error_code=code)
    value = operator.freeze_backup_run_terminal(run_id, observed, expected_uid=os.geteuid())
    assert all(value[k] == v for k, v in observed.items())
    assert json.loads((root / f"{run_id}.terminal.json").read_bytes()) == value


@pytest.mark.parametrize("field,value", [("size_bytes", True), ("restore_point_id", None),
    ("integrity_check_status", "PENDING"), ("error_code", "raw error"), ("tenant_id", "override")])
def test_invalid_terminal_rejected_before_file201(handoff_operator, field, value):
    operator, root, _, run_id, _ = handoff_operator
    assert hasattr(operator, "freeze_backup_run_terminal"), "terminal freeze missing"
    observed = terminal_observations201()
    observed[field] = value
    with pytest.raises(operator.OperatorContractError):
        operator.freeze_backup_run_terminal(run_id, observed, expected_uid=os.geteuid())
    assert not (root / f"{run_id}.terminal.json").exists()
    assert not list(root.glob("*.pending"))


def test_terminal_never_overwrites_different_existing_result201(handoff_operator):
    operator, root, _, run_id, _ = handoff_operator
    assert hasattr(operator, "freeze_backup_run_terminal"), "terminal freeze missing"
    operator.freeze_backup_run_terminal(run_id, terminal_observations201(), expected_uid=os.geteuid())
    path = root / f"{run_id}.terminal.json"
    original = path.read_bytes()
    observed = {**terminal_observations201(), "size_bytes": 999}
    with pytest.raises(operator.OperatorContractError):
        operator.freeze_backup_run_terminal(run_id, observed, expected_uid=os.geteuid())
    assert path.read_bytes() == original


@pytest.mark.parametrize("mutation", ["missing", "tampered", "symlink"])
def test_terminal_rejects_bad_start_no_file201(handoff_operator, mutation):
    operator, root, scope_path, run_id, start = handoff_operator
    assert hasattr(operator, "freeze_backup_run_terminal"), "terminal freeze missing"
    path = root / f"{run_id}.start.json"
    if mutation == "missing":
        path.unlink()
    elif mutation == "symlink":
        path.unlink()
        path.symlink_to(scope_path)
    else:
        path.write_bytes(operator.canonical_json_bytes({**start, "release": None}))
    with pytest.raises(operator.OperatorContractError):
        operator.freeze_backup_run_terminal(run_id, terminal_observations201(), expected_uid=os.geteuid())
    assert not (root / f"{run_id}.terminal.json").exists()


@pytest.fixture
def handoff_operator(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("backup_operator200", ROOT / "scripts/backup_restore_operator.py")
    operator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(operator)
    run_id = "11111111-1111-4111-8111-111111111111"
    scope = {"tenant_id": "22222222-2222-4222-8222-222222222222",
             "deployment_id": "33333333-3333-4333-8333-333333333333",
             "target_id": "44444444-4444-4444-8444-444444444444"}
    handoff = {"handoff_schema_version": 1, "fact_schema_version": 1,
               "backup_run_id": run_id, **scope,
               "started_at": "2026-10-03T01:02:03.123456Z",
               "backup_type": "AUTHORITATIVE", "source_commit_sha": "a" * 40,
               "release": "R1", "status": "RUNNING"}
    root = tmp_path / "runs"
    root.mkdir(mode=0o700)
    scope_path = tmp_path / "scope.json"
    for path, payload in ((scope_path, scope), (root / f"{run_id}.start.json", handoff)):
        path.write_bytes(operator.canonical_json_bytes(payload))
        path.chmod(0o600)
    monkeypatch.setattr(operator, "BACKUP_RUN_ROOT", root, raising=False)
    monkeypatch.setattr(operator, "BACKUP_EXPECTED_SCOPE", scope_path, raising=False)
    return operator, root, scope_path, run_id, handoff


def test_operator_consumes_frozen_start_not_environment200(handoff_operator, monkeypatch):
    operator, _, _, run_id, handoff = handoff_operator
    monkeypatch.setenv("AI_BOX_SOURCE_COMMIT_SHA", "b" * 40)
    monkeypatch.setenv("APP_VERSION", "R2")
    assert hasattr(operator, "read_backup_run_handoff"), "operator cannot consume committed handoff"
    assert operator.read_backup_run_handoff(run_id, expected_uid=os.geteuid()) == handoff


@pytest.mark.parametrize("mutation", ["scope", "mode", "root-mode", "symlink", "extra", "timestamp", "sha", "version", "run-id"])
def test_operator_rejects_invalid_handoff_before_core200(handoff_operator, mutation):
    operator, root, scope_path, run_id, handoff = handoff_operator
    path = root / f"{run_id}.start.json"
    if mutation == "scope":
        handoff["target_id"] = "55555555-5555-4555-8555-555555555555"
    elif mutation == "mode":
        path.chmod(0o644)
    elif mutation == "root-mode":
        root.chmod(0o755)
    elif mutation == "symlink":
        path.unlink()
        path.symlink_to(scope_path)
    elif mutation == "extra":
        handoff["unexpected"] = True
    elif mutation == "timestamp":
        handoff["started_at"] = "2026-10-03T01:02:03+00:00"
    elif mutation == "sha":
        handoff["source_commit_sha"] = "a" * 64
    elif mutation == "version":
        handoff["handoff_schema_version"] = True
    else:
        handoff["backup_run_id"] = "55555555-5555-4555-8555-555555555555"
    if mutation not in {"mode", "root-mode", "symlink"}:
        path.write_bytes(operator.canonical_json_bytes(handoff))
    assert hasattr(operator, "read_backup_run_handoff"), "missing closed handoff validation"
    with pytest.raises(operator.OperatorContractError):
        operator.read_backup_run_handoff(run_id, expected_uid=os.geteuid())


def test_operator_handoff_cli_exposes_only_run_and_status200(handoff_operator, monkeypatch, capsys):
    operator, _, _, run_id, handoff = handoff_operator
    real_read = getattr(operator, "read_backup_run_handoff", None)
    assert real_read is not None
    monkeypatch.setattr(operator, "read_backup_run_handoff", lambda value: real_read(value, expected_uid=os.geteuid()))
    monkeypatch.setattr("sys.argv", ["operator", "validate-run-handoff", "--run-id", run_id])
    assert operator.main() == 0
    output = capsys.readouterr().out
    assert output.strip() == operator.canonical_json_bytes({"backup_run_id": run_id, "status": "RUNNING"}).decode()
    assert handoff["started_at"] not in output
    assert handoff["tenant_id"] not in output


def test_operator_cli_rejects_handoff_scope_or_path_override200(handoff_operator):
    operator, _, _, run_id, _ = handoff_operator
    assert "validate-run-handoff" in operator.parser().format_help()
    for option in ("--handoff-path", "--tenant-id", "--started-at", "--source-commit-sha"):
        with pytest.raises(SystemExit) as exc:
            operator.parser().parse_args(["validate-run-handoff", "--run-id", run_id, option, "untrusted"])
        assert exc.value.code == 2


def test_operator_rejects_wrong_owner_and_scope_symlink200(handoff_operator):
    operator, _, scope_path, run_id, _ = handoff_operator
    with pytest.raises(operator.OperatorContractError):
        operator.read_backup_run_handoff(run_id, expected_uid=os.geteuid() + 1)
    real_scope = scope_path.with_name("real-scope.json")
    scope_path.rename(real_scope)
    scope_path.symlink_to(real_scope)
    with pytest.raises(operator.OperatorContractError):
        operator.read_backup_run_handoff(run_id, expected_uid=os.geteuid())


def test_partial_stop_failure_still_attempts_restart198(tmp_path):
    script = ROOT / "scripts" / "cloud-private-backup.sh"
    command = r'''
source "$BACKUP_SCRIPT"
require_private_file() { :; }
operator_target() { :; }
read_env_value() { printf 'test-release'; }
backup_publish_start() { :; }
backup_validate_handoff() { :; }
compose() {
  printf '%s\n' "$1" >> "$CALL_LOG"
  case "$1" in
    stop) return 17 ;;
    start) return 0 ;;
    *) printf 'UNEXPECTED_CORE\n' >> "$CALL_LOG"; return 99 ;;
  esac
}
backup "$TEST_TARGET"
'''
    calls = tmp_path / "calls"
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True,
        env={**os.environ, "BACKUP_SCRIPT": str(script), "CALL_LOG": str(calls),
            "TEST_TARGET": str(tmp_path / "target"), "TMPDIR": str(tmp_path),
            "AI_BOX_TENANT_ID": "synthetic-tenant", "AI_BOX_DEPLOYMENT_ID": "synthetic-deployment",
            "AI_BOX_SOURCE_COMMIT_SHA": "a" * 40,
            "RESTIC_PASSWORD_FILE": str(tmp_path / "synthetic-password"),
            "AI_BOX_RESTORE_SENTINEL_PROBE_FILE": str(tmp_path / "synthetic-probe")})
    assert result.returncode == 17
    assert calls.read_text().splitlines() == ["stop", "start"]
    assert list(tmp_path.glob("aibox-backup-stage.*")) == []
