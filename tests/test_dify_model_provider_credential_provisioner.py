from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import uuid
from argparse import Namespace
from contextlib import contextmanager
from types import ModuleType, SimpleNamespace

import pytest
from pydantic import SecretStr


def _load_script() -> ModuleType:
    path = pathlib.Path(__file__).parents[1] / "scripts" / "provision-dify-model-provider-credential.py"
    spec = importlib.util.spec_from_file_location("provision_dify_model_provider_credential", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _args(*, mode: str = "adopt") -> Namespace:
    return Namespace(
        mode=mode,
        tenant_id=uuid.uuid4(),
        deployment_id=uuid.uuid4(),
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        environment="DEVELOPMENT",
        runtime="DIFY",
        runtime_version="1.17.0",
        runtime_base_url="http://runtime.internal",
        provider="langgenius/openai_api_compatible/openai_api_compatible",
        model="ai-box",
        endpoint_url="https://model.example.invalid/v1",
        endpoint_model_name="ai-box",
        context_size=200000,
        max_tokens_to_sample=4096,
        timeout_seconds=20,
        validation_timeout_seconds=120,
    )


def test_adopt_disabled_profile_and_rebind_preserve_same_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script()
    args = _args()
    args.runtime_profile = "MIMO_OFFICIAL_THINKING_DISABLED"
    args.endpoint_model_name = "mimo/mimo-v2.5"
    events: list[str] = []
    store = _Store(events)
    client = _Client(events)
    monkeypatch.setattr(module, "_preflight_target", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_active_provider_secret_refs", lambda *_args, **_kwargs: ())
    module._execute(args, session_factory=_factory(events), secret_store=store,
                    client=client, api_key_reader=lambda: "test-only")
    assert json.loads(store.stored)["runtime_profile"] == args.runtime_profile
    assert client.credentials["compatibility_mode"] == "extended"
    assert client.credentials["agent_thought_support"] == "supported"
    original = store.stored
    expected = dict(client.credentials)
    args.mode = "rebind"
    monkeypatch.setattr(module, "_active_provider_secret_refs", lambda *_args, **_kwargs: (store.secret_id,))
    module._execute(args, session_factory=_factory(events), secret_store=store,
                    client=client, api_key_reader=lambda: pytest.fail("rebind must read custody"))
    assert store.stored == original
    assert client.credentials == expected


def test_profile_cli_is_adopt_only_and_closed() -> None:
    module = _load_script()
    args = _args()
    common = [
        "--tenant-id", str(args.tenant_id), "--deployment-id", str(args.deployment_id),
        "--deployment-mode", args.deployment_mode, "--environment", args.environment,
        "--runtime", args.runtime, "--runtime-version", args.runtime_version,
        "--runtime-base-url", args.runtime_base_url,
    ]
    adopt = ["adopt", *common, "--provider", args.provider, "--model", args.model,
             "--endpoint-url", args.endpoint_url, "--endpoint-model-name", "mimo/mimo-v2.5"]
    assert module._parser().parse_args(adopt).runtime_profile == "STRICT"
    assert module._parser().parse_args([*adopt, "--runtime-profile", "MIMO_OFFICIAL_THINKING_DISABLED"]).runtime_profile == "MIMO_OFFICIAL_THINKING_DISABLED"
    with pytest.raises(SystemExit):
        module._parser().parse_args([*adopt, "--runtime-profile", "AUTO"])
    with pytest.raises(SystemExit):
        module._parser().parse_args(["rebind", *common, "--runtime-profile", "STRICT"])


@contextmanager
def _session_context(events: list[str]):
    class Session:
        def commit(self) -> None:
            events.append("commit")

        def rollback(self) -> None:
            events.append("rollback")

    yield Session()


def _factory(events: list[str]):
    return lambda: _session_context(events)


class _Store:
    def __init__(self, events: list[str], *, stored: str | None = None) -> None:
        self.events = events
        self.secret_id = uuid.uuid4()
        self.stored = stored

    def store(self, _db: object, _tenant_id: uuid.UUID, secret_type: str, value: str) -> uuid.UUID:
        assert secret_type == "DIFY_MODEL_PROVIDER_CREDENTIAL"
        json.loads(value)
        self.stored = value
        self.events.append("secret-store")
        return self.secret_id

    def read(self, _db: object, _tenant_id: uuid.UUID, secret_id: uuid.UUID) -> str:
        assert secret_id == self.secret_id
        assert self.stored is not None
        self.events.append("secret-read")
        return self.stored


class _Client:
    def __init__(self, events: list[str], *, plugin_identity_valid: bool = True) -> None:
        self.events = events
        self.credentials: dict[str, str] | None = None
        self.plugin_identity_valid = plugin_identity_valid

    def validate_model_provider_plugin_identity(
        self,
        *,
        provider: str,
        version: str,
        plugin_unique_identifier: str,
    ) -> None:
        self.events.append("plugin-preflight")
        assert provider == "langgenius/openai_api_compatible/openai_api_compatible"
        assert version == "0.0.66"
        assert plugin_unique_identifier == (
            "langgenius/openai_api_compatible:0.0.66@"
            "51801b51069b2578c3fcf6d38edc45c45efd8b7ef4fdb25f096bd84d4f95a53d"
        )
        if not self.plugin_identity_valid:
            raise RuntimeError("plugin identity mismatch")

    def rebind_model_credential(self, target: object, credentials: dict[str, str]) -> object:
        assert target.provider == "langgenius/openai_api_compatible/openai_api_compatible"
        assert target.model == "ai-box"
        assert target.model_type == "llm"
        assert target.credential_name.startswith("aibox-")
        self.credentials = credentials
        self.events.append("dify-write")
        return SimpleNamespace(credential_id=str(uuid.uuid4()))


def test_adopt_commits_secretstore_before_any_dify_write(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script()
    events: list[str] = []
    store = _Store(events)
    client = _Client(events)
    monkeypatch.setattr(module, "_preflight_target", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_active_provider_secret_refs", lambda *_args, **_kwargs: ())

    receipt = module._execute(
        _args(),
        session_factory=_factory(events),
        secret_store=store,
        client=client,
        api_key_reader=lambda: "provider-secret-sentinel",
    )

    assert events.index("plugin-preflight") < events.index("secret-store")
    assert events.index("secret-store") < events.index("commit") < events.index("dify-write")
    assert client.credentials is not None
    assert client.credentials["api_key"] == "provider-secret-sentinel"
    assert receipt == {
        "format": "AI_BOX_DIFY_MODEL_PROVIDER_CUSTODY_RESULT",
        "version": 1,
        "status": "PASS",
        "runtime": "DIFY",
        "runtime_version": "1.17.0",
        "credential_custody": "SECRETSTORE",
        "runtime_rebind": "PASS",
        "model_validation": "PASS",
    }
    serialized = module._serialize_receipt(receipt)
    assert "provider-secret-sentinel" not in serialized
    assert "tenant" not in serialized.lower()
    assert "credential_id" not in serialized


def test_adopt_and_rebind_keep_dify_alias_separate_from_upstream_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[str] = []
    store = _Store(events)
    client = _Client(events)
    args = _args()
    args.endpoint_model_name = "auto/best-chat"
    monkeypatch.setattr(module, "_preflight_target", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_active_provider_secret_refs", lambda *_args, **_kwargs: ())

    module._execute(
        args,
        session_factory=_factory(events),
        secret_store=store,
        client=client,
        api_key_reader=lambda: "provider-secret-sentinel",
    )

    assert client.credentials is not None
    assert client.credentials["endpoint_model_name"] == "auto/best-chat"
    assert store.stored is not None
    assert json.loads(store.stored)["model"] == "ai-box"

    monkeypatch.setattr(
        module,
        "_active_provider_secret_refs",
        lambda *_args, **_kwargs: (store.secret_id,),
    )
    module._execute(
        _args(mode="rebind"),
        session_factory=_factory(events),
        secret_store=store,
        client=client,
        api_key_reader=lambda: pytest.fail("rebind must not request key"),
    )
    assert client.credentials["endpoint_model_name"] == "auto/best-chat"


def test_rebind_uses_existing_secret_without_operator_reentry(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script()
    events: list[str] = []
    args = _args(mode="rebind")
    store = _Store(events)
    store.stored = module._serialize_envelope(
        module._build_envelope(args, SecretStr("provider-secret-sentinel"))
    )
    client = _Client(events)
    monkeypatch.setattr(module, "_preflight_target", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        module,
        "_active_provider_secret_refs",
        lambda *_args, **_kwargs: (store.secret_id,),
    )

    module._execute(
        args,
        session_factory=_factory(events),
        secret_store=store,
        client=client,
        api_key_reader=lambda: pytest.fail("rebind must not request credential input"),
    )

    assert events.index("secret-read") < events.index("dify-write")
    assert client.credentials is not None
    assert client.credentials["api_key"] == "provider-secret-sentinel"


def test_rebind_parser_uses_aibox_custody_without_reentering_model_configuration() -> None:
    module = _load_script()

    args = module._parser().parse_args(
        [
            "rebind",
            "--tenant-id",
            str(uuid.uuid4()),
            "--deployment-id",
            str(uuid.uuid4()),
            "--deployment-mode",
            "CUSTOMER_OWNED_CLOUD_PRIVATE",
            "--environment",
            "DEVELOPMENT",
            "--runtime",
            "DIFY",
            "--runtime-version",
            "1.17.0",
            "--runtime-base-url",
            "http://runtime.internal",
        ]
    )

    assert args.mode == "rebind"
    assert not hasattr(args, "endpoint_url")
    assert not hasattr(args, "endpoint_model_name")
    assert not hasattr(args, "context_size")
    assert not hasattr(args, "max_tokens_to_sample")


def test_adopt_parser_accepts_distinct_upstream_model_route() -> None:
    module = _load_script()

    args = module._parser().parse_args(
        [
            "adopt",
            "--tenant-id", str(uuid.uuid4()),
            "--deployment-id", str(uuid.uuid4()),
            "--deployment-mode", "CUSTOMER_OWNED_CLOUD_PRIVATE",
            "--environment", "DEVELOPMENT",
            "--runtime", "DIFY",
            "--runtime-version", "1.17.0",
            "--runtime-base-url", "http://runtime.internal",
            "--provider", "langgenius/openai_api_compatible/openai_api_compatible",
            "--model", "ai-box",
            "--endpoint-url", "https://model.example.invalid/v1",
            "--endpoint-model-name", "auto/best-chat",
        ]
    )

    assert args.model == "ai-box"
    assert args.endpoint_model_name == "auto/best-chat"


@pytest.mark.parametrize(
    ("mode", "refs", "stop"),
    [
        ("adopt", (uuid.uuid4(),), "MODEL_PROVIDER_CREDENTIAL_CUSTODY_ALREADY_EXISTS"),
        ("rebind", (), "MODEL_PROVIDER_CREDENTIAL_CUSTODY_UNAVAILABLE"),
        ("rebind", (uuid.uuid4(), uuid.uuid4()), "MODEL_PROVIDER_CREDENTIAL_CUSTODY_AMBIGUOUS"),
    ],
)
def test_exactly_one_active_secret_state_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    refs: tuple[uuid.UUID, ...],
    stop: str,
) -> None:
    module = _load_script()
    events: list[str] = []
    monkeypatch.setattr(module, "_preflight_target", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_active_provider_secret_refs", lambda *_args, **_kwargs: refs)

    with pytest.raises(module.ProvisioningStop, match=stop):
        module._execute(
            _args(mode=mode),
            session_factory=_factory(events),
            secret_store=_Store(events),
            client=_Client(events),
            api_key_reader=lambda: "must-not-be-used",
        )

    assert "dify-write" not in events


def test_rejects_provider_api_key_from_argv_or_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script()
    parser = module._parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["adopt", "--api-key", "must-not-enter-argv"])

    monkeypatch.setenv("AI_BOX_MODEL_PROVIDER_API_KEY", "must-not-enter-env")
    assert "AI_BOX_MODEL_PROVIDER_API_KEY" not in module._MODEL_CREDENTIAL_ENV_NAMES
    assert all(action.dest != "api_key" for action in parser._actions)


def test_envelope_is_closed_and_provider_specific() -> None:
    module = _load_script()
    args = _args()
    envelope = module._build_envelope(args, SecretStr("provider-secret-sentinel"))
    encoded = module._serialize_envelope(envelope)
    decoded = json.loads(encoded)

    assert set(decoded) == {"version", "provider", "plugin", "model", "model_type", "credentials"}
    assert decoded["plugin"] == {
        "version": "0.0.66",
        "package_digest": "51801b51069b2578c3fcf6d38edc45c45efd8b7ef4fdb25f096bd84d4f95a53d",
    }
    assert set(decoded["credentials"]) == {
        "display_name",
        "api_key",
        "endpoint_url",
        "endpoint_model_name",
        "mode",
        "context_size",
        "max_tokens_to_sample",
        "structured_output_support",
    }
    assert decoded["credentials"]["structured_output_support"] == "supported"


def test_dify_failure_keeps_committed_secret_and_never_prints_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[str] = []
    store = _Store(events)

    class FailingClient(_Client):
        def rebind_model_credential(self, target: object, credentials: dict[str, str]) -> object:
            self.events.append("dify-write")
            raise RuntimeError(credentials["api_key"])

    monkeypatch.setattr(module, "_preflight_target", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_active_provider_secret_refs", lambda *_args, **_kwargs: ())

    with pytest.raises(module.ProvisioningStop) as exc_info:
        module._execute(
            _args(),
            session_factory=_factory(events),
            secret_store=store,
            client=FailingClient(events),
            api_key_reader=lambda: "provider-secret-sentinel",
        )

    assert exc_info.value.code == "DIFY_MODEL_PROVIDER_RUNTIME_REBIND_FAILED"
    assert "commit" in events
    assert "provider-secret-sentinel" not in str(exc_info.value)
    assert store.stored is not None


def test_wrong_runtime_or_provider_fails_before_any_write(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_script()
    for field, value in (
        ("runtime_version", "1.17.1"),
        ("provider", "another/provider"),
        ("model", "another-model"),
    ):
        args = _args()
        setattr(args, field, value)
        events: list[str] = []
        monkeypatch.setattr(module, "_preflight_target", lambda *_args, **_kwargs: None)
        with pytest.raises(module.ProvisioningStop):
            module._execute(
                args,
                session_factory=_factory(events),
                secret_store=_Store(events),
                client=_Client(events),
                api_key_reader=lambda: "must-not-be-used",
            )
        assert events == []


def test_plugin_identity_mismatch_fails_before_secretstore_or_dify_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[str] = []
    monkeypatch.setattr(module, "_preflight_target", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_active_provider_secret_refs", lambda *_args, **_kwargs: ())

    with pytest.raises(module.ProvisioningStop) as exc_info:
        module._execute(
            _args(),
            session_factory=_factory(events),
            secret_store=_Store(events),
            client=_Client(events, plugin_identity_valid=False),
            api_key_reader=lambda: "must-not-be-used",
        )

    assert exc_info.value.code == "DIFY_MODEL_PROVIDER_PLUGIN_IDENTITY_MISMATCH"
    assert events == ["plugin-preflight"]


def test_provider_rebind_has_no_answer_runtime_binding_dependency() -> None:
    source = (
        pathlib.Path(__file__).parents[1]
        / "scripts"
        / "provision-dify-model-provider-credential.py"
    ).read_text(encoding="utf-8")

    assert "AnswerRuntimeBinding" not in source
    assert "AnswerWorkflow" not in source
    assert "_validate_runtime_copy" not in source


@pytest.mark.skipif(os.getenv("RUN_DATABASE_INTEGRATION") != "1", reason="PostgreSQL integration required")
def test_postgresql_active_provider_secret_lookup_is_tenant_scoped() -> None:
    module = _load_script()
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session

    from app.models import Tenant
    from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore

    password = os.environ.get("POSTGRES_PASSWORD", "test-only")
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    engine = create_engine(f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}")
    key = "BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc"
    store = LocalEncryptedSecretStore(
        EnvironmentMasterKeyProvider({"SECRETSTORE_MASTER_KEY": key, "SECRETSTORE_KEY_VERSION": "v1"})
    )
    try:
        with engine.begin() as connection:
            connection.execute(text("TRUNCATE TABLE secret_records, tenants CASCADE"))
        with Session(engine) as db:
            tenant_a = Tenant(name="Provider A", status="ACTIVE")
            tenant_b = Tenant(name="Provider B", status="ACTIVE")
            db.add_all([tenant_a, tenant_b])
            db.flush()
            secret_a = store.store(db, tenant_a.tenant_id, module._MODEL_SECRET_TYPE, "a")
            store.store(db, tenant_b.tenant_id, module._MODEL_SECRET_TYPE, "b")
            db.commit()
            assert module._active_provider_secret_refs(db, tenant_id=tenant_a.tenant_id) == (secret_a,)
    finally:
        with engine.begin() as connection:
            connection.execute(text("TRUNCATE TABLE secret_records, tenants CASCADE"))
        engine.dispose()
