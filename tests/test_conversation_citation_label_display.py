from app import conversation_persistence as persistence


def test_persisted_answer_relabels_selected_evidence_to_display_ordinals() -> None:
    assert persistence._normalize_persisted_citation_labels(
        "新版本驗證成功才切換。[E2]",
        ("E2",),
    ) == "新版本驗證成功才切換。[E1]"


def test_persisted_answer_relabels_multiple_evidence_in_one_pass() -> None:
    assert persistence._normalize_persisted_citation_labels(
        "第一項來自 [E2]，第二項來自 [E1]。",
        ("E2", "E1"),
    ) == "第一項來自 [E1]，第二項來自 [E2]。"
