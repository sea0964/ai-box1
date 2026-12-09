from __future__ import annotations

import importlib.util
import os
import pathlib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import ModuleType, SimpleNamespace

import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.models import (
    Deployment,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    Tenant,
    secret_records,
)
from app.runtime_adapter import RuntimeAdapterError, RuntimeAdapterErrorCode
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore


def _load_script() -> ModuleType:
    path = pathlib.Path(__file__).parents[1] / "scripts" / "reconcile-dify-knowledge-runtime.py"
    spec = importlib.util.spec_from_file_location("reconcile_dify_knowledge_runtime_db", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


def _store() -> LocalEncryptedSecretStore:
    return LocalEncryptedSecretStore(
        EnvironmentMasterKeyProvider(
            {
                "SECRETSTORE_MASTER_KEY": "BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc",
                "SECRETSTORE_KEY_VERSION": "v1",
            }
        )
    )


def _args(module: ModuleType, tenant_id: uuid.UUID, deployment_id: uuid.UUID, knowledge_base_id: uuid.UUID):
    return module._parser().parse_args(
        [
            "--tenant-id",
            str(tenant_id),
            "--deployment-id",
            str(deployment_id),
            "--knowledge-base-id",
            str(knowledge_base_id),
            "--deployment-mode",
            "CUSTOMER_OWNED_CLOUD_PRIVATE",
            "--environment",
            "DEVELOPMENT",
        ]
    )


def _seed(engine):
    tenant_id = uuid.uuid4()
    deployment_id = uuid.uuid4()
    knowledge_base_id = uuid.uuid4()
    store = _store()
    with Session(engine) as db:
        db.add(Tenant(tenant_id=tenant_id, name=f"Reconcile {tenant_id}", status="ACTIVE"))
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
                name=f"Knowledge {knowledge_base_id}",
                status="ACTIVE",
            )
        )
        credential_ref = store.store(
            db,
            tenant_id,
            "DIFY_DATASET_SERVICE_TOKEN",
            "database-runtime-token",
        )
        db.commit()
    return tenant_id, deployment_id, knowledge_base_id, credential_ref, store


def _cleanup(engine, *tenant_ids: uuid.UUID) -> None:
    with Session(engine) as db:
        db.execute(delete(KnowledgeRuntimeBinding).where(KnowledgeRuntimeBinding.tenant_id.in_(tenant_ids)))
        db.execute(delete(secret_records).where(secret_records.c.tenant_id.in_(tenant_ids)))
        db.execute(delete(KnowledgeBase).where(KnowledgeBase.tenant_id.in_(tenant_ids)))
        db.execute(delete(Deployment).where(Deployment.tenant_id.in_(tenant_ids)))
        db.execute(delete(Tenant).where(Tenant.tenant_id.in_(tenant_ids)))
        db.commit()


def _binding_snapshot(row: KnowledgeRuntimeBinding) -> tuple[object, ...]:
    return (
        row.binding_id,
        row.runtime_generation_id,
        row.runtime_dataset_id,
        row.credential_ref,
        row.status,
        row.last_validated_at,
        row.last_error,
        row.created_at,
        row.updated_at,
    )


class _Adapter:
    def __init__(self, dataset_id: str, *, on_provision=None, error=None) -> None:
        self.dataset_id = dataset_id
        self.on_provision = on_provision
        self.error = error
        self.calls: list[tuple[str, str]] = []

    def validate_embedding_capability(self) -> None:
        pass

    def provision_dataset(self, *, knowledge_base_id: uuid.UUID, runtime_generation_id: str):
        self.calls.append(("provision", runtime_generation_id))
        if self.on_provision is not None:
            self.on_provision(runtime_generation_id)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(runtime_dataset_id=self.dataset_id)

    def validate_existing_provisioned_dataset(self, *, runtime_generation_id: str, runtime_dataset_id: str, **_kwargs):
        self.calls.append(("validate", runtime_generation_id))
        assert runtime_dataset_id == self.dataset_id
        if self.error is not None:
            raise self.error
        return SimpleNamespace(runtime_dataset_id=runtime_dataset_id)


def test_missing_embedding_leaves_no_binding_in_database() -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    tenant_id, deployment_id, knowledge_base_id, credential_ref, store = _seed(engine)

    class MissingEmbedding(_Adapter):
        def validate_embedding_capability(self) -> None:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)

    adapter = MissingEmbedding(str(uuid.uuid4()))
    try:
        with pytest.raises(module.KnowledgeRuntimeReconcileStop) as exc_info:
            module._execute(
                _args(module, tenant_id, deployment_id, knowledge_base_id),
                session_factory=lambda: Session(engine),
                secret_store=store,
                adapter_factory=lambda _token: adapter,
            )
        assert exc_info.value.code == "KNOWLEDGE_RUNTIME_EMBEDDING_UNAVAILABLE"
        assert adapter.calls == []
        with Session(engine) as db:
            assert db.scalar(select(KnowledgeRuntimeBinding).where(
                KnowledgeRuntimeBinding.tenant_id == tenant_id
            )) is None
            assert db.get(KnowledgeBase, knowledge_base_id) is not None
            assert db.scalar(select(secret_records.c.secret_id).where(
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_id == credential_ref,
                secret_records.c.status == "ACTIVE",
            )) == credential_ref
    finally:
        _cleanup(engine, tenant_id)
        engine.dispose()


def test_fresh_reconcile_commits_candidate_before_remote_and_active_rerun_is_read_only() -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    tenant_id, deployment_id, knowledge_base_id, credential_ref, store = _seed(engine)
    dataset_id = str(uuid.uuid4())
    remote_observation: list[tuple[uuid.UUID, str]] = []

    def observe_committed(generation: str) -> None:
        with Session(engine) as db:
            rows = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(
                        KnowledgeRuntimeBinding.tenant_id == tenant_id,
                        KnowledgeRuntimeBinding.knowledge_base_id == knowledge_base_id,
                    )
                ).all()
            )
            assert len(rows) == 1
            assert rows[0].status == "PROVISIONING"
            assert rows[0].credential_ref == credential_ref
            assert rows[0].runtime_generation_id == generation
            remote_observation.append((rows[0].binding_id, generation))

    adapter = _Adapter(dataset_id, on_provision=observe_committed)
    try:
        first = module._execute(
            _args(module, tenant_id, deployment_id, knowledge_base_id),
            session_factory=lambda: Session(engine),
            secret_store=store,
            adapter_factory=lambda _token: adapter,
        )
        with Session(engine) as db:
            row = db.scalar(
                select(KnowledgeRuntimeBinding).where(KnowledgeRuntimeBinding.tenant_id == tenant_id)
            )
            assert row is not None
            before = _binding_snapshot(row)
        second = module._execute(
            _args(module, tenant_id, deployment_id, knowledge_base_id),
            session_factory=lambda: Session(engine),
            secret_store=store,
            adapter_factory=lambda _token: adapter,
        )
        with Session(engine) as db:
            row = db.scalar(
                select(KnowledgeRuntimeBinding).where(KnowledgeRuntimeBinding.tenant_id == tenant_id)
            )
            assert row is not None
            after = _binding_snapshot(row)

        assert first["mode"] == "CREATED"
        assert second["mode"] == "VALIDATED"
        assert len(remote_observation) == 1
        assert before == after
        assert [call[0] for call in adapter.calls] == ["provision", "validate"]
    finally:
        _cleanup(engine, tenant_id)
        engine.dispose()


def test_remote_failure_keeps_same_provisioning_generation_for_rerun() -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    tenant_id, deployment_id, knowledge_base_id, _credential_ref, store = _seed(engine)
    args = _args(module, tenant_id, deployment_id, knowledge_base_id)
    try:
        with pytest.raises(module.KnowledgeRuntimeReconcileStop) as exc_info:
            module._execute(
                args,
                session_factory=lambda: Session(engine),
                secret_store=store,
                adapter_factory=lambda _token: _Adapter(
                    str(uuid.uuid4()),
                    error=RuntimeAdapterError(RuntimeAdapterErrorCode.UNAVAILABLE),
                ),
            )
        assert exc_info.value.code == "KNOWLEDGE_RUNTIME_RECONCILIATION_INCOMPLETE"
        with Session(engine) as db:
            candidate = db.scalar(
                select(KnowledgeRuntimeBinding).where(KnowledgeRuntimeBinding.tenant_id == tenant_id)
            )
            assert candidate is not None
            original = (candidate.binding_id, candidate.runtime_generation_id)
            assert candidate.status == "PROVISIONING"

        result = module._execute(
            args,
            session_factory=lambda: Session(engine),
            secret_store=store,
            adapter_factory=lambda _token: _Adapter(str(uuid.uuid4())),
        )
        with Session(engine) as db:
            rows = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(KnowledgeRuntimeBinding.tenant_id == tenant_id)
                ).all()
            )
            assert len(rows) == 1
            assert (rows[0].binding_id, rows[0].runtime_generation_id) == original
            assert rows[0].status == "ACTIVE"
        assert result["mode"] == "RESUMED"
    finally:
        _cleanup(engine, tenant_id)
        engine.dispose()


def test_cross_tenant_workspace_owner_is_rejected_before_remote_access() -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    tenant_id, deployment_id, knowledge_base_id, _credential_ref, store = _seed(engine)
    other_tenant_id = uuid.uuid4()
    other_knowledge_base_id = uuid.uuid4()
    try:
        with Session(engine) as db:
            db.add(Tenant(tenant_id=other_tenant_id, name="Other runtime owner", status="ACTIVE"))
            db.flush()
            db.add(
                KnowledgeBase(
                    knowledge_base_id=other_knowledge_base_id,
                    tenant_id=other_tenant_id,
                    name="Other KB",
                    status="ACTIVE",
                )
            )
            db.add(
                KnowledgeRuntimeBinding(
                    tenant_id=other_tenant_id,
                    knowledge_base_id=other_knowledge_base_id,
                    runtime_type="DIFY",
                    runtime_generation_id="other-generation",
                    status="PROVISIONING",
                )
            )
            db.commit()
        adapter = _Adapter(str(uuid.uuid4()))
        with pytest.raises(module.KnowledgeRuntimeReconcileStop) as exc_info:
            module._execute(
                _args(module, tenant_id, deployment_id, knowledge_base_id),
                session_factory=lambda: Session(engine),
                secret_store=store,
                adapter_factory=lambda _token: adapter,
            )
        assert exc_info.value.code == "DIFY_WORKSPACE_TENANT_OWNERSHIP_AMBIGUOUS"
        assert adapter.calls == []
    finally:
        _cleanup(engine, tenant_id, other_tenant_id)
        engine.dispose()


@pytest.mark.parametrize("active_secret_count", [0, 2])
def test_service_credential_inventory_must_be_exactly_one(active_secret_count: int) -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    tenant_id, deployment_id, knowledge_base_id, credential_ref, store = _seed(engine)
    try:
        with Session(engine) as db:
            if active_secret_count == 0:
                db.execute(
                    delete(secret_records).where(
                        secret_records.c.tenant_id == tenant_id,
                        secret_records.c.secret_id == credential_ref,
                    )
                )
            else:
                store.store(
                    db,
                    tenant_id,
                    "DIFY_DATASET_SERVICE_TOKEN",
                    "second-database-runtime-token",
                )
            db.commit()
        adapter = _Adapter(str(uuid.uuid4()))
        with pytest.raises(module.KnowledgeRuntimeReconcileStop) as exc_info:
            module._execute(
                _args(module, tenant_id, deployment_id, knowledge_base_id),
                session_factory=lambda: Session(engine),
                secret_store=store,
                adapter_factory=lambda _token: adapter,
            )
        expected = (
            "DIFY_DATASET_SERVICE_CREDENTIAL_UNAVAILABLE"
            if active_secret_count == 0
            else "DIFY_DATASET_SERVICE_CREDENTIAL_AMBIGUOUS"
        )
        assert exc_info.value.code == expected
        assert adapter.calls == []
    finally:
        _cleanup(engine, tenant_id)
        engine.dispose()


def test_provisioning_candidate_must_reference_current_active_service_credential() -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    tenant_id, deployment_id, knowledge_base_id, old_ref, store = _seed(engine)
    try:
        with Session(engine) as db:
            db.add(
                KnowledgeRuntimeBinding(
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    runtime_type="DIFY",
                    runtime_generation_id="stale-credential-generation",
                    credential_ref=old_ref,
                    status="PROVISIONING",
                )
            )
            db.execute(
                secret_records.update()
                .where(
                    secret_records.c.tenant_id == tenant_id,
                    secret_records.c.secret_id == old_ref,
                )
                .values(status="RETIRED")
            )
            store.store(
                db,
                tenant_id,
                "DIFY_DATASET_SERVICE_TOKEN",
                "replacement-database-runtime-token",
            )
            db.commit()
        adapter = _Adapter(str(uuid.uuid4()))
        with pytest.raises(module.KnowledgeRuntimeReconcileStop) as exc_info:
            module._execute(
                _args(module, tenant_id, deployment_id, knowledge_base_id),
                session_factory=lambda: Session(engine),
                secret_store=store,
                adapter_factory=lambda _token: adapter,
            )
        assert exc_info.value.code == "KNOWLEDGE_RUNTIME_BINDING_AMBIGUOUS"
        assert adapter.calls == []
    finally:
        _cleanup(engine, tenant_id)
        engine.dispose()


def test_same_target_concurrency_uses_one_generation_and_one_active_binding() -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    tenant_id, deployment_id, knowledge_base_id, _credential_ref, store = _seed(engine)
    dataset_id = str(uuid.uuid4())
    barrier = threading.Barrier(2)
    generations: list[str] = []
    generations_lock = threading.Lock()

    def on_provision(generation: str) -> None:
        with generations_lock:
            generations.append(generation)
        barrier.wait(timeout=10)

    def run_once():
        adapter = _Adapter(dataset_id, on_provision=on_provision)
        return module._execute(
            _args(module, tenant_id, deployment_id, knowledge_base_id),
            session_factory=lambda: Session(engine),
            secret_store=store,
            adapter_factory=lambda _token: adapter,
        )

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = tuple(pool.map(lambda _index: run_once(), range(2)))
        with Session(engine) as db:
            rows = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(KnowledgeRuntimeBinding.tenant_id == tenant_id)
                ).all()
            )
        assert len(rows) == 1
        assert rows[0].status == "ACTIVE"
        assert set(generations) == {rows[0].runtime_generation_id}
        assert {result["mode"] for result in results} <= {"CREATED", "RESUMED"}
    finally:
        _cleanup(engine, tenant_id)
        engine.dispose()


@pytest.mark.parametrize(
    ("commit_mode", "expected_status", "expected_stop"),
    [
        ("committed_then_raised", "ACTIVE", None),
        (
            "raised_before_commit",
            "PROVISIONING",
            "KNOWLEDGE_RUNTIME_ACTIVATION_UNCONFIRMED",
        ),
        ("drifted_before_raise", "PROVISIONING", "KNOWLEDGE_RUNTIME_BINDING_DRIFT"),
    ],
)
def test_activation_commit_uncertainty_is_reconciled_without_second_mutation(
    monkeypatch: pytest.MonkeyPatch,
    commit_mode: str,
    expected_status: str,
    expected_stop: str | None,
) -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    tenant_id, deployment_id, knowledge_base_id, credential_ref, store = _seed(engine)
    binding_id = uuid.uuid4()
    generation = "activation-uncertainty-generation"
    dataset_id = str(uuid.uuid4())
    with Session(engine) as db:
        db.add(
            KnowledgeRuntimeBinding(
                binding_id=binding_id,
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                runtime_type="DIFY",
                runtime_generation_id=generation,
                credential_ref=credential_ref,
                status="PROVISIONING",
            )
        )
        db.commit()

    session_count = 0

    class _ActivationSession(Session):
        def commit(self) -> None:
            if commit_mode == "committed_then_raised":
                super().commit()
                raise RuntimeError("synthetic commit acknowledgement loss")
            if commit_mode == "raised_before_commit":
                raise RuntimeError("synthetic pre-commit failure")
            self.rollback()
            with Session(engine) as other:
                row = other.get(KnowledgeRuntimeBinding, binding_id)
                assert row is not None
                row.runtime_generation_id = "drifted-generation"
                other.commit()
            raise RuntimeError("synthetic drift before commit acknowledgement")

    def factory():
        nonlocal session_count
        session_count += 1
        if session_count == 4:
            return _ActivationSession(engine)
        return Session(engine)

    begin_calls = 0
    activate_calls = 0
    real_begin = module.RuntimeBindingService.begin
    real_activate = module.RuntimeBindingService.activate

    def counted_begin(*args, **kwargs):
        nonlocal begin_calls
        begin_calls += 1
        return real_begin(*args, **kwargs)

    def counted_activate(*args, **kwargs):
        nonlocal activate_calls
        activate_calls += 1
        return real_activate(*args, **kwargs)

    monkeypatch.setattr(module.RuntimeBindingService, "begin", counted_begin)
    monkeypatch.setattr(module.RuntimeBindingService, "activate", counted_activate)
    adapter = _Adapter(dataset_id)
    try:
        if expected_stop is None:
            result = module._execute(
                _args(module, tenant_id, deployment_id, knowledge_base_id),
                session_factory=factory,
                secret_store=store,
                adapter_factory=lambda _token: adapter,
            )
            assert result["mode"] == "RESUMED"
        else:
            with pytest.raises(module.KnowledgeRuntimeReconcileStop) as exc_info:
                module._execute(
                    _args(module, tenant_id, deployment_id, knowledge_base_id),
                    session_factory=factory,
                    secret_store=store,
                    adapter_factory=lambda _token: adapter,
                )
            assert exc_info.value.code == expected_stop

        with Session(engine) as db:
            rows = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(
                        KnowledgeRuntimeBinding.tenant_id == tenant_id
                    )
                ).all()
            )
        assert len(rows) == 1
        assert rows[0].status == expected_status
        assert rows[0].binding_id == binding_id
        if commit_mode != "drifted_before_raise":
            assert rows[0].runtime_generation_id == generation
        assert begin_calls == 0
        assert activate_calls == 1
        if commit_mode == "committed_then_raised":
            assert [call[0] for call in adapter.calls] == ["provision", "validate"]
        else:
            assert [call[0] for call in adapter.calls] == ["provision"]
    finally:
        _cleanup(engine, tenant_id)
        engine.dispose()
