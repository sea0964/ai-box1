from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.auth import ExternalIdentity
from app.context_services import AIBoxIdentityContext
from app.dify_runtime_adapter import DifyKnowledgeRuntimeAdapter
from app.knowledge_permission_scope import (
    KnowledgePermissionScopeService,
    KnowledgeScopeDecision,
)
from app.models import (
    CitationEvidenceMapping,
    Document,
    DocumentVersion,
    KnowledgeAclEntry,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    KnowledgeSourceSyncState,
    Tenant,
    TenantMembership,
    User,
    secret_records,
)
from app.runtime_adapter import (
    RuntimeAdapterError,
    RuntimeAdapterErrorCode,
    RuntimeRetrievalCandidate,
    RuntimeRetrievalRequest,
)
from app.secure_retrieval_service import (
    DifyRetrievalAdapterProvider,
    SecureRetrievalError,
    SecureRetrievalErrorCode,
    SecureRetrievalRequest,
    SecureRetrievalService,
)
from app.runtime_binding import RuntimeBindingError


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


def seed_retrieval(session: Session) -> dict[str, object]:
    tenant = Tenant(name="Tenant A", status="ACTIVE")
    other_tenant = Tenant(name="Tenant B", status="ACTIVE")
    user = User(primary_display_name="User A", status="ACTIVE")
    other_user = User(primary_display_name="User B", status="ACTIVE")
    outsider_user = User(primary_display_name="Outsider", status="ACTIVE")
    session.add_all([tenant, other_tenant, user, other_user, outsider_user])
    session.flush()
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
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
    session.add_all([membership, other_membership, outsider_membership])
    session.flush()
    base = KnowledgeBase(tenant_id=tenant.tenant_id, name="Knowledge", status="ACTIVE")
    session.add(base)
    session.flush()
    credential_ref = uuid4()
    now = datetime.now(timezone.utc)
    session.execute(
        secret_records.insert().values(
            secret_id=credential_ref,
            tenant_id=tenant.tenant_id,
            secret_type="DIFY_DATASET_SERVICE_TOKEN",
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
    binding = KnowledgeRuntimeBinding(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-1",
        runtime_dataset_id="dataset-1",
        credential_ref=credential_ref,
        status="ACTIVE",
        last_validated_at=now,
    )
    source = KnowledgeSource(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        source_type="GOOGLE_DRIVE",
        source_name="Demo Drive",
        health_status="HEALTHY",
        freshness_status="CURRENT",
    )
    session.add(source)
    session.flush()
    sync_timestamp = datetime(2026, 9, 4, 1, 2, 3, tzinfo=timezone.utc)
    sync_state = KnowledgeSourceSyncState(
        tenant_id=tenant.tenant_id,
        source_id=source.source_id,
        scope_kind="GOOGLE_DRIVE_FOLDER",
        scope_ref="folder-1",
        change_cursor="cursor-1",
        sync_generation=1,
        status="HEALTHY",
        last_successful_sync_at=sync_timestamp,
    )
    document = Document(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        source_id=source.source_id,
        title="產品規格表.pptx",
        created_by_membership_id=membership.membership_id,
        lifecycle_status="ACTIVE",
    )
    session.add_all([binding, sync_state, document])
    session.flush()
    version = DocumentVersion(
        document_id=document.document_id,
        version_number=1,
        source_version="v1",
        content_hash="a" * 64,
        readiness_status="READY",
        active_from=now,
    )
    session.add(version)
    session.flush()
    document.active_document_version_id = version.document_version_id
    mapping = KnowledgeRuntimeMapping(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        document_id=document.document_id,
        document_version_id=version.document_version_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-1",
        runtime_dataset_id="dataset-1",
        runtime_document_id="runtime-document-1",
        status="READY",
        last_validated_at=now,
    )
    acl = KnowledgeAclEntry(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        document_id=document.document_id,
        subject_type="MEMBERSHIP",
        membership_id=membership.membership_id,
        created_by_membership_id=membership.membership_id,
        status="ACTIVE",
    )
    session.add_all([mapping, acl])
    session.flush()
    evidence_text = "SKU A-100 的保固期限為三年。"
    evidence = CitationEvidenceMapping(
        runtime_mapping_id=mapping.mapping_id,
        runtime_segment_id="segment-1",
        locator_json={"kind": "pptx", "slide": 2},
        content_hash=hashlib.sha256(evidence_text.encode("utf-8")).hexdigest(),
    )
    session.add(evidence)
    session.commit()
    context = AIBoxIdentityContext(
        external_identity=identity("user-a"),
        user=user,
        membership=membership,
        tenant=tenant,
        roles=[],
    )
    other_context = AIBoxIdentityContext(
        external_identity=identity("user-b"),
        user=other_user,
        membership=other_membership,
        tenant=tenant,
        roles=[],
    )
    outsider_context = AIBoxIdentityContext(
        external_identity=identity("outsider"),
        user=outsider_user,
        membership=outsider_membership,
        tenant=other_tenant,
        roles=[],
    )
    return locals()


class FakeAdapter:
    def __init__(
        self,
        candidates: tuple[RuntimeRetrievalCandidate, ...],
        *,
        on_retrieve: Callable[[], None] | None = None,
        failure: Exception | None = None,
    ) -> None:
        self.candidates = candidates
        self.on_retrieve = on_retrieve
        self.failure = failure
        self.requests: list[RuntimeRetrievalRequest] = []

    def retrieve(
        self,
        request: RuntimeRetrievalRequest,
    ) -> tuple[RuntimeRetrievalCandidate, ...]:
        self.requests.append(request)
        if self.on_retrieve is not None:
            self.on_retrieve()
        if self.failure is not None:
            raise self.failure
        return self.candidates


class FakeProvider:
    def __init__(self, adapter: FakeAdapter, failure: Exception | None = None) -> None:
        self.adapter = adapter
        self.failure = failure
        self.calls: list[object] = []

    def resolve(self, db: Session, *, tenant_id: UUID, target: object) -> FakeAdapter:
        self.calls.append((tenant_id, target))
        if self.failure is not None:
            raise self.failure
        return self.adapter


def runtime_candidate(
    data: dict[str, object],
    *,
    mapping_id: UUID | None = None,
    runtime_document_id: str = "runtime-document-1",
    runtime_segment_id: str = "segment-1",
    text_value: str | None = None,
) -> RuntimeRetrievalCandidate:
    return RuntimeRetrievalCandidate(
        runtime_mapping_id=mapping_id or data["mapping"].mapping_id,
        runtime_document_id=runtime_document_id,
        runtime_segment_id=runtime_segment_id,
        text=text_value or data["evidence_text"],
        score=0.91,
    )


def request(data: dict[str, object], **overrides: object) -> SecureRetrievalRequest:
    values: dict[str, object] = {
        "knowledge_base_id": data["base"].knowledge_base_id,
        "question": "SKU A-100 的保固多久？",
        "top_k": 10,
        "max_context_chars": 4000,
    }
    values.update(overrides)
    return SecureRetrievalRequest(**values)


def test_authorized_query_uses_exact_allowlist_and_builds_validated_context() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        adapter = FakeAdapter(
            (runtime_candidate(data),),
            on_retrieve=lambda: assert_no_transaction(session),
        )
        provider = FakeProvider(adapter)
        expected_document_id = data["document"].document_id
        expected_mapping_id = data["mapping"].mapping_id

        result = SecureRetrievalService.retrieve(
            session,
            context=data["context"],
            request=request(data),
            adapter_provider=provider,
        )

        assert result.decision is KnowledgeScopeDecision.AUTHORIZED
        assert result.context.is_empty is False
        assert session.in_transaction() is False
        assert result.context.items[0].label == "E1"
        assert result.context.items[0].document_id == expected_document_id
        assert result.context.items[0].runtime_mapping_id == expected_mapping_id
        assert result.context.items[0].runtime_segment_id == "segment-1"
        assert (
            result.context.items[0].last_successful_sync_at
            == data["sync_timestamp"]
        )
        assert result.context.items[0].content_hash == hashlib.sha256(
            data["evidence_text"].encode("utf-8")
        ).hexdigest()
        assert result.context.items[0].locator.model_dump() == {
            "kind": "pptx",
            "slide": 2,
        }
        assert len(provider.calls) == 1
        assert adapter.requests[0].runtime_dataset_id == "dataset-1"
        assert adapter.requests[0].allowed_runtime_mapping_ids == (
            expected_mapping_id,
        )
        assert adapter.requests[0].query == "SKU A-100 的保固多久？"


def test_explicit_source_location_is_applied_after_product_mapping_validation() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        adapter = FakeAdapter((runtime_candidate(data),))
        provider = FakeProvider(adapter)
        expected_document_id = data["document"].document_id

        nas_result = SecureRetrievalService.retrieve(
            session,
            context=data["context"],
            request=request(data, question="NAS 裡的保固政策是什麼？"),
            adapter_provider=provider,
        )
        drive_result = SecureRetrievalService.retrieve(
            session,
            context=data["context"],
            request=request(data, question="Google Drive 裡的保固政策是什麼？"),
            adapter_provider=provider,
        )

        assert nas_result.decision is KnowledgeScopeDecision.AUTHORIZED
        assert nas_result.context.is_empty is True
        assert len(provider.calls) == 1
        assert drive_result.decision is KnowledgeScopeDecision.AUTHORIZED
        assert [item.document_id for item in drive_result.context.items] == [
            expected_document_id
        ]
        assert len(adapter.requests) == 1
        assert adapter.requests[0].query == (
            "Google Drive 裡的保固政策是什麼？"
        )
        assert session.in_transaction() is False


def test_explicit_source_scopes_only_authorized_mappings_before_runtime_call() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        nas_source = KnowledgeSource(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=data["base"].knowledge_base_id,
            source_type="NAS_SMB",
            source_name="Demo NAS",
            health_status="HEALTHY",
            freshness_status="CURRENT",
        )
        session.add(nas_source)
        session.flush()
        nas_document = Document(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=data["base"].knowledge_base_id,
            source_id=nas_source.source_id,
            title="售後處理.docx",
            created_by_membership_id=data["membership"].membership_id,
            lifecycle_status="ACTIVE",
        )
        session.add(nas_document)
        session.flush()
        nas_version = DocumentVersion(
            document_id=nas_document.document_id,
            version_number=1,
            source_version="nas-v1",
            content_hash="b" * 64,
            readiness_status="READY",
            active_from=data["now"],
        )
        session.add(nas_version)
        session.flush()
        nas_document.active_document_version_id = nas_version.document_version_id
        nas_mapping = KnowledgeRuntimeMapping(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=data["base"].knowledge_base_id,
            document_id=nas_document.document_id,
            document_version_id=nas_version.document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-1",
            runtime_dataset_id="dataset-1",
            runtime_document_id="runtime-nas-document",
            status="READY",
            last_validated_at=data["now"],
        )
        nas_acl = KnowledgeAclEntry(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=data["base"].knowledge_base_id,
            document_id=nas_document.document_id,
            subject_type="MEMBERSHIP",
            membership_id=data["membership"].membership_id,
            created_by_membership_id=data["membership"].membership_id,
            status="ACTIVE",
        )
        session.add_all([nas_mapping, nas_acl])
        session.flush()
        nas_evidence_text = "工程師檢查前不要重新開機。"
        session.add(
            CitationEvidenceMapping(
                runtime_mapping_id=nas_mapping.mapping_id,
                runtime_segment_id="nas-segment-1",
                locator_json={"kind": "docx", "heading_path": ["售後"]},
                content_hash=hashlib.sha256(
                    nas_evidence_text.encode("utf-8")
                ).hexdigest(),
            )
        )
        session.add(
            KnowledgeSourceSyncState(
                tenant_id=data["tenant"].tenant_id,
                source_id=nas_source.source_id,
                scope_kind="SMB_SHARE",
                scope_ref="//demo/share",
                change_cursor="nas-v1",
                sync_generation=1,
                status="HEALTHY",
                last_successful_sync_at=data["sync_timestamp"],
            )
        )
        session.commit()

        expected_drive_mapping_id = data["mapping"].mapping_id
        expected_nas_mapping_id = nas_mapping.mapping_id
        drive_candidate = runtime_candidate(data)
        drive_adapter = FakeAdapter(
            (drive_candidate,),
            on_retrieve=lambda: assert_no_transaction(session),
        )
        result = SecureRetrievalService.retrieve(
            session,
            context=data["context"],
            request=request(
                data,
                question=(
                    "請依 Google Drive 的售後文件草擬一封安全回覆。"
                ),
                top_k=20,
            ),
            adapter_provider=FakeProvider(drive_adapter),
        )

        assert result.context.is_empty is False
        assert drive_adapter.requests[0].allowed_runtime_mapping_ids == (
            expected_drive_mapping_id,
        )
        assert drive_adapter.requests[0].top_k == 20

        mixed_adapter = FakeAdapter(
            (drive_candidate,),
            on_retrieve=lambda: assert_no_transaction(session),
        )
        mixed_result = SecureRetrievalService.retrieve(
            session,
            context=data["context"],
            request=request(
                data,
                question="比對 Google Drive 的安全條件和 NAS 的期限。",
                top_k=20,
            ),
            adapter_provider=FakeProvider(mixed_adapter),
        )

        assert mixed_result.context.is_empty is False
        assert set(mixed_adapter.requests[0].allowed_runtime_mapping_ids) == {
            expected_drive_mapping_id,
            expected_nas_mapping_id,
        }
        assert session.in_transaction() is False


def test_unmatched_explicit_sku_does_not_enter_answer_context() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        adapter = FakeAdapter((runtime_candidate(data),))
        provider = FakeProvider(adapter)

        result = SecureRetrievalService.retrieve(
            session,
            context=data["context"],
            request=request(data, question="SKU A-1000 的保固多久？"),
            adapter_provider=provider,
        )

        assert result.decision is KnowledgeScopeDecision.AUTHORIZED
        assert result.context.is_empty is True
        assert len(provider.calls) == 1
        assert len(adapter.requests) == 1
        assert session.in_transaction() is False


def test_unmatched_unlabelled_document_code_does_not_enter_answer_context() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        adapter = FakeAdapter((runtime_candidate(data),))

        result = SecureRetrievalService.retrieve(
            session,
            context=data["context"],
            request=request(
                data,
                question=(
                    "CAL-20260923T0440CST-164AF23-CONTINUOUS-FINAL "
                    "開始量測前要穩定多久？"
                ),
            ),
            adapter_provider=FakeProvider(adapter),
        )

        assert result.decision is KnowledgeScopeDecision.AUTHORIZED
        assert result.context.is_empty is True
        assert len(adapter.requests) == 1
        assert session.in_transaction() is False


def test_google_drive_auth_required_fails_closed_before_runtime_call() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        data["source"].health_status = "AUTH_REQUIRED"
        data["source"].freshness_status = "STALE"
        data["sync_state"].status = "AUTH_REQUIRED"
        data["sync_state"].last_error_code = (
            "GOOGLE_DRIVE:OAUTH_REFRESH_REVOKED"
        )
        session.commit()
        adapter = FakeAdapter((runtime_candidate(data),))
        provider = FakeProvider(adapter)

        result = SecureRetrievalService.retrieve(
            session,
            context=data["context"],
            request=request(data),
            adapter_provider=provider,
        )

        assert result.decision is KnowledgeScopeDecision.AUTHORIZED
        assert result.context.is_empty is True
        assert provider.calls == []
        assert adapter.requests == []


def test_google_drive_auth_loss_during_runtime_call_removes_returned_evidence() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)

        def revoke_source_authorization() -> None:
            with Session(ENGINE, expire_on_commit=False) as other:
                source = other.get(KnowledgeSource, data["source"].source_id)
                sync_state = other.get(
                    KnowledgeSourceSyncState,
                    data["sync_state"].source_sync_state_id,
                )
                source.health_status = "AUTH_REQUIRED"
                source.freshness_status = "STALE"
                sync_state.status = "AUTH_REQUIRED"
                sync_state.last_error_code = (
                    "GOOGLE_DRIVE:OAUTH_REFRESH_REVOKED"
                )
                other.commit()

        adapter = FakeAdapter(
            (runtime_candidate(data),),
            on_retrieve=revoke_source_authorization,
        )
        provider = FakeProvider(adapter)

        result = SecureRetrievalService.retrieve(
            session,
            context=data["context"],
            request=request(data),
            adapter_provider=provider,
        )

        assert result.decision is KnowledgeScopeDecision.AUTHORIZED
        assert result.context.is_empty is True
        assert len(provider.calls) == 1
        assert len(adapter.requests) == 1


def test_stale_external_evidence_without_last_successful_sync_fails_closed() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        data["source"].health_status = "DEGRADED"
        data["source"].freshness_status = "STALE"
        data["sync_state"].status = "DEGRADED"
        data["sync_state"].last_successful_sync_at = None
        data["sync_state"].last_error_code = "GOOGLE_DRIVE:RECONCILE_REQUIRED"
        session.commit()

        with pytest.raises(SecureRetrievalError) as captured:
            SecureRetrievalService.retrieve(
                session,
                context=data["context"],
                request=request(data),
                adapter_provider=FakeProvider(
                    FakeAdapter((runtime_candidate(data),))
                ),
            )

        assert captured.value.code is SecureRetrievalErrorCode.INTEGRITY_FAILURE


def test_external_sync_timestamp_join_does_not_leak_cross_tenant_state() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        other_base = KnowledgeBase(
            tenant_id=data["other_tenant"].tenant_id,
            name="Other Knowledge",
            status="ACTIVE",
        )
        session.add(other_base)
        session.flush()
        other_source = KnowledgeSource(
            tenant_id=data["other_tenant"].tenant_id,
            knowledge_base_id=other_base.knowledge_base_id,
            source_type="GOOGLE_DRIVE",
            source_name="Other Drive",
            health_status="HEALTHY",
            freshness_status="CURRENT",
        )
        session.add(other_source)
        session.flush()
        session.add(
            KnowledgeSourceSyncState(
                tenant_id=data["other_tenant"].tenant_id,
                source_id=other_source.source_id,
                scope_kind="GOOGLE_DRIVE_FOLDER",
                scope_ref="folder-other",
                change_cursor="cursor-other",
                sync_generation=1,
                status="HEALTHY",
                last_successful_sync_at=datetime(
                    2030, 1, 1, tzinfo=timezone.utc
                ),
            )
        )
        session.commit()

        result = SecureRetrievalService.retrieve(
            session,
            context=data["context"],
            request=request(data),
            adapter_provider=FakeProvider(
                FakeAdapter((runtime_candidate(data),))
            ),
        )

        assert (
            result.context.items[0].last_successful_sync_at
            == data["sync_timestamp"]
        )


def assert_no_transaction(session: Session) -> None:
    assert session.in_transaction() is False


@pytest.mark.parametrize("case", ["not_found", "cross_tenant", "denied", "empty"])
def test_nonretrievable_scope_never_constructs_or_calls_runtime(case: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        context = data["context"]
        query = request(data)
        expected = KnowledgeScopeDecision.AUTHORIZED
        if case == "not_found":
            query = request(data, knowledge_base_id=uuid4())
            expected = KnowledgeScopeDecision.NOT_FOUND
        elif case == "cross_tenant":
            context = data["outsider_context"]
            expected = KnowledgeScopeDecision.NOT_FOUND
        elif case == "denied":
            context = data["other_context"]
            expected = KnowledgeScopeDecision.DENIED
        else:
            data["mapping"].status = "FAILED"
            data["mapping"].last_error = "INGEST:FAILED"
            session.commit()
        provider = FakeProvider(FakeAdapter(()))

        result = SecureRetrievalService.retrieve(
            session,
            context=context,
            request=query,
            adapter_provider=provider,
        )

        assert result.decision is expected
        assert result.context.is_empty is True
        assert provider.calls == []


def test_deleting_document_is_excluded_before_runtime_retrieval() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        data["document"].lifecycle_status = "DELETING"
        data["document"].active_document_version_id = None
        session.commit()
        provider = FakeProvider(FakeAdapter((runtime_candidate(data),)))

        result = SecureRetrievalService.retrieve(
            session,
            context=data["context"],
            request=request(data),
            adapter_provider=provider,
        )

        assert data["mapping"].status == "READY"
        assert result.decision is KnowledgeScopeDecision.DENIED
        assert result.context.is_empty is True
        assert provider.calls == []


@pytest.mark.parametrize(
    "corruption",
    ["filter_escape", "wrong_document", "unknown_segment", "hash_drift", "duplicate"],
)
def test_runtime_candidate_integrity_failures_reject_the_entire_request(
    corruption: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        candidate = runtime_candidate(data)
        if corruption == "filter_escape":
            candidate = runtime_candidate(data, mapping_id=uuid4())
        elif corruption == "wrong_document":
            candidate = runtime_candidate(data, runtime_document_id="wrong-document")
        elif corruption == "unknown_segment":
            candidate = runtime_candidate(data, runtime_segment_id="unknown-segment")
        elif corruption == "hash_drift":
            candidate = runtime_candidate(data, text_value="tampered content")
        candidates = (candidate, candidate) if corruption == "duplicate" else (candidate,)

        with pytest.raises(SecureRetrievalError) as captured:
            SecureRetrievalService.retrieve(
                session,
                context=data["context"],
                request=request(data),
                adapter_provider=FakeProvider(FakeAdapter(candidates)),
            )

        assert captured.value.code is SecureRetrievalErrorCode.INTEGRITY_FAILURE
        assert data["evidence_text"] not in str(captured.value)
        assert session.in_transaction() is False


@pytest.mark.parametrize(
    ("race", "expected_decision"),
    [
        ("acl", KnowledgeScopeDecision.DENIED),
        ("membership", KnowledgeScopeDecision.DENIED),
        ("active_version", KnowledgeScopeDecision.AUTHORIZED),
        ("binding", KnowledgeScopeDecision.AUTHORIZED),
    ],
)
def test_product_authorization_is_rechecked_after_runtime_io(
    race: str,
    expected_decision: KnowledgeScopeDecision,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)

        def mutate_product_state() -> None:
            with Session(ENGINE, expire_on_commit=False) as other:
                if race == "acl":
                    row = other.get(KnowledgeAclEntry, data["acl"].acl_entry_id)
                    row.status = "REVOKED"
                    row.revoked_at = datetime.now(timezone.utc)
                elif race == "membership":
                    row = other.get(
                        TenantMembership,
                        data["membership"].membership_id,
                    )
                    row.membership_status = "DISABLED"
                elif race == "active_version":
                    row = other.get(Document, data["document"].document_id)
                    row.active_document_version_id = None
                else:
                    row = other.get(
                        KnowledgeRuntimeBinding,
                        data["binding"].binding_id,
                    )
                    row.status = "RETIRED"
                other.commit()

        result = SecureRetrievalService.retrieve(
            session,
            context=data["context"],
            request=request(data),
            adapter_provider=FakeProvider(
                FakeAdapter(
                    (runtime_candidate(data),),
                    on_retrieve=mutate_product_state,
                )
            ),
        )

        assert result.decision is expected_decision
        assert result.context.is_empty is True
        assert data["evidence_text"] not in result.context.formatted_context


def test_service_rejects_caller_pending_writes_without_rolling_them_back() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        pending = KnowledgeBase(
            tenant_id=data["tenant"].tenant_id,
            name="Pending caller write",
            status="ACTIVE",
        )
        session.add(pending)

        with pytest.raises(SecureRetrievalError) as captured:
            SecureRetrievalService.retrieve(
                session,
                context=data["context"],
                request=request(data),
                adapter_provider=FakeProvider(FakeAdapter(())),
            )

        assert captured.value.code is SecureRetrievalErrorCode.INVALID_REQUEST
        assert pending in session.new


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (
            RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE),
            SecureRetrievalErrorCode.INTEGRITY_FAILURE,
        ),
        (
            RuntimeAdapterError(RuntimeAdapterErrorCode.TIMEOUT),
            SecureRetrievalErrorCode.RUNTIME_UNAVAILABLE,
        ),
        (RuntimeError("provider secret text"), SecureRetrievalErrorCode.RUNTIME_UNAVAILABLE),
    ],
)
def test_runtime_failures_are_mapped_to_bounded_product_errors(
    failure: Exception,
    expected: SecureRetrievalErrorCode,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        adapter = FakeAdapter((), failure=failure)
        provider = FakeProvider(adapter)

        with pytest.raises(SecureRetrievalError) as captured:
            SecureRetrievalService.retrieve(
                session,
                context=data["context"],
                request=request(data),
                adapter_provider=provider,
            )

        assert captured.value.code is expected
        assert "provider secret text" not in str(captured.value)
        assert "SKU A-100" not in str(captured.value)


@pytest.mark.parametrize("field", ["top_k", "max_context_chars"])
def test_secure_retrieval_request_rejects_boolean_numeric_limits(field: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)

        with pytest.raises(ValidationError):
            request(data, **{field: True})


def test_malformed_adapter_collection_is_a_bounded_integrity_failure() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        adapter = FakeAdapter(())
        adapter.candidates = None  # type: ignore[assignment]

        with pytest.raises(SecureRetrievalError) as captured:
            SecureRetrievalService.retrieve(
                session,
                context=data["context"],
                request=request(data),
                adapter_provider=FakeProvider(adapter),
            )

        assert captured.value.code is SecureRetrievalErrorCode.INTEGRITY_FAILURE


class FakeSecretStore:
    def __init__(self, value: str = "backend-only-token", failure: Exception | None = None) -> None:
        self.value = value
        self.failure = failure
        self.read_calls: list[tuple[UUID, UUID]] = []

    def read(self, session: Session, tenant_id: UUID, secret_id: UUID) -> str:
        self.read_calls.append((tenant_id, secret_id))
        if self.failure is not None:
            raise self.failure
        return self.value


def test_dify_provider_builds_adapter_from_exact_current_binding_secret() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        target = KnowledgePermissionScopeService.resolve(
            session,
            context=data["context"],
            knowledge_base_id=data["base"].knowledge_base_id,
        ).targets[0]
        tenant_id = data["tenant"].tenant_id
        credential_ref = data["credential_ref"]
        session.rollback()
        secret_store = FakeSecretStore()
        provider = DifyRetrievalAdapterProvider(
            secret_store=secret_store,
            base_url="http://dify-api:5001",
        )

        adapter = provider.resolve(
            session,
            tenant_id=tenant_id,
            target=target,
        )

        assert isinstance(adapter, DifyKnowledgeRuntimeAdapter)
        assert secret_store.read_calls == [(tenant_id, credential_ref)]


@pytest.mark.parametrize("stale", ["binding", "generation", "dataset", "runtime_type"])
def test_dify_provider_rejects_any_stale_or_mismatched_target(stale: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        target = KnowledgePermissionScopeService.resolve(
            session,
            context=data["context"],
            knowledge_base_id=data["base"].knowledge_base_id,
        ).targets[0]
        tenant_id = data["tenant"].tenant_id
        session.rollback()
        if stale == "binding":
            target = replace(target, binding_id=uuid4())
        elif stale == "generation":
            target = replace(target, runtime_generation_id="stale-generation")
        elif stale == "dataset":
            target = replace(target, runtime_dataset_id="stale-dataset")
        else:
            target = replace(target, runtime_type="OTHER")
        secret_store = FakeSecretStore()

        with pytest.raises(RuntimeBindingError):
            DifyRetrievalAdapterProvider(
                secret_store=secret_store,
                base_url="http://dify-api:5001",
            ).resolve(session, tenant_id=tenant_id, target=target)

        assert secret_store.read_calls == []


def test_dify_provider_maps_secret_failure_without_leaking_secret_detail() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_retrieval(session)
        target = KnowledgePermissionScopeService.resolve(
            session,
            context=data["context"],
            knowledge_base_id=data["base"].knowledge_base_id,
        ).targets[0]
        tenant_id = data["tenant"].tenant_id
        session.rollback()
        secret_store = FakeSecretStore(failure=RuntimeError("plaintext secret detail"))

        with pytest.raises(RuntimeBindingError) as captured:
            DifyRetrievalAdapterProvider(
                secret_store=secret_store,
                base_url="http://dify-api:5001",
            ).resolve(session, tenant_id=tenant_id, target=target)

        assert "plaintext secret detail" not in str(captured.value)
