from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
README = ROOT / 'deploy' / 'cloud-private' / 'README.md'
RUNBOOK = ROOT / 'docs' / 'VPS_DEPLOYMENT_RUNBOOK.md'
IDENTITY_POLICY = ROOT / 'docs' / 'IDENTITY_ACCESS_POLICY.md'

def test_standard_initial_admin_is_automatic_and_browser_secret_free() -> None:
    text = README.read_text(encoding='utf-8')
    assert 'sudo bash scripts/cloud-private-preprod.sh up' in text
    assert 'bootstrap-initial-admin' in text
    assert '不需要在瀏覽器輸入部署密鑰' in text
    assert '不是新部署建立首位管理員的標準步驟' in text
    assert 'prepare-interactive-tenant-admin-invitation' in text
    assert '/api/v1/identity/tenant-admin-enrollment/claim' in text
    assert 'expired invitation' in text
    assert 'ACTIVE → RETIRED' in text
    assert 'malformed' in text

def test_runbook_places_automatic_initial_admin_before_authenticated_demo_work() -> None:
    text = RUNBOOK.read_text(encoding='utf-8')
    assert 'Automatic Initial Tenant Admin應先於首次Manual Upload驗證完成' in text
    assert '二次bootstrap須no-op' in text
    assert 'manual SQL' in text
    assert 'restore-test service account' in text
    assert '不把deployment secret送入browser' in text

def test_legacy_issuer_compatibility_stays_installer_owned_and_one_time() -> None:
    text = IDENTITY_POLICY.read_text(encoding='utf-8')
    start = text.index('一般 Identity resolution 持續要求 exact')
    end = text.index('\n\nUser必須', start)
    compatibility = text[start:end]
    for required in (
        '一般 Identity resolution 持續要求 exact',
        'http://localhost:8081/realms/aibox',
        'validated `KEYCLOAK_ISSUER`',
        'HTTPS exact issuer',
        'canonical origin必須等於validated `AI_BOX_KEYCLOAK_PUBLIC_ORIGIN`',
        'installer-owned bootstrap IdentityLink',
        'restore-test identity均不得改變',
        '任一條件不符 fail closed',
        'manual SQL',
        'caller-supplied old issuer',
        'login-time migration',
    ):
        assert required in compatibility
