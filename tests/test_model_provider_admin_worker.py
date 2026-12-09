from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.background_jobs import ModelProviderAdminJobPayload
from app.model_provider_admin_worker import (
    ModelProviderAdminJobHandler,
    ModelProviderAdminProcessFailed,
    ModelProviderAdminProcessor,
    ModelProviderAdminWorkerError,
)
from app.model_provider_configuration import (
    ACTIVE_SECRET_TYPE,
    CANDIDATE_SECRET_TYPE,
    ModelProviderConfigurationInput,
    build_provider_envelope,
)


class Session:
    def __init__(self) -> None:
        self.added: list[object] = []
        self.commits = 0
        self.rollbacks = 0

    def add(self, value: object) -> None:
        self.added.append(value)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


@contextmanager
def session_factory(session: Session):
    yield session


class Store:
    def __init__(self, values: dict[UUID, str]) -> None:
        self.values = values
        self.reads: list[tuple[UUID, UUID]] = []
        self.replacements: list[tuple[UUID, UUID, str]] = []

    def read(self, _db, tenant_id: UUID, secret_id: UUID) -> str:
        self.reads.append((tenant_id, secret_id))
        return self.values[secret_id]

    def replace(self, _db, tenant_id: UUID, secret_id: UUID, value: str) -> None:
        self.replacements.append((tenant_id, secret_id, value))
        self.values[secret_id] = value


class Client:
    def __init__(self, *, fail_rebind: bool = False) -> None:
        self.events: list[tuple[str, object]] = []
        self.fail_rebind = fail_rebind

    def validate_model_provider_plugin_identity(self, **kwargs) -> None:
        self.events.append(("plugin", kwargs))

    def validate_model_credentials(self, target, credentials) -> None:
        self.events.append(("credential-validate", target))

    def validate_bound_model_credential(self, target, credentials) -> None:
        self.events.append(("bound-validate", target))

    def rebind_model_credential(self, target, credentials):
        self.events.append(("rebind", target))
        if self.fail_rebind:
            raise RuntimeError("provider-secret-sentinel")
        return SimpleNamespace(credential_id=str(uuid4()))


class Processor(ModelProviderAdminProcessor):
    def __init__(self, *, session: Session, store: Store, client: Client, active_id: UUID) -> None:
        super().__init__(
            session_factory=lambda: session_factory(session),
            secret_store=store,
            client_factory=lambda: client,
        )
        self.active_id = active_id
        self.promotions: list[tuple[UUID, UUID]] = []

    def _preflight(self, _db, payload) -> None:
        pass

    def _secret_type(self, _db, *, tenant_id: UUID, secret_id: UUID) -> str:
        return CANDIDATE_SECRET_TYPE

    def _active_secret_ref(self, _db, *, tenant_id: UUID) -> UUID:
        return self.active_id

    def _promote_candidate(self, db, *, tenant_id: UUID, active_id: UUID, candidate_id: UUID, encoded: str) -> None:
        self._secret_store.replace(db, tenant_id, active_id, encoded)
        self.promotions.append((active_id, candidate_id))


def envelope(secret: str, *, endpoint_model_name: str | None = None, runtime_profile: str = "STRICT") -> str:
    return build_provider_envelope(
        ModelProviderConfigurationInput(
            base_url="https://model.example.invalid/v1",
            model_name="ai-box",
            endpoint_model_name=endpoint_model_name,
            context_size=200_000,
            max_output_tokens=4096,
            api_key=secret,
            runtime_profile=runtime_profile,
        )
    )


def payload(
    candidate_id: UUID,
    *,
    credential_changed: bool = True,
) -> ModelProviderAdminJobPayload:
    return ModelProviderAdminJobPayload(
        action="APPLY",
        tenant_id=uuid4(),
        deployment_id=uuid4(),
        operation_id=uuid4(),
        candidate_secret_id=candidate_id,
        actor_id=uuid4(),
        credential_changed=credential_changed,
    )


@pytest.mark.parametrize("profile", ["STRICT", "MIMO_OFFICIAL_THINKING_DISABLED"])
def test_candidate_is_promoted_only_after_validate_and_rebind(profile: str) -> None:
    active_id = uuid4()
    candidate_id = uuid4()
    session = Session()
    candidate = envelope("new-key", endpoint_model_name="mimo/mimo-v2.5", runtime_profile=profile)
    store = Store({active_id: envelope("old-key"), candidate_id: candidate})
    client = Client()
    processor = Processor(session=session, store=store, client=client, active_id=active_id)

    processor.process(payload(candidate_id))

    names = [name for name, _value in client.events]
    assert names == ["plugin", "credential-validate", "rebind", "bound-validate"]
    assert processor.promotions == [(active_id, candidate_id)]
    assert "new-key" in store.values[active_id]
    assert store.values[active_id] == candidate
    assert session.commits == 1
    assert session.added[-1].event_type == "model_provider.configuration.succeeded"
    assert "new-key" not in str(session.added[-1].payload)


def test_first_active_configuration_is_applied_without_candidate_promotion() -> None:
    active_id = uuid4()
    session = Session()
    store = Store({active_id: envelope("first-key")})
    client = Client()

    class InitialProcessor(Processor):
        def _secret_type(self, _db, *, tenant_id: UUID, secret_id: UUID) -> str:
            return ACTIVE_SECRET_TYPE

        def _active_secret_ref(self, _db, *, tenant_id: UUID) -> UUID:
            raise AssertionError("initial active configuration must not resolve a second secret")

    processor = InitialProcessor(
        session=session,
        store=store,
        client=client,
        active_id=active_id,
    )

    processor.process(payload(active_id))

    assert [name for name, _value in client.events] == [
        "plugin",
        "rebind",
        "bound-validate",
    ]
    assert processor.promotions == []
    assert store.replacements == []
    assert session.added[-1].event_type == "model_provider.configuration.succeeded"


def test_rebind_uses_stable_dify_alias_and_preserves_upstream_route() -> None:
    active_id = uuid4()
    session = Session()
    original = envelope("active-key", endpoint_model_name="auto/best-chat")
    store = Store({active_id: original})

    class CaptureClient(Client):
        def __init__(self) -> None:
            super().__init__()
            self.rebound: tuple[str, str, str] | None = None

        def rebind_model_credential(self, target, credentials):
            self.rebound = (
                target.model,
                credentials["display_name"],
                credentials["endpoint_model_name"],
            )
            return super().rebind_model_credential(target, credentials)

    class ActiveProcessor(Processor):
        def _secret_type(self, _db, *, tenant_id: UUID, secret_id: UUID) -> str:
            return ACTIVE_SECRET_TYPE

    client = CaptureClient()
    processor = ActiveProcessor(session=session, store=store, client=client, active_id=active_id)
    rebind = payload(active_id).model_copy(
        update={"action": "REBIND", "candidate_secret_id": None}
    )

    processor.process(rebind)

    assert client.rebound == ("ai-box", "ai-box", "auto/best-chat")
    assert store.values[active_id] == original
    assert store.replacements == []
    assert session.added[-1].event_type == "model_provider.rebind.succeeded"


@pytest.mark.parametrize("profile", ["STRICT", "MIMO_OFFICIAL_THINKING_DISABLED"])
def test_failed_candidate_rebind_preserves_active_lkg_and_records_safe_failure(profile: str) -> None:
    active_id = uuid4()
    candidate_id = uuid4()
    old = envelope("old-key")
    session = Session()
    store = Store({active_id: old, candidate_id: envelope("new-key", endpoint_model_name="mimo/mimo-v2.5", runtime_profile=profile)})
    client = Client(fail_rebind=True)
    processor = Processor(session=session, store=store, client=client, active_id=active_id)
    target = payload(candidate_id)

    with pytest.raises(ModelProviderAdminProcessFailed) as exc_info:
        processor.process(target)

    assert exc_info.value.code == "MODEL_PROVIDER_RUNTIME_REBIND_FAILED"
    assert store.values[active_id] == old
    assert processor.promotions == []
    assert "provider-secret-sentinel" not in str(exc_info.value)
    failure = session.added[-1]
    assert failure.event_type == "model_provider.configuration.failed"
    assert failure.payload["safe_reason_code"] == "MODEL_PROVIDER_RUNTIME_REBIND_FAILED"
    assert "new-key" not in str(failure.payload)


@pytest.mark.parametrize("failed", [False, True])
def test_terminal_audit_preserves_exact_config_only_credential_change_flag(
    failed: bool,
) -> None:
    active_id = uuid4()
    candidate_id = uuid4()
    session = Session()
    store = Store({active_id: envelope("same-key"), candidate_id: envelope("same-key")})
    client = Client(fail_rebind=failed)
    processor = Processor(session=session, store=store, client=client, active_id=active_id)
    target = payload(candidate_id, credential_changed=False)

    if failed:
        with pytest.raises(ModelProviderAdminProcessFailed):
            processor.process(target)
    else:
        processor.process(target)

    assert session.added[-1].payload["credential_changed"] is False


def test_validate_is_read_only_and_uses_active_secret() -> None:
    active_id = uuid4()
    session = Session()
    store = Store({active_id: envelope("active-key")})
    client = Client()
    processor = Processor(session=session, store=store, client=client, active_id=active_id)
    target = payload(active_id).model_copy(update={"action": "VALIDATE", "candidate_secret_id": None})

    processor.process(target)

    assert [name for name, _value in client.events] == ["plugin", "bound-validate"]
    assert store.replacements == []
    assert processor.promotions == []
    assert session.added[-1].event_type == "model_provider.validation.succeeded"


def test_worker_handler_holds_terminal_failure_without_retry() -> None:
    class FailingProcessor:
        def process(self, _payload) -> None:
            raise ModelProviderAdminProcessFailed("MODEL_PROVIDER_RUNTIME_REBIND_FAILED")

    target = payload(uuid4())
    handler = ModelProviderAdminJobHandler(FailingProcessor())

    with pytest.raises(ModelProviderAdminWorkerError) as exc_info:
        asyncio.run(handler(SimpleNamespace(payload=target.to_bytes())))

    assert exc_info.value.code == "MODEL_PROVIDER_RUNTIME_REBIND_FAILED"
    assert not hasattr(exc_info.value, "retry_delay")
