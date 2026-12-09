from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Mapping, Sequence

from app.nas_smb_hero_profile import (
    NAS_SMB_HERO_APPROVED_IPV4,
    NAS_SMB_HERO_PORT,
    NAS_SMB_HERO_SHARE_NAME,
)


MOUNT_CIFS_PATH = Path("/usr/sbin/mount.cifs")
CIFS_UPCALL_PATH = Path("/usr/sbin/cifs.upcall")
FINDMNT_PATH = Path("/usr/bin/findmnt")
UMOUNT_PATH = Path("/usr/bin/umount")
MOUNT_CIFS_SHA256 = "2d8bd87bad372dc2d1c4c1b56ee67c9fcbc996ddd53697b9a02a35ef1dc4d9a1"
CIFS_UPCALL_SHA256 = "50af5bb5f116c6ada9a46e0a84f12b5bda3fd4f503657f474bd36fe40fe95b49"


class CifsMountError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("NAS / SMB CIFS mount failed.")


@dataclass(frozen=True)
class CifsMountProfile:
    approved_ipv4: str
    share_name: str
    mountpoint: Path

    def __post_init__(self) -> None:
        if self.approved_ipv4 != NAS_SMB_HERO_APPROVED_IPV4:
            raise ValueError("approved_ipv4 is outside the reviewed Hero fixture")
        if self.share_name != NAS_SMB_HERO_SHARE_NAME:
            raise ValueError("share_name is outside the reviewed Hero fixture")

    @property
    def source(self) -> str:
        return f"//{self.approved_ipv4}/{self.share_name}"

    @property
    def port(self) -> int:
        return NAS_SMB_HERO_PORT

    @property
    def mount_options(self) -> tuple[str, ...]:
        return (
            "vers=3.1.1",
            "sec=ntlmssp",
            "seal",
            "ro",
            "nodfs",
            f"ip={self.approved_ipv4}",
            f"port={self.port}",
            "nosharesock",
            "cache=none",
            "nosuid",
            "nodev",
            "noexec",
        )


def build_mount_command(
    profile: CifsMountProfile,
    *,
    credential_fd: int,
    mount_cifs_path: Path = MOUNT_CIFS_PATH,
) -> tuple[str, ...]:
    if credential_fd < 0:
        raise ValueError("credential_fd must be nonnegative")
    options = (*profile.mount_options, f"credentials=/proc/self/fd/{credential_fd}")
    return (
        str(mount_cifs_path),
        profile.source,
        str(profile.mountpoint),
        "-o",
        ",".join(options),
    )


def parse_findmnt_json(payload: str) -> Mapping[str, object]:
    try:
        decoded = json.loads(payload)
        filesystems = decoded["filesystems"]
        if not isinstance(filesystems, list) or len(filesystems) != 1:
            raise ValueError
        record = filesystems[0]
        if not isinstance(record, dict):
            raise ValueError
        return record
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise CifsMountError("NAS_SMB:MOUNT_RUNTIME_MISMATCH") from None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def verify_reviewed_cifs_tools(
    *,
    mount_cifs_path: Path = MOUNT_CIFS_PATH,
    cifs_upcall_path: Path = CIFS_UPCALL_PATH,
) -> None:
    expected = (
        (mount_cifs_path, MOUNT_CIFS_SHA256),
        (cifs_upcall_path, CIFS_UPCALL_SHA256),
    )
    try:
        for path, expected_hash in expected:
            metadata = path.stat()
            if not stat.S_ISREG(metadata.st_mode) or _sha256(path) != expected_hash:
                raise CifsMountError("NAS_SMB:CIFS_TOOL_MISMATCH")
    except CifsMountError:
        raise
    except OSError:
        raise CifsMountError("NAS_SMB:CIFS_TOOL_UNAVAILABLE") from None


def require_private_mount_namespace(
    *,
    self_namespace: Path = Path("/proc/self/ns/mnt"),
    init_namespace: Path = Path("/proc/1/ns/mnt"),
    mountinfo: Path = Path("/proc/self/mountinfo"),
) -> None:
    """Reject host/global or shared mount namespaces before any source mutation."""

    try:
        if self_namespace.stat().st_ino == init_namespace.stat().st_ino:
            raise CifsMountError("NAS_SMB:PRIVATE_MOUNT_NAMESPACE_REQUIRED")
        root_record: str | None = None
        for line in mountinfo.read_text(encoding="utf-8").splitlines():
            fields = line.split()
            if len(fields) >= 7 and fields[4] == "/":
                root_record = line
                separator = fields.index("-")
                optional = fields[6:separator]
                if any(value.startswith("shared:") for value in optional):
                    raise CifsMountError("NAS_SMB:PRIVATE_MOUNT_NAMESPACE_REQUIRED")
                break
        if root_record is None:
            raise CifsMountError("NAS_SMB:PRIVATE_MOUNT_NAMESPACE_REQUIRED")
    except CifsMountError:
        raise
    except (OSError, ValueError):
        raise CifsMountError("NAS_SMB:PRIVATE_MOUNT_NAMESPACE_REQUIRED") from None


def _run(
    command: Sequence[str], *, pass_fds: tuple[int, ...] = ()
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            tuple(command),
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
            pass_fds=pass_fds,
        )
    except (OSError, subprocess.SubprocessError):
        raise CifsMountError("NAS_SMB:CIFS_COMMAND_FAILED") from None


def _findmnt_record(profile: CifsMountProfile) -> Mapping[str, object] | None:
    result = _run(
        (
            str(FINDMNT_PATH),
            "--json",
            "--mountpoint",
            str(profile.mountpoint),
            "--output",
            "SOURCE,FSTYPE,OPTIONS",
        )
    )
    if result.returncode == 1 and not result.stdout.strip():
        return None
    if result.returncode != 0:
        raise CifsMountError("NAS_SMB:MOUNT_INSPECTION_FAILED")
    return parse_findmnt_json(result.stdout)


def _credential_memfd(username: str, password: str) -> int:
    if (
        not username
        or not password
        or any(character in username for character in ("\n", "\r", "\x00"))
        or any(character in password for character in ("\n", "\r", "\x00"))
    ):
        raise CifsMountError("NAS_SMB:CREDENTIAL_INVALID")
    if not hasattr(os, "memfd_create"):
        raise CifsMountError("NAS_SMB:MEMFD_UNAVAILABLE")
    flags = getattr(os, "MFD_CLOEXEC", 0) | getattr(os, "MFD_ALLOW_SEALING", 0)
    descriptor = os.memfd_create("aibox-nas-credentials", flags)
    try:
        os.write(descriptor, f"username={username}\npassword={password}\n".encode())
        os.lseek(descriptor, 0, os.SEEK_SET)
        seals = (
            getattr(fcntl, "F_SEAL_SEAL", 0)
            | getattr(fcntl, "F_SEAL_SHRINK", 0)
            | getattr(fcntl, "F_SEAL_GROW", 0)
            | getattr(fcntl, "F_SEAL_WRITE", 0)
        )
        add_seals = getattr(fcntl, "F_ADD_SEALS", None)
        if add_seals is None or not seals:
            raise OSError
        fcntl.fcntl(descriptor, add_seals, seals)
        return descriptor
    except Exception:
        os.close(descriptor)
        raise CifsMountError("NAS_SMB:MEMFD_SEAL_FAILED") from None


@contextmanager
def mounted_cifs_share(
    profile: CifsMountProfile,
    *,
    username: str,
    password: str,
    lock_path: Path = Path("/run/aibox-nas-cifs.lock"),
) -> Iterator[Path]:
    """Mount one reviewed whole share for a single explicit host-side sync."""

    require_private_mount_namespace()
    verify_reviewed_cifs_tools()
    try:
        mountpoint = profile.mountpoint.resolve(strict=True)
        if not mountpoint.is_dir() or any(mountpoint.iterdir()):
            raise CifsMountError("NAS_SMB:MOUNTPOINT_NOT_EMPTY")
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except CifsMountError:
        raise
    except OSError:
        raise CifsMountError("NAS_SMB:MOUNTPOINT_UNAVAILABLE") from None

    credential_fd = -1
    mounted = False
    original_upcall_mode: int | None = None
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise CifsMountError("NAS_SMB:MOUNT_BUSY") from None
        if _findmnt_record(profile) is not None:
            raise CifsMountError("NAS_SMB:PREEXISTING_MOUNT")
        upcall_metadata = CIFS_UPCALL_PATH.stat()
        original_upcall_mode = stat.S_IMODE(upcall_metadata.st_mode)
        os.chmod(CIFS_UPCALL_PATH, 0)
        credential_fd = _credential_memfd(username, password)
        result = _run(
            build_mount_command(profile, credential_fd=credential_fd),
            pass_fds=(credential_fd,),
        )
        if result.returncode != 0:
            raise CifsMountError("NAS_SMB:MOUNT_FAILED")
        mounted = True
        record = _findmnt_record(profile)
        if record is None:
            raise CifsMountError("NAS_SMB:MOUNT_RUNTIME_MISMATCH")
        validate_mount_runtime(
            record,
            approved_ipv4=profile.approved_ipv4,
            share_name=profile.share_name,
        )
        yield mountpoint
    finally:
        if mounted:
            result = _run((str(UMOUNT_PATH), str(profile.mountpoint)))
            if result.returncode != 0:
                # Leaving a mount behind is a host-operator fault, never a soft success.
                mounted = True
            else:
                mounted = False
        if credential_fd >= 0:
            os.close(credential_fd)
        if original_upcall_mode is not None:
            try:
                os.chmod(CIFS_UPCALL_PATH, original_upcall_mode)
                if (
                    stat.S_IMODE(CIFS_UPCALL_PATH.stat().st_mode) != original_upcall_mode
                    or _sha256(CIFS_UPCALL_PATH) != CIFS_UPCALL_SHA256
                ):
                    raise OSError
            except OSError:
                raise CifsMountError("NAS_SMB:CIFS_UPCALL_RESTORE_FAILED") from None
        os.close(lock_fd)
        if mounted:
            raise CifsMountError("NAS_SMB:UNMOUNT_FAILED")


def validate_mount_runtime(
    record: Mapping[str, object], *, approved_ipv4: str, share_name: str
) -> None:
    try:
        profile = CifsMountProfile(approved_ipv4, share_name, Path("/unused"))
    except ValueError:
        raise CifsMountError("NAS_SMB:SCOPE_INVALID") from None
    if record.get("source") != profile.source or record.get("fstype") != "cifs":
        raise CifsMountError("NAS_SMB:MOUNT_RUNTIME_MISMATCH")
    raw_options = record.get("options")
    if not isinstance(raw_options, str):
        raise CifsMountError("NAS_SMB:MOUNT_RUNTIME_MISMATCH")
    options = {option.strip() for option in raw_options.split(",") if option.strip()}
    required = {
        "ro", "seal", "nodfs", "nosharesock", "nosuid", "nodev", "noexec",
        "vers=3.1.1", "sec=ntlmssp", "cache=none", f"addr={approved_ipv4}",
    }
    # Linux CIFS accepts the fixed non-default port from build_mount_command(),
    # but Debian 13's findmnt output does not report that option.  Validate it
    # when the kernel exposes it and keep the requested port pinned at command
    # construction time rather than rejecting a correctly mounted share.
    reported_ports = {option for option in options if option.startswith("port=")}
    if (
        not required.issubset(options)
        or "rw" in options
        or (reported_ports and reported_ports != {f"port={profile.port}"})
    ):
        raise CifsMountError("NAS_SMB:MOUNT_RUNTIME_MISMATCH")
