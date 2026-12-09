from __future__ import annotations

import importlib.util
import os
import pathlib
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import ModuleType

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, delete, select, update
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.dify_runtime_bootstrap_adapter import DifyOwnerSetupState
from app.models import (
    AnswerRuntimeBinding,
    Deployment,
    Event,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    Tenant,
    secret_records,
)
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore


def _load_script() -> ModuleType:
    path = pathlib.Path(__file__).parents[1] / "scripts" / "reconcile-dify-integrated-bootstrap.py"
    spec = importlib.util.spec_from_file_location("reconcile_dify_integrated_bootstrap_db", path)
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


class _Client:
    def __init__(self, token: str | None, *, mint_token: str = "minted-runtime-token") -> None:
        self.tokens = () if token is None else (token,)
        self.mint_token = mint_token
        self.calls: list[str] = []

    def owner_setup_state(self, *, timeout_seconds: float | None = None) -> DifyOwnerSetupState:
        del timeout_seconds
        self.calls.append("owner-state")
        return DifyOwnerSetupState.FINISHED

    def login(self, _email: str, _password: SecretStr) -> None:
        self.calls.append("owner-login")

    def dataset_service_token_inventory(self) -> tuple[SecretStr, ...]:
        self.calls.append("remote-inventory")
        return tuple(SecretStr(token) for token in self.tokens)

    def mint_dataset_service_token(self) -> SecretStr:
        self.calls.append("remote-mint")
        self.tokens = (self.mint_token,)
        return SecretStr(self.mint_token)


def _args(module: ModuleType, tenant_id: uuid.UUID, deployment_id: uuid.UUID):
    return module._parser().parse_args(
        [
            "--tenant-id",
            str(tenant_id),
            "--deployment-id",
            str(deployment_id),
            "--deployment-mode",
            "CUSTOMER_OWNED_CLOUD_PRIVATE",
            "--environment",
            "DEVELOPMENT",
            "--runtime",
            "DIFY",
            "--runtime-version",
            "1.17.0",
            "--runtime-base-url",
            "http://runtime.internal:5001",
        ]
    )


def _store() -> LocalEncryptedSecretStore:
    return LocalEncryptedSecretStore(
        EnvironmentMasterKeyProvider(
            {
                "SECRETSTORE_MASTER_KEY": "BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc",
                "SECRETSTORE_KEY_VERSION": "v1",
            }
        )
    )


def test_remote_service_token_is_adopted_once_with_tenant_scoped_audit() -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    tenant_id = uuid.uuid4()
    historical_tenant_id = uuid.uuid4()
    deployment_id = uuid.uuid4()
    token = "database-integration-runtime-token"
    client = _Client(token)
    try:
        with Session(engine) as db:
            db.add_all(
                [
                    Tenant(
                        tenant_id=tenant_id,
                        name="Integrated bootstrap",
                        status="ACTIVE",
                    ),
                    Tenant(
                        tenant_id=historical_tenant_id,
                        name="Historical smoke without Dify ownership",
                        status="ACTIVE",
                    ),
                ]
            )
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
            db.commit()

        first = module._execute(
            _args(module, tenant_id, deployment_id),
            session_factory=lambda: Session(engine),
            secret_store=_store(),
            client=client,
            owner_password=SecretStr("o" * 32),
        )
        second = module._execute(
            _args(module, tenant_id, deployment_id),
            session_factory=lambda: Session(engine),
            secret_store=_store(),
            client=client,
            owner_password=SecretStr("o" * 32),
        )

        with Session(engine) as db:
            secrets = tuple(
                db.execute(
                    select(
                        secret_records.c.secret_id,
                        secret_records.c.secret_type,
                        secret_records.c.status,
                    ).where(secret_records.c.tenant_id == tenant_id)
                ).all()
            )
            events = tuple(
                db.scalars(
                    select(Event).where(
                        Event.tenant_id == tenant_id,
                        Event.deployment_id == deployment_id,
                        Event.event_type == "runtime.dify.service_credential.reconciled",
                    )
                ).all()
            )
            assert len(secrets) == 1
            assert secrets[0].secret_type == "DIFY_DATASET_SERVICE_TOKEN"
            assert secrets[0].status == "ACTIVE"
            assert len(events) == 1
            assert events[0].payload == {
                "runtime": "DIFY",
                "runtime_version": "1.17.0",
                "result": "RECONCILED",
            }
            assert token not in str(events[0].payload)

        assert first["service_credential"] == "RECONCILED"
        assert second["service_credential"] == "RECONCILED"
        assert client.calls.count("remote-inventory") == 2
    finally:
        with Session(engine) as db:
            db.execute(delete(Event).where(Event.tenant_id == tenant_id))
            db.execute(delete(secret_records).where(secret_records.c.tenant_id == tenant_id))
            db.execute(delete(Deployment).where(Deployment.tenant_id == tenant_id))
            db.execute(
                delete(Tenant).where(
                    Tenant.tenant_id.in_((tenant_id, historical_tenant_id))
                )
            )
            db.commit()
        engine.dispose()


def test_remote_missing_service_token_is_recovered_in_place_once() -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    tenant_id = uuid.uuid4()
    deployment_id = uuid.uuid4()
    knowledge_base_id = uuid.uuid4()
    store = _store()
    client = _Client(None, mint_token="replacement-runtime-token")
    try:
        with Session(engine) as db:
            db.add(Tenant(tenant_id=tenant_id, name="Remote recovery", status="ACTIVE"))
            db.flush()
            db.add_all(
                [
                    Deployment(
                        deployment_id=deployment_id,
                        tenant_id=tenant_id,
                        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
                        environment="DEVELOPMENT",
                        lifecycle_status="ACTIVE",
                    ),
                    KnowledgeBase(
                        knowledge_base_id=knowledge_base_id,
                        tenant_id=tenant_id,
                        name="Recovery knowledge",
                        status="ACTIVE",
                    ),
                ]
            )
            db.flush()
            secret_id = store.store(
                db,
                tenant_id,
                "DIFY_DATASET_SERVICE_TOKEN",
                "stale-product-token",
            )
            binding = KnowledgeRuntimeBinding(
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                runtime_type="DIFY",
                runtime_generation_id="active-generation",
                runtime_dataset_id="active-dataset",
                credential_ref=secret_id,
                status="ACTIVE",
                last_validated_at=datetime.now(timezone.utc),
            )
            db.add(binding)
            db.commit()
            binding_id = binding.binding_id

        first = module._execute(
            _args(module, tenant_id, deployment_id),
            session_factory=lambda: Session(engine),
            secret_store=store,
            client=client,
            owner_password=SecretStr("o" * 32),
        )

        with Session(engine) as db:
            secret_rows = tuple(
                db.execute(
                    select(
                        secret_records.c.secret_id,
                        secret_records.c.secret_type,
                        secret_records.c.status,
                        secret_records.c.updated_at,
                    ).where(secret_records.c.tenant_id == tenant_id)
                ).all()
            )
            persisted_binding = db.get(KnowledgeRuntimeBinding, binding_id)
            events = tuple(
                db.scalars(
                    select(Event).where(
                        Event.tenant_id == tenant_id,
                        Event.deployment_id == deployment_id,
                        Event.event_type == "runtime.dify.service_credential.reconciled",
                    )
                ).all()
            )
            assert len(secret_rows) == 1
            assert secret_rows[0].secret_id == secret_id
            assert secret_rows[0].secret_type == "DIFY_DATASET_SERVICE_TOKEN"
            assert secret_rows[0].status == "ACTIVE"
            first_updated_at = secret_rows[0].updated_at
            assert persisted_binding is not None
            assert persisted_binding.credential_ref == secret_id
            assert store.read(db, tenant_id, secret_id) == "replacement-runtime-token"
            assert len(events) == 1
            assert events[0].payload == {
                "runtime": "DIFY",
                "runtime_version": "1.17.0",
                "result": "REMOTE_MISSING_RECOVERED",
            }
            assert "replacement-runtime-token" not in str(events[0].payload)

        second = module._execute(
            _args(module, tenant_id, deployment_id),
            session_factory=lambda: Session(engine),
            secret_store=store,
            client=client,
            owner_password=SecretStr("o" * 32),
        )

        with Session(engine) as db:
            secret_rows = tuple(
                db.execute(
                    select(
                        secret_records.c.secret_id,
                        secret_records.c.updated_at,
                    ).where(secret_records.c.tenant_id == tenant_id)
                ).all()
            )
            event_count = len(
                tuple(
                    db.scalars(
                        select(Event).where(
                            Event.tenant_id == tenant_id,
                            Event.deployment_id == deployment_id,
                            Event.event_type
                            == "runtime.dify.service_credential.reconciled",
                        )
                    ).all()
                )
            )
            persisted_binding = db.get(KnowledgeRuntimeBinding, binding_id)
            assert secret_rows == ((secret_id, first_updated_at),)
            assert event_count == 1
            assert persisted_binding is not None
            assert persisted_binding.credential_ref == secret_id

        assert first["service_credential"] == "RECONCILED"
        assert second["service_credential"] == "RECONCILED"
        assert client.calls.count("remote-mint") == 1
    finally:
        with Session(engine) as db:
            db.execute(delete(Event).where(Event.tenant_id == tenant_id))
            db.execute(
                delete(KnowledgeRuntimeBinding).where(
                    KnowledgeRuntimeBinding.tenant_id == tenant_id
                )
            )
            db.execute(delete(KnowledgeBase).where(KnowledgeBase.tenant_id == tenant_id))
            db.execute(delete(secret_records).where(secret_records.c.tenant_id == tenant_id))
            db.execute(delete(Deployment).where(Deployment.tenant_id == tenant_id))
            db.execute(delete(Tenant).where(Tenant.tenant_id == tenant_id))
            db.commit()
        engine.dispose()


def test_cross_tenant_deployment_pair_is_rejected_before_runtime_access() -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    tenant_a = uuid.uuid4()
    tenant_b = uuid.uuid4()
    deployment_b = uuid.uuid4()
    client = _Client("must-not-be-read")
    try:
        with Session(engine) as db:
            db.add_all(
                [
                    Tenant(tenant_id=tenant_a, name="Tenant A", status="ACTIVE"),
                    Tenant(tenant_id=tenant_b, name="Tenant B", status="ACTIVE"),
                ]
            )
            db.flush()
            db.add(
                Deployment(
                    deployment_id=deployment_b,
                    tenant_id=tenant_b,
                    deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
                    environment="DEVELOPMENT",
                    lifecycle_status="ACTIVE",
                )
            )
            db.commit()

        with pytest.raises(module.IntegratedBootstrapStop) as exc_info:
            module._execute(
                _args(module, tenant_a, deployment_b),
                session_factory=lambda: Session(engine),
                secret_store=_store(),
                client=client,
                owner_password=SecretStr("o" * 32),
            )

        assert exc_info.value.code == "TARGET_IDENTITY_MISMATCH"
        assert client.calls == []
    finally:
        with Session(engine) as db:
            db.execute(delete(Deployment).where(Deployment.deployment_id == deployment_b))
            db.execute(delete(Tenant).where(Tenant.tenant_id.in_((tenant_a, tenant_b))))
            db.commit()
        engine.dispose()


def test_other_tenant_active_dataset_service_secret_blocks_workspace_adoption() -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    target_tenant_id = uuid.uuid4()
    other_tenant_id = uuid.uuid4()
    deployment_id = uuid.uuid4()
    client = _Client("shared-remote-token-must-not-be-adopted")
    try:
        with Session(engine) as db:
            db.add_all(
                [
                    Tenant(tenant_id=target_tenant_id, name="Target", status="ACTIVE"),
                    Tenant(tenant_id=other_tenant_id, name="Other", status="ACTIVE"),
                ]
            )
            db.flush()
            db.add(
                Deployment(
                    deployment_id=deployment_id,
                    tenant_id=target_tenant_id,
                    deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
                    environment="DEVELOPMENT",
                    lifecycle_status="ACTIVE",
                )
            )
            _store().store(
                db,
                other_tenant_id,
                "DIFY_DATASET_SERVICE_TOKEN",
                "other-tenant-product-token",
            )
            db.commit()

        with pytest.raises(module.IntegratedBootstrapStop) as exc_info:
            module._execute(
                _args(module, target_tenant_id, deployment_id),
                session_factory=lambda: Session(engine),
                secret_store=_store(),
                client=client,
                owner_password=SecretStr("o" * 32),
            )

        assert exc_info.value.code == "DIFY_WORKSPACE_TENANT_OWNERSHIP_AMBIGUOUS"
        assert client.calls == ["owner-state"]
    finally:
        with Session(engine) as db:
            db.execute(delete(Event).where(Event.tenant_id == target_tenant_id))
            db.execute(
                delete(secret_records).where(
                    secret_records.c.tenant_id.in_((target_tenant_id, other_tenant_id))
                )
            )
            db.execute(delete(Deployment).where(Deployment.deployment_id == deployment_id))
            db.execute(
                delete(Tenant).where(
                    Tenant.tenant_id.in_((target_tenant_id, other_tenant_id))
                )
            )
            db.commit()
        engine.dispose()


@pytest.mark.parametrize(
    ("binding_kind", "status"),
    [
        ("KNOWLEDGE", "PROVISIONING"),
        ("KNOWLEDGE", "ACTIVE"),
        ("ANSWER", "PROVISIONING"),
        ("ANSWER", "ACTIVE"),
    ],
)
def test_other_tenant_nonterminal_dify_binding_blocks_workspace_adoption(
    binding_kind: str,
    status: str,
) -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    target_tenant_id = uuid.uuid4()
    other_tenant_id = uuid.uuid4()
    deployment_id = uuid.uuid4()
    knowledge_base_id = uuid.uuid4()
    client = _Client("shared-remote-token-must-not-be-adopted")
    try:
        with Session(engine) as db:
            db.add_all(
                [
                    Tenant(tenant_id=target_tenant_id, name="Target", status="ACTIVE"),
                    Tenant(tenant_id=other_tenant_id, name="Other", status="ACTIVE"),
                ]
            )
            db.flush()
            db.add(
                Deployment(
                    deployment_id=deployment_id,
                    tenant_id=target_tenant_id,
                    deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
                    environment="DEVELOPMENT",
                    lifecycle_status="ACTIVE",
                )
            )
            credential_ref = None
            if status == "ACTIVE":
                credential_type = (
                    "DIFY_DATASET_SERVICE_TOKEN"
                    if binding_kind == "KNOWLEDGE"
                    else "DIFY_ANSWER_APP_SERVICE_TOKEN"
                )
                credential_ref = _store().store(
                    db,
                    other_tenant_id,
                    credential_type,
                    "other-binding-credential",
                )
                if binding_kind == "KNOWLEDGE":
                    db.execute(
                        update(secret_records)
                        .where(secret_records.c.secret_id == credential_ref)
                        .values(status="RETIRED")
                    )
            if binding_kind == "KNOWLEDGE":
                db.add(
                    KnowledgeBase(
                        knowledge_base_id=knowledge_base_id,
                        tenant_id=other_tenant_id,
                        name=f"Other {status} knowledge",
                        status="ACTIVE",
                    )
                )
                db.flush()
                db.add(
                    KnowledgeRuntimeBinding(
                        tenant_id=other_tenant_id,
                        knowledge_base_id=knowledge_base_id,
                        runtime_type="DIFY",
                        runtime_generation_id=f"other-{status.lower()}",
                        runtime_dataset_id=(
                            f"dataset-{status.lower()}" if status == "ACTIVE" else None
                        ),
                        credential_ref=credential_ref,
                        status=status,
                        last_validated_at=(
                            datetime.now(timezone.utc) if status == "ACTIVE" else None
                        ),
                    )
                )
            else:
                db.add(
                    AnswerRuntimeBinding(
                        tenant_id=other_tenant_id,
                        runtime_type="DIFY",
                        runtime_generation_id=f"other-{status.lower()}",
                        runtime_app_id=(f"app-{status.lower()}" if status == "ACTIVE" else None),
                        runtime_workflow_id=(
                            f"workflow-{status.lower()}" if status == "ACTIVE" else None
                        ),
                        credential_ref=credential_ref,
                        status=status,
                        last_validated_at=(
                            datetime.now(timezone.utc) if status == "ACTIVE" else None
                        ),
                    )
                )
            db.commit()

        with pytest.raises(module.IntegratedBootstrapStop) as exc_info:
            module._execute(
                _args(module, target_tenant_id, deployment_id),
                session_factory=lambda: Session(engine),
                secret_store=_store(),
                client=client,
                owner_password=SecretStr("o" * 32),
            )

        assert exc_info.value.code == "DIFY_WORKSPACE_TENANT_OWNERSHIP_AMBIGUOUS"
        assert client.calls == ["owner-state"]
    finally:
        with Session(engine) as db:
            db.execute(
                delete(AnswerRuntimeBinding).where(
                    AnswerRuntimeBinding.tenant_id == other_tenant_id
                )
            )
            db.execute(
                delete(KnowledgeRuntimeBinding).where(
                    KnowledgeRuntimeBinding.tenant_id == other_tenant_id
                )
            )
            db.execute(
                delete(KnowledgeBase).where(KnowledgeBase.tenant_id == other_tenant_id)
            )
            db.execute(
                delete(secret_records).where(
                    secret_records.c.tenant_id.in_((target_tenant_id, other_tenant_id))
                )
            )
            db.execute(delete(Deployment).where(Deployment.deployment_id == deployment_id))
            db.execute(
                delete(Tenant).where(
                    Tenant.tenant_id.in_((target_tenant_id, other_tenant_id))
                )
            )
            db.commit()
        engine.dispose()


def test_other_tenant_terminal_dify_bindings_do_not_claim_workspace() -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    target_tenant_id = uuid.uuid4()
    other_tenant_id = uuid.uuid4()
    deployment_id = uuid.uuid4()
    knowledge_base_id = uuid.uuid4()
    client = _Client("adoptable-remote-token")
    try:
        with Session(engine) as db:
            db.add_all(
                [
                    Tenant(tenant_id=target_tenant_id, name="Target", status="ACTIVE"),
                    Tenant(tenant_id=other_tenant_id, name="Historical", status="ACTIVE"),
                ]
            )
            db.flush()
            db.add_all(
                [
                    Deployment(
                        deployment_id=deployment_id,
                        tenant_id=target_tenant_id,
                        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
                        environment="DEVELOPMENT",
                        lifecycle_status="ACTIVE",
                    ),
                    KnowledgeBase(
                        knowledge_base_id=knowledge_base_id,
                        tenant_id=other_tenant_id,
                        name="Historical knowledge",
                        status="ACTIVE",
                    ),
                ]
            )
            db.flush()
            db.add_all(
                [
                    KnowledgeRuntimeBinding(
                        tenant_id=other_tenant_id,
                        knowledge_base_id=knowledge_base_id,
                        runtime_type="DIFY",
                        runtime_generation_id="historical-failed",
                        status="FAILED",
                        last_error="PROVISIONING_FAILED",
                    ),
                    AnswerRuntimeBinding(
                        tenant_id=other_tenant_id,
                        runtime_type="DIFY",
                        runtime_generation_id="historical-retired",
                        status="RETIRED",
                    ),
                ]
            )
            db.commit()

        receipt = module._execute(
            _args(module, target_tenant_id, deployment_id),
            session_factory=lambda: Session(engine),
            secret_store=_store(),
            client=client,
            owner_password=SecretStr("o" * 32),
        )

        assert receipt["service_credential"] == "RECONCILED"
        assert client.calls.count("remote-inventory") == 1
    finally:
        with Session(engine) as db:
            db.execute(delete(Event).where(Event.tenant_id == target_tenant_id))
            db.execute(
                delete(AnswerRuntimeBinding).where(
                    AnswerRuntimeBinding.tenant_id == other_tenant_id
                )
            )
            db.execute(
                delete(KnowledgeRuntimeBinding).where(
                    KnowledgeRuntimeBinding.tenant_id == other_tenant_id
                )
            )
            db.execute(
                delete(KnowledgeBase).where(KnowledgeBase.tenant_id == other_tenant_id)
            )
            db.execute(
                delete(secret_records).where(
                    secret_records.c.tenant_id.in_((target_tenant_id, other_tenant_id))
                )
            )
            db.execute(delete(Deployment).where(Deployment.deployment_id == deployment_id))
            db.execute(
                delete(Tenant).where(
                    Tenant.tenant_id.in_((target_tenant_id, other_tenant_id))
                )
            )
            db.commit()
        engine.dispose()


def test_global_advisory_lock_allows_only_one_target_to_claim_workspace() -> None:
    module = _load_script()
    engine = create_engine(_database_url(), pool_pre_ping=True)
    tenant_ids = (uuid.uuid4(), uuid.uuid4())
    deployment_ids = (uuid.uuid4(), uuid.uuid4())
    clients = (_Client("single-workspace-token"), _Client("single-workspace-token"))
    try:
        with Session(engine) as db:
            db.add_all(
                [
                    Tenant(tenant_id=tenant_id, name=f"Concurrent {index}", status="ACTIVE")
                    for index, tenant_id in enumerate(tenant_ids)
                ]
            )
            db.flush()
            db.add_all(
                [
                    Deployment(
                        deployment_id=deployment_id,
                        tenant_id=tenant_id,
                        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
                        environment="DEVELOPMENT",
                        lifecycle_status="ACTIVE",
                    )
                    for tenant_id, deployment_id in zip(tenant_ids, deployment_ids, strict=True)
                ]
            )
            db.commit()

        def run(index: int) -> tuple[str, str]:
            try:
                result = module._execute(
                    _args(module, tenant_ids[index], deployment_ids[index]),
                    session_factory=lambda: Session(engine),
                    secret_store=_store(),
                    client=clients[index],
                    owner_password=SecretStr("o" * 32),
                )
            except module.IntegratedBootstrapStop as exc:
                return ("STOP", exc.code)
            return ("PASS", str(result["service_credential"]))

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = tuple(executor.map(run, range(2)))

        assert sum(result[0] == "PASS" for result in results) == 1
        assert results.count(("STOP", "DIFY_WORKSPACE_TENANT_OWNERSHIP_AMBIGUOUS")) == 1
        with Session(engine) as db:
            rows = tuple(
                db.execute(
                    select(
                        secret_records.c.tenant_id,
                        secret_records.c.secret_id,
                    ).where(
                        secret_records.c.secret_type == "DIFY_DATASET_SERVICE_TOKEN",
                        secret_records.c.status == "ACTIVE",
                    )
                ).all()
            )
        assert len(rows) == 1
    finally:
        with Session(engine) as db:
            db.execute(delete(Event).where(Event.tenant_id.in_(tenant_ids)))
            db.execute(delete(secret_records).where(secret_records.c.tenant_id.in_(tenant_ids)))
            db.execute(delete(Deployment).where(Deployment.tenant_id.in_(tenant_ids)))
            db.execute(delete(Tenant).where(Tenant.tenant_id.in_(tenant_ids)))
            db.commit()
        engine.dispose()
