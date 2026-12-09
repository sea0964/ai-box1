from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Document,
    DocumentVersion,
    KnowledgeAclEntry,
    KnowledgeSourceItem,
    KnowledgeSource,
    KnowledgeSourceAclPolicy,
    KnowledgeSourceAclPolicySubject,
    KnowledgeSourceAclGrantProvenance,
)


class ExternalSourceDocumentError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("External source document preparation failed.")


@dataclass(frozen=True)
class ExternalSourceDocumentContext:
    tenant_id: UUID
    source_id: UUID
    knowledge_base_id: UUID
    actor_membership_id: UUID


@dataclass(frozen=True)
class ExternalSourceObject:
    source_item_id: str
    source_path: str
    source_version: str
    source_modified_at: datetime
    media_type: str
    title: str
    content_hash: str


class ExternalSourceDocumentService:
    @staticmethod
    def prepare_version(
        db: Session,
        *,
        context: ExternalSourceDocumentContext,
        source_object: ExternalSourceObject,
    ) -> tuple[DocumentVersion, bool]:
        try:
            # Same Source lock/order as policy activation and revocation. Never let
            # a concurrent sync publish a creator grant under an effective policy.
            source = db.scalar(
                select(KnowledgeSource)
                .where(
                    KnowledgeSource.tenant_id == context.tenant_id,
                    KnowledgeSource.source_id == context.source_id,
                    KnowledgeSource.knowledge_base_id == context.knowledge_base_id,
                )
                .with_for_update()
            )
            if source is None:
                raise ExternalSourceDocumentError("TARGET_NOT_FOUND")
            policy = None
            if source.source_type == "NAS_SMB":
                policy = db.scalar(
                    select(KnowledgeSourceAclPolicy).where(
                        KnowledgeSourceAclPolicy.tenant_id == context.tenant_id,
                        KnowledgeSourceAclPolicy.source_id == context.source_id,
                        KnowledgeSourceAclPolicy.status.in_(("ACTIVE", "REVOKED")),
                    )
                )
            item = db.scalar(
                select(KnowledgeSourceItem)
                .where(
                    KnowledgeSourceItem.tenant_id == context.tenant_id,
                    KnowledgeSourceItem.source_id == context.source_id,
                    KnowledgeSourceItem.source_item_id == source_object.source_item_id,
                )
                .with_for_update()
            )
            if item is None:
                document = Document(
                    tenant_id=context.tenant_id,
                    knowledge_base_id=context.knowledge_base_id,
                    source_id=context.source_id,
                    title=source_object.title,
                    lifecycle_status="ACTIVE",
                    created_by_membership_id=context.actor_membership_id,
                )
                db.add(document)
                db.flush()
                item = KnowledgeSourceItem(
                    tenant_id=context.tenant_id,
                    source_id=context.source_id,
                    source_item_id=source_object.source_item_id,
                    document_id=document.document_id,
                    source_path=source_object.source_path,
                    source_version=source_object.source_version,
                    source_modified_at=source_object.source_modified_at,
                    mime_type=source_object.media_type,
                    last_seen_at=datetime.now(timezone.utc),
                    status="ACTIVE",
                )
                db.add(item)
                if policy is None:
                    db.add(
                        KnowledgeAclEntry(
                            tenant_id=context.tenant_id,
                            knowledge_base_id=context.knowledge_base_id,
                            document_id=document.document_id,
                            subject_type="MEMBERSHIP",
                            membership_id=context.actor_membership_id,
                            created_by_membership_id=context.actor_membership_id,
                        )
                    )
                elif policy.status == "ACTIVE":
                    subjects = tuple(
                        db.scalars(
                            select(KnowledgeSourceAclPolicySubject).where(
                                KnowledgeSourceAclPolicySubject.tenant_id
                                == context.tenant_id,
                                KnowledgeSourceAclPolicySubject.policy_id
                                == policy.policy_id,
                            )
                        )
                    )
                    if not subjects:
                        raise ExternalSourceDocumentError("SOURCE_ACL_PROVENANCE_DRIFT")
                    for subject in subjects:
                        grant = KnowledgeAclEntry(
                            tenant_id=context.tenant_id,
                            knowledge_base_id=context.knowledge_base_id,
                            document_id=document.document_id,
                            subject_type=subject.subject_type,
                            membership_id=subject.membership_id,
                            department_id=subject.department_id,
                            role_id=subject.role_id,
                            created_by_membership_id=context.actor_membership_id,
                        )
                        db.add(grant)
                        db.flush()
                        db.add(
                            KnowledgeSourceAclGrantProvenance(
                                tenant_id=context.tenant_id,
                                source_id=context.source_id,
                                policy_id=policy.policy_id,
                                document_id=document.document_id,
                                acl_entry_id=grant.acl_entry_id,
                                kind="SOURCE_POLICY_MANAGED",
                            )
                        )
                # REVOKED remains authoritative: ingestion may continue without grants.
                versions: tuple[DocumentVersion, ...] = ()
            else:
                if item.status == "DELETED":
                    raise ExternalSourceDocumentError(
                        "SOURCE_ITEM_RECREATE_OUT_OF_SCOPE"
                    )
                document = db.scalar(
                    select(Document)
                    .where(
                        Document.tenant_id == context.tenant_id,
                        Document.document_id == item.document_id,
                        Document.knowledge_base_id == context.knowledge_base_id,
                        Document.source_id == context.source_id,
                        Document.lifecycle_status == "ACTIVE",
                    )
                    .with_for_update()
                )
                if document is None:
                    raise ExternalSourceDocumentError("TARGET_NOT_FOUND")
                versions = tuple(
                    db.scalars(
                        select(DocumentVersion)
                        .where(DocumentVersion.document_id == document.document_id)
                        .order_by(DocumentVersion.version_number.desc())
                        .with_for_update()
                    )
                )
                latest = versions[0] if versions else None
                if (
                    latest is not None
                    and latest.content_hash == source_object.content_hash
                    and latest.readiness_status == "READY"
                    and document.active_document_version_id
                    == latest.document_version_id
                ):
                    ExternalSourceDocumentService._refresh_metadata(
                        item, document, source_object
                    )
                    db.commit()
                    return latest, True

            latest = versions[0] if versions else None
            if latest is not None and latest.content_hash == source_object.content_hash:
                version = latest
                if version.readiness_status == "FAILED":
                    version.readiness_status = "PROCESSING"
                    version.source_version = source_object.source_version
            else:
                version = DocumentVersion(
                    document_id=document.document_id,
                    version_number=(latest.version_number + 1 if latest else 1),
                    source_version=source_object.source_version,
                    content_hash=source_object.content_hash,
                    readiness_status="PROCESSING",
                )
                db.add(version)
            ExternalSourceDocumentService._refresh_metadata(
                item, document, source_object
            )
            db.commit()
            return version, False
        except ExternalSourceDocumentError:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise ExternalSourceDocumentError("PERSISTENCE_FAILED") from None

    @staticmethod
    def _refresh_metadata(
        item: KnowledgeSourceItem,
        document: Document,
        source_object: ExternalSourceObject,
    ) -> None:
        item.source_path = source_object.source_path
        item.source_version = source_object.source_version
        item.source_modified_at = source_object.source_modified_at
        item.mime_type = source_object.media_type
        item.last_seen_at = datetime.now(timezone.utc)
        item.status = "ACTIVE"
        document.title = source_object.title
