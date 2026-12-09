from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.export_artifact import ArtifactGenerationError
from app.usage_evidence_service import (
    MAX_EXPLICIT_SOURCE_STATUS_BUCKETS,
    UsageEvidenceService,
    _bounded_distribution,
)


NOW = datetime(2028, 3, 1, tzinfo=timezone.utc)


def no_session():
    raise AssertionError("period validation must run before database reads")


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (NOW, NOW),
        (NOW, NOW - timedelta(seconds=1)),
        (NOW, NOW + timedelta(seconds=1)),
        (datetime(2028, 2, 1), NOW),
    ],
)
def test_invalid_period_is_rejected_before_database_read(start: datetime, end: datetime) -> None:
    service = UsageEvidenceService(session_factory=no_session)
    with pytest.raises(ArtifactGenerationError):
        service.generate(
            tenant_id=uuid4(),
            configured_deployment_mode="ON_SITE",
            period_start=start,
            period_end=end,
            source_commit_sha="a" * 40,
            release_version="1.2.3",
            clock=lambda: NOW,
        )


def test_source_status_distribution_has_a_closed_output_bound() -> None:
    rows = [(f"STATUS_{index:02d}", index + 1) for index in range(40)] + [("OTHER", 1000)]
    result = _bounded_distribution(rows)
    counts = result["counts"]
    assert isinstance(counts, dict)
    assert len(counts) == MAX_EXPLICIT_SOURCE_STATUS_BUCKETS
    assert counts["OTHER"] == 1000
    assert result["overflow_count"] == sum(range(MAX_EXPLICIT_SOURCE_STATUS_BUCKETS, 41))
    assert sum(counts.values()) + result["overflow_count"] == 1000 + sum(range(1, 41))


def test_source_status_distribution_without_overflow_is_exact() -> None:
    result = _bounded_distribution([("HEALTHY", 3), ("OTHER", 7)])
    assert result == {
        "counts": {"HEALTHY": 3, "OTHER": 7},
        "overflow_count": 0,
    }
