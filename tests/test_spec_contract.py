from __future__ import annotations
from pathlib import Path
from typing import get_args
from app.config import DeploymentMode as SettingsDeploymentMode
from app.schemas import DedicatedBootstrapDeploymentMode
from app.schemas import DeploymentMode as SchemaDeploymentMode
ROOT = Path(__file__).resolve().parents[1]
FORMAL_MODES = {'CUSTOMER_OWNED_CLOUD_PRIVATE', 'ON_SITE'}
DEDICATED_BOOTSTRAP_MODES = {'CUSTOMER_OWNED_CLOUD_PRIVATE', 'ON_SITE'}
HIGH_AUTHORITY_DOCS = ['AGENTS.md', 'README.md', 'docs/CURRENT_SCOPE.md', 'docs/PRODUCT.md', 'docs/PRODUCT_PRINCIPLES.md', 'docs/PRODUCT_DEFAULTS.md', 'docs/ARCHITECTURE.md', 'docs/DELIVERY_MODELS.md', 'docs/ROADMAP.md', 'docs/SPECIFICATION_AUTHORITY.md']
FORMAL_POLICY_DOCS = HIGH_AUTHORITY_DOCS + ['docs/SME_OPERATING_ASSUMPTIONS.md', 'docs/ENTERPRISE_KNOWLEDGE_OWN_INTEGRATE.md', 'docs/ENTERPRISE_KNOWLEDGE_V1_TECHNICAL_BOM.md', 'docs/THIRD_PARTY_COMPONENT_REVIEW.md', 'docs/DEVELOPMENT_SPRINT_PLAN.md', 'docs/PLATFORM_BOUNDARIES.md', 'docs/RUNTIME_SOURCE_OF_TRUTH.md', 'docs/CORE_DATA_MODEL.md', 'docs/IDENTITY_CHANNEL_MODEL.md', 'docs/IDENTITY_ACCESS_POLICY.md', 'docs/SECURITY.md', 'docs/SECRETS_CREDENTIAL_POLICY.md', 'docs/ACTION_POLICY_ENGINE.md', 'docs/TOOL_MCP_GOVERNANCE_POLICY.md', 'docs/ENTERPRISE_CONNECTOR_FRAMEWORK.md', 'docs/EMAIL_CONNECTOR_POLICY.md', 'docs/EXTERNAL_MODEL_POLICY.md', 'docs/TW_GOV_COMPLIANCE_PROFILE_POLICY.md', 'docs/KNOWLEDGE_SOURCE_CONNECTORS.md', 'docs/KNOWLEDGE_PARSING_POLICY.md', 'docs/KNOWLEDGE_RETRIEVAL_POLICY.md', 'docs/LOGGING.md', 'docs/EVENT_ALERT_MODEL.md', 'docs/REPORTING_AUDIT.md', 'docs/RETENTION_EXPORT_POLICY.md', 'docs/CONFIG_CHANGE_AUDIT.md', 'docs/BUSINESS_IMPACT.md', 'docs/BACKUP_RECOVERY_POLICY.md', 'docs/RECOVERY_ESCROW_POLICY.md', 'docs/UPDATE_POLICY.md', 'docs/DEPLOYMENT_MIGRATION_POLICY.md', 'docs/RELIABILITY_CAPACITY.md', 'docs/LICENSE_ENTITLEMENT_POLICY.md', 'docs/PROVISIONING_POLICY.md', 'docs/OFFBOARDING_POLICY.md', 'docs/GOVERNANCE_DESIGN.md', 'docs/OSS_BRANDING_POLICY.md']
STALE_SCOPE_PHRASES = ['SaaS 零成本預留', 'SaaS 相容性預留', 'SaaS 是正式第三種 Delivery Mode', 'SaaS 模式本身已定案', 'SaaS 模式已定案', 'SaaS、Cloud Private、On-site 都是正式產品模式']
CORE_BOUNDARY_DOCS = ['README.md', 'deploy/cloud-private/README.md', 'docs/DELIVERY_MODELS.md', 'docs/PROVISIONING_POLICY.md']
STALE_FIXED_RUNTIME_PHRASES = ['PostgreSQL + pgvector', 'Valkey + Celery', 'Celery Worker', 'Valkey 作 AI Box Cache / Celery Broker']

def read(path: str) -> str:
    return (ROOT / path).read_text(encoding='utf-8')

def test_application_modes_match_current_private_delivery_authority() -> None:
    assert set(get_args(SettingsDeploymentMode)) == FORMAL_MODES
    assert set(get_args(SchemaDeploymentMode)) == FORMAL_MODES
    assert set(get_args(DedicatedBootstrapDeploymentMode)) == DEDICATED_BOOTSTRAP_MODES

def test_high_authority_docs_name_all_formal_delivery_modes() -> None:
    for path in HIGH_AUTHORITY_DOCS:
        text = read(path)
        missing = {mode for mode in FORMAL_MODES if mode not in text}
        assert not missing, f'{path} is missing formal delivery modes: {sorted(missing)}'

def test_formal_policies_do_not_reintroduce_retired_saas_scope_language() -> None:
    for path in FORMAL_POLICY_DOCS:
        text = read(path)
        found = [phrase for phrase in STALE_SCOPE_PHRASES if phrase in text]
        assert not found, f'{path} contains retired SaaS scope language: {found}'

def test_sprint0_uses_only_current_private_delivery_modes() -> None:
    text = read('docs/DEVELOPMENT_SPRINT_PLAN.md')
    assert 'CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE' in text
    assert 'SaaS、Billing、Multi-tenant SaaS 是 Future / Reserved' in text
    assert 'Deployment Bootstrap' in text or 'Bootstrap' in text
    assert '明确拒绝 `SAAS`' in text or '明確拒絕 `SAAS`' in text

def test_core_boundary_docs_do_not_fix_optional_runtime_implementations() -> None:
    for path in CORE_BOUNDARY_DOCS:
        text = read(path)
        found = [phrase for phrase in STALE_FIXED_RUNTIME_PHRASES if phrase in text]
        assert not found, f'{path} fixes optional runtime implementations: {found}'

def test_customer_release_does_not_inherit_hero_dify_approval() -> None:
    text = read('docs/THIRD_PARTY_COMPONENT_REVIEW.md')
    dify_row = next((line for line in text.splitlines() if line.startswith('| Dify |')))
    assert 'PINNED HERO / POC RUNTIME' in dify_row
    assert '`REVIEW_REQUIRED`' in dify_row

def test_runtime_binding_review_closes_one_tenant_safe_product_contract() -> None:
    core = read('docs/CORE_DATA_MODEL.md')
    runtime = read('docs/RUNTIME_SOURCE_OF_TRUTH.md')
    sprint = read('docs/DEVELOPMENT_SPRINT_PLAN.md')
    secrets = read('docs/SECRETS_CREDENTIAL_POLICY.md')
    technical_bom = read('docs/ENTERPRISE_KNOWLEDGE_V1_TECHNICAL_BOM.md')
    for document in (core, runtime, sprint, technical_bom):
        assert 'knowledge_runtime_bindings' in document
        for binding_status in ('PROVISIONING', 'ACTIVE', 'FAILED', 'RETIRED'):
            assert binding_status in document
    assert 'Product DB + SecretStore reference' in runtime
    assert 'Tenant-safe DB relation' in runtime
    assert 'workspace / tenant scoped backend credential' in runtime
    assert '不代表任何 DocumentVersion' in core
    assert 'Token 只供 backend，不作 ACL' in sprint
    assert 'worker 只在 adapter construction 時讀取' in secrets

def test_product_ready_activation_has_one_acl_scoped_candidate_exception() -> None:
    sprint = read('docs/DEVELOPMENT_SPRINT_PLAN.md')
    runtime = read('docs/RUNTIME_SOURCE_OF_TRUTH.md')
    retrieval = read('docs/KNOWLEDGE_RETRIEVAL_POLICY.md')
    core = read('docs/CORE_DATA_MODEL.md')
    for document in (sprint, runtime, retrieval):
        assert 'candidate scope' in document
        assert '`BUILDING`' in document
    assert '單一 `BUILDING` mapping ID' in runtime
    assert '不進模型' in retrieval
    assert 'Last Known Good pointer' in core
    assert 'At-least-once recovery' in core

def test_hero_upload_status_contract_is_acl_scoped_and_runtime_free() -> None:
    live_upload = read('docs/HERO_DEMO_LIVE_UPLOAD.md')
    sprint = read('docs/DEVELOPMENT_SPRINT_PLAN.md')
    security = read('docs/SECURITY.md')
    events = read('docs/EVENT_ALERT_MODEL.md')
    route = 'GET /api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}/versions/{document_version_id}'
    assert route in live_upload
    assert '不要求文件已 `READY`' in live_upload
    assert '不呼叫 Retrieval Runtime' in sprint
    assert 'resource-existence oracle' in security
    assert 'KNOWLEDGE_READ_STATUS' in events
    for secret_field in ('storage key', 'Runtime ID', 'raw technical error'):
        assert secret_field in sprint

def test_manual_upload_creator_cleanup_has_one_durable_fail_closed_contract() -> None:
    live_upload = read('docs/HERO_DEMO_LIVE_UPLOAD.md')
    sprint = read('docs/DEVELOPMENT_SPRINT_PLAN.md')
    core = read('docs/CORE_DATA_MODEL.md')
    runtime = read('docs/RUNTIME_SOURCE_OF_TRUTH.md')
    retention = read('docs/RETENTION_EXPORT_POLICY.md')
    backup = read('docs/BACKUP_RECOVERY_POLICY.md')
    technical_bom = read('docs/ENTERPRISE_KNOWLEDGE_V1_TECHNICAL_BOM.md')
    assert 'DELETE /api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}' in live_upload
    assert 'active creator-only' in sprint
    assert 'ACTIVE → DELETING → DELETED' in core
    assert 'exact historical' in runtime
    assert 'retention_until' in retention
    assert 'Product Document `DELETING`' in backup
    assert 'lightweight cleanup worker' in technical_bom

def test_sprint2_conversation_schema_is_tenant_safe_and_runtime_free() -> None:
    core = read('docs/CORE_DATA_MODEL.md')
    sprint = read('docs/DEVELOPMENT_SPRINT_PLAN.md')
    security = read('docs/SECURITY.md')
    retention = read('docs/RETENTION_EXPORT_POLICY.md')
    runtime = read('docs/RUNTIME_SOURCE_OF_TRUTH.md')
    for table_name in ('conversations', 'messages', 'message_citations'):
        assert table_name in core
    assert 'visibility = OWNER_ONLY' in core
    assert '只能關聯 `ASSISTANT` Message' in core
    assert '資料庫層綁定相同 Tenant' in security
    assert 'cascade；Knowledge' in retention
    assert '不保存 Runtime ID 或 chunk text' in sprint
    assert 'Dify run / conversation ID' in runtime

def test_dify_answer_adapter_review_closes_one_tenant_safe_runtime_contract() -> None:
    core = read('docs/CORE_DATA_MODEL.md')
    runtime = read('docs/RUNTIME_SOURCE_OF_TRUTH.md')
    sprint = read('docs/DEVELOPMENT_SPRINT_PLAN.md')
    secrets = read('docs/SECRETS_CREDENTIAL_POLICY.md')
    for document in (core, runtime, sprint):
        assert 'answer_runtime_bindings' in document
        for binding_status in ('PROVISIONING', 'ACTIVE', 'FAILED', 'RETIRED'):
            assert binding_status in document
    for document in (runtime, sprint, secrets):
        assert 'App token' in document or 'App Service API token' in document
        assert any((phrase in document for phrase in ('Dataset token', 'Dataset API token', 'Dataset Service API token')))
    assert 'DIFY_ANSWER_APP_SERVICE_TOKEN' in secrets
    assert 'POST /v1/workflows/{workflow_id}/run' in sprint
    assert 'structured output' in sprint
    assert '`UNVERIFIED`' in sprint

def test_model_provider_credential_custody_and_runtime_copy_are_not_conflated() -> None:
    external_model = read('docs/EXTERNAL_MODEL_POLICY.md')
    runtime = read('docs/RUNTIME_SOURCE_OF_TRUTH.md')
    for document in (external_model, runtime):
        assert 'DIFY_MODEL_PROVIDER_CREDENTIAL' in document
        assert 'AI Box SecretStore 是真正 Provider Credential Source of Truth' in document
        assert 'Dify 只保存可重新綁定的 Runtime Secret Copy' in document
        assert 'DIFY_DATASET_SERVICE_TOKEN' in document
        assert 'DIFY_ANSWER_APP_SERVICE_TOKEN' in document
    assert 'provision-dify-model-provider-credential.py adopt' in external_model
    assert 'provision-dify-model-provider-credential.py rebind' in external_model

def test_public_query_review_closes_one_durable_owner_only_contract() -> None:
    core = read('docs/CORE_DATA_MODEL.md')
    sprint = read('docs/DEVELOPMENT_SPRINT_PLAN.md')
    security = read('docs/SECURITY.md')
    events = read('docs/EVENT_ALERT_MODEL.md')
    assert 'POST /api/v1/chat/query' in sprint
    assert 'GET  /api/v1/conversations/{id}/messages' in sprint
    for document in (core, sprint):
        assert 'UNANSWERED' in document
        assert 'ASSISTANT' in document
    assert 'Product DB transaction' in sprint
    assert 'KNOWLEDGE_QUERY' in events
    assert 'current Tenant / owner' in security

def test_line_linking_review_closes_one_official_hashed_nonce_contract() -> None:
    sprint = read('docs/DEVELOPMENT_SPRINT_PLAN.md')
    core = read('docs/CORE_DATA_MODEL.md')
    identity = read('docs/IDENTITY_CHANNEL_MODEL.md')
    access = read('docs/IDENTITY_ACCESS_POLICY.md')
    security = read('docs/SECURITY.md')
    secrets = read('docs/SECRETS_CREDENTIAL_POLICY.md')
    backup = read('docs/BACKUP_RECOVERY_POLICY.md')
    retention = read('docs/RETENTION_EXPORT_POLICY.md')
    for document in (sprint, core, identity, access, security, secrets):
        assert 'line_channel_bindings' in document
        assert 'line_account_link_sessions' in document
    for document in (identity, access, security):
        assert 'official Account Link' in document
        assert 'nonce_digest' in document
        assert 'raw nonce' in document
    assert 'LINE Provider' in identity
    assert 'same-Tenant' in secrets
    assert 'AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE' in backup
    assert 'handoff_digest' in retention
    assert 'expires_at + 5 seconds' in retention

def test_line_linking_service_review_closes_one_verified_transaction_contract() -> None:
    sprint = read('docs/DEVELOPMENT_SPRINT_PLAN.md')
    core = read('docs/CORE_DATA_MODEL.md')
    identity = read('docs/IDENTITY_CHANNEL_MODEL.md')
    access = read('docs/IDENTITY_ACCESS_POLICY.md')
    security = read('docs/SECURITY.md')
    events = read('docs/EVENT_ALERT_MODEL.md')
    third_party = read('docs/THIRD_PARTY_COMPONENT_REVIEW.md')
    for document in (sprint, access, security):
        assert 'secrets.token_urlsafe(32)' in document
    for document in (core, identity):
        assert '32-byte CSPRNG URL-safe Base64' in document
    for document in (core, identity, access, security):
        assert 'five-minute' in document or '五分鐘' in document
    for document in (sprint, core, identity, access, security):
        assert 'idempotent' in document
        assert 'silent rebind' in document
    assert 'VerifiedLineAccountLinkEvent' in sprint
    assert 'destination mismatch' in security
    assert 'Unknown nonce' in events
    assert 'v3.25.0' in third_party
    assert 'Apache-2.0' in third_party

def test_line_webhook_adapter_review_closes_one_raw_body_contract() -> None:
    sprint = read('docs/DEVELOPMENT_SPRINT_PLAN.md')
    core = read('docs/CORE_DATA_MODEL.md')
    access = read('docs/IDENTITY_ACCESS_POLICY.md')
    security = read('docs/SECURITY.md')
    secrets = read('docs/SECRETS_CREDENTIAL_POLICY.md')
    architecture = read('docs/ARCHITECTURE.md')
    events = read('docs/EVENT_ALERT_MODEL.md')
    third_party = read('docs/THIRD_PARTY_COMPONENT_REVIEW.md')
    for document in (sprint, access, security, architecture):
        assert 'POST /api/v1/integrations/line/{binding_id}/webhook' in document
    for document in (sprint, security, architecture):
        assert 'exact raw' in document
        assert '256 KiB' in document
    for document in (sprint, access, security, secrets, architecture):
        assert 'ACTIVE LINE_CHANNEL_SECRET' in document
    for document in (sprint, security):
        assert 'duplicate' in document
        assert 'NaN/Infinity' in document or 'non-finite' in document
    assert 'post-verify consistency' in core or '一致性確認' in core
    assert 'stdlib' in third_party
    assert 'webhook transport rejection' in events.lower()

def test_line_handoff_review_closes_one_flow_bound_browser_contract() -> None:
    sprint = read('docs/DEVELOPMENT_SPRINT_PLAN.md')
    architecture = read('docs/ARCHITECTURE.md')
    core = read('docs/CORE_DATA_MODEL.md')
    access = read('docs/IDENTITY_ACCESS_POLICY.md')
    identity = read('docs/IDENTITY_CHANNEL_MODEL.md')
    security = read('docs/SECURITY.md')
    secrets = read('docs/SECRETS_CREDENTIAL_POLICY.md')
    backup = read('docs/BACKUP_RECOVERY_POLICY.md')
    retention = read('docs/RETENTION_EXPORT_POLICY.md')
    logging = read('docs/LOGGING.md')
    events = read('docs/EVENT_ALERT_MODEL.md')
    audit = read('docs/REPORTING_AUDIT.md')
    migration = read('docs/DEPLOYMENT_MIGRATION_POLICY.md')
    third_party = read('docs/THIRD_PARTY_COMPONENT_REVIEW.md')
    for document in (sprint, architecture, core, access, identity, security):
        assert 'redirect_committed_at' in document
        assert 'flow ID' in document or 'flow_id' in document
    assert 'AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE' in backup
    assert '305 seconds' in backup
    assert '排除整張ephemeral session' in retention
    assert 'cutover completion + 305 seconds' in retention
    assert 'empty Target DB' in migration
    assert 'Dedicated-to-Dedicated' in migration
    assert 'Tenant/partition-scoped' in migration
    assert '不得停止整個Shared SaaS' in retention
    assert 'handoff_digest' in logging
    assert 'handoff_digest' in events
    assert 'config generation' in audit
    assert "default-src 'none'" in security
    assert "script-src 'self'" in security
    assert '/auth/callback' in security
    assert 'Cross-Origin-Opener-Policy: same-origin' in security
    assert '16-permit' in security
    assert 'Retry-After: 1' in security
    assert '2.0 monotonic seconds' in security
    assert 'read_header 5s' in security
    assert 'max_header_size 16KiB' in security
    assert 'request_body max_size 4096B' in security
    assert 'sum(len(name_bytes) + len(value_bytes) + 4)' in security
    assert 'value bytes總和超過8192' in security
    assert '每process每5.0秒最多一個' in security
    assert '每個admission至多一個GET' in security
    assert 'deadline-before-connect為零GET' in security
    assert 'raw stream最多65536 bytes' in security
    assert 'httpcore==1.0.9' in security
    assert 'HTTPcore' in third_party
    assert 'body_validated_at' in security
    assert 'HANDOFF_PRIMITIVE_READY' in security
    assert 'NullPool' in security
    assert 'address-fan-out' in security
