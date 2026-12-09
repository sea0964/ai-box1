from __future__ import annotations

import json
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Event,
    KnowledgeBase,
    KnowledgeSource,
    KnowledgeSourceSyncState,
    Tenant,
    secret_records,
)
from app.nas_smb_hero_profile import NAS_SMB_HERO_SCOPE_REF, NAS_SMB_HERO_USERNAME
from app.runtime_binding import RuntimeBindingError, RuntimeBindingResolver
from app.schemas import NasSmbSourceConfigurationRequest, NasSmbSourceConfigurationResponse
from app.secret_store import SecretStore


_SECRET_TYPE = "NAS_SMB_USERNAME_PASSWORD"


class NasSmbSourceConfigurationError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("NAS / SMB source configuration failed.")


class NasSmbSourceConfigurationService:
    def __init__(self, *, secret_store: SecretStore) -> None:
        self._secret_store = secret_store

    @staticmethod
    def _lock_tenant(db: Session, tenant_id: UUID) -> None:
        tenant = db.scalar(
            select(Tenant)
            .where(Tenant.tenant_id == tenant_id, Tenant.status == "ACTIVE")
            .with_for_update()
        )
        if tenant is None:
            raise NasSmbSourceConfigurationError("NAS_SMB_SOURCE_TENANT_UNAVAILABLE")

    @staticmethod
    def _existing_source(db: Session, tenant_id: UUID) -> KnowledgeSource | None:
        matches = tuple(
            db.scalars(
                select(KnowledgeSource).where(
                    KnowledgeSource.tenant_id == tenant_id,
                    KnowledgeSource.source_type == "NAS_SMB",
                )
            ).all()
        )
        if len(matches) > 1:
            raise NasSmbSourceConfigurationError("NAS_SMB_SOURCE_CONFIGURATION_AMBIGUOUS")
        return matches[0] if matches else None

    @staticmethod
    def _credential_is_active(db: Session, tenant_id: UUID, raw_ref: object) -> bool:
        if not isinstance(raw_ref, str):
            return False
        try:
            secret_id = UUID(raw_ref)
        except ValueError:
            return False
        if str(secret_id) != raw_ref:
            return False
        return db.scalar(
            select(secret_records.c.secret_id).where(
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_id == secret_id,
                secret_records.c.secret_type == _SECRET_TYPE,
                secret_records.c.status == "ACTIVE",
            )
        ) == secret_id

    @staticmethod
    def _response(
        source: KnowledgeSource,
        state: KnowledgeSourceSyncState,
        *,
        credential_configured: bool,
    ) -> NasSmbSourceConfigurationResponse:
        return NasSmbSourceConfigurationResponse(
            configured=True,
            source_id=source.source_id,
            knowledge_base_id=source.knowledge_base_id,
            credential_configured=credential_configured,
            sync_status=state.status,
            freshness_status=source.freshness_status,
            sync_generation=state.sync_generation,
            last_successful_sync_at=state.last_successful_sync_at,
            last_error_code=state.last_error_code,
        )

    def status(self, db: Session, *, tenant_id: UUID) -> NasSmbSourceConfigurationResponse:
        source = self._existing_source(db, tenant_id)
        if source is None:
            return NasSmbSourceConfigurationResponse(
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
        if (
            len(states) != 1
            or states[0].scope_kind != "SMB_SHARE"
            or states[0].scope_ref != NAS_SMB_HERO_SCOPE_REF
        ):
            raise NasSmbSourceConfigurationError("NAS_SMB_SOURCE_CONFIGURATION_INCOMPLETE")
        return self._response(
            source,
            states[0],
            credential_configured=self._credential_is_active(db, tenant_id, source.credential_ref),
        )

    def create(
        self,
        db: Session,
        *,
        context: object,
        request: NasSmbSourceConfigurationRequest,
    ) -> NasSmbSourceConfigurationResponse:
        tenant_id = context.tenant.tenant_id
        actor_id = context.user.user_id
        try:
            self._lock_tenant(db, tenant_id)
            if self._existing_source(db, tenant_id) is not None:
                raise NasSmbSourceConfigurationError("NAS_SMB_SOURCE_ALREADY_CONFIGURED")
            knowledge_base = db.scalar(
                select(KnowledgeBase).where(
                    KnowledgeBase.tenant_id == tenant_id,
                    KnowledgeBase.knowledge_base_id == request.knowledge_base_id,
                    KnowledgeBase.status == "ACTIVE",
                )
            )
            if knowledge_base is None:
                raise NasSmbSourceConfigurationError("NAS_SMB_SOURCE_KNOWLEDGE_BASE_UNAVAILABLE")
            try:
                RuntimeBindingResolver.resolve(
                    db,
                    tenant_id=tenant_id,
                    knowledge_base_id=request.knowledge_base_id,
                    runtime_type="DIFY",
                )
            except RuntimeBindingError:
                raise NasSmbSourceConfigurationError("NAS_SMB_SOURCE_RUNTIME_UNAVAILABLE") from None

            credential_json = json.dumps(
                {
                    "username": NAS_SMB_HERO_USERNAME,
                    "password": request.password.get_secret_value(),
                },
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            )
            credential_ref = self._secret_store.store(
                db, tenant_id, _SECRET_TYPE, credential_json
            )
            source = KnowledgeSource(
                tenant_id=tenant_id,
                knowledge_base_id=request.knowledge_base_id,
                source_type="NAS_SMB",
                source_name="NAS / SMB",
                credential_ref=str(credential_ref),
                health_status="UNKNOWN",
                freshness_status="UNKNOWN",
            )
            db.add(source)
            db.flush()
            state = KnowledgeSourceSyncState(
                tenant_id=tenant_id,
                source_id=source.source_id,
                scope_kind="SMB_SHARE",
                scope_ref=NAS_SMB_HERO_SCOPE_REF,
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
                        "source_type": "NAS_SMB",
                        "result": "SUCCEEDED",
                        "scope_kind": "SMB_SHARE",
                    },
                )
            )
            db.commit()
            return self._response(source, state, credential_configured=True)
        except NasSmbSourceConfigurationError:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            raise NasSmbSourceConfigurationError("NAS_SMB_SOURCE_CONFIGURATION_FAILED") from exc
