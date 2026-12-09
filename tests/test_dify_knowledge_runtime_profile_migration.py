from __future__ import annotations

import importlib.util
import hashlib
import json
import io
import os
import pathlib
import sys
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session


def load():
    path = pathlib.Path(__file__).parents[1] / "scripts/migrate-dify-knowledge-runtime-profile.py"
    assert path.exists(), "healthy profile migration operator is missing"
    spec = importlib.util.spec_from_file_location("profile_migration", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_upload_only_cli_accepts_two_uploads_without_connector_ids():
    m = load()
    identifiers = [str(uuid.uuid4()) for _ in range(5)]
    args = m._parser().parse_args([
        "--tenant-id", identifiers[0],
        "--deployment-id", identifiers[1],
        "--knowledge-base-id", identifiers[2],
        "--expected-active-binding-id", identifiers[3],
        "--expected-active-generation-id", "old-generation",
        "--expected-active-dataset-id", "old-dataset",
        "--expected-active-credential-ref", identifiers[4],
        "--expected-source-profile", "economy",
        "--target-profile", "multilingual-v1",
        "--verified-recovery-receipt", "/tmp/receipt.json",
        "--recovery-receipt-sha256", "a" * 64,
        "--upload-only-count", "2",
    ])
    m._validate_scope_mode(args)
    assert args.upload_only_count == 2
    assert (args.source_id, args.nas_source_id, args.nas_operation_id,
            args.drive_operation_id) == (None, None, None, None)


def test_upload_only_cli_rejects_mixed_connector_id():
    m = load()
    identifiers = [str(uuid.uuid4()) for _ in range(6)]
    args = m._parser().parse_args([
        "--tenant-id", identifiers[0],
        "--deployment-id", identifiers[1],
        "--knowledge-base-id", identifiers[2],
        "--expected-active-binding-id", identifiers[3],
        "--expected-active-generation-id", "old-generation",
        "--expected-active-dataset-id", "old-dataset",
        "--expected-active-credential-ref", identifiers[4],
        "--expected-source-profile", "economy",
        "--target-profile", "multilingual-v1",
        "--verified-recovery-receipt", "/tmp/receipt.json",
        "--recovery-receipt-sha256", "a" * 64,
        "--upload-only-count", "2",
        "--source-id", identifiers[5],
    ])
    with pytest.raises(m.base.RebuildStop, match="UPLOAD_ONLY_SCOPE_INVALID"):
        m._validate_scope_mode(args)


def test_upload_only_counts_accept_exact_nonempty_inventory():
    m = load()
    args = SimpleNamespace(upload_only_count=2, source_id=None, nas_source_id=None)
    m._require_closed_counts([SimpleNamespace(source_id=None) for _ in range(2)], args)


def test_upload_only_mode_has_no_connector_replay():
    m = load()
    args = SimpleNamespace(upload_only_count=2, source_id=None, nas_source_id=None,
        nas_operation_id=None, drive_operation_id=None)
    m._validate_scope_mode(args)
    assert m._connector_counts(args) == ()


@pytest.mark.parametrize('count,source', [(0, None), (2, uuid.uuid4()), (None, None)])
def test_invalid_scope_mode_rejected(count, source):
    m = load()
    args = SimpleNamespace(upload_only_count=count, source_id=source, nas_source_id=None,
        nas_operation_id=None, drive_operation_id=None)
    with pytest.raises(m.base.RebuildStop):
        m._validate_scope_mode(args)


@pytest.mark.parametrize("sources,count", [([], 0), ([None], 2), ([None, uuid.uuid4()], 2)])
def test_upload_only_counts_reject_empty_drift_or_connector(sources, count):
    m = load()
    args = SimpleNamespace(upload_only_count=count, source_id=None, nas_source_id=None)
    with pytest.raises(m.base.RebuildStop):
        m._require_closed_counts([SimpleNamespace(source_id=value) for value in sources], args)


def harness(monkeypatch, source="economy", target="multilingual-v1"):
    m = load()
    args = SimpleNamespace(tenant_id=uuid.uuid4(), deployment_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(), source_id=uuid.uuid4(),
        nas_source_id=uuid.uuid4(), nas_operation_id=uuid.uuid4(), drive_operation_id=uuid.uuid4(),
        expected_active_binding_id=uuid.uuid4(), expected_active_generation_id="old-generation",
        expected_active_dataset_id="old-dataset", expected_active_credential_ref=uuid.uuid4(),
        expected_source_profile=source, target_profile=target,
        runtime="DIFY", runtime_version="1.17.0", runtime_base_url="http://api:5001",
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE", environment="DEVELOPMENT")
    old = SimpleNamespace(binding_id=args.expected_active_binding_id,
        runtime_generation_id=args.expected_active_generation_id,
        runtime_dataset_id=args.expected_active_dataset_id,
        credential_ref=args.expected_active_credential_ref, status="ACTIVE")
    rows = [old]
    events = []
    class DB:
        def __enter__(self): return self
        def __exit__(self, *exc): pass
        def commit(self): events.append("commit")
    class Service:
        @staticmethod
        def begin(db, **kw):
            assert kw["credential_ref"] == old.credential_ref
            events.append("begin")
            new = SimpleNamespace(binding_id=uuid.uuid4(), runtime_generation_id=uuid.uuid4().hex,
                runtime_dataset_id=None, credential_ref=kw["credential_ref"], status="PROVISIONING")
            rows.append(new)
            return new
        @staticmethod
        def activate(db, **kw):
            events.append("activate")
            old.status = "RETIRED"
            rows[-1].status = "ACTIVE"
            rows[-1].runtime_dataset_id = kw["runtime_dataset_id"]
        @staticmethod
        def fail(db, **kw):
            events.append("fail")
            rows[-1].status = "FAILED"
    class Adapter:
        def __init__(self, profile): self.profile = profile
        def validate_existing_dataset(self, **kw):
            assert self.profile == source
            assert kw["runtime_dataset_id"] == "old-dataset"
            events.append("source-probe")
            return kw["runtime_dataset_id"]
        def provision_dataset(self, **kw):
            events.append("provision")
            return SimpleNamespace(runtime_dataset_id="new-dataset")
        def validate_existing_provisioned_dataset(self, **kw):
            assert self.profile == target
            assert kw["runtime_dataset_id"] != "old-dataset"
            events.append("target-probe")
            return SimpleNamespace(runtime_dataset_id=kw["runtime_dataset_id"])
    class Store:
        def read(self, db, tenant, ref):
            assert ref == old.credential_ref
            events.append("read-secret")
            return "test-only-token"
    monkeypatch.setattr(m, "RuntimeBindingService", Service)
    monkeypatch.setattr(m.base, "_preflight_target", lambda *a, **kw: None)
    monkeypatch.setattr(m.base, "_load_bindings", lambda *a, **kw: tuple(rows))
    monkeypatch.setattr(m.base, "_require_secret_metadata", lambda *a, **kw: None)
    monkeypatch.setattr(m, "_require_source_scope", lambda *a, **kw: None)
    monkeypatch.setattr(m, "_whole_kb_preflight", lambda *a: "manifest")
    monkeypatch.setattr(m, "_preservation_snapshot", lambda *a, **kw: "preserved")
    monkeypatch.setattr(m, "_replay_whole_kb", lambda *a, **kw: events.append("replay"))
    monkeypatch.setattr(m.base, "_product_snapshot", lambda *a, **kw: ("unchanged",))
    monkeypatch.setattr(m, "_verify_recovery_receipt", lambda *a: {"receipt_sha256": "verified-external"})
    deps = dict(session_factory=DB, secret_store=Store(),
        adapter_factory=lambda args, token, profile: Adapter(profile),
        capability_preflight=lambda args: events.append("capability"))
    return m, args, rows, events, deps


@pytest.mark.parametrize("source,target", [("economy", "multilingual-v1"), ("multilingual-v1", "economy")])
def test_healthy_migration_reuses_secret_and_creates_fresh_generation(monkeypatch, source, target):
    m, args, rows, events, deps = harness(monkeypatch, source, target)
    result = m.migrate(args, **deps)
    assert result["status"] == "WHOLE_KB_REPLAY_COMPLETE_PENDING_WEB_ACCEPTANCE"
    assert rows[0].status == "RETIRED" and rows[1].status == "ACTIVE"
    assert rows[1].runtime_dataset_id != rows[0].runtime_dataset_id
    assert rows[1].runtime_generation_id != rows[0].runtime_generation_id
    assert events.count("activate") == 1 and events.count("source-probe") == 2
    assert events.index("capability") < events.index("activate")
    assert events.index("target-probe") < events.index("activate")
    assert events.index("activate") < events.index("replay")


def test_upload_only_receipt_does_not_fabricate_connector_ids(monkeypatch):
    m, args, rows, events, deps = harness(monkeypatch)
    args.upload_only_count = 2
    args.source_id = args.nas_source_id = None
    args.nas_operation_id = args.drive_operation_id = None
    result = m.migrate(args, **deps)
    assert result['source_id'] is None
    assert result['nas_operation_id'] is None
    assert result['drive_operation_id'] is None


@pytest.mark.parametrize("source,target", [("economy", "economy"), ("unknown", "economy")])
def test_closed_pairs_rejected_before_begin(monkeypatch, source, target):
    m, args, rows, events, deps = harness(monkeypatch, source, target)
    with pytest.raises(m.base.RebuildStop): m.migrate(args, **deps)
    assert "begin" not in events


def test_fingerprint_mismatch_stops_before_begin(monkeypatch):
    m, args, rows, events, deps = harness(monkeypatch)
    rows[0].runtime_generation_id = "drift"
    with pytest.raises(m.base.RebuildStop): m.migrate(args, **deps)
    assert "begin" not in events


@pytest.mark.parametrize("failure", ["provision", "source-drift", "product-drift", "same-dataset"])
def test_pre_activation_failure_preserves_active(monkeypatch, failure):
    m, args, rows, events, deps = harness(monkeypatch)
    factory = deps["adapter_factory"]
    def adapted(*params):
        adapter = factory(*params)
        if params[-1] == args.target_profile:
            original = adapter.provision_dataset
            def provision(**kw):
                if failure == "provision": raise m.base.RebuildStop("PROVISION_FAILED")
                if failure == "source-drift": rows[0].runtime_generation_id = "drift"
                if failure == "product-drift":
                    monkeypatch.setattr(m.base, "_product_snapshot", lambda *a, **kw: ("changed",))
                if failure == "same-dataset": return SimpleNamespace(runtime_dataset_id="old-dataset")
                return original(**kw)
            adapter.provision_dataset = provision
        return adapter
    deps["adapter_factory"] = adapted
    result = m.migrate(args, **deps)
    assert result["status"] == "FAILED"
    assert rows[0].status == "ACTIVE" and rows[1].status == "FAILED"
    assert "activate" not in events


def test_capability_failure_is_before_begin(monkeypatch):
    m, args, rows, events, deps = harness(monkeypatch)
    def reject(args): raise m.base.RebuildStop("PROVIDER_CAPABILITY_UNVERIFIED")
    deps["capability_preflight"] = reject
    with pytest.raises(m.base.RebuildStop): m.migrate(args, **deps)
    assert "begin" not in events and rows[0].status == "ACTIVE"


def test_source_profile_failure_is_before_begin(monkeypatch):
    m, args, rows, events, deps = harness(monkeypatch)
    factory = deps["adapter_factory"]
    def build(*params):
        adapter = factory(*params)
        def reject(**kw): raise m.base.RebuildStop("SOURCE_PROFILE_MISMATCH")
        adapter.validate_existing_dataset = reject
        return adapter
    deps["adapter_factory"] = build
    with pytest.raises(m.base.RebuildStop): m.migrate(args, **deps)
    assert "begin" not in events


@pytest.mark.parametrize("other", [None, "NAS_SMB", "UNKNOWN"])
def test_wrong_source_type_rejected(other):
    m = load()
    args = SimpleNamespace(tenant_id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(),
        source_id=uuid.uuid4(), nas_source_id=uuid.uuid4())
    class DB:
        def scalars(self, query): return SimpleNamespace(all=lambda: [
            SimpleNamespace(source_id=args.source_id, source_type=other),
            SimpleNamespace(source_id=args.nas_source_id, source_type="NAS_SMB")])
    with pytest.raises(m.base.RebuildStop, match="SOURCE_SCOPE_MISMATCH"):
        m._require_source_scope(DB(), args)


def test_recovery_receipt_is_scoped_external_attestation(tmp_path):
    m = load()
    args = SimpleNamespace(**{key: str(uuid.uuid4()) for key in (
        "tenant_id", "deployment_id", "knowledge_base_id", "source_id", "nas_source_id",
        "expected_active_binding_id", "expected_active_generation_id",
        "expected_active_dataset_id", "expected_active_credential_ref")})
    scope = vars(args).copy()
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps({"status": "VERIFIED", "scope": scope,
        "recovery_point_id": "backup-id", "verification_evidence": "restore-test-artifact"}))
    args.verified_recovery_receipt = str(path)
    args.recovery_receipt_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    result = m._verify_recovery_receipt(args)
    assert result["verification"] == "EXTERNAL_ATTESTATION_NOT_INDEPENDENTLY_VERIFIED"
    args.deployment_id = str(uuid.uuid4())
    with pytest.raises(m.base.RebuildStop): m._verify_recovery_receipt(args)


def test_ambiguous_remote_write_preserves_recovery_information(monkeypatch):
    m, args, rows, events, deps = harness(monkeypatch)
    factory = deps["adapter_factory"]
    def build(*params):
        adapter = factory(*params)
        def fail(**kw):
            raise m.RuntimeAdapterError(m.base.RuntimeAdapterErrorCode.AMBIGUOUS_WRITE)
        adapter.provision_dataset = fail
        return adapter
    deps["adapter_factory"] = build
    result = m.migrate(args, **deps)
    assert result["status"] == "RECOVERY_REQUIRED"
    assert result["binding_id"] == str(rows[1].binding_id)
    assert result["runtime_generation_id"] == rows[1].runtime_generation_id
    assert rows[0].status == "ACTIVE" and rows[1].status == "PROVISIONING"
    assert "fail" not in events and "activate" not in events


def test_ambiguous_begin_commit_returns_candidate_identity(monkeypatch):
    m, args, rows, events, deps = harness(monkeypatch)
    original = deps["session_factory"]
    class DB(original):
        def commit(self): raise RuntimeError("database connection disappeared")
    deps["session_factory"] = DB
    result = m.migrate(args, **deps)
    assert result["status"] == "RECOVERY_REQUIRED"
    assert result["binding_id"] == str(rows[1].binding_id)
    assert rows[0].status == "ACTIVE"


@pytest.mark.parametrize("lifecycle,reject", [("ACTIVE", True), ("DELETED", False)])
def test_source_scope_real_query_ignores_deleted_documents(lifecycle, reject):
    m = load()
    engine = create_engine("sqlite://")
    # Query semantics only; PostgreSQL owns the database security invariant tests.
    m.KnowledgeSource.__table__.create(engine)
    m.Document.__table__.create(engine)
    args = SimpleNamespace(tenant_id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(),
        source_id=uuid.uuid4(), nas_source_id=uuid.uuid4())
    with Session(engine) as db:
        db.add(m.KnowledgeSource(tenant_id=args.tenant_id, knowledge_base_id=args.knowledge_base_id,
            source_id=args.source_id, source_type="GOOGLE_DRIVE", source_name="test"))
        db.add(m.KnowledgeSource(tenant_id=args.tenant_id, knowledge_base_id=args.knowledge_base_id,
            source_id=args.nas_source_id, source_type="NAS_SMB", source_name="nas"))
        for source_id, count in ((None, 4), (args.nas_source_id, 3), (args.source_id, 4)):
            for index in range(count):
                db.add(m.Document(tenant_id=args.tenant_id, knowledge_base_id=args.knowledge_base_id,
                    source_id=source_id, title=f"covered-{index}", active_document_version_id=uuid.uuid4()))
        db.add(m.Document(tenant_id=args.tenant_id, knowledge_base_id=args.knowledge_base_id,
            source_id=None, title="upload", lifecycle_status=lifecycle,
            active_document_version_id=uuid.uuid4()))
        db.commit()
        if reject:
            with pytest.raises(m.base.RebuildStop): m._require_source_scope(db, args)
        else:
            m._require_source_scope(db, args)


@pytest.mark.parametrize("bad", [None, "provider", "model", "type", "validation"])
def test_native_capability_requires_enabled_embedding_provider(monkeypatch, bad):
    m = load()
    monkeypatch.setenv("DIFY_RUNTIME_ADMIN_PASSWORD", "test-only-password")
    calls = []
    class Client:
        def __init__(self, **kw): pass
        def login(self, *args): calls.append("login")
        def _request(self, method, path, payload=None):
            calls.append(path)
            if method == "POST":
                assert path.endswith("/models/credentials/validate")
                assert payload["model"] == "bge-m3"
                return {"result": "error" if bad == "validation" else "success"}
            return {"data": [{"provider": "langgenius/ollama/ollama",
                "status": "disabled" if bad == "provider" else "active",
                "models": [{"model": "bge-m3", "status": "disabled" if bad == "model" else "active",
                    "model_type": "llm" if bad == "type" else "text-embedding"}]}]}
    monkeypatch.setattr(m, "DifyConsoleBootstrapClient", Client)
    args = SimpleNamespace(target_profile="multilingual-v1", embedding_base_url="http://embedding:11434",
        runtime_base_url="http://api:5001", runtime_version="1.17.0", timeout_seconds=20)
    if bad:
        with pytest.raises(m.base.RebuildStop): m._capability_preflight(args)
    else:
        m._capability_preflight(args)
        assert len(calls) == 3


def test_receipt_hash_and_missing_evidence_rejected(tmp_path):
    m = load()
    path = tmp_path / "receipt.json"
    path.write_text('{"status":"VERIFIED"}')
    args = SimpleNamespace(verified_recovery_receipt=str(path), recovery_receipt_sha256="wrong")
    with pytest.raises(m.base.RebuildStop): m._verify_recovery_receipt(args)
    args.recovery_receipt_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(m.base.RebuildStop): m._verify_recovery_receipt(args)


def test_activation_product_mutation_prevents_commit(monkeypatch):
    m, args, rows, events, deps = harness(monkeypatch)
    original = m.RuntimeBindingService.activate
    def activate(db, **kw):
        original(db, **kw)
        monkeypatch.setattr(m.base, "_product_snapshot", lambda *a, **kw: ("mutated",))
    monkeypatch.setattr(m.RuntimeBindingService, "activate", activate)
    result = m.migrate(args, **deps)
    assert result["status"] == "RECOVERY_REQUIRED"
    assert result["error"] == "PRODUCT_STATE_CHANGED"
    assert events.count("commit") == 1
    assert events.count("activate") == 1
    assert "fail" not in events


def test_retired_dataset_cannot_be_reactivated(monkeypatch):
    m, args, rows, events, deps = harness(monkeypatch)
    rows.append(SimpleNamespace(binding_id=uuid.uuid4(), runtime_generation_id="retired-generation",
        runtime_dataset_id="new-dataset", credential_ref=args.expected_active_credential_ref,
        status="RETIRED"))
    result = m.migrate(args, **deps)
    assert result["status"] == "FAILED"
    assert result["error"] == "DATASET_ID_REUSED"
    assert rows[0].status == "ACTIVE" and rows[1].status == "RETIRED"
    assert "activate" not in events


def test_activation_commit_ambiguity_preserves_identity_without_retry(monkeypatch):
    m, args, rows, events, deps = harness(monkeypatch)
    original = deps["session_factory"]
    class DB(original):
        def commit(self):
            if "activate" in events:
                raise RuntimeError("connection disappeared after commit")
            super().commit()
    deps["session_factory"] = DB
    result = m.migrate(args, **deps)
    assert result["status"] == "RECOVERY_REQUIRED"
    assert result["binding_id"] == str(rows[-1].binding_id)
    assert result["runtime_generation_id"] == rows[-1].runtime_generation_id
    assert result["runtime_dataset_id"] == "new-dataset"
    assert events.count("activate") == 1
    assert "fail" not in events


@pytest.mark.parametrize("counts", [(4,3,4), (4,3,3), (5,3,4), (4,4,3)])
def test_exact_closed_whole_kb_coverage(counts):
    m = load()
    args = SimpleNamespace(source_id=uuid.uuid4(), nas_source_id=uuid.uuid4())
    documents = [SimpleNamespace(source_id=source) for source, count in
        zip((None, args.nas_source_id, args.source_id), counts) for _ in range(count)]
    if counts == (4,3,4):
        m._require_closed_counts(documents, args)
    else:
        with pytest.raises(m.base.RebuildStop): m._require_closed_counts(documents, args)


def test_unknown_source_rejected_in_whole_scope():
    m = load()
    args = SimpleNamespace(source_id=uuid.uuid4(), nas_source_id=uuid.uuid4())
    with pytest.raises(m.base.RebuildStop):
        m._require_closed_counts([SimpleNamespace(source_id=uuid.uuid4())], args)


def test_after_activation_replay_failure_retains_recovery_identity(monkeypatch):
    m, args, rows, events, deps = harness(monkeypatch)
    def fail(*a, **kw): raise m.base.RebuildStop("UPLOAD_REPLAY_FAILED")
    monkeypatch.setattr(m, "_replay_whole_kb", fail)
    result = m.migrate(args, **deps)
    assert result["status"] == "RECOVERY_REQUIRED"
    assert result["binding_id"] == str(rows[-1].binding_id)
    assert "fail" not in events


@pytest.mark.parametrize("failure", [None, "missing", "hash", "size", "deleted"])
def test_upload_original_preflight(failure):
    m = load()
    content = b"original-product-file"
    digest = hashlib.sha256(content).hexdigest()
    uploaded = SimpleNamespace(deleted_at=True if failure == "deleted" else None,
        sha256=digest, storage_key="original", size_bytes=len(content) + (1 if failure == "size" else 0))
    version = SimpleNamespace(content_hash=digest)
    class Store:
        def open(self, key):
            if failure == "missing": raise FileNotFoundError()
            return io.BytesIO(b"corrupt" if failure == "hash" else content)
    if failure:
        with pytest.raises(m.base.RebuildStop): m._verify_original(Store(), uploaded, version)
    else:
        m._verify_original(Store(), uploaded, version)


def test_existing_connector_operator_exact_fingerprint_and_auth_restoration(monkeypatch):
    m = load()
    args = SimpleNamespace(source_id=uuid.uuid4(), nas_source_id=uuid.uuid4(),
        nas_operation_id=uuid.uuid4(), drive_operation_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(), deployment_id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(),
        runtime_base_url="http://api:5001")
    request = m._connector_request(args, "NAS_SMB", uuid.uuid4(), "new", "new-dataset")
    key = "AI_BOX_CONNECTOR_RUNTIME_RECONCILE_AUTHORIZATION"
    monkeypatch.setenv(key, "previous-value")
    calls = []
    def run(argv):
        calls.append(argv)
        if argv[1] == "INVENTORY":
            return {"needs_reconcile":3, "already_ready":0, "request_fingerprint":"a"*64}
        assert os.environ[key] == f"AUTHORIZE_CONNECTOR_RUNTIME_RECONCILE:{request.operation_id}"
        assert argv[argv.index("--expected-request-fingerprint")+1] == "a"*64
        assert argv[argv.index("--operation-id")+1] == str(request.operation_id)
        return {"reconciled":3 if len(calls)==2 else 0,
            "already_ready":0 if len(calls)==2 else 3, "request_fingerprint":"a"*64}
    monkeypatch.setattr(m.reconcile, "run_operator", run)
    m._connector_replay(args, request, 3)
    assert calls[1] == calls[2]
    assert os.environ[key] == "previous-value"


@pytest.mark.parametrize("product_drift", [False, True])
@pytest.mark.parametrize("upload_only", [False, True])
def test_whole_replay_uses_existing_paths_in_order_and_full_preservation(monkeypatch, product_drift, upload_only):
    m = load()
    args = SimpleNamespace(source_id=uuid.uuid4(), nas_source_id=uuid.uuid4(),
        nas_operation_id=uuid.uuid4(), drive_operation_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(), deployment_id=uuid.uuid4(), knowledge_base_id=uuid.uuid4())
    sources = ((None,4),(args.nas_source_id,3),(args.source_id,4))
    if upload_only:
        args.upload_only_count = 2
        args.source_id = args.nas_source_id = args.nas_operation_id = args.drive_operation_id = None
        sources = ((None,2),)
    manifest = tuple(m.CoverageItem(uuid.uuid4(), uuid.uuid4(), source, uuid.uuid4(), "hash")
        for source,count in sources for _ in range(count))
    events = []
    payloads = []
    class Processor:
        def process(self, payload, **kw):
            assert kw == {"recover_stalled_attempt":True, "replay_active_ready":True}
            assert payload.runtime_generation_id == "target-generation"
            assert payload.runtime_dataset_id == "target-dataset"
            events.append("upload")
            payloads.append(payload)
    class DB:
        def __enter__(self): return self
        def __exit__(self, *exc): pass
    monkeypatch.setattr(m, "build_runtime_ingestion_processor", Processor)
    monkeypatch.setattr(m, "_connector_replay", lambda args, req, count: events.append((req.source_type,count)))
    monkeypatch.setattr(m, "_verify_final_coverage", lambda *a: events.append("final-11"))
    preserved = (("prior-mapping",), "all-product-rows")
    def snapshot(db,args,**kw):
        assert kw["citation_mapping_ids"] == preserved[0]
        events.append("preservation")
        return (preserved[0], "changed-source-cursor") if product_drift else preserved
    monkeypatch.setattr(m, "_preservation_snapshot", snapshot)
    if product_drift:
        with pytest.raises(m.base.RebuildStop, match="PRODUCT_STATE_CHANGED"):
            m._replay_whole_kb(args, DB, manifest, preserved, uuid.uuid4(), "target-generation", "target-dataset")
    else:
        m._replay_whole_kb(args, DB, manifest, preserved, uuid.uuid4(), "target-generation", "target-dataset")
    upload_calls = 4 if upload_only else 8
    connectors = [] if upload_only else [("NAS_SMB",3),("GOOGLE_DRIVE",4)]
    assert events == ["upload"]*upload_calls + connectors + ["final-11","preservation"]
    assert all(payloads[i] == payloads[i+1] for i in range(0,upload_calls,2))


@pytest.mark.parametrize("error", ["ORIGINAL_UNAVAILABLE", "DOCUMENT_AUTHORITY_INCOMPLETE"])
def test_whole_preflight_failure_never_begins(monkeypatch,error):
    m,args,rows,events,deps = harness(monkeypatch)
    def reject(*a): raise m.base.RebuildStop(error)
    monkeypatch.setattr(m,"_whole_kb_preflight",reject)
    with pytest.raises(m.base.RebuildStop,match=error): m.migrate(args,**deps)
    assert "begin" not in events and rows[0].status == "ACTIVE"


def test_manifest_snapshot_drift_is_rejected_before_begin(monkeypatch):
    m,args,rows,events,deps = harness(monkeypatch)
    def preflight(*a):
        monkeypatch.setattr(m.base, "_product_snapshot", lambda *a, **kw: ("new-active-version",))
        return "stale-manifest"
    monkeypatch.setattr(m, "_whole_kb_preflight", preflight)
    with pytest.raises(m.base.RebuildStop, match="PRODUCT_STATE_CHANGED"):
        m.migrate(args, **deps)
    assert "begin" not in events and "activate" not in events


@pytest.mark.parametrize("missing", [None, "acl", "creator", "version", "original", "citation"])
def test_whole_preflight_real_checks_coverage_and_authority(monkeypatch, missing):
    m = load()
    args = SimpleNamespace(tenant_id=uuid.uuid4(), deployment_id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(),
        source_id=uuid.uuid4(), nas_source_id=uuid.uuid4(), nas_operation_id=uuid.uuid4(),
        drive_operation_id=uuid.uuid4(), expected_active_binding_id=uuid.uuid4(),
        expected_active_generation_id="old-generation", expected_active_dataset_id="old-dataset")
    content = b"original"
    digest = hashlib.sha256(content).hexdigest()
    documents = [SimpleNamespace(document_id=uuid.uuid4(), active_document_version_id=uuid.uuid4(),
        source_id=source, created_by_membership_id=uuid.uuid4())
        for source,count in ((None,4),(args.nas_source_id,3),(args.source_id,4)) for _ in range(count)]
    monkeypatch.setattr(m, "_require_source_scope", lambda *a: documents)
    monkeypatch.setattr(m, "get_runtime_ingestion_worker_settings", lambda: SimpleNamespace(original_filestore_root="unused",source_commit_sha="a"*40))
    artifact_calls=[]
    monkeypatch.setattr(m,"_verify_upload_artifacts",lambda settings,types:artifact_calls.append(types))
    monkeypatch.setattr(m, "LocalOriginalFileStore", lambda root: SimpleNamespace(open=lambda key: io.BytesIO(content)))
    class DB:
        current = -1
        scalar_index = 0
        def __enter__(self): return self
        def __exit__(self,*exc): pass
        def scalar(self,query):
            kind = self.scalar_index % 3
            self.scalar_index += 1
            if kind == 0:
                self.current += 1
                if missing == "version": return None
                return SimpleNamespace(document_version_id=documents[self.current].active_document_version_id,
                    content_hash=digest)
            if missing == ("acl" if kind == 1 else "creator"): return None
            return uuid.uuid4()
        def scalars(self,query):
            table = str(query.get_final_froms()[0])
            if table == "knowledge_runtime_mappings":
                values = [SimpleNamespace(mapping_id=uuid.uuid4(), runtime_generation_id="old-generation",
                    runtime_dataset_id="old-dataset",runtime_document_id="runtime-doc",last_validated_at="now")]
            elif table == "citation_evidence_mappings":
                values = [] if missing == "citation" else [SimpleNamespace(locator_json={"page":1}, content_hash=digest)]
            elif table == "uploaded_files":
                values = [] if missing == "original" else [SimpleNamespace(deleted_at=None,sha256=digest,
                    storage_key="key",size_bytes=len(content),mime_type="application/pdf")]
            else:
                raise AssertionError(table)
            return SimpleNamespace(all=lambda:values)
    inventory_calls=[]
    def inventory(db,*,request):
        inventory_calls.append(request.source_type)
        items=tuple(SimpleNamespace(document_version_id=document.active_document_version_id)
            for document in documents if document.source_id == request.source_id)
        return SimpleNamespace(items=(),ready_items=items,needs_reconcile=0,already_ready=len(items))
    monkeypatch.setattr(m.reconcile.ConnectorRuntimeReconciliationService,"inventory",inventory)
    if missing:
        with pytest.raises(m.base.RebuildStop): m._whole_kb_preflight(DB,args)
        assert not inventory_calls
    else:
        manifest=m._whole_kb_preflight(DB,args)
        assert len(manifest)==11 and len([item for item in manifest if item.source_id is None])==4
        assert inventory_calls==["NAS_SMB","GOOGLE_DRIVE"]
        assert artifact_calls==[{"application/pdf"}]


@pytest.mark.parametrize("problem", [None,"missing","extra","wrong-generation","old-not-retired","evidence"])
def test_final_exact_target_mapping_and_canonical_evidence(monkeypatch,problem):
    m=load()
    args=SimpleNamespace(tenant_id=uuid.uuid4())
    citation=SimpleNamespace(locator_json={"page":1},content_hash="a"*64)
    item=m.CoverageItem(uuid.uuid4(),uuid.uuid4(),None,uuid.uuid4(),
        m.reconcile._canonical_evidence_fingerprint((citation,)))
    monkeypatch.setattr(m,"_require_source_scope",lambda *a:[SimpleNamespace(active_document_version_id=item.version_id)])
    class DB:
        def scalar(self,q): return SimpleNamespace(status="READY" if problem=="old-not-retired" else "RETIRED")
        def scalars(self,q):
            table=str(q.get_final_froms()[0])
            if table=="knowledge_runtime_mappings":
                row=SimpleNamespace(mapping_id=uuid.uuid4(),runtime_generation_id="wrong" if problem=="wrong-generation" else "new",
                    runtime_dataset_id="new-dataset",runtime_document_id="runtime-doc",last_validated_at="now")
                values=[] if problem=="missing" else [row,row] if problem=="extra" else [row]
            else:
                values=[SimpleNamespace(locator_json={"page":2},content_hash="b"*64)] if problem=="evidence" else [citation]
            return SimpleNamespace(all=lambda:values)
    if problem:
        with pytest.raises(m.base.RebuildStop): m._verify_final_coverage(DB(),args,(item,),"new","new-dataset")
    else:
        m._verify_final_coverage(DB(),args,(item,),"new","new-dataset")


def test_missing_docling_artifacts_fail_before_begin(monkeypatch,tmp_path):
    m,args,rows,events,deps=harness(monkeypatch)
    settings=SimpleNamespace(normalizer_artifact_manifest=tmp_path/"missing.json",
        normalizer_tokenizer_root=tmp_path/"tokenizer",docling_artifacts_root=tmp_path/"docling",
        normalizer_ocr_enabled=True)
    def preflight(*a):
        m._verify_upload_artifacts(settings,{"application/pdf"})
    monkeypatch.setattr(m,"_whole_kb_preflight",preflight)
    with pytest.raises(m.base.RebuildStop,match="NORMALIZER_ARTIFACTS_UNAVAILABLE"):
        m.migrate(args,**deps)
    assert "begin" not in events and "activate" not in events


@pytest.mark.parametrize("ocr",[False,True])
def test_docling_preflight_matches_upload_media_and_ocr(monkeypatch,ocr):
    m=load()
    calls=[]
    class Preflight:
        def __init__(self,**kw):
            assert kw==dict(manifest_path="manifest",tokenizer_root="tokenizer",docling_artifacts_root="docling")
        def verify(self,media_type,*,ocr_enabled): calls.append((media_type,ocr_enabled))
    monkeypatch.setattr(m,"LocalArtifactPreflight",Preflight)
    settings=SimpleNamespace(normalizer_artifact_manifest="manifest",normalizer_tokenizer_root="tokenizer",
        docling_artifacts_root="docling",normalizer_ocr_enabled=ocr)
    docx="application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    m._verify_upload_artifacts(settings,{"application/pdf",docx})
    assert set(calls)=={("application/pdf",ocr),(docx,False)}


@pytest.mark.parametrize("sha",[None,"", "invalid", "A"*40, "a"*39])
def test_source_commit_validation_precedes_begin(monkeypatch,sha):
    m,args,rows,events,deps=harness(monkeypatch)
    # Restore the actual whole preflight and inject only its settings reader.
    actual=load()
    monkeypatch.setattr(actual,"get_runtime_ingestion_worker_settings",lambda:SimpleNamespace(source_commit_sha=sha))
    monkeypatch.setattr(actual,"base",m.base)
    monkeypatch.setattr(m,"_whole_kb_preflight",actual._whole_kb_preflight)
    with pytest.raises(m.base.RebuildStop,match="SOURCE_COMMIT_SHA_INVALID"):
        m.migrate(args,**deps)
    assert "begin" not in events and "activate" not in events
