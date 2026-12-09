"""Database contracts that must stay aligned with Alembic-managed schema.

The ORM models predate several hardening migrations. Keep the database-enforced
state sets and DDL ordering hints in one small registration module so every
consumer of ``Base.metadata`` sees the same constraints as the migrated schema.
"""

from sqlalchemy import CheckConstraint, ForeignKeyConstraint

from app.models import Base

DEPLOYMENT_MODES = (
    "CUSTOMER_OWNED_CLOUD_PRIVATE",
    "ON_SITE",
)
LIFECYCLE_STATUSES = (
    "PROVISIONING",
    "ACTIVE",
    "MAINTENANCE",
    "MIGRATING",
    "SUSPENDED",
    "RETIRED",
)
HEALTH_STATUSES = (
    "HEALTHY",
    "WARNING",
    "CRITICAL",
    "OFFLINE",
    "UNKNOWN",
)
COMPLIANCE_PROFILES = ("STANDARD", "TW_GOV_ELIGIBLE")


def _sql_in(column: str, values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({quoted})"


def _ensure_check(table_name: str, name: str, expression: str) -> None:
    table = Base.metadata.tables[table_name]
    if any(constraint.name == name for constraint in table.constraints):
        return
    table.append_constraint(CheckConstraint(expression, name=name))


def _mark_use_alter(table_name: str, constraint_name: str) -> None:
    table = Base.metadata.tables[table_name]
    for constraint in table.constraints:
        if isinstance(constraint, ForeignKeyConstraint) and constraint.name == constraint_name:
            # documents.active_document_version_id points back to document_versions,
            # while document_versions.document_id points to documents. Marking one
            # edge as ALTER breaks SQLAlchemy's DDL-sort cycle without changing the
            # actual PostgreSQL foreign-key contract.
            constraint.use_alter = True
            return
    raise RuntimeError(f"Expected foreign key constraint {constraint_name!r} on {table_name!r}")


def register_schema_contracts() -> None:
    _ensure_check(
        "deployments",
        "ck_deployments_deployment_mode",
        _sql_in("deployment_mode", DEPLOYMENT_MODES),
    )
    _ensure_check(
        "deployments",
        "ck_deployments_lifecycle_status",
        _sql_in("lifecycle_status", LIFECYCLE_STATUSES),
    )
    _ensure_check(
        "deployments",
        "ck_deployments_health_status",
        _sql_in("health_status", HEALTH_STATUSES),
    )
    _ensure_check(
        "deployments",
        "ck_deployments_compliance_profile",
        _sql_in("compliance_profile", COMPLIANCE_PROFILES),
    )
    _ensure_check(
        "deployments",
        "ck_deployments_compliance_policy_version",
        "(compliance_profile = 'STANDARD' AND compliance_policy_version IS NULL) OR "
        "(compliance_profile = 'TW_GOV_ELIGIBLE' AND compliance_policy_version IS NOT NULL "
        "AND length(compliance_policy_version) BETWEEN 1 AND 96)",
    )
    _ensure_check(
        "instances",
        "ck_instances_lifecycle_status",
        _sql_in("lifecycle_status", LIFECYCLE_STATUSES),
    )
    _ensure_check(
        "instances",
        "ck_instances_health_status",
        _sql_in("health_status", HEALTH_STATUSES),
    )
    _mark_use_alter("documents", "fk_documents_active_version")


register_schema_contracts()
