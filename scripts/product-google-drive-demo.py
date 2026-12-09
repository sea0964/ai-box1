#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.answer_contract import AnswerStatus
from app.answer_runtime_binding import (
    AnswerRuntimeBindingError,
    AnswerRuntimeBindingResolver,
    DifyAnswerWorkflowProvider,
)
from app.auth import ExternalIdentity
from app.config import get_runtime_ingestion_worker_settings
from app.context_services import AIBoxIdentityContext
from app.conversation_query_service import (
    ConversationQueryRequest,
    ConversationQueryService,
)
from app.dify_runtime_adapter import DifyKnowledgeRuntimeAdapter
from app.docling_evidence_normalizer import (
    DoclingEvidenceNormalizer,
    FixedDoclingBackend,
    LocalArtifactPreflight,
)
from app.google_drive_sync_service import (
    GoogleDriveSyncErrorCode,
    GoogleDriveSyncFailed,
    GoogleDriveSyncResult,
    GoogleDriveSyncService,
)
from app.models import (
    CitationEvidenceMapping,
    Deployment,
    Document,
    DocumentVersion,
    Event,
    KnowledgeBase,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    KnowledgeSourceItem,
    KnowledgeSourceSyncState,
    Message,
    MessageCitation,
    Tenant,
    TenantMembership,
    User,
    secret_records,
)
from app.runtime_binding import (
    RuntimeBindingAdapterFactory,
    RuntimeBindingError,
    RuntimeBindingResolver,
)
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore
from app.secure_retrieval_service import DifyRetrievalAdapterProvider


class GoogleDriveDemoError(RuntimeError):
    pass


_SOURCE_COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}\Z")
_SAFE_STOP_CODE = re.compile(r"[A-Z][A-Z0-9_]{2,96}\Z")
_DRIVE_IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,255}\Z", re.ASCII)
_PHASES = frozenset(
    {"initial", "incremental", "auth-failure", "current", "current-incremental"}
)
_GATE_NAMES = frozenset(
    {
        "initial_sync",
        "four_format_ready",
        "incremental_sync",
        "cursor_integrity",
        "google_auth_failure_gate",
        "qna",
        "citation",
        "permission_denial",
        "permission_denied_audit",
        "sync_audit",
    }
)
_FORBIDDEN_RAW_OAUTH_ENVIRONMENT = frozenset(
    {
        "GOOGLE_REFRESH_TOKEN",
        "GOOGLE_CLIENT_SECRET",
        "GOOGLE_OAUTH_CREDENTIAL_JSON",
        "GOOGLE_APPLICATION_CREDENTIALS",
    }
)
_SUPPORTED_MEDIA_TYPES = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }
)
_GDRIVE_ACCEPTANCE_QUESTION = (
    "要申請設備故障維修，除了設備序號，還需要提供哪些現場資訊？請附資料來源。"
)


@dataclass(frozen=True)
class _DemoTarget:
    tenant: Tenant
    deployment: Deployment
    source: KnowledgeSource
    knowledge_base: KnowledgeBase
    owner_context: AIBoxIdentityContext
    denied_context: AIBoxIdentityContext
    answer_runtime_available: bool


@dataclass(frozen=True)
class _SourceSnapshot:
    cursor: str | None
    sync_generation: int
    item_count: int
    active_versions: Mapping[uuid.UUID, uuid.UUID]
    completed_sync_events: int


@dataclass(frozen=True)
class _ExpectedIncrementalItem:
    source_item_id: str
    document_id: uuid.UUID
    source_version: str
    document_version_number: int


@dataclass(frozen=True)
class _PriorSyncEvidence:
    sync_generation: int
    ready_files: int
    occurred_at: datetime


@dataclass(frozen=True)
class _PriorAcceptanceFacts:
    sync_generation: int
    sync_events: tuple[_PriorSyncEvidence, ...]
    version_counts: tuple[int, ...]
    citation_times: tuple[datetime, ...]
    denial_times: tuple[datetime, ...]


def _utc_text(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise GoogleDriveDemoError("timestamp must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _validated_source_commit(value: object) -> str:
    if not isinstance(value, str) or _SOURCE_COMMIT_PATTERN.fullmatch(value) is None:
        raise GoogleDriveDemoError("source commit must be exact lowercase SHA-1")
    return value


def _validated_gates(gates: Mapping[str, str], *, require_pass: bool) -> dict[str, str]:
    if set(gates) != _GATE_NAMES:
        raise GoogleDriveDemoError("receipt requires the exact gate set")
    normalized = dict(sorted(gates.items()))
    if require_pass and any(value != "PASS" for value in normalized.values()):
        raise GoogleDriveDemoError("all gates must pass")
    if any(value not in {"PASS", "NOT_EXECUTED"} for value in normalized.values()):
        raise GoogleDriveDemoError("gate status is invalid")
    return normalized


def build_pass_receipt(
    *,
    source_commit_sha: str,
    started_at: datetime,
    finished_at: datetime,
    duration_seconds: int,
    gates: Mapping[str, str],
) -> dict[str, object]:
    source_commit_sha = _validated_source_commit(source_commit_sha)
    if (
        isinstance(duration_seconds, bool)
        or not isinstance(duration_seconds, int)
        or duration_seconds < 0
    ):
        raise GoogleDriveDemoError("duration must be a non-negative integer")
    normalized = _validated_gates(gates, require_pass=True)
    return {
        "format": "AI_BOX_DEMO_GDRIVE_RECEIPT",
        "version": 1,
        "plan_item": "DEMO-GDRIVE",
        "status": "PASS",
        "source_commit_sha": source_commit_sha,
        "deployment_mode": "CUSTOMER_OWNED_CLOUD_PRIVATE",
        "runtime": "DIFY",
        "runtime_version": "1.17.0",
        **normalized,
        "started_at": _utc_text(started_at),
        "finished_at": _utc_text(finished_at),
        "duration_seconds": duration_seconds,
    }


def build_blocked_receipt(
    *,
    source_commit_sha: str,
    phase: str,
    stop_code: str,
    completed_gates: Mapping[str, str],
) -> dict[str, object]:
    source_commit_sha = _validated_source_commit(source_commit_sha)
    if phase not in _PHASES:
        raise GoogleDriveDemoError("phase is invalid")
    if not isinstance(stop_code, str) or _SAFE_STOP_CODE.fullmatch(stop_code) is None:
        raise GoogleDriveDemoError("stop code is invalid")
    if not set(completed_gates) <= _GATE_NAMES:
        raise GoogleDriveDemoError("completed gate set is invalid")
    normalized = dict(sorted(completed_gates.items()))
    if any(value not in {"PASS", "NOT_EXECUTED", "UNVERIFIED"} for value in normalized.values()):
        raise GoogleDriveDemoError("completed gate status is invalid")
    return {
        "format": "AI_BOX_DEMO_GDRIVE_RECEIPT",
        "version": 1,
        "plan_item": "DEMO-GDRIVE",
        "status": "BLOCKED",
        "source_commit_sha": source_commit_sha,
        "phase": phase,
        "stop_code": stop_code,
        "completed_gates": normalized,
    }


def canonical_receipt(receipt: Mapping[str, object]) -> str:
    return json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def reject_raw_oauth_environment() -> None:
    if any(name in os.environ for name in _FORBIDDEN_RAW_OAUTH_ENVIRONMENT):
        raise GoogleDriveDemoError("raw OAuth input is forbidden")


def _required_uuid_environment(name: str) -> uuid.UUID:
    raw = os.environ.get(name, "").strip()
    try:
        return uuid.UUID(raw)
    except (AttributeError, ValueError):
        raise GoogleDriveDemoError(f"{name} must be an exact UUID") from None


def _required_drive_identifier(name: str) -> str:
    raw = os.environ.get(name, "").strip()
    if _DRIVE_IDENTIFIER.fullmatch(raw) is None:
        raise GoogleDriveDemoError(f"{name} must be a canonical Drive identifier")
    return raw


def _required_phase() -> str:
    phase = os.environ.get("AI_BOX_DEMO_GDRIVE_PHASE", "").strip()
    if phase not in _PHASES:
        raise GoogleDriveDemoError("AI_BOX_DEMO_GDRIVE_PHASE is invalid")
    return phase


def _identity_context(
    *,
    tenant: Tenant,
    membership: TenantMembership,
    user: User,
) -> AIBoxIdentityContext:
    subject = f"gdrive-demo-{membership.membership_id}"
    return AIBoxIdentityContext(
        external_identity=ExternalIdentity(
            provider="KEYCLOAK",
            issuer="https://identity.example.invalid/realms/aibox-demo",
            subject=subject,
            username=subject,
            email=None,
            assurance="STANDARD",
        ),
        user=user,
        membership=membership,
        tenant=tenant,
        roles=[],
    )


def _membership_context(
    db,
    *,
    tenant: Tenant,
    membership_id: uuid.UUID,
) -> AIBoxIdentityContext:
    row = db.execute(
        select(TenantMembership, User)
        .join(User, User.user_id == TenantMembership.user_id)
        .where(
            TenantMembership.tenant_id == tenant.tenant_id,
            TenantMembership.membership_id == membership_id,
            TenantMembership.membership_status == "ACTIVE",
            User.status == "ACTIVE",
        )
    ).one_or_none()
    if row is None:
        raise GoogleDriveDemoError("DEMO_GDRIVE_TARGET_UNAVAILABLE")
    membership, user = row
    return _identity_context(tenant=tenant, membership=membership, user=user)


def _preflight_target(
    db,
    *,
    tenant_id: uuid.UUID,
    deployment_id: uuid.UUID,
    source_id: uuid.UUID,
    selected_folder_id: str,
    owner_membership_id: uuid.UUID,
    denied_membership_id: uuid.UUID,
    configured_deployment_mode: str,
) -> _DemoTarget:
    tenant = db.get(Tenant, tenant_id)
    deployment = db.get(Deployment, deployment_id)
    source = db.get(KnowledgeSource, source_id)
    if tenant is None or tenant.status != "ACTIVE":
        raise GoogleDriveDemoError("DEMO_GDRIVE_TARGET_UNAVAILABLE")
    if (
        deployment is None
        or deployment.tenant_id != tenant_id
        or deployment.deployment_mode != configured_deployment_mode
        or deployment.environment != "DEVELOPMENT"
        or deployment.lifecycle_status != "ACTIVE"
    ):
        raise GoogleDriveDemoError("DEMO_GDRIVE_TARGET_UNAVAILABLE")
    if (
        source is None
        or source.tenant_id != tenant_id
        or source.source_type != "GOOGLE_DRIVE"
    ):
        raise GoogleDriveDemoError("GDRIVE_DEMO_SOURCE_REQUIRED")
    knowledge_base = db.get(KnowledgeBase, source.knowledge_base_id)
    if (
        knowledge_base is None
        or knowledge_base.tenant_id != tenant_id
        or knowledge_base.status != "ACTIVE"
    ):
        raise GoogleDriveDemoError("DEMO_GDRIVE_TARGET_UNAVAILABLE")
    try:
        credential_ref = uuid.UUID(source.credential_ref or "")
    except ValueError:
        raise GoogleDriveDemoError("GDRIVE_DEMO_OAUTH_CREDENTIAL_REQUIRED") from None
    secret_id = db.scalar(
        select(secret_records.c.secret_id).where(
            secret_records.c.tenant_id == tenant_id,
            secret_records.c.secret_id == credential_ref,
            secret_records.c.secret_type == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH",
            secret_records.c.status == "ACTIVE",
        )
    )
    if secret_id != credential_ref:
        raise GoogleDriveDemoError("GDRIVE_DEMO_OAUTH_CREDENTIAL_REQUIRED")
    state = db.scalar(
        select(KnowledgeSourceSyncState).where(
            KnowledgeSourceSyncState.tenant_id == tenant_id,
            KnowledgeSourceSyncState.source_id == source_id,
        )
    )
    # The selected scope is Product state; KnowledgeSourceSyncState.scope_ref
    # must never be rebound by this acceptance runner.
    if state is not None and (
        state.scope_kind != "GOOGLE_DRIVE_FOLDER"
        or state.scope_ref != selected_folder_id
    ):
        raise GoogleDriveDemoError("GDRIVE_SELECTED_SCOPE_MISMATCH")
    owner_context = _membership_context(
        db,
        tenant=tenant,
        membership_id=owner_membership_id,
    )
    denied_context = _membership_context(
        db,
        tenant=tenant,
        membership_id=denied_membership_id,
    )
    if owner_membership_id == denied_membership_id:
        raise GoogleDriveDemoError("DEMO_GDRIVE_TARGET_UNAVAILABLE")
    try:
        RuntimeBindingResolver.resolve(
            db,
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base.knowledge_base_id,
            runtime_type="DIFY",
        )
    except RuntimeBindingError:
        raise GoogleDriveDemoError("KNOWLEDGE_RUNTIME_UNAVAILABLE") from None
    try:
        AnswerRuntimeBindingResolver.resolve(
            db,
            tenant_id=tenant_id,
            runtime_type="DIFY",
        )
    except AnswerRuntimeBindingError:
        answer_runtime_available = False
    else:
        answer_runtime_available = True
    return _DemoTarget(
        tenant=tenant,
        deployment=deployment,
        source=source,
        knowledge_base=knowledge_base,
        owner_context=owner_context,
        denied_context=denied_context,
        answer_runtime_available=answer_runtime_available,
    )


def _snapshot_source_state(db, *, target: _DemoTarget) -> _SourceSnapshot:
    state = db.scalar(
        select(KnowledgeSourceSyncState).where(
            KnowledgeSourceSyncState.tenant_id == target.tenant.tenant_id,
            KnowledgeSourceSyncState.source_id == target.source.source_id,
        )
    )
    documents = tuple(
        db.scalars(
            select(Document).where(
                Document.tenant_id == target.tenant.tenant_id,
                Document.source_id == target.source.source_id,
                Document.lifecycle_status == "ACTIVE",
            )
        )
    )
    active_versions = {
        document.document_id: document.active_document_version_id
        for document in documents
        if document.active_document_version_id is not None
    }
    completed = db.scalar(
        select(func.count())
        .select_from(Event)
        .where(
            Event.tenant_id == target.tenant.tenant_id,
            Event.event_type == "knowledge_source.sync_completed",
            Event.resource_type == "knowledge_source",
            Event.resource_id == str(target.source.source_id),
        )
    )
    return _SourceSnapshot(
        cursor=None if state is None else state.change_cursor,
        sync_generation=0 if state is None else state.sync_generation,
        item_count=len(documents),
        active_versions=active_versions,
        completed_sync_events=int(completed or 0),
    )


def _build_normalizer(settings):
    preflight = LocalArtifactPreflight(
        manifest_path=settings.normalizer_artifact_manifest,
        tokenizer_root=settings.normalizer_tokenizer_root,
        docling_artifacts_root=settings.docling_artifacts_root,
    )
    return DoclingEvidenceNormalizer(
        FixedDoclingBackend(
            preflight=preflight,
            tokenizer_root=settings.normalizer_tokenizer_root,
            docling_artifacts_root=settings.docling_artifacts_root,
            ocr_enabled=settings.normalizer_ocr_enabled,
            max_tokens=settings.normalizer_max_tokens,
            num_threads=settings.normalizer_num_threads,
        )
    )


def _build_runtime_adapter(db, *, target: _DemoTarget, secret_store, settings):
    binding = RuntimeBindingResolver.resolve(
        db,
        tenant_id=target.tenant.tenant_id,
        knowledge_base_id=target.knowledge_base.knowledge_base_id,
        runtime_type="DIFY",
    )
    transport = RuntimeBindingAdapterFactory.dify_transport(
        db,
        binding=binding,
        secret_store=secret_store,
        base_url=settings.dify_internal_url,
        timeout_seconds=30,
    )
    return DifyKnowledgeRuntimeAdapter(transport, discover_dataset_profile=True)


def _validate_ready_documents(
    db, *, target: _DemoTarget, allow_extra_items: bool = False
) -> dict[uuid.UUID, uuid.UUID]:
    items = tuple(
        db.scalars(
            select(KnowledgeSourceItem).where(
                KnowledgeSourceItem.tenant_id == target.tenant.tenant_id,
                KnowledgeSourceItem.source_id == target.source.source_id,
                KnowledgeSourceItem.status == "ACTIVE",
            )
        )
    )
    if (
        (len(items) < 4 if allow_extra_items else len(items) != 4)
        or {item.mime_type for item in items} != _SUPPORTED_MEDIA_TYPES
    ):
        raise GoogleDriveDemoError("GDRIVE_FOUR_FORMAT_READY_INCOMPLETE")
    active: dict[uuid.UUID, uuid.UUID] = {}
    for item in items:
        document = db.get(Document, item.document_id)
        if document is None or document.active_document_version_id is None:
            raise GoogleDriveDemoError("GDRIVE_FOUR_FORMAT_READY_INCOMPLETE")
        version = db.get(DocumentVersion, document.active_document_version_id)
        mapping = db.scalar(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.tenant_id == target.tenant.tenant_id,
                KnowledgeRuntimeMapping.document_id == document.document_id,
                KnowledgeRuntimeMapping.document_version_id == document.active_document_version_id,
                KnowledgeRuntimeMapping.status == "READY",
            )
        )
        if (
            version is None
            or version.readiness_status != "READY"
            or mapping is None
            or mapping.runtime_document_id is None
            or mapping.last_validated_at is None
        ):
            raise GoogleDriveDemoError("GDRIVE_FOUR_FORMAT_READY_INCOMPLETE")
        evidence_count = db.scalar(
            select(func.count())
            .select_from(CitationEvidenceMapping)
            .where(CitationEvidenceMapping.runtime_mapping_id == mapping.mapping_id)
        )
        if int(evidence_count or 0) < 1:
            raise GoogleDriveDemoError("GDRIVE_CITATION_MAPPING_INCOMPLETE")
        active[document.document_id] = document.active_document_version_id
    return active


def _expected_incremental_item(
    db, *, target: _DemoTarget, source_item_id: str
) -> _ExpectedIncrementalItem:
    item = db.scalar(
        select(KnowledgeSourceItem).where(
            KnowledgeSourceItem.tenant_id == target.tenant.tenant_id,
            KnowledgeSourceItem.source_id == target.source.source_id,
            KnowledgeSourceItem.source_item_id == source_item_id,
            KnowledgeSourceItem.status == "ACTIVE",
        )
    )
    if item is None:
        raise GoogleDriveDemoError("GDRIVE_EXPECTED_ITEM_NOT_ACTIVE")
    document = db.get(Document, item.document_id)
    if document is None or document.active_document_version_id is None:
        raise GoogleDriveDemoError("GDRIVE_EXPECTED_ITEM_NOT_ACTIVE")
    version = db.get(DocumentVersion, document.active_document_version_id)
    if version is None:
        raise GoogleDriveDemoError("GDRIVE_EXPECTED_ITEM_NOT_ACTIVE")
    return _ExpectedIncrementalItem(
        source_item_id=source_item_id,
        document_id=item.document_id,
        source_version=item.source_version,
        document_version_number=version.version_number,
    )


def _single_expected_change_is_valid(
    *,
    before: Mapping[uuid.UUID, uuid.UUID],
    after: Mapping[uuid.UUID, uuid.UUID],
    baseline: _ExpectedIncrementalItem,
    current_source_version: str,
    current_version_number: int,
    ready_files: int,
) -> bool:
    changed = {
        document_id
        for document_id, version_id in after.items()
        if before.get(document_id) != version_id
    }
    return (
        set(before) == set(after)
        and changed == {baseline.document_id}
        and ready_files == 1
        and current_source_version != baseline.source_version
        and current_version_number > baseline.document_version_number
    )


def _validate_sync_result(
    db,
    *,
    target: _DemoTarget,
    before: _SourceSnapshot,
    result: GoogleDriveSyncResult,
    phase: str,
    expected_item: _ExpectedIncrementalItem | None = None,
) -> dict[uuid.UUID, uuid.UUID]:
    state = db.scalar(
        select(KnowledgeSourceSyncState).where(
            KnowledgeSourceSyncState.tenant_id == target.tenant.tenant_id,
            KnowledgeSourceSyncState.source_id == target.source.source_id,
        )
    )
    if (
        state is None
        or state.status != "HEALTHY"
        or state.change_cursor is None
        or state.scope_ref != os.environ.get("AI_BOX_DEMO_GDRIVE_FOLDER_ID", "").strip()
        or state.sync_generation != before.sync_generation + 1
        or result.sync_generation != state.sync_generation
        or result.change_cursor != state.change_cursor
    ):
        raise GoogleDriveDemoError("GDRIVE_CURSOR_INTEGRITY_FAILED")
    active = _validate_ready_documents(
        db, target=target, allow_extra_items=phase == "current-incremental"
    )
    if phase == "initial":
        if result.ready_files != 4 or before.item_count != 0:
            raise GoogleDriveDemoError("GDRIVE_INITIAL_SYNC_INCOMPLETE")
    elif phase == "incremental":
        changed = {
            document_id
            for document_id, version_id in active.items()
            if before.active_versions.get(document_id) != version_id
        }
        if len(changed) != 1 or result.ready_files != 1:
            raise GoogleDriveDemoError("GDRIVE_INCREMENTAL_CHANGE_NOT_OBSERVED")
        changed_document_id = next(iter(changed))
        prior_version_id = before.active_versions.get(changed_document_id)
        if prior_version_id is None:
            raise GoogleDriveDemoError("GDRIVE_INCREMENTAL_CHANGE_NOT_OBSERVED")
        current = db.get(DocumentVersion, active[changed_document_id])
        prior = db.get(DocumentVersion, prior_version_id)
        if current is None or prior is None or current.version_number <= prior.version_number:
            raise GoogleDriveDemoError("GDRIVE_INCREMENTAL_CHANGE_NOT_OBSERVED")
    elif phase == "current-incremental":
        if expected_item is None:
            raise GoogleDriveDemoError("GDRIVE_INCREMENTAL_CHANGE_NOT_OBSERVED")
        item = db.scalar(
            select(KnowledgeSourceItem).where(
                KnowledgeSourceItem.tenant_id == target.tenant.tenant_id,
                KnowledgeSourceItem.source_id == target.source.source_id,
                KnowledgeSourceItem.source_item_id == expected_item.source_item_id,
                KnowledgeSourceItem.status == "ACTIVE",
            )
        )
        version_id = active.get(expected_item.document_id)
        version = None if version_id is None else db.get(DocumentVersion, version_id)
        if (
            item is None
            or item.document_id != expected_item.document_id
            or version is None
            or not _single_expected_change_is_valid(
                before=before.active_versions,
                after=active,
                baseline=expected_item,
                current_source_version=item.source_version,
                current_version_number=version.version_number,
                ready_files=result.ready_files,
            )
        ):
            raise GoogleDriveDemoError("GDRIVE_INCREMENTAL_CHANGE_NOT_OBSERVED")
    completed = db.scalar(
        select(func.count())
        .select_from(Event)
        .where(
            Event.tenant_id == target.tenant.tenant_id,
            Event.event_type == "knowledge_source.sync_completed",
            Event.resource_type == "knowledge_source",
            Event.resource_id == str(target.source.source_id),
        )
    )
    if int(completed or 0) != before.completed_sync_events + 1:
        raise GoogleDriveDemoError("GDRIVE_SYNC_AUDIT_INCOMPLETE")
    return active


def _validate_consumed_initial_evidence(
    db,
    *,
    target: _DemoTarget,
    before: _SourceSnapshot,
    selected_folder_id: str,
) -> dict[uuid.UUID, uuid.UUID]:
    state = db.scalar(
        select(KnowledgeSourceSyncState).where(
            KnowledgeSourceSyncState.tenant_id == target.tenant.tenant_id,
            KnowledgeSourceSyncState.source_id == target.source.source_id,
        )
    )
    if (
        state is None
        or state.status != "HEALTHY"
        or state.change_cursor is None
        or state.change_cursor != before.cursor
        or state.sync_generation != 1
        or state.scope_kind != "GOOGLE_DRIVE_FOLDER"
        or state.scope_ref != selected_folder_id
        or before.sync_generation != 1
        or before.item_count != 4
        or before.completed_sync_events != 1
    ):
        raise GoogleDriveDemoError(
            "GDRIVE_PRIOR_ACCEPTANCE_EVIDENCE_INCOMPLETE"
        )
    active = _validate_ready_documents(db, target=target)
    if len(active) != 4 or active != before.active_versions:
        raise GoogleDriveDemoError(
            "GDRIVE_PRIOR_ACCEPTANCE_EVIDENCE_INCOMPLETE"
        )
    sync_events = tuple(
        db.scalars(
            select(Event)
            .where(
                Event.tenant_id == target.tenant.tenant_id,
                Event.event_type == "knowledge_source.sync_completed",
                Event.resource_type == "knowledge_source",
                Event.resource_id == str(target.source.source_id),
            )
            .order_by(Event.occurred_at, Event.event_id)
        )
    )
    if len(sync_events) != 1:
        raise GoogleDriveDemoError(
            "GDRIVE_PRIOR_ACCEPTANCE_EVIDENCE_INCOMPLETE"
        )
    payload = sync_events[0].payload
    if (
        payload.get("sync_generation") != 1
        or isinstance(payload.get("sync_generation"), bool)
        or payload.get("ready_files") != 4
        or isinstance(payload.get("ready_files"), bool)
        or payload.get("reconcile_required") != 0
        or isinstance(payload.get("reconcile_required"), bool)
        or payload.get("status") != "HEALTHY"
    ):
        raise GoogleDriveDemoError(
            "GDRIVE_PRIOR_ACCEPTANCE_EVIDENCE_INCOMPLETE"
        )
    return active


def _validate_current_state_evidence(
    db,
    *,
    target: _DemoTarget,
    before: _SourceSnapshot,
    selected_folder_id: str,
) -> dict[uuid.UUID, uuid.UUID]:
    """Validate an existing healthy generation without syncing or mutating Drive."""
    state = db.scalar(
        select(KnowledgeSourceSyncState).where(
            KnowledgeSourceSyncState.tenant_id == target.tenant.tenant_id,
            KnowledgeSourceSyncState.source_id == target.source.source_id,
        )
    )
    if (
        state is None
        or state.status != "HEALTHY"
        or state.last_error_code is not None
        or state.change_cursor is None
        or state.change_cursor != before.cursor
        or state.scope_kind != "GOOGLE_DRIVE_FOLDER"
        or state.scope_ref != selected_folder_id
        or before.cursor is None
        or before.sync_generation < 1
        or before.item_count < 4
        or before.completed_sync_events < 1
    ):
        raise GoogleDriveDemoError("GDRIVE_CURRENT_STATE_INCOMPLETE")
    active = _validate_ready_documents(db, target=target, allow_extra_items=True)
    if len(active) != before.item_count or active != before.active_versions:
        raise GoogleDriveDemoError("GDRIVE_CURRENT_STATE_INCOMPLETE")
    latest_event = db.scalar(
        select(Event)
        .where(
            Event.tenant_id == target.tenant.tenant_id,
            Event.event_type == "knowledge_source.sync_completed",
            Event.resource_type == "knowledge_source",
            Event.resource_id == str(target.source.source_id),
        )
        .order_by(Event.occurred_at.desc(), Event.event_id.desc())
        .limit(1)
    )
    payload = None if latest_event is None else latest_event.payload
    if latest_event is None:
        raise GoogleDriveDemoError("GDRIVE_CURRENT_STATE_INCOMPLETE")
    pending_deletes = _validate_current_sync_event_payload(
        payload,
        sync_generation=before.sync_generation,
        active_item_count=before.item_count,
    )
    if pending_deletes:
        pending_items = db.scalar(
            select(func.count())
            .select_from(KnowledgeSourceItem)
            .where(
                KnowledgeSourceItem.tenant_id == target.tenant.tenant_id,
                KnowledgeSourceItem.source_id == target.source.source_id,
                KnowledgeSourceItem.status == "RECONCILE_REQUIRED",
            )
        )
        if (
            int(pending_items or 0) != 0
            or state.updated_at <= latest_event.occurred_at
        ):
            raise GoogleDriveDemoError("GDRIVE_CURRENT_STATE_INCOMPLETE")
        source_item_ids = {
            str(item_id)
            for item_id in db.scalars(
                select(KnowledgeSourceItem.source_item_mapping_id).where(
                    KnowledgeSourceItem.tenant_id == target.tenant.tenant_id,
                    KnowledgeSourceItem.source_id == target.source.source_id,
                )
            )
        }
        confirmations = db.scalars(
            select(Event).where(
                Event.tenant_id == target.tenant.tenant_id,
                Event.event_type == "knowledge_source.item_delete_confirmed",
                Event.resource_type == "knowledge_source_item",
                Event.resource_id.in_(source_item_ids),
                Event.occurred_at > latest_event.occurred_at,
            )
        )
        confirmed_items = {
            event.resource_id
            for event in confirmations
            if event.resource_id in source_item_ids
            and event.occurred_at > latest_event.occurred_at
        }
        if len(confirmed_items) < pending_deletes:
            raise GoogleDriveDemoError("GDRIVE_CURRENT_STATE_INCOMPLETE")
    return active


def _validate_current_sync_event_payload(
    payload: object,
    *,
    sync_generation: int,
    active_item_count: int,
) -> int:
    """Accept a full or no-op sync event for an already current source."""
    if not isinstance(payload, dict):
        raise GoogleDriveDemoError("GDRIVE_CURRENT_STATE_INCOMPLETE")
    event_generation = payload.get("sync_generation")
    ready_files = payload.get("ready_files")
    reconcile_required = payload.get("reconcile_required")
    if (
        isinstance(event_generation, bool)
        or event_generation != sync_generation
        or isinstance(ready_files, bool)
        or not isinstance(ready_files, int)
        or not 0 <= ready_files <= active_item_count
        or isinstance(reconcile_required, bool)
        or not isinstance(reconcile_required, int)
        or reconcile_required < 0
        or payload.get("status")
        != ("DEGRADED" if reconcile_required else "HEALTHY")
    ):
        raise GoogleDriveDemoError("GDRIVE_CURRENT_STATE_INCOMPLETE")
    return reconcile_required


class _RuntimeMustNotBeCalled:
    def resolve(self, *args, **kwargs):
        del args, kwargs
        raise GoogleDriveDemoError("runtime called for denied query")


def _execute_denied_probe(session_factory, *, target: _DemoTarget) -> None:
    guard = _RuntimeMustNotBeCalled()
    with session_factory() as db:
        turn = ConversationQueryService.execute(
            db,
            context=target.denied_context,
            request=ConversationQueryRequest(
                knowledge_base_id=target.knowledge_base.knowledge_base_id,
                question="請回答這個未授權知識庫的內容。",
            ),
            retrieval_provider=guard,
            workflow_provider=guard,
        )
        if turn.message.answer_status is not AnswerStatus.DENIED or turn.citations:
            raise GoogleDriveDemoError("GDRIVE_PERMISSION_DENIAL_FAILED")
        event = db.scalar(
            select(Event)
            .where(
                Event.tenant_id == target.tenant.tenant_id,
                Event.actor_id == target.denied_context.user.user_id,
                Event.event_type == "permission.denied",
                Event.resource_type == "knowledge_base",
                Event.resource_id == str(target.knowledge_base.knowledge_base_id),
            )
            .order_by(Event.occurred_at.desc())
            .limit(1)
        )
        if (
            event is None
            or event.payload.get("requested_scope") != "KNOWLEDGE_QUERY"
            or event.payload.get("knowledge_base_id")
            != str(target.knowledge_base.knowledge_base_id)
        ):
            raise GoogleDriveDemoError("GDRIVE_PERMISSION_DENIED_AUDIT_FAILED")


def _execute_qna_probe(session_factory, *, target: _DemoTarget, settings, secret_store) -> None:
    if not target.answer_runtime_available:
        raise GoogleDriveDemoError("ANSWER_RUNTIME_UNAVAILABLE")
    retrieval_provider = DifyRetrievalAdapterProvider(
        secret_store=secret_store,
        base_url=settings.dify_internal_url,
        timeout_seconds=30,
    )
    workflow_provider = DifyAnswerWorkflowProvider(
        secret_store=secret_store,
        base_url=settings.dify_internal_url,
        timeout_seconds=120,
    )
    with session_factory() as db:
        turn = ConversationQueryService.execute(
            db,
            context=target.owner_context,
            request=ConversationQueryRequest(
                knowledge_base_id=target.knowledge_base.knowledge_base_id,
                question=_GDRIVE_ACCEPTANCE_QUESTION,
            ),
            retrieval_provider=retrieval_provider,
            workflow_provider=workflow_provider,
        )
        if (
            turn.message.answer_status not in {AnswerStatus.ANSWERED, AnswerStatus.PARTIAL}
            or not turn.message.content.strip()
            or not turn.citations
        ):
            raise GoogleDriveDemoError("GDRIVE_QNA_FAILED")
        current_versions = set(
            db.scalars(
                select(Document.active_document_version_id).where(
                    Document.tenant_id == target.tenant.tenant_id,
                    Document.source_id == target.source.source_id,
                    Document.lifecycle_status == "ACTIVE",
                    Document.active_document_version_id.is_not(None),
                )
            )
        )
        if any(
            citation.source_id != target.source.source_id
            or citation.document_version_id not in current_versions
            for citation in turn.citations
        ):
            raise GoogleDriveDemoError("GDRIVE_CITATION_FAILED")


def _validate_auth_failure(
    db,
    *,
    target: _DemoTarget,
    before: _SourceSnapshot,
) -> None:
    state = db.scalar(
        select(KnowledgeSourceSyncState).where(
            KnowledgeSourceSyncState.tenant_id == target.tenant.tenant_id,
            KnowledgeSourceSyncState.source_id == target.source.source_id,
        )
    )
    after = _snapshot_source_state(db, target=target)
    if (
        state is None
        or state.status != "AUTH_REQUIRED"
        or state.last_error_code != "GOOGLE_DRIVE:OAUTH_REFRESH_REVOKED"
        or after.cursor != before.cursor
        or after.sync_generation != before.sync_generation
        or after.active_versions != before.active_versions
    ):
        raise GoogleDriveDemoError("GDRIVE_AUTH_FAILURE_NOT_FAIL_CLOSED")


def _validate_prior_gate_facts(facts: _PriorAcceptanceFacts) -> None:
    expected_sync = ((1, 4), (2, 1))
    actual_sync = tuple(
        (event.sync_generation, event.ready_files) for event in facts.sync_events
    )
    if (
        facts.sync_generation != 2
        or actual_sync != expected_sync
        or tuple(sorted(facts.version_counts)) != (1, 1, 1, 2)
    ):
        raise GoogleDriveDemoError("GDRIVE_PRIOR_ACCEPTANCE_EVIDENCE_INCOMPLETE")
    second_sync_at = facts.sync_events[1].occurred_at
    timestamps = (
        second_sync_at,
        *facts.citation_times,
        *facts.denial_times,
    )
    if any(value.tzinfo is None or value.utcoffset() is None for value in timestamps):
        raise GoogleDriveDemoError("GDRIVE_PRIOR_ACCEPTANCE_EVIDENCE_INCOMPLETE")
    if not any(value >= second_sync_at for value in facts.citation_times) or not any(
        value >= second_sync_at for value in facts.denial_times
    ):
        raise GoogleDriveDemoError("GDRIVE_PRIOR_ACCEPTANCE_EVIDENCE_INCOMPLETE")


def _validate_prior_acceptance_evidence(db, *, target: _DemoTarget) -> None:
    state = _snapshot_source_state(db, target=target)
    active = _validate_ready_documents(db, target=target)
    sync_events = tuple(
        db.scalars(
            select(Event)
            .where(
                Event.tenant_id == target.tenant.tenant_id,
                Event.event_type == "knowledge_source.sync_completed",
                Event.resource_type == "knowledge_source",
                Event.resource_id == str(target.source.source_id),
            )
            .order_by(Event.occurred_at, Event.event_id)
        )
    )
    parsed_sync_events: list[_PriorSyncEvidence] = []
    for event in sync_events:
        generation = event.payload.get("sync_generation")
        ready_files = event.payload.get("ready_files")
        if (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or isinstance(ready_files, bool)
            or not isinstance(ready_files, int)
        ):
            raise GoogleDriveDemoError(
                "GDRIVE_PRIOR_ACCEPTANCE_EVIDENCE_INCOMPLETE"
            )
        parsed_sync_events.append(
            _PriorSyncEvidence(generation, ready_files, event.occurred_at)
        )
    version_counts = tuple(
        db.scalars(
            select(func.count(DocumentVersion.document_version_id))
            .join(Document, Document.document_id == DocumentVersion.document_id)
            .where(
                Document.tenant_id == target.tenant.tenant_id,
                Document.source_id == target.source.source_id,
                Document.lifecycle_status == "ACTIVE",
            )
            .group_by(Document.document_id)
        )
    )
    citation_times = tuple(
        db.scalars(
            select(MessageCitation.created_at)
            .join(
                Message,
                (Message.tenant_id == MessageCitation.tenant_id)
                & (Message.message_id == MessageCitation.message_id),
            )
            .where(
                MessageCitation.tenant_id == target.tenant.tenant_id,
                MessageCitation.source_id == target.source.source_id,
                MessageCitation.document_version_id.in_(tuple(active.values())),
                Message.answer_status.in_(
                    (AnswerStatus.ANSWERED.value, AnswerStatus.PARTIAL.value)
                ),
            )
        )
    )
    denial_times = tuple(
        db.scalars(
            select(Event.occurred_at).where(
                Event.tenant_id == target.tenant.tenant_id,
                Event.actor_id == target.denied_context.user.user_id,
                Event.event_type == "permission.denied",
                Event.resource_type == "knowledge_base",
                Event.resource_id == str(target.knowledge_base.knowledge_base_id),
                Event.payload["requested_scope"].astext == "KNOWLEDGE_QUERY",
                Event.payload["knowledge_base_id"].astext
                == str(target.knowledge_base.knowledge_base_id),
            )
        )
    )
    _validate_prior_gate_facts(
        _PriorAcceptanceFacts(
            sync_generation=state.sync_generation,
            sync_events=tuple(parsed_sync_events),
            version_counts=tuple(int(value) for value in version_counts),
            citation_times=citation_times,
            denial_times=denial_times,
        )
    )


def run_google_drive_demo() -> str:
    reject_raw_oauth_environment()
    started_at = datetime.now(timezone.utc)
    monotonic_start = time.monotonic()
    settings = get_runtime_ingestion_worker_settings()
    source_commit_sha = _validated_source_commit(
        os.environ.get("AI_BOX_SOURCE_COMMIT_SHA", "")
    )
    if settings.source_commit_sha != source_commit_sha:
        raise GoogleDriveDemoError("SOURCE_SHA_MISMATCH")
    expected_source_commit = _validated_source_commit(
        os.environ.get("AI_BOX_DEMO_SOURCE_COMMIT_SHA", "")
    )
    if source_commit_sha != expected_source_commit:
        raise GoogleDriveDemoError("SOURCE_SHA_MISMATCH")
    phase = _required_phase()
    tenant_id = _required_uuid_environment("AI_BOX_DEMO_TENANT_ID")
    deployment_id = _required_uuid_environment("AI_BOX_DEMO_DEPLOYMENT_ID")
    source_id = _required_uuid_environment("AI_BOX_DEMO_GDRIVE_SOURCE_ID")
    selected_folder_id = _required_drive_identifier("AI_BOX_DEMO_GDRIVE_FOLDER_ID")
    owner_membership_id = _required_uuid_environment("AI_BOX_DEMO_OWNER_MEMBERSHIP_ID")
    denied_membership_id = _required_uuid_environment("AI_BOX_DEMO_DENIED_MEMBERSHIP_ID")
    session_factory = sessionmaker(
        bind=create_engine(settings.database_url, pool_pre_ping=True, future=True),
        autoflush=False,
        expire_on_commit=False,
    )
    secret_store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())

    with session_factory() as db:
        target = _preflight_target(
            db,
            tenant_id=tenant_id,
            deployment_id=deployment_id,
            source_id=source_id,
            selected_folder_id=selected_folder_id,
            owner_membership_id=owner_membership_id,
            denied_membership_id=denied_membership_id,
            configured_deployment_mode=settings.deployment_mode,
        )
        before = _snapshot_source_state(db, target=target)

    consumed_initial_resume = False
    if phase == "initial":
        fresh_initial = (
            before.cursor is None
            and before.sync_generation == 0
            and before.item_count == 0
        )
        consumed_initial_resume = (
            before.cursor is not None
            and before.sync_generation == 1
            and before.item_count == 4
        )
        if not fresh_initial and not consumed_initial_resume:
            raise GoogleDriveDemoError("GDRIVE_INITIAL_STATE_ALREADY_CONSUMED")
        if consumed_initial_resume:
            with session_factory() as db:
                _validate_consumed_initial_evidence(
                    db,
                    target=target,
                    before=before,
                    selected_folder_id=selected_folder_id,
                )
    if phase == "incremental" and (
        before.cursor is None or before.sync_generation != 1 or before.item_count != 4
    ):
        raise GoogleDriveDemoError("GDRIVE_PRIOR_ACCEPTANCE_EVIDENCE_INCOMPLETE")
    expected_item = None
    if phase == "auth-failure" and (
        before.cursor is None or before.sync_generation != 2 or before.item_count != 4
    ):
        raise GoogleDriveDemoError("GDRIVE_PRIOR_ACCEPTANCE_EVIDENCE_INCOMPLETE")
    if phase == "auth-failure":
        with session_factory() as db:
            _validate_prior_acceptance_evidence(db, target=target)
    if phase in {"current", "current-incremental"}:
        with session_factory() as db:
            _validate_current_state_evidence(
                db,
                target=target,
                before=before,
                selected_folder_id=selected_folder_id,
            )
            if phase == "current-incremental":
                expected_item = _expected_incremental_item(
                    db,
                    target=target,
                    source_item_id=_required_drive_identifier(
                        "AI_BOX_DEMO_GDRIVE_CHANGED_FILE_ID"
                    ),
                )

    sync_result = None
    if not consumed_initial_resume and phase != "current":
        normalizer = _build_normalizer(settings)
        with session_factory() as db:
            runtime_adapter = _build_runtime_adapter(
                db,
                target=target,
                secret_store=secret_store,
                settings=settings,
            )
            try:
                sync_result = GoogleDriveSyncService.sync_once(
                    db,
                    tenant_id=tenant_id,
                    source_id=source_id,
                    selected_folder_id=selected_folder_id,
                    actor_membership_id=owner_membership_id,
                    secret_store=secret_store,
                    normalizer=normalizer,
                    runtime_adapter=runtime_adapter,
                    scratch_directory=settings.runtime_ingestion_scratch_root,
                    max_file_bytes=52_428_800,
                    configured_deployment_mode=settings.deployment_mode,
                    app_version=settings.app_version,
                    source_commit_sha=source_commit_sha,
                    activation_probe_attempts=5,
                    activation_poll_interval_seconds=1,
                )
            except GoogleDriveSyncFailed as exc:
                if (
                    phase != "auth-failure"
                    or exc.code is not GoogleDriveSyncErrorCode.OAUTH_REFRESH_REVOKED
                ):
                    raise GoogleDriveDemoError("GDRIVE_SYNC_FAILED") from None
                sync_result = None

    if phase == "auth-failure":
        if sync_result is not None:
            raise GoogleDriveDemoError("GDRIVE_LIVE_AUTH_REVOCATION_ACTION_REQUIRED")
        with session_factory() as db:
            _validate_auth_failure(db, target=target, before=before)
            _validate_prior_acceptance_evidence(db, target=target)
        finished_at = datetime.now(timezone.utc)
        return canonical_receipt(
            build_pass_receipt(
                source_commit_sha=source_commit_sha,
                started_at=started_at,
                finished_at=finished_at,
                duration_seconds=int(time.monotonic() - monotonic_start),
                gates={name: "PASS" for name in _GATE_NAMES},
            )
        )

    if not consumed_initial_resume and phase != "current":
        with session_factory() as db:
            _validate_sync_result(
                db,
                target=target,
                before=before,
                result=sync_result,
                phase=phase,
                expected_item=expected_item,
            )
    _execute_denied_probe(session_factory, target=target)
    completed_gates = {
        "cursor_integrity": "PASS",
        "four_format_ready": "PASS",
        "permission_denial": "PASS",
        "permission_denied_audit": "PASS",
        "sync_audit": "PASS",
    }
    if phase == "initial":
        completed_gates["initial_sync"] = "PASS"
    elif phase in {"incremental", "current-incremental"}:
        completed_gates["incremental_sync"] = "PASS"
        if phase == "current-incremental":
            completed_gates["initial_sync"] = "NOT_EXECUTED"
    else:
        completed_gates.update(
            {"initial_sync": "NOT_EXECUTED", "incremental_sync": "NOT_EXECUTED"}
        )
    try:
        _execute_qna_probe(
            session_factory,
            target=target,
            settings=settings,
            secret_store=secret_store,
        )
    except GoogleDriveDemoError as exc:
        if str(exc) != "ANSWER_RUNTIME_UNAVAILABLE":
            raise
        completed_gates.update({"qna": "NOT_EXECUTED", "citation": "NOT_EXECUTED"})
        return canonical_receipt(
            build_blocked_receipt(
                source_commit_sha=source_commit_sha,
                phase=phase,
                stop_code="ANSWER_RUNTIME_UNAVAILABLE",
                completed_gates=completed_gates,
            )
        )
    # This probe checks transport, answer presence and citation ownership, not factual correctness.
    completed_gates.update({"qna": "UNVERIFIED", "citation": "PASS"})
    stop_code = {
        "initial": "WAITING_FOR_OPERATOR_INCREMENTAL_CHANGE",
        "incremental": "GDRIVE_LIVE_AUTH_REVOCATION_ACTION_REQUIRED",
        "current": "GDRIVE_CURRENT_READBACK_ONLY",
        "current-incremental": "GDRIVE_LIVE_AUTH_REVOCATION_ACTION_REQUIRED",
    }[phase]
    return canonical_receipt(
        build_blocked_receipt(
            source_commit_sha=source_commit_sha,
            phase=phase,
            stop_code=stop_code,
            completed_gates=completed_gates,
        )
    )


def main() -> None:
    source_commit = os.environ.get("AI_BOX_DEMO_SOURCE_COMMIT_SHA", "")
    phase = os.environ.get("AI_BOX_DEMO_GDRIVE_PHASE", "")
    try:
        encoded = run_google_drive_demo()
    except GoogleDriveDemoError as exc:
        stop_code = str(exc)
        if _SAFE_STOP_CODE.fullmatch(stop_code) is None:
            stop_code = "GDRIVE_RUNNER_INVALID_INPUT"
        try:
            encoded = canonical_receipt(
                build_blocked_receipt(
                    source_commit_sha=source_commit,
                    phase=phase,
                    stop_code=stop_code,
                    completed_gates={},
                )
            )
        except GoogleDriveDemoError:
            raise SystemExit("DEMO-GDRIVE runner input is invalid") from None
    print(encoded)
    if json.loads(encoded)["status"] != "PASS":
        raise SystemExit(3)


if __name__ == "__main__":
    main()
