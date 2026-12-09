from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.pool import NullPool

from app import db as db_module


def _database_url(*, host: str = "postgres") -> URL:
    return URL.create(
        drivername="postgresql+psycopg",
        username="aibox",
        password="test-only",
        host=host,
        port=5432,
        database="aibox",
    )


@pytest.fixture(autouse=True)
def clear_database_factory_caches() -> None:
    db_module.get_line_account_link_engine.cache_clear()
    db_module.get_line_account_link_session_factory.cache_clear()
    yield
    db_module.get_line_account_link_engine.cache_clear()
    db_module.get_line_account_link_session_factory.cache_clear()


def test_handoff_engine_uses_same_url_with_nullpool_and_exact_connect_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = _database_url()
    captured: dict[str, object] = {}

    def capture_create_engine(url: URL, **kwargs: object) -> object:
        captured["url"] = url
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(
        db_module,
        "get_settings",
        lambda: SimpleNamespace(database_url=database_url),
    )
    monkeypatch.setattr(db_module, "create_engine", capture_create_engine)

    db_module.get_line_account_link_engine()

    assert captured == {
        "url": database_url,
        "poolclass": NullPool,
        "pool_pre_ping": False,
        "connect_args": {
            "connect_timeout": 2,
            "options": "-c statement_timeout=2000 -c lock_timeout=1000",
        },
        "future": True,
    }


@pytest.mark.parametrize(
    "database_url",
    [
        _database_url(host="postgres-a,postgres-b"),
        URL.create(
            drivername="postgresql+psycopg",
            username="aibox",
            password="test-only",
            host="postgres",
            port=5432,
            database="aibox",
            query={"host": ("postgres-a", "postgres-b")},
        ),
    ],
)
def test_handoff_engine_rejects_multi_host_database_urls(
    monkeypatch: pytest.MonkeyPatch,
    database_url: URL,
) -> None:
    monkeypatch.setattr(
        db_module,
        "get_settings",
        lambda: SimpleNamespace(database_url=database_url),
    )

    with pytest.raises(RuntimeError, match="single-host"):
        db_module.get_line_account_link_engine()


def test_handoff_session_factory_is_short_lived_and_not_generic_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = _database_url()
    monkeypatch.setattr(
        db_module,
        "get_settings",
        lambda: SimpleNamespace(database_url=database_url),
    )

    engine = db_module.get_line_account_link_engine()
    factory = db_module.get_line_account_link_session_factory()

    assert isinstance(engine.pool, NullPool)
    assert engine.pool._pre_ping is False
    assert factory.kw["autoflush"] is False
    assert factory.kw["expire_on_commit"] is False
    assert factory.kw["bind"] is engine
    assert factory is not db_module.get_session_factory()


@pytest.mark.skipif(
    os.getenv("RUN_DATABASE_INTEGRATION") != "1",
    reason="database integration test requires RUN_DATABASE_INTEGRATION=1",
)
def test_handoff_nullpool_bypasses_exhausted_generic_pool_and_sets_server_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = URL.create(
        drivername="postgresql+psycopg",
        username=os.getenv("POSTGRES_USER", "aibox"),
        password=os.environ["POSTGRES_PASSWORD"],
        host=os.getenv("POSTGRES_HOST", "localhost"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        database=os.getenv("POSTGRES_DB", "aibox"),
    )
    generic = create_engine(
        database_url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.01,
    )
    monkeypatch.setattr(
        db_module,
        "get_settings",
        lambda: SimpleNamespace(database_url=database_url),
    )
    dedicated = db_module.get_line_account_link_engine()

    try:
        with generic.connect():
            with pytest.raises(SQLAlchemyTimeoutError):
                generic.connect()
            with dedicated.connect() as connection:
                assert connection.scalar(text("SHOW statement_timeout")) == "2s"
                assert connection.scalar(text("SHOW lock_timeout")) == "1s"
    finally:
        generic.dispose()
        dedicated.dispose()
