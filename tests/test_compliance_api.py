from datetime import datetime, timezone
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")
os.environ.setdefault("BOOTSTRAP_TOKEN", "test-only")

from app import main as main_module
from app.compliance_service import ComplianceValidationResult
from app.models import Event


NOW = datetime(2028, 2, 29, tzinfo=timezone.utc)


def context(*, roles: list[str]) -> SimpleNamespace:
    return SimpleNamespace(
        tenant=SimpleNamespace(tenant_id=uuid4()),
        user=SimpleNamespace(user_id=uuid4()),
        roles=roles,
    )


class RecordingDB:
    def __init__(self) -> None:
        self.added: list[object] = []
        self.commits = 0
        self.rollbacks = 0

    def add(self, value: object) -> None:
        self.added.append(value)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


def result(deployment_id=None, status="INSUFFICIENT_EVIDENCE"):
    return ComplianceValidationResult(
        profile="TW_GOV_ELIGIBLE",
        policy_version="TW_MOEA_IDA_2026_V1",
        status=status,
        reason_codes=("RESTORE_TEST_EVIDENCE_MISSING",),
        validated_at=NOW,
        deployment_id=deployment_id or uuid4(),
    )


def test_compliance_routes_have_bounded_no_override_contract() -> None:
    schema = main_module.app.openapi()
    get_operation = schema["paths"]["/api/v1/compliance/status"]["get"]
    post_operation = schema["paths"]["/api/v1/admin/compliance/validate"]["post"]
    assert "requestBody" not in post_operation
    for operation in (get_operation, post_operation):
        names = {parameter["name"] for parameter in operation.get("parameters", [])}
        assert names.isdisjoint(
            {"tenant_id", "deployment_id", "profile", "eligible", "status", "validation_date"}
        )


def test_active_member_gets_only_bounded_status(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = result()
    monkeypatch.setattr(
        main_module,
        "_validate_compliance_for_context",
        lambda db, identity: expected,
    )
    response = main_module.compliance_status(context=context(roles=[]), db=RecordingDB())
    assert response.model_dump() == {
        "profile": "TW_GOV_ELIGIBLE",
        "policy_version": "TW_MOEA_IDA_2026_V1",
        "validation_status": "INSUFFICIENT_EVIDENCE",
        "reason_codes": ["RESTORE_TEST_EVIDENCE_MISSING"],
        "validated_at": NOW,
    }


def test_non_admin_is_denied_before_compliance_validation_and_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = context(roles=["MEMBER"])
    deployment = SimpleNamespace(
        deployment_id=uuid4(),
        compliance_profile="STANDARD",
        compliance_policy_version=None,
    )
    monkeypatch.setattr(
        main_module.ComplianceService,
        "require_current_deployment",
        staticmethod(lambda *args, **kwargs: deployment),
    )
    monkeypatch.setattr(
        main_module,
        "_validate_compliance_for_context",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("guard must run before validation provider/evidence queries")
        ),
    )
    db = RecordingDB()

    with pytest.raises(HTTPException) as exc_info:
        main_module.validate_compliance(context=identity, db=db)

    assert exc_info.value.status_code == 403
    assert db.commits == 1
    event = db.added[0]
    assert isinstance(event, Event)
    assert event.event_type == "compliance.validation.denied"
    assert event.payload == {
        "profile": "STANDARD",
        "policy_version": None,
        "validation_status": "INVALID",
        "reason_codes": ["TENANT_ADMIN_REQUIRED"],
        "validated_at": event.occurred_at.isoformat(),
    }
    assert event.correlation_id is not None
    assert len(event.correlation_id) == 32


def test_admin_validation_audit_contains_no_evidence_or_secret_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = context(roles=["TENANT_ADMIN"])
    expected = result()
    monkeypatch.setattr(
        main_module,
        "_validate_compliance_for_context",
        lambda db, actual_context: expected,
    )
    db = RecordingDB()

    response = main_module.validate_compliance(context=identity, db=db)

    assert response.validation_status == "INSUFFICIENT_EVIDENCE"
    event = db.added[0]
    assert event.event_type == "compliance.validation.insufficient_evidence"
    assert set(event.payload) == {
        "profile", "policy_version", "validation_status", "reason_codes", "validated_at"
    }
    assert event.occurred_at == expected.validated_at
    assert event.payload["validated_at"] == expected.validated_at.isoformat()
    assert event.correlation_id is not None
    assert len(event.correlation_id) == 32
    rendered = str(event.payload).lower()
    assert "evidence_ref" not in rendered
    assert "secret" not in rendered
    assert "token" not in rendered
    assert "assessor" not in rendered
    assert "scope" not in rendered
    assert db.commits == 1


def test_query_route_has_model_capability_dependency() -> None:
    route = next(route for route in main_module.app.routes if route.path == "/api/v1/chat/query")
    names = [dependency.call.__name__ for dependency in route.dependant.dependencies]
    assert names.index("require_model_capability") < names.index("get_query_retrieval_provider")
    assert names.index("require_model_capability") < names.index("get_query_workflow_provider")
