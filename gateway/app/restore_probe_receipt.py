from __future__ import annotations

import json
import os
import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path


PROBE_TYPES = frozenset({"PRODUCT_STATE", "SECRET_REBIND", "IDENTITY_AUTH"})


class ProbeReceiptError(RuntimeError):
    pass


def _canonical_uuid(value: str) -> str:
    try:
        parsed = uuid.UUID(value)
    except ValueError as exc:
        raise ProbeReceiptError("Restore test identity is invalid.") from exc
    if str(parsed) != value:
        raise ProbeReceiptError("Restore test identity is not canonical.")
    return value


def _private_parent(path: Path) -> None:
    if not path.is_absolute() or path.is_symlink():
        raise ProbeReceiptError("Probe receipt path is unsafe.")
    parent = path.parent
    if parent.is_symlink() or not parent.is_dir():
        raise ProbeReceiptError("Probe receipt parent is unavailable.")
    metadata = parent.stat(follow_symlinks=False)
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or stat.S_IMODE(metadata.st_mode) & 0o077
    ):
        raise ProbeReceiptError("Probe receipt parent ownership or mode is unsafe.")


def write_probe_receipt(path: Path, restore_test_id: str, probe_type: str) -> None:
    if probe_type not in PROBE_TYPES:
        raise ProbeReceiptError("Probe receipt type is invalid.")
    _private_parent(path)
    value = {
        "completed_at": datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z"),
        "probe_type": probe_type,
        "restore_test_id": _canonical_uuid(restore_test_id),
        "status": "PASS",
    }
    payload = json.dumps(
        value,
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")
    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    with os.fdopen(descriptor, "wb", closefd=True) as target:
        target.write(payload)
        target.flush()
        os.fsync(target.fileno())
