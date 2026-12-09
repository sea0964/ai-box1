"""AI Box Gateway application package."""

import os as _os

# Product timestamps are validated as aware UTC values in several places (LINE
# account linking, connector reconciliation, request fingerprints). PostgreSQL
# returns timestamptz in the *session* time zone, which defaults to the server
# or database setting. libpq reads PGTZ for every new connection, so pinning it
# here makes every connection opened by this process (API, workers, Alembic,
# scripts importing app) use UTC even when an on-site database is configured
# with a local time zone. Stored instants are unchanged; only their rendering is.
_os.environ["PGTZ"] = "UTC"

# Import once at package initialization so Alembic, the application runtime,
# and tests all observe the same database constraint metadata.
from app import schema_contracts as _schema_contracts  # noqa: F401,E402
