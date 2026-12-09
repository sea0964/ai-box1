from __future__ import annotations

import hashlib
import uuid
import zipfile
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import BinaryIO

from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from app.export_artifact import (
    ARTIFACT_SCHEMA_VERSION,
    CUSTOMER_EXPORT_FORMAT,
    ArtifactEntry,
    ArtifactGenerationError,
    DownloadArtifact,
    canonical_json_bytes,
    canonical_ndjson,
    new_anonymous_spool,
    require_release_identity,
    safe_zip_info,
    verify_customer_export_zip,
    write_zip_bytes,
)
from app.models import (
    ComplianceEvidenceRecord,
    Conversation,
    Department,
    Deployment,
    Document,
    DocumentVersion,
    Event,
    Instance,
    KnowledgeAclEntry,
    KnowledgeBase,
    KnowledgeSource,
    LineChannelBinding,
    MembershipRole,
    Message,
    MessageCitation,
    ModelProviderComplianceMetadata,
    Role,
    Tenant,
    TenantMembership,
    UploadedFile,
    User,
    secret_records,
)
from app.original_file_store import OriginalFileStore


class ExportContextUnavailable(ArtifactGenerationError):
    pass


_PROJECTIONS: tuple[tuple[str, object, tuple[str, ...]], ...] = (
    ("tenant", Tenant, ("tenant_id", "name", "status", "created_at", "updated_at")),
    (
        "deployment",
        Deployment,
        (
            "deployment_id", "tenant_id", "deployment_mode", "compliance_profile",
            "compliance_policy_version", "environment", "lifecycle_status", "health_status",
            "platform_version", "created_at", "updated_at",
        ),
    ),
    (
        "instances",
        Instance,
        (
            "instance_id", "tenant_id", "deployment_id", "instance_type", "hostname",
            "runtime_role", "lifecycle_status", "health_status", "gateway_version",
            "last_heartbeat_at", "external_resource_ref", "created_at", "updated_at",
        ),
    ),
    ("users", User, ("user_id", "primary_display_name", "status", "created_at", "updated_at")),
    ("departments", Department, ("department_id", "tenant_id", "name", "status", "created_at")),
    ("roles", Role, ("role_id", "tenant_id", "name", "status", "created_at")),
    (
        "tenant_memberships",
        TenantMembership,
        (
            "membership_id", "tenant_id", "user_id", "department_id", "membership_status",
            "created_at", "updated_at",
        ),
    ),
    ("membership_roles", MembershipRole, ("tenant_id", "membership_id", "role_id")),
    (
        "line_channel_bindings",
        LineChannelBinding,
        (
            "binding_id", "tenant_id", "line_provider_id", "line_channel_id", "line_destination",
            "channel_secret_ref", "channel_access_token_ref", "status", "last_validated_at",
            "last_error", "created_at", "updated_at",
        ),
    ),
    (
        "knowledge_bases",
        KnowledgeBase,
        (
            "knowledge_base_id", "tenant_id", "name", "status", "default_acl_scope",
            "created_at", "updated_at",
        ),
    ),
    (
        "knowledge_sources",
        KnowledgeSource,
        (
            "source_id", "tenant_id", "knowledge_base_id", "source_type", "source_name",
            "credential_ref", "health_status", "freshness_status", "created_at", "updated_at",
        ),
    ),
    (
        "documents",
        Document,
        (
            "document_id", "tenant_id", "knowledge_base_id", "source_id", "title",
            "lifecycle_status", "active_document_version_id", "created_by_membership_id",
            "created_at", "updated_at",
        ),
    ),
    (
        "document_versions",
        DocumentVersion,
        (
            "document_version_id", "document_id", "version_number", "source_version",
            "content_hash", "readiness_status", "active_from", "retired_at", "created_at",
        ),
    ),
    (
        "uploaded_files",
        UploadedFile,
        (
            "uploaded_file_id", "tenant_id", "document_id", "document_version_id",
            "original_filename", "mime_type", "size_bytes", "sha256", "retention_until",
            "deleted_at", "created_at",
        ),
    ),
    (
        "knowledge_acl_entries",
        KnowledgeAclEntry,
        (
            "acl_entry_id", "tenant_id", "knowledge_base_id", "document_id", "subject_type",
            "membership_id", "department_id", "role_id", "status", "created_by_membership_id",
            "created_at", "updated_at", "revoked_at",
        ),
    ),
    (
        "conversations",
        Conversation,
        (
            "conversation_id", "tenant_id", "owner_membership_id", "origin_channel",
            "visibility", "status", "created_at", "updated_at",
        ),
    ),
    (
        "messages",
        Message,
        (
            "message_id", "tenant_id", "conversation_id", "ordinal", "role", "membership_id",
            "channel", "content", "answer_status", "trace_id", "created_at",
        ),
    ),
    (
        "message_citations",
        MessageCitation,
        (
            "citation_id", "tenant_id", "message_id", "message_role", "ordinal", "document_id",
            "document_version_id", "source_id", "locator_json", "display_snapshot_json",
            "source_snapshot_json", "created_at",
        ),
    ),
    (
        "events",
        Event,
        (
            "event_id", "event_type", "schema_version", "occurred_at", "tenant_id",
            "deployment_id", "instance_id", "actor_type", "actor_id", "source", "severity",
            "sensitivity", "trace_id", "correlation_id", "resource_type", "resource_id",
            "payload",
        ),
    ),
    (
        "model_provider_compliance_metadata",
        ModelProviderComplianceMetadata,
        (
            "provider_metadata_id", "tenant_id", "deployment_id", "provider_type", "model_ref",
            "origin", "model_origin", "processing_region", "processing_jurisdiction",
            "storage_region", "storage_jurisdiction", "dr_region", "dr_jurisdiction",
            "eligible_tw_gov", "evidence_version", "evidence_ref", "evidence_verified_at",
            "provider_ownership_evidence_ref", "provider_ownership_assessment",
            "collaborator_ownership_evidence_refs", "collaborator_ownership_assessment",
            "system_log_audit_evidence_ref", "cloud_sla_evidence_ref", "rpo_evidence_ref",
            "data_use_terms_evidence_ref", "enabled", "created_at", "updated_at",
        ),
    ),
    (
        "compliance_evidence_records",
        ComplianceEvidenceRecord,
        (
            "evidence_record_id", "tenant_id", "deployment_id", "evidence_type",
            "policy_version", "source_commit_sha", "release_version", "artifact_sha256",
            "evidence_ref", "evidence_date", "valid_until", "assessment_assessor",
            "assessment_scope", "assessment_status", "verified_at", "created_at",
        ),
    ),
)


def _order_column(model: object):
    primary_keys = model.__table__.primary_key.columns  # type: ignore[attr-defined]
    return tuple(primary_keys)


def _rows(db: Session, model: object, fields: Sequence[str], *criteria: object) -> list[dict[str, object]]:
    columns = [getattr(model, field).label(field) for field in fields]
    statement = select(*columns).where(*criteria).order_by(*_order_column(model))
    return [dict(row) for row in db.execute(statement).mappings()]


def _begin_read_snapshot(db: Session) -> None:
    bind = db.get_bind()
    if bind.dialect.name == "postgresql":
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))


class CustomerDataExportService:
    def __init__(
        self,
        *,
        session_factory: Callable[[], Session],
        file_store: OriginalFileStore,
    ) -> None:
        self._session_factory = session_factory
        self._file_store = file_store

    def generate(
        self,
        *,
        tenant_id: uuid.UUID,
        configured_deployment_mode: str,
        source_commit_sha: str | None,
        release_version: str,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> DownloadArtifact:
        commit_sha = require_release_identity(
            source_commit_sha=source_commit_sha,
            release_version=release_version,
        )
        clock_value = clock()
        if clock_value.tzinfo is None or clock_value.utcoffset() is None:
            raise ArtifactGenerationError("Export trusted time is unavailable.")
        generated_at = clock_value.astimezone(timezone.utc)
        export_id = uuid.uuid4()
        spool = new_anonymous_spool()
        try:
            with self._session_factory() as db:
                _begin_read_snapshot(db)
                deployments = list(
                    db.execute(
                        select(Deployment).where(
                            Deployment.tenant_id == tenant_id,
                            Deployment.deployment_mode == configured_deployment_mode,
                            Deployment.lifecycle_status != "RETIRED",
                        )
                    ).scalars()
                )
                if len(deployments) != 1:
                    raise ExportContextUnavailable("Current deployment is unavailable.")
                deployment = deployments[0]
                entries, manifest = self._write_export(
                    db,
                    spool=spool,
                    tenant_id=tenant_id,
                    deployment=deployment,
                    export_id=export_id,
                    generated_at=generated_at,
                    source_commit_sha=commit_sha,
                    release_version=release_version,
                )
            size_bytes, digest = verify_customer_export_zip(
                spool,
                expected_entries=entries,
                expected_manifest=manifest,
            )
            return DownloadArtifact(
                artifact_id=export_id,
                media_type="application/zip",
                filename="aibox-customer-data-export-v1.zip",
                size_bytes=size_bytes,
                sha256=digest,
                generated_at=generated_at,
                deployment_id=deployment.deployment_id,
                stream=spool,
            )
        except Exception:
            spool.close()
            raise

    def _write_export(
        self,
        db: Session,
        *,
        spool: BinaryIO,
        tenant_id: uuid.UUID,
        deployment: Deployment,
        export_id: uuid.UUID,
        generated_at: datetime,
        source_commit_sha: str,
        release_version: str,
    ) -> tuple[list[ArtifactEntry], dict[str, object]]:
        entries: list[ArtifactEntry] = []
        object_counts: dict[str, int] = {}
        uploaded_files: list[UploadedFile] = []
        with zipfile.ZipFile(spool, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
            for category, model, fields in _PROJECTIONS:
                criteria: list[object]
                if model is Tenant:
                    criteria = [Tenant.tenant_id == tenant_id]
                elif model is Deployment:
                    criteria = [Deployment.deployment_id == deployment.deployment_id]
                elif model is Instance:
                    criteria = [
                        Instance.tenant_id == tenant_id,
                        Instance.deployment_id == deployment.deployment_id,
                    ]
                elif model is User:
                    membership_user_ids = select(TenantMembership.user_id).where(
                        TenantMembership.tenant_id == tenant_id
                    )
                    criteria = [User.user_id.in_(membership_user_ids)]
                elif model is DocumentVersion:
                    tenant_documents = select(Document.document_id).where(Document.tenant_id == tenant_id)
                    criteria = [DocumentVersion.document_id.in_(tenant_documents)]
                elif model is Event:
                    criteria = [
                        Event.tenant_id == tenant_id,
                        or_(Event.deployment_id.is_(None), Event.deployment_id == deployment.deployment_id),
                    ]
                elif model in {ModelProviderComplianceMetadata, ComplianceEvidenceRecord}:
                    criteria = [
                        model.tenant_id == tenant_id,
                        model.deployment_id == deployment.deployment_id,
                    ]
                else:
                    criteria = [model.tenant_id == tenant_id]
                rows = _rows(db, model, fields, *criteria)
                path = f"data/{category}.ndjson"
                entries.append(write_zip_bytes(archive, path=path, payload=canonical_ndjson(rows)))
                object_counts[category] = len(rows)

                if model is UploadedFile:
                    uploaded_files = list(
                        db.execute(
                            select(UploadedFile)
                            .where(UploadedFile.tenant_id == tenant_id)
                            .order_by(UploadedFile.uploaded_file_id)
                        ).scalars()
                    )

            secret_fields = ("secret_id", "secret_type", "status", "key_version")
            secret_rows = [
                dict(row)
                for row in db.execute(
                    select(*(secret_records.c[field].label(field) for field in secret_fields))
                    .where(secret_records.c.tenant_id == tenant_id)
                    .order_by(secret_records.c.secret_id)
                ).mappings()
            ]
            secret_path = "data/secret_metadata.ndjson"
            entries.append(
                write_zip_bytes(archive, path=secret_path, payload=canonical_ndjson(secret_rows))
            )
            object_counts["secret_metadata"] = len(secret_rows)

            original_count = 0
            for uploaded in uploaded_files:
                if uploaded.deleted_at is not None:
                    continue
                path = f"originals/{uploaded.uploaded_file_id}.bin"
                info = safe_zip_info(path)
                digest = hashlib.sha256()
                size_bytes = 0
                with self._file_store.open(uploaded.storage_key) as source, archive.open(info, "w") as target:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        if not isinstance(chunk, bytes):
                            raise ArtifactGenerationError("Original stream returned invalid data.")
                        size_bytes += len(chunk)
                        digest.update(chunk)
                        target.write(chunk)
                if size_bytes != uploaded.size_bytes or digest.hexdigest() != uploaded.sha256:
                    raise ArtifactGenerationError("Original file integrity validation failed.")
                entries.append(ArtifactEntry(path, size_bytes, digest.hexdigest()))
                original_count += 1
            object_counts["originals"] = original_count

            manifest = {
                "format": CUSTOMER_EXPORT_FORMAT,
                "export_version": 1,
                "schema_version": ARTIFACT_SCHEMA_VERSION,
                "export_id": str(export_id),
                "tenant_id": str(tenant_id),
                "deployment_id": str(deployment.deployment_id),
                "scope": "TENANT_CURRENT_DEPLOYMENT",
                "generated_at": generated_at.isoformat(),
                "source_commit_sha": source_commit_sha,
                "source_release": release_version,
                "data_categories": sorted(object_counts),
                "object_counts": object_counts,
                "entries": [entry.as_dict() for entry in entries],
                "exclusions": [
                    "identity_links",
                    "line_account_link_sessions",
                    "secret_ciphertext",
                    "wrapped_dek",
                    "secret_key_material",
                    "runtime_derived_state",
                ],
                "rebind_required": ["external_identity", "secret_credentials", "runtime"],
                "secret_recovery_material_included": False,
                "secret_rebind_required": True,
                "runtime_state_included": False,
                "runtime_rebuild_required": True,
            }
            archive.writestr(safe_zip_info("manifest.json"), canonical_json_bytes(manifest))
        return entries, manifest
