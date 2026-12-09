from __future__ import annotations

import os
from datetime import timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.auth import ExternalIdentity
from app.context_services import AIBoxIdentityContext
from app.conversation_query_service import (
    ConversationQueryRequest,
    ConversationQueryService,
)
from app.google_drive_adapter import GoogleDriveChange, GoogleDriveChangesPage
from app.google_drive_sync_service import GoogleDriveSyncFailed
from app.models import (
    Document,
    Event,
    KnowledgeSource,
    KnowledgeSourceItem,
    KnowledgeSourceSyncState,
    MessageCitation,
    TenantMembership,
    User,
)
from test_google_drive_sync_service import (
    ENGINE,
    PDF,
    FakeDriveAdapter,
    RecordingNormalizer,
    RecordingRuntimeAdapter,
    drive_file,
    make_initial_adapter,
    seed,
    sync,
)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


def identity_context(
    *,
    tenant: object,
    user: User,
    membership: TenantMembership,
    subject: str,
) -> AIBoxIdentityContext:
    return AIBoxIdentityContext(
        external_identity=ExternalIdentity(
            provider="KEYCLOAK",
            issuer="https://identity.example.test/realms/aibox",
            subject=subject,
            username=subject,
            email=None,
            assurance="STANDARD",
        ),
        user=user,
        membership=membership,
        tenant=tenant,
        roles=[],
    )


class RetrievalProvider:
    def __init__(self, runtime: RecordingRuntimeAdapter) -> None:
        self.runtime = runtime
        self.calls = 0

    def resolve(self, *_args: object, **_kwargs: object) -> RecordingRuntimeAdapter:
        self.calls += 1
        return self.runtime


class Workflow:
    def run(self, request: object) -> dict[str, object]:
        assert "Drive evidence" in request.evidence_context
        return {
            "answer_text": "Hero 文件中的答案。",
            "used_evidence_ids": ["E1"],
            "insufficient_evidence": False,
            # V2 answer contract (0547f0c): the workflow must declare the evidence it reviewed.
            "reviewed_evidence_ids": ["E1"],
            "conflicting_evidence_ids": [],
            "limited_evidence_ids": [],
        }


class WorkflowProvider:
    def __init__(self) -> None:
        self.calls = 0

    def resolve(self, *_args: object, **_kwargs: object) -> Workflow:
        self.calls += 1
        return Workflow()


def test_google_drive_data_to_answer_citation_denial_and_audit(tmp_path) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        target = seed(session)
        runtime = RecordingRuntimeAdapter()
        sync_result = sync(
            session,
            target,
            make_initial_adapter(),
            tmp_path,
            runtime,
        )
        denied_user = User(primary_display_name="Denied User", status="ACTIVE")
        session.add(denied_user)
        session.flush()
        denied_membership = TenantMembership(
            tenant_id=target["tenant"].tenant_id,
            user_id=denied_user.user_id,
            membership_status="ACTIVE",
        )
        session.add(denied_membership)
        session.commit()

        owner_context = identity_context(
            tenant=target["tenant"],
            user=target["user"],
            membership=target["membership"],
            subject="drive-owner",
        )
        denied_context = identity_context(
            tenant=target["tenant"],
            user=denied_user,
            membership=denied_membership,
            subject="denied-user",
        )
        retrieval_provider = RetrievalProvider(runtime)
        workflow_provider = WorkflowProvider()

        answered = ConversationQueryService.execute(
            session,
            context=owner_context,
            request=ConversationQueryRequest(
                knowledge_base_id=target["knowledge_base"].knowledge_base_id,
                question="Hero 文件寫了什麼？",
            ),
            retrieval_provider=retrieval_provider,
            workflow_provider=workflow_provider,
        )
        denied = ConversationQueryService.execute(
            session,
            context=denied_context,
            request=ConversationQueryRequest(
                knowledge_base_id=target["knowledge_base"].knowledge_base_id,
                question="Hero 文件寫了什麼？",
            ),
            retrieval_provider=retrieval_provider,
            workflow_provider=workflow_provider,
        )

        citations = tuple(
            session.scalars(
                select(MessageCitation).where(
                    MessageCitation.message_id == answered.message.message_id
                )
            )
        )
        denied_events = tuple(
            session.scalars(
                select(Event).where(
                    Event.tenant_id == target["tenant"].tenant_id,
                    Event.event_type == "permission.denied",
                )
            )
        )
        sync_events = tuple(
            session.scalars(
                select(Event).where(
                    Event.tenant_id == target["tenant"].tenant_id,
                    Event.event_type == "knowledge_source.sync_completed",
                )
            )
        )

        assert sync_result.ready_files == 1
        assert answered.message.answer_status.value == "ANSWERED"
        assert answered.message.content == "Hero 文件中的答案。"
        assert len(citations) == 1
        assert citations[0].locator_json == {"kind": "pdf", "page": 1}
        assert citations[0].source_id == target["source"].source_id
        assert denied.message.answer_status.value == "DENIED"
        assert retrieval_provider.calls == 1
        assert workflow_provider.calls == 1
        assert len(denied_events) == 1
        assert len(sync_events) == 1

        first_cited_version = citations[0].document_version_id
        first_citation_snapshot = dict(citations[0].source_snapshot_json)
        document = session.scalar(select(Document))
        first_active_version = document.active_document_version_id
        removed = FakeDriveAdapter()
        removed.changes_pages["cursor-1"] = GoogleDriveChangesPage(
            changes=(GoogleDriveChange("file-1", True, None),),
            next_page_token=None,
            new_start_page_token="cursor-2",
        )
        removed_result = sync(
            session,
            target,
            removed,
            tmp_path,
            runtime,
        )
        session.expire_all()
        source = session.get(KnowledgeSource, target["source"].source_id)
        source_item = session.scalar(select(KnowledgeSourceItem))
        sync_state = session.scalar(select(KnowledgeSourceSyncState))
        assert removed_result.reconcile_required == 1
        assert source_item.status == "RECONCILE_REQUIRED"
        assert source.health_status == "DEGRADED"
        assert source.freshness_status == "STALE"
        assert sync_state.last_successful_sync_at is not None
        stale_sync_timestamp = sync_state.last_successful_sync_at

        stale_answer = ConversationQueryService.execute(
            session,
            context=owner_context,
            request=ConversationQueryRequest(
                knowledge_base_id=target["knowledge_base"].knowledge_base_id,
                question="已移出範圍的 Hero 文件還能依 LKG 回答嗎？",
            ),
            retrieval_provider=retrieval_provider,
            workflow_provider=workflow_provider,
        )
        stale_citation = session.scalar(
            select(MessageCitation).where(
                MessageCitation.message_id == stale_answer.message.message_id
            )
        )
        stale_denied = ConversationQueryService.execute(
            session,
            context=denied_context,
            request=ConversationQueryRequest(
                knowledge_base_id=target["knowledge_base"].knowledge_base_id,
                question="不可越權讀取 LKG。",
            ),
            retrieval_provider=retrieval_provider,
            workflow_provider=workflow_provider,
        )
        session.refresh(citations[0])

        assert stale_answer.message.answer_status.value == "ANSWERED"
        assert stale_citation.source_snapshot_json == {
            "source_version": "1",
            "freshness_status": "STALE",
            "last_successful_sync_at": stale_sync_timestamp.astimezone(
                timezone.utc
            ).isoformat().replace("+00:00", "Z"),
        }
        assert stale_denied.message.answer_status.value == "DENIED"
        assert retrieval_provider.calls == 2
        assert workflow_provider.calls == 2
        assert citations[0].source_snapshot_json == first_citation_snapshot
        assert (
            session.get(Document, document.document_id).active_document_version_id
            == first_active_version
        )

        changed = PDF + b" increment"
        change_adapter = FakeDriveAdapter()
        change_adapter.payloads["file-1"] = changed
        change_adapter.changes_pages["cursor-2"] = GoogleDriveChangesPage(
            changes=(
                GoogleDriveChange(
                    "file-1",
                    False,
                    drive_file(version="2", payload=changed),
                ),
            ),
            next_page_token=None,
            new_start_page_token="cursor-3",
        )
        with pytest.raises(GoogleDriveSyncFailed):
            sync(
                session,
                target,
                change_adapter,
                tmp_path,
                RecordingRuntimeAdapter(fail_ingest=True),
                normalizer=RecordingNormalizer(changed),
            )
        session.expire_all()
        assert session.get(Document, document.document_id).active_document_version_id == first_active_version

        replacement_runtime = RecordingRuntimeAdapter()
        retry_result = sync(
            session,
            target,
            change_adapter,
            tmp_path,
            replacement_runtime,
            normalizer=RecordingNormalizer(changed),
        )
        replacement_provider = RetrievalProvider(replacement_runtime)
        replacement_answer = ConversationQueryService.execute(
            session,
            context=owner_context,
            request=ConversationQueryRequest(
                knowledge_base_id=target["knowledge_base"].knowledge_base_id,
                question="更新後的 Hero 文件寫了什麼？",
            ),
            retrieval_provider=replacement_provider,
            workflow_provider=WorkflowProvider(),
        )
        replacement_citation = session.scalar(
            select(MessageCitation).where(
                MessageCitation.message_id == replacement_answer.message.message_id
            )
        )
        session.expire_all()
        updated_document = session.get(Document, document.document_id)
        assert retry_result.change_cursor == "cursor-3"
        assert replacement_answer.message.answer_status.value == "ANSWERED"
        assert replacement_citation.document_version_id != first_cited_version
        assert updated_document.active_document_version_id == replacement_citation.document_version_id
