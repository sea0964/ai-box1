from __future__ import annotations

import pytest
import json
from pydantic import ValidationError

from app.answer_contract import AnswerWorkflowOutput
from app.answer_contract import AnswerWorkflowRequest
from app.dify_answer_workflow import DifyAnswerWorkflowAdapter, AnswerWorkflowAdapterError


def review_output(**changes: object) -> dict[str, object]:
    return {
        "answer_text": "可在七日內辦理退貨。[E1]",
        "used_evidence_ids": ["E1"],
        "insufficient_evidence": False,
        "reviewed_evidence_ids": ["E1", "E2"],
        "conflicting_evidence_ids": [],
        "limited_evidence_ids": [],
        **changes,
    }


def test_v2_accepts_complete_review_without_quote_only() -> None:
    output = AnswerWorkflowOutput.model_validate(review_output())
    assert output.reviewed_evidence_ids == ("E1", "E2")
    assert output.answer_text == "可在七日內辦理退貨。[E1]"


@pytest.mark.parametrize("field", [
    "reviewed_evidence_ids", "conflicting_evidence_ids", "limited_evidence_ids",
])
def test_v2_review_fields_are_mandatory(field: str) -> None:
    payload = review_output()
    del payload[field]
    with pytest.raises(ValidationError):
        AnswerWorkflowOutput.model_validate(payload)


def test_legacy_output_does_not_synthesize_review() -> None:
    with pytest.raises(ValidationError):
        AnswerWorkflowOutput.model_validate({
            "answer_text": "回答", "used_evidence_ids": ["E1"],
            "insufficient_evidence": False,
        })


@pytest.mark.parametrize("changes", [
    {"reviewed_evidence_ids": ["E1", "E1"]},
    {"reviewed_evidence_ids": []},
    {"reviewed_evidence_ids": ["e1"]},
    {"conflicting_evidence_ids": ["E2", "E2"]},
    {"limited_evidence_ids": ["E2", "E2"]},
    {"conflicting_evidence_ids": ["E3"]},
    {"limited_evidence_ids": ["E3"]},
    {"used_evidence_ids": ["E3"]},
])
def test_v2_review_is_unique_bounded_and_labels_are_subsets(changes: dict) -> None:
    with pytest.raises(ValidationError) as captured:
        AnswerWorkflowOutput.model_validate(review_output(**changes))
    assert "extra_forbidden" not in str(captured.value)


@pytest.mark.parametrize("field", ["conflicting_evidence_ids", "limited_evidence_ids"])
def test_v2_keeps_adverse_review_even_when_runtime_claims_sufficiency(field: str) -> None:
    output = AnswerWorkflowOutput.model_validate(review_output(**{field: ["E2"]}))
    assert getattr(output, field) == ("E2",)
    assert output.insufficient_evidence is False


@pytest.mark.parametrize("field", ["conflicting_evidence_ids", "limited_evidence_ids"])
def test_v2_allows_empty_used_when_adverse_review_is_present(field: str) -> None:
    output = AnswerWorkflowOutput.model_validate(review_output(
        used_evidence_ids=[], **{field: ["E2"]},
    ))
    assert output.used_evidence_ids == ()


def test_v2_rejects_empty_decision_relevant_sets_when_claiming_sufficiency() -> None:
    with pytest.raises(ValidationError, match="empty decision-relevant"):
        AnswerWorkflowOutput.model_validate(review_output(used_evidence_ids=[]))


class WorkflowResponse:
    def __init__(self, outputs: dict[str, object]):
        self.outputs = outputs

    def request(self, *args: object, **kwargs: object) -> dict:
        return {"task_id": "task-1", "workflow_run_id": "run-1", "data": {
            "id": "run-1", "workflow_id": "workflow-1", "status": "succeeded",
            "outputs": self.outputs,
        }}


@pytest.mark.parametrize("field", [
    "reviewed_evidence_ids", "conflicting_evidence_ids", "limited_evidence_ids",
])
def test_adapter_rejects_raw_vs_structured_review_mismatch(field: str) -> None:
    outputs = review_output()
    raw = review_output(**{field: ["E1"]})
    outputs["raw_model_output"] = json.dumps(raw)
    adapter = DifyAnswerWorkflowAdapter(WorkflowResponse(outputs), workflow_id="workflow-1")
    with pytest.raises(AnswerWorkflowAdapterError):
        adapter.run(AnswerWorkflowRequest(question="退貨多久？", evidence_context="[E1] 期限 [E2] 文件", authorized_evidence_labels=("E1", "E2")))


def test_adapter_keeps_matching_review_output() -> None:
    outputs = review_output()
    outputs["raw_model_output"] = json.dumps(review_output())
    adapter = DifyAnswerWorkflowAdapter(WorkflowResponse(outputs), workflow_id="workflow-1")
    result = adapter.run(AnswerWorkflowRequest(question="退貨多久？", evidence_context="[E1] 期限 [E2] 文件", authorized_evidence_labels=("E1", "E2")))
    assert result == review_output()
