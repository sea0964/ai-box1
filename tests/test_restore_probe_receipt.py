from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest

from app.restore_probe_receipt import ProbeReceiptError, write_probe_receipt


def test_probe_process_writes_private_closed_non_overwriting_receipt(tmp_path: Path) -> None:
    probe_root = tmp_path / "probes"
    probe_root.mkdir(mode=0o700)
    output = probe_root / "product-state.json"
    restore_test_id = str(uuid4())

    write_probe_receipt(output, restore_test_id, "PRODUCT_STATE")

    assert json.loads(output.read_bytes()) == {
        "completed_at": json.loads(output.read_bytes())["completed_at"],
        "probe_type": "PRODUCT_STATE",
        "restore_test_id": restore_test_id,
        "status": "PASS",
    }
    assert output.stat().st_mode & 0o077 == 0
    with pytest.raises(FileExistsError):
        write_probe_receipt(output, restore_test_id, "PRODUCT_STATE")


@pytest.mark.parametrize("probe_type", ["UNKNOWN", "", "product_state"])
def test_probe_receipt_rejects_unknown_type(tmp_path: Path, probe_type: str) -> None:
    probe_root = tmp_path / "probes"
    probe_root.mkdir(mode=0o700)
    with pytest.raises(ProbeReceiptError):
        write_probe_receipt(probe_root / "receipt.json", str(uuid4()), probe_type)


def test_probe_receipt_rejects_relative_symlink_and_permissive_parent(tmp_path: Path) -> None:
    with pytest.raises(ProbeReceiptError):
        write_probe_receipt(Path("relative.json"), str(uuid4()), "PRODUCT_STATE")

    unsafe = tmp_path / "unsafe"
    unsafe.mkdir(mode=0o755)
    with pytest.raises(ProbeReceiptError):
        write_probe_receipt(unsafe / "receipt.json", str(uuid4()), "PRODUCT_STATE")

    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    link = private / "link.json"
    link.symlink_to(private / "real.json")
    with pytest.raises(ProbeReceiptError):
        write_probe_receipt(link, str(uuid4()), "PRODUCT_STATE")
