from __future__ import annotations

import uuid
from typing import Protocol

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import ExternalIdentity
from app.compliance_service import ComplianceService
from app.context_services import IdentityContextService, UNLINKED_IDENTITY_DETAIL
from app.conversation_persistence import PersistedTurn
from app.conversation_query_service import (
    AnswerWorkflowProvider,
    ConversationQueryRequest,
    ConversationQueryService,
)
from app.line_account_link_service import canonical_line_issuer
from app.line_webhook_adapter import VerifiedLineTextEvent
from app.models import KnowledgeBase
from app.secure_retrieval_service import RetrievalAdapterProvider


class _LineReplyAdapter(Protocol):
    def reply(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        reply_token: str,
        turn: PersistedTurn,
    ) -> None: ...

    def reply_unlinked_account_prompt(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        reply_token: str,
    ) -> None: ...


class LineMessageService:
    def __init__(
        self,
        *,
        retrieval_provider: RetrievalAdapterProvider,
        workflow_provider: AnswerWorkflowProvider,
        messaging_adapter: _LineReplyAdapter,
        configured_deployment_mode: str,
        app_version: str,
        source_commit_sha: str | None,
    ) -> None:
        self._retrieval_provider = retrieval_provider
        self._workflow_provider = workflow_provider
        self._messaging_adapter = messaging_adapter
        self._configured_deployment_mode = configured_deployment_mode
        self._app_version = app_version
        self._source_commit_sha = source_commit_sha

    def process(
        self,
        db: Session,
        *,
        tenant_id: uuid.UUID,
        binding_id: uuid.UUID,
        line_provider_id: str,
        event: VerifiedLineTextEvent,
    ) -> bool:
        if (
            not isinstance(tenant_id, uuid.UUID)
            or not isinstance(binding_id, uuid.UUID)
            or not isinstance(line_provider_id, str)
            or not line_provider_id.strip()
            or not isinstance(event, VerifiedLineTextEvent)
        ):
            raise RuntimeError("LINE message context is unavailable.")

        identity = ExternalIdentity(
            provider="LINE",
            issuer=canonical_line_issuer(line_provider_id),
            subject=event.line_user_id,
            username=None,
            email=None,
            assurance="STANDARD",
        )
        try:
            context = IdentityContextService.resolve_for_tenant(
                db,
                identity,
                tenant_id,
            )
        except HTTPException as exc:
            db.rollback()
            if exc.status_code != 403 or exc.detail != UNLINKED_IDENTITY_DETAIL:
                return False
            self._messaging_adapter.reply_unlinked_account_prompt(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                reply_token=event.reply_token,
            )
            return True

        db.rollback()
        ComplianceService.require_model_capability(
            db,
            tenant_id=tenant_id,
            configured_deployment_mode=self._configured_deployment_mode,
            app_version=self._app_version,
            source_commit_sha=self._source_commit_sha,
        )
        db.rollback()
        knowledge_bases = list(
            db.scalars(
                select(KnowledgeBase)
                .where(
                    KnowledgeBase.tenant_id == tenant_id,
                    KnowledgeBase.status == "ACTIVE",
                )
                .order_by(KnowledgeBase.knowledge_base_id)
                .limit(2)
            )
        )
        db.rollback()
        if len(knowledge_bases) != 1:
            return False

        turn = ConversationQueryService.execute(
            db,
            context=context,
            request=ConversationQueryRequest(
                knowledge_base_id=knowledge_bases[0].knowledge_base_id,
                question=event.question,
            ),
            retrieval_provider=self._retrieval_provider,
            workflow_provider=self._workflow_provider,
            channel="LINE",
        )
        self._messaging_adapter.reply(
            db,
            tenant_id=tenant_id,
            binding_id=binding_id,
            reply_token=event.reply_token,
            turn=turn,
        )
        return True
