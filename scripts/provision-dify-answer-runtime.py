#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hmac
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import NoReturn

from pydantic import SecretStr, ValidationError
from sqlalchemy import exists, func, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.answer_contract import (
    AnswerWorkflowModelOutputInvalid,
    AnswerWorkflowOutput,
    AnswerWorkflowRequest,
)
from app.answer_runtime_binding import (
    AnswerRuntimeBindingError,
    AnswerRuntimeBindingFailureCode,
    AnswerRuntimeBindingService,
)
from app.db import get_session_factory
from app.dify_answer_runtime_bootstrap import (
    DifyAnswerRuntimeBootstrapClient,
    DifyAnswerRuntimeBootstrapError,
    DifyAnswerRuntimeBootstrapErrorCode,
    DifyProvisionedAnswerRuntime,
)
from app.dify_answer_workflow import DifyAnswerWorkflowAdapter
from app.dify_runtime_adapter import UrllibJsonTransport
from app.model_provider_configuration import (
    ACTIVE_SECRET_TYPE, CANDIDATE_SECRET_TYPE,
    ModelProviderConfigurationInput, parse_provider_envelope,
)
from app.models import (
    AnswerRuntimeBinding,
    Deployment,
    Event,
    KnowledgeRuntimeBinding,
    Tenant,
    secret_records,
)
from app.secret_store import (
    EnvironmentMasterKeyProvider,
    LocalEncryptedSecretStore,
    SecretStoreError,
)


_SUPPORTED_RUNTIME = "DIFY"
_SUPPORTED_RUNTIME_VERSION = "1.17.0"
_ANSWER_SECRET_TYPE = "DIFY_ANSWER_APP_SERVICE_TOKEN"
_DATASET_SECRET_TYPE = "DIFY_DATASET_SERVICE_TOKEN"
_ADMIN_EMAIL = "runtime-smoke@aibox.invalid"
_ALLOWED_DEPLOYMENT_MODES = frozenset({"CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"})
_MAX_DSL_BYTES = 1_048_576
_DIRECT_VALIDATION_CANARY = "AIBOX-ENTERPRISE-KNOWLEDGE-7F3A"
_DIFY_BOOTSTRAP_ADVISORY_LOCK_ID = 1_017_215_496_789_451_139
_ANSWER_RECONCILE_EXECUTION_LOCK_ID = 1_017_215_496_789_451_140
_AUTHORIZATION_EVENT = "runtime.answer.generation.authorized"
_DSL_ARTIFACT = "deploy/dify/enterprise-knowledge-answer-v1.yml"


class _Candidate:
    __slots__ = ("binding_id", "generation_id", "credential_ref")

    def __init__(
        self,
        *,
        binding_id: uuid.UUID,
        generation_id: str,
        credential_ref: uuid.UUID | None,
    ) -> None:
        self.binding_id = binding_id
        self.generation_id = generation_id
        self.credential_ref = credential_ref


class _ProductPlan:
    __slots__ = ("mode", "candidate")

    def __init__(self, *, mode: str, candidate: _Candidate | None) -> None:
        self.mode = mode
        self.candidate = candidate


class ProvisioningStop(RuntimeError):
    def __init__(self, code: str, *, primary_code: str | None = None) -> None:
        self.code = code
        self.primary_code = primary_code
        super().__init__(code)


def _stop(code: str, *, primary_code: str | None = None) -> NoReturn:
    raise ProvisioningStop(code, primary_code=primary_code)


class _ActiveAnswerCredential:
    __slots__ = (
        "binding_id",
        "runtime_app_id",
        "runtime_workflow_id",
        "credential_ref",
        "remote_runtime_present",
        "runtime_app_key_id",
        "api_token",
    )

    def __init__(
        self,
        *,
        binding_id: uuid.UUID,
        runtime_app_id: str,
        runtime_workflow_id: str,
        credential_ref: uuid.UUID,
        remote_runtime_present: bool,
        runtime_app_key_id: str | None,
        api_token: SecretStr,
    ) -> None:
        self.binding_id = binding_id
        self.runtime_app_id = runtime_app_id
        self.runtime_workflow_id = runtime_workflow_id
        self.credential_ref = credential_ref
        self.remote_runtime_present = remote_runtime_present
        self.runtime_app_key_id = runtime_app_key_id
        self.api_token = api_token


def _preflight_target(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    deployment_id: uuid.UUID,
    deployment_mode: str,
    environment: str,
) -> None:
    if deployment_mode not in _ALLOWED_DEPLOYMENT_MODES or not environment.strip():
        _stop("TARGET_IDENTITY_MISMATCH")
    try:
        tenant = db.scalar(
            select(Tenant).where(
                Tenant.tenant_id == tenant_id,
                Tenant.status == "ACTIVE",
            )
        )
        deployment = db.scalar(
            select(Deployment).where(
                Deployment.tenant_id == tenant_id,
                Deployment.deployment_id == deployment_id,
            )
        )
        target = (
            tenant is not None,
            deployment is not None,
            None if deployment is None else deployment.deployment_mode,
            None if deployment is None else deployment.environment,
            None if deployment is None else deployment.lifecycle_status,
        )
    except SQLAlchemyError:
        _stop("TARGET_PREFLIGHT_UNAVAILABLE")
    finally:
        db.rollback()
    if (
        not target[0]
        or not target[1]
        or target[2] != deployment_mode
        or target[3] != environment
        or target[4] != "ACTIVE"
    ):
        _stop("TARGET_IDENTITY_MISMATCH")


def _acquire_workspace_lock(db: Session) -> None:
    try:
        db.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": _DIFY_BOOTSTRAP_ADVISORY_LOCK_ID},
        )
    except SQLAlchemyError:
        _stop("DIFY_WORKSPACE_OWNERSHIP_UNAVAILABLE")


def _lock_target(db: Session, args: argparse.Namespace) -> None:
    tenant = db.scalar(
        select(Tenant)
        .where(Tenant.tenant_id == args.tenant_id, Tenant.status == "ACTIVE")
        .with_for_update()
    )
    deployment = db.scalar(
        select(Deployment)
        .where(
            Deployment.tenant_id == args.tenant_id,
            Deployment.deployment_id == args.deployment_id,
        )
        .with_for_update()
    )
    if (
        tenant is None
        or deployment is None
        or deployment.deployment_mode != args.deployment_mode
        or deployment.environment != args.environment
        or deployment.lifecycle_status != "ACTIVE"
    ):
        _stop("TARGET_IDENTITY_MISMATCH")


def _assert_dify_workspace_ownership(db: Session, *, tenant_id: uuid.UUID) -> None:
    other_dataset_secret = db.scalar(
        select(secret_records.c.secret_id)
        .where(
            secret_records.c.tenant_id != tenant_id,
            secret_records.c.secret_type == _DATASET_SECRET_TYPE,
            secret_records.c.status == "ACTIVE",
        )
        .limit(1)
    )
    other_knowledge = db.scalar(
        select(KnowledgeRuntimeBinding.binding_id)
        .where(
            KnowledgeRuntimeBinding.tenant_id != tenant_id,
            KnowledgeRuntimeBinding.runtime_type == _SUPPORTED_RUNTIME,
            KnowledgeRuntimeBinding.status.in_(("PROVISIONING", "ACTIVE")),
        )
        .limit(1)
    )
    other_answer = db.scalar(
        select(AnswerRuntimeBinding.binding_id)
        .where(
            AnswerRuntimeBinding.tenant_id != tenant_id,
            AnswerRuntimeBinding.runtime_type == _SUPPORTED_RUNTIME,
            AnswerRuntimeBinding.status.in_(("PROVISIONING", "ACTIVE")),
        )
        .limit(1)
    )
    if any(value is not None for value in (other_dataset_secret, other_knowledge, other_answer)):
        _stop("DIFY_WORKSPACE_TENANT_OWNERSHIP_AMBIGUOUS")


def _active_secret_refs(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    secret_type: str,
) -> tuple[uuid.UUID, ...]:
    refs = tuple(
        db.scalars(
            select(secret_records.c.secret_id)
            .where(
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_type == secret_type,
                secret_records.c.status == "ACTIVE",
            )
            .order_by(secret_records.c.secret_id)
        ).all()
    )
    if not all(isinstance(ref, uuid.UUID) for ref in refs):
        _stop("ANSWER_RUNTIME_PRODUCT_STATE_UNAVAILABLE")
    return refs


def _require_workspace_and_model_authority(db: Session, *, tenant_id: uuid.UUID) -> None:
    dataset_refs = _active_secret_refs(
        db,
        tenant_id=tenant_id,
        secret_type=_DATASET_SECRET_TYPE,
    )
    if len(dataset_refs) != 1:
        _stop(
            "DIFY_DATASET_SERVICE_CREDENTIAL_UNAVAILABLE"
            if not dataset_refs
            else "DIFY_DATASET_SERVICE_CREDENTIAL_AMBIGUOUS"
        )
    active_provider_refs = _active_secret_refs(
        db,
        tenant_id=tenant_id,
        secret_type=ACTIVE_SECRET_TYPE,
    )
    candidate_provider_refs = _active_secret_refs(
        db,
        tenant_id=tenant_id,
        secret_type=CANDIDATE_SECRET_TYPE,
    )
    if len(active_provider_refs) != 1 or candidate_provider_refs:
        _stop("MODEL_PROVIDER_CONFIGURATION_REQUIRED")
    latest = db.scalar(
        select(Event)
        .where(
            Event.tenant_id == tenant_id,
            Event.event_type.in_(
                (
                    "model_provider.configuration.requested",
                    "model_provider.configuration.succeeded",
                    "model_provider.configuration.failed",
                    "model_provider.validation.requested",
                    "model_provider.validation.succeeded",
                    "model_provider.validation.failed",
                    "model_provider.rebind.requested",
                    "model_provider.rebind.succeeded",
                    "model_provider.rebind.failed",
                )
            ),
        )
        .order_by(Event.occurred_at.desc(), Event.event_id.desc())
        .limit(1)
    )
    if latest is None or not latest.event_type.endswith(".succeeded"):
        _stop("MODEL_PROVIDER_CONFIGURATION_REQUIRED")


def _load_active_provider_configuration(
    db: Session, *, tenant_id: uuid.UUID, secret_store: LocalEncryptedSecretStore,
) -> ModelProviderConfigurationInput:
    _require_workspace_and_model_authority(db, tenant_id=tenant_id)
    refs = _active_secret_refs(db, tenant_id=tenant_id, secret_type=ACTIVE_SECRET_TYPE)
    if len(refs) != 1:
        _stop("MODEL_PROVIDER_CONFIGURATION_REQUIRED")
    try:
        return parse_provider_envelope(secret_store.read(db, tenant_id, refs[0]))
    except (SecretStoreError, ValueError, TypeError):
        _stop("MODEL_PROVIDER_CONFIGURATION_REQUIRED")


def _authorization_payload(*, generation_id: str, semantic_digest: str) -> dict[str, object]:
    return {
        "runtime": _SUPPORTED_RUNTIME,
        "runtime_version": _SUPPORTED_RUNTIME_VERSION,
        "runtime_generation_id": generation_id,
        "semantic_digest": semantic_digest,
        "dsl_artifact": _DSL_ARTIFACT,
    }


def _authorization_event(
    *,
    args: argparse.Namespace,
    binding_id: uuid.UUID,
    generation_id: str,
    semantic_digest: str,
) -> Event:
    return Event(
        event_type=_AUTHORIZATION_EVENT,
        tenant_id=args.tenant_id,
        deployment_id=args.deployment_id,
        actor_type="SYSTEM",
        source="installer.dify",
        severity="INFO",
        sensitivity="RESTRICTED",
        resource_type="answer_runtime_binding",
        resource_id=str(binding_id),
        payload=_authorization_payload(
            generation_id=generation_id,
            semantic_digest=semantic_digest,
        ),
    )


def _require_authorized_candidate(
    db: Session,
    *,
    args: argparse.Namespace,
    candidate: AnswerRuntimeBinding,
    semantic_digest: str,
) -> None:
    events = tuple(
        db.scalars(
            select(Event).where(
                Event.tenant_id == args.tenant_id,
                Event.deployment_id == args.deployment_id,
                Event.event_type == _AUTHORIZATION_EVENT,
                Event.resource_type == "answer_runtime_binding",
                Event.resource_id == str(candidate.binding_id),
            )
        ).all()
    )
    if len(events) != 1:
        _stop("ANSWER_RUNTIME_GENERATION_AUTHORIZATION_UNAVAILABLE")
    expected = _authorization_payload(
        generation_id=candidate.runtime_generation_id,
        semantic_digest=semantic_digest,
    )
    if events[0].payload != expected:
        payload = events[0].payload if isinstance(events[0].payload, dict) else {}
        if payload.get("semantic_digest") != semantic_digest:
            _stop("ANSWER_RUNTIME_RENDERED_DSL_DRIFT")
        _stop("ANSWER_RUNTIME_GENERATION_AUTHORIZATION_UNAVAILABLE")


def _active_generation_semantic_digest(
    db: Session,
    *,
    args: argparse.Namespace,
    active_binding_id: uuid.UUID,
) -> str:
    binding = db.scalar(
        select(AnswerRuntimeBinding).where(
            AnswerRuntimeBinding.tenant_id == args.tenant_id,
            AnswerRuntimeBinding.binding_id == active_binding_id,
            AnswerRuntimeBinding.status == "ACTIVE",
        )
    )
    if binding is None:
        _stop("ANSWER_RUNTIME_BINDING_DRIFT")
    generation_id = binding.runtime_generation_id
    if (
        not isinstance(generation_id, str)
        or len(generation_id) != 32
        or any(character not in "0123456789abcdef" for character in generation_id)
    ):
        _stop("ANSWER_RUNTIME_GENERATION_AUTHORIZATION_UNAVAILABLE")
    events = tuple(
        db.scalars(
            select(Event).where(
                Event.tenant_id == args.tenant_id,
                Event.deployment_id == args.deployment_id,
                Event.event_type == _AUTHORIZATION_EVENT,
                Event.resource_type == "answer_runtime_binding",
                Event.resource_id == str(active_binding_id),
            )
        ).all()
    )
    if len(events) != 1 or not isinstance(events[0].payload, dict):
        _stop("ANSWER_RUNTIME_GENERATION_AUTHORIZATION_UNAVAILABLE")
    digest = events[0].payload.get("semantic_digest")
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(character not in "0123456789abcdef" for character in digest)
        or events[0].payload
        != _authorization_payload(
            generation_id=generation_id,
            semantic_digest=digest,
        )
    ):
        _stop("ANSWER_RUNTIME_GENERATION_AUTHORIZATION_UNAVAILABLE")
    return digest


def _plan_product_state(
    db: Session,
    *,
    args: argparse.Namespace,
    semantic_digest: str,
    authorize_replacement: bool = False,
) -> _ProductPlan:
    _acquire_workspace_lock(db)
    _lock_target(db, args)
    _assert_dify_workspace_ownership(db, tenant_id=args.tenant_id)
    _require_workspace_and_model_authority(db, tenant_id=args.tenant_id)
    bindings = tuple(
        db.scalars(
            select(AnswerRuntimeBinding)
            .where(
                AnswerRuntimeBinding.tenant_id == args.tenant_id,
                AnswerRuntimeBinding.runtime_type == _SUPPORTED_RUNTIME,
                AnswerRuntimeBinding.status.in_(("PROVISIONING", "ACTIVE")),
            )
            .order_by(AnswerRuntimeBinding.created_at, AnswerRuntimeBinding.binding_id)
            .with_for_update()
        ).all()
    )
    active = tuple(item for item in bindings if item.status == "ACTIVE")
    provisioning = tuple(item for item in bindings if item.status == "PROVISIONING")
    if len(active) > 1 or len(provisioning) > 1:
        _stop("ANSWER_RUNTIME_BINDING_AMBIGUOUS")

    answer_refs = set(
        _active_secret_refs(
            db,
            tenant_id=args.tenant_id,
            secret_type=_ANSWER_SECRET_TYPE,
        )
    )
    expected_refs = {
        ref
        for ref in (
            active[0].credential_ref if active else None,
            provisioning[0].credential_ref if provisioning else None,
        )
        if isinstance(ref, uuid.UUID)
    }
    if answer_refs != expected_refs:
        _stop("ANSWER_RUNTIME_CREDENTIAL_INVENTORY_AMBIGUOUS")

    if provisioning:
        candidate = provisioning[0]
        _require_authorized_candidate(
            db,
            args=args,
            candidate=candidate,
            semantic_digest=semantic_digest,
        )
        return _ProductPlan(
            mode="RESUME_REPLACEMENT" if active else "RESUME",
            candidate=_Candidate(
                binding_id=candidate.binding_id,
                generation_id=candidate.runtime_generation_id,
                credential_ref=candidate.credential_ref,
            ),
        )

    if active and not authorize_replacement:
        return _ProductPlan(mode="VALIDATE_ACTIVE", candidate=None)
    if not active and answer_refs:
        _stop("ANSWER_RUNTIME_CREDENTIAL_INVENTORY_AMBIGUOUS")

    binding = AnswerRuntimeBindingService.begin(
        db,
        tenant_id=args.tenant_id,
        runtime_type=_SUPPORTED_RUNTIME,
    )
    db.add(
        _authorization_event(
            args=args,
            binding_id=binding.binding_id,
            generation_id=binding.runtime_generation_id,
            semantic_digest=semantic_digest,
        )
    )
    return _ProductPlan(
        mode="START_REPLACEMENT" if active else "START",
        candidate=_Candidate(
            binding_id=binding.binding_id,
            generation_id=binding.runtime_generation_id,
            credential_ref=None,
        ),
    )
def _preflight_answer_runtime_state(db: Session, *, tenant_id: uuid.UUID) -> None:
    try:
        provisioning_count = db.scalar(
            select(func.count())
            .select_from(AnswerRuntimeBinding)
            .where(
                AnswerRuntimeBinding.tenant_id == tenant_id,
                AnswerRuntimeBinding.runtime_type == _SUPPORTED_RUNTIME,
                AnswerRuntimeBinding.status == "PROVISIONING",
            )
        )
        active_count = db.scalar(
            select(func.count())
            .select_from(AnswerRuntimeBinding)
            .where(
                AnswerRuntimeBinding.tenant_id == tenant_id,
                AnswerRuntimeBinding.runtime_type == _SUPPORTED_RUNTIME,
                AnswerRuntimeBinding.status == "ACTIVE",
            )
        )
        orphan_secret = db.scalar(
            select(secret_records.c.secret_id)
            .where(
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_type == _ANSWER_SECRET_TYPE,
                secret_records.c.status == "ACTIVE",
                ~exists(
                    select(AnswerRuntimeBinding.binding_id).where(
                        AnswerRuntimeBinding.tenant_id == tenant_id,
                        AnswerRuntimeBinding.runtime_type == _SUPPORTED_RUNTIME,
                        AnswerRuntimeBinding.status == "ACTIVE",
                        AnswerRuntimeBinding.credential_ref == secret_records.c.secret_id,
                    )
                ),
            )
            .limit(1)
        )
    except SQLAlchemyError:
        _stop("ANSWER_RUNTIME_STATE_PREFLIGHT_UNAVAILABLE")
    finally:
        db.rollback()
    if (
        not isinstance(provisioning_count, int)
        or isinstance(provisioning_count, bool)
        or not isinstance(active_count, int)
        or isinstance(active_count, bool)
    ):
        _stop("ANSWER_RUNTIME_STATE_PREFLIGHT_UNAVAILABLE")
    if provisioning_count != 0 or active_count not in {0, 1} or orphan_secret is not None:
        _stop("ANSWER_RUNTIME_PRIOR_INCOMPLETE_GENERATION")


def _read_dsl(path: Path) -> str:
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_file() or resolved.is_symlink():
            _stop("DSL_ARTIFACT_INVALID")
        raw = resolved.read_bytes()
        if not raw or len(raw) > _MAX_DSL_BYTES:
            _stop("DSL_ARTIFACT_INVALID")
        return raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        _stop("DSL_ARTIFACT_INVALID")


def _validated_at() -> datetime:
    return datetime.now(timezone.utc)


def _validate_direct_output(
    raw_output: object,
    *,
    expected_canary: str,
) -> AnswerWorkflowOutput:
    try:
        output = AnswerWorkflowOutput.model_validate(raw_output)
    except (ValidationError, TypeError, ValueError):
        _stop("DIRECT_VALIDATION_FAILED")
    if (
        output.used_evidence_ids != ("E1",)
        or output.reviewed_evidence_ids != ("E1",)
        or output.conflicting_evidence_ids
        or output.limited_evidence_ids
        or output.insufficient_evidence
        or expected_canary not in output.answer_text
    ):
        _stop("DIRECT_VALIDATION_FAILED")
    return output


def _pass_receipt() -> dict[str, object]:
    return {
        "format": "AI_BOX_DIFY_ANSWER_PROVISION_RESULT",
        "version": 1,
        "status": "PASS",
        "runtime": _SUPPORTED_RUNTIME,
        "runtime_version": _SUPPORTED_RUNTIME_VERSION,
        "binding_status": "ACTIVE",
        "direct_validation": "PASS",
    }


def _serialize_receipt(receipt: dict[str, object]) -> str:
    return json.dumps(receipt, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _mark_failed(
    *,
    tenant_id: uuid.UUID,
    binding_id: uuid.UUID,
    failure_code: AnswerRuntimeBindingFailureCode,
    credential_ref: uuid.UUID | None = None,
) -> bool:
    session_factory = get_session_factory()
    with session_factory() as db:
        try:
            AnswerRuntimeBindingService.fail(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                code=failure_code,
            )
            if credential_ref is not None:
                retired = db.execute(
                    update(secret_records)
                    .where(
                        secret_records.c.tenant_id == tenant_id,
                        secret_records.c.secret_id == credential_ref,
                        secret_records.c.secret_type == _ANSWER_SECRET_TYPE,
                        secret_records.c.status == "ACTIVE",
                    )
                    .values(status="RETIRED", updated_at=_validated_at())
                )
                if retired.rowcount != 1:
                    remaining_status = db.scalar(
                        select(secret_records.c.status).where(
                            secret_records.c.tenant_id == tenant_id,
                            secret_records.c.secret_id == credential_ref,
                            secret_records.c.secret_type == _ANSWER_SECRET_TYPE,
                        )
                    )
                    if remaining_status is not None:
                        raise RuntimeError("answer credential retirement was incomplete")
            db.commit()
            return True
        except Exception:  # noqa: BLE001 - failure accounting must not mask the primary stop
            db.rollback()
            return False


def _require_failure_accounting(
    *,
    tenant_id: uuid.UUID,
    binding_id: uuid.UUID,
    failure_code: AnswerRuntimeBindingFailureCode,
    credential_ref: uuid.UUID | None = None,
    primary_code: str,
) -> None:
    if not _mark_failed(
        tenant_id=tenant_id,
        binding_id=binding_id,
        failure_code=failure_code,
        credential_ref=credential_ref,
    ):
        _stop(
            "ANSWER_RUNTIME_FAILURE_ACCOUNTING_INCOMPLETE",
            primary_code=primary_code,
        )


def _load_active_answer_credential(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    secret_store: LocalEncryptedSecretStore,
    client: DifyAnswerRuntimeBootstrapClient,
) -> _ActiveAnswerCredential | None:
    try:
        bindings = tuple(
            db.scalars(
                select(AnswerRuntimeBinding).where(
                    AnswerRuntimeBinding.tenant_id == tenant_id,
                    AnswerRuntimeBinding.runtime_type == _SUPPORTED_RUNTIME,
                    AnswerRuntimeBinding.status == "ACTIVE",
                )
            ).all()
        )
        if not bindings:
            db.rollback()
            return None
        if len(bindings) != 1:
            _stop("ANSWER_RUNTIME_PRIOR_INCOMPLETE_GENERATION")
        binding = bindings[0]
        if (
            not isinstance(binding.runtime_app_id, str)
            or not binding.runtime_app_id.strip()
            or not isinstance(binding.runtime_workflow_id, str)
            or not binding.runtime_workflow_id.strip()
            or not isinstance(binding.credential_ref, uuid.UUID)
        ):
            _stop("ACTIVE_ANSWER_CREDENTIAL_UNAVAILABLE")
        secret_type = db.scalar(
            select(secret_records.c.secret_type).where(
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_id == binding.credential_ref,
                secret_records.c.status == "ACTIVE",
            )
        )
        if secret_type != _ANSWER_SECRET_TYPE:
            _stop("ACTIVE_ANSWER_CREDENTIAL_UNAVAILABLE")
        token = SecretStr(secret_store.read(db, tenant_id, binding.credential_ref))
        active_binding_id = binding.binding_id
        runtime_app_id = binding.runtime_app_id.strip()
        runtime_workflow_id = binding.runtime_workflow_id.strip()
        credential_ref = binding.credential_ref
        db.rollback()
    except ProvisioningStop:
        db.rollback()
        raise
    except (SQLAlchemyError, SecretStoreError, TypeError, ValueError):
        db.rollback()
        _stop("ACTIVE_ANSWER_CREDENTIAL_UNAVAILABLE")
    try:
        key_id = client.find_app_key_by_token(runtime_app_id, token)
        remote_runtime_present = True
    except DifyAnswerRuntimeBootstrapError as exc:
        if exc.code is not DifyAnswerRuntimeBootstrapErrorCode.NOT_FOUND:
            raise
        key_id = None
        remote_runtime_present = False
    return _ActiveAnswerCredential(
        binding_id=active_binding_id,
        runtime_app_id=runtime_app_id,
        runtime_workflow_id=runtime_workflow_id,
        credential_ref=credential_ref,
        remote_runtime_present=remote_runtime_present,
        runtime_app_key_id=key_id,
        api_token=token,
    )


def _validate_answer_runtime(
    *,
    args: argparse.Namespace,
    api_token: SecretStr,
    runtime_workflow_id: str,
) -> None:
    workflow = DifyAnswerWorkflowAdapter(
        UrllibJsonTransport(
            base_url=args.runtime_base_url,
            api_token=api_token,
            timeout_seconds=args.validation_timeout_seconds,
            max_response_bytes=262_144,
        ),
        workflow_id=runtime_workflow_id,
    )
    direct_output = workflow.run(
        AnswerWorkflowRequest(
            question="請根據證據回答產品代號。",
            evidence_context=f"[E1]\n內容：產品代號是 {_DIRECT_VALIDATION_CANARY}。",
            authorized_evidence_labels=("E1",),
        )
    )
    _validate_direct_output(
        direct_output,
        expected_canary=_DIRECT_VALIDATION_CANARY,
    )


def _fail_candidate_generation(
    *,
    client: DifyAnswerRuntimeBootstrapClient,
    provisioned: DifyProvisionedAnswerRuntime | None,
    tenant_id: uuid.UUID,
    binding_id: uuid.UUID,
    failure_code: AnswerRuntimeBindingFailureCode,
    credential_ref: uuid.UUID | None,
    primary_code: str,
) -> None:
    if provisioned is not None:
        try:
            client.revoke_exact_app_key(
                provisioned.runtime_app_id,
                provisioned.runtime_app_key_id,
                provisioned.api_token,
            )
        except DifyAnswerRuntimeBootstrapError:
            _stop(
                "ANSWER_RUNTIME_FAILURE_ACCOUNTING_INCOMPLETE",
                primary_code=primary_code,
            )
    _require_failure_accounting(
        tenant_id=tenant_id,
        binding_id=binding_id,
        failure_code=failure_code,
        credential_ref=credential_ref,
        primary_code=primary_code,
    )


def _activation_state(
    *,
    tenant_id: uuid.UUID,
    binding_id: uuid.UUID,
) -> str:
    session_factory = get_session_factory()
    with session_factory() as db:
        try:
            status = db.scalar(
                select(AnswerRuntimeBinding.status).where(
                    AnswerRuntimeBinding.tenant_id == tenant_id,
                    AnswerRuntimeBinding.binding_id == binding_id,
                )
            )
        except SQLAlchemyError:
            db.rollback()
            return "UNKNOWN"
        db.rollback()
    return status if status in {"PROVISIONING", "ACTIVE"} else "UNKNOWN"


def _read_candidate_token(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    candidate: _Candidate,
    secret_store: LocalEncryptedSecretStore,
) -> SecretStr | None:
    if candidate.credential_ref is None:
        return None
    secret_type = db.scalar(
        select(secret_records.c.secret_type).where(
            secret_records.c.tenant_id == tenant_id,
            secret_records.c.secret_id == candidate.credential_ref,
            secret_records.c.status == "ACTIVE",
        )
    )
    if secret_type != _ANSWER_SECRET_TYPE:
        _stop("ANSWER_RUNTIME_CREDENTIAL_UNAVAILABLE")
    try:
        return SecretStr(secret_store.read(db, tenant_id, candidate.credential_ref))
    except (SecretStoreError, TypeError, ValueError):
        _stop("ANSWER_RUNTIME_CREDENTIAL_UNAVAILABLE")


def _commit_candidate_credential(
    *,
    args: argparse.Namespace,
    candidate: _Candidate,
    semantic_digest: str,
    api_token: SecretStr,
    secret_store: LocalEncryptedSecretStore,
) -> uuid.UUID:
    session_factory = get_session_factory()
    with session_factory() as db:
        try:
            _acquire_workspace_lock(db)
            _lock_target(db, args)
            _assert_dify_workspace_ownership(db, tenant_id=args.tenant_id)
            _require_workspace_and_model_authority(db, tenant_id=args.tenant_id)
            row = db.scalar(
                select(AnswerRuntimeBinding)
                .where(
                    AnswerRuntimeBinding.tenant_id == args.tenant_id,
                    AnswerRuntimeBinding.binding_id == candidate.binding_id,
                    AnswerRuntimeBinding.runtime_type == _SUPPORTED_RUNTIME,
                )
                .with_for_update()
            )
            if (
                row is None
                or row.status != "PROVISIONING"
                or row.runtime_generation_id != candidate.generation_id
            ):
                _stop("ANSWER_RUNTIME_BINDING_DRIFT")
            _require_authorized_candidate(
                db,
                args=args,
                candidate=row,
                semantic_digest=semantic_digest,
            )
            if row.credential_ref is not None:
                existing = _read_candidate_token(
                    db,
                    tenant_id=args.tenant_id,
                    candidate=_Candidate(
                        binding_id=row.binding_id,
                        generation_id=row.runtime_generation_id,
                        credential_ref=row.credential_ref,
                    ),
                    secret_store=secret_store,
                )
                if not hmac.compare_digest(
                    existing.get_secret_value(),
                    api_token.get_secret_value(),
                ):
                    _stop("ANSWER_RUNTIME_BINDING_DRIFT")
                credential_ref = row.credential_ref
                db.rollback()
                return credential_ref
            credential_ref = secret_store.store(
                db,
                args.tenant_id,
                _ANSWER_SECRET_TYPE,
                api_token.get_secret_value(),
            )
            row.credential_ref = credential_ref
            db.commit()
            return credential_ref
        except ProvisioningStop:
            db.rollback()
            raise
        except (AnswerRuntimeBindingError, SQLAlchemyError, SecretStoreError):
            db.rollback()
            _stop("ANSWER_RUNTIME_CREDENTIAL_COMMIT_FAILED")


def _read_binding_identity(
    *,
    tenant_id: uuid.UUID,
    binding_id: uuid.UUID,
) -> tuple[object, ...] | None:
    session_factory = get_session_factory()
    with session_factory() as db:
        row = db.scalar(
            select(AnswerRuntimeBinding).where(
                AnswerRuntimeBinding.tenant_id == tenant_id,
                AnswerRuntimeBinding.binding_id == binding_id,
            )
        )
        if row is None:
            db.rollback()
            return None
        identity = (
            row.status,
            row.runtime_generation_id,
            row.runtime_app_id,
            row.runtime_workflow_id,
            row.credential_ref,
        )
        db.rollback()
        return identity


def _activate_candidate(
    *,
    args: argparse.Namespace,
    candidate: _Candidate,
    semantic_digest: str,
    provisioned: DifyProvisionedAnswerRuntime,
) -> str:
    session_factory = get_session_factory()
    try:
        with session_factory() as db:
            _acquire_workspace_lock(db)
            _lock_target(db, args)
            _assert_dify_workspace_ownership(db, tenant_id=args.tenant_id)
            _require_workspace_and_model_authority(db, tenant_id=args.tenant_id)
            row = db.scalar(
                select(AnswerRuntimeBinding)
                .where(
                    AnswerRuntimeBinding.tenant_id == args.tenant_id,
                    AnswerRuntimeBinding.binding_id == candidate.binding_id,
                )
                .with_for_update()
            )
            if (
                row is None
                or row.status != "PROVISIONING"
                or row.runtime_generation_id != candidate.generation_id
                or row.credential_ref != candidate.credential_ref
            ):
                _stop("ANSWER_RUNTIME_BINDING_DRIFT")
            _require_authorized_candidate(
                db,
                args=args,
                candidate=row,
                semantic_digest=semantic_digest,
            )
            AnswerRuntimeBindingService.activate(
                db,
                tenant_id=args.tenant_id,
                binding_id=candidate.binding_id,
                runtime_app_id=provisioned.runtime_app_id,
                runtime_workflow_id=provisioned.runtime_workflow_id,
                credential_ref=candidate.credential_ref,
                validated_at=_validated_at(),
            )
            db.commit()
            return "ACTIVATED"
    except ProvisioningStop:
        raise
    except Exception:  # noqa: BLE001 - commit outcome is reconciled by exact readback
        identity = _read_binding_identity(
            tenant_id=args.tenant_id,
            binding_id=candidate.binding_id,
        )
        expected_active = (
            "ACTIVE",
            candidate.generation_id,
            provisioned.runtime_app_id,
            provisioned.runtime_workflow_id,
            candidate.credential_ref,
        )
        expected_provisioning = (
            "PROVISIONING",
            candidate.generation_id,
            None,
            None,
            candidate.credential_ref,
        )
        if identity == expected_active:
            return "ACK_LOST"
        if identity == expected_provisioning:
            _stop("ANSWER_RUNTIME_ACTIVATION_UNCONFIRMED")
        _stop("ANSWER_RUNTIME_BINDING_DRIFT")


def _retire_replaced_product_credential(
    *,
    tenant_id: uuid.UUID,
    old_binding_id: uuid.UUID,
    old_credential_ref: uuid.UUID,
    new_binding_id: uuid.UUID,
) -> bool:
    session_factory = get_session_factory()
    with session_factory() as db:
        try:
            new_status = db.scalar(
                select(AnswerRuntimeBinding.status)
                .where(
                    AnswerRuntimeBinding.tenant_id == tenant_id,
                    AnswerRuntimeBinding.binding_id == new_binding_id,
                )
                .with_for_update()
            )
            old_reference_status = db.scalar(
                select(AnswerRuntimeBinding.status)
                .where(
                    AnswerRuntimeBinding.tenant_id == tenant_id,
                    AnswerRuntimeBinding.binding_id == old_binding_id,
                    AnswerRuntimeBinding.credential_ref == old_credential_ref,
                )
                .with_for_update()
            )
            if new_status != "ACTIVE" or old_reference_status != "RETIRED":
                raise RuntimeError("answer replacement state is incomplete")
            retired = db.execute(
                update(secret_records)
                .where(
                    secret_records.c.tenant_id == tenant_id,
                    secret_records.c.secret_id == old_credential_ref,
                    secret_records.c.secret_type == _ANSWER_SECRET_TYPE,
                    secret_records.c.status == "ACTIVE",
                )
                .values(status="RETIRED", updated_at=_validated_at())
            )
            if retired.rowcount != 1:
                raise RuntimeError("replaced answer credential retirement was incomplete")
            db.commit()
            return True
        except Exception:  # noqa: BLE001 - post-activation cleanup is a closed operator boundary
            db.rollback()
            return False


def _retire_replaced_generation(
    *,
    client: DifyAnswerRuntimeBootstrapClient,
    active_credential: _ActiveAnswerCredential,
    tenant_id: uuid.UUID,
    new_binding_id: uuid.UUID,
) -> None:
    if active_credential.runtime_app_key_id is not None:
        try:
            client.revoke_exact_app_key(
                active_credential.runtime_app_id,
                active_credential.runtime_app_key_id,
                active_credential.api_token,
            )
        except DifyAnswerRuntimeBootstrapError:
            _stop("ANSWER_RUNTIME_POST_ACTIVATION_RETIREMENT_INCOMPLETE")
    if not _retire_replaced_product_credential(
        tenant_id=tenant_id,
        old_binding_id=active_credential.binding_id,
        old_credential_ref=active_credential.credential_ref,
        new_binding_id=new_binding_id,
    ):
        _stop("ANSWER_RUNTIME_POST_ACTIVATION_RETIREMENT_INCOMPLETE")


def _provision(args: argparse.Namespace) -> dict[str, object]:
    if args.runtime != _SUPPORTED_RUNTIME or args.runtime_version != _SUPPORTED_RUNTIME_VERSION:
        _stop("RUNTIME_VERSION_UNSUPPORTED")
    dsl_template = _read_dsl(args.dsl_path)
    raw_password = os.environ.get("DIFY_SMOKE_ADMIN_PASSWORD", "")
    if not raw_password or len(raw_password) > 1024:
        _stop("DIFY_CONSOLE_CREDENTIAL_UNAVAILABLE")

    session_factory = get_session_factory()
    secret_store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
    with session_factory() as db:
        _preflight_target(
            db,
            tenant_id=args.tenant_id,
            deployment_id=args.deployment_id,
            deployment_mode=args.deployment_mode,
            environment=args.environment,
        )
        _preflight_answer_runtime_state(db, tenant_id=args.tenant_id)
        provider_configuration = _load_active_provider_configuration(
            db, tenant_id=args.tenant_id, secret_store=secret_store,
        )

    client = DifyAnswerRuntimeBootstrapClient(
        base_url=args.runtime_base_url,
        runtime_version=args.runtime_version,
        timeout_seconds=args.timeout_seconds,
    )
    client.login(_ADMIN_EMAIL, SecretStr(raw_password))
    try:
        rendered = client.render_for_configured_model(
            dsl_template, provider_configuration=provider_configuration,
        )
    except DifyAnswerRuntimeBootstrapError as exc:
        if exc.code is DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED:
            _stop("MODEL_PROVIDER_CONFIGURATION_REQUIRED")
        raise

    with session_factory() as db:
        active_credential = _load_active_answer_credential(
            db,
            tenant_id=args.tenant_id,
            secret_store=secret_store,
            client=client,
        )

    if active_credential is not None and active_credential.remote_runtime_present:
        try:
            _validate_answer_runtime(
                args=args,
                api_token=active_credential.api_token,
                runtime_workflow_id=active_credential.runtime_workflow_id,
            )
        except ProvisioningStop:
            raise
        except Exception:  # noqa: BLE001 - existing runtime validation must fail closed
            _stop("DIRECT_VALIDATION_FAILED")
        return _pass_receipt()

    try:
        with session_factory() as db:
            binding = AnswerRuntimeBindingService.begin(
                db,
                tenant_id=args.tenant_id,
                runtime_type=_SUPPORTED_RUNTIME,
            )
            binding_id = binding.binding_id
            generation_id = binding.runtime_generation_id
            db.commit()
    except (AnswerRuntimeBindingError, SQLAlchemyError):
        _stop("PRODUCT_BINDING_BEGIN_FAILED")

    credential_ref: uuid.UUID | None = None
    provisioned: DifyProvisionedAnswerRuntime | None = None
    try:
        provisioned = client.provision_rendered(
            rendered,
            generation_id=generation_id,
        )
        with session_factory() as db:
            credential_ref = secret_store.store(
                db,
                args.tenant_id,
                _ANSWER_SECRET_TYPE,
                provisioned.api_token.get_secret_value(),
            )
            binding_for_token = db.scalar(
                select(AnswerRuntimeBinding)
                .where(
                    AnswerRuntimeBinding.tenant_id == args.tenant_id,
                    AnswerRuntimeBinding.binding_id == binding_id,
                )
                .with_for_update()
            )
            if (
                binding_for_token is None
                or binding_for_token.status != "PROVISIONING"
                or binding_for_token.credential_ref is not None
            ):
                _stop("PRODUCT_BINDING_STATE_CHANGED")
            binding_for_token.credential_ref = credential_ref
            db.commit()

        _validate_answer_runtime(
            args=args,
            api_token=provisioned.api_token,
            runtime_workflow_id=provisioned.runtime_workflow_id,
        )
    except ProvisioningStop as exc:
        _fail_candidate_generation(
            client=client,
            provisioned=provisioned,
            tenant_id=args.tenant_id,
            binding_id=binding_id,
            failure_code=AnswerRuntimeBindingFailureCode.VALIDATION_FAILED,
            credential_ref=credential_ref,
            primary_code=exc.code,
        )
        raise
    except DifyAnswerRuntimeBootstrapError as exc:
        primary_code = f"DIFY_ANSWER_BOOTSTRAP_{exc.code.value}"
        if exc.code is DifyAnswerRuntimeBootstrapErrorCode.AMBIGUOUS_STATE and provisioned is None:
            _stop(
                "ANSWER_RUNTIME_FAILURE_ACCOUNTING_INCOMPLETE",
                primary_code=primary_code,
            )
        _fail_candidate_generation(
            client=client,
            provisioned=provisioned,
            tenant_id=args.tenant_id,
            binding_id=binding_id,
            failure_code=AnswerRuntimeBindingFailureCode.PROVISIONING_FAILED,
            credential_ref=credential_ref,
            primary_code=primary_code,
        )
        raise
    except (AnswerRuntimeBindingError, SQLAlchemyError):
        _fail_candidate_generation(
            client=client,
            provisioned=provisioned,
            tenant_id=args.tenant_id,
            binding_id=binding_id,
            failure_code=AnswerRuntimeBindingFailureCode.UNEXPECTED,
            credential_ref=credential_ref,
            primary_code="PRODUCT_BINDING_PREPARATION_FAILED",
        )
        _stop("PRODUCT_BINDING_PREPARATION_FAILED")
    except Exception:  # noqa: BLE001 - external runtime/validation boundary
        _fail_candidate_generation(
            client=client,
            provisioned=provisioned,
            tenant_id=args.tenant_id,
            binding_id=binding_id,
            failure_code=(
                AnswerRuntimeBindingFailureCode.VALIDATION_FAILED
                if credential_ref is not None
                else AnswerRuntimeBindingFailureCode.PROVISIONING_FAILED
            ),
            credential_ref=credential_ref,
            primary_code="ANSWER_RUNTIME_PROVISIONING_FAILED",
        )
        _stop("ANSWER_RUNTIME_PROVISIONING_FAILED")

    try:
        with session_factory() as db:
            AnswerRuntimeBindingService.activate(
                db,
                tenant_id=args.tenant_id,
                binding_id=binding_id,
                runtime_app_id=provisioned.runtime_app_id,
                runtime_workflow_id=provisioned.runtime_workflow_id,
                credential_ref=credential_ref,
                validated_at=_validated_at(),
            )
            db.commit()
    except Exception:  # noqa: BLE001 - activation commit outcome must be reconciled
        state = _activation_state(tenant_id=args.tenant_id, binding_id=binding_id)
        if state != "ACTIVE":
            if state == "PROVISIONING":
                _fail_candidate_generation(
                    client=client,
                    provisioned=provisioned,
                    tenant_id=args.tenant_id,
                    binding_id=binding_id,
                    failure_code=AnswerRuntimeBindingFailureCode.UNEXPECTED,
                    credential_ref=credential_ref,
                    primary_code="PRODUCT_BINDING_ACTIVATION_FAILED",
                )
                _stop("PRODUCT_BINDING_ACTIVATION_FAILED")
            _stop(
                "ANSWER_RUNTIME_FAILURE_ACCOUNTING_INCOMPLETE",
                primary_code="PRODUCT_BINDING_ACTIVATION_FAILED",
            )

    if active_credential is not None:
        _retire_replaced_generation(
            client=client,
            active_credential=active_credential,
            tenant_id=args.tenant_id,
            new_binding_id=binding_id,
        )
    return _pass_receipt()


def _reconcile_locked(args: argparse.Namespace) -> dict[str, object]:
    """Reconcile the single Product-authorized Answer Runtime generation."""
    if args.runtime != _SUPPORTED_RUNTIME or args.runtime_version != _SUPPORTED_RUNTIME_VERSION:
        _stop("RUNTIME_VERSION_UNSUPPORTED")
    dsl_template = _read_dsl(args.dsl_path)
    raw_password = os.environ.get("DIFY_SMOKE_ADMIN_PASSWORD", "")
    if not raw_password or len(raw_password) > 1024:
        _stop("DIFY_CONSOLE_CREDENTIAL_UNAVAILABLE")

    session_factory = get_session_factory()
    secret_store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
    with session_factory() as db:
        _preflight_target(
            db,
            tenant_id=args.tenant_id,
            deployment_id=args.deployment_id,
            deployment_mode=args.deployment_mode,
            environment=args.environment,
        )
        provider_configuration = _load_active_provider_configuration(
            db, tenant_id=args.tenant_id, secret_store=secret_store,
        )

    client = DifyAnswerRuntimeBootstrapClient(
        base_url=args.runtime_base_url,
        runtime_version=args.runtime_version,
        timeout_seconds=args.timeout_seconds,
    )
    client.login(_ADMIN_EMAIL, SecretStr(raw_password))
    try:
        rendered = client.render_for_configured_model(
            dsl_template, provider_configuration=provider_configuration,
        )
    except DifyAnswerRuntimeBootstrapError as exc:
        if exc.code is DifyAnswerRuntimeBootstrapErrorCode.MODEL_PROVIDER_CONFIGURATION_REQUIRED:
            _stop("MODEL_PROVIDER_CONFIGURATION_REQUIRED")
        raise

    try:
        with session_factory() as db:
            plan = _plan_product_state(
                db,
                args=args,
                semantic_digest=rendered.semantic_digest,
            )
            if plan.mode == "START":
                db.commit()
            else:
                db.rollback()
    except ProvisioningStop:
        raise
    except (AnswerRuntimeBindingError, SQLAlchemyError):
        _stop("ANSWER_RUNTIME_PRODUCT_STATE_UNAVAILABLE")

    active_credential: _ActiveAnswerCredential | None = None
    if plan.mode in {"VALIDATE_ACTIVE", "RESUME_REPLACEMENT"}:
        with session_factory() as db:
            active_credential = _load_active_answer_credential(
                db,
                tenant_id=args.tenant_id,
                secret_store=secret_store,
                client=client,
            )
        if active_credential is None:
            _stop("ANSWER_RUNTIME_BINDING_DRIFT")
    if plan.mode == "RESUME_REPLACEMENT":
        if (
            plan.candidate is None
            or active_credential is None
            or active_credential.binding_id == plan.candidate.binding_id
            or (
                plan.candidate.credential_ref is not None
                and active_credential.credential_ref == plan.candidate.credential_ref
            )
        ):
            _stop("ANSWER_RUNTIME_BINDING_DRIFT")
    if plan.mode == "VALIDATE_ACTIVE":
        if active_credential is None:
            _stop("ANSWER_RUNTIME_BINDING_DRIFT")
        active_output_invalid = False
        if active_credential.remote_runtime_present:
            try:
                _validate_answer_runtime(
                    args=args,
                    api_token=active_credential.api_token,
                    runtime_workflow_id=active_credential.runtime_workflow_id,
                )
            except ProvisioningStop as exc:
                if exc.code != "DIRECT_VALIDATION_FAILED" or not args.replace_active_if_dsl_changed:
                    raise
                active_output_invalid = True
            except AnswerWorkflowModelOutputInvalid:
                if not args.replace_active_if_dsl_changed:
                    _stop("DIRECT_VALIDATION_FAILED")
                active_output_invalid = True
            except Exception:  # noqa: BLE001 - transport or unknown failures must not authorize replacement
                _stop("DIRECT_VALIDATION_FAILED")
            if not args.replace_active_if_dsl_changed:
                return _pass_receipt()
            try:
                with session_factory() as db:
                    active_digest = _active_generation_semantic_digest(
                        db,
                        args=args,
                        active_binding_id=active_credential.binding_id,
                    )
                    db.rollback()
            except ProvisioningStop:
                raise
            except SQLAlchemyError:
                _stop("ANSWER_RUNTIME_PRODUCT_STATE_UNAVAILABLE")
            if active_digest == rendered.semantic_digest:
                if active_output_invalid:
                    _stop("DIRECT_VALIDATION_FAILED")
                return _pass_receipt()
        try:
            with session_factory() as db:
                plan = _plan_product_state(
                    db,
                    args=args,
                    semantic_digest=rendered.semantic_digest,
                    authorize_replacement=True,
                )
                if plan.mode != "START_REPLACEMENT":
                    _stop("ANSWER_RUNTIME_BINDING_DRIFT")
                db.commit()
        except ProvisioningStop:
            raise
        except (AnswerRuntimeBindingError, SQLAlchemyError):
            _stop("ANSWER_RUNTIME_PRODUCT_STATE_UNAVAILABLE")

    candidate = plan.candidate
    if candidate is None:
        _stop("ANSWER_RUNTIME_BINDING_DRIFT")
    with session_factory() as db:
        expected_token = _read_candidate_token(
            db,
            tenant_id=args.tenant_id,
            candidate=candidate,
            secret_store=secret_store,
        )
        db.rollback()

    try:
        provisioned = client.reconcile_rendered(
            rendered,
            generation_id=candidate.generation_id,
            expected_token=expected_token,
        )
    except DifyAnswerRuntimeBootstrapError as exc:
        _stop(
            "ANSWER_RUNTIME_RECONCILIATION_INCOMPLETE",
            primary_code=f"DIFY_ANSWER_BOOTSTRAP_{exc.code.value}",
        )

    if candidate.credential_ref is None:
        credential_ref = _commit_candidate_credential(
            args=args,
            candidate=candidate,
            semantic_digest=rendered.semantic_digest,
            api_token=provisioned.api_token,
            secret_store=secret_store,
        )
        candidate = _Candidate(
            binding_id=candidate.binding_id,
            generation_id=candidate.generation_id,
            credential_ref=credential_ref,
        )

    try:
        _validate_answer_runtime(
            args=args,
            api_token=provisioned.api_token,
            runtime_workflow_id=provisioned.runtime_workflow_id,
        )
    except ProvisioningStop as exc:
        _fail_candidate_generation(
            client=client,
            provisioned=provisioned,
            tenant_id=args.tenant_id,
            binding_id=candidate.binding_id,
            failure_code=AnswerRuntimeBindingFailureCode.VALIDATION_FAILED,
            credential_ref=candidate.credential_ref,
            primary_code=exc.code,
        )
        raise
    except Exception:  # noqa: BLE001 - direct runtime boundary
        _fail_candidate_generation(
            client=client,
            provisioned=provisioned,
            tenant_id=args.tenant_id,
            binding_id=candidate.binding_id,
            failure_code=AnswerRuntimeBindingFailureCode.VALIDATION_FAILED,
            credential_ref=candidate.credential_ref,
            primary_code="DIRECT_VALIDATION_FAILED",
        )
        _stop("DIRECT_VALIDATION_FAILED")

    activation = _activate_candidate(
        args=args,
        candidate=candidate,
        semantic_digest=rendered.semantic_digest,
        provisioned=provisioned,
    )
    if activation == "ACK_LOST":
        _validate_answer_runtime(
            args=args,
            api_token=provisioned.api_token,
            runtime_workflow_id=provisioned.runtime_workflow_id,
        )
    if active_credential is not None:
        _retire_replaced_generation(
            client=client,
            active_credential=active_credential,
            tenant_id=args.tenant_id,
            new_binding_id=candidate.binding_id,
        )
    return _pass_receipt()


def _reconcile(args: argparse.Namespace) -> dict[str, object]:
    """Serialize remote Answer mutations without holding a database transaction."""
    session_factory = get_session_factory()
    with session_factory() as lock_db:
        acquired = False
        try:
            lock_connection = lock_db.connection(
                execution_options={"isolation_level": "AUTOCOMMIT"}
            )
            lock_connection.execute(
                text("SELECT pg_advisory_lock(:lock_id)"),
                {"lock_id": _ANSWER_RECONCILE_EXECUTION_LOCK_ID},
            )
            acquired = True
            return _reconcile_locked(args)
        except ProvisioningStop:
            raise
        except SQLAlchemyError:
            _stop("ANSWER_RUNTIME_EXECUTION_LOCK_UNAVAILABLE")
        finally:
            if acquired:
                try:
                    lock_connection.execute(
                        text("SELECT pg_advisory_unlock(:lock_id)"),
                        {"lock_id": _ANSWER_RECONCILE_EXECUTION_LOCK_ID},
                    )
                except SQLAlchemyError:
                    pass


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant-id", type=uuid.UUID, required=True)
    parser.add_argument("--deployment-id", type=uuid.UUID, required=True)
    parser.add_argument("--deployment-mode", choices=sorted(_ALLOWED_DEPLOYMENT_MODES), required=True)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--runtime", choices=[_SUPPORTED_RUNTIME], required=True)
    parser.add_argument("--runtime-version", choices=[_SUPPORTED_RUNTIME_VERSION], required=True)
    parser.add_argument("--runtime-base-url", required=True)
    parser.add_argument("--dsl-path", type=Path, required=True)
    parser.add_argument("--timeout-seconds", type=float, default=20)
    parser.add_argument("--validation-timeout-seconds", type=float, default=120)
    parser.add_argument("--replace-active-if-dsl-changed", action="store_true")
    return parser


def main() -> int:
    try:
        receipt = _reconcile(_parser().parse_args())
    except ProvisioningStop as exc:
        detail = "" if exc.primary_code is None else f" PRIMARY_STOP={exc.primary_code}"
        print(f"STOP={exc.code}{detail}", file=sys.stderr)
        return 2
    except DifyAnswerRuntimeBootstrapError as exc:
        print(f"STOP=DIFY_ANSWER_BOOTSTRAP_{exc.code.value}", file=sys.stderr)
        return 2
    print(_serialize_receipt(receipt))
    return 0


if __name__ == "__main__":
    sys.exit(main())
