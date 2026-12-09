from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import (
    create_engine,
    delete,
    event as sqlalchemy_event,
    select,
    text,
    update,
)
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")

from app.google_drive_adapter import (
    GoogleDriveAdapter,
    GoogleDriveAdapterError,
    GoogleDriveErrorCode,
)
from app.google_drive_source_configuration_service import (
    GoogleDriveSourceConfigurationError,
    GoogleDriveSourceConfigurationService,
)
from app.google_drive_oauth_service import (
    GOOGLE_DRIVE_READONLY_SCOPE,
    GoogleDriveOAuthError,
    GoogleDriveOAuthFlow,
    GoogleDriveOAuthService,
    GoogleAuthOAuthlibProvider,
    SecretStoreGoogleDriveOAuthFlowStore,
)
from app.models import (
    Event,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeSource,
    KnowledgeSourceSyncState,
    Tenant,
    User,
    secret_records,
)
from app.schemas import (
    GoogleDriveSourceConfigurationRequest,
    GoogleDriveSourceReauthorizationRequest,
)
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore


def _database_url() -> str:
    return (
        "postgresql+psycopg://"
        f"{os.environ.get('POSTGRES_USER', 'aibox')}:{os.environ['POSTGRES_PASSWORD']}"
        f"@{os.environ.get('POSTGRES_HOST', 'localhost')}:{os.environ.get('POSTGRES_PORT', '5432')}"
        f"/{os.environ.get('POSTGRES_DB', 'aibox')}"
    )


ENGINE = create_engine(_database_url(), pool_pre_ping=True)
FOLDER_ID = "demo-folder-1"
OAUTH_SENTINEL = "oauth-plaintext-sentinel"


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


class Executable:
    def __init__(self, response: object) -> None:
        self.response = response

    def execute(self) -> object:
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class FilesResource:
    def __init__(self, response: object) -> None:
        self.response = response
        self.calls: list[dict[str, object]] = []

    def get(self, **kwargs: object) -> Executable:
        self.calls.append(kwargs)
        return Executable(self.response)


class DriveService:
    def __init__(self, response: object) -> None:
        self.files_resource = FilesResource(response)

    def files(self) -> FilesResource:
        return self.files_resource


def _store() -> LocalEncryptedSecretStore:
    return LocalEncryptedSecretStore(
        EnvironmentMasterKeyProvider(
            {
                "SECRETSTORE_MASTER_KEY": "BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc",
                "SECRETSTORE_KEY_VERSION": "v1",
            }
        )
    )


class RecordingSecretStore(LocalEncryptedSecretStore):
    def __init__(self) -> None:
        super().__init__(
            EnvironmentMasterKeyProvider(
                {
                    "SECRETSTORE_MASTER_KEY": "BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc",
                    "SECRETSTORE_KEY_VERSION": "v1",
                }
            )
        )
        self.read_calls = 0

    def read(self, db: Session, tenant_id: UUID, secret_id: UUID) -> str:
        self.read_calls += 1
        return super().read(db, tenant_id, secret_id)


def _oauth_json() -> str:
    return (
        '{"token":"access-token","refresh_token":"'
        + OAUTH_SENTINEL
        + '","token_uri":"https://oauth2.googleapis.com/token",'
        '"client_id":"client-id","client_secret":"client-secret",'
        '"scopes":["https://www.googleapis.com/auth/drive.readonly"]}'
    )


def _adapter_factory(response: object, *, calls: list[dict[str, object]]):
    def factory(db: Session, tenant_id: object, credential_ref: object, secret_store: object):
        drive = DriveService(response)
        adapter = GoogleDriveAdapter.from_secret_store(
            db,
            tenant_id=tenant_id,
            credential_ref=credential_ref,
            secret_store=secret_store,
            service_builder=lambda api, version, **kwargs: (
                calls.append({"api": api, "version": version, **kwargs}) or drive
            ),
        )
        calls.append({"drive": drive})
        return adapter

    return factory


def _seed(db: Session) -> dict[str, object]:
    tenant = Tenant(name="Drive Tenant", status="ACTIVE")
    other_tenant = Tenant(name="Other Tenant", status="ACTIVE")
    user = User(primary_display_name="Drive Admin", status="ACTIVE")
    db.add_all([tenant, other_tenant, user])
    db.flush()
    knowledge_base = KnowledgeBase(
        tenant_id=tenant.tenant_id,
        name="Drive KB",
        status="ACTIVE",
    )
    other_knowledge_base = KnowledgeBase(
        tenant_id=other_tenant.tenant_id,
        name="Other KB",
        status="ACTIVE",
    )
    db.add_all([knowledge_base, other_knowledge_base])
    db.flush()
    runtime_secret = _store().store(
        db,
        tenant.tenant_id,
        "DIFY_DATASET_SERVICE_TOKEN",
        "runtime-token",
    )
    db.add(
        KnowledgeRuntimeBinding(
            tenant_id=tenant.tenant_id,
            knowledge_base_id=knowledge_base.knowledge_base_id,
            runtime_type="DIFY",
            runtime_generation_id="generation-1",
            runtime_dataset_id="dataset-1",
            credential_ref=runtime_secret,
            status="ACTIVE",
            last_validated_at=datetime.now(timezone.utc),
        )
    )
    db.commit()
    return {
        "tenant": tenant,
        "other_tenant": other_tenant,
        "user": user,
        "knowledge_base": knowledge_base,
        "other_knowledge_base": other_knowledge_base,
    }


def _context(target: dict[str, object]) -> SimpleNamespace:
    return SimpleNamespace(
        tenant=target["tenant"],
        user=target["user"],
    )


def _request(knowledge_base_id: object) -> GoogleDriveSourceConfigurationRequest:
    return GoogleDriveSourceConfigurationRequest(
        knowledge_base_id=knowledge_base_id,
        selected_folder_id=FOLDER_ID,
        authorized_user_oauth=_oauth_json(),
    )


def _folder_response() -> dict[str, object]:
    return {
        "id": FOLDER_ID,
        "name": "AI Box Demo",
        "mimeType": "application/vnd.google-apps.folder",
        "trashed": False,
    }


def test_oauth_flow_uses_existing_encrypted_secret_store_and_is_one_time() -> None:
    with Session(ENGINE) as db:
        target = _seed(db)
        store = SecretStoreGoogleDriveOAuthFlowStore(_store())
        flow = GoogleDriveOAuthFlow(
            version=1,
            phase="STARTED",
            operation="CREATE",
            tenant_id=target["tenant"].tenant_id,
            user_id=target["user"].user_id,
            membership_id=uuid4(),
            knowledge_base_id=target["knowledge_base"].knowledge_base_id,
            selected_folder_id=FOLDER_ID,
            state="s" * 43,
            browser_nonce="b" * 43,
            code_verifier="v" * 86,
            created_at=1_789_000_000,
            expires_at=1_789_000_600,
        )
        flow_id = store.create(db, flow)
        db.flush()
        encrypted = db.execute(
            select(secret_records).where(secret_records.c.secret_id == flow_id)
        ).mappings().one()
        assert encrypted["secret_type"] == "GOOGLE_DRIVE_OAUTH_FLOW"
        assert b'"selected_folder_id"' not in bytes(encrypted["ciphertext"])
        assert store.load(db, flow_id) == flow

        credential = (
            '{"refresh_token":"flow-refresh-sentinel","scopes":["'
            + GOOGLE_DRIVE_READONLY_SCOPE
            + '"]}'
        )
        completed = GoogleDriveOAuthFlow(
            **{
                **flow.__dict__,
                "phase": "PROVIDER_COMPLETE",
                "staged_credential": credential,
            }
        )
        store.replace(db, flow_id, completed)
        assert store.load(db, flow_id) == completed
        store.consume(db, flow_id)
        db.commit()

        with pytest.raises(GoogleDriveOAuthError) as replay:
            store.load(db, flow_id)
        assert replay.value.code == "GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE"


def test_configuration_commit_false_is_rolled_back_with_oauth_flow() -> None:
    with Session(ENGINE) as db:
        target = _seed(db)
        calls: list[dict[str, object]] = []
        service = GoogleDriveSourceConfigurationService(
            secret_store=_store(),
            adapter_factory=_adapter_factory(_folder_response(), calls=calls),
        )
        response = service.create(
            db,
            context=_context(target),
            request=_request(target["knowledge_base"].knowledge_base_id),
            commit=False,
        )
        assert response.configured is True
        assert db.scalar(select(KnowledgeSource)) is not None
        db.rollback()

    with Session(ENGINE) as verify:
        assert verify.scalar(select(KnowledgeSource)) is None
        assert verify.scalar(
            select(secret_records.c.secret_id).where(
                secret_records.c.secret_type == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
            )
        ) is None


def test_oauth_finalize_commits_source_credential_and_flow_consume_atomically() -> None:
    class Provider:
        def authorization_url(self, *, state: str, code_verifier: str) -> str:
            assert state and code_verifier
            return f"https://accounts.google.com/o/oauth2/auth?state={state}"

        def exchange(self, *, code: str, state: str, code_verifier: str) -> str:
            assert code and state and code_verifier
            return _oauth_json()

    with Session(ENGINE) as db:
        target = _seed(db)
        membership_id = uuid4()
        context = SimpleNamespace(
            tenant=target["tenant"],
            user=target["user"],
            membership=SimpleNamespace(
                membership_id=membership_id,
                membership_status="ACTIVE",
            ),
            roles=["TENANT_ADMIN"],
        )
        secret_store = _store()
        configuration = GoogleDriveSourceConfigurationService(
            secret_store=secret_store,
            adapter_factory=_adapter_factory(_folder_response(), calls=[]),
        )
        flow_store = SecretStoreGoogleDriveOAuthFlowStore(secret_store)
        oauth = GoogleDriveOAuthService(
            flow_store=flow_store,
            provider=Provider(),
            configuration_service=configuration,
            current_knowledge_base=(
                lambda _db, _tenant_id: target["knowledge_base"].knowledge_base_id
            ),
            clock=lambda: 1_789_000_000,
        )
        started = oauth.start(
            db,
            context=context,
            selected_folder_id=FOLDER_ID,
        )
        flow_id, _ = oauth.parse_cookie(started.cookie_value)
        flow = flow_store.load(db, flow_id)
        oauth.callback(
            db,
            flow_cookie=started.cookie_value,
            state=flow.state,
            code="provider-code",
        )
        response = oauth.finalize(
            db,
            context=context,
            flow_cookie=started.cookie_value,
        )

        assert response.configured is True
        source = db.scalar(select(KnowledgeSource))
        assert source is not None
        assert response.source_id == source.source_id
        assert db.scalar(
            select(secret_records.c.status).where(
                secret_records.c.secret_id == flow_id
            )
        ) == "RETIRED"
        assert db.scalar(
            select(secret_records.c.secret_id).where(
                secret_records.c.tenant_id == target["tenant"].tenant_id,
                secret_records.c.secret_type == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH",
                secret_records.c.status == "ACTIVE",
            )
        ) == UUID(source.credential_ref)

        with pytest.raises(GoogleDriveOAuthError):
            oauth.finalize(
                db,
                context=context,
                flow_cookie=started.cookie_value,
            )
        assert db.scalar(select(KnowledgeSource.source_id)) == source.source_id


def test_cross_tenant_oauth_finalize_rejects_before_secret_plaintext_read() -> None:
    class Provider:
        def authorization_url(self, *, state: str, code_verifier: str) -> str:
            assert state and code_verifier
            return f"https://accounts.google.com/o/oauth2/auth?state={state}"

        def exchange(self, *, code: str, state: str, code_verifier: str) -> str:
            assert code and state and code_verifier
            return _oauth_json()

    with Session(ENGINE) as db:
        target = _seed(db)
        membership_id = uuid4()
        context = SimpleNamespace(
            tenant=target["tenant"],
            user=target["user"],
            membership=SimpleNamespace(
                membership_id=membership_id,
                membership_status="ACTIVE",
            ),
            roles=["TENANT_ADMIN"],
        )
        secret_store = RecordingSecretStore()
        flow_store = SecretStoreGoogleDriveOAuthFlowStore(secret_store)
        oauth = GoogleDriveOAuthService(
            flow_store=flow_store,
            provider=Provider(),
            configuration_service=GoogleDriveSourceConfigurationService(
                secret_store=secret_store,
                adapter_factory=_adapter_factory(_folder_response(), calls=[]),
            ),
            current_knowledge_base=(
                lambda _db, _tenant_id: target["knowledge_base"].knowledge_base_id
            ),
            clock=lambda: 1_789_000_000,
        )
        started = oauth.start(db, context=context, selected_folder_id=FOLDER_ID)
        flow_id, _ = oauth.parse_cookie(started.cookie_value)
        flow = flow_store.load(db, flow_id)
        oauth.callback(
            db,
            flow_cookie=started.cookie_value,
            state=flow.state,
            code="provider-code",
        )
        secret_store.read_calls = 0
        cross_tenant_context = SimpleNamespace(
            tenant=target["other_tenant"],
            user=context.user,
            membership=context.membership,
            roles=["TENANT_ADMIN"],
        )

        with pytest.raises(GoogleDriveOAuthError) as exc_info:
            oauth.finalize(
                db,
                context=cross_tenant_context,
                flow_cookie=started.cookie_value,
            )

        assert exc_info.value.code == "GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE"
        assert secret_store.read_calls == 0
        assert db.scalar(
            select(secret_records.c.status).where(
                secret_records.c.secret_id == flow_id
            )
        ) == "ACTIVE"


class ReauthorizationAdapter:
    def __init__(
        self,
        *,
        folder_failure: GoogleDriveAdapterError | None = None,
        cursor_failure: GoogleDriveAdapterError | None = None,
    ) -> None:
        self.folder_failure = folder_failure
        self.cursor_failure = cursor_failure
        self.folder_calls: list[str] = []
        self.cursor_calls: list[str] = []

    def inspect_selected_folder(self, folder_id: str) -> object:
        self.folder_calls.append(folder_id)
        if self.folder_failure is not None:
            raise self.folder_failure
        return object()

    def list_changes_page(self, cursor: str) -> object:
        self.cursor_calls.append(cursor)
        if self.cursor_failure is not None:
            raise self.cursor_failure
        return object()


def _configured_auth_required_source(
    db: Session,
    *,
    target: dict[str, object],
) -> tuple[KnowledgeSource, KnowledgeSourceSyncState, object]:
    setup_calls: list[dict[str, object]] = []
    setup = GoogleDriveSourceConfigurationService(
        secret_store=_store(),
        adapter_factory=_adapter_factory(_folder_response(), calls=setup_calls),
    )
    setup.create(
        db,
        context=_context(target),
        request=_request(target["knowledge_base"].knowledge_base_id),
    )
    source = db.scalar(select(KnowledgeSource))
    state = db.scalar(select(KnowledgeSourceSyncState))
    old_secret_id = source.credential_ref
    state.status = "AUTH_REQUIRED"
    state.last_error_code = "GOOGLE_DRIVE:OAUTH_REFRESH_REVOKED"
    state.change_cursor = "cursor-2"
    state.sync_generation = 2
    state.last_successful_sync_at = datetime(2026, 9, 10, tzinfo=timezone.utc)
    source.health_status = "AUTH_REQUIRED"
    source.freshness_status = "STALE"
    db.commit()
    return source, state, old_secret_id


def _reauthorization_request() -> GoogleDriveSourceReauthorizationRequest:
    return GoogleDriveSourceReauthorizationRequest(
        authorized_user_oauth=_oauth_json().replace(OAUTH_SENTINEL, "replacement-token")
    )


def test_reauthorize_atomically_rebinds_candidate_and_preserves_product_state() -> None:
    adapter = ReauthorizationAdapter()
    store = _store()
    service = GoogleDriveSourceConfigurationService(
        secret_store=store,
        adapter_factory=lambda *_args: adapter,
    )
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        source, state, old_secret_id = _configured_auth_required_source(
            db, target=target
        )
        original = {
            "source_id": source.source_id,
            "knowledge_base_id": source.knowledge_base_id,
            "scope_ref": state.scope_ref,
            "cursor": state.change_cursor,
            "generation": state.sync_generation,
            "last_success": state.last_successful_sync_at,
        }

        result = service.reauthorize(
            db,
            context=_context(target),
            request=_reauthorization_request(),
        )

        db.expire_all()
        current_source = db.get(KnowledgeSource, original["source_id"])
        current_state = db.scalar(select(KnowledgeSourceSyncState))
        secrets = tuple(
            db.execute(
                select(secret_records).where(
                    secret_records.c.secret_type
                    == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
                )
            ).mappings()
        )
        success = db.scalar(
            select(Event).where(
                Event.event_type == "knowledge_source.reauthorization.succeeded"
            )
        )

        assert result.source_id == original["source_id"]
        assert result.sync_status == "DEGRADED"
        assert current_source.knowledge_base_id == original["knowledge_base_id"]
        assert current_state.scope_ref == original["scope_ref"]
        assert current_state.change_cursor == original["cursor"]
        assert current_state.sync_generation == original["generation"]
        assert current_state.last_successful_sync_at == original["last_success"]
        assert current_state.last_error_code == "GOOGLE_DRIVE:REAUTHORIZATION_PENDING_SYNC"
        assert current_source.health_status == "DEGRADED"
        assert current_source.freshness_status == "STALE"
        assert adapter.folder_calls == [FOLDER_ID]
        assert adapter.cursor_calls == ["cursor-2"]
        assert len(secrets) == 2
        assert next(row for row in secrets if str(row["secret_id"]) == old_secret_id)[
            "status"
        ] == "RETIRED"
        active = [row for row in secrets if row["status"] == "ACTIVE"]
        assert len(active) == 1
        assert current_source.credential_ref == str(active[0]["secret_id"])
        assert success.payload == {
            "source_type": "GOOGLE_DRIVE",
            "result": "SUCCEEDED",
            "recovery_state": "PENDING_SYNC",
        }
        assert "replacement-token" not in str(success.payload)


def test_oauth_reauthorize_canonicalizes_provider_output_and_rotates_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = ReauthorizationAdapter()
    secret_store = RecordingSecretStore()
    configuration = GoogleDriveSourceConfigurationService(
        secret_store=secret_store,
        adapter_factory=lambda *_args: adapter,
    )
    provider = GoogleAuthOAuthlibProvider(
        client_id="client-id.apps.googleusercontent.com",
        client_secret="client-secret",
        redirect_uri=(
            "https://aibox.example.com"
            "/api/v1/integrations/google-drive/oauth/callback"
        ),
    )

    class ProviderFlow:
        credentials = SimpleNamespace(
            token="short-lived-access-token",
            refresh_token="replacement-refresh-token",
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

        def __init__(self, state: str) -> None:
            self.state = state

        def authorization_url(self, **_kwargs: object) -> tuple[str, str]:
            return "https://accounts.google.com/o/oauth2/auth", self.state

    def provider_flow(*, state: str, code_verifier: str) -> ProviderFlow:
        del code_verifier
        return ProviderFlow(state)

    monkeypatch.setattr(provider, "_flow", provider_flow)

    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        source, state, old_secret_id = _configured_auth_required_source(
            db, target=target
        )
        context = SimpleNamespace(
            tenant=target["tenant"],
            user=target["user"],
            membership=SimpleNamespace(
                membership_id=uuid4(),
                membership_status="ACTIVE",
            ),
            roles=["TENANT_ADMIN"],
        )
        original = {
            "source_id": source.source_id,
            "knowledge_base_id": source.knowledge_base_id,
            "scope_ref": state.scope_ref,
            "cursor": state.change_cursor,
            "generation": state.sync_generation,
        }
        flow_store = SecretStoreGoogleDriveOAuthFlowStore(secret_store)
        oauth = GoogleDriveOAuthService(
            flow_store=flow_store,
            provider=provider,
            configuration_service=configuration,
            current_knowledge_base=(
                lambda _db, _tenant_id: target["knowledge_base"].knowledge_base_id
            ),
            clock=lambda: 1_789_000_000,
        )

        started = oauth.start(db, context=context, selected_folder_id=None)
        flow_id, _ = oauth.parse_cookie(started.cookie_value)
        flow = flow_store.load(db, flow_id)
        oauth.callback(
            db,
            flow_cookie=started.cookie_value,
            state=flow.state,
            code="provider-code",
        )
        result = oauth.finalize(
            db,
            context=context,
            flow_cookie=started.cookie_value,
        )

        db.expire_all()
        current_source = db.get(KnowledgeSource, original["source_id"])
        current_state = db.scalar(select(KnowledgeSourceSyncState))
        oauth_secrets = tuple(
            db.execute(
                select(secret_records).where(
                    secret_records.c.tenant_id == target["tenant"].tenant_id,
                    secret_records.c.secret_type
                    == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH",
                )
            ).mappings()
        )

        assert result.source_id == original["source_id"]
        assert current_source.knowledge_base_id == original["knowledge_base_id"]
        assert current_state.scope_ref == original["scope_ref"]
        assert current_state.change_cursor == original["cursor"]
        assert current_state.sync_generation == original["generation"]
        assert current_state.status == "DEGRADED"
        assert (
            current_state.last_error_code
            == "GOOGLE_DRIVE:REAUTHORIZATION_PENDING_SYNC"
        )
        assert len(oauth_secrets) == 2
        assert next(
            row for row in oauth_secrets if str(row["secret_id"]) == old_secret_id
        )["status"] == "RETIRED"
        active = [row for row in oauth_secrets if row["status"] == "ACTIVE"]
        assert len(active) == 1
        assert current_source.credential_ref == str(active[0]["secret_id"])
        assert db.scalar(
            select(secret_records.c.status).where(
                secret_records.c.secret_id == flow_id
            )
        ) == "RETIRED"
        stored = secret_store.read(
            db,
            target["tenant"].tenant_id,
            active[0]["secret_id"],
        )
        assert set(json.loads(stored)) == {
            "refresh_token",
            "token_uri",
            "client_id",
            "client_secret",
            "scopes",
        }

        with pytest.raises(GoogleDriveOAuthError) as replay:
            oauth.finalize(
                db,
                context=context,
                flow_cookie=started.cookie_value,
            )
        assert replay.value.code == "GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE"
        assert db.scalar(
            select(text("count(*)")).select_from(secret_records).where(
                secret_records.c.secret_type
                == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
            )
        ) == 2


def test_reauthorize_provider_failure_rolls_back_candidate_and_keeps_old_binding() -> None:
    adapter = ReauthorizationAdapter(
        folder_failure=GoogleDriveAdapterError(GoogleDriveErrorCode.UNAUTHORIZED)
    )
    service = GoogleDriveSourceConfigurationService(
        secret_store=_store(),
        adapter_factory=lambda *_args: adapter,
    )
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        source, state, old_secret_id = _configured_auth_required_source(
            db, target=target
        )

        with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
            service.reauthorize(
                db,
                context=_context(target),
                request=_reauthorization_request(),
            )

        assert exc_info.value.code == "GOOGLE_DRIVE_SOURCE_AUTHORIZATION_INVALID"
        db.expire_all()
        assert db.get(KnowledgeSource, source.source_id).credential_ref == old_secret_id
        assert db.get(KnowledgeSourceSyncState, state.source_sync_state_id).status == "AUTH_REQUIRED"
        secrets = tuple(
            db.execute(
                select(secret_records).where(
                    secret_records.c.secret_type
                    == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
                )
            ).mappings()
        )
        assert len(secrets) == 1
        assert secrets[0]["status"] == "ACTIVE"


def test_reauthorize_rejects_healthy_source_before_secret_or_provider_access() -> None:
    calls = 0

    def never_factory(*_args: object) -> object:
        nonlocal calls
        calls += 1
        raise AssertionError("provider must not be called")

    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        source, state, old_secret_id = _configured_auth_required_source(
            db, target=target
        )
        state.status = "HEALTHY"
        state.last_error_code = None
        db.commit()

        with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
            GoogleDriveSourceConfigurationService(
                secret_store=_store(), adapter_factory=never_factory
            ).reauthorize(
                db,
                context=_context(target),
                request=_reauthorization_request(),
            )

        assert exc_info.value.code == "GOOGLE_DRIVE_SOURCE_REAUTHORIZATION_NOT_REQUIRED"
        assert db.get(KnowledgeSource, source.source_id).credential_ref == old_secret_id
        assert calls == 0


def test_reauthorize_cursor_probe_failure_rolls_back_without_resetting_cursor() -> None:
    adapter = ReauthorizationAdapter(
        cursor_failure=GoogleDriveAdapterError(
            GoogleDriveErrorCode.TEMPORARILY_UNAVAILABLE
        )
    )
    service = GoogleDriveSourceConfigurationService(
        secret_store=_store(),
        adapter_factory=lambda *_args: adapter,
    )
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        source, state, old_secret_id = _configured_auth_required_source(
            db, target=target
        )

        with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
            service.reauthorize(
                db,
                context=_context(target),
                request=_reauthorization_request(),
            )

        assert exc_info.value.code == "GOOGLE_DRIVE_SOURCE_PROVIDER_UNAVAILABLE"
        db.expire_all()
        current_state = db.get(
            KnowledgeSourceSyncState, state.source_sync_state_id
        )
        assert current_state.status == "AUTH_REQUIRED"
        assert current_state.change_cursor == "cursor-2"
        assert current_state.sync_generation == 2
        assert db.get(KnowledgeSource, source.source_id).credential_ref == old_secret_id
        assert adapter.folder_calls == [FOLDER_ID]
        assert adapter.cursor_calls == ["cursor-2"]
        assert db.scalar(
            select(text("count(*)")).select_from(secret_records).where(
                secret_records.c.secret_type
                == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
            )
        ) == 1


def test_reauthorize_fails_closed_on_ambiguous_active_credential_custody() -> None:
    provider_calls = 0

    def never_factory(*_args: object) -> object:
        nonlocal provider_calls
        provider_calls += 1
        raise AssertionError("provider must not be called")

    store = _store()
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        source, _state, old_secret_id = _configured_auth_required_source(
            db, target=target
        )
        store.store(
            db,
            target["tenant"].tenant_id,
            "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH",
            _oauth_json(),
        )
        db.commit()

        with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
            GoogleDriveSourceConfigurationService(
                secret_store=store, adapter_factory=never_factory
            ).reauthorize(
                db,
                context=_context(target),
                request=_reauthorization_request(),
            )

        assert exc_info.value.code == "GOOGLE_DRIVE_SOURCE_CREDENTIAL_CUSTODY_AMBIGUOUS"
        assert db.get(KnowledgeSource, source.source_id).credential_ref == old_secret_id
        assert provider_calls == 0


def test_cross_tenant_reauthorization_cannot_see_or_change_source() -> None:
    provider_calls = 0

    def never_factory(*_args: object) -> object:
        nonlocal provider_calls
        provider_calls += 1
        raise AssertionError("provider must not be called")

    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        source, _state, old_secret_id = _configured_auth_required_source(
            db, target=target
        )
        cross_tenant_context = SimpleNamespace(
            tenant=target["other_tenant"],
            user=target["user"],
        )

        with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
            GoogleDriveSourceConfigurationService(
                secret_store=_store(), adapter_factory=never_factory
            ).reauthorize(
                db,
                context=cross_tenant_context,
                request=_reauthorization_request(),
            )

        assert exc_info.value.code == "GOOGLE_DRIVE_SOURCE_CONFIGURATION_INCOMPLETE"
        assert db.get(KnowledgeSource, source.source_id).credential_ref == old_secret_id
        assert provider_calls == 0


def test_create_atomically_stores_secret_source_scope_and_safe_audit() -> None:
    calls: list[dict[str, object]] = []
    store = _store()
    service = GoogleDriveSourceConfigurationService(
        secret_store=store,
        adapter_factory=_adapter_factory(_folder_response(), calls=calls),
    )
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)

        result = service.create(
            db,
            context=_context(target),
            request=_request(target["knowledge_base"].knowledge_base_id),
        )

        source = db.scalar(select(KnowledgeSource))
        state = db.scalar(select(KnowledgeSourceSyncState))
        google_secret = db.execute(
            select(secret_records).where(
                secret_records.c.secret_type
                == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
            )
        ).mappings().one()
        event = db.scalar(
            select(Event).where(
                Event.event_type == "knowledge_source.configuration.succeeded"
            )
        )

        assert result.configured is True
        assert result.source_id == source.source_id
        assert result.knowledge_base_id == target["knowledge_base"].knowledge_base_id
        assert result.selected_folder_id == FOLDER_ID
        assert result.credential_configured is True
        assert result.sync_status == "NEVER_SYNCED"
        assert source.tenant_id == target["tenant"].tenant_id
        assert source.source_type == "GOOGLE_DRIVE"
        assert source.source_name == "Google Drive"
        assert source.credential_ref == str(google_secret["secret_id"])
        assert state.tenant_id == target["tenant"].tenant_id
        assert state.source_id == source.source_id
        assert state.scope_kind == "GOOGLE_DRIVE_FOLDER"
        assert state.scope_ref == FOLDER_ID
        assert state.sync_generation == 0
        assert state.change_cursor is None
        assert event.resource_id == str(source.source_id)
        rendered_event = str(event.payload)
        assert FOLDER_ID not in rendered_event
        assert str(google_secret["secret_id"]) not in rendered_event
        assert OAUTH_SENTINEL not in bytes(google_secret["ciphertext"]).decode(
            "utf-8", errors="ignore"
        )
        assert OAUTH_SENTINEL not in rendered_event
        assert calls[0]["api"] == "drive"
        drive = calls[1]["drive"]
        assert drive.files_resource.calls == [
            {
                "fileId": FOLDER_ID,
                "fields": "id,name,mimeType,trashed,driveId",
            }
        ]


def test_cross_tenant_knowledge_base_fails_before_secret_or_provider_access() -> None:
    calls: list[dict[str, object]] = []
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        service = GoogleDriveSourceConfigurationService(
            secret_store=_store(),
            adapter_factory=_adapter_factory(_folder_response(), calls=calls),
        )

        with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
            service.create(
                db,
                context=_context(target),
                request=_request(target["other_knowledge_base"].knowledge_base_id),
            )

        assert exc_info.value.code == "GOOGLE_DRIVE_SOURCE_KNOWLEDGE_BASE_UNAVAILABLE"
        assert calls == []
        assert db.scalar(
            select(secret_records.c.secret_id).where(
                secret_records.c.secret_type
                == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
            )
        ) is None


def test_provider_failure_rolls_back_secret_source_and_scope() -> None:
    calls: list[dict[str, object]] = []
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        service = GoogleDriveSourceConfigurationService(
            secret_store=_store(),
            adapter_factory=_adapter_factory(
                GoogleDriveAdapterError(GoogleDriveErrorCode.UNAUTHORIZED),
                calls=calls,
            ),
        )

        with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
            service.create(
                db,
                context=_context(target),
                request=_request(target["knowledge_base"].knowledge_base_id),
            )

        assert exc_info.value.code == "GOOGLE_DRIVE_SOURCE_AUTHORIZATION_INVALID"
        assert db.scalar(
            select(secret_records.c.secret_id).where(
                secret_records.c.secret_type
                == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
            )
        ) is None
        assert db.scalar(select(KnowledgeSource.source_id)) is None
        assert db.scalar(select(KnowledgeSourceSyncState.source_sync_state_id)) is None


def test_second_create_is_rejected_without_adding_another_secret() -> None:
    calls: list[dict[str, object]] = []
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        service = GoogleDriveSourceConfigurationService(
            secret_store=_store(),
            adapter_factory=_adapter_factory(_folder_response(), calls=calls),
        )
        request = _request(target["knowledge_base"].knowledge_base_id)
        service.create(db, context=_context(target), request=request)

        with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
            service.create(db, context=_context(target), request=request)

        assert exc_info.value.code == "GOOGLE_DRIVE_SOURCE_ALREADY_CONFIGURED"
        assert db.scalar(
            select(text("count(*)")).select_from(KnowledgeSource)
        ) == 1
        assert db.scalar(
            select(text("count(*)")).select_from(secret_records).where(
                secret_records.c.secret_type
                == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
            )
        ) == 1


def test_status_does_not_read_secret_plaintext() -> None:
    calls: list[dict[str, object]] = []
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        service = GoogleDriveSourceConfigurationService(
            secret_store=_store(),
            adapter_factory=_adapter_factory(_folder_response(), calls=calls),
        )
        created = service.create(
            db,
            context=_context(target),
            request=_request(target["knowledge_base"].knowledge_base_id),
        )

        class NeverReadStore:
            def read(self, *_args: object) -> str:
                raise AssertionError("status must not read secret plaintext")

        status_service = GoogleDriveSourceConfigurationService(
            secret_store=NeverReadStore(),
            adapter_factory=lambda *_args: (_ for _ in ()).throw(
                AssertionError("status must not call provider")
            ),
        )
        status = status_service.status(
            db,
            tenant_id=target["tenant"].tenant_id,
        )

        assert status == created


def test_status_without_source_is_safe_and_does_not_read_secret() -> None:
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)

        class NeverReadStore:
            def read(self, *_args: object) -> str:
                raise AssertionError("status must not read secret plaintext")

        status = GoogleDriveSourceConfigurationService(
            secret_store=NeverReadStore()
        ).status(db, tenant_id=target["tenant"].tenant_id)

        assert status.configured is False
        assert status.credential_configured is False
        assert status.sync_status == "NOT_CONFIGURED"
        assert status.source_id is None
        assert status.knowledge_base_id is None
        assert status.selected_folder_id is None


def test_status_fails_closed_when_credential_metadata_is_not_active() -> None:
    calls: list[dict[str, object]] = []
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        service = GoogleDriveSourceConfigurationService(
            secret_store=_store(),
            adapter_factory=_adapter_factory(_folder_response(), calls=calls),
        )
        created = service.create(
            db,
            context=_context(target),
            request=_request(target["knowledge_base"].knowledge_base_id),
        )
        db.execute(
            update(secret_records)
            .where(
                secret_records.c.secret_type
                == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
            )
            .values(status="RETIRED")
        )
        db.commit()

        status = service.status(db, tenant_id=target["tenant"].tenant_id)

        assert status.source_id == created.source_id
        assert status.configured is True
        assert status.credential_configured is False
        assert status.sync_status == "NEVER_SYNCED"


def test_missing_runtime_binding_fails_before_secret_or_provider_access() -> None:
    calls: list[dict[str, object]] = []
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        db.execute(delete(KnowledgeRuntimeBinding))
        db.commit()
        service = GoogleDriveSourceConfigurationService(
            secret_store=_store(),
            adapter_factory=_adapter_factory(_folder_response(), calls=calls),
        )

        with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
            service.create(
                db,
                context=_context(target),
                request=_request(target["knowledge_base"].knowledge_base_id),
            )

        assert exc_info.value.code == "GOOGLE_DRIVE_SOURCE_RUNTIME_UNAVAILABLE"
        assert calls == []
        assert db.scalar(
            select(secret_records.c.secret_id).where(
                secret_records.c.secret_type
                == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
            )
        ) is None


def test_invalid_oauth_shape_is_rejected_and_rolled_back_without_provider_call() -> None:
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        service = GoogleDriveSourceConfigurationService(secret_store=_store())
        request = GoogleDriveSourceConfigurationRequest(
            knowledge_base_id=target["knowledge_base"].knowledge_base_id,
            selected_folder_id=FOLDER_ID,
            authorized_user_oauth='{"refresh_token":"not-enough-fields"}',
        )

        with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
            service.create(db, context=_context(target), request=request)

        assert exc_info.value.code == "GOOGLE_DRIVE_SOURCE_AUTHORIZATION_INVALID"
        assert db.scalar(
            select(secret_records.c.secret_id).where(
                secret_records.c.secret_type
                == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
            )
        ) is None


@pytest.mark.parametrize(
    ("adapter_code", "service_code"),
    [
        (GoogleDriveErrorCode.NOT_FOUND, "GOOGLE_DRIVE_SOURCE_FOLDER_INVALID"),
        (GoogleDriveErrorCode.INVALID_RESPONSE, "GOOGLE_DRIVE_SOURCE_FOLDER_INVALID"),
        (GoogleDriveErrorCode.RATE_LIMITED, "GOOGLE_DRIVE_SOURCE_PROVIDER_UNAVAILABLE"),
        (
            GoogleDriveErrorCode.TEMPORARILY_UNAVAILABLE,
            "GOOGLE_DRIVE_SOURCE_PROVIDER_UNAVAILABLE",
        ),
    ],
)
def test_folder_probe_failures_are_safe_and_atomic(
    adapter_code: GoogleDriveErrorCode,
    service_code: str,
) -> None:
    calls: list[dict[str, object]] = []
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        service = GoogleDriveSourceConfigurationService(
            secret_store=_store(),
            adapter_factory=_adapter_factory(
                GoogleDriveAdapterError(adapter_code),
                calls=calls,
            ),
        )

        with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
            service.create(
                db,
                context=_context(target),
                request=_request(target["knowledge_base"].knowledge_base_id),
            )

        assert exc_info.value.code == service_code
        assert db.scalar(select(KnowledgeSource.source_id)) is None
        assert db.scalar(
            select(secret_records.c.secret_id).where(
                secret_records.c.secret_type
                == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
            )
        ) is None


def test_inactive_knowledge_base_is_rejected_before_secret_or_provider_access() -> None:
    calls: list[dict[str, object]] = []
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        target["knowledge_base"].status = "INACTIVE"
        db.commit()
        service = GoogleDriveSourceConfigurationService(
            secret_store=_store(),
            adapter_factory=_adapter_factory(_folder_response(), calls=calls),
        )

        with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
            service.create(
                db,
                context=_context(target),
                request=_request(target["knowledge_base"].knowledge_base_id),
            )

        assert exc_info.value.code == "GOOGLE_DRIVE_SOURCE_KNOWLEDGE_BASE_UNAVAILABLE"
        assert calls == []
        assert db.scalar(
            select(secret_records.c.secret_id).where(
                secret_records.c.secret_type
                == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
            )
        ) is None


@pytest.mark.parametrize(
    "oauth_json",
    [
        "not-json",
        '{"refresh_token":"one","refresh_token":"two"}',
        (
            '{"refresh_token":"refresh","token_uri":"https://oauth2.googleapis.com/token",'
            '"client_id":"client","client_secret":"secret",'
            '"scopes":["https://www.googleapis.com/auth/drive.file"]}'
        ),
    ],
)
def test_malformed_duplicate_key_or_wrong_scope_oauth_is_atomic(
    oauth_json: str,
) -> None:
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        request = GoogleDriveSourceConfigurationRequest(
            knowledge_base_id=target["knowledge_base"].knowledge_base_id,
            selected_folder_id=FOLDER_ID,
            authorized_user_oauth=oauth_json,
        )

        with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
            GoogleDriveSourceConfigurationService(secret_store=_store()).create(
                db,
                context=_context(target),
                request=request,
            )

        assert exc_info.value.code == "GOOGLE_DRIVE_SOURCE_AUTHORIZATION_INVALID"
        assert db.scalar(select(KnowledgeSource.source_id)) is None
        assert db.scalar(
            select(secret_records.c.secret_id).where(
                secret_records.c.secret_type
                == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
            )
        ) is None


@pytest.mark.parametrize(
    "adapter_code",
    [
        GoogleDriveErrorCode.CREDENTIAL_INVALID,
        GoogleDriveErrorCode.OAUTH_REFRESH_REVOKED,
        GoogleDriveErrorCode.UNAUTHORIZED,
    ],
)
def test_all_credential_failure_classes_roll_back(
    adapter_code: GoogleDriveErrorCode,
) -> None:
    calls: list[dict[str, object]] = []
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        service = GoogleDriveSourceConfigurationService(
            secret_store=_store(),
            adapter_factory=_adapter_factory(
                GoogleDriveAdapterError(adapter_code),
                calls=calls,
            ),
        )

        with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
            service.create(
                db,
                context=_context(target),
                request=_request(target["knowledge_base"].knowledge_base_id),
            )

        assert exc_info.value.code == "GOOGLE_DRIVE_SOURCE_AUTHORIZATION_INVALID"
        assert db.scalar(select(KnowledgeSource.source_id)) is None
        assert db.scalar(
            select(secret_records.c.secret_id).where(
                secret_records.c.secret_type
                == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
            )
        ) is None


def test_secret_store_failure_leaves_no_source_or_sync_state() -> None:
    class FailingStore:
        def store(self, *_args: object) -> object:
            raise RuntimeError("secret backend unavailable")

    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)

        with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
            GoogleDriveSourceConfigurationService(secret_store=FailingStore()).create(
                db,
                context=_context(target),
                request=_request(target["knowledge_base"].knowledge_base_id),
            )

        assert exc_info.value.code == "GOOGLE_DRIVE_SOURCE_CONFIGURATION_FAILED"
        assert db.scalar(select(KnowledgeSource.source_id)) is None
        assert db.scalar(select(KnowledgeSourceSyncState.source_sync_state_id)) is None


def test_database_failure_after_secret_insert_rolls_back_everything() -> None:
    calls: list[dict[str, object]] = []
    with Session(ENGINE, expire_on_commit=False) as db:
        target = _seed(db)
        service = GoogleDriveSourceConfigurationService(
            secret_store=_store(),
            adapter_factory=_adapter_factory(_folder_response(), calls=calls),
        )

        def reject_source_flush(
            session: Session,
            _flush_context: object,
            _instances: object,
        ) -> None:
            if any(isinstance(item, KnowledgeSource) for item in session.new):
                raise RuntimeError("simulated persistence failure")

        sqlalchemy_event.listen(db, "before_flush", reject_source_flush)
        try:
            with pytest.raises(GoogleDriveSourceConfigurationError) as exc_info:
                service.create(
                    db,
                    context=_context(target),
                    request=_request(target["knowledge_base"].knowledge_base_id),
                )
        finally:
            sqlalchemy_event.remove(db, "before_flush", reject_source_flush)

        assert exc_info.value.code == "GOOGLE_DRIVE_SOURCE_CONFIGURATION_FAILED"
        assert db.scalar(select(KnowledgeSource.source_id)) is None
        assert db.scalar(select(KnowledgeSourceSyncState.source_sync_state_id)) is None
        assert db.scalar(
            select(secret_records.c.secret_id).where(
                secret_records.c.secret_type
                == "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
            )
        ) is None
