from __future__ import annotations

import importlib.util
import os
import pathlib
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import ModuleType, SimpleNamespace

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.models import AnswerRuntimeBinding, Deployment, Event, Tenant, secret_records
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore


def _load_script() -> ModuleType:
    path = pathlib.Path(__file__).parents[1] / "scripts" / "provision-dify-answer-runtime.py"
    spec = importlib.util.spec_from_file_location("dify_answer_runtime_reconcile_db", path)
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


ENGINE = create_engine(_database_url(), pool_pre_ping=True)
FACTORY = sessionmaker(ENGINE, expire_on_commit=False)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


def _store() -> LocalEncryptedSecretStore:
    return LocalEncryptedSecretStore(
        EnvironmentMasterKeyProvider(
            {
                "SECRETSTORE_MASTER_KEY": "BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc",
                "SECRETSTORE_KEY_VERSION": "v1",
            }
        )
    )


def _seed_authority() -> tuple[uuid.UUID, uuid.UUID]:
    tenant_id = uuid.uuid4()
    deployment_id = uuid.uuid4()
    with FACTORY() as db:
        db.add(Tenant(tenant_id=tenant_id, name="Answer reconcile", status="ACTIVE"))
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
        db.flush()
        store = _store()
        store.store(db, tenant_id, "DIFY_DATASET_SERVICE_TOKEN", "dataset-service-token")
        # The reconcile path now parses the stored envelope, so seed a structurally valid one.
        from pydantic import SecretStr

        from app.model_provider_configuration import (
            ModelProviderConfigurationInput,
            build_provider_envelope,
        )

        store.store(
            db,
            tenant_id,
            "DIFY_MODEL_PROVIDER_CREDENTIAL",
            build_provider_envelope(
                ModelProviderConfigurationInput(
                    base_url="https://model.example.invalid/v1",
                    model_name="ai-box",
                    context_size=200_000,
                    max_output_tokens=4096,
                    api_key=SecretStr("provider-secret-sentinel"),
                )
            ),
        )
        db.add(
            Event(
                event_type="model_provider.configuration.succeeded",
                tenant_id=tenant_id,
                deployment_id=deployment_id,
                actor_type="SYSTEM",
                source="model-provider-admin-worker",
                payload={"action": "APPLY", "result": "SUCCEEDED"},
            )
        )
        db.commit()
    return tenant_id, deployment_id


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
            "http://api:5001",
            "--dsl-path",
            str(pathlib.Path(__file__)),
        ]
    )


def _plan_once(module: ModuleType, tenant_id: uuid.UUID, deployment_id: uuid.UUID, digest: str):
    with FACTORY() as db:
        plan = module._plan_product_state(
            db,
            args=_args(module, tenant_id, deployment_id),
            semantic_digest=digest,
        )
        if plan.mode == "START":
            db.commit()
        else:
            db.rollback()
        return plan.mode, plan.candidate.binding_id if plan.candidate else None, (
            plan.candidate.generation_id if plan.candidate else None
        )


def test_fresh_authorization_and_rerun_reuse_the_same_product_generation() -> None:
    module = _load_script()
    tenant_id, deployment_id = _seed_authority()
    digest = "a" * 64

    first = _plan_once(module, tenant_id, deployment_id, digest)
    second = _plan_once(module, tenant_id, deployment_id, digest)

    assert first[0] == "START"
    assert second[0] == "RESUME"
    assert first[1:] == second[1:]
    with FACTORY() as db:
        bindings = tuple(db.scalars(select(AnswerRuntimeBinding)).all())
        events = tuple(
            db.scalars(
                select(Event).where(
                    Event.event_type == "runtime.answer.generation.authorized"
                )
            ).all()
        )
        assert len(bindings) == 1
        assert len(events) == 1
        assert events[0].resource_id == str(bindings[0].binding_id)
        assert events[0].payload["semantic_digest"] == digest


def test_active_generation_digest_reads_exact_authorization_event() -> None:
    module = _load_script()
    tenant_id, deployment_id = _seed_authority()
    args = _args(module, tenant_id, deployment_id)
    digest = "b" * 64
    with FACTORY() as db:
        credential_ref = _store().store(
            db, tenant_id, "DIFY_ANSWER_APP_SERVICE_TOKEN", "old-answer-token"
        )
        binding = module.AnswerRuntimeBindingService.begin(
            db, tenant_id=tenant_id, runtime_type="DIFY"
        )
        db.add(
            module._authorization_event(
                args=args,
                binding_id=binding.binding_id,
                generation_id=binding.runtime_generation_id,
                semantic_digest=digest,
            )
        )
        module.AnswerRuntimeBindingService.activate(
            db,
            tenant_id=tenant_id,
            binding_id=binding.binding_id,
            runtime_app_id="existing-runtime-app",
            runtime_workflow_id="existing-runtime-workflow",
            credential_ref=credential_ref,
            validated_at=module._validated_at(),
        )
        binding_id = binding.binding_id
        db.commit()

    with FACTORY() as db:
        assert module._active_generation_semantic_digest(
            db, args=args, active_binding_id=binding_id
        ) == digest


def test_rerun_rejects_rendered_dsl_drift_without_new_generation() -> None:
    module = _load_script()
    tenant_id, deployment_id = _seed_authority()
    _plan_once(module, tenant_id, deployment_id, "a" * 64)

    with pytest.raises(module.ProvisioningStop, match="ANSWER_RUNTIME_RENDERED_DSL_DRIFT"):
        _plan_once(module, tenant_id, deployment_id, "b" * 64)

    with FACTORY() as db:
        assert len(tuple(db.scalars(select(AnswerRuntimeBinding)).all())) == 1


def test_same_target_concurrency_converges_to_one_candidate_generation() -> None:
    module = _load_script()
    tenant_id, deployment_id = _seed_authority()
    digest = "c" * 64

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = tuple(
            pool.map(
                lambda _index: _plan_once(module, tenant_id, deployment_id, digest),
                range(2),
            )
        )

    assert {result[0] for result in results} == {"START", "RESUME"}
    assert len({result[1:] for result in results}) == 1
    with FACTORY() as db:
        assert len(tuple(db.scalars(select(AnswerRuntimeBinding)).all())) == 1


def test_cross_tenant_dify_workspace_ownership_fails_before_answer_mutation() -> None:
    module = _load_script()
    tenant_id, deployment_id = _seed_authority()
    other_tenant = uuid.uuid4()
    with FACTORY() as db:
        db.add(Tenant(tenant_id=other_tenant, name="Other", status="ACTIVE"))
        db.flush()
        _store().store(db, other_tenant, "DIFY_DATASET_SERVICE_TOKEN", "other-token")
        db.commit()

    with pytest.raises(
        module.ProvisioningStop,
        match="DIFY_WORKSPACE_TENANT_OWNERSHIP_AMBIGUOUS",
    ):
        _plan_once(module, tenant_id, deployment_id, "d" * 64)

    with FACTORY() as db:
        assert len(tuple(db.scalars(select(AnswerRuntimeBinding)).all())) == 0


def test_fresh_then_healthy_rerun_has_one_generation_and_no_second_remote_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    tenant_id, deployment_id = _seed_authority()
    store = _store()
    calls: list[tuple[str, object]] = []

    class Client:
        def login(self, *_args: object) -> None:
            calls.append(("login", None))

        def render_for_configured_model(self, content: str, *, provider_configuration=None):
            return SimpleNamespace(
                content=content,
                semantic_digest="e" * 64,
            )

        def reconcile_rendered(self, _rendered: object, *, generation_id: str, expected_token=None):
            assert expected_token is None
            calls.append(("reconcile", generation_id))
            return module.DifyProvisionedAnswerRuntime(
                runtime_app_id=str(uuid.uuid4()),
                runtime_workflow_id=str(uuid.uuid4()),
                runtime_app_key_id=str(uuid.uuid4()),
                api_token=SecretStr("app-database-reconcile-token"),
                logical_name="aibox-answer",
                semantic_digest="e" * 64,
            )

        def find_app_key_by_token(self, _app_id: str, token: SecretStr) -> str:
            assert token == SecretStr("app-database-reconcile-token")
            calls.append(("validate-key", None))
            return str(uuid.uuid4())

        def revoke_exact_app_key(self, *_args: object) -> None:
            raise AssertionError("healthy runtime must not revoke")

    client = Client()
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "x" * 48)
    monkeypatch.setattr(module, "get_session_factory", lambda: FACTORY)
    monkeypatch.setattr(module, "DifyAnswerRuntimeBootstrapClient", lambda **_kwargs: client)
    monkeypatch.setattr(module, "EnvironmentMasterKeyProvider", lambda: object())
    monkeypatch.setattr(module, "LocalEncryptedSecretStore", lambda _provider: store)
    monkeypatch.setattr(module, "_validate_answer_runtime", lambda **_kwargs: None)
    args = _args(module, tenant_id, deployment_id)

    assert module._reconcile(args) == module._pass_receipt()
    assert module._reconcile(args) == module._pass_receipt()

    with FACTORY() as db:
        rows = tuple(db.scalars(select(AnswerRuntimeBinding)).all())
        events = tuple(
            db.scalars(
                select(Event).where(Event.event_type == "runtime.answer.generation.authorized")
            ).all()
        )
        assert len(rows) == 1
        assert rows[0].status == "ACTIVE"
        assert rows[0].credential_ref is not None
        assert len(events) == 1
    assert [name for name, _value in calls].count("reconcile") == 1
    assert [name for name, _value in calls].count("validate-key") == 1


def _prepared_candidate(module: ModuleType, monkeypatch: pytest.MonkeyPatch):
    tenant_id, deployment_id = _seed_authority()
    args = _args(module, tenant_id, deployment_id)
    digest = "f" * 64
    monkeypatch.setattr(module, "get_session_factory", lambda: FACTORY)
    with FACTORY() as db:
        plan = module._plan_product_state(db, args=args, semantic_digest=digest)
        db.commit()
    assert plan.candidate is not None
    credential_ref = module._commit_candidate_credential(
        args=args,
        candidate=plan.candidate,
        semantic_digest=digest,
        api_token=SecretStr("app-activation-token"),
        secret_store=_store(),
    )
    candidate = module._Candidate(
        binding_id=plan.candidate.binding_id,
        generation_id=plan.candidate.generation_id,
        credential_ref=credential_ref,
    )
    provisioned = module.DifyProvisionedAnswerRuntime(
        runtime_app_id=str(uuid.uuid4()),
        runtime_workflow_id=str(uuid.uuid4()),
        runtime_app_key_id=str(uuid.uuid4()),
        api_token=SecretStr("app-activation-token"),
        logical_name="aibox-answer",
        semantic_digest=digest,
    )
    return args, candidate, provisioned, digest


def test_activation_commit_ack_loss_accepts_only_exact_active_readback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    args, candidate, provisioned, digest = _prepared_candidate(module, monkeypatch)
    original_activate = module.AnswerRuntimeBindingService.activate

    def commit_then_raise(db: Session, **kwargs: object) -> None:
        original_activate(db, **kwargs)
        db.commit()
        raise RuntimeError("synthetic acknowledgement loss")

    monkeypatch.setattr(module.AnswerRuntimeBindingService, "activate", commit_then_raise)

    assert module._activate_candidate(
        args=args,
        candidate=candidate,
        semantic_digest=digest,
        provisioned=provisioned,
    ) == "ACK_LOST"
    with FACTORY() as db:
        row = db.get(AnswerRuntimeBinding, candidate.binding_id)
        assert row is not None
        assert (
            row.status,
            row.runtime_generation_id,
            row.runtime_app_id,
            row.runtime_workflow_id,
            row.credential_ref,
        ) == (
            "ACTIVE",
            candidate.generation_id,
            provisioned.runtime_app_id,
            provisioned.runtime_workflow_id,
            candidate.credential_ref,
        )


def test_activation_precommit_failure_preserves_candidate_for_same_generation_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    args, candidate, provisioned, digest = _prepared_candidate(module, monkeypatch)
    monkeypatch.setattr(
        module.AnswerRuntimeBindingService,
        "activate",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("precommit")),
    )

    with pytest.raises(module.ProvisioningStop, match="ANSWER_RUNTIME_ACTIVATION_UNCONFIRMED"):
        module._activate_candidate(
            args=args,
            candidate=candidate,
            semantic_digest=digest,
            provisioned=provisioned,
        )
    with FACTORY() as db:
        row = db.get(AnswerRuntimeBinding, candidate.binding_id)
        assert row is not None
        assert row.status == "PROVISIONING"
        assert row.runtime_generation_id == candidate.generation_id
        assert row.credential_ref == candidate.credential_ref


def test_activation_uncertainty_rejects_generation_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    args, candidate, provisioned, digest = _prepared_candidate(module, monkeypatch)

    def drift_then_raise(db: Session, **_kwargs: object) -> None:
        row = db.get(AnswerRuntimeBinding, candidate.binding_id)
        assert row is not None
        row.runtime_generation_id = "0" * 32
        db.commit()
        raise RuntimeError("synthetic drift")

    monkeypatch.setattr(module.AnswerRuntimeBindingService, "activate", drift_then_raise)

    with pytest.raises(module.ProvisioningStop, match="ANSWER_RUNTIME_BINDING_DRIFT"):
        module._activate_candidate(
            args=args,
            candidate=candidate,
            semantic_digest=digest,
            provisioned=provisioned,
        )


def test_full_reconcile_execution_lock_serializes_remote_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    tenant_id, deployment_id = _seed_authority()
    args = _args(module, tenant_id, deployment_id)
    monkeypatch.setattr(module, "get_session_factory", lambda: FACTORY)
    guard = threading.Lock()
    active = 0
    maximum = 0

    def remote_work(_args: object) -> dict[str, object]:
        nonlocal active, maximum
        with guard:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.05)
        with guard:
            active -= 1
        return module._pass_receipt()

    monkeypatch.setattr(module, "_reconcile_locked", remote_work)
    with ThreadPoolExecutor(max_workers=2) as pool:
        receipts = tuple(pool.map(lambda _index: module._reconcile(args), range(2)))

    assert receipts == (module._pass_receipt(), module._pass_receipt())
    assert maximum == 1


def _seed_active_and_replacement(
    module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[object, uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID, str, str]:
    tenant_id, deployment_id = _seed_authority()
    args = _args(module, tenant_id, deployment_id)
    digest = "9" * 64
    store = _store()
    monkeypatch.setattr(module, "get_session_factory", lambda: FACTORY)

    with FACTORY() as db:
        old_ref = store.store(
            db,
            tenant_id,
            "DIFY_ANSWER_APP_SERVICE_TOKEN",
            "old-answer-token",
        )
        old_binding = module.AnswerRuntimeBindingService.begin(
            db,
            tenant_id=tenant_id,
            runtime_type="DIFY",
        )
        module.AnswerRuntimeBindingService.activate(
            db,
            tenant_id=tenant_id,
            binding_id=old_binding.binding_id,
            runtime_app_id="old-runtime-app",
            runtime_workflow_id="old-runtime-workflow",
            credential_ref=old_ref,
            validated_at=module._validated_at(),
        )
        old_binding_id = old_binding.binding_id
        db.commit()

    with FACTORY() as db:
        plan = module._plan_product_state(
            db,
            args=args,
            semantic_digest=digest,
            authorize_replacement=True,
        )
        assert plan.mode == "START_REPLACEMENT"
        assert plan.candidate is not None
        candidate = plan.candidate
        db.commit()

    candidate_ref = module._commit_candidate_credential(
        args=args,
        candidate=candidate,
        semantic_digest=digest,
        api_token=SecretStr("candidate-answer-token"),
        secret_store=store,
    )
    return (
        args,
        old_binding_id,
        old_ref,
        candidate.binding_id,
        candidate_ref,
        candidate.generation_id,
        digest,
    )


@pytest.mark.parametrize("old_remote_present", [True, False])
def test_replacement_restart_retires_old_product_credential(
    monkeypatch: pytest.MonkeyPatch,
    old_remote_present: bool,
) -> None:
    module = _load_script()
    (
        args,
        old_binding_id,
        old_ref,
        candidate_binding_id,
        candidate_ref,
        candidate_generation,
        digest,
    ) = _seed_active_and_replacement(module, monkeypatch)
    calls: list[tuple[str, object]] = []

    class Client:
        def login(self, *_args: object) -> None:
            calls.append(("login", None))

        def render_for_configured_model(self, content: str, *, provider_configuration=None):
            return SimpleNamespace(content=content, semantic_digest=digest)

        def find_app_key_by_token(self, app_id: str, token: SecretStr) -> str:
            assert app_id == "old-runtime-app"
            assert token == SecretStr("old-answer-token")
            calls.append(("find-old-key", app_id))
            if not old_remote_present:
                raise module.DifyAnswerRuntimeBootstrapError(
                    module.DifyAnswerRuntimeBootstrapErrorCode.NOT_FOUND
                )
            return "old-runtime-key"

        def reconcile_rendered(
            self,
            _rendered: object,
            *,
            generation_id: str,
            expected_token: SecretStr | None = None,
        ):
            assert generation_id == candidate_generation
            assert expected_token == SecretStr("candidate-answer-token")
            calls.append(("reconcile", generation_id))
            return module.DifyProvisionedAnswerRuntime(
                runtime_app_id="candidate-runtime-app",
                runtime_workflow_id="candidate-runtime-workflow",
                runtime_app_key_id="candidate-runtime-key",
                api_token=SecretStr("candidate-answer-token"),
                logical_name="aibox-answer",
                semantic_digest=digest,
            )

        def revoke_exact_app_key(
            self,
            app_id: str,
            key_id: str,
            token: SecretStr,
        ) -> None:
            assert (app_id, key_id, token) == (
                "old-runtime-app",
                "old-runtime-key",
                SecretStr("old-answer-token"),
            )
            calls.append(("revoke-old-key", key_id))

    client = Client()
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "x" * 48)
    monkeypatch.setattr(module, "DifyAnswerRuntimeBootstrapClient", lambda **_kwargs: client)
    monkeypatch.setattr(module, "EnvironmentMasterKeyProvider", lambda: object())
    monkeypatch.setattr(module, "LocalEncryptedSecretStore", lambda _provider: _store())
    monkeypatch.setattr(module, "_validate_answer_runtime", lambda **_kwargs: None)

    assert module._reconcile_locked(args) == module._pass_receipt()

    with FACTORY() as db:
        rows = tuple(
            db.scalars(
                select(AnswerRuntimeBinding).order_by(AnswerRuntimeBinding.created_at)
            ).all()
        )
        statuses = dict(
            db.execute(
                select(secret_records.c.secret_id, secret_records.c.status).where(
                    secret_records.c.secret_id.in_((old_ref, candidate_ref))
                )
            ).all()
        )
    assert len(rows) == 2
    assert next(row for row in rows if row.binding_id == old_binding_id).status == "RETIRED"
    candidate_row = next(row for row in rows if row.binding_id == candidate_binding_id)
    assert candidate_row.status == "ACTIVE"
    assert candidate_row.runtime_generation_id == candidate_generation
    assert statuses == {old_ref: "RETIRED", candidate_ref: "ACTIVE"}
    assert [name for name, _value in calls].count("reconcile") == 1
    assert [name for name, _value in calls].count("revoke-old-key") == (
        1 if old_remote_present else 0
    )


def test_replacement_restart_retirement_failure_remains_visible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    (
        args,
        old_binding_id,
        old_ref,
        candidate_binding_id,
        candidate_ref,
        candidate_generation,
        digest,
    ) = _seed_active_and_replacement(module, monkeypatch)
    calls: list[str] = []

    class Client:
        def login(self, *_args: object) -> None:
            return None

        def render_for_configured_model(self, content: str, *, provider_configuration=None):
            return SimpleNamespace(content=content, semantic_digest=digest)

        def find_app_key_by_token(self, _app_id: str, _token: SecretStr) -> str:
            return "old-runtime-key"

        def reconcile_rendered(
            self,
            _rendered: object,
            *,
            generation_id: str,
            expected_token: SecretStr | None = None,
        ):
            assert generation_id == candidate_generation
            assert expected_token == SecretStr("candidate-answer-token")
            calls.append("reconcile")
            return module.DifyProvisionedAnswerRuntime(
                runtime_app_id="candidate-runtime-app",
                runtime_workflow_id="candidate-runtime-workflow",
                runtime_app_key_id="candidate-runtime-key",
                api_token=SecretStr("candidate-answer-token"),
                logical_name="aibox-answer",
                semantic_digest=digest,
            )

        def revoke_exact_app_key(self, *_args: object) -> None:
            calls.append("revoke")

    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "x" * 48)
    monkeypatch.setattr(module, "DifyAnswerRuntimeBootstrapClient", lambda **_kwargs: Client())
    monkeypatch.setattr(module, "EnvironmentMasterKeyProvider", lambda: object())
    monkeypatch.setattr(module, "LocalEncryptedSecretStore", lambda _provider: _store())
    monkeypatch.setattr(module, "_validate_answer_runtime", lambda **_kwargs: None)
    monkeypatch.setattr(module, "_retire_replaced_product_credential", lambda **_kwargs: False)

    with pytest.raises(
        module.ProvisioningStop,
        match="ANSWER_RUNTIME_POST_ACTIVATION_RETIREMENT_INCOMPLETE",
    ):
        module._reconcile_locked(args)

    with FACTORY() as db:
        rows = tuple(db.scalars(select(AnswerRuntimeBinding)).all())
        statuses = dict(
            db.execute(
                select(secret_records.c.secret_id, secret_records.c.status).where(
                    secret_records.c.secret_id.in_((old_ref, candidate_ref))
                )
            ).all()
        )
    assert len(rows) == 2
    assert next(row for row in rows if row.binding_id == old_binding_id).status == "RETIRED"
    assert next(row for row in rows if row.binding_id == candidate_binding_id).status == "ACTIVE"
    assert statuses == {old_ref: "ACTIVE", candidate_ref: "ACTIVE"}
    assert calls == ["reconcile", "revoke"]
