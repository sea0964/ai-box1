from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import BinaryIO, Protocol, runtime_checkable

from app.config import get_settings


class OriginalFileStoreError(Exception):
    """Base class for bounded Original FileStore failures."""


class InvalidStorageKey(OriginalFileStoreError):
    """The caller supplied a key outside the internal relative-key contract."""


class OriginalAlreadyExists(OriginalFileStoreError):
    """An immutable object already exists at the generated final key."""


class OriginalTooLarge(OriginalFileStoreError):
    """The original stream exceeded the configured byte limit."""


class OriginalStorageUnavailable(OriginalFileStoreError):
    """The backing store could not complete a requested operation."""


@dataclass(frozen=True)
class StoredOriginal:
    size_bytes: int
    sha256: str


@runtime_checkable
class OriginalFileStore(Protocol):
    def store(
        self,
        storage_key: str,
        binary_stream: BinaryIO,
        max_bytes: int,
    ) -> StoredOriginal: ...

    def open(self, storage_key: str) -> BinaryIO: ...

    def delete(self, storage_key: str) -> None: ...


class LocalOriginalFileStore:
    def __init__(self, root: Path, *, chunk_size: int = 1024 * 1024) -> None:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        self.root = root.resolve()
        self.chunk_size = chunk_size

    def store(
        self,
        storage_key: str,
        binary_stream: BinaryIO,
        max_bytes: int,
    ) -> StoredOriginal:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")

        final_path = self._path_for(storage_key)
        temporary_path: Path | None = None
        published = False

        try:
            final_path.parent.mkdir(parents=True, mode=0o750, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w+b",
                dir=final_path.parent,
                prefix=f".{final_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                os.fchmod(temporary.fileno(), 0o640)
                digest = hashlib.sha256()
                size_bytes = 0

                while True:
                    chunk = binary_stream.read(self.chunk_size)
                    if not chunk:
                        break
                    if not isinstance(chunk, bytes):
                        raise TypeError("original stream must return bytes")

                    size_bytes += len(chunk)
                    if size_bytes > max_bytes:
                        raise OriginalTooLarge("original exceeds configured byte limit")
                    digest.update(chunk)
                    temporary.write(chunk)

                temporary.flush()
                os.fsync(temporary.fileno())

            try:
                os.link(temporary_path, final_path)
            except FileExistsError as exc:
                raise OriginalAlreadyExists("immutable original already exists") from exc
            published = True
            temporary_path.unlink()
            temporary_path = None
            self._fsync_directory(final_path.parent)

            return StoredOriginal(size_bytes=size_bytes, sha256=digest.hexdigest())
        except (InvalidStorageKey, OriginalAlreadyExists, OriginalTooLarge):
            raise
        except Exception as exc:
            if published:
                try:
                    final_path.unlink(missing_ok=True)
                    self._fsync_directory(final_path.parent)
                except OSError:
                    pass
            raise OriginalStorageUnavailable("original storage operation failed") from exc
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def open(self, storage_key: str) -> BinaryIO:
        path = self._path_for(storage_key)
        try:
            return path.open("rb")
        except OSError as exc:
            raise OriginalStorageUnavailable("original storage operation failed") from exc

    def delete(self, storage_key: str) -> None:
        path = self._path_for(storage_key)
        try:
            path.unlink()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise OriginalStorageUnavailable("original storage operation failed") from exc

        try:
            self._fsync_directory(path.parent)
        except OSError as exc:
            raise OriginalStorageUnavailable("original storage operation failed") from exc

    def _path_for(self, storage_key: str) -> Path:
        if (
            not storage_key
            or storage_key.startswith("/")
            or "\\" in storage_key
        ):
            raise InvalidStorageKey("storage key must be a relative POSIX path")

        parts = storage_key.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise InvalidStorageKey("storage key contains an invalid path component")

        candidate = self.root.joinpath(*parts).resolve(strict=False)
        if not candidate.is_relative_to(self.root):
            raise InvalidStorageKey("storage key escapes the configured root")
        return candidate

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


@lru_cache
def get_original_file_store() -> OriginalFileStore:
    return LocalOriginalFileStore(get_settings().original_filestore_root)
