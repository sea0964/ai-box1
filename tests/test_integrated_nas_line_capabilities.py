"""Deployment candidate must retain NAS capability beside LINE V3."""

from app import main, models


def test_integrated_candidate_keeps_nas_acl_public_routes():
    routes = {(route.path, method) for route in main.app.routes
              for method in getattr(route, "methods", ())}
    base = "/api/v1/admin/knowledge-sources/nas-smb/acl-policy"
    assert {(base, "GET"), (base, "PUT"),
            (base + "/activate", "POST"), (base + "/revoke", "POST")} <= routes


def test_integrated_candidate_keeps_both_authority_models():
    tables = set(models.Base.metadata.tables)
    assert {"knowledge_source_acl_policies", "knowledge_source_acl_policy_subjects",
            "knowledge_source_acl_grant_provenance", "line_account_link_intents"} <= tables
    intent = models.Base.metadata.tables["line_account_link_intents"]
    assert "notification_state" in intent.columns
