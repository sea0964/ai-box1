from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.nas_smb_mounted_share_adapter import MountedShareAdapter, MountedShareError


@pytest.fixture
def share(tmp_path: Path) -> Path:
    (tmp_path / "a.pdf").write_bytes(b"pdf")
    (tmp_path / "b.docx").write_bytes(b"docx")
    (tmp_path / "c.xlsx").write_bytes(b"xlsx")
    (tmp_path / "d.pptx").write_bytes(b"pptx")
    return tmp_path


def test_scan_is_non_recursive_stable_and_hashes_actual_bytes(share: Path) -> None:
    adapter = MountedShareAdapter(share, expected_scope_ref="cifs://127.0.0.1:14445/aibox-demo-nas", max_file_bytes=1024)
    result = adapter.scan_direct_regular_files()
    assert [item.source_item_id for item in result.files] == ["a.pdf", "b.docx", "c.xlsx", "d.pptx"]
    assert result.skipped == 0
    assert result.files[0].source_path == "/a.pdf"
    assert result.files[0].content_sha256 == "c35b21d6ca39aa7cc3b79a705d989f1a6e88b99ab43988d74048799e3db926a3"


@pytest.mark.parametrize("entry_kind", ["directory", "unsupported"])
def test_unapproved_direct_entry_fails_complete_scan(share: Path, entry_kind: str) -> None:
    if entry_kind == "directory":
        (share / "nested").mkdir()
    else:
        (share / "skip.txt").write_text("skip", encoding="utf-8")
    adapter = MountedShareAdapter(
        share,
        expected_scope_ref="cifs://127.0.0.1:14445/aibox-demo-nas",
        max_file_bytes=1024,
    )
    with pytest.raises(MountedShareError) as exc_info:
        adapter.scan_direct_regular_files()
    assert exc_info.value.code == "NAS_SMB:UNAPPROVED_SHARE_ENTRY"


def test_symlink_is_never_followed_and_oversize_aborts(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside.pdf"
    outside.write_bytes(b"outside")
    os.symlink(outside, tmp_path / "link.pdf")
    adapter = MountedShareAdapter(tmp_path, expected_scope_ref="cifs://127.0.0.1:14445/aibox-demo-nas", max_file_bytes=3)
    with pytest.raises(MountedShareError) as exc_info:
        adapter.scan_direct_regular_files()
    assert exc_info.value.code == "NAS_SMB:UNSAFE_ENTRY"
    (tmp_path / "link.pdf").unlink()
    (tmp_path / "large.pdf").write_bytes(b"1234")
    with pytest.raises(MountedShareError) as exc_info:
        adapter.scan_direct_regular_files()
    assert exc_info.value.code == "NAS_SMB:FILE_TOO_LARGE"


def test_materialize_revalidates_exact_item_and_uses_nofollow(share: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    adapter = MountedShareAdapter(share, expected_scope_ref="cifs://127.0.0.1:14445/aibox-demo-nas", max_file_bytes=1024)
    item = adapter.scan_direct_regular_files().files[0]
    scratch = tmp_path_factory.mktemp("scratch")
    with adapter.materialize_exact_file(item, scratch) as path:
        assert path.read_bytes() == b"pdf"
        assert path.parent == scratch
    assert list(scratch.iterdir()) == []


def test_materialized_snapshot_survives_share_unavailability_and_is_cleanable(
    share: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    scratch = tmp_path_factory.mktemp("snapshot")
    adapter = MountedShareAdapter(
        share,
        expected_scope_ref="cifs://127.0.0.1:14445/aibox-demo-nas",
        max_file_bytes=1024,
    )
    snapshot = adapter.materialize_snapshot(scratch)
    for source in tuple(share.iterdir()):
        source.unlink()
    assert [item.materialized_path.read_bytes() for item in snapshot.files] == [
        b"pdf", b"docx", b"xlsx", b"pptx"
    ]
    assert len(snapshot.snapshot_sha256) == 64
    snapshot.cleanup()
    assert not snapshot.root.exists()
