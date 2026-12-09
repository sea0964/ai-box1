from __future__ import annotations

import importlib.util
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "scripts" / "product-google-drive-demo.py"
PREPROD_PATH = ROOT / "scripts" / "cloud-private-preprod.sh"


def _load_runner():
    spec = importlib.util.spec_from_file_location(
        "product_google_drive_demo_runner",
        RUNNER_PATH,
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _passing_gates() -> dict[str, str]:
    return {
        "initial_sync": "PASS",
        "four_format_ready": "PASS",
        "incremental_sync": "PASS",
        "cursor_integrity": "PASS",
        "google_auth_failure_gate": "PASS",
        "qna": "PASS",
        "citation": "PASS",
        "permission_denial": "PASS",
        "permission_denied_audit": "PASS",
        "sync_audit": "PASS",
    }


def test_closed_pass_receipt_is_canonical_and_redacted() -> None:
    runner = _load_runner()
    started = datetime(2026, 9, 6, 2, 0, tzinfo=timezone.utc)
    finished = datetime(2026, 9, 6, 2, 3, tzinfo=timezone.utc)

    receipt = runner.build_pass_receipt(
        source_commit_sha="a" * 40,
        started_at=started,
        finished_at=finished,
        duration_seconds=180,
        gates=_passing_gates(),
    )
    encoded = runner.canonical_receipt(receipt)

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
        "runtime",
        "runtime_version",
        "initial_sync",
        "four_format_ready",
        "incremental_sync",
        "cursor_integrity",
        "google_auth_failure_gate",
        "qna",
        "citation",
        "permission_denial",
        "permission_denied_audit",
        "sync_audit",
        "started_at",
        "finished_at",
        "duration_seconds",
    }
    assert receipt["status"] == "PASS"
    assert receipt["plan_item"] == "DEMO-GDRIVE"
    assert receipt["runtime_version"] == "1.17.0"
    assert receipt["started_at"] == "2026-09-06T02:00:00Z"
    assert receipt["finished_at"] == "2026-09-06T02:03:00Z"

    lowered = encoded.lower()
    for forbidden in (
        "tenant_id",
        "deployment_id",
        "source_id",
        "membership_id",
        "folder_id",
        "file_id",
        "file_name",
        "question",
        "answer",
        "citation_text",
        "content_hash",
        "credential_ref",
        "refresh_token",
        "client_secret",
        "runtime_dataset_id",
        "runtime_document_id",
    ):
        assert forbidden not in lowered


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (("initial_sync", "FAILED"), "all gates must pass"),
        (("incremental_sync", "NOT_EXECUTED"), "all gates must pass"),
        (("google_auth_failure_gate", "NOT_EXECUTED"), "all gates must pass"),
        (("qna", "FAILED"), "all gates must pass"),
        (("qna", "UNVERIFIED"), "all gates must pass"),
        (("permission_denied_audit", None), "exact gate set"),
    ],
)
def test_pass_receipt_refuses_incomplete_acceptance(
    mutation: tuple[str, str | None],
    message: str,
) -> None:
    runner = _load_runner()
    gates = _passing_gates()
    key, value = mutation
    if value is None:
        gates.pop(key)
    else:
        gates[key] = value

    with pytest.raises(runner.GoogleDriveDemoError, match=message):
        runner.build_pass_receipt(
            source_commit_sha="a" * 40,
            started_at=datetime.now(timezone.utc),
            finished_at=datetime.now(timezone.utc),
            duration_seconds=1,
            gates=gates,
        )


def test_blocked_receipt_uses_closed_stop_codes_and_never_claims_pass() -> None:
    runner = _load_runner()
    receipt = runner.build_blocked_receipt(
        source_commit_sha="b" * 40,
        phase="initial",
        stop_code="GDRIVE_DEMO_OAUTH_CREDENTIAL_REQUIRED",
        completed_gates={"initial_sync": "NOT_EXECUTED"},
    )

    assert set(receipt) == {
        "format",
        "version",
        "plan_item",
        "status",
        "source_commit_sha",
        "phase",
        "stop_code",
        "completed_gates",
    }
    assert receipt["status"] == "BLOCKED"
    assert receipt["completed_gates"] == {"initial_sync": "NOT_EXECUTED"}
    assert "PASS\"" not in runner.canonical_receipt(receipt)

    with pytest.raises(runner.GoogleDriveDemoError, match="stop code"):
        runner.build_blocked_receipt(
            source_commit_sha="b" * 40,
            phase="initial",
            stop_code="provider said invalid_grant for user@example.test",
            completed_gates={},
        )


def test_blocked_receipt_preserves_unverified_answer_semantics() -> None:
    runner = _load_runner()
    receipt = runner.build_blocked_receipt(
        source_commit_sha="b" * 40,
        phase="current",
        stop_code="GDRIVE_CURRENT_READBACK_ONLY",
        completed_gates={"qna": "UNVERIFIED", "citation": "PASS"},
    )

    assert receipt["status"] == "BLOCKED"
    assert receipt["completed_gates"] == {
        "citation": "PASS",
        "qna": "UNVERIFIED",
    }


@pytest.mark.parametrize(
    "name",
    [
        "GOOGLE_REFRESH_TOKEN",
        "GOOGLE_CLIENT_SECRET",
        "GOOGLE_OAUTH_CREDENTIAL_JSON",
        "GOOGLE_APPLICATION_CREDENTIALS",
    ],
)
def test_runner_rejects_raw_google_credential_inputs(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    runner = _load_runner()
    monkeypatch.setenv(name, "must-not-enter-runner")

    with pytest.raises(runner.GoogleDriveDemoError, match="raw OAuth input"):
        runner.reject_raw_oauth_environment()


def test_runner_source_has_real_product_order_and_fail_closed_gates() -> None:
    source = RUNNER_PATH.read_text(encoding="utf-8")
    assert "def run_google_drive_demo(" in source
    start = source.index("def run_google_drive_demo(")
    end = source.index("\ndef main(", start)
    runner = source[start:end]

    ordered = (
        "reject_raw_oauth_environment()",
        "_preflight_target(",
        "_snapshot_source_state(",
        "GoogleDriveSyncService.sync_once(",
        "_validate_sync_result(",
        "_execute_denied_probe(",
        "_execute_qna_probe(",
        "canonical_receipt(",
    )
    positions = [
        runner.rindex(item) if item == "canonical_receipt(" else runner.index(item)
        for item in ordered
    ]
    assert positions == sorted(positions)

    for required in (
        "AI_BOX_DEMO_TENANT_ID",
        "AI_BOX_DEMO_DEPLOYMENT_ID",
        "AI_BOX_DEMO_GDRIVE_SOURCE_ID",
        "AI_BOX_DEMO_GDRIVE_FOLDER_ID",
        "AI_BOX_DEMO_OWNER_MEMBERSHIP_ID",
        "AI_BOX_DEMO_DENIED_MEMBERSHIP_ID",
        "AI_BOX_DEMO_GDRIVE_PHASE",
        "AI_BOX_SOURCE_COMMIT_SHA",
        "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH",
        "KnowledgeSourceSyncState.scope_ref",
        "RuntimeBindingResolver.resolve(",
        "AnswerRuntimeBindingResolver.resolve(",
        "DifyKnowledgeRuntimeAdapter",
        "DifyRetrievalAdapterProvider",
        "DifyAnswerWorkflowProvider",
        "ConversationQueryService.execute(",
        'Event.event_type == "permission.denied"',
        'Event.resource_type == "knowledge_base"',
        'Event.payload["knowledge_base_id"].astext',
        'Event.event_type == "knowledge_source.sync_completed"',
        "GDRIVE_INITIAL_STATE_ALREADY_CONSUMED",
        "ANSWER_RUNTIME_UNAVAILABLE",
        "GDRIVE_LIVE_AUTH_REVOCATION_ACTION_REQUIRED",
        "SOURCE_SHA_MISMATCH",
    ):
        assert required in source

    assert "secret_store.store(" not in source
    assert "secret_store.retire(" not in source
    assert "google-auth-oauthlib" not in source
    assert "TRUNCATE" not in source.upper()
    assert "DELETE FROM" not in source.upper()
    assert "UPDATE secret_records" not in source


def test_preprod_wrapper_passes_only_nonsecret_google_drive_inputs() -> None:
    script = PREPROD_PATH.read_text(encoding="utf-8")
    wrapper = script[
        script.index("run_demo_google_drive_probe()") : script.index(
            "\nprepare_interactive_tenant_admin_invitation()"
        )
    ]
    assert "run_demo_google_drive_probe()" in script
    assert "  product-google-drive-demo)\n" in script
    assert (
        'worker python - < "${ROOT_DIR}/scripts/product-google-drive-demo.py"'
        in script
    )
    for name in (
        "AI_BOX_DEMO_TENANT_ID",
        "AI_BOX_DEMO_DEPLOYMENT_ID",
        "AI_BOX_DEMO_GDRIVE_SOURCE_ID",
        "AI_BOX_DEMO_GDRIVE_FOLDER_ID",
        "AI_BOX_DEMO_OWNER_MEMBERSHIP_ID",
        "AI_BOX_DEMO_DENIED_MEMBERSHIP_ID",
        "AI_BOX_DEMO_GDRIVE_PHASE",
    ):
        assert f'-e {name}="${{' in wrapper
    assert '-e AI_BOX_SOURCE_COMMIT_SHA="${' not in wrapper
    for forbidden in (
        "GOOGLE_REFRESH_TOKEN",
        "GOOGLE_CLIENT_SECRET",
        "GOOGLE_OAUTH_CREDENTIAL_JSON",
        "GOOGLE_APPLICATION_CREDENTIALS",
    ):
        assert f"-e {forbidden}" not in wrapper


def test_preprod_wrapper_allows_read_only_current_phase() -> None:
    script = PREPROD_PATH.read_text(encoding="utf-8")
    wrapper = script[
        script.index("run_demo_google_drive_probe()") : script.index(
            "\nprepare_interactive_tenant_admin_invitation()"
        )
    ]
    assert '"${phase}" != "current"' in wrapper


def test_preprod_wrapper_accepts_bounded_existing_source_incremental_phase() -> None:
    script = PREPROD_PATH.read_text(encoding="utf-8")
    wrapper = script[
        script.index("run_demo_google_drive_probe()") : script.index(
            "\nprepare_interactive_tenant_admin_invitation()"
        )
    ]
    assert '"${phase}" != "current-incremental"' in wrapper
    assert '-e AI_BOX_DEMO_GDRIVE_CHANGED_FILE_ID="${' in wrapper


def test_runner_environment_contract_contains_no_plaintext_credential_path() -> None:
    source = RUNNER_PATH.read_text(encoding="utf-8")
    forbidden = {
        "GOOGLE_REFRESH_TOKEN",
        "GOOGLE_CLIENT_SECRET",
        "GOOGLE_OAUTH_CREDENTIAL_JSON",
        "GOOGLE_APPLICATION_CREDENTIALS",
    }
    # Names appear only in the explicit rejection list, never in getenv calls.
    for name in forbidden:
        assert f'os.environ.get("{name}"' not in source
        assert f'os.getenv("{name}"' not in source

    assert "credential_ref" in source
    assert "SecretStore.read" not in source
    assert "LocalEncryptedSecretStore" in source


def test_import_does_not_read_environment_or_open_network(monkeypatch: pytest.MonkeyPatch) -> None:
    touched: list[str] = []

    def forbidden_getenv(key: str, default: str | None = None) -> str | None:
        touched.append(key)
        raise AssertionError("import must not read operator environment")

    monkeypatch.setattr(os, "getenv", forbidden_getenv)
    _load_runner()
    assert touched == []


def _configure_phase_runner(
    monkeypatch: pytest.MonkeyPatch,
    runner,
    *,
    phase: str,
    sync_error=None,
    consumed_initial: bool = False,
) -> None:
    source_sha = "a" * 40
    for name, value in {
        "AI_BOX_DEMO_TENANT_ID": "00000000-0000-0000-0000-000000000001",
        "AI_BOX_DEMO_DEPLOYMENT_ID": "00000000-0000-0000-0000-000000000002",
        "AI_BOX_DEMO_GDRIVE_SOURCE_ID": "00000000-0000-0000-0000-000000000003",
        "AI_BOX_DEMO_GDRIVE_FOLDER_ID": "folder-1",
        "AI_BOX_DEMO_OWNER_MEMBERSHIP_ID": "00000000-0000-0000-0000-000000000004",
        "AI_BOX_DEMO_DENIED_MEMBERSHIP_ID": "00000000-0000-0000-0000-000000000005",
        "AI_BOX_DEMO_GDRIVE_PHASE": phase,
        "AI_BOX_DEMO_SOURCE_COMMIT_SHA": source_sha,
        "AI_BOX_SOURCE_COMMIT_SHA": source_sha,
    }.items():
        monkeypatch.setenv(name, value)

    settings = SimpleNamespace(
        source_commit_sha=source_sha,
        database_url="postgresql+psycopg://unused",
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        dify_internal_url="http://unused.invalid",
        runtime_ingestion_scratch_root=Path("/tmp/unused"),
        app_version="test",
    )
    monkeypatch.setattr(runner, "get_runtime_ingestion_worker_settings", lambda: settings)
    monkeypatch.setattr(runner, "create_engine", lambda *_args, **_kwargs: object())

    class FakeSession:
        def __enter__(self):
            return object()

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setattr(
        runner,
        "sessionmaker",
        lambda **_kwargs: lambda: FakeSession(),
    )
    monkeypatch.setattr(runner, "EnvironmentMasterKeyProvider", lambda: object())
    monkeypatch.setattr(runner, "LocalEncryptedSecretStore", lambda *_args: object())
    monkeypatch.setattr(runner, "_build_normalizer", lambda _settings: object())
    monkeypatch.setattr(
        runner,
        "_build_runtime_adapter",
        lambda *_args, **_kwargs: object(),
    )
    target = SimpleNamespace(answer_runtime_available=True)
    monkeypatch.setattr(runner, "_preflight_target", lambda *_args, **_kwargs: target)
    if phase == "initial" and consumed_initial:
        cursor = "cursor-1"
        sync_generation = 1
        item_count = 4
        completed_sync_events = 1
    else:
        current_state = phase in {"current", "current-incremental"}
        cursor = (
            None
            if phase == "initial"
            else f"cursor-{5 if current_state else (1 if phase == 'incremental' else 2)}"
        )
        sync_generation = {
            "initial": 0,
            "incremental": 1,
            "auth-failure": 2,
            "current": 5,
            "current-incremental": 36,
        }[phase]
        item_count = 0 if phase == "initial" else 4
        completed_sync_events = {
            "initial": 0,
            "incremental": 1,
            "auth-failure": 2,
            "current": 5,
            "current-incremental": 36,
        }[phase]
    before = runner._SourceSnapshot(
        cursor=cursor,
        sync_generation=sync_generation,
        item_count=item_count,
        active_versions={},
        completed_sync_events=completed_sync_events,
    )
    monkeypatch.setattr(runner, "_snapshot_source_state", lambda *_args, **_kwargs: before)

    def sync_once(*_args, **_kwargs):
        if sync_error is not None:
            raise sync_error
        return object()

    monkeypatch.setattr(runner.GoogleDriveSyncService, "sync_once", sync_once)
    monkeypatch.setattr(runner, "_validate_sync_result", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        runner,
        "_validate_consumed_initial_evidence",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(runner, "_execute_denied_probe", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runner, "_execute_qna_probe", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runner, "_validate_auth_failure", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        runner,
        "_validate_prior_acceptance_evidence",
        lambda *_args, **_kwargs: None,
    )


@pytest.mark.parametrize(
    ("phase", "stop_code"),
    [
        ("initial", "WAITING_FOR_OPERATOR_INCREMENTAL_CHANGE"),
        ("incremental", "GDRIVE_LIVE_AUTH_REVOCATION_ACTION_REQUIRED"),
    ],
)
def test_runner_state_machine_stops_between_live_phases(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    stop_code: str,
) -> None:
    runner = _load_runner()
    _configure_phase_runner(monkeypatch, runner, phase=phase)

    receipt = json.loads(runner.run_google_drive_demo())

    assert receipt["status"] == "BLOCKED"
    assert receipt["stop_code"] == stop_code
    assert receipt["completed_gates"][
        "initial_sync" if phase == "initial" else "incremental_sync"
    ] == "PASS"


def test_current_phase_reads_existing_generation_without_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    _configure_phase_runner(monkeypatch, runner, phase="current")
    calls = {"current": 0, "denied": 0, "qna": 0}

    def current(*_args, **_kwargs):
        calls["current"] += 1

    def denied(*_args, **_kwargs):
        calls["denied"] += 1

    def qna(*_args, **_kwargs):
        calls["qna"] += 1

    monkeypatch.setattr(
        runner,
        "_validate_current_state_evidence",
        current,
        raising=False,
    )
    monkeypatch.setattr(runner, "_execute_denied_probe", denied)
    monkeypatch.setattr(runner, "_execute_qna_probe", qna)
    monkeypatch.setattr(
        runner.GoogleDriveSyncService,
        "sync_once",
        lambda *_args, **_kwargs: pytest.fail("current readback must not sync"),
    )

    receipt = json.loads(runner.run_google_drive_demo())

    assert calls == {"current": 1, "denied": 1, "qna": 1}
    assert receipt["status"] == "BLOCKED"
    assert receipt["phase"] == "current"
    assert receipt["stop_code"] == "GDRIVE_CURRENT_READBACK_ONLY"
    assert receipt["completed_gates"] == {
        "citation": "PASS",
        "cursor_integrity": "PASS",
        "four_format_ready": "PASS",
        "incremental_sync": "NOT_EXECUTED",
        "initial_sync": "NOT_EXECUTED",
        "permission_denial": "PASS",
        "permission_denied_audit": "PASS",
        "qna": "UNVERIFIED",
        "sync_audit": "PASS",
    }


def test_existing_source_incremental_requires_exact_file_and_runs_one_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    _configure_phase_runner(monkeypatch, runner, phase="current-incremental")
    monkeypatch.setenv("AI_BOX_DEMO_GDRIVE_CHANGED_FILE_ID", "drive-test-file")
    calls = {"current": 0, "target": 0, "sync": 0, "validate": 0}

    def current(*_args, **_kwargs):
        calls["current"] += 1

    def target(*_args, **kwargs):
        assert kwargs["source_item_id"] == "drive-test-file"
        calls["target"] += 1
        return SimpleNamespace(document_id=uuid.uuid4(), source_version="16")

    def sync(*_args, **_kwargs):
        calls["sync"] += 1
        return object()

    def validate(*_args, **kwargs):
        assert kwargs["phase"] == "current-incremental"
        assert kwargs["expected_item"].source_version == "16"
        calls["validate"] += 1

    monkeypatch.setattr(runner, "_validate_current_state_evidence", current)
    monkeypatch.setattr(runner, "_expected_incremental_item", target, raising=False)
    monkeypatch.setattr(runner.GoogleDriveSyncService, "sync_once", sync)
    monkeypatch.setattr(runner, "_validate_sync_result", validate)

    receipt = json.loads(runner.run_google_drive_demo())

    assert calls == {"current": 1, "target": 1, "sync": 1, "validate": 1}
    assert receipt["phase"] == "current-incremental"
    assert receipt["status"] == "BLOCKED"
    assert receipt["completed_gates"]["incremental_sync"] == "PASS"
    assert receipt["completed_gates"]["initial_sync"] == "NOT_EXECUTED"


def test_existing_source_incremental_rejects_missing_target_before_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    _configure_phase_runner(monkeypatch, runner, phase="current-incremental")
    monkeypatch.delenv("AI_BOX_DEMO_GDRIVE_CHANGED_FILE_ID", raising=False)
    monkeypatch.setattr(runner, "_validate_current_state_evidence", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        runner.GoogleDriveSyncService,
        "sync_once",
        lambda *_args, **_kwargs: pytest.fail("missing target must not sync"),
    )

    with pytest.raises(runner.GoogleDriveDemoError, match="AI_BOX_DEMO_GDRIVE_CHANGED_FILE_ID"):
        runner.run_google_drive_demo()


@pytest.mark.parametrize(
    ("changed_document", "source_version", "version_number", "ready_files", "expected"),
    [
        ("target", "17", 3, 1, True),
        ("other", "17", 3, 1, False),
        ("target", "16", 3, 1, False),
        ("target", "17", 2, 1, False),
        ("target", "17", 3, 0, False),
        ("target", "17", 3, 2, False),
    ],
)
def test_existing_source_incremental_requires_only_expected_new_version(
    changed_document: str,
    source_version: str,
    version_number: int,
    ready_files: int,
    expected: bool,
) -> None:
    runner = _load_runner()
    target_id, other_id = uuid.uuid4(), uuid.uuid4()
    target_before, other_before = uuid.uuid4(), uuid.uuid4()
    target_after, other_after = uuid.uuid4(), uuid.uuid4()
    before = {target_id: target_before, other_id: other_before}
    after = {
        target_id: target_after if changed_document == "target" else target_before,
        other_id: other_after if changed_document == "other" else other_before,
    }
    baseline = runner._ExpectedIncrementalItem(
        source_item_id="drive-file-id",
        document_id=target_id,
        source_version="16",
        document_version_number=2,
    )

    assert runner._single_expected_change_is_valid(
        before=before,
        after=after,
        baseline=baseline,
        current_source_version=source_version,
        current_version_number=version_number,
        ready_files=ready_files,
    ) is expected


def test_current_sync_event_accepts_noop_reauthorization_sync() -> None:
    runner = _load_runner()

    runner._validate_current_sync_event_payload(
        {
            "sync_generation": 5,
            "ready_files": 0,
            "reconcile_required": 0,
            "status": "HEALTHY",
        },
        sync_generation=5,
        active_item_count=4,
    )

    runner._validate_current_sync_event_payload(
        {
            "sync_generation": 36,
            "ready_files": 3,
            "reconcile_required": 0,
            "status": "HEALTHY",
        },
        sync_generation=36,
        active_item_count=5,
    )

    with pytest.raises(runner.GoogleDriveDemoError, match="GDRIVE_CURRENT_STATE_INCOMPLETE"):
        runner._validate_current_sync_event_payload(
            {
                "sync_generation": 5,
                "ready_files": -1,
                "reconcile_required": 0,
                "status": "HEALTHY",
            },
            sync_generation=5,
            active_item_count=4,
        )


def test_current_state_accepts_extra_ready_item_after_confirmed_async_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    source_item_id = uuid.uuid4()
    synced_at = datetime(2026, 9, 25, 11, 58, 17, tzinfo=timezone.utc)
    confirmed_at = datetime(2026, 9, 25, 11, 58, 18, tzinfo=timezone.utc)
    state = SimpleNamespace(
        status="HEALTHY",
        last_error_code=None,
        updated_at=confirmed_at,
        change_cursor="cursor-36",
        sync_generation=36,
        scope_kind="GOOGLE_DRIVE_FOLDER",
        scope_ref="folder-1",
    )
    sync_event = SimpleNamespace(
        occurred_at=synced_at,
        payload={
            "sync_generation": 36,
            "ready_files": 0,
            "reconcile_required": 1,
            "status": "DEGRADED",
        },
    )
    confirmation = SimpleNamespace(
        resource_id=str(source_item_id), occurred_at=confirmed_at
    )

    class FakeDb:
        def __init__(self):
            self.scalar_calls = 0
            self.scalars_calls = 0

        def scalar(self, _query):
            self.scalar_calls += 1
            return (state, sync_event, 0)[self.scalar_calls - 1]

        def scalars(self, _query):
            self.scalars_calls += 1
            return ((source_item_id,), (confirmation,))[self.scalars_calls - 1]

    active_versions = {uuid.uuid4(): uuid.uuid4() for _ in range(5)}
    before = runner._SourceSnapshot(
        cursor="cursor-36",
        sync_generation=36,
        item_count=5,
        active_versions=active_versions,
        completed_sync_events=36,
    )
    monkeypatch.setattr(
        runner,
        "_validate_ready_documents",
        lambda *_args, **_kwargs: active_versions,
    )

    assert runner._validate_current_state_evidence(
        FakeDb(),
        target=SimpleNamespace(
            tenant=SimpleNamespace(tenant_id=uuid.uuid4()),
            source=SimpleNamespace(source_id=uuid.uuid4()),
        ),
        before=before,
        selected_folder_id="folder-1",
    ) == active_versions


def test_current_readback_requires_every_extra_item_ready() -> None:
    runner = _load_runner()
    mime_types = tuple(runner._SUPPORTED_MEDIA_TYPES) + ("application/pdf",)
    items = tuple(
        SimpleNamespace(
            mime_type=mime_type,
            document_id=uuid.uuid4(),
        )
        for mime_type in mime_types
    )
    versions = {item.document_id: uuid.uuid4() for item in items}
    documents = {
        item.document_id: SimpleNamespace(
            document_id=item.document_id,
            active_document_version_id=versions[item.document_id],
        )
        for item in items
    }
    ready_versions = {
        version_id: SimpleNamespace(readiness_status="READY")
        for version_id in versions.values()
    }
    mapping = SimpleNamespace(
        mapping_id=uuid.uuid4(),
        runtime_document_id="runtime-doc",
        last_validated_at=datetime(2026, 9, 25, tzinfo=timezone.utc),
    )

    class FakeDb:
        def __init__(self, extra_ready: bool):
            self.extra_ready = extra_ready
            self.scalar_calls = 0

        def scalars(self, _query):
            return items

        def get(self, model, identifier):
            if model is runner.Document:
                return documents.get(identifier)
            if model is runner.DocumentVersion:
                return ready_versions.get(identifier)
            raise AssertionError("unexpected model")

        def scalar(self, _query):
            self.scalar_calls += 1
            if self.scalar_calls % 2:
                if not self.extra_ready and self.scalar_calls == 9:
                    return None
                return mapping
            return 1

    target = SimpleNamespace(
        tenant=SimpleNamespace(tenant_id=uuid.uuid4()),
        source=SimpleNamespace(source_id=uuid.uuid4()),
    )
    with pytest.raises(runner.GoogleDriveDemoError, match="GDRIVE_FOUR_FORMAT_READY_INCOMPLETE"):
        runner._validate_ready_documents(FakeDb(True), target=target)
    assert runner._validate_ready_documents(
        FakeDb(True), target=target, allow_extra_items=True
    ) == versions
    with pytest.raises(runner.GoogleDriveDemoError, match="GDRIVE_FOUR_FORMAT_READY_INCOMPLETE"):
        runner._validate_ready_documents(
            FakeDb(False), target=target, allow_extra_items=True
        )


@pytest.mark.parametrize("case", ["missing_confirmation", "unrelated_item", "pending_item", "stale_state"])
def test_current_state_rejects_unsettled_async_delete(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    runner = _load_runner()
    source_item_id = uuid.uuid4()
    synced_at = datetime(2026, 9, 25, 11, 58, 17, tzinfo=timezone.utc)
    confirmed_at = datetime(2026, 9, 25, 11, 58, 18, tzinfo=timezone.utc)
    state = SimpleNamespace(
        status="HEALTHY",
        last_error_code=None,
        updated_at=synced_at if case == "stale_state" else confirmed_at,
        change_cursor="cursor-36",
        sync_generation=36,
        scope_kind="GOOGLE_DRIVE_FOLDER",
        scope_ref="folder-1",
    )
    sync_event = SimpleNamespace(
        occurred_at=synced_at,
        payload={
            "sync_generation": 36,
            "ready_files": 0,
            "reconcile_required": 1,
            "status": "DEGRADED",
        },
    )
    confirmation = SimpleNamespace(
        resource_id=(str(uuid.uuid4()) if case == "unrelated_item" else str(source_item_id)),
        occurred_at=confirmed_at,
    )

    class FakeDb:
        def __init__(self):
            self.scalar_calls = 0
            self.scalars_calls = 0

        def scalar(self, _query):
            self.scalar_calls += 1
            return (state, sync_event, 1 if case == "pending_item" else 0)[self.scalar_calls - 1]

        def scalars(self, _query):
            self.scalars_calls += 1
            confirmations = () if case == "missing_confirmation" else (confirmation,)
            return ((source_item_id,), confirmations)[self.scalars_calls - 1]

    before = runner._SourceSnapshot(
        cursor="cursor-36",
        sync_generation=36,
        item_count=5,
        active_versions={uuid.uuid4(): uuid.uuid4() for _ in range(5)},
        completed_sync_events=36,
    )
    monkeypatch.setattr(
        runner,
        "_validate_ready_documents",
        lambda *_args, **_kwargs: before.active_versions,
    )

    with pytest.raises(runner.GoogleDriveDemoError, match="GDRIVE_CURRENT_STATE_INCOMPLETE"):
        runner._validate_current_state_evidence(
            FakeDb(),
            target=SimpleNamespace(
                tenant=SimpleNamespace(tenant_id=uuid.uuid4()),
                source=SimpleNamespace(source_id=uuid.uuid4()),
            ),
            before=before,
            selected_folder_id="folder-1",
        )


def test_consumed_initial_resumes_acceptance_without_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    _configure_phase_runner(
        monkeypatch,
        runner,
        phase="initial",
        consumed_initial=True,
    )
    calls = {"prior": 0, "denied": 0, "qna": 0}

    def prior(*_args, **_kwargs):
        calls["prior"] += 1
        return {}

    def denied(*_args, **_kwargs):
        calls["denied"] += 1

    def qna(*_args, **_kwargs):
        calls["qna"] += 1

    monkeypatch.setattr(runner, "_validate_consumed_initial_evidence", prior)
    monkeypatch.setattr(runner, "_execute_denied_probe", denied)
    monkeypatch.setattr(runner, "_execute_qna_probe", qna)
    monkeypatch.setattr(
        runner,
        "_build_normalizer",
        lambda *_args, **_kwargs: pytest.fail("resume must not build normalizer"),
    )
    monkeypatch.setattr(
        runner,
        "_build_runtime_adapter",
        lambda *_args, **_kwargs: pytest.fail("resume must not build runtime adapter"),
    )
    monkeypatch.setattr(
        runner.GoogleDriveSyncService,
        "sync_once",
        lambda *_args, **_kwargs: pytest.fail("resume must not sync"),
    )

    receipt = json.loads(runner.run_google_drive_demo())

    assert calls == {"prior": 1, "denied": 1, "qna": 1}
    assert receipt["status"] == "BLOCKED"
    assert receipt["stop_code"] == "WAITING_FOR_OPERATOR_INCREMENTAL_CHANGE"
    assert receipt["completed_gates"] == {
        "citation": "PASS",
        "cursor_integrity": "PASS",
        "four_format_ready": "PASS",
        "initial_sync": "PASS",
        "permission_denial": "PASS",
        "permission_denied_audit": "PASS",
        "qna": "UNVERIFIED",
        "sync_audit": "PASS",
    }


def test_generation_two_cannot_masquerade_as_consumed_initial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    _configure_phase_runner(
        monkeypatch,
        runner,
        phase="initial",
        consumed_initial=True,
    )
    monkeypatch.setattr(
        runner,
        "_snapshot_source_state",
        lambda *_args, **_kwargs: runner._SourceSnapshot(
            cursor="cursor-2",
            sync_generation=2,
            item_count=4,
            active_versions={},
            completed_sync_events=2,
        ),
    )
    monkeypatch.setattr(
        runner.GoogleDriveSyncService,
        "sync_once",
        lambda *_args, **_kwargs: pytest.fail("invalid resume must not sync"),
    )

    with pytest.raises(
        runner.GoogleDriveDemoError,
        match="GDRIVE_INITIAL_STATE_ALREADY_CONSUMED",
    ):
        runner.run_google_drive_demo()


@pytest.mark.parametrize(
    ("state_change", "payload_change"),
    [
        ({"status": "DEGRADED"}, {}),
        ({"scope_kind": "SMB_SHARE"}, {}),
        ({"scope_ref": "wrong-folder"}, {}),
        ({"change_cursor": None}, {}),
        ({"sync_generation": 2}, {}),
        ({}, {"sync_generation": 2}),
        ({}, {"ready_files": 3}),
        ({}, {"reconcile_required": 1}),
        ({}, {"status": "DEGRADED"}),
    ],
)
def test_consumed_initial_evidence_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    state_change: dict[str, object],
    payload_change: dict[str, object],
) -> None:
    runner = _load_runner()
    state = SimpleNamespace(
        status="HEALTHY",
        change_cursor="cursor-1",
        sync_generation=1,
        scope_kind="GOOGLE_DRIVE_FOLDER",
        scope_ref="folder-1",
    )
    for name, value in state_change.items():
        setattr(state, name, value)
    payload = {
        "sync_generation": 1,
        "ready_files": 4,
        "reconcile_required": 0,
        "status": "HEALTHY",
    }
    payload.update(payload_change)
    event = SimpleNamespace(payload=payload)

    class FakeDb:
        def scalar(self, _query):
            return state

        def scalars(self, _query):
            return (event,)

    active_versions = {object(): object() for _ in range(4)}
    before = runner._SourceSnapshot(
        cursor="cursor-1",
        sync_generation=1,
        item_count=4,
        active_versions=active_versions,
        completed_sync_events=1,
    )
    monkeypatch.setattr(
        runner,
        "_validate_ready_documents",
        lambda *_args, **_kwargs: before.active_versions,
    )

    with pytest.raises(
        runner.GoogleDriveDemoError,
        match="GDRIVE_PRIOR_ACCEPTANCE_EVIDENCE_INCOMPLETE",
    ):
        runner._validate_consumed_initial_evidence(
            FakeDb(),
            target=SimpleNamespace(
                tenant=SimpleNamespace(tenant_id=object()),
                source=SimpleNamespace(source_id=object()),
            ),
            before=before,
            selected_folder_id="folder-1",
        )


@pytest.mark.parametrize("event_count", [0, 2])
def test_consumed_initial_evidence_requires_exactly_one_sync_event(
    monkeypatch: pytest.MonkeyPatch,
    event_count: int,
) -> None:
    runner = _load_runner()
    state = SimpleNamespace(
        status="HEALTHY",
        change_cursor="cursor-1",
        sync_generation=1,
        scope_kind="GOOGLE_DRIVE_FOLDER",
        scope_ref="folder-1",
    )

    class FakeDb:
        def scalar(self, _query):
            return state

        def scalars(self, _query):
            event = SimpleNamespace(
                payload={
                    "sync_generation": 1,
                    "ready_files": 4,
                    "reconcile_required": 0,
                    "status": "HEALTHY",
                }
            )
            return (event,) * event_count

    active_versions = {object(): object() for _ in range(4)}
    before = runner._SourceSnapshot(
        cursor="cursor-1",
        sync_generation=1,
        item_count=4,
        active_versions=active_versions,
        completed_sync_events=1,
    )
    monkeypatch.setattr(
        runner,
        "_validate_ready_documents",
        lambda *_args, **_kwargs: before.active_versions,
    )

    with pytest.raises(
        runner.GoogleDriveDemoError,
        match="GDRIVE_PRIOR_ACCEPTANCE_EVIDENCE_INCOMPLETE",
    ):
        runner._validate_consumed_initial_evidence(
            FakeDb(),
            target=SimpleNamespace(
                tenant=SimpleNamespace(tenant_id=object()),
                source=SimpleNamespace(source_id=object()),
            ),
            before=before,
            selected_folder_id="folder-1",
        )


def test_consumed_initial_evidence_accepts_exact_persisted_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    active_versions = {object(): object() for _ in range(4)}
    before = runner._SourceSnapshot(
        cursor="cursor-1",
        sync_generation=1,
        item_count=4,
        active_versions=active_versions,
        completed_sync_events=1,
    )
    state = SimpleNamespace(
        status="HEALTHY",
        change_cursor="cursor-1",
        sync_generation=1,
        scope_kind="GOOGLE_DRIVE_FOLDER",
        scope_ref="folder-1",
    )
    event = SimpleNamespace(
        payload={
            "sync_generation": 1,
            "ready_files": 4,
            "reconcile_required": 0,
            "status": "HEALTHY",
        }
    )

    class FakeDb:
        def scalar(self, _query):
            return state

        def scalars(self, _query):
            return (event,)

    monkeypatch.setattr(
        runner,
        "_validate_ready_documents",
        lambda *_args, **_kwargs: active_versions,
    )

    assert (
        runner._validate_consumed_initial_evidence(
            FakeDb(),
            target=SimpleNamespace(
                tenant=SimpleNamespace(tenant_id=object()),
                source=SimpleNamespace(source_id=object()),
            ),
            before=before,
            selected_folder_id="folder-1",
        )
        == active_versions
    )


def test_qna_probe_uses_natural_business_question_without_source_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    document_version_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
    source_id = uuid.UUID("00000000-0000-0000-0000-000000000002")
    captured: list[str] = []

    class FakeDb:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def scalars(self, _query):
            return (document_version_id,)

    def execute(_db, *, context, request, retrieval_provider, workflow_provider):
        del context, retrieval_provider, workflow_provider
        captured.append(request.question)
        return SimpleNamespace(
            message=SimpleNamespace(
                answer_status=runner.AnswerStatus.ANSWERED,
                content="已找到資料。",
            ),
            citations=(
                SimpleNamespace(
                    source_id=source_id,
                    document_version_id=document_version_id,
                ),
            ),
        )

    monkeypatch.setattr(runner, "DifyRetrievalAdapterProvider", lambda **_kwargs: object())
    monkeypatch.setattr(runner, "DifyAnswerWorkflowProvider", lambda **_kwargs: object())
    monkeypatch.setattr(runner.ConversationQueryService, "execute", execute)
    runner._execute_qna_probe(
        lambda: FakeDb(),
        target=SimpleNamespace(
            answer_runtime_available=True,
            owner_context=object(),
            knowledge_base=SimpleNamespace(
                knowledge_base_id=uuid.UUID("00000000-0000-0000-0000-000000000003")
            ),
            tenant=SimpleNamespace(tenant_id=object()),
            source=SimpleNamespace(source_id=source_id),
        ),
        settings=SimpleNamespace(dify_internal_url="http://unused.invalid"),
        secret_store=object(),
    )

    assert captured == [
        "要申請設備故障維修，除了設備序號，還需要提供哪些現場資訊？請附資料來源。"
    ]
    assert "請根據 Google Drive 文件" not in RUNNER_PATH.read_text(encoding="utf-8")


def test_runner_accepts_only_verified_oauth_refresh_revocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    _configure_phase_runner(
        monkeypatch,
        runner,
        phase="auth-failure",
        sync_error=runner.GoogleDriveSyncFailed(
            runner.GoogleDriveSyncErrorCode.OAUTH_REFRESH_REVOKED
        ),
    )

    receipt = json.loads(runner.run_google_drive_demo())

    assert receipt["status"] == "PASS"
    assert all(receipt[name] == "PASS" for name in _passing_gates())


@pytest.mark.parametrize(
    "code_name",
    ["CREDENTIAL_INVALID", "PROVIDER_UNAUTHORIZED"],
)
def test_runner_rejects_non_proven_auth_failures(
    monkeypatch: pytest.MonkeyPatch,
    code_name: str,
) -> None:
    runner = _load_runner()
    _configure_phase_runner(
        monkeypatch,
        runner,
        phase="auth-failure",
        sync_error=runner.GoogleDriveSyncFailed(
            getattr(runner.GoogleDriveSyncErrorCode, code_name)
        ),
    )

    with pytest.raises(runner.GoogleDriveDemoError, match="GDRIVE_SYNC_FAILED"):
        runner.run_google_drive_demo()


def test_prior_phase_facts_require_exact_two_generation_history() -> None:
    runner = _load_runner()
    first = datetime(2026, 9, 6, 1, 0, tzinfo=timezone.utc)
    second = datetime(2026, 9, 6, 1, 5, tzinfo=timezone.utc)
    accepted = runner._PriorAcceptanceFacts(
        sync_generation=2,
        sync_events=(
            runner._PriorSyncEvidence(1, 4, first),
            runner._PriorSyncEvidence(2, 1, second),
        ),
        version_counts=(1, 1, 1, 2),
        citation_times=(datetime(2026, 9, 6, 1, 6, tzinfo=timezone.utc),),
        denial_times=(datetime(2026, 9, 6, 1, 7, tzinfo=timezone.utc),),
    )

    runner._validate_prior_gate_facts(accepted)

    invalid = (
        runner._PriorAcceptanceFacts(**{**accepted.__dict__, "sync_generation": 3}),
        runner._PriorAcceptanceFacts(
            **{
                **accepted.__dict__,
                "sync_events": accepted.sync_events
                + (runner._PriorSyncEvidence(3, 0, second),),
            }
        ),
        runner._PriorAcceptanceFacts(**{**accepted.__dict__, "version_counts": (1, 1, 2, 2)}),
        runner._PriorAcceptanceFacts(
            **{
                **accepted.__dict__,
                "citation_times": (datetime(2026, 9, 6, 1, 4, tzinfo=timezone.utc),),
            }
        ),
        runner._PriorAcceptanceFacts(
            **{
                **accepted.__dict__,
                "denial_times": (datetime(2026, 9, 6, 1, 4, tzinfo=timezone.utc),),
            }
        ),
    )
    for facts in invalid:
        with pytest.raises(
            runner.GoogleDriveDemoError,
            match="GDRIVE_PRIOR_ACCEPTANCE_EVIDENCE_INCOMPLETE",
        ):
            runner._validate_prior_gate_facts(facts)
