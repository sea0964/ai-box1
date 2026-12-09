#!/usr/bin/env python3
"""Bounded healthy Dify profile replacement and exact 4/3/4 whole-KB replay.

The required recovery receipt is an external operator attestation. Matching its
hash and scope does NOT independently prove that recovery was tested successfully.
Product documents, versions, ACLs, cursors, credentials and old citation rows
are preserved. Existing services replace runtime bindings/mappings and add new
evidence and bounded audit events. Web/PermissionScope acceptance is separate.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone

from pydantic import SecretStr
from sqlalchemy import select, or_

from app.dify_runtime_adapter import UrllibJsonTransport
from app.dify_runtime_bootstrap_adapter import DifyConsoleBootstrapClient, DifyRuntimeBootstrapAdapter
from app.models import (Document, DocumentVersion, KnowledgeSource, UploadedFile,
    KnowledgeSourceItem, KnowledgeSourceSyncState, KnowledgeAclEntry, TenantMembership,
    KnowledgeRuntimeMapping, CitationEvidenceMapping, secret_records)
from app import connector_runtime_reconciliation as reconcile
from app.background_jobs import RuntimeIngestionJobPayload
from app.runtime_ingestion_worker import build_runtime_ingestion_processor
from app.config import get_runtime_ingestion_worker_settings
from app.original_file_store import LocalOriginalFileStore
from app.docling_evidence_normalizer import LocalArtifactPreflight, PDF_MEDIA_TYPE, SUPPORTED_MEDIA_TYPES
from app.evidence_normalizer import EvidenceNormalizationError
from app.runtime_adapter import RuntimeAdapterError
from app.runtime_binding import RuntimeBindingService, RuntimeBindingFailureCode

_spec = importlib.util.spec_from_file_location(
    "_dify_profile_rebuild_helpers", Path(__file__).with_name("rebuild-dify-knowledge-runtime-binding.py")
)
base = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = base
_spec.loader.exec_module(base)


def _validate_scope_mode(args):
    count = getattr(args, "upload_only_count", None)
    fields = (args.source_id, args.nas_source_id, args.nas_operation_id, args.drive_operation_id)
    if count is not None:
        if type(count) is not int or count <= 0 or any(value is not None for value in fields):
            base._stop("UPLOAD_ONLY_SCOPE_INVALID")
    elif any(value is None for value in fields):
        base._stop("CONNECTOR_SCOPE_REQUIRED")


def _connector_counts(args):
    return () if getattr(args, "upload_only_count", None) is not None else (("NAS_SMB", 3), ("GOOGLE_DRIVE", 4))


def _optional_id(value):
    return None if value is None else str(value)


def _require_closed_counts(documents, args):
    counts = Counter(document.source_id for document in documents)
    upload_count = getattr(args, "upload_only_count", None)
    if upload_count is not None:
        if type(upload_count) is not int or upload_count <= 0 or counts != {None: upload_count}:
            base._stop("WHOLE_KB_COVERAGE_MISMATCH")
        return
    if (args.source_id == args.nas_source_id or counts != {
        None: 4, args.nas_source_id: 3, args.source_id: 4
    }):
        base._stop("WHOLE_KB_COVERAGE_MISMATCH")


def _require_source_scope(db, args):
    if getattr(args, "upload_only_count", None) is not None:
        sources = tuple(db.scalars(select(KnowledgeSource).where(
            KnowledgeSource.tenant_id == args.tenant_id,
            KnowledgeSource.knowledge_base_id == args.knowledge_base_id,
        )).all())
        if sources:
            base._stop("SOURCE_SCOPE_MISMATCH")
        documents = tuple(db.scalars(select(Document).where(
            Document.tenant_id == args.tenant_id,
            Document.knowledge_base_id == args.knowledge_base_id,
            Document.lifecycle_status == "ACTIVE",
        )).all())
        _require_closed_counts(documents, args)
        return documents
    sources = tuple(db.scalars(select(KnowledgeSource).where(
        KnowledgeSource.tenant_id == args.tenant_id,
        KnowledgeSource.knowledge_base_id == args.knowledge_base_id,
        KnowledgeSource.source_id.in_((args.source_id, args.nas_source_id)),
    )).all())
    if {source.source_id: source.source_type for source in sources} != {
        args.source_id: "GOOGLE_DRIVE", args.nas_source_id: "NAS_SMB"
    }:
        base._stop("SOURCE_SCOPE_MISMATCH")
    documents = tuple(db.scalars(select(Document).where(
        Document.tenant_id == args.tenant_id,
        Document.knowledge_base_id == args.knowledge_base_id,
        Document.lifecycle_status == "ACTIVE",
    )).all())
    _require_closed_counts(documents, args)
    return documents


@dataclass(frozen=True)
class CoverageItem:
    document_id: uuid.UUID
    version_id: uuid.UUID
    source_id: uuid.UUID | None
    mapping_id: uuid.UUID
    evidence_fingerprint: str


def _verify_original(file_store, uploaded, version):
    if uploaded.deleted_at is not None or uploaded.sha256 != version.content_hash:
        base._stop("ORIGINAL_UNAVAILABLE")
    digest, size = hashlib.sha256(), 0
    try:
        with file_store.open(uploaded.storage_key) as stream:
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                if size > uploaded.size_bytes:
                    base._stop("ORIGINAL_INTEGRITY_MISMATCH")
                digest.update(chunk)
    except base.RebuildStop:
        raise
    except Exception:
        base._stop("ORIGINAL_UNAVAILABLE")
    if size != uploaded.size_bytes or digest.hexdigest() != uploaded.sha256:
        base._stop("ORIGINAL_INTEGRITY_MISMATCH")


def _connector_request(args, source_type, binding_id, generation, dataset_id):
    is_nas = source_type == "NAS_SMB"
    return reconcile.ConnectorRuntimeReconcileRequest(
        operation_id=args.nas_operation_id if is_nas else args.drive_operation_id,
        tenant_id=args.tenant_id, deployment_id=args.deployment_id,
        knowledge_base_id=args.knowledge_base_id,
        source_id=args.nas_source_id if is_nas else args.source_id,
        source_type=source_type, runtime_binding_id=binding_id, runtime_type="DIFY",
        runtime_generation_id=generation, runtime_dataset_id=dataset_id)


def _verify_upload_artifacts(settings, media_types):
    preflight = LocalArtifactPreflight(manifest_path=settings.normalizer_artifact_manifest,
        tokenizer_root=settings.normalizer_tokenizer_root,
        docling_artifacts_root=settings.docling_artifacts_root)
    for media_type in sorted(media_types):
        if media_type not in SUPPORTED_MEDIA_TYPES:
            base._stop("UPLOAD_MEDIA_TYPE_UNSUPPORTED")
        try:
            preflight.verify(media_type,
                ocr_enabled=settings.normalizer_ocr_enabled and media_type == PDF_MEDIA_TYPE)
        except EvidenceNormalizationError:
            base._stop("NORMALIZER_ARTIFACTS_UNAVAILABLE")


def _whole_kb_preflight(session_factory, args):
    if _connector_counts(args) and args.nas_operation_id == args.drive_operation_id:
        base._stop("OPERATION_ID_REUSED")
    settings = get_runtime_ingestion_worker_settings()
    # Match the existing connector operator before any cutover; replay uses the
    # same settings source and does not supply a source-commit CLI override.
    if (not isinstance(settings.source_commit_sha, str)
        or not reconcile._SOURCE_COMMIT_PATTERN.fullmatch(settings.source_commit_sha)):
        base._stop("SOURCE_COMMIT_SHA_INVALID")
    file_store = LocalOriginalFileStore(settings.original_filestore_root)
    manifest = []
    upload_media_types = set()
    with session_factory() as db:
        documents = _require_source_scope(db, args)
        for document in documents:
            version = db.scalar(select(DocumentVersion).where(
                DocumentVersion.document_version_id == document.active_document_version_id,
                DocumentVersion.document_id == document.document_id,
                DocumentVersion.readiness_status == "READY"))
            acl = db.scalar(select(KnowledgeAclEntry.acl_entry_id).where(
                KnowledgeAclEntry.tenant_id == args.tenant_id,
                KnowledgeAclEntry.knowledge_base_id == args.knowledge_base_id,
                or_(KnowledgeAclEntry.document_id == document.document_id,
                    KnowledgeAclEntry.document_id.is_(None)),
                KnowledgeAclEntry.status == "ACTIVE").limit(1))
            creator = db.scalar(select(TenantMembership.membership_id).where(
                TenantMembership.tenant_id == args.tenant_id,
                TenantMembership.membership_id == document.created_by_membership_id,
                TenantMembership.membership_status == "ACTIVE"))
            if version is None or acl is None or creator is None:
                base._stop("DOCUMENT_AUTHORITY_INCOMPLETE")
            mappings = tuple(db.scalars(select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.tenant_id == args.tenant_id,
                KnowledgeRuntimeMapping.knowledge_base_id == args.knowledge_base_id,
                KnowledgeRuntimeMapping.document_id == document.document_id,
                KnowledgeRuntimeMapping.document_version_id == version.document_version_id,
                KnowledgeRuntimeMapping.runtime_type == "DIFY",
                KnowledgeRuntimeMapping.status == "READY")).all())
            if (len(mappings) != 1 or mappings[0].runtime_generation_id != args.expected_active_generation_id
                or mappings[0].runtime_dataset_id != args.expected_active_dataset_id
                or not mappings[0].runtime_document_id or mappings[0].last_validated_at is None):
                base._stop("RUNTIME_MAPPING_COVERAGE_MISMATCH")
            citations = tuple(db.scalars(select(CitationEvidenceMapping).where(
                CitationEvidenceMapping.runtime_mapping_id == mappings[0].mapping_id)).all())
            if not citations:
                base._stop("CITATION_EVIDENCE_INCOMPLETE")
            if document.source_id is None:
                uploads = tuple(db.scalars(select(UploadedFile).where(
                    UploadedFile.tenant_id == args.tenant_id,
                    UploadedFile.document_id == document.document_id,
                    UploadedFile.document_version_id == version.document_version_id,
                    UploadedFile.deleted_at.is_(None))).all())
                if len(uploads) != 1:
                    base._stop("ORIGINAL_UNAVAILABLE")
                _verify_original(file_store, uploads[0], version)
                upload_media_types.add(uploads[0].mime_type)
            manifest.append(CoverageItem(document.document_id, version.document_version_id,
                document.source_id, mappings[0].mapping_id,
                reconcile._canonical_evidence_fingerprint(citations)))
    _verify_upload_artifacts(settings, upload_media_types)
    # Existing inventory validates exact source items, versions, credentials,
    # ACLs, creator, source health, sync scope/cursor and evidence authority.
    # It rolls back its session; never call it inside our activation transaction.
    for source_type, expected_count in _connector_counts(args):
        request = _connector_request(args, source_type, args.expected_active_binding_id,
            args.expected_active_generation_id, args.expected_active_dataset_id)
        with session_factory() as db:
            inventory = reconcile.ConnectorRuntimeReconciliationService.inventory(db, request=request)
        items = inventory.items + inventory.ready_items
        expected_versions = {item.version_id for item in manifest if item.source_id == request.source_id}
        if (inventory.needs_reconcile != 0 or inventory.already_ready != expected_count
            or {item.document_version_id for item in items} != expected_versions
            or len(items) != expected_count):
            base._stop("CONNECTOR_AUTHORITY_COVERAGE_MISMATCH")
    return tuple(manifest)


def _preservation_snapshot(db, args, *, citation_mapping_ids=None):
    """All Product columns and prior citation rows; no secret values leave memory."""
    docs = select(Document.document_id).where(Document.tenant_id == args.tenant_id,
        Document.knowledge_base_id == args.knowledge_base_id)
    sources = select(KnowledgeSource.source_id).where(KnowledgeSource.tenant_id == args.tenant_id,
        KnowledgeSource.knowledge_base_id == args.knowledge_base_id)
    if citation_mapping_ids is None:
        citation_mapping_ids = tuple(db.scalars(select(KnowledgeRuntimeMapping.mapping_id).where(
            KnowledgeRuntimeMapping.tenant_id == args.tenant_id,
            KnowledgeRuntimeMapping.knowledge_base_id == args.knowledge_base_id)).all())
    credential_refs = [args.expected_active_credential_ref]
    for ref in db.scalars(select(KnowledgeSource.credential_ref).where(
        KnowledgeSource.source_id.in_(sources))).all():
        if ref is not None:
            credential_refs.append(uuid.UUID(str(ref)))
    queries = (
        select(Document.__table__).where(Document.document_id.in_(docs)),
        select(DocumentVersion.__table__).where(DocumentVersion.document_id.in_(docs)),
        select(UploadedFile.__table__).where(UploadedFile.document_id.in_(docs)),
        select(KnowledgeSource.__table__).where(KnowledgeSource.source_id.in_(sources)),
        select(KnowledgeSourceItem.__table__).where(KnowledgeSourceItem.source_id.in_(sources)),
        select(KnowledgeSourceSyncState.__table__).where(KnowledgeSourceSyncState.source_id.in_(sources)),
        select(KnowledgeAclEntry.__table__).where(KnowledgeAclEntry.tenant_id == args.tenant_id,
            KnowledgeAclEntry.knowledge_base_id == args.knowledge_base_id),
        select(secret_records).where(secret_records.c.tenant_id == args.tenant_id,
            secret_records.c.secret_id.in_(credential_refs)),
        select(CitationEvidenceMapping.__table__).where(
            CitationEvidenceMapping.runtime_mapping_id.in_(citation_mapping_ids)),
    )
    rows = tuple(tuple(sorted((tuple(row) for row in db.execute(query).all()), key=repr))
        for query in queries)
    return (tuple(sorted(citation_mapping_ids, key=str)), rows)


def _connector_replay(args, request, expected_count):
    common = []
    for field, value in request.model_dump().items():
        common.extend(("--" + field.replace("_", "-"), str(value)))
    common.extend(("--runtime-base-url", args.runtime_base_url))
    inventory = reconcile.run_operator(["--action", "INVENTORY", *common])
    if (inventory["needs_reconcile"], inventory["already_ready"]) != (expected_count, 0):
        base._stop("RECONCILE_INVENTORY_MISMATCH")
    command = ["--action", "RECONCILE", *common,
        "--expected-request-fingerprint", inventory["request_fingerprint"]]
    key = "AI_BOX_CONNECTOR_RUNTIME_RECONCILE_AUTHORIZATION"
    previous = os.environ.get(key)
    os.environ[key] = f"AUTHORIZE_CONNECTOR_RUNTIME_RECONCILE:{request.operation_id}"
    try:
        first = reconcile.run_operator(command)
        repeated = reconcile.run_operator(command)
    finally:
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous
    if ((first["reconciled"], first["already_ready"]) != (expected_count, 0)
        or (repeated["reconciled"], repeated["already_ready"]) != (0, expected_count)
        or first["request_fingerprint"] != inventory["request_fingerprint"]
        or repeated["request_fingerprint"] != inventory["request_fingerprint"]):
        base._stop("RECONCILE_REPLAY_MISMATCH")


def _verify_final_coverage(db, args, manifest, generation, dataset_id):
    documents = _require_source_scope(db, args)
    if {document.active_document_version_id for document in documents} != {item.version_id for item in manifest}:
        base._stop("FINAL_VERSION_COVERAGE_MISMATCH")
    for item in manifest:
        ready = tuple(db.scalars(select(KnowledgeRuntimeMapping).where(
            KnowledgeRuntimeMapping.tenant_id == args.tenant_id,
            KnowledgeRuntimeMapping.document_version_id == item.version_id,
            KnowledgeRuntimeMapping.runtime_type == "DIFY",
            KnowledgeRuntimeMapping.status == "READY")).all())
        old = db.scalar(select(KnowledgeRuntimeMapping).where(
            KnowledgeRuntimeMapping.mapping_id == item.mapping_id))
        if (len(ready) != 1 or ready[0].runtime_generation_id != generation
            or ready[0].runtime_dataset_id != dataset_id or not ready[0].runtime_document_id
            or ready[0].last_validated_at is None or old is None or old.status != "RETIRED"):
            base._stop("FINAL_MAPPING_COVERAGE_MISMATCH")
        citations = tuple(db.scalars(select(CitationEvidenceMapping).where(
            CitationEvidenceMapping.runtime_mapping_id == ready[0].mapping_id)).all())
        if not citations or reconcile._canonical_evidence_fingerprint(citations) != item.evidence_fingerprint:
            base._stop("FINAL_EVIDENCE_MISMATCH")


def _replay_whole_kb(args, session_factory, manifest, preserved, binding_id, generation, dataset_id):
    processor = build_runtime_ingestion_processor()
    for item in manifest:
        if item.source_id is None:
            payload = RuntimeIngestionJobPayload(tenant_id=args.tenant_id,
                document_version_id=item.version_id, runtime_type="DIFY",
                runtime_generation_id=generation, runtime_dataset_id=dataset_id)
            processor.process(payload, recover_stalled_attempt=True, replay_active_ready=True)
            processor.process(payload, recover_stalled_attempt=True, replay_active_ready=True)
    for source_type, expected_count in _connector_counts(args):
        request = _connector_request(args, source_type, binding_id, generation, dataset_id)
        _connector_replay(args, request, expected_count)
    with session_factory() as db:
        _verify_final_coverage(db, args, manifest, generation, dataset_id)
        if _preservation_snapshot(db, args, citation_mapping_ids=preserved[0]) != preserved:
            base._stop("PRODUCT_STATE_CHANGED")


def _verify_recovery_receipt(args):
    try:
        raw = Path(args.verified_recovery_receipt).read_bytes()
        if len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != args.recovery_receipt_sha256:
            base._stop("RECOVERY_RECEIPT_MISMATCH")
        receipt = json.loads(raw)
        expected = {name: str(getattr(args, name)) for name in (
            "tenant_id", "deployment_id", "knowledge_base_id", "source_id", "nas_source_id",
            "expected_active_binding_id", "expected_active_generation_id",
            "expected_active_dataset_id", "expected_active_credential_ref",
        )}
        if (receipt.get("status") != "VERIFIED" or receipt.get("scope") != expected
            or not isinstance(receipt.get("recovery_point_id"), str)
            or not receipt["recovery_point_id"].strip()
            or not isinstance(receipt.get("verification_evidence"), str)
            or not receipt["verification_evidence"].strip()):
            base._stop("RECOVERY_RECEIPT_MISMATCH")
        return {"receipt_sha256": args.recovery_receipt_sha256,
                "verification": "EXTERNAL_ATTESTATION_NOT_INDEPENDENTLY_VERIFIED"}
    except (OSError, ValueError, TypeError, AttributeError):
        base._stop("RECOVERY_RECEIPT_INVALID")


def _adapter(args, token, profile):
    return DifyRuntimeBootstrapAdapter(UrllibJsonTransport(
        base_url=args.runtime_base_url, api_token=SecretStr(token),
        timeout_seconds=args.timeout_seconds), profile=profile)


def _capability_preflight(args):
    # Economy uses Dify's keyword capability and has no embedding provider dependency.
    # Its dataset provisioning/validation remains mandatory before activation.
    if args.target_profile == "economy":
        return
    password = os.environ.get("DIFY_RUNTIME_ADMIN_PASSWORD", "")
    if not password or not args.embedding_base_url:
        base._stop("PROVIDER_PREFLIGHT_CONFIGURATION_REQUIRED")
    client = DifyConsoleBootstrapClient(base_url=args.runtime_base_url,
        runtime_version=args.runtime_version, timeout_seconds=args.timeout_seconds)
    client.login(base._ADMIN_EMAIL, SecretStr(password))
    result = client._request("POST",
        "/console/api/workspaces/current/model-providers/langgenius/ollama/ollama/models/credentials/validate",
        {"model": "bge-m3", "model_type": "text-embedding", "credentials": {
            "base_url": args.embedding_base_url, "context_size": "8192"}})
    if result.get("result") != "success":
        base._stop("PROVIDER_CAPABILITY_UNVERIFIED")
    inventory = client._request("GET", "/console/api/workspaces/current/models/model-types/text-embedding")
    providers = inventory.get("data")
    if not isinstance(providers, list) or not any(
        isinstance(provider, dict)
        and provider.get("provider") == "langgenius/ollama/ollama"
        and provider.get("status") == "active"
        and isinstance(provider.get("models"), list)
        and any(isinstance(model, dict) and model.get("model") == "bge-m3"
            and model.get("model_type") == "text-embedding"
            and model.get("status") == "active" for model in provider["models"])
        for provider in providers
    ):
        base._stop("PROVIDER_CAPABILITY_UNVERIFIED")


def _require_active(rows, expected, candidate_id=None):
    active = [row for row in rows if row.status == "ACTIVE"]
    pending = [row for row in rows if row.status == "PROVISIONING"]
    if (len(active) != 1 or not base._matches_expected(active[0], expected)
        or (candidate_id is None and pending)
        or (candidate_id is not None and (len(pending) != 1 or pending[0].binding_id != candidate_id))):
        base._stop("BINDING_STATE_DRIFT")


def migrate(args, *, session_factory=None, secret_store=None,
            adapter_factory=_adapter, capability_preflight=_capability_preflight):
    _validate_scope_mode(args)
    if (args.expected_source_profile, args.target_profile) not in {
        ("economy", "multilingual-v1"), ("multilingual-v1", "economy")
    }:
        base._stop("PROFILE_PAIR_UNSUPPORTED")
    if (args.runtime != base._RUNTIME or args.runtime_version != base._RUNTIME_VERSION
        or args.runtime_base_url != base._RUNTIME_BASE_URL
        or args.deployment_mode != base._DEPLOYMENT_MODE or args.environment != base._ENVIRONMENT):
        base._stop("RUNTIME_TARGET_UNSUPPORTED")
    recovery = _verify_recovery_receipt(args)
    session_factory = session_factory or base.get_session_factory()
    secret_store = secret_store or base.LocalEncryptedSecretStore(base.EnvironmentMasterKeyProvider())
    expected = base.ExpectedBindingFingerprint(args.expected_active_binding_id,
        args.expected_active_generation_id, args.expected_active_dataset_id,
        args.expected_active_credential_ref)
    snapshot_args = dict(tenant_id=args.tenant_id, knowledge_base_id=args.knowledge_base_id)
    source_name = DifyRuntimeBootstrapAdapter.dataset_name(args.knowledge_base_id,
        args.expected_active_generation_id)
    # Preflight reads and provider checks must complete before beginning replacement.
    with session_factory() as db:
        base._preflight_target(db, args)
        _require_active(base._load_bindings(db, args), expected)
        _require_source_scope(db, args)
        base._require_secret_metadata(db, tenant_id=args.tenant_id,
            credential_ref=args.expected_active_credential_ref)
        token = base._read_active_secret(secret_store, db, tenant_id=args.tenant_id,
            credential_ref=args.expected_active_credential_ref)
        source = adapter_factory(args, token, args.expected_source_profile)
        source.validate_existing_dataset(runtime_dataset_id=args.expected_active_dataset_id,
            expected_name=source_name)
        before = base._product_snapshot(db, **snapshot_args)
        preserved = _preservation_snapshot(db, args)
    manifest = _whole_kb_preflight(session_factory, args)
    capability_preflight(args)
    target = adapter_factory(args, token, args.target_profile)
    with session_factory() as db:
        base._preflight_target(db, args, for_update=True)
        _require_active(base._load_bindings(db, args, for_update=True), expected)
        _require_source_scope(db, args)
        base._require_product_snapshot_unchanged(before, base._product_snapshot(db, **snapshot_args))
        if _preservation_snapshot(db, args) != preserved:
            base._stop("PRODUCT_STATE_CHANGED")
        candidate = RuntimeBindingService.begin(db, **snapshot_args,
            runtime_type="DIFY", credential_ref=args.expected_active_credential_ref)
        candidate_id, generation = candidate.binding_id, candidate.runtime_generation_id
        try:
            db.commit()
        except Exception:
            return {"status": "RECOVERY_REQUIRED", "error": "BEGIN_COMMIT_UNCERTAIN",
                "binding_id": str(candidate_id), "runtime_generation_id": generation,
                "runtime_dataset_id": None, "recovery": recovery,
                "nas_operation_id": _optional_id(args.nas_operation_id), "drive_operation_id": _optional_id(args.drive_operation_id)}
    dataset_id = None
    activation_attempted = False
    try:
        provisioned = target.provision_dataset(knowledge_base_id=args.knowledge_base_id,
            runtime_generation_id=generation)
        dataset_id = provisioned.runtime_dataset_id
        if dataset_id == args.expected_active_dataset_id:
            base._stop("DATASET_ID_REUSED")
        target.validate_existing_provisioned_dataset(knowledge_base_id=args.knowledge_base_id,
            runtime_generation_id=generation, runtime_dataset_id=dataset_id)
        with session_factory() as db:
            base._preflight_target(db, args, for_update=True)
            rows = base._load_bindings(db, args, for_update=True)
            _require_active(rows, expected, candidate_id)
            if any(row.runtime_dataset_id == dataset_id for row in rows):
                base._stop("DATASET_ID_REUSED")
            _require_source_scope(db, args)
            base._require_secret_metadata(db, tenant_id=args.tenant_id,
                credential_ref=args.expected_active_credential_ref)
            source.validate_existing_dataset(runtime_dataset_id=args.expected_active_dataset_id,
                expected_name=source_name)
            base._require_product_snapshot_unchanged(before, base._product_snapshot(db, **snapshot_args))
            if _preservation_snapshot(db, args) != preserved:
                base._stop("PRODUCT_STATE_CHANGED")
            activation_attempted = True
            RuntimeBindingService.activate(db, tenant_id=args.tenant_id, binding_id=candidate_id,
                runtime_dataset_id=dataset_id, credential_ref=args.expected_active_credential_ref,
                validated_at=datetime.now(timezone.utc))
            base._require_product_snapshot_unchanged(before, base._product_snapshot(db, **snapshot_args))
            if _preservation_snapshot(db, args) != preserved:
                base._stop("PRODUCT_STATE_CHANGED")
            db.commit()
        _replay_whole_kb(args, session_factory, manifest, preserved, candidate_id, generation, dataset_id)
    except Exception as exc:
        ambiguous = activation_attempted or (isinstance(exc, RuntimeAdapterError)
            and base._failure_disposition(exc.code) == "KEEP_PROVISIONING")
        failed = False
        if not ambiguous:
            try:
                with session_factory() as db:
                    RuntimeBindingService.fail(db, tenant_id=args.tenant_id, binding_id=candidate_id,
                        code=RuntimeBindingFailureCode.VALIDATION_FAILED)
                    db.commit()
                    failed = True
            except Exception:
                pass
        return {"status": "FAILED" if failed else "RECOVERY_REQUIRED",
            "error": str(exc) if isinstance(exc, base.RebuildStop) else "MIGRATION_FAILED",
            "binding_id": str(candidate_id), "runtime_generation_id": generation,
            "runtime_dataset_id": dataset_id, "recovery": recovery,
            "nas_operation_id": _optional_id(args.nas_operation_id), "drive_operation_id": _optional_id(args.drive_operation_id)}
    return {"status": "WHOLE_KB_REPLAY_COMPLETE_PENDING_WEB_ACCEPTANCE", "binding_id": str(candidate_id),
        "runtime_generation_id": generation, "runtime_dataset_id": dataset_id,
        "target_profile": args.target_profile, "source_id": _optional_id(args.source_id), "recovery": recovery,
        "nas_operation_id": _optional_id(args.nas_operation_id), "drive_operation_id": _optional_id(args.drive_operation_id)}


def _parser():
    parser = base._parser()
    parser.description = __doc__
    parser.add_argument("--upload-only-count", type=int)
    parser.add_argument("--source-id", type=base._uuid)
    parser.add_argument("--nas-source-id", type=base._uuid)
    parser.add_argument("--nas-operation-id", type=base._uuid)
    parser.add_argument("--drive-operation-id", type=base._uuid)
    parser.add_argument("--expected-source-profile", required=True, choices=("economy", "multilingual-v1"))
    parser.add_argument("--target-profile", required=True, choices=("economy", "multilingual-v1"))
    parser.add_argument("--verified-recovery-receipt", required=True)
    parser.add_argument("--recovery-receipt-sha256", required=True)
    parser.add_argument("--embedding-base-url")
    return parser


def main():
    try:
        result = migrate(_parser().parse_args())
    except base.RebuildStop as exc:
        result = {"status": "FAILED", "error": str(exc)}
    except Exception:
        result = {"status": "FAILED", "error": "MIGRATION_PREFLIGHT_FAILED"}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "WHOLE_KB_REPLAY_COMPLETE_PENDING_WEB_ACCEPTANCE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
