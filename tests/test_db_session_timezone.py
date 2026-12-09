"""Product database sessions are pinned to UTC regardless of the server/database default."""

from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, text


def test_importing_app_pins_libpq_session_timezone_to_utc() -> None:
    import app  # noqa: F401

    assert os.environ["PGTZ"] == "UTC"


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
def test_product_engine_session_reports_utc() -> None:
    from app.config import get_settings

    engine = create_engine(get_settings().database_url, future=True)
    try:
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT current_setting('TimeZone')")) == "UTC"
            stamp = connection.scalar(text("SELECT now()"))
            assert stamp.utcoffset().total_seconds() == 0
    finally:
        engine.dispose()
