from __future__ import annotations

from uuid import UUID

from app.connector_runtime_reconciliation import (
    _is_historical_predecessor_event,
)


PREDECESSOR = UUID("11111111-1111-4111-8111-111111111111")
CURRENT = UUID("22222222-2222-4222-8222-222222222222")
OTHER = UUID("33333333-3333-4333-8333-333333333333")


def test_old_completed_event_is_history_for_a_replaced_runtime_generation() -> None:
    assert _is_historical_predecessor_event(
        {
            "previous_runtime_mapping_id": str(PREDECESSOR),
            "runtime_mapping_id": str(PREDECESSOR),
        },
        previous_runtime_mapping_id=PREDECESSOR,
        current_runtime_mapping_id=None,
    )


def test_old_started_event_without_runtime_mapping_id_is_history() -> None:
    assert _is_historical_predecessor_event(
        {
            "previous_runtime_mapping_id": str(PREDECESSOR),
            "runtime_mapping_id": None,
        },
        previous_runtime_mapping_id=PREDECESSOR,
        current_runtime_mapping_id=CURRENT,
    )


def test_current_mapping_event_is_not_historical() -> None:
    assert not _is_historical_predecessor_event(
        {
            "previous_runtime_mapping_id": str(PREDECESSOR),
            "runtime_mapping_id": str(CURRENT),
        },
        previous_runtime_mapping_id=PREDECESSOR,
        current_runtime_mapping_id=CURRENT,
    )


def test_unrelated_mapping_event_is_not_historical() -> None:
    assert not _is_historical_predecessor_event(
        {
            "previous_runtime_mapping_id": str(OTHER),
            "runtime_mapping_id": str(OTHER),
        },
        previous_runtime_mapping_id=PREDECESSOR,
        current_runtime_mapping_id=None,
    )


def test_mismatched_predecessor_metadata_is_not_historical() -> None:
    assert not _is_historical_predecessor_event(
        {
            "previous_runtime_mapping_id": str(OTHER),
            "runtime_mapping_id": str(PREDECESSOR),
        },
        previous_runtime_mapping_id=PREDECESSOR,
        current_runtime_mapping_id=None,
    )


def test_known_ancestor_event_is_history_for_replaced_runtime_generation() -> None:
    assert _is_historical_predecessor_event(
        {
            "previous_runtime_mapping_id": str(OTHER),
            "runtime_mapping_id": str(PREDECESSOR),
        },
        previous_runtime_mapping_id=PREDECESSOR,
        current_runtime_mapping_id=None,
        historical_runtime_mapping_ids=(str(PREDECESSOR), str(OTHER)),
    )
