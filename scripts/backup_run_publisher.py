#!/usr/bin/env python3
"""Plan-Item: PILOT-RC; deployment-local closed BackupRun publisher, no HTTP."""
import argparse
import json
import os
from pathlib import Path
import stat
import sys
from uuid import UUID, uuid4

from app.backup_run_service import (BackupFactError, _closed_object, _reject_constant,
    publish_terminal, record_terminal_conflict, start_run, validate_terminal_fact)

EXPECTED_SCOPE_PATH = Path("/etc/ai-box/backup-expected-scope.json")
START_HANDOFF_ROOT = Path("/var/lib/aibox/recovery-results/backup-runs")
MAX_FILE_BYTES = 1024 * 1024


def write_start_handoff(root, run_id, raw, *, expected_uid=0):
    """Publish complete bytes atomically without overwriting existing custody."""
    directory = None
    pending = None
    try:
        root = Path(root)
        if str(UUID(str(run_id))) != str(run_id) or len(raw) > MAX_FILE_BYTES:
            raise BackupFactError("INVALID_HANDOFF")
        if any(p.is_symlink() for p in (root, *root.parents)):
            raise BackupFactError("INVALID_HANDOFF")
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        meta = os.fstat(directory)
        if meta.st_uid != expected_uid or stat.S_IMODE(meta.st_mode) != 0o700:
            raise BackupFactError("INVALID_HANDOFF")
        name = str(run_id) + ".start.json"
        pending = "." + uuid4().hex + ".pending"
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(pending, name, src_dir_fd=directory, dst_dir_fd=directory,
                    follow_symlinks=False)
            os.fsync(directory)
            return "CREATED"
        except FileExistsError:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                meta = os.fstat(stream.fileno())
                if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != expected_uid
                        or stat.S_IMODE(meta.st_mode) != 0o600
                        or meta.st_size > MAX_FILE_BYTES
                        or stream.read(MAX_FILE_BYTES + 1) != raw):
                    raise BackupFactError("INVALID_HANDOFF")
            return "REUSED"
    except (OSError, ValueError, TypeError):
        raise BackupFactError("INVALID_HANDOFF") from None
    finally:
        if directory is not None:
            if pending is not None:
                try:
                    os.unlink(pending, dir_fd=directory)
                except FileNotFoundError:
                    pass
            os.close(directory)


def read_private(path, *, expected_uid=0):
    """Read via one no-follow descriptor; caller cannot relax CLI owner check."""
    try:
        path = Path(path)
        if any(parent.is_symlink() for parent in (path, *path.parents)):
            raise BackupFactError("INVALID_CUSTODY")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != expected_uid
                    or stat.S_IMODE(metadata.st_mode) not in (0o400, 0o600)
                    or metadata.st_size > MAX_FILE_BYTES):
                raise BackupFactError("INVALID_CUSTODY")
            result = stream.read(MAX_FILE_BYTES + 1)
            if len(result) > MAX_FILE_BYTES:
                raise BackupFactError("INVALID_CUSTODY")
            return result
    except (OSError, ValueError):
        raise BackupFactError("INVALID_CUSTODY") from None


def read_scope(path, *, expected_uid=0):
    raw = read_private(path, expected_uid=expected_uid)
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_closed_object,
                           parse_constant=_reject_constant)
        if not isinstance(value, dict) or set(value) != {"tenant_id", "deployment_id", "target_id"}:
            raise BackupFactError("INVALID_SCOPE")
        result = {}
        for key, value_id in value.items():
            if not isinstance(value_id, str) or str(UUID(value_id)) != value_id:
                raise BackupFactError("INVALID_SCOPE")
            result[key] = UUID(value_id)
        if json.dumps(value, sort_keys=True, separators=(",", ":")).encode() != raw:
            raise BackupFactError("INVALID_SCOPE")
        return result
    except (ValueError, TypeError, RecursionError):
        raise BackupFactError("INVALID_SCOPE") from None


class ClosedParser(argparse.ArgumentParser):
    def error(self, _message):
        self.exit(2, "BACKUP_PUBLISHER:FAIL:INVALID_ARGUMENT\n")


def parser():
    root = ClosedParser(description="Controlled BackupRun publisher")
    modes = root.add_subparsers(dest="mode", required=True, parser_class=ClosedParser)
    start = modes.add_parser("start")
    start.add_argument("--run-id", required=True, type=UUID)
    terminal = modes.add_parser("terminal")
    terminal.add_argument("--result-file", required=True, type=Path)
    return root


def session_factory():
    from app.db import get_session_factory
    return get_session_factory()


def execute(args):
    # No CLI or environment override of scope, owner or authority file.
    expected = read_scope(EXPECTED_SCOPE_PATH, expected_uid=0)
    factory = session_factory()
    if args.mode == "start":
        with factory() as db, db.begin():
            run = start_run(db, expected_scope=expected, backup_run_id=args.run_id,
                source_commit_sha=os.environ.get("AI_BOX_SOURCE_COMMIT_SHA"),
                release=os.environ.get("APP_VERSION"))
            result = {"run_id": str(run.backup_run_id), "status": run.status}
            if run.status != "RUNNING":
                raise BackupFactError("INVALID_HANDOFF")
            handoff = dict(handoff_schema_version=1, fact_schema_version=1,
                backup_run_id=str(run.backup_run_id), tenant_id=str(run.tenant_id),
                deployment_id=str(run.deployment_id), target_id=str(run.target_id),
                started_at=run.started_at.isoformat().replace("+00:00", "Z"),
                backup_type=run.backup_type, source_commit_sha=run.source_commit_sha,
                release=run.release, status=run.status)
        # The begin context committed before publishing a transport-only artifact.
        raw = json.dumps(handoff, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        result["handoff_status"] = write_start_handoff(START_HANDOFF_ROOT, result["run_id"], raw, expected_uid=0)
    else:
        raw = read_private(args.result_file, expected_uid=0)
        validate_terminal_fact(raw)  # Validate before opening any DB transaction.
        try:
            with factory() as db, db.begin():
                run = publish_terminal(db, expected_scope=expected, raw=raw)
                result = {"run_id": str(run.backup_run_id), "status": run.status}
        except BackupFactError as error:
            if str(error) in ("SCOPE_MISMATCH", "TERMINAL_FACT_MISMATCH"):
                with factory() as audit, audit.begin():
                    record_terminal_conflict(audit, expected_scope=expected, raw=raw)
            raise
    return result


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = execute(args)
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
        return 0
    except BackupFactError as error:
        safe = str(error) if str(error) in {"INVALID_CUSTODY", "INVALID_SCOPE", "INVALID_FACT", "INVALID_HANDOFF",
            "UNKNOWN_RUN", "SCOPE_MISMATCH", "TERMINAL_FACT_MISMATCH", "DEPLOYMENT_NOT_ACTIVE"} else "PUBLISH_FAILED"
        print("BACKUP_PUBLISHER:FAIL:" + safe, file=sys.stderr)
        return 2
    except Exception:
        print("BACKUP_PUBLISHER:FAIL:PUBLISH_FAILED", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
