from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.background_jobs import ModelProviderAdminJobPayload
from app.model_provider_configuration import (
    ACTIVE_SECRET_TYPE,
    CANDIDATE_SECRET_TYPE,
    ModelProviderConfigurationInput,
    build_provider_envelope,
    parse_provider_envelope,
    project_provider_configuration,
)
from app.models import Deployment, Event, Tenant, secret_records
from app.pgqueuer_runtime import PgQueuerBackgroundJobDispatcher
from app.schemas import (
    ModelProviderConfigurationRequest,
    ModelProviderConfigurationResponse,
    ModelProviderOperationResponse,
)
from app.secret_store import SecretStore


class ModelProviderConfigurationError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("Model provider configuration failed.")


@dataclass(frozen=True)
class _LastStatus:
    operation: str
    status: Literal["PENDING", "VALID", "FAILED"]
    error_code: str | None
    occurred_at: object


DispatcherFactory = Callable[[Session], object]


class ModelProviderConfigurationService:
    def __init__(
        self,
        *,
        secret_store: SecretStore,
        dispatcher_factory: DispatcherFactory = PgQueuerBackgroundJobDispatcher,
    ) -> None:
        self._secret_store = secret_store
        self._dispatcher_factory = dispatcher_factory

    @staticmethod
    def _lock_tenant(db: Session, tenant_id: UUID) -> None:
        tenant = db.scalar(
            select(Tenant)
            .where(Tenant.tenant_id == tenant_id, Tenant.status == "ACTIVE")
            .with_for_update()
        )
        if tenant is None:
            raise ModelProviderConfigurationError("MODEL_PROVIDER_TENANT_UNAVAILABLE")

    @staticmethod
    def _secret_refs(
        db: Session,
        *,
        tenant_id: UUID,
        secret_type: str,
    ) -> tuple[UUID, ...]:
        refs = tuple(
            db.scalars(
                select(secret_records.c.secret_id)
                .where(
                    secret_records.c.tenant_id == tenant_id,
                    secret_records.c.secret_type == secret_type,
                    secret_records.c.status == "ACTIVE",
                )
                .order_by(secret_records.c.secret_id)
            ).all()
        )
        if not all(isinstance(ref, UUID) for ref in refs):
            raise ModelProviderConfigurationError(
                "MODEL_PROVIDER_CREDENTIAL_CUSTODY_UNAVAILABLE"
            )
        return refs

    def _active_secret_refs(self, db: Session, *, tenant_id: UUID) -> tuple[UUID, ...]:
        return self._secret_refs(db, tenant_id=tenant_id, secret_type=ACTIVE_SECRET_TYPE)

    def _candidate_secret_refs(self, db: Session, *, tenant_id: UUID) -> tuple[UUID, ...]:
        return self._secret_refs(db, tenant_id=tenant_id, secret_type=CANDIDATE_SECRET_TYPE)

    @staticmethod
    def _retire_candidate(
        db: Session,
        *,
        tenant_id: UUID,
        candidate_id: UUID,
    ) -> None:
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
            raise ModelProviderConfigurationError(
                "MODEL_PROVIDER_CREDENTIAL_CUSTODY_UNAVAILABLE"
            )

    @staticmethod
    def _current_deployment_id(db: Session, *, tenant_id: UUID) -> UUID:
        values = tuple(
            db.scalars(
                select(Deployment.deployment_id).where(
                    Deployment.tenant_id == tenant_id,
                    Deployment.lifecycle_status == "ACTIVE",
                )
            ).all()
        )
        if len(values) != 1 or not isinstance(values[0], UUID):
            raise ModelProviderConfigurationError(
                "MODEL_PROVIDER_DEPLOYMENT_UNAVAILABLE"
            )
        return values[0]

    @staticmethod
    def _last_status(db: Session, *, tenant_id: UUID) -> _LastStatus | None:
        event = db.scalar(
            select(Event)
            .where(
                Event.tenant_id == tenant_id,
                Event.event_type.in_(
                    (
                        "model_provider.configuration.requested",
                        "model_provider.configuration.succeeded",
                        "model_provider.configuration.failed",
                        "model_provider.validation.requested",
                        "model_provider.validation.succeeded",
                        "model_provider.validation.failed",
                        "model_provider.rebind.requested",
                        "model_provider.rebind.succeeded",
                        "model_provider.rebind.failed",
                    )
                ),
            )
            .order_by(Event.occurred_at.desc(), Event.event_id.desc())
            .limit(1)
        )
        if event is None:
            return None
        suffix = event.event_type.rsplit(".", 1)[-1]
        status: Literal["PENDING", "VALID", "FAILED"] = (
            "PENDING" if suffix == "requested" else "VALID" if suffix == "succeeded" else "FAILED"
        )
        payload = event.payload if isinstance(event.payload, dict) else {}
        operation = payload.get("action")
        error_code = payload.get("safe_reason_code")
        return _LastStatus(
            operation=operation if isinstance(operation, str) else event.event_type,
            status=status,
            error_code=error_code if isinstance(error_code, str) and status == "FAILED" else None,
            occurred_at=event.occurred_at,
        )

    @staticmethod
    def _require_single_or_none(
        active: tuple[UUID, ...],
        candidate: tuple[UUID, ...],
    ) -> None:
        if len(active) > 1 or len(candidate) > 1:
            raise ModelProviderConfigurationError(
                "MODEL_PROVIDER_CREDENTIAL_CUSTODY_AMBIGUOUS"
            )

    def status(
        self,
        db: Session,
        *,
        tenant_id: UUID,
    ) -> ModelProviderConfigurationResponse:
        active = self._active_secret_refs(db, tenant_id=tenant_id)
        candidate = self._candidate_secret_refs(db, tenant_id=tenant_id)
        self._require_single_or_none(active, candidate)
        last = self._last_status(db, tenant_id=tenant_id)
        common = {
            "pending_change": bool(candidate),
            "runtime_status": last.status if last is not None else "UNVERIFIED",
            "last_operation": last.operation if last is not None else None,
            "last_error_code": last.error_code if last is not None else None,
            "last_validated_at": (
                last.occurred_at
                if last is not None and last.status == "VALID"
                else None
            ),
        }
        if not active:
            return ModelProviderConfigurationResponse(
                configured=False,
                api_key_configured=False,
                **common,
            )
        try:
            encoded = self._secret_store.read(db, tenant_id, active[0])
            projection = project_provider_configuration(encoded)
        except Exception as exc:
            raise ModelProviderConfigurationError(
                "MODEL_PROVIDER_CREDENTIAL_CUSTODY_UNAVAILABLE"
            ) from exc
        return ModelProviderConfigurationResponse(
            **projection.model_dump(),
            **common,
        )

    @staticmethod
    def _requested_event(
        *,
        tenant_id: UUID,
        deployment_id: UUID,
        actor_id: UUID,
        operation_id: UUID,
        action: str,
        credential_changed: bool,
    ) -> Event:
        namespace = {
            "APPLY": "configuration",
            "VALIDATE": "validation",
            "REBIND": "rebind",
        }[action]
        return Event(
            event_type=f"model_provider.{namespace}.requested",
            tenant_id=tenant_id,
            deployment_id=deployment_id,
            actor_type="USER",
            actor_id=actor_id,
            source="gateway",
            severity="INFO",
            correlation_id=operation_id.hex,
            payload={
                "action": action,
                "result": "REQUESTED",
                "safe_reason_code": None,
                "credential_changed": credential_changed,
            },
        )

    def request_update(
        self,
        db: Session,
        *,
        context: object,
        request: ModelProviderConfigurationRequest,
    ) -> ModelProviderOperationResponse:
        tenant_id = context.tenant.tenant_id  # type: ignore[attr-defined]
        actor_id = context.user.user_id  # type: ignore[attr-defined]
        self._lock_tenant(db, tenant_id)
        active = self._active_secret_refs(db, tenant_id=tenant_id)
        candidate = self._candidate_secret_refs(db, tenant_id=tenant_id)
        self._require_single_or_none(active, candidate)
        if candidate:
            last = self._last_status(db, tenant_id=tenant_id)
            if len(active) != 1:
                raise ModelProviderConfigurationError(
                    "MODEL_PROVIDER_CREDENTIAL_CUSTODY_UNAVAILABLE"
                )
            if last is None or last.status != "FAILED":
                raise ModelProviderConfigurationError(
                    "MODEL_PROVIDER_CHANGE_ALREADY_PENDING"
                )

        key = request.api_key
        current_configuration = None
        if active:
            try:
                current_configuration = parse_provider_envelope(
                    self._secret_store.read(db, tenant_id, active[0])
                )
            except Exception as exc:
                raise ModelProviderConfigurationError(
                    "MODEL_PROVIDER_CREDENTIAL_CUSTODY_UNAVAILABLE"
                ) from exc
            if current_configuration.model_name != request.model_name:
                raise ModelProviderConfigurationError(
                    "MODEL_PROVIDER_ALIAS_CHANGE_REQUIRES_REPLACEMENT"
                )
        if key is None:
            if current_configuration is None:
                raise ModelProviderConfigurationError("MODEL_PROVIDER_API_KEY_REQUIRED")
            key = current_configuration.api_key
        endpoint_model_name = request.endpoint_model_name
        if (
            endpoint_model_name is None
            and current_configuration is not None
            and current_configuration.model_name == request.model_name
        ):
            endpoint_model_name = current_configuration.endpoint_model_name
        try:
            configuration = ModelProviderConfigurationInput(
                base_url=request.base_url,
                model_name=request.model_name,
                endpoint_model_name=endpoint_model_name,
                context_size=request.context_size,
                max_output_tokens=request.max_output_tokens,
                api_key=key,
                runtime_profile=request.runtime_profile or (
                    current_configuration.runtime_profile if current_configuration else "STRICT"
                ),
            )
            if (
                current_configuration is not None
                and configuration.runtime_profile != current_configuration.runtime_profile
                and any(
                    getattr(configuration, field) != getattr(current_configuration, field)
                    for field in (
                        "base_url", "model_name", "endpoint_model_name", "context_size",
                        "max_output_tokens", "api_key",
                    )
                )
            ):
                raise ValueError("profile change must be profile-only")
            encoded = build_provider_envelope(configuration)
        except Exception as exc:
            raise ModelProviderConfigurationError("MODEL_PROVIDER_CONFIGURATION_INVALID") from exc

        secret_type = CANDIDATE_SECRET_TYPE if active else ACTIVE_SECRET_TYPE
        deployment_id = self._current_deployment_id(db, tenant_id=tenant_id)
        operation_id = uuid4()
        try:
            if candidate:
                self._retire_candidate(
                    db,
                    tenant_id=tenant_id,
                    candidate_id=candidate[0],
                )
            secret_id = self._secret_store.store(db, tenant_id, secret_type, encoded)
            payload = ModelProviderAdminJobPayload(
                action="APPLY",
                tenant_id=tenant_id,
                deployment_id=deployment_id,
                operation_id=operation_id,
                candidate_secret_id=secret_id,
                actor_id=actor_id,
                credential_changed=request.api_key is not None,
            )
            dispatcher = self._dispatcher_factory(db)
            if not dispatcher.enqueue_model_provider_admin(payload):  # type: ignore[attr-defined]
                raise ModelProviderConfigurationError("MODEL_PROVIDER_OPERATION_DUPLICATE")
            db.add(
                self._requested_event(
                    tenant_id=tenant_id,
                    deployment_id=deployment_id,
                    actor_id=actor_id,
                    operation_id=operation_id,
                    action="APPLY",
                    credential_changed=request.api_key is not None,
                )
            )
            db.commit()
        except ModelProviderConfigurationError:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            raise ModelProviderConfigurationError("MODEL_PROVIDER_OPERATION_UNAVAILABLE") from exc
        return ModelProviderOperationResponse(operation_id=operation_id)

    def request_action(
        self,
        db: Session,
        *,
        context: object,
        action: Literal["VALIDATE", "REBIND"] | str,
    ) -> ModelProviderOperationResponse:
        if action not in {"VALIDATE", "REBIND"}:
            raise ModelProviderConfigurationError("MODEL_PROVIDER_ACTION_INVALID")
        tenant_id = context.tenant.tenant_id  # type: ignore[attr-defined]
        actor_id = context.user.user_id  # type: ignore[attr-defined]
        self._lock_tenant(db, tenant_id)
        active = self._active_secret_refs(db, tenant_id=tenant_id)
        candidate = self._candidate_secret_refs(db, tenant_id=tenant_id)
        self._require_single_or_none(active, candidate)
        if candidate:
            raise ModelProviderConfigurationError(
                "MODEL_PROVIDER_CHANGE_ALREADY_PENDING"
            )
        if len(active) != 1:
            raise ModelProviderConfigurationError("MODEL_PROVIDER_CONFIGURATION_UNAVAILABLE")
        deployment_id = self._current_deployment_id(db, tenant_id=tenant_id)
        operation_id = uuid4()
        try:
            payload = ModelProviderAdminJobPayload(
                action=action,
                tenant_id=tenant_id,
                deployment_id=deployment_id,
                operation_id=operation_id,
                actor_id=actor_id,
                credential_changed=False,
            )
            dispatcher = self._dispatcher_factory(db)
            if not dispatcher.enqueue_model_provider_admin(payload):  # type: ignore[attr-defined]
                raise ModelProviderConfigurationError("MODEL_PROVIDER_OPERATION_DUPLICATE")
            db.add(
                self._requested_event(
                    tenant_id=tenant_id,
                    deployment_id=deployment_id,
                    actor_id=actor_id,
                    operation_id=operation_id,
                    action=action,
                    credential_changed=False,
                )
            )
            db.commit()
        except ModelProviderConfigurationError:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            raise ModelProviderConfigurationError("MODEL_PROVIDER_OPERATION_UNAVAILABLE") from exc
        return ModelProviderOperationResponse(operation_id=operation_id)
