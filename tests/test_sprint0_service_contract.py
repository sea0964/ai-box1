from app.context_services import (
    DeploymentContextService,
    EventService,
    IdentityContextService,
    TenantContextService,
)
from app.secret_store import SecretStore


def test_sprint0_service_layer_contract_is_implemented() -> None:
    assert callable(TenantContextService.first_tenant_id)
    assert callable(TenantContextService.require_active_tenant)
    assert callable(IdentityContextService.resolve)
    assert callable(DeploymentContextService.bootstrap_dedicated)
    assert callable(EventService.record_bootstrap_succeeded)
    assert SecretStore is not None
