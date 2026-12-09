from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session
from starlette.requests import Request

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")

from app import line_messaging_adapter as messaging_module
from app import main as main_module
from app.answer_contract import AnswerStatus
from app.line_account_link_service import canonical_line_issuer
from app.line_message_service import LineMessageService
from app.line_messaging_adapter import LineMessagingAdapter
from app.line_webhook_adapter import LineWebhookAdapter
from app.models import (
    CitationEvidenceMapping,
    Conversation,
    Deployment,
    Document,
    DocumentVersion,
    Event,
    IdentityLink,
    KnowledgeAclEntry,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    LineChannelBinding,
    Message,
    MessageCitation,
    Tenant,
    TenantMembership,
    User,
    secret_records,
)
from app.runtime_adapter import RuntimeRetrievalCandidate, RuntimeRetrievalRequest


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)
CHANNEL_SECRET = "hero-demo-channel-secret"
ACCESS_TOKEN = "hero-demo-access-token"
LINE_USER_ID = f"U{7:032x}"
LINE_DESTINATION = f"U{8:032x}"


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))


class FixtureSecretStore:
    def __init__(self, values: dict[tuple[UUID, UUID], str]) -> None:
        self.values = values
        self.calls: list[tuple[UUID, UUID]] = []

    def read(self, db: Session, tenant_id: UUID, secret_ref: UUID) -> str:
        assert db.in_transaction() is True
        self.calls.append((tenant_id, secret_ref))
        return self.values[(tenant_id, secret_ref)]


class FakeRuntimeAdapter:
    def __init__(self, provider: RuntimeProvider) -> None:
        self.provider = provider

    def retrieve(
        self,
        request: RuntimeRetrievalRequest,
    ) -> tuple[RuntimeRetrievalCandidate, ...]:
        self.provider.requests.append(request)
        candidates = [
            self.provider.candidates[mapping_id]
            for mapping_id in request.allowed_runtime_mapping_ids
            if mapping_id in self.provider.candidates
        ]
        return tuple(candidates[: request.top_k])


class RuntimeProvider:
    def __init__(self) -> None:
        self.candidates: dict[UUID, RuntimeRetrievalCandidate] = {}
        self.requests: list[RuntimeRetrievalRequest] = []
        self.resolve_calls = 0

    def add(
        self,
        *,
        mapping_id: UUID,
        runtime_document_id: str,
        segment_id: str,
        evidence_text: str,
    ) -> None:
        self.candidates[mapping_id] = RuntimeRetrievalCandidate(
            runtime_mapping_id=mapping_id,
            runtime_document_id=runtime_document_id,
            runtime_segment_id=segment_id,
            text=evidence_text,
            score=0.99,
        )

    def resolve(self, db: Session, **kwargs: object) -> FakeRuntimeAdapter:
        assert db.in_transaction() is False
        self.resolve_calls += 1
        return FakeRuntimeAdapter(self)


class RecordingWorkflow:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.calls = 0

    def run(self, request: object) -> dict[str, object]:
        assert self.db.in_transaction() is False
        assert "保固期限為" in request.evidence_context
        self.calls += 1
        return {
            "answer_text": "這份產品的保固期限是三年。",
            "used_evidence_ids": ["E1"],
            "insufficient_evidence": False,
            # V2 answer contract (0547f0c): the workflow must declare the evidence it reviewed.
            "reviewed_evidence_ids": ["E1"],
            "conflicting_evidence_ids": [],
            "limited_evidence_ids": [],
        }


class WorkflowProvider:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.workflow = RecordingWorkflow(db)
        self.resolve_calls = 0

    def resolve(self, db: Session, **kwargs: object) -> RecordingWorkflow:
        assert db is self.db
        assert db.in_transaction() is False
        self.resolve_calls += 1
        return self.workflow


class NeverProvider:
    def resolve(self, *args: object, **kwargs: object) -> object:
        raise AssertionError("denied LINE query must not cross this boundary")


def _secret_record(*, tenant_id: UUID, secret_id: UUID, secret_type: str) -> dict[str, object]:
    now = datetime.now(timezone.utc)
    return {
        "secret_id": secret_id,
        "tenant_id": tenant_id,
        "secret_type": secret_type,
        "status": "ACTIVE",
        "key_version": "v1",
        "ciphertext": b"fixture",
        "data_nonce": b"fixture",
        "wrapped_dek": b"fixture",
        "wrap_nonce": b"fixture",
        "created_at": now,
        "updated_at": now,
    }


def seed_line_tenant(session: Session, *, allow_document: bool) -> dict[str, object]:
    now = datetime.now(timezone.utc)
    tenant = Tenant(name="LINE Hero Tenant", status="ACTIVE")
    user = User(primary_display_name="LINE Hero User", status="ACTIVE")
    session.add_all([tenant, user])
    session.flush()
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        membership_status="ACTIVE",
    )
    knowledge_base = KnowledgeBase(
        tenant_id=tenant.tenant_id,
        name="Hero Knowledge",
        status="ACTIVE",
    )
    deployment = Deployment(
        tenant_id=tenant.tenant_id,
        deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        compliance_profile="STANDARD",
        compliance_policy_version=None,
        lifecycle_status="ACTIVE",
    )
    session.add_all([membership, knowledge_base, deployment])
    session.flush()

    channel_secret_ref = uuid4()
    channel_access_token_ref = uuid4()
    runtime_credential_ref = uuid4()
    session.execute(
        secret_records.insert(),
        [
            _secret_record(
                tenant_id=tenant.tenant_id,
                secret_id=channel_secret_ref,
                secret_type="LINE_CHANNEL_SECRET",
            ),
            _secret_record(
                tenant_id=tenant.tenant_id,
                secret_id=channel_access_token_ref,
                secret_type="LINE_CHANNEL_ACCESS_TOKEN",
            ),
            _secret_record(
                tenant_id=tenant.tenant_id,
                secret_id=runtime_credential_ref,
                secret_type="DIFY_DATASET_SERVICE_TOKEN",
            ),
        ],
    )
    binding = LineChannelBinding(
        tenant_id=tenant.tenant_id,
        line_provider_id="provider-a",
        line_channel_id="channel-a",
        line_destination=LINE_DESTINATION,
        channel_secret_ref=channel_secret_ref,
        channel_access_token_ref=channel_access_token_ref,
        status="ACTIVE",
        last_validated_at=now,
    )
    identity_link = IdentityLink(
        user_id=user.user_id,
        provider="LINE",
        issuer=canonical_line_issuer("provider-a"),
        provider_subject=LINE_USER_ID,
        status="ACTIVE",
    )
    runtime_binding = KnowledgeRuntimeBinding(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-1",
        runtime_dataset_id="dataset-1",
        credential_ref=runtime_credential_ref,
        status="ACTIVE",
        last_validated_at=now,
    )
    document = Document(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        title="產品規格表.pdf",
        created_by_membership_id=membership.membership_id,
        lifecycle_status="ACTIVE",
    )
    session.add_all([binding, identity_link, runtime_binding, document])
    session.flush()
    version, mapping, evidence_text = add_active_version(
        session,
        tenant_id=tenant.tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        document=document,
        version_number=1,
    )
    if allow_document:
        session.add(
            KnowledgeAclEntry(
                tenant_id=tenant.tenant_id,
                knowledge_base_id=knowledge_base.knowledge_base_id,
                document_id=document.document_id,
                subject_type="MEMBERSHIP",
                membership_id=membership.membership_id,
                created_by_membership_id=membership.membership_id,
                status="ACTIVE",
            )
        )
    session.commit()
    return locals()


def add_active_version(
    session: Session,
    *,
    tenant_id: UUID,
    knowledge_base_id: UUID,
    document: Document,
    version_number: int,
) -> tuple[DocumentVersion, KnowledgeRuntimeMapping, str]:
    now = datetime.now(timezone.utc)
    evidence_text = f"SKU A-100 的保固期限為{version_number + 2}年。"
    version = DocumentVersion(
        document_id=document.document_id,
        version_number=version_number,
        source_version=f"v{version_number}",
        content_hash=hex(version_number)[2:] * 64,
        readiness_status="READY",
        active_from=now,
    )
    session.add(version)
    session.flush()
    document.active_document_version_id = version.document_version_id
    mapping = KnowledgeRuntimeMapping(
        tenant_id=tenant_id,
        knowledge_base_id=knowledge_base_id,
        document_id=document.document_id,
        document_version_id=version.document_version_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-1",
        runtime_dataset_id="dataset-1",
        runtime_document_id=f"runtime-document-{version_number}",
        status="READY",
        last_validated_at=now,
    )
    session.add(mapping)
    session.flush()
    session.add(
        CitationEvidenceMapping(
            runtime_mapping_id=mapping.mapping_id,
            runtime_segment_id=f"segment-{version_number}",
            locator_json={"kind": "pdf", "page": 10 + version_number},
            content_hash=hashlib.sha256(evidence_text.encode("utf-8")).hexdigest(),
        )
    )
    session.flush()
    return version, mapping, evidence_text


def webhook_request(
    *,
    reply_token: str,
    redelivery: bool = False,
    webhook_event_id: str = "provider-event-1",
) -> Request:
    body = json.dumps(
        {
            "destination": LINE_DESTINATION,
            "events": [
                {
                    "type": "message",
                    "webhookEventId": webhook_event_id,
                    "deliveryContext": {"isRedelivery": redelivery},
                    "source": {"type": "user", "userId": LINE_USER_ID},
                    "message": {
                        "id": "message-1",
                        "type": "text",
                        "text": " SKU A-100 的保固多久？ ",
                    },
                    "replyToken": reply_token,
                }
            ],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    signature = base64.b64encode(
        hmac.new(CHANNEL_SECRET.encode(), body, hashlib.sha256).digest()
    ).decode("ascii")
    messages = [
        {"type": "http.request", "body": body, "more_body": False},
    ]

    async def receive() -> dict[str, object]:
        if messages:
            return messages.pop(0)
        return {"type": "http.disconnect"}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/api/v1/integrations/line/binding/webhook",
        "raw_path": b"/api/v1/integrations/line/binding/webhook",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"content-length", str(len(body)).encode("ascii")),
            (b"x-line-signature", signature.encode("ascii")),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("gateway", 443),
    }
    return Request(scope, receive)


def invoke_route(
    session: Session,
    *,
    binding_id: UUID,
    adapter: LineWebhookAdapter,
    reply_token: str,
    redelivery: bool = False,
    webhook_event_id: str = "provider-event-1",
) -> dict[str, object]:
    return asyncio.run(
        main_module.receive_line_webhook(
            binding_id=str(binding_id),
            request=webhook_request(
                reply_token=reply_token,
                redelivery=redelivery,
                webhook_event_id=webhook_event_id,
            ),
            db=session,
            adapter=adapter,
        )
    )


def install_fake_line_sdk(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
) -> list[object]:
    requests: list[object] = []

    class FakeApiClient:
        def __init__(self, configuration: object) -> None:
            self.configuration = configuration

        def __enter__(self) -> FakeApiClient:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class FakeMessagingApi:
        def __init__(self, client: object) -> None:
            self.client = client

        def reply_message_with_http_info(self, request: object) -> None:
            assert session.in_transaction() is False
            requests.append(request)

    monkeypatch.setattr(messaging_module, "ApiClient", FakeApiClient)
    monkeypatch.setattr(messaging_module, "MessagingApi", FakeMessagingApi)
    return requests


def build_adapter(
    session: Session,
    data: dict[str, object],
    *,
    retrieval_provider: object,
    workflow_provider: object,
) -> tuple[LineWebhookAdapter, FixtureSecretStore]:
    tenant_id = data["tenant"].tenant_id
    secret_store = FixtureSecretStore(
        {
            (tenant_id, data["channel_secret_ref"]): CHANNEL_SECRET,
            (tenant_id, data["channel_access_token_ref"]): ACCESS_TOKEN,
        }
    )
    service = LineMessageService(
        retrieval_provider=retrieval_provider,
        workflow_provider=workflow_provider,
        messaging_adapter=LineMessagingAdapter(secret_store=secret_store),
        configured_deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        app_version="test",
        source_commit_sha=None,
    )
    return (
        LineWebhookAdapter(
            secret_store=secret_store,
            message_processor=service,
        ),
        secret_store,
    )


def product_counts(session: Session) -> tuple[int, int, int, int]:
    return (
        session.scalar(select(func.count()).select_from(Conversation)) or 0,
        session.scalar(select(func.count()).select_from(Message)) or 0,
        session.scalar(select(func.count()).select_from(MessageCitation)) or 0,
        session.scalar(select(func.count()).select_from(Event)) or 0,
    )


def test_public_signed_line_query_tracks_active_version_and_redelivery_is_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_line_tenant(session, allow_document=True)
        runtime = RuntimeProvider()
        runtime.add(
            mapping_id=data["mapping"].mapping_id,
            runtime_document_id=data["mapping"].runtime_document_id,
            segment_id="segment-1",
            evidence_text=data["evidence_text"],
        )
        workflows = WorkflowProvider(session)
        sdk_requests = install_fake_line_sdk(monkeypatch, session)
        adapter, secret_store = build_adapter(
            session,
            data,
            retrieval_provider=runtime,
            workflow_provider=workflows,
        )

        first = invoke_route(
            session,
            binding_id=data["binding"].binding_id,
            adapter=adapter,
            reply_token="reply-token-v1",
            webhook_event_id="provider-event-v1",
        )
        assert first == {"status": "ACCEPTED", "processed_account_links": 0}
        first_citation = session.scalar(
            select(MessageCitation).order_by(MessageCitation.created_at)
        )
        assert first_citation is not None
        assert first_citation.document_version_id == data["version"].document_version_id
        assert len(sdk_requests) == 1
        assert len(sdk_requests[0].messages) == 2
        assert "產品規格表.pdf" in sdk_requests[0].messages[1].text

        version_v2, mapping_v2, evidence_text_v2 = add_active_version(
            session,
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=data["knowledge_base"].knowledge_base_id,
            document=data["document"],
            version_number=2,
        )
        session.commit()
        runtime.add(
            mapping_id=mapping_v2.mapping_id,
            runtime_document_id=mapping_v2.runtime_document_id,
            segment_id="segment-2",
            evidence_text=evidence_text_v2,
        )

        second = invoke_route(
            session,
            binding_id=data["binding"].binding_id,
            adapter=adapter,
            reply_token="reply-token-v2",
            webhook_event_id="provider-event-v2",
        )
        assert second == {"status": "ACCEPTED", "processed_account_links": 0}
        citations = list(
            session.scalars(
                select(MessageCitation).order_by(MessageCitation.created_at)
            )
        )
        assert [row.document_version_id for row in citations] == [
            data["version"].document_version_id,
            version_v2.document_version_id,
        ]
        assert runtime.requests[0].allowed_runtime_mapping_ids == (
            data["mapping"].mapping_id,
        )
        assert runtime.requests[1].allowed_runtime_mapping_ids == (mapping_v2.mapping_id,)
        assert len(sdk_requests) == 2
        assert workflows.resolve_calls == 2
        assert workflows.workflow.calls == 2
        assert secret_store.calls == [
            (data["tenant"].tenant_id, data["channel_secret_ref"]),
            (data["tenant"].tenant_id, data["channel_access_token_ref"]),
            (data["tenant"].tenant_id, data["channel_secret_ref"]),
            (data["tenant"].tenant_id, data["channel_access_token_ref"]),
        ]

        session.rollback()
        counts_before = product_counts(session)
        session.rollback()
        redelivery = invoke_route(
            session,
            binding_id=data["binding"].binding_id,
            adapter=adapter,
            reply_token="reply-token-redelivery",
            redelivery=True,
            webhook_event_id="provider-event-redelivery",
        )
        assert redelivery == {"status": "ACCEPTED", "processed_account_links": 0}
        assert product_counts(session) == counts_before
        assert len(runtime.requests) == 2
        assert workflows.resolve_calls == 2
        assert len(sdk_requests) == 2
        assert secret_store.calls[-1] == (
            data["tenant"].tenant_id,
            data["channel_secret_ref"],
        )

        persisted = json.dumps(
            {
                "messages": [row.content for row in session.scalars(select(Message))],
                "events": [row.payload for row in session.scalars(select(Event))],
                "citations": [
                    row.locator_json for row in session.scalars(select(MessageCitation))
                ],
            },
            sort_keys=True,
        )
        for transient in (
            LINE_USER_ID,
            "reply-token-v1",
            "reply-token-v2",
            "reply-token-redelivery",
            "provider-event-v1",
            "provider-event-v2",
            "provider-event-redelivery",
        ):
            assert transient not in persisted


def test_public_signed_line_query_without_acl_is_denied_and_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_line_tenant(session, allow_document=False)
        sdk_requests = install_fake_line_sdk(monkeypatch, session)
        adapter, secret_store = build_adapter(
            session,
            data,
            retrieval_provider=NeverProvider(),
            workflow_provider=NeverProvider(),
        )

        response = invoke_route(
            session,
            binding_id=data["binding"].binding_id,
            adapter=adapter,
            reply_token="reply-token-denied",
            webhook_event_id="provider-event-denied",
        )

        assert response == {"status": "ACCEPTED", "processed_account_links": 0}
        denied = session.scalar(
            select(Message).where(Message.answer_status == AnswerStatus.DENIED.value)
        )
        event = session.scalar(
            select(Event).where(Event.event_type == "permission.denied")
        )
        assert denied is not None
        assert denied.channel == "LINE"
        assert event is not None
        assert event.tenant_id == data["tenant"].tenant_id
        assert event.payload == {
            "knowledge_base_id": str(data["knowledge_base"].knowledge_base_id),
            "requested_scope": "KNOWLEDGE_QUERY",
            "policy": "KNOWLEDGE_ACL",
            "channel": "LINE",
            "result": "DENIED",
        }
        assert session.scalar(select(func.count()).select_from(MessageCitation)) == 0
        assert len(sdk_requests) == 1
        assert len(sdk_requests[0].messages) == 1
        assert secret_store.calls == [
            (data["tenant"].tenant_id, data["channel_secret_ref"]),
            (data["tenant"].tenant_id, data["channel_access_token_ref"]),
        ]
