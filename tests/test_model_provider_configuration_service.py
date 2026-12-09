from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from uuid import UUID, uuid4
import os

import pytest

from app.model_provider_configuration import (
    ACTIVE_SECRET_TYPE,
    CANDIDATE_SECRET_TYPE,
    ModelProviderConfigurationInput,
    build_provider_envelope,
    parse_provider_envelope,
)
from app.model_provider_configuration_service import (
    _LastStatus,
    ModelProviderConfigurationError,
    ModelProviderConfigurationService,
)
from app.schemas import ModelProviderConfigurationRequest


@pytest.mark.skipif(os.getenv("RUN_DATABASE_INTEGRATION") != "1", reason="PostgreSQL integration required")
@pytest.mark.parametrize("profile_change", [False, True])
def test_postgresql_profile_update_preserves_custody_and_enforces_profile_only(profile_change: bool) -> None:
    from sqlalchemy import create_engine, select, text
    from sqlalchemy.orm import Session
    from app.models import Deployment, Tenant, secret_records
    from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore
    engine = create_engine(
        f"postgresql+psycopg://{os.environ.get('POSTGRES_USER', 'aibox')}:"
        f"{os.environ.get('POSTGRES_PASSWORD', 'test-only')}@"
        f"{os.environ.get('POSTGRES_HOST', 'localhost')}:{os.environ.get('POSTGRES_PORT', '5432')}/"
        f"{os.environ.get('POSTGRES_DB', 'aibox')}",
    )
    tenant_id = uuid4()
    store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider({
        "SECRETSTORE_MASTER_KEY": "BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc", "SECRETSTORE_KEY_VERSION": "v1",
    }))
    configuration = ModelProviderConfigurationInput(
        base_url="https://example.invalid/v1", model_name="ai-box",
        endpoint_model_name="mimo/mimo-v2.5", context_size=8192,
        max_output_tokens=1024, api_key="test-only", runtime_profile="MIMO_OFFICIAL_THINKING_DISABLED",
    )
    original = build_provider_envelope(configuration)
    try:
        with Session(engine) as db:
            db.add(Tenant(tenant_id=tenant_id, name="Profile update fixture", status="ACTIVE"))
            db.flush()
            db.add(Deployment(tenant_id=tenant_id, deployment_mode="ON_SITE", environment="TEST", lifecycle_status="ACTIVE"))
            active_id = store.store(db, tenant_id, ACTIVE_SECRET_TYPE, original)
            db.commit()
            dispatcher = Dispatcher()
            service = ModelProviderConfigurationService(secret_store=store, dispatcher_factory=lambda _db: dispatcher)
            fields = dict(base_url=configuration.base_url, model_name=configuration.model_name,
                          context_size=configuration.context_size, max_output_tokens=configuration.max_output_tokens)
            if profile_change:
                fields.update(runtime_profile="STRICT", context_size=9000)
                with pytest.raises(ModelProviderConfigurationError) as error:
                    service.request_update(db, context=context(tenant_id), request=ModelProviderConfigurationRequest(**fields))
                assert error.value.code == "MODEL_PROVIDER_CONFIGURATION_INVALID"
                db.rollback()
                assert service._candidate_secret_refs(db, tenant_id=tenant_id) == ()
                fields["context_size"] = configuration.context_size
            service.request_update(db, context=context(tenant_id), request=ModelProviderConfigurationRequest(**fields))
            candidates = service._candidate_secret_refs(db, tenant_id=tenant_id)
            assert len(candidates) == 1
            saved = parse_provider_envelope(store.read(db, tenant_id, candidates[0]))
            assert saved.runtime_profile == ("STRICT" if profile_change else configuration.runtime_profile)
            assert saved.api_key == configuration.api_key
            assert saved.endpoint_model_name == configuration.endpoint_model_name
            assert store.read(db, tenant_id, active_id) == original
            assert dispatcher.payloads[0].credential_changed is False
    finally:
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM tenants WHERE tenant_id = :tenant_id"), {"tenant_id": tenant_id})
        engine.dispose()


class Store:
    def __init__(self) -> None:
        self.values: dict[tuple[UUID, UUID], tuple[str, str]] = {}
        self.calls: list[tuple[str, UUID, UUID | None, str | None]] = []

    def store(self, _db, tenant_id: UUID, secret_type: str, value: str) -> UUID:
        secret_id = uuid4()
        self.values[(tenant_id, secret_id)] = (secret_type, value)
        self.calls.append(("store", tenant_id, secret_id, secret_type))
        return secret_id

    def read(self, _db, tenant_id: UUID, secret_id: UUID) -> str:
        self.calls.append(("read", tenant_id, secret_id, None))
        return self.values[(tenant_id, secret_id)][1]

    def replace(self, _db, tenant_id: UUID, secret_id: UUID, value: str) -> None:
        secret_type, _old_value = self.values[(tenant_id, secret_id)]
        self.values[(tenant_id, secret_id)] = (secret_type, value)
        self.calls.append(("replace", tenant_id, secret_id, secret_type))


class DB:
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


class Dispatcher:
    def __init__(self, accepted: bool = True) -> None:
        self.accepted = accepted
        self.payloads: list[object] = []

    def enqueue_model_provider_admin(self, payload: object) -> bool:
        self.payloads.append(payload)
        return self.accepted


class Service(ModelProviderConfigurationService):
    def __init__(self, *, store: Store, dispatcher: Dispatcher) -> None:
        super().__init__(secret_store=store, dispatcher_factory=lambda _db: dispatcher)
        self.active: tuple[UUID, ...] = ()
        self.candidate: tuple[UUID, ...] = ()
        self.deployment_id = uuid4()
        self.last_status: _LastStatus | None = None
        self.retired: list[UUID] = []

    def _lock_tenant(self, _db, tenant_id: UUID) -> None:
        assert isinstance(tenant_id, UUID)

    def _active_secret_refs(self, _db, *, tenant_id: UUID) -> tuple[UUID, ...]:
        return self.active

    def _candidate_secret_refs(self, _db, *, tenant_id: UUID) -> tuple[UUID, ...]:
        return self.candidate

    def _current_deployment_id(self, _db, *, tenant_id: UUID) -> UUID:
        return self.deployment_id

    def _last_status(self, _db, *, tenant_id: UUID):
        return self.last_status

    def _retire_candidate(self, _db, *, tenant_id: UUID, candidate_id: UUID) -> None:
        self.retired.append(candidate_id)


def request(*, api_key: str | None = "new-provider-secret") -> ModelProviderConfigurationRequest:
    return ModelProviderConfigurationRequest(
        base_url="https://model.example.invalid/v1",
        model_name="ai-box",
        context_size=200_000,
        max_output_tokens=4096,
        api_key=api_key,
    )


def context(tenant_id: UUID) -> SimpleNamespace:
    return SimpleNamespace(
        tenant=SimpleNamespace(tenant_id=tenant_id),
        user=SimpleNamespace(user_id=uuid4()),
    )


def test_first_configuration_requires_write_only_api_key() -> None:
    tenant_id = uuid4()
    service = Service(store=Store(), dispatcher=Dispatcher())

    with pytest.raises(ModelProviderConfigurationError) as exc_info:
        service.request_update(DB(), context=context(tenant_id), request=request(api_key=None))

    assert exc_info.value.code == "MODEL_PROVIDER_API_KEY_REQUIRED"


@pytest.mark.parametrize("api_key", [None, "replacement-provider-secret"])
def test_active_model_alias_change_requires_generation_replacement_before_any_secret_write(
    api_key: str | None,
) -> None:
    tenant_id = uuid4()
    store = Store()
    dispatcher = Dispatcher()
    service = Service(store=store, dispatcher=dispatcher)
    active_id = uuid4()
    store.values[(tenant_id, active_id)] = (
        ACTIVE_SECRET_TYPE,
        build_provider_envelope(
            ModelProviderConfigurationInput(
                base_url="https://model.example.invalid/v1",
                model_name="ai-box",
                endpoint_model_name="auto/best-chat",
                context_size=200_000,
                max_output_tokens=4096,
                api_key="active-provider-secret",
            )
        ),
    )
    service.active = (active_id,)
    db = DB()
    payload = ModelProviderConfigurationRequest(
        base_url="https://model.example.invalid/v1",
        model_name="renamed-ai-box",
        endpoint_model_name="auto/best-chat",
        context_size=200_000,
        max_output_tokens=4096,
        api_key=api_key,
    )

    with pytest.raises(ModelProviderConfigurationError) as exc_info:
        service.request_update(db, context=context(tenant_id), request=payload)

    assert exc_info.value.code == "MODEL_PROVIDER_ALIAS_CHANGE_REQUIRES_REPLACEMENT"
    assert [call for call in store.calls if call[0] in {"store", "replace"}] == []
    assert dispatcher.payloads == []
    assert db.commits == 0


def test_admin_update_preserves_stable_dify_alias_with_distinct_upstream_route() -> None:
    tenant_id = uuid4()
    store = Store()
    service = Service(store=store, dispatcher=Dispatcher())
    payload = ModelProviderConfigurationRequest(
        base_url="https://model.example.invalid/v1",
        model_name="ai-box",
        endpoint_model_name="auto/best-chat",
        context_size=200_000,
        max_output_tokens=4096,
        api_key="provider-secret-sentinel",
    )

    service.request_update(DB(), context=context(tenant_id), request=payload)

    saved = [call for call in store.calls if call[0] == "store"]
    assert len(saved) == 1
    secret_id = saved[0][2]
    assert secret_id is not None
    restored = parse_provider_envelope(store.values[(tenant_id, secret_id)][1])
    assert restored.model_name == "ai-box"
    assert restored.endpoint_model_name == "auto/best-chat"


@pytest.mark.parametrize("api_key", [None, "rotated-provider-secret"])
def test_legacy_update_preserves_existing_upstream_route_when_alias_unchanged(
    api_key: str | None,
) -> None:
    tenant_id = uuid4()
    store = Store()
    service = Service(store=store, dispatcher=Dispatcher())
    active_id = uuid4()
    active = ModelProviderConfigurationInput(
        base_url="https://model.example.invalid/v1",
        model_name="ai-box",
        endpoint_model_name="auto/best-chat",
        context_size=200_000,
        max_output_tokens=4096,
        api_key="current-provider-secret",
    )
    store.values[(tenant_id, active_id)] = (ACTIVE_SECRET_TYPE, build_provider_envelope(active))
    service.active = (active_id,)

    service.request_update(
        DB(), context=context(tenant_id), request=request(api_key=api_key)
    )

    candidate = [call for call in store.calls if call[0] == "store"]
    assert len(candidate) == 1
    saved_id = candidate[0][2]
    assert saved_id is not None
    restored = parse_provider_envelope(store.values[(tenant_id, saved_id)][1])
    assert restored.model_name == "ai-box"
    assert restored.endpoint_model_name == "auto/best-chat"


def test_update_without_key_reuses_active_secret_and_queues_only_reference() -> None:
    tenant_id = uuid4()
    store = Store()
    dispatcher = Dispatcher()
    service = Service(store=store, dispatcher=dispatcher)
    active_id = uuid4()
    active = ModelProviderConfigurationInput(
        base_url="https://old.example.invalid/v1",
        model_name="ai-box",
        context_size=100_000,
        max_output_tokens=2048,
        api_key="old-provider-secret",
    )
    store.values[(tenant_id, active_id)] = (ACTIVE_SECRET_TYPE, build_provider_envelope(active))
    service.active = (active_id,)
    db = DB()

    response = service.request_update(db, context=context(tenant_id), request=request(api_key=None))

    assert response.status == "QUEUED"
    candidate_calls = [call for call in store.calls if call[0] == "store"]
    assert candidate_calls[0][3] == CANDIDATE_SECRET_TYPE
    candidate_id = candidate_calls[0][2]
    assert candidate_id is not None
    candidate_encoded = store.values[(tenant_id, candidate_id)][1]
    assert "old-provider-secret" in candidate_encoded
    payload = dispatcher.payloads[0]
    assert payload.candidate_secret_id == candidate_id
    assert payload.credential_changed is False
    assert b"old-provider-secret" not in payload.to_bytes()
    assert b"model.example.invalid" not in payload.to_bytes()
    assert db.commits == 1


def test_legacy_update_preserves_active_runtime_profile() -> None:
    tenant_id, active_id = uuid4(), uuid4()
    store = Store()
    service = Service(store=store, dispatcher=Dispatcher())
    active = ModelProviderConfigurationInput(
        base_url="https://model.example.invalid/v1", model_name="ai-box",
        endpoint_model_name="mimo/mimo-v2.5", context_size=200_000,
        max_output_tokens=4096, api_key="current-provider-secret",
        runtime_profile="MIMO_OFFICIAL_THINKING_DISABLED",
    )
    store.values[(tenant_id, active_id)] = (ACTIVE_SECRET_TYPE, build_provider_envelope(active))
    service.active = (active_id,)
    service.request_update(DB(), context=context(tenant_id), request=request(api_key=None))
    saved_id = next(call[2] for call in store.calls if call[0] == "store")
    restored = parse_provider_envelope(store.values[(tenant_id, saved_id)][1])
    assert restored.runtime_profile == active.runtime_profile


def test_profile_only_update_rejects_simultaneous_capacity_change_before_write() -> None:
    tenant_id, active_id = uuid4(), uuid4()
    store = Store()
    service = Service(store=store, dispatcher=Dispatcher())
    active = ModelProviderConfigurationInput(
        base_url="https://model.example.invalid/v1", model_name="ai-box",
        endpoint_model_name="mimo/mimo-v2.5", context_size=200_000,
        max_output_tokens=4096, api_key="current-provider-secret",
    )
    store.values[(tenant_id, active_id)] = (ACTIVE_SECRET_TYPE, build_provider_envelope(active))
    service.active = (active_id,)
    payload = ModelProviderConfigurationRequest.model_validate({
        **request(api_key=None).model_dump(), "runtime_profile": "MIMO_OFFICIAL_THINKING_DISABLED",
        "max_output_tokens": 8192,
    })
    with pytest.raises(ModelProviderConfigurationError, match="Model provider configuration failed"):
        service.request_update(DB(), context=context(tenant_id), request=payload)
    assert not any(call[0] == "store" for call in store.calls)


def test_safe_status_projection_never_exposes_secret_or_ids() -> None:
    tenant_id = uuid4()
    store = Store()
    service = Service(store=store, dispatcher=Dispatcher())
    active_id = uuid4()
    store.values[(tenant_id, active_id)] = (
        ACTIVE_SECRET_TYPE,
        build_provider_envelope(
            ModelProviderConfigurationInput(
                base_url="https://model.example.invalid/v1",
                model_name="ai-box",
                context_size=200_000,
                max_output_tokens=4096,
                api_key="provider-secret-sentinel",
            )
        ),
    )
    service.active = (active_id,)

    response = service.status(DB(), tenant_id=tenant_id)
    rendered = response.model_dump(mode="json")

    assert rendered["configured"] is True
    assert rendered["api_key_configured"] is True
    assert "api_key" not in rendered
    assert "secret_id" not in rendered
    assert "provider-secret-sentinel" not in str(rendered)


def test_ambiguous_active_or_candidate_state_fails_closed() -> None:
    tenant_id = uuid4()
    service = Service(store=Store(), dispatcher=Dispatcher())
    service.active = (uuid4(), uuid4())

    with pytest.raises(ModelProviderConfigurationError) as exc_info:
        service.status(DB(), tenant_id=tenant_id)

    assert exc_info.value.code == "MODEL_PROVIDER_CREDENTIAL_CUSTODY_AMBIGUOUS"


def test_validate_and_rebind_are_blocked_while_configuration_change_is_pending() -> None:
    tenant_id = uuid4()
    dispatcher = Dispatcher()
    service = Service(store=Store(), dispatcher=dispatcher)
    service.active = (uuid4(),)
    service.candidate = (uuid4(),)

    for action in ("VALIDATE", "REBIND"):
        with pytest.raises(ModelProviderConfigurationError) as exc_info:
            service.request_action(DB(), context=context(tenant_id), action=action)
        assert exc_info.value.code == "MODEL_PROVIDER_CHANGE_ALREADY_PENDING"

    assert dispatcher.payloads == []


def test_failed_candidate_can_be_corrected_without_manual_database_repair() -> None:
    tenant_id = uuid4()
    store = Store()
    dispatcher = Dispatcher()
    service = Service(store=store, dispatcher=dispatcher)
    active_id = uuid4()
    failed_candidate_id = uuid4()
    store.values[(tenant_id, active_id)] = (
        ACTIVE_SECRET_TYPE,
        build_provider_envelope(
            ModelProviderConfigurationInput(
                base_url="https://old.example.invalid/v1",
                model_name="ai-box",
                context_size=100_000,
                max_output_tokens=2048,
                api_key="old-provider-secret",
            )
        ),
    )
    store.values[(tenant_id, failed_candidate_id)] = (
        CANDIDATE_SECRET_TYPE,
        build_provider_envelope(
            ModelProviderConfigurationInput(
                base_url="https://failed.example.invalid/v1",
                model_name="failed-model",
                context_size=200_000,
                max_output_tokens=4096,
                api_key="failed-provider-secret",
            )
        ),
    )
    service.active = (active_id,)
    service.candidate = (failed_candidate_id,)
    service.last_status = _LastStatus(
        operation="APPLY",
        status="FAILED",
        error_code="MODEL_PROVIDER_RUNTIME_REBIND_FAILED",
        occurred_at=object(),
    )

    response = service.request_update(
        DB(),
        context=context(tenant_id),
        request=request(api_key="corrected-provider-secret"),
    )

    assert response.status == "QUEUED"
    assert service.retired == [failed_candidate_id]
    assert "old-provider-secret" in store.values[(tenant_id, active_id)][1]
    replacement_stores = [call for call in store.calls if call[0] == "store"]
    assert len(replacement_stores) == 1
    replacement_id = replacement_stores[0][2]
    assert replacement_id not in {None, failed_candidate_id, active_id}
    assert "corrected-provider-secret" in store.values[(tenant_id, replacement_id)][1]
    queued = dispatcher.payloads[0]
    assert queued.candidate_secret_id == replacement_id
    assert queued.credential_changed is True


def test_failed_candidate_correction_without_key_reuses_active_lkg_key() -> None:
    tenant_id = uuid4()
    store = Store()
    dispatcher = Dispatcher()
    service = Service(store=store, dispatcher=dispatcher)
    active_id = uuid4()
    failed_candidate_id = uuid4()
    store.values[(tenant_id, active_id)] = (
        ACTIVE_SECRET_TYPE,
        build_provider_envelope(
            ModelProviderConfigurationInput(
                base_url="https://active.example.invalid/v1",
                model_name="ai-box",
                context_size=100_000,
                max_output_tokens=2048,
                api_key="active-lkg-key",
            )
        ),
    )
    store.values[(tenant_id, failed_candidate_id)] = (
        CANDIDATE_SECRET_TYPE,
        build_provider_envelope(
            ModelProviderConfigurationInput(
                base_url="https://failed.example.invalid/v1",
                model_name="failed-model",
                context_size=200_000,
                max_output_tokens=4096,
                api_key="failed-candidate-key",
            )
        ),
    )
    service.active = (active_id,)
    service.candidate = (failed_candidate_id,)
    service.last_status = _LastStatus(
        operation="APPLY",
        status="FAILED",
        error_code="MODEL_PROVIDER_RUNTIME_REBIND_FAILED",
        occurred_at=object(),
    )

    service.request_update(
        DB(),
        context=context(tenant_id),
        request=request(api_key=None),
    )

    replacement_id = [call for call in store.calls if call[0] == "store"][0][2]
    assert replacement_id is not None
    replacement = store.values[(tenant_id, replacement_id)][1]
    assert "active-lkg-key" in replacement
    assert "failed-candidate-key" not in replacement
    assert dispatcher.payloads[0].credential_changed is False


def test_pending_candidate_still_rejects_concurrent_correction() -> None:
    tenant_id = uuid4()
    dispatcher = Dispatcher()
    service = Service(store=Store(), dispatcher=dispatcher)
    service.active = (uuid4(),)
    service.candidate = (uuid4(),)
    service.last_status = _LastStatus(
        operation="APPLY",
        status="PENDING",
        error_code=None,
        occurred_at=object(),
    )

    with pytest.raises(ModelProviderConfigurationError) as exc_info:
        service.request_update(DB(), context=context(tenant_id), request=request())

    assert exc_info.value.code == "MODEL_PROVIDER_CHANGE_ALREADY_PENDING"
    assert dispatcher.payloads == []
