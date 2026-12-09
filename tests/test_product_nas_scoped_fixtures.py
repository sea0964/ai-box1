from __future__ import annotations

import importlib.util
import io
from pathlib import Path
import re
import zipfile
from xml.etree import ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]


def test_nas_fixtures_have_explicit_source_conditions_and_stable_bytes():
    path = ROOT / "scripts/product-nas-scoped-fixtures.py"
    assert path.exists(), "NAS needs a separate scoped fixture factory; preserve Upload"
    spec = importlib.util.spec_from_file_location("nas_scoped_fixtures", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fixtures = module.build_fixtures()
    assert fixtures == module.build_fixtures()
    assert set(fixtures) == {"handbook.docx", "policy.pdf", "terms.xlsx"}
    with zipfile.ZipFile(io.BytesIO(fixtures["handbook.docx"])) as docx:
        root = ET.fromstring(docx.read("word/document.xml"))
        texts = [node.text for node in root.iter() if node.tag.endswith("}t")]
    assert "設備發生故障時，核准保固期間為十一個月。" in texts
    assert "一般保固期間為三年。" in texts
    assert not any("The approved warranty period" in text for text in texts)
    with zipfile.ZipFile(io.BytesIO(fixtures["terms.xlsx"])) as xlsx:
        root = ET.fromstring(xlsx.read("xl/worksheets/sheet1.xml"))
        texts = [node.text for node in root.iter() if node.tag.endswith("}t")]
    assert "一般保固期間" in texts
    assert "一般保固期間為二十二個月。" in texts
    assert "Approved term" not in texts
    pdf = fixtures["policy.pdf"]
    assert b"For general warranty, the approved period is eleven months." in pdf
    start = int(re.search(rb"startxref\n(\d+)", pdf).group(1))
    assert pdf[start:].startswith(b"xref\n")
    entries = re.findall(rb"(\d{10}) 00000 n", pdf)
    for number, offset in enumerate(entries, 1):
        assert pdf[int(offset):].startswith(f"{number} 0 obj".encode())
    length = int(re.search(rb"/Length (\d+)", pdf).group(1))
    stream = re.search(rb"stream\n(.*?)\nendstream", pdf, re.S).group(1)
    assert length == len(stream)
