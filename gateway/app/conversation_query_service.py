from __future__ import annotations

import uuid
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, StrictStr
from sqlalchemy.orm import Session

from app.answer_contract import (
    AnswerRequest,
    AnswerTargetNotFound,
    AnswerWorkflow,
    RequestLocalAnswerService,
    stale_unverified_result,
    technical_failure_result,
)
from app.context_services import AIBoxIdentityContext
from app.conversation_persistence import (
    ConversationPersistenceError,
    ConversationPersistenceErrorCode,
    ConversationPersistenceService,
    PersistedTurn,
)
from app.knowledge_permission_scope import (
    KnowledgePermissionScopeService,
    KnowledgeScopeDecision,
)
from app.secure_retrieval_service import (
    RetrievalAdapterProvider,
    SecureRetrievalRequest,
    SecureRetrievalResult,
    SecureRetrievalService,
    explicit_source_types,
)


class ConversationQueryRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=True,
    )

    knowledge_base_id: uuid.UUID
    conversation_id: uuid.UUID | None = None
    question: StrictStr = Field(min_length=1, max_length=250)


class AnswerWorkflowProvider(Protocol):
    def resolve(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        runtime_type: str,
    ) -> AnswerWorkflow: ...


class ConversationQueryErrorCode(StrEnum):
    INVALID_REQUEST = "CONVERSATION_QUERY:INVALID_REQUEST"
    NOT_FOUND = "CONVERSATION_QUERY:NOT_FOUND"
    UNAVAILABLE = "CONVERSATION_QUERY:UNAVAILABLE"


_ERROR_MESSAGES = {
    ConversationQueryErrorCode.INVALID_REQUEST: "Conversation query request is invalid.",
    ConversationQueryErrorCode.NOT_FOUND: "Conversation query target was not found.",
    ConversationQueryErrorCode.UNAVAILABLE: "Conversation query persistence is unavailable.",
}


class ConversationQueryError(RuntimeError):
    def __init__(self, code: ConversationQueryErrorCode) -> None:
        self.code = code
        super().__init__(_ERROR_MESSAGES[code])


class _NeverWorkflow:
    def run(self, request: object) -> object:
        raise RuntimeError("Answer Workflow must not be called for this decision")


def _retrieval_top_k(question: str) -> int:
    """Use bounded wider context for comparisons or one explicit source."""
    sources = ("不同文件", "多份文件", "各份文件")
    comparison = ("分別", "各自", "比較", "對照")
    if explicit_source_types(question) is not None or (
        any(phrase in question for phrase in sources)
        and any(phrase in question for phrase in comparison)
    ):
        return 20
    return 10


def _map_begin_error(exc: ConversationPersistenceError) -> ConversationQueryError:
    if exc.code is ConversationPersistenceErrorCode.NOT_FOUND:
        return ConversationQueryError(ConversationQueryErrorCode.NOT_FOUND)
    return ConversationQueryError(ConversationQueryErrorCode.UNAVAILABLE)


class ConversationQueryService:
    @staticmethod
    def execute(
        db: Session,
        *,
        context: AIBoxIdentityContext,
        request: ConversationQueryRequest,
        retrieval_provider: RetrievalAdapterProvider,
        workflow_provider: AnswerWorkflowProvider,
        channel: str = "WEB",
    ) -> PersistedTurn:
        if not isinstance(request, ConversationQueryRequest):
            raise ConversationQueryError(ConversationQueryErrorCode.INVALID_REQUEST)
        try:
            tenant_id = context.tenant.tenant_id
        except (AttributeError, TypeError):
            raise ConversationQueryError(
                ConversationQueryErrorCode.INVALID_REQUEST
            ) from None
        if not isinstance(tenant_id, uuid.UUID):
            raise ConversationQueryError(ConversationQueryErrorCode.INVALID_REQUEST)

        db.rollback()
        try:
            preflight = KnowledgePermissionScopeService.resolve(
                db,
                context=context,
                runtime_type="DIFY",
                knowledge_base_id=request.knowledge_base_id,
            )
        except Exception:  # noqa: BLE001 - authorization persistence is neutral
            db.rollback()
            raise ConversationQueryError(
                ConversationQueryErrorCode.UNAVAILABLE
            ) from None
        finally:
            db.rollback()

        if preflight.decision is KnowledgeScopeDecision.NOT_FOUND:
            raise ConversationQueryError(ConversationQueryErrorCode.NOT_FOUND)

        try:
            turn = ConversationPersistenceService.begin_turn(
                db,
                context=context,
                conversation_id=request.conversation_id,
                question=request.question,
                channel=channel,
            )
        except ConversationPersistenceError as exc:
            raise _map_begin_error(exc) from None
        except Exception:  # noqa: BLE001 - persistence errors must remain neutral
            db.rollback()
            raise ConversationQueryError(
                ConversationQueryErrorCode.UNAVAILABLE
            ) from None

        retrieval: SecureRetrievalResult | None = None
        retrieval_failed = False
        db.rollback()
        try:
            retrieval = SecureRetrievalService.retrieve(
                db,
                context=context,
                request=SecureRetrievalRequest(
                    knowledge_base_id=request.knowledge_base_id,
                    question=request.question,
                    top_k=_retrieval_top_k(request.question),
                ),
                adapter_provider=retrieval_provider,
            )
        except Exception:  # noqa: BLE001 - retrieval is an untrusted runtime boundary
            retrieval_failed = True
        finally:
            db.rollback()

        answer = technical_failure_result()
        if not retrieval_failed and retrieval is not None:
            if retrieval.decision is KnowledgeScopeDecision.NOT_FOUND:
                answer = stale_unverified_result()
            else:
                answer_request = AnswerRequest(
                    knowledge_base_id=request.knowledge_base_id,
                    question=request.question,
                    conversation_context=None,
                    runtime_type="DIFY",
                )
                workflow: AnswerWorkflow = _NeverWorkflow()
                if (
                    retrieval.decision is KnowledgeScopeDecision.AUTHORIZED
                    and not retrieval.context.is_empty
                ):
                    try:
                        workflow = workflow_provider.resolve(
                            db,
                            tenant_id=tenant_id,
                            runtime_type="DIFY",
                        )
                    except Exception:  # noqa: BLE001 - binding/secret provider boundary
                        workflow = _NeverWorkflow()
                        answer = technical_failure_result()
                    else:
                        db.rollback()
                        try:
                            answer = RequestLocalAnswerService.answer(
                                db,
                                context=context,
                                request=answer_request,
                                retrieval=retrieval,
                                workflow=workflow,
                            )
                        except AnswerTargetNotFound:
                            answer = stale_unverified_result()
                        except Exception:  # noqa: BLE001 - answer boundary is neutral
                            answer = technical_failure_result()
                    finally:
                        db.rollback()
                else:
                    try:
                        answer = RequestLocalAnswerService.answer(
                            db,
                            context=context,
                            request=answer_request,
                            retrieval=retrieval,
                            workflow=workflow,
                        )
                    except AnswerTargetNotFound:
                        answer = stale_unverified_result()
                    except Exception:  # noqa: BLE001 - answer boundary is neutral
                        answer = technical_failure_result()
                    finally:
                        db.rollback()

        try:
            return ConversationPersistenceService.finalize_turn(
                db,
                context=context,
                turn=turn,
                knowledge_base_id=request.knowledge_base_id,
                answer=answer,
            )
        except Exception:  # noqa: BLE001 - persistence errors must remain neutral
            db.rollback()
            raise ConversationQueryError(
                ConversationQueryErrorCode.UNAVAILABLE
            ) from None
