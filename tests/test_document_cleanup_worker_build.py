from __future__ import annotations

from pathlib import Path

from app.config import DocumentCleanupWorkerSettings
from app.document_cleanup_worker import (
    BoundDocumentCleanupJobProcessor,
    build_document_cleanup_processor,
)


def test_production_cleanup_processor_builds_without_ingestion_or_bootstrap_settings(
    tmp_path: Path,
) -> None:
    settings = DocumentCleanupWorkerSettings(
        _env_file=None,
        postgres_host="127.0.0.1",
        postgres_port=55432,
        postgres_db="aibox",
        postgres_user="aibox",
        postgres_password="test-only",
        original_filestore_root=tmp_path / "originals",
        dify_internal_url="http://api:5001",
    )

    processor = build_document_cleanup_processor(settings)

    assert isinstance(processor, BoundDocumentCleanupJobProcessor)
    assert not hasattr(settings, "bootstrap_token")
    assert not hasattr(settings, "normalizer_artifact_manifest")
