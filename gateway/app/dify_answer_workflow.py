from __future__ import annotations

import json
from collections.abc import Mapping
from enum import StrEnum
from typing import Any
from urllib.parse import quote

from pydantic import ValidationError

from app.answer_contract import (
    AnswerWorkflowModelOutputInvalid,
    AnswerWorkflowOutput,
    AnswerWorkflowRequest,
)
from app.dify_runtime_adapter import JsonTransport
from app.runtime_adapter import RuntimeAdapterError, RuntimeAdapterErrorCode


class AnswerWorkflowAdapterErrorCode(StrEnum):
    CONFIGURATION = "CONFIGURATION"
    UNAVAILABLE = "UNAVAILABLE"
    REJECTED = "REJECTED"
    INVALID_RESPONSE = "INVALID_RESPONSE"


_ERROR_MESSAGES = {
    AnswerWorkflowAdapterErrorCode.CONFIGURATION: "Answer workflow configuration is invalid.",
    AnswerWorkflowAdapterErrorCode.UNAVAILABLE: "Answer workflow is unavailable.",
    AnswerWorkflowAdapterErrorCode.REJECTED: "Answer workflow rejected the request.",
    AnswerWorkflowAdapterErrorCode.INVALID_RESPONSE: "Answer workflow returned an invalid response.",
}


class AnswerWorkflowAdapterError(RuntimeError):
    def __init__(self, code: AnswerWorkflowAdapterErrorCode) -> None:
        self.code = code
        super().__init__(_ERROR_MESSAGES[code])


def _normalized_identifier(value: object, *, maximum_length: int) -> str:
    if not isinstance(value, str):
        raise AnswerWorkflowAdapterError(AnswerWorkflowAdapterErrorCode.CONFIGURATION)
    normalized = value.strip()
    if (
        not normalized
        or len(normalized) > maximum_length
        or any(ord(character) < 32 or ord(character) == 127 for character in normalized)
    ):
        raise AnswerWorkflowAdapterError(AnswerWorkflowAdapterErrorCode.CONFIGURATION)
    return normalized


def _required_response_identifier(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AnswerWorkflowAdapterError(
            AnswerWorkflowAdapterErrorCode.INVALID_RESPONSE
        )
    return value.strip()


def _parse_raw_model_output(value: object) -> AnswerWorkflowOutput:
    if not isinstance(value, str):
        raise AnswerWorkflowModelOutputInvalid()
    raw = value.strip()
    if raw.startswith("```json\n") and raw.endswith("\n```"):
        raw = raw[len("```json\n") : -len("\n```")]
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            insufficient_evidence = parsed.get("insufficient_evidence")
            if insufficient_evidence == "false":
                parsed["insufficient_evidence"] = False
            elif insufficient_evidence == "true":
                parsed["insufficient_evidence"] = True
        return AnswerWorkflowOutput.model_validate(parsed)
    except (json.JSONDecodeError, ValidationError, TypeError, ValueError):
        raise AnswerWorkflowModelOutputInvalid() from None


class DifyAnswerWorkflowAdapter:
    _RUNTIME_USER = "aibox-backend"

    def __init__(self, transport: JsonTransport, *, workflow_id: str) -> None:
        self._transport = transport
        self._workflow_id = _normalized_identifier(
            workflow_id,
            maximum_length=255,
        )

    @staticmethod
    def _transport_error_code(
        code: RuntimeAdapterErrorCode,
    ) -> AnswerWorkflowAdapterErrorCode:
        if code is RuntimeAdapterErrorCode.CONFIGURATION:
            return AnswerWorkflowAdapterErrorCode.CONFIGURATION
        if code is RuntimeAdapterErrorCode.INVALID_RESPONSE:
            return AnswerWorkflowAdapterErrorCode.INVALID_RESPONSE
        return AnswerWorkflowAdapterErrorCode.UNAVAILABLE

    def run(self, request: AnswerWorkflowRequest) -> dict[str, Any]:
        if not isinstance(request, AnswerWorkflowRequest):
            raise AnswerWorkflowAdapterError(
                AnswerWorkflowAdapterErrorCode.CONFIGURATION
            )

        inputs: dict[str, object] = {
            "question": request.question,
            "evidence_context": request.evidence_context,
            "authorized_evidence_labels": {"labels": list(request.authorized_evidence_labels)},
        }
        if request.conversation_context is not None:
            inputs["conversation_context"] = request.conversation_context

        try:
            response = self._transport.request(
                "POST",
                f"/v1/workflows/{quote(self._workflow_id, safe='')}/run",
                {
                    "inputs": inputs,
                    "response_mode": "blocking",
                    "user": self._RUNTIME_USER,
                },
            )
        except RuntimeAdapterError as exc:
            raise AnswerWorkflowAdapterError(
                self._transport_error_code(exc.code)
            ) from None
        except Exception:  # noqa: BLE001 - transport protocol is an untrusted boundary
            raise AnswerWorkflowAdapterError(
                AnswerWorkflowAdapterErrorCode.UNAVAILABLE
            ) from None

        if not isinstance(response, Mapping):
            raise AnswerWorkflowAdapterError(
                AnswerWorkflowAdapterErrorCode.INVALID_RESPONSE
            )
        _required_response_identifier(response.get("task_id"))
        workflow_run_id = _required_response_identifier(response.get("workflow_run_id"))

        data = response.get("data")
        if not isinstance(data, Mapping):
            raise AnswerWorkflowAdapterError(
                AnswerWorkflowAdapterErrorCode.INVALID_RESPONSE
            )
        if (
            _required_response_identifier(data.get("id")) != workflow_run_id
            or _required_response_identifier(data.get("workflow_id"))
            != self._workflow_id
        ):
            raise AnswerWorkflowAdapterError(
                AnswerWorkflowAdapterErrorCode.INVALID_RESPONSE
            )
        status = data.get("status")
        if not isinstance(status, str):
            raise AnswerWorkflowAdapterError(
                AnswerWorkflowAdapterErrorCode.INVALID_RESPONSE
            )
        if status != "succeeded":
            raise AnswerWorkflowAdapterError(AnswerWorkflowAdapterErrorCode.REJECTED)

        outputs = data.get("outputs")
        if not isinstance(outputs, Mapping) or not all(
            isinstance(key, str) for key in outputs
        ):
            raise AnswerWorkflowAdapterError(
                AnswerWorkflowAdapterErrorCode.INVALID_RESPONSE
            )
        normalized_outputs = dict(outputs)
        insufficient_evidence = normalized_outputs.get("insufficient_evidence")
        if insufficient_evidence == "false":
            normalized_outputs["insufficient_evidence"] = False
        elif insufficient_evidence == "true":
            normalized_outputs["insufficient_evidence"] = True
        if "raw_model_output" in normalized_outputs:
            raw_output = _parse_raw_model_output(
                normalized_outputs.pop("raw_model_output")
            )
            if (
                normalized_outputs.get("used_evidence_ids")
                != list(raw_output.used_evidence_ids)
                or normalized_outputs.get("insufficient_evidence")
                is not raw_output.insufficient_evidence
                or any(
                    normalized_outputs.get(field) != list(getattr(raw_output, field))
                    for field in (
                        "reviewed_evidence_ids",
                        "conflicting_evidence_ids",
                        "limited_evidence_ids",
                    )
                )
            ):
                raise AnswerWorkflowAdapterError(
                    AnswerWorkflowAdapterErrorCode.INVALID_RESPONSE
                )
            normalized_outputs.update(raw_output.model_dump(mode="json"))
        return normalized_outputs
