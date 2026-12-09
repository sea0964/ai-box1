#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fcntl
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lock-file", type=Path, required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    path = args.lock_file
    if not command or not path.is_absolute() or path.is_symlink() or not path.parent.is_dir():
        print("AI_BOX_BACKUP:FAIL:LOCK_CONTRACT_INVALID", file=sys.stderr)
        return 2
    try:
        descriptor = os.open(
            path,
            os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) & 0o077
        ):
            raise RuntimeError("LOCK_METADATA_INVALID")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("AI_BOX_BACKUP:FAIL:BACKUP_OPERATION_ALREADY_RUNNING", file=sys.stderr)
            return 2
        environment = os.environ.copy()
        environment["AI_BOX_OPERATOR_LOCK_HELD"] = "1"
        child = None
        cancellation_signal = None
        cancellation_forwarded = False
        previous_handlers = {}

        def forward_cancellation() -> None:
            nonlocal cancellation_forwarded
            if child is not None and cancellation_signal is not None and not cancellation_forwarded:
                cancellation_forwarded = True
                try:
                    child.send_signal(cancellation_signal)
                except ProcessLookupError:
                    pass

        def cancel(signum: int, _frame: object) -> None:
            nonlocal cancellation_signal
            if cancellation_signal is None:
                cancellation_signal = signum
                forward_cancellation()

        try:
            for signum in (signal.SIGTERM, signal.SIGINT):
                previous_handlers[signum] = signal.signal(signum, cancel)
            child = subprocess.Popen(command, env=environment)
            forward_cancellation()
            returncode = child.wait()
            if returncode == 0 and cancellation_signal is not None:
                return 128 + cancellation_signal
            return returncode if returncode >= 0 else 128 - returncode
        finally:
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)
    except (OSError, RuntimeError):
        print("AI_BOX_BACKUP:FAIL:LOCK_UNAVAILABLE", file=sys.stderr)
        return 2
    finally:
        if "descriptor" in locals():
            os.close(descriptor)


if __name__ == "__main__":
    raise SystemExit(main())
