from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import uuid

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "replay-restored-upload-runtime.py"


def _operator():
    assert SCRIPT.is_file(), "restored Upload replay operator is missing"
    spec = importlib.util.spec_from_file_location("restored_upload_replay", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pair():
    old_id, new_id = uuid.uuid4(), uuid.uuid4()
    old_ref, new_ref = uuid.uuid4(), uuid.uuid4()
    args = SimpleNamespace(
        expected_active_binding_id=old_id,
        expected_active_generation_id="old-generation",
        expected_active_dataset_id="old-dataset",
        expected_active_credential_ref=old_ref,
        replacement_binding_id=new_id,
        replacement_generation_id="new-generation",
        replacement_dataset_id="new-dataset",
        replacement_credential_ref=new_ref,
    )
    old = SimpleNamespace(
        binding_id=old_id, runtime_generation_id="old-generation",
        runtime_dataset_id="old-dataset", credential_ref=old_ref,
        status="RETIRED",
    )
    new = SimpleNamespace(
        binding_id=new_id, runtime_generation_id="new-generation",
        runtime_dataset_id="new-dataset", credential_ref=new_ref,
        status="ACTIVE",
    )
    return args, old, new


def test_replay_requires_exact_retired_old_and_active_replacement() -> None:
    operator = _operator()
    args, old, new = _pair()
    assert operator.require_binding_pair((old, new), args) == new


@pytest.mark.parametrize("drift", ["old_active", "new_dataset", "second_active"])
def test_replay_rejects_ambiguous_or_drifted_binding_pair(drift: str) -> None:
    operator = _operator()
    args, old, new = _pair()
    if drift == "old_active":
        old.status = "ACTIVE"
    elif drift == "new_dataset":
        new.runtime_dataset_id = "wrong"
    else:
        rows = (old, new, SimpleNamespace(status="ACTIVE"))
    if drift != "second_active":
        rows = (old, new)
    with pytest.raises(operator.ReplayStop, match="BINDING_PAIR_MISMATCH"):
        operator.require_binding_pair(rows, args)


def test_replay_cli_is_upload_only_and_requires_exact_pair() -> None:
    operator = _operator()
    parser = operator.parser()
    actions = {action.dest: action for action in parser._actions}
    for field in (
        "tenant_id", "deployment_id", "knowledge_base_id",
        "expected_active_binding_id", "expected_active_generation_id",
        "expected_active_dataset_id", "expected_active_credential_ref",
        "replacement_binding_id", "replacement_generation_id",
        "replacement_dataset_id", "replacement_credential_ref", "upload_only_count",
    ):
        assert actions[field].required
    assert "source_id" not in actions
    for unrelated in (
        "expected_source_profile", "target_profile", "verified_recovery_receipt",
        "recovery_receipt_sha256", "nas_source_id", "drive_operation_id",
    ):
        assert unrelated not in actions
    ids = [str(uuid.uuid4()) for _ in range(5)]
    parsed = parser.parse_args([
        "--tenant-id", ids[0], "--deployment-id", ids[1],
        "--knowledge-base-id", ids[2],
        "--expected-active-binding-id", ids[3],
        "--expected-active-generation-id", "old-generation",
        "--expected-active-dataset-id", "old-dataset",
        "--expected-active-credential-ref", ids[4],
        "--replacement-binding-id", str(uuid.uuid4()),
        "--replacement-generation-id", "new-generation",
        "--replacement-dataset-id", "new-dataset",
        "--replacement-credential-ref", str(uuid.uuid4()),
        "--upload-only-count", "1",
    ])
    assert parsed.upload_only_count == 1


def test_replay_reuses_authoritative_preflight_and_two_ingestion_passes(monkeypatch) -> None:
    operator = _operator()
    args, old, new = _pair()
    args.tenant_id, args.deployment_id, args.knowledge_base_id = (
        uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    )
    args.runtime = "DIFY"
    args.runtime_version = "1.17.0"
    args.runtime_base_url = "http://api:5001"
    args.deployment_mode = "CUSTOMER_OWNED_CLOUD_PRIVATE"
    args.environment = "DEVELOPMENT"
    args.upload_only_count = 1
    args.source_id = args.nas_source_id = args.nas_operation_id = args.drive_operation_id = None
    events = []

    class _Db:
        def __enter__(self): return self
        def __exit__(self, *_): pass

    class _Engine:
        def dispose(self): events.append("dispose")

    monkeypatch.setattr(operator, "get_runtime_ingestion_worker_settings",
                        lambda: SimpleNamespace(database_url="postgresql://unused"))
    monkeypatch.setattr(operator, "create_engine", lambda *_args, **_kwargs: _Engine())
    monkeypatch.setattr(operator, "sessionmaker", lambda **_kwargs: lambda: _Db())
    monkeypatch.setattr(operator.base, "_preflight_target", lambda *_args: events.append("target"))
    monkeypatch.setattr(operator.base, "_load_bindings", lambda *_args: (old, new))
    version_id = uuid.uuid4()
    monkeypatch.setattr(operator.migration, "_whole_kb_preflight",
                        lambda *_args: (SimpleNamespace(version_id=version_id, source_id=None),))
    monkeypatch.setattr(operator.migration, "_preservation_snapshot",
                        lambda *_args: ("old-citation", "product"))
    monkeypatch.setattr(operator.migration, "_replay_whole_kb",
                        lambda *_args: events.append("two-pass-replay"))

    receipt = operator.replay(args)

    assert receipt["status"] == "UPLOAD_REPLAY_COMPLETE_PENDING_ACL_PROBE"
    assert receipt["replay_count"] == 2
    assert events == ["target", "target", "two-pass-replay", "dispose"]
