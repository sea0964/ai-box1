from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip("database integration tests require RUN_DATABASE_INTEGRATION=1", allow_module_level=True)

from app.background_jobs import DocumentCleanupJobPayload
from app.evidence_normalizer import PdfLocator, make_evidence_chunk
from app.models import (
    Document,
    DocumentVersion,
    Deployment,
    KnowledgeAclEntry,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    KnowledgeSourceItem,
    KnowledgeSourceSyncState,
    Tenant,
    TenantMembership,
    User,
    secret_records,
)
from app.nas_smb_hero_profile import NAS_SMB_HERO_SCOPE_REF
from app.nas_smb_mounted_share_adapter import MountedShareAdapter
from app.nas_smb_sync_service import NasSmbSyncErrorCode, NasSmbSyncFailed, NasSmbSyncService
from app.runtime_adapter import (
    RuntimeAdapterError,
    RuntimeAdapterErrorCode,
    RuntimeIngestResult,
    RuntimeRetrievalCandidate,
    RuntimeSegmentRef,
)


def database_url() -> str:
    return (
        "postgresql+psycopg://"
        f"{os.environ.get('POSTGRES_USER', 'aibox')}:{os.environ['POSTGRES_PASSWORD']}"
        f"@{os.environ.get('POSTGRES_HOST', 'localhost')}:{os.environ.get('POSTGRES_PORT', '5432')}"
        f"/{os.environ.get('POSTGRES_DB', 'aibox')}"
    )


ENGINE = create_engine(database_url(), pool_pre_ping=True)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


class RecordingNormalizer:
    def normalize(self, original_path: Path, media_type: str, document_version_id: object):
        assert original_path.read_bytes().startswith(b"%PDF")
        assert media_type == "application/pdf"
        return (make_evidence_chunk("NAS evidence", PdfLocator(page=1)),)


class RecordingRuntimeAdapter:
    def __init__(self, *, fail_ingest: bool = False, after_ingest=None) -> None:
        self.fail_ingest = fail_ingest
        self.after_ingest = after_ingest
        self.ingest_calls: list[object] = []

    def ingest(self, request: object) -> RuntimeIngestResult:
        self.ingest_calls.append(request)
        if self.fail_ingest:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.UNAVAILABLE)
        if self.after_ingest is not None:
            self.after_ingest()
        return RuntimeIngestResult(
            runtime_document_id=f"runtime-{request.document_version_id}",
            segments=(
                RuntimeSegmentRef(
                    runtime_segment_id=f"segment-{request.document_version_id}",
                    position=1,
                    content_hash=request.chunks[0].content_hash,
                ),
            ),
        )

    def retrieve(self, request: object) -> tuple[RuntimeRetrievalCandidate, ...]:
        ingest = self.ingest_calls[-1]
        return (
            RuntimeRetrievalCandidate(
                runtime_mapping_id=request.allowed_runtime_mapping_ids[0],
                runtime_document_id=f"runtime-{ingest.document_version_id}",
                runtime_segment_id=f"segment-{ingest.document_version_id}",
                text="NAS evidence",
                score=1.0,
            ),
        )

    def retire_document(self, *_args: object) -> None:
        return None


class RecordingDispatcher:
    def __init__(self) -> None:
        self.cleanup: list[DocumentCleanupJobPayload] = []

    def enqueue_document_cleanup(self, payload: DocumentCleanupJobPayload) -> bool:
        self.cleanup.append(payload)
        return True


class RejectingDispatcher(RecordingDispatcher):
    def enqueue_document_cleanup(self, payload: DocumentCleanupJobPayload) -> bool:
        self.cleanup.append(payload)
        return False


def seed(session: Session) -> dict[str, object]:
    tenant = Tenant(name="Tenant A", status="ACTIVE")
    other_tenant = Tenant(name="Tenant B", status="ACTIVE")
    user = User(primary_display_name="NAS owner", status="ACTIVE")
    session.add_all([tenant, other_tenant, user])
    session.flush()
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        membership_status="ACTIVE",
    )
    knowledge_base = KnowledgeBase(tenant_id=tenant.tenant_id, name="NAS KB", status="ACTIVE")
    session.add_all([membership, knowledge_base])
    session.flush()
    session.add(
        Deployment(
            tenant_id=tenant.tenant_id,
            deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
            environment="TEST",
            lifecycle_status="ACTIVE",
            health_status="UNKNOWN",
        )
    )
    now = datetime.now(timezone.utc)
    nas_secret = uuid.uuid4()
    runtime_secret = uuid.uuid4()
    for secret_id, secret_type in (
        (nas_secret, "NAS_SMB_USERNAME_PASSWORD"),
        (runtime_secret, "DIFY_DATASET_SERVICE_TOKEN"),
    ):
        session.execute(
            secret_records.insert().values(
                secret_id=secret_id,
                tenant_id=tenant.tenant_id,
                secret_type=secret_type,
                status="ACTIVE",
                key_version="v1",
                ciphertext=b"fixture",
                data_nonce=b"fixture",
                wrapped_dek=b"fixture",
                wrap_nonce=b"fixture",
                created_at=now,
                updated_at=now,
            )
        )
    source = KnowledgeSource(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        source_type="NAS_SMB",
        source_name="NAS / SMB",
        credential_ref=str(nas_secret),
        health_status="UNKNOWN",
        freshness_status="UNKNOWN",
    )
    binding = KnowledgeRuntimeBinding(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-1",
        runtime_dataset_id="dataset-1",
        credential_ref=runtime_secret,
        status="ACTIVE",
        last_validated_at=now,
    )
    session.add_all([source, binding])
    session.flush()
    state = KnowledgeSourceSyncState(
        tenant_id=tenant.tenant_id,
        source_id=source.source_id,
        scope_kind="SMB_SHARE",
        scope_ref=NAS_SMB_HERO_SCOPE_REF,
        change_cursor=None,
        sync_generation=0,
        status="NEVER_SYNCED",
    )
    session.add(state)
    session.commit()
    return locals()


def sync(
    session: Session,
    target: dict[str, object],
    share_root: Path,
    scratch: Path,
    runtime: RecordingRuntimeAdapter,
    dispatcher: RecordingDispatcher,
):
    snapshot = MountedShareAdapter(
        share_root,
        expected_scope_ref=NAS_SMB_HERO_SCOPE_REF,
        max_file_bytes=50 * 1024 * 1024,
    ).materialize_snapshot(scratch)
    try:
        return NasSmbSyncService.sync_once(
            session,
            tenant_id=target["tenant"].tenant_id,
            source_id=target["source"].source_id,
            actor_membership_id=target["membership"].membership_id,
            snapshot=snapshot,
            cleanup_dispatcher=dispatcher,
            normalizer=RecordingNormalizer(),
            runtime_adapter=runtime,
            activation_poll_interval_seconds=0,
        )
    finally:
        snapshot.cleanup()


def test_full_scan_ingests_updates_and_confirms_delete(
    tmp_path: Path,
) -> None:
    share = tmp_path / "share"
    scratch = tmp_path / "scratch"
    share.mkdir()
    scratch.mkdir()
    source_file = share / "hero.pdf"
    source_file.write_bytes(b"%PDF-1.7\ninitial")
    dispatcher = RecordingDispatcher()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        runtime = RecordingRuntimeAdapter()
        first = sync(session, target, share, scratch, runtime, dispatcher)
        session.expire_all()
        item = session.scalar(select(KnowledgeSourceItem))
        document = session.get(Document, item.document_id)
        first_active = document.active_document_version_id
        assert first.sync_generation == 1
        assert first.ready_files == 1
        assert first.change_cursor.startswith("sha256:")
        assert item.source_item_id == "hero.pdf"
        assert item.status == "ACTIVE"
        assert len(tuple(session.scalars(select(KnowledgeAclEntry)))) == 1

        unchanged = sync(session, target, share, scratch, RecordingRuntimeAdapter(), dispatcher)
        assert unchanged.unchanged_files == 1
        assert unchanged.sync_generation == 2

        source_file.write_bytes(b"%PDF-1.7\nchanged")
        updated_runtime = RecordingRuntimeAdapter()
        updated = sync(session, target, share, scratch, updated_runtime, dispatcher)
        session.expire_all()
        document = session.get(Document, item.document_id)
        assert updated.ready_files == 1
        assert document.active_document_version_id != first_active
        assert len(tuple(session.scalars(select(DocumentVersion)))) == 2

        source_file.unlink()
        deleted = sync(session, target, share, scratch, RecordingRuntimeAdapter(), dispatcher)
        session.expire_all()
        item = session.scalar(select(KnowledgeSourceItem))
        document = session.get(Document, item.document_id)
        assert deleted.reconcile_required == 1
        assert item.status == "RECONCILE_REQUIRED"
        assert document.lifecycle_status == "DELETING"
        assert document.active_document_version_id is None
        assert dispatcher.cleanup == [
            DocumentCleanupJobPayload(
                tenant_id=target["tenant"].tenant_id,
                document_id=document.document_id,
            )
        ]


def test_failed_modified_ingest_preserves_active_version_and_checkpoint(tmp_path: Path) -> None:
    share = tmp_path / "share"
    scratch = tmp_path / "scratch"
    share.mkdir()
    scratch.mkdir()
    source_file = share / "hero.pdf"
    source_file.write_bytes(b"%PDF-1.7\ninitial")
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, share, scratch, RecordingRuntimeAdapter(), RecordingDispatcher())
        document = session.scalar(select(Document))
        active_id = document.active_document_version_id
        state = session.scalar(select(KnowledgeSourceSyncState))
        cursor = state.change_cursor
        source_file.write_bytes(b"%PDF-1.7\nchanged")

        with pytest.raises(NasSmbSyncFailed) as error:
            sync(
                session,
                target,
                share,
                scratch,
                RecordingRuntimeAdapter(fail_ingest=True),
                RecordingDispatcher(),
            )

        session.expire_all()
        assert error.value.code == NasSmbSyncErrorCode.RUNTIME_FAILED
        assert session.get(Document, document.document_id).active_document_version_id == active_id
        state = session.scalar(select(KnowledgeSourceSyncState))
        assert state.change_cursor == cursor
        assert state.sync_generation == 1
        assert state.status == "DEGRADED"


def test_cross_tenant_sync_fails_before_scanning(tmp_path: Path) -> None:
    share = tmp_path / "share"
    scratch = tmp_path / "scratch"
    share.mkdir()
    scratch.mkdir()
    (share / "hero.pdf").write_bytes(b"%PDF-1.7\ninitial")
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        snapshot = MountedShareAdapter(
            share,
            expected_scope_ref=NAS_SMB_HERO_SCOPE_REF,
            max_file_bytes=50 * 1024 * 1024,
        ).materialize_snapshot(scratch)
        try:
            with pytest.raises(NasSmbSyncFailed) as error:
                NasSmbSyncService.sync_once(
                    session,
                    tenant_id=target["other_tenant"].tenant_id,
                    source_id=target["source"].source_id,
                    actor_membership_id=target["membership"].membership_id,
                    snapshot=snapshot,
                    cleanup_dispatcher=RecordingDispatcher(),
                    normalizer=RecordingNormalizer(),
                    runtime_adapter=RecordingRuntimeAdapter(),
                )
        finally:
            snapshot.cleanup()
        assert error.value.code == NasSmbSyncErrorCode.TARGET_NOT_FOUND


def test_cleanup_queue_rejection_rolls_back_delete_transition(tmp_path: Path) -> None:
    share = tmp_path / "share"
    scratch = tmp_path / "scratch"
    share.mkdir()
    scratch.mkdir()
    source_file = share / "hero.pdf"
    source_file.write_bytes(b"%PDF-1.7\ninitial")
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(
            session,
            target,
            share,
            scratch,
            RecordingRuntimeAdapter(),
            RecordingDispatcher(),
        )
        source_file.unlink()
        with pytest.raises(NasSmbSyncFailed) as exc_info:
            sync(
                session,
                target,
                share,
                scratch,
                RecordingRuntimeAdapter(),
                RejectingDispatcher(),
            )
        assert exc_info.value.code == NasSmbSyncErrorCode.CLEANUP_QUEUE_FAILED
        session.expire_all()
        item = session.scalar(select(KnowledgeSourceItem))
        document = session.get(Document, item.document_id)
        state = session.scalar(select(KnowledgeSourceSyncState))
        assert item.status == "ACTIVE"
        assert document.lifecycle_status == "ACTIVE"
        assert document.active_document_version_id is not None
        assert state.sync_generation == 1
        assert state.last_error_code == "NAS_SMB:CLEANUP_QUEUE_FAILED"


@pytest.mark.parametrize("mutation", ["generation", "scope"])
def test_concurrent_generation_or_scope_change_fails_closed_without_advancing_checkpoint(
    tmp_path: Path, mutation: str,
) -> None:
    share = tmp_path / "share"
    scratch = tmp_path / "scratch"
    share.mkdir()
    scratch.mkdir()
    (share / "hero.pdf").write_bytes(b"%PDF-1.7\ninitial")
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)

        def change_generation() -> None:
            with Session(ENGINE) as concurrent:
                state = concurrent.scalar(select(KnowledgeSourceSyncState).with_for_update())
                if mutation == "generation":
                    state.sync_generation = 7
                    state.status = "DEGRADED"
                    state.last_error_code = "NAS_SMB:CONCURRENT_TEST"
                else:
                    state.scope_ref = "cifs://127.0.0.1:14445/drifted"
                concurrent.commit()

        with pytest.raises(NasSmbSyncFailed) as exc_info:
            sync(
                session,
                target,
                share,
                scratch,
                RecordingRuntimeAdapter(after_ingest=change_generation),
                RecordingDispatcher(),
            )
        assert exc_info.value.code == NasSmbSyncErrorCode.CONCURRENT_SYNC
        with Session(ENGINE) as verification:
            state = verification.scalar(select(KnowledgeSourceSyncState))
            assert state.sync_generation == (7 if mutation == "generation" else 0)
            assert state.scope_ref == (
                NAS_SMB_HERO_SCOPE_REF
                if mutation == "generation"
                else "cifs://127.0.0.1:14445/drifted"
            )
            assert state.change_cursor is None


def test_deleted_source_item_is_not_silently_recreated(tmp_path: Path) -> None:
    share = tmp_path / "share"
    scratch = tmp_path / "scratch"
    share.mkdir()
    scratch.mkdir()
    source_file = share / "hero.pdf"
    source_file.write_bytes(b"%PDF-1.7\ninitial")
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(
            session,
            target,
            share,
            scratch,
            RecordingRuntimeAdapter(),
            RecordingDispatcher(),
        )
        item = session.scalar(select(KnowledgeSourceItem))
        item.status = "DELETED"
        session.get(Document, item.document_id).lifecycle_status = "DELETED"
        session.commit()
        with pytest.raises(NasSmbSyncFailed) as exc_info:
            sync(
                session,
                target,
                share,
                scratch,
                RecordingRuntimeAdapter(),
                RecordingDispatcher(),
            )
        assert exc_info.value.code == NasSmbSyncErrorCode.TARGET_NOT_FOUND
        assert session.scalar(select(func.count()).select_from(KnowledgeSourceItem)) == 1


def test_missing_item_with_building_mapping_is_not_queued_for_cleanup(
    tmp_path: Path,
) -> None:
    share = tmp_path / "share"
    scratch = tmp_path / "scratch"
    share.mkdir()
    scratch.mkdir()
    source_file = share / "hero.pdf"
    source_file.write_bytes(b"%PDF-1.7\ninitial")
    dispatcher = RecordingDispatcher()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(
            session,
            target,
            share,
            scratch,
            RecordingRuntimeAdapter(),
            dispatcher,
        )
        mapping = session.scalar(select(KnowledgeRuntimeMapping))
        mapping.status = "BUILDING"
        session.commit()
        source_file.unlink()
        with pytest.raises(NasSmbSyncFailed) as exc_info:
            sync(
                session,
                target,
                share,
                scratch,
                RecordingRuntimeAdapter(),
                dispatcher,
            )
        assert exc_info.value.code == NasSmbSyncErrorCode.CONCURRENT_SYNC
        assert dispatcher.cleanup == []
