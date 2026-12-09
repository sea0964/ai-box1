#!/usr/bin/env python3
"""Repair one stale Dify Knowledge Runtime binding without changing Product data."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable

from pydantic import SecretStr
from sqlalchemy import or_, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.db import get_session_factory
from app.dify_runtime_adapter import UrllibJsonTransport
from app.dify_runtime_bootstrap_adapter import (
    DifyConsoleBootstrapClient,
    DifyRuntimeBootstrapAdapter,
)
from app.models import (
    AnswerRuntimeBinding,
    CitationEvidenceMapping,
    Deployment,
    Document,
    DocumentVersion,
    KnowledgeBase,
    KnowledgeAclEntry,
    KnowledgeSourceAclPolicy,
    KnowledgeSourceAclPolicySubject,
    KnowledgeSourceAclGrantProvenance,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    LineChannelBinding,
    Tenant,
    secret_records,
)
from app.runtime_adapter import RuntimeAdapterError, RuntimeAdapterErrorCode
from app.runtime_binding import (
    RuntimeBindingError,
    RuntimeBindingFailureCode,
    RuntimeBindingService,
)
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore


_RUNTIME = "DIFY"
_RUNTIME_VERSION = "1.17.0"
_RUNTIME_BASE_URL = "http://api:5001"
_SECRET_TYPE = "DIFY_DATASET_SERVICE_TOKEN"
_ADMIN_EMAIL = "runtime-smoke@aibox.invalid"
_DEPLOYMENT_MODE = "CUSTOMER_OWNED_CLOUD_PRIVATE"
_ENVIRONMENT = "DEVELOPMENT"


class RebuildStop(RuntimeError):
    """Closed operator failure carrying only a stable, non-secret error code."""


@dataclass(frozen=True)
class ExpectedBindingFingerprint:
    binding_id: object
    runtime_generation_id: str
    runtime_dataset_id: str
    credential_ref: object


@dataclass(frozen=True)
class ProductSnapshot:
    documents: tuple[tuple[object, ...], ...]
    document_versions: tuple[tuple[object, ...], ...]
    runtime_mappings: tuple[tuple[object, ...], ...]
    citation_mappings: tuple[tuple[object, ...], ...]
    nas_authority: tuple[tuple[object, ...], ...] = ()


def _stop(code: str) -> None:
    raise RebuildStop(code)


def _uuid(value: str) -> uuid.UUID:
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, ValueError):
        raise argparse.ArgumentTypeError("value must be a canonical UUID") from None
    if str(parsed) != value:
        raise argparse.ArgumentTypeError("value must be a canonical UUID")
    return parsed


def _identifier(value: str) -> str:
    normalized = value.strip()
    if not normalized or len(normalized) > 255:
        raise argparse.ArgumentTypeError("value must be a bounded identifier")
    return normalized


def _pass_receipt(*, idempotent: bool) -> dict[str, object]:
    return {
        "format": "AI_BOX_DIFY_KNOWLEDGE_RUNTIME_REBUILD_RESULT",
        "version": 1,
        "plan_item": "DEMO-UPLOAD",
        "status": "PASS",
        "runtime": _RUNTIME,
        "runtime_version": _RUNTIME_VERSION,
        "replacement": "ACTIVE",
        "idempotent": idempotent,
    }


def _failure_receipt(code: str) -> dict[str, object]:
    return {
        "format": "AI_BOX_DIFY_KNOWLEDGE_RUNTIME_REBUILD_RESULT",
        "version": 1,
        "plan_item": "DEMO-UPLOAD",
        "status": "FAILED",
        "error": code,
    }


def _serialize_receipt(receipt: dict[str, object]) -> str:
    return json.dumps(receipt, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _require_exact_stale_binding_diagnosis(
    *,
    stored_credential_code: RuntimeAdapterErrorCode | None,
    current_credential_code: RuntimeAdapterErrorCode | None,
) -> None:
    if (
        stored_credential_code is not RuntimeAdapterErrorCode.UNAUTHORIZED
        or current_credential_code is not RuntimeAdapterErrorCode.NOT_FOUND
    ):
        _stop("STALE_BINDING_DIAGNOSIS_MISMATCH")


def _matches_expected(
    binding: object,
    expected: ExpectedBindingFingerprint,
) -> bool:
    return (
        getattr(binding, "binding_id", None) == expected.binding_id
        and getattr(binding, "runtime_generation_id", None)
        == expected.runtime_generation_id
        and getattr(binding, "runtime_dataset_id", None) == expected.runtime_dataset_id
        and getattr(binding, "credential_ref", None) == expected.credential_ref
    )


def _binding_plan(
    bindings: Iterable[object],
    expected: ExpectedBindingFingerprint,
) -> tuple[str, object | None]:
    rows = tuple(bindings)
    expected_rows = tuple(row for row in rows if _matches_expected(row, expected))
    if len(expected_rows) != 1:
        _stop("BINDING_STATE_DRIFT")
    expected_row = expected_rows[0]
    active = tuple(row for row in rows if getattr(row, "status", None) == "ACTIVE")
    provisioning = tuple(
        row for row in rows if getattr(row, "status", None) == "PROVISIONING"
    )
    if len(active) != 1 or len(provisioning) > 1:
        _stop("BINDING_STATE_DRIFT")

    if getattr(expected_row, "status", None) == "ACTIVE":
        if active[0] is not expected_row and not _matches_expected(active[0], expected):
            _stop("BINDING_STATE_DRIFT")
        if not provisioning:
            return "START", None
        candidate = provisioning[0]
        if (
            getattr(candidate, "binding_id", None) == expected.binding_id
            or getattr(candidate, "runtime_dataset_id", None) is not None
            or getattr(candidate, "credential_ref", None) is None
        ):
            _stop("BINDING_STATE_DRIFT")
        return "RESUME", candidate

    if getattr(expected_row, "status", None) == "RETIRED" and not provisioning:
        replacement = active[0]
        if _matches_expected(replacement, expected):
            _stop("BINDING_STATE_DRIFT")
        return "IDEMPOTENT", replacement

    _stop("BINDING_STATE_DRIFT")


def _failure_disposition(code: RuntimeAdapterErrorCode) -> str:
    if code in {
        RuntimeAdapterErrorCode.AMBIGUOUS_WRITE,
        RuntimeAdapterErrorCode.TIMEOUT,
        RuntimeAdapterErrorCode.UNAVAILABLE,
        RuntimeAdapterErrorCode.INVALID_RESPONSE,
    }:
        return "KEEP_PROVISIONING"
    return "MARK_FAILED"


def _require_product_snapshot_unchanged(
    before: ProductSnapshot,
    after: ProductSnapshot,
) -> None:
    if before != after:
        _stop("PRODUCT_STATE_CHANGED")


def _product_snapshot(
    db: object, *, tenant_id: uuid.UUID, knowledge_base_id: uuid.UUID
) -> ProductSnapshot:
    documents = tuple(
        db.execute(
            select(
                Document.document_id,
                Document.source_id,
                Document.title,
                Document.lifecycle_status,
                Document.active_document_version_id,
                Document.created_by_membership_id,
            )
            .where(
                Document.tenant_id == tenant_id,
                Document.knowledge_base_id == knowledge_base_id,
            )
            .order_by(Document.document_id)
        ).all()
    )
    document_versions = tuple(
        db.execute(
            select(
                DocumentVersion.document_version_id,
                DocumentVersion.document_id,
                DocumentVersion.version_number,
                DocumentVersion.source_version,
                DocumentVersion.content_hash,
                DocumentVersion.readiness_status,
                DocumentVersion.active_from,
                DocumentVersion.retired_at,
            )
            .join(Document, Document.document_id == DocumentVersion.document_id)
            .where(
                Document.tenant_id == tenant_id,
                Document.knowledge_base_id == knowledge_base_id,
            )
            .order_by(DocumentVersion.document_version_id)
        ).all()
    )
    runtime_mappings = tuple(
        db.execute(
            select(
                KnowledgeRuntimeMapping.mapping_id,
                KnowledgeRuntimeMapping.document_id,
                KnowledgeRuntimeMapping.document_version_id,
                KnowledgeRuntimeMapping.runtime_type,
                KnowledgeRuntimeMapping.runtime_generation_id,
                KnowledgeRuntimeMapping.runtime_dataset_id,
                KnowledgeRuntimeMapping.runtime_document_id,
                KnowledgeRuntimeMapping.status,
                KnowledgeRuntimeMapping.last_validated_at,
                KnowledgeRuntimeMapping.last_error,
            )
            .where(
                KnowledgeRuntimeMapping.tenant_id == tenant_id,
                KnowledgeRuntimeMapping.knowledge_base_id == knowledge_base_id,
            )
            .order_by(KnowledgeRuntimeMapping.mapping_id)
        ).all()
    )
    citation_mappings = tuple(
        db.execute(
            select(
                CitationEvidenceMapping.runtime_mapping_id,
                CitationEvidenceMapping.runtime_segment_id,
                CitationEvidenceMapping.locator_json,
                CitationEvidenceMapping.content_hash,
            )
            .join(
                KnowledgeRuntimeMapping,
                KnowledgeRuntimeMapping.mapping_id
                == CitationEvidenceMapping.runtime_mapping_id,
            )
            .where(
                KnowledgeRuntimeMapping.tenant_id == tenant_id,
                KnowledgeRuntimeMapping.knowledge_base_id == knowledge_base_id,
            )
            .order_by(
                CitationEvidenceMapping.runtime_mapping_id,
                CitationEvidenceMapping.runtime_segment_id,
            )
        ).all()
    )
    # Product-owned authority is not derived Runtime state. Compare scalar rows,
    # not mutable ORM objects, and never serialize this private in-memory snapshot.
    source_ids = select(KnowledgeSource.source_id).where(
        KnowledgeSource.tenant_id == tenant_id,
        KnowledgeSource.knowledge_base_id == knowledge_base_id,
        KnowledgeSource.source_type == "NAS_SMB",
    )
    policy_ids = select(KnowledgeSourceAclPolicy.policy_id).where(
        KnowledgeSourceAclPolicy.tenant_id == tenant_id,
        KnowledgeSourceAclPolicy.source_id.in_(source_ids),
    )
    nas_authority = []
    for model, scope, identifier in (
        (
            KnowledgeSourceAclPolicy,
            KnowledgeSourceAclPolicy.source_id.in_(source_ids),
            KnowledgeSourceAclPolicy.policy_id,
        ),
        (
            KnowledgeSourceAclPolicySubject,
            KnowledgeSourceAclPolicySubject.policy_id.in_(policy_ids),
            KnowledgeSourceAclPolicySubject.subject_id,
        ),
        (
            KnowledgeSourceAclGrantProvenance,
            KnowledgeSourceAclGrantProvenance.source_id.in_(source_ids),
            KnowledgeSourceAclGrantProvenance.provenance_id,
        ),
        (
            KnowledgeAclEntry,
            KnowledgeAclEntry.knowledge_base_id == knowledge_base_id,
            KnowledgeAclEntry.acl_entry_id,
        ),
    ):
        rows = db.execute(
            select(*model.__table__.columns)
            .where(model.tenant_id == tenant_id, scope)
            .order_by(identifier)
        ).all()
        nas_authority.extend((model.__table__.name, *tuple(row)) for row in rows)
    return ProductSnapshot(
        documents=documents,
        document_versions=document_versions,
        runtime_mappings=runtime_mappings,
        citation_mappings=citation_mappings,
        nas_authority=tuple(nas_authority),
    )


def _preflight_target(
    db: object,
    args: argparse.Namespace,
    *,
    for_update: bool = False,
) -> None:
    tenant_query = select(Tenant).where(Tenant.tenant_id == args.tenant_id)
    deployment_query = select(Deployment).where(
        Deployment.tenant_id == args.tenant_id,
        Deployment.deployment_id == args.deployment_id,
    )
    knowledge_base_query = select(KnowledgeBase).where(
        KnowledgeBase.tenant_id == args.tenant_id,
        KnowledgeBase.knowledge_base_id == args.knowledge_base_id,
    )
    if for_update:
        tenant_query = tenant_query.with_for_update()
        deployment_query = deployment_query.with_for_update()
        knowledge_base_query = knowledge_base_query.with_for_update()
    tenant = db.scalar(tenant_query)
    deployment = db.scalar(deployment_query)
    knowledge_base = db.scalar(knowledge_base_query)
    if tenant is None or tenant.status != "ACTIVE":
        _stop("TARGET_IDENTITY_MISMATCH")
    if (
        deployment is None
        or deployment.deployment_mode != args.deployment_mode
        or deployment.environment != args.environment
        or deployment.lifecycle_status != "ACTIVE"
    ):
        _stop("TARGET_IDENTITY_MISMATCH")
    if knowledge_base is None or knowledge_base.status != "ACTIVE":
        _stop("TARGET_IDENTITY_MISMATCH")


def _load_bindings(
    db: object,
    args: argparse.Namespace,
    *,
    for_update: bool = False,
) -> tuple[KnowledgeRuntimeBinding, ...]:
    query = (
        select(KnowledgeRuntimeBinding)
        .where(
            KnowledgeRuntimeBinding.tenant_id == args.tenant_id,
            KnowledgeRuntimeBinding.knowledge_base_id == args.knowledge_base_id,
            KnowledgeRuntimeBinding.runtime_type == _RUNTIME,
        )
        .order_by(
            KnowledgeRuntimeBinding.created_at, KnowledgeRuntimeBinding.binding_id
        )
    )
    if for_update:
        query = query.with_for_update()
    return tuple(db.scalars(query).all())


def _require_secret_metadata(
    db: object, *, tenant_id: uuid.UUID, credential_ref: uuid.UUID
) -> None:
    row = db.execute(
        select(
            secret_records.c.tenant_id,
            secret_records.c.secret_type,
            secret_records.c.status,
        ).where(
            secret_records.c.tenant_id == tenant_id,
            secret_records.c.secret_id == credential_ref,
        )
    ).one_or_none()
    if (
        row is None
        or row.tenant_id != tenant_id
        or row.secret_type != _SECRET_TYPE
        or row.status != "ACTIVE"
    ):
        _stop("CREDENTIAL_STATE_DRIFT")


def _require_expected_secret_metadata(
    db: object,
    *,
    tenant_id: uuid.UUID,
    credential_ref: uuid.UUID,
    allowed_statuses: tuple[str, ...],
) -> None:
    row = db.execute(
        select(
            secret_records.c.tenant_id,
            secret_records.c.secret_type,
            secret_records.c.status,
        ).where(
            secret_records.c.tenant_id == tenant_id,
            secret_records.c.secret_id == credential_ref,
        )
    ).one_or_none()
    if (
        row is None
        or row.tenant_id != tenant_id
        or row.secret_type != _SECRET_TYPE
        or row.status not in allowed_statuses
    ):
        _stop("CREDENTIAL_STATE_DRIFT")


def _require_sole_active_dataset_service_credential(
    db: object,
    *,
    tenant_id: uuid.UUID,
    credential_ref: uuid.UUID,
    for_update: bool = False,
) -> None:
    query = (
        select(secret_records.c.secret_id)
        .where(
            secret_records.c.tenant_id == tenant_id,
            secret_records.c.secret_type == _SECRET_TYPE,
            secret_records.c.status == "ACTIVE",
        )
        .order_by(secret_records.c.secret_id)
    )
    if for_update:
        query = query.with_for_update()
    refs = tuple(db.scalars(query).all())
    if refs != (credential_ref,):
        _stop("CREDENTIAL_STATE_DRIFT")


def _read_active_secret(
    secret_store: LocalEncryptedSecretStore,
    db: object,
    *,
    tenant_id: uuid.UUID,
    credential_ref: uuid.UUID,
) -> str:
    try:
        value = secret_store.read(db, tenant_id, credential_ref)
    except Exception:
        _stop("CREDENTIAL_STATE_DRIFT")
    if not isinstance(value, str) or not value.strip():
        _stop("CREDENTIAL_STATE_DRIFT")
    return value


def _reconcile_replaced_secret_lifecycle(
    db: object,
    *,
    tenant_id: uuid.UUID,
    old_credential_ref: uuid.UUID,
    replacement_credential_ref: uuid.UUID,
    allow_already_retired: bool,
) -> bool:
    if (
        not isinstance(old_credential_ref, uuid.UUID)
        or not isinstance(replacement_credential_ref, uuid.UUID)
        or old_credential_ref == replacement_credential_ref
    ):
        _stop("CREDENTIAL_LIFECYCLE_AMBIGUOUS")

    rows = db.execute(
        select(
            secret_records.c.secret_id,
            secret_records.c.secret_type,
            secret_records.c.status,
        )
        .where(
            secret_records.c.tenant_id == tenant_id,
            secret_records.c.secret_id.in_(
                (old_credential_ref, replacement_credential_ref)
            ),
        )
        .order_by(secret_records.c.secret_id)
        .with_for_update()
    ).all()
    metadata = {row.secret_id: (row.secret_type, row.status) for row in rows}
    if (
        len(metadata) != 2
        or metadata.get(replacement_credential_ref) != (_SECRET_TYPE, "ACTIVE")
        or metadata.get(old_credential_ref, (None, None))[0] != _SECRET_TYPE
    ):
        _stop("CREDENTIAL_LIFECYCLE_AMBIGUOUS")

    active_refs = tuple(
        db.scalars(
            select(secret_records.c.secret_id)
            .where(
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_type == _SECRET_TYPE,
                secret_records.c.status == "ACTIVE",
            )
            .order_by(secret_records.c.secret_id)
            .with_for_update()
        ).all()
    )
    old_status = metadata[old_credential_ref][1]
    if old_status == "RETIRED" and allow_already_retired:
        if set(active_refs) != {replacement_credential_ref}:
            _stop("CREDENTIAL_LIFECYCLE_AMBIGUOUS")
    elif old_status != "ACTIVE" or set(active_refs) != {
        old_credential_ref,
        replacement_credential_ref,
    }:
        _stop("CREDENTIAL_LIFECYCLE_AMBIGUOUS")

    non_terminal = ("PROVISIONING", "ACTIVE")
    referenced = any(
        (
            db.scalar(
                select(KnowledgeRuntimeBinding.binding_id)
                .where(
                    KnowledgeRuntimeBinding.tenant_id == tenant_id,
                    KnowledgeRuntimeBinding.credential_ref == old_credential_ref,
                    KnowledgeRuntimeBinding.status.in_(non_terminal),
                )
                .limit(1)
                .with_for_update()
            ),
            db.scalar(
                select(AnswerRuntimeBinding.binding_id)
                .where(
                    AnswerRuntimeBinding.tenant_id == tenant_id,
                    AnswerRuntimeBinding.credential_ref == old_credential_ref,
                    AnswerRuntimeBinding.status.in_(non_terminal),
                )
                .limit(1)
                .with_for_update()
            ),
            db.scalar(
                select(LineChannelBinding.binding_id)
                .where(
                    LineChannelBinding.tenant_id == tenant_id,
                    LineChannelBinding.status.in_(non_terminal),
                    or_(
                        LineChannelBinding.channel_secret_ref == old_credential_ref,
                        LineChannelBinding.channel_access_token_ref
                        == old_credential_ref,
                    ),
                )
                .limit(1)
                .with_for_update()
            ),
            db.scalar(
                select(KnowledgeSource.source_id)
                .where(
                    KnowledgeSource.tenant_id == tenant_id,
                    KnowledgeSource.credential_ref == str(old_credential_ref),
                )
                .limit(1)
                .with_for_update()
            ),
        )
    )
    if referenced:
        _stop("CREDENTIAL_STILL_REFERENCED")
    if old_status == "RETIRED":
        return False

    changed_at = datetime.now(timezone.utc)
    result = db.execute(
        update(secret_records)
        .where(
            secret_records.c.tenant_id == tenant_id,
            secret_records.c.secret_id == old_credential_ref,
            secret_records.c.secret_type == _SECRET_TYPE,
            secret_records.c.status == "ACTIVE",
        )
        .values(status="RETIRED", updated_at=changed_at)
    )
    if result.rowcount != 1:
        _stop("CREDENTIAL_RETIREMENT_FAILED")
    db.flush()

    final_rows = db.execute(
        select(secret_records.c.secret_id, secret_records.c.status).where(
            secret_records.c.tenant_id == tenant_id,
            secret_records.c.secret_id.in_(
                (old_credential_ref, replacement_credential_ref)
            ),
        )
    ).all()
    final_states = {row.secret_id: row.status for row in final_rows}
    final_active_refs = set(
        db.scalars(
            select(secret_records.c.secret_id).where(
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_type == _SECRET_TYPE,
                secret_records.c.status == "ACTIVE",
            )
        ).all()
    )
    if final_states != {
        old_credential_ref: "RETIRED",
        replacement_credential_ref: "ACTIVE",
    } or final_active_refs != {replacement_credential_ref}:
        _stop("CREDENTIAL_RETIREMENT_FAILED")
    return True


def _adapter_for_token(
    args: argparse.Namespace, token: str
) -> DifyRuntimeBootstrapAdapter:
    return DifyRuntimeBootstrapAdapter(
        UrllibJsonTransport(
            base_url=args.runtime_base_url,
            api_token=SecretStr(token),
            timeout_seconds=args.timeout_seconds,
        ),
        profile=getattr(args, "dataset_profile", "economy"),
    )


def _dataset_probe_code(
    adapter: DifyRuntimeBootstrapAdapter,
    *,
    binding: object,
) -> RuntimeAdapterErrorCode | None:
    expected_name = DifyRuntimeBootstrapAdapter.dataset_name(
        getattr(binding, "knowledge_base_id"),
        getattr(binding, "runtime_generation_id"),
    )
    try:
        adapter.validate_existing_dataset(
            runtime_dataset_id=getattr(binding, "runtime_dataset_id"),
            expected_name=expected_name,
        )
    except RuntimeAdapterError as exc:
        return exc.code
    return None


def _mark_failed(
    *,
    session_factory: object,
    tenant_id: uuid.UUID,
    binding_id: uuid.UUID,
    code: RuntimeBindingFailureCode,
) -> bool:
    try:
        with session_factory() as db:
            RuntimeBindingService.fail(
                db,
                tenant_id=tenant_id,
                binding_id=binding_id,
                code=code,
            )
            db.commit()
        return True
    except Exception:
        return False


def _readback_binding(
    session_factory: object, args: argparse.Namespace, binding_id: uuid.UUID
) -> object | None:
    with session_factory() as db:
        return db.scalar(
            select(KnowledgeRuntimeBinding).where(
                KnowledgeRuntimeBinding.tenant_id == args.tenant_id,
                KnowledgeRuntimeBinding.binding_id == binding_id,
            )
        )


def _run(args: argparse.Namespace) -> dict[str, object]:
    if (
        args.runtime != _RUNTIME
        or args.runtime_version != _RUNTIME_VERSION
        or args.runtime_base_url != _RUNTIME_BASE_URL
        or args.deployment_mode != _DEPLOYMENT_MODE
        or args.environment != _ENVIRONMENT
    ):
        _stop("RUNTIME_TARGET_UNSUPPORTED")

    expected = ExpectedBindingFingerprint(
        binding_id=args.expected_active_binding_id,
        runtime_generation_id=args.expected_active_generation_id,
        runtime_dataset_id=args.expected_active_dataset_id,
        credential_ref=args.expected_active_credential_ref,
    )
    session_factory = get_session_factory()
    secret_store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())

    with session_factory() as db:
        _preflight_target(db, args)
        bindings = _load_bindings(db, args)
        plan, candidate = _binding_plan(bindings, expected)
        expected_binding = next(
            row for row in bindings if _matches_expected(row, expected)
        )
        _require_expected_secret_metadata(
            db,
            tenant_id=args.tenant_id,
            credential_ref=args.expected_active_credential_ref,
            allowed_statuses=(
                ("ACTIVE", "RETIRED") if plan == "IDEMPOTENT" else ("ACTIVE",)
            ),
        )
        product_before = _product_snapshot(
            db,
            tenant_id=args.tenant_id,
            knowledge_base_id=args.knowledge_base_id,
        )

        if plan == "IDEMPOTENT":
            assert candidate is not None
            _require_secret_metadata(
                db,
                tenant_id=args.tenant_id,
                credential_ref=candidate.credential_ref,
            )
            replacement_token = _read_active_secret(
                secret_store,
                db,
                tenant_id=args.tenant_id,
                credential_ref=candidate.credential_ref,
            )
            replacement_code = _dataset_probe_code(
                _adapter_for_token(args, replacement_token),
                binding=candidate,
            )
            if replacement_code is not None:
                _stop("ACTIVE_REPLACEMENT_VALIDATION_FAILED")
            _require_product_snapshot_unchanged(
                product_before,
                _product_snapshot(
                    db,
                    tenant_id=args.tenant_id,
                    knowledge_base_id=args.knowledge_base_id,
                ),
            )
        else:
            old_token = _read_active_secret(
                secret_store,
                db,
                tenant_id=args.tenant_id,
                credential_ref=args.expected_active_credential_ref,
            )

    if plan == "IDEMPOTENT":
        with session_factory() as db:
            _preflight_target(db, args, for_update=True)
            locked_bindings = _load_bindings(db, args, for_update=True)
            locked_plan, locked_replacement = _binding_plan(locked_bindings, expected)
            if locked_plan != "IDEMPOTENT" or locked_replacement is None:
                _stop("BINDING_STATE_DRIFT")
            _require_product_snapshot_unchanged(
                product_before,
                _product_snapshot(
                    db,
                    tenant_id=args.tenant_id,
                    knowledge_base_id=args.knowledge_base_id,
                ),
            )
            repaired = _reconcile_replaced_secret_lifecycle(
                db,
                tenant_id=args.tenant_id,
                old_credential_ref=args.expected_active_credential_ref,
                replacement_credential_ref=locked_replacement.credential_ref,
                allow_already_retired=True,
            )
            _require_product_snapshot_unchanged(
                product_before,
                _product_snapshot(
                    db,
                    tenant_id=args.tenant_id,
                    knowledge_base_id=args.knowledge_base_id,
                ),
            )
            if repaired:
                db.commit()
            else:
                db.rollback()
        return _pass_receipt(idempotent=not repaired)

    if plan == "START":
        raw_password = os.environ.get("DIFY_SMOKE_ADMIN_PASSWORD", "")
        if not raw_password or len(raw_password) > 1024:
            _stop("DIFY_CONSOLE_CREDENTIAL_UNAVAILABLE")
        stored_credential_code = _dataset_probe_code(
            _adapter_for_token(args, old_token),
            binding=expected_binding,
        )
        if stored_credential_code not in {
            RuntimeAdapterErrorCode.UNAUTHORIZED,
            RuntimeAdapterErrorCode.NOT_FOUND,
        }:
            _stop("STALE_BINDING_DIAGNOSIS_MISMATCH")
        console = DifyConsoleBootstrapClient(
            base_url=args.runtime_base_url,
            runtime_version=args.runtime_version,
            timeout_seconds=args.timeout_seconds,
        )
        try:
            console.login(_ADMIN_EMAIL, SecretStr(raw_password))
        except RuntimeAdapterError:
            _stop("DIFY_CONSOLE_TOKEN_UNAVAILABLE")

        current_credential_missing_dataset = (
            stored_credential_code is RuntimeAdapterErrorCode.NOT_FOUND
        )
        if current_credential_missing_dataset:
            try:
                remote_tokens = console.dataset_service_token_inventory()
            except RuntimeAdapterError:
                _stop("DIFY_CONSOLE_TOKEN_UNAVAILABLE")
            if len(remote_tokens) == 0:
                _stop("CURRENT_CREDENTIAL_REMOTE_TOKEN_MISSING")
            if len(remote_tokens) != 1:
                _stop("CURRENT_CREDENTIAL_REMOTE_TOKEN_AMBIGUOUS")
            current_token = remote_tokens[0].get_secret_value()
            if not hmac.compare_digest(
                old_token.encode("utf-8"),
                current_token.encode("utf-8"),
            ):
                _stop("STALE_BINDING_DIAGNOSIS_MISMATCH")
            if (
                _dataset_probe_code(
                    _adapter_for_token(args, current_token),
                    binding=expected_binding,
                )
                is not RuntimeAdapterErrorCode.NOT_FOUND
            ):
                _stop("STALE_BINDING_DIAGNOSIS_MISMATCH")
            with session_factory() as db:
                _preflight_target(db, args)
                _require_sole_active_dataset_service_credential(
                    db,
                    tenant_id=args.tenant_id,
                    credential_ref=args.expected_active_credential_ref,
                )
        else:
            try:
                current_token = (
                    console.ensure_dataset_service_token().get_secret_value()
                )
            except RuntimeAdapterError:
                _stop("DIFY_CONSOLE_TOKEN_UNAVAILABLE")
            _require_exact_stale_binding_diagnosis(
                stored_credential_code=stored_credential_code,
                current_credential_code=_dataset_probe_code(
                    _adapter_for_token(args, current_token),
                    binding=expected_binding,
                ),
            )
        try:
            with session_factory() as db:
                _preflight_target(db, args, for_update=True)
                current_bindings = _load_bindings(db, args, for_update=True)
                current_plan, _ = _binding_plan(current_bindings, expected)
                if current_plan != "START":
                    _stop("BINDING_STATE_DRIFT")
                _require_product_snapshot_unchanged(
                    product_before,
                    _product_snapshot(
                        db,
                        tenant_id=args.tenant_id,
                        knowledge_base_id=args.knowledge_base_id,
                    ),
                )
                if current_credential_missing_dataset:
                    _require_sole_active_dataset_service_credential(
                        db,
                        tenant_id=args.tenant_id,
                        credential_ref=args.expected_active_credential_ref,
                        for_update=True,
                    )
                credential_ref = secret_store.store(
                    db,
                    args.tenant_id,
                    _SECRET_TYPE,
                    current_token,
                )
                candidate = RuntimeBindingService.begin(
                    db,
                    tenant_id=args.tenant_id,
                    knowledge_base_id=args.knowledge_base_id,
                    runtime_type=_RUNTIME,
                    credential_ref=credential_ref,
                )
                candidate_id = candidate.binding_id
                candidate_generation = candidate.runtime_generation_id
                db.commit()
        except RebuildStop:
            raise
        except (RuntimeBindingError, SQLAlchemyError):
            _stop("CANDIDATE_BEGIN_FAILED")
    else:
        assert candidate is not None
        candidate_id = candidate.binding_id
        candidate_generation = candidate.runtime_generation_id
        with session_factory() as db:
            _require_secret_metadata(
                db,
                tenant_id=args.tenant_id,
                credential_ref=candidate.credential_ref,
            )
            current_token = _read_active_secret(
                secret_store,
                db,
                tenant_id=args.tenant_id,
                credential_ref=candidate.credential_ref,
            )
            credential_ref = candidate.credential_ref

    adapter = _adapter_for_token(args, current_token)
    try:
        provisioned = adapter.provision_dataset(
            knowledge_base_id=args.knowledge_base_id,
            runtime_generation_id=candidate_generation,
        )
        adapter.validate_existing_dataset(
            runtime_dataset_id=provisioned.runtime_dataset_id,
            expected_name=provisioned.dataset_name,
        )
    except RuntimeAdapterError as exc:
        if _failure_disposition(exc.code) == "KEEP_PROVISIONING":
            _stop("FAILURE_ACCOUNTING_INCOMPLETE")
        if not _mark_failed(
            session_factory=session_factory,
            tenant_id=args.tenant_id,
            binding_id=candidate_id,
            code=RuntimeBindingFailureCode.PROVISIONING_FAILED,
        ):
            _stop("FAILURE_ACCOUNTING_INCOMPLETE")
        _stop("RUNTIME_REBUILD_FAILED")

    try:
        with session_factory() as db:
            _preflight_target(db, args, for_update=True)
            locked_bindings = _load_bindings(db, args, for_update=True)
            locked_plan, locked_candidate = _binding_plan(locked_bindings, expected)
            if (
                locked_plan != "RESUME"
                or locked_candidate is None
                or locked_candidate.binding_id != candidate_id
                or locked_candidate.runtime_generation_id != candidate_generation
                or locked_candidate.credential_ref != credential_ref
            ):
                _stop("BINDING_STATE_DRIFT")
            _require_secret_metadata(
                db,
                tenant_id=args.tenant_id,
                credential_ref=credential_ref,
            )
            _require_product_snapshot_unchanged(
                product_before,
                _product_snapshot(
                    db,
                    tenant_id=args.tenant_id,
                    knowledge_base_id=args.knowledge_base_id,
                ),
            )
            RuntimeBindingService.activate(
                db,
                tenant_id=args.tenant_id,
                binding_id=candidate_id,
                runtime_dataset_id=provisioned.runtime_dataset_id,
                credential_ref=credential_ref,
                validated_at=datetime.now(timezone.utc),
            )
            _reconcile_replaced_secret_lifecycle(
                db,
                tenant_id=args.tenant_id,
                old_credential_ref=args.expected_active_credential_ref,
                replacement_credential_ref=credential_ref,
                allow_already_retired=False,
            )
            _require_product_snapshot_unchanged(
                product_before,
                _product_snapshot(
                    db,
                    tenant_id=args.tenant_id,
                    knowledge_base_id=args.knowledge_base_id,
                ),
            )
            db.commit()
    except RebuildStop:
        raise
    except Exception:
        readback = _readback_binding(session_factory, args, candidate_id)
        if readback is None or readback.status != "ACTIVE":
            if readback is not None and readback.status == "PROVISIONING":
                _mark_failed(
                    session_factory=session_factory,
                    tenant_id=args.tenant_id,
                    binding_id=candidate_id,
                    code=RuntimeBindingFailureCode.UNEXPECTED,
                )
            _stop("ACTIVATION_FAILED")

    with session_factory() as db:
        final_bindings = _load_bindings(db, args)
        final_plan, replacement = _binding_plan(final_bindings, expected)
        if final_plan != "IDEMPOTENT" or replacement is None:
            _stop("ACTIVATION_POSTCONDITION_FAILED")
        if replacement.binding_id != candidate_id:
            _stop("ACTIVATION_POSTCONDITION_FAILED")
        replacement_token = _read_active_secret(
            secret_store,
            db,
            tenant_id=args.tenant_id,
            credential_ref=replacement.credential_ref,
        )
        if (
            _dataset_probe_code(
                _adapter_for_token(args, replacement_token),
                binding=replacement,
            )
            is not None
        ):
            _stop("ACTIVE_REPLACEMENT_VALIDATION_FAILED")
        product_after = _product_snapshot(
            db,
            tenant_id=args.tenant_id,
            knowledge_base_id=args.knowledge_base_id,
        )
    _require_product_snapshot_unchanged(product_before, product_after)
    return _pass_receipt(idempotent=False)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant-id", required=True, type=_uuid)
    parser.add_argument("--deployment-id", required=True, type=_uuid)
    parser.add_argument("--knowledge-base-id", required=True, type=_uuid)
    parser.add_argument("--expected-active-binding-id", required=True, type=_uuid)
    parser.add_argument(
        "--expected-active-generation-id", required=True, type=_identifier
    )
    parser.add_argument("--expected-active-dataset-id", required=True, type=_identifier)
    parser.add_argument("--expected-active-credential-ref", required=True, type=_uuid)
    parser.add_argument("--runtime", default=_RUNTIME, choices=(_RUNTIME,))
    parser.add_argument("--runtime-version", default=_RUNTIME_VERSION)
    parser.add_argument(
        "--runtime-base-url",
        default=_RUNTIME_BASE_URL,
        choices=(_RUNTIME_BASE_URL,),
    )
    parser.add_argument(
        "--deployment-mode",
        default=_DEPLOYMENT_MODE,
        choices=(_DEPLOYMENT_MODE,),
    )
    parser.add_argument("--environment", default=_ENVIRONMENT, choices=(_ENVIRONMENT,))
    parser.add_argument("--timeout-seconds", type=float, default=20.0)
    parser.add_argument(
        "--dataset-profile", choices=("economy", "multilingual-v1"), default="economy"
    )
    return parser


def main() -> int:
    try:
        receipt = _run(_parser().parse_args())
    except RebuildStop as exc:
        print(_serialize_receipt(_failure_receipt(str(exc))))
        return 1
    except Exception:
        print(_serialize_receipt(_failure_receipt("UNEXPECTED")))
        return 1
    print(_serialize_receipt(receipt))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
