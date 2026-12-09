from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.compliance_policy import CURRENT_TW_GOV_EVIDENCE_POLICY_VERSION
from app.models import ComplianceEvidenceRecord, Deployment, Event
from app.restore_test_contract import RestoreTestResultError, load_restore_test_result


class RestoreTestEvidenceError(RuntimeError):
    pass


@dataclass(frozen=True)
class RestoreTestEvidenceOutcome:
    evidence_record_id: uuid.UUID
    restore_test_id: uuid.UUID
    status: str
    replayed: bool


class RestoreTestEvidenceService:
    def __init__(
        self,
        *,
        result_root: Path,
        source_commit_sha: str | None,
        release_version: str,
        configured_deployment_mode: str,
        expected_owner_uid: int = 0,
    ) -> None:
        self._result_root = result_root
        self._source_commit_sha = source_commit_sha
        self._release_version = release_version
        self._configured_deployment_mode = configured_deployment_mode
        self._expected_owner_uid = expected_owner_uid

    def commit_evidence(
        self,
        *,
        db: Session,
        tenant_id: uuid.UUID,
        actor_id: uuid.UUID,
        restore_test_id: uuid.UUID,
    ) -> RestoreTestEvidenceOutcome:
        if self._source_commit_sha is None or not self._release_version:
            raise RestoreTestEvidenceError("Current release identity is unavailable.")

        deployment = db.execute(
            select(Deployment)
            .where(
                Deployment.tenant_id == tenant_id,
                Deployment.deployment_mode == self._configured_deployment_mode,
                Deployment.lifecycle_status == "ACTIVE",
            )
            .with_for_update()
        ).scalars().one_or_none()
        if deployment is None:
            raise RestoreTestEvidenceError("Current deployment is unavailable.")

        try:
            result = load_restore_test_result(
                self._result_root,
                str(restore_test_id),
                expected_owner_uid=self._expected_owner_uid,
            )
        except RestoreTestResultError as exc:
            raise RestoreTestEvidenceError("Actual restore result is invalid.") from exc

        if (
            result.tenant_id != str(tenant_id)
            or result.deployment_id != str(deployment.deployment_id)
            or result.deployment_mode != deployment.deployment_mode
            or result.deployment_mode != self._configured_deployment_mode
            or result.source_commit_sha != self._source_commit_sha
            or result.source_release != self._release_version
            or result.policy_version != CURRENT_TW_GOV_EVIDENCE_POLICY_VERSION
        ):
            raise RestoreTestEvidenceError("Actual restore result does not match current context.")

        evidence_ref = f"RESTORE_TEST:{restore_test_id}"
        existing = db.execute(
            select(ComplianceEvidenceRecord).where(
                ComplianceEvidenceRecord.tenant_id == tenant_id,
                ComplianceEvidenceRecord.deployment_id == deployment.deployment_id,
                ComplianceEvidenceRecord.evidence_type == "RESTORE_TEST",
                ComplianceEvidenceRecord.evidence_ref == evidence_ref,
            )
        ).scalars().one_or_none()
        if existing is not None:
            return RestoreTestEvidenceOutcome(
                evidence_record_id=existing.evidence_record_id,
                restore_test_id=restore_test_id,
                status="RECORDED",
                replayed=True,
            )

        evidence = ComplianceEvidenceRecord(
            evidence_record_id=uuid.uuid4(),
            tenant_id=tenant_id,
            deployment_id=deployment.deployment_id,
            evidence_type="RESTORE_TEST",
            policy_version=CURRENT_TW_GOV_EVIDENCE_POLICY_VERSION,
            source_commit_sha=self._source_commit_sha,
            release_version=self._release_version,
            artifact_sha256=result.artifact_sha256,
            evidence_ref=evidence_ref,
            evidence_date=result.finished_at.date(),
            valid_until=None,
            verified_at=result.finished_at,
        )
        db.add(evidence)
        db.add(
            Event(
                event_type="restore_test.passed",
                occurred_at=result.finished_at,
                tenant_id=tenant_id,
                deployment_id=deployment.deployment_id,
                actor_type="USER",
                actor_id=actor_id,
                source="gateway.restore_test",
                severity="INFO",
                sensitivity="STANDARD",
                resource_type="restore_test",
                resource_id=str(restore_test_id),
                correlation_id=uuid.uuid4().hex,
                payload={
                    "restore_test_id": str(restore_test_id),
                    "backup_run_id": result.backup_run_id,
                    "result": "PASS",
                    "source_commit_sha": self._source_commit_sha,
                    "release_version": self._release_version,
                    "deployment_mode": result.deployment_mode,
                    "runtime_rebuild_required": True,
                },
            )
        )
        return RestoreTestEvidenceOutcome(
            evidence_record_id=evidence.evidence_record_id,
            restore_test_id=restore_test_id,
            status="RECORDED",
            replayed=False,
        )
