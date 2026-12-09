from __future__ import annotations

from io import BytesIO
from pathlib import Path


def write_docx_fixture(path: Path) -> Path:
    from docx import Document

    document = Document()
    document.add_heading("員工手冊", level=1)
    document.add_heading("請假規則", level=2)
    document.add_paragraph("Annual leave requests require manager approval.")
    document.add_heading("重複標題", level=2)
    document.add_paragraph("First repeated heading block.")
    document.add_heading("重複標題", level=2)
    document.add_paragraph("Second repeated heading block.")
    document.save(path)
    return path


def write_xlsx_fixture(path: Path) -> Path:
    from openpyxl import Workbook

    workbook = Workbook()
    revenue = workbook.active
    revenue.title = "營收表"
    revenue.append(["Month", "Revenue", "Region"])
    for month in range(1, 31):
        revenue.append([month, month * 1000, "Taiwan"])

    inventory = workbook.create_sheet("庫存表")
    inventory.append(["SKU", "Quantity"])
    inventory.append(["A-001", 42])
    inventory.append(["B-002", 17])
    workbook.save(path)
    return path


def write_pptx_fixture(path: Path) -> Path:
    from pptx import Presentation

    presentation = Presentation()
    for slide_number, title in enumerate(
        ("Overview", "Repeated title", "Repeated title"),
        start=1,
    ):
        slide = presentation.slides.add_slide(presentation.slide_layouts[1])
        slide.shapes.title.text = title
        slide.placeholders[1].text = f"Evidence unique to slide {slide_number}."
    presentation.save(path)
    return path


def write_digital_pdf_fixture(path: Path) -> Path:
    page_texts = (
        ("Digital page one", "Evidence body unique to the first digital PDF page."),
        ("Digital page two", "Evidence body unique to the second digital PDF page."),
    )
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 5 0 R] /Count 2 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 7 0 R >> >> /Contents 4 0 R >>",
        _pdf_stream(page_texts[0]),
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 7 0 R >> >> /Contents 6 0 R >>",
        _pdf_stream(page_texts[1]),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]

    output = BytesIO()
    output.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for object_number, payload in enumerate(objects, start=1):
        offsets.append(output.tell())
        output.write(f"{object_number} 0 obj\n".encode())
        output.write(payload)
        output.write(b"\nendobj\n")
    xref_offset = output.tell()
    output.write(f"xref\n0 {len(objects) + 1}\n".encode())
    output.write(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.write(f"{offset:010d} 00000 n \n".encode())
    output.write(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode()
    )
    path.write_bytes(output.getvalue())
    return path


def write_scanned_pdf_fixture(path: Path) -> Path:
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (1600, 900), "white")
    drawing = ImageDraw.Draw(image)
    heading_font = ImageFont.load_default(size=64)
    body_font = ImageFont.load_default(size=32)
    drawing.text(
        (120, 160),
        "SCANNED POLICY EVIDENCE 2026",
        fill="black",
        font=heading_font,
    )
    for line_number, line in enumerate(
        (
            "This approved content validates offline OCR processing.",
            "The evidence must retain a deterministic page locator.",
            "No remote model download is permitted during conversion.",
        )
    ):
        drawing.text(
            (120, 380 + line_number * 70),
            line,
            fill="black",
            font=body_font,
        )
    image.save(path, "PDF", resolution=150.0)
    return path


def _pdf_stream(lines: tuple[str, str]) -> bytes:
    heading, body = (_escape_pdf_text(line) for line in lines)
    content = (
        f"BT /F1 18 Tf 72 720 Td ({heading}) Tj ET\n"
        f"BT /F1 12 Tf 72 650 Td ({body}) Tj ET"
    ).encode()
    return f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream"


def _escape_pdf_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
