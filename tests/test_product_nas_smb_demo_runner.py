from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "scripts" / "product-nas-smb-demo.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("product_nas_smb_demo_runner", RUNNER_PATH)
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
        "confirmed_delete": "PASS",
        "qna": "PASS",
        "citation": "PASS",
        "permission_denial": "PASS",
        "permission_denied_audit": "PASS",
        "sync_audit": "PASS",
    }


def _passing_continuation_gates() -> dict[str, str]:
    return {
        "current_source_baseline": "PASS",
        "current_source_incremental": "PASS",
        "current_source_confirmed_delete": "PASS",
        "qna": "PASS",
        "citation": "PASS",
        "permission_denial": "PASS",
        "permission_denied_audit": "PASS",
        "sync_audit": "PASS",
    }


def test_pass_receipt_is_canonical_redacted_and_requires_every_gate() -> None:
    runner = _load_runner()
    receipt = runner.build_pass_receipt(
        source_commit_sha="a" * 40,
        started_at=datetime(2026, 9, 7, 1, tzinfo=timezone.utc),
        finished_at=datetime(2026, 9, 7, 1, 12, tzinfo=timezone.utc),
        duration_seconds=720,
        gates=_passing_gates(),
    )
    encoded = runner.canonical_receipt(receipt)
    assert receipt["format"] == "AI_BOX_DEMO_NAS_SMB_RECEIPT"
    assert receipt["plan_item"] == "DEMO-NAS"
    assert receipt["status"] == "PASS"
    assert encoded == json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    for forbidden in (
        "tenant_id", "source_id", "membership_id", "approved_ipv4", "share_name",
        "username", "password", "credential_ref", "runtime_dataset_id", "runtime_document_id",
    ):
        assert forbidden not in encoded.lower()
    incomplete = _passing_gates()
    incomplete["confirmed_delete"] = "NOT_EXECUTED"
    with pytest.raises(runner.NasSmbDemoError, match="all gates must pass"):
        runner.build_pass_receipt(
            source_commit_sha="a" * 40,
            started_at=datetime.now(timezone.utc),
            finished_at=datetime.now(timezone.utc),
            duration_seconds=1,
            gates=incomplete,
        )


def test_runner_source_uses_product_state_secret_store_and_host_mount_boundary() -> None:
    source = RUNNER_PATH.read_text(encoding="utf-8")
    start = source.index("def run_nas_smb_demo(")
    end = source.index("\ndef main(", start)
    runner = source[start:end]
    ordered = (
        "require_private_mount_namespace()",
        "_preflight_target(",
        "secret_store.read(",
        "mounted_cifs_share(",
        "materialize_snapshot(",
        "NasSmbSyncService.sync_once(",
        "_validate_sync_result(",
        "_execute_denied_probe(",
        "_execute_qna_probe(",
        "canonical_receipt(",
    )
    positions = [
        runner.rindex(item)
        if item in {"_execute_denied_probe(", "_execute_qna_probe(", "canonical_receipt("}
        else runner.index(item)
        for item in ordered
    ]
    assert positions == sorted(positions)
    for required in (
        "AI_BOX_DEMO_NAS_PHASE",
        "AI_BOX_DEMO_TENANT_ID",
        "AI_BOX_DEMO_DEPLOYMENT_ID",
        "AI_BOX_DEMO_NAS_SOURCE_ID",
        "AI_BOX_DEMO_OWNER_MEMBERSHIP_ID",
        "AI_BOX_DEMO_QA_MEMBERSHIP_ID",
        "AI_BOX_DEMO_DENIED_MEMBERSHIP_ID",
        "AI_BOX_DEMO_NAS_FAILED_RECOVERY_RECEIPT_1",
        "AI_BOX_DEMO_NAS_FAILED_RECOVERY_RECEIPT_2",
        "NAS_SMB_USERNAME_PASSWORD",
        "CifsMountProfile",
        "MountedShareAdapter",
        "MaterializedShareSnapshot",
        "PgQueuerBackgroundJobDispatcher",
        "DifyKnowledgeRuntimeAdapter",
        "ConversationQueryService.execute(",
        'Event.event_type == "permission.denied"',
    ):
        assert required in source
    for forbidden in (
        "AI_BOX_DEMO_NAS_USERNAME",
        "AI_BOX_DEMO_NAS_PASSWORD",
        "subprocess.Popen",
        "shell=True",
        "mount -t cifs",
    ):
        assert forbidden not in source


@pytest.mark.parametrize("phase", ["initial", "incremental", "confirmed-delete"])
def test_phase_contract_accepts_only_reviewed_phases(phase: str) -> None:
    runner = _load_runner()
    assert runner.validated_phase(phase) == phase
    with pytest.raises(runner.NasSmbDemoError):
        runner.validated_phase("recursive" if phase == "initial" else "schedule")


@pytest.mark.parametrize(
    "phase",
    [
        "current-baseline",
        "current-incremental",
        "current-confirmed-delete",
        "current-confirmed-delete-recovery",
    ],
)
def test_phase_contract_accepts_current_source_continuation_phases(phase: str) -> None:
    runner = _load_runner()
    assert runner.validated_phase(phase) == phase


def _confirmed_delete_recovery_receipts(runner, *, source_sha: str, operation_id):
    base_versions = {
        path: runner.uuid.uuid4() for path in runner._CURRENT_SOURCE_BASE_PATHS
    }
    transient_version = runner.uuid.uuid4()
    before = runner._Snapshot(
        generation=4,
        cursor="generation-4",
        active_versions={runner.uuid.uuid4(): value for value in base_versions.values()},
        active_items=4,
        completed_sync_events=4,
        active_versions_by_path={
            **base_versions,
            runner._CURRENT_SOURCE_TRANSIENT_PATH: runner.uuid.uuid4(),
        },
    )
    after = runner._Snapshot(
        generation=5,
        cursor="generation-5",
        active_versions={runner.uuid.uuid4(): value for value in base_versions.values()},
        active_items=4,
        completed_sync_events=5,
        active_versions_by_path={
            **base_versions,
            runner._CURRENT_SOURCE_TRANSIENT_PATH: transient_version,
        },
    )
    chain = runner._build_continuation_chain(
        source_commit_sha=source_sha,
        operation_id=operation_id,
        phase="current-incremental",
        before=before,
        after=after,
        prior_chain_fingerprint="a" * 64,
    )
    prior = runner.build_blocked_receipt(
        source_commit_sha=source_sha,
        phase="current-incremental",
        stop_code="WAITING_FOR_OPERATOR_CURRENT_CONFIRMED_DELETE",
        completed_gates={
            "current_source_incremental": "PASS",
            "permission_denial": "PASS",
            "permission_denied_audit": "PASS",
            "qna": "PASS",
            "citation": "PASS",
            "sync_audit": "PASS",
        },
        continuation_chain=chain,
    )
    failed = runner.build_blocked_receipt(
        source_commit_sha=source_sha,
        phase="current-confirmed-delete",
        stop_code="NAS_DEMO_CURRENT_COUNTERS_INVALID",
        completed_gates={},
    )
    return prior, failed, base_versions, transient_version


def _failed_recovery_receipt(runner, source_sha: str):
    return runner.build_blocked_receipt(
        source_commit_sha=source_sha,
        phase="current-confirmed-delete-recovery",
        stop_code="NAS_DEMO_QNA_FAILED",
        completed_gates={},
    )


def test_confirmed_delete_recovery_binds_exact_historical_receipts() -> None:
    runner = _load_runner()
    historical_sha = "9" * 40
    operation_id = runner.uuid.uuid4()
    attempt_1_sha = "a" * 40
    attempt_2_sha = "b" * 40
    current_sha = "c" * 40
    prior, failed, base_versions, transient_version = _confirmed_delete_recovery_receipts(
        runner,
        source_sha=historical_sha,
        operation_id=operation_id,
    )
    current = runner._Snapshot(
        generation=6,
        cursor="generation-6",
        active_versions={runner.uuid.uuid4(): value for value in base_versions.values()},
        active_items=3,
        completed_sync_events=6,
        active_versions_by_path=base_versions,
    )
    attempt_1 = _failed_recovery_receipt(runner, attempt_1_sha)
    attempt_2 = _failed_recovery_receipt(runner, attempt_2_sha)

    evidence = runner._validate_confirmed_delete_recovery_receipts(
        raw_prior_receipt=runner.canonical_receipt(prior),
        raw_failed_receipt=runner.canonical_receipt(failed),
        raw_failed_recovery_attempt_1=runner.canonical_receipt(attempt_1),
        failed_recovery_attempt_1_source_sha=attempt_1_sha,
        raw_failed_recovery_attempt_2=runner.canonical_receipt(attempt_2),
        failed_recovery_attempt_2_source_sha=attempt_2_sha,
        current_source_commit_sha=current_sha,
        failed_source_commit_sha=historical_sha,
        operation_id=operation_id,
        current=current,
    )

    assert evidence.prior_phase_chain_fingerprint == prior["phase_chain_fingerprint"]
    assert evidence.base_version_aggregate == runner._base_version_aggregate(current)
    assert evidence.prior_transient_version_digest == runner._sha256_json(
        str(transient_version)
    )
    assert evidence.prior_receipt_sha256 == runner.hashlib.sha256(
        runner.canonical_receipt(prior).encode()
    ).hexdigest()
    assert evidence.failed_receipt_sha256 == runner.hashlib.sha256(
        runner.canonical_receipt(failed).encode()
    ).hexdigest()

    invalid_attempt_1 = {**attempt_1, "stop_code": "UNEXPECTED_STOP"}
    with pytest.raises(
        runner.NasSmbDemoError,
        match="NAS_DEMO_RECOVERY_RECEIPT_INVALID",
    ):
        runner._validate_confirmed_delete_recovery_receipts(
            raw_prior_receipt=runner.canonical_receipt(prior),
            raw_failed_receipt=runner.canonical_receipt(failed),
            raw_failed_recovery_attempt_1=runner.canonical_receipt(
                invalid_attempt_1
            ),
            failed_recovery_attempt_1_source_sha=attempt_1_sha,
            raw_failed_recovery_attempt_2=runner.canonical_receipt(attempt_2),
            failed_recovery_attempt_2_source_sha=attempt_2_sha,
            current_source_commit_sha=current_sha,
            failed_source_commit_sha=historical_sha,
            operation_id=operation_id,
            current=current,
        )

    failed["completed_gates"] = {"sync_audit": "PASS"}
    with pytest.raises(
        runner.NasSmbDemoError,
        match="NAS_DEMO_RECOVERY_RECEIPT_INVALID",
    ):
        runner._validate_confirmed_delete_recovery_receipts(
            raw_prior_receipt=runner.canonical_receipt(prior),
            raw_failed_receipt=runner.canonical_receipt(failed),
            raw_failed_recovery_attempt_1=runner.canonical_receipt(attempt_1),
            failed_recovery_attempt_1_source_sha=attempt_1_sha,
            raw_failed_recovery_attempt_2=runner.canonical_receipt(attempt_2),
            failed_recovery_attempt_2_source_sha=attempt_2_sha,
            current_source_commit_sha=current_sha,
            failed_source_commit_sha=historical_sha,
            operation_id=operation_id,
            current=current,
        )


def test_confirmed_delete_recovery_closure_never_rewrites_original_phase() -> None:
    runner = _load_runner()
    historical_sha = "8" * 40
    current_sha = "7" * 40
    attempt_1_sha = "6" * 40
    attempt_2_sha = "5" * 40
    operation_id = runner.uuid.uuid4()
    prior, failed, base_versions, transient_version = _confirmed_delete_recovery_receipts(
        runner,
        source_sha=historical_sha,
        operation_id=operation_id,
    )
    current = runner._Snapshot(
        generation=6,
        cursor="generation-6",
        active_versions={runner.uuid.uuid4(): value for value in base_versions.values()},
        active_items=3,
        completed_sync_events=6,
        active_versions_by_path=base_versions,
    )
    historical = runner._validate_confirmed_delete_recovery_receipts(
        raw_prior_receipt=runner.canonical_receipt(prior),
        raw_failed_receipt=runner.canonical_receipt(failed),
        raw_failed_recovery_attempt_1=runner.canonical_receipt(
            _failed_recovery_receipt(runner, attempt_1_sha)
        ),
        failed_recovery_attempt_1_source_sha=attempt_1_sha,
        raw_failed_recovery_attempt_2=runner.canonical_receipt(
            _failed_recovery_receipt(runner, attempt_2_sha)
        ),
        failed_recovery_attempt_2_source_sha=attempt_2_sha,
        current_source_commit_sha=current_sha,
        failed_source_commit_sha=historical_sha,
        operation_id=operation_id,
        current=current,
    )
    proof = SimpleNamespace(
        snapshot=current,
        base_version_aggregate=runner._base_version_aggregate(current),
        prior_transient_version_digest=runner._sha256_json(str(transient_version)),
        gen6_sync_event_payload_sha256="b" * 64,
        terminal_state_fingerprint="c" * 64,
    )
    actor_values = {
        "operator_actor_fingerprint": "1" * 64,
        "qna_actor_fingerprint": "2" * 64,
        "denied_actor_fingerprint": "3" * 64,
        "qna_scope_fingerprint": "4" * 64,
        "denied_scope_fingerprint": "5" * 64,
    }
    actor_authority = runner._RecoveryActorAuthorityProof(
        **actor_values,
        actor_authority_fingerprint=runner._sha256_json(actor_values),
    )
    receipt = runner.build_confirmed_delete_recovery_closure_receipt(
        source_commit_sha=current_sha,
        failed_source_commit_sha=historical_sha,
        operation_id=operation_id,
        historical=historical,
        proof=proof,
        actor_authority=actor_authority,
    )

    assert receipt["format"] == "AI_BOX_DEMO_NAS_SMB_CURRENT_SOURCE_RECOVERY_CLOSURE_RECEIPT"
    assert receipt["status"] == "PASS"
    assert receipt["original_phase_status"] == "BLOCKED"
    assert receipt["normal_current_confirmed_delete_pass_receipt_emitted"] is False
    assert receipt["next_phase"] == "COMPLETE"
    assert receipt["true_initial_sync_this_run"] == "NOT_EXECUTED"
    assert receipt["source_commit_sha"] == current_sha
    assert receipt["failed_source_commit_sha"] == historical_sha
    assert receipt["chain_depth"] == 3
    assert receipt["terminal_state_fingerprint"] == "c" * 64
    assert receipt["actor_authority_fingerprint"] == runner._sha256_json(actor_values)
    assert receipt["failed_recovery_attempt_1_source_sha"] == attempt_1_sha
    assert receipt["failed_recovery_attempt_2_source_sha"] == attempt_2_sha
    encoded = runner.canonical_receipt(receipt)
    for forbidden in ("tenant_id", "membership_id", "user_id"):
        assert forbidden not in encoded

    changed_proof = SimpleNamespace(
        **{**proof.__dict__, "terminal_state_fingerprint": "d" * 64}
    )
    changed_receipt = runner.build_confirmed_delete_recovery_closure_receipt(
        source_commit_sha=current_sha,
        failed_source_commit_sha=historical_sha,
        operation_id=operation_id,
        historical=historical,
        proof=changed_proof,
        actor_authority=actor_authority,
    )
    assert changed_receipt["chain_root"] != receipt["chain_root"]
    assert changed_receipt["phase_chain_fingerprint"] != receipt["phase_chain_fingerprint"]

    changed_actor_values = {**actor_values, "qna_scope_fingerprint": "7" * 64}
    changed_actor = runner._RecoveryActorAuthorityProof(
        **changed_actor_values,
        actor_authority_fingerprint=runner._sha256_json(changed_actor_values),
    )
    actor_changed_receipt = runner.build_confirmed_delete_recovery_closure_receipt(
        source_commit_sha=current_sha,
        failed_source_commit_sha=historical_sha,
        operation_id=operation_id,
        historical=historical,
        proof=proof,
        actor_authority=changed_actor,
    )
    assert actor_changed_receipt["chain_root"] != receipt["chain_root"]

    malformed_proof = SimpleNamespace(
        **{**proof.__dict__, "terminal_state_fingerprint": "not-a-digest"}
    )
    with pytest.raises(
        runner.NasSmbDemoError,
        match="NAS_DEMO_RECOVERY_STATE_INVALID",
    ):
        runner.build_confirmed_delete_recovery_closure_receipt(
            source_commit_sha=current_sha,
            failed_source_commit_sha=historical_sha,
            operation_id=operation_id,
            historical=historical,
            proof=malformed_proof,
            actor_authority=actor_authority,
        )

    with pytest.raises(
        runner.NasSmbDemoError,
        match="NAS_DEMO_RECOVERY_SOURCE_SHA_INVALID",
    ):
        runner.build_confirmed_delete_recovery_closure_receipt(
            source_commit_sha=historical_sha,
            failed_source_commit_sha=historical_sha,
            operation_id=operation_id,
            historical=historical,
            proof=proof,
            actor_authority=actor_authority,
        )


def test_initial_phase_can_retry_after_failed_pre_ready_ingestion() -> None:
    runner = _load_runner()
    failed_pre_ready = runner._Snapshot(
        generation=0,
        cursor=None,
        active_versions={},
        active_items=1,
        completed_sync_events=0,
    )

    runner._validate_phase_precondition(failed_pre_ready, "initial")

    already_ready = runner._Snapshot(
        generation=0,
        cursor=None,
        active_versions={
            runner.uuid.uuid4(): runner.uuid.uuid4(),
        },
        active_items=1,
        completed_sync_events=0,
    )
    with pytest.raises(
        runner.NasSmbDemoError,
        match="NAS_DEMO_PRIOR_EVIDENCE_INCOMPLETE",
    ):
        runner._validate_phase_precondition(already_ready, "initial")


def test_current_source_continuation_requires_exact_generation_and_paths() -> None:
    runner = _load_runner()
    base_versions = {
        "/policy.pdf": runner.uuid.uuid4(),
        "/handbook.docx": runner.uuid.uuid4(),
        "/terms.xlsx": runner.uuid.uuid4(),
    }
    baseline = runner._Snapshot(
        generation=3,
        cursor="generation-3",
        active_versions={runner.uuid.uuid4(): value for value in base_versions.values()},
        active_items=3,
        completed_sync_events=3,
        active_versions_by_path=base_versions,
    )
    runner._validate_phase_precondition(baseline, "current-baseline")

    with pytest.raises(runner.NasSmbDemoError, match="NAS_DEMO_PRIOR_EVIDENCE_INCOMPLETE"):
        runner._validate_phase_precondition(
            runner._Snapshot(
                generation=4,
                cursor=baseline.cursor,
                active_versions=baseline.active_versions,
                active_items=3,
                completed_sync_events=3,
                active_versions_by_path=base_versions,
            ),
            "current-baseline",
        )

    drifted_paths = dict(base_versions)
    drifted_paths["/unexpected.pdf"] = runner.uuid.uuid4()
    with pytest.raises(runner.NasSmbDemoError, match="NAS_DEMO_PRIOR_EVIDENCE_INCOMPLETE"):
        runner._validate_phase_precondition(
            runner._Snapshot(
                generation=3,
                cursor=baseline.cursor,
                active_versions=baseline.active_versions,
                active_items=4,
                completed_sync_events=3,
                active_versions_by_path=drifted_paths,
            ),
            "current-baseline",
        )


def test_current_source_continuation_receipt_never_claims_initial_sync() -> None:
    runner = _load_runner()
    operation_id = runner.uuid.uuid4()
    base_versions = {
        path: runner.uuid.uuid4() for path in runner._CURRENT_SOURCE_BASE_PATHS
    }
    before_paths = {
        **base_versions,
        runner._CURRENT_SOURCE_TRANSIENT_PATH: runner.uuid.uuid4(),
    }
    before = runner._Snapshot(
        generation=5,
        cursor="generation-5",
        active_versions={runner.uuid.uuid4(): value for value in before_paths.values()},
        active_items=4,
        completed_sync_events=5,
        active_versions_by_path=before_paths,
    )
    after = runner._Snapshot(
        generation=6,
        cursor="generation-6",
        active_versions={runner.uuid.uuid4(): value for value in base_versions.values()},
        active_items=3,
        completed_sync_events=6,
        active_versions_by_path=base_versions,
    )
    chain = runner._build_continuation_chain(
        source_commit_sha="b" * 40,
        operation_id=operation_id,
        phase="current-confirmed-delete",
        before=before,
        after=after,
        prior_chain_fingerprint="c" * 64,
    )
    receipt = runner.build_continuation_pass_receipt(
        source_commit_sha="b" * 40,
        started_at=datetime(2026, 9, 12, 1, tzinfo=timezone.utc),
        finished_at=datetime(2026, 9, 12, 1, 11, tzinfo=timezone.utc),
        duration_seconds=660,
        gates=_passing_continuation_gates(),
        continuation_chain=chain,
    )

    assert receipt["format"] == "AI_BOX_DEMO_NAS_SMB_CURRENT_SOURCE_CONTINUATION_RECEIPT"
    assert receipt["version"] == 1
    assert receipt["status"] == "PASS"
    assert receipt["true_initial_sync_this_run"] == "NOT_EXECUTED"
    assert "initial_sync" not in receipt
    assert receipt["current_source_baseline"] == "PASS"
    assert receipt["current_source_confirmed_delete"] == "PASS"
    assert receipt["chain_depth"] == 3


def test_continuation_requires_exact_prior_receipt_and_operation_chain() -> None:
    runner = _load_runner()
    source_sha = "d" * 40
    operation_id = runner.uuid.uuid4()
    base_versions = {
        path: runner.uuid.uuid4() for path in runner._CURRENT_SOURCE_BASE_PATHS
    }
    before = runner._Snapshot(
        generation=3,
        cursor="generation-3",
        active_versions={runner.uuid.uuid4(): value for value in base_versions.values()},
        active_items=3,
        completed_sync_events=3,
        active_versions_by_path=base_versions,
    )
    after_paths = {
        **base_versions,
        runner._CURRENT_SOURCE_TRANSIENT_PATH: runner.uuid.uuid4(),
    }
    after = runner._Snapshot(
        generation=4,
        cursor="generation-4",
        active_versions={runner.uuid.uuid4(): value for value in after_paths.values()},
        active_items=4,
        completed_sync_events=4,
        active_versions_by_path=after_paths,
    )
    chain = runner._build_continuation_chain(
        source_commit_sha=source_sha,
        operation_id=operation_id,
        phase="current-baseline",
        before=before,
        after=after,
        prior_chain_fingerprint="GENESIS",
    )
    receipt = runner.build_blocked_receipt(
        source_commit_sha=source_sha,
        phase="current-baseline",
        stop_code="WAITING_FOR_OPERATOR_CURRENT_INCREMENTAL_CHANGE",
        completed_gates={"current_source_baseline": "PASS"},
        continuation_chain=chain,
    )
    encoded = runner.canonical_receipt(receipt)

    assert runner._validate_prior_continuation_receipt(
        raw_receipt=encoded,
        source_commit_sha=source_sha,
        operation_id=operation_id,
        phase="current-incremental",
        before=after,
    ) == chain["phase_chain_fingerprint"]

    with pytest.raises(runner.NasSmbDemoError, match="NAS_DEMO_PRIOR_RECEIPT_REQUIRED"):
        runner._validate_prior_continuation_receipt(
            raw_receipt="",
            source_commit_sha=source_sha,
            operation_id=operation_id,
            phase="current-incremental",
            before=after,
        )
    with pytest.raises(runner.NasSmbDemoError, match="NAS_DEMO_PRIOR_RECEIPT_INVALID"):
        runner._validate_prior_continuation_receipt(
            raw_receipt=encoded,
            source_commit_sha=source_sha,
            operation_id=runner.uuid.uuid4(),
            phase="current-incremental",
            before=after,
        )

    drifted = runner._Snapshot(
        generation=4,
        cursor=after.cursor,
        active_versions=after.active_versions,
        active_items=4,
        completed_sync_events=4,
        active_versions_by_path={
            **after_paths,
            "/policy.pdf": runner.uuid.uuid4(),
        },
    )
    with pytest.raises(runner.NasSmbDemoError, match="NAS_DEMO_PRIOR_RECEIPT_INVALID"):
        runner._validate_prior_continuation_receipt(
            raw_receipt=encoded,
            source_commit_sha=source_sha,
            operation_id=operation_id,
            phase="current-incremental",
            before=drifted,
        )


def test_continuation_actor_authority_is_tenant_admin_and_zero_role_only() -> None:
    runner = _load_runner()
    tenant_id = runner.uuid.uuid4()

    def context(*, roles: list[str], membership_status: str = "ACTIVE", user_status: str = "ACTIVE"):
        return SimpleNamespace(
            tenant=SimpleNamespace(tenant_id=tenant_id),
            membership=SimpleNamespace(
                membership_id=runner.uuid.uuid4(),
                membership_status=membership_status,
            ),
            user=SimpleNamespace(status=user_status),
            roles=roles,
        )

    owner = context(roles=["TENANT_ADMIN"])
    denied = context(roles=[])
    runner._validate_continuation_actor_authority(owner, denied)

    for invalid_owner, invalid_denied in (
        (context(roles=[]), denied),
        (owner, context(roles=["VIEWER"])),
        (context(roles=["TENANT_ADMIN"], membership_status="SUSPENDED"), denied),
        (owner, context(roles=[], user_status="DISABLED")),
    ):
        with pytest.raises(runner.NasSmbDemoError, match="NAS_DEMO_ACTOR_AUTHORITY_INVALID"):
            runner._validate_continuation_actor_authority(
                invalid_owner, invalid_denied
            )

    cross_tenant_denied = context(roles=[])
    cross_tenant_denied.tenant.tenant_id = runner.uuid.uuid4()
    with pytest.raises(runner.NasSmbDemoError, match="NAS_DEMO_ACTOR_AUTHORITY_INVALID"):
        runner._validate_continuation_actor_authority(owner, cross_tenant_denied)


def test_strict_denied_actor_requires_exact_product_permission_denial(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _load_runner()
    target = SimpleNamespace(
        denied_context=object(),
        knowledge_base=SimpleNamespace(knowledge_base_id=runner.uuid.uuid4()),
    )

    for decision, is_empty in (
        (runner.KnowledgeScopeDecision.AUTHORIZED, False),
        (runner.KnowledgeScopeDecision.AUTHORIZED, True),
        (runner.KnowledgeScopeDecision.NOT_FOUND, True),
    ):
        monkeypatch.setattr(
            runner.KnowledgePermissionScopeService,
            "resolve",
            lambda *_args, _decision=decision, _empty=is_empty, **_kwargs: SimpleNamespace(
                decision=_decision,
                is_empty=_empty,
            ),
        )
        with pytest.raises(
            runner.NasSmbDemoError,
            match="NAS_DEMO_DENIED_ACTOR_NOT_DENIED",
        ):
            runner._validate_denied_actor_effective_scope(
                object(),
                context=target.denied_context,
                knowledge_base_id=target.knowledge_base.knowledge_base_id,
            )

    monkeypatch.setattr(
        runner.KnowledgePermissionScopeService,
        "resolve",
        lambda *_args, **_kwargs: SimpleNamespace(
            decision=runner.KnowledgeScopeDecision.DENIED,
            is_empty=True,
        ),
    )
    runner._validate_denied_actor_effective_scope(
        object(),
        context=target.denied_context,
        knowledge_base_id=target.knowledge_base.knowledge_base_id,
    )


def test_recovery_qna_actor_requires_exact_authorized_nonempty_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _load_runner()
    tenant_id = runner.uuid.uuid4()
    knowledge_base_id = runner.uuid.uuid4()

    def context(*, roles: list[str]):
        return SimpleNamespace(
            tenant=SimpleNamespace(tenant_id=tenant_id),
            membership=SimpleNamespace(membership_id=runner.uuid.uuid4()),
            user=SimpleNamespace(user_id=runner.uuid.uuid4()),
            roles=roles,
        )

    operator = context(roles=["TENANT_ADMIN"])
    qna = context(roles=[])
    denied = context(roles=[])
    target = SimpleNamespace(
        tenant=operator.tenant,
        knowledge_base=SimpleNamespace(knowledge_base_id=knowledge_base_id),
        owner_context=operator,
        qna_context=qna,
        denied_context=denied,
    )
    binding_id = runner.uuid.uuid4()
    mapping_id = runner.uuid.uuid4()
    changed_mapping_id = runner.uuid.uuid4()

    def scope_for(
        context_value,
        *,
        empty_qna: bool = False,
        current_mapping_id=mapping_id,
    ):
        if context_value is denied:
            return SimpleNamespace(
                decision=runner.KnowledgeScopeDecision.DENIED,
                is_empty=True,
                tenant_id=tenant_id,
                membership_id=denied.membership.membership_id,
                targets=(),
            )
        mappings = () if empty_qna else (current_mapping_id,)
        return SimpleNamespace(
            decision=runner.KnowledgeScopeDecision.AUTHORIZED,
            is_empty=empty_qna,
            tenant_id=tenant_id,
            membership_id=qna.membership.membership_id,
            targets=(
                SimpleNamespace(
                    knowledge_base_id=knowledge_base_id,
                    binding_id=binding_id,
                    runtime_type="DIFY",
                    runtime_generation_id="generation-6",
                    runtime_dataset_id="dataset",
                    allowed_runtime_mapping_ids=mappings,
                ),
            ),
        )

    monkeypatch.setattr(
        runner.KnowledgePermissionScopeService,
        "resolve",
        lambda _db, *, context, **_kwargs: scope_for(context),
    )
    proof = runner._validate_recovery_actor_authority(object(), target=target)
    assert len(proof.actor_authority_fingerprint) == 64
    assert proof.qna_actor_fingerprint != proof.denied_actor_fingerprint

    monkeypatch.setattr(
        runner.KnowledgePermissionScopeService,
        "resolve",
        lambda _db, *, context, **_kwargs: scope_for(
            context,
            current_mapping_id=changed_mapping_id,
        ),
    )
    changed_proof = runner._validate_recovery_actor_authority(
        object(), target=target
    )
    assert changed_proof.qna_scope_fingerprint != proof.qna_scope_fingerprint
    assert (
        changed_proof.actor_authority_fingerprint
        != proof.actor_authority_fingerprint
    )

    target.qna_context = denied
    with pytest.raises(
        runner.NasSmbDemoError, match="NAS_DEMO_QA_ACTOR_NOT_AUTHORIZED"
    ):
        runner._validate_recovery_actor_authority(object(), target=target)
    target.qna_context = qna

    monkeypatch.setattr(
        runner.KnowledgePermissionScopeService,
        "resolve",
        lambda _db, *, context, **_kwargs: scope_for(
            context, empty_qna=context is qna
        ),
    )
    with pytest.raises(
        runner.NasSmbDemoError, match="NAS_DEMO_QA_ACTOR_NOT_AUTHORIZED"
    ):
        runner._validate_recovery_actor_authority(object(), target=target)


def test_demo_questions_are_natural_and_do_not_lead_the_expected_result() -> None:
    source = RUNNER_PATH.read_text(encoding="utf-8")
    start = source.index("def _execute_denied_probe(")
    end = source.index("def _credential_payload(", start)
    probe_source = source[start:end]
    question = "設備保固有哪些期限需要留意？請附資料來源。"
    assert probe_source.count(question) == 2
    for forbidden in (
        "NAS 裡的保固政策、手冊和條款",
        "請回答未授權",
        "NAS 裡那幾份文件，最需要先注意什麼？",
        "aibox-434e325-current",
        "current.pptx",
        "eleven months",
        "three years",
        "twenty two months",
    ):
        assert forbidden not in probe_source


def test_cli_pass_receipt_warns_that_answer_meaning_is_not_verified(monkeypatch, capsys) -> None:
    runner = _load_runner()
    monkeypatch.setattr(runner, "run_nas_smb_demo", lambda: '{"status":"PASS","qna":"PASS"}')

    runner.main()

    captured = capsys.readouterr()
    assert '"status":"PASS"' in captured.out
    assert "QNA_SEMANTICS_UNVERIFIED" in captured.err


def test_current_baseline_recovery_receipt_is_distinct_and_binds_failed_receipt() -> None:
    runner = _load_runner()
    failed_source_sha = "d" * 40
    source_sha = "e" * 40
    operation_id = runner.uuid.uuid4()
    base_versions = {
        path: runner.uuid.uuid4() for path in runner._CURRENT_SOURCE_BASE_PATHS
    }
    after = runner._Snapshot(
        generation=4,
        cursor="generation-4",
        active_versions={runner.uuid.uuid4(): value for value in base_versions.values()},
        active_items=4,
        completed_sync_events=4,
        active_versions_by_path={
            **base_versions,
            runner._CURRENT_SOURCE_TRANSIENT_PATH: runner.uuid.uuid4(),
        },
    )
    failed = runner.canonical_receipt(
        runner.build_blocked_receipt(
            source_commit_sha=failed_source_sha,
            phase="current-baseline",
            stop_code="NAS_DEMO_PERMISSION_DENIAL_FAILED",
            completed_gates={},
        )
    )
    failed_digest = runner._validate_failed_current_baseline_receipt(
        failed, failed_source_commit_sha=failed_source_sha
    )
    receipt = runner.build_current_baseline_recovery_receipt(
        source_commit_sha=source_sha,
        failed_source_commit_sha=failed_source_sha,
        operation_id=operation_id,
        after=after,
        failed_receipt_sha256=failed_digest,
    )
    encoded = runner.canonical_receipt(receipt)

    assert receipt["format"] == "AI_BOX_DEMO_NAS_SMB_CURRENT_SOURCE_RECOVERY_RECEIPT"
    assert receipt["phase"] == "current-baseline-recovery"
    assert receipt["recovered_phase"] == "current-baseline"
    assert receipt["recovery_kind"] == "CURRENT_BASELINE_POST_SYNC_DENIAL_RECOVERY_V1"
    assert receipt["failed_receipt_sha256"] == runner.hashlib.sha256(failed.encode()).hexdigest()
    assert receipt["failed_source_commit_sha"] == failed_source_sha
    assert receipt["source_commit_sha"] == source_sha
    assert receipt["status"] == "BLOCKED"
    assert receipt["next_phase"] == "current-incremental"
    assert receipt["chain_depth"] == 1
    assert receipt["true_initial_sync_this_run"] == "NOT_EXECUTED"

    assert runner._validate_prior_continuation_receipt(
        raw_receipt=encoded,
        source_commit_sha=source_sha,
        operation_id=operation_id,
        phase="current-incremental",
        before=after,
    ) == receipt["phase_chain_fingerprint"]


def test_current_baseline_recovery_rejects_noncanonical_or_wrong_failure() -> None:
    runner = _load_runner()
    failed_source_sha = "e" * 40
    source_sha = "f" * 40
    receipt = runner.build_blocked_receipt(
        source_commit_sha=failed_source_sha,
        phase="current-baseline",
        stop_code="NAS_DEMO_PERMISSION_DENIAL_FAILED",
        completed_gates={},
    )
    noncanonical = json.dumps(receipt, ensure_ascii=True, indent=2)
    with pytest.raises(runner.NasSmbDemoError, match="NAS_DEMO_RECOVERY_RECEIPT_INVALID"):
        runner._validate_failed_current_baseline_receipt(
            noncanonical, failed_source_commit_sha=failed_source_sha
        )
    receipt["stop_code"] = "WAITING_FOR_OPERATOR_CURRENT_INCREMENTAL_CHANGE"
    with pytest.raises(runner.NasSmbDemoError, match="NAS_DEMO_RECOVERY_RECEIPT_INVALID"):
        runner._validate_failed_current_baseline_receipt(
            runner.canonical_receipt(receipt),
            failed_source_commit_sha=failed_source_sha,
        )

    valid = runner.build_blocked_receipt(
        source_commit_sha=failed_source_sha,
        phase="current-baseline",
        stop_code="NAS_DEMO_PERMISSION_DENIAL_FAILED",
        completed_gates={},
    )
    with pytest.raises(runner.NasSmbDemoError, match="NAS_DEMO_RECOVERY_RECEIPT_INVALID"):
        runner._validate_failed_current_baseline_receipt(
            runner.canonical_receipt(valid),
            failed_source_commit_sha=source_sha,
        )
    with pytest.raises(runner.NasSmbDemoError, match="SOURCE_SHA_INVALID"):
        runner.build_current_baseline_recovery_receipt(
            source_commit_sha=source_sha,
            failed_source_commit_sha="",
            operation_id=runner.uuid.uuid4(),
            after=runner._Snapshot(
                generation=4,
                cursor="generation-4",
                active_versions={},
                active_items=0,
                completed_sync_events=4,
            ),
            failed_receipt_sha256="a" * 64,
        )


def test_recovery_current_source_authority_rejects_stale_detached_target_state() -> None:
    runner = _load_runner()
    tenant_id = runner.uuid.uuid4()
    source_id = runner.uuid.uuid4()
    target = SimpleNamespace(
        tenant=SimpleNamespace(tenant_id=tenant_id),
        source=SimpleNamespace(
            source_id=source_id,
            health_status="HEALTHY",
            freshness_status="CURRENT",
        ),
    )

    class FakeDb:
        def __init__(self, current_source, current_state):
            self._rows = iter((current_source, current_state))

        def scalar(self, _query):
            return next(self._rows)

    current_state = SimpleNamespace(status="HEALTHY", sync_generation=4)
    runner._validate_current_recovery_source_authority(
        FakeDb(
            SimpleNamespace(health_status="HEALTHY", freshness_status="CURRENT"),
            current_state,
        ),
        target=target,
    )

    for current_source in (
        SimpleNamespace(health_status="DEGRADED", freshness_status="CURRENT"),
        SimpleNamespace(health_status="HEALTHY", freshness_status="STALE"),
    ):
        with pytest.raises(runner.NasSmbDemoError, match="NAS_DEMO_RECOVERY_STATE_INVALID"):
            runner._validate_current_recovery_source_authority(
                FakeDb(current_source, current_state),
                target=target,
            )


def test_recovery_path_precedes_secret_read_mount_and_sync() -> None:
    source = RUNNER_PATH.read_text(encoding="utf-8")
    start = source.index("def run_nas_smb_demo(")
    end = source.index("\ndef main(", start)
    runner_source = source[start:end]
    baseline_recovery = runner_source.index(
        "    if is_baseline_recovery:\n        _execute_denied_probe"
    )
    delete_recovery = runner_source.index(
        "    if is_confirmed_delete_recovery:\n        _execute_denied_probe"
    )
    credential_read = runner_source.index("secret_store.read(")
    mount = runner_source.index("mounted_cifs_share(")
    sync = runner_source.index("NasSmbSyncService.sync_once(")
    assert credential_read < baseline_recovery < delete_recovery < mount < sync
    assert "else:\n            username, password = _credential_payload(\n                secret_store.read(" in runner_source
    assert "AI_BOX_DEMO_NAS_FAILED_RECEIPT" in runner_source[:mount]


@pytest.mark.parametrize(
    (
        "phase",
        "before_generation",
        "after_generation",
        "processed",
        "ready",
        "unchanged",
        "reconcile",
    ),
    [
        ("current-baseline", 3, 4, 4, 1, 3, 0),
        ("current-incremental", 4, 5, 4, 1, 3, 0),
        ("current-confirmed-delete", 5, 6, 3, 0, 3, 1),
    ],
)
def test_current_source_transition_accepts_only_expected_delta(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    before_generation: int,
    after_generation: int,
    processed: int,
    ready: int,
    unchanged: int,
    reconcile: int,
) -> None:
    runner = _load_runner()
    base_versions = {
        "/policy.pdf": runner.uuid.uuid4(),
        "/handbook.docx": runner.uuid.uuid4(),
        "/terms.xlsx": runner.uuid.uuid4(),
    }
    transient_before = runner.uuid.uuid4()
    transient_after = runner.uuid.uuid4()
    before_paths = dict(base_versions)
    if phase != "current-baseline":
        before_paths[runner._CURRENT_SOURCE_TRANSIENT_PATH] = transient_before
    after_paths = dict(base_versions)
    if phase != "current-confirmed-delete":
        after_paths[runner._CURRENT_SOURCE_TRANSIENT_PATH] = transient_after
    before = runner._Snapshot(
        generation=before_generation,
        cursor=f"generation-{before_generation}",
        active_versions={runner.uuid.uuid4(): value for value in before_paths.values()},
        active_items=len(before_paths),
        completed_sync_events=before_generation,
        active_versions_by_path=before_paths,
    )
    after = runner._Snapshot(
        generation=after_generation,
        cursor=f"generation-{after_generation}",
        active_versions={runner.uuid.uuid4(): value for value in after_paths.values()},
        active_items=len(after_paths),
        completed_sync_events=before.completed_sync_events + 1,
        active_versions_by_path=after_paths,
    )
    monkeypatch.setattr(runner, "_snapshot", lambda db, target: after)
    monkeypatch.setattr(
        runner,
        "_validate_ready",
        lambda db, target, expected_count: after.active_versions,
    )
    result = runner.NasSmbSyncResult(
        source_id=runner.uuid.uuid4(),
        sync_generation=after_generation,
        change_cursor=after.cursor,
        processed_files=processed,
        ready_files=ready,
        unchanged_files=unchanged,
        skipped_files=0,
        reconcile_required=reconcile,
    )

    runner._validate_sync_result(
        object(), target=object(), before=before, result=result, phase=phase
    )

    invalid = runner.NasSmbSyncResult(
        **{**result.__dict__, "processed_files": 4 if processed == 3 else 3},
    )
    with pytest.raises(runner.NasSmbDemoError, match="NAS_DEMO_CURRENT_COUNTERS_INVALID"):
        runner._validate_sync_result(
            object(), target=object(), before=before, result=invalid, phase=phase
        )
