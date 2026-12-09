from __future__ import annotations

import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.model_provider_configuration import (
    ACTIVE_SECRET_TYPE,
    CANDIDATE_SECRET_TYPE,
    ModelProviderConfigurationInput,
    build_provider_envelope,
)
from app.model_provider_configuration_service import (
    ModelProviderConfigurationError,
    ModelProviderConfigurationService,
)
from app.models import Deployment, Event, Tenant, secret_records
from app.schemas import ModelProviderConfigurationRequest
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore


def _database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


class Dispatcher:
    def __init__(self, *, accepted: bool = True) -> None:
        self.payloads: list[object] = []
        self.accepted = accepted

    def enqueue_model_provider_admin(self, payload: object) -> bool:
        self.payloads.append(payload)
        return self.accepted


def _envelope(api_key: str, *, model_name: str) -> str:
    return build_provider_envelope(
        ModelProviderConfigurationInput(
            base_url="https://model.example.invalid/v1",
            model_name=model_name,
            context_size=200_000,
            max_output_tokens=4096,
            api_key=api_key,
        )
    )


def test_failed_candidate_correction_retires_old_candidate_and_preserves_lkg() -> None:
    engine = create_engine(_database_url(), pool_pre_ping=True)
    store = LocalEncryptedSecretStore(
        EnvironmentMasterKeyProvider(
            {
                "SECRETSTORE_MASTER_KEY": "BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc",
                "SECRETSTORE_KEY_VERSION": "v1",
            }
        )
    )
    dispatcher = Dispatcher()
    tenant_id = uuid4()
    deployment_id = uuid4()
    actor_id = uuid4()
    try:
        with Session(engine) as db:
            db.add(Tenant(tenant_id=tenant_id, name="Provider recovery", status="ACTIVE"))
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
            active_id = store.store(
                db,
                tenant_id,
                ACTIVE_SECRET_TYPE,
                _envelope("active-lkg-key", model_name="active-model"),
            )
            failed_candidate_id = store.store(
                db,
                tenant_id,
                CANDIDATE_SECRET_TYPE,
                _envelope("failed-candidate-key", model_name="failed-model"),
            )
            db.add(
                Event(
                    event_type="model_provider.configuration.failed",
                    tenant_id=tenant_id,
                    deployment_id=deployment_id,
                    actor_type="USER",
                    actor_id=actor_id,
                    source="model-provider-admin-worker",
                    severity="ERROR",
                    payload={
                        "action": "APPLY",
                        "result": "FAILED",
                        "safe_reason_code": "MODEL_PROVIDER_RUNTIME_REBIND_FAILED",
                        "credential_changed": True,
                    },
                )
            )
            db.commit()

            service = ModelProviderConfigurationService(
                secret_store=store,
                dispatcher_factory=lambda _db: dispatcher,
            )
            response = service.request_update(
                db,
                context=SimpleNamespace(
                    tenant=SimpleNamespace(tenant_id=tenant_id),
                    user=SimpleNamespace(user_id=actor_id),
                ),
                request=ModelProviderConfigurationRequest(
                    base_url="https://model.example.invalid/v1",
                    model_name="active-model",
                    context_size=200_000,
                    max_output_tokens=4096,
                    api_key=None,
                ),
            )

            assert response.status == "QUEUED"
            assert store.read(db, tenant_id, active_id) == _envelope(
                "active-lkg-key", model_name="active-model"
            )
            rows = db.execute(
                select(
                    secret_records.c.secret_id,
                    secret_records.c.secret_type,
                    secret_records.c.status,
                ).where(secret_records.c.tenant_id == tenant_id)
            ).all()
            state = {row.secret_id: (row.secret_type, row.status) for row in rows}
            assert state[active_id] == (ACTIVE_SECRET_TYPE, "ACTIVE")
            assert state[failed_candidate_id] == (CANDIDATE_SECRET_TYPE, "RETIRED")
            replacement_ids = [
                secret_id
                for secret_id, value in state.items()
                if value == (CANDIDATE_SECRET_TYPE, "ACTIVE")
            ]
            assert len(replacement_ids) == 1
            queued = dispatcher.payloads[0]
            assert queued.candidate_secret_id == replacement_ids[0]
            assert queued.credential_changed is False
            assert store.read(db, tenant_id, replacement_ids[0]) == _envelope(
                "active-lkg-key", model_name="active-model"
            )
    finally:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "TRUNCATE TABLE events, secret_records, deployments, tenants CASCADE"
                )
            )
        engine.dispose()


def test_failed_candidate_correction_rolls_back_when_enqueue_is_rejected() -> None:
    engine = create_engine(_database_url(), pool_pre_ping=True)
    store = LocalEncryptedSecretStore(
        EnvironmentMasterKeyProvider(
            {
                "SECRETSTORE_MASTER_KEY": "BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc",
                "SECRETSTORE_KEY_VERSION": "v1",
            }
        )
    )
    dispatcher = Dispatcher(accepted=False)
    tenant_id = uuid4()
    deployment_id = uuid4()
    actor_id = uuid4()
    try:
        with Session(engine) as db:
            db.add(Tenant(tenant_id=tenant_id, name="Provider rollback", status="ACTIVE"))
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
            active_id = store.store(
                db,
                tenant_id,
                ACTIVE_SECRET_TYPE,
                _envelope("active-lkg-key", model_name="active-model"),
            )
            failed_candidate_id = store.store(
                db,
                tenant_id,
                CANDIDATE_SECRET_TYPE,
                _envelope("failed-candidate-key", model_name="failed-model"),
            )
            db.add(
                Event(
                    event_type="model_provider.configuration.failed",
                    tenant_id=tenant_id,
                    deployment_id=deployment_id,
                    actor_type="USER",
                    actor_id=actor_id,
                    source="model-provider-admin-worker",
                    severity="ERROR",
                    payload={
                        "action": "APPLY",
                        "result": "FAILED",
                        "safe_reason_code": "MODEL_PROVIDER_RUNTIME_REBIND_FAILED",
                        "credential_changed": True,
                    },
                )
            )
            db.commit()

            service = ModelProviderConfigurationService(
                secret_store=store,
                dispatcher_factory=lambda _db: dispatcher,
            )
            with pytest.raises(ModelProviderConfigurationError) as exc_info:
                service.request_update(
                    db,
                    context=SimpleNamespace(
                        tenant=SimpleNamespace(tenant_id=tenant_id),
                        user=SimpleNamespace(user_id=actor_id),
                    ),
                    request=ModelProviderConfigurationRequest(
                        base_url="https://model.example.invalid/v1",
                        model_name="active-model",
                        context_size=200_000,
                        max_output_tokens=4096,
                        api_key=None,
                    ),
                )
            assert exc_info.value.code == "MODEL_PROVIDER_OPERATION_DUPLICATE"

            rows = db.execute(
                select(
                    secret_records.c.secret_id,
                    secret_records.c.secret_type,
                    secret_records.c.status,
                ).where(secret_records.c.tenant_id == tenant_id)
            ).all()
            state = {row.secret_id: (row.secret_type, row.status) for row in rows}
            assert state == {
                active_id: (ACTIVE_SECRET_TYPE, "ACTIVE"),
                failed_candidate_id: (CANDIDATE_SECRET_TYPE, "ACTIVE"),
            }
    finally:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "TRUNCATE TABLE events, secret_records, deployments, tenants CASCADE"
                )
            )
        engine.dispose()
