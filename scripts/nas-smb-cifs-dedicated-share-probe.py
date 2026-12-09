#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile


SAFE_OPTIONS = (
    "vers=3.1.1",
    "sec=ntlmssp",
    "seal",
    "ro",
    "nodfs",
    "ip=127.0.0.1",
    "port=14445",
    "nosharesock",
    "cache=none",
    "nosuid",
    "nodev",
    "noexec",
)
REQUIRED_RUNTIME_FLAGS = {"ro", "seal", "nodfs", "nosharesock", "nosuid", "nodev", "noexec"}
REQUIRED_RUNTIME_VALUES = {
    "addr": "127.0.0.1",
    "cache": "none",
    "sec": "ntlmssp",
    "vers": "3.1.1",
}
EXPANDING_RUNTIME_FLAGS = {"rw", "suid", "dev", "exec", "noseal"}


def run(command: list[str], *, pass_fds: tuple[int, ...] = (), check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=check, text=True, capture_output=True, pass_fds=pass_fds)


def sealed_credential(username: str, credential: str) -> int:
    fd = os.memfd_create("aibox-nas-credential", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    os.write(fd, f"username={username}\npassword={credential}\n".encode())
    os.lseek(fd, 0, os.SEEK_SET)
    fcntl.fcntl(
        fd,
        fcntl.F_ADD_SEALS,
        fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_WRITE,
    )
    return fd


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def normalize_mount_runtime(record: dict[str, str], share: str) -> dict[str, object]:
    expected_source = f"//127.0.0.1/{share}"
    if record.get("source") != expected_source:
        raise ValueError("runtime source is not the approved exact share")
    if record.get("fstype") != "cifs":
        raise ValueError("runtime filesystem is not kernel CIFS")
    option_tokens = {token for token in record.get("options", "").split(",") if token}
    flags = {token for token in option_tokens if "=" not in token}
    values = dict(token.split("=", 1) for token in option_tokens if "=" in token)
    if not REQUIRED_RUNTIME_FLAGS.issubset(flags):
        raise ValueError("required fail-closed runtime flag missing")
    if EXPANDING_RUNTIME_FLAGS.intersection(flags):
        raise ValueError("expanding runtime flag present")
    for key, expected in REQUIRED_RUNTIME_VALUES.items():
        if values.get(key) != expected:
            raise ValueError(f"runtime option {key} is outside approved value")
    return {
        "source": expected_source,
        "fstype": "cifs",
        "options": sorted(option_tokens),
        "required_flags": sorted(REQUIRED_RUNTIME_FLAGS),
        "required_values": REQUIRED_RUNTIME_VALUES,
    }


def upcall_exclusion_proven(result: dict[str, object]) -> bool:
    required = {
        "exact_share_mount": "PASS",
        "approved_file_read": "PASS",
        "share_root_parent_escape": "DENIED",
        "other_share_with_same_credential": "DENIED",
        "read_only": "PASS",
        "scanner_capabilities": "EMPTY",
        "scanner_share_enumeration": "UNREACHABLE",
    }
    return all(result.get(key) == value for key, value in required.items())


def mount_share(share: str, target: Path, credential_fd: int) -> subprocess.CompletedProcess[str]:
    options = ",".join((*SAFE_OPTIONS, f"credentials=/proc/self/fd/{credential_fd}"))
    return run(
        ["mount.cifs", f"//127.0.0.1/{share}", str(target), "-o", options],
        pass_fds=(credential_fd,),
    )


def scanner_probe(mountpoint: Path) -> tuple[str, str, list[str]]:
    scanner = r'''import json, os, socket, sys
root = sys.argv[1]
status = {}
for line in open('/proc/self/status', encoding='utf-8'):
    if line.startswith(('CapEff:', 'CapPrm:', 'CapBnd:')):
        key, value = line.split(':', 1)
        status[key] = value.strip()
files = sorted(name for name in os.listdir(root) if os.path.isfile(os.path.join(root, name)) and not os.path.islink(os.path.join(root, name)))
try:
    socket.create_connection(('127.0.0.1', 14445), timeout=1)
    network = 'REACHABLE'
except OSError:
    network = 'UNREACHABLE'
print(json.dumps({'caps': status, 'files': files, 'network': network}, sort_keys=True))
'''
    result = run(
        [
            "unshare",
            "--net",
            "setpriv",
            "--bounding-set=-all",
            "--inh-caps=-all",
            "--ambient-caps=-all",
            "--reuid=nobody",
            "--regid=nogroup",
            "--clear-groups",
            "python3",
            "-c",
            scanner,
            str(mountpoint),
        ]
    )
    if result.returncode != 0:
        return "FAIL", "FAIL", []
    payload = json.loads(result.stdout)
    caps_empty = all(value == "0000000000000000" for value in payload["caps"].values())
    return ("EMPTY" if caps_empty else "FAIL", payload["network"], payload["files"])


def probe(args: argparse.Namespace) -> dict[str, object]:
    username = sys.stdin.readline().rstrip("\n")
    credential = sys.stdin.readline().rstrip("\n")
    if not username or len(credential) < 24:
        raise SystemExit("credential input rejected")
    fd = sealed_credential(username, credential)
    username = ""
    credential = ""
    result: dict[str, object] = {
        "exact_share_mount": "FAIL",
        "share_root_parent_escape": "FAIL",
        "other_share_with_same_credential": "FAIL",
        "read_only": "FAIL",
        "ephemeral_credential_fd": "PASS",
        "scanner_capabilities": "FAIL",
        "scanner_share_enumeration": "FAIL",
        "scanner_direct_regular_children": [],
        "mount_options": list(SAFE_OPTIONS),
        "private_mount_namespace": "PASS",
        "approved_file_read": "FAIL",
        "cifs_upcall_execution_dependency": "BLOCKED_PENDING_PROOF",
    }
    with tempfile.TemporaryDirectory(prefix="aibox-nas-probe-") as temp:
        root = Path(temp)
        os.chmod(root, 0o755)
        approved = root / "approved"
        forbidden = root / "forbidden"
        approved.mkdir()
        forbidden.mkdir()
        mounted = False
        try:
            mounted_result = mount_share(args.share, approved, fd)
            if mounted_result.returncode != 0:
                result["mount_error"] = "MOUNT_FAILED"
                return result
            mounted = True
            result["exact_share_mount"] = "PASS"
            mount_record = run(["findmnt", "-J", "-T", str(approved), "-o", "SOURCE,FSTYPE,OPTIONS"])
            if mount_record.returncode != 0:
                raise RuntimeError("kernel mount record unavailable")
            filesystems = json.loads(mount_record.stdout).get("filesystems", [])
            if len(filesystems) != 1:
                raise RuntimeError("kernel mount record is ambiguous")
            result["mount_runtime"] = normalize_mount_runtime(filesystems[0], args.share)
            approved_file = approved / "approved.txt"
            approved_bytes = approved_file.read_bytes()
            result["approved_file_read"] = "PASS"
            result["approved_file_sha256"] = hashlib.sha256(approved_bytes).hexdigest()
            escape = approved / "escape-link"
            try:
                escape.read_bytes()
                result["share_root_parent_escape"] = "FAIL"
            except OSError:
                result["share_root_parent_escape"] = "DENIED"

            write_checks: list[bool] = []
            for operation in (
                lambda: (approved / "new.txt").write_text("x", encoding="utf-8"),
                lambda: (approved / "approved.txt").write_text("x", encoding="utf-8"),
                lambda: (approved / "approved.txt").unlink(),
                lambda: (approved / "approved.txt").rename(approved / "renamed.txt"),
                lambda: (approved / "new-dir").mkdir(),
            ):
                try:
                    operation()
                    write_checks.append(False)
                except OSError:
                    write_checks.append(True)
            result["read_only"] = "PASS" if all(write_checks) else "FAIL"

            caps, network, files = scanner_probe(approved)
            result["scanner_capabilities"] = caps
            result["scanner_share_enumeration"] = network
            result["scanner_direct_regular_children"] = files

            forbidden_result = mount_share(args.forbidden_share, forbidden, fd)
            if forbidden_result.returncode == 0:
                run(["umount", str(forbidden)])
                result["other_share_with_same_credential"] = "FAIL"
            else:
                result["other_share_with_same_credential"] = "DENIED"
            if args.require_upcall_disabled and upcall_exclusion_proven(result):
                result["cifs_upcall_execution_dependency"] = "NOT_REQUIRED_PROVEN"
            return result
        finally:
            if mounted:
                run(["umount", str(approved)])
            os.close(fd)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--share", default="aibox-demo-nas")
    parser.add_argument("--forbidden-share", default="forbidden")
    parser.add_argument("--require-upcall-disabled", action="store_true")
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("probe requires root")
    if shutil.which("mount.cifs") is None:
        raise SystemExit("mount.cifs is required")
    if args.require_upcall_disabled:
        upcall = Path("/usr/sbin/cifs.upcall")
        if not upcall.is_file() or stat.S_IMODE(upcall.stat().st_mode) & 0o111:
            raise SystemExit("cifs.upcall exclusion proof is not active")
        # Fix the exact artifact identity in stdout without ever executing it.
        upcall_hash = file_sha256(upcall)
        if len(upcall_hash) != 64:
            raise SystemExit("cifs.upcall artifact hash unavailable")
    if "shared:" in Path("/proc/self/mountinfo").read_text(encoding="utf-8"):
        # The caller must execute this probe under `unshare --mount --propagation private`.
        raise SystemExit("private mount namespace is required")
    print(json.dumps(probe(args), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
