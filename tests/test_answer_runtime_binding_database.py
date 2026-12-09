from __future__ import annotations

import os
import uuid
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

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")

from app.answer_runtime_binding import (
    AnswerRuntimeBindingError,
    AnswerRuntimeBindingErrorCode,
    AnswerRuntimeBindingFailureCode,
    AnswerRuntimeBindingResolver,
    AnswerRuntimeBindingService,
)
from app.models import (
    AnswerRuntimeBinding,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    Tenant,
    secret_records,
)


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)
_AUTO_VALIDATED_AT = object()


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


def seed_tenants(session: Session) -> tuple[Tenant, Tenant]:
    tenant_a = Tenant(name="Tenant A", status="ACTIVE")
    tenant_b = Tenant(name="Tenant B", status="ACTIVE")
    session.add_all([tenant_a, tenant_b])
    session.flush()
    return tenant_a, tenant_b


def seed_secret_record(
    session: Session,
    tenant_id: uuid.UUID,
    *,
    secret_type: str = "DIFY_ANSWER_APP_SERVICE_TOKEN",
) -> uuid.UUID:
    secret_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    session.execute(
        secret_records.insert().values(
            secret_id=secret_id,
            tenant_id=tenant_id,
            secret_type=secret_type,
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
    return secret_id


def answer_binding(
    tenant_id: uuid.UUID,
    *,
    credential_ref: uuid.UUID | None,
    status: str = "ACTIVE",
    generation: str = "answer-generation",
    app_id: str | None = "app-1",
    workflow_id: str | None = "workflow-1",
    validated_at: datetime | None | object = _AUTO_VALIDATED_AT,
    last_error: str | None = None,
) -> AnswerRuntimeBinding:
    if validated_at is _AUTO_VALIDATED_AT:
        validated_at = datetime.now(timezone.utc) if status == "ACTIVE" else None
    return AnswerRuntimeBinding(
        tenant_id=tenant_id,
        runtime_type="DIFY",
        runtime_generation_id=generation,
        runtime_app_id=app_id,
        runtime_workflow_id=workflow_id,
        credential_ref=credential_ref,
        status=status,
        last_validated_at=validated_at,
        last_error=last_error,
    )


def assert_flush_rejected(session: Session, model: object) -> None:
    with pytest.raises(IntegrityError), session.begin_nested():
        session.add(model)
        session.flush()


def test_answer_runtime_binding_rejects_cross_tenant_credential() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant_a, tenant_b = seed_tenants(session)
        secret_b = seed_secret_record(session, tenant_b.tenant_id)

        assert_flush_rejected(
            session,
            answer_binding(
                tenant_a.tenant_id,
                credential_ref=secret_b,
                status="PROVISIONING",
            ),
        )


@pytest.mark.parametrize(
    "missing_field",
    ["runtime_app_id", "runtime_workflow_id", "credential_ref", "last_validated_at"],
)
def test_active_answer_runtime_binding_requires_complete_identity(
    missing_field: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant_a, _tenant_b = seed_tenants(session)
        secret_a = seed_secret_record(session, tenant_a.tenant_id)
        values = {
            "credential_ref": secret_a,
            "app_id": "app-1",
            "workflow_id": "workflow-1",
            "validated_at": datetime.now(timezone.utc),
        }
        parameter_name = {
            "runtime_app_id": "app_id",
            "runtime_workflow_id": "workflow_id",
            "last_validated_at": "validated_at",
        }.get(missing_field, missing_field)
        values[parameter_name] = None

        assert_flush_rejected(
            session,
            answer_binding(tenant_a.tenant_id, status="ACTIVE", **values),
        )


@pytest.mark.parametrize("last_error", [None, "", "raw provider timeout: token=secret"])
def test_failed_answer_runtime_binding_requires_safe_error_code(
    last_error: str | None,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant_a, _tenant_b = seed_tenants(session)

        assert_flush_rejected(
            session,
            answer_binding(
                tenant_a.tenant_id,
                credential_ref=None,
                status="FAILED",
                app_id=None,
                workflow_id=None,
                validated_at=None,
                last_error=last_error,
            ),
        )


def test_answer_runtime_binding_allows_only_one_active_per_tenant_runtime() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant_a, _tenant_b = seed_tenants(session)
        secret_a = seed_secret_record(session, tenant_a.tenant_id)
        session.add(answer_binding(tenant_a.tenant_id, credential_ref=secret_a))
        session.flush()

        assert_flush_rejected(
            session,
            answer_binding(
                tenant_a.tenant_id,
                credential_ref=secret_a,
                generation="answer-generation-2",
                app_id="app-2",
                workflow_id="workflow-2",
            ),
        )


def test_answer_runtime_binding_resolver_is_exactly_tenant_and_runtime_scoped() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant_a, tenant_b = seed_tenants(session)
        secret_a = seed_secret_record(session, tenant_a.tenant_id)
        active = answer_binding(tenant_a.tenant_id, credential_ref=secret_a)
        session.add(active)
        session.flush()

        descriptor = AnswerRuntimeBindingResolver.resolve(
            session,
            tenant_id=tenant_a.tenant_id,
            runtime_type=" dify ",
        )

        assert descriptor.binding_id == active.binding_id
        assert descriptor.tenant_id == tenant_a.tenant_id
        assert descriptor.runtime_workflow_id == "workflow-1"
        for tenant_id, runtime_type in (
            (tenant_b.tenant_id, "DIFY"),
            (tenant_a.tenant_id, "OTHER"),
        ):
            with pytest.raises(AnswerRuntimeBindingError) as exc_info:
                AnswerRuntimeBindingResolver.resolve(
                    session,
                    tenant_id=tenant_id,
                    runtime_type=runtime_type,
                )
            assert exc_info.value.code is AnswerRuntimeBindingErrorCode.UNAVAILABLE


@pytest.mark.parametrize("conflict", ["wrong_type", "knowledge_binding"])
def test_answer_binding_rejects_wrong_or_reused_credential_scope(conflict: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant_a, _tenant_b = seed_tenants(session)
        secret_type = (
            "DIFY_DATASET_SERVICE_TOKEN"
            if conflict == "wrong_type"
            else "DIFY_ANSWER_APP_SERVICE_TOKEN"
        )
        credential_ref = seed_secret_record(
            session,
            tenant_a.tenant_id,
            secret_type=secret_type,
        )
        if conflict == "knowledge_binding":
            knowledge_base = KnowledgeBase(
                tenant_id=tenant_a.tenant_id,
                name="KB A",
                status="ACTIVE",
            )
            session.add(knowledge_base)
            session.flush()
            session.add(
                KnowledgeRuntimeBinding(
                    tenant_id=tenant_a.tenant_id,
                    knowledge_base_id=knowledge_base.knowledge_base_id,
                    runtime_type="DIFY",
                    runtime_generation_id="knowledge-generation",
                    credential_ref=credential_ref,
                    status="PROVISIONING",
                )
            )
            session.flush()

        binding = AnswerRuntimeBindingService.begin(
            session,
            tenant_id=tenant_a.tenant_id,
            runtime_type="DIFY",
            credential_ref=credential_ref,
        )
        with pytest.raises(AnswerRuntimeBindingError) as exc_info:
            AnswerRuntimeBindingService.activate(
                session,
                tenant_id=tenant_a.tenant_id,
                binding_id=binding.binding_id,
                runtime_app_id="app-1",
                runtime_workflow_id="workflow-1",
                credential_ref=credential_ref,
                validated_at=datetime.now(timezone.utc),
            )

        assert exc_info.value.code is AnswerRuntimeBindingErrorCode.INVALID_STATE


@pytest.mark.parametrize("conflict", ["wrong_type", "knowledge_binding"])
def test_resolver_fails_closed_for_active_binding_with_invalid_credential_scope(
    conflict: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant_a, _tenant_b = seed_tenants(session)
        credential_ref = seed_secret_record(
            session,
            tenant_a.tenant_id,
            secret_type=(
                "DIFY_DATASET_SERVICE_TOKEN"
                if conflict == "wrong_type"
                else "DIFY_ANSWER_APP_SERVICE_TOKEN"
            ),
        )
        if conflict == "knowledge_binding":
            knowledge_base = KnowledgeBase(
                tenant_id=tenant_a.tenant_id,
                name="KB A",
                status="ACTIVE",
            )
            session.add(knowledge_base)
            session.flush()
            session.add(
                KnowledgeRuntimeBinding(
                    tenant_id=tenant_a.tenant_id,
                    knowledge_base_id=knowledge_base.knowledge_base_id,
                    runtime_type="DIFY",
                    runtime_generation_id="knowledge-generation",
                    credential_ref=credential_ref,
                    status="PROVISIONING",
                )
            )
        session.add(answer_binding(tenant_a.tenant_id, credential_ref=credential_ref))
        session.flush()

        with pytest.raises(AnswerRuntimeBindingError) as exc_info:
            AnswerRuntimeBindingResolver.resolve(
                session,
                tenant_id=tenant_a.tenant_id,
                runtime_type="DIFY",
            )

        assert exc_info.value.code is AnswerRuntimeBindingErrorCode.UNAVAILABLE


def test_answer_runtime_binding_service_replaces_active_binding_atomically() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant_a, _tenant_b = seed_tenants(session)
        secret_a = seed_secret_record(session, tenant_a.tenant_id)
        first = AnswerRuntimeBindingService.begin(
            session,
            tenant_id=tenant_a.tenant_id,
            runtime_type=" dify ",
            credential_ref=secret_a,
        )
        second = AnswerRuntimeBindingService.begin(
            session,
            tenant_id=tenant_a.tenant_id,
            runtime_type="DIFY",
            credential_ref=secret_a,
        )

        first_active = AnswerRuntimeBindingService.activate(
            session,
            tenant_id=tenant_a.tenant_id,
            binding_id=first.binding_id,
            runtime_app_id=" app-first ",
            runtime_workflow_id=" workflow-first ",
            credential_ref=secret_a,
            validated_at=datetime.now(timezone.utc),
        )
        second_active = AnswerRuntimeBindingService.activate(
            session,
            tenant_id=tenant_a.tenant_id,
            binding_id=second.binding_id,
            runtime_app_id="app-second",
            runtime_workflow_id="workflow-second",
            credential_ref=secret_a,
            validated_at=datetime.now(timezone.utc),
        )

        assert first_active.runtime_app_id == "app-first"
        assert second_active.binding_id == second.binding_id
        assert first.status == "RETIRED"
        assert second.status == "ACTIVE"
        assert (
            AnswerRuntimeBindingResolver.resolve(
                session,
                tenant_id=tenant_a.tenant_id,
                runtime_type="dify",
            ).binding_id
            == second.binding_id
        )


def test_answer_runtime_binding_service_records_only_bounded_failure_code() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant_a, _tenant_b = seed_tenants(session)
        binding = AnswerRuntimeBindingService.begin(
            session,
            tenant_id=tenant_a.tenant_id,
            runtime_type="DIFY",
        )

        AnswerRuntimeBindingService.fail(
            session,
            tenant_id=tenant_a.tenant_id,
            binding_id=binding.binding_id,
            code=AnswerRuntimeBindingFailureCode.VALIDATION_FAILED,
        )

        assert binding.status == "FAILED"
        assert binding.last_error == "ANSWER_RUNTIME_BINDING:VALIDATION_FAILED"
        assert "token" not in binding.last_error.lower()
