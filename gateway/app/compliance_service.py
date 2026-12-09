from __future__ import annotations

import calendar
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.compliance_policy import CompliancePolicy, CompliancePolicyNotFound, load_compliance_policy
from app.models import (
    ComplianceEvidenceRecord,
    Deployment,
    Event,
    ModelProviderComplianceMetadata,
)


ComplianceStatus = Literal["NOT_APPLICABLE", "VALID", "INVALID", "INSUFFICIENT_EVIDENCE"]


@dataclass(frozen=True)
class ComplianceValidationResult:
    profile: str
    policy_version: str | None
    status: ComplianceStatus
    reason_codes: tuple[str, ...]
    validated_at: datetime
    deployment_id: UUID


class ComplianceContextUnavailable(RuntimeError):
    pass


class ModelCapabilityUnavailable(RuntimeError):
    pass


class ComplianceAuditService:
    _EVENT_BY_STATUS = {
        "NOT_APPLICABLE": "compliance.validation.succeeded",
        "VALID": "compliance.validation.succeeded",
        "INVALID": "compliance.validation.denied",
        "INSUFFICIENT_EVIDENCE": "compliance.validation.insufficient_evidence",
    }

    @staticmethod
    def record(
        db: Session,
        *,
        tenant_id: UUID,
        deployment_id: UUID,
        actor_id: UUID,
        profile: str,
        policy_version: str | None,
        validation_status: str,
        reason_codes: Sequence[str],
        validated_at: datetime,
        correlation_id: str,
    ) -> None:
        db.add(
            Event(
                event_type=ComplianceAuditService._EVENT_BY_STATUS[validation_status],
                occurred_at=validated_at,
                tenant_id=tenant_id,
                deployment_id=deployment_id,
                actor_type="USER",
                actor_id=actor_id,
                source="gateway.compliance",
                severity="INFO" if validation_status in {"VALID", "NOT_APPLICABLE"} else "WARNING",
                sensitivity="STANDARD",
                resource_type="deployment",
                resource_id=str(deployment_id),
                correlation_id=correlation_id,
                payload={
                    "profile": profile,
                    "policy_version": policy_version,
                    "validation_status": validation_status,
                    "reason_codes": list(reason_codes),
                    "validated_at": validated_at.isoformat(),
                },
            )
        )


def subtract_calendar_months(value: date, months: int) -> date:
    absolute_month = value.year * 12 + value.month - 1 - months
    year, zero_month = divmod(absolute_month, 12)
    month = zero_month + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _append_unique(target: list[str], reason: str) -> None:
    if reason not in target:
        target.append(reason)


def evaluate_tw_gov_compliance(
    *,
    deployment: Deployment,
    providers: Sequence[ModelProviderComplianceMetadata],
    evidence_records: Sequence[ComplianceEvidenceRecord],
    policy: CompliancePolicy,
    app_version: str,
    source_commit_sha: str | None,
    validated_at: datetime,
) -> ComplianceValidationResult:
    invalid: list[str] = []
    insufficient: list[str] = []

    if deployment.compliance_policy_version != policy.policy_version:
        _append_unique(invalid, "POLICY_VERSION_MISMATCH")
    if source_commit_sha is None:
        _append_unique(insufficient, "RELEASE_IDENTITY_MISSING")

    enabled = [provider for provider in providers if provider.enabled]
    if not enabled:
        _append_unique(insufficient, "PROVIDER_ELIGIBILITY_UNVERIFIED")

    for provider in sorted(enabled, key=lambda row: (row.provider_type, row.model_ref)):
        if provider.evidence_version != policy.policy_version:
            _append_unique(invalid, "PROVIDER_EVIDENCE_VERSION_MISMATCH")
        if provider.eligible_tw_gov is False:
            _append_unique(invalid, "PROVIDER_INELIGIBLE")
        elif provider.eligible_tw_gov is not True:
            _append_unique(insufficient, "PROVIDER_ELIGIBILITY_UNVERIFIED")
        if provider.origin in policy.disallowed_provider_origin_jurisdictions:
            _append_unique(invalid, "PROVIDER_ORIGIN_DISALLOWED")
        if provider.model_origin in policy.disallowed_model_origin_jurisdictions:
            _append_unique(invalid, "MODEL_ORIGIN_DISALLOWED")
        if provider.processing_jurisdiction in policy.disallowed_processing_jurisdictions:
            _append_unique(invalid, "PROCESSING_REGION_DISALLOWED")
        if provider.storage_jurisdiction in policy.disallowed_storage_jurisdictions:
            _append_unique(invalid, "STORAGE_REGION_DISALLOWED")
        if (
            provider.dr_jurisdiction is not None
            and provider.dr_jurisdiction in policy.disallowed_dr_jurisdictions
        ):
            _append_unique(invalid, "DR_REGION_DISALLOWED")

        for assessment, ineligible, unknown in (
            (
                provider.provider_ownership_assessment,
                "PROVIDER_OWNERSHIP_INELIGIBLE",
                "PROVIDER_OWNERSHIP_EVIDENCE_MISSING",
            ),
            (
                provider.collaborator_ownership_assessment,
                "COLLABORATOR_OWNERSHIP_INELIGIBLE",
                "COLLABORATOR_OWNERSHIP_EVIDENCE_MISSING",
            ),
        ):
            if assessment == "INELIGIBLE":
                _append_unique(invalid, ineligible)
            elif assessment != "ELIGIBLE":
                _append_unique(insufficient, unknown)

        if not provider.provider_ownership_evidence_ref:
            _append_unique(insufficient, "PROVIDER_OWNERSHIP_EVIDENCE_MISSING")
        if not provider.collaborator_ownership_evidence_refs:
            _append_unique(insufficient, "COLLABORATOR_OWNERSHIP_EVIDENCE_MISSING")
        for value, reason in (
            (provider.system_log_audit_evidence_ref, "SYSTEM_LOG_AUDIT_EVIDENCE_MISSING"),
            (provider.cloud_sla_evidence_ref, "CLOUD_SLA_EVIDENCE_MISSING"),
            (provider.rpo_evidence_ref, "RPO_EVIDENCE_MISSING"),
            (provider.data_use_terms_evidence_ref, "DATA_USE_TERMS_EVIDENCE_MISSING"),
        ):
            if not value:
                _append_unique(insufficient, reason)

    by_type: dict[str, list[ComplianceEvidenceRecord]] = {}
    for record in evidence_records:
        by_type.setdefault(record.evidence_type, []).append(record)

    matching: dict[str, ComplianceEvidenceRecord] = {}
    for evidence_type, missing_reason in (
        ("THIRD_PARTY_SECURITY_ASSESSMENT", "SECURITY_ASSESSMENT_MISSING_OR_STALE"),
        ("CUSTOMER_DATA_EXPORT", "CUSTOMER_EXPORT_EVIDENCE_MISSING"),
        ("USAGE_EVIDENCE", "USAGE_EVIDENCE_MISSING"),
        ("RESTORE_TEST", "RESTORE_TEST_EVIDENCE_MISSING"),
    ):
        candidates = by_type.get(evidence_type, [])
        current = [
            row
            for row in candidates
            if source_commit_sha is not None
            and row.policy_version == policy.policy_version
            and row.source_commit_sha == source_commit_sha
            and row.release_version == app_version
        ]
        if current:
            matching[evidence_type] = max(
                current,
                key=lambda row: (row.evidence_date, row.verified_at, str(row.evidence_record_id)),
            )
        elif candidates and source_commit_sha is not None:
            _append_unique(invalid, "RELEASE_EVIDENCE_MISMATCH")
        else:
            _append_unique(insufficient, missing_reason)

    assessment = matching.get("THIRD_PARTY_SECURITY_ASSESSMENT")
    if assessment is not None:
        if not assessment.assessment_assessor or not assessment.assessment_assessor.strip():
            _append_unique(insufficient, "SECURITY_ASSESSMENT_METADATA_MISSING")
        if not assessment.assessment_scope or not assessment.assessment_scope.strip():
            _append_unique(insufficient, "SECURITY_ASSESSMENT_METADATA_MISSING")
        if assessment.assessment_status == "FAILED":
            _append_unique(invalid, "SECURITY_ASSESSMENT_FAILED")
        elif assessment.assessment_status != "PASSED":
            _append_unique(insufficient, "SECURITY_ASSESSMENT_STATUS_UNVERIFIED")
        validation_date = validated_at.date()
        boundary = subtract_calendar_months(
            validation_date,
            policy.third_party_security_assessment_max_age_calendar_months,
        )
        if assessment.evidence_date > validation_date:
            _append_unique(invalid, "SECURITY_ASSESSMENT_DATE_INVALID")
        elif (
            assessment.evidence_date < boundary
            or (
                assessment.valid_until is not None
                and assessment.valid_until < validation_date
            )
        ):
            _append_unique(insufficient, "SECURITY_ASSESSMENT_MISSING_OR_STALE")

    reasons = tuple(invalid + insufficient)
    status: ComplianceStatus
    if invalid:
        status = "INVALID"
    elif insufficient:
        status = "INSUFFICIENT_EVIDENCE"
    else:
        status = "VALID"
    return ComplianceValidationResult(
        profile=deployment.compliance_profile,
        policy_version=deployment.compliance_policy_version,
        status=status,
        reason_codes=reasons,
        validated_at=validated_at,
        deployment_id=deployment.deployment_id,
    )


class ComplianceService:
    @staticmethod
    def require_current_deployment(
        db: Session,
        *,
        tenant_id: UUID,
        configured_deployment_mode: str,
    ) -> Deployment:
        deployments = list(
            db.execute(
                select(Deployment).where(
                    Deployment.tenant_id == tenant_id,
                    Deployment.deployment_mode == configured_deployment_mode,
                    Deployment.lifecycle_status != "RETIRED",
                )
            ).scalars()
        )
        if len(deployments) != 1:
            raise ComplianceContextUnavailable("Current deployment is unavailable.")
        return deployments[0]

    @staticmethod
    def validate(
        db: Session,
        *,
        tenant_id: UUID,
        configured_deployment_mode: str,
        app_version: str,
        source_commit_sha: str | None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> ComplianceValidationResult:
        deployment = ComplianceService.require_current_deployment(
            db,
            tenant_id=tenant_id,
            configured_deployment_mode=configured_deployment_mode,
        )
        clock_value = clock()
        if clock_value.tzinfo is None or clock_value.utcoffset() is None:
            raise ComplianceContextUnavailable("Compliance trusted time is unavailable.")
        validated_at = clock_value.astimezone(timezone.utc)
        if (
            deployment.compliance_profile == "STANDARD"
            and deployment.compliance_policy_version is None
        ):
            return ComplianceValidationResult(
                profile="STANDARD",
                policy_version=None,
                status="VALID",
                reason_codes=(),
                validated_at=validated_at,
                deployment_id=deployment.deployment_id,
            )
        if deployment.compliance_profile != "TW_GOV_ELIGIBLE":
            return ComplianceValidationResult(
                profile=deployment.compliance_profile,
                policy_version=deployment.compliance_policy_version,
                status="INVALID",
                reason_codes=("COMPLIANCE_PROFILE_STATE_INVALID",),
                validated_at=validated_at,
                deployment_id=deployment.deployment_id,
            )
        try:
            policy = load_compliance_policy(deployment.compliance_policy_version or "")
        except CompliancePolicyNotFound:
            return ComplianceValidationResult(
                profile=deployment.compliance_profile,
                policy_version=deployment.compliance_policy_version,
                status="INVALID",
                reason_codes=("POLICY_VERSION_MISMATCH",),
                validated_at=validated_at,
                deployment_id=deployment.deployment_id,
            )
        providers = list(
            db.execute(
                select(ModelProviderComplianceMetadata).where(
                    ModelProviderComplianceMetadata.tenant_id == tenant_id,
                    ModelProviderComplianceMetadata.deployment_id == deployment.deployment_id,
                    ModelProviderComplianceMetadata.enabled.is_(True),
                )
            ).scalars()
        )
        evidence_records = list(
            db.execute(
                select(ComplianceEvidenceRecord).where(
                    ComplianceEvidenceRecord.tenant_id == tenant_id,
                    ComplianceEvidenceRecord.deployment_id == deployment.deployment_id,
                )
            ).scalars()
        )
        return evaluate_tw_gov_compliance(
            deployment=deployment,
            providers=providers,
            evidence_records=evidence_records,
            policy=policy,
            app_version=app_version,
            source_commit_sha=source_commit_sha,
            validated_at=validated_at,
        )

    @staticmethod
    def require_model_capability(db: Session, **kwargs: object) -> ComplianceValidationResult:
        result = ComplianceService.validate(db, **kwargs)
        if result.status != "VALID":
            raise ModelCapabilityUnavailable("Model capability is unavailable.")
        return result
