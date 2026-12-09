from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import sys
import uuid
from argparse import ArgumentTypeError, Namespace
from datetime import datetime, timezone
from types import ModuleType, SimpleNamespace

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    AnswerRuntimeBinding,
    CitationEvidenceMapping,
    Deployment,
    Document,
    DocumentVersion,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    LineChannelBinding,
    Tenant,
    secret_records,
)
from app.runtime_adapter import RuntimeAdapterError
from app.runtime_adapter import RuntimeAdapterErrorCode
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore


ROOT = pathlib.Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "rebuild-dify-knowledge-runtime-binding.py"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "rebuild_dify_knowledge_runtime_binding",
        SCRIPT,
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_stale_rebuild_adapter_preserves_economy_default(monkeypatch):
    module = _load_script()
    captured = {}
    monkeypatch.setattr(module, "UrllibJsonTransport", lambda **kwargs: object())
    def build(transport, *, profile="economy"):
        captured["profile"] = profile
        return object()
    monkeypatch.setattr(module, "DifyRuntimeBootstrapAdapter", build)
    module._adapter_for_token(Namespace(runtime_base_url="http://api:5001", timeout_seconds=20,
        runtime_profile="multilingual-v1"), "test-only")
    assert captured["profile"] == "economy"


def test_explicit_rebuild_dataset_profile_is_passed_to_runtime_adapter(monkeypatch):
    module = _load_script()
    captured = {}
    monkeypatch.setattr(module, "UrllibJsonTransport", lambda **kwargs: object())
    monkeypatch.setattr(
        module,
        "DifyRuntimeBootstrapAdapter",
        lambda transport, *, profile="economy": captured.setdefault("profile", profile),
    )
    module._adapter_for_token(
        Namespace(runtime_base_url="http://api:5001", timeout_seconds=20,
                  dataset_profile="multilingual-v1"),
        "test-only",
    )
    assert captured["profile"] == "multilingual-v1"


def test_rebuild_parser_accepts_only_pinned_dataset_profiles() -> None:
    module = _load_script()
    parser = module._parser()
    option = parser._option_string_actions.get("--dataset-profile")
    assert option is not None
    assert option.choices == ("economy", "multilingual-v1")


def _binding(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "binding_id": "old-binding",
        "runtime_generation_id": "old-generation",
        "runtime_dataset_id": "old-dataset",
        "credential_ref": "old-credential",
        "status": "ACTIVE",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_closed_receipt_contains_no_product_or_runtime_identifiers() -> None:
    module = _load_script()

    receipt = module._pass_receipt(idempotent=False)

    assert receipt == {
        "format": "AI_BOX_DIFY_KNOWLEDGE_RUNTIME_REBUILD_RESULT",
        "version": 1,
        "plan_item": "DEMO-UPLOAD",
        "status": "PASS",
        "runtime": "DIFY",
        "runtime_version": "1.17.0",
        "replacement": "ACTIVE",
        "idempotent": False,
    }
    serialized = module._serialize_receipt(receipt)
    assert json.loads(serialized) == receipt
    for forbidden in (
        "tenant_id",
        "deployment_id",
        "knowledge_base_id",
        "binding_id",
        "dataset_id",
        "credential_ref",
        "token",
    ):
        assert forbidden not in serialized.lower()


def test_exact_diagnosis_is_required_before_replacement() -> None:
    module = _load_script()

    module._require_exact_stale_binding_diagnosis(
        stored_credential_code=RuntimeAdapterErrorCode.UNAUTHORIZED,
        current_credential_code=RuntimeAdapterErrorCode.NOT_FOUND,
    )

    for stored, current in (
        (RuntimeAdapterErrorCode.NOT_FOUND, RuntimeAdapterErrorCode.NOT_FOUND),
        (RuntimeAdapterErrorCode.UNAUTHORIZED, RuntimeAdapterErrorCode.UNAUTHORIZED),
        (RuntimeAdapterErrorCode.TIMEOUT, RuntimeAdapterErrorCode.NOT_FOUND),
    ):
        with pytest.raises(module.RebuildStop, match="STALE_BINDING_DIAGNOSIS_MISMATCH"):
            module._require_exact_stale_binding_diagnosis(
                stored_credential_code=stored,
                current_credential_code=current,
            )


def test_binding_plan_supports_start_resume_and_idempotent_retry() -> None:
    module = _load_script()
    expected = module.ExpectedBindingFingerprint(
        binding_id="old-binding",
        runtime_generation_id="old-generation",
        runtime_dataset_id="old-dataset",
        credential_ref="old-credential",
    )

    assert module._binding_plan((_binding(),), expected) == ("START", None)

    candidate = _binding(
        binding_id="new-binding",
        runtime_generation_id="new-generation",
        runtime_dataset_id=None,
        credential_ref="new-credential",
        status="PROVISIONING",
    )
    assert module._binding_plan((_binding(), candidate), expected) == (
        "RESUME",
        candidate,
    )

    replacement = _binding(
        binding_id="new-binding",
        runtime_generation_id="new-generation",
        runtime_dataset_id="new-dataset",
        credential_ref="new-credential",
        status="ACTIVE",
    )
    retired = _binding(status="RETIRED")
    assert module._binding_plan((retired, replacement), expected) == (
        "IDEMPOTENT",
        replacement,
    )


def test_binding_plan_rejects_target_drift_without_mutation() -> None:
    module = _load_script()
    expected = module.ExpectedBindingFingerprint(
        binding_id="old-binding",
        runtime_generation_id="old-generation",
        runtime_dataset_id="old-dataset",
        credential_ref="old-credential",
    )

    for bindings in (
        (_binding(runtime_dataset_id="different"),),
        (_binding(), _binding(binding_id="other-active")),
        (
            _binding(),
            _binding(
                binding_id="candidate-a",
                runtime_generation_id="candidate-generation-a",
                runtime_dataset_id=None,
                credential_ref="candidate-credential-a",
                status="PROVISIONING",
            ),
            _binding(
                binding_id="candidate-b",
                runtime_generation_id="candidate-generation-b",
                runtime_dataset_id=None,
                credential_ref="candidate-credential-b",
                status="PROVISIONING",
            ),
        ),
    ):
        with pytest.raises(module.RebuildStop, match="BINDING_STATE_DRIFT"):
            module._binding_plan(bindings, expected)


def test_uncertain_remote_results_keep_candidate_resumable() -> None:
    module = _load_script()

    for code in (
        RuntimeAdapterErrorCode.AMBIGUOUS_WRITE,
        RuntimeAdapterErrorCode.TIMEOUT,
        RuntimeAdapterErrorCode.UNAVAILABLE,
        RuntimeAdapterErrorCode.INVALID_RESPONSE,
    ):
        assert module._failure_disposition(code) == "KEEP_PROVISIONING"
    for code in (
        RuntimeAdapterErrorCode.UNAUTHORIZED,
        RuntimeAdapterErrorCode.NOT_FOUND,
        RuntimeAdapterErrorCode.REJECTED,
    ):
        assert module._failure_disposition(code) == "MARK_FAILED"


def test_python_operator_itself_rejects_non_vps1_slice_scope() -> None:
    module = _load_script()
    parser = module._parser()
    common = [
        "--tenant-id",
        "11111111-1111-1111-1111-111111111111",
        "--deployment-id",
        "22222222-2222-2222-2222-222222222222",
        "--knowledge-base-id",
        "33333333-3333-3333-3333-333333333333",
        "--expected-active-binding-id",
        "44444444-4444-4444-4444-444444444444",
        "--expected-active-generation-id",
        "generation",
        "--expected-active-dataset-id",
        "dataset",
        "--expected-active-credential-ref",
        "55555555-5555-5555-5555-555555555555",
        "--runtime-base-url",
        "http://api:5001",
    ]

    parser.parse_args(common)
    with pytest.raises(SystemExit):
        parser.parse_args([*common, "--deployment-mode", "ON_SITE"])
    with pytest.raises(SystemExit):
        parser.parse_args([*common, "--environment", "PRODUCTION"])
    with pytest.raises(SystemExit):
        parser.parse_args([*common, "--runtime-profile", "multilingual-v1"])


def test_python_operator_rejects_noncanonical_uuid_forms() -> None:
    module = _load_script()
    canonical = "abcdefab-cdef-abcd-efab-cdefabcdefab"

    assert str(module._uuid(canonical)) == canonical
    for invalid in (
        canonical.upper(),
        canonical.replace("-", ""),
        "{" + canonical + "}",
    ):
        with pytest.raises(ArgumentTypeError, match="canonical UUID"):
            module._uuid(invalid)


@pytest.mark.parametrize(
    "runtime_base_url",
    ("http://127.0.0.1:8082", "https://evil.invalid", "http://api:5001/path"),
)
def test_runtime_base_url_is_rejected_before_console_construction(
    runtime_base_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    seed = {
        "tenant_id": uuid.uuid4(),
        "deployment_id": uuid.uuid4(),
        "knowledge_base_id": uuid.uuid4(),
        "old": SimpleNamespace(
            binding_id=uuid.uuid4(),
            runtime_generation_id="generation",
            runtime_dataset_id="dataset",
            credential_ref=uuid.uuid4(),
        ),
    }
    args = _operator_args(seed)
    args.runtime_base_url = runtime_base_url

    class ConsoleMustNotRun:
        def __init__(self, **_kwargs: object) -> None:
            raise AssertionError("invalid runtime URL must fail before Console construction")

    monkeypatch.setattr(module, "DifyConsoleBootstrapClient", ConsoleMustNotRun)
    with pytest.raises(module.RebuildStop, match="RUNTIME_TARGET_UNSUPPORTED"):
        module._run(args)


def test_product_snapshot_must_remain_exactly_unchanged() -> None:
    module = _load_script()
    before = module.ProductSnapshot(
        documents=(("document", "version"),),
        document_versions=(("version", "READY"),),
        runtime_mappings=(("mapping", "READY"),),
        citation_mappings=(("mapping", "segment"),),
    )

    module._require_product_snapshot_unchanged(before, before)

    with pytest.raises(module.RebuildStop, match="PRODUCT_STATE_CHANGED"):
        module._require_product_snapshot_unchanged(
            before,
            module.ProductSnapshot(
                documents=before.documents,
                document_versions=before.document_versions,
                runtime_mappings=(("mapping", "RETIRED"),),
                citation_mappings=before.citation_mappings,
            ),
        )


def _database_url() -> str:
    return (
        "postgresql+psycopg://"
        f"{os.getenv('POSTGRES_USER', 'aibox')}:{os.getenv('POSTGRES_PASSWORD', 'test-only')}"
        f"@{os.getenv('POSTGRES_HOST', 'localhost')}:{os.getenv('POSTGRES_PORT', '5432')}"
        f"/{os.getenv('POSTGRES_DB', 'aibox')}"
    )


def _operator_args(seed: dict[str, object]) -> Namespace:
    old = seed["old"]
    return Namespace(
        tenant_id=seed["tenant_id"],
        deployment_id=seed["deployment_id"],
        knowledge_base_id=seed["knowledge_base_id"],
        expected_active_binding_id=old.binding_id,
        expected_active_generation_id=old.runtime_generation_id,
        expected_active_dataset_id=old.runtime_dataset_id,
        expected_active_credential_ref=old.credential_ref,
        runtime="DIFY",
        runtime_version="1.17.0",
        runtime_base_url="http://api:5001",
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        environment="DEVELOPMENT",
        timeout_seconds=1.0,
    )


def _seed_operator_state(factory: sessionmaker[Session]) -> dict[str, object]:
    tenant_id = uuid.uuid4()
    deployment_id = uuid.uuid4()
    knowledge_base_id = uuid.uuid4()
    old_dataset_id = str(uuid.uuid4())
    store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
    now = datetime.now(timezone.utc)
    with factory() as db:
        db.add(Tenant(tenant_id=tenant_id, name="Runtime rebuild", status="ACTIVE"))
        db.flush()
        db.add(
            Deployment(
                deployment_id=deployment_id,
                tenant_id=tenant_id,
                deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
                environment="DEVELOPMENT",
                lifecycle_status="ACTIVE",
            )
        )
        db.add(
            KnowledgeBase(
                knowledge_base_id=knowledge_base_id,
                tenant_id=tenant_id,
                name=f"Runtime rebuild {tenant_id}",
                status="ACTIVE",
            )
        )
        db.flush()
        old_credential_ref = store.store(
            db,
            tenant_id,
            "DIFY_DATASET_SERVICE_TOKEN",
            "old-token",
        )
        old = KnowledgeRuntimeBinding(
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            runtime_type="DIFY",
            runtime_generation_id="old-generation",
            runtime_dataset_id=old_dataset_id,
            credential_ref=old_credential_ref,
            status="ACTIVE",
            last_validated_at=now,
        )
        document = Document(
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            title="Preserved Product document",
        )
        db.add_all([old, document])
        db.flush()
        version = DocumentVersion(
            document_id=document.document_id,
            version_number=1,
            content_hash="a" * 64,
            readiness_status="READY",
            active_from=now,
        )
        db.add(version)
        db.flush()
        document.active_document_version_id = version.document_version_id
        mapping = KnowledgeRuntimeMapping(
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            document_id=document.document_id,
            document_version_id=version.document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="historical-generation",
            runtime_dataset_id=str(uuid.uuid4()),
            runtime_document_id=str(uuid.uuid4()),
            status="READY",
            last_validated_at=now,
        )
        db.add(mapping)
        db.flush()
        db.add(
            CitationEvidenceMapping(
                runtime_mapping_id=mapping.mapping_id,
                runtime_segment_id=str(uuid.uuid4()),
                locator_json={"page": 1},
                content_hash="b" * 64,
            )
        )
        db.commit()
        return {
            "tenant_id": tenant_id,
            "deployment_id": deployment_id,
            "knowledge_base_id": knowledge_base_id,
            "old": old,
        }


def _install_remote_fakes(
    module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    *,
    factory: sessionmaker[Session],
    provision_error: RuntimeAdapterErrorCode | None = None,
    drift_after_provision: bool = False,
    remote_tokens: tuple[str, ...] = ("new-token",),
    stored_token_probe_code: RuntimeAdapterErrorCode | None = (
        RuntimeAdapterErrorCode.UNAUTHORIZED
    ),
) -> dict[str, object]:
    state: dict[str, object] = {
        "console_calls": 0,
        "inventory_calls": 0,
        "ensure_calls": 0,
        "provision_calls": 0,
        "new_dataset_id": str(uuid.uuid4()),
    }

    class Console:
        def __init__(self, **_kwargs: object) -> None:
            state["console_calls"] = int(state["console_calls"]) + 1

        def login(self, _email: str, _password: SecretStr) -> None:
            return None

        def dataset_service_token_inventory(self) -> tuple[SecretStr, ...]:
            state["inventory_calls"] = int(state["inventory_calls"]) + 1
            return tuple(SecretStr(token) for token in remote_tokens)

        def ensure_dataset_service_token(self) -> SecretStr:
            state["ensure_calls"] = int(state["ensure_calls"]) + 1
            return SecretStr("new-token")

    class Adapter:
        def __init__(self, token: str) -> None:
            self.token = token

        def validate_existing_dataset(self, *, runtime_dataset_id: str, expected_name: str) -> str:
            del expected_name
            if runtime_dataset_id == state["new_dataset_id"] and self.token == "new-token":
                return runtime_dataset_id
            if self.token == "old-token":
                if stored_token_probe_code is None:
                    return runtime_dataset_id
                code = stored_token_probe_code
            else:
                code = RuntimeAdapterErrorCode.NOT_FOUND
            raise RuntimeAdapterError(code)

        def provision_dataset(self, *, knowledge_base_id: uuid.UUID, runtime_generation_id: str) -> object:
            state["provision_calls"] = int(state["provision_calls"]) + 1
            if provision_error is not None and int(state["provision_calls"]) == 1:
                raise RuntimeAdapterError(provision_error)
            if drift_after_provision:
                store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
                with factory() as db:
                    old = db.scalar(
                        select(KnowledgeRuntimeBinding).where(
                            KnowledgeRuntimeBinding.status == "ACTIVE"
                        )
                    )
                    assert old is not None
                    old.status = "RETIRED"
                    credential_ref = store.store(
                        db,
                        old.tenant_id,
                        "DIFY_DATASET_SERVICE_TOKEN",
                        "intruder-token",
                    )
                    db.add(
                        KnowledgeRuntimeBinding(
                            tenant_id=old.tenant_id,
                            knowledge_base_id=old.knowledge_base_id,
                            runtime_type="DIFY",
                            runtime_generation_id="intruder-generation",
                            runtime_dataset_id=str(uuid.uuid4()),
                            credential_ref=credential_ref,
                            status="ACTIVE",
                            last_validated_at=datetime.now(timezone.utc),
                        )
                    )
                    db.commit()
            return SimpleNamespace(
                runtime_dataset_id=state["new_dataset_id"],
                dataset_name=module.DifyRuntimeBootstrapAdapter.dataset_name(
                    knowledge_base_id,
                    runtime_generation_id,
                ),
            )

    monkeypatch.setattr(module, "get_session_factory", lambda: factory)
    monkeypatch.setattr(module, "DifyConsoleBootstrapClient", Console)
    monkeypatch.setattr(module, "_adapter_for_token", lambda _args, token: Adapter(token))
    return state


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
def test_postgresql_current_product_token_rebuilds_missing_dataset_without_remote_mint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv(
        "SECRETSTORE_MASTER_KEY",
        "eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg",
    )
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "not-logged")
    seed = _seed_operator_state(factory)
    args = _operator_args(seed)
    store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
    try:
        with factory() as db:
            store.replace(
                db,
                seed["tenant_id"],
                seed["old"].credential_ref,
                "new-token",
            )
            db.commit()

        state = _install_remote_fakes(module, monkeypatch, factory=factory)
        receipt = module._run(args)

        assert receipt["idempotent"] is False
        assert state["inventory_calls"] == 1
        assert state["ensure_calls"] == 0
        assert state["provision_calls"] == 1
        with factory() as db:
            rows = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(
                        KnowledgeRuntimeBinding.tenant_id == seed["tenant_id"]
                    )
                )
            )
            old = next(row for row in rows if row.binding_id == seed["old"].binding_id)
            replacement = next(row for row in rows if row.status == "ACTIVE")
            assert old.status == "RETIRED"
            assert replacement.binding_id != old.binding_id
            assert replacement.runtime_dataset_id == state["new_dataset_id"]
            assert store.read(db, seed["tenant_id"], replacement.credential_ref) == "new-token"
            assert _dataset_secret_states(factory, seed["tenant_id"]) == {
                old.credential_ref: "RETIRED",
                replacement.credential_ref: "ACTIVE",
            }

        console_calls = state["console_calls"]
        inventory_calls = state["inventory_calls"]
        provision_calls = state["provision_calls"]
        assert module._run(args)["idempotent"] is True
        assert state["console_calls"] == console_calls
        assert state["inventory_calls"] == inventory_calls
        assert state["ensure_calls"] == 0
        assert state["provision_calls"] == provision_calls
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM tenants WHERE tenant_id = :tenant_id"),
                {"tenant_id": seed["tenant_id"]},
            )
        engine.dispose()


@pytest.mark.parametrize(
    ("remote_tokens", "expected_error"),
    (
        ((), "CURRENT_CREDENTIAL_REMOTE_TOKEN_MISSING"),
        (("new-token", "second-token"), "CURRENT_CREDENTIAL_REMOTE_TOKEN_AMBIGUOUS"),
        (("different-token",), "STALE_BINDING_DIAGNOSIS_MISMATCH"),
    ),
)
@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
def test_postgresql_current_product_token_diagnosis_rejects_remote_drift_before_candidate(
    monkeypatch: pytest.MonkeyPatch,
    remote_tokens: tuple[str, ...],
    expected_error: str,
) -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv(
        "SECRETSTORE_MASTER_KEY",
        "eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg",
    )
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "not-logged")
    seed = _seed_operator_state(factory)
    args = _operator_args(seed)
    store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
    try:
        with factory() as db:
            store.replace(
                db,
                seed["tenant_id"],
                seed["old"].credential_ref,
                "new-token",
            )
            db.commit()
        state = _install_remote_fakes(
            module,
            monkeypatch,
            factory=factory,
            remote_tokens=remote_tokens,
        )

        with pytest.raises(module.RebuildStop, match=expected_error):
            module._run(args)

        assert state["ensure_calls"] == 0
        assert state["provision_calls"] == 0
        with factory() as db:
            rows = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(
                        KnowledgeRuntimeBinding.tenant_id == seed["tenant_id"]
                    )
                )
            )
            assert len(rows) == 1
            assert rows[0].status == "ACTIVE"
            assert _dataset_secret_states(factory, seed["tenant_id"]) == {
                seed["old"].credential_ref: "ACTIVE"
            }
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM tenants WHERE tenant_id = :tenant_id"),
                {"tenant_id": seed["tenant_id"]},
            )
        engine.dispose()


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
def test_postgresql_current_product_token_requires_one_active_product_secret_before_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv(
        "SECRETSTORE_MASTER_KEY",
        "eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg",
    )
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "not-logged")
    seed = _seed_operator_state(factory)
    args = _operator_args(seed)
    store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
    try:
        with factory() as db:
            store.replace(
                db,
                seed["tenant_id"],
                seed["old"].credential_ref,
                "new-token",
            )
            store.store(
                db,
                seed["tenant_id"],
                "DIFY_DATASET_SERVICE_TOKEN",
                "unexpected-second-product-token",
            )
            db.commit()
        state = _install_remote_fakes(module, monkeypatch, factory=factory)

        with pytest.raises(module.RebuildStop, match="CREDENTIAL_STATE_DRIFT"):
            module._run(args)

        assert state["ensure_calls"] == 0
        assert state["provision_calls"] == 0
        with factory() as db:
            rows = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(
                        KnowledgeRuntimeBinding.tenant_id == seed["tenant_id"]
                    )
                )
            )
            assert len(rows) == 1
            assert rows[0].status == "ACTIVE"
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM tenants WHERE tenant_id = :tenant_id"),
                {"tenant_id": seed["tenant_id"]},
            )
        engine.dispose()


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
def test_postgresql_unreadable_product_secret_stops_before_console_or_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv(
        "SECRETSTORE_MASTER_KEY",
        "eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg",
    )
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "not-logged")
    seed = _seed_operator_state(factory)
    args = _operator_args(seed)
    try:
        with factory() as db:
            db.execute(
                update(secret_records)
                .where(
                    secret_records.c.tenant_id == seed["tenant_id"],
                    secret_records.c.secret_id == seed["old"].credential_ref,
                )
                .values(ciphertext=b"not-valid-ciphertext")
            )
            db.commit()
        state = _install_remote_fakes(module, monkeypatch, factory=factory)

        with pytest.raises(module.RebuildStop, match="CREDENTIAL_STATE_DRIFT"):
            module._run(args)

        assert state["console_calls"] == 0
        assert state["provision_calls"] == 0
        with factory() as db:
            rows = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(
                        KnowledgeRuntimeBinding.tenant_id == seed["tenant_id"]
                    )
                )
            )
            assert len(rows) == 1
            assert rows[0].status == "ACTIVE"
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM tenants WHERE tenant_id = :tenant_id"),
                {"tenant_id": seed["tenant_id"]},
            )
        engine.dispose()


@pytest.mark.parametrize(
    "stored_probe_code",
    (
        None,
        RuntimeAdapterErrorCode.TIMEOUT,
        RuntimeAdapterErrorCode.UNAVAILABLE,
        RuntimeAdapterErrorCode.INVALID_RESPONSE,
        RuntimeAdapterErrorCode.REJECTED,
    ),
)
@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
def test_postgresql_unapproved_stored_dataset_probe_stops_before_console_or_candidate(
    monkeypatch: pytest.MonkeyPatch,
    stored_probe_code: RuntimeAdapterErrorCode | None,
) -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv(
        "SECRETSTORE_MASTER_KEY",
        "eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg",
    )
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "not-logged")
    seed = _seed_operator_state(factory)
    args = _operator_args(seed)
    try:
        state = _install_remote_fakes(
            module,
            monkeypatch,
            factory=factory,
            stored_token_probe_code=stored_probe_code,
        )

        with pytest.raises(module.RebuildStop, match="STALE_BINDING_DIAGNOSIS_MISMATCH"):
            module._run(args)

        assert state["console_calls"] == 0
        assert state["inventory_calls"] == 0
        assert state["ensure_calls"] == 0
        assert state["provision_calls"] == 0
        with factory() as db:
            rows = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(
                        KnowledgeRuntimeBinding.tenant_id == seed["tenant_id"]
                    )
                )
            )
            assert len(rows) == 1
            assert rows[0].binding_id == seed["old"].binding_id
            assert rows[0].status == "ACTIVE"
            assert _dataset_secret_states(factory, seed["tenant_id"]) == {
                seed["old"].credential_ref: "ACTIVE"
            }
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM tenants WHERE tenant_id = :tenant_id"),
                {"tenant_id": seed["tenant_id"]},
            )
        engine.dispose()


def _dataset_secret_states(
    factory: sessionmaker[Session], tenant_id: uuid.UUID
) -> dict[uuid.UUID, str]:
    with factory() as db:
        return dict(
            db.execute(
                select(secret_records.c.secret_id, secret_records.c.status).where(
                    secret_records.c.tenant_id == tenant_id,
                    secret_records.c.secret_type == "DIFY_DATASET_SERVICE_TOKEN",
                )
            ).all()
        )


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
def test_postgresql_idempotent_rebuild_closes_legacy_active_old_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv(
        "SECRETSTORE_MASTER_KEY",
        "eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg",
    )
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "not-logged")
    seed = _seed_operator_state(factory)
    args = _operator_args(seed)
    try:
        state = _install_remote_fakes(module, monkeypatch, factory=factory)
        assert module._run(args)["idempotent"] is False
        with factory() as db:
            replacement = db.scalar(
                select(KnowledgeRuntimeBinding).where(
                    KnowledgeRuntimeBinding.tenant_id == seed["tenant_id"],
                    KnowledgeRuntimeBinding.status == "ACTIVE",
                )
            )
            assert replacement is not None
            db.execute(
                update(secret_records)
                .where(
                    secret_records.c.tenant_id == seed["tenant_id"],
                    secret_records.c.secret_id == seed["old"].credential_ref,
                    secret_records.c.status == "RETIRED",
                )
                .values(status="ACTIVE")
            )
            db.commit()

        provision_calls = state["provision_calls"]
        console_calls = state["console_calls"]
        assert module._run(args)["idempotent"] is False
        assert state["provision_calls"] == provision_calls
        assert state["console_calls"] == console_calls
        states = _dataset_secret_states(factory, seed["tenant_id"])
        assert states[seed["old"].credential_ref] == "RETIRED"
        assert states[replacement.credential_ref] == "ACTIVE"

        assert module._run(args)["idempotent"] is True
        assert _dataset_secret_states(factory, seed["tenant_id"]) == states
        assert state["provision_calls"] == provision_calls
        assert state["console_calls"] == console_calls
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM tenants WHERE tenant_id = :tenant_id"),
                {"tenant_id": seed["tenant_id"]},
            )
        engine.dispose()


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
def test_postgresql_idempotent_rebuild_rejects_extra_active_dataset_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv(
        "SECRETSTORE_MASTER_KEY",
        "eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg",
    )
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "not-logged")
    seed = _seed_operator_state(factory)
    args = _operator_args(seed)
    try:
        _install_remote_fakes(module, monkeypatch, factory=factory)
        assert module._run(args)["idempotent"] is False
        store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
        with factory() as db:
            db.execute(
                update(secret_records)
                .where(
                    secret_records.c.tenant_id == seed["tenant_id"],
                    secret_records.c.secret_id == seed["old"].credential_ref,
                    secret_records.c.status == "RETIRED",
                )
                .values(status="ACTIVE")
            )
            third_ref = store.store(
                db,
                seed["tenant_id"],
                "DIFY_DATASET_SERVICE_TOKEN",
                "third-token",
            )
            db.commit()

        before = _dataset_secret_states(factory, seed["tenant_id"])
        with pytest.raises(module.RebuildStop, match="CREDENTIAL_LIFECYCLE_AMBIGUOUS"):
            module._run(args)
        assert _dataset_secret_states(factory, seed["tenant_id"]) == before
        assert before[third_ref] == "ACTIVE"
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM tenants WHERE tenant_id = :tenant_id"),
                {"tenant_id": seed["tenant_id"]},
            )
        engine.dispose()


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
def test_postgresql_idempotent_rebuild_rejects_old_secret_still_referenced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv(
        "SECRETSTORE_MASTER_KEY",
        "eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg",
    )
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "not-logged")
    seed = _seed_operator_state(factory)
    args = _operator_args(seed)
    try:
        _install_remote_fakes(module, monkeypatch, factory=factory)
        assert module._run(args)["idempotent"] is False
        with factory() as db:
            db.execute(
                update(secret_records)
                .where(
                    secret_records.c.tenant_id == seed["tenant_id"],
                    secret_records.c.secret_id == seed["old"].credential_ref,
                    secret_records.c.status == "RETIRED",
                )
                .values(status="ACTIVE")
            )
            other_kb = KnowledgeBase(
                tenant_id=seed["tenant_id"],
                name="Unexpected credential reference",
                status="ACTIVE",
            )
            db.add(other_kb)
            db.flush()
            db.add(
                KnowledgeRuntimeBinding(
                    tenant_id=seed["tenant_id"],
                    knowledge_base_id=other_kb.knowledge_base_id,
                    runtime_type="DIFY",
                    runtime_generation_id="unexpected-generation",
                    runtime_dataset_id=str(uuid.uuid4()),
                    credential_ref=seed["old"].credential_ref,
                    status="ACTIVE",
                    last_validated_at=datetime.now(timezone.utc),
                )
            )
            db.commit()

        before = _dataset_secret_states(factory, seed["tenant_id"])
        with pytest.raises(module.RebuildStop, match="CREDENTIAL_STILL_REFERENCED"):
            module._run(args)
        assert _dataset_secret_states(factory, seed["tenant_id"]) == before
        assert before[seed["old"].credential_ref] == "ACTIVE"
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM tenants WHERE tenant_id = :tenant_id"),
                {"tenant_id": seed["tenant_id"]},
            )
        engine.dispose()


@pytest.mark.parametrize(
    "reference_kind",
    (
        "knowledge_active",
        "knowledge_provisioning",
        "answer_active",
        "answer_provisioning",
        "line_active",
        "line_provisioning",
        "knowledge_source",
    ),
)
@pytest.mark.parametrize("old_secret_status", ("ACTIVE", "RETIRED"))
@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
def test_postgresql_idempotent_rebuild_rejects_every_formal_old_secret_reference(
    monkeypatch: pytest.MonkeyPatch,
    reference_kind: str,
    old_secret_status: str,
) -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv(
        "SECRETSTORE_MASTER_KEY",
        "eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg",
    )
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "not-logged")
    seed = _seed_operator_state(factory)
    args = _operator_args(seed)
    try:
        _install_remote_fakes(module, monkeypatch, factory=factory)
        assert module._run(args)["idempotent"] is False
        with factory() as db:
            if old_secret_status == "ACTIVE":
                db.execute(
                    update(secret_records)
                    .where(
                        secret_records.c.tenant_id == seed["tenant_id"],
                        secret_records.c.secret_id == seed["old"].credential_ref,
                        secret_records.c.status == "RETIRED",
                    )
                    .values(status="ACTIVE")
                )
            now = datetime.now(timezone.utc)
            if reference_kind in ("knowledge_active", "knowledge_provisioning"):
                status = reference_kind.removeprefix("knowledge_").upper()
                other_kb = KnowledgeBase(
                    tenant_id=seed["tenant_id"],
                    name=f"Unexpected {status.lower()} reference",
                    status="ACTIVE",
                )
                db.add(other_kb)
                db.flush()
                db.add(
                    KnowledgeRuntimeBinding(
                        tenant_id=seed["tenant_id"],
                        knowledge_base_id=other_kb.knowledge_base_id,
                        runtime_type="DIFY",
                        runtime_generation_id=f"unexpected-{status.lower()}-generation",
                        runtime_dataset_id=(
                            str(uuid.uuid4()) if status == "ACTIVE" else None
                        ),
                        credential_ref=seed["old"].credential_ref,
                        status=status,
                        last_validated_at=now if status == "ACTIVE" else None,
                    )
                )
            elif reference_kind.startswith("answer_"):
                status = reference_kind.removeprefix("answer_").upper()
                db.add(
                    AnswerRuntimeBinding(
                        tenant_id=seed["tenant_id"],
                        runtime_type="DIFY",
                        runtime_generation_id="unexpected-answer-generation",
                        runtime_app_id="unexpected-app" if status == "ACTIVE" else None,
                        runtime_workflow_id=(
                            "unexpected-workflow" if status == "ACTIVE" else None
                        ),
                        credential_ref=seed["old"].credential_ref,
                        status=status,
                        last_validated_at=now if status == "ACTIVE" else None,
                    )
                )
            elif reference_kind.startswith("line_"):
                status = reference_kind.removeprefix("line_").upper()
                access_token_ref = None
                if status == "ACTIVE":
                    access_token_ref = LocalEncryptedSecretStore(
                        EnvironmentMasterKeyProvider()
                    ).store(
                        db,
                        seed["tenant_id"],
                        "LINE_CHANNEL_ACCESS_TOKEN",
                        "synthetic-line-token",
                    )
                db.add(
                    LineChannelBinding(
                        tenant_id=seed["tenant_id"],
                        line_provider_id=f"provider-{uuid.uuid4()}",
                        line_channel_id=f"channel-{uuid.uuid4()}",
                        line_destination=f"U{uuid.uuid4().hex}",
                        channel_secret_ref=seed["old"].credential_ref,
                        channel_access_token_ref=access_token_ref,
                        status=status,
                        last_validated_at=now if status == "ACTIVE" else None,
                    )
                )
            else:
                db.add(
                    KnowledgeSource(
                        tenant_id=seed["tenant_id"],
                        knowledge_base_id=seed["knowledge_base_id"],
                        source_type="GOOGLE_DRIVE",
                        source_name="Unexpected credential reference",
                        credential_ref=str(seed["old"].credential_ref),
                    )
                )
            db.commit()

        before = _dataset_secret_states(factory, seed["tenant_id"])
        with pytest.raises(module.RebuildStop, match="CREDENTIAL_STILL_REFERENCED"):
            module._run(args)
        assert _dataset_secret_states(factory, seed["tenant_id"]) == before
        assert before[seed["old"].credential_ref] == old_secret_status
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM tenants WHERE tenant_id = :tenant_id"),
                {"tenant_id": seed["tenant_id"]},
            )
        engine.dispose()


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
def test_postgresql_uncertain_result_resumes_same_generation_without_console(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv(
        "SECRETSTORE_MASTER_KEY",
        "eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg",
    )
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "not-logged")
    seed = _seed_operator_state(factory)
    args = _operator_args(seed)
    try:
        state = _install_remote_fakes(
            module,
            monkeypatch,
            factory=factory,
            provision_error=RuntimeAdapterErrorCode.TIMEOUT,
        )
        with pytest.raises(module.RebuildStop, match="FAILURE_ACCOUNTING_INCOMPLETE"):
            module._run(args)
        with factory() as db:
            candidates = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(
                        KnowledgeRuntimeBinding.tenant_id == seed["tenant_id"],
                        KnowledgeRuntimeBinding.status == "PROVISIONING",
                    )
                )
            )
            assert len(candidates) == 1
            candidate_id = candidates[0].binding_id
            generation_id = candidates[0].runtime_generation_id

        class ConsoleMustNotRun:
            def __init__(self, **_kwargs: object) -> None:
                raise AssertionError("resume must not require the Dify console")

        monkeypatch.setattr(module, "DifyConsoleBootstrapClient", ConsoleMustNotRun)
        receipt = module._run(args)
        assert receipt["status"] == "PASS"
        with factory() as db:
            rows = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(
                        KnowledgeRuntimeBinding.tenant_id == seed["tenant_id"]
                    )
                )
            )
            assert sum(row.status == "ACTIVE" for row in rows) == 1
            assert next(row for row in rows if row.status == "ACTIVE").binding_id == candidate_id
            assert next(row for row in rows if row.status == "ACTIVE").runtime_generation_id == generation_id
            assert next(row for row in rows if row.binding_id == seed["old"].binding_id).status == "RETIRED"
            secret_states = dict(
                db.execute(
                    select(secret_records.c.secret_id, secret_records.c.status).where(
                        secret_records.c.tenant_id == seed["tenant_id"],
                        secret_records.c.secret_type == "DIFY_DATASET_SERVICE_TOKEN",
                    )
                ).all()
            )
            active = next(row for row in rows if row.status == "ACTIVE")
            assert secret_states[seed["old"].credential_ref] == "RETIRED"
            assert secret_states[active.credential_ref] == "ACTIVE"
            assert tuple(secret_id for secret_id, status in secret_states.items() if status == "ACTIVE") == (
                active.credential_ref,
            )
        assert module._run(args)["idempotent"] is True
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM tenants WHERE tenant_id = :tenant_id"),
                {"tenant_id": seed["tenant_id"]},
            )
        engine.dispose()


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
def test_postgresql_activation_drift_never_retires_new_active_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv(
        "SECRETSTORE_MASTER_KEY",
        "eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg",
    )
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "not-logged")
    seed = _seed_operator_state(factory)
    args = _operator_args(seed)
    try:
        _install_remote_fakes(
            module,
            monkeypatch,
            factory=factory,
            drift_after_provision=True,
        )
        with pytest.raises(module.RebuildStop, match="BINDING_STATE_DRIFT"):
            module._run(args)
        with factory() as db:
            intruder = db.scalar(
                select(KnowledgeRuntimeBinding).where(
                    KnowledgeRuntimeBinding.tenant_id == seed["tenant_id"],
                    KnowledgeRuntimeBinding.runtime_generation_id == "intruder-generation",
                )
            )
            assert intruder is not None and intruder.status == "ACTIVE"
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM tenants WHERE tenant_id = :tenant_id"),
                {"tenant_id": seed["tenant_id"]},
            )
        engine.dispose()


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
def test_postgresql_definite_failure_keeps_old_binding_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setenv(
        "SECRETSTORE_MASTER_KEY",
        "eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHg",
    )
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "not-logged")
    seed = _seed_operator_state(factory)
    args = _operator_args(seed)
    try:
        _install_remote_fakes(
            module,
            monkeypatch,
            factory=factory,
            provision_error=RuntimeAdapterErrorCode.REJECTED,
        )
        with pytest.raises(module.RebuildStop, match="RUNTIME_REBUILD_FAILED"):
            module._run(args)
        with factory() as db:
            rows = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(
                        KnowledgeRuntimeBinding.tenant_id == seed["tenant_id"]
                    )
                )
            )
            assert next(row for row in rows if row.binding_id == seed["old"].binding_id).status == "ACTIVE"
            assert sum(row.status == "FAILED" for row in rows) == 1
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM tenants WHERE tenant_id = :tenant_id"),
                {"tenant_id": seed["tenant_id"]},
            )
        engine.dispose()
