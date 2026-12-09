from __future__ import annotations

import importlib.util
import json
import uuid
import sys
import zipfile
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "scripts" / "product-manual-upload-smoke.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location(
        "product_manual_upload_demo_runner",
        RUNNER_PATH,
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_demo_operation_deadlines_default_to_one_hour_and_reject_short_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()

    monkeypatch.delenv("AI_BOX_DEMO_READY_DEADLINE_SECONDS", raising=False)
    monkeypatch.delenv("AI_BOX_DEMO_CLEANUP_DEADLINE_SECONDS", raising=False)
    assert runner._demo_ready_deadline_seconds() == 3600
    assert runner._demo_cleanup_deadline_seconds() == 3600

    monkeypatch.setenv("AI_BOX_DEMO_READY_DEADLINE_SECONDS", "5400")
    monkeypatch.setenv("AI_BOX_DEMO_CLEANUP_DEADLINE_SECONDS", "7200")
    assert runner._demo_ready_deadline_seconds() == 5400
    assert runner._demo_cleanup_deadline_seconds() == 7200

    monkeypatch.setenv("AI_BOX_DEMO_READY_DEADLINE_SECONDS", "3599")
    with pytest.raises(
        runner.ProductSmokeError,
        match="AI_BOX_DEMO_READY_DEADLINE_SECONDS must be at least 3600 seconds",
    ):
        runner._demo_ready_deadline_seconds()


def _zip_names(payload: bytes) -> set[str]:
    with zipfile.ZipFile(BytesIO(payload)) as archive:
        return set(archive.namelist())


def _passing_gates() -> dict[str, str]:
    return {
        "four_format_qna": "PASS",
        "citation": "PASS",
        "incremental_update": "PASS",
        "permission_denial": "PASS",
        "permission_denied_audit": "PASS",
        "conversation_persistence": "PASS",
        "delete_invalidation": "PASS",
        "cleanup_audit": "PASS",
    }


def test_four_format_fixtures_are_deterministic_and_structurally_valid() -> None:
    runner = _load_runner()
    marker = "aibox demo marker 20260906"

    first = runner.build_demo_fixtures(marker)
    second = runner.build_demo_fixtures(marker)

    assert tuple(first) == ("PDF", "DOCX", "XLSX", "PPTX")
    assert first == second
    assert first["PDF"].startswith(b"%PDF-")
    assert {
        "[Content_Types].xml",
        "word/_rels/document.xml.rels",
        "word/document.xml",
        "word/styles.xml",
    } <= _zip_names(first["DOCX"])
    with zipfile.ZipFile(BytesIO(first["DOCX"])) as archive:
        styles = archive.read("word/styles.xml")
        document_relationships = archive.read("word/_rels/document.xml.rels")
    assert b'w:styleId="Heading1"' in styles
    assert b'w:outlineLvl w:val="0"' in styles
    assert b'/relationships/styles"' in document_relationships
    assert {"[Content_Types].xml", "xl/workbook.xml", "xl/worksheets/sheet1.xml"} <= _zip_names(
        first["XLSX"]
    )
    assert {"[Content_Types].xml", "ppt/presentation.xml", "ppt/slides/slide1.xml"} <= _zip_names(
        first["PPTX"]
    )
    assert marker.encode("utf-8") in first["PDF"]
    assert all(payload for payload in first.values())

    combined = b"\n".join(first.values()).lower()
    for forbidden in (
        b"customer",
        b"client_secret",
        b"secretstore_master_key",
        b"begin private key",
    ):
        assert forbidden not in combined


def test_demo_runner_reuses_the_single_workspace_dataset_service_token() -> None:
    source = RUNNER_PATH.read_text(encoding="utf-8")

    assert "console.ensure_dataset_service_token()" in source
    assert "console.mint_dataset_service_token()" not in source


def test_demo_fixture_names_are_closed_and_legacy_matching_is_exact() -> None:
    runner = _load_runner()

    assert runner._CANONICAL_KB_NAME == "AI Box DEMO-UPLOAD Smoke Fixture v1"
    assert runner._CANONICAL_UPLOADER_NAME == "AI Box DEMO-UPLOAD Smoke Uploader v1"
    assert runner._CANONICAL_DENIED_NAME == "AI Box DEMO-UPLOAD Smoke Denied v1"
    assert runner._is_legacy_kb_name("Demo Upload 1788701966761504435")
    assert not runner._is_legacy_kb_name("Demo Upload")
    assert not runner._is_legacy_kb_name("Demo Upload 1788701966761504435 copy")
    assert not runner._is_legacy_kb_name("Customer Demo Upload 1788701966761504435")


def test_combined_product_survivor_is_a_closed_two_source_profile() -> None:
    runner = _load_runner()
    candidate = runner._FixtureCandidate(
        knowledge_base_id=uuid.uuid4(),
        created_at=datetime(2026, 9, 11, tzinfo=timezone.utc),
        kind="PRODUCT_SOURCE_SURVIVOR_NAS_SMB_GOOGLE_DRIVE_V1",
        binding_id=uuid.uuid4(),
        credential_ref=uuid.uuid4(),
        runtime_generation_id="generation",
        runtime_dataset_id="dataset",
    )
    inventory = runner._FixtureInventory(
        active_kb_count=1,
        canonical_candidates=(),
        product_survivor_candidates=(candidate,),
        legacy_owned_candidates=(),
        unowned_active_count=0,
        tenant_source_count=2,
    )

    assert runner._select_fixture_survivor(inventory) is candidate
    assert runner._PRODUCT_SOURCE_SURVIVOR_KINDS == {
        "PRODUCT_SOURCE_SURVIVOR_NAS_SMB_V1",
        "PRODUCT_SOURCE_SURVIVOR_NAS_SMB_GOOGLE_DRIVE_V1",
        "PRODUCT_SOURCE_SURVIVOR_NAS_SMB_GOOGLE_DRIVE_BINDING_HISTORY_V1",
    }
    assert runner._COMBINED_PRODUCT_SURVIVOR_KINDS == {
        "PRODUCT_SOURCE_SURVIVOR_NAS_SMB_GOOGLE_DRIVE_V1",
        "PRODUCT_SOURCE_SURVIVOR_NAS_SMB_GOOGLE_DRIVE_BINDING_HISTORY_V1",
    }

    with pytest.raises(
        runner.ProductSmokeError,
        match="DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS",
    ):
        runner._select_fixture_survivor(
            runner._FixtureInventory(
                active_kb_count=1,
                canonical_candidates=(),
                product_survivor_candidates=(candidate,),
                legacy_owned_candidates=(),
                unowned_active_count=0,
                tenant_source_count=1,
            )
        )


def test_demo_inventory_receipt_never_serializes_runtime_or_secret_identifiers() -> None:
    runner = _load_runner()
    candidate = runner._FixtureCandidate(
        knowledge_base_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        created_at=datetime(2026, 9, 6, 1, 2, 3, tzinfo=timezone.utc),
        kind="LEGACY_OWNED",
        binding_id=uuid.UUID("22222222-2222-2222-2222-222222222222"),
        credential_ref=uuid.UUID("33333333-3333-3333-3333-333333333333"),
        runtime_generation_id="private-generation",
        runtime_dataset_id="private-dataset",
    )

    payload = runner._canonical_fixture_inventory(
        active_kb_count=9,
        canonical_candidate_count=0,
        product_survivor_candidates=(),
        legacy_owned_candidates=(candidate,),
        unowned_active_count=8,
    )

    parsed = json.loads(payload)
    assert parsed == {
        "active_kb_count": 9,
        "canonical_candidate_count": 0,
        "format": "AI_BOX_DEMO_UPLOAD_FIXTURE_INVENTORY",
        "legacy_owned_candidate_count": 1,
        "legacy_owned_candidates": [
            {
                "created_at": "2026-09-06T01:02:03Z",
                "knowledge_base_id": "11111111-1111-1111-1111-111111111111",
                "kind": "LEGACY_OWNED",
            }
        ],
        "product_survivor_candidate_count": 0,
        "product_survivors": [],
        "unowned_active_count": 8,
        "version": 2,
    }
    lowered = payload.lower()
    for forbidden in (
        "runtime_dataset_id",
        "credential_ref",
        "ciphertext",
        "token",
        "question",
        "answer",
        "document_content",
    ):
        assert forbidden not in lowered


def test_demo_remediation_receipt_binds_the_recovery_point_without_secrets() -> None:
    runner = _load_runner()

    payload = runner._canonical_fixture_remediation(
        remediation=runner._FixtureRemediation(
            survivor_knowledge_base_id=uuid.UUID(
                "11111111-1111-1111-1111-111111111111"
            ),
            survivor_kind="PRODUCT_SOURCE_SURVIVOR_NAS_SMB_V1",
            survivor_fingerprint_sha256="b" * 64,
            retired_root_count=8,
            retiring_runtime_dataset_orphan_count=8,
            retiring_runtime_dataset_probe_sha256="c" * 64,
            document_cleanup_target_count=0,
        ),
        recovery_point_receipt_sha256="a" * 64,
    )

    assert json.loads(payload) == {
        "format": "AI_BOX_DEMO_UPLOAD_FIXTURE_REMEDIATION",
        "document_cleanup_target_count": 0,
        "recovery_point_receipt_sha256": "a" * 64,
        "retired_root_count": 8,
        "retiring_runtime_dataset_disposition": "EXACT_NOT_FOUND_ORPHAN",
        "retiring_runtime_dataset_orphan_count": 8,
        "retiring_runtime_dataset_probe_sha256": "c" * 64,
        "status": "PASS",
        "survivor_fingerprint_sha256": "b" * 64,
        "survivor_kind": "PRODUCT_SOURCE_SURVIVOR_NAS_SMB_V1",
        "survivor_knowledge_base_id": "11111111-1111-1111-1111-111111111111",
        "version": 3,
    }
    lowered = payload.lower()
    for forbidden in (
        "runtime_dataset_id",
        "credential_ref",
        "source_id",
        "document_id",
        "ciphertext",
        "token",
        "question",
        "answer",
        "document_content",
    ):
        assert forbidden not in lowered


@pytest.mark.parametrize(
    ("orphan_count", "probe_sha256"),
    ((7, "c" * 64), (8, "not-a-sha256")),
)
def test_demo_remediation_receipt_rejects_incomplete_orphan_evidence(
    orphan_count: int,
    probe_sha256: str,
) -> None:
    runner = _load_runner()

    with pytest.raises(
        runner.ProductSmokeError,
        match="invalid runtime orphan remediation evidence",
    ):
        runner._canonical_fixture_remediation(
            remediation=runner._FixtureRemediation(
                survivor_knowledge_base_id=uuid.UUID(
                    "11111111-1111-1111-1111-111111111111"
                ),
                survivor_kind="PRODUCT_SOURCE_SURVIVOR_NAS_SMB_V1",
                survivor_fingerprint_sha256="b" * 64,
                retired_root_count=8,
                retiring_runtime_dataset_orphan_count=orphan_count,
                retiring_runtime_dataset_probe_sha256=probe_sha256,
                document_cleanup_target_count=0,
            ),
            recovery_point_receipt_sha256="a" * 64,
        )


def test_closed_receipt_is_canonical_and_contains_no_sensitive_identifiers() -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 6, 1, 2, 3, tzinfo=timezone.utc)
    finished = datetime(2026, 9, 6, 1, 4, 8, tzinfo=timezone.utc)

    receipt = runner.build_demo_receipt(
        source_commit_sha="d" * 40,
        started_at=started,
        finished_at=finished,
        duration_seconds=125,
        format_results={name: "PASS" for name in ("PDF", "DOCX", "XLSX", "PPTX")},
        gates=_passing_gates(),
    )
    encoded = runner.canonical_demo_receipt(receipt)

    assert encoded == json.dumps(
        receipt,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    assert set(receipt) == {
        "format",
        "version",
        "plan_item",
        "status",
        "source_commit_sha",
        "deployment_mode",
        "formats",
        "four_format_qna",
        "citation",
        "incremental_update",
        "permission_denial",
        "permission_denied_audit",
        "conversation_persistence",
        "delete_invalidation",
        "cleanup_audit",
        "runtime",
        "runtime_version",
        "started_at",
        "finished_at",
        "duration_seconds",
    }
    assert receipt["formats"] == {
        "DOCX": "PASS",
        "PDF": "PASS",
        "PPTX": "PASS",
        "XLSX": "PASS",
    }
    assert receipt["started_at"] == "2026-09-06T01:02:03Z"
    assert receipt["finished_at"] == "2026-09-06T01:04:08Z"
    assert receipt["duration_seconds"] == 125

    lowered = encoded.lower()
    for forbidden in (
        "tenant_id",
        "deployment_id",
        "membership_id",
        "document_id",
        "dataset_id",
        "question",
        "answer",
        "citation_text",
        "content_hash",
        "credential_ref",
        "token",
        "original_path",
    ):
        assert forbidden not in lowered


@pytest.mark.parametrize(
    ("mutation", "expected_message"),
    [
        (("format_results", "PDF", "FAILED"), "all formats must pass"),
        (("format_results", "PPTX", None), "exactly four formats"),
        (("gates", "four_format_qna", "FAILED"), "all gates must pass"),
        (("gates", "citation", None), "exact gate set"),
        (("gates", "permission_denied_audit", "FAILED"), "all gates must pass"),
        (("gates", "incremental_update", "FAILED"), "all gates must pass"),
        (("gates", "delete_invalidation", "FAILED"), "all gates must pass"),
        (("gates", "cleanup_audit", "FAILED"), "all gates must pass"),
    ],
)
def test_receipt_refuses_missing_or_failed_gate(
    mutation: tuple[str, str, str | None],
    expected_message: str,
) -> None:
    runner = _load_runner()
    formats = {name: "PASS" for name in ("PDF", "DOCX", "XLSX", "PPTX")}
    gates = _passing_gates()
    target, key, value = mutation
    mapping = formats if target == "format_results" else gates
    if value is None:
        mapping.pop(key)
    else:
        mapping[key] = value

    with pytest.raises(runner.ProductSmokeError, match=expected_message):
        runner.build_demo_receipt(
            source_commit_sha="d" * 40,
            started_at=datetime.now(timezone.utc),
            finished_at=datetime.now(timezone.utc),
            duration_seconds=0,
            format_results=formats,
            gates=gates,
        )


@pytest.mark.parametrize(
    ("overrides", "expected_message"),
    [
        ({"source_commit_sha": "short"}, "source commit"),
        ({"duration_seconds": -1}, "duration"),
        ({"runtime": "OTHER"}, "runtime"),
        ({"runtime_version": "latest"}, "runtime version"),
    ],
)
def test_receipt_refuses_noncanonical_provenance(
    overrides: dict[str, object],
    expected_message: str,
) -> None:
    runner = _load_runner()
    arguments: dict[str, object] = {
        "source_commit_sha": "d" * 40,
        "started_at": datetime.now(timezone.utc),
        "finished_at": datetime.now(timezone.utc),
        "duration_seconds": 0,
        "format_results": {name: "PASS" for name in ("PDF", "DOCX", "XLSX", "PPTX")},
        "gates": _passing_gates(),
    }
    arguments.update(overrides)

    with pytest.raises(runner.ProductSmokeError, match=expected_message):
        runner.build_demo_receipt(**arguments)


def test_runner_source_preserves_required_real_execution_order() -> None:
    source = RUNNER_PATH.read_text(encoding="utf-8")
    assert "def _preflight_target(" in source
    start = source.index("def run_four_format_demo(")
    next_definition = source.find("\ndef ", start + len("def run_four_format_demo("))
    assert next_definition != -1
    runner = source[start:next_definition]

    ordered_contracts = (
        "_preflight_target(",
        "_resolve_demo_upload_fixture(",
        "_reconcile_owned_fixture_state(",
        "build_demo_fixtures(",
        "ManualUploadService.create(",
        "_execute_and_validate_qna(",
        "ManualUploadService.create_version(",
        "_assert_permission_denied_audit(",
        "ManualUploadCleanupService.request(",
        "_assert_cleanup_audit(",
        "_assert_historical_citations_preserved(",
        "_assert_post_delete_invalidation(",
        "canonical_demo_receipt(",
    )
    positions = [runner.index(contract) for contract in ordered_contracts]
    assert positions == sorted(positions)
    assert "AI_BOX_DEMO_TENANT_ID" in source
    assert "AI_BOX_DEMO_DEPLOYMENT_ID" in source
    assert "DEMO_UPLOAD:BLOCKED:ANSWER_RUNTIME_BINDING_UNAVAILABLE" in source
    assert "DifyAnswerWorkflowProvider" in source
    assert "ConversationQueryService.execute(" in source
    assert 'Event.event_type == "permission.denied"' in source
    assert 'Event.event_type == event_type' in source
    assert "denied_guard = _RuntimeMustNotBeCalled()" in runner
    assert "retrieval_provider=denied_guard" in runner
    assert "workflow_provider=denied_guard" in runner
    assert "newest Tenant" not in source
    assert "first Tenant" not in source
    assert "TRUNCATE" not in source.upper()
    assert "RuntimeBindingService.begin(" not in runner
    assert "DifyRuntimeBootstrapAdapter(" not in runner
    assert "secret_store.store(" not in runner
    assert "document_ids=document_ids" in runner


def test_denied_runtime_guard_fails_if_any_provider_is_resolved() -> None:
    runner = _load_runner()
    guard = runner._RuntimeMustNotBeCalled()

    with pytest.raises(runner.ProductSmokeError, match="runtime called for denied query"):
        guard.resolve(object())


def test_historical_citation_snapshot_is_content_free_metadata() -> None:
    runner = _load_runner()
    fields = set(runner._HistoricalCitationSnapshot.__dataclass_fields__)

    assert fields == {
        "citation_id",
        "message_id",
        "document_id",
        "document_version_id",
        "locator_json",
        "display_snapshot_json",
        "source_snapshot_json",
    }
    assert fields.isdisjoint({"question", "answer", "content", "content_hash"})


def test_xlsx_locator_uses_product_contract_column_names() -> None:
    runner = _load_runner()

    runner._assert_locator(
        {
            "kind": "xlsx",
            "sheet": "Summary",
            "row_start": 1,
            "row_end": 2,
            "column_start": 1,
            "column_end": 3,
        },
        "xlsx",
    )

    with pytest.raises(runner.ProductSmokeError, match="XLSX citation range"):
        runner._assert_locator(
            {
                "kind": "xlsx",
                "sheet": "Summary",
                "row_start": 1,
                "row_end": 2,
                "col_start": 1,
                "col_end": 3,
            },
            "xlsx",
        )
