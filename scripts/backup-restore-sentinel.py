#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import stat
import sys
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))

from app.db import get_session_factory  # noqa: E402
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore  # noqa: E402
from app.restore_probe_receipt import write_probe_receipt  # noqa: E402


def private_probe_file(path: Path, *, must_exist: bool) -> None:
    if not path.is_absolute() or path.is_symlink():
        raise RuntimeError("RESTORE_SENTINEL_PROBE_PATH_INVALID")
    if must_exist:
        metadata = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) & 0o077:
            raise RuntimeError("RESTORE_SENTINEL_PROBE_MODE_INVALID")
    elif path.exists():
        raise RuntimeError("RESTORE_SENTINEL_PROBE_EXISTS")


def prepare(tenant_id: UUID, probe_file: Path) -> None:
    private_probe_file(probe_file, must_exist=False)
    value = secrets.token_urlsafe(48)
    provider = EnvironmentMasterKeyProvider()
    store = LocalEncryptedSecretStore(provider)
    with get_session_factory()() as db:
        secret_id = store.store(db, tenant_id, "RESTORE_TEST_SENTINEL", value)
        db.commit()
    payload = json.dumps(
        {"tenant_id": str(tenant_id), "secret_id": str(secret_id), "expected_value": value},
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    probe_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    descriptor = os.open(probe_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(descriptor, payload)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    print(f"RESTORE_TEST_SENTINEL_PREPARED:{secret_id}")


def probe(probe_file: Path, receipt: Path, restore_test_id: str) -> None:
    private_probe_file(probe_file, must_exist=True)
    parsed = json.loads(probe_file.read_bytes())
    if set(parsed) != {"tenant_id", "secret_id", "expected_value"}:
        raise RuntimeError("RESTORE_SENTINEL_PROBE_CONTRACT_INVALID")
    tenant_id = UUID(parsed["tenant_id"])
    secret_id = UUID(parsed["secret_id"])
    provider = EnvironmentMasterKeyProvider()
    store = LocalEncryptedSecretStore(provider)
    with get_session_factory()() as db:
        actual = store.read(db, tenant_id, secret_id)
    if not hmac.compare_digest(actual, parsed["expected_value"]):
        raise RuntimeError("RESTORE_SENTINEL_MISMATCH")
    write_probe_receipt(receipt, restore_test_id, "SECRET_REBIND")
    print("RESTORE_TEST_SENTINEL_PROBE:PASS")


def main() -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare")
    prepare_parser.add_argument("tenant_id", type=UUID)
    prepare_parser.add_argument("probe_file", type=Path)
    probe_parser = commands.add_parser("probe")
    probe_parser.add_argument("probe_file", type=Path)
    probe_parser.add_argument("--receipt", type=Path, required=True)
    probe_parser.add_argument("--restore-test-id", required=True)
    args = parser.parse_args()
    try:
        prepare(args.tenant_id, args.probe_file) if args.command == "prepare" else probe(
            args.probe_file, args.receipt, args.restore_test_id
        )
    except Exception as exc:  # bounded operator code only; never echo plaintext or path
        print(f"RESTORE_TEST_SENTINEL:FAIL:{type(exc).__name__}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
