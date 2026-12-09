from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import (
    DocumentCleanupWorkerSettings,
    ModelProviderAdminWorkerSettings,
    RuntimeIngestionWorkerSettings,
    Settings,
)
from app.schemas import TenantBootstrapRequest


def make_settings(**overrides) -> Settings:
    values = {
        "postgres_password": "test-only-postgres",
        "bootstrap_token": "test-only-bootstrap",
        "deployment_mode": "CUSTOMER_OWNED_CLOUD_PRIVATE",
        "deployment_environment": "TEST",
        "ai_box_public_origin": "https://box.example.test",
        "ai_box_keycloak_public_origin": "https://auth.example.test",
        "keycloak_issuer": "https://auth.example.test/realms/aibox",
        "keycloak_jwks_url": (
            "https://auth.example.test/realms/aibox/protocol/openid-connect/certs"
        ),
        "ai_box_line_handoff_enabled": "false",
        "ai_box_line_handoff_key_policy_json": '{"v1":null}',
        "ai_box_line_handoff_recovery_not_before": "0",
        "ai_box_line_handoff_config_generation": "1",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_line_account_link_issuer_mode_defaults_to_v1_without_v2_pair() -> None:
    settings = make_settings()
    assert settings.line_account_link_issuer_mode == "V1"
    assert settings.line_handoff_v2_key_version is None
    assert settings.line_handoff_v2_recovery_generation is None


def test_v1_accepts_compose_empty_v2_pair_as_unset() -> None:
    settings = make_settings(
        ai_box_line_handoff_v2_key_version="",
        ai_box_line_handoff_v2_recovery_generation="",
    )
    assert settings.line_handoff_v2_key_version is None
    assert settings.line_handoff_v2_recovery_generation is None


@pytest.mark.parametrize("mode", ["V1", "V2", "DRAIN"])
def test_line_account_link_issuer_mode_and_v2_pair_contract(mode: str) -> None:
    overrides = {"ai_box_line_account_link_issuer_mode": mode}
    if mode != "V1":
        overrides.update(
            ai_box_line_handoff_v2_key_version="v1",
            ai_box_line_handoff_v2_recovery_generation="7",
        )
    settings = make_settings(**overrides)
    assert settings.line_account_link_issuer_mode == mode
    assert settings.line_handoff_v2_key_version == (None if mode == "V1" else "v1")
    assert settings.line_handoff_v2_recovery_generation == (
        None if mode == "V1" else 7
    )


def test_v3_direct_link_issuer_requires_pinned_handoff_generation() -> None:
    settings = make_settings(
        ai_box_line_account_link_issuer_mode="V3",
        ai_box_line_handoff_v2_key_version="v1",
        ai_box_line_handoff_v2_recovery_generation="7",
    )
    assert settings.line_account_link_issuer_mode == "V3"
    assert settings.line_handoff_v2_key_version == "v1"
    assert settings.line_handoff_v2_recovery_generation == 7


@pytest.mark.parametrize("mode", ["V2", "DRAIN", "V3"])
@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"ai_box_line_handoff_v2_key_version": "v1"},
        {"ai_box_line_handoff_v2_recovery_generation": "7"},
    ],
)
def test_non_v1_issuer_modes_require_complete_pinned_v2_pair(
    mode: str,
    overrides: dict[str, str],
) -> None:
    with pytest.raises(ValidationError):
        make_settings(ai_box_line_account_link_issuer_mode=mode, **overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"ai_box_line_handoff_v2_key_version": "v1"},
        {"ai_box_line_handoff_v2_recovery_generation": "7"},
    ],
)
def test_v1_rejects_partial_v2_pair(overrides: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        make_settings(**overrides)


@pytest.mark.parametrize("mode", ["v1", "V3", "", " V2"])
def test_line_account_link_issuer_mode_is_closed(mode: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(ai_box_line_account_link_issuer_mode=mode)


def test_google_oauth_compose_empty_credentials_mean_unconfigured() -> None:
    settings = make_settings(
        google_oauth_client_id="",
        google_oauth_client_secret="",
    )
    assert settings.google_oauth_client_id is None
    assert settings.google_oauth_client_secret is None


@pytest.mark.parametrize(
    "credentials",
    [
        {"google_oauth_client_id": "", "google_oauth_client_secret": "client-secret"},
        {"google_oauth_client_id": "client-id", "google_oauth_client_secret": ""},
    ],
)
def test_google_oauth_compose_partial_credentials_remain_invalid(credentials) -> None:
    with pytest.raises(ValidationError, match="configured together"):
        make_settings(**credentials)


def test_google_oauth_application_credentials_are_paired_and_secret_typed() -> None:
    settings = make_settings(
        google_oauth_client_id="client-id.apps.googleusercontent.com",
        google_oauth_client_secret="client-secret",
    )
    assert settings.google_oauth_client_id.get_secret_value().startswith("client-id")
    assert settings.google_oauth_client_secret.get_secret_value() == "client-secret"

    with pytest.raises(ValidationError):
        make_settings(google_oauth_client_id="client-id.apps.googleusercontent.com")
    with pytest.raises(ValidationError):
        make_settings(google_oauth_client_secret="client-secret")


@pytest.mark.parametrize("value", ["", " ", "changeme", "replace-with-google-secret"])
def test_google_oauth_application_credentials_reject_placeholders(value: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(
            google_oauth_client_id=value,
            google_oauth_client_secret="client-secret",
        )


def make_worker_settings(**overrides) -> RuntimeIngestionWorkerSettings:
    values = {"postgres_password": "test-only-postgres"}
    values.update(overrides)
    return RuntimeIngestionWorkerSettings(_env_file=None, **values)


def make_cleanup_worker_settings(**overrides) -> DocumentCleanupWorkerSettings:
    values = {"postgres_password": "test-only-postgres"}
    values.update(overrides)
    return DocumentCleanupWorkerSettings(_env_file=None, **values)


def make_model_provider_admin_worker_settings(**overrides) -> ModelProviderAdminWorkerSettings:
    values = {
        "postgres_password": "test-only-postgres",
        "secretstore_master_key": "11" * 32,
        "dify_runtime_admin_password": "runtime-admin-secret",
    }
    values.update(overrides)
    return ModelProviderAdminWorkerSettings(_env_file=None, **values)


@pytest.mark.parametrize("mode", ["CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"])
def test_formal_deployment_modes_are_accepted(mode: str) -> None:
    settings = make_settings(deployment_mode=mode)
    assert settings.deployment_mode == mode


@pytest.mark.parametrize("mode", ["SAAS", "UNKNOWN"])
def test_non_current_deployment_mode_is_rejected(mode: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(deployment_mode=mode)


@pytest.mark.parametrize("length", [40, 64])
def test_source_commit_sha_accepts_only_canonical_release_identity(length: int) -> None:
    digest = "a" * length
    assert make_settings(source_commit_sha=digest).source_commit_sha == digest


@pytest.mark.parametrize("value", ["", "A" * 40, "a" * 39, "g" * 40, "a" * 41])
def test_source_commit_sha_rejects_noncanonical_values(value: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(source_commit_sha=value)


def test_ingestion_worker_owns_only_the_runtime_compliance_configuration() -> None:
    settings = make_worker_settings(
        deployment_mode="ON_SITE",
        app_version="1.2.3",
        source_commit_sha="a" * 40,
    )

    assert settings.deployment_mode == "ON_SITE"
    assert settings.app_version == "1.2.3"
    assert settings.source_commit_sha == "a" * 40
    assert not hasattr(settings, "bootstrap_token")
    assert not hasattr(settings, "ai_box_public_origin")


@pytest.mark.parametrize("value", ["", "A" * 40, "a" * 39, "g" * 40, "a" * 41])
def test_ingestion_worker_rejects_noncanonical_source_commit_sha(value: str) -> None:
    with pytest.raises(ValidationError):
        make_worker_settings(source_commit_sha=value)


def test_restore_test_result_root_must_be_absolute() -> None:
    assert make_settings(
        restore_test_result_root="/var/lib/aibox/recovery-results"
    ).restore_test_result_root == Path("/var/lib/aibox/recovery-results")
    with pytest.raises(ValidationError):
        make_settings(restore_test_result_root="relative/results")


@pytest.mark.parametrize("environment", ["TEST", "DEVELOPMENT", "PRODUCTION"])
def test_formal_deployment_environments_are_accepted(environment: str) -> None:
    token = "a" * 32 if environment == "PRODUCTION" else "test-only-bootstrap"
    assert (
        make_settings(
            deployment_environment=environment,
            bootstrap_token=token,
        ).deployment_environment
        == environment
    )


@pytest.mark.parametrize("environment", ["test", " production ", "STAGING", ""])
def test_deployment_environment_requires_exact_formal_spelling(environment: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(deployment_environment=environment)


@pytest.mark.parametrize("enabled", ["true", "false"])
@pytest.mark.parametrize("environment", ["TEST", "DEVELOPMENT"])
@pytest.mark.parametrize("mode", ["CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"])
def test_dedicated_nonproduction_handoff_matrix_accepts_explicit_enabled_values(
    mode: str,
    environment: str,
    enabled: str,
) -> None:
    settings = make_settings(
        deployment_mode=mode,
        deployment_environment=environment,
        ai_box_line_handoff_enabled=enabled,
    )

    assert settings.line_handoff_enabled is (enabled == "true")
    assert settings.line_handoff_key_policy == {"v1": None}
    assert settings.line_handoff_recovery_not_before == 0
    assert settings.line_handoff_config_generation == 1


def test_dedicated_production_handoff_is_disabled_until_live_activation_review() -> None:
    assert make_settings(
        deployment_environment="PRODUCTION",
        bootstrap_token="a" * 32,
        ai_box_line_handoff_enabled="false",
    ).line_handoff_enabled is False

    with pytest.raises(ValidationError):
        make_settings(
            deployment_environment="PRODUCTION",
            bootstrap_token="a" * 32,
            ai_box_line_handoff_enabled="true",
        )


@pytest.mark.parametrize(
    "field",
    [
        "ai_box_public_origin",
        "ai_box_keycloak_public_origin",
        "ai_box_line_handoff_enabled",
        "ai_box_line_handoff_key_policy_json",
        "ai_box_line_handoff_recovery_not_before",
        "ai_box_line_handoff_config_generation",
    ],
)
def test_dedicated_handoff_settings_are_required_without_implicit_defaults(
    field: str,
    monkeypatch,
) -> None:
    monkeypatch.delenv(field.upper(), raising=False)
    values = make_settings().model_dump()
    values["postgres_password"] = "test-only-postgres"
    values["bootstrap_token"] = "test-only-bootstrap"
    values.pop(field)

    with pytest.raises(ValidationError):
        Settings(_env_file=None, **values)


@pytest.mark.parametrize("value", [True, False, "TRUE", "False", "1", "", " false "])
def test_handoff_enabled_accepts_only_exact_lowercase_strings(value: object) -> None:
    with pytest.raises(ValidationError):
        make_settings(ai_box_line_handoff_enabled=value)


@pytest.mark.parametrize(
    "origin",
    [
        "https://box.example.test/",
        "https://BOX.example.test",
        "https://box.example.test.",
        "https://*.example.test",
        "https://user@box.example.test",
        "https://box.example.test/path",
        "https://box.example.test?query=1",
        "https://box.example.test#fragment",
        "https://box.example.test:443",
        "http://box.example.test",
        "https://192.168.001.010",
    ],
)
def test_public_origin_rejects_noncanonical_or_untrusted_values(origin: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(ai_box_public_origin=origin)


@pytest.mark.parametrize(
    "origin",
    [
        "https://[fe80::1%25en0]",
        "https://[fe80::1%en0]",
    ],
)
def test_public_origins_reject_scoped_ipv6_zone_identifiers(origin: str) -> None:
    for field in ("ai_box_public_origin", "ai_box_keycloak_public_origin"):
        with pytest.raises(ValidationError):
            make_settings(**{field: origin})


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:8080",
        "http://127.0.0.1:8080",
        "http://[::1]:8080",
        "https://box.example.test",
        "https://box.example.test:8443",
    ],
)
def test_test_environment_accepts_canonical_loopback_http_or_https(origin: str) -> None:
    assert make_settings(ai_box_public_origin=origin).ai_box_public_origin == origin


@pytest.mark.parametrize(
    "origin",
    ["http://localhost:8080", "http://127.0.0.1:8080", "http://[::1]:8080"],
)
def test_production_rejects_loopback_http_origin(origin: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(
            deployment_environment="PRODUCTION",
            bootstrap_token="a" * 32,
            ai_box_public_origin=origin,
        )


def test_keycloak_public_origin_must_match_issuer_scheme_and_authority() -> None:
    with pytest.raises(ValidationError):
        make_settings(ai_box_keycloak_public_origin="https://other.example.test")

    with pytest.raises(ValidationError):
        make_settings(keycloak_issuer="https://auth.example.test:8443/realms/aibox")


def test_line_public_same_domain_settings_keep_external_issuer_and_internal_jwks() -> None:
    settings = make_settings(
        deployment_environment="DEVELOPMENT",
        ai_box_public_origin="https://aibox.example.com",
        ai_box_keycloak_public_origin="https://aibox.example.com",
        keycloak_issuer="https://aibox.example.com/realms/aibox",
        keycloak_jwks_url=(
            "http://keycloak:8080/realms/aibox/protocol/openid-connect/certs"
        ),
    )

    assert settings.ai_box_public_origin == "https://aibox.example.com"
    assert settings.ai_box_keycloak_public_origin == "https://aibox.example.com"
    assert settings.keycloak_issuer == "https://aibox.example.com/realms/aibox"
    assert settings.keycloak_audience == "ai-box-web"
    assert settings.keycloak_jwks_url.startswith("http://keycloak:8080/")


def test_keycloak_jwks_authority_is_exact_for_production() -> None:
    with pytest.raises(ValidationError):
        make_settings(
            deployment_environment="PRODUCTION",
            bootstrap_token="a" * 32,
            keycloak_jwks_url="https://other.example.test/realms/aibox/protocol/openid-connect/certs",
        )

    with pytest.raises(ValidationError):
        make_settings(
            deployment_environment="PRODUCTION",
            bootstrap_token="a" * 32,
            keycloak_jwks_url="http://keycloak:8080/realms/aibox/protocol/openid-connect/certs",
        )


@pytest.mark.parametrize(
    "realm_path",
    [
        "realms/a\\box",
        "realms/a box",
        "realms/a\x00box",
        "realms/a\x1fbox",
        "realms/a\x7fbox",
        *[f"realms/a{character}box" for character in '<>\"{}|^`[]'],
    ],
)
def test_keycloak_issuer_and_derived_jwks_reject_non_visible_or_backslash_paths(
    realm_path: str,
) -> None:
    issuer = f"https://auth.example.test/{realm_path}"
    with pytest.raises(ValidationError):
        make_settings(
            keycloak_issuer=issuer,
            keycloak_jwks_url=f"{issuer}/protocol/openid-connect/certs",
        )


def test_keycloak_issuer_accepts_unencoded_rfc3986_pchar_segments() -> None:
    issuer = "https://auth.example.test/realms/a!$&'()*+,;=:@-._~box"
    settings = make_settings(
        keycloak_issuer=issuer,
        keycloak_jwks_url=f"{issuer}/protocol/openid-connect/certs",
    )
    assert settings.keycloak_issuer == issuer


def test_test_environment_accepts_only_derived_or_exact_compose_jwks_authority() -> None:
    compose_url = "http://keycloak:8080/realms/aibox/protocol/openid-connect/certs"
    assert make_settings(keycloak_jwks_url=compose_url).keycloak_jwks_url == compose_url

    for value in (
        "http://keycloak:8080/realms/aibox/protocol/openid-connect/certs/",
        "http://keycloak:8080/realms/aibox/%70rotocol/openid-connect/certs",
        "http://keycloak:8080/realms/aibox/protocol/openid-connect/certs?x=1",
        "https://other.example.test/realms/aibox/protocol/openid-connect/certs",
    ):
        with pytest.raises(ValidationError):
            make_settings(keycloak_jwks_url=value)


@pytest.mark.parametrize(
    "policy",
    [
        '{"v1": null}',
        '{"v2":null,"v1":null}',
        '{"v1":true}',
        '{"v1":1.0}',
        '{"v1":"1"}',
        '{"v1":253402300740}',
        '{"v1":null,"v1":1}',
        "{}",
        "{" + ",".join(f'\"v{index}\":null' for index in range(9)) + "}",
    ],
)
def test_handoff_key_policy_requires_bounded_canonical_json(policy: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(ai_box_line_handoff_key_policy_json=policy)


def test_handoff_key_policy_accepts_canonical_deadlines() -> None:
    settings = make_settings(
        ai_box_line_handoff_key_policy_json='{"old":253402300739,"v1":null}'
    )
    assert settings.line_handoff_key_policy == {
        "old": 253402300739,
        "v1": None,
    }


@pytest.mark.parametrize("value", ["00", "01", "+1", "-1", " 1", "1 ", "253402300740"])
def test_recovery_fence_requires_canonical_bounded_decimal(value: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(ai_box_line_handoff_recovery_not_before=value)


@pytest.mark.parametrize("value", ["0", "00", "01", "+1", "-1", "9223372036854775808"])
def test_config_generation_requires_positive_canonical_int64(value: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(ai_box_line_handoff_config_generation=value)


def test_bootstrap_rejects_future_reserved_saas_mode() -> None:
    with pytest.raises(ValidationError):
        TenantBootstrapRequest(
            tenant_name="SaaS Tenant",
            admin_display_name="Admin",
            deployment_mode="SAAS",
        )


def test_bootstrap_labels_are_trimmed_and_blank_values_are_rejected() -> None:
    request = TenantBootstrapRequest(
        tenant_name="  Demo Company  ",
        admin_display_name="  Demo Admin  ",
        deployment_mode="ON_SITE",
    )
    assert request.tenant_name == "Demo Company"
    assert request.admin_display_name == "Demo Admin"

    with pytest.raises(ValidationError):
        TenantBootstrapRequest(
            tenant_name="   ",
            admin_display_name="Admin",
            deployment_mode="ON_SITE",
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("postgres_password", "replace-with-a-random-password"),
        ("bootstrap_token", "replace-with-a-long-random-token"),
        ("bootstrap_token", "changeme"),
        ("postgres_password", "   "),
    ],
)
def test_application_settings_reject_placeholder_secrets(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(**{field: value})


def test_production_rejects_short_bootstrap_token_but_test_environment_allows_fixture() -> None:
    assert make_settings(bootstrap_token="short-test-token").bootstrap_token.get_secret_value() == "short-test-token"

    with pytest.raises(ValidationError):
        make_settings(
            deployment_environment="PRODUCTION",
            bootstrap_token="too-short",
        )

    strong = "a" * 32
    assert (
        make_settings(
            deployment_environment="PRODUCTION",
            bootstrap_token=strong,
        ).bootstrap_token.get_secret_value()
        == strong
    )


def test_original_filestore_settings_have_safe_defaults() -> None:
    settings = make_settings()

    assert settings.original_filestore_root == Path("/var/lib/aibox/originals")
    assert settings.manual_upload_max_bytes == 52_428_800


def test_worker_runtime_settings_have_safe_defaults() -> None:
    settings = make_worker_settings()

    assert settings.original_filestore_root == Path("/var/lib/aibox/originals")
    assert settings.runtime_ingestion_scratch_root == Path("/var/lib/aibox/scratch")
    assert settings.normalizer_artifact_manifest == Path(
        "/opt/aibox-normalizer/normalizer-artifacts.json"
    )
    assert settings.normalizer_tokenizer_root == Path(
        "/opt/aibox-normalizer/tokenizer"
    )
    assert settings.docling_artifacts_root == Path("/opt/aibox-normalizer/docling")
    assert settings.normalizer_ocr_enabled is False
    assert settings.normalizer_max_tokens == 512
    assert settings.normalizer_num_threads == 2


def test_original_filestore_root_must_be_absolute() -> None:
    with pytest.raises(ValidationError):
        make_settings(original_filestore_root="relative/originals")


@pytest.mark.parametrize(
    "field",
    [
        "runtime_ingestion_scratch_root",
        "normalizer_artifact_manifest",
        "normalizer_tokenizer_root",
        "docling_artifacts_root",
    ],
)
def test_worker_runtime_paths_must_be_absolute(field: str) -> None:
    with pytest.raises(ValidationError):
        make_worker_settings(**{field: "relative/path"})


@pytest.mark.parametrize("field", ["normalizer_max_tokens", "normalizer_num_threads"])
@pytest.mark.parametrize("value", [0, -1])
def test_worker_limits_must_be_positive(field: str, value: int) -> None:
    with pytest.raises(ValidationError):
        make_worker_settings(**{field: value})


def test_worker_settings_do_not_require_api_bootstrap_secret() -> None:
    settings = make_worker_settings()

    assert settings.postgres_password.get_secret_value() == "test-only-postgres"
    assert not hasattr(settings, "bootstrap_token")


def test_cleanup_worker_has_only_database_runtime_secret_and_original_settings() -> None:
    settings = make_cleanup_worker_settings()

    assert settings.original_filestore_root == Path("/var/lib/aibox/originals")
    assert settings.dify_internal_url == "http://api:5001"
    assert settings.postgres_password.get_secret_value() == "test-only-postgres"
    assert not hasattr(settings, "bootstrap_token")
    assert not hasattr(settings, "runtime_ingestion_scratch_root")
    assert not hasattr(settings, "normalizer_artifact_manifest")


def test_model_provider_admin_worker_has_a_narrow_secret_surface() -> None:
    settings = make_model_provider_admin_worker_settings()

    assert settings.postgres_password.get_secret_value() == "test-only-postgres"
    assert settings.dify_runtime_admin_password.get_secret_value() == "runtime-admin-secret"
    assert settings.dify_internal_url == "http://api:5001"
    for forbidden in (
        "bootstrap_token",
        "keycloak_issuer",
        "original_filestore_root",
        "line_handoff_enabled",
    ):
        assert not hasattr(settings, forbidden)


def test_cleanup_worker_original_root_must_be_absolute() -> None:
    with pytest.raises(ValidationError):
        make_cleanup_worker_settings(original_filestore_root="relative/originals")


@pytest.mark.parametrize("value", [0, -1])
def test_manual_upload_max_bytes_must_be_positive(value: int) -> None:
    with pytest.raises(ValidationError):
        make_settings(manual_upload_max_bytes=value)
