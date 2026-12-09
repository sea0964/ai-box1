"""Plan-Item: V1-INTEGRATED-DELIVERY; stable access audit contract, not alert rules."""
from pathlib import Path


def test_security_event_view_access_audit_is_a_domain_contract():
    policy = (Path(__file__).parents[1] / "docs/EVENT_ALERT_MODEL.md").read_text(encoding="utf-8")
    assert "## Security Event View access audit v1" in policy
    contract = policy.split("## Security Event View access audit v1", 1)[1].split("\n## ", 1)[0]
    for required in (
        "security.event_viewed", "TENANT_ADMIN", "security_event_view",
        "result=SUCCESS", "returned_count", "SECURITY_EVENT_READ", "permission.denied",
        "schema_version=1", "不複製", "不觸發 Alert",
    ):
        assert required in contract
