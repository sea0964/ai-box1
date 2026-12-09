from __future__ import annotations

import os
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

from app.models import (
    Department,
    Document,
    KnowledgeAclEntry,
    KnowledgeBase,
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


def seed(session: Session) -> dict[str, object]:
    tenant_a = Tenant(name="Tenant A", status="ACTIVE")
    tenant_b = Tenant(name="Tenant B", status="ACTIVE")
    user_a = User(primary_display_name="User A", status="ACTIVE")
    user_b = User(primary_display_name="User B", status="ACTIVE")
    session.add_all([tenant_a, tenant_b, user_a, user_b])
    session.flush()
    department_a = Department(tenant_id=tenant_a.tenant_id, name="Department A")
    department_b = Department(tenant_id=tenant_b.tenant_id, name="Department B")
    role_a = Role(tenant_id=tenant_a.tenant_id, name="Role A")
    role_b = Role(tenant_id=tenant_b.tenant_id, name="Role B")
    membership_a = TenantMembership(
        tenant_id=tenant_a.tenant_id,
        user_id=user_a.user_id,
        department_id=department_a.department_id,
        membership_status="ACTIVE",
    )
    membership_b = TenantMembership(
        tenant_id=tenant_b.tenant_id,
        user_id=user_b.user_id,
        department_id=department_b.department_id,
        membership_status="ACTIVE",
    )
    base_a = KnowledgeBase(tenant_id=tenant_a.tenant_id, name="Base A")
    base_b = KnowledgeBase(tenant_id=tenant_b.tenant_id, name="Base B")
    session.add_all(
        [
            department_a,
            department_b,
            role_a,
            role_b,
            membership_a,
            membership_b,
            base_a,
            base_b,
        ]
    )
    session.flush()
    document_a = Document(
        tenant_id=tenant_a.tenant_id,
        knowledge_base_id=base_a.knowledge_base_id,
        title="Document A",
        created_by_membership_id=membership_a.membership_id,
    )
    document_b = Document(
        tenant_id=tenant_b.tenant_id,
        knowledge_base_id=base_b.knowledge_base_id,
        title="Document B",
        created_by_membership_id=membership_b.membership_id,
    )
    session.add_all([document_a, document_b])
    session.flush()
    return locals()


def reject(session: Session, entry: KnowledgeAclEntry) -> None:
    with pytest.raises(IntegrityError):
        with session.begin_nested():
            session.add(entry)
            session.flush()


@pytest.mark.parametrize(
    ("subject_type", "ids"),
    [
        ("TENANT", {"membership_id": "SET"}),
        ("MEMBERSHIP", {}),
        ("MEMBERSHIP", {"membership_id": "SET", "role_id": "SET"}),
        ("DEPARTMENT", {"membership_id": "SET"}),
        ("ROLE", {"department_id": "SET"}),
        ("UNKNOWN", {}),
    ],
)
def test_acl_subject_shape_is_database_enforced(
    subject_type: str,
    ids: dict[str, str],
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed(session)
        values = {
            name: (
                data["membership_a"].membership_id
                if name == "membership_id"
                else data["department_a"].department_id
                if name == "department_id"
                else data["role_a"].role_id
            )
            for name in ids
        }
        reject(
            session,
            KnowledgeAclEntry(
                tenant_id=data["tenant_a"].tenant_id,
                knowledge_base_id=data["base_a"].knowledge_base_id,
                document_id=data["document_a"].document_id,
                subject_type=subject_type,
                created_by_membership_id=data["membership_a"].membership_id,
                **values,
            ),
        )


@pytest.mark.parametrize(
    "override",
    [
        {"knowledge_base_id": "base_b"},
        {"document_id": "document_b"},
        {"membership_id": "membership_b"},
        {"department_id": "department_b", "subject_type": "DEPARTMENT", "membership_id": None},
        {"role_id": "role_b", "subject_type": "ROLE", "membership_id": None},
        {"created_by_membership_id": "membership_b"},
    ],
)
def test_acl_rejects_cross_tenant_resources_subjects_and_actor(
    override: dict[str, object],
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed(session)
        values: dict[str, object] = {
            "tenant_id": data["tenant_a"].tenant_id,
            "knowledge_base_id": data["base_a"].knowledge_base_id,
            "document_id": data["document_a"].document_id,
            "subject_type": "MEMBERSHIP",
            "membership_id": data["membership_a"].membership_id,
            "created_by_membership_id": data["membership_a"].membership_id,
        }
        for name, value in override.items():
            if isinstance(value, str) and value in data:
                attribute = (
                    "membership_id"
                    if name == "created_by_membership_id"
                    else name
                )
                values[name] = getattr(data[value], attribute)
            else:
                values[name] = value
        reject(session, KnowledgeAclEntry(**values))


def test_revocation_lifecycle_requires_matching_timestamp() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        data = seed(session)
        common = {
            "tenant_id": data["tenant_a"].tenant_id,
            "knowledge_base_id": data["base_a"].knowledge_base_id,
            "document_id": data["document_a"].document_id,
            "subject_type": "MEMBERSHIP",
            "membership_id": data["membership_a"].membership_id,
            "created_by_membership_id": data["membership_a"].membership_id,
        }
        reject(
            session,
            KnowledgeAclEntry(status="REVOKED", revoked_at=None, **common),
        )
        reject(
            session,
            KnowledgeAclEntry(
                status="ACTIVE",
                revoked_at=datetime.now(timezone.utc),
                **common,
            ),
        )

        valid = KnowledgeAclEntry(**common)
        session.add(valid)
        session.flush()
        assert valid.status == "ACTIVE"
