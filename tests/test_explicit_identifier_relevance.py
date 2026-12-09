from __future__ import annotations

import hashlib
from uuid import uuid4

from app import secure_retrieval_service
from app.retrieval_context import AuthorizedRetrievalEvidence
from app.secure_retrieval_service import filter_explicit_source_evidence


def evidence(*, title: str, text: str) -> AuthorizedRetrievalEvidence:
    return AuthorizedRetrievalEvidence(
        runtime_mapping_id=uuid4(),
        runtime_segment_id=str(uuid4()),
        document_id=uuid4(),
        document_version_id=uuid4(),
        document_title=title,
        locator={"kind": "pdf", "page": 1},
        text=text,
        content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        score=0.91,
    )


def test_missing_explicit_model_does_not_use_generic_warranty_evidence() -> None:
    generic = evidence(title="設備手冊.pdf", text="一般設備保固期為十一個月。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "測試型號 NX-20260924-01 的保固期為幾個月？", (generic,)
    )

    assert result == ()


def test_exact_sku_matches_segment_or_title_without_prefix_collision() -> None:
    wrong = evidence(title="A-1000 規格.pdf", text="A-1000 保固一年。")
    in_segment = evidence(title="設備規格.pdf", text="SKU A-100 保固三年。")
    in_title = evidence(title="A-100 申請.pdf", text="申請時提供故障說明。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "SKU A-100 的保固與申請要求為何？", (wrong, in_segment, in_title)
    )

    assert result == (in_segment, in_title)


def test_colloquial_question_keeps_semantic_evidence() -> None:
    generic = evidence(title="設備手冊.pdf", text="設備壞掉時保固十一個月。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "設備壞掉能保修多久？", (generic,)
    )

    assert result == (generic,)


def test_customer_warranty_question_without_file_or_source_name_keeps_relevant_sources() -> None:
    general = evidence(title="一般保固條款.pdf", text="一般設備保固期為十一個月。")
    repair = evidence(title="維修服務說明.pdf", text="故障後的保固期間為十八個月。")

    question = "設備故障後可以保固多久？請附資料來源。"
    candidates = (general, repair)

    assert secure_retrieval_service.filter_explicit_identifier_evidence(
        question, candidates
    ) == candidates
    assert filter_explicit_source_evidence(
        question, ((general, "GOOGLE_DRIVE"), (repair, "NAS_SMB"))
    ) == candidates


def test_explicit_google_drive_possessive_phrase_filters_other_sources() -> None:
    drive = evidence(title="售後服務.pdf", text="工程師檢查前不要重新開機。")
    nas = evidence(title="terms.xlsx", text="保固期限為一年。")

    result = filter_explicit_source_evidence(
        "請根據 Google Drive 的售後文件草擬回覆。",
        ((drive, "GOOGLE_DRIVE"), (nas, "NAS_SMB")),
    )

    assert result == (drive,)


def test_negated_or_mixed_source_phrase_does_not_guess_a_single_source() -> None:
    drive = evidence(title="售後服務.pdf", text="工程師檢查前不要重新開機。")
    nas = evidence(title="terms.xlsx", text="保固期限為一年。")

    negated = filter_explicit_source_evidence(
        "不是 Google Drive 的文件，是其他來源。",
        ((drive, "GOOGLE_DRIVE"), (nas, "NAS_SMB")),
    )
    mixed = filter_explicit_source_evidence(
        "比對 Google Drive 的安全條件和 NAS 的期限。",
        ((drive, "GOOGLE_DRIVE"), (nas, "NAS_SMB")),
    )

    assert negated == (drive, nas)
    assert mixed == (drive, nas)


def test_multiple_explicit_models_keep_each_matching_source() -> None:
    first = evidence(title="A-100.pdf", text="保固三年。")
    second = evidence(title="B-200.pdf", text="保固一年。")
    unrelated = evidence(title="其他設備.pdf", text="保固十一個月。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "比較 SKU A-100 與 B-200 的保固期", (first, second, unrelated)
    )

    assert result == (first, second)


def test_alphanumeric_model_without_hyphen_matches_case_insensitively() -> None:
    matching = evidence(title="04D774E 設備.pdf", text="設備故障可申請。")
    unrelated = evidence(title="04D774F 設備.pdf", text="設備故障可申請。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "型號 04d774e 如何申請維修？", (unrelated, matching)
    )

    assert result == (matching,)


def test_sku_keyword_next_to_chinese_text_is_still_explicit() -> None:
    unrelated = evidence(title="設備手冊.pdf", text="一般設備保固十一個月。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "SKU的 A-100 保固多久？", (unrelated,)
    )

    assert result == ()


def test_unlabelled_structured_document_code_does_not_use_unrelated_evidence() -> None:
    unrelated = evidence(title="設備啟動手冊.pdf", text="開始量測前需穩定三十分鐘。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "NAS 現場校正單元 CAL-20260923T0440CST-164AF23-CONTINUOUS-FINAL 開始量測前，"
        "需要穩定幾分鐘？",
        (unrelated,),
    )

    assert result == ()


def test_unlabelled_structured_document_code_keeps_exact_matching_evidence() -> None:
    wrong = evidence(
        title="CAL-20260923T0440CST-164AF23-CONTINUOUS-FINAL2.pdf",
        text="需等待五分鐘。",
    )
    matching = evidence(
        title="現場校正單.pdf",
        text="CAL-20260923T0440CST-164AF23-CONTINUOUS-FINAL：穩定十分鐘。",
    )

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "CAL-20260923T0440CST-164AF23-CONTINUOUS-FINAL 需要穩定幾分鐘？",
        (wrong, matching),
    )

    assert result == (matching,)


def test_generic_model_name_without_structured_code_keeps_semantic_evidence() -> None:
    matching = evidence(title="模型設定.pdf", text="GPT-6 可用於一般問答。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "GPT-6 可以回答什麼問題？", (matching,)
    )

    assert result == (matching,)


def test_explicit_long_numeric_serial_does_not_cite_generic_warranty() -> None:
    unrelated = evidence(title="設備手冊.pdf", text="一般設備保固十一個月。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "設備序號 987654321012345678 的保固多久？", (unrelated,)
    )

    assert result == ()


def test_explicit_long_numeric_serial_keeps_only_exact_source() -> None:
    wrong = evidence(title="9876543210123456789.pdf", text="保固兩年。")
    matching = evidence(
        title="維修紀錄.pdf", text="序號 987654321012345678 保固十二個月。"
    )

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "設備序號 987654321012345678 的保固多久？", (wrong, matching)
    )

    assert result == (matching,)


def test_unlabelled_numeric_duration_keeps_semantic_evidence() -> None:
    relevant = evidence(title="保固條款.pdf", text="設備保固期為十一個月。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "保固是不是 11 個月？", (relevant,)
    )

    assert result == (relevant,)


def test_numeric_serial_question_does_not_treat_other_date_as_identifier() -> None:
    date_only = evidence(
        title="20260924 維修通知.pdf", text="20260924 設備保固調整。"
    )

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "設備序號 987654321012345678 在 20260924 的保固多久？", (date_only,)
    )

    assert result == ()


def test_unknown_quoted_equipment_name_does_not_cite_generic_warranty() -> None:
    generic = evidence(title="設備保固條款.pdf", text="一般設備保固期為十一個月。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "請問「銀河飛梭」這款設備故障後，核准的保固期間是多少？請附對應設備文件的資料來源。",
        (generic,),
    )

    assert result == ()


def test_quoted_equipment_name_keeps_only_matching_sources() -> None:
    unrelated = evidence(title="設備保固條款.pdf", text="一般設備保固期為十一個月。")
    in_title = evidence(title="銀河飛梭維修手冊.pdf", text="故障後保固十八個月。")
    in_segment = evidence(title="設備清單.pdf", text="銀河飛梭的保固期間為十八個月。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "「銀河飛梭」這款設備故障後保固多久？",
        (unrelated, in_title, in_segment),
    )

    assert result == (in_title, in_segment)


def test_quoted_non_equipment_phrase_keeps_semantic_evidence() -> None:
    generic = evidence(title="設備保固條款.pdf", text="一般設備保固期為十一個月。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "文件提到的「保固期間」是多久？", (generic,)
    )

    assert result == (generic,)


def test_missing_quoted_document_name_excludes_unrelated_mixed_sources() -> None:
    nas = evidence(title="terms.xlsx", text="設備開始量測前需等待二十分鐘。")
    drive = evidence(title="policy.pdf", text="設備開始量測前需等待三十分鐘。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "「不存在的現場校正單.pdf」這份文件要求設備開始量測前穩定幾分鐘？",
        (nas, drive),
    )

    assert result == ()


def test_quoted_document_name_keeps_only_exact_current_title() -> None:
    unrelated = evidence(title="policy.pdf", text="設備保固十一個月。")
    matching = evidence(title="terms.xlsx", text="設備保固二十二個月。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "「terms.xlsx」這份文件記載的保固期間是多少？", (unrelated, matching)
    )

    assert result == (matching,)


def test_quoted_document_stem_keeps_only_exact_stem() -> None:
    prefix_collision = evidence(title="保固條款補充.pdf", text="保固十二個月。")
    matching = evidence(title="保固條款.pdf", text="保固十一個月。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "「保固條款」這份文件記載的保固期間是多少？",
        (prefix_collision, matching),
    )

    assert result == (matching,)


def test_two_quoted_document_names_keep_both_matching_sources() -> None:
    first = evidence(title="policy.pdf", text="保固十一個月。")
    second = evidence(title="terms.xlsx", text="保固二十二個月。")
    unrelated = evidence(title="handbook.docx", text="保固三年。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "比較「policy.pdf」這份文件與「terms.xlsx」這份文件的保固期。",
        (first, unrelated, second),
    )

    assert result == (first, second)


def test_quoted_non_document_phrase_still_keeps_semantic_evidence() -> None:
    generic = evidence(title="保固條款.pdf", text="一般設備保固期為十一個月。")

    result = secure_retrieval_service.filter_explicit_identifier_evidence(
        "文件裡的「保固期間」是多久？", (generic,)
    )

    assert result == (generic,)


def test_explicit_nas_location_excludes_other_authorized_sources() -> None:
    nas = evidence(title="terms.xlsx", text="保固二十二個月。")
    upload = evidence(title="LINE 保固.pdf", text="保固三年。")
    drive = evidence(title="policy.pdf", text="保固十一個月。")

    result = secure_retrieval_service.filter_explicit_source_evidence(
        "NAS 裡的保固政策、手冊與條款對設備保固期限怎麼說？",
        ((nas, "NAS_SMB"), (upload, None), (drive, "GOOGLE_DRIVE")),
    )

    assert result == (nas,)


def test_explicit_google_drive_location_excludes_nas_and_upload() -> None:
    nas = evidence(title="terms.xlsx", text="保固二十二個月。")
    drive = evidence(title="policy.pdf", text="保固十一個月。")
    upload = evidence(title="LINE 保固.pdf", text="保固三年。")

    result = secure_retrieval_service.filter_explicit_source_evidence(
        "Google Drive 裡的保固政策是什麼？",
        ((nas, "NAS_SMB"), (drive, "GOOGLE_DRIVE"), (upload, None)),
    )

    assert result == (drive,)


def test_explicit_source_without_matching_candidate_does_not_fallback() -> None:
    upload = evidence(title="LINE 保固.pdf", text="保固三年。")

    result = secure_retrieval_service.filter_explicit_source_evidence(
        "NAS 裡的保固政策是什麼？",
        ((upload, None),),
    )

    assert result == ()


def test_multi_source_or_negated_location_does_not_guess_intent() -> None:
    nas = evidence(title="terms.xlsx", text="保固二十二個月。")
    drive = evidence(title="policy.pdf", text="保固十一個月。")
    candidates = ((nas, "NAS_SMB"), (drive, "GOOGLE_DRIVE"))

    assert secure_retrieval_service.filter_explicit_source_evidence(
        "比較 NAS 裡與 Google Drive 裡的保固條款", candidates
    ) == (nas, drive)
    assert secure_retrieval_service.filter_explicit_source_evidence(
        "不是 NAS 裡的保固條款，是其他地方的。", candidates
    ) == (nas, drive)
    assert secure_retrieval_service.filter_explicit_source_evidence(
        "設備壞掉能保修多久？", candidates
    ) == (nas, drive)
