from __future__ import annotations

import os
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.auth import ExternalIdentity
from app.context_services import AIBoxIdentityContext
from app.document_status_service import (
    DocumentStatusService,
    DocumentVersionAccessDenied,
    DocumentVersionNotFound,
)
from app.models import (
    Department,
    Document,
    DocumentVersion,
    Event,
    KnowledgeAclEntry,
    KnowledgeBase,
    KnowledgeRuntimeMapping,
    MembershipRole,
    Role,
    Tenant,
    TenantMembership,
    User,
)


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


def identity(subject: str) -> ExternalIdentity:
    return ExternalIdentity(
        provider="KEYCLOAK",
        issuer="https://identity.example.test/realms/aibox",
        subject=subject,
        username=subject,
        email=None,
        assurance="STANDARD",
    )


def seed_status_target(session: Session) -> dict[str, object]:
    tenant = Tenant(name="Tenant A", status="ACTIVE")
    other_tenant = Tenant(name="Tenant B", status="ACTIVE")
    user = User(primary_display_name="User A", status="ACTIVE")
    other_user = User(primary_display_name="User B", status="ACTIVE")
    outsider_user = User(primary_display_name="Outsider", status="ACTIVE")
    session.add_all([tenant, other_tenant, user, other_user, outsider_user])
    session.flush()

    department = Department(tenant_id=tenant.tenant_id, name="Sales", status="ACTIVE")
    role = Role(tenant_id=tenant.tenant_id, name="KNOWLEDGE_READER", status="ACTIVE")
    session.add_all([department, role])
    session.flush()
    membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=user.user_id,
        department_id=department.department_id,
        membership_status="ACTIVE",
    )
    other_membership = TenantMembership(
        tenant_id=tenant.tenant_id,
        user_id=other_user.user_id,
        membership_status="ACTIVE",
    )
    outsider_membership = TenantMembership(
        tenant_id=other_tenant.tenant_id,
        user_id=outsider_user.user_id,
        membership_status="ACTIVE",
    )
    session.add_all([membership, other_membership, outsider_membership])
    session.flush()
    session.add(
        MembershipRole(
            tenant_id=tenant.tenant_id,
            membership_id=membership.membership_id,
            role_id=role.role_id,
        )
    )

    base = KnowledgeBase(tenant_id=tenant.tenant_id, name="Knowledge", status="ACTIVE")
    other_base = KnowledgeBase(
        tenant_id=other_tenant.tenant_id,
        name="Other Knowledge",
        status="ACTIVE",
    )
    session.add_all([base, other_base])
    session.flush()
    document = Document(
        tenant_id=tenant.tenant_id,
        knowledge_base_id=base.knowledge_base_id,
        title="Private board report",
        created_by_membership_id=membership.membership_id,
        lifecycle_status="ACTIVE",
    )
    other_document = Document(
        tenant_id=other_tenant.tenant_id,
        knowledge_base_id=other_base.knowledge_base_id,
        title="Other tenant secret",
        created_by_membership_id=outsider_membership.membership_id,
        lifecycle_status="ACTIVE",
    )
    session.add_all([document, other_document])
    session.flush()
    version = DocumentVersion(
        document_id=document.document_id,
        version_number=1,
        readiness_status="PROCESSING",
    )
    other_version = DocumentVersion(
        document_id=other_document.document_id,
        version_number=1,
        readiness_status="PROCESSING",
    )
    session.add_all([version, other_version])
    session.commit()

    context = AIBoxIdentityContext(
        external_identity=identity("user-a"),
        user=user,
        membership=membership,
        tenant=tenant,
        roles=["UNTRUSTED_CONTEXT_ROLE"],
    )
    other_context = AIBoxIdentityContext(
        external_identity=identity("user-b"),
        user=other_user,
        membership=other_membership,
        tenant=tenant,
        roles=[],
    )
    outsider_context = AIBoxIdentityContext(
        external_identity=identity("outsider"),
        user=outsider_user,
        membership=outsider_membership,
        tenant=other_tenant,
        roles=[],
    )
    return locals()


def grant(
    data: dict[str, object],
    *,
    subject_type: str,
    document: bool,
    other_membership: bool = False,
) -> KnowledgeAclEntry:
    values: dict[str, object] = {
        "tenant_id": data["tenant"].tenant_id,
        "knowledge_base_id": data["base"].knowledge_base_id,
        "document_id": data["document"].document_id if document else None,
        "subject_type": subject_type,
        "created_by_membership_id": data["membership"].membership_id,
    }
    if subject_type == "MEMBERSHIP":
        subject = data["other_membership"] if other_membership else data["membership"]
        values["membership_id"] = subject.membership_id
    elif subject_type == "DEPARTMENT":
        values["department_id"] = data["department"].department_id
    elif subject_type == "ROLE":
        values["role_id"] = data["role"].role_id
    return KnowledgeAclEntry(**values)


def get_status(session: Session, data: dict[str, object], *, context_key: str = "context"):
    return DocumentStatusService.get(
        session,
        context=data[context_key],
        knowledge_base_id=data["base"].knowledge_base_id,
        document_id=data["document"].document_id,
        document_version_id=data["version"].document_version_id,
    )


def test_authorized_processing_and_ready_states_are_product_derived() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_status_target(session)
        session.add(grant(data, subject_type="MEMBERSHIP", document=True))
        session.commit()

        processing = get_status(session, data)
        data["version"].readiness_status = "READY"
        data["version"].active_from = datetime.now(timezone.utc)
        data["document"].active_document_version_id = data["version"].document_version_id
        session.commit()
        ready = get_status(session, data)

        assert processing.status == "PROCESSING"
        assert processing.is_active is False
        assert processing.failure_category is None
        assert processing.message == "正在整理文件，完成後即可提問。"
        assert ready.status == "READY"
        assert ready.is_active is True
        assert ready.failure_category is None
        assert ready.message == "文件已準備完成，可以開始詢問。"


def test_ready_without_exact_active_pointer_fails_closed() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_status_target(session)
        session.add(grant(data, subject_type="MEMBERSHIP", document=True))
        data["version"].readiness_status = "READY"
        data["version"].active_from = datetime.now(timezone.utc)
        session.add(
            KnowledgeRuntimeMapping(
                tenant_id=data["tenant"].tenant_id,
                knowledge_base_id=data["base"].knowledge_base_id,
                document_id=data["document"].document_id,
                document_version_id=data["version"].document_version_id,
                runtime_type="DIFY",
                status="FAILED",
                last_error="NORMALIZER:CONVERSION_FAILED",
            )
        )
        session.commit()

        result = get_status(session, data)

        assert result.status == "FAILED"
        assert result.is_active is False
        assert result.failure_category == "PROCESSING_FAILED"


@pytest.mark.parametrize(
    ("technical_code", "category"),
    [
        ("NORMALIZER:CONVERSION_FAILED", "DOCUMENT_UNREADABLE"),
        ("NORMALIZER:EMPTY_EVIDENCE", "DOCUMENT_UNREADABLE"),
        ("NORMALIZER:DEPENDENCY_UNAVAILABLE", "PROCESSING_UNAVAILABLE"),
        ("RUNTIME:RATE_LIMITED", "PROCESSING_UNAVAILABLE"),
        ("RUNTIME_VALIDATION:TIMEOUT", "PROCESSING_UNAVAILABLE"),
        ("PERMISSION_SCOPE:DENIED", "PROCESSING_FAILED"),
        ("database password=secret", "PROCESSING_FAILED"),
    ],
)
def test_failed_status_maps_technical_evidence_to_safe_product_category(
    technical_code: str,
    category: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_status_target(session)
        session.add(grant(data, subject_type="MEMBERSHIP", document=True))
        data["version"].readiness_status = "FAILED"
        session.add(
            KnowledgeRuntimeMapping(
                tenant_id=data["tenant"].tenant_id,
                knowledge_base_id=data["base"].knowledge_base_id,
                document_id=data["document"].document_id,
                document_version_id=data["version"].document_version_id,
                runtime_type="DIFY",
                status="FAILED",
                last_error=technical_code,
            )
        )
        session.commit()

        result = get_status(session, data)

        assert result.status == "FAILED"
        assert result.failure_category == category
        assert technical_code not in result.message
        assert "secret" not in result.message
        assert any("\u4e00" <= character <= "\u9fff" for character in result.message)
        if technical_code == "NORMALIZER:EMPTY_EVIDENCE":
            assert "沒有可讀文字" in result.message
            assert "掃描 PDF" in result.message


@pytest.mark.parametrize("subject_type", ["TENANT", "DEPARTMENT", "ROLE"])
def test_status_honors_knowledge_base_inheritance(subject_type: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_status_target(session)
        session.add(grant(data, subject_type=subject_type, document=False))
        session.commit()

        assert get_status(session, data).status == "PROCESSING"


def test_active_document_acl_overrides_tenant_wide_base_grant() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_status_target(session)
        session.add_all(
            [
                grant(data, subject_type="TENANT", document=False),
                grant(
                    data,
                    subject_type="MEMBERSHIP",
                    document=True,
                    other_membership=True,
                ),
            ]
        )
        session.commit()

        with pytest.raises(DocumentVersionAccessDenied):
            get_status(session, data)
        assert get_status(session, data, context_key="other_context").status == "PROCESSING"


@pytest.mark.parametrize("disabled", ["tenant", "user", "membership", "department", "role"])
def test_stale_context_and_inactive_subjects_fail_closed(disabled: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_status_target(session)
        subject_type = (
            "ROLE"
            if disabled == "role"
            else "DEPARTMENT"
            if disabled == "department"
            else "MEMBERSHIP"
        )
        session.add(grant(data, subject_type=subject_type, document=True))
        if disabled == "membership":
            data["membership"].membership_status = "DISABLED"
        else:
            data[disabled].status = "INACTIVE"
        session.commit()

        with pytest.raises(DocumentVersionAccessDenied):
            get_status(session, data)


def test_denied_target_records_bounded_permission_event_before_raising() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_status_target(session)

        with pytest.raises(DocumentVersionAccessDenied):
            get_status(session, data)

        event = session.scalar(select(Event).where(Event.event_type == "permission.denied"))
        assert event is not None
        assert event.actor_id == data["user"].user_id
        assert event.resource_id == str(data["document"].document_id)
        assert event.payload == {
            "knowledge_base_id": str(data["base"].knowledge_base_id),
            "document_version_id": str(data["version"].document_version_id),
            "requested_scope": "KNOWLEDGE_READ_STATUS",
            "policy": "KNOWLEDGE_ACL",
            "channel": "WEB_API",
            "result": "DENIED",
        }
        serialized = str(event.payload)
        for forbidden in ("Private board report", "filename", "last_error", "runtime"):
            assert forbidden not in serialized


def test_missing_wrong_parent_and_cross_tenant_targets_are_not_audited_as_acl_denials() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_status_target(session)
        attempts = [
            (
                data["base"].knowledge_base_id,
                data["document"].document_id,
                "00000000-0000-0000-0000-000000000000",
            ),
            (
                data["other_base"].knowledge_base_id,
                data["document"].document_id,
                data["version"].document_version_id,
            ),
            (
                data["other_base"].knowledge_base_id,
                data["other_document"].document_id,
                data["other_version"].document_version_id,
            ),
        ]

        for base_id, document_id, version_id in attempts:
            with pytest.raises(DocumentVersionNotFound):
                DocumentStatusService.get(
                    session,
                    context=data["context"],
                    knowledge_base_id=base_id,
                    document_id=document_id,
                    document_version_id=version_id,
                )

        assert session.scalar(select(func.count()).select_from(Event)) == 0


@pytest.mark.parametrize("inactive", ["base", "document"])
def test_inactive_target_is_not_found_without_recording_acl_denial(
    inactive: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_status_target(session)
        session.add(grant(data, subject_type="MEMBERSHIP", document=True))
        if inactive == "base":
            data["base"].status = "INACTIVE"
        else:
            data["document"].lifecycle_status = "DELETED"
        session.commit()

        with pytest.raises(DocumentVersionNotFound):
            get_status(session, data)

        assert session.scalar(select(func.count()).select_from(Event)) == 0


def test_untrusted_context_role_name_cannot_grant_status_access() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed_status_target(session)
        session.add(grant(data, subject_type="ROLE", document=True))
        session.commit()
        spoofed = replace(data["other_context"], roles=[data["role"].name])

        with pytest.raises(DocumentVersionAccessDenied):
            DocumentStatusService.get(
                session,
                context=spoofed,
                knowledge_base_id=data["base"].knowledge_base_id,
                document_id=data["document"].document_id,
                document_version_id=data["version"].document_version_id,
            )
