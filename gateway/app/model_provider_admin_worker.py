from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from contextlib import AbstractContextManager, asynccontextmanager
from typing import Any, AsyncIterator
from typing import Protocol
from uuid import UUID

import psycopg
from pgqueuer import PgQueuer
from pgqueuer.adapters.drivers.psycopg import PsycopgDriver
from pgqueuer.adapters.persistence.qb import (
    QueryBuilderEnvironment,
    QueryQueueBuilder,
    QuerySchedulerBuilder,
)
from pgqueuer.domain.settings import DBSettings
from pgqueuer.models import Job
from pgqueuer.queries import Queries
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.orm import sessionmaker

from app.background_jobs import ModelProviderAdminJobPayload
from app.dify_answer_runtime_bootstrap import (
    DifyAnswerRuntimeBootstrapClient,
    DifyModelCredentialTarget,
)
from app.config import (
    ModelProviderAdminWorkerSettings,
    get_model_provider_admin_worker_settings,
)
from app.model_provider_configuration import (
    ACTIVE_SECRET_TYPE,
    CANDIDATE_SECRET_TYPE,
    PLUGIN_UNIQUE_IDENTIFIER,
    PLUGIN_VERSION,
    PROVIDER_ID,
    dify_credentials,
    parse_provider_envelope,
)
from app.models import Deployment, Event, Tenant, secret_records
from app.pgqueuer_runtime import MODEL_PROVIDER_ADMIN_ENTRYPOINT, PGQUEUER_SCHEMA
from app.secret_store import (
    EnvironmentMasterKeyProvider,
    LocalEncryptedSecretStore,
    SecretStore,
)


_SAFE_CODE_PATTERN = re.compile(r"^[A-Z0-9_:-]{1,200}$")
_DIFY_RUNTIME_VERSION = "1.17.0"
_DIFY_ADMIN_EMAIL = "runtime-smoke@aibox.invalid"


class ModelProviderAdminProcessFailed(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("Model provider administration failed.")


class ModelProviderAdminWorkerError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code if _SAFE_CODE_PATTERN.fullmatch(code) else "WORKER:INVALID_FAILURE_CODE"
        super().__init__("Model provider administration worker failed.")


class SessionFactory(Protocol):
    def __call__(self) -> AbstractContextManager[Session]: ...


ClientFactory = Callable[[], DifyAnswerRuntimeBootstrapClient]


class ModelProviderAdminProcessor:
    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        secret_store: SecretStore,
        client_factory: ClientFactory,
    ) -> None:
        self._session_factory = session_factory
        self._secret_store = secret_store
        self._client_factory = client_factory

    @staticmethod
    def _preflight(db: Session, payload: ModelProviderAdminJobPayload) -> None:
        tenant = db.scalar(
            select(Tenant).where(
                Tenant.tenant_id == payload.tenant_id,
                Tenant.status == "ACTIVE",
            )
        )
        deployment = db.scalar(
            select(Deployment).where(
                Deployment.tenant_id == payload.tenant_id,
                Deployment.deployment_id == payload.deployment_id,
                Deployment.lifecycle_status == "ACTIVE",
            )
        )
        if tenant is None or deployment is None:
            raise ModelProviderAdminProcessFailed("MODEL_PROVIDER_TARGET_UNAVAILABLE")

    @staticmethod
    def _secret_type(
        db: Session,
        *,
        tenant_id: UUID,
        secret_id: UUID,
    ) -> str:
        value = db.scalar(
            select(secret_records.c.secret_type).where(
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_id == secret_id,
                secret_records.c.status == "ACTIVE",
                secret_records.c.secret_type.in_(
                    (ACTIVE_SECRET_TYPE, CANDIDATE_SECRET_TYPE)
                ),
            )
        )
        if value not in {ACTIVE_SECRET_TYPE, CANDIDATE_SECRET_TYPE}:
            raise ModelProviderAdminProcessFailed(
                "MODEL_PROVIDER_CREDENTIAL_CUSTODY_UNAVAILABLE"
            )
        return str(value)

    @staticmethod
    def _active_secret_ref(db: Session, *, tenant_id: UUID) -> UUID:
        values = tuple(
            db.scalars(
                select(secret_records.c.secret_id).where(
                    secret_records.c.tenant_id == tenant_id,
                    secret_records.c.secret_type == ACTIVE_SECRET_TYPE,
                    secret_records.c.status == "ACTIVE",
                )
            ).all()
        )
        if len(values) != 1 or not isinstance(values[0], UUID):
            raise ModelProviderAdminProcessFailed(
                "MODEL_PROVIDER_CREDENTIAL_CUSTODY_UNAVAILABLE"
            )
        return values[0]

    def _promote_candidate(
        self,
        db: Session,
        *,
        tenant_id: UUID,
        active_id: UUID,
        candidate_id: UUID,
        encoded: str,
    ) -> None:
        self._secret_store.replace(db, tenant_id, active_id, encoded)
        result = db.execute(
            update(secret_records)
            .where(
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_id == candidate_id,
                secret_records.c.secret_type == CANDIDATE_SECRET_TYPE,
                secret_records.c.status == "ACTIVE",
            )
            .values(status="RETIRED")
        )
        if result.rowcount != 1:
            raise ModelProviderAdminProcessFailed(
                "MODEL_PROVIDER_CANDIDATE_PROMOTION_FAILED"
            )

    @staticmethod
    def _target(secret_id: UUID, model_name: str) -> DifyModelCredentialTarget:
        return DifyModelCredentialTarget(
            provider=PROVIDER_ID,
            model=model_name,
            model_type="llm",
            credential_name=f"aibox-{secret_id.hex[:16]}",
        )

    @staticmethod
    def _event(
        payload: ModelProviderAdminJobPayload,
        *,
        result: str,
        reason_code: str | None,
    ) -> Event:
        namespace = {
            "APPLY": "configuration",
            "VALIDATE": "validation",
            "REBIND": "rebind",
        }[payload.action]
        return Event(
            event_type=f"model_provider.{namespace}.{result.lower()}",
            tenant_id=payload.tenant_id,
            deployment_id=payload.deployment_id,
            actor_type="USER",
            actor_id=payload.actor_id,
            source="model-provider-admin-worker",
            severity="INFO" if result == "SUCCEEDED" else "ERROR",
            correlation_id=payload.operation_id.hex,
            payload={
                "action": payload.action,
                "result": result,
                "safe_reason_code": reason_code,
                "credential_changed": payload.credential_changed,
            },
        )

    def _record_failure(
        self,
        db: Session,
        payload: ModelProviderAdminJobPayload,
        code: str,
    ) -> None:
        try:
            db.rollback()
            db.add(self._event(payload, result="FAILED", reason_code=code))
            db.commit()
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass

    def process(self, payload: ModelProviderAdminJobPayload) -> None:
        with self._session_factory() as db:
            try:
                self._preflight(db, payload)
                if payload.action == "APPLY":
                    if payload.candidate_secret_id is None:
                        raise ModelProviderAdminProcessFailed(
                            "MODEL_PROVIDER_CREDENTIAL_CUSTODY_UNAVAILABLE"
                        )
                    configuration_id = payload.candidate_secret_id
                else:
                    if payload.candidate_secret_id is not None:
                        raise ModelProviderAdminProcessFailed(
                            "MODEL_PROVIDER_JOB_INVALID"
                        )
                    configuration_id = self._active_secret_ref(
                        db, tenant_id=payload.tenant_id
                    )

                secret_type = self._secret_type(
                    db,
                    tenant_id=payload.tenant_id,
                    secret_id=configuration_id,
                )
                encoded = self._secret_store.read(
                    db, payload.tenant_id, configuration_id
                )
                configuration = parse_provider_envelope(encoded)
                credentials = dify_credentials(configuration)
                client = self._client_factory()
                client.validate_model_provider_plugin_identity(
                    provider=PROVIDER_ID,
                    version=PLUGIN_VERSION,
                    plugin_unique_identifier=PLUGIN_UNIQUE_IDENTIFIER,
                )

                if payload.action == "VALIDATE":
                    client.validate_bound_model_credential(
                        self._target(configuration_id, configuration.model_name),
                        credentials,
                    )
                else:
                    if secret_type == CANDIDATE_SECRET_TYPE:
                        active_id = self._active_secret_ref(
                            db, tenant_id=payload.tenant_id
                        )
                        client.validate_model_credentials(
                            self._target(active_id, configuration.model_name),
                            credentials,
                        )
                        target = self._target(active_id, configuration.model_name)
                    else:
                        active_id = configuration_id
                        target = self._target(active_id, configuration.model_name)
                    client.rebind_model_credential(target, credentials)
                    client.validate_bound_model_credential(target, credentials)
                    if secret_type == CANDIDATE_SECRET_TYPE:
                        self._promote_candidate(
                            db,
                            tenant_id=payload.tenant_id,
                            active_id=active_id,
                            candidate_id=configuration_id,
                            encoded=encoded,
                        )

                db.add(self._event(payload, result="SUCCEEDED", reason_code=None))
                db.commit()
            except ModelProviderAdminProcessFailed as exc:
                self._record_failure(db, payload, exc.code)
                raise
            except Exception:
                code = "MODEL_PROVIDER_RUNTIME_REBIND_FAILED"
                self._record_failure(db, payload, code)
                raise ModelProviderAdminProcessFailed(code) from None


class ModelProviderAdminJobHandler:
    def __init__(self, processor: object) -> None:
        self._processor = processor

    async def __call__(self, job: Job) -> None:
        try:
            if job.payload is None:
                raise ValueError("payload is required")
            payload = ModelProviderAdminJobPayload.from_bytes(job.payload)
        except Exception:
            raise ModelProviderAdminWorkerError("WORKER:INVALID_PAYLOAD") from None
        try:
            await asyncio.to_thread(self._processor.process, payload)  # type: ignore[attr-defined]
        except ModelProviderAdminProcessFailed as exc:
            raise ModelProviderAdminWorkerError(exc.code) from None
        except Exception:
            raise ModelProviderAdminWorkerError("WORKER:UNEXPECTED") from None


def register_model_provider_admin_entrypoint(
    pgqueuer: Any,
    handler: ModelProviderAdminJobHandler,
) -> Any:
    @pgqueuer.entrypoint(
        MODEL_PROVIDER_ADMIN_ENTRYPOINT,
        concurrency_limit=1,
        on_failure="hold",
    )
    async def model_provider_admin(job: Job) -> None:
        await handler(job)

    return model_provider_admin


def _client_factory(settings: ModelProviderAdminWorkerSettings) -> DifyAnswerRuntimeBootstrapClient:
    client = DifyAnswerRuntimeBootstrapClient(
        base_url=settings.dify_internal_url,
        runtime_version=_DIFY_RUNTIME_VERSION,
        timeout_seconds=20,
    )
    client.login(
        _DIFY_ADMIN_EMAIL,
        SecretStr(settings.dify_runtime_admin_password.get_secret_value()),
    )
    return client


def build_model_provider_admin_processor(
    settings: ModelProviderAdminWorkerSettings | None = None,
) -> ModelProviderAdminProcessor:
    worker_settings = settings or get_model_provider_admin_worker_settings()
    factory = sessionmaker(
        bind=create_engine(worker_settings.database_url, pool_pre_ping=True, future=True),
        autoflush=False,
        expire_on_commit=False,
    )
    return ModelProviderAdminProcessor(
        session_factory=factory,
        secret_store=LocalEncryptedSecretStore(EnvironmentMasterKeyProvider()),
        client_factory=lambda: _client_factory(worker_settings),
    )


def _psycopg_database_url(settings: ModelProviderAdminWorkerSettings) -> str:
    return settings.database_url.render_as_string(hide_password=False).replace(
        "postgresql+psycopg://",
        "postgresql://",
        1,
    )


@asynccontextmanager
async def worker_factory() -> AsyncIterator[PgQueuer]:
    settings = get_model_provider_admin_worker_settings()
    processor = build_model_provider_admin_processor(settings)
    queue_settings = DBSettings(db_schema=PGQUEUER_SCHEMA)
    connection = await psycopg.AsyncConnection.connect(
        _psycopg_database_url(settings),
        autocommit=True,
        application_name="aibox-model-provider-admin-worker",
    )
    driver = PsycopgDriver(connection)
    queries = Queries(
        driver=driver,
        qbe=QueryBuilderEnvironment(settings=queue_settings),
        qbq=QueryQueueBuilder(settings=queue_settings),
        qbs=QuerySchedulerBuilder(settings=queue_settings),
    )
    pgqueuer = PgQueuer(driver, channel=queue_settings.channel, queries=queries)
    register_model_provider_admin_entrypoint(
        pgqueuer,
        ModelProviderAdminJobHandler(processor),
    )
    try:
        async with driver:
            yield pgqueuer
    finally:
        await connection.close()
