from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REVIEW_STATUS = ROOT / "docs" / "SPECIFICATION_REVIEW_STATUS.md"
CURRENT_SCOPE = ROOT / "docs" / "CURRENT_SCOPE.md"
LIVE_UPLOAD = ROOT / "docs" / "HERO_DEMO_LIVE_UPLOAD.md"
SERVICE = ROOT / "gateway" / "app" / "manual_upload_service.py"
MAIN = ROOT / "gateway" / "app" / "main.py"


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_review_status_keeps_global_release_claims_fail_closed() -> None:
    review_status = read(REVIEW_STATUS)
    status_lines = review_status.splitlines()
    scope_lines = read(CURRENT_SCOPE).splitlines()

    assert "STATUS = REVIEW_REQUIRED" in status_lines
    assert "PRODUCT_RELEASE_ACCEPTANCE = NOT_ESTABLISHED_BY_PUBLICATION_PREPARATION" in status_lines
    assert "HERO_DEMO_READY = NOT_YET_ACCEPTED" in scope_lines
    assert "PAID_PILOT_READY = NOT_YET_ACCEPTED" in scope_lines
    assert "本次內容整理不新增產品功能或部署授權。" in review_status


def test_live_upload_contract_requires_candidate_validation_before_active_switch() -> None:
    contract = read(LIVE_UPLOAD)

    assert (
        "POST /api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}/versions/uploads"
        in contract
    )
    assert "new DocumentVersion(PROCESSING)" in contract
    assert "validation success only: switch active_document_version_id" in contract
    assert "409 document_version_update_in_progress" in contract
    assert "不代表 Hero Demo 已驗收" in contract


def test_live_upload_human_demo_uses_natural_non_leading_questions() -> None:
    contract = read(LIVE_UPLOAD)

    for phrase in (
        "口語、自然且非提示式",
        "fixture 代號、Document ID、Runtime ID 或預期答案",
        "至少保留一個與問題情境相關的領域線索",
        "完全無上下文的猜謎式問法",
    ):
        assert phrase in contract


def test_bounded_implementation_uses_existing_product_runtime_contract() -> None:
    service = read(SERVICE)
    main = read(MAIN)

    assert "def create_version(" in service
    assert "KnowledgePermissionScopeService.can_read_document(" in service
    assert 'DocumentVersion.readiness_status == "PROCESSING"' in service
    assert "RuntimeIngestionJobPayload(" in service
    assert 'event_type="document.uploaded"' in service
    assert '"document_version_update_in_progress"' in main
    assert "ManualUploadService.create_version(" in main


def test_slice_does_not_create_parallel_rag_product_state() -> None:
    combined = read(SERVICE) + read(MAIN)

    for forbidden in (
        "knowledge_chunks",
        "embedding_records",
        "vector_records",
        "knowledge_index_versions",
    ):
        assert forbidden not in combined
