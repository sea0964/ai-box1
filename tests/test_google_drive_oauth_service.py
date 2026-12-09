from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.google_drive_oauth_service import (
    GOOGLE_DRIVE_OAUTH_COOKIE,
    GOOGLE_DRIVE_READONLY_SCOPE,
    GoogleDriveOAuthError,
    GoogleDriveOAuthFlow,
    GoogleDriveOAuthService,
    GoogleAuthOAuthlibProvider,
)
from app.schemas import GoogleDriveSourceConfigurationResponse


class RecordingDB:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


class MemoryFlowStore:
    def __init__(self) -> None:
        self.records: dict[UUID, GoogleDriveOAuthFlow] = {}
        self.consumed: set[UUID] = set()

    def create(self, _db: object, flow: GoogleDriveOAuthFlow) -> UUID:
        flow_id = uuid4()
        self.records[flow_id] = flow
        return flow_id

    def load(
        self,
        _db: object,
        flow_id: UUID,
        *,
        expected_tenant_id: UUID | None = None,
    ) -> GoogleDriveOAuthFlow:
        if flow_id in self.consumed or flow_id not in self.records:
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE")
        flow = self.records[flow_id]
        if expected_tenant_id is not None and flow.tenant_id != expected_tenant_id:
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE")
        return flow

    def replace(
        self,
        _db: object,
        flow_id: UUID,
        flow: GoogleDriveOAuthFlow,
    ) -> None:
        self.records[flow_id] = flow

    def consume(self, _db: object, flow_id: UUID) -> None:
        if flow_id in self.consumed:
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE")
        self.consumed.add(flow_id)


class RecordingProvider:
    def __init__(self) -> None:
        self.authorization_calls: list[tuple[str, str]] = []
        self.exchange_calls: list[tuple[str, str, str]] = []

    def authorization_url(self, *, state: str, code_verifier: str) -> str:
        self.authorization_calls.append((state, code_verifier))
        return f"https://accounts.google.test/o/oauth2/auth?state={state}"

    def exchange(self, *, code: str, state: str, code_verifier: str) -> str:
        self.exchange_calls.append((code, state, code_verifier))
        return json.dumps(
            {
                "token": "short-lived-access",
                "refresh_token": "refresh-secret-sentinel",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": "client-id",
                "client_secret": "client-secret",
                "scopes": [GOOGLE_DRIVE_READONLY_SCOPE],
            }
        )


class RecordingConfigurationService:
    def __init__(self, status: GoogleDriveSourceConfigurationResponse) -> None:
        self.current = status
        self.create_calls: list[object] = []
        self.reauthorize_calls: list[object] = []

    def status(self, _db: object, *, tenant_id: UUID):
        del tenant_id
        return self.current

    def create(self, _db: object, *, context: object, request: object, commit: bool = True):
        self.create_calls.append((context, request, commit))
        return GoogleDriveSourceConfigurationResponse(
            configured=True,
            source_id=uuid4(),
            knowledge_base_id=request.knowledge_base_id,
            selected_folder_id=request.selected_folder_id,
            credential_configured=True,
            sync_status="NEVER_SYNCED",
        )

    def reauthorize(
        self,
        _db: object,
        *,
        context: object,
        request: object,
        commit: bool = True,
    ):
        self.reauthorize_calls.append((context, request, commit))
        return self.current.model_copy(
            update={"credential_configured": True, "sync_status": "DEGRADED"}
        )


def identity(*, roles: list[str] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        tenant=SimpleNamespace(tenant_id=uuid4()),
        user=SimpleNamespace(user_id=uuid4()),
        membership=SimpleNamespace(membership_id=uuid4(), membership_status="ACTIVE"),
        roles=roles or ["TENANT_ADMIN"],
    )


def service(
    configuration: RecordingConfigurationService,
    *,
    now: int = 1_789_000_000,
) -> tuple[GoogleDriveOAuthService, MemoryFlowStore, RecordingProvider]:
    store = MemoryFlowStore()
    provider = RecordingProvider()
    knowledge_base_id = uuid4()
    return (
        GoogleDriveOAuthService(
            flow_store=store,
            provider=provider,
            configuration_service=configuration,
            current_knowledge_base=lambda _db, _tenant_id: knowledge_base_id,
            clock=lambda: now,
        ),
        store,
        provider,
    )


def test_create_flow_stages_provider_credential_then_finalizes_once() -> None:
    configuration = RecordingConfigurationService(
        GoogleDriveSourceConfigurationResponse(
            configured=False,
            credential_configured=False,
            sync_status="NOT_CONFIGURED",
        )
    )
    oauth, store, provider = service(configuration)
    db = RecordingDB()
    context = identity()

    started = oauth.start(db, context=context, selected_folder_id="demo-folder-1")
    assert started.authorization_url.startswith("https://accounts.google.test/")
    assert started.cookie_name == GOOGLE_DRIVE_OAUTH_COOKIE
    assert "refresh-secret-sentinel" not in started.authorization_url
    flow_id, browser_nonce = oauth.parse_cookie(started.cookie_value)
    flow = store.records[flow_id]
    assert flow.phase == "STARTED"
    assert flow.tenant_id == context.tenant.tenant_id
    assert flow.user_id == context.user.user_id
    assert flow.membership_id == context.membership.membership_id
    assert flow.operation == "CREATE"
    assert flow.selected_folder_id == "demo-folder-1"

    callback = oauth.callback(
        db,
        flow_cookie=started.cookie_value,
        state=flow.state,
        code="provider-code-sentinel",
    )
    assert callback.result_path == "/google-drive/oauth/result"
    assert store.records[flow_id].phase == "PROVIDER_COMPLETE"
    assert configuration.create_calls == []
    assert configuration.reauthorize_calls == []
    assert provider.exchange_calls == [
        ("provider-code-sentinel", flow.state, flow.code_verifier)
    ]
    assert browser_nonce == flow.browser_nonce

    finalized = oauth.finalize(db, context=context, flow_cookie=started.cookie_value)
    assert finalized.configured is True
    assert len(configuration.create_calls) == 1
    assert configuration.create_calls[0][2] is False
    assert configuration.reauthorize_calls == []
    assert flow_id in store.consumed
    assert db.commits == 3

    with pytest.raises(GoogleDriveOAuthError) as replay:
        oauth.finalize(db, context=context, flow_cookie=started.cookie_value)
    assert replay.value.code == "GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE"
    assert len(configuration.create_calls) == 1


def test_callback_rejects_browser_state_expiry_and_non_exact_scopes() -> None:
    configuration = RecordingConfigurationService(
        GoogleDriveSourceConfigurationResponse(
            configured=False,
            credential_configured=False,
            sync_status="NOT_CONFIGURED",
        )
    )
    oauth, store, provider = service(configuration)
    db = RecordingDB()
    started = oauth.start(db, context=identity(), selected_folder_id="demo-folder-1")
    flow_id, _ = oauth.parse_cookie(started.cookie_value)
    flow = store.records[flow_id]

    for cookie, state, expected in (
        (started.cookie_value + "x", flow.state, "GOOGLE_DRIVE_OAUTH_BROWSER_MISMATCH"),
        (started.cookie_value, flow.state + "x", "GOOGLE_DRIVE_OAUTH_STATE_MISMATCH"),
    ):
        with pytest.raises(GoogleDriveOAuthError) as exc_info:
            oauth.callback(db, flow_cookie=cookie, state=state, code="code")
        assert exc_info.value.code == expected

    expired = GoogleDriveOAuthService(
        flow_store=store,
        provider=provider,
        configuration_service=configuration,
        current_knowledge_base=lambda _db, _tenant_id: uuid4(),
        clock=lambda: flow.expires_at + 1,
    )
    with pytest.raises(GoogleDriveOAuthError) as expiry:
        expired.callback(
            db,
            flow_cookie=started.cookie_value,
            state=flow.state,
            code="code",
        )
    assert expiry.value.code == "GOOGLE_DRIVE_OAUTH_FLOW_EXPIRED"

    provider.exchange = lambda **_kwargs: json.dumps(
        {
            "refresh_token": "refresh",
            "scopes": [GOOGLE_DRIVE_READONLY_SCOPE, "extra.scope"],
        }
    )
    with pytest.raises(GoogleDriveOAuthError) as scope:
        oauth.callback(
            db,
            flow_cookie=started.cookie_value,
            state=flow.state,
            code="code",
        )
    assert scope.value.code == "GOOGLE_DRIVE_OAUTH_SCOPE_INVALID"


def test_finalize_revalidates_exact_identity_role_and_operation() -> None:
    source_id = uuid4()
    knowledge_base_id = uuid4()
    configuration = RecordingConfigurationService(
        GoogleDriveSourceConfigurationResponse(
            configured=True,
            source_id=source_id,
            knowledge_base_id=knowledge_base_id,
            selected_folder_id="existing-folder",
            credential_configured=False,
            sync_status="AUTH_REQUIRED",
            freshness_status="STALE",
            sync_generation=5,
            last_error_code="GOOGLE_DRIVE:OAUTH_REFRESH_REVOKED",
        )
    )
    oauth, store, _provider = service(configuration)
    db = RecordingDB()
    context = identity()
    started = oauth.start(db, context=context, selected_folder_id=None)
    flow_id, _ = oauth.parse_cookie(started.cookie_value)
    flow = store.records[flow_id]
    oauth.callback(db, flow_cookie=started.cookie_value, state=flow.state, code="code")

    for changed_context, expected_code in (
        (identity(), "GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE"),
        (SimpleNamespace(
            tenant=context.tenant,
            user=context.user,
            membership=SimpleNamespace(
                membership_id=context.membership.membership_id,
                membership_status="DISABLED",
            ),
            roles=["TENANT_ADMIN"],
        ), "GOOGLE_DRIVE_OAUTH_FINALIZE_DENIED"),
        (SimpleNamespace(
            tenant=context.tenant,
            user=context.user,
            membership=context.membership,
            roles=["MEMBER"],
        ), "GOOGLE_DRIVE_OAUTH_FINALIZE_DENIED"),
    ):
        with pytest.raises(GoogleDriveOAuthError) as denied:
            oauth.finalize(db, context=changed_context, flow_cookie=started.cookie_value)
        assert denied.value.code == expected_code

    finalized = oauth.finalize(db, context=context, flow_cookie=started.cookie_value)
    assert finalized.source_id == source_id
    assert configuration.create_calls == []
    assert len(configuration.reauthorize_calls) == 1
    assert configuration.reauthorize_calls[0][2] is False
    assert flow_id in store.consumed


@pytest.mark.parametrize(
    "cookie",
    ["", "not-a-uuid.nonce", f"{uuid4()}.", f"{uuid4()}.bad+nonce"],
)
def test_cookie_parser_is_strict(cookie: str) -> None:
    with pytest.raises(GoogleDriveOAuthError) as exc_info:
        GoogleDriveOAuthService.parse_cookie(cookie)
    assert exc_info.value.code == "GOOGLE_DRIVE_OAUTH_BROWSER_MISMATCH"


def test_official_provider_generates_fixed_google_pkce_authorization_url() -> None:
    provider = GoogleAuthOAuthlibProvider(
        client_id="client-id.apps.googleusercontent.com",
        client_secret="client-secret",
        redirect_uri=(
            "https://box.example.test"
            "/api/v1/integrations/google-drive/oauth/callback"
        ),
    )
    state = "s" * 43
    url = provider.authorization_url(state=state, code_verifier="v" * 86)

    assert url.startswith("https://accounts.google.com/o/oauth2/auth?")
    assert f"state={state}" in url
    assert "scope=https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fdrive.readonly" in url
    assert "code_challenge=" in url
    assert "access_type=offline" in url
    assert "prompt=consent" in url
    assert "client-secret" not in url


def test_official_provider_fails_closed_when_deployment_secret_is_missing() -> None:
    provider = GoogleAuthOAuthlibProvider(
        client_id="",
        client_secret="",
        redirect_uri=(
            "https://box.example.test"
            "/api/v1/integrations/google-drive/oauth/callback"
        ),
    )
    with pytest.raises(GoogleDriveOAuthError) as exc_info:
        provider.authorization_url(state="s" * 43, code_verifier="v" * 86)
    assert exc_info.value.code == "GOOGLE_DRIVE_OAUTH_NOT_CONFIGURED"


def test_official_provider_canonicalizes_authorized_user_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = GoogleAuthOAuthlibProvider(
        client_id="client-id.apps.googleusercontent.com",
        client_secret="client-secret",
        redirect_uri=(
            "https://box.example.test"
            "/api/v1/integrations/google-drive/oauth/callback"
        ),
    )

    class ProviderFlow:
        credentials = SimpleNamespace(
            token="short-lived-access-token",
            refresh_token="refresh-secret-sentinel",
            token_uri="https://oauth2.googleapis.com/token",
            client_id="client-id.apps.googleusercontent.com",
            client_secret="client-secret",
            scopes=[GOOGLE_DRIVE_READONLY_SCOPE],
            expiry="2026-09-11T14:00:00Z",
            universe_domain="googleapis.com",
            account="",
        )

        def fetch_token(self, *, code: str) -> None:
            assert code == "provider-code"

    monkeypatch.setattr(provider, "_flow", lambda **_kwargs: ProviderFlow())

    credential = json.loads(
        provider.exchange(
            code="provider-code",
            state="s" * 43,
            code_verifier="v" * 86,
        )
    )

    assert credential == {
        "refresh_token": "refresh-secret-sentinel",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "client-id.apps.googleusercontent.com",
        "client_secret": "client-secret",
        "scopes": [GOOGLE_DRIVE_READONLY_SCOPE],
    }
    assert "token" not in credential
    assert "expiry" not in credential
    assert "universe_domain" not in credential
    assert "account" not in credential


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("refresh_token", ""),
        ("token_uri", ""),
        ("client_id", ""),
        ("client_secret", ""),
        ("scopes", [GOOGLE_DRIVE_READONLY_SCOPE, "extra.scope"]),
    ),
)
def test_official_provider_rejects_noncanonical_credential_fields(
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: object,
) -> None:
    provider = GoogleAuthOAuthlibProvider(
        client_id="client-id.apps.googleusercontent.com",
        client_secret="client-secret",
        redirect_uri=(
            "https://box.example.test"
            "/api/v1/integrations/google-drive/oauth/callback"
        ),
    )
    values = {
        "refresh_token": "refresh-secret-sentinel",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "client-id.apps.googleusercontent.com",
        "client_secret": "client-secret",
        "scopes": [GOOGLE_DRIVE_READONLY_SCOPE],
    }
    values[field] = value

    class ProviderFlow:
        credentials = SimpleNamespace(**values)

        def fetch_token(self, *, code: str) -> None:
            assert code == "provider-code"

    monkeypatch.setattr(provider, "_flow", lambda **_kwargs: ProviderFlow())

    with pytest.raises(GoogleDriveOAuthError) as exc_info:
        provider.exchange(
            code="provider-code",
            state="s" * 43,
            code_verifier="v" * 86,
        )
    assert exc_info.value.code in {
        "GOOGLE_DRIVE_OAUTH_PROVIDER_INVALID",
        "GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN_REQUIRED",
        "GOOGLE_DRIVE_OAUTH_SCOPE_INVALID",
    }
