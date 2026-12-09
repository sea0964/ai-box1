from __future__ import annotations

import pytest

from app.auth import ExternalIdentity
from app.config import Settings
from app import context_services as module


class ProbeSession:
    def __init__(self) -> None:
        self.subject_lookups = 0

    def scalars(self, _statement):
        self.subject_lookups += 1
        return self

    def all(self):
        return []


def configured_settings(origin: str) -> Settings:
    return Settings(
        _env_file=None,
        postgres_password="test-only",
        bootstrap_token="test-only",
        deployment_environment="DEVELOPMENT",
        ai_box_public_origin="https://customer.example.com",
        ai_box_keycloak_public_origin=origin,
        keycloak_issuer=f"{origin}/realms/aibox",
        ai_box_line_handoff_enabled="false",
        ai_box_line_handoff_key_policy_json='{"v1":null}',
        ai_box_line_handoff_recovery_not_before="0",
        ai_box_line_handoff_config_generation="1",
    )


def reconcile_probe(db, issuer: str, **overrides):
    options = dict(
        tenant=None,
        deployment=None,
        instance=None,
        role=None,
        external_identity=ExternalIdentity(
            provider="KEYCLOAK",
            issuer=issuer,
            subject="installer-owned-human",
            username="installer-admin",
            email="admin@example.invalid",
            assurance="STANDARD",
        ),
        configured_deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        deployment_environment="DEVELOPMENT",
    )
    options.update(overrides)
    return module.DeploymentContextService._reconcile_initial_admin_issuer_cutover(
        db, **options
    )


@pytest.mark.parametrize("origin", ["https://login.customer.example.com", "https://identity.example.com:8443"])
def test_configured_exact_public_issuer_reaches_legacy_graph_check(monkeypatch, origin):
    settings = configured_settings(origin)
    monkeypatch.setattr(module, "get_settings", lambda: settings, raising=False)
    db = ProbeSession()

    assert reconcile_probe(db, settings.keycloak_issuer) is None
    assert db.subject_lookups == 1


@pytest.mark.parametrize(
    "issuer",
    [
        "https://foreign.example.com/realms/aibox",
        "https://login.customer.example.com/realms/other",
        "https://login.customer.example.com/realms/aibox/",
        "http://localhost:8081/realms/aibox",
    ],
)
def test_foreign_or_noncanonical_issuer_never_reaches_legacy_graph(monkeypatch, issuer):
    settings = configured_settings("https://login.customer.example.com")
    monkeypatch.setattr(module, "get_settings", lambda: settings, raising=False)
    db = ProbeSession()

    assert reconcile_probe(db, issuer) is None
    assert db.subject_lookups == 0


@pytest.mark.parametrize(
    "override",
    [
        {"configured_deployment_mode": "ON_SITE"},
        {"deployment_environment": "PRODUCTION"},
        {"deployment_environment": "TEST"},
    ],
)
def test_existing_cutover_profile_restrictions_remain_closed(monkeypatch, override):
    settings = configured_settings("https://login.customer.example.com")
    monkeypatch.setattr(module, "get_settings", lambda: settings, raising=False)
    db = ProbeSession()

    assert reconcile_probe(db, settings.keycloak_issuer, **override) is None
    assert db.subject_lookups == 0


def test_loopback_config_cannot_enable_public_issuer_cutover(monkeypatch):
    settings = configured_settings("http://localhost:8081")
    monkeypatch.setattr(module, "get_settings", lambda: settings, raising=False)
    db = ProbeSession()

    assert reconcile_probe(db, settings.keycloak_issuer) is None
    assert db.subject_lookups == 0
