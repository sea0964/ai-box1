from __future__ import annotations

import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO


ERROR_MESSAGES = {
    "invalid_filename": "檔案名稱無效，請重新命名後再上傳。",
    "unsupported_file_type": "目前僅支援 PDF、DOCX、XLSX 與 PPTX 檔案。",
    "file_type_mismatch": "檔案內容與副檔名不一致。",
    "invalid_file_container": "檔案內容不完整或格式無效。",
}

SUPPORTED_UPLOADS: dict[str, tuple[str, str | None]] = {
    ".pdf": ("application/pdf", None),
    ".docx": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "word/document.xml",
    ),
    ".xlsx": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "xl/workbook.xml",
    ),
    ".pptx": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "ppt/presentation.xml",
    ),
}
OOXML_APPLICATION_MEMBERS = {
    member
    for _, member in SUPPORTED_UPLOADS.values()
    if member is not None
}


@dataclass(frozen=True)
class ValidatedUpload:
    original_filename: str
    canonical_mime_type: str


class UploadValidationError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        self.message = ERROR_MESSAGES[code]
        super().__init__(self.message)


def validate_upload(filename: str | None, stream: BinaryIO) -> ValidatedUpload:
    original_filename = _normalize_filename(filename)
    extension = Path(original_filename).suffix.lower()
    supported = SUPPORTED_UPLOADS.get(extension)
    if supported is None:
        raise UploadValidationError("unsupported_file_type")

    canonical_mime_type, expected_ooxml_member = supported
    try:
        stream.seek(0)
        header = stream.read(5)
        stream.seek(0)

        if extension == ".pdf":
            if header == b"%PDF-":
                return ValidatedUpload(original_filename, canonical_mime_type)
            if _detected_ooxml_member(stream) is not None:
                raise UploadValidationError("file_type_mismatch")
            raise UploadValidationError("invalid_file_container")

        if header == b"%PDF-":
            raise UploadValidationError("file_type_mismatch")

        detected_member = _detected_ooxml_member(stream)
        if detected_member == expected_ooxml_member:
            return ValidatedUpload(original_filename, canonical_mime_type)
        if detected_member is not None:
            raise UploadValidationError("file_type_mismatch")
        raise UploadValidationError("invalid_file_container")
    except UploadValidationError:
        raise
    except (OSError, TypeError, ValueError, zipfile.BadZipFile):
        raise UploadValidationError("invalid_file_container") from None
    finally:
        try:
            stream.seek(0)
        except (OSError, ValueError):
            pass


def normalize_upload_title(title: str | None, original_filename: str) -> str:
    if title is None or not title.strip():
        return original_filename

    normalized = title.strip()
    if len(normalized) > 500 or _contains_control_character(normalized):
        raise UploadValidationError("invalid_filename")
    return normalized


def _normalize_filename(filename: str | None) -> str:
    if filename is None or _contains_control_character(filename):
        raise UploadValidationError("invalid_filename")

    basename = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not basename or basename in {".", ".."} or len(basename) > 500:
        raise UploadValidationError("invalid_filename")
    return basename


def _contains_control_character(value: str) -> bool:
    return any(ord(character) < 32 or ord(character) == 127 for character in value)


def _detected_ooxml_member(stream: BinaryIO) -> str | None:
    stream.seek(0)
    try:
        with zipfile.ZipFile(stream) as package:
            infos = package.infolist()
            if any(info.flag_bits & 0x1 for info in infos):
                return None

            names = {info.filename for info in infos}
            if "[Content_Types].xml" not in names:
                return None

            detected = OOXML_APPLICATION_MEMBERS & names
            if len(detected) != 1:
                return None
            return next(iter(detected))
    finally:
        stream.seek(0)
