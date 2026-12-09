from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Protocol
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy import and_, select, tuple_
from sqlalchemy.orm import Session

from app.context_services import AIBoxIdentityContext
from app.evidence_normalizer import EvidenceLocator
from app.knowledge_permission_scope import (
    KnowledgePermissionScopeService,
    KnowledgeScopeDecision,
)
from app.models import (
    CitationEvidenceMapping,
    Document,
    DocumentVersion,
    KnowledgeRuntimeMapping,
)
from app.retrieval_context import EvidenceContextItem
from app.secure_retrieval_service import SecureRetrievalResult

_LOCATOR_ADAPTER = TypeAdapter(EvidenceLocator)
_EVIDENCE_LABEL = Annotated[StrictStr, Field(pattern=r"^E[1-9][0-9]*$")]

_DENIED_CONTENT = "你沒有權限存取此知識庫。"
_NO_SOURCE_CONTENT = "目前找不到可用的企業資料來回答這個問題。"
_TOOL_FAILED_CONTENT = "知識回答服務暫時無法使用，請稍後再試。"
_UNVERIFIED_CONTENT = "目前無法驗證這個回答，請稍後重試。"
_STALE_CONTENT = "資料狀態已變更，請重新提問。"
_CONFLICT_CONTENT = "現有企業資料對這個問題有不同說法，暫時無法確認單一答案。"
_INSUFFICIENT_CONTENT = "現有企業資料不足以可靠確認這個問題的答案。"


class _AnswerModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=True,
    )


class AnswerRequest(_AnswerModel):
    knowledge_base_id: UUID
    question: StrictStr = Field(min_length=1, max_length=2000)
    conversation_context: StrictStr | None = Field(
        default=None,
        min_length=1,
        max_length=8000,
    )
    runtime_type: StrictStr = Field(default="DIFY", min_length=1, max_length=64)

    @field_validator("runtime_type")
    @classmethod
    def normalize_runtime_type(cls, value: str) -> str:
        return value.upper()


class AnswerWorkflowRequest(_AnswerModel):
    question: StrictStr = Field(min_length=1, max_length=2000)
    evidence_context: StrictStr = Field(min_length=1, max_length=32_000)
    authorized_evidence_labels: tuple[_EVIDENCE_LABEL, ...] = Field(min_length=1, max_length=20)
    conversation_context: StrictStr | None = Field(
        default=None,
        min_length=1,
        max_length=8000,
    )

    @field_validator("authorized_evidence_labels")
    @classmethod
    def labels_follow_canonical_context_order(cls, labels: tuple[str, ...]) -> tuple[str, ...]:
        if labels != tuple(f"E{index}" for index in range(1, len(labels) + 1)):
            raise ValueError("authorized evidence labels must follow canonical context order")
        return labels


class AnswerWorkflowOutput(_AnswerModel):
    answer_text: StrictStr = Field(min_length=1, max_length=20_000)
    used_evidence_ids: tuple[_EVIDENCE_LABEL, ...] = Field(
        min_length=0,
        max_length=20,
    )
    insufficient_evidence: StrictBool
    reviewed_evidence_ids: tuple[_EVIDENCE_LABEL, ...] = Field(min_length=1, max_length=20)
    conflicting_evidence_ids: tuple[_EVIDENCE_LABEL, ...] = Field(min_length=0, max_length=20)
    limited_evidence_ids: tuple[_EVIDENCE_LABEL, ...] = Field(min_length=0, max_length=20)

    @model_validator(mode="after")
    def evidence_ids_are_unique(self) -> AnswerWorkflowOutput:
        for labels in (
            self.used_evidence_ids, self.reviewed_evidence_ids,
            self.conflicting_evidence_ids, self.limited_evidence_ids,
        ):
            if len(set(labels)) != len(labels):
                raise ValueError("evidence ids must be unique")
        reviewed = set(self.reviewed_evidence_ids)
        if any(not set(labels).issubset(reviewed) for labels in (
            self.used_evidence_ids, self.conflicting_evidence_ids, self.limited_evidence_ids,
        )):
            raise ValueError("decision-relevant evidence ids must be reviewed")
        if not (
            self.used_evidence_ids or self.conflicting_evidence_ids
            or self.limited_evidence_ids or self.insufficient_evidence
        ):
            raise ValueError("empty decision-relevant evidence ids require insufficient evidence")
        return self


class AnswerWorkflow(Protocol):
    def run(self, request: AnswerWorkflowRequest) -> object: ...


class AnswerStatus(StrEnum):
    ANSWERED = "ANSWERED"
    PARTIAL = "PARTIAL"
    UNVERIFIED = "UNVERIFIED"
    NO_SOURCE = "NO_SOURCE"
    TOOL_FAILED = "TOOL_FAILED"
    DENIED = "DENIED"
    UNANSWERED = "UNANSWERED"


class AnswerCitation(_AnswerModel):
    label: _EVIDENCE_LABEL
    document_id: UUID
    document_version_id: UUID
    source_id: UUID | None = None
    document_title: StrictStr = Field(min_length=1, max_length=500)
    source_name: StrictStr | None = Field(default=None, min_length=1, max_length=200)
    source_version: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    freshness_status: StrictStr | None = Field(
        default=None, min_length=1, max_length=32
    )
    last_successful_sync_at: AwareDatetime | None = None
    locator: EvidenceLocator


class RequestLocalAnswerResult(_AnswerModel):
    status: AnswerStatus
    content: StrictStr = Field(min_length=1, max_length=20_000)
    citations: tuple[AnswerCitation, ...] = ()


class AnswerContractErrorCode(StrEnum):
    INVALID_REQUEST = "INVALID_REQUEST"


class AnswerContractError(RuntimeError):
    def __init__(self, code: AnswerContractErrorCode) -> None:
        self.code = code
        super().__init__("Answer contract request is invalid.")


class AnswerTargetNotFound(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Knowledge answer target was not found.")


class AnswerWorkflowModelOutputInvalid(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Answer workflow model output is invalid.")


def _result(
    status: AnswerStatus,
    content: str,
    citations: tuple[AnswerCitation, ...] = (),
) -> RequestLocalAnswerResult:
    return RequestLocalAnswerResult(
        status=status,
        content=content,
        citations=citations,
    )


def _unverified(*, stale: bool = False) -> RequestLocalAnswerResult:
    return _result(
        AnswerStatus.UNVERIFIED,
        _STALE_CONTENT if stale else _UNVERIFIED_CONTENT,
    )


def technical_failure_result() -> RequestLocalAnswerResult:
    return _result(AnswerStatus.TOOL_FAILED, _TOOL_FAILED_CONTENT)


def stale_unverified_result() -> RequestLocalAnswerResult:
    return _unverified(stale=True)


def _citation(item: EvidenceContextItem) -> AnswerCitation:
    return AnswerCitation(
        label=item.label,
        document_id=item.document_id,
        document_version_id=item.document_version_id,
        source_id=item.source_id,
        document_title=item.document_title,
        source_name=item.source_name,
        source_version=item.source_version,
        freshness_status=item.freshness_status,
        last_successful_sync_at=item.last_successful_sync_at,
        locator=item.locator,
    )


class RequestLocalAnswerService:
    @staticmethod
    def _close_and_result(
        db: Session,
        result: RequestLocalAnswerResult,
    ) -> RequestLocalAnswerResult:
        db.rollback()
        return result

    @classmethod
    def answer(
        cls,
        db: Session,
        *,
        context: AIBoxIdentityContext,
        request: AnswerRequest,
        retrieval: SecureRetrievalResult,
        workflow: AnswerWorkflow,
    ) -> RequestLocalAnswerResult:
        if db.new or db.dirty or db.deleted:
            raise AnswerContractError(AnswerContractErrorCode.INVALID_REQUEST)

        db.rollback()
        if retrieval.decision is KnowledgeScopeDecision.NOT_FOUND:
            raise AnswerTargetNotFound()
        if retrieval.decision is KnowledgeScopeDecision.DENIED:
            return _result(AnswerStatus.DENIED, _DENIED_CONTENT)
        if (
            retrieval.decision is not KnowledgeScopeDecision.AUTHORIZED
            or retrieval.context.is_empty
        ):
            return _result(AnswerStatus.NO_SOURCE, _NO_SOURCE_CONTENT)

        try:
            workflow_request = AnswerWorkflowRequest(
                question=request.question,
                evidence_context=retrieval.context.formatted_context,
                authorized_evidence_labels=tuple(item.label for item in retrieval.context.items),
                conversation_context=request.conversation_context,
            )
        except ValidationError:
            return _unverified()

        try:
            raw_output = workflow.run(workflow_request)
        except AnswerWorkflowModelOutputInvalid:
            return _unverified()
        except Exception:  # noqa: BLE001 - untrusted workflow boundary
            return technical_failure_result()

        try:
            output = AnswerWorkflowOutput.model_validate(raw_output)
        except (ValidationError, TypeError, ValueError):
            return _unverified()

        inline_labels = {
            match[1:-1] for match in re.findall(r"\[E[0-9]+\]", output.answer_text)
        }
        if not inline_labels.issubset(output.used_evidence_ids):
            return _unverified()

        items_by_label = {item.label: item for item in retrieval.context.items}
        if output.reviewed_evidence_ids != tuple(item.label for item in retrieval.context.items):
            return _unverified()
        selected_labels = tuple(dict.fromkeys((
            *output.used_evidence_ids,
            *output.conflicting_evidence_ids,
            *output.limited_evidence_ids,
        )))
        selected = tuple(items_by_label[label] for label in selected_labels)
        return cls._recheck_and_decide(
            db,
            context=context,
            request=request,
            output=output,
            selected=selected,
            reviewed=retrieval.context.items,
        )

    @classmethod
    def _recheck_and_decide(
        cls,
        db: Session,
        *,
        context: AIBoxIdentityContext,
        request: AnswerRequest,
        output: AnswerWorkflowOutput,
        selected: tuple[EvidenceContextItem, ...],
        reviewed: tuple[EvidenceContextItem, ...],
    ) -> RequestLocalAnswerResult:
        try:
            current_scope = KnowledgePermissionScopeService.resolve(
                db,
                context=context,
                runtime_type=request.runtime_type,
                knowledge_base_id=request.knowledge_base_id,
            )
            if current_scope.decision is KnowledgeScopeDecision.NOT_FOUND:
                db.rollback()
                raise AnswerTargetNotFound()
            if current_scope.decision is KnowledgeScopeDecision.DENIED:
                return cls._close_and_result(
                    db,
                    _result(AnswerStatus.DENIED, _DENIED_CONTENT),
                )
            if len(current_scope.targets) != 1:
                return cls._close_and_result(db, _unverified(stale=True))

            current_allowed = set(current_scope.targets[0].allowed_runtime_mapping_ids)
            if any(item.runtime_mapping_id not in current_allowed for item in reviewed):
                return cls._close_and_result(db, _unverified(stale=True))

            selected_keys = tuple(
                (item.runtime_mapping_id, item.runtime_segment_id) for item in reviewed
            )
            rows = tuple(
                db.execute(
                    select(
                        KnowledgeRuntimeMapping.mapping_id,
                        CitationEvidenceMapping.runtime_segment_id,
                        CitationEvidenceMapping.locator_json,
                        CitationEvidenceMapping.content_hash,
                        Document.document_id,
                        Document.source_id,
                        DocumentVersion.document_version_id,
                    )
                    .join(
                        Document,
                        and_(
                            Document.tenant_id == KnowledgeRuntimeMapping.tenant_id,
                            Document.knowledge_base_id
                            == KnowledgeRuntimeMapping.knowledge_base_id,
                            Document.document_id == KnowledgeRuntimeMapping.document_id,
                        ),
                    )
                    .join(
                        DocumentVersion,
                        and_(
                            DocumentVersion.document_id == Document.document_id,
                            DocumentVersion.document_version_id
                            == KnowledgeRuntimeMapping.document_version_id,
                        ),
                    )
                    .join(
                        CitationEvidenceMapping,
                        CitationEvidenceMapping.runtime_mapping_id
                        == KnowledgeRuntimeMapping.mapping_id,
                    )
                    .where(
                        KnowledgeRuntimeMapping.tenant_id == context.tenant.tenant_id,
                        KnowledgeRuntimeMapping.knowledge_base_id
                        == request.knowledge_base_id,
                        KnowledgeRuntimeMapping.runtime_type == request.runtime_type,
                        KnowledgeRuntimeMapping.status == "READY",
                        Document.lifecycle_status == "ACTIVE",
                        Document.active_document_version_id
                        == DocumentVersion.document_version_id,
                        DocumentVersion.readiness_status == "READY",
                        tuple_(
                            KnowledgeRuntimeMapping.mapping_id,
                            CitationEvidenceMapping.runtime_segment_id,
                        ).in_(selected_keys),
                    )
                )
            )
            persisted = {(row.mapping_id, row.runtime_segment_id): row for row in rows}
            if len(persisted) != len(selected_keys):
                return cls._close_and_result(db, _unverified(stale=True))

            for item in reviewed:
                row = persisted.get((item.runtime_mapping_id, item.runtime_segment_id))
                if row is None:
                    return cls._close_and_result(db, _unverified(stale=True))
                try:
                    locator = _LOCATOR_ADAPTER.validate_python(row.locator_json)
                except ValidationError:
                    return cls._close_and_result(
                        db,
                        _unverified(stale=True),
                    )
                if (
                    row.document_id != item.document_id
                    or row.document_version_id != item.document_version_id
                    or row.source_id != item.source_id
                    or row.content_hash != item.content_hash
                    or locator != item.locator
                ):
                    return cls._close_and_result(db, _unverified(stale=True))

            if not selected:
                return cls._close_and_result(db, _result(AnswerStatus.NO_SOURCE, _NO_SOURCE_CONTENT))
            if output.conflicting_evidence_ids:
                status, content = AnswerStatus.PARTIAL, _CONFLICT_CONTENT
                detailed_content = f"{_CONFLICT_CONTENT}\n\n{output.answer_text}"
                if (
                    all(
                        label in output.used_evidence_ids
                        and f"[{label}]" in output.answer_text
                        for label in output.conflicting_evidence_ids
                    )
                    and len(detailed_content) <= 20_000
                ):
                    content = detailed_content
            elif output.insufficient_evidence or output.limited_evidence_ids:
                status, content = AnswerStatus.PARTIAL, _INSUFFICIENT_CONTENT
            else:
                status, content = AnswerStatus.ANSWERED, output.answer_text
            return cls._close_and_result(
                db,
                _result(
                    status,
                    content,
                    tuple(_citation(item) for item in selected),
                ),
            )
        except AnswerTargetNotFound:
            db.rollback()
            raise
        except Exception:  # noqa: BLE001 - bounded database boundary
            return cls._close_and_result(
                db,
                _result(AnswerStatus.TOOL_FAILED, _TOOL_FAILED_CONTENT),
            )
