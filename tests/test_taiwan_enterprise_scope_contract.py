import json
from calendar import monthrange
from copy import deepcopy
from datetime import date
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / 'docs'
EVIDENCE = ROOT / 'compliance-evidence' / 'tw-gov'
CURRENT_MODE_DOCS = ('SPECIFICATION_AUTHORITY.md', 'CURRENT_SCOPE.md', 'PRODUCT_PRINCIPLES.md', 'PRODUCT.md', 'ROADMAP.md', 'DEVELOPMENT_SPRINT_PLAN.md', 'CORE_DATA_MODEL.md', 'SECURITY.md', 'DELIVERY_MODELS.md', 'BACKUP_RECOVERY_POLICY.md', 'RETENTION_EXPORT_POLICY.md', 'REPORTING_AUDIT.md', 'THIRD_PARTY_COMPONENT_REVIEW.md', 'PROVISIONING_POLICY.md', 'LICENSE_ENTITLEMENT_POLICY.md', 'PLATFORM_BOUNDARIES.md', 'RUNTIME_SOURCE_OF_TRUTH.md')

def test_current_delivery_mode_authority_is_two_value_and_saas_is_future_reserved() -> None:
    authority = (DOCS / 'SPECIFICATION_AUTHORITY.md').read_text()
    scope = (DOCS / 'CURRENT_SCOPE.md').read_text()
    for text in (authority, scope):
        assert 'CURRENT_DELIVERY_MODES = CUSTOMER_OWNED_CLOUD_PRIVATE, ON_SITE' in text
        assert 'SAAS = FUTURE_RESERVED' in text
        assert 'BILLING = FUTURE_RESERVED' in text
        assert 'MULTI_TENANT_SAAS = FUTURE_RESERVED' in text

def test_canonical_docs_do_not_present_saas_as_a_current_delivery_mode() -> None:
    stale_current_contracts = ('SAAS / CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE', 'deployment_mode = SAAS / CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE', '三種正式值', '三種交付模式', 'SaaS 是正式第三種 Delivery Mode')
    for name in CURRENT_MODE_DOCS:
        text = (DOCS / name).read_text()
        for stale in stale_current_contracts:
            assert stale not in text, f'{name} still contains stale current contract: {stale}'

def test_tw_gov_profile_policy_is_versioned_and_vendor_neutral() -> None:
    policy = json.loads((EVIDENCE / 'TW_MOEA_IDA_2026_V1.policy.json').read_text())
    assert policy['policy_id'] == 'TW_GOV_ELIGIBLE'
    assert policy['policy_version'] == 'TW_MOEA_IDA_2026_V1'
    assert policy['compliance_profiles'] == ['STANDARD', 'TW_GOV_ELIGIBLE']
    assert policy['validation_results'] == ['NOT_APPLICABLE', 'VALID', 'INVALID', 'INSUFFICIENT_EVIDENCE']
    assert policy['third_party_security_assessment_max_age_calendar_months'] == 12
    assert 'third_party_security_assessment_max_age_days' not in policy
    assert policy['customer_full_export_required'] is True
    assert policy['usage_evidence_required'] is True
    assert policy['restore_test_evidence_required'] is True
    assert policy['unauthorized_model_training_or_secondary_use_forbidden'] is True
    assert 'provider_allowlist' not in policy
    assert 'provider_denylist' not in policy

def test_tw_gov_authority_evidence_has_traceable_source_and_hash() -> None:
    evidence = json.loads((EVIDENCE / 'MOEA_IDA_AI_TOOL_LIBRARY_2026.v1.json').read_text())
    assert evidence['authority_id'] == 'MOEA_IDA_AI_TOOL_LIBRARY_2026'
    assert evidence['authority_agency']
    assert evidence['source_url'].startswith('https://')
    assert len(evidence['source_sha256']) == 64
    int(evidence['source_sha256'], 16)
    assert evidence['evidence_version'] == 'v1'
    assert evidence['supersedes'] is None

def test_compliance_policy_defines_required_provider_evidence_and_no_certification_claim() -> None:
    text = (DOCS / 'TW_GOV_COMPLIANCE_PROFILE_POLICY.md').read_text()
    for field in ('origin', 'eligible_tw_gov', 'processing_region', 'storage_region', 'dr_region', 'evidence_version', 'evidence_ref', 'evidence_verified_at', 'provider_ownership_evidence_ref', 'provider_ownership_assessment', 'collaborator_ownership_evidence_refs', 'collaborator_ownership_assessment', 'system_log_audit_evidence_ref', 'cloud_sla_evidence_ref', 'rpo_evidence_ref', 'data_use_terms_evidence_ref'):
        assert field in text
    assert '不代表取得政府補助、工具庫資格或任何政府認證' in text
    assert '不得在 Python 或資料庫 migration 硬編碼供應商名單' in text

def test_current_domain_policies_do_not_describe_three_current_delivery_modes() -> None:
    current_domain_docs = ('SECRETS_CREDENTIAL_POLICY.md', 'DEPLOYMENT_MIGRATION_POLICY.md', 'UPDATE_POLICY.md', 'SME_OPERATING_ASSUMPTIONS.md', 'GOVERNANCE_DESIGN.md', 'IDENTITY_CHANNEL_MODEL.md')
    for name in current_domain_docs:
        text = (DOCS / name).read_text()
        assert '三種模式' not in text, name
        assert '三种模式' not in text, name
        assert '三种交付模式' not in text, name
        assert 'Future SaaS' in text, name

def validate_tw_machine_policy(policy: dict[str, object]) -> None:
    assert policy['third_party_security_assessment_max_age_calendar_months'] == 12
    assert policy['third_party_security_assessment_date_must_not_exceed_validation_date'] is True
    assert policy['security_assessment_expired_valid_until_rejected'] is True
    assert policy['security_assessment_valid_until_cannot_extend_freshness'] is True
    assert 'third_party_security_assessment_max_age_days' not in policy
    for requirement in ('provider_ownership_evidence_required', 'collaborator_ownership_evidence_required', 'system_log_audit_evidence_required', 'cloud_sla_evidence_required', 'rpo_evidence_required', 'data_use_terms_evidence_required'):
        assert policy[requirement] is True
    assert policy['ownership_assessment_values'] == ['ELIGIBLE', 'INELIGIBLE', 'UNKNOWN']
    authority_ref = policy['authority_evidence_ref']
    rule_evidence = policy['rule_evidence']
    assert isinstance(rule_evidence, dict)
    required_rules = {'provider_and_collaborator_ownership', 'model_origin', 'processing_storage_and_dr_region', 'third_party_security_assessment', 'system_log_audit', 'cloud_sla_and_rpo', 'customer_full_export_and_usage_records', 'data_use_restriction'}
    assert set(rule_evidence) == required_rules
    for locator in rule_evidence.values():
        assert isinstance(locator, dict)
        assert locator['authority_ref'] == authority_ref
        assert isinstance(locator['source_page'], int)
        assert locator['source_page'] > 0
        assert locator['source_heading']

def test_tw_machine_policy_covers_all_declared_official_evidence() -> None:
    policy = json.loads((EVIDENCE / 'TW_MOEA_IDA_2026_V1.policy.json').read_text())
    validate_tw_machine_policy(policy)

def test_tw_machine_policy_mutations_fail_closed() -> None:
    policy = json.loads((EVIDENCE / 'TW_MOEA_IDA_2026_V1.policy.json').read_text())
    for field in ('provider_ownership_evidence_required', 'collaborator_ownership_evidence_required', 'system_log_audit_evidence_required', 'cloud_sla_evidence_required', 'rpo_evidence_required', 'data_use_terms_evidence_required'):
        mutated = deepcopy(policy)
        mutated.pop(field)
        try:
            validate_tw_machine_policy(mutated)
        except (AssertionError, KeyError):
            pass
        else:
            raise AssertionError(f'removing {field} must fail policy validation')
    mutated = deepcopy(policy)
    mutated['rule_evidence']['system_log_audit']['authority_ref'] = 'other.json'
    try:
        validate_tw_machine_policy(mutated)
    except AssertionError:
        pass
    else:
        raise AssertionError('changing a rule authority_ref must fail validation')
    mutated = deepcopy(policy)
    mutated['third_party_security_assessment_max_age_calendar_months'] = 13
    try:
        validate_tw_machine_policy(mutated)
    except AssertionError:
        pass
    else:
        raise AssertionError('changing the assessment validity to 13 months must fail')
    mutated = deepcopy(policy)
    mutated.pop('third_party_security_assessment_max_age_calendar_months')
    try:
        validate_tw_machine_policy(mutated)
    except KeyError:
        pass
    else:
        raise AssertionError('removing the calendar assessment validity must fail')
    mutated = deepcopy(policy)
    mutated['third_party_security_assessment_max_age_days'] = 365
    try:
        validate_tw_machine_policy(mutated)
    except AssertionError:
        pass
    else:
        raise AssertionError('fixed 365-day assessment validity must fail')
    for field in ('third_party_security_assessment_date_must_not_exceed_validation_date', 'security_assessment_expired_valid_until_rejected', 'security_assessment_valid_until_cannot_extend_freshness'):
        mutated = deepcopy(policy)
        mutated.pop(field)
        try:
            validate_tw_machine_policy(mutated)
        except KeyError:
            pass
        else:
            raise AssertionError(f'removing {field} must fail policy validation')
        mutated = deepcopy(policy)
        mutated[field] = False
        try:
            validate_tw_machine_policy(mutated)
        except AssertionError:
            pass
        else:
            raise AssertionError(f'setting {field}=false must fail policy validation')
    mutated = deepcopy(policy)
    mutated['rule_evidence']['cloud_sla_and_rpo'].pop('source_page')
    try:
        validate_tw_machine_policy(mutated)
    except KeyError:
        pass
    else:
        raise AssertionError('removing a rule source locator must fail validation')

def subtract_calendar_months(value: date, months: int) -> date:
    month_index = value.year * 12 + value.month - 1 - months
    year, zero_based_month = divmod(month_index, 12)
    month = zero_based_month + 1
    day = min(value.day, monthrange(year, month)[1])
    return date(year, month, day)

def test_security_assessment_validity_uses_calendar_month_boundary() -> None:
    assert subtract_calendar_months(date(2028, 3, 1), 12) == date(2027, 3, 1)
    assert subtract_calendar_months(date(2028, 2, 29), 12) == date(2027, 2, 28)
    validation_date = date(2028, 2, 29)
    boundary = subtract_calendar_months(validation_date, 12)
    assert date(2027, 2, 28) >= boundary
    assert date(2027, 2, 27) < boundary
    policy_text = (DOCS / 'TW_GOV_COMPLIANCE_PROFILE_POLICY.md').read_text()
    assert '往前推 12 個曆月' in policy_text
    assert '固定 365 天' in policy_text
    assert 'SECURITY_ASSESSMENT_DATE_INVALID' in policy_text
    assert '受信時間來源' in policy_text

def security_assessment_is_current(*, assessment_date: date, validation_date: date, valid_until: date | None=None) -> bool:
    boundary = subtract_calendar_months(validation_date, 12)
    return boundary <= assessment_date <= validation_date and (valid_until is None or valid_until >= validation_date)

def test_security_assessment_future_and_valid_until_boundaries_fail_closed() -> None:
    validation_date = date(2028, 2, 29)
    assert security_assessment_is_current(assessment_date=date(2027, 2, 28), validation_date=validation_date)
    assert not security_assessment_is_current(assessment_date=date(2027, 2, 27), validation_date=validation_date)
    assert security_assessment_is_current(assessment_date=date(2028, 2, 29), validation_date=validation_date)
    assert not security_assessment_is_current(assessment_date=date(2028, 3, 1), validation_date=validation_date)
    assert not security_assessment_is_current(assessment_date=date(2028, 2, 1), validation_date=validation_date, valid_until=date(2028, 2, 28))
    assert not security_assessment_is_current(assessment_date=date(2027, 2, 27), validation_date=validation_date, valid_until=date(2028, 3, 31))
