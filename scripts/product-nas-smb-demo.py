#!/usr/bin/env python3
from __future__ import annotations

import json
import hashlib
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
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
from app.conversation_query_service import ConversationQueryRequest, ConversationQueryService
from app.dify_runtime_adapter import DifyKnowledgeRuntimeAdapter
from app.docling_evidence_normalizer import DoclingEvidenceNormalizer, FixedDoclingBackend, LocalArtifactPreflight
from app.knowledge_permission_scope import (
    KnowledgePermissionScopeService,
    KnowledgeScopeDecision,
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
    MembershipRole,
    Role,
    Tenant,
    TenantMembership,
    User,
    secret_records,
)
from app.nas_smb_cifs_mount import (
    CifsMountError,
    CifsMountProfile,
    mounted_cifs_share,
    require_private_mount_namespace,
)
from app.nas_smb_hero_profile import (
    NAS_SMB_HERO_APPROVED_IPV4,
    NAS_SMB_HERO_SCOPE_REF,
    NAS_SMB_HERO_SHARE_NAME,
)
from app.nas_smb_mounted_share_adapter import (
    MaterializedShareSnapshot,
    MountedShareAdapter,
    MountedShareError,
)
from app.nas_smb_sync_service import (
    NasSmbSyncFailed,
    NasSmbSyncResult,
    NasSmbSyncService,
)
from app.pgqueuer_runtime import PgQueuerBackgroundJobDispatcher
from app.runtime_binding import RuntimeBindingAdapterFactory, RuntimeBindingError, RuntimeBindingResolver
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore
from app.secure_retrieval_service import DifyRetrievalAdapterProvider


class NasSmbDemoError(RuntimeError):
    pass


_FRESH_PHASES = frozenset({"initial", "incremental", "confirmed-delete"})
_CURRENT_SOURCE_PHASES = frozenset(
    {"current-baseline", "current-incremental", "current-confirmed-delete"}
)
_CURRENT_BASELINE_RECOVERY_PHASE = "current-baseline-recovery"
_CURRENT_BASELINE_RECOVERY_KIND = "CURRENT_BASELINE_POST_SYNC_DENIAL_RECOVERY_V1"
_CURRENT_CONFIRMED_DELETE_RECOVERY_PHASE = "current-confirmed-delete-recovery"
_CURRENT_CONFIRMED_DELETE_RECOVERY_KIND = (
    "CURRENT_CONFIRMED_DELETE_POST_SYNC_VALIDATION_RECOVERY_V1"
)
_PHASES = _FRESH_PHASES | _CURRENT_SOURCE_PHASES | {
    _CURRENT_BASELINE_RECOVERY_PHASE,
    _CURRENT_CONFIRMED_DELETE_RECOVERY_PHASE,
}
_CURRENT_SOURCE_BASE_GENERATION = 3
_CURRENT_SOURCE_BASE_PATHS = frozenset(
    {"/policy.pdf", "/handbook.docx", "/terms.xlsx"}
)
_CURRENT_SOURCE_TRANSIENT_PATH = "/aibox-434e325-current.pptx"
_CONTINUATION_PREVIOUS_PHASE = {
    "current-incremental": "current-baseline",
    "current-confirmed-delete": "current-incremental",
}
_CONTINUATION_NEXT_PHASE = {
    "current-baseline": "current-incremental",
    "current-incremental": "current-confirmed-delete",
    "current-confirmed-delete": "COMPLETE",
}
_SOURCE_COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}\Z")
_SAFE_STOP_CODE = re.compile(r"[A-Z][A-Z0-9_]{2,96}\Z")
_MOUNTPOINT = Path("/run/aibox/nas-smb")
_SUPPORTED_MEDIA_TYPES = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }
)
_GATE_NAMES = frozenset(
    {
        "initial_sync",
        "four_format_ready",
        "incremental_sync",
        "confirmed_delete",
        "qna",
        "citation",
        "permission_denial",
        "permission_denied_audit",
        "sync_audit",
    }
)
_CONTINUATION_GATE_NAMES = frozenset(
    {
        "current_source_baseline",
        "current_source_incremental",
        "current_source_confirmed_delete",
        "qna",
        "citation",
        "permission_denial",
        "permission_denied_audit",
        "sync_audit",
    }
)


@dataclass(frozen=True)
class _DemoTarget:
    tenant: Tenant
    deployment: Deployment
    source: KnowledgeSource
    knowledge_base: KnowledgeBase
    owner_context: AIBoxIdentityContext
    qna_context: AIBoxIdentityContext
    denied_context: AIBoxIdentityContext
    credential_ref: uuid.UUID
    answer_runtime_available: bool


@dataclass(frozen=True)
class _Snapshot:
    generation: int
    cursor: str | None
    active_versions: Mapping[uuid.UUID, uuid.UUID]
    active_items: int
    completed_sync_events: int
    active_versions_by_path: Mapping[str, uuid.UUID] = field(default_factory=dict)


@dataclass(frozen=True)
class _ConfirmedDeleteHistoricalEvidence:
    prior_receipt_sha256: str
    prior_phase_chain_fingerprint: str
    failed_receipt_sha256: str
    failed_recovery_attempt_1_source_sha: str
    failed_recovery_attempt_1_receipt_sha256: str
    failed_recovery_attempt_2_source_sha: str
    failed_recovery_attempt_2_receipt_sha256: str
    base_version_aggregate: str
    prior_transient_version_digest: str


@dataclass(frozen=True)
class _ConfirmedDeleteRecoveryProof:
    snapshot: _Snapshot
    base_version_aggregate: str
    prior_transient_version_digest: str
    gen6_sync_event_payload_sha256: str
    terminal_state_fingerprint: str


@dataclass(frozen=True)
class _RecoveryActorAuthorityProof:
    operator_actor_fingerprint: str
    qna_actor_fingerprint: str
    denied_actor_fingerprint: str
    qna_scope_fingerprint: str
    denied_scope_fingerprint: str
    actor_authority_fingerprint: str


def validated_phase(value: str) -> str:
    if value not in _PHASES:
        raise NasSmbDemoError("NAS_DEMO_PHASE_INVALID")
    return value


def _validate_phase_precondition(before: _Snapshot, phase: str) -> None:
    if phase in _FRESH_PHASES:
        expected_generation = {
            "initial": 0,
            "incremental": 1,
            "confirmed-delete": 2,
        }[phase]
        has_ready_version = bool(before.active_versions)
        if (
            before.generation != expected_generation
            or (phase == "initial") == has_ready_version
        ):
            raise NasSmbDemoError("NAS_DEMO_PRIOR_EVIDENCE_INCOMPLETE")
        return

    expected_generation = {
        "current-baseline": _CURRENT_SOURCE_BASE_GENERATION,
        "current-incremental": _CURRENT_SOURCE_BASE_GENERATION + 1,
        "current-confirmed-delete": _CURRENT_SOURCE_BASE_GENERATION + 2,
    }[phase]
    expected_paths = set(_CURRENT_SOURCE_BASE_PATHS)
    if phase != "current-baseline":
        expected_paths.add(_CURRENT_SOURCE_TRANSIENT_PATH)
    if (
        before.generation != expected_generation
        or before.active_items != len(expected_paths)
        or set(before.active_versions_by_path) != expected_paths
        or len(before.active_versions) != len(expected_paths)
    ):
        raise NasSmbDemoError("NAS_DEMO_PRIOR_EVIDENCE_INCOMPLETE")


def _validated_source_commit(value: object) -> str:
    if not isinstance(value, str) or _SOURCE_COMMIT_PATTERN.fullmatch(value) is None:
        raise NasSmbDemoError("SOURCE_SHA_INVALID")
    return value


def _utc_text(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise NasSmbDemoError("TIMESTAMP_INVALID")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _validated_gates(gates: Mapping[str, str], *, require_pass: bool) -> dict[str, str]:
    if set(gates) != _GATE_NAMES:
        raise NasSmbDemoError("receipt requires the exact gate set")
    normalized = dict(sorted(gates.items()))
    if require_pass and any(value != "PASS" for value in normalized.values()):
        raise NasSmbDemoError("all gates must pass")
    if any(value not in {"PASS", "NOT_EXECUTED"} for value in normalized.values()):
        raise NasSmbDemoError("gate status is invalid")
    return normalized


def build_pass_receipt(
    *,
    source_commit_sha: str,
    started_at: datetime,
    finished_at: datetime,
    duration_seconds: int,
    gates: Mapping[str, str],
) -> dict[str, object]:
    if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, int) or duration_seconds < 0:
        raise NasSmbDemoError("duration is invalid")
    return {
        "format": "AI_BOX_DEMO_NAS_SMB_RECEIPT",
        "version": 1,
        "plan_item": "DEMO-NAS",
        "status": "PASS",
        "source_commit_sha": _validated_source_commit(source_commit_sha),
        "deployment_mode": "CUSTOMER_OWNED_CLOUD_PRIVATE",
        "runtime": "DIFY",
        "runtime_version": "1.17.0",
        **_validated_gates(gates, require_pass=True),
        "started_at": _utc_text(started_at),
        "finished_at": _utc_text(finished_at),
        "duration_seconds": duration_seconds,
    }


def build_continuation_pass_receipt(
    *,
    source_commit_sha: str,
    started_at: datetime,
    finished_at: datetime,
    duration_seconds: int,
    gates: Mapping[str, str],
    continuation_chain: Mapping[str, object],
) -> dict[str, object]:
    if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, int) or duration_seconds < 0:
        raise NasSmbDemoError("duration is invalid")
    if set(gates) != _CONTINUATION_GATE_NAMES:
        raise NasSmbDemoError("receipt requires the exact continuation gate set")
    normalized = dict(sorted(gates.items()))
    if any(value != "PASS" for value in normalized.values()):
        raise NasSmbDemoError("all continuation gates must pass")
    if (
        continuation_chain.get("phase") != "current-confirmed-delete"
        or continuation_chain.get("chain_depth") != 3
        or continuation_chain.get("next_phase") != "COMPLETE"
    ):
        raise NasSmbDemoError("continuation chain is incomplete")
    return {
        "format": "AI_BOX_DEMO_NAS_SMB_CURRENT_SOURCE_CONTINUATION_RECEIPT",
        "version": 1,
        "plan_item": "DEMO-NAS",
        "status": "PASS",
        "source_commit_sha": _validated_source_commit(source_commit_sha),
        "deployment_mode": "CUSTOMER_OWNED_CLOUD_PRIVATE",
        "runtime": "DIFY",
        "runtime_version": "1.17.0",
        "true_initial_sync_this_run": "NOT_EXECUTED",
        **dict(continuation_chain),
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
    continuation_chain: Mapping[str, object] | None = None,
) -> dict[str, object]:
    phase = validated_phase(phase)
    is_baseline_recovery = phase == _CURRENT_BASELINE_RECOVERY_PHASE
    is_confirmed_delete_recovery = (
        phase == _CURRENT_CONFIRMED_DELETE_RECOVERY_PHASE
    )
    is_recovery = is_baseline_recovery or is_confirmed_delete_recovery
    allowed_gates = (
        _CONTINUATION_GATE_NAMES
        if phase in _CURRENT_SOURCE_PHASES or is_recovery
        else _GATE_NAMES
    )
    if _SAFE_STOP_CODE.fullmatch(stop_code) is None or not set(completed_gates) <= allowed_gates:
        raise NasSmbDemoError("blocked receipt is invalid")
    receipt = {
        "format": (
            "AI_BOX_DEMO_NAS_SMB_CURRENT_SOURCE_RECOVERY_CLOSURE_RECEIPT"
            if is_confirmed_delete_recovery
            else "AI_BOX_DEMO_NAS_SMB_CURRENT_SOURCE_RECOVERY_RECEIPT"
            if is_baseline_recovery
            else (
                "AI_BOX_DEMO_NAS_SMB_CURRENT_SOURCE_CONTINUATION_RECEIPT"
                if phase in _CURRENT_SOURCE_PHASES
                else "AI_BOX_DEMO_NAS_SMB_RECEIPT"
            )
        ),
        "version": 1,
        "plan_item": "DEMO-NAS",
        "status": "BLOCKED",
        "source_commit_sha": _validated_source_commit(source_commit_sha),
        "phase": phase,
        "stop_code": stop_code,
        "completed_gates": dict(sorted(completed_gates.items())),
    }
    if phase in _CURRENT_SOURCE_PHASES or is_recovery:
        receipt["true_initial_sync_this_run"] = "NOT_EXECUTED"
        if continuation_chain is not None and not is_recovery:
            receipt.update(continuation_chain)
    return receipt


def _validate_failed_current_baseline_receipt(
    raw_receipt: str,
    *,
    failed_source_commit_sha: str,
) -> str:
    failed_source_commit_sha = _validated_source_commit(failed_source_commit_sha)
    try:
        receipt = json.loads(raw_receipt)
    except (TypeError, json.JSONDecodeError):
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_RECEIPT_INVALID") from None
    required = {
        "format",
        "version",
        "plan_item",
        "status",
        "source_commit_sha",
        "phase",
        "stop_code",
        "completed_gates",
        "true_initial_sync_this_run",
    }
    if (
        not isinstance(receipt, dict)
        or set(receipt) != required
        or canonical_receipt(receipt) != raw_receipt
        or receipt["format"]
        != "AI_BOX_DEMO_NAS_SMB_CURRENT_SOURCE_CONTINUATION_RECEIPT"
        or receipt["version"] != 1
        or receipt["plan_item"] != "DEMO-NAS"
        or receipt["status"] != "BLOCKED"
        or receipt["source_commit_sha"] != failed_source_commit_sha
        or receipt["phase"] != "current-baseline"
        or receipt["stop_code"] != "NAS_DEMO_PERMISSION_DENIAL_FAILED"
        or receipt["completed_gates"] != {}
        or receipt["true_initial_sync_this_run"] != "NOT_EXECUTED"
    ):
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_RECEIPT_INVALID")
    return hashlib.sha256(raw_receipt.encode("utf-8")).hexdigest()


def build_current_baseline_recovery_receipt(
    *,
    source_commit_sha: str,
    failed_source_commit_sha: str,
    operation_id: uuid.UUID,
    after: _Snapshot,
    failed_receipt_sha256: str,
) -> dict[str, object]:
    source_commit_sha = _validated_source_commit(source_commit_sha)
    failed_source_commit_sha = _validated_source_commit(failed_source_commit_sha)
    if failed_source_commit_sha == source_commit_sha:
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_SOURCE_SHA_INVALID")
    if after.generation != _CURRENT_SOURCE_BASE_GENERATION + 1:
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_STATE_INVALID")
    if re.fullmatch(r"[0-9a-f]{64}", failed_receipt_sha256) is None:
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_RECEIPT_INVALID")
    operation_fingerprint = _operation_fingerprint(operation_id)
    base_version_aggregate = _base_version_aggregate(after)
    transient_version_digest = _transient_version_digest(after)
    chain_root = _sha256_json(
        {
            "source_commit_sha": source_commit_sha,
            "failed_source_commit_sha": failed_source_commit_sha,
            "operation_fingerprint": operation_fingerprint,
            "base_version_aggregate": base_version_aggregate,
            "failed_receipt_sha256": failed_receipt_sha256,
            "recovery_kind": _CURRENT_BASELINE_RECOVERY_KIND,
        }
    )
    chain: dict[str, object] = {
        "recovery_kind": _CURRENT_BASELINE_RECOVERY_KIND,
        "recovered_phase": "current-baseline",
        "failed_source_commit_sha": failed_source_commit_sha,
        "failed_receipt_sha256": failed_receipt_sha256,
        "operation_fingerprint": operation_fingerprint,
        "phase": _CURRENT_BASELINE_RECOVERY_PHASE,
        "before_generation": _CURRENT_SOURCE_BASE_GENERATION,
        "after_generation": _CURRENT_SOURCE_BASE_GENERATION + 1,
        "base_version_aggregate": base_version_aggregate,
        "transient_version_digest": transient_version_digest,
        "chain_root": chain_root,
        "chain_depth": 1,
        "prior_chain_fingerprint": f"RECOVERY:{failed_receipt_sha256}",
        "next_phase": "current-incremental",
    }
    chain["phase_chain_fingerprint"] = _sha256_json(
        {"source_commit_sha": source_commit_sha, **chain}
    )
    return {
        "format": "AI_BOX_DEMO_NAS_SMB_CURRENT_SOURCE_RECOVERY_RECEIPT",
        "version": 1,
        "plan_item": "DEMO-NAS",
        "status": "BLOCKED",
        "source_commit_sha": source_commit_sha,
        "true_initial_sync_this_run": "NOT_EXECUTED",
        **chain,
        "current_source_baseline": "PASS",
        "permission_denial": "PASS",
        "permission_denied_audit": "PASS",
        "qna": "PASS",
        "citation": "PASS",
        "sync_audit": "PASS",
        "stop_code": "WAITING_FOR_OPERATOR_CURRENT_INCREMENTAL_CHANGE",
    }


def _validate_confirmed_delete_recovery_receipts(
    *,
    raw_prior_receipt: str,
    raw_failed_receipt: str,
    raw_failed_recovery_attempt_1: str,
    failed_recovery_attempt_1_source_sha: str,
    raw_failed_recovery_attempt_2: str,
    failed_recovery_attempt_2_source_sha: str,
    current_source_commit_sha: str,
    failed_source_commit_sha: str,
    operation_id: uuid.UUID,
    current: _Snapshot,
) -> _ConfirmedDeleteHistoricalEvidence:
    failed_source_commit_sha = _validated_source_commit(failed_source_commit_sha)
    current_source_commit_sha = _validated_source_commit(current_source_commit_sha)
    failed_recovery_attempt_1_source_sha = _validated_source_commit(
        failed_recovery_attempt_1_source_sha
    )
    failed_recovery_attempt_2_source_sha = _validated_source_commit(
        failed_recovery_attempt_2_source_sha
    )
    if len(
        {
            failed_source_commit_sha,
            failed_recovery_attempt_1_source_sha,
            failed_recovery_attempt_2_source_sha,
            current_source_commit_sha,
        }
    ) != 4:
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_SOURCE_SHA_INVALID")
    try:
        prior = json.loads(raw_prior_receipt)
        failed = json.loads(raw_failed_receipt)
        failed_attempt_1 = json.loads(raw_failed_recovery_attempt_1)
        failed_attempt_2 = json.loads(raw_failed_recovery_attempt_2)
    except (TypeError, json.JSONDecodeError):
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_RECEIPT_INVALID") from None

    chain_fields = (
        "operation_fingerprint",
        "phase",
        "before_generation",
        "after_generation",
        "base_version_aggregate",
        "transient_version_digest",
        "chain_root",
        "chain_depth",
        "prior_chain_fingerprint",
        "next_phase",
    )
    required_prior = {
        "format",
        "version",
        "plan_item",
        "status",
        "source_commit_sha",
        "phase",
        "stop_code",
        "completed_gates",
        "true_initial_sync_this_run",
        *chain_fields,
        "phase_chain_fingerprint",
    }
    expected_completed = {
        "citation": "PASS",
        "current_source_incremental": "PASS",
        "permission_denial": "PASS",
        "permission_denied_audit": "PASS",
        "qna": "PASS",
        "sync_audit": "PASS",
    }
    operation_fingerprint = _operation_fingerprint(operation_id)
    current_base_aggregate = _base_version_aggregate(current)
    expected_root = _chain_root(
        source_commit_sha=failed_source_commit_sha,
        operation_fingerprint=operation_fingerprint,
        base_version_aggregate=current_base_aggregate,
    )
    prior_chain_payload = (
        {key: prior.get(key) for key in chain_fields}
        if isinstance(prior, dict)
        else {}
    )
    if (
        not isinstance(prior, dict)
        or set(prior) != required_prior
        or canonical_receipt(prior) != raw_prior_receipt
        or prior.get("format")
        != "AI_BOX_DEMO_NAS_SMB_CURRENT_SOURCE_CONTINUATION_RECEIPT"
        or prior.get("version") != 1
        or prior.get("plan_item") != "DEMO-NAS"
        or prior.get("status") != "BLOCKED"
        or prior.get("source_commit_sha") != failed_source_commit_sha
        or prior.get("phase") != "current-incremental"
        or prior.get("stop_code")
        != "WAITING_FOR_OPERATOR_CURRENT_CONFIRMED_DELETE"
        or prior.get("completed_gates") != expected_completed
        or prior.get("true_initial_sync_this_run") != "NOT_EXECUTED"
        or prior.get("operation_fingerprint") != operation_fingerprint
        or prior.get("before_generation") != 4
        or prior.get("after_generation") != 5
        or prior.get("base_version_aggregate") != current_base_aggregate
        or re.fullmatch(
            r"[0-9a-f]{64}", str(prior.get("transient_version_digest"))
        )
        is None
        or prior.get("chain_root") != expected_root
        or prior.get("chain_depth") != 2
        or re.fullmatch(
            r"[0-9a-f]{64}", str(prior.get("prior_chain_fingerprint"))
        )
        is None
        or prior.get("next_phase") != "current-confirmed-delete"
        or prior.get("phase_chain_fingerprint")
        != _sha256_json(
            {
                "source_commit_sha": failed_source_commit_sha,
                **prior_chain_payload,
            }
        )
    ):
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_RECEIPT_INVALID")

    required_failed = {
        "format",
        "version",
        "plan_item",
        "status",
        "source_commit_sha",
        "phase",
        "stop_code",
        "completed_gates",
        "true_initial_sync_this_run",
    }
    if (
        not isinstance(failed, dict)
        or set(failed) != required_failed
        or canonical_receipt(failed) != raw_failed_receipt
        or failed.get("format")
        != "AI_BOX_DEMO_NAS_SMB_CURRENT_SOURCE_CONTINUATION_RECEIPT"
        or failed.get("version") != 1
        or failed.get("plan_item") != "DEMO-NAS"
        or failed.get("status") != "BLOCKED"
        or failed.get("source_commit_sha") != failed_source_commit_sha
        or failed.get("phase") != "current-confirmed-delete"
        or failed.get("stop_code") != "NAS_DEMO_CURRENT_COUNTERS_INVALID"
        or failed.get("completed_gates") != {}
        or failed.get("true_initial_sync_this_run") != "NOT_EXECUTED"
    ):
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_RECEIPT_INVALID")

    required_failed_recovery = {
        "format",
        "version",
        "plan_item",
        "status",
        "source_commit_sha",
        "phase",
        "stop_code",
        "completed_gates",
        "true_initial_sync_this_run",
    }
    for attempt, raw, attempt_source_sha in (
        (
            failed_attempt_1,
            raw_failed_recovery_attempt_1,
            failed_recovery_attempt_1_source_sha,
        ),
        (
            failed_attempt_2,
            raw_failed_recovery_attempt_2,
            failed_recovery_attempt_2_source_sha,
        ),
    ):
        if (
            not isinstance(attempt, dict)
            or set(attempt) != required_failed_recovery
            or canonical_receipt(attempt) != raw
            or attempt.get("format")
            != "AI_BOX_DEMO_NAS_SMB_CURRENT_SOURCE_RECOVERY_CLOSURE_RECEIPT"
            or attempt.get("version") != 1
            or attempt.get("plan_item") != "DEMO-NAS"
            or attempt.get("status") != "BLOCKED"
            or attempt.get("source_commit_sha") != attempt_source_sha
            or attempt.get("phase") != _CURRENT_CONFIRMED_DELETE_RECOVERY_PHASE
            or attempt.get("stop_code") != "NAS_DEMO_QNA_FAILED"
            or attempt.get("completed_gates") != {}
            or attempt.get("true_initial_sync_this_run") != "NOT_EXECUTED"
        ):
            raise NasSmbDemoError("NAS_DEMO_RECOVERY_RECEIPT_INVALID")

    return _ConfirmedDeleteHistoricalEvidence(
        prior_receipt_sha256=hashlib.sha256(
            raw_prior_receipt.encode("utf-8")
        ).hexdigest(),
        prior_phase_chain_fingerprint=str(prior["phase_chain_fingerprint"]),
        failed_receipt_sha256=hashlib.sha256(
            raw_failed_receipt.encode("utf-8")
        ).hexdigest(),
        failed_recovery_attempt_1_source_sha=(
            failed_recovery_attempt_1_source_sha
        ),
        failed_recovery_attempt_1_receipt_sha256=hashlib.sha256(
            raw_failed_recovery_attempt_1.encode("utf-8")
        ).hexdigest(),
        failed_recovery_attempt_2_source_sha=(
            failed_recovery_attempt_2_source_sha
        ),
        failed_recovery_attempt_2_receipt_sha256=hashlib.sha256(
            raw_failed_recovery_attempt_2.encode("utf-8")
        ).hexdigest(),
        base_version_aggregate=current_base_aggregate,
        prior_transient_version_digest=str(prior["transient_version_digest"]),
    )


def build_confirmed_delete_recovery_closure_receipt(
    *,
    source_commit_sha: str,
    failed_source_commit_sha: str,
    operation_id: uuid.UUID,
    historical: _ConfirmedDeleteHistoricalEvidence,
    proof: _ConfirmedDeleteRecoveryProof,
    actor_authority: _RecoveryActorAuthorityProof,
) -> dict[str, object]:
    source_commit_sha = _validated_source_commit(source_commit_sha)
    failed_source_commit_sha = _validated_source_commit(failed_source_commit_sha)
    if source_commit_sha == failed_source_commit_sha:
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_SOURCE_SHA_INVALID")
    actor_fingerprints = (
        actor_authority.operator_actor_fingerprint,
        actor_authority.qna_actor_fingerprint,
        actor_authority.denied_actor_fingerprint,
        actor_authority.qna_scope_fingerprint,
        actor_authority.denied_scope_fingerprint,
    )
    expected_actor_authority_fingerprint = _sha256_json(
        {
            "operator_actor_fingerprint": actor_authority.operator_actor_fingerprint,
            "qna_actor_fingerprint": actor_authority.qna_actor_fingerprint,
            "denied_actor_fingerprint": actor_authority.denied_actor_fingerprint,
            "qna_scope_fingerprint": actor_authority.qna_scope_fingerprint,
            "denied_scope_fingerprint": actor_authority.denied_scope_fingerprint,
        }
    )
    if (
        proof.snapshot.generation != 6
        or proof.base_version_aggregate != historical.base_version_aggregate
        or proof.prior_transient_version_digest
        != historical.prior_transient_version_digest
        or re.fullmatch(r"[0-9a-f]{64}", proof.gen6_sync_event_payload_sha256)
        is None
        or re.fullmatch(r"[0-9a-f]{64}", proof.terminal_state_fingerprint)
        is None
        or any(re.fullmatch(r"[0-9a-f]{64}", value) is None for value in actor_fingerprints)
        or actor_authority.actor_authority_fingerprint
        != expected_actor_authority_fingerprint
    ):
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_STATE_INVALID")
    operation_fingerprint = _operation_fingerprint(operation_id)
    chain_material = {
        "source_commit_sha": source_commit_sha,
        "failed_source_commit_sha": failed_source_commit_sha,
        "operation_fingerprint": operation_fingerprint,
        "prior_receipt_sha256": historical.prior_receipt_sha256,
        "prior_phase_chain_fingerprint": historical.prior_phase_chain_fingerprint,
        "failed_receipt_sha256": historical.failed_receipt_sha256,
        "failed_recovery_attempt_1_source_sha": historical.failed_recovery_attempt_1_source_sha,
        "failed_recovery_attempt_1_receipt_sha256": historical.failed_recovery_attempt_1_receipt_sha256,
        "failed_recovery_attempt_2_source_sha": historical.failed_recovery_attempt_2_source_sha,
        "failed_recovery_attempt_2_receipt_sha256": historical.failed_recovery_attempt_2_receipt_sha256,
        "base_version_aggregate": historical.base_version_aggregate,
        "prior_transient_version_digest": historical.prior_transient_version_digest,
        "gen6_sync_event_payload_sha256": proof.gen6_sync_event_payload_sha256,
        "terminal_state_fingerprint": proof.terminal_state_fingerprint,
        "actor_authority_fingerprint": actor_authority.actor_authority_fingerprint,
        "recovery_kind": _CURRENT_CONFIRMED_DELETE_RECOVERY_KIND,
        "before_generation": 5,
        "after_generation": 6,
    }
    chain_root = _sha256_json(chain_material)
    receipt: dict[str, object] = {
        "format": "AI_BOX_DEMO_NAS_SMB_CURRENT_SOURCE_RECOVERY_CLOSURE_RECEIPT",
        "version": 1,
        "plan_item": "DEMO-NAS",
        "status": "PASS",
        "recovery_kind": _CURRENT_CONFIRMED_DELETE_RECOVERY_KIND,
        "recovered_phase": "current-confirmed-delete",
        "original_phase_status": "BLOCKED",
        "original_phase_stop_code": "NAS_DEMO_CURRENT_COUNTERS_INVALID",
        "normal_current_confirmed_delete_pass_receipt_emitted": False,
        "source_commit_sha": source_commit_sha,
        "failed_source_commit_sha": failed_source_commit_sha,
        "prior_incremental_receipt_sha256": historical.prior_receipt_sha256,
        "prior_incremental_phase_chain_fingerprint": (
            historical.prior_phase_chain_fingerprint
        ),
        "failed_receipt_sha256": historical.failed_receipt_sha256,
        "failed_recovery_attempt_1_source_sha": historical.failed_recovery_attempt_1_source_sha,
        "failed_recovery_attempt_1_receipt_sha256": historical.failed_recovery_attempt_1_receipt_sha256,
        "failed_recovery_attempt_2_source_sha": historical.failed_recovery_attempt_2_source_sha,
        "failed_recovery_attempt_2_receipt_sha256": historical.failed_recovery_attempt_2_receipt_sha256,
        "operation_fingerprint": operation_fingerprint,
        "before_generation": 5,
        "after_generation": 6,
        "base_version_aggregate": historical.base_version_aggregate,
        "prior_transient_version_digest": historical.prior_transient_version_digest,
        "gen6_processed_files": 3,
        "gen6_ready_files": 0,
        "gen6_unchanged_files": 3,
        "gen6_skipped_files": 0,
        "gen6_reconcile_required": 1,
        "gen6_commit_status": "DEGRADED",
        "gen6_sync_event_payload_sha256": proof.gen6_sync_event_payload_sha256,
        "terminal_state_fingerprint": proof.terminal_state_fingerprint,
        "operator_actor_fingerprint": actor_authority.operator_actor_fingerprint,
        "qna_actor_fingerprint": actor_authority.qna_actor_fingerprint,
        "denied_actor_fingerprint": actor_authority.denied_actor_fingerprint,
        "qna_scope_fingerprint": actor_authority.qna_scope_fingerprint,
        "denied_scope_fingerprint": actor_authority.denied_scope_fingerprint,
        "actor_authority_fingerprint": actor_authority.actor_authority_fingerprint,
        "chain_root": chain_root,
        "chain_depth": 3,
        "prior_chain_fingerprint": historical.prior_phase_chain_fingerprint,
        "next_phase": "COMPLETE",
        "current_source_confirmed_delete": "PASS",
        "permission_denial": "PASS",
        "permission_denied_audit": "PASS",
        "qna": "PASS",
        "citation": "PASS",
        "sync_audit": "PASS",
        "true_initial_sync_this_run": "NOT_EXECUTED",
    }
    receipt["phase_chain_fingerprint"] = _sha256_json(receipt)
    return receipt


def canonical_receipt(receipt: Mapping[str, object]) -> str:
    return json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_json(value: object) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _base_version_aggregate(snapshot: _Snapshot) -> str:
    if not _CURRENT_SOURCE_BASE_PATHS <= set(snapshot.active_versions_by_path):
        raise NasSmbDemoError("NAS_DEMO_PRIOR_EVIDENCE_INCOMPLETE")
    return _sha256_json(
        {
            path: str(snapshot.active_versions_by_path[path])
            for path in sorted(_CURRENT_SOURCE_BASE_PATHS)
        }
    )


def _transient_version_digest(snapshot: _Snapshot) -> str:
    version_id = snapshot.active_versions_by_path.get(_CURRENT_SOURCE_TRANSIENT_PATH)
    return _sha256_json("ABSENT" if version_id is None else str(version_id))


def _operation_fingerprint(operation_id: uuid.UUID) -> str:
    return _sha256_json(str(operation_id))


def _actor_fingerprint(context: AIBoxIdentityContext) -> str:
    return _sha256_json(
        {
            "tenant": str(context.tenant.tenant_id),
            "membership": str(context.membership.membership_id),
            "user": str(context.user.user_id),
            "roles": sorted(context.roles),
        }
    )


def _scope_fingerprint(scope) -> str:
    return _sha256_json(
        {
            "decision": scope.decision.value,
            "tenant": str(scope.tenant_id),
            "membership": str(scope.membership_id),
            "targets": [
                {
                    "knowledge_base": str(target.knowledge_base_id),
                    "binding": str(target.binding_id),
                    "runtime_type": target.runtime_type,
                    "runtime_generation": target.runtime_generation_id,
                    "runtime_dataset": target.runtime_dataset_id,
                    "allowed_mappings": sorted(
                        str(mapping_id)
                        for mapping_id in target.allowed_runtime_mapping_ids
                    ),
                }
                for target in scope.targets
            ],
        }
    )


def _validate_recovery_actor_authority(
    db,
    *,
    target: _DemoTarget,
) -> _RecoveryActorAuthorityProof:
    if (
        target.qna_context.tenant.tenant_id != target.tenant.tenant_id
        or target.denied_context.tenant.tenant_id != target.tenant.tenant_id
        or target.qna_context.membership.membership_id
        == target.denied_context.membership.membership_id
    ):
        raise NasSmbDemoError("NAS_DEMO_QA_ACTOR_NOT_AUTHORIZED")
    try:
        qna_scope = KnowledgePermissionScopeService.resolve(
            db,
            context=target.qna_context,
            runtime_type="DIFY",
            knowledge_base_id=target.knowledge_base.knowledge_base_id,
        )
    except Exception:
        raise NasSmbDemoError("NAS_DEMO_QA_ACTOR_NOT_AUTHORIZED") from None
    try:
        denied_scope = KnowledgePermissionScopeService.resolve(
            db,
            context=target.denied_context,
            runtime_type="DIFY",
            knowledge_base_id=target.knowledge_base.knowledge_base_id,
        )
    except Exception:
        raise NasSmbDemoError("NAS_DEMO_DENIED_ACTOR_NOT_DENIED") from None
    if (
        qna_scope.decision is not KnowledgeScopeDecision.AUTHORIZED
        or qna_scope.is_empty
        or len(qna_scope.targets) != 1
        or qna_scope.targets[0].knowledge_base_id
        != target.knowledge_base.knowledge_base_id
        or qna_scope.targets[0].runtime_type != "DIFY"
        or not qna_scope.targets[0].allowed_runtime_mapping_ids
    ):
        raise NasSmbDemoError("NAS_DEMO_QA_ACTOR_NOT_AUTHORIZED")
    if (
        denied_scope.decision is not KnowledgeScopeDecision.DENIED
        or not denied_scope.is_empty
    ):
        raise NasSmbDemoError("NAS_DEMO_DENIED_ACTOR_NOT_DENIED")
    operator_actor_fingerprint = _actor_fingerprint(target.owner_context)
    qna_actor_fingerprint = _actor_fingerprint(target.qna_context)
    denied_actor_fingerprint = _actor_fingerprint(target.denied_context)
    qna_scope_fingerprint = _scope_fingerprint(qna_scope)
    denied_scope_fingerprint = _scope_fingerprint(denied_scope)
    actor_authority_fingerprint = _sha256_json(
        {
            "operator_actor_fingerprint": operator_actor_fingerprint,
            "qna_actor_fingerprint": qna_actor_fingerprint,
            "denied_actor_fingerprint": denied_actor_fingerprint,
            "qna_scope_fingerprint": qna_scope_fingerprint,
            "denied_scope_fingerprint": denied_scope_fingerprint,
        }
    )
    return _RecoveryActorAuthorityProof(
        operator_actor_fingerprint=operator_actor_fingerprint,
        qna_actor_fingerprint=qna_actor_fingerprint,
        denied_actor_fingerprint=denied_actor_fingerprint,
        qna_scope_fingerprint=qna_scope_fingerprint,
        denied_scope_fingerprint=denied_scope_fingerprint,
        actor_authority_fingerprint=actor_authority_fingerprint,
    )


def _chain_root(
    *, source_commit_sha: str, operation_fingerprint: str, base_version_aggregate: str
) -> str:
    return _sha256_json(
        {
            "source_commit_sha": source_commit_sha,
            "operation_fingerprint": operation_fingerprint,
            "base_version_aggregate": base_version_aggregate,
        }
    )


def _build_continuation_chain(
    *,
    source_commit_sha: str,
    operation_id: uuid.UUID,
    phase: str,
    before: _Snapshot,
    after: _Snapshot,
    prior_chain_fingerprint: str,
) -> dict[str, object]:
    if phase not in _CURRENT_SOURCE_PHASES:
        raise NasSmbDemoError("NAS_DEMO_PHASE_INVALID")
    base_aggregate = _base_version_aggregate(after)
    operation_fingerprint = _operation_fingerprint(operation_id)
    payload: dict[str, object] = {
        "operation_fingerprint": operation_fingerprint,
        "phase": phase,
        "before_generation": before.generation,
        "after_generation": after.generation,
        "base_version_aggregate": base_aggregate,
        "transient_version_digest": _transient_version_digest(after),
        "chain_root": _chain_root(
            source_commit_sha=source_commit_sha,
            operation_fingerprint=operation_fingerprint,
            base_version_aggregate=base_aggregate,
        ),
        "chain_depth": {
            "current-baseline": 1,
            "current-incremental": 2,
            "current-confirmed-delete": 3,
        }[phase],
        "prior_chain_fingerprint": prior_chain_fingerprint,
        "next_phase": _CONTINUATION_NEXT_PHASE[phase],
    }
    payload["phase_chain_fingerprint"] = _sha256_json(
        {"source_commit_sha": source_commit_sha, **payload}
    )
    return payload


def _validate_prior_continuation_receipt(
    *,
    raw_receipt: str,
    source_commit_sha: str,
    operation_id: uuid.UUID,
    phase: str,
    before: _Snapshot,
) -> str:
    if phase == "current-baseline":
        if raw_receipt.strip():
            raise NasSmbDemoError("NAS_DEMO_PRIOR_RECEIPT_UNEXPECTED")
        return "GENESIS"
    try:
        receipt = json.loads(raw_receipt)
    except (TypeError, json.JSONDecodeError):
        raise NasSmbDemoError("NAS_DEMO_PRIOR_RECEIPT_REQUIRED") from None
    if receipt.get("format") == "AI_BOX_DEMO_NAS_SMB_CURRENT_SOURCE_RECOVERY_RECEIPT":
        required_recovery = {
            "format",
            "version",
            "plan_item",
            "status",
            "source_commit_sha",
            "true_initial_sync_this_run",
            "recovery_kind",
            "recovered_phase",
            "failed_source_commit_sha",
            "failed_receipt_sha256",
            "operation_fingerprint",
            "phase",
            "before_generation",
            "after_generation",
            "base_version_aggregate",
            "transient_version_digest",
            "chain_root",
            "chain_depth",
            "prior_chain_fingerprint",
            "next_phase",
            "phase_chain_fingerprint",
            "current_source_baseline",
            "permission_denial",
            "permission_denied_audit",
            "qna",
            "citation",
            "sync_audit",
            "stop_code",
        }
        expected_operation_fingerprint = _operation_fingerprint(operation_id)
        expected_base_aggregate = _base_version_aggregate(before)
        expected_transient_digest = _transient_version_digest(before)
        expected_root = _sha256_json(
            {
                "source_commit_sha": source_commit_sha,
                "failed_source_commit_sha": receipt.get("failed_source_commit_sha"),
                "operation_fingerprint": expected_operation_fingerprint,
                "base_version_aggregate": expected_base_aggregate,
                "failed_receipt_sha256": receipt.get("failed_receipt_sha256"),
                "recovery_kind": _CURRENT_BASELINE_RECOVERY_KIND,
            }
        )
        fingerprint_fields = (
            "recovery_kind",
            "recovered_phase",
            "failed_source_commit_sha",
            "failed_receipt_sha256",
            "operation_fingerprint",
            "phase",
            "before_generation",
            "after_generation",
            "base_version_aggregate",
            "transient_version_digest",
            "chain_root",
            "chain_depth",
            "prior_chain_fingerprint",
            "next_phase",
        )
        fingerprint_payload = {
            key: receipt.get(key) for key in fingerprint_fields
        }
        if (
            phase != "current-incremental"
            or not isinstance(receipt, dict)
            or set(receipt) != required_recovery
            or canonical_receipt(receipt) != raw_receipt
            or receipt.get("version") != 1
            or receipt.get("plan_item") != "DEMO-NAS"
            or receipt.get("status") != "BLOCKED"
            or receipt.get("source_commit_sha") != source_commit_sha
            or receipt.get("true_initial_sync_this_run") != "NOT_EXECUTED"
            or receipt.get("recovery_kind") != _CURRENT_BASELINE_RECOVERY_KIND
            or receipt.get("recovered_phase") != "current-baseline"
            or _SOURCE_COMMIT_PATTERN.fullmatch(
                str(receipt.get("failed_source_commit_sha"))
            )
            is None
            or receipt.get("failed_source_commit_sha") == source_commit_sha
            or re.fullmatch(r"[0-9a-f]{64}", str(receipt.get("failed_receipt_sha256")))
            is None
            or receipt.get("operation_fingerprint")
            != expected_operation_fingerprint
            or receipt.get("phase") != _CURRENT_BASELINE_RECOVERY_PHASE
            or receipt.get("before_generation") != _CURRENT_SOURCE_BASE_GENERATION
            or receipt.get("after_generation") != before.generation
            or receipt.get("base_version_aggregate") != expected_base_aggregate
            or receipt.get("transient_version_digest")
            != expected_transient_digest
            or receipt.get("chain_root") != expected_root
            or receipt.get("chain_depth") != 1
            or receipt.get("prior_chain_fingerprint")
            != f"RECOVERY:{receipt.get('failed_receipt_sha256')}"
            or receipt.get("next_phase") != "current-incremental"
            or receipt.get("phase_chain_fingerprint")
            != _sha256_json({"source_commit_sha": source_commit_sha, **fingerprint_payload})
            or any(
                receipt.get(name) != "PASS"
                for name in (
                    "current_source_baseline",
                    "permission_denial",
                    "permission_denied_audit",
                    "qna",
                    "citation",
                    "sync_audit",
                )
            )
            or receipt.get("stop_code")
            != "WAITING_FOR_OPERATOR_CURRENT_INCREMENTAL_CHANGE"
        ):
            raise NasSmbDemoError("NAS_DEMO_PRIOR_RECEIPT_INVALID")
        return str(receipt["phase_chain_fingerprint"])
    previous_phase = _CONTINUATION_PREVIOUS_PHASE[phase]
    expected_depth = {"current-incremental": 1, "current-confirmed-delete": 2}[
        phase
    ]
    required = {
        "format",
        "status",
        "source_commit_sha",
        "phase",
        "operation_fingerprint",
        "before_generation",
        "after_generation",
        "base_version_aggregate",
        "transient_version_digest",
        "chain_root",
        "chain_depth",
        "prior_chain_fingerprint",
        "next_phase",
        "phase_chain_fingerprint",
    }
    if not isinstance(receipt, dict) or not required <= set(receipt):
        raise NasSmbDemoError("NAS_DEMO_PRIOR_RECEIPT_INVALID")
    expected_operation_fingerprint = _operation_fingerprint(operation_id)
    expected_base_aggregate = _base_version_aggregate(before)
    expected_root = _chain_root(
        source_commit_sha=source_commit_sha,
        operation_fingerprint=expected_operation_fingerprint,
        base_version_aggregate=expected_base_aggregate,
    )
    fingerprint_payload = {
        key: receipt[key]
        for key in (
            "operation_fingerprint",
            "phase",
            "before_generation",
            "after_generation",
            "base_version_aggregate",
            "transient_version_digest",
            "chain_root",
            "chain_depth",
            "prior_chain_fingerprint",
            "next_phase",
        )
    }
    if (
        receipt["format"]
        != "AI_BOX_DEMO_NAS_SMB_CURRENT_SOURCE_CONTINUATION_RECEIPT"
        or receipt["status"] != "BLOCKED"
        or receipt["source_commit_sha"] != source_commit_sha
        or receipt["phase"] != previous_phase
        or receipt["next_phase"] != phase
        or receipt["chain_depth"] != expected_depth
        or receipt["after_generation"] != before.generation
        or receipt["operation_fingerprint"] != expected_operation_fingerprint
        or receipt["base_version_aggregate"] != expected_base_aggregate
        or receipt["transient_version_digest"]
        != _transient_version_digest(before)
        or receipt["chain_root"] != expected_root
        or receipt["phase_chain_fingerprint"]
        != _sha256_json({"source_commit_sha": source_commit_sha, **fingerprint_payload})
    ):
        raise NasSmbDemoError("NAS_DEMO_PRIOR_RECEIPT_INVALID")
    return str(receipt["phase_chain_fingerprint"])


def _required_uuid(name: str) -> uuid.UUID:
    try:
        return uuid.UUID(os.environ.get(name, "").strip())
    except (AttributeError, ValueError):
        raise NasSmbDemoError("NAS_DEMO_TARGET_INVALID") from None


def _identity_context(tenant: Tenant, membership: TenantMembership, user: User) -> AIBoxIdentityContext:
    subject = f"nas-demo-{membership.membership_id}"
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
    tenant: Tenant,
    membership_id: uuid.UUID,
    *,
    load_roles: bool = False,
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
        raise NasSmbDemoError("NAS_DEMO_TARGET_INVALID")
    context = _identity_context(tenant, row[0], row[1])
    if load_roles:
        context.roles[:] = tuple(
            db.scalars(
                select(Role.name)
                .join(
                    MembershipRole,
                    (MembershipRole.tenant_id == Role.tenant_id)
                    & (MembershipRole.role_id == Role.role_id),
                )
                .where(
                    MembershipRole.tenant_id == tenant.tenant_id,
                    MembershipRole.membership_id == membership_id,
                    Role.status == "ACTIVE",
                )
                .order_by(Role.name)
            )
        )
    return context


def _validate_continuation_actor_authority(
    owner: AIBoxIdentityContext, denied: AIBoxIdentityContext
) -> None:
    if (
        owner.tenant.tenant_id != denied.tenant.tenant_id
        or owner.membership.membership_id == denied.membership.membership_id
        or owner.membership.membership_status != "ACTIVE"
        or denied.membership.membership_status != "ACTIVE"
        or owner.user.status != "ACTIVE"
        or denied.user.status != "ACTIVE"
        or owner.roles != ["TENANT_ADMIN"]
        or denied.roles
    ):
        raise NasSmbDemoError("NAS_DEMO_ACTOR_AUTHORITY_INVALID")


def _validate_denied_actor_effective_scope(
    db,
    *,
    context: AIBoxIdentityContext,
    knowledge_base_id: uuid.UUID,
) -> None:
    try:
        scope = KnowledgePermissionScopeService.resolve(
            db,
            context=context,
            runtime_type="DIFY",
            knowledge_base_id=knowledge_base_id,
        )
    except Exception:  # noqa: BLE001 - an ambiguous authorization result is unsafe
        raise NasSmbDemoError("NAS_DEMO_DENIED_ACTOR_NOT_DENIED") from None
    if scope.decision is not KnowledgeScopeDecision.DENIED or not scope.is_empty:
        raise NasSmbDemoError("NAS_DEMO_DENIED_ACTOR_NOT_DENIED")


def _preflight_target(
    db,
    *,
    tenant_id: uuid.UUID,
    deployment_id: uuid.UUID,
    source_id: uuid.UUID,
    owner_membership_id: uuid.UUID,
    qna_membership_id: uuid.UUID | None,
    denied_membership_id: uuid.UUID,
    deployment_mode: str,
    strict_actor_authority: bool = False,
) -> _DemoTarget:
    tenant = db.get(Tenant, tenant_id)
    deployment = db.get(Deployment, deployment_id)
    source = db.get(KnowledgeSource, source_id)
    if (
        tenant is None
        or tenant.status != "ACTIVE"
        or deployment is None
        or deployment.tenant_id != tenant_id
        or deployment.deployment_mode != deployment_mode
        or deployment.lifecycle_status != "ACTIVE"
        or source is None
        or source.tenant_id != tenant_id
        or source.source_type != "NAS_SMB"
    ):
        raise NasSmbDemoError("NAS_DEMO_TARGET_INVALID")
    knowledge_base = db.get(KnowledgeBase, source.knowledge_base_id)
    state = db.scalar(
        select(KnowledgeSourceSyncState).where(
            KnowledgeSourceSyncState.tenant_id == tenant_id,
            KnowledgeSourceSyncState.source_id == source_id,
        )
    )
    if (
        knowledge_base is None
        or knowledge_base.status != "ACTIVE"
        or state is None
        or state.scope_kind != "SMB_SHARE"
        or state.scope_ref != NAS_SMB_HERO_SCOPE_REF
    ):
        raise NasSmbDemoError("NAS_DEMO_TARGET_INVALID")
    try:
        credential_ref = uuid.UUID(source.credential_ref or "")
    except ValueError:
        raise NasSmbDemoError("NAS_DEMO_CREDENTIAL_REQUIRED") from None
    secret_id = db.scalar(
        select(secret_records.c.secret_id).where(
            secret_records.c.tenant_id == tenant_id,
            secret_records.c.secret_id == credential_ref,
            secret_records.c.secret_type == "NAS_SMB_USERNAME_PASSWORD",
            secret_records.c.status == "ACTIVE",
        )
    )
    if secret_id != credential_ref or owner_membership_id == denied_membership_id:
        raise NasSmbDemoError("NAS_DEMO_CREDENTIAL_REQUIRED")
    owner = _membership_context(
        db, tenant, owner_membership_id, load_roles=strict_actor_authority
    )
    qna = (
        _membership_context(db, tenant, qna_membership_id, load_roles=True)
        if qna_membership_id is not None
        else owner
    )
    denied = _membership_context(
        db, tenant, denied_membership_id, load_roles=strict_actor_authority
    )
    if strict_actor_authority:
        _validate_continuation_actor_authority(owner, denied)
        _validate_denied_actor_effective_scope(
            db,
            context=denied,
            knowledge_base_id=knowledge_base.knowledge_base_id,
        )
    try:
        RuntimeBindingResolver.resolve(
            db, tenant_id=tenant_id, knowledge_base_id=knowledge_base.knowledge_base_id, runtime_type="DIFY"
        )
    except RuntimeBindingError:
        raise NasSmbDemoError("KNOWLEDGE_RUNTIME_UNAVAILABLE") from None
    try:
        AnswerRuntimeBindingResolver.resolve(db, tenant_id=tenant_id, runtime_type="DIFY")
    except AnswerRuntimeBindingError:
        answer_runtime_available = False
    else:
        answer_runtime_available = True
    return _DemoTarget(
        tenant,
        deployment,
        source,
        knowledge_base,
        owner,
        qna,
        denied,
        credential_ref,
        answer_runtime_available,
    )


def _snapshot(db, target: _DemoTarget) -> _Snapshot:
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
    active_versions_by_path = {
        source_path: active_version
        for source_path, active_version in db.execute(
            select(KnowledgeSourceItem.source_path, Document.active_document_version_id)
            .join(
                Document,
                (Document.tenant_id == KnowledgeSourceItem.tenant_id)
                & (Document.document_id == KnowledgeSourceItem.document_id),
            )
            .where(
                KnowledgeSourceItem.tenant_id == target.tenant.tenant_id,
                KnowledgeSourceItem.source_id == target.source.source_id,
                KnowledgeSourceItem.status == "ACTIVE",
                Document.lifecycle_status == "ACTIVE",
                Document.active_document_version_id.is_not(None),
            )
        )
        if active_version is not None
    }
    return _Snapshot(
        state.sync_generation,
        state.change_cursor,
        {item.document_id: item.active_document_version_id for item in documents if item.active_document_version_id},
        len(documents),
        int(
            db.scalar(
                select(func.count()).select_from(Event).where(
                    Event.tenant_id == target.tenant.tenant_id,
                    Event.event_type == "knowledge_source.sync_completed",
                    Event.resource_type == "knowledge_source",
                    Event.resource_id == str(target.source.source_id),
                )
            )
            or 0
        ),
        active_versions_by_path,
    )


def _validate_current_recovery_source_authority(db, *, target: _DemoTarget) -> None:
    current_source = db.scalar(
        select(KnowledgeSource)
        .where(
            KnowledgeSource.tenant_id == target.tenant.tenant_id,
            KnowledgeSource.source_id == target.source.source_id,
        )
        .execution_options(populate_existing=True)
    )
    current_state = db.scalar(
        select(KnowledgeSourceSyncState)
        .where(
            KnowledgeSourceSyncState.tenant_id == target.tenant.tenant_id,
            KnowledgeSourceSyncState.source_id == target.source.source_id,
        )
        .execution_options(populate_existing=True)
    )
    if (
        current_source is None
        or current_source.health_status != "HEALTHY"
        or current_source.freshness_status != "CURRENT"
        or current_state is None
        or current_state.status != "HEALTHY"
        or current_state.sync_generation != _CURRENT_SOURCE_BASE_GENERATION + 1
    ):
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_STATE_INVALID")


def _validate_current_baseline_recovery_state(
    db,
    *,
    target: _DemoTarget,
    snapshot: _Snapshot,
) -> None:
    _validate_current_recovery_source_authority(db, target=target)
    expected_paths = set(_CURRENT_SOURCE_BASE_PATHS) | {
        _CURRENT_SOURCE_TRANSIENT_PATH
    }
    if (
        snapshot.generation != _CURRENT_SOURCE_BASE_GENERATION + 1
        or snapshot.completed_sync_events != _CURRENT_SOURCE_BASE_GENERATION + 1
        or snapshot.active_items != 4
        or len(snapshot.active_versions) != 4
        or set(snapshot.active_versions_by_path) != expected_paths
    ):
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_STATE_INVALID")
    active = _validate_ready(db, target, expected_count=4)
    if active != snapshot.active_versions:
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_STATE_INVALID")
    events = tuple(
        db.scalars(
            select(Event).where(
                Event.tenant_id == target.tenant.tenant_id,
                Event.event_type == "knowledge_source.sync_completed",
                Event.resource_type == "knowledge_source",
                Event.resource_id == str(target.source.source_id),
                Event.payload["sync_generation"].as_integer()
                == _CURRENT_SOURCE_BASE_GENERATION + 1,
            )
        )
    )
    expected_payload = {
        "sync_generation": _CURRENT_SOURCE_BASE_GENERATION + 1,
        "processed_files": 4,
        "ready_files": 1,
        "unchanged_files": 3,
        "skipped_files": 0,
        "reconcile_required": 0,
        "status": "HEALTHY",
    }
    if len(events) != 1 or events[0].payload != expected_payload:
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_SYNC_AUDIT_INVALID")
    transient_document_id = db.scalar(
        select(KnowledgeSourceItem.document_id).where(
            KnowledgeSourceItem.tenant_id == target.tenant.tenant_id,
            KnowledgeSourceItem.source_id == target.source.source_id,
            KnowledgeSourceItem.source_path == _CURRENT_SOURCE_TRANSIENT_PATH,
            KnowledgeSourceItem.status == "ACTIVE",
        )
    )
    transient_version_count = int(
        db.scalar(
            select(func.count())
            .select_from(DocumentVersion)
            .where(DocumentVersion.document_id == transient_document_id)
        )
        or 0
    )
    if transient_document_id is None or transient_version_count != 1:
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_STATE_INVALID")


def _validate_confirmed_delete_recovery_state(
    db,
    *,
    target: _DemoTarget,
    snapshot: _Snapshot,
    historical: _ConfirmedDeleteHistoricalEvidence,
) -> _ConfirmedDeleteRecoveryProof:
    current_source = db.scalar(
        select(KnowledgeSource)
        .where(
            KnowledgeSource.tenant_id == target.tenant.tenant_id,
            KnowledgeSource.source_id == target.source.source_id,
        )
        .execution_options(populate_existing=True)
    )
    current_state = db.scalar(
        select(KnowledgeSourceSyncState)
        .where(
            KnowledgeSourceSyncState.tenant_id == target.tenant.tenant_id,
            KnowledgeSourceSyncState.source_id == target.source.source_id,
        )
        .execution_options(populate_existing=True)
    )
    if (
        current_source is None
        or current_source.health_status != "HEALTHY"
        or current_source.freshness_status != "CURRENT"
        or current_state is None
        or current_state.status != "HEALTHY"
        or current_state.sync_generation != 6
        or current_state.last_error_code is not None
        or snapshot.generation != 6
        or snapshot.completed_sync_events != 6
        or snapshot.active_items != 3
        or len(snapshot.active_versions) != 3
        or set(snapshot.active_versions_by_path) != set(_CURRENT_SOURCE_BASE_PATHS)
        or _base_version_aggregate(snapshot) != historical.base_version_aggregate
    ):
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_STATE_INVALID")
    if _validate_ready(db, target, expected_count=3) != snapshot.active_versions:
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_STATE_INVALID")

    sync_events = tuple(
        db.scalars(
            select(Event).where(
                Event.tenant_id == target.tenant.tenant_id,
                Event.event_type == "knowledge_source.sync_completed",
                Event.resource_type == "knowledge_source",
                Event.resource_id == str(target.source.source_id),
                Event.payload["sync_generation"].as_integer() == 6,
            )
        )
    )
    expected_sync_payload = {
        "sync_generation": 6,
        "processed_files": 3,
        "ready_files": 0,
        "unchanged_files": 3,
        "skipped_files": 0,
        "reconcile_required": 1,
        "status": "DEGRADED",
    }
    if len(sync_events) != 1 or sync_events[0].payload != expected_sync_payload:
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_SYNC_AUDIT_INVALID")
    sync_event = sync_events[0]

    transient_items = tuple(
        db.scalars(
            select(KnowledgeSourceItem).where(
                KnowledgeSourceItem.tenant_id == target.tenant.tenant_id,
                KnowledgeSourceItem.source_id == target.source.source_id,
                KnowledgeSourceItem.source_path == _CURRENT_SOURCE_TRANSIENT_PATH,
            )
        )
    )
    if len(transient_items) != 1 or transient_items[0].status != "DELETED":
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_STATE_INVALID")
    transient_item = transient_items[0]
    transient_document = db.get(Document, transient_item.document_id)
    transient_versions = tuple(
        db.scalars(
            select(DocumentVersion).where(
                DocumentVersion.document_id == transient_item.document_id
            )
        )
    )
    transient_mappings = tuple(
        db.scalars(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.tenant_id == target.tenant.tenant_id,
                KnowledgeRuntimeMapping.document_id == transient_item.document_id,
            )
        )
    )
    matching_version_ids = {
        str(version.document_version_id)
        for version in transient_versions
        if _sha256_json(str(version.document_version_id))
        == historical.prior_transient_version_digest
    }
    reconcile_required = int(
        db.scalar(
            select(func.count())
            .select_from(KnowledgeSourceItem)
            .where(
                KnowledgeSourceItem.tenant_id == target.tenant.tenant_id,
                KnowledgeSourceItem.source_id == target.source.source_id,
                KnowledgeSourceItem.status == "RECONCILE_REQUIRED",
            )
        )
        or 0
    )
    if (
        transient_document is None
        or transient_document.lifecycle_status != "DELETED"
        or transient_document.active_document_version_id is not None
        or not transient_mappings
        or any(mapping.status != "RETIRED" for mapping in transient_mappings)
        or len(matching_version_ids) != 1
        or reconcile_required != 0
    ):
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_STATE_INVALID")

    item_delete_events = tuple(
        db.scalars(
            select(Event).where(
                Event.tenant_id == target.tenant.tenant_id,
                Event.event_type == "knowledge_source.item_delete_confirmed",
                Event.resource_type == "knowledge_source_item",
                Event.resource_id == str(transient_item.source_item_mapping_id),
            )
        )
    )
    cleanup_events = tuple(
        db.scalars(
            select(Event).where(
                Event.tenant_id == target.tenant.tenant_id,
                Event.event_type == "document.cleanup_succeeded",
                Event.resource_type == "document",
                Event.resource_id == str(transient_item.document_id),
            )
        )
    )
    if (
        len(item_delete_events) != 1
        or item_delete_events[0].payload.get("status") != "DELETED"
        or item_delete_events[0].occurred_at < sync_event.occurred_at
        or len(cleanup_events) != 1
        or cleanup_events[0].payload.get("status") != "DELETED"
        or cleanup_events[0].occurred_at < sync_event.occurred_at
    ):
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_STATE_INVALID")

    event_payload_digest = _sha256_json(sync_event.payload)
    survivor_graph: dict[str, object] = {}
    survivor_rows = tuple(
        db.execute(
            select(
                KnowledgeSourceItem.source_path,
                Document.document_id,
                Document.active_document_version_id,
            )
            .join(
                Document,
                (Document.tenant_id == KnowledgeSourceItem.tenant_id)
                & (Document.document_id == KnowledgeSourceItem.document_id),
            )
            .where(
                KnowledgeSourceItem.tenant_id == target.tenant.tenant_id,
                KnowledgeSourceItem.source_id == target.source.source_id,
                KnowledgeSourceItem.status == "ACTIVE",
                Document.lifecycle_status == "ACTIVE",
                Document.active_document_version_id.is_not(None),
            )
        )
    )
    for path, document_id, active_version_id in survivor_rows:
        mappings = tuple(
            db.scalars(
                select(KnowledgeRuntimeMapping).where(
                    KnowledgeRuntimeMapping.tenant_id == target.tenant.tenant_id,
                    KnowledgeRuntimeMapping.document_id == document_id,
                    KnowledgeRuntimeMapping.document_version_id == active_version_id,
                    KnowledgeRuntimeMapping.status == "READY",
                )
            )
        )
        if len(mappings) != 1:
            raise NasSmbDemoError("NAS_DEMO_RECOVERY_STATE_INVALID")
        mapping = mappings[0]
        evidence = tuple(
            db.scalars(
                select(CitationEvidenceMapping).where(
                    CitationEvidenceMapping.runtime_mapping_id == mapping.mapping_id
                )
            )
        )
        if not evidence:
            raise NasSmbDemoError("NAS_DEMO_RECOVERY_STATE_INVALID")
        survivor_graph[path] = {
            "document_id": str(document_id),
            "active_document_version_id": str(active_version_id),
            "runtime_mapping": {
                "mapping_id": str(mapping.mapping_id),
                "runtime_generation_id": mapping.runtime_generation_id,
                "runtime_dataset_id": mapping.runtime_dataset_id,
                "runtime_document_id": mapping.runtime_document_id,
                "status": mapping.status,
            },
            "citation_evidence": sorted(
                (
                    {
                        "runtime_mapping_id": str(item.runtime_mapping_id),
                        "runtime_segment_id": item.runtime_segment_id,
                        "locator_json": item.locator_json,
                        "content_hash": item.content_hash,
                    }
                    for item in evidence
                ),
                key=lambda item: (
                    item["runtime_mapping_id"], item["runtime_segment_id"]
                ),
            ),
        }
    if set(survivor_graph) != set(_CURRENT_SOURCE_BASE_PATHS):
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_STATE_INVALID")

    terminal_state_fingerprint = _sha256_json(
        {
            "generation": snapshot.generation,
            "cursor": snapshot.cursor,
            "completed_sync_events": snapshot.completed_sync_events,
            "base_versions": {
                path: str(version_id)
                for path, version_id in sorted(snapshot.active_versions_by_path.items())
            },
            "source_health": current_source.health_status,
            "source_freshness": current_source.freshness_status,
            "sync_state": current_state.status,
            "sync_error": current_state.last_error_code,
            "sync_event_id": str(sync_event.event_id),
            "sync_event_payload_sha256": event_payload_digest,
            "transient_item_id": str(transient_item.source_item_mapping_id),
            "transient_document_id": str(transient_item.document_id),
            "transient_version_id": next(iter(matching_version_ids)),
            "transient_mapping_states": sorted(
                (str(mapping.mapping_id), mapping.status)
                for mapping in transient_mappings
            ),
            "item_delete_event_id": str(item_delete_events[0].event_id),
            "cleanup_event_id": str(cleanup_events[0].event_id),
            "survivor_runtime_evidence_graph": survivor_graph,
        }
    )
    return _ConfirmedDeleteRecoveryProof(
        snapshot=snapshot,
        base_version_aggregate=historical.base_version_aggregate,
        prior_transient_version_digest=historical.prior_transient_version_digest,
        gen6_sync_event_payload_sha256=event_payload_digest,
        terminal_state_fingerprint=terminal_state_fingerprint,
    )


def _normalizer(settings):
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


def _runtime_adapter(db, target: _DemoTarget, secret_store, settings):
    binding = RuntimeBindingResolver.resolve(
        db,
        tenant_id=target.tenant.tenant_id,
        knowledge_base_id=target.knowledge_base.knowledge_base_id,
        runtime_type="DIFY",
    )
    transport = RuntimeBindingAdapterFactory.dify_transport(
        db, binding=binding, secret_store=secret_store, base_url=settings.dify_internal_url, timeout_seconds=30
    )
    return DifyKnowledgeRuntimeAdapter(transport, discover_dataset_profile=True)


def _validate_ready(db, target: _DemoTarget, *, expected_count: int) -> dict[uuid.UUID, uuid.UUID]:
    items = tuple(
        db.scalars(
            select(KnowledgeSourceItem).where(
                KnowledgeSourceItem.tenant_id == target.tenant.tenant_id,
                KnowledgeSourceItem.source_id == target.source.source_id,
                KnowledgeSourceItem.status == "ACTIVE",
            )
        )
    )
    if len(items) != expected_count:
        raise NasSmbDemoError("NAS_DEMO_DOCUMENT_SET_INVALID")
    if expected_count == 4 and {item.mime_type for item in items} != _SUPPORTED_MEDIA_TYPES:
        raise NasSmbDemoError("NAS_DEMO_FOUR_FORMAT_INCOMPLETE")
    active: dict[uuid.UUID, uuid.UUID] = {}
    for item in items:
        document = db.get(Document, item.document_id)
        if document is None or document.active_document_version_id is None:
            raise NasSmbDemoError("NAS_DEMO_READY_INCOMPLETE")
        version = db.get(DocumentVersion, document.active_document_version_id)
        mapping = db.scalar(
            select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.tenant_id == target.tenant.tenant_id,
                KnowledgeRuntimeMapping.document_version_id == document.active_document_version_id,
                KnowledgeRuntimeMapping.status == "READY",
            )
        )
        evidence = 0 if mapping is None else int(
            db.scalar(
                select(func.count()).select_from(CitationEvidenceMapping).where(
                    CitationEvidenceMapping.runtime_mapping_id == mapping.mapping_id
                )
            )
            or 0
        )
        if version is None or version.readiness_status != "READY" or mapping is None or evidence < 1:
            raise NasSmbDemoError("NAS_DEMO_READY_INCOMPLETE")
        active[document.document_id] = document.active_document_version_id
    return active


def _validate_sync_result(
    db,
    *,
    target: _DemoTarget,
    before: _Snapshot,
    result: NasSmbSyncResult,
    phase: str,
) -> _Snapshot:
    after = _snapshot(db, target)
    expected_count = 3 if phase in {"confirmed-delete", "current-confirmed-delete"} else 4
    active = _validate_ready(db, target, expected_count=expected_count)
    if (
        result.sync_generation != before.generation + 1
        or after.generation != result.sync_generation
        or after.cursor != result.change_cursor
        or after.completed_sync_events != before.completed_sync_events + 1
    ):
        raise NasSmbDemoError("NAS_DEMO_CHECKPOINT_INVALID")
    if phase == "initial" and (before.active_versions or result.ready_files != 4):
        raise NasSmbDemoError("NAS_DEMO_INITIAL_INCOMPLETE")
    if phase == "incremental":
        changed = {key for key, value in active.items() if before.active_versions.get(key) != value}
        if len(changed) != 1 or result.ready_files != 1:
            raise NasSmbDemoError("NAS_DEMO_INCREMENTAL_INCOMPLETE")
    if phase == "confirmed-delete" and result.reconcile_required != 1:
        raise NasSmbDemoError("NAS_DEMO_DELETE_NOT_CONFIRMED")
    if phase in _CURRENT_SOURCE_PHASES:
        expected_paths = set(_CURRENT_SOURCE_BASE_PATHS)
        if phase != "current-confirmed-delete":
            expected_paths.add(_CURRENT_SOURCE_TRANSIENT_PATH)
        if set(after.active_versions_by_path) != expected_paths:
            raise NasSmbDemoError("NAS_DEMO_DOCUMENT_SET_INVALID")
        if any(
            after.active_versions_by_path.get(path)
            != before.active_versions_by_path.get(path)
            for path in _CURRENT_SOURCE_BASE_PATHS
        ):
            raise NasSmbDemoError("NAS_DEMO_CURRENT_SOURCE_DRIFT")
        expected_processed = 3 if phase == "current-confirmed-delete" else 4
        if result.processed_files != expected_processed or result.skipped_files != 0:
            raise NasSmbDemoError("NAS_DEMO_CURRENT_COUNTERS_INVALID")
        if phase == "current-baseline":
            if (
                result.ready_files != 1
                or result.unchanged_files != 3
                or result.reconcile_required != 0
            ):
                raise NasSmbDemoError("NAS_DEMO_CURRENT_BASELINE_INCOMPLETE")
        elif phase == "current-incremental":
            changed_paths = {
                path
                for path, version_id in after.active_versions_by_path.items()
                if before.active_versions_by_path.get(path) != version_id
            }
            if (
                changed_paths != {_CURRENT_SOURCE_TRANSIENT_PATH}
                or result.ready_files != 1
                or result.unchanged_files != 3
                or result.reconcile_required != 0
            ):
                raise NasSmbDemoError("NAS_DEMO_CURRENT_INCREMENTAL_INCOMPLETE")
        elif (
            result.reconcile_required != 1
            or result.ready_files != 0
            or result.unchanged_files != 3
        ):
            raise NasSmbDemoError("NAS_DEMO_CURRENT_DELETE_NOT_CONFIRMED")
    return after


def _wait_for_confirmed_delete(
    session_factory,
    *,
    target: _DemoTarget,
    expected_source_path: str | None = None,
    timeout_seconds: int = 90,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        with session_factory() as db:
            query = select(KnowledgeSourceItem).where(
                KnowledgeSourceItem.tenant_id == target.tenant.tenant_id,
                KnowledgeSourceItem.source_id == target.source.source_id,
                KnowledgeSourceItem.status == "DELETED",
            )
            if expected_source_path is not None:
                query = query.where(KnowledgeSourceItem.source_path == expected_source_path)
            deleted_items = tuple(db.scalars(query))
            if len(deleted_items) == 1:
                document = db.get(Document, deleted_items[0].document_id)
                nonretired = int(
                    db.scalar(
                        select(func.count())
                        .select_from(KnowledgeRuntimeMapping)
                        .where(
                            KnowledgeRuntimeMapping.tenant_id == target.tenant.tenant_id,
                            KnowledgeRuntimeMapping.document_id == deleted_items[0].document_id,
                            KnowledgeRuntimeMapping.status != "RETIRED",
                        )
                    )
                    or 0
                )
                if (
                    document is not None
                    and document.lifecycle_status == "DELETED"
                    and document.active_document_version_id is None
                    and nonretired == 0
                ):
                    return
        time.sleep(1)
    raise NasSmbDemoError("NAS_DEMO_DELETE_CLEANUP_TIMEOUT")


class _RuntimeMustNotBeCalled:
    def resolve(self, *args, **kwargs):
        raise NasSmbDemoError("NAS_DEMO_DENIED_RUNTIME_CALLED")


def _execute_denied_probe(session_factory, *, target: _DemoTarget) -> None:
    guard = _RuntimeMustNotBeCalled()
    with session_factory() as db:
        turn = ConversationQueryService.execute(
            db,
            context=target.denied_context,
            request=ConversationQueryRequest(
                knowledge_base_id=target.knowledge_base.knowledge_base_id,
                question="設備保固有哪些期限需要留意？請附資料來源。",
            ),
            retrieval_provider=guard,
            workflow_provider=guard,
        )
        event = db.scalar(
            select(Event)
            .where(
                Event.tenant_id == target.tenant.tenant_id,
                Event.actor_id == target.denied_context.user.user_id,
                Event.event_type == "permission.denied",
                Event.trace_id == turn.message.trace_id,
                Event.resource_type == "knowledge_base",
                Event.resource_id == str(target.knowledge_base.knowledge_base_id),
            )
        )
        if (
            turn.message.answer_status is not AnswerStatus.DENIED
            or turn.citations
            or event is None
            or event.payload
            != {
                "knowledge_base_id": str(target.knowledge_base.knowledge_base_id),
                "requested_scope": "KNOWLEDGE_QUERY",
                "policy": "KNOWLEDGE_ACL",
                "channel": "WEB_API",
                "result": "DENIED",
            }
        ):
            raise NasSmbDemoError("NAS_DEMO_PERMISSION_DENIAL_FAILED")


def _execute_qna_probe(session_factory, *, target: _DemoTarget, settings, secret_store) -> None:
    if not target.answer_runtime_available:
        raise NasSmbDemoError("ANSWER_RUNTIME_UNAVAILABLE")
    retrieval = DifyRetrievalAdapterProvider(
        secret_store=secret_store, base_url=settings.dify_internal_url, timeout_seconds=30
    )
    workflow = DifyAnswerWorkflowProvider(
        secret_store=secret_store, base_url=settings.dify_internal_url, timeout_seconds=120
    )
    with session_factory() as db:
        turn = ConversationQueryService.execute(
            db,
            context=target.qna_context,
            request=ConversationQueryRequest(
                knowledge_base_id=target.knowledge_base.knowledge_base_id,
                question="設備保固有哪些期限需要留意？請附資料來源。",
            ),
            retrieval_provider=retrieval,
            workflow_provider=workflow,
        )
        if turn.message.answer_status not in {AnswerStatus.ANSWERED, AnswerStatus.PARTIAL} or not turn.citations:
            raise NasSmbDemoError("NAS_DEMO_QNA_FAILED")
        if any(citation.source_id != target.source.source_id for citation in turn.citations):
            raise NasSmbDemoError("NAS_DEMO_CITATION_FAILED")


def _credential_payload(raw: str) -> tuple[str, str]:
    try:
        payload = json.loads(raw)
        if set(payload) != {"username", "password"}:
            raise ValueError
        username = payload["username"]
        password = payload["password"]
        if not isinstance(username, str) or not isinstance(password, str) or not username or not password:
            raise ValueError
        return username, password
    except (TypeError, ValueError, json.JSONDecodeError):
        raise NasSmbDemoError("NAS_DEMO_CREDENTIAL_INVALID") from None


def run_nas_smb_demo() -> str:
    started_at = datetime.now(timezone.utc)
    monotonic_start = time.monotonic()
    settings = get_runtime_ingestion_worker_settings()
    source_commit_sha = _validated_source_commit(os.environ.get("AI_BOX_SOURCE_COMMIT_SHA", ""))
    if settings.source_commit_sha != source_commit_sha or source_commit_sha != _validated_source_commit(
        os.environ.get("AI_BOX_DEMO_SOURCE_COMMIT_SHA", "")
    ):
        raise NasSmbDemoError("SOURCE_SHA_MISMATCH")
    phase = validated_phase(os.environ.get("AI_BOX_DEMO_NAS_PHASE", "").strip())
    is_baseline_recovery = phase == _CURRENT_BASELINE_RECOVERY_PHASE
    is_confirmed_delete_recovery = (
        phase == _CURRENT_CONFIRMED_DELETE_RECOVERY_PHASE
    )
    is_recovery = is_baseline_recovery or is_confirmed_delete_recovery
    failed_source_commit_sha = (
        _validated_source_commit(
            os.environ.get("AI_BOX_DEMO_NAS_FAILED_SOURCE_COMMIT_SHA", "")
        )
        if is_recovery
        else None
    )
    if is_recovery and failed_source_commit_sha == source_commit_sha:
        raise NasSmbDemoError("NAS_DEMO_RECOVERY_SOURCE_SHA_INVALID")
    if not is_recovery:
        require_private_mount_namespace()
    tenant_id = _required_uuid("AI_BOX_DEMO_TENANT_ID")
    deployment_id = _required_uuid("AI_BOX_DEMO_DEPLOYMENT_ID")
    source_id = _required_uuid("AI_BOX_DEMO_NAS_SOURCE_ID")
    owner_id = _required_uuid("AI_BOX_DEMO_OWNER_MEMBERSHIP_ID")
    qna_id = (
        _required_uuid("AI_BOX_DEMO_QA_MEMBERSHIP_ID")
        if is_confirmed_delete_recovery
        else None
    )
    denied_id = _required_uuid("AI_BOX_DEMO_DENIED_MEMBERSHIP_ID")
    operation_id = (
        _required_uuid("AI_BOX_DEMO_NAS_OPERATION_ID")
        if phase in _CURRENT_SOURCE_PHASES or is_recovery
        else None
    )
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
            owner_membership_id=owner_id,
            qna_membership_id=qna_id,
            denied_membership_id=denied_id,
            deployment_mode=settings.deployment_mode,
            strict_actor_authority=phase in _CURRENT_SOURCE_PHASES or is_recovery,
        )
        before = _snapshot(db, target)
        if is_baseline_recovery:
            failed_receipt_sha256 = _validate_failed_current_baseline_receipt(
                os.environ.get("AI_BOX_DEMO_NAS_PRIOR_RECEIPT", ""),
                failed_source_commit_sha=failed_source_commit_sha,
            )
            _validate_current_baseline_recovery_state(
                db,
                target=target,
                snapshot=before,
            )
        elif is_confirmed_delete_recovery:
            historical = _validate_confirmed_delete_recovery_receipts(
                raw_prior_receipt=os.environ.get(
                    "AI_BOX_DEMO_NAS_PRIOR_RECEIPT", ""
                ),
                raw_failed_receipt=os.environ.get(
                    "AI_BOX_DEMO_NAS_FAILED_RECEIPT", ""
                ),
                raw_failed_recovery_attempt_1=os.environ.get(
                    "AI_BOX_DEMO_NAS_FAILED_RECOVERY_RECEIPT_1", ""
                ),
                failed_recovery_attempt_1_source_sha=os.environ.get(
                    "AI_BOX_DEMO_NAS_FAILED_RECOVERY_SOURCE_SHA_1", ""
                ),
                raw_failed_recovery_attempt_2=os.environ.get(
                    "AI_BOX_DEMO_NAS_FAILED_RECOVERY_RECEIPT_2", ""
                ),
                failed_recovery_attempt_2_source_sha=os.environ.get(
                    "AI_BOX_DEMO_NAS_FAILED_RECOVERY_SOURCE_SHA_2", ""
                ),
                current_source_commit_sha=source_commit_sha,
                failed_source_commit_sha=failed_source_commit_sha,
                operation_id=operation_id,
                current=before,
            )
            before_actor_authority = _validate_recovery_actor_authority(
                db, target=target
            )
            before_recovery = _validate_confirmed_delete_recovery_state(
                db,
                target=target,
                snapshot=before,
                historical=historical,
            )
        else:
            username, password = _credential_payload(
                secret_store.read(db, tenant_id, target.credential_ref)
            )
    if is_baseline_recovery:
        _execute_denied_probe(session_factory, target=target)
        _execute_qna_probe(
            session_factory,
            target=target,
            settings=settings,
            secret_store=secret_store,
        )
        with session_factory() as db:
            after_recovery = _snapshot(db, target)
            _validate_current_baseline_recovery_state(
                db,
                target=target,
                snapshot=after_recovery,
            )
        if after_recovery != before:
            raise NasSmbDemoError("NAS_DEMO_RECOVERY_MUTATION_DETECTED")
        return canonical_receipt(
            build_current_baseline_recovery_receipt(
                source_commit_sha=source_commit_sha,
                failed_source_commit_sha=failed_source_commit_sha,
                operation_id=operation_id,
                after=after_recovery,
                failed_receipt_sha256=failed_receipt_sha256,
            )
        )
    if is_confirmed_delete_recovery:
        _execute_denied_probe(session_factory, target=target)
        _execute_qna_probe(
            session_factory,
            target=target,
            settings=settings,
            secret_store=secret_store,
        )
        with session_factory() as db:
            refreshed_target = _preflight_target(
                db,
                tenant_id=tenant_id,
                deployment_id=deployment_id,
                source_id=source_id,
                owner_membership_id=owner_id,
                qna_membership_id=qna_id,
                denied_membership_id=denied_id,
                deployment_mode=settings.deployment_mode,
                strict_actor_authority=True,
            )
            after_actor_authority = _validate_recovery_actor_authority(
                db, target=refreshed_target
            )
            after = _snapshot(db, refreshed_target)
            after_recovery = _validate_confirmed_delete_recovery_state(
                db,
                target=refreshed_target,
                snapshot=after,
                historical=historical,
            )
        if (
            after_recovery.terminal_state_fingerprint
            != before_recovery.terminal_state_fingerprint
            or after_actor_authority.actor_authority_fingerprint
            != before_actor_authority.actor_authority_fingerprint
        ):
            raise NasSmbDemoError("NAS_DEMO_RECOVERY_MUTATION_DETECTED")
        return canonical_receipt(
            build_confirmed_delete_recovery_closure_receipt(
                source_commit_sha=source_commit_sha,
                failed_source_commit_sha=failed_source_commit_sha,
                operation_id=operation_id,
                historical=historical,
                proof=after_recovery,
                actor_authority=after_actor_authority,
            )
        )
    _validate_phase_precondition(before, phase)
    prior_chain_fingerprint = (
        _validate_prior_continuation_receipt(
            raw_receipt=os.environ.get("AI_BOX_DEMO_NAS_PRIOR_RECEIPT", ""),
            source_commit_sha=source_commit_sha,
            operation_id=operation_id,
            phase=phase,
            before=before,
        )
        if operation_id is not None
        else ""
    )

    _MOUNTPOINT.mkdir(mode=0o700, parents=True, exist_ok=True)
    profile = CifsMountProfile(
        NAS_SMB_HERO_APPROVED_IPV4,
        NAS_SMB_HERO_SHARE_NAME,
        _MOUNTPOINT,
    )
    with mounted_cifs_share(profile, username=username, password=password) as mounted_root:
        adapter = MountedShareAdapter(
            mounted_root,
            expected_scope_ref=NAS_SMB_HERO_SCOPE_REF,
            max_file_bytes=52_428_800,
        )
        snapshot: MaterializedShareSnapshot = adapter.materialize_snapshot(
            settings.runtime_ingestion_scratch_root
        )
    try:
        with session_factory() as db:
            runtime_adapter = _runtime_adapter(db, target, secret_store, settings)
            result = NasSmbSyncService.sync_once(
                db,
                tenant_id=tenant_id,
                source_id=source_id,
                actor_membership_id=owner_id,
                snapshot=snapshot,
                cleanup_dispatcher=PgQueuerBackgroundJobDispatcher(db),
                normalizer=_normalizer(settings),
                runtime_adapter=runtime_adapter,
                configured_deployment_mode=settings.deployment_mode,
                app_version=settings.app_version,
                source_commit_sha=source_commit_sha,
            )
    finally:
        snapshot.cleanup()
    with session_factory() as db:
        after = _validate_sync_result(
            db, target=target, before=before, result=result, phase=phase
        )
    if phase in {"confirmed-delete", "current-confirmed-delete"}:
        _wait_for_confirmed_delete(
            session_factory,
            target=target,
            expected_source_path=(
                _CURRENT_SOURCE_TRANSIENT_PATH
                if phase == "current-confirmed-delete"
                else None
            ),
        )
    _execute_denied_probe(session_factory, target=target)
    _execute_qna_probe(session_factory, target=target, settings=settings, secret_store=secret_store)

    common_completed = {
        "permission_denial": "PASS",
        "permission_denied_audit": "PASS",
        "qna": "PASS",
        "citation": "PASS",
        "sync_audit": "PASS",
    }
    if phase in _CURRENT_SOURCE_PHASES:
        continuation_chain = _build_continuation_chain(
            source_commit_sha=source_commit_sha,
            operation_id=operation_id,
            phase=phase,
            before=before,
            after=after,
            prior_chain_fingerprint=prior_chain_fingerprint,
        )
        completed = {
            **common_completed,
            {
                "current-baseline": "current_source_baseline",
                "current-incremental": "current_source_incremental",
                "current-confirmed-delete": "current_source_confirmed_delete",
            }[phase]: "PASS",
        }
    else:
        completed = {
            "four_format_ready": "PASS",
            **common_completed,
            {
                "initial": "initial_sync",
                "incremental": "incremental_sync",
                "confirmed-delete": "confirmed_delete",
            }[phase]: "PASS",
        }
    if phase not in {"confirmed-delete", "current-confirmed-delete"}:
        stop_code = {
            "initial": "WAITING_FOR_OPERATOR_INCREMENTAL_CHANGE",
            "incremental": "WAITING_FOR_OPERATOR_CONFIRMED_DELETE",
            "current-baseline": "WAITING_FOR_OPERATOR_CURRENT_INCREMENTAL_CHANGE",
            "current-incremental": "WAITING_FOR_OPERATOR_CURRENT_CONFIRMED_DELETE",
        }[phase]
        return canonical_receipt(
            build_blocked_receipt(
                source_commit_sha=source_commit_sha,
                phase=phase,
                stop_code=stop_code,
                completed_gates=completed,
                continuation_chain=(
                    continuation_chain if phase in _CURRENT_SOURCE_PHASES else None
                ),
            )
        )
    if phase == "current-confirmed-delete":
        gates = {name: "PASS" for name in _CONTINUATION_GATE_NAMES}
        return canonical_receipt(
            build_continuation_pass_receipt(
                source_commit_sha=source_commit_sha,
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
                duration_seconds=int(time.monotonic() - monotonic_start),
                gates=gates,
                continuation_chain=continuation_chain,
            )
        )
    gates = {name: "PASS" for name in _GATE_NAMES}
    return canonical_receipt(
        build_pass_receipt(
            source_commit_sha=source_commit_sha,
            started_at=started_at,
            finished_at=datetime.now(timezone.utc),
            duration_seconds=int(time.monotonic() - monotonic_start),
            gates=gates,
        )
    )


def main() -> None:
    source_commit = os.environ.get("AI_BOX_DEMO_SOURCE_COMMIT_SHA", "")
    phase = os.environ.get("AI_BOX_DEMO_NAS_PHASE", "")
    try:
        encoded = run_nas_smb_demo()
    except (NasSmbDemoError, CifsMountError, MountedShareError, NasSmbSyncFailed) as exc:
        raw_code = getattr(exc, "code", str(exc))
        if hasattr(raw_code, "value"):
            raw_code = raw_code.value
        normalized_code = str(raw_code).replace(":", "_")
        stop_code = (
            normalized_code
            if _SAFE_STOP_CODE.fullmatch(normalized_code)
            else "NAS_DEMO_RUNNER_INVALID_INPUT"
        )
        try:
            encoded = canonical_receipt(
                build_blocked_receipt(
                    source_commit_sha=source_commit,
                    phase=phase,
                    stop_code=stop_code,
                    completed_gates={},
                )
            )
        except NasSmbDemoError:
            raise SystemExit("DEMO-NAS runner input is invalid") from None
    print(encoded)
    if json.loads(encoded)["status"] == "PASS":
        print(
            "QNA_SEMANTICS_UNVERIFIED: qna=PASS checks answer status and citation "
            "provenance only; verify the natural-language answer against source "
            "conditions before claiming DEMO-NAS acceptance.",
            file=sys.stderr,
        )
    else:
        raise SystemExit(3)


if __name__ == "__main__":
    main()
