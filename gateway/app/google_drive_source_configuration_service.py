from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.google_drive_adapter import (
    GoogleDriveAdapter,
    GoogleDriveAdapterError,
    GoogleDriveErrorCode,
)
from app.models import (
    Event,
    KnowledgeBase,
    KnowledgeSource,
    KnowledgeSourceSyncState,
    Tenant,
    secret_records,
)
from app.runtime_binding import RuntimeBindingError, RuntimeBindingResolver
from app.schemas import (
    GoogleDriveSourceConfigurationRequest,
    GoogleDriveSourceConfigurationResponse,
    GoogleDriveSourceReauthorizationRequest,
)
from app.secret_store import SecretStore


class GoogleDriveSourceConfigurationError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("Google Drive source configuration failed.")


AdapterFactory = Callable[[Session, UUID, UUID, SecretStore], GoogleDriveAdapter]


def _default_adapter_factory(
    db: Session,
    tenant_id: UUID,
    credential_ref: UUID,
    secret_store: SecretStore,
) -> GoogleDriveAdapter:
    return GoogleDriveAdapter.from_secret_store(
        db,
        tenant_id=tenant_id,
        credential_ref=credential_ref,
        secret_store=secret_store,
    )


_AUTHORIZATION_ERRORS = {
    GoogleDriveErrorCode.CREDENTIAL_INVALID,
    GoogleDriveErrorCode.OAUTH_REFRESH_REVOKED,
    GoogleDriveErrorCode.UNAUTHORIZED,
}
_FOLDER_ERRORS = {
    GoogleDriveErrorCode.NOT_FOUND,
    GoogleDriveErrorCode.INVALID_RESPONSE,
}
_REAUTHORIZABLE_ERRORS = {
    "GOOGLE_DRIVE:OAUTH_REFRESH_REVOKED",
    "GOOGLE_DRIVE:CREDENTIAL_INVALID",
    "GOOGLE_DRIVE:PROVIDER_UNAUTHORIZED",
}


class GoogleDriveSourceConfigurationService:
    def __init__(
        self,
        *,
        secret_store: SecretStore,
        adapter_factory: AdapterFactory = _default_adapter_factory,
    ) -> None:
        self._secret_store = secret_store
        self._adapter_factory = adapter_factory

    @staticmethod
    def _lock_tenant(db: Session, tenant_id: UUID) -> None:
        tenant = db.scalar(
            select(Tenant)
            .where(Tenant.tenant_id == tenant_id, Tenant.status == "ACTIVE")
            .with_for_update()
        )
        if tenant is None:
            raise GoogleDriveSourceConfigurationError(
                "GOOGLE_DRIVE_SOURCE_TENANT_UNAVAILABLE"
            )

    @staticmethod
    def _existing_source(db: Session, tenant_id: UUID) -> KnowledgeSource | None:
        matches = tuple(
            db.scalars(
                select(KnowledgeSource).where(
                    KnowledgeSource.tenant_id == tenant_id,
                    KnowledgeSource.source_type == "GOOGLE_DRIVE",
                )
            ).all()
        )
        if len(matches) > 1:
            raise GoogleDriveSourceConfigurationError(
                "GOOGLE_DRIVE_SOURCE_CONFIGURATION_AMBIGUOUS"
            )
        return matches[0] if matches else None

    @staticmethod
    def _response(
        source: KnowledgeSource,
        state: KnowledgeSourceSyncState,
        *,
        credential_configured: bool,
    ) -> GoogleDriveSourceConfigurationResponse:
        return GoogleDriveSourceConfigurationResponse(
            configured=True,
            source_id=source.source_id,
            knowledge_base_id=source.knowledge_base_id,
            selected_folder_id=state.scope_ref,
            credential_configured=credential_configured,
            sync_status=state.status,
            freshness_status=source.freshness_status,
            sync_generation=state.sync_generation,
            last_successful_sync_at=state.last_successful_sync_at,
            last_error_code=state.last_error_code,
        )

    @staticmethod
    def _credential_is_active(
        db: Session,
        *,
        tenant_id: UUID,
        credential_ref: object,
    ) -> bool:
        if not isinstance(credential_ref, str):
            return False
        try:
            secret_id = UUID(credential_ref)
        except ValueError:
            return False
        if str(secret_id) != credential_ref:
            return False
        return (
            db.scalar(
                select(secret_records.c.secret_id).where(
                    secret_records.c.tenant_id == tenant_id,
                    secret_records.c.secret_id == secret_id,
                    secret_records.c.secret_type
                    == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH",
                    secret_records.c.status == "ACTIVE",
                )
            )
            is not None
        )

    def status(
        self,
        db: Session,
        *,
        tenant_id: UUID,
    ) -> GoogleDriveSourceConfigurationResponse:
        source = self._existing_source(db, tenant_id)
        if source is None:
            return GoogleDriveSourceConfigurationResponse(
                configured=False,
                credential_configured=False,
                sync_status="NOT_CONFIGURED",
            )
        states = tuple(
            db.scalars(
                select(KnowledgeSourceSyncState).where(
                    KnowledgeSourceSyncState.tenant_id == tenant_id,
                    KnowledgeSourceSyncState.source_id == source.source_id,
                )
            ).all()
        )
        if len(states) != 1:
            raise GoogleDriveSourceConfigurationError(
                "GOOGLE_DRIVE_SOURCE_CONFIGURATION_INCOMPLETE"
            )
        return self._response(
            source,
            states[0],
            credential_configured=self._credential_is_active(
                db,
                tenant_id=tenant_id,
                credential_ref=source.credential_ref,
            ),
        )

    @staticmethod
    def _map_adapter_error(exc: GoogleDriveAdapterError) -> str:
        if exc.code in _AUTHORIZATION_ERRORS:
            return "GOOGLE_DRIVE_SOURCE_AUTHORIZATION_INVALID"
        if exc.code in _FOLDER_ERRORS:
            return "GOOGLE_DRIVE_SOURCE_FOLDER_INVALID"
        return "GOOGLE_DRIVE_SOURCE_PROVIDER_UNAVAILABLE"

    def create(
        self,
        db: Session,
        *,
        context: object,
        request: GoogleDriveSourceConfigurationRequest,
        commit: bool = True,
    ) -> GoogleDriveSourceConfigurationResponse:
        tenant_id = context.tenant.tenant_id
        actor_id = context.user.user_id
        try:
            self._lock_tenant(db, tenant_id)
            if self._existing_source(db, tenant_id) is not None:
                raise GoogleDriveSourceConfigurationError(
                    "GOOGLE_DRIVE_SOURCE_ALREADY_CONFIGURED"
                )
            knowledge_base = db.scalar(
                select(KnowledgeBase).where(
                    KnowledgeBase.tenant_id == tenant_id,
                    KnowledgeBase.knowledge_base_id == request.knowledge_base_id,
                    KnowledgeBase.status == "ACTIVE",
                )
            )
            if knowledge_base is None:
                raise GoogleDriveSourceConfigurationError(
                    "GOOGLE_DRIVE_SOURCE_KNOWLEDGE_BASE_UNAVAILABLE"
                )
            try:
                RuntimeBindingResolver.resolve(
                    db,
                    tenant_id=tenant_id,
                    knowledge_base_id=request.knowledge_base_id,
                    runtime_type="DIFY",
                )
            except RuntimeBindingError:
                raise GoogleDriveSourceConfigurationError(
                    "GOOGLE_DRIVE_SOURCE_RUNTIME_UNAVAILABLE"
                ) from None

            credential_ref = self._secret_store.store(
                db,
                tenant_id,
                "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH",
                request.authorized_user_oauth.get_secret_value(),
            )
            try:
                adapter = self._adapter_factory(
                    db,
                    tenant_id,
                    credential_ref,
                    self._secret_store,
                )
                adapter.inspect_selected_folder(request.selected_folder_id)
            except GoogleDriveAdapterError as exc:
                raise GoogleDriveSourceConfigurationError(
                    self._map_adapter_error(exc)
                ) from None

            source = KnowledgeSource(
                tenant_id=tenant_id,
                knowledge_base_id=request.knowledge_base_id,
                source_type="GOOGLE_DRIVE",
                source_name="Google Drive",
                credential_ref=str(credential_ref),
                health_status="UNKNOWN",
                freshness_status="UNKNOWN",
            )
            db.add(source)
            db.flush()
            state = KnowledgeSourceSyncState(
                tenant_id=tenant_id,
                source_id=source.source_id,
                scope_kind="GOOGLE_DRIVE_FOLDER",
                scope_ref=request.selected_folder_id,
                change_cursor=None,
                sync_generation=0,
                status="NEVER_SYNCED",
                last_successful_sync_at=None,
                last_error_code=None,
            )
            db.add(state)
            db.add(
                Event(
                    event_type="knowledge_source.configuration.succeeded",
                    tenant_id=tenant_id,
                    actor_type="USER",
                    actor_id=actor_id,
                    source="gateway",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="knowledge_source",
                    resource_id=str(source.source_id),
                    payload={
                        "source_type": "GOOGLE_DRIVE",
                        "result": "SUCCEEDED",
                        "scope_kind": "GOOGLE_DRIVE_FOLDER",
                    },
                )
            )
            if commit:
                db.commit()
            else:
                db.flush()
            return self._response(source, state, credential_configured=True)
        except GoogleDriveSourceConfigurationError:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            raise GoogleDriveSourceConfigurationError(
                "GOOGLE_DRIVE_SOURCE_CONFIGURATION_FAILED"
            ) from exc

    def reauthorize(
        self,
        db: Session,
        *,
        context: object,
        request: GoogleDriveSourceReauthorizationRequest,
        commit: bool = True,
    ) -> GoogleDriveSourceConfigurationResponse:
        tenant_id = context.tenant.tenant_id
        actor_id = context.user.user_id
        try:
            self._lock_tenant(db, tenant_id)
            sources = tuple(
                db.scalars(
                    select(KnowledgeSource)
                    .where(
                        KnowledgeSource.tenant_id == tenant_id,
                        KnowledgeSource.source_type == "GOOGLE_DRIVE",
                    )
                    .with_for_update()
                ).all()
            )
            if len(sources) != 1:
                raise GoogleDriveSourceConfigurationError(
                    "GOOGLE_DRIVE_SOURCE_CONFIGURATION_INCOMPLETE"
                    if not sources
                    else "GOOGLE_DRIVE_SOURCE_CONFIGURATION_AMBIGUOUS"
                )
            source = sources[0]
            states = tuple(
                db.scalars(
                    select(KnowledgeSourceSyncState)
                    .where(
                        KnowledgeSourceSyncState.tenant_id == tenant_id,
                        KnowledgeSourceSyncState.source_id == source.source_id,
                    )
                    .with_for_update()
                ).all()
            )
            if len(states) != 1:
                raise GoogleDriveSourceConfigurationError(
                    "GOOGLE_DRIVE_SOURCE_CONFIGURATION_INCOMPLETE"
                )
            state = states[0]
            if (
                state.status != "AUTH_REQUIRED"
                or state.last_error_code not in _REAUTHORIZABLE_ERRORS
            ):
                raise GoogleDriveSourceConfigurationError(
                    "GOOGLE_DRIVE_SOURCE_REAUTHORIZATION_NOT_REQUIRED"
                )
            if state.scope_kind != "GOOGLE_DRIVE_FOLDER" or not state.scope_ref:
                raise GoogleDriveSourceConfigurationError(
                    "GOOGLE_DRIVE_SOURCE_CONFIGURATION_INCOMPLETE"
                )
            knowledge_base = db.scalar(
                select(KnowledgeBase).where(
                    KnowledgeBase.tenant_id == tenant_id,
                    KnowledgeBase.knowledge_base_id == source.knowledge_base_id,
                    KnowledgeBase.status == "ACTIVE",
                )
            )
            if knowledge_base is None:
                raise GoogleDriveSourceConfigurationError(
                    "GOOGLE_DRIVE_SOURCE_KNOWLEDGE_BASE_UNAVAILABLE"
                )
            try:
                RuntimeBindingResolver.resolve(
                    db,
                    tenant_id=tenant_id,
                    knowledge_base_id=source.knowledge_base_id,
                    runtime_type="DIFY",
                )
            except RuntimeBindingError:
                raise GoogleDriveSourceConfigurationError(
                    "GOOGLE_DRIVE_SOURCE_RUNTIME_UNAVAILABLE"
                ) from None

            if not isinstance(source.credential_ref, str):
                raise GoogleDriveSourceConfigurationError(
                    "GOOGLE_DRIVE_SOURCE_CREDENTIAL_CUSTODY_AMBIGUOUS"
                )
            try:
                old_secret_id = UUID(source.credential_ref)
            except ValueError:
                raise GoogleDriveSourceConfigurationError(
                    "GOOGLE_DRIVE_SOURCE_CREDENTIAL_CUSTODY_AMBIGUOUS"
                ) from None
            if str(old_secret_id) != source.credential_ref:
                raise GoogleDriveSourceConfigurationError(
                    "GOOGLE_DRIVE_SOURCE_CREDENTIAL_CUSTODY_AMBIGUOUS"
                )
            active_secrets = tuple(
                db.execute(
                    select(secret_records)
                    .where(
                        secret_records.c.tenant_id == tenant_id,
                        secret_records.c.secret_type
                        == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH",
                        secret_records.c.status == "ACTIVE",
                    )
                    .with_for_update()
                ).mappings()
            )
            if (
                len(active_secrets) != 1
                or active_secrets[0]["secret_id"] != old_secret_id
            ):
                raise GoogleDriveSourceConfigurationError(
                    "GOOGLE_DRIVE_SOURCE_CREDENTIAL_CUSTODY_AMBIGUOUS"
                )

            new_secret_id = self._secret_store.store(
                db,
                tenant_id,
                "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH",
                request.authorized_user_oauth.get_secret_value(),
            )
            try:
                adapter = self._adapter_factory(
                    db,
                    tenant_id,
                    new_secret_id,
                    self._secret_store,
                )
                adapter.inspect_selected_folder(state.scope_ref)
                if state.change_cursor is not None:
                    adapter.list_changes_page(state.change_cursor)
            except GoogleDriveAdapterError as exc:
                raise GoogleDriveSourceConfigurationError(
                    self._map_adapter_error(exc)
                ) from None

            now = datetime.now(timezone.utc)
            retired = db.execute(
                update(secret_records)
                .where(
                    secret_records.c.tenant_id == tenant_id,
                    secret_records.c.secret_id == old_secret_id,
                    secret_records.c.secret_type
                    == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH",
                    secret_records.c.status == "ACTIVE",
                )
                .values(status="RETIRED", updated_at=now)
            )
            if retired.rowcount != 1:
                raise GoogleDriveSourceConfigurationError(
                    "GOOGLE_DRIVE_SOURCE_CREDENTIAL_CUSTODY_AMBIGUOUS"
                )
            source.credential_ref = str(new_secret_id)
            source.health_status = "DEGRADED"
            source.freshness_status = "STALE"
            state.status = "DEGRADED"
            state.last_error_code = "GOOGLE_DRIVE:REAUTHORIZATION_PENDING_SYNC"
            state.updated_at = now
            db.add(
                Event(
                    event_type="knowledge_source.reauthorization.succeeded",
                    tenant_id=tenant_id,
                    actor_type="USER",
                    actor_id=actor_id,
                    source="gateway",
                    severity="INFO",
                    sensitivity="STANDARD",
                    resource_type="knowledge_source",
                    resource_id=str(source.source_id),
                    payload={
                        "source_type": "GOOGLE_DRIVE",
                        "result": "SUCCEEDED",
                        "recovery_state": "PENDING_SYNC",
                    },
                )
            )
            if commit:
                db.commit()
            else:
                db.flush()
            return self._response(source, state, credential_configured=True)
        except GoogleDriveSourceConfigurationError:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            raise GoogleDriveSourceConfigurationError(
                "GOOGLE_DRIVE_SOURCE_CONFIGURATION_FAILED"
            ) from exc
