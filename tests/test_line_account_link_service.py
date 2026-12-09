from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from app.line_account_link_service import (
    LineAccountLinkChallenge,
    LineAccountLinkError,
    LineAccountLinkErrorCode,
    VerifiedLineAccountLinkHandoff,
    VerifiedLineAccountLinkRedirect,
    VerifiedLineAccountLinkEvent,
    canonical_line_issuer,
)


def test_verified_success_event_requires_strict_bounded_values() -> None:
    event = VerifiedLineAccountLinkEvent(
        destination=f"U{1:032x}",
        result="ok",
        raw_nonce="A" * 43,
        line_user_id=f"U{2:032x}",
        trace_id=uuid.uuid4().hex,
    )

    assert event.result == "ok"
    assert event.raw_nonce not in repr(event)
    assert event.line_user_id not in repr(event)
    assert event.destination not in repr(event)


@pytest.mark.parametrize(
    "values",
    [
        {"destination": "invalid"},
        {"result": "unknown"},
        {"raw_nonce": "too-short"},
        {"raw_nonce": "A" * 42 + "+"},
        {"line_user_id": None},
        {"line_user_id": "invalid"},
        {"trace_id": "trace-1"},
    ],
)
def test_verified_success_event_rejects_malformed_values(
    values: dict[str, object],
) -> None:
    payload: dict[str, object] = {
        "destination": f"U{1:032x}",
        "result": "ok",
        "raw_nonce": "A" * 43,
        "line_user_id": f"U{2:032x}",
        "trace_id": uuid.uuid4().hex,
    }
    payload.update(values)

    with pytest.raises(LineAccountLinkError) as exc_info:
        VerifiedLineAccountLinkEvent(**payload)  # type: ignore[arg-type]

    assert exc_info.value.code is LineAccountLinkErrorCode.INVALID_REQUEST
    assert "invalid" in str(exc_info.value).lower()
    assert str(values) not in str(exc_info.value)


def test_verified_failed_event_forbids_untrusted_line_source() -> None:
    event = VerifiedLineAccountLinkEvent(
        destination=f"U{1:032x}",
        result="failed",
        raw_nonce="A" * 43,
        line_user_id=None,
        trace_id=uuid.uuid4().hex,
    )
    assert event.line_user_id is None

    with pytest.raises(LineAccountLinkError) as exc_info:
        VerifiedLineAccountLinkEvent(
            destination=f"U{1:032x}",
            result="failed",
            raw_nonce="A" * 43,
            line_user_id=f"U{2:032x}",
            trace_id=uuid.uuid4().hex,
        )

    assert exc_info.value.code is LineAccountLinkErrorCode.INVALID_REQUEST


def test_canonical_line_issuer_percent_encodes_provider_scope() -> None:
    assert canonical_line_issuer("provider:tw/1") == "line:provider:provider%3Atw%2F1"


def test_challenge_representation_redacts_raw_nonce() -> None:
    now = datetime(2026, 8, 31, tzinfo=timezone.utc)
    challenge = LineAccountLinkChallenge(
        link_session_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_provider_id="provider-1",
        line_channel_id="channel-1",
        destination=f"U{1:032x}",
        expires_at=now + timedelta(minutes=5),
        raw_nonce="SECRET_NONCE_VALUE_1234567890abcdef",
    )

    assert challenge.raw_nonce == "SECRET_NONCE_VALUE_1234567890abcdef"
    assert challenge.raw_nonce not in repr(challenge)


def test_verified_handoff_requires_strict_trusted_shape_and_redacts_digest() -> None:
    now = datetime(2026, 8, 31, 12, 0, tzinfo=timezone.utc)
    digest = "a" * 64

    handoff = VerifiedLineAccountLinkHandoff(
        binding_id=uuid.uuid4(),
        handoff_digest=digest,
        capsule_expires_at=now + timedelta(seconds=45),
        provider_deadline=now + timedelta(seconds=75),
    )

    assert handoff.handoff_digest == digest
    assert digest not in repr(handoff)
    assert not hasattr(handoff, "__dict__")


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("binding_id", "not-a-uuid"),
        ("handoff_digest", "A" * 64),
        ("handoff_digest", "a" * 63),
        (
            "capsule_expires_at",
            datetime(2026, 8, 31, 12, 0),
        ),
        (
            "capsule_expires_at",
            datetime(2026, 8, 31, 12, 0, 0, 1, tzinfo=timezone.utc),
        ),
        (
            "provider_deadline",
            datetime(2026, 8, 31, 12, 0, tzinfo=timezone.utc),
        ),
    ],
)
def test_verified_handoff_rejects_malformed_or_inconsistent_values(
    field_name: str,
    value: object,
) -> None:
    now = datetime(2026, 8, 31, 12, 0, tzinfo=timezone.utc)
    values: dict[str, object] = {
        "binding_id": uuid.uuid4(),
        "handoff_digest": "a" * 64,
        "capsule_expires_at": now + timedelta(seconds=45),
        "provider_deadline": now + timedelta(seconds=75),
    }
    values[field_name] = value

    with pytest.raises(LineAccountLinkError) as exc_info:
        VerifiedLineAccountLinkHandoff(**values)  # type: ignore[arg-type]

    assert exc_info.value.code is LineAccountLinkErrorCode.INVALID_REQUEST
    assert str(value) not in str(exc_info.value)


def test_verified_redirect_requires_precomputed_location_and_redacts_secrets() -> None:
    now = datetime(2026, 8, 31, 12, 0, tzinfo=timezone.utc)
    digest = "b" * 64
    raw_nonce = "N" * 43
    link_token = "provider-token"
    location = (
        "https://access.line.me/dialog/bot/accountLink"
        f"?linkToken={link_token}&nonce={raw_nonce}"
    )

    redirect = VerifiedLineAccountLinkRedirect(
        link_session_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        handoff_digest=digest,
        raw_nonce=raw_nonce,
        ticket_expires_at=now + timedelta(seconds=30),
        official_location=location,
    )

    assert redirect.official_location == location
    representation = repr(redirect)
    assert digest not in representation
    assert raw_nonce not in representation
    assert link_token not in representation
    assert location not in representation
    assert not hasattr(redirect, "__dict__")


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("link_session_id", "not-a-uuid"),
        ("binding_id", "not-a-uuid"),
        ("handoff_digest", "b" * 63),
        ("raw_nonce", "too-short"),
        (
            "ticket_expires_at",
            datetime(2026, 8, 31, 12, 0),
        ),
        ("official_location", "https://example.test/redirect"),
        (
            "official_location",
            "https://access.line.me/dialog/bot/accountLink?linkToken=x%0d%0aX:y&nonce="
            + "N" * 43,
        ),
    ],
)
def test_verified_redirect_rejects_malformed_values(
    field_name: str,
    value: object,
) -> None:
    now = datetime(2026, 8, 31, 12, 0, tzinfo=timezone.utc)
    values: dict[str, object] = {
        "link_session_id": uuid.uuid4(),
        "binding_id": uuid.uuid4(),
        "handoff_digest": "b" * 64,
        "raw_nonce": "N" * 43,
        "ticket_expires_at": now + timedelta(seconds=30),
        "official_location": (
            "https://access.line.me/dialog/bot/accountLink?linkToken=token&nonce="
            + "N" * 43
        ),
    }
    values[field_name] = value

    with pytest.raises(LineAccountLinkError) as exc_info:
        VerifiedLineAccountLinkRedirect(**values)  # type: ignore[arg-type]

    assert exc_info.value.code is LineAccountLinkErrorCode.INVALID_REQUEST
    assert str(value) not in str(exc_info.value)
