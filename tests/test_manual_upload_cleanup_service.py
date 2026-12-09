from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from pgqueuer.adapters.persistence.qb import QueryBuilderEnvironment
from pgqueuer.domain.settings import DBSettings, Durability
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.auth import ExternalIdentity
from app.background_jobs import DocumentCleanupJobPayload, RuntimeIngestionJobPayload
from app.context_services import AIBoxIdentityContext
from app.knowledge_permission_scope import KnowledgePermissionScopeService
from app.manual_upload_cleanup_service import (
    DocumentCleanupNotFound,
    DocumentCleanupReauthenticationRequired,
    DocumentCleanupResult,
    DocumentCleanupUnavailable,
    DocumentRetentionActive,
    ManualUploadCleanupService,
)
from app.models import (
    Document,
    DocumentVersion,
    Event,
    KnowledgeAclEntry,
    KnowledgeBase,
    KnowledgeSource,
    Tenant,
    TenantMembership,
    UploadedFile,
    User,
)
from app.pgqueuer_runtime import PgQueuerBackgroundJobDispatcher


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


def identity(subject: str) -> ExternalIdentity:
    return ExternalIdentity(
        provider="KEYCLOAK",
        issuer="https://identity.example.test/realms/aibox",
        subject=subject,
        username=subject,
        email=None,
        assurance="STANDARD",
    )


@dataclass
class RecordingDispatcher:
    cleanup_payloads: list[DocumentCleanupJobPayload] = field(default_factory=list)
    error: Exception | None = None
    enqueue_result: bool = True

    def enqueue_runtime_ingestion(self, payload: RuntimeIngestionJobPayload) -> bool:
        raise AssertionError("cleanup must not enqueue ingestion")

    def enqueue_document_cleanup(self, payload: DocumentCleanupJobPayload) -> bool:
        self.cleanup_payloads.append(payload)
        if self.error is not None:
            raise self.error
        return self.enqueue_result


def seed_cleanup_target(session: Session) -> dict[str, object]:
    tenant = Tenant(name="Tenant A", status="ACTIVE")
    other_tenant = Tenant(name="Tenant B", status="ACTIVE")
    creator_user = User(primary_display_name="Creator", status="ACTIVE")
    other_user = User(primary_display_name="Other", status="ACTIVE")
    outsider_user = User(primary_display_name="Outsider", status="ACTIVE")
    session.add_all([tenant, other_tenant, creator_user, other_user, outsider_user])
    session.flush()

    creator_membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=creator_user.user_id,
        membership_status="ACTIVE",
    )
    other_membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=other_user.user_id,
        membership_status="ACTIVE",
    )
    outsider_membership = TenantMembership(
        tenant_id=other_tenant.tenant_id,
        user_id=outsider_user.user_id,
        membership_status="ACTIVE",
    )
    session.add_all([creator_membership, other_membership, outsider_membership])
    session.flush()

    base = KnowledgeBase(tenant_id=tenant.tenant_id, name="Knowledge", status="ACTIVE")
    other_base = KnowledgeBase(
        tenant_id=other_tenant.tenant_id,
        name="Other Knowledge",
        status="ACTIVE",
    )
    wrong_parent_base = KnowledgeBase(
        tenant_id=tenant.tenant_id,
        name="Wrong Parent",
        status="ACTIVE",
    )
    session.add_all([base, other_base, wrong_parent_base])
    session.flush()

    document = Document(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        title="Creator upload",
        lifecycle_status="ACTIVE",
        created_by_membership_id=creator_membership.membership_id,
    )
    other_document = Document(
        tenant_id=other_tenant.tenant_id,
        knowledge_base_id=other_base.knowledge_base_id,
        title="Other tenant upload",
        lifecycle_status="ACTIVE",
        created_by_membership_id=outsider_membership.membership_id,
    )
    source = KnowledgeSource(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        source_type="GOOGLE_DRIVE",
        source_name="Connector",
    )
    session.add_all([document, other_document, source])
    session.flush()
    connector_document = Document(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        source_id=source.source_id,
        title="Connector document",
        lifecycle_status="ACTIVE",
        created_by_membership_id=creator_membership.membership_id,
    )
    session.add(connector_document)
    session.flush()

    version = DocumentVersion(
        document_id=document.document_id,
        version_number=1,
        readiness_status="READY",
        content_hash="a" * 64,
        active_from=datetime.now(timezone.utc),
    )
    other_version = DocumentVersion(
        document_id=other_document.document_id,
        version_number=1,
        readiness_status="READY",
        content_hash="b" * 64,
    )
    connector_version = DocumentVersion(
        document_id=connector_document.document_id,
        version_number=1,
        readiness_status="READY",
        content_hash="c" * 64,
    )
    session.add_all([version, other_version, connector_version])
    session.flush()
    document.active_document_version_id = version.document_version_id
    other_document.active_document_version_id = other_version.document_version_id
    connector_document.active_document_version_id = connector_version.document_version_id
    session.add(
        KnowledgeAclEntry(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=base.knowledge_base_id,
            document_id=document.document_id,
            subject_type="MEMBERSHIP",
            membership_id=creator_membership.membership_id,
            status="ACTIVE",
            created_by_membership_id=creator_membership.membership_id,
        )
    )

    for target_tenant, target_document, target_version, key in (
        (tenant, document, version, "a"),
        (other_tenant, other_document, other_version, "b"),
        (tenant, connector_document, connector_version, "c"),
    ):
        session.add(
            UploadedFile(
                tenant_id=target_tenant.tenant_id,
                document_id=target_document.document_id,
                document_version_id=target_version.document_version_id,
                storage_key=f"tenants/{target_tenant.tenant_id}/documents/{target_document.document_id}/original",
                original_filename=f"{key}.pdf",
                mime_type="application/pdf",
                size_bytes=1,
                sha256=key * 64,
            )
        )
    session.commit()

    context = AIBoxIdentityContext(
        external_identity=identity("creator"),
        user=creator_user,
        membership=creator_membership,
        tenant=tenant,
        roles=["UNTRUSTED_TENANT_ADMIN"],
    )
    other_context = AIBoxIdentityContext(
        external_identity=identity("other"),
        user=other_user,
        membership=other_membership,
        tenant=tenant,
        roles=["TENANT_ADMIN"],
    )
    outsider_context = AIBoxIdentityContext(
        external_identity=identity("outsider"),
        user=outsider_user,
        membership=outsider_membership,
        tenant=other_tenant,
        roles=[],
    )
    return locals()


def request_cleanup(
    session: Session,
    data: dict[str, object],
    *,
    dispatcher: RecordingDispatcher | None = None,
    context_key: str = "context",
    knowledge_base_id: UUID | None = None,
    document_id: UUID | None = None,
    authorize: bool = False,
) -> DocumentCleanupResult:
    context = data[context_key]
    intent_id = None
    if authorize:
        with pytest.raises(DocumentCleanupReauthenticationRequired) as challenge:
            ManualUploadCleanupService.request(
                session, context=context,
                knowledge_base_id=knowledge_base_id or data["base"].knowledge_base_id,
                document_id=document_id or data["document"].document_id,
                dispatcher=RecordingDispatcher(),
            )
        intent_id = challenge.value.intent_id
        data["reauth_intent_id"] = intent_id
        fresh = int(session.get(Event, intent_id).occurred_at.timestamp()) + 1
        context = replace(context, external_identity=replace(
            context.external_identity, auth_time=fresh, issued_at=fresh,
        ))
    return ManualUploadCleanupService.request(
        session,
        context=context,
        knowledge_base_id=knowledge_base_id or data["base"].knowledge_base_id,
        document_id=document_id or data["document"].document_id,
        dispatcher=dispatcher or RecordingDispatcher(),
        reauth_intent_id=str(intent_id) if intent_id else None,
    )


def test_creator_request_atomically_blocks_retrieval_enqueues_and_audits() -> None:
    dispatcher = RecordingDispatcher()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_cleanup_target(session)
        assert KnowledgePermissionScopeService.can_read_document(
            session,
            context=data["context"],
            knowledge_base_id=data["base"].knowledge_base_id,
            document_id=data["document"].document_id,
        ) is True
        result = request_cleanup(session, data, dispatcher=dispatcher, authorize=True)
        session.expire_all()

        document = session.get(Document, data["document"].document_id)
        event = session.scalar(select(Event).where(Event.event_type == "document.cleanup_requested"))
        assert result == DocumentCleanupResult(
            document_id=data["document"].document_id,
            status="DELETING",
        )
        assert document.lifecycle_status == "DELETING"
        assert document.active_document_version_id is None
        assert KnowledgePermissionScopeService.can_read_document(
            session,
            context=data["context"],
            knowledge_base_id=data["base"].knowledge_base_id,
            document_id=data["document"].document_id,
        ) is False
        assert dispatcher.cleanup_payloads == [
            DocumentCleanupJobPayload(
                tenant_id=data["tenant"].tenant_id,
                document_id=data["document"].document_id,
            )
        ]
        assert event.actor_id == data["creator_user"].user_id
        assert event.source == "gateway.manual_upload_cleanup"
        assert event.trace_id == str(data["reauth_intent_id"])
        assert event.payload == {
            "knowledge_base_id": str(data["base"].knowledge_base_id),
            "requested_by_membership_id": str(data["creator_membership"].membership_id),
            "status": "DELETING",
            "reauth_intent_id": str(data["reauth_intent_id"]),
        }
        serialized = str(event.payload) + dispatcher.cleanup_payloads[0].to_bytes().decode()
        for forbidden in ("filename", "storage", "runtime", "credential", "token", "title"):
            assert forbidden not in serialized.lower()


@pytest.mark.parametrize("state", ["DELETING", "DELETED"])
def test_repeat_reads_only_matching_actor_resource_request_trace(state) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_cleanup_target(session)
        initial = request_cleanup(session, data, authorize=True)
        expected = str(data["reauth_intent_id"])
        assert initial.trace_id == expected
        data["document"].lifecycle_status = state
        for tenant_id, actor_id, document_id in [
            (data["other_tenant"].tenant_id, data["creator_user"].user_id, data["document"].document_id),
            (data["tenant"].tenant_id, data["other_user"].user_id, data["document"].document_id),
            (data["tenant"].tenant_id, data["creator_user"].user_id, uuid4()),
        ]:
            session.add(Event(tenant_id=tenant_id, actor_type="USER", actor_id=actor_id,
                event_type="document.cleanup_requested", source="gateway.manual_upload_cleanup",
                resource_type="document", resource_id=str(document_id), trace_id=str(uuid4()), payload={}))
        session.commit()
        count_before = session.scalar(select(func.count()).select_from(Event))
        result = request_cleanup(session, data)
        assert result.status == state
        assert result.trace_id == expected
        assert session.scalar(select(func.count()).select_from(Event)) == count_before


def test_repeated_deleting_reensures_job_without_duplicate_requested_event() -> None:
    dispatcher = RecordingDispatcher(enqueue_result=False)
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_cleanup_target(session)
        data["document"].lifecycle_status = "DELETING"
        session.commit()

        result = request_cleanup(session, data, dispatcher=dispatcher)

        assert result.status == "DELETING"
        session.refresh(data["document"])
        assert data["document"].active_document_version_id is None
        assert len(dispatcher.cleanup_payloads) == 1
        assert session.scalar(
            select(func.count()).select_from(Event).where(
                Event.event_type == "document.cleanup_requested"
            )
        ) == 0


def test_repeated_deleted_returns_terminal_status_without_enqueue() -> None:
    dispatcher = RecordingDispatcher()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_cleanup_target(session)
        data["document"].lifecycle_status = "DELETED"
        data["document"].active_document_version_id = None
        session.commit()

        result = request_cleanup(session, data, dispatcher=dispatcher)

        assert result.status == "DELETED"
        assert dispatcher.cleanup_payloads == []


def test_active_retention_fails_before_lifecycle_event_or_enqueue() -> None:
    dispatcher = RecordingDispatcher()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_cleanup_target(session)
        uploaded = session.scalar(
            select(UploadedFile).where(
                UploadedFile.document_id == data["document"].document_id
            )
        )
        uploaded.retention_until = datetime.now(timezone.utc) + timedelta(days=1)
        session.commit()

        with pytest.raises(DocumentRetentionActive):
            request_cleanup(session, data, dispatcher=dispatcher)

        session.expire_all()
        assert session.get(Document, data["document"].document_id).lifecycle_status == "ACTIVE"
        assert dispatcher.cleanup_payloads == []
        assert session.scalar(select(func.count()).select_from(Event)) == 0


def test_noncreator_is_uniform_not_found_but_records_bounded_permission_denied() -> None:
    dispatcher = RecordingDispatcher()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_cleanup_target(session)

        with pytest.raises(DocumentCleanupNotFound):
            request_cleanup(
                session,
                data,
                context_key="other_context",
                dispatcher=dispatcher,
            )

        event = session.scalar(select(Event).where(Event.event_type == "permission.denied"))
        assert event.actor_id == data["other_user"].user_id
        assert event.resource_id == str(data["document"].document_id)
        assert event.payload == {
            "knowledge_base_id": str(data["base"].knowledge_base_id),
            "requested_scope": "KNOWLEDGE_DELETE_OWN",
            "policy": "DOCUMENT_CREATOR",
            "channel": "WEB_API",
            "result": "DENIED",
        }
        assert dispatcher.cleanup_payloads == []


@pytest.mark.parametrize("target_case", ["missing", "cross_tenant", "wrong_parent", "connector"])
def test_non_targets_are_indistinguishable_without_permission_event(target_case: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_cleanup_target(session)
        knowledge_base_id, document_id = {
            "missing": (data["base"].knowledge_base_id, uuid4()),
            "cross_tenant": (
                data["base"].knowledge_base_id,
                data["other_document"].document_id,
            ),
            "wrong_parent": (
                data["wrong_parent_base"].knowledge_base_id,
                data["document"].document_id,
            ),
            "connector": (
                data["base"].knowledge_base_id,
                data["connector_document"].document_id,
            ),
        }[target_case]

        with pytest.raises(DocumentCleanupNotFound):
            request_cleanup(
                session,
                data,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
            )

        assert session.scalar(select(func.count()).select_from(Event)) == 0


@pytest.mark.parametrize("inactive", ["tenant", "user", "membership"])
def test_service_rereads_active_identity_state(inactive: str) -> None:
    dispatcher = RecordingDispatcher()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_cleanup_target(session)
        if inactive == "tenant":
            data["tenant"].status = "SUSPENDED"
        elif inactive == "user":
            data["creator_user"].status = "DISABLED"
        else:
            data["creator_membership"].membership_status = "INACTIVE"
        session.commit()

        with pytest.raises(DocumentCleanupNotFound):
            request_cleanup(session, data, dispatcher=dispatcher)

        assert dispatcher.cleanup_payloads == []
        assert session.scalar(select(func.count()).select_from(Event)) == 0


def test_enqueue_or_commit_failure_rolls_back_product_state() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_cleanup_target(session)
        document_id = data["document"].document_id
        version_id = data["version"].document_version_id
        with pytest.raises(DocumentCleanupUnavailable):
            request_cleanup(
                session,
                data,
                dispatcher=RecordingDispatcher(error=RuntimeError("token=secret")),
                authorize=True,
            )

    with Session(ENGINE) as verification:
        document = verification.get(Document, document_id)
        assert document.lifecycle_status == "ACTIVE"
        assert document.active_document_version_id == version_id
        assert verification.scalar(select(func.count()).select_from(Event).where(
            Event.event_type == "document.cleanup_requested"
        )) == 0


def test_real_queue_and_product_lifecycle_commit_in_one_transaction() -> None:
    queue_settings = DBSettings(db_schema="aibox_queue", durability=Durability.durable)
    with ENGINE.begin() as connection:
        connection.execute(text("DROP SCHEMA IF EXISTS aibox_queue CASCADE"))
        connection.exec_driver_sql(
            QueryBuilderEnvironment(settings=queue_settings).build_install_query()
        )
    try:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
            data = seed_cleanup_target(session)
            document_id = data["document"].document_id
            tenant_id = data["tenant"].tenant_id
            request_cleanup(
                session,
                data,
                dispatcher=PgQueuerBackgroundJobDispatcher(session),
                authorize=True,
            )

        with Session(ENGINE) as verification:
            document = verification.get(Document, document_id)
            row = verification.execute(
                text(
                    "SELECT entrypoint, payload, status "
                    "FROM aibox_queue.pgqueuer"
                )
            ).one()
            assert document.lifecycle_status == "DELETING"
            assert document.active_document_version_id is None
            assert row[0] == "aibox.document_cleanup.v1"
            assert DocumentCleanupJobPayload.from_bytes(bytes(row[1])) == (
                DocumentCleanupJobPayload(
                    tenant_id=tenant_id,
                    document_id=document_id,
                )
            )
            assert row[2] == "queued"
    finally:
        with ENGINE.begin() as connection:
            connection.execute(text("DROP SCHEMA IF EXISTS aibox_queue CASCADE"))
