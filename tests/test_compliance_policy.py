from pathlib import Path

import pytest

from app.compliance_policy import (
    CompliancePolicyNotFound,
    load_compliance_policy,
)


ROOT = Path(__file__).resolve().parents[1]


def test_runtime_projection_is_byte_exact_canonical_policy() -> None:
    canonical = ROOT / "compliance-evidence/tw-gov/TW_MOEA_IDA_2026_V1.policy.json"
    projection = ROOT / "gateway/app/compliance_policies/TW_MOEA_IDA_2026_V1.policy.json"

    assert projection.read_bytes() == canonical.read_bytes()
    policy = load_compliance_policy("TW_MOEA_IDA_2026_V1")
    assert policy.policy_id == "TW_GOV_ELIGIBLE"
    assert policy.third_party_security_assessment_max_age_calendar_months == 12
    assert policy.disallowed_provider_origin_jurisdictions == ("CN",)


def test_unknown_policy_version_fails_closed() -> None:
    with pytest.raises(CompliancePolicyNotFound):
        load_compliance_policy("UNKNOWN_POLICY")


def test_compliance_runtime_contains_no_provider_brand_policy() -> None:
    source = (ROOT / "gateway/app/compliance_service.py").read_text(encoding="utf-8")
    migration = (
        ROOT / "gateway/alembic/versions/0019_compliance_profile_provider_evidence.py"
    ).read_text(encoding="utf-8")
    for brand in ("OpenAI", "Azure", "Google", "Anthropic"):
        assert brand not in source
        assert brand not in migration
