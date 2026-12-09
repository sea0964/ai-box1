#!/usr/bin/env python3
"""Closed inventory and ACL/citation probes for a disposable Dify rebuild.

This validator is intentionally not a deployment entry point.  It only runs
against an isolated Product database restored from a reviewed backup.  Runtime
mutation remains delegated to the existing integrated bootstrap, binding
replacement and connector reconciliation operators.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import NoReturn

from sqlalchemy import and_, select, text
from sqlalchemy.orm import Session

from app.auth import ExternalIdentity
from app.context_services import AIBoxIdentityContext
from app.db import get_session_factory
from app.knowledge_permission_scope import (
    KnowledgePermissionScope,
    KnowledgePermissionScopeService,
    KnowledgeScopeDecision,
)
from app.models import (
    CitationEvidenceMapping,
    Deployment,
    Document,
    DocumentVersion,
    KnowledgeAclEntry,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    KnowledgeSourceItem,
    KnowledgeSourceSyncState,
    MembershipRole,
    Role,
    Tenant,
    TenantMembership,
    UploadedFile,
    User,
    secret_records,
)
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore
from app.secure_retrieval_service import (
    DifyRetrievalAdapterProvider,
    SecureRetrievalRequest,
    SecureRetrievalService,
)


_FORMAT = "AI_BOX_DISPOSABLE_DIFY_KNOWLEDGE_RUNTIME_REBUILD"
_PROJECT_RE = __import__("re").compile(
    r"aibox-rr-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z"
)


class ValidationStop(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _stop(code: str) -> NoReturn:
    raise ValidationStop(code)


def _jsonable(value: object) -> object:
    if isinstance(value, uuid.UUID):
        return str(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()  # type: ignore[union-attr]
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        converted = [_jsonable(item) for item in value]
        if converted and converted == sorted(
            converted,
            key=lambda item: json.dumps(
                item, sort_keys=True, separators=(",", ":"), ensure_ascii=True
            ),
        ):
            return converted
        if converted and all(isinstance(item, Mapping) for item in converted):
            return sorted(
                converted,
                key=lambda item: json.dumps(
                    item, sort_keys=True, separators=(",", ":"), ensure_ascii=True
                ),
            )
        return converted
    return value


def canonical_fingerprint(value: object) -> str:
    payload = json.dumps(
        _jsonable(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")
    return hashlib.sha256(payload).hexdigest()


def validate_disposable_project_name(value: str) -> str:
    normalized = value.strip()
    if not _PROJECT_RE.fullmatch(normalized):
        _stop("DISPOSABLE_PROJECT_INVALID")
    return normalized


def closed_receipt(
    *,
    action: str,
    active_document_version_count: int,
    authorized_retrieval: str | None = None,
    same_tenant_denied: str | None = None,
    cross_tenant_denied: str | None = None,
    citation_integrity: str | None = None,
    idempotent_reconcile: str | None = None,
    idempotent_upload_replay: str | None = None,
    product_sot_fingerprint: str | None = None,
    source_fingerprint: str | None = None,
    authorized_scope_fingerprint: str | None = None,
    denied_scope_fingerprint: str | None = None,
    authorized_scope: str | None = None,
    cross_tenant_actor: str | None = None,
) -> dict[str, object]:
    receipt: dict[str, object] = {
        "format": _FORMAT,
        "schema_version": 1,
        "plan_item": "PILOT-RC",
        "action": action,
        "status": "PASS",
        "active_document_version_count": active_document_version_count,
    }
    optional = {
        "authorized_retrieval": authorized_retrieval,
        "same_tenant_denied": same_tenant_denied,
        "cross_tenant_denied": cross_tenant_denied,
        "citation_integrity": citation_integrity,
        "idempotent_reconcile": idempotent_reconcile,
        "idempotent_upload_replay": idempotent_upload_replay,
        "product_sot_fingerprint": product_sot_fingerprint,
        "source_fingerprint": source_fingerprint,
        "authorized_scope_fingerprint": authorized_scope_fingerprint,
        "denied_scope_fingerprint": denied_scope_fingerprint,
        "authorized_scope": authorized_scope,
        "cross_tenant_actor": cross_tenant_actor,
    }
    receipt.update({key: value for key, value in optional.items() if value is not None})
    return receipt


def _private_input(path: Path) -> None:
    try:
        info = path.lstat()
    except OSError:
        _stop("PRIVATE_INPUT_UNAVAILABLE")
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        _stop("PRIVATE_INPUT_INVALID")
    if info.st_mode & 0o077:
        _stop("PRIVATE_INPUT_NOT_PRIVATE")


def _write_private_json(path: Path, value: Mapping[str, object]) -> None:
    parent = path.parent.resolve(strict=True)
    if path.parent.resolve() != parent or path.exists() or path.is_symlink():
        _stop("STATE_OUTPUT_INVALID")
    payload = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as target:
            target.write(payload)
            target.flush()
            os.fsync(target.fileno())
    except OSError:
        _stop("STATE_OUTPUT_INVALID")


def _one(rows: Sequence[object], code: str) -> object:
    if len(rows) != 1:
        _stop(code)
    return rows[0]


def _identity_context(db: Session, *, tenant_id: uuid.UUID, membership_id: uuid.UUID) -> AIBoxIdentityContext:
    row = db.execute(
        select(TenantMembership, User, Tenant)
        .join(User, User.user_id == TenantMembership.user_id)
        .join(Tenant, Tenant.tenant_id == TenantMembership.tenant_id)
        .where(
            TenantMembership.tenant_id == tenant_id,
            TenantMembership.membership_id == membership_id,
            TenantMembership.membership_status == "ACTIVE",
            User.status == "ACTIVE",
            Tenant.status == "ACTIVE",
        )
    ).one_or_none()
    if row is None:
        _stop("ACTOR_UNAVAILABLE")
    membership, user, tenant = row
    roles = tuple(
        db.scalars(
            select(Role.name)
            .join(
                MembershipRole,
                and_(
                    MembershipRole.tenant_id == Role.tenant_id,
                    MembershipRole.role_id == Role.role_id,
                ),
            )
            .where(
                MembershipRole.tenant_id == tenant_id,
                MembershipRole.membership_id == membership_id,
                Role.status == "ACTIVE",
            )
            .order_by(Role.name)
        )
    )
    return AIBoxIdentityContext(
        external_identity=ExternalIdentity(
            provider="RUNTIME_REBUILD_PROBE",
            issuer="urn:aibox:runtime-rebuild-probe",
            subject=str(membership_id),
            username=None,
            email=None,
            assurance="TECHNICAL_PROBE",
        ),
        user=user,
        membership=membership,
        tenant=tenant,
        roles=list(roles),
    )


def _validate_source_mode(args: argparse.Namespace) -> str:
    upload_count = args.upload_only_count
    if upload_count is not None:
        if type(upload_count) is not int or upload_count != 1 or args.source_id is not None:
            _stop("SOURCE_SCOPE_INVALID")
        return "UPLOAD"
    if args.source_id is None:
        _stop("SOURCE_SCOPE_INVALID")
    return "GOOGLE_DRIVE"


def _upload_inventory_rows(db: Session, args: argparse.Namespace) -> tuple[tuple[object, object, object], ...]:
    sources = db.scalars(select(KnowledgeSource).where(
        KnowledgeSource.tenant_id == args.tenant_id,
        KnowledgeSource.knowledge_base_id == args.knowledge_base_id,
    )).all()
    documents = db.scalars(select(Document).where(
        Document.tenant_id == args.tenant_id,
        Document.knowledge_base_id == args.knowledge_base_id,
        Document.lifecycle_status == "ACTIVE",
    )).all()
    if sources or len(documents) != args.upload_only_count:
        _stop("UPLOAD_SCOPE_MISMATCH")
    rows = []
    for document in documents:
        if document.source_id is not None or document.active_document_version_id is None:
            _stop("UPLOAD_SCOPE_MISMATCH")
        versions = db.scalars(select(DocumentVersion).where(
            DocumentVersion.document_id == document.document_id,
            DocumentVersion.document_version_id == document.active_document_version_id,
            DocumentVersion.readiness_status == "READY",
        )).all()
        uploads = db.scalars(select(UploadedFile).where(
            UploadedFile.tenant_id == args.tenant_id,
            UploadedFile.document_id == document.document_id,
            UploadedFile.document_version_id == document.active_document_version_id,
            UploadedFile.deleted_at.is_(None),
        )).all()
        if len(versions) != 1 or len(uploads) != 1:
            _stop("UPLOAD_AUTHORITY_INCOMPLETE")
        rows.append((document, versions[0], uploads[0]))
    return tuple(rows)


def _inventory(db: Session, args: argparse.Namespace) -> dict[str, object]:
    source_mode = _validate_source_mode(args)
    tenant = db.scalar(
        select(Tenant).where(Tenant.tenant_id == args.tenant_id, Tenant.status == "ACTIVE")
    )
    deployment = db.scalar(
        select(Deployment).where(
            Deployment.tenant_id == args.tenant_id,
            Deployment.deployment_id == args.deployment_id,
            Deployment.lifecycle_status == "ACTIVE",
        )
    )
    base = db.scalar(
        select(KnowledgeBase).where(
            KnowledgeBase.tenant_id == args.tenant_id,
            KnowledgeBase.knowledge_base_id == args.knowledge_base_id,
            KnowledgeBase.status == "ACTIVE",
        )
    )
    source = db.scalar(
        select(KnowledgeSource).where(
            KnowledgeSource.tenant_id == args.tenant_id,
            KnowledgeSource.knowledge_base_id == args.knowledge_base_id,
            KnowledgeSource.source_id == args.source_id,
            KnowledgeSource.source_type == "GOOGLE_DRIVE",
            KnowledgeSource.health_status == "HEALTHY",
            KnowledgeSource.freshness_status == "CURRENT",
        )
    )
    if tenant is None or deployment is None or base is None or (source_mode == "GOOGLE_DRIVE" and source is None):
        _stop("TARGET_IDENTITY_OR_HEALTH_MISMATCH")
    if source_mode == "GOOGLE_DRIVE":
        sync_state = db.execute(
        select(KnowledgeSourceSyncState).where(
            KnowledgeSourceSyncState.tenant_id == args.tenant_id,
            KnowledgeSourceSyncState.source_id == args.source_id,
            KnowledgeSourceSyncState.status == "HEALTHY",
            KnowledgeSourceSyncState.change_cursor.is_not(None),
            KnowledgeSourceSyncState.sync_generation > 0,
        )
        ).scalars().all()
        sync = _one(sync_state, "SOURCE_SYNC_STATE_AMBIGUOUS")
        try:
            source_credential_ref = uuid.UUID(source.credential_ref or "")
        except ValueError:
            _stop("SOURCE_CREDENTIAL_AMBIGUOUS")
        source_credentials = db.execute(
        select(
            secret_records.c.secret_id,
            secret_records.c.tenant_id,
            secret_records.c.secret_type,
            secret_records.c.status,
            secret_records.c.key_version,
            secret_records.c.created_at,
            secret_records.c.updated_at,
        ).where(
            secret_records.c.tenant_id == args.tenant_id,
            secret_records.c.secret_id == source_credential_ref,
            secret_records.c.secret_type == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH",
            secret_records.c.status == "ACTIVE",
        )
        ).mappings().all()
        source_credential = _one(source_credentials, "SOURCE_CREDENTIAL_AMBIGUOUS")
    else:
        source_credential_ref = None
        source_credential = None
    bindings = db.scalars(
        select(KnowledgeRuntimeBinding).where(
            KnowledgeRuntimeBinding.tenant_id == args.tenant_id,
            KnowledgeRuntimeBinding.knowledge_base_id == args.knowledge_base_id,
            KnowledgeRuntimeBinding.runtime_type == "DIFY",
            KnowledgeRuntimeBinding.status == "ACTIVE",
        )
    ).all()
    binding = _one(bindings, "KNOWLEDGE_RUNTIME_BINDING_AMBIGUOUS")
    if (
        binding.runtime_dataset_id is None
        or binding.credential_ref is None
        or binding.last_validated_at is None
    ):
        _stop("KNOWLEDGE_RUNTIME_BINDING_INCOMPLETE")

    if source_mode == "GOOGLE_DRIVE":
        rows = db.execute(
        select(KnowledgeSourceItem, Document, DocumentVersion)
        .join(
            Document,
            and_(
                Document.tenant_id == KnowledgeSourceItem.tenant_id,
                Document.document_id == KnowledgeSourceItem.document_id,
                Document.source_id == KnowledgeSourceItem.source_id,
            ),
        )
        .join(
            DocumentVersion,
            and_(
                DocumentVersion.document_id == Document.document_id,
                DocumentVersion.document_version_id == Document.active_document_version_id,
            ),
        )
        .where(
            KnowledgeSourceItem.tenant_id == args.tenant_id,
            KnowledgeSourceItem.source_id == args.source_id,
            KnowledgeSourceItem.status == "ACTIVE",
            Document.knowledge_base_id == args.knowledge_base_id,
            Document.lifecycle_status == "ACTIVE",
            DocumentVersion.readiness_status == "READY",
        )
        .order_by(KnowledgeSourceItem.source_item_mapping_id)
        ).all()
    else:
        rows = _upload_inventory_rows(db, args)
    if not rows:
        _stop("ACTIVE_DOCUMENT_VERSION_UNAVAILABLE")

    document_version_ids = tuple(
        row.DocumentVersion.document_version_id if source_mode == "GOOGLE_DRIVE" else row[1].document_version_id
        for row in rows
    )
    ready_mappings = db.scalars(
        select(KnowledgeRuntimeMapping).where(
            KnowledgeRuntimeMapping.tenant_id == args.tenant_id,
            KnowledgeRuntimeMapping.knowledge_base_id == args.knowledge_base_id,
            KnowledgeRuntimeMapping.document_version_id.in_(document_version_ids),
            KnowledgeRuntimeMapping.runtime_type == "DIFY",
            KnowledgeRuntimeMapping.runtime_generation_id == binding.runtime_generation_id,
            KnowledgeRuntimeMapping.runtime_dataset_id == binding.runtime_dataset_id,
            KnowledgeRuntimeMapping.status == "READY",
        )
    ).all()
    if not args.allow_no_ready_mappings and len(ready_mappings) != len(document_version_ids):
        _stop("CURRENT_READY_MAPPING_INCOMPLETE")
    mapping_ids = tuple(mapping.mapping_id for mapping in ready_mappings)
    citations = db.scalars(
        select(CitationEvidenceMapping).where(
            CitationEvidenceMapping.runtime_mapping_id.in_(mapping_ids)
        )
    ).all()
    citation_mapping_ids = {citation.runtime_mapping_id for citation in citations}
    if not args.allow_no_ready_mappings and set(mapping_ids) != citation_mapping_ids:
        _stop("CURRENT_CITATION_EVIDENCE_INCOMPLETE")

    acl_rows = db.scalars(
        select(KnowledgeAclEntry)
        .where(
            KnowledgeAclEntry.tenant_id == args.tenant_id,
            KnowledgeAclEntry.knowledge_base_id == args.knowledge_base_id,
        )
        .order_by(KnowledgeAclEntry.acl_entry_id)
    ).all()
    product_state = {
        "tenant": {"id": tenant.tenant_id, "status": tenant.status},
        "deployment": {
            "id": deployment.deployment_id,
            "mode": deployment.deployment_mode,
            "environment": deployment.environment,
            "status": deployment.lifecycle_status,
        },
        "knowledge_base": {
            "id": base.knowledge_base_id,
            "status": base.status,
            "default_acl_scope": base.default_acl_scope,
        },
        "source": {
            "id": source.source_id,
            "type": source.source_type,
            "credential_ref": source.credential_ref,
            "health": source.health_status,
            "freshness": source.freshness_status,
        } if source_mode == "GOOGLE_DRIVE" else {"type": "UPLOAD", "count": args.upload_only_count},
        "sync": {
            "id": sync.source_sync_state_id,
            "scope_kind": sync.scope_kind,
            "scope_ref": sync.scope_ref,
            "cursor": sync.change_cursor,
            "generation": sync.sync_generation,
            "status": sync.status,
        } if source_mode == "GOOGLE_DRIVE" else None,
        "documents": [
            {
                "source_item_mapping_id": source_item.source_item_mapping_id,
                "source_item_id": source_item.source_item_id,
                "source_path": source_item.source_path,
                "source_version": source_item.source_version,
                "source_modified_at": source_item.source_modified_at,
                "mime_type": source_item.mime_type,
                "document_id": document.document_id,
                "active_document_version_id": document.active_document_version_id,
                "version_source": version.source_version,
                "content_hash": version.content_hash,
                "readiness": version.readiness_status,
            }
            for source_item, document, version in rows
        ] if source_mode == "GOOGLE_DRIVE" else [
            {
                "document_id": document.document_id,
                "active_document_version_id": document.active_document_version_id,
                "version_source": version.source_version,
                "content_hash": version.content_hash,
                "readiness": version.readiness_status,
                "uploaded_file_id": uploaded.uploaded_file_id,
                "storage_key": uploaded.storage_key,
                "mime_type": uploaded.mime_type,
                "size_bytes": uploaded.size_bytes,
                "sha256": uploaded.sha256,
                "deleted_at": uploaded.deleted_at,
            }
            for document, version, uploaded in rows
        ],
        "acl": [
            {
                "id": acl.acl_entry_id,
                "document_id": acl.document_id,
                "subject_type": acl.subject_type,
                "membership_id": acl.membership_id,
                "department_id": acl.department_id,
                "role_id": acl.role_id,
                "status": acl.status,
                "revoked_at": acl.revoked_at,
            }
            for acl in acl_rows
        ],
    }
    source_metadata = {
        "secret_id": source_credential["secret_id"],
        "tenant_id": source_credential["tenant_id"],
        "secret_type": source_credential["secret_type"],
        "status": source_credential["status"],
        "key_version": source_credential["key_version"],
        "created_at": source_credential["created_at"],
        "updated_at": source_credential["updated_at"],
    } if source_mode == "GOOGLE_DRIVE" else {"type": "UPLOAD", "credential": "NONE"}
    return {
        "tenant_id": str(args.tenant_id),
        "deployment_id": str(args.deployment_id),
        "knowledge_base_id": str(args.knowledge_base_id),
        "source_id": str(args.source_id) if args.source_id is not None else None,
        "source_credential_ref": str(source_credential_ref) if source_credential_ref is not None else None,
        "source_credential_metadata_fingerprint": canonical_fingerprint(source_metadata),
        "runtime_binding_id": str(binding.binding_id),
        "runtime_generation_id": binding.runtime_generation_id,
        "runtime_dataset_id": binding.runtime_dataset_id,
        "runtime_credential_ref": str(binding.credential_ref),
        "active_document_version_ids": [str(value) for value in document_version_ids],
        "ready_mapping_ids": [str(value) for value in mapping_ids],
        "product_sot_fingerprint": canonical_fingerprint(product_state),
        "source_fingerprint": canonical_fingerprint(product_state["source"]),
    }


class _MustNotBeCalledProvider:
    def __init__(self) -> None:
        self.calls = 0

    def resolve(self, *args: object, **kwargs: object) -> NoReturn:
        self.calls += 1
        raise AssertionError("runtime provider must not be called")


def _actor_scope_preflight(
    db: Session, args: argparse.Namespace
) -> tuple[
    AIBoxIdentityContext,
    AIBoxIdentityContext,
    AIBoxIdentityContext,
    KnowledgePermissionScope,
    KnowledgePermissionScope,
]:
    authorized = _identity_context(
        db, tenant_id=args.tenant_id, membership_id=args.authorized_membership_id
    )
    denied = _identity_context(
        db, tenant_id=args.tenant_id, membership_id=args.denied_membership_id
    )
    cross_membership = db.get(TenantMembership, args.cross_tenant_membership_id)
    if cross_membership is None or cross_membership.tenant_id == args.tenant_id:
        _stop("CROSS_TENANT_ACTOR_UNAVAILABLE")
    cross = _identity_context(
        db,
        tenant_id=cross_membership.tenant_id,
        membership_id=args.cross_tenant_membership_id,
    )
    authorized_scope = KnowledgePermissionScopeService.resolve(
        db,
        context=authorized,
        runtime_type="DIFY",
        knowledge_base_id=args.knowledge_base_id,
    )
    denied_scope = KnowledgePermissionScopeService.resolve(
        db,
        context=denied,
        runtime_type="DIFY",
        knowledge_base_id=args.knowledge_base_id,
    )
    if authorized_scope.decision is not KnowledgeScopeDecision.AUTHORIZED or authorized_scope.is_empty:
        _stop("AUTHORIZED_SCOPE_UNAVAILABLE")
    if denied_scope.decision is not KnowledgeScopeDecision.DENIED or not denied_scope.is_empty:
        _stop("SAME_TENANT_DENIAL_INVALID")
    db.rollback()
    return authorized, denied, cross, authorized_scope, denied_scope


def _probe(db: Session, args: argparse.Namespace, baseline: Mapping[str, object]) -> dict[str, object]:
    current = _inventory(db, args)
    if current["product_sot_fingerprint"] != baseline.get("product_sot_fingerprint"):
        _stop("PRODUCT_SOT_FINGERPRINT_DRIFT")
    if current["source_credential_metadata_fingerprint"] != baseline.get(
        "source_credential_metadata_fingerprint"
    ):
        _stop("SOURCE_CREDENTIAL_METADATA_DRIFT")
    if current["runtime_binding_id"] == baseline.get("runtime_binding_id"):
        _stop("REPLACEMENT_BINDING_NOT_OBSERVED")
    baseline_versions = tuple(baseline.get("active_document_version_ids", ()))
    if tuple(current["active_document_version_ids"]) != baseline_versions:
        _stop("ACTIVE_DOCUMENT_VERSION_DRIFT")
    old_binding = db.scalar(
        select(KnowledgeRuntimeBinding).where(
            KnowledgeRuntimeBinding.binding_id == uuid.UUID(str(baseline["runtime_binding_id"])),
            KnowledgeRuntimeBinding.tenant_id == args.tenant_id,
        )
    )
    if old_binding is None or old_binding.status != "RETIRED":
        _stop("OLD_BINDING_NOT_RETIRED")
    old_mapping_ids = tuple(uuid.UUID(str(value)) for value in baseline.get("ready_mapping_ids", ()))
    old_mapping_statuses = tuple(
        db.scalars(
            select(KnowledgeRuntimeMapping.status).where(
                KnowledgeRuntimeMapping.mapping_id.in_(old_mapping_ids)
            )
        )
    )
    if len(old_mapping_statuses) != len(old_mapping_ids) or any(
        status != "RETIRED" for status in old_mapping_statuses
    ):
        _stop("OLD_MAPPING_NOT_RETIRED")

    authorized, denied, cross, authorized_scope, denied_scope = _actor_scope_preflight(
        db, args
    )

    request = SecureRetrievalRequest(
        knowledge_base_id=args.knowledge_base_id,
        question=args.probe_query,
        top_k=10,
        max_context_chars=12_000,
    )
    authorized_result = SecureRetrievalService.retrieve(
        db,
        context=authorized,
        request=request,
        adapter_provider=DifyRetrievalAdapterProvider(
            secret_store=LocalEncryptedSecretStore(EnvironmentMasterKeyProvider()),
            base_url=args.runtime_base_url,
            timeout_seconds=30,
        ),
    )
    current_mapping_ids = {uuid.UUID(value) for value in current["ready_mapping_ids"]}
    if (
        authorized_result.decision is not KnowledgeScopeDecision.AUTHORIZED
        or authorized_result.context.is_empty
        or any(
            item.runtime_mapping_id not in current_mapping_ids
            for item in authorized_result.context.items
        )
    ):
        print(
            json.dumps(
                {
                    "diagnostic": "AUTHORIZED_RETRIEVAL_INVALID",
                    "decision": authorized_result.decision.value,
                    "context_count": len(authorized_result.context.items),
                    "current_ready_mapping_count": len(current_mapping_ids),
                    "outside_current_mapping_ids": sorted(
                        str(item.runtime_mapping_id)
                        for item in authorized_result.context.items
                        if item.runtime_mapping_id not in current_mapping_ids
                    ),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        _stop("AUTHORIZED_RETRIEVAL_INVALID")

    denied_provider = _MustNotBeCalledProvider()
    denied_result = SecureRetrievalService.retrieve(
        db,
        context=denied,
        request=request,
        adapter_provider=denied_provider,
    )
    if (
        denied_result.decision is not KnowledgeScopeDecision.DENIED
        or not denied_result.context.is_empty
        or denied_provider.calls
    ):
        _stop("SAME_TENANT_RUNTIME_FENCE_INVALID")

    cross_provider = _MustNotBeCalledProvider()
    cross_result = SecureRetrievalService.retrieve(
        db,
        context=cross,
        request=request,
        adapter_provider=cross_provider,
    )
    if (
        cross_result.decision not in {KnowledgeScopeDecision.NOT_FOUND, KnowledgeScopeDecision.DENIED}
        or not cross_result.context.is_empty
        or cross_provider.calls
    ):
        _stop("CROSS_TENANT_RUNTIME_FENCE_INVALID")

    return closed_receipt(
        action="PROBE",
        active_document_version_count=len(baseline_versions),
        authorized_retrieval="PASS",
        same_tenant_denied="PASS_RUNTIME_NOT_CALLED",
        cross_tenant_denied="PASS_RUNTIME_NOT_CALLED",
        citation_integrity="PASS",
        idempotent_reconcile="PASS" if args.idempotent_reconcile_pass else None,
        idempotent_upload_replay="PASS" if args.idempotent_upload_replay_pass else None,
        product_sot_fingerprint=str(current["product_sot_fingerprint"]),
        source_fingerprint=str(current["source_fingerprint"]),
        authorized_scope_fingerprint=canonical_fingerprint(
            {
                "decision": authorized_scope.decision.value,
                "mapping_ids": [
                    str(mapping_id)
                    for target in authorized_scope.targets
                    for mapping_id in target.allowed_runtime_mapping_ids
                ],
            }
        ),
        denied_scope_fingerprint=canonical_fingerprint(
            {"decision": denied_scope.decision.value, "targets": []}
        ),
    )


def _canonical_uuid(value: str) -> uuid.UUID:
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise argparse.ArgumentTypeError("value must be a canonical UUID") from None
    if str(parsed) != value:
        raise argparse.ArgumentTypeError("value must be a canonical UUID")
    return parsed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--action", choices=("INVENTORY", "PREFLIGHT", "PROBE"), required=True
    )
    parser.add_argument("--tenant-id", type=_canonical_uuid, required=True)
    parser.add_argument("--deployment-id", type=_canonical_uuid, required=True)
    parser.add_argument("--knowledge-base-id", type=_canonical_uuid, required=True)
    parser.add_argument("--source-id", type=_canonical_uuid)
    parser.add_argument("--upload-only-count", type=int)
    parser.add_argument("--disposable-project-name", required=True)
    parser.add_argument("--state-output", type=Path)
    parser.add_argument("--baseline-state", type=Path)
    parser.add_argument("--authorized-membership-id", type=_canonical_uuid)
    parser.add_argument("--denied-membership-id", type=_canonical_uuid)
    parser.add_argument("--cross-tenant-membership-id", type=_canonical_uuid)
    parser.add_argument("--runtime-base-url", default="http://api:5001")
    parser.add_argument("--probe-query")
    parser.add_argument("--idempotent-reconcile-pass", action="store_true")
    parser.add_argument("--idempotent-upload-replay-pass", action="store_true")
    parser.add_argument("--allow-no-ready-mappings", action="store_true")
    return parser


def run(argv: Sequence[str] | None = None) -> dict[str, object]:
    args = _parser().parse_args(argv)
    _validate_source_mode(args)
    validate_disposable_project_name(args.disposable_project_name)
    session_factory = get_session_factory()
    with session_factory() as db:
        try:
            db.execute(text("SET TRANSACTION READ ONLY"))
            if args.action == "INVENTORY":
                if args.state_output is None:
                    _stop("STATE_OUTPUT_REQUIRED")
                inventory = _inventory(db, args)
                db.rollback()
                _write_private_json(args.state_output, inventory)
                return closed_receipt(
                    action="INVENTORY",
                    active_document_version_count=len(
                        inventory["active_document_version_ids"]
                    ),
                    product_sot_fingerprint=str(inventory["product_sot_fingerprint"]),
                    source_fingerprint=str(inventory["source_fingerprint"]),
                )
            actor_inputs = (
                args.authorized_membership_id,
                args.denied_membership_id,
                args.cross_tenant_membership_id,
            )
            if args.action == "PREFLIGHT":
                if any(value is None for value in actor_inputs):
                    _stop("PREFLIGHT_INPUT_REQUIRED")
                inventory = _inventory(db, args)
                _actor_scope_preflight(db, args)
                return closed_receipt(
                    action="PREFLIGHT",
                    active_document_version_count=len(
                        inventory["active_document_version_ids"]
                    ),
                    authorized_scope="PASS",
                    same_tenant_denied="PASS",
                    cross_tenant_actor="PASS",
                    product_sot_fingerprint=str(inventory["product_sot_fingerprint"]),
                    source_fingerprint=str(inventory["source_fingerprint"]),
                )
            required = (
                args.baseline_state,
                args.authorized_membership_id,
                args.denied_membership_id,
                args.cross_tenant_membership_id,
                args.probe_query,
            )
            if any(value is None or value == "" for value in required):
                _stop("PROBE_INPUT_REQUIRED")
            _private_input(args.baseline_state)
            baseline = json.loads(args.baseline_state.read_text(encoding="ascii"))
            return _probe(db, args, baseline)
        finally:
            db.rollback()


def main() -> int:
    try:
        receipt = run()
    except (ValidationStop, json.JSONDecodeError) as exc:
        code = exc.code if isinstance(exc, ValidationStop) else "PRIVATE_INPUT_INVALID"
        print(f"AI_BOX_RUNTIME_REBUILD:STOP:{code}", file=sys.stderr)
        return 2
    except Exception:
        print(
            "AI_BOX_RUNTIME_REBUILD:STOP:UNEXPECTED_VALIDATION_FAILURE",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
