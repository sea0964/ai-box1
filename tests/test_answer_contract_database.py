from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.answer_contract import (
    AnswerContractError,
    AnswerContractErrorCode,
    AnswerRequest,
    AnswerStatus,
    AnswerTargetNotFound,
    AnswerWorkflowRequest,
    RequestLocalAnswerResult,
    RequestLocalAnswerService,
)
from app.auth import ExternalIdentity
from app.context_services import AIBoxIdentityContext
from app.evidence_normalizer import EvidenceLocator, PdfLocator
from app.knowledge_permission_scope import KnowledgeScopeDecision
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
from app.retrieval_context import (
    AuthorizedRetrievalEvidence,
    RetrievalContext,
    RetrievalContextBuilder,
)
from app.secure_retrieval_service import SecureRetrievalResult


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


def identity() -> ExternalIdentity:
    return ExternalIdentity(
        provider="KEYCLOAK",
        issuer="https://identity.example.test/realms/aibox",
        subject="answer-user",
        username="answer-user",
        email=None,
        assurance="STANDARD",
    )


def seed_answer(
    session: Session,
    *,
    with_google_drive_source: bool = False,
    evidence_texts: dict[str, str] | None = None,
) -> dict[str, object]:
    tenant = Tenant(name="Tenant A", status="ACTIVE")
    user = User(primary_display_name="User A", status="ACTIVE")
    session.add_all([tenant, user])
    session.flush()
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        membership_status="ACTIVE",
    )
    session.add(membership)
    session.flush()
    base = KnowledgeBase(
        tenant_id=tenant.tenant_id,
        name="Knowledge",
        status="ACTIVE",
    )
    session.add(base)
    session.flush()
    now = datetime.now(timezone.utc)
    credential_ref = uuid4()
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
    source = None
    sync_state = None
    sync_timestamp = None
    if with_google_drive_source:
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
        sync_timestamp = datetime(2026, 9, 12, 1, 2, 3, tzinfo=timezone.utc)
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
        session.add(sync_state)
    document = Document(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        source_id=source.source_id if source is not None else None,
        title="產品規格表.pdf",
        created_by_membership_id=membership.membership_id,
        lifecycle_status="ACTIVE",
    )
    session.add_all([binding, document])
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
    if evidence_texts is None:
        evidence_texts = {
            "segment-1": "SKU A-100 的保固期限為三年。",
            "segment-2": "保固從驗收完成日開始計算。",
        }
    evidence_rows: dict[str, CitationEvidenceMapping] = {}
    for index, (segment_id, evidence_text) in enumerate(
        evidence_texts.items(),
        start=12,
    ):
        row = CitationEvidenceMapping(
            runtime_mapping_id=mapping.mapping_id,
            runtime_segment_id=segment_id,
            locator_json={"kind": "pdf", "page": index},
            content_hash=hashlib.sha256(evidence_text.encode("utf-8")).hexdigest(),
        )
        evidence_rows[segment_id] = row
        session.add(row)
    session.commit()

    context = AIBoxIdentityContext(
        external_identity=identity(),
        user=user,
        membership=membership,
        tenant=tenant,
        roles=[],
    )
    candidates = tuple(
        AuthorizedRetrievalEvidence(
            runtime_mapping_id=mapping.mapping_id,
            runtime_segment_id=segment_id,
            content_hash=evidence_rows[segment_id].content_hash,
            document_id=document.document_id,
            document_version_id=version.document_version_id,
            source_id=source.source_id if source is not None else None,
            document_title=document.title,
            source_name=source.source_name if source is not None else None,
            source_version=version.source_version,
            freshness_status=(
                source.freshness_status if source is not None else None
            ),
            last_successful_sync_at=sync_timestamp,
            locator=PdfLocator(page=index),
            text=evidence_text,
            score=1 - (index / 100),
        )
        for index, (segment_id, evidence_text) in enumerate(
            evidence_texts.items(),
            start=12,
        )
    )
    retrieval = SecureRetrievalResult(
        decision=KnowledgeScopeDecision.AUTHORIZED,
        context=RetrievalContextBuilder.build(
            candidates,
            top_k=10,
            max_context_chars=4000,
        ),
    )
    answer_request = AnswerRequest(
        knowledge_base_id=base.knowledge_base_id,
        question="SKU A-100 的保固多久？",
        conversation_context="上一題在比較保固方案。",
    )
    return locals()


class FakeWorkflow:
    def __init__(
        self,
        output: object,
        *,
        on_run: Callable[[], None] | None = None,
    ) -> None:
        self.output = output
        self.on_run = on_run
        self.requests: list[AnswerWorkflowRequest] = []

    def run(self, request: AnswerWorkflowRequest) -> object:
        self.requests.append(request)
        if self.on_run is not None:
            self.on_run()
        return self.output


def valid_output(
    *, insufficient: bool = False, labels: list[str] | None = None
) -> dict:
    return {
        "answer_text": "保固期限為三年。",
        "used_evidence_ids": labels or ["E1"],
        "insufficient_evidence": insufficient,
        "reviewed_evidence_ids": ["E1", "E2"],
        "conflicting_evidence_ids": [], "limited_evidence_ids": [],
    }


@pytest.mark.parametrize("adverse", ["conflicting_evidence_ids", "limited_evidence_ids"])
@pytest.mark.parametrize("insufficient", [False, True])
def test_v2_adverse_review_suppresses_wrong_free_text_and_rechecks_all_evidence(
    adverse: str, insufficient: bool,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_answer(session)
        output = {
            **valid_output(insufficient=insufficient),
            "answer_text": "錯誤的故障後保固三年。[E1]",
            "reviewed_evidence_ids": ["E1", "E2"],
            "conflicting_evidence_ids": [], "limited_evidence_ids": [],
            adverse: ["E2"],
        }
        result = RequestLocalAnswerService.answer(
            session, context=data["context"], request=data["answer_request"],
            retrieval=data["retrieval"], workflow=FakeWorkflow(output),
        )
        assert result.status is AnswerStatus.PARTIAL
        assert "錯誤" not in result.content
        assert result.content == (
            "現有企業資料對這個問題有不同說法，暫時無法確認單一答案。"
            if adverse == "conflicting_evidence_ids"
            else "現有企業資料不足以可靠確認這個問題的答案。"
        )
        assert [item.label for item in result.citations] == ["E1", "E2"]


def test_v2_complete_review_preserves_supported_paraphrase_and_minimal_citation() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_answer(session, evidence_texts={
            "segment-1": "退貨期限為七天。", "segment-2": "其他文件說明。",
        })
        output = {
            **valid_output(), "answer_text": "可在七日內辦理退貨。[E1]",
            "reviewed_evidence_ids": ["E1", "E2"],
            "conflicting_evidence_ids": [], "limited_evidence_ids": [],
        }
        request = data["answer_request"].model_copy(update={
            "question": "商品可以在幾天內辦理退貨？", "conversation_context": None,
        })
        result = RequestLocalAnswerService.answer(
            session, context=data["context"], request=request,
            retrieval=data["retrieval"], workflow=FakeWorkflow(output),
        )
        assert result.status is AnswerStatus.ANSWERED
        assert result.content == output["answer_text"]
        assert [item.label for item in result.citations] == ["E1"]


@pytest.mark.parametrize("reviewed", [["E1"], ["E2", "E1"], ["E1", "E2", "E3"]])
def test_v2_review_must_cover_actual_context_in_exact_order(reviewed: list[str]) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_answer(session)
        output = {**valid_output(), "reviewed_evidence_ids": reviewed}
        result = RequestLocalAnswerService.answer(
            session, context=data["context"], request=data["answer_request"],
            retrieval=data["retrieval"], workflow=FakeWorkflow(output),
        )
        assert result.status is AnswerStatus.UNVERIFIED
        assert result.citations == ()


def test_v2_non_conflicting_cross_source_summary_preserves_both_citations() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_answer(session, with_google_drive_source=True, evidence_texts={
            "segment-1": "報修需設備序號。", "segment-2": "報修需現場照片。",
        })
        source = KnowledgeSource(
            tenant_id=data["tenant"].tenant_id, knowledge_base_id=data["base"].knowledge_base_id,
            source_type="GOOGLE_DRIVE", source_name="第二組報修資料",
            health_status="HEALTHY", freshness_status="CURRENT",
        )
        session.add(source)
        session.flush()
        session.add(KnowledgeSourceSyncState(
            tenant_id=data["tenant"].tenant_id, source_id=source.source_id,
            scope_kind="GOOGLE_DRIVE_FOLDER", scope_ref="folder-2",
            change_cursor="cursor-2", sync_generation=1, status="HEALTHY",
            last_successful_sync_at=datetime(2026, 9, 12, 1, 2, 3, tzinfo=timezone.utc),
        ))
        document = Document(
            tenant_id=data["tenant"].tenant_id, knowledge_base_id=data["base"].knowledge_base_id,
            source_id=source.source_id, title="現場照片要求.pdf",
            created_by_membership_id=data["membership"].membership_id, lifecycle_status="ACTIVE",
        )
        session.add(document)
        session.flush()
        version = DocumentVersion(
            document_id=document.document_id, version_number=1, source_version="v1",
            content_hash="b" * 64, readiness_status="READY", active_from=datetime.now(timezone.utc),
        )
        session.add(version)
        session.flush()
        document.active_document_version_id = version.document_version_id
        mapping = KnowledgeRuntimeMapping(
            tenant_id=data["tenant"].tenant_id, knowledge_base_id=data["base"].knowledge_base_id,
            document_id=document.document_id, document_version_id=version.document_version_id,
            runtime_type="DIFY", runtime_generation_id="generation-1",
            runtime_dataset_id="dataset-1", runtime_document_id="runtime-document-2",
            status="READY", last_validated_at=datetime.now(timezone.utc),
        )
        session.add_all([mapping, KnowledgeAclEntry(
            tenant_id=data["tenant"].tenant_id, knowledge_base_id=data["base"].knowledge_base_id,
            document_id=document.document_id, subject_type="MEMBERSHIP",
            membership_id=data["membership"].membership_id,
            created_by_membership_id=data["membership"].membership_id, status="ACTIVE",
        )])
        session.flush()
        second = data["retrieval"].context.items[1]
        session.add(CitationEvidenceMapping(
            runtime_mapping_id=mapping.mapping_id, runtime_segment_id=second.runtime_segment_id,
            locator_json={"kind": "pdf", "page": 13}, content_hash=second.content_hash,
        ))
        session.commit()
        candidates = [AuthorizedRetrievalEvidence.model_validate(
            item.model_dump(exclude={"label", "truncated"})
        ) for item in data["retrieval"].context.items]
        candidates[1] = candidates[1].model_copy(update={
            "runtime_mapping_id": mapping.mapping_id, "document_id": document.document_id,
            "document_version_id": version.document_version_id, "source_id": source.source_id,
            "document_title": document.title, "source_name": source.source_name,
        })
        retrieval = SecureRetrievalResult(
            decision=KnowledgeScopeDecision.AUTHORIZED,
            context=RetrievalContextBuilder.build(tuple(candidates), top_k=10, max_context_chars=4000),
        )
        assert len({item.source_id for item in retrieval.context.items}) == 2
        assert len({item.document_id for item in retrieval.context.items}) == 2
        output = {**valid_output(labels=["E1", "E2"]),
                  "answer_text": "報修時需提供設備序號與現場照片。[E1][E2]"}
        request = data["answer_request"].model_copy(update={
            "question": "請彙整這兩份文件中報修時需要提供的資料。", "conversation_context": None,
        })
        result = RequestLocalAnswerService.answer(
            session, context=data["context"], request=request,
            retrieval=retrieval, workflow=FakeWorkflow(output),
        )
        assert result.status is AnswerStatus.ANSWERED
        assert result.content == output["answer_text"]
        assert [item.label for item in result.citations] == ["E1", "E2"]


@pytest.mark.parametrize("adverse", ["conflicting_evidence_ids", "limited_evidence_ids"])
def test_v2_empty_used_with_adverse_review_is_partial_not_no_source(adverse: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_answer(session)
        output = {**valid_output(), "used_evidence_ids": [], adverse: ["E2"]}
        result = RequestLocalAnswerService.answer(
            session, context=data["context"], request=data["answer_request"],
            retrieval=data["retrieval"], workflow=FakeWorkflow(output),
        )
        assert result.status is AnswerStatus.PARTIAL
        assert [item.label for item in result.citations] == ["E2"]


@pytest.mark.parametrize(
    ("insufficient", "expected_status"),
    [(False, AnswerStatus.ANSWERED), (True, AnswerStatus.PARTIAL)],
)
def test_valid_current_evidence_builds_deterministic_answer_and_citations(
    insufficient: bool,
    expected_status: AnswerStatus,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_answer(session)
        workflow = FakeWorkflow(
            valid_output(
                insufficient=insufficient,
                labels=["E2", "E1"],
            ),
            on_run=lambda: assert_no_transaction(session),
        )

        result = RequestLocalAnswerService.answer(
            session,
            context=data["context"],
            request=data["answer_request"],
            retrieval=data["retrieval"],
            workflow=workflow,
        )

        assert result.status is expected_status
        assert result.content == (
            "現有企業資料不足以可靠確認這個問題的答案。"
            if insufficient else "保固期限為三年。"
        )
        assert [citation.label for citation in result.citations] == ["E2", "E1"]
        assert [citation.locator.page for citation in result.citations] == [13, 12]
        assert session.in_transaction() is False
        serialized = result.model_dump(mode="json")
        assert "runtime_mapping_id" not in str(serialized)
        assert "runtime_segment_id" not in str(serialized)
        assert data["mapping"].mapping_id.hex not in str(serialized)
        assert workflow.requests[0].model_dump() == {
            "question": "SKU A-100 的保固多久？",
            "evidence_context": data["retrieval"].context.formatted_context,
            "authorized_evidence_labels": tuple(
                item.label for item in data["retrieval"].context.items
            ),
            "conversation_context": "上一題在比較保固方案。",
        }


class KnownUnsupportedSemanticAnswer(AssertionError):
    """The saved workflow misclassification, reproduced with its original citation."""


def _citation_locations(result: RequestLocalAnswerResult) -> list[tuple[str, EvidenceLocator]]:
    return [(item.label, item.locator) for item in result.citations]


def _check_known_misclassification(
    result: RequestLocalAnswerResult, wrong_answer: str, context: RetrievalContext,
) -> None:
    evidence = {item.label: item for item in context.items}
    for citation in result.citations:
        assert citation.label in evidence
        expected = evidence[citation.label]
        assert citation.document_id == expected.document_id
        assert citation.document_version_id == expected.document_version_id
        assert citation.source_id == expected.source_id
        assert citation.locator == expected.locator
    if (
        result.status is AnswerStatus.ANSWERED
        and result.content == wrong_answer
        and _citation_locations(result) == [("E1", PdfLocator(page=12))]
    ):
        raise KnownUnsupportedSemanticAnswer(wrong_answer)


def _assert_warranty_limitation(result: RequestLocalAnswerResult) -> None:
    assert result.status is AnswerStatus.PARTIAL
    assert result.content == "現有企業資料不足以可靠確認這個問題的答案。"
    expected = {"E1": PdfLocator(page=12), "E2": PdfLocator(page=13)}
    assert result.citations
    assert len({item.label for item in result.citations}) == len(result.citations)
    assert all(expected.get(item.label) == item.locator for item in result.citations)


@pytest.mark.parametrize("insufficient", [
    pytest.param(False, marks=pytest.mark.xfail(
        strict=True, raises=KnownUnsupportedSemanticAnswer,
        reason="Runtime may falsely report no applicability limit; V2 payload coverage is not entailment",
    )),
    True,
])
def test_general_warranty_evidence_cannot_support_post_failure_claim(
    insufficient: bool,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_answer(session)
        workflow = FakeWorkflow(
            {
                "answer_text": "SKU A-100 故障後保固期限為三年。[E1]",
                "used_evidence_ids": ["E1"],
                "insufficient_evidence": insufficient,
                "reviewed_evidence_ids": ["E1", "E2"],
                "conflicting_evidence_ids": [], "limited_evidence_ids": [],
            }
        )
        question = data["answer_request"].model_copy(
            update={"question": "設備故障後保固多久？請附資料來源。"}
        )

        result = RequestLocalAnswerService.answer(
            session,
            context=data["context"],
            request=question,
            retrieval=data["retrieval"],
            workflow=workflow,
        )

        _check_known_misclassification(
            result, "SKU A-100 故障後保固期限為三年。[E1]", data["retrieval"].context,
        )
        assert "故障後保固期限為三年" not in result.content
        _assert_warranty_limitation(result)


def _seed_mixed_warranty(session: Session) -> dict[str, object]:
    return seed_answer(session, evidence_texts={
        "segment-1": "SKU A-100 的一般保固期限為三年，自驗收日起算。",
        "segment-2": "SKU A-100 設備發生故障時，核准保固期間為十一個月。",
    })


@pytest.mark.xfail(
    strict=True, raises=KnownUnsupportedSemanticAnswer,
    reason="DEMO-NAS mixed evidence: a citation to general warranty does not support a post-failure claim",
)
def test_natural_post_failure_question_does_not_misapply_general_warranty_in_mixed_context() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = _seed_mixed_warranty(session)
        workflow = FakeWorkflow(
            {
                "answer_text": "設備故障後保固三年。[E1]",
                "used_evidence_ids": ["E1"],
                "insufficient_evidence": False,
                "reviewed_evidence_ids": ["E1", "E2"],
                "conflicting_evidence_ids": [], "limited_evidence_ids": [],
            }
        )
        question = data["answer_request"].model_copy(
            update={"question": "設備故障後可以保固多久？請附資料來源。"}
        )

        result = RequestLocalAnswerService.answer(
            session,
            context=data["context"],
            request=question,
            retrieval=data["retrieval"],
            workflow=workflow,
        )

        _check_known_misclassification(
            result, "設備故障後保固三年。[E1]", data["retrieval"].context,
        )
        assert "故障後保固三年" not in result.content
        if result.status is AnswerStatus.PARTIAL:
            _assert_warranty_limitation(result)
        else:
            assert result.status is AnswerStatus.ANSWERED
            assert "十一個月" in result.content and "三年" not in result.content
            assert _citation_locations(result) == [("E2", PdfLocator(page=13))]


@pytest.mark.parametrize(("reverse_order", "specific_label"), [(False, "E2"), (True, "E1")])
def test_mixed_warranty_answer_cites_only_the_applicable_page(
    reverse_order: bool, specific_label: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = _seed_mixed_warranty(session)
        retrieval = data["retrieval"]
        if reverse_order:
            candidates = tuple(
                AuthorizedRetrievalEvidence.model_validate(
                    item.model_dump(exclude={"label", "truncated"})
                )
                for item in reversed(retrieval.context.items)
            )
            retrieval = SecureRetrievalResult(
                decision=retrieval.decision,
                context=RetrievalContextBuilder.build(candidates, top_k=10, max_context_chars=4000),
            )
        body = f"設備故障後的核准保固期間為十一個月。[{specific_label}]"
        request = data["answer_request"].model_copy(update={
            "question": "設備故障後可以保固多久？請附資料來源。", "conversation_context": None,
        })
        result = RequestLocalAnswerService.answer(
            session, context=data["context"], request=request, retrieval=retrieval,
            workflow=FakeWorkflow({**valid_output(labels=[specific_label]), "answer_text": body}),
        )

        assert result.status is AnswerStatus.ANSWERED
        assert result.content == body
        assert _citation_locations(result) == [(specific_label, PdfLocator(page=13))]


def _natural_service_deadline_answer(
    workflow_output: dict[str, object],
) -> tuple[RequestLocalAnswerResult, RetrievalContext]:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_answer(
            session,
            with_google_drive_source=True,
            evidence_texts={
                "segment-1": (
                    "漏水報修提供設備序號、安裝地址和洩漏區域照片後，"
                    "服務台在三個工作小時內確認收到。"
                ),
            },
        )
        newer_text = (
            "漏水報修提供設備序號、安裝地址和洩漏區域照片後，"
            "服務台在五個工作小時內確認收到。"
        )
        newer_document = Document(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=data["base"].knowledge_base_id,
            source_id=data["source"].source_id,
            title="另一份服務時限.pdf",
            created_by_membership_id=data["membership"].membership_id,
            lifecycle_status="ACTIVE",
        )
        session.add(newer_document)
        session.flush()
        newer_version = DocumentVersion(
            document_id=newer_document.document_id,
            version_number=1,
            source_version="v1",
            content_hash="b" * 64,
            readiness_status="READY",
            active_from=datetime.now(timezone.utc),
        )
        session.add(newer_version)
        session.flush()
        newer_document.active_document_version_id = newer_version.document_version_id
        newer_mapping = KnowledgeRuntimeMapping(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=data["base"].knowledge_base_id,
            document_id=newer_document.document_id,
            document_version_id=newer_version.document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-1",
            runtime_dataset_id="dataset-1",
            runtime_document_id="runtime-document-2",
            status="READY",
            last_validated_at=datetime.now(timezone.utc),
        )
        newer_acl = KnowledgeAclEntry(
            tenant_id=data["tenant"].tenant_id,
            knowledge_base_id=data["base"].knowledge_base_id,
            document_id=newer_document.document_id,
            subject_type="MEMBERSHIP",
            membership_id=data["membership"].membership_id,
            created_by_membership_id=data["membership"].membership_id,
            status="ACTIVE",
        )
        session.add_all([newer_mapping, newer_acl])
        session.flush()
        newer_evidence = CitationEvidenceMapping(
            runtime_mapping_id=newer_mapping.mapping_id,
            runtime_segment_id="segment-2",
            locator_json={"kind": "pdf", "page": 13},
            content_hash=hashlib.sha256(newer_text.encode("utf-8")).hexdigest(),
        )
        session.add(newer_evidence)
        session.commit()
        original_item = data["retrieval"].context.items[0]
        original_candidate = AuthorizedRetrievalEvidence.model_validate(
            original_item.model_dump(exclude={"label", "truncated"})
        )
        newer_candidate = AuthorizedRetrievalEvidence(
            runtime_mapping_id=newer_mapping.mapping_id,
            runtime_segment_id="segment-2",
            content_hash=newer_evidence.content_hash,
            document_id=newer_document.document_id,
            document_version_id=newer_version.document_version_id,
            source_id=data["source"].source_id,
            document_title=newer_document.title,
            source_name=data["source"].source_name,
            source_version=newer_version.source_version,
            freshness_status=data["source"].freshness_status,
            locator=PdfLocator(page=13),
            text=newer_text,
            score=0.82,
        )
        retrieval = SecureRetrievalResult(
            decision=KnowledgeScopeDecision.AUTHORIZED,
            context=RetrievalContextBuilder.build(
                (original_candidate, newer_candidate),
                top_k=10,
                max_context_chars=4000,
            ),
        )
        assert len({item.document_id for item in retrieval.context.items}) == 2
        assert {item.source_id for item in retrieval.context.items} == {
            data["source"].source_id
        }
        workflow = FakeWorkflow(workflow_output)
        question = data["answer_request"].model_copy(
            update={
                "question": (
                    "漏水報修時，我已提供設備序號、安裝地址和洩漏區域照片；"
                    "服務台會在幾個工作小時內確認收到？請附資料來源。"
                )
            }
        )

        result = RequestLocalAnswerService.answer(
            session,
            context=data["context"],
            request=question,
            retrieval=retrieval,
            workflow=workflow,
        )

        return result, retrieval.context


@pytest.mark.xfail(
    strict=True, raises=KnownUnsupportedSemanticAnswer,
    reason="DEMO-GDRIVE natural question: conflicting authorized deadlines are silently selected",
)
def test_natural_service_question_does_not_silently_choose_one_conflicting_deadline() -> None:
    result, context = _natural_service_deadline_answer({
        "answer_text": "服務台會在三個工作小時內確認收到。[E1]",
        "used_evidence_ids": ["E1"],
        "insufficient_evidence": False,
        "reviewed_evidence_ids": ["E1", "E2"],
        "conflicting_evidence_ids": [], "limited_evidence_ids": [],
    })

    _check_known_misclassification(result, "服務台會在三個工作小時內確認收到。[E1]", context)
    assert not (
        result.status is AnswerStatus.ANSWERED
        and "三個工作小時" in result.content
        and "五個工作小時" not in result.content
        and "衝突" not in result.content
    )
    assert result.status is AnswerStatus.PARTIAL
    warning = "現有企業資料對這個問題有不同說法，暫時無法確認單一答案。"
    if result.content != warning:
        assert result.content.startswith(warning + "\n\n")
        assert all(
            fragment in result.content for fragment in ("三個工作小時", "[E1]", "五個工作小時", "[E2]")
        )
    assert {item.label: item.locator for item in result.citations} == {
        "E1": PdfLocator(page=12), "E2": PdfLocator(page=13),
    }
    assert len(result.citations) == 2


def test_conflicting_deadlines_show_both_cited_sides_after_canonical_recheck() -> None:
    body = "服務台分別寫三個工作小時[E1]與五個工作小時[E2]，需核對。"
    result, _ = _natural_service_deadline_answer({
        "answer_text": body,
        "used_evidence_ids": ["E1", "E2"],
        "insufficient_evidence": True,
        "reviewed_evidence_ids": ["E1", "E2"],
        "conflicting_evidence_ids": ["E1", "E2"],
        "limited_evidence_ids": [],
    })

    assert result.status is AnswerStatus.PARTIAL
    assert result.content == (
        "現有企業資料對這個問題有不同說法，暫時無法確認單一答案。\n\n" + body
    )
    assert [citation.label for citation in result.citations] == ["E1", "E2"]


def test_conflicting_deadlines_without_both_inline_labels_keep_bounded_warning() -> None:
    result, _ = _natural_service_deadline_answer({
        "answer_text": "錯誤地只顯示三個工作小時。[E1]",
        "used_evidence_ids": ["E1", "E2"],
        "insufficient_evidence": True,
        "reviewed_evidence_ids": ["E1", "E2"],
        "conflicting_evidence_ids": ["E1", "E2"],
        "limited_evidence_ids": [],
    })

    assert result.status is AnswerStatus.PARTIAL
    assert result.content == "現有企業資料對這個問題有不同說法，暫時無法確認單一答案。"
    assert "錯誤" not in result.content
    assert [citation.label for citation in result.citations] == ["E1", "E2"]


def test_conflicting_deadlines_at_maximum_body_length_keep_bounded_warning() -> None:
    tail = "三個工作小時[E1]；五個工作小時[E2]。"
    body = "補" * (20_000 - len(tail)) + tail
    assert len(body) == 20_000
    result, _ = _natural_service_deadline_answer({
        "answer_text": body,
        "used_evidence_ids": ["E1", "E2"],
        "insufficient_evidence": True,
        "reviewed_evidence_ids": ["E1", "E2"],
        "conflicting_evidence_ids": ["E1", "E2"],
        "limited_evidence_ids": [],
    })

    assert result.status is AnswerStatus.PARTIAL
    assert result.content == "現有企業資料對這個問題有不同說法，暫時無法確認單一答案。"
    assert [citation.label for citation in result.citations] == ["E1", "E2"]


def test_explicit_post_failure_evidence_can_support_post_failure_claim() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_answer(
            session,
            evidence_texts={
                "segment-1": "SKU A-100 設備發生故障時，核准保固期間為十一個月。",
            },
        )
        workflow = FakeWorkflow(
            {
                "answer_text": "SKU A-100 設備發生故障時，核准保固期間為十一個月。[E1]",
                "used_evidence_ids": ["E1"],
                "insufficient_evidence": False,
                "reviewed_evidence_ids": ["E1"],
                "conflicting_evidence_ids": [], "limited_evidence_ids": [],
            }
        )
        question = data["answer_request"].model_copy(
            update={"question": "設備故障後保固多久？請附資料來源。"}
        )

        result = RequestLocalAnswerService.answer(
            session,
            context=data["context"],
            request=question,
            retrieval=data["retrieval"],
            workflow=workflow,
        )

        assert result.status is AnswerStatus.ANSWERED
        assert result.content == "SKU A-100 設備發生故障時，核准保固期間為十一個月。[E1]"
        assert len(result.citations) == 1
        assert result.citations[0].document_version_id == data["version"].document_version_id
        assert result.citations[0].locator.page == 12


@pytest.mark.parametrize(
    ("race", "expected_status"),
    [(None, AnswerStatus.NO_SOURCE), ("acl", AnswerStatus.DENIED)],
)
def test_empty_supported_evidence_has_no_citation_after_permission_recheck(
    race: str | None,
    expected_status: AnswerStatus,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_answer(session)
        workflow = FakeWorkflow(
            {
                "answer_text": "模型自由文字不應成為企業答案。",
                "used_evidence_ids": [],
                "insufficient_evidence": True,
                "reviewed_evidence_ids": ["E1", "E2"],
                "conflicting_evidence_ids": [], "limited_evidence_ids": [],
            },
            on_run=(lambda: mutate(data, race)) if race is not None else None,
        )

        result = RequestLocalAnswerService.answer(
            session,
            context=data["context"],
            request=data["answer_request"],
            retrieval=data["retrieval"],
            workflow=workflow,
        )

        assert result.status is expected_status
        assert result.citations == ()
        assert "模型自由文字" not in result.content
        assert session.in_transaction() is False


def assert_no_transaction(session: Session) -> None:
    assert session.in_transaction() is False


def mutate(data: dict[str, object], race: str) -> None:
    with Session(ENGINE, expire_on_commit=False) as other:
        if race == "acl":
            row = other.get(KnowledgeAclEntry, data["acl"].acl_entry_id)
            row.status = "REVOKED"
            row.revoked_at = datetime.now(timezone.utc)
        elif race == "membership":
            row = other.get(TenantMembership, data["membership"].membership_id)
            row.membership_status = "DISABLED"
        elif race == "active_version":
            row = other.get(Document, data["document"].document_id)
            row.active_document_version_id = None
        elif race == "binding":
            row = other.get(KnowledgeRuntimeBinding, data["binding"].binding_id)
            row.status = "RETIRED"
        elif race == "mapping":
            row = other.get(KnowledgeRuntimeMapping, data["mapping"].mapping_id)
            row.status = "FAILED"
            row.last_error = "ANSWER:STALE"
        elif race == "source_auth":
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
        elif race == "segment":
            row = other.get(
                CitationEvidenceMapping,
                (data["mapping"].mapping_id, "segment-1"),
            )
            other.delete(row)
        elif race == "locator":
            row = other.get(
                CitationEvidenceMapping,
                (data["mapping"].mapping_id, "segment-1"),
            )
            row.locator_json = {"kind": "pdf", "page": 99}
        elif race == "invalid_locator":
            row = other.get(
                CitationEvidenceMapping,
                (data["mapping"].mapping_id, "segment-1"),
            )
            row.locator_json = {"kind": "unknown"}
        elif race == "hash":
            row = other.get(
                CitationEvidenceMapping,
                (data["mapping"].mapping_id, "segment-1"),
            )
            row.content_hash = "b" * 64
        elif race == "target":
            row = other.get(KnowledgeBase, data["base"].knowledge_base_id)
            row.status = "ARCHIVED"
        else:
            raise AssertionError(f"unsupported race: {race}")
        other.commit()


@pytest.mark.parametrize(
    ("race", "expected_status"),
    [
        ("acl", AnswerStatus.DENIED),
        ("membership", AnswerStatus.DENIED),
        ("active_version", AnswerStatus.UNVERIFIED),
        ("binding", AnswerStatus.UNVERIFIED),
        ("mapping", AnswerStatus.UNVERIFIED),
        ("segment", AnswerStatus.UNVERIFIED),
        ("locator", AnswerStatus.UNVERIFIED),
        ("invalid_locator", AnswerStatus.UNVERIFIED),
        ("hash", AnswerStatus.UNVERIFIED),
    ],
)
def test_product_and_evidence_races_fail_closed_after_model_io(
    race: str,
    expected_status: AnswerStatus,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_answer(session)
        workflow = FakeWorkflow(
            valid_output(),
            on_run=lambda: mutate(data, race),
        )

        result = RequestLocalAnswerService.answer(
            session,
            context=data["context"],
            request=data["answer_request"],
            retrieval=data["retrieval"],
            workflow=workflow,
        )

        assert result.status is expected_status
        assert result.citations == ()
        assert result.content in {
            "你沒有權限存取此知識庫。",
            "資料狀態已變更，請重新提問。",
        }
        assert session.in_transaction() is False


def test_google_drive_auth_loss_during_model_io_returns_unverified_without_citations() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_answer(session, with_google_drive_source=True)
        workflow = FakeWorkflow(
            valid_output(),
            on_run=lambda: mutate(data, "source_auth"),
        )

        result = RequestLocalAnswerService.answer(
            session,
            context=data["context"],
            request=data["answer_request"],
            retrieval=data["retrieval"],
            workflow=workflow,
        )

        assert result.status is AnswerStatus.UNVERIFIED
        assert result.citations == ()
        assert result.content == "資料狀態已變更，請重新提問。"
        assert session.in_transaction() is False


def test_target_removed_during_model_io_returns_bounded_not_found() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_answer(session)

        with pytest.raises(AnswerTargetNotFound) as captured:
            RequestLocalAnswerService.answer(
                session,
                context=data["context"],
                request=data["answer_request"],
                retrieval=data["retrieval"],
                workflow=FakeWorkflow(
                    valid_output(),
                    on_run=lambda: mutate(data, "target"),
                ),
            )

        assert "Knowledge answer target was not found." == str(captured.value)
        assert session.in_transaction() is False


def test_reviewed_unselected_evidence_drift_invalidates_answer() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_answer(session)

        def mutate_unselected() -> None:
            with Session(ENGINE, expire_on_commit=False) as other:
                row = other.get(
                    CitationEvidenceMapping,
                    (data["mapping"].mapping_id, "segment-2"),
                )
                row.content_hash = "c" * 64
                other.commit()

        result = RequestLocalAnswerService.answer(
            session,
            context=data["context"],
            request=data["answer_request"],
            retrieval=data["retrieval"],
            workflow=FakeWorkflow(
                valid_output(labels=["E1"]),
                on_run=mutate_unselected,
            ),
        )

        assert result.status is AnswerStatus.UNVERIFIED
        assert result.citations == ()


def test_service_rejects_caller_pending_writes_without_rollback() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_answer(session)
        pending = KnowledgeBase(
            tenant_id=data["tenant"].tenant_id,
            name="Pending caller write",
            status="ACTIVE",
        )
        session.add(pending)

        with pytest.raises(AnswerContractError) as captured:
            RequestLocalAnswerService.answer(
                session,
                context=data["context"],
                request=data["answer_request"],
                retrieval=data["retrieval"],
                workflow=FakeWorkflow(valid_output()),
            )

        assert captured.value.code is AnswerContractErrorCode.INVALID_REQUEST
        assert pending in session.new
