from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
import hmac
import json
import re
import secrets
from typing import Literal, Protocol
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.google_drive_source_configuration_service import (
    GoogleDriveSourceConfigurationService,
)
from app.models import KnowledgeBase, secret_records
from app.schemas import (
    GoogleDriveSourceConfigurationRequest,
    GoogleDriveSourceConfigurationResponse,
    GoogleDriveSourceReauthorizationRequest,
)
from app.secret_store import SecretStore


GOOGLE_DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
GOOGLE_DRIVE_OAUTH_COOKIE = "__Host-aibox-gdrive-oauth"
GOOGLE_DRIVE_OAUTH_CALLBACK_PATH = "/api/v1/integrations/google-drive/oauth/callback"
GOOGLE_DRIVE_OAUTH_RESULT_PATH = "/google-drive/oauth/result"
GOOGLE_DRIVE_OAUTH_FLOW_SECRET_TYPE = "GOOGLE_DRIVE_OAUTH_FLOW"
GOOGLE_DRIVE_OAUTH_FLOW_TTL_SECONDS = 600
_FOLDER_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,255}\Z", re.ASCII)
_NONCE_PATTERN = re.compile(r"[A-Za-z0-9_-]{40,128}\Z", re.ASCII)


class GoogleDriveOAuthError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("Google Drive OAuth flow failed.")


@dataclass(frozen=True)
class GoogleDriveOAuthFlow:
    version: int
    phase: Literal["STARTED", "PROVIDER_COMPLETE"]
    operation: Literal["CREATE", "REAUTHORIZE"]
    tenant_id: UUID
    user_id: UUID
    membership_id: UUID
    knowledge_base_id: UUID
    selected_folder_id: str | None
    state: str
    browser_nonce: str
    code_verifier: str
    created_at: int
    expires_at: int
    staged_credential: str | None = None

    def to_json(self) -> str:
        payload = asdict(self)
        for key in ("tenant_id", "user_id", "membership_id", "knowledge_base_id"):
            payload[key] = str(payload[key])
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, value: str) -> "GoogleDriveOAuthFlow":
        try:
            payload = json.loads(value)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE") from exc
        expected = {
            "version",
            "phase",
            "operation",
            "tenant_id",
            "user_id",
            "membership_id",
            "knowledge_base_id",
            "selected_folder_id",
            "state",
            "browser_nonce",
            "code_verifier",
            "created_at",
            "expires_at",
            "staged_credential",
        }
        if not isinstance(payload, dict) or set(payload) != expected:
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE")
        try:
            flow = cls(
                version=payload["version"],
                phase=payload["phase"],
                operation=payload["operation"],
                tenant_id=UUID(payload["tenant_id"]),
                user_id=UUID(payload["user_id"]),
                membership_id=UUID(payload["membership_id"]),
                knowledge_base_id=UUID(payload["knowledge_base_id"]),
                selected_folder_id=payload["selected_folder_id"],
                state=payload["state"],
                browser_nonce=payload["browser_nonce"],
                code_verifier=payload["code_verifier"],
                created_at=payload["created_at"],
                expires_at=payload["expires_at"],
                staged_credential=payload["staged_credential"],
            )
        except (TypeError, ValueError, AttributeError) as exc:
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE") from exc
        if (
            flow.version != 1
            or flow.phase not in {"STARTED", "PROVIDER_COMPLETE"}
            or flow.operation not in {"CREATE", "REAUTHORIZE"}
            or type(flow.created_at) is not int
            or type(flow.expires_at) is not int
            or flow.expires_at - flow.created_at != GOOGLE_DRIVE_OAUTH_FLOW_TTL_SECONDS
            or not _NONCE_PATTERN.fullmatch(flow.state)
            or not _NONCE_PATTERN.fullmatch(flow.browser_nonce)
            or not _NONCE_PATTERN.fullmatch(flow.code_verifier)
            or (
                flow.selected_folder_id is not None
                and _FOLDER_ID_PATTERN.fullmatch(flow.selected_folder_id) is None
            )
            or (flow.operation == "CREATE") != (flow.selected_folder_id is not None)
            or (flow.phase == "STARTED") != (flow.staged_credential is None)
        ):
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE")
        return flow


@dataclass(frozen=True)
class GoogleDriveOAuthStartResult:
    authorization_url: str
    cookie_name: str
    cookie_value: str
    max_age: int = GOOGLE_DRIVE_OAUTH_FLOW_TTL_SECONDS


@dataclass(frozen=True)
class GoogleDriveOAuthCallbackResult:
    result_path: str = GOOGLE_DRIVE_OAUTH_RESULT_PATH


class GoogleDriveOAuthProvider(Protocol):
    def authorization_url(self, *, state: str, code_verifier: str) -> str: ...

    def exchange(self, *, code: str, state: str, code_verifier: str) -> str: ...


class GoogleAuthOAuthlibProvider:
    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
    ) -> None:
        self._client_config = {
            "web": {
                "client_id": client_id,
                "client_secret": client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": [redirect_uri],
            }
        }
        self._redirect_uri = redirect_uri

    def _flow(self, *, state: str, code_verifier: str):
        if (
            not self._client_config["web"]["client_id"]
            or not self._client_config["web"]["client_secret"]
        ):
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_NOT_CONFIGURED")
        from google_auth_oauthlib.flow import Flow

        flow = Flow.from_client_config(
            self._client_config,
            scopes=[GOOGLE_DRIVE_READONLY_SCOPE],
            state=state,
            autogenerate_code_verifier=False,
            code_verifier=code_verifier,
        )
        flow.redirect_uri = self._redirect_uri
        return flow

    def authorization_url(self, *, state: str, code_verifier: str) -> str:
        flow = self._flow(state=state, code_verifier=code_verifier)
        url, returned_state = flow.authorization_url(
            access_type="offline",
            include_granted_scopes="true",
            prompt="consent",
        )
        if not hmac.compare_digest(returned_state, state):
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_PROVIDER_INVALID")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.hostname != "accounts.google.com":
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_PROVIDER_INVALID")
        return url

    def exchange(self, *, code: str, state: str, code_verifier: str) -> str:
        flow = self._flow(state=state, code_verifier=code_verifier)
        try:
            flow.fetch_token(code=code)
            credentials = flow.credentials
            required = {
                "refresh_token": credentials.refresh_token,
                "token_uri": credentials.token_uri,
                "client_id": credentials.client_id,
                "client_secret": credentials.client_secret,
            }
            if any(
                not isinstance(value, str) or not value.strip()
                for value in required.values()
            ):
                raise GoogleDriveOAuthError(
                    "GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN_REQUIRED"
                    if not required["refresh_token"]
                    else "GOOGLE_DRIVE_OAUTH_PROVIDER_INVALID"
                )
            scopes = credentials.scopes
            if (
                not isinstance(scopes, (list, tuple))
                or set(scopes) != {GOOGLE_DRIVE_READONLY_SCOPE}
            ):
                raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_SCOPE_INVALID")
            return json.dumps(
                {
                    **required,
                    "scopes": [GOOGLE_DRIVE_READONLY_SCOPE],
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        except GoogleDriveOAuthError:
            raise
        except Exception as exc:
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_PROVIDER_INVALID") from exc


class GoogleDriveOAuthFlowStore(Protocol):
    def create(self, db: Session, flow: GoogleDriveOAuthFlow) -> UUID: ...

    def load(
        self,
        db: Session,
        flow_id: UUID,
        *,
        expected_tenant_id: UUID | None = None,
    ) -> GoogleDriveOAuthFlow: ...

    def replace(
        self,
        db: Session,
        flow_id: UUID,
        flow: GoogleDriveOAuthFlow,
    ) -> None: ...

    def consume(self, db: Session, flow_id: UUID) -> None: ...


class SecretStoreGoogleDriveOAuthFlowStore:
    def __init__(self, secret_store: SecretStore) -> None:
        self._secret_store = secret_store

    def create(self, db: Session, flow: GoogleDriveOAuthFlow) -> UUID:
        return self._secret_store.store(
            db,
            flow.tenant_id,
            GOOGLE_DRIVE_OAUTH_FLOW_SECRET_TYPE,
            flow.to_json(),
        )

    @staticmethod
    def _tenant_id(
        db: Session,
        flow_id: UUID,
        *,
        expected_tenant_id: UUID | None = None,
    ) -> UUID:
        statement = select(secret_records.c.tenant_id).where(
                secret_records.c.secret_id == flow_id,
                secret_records.c.secret_type == GOOGLE_DRIVE_OAUTH_FLOW_SECRET_TYPE,
                secret_records.c.status == "ACTIVE",
            )
        if expected_tenant_id is not None:
            statement = statement.where(
                secret_records.c.tenant_id == expected_tenant_id
            )
        tenant_id = db.scalar(statement.with_for_update())
        if not isinstance(tenant_id, UUID):
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE")
        return tenant_id

    def load(
        self,
        db: Session,
        flow_id: UUID,
        *,
        expected_tenant_id: UUID | None = None,
    ) -> GoogleDriveOAuthFlow:
        tenant_id = self._tenant_id(
            db,
            flow_id,
            expected_tenant_id=expected_tenant_id,
        )
        try:
            return GoogleDriveOAuthFlow.from_json(
                self._secret_store.read(db, tenant_id, flow_id)
            )
        except GoogleDriveOAuthError:
            raise
        except Exception as exc:
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE") from exc

    def replace(
        self,
        db: Session,
        flow_id: UUID,
        flow: GoogleDriveOAuthFlow,
    ) -> None:
        self._secret_store.replace(db, flow.tenant_id, flow_id, flow.to_json())

    def consume(self, db: Session, flow_id: UUID) -> None:
        result = db.execute(
            update(secret_records)
            .where(
                secret_records.c.secret_id == flow_id,
                secret_records.c.secret_type == GOOGLE_DRIVE_OAUTH_FLOW_SECRET_TYPE,
                secret_records.c.status == "ACTIVE",
            )
            .values(status="RETIRED")
        )
        if result.rowcount != 1:
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE")


CurrentKnowledgeBase = Callable[[Session, UUID], UUID]


def _current_knowledge_base(db: Session, tenant_id: UUID) -> UUID:
    matches = tuple(
        db.scalars(
            select(KnowledgeBase.knowledge_base_id).where(
                KnowledgeBase.tenant_id == tenant_id,
                KnowledgeBase.status == "ACTIVE",
            )
        ).all()
    )
    if len(matches) != 1:
        raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_KNOWLEDGE_BASE_UNAVAILABLE")
    return matches[0]


class GoogleDriveOAuthService:
    def __init__(
        self,
        *,
        flow_store: GoogleDriveOAuthFlowStore,
        provider: GoogleDriveOAuthProvider,
        configuration_service: GoogleDriveSourceConfigurationService,
        current_knowledge_base: CurrentKnowledgeBase = _current_knowledge_base,
        clock: Callable[[], int],
    ) -> None:
        self._flow_store = flow_store
        self._provider = provider
        self._configuration_service = configuration_service
        self._current_knowledge_base = current_knowledge_base
        self._clock = clock

    @staticmethod
    def parse_cookie(value: str) -> tuple[UUID, str]:
        try:
            raw_flow_id, browser_nonce = value.split(".", 1)
            flow_id = UUID(raw_flow_id)
        except (AttributeError, ValueError) as exc:
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_BROWSER_MISMATCH") from exc
        if str(flow_id) != raw_flow_id or _NONCE_PATTERN.fullmatch(browser_nonce) is None:
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_BROWSER_MISMATCH")
        return flow_id, browser_nonce

    @staticmethod
    def _validate_flow_time(flow: GoogleDriveOAuthFlow, now: int) -> None:
        if now < flow.created_at or now > flow.expires_at:
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FLOW_EXPIRED")

    @staticmethod
    def _validate_credential(value: str) -> None:
        try:
            credential = json.loads(value)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_CREDENTIAL_INVALID") from exc
        if (
            not isinstance(credential, dict)
            or not isinstance(credential.get("refresh_token"), str)
            or not credential["refresh_token"]
        ):
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_REFRESH_TOKEN_REQUIRED")
        scopes = credential.get("scopes")
        if not isinstance(scopes, list) or set(scopes) != {GOOGLE_DRIVE_READONLY_SCOPE}:
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_SCOPE_INVALID")

    def start(
        self,
        db: Session,
        *,
        context: object,
        selected_folder_id: str | None,
    ) -> GoogleDriveOAuthStartResult:
        tenant_id = context.tenant.tenant_id
        try:
            current = self._configuration_service.status(db, tenant_id=tenant_id)
            if not current.configured:
                if (
                    not isinstance(selected_folder_id, str)
                    or _FOLDER_ID_PATTERN.fullmatch(selected_folder_id) is None
                ):
                    raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FOLDER_REQUIRED")
                operation: Literal["CREATE", "REAUTHORIZE"] = "CREATE"
                knowledge_base_id = self._current_knowledge_base(db, tenant_id)
            else:
                if selected_folder_id is not None:
                    raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_SELECTOR_FORBIDDEN")
                if (
                    current.sync_status != "AUTH_REQUIRED"
                    or current.knowledge_base_id is None
                ):
                    raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_REAUTHORIZATION_NOT_REQUIRED")
                operation = "REAUTHORIZE"
                knowledge_base_id = current.knowledge_base_id

            now = self._clock()
            flow = GoogleDriveOAuthFlow(
                version=1,
                phase="STARTED",
                operation=operation,
                tenant_id=tenant_id,
                user_id=context.user.user_id,
                membership_id=context.membership.membership_id,
                knowledge_base_id=knowledge_base_id,
                selected_folder_id=selected_folder_id,
                state=secrets.token_urlsafe(32),
                browser_nonce=secrets.token_urlsafe(32),
                code_verifier=secrets.token_urlsafe(64),
                created_at=now,
                expires_at=now + GOOGLE_DRIVE_OAUTH_FLOW_TTL_SECONDS,
            )
            authorization_url = self._provider.authorization_url(
                state=flow.state,
                code_verifier=flow.code_verifier,
            )
            flow_id = self._flow_store.create(db, flow)
            db.commit()
            return GoogleDriveOAuthStartResult(
                authorization_url=authorization_url,
                cookie_name=GOOGLE_DRIVE_OAUTH_COOKIE,
                cookie_value=f"{flow_id}.{flow.browser_nonce}",
            )
        except GoogleDriveOAuthError:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_START_FAILED") from exc

    def callback(
        self,
        db: Session,
        *,
        flow_cookie: str,
        state: str,
        code: str,
    ) -> GoogleDriveOAuthCallbackResult:
        try:
            flow_id, browser_nonce = self.parse_cookie(flow_cookie)
            flow = self._flow_store.load(db, flow_id)
            self._validate_flow_time(flow, self._clock())
            if flow.phase != "STARTED":
                raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE")
            if not hmac.compare_digest(flow.browser_nonce, browser_nonce):
                raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_BROWSER_MISMATCH")
            if not isinstance(state, str) or not hmac.compare_digest(flow.state, state):
                raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_STATE_MISMATCH")
            if not isinstance(code, str) or not 1 <= len(code) <= 4096:
                raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_PROVIDER_INVALID")
            staged_credential = self._provider.exchange(
                code=code,
                state=flow.state,
                code_verifier=flow.code_verifier,
            )
            self._validate_credential(staged_credential)
            self._flow_store.replace(
                db,
                flow_id,
                replace(
                    flow,
                    phase="PROVIDER_COMPLETE",
                    staged_credential=staged_credential,
                ),
            )
            db.commit()
            return GoogleDriveOAuthCallbackResult()
        except GoogleDriveOAuthError:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_CALLBACK_FAILED") from exc

    def finalize(
        self,
        db: Session,
        *,
        context: object,
        flow_cookie: str,
    ) -> GoogleDriveSourceConfigurationResponse:
        try:
            flow_id, browser_nonce = self.parse_cookie(flow_cookie)
            flow = self._flow_store.load(
                db,
                flow_id,
                expected_tenant_id=context.tenant.tenant_id,
            )
            self._validate_flow_time(flow, self._clock())
            if (
                flow.phase != "PROVIDER_COMPLETE"
                or flow.staged_credential is None
                or not hmac.compare_digest(flow.browser_nonce, browser_nonce)
            ):
                raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FLOW_UNAVAILABLE")
            if (
                context.tenant.tenant_id != flow.tenant_id
                or context.user.user_id != flow.user_id
                or context.membership.membership_id != flow.membership_id
                or context.membership.membership_status != "ACTIVE"
                or "TENANT_ADMIN" not in context.roles
            ):
                raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FINALIZE_DENIED")
            if flow.operation == "CREATE":
                if (
                    self._current_knowledge_base(db, flow.tenant_id)
                    != flow.knowledge_base_id
                ):
                    raise GoogleDriveOAuthError(
                        "GOOGLE_DRIVE_OAUTH_KNOWLEDGE_BASE_UNAVAILABLE"
                    )
                response = self._configuration_service.create(
                    db,
                    context=context,
                    request=GoogleDriveSourceConfigurationRequest(
                        knowledge_base_id=flow.knowledge_base_id,
                        selected_folder_id=flow.selected_folder_id,
                        authorized_user_oauth=SecretStr(flow.staged_credential),
                    ),
                    commit=False,
                )
            else:
                response = self._configuration_service.reauthorize(
                    db,
                    context=context,
                    request=GoogleDriveSourceReauthorizationRequest(
                        authorized_user_oauth=SecretStr(flow.staged_credential)
                    ),
                    commit=False,
                )
            self._flow_store.consume(db, flow_id)
            db.commit()
            return response
        except GoogleDriveOAuthError:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            raise GoogleDriveOAuthError("GOOGLE_DRIVE_OAUTH_FINALIZE_FAILED") from exc
