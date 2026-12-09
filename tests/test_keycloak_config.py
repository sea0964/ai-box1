import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REALM_PATH = ROOT / "deploy" / "cloud-private" / "keycloak" / "aibox-realm.json"
VALIDATION_WORKFLOW_PATH = ROOT / ".github" / "workflows" / "validation.yml"
EXPECTED_WEB_ORIGINS = {
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
    "https://aibox.example.com",
}
EXPECTED_REDIRECT_URIS = {f"{origin}/auth/callback" for origin in EXPECTED_WEB_ORIGINS}


def load_realm() -> dict:
    return json.loads(REALM_PATH.read_text(encoding="utf-8"))


def test_development_realm_does_not_open_self_registration() -> None:
    realm = load_realm()
    assert realm["enabled"] is True
    assert realm["registrationAllowed"] is False
    assert realm["duplicateEmailsAllowed"] is False


def test_browser_client_has_exact_local_origins_and_pkce_only_interactive_flow() -> None:
    realm = load_realm()
    clients = {client["clientId"]: client for client in realm["clients"]}
    web = clients["ai-box-web"]

    assert web["publicClient"] is True
    assert web["standardFlowEnabled"] is True
    assert web["implicitFlowEnabled"] is False
    assert web["directAccessGrantsEnabled"] is False
    assert web["serviceAccountsEnabled"] is False
    assert set(web["redirectUris"]) == EXPECTED_REDIRECT_URIS
    assert set(web["webOrigins"]) == EXPECTED_WEB_ORIGINS
    assert all("*" not in value for value in [*web["redirectUris"], *web["webOrigins"]])
    assert web["attributes"]["pkce.code.challenge.method"] == "S256"


def test_same_sha_validation_asserts_exact_public_callback_and_web_origin() -> None:
    workflow = VALIDATION_WORKFLOW_PATH.read_text(encoding="utf-8")
    browser_client_step = workflow.split(
        "- name: Verify Keycloak browser client security", 1
    )[1].split("\n      - name:", 1)[0]

    assert '"https://aibox.example.com/auth/callback"' in browser_client_step
    assert 'expected_web_origins = {' in browser_client_step
    assert '"https://aibox.example.com"' in browser_client_step
    assert 'assert set(web["webOrigins"]) == expected_web_origins' in browser_client_step
    assert "[*web[\"redirectUris\"], *web[\"webOrigins\"]]" in browser_client_step


def test_browser_access_token_contains_only_explicit_audience_mapper() -> None:
    realm = load_realm()
    web = next(client for client in realm["clients"] if client["clientId"] == "ai-box-web")
    audience_mappers = [
        mapper
        for mapper in web.get("protocolMappers", [])
        if mapper.get("protocolMapper") == "oidc-audience-mapper"
    ]
    assert len(audience_mappers) == 1
    config = audience_mappers[0]["config"]
    assert config["included.client.audience"] == "ai-box-web"
    assert config["access.token.claim"] == "true"
    assert config["id.token.claim"] == "false"
