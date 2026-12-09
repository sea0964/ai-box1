from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from app.nas_smb_hero_profile import NAS_SMB_HERO_SCOPE_REF


_MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


class MountedShareError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("Mounted share scan failed.")


@dataclass(frozen=True)
class MountedShareFile:
    source_item_id: str
    basename: str
    source_path: str
    media_type: str
    size_bytes: int
    modified_at: datetime
    content_sha256: str
    device: int
    inode: int
    modified_ns: int


@dataclass(frozen=True)
class MountedShareScan:
    scope_ref: str
    files: tuple[MountedShareFile, ...]
    skipped: int


@dataclass(frozen=True)
class MaterializedShareFile:
    source_item_id: str
    basename: str
    source_path: str
    media_type: str
    size_bytes: int
    modified_at: datetime
    content_sha256: str
    materialized_path: Path


@dataclass(frozen=True)
class MaterializedShareSnapshot:
    scope_ref: str
    files: tuple[MaterializedShareFile, ...]
    snapshot_sha256: str
    root: Path

    def cleanup(self) -> None:
        if not self.root.exists():
            return
        try:
            os.chmod(self.root, 0o700)
            for item in self.files:
                try:
                    os.chmod(item.materialized_path, 0o600)
                except FileNotFoundError:
                    continue
            shutil.rmtree(self.root)
        except FileNotFoundError:
            return
        except OSError:
            raise MountedShareError("NAS_SMB:SNAPSHOT_CLEANUP_FAILED") from None


class MountedShareAdapter:
    def __init__(self, root: Path, *, expected_scope_ref: str, max_file_bytes: int) -> None:
        self._root = root.resolve(strict=True)
        if not self._root.is_dir():
            raise MountedShareError("NAS_SMB:ROOT_UNAVAILABLE")
        if expected_scope_ref != NAS_SMB_HERO_SCOPE_REF:
            raise ValueError("expected_scope_ref is invalid")
        if isinstance(max_file_bytes, bool) or max_file_bytes <= 0:
            raise ValueError("max_file_bytes is invalid")
        self.expected_scope_ref = expected_scope_ref
        self._max_file_bytes = max_file_bytes

    @staticmethod
    def _validate_name(name: str) -> None:
        if (
            not name
            or name in {".", ".."}
            or "/" in name
            or "\\" in name
            or "\x00" in name
            or len(name.encode("utf-8")) > 255
        ):
            raise MountedShareError("NAS_SMB:UNSAFE_ENTRY")

    @staticmethod
    def _hash_descriptor(descriptor: int) -> str:
        digest = hashlib.sha256()
        while chunk := os.read(descriptor, 1024 * 1024):
            digest.update(chunk)
        os.lseek(descriptor, 0, os.SEEK_SET)
        return digest.hexdigest()

    def _open_exact(self, root_fd: int, name: str) -> tuple[int, os.stat_result]:
        flags = os.O_RDONLY | os.O_CLOEXEC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            descriptor = os.open(name, flags, dir_fd=root_fd)
            metadata = os.fstat(descriptor)
        except OSError:
            raise MountedShareError("NAS_SMB:UNSAFE_ENTRY") from None
        if not stat.S_ISREG(metadata.st_mode):
            os.close(descriptor)
            raise MountedShareError("NAS_SMB:UNSAFE_ENTRY")
        return descriptor, metadata

    def scan_direct_regular_files(self) -> MountedShareScan:
        files: list[MountedShareFile] = []
        skipped = 0
        root_fd = os.open(self._root, os.O_RDONLY | os.O_CLOEXEC)
        try:
            with os.scandir(self._root) as entries:
                for entry in sorted(entries, key=lambda candidate: candidate.name):
                    self._validate_name(entry.name)
                    if entry.is_symlink():
                        raise MountedShareError("NAS_SMB:UNSAFE_ENTRY")
                    media_type = _MEDIA_TYPES.get(Path(entry.name).suffix.lower())
                    if not entry.is_file(follow_symlinks=False) or media_type is None:
                        raise MountedShareError("NAS_SMB:UNAPPROVED_SHARE_ENTRY")
                    descriptor, before = self._open_exact(root_fd, entry.name)
                    try:
                        if before.st_size > self._max_file_bytes:
                            raise MountedShareError("NAS_SMB:FILE_TOO_LARGE")
                        digest = self._hash_descriptor(descriptor)
                        after = os.fstat(descriptor)
                    finally:
                        os.close(descriptor)
                    if (
                        before.st_dev,
                        before.st_ino,
                        before.st_size,
                        before.st_mtime_ns,
                    ) != (
                        after.st_dev,
                        after.st_ino,
                        after.st_size,
                        after.st_mtime_ns,
                    ):
                        raise MountedShareError("NAS_SMB:SOURCE_CHANGED_DURING_SCAN")
                    files.append(
                        MountedShareFile(
                            source_item_id=entry.name,
                            basename=entry.name,
                            source_path=f"/{entry.name}",
                            media_type=media_type,
                            size_bytes=before.st_size,
                            modified_at=datetime.fromtimestamp(before.st_mtime, timezone.utc),
                            content_sha256=digest,
                            device=before.st_dev,
                            inode=before.st_ino,
                            modified_ns=before.st_mtime_ns,
                        )
                    )
        finally:
            os.close(root_fd)
        return MountedShareScan(self.expected_scope_ref, tuple(files), skipped)

    def materialize_snapshot(self, scratch_directory: Path) -> MaterializedShareSnapshot:
        scan = self.scan_direct_regular_files()
        scratch = scratch_directory.resolve(strict=True)
        if not scratch.is_dir():
            raise MountedShareError("NAS_SMB:SCRATCH_UNAVAILABLE")
        root = Path(tempfile.mkdtemp(dir=scratch, prefix=".aibox-nas-snapshot-"))
        materialized: list[MaterializedShareFile] = []
        try:
            os.chmod(root, 0o700)
            for item in scan.files:
                with self.materialize_exact_file(item, root) as temporary:
                    destination = root / item.basename
                    os.replace(temporary, destination)
                    os.chmod(destination, 0o400)
                    materialized.append(
                        MaterializedShareFile(
                            source_item_id=item.source_item_id,
                            basename=item.basename,
                            source_path=item.source_path,
                            media_type=item.media_type,
                            size_bytes=item.size_bytes,
                            modified_at=item.modified_at,
                            content_sha256=item.content_sha256,
                            materialized_path=destination,
                        )
                    )
            manifest = [
                {
                    "content_sha256": item.content_sha256,
                    "size_bytes": item.size_bytes,
                    "source_item_id": item.source_item_id,
                }
                for item in materialized
            ]
            digest = hashlib.sha256(
                json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            os.chmod(root, 0o500)
            return MaterializedShareSnapshot(
                scope_ref=scan.scope_ref,
                files=tuple(materialized),
                snapshot_sha256=digest,
                root=root,
            )
        except Exception:
            try:
                os.chmod(root, 0o700)
                for child in root.iterdir():
                    os.chmod(child, 0o600)
                shutil.rmtree(root)
            except OSError:
                pass
            raise

    @contextmanager
    def materialize_exact_file(self, item: MountedShareFile, scratch_directory: Path) -> Iterator[Path]:
        self._validate_name(item.basename)
        scratch = scratch_directory.resolve(strict=True)
        if not scratch.is_dir():
            raise MountedShareError("NAS_SMB:SCRATCH_UNAVAILABLE")
        root_fd = os.open(self._root, os.O_RDONLY | os.O_CLOEXEC)
        descriptor = -1
        output_fd = -1
        output_path: Path | None = None
        try:
            descriptor, metadata = self._open_exact(root_fd, item.basename)
            if (
                metadata.st_dev,
                metadata.st_ino,
                metadata.st_size,
                metadata.st_mtime_ns,
            ) != (item.device, item.inode, item.size_bytes, item.modified_ns):
                raise MountedShareError("NAS_SMB:SOURCE_CHANGED_DURING_SCAN")
            output_fd, raw_path = tempfile.mkstemp(dir=scratch, prefix=".aibox-nas-", suffix=".original")
            output_path = Path(raw_path)
            os.fchmod(output_fd, 0o600)
            digest = hashlib.sha256()
            copied = 0
            while chunk := os.read(descriptor, 1024 * 1024):
                copied += len(chunk)
                if copied > self._max_file_bytes:
                    raise MountedShareError("NAS_SMB:FILE_TOO_LARGE")
                digest.update(chunk)
                os.write(output_fd, chunk)
            os.fsync(output_fd)
            after = os.fstat(descriptor)
            if (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                copied,
                digest.hexdigest(),
            ) != (
                item.device,
                item.inode,
                item.size_bytes,
                item.modified_ns,
                item.size_bytes,
                item.content_sha256,
            ):
                raise MountedShareError("NAS_SMB:SOURCE_CHANGED_DURING_SCAN")
            os.close(output_fd)
            output_fd = -1
            yield output_path
        finally:
            for candidate in (descriptor, output_fd, root_fd):
                if candidate >= 0:
                    try:
                        os.close(candidate)
                    except OSError:
                        pass
            if output_path is not None:
                try:
                    output_path.unlink(missing_ok=True)
                except OSError:
                    pass
