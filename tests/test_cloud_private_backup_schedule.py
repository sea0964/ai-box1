"""Auto-entrypoint local contracts, not live restic/systemd acceptance."""
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/cloud_private_backup_schedule.py"


def module():
    assert SCRIPT.exists(), "automatic backup entrypoint missing"
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        spec = importlib.util.spec_from_file_location("backup_schedule214", SCRIPT)
        result = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(result)
        return result
    finally:
        sys.path.pop(0)


def write_private(path, value):
    path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    path.chmod(0o600)


@pytest.fixture
def configured(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        from backup_restore_operator import init_target
        target = tmp_path / "target"
        marker = init_target(target, [ROOT])
    finally:
        sys.path.pop(0)
    env = tmp_path / "deployment.env"
    password = tmp_path / "repository-password"
    for file in (env, password):
        file.write_text("test-only-reference", encoding="utf-8")
        file.chmod(0o600)
    state = tmp_path / "state"
    state.mkdir()
    scope = dict(tenant_id="11111111-1111-4111-8111-111111111111",
                 deployment_id="22222222-2222-4222-8222-222222222222", target_id=marker["target_id"])
    scope_file = tmp_path / "expected-scope.json"
    write_private(scope_file, scope)
    config = dict(format="AI_BOX_BACKUP_SCHEDULE", version=1, **scope,
                  deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE", source_commit_sha="a" * 40,
                  source_root=str(ROOT), env_file=str(env), state_root=str(state), target=str(target),
                  password_file=str(password), compose_project_name="aibox-test")
    path = tmp_path / "schedule.json"
    write_private(path, config)
    return path, config, scope_file


def load(api, configured):
    path, _, scope_file = configured
    return api.load_config(path, expected_uid=os.geteuid(), scope_file=scope_file)


def systemctl_result(argv, rc):
    """Explicit ActiveState payload for command doubles, not is-active truth."""
    if argv[1] == "show":
        return subprocess.CompletedProcess(argv, 0, "active\n" if rc == 0 else "inactive\n")
    return subprocess.CompletedProcess(argv, rc)


def test_default_and_adjustable_interval(configured):
    api = module()
    settings = load(api, configured)
    assert settings["interval_seconds"] == 86400 and settings["enabled"] is True
    path, config, _ = configured
    write_private(path, {**config, "interval_seconds": 172800, "enabled": False})
    assert load(api, configured)["interval_seconds"] == 172800
    assert load(api, configured)["enabled"] is False


@pytest.mark.parametrize("change", [{"interval_seconds": True}, {"interval_seconds": 0},
    {"interval_seconds": -1}, {"interval_seconds": "86400"}, {"enabled": 1}, {"version": True}, {"unexpected": "value"},
    {"deployment_mode": "SAAS"}, {"source_commit_sha": "bad"}, {"compose_project_name": "x;echo"},
    {"tenant_id": "33333333-3333-4333-8333-333333333333"}])
def test_invalid_config_rejected_before_any_execution(configured, change):
    api = module()
    path, config, _ = configured
    write_private(path, {**config, **change})
    with pytest.raises(api.ScheduleError):
        load(api, configured)


@pytest.mark.parametrize("field", ["tenant_id", "deployment_id", "target_id"])
def test_malformed_uuid_rejected_even_when_fixed_scope_agrees(configured, field):
    api = module()
    path, config, scope_file = configured
    scope = json.loads(scope_file.read_text())
    scope[field] = config[field] = "not-a-uuid"
    write_private(scope_file, scope)
    write_private(path, config)
    with pytest.raises(api.ScheduleError):
        load(api, configured)


def test_missing_overlay_rejected_before_execution(configured, tmp_path, monkeypatch):
    api = module()
    path, config, _ = configured
    write_private(path, {**config, "compose_overlays": [str(tmp_path / "missing.yaml")]})
    monkeypatch.setattr(api.os, "execve", lambda *_args: pytest.fail("invalid overlay executed"))
    with pytest.raises(api.ScheduleError):
        load(api, configured)


def test_group_and_world_writable_overlay_rejected(configured, tmp_path):
    api = module()
    path, config, _ = configured
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text("services: {}", encoding="utf-8")
    overlay.chmod(0o666)
    write_private(path, {**config, "compose_overlays": [str(overlay)]})
    with pytest.raises(api.ScheduleError):
        load(api, configured)


def test_target_marker_must_equal_fixed_scope(configured):
    api = module()
    path, config, scope_file = configured
    marker_path = Path(config["target"]) / ".aibox-customer-backup-target.json"
    marker = json.loads(marker_path.read_text())
    write_private(marker_path, {**marker, "target_id": "33333333-3333-4333-8333-333333333333"})
    with pytest.raises(api.ScheduleError):
        load(api, configured)


@pytest.mark.parametrize("mutation", ["mode", "symlink", "duplicate", "noncanonical"])
def test_config_custody_and_closed_json(configured, mutation):
    api = module()
    path, config, _ = configured
    if mutation == "mode":
        path.chmod(0o644)
    elif mutation == "symlink":
        actual = path.with_suffix(".actual")
        path.rename(actual)
        path.symlink_to(actual)
    elif mutation == "duplicate":
        path.write_text('{"enabled":true,"enabled":false}', encoding="utf-8")
    else:
        config["env_file"] = str(Path(config["env_file"]).parent / ".." / Path(config["env_file"]).parent.name / "deployment.env")
        write_private(path, config)
    with pytest.raises(api.ScheduleError):
        load(api, configured)


def test_render_exact_timer_and_no_false_catchup(configured):
    api = module()
    path, config, _ = configured
    write_private(path, {**config, "interval_seconds": 7200})
    units = api.render_units(path, load(api, configured))
    timer = units["aibox-authoritative-backup.timer"]
    service = units["aibox-authoritative-backup.service"]
    assert "OnUnitInactiveSec=7200s" in timer and "OnBootSec=5min" in timer
    assert "Persistent=false" in timer and "@" not in timer
    assert f"--config {path}" in service and str(SCRIPT) in service
    assert "UMask=0077" in service and "KillMode=process" in service
    assert "TimeoutStartSec=infinity" in service and "TimeoutStopSec=infinity" in service


def test_run_disabled_has_zero_exec_and_enabled_uses_fixed_environment(configured, monkeypatch):
    api = module()
    path, config, _ = configured
    calls = []
    monkeypatch.setattr(api, "load_config", lambda *_args, **_kw: load(real_api, configured))
    real_api = module()
    monkeypatch.setenv("AI_BOX_RESTORE_SENTINEL_PROBE_FILE", "/unexpected")
    monkeypatch.setenv("AI_BOX_OPERATOR_LOCK_HELD", "1")
    monkeypatch.setenv("COMPOSE_FILE", "/unexpected")
    monkeypatch.setattr(api.os, "execve", lambda *args: calls.append(args))
    write_private(path, {**config, "enabled": False})
    assert api.run_schedule(path) == 0 and calls == []
    write_private(path, config)
    api.run_schedule(path)
    executable, argv, environment = calls[0]
    assert executable == "/bin/bash"
    assert argv == ["/bin/bash", str(ROOT / "scripts/cloud-private-backup.sh"), "scheduled-backup", config["target"]]
    assert environment["AI_BOX_TENANT_ID"] == config["tenant_id"]
    assert environment["AI_BOX_BACKUP_SCHEDULE_DIGEST"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert environment["RESTIC_PASSWORD_FILE"] == config["password_file"]
    assert not {"AI_BOX_RESTORE_SENTINEL_PROBE_FILE", "AI_BOX_OPERATOR_LOCK_HELD", "COMPOSE_FILE"} & environment.keys()


def test_config_digest_is_checked_after_lock(configured):
    api = module()
    path, config, _ = configured
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert api.check_config(path, digest, expected_uid=os.geteuid(), scope_file=configured[2]) == 0
    write_private(path, {**config, "interval_seconds": 3600})
    with pytest.raises(api.ScheduleError):
        api.check_config(path, digest, expected_uid=os.geteuid(), scope_file=configured[2])


def test_fixed_scope_is_checked_again_with_unchanged_config_digest(configured):
    api = module()
    path, _, scope_file = configured
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert api.check_config(path, digest, expected_uid=os.geteuid(), scope_file=scope_file) == 0
    scope = json.loads(scope_file.read_text())
    write_private(scope_file, {**scope, "tenant_id": "33333333-3333-4333-8333-333333333333"})
    with pytest.raises(api.ScheduleError):
        api.check_config(path, digest, expected_uid=os.geteuid(), scope_file=scope_file)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest


def test_check_cli_rejects_changed_execution_environment(configured, monkeypatch, capsys):
    api, real_api = module(), module()
    path, _, _ = configured
    settings = load(real_api, configured)
    monkeypatch.setattr(api, "load_config", lambda *_args, **_kw: load(real_api, configured))
    for key, value in api.execution_environment(path, settings).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("AI_BOX_PREPROD_COMPOSE_PROJECT_NAME", "wrong-project")
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "check", "--config", str(path),
        "--digest", settings["_config_digest"], "--target", settings["target"]])
    assert api.main() == 2
    assert "SCHEDULE_EXECUTION_CONTEXT_CHANGED" in capsys.readouterr().err


def test_install_refuses_backup_started_while_timer_is_stopped(configured, tmp_path, monkeypatch):
    api = module()
    unit_root = tmp_path / "units"
    unit_root.mkdir()
    probes = 0
    def command(argv, **_kwargs):
        nonlocal probes
        if argv[1] == "show" and argv[-1].endswith(".service"):
            probes += 1
            rc = 3 if probes == 1 else 0
        else:
            rc = 0
        return systemctl_result(argv, rc)
    monkeypatch.setattr(api.subprocess, "run", command)
    with pytest.raises(api.ScheduleError):
        api.install_units(configured[0], load(api, configured), unit_root=unit_root)
    assert list(unit_root.iterdir()) == []


def test_failed_first_install_write_leaves_no_partial_unit(configured, tmp_path, monkeypatch):
    api = module()
    unit_root = tmp_path / "units"
    unit_root.mkdir()
    original = api.atomic_unit
    injected = False
    def write(path, data, mode):
        nonlocal injected
        if path.name.endswith(".timer") and not injected:
            injected = True
            raise OSError("test-only-write-failure")
        return original(path, data, mode)
    monkeypatch.setattr(api, "atomic_unit", write)
    monkeypatch.setattr(api.subprocess, "run", lambda argv, **_kw:
        systemctl_result(argv, 3 if argv[1] in {"show", "is-active", "is-enabled"} else 0))
    with pytest.raises(api.ScheduleError, match="INSTALL_FAILED_ROLLED_BACK"):
        api.install_units(configured[0], load(api, configured), unit_root=unit_root)
    assert list(unit_root.iterdir()) == []


@pytest.mark.parametrize("enabled, fail_start", [(True, False), (False, False), (True, True)])
def test_first_install_with_realistic_absent_unit_semantics(configured, tmp_path, monkeypatch, enabled, fail_start):
    api = module()
    path, config, _ = configured
    write_private(path, {**config, "enabled": enabled})
    unit_root = tmp_path / "units"
    unit_root.mkdir()
    loaded, active = set(), set()
    injected = False
    def command(argv, **_kwargs):
        nonlocal loaded, injected
        action, unit = argv[1], argv[-1]
        if action == "daemon-reload":
            loaded = {file.name for file in unit_root.iterdir()}
            rc = 0
        elif action == "show":
            return subprocess.CompletedProcess(argv, 0, "inactive\n")
        elif action == "is-enabled":
            rc = 1
        elif action == "is-active":
            rc = 0 if unit in active else (3 if unit in loaded else 4)
        elif action == "stop":
            rc = 0 if unit in loaded else 5
            active.discard(unit)
        elif action == "start":
            if fail_start and not injected:
                injected, rc = True, 1
            else:
                rc = 0 if unit in loaded else 5
                if rc == 0:
                    active.add(unit)
        else:
            rc = 0 if (unit_root / unit).exists() else 1
        return subprocess.CompletedProcess(argv, rc)
    monkeypatch.setattr(api.subprocess, "run", command)
    if fail_start:
        with pytest.raises(api.ScheduleError, match="INSTALL_FAILED_ROLLED_BACK"):
            api.install_units(path, load(api, configured), unit_root=unit_root)
        assert injected and not loaded and list(unit_root.iterdir()) == []
    else:
        api.install_units(path, load(api, configured), unit_root=unit_root)
        assert loaded == {api.SERVICE, api.TIMER}
        assert (api.TIMER in active) is enabled


@pytest.mark.parametrize("busy_probe", [1, 2])
def test_install_refuses_oneshot_activating_even_when_is_active_returns_three(configured, tmp_path, monkeypatch, busy_probe):
    api = module()
    unit_root = tmp_path / "units"
    unit_root.mkdir()
    original = {name: f"old-{name}".encode() for name in (api.SERVICE, api.TIMER)}
    for name, data in original.items():
        (unit_root / name).write_bytes(data)
    probes, commands = 0, []
    def command(argv, **_kwargs):
        nonlocal probes
        commands.append(argv)
        if argv[1] == "show":
            probes += 1
            return subprocess.CompletedProcess(argv, 0, "activating\n" if probes == busy_probe else "inactive\n")
        if argv[1] == "is-active" and argv[-1] == api.SERVICE:
            return subprocess.CompletedProcess(argv, 3)
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(api.subprocess, "run", command)
    with pytest.raises(api.ScheduleError):
        api.install_units(configured[0], load(api, configured), unit_root=unit_root)
    assert {name: (unit_root / name).read_bytes() for name in original} == original
    if busy_probe == 1:
        assert len(commands) == 1


def test_check_rejects_target_argument_outside_configured_target(configured):
    api = module()
    path, config, scope_file = configured
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    other_target = Path(config["target"]).parent / "other"
    with pytest.raises(api.ScheduleError):
        api.check_config(path, digest, expected_uid=os.geteuid(), scope_file=scope_file,
                         target=other_target)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest


@pytest.mark.parametrize("failed_action", ["daemon-reload", "enable", "start"])
def test_install_failure_restores_previous_units_and_timer_state(configured, tmp_path, monkeypatch, failed_action):
    api = module()
    path, _, _ = configured
    unit_root = tmp_path / "units"
    unit_root.mkdir()
    previous = {name: f"previous-{name}".encode() for name in
                ("aibox-authoritative-backup.service", "aibox-authoritative-backup.timer")}
    for name, data in previous.items():
        (unit_root / name).write_bytes(data)
    commands, injected = [], False
    def command(argv, **_kwargs):
        nonlocal injected
        commands.append(argv)
        if argv[1] in {"show", "is-enabled", "is-active"}:
            rc = 3 if argv[-1].endswith(".service") else 0
        elif argv[1] == failed_action and not injected:
            injected, rc = True, 1
        else:
            rc = 0
        return systemctl_result(argv, rc)
    monkeypatch.setattr(api.subprocess, "run", command)
    with pytest.raises(api.ScheduleError):
        api.install_units(path, load(api, configured), unit_root=unit_root)
    assert {name: (unit_root / name).read_bytes() for name in previous} == previous
    assert commands[-2:] == [["systemctl", "enable", "aibox-authoritative-backup.timer"],
                           ["systemctl", "start", "aibox-authoritative-backup.timer"]]


@pytest.mark.parametrize("failed_action", ["daemon-reload", "enable", "start"])
def test_first_install_failure_removes_new_units(configured, tmp_path, monkeypatch, failed_action):
    api = module()
    unit_root = tmp_path / "units"
    unit_root.mkdir()
    commands, injected = [], False

    def command(argv, **_kwargs):
        nonlocal injected
        commands.append(argv)
        if argv[1] in {"show", "is-enabled", "is-active"}:
            rc = 3
        elif argv[1] == failed_action and not injected:
            injected, rc = True, 1
        else:
            rc = 0
        return systemctl_result(argv, rc)

    monkeypatch.setattr(api.subprocess, "run", command)
    with pytest.raises(api.ScheduleError):
        api.install_units(configured[0], load(api, configured), unit_root=unit_root)
    assert injected and list(unit_root.iterdir()) == []
    assert ["systemctl", "disable", "aibox-authoritative-backup.timer"] in commands
    assert commands[-1] == ["systemctl", "daemon-reload"]


@pytest.mark.parametrize("rollback_action", ["daemon-reload", "enable", "start"])
def test_install_and_rollback_failure_never_report_success(configured, tmp_path, monkeypatch, rollback_action):
    api = module()
    unit_root = tmp_path / "units"
    unit_root.mkdir()
    previous = {name: f"previous-{name}".encode() for name in
                ("aibox-authoritative-backup.service", "aibox-authoritative-backup.timer")}
    for name, data in previous.items():
        (unit_root / name).write_bytes(data)
    commands, action_counts = [], {}

    def command(argv, **_kwargs):
        commands.append(argv)
        action = argv[1]
        action_counts[action] = action_counts.get(action, 0) + 1
        if action in {"show", "is-enabled", "is-active"}:
            rc = 3 if argv[-1].endswith(".service") else 0
        elif action == "start" and action_counts[action] == 1:
            rc = 1
        elif action == rollback_action and action_counts[action] == 2:
            rc = 1
        else:
            rc = 0
        return systemctl_result(argv, rc)

    monkeypatch.setattr(api.subprocess, "run", command)
    with pytest.raises(api.ScheduleError):
        api.install_units(configured[0], load(api, configured), unit_root=unit_root)
    assert action_counts[rollback_action] == 2
    assert {name: (unit_root / name).read_bytes() for name in previous} == previous


def test_disable_only_stops_and_disables_own_timer(configured, monkeypatch):
    api = module()
    config_bytes = configured[0].read_bytes()
    commands = []

    def command(argv, **_kwargs):
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(api.subprocess, "run", command)
    monkeypatch.setattr(api, "load_config", lambda *_args, **_kwargs: pytest.fail("disable must not read config"))
    api.disable_units()
    assert commands == [["systemctl", "stop", "aibox-authoritative-backup.timer"],
                        ["systemctl", "disable", "aibox-authoritative-backup.timer"]]
    assert configured[0].read_bytes() == config_bytes


def test_install_refuses_active_backup_before_timer_or_file_mutation(configured, tmp_path, monkeypatch):
    api = module()
    unit_root = tmp_path / "units"
    unit_root.mkdir()
    commands = []
    def command(argv, **_kwargs):
        commands.append(argv)
        return systemctl_result(argv, 0)
    monkeypatch.setattr(api.subprocess, "run", command)
    with pytest.raises(api.ScheduleError):
        api.install_units(configured[0], load(api, configured), unit_root=unit_root)
    assert commands == [["systemctl", "show", "--property=ActiveState", "--value", "aibox-authoritative-backup.service"]]
    assert list(unit_root.iterdir()) == []


def wait_for_file(path, process):
    deadline = time.monotonic() + 5
    while not path.exists() and time.monotonic() < deadline and process.poll() is None:
        time.sleep(0.01)
    assert path.exists(), "expected process handshake missing"


@pytest.mark.parametrize("cancel_signal", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("child_exit", [0, 23, 143])
def test_cancel_forwards_once_and_holds_lock_until_child_recovery_finishes(tmp_path, cancel_signal, child_exit):
    ready, cleaning, release = [tmp_path / name for name in ("ready", "cleaning", "release")]
    signal_log = tmp_path / "signals"
    lock = tmp_path / "backup.lock"
    child = r'''
import os, pathlib, signal, sys, time
ready, cleaning, release, signal_log = map(pathlib.Path, sys.argv[1:5])
child_exit = int(sys.argv[5])
def terminate(sig, frame):
    with signal_log.open("a") as output: output.write(str(sig) + "\n")
    cleaning.touch()
    while not release.exists(): time.sleep(.01)
    sys.exit(child_exit)
signal.signal(signal.SIGTERM, terminate)
signal.signal(signal.SIGINT, terminate)
ready.write_text(str(os.getpid()))
while True: time.sleep(.01)
'''
    process = subprocess.Popen([sys.executable, str(ROOT / "scripts/backup_restore_lock.py"),
        "--lock-file", str(lock), "--", sys.executable, "-c", child, str(ready), str(cleaning), str(release),
        str(signal_log), str(child_exit)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        wait_for_file(ready, process)
        process.send_signal(cancel_signal)
        wait_for_file(cleaning, process)
        process.send_signal(cancel_signal)
        process.send_signal(signal.SIGINT if cancel_signal == signal.SIGTERM else signal.SIGTERM)
        with lock.open("r+") as descriptor:
            with pytest.raises(BlockingIOError):
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert process.poll() is None
        release.touch()
        assert process.wait(timeout=5) == (child_exit or 128 + cancel_signal)
        assert signal_log.read_text().splitlines() == [str(cancel_signal)]
        with lock.open("r+") as descriptor:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        release.touch()
        if ready.exists():
            try:
                os.kill(int(ready.read_text()), signal.SIGTERM)
            except ProcessLookupError:
                pass
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
