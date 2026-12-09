from app.document_status_service import _status_message


def test_empty_evidence_explains_no_readable_text_without_claiming_ocr() -> None:
    message = _status_message(
        "FAILED",
        "DOCUMENT_UNREADABLE",
        "NORMALIZER:EMPTY_EVIDENCE",
    )

    assert "沒有可讀文字" in message
    assert "掃描" in message
    assert "可選取文字" in message
    assert "OCR 已啟用" not in message


def test_other_unreadable_failure_keeps_general_safe_message() -> None:
    message = _status_message(
        "FAILED",
        "DOCUMENT_UNREADABLE",
        "NORMALIZER:CONVERSION_FAILED",
    )

    assert "無法讀取此檔案" in message
    assert "NORMALIZER" not in message
