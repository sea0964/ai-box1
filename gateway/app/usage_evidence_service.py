from __future__ import annotations

import io
import json
import uuid
from collections.abc import Callable
from datetime import datetime, timezone

from sqlalchemy import distinct, func, or_, select, text
from sqlalchemy.orm import Session

from app.export_artifact import (
    ARTIFACT_SCHEMA_VERSION,
    USAGE_EVIDENCE_FORMAT,
    ArtifactGenerationError,
    DownloadArtifact,
    canonical_json_bytes,
    require_release_identity,
    sha256_bytes,
)
from app.models import Deployment, Document, Event, KnowledgeSource, Message, MessageCitation


ANSWER_STATUSES = (
    "ANSWERED",
    "PARTIAL",
    "UNVERIFIED",
    "NO_SOURCE",
    "TOOL_FAILED",
    "DENIED",
    "UNANSWERED",
)
MAX_EXPLICIT_SOURCE_STATUS_BUCKETS = 31


class UsageEvidenceContextUnavailable(ArtifactGenerationError):
    pass


def _bounded_distribution(rows: list[tuple[str, int]]) -> dict[str, object]:
    ordered = sorted((str(status), int(count)) for status, count in rows)
    retained = ordered[:MAX_EXPLICIT_SOURCE_STATUS_BUCKETS]
    overflow = sum(count for _, count in ordered[MAX_EXPLICIT_SOURCE_STATUS_BUCKETS:])
    return {
        "counts": dict(retained),
        "overflow_count": overflow,
    }


def _begin_read_snapshot(db: Session) -> None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))


class UsageEvidenceService:
    def __init__(self, *, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def generate(
        self,
        *,
        tenant_id: uuid.UUID,
        configured_deployment_mode: str,
        period_start: datetime,
        period_end: datetime,
        source_commit_sha: str | None,
        release_version: str,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> DownloadArtifact:
        commit_sha = require_release_identity(
            source_commit_sha=source_commit_sha,
            release_version=release_version,
        )
        clock_value = clock()
        if clock_value.tzinfo is None or clock_value.utcoffset() is None:
            raise ArtifactGenerationError("Usage evidence trusted time is unavailable.")
        generated_at = clock_value.astimezone(timezone.utc)
        start = self._normalize_period_value(period_start)
        end = self._normalize_period_value(period_end)
        if start >= end or end > generated_at:
            raise ArtifactGenerationError("Usage evidence period is invalid.")
        report_id = uuid.uuid4()

        with self._session_factory() as db:
            _begin_read_snapshot(db)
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
                raise UsageEvidenceContextUnavailable("Current deployment is unavailable.")
            deployment = deployments[0]
            metrics = self._metrics(
                db,
                tenant_id=tenant_id,
                deployment_id=deployment.deployment_id,
                period_start=start,
                period_end=end,
                snapshot_as_of=generated_at,
            )

        report = {
            "format": USAGE_EVIDENCE_FORMAT,
            "report_version": 1,
            "schema_version": ARTIFACT_SCHEMA_VERSION,
            "report_id": str(report_id),
            "tenant_id": str(tenant_id),
            "deployment_id": str(deployment.deployment_id),
            "period_start": start.isoformat(),
            "period_end": end.isoformat(),
            "generated_at": generated_at.isoformat(),
            "source_commit_sha": commit_sha,
            "source_release": release_version,
            "metrics": metrics,
        }
        payload = canonical_json_bytes(report)
        try:
            if json.loads(payload) != report:
                raise ArtifactGenerationError("Usage evidence validation failed.")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ArtifactGenerationError("Usage evidence validation failed.") from exc
        return DownloadArtifact(
            artifact_id=report_id,
            media_type="application/json",
            filename="aibox-usage-evidence-v1.json",
            size_bytes=len(payload),
            sha256=sha256_bytes(payload),
            generated_at=generated_at,
            deployment_id=deployment.deployment_id,
            stream=io.BytesIO(payload),
        )

    @staticmethod
    def _normalize_period_value(value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ArtifactGenerationError("Usage evidence period must include a timezone.")
        return value.astimezone(timezone.utc)

    @staticmethod
    def _metrics(
        db: Session,
        *,
        tenant_id: uuid.UUID,
        deployment_id: uuid.UUID,
        period_start: datetime,
        period_end: datetime,
        snapshot_as_of: datetime,
    ) -> dict[str, object]:
        message_period = (
            Message.tenant_id == tenant_id,
            Message.created_at >= period_start,
            Message.created_at < period_end,
        )
        active_user_count = db.scalar(
            select(func.count(distinct(Message.membership_id))).where(
                *message_period,
                Message.role == "USER",
                Message.membership_id.is_not(None),
            )
        ) or 0
        question_count = db.scalar(
            select(func.count()).select_from(Message).where(*message_period, Message.role == "USER")
        ) or 0
        answer_rows = list(
            db.execute(
                select(Message.answer_status, func.count())
                .where(*message_period, Message.role == "ASSISTANT")
                .group_by(Message.answer_status)
            ).all()
        )
        answer_status_counts = {status: 0 for status in ANSWER_STATUSES}
        for answer_status, count in answer_rows:
            if answer_status in answer_status_counts:
                answer_status_counts[answer_status] = int(count)
        answer_count = sum(answer_status_counts.values())

        citation_period = (
            MessageCitation.tenant_id == tenant_id,
            Message.created_at >= period_start,
            Message.created_at < period_end,
        )
        citation_join = MessageCitation.__table__.join(
            Message.__table__,
            (MessageCitation.tenant_id == Message.tenant_id)
            & (MessageCitation.message_id == Message.message_id),
        )
        citation_count = db.scalar(
            select(func.count()).select_from(citation_join).where(*citation_period)
        ) or 0
        cited_source_count = db.scalar(
            select(func.count(distinct(MessageCitation.source_id)))
            .select_from(citation_join)
            .where(*citation_period, MessageCitation.source_id.is_not(None))
        ) or 0
        cited_document_count = db.scalar(
            select(func.count(distinct(MessageCitation.document_id)))
            .select_from(citation_join)
            .where(*citation_period)
        ) or 0
        citation_document_join = citation_join.join(
            Document.__table__,
            (MessageCitation.tenant_id == Document.tenant_id)
            & (MessageCitation.document_id == Document.document_id),
        )
        cited_knowledge_base_count = db.scalar(
            select(func.count(distinct(Document.knowledge_base_id)))
            .select_from(citation_document_join)
            .where(*citation_period)
        ) or 0

        event_period = (
            Event.tenant_id == tenant_id,
            Event.occurred_at >= period_start,
            Event.occurred_at < period_end,
            or_(Event.deployment_id.is_(None), Event.deployment_id == deployment_id),
        )
        counted_event_types = (
            "permission.denied",
            "compliance.validation.insufficient_evidence",
            "customer_data_export.generated",
        )
        event_counts = {
            event_type: int(count)
            for event_type, count in db.execute(
                select(Event.event_type, func.count())
                .where(*event_period, Event.event_type.in_(counted_event_types))
                .group_by(Event.event_type)
            ).all()
        }
        health_rows = list(
            db.execute(
                select(KnowledgeSource.health_status, func.count())
                .where(KnowledgeSource.tenant_id == tenant_id)
                .group_by(KnowledgeSource.health_status)
            ).all()
        )
        freshness_rows = list(
            db.execute(
                select(KnowledgeSource.freshness_status, func.count())
                .where(KnowledgeSource.tenant_id == tenant_id)
                .group_by(KnowledgeSource.freshness_status)
            ).all()
        )

        return {
            "active_user_count": int(active_user_count),
            "question_count": int(question_count),
            "answer_count": int(answer_count),
            "answer_status_counts": answer_status_counts,
            "insufficient_evidence_answer_count": answer_status_counts["PARTIAL"],
            "permission_denied_event_count": event_counts.get("permission.denied", 0),
            "compliance_insufficient_evidence_event_count": event_counts.get(
                "compliance.validation.insufficient_evidence", 0
            ),
            "citation_count": int(citation_count),
            "cited_knowledge_base_count": int(cited_knowledge_base_count),
            "cited_source_count": int(cited_source_count),
            "cited_document_count": int(cited_document_count),
            "knowledge_source_status_snapshot": {
                "as_of": snapshot_as_of.isoformat(),
                "health_status_distribution": _bounded_distribution(health_rows),
                "freshness_status_distribution": _bounded_distribution(freshness_rows),
            },
            "prior_admin_export_event_count": event_counts.get(
                "customer_data_export.generated", 0
            ),
        }
