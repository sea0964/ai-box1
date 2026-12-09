from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    TypeAdapter,
    field_validator,
)
from sqlalchemy import and_, select, tuple_
from sqlalchemy.orm import Session

from app.context_services import AIBoxIdentityContext
from app.dify_runtime_adapter import DifyKnowledgeRuntimeAdapter
from app.evidence_normalizer import EvidenceLocator
from app.knowledge_permission_scope import (
    KnowledgePermissionScopeService,
    KnowledgeScopeDecision,
    RuntimePermissionTarget,
)
from app.models import (
    CitationEvidenceMapping,
    Document,
    DocumentVersion,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    KnowledgeSourceSyncState,
)
from app.retrieval_context import (
    AuthorizedRetrievalEvidence,
    RetrievalContext,
    RetrievalContextBuilder,
)
from app.runtime_adapter import (
    KnowledgeRuntimeAdapter,
    RuntimeAdapterError,
    RuntimeAdapterErrorCode,
    RuntimeRetrievalCandidate,
    RuntimeRetrievalRequest,
)
from app.runtime_binding import (
    RuntimeBindingAdapterFactory,
    RuntimeBindingError,
    RuntimeBindingErrorCode,
    RuntimeBindingResolver,
)
from app.secret_store import SecretStore


_LOCATOR_ADAPTER = TypeAdapter(EvidenceLocator)


class SecureRetrievalRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        str_strip_whitespace=True,
    )

    knowledge_base_id: UUID
    question: StrictStr = Field(min_length=1, max_length=250)
    top_k: StrictInt = Field(default=10, ge=1, le=20)
    max_context_chars: StrictInt = Field(default=12_000, ge=128, le=32_000)
    runtime_type: StrictStr = Field(default="DIFY", min_length=1, max_length=64)

    @field_validator("runtime_type")
    @classmethod
    def normalize_runtime_type(cls, value: str) -> str:
        return value.upper()


class RetrievalAdapterProvider(Protocol):
    def resolve(
        self,
        db: Session,
        *,
        tenant_id: UUID,
        target: RuntimePermissionTarget,
    ) -> KnowledgeRuntimeAdapter: ...


class DifyRetrievalAdapterProvider:
    def __init__(
        self,
        *,
        secret_store: SecretStore,
        base_url: str,
        timeout_seconds: float = 10,
        max_response_bytes: int = 1_048_576,
    ) -> None:
        self._secret_store = secret_store
        self._base_url = base_url
        self._timeout_seconds = timeout_seconds
        self._max_response_bytes = max_response_bytes

    def resolve(
        self,
        db: Session,
        *,
        tenant_id: UUID,
        target: RuntimePermissionTarget,
    ) -> KnowledgeRuntimeAdapter:
        if target.runtime_type != "DIFY":
            raise RuntimeBindingError(RuntimeBindingErrorCode.UNAVAILABLE)
        binding = RuntimeBindingResolver.resolve(
            db,
            tenant_id=tenant_id,
            knowledge_base_id=target.knowledge_base_id,
            runtime_type=target.runtime_type,
        )
        if (
            binding.binding_id != target.binding_id
            or binding.runtime_generation_id != target.runtime_generation_id
            or binding.runtime_dataset_id != target.runtime_dataset_id
        ):
            raise RuntimeBindingError(RuntimeBindingErrorCode.UNAVAILABLE)
        transport = RuntimeBindingAdapterFactory.dify_transport(
            db,
            binding=binding,
            secret_store=self._secret_store,
            base_url=self._base_url,
            timeout_seconds=self._timeout_seconds,
            max_response_bytes=self._max_response_bytes,
        )
        return DifyKnowledgeRuntimeAdapter(transport, discover_dataset_profile=True)


class SecureRetrievalErrorCode(StrEnum):
    INVALID_REQUEST = "INVALID_REQUEST"
    RUNTIME_UNAVAILABLE = "RUNTIME_UNAVAILABLE"
    INTEGRITY_FAILURE = "INTEGRITY_FAILURE"


_ERROR_MESSAGES = {
    SecureRetrievalErrorCode.INVALID_REQUEST: "Knowledge retrieval request is invalid.",
    SecureRetrievalErrorCode.RUNTIME_UNAVAILABLE: "Knowledge retrieval is unavailable.",
    SecureRetrievalErrorCode.INTEGRITY_FAILURE: "Knowledge retrieval integrity validation failed.",
}


class SecureRetrievalError(RuntimeError):
    def __init__(self, code: SecureRetrievalErrorCode) -> None:
        self.code = code
        super().__init__(_ERROR_MESSAGES[code])


@dataclass(frozen=True)
class SecureRetrievalResult:
    decision: KnowledgeScopeDecision
    context: RetrievalContext


def _empty_context(request: SecureRetrievalRequest) -> RetrievalContext:
    return RetrievalContextBuilder.build(
        (),
        top_k=request.top_k,
        max_context_chars=request.max_context_chars,
    )


_IDENTIFIER_INTENT = re.compile(
    r"型號|機型|料號|序號|產品代碼|設備代碼|(?<![A-Za-z0-9])SKU(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_IDENTIFIER_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_-])[A-Za-z0-9][A-Za-z0-9_-]{2,}(?![A-Za-z0-9_-])"
)
_NUMERIC_IDENTIFIER = re.compile(
    rf"(?:{_IDENTIFIER_INTENT.pattern})\s*[:：#]?\s*(\d{{8,}})(?!\d)",
    re.IGNORECASE,
)
_QUOTED_EQUIPMENT_NAME = re.compile(
    r"[「『“\"](?P<name>[^」』”\"]{2,40})[」』”\"]\s*(?:這款|這台|該|的)?\s*設備"
)
_QUOTED_DOCUMENT_NAME = re.compile(
    r"[「『“\"](?P<name>[^」』”\"]{2,100})[」』”\"]\s*(?:這份|該份)?\s*(?:文件|檔案)"
)
_DOCUMENT_EXTENSIONS = {"pdf", "docx", "xlsx", "pptx"}
_EXPLICIT_SOURCE_LOCATIONS = (
    (
        "NAS_SMB",
        re.compile(
            r"(?<![A-Za-z0-9])(?:NAS|SMB)\s*(?:(?:裡|內|上)(?:的)?|的)",
            re.IGNORECASE,
        ),
    ),
    (
        "GOOGLE_DRIVE",
        re.compile(
            r"(?<![A-Za-z0-9])Google\s+Drive\s*(?:(?:裡|內|上)(?:的)?|的)",
            re.IGNORECASE,
        ),
    ),
)
_NEGATED_SOURCE_LOCATION = re.compile(r"(?:不是|非|不要|排除)\s*$")


def explicit_source_types(question: str) -> tuple[str, ...] | None:
    """Return explicitly named positive source types, or None if ambiguous."""
    requested_types: set[str] = set()
    for source_type, pattern in _EXPLICIT_SOURCE_LOCATIONS:
        for match in pattern.finditer(question):
            prefix = question[max(0, match.start() - 8) : match.start()]
            if _NEGATED_SOURCE_LOCATION.search(prefix):
                return None
            requested_types.add(source_type)
    if not requested_types:
        return None
    return tuple(
        source_type
        for source_type, _ in _EXPLICIT_SOURCE_LOCATIONS
        if source_type in requested_types
    )


def requested_explicit_source_type(question: str) -> str | None:
    """Return one explicitly requested source type, without guessing."""
    source_types = explicit_source_types(question)
    if source_types is None or len(source_types) != 1:
        return None
    return source_types[0]


def filter_explicit_source_evidence(
    question: str,
    evidence_with_source: tuple[tuple[AuthorizedRetrievalEvidence, str | None], ...],
) -> tuple[AuthorizedRetrievalEvidence, ...]:
    """Honor one positive source location using Product-owned source types only."""
    requested_type = requested_explicit_source_type(question)
    if requested_type is None:
        return tuple(item for item, _ in evidence_with_source)
    return tuple(
        item
        for item, source_type in evidence_with_source
        if source_type == requested_type
    )


def _authorized_source_mapping_ids(
    db: Session,
    *,
    tenant_id: UUID,
    target: RuntimePermissionTarget,
    request: SecureRetrievalRequest,
    source_type: str,
) -> tuple[UUID, ...]:
    """Narrow an already-authorized mapping set to one active product source."""
    if not target.allowed_runtime_mapping_ids:
        return ()
    matching_ids = set(
        db.execute(
            select(KnowledgeRuntimeMapping.mapping_id)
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
                KnowledgeSource,
                and_(
                    KnowledgeSource.tenant_id == Document.tenant_id,
                    KnowledgeSource.knowledge_base_id
                    == Document.knowledge_base_id,
                    KnowledgeSource.source_id == Document.source_id,
                ),
            )
            .where(
                KnowledgeRuntimeMapping.tenant_id == tenant_id,
                KnowledgeRuntimeMapping.knowledge_base_id
                == request.knowledge_base_id,
                KnowledgeRuntimeMapping.mapping_id.in_(
                    target.allowed_runtime_mapping_ids
                ),
                KnowledgeRuntimeMapping.runtime_type == target.runtime_type,
                KnowledgeRuntimeMapping.runtime_generation_id
                == target.runtime_generation_id,
                KnowledgeRuntimeMapping.runtime_dataset_id
                == target.runtime_dataset_id,
                KnowledgeRuntimeMapping.status == "READY",
                Document.lifecycle_status == "ACTIVE",
                Document.active_document_version_id
                == DocumentVersion.document_version_id,
                DocumentVersion.readiness_status == "READY",
                KnowledgeSource.source_type == source_type,
            )
        ).scalars()
    )
    return tuple(
        mapping_id
        for mapping_id in target.allowed_runtime_mapping_ids
        if mapping_id in matching_ids
    )


def _matches_document_title(title: str, name: str) -> bool:
    normalized_title = title.strip().casefold()
    if normalized_title == name:
        return True
    stem, separator, extension = normalized_title.rpartition(".")
    return bool(separator and extension in _DOCUMENT_EXTENSIONS and stem == name)


def filter_explicit_identifier_evidence(
    question: str,
    evidence: tuple[AuthorizedRetrievalEvidence, ...],
) -> tuple[AuthorizedRetrievalEvidence, ...]:
    """Keep evidence for explicit identifiers and quoted document titles.

    General natural-language questions remain governed by the approved runtime
    ranking; this narrow guard does not replace its semantic retrieval.
    """
    has_identifier_intent = bool(_IDENTIFIER_INTENT.search(question))
    numeric_identifiers = set(_NUMERIC_IDENTIFIER.findall(question))
    identifiers = {
        token.casefold()
        for token in _IDENTIFIER_TOKEN.findall(question)
        if (
            (token.isdigit() and token in numeric_identifiers)
            or (
                any(character.isalpha() for character in token)
                and any(character.isdigit() for character in token)
                and (
                    has_identifier_intent
                    or (
                        len(token) >= 8
                        and "-" in token
                        and sum(character.isdigit() for character in token) >= 3
                    )
                )
            )
        )
    }
    equipment_names = {
        match.group("name").strip().casefold()
        for match in _QUOTED_EQUIPMENT_NAME.finditer(question)
        if len(match.group("name").strip()) >= 2
    }
    document_names = {
        match.group("name").strip().casefold()
        for match in _QUOTED_DOCUMENT_NAME.finditer(question)
        if len(match.group("name").strip()) >= 2
    }
    if not identifiers and not equipment_names and not document_names:
        return evidence
    patterns = tuple(
        re.compile(
            rf"(?<![A-Za-z0-9_-]){re.escape(token)}(?![A-Za-z0-9_-])",
            re.IGNORECASE,
        )
        for token in identifiers
    )
    return tuple(
        item
        for item in evidence
        if (
            not patterns
            or any(
                pattern.search(item.text) or pattern.search(item.document_title)
                for pattern in patterns
            )
        )
        and (
            not equipment_names
            or any(
                name in item.text.casefold()
                or name in item.document_title.casefold()
                for name in equipment_names
            )
        )
        and (
            not document_names
            or any(
                _matches_document_title(item.document_title, name)
                for name in document_names
            )
        )
    )


class SecureRetrievalService:
    @staticmethod
    def _raise_integrity(db: Session) -> None:
        db.rollback()
        raise SecureRetrievalError(SecureRetrievalErrorCode.INTEGRITY_FAILURE)

    @classmethod
    def retrieve(
        cls,
        db: Session,
        *,
        context: AIBoxIdentityContext,
        request: SecureRetrievalRequest,
        adapter_provider: RetrievalAdapterProvider,
    ) -> SecureRetrievalResult:
        if db.new or db.dirty or db.deleted:
            raise SecureRetrievalError(SecureRetrievalErrorCode.INVALID_REQUEST)

        db.rollback()
        try:
            initial_scope = KnowledgePermissionScopeService.resolve(
                db,
                context=context,
                runtime_type=request.runtime_type,
                knowledge_base_id=request.knowledge_base_id,
            )
        except Exception:
            db.rollback()
            raise SecureRetrievalError(
                SecureRetrievalErrorCode.RUNTIME_UNAVAILABLE
            ) from None
        db.rollback()

        if (
            initial_scope.decision is not KnowledgeScopeDecision.AUTHORIZED
            or initial_scope.is_empty
        ):
            return SecureRetrievalResult(
                decision=initial_scope.decision,
                context=_empty_context(request),
            )
        if len(initial_scope.targets) != 1:
            cls._raise_integrity(db)
        target = initial_scope.targets[0]
        requested_source_type = requested_explicit_source_type(request.question)
        retrieval_mapping_ids = target.allowed_runtime_mapping_ids
        if requested_source_type is not None:
            retrieval_mapping_ids = _authorized_source_mapping_ids(
                db,
                tenant_id=initial_scope.tenant_id,
                target=target,
                request=request,
                source_type=requested_source_type,
            )
            db.rollback()
            if not retrieval_mapping_ids:
                return SecureRetrievalResult(
                    decision=initial_scope.decision,
                    context=_empty_context(request),
                )

        try:
            adapter = adapter_provider.resolve(
                db,
                tenant_id=initial_scope.tenant_id,
                target=target,
            )
        except Exception:
            db.rollback()
            raise SecureRetrievalError(
                SecureRetrievalErrorCode.RUNTIME_UNAVAILABLE
            ) from None
        db.rollback()

        retrieval_request = RuntimeRetrievalRequest(
            runtime_dataset_id=target.runtime_dataset_id,
            query=request.question,
            allowed_runtime_mapping_ids=retrieval_mapping_ids,
            top_k=request.top_k,
        )
        try:
            candidates = adapter.retrieve(retrieval_request)
        except RuntimeAdapterError as exc:
            code = (
                SecureRetrievalErrorCode.INTEGRITY_FAILURE
                if exc.code is RuntimeAdapterErrorCode.INVALID_RESPONSE
                else SecureRetrievalErrorCode.RUNTIME_UNAVAILABLE
            )
            raise SecureRetrievalError(code) from None
        except Exception:
            raise SecureRetrievalError(
                SecureRetrievalErrorCode.RUNTIME_UNAVAILABLE
            ) from None

        if not isinstance(candidates, tuple) or len(candidates) > request.top_k:
            cls._raise_integrity(db)
        initial_allowed = set(retrieval_mapping_ids)
        seen_segments: set[tuple[UUID, str]] = set()
        for candidate in candidates:
            if not isinstance(candidate, RuntimeRetrievalCandidate):
                cls._raise_integrity(db)
            key = (candidate.runtime_mapping_id, candidate.runtime_segment_id)
            if candidate.runtime_mapping_id not in initial_allowed or key in seen_segments:
                cls._raise_integrity(db)
            seen_segments.add(key)

        try:
            current_scope = KnowledgePermissionScopeService.resolve(
                db,
                context=context,
                runtime_type=request.runtime_type,
                knowledge_base_id=request.knowledge_base_id,
            )
            if current_scope.decision is not KnowledgeScopeDecision.AUTHORIZED:
                db.rollback()
                return SecureRetrievalResult(
                    decision=current_scope.decision,
                    context=_empty_context(request),
                )
            if len(current_scope.targets) > 1:
                cls._raise_integrity(db)

            current_allowed = (
                set(current_scope.targets[0].allowed_runtime_mapping_ids)
                if current_scope.targets
                else set()
            )
            current_candidates = tuple(
                candidate
                for candidate in candidates
                if candidate.runtime_mapping_id in current_allowed
            )
            if not current_candidates:
                db.rollback()
                return SecureRetrievalResult(
                    decision=current_scope.decision,
                    context=_empty_context(request),
                )

            candidate_keys = tuple(
                (
                    candidate.runtime_mapping_id,
                    candidate.runtime_segment_id,
                )
                for candidate in current_candidates
            )
            rows = tuple(
                db.execute(
                    select(
                        KnowledgeRuntimeMapping.mapping_id,
                        KnowledgeRuntimeMapping.runtime_document_id,
                        CitationEvidenceMapping.runtime_segment_id,
                        CitationEvidenceMapping.locator_json,
                        CitationEvidenceMapping.content_hash,
                        Document.document_id,
                        Document.title,
                        Document.source_id,
                        DocumentVersion.document_version_id,
                        DocumentVersion.source_version,
                        KnowledgeSource.source_name,
                        KnowledgeSource.source_type,
                        KnowledgeSource.freshness_status,
                        KnowledgeSourceSyncState.last_successful_sync_at,
                    )
                    .join(
                        Document,
                        and_(
                            Document.tenant_id
                            == KnowledgeRuntimeMapping.tenant_id,
                            Document.knowledge_base_id
                            == KnowledgeRuntimeMapping.knowledge_base_id,
                            Document.document_id
                            == KnowledgeRuntimeMapping.document_id,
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
                    .outerjoin(
                        KnowledgeSource,
                        and_(
                            KnowledgeSource.tenant_id == Document.tenant_id,
                            KnowledgeSource.source_id == Document.source_id,
                        ),
                    )
                    .outerjoin(
                        KnowledgeSourceSyncState,
                        and_(
                            KnowledgeSourceSyncState.tenant_id
                            == Document.tenant_id,
                            KnowledgeSourceSyncState.source_id
                            == Document.source_id,
                        ),
                    )
                    .where(
                        KnowledgeRuntimeMapping.tenant_id
                        == context.tenant.tenant_id,
                        KnowledgeRuntimeMapping.knowledge_base_id
                        == request.knowledge_base_id,
                        KnowledgeRuntimeMapping.status == "READY",
                        Document.lifecycle_status == "ACTIVE",
                        Document.active_document_version_id
                        == DocumentVersion.document_version_id,
                        DocumentVersion.readiness_status == "READY",
                        tuple_(
                            KnowledgeRuntimeMapping.mapping_id,
                            CitationEvidenceMapping.runtime_segment_id,
                        ).in_(candidate_keys),
                    )
                )
            )
            persisted = {
                (row.mapping_id, row.runtime_segment_id): row for row in rows
            }
            if len(persisted) != len(candidate_keys):
                cls._raise_integrity(db)

            authorized_with_source: list[
                tuple[AuthorizedRetrievalEvidence, str | None]
            ] = []
            for candidate in current_candidates:
                row = persisted.get(
                    (
                        candidate.runtime_mapping_id,
                        candidate.runtime_segment_id,
                    )
                )
                actual_hash = hashlib.sha256(
                    candidate.text.encode("utf-8")
                ).hexdigest()
                if (
                    row is None
                    or row.runtime_document_id != candidate.runtime_document_id
                    or row.content_hash != actual_hash
                    or (row.source_id is not None and row.source_type is None)
                    or (
                        row.source_type not in {None, "MANUAL_UPLOAD"}
                        and row.freshness_status == "STALE"
                        and row.last_successful_sync_at is None
                    )
                ):
                    cls._raise_integrity(db)
                locator = _LOCATOR_ADAPTER.validate_python(row.locator_json)
                authorized_with_source.append(
                    (
                        AuthorizedRetrievalEvidence(
                            runtime_mapping_id=candidate.runtime_mapping_id,
                            runtime_segment_id=candidate.runtime_segment_id,
                            document_id=row.document_id,
                            document_version_id=row.document_version_id,
                            source_id=row.source_id,
                            document_title=row.title,
                            source_name=row.source_name,
                            source_version=row.source_version,
                            freshness_status=row.freshness_status,
                            last_successful_sync_at=row.last_successful_sync_at,
                            locator=locator,
                            text=candidate.text,
                            content_hash=row.content_hash,
                            score=candidate.score,
                        ),
                        row.source_type,
                    )
                )

            relevant = filter_explicit_identifier_evidence(
                request.question,
                filter_explicit_source_evidence(
                    request.question,
                    tuple(authorized_with_source),
                ),
            )
            result_context = RetrievalContextBuilder.build(
                relevant,
                top_k=request.top_k,
                max_context_chars=request.max_context_chars,
            )
            db.rollback()
            return SecureRetrievalResult(
                decision=current_scope.decision,
                context=result_context,
            )
        except SecureRetrievalError:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise SecureRetrievalError(
                SecureRetrievalErrorCode.INTEGRITY_FAILURE
            ) from None
