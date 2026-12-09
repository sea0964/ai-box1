from __future__ import annotations

import importlib.util
import os
import pathlib
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from argparse import Namespace
from types import SimpleNamespace
from types import ModuleType

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.answer_contract import AnswerWorkflowModelOutputInvalid
from app.models import AnswerRuntimeBinding, Tenant, secret_records
from app.model_provider_configuration import ModelProviderConfigurationInput, build_provider_envelope


@pytest.mark.parametrize("profile", ["STRICT", "MIMO_OFFICIAL_THINKING_DISABLED"])
def test_active_provider_loader_reads_profile_from_same_envelope(profile: str, monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script()
    tenant_id, secret_id = uuid.uuid4(), uuid.uuid4()
    configuration = ModelProviderConfigurationInput(
        base_url="https://example.invalid/v1", model_name="ai-box",
        endpoint_model_name="mimo/mimo-v2.5", context_size=8192,
        max_output_tokens=1024, api_key=SecretStr("test-only"), runtime_profile=profile,
    )
    monkeypatch.setattr(module, "_require_workspace_and_model_authority", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_active_secret_refs", lambda *_args, **_kwargs: (secret_id,))
    def read(_db: object, tenant: uuid.UUID, ref: uuid.UUID) -> str:
        assert (tenant, ref) == (tenant_id, secret_id)
        return build_provider_envelope(configuration)
    loaded = module._load_active_provider_configuration(object(), tenant_id=tenant_id,
                                                       secret_store=SimpleNamespace(read=read))
    assert loaded == configuration


@pytest.mark.parametrize("refs", [(), (uuid.uuid4(), uuid.uuid4())])
def test_active_provider_loader_rejects_missing_or_ambiguous_custody(refs: tuple, monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script()
    monkeypatch.setattr(module, "_require_workspace_and_model_authority", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_active_secret_refs", lambda *_args, **_kwargs: refs)
    with pytest.raises(module.ProvisioningStop, match="MODEL_PROVIDER_CONFIGURATION_REQUIRED"):
        module._load_active_provider_configuration(object(), tenant_id=uuid.uuid4(), secret_store=object())


def _load_script() -> ModuleType:
    path = pathlib.Path(__file__).parents[1] / "scripts" / "provision-dify-answer-runtime.py"
    spec = importlib.util.spec_from_file_location("provision_dify_answer_runtime", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_target_preflight_requires_exact_active_dedicated_deployment() -> None:
    module = _load_script()
    tenant_id = uuid.uuid4()
    deployment_id = uuid.uuid4()
    tenant = SimpleNamespace(tenant_id=tenant_id, status="ACTIVE")
    deployment = SimpleNamespace(
        tenant_id=tenant_id,
        deployment_id=deployment_id,
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        environment="DEVELOPMENT",
        lifecycle_status="ACTIVE",
    )

    class PreflightSession:
        def __init__(self, scalar_values: list[object]) -> None:
            self.scalar_values = scalar_values

        def scalar(self, _statement: object) -> object:
            return self.scalar_values.pop(0)

        def rollback(self) -> None:
            return None

    db = PreflightSession([tenant, deployment])

    module._preflight_target(
        db,
        tenant_id=tenant_id,
        deployment_id=deployment_id,
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        environment="DEVELOPMENT",
    )

    with pytest.raises(module.ProvisioningStop, match="TARGET_IDENTITY_MISMATCH"):
        module._preflight_target(
            PreflightSession([tenant, None]),
            tenant_id=tenant_id,
            deployment_id=uuid.uuid4(),
            deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
            environment="DEVELOPMENT",
        )


def test_closed_receipt_has_no_runtime_ids_or_secrets() -> None:
    module = _load_script()

    receipt = module._pass_receipt()

    assert receipt == {
        "format": "AI_BOX_DIFY_ANSWER_PROVISION_RESULT",
        "version": 1,
        "status": "PASS",
        "runtime": "DIFY",
        "runtime_version": "1.17.0",
        "binding_status": "ACTIVE",
        "direct_validation": "PASS",
    }
    serialized = module._serialize_receipt(receipt)
    assert "app-" not in serialized
    assert "token" not in serialized.lower()
    assert "tenant_id" not in serialized
    assert "deployment_id" not in serialized


def test_direct_probe_requires_exact_product_output_contract() -> None:
    module = _load_script()
    canary = "AIBOX-ANSWER-RUNTIME-PROBE-7F3A"

    module._validate_direct_output(
        {
            "answer_text": f"驗證碼是 {canary}。",
            "used_evidence_ids": ["E1"],
            "insufficient_evidence": False,
            "reviewed_evidence_ids": ["E1"],
            "conflicting_evidence_ids": [], "limited_evidence_ids": [],
        },
        expected_canary=canary,
    )
    for invalid in (
        {
            "answer_text": "測試",
            "used_evidence_ids": ["E2"],
            "insufficient_evidence": False,
            "reviewed_evidence_ids": ["E2"],
            "conflicting_evidence_ids": [], "limited_evidence_ids": [],
        },
        {
            "answer_text": "測試",
            "used_evidence_ids": ["E1"],
            "insufficient_evidence": True,
            "reviewed_evidence_ids": ["E1"],
            "conflicting_evidence_ids": [], "limited_evidence_ids": [],
        },
        {
            "answer_text": "沒有使用測試證據。",
            "used_evidence_ids": ["E1"],
            "insufficient_evidence": False,
            "reviewed_evidence_ids": ["E1"],
            "conflicting_evidence_ids": [], "limited_evidence_ids": [],
        },
    ):
        with pytest.raises(module.ProvisioningStop, match="DIRECT_VALIDATION_FAILED"):
            module._validate_direct_output(invalid, expected_canary=canary)


def test_activation_timestamp_is_timezone_aware() -> None:
    module = _load_script()

    value = module._validated_at()

    assert isinstance(value, datetime)
    assert value.tzinfo is not None
    assert value.utcoffset() == timezone.utc.utcoffset(value)


@pytest.mark.parametrize("change", [
    {"reviewed_evidence_ids": ["E1", "E2"]},
    {"conflicting_evidence_ids": ["E1"]},
    {"limited_evidence_ids": ["E1"]},
])
def test_direct_v2_canary_rejects_extra_review_or_adverse_classification(change: dict) -> None:
    module = _load_script()
    canary = "AIBOX-ANSWER-RUNTIME-PROBE-7F3A"
    output = {
        "answer_text": f"產品代號是 {canary}。",
        "used_evidence_ids": ["E1"], "insufficient_evidence": False,
        "reviewed_evidence_ids": ["E1"],
        "conflicting_evidence_ids": [], "limited_evidence_ids": [],
        **change,
    }
    with pytest.raises(module.ProvisioningStop, match="DIRECT_VALIDATION_FAILED"):
        module._validate_direct_output(output, expected_canary=canary)


def test_model_provider_failure_happens_before_binding_or_secret_write(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    tenant_id = uuid.uuid4()
    deployment_id = uuid.uuid4()
    tenant = SimpleNamespace(tenant_id=tenant_id, status="ACTIVE")
    deployment = SimpleNamespace(
        tenant_id=tenant_id,
        deployment_id=deployment_id,
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        environment="DEVELOPMENT",
        lifecycle_status="ACTIVE",
    )

    class Session:
        def __init__(self) -> None:
            self.values = [tenant, deployment, 0, 0, None]

        def scalar(self, _statement: object) -> object:
            return self.values.pop(0)

        def rollback(self) -> None:
            return None

    @contextmanager
    def session_context():
        yield Session()

    class Factory:
        def __call__(self):
            return session_context()

    class Client:
        def login(self, *_args: object) -> None:
            return None

        def render_for_configured_model(self, _dsl: str) -> None:
            raise module.DifyAnswerRuntimeBootstrapError(
                module.DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED
            )

    dsl = tmp_path / "answer.yml"
    dsl.write_text("safe fixture", encoding="utf-8")
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "not-logged")
    monkeypatch.setattr(module, "get_session_factory", lambda: Factory())
    def missing_provider(*_args: object, **_kwargs: object) -> None:
        module._stop("MODEL_PROVIDER_CONFIGURATION_REQUIRED")
    monkeypatch.setattr(module, "_load_active_provider_configuration", missing_provider)
    monkeypatch.setattr(module, "DifyAnswerRuntimeBootstrapClient", lambda **_kwargs: Client())
    monkeypatch.setattr(
        module.AnswerRuntimeBindingService,
        "begin",
        lambda *_args, **_kwargs: pytest.fail("binding write must not begin"),
    )

    with pytest.raises(module.ProvisioningStop, match="MODEL_PROVIDER_CONFIGURATION_REQUIRED"):
        module._provision(
            Namespace(
                tenant_id=tenant_id,
                deployment_id=deployment_id,
                deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
                environment="DEVELOPMENT",
                runtime="DIFY",
                runtime_version="1.17.0",
                runtime_base_url="http://runtime.internal",
                dsl_path=dsl,
                timeout_seconds=20,
                validation_timeout_seconds=120,
            )
        )


def test_failure_accounting_is_observable_and_never_masks_as_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()

    class Session:
        def rollback(self) -> None:
            return None

    @contextmanager
    def session_context():
        yield Session()

    class Factory:
        def __call__(self):
            return session_context()

    monkeypatch.setattr(module, "get_session_factory", lambda: Factory())
    monkeypatch.setattr(
        module.AnswerRuntimeBindingService,
        "fail",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("db failure")),
    )

    assert (
        module._mark_failed(
            tenant_id=uuid.uuid4(),
            binding_id=uuid.uuid4(),
            failure_code=module.AnswerRuntimeBindingFailureCode.UNEXPECTED,
        )
        is False
    )
    with pytest.raises(
        module.ProvisioningStop,
        match="ANSWER_RUNTIME_FAILURE_ACCOUNTING_INCOMPLETE",
    ):
        module._require_failure_accounting(
            tenant_id=uuid.uuid4(),
            binding_id=uuid.uuid4(),
            failure_code=module.AnswerRuntimeBindingFailureCode.UNEXPECTED,
            primary_code="DIRECT_VALIDATION_FAILED",
        )


def test_failure_accounting_commit_failure_is_observable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()

    class Session:
        def commit(self) -> None:
            raise RuntimeError("commit failure")

        def rollback(self) -> None:
            return None

    @contextmanager
    def session_context():
        yield Session()

    class Factory:
        def __call__(self):
            return session_context()

    monkeypatch.setattr(module, "get_session_factory", lambda: Factory())
    monkeypatch.setattr(module.AnswerRuntimeBindingService, "fail", lambda *_args, **_kwargs: None)

    assert (
        module._mark_failed(
            tenant_id=uuid.uuid4(),
            binding_id=uuid.uuid4(),
            failure_code=module.AnswerRuntimeBindingFailureCode.UNEXPECTED,
        )
        is False
    )


def test_failed_candidate_revokes_exact_dify_key_before_product_accounting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    calls: list[str] = []

    class Client:
        def revoke_exact_app_key(self, *_args: object) -> None:
            calls.append("revoke")

    provisioned = module.DifyProvisionedAnswerRuntime(
        runtime_app_id=str(uuid.uuid4()),
        runtime_workflow_id=str(uuid.uuid4()),
        runtime_app_key_id=str(uuid.uuid4()),
        api_token=SecretStr("app-candidate"),
        logical_name="candidate",
        semantic_digest="a" * 64,
    )

    def account(**_kwargs: object) -> None:
        assert calls == ["revoke"]
        calls.append("account")

    monkeypatch.setattr(module, "_require_failure_accounting", account)

    module._fail_candidate_generation(
        client=Client(),
        provisioned=provisioned,
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        failure_code=module.AnswerRuntimeBindingFailureCode.VALIDATION_FAILED,
        credential_ref=uuid.uuid4(),
        primary_code="DIRECT_VALIDATION_FAILED",
    )

    assert calls == ["revoke", "account"]


def test_failed_candidate_revoke_uncertainty_keeps_product_state_observable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()

    class Client:
        def revoke_exact_app_key(self, *_args: object) -> None:
            raise module.DifyAnswerRuntimeBootstrapError(
                module.DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE
            )

    monkeypatch.setattr(
        module,
        "_require_failure_accounting",
        lambda **_kwargs: pytest.fail("Product state must remain observable"),
    )
    provisioned = module.DifyProvisionedAnswerRuntime(
        runtime_app_id=str(uuid.uuid4()),
        runtime_workflow_id=str(uuid.uuid4()),
        runtime_app_key_id=str(uuid.uuid4()),
        api_token=SecretStr("app-candidate"),
        logical_name="candidate",
        semantic_digest="a" * 64,
    )

    with pytest.raises(module.ProvisioningStop) as exc_info:
        module._fail_candidate_generation(
            client=Client(),
            provisioned=provisioned,
            tenant_id=uuid.uuid4(),
            binding_id=uuid.uuid4(),
            failure_code=module.AnswerRuntimeBindingFailureCode.VALIDATION_FAILED,
            credential_ref=uuid.uuid4(),
            primary_code="DIRECT_VALIDATION_FAILED",
        )

    assert exc_info.value.code == "ANSWER_RUNTIME_FAILURE_ACCOUNTING_INCOMPLETE"
    assert exc_info.value.primary_code == "DIRECT_VALIDATION_FAILED"


def test_missing_active_runtime_app_allows_replacement_without_manual_cleanup() -> None:
    module = _load_script()
    tenant_id = uuid.uuid4()
    binding_id = uuid.uuid4()
    credential_ref = uuid.uuid4()
    runtime_app_id = str(uuid.uuid4())
    binding = SimpleNamespace(
        binding_id=binding_id,
        runtime_app_id=runtime_app_id,
        runtime_workflow_id=str(uuid.uuid4()),
        credential_ref=credential_ref,
    )

    class ScalarResult:
        def all(self) -> list[object]:
            return [binding]

    class Session:
        def scalars(self, _statement: object) -> ScalarResult:
            return ScalarResult()

        def scalar(self, _statement: object) -> str:
            return "DIFY_ANSWER_APP_SERVICE_TOKEN"

        def rollback(self) -> None:
            return None

    class SecretStore:
        def read(self, *_args: object) -> str:
            return "app-stale-token"

    class Client:
        def find_app_key_by_token(self, *_args: object) -> str:
            raise module.DifyAnswerRuntimeBootstrapError(
                module.DifyAnswerRuntimeBootstrapErrorCode.NOT_FOUND
            )

    active = module._load_active_answer_credential(
        Session(),
        tenant_id=tenant_id,
        secret_store=SecretStore(),
        client=Client(),
    )

    assert active is not None
    assert active.binding_id == binding_id
    assert active.runtime_app_key_id is None


def test_existing_active_runtime_is_validated_without_replacement(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    tenant_id = uuid.uuid4()
    deployment_id = uuid.uuid4()
    runtime_workflow_id = str(uuid.uuid4())
    active = module._ActiveAnswerCredential(
        binding_id=uuid.uuid4(),
        runtime_app_id=str(uuid.uuid4()),
        runtime_workflow_id=runtime_workflow_id,
        credential_ref=uuid.uuid4(),
        remote_runtime_present=True,
        runtime_app_key_id=str(uuid.uuid4()),
        api_token=SecretStr("existing-app-token"),
    )
    calls: list[object] = []

    class Session:
        pass

    @contextmanager
    def session_context():
        yield Session()

    class Factory:
        def __call__(self):
            return session_context()

    class Client:
        def login(self, *_args: object) -> None:
            return None

        def render_for_configured_model(self, _dsl: str, *, provider_configuration: object) -> str:
            assert provider_configuration.runtime_profile == "MIMO_OFFICIAL_THINKING_DISABLED"
            return "rendered"

        def provision_rendered(self, *_args: object, **_kwargs: object) -> None:
            pytest.fail("a present active runtime must not be replaced")

        def revoke_exact_app_key(self, *_args: object) -> None:
            pytest.fail("an existing active runtime key must not be revoked")

    class Workflow:
        def __init__(self, _transport: object, *, workflow_id: str) -> None:
            assert workflow_id == runtime_workflow_id

        def run(self, request: object) -> dict[str, object]:
            calls.append(request)
            assert request.question == "請根據證據回答產品代號。"
            assert request.evidence_context == (
                f"[E1]\n內容：產品代號是 {module._DIRECT_VALIDATION_CANARY}。"
            )
            assert "驗證碼" not in request.question
            assert "探針" not in request.evidence_context
            assert "probe" not in request.evidence_context.lower()
            return {
                "answer_text": f"產品代號是 {module._DIRECT_VALIDATION_CANARY}。",
                "used_evidence_ids": ["E1"],
                "insufficient_evidence": False,
                "reviewed_evidence_ids": ["E1"],
                "conflicting_evidence_ids": [], "limited_evidence_ids": [],
            }

    dsl = tmp_path / "answer.yml"
    dsl.write_text("safe fixture", encoding="utf-8")
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "not-logged")
    monkeypatch.setattr(module, "get_session_factory", lambda: Factory())
    monkeypatch.setattr(module, "_preflight_target", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        module,
        "_preflight_answer_runtime_state",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(module, "DifyAnswerRuntimeBootstrapClient", lambda **_kwargs: Client())
    monkeypatch.setattr(module, "EnvironmentMasterKeyProvider", lambda: object())
    monkeypatch.setattr(module, "LocalEncryptedSecretStore", lambda _provider: object())
    monkeypatch.setattr(module, "_load_active_provider_configuration", lambda *_args, **_kwargs: SimpleNamespace(runtime_profile="MIMO_OFFICIAL_THINKING_DISABLED"))
    monkeypatch.setattr(
        module,
        "_load_active_answer_credential",
        lambda *_args, **_kwargs: active,
    )
    monkeypatch.setattr(module, "UrllibJsonTransport", lambda **_kwargs: object())
    monkeypatch.setattr(module, "DifyAnswerWorkflowAdapter", Workflow)
    monkeypatch.setattr(
        module.AnswerRuntimeBindingService,
        "begin",
        lambda *_args, **_kwargs: pytest.fail("a present runtime must not begin a binding"),
    )
    monkeypatch.setattr(
        module,
        "_retire_replaced_generation",
        lambda **_kwargs: pytest.fail("a present runtime must not be retired"),
    )

    receipt = module._provision(
        Namespace(
            tenant_id=tenant_id,
            deployment_id=deployment_id,
            deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
            environment="DEVELOPMENT",
            runtime="DIFY",
            runtime_version="1.17.0",
            runtime_base_url="http://runtime.internal",
            dsl_path=dsl,
            timeout_seconds=20,
            validation_timeout_seconds=120,
        )
    )

    assert receipt == module._pass_receipt()
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("replace_requested", "active_digest", "active_validation_error", "replacement_expected", "stop_expected"),
    [
        (False, "a" * 64, None, False, False),
        (True, "b" * 64, None, False, False),
        (True, "a" * 64, None, True, False),
        (False, "a" * 64, "malformed", False, True),
        (True, "b" * 64, "malformed", False, True),
        (True, "a" * 64, "malformed", True, False),
        (True, "a" * 64, "transport", False, True),
        (False, "a" * 64, "legacy_v1", False, True),
        (True, "b" * 64, "legacy_v1", False, True),
        (True, "a" * 64, "legacy_v1", True, False),
    ],
)
def test_active_runtime_replaces_only_on_explicit_dsl_drift(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    replace_requested: bool,
    active_digest: str,
    active_validation_error: str | None,
    replacement_expected: bool,
    stop_expected: bool,
) -> None:
    module = _load_script()
    tenant_id = uuid.uuid4()
    deployment_id = uuid.uuid4()
    candidate_binding_id = uuid.uuid4()
    candidate_ref = uuid.uuid4()
    active = module._ActiveAnswerCredential(
        binding_id=uuid.uuid4(),
        runtime_app_id=str(uuid.uuid4()),
        runtime_workflow_id=str(uuid.uuid4()),
        credential_ref=uuid.uuid4(),
        remote_runtime_present=True,
        runtime_app_key_id=str(uuid.uuid4()),
        api_token=SecretStr("old-token"),
    )
    calls: list[str] = []

    class Session:
        def commit(self) -> None:
            calls.append("commit")

        def rollback(self) -> None:
            calls.append("rollback")

    @contextmanager
    def session_context():
        yield Session()

    class Client:
        def login(self, *_args: object) -> None:
            return None

        def render_for_configured_model(self, _dsl: str, *, provider_configuration: object):
            assert provider_configuration.runtime_profile == "MIMO_OFFICIAL_THINKING_DISABLED"
            return SimpleNamespace(content="rendered", semantic_digest="b" * 64)

        def reconcile_rendered(self, _rendered: object, *, generation_id: str, expected_token: object):
            calls.append("reconcile")
            assert generation_id == "candidate-generation"
            assert expected_token is None
            return module.DifyProvisionedAnswerRuntime(
                runtime_app_id="candidate-app",
                runtime_workflow_id="candidate-workflow",
                runtime_app_key_id="candidate-key",
                api_token=SecretStr("candidate-token"),
                logical_name="candidate",
                semantic_digest="b" * 64,
            )

    def plan(_db: object, *, authorize_replacement: bool = False, **_kwargs: object):
        if authorize_replacement:
            calls.append("authorize-replacement")
            return module._ProductPlan(
                mode="START_REPLACEMENT",
                candidate=module._Candidate(
                    binding_id=candidate_binding_id,
                    generation_id="candidate-generation",
                    credential_ref=None,
                ),
            )
        return module._ProductPlan(mode="VALIDATE_ACTIVE", candidate=None)

    dsl = tmp_path / "answer.yml"
    dsl.write_text("safe fixture", encoding="utf-8")
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "x" * 48)
    monkeypatch.setattr(module, "get_session_factory", lambda: session_context)
    monkeypatch.setattr(module, "_preflight_target", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_plan_product_state", plan)
    monkeypatch.setattr(module, "DifyAnswerRuntimeBootstrapClient", lambda **_kwargs: Client())
    monkeypatch.setattr(module, "EnvironmentMasterKeyProvider", lambda: object())
    monkeypatch.setattr(module, "LocalEncryptedSecretStore", lambda _provider: object())
    monkeypatch.setattr(module, "_load_active_provider_configuration", lambda *_args, **_kwargs: SimpleNamespace(runtime_profile="MIMO_OFFICIAL_THINKING_DISABLED"))
    monkeypatch.setattr(module, "_load_active_answer_credential", lambda *_args, **_kwargs: active)
    monkeypatch.setattr(module, "_active_generation_semantic_digest", lambda *_args, **_kwargs: active_digest, raising=False)

    def validate(**_kwargs: object) -> None:
        calls.append("validate")
        if active_validation_error == "malformed" and calls.count("validate") == 1:
            raise AnswerWorkflowModelOutputInvalid()
        if active_validation_error == "transport" and calls.count("validate") == 1:
            raise RuntimeError("transport unavailable")
        if active_validation_error == "legacy_v1" and calls.count("validate") == 1:
            # Actual HEAD V1 End contract includes raw text plus three fields.
            # Exercise the real adapter exception, not a hand-raised substitute.
            import json
            from app.answer_contract import AnswerWorkflowRequest
            from app.dify_answer_workflow import DifyAnswerWorkflowAdapter

            legacy_output = {"answer_text": "AIBOX-ENTERPRISE-KNOWLEDGE-7F3A",
                             "used_evidence_ids": ["E1"], "insufficient_evidence": False}
            run_id = str(uuid.uuid4())

            class LegacyResponse:
                def request(self, _method, _path, _body):
                    return {"task_id": str(uuid.uuid4()), "workflow_run_id": run_id,
                            "data": {"id": run_id, "workflow_id": active.runtime_workflow_id,
                                     "status": "succeeded",
                                     "outputs": {**legacy_output, "raw_model_output": json.dumps(legacy_output)}}}

            DifyAnswerWorkflowAdapter(LegacyResponse(), workflow_id=active.runtime_workflow_id).run(
                AnswerWorkflowRequest(question="產品代號是什麼？", evidence_context="[E1] 產品代號", authorized_evidence_labels=("E1",)))
            pytest.fail("legacy three-field output must not pass the V2 adapter")

    monkeypatch.setattr(module, "_validate_answer_runtime", validate)
    monkeypatch.setattr(module, "_read_candidate_token", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_commit_candidate_credential", lambda **_kwargs: candidate_ref)
    monkeypatch.setattr(module, "_activate_candidate", lambda **_kwargs: "ACTIVE")
    monkeypatch.setattr(module, "_retire_replaced_generation", lambda **_kwargs: calls.append("retire-old"))

    args = Namespace(
        tenant_id=tenant_id,
        deployment_id=deployment_id,
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        environment="DEVELOPMENT",
        runtime="DIFY",
        runtime_version="1.17.0",
        runtime_base_url="http://api:5001",
        dsl_path=dsl,
        timeout_seconds=20,
        validation_timeout_seconds=120,
        replace_active_if_dsl_changed=replace_requested,
    )
    if stop_expected:
        with pytest.raises(module.ProvisioningStop, match="DIRECT_VALIDATION_FAILED"):
            module._reconcile_locked(args)
    else:
        receipt = module._reconcile_locked(args)
        assert receipt == module._pass_receipt()

    assert calls.count("validate") == (2 if replacement_expected else 1)
    assert ("authorize-replacement" in calls) is replacement_expected
    assert ("reconcile" in calls) is replacement_expected
    assert ("retire-old" in calls) is replacement_expected


def test_active_dsl_digest_requires_a_valid_generation_authorization() -> None:
    module = _load_script()
    binding_id = uuid.uuid4()
    digest = "a" * 64
    args = Namespace(tenant_id=uuid.uuid4(), deployment_id=uuid.uuid4())

    class ScalarResult:
        def __init__(self, events: list[object]) -> None:
            self.events = events

        def all(self) -> list[object]:
            return self.events

    class Session:
        def __init__(self, generation: str | None, events: list[object]) -> None:
            self.generation = generation
            self.events = events

        def scalar(self, _statement: object) -> object:
            return SimpleNamespace(runtime_generation_id=self.generation)

        def scalars(self, _statement: object) -> ScalarResult:
            return ScalarResult(self.events)

    valid = SimpleNamespace(
        payload=module._authorization_payload(
            generation_id="f" * 32,
            semantic_digest=digest,
        )
    )
    assert module._active_generation_semantic_digest(
        Session("f" * 32, [valid]),
        args=args,
        active_binding_id=binding_id,
    ) == digest

    with pytest.raises(module.ProvisioningStop, match="ANSWER_RUNTIME_GENERATION_AUTHORIZATION_UNAVAILABLE"):
        module._active_generation_semantic_digest(
            Session(None, [SimpleNamespace(payload={**valid.payload, "runtime_generation_id": None})]),
            args=args,
            active_binding_id=binding_id,
        )


def test_existing_active_runtime_validation_failure_does_not_replace(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    runtime_workflow_id = str(uuid.uuid4())
    active = module._ActiveAnswerCredential(
        binding_id=uuid.uuid4(),
        runtime_app_id=str(uuid.uuid4()),
        runtime_workflow_id=runtime_workflow_id,
        credential_ref=uuid.uuid4(),
        remote_runtime_present=True,
        runtime_app_key_id=str(uuid.uuid4()),
        api_token=SecretStr("existing-app-token"),
    )

    class Session:
        pass

    @contextmanager
    def session_context():
        yield Session()

    class Factory:
        def __call__(self):
            return session_context()

    class Client:
        def login(self, *_args: object) -> None:
            return None

        def render_for_configured_model(self, _dsl: str, *, provider_configuration: object) -> str:
            return "rendered"

        def provision_rendered(self, *_args: object, **_kwargs: object) -> None:
            pytest.fail("validation failure must not authorize replacement")

        def revoke_exact_app_key(self, *_args: object) -> None:
            pytest.fail("validation failure must not revoke the active key")

    class Workflow:
        def __init__(self, _transport: object, *, workflow_id: str) -> None:
            assert workflow_id == runtime_workflow_id

        def run(self, _request: object) -> dict[str, object]:
            return {
                "answer_text": "wrong answer",
                "used_evidence_ids": ["E1"],
                "insufficient_evidence": False,
                "reviewed_evidence_ids": ["E1"],
                "conflicting_evidence_ids": [], "limited_evidence_ids": [],
            }

    dsl = tmp_path / "answer.yml"
    dsl.write_text("safe fixture", encoding="utf-8")
    monkeypatch.setenv("DIFY_SMOKE_ADMIN_PASSWORD", "not-logged")
    monkeypatch.setattr(module, "get_session_factory", lambda: Factory())
    monkeypatch.setattr(module, "_preflight_target", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        module,
        "_preflight_answer_runtime_state",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(module, "DifyAnswerRuntimeBootstrapClient", lambda **_kwargs: Client())
    monkeypatch.setattr(module, "EnvironmentMasterKeyProvider", lambda: object())
    monkeypatch.setattr(module, "LocalEncryptedSecretStore", lambda _provider: object())
    monkeypatch.setattr(module, "_load_active_provider_configuration", lambda *_args, **_kwargs: SimpleNamespace(runtime_profile="STRICT"))
    monkeypatch.setattr(
        module,
        "_load_active_answer_credential",
        lambda *_args, **_kwargs: active,
    )
    monkeypatch.setattr(module, "UrllibJsonTransport", lambda **_kwargs: object())
    monkeypatch.setattr(module, "DifyAnswerWorkflowAdapter", Workflow)
    monkeypatch.setattr(
        module.AnswerRuntimeBindingService,
        "begin",
        lambda *_args, **_kwargs: pytest.fail("validation failure must not begin a binding"),
    )
    monkeypatch.setattr(
        module,
        "_retire_replaced_generation",
        lambda **_kwargs: pytest.fail("validation failure must not retire the active runtime"),
    )

    with pytest.raises(module.ProvisioningStop, match="DIRECT_VALIDATION_FAILED"):
        module._provision(
            Namespace(
                tenant_id=uuid.uuid4(),
                deployment_id=uuid.uuid4(),
                deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
                environment="DEVELOPMENT",
                runtime="DIFY",
                runtime_version="1.17.0",
                runtime_base_url="http://runtime.internal",
                dsl_path=dsl,
                timeout_seconds=20,
                validation_timeout_seconds=120,
            )
        )


def test_missing_replaced_runtime_app_skips_remote_revoke_and_retires_product_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    retired: list[dict[str, object]] = []

    class Client:
        def revoke_exact_app_key(self, *_args: object) -> None:
            pytest.fail("a conclusively missing runtime app has no key to revoke")

    monkeypatch.setattr(
        module,
        "_retire_replaced_product_credential",
        lambda **kwargs: retired.append(kwargs) or True,
    )
    tenant_id = uuid.uuid4()
    new_binding_id = uuid.uuid4()
    active = module._ActiveAnswerCredential(
        binding_id=uuid.uuid4(),
        runtime_app_id=str(uuid.uuid4()),
        runtime_workflow_id=str(uuid.uuid4()),
        credential_ref=uuid.uuid4(),
        remote_runtime_present=False,
        runtime_app_key_id=None,
        api_token=SecretStr("app-stale-token"),
    )

    module._retire_replaced_generation(
        client=Client(),
        active_credential=active,
        tenant_id=tenant_id,
        new_binding_id=new_binding_id,
    )

    assert retired == [
        {
            "tenant_id": tenant_id,
            "old_binding_id": active.binding_id,
            "old_credential_ref": active.credential_ref,
            "new_binding_id": new_binding_id,
        }
    ]

@pytest.mark.parametrize("stale_kind", ["provisioning", "orphan_secret", "duplicate_active"])
def test_prior_incomplete_generation_preflight_fails_closed(stale_kind: str) -> None:
    module = _load_script()

    class Session:
        def __init__(self) -> None:
            self.values = {
                "provisioning": [1, 1, None],
                "orphan_secret": [0, 1, uuid.uuid4()],
                "duplicate_active": [0, 2, None],
            }[stale_kind]

        def scalar(self, _statement: object) -> object:
            return self.values.pop(0)

        def rollback(self) -> None:
            return None

    with pytest.raises(
        module.ProvisioningStop,
        match="ANSWER_RUNTIME_PRIOR_INCOMPLETE_GENERATION",
    ):
        module._preflight_answer_runtime_state(Session(), tenant_id=uuid.uuid4())


def test_clean_answer_runtime_state_allows_zero_or_one_active() -> None:
    module = _load_script()

    class Session:
        def __init__(self, active_count: int) -> None:
            self.values = [0, active_count, None]

        def scalar(self, _statement: object) -> object:
            return self.values.pop(0)

        def rollback(self) -> None:
            return None

    module._preflight_answer_runtime_state(Session(0), tenant_id=uuid.uuid4())
    module._preflight_answer_runtime_state(Session(1), tenant_id=uuid.uuid4())


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
@pytest.mark.parametrize("profile", ["STRICT", "MIMO_OFFICIAL_THINKING_DISABLED"])
def test_postgresql_provider_profile_survives_store_restart_and_restored_ciphertext(profile: str) -> None:
    from sqlalchemy import delete
    from app.models import Event
    from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore
    module = _load_script()
    engine = create_engine(
        f"postgresql+psycopg://{os.environ.get('POSTGRES_USER', 'aibox')}:"
        f"{os.environ.get('POSTGRES_PASSWORD', 'test-only')}@"
        f"{os.environ.get('POSTGRES_HOST', 'localhost')}:{os.environ.get('POSTGRES_PORT', '5432')}/"
        f"{os.environ.get('POSTGRES_DB', 'aibox')}",
    )
    tenant_id = uuid.uuid4()
    key_environment = {"SECRETSTORE_MASTER_KEY": "BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc", "SECRETSTORE_KEY_VERSION": "v1"}
    configuration = ModelProviderConfigurationInput(
        base_url="https://example.invalid/v1", model_name="ai-box",
        endpoint_model_name="mimo/mimo-v2.5", context_size=8192,
        max_output_tokens=1024, api_key=SecretStr("test-only"), runtime_profile=profile,
    )
    try:
        with Session(engine) as db:
            db.add(Tenant(tenant_id=tenant_id, name="Profile restart fixture", status="ACTIVE"))
            db.flush()
            store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider(key_environment))
            provider_ref = store.store(db, tenant_id, module.ACTIVE_SECRET_TYPE, build_provider_envelope(configuration))
            store.store(db, tenant_id, module._DATASET_SECRET_TYPE, "dataset-test-only")
            db.add(Event(tenant_id=tenant_id, event_type="model_provider.configuration.succeeded"))
            db.commit()
            encrypted_rows = [dict(row) for row in db.execute(
                select(secret_records).where(secret_records.c.tenant_id == tenant_id)
            ).mappings()]
            assert len(encrypted_rows) == 2
        for restored in (False, True):
            with Session(engine) as db:
                if restored:
                    db.execute(delete(secret_records).where(secret_records.c.tenant_id == tenant_id))
                    db.execute(secret_records.insert(), encrypted_rows)
                    db.commit()
                recreated_store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider(key_environment))
                loaded = module._load_active_provider_configuration(db, tenant_id=tenant_id, secret_store=recreated_store)
                assert loaded == configuration
                assert module._active_secret_refs(db, tenant_id=tenant_id, secret_type=module.ACTIVE_SECRET_TYPE) == (provider_ref,)
                with pytest.raises(module.ProvisioningStop):
                    module._load_active_provider_configuration(db, tenant_id=uuid.uuid4(), secret_store=recreated_store)
    finally:
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM tenants WHERE tenant_id = :tenant_id"), {"tenant_id": tenant_id})
        engine.dispose()


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
@pytest.mark.parametrize("state", ["clean", "active", "provisioning", "orphan_secret"])
def test_answer_runtime_state_preflight_against_postgresql(state: str) -> None:
    module = _load_script()
    tenant_id = uuid.uuid4()
    password = os.environ.get("POSTGRES_PASSWORD", "test-only")
    engine = create_engine(
        "postgresql+psycopg://"
        f"{os.environ.get('POSTGRES_USER', 'aibox')}:{password}"
        f"@{os.environ.get('POSTGRES_HOST', 'localhost')}:{os.environ.get('POSTGRES_PORT', '5432')}"
        f"/{os.environ.get('POSTGRES_DB', 'aibox')}",
        pool_pre_ping=True,
    )
    secret_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    try:
        with Session(engine, expire_on_commit=False) as db:
            db.add(Tenant(tenant_id=tenant_id, name="Answer runtime preflight", status="ACTIVE"))
            db.flush()
            if state in {"active", "orphan_secret"}:
                db.execute(
                    secret_records.insert().values(
                        secret_id=secret_id,
                        tenant_id=tenant_id,
                        secret_type="DIFY_ANSWER_APP_SERVICE_TOKEN",
                        status="ACTIVE",
                        key_version="v1",
                        ciphertext=b"fixture",
                        data_nonce=b"fixture",
                        wrapped_dek=b"fixture",
                        wrap_nonce=b"fixture",
                        created_at=now,
                        updated_at=now,
                    )
                )
            if state == "active":
                db.add(
                    AnswerRuntimeBinding(
                        tenant_id=tenant_id,
                        runtime_type="DIFY",
                        runtime_generation_id="a" * 32,
                        runtime_app_id=str(uuid.uuid4()),
                        runtime_workflow_id=str(uuid.uuid4()),
                        credential_ref=secret_id,
                        status="ACTIVE",
                        last_validated_at=now,
                    )
                )
            elif state == "provisioning":
                db.add(
                    AnswerRuntimeBinding(
                        tenant_id=tenant_id,
                        runtime_type="DIFY",
                        runtime_generation_id="a" * 32,
                        status="PROVISIONING",
                    )
                )
            db.commit()

            if state in {"provisioning", "orphan_secret"}:
                with pytest.raises(
                    module.ProvisioningStop,
                    match="ANSWER_RUNTIME_PRIOR_INCOMPLETE_GENERATION",
                ):
                    module._preflight_answer_runtime_state(db, tenant_id=tenant_id)
            else:
                module._preflight_answer_runtime_state(db, tenant_id=tenant_id)
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM tenants WHERE tenant_id = :tenant_id"),
                {"tenant_id": tenant_id},
            )
        engine.dispose()


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
@pytest.mark.parametrize("revoke_fails", [False, True])
def test_replacement_closes_or_exposes_old_credential_lifecycle(
    revoke_fails: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    tenant_id = uuid.uuid4()
    password = os.environ.get("POSTGRES_PASSWORD", "test-only")
    engine = create_engine(
        "postgresql+psycopg://"
        f"{os.environ.get('POSTGRES_USER', 'aibox')}:{password}"
        f"@{os.environ.get('POSTGRES_HOST', 'localhost')}:{os.environ.get('POSTGRES_PORT', '5432')}"
        f"/{os.environ.get('POSTGRES_DB', 'aibox')}",
        pool_pre_ping=True,
    )
    factory = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(module, "get_session_factory", lambda: factory)
    old_secret_id = uuid.uuid4()
    new_secret_id = uuid.uuid4()
    old_app_id = str(uuid.uuid4())
    old_key_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)

    def insert_secret(db: Session, secret_id: uuid.UUID) -> None:
        db.execute(
            secret_records.insert().values(
                secret_id=secret_id,
                tenant_id=tenant_id,
                secret_type="DIFY_ANSWER_APP_SERVICE_TOKEN",
                status="ACTIVE",
                key_version="v1",
                ciphertext=b"fixture",
                data_nonce=b"fixture",
                wrapped_dek=b"fixture",
                wrap_nonce=b"fixture",
                created_at=now,
                updated_at=now,
            )
        )

    revoked: list[tuple[object, ...]] = []

    class Client:
        def revoke_exact_app_key(self, *args: object) -> None:
            revoked.append(args)
            if revoke_fails:
                raise module.DifyAnswerRuntimeBootstrapError(
                    module.DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE
                )

    try:
        with factory() as db:
            db.add(Tenant(tenant_id=tenant_id, name="Answer replacement", status="ACTIVE"))
            db.flush()
            insert_secret(db, old_secret_id)
            insert_secret(db, new_secret_id)
            old_binding = AnswerRuntimeBinding(
                tenant_id=tenant_id,
                runtime_type="DIFY",
                runtime_generation_id="a" * 32,
                runtime_app_id=old_app_id,
                runtime_workflow_id=str(uuid.uuid4()),
                credential_ref=old_secret_id,
                status="ACTIVE",
                last_validated_at=now,
            )
            db.add(old_binding)
            db.flush()
            new_binding = module.AnswerRuntimeBindingService.begin(
                db,
                tenant_id=tenant_id,
                runtime_type="DIFY",
                credential_ref=new_secret_id,
            )
            module.AnswerRuntimeBindingService.activate(
                db,
                tenant_id=tenant_id,
                binding_id=new_binding.binding_id,
                runtime_app_id=str(uuid.uuid4()),
                runtime_workflow_id=str(uuid.uuid4()),
                credential_ref=new_secret_id,
                validated_at=now,
            )
            db.commit()
            old_binding_id = old_binding.binding_id
            new_binding_id = new_binding.binding_id

        active_credential = module._ActiveAnswerCredential(
            binding_id=old_binding_id,
            runtime_app_id=old_app_id,
            runtime_workflow_id=str(uuid.uuid4()),
            credential_ref=old_secret_id,
            remote_runtime_present=True,
            runtime_app_key_id=old_key_id,
            api_token=SecretStr("app-old-token"),
        )
        if revoke_fails:
            with pytest.raises(
                module.ProvisioningStop,
                match="ANSWER_RUNTIME_POST_ACTIVATION_RETIREMENT_INCOMPLETE",
            ):
                module._retire_replaced_generation(
                    client=Client(),
                    active_credential=active_credential,
                    tenant_id=tenant_id,
                    new_binding_id=new_binding_id,
                )
        else:
            module._retire_replaced_generation(
                client=Client(),
                active_credential=active_credential,
                tenant_id=tenant_id,
                new_binding_id=new_binding_id,
            )

        with factory() as db:
            old_status = db.scalar(
                select(AnswerRuntimeBinding.status).where(
                    AnswerRuntimeBinding.binding_id == old_binding_id
                )
            )
            new_status = db.scalar(
                select(AnswerRuntimeBinding.status).where(
                    AnswerRuntimeBinding.binding_id == new_binding_id
                )
            )
            old_secret_status = db.scalar(
                select(secret_records.c.status).where(
                    secret_records.c.secret_id == old_secret_id
                )
            )
            new_secret_status = db.scalar(
                select(secret_records.c.status).where(
                    secret_records.c.secret_id == new_secret_id
                )
            )
            assert old_status == "RETIRED"
            assert new_status == "ACTIVE"
            assert new_secret_status == "ACTIVE"
            assert old_secret_status == ("ACTIVE" if revoke_fails else "RETIRED")
            if revoke_fails:
                with pytest.raises(
                    module.ProvisioningStop,
                    match="ANSWER_RUNTIME_PRIOR_INCOMPLETE_GENERATION",
                ):
                    module._preflight_answer_runtime_state(db, tenant_id=tenant_id)
            else:
                module._preflight_answer_runtime_state(db, tenant_id=tenant_id)
        assert revoked == [(old_app_id, old_key_id, SecretStr("app-old-token"))]
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM tenants WHERE tenant_id = :tenant_id"),
                {"tenant_id": tenant_id},
            )
        engine.dispose()
