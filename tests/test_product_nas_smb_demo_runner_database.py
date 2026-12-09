from __future__ import annotations

import importlib.util
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.auth import ExternalIdentity
from app.context_services import AIBoxIdentityContext
from app.models import (
    CitationEvidenceMapping,
    Department,
    Document,
    DocumentVersion,
    Event,
    KnowledgeAclEntry,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    KnowledgeSourceItem,
    KnowledgeSourceSyncState,
    Tenant,
    TenantMembership,
    User,
    secret_records,
)


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "scripts" / "product-nas-smb-demo.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location(
        "product_nas_smb_demo_runner_database", RUNNER_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _database_url() -> str:
    return (
        "postgresql+psycopg://"
        f"{os.environ.get('POSTGRES_USER', 'aibox')}:{os.environ['POSTGRES_PASSWORD']}"
        f"@{os.environ.get('POSTGRES_HOST', 'localhost')}:{os.environ.get('POSTGRES_PORT', '5432')}"
        f"/{os.environ.get('POSTGRES_DB', 'aibox')}"
    )


ENGINE = create_engine(_database_url(), pool_pre_ping=True)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


def _identity(subject: str) -> ExternalIdentity:
    return ExternalIdentity(
        provider="KEYCLOAK",
        issuer="https://identity.example.test/realms/aibox",
        subject=subject,
        username=subject,
        email=None,
        assurance="STANDARD",
    )


def _seed(db: Session):
    tenant = Tenant(name="NAS scope tenant", status="ACTIVE")
    owner_user = User(primary_display_name="Owner", status="ACTIVE")
    denied_user = User(primary_display_name="Denied candidate", status="ACTIVE")
    db.add_all([tenant, owner_user, denied_user])
    db.flush()
    department = Department(tenant_id=tenant.tenant_id, name="Support", status="ACTIVE")
    base = KnowledgeBase(tenant_id=tenant.tenant_id, name="NAS", status="ACTIVE")
    db.add_all([department, base])
    db.flush()
    owner = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=owner_user.user_id,
        membership_status="ACTIVE",
    )
    denied = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=denied_user.user_id,
        department_id=department.department_id,
        membership_status="ACTIVE",
    )
    db.add_all([owner, denied])
    db.flush()
    now = datetime.now(timezone.utc)
    credential_ref = uuid4()
    db.execute(
        secret_records.insert().values(
            secret_id=credential_ref,
            tenant_id=tenant.tenant_id,
            secret_type="DIFY_DATASET_SERVICE_TOKEN",
            status="ACTIVE",
            key_version="v1",
            ciphertext=b"fixture",
            data_nonce=b"fixture",
            wrapped_dek=b"fixture",
            wrap_nonce=b"fixture",
            created_at=now,
            updated_at=now,
        )
    )
    binding = KnowledgeRuntimeBinding(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        runtime_type="DIFY",
        runtime_generation_id="generation-1",
        runtime_dataset_id="dataset-1",
        credential_ref=credential_ref,
        status="ACTIVE",
        last_validated_at=now,
    )
    document = Document(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        title="NAS document",
        created_by_membership_id=owner.membership_id,
        lifecycle_status="ACTIVE",
    )
    db.add_all([binding, document])
    db.flush()
    version = DocumentVersion(
        document_id=document.document_id,
        version_number=1,
        content_hash="a" * 64,
        readiness_status="READY",
        active_from=now,
    )
    db.add(version)
    db.flush()
    document.active_document_version_id = version.document_version_id
    db.add(
        KnowledgeRuntimeMapping(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=base.knowledge_base_id,
            document_id=document.document_id,
            document_version_id=version.document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-1",
            runtime_dataset_id="dataset-1",
            runtime_document_id="document-1",
            status="READY",
            last_validated_at=now,
        )
    )
    db.commit()
    denied_context = AIBoxIdentityContext(
        external_identity=_identity("denied"),
        user=denied_user,
        membership=denied,
        tenant=tenant,
        roles=[],
    )
    target = type("Target", (), {"denied_context": denied_context, "knowledge_base": base})()
    return tenant, owner, denied, department, base, document, target


@pytest.mark.parametrize(
    ("subject_type", "document_level"),
    [
        ("MEMBERSHIP", False),
        ("DEPARTMENT", False),
        ("TENANT", False),
        ("MEMBERSHIP", True),
        ("DEPARTMENT", True),
    ],
)
def test_zero_role_actor_with_effective_acl_is_rejected(
    subject_type: str,
    document_level: bool,
) -> None:
    runner = _load_runner()
    with Session(ENGINE, expire_on_commit=False) as db:
        tenant, owner, denied, department, base, document, target = _seed(db)
        values: dict[str, object] = {
            "tenant_id": tenant.tenant_id,
            "knowledge_base_id": base.knowledge_base_id,
            "document_id": document.document_id if document_level else None,
            "subject_type": subject_type,
            "created_by_membership_id": owner.membership_id,
        }
        if subject_type == "MEMBERSHIP":
            values["membership_id"] = denied.membership_id
        elif subject_type == "DEPARTMENT":
            values["department_id"] = department.department_id
        db.add(KnowledgeAclEntry(**values))
        db.commit()

        with pytest.raises(
            runner.NasSmbDemoError,
            match="NAS_DEMO_DENIED_ACTOR_NOT_DENIED",
        ):
            runner._validate_denied_actor_effective_scope(
                db,
                context=target.denied_context,
                knowledge_base_id=target.knowledge_base.knowledge_base_id,
            )


def test_zero_role_actor_without_matching_acl_is_exactly_denied() -> None:
    runner = _load_runner()
    with Session(ENGINE, expire_on_commit=False) as db:
        *_unused, target = _seed(db)
        runner._validate_denied_actor_effective_scope(
            db,
            context=target.denied_context,
            knowledge_base_id=target.knowledge_base.knowledge_base_id,
        )


def test_recovery_qna_actor_with_existing_direct_acl_is_authorized() -> None:
    runner = _load_runner()
    with Session(ENGINE, expire_on_commit=False) as db:
        tenant, owner, _denied, _department, base, document, seeded = _seed(db)
        db.add(
            KnowledgeAclEntry(
                tenant_id=tenant.tenant_id,
                knowledge_base_id=base.knowledge_base_id,
                document_id=document.document_id,
                subject_type="MEMBERSHIP",
                membership_id=owner.membership_id,
                created_by_membership_id=owner.membership_id,
            )
        )
        db.commit()
        owner_context = AIBoxIdentityContext(
            external_identity=_identity("owner"),
            user=db.get(User, owner.user_id),
            membership=owner,
            tenant=tenant,
            roles=[],
        )
        target = type(
            "RecoveryTarget",
            (),
            {
                "tenant": tenant,
                "knowledge_base": base,
                "owner_context": owner_context,
                "qna_context": owner_context,
                "denied_context": seeded.denied_context,
            },
        )()

        proof = runner._validate_recovery_actor_authority(db, target=target)

        assert len(proof.qna_scope_fingerprint) == 64
        assert proof.qna_actor_fingerprint != proof.denied_actor_fingerprint


def test_confirmed_delete_recovery_state_requires_terminal_product_graph() -> None:
    runner = _load_runner()
    now = datetime.now(timezone.utc)
    with Session(ENGINE, expire_on_commit=False) as db:
        tenant, owner, _denied, _department, base, first_document, _target = _seed(db)
        source = KnowledgeSource(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=base.knowledge_base_id,
            source_type="NAS_SMB",
            source_name="NAS",
            health_status="HEALTHY",
            freshness_status="CURRENT",
        )
        db.add(source)
        db.flush()
        first_document.source_id = source.source_id
        base_paths = sorted(runner._CURRENT_SOURCE_BASE_PATHS)
        active_documents = [first_document]
        for index in range(2):
            document = Document(
                tenant_id=tenant.tenant_id,
                knowledge_base_id=base.knowledge_base_id,
                source_id=source.source_id,
                title=f"NAS {index}",
                created_by_membership_id=owner.membership_id,
                lifecycle_status="ACTIVE",
            )
            db.add(document)
            db.flush()
            version = DocumentVersion(
                document_id=document.document_id,
                version_number=1,
                content_hash=f"{index + 2}" * 64,
                readiness_status="READY",
                active_from=now,
            )
            db.add(version)
            db.flush()
            document.active_document_version_id = version.document_version_id
            mapping = KnowledgeRuntimeMapping(
                tenant_id=tenant.tenant_id,
                knowledge_base_id=base.knowledge_base_id,
                document_id=document.document_id,
                document_version_id=version.document_version_id,
                runtime_type="DIFY",
                runtime_generation_id="generation-1",
                runtime_dataset_id="dataset-1",
                runtime_document_id=f"document-{index + 2}",
                status="READY",
                last_validated_at=now,
            )
            db.add(mapping)
            db.flush()
            db.add(
                CitationEvidenceMapping(
                    runtime_mapping_id=mapping.mapping_id,
                    runtime_segment_id=f"segment-{index + 2}",
                    locator_json={"page": 1},
                    content_hash=f"{index + 2}" * 64,
                )
            )
            active_documents.append(document)

        first_mapping = db.scalar(
            runner.select(KnowledgeRuntimeMapping).where(
                KnowledgeRuntimeMapping.document_id == first_document.document_id
            )
        )
        db.add(
            CitationEvidenceMapping(
                runtime_mapping_id=first_mapping.mapping_id,
                runtime_segment_id="segment-1",
                locator_json={"page": 1},
                content_hash="1" * 64,
            )
        )
        for path, document in zip(base_paths, active_documents, strict=True):
            db.add(
                KnowledgeSourceItem(
                    tenant_id=tenant.tenant_id,
                    source_id=source.source_id,
                    source_item_id=path,
                    document_id=document.document_id,
                    source_path=path,
                    source_version=f"sha256:{str(document.document_id).replace('-', '')}",
                    source_modified_at=now,
                    mime_type="application/pdf",
                    last_seen_at=now,
                    status="ACTIVE",
                )
            )

        transient = Document(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=base.knowledge_base_id,
            source_id=source.source_id,
            title="Removed transient",
            created_by_membership_id=owner.membership_id,
            lifecycle_status="DELETED",
        )
        db.add(transient)
        db.flush()
        transient_version = DocumentVersion(
            document_id=transient.document_id,
            version_number=1,
            content_hash="f" * 64,
            readiness_status="READY",
            active_from=now,
            retired_at=now,
        )
        db.add(transient_version)
        db.flush()
        retired_mapping = KnowledgeRuntimeMapping(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=base.knowledge_base_id,
            document_id=transient.document_id,
            document_version_id=transient_version.document_version_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-1",
            runtime_dataset_id="dataset-1",
            runtime_document_id="document-transient",
            status="RETIRED",
            last_validated_at=now,
        )
        db.add(retired_mapping)
        transient_item = KnowledgeSourceItem(
            tenant_id=tenant.tenant_id,
            source_id=source.source_id,
            source_item_id="transient",
            document_id=transient.document_id,
            source_path=runner._CURRENT_SOURCE_TRANSIENT_PATH,
            source_version="sha256:" + "f" * 64,
            source_modified_at=now,
            mime_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
            last_seen_at=now,
            status="DELETED",
        )
        db.add(transient_item)
        db.add(
            KnowledgeSourceSyncState(
                tenant_id=tenant.tenant_id,
                source_id=source.source_id,
                scope_kind="SMB_SHARE",
                scope_ref="cifs://127.0.0.1:14445/aibox-demo-nas",
                change_cursor="generation-6",
                sync_generation=6,
                status="HEALTHY",
                last_successful_sync_at=now,
                last_error_code=None,
            )
        )
        db.flush()
        for generation in range(1, 7):
            payload = {
                "sync_generation": generation,
                "processed_files": 3,
                "ready_files": 0,
                "unchanged_files": 3,
                "skipped_files": 0,
                "reconcile_required": 1 if generation == 6 else 0,
                "status": "DEGRADED" if generation == 6 else "HEALTHY",
            }
            db.add(
                Event(
                    tenant_id=tenant.tenant_id,
                    event_type="knowledge_source.sync_completed",
                    resource_type="knowledge_source",
                    resource_id=str(source.source_id),
                    occurred_at=now,
                    payload=payload,
                )
            )
        db.add_all(
            [
                Event(
                    tenant_id=tenant.tenant_id,
                    event_type="knowledge_source.item_delete_confirmed",
                    resource_type="knowledge_source_item",
                    resource_id=str(transient_item.source_item_mapping_id),
                    occurred_at=now,
                    payload={"source_type": "NAS_SMB", "status": "DELETED"},
                ),
                Event(
                    tenant_id=tenant.tenant_id,
                    event_type="document.cleanup_succeeded",
                    resource_type="document",
                    resource_id=str(transient.document_id),
                    occurred_at=now,
                    payload={"retired_mapping_count": 1, "status": "DELETED"},
                ),
            ]
        )
        db.commit()

        target = type("Target", (), {"tenant": tenant, "source": source})()
        snapshot = runner._snapshot(db, target)
        historical = runner._ConfirmedDeleteHistoricalEvidence(
            prior_receipt_sha256="a" * 64,
            prior_phase_chain_fingerprint="b" * 64,
            failed_receipt_sha256="c" * 64,
            failed_recovery_attempt_1_source_sha="d" * 40,
            failed_recovery_attempt_1_receipt_sha256="d" * 64,
            failed_recovery_attempt_2_source_sha="e" * 40,
            failed_recovery_attempt_2_receipt_sha256="e" * 64,
            base_version_aggregate=runner._base_version_aggregate(snapshot),
            prior_transient_version_digest=runner._sha256_json(
                str(transient_version.document_version_id)
            ),
        )
        proof = runner._validate_confirmed_delete_recovery_state(
            db,
            target=target,
            snapshot=snapshot,
            historical=historical,
        )
        assert proof.snapshot.generation == 6
        assert proof.gen6_sync_event_payload_sha256 == runner._sha256_json(
            {
                "sync_generation": 6,
                "processed_files": 3,
                "ready_files": 0,
                "unchanged_files": 3,
                "skipped_files": 0,
                "reconcile_required": 1,
                "status": "DEGRADED",
            }
        )

        evidence = db.scalar(
            runner.select(CitationEvidenceMapping).where(
                CitationEvidenceMapping.runtime_mapping_id == first_mapping.mapping_id
            )
        )
        evidence.locator_json = {"page": 2}
        evidence.content_hash = "e" * 64
        db.flush()
        changed_proof = runner._validate_confirmed_delete_recovery_state(
            db,
            target=target,
            snapshot=runner._snapshot(db, target),
            historical=historical,
        )
        assert (
            changed_proof.terminal_state_fingerprint
            != proof.terminal_state_fingerprint
        )

        transient.lifecycle_status = "ACTIVE"
        db.flush()
        with pytest.raises(
            runner.NasSmbDemoError,
            match="NAS_DEMO_RECOVERY_STATE_INVALID",
        ):
            runner._validate_confirmed_delete_recovery_state(
                db,
                target=target,
                snapshot=snapshot,
                historical=historical,
            )
