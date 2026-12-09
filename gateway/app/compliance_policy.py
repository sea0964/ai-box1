from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr


_VERSION_PATTERN = re.compile(r"[A-Z0-9_]{1,96}\Z")
_POLICY_ROOT = Path(__file__).with_name("compliance_policies")
CURRENT_TW_GOV_EVIDENCE_POLICY_VERSION = "TW_MOEA_IDA_2026_V1"


class RuleEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    authority_ref: StrictStr
    source_page: StrictInt = Field(gt=0)
    source_heading: StrictStr


class CompliancePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    policy_id: StrictStr
    policy_version: StrictStr
    authority_evidence_ref: StrictStr
    compliance_profiles: tuple[StrictStr, ...]
    validation_results: tuple[StrictStr, ...]
    disallowed_model_origin_jurisdictions: tuple[StrictStr, ...]
    disallowed_provider_origin_jurisdictions: tuple[StrictStr, ...]
    disallowed_processing_jurisdictions: tuple[StrictStr, ...]
    disallowed_storage_jurisdictions: tuple[StrictStr, ...]
    disallowed_dr_jurisdictions: tuple[StrictStr, ...]
    ownership_assessment_values: tuple[StrictStr, ...]
    provider_ownership_evidence_required: StrictBool
    collaborator_ownership_evidence_required: StrictBool
    third_party_security_assessment_max_age_calendar_months: StrictInt = Field(gt=0)
    third_party_security_assessment_date_must_not_exceed_validation_date: StrictBool
    security_assessment_expired_valid_until_rejected: StrictBool
    security_assessment_valid_until_cannot_extend_freshness: StrictBool
    system_log_audit_evidence_required: StrictBool
    cloud_sla_evidence_required: StrictBool
    rpo_evidence_required: StrictBool
    customer_full_export_required: StrictBool
    usage_evidence_required: StrictBool
    restore_test_evidence_required: StrictBool
    unauthorized_model_training_or_secondary_use_forbidden: StrictBool
    data_use_terms_evidence_required: StrictBool
    rule_evidence: dict[StrictStr, RuleEvidence]


class CompliancePolicyNotFound(RuntimeError):
    pass


def _reject_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Compliance policy contains a duplicate key.")
        result[key] = value
    return result


@lru_cache(maxsize=8)
def load_compliance_policy(policy_version: str) -> CompliancePolicy:
    if _VERSION_PATTERN.fullmatch(policy_version) is None:
        raise CompliancePolicyNotFound("Compliance policy version is unavailable.")
    path = _POLICY_ROOT / f"{policy_version}.policy.json"
    try:
        raw = path.read_bytes()
    except OSError:
        raise CompliancePolicyNotFound("Compliance policy version is unavailable.") from None
    if not raw or len(raw) > 65_536:
        raise CompliancePolicyNotFound("Compliance policy artifact size is invalid.")
    try:
        parsed = json.loads(raw, object_pairs_hook=_reject_duplicate_pairs)
        policy = CompliancePolicy.model_validate(parsed)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        raise CompliancePolicyNotFound("Compliance policy artifact is invalid.") from None
    if policy.policy_version != policy_version:
        raise CompliancePolicyNotFound("Compliance policy artifact version is invalid.")
    return policy
