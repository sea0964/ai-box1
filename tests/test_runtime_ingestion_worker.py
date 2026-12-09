from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.background_jobs import RuntimeIngestionJobPayload
from app.config import RuntimeIngestionWorkerSettings
from app.runtime_binding import RuntimeBindingAdapterFactory, RuntimeBindingDescriptor
from app.runtime_ingestion_service import RuntimeIngestionRequest
from app.runtime_ingestion_worker import (
    BoundRuntimeIngestionJobProcessor,
    RuntimeIngestionPreparationFailed,
    build_runtime_ingestion_processor,
)


TENANT_ID = UUID("11111111-1111-4111-8111-111111111111")
OTHER_TENANT_ID = UUID("99999999-9999-4999-8999-999999999999")
VERSION_ID = UUID("22222222-2222-4222-8222-222222222222")
BASE_ID = UUID("33333333-3333-4333-8333-333333333333")
CREDENTIAL_ID = UUID("44444444-4444-4444-8444-444444444444")
BINDING_ID = UUID("55555555-5555-4555-8555-555555555555")


def make_payload() -> RuntimeIngestionJobPayload:
    return RuntimeIngestionJobPayload(
        tenant_id=TENANT_ID,
        document_version_id=VERSION_ID,
        runtime_type="DIFY",
        runtime_generation_id="generation-1",
        runtime_dataset_id="dataset-1",
    )


def make_binding(**overrides: object) -> RuntimeBindingDescriptor:
    values = {
        "binding_id": BINDING_ID,
        "tenant_id": TENANT_ID,
        "knowledge_base_id": BASE_ID,
        "runtime_type": "DIFY",
        "runtime_generation_id": "generation-1",
        "runtime_dataset_id": "dataset-1",
        "credential_ref": CREDENTIAL_ID,
        "last_validated_at": datetime.now(timezone.utc),
    }
    values.update(overrides)
    return RuntimeBindingDescriptor(**values)


class SessionContext:
    def __init__(self) -> None:
        self.session = SimpleNamespace(name="product session")
        self.closed = False

    def __enter__(self) -> object:
        return self.session

    def __exit__(self, *args: object) -> None:
        self.closed = True


class RecordingSecretStore:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.read_calls: list[tuple[object, UUID, UUID]] = []

    def read(self, session: object, tenant_id: UUID, secret_id: UUID) -> str:
        self.read_calls.append((session, tenant_id, secret_id))
        if self.error is not None:
            raise self.error
        return "dataset-service-token"


@pytest.mark.parametrize("technique", ["economy", "high_quality"])
def test_default_worker_adapter_discovers_profile_before_ingest(tmp_path, technique):
    from app.runtime_adapter import RuntimeIngestRequest
    from app.evidence_normalizer import PptxLocator, make_evidence_chunk

    dataset_id = str(BASE_ID)
    calls = []

    class CapturedCreate(Exception):
        pass

    class Transport:
        def request(self, method, path, json_body=None, query=None):
            calls.append((method, path, json_body))
            if path.endswith("/metadata"):
                return {"doc_metadata": [{"id": str(BINDING_ID), "name": "aibox_runtime_mapping_id"}]}
            if method == "GET":
                return {
                    "id": dataset_id, "provider": "vendor", "permission": "only_me",
                    "indexing_technique": technique, "embedding_model": "bge-m3",
                    "embedding_model_provider": "langgenius/ollama/ollama",
                    "retrieval_model_dict": {"search_method": "semantic_search",
                        "reranking_enable": False, "score_threshold_enabled": False},
                }
            assert path.endswith("/document/create-by-text")
            raise CapturedCreate

    def ingestion_process(db, **kwargs):
        assert calls == []
        with pytest.raises(CapturedCreate):
            kwargs["runtime_adapter"].ingest(RuntimeIngestRequest(
                runtime_dataset_id=dataset_id, runtime_mapping_id=BINDING_ID,
                document_version_id=VERSION_ID,
                chunks=(make_evidence_chunk("測試內容", PptxLocator(slide=1)),),
            ))

    payload = RuntimeIngestionJobPayload(
        tenant_id=TENANT_ID, document_version_id=VERSION_ID, runtime_type="DIFY",
        runtime_generation_id="generation-1", runtime_dataset_id=dataset_id,
    )
    processor = BoundRuntimeIngestionJobProcessor(
        session_factory=SessionContext, file_store=object(), normalizer=object(),
        secret_store=RecordingSecretStore(), dify_base_url="http://api:5001",
        scratch_directory=tmp_path,
        binding_lookup=lambda *_: make_binding(runtime_dataset_id=dataset_id),
        transport_factory=lambda *a, **kw: Transport(), ingestion_process=ingestion_process,
    )
    processor.process(payload, recover_stalled_attempt=False)
    assert calls[0][:2] == ("GET", f"/v1/datasets/{dataset_id}")
    assert calls[-1][2]["indexing_technique"] == technique


@pytest.mark.parametrize("replay_active_ready", [False, True])
def test_processor_composes_matching_binding_credential_and_ingestion_request(
    tmp_path: Path,
    replay_active_ready: bool,
) -> None:
    context = SessionContext()
    secret_store = RecordingSecretStore()
    file_store = SimpleNamespace(name="original store")
    normalizer = SimpleNamespace(name="fixed normalizer")
    adapter = SimpleNamespace(name="Dify adapter")
    lookup_calls: list[tuple[object, RuntimeIngestionJobPayload]] = []
    adapter_transports: list[object] = []
    process_calls: list[tuple[object, dict[str, object]]] = []

    def binding_lookup(db: object, payload: RuntimeIngestionJobPayload):
        lookup_calls.append((db, payload))
        return make_binding()

    def runtime_adapter_factory(transport: object) -> object:
        adapter_transports.append(transport)
        return adapter

    def ingestion_process(db: object, **kwargs: object) -> None:
        process_calls.append((db, kwargs))

    processor = BoundRuntimeIngestionJobProcessor(
        session_factory=lambda: context,
        file_store=file_store,
        normalizer=normalizer,
        secret_store=secret_store,
        dify_base_url="http://api:5001",
        scratch_directory=tmp_path,
        configured_deployment_mode="ON_SITE",
        app_version="1.2.3",
        source_commit_sha="a" * 40,
        binding_lookup=binding_lookup,
        transport_factory=RuntimeBindingAdapterFactory.dify_transport,
        runtime_adapter_factory=runtime_adapter_factory,
        ingestion_process=ingestion_process,
    )

    processor.process(
        make_payload(),
        recover_stalled_attempt=True,
        replay_active_ready=replay_active_ready,
    )

    assert context.closed is True
    assert lookup_calls == [(context.session, make_payload())]
    assert secret_store.read_calls == [(context.session, TENANT_ID, CREDENTIAL_ID)]
    assert len(adapter_transports) == 1
    assert process_calls == [
        (
            context.session,
            {
                "request": RuntimeIngestionRequest(
                    tenant_id=TENANT_ID,
                    document_version_id=VERSION_ID,
                    runtime_type="DIFY",
                    runtime_generation_id="generation-1",
                    runtime_dataset_id="dataset-1",
                ),
                "file_store": file_store,
                "normalizer": normalizer,
                "runtime_adapter": adapter,
                "scratch_directory": tmp_path,
                "recover_stalled_attempt": True,
                "replay_active_ready": replay_active_ready,
                "configured_deployment_mode": "ON_SITE",
                "app_version": "1.2.3",
                "source_commit_sha": "a" * 40,
            },
        )
    ]


@pytest.mark.parametrize(
    "binding",
    [
        make_binding(tenant_id=OTHER_TENANT_ID),
        make_binding(runtime_type="OTHER"),
        make_binding(runtime_generation_id="generation-2"),
        make_binding(runtime_dataset_id="dataset-2"),
    ],
)
def test_processor_rejects_stale_or_cross_tenant_binding_before_secret_or_ingest(
    tmp_path: Path,
    binding: RuntimeBindingDescriptor,
) -> None:
    context = SessionContext()
    secret_store = RecordingSecretStore()
    ingestion_calls: list[object] = []
    processor = BoundRuntimeIngestionJobProcessor(
        session_factory=lambda: context,
        file_store=SimpleNamespace(),
        normalizer=SimpleNamespace(),
        secret_store=secret_store,
        dify_base_url="http://api:5001",
        scratch_directory=tmp_path,
        binding_lookup=lambda db, payload: binding,
        ingestion_process=lambda *args, **kwargs: ingestion_calls.append((args, kwargs)),
    )

    with pytest.raises(RuntimeIngestionPreparationFailed) as exc_info:
        processor.process(make_payload(), recover_stalled_attempt=True)

    assert exc_info.value.code == "RUNTIME_BINDING:STALE"
    assert str(exc_info.value) == "Runtime ingestion preparation failed."
    assert secret_store.read_calls == []
    assert ingestion_calls == []
    assert context.closed is True


def test_processor_replaces_secretstore_failure_with_bounded_code(tmp_path: Path) -> None:
    context = SessionContext()
    secret_store = RecordingSecretStore(error=RuntimeError("token=provider-secret"))
    processor = BoundRuntimeIngestionJobProcessor(
        session_factory=lambda: context,
        file_store=SimpleNamespace(),
        normalizer=SimpleNamespace(),
        secret_store=secret_store,
        dify_base_url="http://api:5001",
        scratch_directory=tmp_path,
        binding_lookup=lambda db, payload: make_binding(),
    )

    with pytest.raises(RuntimeIngestionPreparationFailed) as exc_info:
        processor.process(make_payload(), recover_stalled_attempt=True)

    assert exc_info.value.code == "RUNTIME_BINDING:CREDENTIAL_UNAVAILABLE"
    assert "provider-secret" not in str(exc_info.value)
    assert context.closed is True


def test_production_processor_builds_without_api_bootstrap_secret(tmp_path: Path) -> None:
    settings = RuntimeIngestionWorkerSettings(
        _env_file=None,
        postgres_host="127.0.0.1",
        postgres_port=55432,
        postgres_db="aibox",
        postgres_user="aibox",
        postgres_password="test-only",
        deployment_mode="ON_SITE",
        app_version="1.2.3",
        source_commit_sha="a" * 40,
        original_filestore_root=tmp_path / "originals",
        runtime_ingestion_scratch_root=tmp_path / "scratch",
        normalizer_artifact_manifest=tmp_path / "normalizer-artifacts.json",
        normalizer_tokenizer_root=tmp_path / "tokenizer",
        docling_artifacts_root=tmp_path / "docling",
    )

    processor = build_runtime_ingestion_processor(settings)

    assert isinstance(processor, BoundRuntimeIngestionJobProcessor)
    assert not hasattr(settings, "bootstrap_token")


def test_reminder_delivery_builder_separates_credential_session_and_uses_positive_lease():
    from app.runtime_ingestion_worker import build_reminder_delivery_processor
    from app.reminder_service import ReminderDeliveryProcessor

    session_factory = object()
    secret_store = object()
    processor = build_reminder_delivery_processor(session_factory,
        secret_store=secret_store)
    assert isinstance(processor, ReminderDeliveryProcessor)
    assert processor.action.session_factory is session_factory
    assert processor.action.sender._credential_session_factory is session_factory
    assert processor.action.sender._secret_store is secret_store
    assert processor.action.claim_lease.total_seconds() == 30


@pytest.mark.parametrize("failure", [None, "recover", "register", "close"])
def test_worker_factory_registers_one_reminder_delivery_entrypoint_and_cleans_up(
        monkeypatch, failure):
    import asyncio
    from unittest.mock import AsyncMock
    from app import runtime_ingestion_worker as worker

    settings = SimpleNamespace(database_url=SimpleNamespace(
        render_as_string=lambda **kw: "postgresql+psycopg://test"))
    monkeypatch.setattr(worker, "get_runtime_ingestion_worker_settings", lambda: settings)
    monkeypatch.setattr(worker, "build_runtime_ingestion_processor", lambda _: object())
    monkeypatch.setattr(worker, "build_google_drive_sync_processor", lambda _: object())
    connection = SimpleNamespace(close=AsyncMock(
        side_effect=RuntimeError("close") if failure == "close" else None))
    monkeypatch.setattr(worker.psycopg.AsyncConnection, "connect",
        AsyncMock(return_value=connection))

    class Driver:
        def __init__(self, connection):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr(worker, "PsycopgDriver", Driver)
    monkeypatch.setattr(worker, "Queries", lambda **kw: object())
    queue = object()
    monkeypatch.setattr(worker, "PgQueuer", lambda *args, **kwargs: queue)
    monkeypatch.setattr(worker, "register_runtime_ingestion_entrypoint", lambda *args: None)
    monkeypatch.setattr(worker, "register_google_drive_sync_entrypoint", lambda *args: None)
    disposed = []
    monkeypatch.setattr(worker, "create_engine", lambda *args, **kw:
        SimpleNamespace(dispose=lambda: disposed.append(True)))
    sessions = object()
    monkeypatch.setattr(worker, "sessionmaker", lambda **kw: sessions)
    calls = []
    def recover(*args, **kwargs):
        calls.append(("recover", args, kwargs))
        if failure == "recover":
            raise RuntimeError("recover")

    monkeypatch.setattr(worker, "recover_pending_reminder_deliveries", recover)
    delivery = object()
    monkeypatch.setattr(worker, "build_reminder_delivery_processor",
        lambda factory: delivery)
    def register(target, processor):
        calls.append(("register", target, processor))
        if failure == "register":
            raise RuntimeError("register")

    monkeypatch.setattr(worker, "register_reminder_push_entrypoint", register)

    async def invoke():
        if failure is None:
            async with worker.worker_factory() as actual:
                assert actual is queue
        else:
            with pytest.raises(RuntimeError, match=failure):
                async with worker.worker_factory():
                    pass

    asyncio.run(invoke())
    assert [item[0] for item in calls] == (
        ["recover"] if failure == "recover" else ["recover", "register"])
    assert calls[0][1][0] is sessions
    if failure != "recover":
        assert calls[1][1:] == (queue, delivery)
    assert connection.close.await_count == 1
    assert disposed == [True]
