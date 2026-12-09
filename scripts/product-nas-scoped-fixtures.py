"""DEMO-NAS scoped-v2 synthetic source bytes; not a Product acceptance result.

Keep shared Upload fixtures and historical NAS versions unchanged. Publish these
through normal NAS incremental sync, never by editing Product/Runtime records.
"""
from __future__ import annotations

import importlib.util
import io
from pathlib import Path
import re
import sys
import zipfile


FIXTURE_VERSION = "nas-scoped-v2"


def build_fixtures() -> dict[str, bytes]:
    """Reuse existing format templates, with explicit applicability in source text."""
    path = Path(__file__).with_name("product-manual-upload-smoke.py")
    spec = importlib.util.spec_from_file_location("nas_upload_templates", path)
    template = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = template
    spec.loader.exec_module(template)

    with zipfile.ZipFile(io.BytesIO(template._docx_fixture("NAS scoped-v2"))) as archive:
        parts = {name: archive.read(name).decode("utf-8") for name in archive.namelist()}
    old = "NAS scoped-v2. The approved warranty period is three years."
    assert parts["word/document.xml"].count(old) == 1
    parts["word/document.xml"] = parts["word/document.xml"].replace(
        old,
        "設備發生故障時，核准保固期間為十一個月。</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>一般保固期間為三年。",
    )
    handbook = template._deterministic_zip(parts)

    with zipfile.ZipFile(io.BytesIO(template._xlsx_fixture("NAS scoped-v2"))) as archive:
        parts = {name: archive.read(name).decode("utf-8") for name in archive.namelist()}
    sheet = parts["xl/worksheets/sheet1.xml"]
    assert sheet.count("Approved term") == sheet.count("twenty two months") == 1
    parts["xl/worksheets/sheet1.xml"] = sheet.replace(
        "Approved term", "一般保固期間"
    ).replace("twenty two months", "一般保固期間為二十二個月。")
    terms = template._deterministic_zip(parts)

    # Rebuild offsets/stream length, rather than patching bytes in a valid PDF.
    base = template._pdf_fixture("NAS scoped-v2")
    objects = re.findall(rb"\d+ 0 obj\n(.*?)\nendobj\n", base, re.S)
    assert len(objects) == 5
    stream = b"BT /F1 12 Tf 72 700 Td (For general warranty, the approved period is eleven months.) Tj ET"
    objects[3] = f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream"
    output = io.BytesIO()
    output.write(b"%PDF-1.4\n%AIBox\n")
    offsets = []
    for number, payload in enumerate(objects, 1):
        offsets.append(output.tell())
        output.write(f"{number} 0 obj\n".encode() + payload + b"\nendobj\n")
    startxref = output.tell()
    output.write(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        output.write(f"{offset:010d} 00000 n \n".encode())
    output.write(f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{startxref}\n%%EOF\n".encode())
    return {"handbook.docx": handbook, "policy.pdf": output.getvalue(), "terms.xlsx": terms}
