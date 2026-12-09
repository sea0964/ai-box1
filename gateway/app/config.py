from functools import lru_cache
import ipaddress
import json
from pathlib import Path
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, StrictStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

DeploymentMode = Literal["CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"]
DeploymentEnvironment = Literal["TEST", "DEVELOPMENT", "PRODUCTION"]

_DEDICATED_MODES = {"CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"}
_KEY_VERSION_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")
_CANONICAL_DECIMAL_PATTERN = re.compile(r"(?:0|[1-9][0-9]*)\Z")
_ISSUER_PATH_SEGMENT_PATTERN = re.compile(
    r"[A-Za-z0-9._~!$&'()*+,;=:@-]+\Z",
    re.ASCII,
)
_COMPOSE_KEYCLOAK_JWKS_URL = (
    "http://keycloak:8080/realms/aibox/protocol/openid-connect/certs"
)
_JWKS_SUFFIX = "/protocol/openid-connect/certs"


def _canonical_origin(value: str, *, environment: DeploymentEnvironment, field: str) -> str:
    try:
        raw = value.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{field} must be canonical ASCII") from exc
    if not raw or len(raw) > 255 or "%" in value:
        raise ValueError(f"{field} must be between 1 and 255 ASCII bytes")

    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{field} is not a canonical origin") from exc
    if parsed.scheme not in {"http", "https"} or parsed.scheme != parsed.scheme.lower():
        raise ValueError(f"{field} must use lowercase http or https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{field} must not contain userinfo")
    if parsed.path or parsed.query or parsed.fragment or not parsed.netloc:
        raise ValueError(f"{field} must contain only scheme and authority")

    host = parsed.hostname
    if not host or "*" in host or host.endswith("."):
        raise ValueError(f"{field} has an invalid host")

    is_ipv6 = ":" in host
    if is_ipv6:
        try:
            canonical_host = ipaddress.IPv6Address(host).compressed
        except ValueError as exc:
            raise ValueError(f"{field} has an invalid IPv6 host") from exc
        rendered_host = f"[{canonical_host}]"
    else:
        try:
            canonical_host = str(ipaddress.IPv4Address(host))
        except ValueError:
            if re.fullmatch(r"[0-9.]+", host):
                raise ValueError(f"{field} has a noncanonical IPv4 host")
            try:
                canonical_host = host.encode("idna").decode("ascii")
            except UnicodeError as exc:
                raise ValueError(f"{field} has an invalid DNS host") from exc
            labels = canonical_host.split(".")
            if any(
                not label
                or len(label) > 63
                or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
                for label in labels
            ):
                raise ValueError(f"{field} has an invalid DNS host")
            if canonical_host != host:
                raise ValueError(f"{field} host is not canonical lowercase IDNA")
        rendered_host = canonical_host

    has_explicit_port = (
        parsed.netloc.rpartition("]")[2].startswith(":")
        if is_ipv6
        else ":" in parsed.netloc
    )
    if has_explicit_port and port is None:
        raise ValueError(f"{field} has an invalid port")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError(f"{field} has an invalid port")
    if (parsed.scheme, port) in {("https", 443), ("http", 80)}:
        raise ValueError(f"{field} must omit the default port")

    canonical = f"{parsed.scheme}://{rendered_host}"
    if port is not None:
        canonical += f":{port}"
    if value != canonical:
        raise ValueError(f"{field} is not canonical")

    if parsed.scheme == "http":
        if environment == "PRODUCTION" or canonical_host not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            raise ValueError(f"{field} may use HTTP only for explicit local development")
    return canonical


def _canonical_issuer(value: str, *, environment: DeploymentEnvironment) -> str:
    try:
        raw = value.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError("keycloak_issuer must be canonical ASCII") from exc
    if (
        not raw
        or len(raw) > 512
        or any(byte < 0x21 or byte > 0x7E for byte in raw)
        or "%" in value
        or "\\" in value
    ):
        raise ValueError("keycloak_issuer is not canonical")
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise ValueError("keycloak_issuer is invalid") from exc
    if not parsed.path or parsed.path == "/" or parsed.path.endswith("/"):
        raise ValueError("keycloak_issuer must be a canonical realm URL")
    if parsed.query or parsed.fragment:
        raise ValueError("keycloak_issuer must not contain query or fragment")
    origin = f"{parsed.scheme}://{parsed.netloc}"
    _canonical_origin(origin, environment=environment, field="keycloak_issuer origin")
    if value != f"{origin}{parsed.path}" or "//" in parsed.path:
        raise ValueError("keycloak_issuer is not canonical")
    path_segments = parsed.path.split("/")[1:]
    if any(
        segment in {".", "..", ""}
        or _ISSUER_PATH_SEGMENT_PATTERN.fullmatch(segment) is None
        for segment in path_segments
    ):
        raise ValueError("keycloak_issuer path is not canonical")
    return value


def _reject_duplicate_json_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("handoff key policy contains a duplicate version")
        result[key] = value
    return result


def _parse_handoff_key_policy(value: str) -> dict[str, int | None]:
    try:
        raw = value.encode("utf-8")
    except UnicodeEncodeError as exc:  # pragma: no cover - str is valid Unicode
        raise ValueError("handoff key policy must be UTF-8") from exc
    if not raw or len(raw) > 1024:
        raise ValueError("handoff key policy exceeds its byte bound")
    try:
        parsed = json.loads(
            value,
            object_pairs_hook=_reject_duplicate_json_pairs,
            parse_constant=lambda constant: (_ for _ in ()).throw(
                ValueError(f"non-finite JSON constant {constant}")
            ),
        )
    except (json.JSONDecodeError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError("handoff key policy is invalid JSON") from exc
    if not isinstance(parsed, dict) or not 1 <= len(parsed) <= 8:
        raise ValueError("handoff key policy must contain one to eight versions")
    result: dict[str, int | None] = {}
    for version, open_until in parsed.items():
        if not isinstance(version, str) or not _KEY_VERSION_PATTERN.fullmatch(version):
            raise ValueError("handoff key policy has an invalid version")
        if open_until is not None and (
            type(open_until) is not int or not 0 <= open_until <= 253402300739
        ):
            raise ValueError("handoff key policy has an invalid open_until")
        result[version] = open_until
    canonical = json.dumps(
        result,
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if canonical != value:
        raise ValueError("handoff key policy is not canonical JSON")
    return result


def _parse_canonical_decimal(value: str, *, minimum: int, maximum: int, field: str) -> int:
    if not _CANONICAL_DECIMAL_PATTERN.fullmatch(value):
        raise ValueError(f"{field} must be a canonical decimal integer")
    parsed = int(value)
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{field} is out of range")
    return parsed


def _require_canonical_source_commit_sha(value: str | None) -> str | None:
    if value is not None and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value) is None:
        raise ValueError(
            "source_commit_sha must be a 40 or 64 character lowercase hex digest"
        )
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        populate_by_name=True,
    )

    app_name: str = "AI Box Gateway"
    app_version: str = "0.1.0"
    environment: str = "development"
    source_commit_sha: StrictStr | None = Field(
        default=None,
        validation_alias="AI_BOX_SOURCE_COMMIT_SHA",
    )
    restore_test_result_root: Path = Field(
        default=Path("/var/lib/aibox/recovery-results"),
        validation_alias="AI_BOX_RESTORE_TEST_RESULT_ROOT",
    )

    deployment_mode: DeploymentMode = "CUSTOMER_OWNED_CLOUD_PRIVATE"
    deployment_environment: DeploymentEnvironment = "TEST"

    postgres_host: str = "postgres"
    postgres_port: int = 5432
    postgres_db: str = "aibox"
    postgres_user: str = "aibox"
    postgres_password: SecretStr

    bootstrap_token: SecretStr

    keycloak_issuer: str = "http://localhost:8081/realms/aibox"
    keycloak_jwks_url: str = "http://keycloak:8080/realms/aibox/protocol/openid-connect/certs"
    keycloak_audience: str = "ai-box-web"

    ai_box_public_origin: StrictStr
    ai_box_keycloak_public_origin: StrictStr
    ai_box_line_handoff_enabled: StrictStr
    ai_box_line_handoff_key_policy_json: StrictStr | None = None
    ai_box_line_handoff_recovery_not_before: StrictStr | None = None
    ai_box_line_handoff_config_generation: StrictStr | None = None
    ai_box_line_account_link_issuer_mode: StrictStr = "V1"
    ai_box_line_handoff_v2_key_version: StrictStr | None = None
    ai_box_line_handoff_v2_recovery_generation: StrictStr | None = None

    google_oauth_client_id: SecretStr | None = None
    google_oauth_client_secret: SecretStr | None = None

    # Base URL of the dedicated Dify API service on its private Docker network.
    dify_internal_url: str = "http://api:5001"

    original_filestore_root: Path = Path("/var/lib/aibox/originals")
    manual_upload_max_bytes: int = Field(default=52_428_800, gt=0)

    @field_validator("source_commit_sha")
    @classmethod
    def require_canonical_source_commit_sha(cls, value: str | None) -> str | None:
        return _require_canonical_source_commit_sha(value)

    @field_validator(
        "ai_box_line_handoff_v2_key_version",
        "ai_box_line_handoff_v2_recovery_generation",
        mode="before",
    )
    @classmethod
    def normalize_empty_optional_v2_setting(cls, value: str | None) -> str | None:
        return None if value == "" else value

    @field_validator("postgres_password", "bootstrap_token")
    @classmethod
    def reject_placeholder_secret(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value().strip()
        if not raw or raw.startswith("replace-with-") or raw == "changeme":
            raise ValueError("secret is missing or still a placeholder")
        return SecretStr(raw)

    @field_validator("google_oauth_client_id", "google_oauth_client_secret", mode="before")
    @classmethod
    def normalize_empty_optional_google_oauth_setting(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("google_oauth_client_id", "google_oauth_client_secret")
    @classmethod
    def reject_placeholder_google_oauth_secret(
        cls, value: SecretStr | None
    ) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value().strip()
        if not raw or raw.startswith("replace-with-") or raw == "changeme":
            raise ValueError("Google OAuth application credential is unavailable")
        return SecretStr(raw)

    @field_validator("original_filestore_root", "restore_test_result_root")
    @classmethod
    def require_absolute_gateway_storage_root(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("gateway storage roots must be absolute")
        return value

    @model_validator(mode="after")
    def validate_deployment_security_settings(self) -> "Settings":
        if (self.google_oauth_client_id is None) != (
            self.google_oauth_client_secret is None
        ):
            raise ValueError("Google OAuth application credentials must be configured together")
        _canonical_origin(
            self.ai_box_public_origin,
            environment=self.deployment_environment,
            field="ai_box_public_origin",
        )
        keycloak_public_origin = _canonical_origin(
            self.ai_box_keycloak_public_origin,
            environment=self.deployment_environment,
            field="ai_box_keycloak_public_origin",
        )
        issuer = _canonical_issuer(
            self.keycloak_issuer,
            environment=self.deployment_environment,
        )
        issuer_parts = urlsplit(issuer)
        if keycloak_public_origin != f"{issuer_parts.scheme}://{issuer_parts.netloc}":
            raise ValueError("ai_box_keycloak_public_origin must match keycloak_issuer")

        derived_jwks_url = f"{issuer}{_JWKS_SUFFIX}"
        allowed_jwks_urls = {derived_jwks_url}
        if self.deployment_environment in {"TEST", "DEVELOPMENT"}:
            allowed_jwks_urls.add(_COMPOSE_KEYCLOAK_JWKS_URL)
        if (
            not isinstance(self.keycloak_jwks_url, str)
            or not self.keycloak_jwks_url.isascii()
            or not self.keycloak_jwks_url
            or len(self.keycloak_jwks_url.encode("ascii")) > 512
            or any(
                byte < 0x21 or byte > 0x7E
                for byte in self.keycloak_jwks_url.encode("ascii")
            )
            or "\\" in self.keycloak_jwks_url
            or self.keycloak_jwks_url not in allowed_jwks_urls
        ):
            raise ValueError("keycloak_jwks_url is not an approved authentication authority")

        if self.ai_box_line_handoff_enabled not in {"true", "false"}:
            raise ValueError("ai_box_line_handoff_enabled must be exact lowercase true or false")
        if self.ai_box_line_account_link_issuer_mode not in {"V1", "V2", "V3", "DRAIN"}:
            raise ValueError(
                "ai_box_line_account_link_issuer_mode must be V1, V2, V3, or DRAIN"
            )
        v2_key_version = self.ai_box_line_handoff_v2_key_version
        v2_generation = self.ai_box_line_handoff_v2_recovery_generation
        if (v2_key_version is None) != (v2_generation is None):
            raise ValueError("V2 handoff key version and recovery generation are a pair")
        if self.ai_box_line_account_link_issuer_mode in {"V2", "V3", "DRAIN"} and (
            v2_key_version is None
        ):
            raise ValueError("V2, V3, and DRAIN issuer modes require the pinned V2 key pair")
        if v2_key_version is not None:
            if _KEY_VERSION_PATTERN.fullmatch(v2_key_version) is None:
                raise ValueError("ai_box_line_handoff_v2_key_version is invalid")
            _parse_canonical_decimal(
                v2_generation or "",
                minimum=1,
                maximum=9223372036854775807,
                field="ai_box_line_handoff_v2_recovery_generation",
            )
        if self.deployment_mode in _DEDICATED_MODES:
            if any(
                value is None
                for value in (
                    self.ai_box_line_handoff_key_policy_json,
                    self.ai_box_line_handoff_recovery_not_before,
                    self.ai_box_line_handoff_config_generation,
                )
            ):
                raise ValueError("Dedicated handoff security bundle is incomplete")
            _parse_handoff_key_policy(self.ai_box_line_handoff_key_policy_json or "")
            _parse_canonical_decimal(
                self.ai_box_line_handoff_recovery_not_before or "",
                minimum=0,
                maximum=253402300739,
                field="ai_box_line_handoff_recovery_not_before",
            )
            _parse_canonical_decimal(
                self.ai_box_line_handoff_config_generation or "",
                minimum=1,
                maximum=9223372036854775807,
                field="ai_box_line_handoff_config_generation",
            )
            if (
                self.deployment_environment == "PRODUCTION"
                and self.ai_box_line_handoff_enabled != "false"
            ):
                raise ValueError("Production handoff must remain disabled before live activation")

        # TEST/local automation may intentionally use short fixture values. A
        # customer Production deployment must not start with a trivially
        # guessable one-time bootstrap credential.
        if self.deployment_environment == "PRODUCTION":
            token = self.bootstrap_token.get_secret_value()
            if len(token) < 32:
                raise ValueError("bootstrap_token must be at least 32 characters in PRODUCTION")
        return self

    @property
    def line_handoff_enabled(self) -> bool:
        return self.ai_box_line_handoff_enabled == "true"

    @property
    def line_handoff_key_policy(self) -> dict[str, int | None] | None:
        if self.ai_box_line_handoff_key_policy_json is None:
            return None
        return _parse_handoff_key_policy(self.ai_box_line_handoff_key_policy_json)

    @property
    def line_handoff_recovery_not_before(self) -> int | None:
        if self.ai_box_line_handoff_recovery_not_before is None:
            return None
        return _parse_canonical_decimal(
            self.ai_box_line_handoff_recovery_not_before,
            minimum=0,
            maximum=253402300739,
            field="ai_box_line_handoff_recovery_not_before",
        )

    @property
    def line_handoff_config_generation(self) -> int | None:
        if self.ai_box_line_handoff_config_generation is None:
            return None
        return _parse_canonical_decimal(
            self.ai_box_line_handoff_config_generation,
            minimum=1,
            maximum=9223372036854775807,
            field="ai_box_line_handoff_config_generation",
        )

    @property
    def line_account_link_issuer_mode(self) -> str:
        return self.ai_box_line_account_link_issuer_mode

    @property
    def line_handoff_v2_key_version(self) -> str | None:
        return self.ai_box_line_handoff_v2_key_version

    @property
    def line_handoff_v2_recovery_generation(self) -> int | None:
        if self.ai_box_line_handoff_v2_recovery_generation is None:
            return None
        return _parse_canonical_decimal(
            self.ai_box_line_handoff_v2_recovery_generation,
            minimum=1,
            maximum=9223372036854775807,
            field="ai_box_line_handoff_v2_recovery_generation",
        )

    @property
    def database_url(self) -> URL:
        return URL.create(
            drivername="postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )


class RuntimeIngestionWorkerSettings(BaseSettings):
    """Least-secret settings surface for the background ingestion process."""

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        populate_by_name=True,
    )

    postgres_host: str = "postgres"
    postgres_port: int = 5432
    postgres_db: str = "aibox"
    postgres_user: str = "aibox"
    postgres_password: SecretStr

    app_version: str = "0.1.0"
    deployment_mode: DeploymentMode = "CUSTOMER_OWNED_CLOUD_PRIVATE"
    source_commit_sha: StrictStr | None = Field(
        default=None,
        validation_alias="AI_BOX_SOURCE_COMMIT_SHA",
    )

    dify_internal_url: str = "http://api:5001"
    original_filestore_root: Path = Path("/var/lib/aibox/originals")
    runtime_ingestion_scratch_root: Path = Path("/var/lib/aibox/scratch")
    normalizer_artifact_manifest: Path = Path(
        "/opt/aibox-normalizer/normalizer-artifacts.json"
    )
    normalizer_tokenizer_root: Path = Path("/opt/aibox-normalizer/tokenizer")
    docling_artifacts_root: Path = Path("/opt/aibox-normalizer/docling")
    normalizer_ocr_enabled: bool = False
    normalizer_max_tokens: int = Field(default=512, gt=0)
    normalizer_num_threads: int = Field(default=2, gt=0)

    @field_validator("postgres_password")
    @classmethod
    def reject_placeholder_password(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value().strip()
        if not raw or raw.startswith("replace-with-") or raw == "changeme":
            raise ValueError("secret is missing or still a placeholder")
        return SecretStr(raw)

    @field_validator("source_commit_sha")
    @classmethod
    def require_canonical_source_commit_sha(cls, value: str | None) -> str | None:
        return _require_canonical_source_commit_sha(value)

    @field_validator(
        "original_filestore_root",
        "runtime_ingestion_scratch_root",
        "normalizer_artifact_manifest",
        "normalizer_tokenizer_root",
        "docling_artifacts_root",
    )
    @classmethod
    def require_absolute_runtime_path(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("runtime paths must be absolute")
        return value

    @property
    def database_url(self) -> URL:
        return URL.create(
            drivername="postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )


class DocumentCleanupWorkerSettings(BaseSettings):
    """Least-secret settings surface for authoritative document cleanup."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    postgres_host: str = "postgres"
    postgres_port: int = 5432
    postgres_db: str = "aibox"
    postgres_user: str = "aibox"
    postgres_password: SecretStr

    dify_internal_url: str = "http://api:5001"
    original_filestore_root: Path = Path("/var/lib/aibox/originals")

    @field_validator("postgres_password")
    @classmethod
    def reject_placeholder_password(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value().strip()
        if not raw or raw.startswith("replace-with-") or raw == "changeme":
            raise ValueError("secret is missing or still a placeholder")
        return SecretStr(raw)

    @field_validator("original_filestore_root")
    @classmethod
    def require_absolute_original_root(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("original_filestore_root must be absolute")
        return value

    @property
    def database_url(self) -> URL:
        return URL.create(
            drivername="postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )


class ModelProviderAdminWorkerSettings(BaseSettings):
    """Least-secret settings for the narrow Dify provider administration worker."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    postgres_host: str = "postgres"
    postgres_port: int = 5432
    postgres_db: str = "aibox"
    postgres_user: str = "aibox"
    postgres_password: SecretStr

    secretstore_master_key: SecretStr
    secretstore_key_version: str = "v1"
    secretstore_previous_keys_json: SecretStr = SecretStr("{}")
    dify_internal_url: str = "http://api:5001"
    dify_runtime_admin_password: SecretStr

    @field_validator(
        "postgres_password",
        "secretstore_master_key",
        "dify_runtime_admin_password",
    )
    @classmethod
    def reject_placeholder_worker_secret(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value().strip()
        if not raw or raw.startswith("replace-with-") or raw == "changeme":
            raise ValueError("secret is missing or still a placeholder")
        return SecretStr(raw)

    @property
    def database_url(self) -> URL:
        return URL.create(
            drivername="postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()


@lru_cache
def get_runtime_ingestion_worker_settings() -> RuntimeIngestionWorkerSettings:
    return RuntimeIngestionWorkerSettings()


@lru_cache
def get_document_cleanup_worker_settings() -> DocumentCleanupWorkerSettings:
    return DocumentCleanupWorkerSettings()


@lru_cache
def get_model_provider_admin_worker_settings() -> ModelProviderAdminWorkerSettings:
    return ModelProviderAdminWorkerSettings()
