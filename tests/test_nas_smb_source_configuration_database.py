from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event as sqlalchemy_event, select, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip("database integration tests require RUN_DATABASE_INTEGRATION=1", allow_module_level=True)

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")

from app.models import (
    Event,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeSource,
    KnowledgeSourceSyncState,
    Tenant,
    User,
    secret_records,
)
from app.nas_smb_source_configuration_service import (
    NasSmbSourceConfigurationError,
    NasSmbSourceConfigurationService,
)
from app.nas_smb_sync_service import NasSmbSyncService
from app.nas_smb_hero_profile import NAS_SMB_HERO_SCOPE_REF, NAS_SMB_HERO_USERNAME
from app.schemas import NasSmbSourceConfigurationRequest
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore


def _database_url() -> str:
    return (
        "postgresql+psycopg://"
        f"{os.environ.get('POSTGRES_USER', 'aibox')}:{os.environ['POSTGRES_PASSWORD']}"
        f"@{os.environ.get('POSTGRES_HOST', 'localhost')}:{os.environ.get('POSTGRES_PORT', '5432')}"
        f"/{os.environ.get('POSTGRES_DB', 'aibox')}"
    )


ENGINE = create_engine(_database_url(), pool_pre_ping=True)


def _store() -> LocalEncryptedSecretStore:
    return LocalEncryptedSecretStore(EnvironmentMasterKeyProvider({
        "SECRETSTORE_MASTER_KEY": "BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc",
        "SECRETSTORE_KEY_VERSION": "v1",
    }))


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


def _seed(db: Session) -> dict[str, object]:
    tenant = Tenant(name="NAS Tenant", status="ACTIVE")
    other = Tenant(name="Other Tenant", status="ACTIVE")
    user = User(primary_display_name="NAS Admin", status="ACTIVE")
    db.add_all([tenant, other, user])
    db.flush()
    base = KnowledgeBase(tenant_id=tenant.tenant_id, name="NAS KB", status="ACTIVE")
    other_base = KnowledgeBase(tenant_id=other.tenant_id, name="Other KB", status="ACTIVE")
    db.add_all([base, other_base])
    db.flush()
    runtime_secret = _store().store(db, tenant.tenant_id, "DIFY_DATASET_SERVICE_TOKEN", "runtime-token")
    db.add(KnowledgeRuntimeBinding(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-1",
        runtime_dataset_id="dataset-1",
        credential_ref=runtime_secret,
        status="ACTIVE",
        last_validated_at=datetime.now(timezone.utc),
    ))
    db.commit()
    return {"tenant": tenant, "other": other, "user": user, "base": base, "other_base": other_base}


def _request(base_id: object) -> NasSmbSourceConfigurationRequest:
    return NasSmbSourceConfigurationRequest(
        knowledge_base_id=base_id,
        password="nas-password-sentinel",
    )


def test_create_atomically_stores_closed_secret_source_scope_and_safe_audit() -> None:
    store = _store()
    service = NasSmbSourceConfigurationService(secret_store=store)
    with Session(ENGINE, expire_on_commit=False) as db:
        seeded = _seed(db)
        context = SimpleNamespace(tenant=seeded["tenant"], user=seeded["user"])
        result = service.create(db, context=context, request=_request(seeded["base"].knowledge_base_id))
        source = db.scalar(select(KnowledgeSource).where(KnowledgeSource.source_type == "NAS_SMB"))
        state = db.scalar(select(KnowledgeSourceSyncState).where(KnowledgeSourceSyncState.source_id == source.source_id))
        secret = db.execute(select(secret_records).where(secret_records.c.secret_type == "NAS_SMB_USERNAME_PASSWORD")).mappings().one()
        event = db.scalar(select(Event).where(Event.event_type == "knowledge_source.configuration.succeeded", Event.resource_id == str(source.source_id)))
        assert result.configured is True
        assert source.tenant_id == seeded["tenant"].tenant_id
        assert source.credential_ref == str(secret["secret_id"])
        assert state.scope_kind == "SMB_SHARE"
        assert state.scope_ref == NAS_SMB_HERO_SCOPE_REF
        assert state.sync_generation == 0 and state.change_cursor is None
        assert json.loads(store.read(db, seeded["tenant"].tenant_id, secret["secret_id"])) == {
            "password": "nas-password-sentinel", "username": NAS_SMB_HERO_USERNAME
        }
        rendered = str(event.payload)
        assert "nas-password-sentinel" not in rendered
        assert "10.20.30.40" not in rendered
        assert "aibox-demo-nas" not in rendered


def test_cross_tenant_base_and_duplicate_source_fail_before_secret_write() -> None:
    with Session(ENGINE, expire_on_commit=False) as db:
        seeded = _seed(db)
        service = NasSmbSourceConfigurationService(secret_store=_store())
        context = SimpleNamespace(tenant=seeded["tenant"], user=seeded["user"])
        with pytest.raises(NasSmbSourceConfigurationError) as exc_info:
            service.create(db, context=context, request=_request(seeded["other_base"].knowledge_base_id))
        assert exc_info.value.code == "NAS_SMB_SOURCE_KNOWLEDGE_BASE_UNAVAILABLE"
        assert db.scalar(select(secret_records.c.secret_id).where(secret_records.c.secret_type == "NAS_SMB_USERNAME_PASSWORD")) is None
        service.create(db, context=context, request=_request(seeded["base"].knowledge_base_id))
        with pytest.raises(NasSmbSourceConfigurationError) as exc_info:
            service.create(db, context=context, request=_request(seeded["base"].knowledge_base_id))
        assert exc_info.value.code == "NAS_SMB_SOURCE_ALREADY_CONFIGURED"
        assert db.scalar(select(text("count(*)")).select_from(KnowledgeSource).where(KnowledgeSource.source_type == "NAS_SMB")) == 1


def test_status_reads_only_secret_metadata() -> None:
    with Session(ENGINE, expire_on_commit=False) as db:
        seeded = _seed(db)
        service = NasSmbSourceConfigurationService(secret_store=_store())
        context = SimpleNamespace(tenant=seeded["tenant"], user=seeded["user"])
        service.create(db, context=context, request=_request(seeded["base"].knowledge_base_id))

        class NeverReadStore:
            def read(self, *_args: object) -> str:
                raise AssertionError("status must not decrypt NAS credential")

        status = NasSmbSourceConfigurationService(secret_store=NeverReadStore()).status(
            db, tenant_id=seeded["tenant"].tenant_id
        )
        assert status.configured is True
        assert status.credential_configured is True
        assert status.freshness_status == "UNKNOWN"
        assert status.sync_generation == 0
        assert status.last_successful_sync_at is None
        assert status.last_error_code is None
        assert status.model_dump().keys().isdisjoint({"username", "password", "credential_ref", "secret_id"})


def test_status_fails_closed_when_persisted_scope_drifts() -> None:
    with Session(ENGINE, expire_on_commit=False) as db:
        seeded = _seed(db)
        service = NasSmbSourceConfigurationService(secret_store=_store())
        context = SimpleNamespace(tenant=seeded["tenant"], user=seeded["user"])
        service.create(
            db,
            context=context,
            request=_request(seeded["base"].knowledge_base_id),
        )
        state = db.scalar(select(KnowledgeSourceSyncState))
        state.scope_ref = "cifs://127.0.0.1:14445/other"
        db.commit()
        with pytest.raises(NasSmbSourceConfigurationError) as exc_info:
            service.status(db, tenant_id=seeded["tenant"].tenant_id)
        assert exc_info.value.code == "NAS_SMB_SOURCE_CONFIGURATION_INCOMPLETE"


def test_secret_store_failure_leaves_no_source_or_secret() -> None:
    class FailingStore:
        def store(self, *_args: object) -> object:
            raise RuntimeError("store failed")

    with Session(ENGINE, expire_on_commit=False) as db:
        seeded = _seed(db)
        context = SimpleNamespace(tenant=seeded["tenant"], user=seeded["user"])
        with pytest.raises(NasSmbSourceConfigurationError) as exc_info:
            NasSmbSourceConfigurationService(secret_store=FailingStore()).create(
                db,
                context=context,
                request=_request(seeded["base"].knowledge_base_id),
            )
        assert exc_info.value.code == "NAS_SMB_SOURCE_CONFIGURATION_FAILED"
        assert db.scalar(
            select(KnowledgeSource.source_id).where(KnowledgeSource.source_type == "NAS_SMB")
        ) is None
        assert db.scalar(
            select(secret_records.c.secret_id).where(
                secret_records.c.secret_type == "NAS_SMB_USERNAME_PASSWORD"
            )
        ) is None


def test_database_failure_after_secret_insert_rolls_back_secret_and_source() -> None:
    with Session(ENGINE, expire_on_commit=False) as db:
        seeded = _seed(db)
        context = SimpleNamespace(tenant=seeded["tenant"], user=seeded["user"])
        def fail_source_flush(
            session: Session,
            _flush_context: object,
            _instances: object,
        ) -> None:
            if any(isinstance(item, KnowledgeSource) for item in session.new):
                raise RuntimeError("database failure after secret insertion")

        sqlalchemy_event.listen(db, "before_flush", fail_source_flush)
        try:
            with pytest.raises(NasSmbSourceConfigurationError) as exc_info:
                NasSmbSourceConfigurationService(secret_store=_store()).create(
                    db,
                    context=context,
                    request=_request(seeded["base"].knowledge_base_id),
                )
        finally:
            sqlalchemy_event.remove(db, "before_flush", fail_source_flush)
        assert exc_info.value.code == "NAS_SMB_SOURCE_CONFIGURATION_FAILED"
        assert db.scalar(
            select(KnowledgeSource.source_id).where(KnowledgeSource.source_type == "NAS_SMB")
        ) is None
        assert db.scalar(
            select(secret_records.c.secret_id).where(
                secret_records.c.secret_type == "NAS_SMB_USERNAME_PASSWORD"
            )
        ) is None


def test_pre_reconcile_failure_is_tenant_scoped_and_preserves_cursor_generation() -> None:
    with Session(ENGINE, expire_on_commit=False) as db:
        seeded = _seed(db)
        service = NasSmbSourceConfigurationService(secret_store=_store())
        context = SimpleNamespace(tenant=seeded["tenant"], user=seeded["user"])
        service.create(db, context=context, request=_request(seeded["base"].knowledge_base_id))
        source = db.scalar(select(KnowledgeSource).where(KnowledgeSource.source_type == "NAS_SMB"))
        state = db.scalar(select(KnowledgeSourceSyncState).where(
            KnowledgeSourceSyncState.source_id == source.source_id
        ))
        state.status = "HEALTHY"
        state.change_cursor = "sha256:" + "a" * 64
        state.sync_generation = 4
        state.last_successful_sync_at = datetime.now(timezone.utc)
        source.health_status = "HEALTHY"
        source.freshness_status = "CURRENT"
        db.commit()

        NasSmbSyncService.record_pre_reconcile_failure(
            db,
            tenant_id=seeded["other"].tenant_id,
            source_id=source.source_id,
            code="NAS_SMB:MOUNT_FAILED",
        )
        db.refresh(source)
        db.refresh(state)
        assert source.health_status == "HEALTHY"
        assert state.status == "HEALTHY"

        NasSmbSyncService.record_pre_reconcile_failure(
            db,
            tenant_id=seeded["tenant"].tenant_id,
            source_id=source.source_id,
            code="unsafe provider detail\npassword=sentinel",
        )
        db.refresh(source)
        db.refresh(state)
        assert source.health_status == "DEGRADED"
        assert source.freshness_status == "STALE"
        assert state.status == "DEGRADED"
        assert state.sync_generation == 4
        assert state.change_cursor == "sha256:" + "a" * 64
        assert state.last_error_code == "NAS_SMB:PREPARATION_FAILED"
        event = db.scalar(select(Event).where(
            Event.event_type == "knowledge_source.sync_failed",
            Event.tenant_id == seeded["tenant"].tenant_id,
        ))
        assert event.payload == {
            "source_type": "NAS_SMB",
            "safe_error_code": "NAS_SMB:PREPARATION_FAILED",
        }
