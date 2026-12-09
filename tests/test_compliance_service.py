from datetime import date, datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.compliance_policy import load_compliance_policy
from app.compliance_service import ComplianceService, evaluate_tw_gov_compliance


NOW = datetime(2028, 2, 29, 12, tzinfo=timezone.utc)
SHA = "a" * 40


def deployment(**overrides: object) -> SimpleNamespace:
    values = {
        "deployment_id": uuid4(),
        "tenant_id": uuid4(),
        "deployment_mode": "ON_SITE",
        "lifecycle_status": "ACTIVE",
        "compliance_profile": "TW_GOV_ELIGIBLE",
        "compliance_policy_version": "TW_MOEA_IDA_2026_V1",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def provider(**overrides: object) -> SimpleNamespace:
    values = {
        "provider_type": "vendor-neutral-provider",
        "model_ref": "approved-model",
        "origin": "US",
        "model_origin": "US",
        "processing_jurisdiction": "TW",
        "storage_jurisdiction": "TW",
        "dr_jurisdiction": None,
        "eligible_tw_gov": True,
        "evidence_version": "TW_MOEA_IDA_2026_V1",
        "provider_ownership_assessment": "ELIGIBLE",
        "provider_ownership_evidence_ref": "evidence://provider/ownership",
        "collaborator_ownership_assessment": "ELIGIBLE",
        "collaborator_ownership_evidence_refs": ["evidence://collaborator/none"],
        "system_log_audit_evidence_ref": "evidence://logs",
        "cloud_sla_evidence_ref": "evidence://sla",
        "rpo_evidence_ref": "evidence://rpo",
        "data_use_terms_evidence_ref": "evidence://data-use",
        "enabled": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def evidence(evidence_type: str, **overrides: object) -> SimpleNamespace:
    values = {
        "evidence_record_id": uuid4(),
        "evidence_type": evidence_type,
        "policy_version": "TW_MOEA_IDA_2026_V1",
        "source_commit_sha": SHA,
        "release_version": "0.1.0",
        "evidence_date": date(2027, 2, 28),
        "valid_until": None,
        "verified_at": NOW,
        "assessment_assessor": (
            "Independent Lab" if evidence_type == "THIRD_PARTY_SECURITY_ASSESSMENT" else None
        ),
        "assessment_scope": (
            "AI Box release and external model boundary"
            if evidence_type == "THIRD_PARTY_SECURITY_ASSESSMENT"
            else None
        ),
        "assessment_status": (
            "PASSED" if evidence_type == "THIRD_PARTY_SECURITY_ASSESSMENT" else None
        ),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def full_evidence(**security_overrides: object) -> list[SimpleNamespace]:
    return [
        evidence("THIRD_PARTY_SECURITY_ASSESSMENT", **security_overrides),
        evidence("CUSTOMER_DATA_EXPORT"),
        evidence("USAGE_EVIDENCE"),
        evidence("RESTORE_TEST"),
    ]


def evaluate(*, providers=None, records=None, source_commit_sha=SHA):
    return evaluate_tw_gov_compliance(
        deployment=deployment(),
        providers=[provider()] if providers is None else providers,
        evidence_records=full_evidence() if records is None else records,
        policy=load_compliance_policy("TW_MOEA_IDA_2026_V1"),
        app_version="0.1.0",
        source_commit_sha=source_commit_sha,
        validated_at=NOW,
    )


def test_complete_tw_evidence_is_valid_at_calendar_month_boundary() -> None:
    result = evaluate()
    assert result.status == "VALID"
    assert result.reason_codes == ()


@pytest.mark.parametrize(
    ("evidence_date", "valid_until", "status", "reason"),
    [
        (date(2027, 2, 27), None, "INSUFFICIENT_EVIDENCE", "SECURITY_ASSESSMENT_MISSING_OR_STALE"),
        (date(2028, 3, 1), None, "INVALID", "SECURITY_ASSESSMENT_DATE_INVALID"),
        (date(2027, 2, 28), date(2028, 2, 28), "INSUFFICIENT_EVIDENCE", "SECURITY_ASSESSMENT_MISSING_OR_STALE"),
        (date(2027, 2, 27), date(2030, 1, 1), "INSUFFICIENT_EVIDENCE", "SECURITY_ASSESSMENT_MISSING_OR_STALE"),
    ],
)
def test_security_assessment_trusted_time_boundaries(
    evidence_date: date,
    valid_until: date | None,
    status: str,
    reason: str,
) -> None:
    result = evaluate(records=full_evidence(evidence_date=evidence_date, valid_until=valid_until))
    assert result.status == status
    assert reason in result.reason_codes


def test_default_tw_without_real_evidence_is_insufficient() -> None:
    result = evaluate(providers=[], records=[], source_commit_sha=None)
    assert result.status == "INSUFFICIENT_EVIDENCE"
    assert result.reason_codes == (
        "RELEASE_IDENTITY_MISSING",
        "PROVIDER_ELIGIBILITY_UNVERIFIED",
        "SECURITY_ASSESSMENT_MISSING_OR_STALE",
        "CUSTOMER_EXPORT_EVIDENCE_MISSING",
        "USAGE_EVIDENCE_MISSING",
        "RESTORE_TEST_EVIDENCE_MISSING",
    )


def test_explicit_policy_violations_are_invalid_and_deterministic() -> None:
    result = evaluate(
        providers=[provider(origin="CN", processing_jurisdiction="HK")],
        records=full_evidence(),
    )
    assert result.status == "INVALID"
    assert result.reason_codes == (
        "PROVIDER_ORIGIN_DISALLOWED",
        "PROCESSING_REGION_DISALLOWED",
    )


def test_wrong_release_evidence_cannot_satisfy_current_release() -> None:
    rows = full_evidence()
    for row in rows:
        row.source_commit_sha = "b" * 40
    result = evaluate(records=rows)
    assert result.status == "INVALID"
    assert result.reason_codes == ("RELEASE_EVIDENCE_MISMATCH",)


@pytest.mark.parametrize(
    ("assessment_status", "expected_status", "reason"),
    [
        ("FAILED", "INVALID", "SECURITY_ASSESSMENT_FAILED"),
        ("UNKNOWN", "INSUFFICIENT_EVIDENCE", "SECURITY_ASSESSMENT_STATUS_UNVERIFIED"),
        (None, "INSUFFICIENT_EVIDENCE", "SECURITY_ASSESSMENT_STATUS_UNVERIFIED"),
    ],
)
def test_non_passed_assessment_can_never_produce_valid(
    assessment_status: str | None,
    expected_status: str,
    reason: str,
) -> None:
    result = evaluate(records=full_evidence(assessment_status=assessment_status))
    assert result.status == expected_status
    assert reason in result.reason_codes


@pytest.mark.parametrize("field", ["assessment_assessor", "assessment_scope"])
def test_incomplete_assessment_metadata_can_never_produce_valid(field: str) -> None:
    result = evaluate(records=full_evidence(**{field: ""}))
    assert result.status == "INSUFFICIENT_EVIDENCE"
    assert "SECURITY_ASSESSMENT_METADATA_MISSING" in result.reason_codes


def test_standard_returns_valid_without_querying_provider_or_evidence() -> None:
    standard = deployment(compliance_profile="STANDARD", compliance_policy_version=None)

    class Result:
        def scalars(self):
            return [standard]

    class DB:
        calls = 0

        def execute(self, statement):
            self.calls += 1
            if self.calls > 1:
                raise AssertionError("STANDARD must not query provider/evidence metadata")
            return Result()

    db = DB()
    result = ComplianceService.validate(
        db,
        tenant_id=standard.tenant_id,
        configured_deployment_mode="ON_SITE",
        app_version="0.1.0",
        source_commit_sha=None,
        clock=lambda: NOW,
    )
    assert result.status == "VALID"
    assert db.calls == 1
