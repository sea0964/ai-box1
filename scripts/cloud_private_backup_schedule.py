#!/usr/bin/env python3
"""Deployment-local timer adapter; no credentials, retention or restore engine."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

from backup_restore_operator import (
    BACKUP_EXPECTED_SCOPE, MAX_JSON_BYTES, OperatorContractError,
    _read_backup_private, canonical_json_bytes, canonical_uuid, validate_target,
)

ROOT = Path(__file__).resolve().parents[1]
SERVICE = "aibox-authoritative-backup.service"
TIMER = "aibox-authoritative-backup.timer"
REQUIRED = frozenset({
    "format", "version", "tenant_id", "deployment_id", "target_id", "deployment_mode",
    "source_commit_sha", "source_root", "env_file", "state_root", "target",
    "password_file", "compose_project_name",
})
OPTIONAL = frozenset({"enabled", "interval_seconds", "compose_overlays"})
SCOPE_KEYS = frozenset({"tenant_id", "deployment_id", "target_id"})
SAFE_PATH = re.compile(r"/[A-Za-z0-9_./-]+\Z")


class ScheduleError(RuntimeError):
    """Closed, non-secret operator error."""


def canonical_path(value: object, *, directory: bool = False) -> Path:
    if not isinstance(value, str) or not SAFE_PATH.fullmatch(value):
        raise ScheduleError("SCHEDULE_PATH_INVALID")
    path = Path(value)
    if (str(path) != value or ".." in path.parts or path == Path("/")
            or any(p.is_symlink() for p in (path, *path.parents))
            or str(path.resolve(strict=True)) != value
            or not (path.is_dir() if directory else path.is_file())):
        raise ScheduleError("SCHEDULE_PATH_INVALID")
    return path


def private_file(path: Path, expected_uid: int, *, config: bool = False) -> bytes:
    canonical_path(str(path))
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        metadata = os.fstat(fd)
        modes = {0o600} if config else {0o400, 0o600}
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != expected_uid
                or stat.S_IMODE(metadata.st_mode) not in modes
                or (config and not 0 < metadata.st_size <= MAX_JSON_BYTES)):
            raise ScheduleError("SCHEDULE_FILE_CUSTODY_INVALID")
        if not config:
            return b""  # Secret values never leave their existing file reference.
        raw = bytearray()
        while len(raw) <= MAX_JSON_BYTES:
            block = os.read(fd, min(65536, MAX_JSON_BYTES + 1 - len(raw)))
            if not block:
                break
            raw.extend(block)
        if not 0 < len(raw) <= MAX_JSON_BYTES:
            raise ScheduleError("SCHEDULE_CONFIG_INVALID")
        return bytes(raw)
    finally:
        os.close(fd)


def load_config(path: Path, *, expected_uid: int = 0,
                scope_file: Path = BACKUP_EXPECTED_SCOPE) -> dict:
    try:
        raw = private_file(path, expected_uid, config=True)

        def closed(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ScheduleError("SCHEDULE_CONFIG_INVALID")
                result[key] = value
            return result

        config = json.loads(raw, object_pairs_hook=closed)
        if (not isinstance(config, dict) or not REQUIRED <= config.keys()
                or not config.keys() <= REQUIRED | OPTIONAL
                or raw != canonical_json_bytes(config)
                or config["format"] != "AI_BOX_BACKUP_SCHEDULE"
                or type(config["version"]) is not int or config["version"] != 1):
            raise ScheduleError("SCHEDULE_CONFIG_INVALID")
        settings = {"enabled": True, "interval_seconds": 86400, "compose_overlays": [], **config}
        if (type(settings["enabled"]) is not bool
                or type(settings["interval_seconds"]) is not int
                or not 1 <= settings["interval_seconds"] <= 2147483647
                or settings["deployment_mode"] not in {"CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"}
                or not isinstance(settings["source_commit_sha"], str)
                or not re.fullmatch(r"[0-9a-f]{40}", settings["source_commit_sha"])
                or not isinstance(settings["compose_project_name"], str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", settings["compose_project_name"])):
            raise ScheduleError("SCHEDULE_CONFIG_INVALID")
        for key in SCOPE_KEYS:
            if not isinstance(settings[key], str):
                raise ScheduleError("SCHEDULE_SCOPE_INVALID")
            canonical_uuid(settings[key], key)
        scope = _read_backup_private(scope_file, SCOPE_KEYS, expected_uid)
        if any(settings[key] != scope[key] for key in SCOPE_KEYS):
            raise ScheduleError("SCHEDULE_SCOPE_MISMATCH")
        source = canonical_path(settings["source_root"], directory=True)
        if source != ROOT:
            raise ScheduleError("SCHEDULE_SOURCE_ROOT_MISMATCH")
        state = canonical_path(settings["state_root"], directory=True)
        if state == source or source in state.parents:
            raise ScheduleError("SCHEDULE_STATE_ROOT_INVALID")
        for key in ("env_file", "password_file"):
            private_file(canonical_path(settings[key]), expected_uid)
        overlays = settings["compose_overlays"]
        if not isinstance(overlays, list) or len(overlays) != len(set(overlays)):
            raise ScheduleError("SCHEDULE_OVERLAYS_INVALID")
        for overlay in overlays:
            metadata = canonical_path(overlay).stat()
            if metadata.st_uid != expected_uid or stat.S_IMODE(metadata.st_mode) & 0o022:
                raise ScheduleError("SCHEDULE_OVERLAY_CUSTODY_INVALID")
        target = canonical_path(settings["target"], directory=True)
        marker = validate_target(target, [source, state])
        if marker["target_id"] != settings["target_id"]:
            raise ScheduleError("SCHEDULE_TARGET_MISMATCH")
        settings["_config_digest"] = hashlib.sha256(raw).hexdigest()
        return settings
    except (OSError, ValueError, TypeError, RecursionError, OperatorContractError) as exc:
        raise ScheduleError("SCHEDULE_VALIDATION_FAILED") from exc


def check_config(path: Path, digest: str, *, target: Path | None = None, expected_uid: int = 0,
                 scope_file: Path = BACKUP_EXPECTED_SCOPE) -> int:
    settings = load_config(path, expected_uid=expected_uid, scope_file=scope_file)
    if not re.fullmatch(r"[0-9a-f]{64}", digest) or digest != settings["_config_digest"]:
        raise ScheduleError("SCHEDULE_CONFIG_CHANGED")
    if target is not None and str(target) != settings["target"]:
        raise ScheduleError("SCHEDULE_TARGET_MISMATCH")
    return 0


def execution_environment(path: Path, settings: dict) -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin",
        "AI_BOX_TENANT_ID": settings["tenant_id"],
        "AI_BOX_DEPLOYMENT_ID": settings["deployment_id"],
        "AI_BOX_DEPLOYMENT_MODE": settings["deployment_mode"],
        "AI_BOX_SOURCE_COMMIT_SHA": settings["source_commit_sha"],
        "AI_BOX_PREPROD_ENV_FILE": settings["env_file"],
        "AI_BOX_PREPROD_STATE_ROOT": settings["state_root"],
        "AI_BOX_PREPROD_COMPOSE_PROJECT_NAME": settings["compose_project_name"],
        "RESTIC_PASSWORD_FILE": settings["password_file"],
        "AI_BOX_BACKUP_COMPOSE_OVERLAYS": "\n".join(settings["compose_overlays"]),
        "AI_BOX_BACKUP_SCHEDULE_CONFIG": str(path),
        "AI_BOX_BACKUP_SCHEDULE_DIGEST": settings["_config_digest"],
    }


def run_schedule(path: Path) -> int:
    settings = load_config(path)
    if not settings["enabled"]:
        return 0
    environment = execution_environment(path, settings)
    os.execve("/bin/bash", ["/bin/bash", str(ROOT / "scripts/cloud-private-backup.sh"),
                           "scheduled-backup", settings["target"]], environment)
    return 0  # execve does not return in an actual run.


def render_units(path: Path, settings: dict) -> dict[str, str]:
    canonical_path(str(path))
    source = canonical_path(settings["source_root"], directory=True)
    replacements = {"@SOURCE_ROOT@": str(source), "@CONFIG_PATH@": str(path),
                    "@INTERVAL_SECONDS@": str(settings["interval_seconds"])}
    result = {}
    for name in (SERVICE, TIMER):
        text = (ROOT / "deploy/cloud-private/systemd" / f"{name}.in").read_text(encoding="utf-8")
        for key, value in replacements.items():
            text = text.replace(key, value)
        if "@" in text:
            raise ScheduleError("SCHEDULE_TEMPLATE_INVALID")
        result[name] = text
    return result


def systemctl(*arguments: str, probe: bool = False) -> bool:
    result = subprocess.run(["systemctl", *arguments], check=False,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if not probe and result.returncode:
        raise ScheduleError("SCHEDULE_SYSTEMD_FAILED")
    if probe and result.returncode not in (0, 1, 3, 4):
        raise ScheduleError("SCHEDULE_SYSTEMD_UNAVAILABLE")
    return result.returncode == 0


def backup_in_progress() -> bool:
    # A oneshot remains "activating" while its command/cleanup runs; is-active
    # returns false there. Read the actual state rather than its boolean exit.
    result = subprocess.run(["systemctl", "show", "--property=ActiveState", "--value", SERVICE],
                            check=False, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    state = result.stdout.strip() if isinstance(result.stdout, str) else ""
    if result.returncode or state not in {
        "inactive", "failed", "active", "activating", "deactivating", "reloading", "refreshing",
    }:
        raise ScheduleError("SCHEDULE_SYSTEMD_UNAVAILABLE")
    return state not in {"inactive", "failed"}


def atomic_unit(path: Path, data: bytes, mode: int) -> None:
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def install_units(path: Path, settings: dict, *, unit_root: Path = Path("/etc/systemd/system")) -> None:
    units = render_units(path, settings)
    if backup_in_progress():
        raise ScheduleError("SCHEDULE_BACKUP_ACTIVE")
    canonical_path(str(unit_root), directory=True)
    previous = {}
    for name in units:
        unit = unit_root / name
        if unit.is_symlink() or (unit.exists() and not unit.is_file()):
            raise ScheduleError("SCHEDULE_UNIT_INVALID")
        previous[name] = (unit.read_bytes(), stat.S_IMODE(unit.stat().st_mode)) if unit.exists() else None
    enabled = systemctl("is-enabled", "--quiet", TIMER, probe=True)
    active = systemctl("is-active", "--quiet", TIMER, probe=True)
    try:
        if previous[TIMER] is not None or active:
            systemctl("stop", TIMER)
        if previous[TIMER] is not None or enabled:
            systemctl("disable", TIMER)
        if backup_in_progress():
            raise ScheduleError("SCHEDULE_BACKUP_ACTIVE")
        for name, text in units.items():
            atomic_unit(unit_root / name, text.encode("utf-8"), 0o644)
        systemctl("daemon-reload")
        if settings["enabled"]:
            systemctl("enable", TIMER)
            systemctl("start", TIMER)
    except (OSError, ScheduleError) as exc:
        try:
            if systemctl("is-active", "--quiet", TIMER, probe=True):
                systemctl("stop", TIMER)
            if (unit_root / TIMER).exists():
                systemctl("disable", TIMER)
            for name, old in previous.items():
                unit = unit_root / name
                if old is None:
                    unit.unlink(missing_ok=True)
                else:
                    atomic_unit(unit, *old)
            systemctl("daemon-reload")
            if previous[TIMER] is not None or enabled:
                systemctl("enable" if enabled else "disable", TIMER)
            if active:
                systemctl("start", TIMER)
            elif previous[TIMER] is not None:
                systemctl("stop", TIMER)
        except (OSError, ScheduleError) as rollback:
            raise ScheduleError("SCHEDULE_INSTALL_ROLLBACK_FAILED") from rollback
        raise ScheduleError("SCHEDULE_INSTALL_FAILED_ROLLED_BACK") from exc


def disable_units() -> None:
    systemctl("stop", TIMER)
    systemctl("disable", TIMER)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "check", "render", "install"):
        command = commands.add_parser(name)
        command.add_argument("--config", type=Path, required=True)
        if name == "check":
            command.add_argument("--digest", required=True)
            command.add_argument("--target", type=Path, required=True)
    commands.add_parser("disable")
    args = parser.parse_args()
    try:
        if args.command == "disable":
            disable_units()
        elif args.command == "run":
            return run_schedule(args.config)
        elif args.command == "check":
            check_config(args.config, args.digest, target=args.target)
            settings = load_config(args.config)
            if (not settings["enabled"] or args.digest != settings["_config_digest"]
                    or any(os.environ.get(key) != value for key, value in
                           execution_environment(args.config, settings).items() if key != "PATH")):
                raise ScheduleError("SCHEDULE_EXECUTION_CONTEXT_CHANGED")
            return 0
        else:
            settings = load_config(args.config)
            if args.command == "install":
                install_units(args.config, settings)
            else:
                # Rendered units contain file references only, never their contents.
                for name, text in render_units(args.config, settings).items():
                    print(f"# {name}\n{text}")
        return 0
    except (ScheduleError, OSError) as exc:
        code = str(exc) if isinstance(exc, ScheduleError) else "SCHEDULE_OPERATION_FAILED"
        print(f"AI_BOX_BACKUP:FAIL:{code}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
