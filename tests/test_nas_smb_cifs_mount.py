from __future__ import annotations

import fcntl
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import nas_smb_cifs_mount as mount_module
from app.nas_smb_cifs_mount import (
    CifsMountError,
    CifsMountProfile,
    build_mount_command,
    parse_findmnt_json,
    require_private_mount_namespace,
    mounted_cifs_share,
    verify_reviewed_cifs_tools,
    validate_mount_runtime,
)


def test_profile_is_exact_numeric_ipv4_and_options_are_not_caller_controlled(tmp_path: Path) -> None:
    profile = CifsMountProfile(
        approved_ipv4="127.0.0.1",
        share_name="aibox-demo-nas",
        mountpoint=tmp_path,
    )
    assert profile.source == "//127.0.0.1/aibox-demo-nas"
    assert profile.port == 14445
    assert profile.mount_options == (
        "vers=3.1.1", "sec=ntlmssp", "seal", "ro", "nodfs",
        "ip=127.0.0.1", "port=14445", "nosharesock", "cache=none", "nosuid", "nodev", "noexec",
    )
    with pytest.raises(ValueError):
        CifsMountProfile(approved_ipv4="10.20.30.40", share_name="aibox-demo-nas", mountpoint=tmp_path)


def test_runtime_mount_validation_fails_closed() -> None:
    record = {
        "source": "//127.0.0.1/aibox-demo-nas",
        "fstype": "cifs",
        "options": "ro,nosuid,nodev,noexec,vers=3.1.1,sec=ntlmssp,cache=none,addr=127.0.0.1,port=14445,seal,nodfs,nosharesock",
    }
    validate_mount_runtime(record, approved_ipv4="127.0.0.1", share_name="aibox-demo-nas")
    for bad in (
        {**record, "source": "//127.0.0.1/other"},
        {**record, "options": record["options"].replace("ro,", "rw,")},
        {**record, "options": record["options"].replace("nodfs,", "")},
        {**record, "options": record["options"].replace("addr=127.0.0.1", "addr=127.0.0.2")},
        {**record, "options": record["options"].replace("port=14445", "port=445")},
    ):
        with pytest.raises(CifsMountError):
            validate_mount_runtime(bad, approved_ipv4="127.0.0.1", share_name="aibox-demo-nas")


def test_runtime_mount_validation_accepts_debian_findmnt_without_nondefault_port() -> None:
    """Linux CIFS keeps the requested port internally but omits it from findmnt."""

    record = {
        "source": "//127.0.0.1/aibox-demo-nas",
        "fstype": "cifs",
        "options": (
            "ro,nosuid,nodev,noexec,relatime,vers=3.1.1,sec=ntlmssp,cache=none,"
            "addr=127.0.0.1,seal,nodfs,nosharesock"
        ),
    }

    validate_mount_runtime(
        record,
        approved_ipv4="127.0.0.1",
        share_name="aibox-demo-nas",
    )


def test_mount_command_uses_sealed_descriptor_and_fixed_reviewed_options(
    tmp_path: Path,
) -> None:
    profile = CifsMountProfile("127.0.0.1", "aibox-demo-nas", tmp_path)
    command = build_mount_command(profile, credential_fd=17)
    assert command == (
        "/usr/sbin/mount.cifs",
        "//127.0.0.1/aibox-demo-nas",
        str(tmp_path),
        "-o",
        "vers=3.1.1,sec=ntlmssp,seal,ro,nodfs,ip=127.0.0.1,port=14445,"
        "nosharesock,cache=none,nosuid,nodev,noexec,credentials=/proc/self/fd/17",
    )
    serialized = " ".join(command)
    assert "username=" not in serialized
    assert "password=" not in serialized


def test_findmnt_json_requires_one_exact_record() -> None:
    payload = (
        '{"filesystems":[{"source":"//127.0.0.1/aibox-demo-nas",'
        '"fstype":"cifs","options":"ro,nosuid,nodev,noexec,vers=3.1.1,'
        'sec=ntlmssp,cache=none,addr=127.0.0.1,port=14445,seal,nodfs,nosharesock"}]}'
    )
    record = parse_findmnt_json(payload)
    validate_mount_runtime(record, approved_ipv4="127.0.0.1", share_name="aibox-demo-nas")
    for invalid in ('{}', '{"filesystems":[]}', '{"filesystems":[{},{}]}', 'not-json'):
        with pytest.raises(CifsMountError):
            parse_findmnt_json(invalid)


def test_findmnt_inspection_requires_the_exact_mountpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    observed: list[tuple[str, ...]] = []

    def run(command, *, pass_fds=()):
        observed.append(tuple(command))
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(mount_module, "_run", run)
    profile = CifsMountProfile("127.0.0.1", "aibox-demo-nas", tmp_path)

    assert mount_module._findmnt_record(profile) is None
    assert observed == [
        (
            str(mount_module.FINDMNT_PATH),
            "--json",
            "--mountpoint",
            str(tmp_path),
            "--output",
            "SOURCE,FSTYPE,OPTIONS",
        )
    ]


def test_private_mount_namespace_requires_distinct_namespace_and_private_root(
    tmp_path: Path,
) -> None:
    self_ns = tmp_path / "self-ns"
    init_ns = tmp_path / "init-ns"
    self_ns.write_text("self", encoding="utf-8")
    init_ns.write_text("init", encoding="utf-8")
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text("1 0 0:1 / / rw - ext4 /dev/root rw\n", encoding="utf-8")
    require_private_mount_namespace(
        self_namespace=self_ns,
        init_namespace=init_ns,
        mountinfo=mountinfo,
    )
    mountinfo.write_text("1 0 0:1 / / rw shared:1 - ext4 /dev/root rw\n", encoding="utf-8")
    with pytest.raises(CifsMountError) as exc_info:
        require_private_mount_namespace(
            self_namespace=self_ns,
            init_namespace=init_ns,
            mountinfo=mountinfo,
        )
    assert exc_info.value.code == "NAS_SMB:PRIVATE_MOUNT_NAMESPACE_REQUIRED"
    with pytest.raises(CifsMountError):
        require_private_mount_namespace(
            self_namespace=self_ns,
            init_namespace=self_ns,
            mountinfo=mountinfo,
        )


def test_reviewed_tool_hashes_fail_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mount_tool = tmp_path / "mount.cifs"
    upcall_tool = tmp_path / "cifs.upcall"
    mount_tool.write_bytes(b"mount")
    upcall_tool.write_bytes(b"upcall")
    monkeypatch.setattr(
        mount_module,
        "MOUNT_CIFS_SHA256",
        hashlib.sha256(b"mount").hexdigest(),
    )
    monkeypatch.setattr(
        mount_module,
        "CIFS_UPCALL_SHA256",
        hashlib.sha256(b"upcall").hexdigest(),
    )
    verify_reviewed_cifs_tools(
        mount_cifs_path=mount_tool,
        cifs_upcall_path=upcall_tool,
    )
    upcall_tool.write_bytes(b"tampered")
    with pytest.raises(CifsMountError) as exc_info:
        verify_reviewed_cifs_tools(
            mount_cifs_path=mount_tool,
            cifs_upcall_path=upcall_tool,
        )
    assert exc_info.value.code == "NAS_SMB:CIFS_TOOL_MISMATCH"


def _mount_fixture(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    unmount_returncode: int = 0,
    restore_hash_matches: bool = True,
):
    mountpoint = tmp_path / "mountpoint"
    mountpoint.mkdir(parents=True)
    upcall = tmp_path / "cifs.upcall"
    upcall.write_bytes(b"upcall")
    os.chmod(upcall, 0o755)
    monkeypatch.setattr(mount_module, "CIFS_UPCALL_PATH", upcall)
    monkeypatch.setattr(
        mount_module,
        "CIFS_UPCALL_SHA256",
        hashlib.sha256(b"upcall").hexdigest(),
    )
    monkeypatch.setattr(mount_module, "require_private_mount_namespace", lambda: None)
    monkeypatch.setattr(mount_module, "verify_reviewed_cifs_tools", lambda: None)
    credential_file = tmp_path / "credential"
    credential_file.write_bytes(b"fixture")
    monkeypatch.setattr(
        mount_module,
        "_credential_memfd",
        lambda _username, _password: os.open(credential_file, os.O_RDONLY),
    )
    records = iter(
        [
            None,
            {
                "source": "//127.0.0.1/aibox-demo-nas",
                "fstype": "cifs",
                "options": (
                    "ro,nosuid,nodev,noexec,vers=3.1.1,sec=ntlmssp,cache=none,"
                    "addr=127.0.0.1,port=14445,seal,nodfs,nosharesock"
                ),
            },
        ]
    )
    monkeypatch.setattr(mount_module, "_findmnt_record", lambda _profile: next(records))

    def run(command, *, pass_fds=()):
        if command[0] == str(mount_module.UMOUNT_PATH):
            return SimpleNamespace(returncode=unmount_returncode, stdout="", stderr="")
        assert pass_fds
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(mount_module, "_run", run)
    if not restore_hash_matches:
        monkeypatch.setattr(mount_module, "_sha256", lambda _path: "0" * 64)
    return CifsMountProfile("127.0.0.1", "aibox-demo-nas", mountpoint), upcall


def test_mount_restores_upcall_and_reports_unmount_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    profile, upcall = _mount_fixture(monkeypatch, tmp_path)
    with mounted_cifs_share(
        profile,
        username="fixture",
        password="secret",
        lock_path=tmp_path / "mount.lock",
    ) as mounted:
        assert mounted == profile.mountpoint
        assert oct(upcall.stat().st_mode & 0o777) == "0o0"
    assert oct(upcall.stat().st_mode & 0o777) == "0o755"

    profile, _ = _mount_fixture(monkeypatch, tmp_path / "failure", unmount_returncode=1)
    with pytest.raises(CifsMountError) as exc_info:
        with mounted_cifs_share(
            profile,
            username="fixture",
            password="secret",
            lock_path=(tmp_path / "failure" / "mount.lock"),
        ):
            pass
    assert exc_info.value.code == "NAS_SMB:UNMOUNT_FAILED"


def test_mount_reports_upcall_restore_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    profile, _ = _mount_fixture(
        monkeypatch,
        tmp_path,
        restore_hash_matches=False,
    )
    with pytest.raises(CifsMountError) as exc_info:
        with mounted_cifs_share(
            profile,
            username="fixture",
            password="secret",
            lock_path=tmp_path / "mount.lock",
        ):
            pass
    assert exc_info.value.code == "NAS_SMB:CIFS_UPCALL_RESTORE_FAILED"


def test_mount_rejects_contended_lock_before_mount(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    profile, _ = _mount_fixture(monkeypatch, tmp_path)
    lock_path = tmp_path / "mount.lock"
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(CifsMountError) as exc_info:
            with mounted_cifs_share(
                profile,
                username="fixture",
                password="secret",
                lock_path=lock_path,
            ):
                pass
        assert exc_info.value.code == "NAS_SMB:MOUNT_BUSY"
    finally:
        os.close(lock_fd)
