from __future__ import annotations

import hashlib
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")
os.environ.setdefault("DEPLOYMENT_MODE", "CUSTOMER_OWNED_CLOUD_PRIVATE")
os.environ.setdefault("DEPLOYMENT_ENVIRONMENT", "TEST")

from app.evidence_normalizer import PdfLocator, make_evidence_chunk
from app.google_drive_adapter import (
    GoogleDriveAdapterError,
    GoogleDriveChange,
    GoogleDriveChangesPage,
    GoogleDriveErrorCode,
    GoogleDriveFile,
    GoogleDriveFilesPage,
)
from app.google_drive_sync_service import (
    GoogleDriveSyncErrorCode,
    GoogleDriveSyncFailed,
    GoogleDriveSyncService,
    _Counters,
    _map_adapter_error,
)
from app.models import (
    Document,
    DocumentVersion,
    Event,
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
from app.runtime_adapter import (
    RuntimeAdapterError,
    RuntimeAdapterErrorCode,
    RuntimeIngestResult,
    RuntimeRetrievalCandidate,
    RuntimeSegmentRef,
)


PDF = b"%PDF-1.7\nGoogle Drive Hero"
PDF_MIME = "application/pdf"
FOLDER_ID = "folder-1"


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


class NeverReadSecretStore:
    def read(self, *_args: object) -> str:
        raise AssertionError("adapter factory owns the credential read in this test")


class RecordingNormalizer:
    def __init__(self, expected_payload: bytes = PDF) -> None:
        self.expected_payload = expected_payload

    def normalize(self, original_path: Path, media_type: str, document_version_id: object):
        assert original_path.read_bytes() == self.expected_payload
        assert media_type == PDF_MIME
        return (make_evidence_chunk("Drive evidence", PdfLocator(page=1)),)


class RecordingRuntimeAdapter:
    def __init__(self, *, fail_ingest: bool = False) -> None:
        self.fail_ingest = fail_ingest
        self.ingest_calls: list[object] = []
        self.retrieve_calls: list[object] = []

    def ingest(self, request: object) -> RuntimeIngestResult:
        self.ingest_calls.append(request)
        if self.fail_ingest:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.UNAVAILABLE)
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
        self.retrieve_calls.append(request)
        mapping_id = request.allowed_runtime_mapping_ids[0]
        ingest = self.ingest_calls[-1]
        return (
            RuntimeRetrievalCandidate(
                runtime_mapping_id=mapping_id,
                runtime_document_id=f"runtime-{ingest.document_version_id}",
                runtime_segment_id=f"segment-{ingest.document_version_id}",
                text="Drive evidence",
                score=1.0,
            ),
        )

    def retire_document(self, *_args: object) -> None:
        return None


class FakeDriveAdapter:
    def __init__(self) -> None:
        self.start_token = "cursor-0"
        self.files_pages: dict[str | None, GoogleDriveFilesPage | Exception] = {}
        self.changes_pages: dict[str, GoogleDriveChangesPage | Exception] = {}
        self.file_metadata: dict[str, GoogleDriveFile | Exception] = {}
        self.payloads: dict[str, bytes] = {}
        self.calls: list[tuple[str, object]] = []

    def get_start_page_token(self) -> str:
        self.calls.append(("start", None))
        return self.start_token

    def list_selected_folder_page(
        self, folder_id: str, *, page_token: str | None
    ) -> GoogleDriveFilesPage:
        self.calls.append(("files", (folder_id, page_token)))
        value = self.files_pages[page_token]
        if isinstance(value, Exception):
            raise value
        return value

    def list_changes_page(self, page_token: str) -> GoogleDriveChangesPage:
        self.calls.append(("changes", page_token))
        value = self.changes_pages[page_token]
        if isinstance(value, Exception):
            raise value
        return value

    def get_file_metadata(self, file_id: str) -> GoogleDriveFile:
        self.calls.append(("metadata", file_id))
        value = self.file_metadata.get(
            file_id,
            GoogleDriveAdapterError(GoogleDriveErrorCode.NOT_FOUND),
        )
        if isinstance(value, Exception):
            raise value
        return value

    def download_file(self, file_id: str, destination: object, *, max_bytes: int) -> int:
        self.calls.append(("download", file_id))
        payload = self.payloads[file_id]
        if len(payload) > max_bytes:
            raise GoogleDriveAdapterError(GoogleDriveErrorCode.FILE_TOO_LARGE)
        destination.write(payload)
        return len(payload)


class RecordingCleanupDispatcher:
    def __init__(self, *, accepted: bool = True) -> None:
        self.accepted = accepted
        self.payloads: list[object] = []

    def enqueue_document_cleanup(self, payload: object) -> bool:
        self.payloads.append(payload)
        return self.accepted


def test_adapter_error_mapping_preserves_verified_oauth_revocation() -> None:
    assert (
        _map_adapter_error(
            GoogleDriveAdapterError(GoogleDriveErrorCode.OAUTH_REFRESH_REVOKED)
        )
        == GoogleDriveSyncErrorCode.OAUTH_REFRESH_REVOKED
    )
    assert (
        _map_adapter_error(
            GoogleDriveAdapterError(GoogleDriveErrorCode.CREDENTIAL_INVALID)
        )
        == GoogleDriveSyncErrorCode.CREDENTIAL_INVALID
    )
    assert (
        _map_adapter_error(GoogleDriveAdapterError(GoogleDriveErrorCode.UNAUTHORIZED))
        == GoogleDriveSyncErrorCode.PROVIDER_UNAUTHORIZED
    )


def drive_file(
    *,
    version: str = "1",
    payload: bytes = PDF,
    file_id: str = "file-1",
    name: str = "hero.pdf",
    mime_type: str = PDF_MIME,
    parents: tuple[str, ...] = (FOLDER_ID,),
) -> GoogleDriveFile:
    return GoogleDriveFile(
        file_id=file_id,
        name=name,
        mime_type=mime_type,
        modified_at=datetime(2026, 9, 4, tzinfo=timezone.utc),
        version=version,
        parents=parents,
        size_bytes=len(payload),
        trashed=False,
    )


def seed(session: Session) -> dict[str, object]:
    tenant = Tenant(name="Tenant A", status="ACTIVE")
    other_tenant = Tenant(name="Tenant B", status="ACTIVE")
    user = User(primary_display_name="Drive Owner", status="ACTIVE")
    session.add_all([tenant, other_tenant, user])
    session.flush()
    from app.models import Deployment

    session.add(
        Deployment(
            tenant_id=tenant.tenant_id,
            deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
            environment="TEST",
            lifecycle_status="ACTIVE",
            health_status="UNKNOWN",
        )
    )
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        membership_status="ACTIVE",
    )
    knowledge_base = KnowledgeBase(
        tenant_id=tenant.tenant_id,
        name="Drive KB",
        status="ACTIVE",
    )
    session.add_all([membership, knowledge_base])
    session.flush()
    now = datetime.now(timezone.utc)
    drive_secret = uuid.uuid4()
    runtime_secret = uuid.uuid4()
    for secret_id, secret_type in (
        (drive_secret, "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"),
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
        source_type="GOOGLE_DRIVE",
        source_name="Hero Drive",
        credential_ref=str(drive_secret),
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
    session.commit()
    return locals()


def make_initial_adapter() -> FakeDriveAdapter:
    adapter = FakeDriveAdapter()
    adapter.files_pages[None] = GoogleDriveFilesPage(
        files=(drive_file(),), next_page_token=None
    )
    adapter.changes_pages["cursor-0"] = GoogleDriveChangesPage(
        changes=(), next_page_token=None, new_start_page_token="cursor-1"
    )
    adapter.payloads["file-1"] = PDF
    return adapter


def sync(
    session: Session,
    target: dict[str, object],
    adapter: FakeDriveAdapter,
    tmp_path: Path,
    runtime: RecordingRuntimeAdapter,
    *,
    normalizer: RecordingNormalizer | None = None,
):
    factory_calls: list[dict[str, object]] = []

    def factory(db: object, **kwargs: object) -> FakeDriveAdapter:
        factory_calls.append({"db": db, **kwargs})
        return adapter

    result = GoogleDriveSyncService.sync_once(
        session,
        tenant_id=target["tenant"].tenant_id,
        source_id=target["source"].source_id,
        selected_folder_id=FOLDER_ID,
        actor_membership_id=target["membership"].membership_id,
        secret_store=NeverReadSecretStore(),
        normalizer=normalizer or RecordingNormalizer(),
        runtime_adapter=runtime,
        scratch_directory=tmp_path,
        max_file_bytes=1024 * 1024,
        activation_poll_interval_seconds=0,
        adapter_factory=factory,
    )
    assert factory_calls[0]["credential_ref"] == target["drive_secret"]
    return result


def refresh(
    session: Session,
    target: dict[str, object],
    adapter: FakeDriveAdapter,
    tmp_path: Path,
    runtime: RecordingRuntimeAdapter,
    *,
    normalizer: RecordingNormalizer | None = None,
    cleanup_dispatcher: RecordingCleanupDispatcher | None = None,
):
    factory_calls: list[dict[str, object]] = []

    def factory(db: object, **kwargs: object) -> FakeDriveAdapter:
        factory_calls.append({"db": db, **kwargs})
        return adapter

    result = GoogleDriveSyncService.refresh_selected_folder_once(
        session,
        tenant_id=target["tenant"].tenant_id,
        source_id=target["source"].source_id,
        selected_folder_id=FOLDER_ID,
        actor_membership_id=target["membership"].membership_id,
        secret_store=NeverReadSecretStore(),
        normalizer=normalizer or RecordingNormalizer(),
        runtime_adapter=runtime,
        cleanup_dispatcher=cleanup_dispatcher or RecordingCleanupDispatcher(),
        scratch_directory=tmp_path,
        max_file_bytes=1024 * 1024,
        activation_poll_interval_seconds=0,
        adapter_factory=factory,
    )
    assert factory_calls[0]["credential_ref"] == target["drive_secret"]
    return result


def test_complete_refresh_confirms_trashed_item_and_enqueues_cleanup_once(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        item = session.scalar(select(KnowledgeSourceItem))
        document_id = item.document_id

        adapter = FakeDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(files=(), next_page_token=None)
        adapter.file_metadata["file-1"] = drive_file(parents=(),)
        adapter.file_metadata["file-1"] = GoogleDriveFile(
            **{**adapter.file_metadata["file-1"].__dict__, "trashed": True}
        )
        dispatcher = RecordingCleanupDispatcher()

        result = refresh(
            session,
            target,
            adapter,
            tmp_path,
            RecordingRuntimeAdapter(),
            cleanup_dispatcher=dispatcher,
        )

        session.expire_all()
        item = session.scalar(select(KnowledgeSourceItem))
        document = session.get(Document, document_id)
        state = session.scalar(select(KnowledgeSourceSyncState))
        pending_events = tuple(
            session.scalars(
                select(Event).where(
                    Event.event_type == "knowledge_source.item_delete_pending"
                )
            )
        )
        assert result.reconcile_required == 1
        assert item.status == "RECONCILE_REQUIRED"
        assert document.lifecycle_status == "DELETING"
        assert document.active_document_version_id is None
        assert len(dispatcher.payloads) == 1
        assert dispatcher.payloads[0].tenant_id == target["tenant"].tenant_id
        assert dispatcher.payloads[0].document_id == document_id
        assert len(pending_events) == 1
        assert pending_events[0].payload["reason"] == "PROVIDER_TRASHED"
        assert state.status == "DEGRADED"
        assert state.last_error_code == "GOOGLE_DRIVE:DELETE_PENDING"
        assert adapter.calls[-1] == ("metadata", "file-1")


def test_confirmed_delete_queue_rejection_preserves_active_document(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        document = session.scalar(select(Document))
        prior_active_version_id = document.active_document_version_id

        adapter = FakeDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(files=(), next_page_token=None)
        adapter.file_metadata["file-1"] = GoogleDriveFile(
            **{**drive_file(parents=()).__dict__, "trashed": True}
        )
        dispatcher = RecordingCleanupDispatcher(accepted=False)

        with pytest.raises(GoogleDriveSyncFailed) as error:
            refresh(
                session,
                target,
                adapter,
                tmp_path,
                RecordingRuntimeAdapter(),
                cleanup_dispatcher=dispatcher,
            )

        session.expire_all()
        item = session.scalar(select(KnowledgeSourceItem))
        current_document = session.get(Document, document.document_id)
        state = session.scalar(select(KnowledgeSourceSyncState))
        pending_events = tuple(
            session.scalars(
                select(Event).where(
                    Event.event_type == "knowledge_source.item_delete_pending"
                )
            )
        )
        assert error.value.code == GoogleDriveSyncErrorCode.CLEANUP_QUEUE_FAILED
        assert item.status == "RECONCILE_REQUIRED"
        assert current_document.lifecycle_status == "ACTIVE"
        assert current_document.active_document_version_id == prior_active_version_id
        assert state.sync_generation == 1
        assert state.last_error_code == "GOOGLE_DRIVE:CLEANUP_QUEUE_FAILED"
        assert len(dispatcher.payloads) == 1
        assert pending_events == ()


def test_missing_refresh_item_moved_out_remains_reconcile_only(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        document = session.scalar(select(Document))
        prior_active_version_id = document.active_document_version_id

        adapter = FakeDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(files=(), next_page_token=None)
        adapter.file_metadata["file-1"] = drive_file(parents=("other-folder",))
        dispatcher = RecordingCleanupDispatcher()

        result = refresh(
            session,
            target,
            adapter,
            tmp_path,
            RecordingRuntimeAdapter(),
            cleanup_dispatcher=dispatcher,
        )

        session.expire_all()
        item = session.scalar(select(KnowledgeSourceItem))
        current_document = session.get(Document, document.document_id)
        state = session.scalar(select(KnowledgeSourceSyncState))
        assert result.reconcile_required == 1
        assert item.status == "RECONCILE_REQUIRED"
        assert current_document.lifecycle_status == "ACTIVE"
        assert current_document.active_document_version_id == prior_active_version_id
        assert state.last_error_code == "GOOGLE_DRIVE:RECONCILE_REQUIRED"
        assert dispatcher.payloads == []


def test_missing_refresh_item_still_in_scope_fails_closed(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        document = session.scalar(select(Document))
        prior_active_version_id = document.active_document_version_id

        adapter = FakeDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(files=(), next_page_token=None)
        adapter.file_metadata["file-1"] = drive_file()
        dispatcher = RecordingCleanupDispatcher()

        with pytest.raises(GoogleDriveSyncFailed) as error:
            refresh(
                session,
                target,
                adapter,
                tmp_path,
                RecordingRuntimeAdapter(),
                cleanup_dispatcher=dispatcher,
            )

        session.expire_all()
        item = session.scalar(select(KnowledgeSourceItem))
        current_document = session.get(Document, document.document_id)
        state = session.scalar(select(KnowledgeSourceSyncState))
        assert error.value.code == GoogleDriveSyncErrorCode.PROVIDER_INVALID
        assert item.status == "RECONCILE_REQUIRED"
        assert current_document.lifecycle_status == "ACTIVE"
        assert current_document.active_document_version_id == prior_active_version_id
        assert state.last_error_code == "GOOGLE_DRIVE:PROVIDER_INVALID"
        assert dispatcher.payloads == []


@pytest.mark.parametrize(
    ("adapter_code", "sync_code"),
    (
        (GoogleDriveErrorCode.UNAUTHORIZED, GoogleDriveSyncErrorCode.PROVIDER_UNAUTHORIZED),
        (
            GoogleDriveErrorCode.TEMPORARILY_UNAVAILABLE,
            GoogleDriveSyncErrorCode.PROVIDER_UNAVAILABLE,
        ),
    ),
)
def test_confirmed_delete_probe_failure_never_deletes_product(
    tmp_path: Path,
    adapter_code: GoogleDriveErrorCode,
    sync_code: GoogleDriveSyncErrorCode,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        document = session.scalar(select(Document))
        prior_active_version_id = document.active_document_version_id

        adapter = FakeDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(files=(), next_page_token=None)
        adapter.file_metadata["file-1"] = GoogleDriveAdapterError(adapter_code)
        dispatcher = RecordingCleanupDispatcher()

        with pytest.raises(GoogleDriveSyncFailed) as error:
            refresh(
                session,
                target,
                adapter,
                tmp_path,
                RecordingRuntimeAdapter(),
                cleanup_dispatcher=dispatcher,
            )

        session.expire_all()
        item = session.scalar(select(KnowledgeSourceItem))
        current_document = session.get(Document, document.document_id)
        assert error.value.code == sync_code
        assert item.status == "RECONCILE_REQUIRED"
        assert current_document.lifecycle_status == "ACTIVE"
        assert current_document.active_document_version_id == prior_active_version_id
        assert dispatcher.payloads == []


def test_repeated_refresh_does_not_enqueue_confirmed_delete_twice(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())

        adapter = FakeDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(files=(), next_page_token=None)
        adapter.file_metadata["file-1"] = GoogleDriveFile(
            **{**drive_file(parents=()).__dict__, "trashed": True}
        )
        first_dispatcher = RecordingCleanupDispatcher()
        refresh(
            session,
            target,
            adapter,
            tmp_path,
            RecordingRuntimeAdapter(),
            cleanup_dispatcher=first_dispatcher,
        )
        blocked_adapter = FakeDriveAdapter()
        second_dispatcher = RecordingCleanupDispatcher()

        with pytest.raises(GoogleDriveSyncFailed) as error:
            refresh(
                session,
                target,
                blocked_adapter,
                tmp_path,
                RecordingRuntimeAdapter(),
                cleanup_dispatcher=second_dispatcher,
            )

        session.expire_all()
        document = session.scalar(select(Document))
        state = session.scalar(select(KnowledgeSourceSyncState))
        pending_events = tuple(
            session.scalars(
                select(Event).where(
                    Event.event_type == "knowledge_source.item_delete_pending"
                )
            )
        )
        assert error.value.code == GoogleDriveSyncErrorCode.CONCURRENT_SYNC
        assert state.sync_generation == 2
        assert document.lifecycle_status == "DELETING"
        assert state.last_error_code == "GOOGLE_DRIVE:DELETE_PENDING"
        assert len(first_dispatcher.payloads) == 1
        assert second_dispatcher.payloads == []
        assert blocked_adapter.calls == []
        assert len(pending_events) == 1


def test_initial_scan_ingests_to_ready_then_commits_catchup_cursor(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        adapter = make_initial_adapter()
        runtime = RecordingRuntimeAdapter()

        result = sync(session, target, adapter, tmp_path, runtime)

        session.expire_all()
        state = session.scalar(select(KnowledgeSourceSyncState))
        item = session.scalar(select(KnowledgeSourceItem))
        document = session.get(Document, item.document_id)
        version = session.get(DocumentVersion, document.active_document_version_id)
        assert result.processed_files == 1
        assert result.ready_files == 1
        assert result.change_cursor == "cursor-1"
        assert state.status == "HEALTHY"
        assert state.sync_generation == 1
        assert state.change_cursor == "cursor-1"
        assert item.source_item_id == "file-1"
        assert item.status == "ACTIVE"
        assert document.source_id == target["source"].source_id
        assert version.readiness_status == "READY"
        assert len(runtime.ingest_calls) == 1
        acl_rows = tuple(session.scalars(select(KnowledgeAclEntry)))
        assert len(acl_rows) == 1, [
            (
                row.acl_entry_id,
                row.document_id,
                row.subject_type,
                row.membership_id,
            )
            for row in acl_rows
        ]
        assert list(tmp_path.iterdir()) == []
        assert adapter.calls[:3] == [
            ("start", None),
            ("files", (FOLDER_ID, None)),
            ("download", "file-1"),
        ]


def test_incremental_unchanged_content_is_idempotent(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        first_runtime = RecordingRuntimeAdapter()
        sync(session, target, make_initial_adapter(), tmp_path, first_runtime)
        original_document = session.scalar(select(Document))
        original_version_id = original_document.active_document_version_id

        adapter = FakeDriveAdapter()
        adapter.payloads["file-1"] = PDF
        adapter.changes_pages["cursor-1"] = GoogleDriveChangesPage(
            changes=(GoogleDriveChange("file-1", False, drive_file(version="2")),),
            next_page_token=None,
            new_start_page_token="cursor-2",
        )
        second_runtime = RecordingRuntimeAdapter()
        result = sync(session, target, adapter, tmp_path, second_runtime)

        session.expire_all()
        item = session.scalar(select(KnowledgeSourceItem))
        document = session.get(Document, original_document.document_id)
        version = session.get(DocumentVersion, original_version_id)
        assert result.unchanged_files == 1
        assert result.change_cursor == "cursor-2"
        assert session.scalar(select(func.count()).select_from(DocumentVersion)) == 1
        assert document.active_document_version_id == original_version_id
        assert version.readiness_status == "READY"
        assert version.content_hash == hashlib.sha256(PDF).hexdigest()
        assert item.source_version == "2"
        assert version.source_version == "1"
        assert second_runtime.ingest_calls == []


def test_incremental_changed_content_keeps_document_and_creates_new_ready_version(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        original_item = session.scalar(select(KnowledgeSourceItem))
        original_document_id = original_item.document_id
        changed = PDF + b" changed"
        adapter = FakeDriveAdapter()
        adapter.payloads["file-1"] = changed
        adapter.changes_pages["cursor-1"] = GoogleDriveChangesPage(
            changes=(
                GoogleDriveChange(
                    "file-1", False, drive_file(version="2", payload=changed)
                ),
            ),
            next_page_token=None,
            new_start_page_token="cursor-2",
        )

        result = sync(
            session,
            target,
            adapter,
            tmp_path,
            RecordingRuntimeAdapter(),
            normalizer=RecordingNormalizer(changed),
        )

        session.expire_all()
        item = session.scalar(select(KnowledgeSourceItem))
        document = session.get(Document, original_document_id)
        versions = tuple(
            session.scalars(
                select(DocumentVersion)
                .where(DocumentVersion.document_id == original_document_id)
                .order_by(DocumentVersion.version_number)
            )
        )
        assert result.ready_files == 1
        assert item.document_id == original_document_id
        assert [version.version_number for version in versions] == [1, 2]
        assert document.active_document_version_id == versions[1].document_version_id
        assert versions[1].readiness_status == "READY"


def test_selected_folder_refresh_ingests_changed_file_without_consuming_changes(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        changed = PDF + b" selected-folder-refresh"
        adapter = FakeDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(
            files=(drive_file(version="2", payload=changed),),
            next_page_token=None,
        )
        adapter.payloads["file-1"] = changed
        runtime = RecordingRuntimeAdapter()

        result = refresh(
            session,
            target,
            adapter,
            tmp_path,
            runtime,
            normalizer=RecordingNormalizer(changed),
        )

        session.expire_all()
        state = session.scalar(select(KnowledgeSourceSyncState))
        versions = tuple(
            session.scalars(select(DocumentVersion).order_by(DocumentVersion.version_number))
        )
        document = session.scalar(select(Document))
        assert result.sync_generation == 2
        assert result.change_cursor == "cursor-1"
        assert state.sync_generation == 2
        assert state.change_cursor == "cursor-1"
        assert [version.version_number for version in versions] == [1, 2]
        assert versions[1].readiness_status == "READY"
        assert document.active_document_version_id == versions[1].document_version_id
        assert len(runtime.ingest_calls) == 1
        assert not any(call[0] in {"start", "changes"} for call in adapter.calls)


def test_selected_folder_refresh_same_bytes_is_idempotent_and_preserves_cursor(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        adapter = FakeDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(
            files=(drive_file(version="2"),), next_page_token=None
        )
        adapter.payloads["file-1"] = PDF
        runtime = RecordingRuntimeAdapter()

        result = refresh(session, target, adapter, tmp_path, runtime)

        state = session.scalar(select(KnowledgeSourceSyncState))
        assert result.unchanged_files == 1
        assert result.sync_generation == 2
        assert result.change_cursor == "cursor-1"
        assert state.change_cursor == "cursor-1"
        assert session.scalar(select(func.count()).select_from(DocumentVersion)) == 1
        assert runtime.ingest_calls == []


def test_selected_folder_refresh_missing_item_only_requires_reconcile(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        document = session.scalar(select(Document))
        old_active = document.active_document_version_id
        adapter = FakeDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(files=(), next_page_token=None)

        result = refresh(session, target, adapter, tmp_path, RecordingRuntimeAdapter())

        session.expire_all()
        state = session.scalar(select(KnowledgeSourceSyncState))
        item = session.scalar(select(KnowledgeSourceItem))
        current_document = session.get(Document, document.document_id)
        assert result.reconcile_required == 1
        assert result.change_cursor == "cursor-1"
        assert state.sync_generation == 2
        assert state.status == "DEGRADED"
        assert item.status == "RECONCILE_REQUIRED"
        assert current_document.lifecycle_status == "ACTIVE"
        assert current_document.active_document_version_id == old_active


def test_selected_folder_refresh_partial_pagination_preserves_state_and_items(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        adapter = FakeDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(
            files=(), next_page_token="page-2"
        )
        adapter.files_pages["page-2"] = GoogleDriveAdapterError(
            GoogleDriveErrorCode.TEMPORARILY_UNAVAILABLE
        )

        with pytest.raises(GoogleDriveSyncFailed) as error:
            refresh(session, target, adapter, tmp_path, RecordingRuntimeAdapter())

        state = session.scalar(select(KnowledgeSourceSyncState))
        item = session.scalar(select(KnowledgeSourceItem))
        assert error.value.code == GoogleDriveSyncErrorCode.PROVIDER_UNAVAILABLE
        assert state.change_cursor == "cursor-1"
        assert state.sync_generation == 1
        assert item.status == "ACTIVE"


def test_selected_folder_refresh_fails_closed_on_concurrent_generation_drift(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())

        class DriftingDriveAdapter(FakeDriveAdapter):
            def list_selected_folder_page(
                self, folder_id: str, *, page_token: str | None
            ) -> GoogleDriveFilesPage:
                state = session.scalar(select(KnowledgeSourceSyncState))
                state.sync_generation = 99
                session.commit()
                return super().list_selected_folder_page(folder_id, page_token=page_token)

        adapter = DriftingDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(
            files=(drive_file(version="2"),), next_page_token=None
        )
        adapter.payloads["file-1"] = PDF

        with pytest.raises(GoogleDriveSyncFailed) as error:
            refresh(session, target, adapter, tmp_path, RecordingRuntimeAdapter())

        state = session.scalar(select(KnowledgeSourceSyncState))
        assert error.value.code == GoogleDriveSyncErrorCode.CONCURRENT_SYNC
        assert state.change_cursor == "cursor-1"
        assert state.sync_generation == 99
        assert not any(call[0] in {"start", "changes"} for call in adapter.calls)


def test_runtime_failure_preserves_prior_cursor_and_active_version(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(
            session,
            target,
            make_initial_adapter(),
            tmp_path,
            RecordingRuntimeAdapter(),
        )
        old_document = session.scalar(select(Document))
        old_active = old_document.active_document_version_id
        changed = PDF + b" changed"
        adapter = FakeDriveAdapter()
        adapter.payloads["file-1"] = changed
        adapter.changes_pages["cursor-1"] = GoogleDriveChangesPage(
            changes=(
                GoogleDriveChange(
                    "file-1", False, drive_file(version="2", payload=changed)
                ),
            ),
            next_page_token=None,
            new_start_page_token="cursor-2",
        )

        with pytest.raises(GoogleDriveSyncFailed) as error:
            sync(
                session,
                target,
                adapter,
                tmp_path,
                RecordingRuntimeAdapter(fail_ingest=True),
                normalizer=RecordingNormalizer(changed),
            )

        session.expire_all()
        state = session.scalar(select(KnowledgeSourceSyncState))
        document = session.get(Document, old_document.document_id)
        versions = tuple(session.scalars(select(DocumentVersion)))
        assert error.value.code == GoogleDriveSyncErrorCode.RUNTIME_FAILED
        assert state.change_cursor == "cursor-1"
        assert state.sync_generation == 1
        assert state.status == "DEGRADED"
        assert document.active_document_version_id == old_active
        assert len(versions) == 2
        assert any(version.readiness_status == "FAILED" for version in versions)

        retry_runtime = RecordingRuntimeAdapter()
        retry = sync(
            session,
            target,
            adapter,
            tmp_path,
            retry_runtime,
            normalizer=RecordingNormalizer(changed),
        )
        session.expire_all()
        retried_versions = tuple(
            session.scalars(
                select(DocumentVersion).order_by(DocumentVersion.version_number)
            )
        )
        retried_document = session.get(Document, old_document.document_id)
        assert retry.change_cursor == "cursor-2"
        assert len(retried_versions) == 2
        assert retried_versions[1].readiness_status == "READY"
        assert retried_document.active_document_version_id == retried_versions[1].document_version_id
        assert len(retry_runtime.ingest_calls) == 1


def test_removed_change_marks_reconcile_without_deleting_product(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        adapter = FakeDriveAdapter()
        adapter.changes_pages["cursor-1"] = GoogleDriveChangesPage(
            changes=(GoogleDriveChange("file-1", True, None),),
            next_page_token=None,
            new_start_page_token="cursor-2",
        )

        result = sync(session, target, adapter, tmp_path, RecordingRuntimeAdapter())

        item = session.scalar(select(KnowledgeSourceItem))
        document = session.scalar(select(Document))
        state = session.scalar(select(KnowledgeSourceSyncState))
        source = session.get(KnowledgeSource, target["source"].source_id)
        assert result.reconcile_required == 1
        assert item.status == "RECONCILE_REQUIRED"
        assert document.lifecycle_status == "ACTIVE"
        assert document.active_document_version_id is not None
        assert state.status == "DEGRADED"
        assert state.change_cursor == "cursor-2"
        assert source.health_status == "DEGRADED"
        assert source.freshness_status == "STALE"


def test_removed_change_does_not_reopen_already_deleted_source_item(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        item = session.scalar(select(KnowledgeSourceItem))
        document = session.get(Document, item.document_id)
        item.status = "DELETED"
        document.lifecycle_status = "DELETED"
        document.active_document_version_id = None
        for mapping in session.scalars(select(KnowledgeRuntimeMapping)):
            mapping.status = "RETIRED"
        session.commit()

        adapter = FakeDriveAdapter()
        adapter.changes_pages["cursor-1"] = GoogleDriveChangesPage(
            changes=(GoogleDriveChange("file-1", True, None),),
            next_page_token=None,
            new_start_page_token="cursor-2",
        )
        result = sync(session, target, adapter, tmp_path, RecordingRuntimeAdapter())

        session.expire_all()
        item = session.scalar(select(KnowledgeSourceItem))
        state = session.scalar(select(KnowledgeSourceSyncState))
        assert item.status == "DELETED"
        assert result.reconcile_required == 0
        assert state.status == "HEALTHY"


@pytest.mark.parametrize("provider_missing", [False, True])
def test_refresh_normalizes_already_retired_pending_item_without_new_cleanup(
    tmp_path: Path, provider_missing: bool,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        item = session.scalar(select(KnowledgeSourceItem))
        document = session.get(Document, item.document_id)
        item.status = "RECONCILE_REQUIRED"
        document.lifecycle_status = "DELETED"
        document.active_document_version_id = None
        for mapping in session.scalars(select(KnowledgeRuntimeMapping)):
            mapping.status = "RETIRED"
        session.commit()

        adapter = FakeDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(files=(), next_page_token=None)
        if not provider_missing:
            adapter.file_metadata["file-1"] = GoogleDriveFile(
                **{**drive_file(parents=()).__dict__, "trashed": True}
            )
        dispatcher = RecordingCleanupDispatcher()
        result = refresh(
            session, target, adapter, tmp_path, RecordingRuntimeAdapter(),
            cleanup_dispatcher=dispatcher,
        )

        session.expire_all()
        item = session.scalar(select(KnowledgeSourceItem))
        state = session.scalar(select(KnowledgeSourceSyncState))
        assert item.status == "DELETED"
        assert result.reconcile_required == 0
        assert state.status == "HEALTHY"
        assert dispatcher.payloads == []


def test_move_out_marks_reconcile_and_source_stale(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        adapter = FakeDriveAdapter()
        adapter.changes_pages["cursor-1"] = GoogleDriveChangesPage(
            changes=(
                GoogleDriveChange(
                    "file-1",
                    False,
                    drive_file(version="2", parents=("other-folder",)),
                ),
            ),
            next_page_token=None,
            new_start_page_token="cursor-2",
        )

        result = sync(session, target, adapter, tmp_path, RecordingRuntimeAdapter())

        item = session.scalar(select(KnowledgeSourceItem))
        source = session.get(KnowledgeSource, target["source"].source_id)
        assert result.reconcile_required == 1
        assert item.status == "RECONCILE_REQUIRED"
        assert source.health_status == "DEGRADED"
        assert source.freshness_status == "STALE"


def test_complete_initial_retry_reconciles_mapping_missing_from_selected_folder(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        first_attempt = FakeDriveAdapter()
        first_attempt.files_pages[None] = GoogleDriveFilesPage(
            files=(drive_file(),), next_page_token=None
        )
        first_attempt.payloads["file-1"] = PDF
        first_attempt.changes_pages["cursor-0"] = GoogleDriveAdapterError(
            GoogleDriveErrorCode.TEMPORARILY_UNAVAILABLE
        )
        with pytest.raises(GoogleDriveSyncFailed):
            sync(
                session,
                target,
                first_attempt,
                tmp_path,
                RecordingRuntimeAdapter(),
            )
        document = session.scalar(select(Document))
        old_active = document.active_document_version_id

        adapter = FakeDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(files=(), next_page_token=None)
        adapter.changes_pages["cursor-0"] = GoogleDriveChangesPage(
            changes=(), next_page_token=None, new_start_page_token="cursor-2"
        )

        result = sync(session, target, adapter, tmp_path, RecordingRuntimeAdapter())

        session.expire_all()
        item = session.scalar(select(KnowledgeSourceItem))
        source = session.get(KnowledgeSource, target["source"].source_id)
        current_document = session.get(Document, document.document_id)
        assert result.reconcile_required == 1
        assert item.status == "RECONCILE_REQUIRED"
        assert current_document.active_document_version_id == old_active
        assert source.health_status == "DEGRADED"
        assert source.freshness_status == "STALE"


def test_partial_initial_pagination_does_not_infer_missing_items(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        first_attempt = FakeDriveAdapter()
        first_attempt.files_pages[None] = GoogleDriveFilesPage(
            files=(drive_file(),), next_page_token=None
        )
        first_attempt.payloads["file-1"] = PDF
        first_attempt.changes_pages["cursor-0"] = GoogleDriveAdapterError(
            GoogleDriveErrorCode.TEMPORARILY_UNAVAILABLE
        )
        with pytest.raises(GoogleDriveSyncFailed):
            sync(
                session,
                target,
                first_attempt,
                tmp_path,
                RecordingRuntimeAdapter(),
            )

        adapter = FakeDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(
            files=(), next_page_token="page-2"
        )
        adapter.files_pages["page-2"] = GoogleDriveAdapterError(
            GoogleDriveErrorCode.TEMPORARILY_UNAVAILABLE
        )

        with pytest.raises(GoogleDriveSyncFailed) as error:
            sync(session, target, adapter, tmp_path, RecordingRuntimeAdapter())

        item = session.scalar(select(KnowledgeSourceItem))
        assert error.value.code == GoogleDriveSyncErrorCode.PROVIDER_UNAVAILABLE
        assert item.status == "ACTIVE"


def test_return_to_selected_scope_clears_reconcile_and_restores_current(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        removed = FakeDriveAdapter()
        removed.changes_pages["cursor-1"] = GoogleDriveChangesPage(
            changes=(GoogleDriveChange("file-1", True, None),),
            next_page_token=None,
            new_start_page_token="cursor-2",
        )
        sync(session, target, removed, tmp_path, RecordingRuntimeAdapter())

        restored = FakeDriveAdapter()
        restored.payloads["file-1"] = PDF
        restored.changes_pages["cursor-2"] = GoogleDriveChangesPage(
            changes=(GoogleDriveChange("file-1", False, drive_file(version="2")),),
            next_page_token=None,
            new_start_page_token="cursor-3",
        )
        result = sync(session, target, restored, tmp_path, RecordingRuntimeAdapter())

        session.expire_all()
        item = session.scalar(select(KnowledgeSourceItem))
        source = session.get(KnowledgeSource, target["source"].source_id)
        assert result.reconcile_required == 0
        assert item.status == "ACTIVE"
        assert source.health_status == "HEALTHY"
        assert source.freshness_status == "CURRENT"


def test_partial_pagination_failure_keeps_prior_cursor(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        adapter = FakeDriveAdapter()
        adapter.changes_pages["cursor-1"] = GoogleDriveChangesPage(
            changes=(), next_page_token="page-2", new_start_page_token=None
        )
        adapter.changes_pages["page-2"] = GoogleDriveAdapterError(
            GoogleDriveErrorCode.TEMPORARILY_UNAVAILABLE
        )

        with pytest.raises(GoogleDriveSyncFailed) as error:
            sync(session, target, adapter, tmp_path, RecordingRuntimeAdapter())

        state = session.scalar(select(KnowledgeSourceSyncState))
        assert error.value.code == GoogleDriveSyncErrorCode.PROVIDER_UNAVAILABLE
        assert state.change_cursor == "cursor-1"
        assert state.status == "DEGRADED"


def test_verified_oauth_revocation_preserves_last_known_good_and_is_audited(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        document = session.scalar(select(Document))
        prior_version_id = document.active_document_version_id
        revoked = FakeDriveAdapter()
        revoked.changes_pages["cursor-1"] = GoogleDriveAdapterError(
            GoogleDriveErrorCode.OAUTH_REFRESH_REVOKED
        )

        with pytest.raises(GoogleDriveSyncFailed) as error:
            sync(session, target, revoked, tmp_path, RecordingRuntimeAdapter())

        session.expire_all()
        state = session.scalar(select(KnowledgeSourceSyncState))
        source = session.get(KnowledgeSource, target["source"].source_id)
        current_document = session.get(Document, document.document_id)
        failure = session.scalar(
            select(Event)
            .where(Event.event_type == "knowledge_source.sync_failed")
            .order_by(Event.occurred_at.desc())
        )
        assert error.value.code == GoogleDriveSyncErrorCode.OAUTH_REFRESH_REVOKED
        assert state.status == "AUTH_REQUIRED"
        assert state.last_error_code == "GOOGLE_DRIVE:OAUTH_REFRESH_REVOKED"
        assert state.change_cursor == "cursor-1"
        assert state.sync_generation == 1
        assert source.freshness_status == "STALE"
        assert current_document.active_document_version_id == prior_version_id
        assert failure.payload == {
            "failure_code": "GOOGLE_DRIVE:OAUTH_REFRESH_REVOKED",
            "status": "AUTH_REQUIRED",
        }


def test_stale_sync_success_cannot_cross_credential_rebind(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        context, cursor, generation = GoogleDriveSyncService._load_context(
            session,
            tenant_id=target["tenant"].tenant_id,
            source_id=target["source"].source_id,
            selected_folder_id=FOLDER_ID,
            actor_membership_id=target["membership"].membership_id,
        )
        target["source"].credential_ref = str(uuid.uuid4())
        session.commit()

        with pytest.raises(GoogleDriveSyncFailed) as exc_info:
            GoogleDriveSyncService._commit_success(
                session,
                context=context,
                selected_folder_id=FOLDER_ID,
                prior_cursor=cursor,
                prior_generation=generation,
                final_cursor="cursor-stale",
                counters=_Counters(),
            )

        assert exc_info.value.code == GoogleDriveSyncErrorCode.CONCURRENT_SYNC
        state = session.scalar(select(KnowledgeSourceSyncState))
        assert state.change_cursor == cursor
        assert state.sync_generation == generation


def test_stale_sync_failure_cannot_overwrite_reauthorization_state(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        context, cursor, generation = GoogleDriveSyncService._load_context(
            session,
            tenant_id=target["tenant"].tenant_id,
            source_id=target["source"].source_id,
            selected_folder_id=FOLDER_ID,
            actor_membership_id=target["membership"].membership_id,
        )
        target["source"].credential_ref = str(uuid.uuid4())
        target["source"].health_status = "DEGRADED"
        state = session.scalar(select(KnowledgeSourceSyncState))
        state.status = "DEGRADED"
        state.last_error_code = "GOOGLE_DRIVE:REAUTHORIZATION_PENDING_SYNC"
        session.commit()
        failure_count = session.scalar(
            select(func.count())
            .select_from(Event)
            .where(Event.event_type == "knowledge_source.sync_failed")
        )

        GoogleDriveSyncService._commit_failure(
            session,
            context=context,
            code=GoogleDriveSyncErrorCode.OAUTH_REFRESH_REVOKED,
        )

        session.expire_all()
        current = session.scalar(select(KnowledgeSourceSyncState))
        current_failure_count = session.scalar(
            select(func.count())
            .select_from(Event)
            .where(Event.event_type == "knowledge_source.sync_failed")
        )
        assert current.change_cursor == cursor
        assert current.sync_generation == generation
        assert current.status == "DEGRADED"
        assert current.last_error_code == "GOOGLE_DRIVE:REAUTHORIZATION_PENDING_SYNC"
        assert current_failure_count == failure_count


def test_wrong_tenant_source_type_and_registered_scope_fail_before_provider(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        factory_calls = 0

        def factory(*_args: object, **_kwargs: object) -> FakeDriveAdapter:
            nonlocal factory_calls
            factory_calls += 1
            return make_initial_adapter()

        common = {
            "source_id": target["source"].source_id,
            "selected_folder_id": FOLDER_ID,
            "actor_membership_id": target["membership"].membership_id,
            "secret_store": NeverReadSecretStore(),
            "normalizer": RecordingNormalizer(),
            "runtime_adapter": RecordingRuntimeAdapter(),
            "scratch_directory": tmp_path,
            "max_file_bytes": 1024 * 1024,
            "activation_poll_interval_seconds": 0,
            "adapter_factory": factory,
        }
        with pytest.raises(GoogleDriveSyncFailed) as cross_tenant:
            GoogleDriveSyncService.sync_once(
                session,
                tenant_id=target["other_tenant"].tenant_id,
                **common,
            )
        assert cross_tenant.value.code == GoogleDriveSyncErrorCode.TARGET_NOT_FOUND
        assert factory_calls == 0

        target["source"].source_type = "NAS_SMB"
        session.commit()
        with pytest.raises(GoogleDriveSyncFailed) as wrong_type:
            GoogleDriveSyncService.sync_once(
                session,
                tenant_id=target["tenant"].tenant_id,
                **common,
            )
        assert wrong_type.value.code == GoogleDriveSyncErrorCode.TARGET_NOT_FOUND
        assert factory_calls == 0

        target["source"].source_type = "GOOGLE_DRIVE"
        session.commit()
        sync(session, target, make_initial_adapter(), tmp_path, RecordingRuntimeAdapter())
        with pytest.raises(GoogleDriveSyncFailed) as scope_mismatch:
            GoogleDriveSyncService.sync_once(
                session,
                tenant_id=target["tenant"].tenant_id,
                **{**common, "selected_folder_id": "other-folder"},
            )
        assert scope_mismatch.value.code == GoogleDriveSyncErrorCode.SCOPE_MISMATCH
        assert factory_calls == 0


def test_unsupported_mime_is_skipped_without_product_document(tmp_path: Path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        adapter = FakeDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(
            files=(
                GoogleDriveFile(
                    file_id="native-1",
                    name="native",
                    mime_type="application/vnd.google-apps.document",
                    modified_at=None,
                    version=None,
                    parents=(FOLDER_ID,),
                    size_bytes=None,
                    trashed=False,
                ),
            ),
            next_page_token=None,
        )
        adapter.changes_pages["cursor-0"] = GoogleDriveChangesPage(
            changes=(), next_page_token=None, new_start_page_token="cursor-1"
        )

        result = sync(session, target, adapter, tmp_path, RecordingRuntimeAdapter())

        assert result.skipped_files == 1
        assert session.scalar(select(func.count()).select_from(Document)) == 0
        assert not any(call[0] == "download" for call in adapter.calls)


def test_supported_file_missing_ingestion_metadata_fails_before_download(
    tmp_path: Path,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        adapter = FakeDriveAdapter()
        adapter.files_pages[None] = GoogleDriveFilesPage(
            files=(
                GoogleDriveFile(
                    file_id="file-1",
                    name="hero.pdf",
                    mime_type=PDF_MIME,
                    modified_at=None,
                    version=None,
                    parents=(FOLDER_ID,),
                    size_bytes=None,
                    trashed=False,
                ),
            ),
            next_page_token=None,
        )

        with pytest.raises(GoogleDriveSyncFailed) as error:
            sync(session, target, adapter, tmp_path, RecordingRuntimeAdapter())

        assert error.value.code == GoogleDriveSyncErrorCode.PROVIDER_INVALID
        assert not any(call[0] == "download" for call in adapter.calls)
