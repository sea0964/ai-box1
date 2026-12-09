from app.models import Base


def test_compliance_metadata_is_in_product_schema() -> None:
    deployment = Base.metadata.tables["deployments"]
    assert {"compliance_profile", "compliance_policy_version"} <= set(deployment.c.keys())

    provider = Base.metadata.tables["model_provider_compliance_metadata"]
    evidence = Base.metadata.tables["compliance_evidence_records"]
    assert {"tenant_id", "deployment_id", "provider_metadata_id"} <= set(provider.c.keys())
    assert {
        "tenant_id", "deployment_id", "evidence_record_id",
        "assessment_assessor", "assessment_scope", "assessment_status",
    } <= set(evidence.c.keys())
    assert any(
        constraint.name == "fk_model_provider_compliance_tenant_deployment"
        for constraint in provider.constraints
    )
    assert any(
        constraint.name == "fk_compliance_evidence_tenant_deployment"
        for constraint in evidence.constraints
    )
    assert any(
        constraint.name == "ck_compliance_evidence_assessment_shape"
        for constraint in evidence.constraints
    )
