from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from unittest.mock import patch
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.answer_contract import (
    AnswerRequest,
    AnswerStatus,
    AnswerTargetNotFound,
    AnswerWorkflowOutput,
    AnswerWorkflowRequest,
    RequestLocalAnswerService,
    _citation,
)
from app.dify_answer_workflow import DifyAnswerWorkflowAdapter
from app.evidence_normalizer import PdfLocator
from app.knowledge_permission_scope import KnowledgeScopeDecision
from app.retrieval_context import EvidenceContextItem, RetrievalContext
from app.secure_retrieval_service import SecureRetrievalResult


def request(**overrides: object) -> AnswerRequest:
    values: dict[str, object] = {
        "knowledge_base_id": uuid4(),
        "question": "保固多久？",
    }
    values.update(overrides)
    return AnswerRequest(**values)


def evidence_item(
    label: str = "E1",
    *,
    last_successful_sync_at: datetime | None = None,
) -> EvidenceContextItem:
    text = "SKU A-100 的保固期限為三年。"
    return EvidenceContextItem(
        label=label,
        runtime_mapping_id=uuid4(),
        runtime_segment_id=f"segment-{label}",
        content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        document_id=uuid4(),
        document_version_id=uuid4(),
        document_title="產品規格表.pdf",
        last_successful_sync_at=last_successful_sync_at,
        locator=PdfLocator(page=12),
        text=text,
    )


def retrieval(
    decision: KnowledgeScopeDecision,
    *items: EvidenceContextItem,
) -> SecureRetrievalResult:
    return SecureRetrievalResult(
        decision=decision,
        context=RetrievalContext(
            items=tuple(items),
            formatted_context="\n\n".join(
                f"[{item.label}]\n內容：..." for item in items
            ),
        ),
    )


class FakeWorkflow:
    def __init__(self, output: object = None, failure: Exception | None = None) -> None:
        self.output = output
        self.failure = failure
        self.requests: list[AnswerWorkflowRequest] = []

    def run(self, workflow_request: AnswerWorkflowRequest) -> object:
        self.requests.append(workflow_request)
        if self.failure is not None:
            raise self.failure
        return self.output


class StaticDifyTransport:
    def __init__(self, response: dict[str, object]) -> None:
        self.response = response

    def request(self, *args: object, **kwargs: object) -> dict[str, object]:
        return self.response


@pytest.mark.parametrize(
    "payload",
    [
        {
            "answer_text": "有效回答",
            "used_evidence_ids": ["E1"],
            "insufficient_evidence": "false",
        },
        {
            "answer_text": "有效回答",
            "used_evidence_ids": [],
            "insufficient_evidence": False,
        },
        {
            "answer_text": "有效回答",
            "used_evidence_ids": ["E1", "E1"],
            "insufficient_evidence": False,
        },
        {
            "answer_text": "有效回答",
            "used_evidence_ids": ["e1"],
            "insufficient_evidence": False,
        },
        {
            "answer_text": " ",
            "used_evidence_ids": ["E1"],
            "insufficient_evidence": False,
        },
        {
            "answer_text": "有效回答",
            "used_evidence_ids": ["E1"],
            "insufficient_evidence": False,
            "answer_status": "ANSWERED",
        },
    ],
)
def test_workflow_output_is_strict_and_fail_closed(payload: object) -> None:
    with pytest.raises(ValidationError):
        AnswerWorkflowOutput.model_validate({
            "reviewed_evidence_ids": ["E1"],
            "conflicting_evidence_ids": [], "limited_evidence_ids": [],
            **payload,
        })


def test_workflow_output_accepts_empty_labels_only_for_insufficient_evidence() -> None:
    output = AnswerWorkflowOutput.model_validate(
        {
            "answer_text": "沒有足夠的資料回答。",
            "used_evidence_ids": [],
            "insufficient_evidence": True,
            "reviewed_evidence_ids": ["E1"],
            "conflicting_evidence_ids": [], "limited_evidence_ids": [],
        }
    )

    assert output.used_evidence_ids == ()
    assert output.insufficient_evidence is True


def test_workflow_request_is_bounded_and_forbids_internal_fields() -> None:
    with pytest.raises(ValidationError):
        AnswerWorkflowRequest(
            question="Q" * 2001,
            evidence_context="[E1] evidence",
            authorized_evidence_labels=("E1",),
        )
    with pytest.raises(ValidationError):
        AnswerWorkflowRequest(
            question="question",
            evidence_context="[E1] evidence",
            authorized_evidence_labels=("E1",),
            runtime_mapping_id=uuid4(),
        )


@pytest.mark.parametrize("labels", [(), ("E1", "E1"), ("E2", "E1"), ("E9",)])
def test_workflow_request_rejects_noncanonical_internal_labels(labels: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError):
        AnswerWorkflowRequest(
            question="合成問題", evidence_context="[E1] 合成內容",
            authorized_evidence_labels=labels,
        )

    with pytest.raises(ValidationError):
        AnswerWorkflowRequest(question="合成問題", evidence_context="[E1] 合成內容")


@pytest.mark.parametrize(
    ("outputs", "expected_status"),
    [
        (
            {
                "answer_text": "有效回答",
                "used_evidence_ids": ["E1"],
                "insufficient_evidence": False,
                "answer_status": "ANSWERED",
            },
            AnswerStatus.UNVERIFIED,
        ),
        (
            {
                "answer_text": "目前沒有足夠證據。",
                "used_evidence_ids": [],
                "insufficient_evidence": False,
                "raw_model_output": (
                    '```json\n{"answer_text":"目前沒有足夠證據。",'
                    '"used_evidence_ids":[],"insufficient_evidence":false}\n```'
                ),
            },
            AnswerStatus.UNVERIFIED,
        ),
        (
            {
                "answer_text": "有效回答",
                "used_evidence_ids": ["E1"],
                "insufficient_evidence": False,
                "raw_model_output": "not JSON",
            },
            AnswerStatus.UNVERIFIED,
        ),
        (None, AnswerStatus.TOOL_FAILED),
    ],
)
def test_dify_outer_failure_and_structured_output_failure_stay_distinct(
    outputs: dict[str, object] | None,
    expected_status: AnswerStatus,
) -> None:
    response: dict[str, object] = {
        "task_id": "task-1",
        "workflow_run_id": "run-1",
        "data": {
            "id": "run-1",
            "workflow_id": "workflow-1",
            "status": "succeeded",
            "outputs": outputs,
        },
    }
    workflow = DifyAnswerWorkflowAdapter(
        StaticDifyTransport(response),
        workflow_id="workflow-1",
    )

    with Session() as session:
        result = RequestLocalAnswerService.answer(
            session,
            context=None,  # type: ignore[arg-type]
            request=request(),
            retrieval=retrieval(KnowledgeScopeDecision.AUTHORIZED, evidence_item()),
            workflow=workflow,
        )

    assert result.status is expected_status
    assert result.citations == ()


@pytest.mark.parametrize(
    ("decision", "expected_status", "expected_content"),
    [
        (
            KnowledgeScopeDecision.DENIED,
            AnswerStatus.DENIED,
            "你沒有權限存取此知識庫。",
        ),
        (
            KnowledgeScopeDecision.AUTHORIZED,
            AnswerStatus.NO_SOURCE,
            "目前找不到可用的企業資料來回答這個問題。",
        ),
    ],
)
def test_early_decisions_do_not_call_workflow(
    decision: KnowledgeScopeDecision,
    expected_status: AnswerStatus,
    expected_content: str,
) -> None:
    workflow = FakeWorkflow(failure=AssertionError("must not run"))

    with Session() as session:
        result = RequestLocalAnswerService.answer(
            session,
            context=None,  # type: ignore[arg-type]
            request=request(),
            retrieval=retrieval(decision),
            workflow=workflow,
        )

    assert result.status is expected_status
    assert result.content == expected_content
    assert result.citations == ()
    assert workflow.requests == []


def test_not_found_is_bounded_and_does_not_call_workflow() -> None:
    workflow = FakeWorkflow(failure=AssertionError("must not run"))

    with Session() as session, pytest.raises(AnswerTargetNotFound) as captured:
        RequestLocalAnswerService.answer(
            session,
            context=None,  # type: ignore[arg-type]
            request=request(question="private question"),
            retrieval=retrieval(KnowledgeScopeDecision.NOT_FOUND),
            workflow=workflow,
        )

    assert "private question" not in str(captured.value)
    assert workflow.requests == []


def test_workflow_failure_returns_bounded_tool_failed() -> None:
    item = evidence_item()
    workflow = FakeWorkflow(failure=RuntimeError("provider secret detail"))

    with Session() as session:
        result = RequestLocalAnswerService.answer(
            session,
            context=None,  # type: ignore[arg-type]
            request=request(),
            retrieval=retrieval(KnowledgeScopeDecision.AUTHORIZED, item),
            workflow=workflow,
        )

    assert result.status is AnswerStatus.TOOL_FAILED
    assert result.content == "知識回答服務暫時無法使用，請稍後再試。"
    assert "provider secret detail" not in result.content
    assert result.citations == ()
    assert workflow.requests[0].model_dump() == {
        "question": "保固多久？",
        "evidence_context": "[E1]\n內容：...",
        "authorized_evidence_labels": ("E1",),
        "conversation_context": None,
    }


def test_workflow_request_carries_canonical_retrieval_item_labels() -> None:
    first, second = evidence_item("E1"), evidence_item("E2")
    workflow = FakeWorkflow(failure=RuntimeError("synthetic stop before database recheck"))

    with Session() as session:
        result = RequestLocalAnswerService.answer(
            session,
            context=None,  # type: ignore[arg-type]
            request=request(conversation_context="合成既有對話"),
            retrieval=retrieval(KnowledgeScopeDecision.AUTHORIZED, first, second),
            workflow=workflow,
        )

    assert result.status is AnswerStatus.TOOL_FAILED
    assert len(workflow.requests) == 1
    assert workflow.requests[0].authorized_evidence_labels == ("E1", "E2")
    assert workflow.requests[0].question == "保固多久？"
    assert workflow.requests[0].conversation_context == "合成既有對話"


def test_answer_citation_preserves_last_successful_sync_timestamp() -> None:
    sync_timestamp = datetime(2026, 9, 4, 1, 2, 3, tzinfo=timezone.utc)
    item = evidence_item(last_successful_sync_at=sync_timestamp)

    citation = _citation(item)

    assert citation.last_successful_sync_at == sync_timestamp


@pytest.mark.parametrize(
    "output",
    [
        {"not": "structured"},
        {
            "answer_text": "我用了不存在的證據",
            "used_evidence_ids": ["E9"],
            "insufficient_evidence": False,
        },
        {
            "answer_text": "保固為三年。[E9]",
            "used_evidence_ids": ["E1"],
            "insufficient_evidence": False,
        },
    ],
)
def test_invalid_or_unknown_evidence_output_is_unverified(output: object) -> None:
    item = evidence_item()

    with Session() as session:
        result = RequestLocalAnswerService.answer(
            session,
            context=None,  # type: ignore[arg-type]
            request=request(),
            retrieval=retrieval(KnowledgeScopeDecision.AUTHORIZED, item),
            workflow=FakeWorkflow(output=output),
        )

    assert result.status is AnswerStatus.UNVERIFIED
    assert result.content == "目前無法驗證這個回答，請稍後重試。"
    assert result.citations == ()


@pytest.mark.parametrize(
    ("answer_text", "used", "limited", "insufficient", "rechecks"),
    [
        ("多處資料涉及期限。[E1][E2][E3][E4][E7]", ["E1", "E3", "E4", "E7"], ["E2"], True, False),
        ("多處資料涉及期限。[E1][E2][E3][E4][E7]", ["E1", "E2", "E3", "E4", "E7"], ["E2"], True, True),
        ("無法確認期限。[E11]", ["E1", "E3", "E4", "E7"], ["E2"], True, False),
        ("故障後期限仍有適用疑義。", ["E1", "E7"], ["E2"], True, True),
        ("已有支持資料。[E1]", ["E1", "E3", "E4", "E7"], ["E2"], True, True),
    ],
    ids=["missing-inline-used", "inline-used-limited-overlap", "unknown-inline", "limited-metadata", "extra-used-not-inline"],
)
def test_full_six_field_output_keeps_inline_guard_and_existing_decision_path(
    answer_text: str,
    used: list[str],
    limited: list[str],
    insufficient: bool,
    rechecks: bool,
) -> None:
    labels = tuple(f"E{number}" for number in range(1, 11))
    items = tuple(evidence_item(label) for label in labels)
    payload = {
        "answer_text": answer_text,
        "used_evidence_ids": used,
        "insufficient_evidence": insufficient,
        "reviewed_evidence_ids": list(labels),
        "conflicting_evidence_ids": ["E3", "E4"],
        "limited_evidence_ids": limited,
    }
    validated = AnswerWorkflowOutput.model_validate(payload)
    assert validated.reviewed_evidence_ids == labels
    sentinel = object()

    with Session() as session, patch.object(
        RequestLocalAnswerService, "_recheck_and_decide", return_value=sentinel,
    ) as recheck:
        result = RequestLocalAnswerService.answer(
            session,
            context=None,  # type: ignore[arg-type]
            request=request(),
            retrieval=retrieval(KnowledgeScopeDecision.AUTHORIZED, *items),
            workflow=FakeWorkflow(output=payload),
        )

    if not rechecks:
        assert result.status is AnswerStatus.UNVERIFIED
        assert result.citations == ()
        recheck.assert_not_called()
    else:
        assert result is sentinel
        recheck.assert_called_once()
        assert recheck.call_args.kwargs["output"] == validated
        assert recheck.call_args.kwargs["reviewed"] == items
        assert tuple(item.label for item in recheck.call_args.kwargs["selected"]) == tuple(
            dict.fromkeys((*used, "E3", "E4", *limited))
        )


def test_answer_request_normalizes_runtime_type_and_bounds_conversation() -> None:
    value = request(runtime_type="dify", conversation_context=" recent context ")

    assert value.runtime_type == "DIFY"
    assert value.conversation_context == "recent context"

    with pytest.raises(ValidationError):
        request(conversation_context="C" * 8001)
