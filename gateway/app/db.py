from collections.abc import Generator
from functools import lru_cache

from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.config import get_settings


@lru_cache
def get_engine():
    return create_engine(
        get_settings().database_url,
        pool_pre_ping=True,
        future=True,
    )


@lru_cache
def get_session_factory() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), autoflush=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()


def _require_canonical_single_host_database_url(database_url: object) -> URL:
    if not isinstance(database_url, URL):
        raise RuntimeError(
            "LINE account-link database URL must be canonical and single-host"
        )
    host = database_url.host
    query = database_url.query
    if (
        database_url.drivername != "postgresql+psycopg"
        or not isinstance(host, str)
        or not host
        or host.strip() != host
        or "," in host
        or "host" in query
        or "hostaddr" in query
    ):
        raise RuntimeError(
            "LINE account-link database URL must be canonical and single-host"
        )
    return database_url


@lru_cache
def get_line_account_link_engine():
    database_url = _require_canonical_single_host_database_url(
        get_settings().database_url
    )
    return create_engine(
        database_url,
        poolclass=NullPool,
        pool_pre_ping=False,
        connect_args={
            "connect_timeout": 2,
            "options": "-c statement_timeout=2000 -c lock_timeout=1000",
        },
        future=True,
    )


@lru_cache
def get_line_account_link_session_factory() -> sessionmaker[Session]:
    return sessionmaker(
        bind=get_line_account_link_engine(),
        autoflush=False,
        expire_on_commit=False,
    )


def get_line_account_link_db() -> Generator[Session, None, None]:
    session = get_line_account_link_session_factory()()
    try:
        yield session
    finally:
        session.close()
