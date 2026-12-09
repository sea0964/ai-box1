from __future__ import annotations

import hashlib
import io
import os
import tempfile
from pathlib import Path

import pytest

from app import original_file_store as store_module
from app.original_file_store import (
    InvalidStorageKey,
    LocalOriginalFileStore,
    OriginalAlreadyExists,
    OriginalStorageUnavailable,
    OriginalTooLarge,
)


STORAGE_KEY = "tenants/t1/documents/d1/versions/v1/original"


def final_path(root: Path, key: str = STORAGE_KEY) -> Path:
    return root.joinpath(*key.split("/"))


def remaining_files(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*") if path.is_file())


class FailingReadStream:
    def __init__(self) -> None:
        self.read_count = 0

    def read(self, size: int = -1) -> bytes:
        self.read_count += 1
        if self.read_count == 1:
            return b"first chunk"
        raise OSError("simulated source read failure")


class PublicationObservingStream:
    def __init__(self, destination: Path, chunks: list[bytes]) -> None:
        self.destination = destination
        self.chunks = iter(chunks)
        self.observations: list[bool] = []

    def read(self, size: int = -1) -> bytes:
        self.observations.append(self.destination.exists())
        return next(self.chunks, b"")


class FailingWriteFile:
    def __init__(self, directory: Path) -> None:
        descriptor, name = tempfile.mkstemp(dir=directory, prefix=".forced-write.", suffix=".tmp")
        self.name = name
        self._file = os.fdopen(descriptor, "w+b")

    def __enter__(self) -> "FailingWriteFile":
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self._file.close()

    def fileno(self) -> int:
        return self._file.fileno()

    def write(self, payload: bytes) -> int:
        raise OSError("simulated destination write failure")

    def flush(self) -> None:
        self._file.flush()


def test_store_counts_and_hashes_multiple_chunks(tmp_path: Path) -> None:
    payload = b"alpha-beta-gamma"
    store = LocalOriginalFileStore(tmp_path, chunk_size=4)

    result = store.store(STORAGE_KEY, io.BytesIO(payload), max_bytes=1024)

    assert result.size_bytes == len(payload)
    assert result.sha256 == hashlib.sha256(payload).hexdigest()
    assert final_path(tmp_path).read_bytes() == payload


def test_open_returns_exact_bytes_and_delete_is_idempotent(tmp_path: Path) -> None:
    store = LocalOriginalFileStore(tmp_path)
    payload = b"authoritative original"
    store.store(STORAGE_KEY, io.BytesIO(payload), max_bytes=1024)

    with store.open(STORAGE_KEY) as opened:
        assert opened.read() == payload

    store.delete(STORAGE_KEY)
    store.delete(STORAGE_KEY)
    assert not final_path(tmp_path).exists()


def test_adapter_allows_empty_content_for_validation_layer_to_reject(tmp_path: Path) -> None:
    store = LocalOriginalFileStore(tmp_path)

    result = store.store(STORAGE_KEY, io.BytesIO(b""), max_bytes=1)

    assert result.size_bytes == 0
    assert result.sha256 == hashlib.sha256(b"").hexdigest()
    assert final_path(tmp_path).read_bytes() == b""


def test_final_object_is_not_visible_until_stream_is_complete(tmp_path: Path) -> None:
    destination = final_path(tmp_path)
    stream = PublicationObservingStream(destination, [b"first", b"second"])
    store = LocalOriginalFileStore(tmp_path, chunk_size=6)

    store.store(STORAGE_KEY, stream, max_bytes=1024)

    assert stream.observations == [False, False, False]
    assert destination.read_bytes() == b"firstsecond"


def test_existing_final_key_is_never_overwritten(tmp_path: Path) -> None:
    destination = final_path(tmp_path)
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"existing immutable bytes")
    store = LocalOriginalFileStore(tmp_path)

    with pytest.raises(OriginalAlreadyExists):
        store.store(STORAGE_KEY, io.BytesIO(b"replacement"), max_bytes=1024)

    assert destination.read_bytes() == b"existing immutable bytes"
    assert remaining_files(tmp_path) == [destination]


def test_oversize_stream_removes_temporary_and_final_files(tmp_path: Path) -> None:
    store = LocalOriginalFileStore(tmp_path, chunk_size=4)

    with pytest.raises(OriginalTooLarge):
        store.store(STORAGE_KEY, io.BytesIO(b"123456789"), max_bytes=8)

    assert remaining_files(tmp_path) == []


def test_read_failure_removes_temporary_and_final_files(tmp_path: Path) -> None:
    store = LocalOriginalFileStore(tmp_path)

    with pytest.raises(OriginalStorageUnavailable):
        store.store(STORAGE_KEY, FailingReadStream(), max_bytes=1024)

    assert remaining_files(tmp_path) == []


def test_write_failure_removes_temporary_and_final_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = LocalOriginalFileStore(tmp_path)

    def failing_temporary_file(**kwargs: object) -> FailingWriteFile:
        return FailingWriteFile(Path(str(kwargs["dir"])))

    monkeypatch.setattr(store_module.tempfile, "NamedTemporaryFile", failing_temporary_file)

    with pytest.raises(OriginalStorageUnavailable):
        store.store(STORAGE_KEY, io.BytesIO(b"payload"), max_bytes=1024)

    assert remaining_files(tmp_path) == []


def test_publication_failure_removes_temporary_and_final_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = LocalOriginalFileStore(tmp_path)

    def fail_link(source: str | bytes | os.PathLike[str], destination: str | bytes | os.PathLike[str]) -> None:
        raise OSError("simulated publication failure")

    monkeypatch.setattr(store_module.os, "link", fail_link)

    with pytest.raises(OriginalStorageUnavailable):
        store.store(STORAGE_KEY, io.BytesIO(b"payload"), max_bytes=1024)

    assert remaining_files(tmp_path) == []


@pytest.mark.parametrize(
    "storage_key",
    [
        "",
        "/absolute/path",
        ".",
        "..",
        "tenants/./document",
        "tenants/../document",
        r"tenants\document",
        "tenants//document",
    ],
)
def test_invalid_storage_keys_are_rejected(tmp_path: Path, storage_key: str) -> None:
    store = LocalOriginalFileStore(tmp_path)

    with pytest.raises(InvalidStorageKey):
        store.store(storage_key, io.BytesIO(b"payload"), max_bytes=1024)

    assert remaining_files(tmp_path) == []
