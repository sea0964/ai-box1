from __future__ import annotations

import importlib.util
import json
import pathlib
import uuid
from argparse import Namespace
from contextlib import contextmanager
from types import ModuleType

import pytest
from pydantic import SecretStr

from app.dify_runtime_bootstrap_adapter import DifyOwnerSetupState
from app.runtime_adapter import RuntimeAdapterError, RuntimeAdapterErrorCode


def _load_script() -> ModuleType:
    path = pathlib.Path(__file__).parents[1] / "scripts" / "reconcile-dify-integrated-bootstrap.py"
    spec = importlib.util.spec_from_file_location("reconcile_dify_integrated_bootstrap", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _args() -> Namespace:
    return Namespace(
        tenant_id=uuid.uuid4(),
        deployment_id=uuid.uuid4(),
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        environment="DEVELOPMENT",
        runtime="DIFY",
        runtime_version="1.17.0",
        runtime_base_url="http://runtime.internal:5001",
        timeout_seconds=20,
    )


class _Session:
    def __init__(self, events: list[object]) -> None:
        self.events = events

    def add(self, value: object) -> None:
        self.events.append(value)

    def commit(self) -> None:
        self.events.append("commit")

    def rollback(self) -> None:
        self.events.append("rollback")


def _factory(events: list[object]):
    @contextmanager
    def factory():
        yield _Session(events)

    return factory


class _Store:
    def __init__(
        self,
        events: list[object],
        *,
        existing: str | None = None,
        read_error: Exception | None = None,
        replace_error: Exception | None = None,
    ) -> None:
        self.events = events
        self.existing = existing
        self.read_error = read_error
        self.replace_error = replace_error
        self.secret_id = uuid.uuid4()

    def store(self, _db: object, tenant_id: uuid.UUID, secret_type: str, value: str) -> uuid.UUID:
        assert isinstance(tenant_id, uuid.UUID)
        assert secret_type == "DIFY_DATASET_SERVICE_TOKEN"
        self.existing = value
        self.events.append("secret-store")
        return self.secret_id

    def read(self, _db: object, tenant_id: uuid.UUID, secret_id: uuid.UUID) -> str:
        assert isinstance(tenant_id, uuid.UUID)
        assert secret_id == self.secret_id
        if self.read_error is not None:
            raise self.read_error
        assert self.existing is not None
        self.events.append("secret-read")
        return self.existing

    def replace(
        self,
        _db: object,
        tenant_id: uuid.UUID,
        secret_id: uuid.UUID,
        value: str,
    ) -> None:
        assert isinstance(tenant_id, uuid.UUID)
        assert secret_id == self.secret_id
        self.events.append("secret-replace")
        if self.replace_error is not None:
            raise self.replace_error
        self.existing = value


class _Client:
    def __init__(
        self,
        events: list[object],
        *,
        setup_state: DifyOwnerSetupState = DifyOwnerSetupState.FINISHED,
        remote_tokens: tuple[str, ...] = (),
        mint_token: str = "minted-dataset-token",
        setup_error: RuntimeAdapterError | None = None,
        setup_sequence: list[DifyOwnerSetupState | RuntimeAdapterError] | None = None,
        login_error: RuntimeAdapterError | None = None,
        mint_error: RuntimeAdapterError | None = None,
    ) -> None:
        self.events = events
        self.setup_state = setup_state
        self.remote_tokens = remote_tokens
        self.mint_token = mint_token
        self.setup_error = setup_error
        self.setup_sequence = list(setup_sequence or [])
        self.login_error = login_error
        self.mint_error = mint_error
        self.owner_state_timeouts: list[float | None] = []

    def owner_setup_state(
        self,
        timeout_seconds: float | None = None,
    ) -> DifyOwnerSetupState:
        self.events.append("owner-state")
        self.owner_state_timeouts.append(timeout_seconds)
        if self.setup_sequence:
            result = self.setup_sequence.pop(0)
            if isinstance(result, RuntimeAdapterError):
                raise result
            return result
        return self.setup_state

    def create_owner(self, *, email: str, display_name: str, password: SecretStr) -> None:
        assert email == "runtime-smoke@aibox.invalid"
        assert display_name == "AI Box Runtime Smoke"
        assert password.get_secret_value() == "o" * 32
        self.events.append("owner-create")
        if self.setup_error is not None:
            raise self.setup_error

    def login(self, email: str, password: SecretStr) -> None:
        assert email == "runtime-smoke@aibox.invalid"
        assert password.get_secret_value() == "o" * 32
        self.events.append("owner-login")
        if self.login_error is not None:
            raise self.login_error

    def dataset_service_token_inventory(self) -> tuple[SecretStr, ...]:
        self.events.append("remote-inventory")
        return tuple(SecretStr(value) for value in self.remote_tokens)

    def mint_dataset_service_token(self) -> SecretStr:
        self.events.append("remote-mint")
        self.remote_tokens = (self.mint_token,)
        if self.mint_error is not None:
            raise self.mint_error
        return SecretStr(self.mint_token)


def _prepare(
    module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    refs: tuple[uuid.UUID, ...],
) -> None:
    monkeypatch.setattr(module, "_preflight_target", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        module,
        "_acquire_workspace_lock",
        lambda *_args, **_kwargs: None,
        raising=False,
    )
    monkeypatch.setattr(module, "_lock_target", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        module,
        "_assert_dify_workspace_ownership",
        lambda *_args, **_kwargs: None,
        raising=False,
    )
    monkeypatch.setattr(module, "_active_product_secret_refs", lambda *_args, **_kwargs: refs)


def test_fresh_bootstrap_initializes_once_and_stores_service_token_atomically(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(events)
    client = _Client(events, setup_state=DifyOwnerSetupState.NOT_STARTED)
    _prepare(module, monkeypatch, ())

    receipt = module._execute(
        _args(),
        session_factory=_factory(events),
        secret_store=store,
        client=client,
        owner_password=SecretStr("o" * 32),
    )

    assert events[:5] == [
        "owner-state",
        "owner-state",
        "owner-create",
        "owner-login",
        "remote-inventory",
    ]
    assert events.index("remote-mint") < events.index("secret-store") < events.index("commit")
    assert receipt["owner"] == "INITIALIZED"
    assert receipt["service_credential"] == "INITIALIZED"
    serialized = module._serialize_receipt(receipt)
    assert "minted-dataset-token" not in serialized
    assert "o" * 32 not in serialized
    audit_event = next(value for value in events if hasattr(value, "event_type"))
    assert audit_event.event_type == "runtime.dify.service_credential.reconciled"
    assert "token" not in json.dumps(audit_event.payload).lower()


def test_target_is_locked_before_any_runtime_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(events)
    client = _Client(events, setup_state=DifyOwnerSetupState.NOT_STARTED)
    monkeypatch.setattr(
        module,
        "_preflight_target",
        lambda *_args, **_kwargs: events.append("target-preflight"),
    )
    monkeypatch.setattr(
        module,
        "_acquire_workspace_lock",
        lambda *_args, **_kwargs: events.append("workspace-lock"),
    )
    monkeypatch.setattr(
        module,
        "_lock_target",
        lambda *_args, **_kwargs: events.append("target-lock"),
    )
    monkeypatch.setattr(
        module,
        "_assert_dify_workspace_ownership",
        lambda *_args, **_kwargs: events.append("ownership-check"),
    )
    monkeypatch.setattr(
        module,
        "_active_product_secret_refs",
        lambda *_args, **_kwargs: (),
    )

    module._execute(
        _args(),
        session_factory=_factory(events),
        secret_store=store,
        client=client,
        owner_password=SecretStr("o" * 32),
    )

    assert events.index("target-preflight") < events.index("target-lock")
    assert events.index("target-lock") < events.index("owner-create")
    assert events.index("target-lock") < events.index("remote-mint")


def test_readiness_retries_only_unavailable_then_rereads_state_under_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(events)
    client = _Client(
        events,
        setup_sequence=[
            RuntimeAdapterError(RuntimeAdapterErrorCode.UNAVAILABLE),
            RuntimeAdapterError(RuntimeAdapterErrorCode.UNAVAILABLE),
            DifyOwnerSetupState.NOT_STARTED,
            DifyOwnerSetupState.NOT_STARTED,
        ],
    )
    monkeypatch.setattr(
        module,
        "_preflight_target",
        lambda *_args, **_kwargs: events.append("target-preflight"),
    )
    monkeypatch.setattr(
        module,
        "_acquire_workspace_lock",
        lambda *_args, **_kwargs: events.append("workspace-lock"),
        raising=False,
    )
    monkeypatch.setattr(
        module,
        "_lock_target",
        lambda *_args, **_kwargs: events.append("target-lock"),
    )
    monkeypatch.setattr(
        module,
        "_assert_dify_workspace_ownership",
        lambda *_args, **_kwargs: events.append("ownership-check"),
        raising=False,
    )
    monkeypatch.setattr(
        module,
        "_active_product_secret_refs",
        lambda *_args, **_kwargs: (),
    )
    now = [0.0]

    def sleep(seconds: float) -> None:
        events.append(("sleep", seconds))
        now[0] += seconds

    module._execute(
        _args(),
        session_factory=_factory(events),
        secret_store=store,
        client=client,
        owner_password=SecretStr("o" * 32),
        readiness_timeout_seconds=6,
        readiness_retry_interval_seconds=2,
        monotonic=lambda: now[0],
        sleeper=sleep,
    )

    assert events.count("owner-state") == 4
    assert events.count(("sleep", 2)) == 2
    assert events.index("owner-state") < events.index("workspace-lock")
    assert events.index("target-lock") < events.index("owner-create")
    assert events.index("ownership-check") < events.index("owner-create")


def test_readiness_timeout_has_no_runtime_or_product_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(events)
    client = _Client(
        events,
        setup_sequence=[RuntimeAdapterError(RuntimeAdapterErrorCode.UNAVAILABLE)] * 4,
    )
    _prepare(module, monkeypatch, ())
    monkeypatch.setattr(
        module,
        "_acquire_workspace_lock",
        lambda *_args, **_kwargs: events.append("workspace-lock"),
    )
    monkeypatch.setattr(
        module,
        "_assert_dify_workspace_ownership",
        lambda *_args, **_kwargs: events.append("ownership-check"),
    )
    now = [0.0]

    def sleep(seconds: float) -> None:
        events.append(("sleep", seconds))
        now[0] += seconds

    with pytest.raises(module.IntegratedBootstrapStop) as exc_info:
        module._execute(
            _args(),
            session_factory=_factory(events),
            secret_store=store,
            client=client,
            owner_password=SecretStr("o" * 32),
            readiness_timeout_seconds=4,
            readiness_retry_interval_seconds=2,
            monotonic=lambda: now[0],
            sleeper=sleep,
        )

    assert exc_info.value.code == "DIFY_OWNER_READINESS_TIMEOUT"
    assert "workspace-lock" not in events
    assert "target-lock" not in events
    assert "owner-create" not in events
    assert "remote-mint" not in events
    assert "secret-store" not in events


def test_readiness_schema_drift_stops_without_retry_or_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(events)
    client = _Client(
        events,
        setup_sequence=[RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)],
    )
    _prepare(module, monkeypatch, ())
    monkeypatch.setattr(
        module,
        "_acquire_workspace_lock",
        lambda *_args, **_kwargs: events.append("workspace-lock"),
    )
    monkeypatch.setattr(
        module,
        "_assert_dify_workspace_ownership",
        lambda *_args, **_kwargs: events.append("ownership-check"),
    )

    with pytest.raises(module.IntegratedBootstrapStop) as exc_info:
        module._execute(
            _args(),
            session_factory=_factory(events),
            secret_store=store,
            client=client,
            owner_password=SecretStr("o" * 32),
            readiness_timeout_seconds=4,
            readiness_retry_interval_seconds=2,
            monotonic=lambda: 0.0,
            sleeper=lambda seconds: events.append(("sleep", seconds)),
        )

    assert exc_info.value.code == "DIFY_OWNER_STATE_UNAVAILABLE"
    assert events.count("owner-state") == 1
    assert not any(isinstance(event, tuple) and event[0] == "sleep" for event in events)
    assert "workspace-lock" not in events
    assert "owner-create" not in events


def test_readiness_last_request_is_bounded_by_remaining_total_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    now = [0.0]

    class _TimedUnavailableClient(_Client):
        def owner_setup_state(
            self,
            timeout_seconds: float | None = None,
        ) -> DifyOwnerSetupState:
            self.events.append("owner-state")
            self.owner_state_timeouts.append(timeout_seconds)
            assert timeout_seconds is not None
            now[0] += min(1.5, timeout_seconds)
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.UNAVAILABLE)

    store = _Store(events)
    client = _TimedUnavailableClient(events)
    _prepare(module, monkeypatch, ())

    def sleep(seconds: float) -> None:
        events.append(("sleep", seconds))
        now[0] += seconds

    with pytest.raises(module.IntegratedBootstrapStop) as exc_info:
        module._execute(
            _args(),
            session_factory=_factory(events),
            secret_store=store,
            client=client,
            owner_password=SecretStr("o" * 32),
            readiness_timeout_seconds=4,
            readiness_retry_interval_seconds=2,
            monotonic=lambda: now[0],
            sleeper=sleep,
        )

    assert exc_info.value.code == "DIFY_OWNER_READINESS_TIMEOUT"
    assert client.owner_state_timeouts == [4, pytest.approx(0.5)]
    assert now[0] == pytest.approx(4)
    assert "workspace-lock" not in events
    assert "owner-create" not in events


def test_rerun_reuses_exact_product_and_remote_token_without_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(events, existing="stable-dataset-token")
    client = _Client(events, remote_tokens=("stable-dataset-token",))
    _prepare(module, monkeypatch, (store.secret_id,))

    receipt = module._execute(
        _args(),
        session_factory=_factory(events),
        secret_store=store,
        client=client,
        owner_password=SecretStr("o" * 32),
    )

    assert "owner-create" not in events
    assert "remote-mint" not in events
    assert "secret-store" not in events
    assert receipt["service_credential"] == "RECONCILED"


def test_existing_remote_token_is_adopted_without_minting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(events)
    client = _Client(events, remote_tokens=("existing-remote-token",))
    _prepare(module, monkeypatch, ())

    receipt = module._execute(
        _args(),
        session_factory=_factory(events),
        secret_store=store,
        client=client,
        owner_password=SecretStr("o" * 32),
    )

    assert "remote-mint" not in events
    assert store.existing == "existing-remote-token"
    assert receipt["service_credential"] == "RECONCILED"


def test_missing_remote_token_is_recovered_in_place_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(events, existing="stale-product-token")
    client = _Client(events)
    args = _args()
    _prepare(module, monkeypatch, (store.secret_id,))

    first = module._execute(
        args,
        session_factory=_factory(events),
        secret_store=store,
        client=client,
        owner_password=SecretStr("o" * 32),
    )
    first_event = next(value for value in events if hasattr(value, "event_type"))

    assert events.count("remote-mint") == 1
    assert events.count("secret-replace") == 1
    assert "secret-store" not in events
    assert events.index("secret-read") < events.index("remote-mint")
    assert events.index("remote-mint") < events.index("secret-replace") < events.index("commit")
    assert store.existing == "minted-dataset-token"
    assert first["service_credential"] == "RECONCILED"
    assert first_event.tenant_id == args.tenant_id
    assert first_event.deployment_id == args.deployment_id
    assert first_event.payload == {
        "runtime": "DIFY",
        "runtime_version": "1.17.0",
        "result": "REMOTE_MISSING_RECOVERED",
    }
    assert "token" not in json.dumps(first_event.payload).lower()

    mutation_count = len(events)
    second = module._execute(
        args,
        session_factory=_factory(events),
        secret_store=store,
        client=client,
        owner_password=SecretStr("o" * 32),
    )
    second_events = events[mutation_count:]

    assert second["service_credential"] == "RECONCILED"
    assert "remote-mint" not in second_events
    assert "secret-replace" not in second_events
    assert "commit" not in second_events
    assert not any(hasattr(value, "event_type") for value in second_events)


def test_missing_remote_token_requires_readable_product_secret_before_mint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(events, existing="stale-product-token", read_error=ValueError("unreadable"))
    client = _Client(events)
    _prepare(module, monkeypatch, (store.secret_id,))

    with pytest.raises(module.IntegratedBootstrapStop) as exc_info:
        module._execute(
            _args(),
            session_factory=_factory(events),
            secret_store=store,
            client=client,
            owner_password=SecretStr("o" * 32),
        )

    assert exc_info.value.code == "DIFY_SERVICE_TOKEN_PRODUCT_UNAVAILABLE"
    assert "remote-mint" not in events
    assert "secret-replace" not in events
    assert "commit" not in events


def test_ambiguous_missing_remote_mint_reconciles_once_then_replaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(events, existing="stale-product-token")
    client = _Client(
        events,
        mint_token="post-ambiguity-token",
        mint_error=RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE),
    )
    _prepare(module, monkeypatch, (store.secret_id,))

    receipt = module._execute(
        _args(),
        session_factory=_factory(events),
        secret_store=store,
        client=client,
        owner_password=SecretStr("o" * 32),
    )

    assert events.count("remote-mint") == 1
    assert events.count("remote-inventory") == 2
    assert events.count("secret-replace") == 1
    assert store.existing == "post-ambiguity-token"
    assert receipt["service_credential"] == "RECONCILED"


def test_local_replace_failure_after_remote_mint_never_mints_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(
        events,
        existing="stale-product-token",
        replace_error=RuntimeError("local replace failed"),
    )
    client = _Client(events)
    _prepare(module, monkeypatch, (store.secret_id,))

    with pytest.raises(module.IntegratedBootstrapStop) as first_error:
        module._execute(
            _args(),
            session_factory=_factory(events),
            secret_store=store,
            client=client,
            owner_password=SecretStr("o" * 32),
        )
    assert first_error.value.code == "DIFY_SERVICE_TOKEN_RECONCILIATION_FAILED"
    assert events.count("remote-mint") == 1

    store.replace_error = None
    with pytest.raises(module.IntegratedBootstrapStop) as second_error:
        module._execute(
            _args(),
            session_factory=_factory(events),
            secret_store=store,
            client=client,
            owner_password=SecretStr("o" * 32),
        )
    assert second_error.value.code == "DIFY_SERVICE_TOKEN_DRIFT"
    assert events.count("remote-mint") == 1
    assert events.count("secret-replace") == 1


def test_ambiguous_token_mint_reads_inventory_once_and_adopts_exact_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(events)
    client = _Client(
        events,
        mint_token="post-ambiguity-token",
        mint_error=RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE),
    )
    _prepare(module, monkeypatch, ())

    receipt = module._execute(
        _args(),
        session_factory=_factory(events),
        secret_store=store,
        client=client,
        owner_password=SecretStr("o" * 32),
    )

    assert events.count("remote-mint") == 1
    assert events.count("remote-inventory") == 2
    assert store.existing == "post-ambiguity-token"
    assert receipt["service_credential"] == "INITIALIZED"


@pytest.mark.parametrize(
    ("refs_count", "remote_tokens", "stop"),
    [
        (1, ("different-token",), "DIFY_SERVICE_TOKEN_DRIFT"),
        (2, ("stable-dataset-token",), "DIFY_SERVICE_TOKEN_AMBIGUOUS"),
        (0, ("one", "two"), "DIFY_SERVICE_TOKEN_AMBIGUOUS"),
    ],
)
def test_service_token_drift_and_ambiguity_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    refs_count: int,
    remote_tokens: tuple[str, ...],
    stop: str,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(events, existing="stable-dataset-token")
    refs = tuple(store.secret_id if index == 0 else uuid.uuid4() for index in range(refs_count))
    client = _Client(events, remote_tokens=remote_tokens)
    _prepare(module, monkeypatch, refs)

    with pytest.raises(module.IntegratedBootstrapStop) as exc_info:
        module._execute(
            _args(),
            session_factory=_factory(events),
            secret_store=store,
            client=client,
            owner_password=SecretStr("o" * 32),
        )

    assert exc_info.value.code == stop
    assert "remote-mint" not in events
    assert "secret-store" not in events
    assert "commit" not in events


def test_ambiguous_owner_create_is_reconciled_only_by_exact_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(events)
    client = _Client(
        events,
        setup_state=DifyOwnerSetupState.NOT_STARTED,
        remote_tokens=("existing-remote-token",),
        setup_error=RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE),
    )
    _prepare(module, monkeypatch, ())

    receipt = module._execute(
        _args(),
        session_factory=_factory(events),
        secret_store=store,
        client=client,
        owner_password=SecretStr("o" * 32),
    )

    assert events.count("owner-create") == 1
    assert events.count("owner-login") == 1
    assert "remote-mint" not in events
    assert receipt["owner"] == "RECONCILED"


def test_ambiguous_owner_create_without_exact_login_proof_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(events)
    client = _Client(
        events,
        setup_state=DifyOwnerSetupState.NOT_STARTED,
        setup_error=RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE),
        login_error=RuntimeAdapterError(RuntimeAdapterErrorCode.UNAUTHORIZED),
    )
    _prepare(module, monkeypatch, ())

    with pytest.raises(module.IntegratedBootstrapStop) as exc_info:
        module._execute(
            _args(),
            session_factory=_factory(events),
            secret_store=store,
            client=client,
            owner_password=SecretStr("o" * 32),
        )

    assert exc_info.value.code == "DIFY_OWNER_SETUP_AMBIGUOUS"
    assert events.count("owner-create") == 1
    assert events.count("owner-login") == 1
    assert "remote-inventory" not in events


def test_unreviewed_runtime_version_stops_before_target_or_runtime_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    store = _Store(events)
    client = _Client(events)
    args = _args()
    args.runtime_version = "1.18.0"
    _prepare(module, monkeypatch, ())

    with pytest.raises(module.IntegratedBootstrapStop) as exc_info:
        module._execute(
            args,
            session_factory=_factory(events),
            secret_store=store,
            client=client,
            owner_password=SecretStr("o" * 32),
        )

    assert exc_info.value.code == "RUNTIME_TARGET_UNSUPPORTED"
    assert events == []


def test_customer_facing_bootstrap_contract_contains_no_runtime_secret_fields() -> None:
    module = _load_script()

    parser_text = " ".join(action.dest for action in module._parser()._actions)

    assert "dify_owner_password" not in parser_text
    assert "dify_dataset_token" not in parser_text
    assert "dify_app_token" not in parser_text
    assert "dify_console_cookie" not in parser_text


def test_secret_store_dependency_error_is_reduced_to_bounded_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_script()
    events: list[object] = []
    canary = "sensitive-runtime-token-canary"

    class _FailingStore(_Store):
        def store(
            self,
            _db: object,
            tenant_id: uuid.UUID,
            secret_type: str,
            value: str,
        ) -> uuid.UUID:
            raise RuntimeError(f"provider leaked {canary}")

    store = _FailingStore(events)
    client = _Client(events, remote_tokens=("existing-remote-token",))
    _prepare(module, monkeypatch, ())

    with pytest.raises(module.IntegratedBootstrapStop) as exc_info:
        module._execute(
            _args(),
            session_factory=_factory(events),
            secret_store=store,
            client=client,
            owner_password=SecretStr("o" * 32),
        )

    assert exc_info.value.code == "DIFY_SERVICE_TOKEN_RECONCILIATION_FAILED"
    assert canary not in str(exc_info.value)
