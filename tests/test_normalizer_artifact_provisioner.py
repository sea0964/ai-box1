from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.normalizer_artifact_provisioner import (
    ArtifactDownloadRequest,
    ArtifactProvisioningError,
    provision_normalizer_artifacts,
)


class FakeTransport:
    def __init__(self, payloads: dict[tuple[str, str, str], bytes]) -> None:
        self.payloads = payloads
        self.calls: list[ArtifactDownloadRequest] = []

    def fetch(self, request: ArtifactDownloadRequest, destination: Path) -> None:
        self.calls.append(request)
        try:
            payload = self.payloads[(request.source, request.revision, request.path)]
        except KeyError as exc:
            raise ArtifactProvisioningError("missing test artifact") from exc
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _manifest(tmp_path: Path, *, unsafe_path: str | None = None) -> tuple[Path, dict]:
    payloads = {
        ("test/tokenizer", "a" * 40, "tokenizer.json"): b"tokenizer",
        ("test/layout", "b" * 40, "config.json"): b"layout",
        ("test/table", "c" * 40, "model.bin"): b"table",
        ("rapidocr", "3.9.2", "det.onnx"): b"rapidocr",
    }
    tokenizer_path = unsafe_path or "tokenizer.json"
    manifest = {
        "schema_version": 1,
        "tokenizer": {
            "source": "test/tokenizer",
            "revision": "a" * 40,
            "directory": ".",
            "files": {tokenizer_path: _digest(b"tokenizer")},
        },
        "layout": {
            "source": "test/layout",
            "revision": "b" * 40,
            "directory": "layout",
            "files": {"config.json": _digest(b"layout")},
        },
        "tableformer": {
            "source": "test/table",
            "revision": "c" * 40,
            "directory": "table",
            "files": {"model.bin": _digest(b"table")},
        },
        "rapidocr": {
            "source": "rapidocr",
            "revision": "3.9.2",
            "directory": "RapidOcr",
            "files": {"det.onnx": _digest(b"rapidocr")},
        },
    }
    manifest_path = tmp_path / "normalizer-artifacts.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return manifest_path, payloads


def _provision(
    tmp_path: Path,
    transport: FakeTransport,
    manifest_path: Path,
) -> tuple[Path, Path]:
    tokenizer_root = tmp_path / "tokenizer"
    artifacts_root = tmp_path / "docling"
    provision_normalizer_artifacts(
        manifest_path=manifest_path,
        tokenizer_root=tokenizer_root,
        docling_artifacts_root=artifacts_root,
        transport=transport,
    )
    return tokenizer_root, artifacts_root


def test_provisions_and_reuses_only_digest_verified_files(tmp_path: Path) -> None:
    manifest_path, payloads = _manifest(tmp_path)
    transport = FakeTransport(payloads)

    tokenizer_root, artifacts_root = _provision(tmp_path, transport, manifest_path)

    assert (tokenizer_root / "tokenizer.json").read_bytes() == b"tokenizer"
    assert (artifacts_root / "layout" / "config.json").read_bytes() == b"layout"
    assert (artifacts_root / "table" / "model.bin").read_bytes() == b"table"
    assert (artifacts_root / "RapidOcr" / "det.onnx").read_bytes() == b"rapidocr"
    assert len(transport.calls) == 4

    second_transport = FakeTransport({})
    second_result = provision_normalizer_artifacts(
        manifest_path=manifest_path,
        tokenizer_root=tokenizer_root,
        docling_artifacts_root=artifacts_root,
        transport=second_transport,
    )
    assert second_transport.calls == []
    assert second_result.provisioned_sets == 0
    assert second_result.reused_sets == 4


def test_wrong_download_digest_fails_without_publishing_or_staging(tmp_path: Path) -> None:
    manifest_path, payloads = _manifest(tmp_path)
    payloads[("test/layout", "b" * 40, "config.json")] = b"wrong"

    with pytest.raises(ArtifactProvisioningError, match="digest"):
        _provision(tmp_path, FakeTransport(payloads), manifest_path)

    assert not (tmp_path / "tokenizer" / "tokenizer.json").exists()
    assert not (tmp_path / "docling" / "layout" / "config.json").exists()
    assert list(tmp_path.rglob(".aibox-staging-*")) == []


def test_missing_or_truncated_artifact_fails_closed(tmp_path: Path) -> None:
    manifest_path, payloads = _manifest(tmp_path)
    del payloads[("test/table", "c" * 40, "model.bin")]

    with pytest.raises(ArtifactProvisioningError, match="missing test artifact"):
        _provision(tmp_path, FakeTransport(payloads), manifest_path)

    assert list(tmp_path.rglob(".aibox-staging-*")) == []


def test_existing_wrong_digest_is_not_overwritten(tmp_path: Path) -> None:
    manifest_path, payloads = _manifest(tmp_path)
    tokenizer_root = tmp_path / "tokenizer"
    tokenizer_root.mkdir()
    existing = tokenizer_root / "tokenizer.json"
    existing.write_bytes(b"customer-state")

    with pytest.raises(ArtifactProvisioningError, match="existing artifact"):
        _provision(tmp_path, FakeTransport(payloads), manifest_path)

    assert existing.read_bytes() == b"customer-state"


@pytest.mark.parametrize("unsafe_path", ["../escape", "/absolute", "a\\b"])
def test_unsafe_manifest_paths_are_rejected(tmp_path: Path, unsafe_path: str) -> None:
    manifest_path, payloads = _manifest(tmp_path, unsafe_path=unsafe_path)

    with pytest.raises(ArtifactProvisioningError, match="manifest"):
        _provision(tmp_path, FakeTransport(payloads), manifest_path)

    assert not (tmp_path.parent / "escape").exists()
