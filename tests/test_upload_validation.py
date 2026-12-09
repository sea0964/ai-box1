from __future__ import annotations

import io
import zipfile

import pytest

from app.upload_validation import (
    UploadValidationError,
    normalize_upload_title,
    validate_upload,
)


OOXML_MIME_TYPES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
OOXML_APPLICATION_MEMBERS = {
    ".docx": "word/document.xml",
    ".xlsx": "xl/workbook.xml",
    ".pptx": "ppt/presentation.xml",
}


def ooxml_bytes(extension: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as package:
        package.writestr("[Content_Types].xml", b"<Types />")
        package.writestr(OOXML_APPLICATION_MEMBERS[extension], b"<document />")
    return buffer.getvalue()


def arbitrary_zip_bytes() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as package:
        package.writestr("unrelated.txt", b"not an Office package")
    return buffer.getvalue()


def assert_validation_error(
    filename: str | None,
    payload: bytes,
    expected_code: str,
) -> None:
    stream = io.BytesIO(payload)

    with pytest.raises(UploadValidationError) as exc_info:
        validate_upload(filename, stream)

    assert exc_info.value.code == expected_code
    assert stream.tell() == 0


def test_valid_pdf_uses_canonical_mime_and_rewinds_stream() -> None:
    stream = io.BytesIO(b"%PDF-1.7\nminimal fixture")

    result = validate_upload(" report.pdf ", stream)

    assert result.original_filename == "report.pdf"
    assert result.canonical_mime_type == "application/pdf"
    assert stream.tell() == 0


@pytest.mark.parametrize("extension", [".docx", ".xlsx", ".pptx"])
def test_valid_ooxml_package_uses_canonical_mime_and_rewinds_stream(extension: str) -> None:
    stream = io.BytesIO(ooxml_bytes(extension))

    result = validate_upload(f"quarterly{extension}", stream)

    assert result.original_filename == f"quarterly{extension}"
    assert result.canonical_mime_type == OOXML_MIME_TYPES[extension]
    assert stream.tell() == 0


def test_canonical_mime_does_not_depend_on_a_client_mime_hint() -> None:
    result = validate_upload("report.pdf", io.BytesIO(b"%PDF-1.7\nfixture"))

    assert result.canonical_mime_type == "application/pdf"


@pytest.mark.parametrize(
    ("declared_extension", "actual_extension"),
    [
        (".docx", ".xlsx"),
        (".docx", ".pptx"),
        (".xlsx", ".docx"),
        (".xlsx", ".pptx"),
        (".pptx", ".docx"),
        (".pptx", ".xlsx"),
    ],
)
def test_office_container_must_match_declared_extension(
    declared_extension: str,
    actual_extension: str,
) -> None:
    assert_validation_error(
        f"renamed{declared_extension}",
        ooxml_bytes(actual_extension),
        "file_type_mismatch",
    )


def test_ooxml_package_renamed_to_pdf_is_rejected_as_mismatch() -> None:
    assert_validation_error("renamed.pdf", ooxml_bytes(".docx"), "file_type_mismatch")


def test_pdf_renamed_to_office_is_rejected_as_mismatch() -> None:
    assert_validation_error("renamed.docx", b"%PDF-1.7\nfixture", "file_type_mismatch")


@pytest.mark.parametrize("extension", [".docx", ".xlsx", ".pptx"])
def test_arbitrary_zip_is_not_accepted_as_office(extension: str) -> None:
    assert_validation_error(
        f"archive{extension}",
        arbitrary_zip_bytes(),
        "invalid_file_container",
    )


@pytest.mark.parametrize("extension", [".docx", ".xlsx", ".pptx"])
def test_corrupt_zip_is_rejected_and_rewound(extension: str) -> None:
    assert_validation_error(
        f"corrupt{extension}",
        b"PK\x03\x04this is not a complete zip",
        "invalid_file_container",
    )


@pytest.mark.parametrize("filename", ["legacy.doc", "legacy.xls", "legacy.ppt", "macro.docm", "data.zip"])
def test_legacy_macro_and_unsupported_extensions_are_rejected(filename: str) -> None:
    assert_validation_error(filename, b"content", "unsupported_file_type")


@pytest.mark.parametrize("filename", ["empty.pdf", "empty.docx", "empty.xlsx", "empty.pptx"])
def test_empty_supported_file_is_rejected(filename: str) -> None:
    assert_validation_error(filename, b"", "invalid_file_container")


@pytest.mark.parametrize(
    "filename",
    [
        None,
        "",
        "   ",
        ".",
        "..",
        "folder/..",
        "nul\x00name.pdf",
        "line\nbreak.pdf",
        f"{'a' * 497}.pdf",
    ],
)
def test_unsafe_or_overlong_final_basename_is_rejected(filename: str | None) -> None:
    assert_validation_error(filename, b"%PDF-1.7\nfixture", "invalid_filename")


@pytest.mark.parametrize(
    ("client_filename", "stored_filename"),
    [
        ("folder/report.pdf", "report.pdf"),
        (r"C:\fakepath\report.pdf", "report.pdf"),
        (r"mixed/path\report.pdf", "report.pdf"),
        ("folder/ report.pdf ", "report.pdf"),
    ],
)
def test_client_paths_are_reduced_to_a_safe_final_basename(
    client_filename: str,
    stored_filename: str,
) -> None:
    result = validate_upload(client_filename, io.BytesIO(b"%PDF-1.7\nfixture"))

    assert result.original_filename == stored_filename


def test_title_is_trimmed_and_missing_or_blank_title_uses_filename() -> None:
    assert normalize_upload_title("  Board Pack  ", "report.pdf") == "Board Pack"
    assert normalize_upload_title(None, "report.pdf") == "report.pdf"
    assert normalize_upload_title("   ", "report.pdf") == "report.pdf"


def test_overlong_title_is_rejected_before_persistence() -> None:
    with pytest.raises(UploadValidationError) as exc_info:
        normalize_upload_title("a" * 501, "report.pdf")

    assert exc_info.value.code == "invalid_filename"
