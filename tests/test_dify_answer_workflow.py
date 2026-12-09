from __future__ import annotations

import json
from typing import Any

import pytest
from app.answer_contract import (
    AnswerWorkflowModelOutputInvalid,
    AnswerWorkflowOutput,
    AnswerWorkflowRequest,
)
from app.dify_answer_workflow import (
    AnswerWorkflowAdapterError,
    AnswerWorkflowAdapterErrorCode,
    DifyAnswerWorkflowAdapter,
)
from app.runtime_adapter import RuntimeAdapterError, RuntimeAdapterErrorCode


class RecordingTransport:
    def __init__(self, response: dict[str, Any] | Exception) -> None:
        self.response = response
        self.calls: list[dict[str, object]] = []

    def request(
        self,
        method: str,
        path: str,
        json_body: dict[str, object] | None = None,
        query: dict[str, str | int] | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "method": method,
                "path": path,
                "json_body": json_body,
                "query": query,
            }
        )
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def success_response(
    *,
    workflow_id: str = "workflow-1",
    run_id: str = "run-1",
    **output_overrides: object,
) -> dict[str, object]:
    outputs: dict[str, object] = {
        "answer_text": "保固三年。",
        "used_evidence_ids": ["E1"],
        "insufficient_evidence": False,
        "reviewed_evidence_ids": ["E1"],
        "conflicting_evidence_ids": [], "limited_evidence_ids": [],
    }
    outputs.update(output_overrides)
    return {
        "task_id": "task-1",
        "workflow_run_id": run_id,
        "data": {
            "id": run_id,
            "workflow_id": workflow_id,
            "status": "succeeded",
            "outputs": outputs,
            "error": None,
            "elapsed_time": 1.2,
            "total_tokens": 10,
            "total_steps": 2,
            "created_at": 1,
            "finished_at": 2,
        },
    }


def request(conversation_context: str | None = None) -> AnswerWorkflowRequest:
    return AnswerWorkflowRequest(
        question="保固多久？",
        evidence_context="[E1]\n內容：保固三年。",
        authorized_evidence_labels=("E1",),
        conversation_context=conversation_context,
    )


def test_run_uses_exact_published_workflow_and_blocking_request() -> None:
    transport = RecordingTransport(success_response(workflow_id="workflow/版本 1"))
    adapter = DifyAnswerWorkflowAdapter(
        transport,
        workflow_id=" workflow/版本 1 ",
    )

    output = adapter.run(request("前一輪詢問型號。"))

    assert output == {
        "answer_text": "保固三年。",
        "used_evidence_ids": ["E1"],
        "insufficient_evidence": False,
        "reviewed_evidence_ids": ["E1"],
        "conflicting_evidence_ids": [], "limited_evidence_ids": [],
    }
    assert transport.calls == [
        {
            "method": "POST",
            "path": "/v1/workflows/workflow%2F%E7%89%88%E6%9C%AC%201/run",
            "json_body": {
                "inputs": {
                    "question": "保固多久？",
                    "evidence_context": "[E1]\n內容：保固三年。",
                    "authorized_evidence_labels": {"labels": ["E1"]},
                    "conversation_context": "前一輪詢問型號。",
                },
                "response_mode": "blocking",
                "user": "aibox-backend",
            },
            "query": None,
        }
    ]


def test_optional_conversation_context_is_omitted_and_extra_output_is_preserved() -> (
    None
):
    transport = RecordingTransport(success_response(answer_status="ANSWERED"))
    adapter = DifyAnswerWorkflowAdapter(transport, workflow_id="workflow-1")

    output = adapter.run(request())

    inputs = transport.calls[0]["json_body"]["inputs"]  # type: ignore[index]
    assert "conversation_context" not in inputs
    assert output["answer_status"] == "ANSWERED"


@pytest.mark.parametrize(
    ("runtime_value", "expected"),
    [("false", False), ("true", True)],
)
def test_dify_boolean_string_output_is_normalized_at_adapter_boundary(
    runtime_value: str,
    expected: bool,
) -> None:
    adapter = DifyAnswerWorkflowAdapter(
        RecordingTransport(success_response(insufficient_evidence=runtime_value)),
        workflow_id="workflow-1",
    )

    output = adapter.run(request())

    assert output["insufficient_evidence"] is expected


@pytest.mark.parametrize(
    ("runtime_value", "expected"),
    [("false", False), ("true", True)],
)
def test_dify_boolean_string_in_raw_and_structured_output_agrees_after_normalization(
    runtime_value: str,
    expected: bool,
) -> None:
    raw_output = json.dumps(
        {
            "answer_text": "保固三年。",
            "used_evidence_ids": ["E1"],
            "insufficient_evidence": runtime_value,
            "reviewed_evidence_ids": ["E1"],
            "conflicting_evidence_ids": [], "limited_evidence_ids": [],
        },
        ensure_ascii=False,
    )
    adapter = DifyAnswerWorkflowAdapter(
        RecordingTransport(
            success_response(
                insufficient_evidence=runtime_value,
                raw_model_output=raw_output,
            )
        ),
        workflow_id="workflow-1",
    )

    output = adapter.run(request())

    assert output == {
        "answer_text": "保固三年。",
        "used_evidence_ids": ["E1"],
        "insufficient_evidence": expected,
        "reviewed_evidence_ids": ["E1"],
        "conflicting_evidence_ids": [], "limited_evidence_ids": [],
    }


@pytest.mark.parametrize("raw_flag", ["False", "TRUE", " false ", "0", 0, None])
def test_noncanonical_raw_boolean_remains_invalid(raw_flag: object) -> None:
    raw_output = json.dumps(
        {
            "answer_text": "保固三年。",
            "used_evidence_ids": ["E1"],
            "insufficient_evidence": raw_flag,
            "reviewed_evidence_ids": ["E1"],
            "conflicting_evidence_ids": [], "limited_evidence_ids": [],
        },
        ensure_ascii=False,
    )
    adapter = DifyAnswerWorkflowAdapter(
        RecordingTransport(
            success_response(
                insufficient_evidence="false",
                raw_model_output=raw_output,
            )
        ),
        workflow_id="workflow-1",
    )

    with pytest.raises(AnswerWorkflowModelOutputInvalid):
        adapter.run(request())


def test_canonical_raw_boolean_must_still_match_structured_output() -> None:
    raw_output = json.dumps(
        {
            "answer_text": "保固三年。",
            "used_evidence_ids": ["E1"],
            "insufficient_evidence": "true",
            "reviewed_evidence_ids": ["E1"],
            "conflicting_evidence_ids": [], "limited_evidence_ids": [],
        },
        ensure_ascii=False,
    )
    adapter = DifyAnswerWorkflowAdapter(
        RecordingTransport(
            success_response(
                insufficient_evidence="false",
                raw_model_output=raw_output,
            )
        ),
        workflow_id="workflow-1",
    )

    with pytest.raises(AnswerWorkflowAdapterError) as exc_info:
        adapter.run(request())

    assert exc_info.value.code is AnswerWorkflowAdapterErrorCode.INVALID_RESPONSE


def test_raw_model_answer_recovers_full_text_when_dify_structured_output_is_split() -> None:
    full_answer = (
        "兩份授權資料對保固期限有不同記載。"
        "PDF 記為十一個月，DOCX 記為三年，須向相關單位確認。"
    )
    raw_output = json.dumps(
        {
            "answer_text": full_answer,
            "used_evidence_ids": ["E1", "E2"],
            "insufficient_evidence": False,
            "reviewed_evidence_ids": ["E1", "E2"],
            "conflicting_evidence_ids": [], "limited_evidence_ids": [],
        },
        ensure_ascii=False,
    )
    adapter = DifyAnswerWorkflowAdapter(
        RecordingTransport(
            success_response(
                answer_text="兩份授權資料對保固期限有不同記載。",
                used_evidence_ids=["E1", "E2"],
                reviewed_evidence_ids=["E1", "E2"],
                raw_model_output=f"```json\n{raw_output}\n```",
            )
        ),
        workflow_id="workflow-1",
    )

    output = adapter.run(request())

    assert output == {
        "answer_text": full_answer,
        "used_evidence_ids": ["E1", "E2"],
        "insufficient_evidence": False,
        "reviewed_evidence_ids": ["E1", "E2"],
        "conflicting_evidence_ids": [], "limited_evidence_ids": [],
    }


@pytest.mark.parametrize(
    "raw_model_output",
    [
        "not JSON",
        # Dify 1.17.0 can repair this into structured_output even though
        # the model's raw answer_text was not a valid JSON string.
        '{"answer_text":保固三年。,"used_evidence_ids":["E1"],"insufficient_evidence":false}',
        (
            '{"answer_text":"保固三年。","used_evidence_ids":["E1"],'
            '"insufficient_evidence":false,"unexpected":"x"}'
        ),
        None,
    ],
)
def test_present_but_invalid_raw_model_output_is_rejected(
    raw_model_output: object,
) -> None:
    adapter = DifyAnswerWorkflowAdapter(
        RecordingTransport(success_response(raw_model_output=raw_model_output)),
        workflow_id="workflow-1",
    )

    with pytest.raises(AnswerWorkflowModelOutputInvalid) as exc_info:
        adapter.run(request())

    assert "raw_model_output" not in str(exc_info.value)


@pytest.mark.parametrize(
    "structured_overrides",
    [
        {"used_evidence_ids": ["E2"]},
        {"insufficient_evidence": True},
    ],
)
def test_raw_model_output_must_agree_on_evidence_and_insufficiency(
    structured_overrides: dict[str, object],
) -> None:
    raw_output = json.dumps(
        {
            "answer_text": "保固三年。",
            "used_evidence_ids": ["E1"],
            "insufficient_evidence": False,
            "reviewed_evidence_ids": ["E1"],
            "conflicting_evidence_ids": [], "limited_evidence_ids": [],
        },
        ensure_ascii=False,
    )
    adapter = DifyAnswerWorkflowAdapter(
        RecordingTransport(
            success_response(
                raw_model_output=raw_output,
                **structured_overrides,
            )
        ),
        workflow_id="workflow-1",
    )

    with pytest.raises(AnswerWorkflowAdapterError) as exc_info:
        adapter.run(request())

    assert exc_info.value.code is AnswerWorkflowAdapterErrorCode.INVALID_RESPONSE


def test_noncanonical_dify_boolean_string_is_not_coerced() -> None:
    adapter = DifyAnswerWorkflowAdapter(
        RecordingTransport(success_response(insufficient_evidence="False")),
        workflow_id="workflow-1",
    )

    output = adapter.run(request())

    assert output["insufficient_evidence"] == "False"


@pytest.mark.parametrize(
    "status",
    ["failed", "partial-succeeded", "paused", "stopped", "running"],
)
def test_non_success_terminal_or_nonterminal_status_is_rejected_without_retry(
    status: str,
) -> None:
    response = success_response()
    response["data"]["status"] = status  # type: ignore[index]
    transport = RecordingTransport(response)
    adapter = DifyAnswerWorkflowAdapter(transport, workflow_id="workflow-1")

    with pytest.raises(AnswerWorkflowAdapterError) as exc_info:
        adapter.run(request())

    assert exc_info.value.code is AnswerWorkflowAdapterErrorCode.REJECTED
    assert len(transport.calls) == 1


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"task_id": "", "workflow_run_id": "run", "data": {}},
        {"task_id": "task", "workflow_run_id": "", "data": {}},
        {"task_id": "task", "workflow_run_id": "run", "data": []},
        {
            "task_id": "task",
            "workflow_run_id": "run",
            "data": {"status": "succeeded", "outputs": []},
        },
    ],
)
def test_malformed_outer_envelope_is_invalid_response(
    response: dict[str, object],
) -> None:
    adapter = DifyAnswerWorkflowAdapter(
        RecordingTransport(response),
        workflow_id="workflow-1",
    )

    with pytest.raises(AnswerWorkflowAdapterError) as exc_info:
        adapter.run(request())

    assert exc_info.value.code is AnswerWorkflowAdapterErrorCode.INVALID_RESPONSE


@pytest.mark.parametrize("mismatch", ["workflow", "run"])
def test_response_must_match_requested_workflow_and_run_identity(mismatch: str) -> None:
    response = success_response()
    if mismatch == "workflow":
        response["data"]["workflow_id"] = "workflow-other"  # type: ignore[index]
    else:
        response["data"]["id"] = "run-other"  # type: ignore[index]
    adapter = DifyAnswerWorkflowAdapter(
        RecordingTransport(response),
        workflow_id="workflow-1",
    )

    with pytest.raises(AnswerWorkflowAdapterError) as exc_info:
        adapter.run(request())

    assert exc_info.value.code is AnswerWorkflowAdapterErrorCode.INVALID_RESPONSE


def test_transport_failure_is_neutral_and_not_retried() -> None:
    transport = RecordingTransport(
        RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE)
    )
    adapter = DifyAnswerWorkflowAdapter(transport, workflow_id="workflow-1")

    with pytest.raises(AnswerWorkflowAdapterError) as exc_info:
        adapter.run(request())

    assert exc_info.value.code is AnswerWorkflowAdapterErrorCode.UNAVAILABLE
    assert exc_info.value.__cause__ is None
    assert len(transport.calls) == 1


def test_provisioning_probe_response_satisfies_product_output_contract() -> None:
    adapter = DifyAnswerWorkflowAdapter(
        RecordingTransport(success_response()),
        workflow_id="workflow-1",
    )

    output = AnswerWorkflowOutput.model_validate(
        adapter.run(
            AnswerWorkflowRequest(
                question="測試證據的保固多久？",
                evidence_context="[E1]\n內容：測試證據說明保固三年。",
                authorized_evidence_labels=("E1",),
            )
        )
    )

    assert output.answer_text == "保固三年。"
    assert output.used_evidence_ids == ("E1",)
    assert output.insufficient_evidence is False


def test_dify_no_answer_response_keeps_empty_labels_and_strict_boolean() -> None:
    raw_output = json.dumps(
        {
            "answer_text": "沒有足夠證據。",
            "used_evidence_ids": [],
            "insufficient_evidence": True,
            "reviewed_evidence_ids": ["E1"],
            "conflicting_evidence_ids": [], "limited_evidence_ids": [],
        },
        ensure_ascii=False,
    )
    adapter = DifyAnswerWorkflowAdapter(
        RecordingTransport(
            success_response(
                answer_text="沒有足夠證據。",
                used_evidence_ids=[],
                insufficient_evidence="true",
                raw_model_output=raw_output,
            )
        ),
        workflow_id="workflow-1",
    )

    output = AnswerWorkflowOutput.model_validate(adapter.run(request()))

    assert output.used_evidence_ids == ()
    assert output.insufficient_evidence is True
