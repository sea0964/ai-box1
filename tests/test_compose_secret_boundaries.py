from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_PATH = ROOT / "deploy" / "cloud-private" / "compose.dev.yaml"
PREPROD_COMPOSE_PATH = ROOT / "deploy" / "cloud-private" / "compose.preprod.yaml"
LINE_PUBLIC_COMPOSE_PATH = ROOT / "deploy" / "cloud-private" / "compose.line-public.yaml"
LINE_PUBLIC_CADDY_PATH = ROOT / "deploy" / "cloud-private" / "Caddyfile.line-public"
DEV_STACK_PATH = ROOT / "scripts" / "dev-stack.sh"
GATEWAY_DOCKERFILE_PATH = ROOT / "gateway" / "Dockerfile"
WORKER_DOCKERFILE_PATH = ROOT / "gateway" / "Dockerfile.worker"
SERVICE_ORDER = [
    "postgres",
    "keycloak",
    "queue-init",
    "aibox-api",
    "normalizer-artifacts-init",
    "worker",
    "cleanup-worker",
    "model-provider-admin-worker",
    "web",
    "caddy",
]
SENSITIVE_API_ONLY = {
    "POSTGRES_PASSWORD",
    "BOOTSTRAP_TOKEN",
    "SECRETSTORE_MASTER_KEY",
    "SECRETSTORE_PREVIOUS_KEYS_JSON",
}


def service_block(name: str) -> str:
    text = COMPOSE_PATH.read_text(encoding="utf-8")
    start_marker = f"  {name}:\n"
    start = text.index(start_marker)
    index = SERVICE_ORDER.index(name)
    if index + 1 < len(SERVICE_ORDER):
        end = text.index(f"  {SERVICE_ORDER[index + 1]}:\n", start + len(start_marker))
    else:
        end = text.index("\nnetworks:\n", start)
    return text[start:end]


def test_development_compose_does_not_inject_full_env_file_into_services() -> None:
    text = COMPOSE_PATH.read_text(encoding="utf-8")
    assert "env_file:" not in text


def test_web_does_not_receive_api_secrets() -> None:
    web = service_block("web")

    assert "VITE_OIDC_AUTHORITY" in web
    assert "VITE_OIDC_CLIENT_ID" in web
    for secret_name in SENSITIVE_API_ONLY | {"KC_BOOTSTRAP_ADMIN_PASSWORD"}:
        assert secret_name not in web


def test_ingestion_worker_reuses_postgres_without_a_second_broker() -> None:
    text = COMPOSE_PATH.read_text(encoding="utf-8")
    assert "  queue-init:\n" in text
    assert "  worker:\n" in text
    assert "  cleanup-worker:\n" in text
    assert "  model-provider-admin-worker:\n" in text
    assert "  valkey:\n" not in text
    assert "CACHE_BROKER_URL" not in text


def test_keycloak_and_postgres_receive_only_their_own_credentials() -> None:
    keycloak = service_block("keycloak")
    postgres = service_block("postgres")

    assert "KC_BOOTSTRAP_ADMIN_PASSWORD" in keycloak
    assert "POSTGRES_PASSWORD" in postgres
    for secret_name in SENSITIVE_API_ONLY:
        if secret_name != "POSTGRES_PASSWORD":
            assert secret_name not in postgres
        assert secret_name not in keycloak


def test_api_does_not_receive_keycloak_admin_or_browser_only_values() -> None:
    api = service_block("aibox-api")
    assert SENSITIVE_API_ONLY <= {
        line.strip().split(":", 1)[0]
        for line in api.splitlines()
        if ":" in line
    }
    assert "KC_BOOTSTRAP_ADMIN_PASSWORD" not in api
    assert "DIFY_SMOKE_ADMIN_PASSWORD" not in api
    assert "VITE_OIDC_AUTHORITY" not in api
    assert "VITE_OIDC_CLIENT_ID" not in api


def test_handoff_authority_settings_are_explicitly_wired_to_the_right_services() -> None:
    api = service_block("aibox-api")
    web = service_block("web")
    caddy = service_block("caddy")

    for required in [
        "AI_BOX_PUBLIC_ORIGIN",
        "AI_BOX_KEYCLOAK_PUBLIC_ORIGIN",
        "AI_BOX_LINE_HANDOFF_ENABLED",
        "AI_BOX_LINE_HANDOFF_KEY_POLICY_JSON",
        "AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE",
        "AI_BOX_LINE_HANDOFF_CONFIG_GENERATION",
    ]:
        assert f"{required}: ${{{required}:?" in api

    assert "AI_BOX_PUBLIC_ORIGIN" in caddy
    assert "AI_BOX_KEYCLOAK_PUBLIC_ORIGIN" in caddy
    assert "VITE_AI_BOX_PUBLIC_ORIGIN" in web
    assert "VITE_OIDC_AUTHORITY" in web
    assert (
        "VITE_OIDC_AUTHORITY: ${KEYCLOAK_ISSUER:-http://localhost:8081/realms/aibox}"
        in web
    )
    assert "VITE_OIDC_AUTHORITY: ${VITE_OIDC_AUTHORITY" not in web

    for private_setting in [
        "AI_BOX_LINE_HANDOFF_KEY_POLICY_JSON",
        "AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE",
        "AI_BOX_LINE_HANDOFF_CONFIG_GENERATION",
    ]:
        assert private_setting not in web
        assert private_setting not in caddy


def test_queue_init_and_worker_receive_only_required_secret_classes() -> None:
    queue_init = service_block("queue-init")
    worker = service_block("worker")
    cleanup_worker = service_block("cleanup-worker")
    model_provider_admin_worker = service_block("model-provider-admin-worker")

    assert "POSTGRES_PASSWORD" in queue_init
    assert "SECRETSTORE_MASTER_KEY" not in queue_init
    assert "BOOTSTRAP_TOKEN" not in queue_init
    assert "KC_BOOTSTRAP_ADMIN_PASSWORD" not in queue_init

    for required in [
        "APP_VERSION",
        "DEPLOYMENT_MODE",
        "AI_BOX_SOURCE_COMMIT_SHA",
        "POSTGRES_PASSWORD",
        "SECRETSTORE_MASTER_KEY",
        "SECRETSTORE_PREVIOUS_KEYS_JSON",
    ]:
        assert required in worker
    for forbidden in [
        "BOOTSTRAP_TOKEN",
        "KC_BOOTSTRAP_ADMIN_PASSWORD",
        "VITE_OIDC_AUTHORITY",
        "VITE_OIDC_CLIENT_ID",
    ]:
        assert forbidden not in worker

    for required in [
        "POSTGRES_PASSWORD",
        "SECRETSTORE_MASTER_KEY",
        "SECRETSTORE_PREVIOUS_KEYS_JSON",
    ]:
        assert required in cleanup_worker
    for forbidden in [
        "BOOTSTRAP_TOKEN",
        "KC_BOOTSTRAP_ADMIN_PASSWORD",
        "VITE_OIDC_AUTHORITY",
        "VITE_OIDC_CLIENT_ID",
        "NORMALIZER_ARTIFACT_MANIFEST",
        "RUNTIME_INGESTION_SCRATCH_ROOT",
    ]:
        assert forbidden not in cleanup_worker

    for required in [
        "POSTGRES_PASSWORD",
        "SECRETSTORE_MASTER_KEY",
        "SECRETSTORE_PREVIOUS_KEYS_JSON",
        "DIFY_RUNTIME_ADMIN_PASSWORD",
    ]:
        assert required in model_provider_admin_worker
    for forbidden in [
        "BOOTSTRAP_TOKEN",
        "KC_BOOTSTRAP_ADMIN_PASSWORD",
        "VITE_OIDC_AUTHORITY",
        "VITE_OIDC_CLIENT_ID",
        "NORMALIZER_ARTIFACT_MANIFEST",
        "RUNTIME_INGESTION_SCRATCH_ROOT",
        "ORIGINAL_FILESTORE_ROOT",
    ]:
        assert forbidden not in model_provider_admin_worker

    for service_name in [
        "postgres",
        "keycloak",
        "queue-init",
        "aibox-api",
        "normalizer-artifacts-init",
        "worker",
        "cleanup-worker",
        "web",
        "caddy",
    ]:
        assert "DIFY_RUNTIME_ADMIN_PASSWORD" not in service_block(service_name)


def test_networks_segment_browser_identity_data_and_dify_trust_boundaries() -> None:
    postgres = service_block("postgres")
    keycloak = service_block("keycloak")
    api = service_block("aibox-api")
    web = service_block("web")
    caddy = service_block("caddy")
    worker = service_block("worker")
    cleanup_worker = service_block("cleanup-worker")
    model_provider_admin_worker = service_block("model-provider-admin-worker")
    queue_init = service_block("queue-init")

    assert "      - data\n" in postgres
    assert "      - identity\n" in keycloak
    assert "      - frontend\n" in web
    assert "      - frontend\n" in caddy

    for required in ["frontend", "data", "identity", "dify"]:
        assert f"      - {required}\n" in api

    assert "      - data\n" in worker
    assert "      - dify\n" in worker
    assert "      - frontend\n" not in worker
    assert "      - identity\n" not in worker
    assert "      - data\n" in cleanup_worker
    assert "      - dify\n" in cleanup_worker
    assert "      - frontend\n" not in cleanup_worker
    assert "      - identity\n" not in cleanup_worker
    assert "      - data\n" in model_provider_admin_worker
    assert "      - dify\n" in model_provider_admin_worker
    assert "      - frontend\n" not in model_provider_admin_worker
    assert "      - identity\n" not in model_provider_admin_worker
    assert "      - data\n" in queue_init
    assert "      - frontend\n" not in queue_init
    assert "      - identity\n" not in queue_init
    assert "      - dify\n" not in queue_init

    for isolated_block in [postgres]:
        assert "      - frontend\n" not in isolated_block
        assert "      - identity\n" not in isolated_block
        assert "      - dify\n" not in isolated_block

    assert "      - data\n" not in web
    assert "      - identity\n" not in web
    assert "      - dify\n" not in web
    assert "      - data\n" not in caddy
    assert "      - dify\n" not in caddy
    assert "      - data\n" not in keycloak
    assert "      - dify\n" not in keycloak

    text = COMPOSE_PATH.read_text(encoding="utf-8")
    assert "  data:\n    internal: true\n" in text


def test_preprod_api_can_reach_keycloak_without_exposing_postgres_to_host() -> None:
    compose = yaml.safe_load(PREPROD_COMPOSE_PATH.read_text(encoding="utf-8"))
    services = compose["services"]

    assert "identity" in services["aibox-api"]["networks"]
    assert "identity" in services["keycloak"]["networks"]
    assert not services["postgres"].get("ports")


def test_preprod_postgres_host_access_uses_only_installer_owned_unix_socket() -> None:
    preprod = PREPROD_COMPOSE_PATH.read_text(encoding="utf-8")
    postgres = preprod.split("  postgres:\n", 1)[1].split("\n  keycloak:\n", 1)[0]
    networks = preprod.split("\nnetworks:\n", 1)[1]

    assert "ports:" not in postgres
    assert "      - data\n" in postgres
    assert "postgres_host_access" not in preprod
    assert "  data:\n    internal: true\n" in networks
    assert (
        "${AI_BOX_POSTGRES_SOCKET_DIR:?AI_BOX_POSTGRES_SOCKET_DIR is required}"
        ":/var/run/postgresql" in postgres
    )
    assert preprod.count("${AI_BOX_POSTGRES_SOCKET_DIR:") == 1
    assert "/var/run/docker.sock" not in preprod
    for service_name in ("aibox-api", "worker", "cleanup-worker", "model-provider-admin-worker"):
        block = preprod.split(f"  {service_name}:\n", 1)[1].split("\n  ", 1)[0]
        assert "privileged:" not in block
        assert "cap_add:" not in block


def test_google_oauth_application_credentials_are_runtime_only_and_optional() -> None:
    preprod = PREPROD_COMPOSE_PATH.read_text(encoding="utf-8")
    api = preprod.split("  aibox-api:\n", 1)[1].split("\n  normalizer-artifacts-init:\n", 1)[0]
    assert (
        "GOOGLE_OAUTH_CLIENT_ID: ${GOOGLE_OAUTH_CLIENT_ID:-}"
        in api
    )
    assert (
        "GOOGLE_OAUTH_CLIENT_SECRET: ${GOOGLE_OAUTH_CLIENT_SECRET:-}"
        in api
    )
    assert len(
        [line for line in preprod.splitlines() if "GOOGLE_OAUTH_CLIENT_ID" in line]
    ) == 1
    assert len(
        [line for line in preprod.splitlines() if "GOOGLE_OAUTH_CLIENT_SECRET" in line]
    ) == 1
    assert "exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --no-access-log" in api
    assert 'AI_BOX_GATEWAY_INSTALL_TARGET: ".[google-oauth]"' in api
    assert preprod.count("AI_BOX_GATEWAY_INSTALL_TARGET") == 1

    gateway_dockerfile = GATEWAY_DOCKERFILE_PATH.read_text(encoding="utf-8")
    worker_dockerfile = WORKER_DOCKERFILE_PATH.read_text(encoding="utf-8")
    assert "ARG AI_BOX_GATEWAY_INSTALL_TARGET=." in gateway_dockerfile
    assert '"${AI_BOX_GATEWAY_INSTALL_TARGET}"' in gateway_dockerfile
    assert "'.[google-oauth]'" not in gateway_dockerfile
    assert '"--no-access-log"' in gateway_dockerfile
    assert "google-oauth" not in worker_dockerfile


def test_public_edge_exposes_only_the_bounded_google_oauth_paths() -> None:
    caddy = LINE_PUBLIC_CADDY_PATH.read_text(encoding="utf-8")
    for expected in (
        "path /api/v1/knowledge-sources/google-drive/oauth/start /api/v1/knowledge-sources/google-drive/oauth/finalize",
        "path /api/v1/integrations/google-drive/oauth/callback",
        "/google-drive/oauth/result",
        "max_size 1KiB",
    ):
        assert expected in caddy
    assert "path /api/v1/admin/knowledge-sources/google-drive" not in caddy
    assert "\n    log {" not in caddy


def test_line_public_web_receives_only_fixed_nonsecret_browser_configuration() -> None:
    public = LINE_PUBLIC_COMPOSE_PATH.read_text(encoding="utf-8")
    preprod = PREPROD_COMPOSE_PATH.read_text(encoding="utf-8")
    public_web = public.split("  line-public-web:\n", 1)[1].split(
        "\n  line-public:\n", 1
    )[0]

    assert "VITE_AI_BOX_PUBLIC_ORIGIN: https://aibox.example.com" in public_web
    assert (
        "VITE_OIDC_AUTHORITY: https://aibox.example.com/realms/aibox"
        in public_web
    )
    assert "VITE_OIDC_CLIENT_ID: ai-box-web" in public_web
    for secret_name in SENSITIVE_API_ONLY | {
        "KC_BOOTSTRAP_ADMIN_PASSWORD",
        "DIFY_SMOKE_ADMIN_PASSWORD",
        "CHANNEL_SECRET",
        "ACCESS_TOKEN",
    }:
        assert secret_name not in public

    assert "KEYCLOAK_JWKS_URL: http://keycloak:8080/realms/aibox/" in preprod
    assert "KEYCLOAK_AUDIENCE: ai-box-web" in preprod


def test_human_facing_compose_config_does_not_expand_secret_values() -> None:
    script = DEV_STACK_PATH.read_text(encoding="utf-8")
    assert "ai_box_compose config --no-interpolate" in script
    assert "ai_box_compose config\n" not in script


def test_development_env_file_is_restricted_before_secrets_are_read() -> None:
    script = DEV_STACK_PATH.read_text(encoding="utf-8")
    assert 'chmod 600 "${ROOT_DIR}/.env"' in script
    assert script.index("secure_env_file_permissions") < script.index("require_dev_secret POSTGRES_PASSWORD")


def test_api_owns_a_portable_persistent_original_file_volume() -> None:
    text = COMPOSE_PATH.read_text(encoding="utf-8")
    api = service_block("aibox-api")

    assert "ORIGINAL_FILESTORE_ROOT: ${ORIGINAL_FILESTORE_ROOT:-/var/lib/aibox/originals}" in api
    assert "MANUAL_UPLOAD_MAX_BYTES: ${MANUAL_UPLOAD_MAX_BYTES:-52428800}" in api
    assert "      - original_files:/var/lib/aibox/originals\n" in api
    worker = service_block("worker")
    assert "      - original_files:/var/lib/aibox/originals:ro\n" in worker
    cleanup_worker = service_block("cleanup-worker")
    assert "      - original_files:/var/lib/aibox/originals\n" in cleanup_worker
    assert "      - normalizer_scratch:/var/lib/aibox/scratch\n" in worker
    assert "      - normalizer_tokenizer:/opt/aibox-normalizer/tokenizer:ro\n" in worker
    assert "      - docling_artifacts:/opt/aibox-normalizer/docling:ro\n" in worker
    assert "  original_files:\n" in text
    assert text.count("original_files") == 4
    assert "  normalizer_scratch:\n" in text
    assert "  normalizer_tokenizer:\n" in text
    assert "  docling_artifacts:\n" in text

    for service_name in ["postgres", "keycloak", "queue-init", "web", "caddy"]:
        assert "original_files" not in service_block(service_name)

    assert "/Volumes/WorkData" not in text
    assert "/Users/" not in text
    assert "/var/run/docker.sock" not in text


def test_normalizer_artifacts_are_provisioned_once_then_mounted_read_only() -> None:
    text = COMPOSE_PATH.read_text(encoding="utf-8")
    init = service_block("normalizer-artifacts-init")
    worker = service_block("worker")
    api = service_block("aibox-api")

    assert "restart: \"no\"" in init
    assert "user: \"0:0\"" in init
    assert "python\n      - -m\n      - app.normalizer_artifact_provisioner" in init
    assert "normalizer_tokenizer:/opt/aibox-normalizer/tokenizer\n" in init
    assert "docling_artifacts:/opt/aibox-normalizer/docling\n" in init
    assert "normalizer_tokenizer:/opt/aibox-normalizer/tokenizer:ro\n" in worker
    assert "docling_artifacts:/opt/aibox-normalizer/docling:ro\n" in worker
    assert "normalizer-artifacts-init:\n        condition: service_completed_successfully" in worker
    assert "artifact-egress" in init
    assert "artifact-egress:\n" in text
    assert "normalizer_tokenizer" not in api
    assert "docling_artifacts" not in api
    assert text.count("normalizer_tokenizer:/opt/aibox-normalizer/tokenizer\n") == 1
    assert text.count("docling_artifacts:/opt/aibox-normalizer/docling\n") == 1


def test_gateway_image_prepares_original_root_before_switching_to_non_root_user() -> None:
    dockerfile = GATEWAY_DOCKERFILE_PATH.read_text(encoding="utf-8")
    preparation = "install -d -o aibox -g aibox -m 0750 /var/lib/aibox/originals"

    assert preparation in dockerfile
    assert dockerfile.index(preparation) < dockerfile.index("USER aibox")
    assert "useradd --create-home --uid 10001 aibox" in dockerfile


def test_worker_image_installs_exact_normalizer_profile_and_runs_non_root() -> None:
    dockerfile = WORKER_DOCKERFILE_PATH.read_text(encoding="utf-8")

    assert "constraints-normalizer.txt" in dockerfile
    assert "uv==0.11.7" in dockerfile
    assert "--torch-backend cpu" in dockerfile
    assert "--requirements pyproject.toml --extra normalizer" in dockerfile
    assert "uv pip install --system --no-deps ." in dockerfile
    assert "normalizer-artifacts.json" in dockerfile
    assert "libxcb1" in dockerfile
    assert "libgl1" in dockerfile
    assert "libglib2.0-0" in dockerfile
    assert "rm -rf /var/lib/apt/lists/*" in dockerfile
    assert "install -d -o aibox -g aibox -m 0750 /var/lib/aibox/scratch" in dockerfile
    assert dockerfile.index("install -d -o aibox") < dockerfile.index("USER aibox")
    assert "USER aibox" in dockerfile


def test_cleanup_worker_reuses_light_nonroot_gateway_image_and_dedicated_entrypoint() -> None:
    cleanup_worker = service_block("cleanup-worker")

    assert "      context: ../../gateway\n" in cleanup_worker
    assert "dockerfile: Dockerfile.worker" not in cleanup_worker
    assert "app.document_cleanup_worker:worker_factory" in cleanup_worker
    assert "--max-concurrent-tasks\n      - \"2\"" in cleanup_worker


def test_model_provider_admin_worker_is_narrow_serial_and_nonroot() -> None:
    worker = service_block("model-provider-admin-worker")

    assert "      context: ../../gateway\n" in worker
    assert "dockerfile: Dockerfile.worker" not in worker
    assert "app.model_provider_admin_worker:worker_factory" in worker
    assert "--max-concurrent-tasks\n      - \"2\"" in worker
    assert "DIFY_RUNTIME_ADMIN_PASSWORD: ${DIFY_SMOKE_ADMIN_PASSWORD:?" in worker
