import gzip
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Iterable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
import pytest
import yaml
from app.secret_store import EnvironmentMasterKeyProvider
ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / 'deploy' / 'cloud-private' / 'compose.preprod.yaml'
SCRIPT = ROOT / 'scripts' / 'cloud-private-preprod.sh'
LINE_PUBLIC_COMPOSE = ROOT / 'deploy' / 'cloud-private' / 'compose.line-public.yaml'
LINE_PUBLIC_CADDY = ROOT / 'deploy' / 'cloud-private' / 'Caddyfile.line-public'
NAS_SMB_SYNC_SERVICE = ROOT / 'deploy' / 'cloud-private' / 'systemd' / 'aibox-nas-smb-sync-drain.service.in'
NAS_SMB_SYNC_TIMER = ROOT / 'deploy' / 'cloud-private' / 'systemd' / 'aibox-nas-smb-sync-drain.timer'
RUNTIME_ENV = ROOT / 'deploy' / 'runtime.env'
VALIDATION_WORKFLOW = ROOT / '.github' / 'workflows' / 'validation.yml'
VPS_RUNBOOK = ROOT / 'docs' / 'VPS_DEPLOYMENT_RUNBOOK.md'
COMMON_HTTP_METHODS = ('GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS', 'TRACE')
OIDC_AUTH_REDIRECT_URIS = ('https://aibox.example.com/auth/callback', 'http://localhost:8080/auth/callback', 'http://127.0.0.1:8080/auth/callback')
FORMAL_CANDIDATE_STATE_ROOT_COMMANDS = ('provision-initial-knowledge-base', 'config', 'up', 'down', 'status', 'logs', 'runtime-compatibility', 'integrated-runtime-bootstrap', 'integrated-knowledge-runtime-reconcile', 'integrated-answer-runtime-reconcile', 'product-manual-upload-smoke', 'product-manual-upload-fixture-remediate', 'product-demo-upload-runtime-rebuild', 'product-google-drive-demo', 'product-connector-runtime-reconcile', 'nas-smb-host-worker-install', 'nas-smb-host-worker-status', 'nas-smb-host-worker-disable')

def test_initial_knowledge_base_command_is_explicit_and_exact_target() -> None:
    script = read(SCRIPT)
    assert 'provision-initial-knowledge-base)' in script
    assert 'Additional command: provision-initial-knowledge-base' in script
    start = script.index('provision_initial_knowledge_base()')
    command = script[start:script.index('\n}\n', start)]
    assert 'AI_BOX_INITIAL_ADMIN_TENANT_ID' in command
    assert 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID' in command
    assert 'AI_BOX_DEMO_' not in command
    assert 'scripts/provision-initial-knowledge-base.py' in command
    up = script[script.index('\n  up)'):script.index('\n  line-public-up)')]
    assert 'provision_initial_knowledge_base' not in up

def test_local_embedding_is_an_explicit_repeatable_dify_install_option() -> None:
    runtime = read(RUNTIME_ENV)
    override = read(ROOT / 'deploy' / 'cloud-private' / 'dify.compose.override.yaml')
    dify_operator = read(ROOT / 'scripts' / 'dify-dev.sh')
    installer = read(SCRIPT)
    assert 'AI_BOX_OLLAMA_IMAGE=ollama/ollama:0.34.1@sha256:' in runtime
    assert '  embedding:\n' in override
    assert 'profiles: [aibox-embedding]' in override
    assert 'image: ${AI_BOX_OLLAMA_IMAGE:?AI_BOX_OLLAMA_IMAGE is required}' in override
    assert 'aibox_embedding_models:/root/.ollama' in override
    assert 'AI_BOX_LOCAL_EMBEDDING_ENABLED=false' in installer
    assert 'local_embedding_enabled="$(read_env_value AI_BOX_LOCAL_EMBEDDING_ENABLED)"' in installer
    assert 'if [[ "${AI_BOX_LOCAL_EMBEDDING_ENABLED}" == "true" ]]; then' in dify_operator
    assert 'compose exec -T embedding ollama show bge-m3' in dify_operator
    assert 'compose exec -T embedding ollama pull bge-m3' in dify_operator
    assert 'base_url="http://embedding:11434"' in installer

def test_local_embedding_does_not_override_upstream_db_and_vector_profiles(tmp_path: Path) -> None:
    script = read(ROOT / 'scripts' / 'dify-dev.sh')
    start = script.index('compose_with_project() {')
    compose_function = script[start:script.index('\n}\n', start) + 2]
    dify_root = tmp_path / 'pinned-dify'
    (dify_root / 'docker').mkdir(parents=True)
    harness = f'set -euo pipefail\nAI_BOX_LOCAL_EMBEDDING_ENABLED=true\nDIFY_COMPOSE_PROJECT_NAME=aibox-test-dify\nDIFY_DIR={dify_root}\nDIFY_PLUGIN_DEBUGGING_PORT=5003\nAI_BOX_OLLAMA_IMAGE=ollama/test:pinned\nDIFY_COMPOSE_OVERRIDE=/tmp/override.yaml\nruntime_matches_pin() {{ return 0; }}\ndocker() {{ printf "%s\\n" "$*"; }}\n' + compose_function + '\ncompose_with_project aibox-test-dify up -d\n'
    completed = subprocess.run(['bash', '-c', harness], capture_output=True, text=True, check=False)
    assert completed.returncode == 0, completed.stderr
    assert '--profile' not in completed.stdout
    assert 'up -d' in completed.stdout

def test_local_embedding_starts_after_base_dify_profile_services() -> None:
    script = read(ROOT / 'scripts' / 'dify-dev.sh')
    up = script[script.index('\n  up)'):script.index('\n  down)')]
    assert up.index('compose up -d\n') < up.index('compose up -d embedding') < up.index('ensure_local_embedding_model')
    assert 'compose up -d --remove-orphans' in up

@pytest.mark.parametrize('drift', (False, True))
def test_dify_up_rejects_existing_storage_mount_from_another_state_root(drift: bool) -> None:
    script = read(ROOT / 'scripts' / 'dify-dev.sh')
    start = script.index('require_existing_dify_storage_root()')
    function = script[start:script.index('\n}\n', start) + 2]
    assert 'api_websocket|/app/api/storage|volumes/app/storage' in function
    up = script[script.index('\n  up)'):script.index('\n  down)')]
    assert up.index('require_existing_dify_storage_root') < up.index('ensure_runtime')
    assert up.index('require_existing_dify_storage_root') < up.index('compose up -d')
    expected = '/var/lib/aibox/test/dify-1.17.0/docker/volumes/app/storage'
    environment = {**os.environ, 'FAKE_SOURCE': '/var/lib/other/storage' if drift else expected}
    harness = 'set -euo pipefail\nDIFY_DIR=/var/lib/aibox/test/dify-1.17.0\nDIFY_COMPOSE_PROJECT_NAME=aibox-test-dify\ndocker() {\n  if [[ "$1" == ps ]]; then\n    [[ "$*" == *"service=api"* ]] && printf \'%s\\n\' api-id\n    return 0\n  fi\n  if [[ "$1" == inspect ]]; then\n    printf \'%s\\n\' "$FAKE_SOURCE"\n    return 0\n  fi\n  return 1\n}\n' + function + '\nrequire_existing_dify_storage_root\n'
    completed = subprocess.run(['bash', '-c', harness], env=environment, capture_output=True, text=True, check=False)
    assert completed.returncode == (2 if drift else 0)
    assert ('STOP=DIFY_STATE_ROOT_DRIFT' in completed.stderr) == drift

def test_pinned_plugin_and_initial_runtime_are_bounded_installer_steps() -> None:
    script = read(SCRIPT)
    up = script[script.index('\n  up)'):script.index('\n  line-public-up)')]
    assert 'ensure_pinned_dify_plugin' in up
    assert up.index('reconcile_dify_integrated_bootstrap') < up.index('ensure_pinned_dify_plugin')
    assert 'provision_initial_knowledge_base' not in up
    assert 'reconcile_dify_knowledge_runtime' not in up
    assert 'reconcile_dify_answer_runtime' not in up
    plugin = script[script.index('ensure_pinned_dify_plugin()'):script.index('\n}\n', script.index('ensure_pinned_dify_plugin()'))]
    assert 'scripts/ensure-pinned-dify-plugin.py' in plugin
    assert 'password="$(read_env_value DIFY_SMOKE_ADMIN_PASSWORD)"' in plugin
    assert '-e DIFY_SMOKE_ADMIN_PASSWORD \\' in plugin
    assert '-e DIFY_SMOKE_ADMIN_PASSWORD="${password}"' not in plugin
    initial = script[script.index('provision_initial_knowledge_runtime()'):script.index('\n}\n', script.index('provision_initial_knowledge_runtime()'))]
    assert 'AI_BOX_INITIAL_ADMIN_TENANT_ID' in initial
    assert 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID' in initial
    assert 'AI_BOX_DEMO_' not in initial
    assert initial.index('provision_initial_knowledge_base') < initial.index('reconcile_dify_knowledge_runtime')
    assert initial.index('reconcile_dify_knowledge_runtime') < initial.index('reconcile_dify_answer_runtime')
    assert 'integrated-initial-knowledge-runtime-reconcile)' in script

def test_initial_knowledge_reconcile_prepares_embedding_before_product_write() -> None:
    script = read(SCRIPT)
    operator = script[script.index('ensure_pinned_dify_embedding()'):script.index('\n}\n', script.index('ensure_pinned_dify_embedding()'))]
    assert 'password="$(read_env_value DIFY_SMOKE_ADMIN_PASSWORD)"' in operator
    assert 'base_url="$(read_env_value AI_BOX_DIFY_EMBEDDING_BASE_URL)"' in operator
    assert '-e DIFY_SMOKE_ADMIN_PASSWORD \\' in operator
    assert '-e AI_BOX_DIFY_EMBEDDING_BASE_URL \\' in operator
    assert 'scripts/ensure-pinned-dify-embedding.py' in operator
    initial = script[script.index('provision_initial_knowledge_runtime()'):script.index('\n}\n', script.index('provision_initial_knowledge_runtime()'))]
    assert initial.index('ensure_pinned_dify_embedding') < initial.index('provision_initial_knowledge_base')

@pytest.mark.parametrize('duplicate_key', ('AI_BOX_INITIAL_ADMIN_TENANT_ID', 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID'))
def test_initial_knowledge_base_rejects_duplicate_target_before_docker(tmp_path: Path, duplicate_key: str) -> None:
    script, env_file, environment, marker = _formal_candidate_guard_fixture(tmp_path)
    (script.parent / 'provision-initial-knowledge-base.py').write_text('pass\n', encoding='utf-8')
    values = {'AI_BOX_INITIAL_ADMIN_TENANT_ID': str(uuid.UUID(int=1)), 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID': str(uuid.UUID(int=2))}
    env_file.write_text(''.join((f'{key}={value}\n' for key, value in values.items())) + f'{duplicate_key}={values[duplicate_key]}\n', encoding='utf-8')
    state_root = tmp_path / 'deployment-state'
    state_root.mkdir()
    environment['AI_BOX_PREPROD_STATE_ROOT'] = str(state_root)
    completed = subprocess.run(['bash', str(script), 'provision-initial-knowledge-base'], cwd=script.parent.parent, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 2
    assert f'Duplicate {duplicate_key} in' in completed.stderr
    assert not marker.exists()

@pytest.mark.parametrize(('problem', 'target_key', 'expected_error'), (('missing', 'AI_BOX_INITIAL_ADMIN_TENANT_ID', 'Missing AI_BOX_INITIAL_ADMIN_TENANT_ID in'), ('missing', 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID', 'Missing AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID in'), ('empty', 'AI_BOX_INITIAL_ADMIN_TENANT_ID', 'AI_BOX_INITIAL_ADMIN_TENANT_ID must be a canonical UUID'), ('empty', 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID', 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID must be a canonical UUID'), ('malformed', 'AI_BOX_INITIAL_ADMIN_TENANT_ID', 'AI_BOX_INITIAL_ADMIN_TENANT_ID must be a canonical UUID'), ('malformed', 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID', 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID must be a canonical UUID')))
def test_initial_knowledge_base_rejects_missing_or_invalid_target_before_docker(tmp_path: Path, problem: str, target_key: str, expected_error: str) -> None:
    script, env_file, environment, marker = _formal_candidate_guard_fixture(tmp_path)
    (script.parent / 'provision-initial-knowledge-base.py').write_text('pass\n', encoding='utf-8')
    values = {'AI_BOX_INITIAL_ADMIN_TENANT_ID': str(uuid.UUID(int=1)), 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID': str(uuid.UUID(int=2))}
    if problem == 'missing':
        del values[target_key]
    else:
        values[target_key] = '' if problem == 'empty' else 'not-a-uuid'
    env_file.write_text(''.join((f'{key}={value}\n' for key, value in values.items())), encoding='utf-8')
    state_root = tmp_path / 'deployment-state'
    state_root.mkdir()
    environment['AI_BOX_PREPROD_STATE_ROOT'] = str(state_root)
    completed = subprocess.run(['bash', str(script), 'provision-initial-knowledge-base'], cwd=script.parent.parent, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 2
    assert expected_error in completed.stderr
    assert not marker.exists()

def test_connector_runtime_reconcile_command_is_exact_target_and_secret_free() -> None:
    script = read(SCRIPT)
    start = script.index('run_connector_runtime_reconcile()')
    end = script.index('\n}\n', start) + 2
    command = script[start:end]
    for expected in ('AI_BOX_CONNECTOR_RUNTIME_RECONCILE_ACTION', 'AI_BOX_CONNECTOR_RUNTIME_RECONCILE_OPERATION_ID', 'AI_BOX_CONNECTOR_RUNTIME_RECONCILE_TENANT_ID', 'AI_BOX_CONNECTOR_RUNTIME_RECONCILE_DEPLOYMENT_ID', 'AI_BOX_CONNECTOR_RUNTIME_RECONCILE_KNOWLEDGE_BASE_ID', 'AI_BOX_CONNECTOR_RUNTIME_RECONCILE_SOURCE_ID', 'AI_BOX_CONNECTOR_RUNTIME_RECONCILE_SOURCE_TYPE', 'AI_BOX_CONNECTOR_RUNTIME_RECONCILE_RUNTIME_BINDING_ID', 'AI_BOX_CONNECTOR_RUNTIME_RECONCILE_RUNTIME_GENERATION_ID', 'AI_BOX_CONNECTOR_RUNTIME_RECONCILE_RUNTIME_DATASET_ID', 'AI_BOX_CONNECTOR_RUNTIME_RECONCILE_EXPECTED_FINGERPRINT', 'AI_BOX_CONNECTOR_RUNTIME_RECONCILE_AUTHORIZATION', 'python -m app.connector_runtime_reconciliation', '--runtime-base-url http://api:5001'):
        assert expected in command
    for forbidden in ('--password', '--api-key', '--credential', 'psql', 'UPDATE knowledge_', 'DELETE FROM knowledge_'):
        assert forbidden not in command

@pytest.mark.skipif(os.getenv('RUN_DOCKER_LOGGING_INTEGRATION') != '1', reason='Docker logging integration requires RUN_DOCKER_LOGGING_INTEGRATION=1')
def test_docker_none_logging_keeps_attached_stdout_without_log_path() -> None:
    if shutil.which('docker') is None:
        pytest.skip('docker is unavailable')
    container_name = f'aibox-log-none-test-{uuid.uuid4().hex}'
    marker = f'aibox-synthetic-{uuid.uuid4().hex}'
    try:
        subprocess.run(['docker', 'create', '--name', container_name, '--log-driver=none', 'busybox:latest', 'sh', '-c', f"printf '%s' '{marker}'"], check=True, capture_output=True, text=True)
        inspected = subprocess.run(['docker', 'inspect', '--format', '{{.HostConfig.LogConfig.Type}}|{{.LogPath}}', container_name], check=True, capture_output=True, text=True)
        attached = subprocess.run(['docker', 'start', '--attach', container_name], check=True, capture_output=True, text=True)
        assert inspected.stdout.strip() == 'none|'
        assert attached.stdout == marker
    finally:
        subprocess.run(['docker', 'rm', '--force', container_name], check=False, capture_output=True, text=True)

@pytest.mark.parametrize('action', ('historical-export', 'verify', 'restore'))
def test_public_preprod_rejects_private_recovery_command_before_docker(tmp_path: Path, action: str) -> None:
    script, _, environment, marker = _formal_candidate_guard_fixture(tmp_path)
    state_root = tmp_path / 'deployment-state'
    state_root.mkdir()
    environment['AI_BOX_PREPROD_STATE_ROOT'] = str(state_root)
    command = f'product-dify-dataset-service-authority-{action}'
    completed = subprocess.run(
        ['bash', str(script), command], cwd=script.parent.parent, env=environment,
        check=False, capture_output=True, text=True,
    )

    assert not marker.exists()
    assert completed.returncode == 2
    assert completed.stderr.startswith('Usage: bash scripts/cloud-private-preprod.sh ')
    assert command not in completed.stderr
    assert not completed.stdout


def _formal_candidate_guard_fixture(tmp_path: Path) -> tuple[Path, Path, dict[str, str], Path]:
    candidate = tmp_path / 'candidate'
    script = candidate / 'scripts' / 'cloud-private-preprod.sh'
    runtime_env = candidate / 'deploy' / 'runtime.env'
    script.parent.mkdir(parents=True)
    runtime_env.parent.mkdir(parents=True)
    script.write_text(read(SCRIPT), encoding='utf-8')
    script.chmod(493)
    runtime_env.write_text(read(RUNTIME_ENV), encoding='utf-8')
    (candidate / 'candidate-manifest.txt').write_text('format=aibox-candidate-bundle-v1\nbase_head=' + 'a' * 40 + '\n', encoding='utf-8')
    env_file = tmp_path / 'candidate.env'
    env_file.write_text('', encoding='utf-8')
    env_file.chmod(384)
    marker = tmp_path / 'docker-invoked'
    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    fake_docker = fake_bin / 'docker'
    fake_docker.write_text('#!/bin/sh\nprintf invoked > "${AI_BOX_TEST_DOCKER_MARKER}"\n', encoding='utf-8')
    fake_docker.chmod(493)
    environment = {'PATH': f'{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin', 'AI_BOX_PREPROD_ENV_FILE': str(env_file), 'AI_BOX_TEST_DOCKER_MARKER': str(marker)}
    return (script, env_file, environment, marker)

def read(path: Path) -> str:
    return path.read_text(encoding='utf-8')

def service_block(text: str, name: str) -> str:
    marker = f'  {name}:\n'
    start = text.index(marker)
    next_service = re.search('^  [a-zA-Z0-9_-]+:\\n', text[start + len(marker):], flags=re.MULTILINE)
    candidates = [text.find('\nnetworks:\n', start + len(marker))]
    if next_service is not None:
        candidates.append(start + len(marker) + next_service.start() - 1)
    candidates = [index for index in candidates if index >= 0]
    return text[start:min(candidates)]

def test_candidate_is_cloud_private_preproduction_and_loopback_only() -> None:
    text = read(COMPOSE)
    assert 'DEPLOYMENT_MODE: CUSTOMER_OWNED_CLOUD_PRIVATE' in text
    assert 'DEPLOYMENT_ENVIRONMENT: DEVELOPMENT' in text
    assert 'ENVIRONMENT: preproduction' in text
    assert 'DEPLOYMENT_ENVIRONMENT: PRODUCTION' not in text
    assert '127.0.0.1:${CADDY_HTTP_PORT:-8080}:80' in text
    assert '127.0.0.1:${KEYCLOAK_HTTP_PORT:-8081}:8080' in text
    assert '0.0.0.0:' not in text

def test_up_reports_ports_from_its_actual_candidate_environment() -> None:
    text = read(SCRIPT)
    assert 'echo "Candidate edge: http://127.0.0.1:$(read_env_value CADDY_HTTP_PORT)"' in text
    assert 'echo "Candidate Keycloak debug: http://127.0.0.1:$(read_env_value KEYCLOAK_HTTP_PORT)"' in text
    assert 'echo "Candidate Dify debug: http://127.0.0.1:$(read_env_value DIFY_HTTP_PORT)"' in text
    assert 'echo "Candidate edge: http://127.0.0.1:8080"' not in text

def test_data_runtime_and_admin_services_are_not_publicly_published() -> None:
    text = read(COMPOSE)
    for service in ('aibox-api', 'queue-init', 'worker', 'cleanup-worker', 'model-provider-admin-worker'):
        assert 'ports:' not in service_block(text, service)
    postgres = service_block(text, 'postgres')
    networks = text.split('\nnetworks:\n', 1)[1]
    assert 'ports:' not in postgres
    assert '      - data\n' in postgres
    assert 'postgres_host_access' not in text
    assert '  data:\n    internal: true\n' in networks
    assert '${AI_BOX_POSTGRES_SOCKET_DIR:?AI_BOX_POSTGRES_SOCKET_DIR is required}:/var/run/postgresql' in postgres
    assert text.count('${AI_BOX_POSTGRES_SOCKET_DIR:') == 1
    assert '/var/run/docker.sock' not in text
    assert 'privileged:' not in postgres
    assert 'cap_add:' not in postgres
    assert 'DIFY_INTERNAL_URL: http://api:5001' in text
    assert 'name: ${AI_BOX_DIFY_COMPOSE_PROJECT_NAME:-aibox-customer-preprod-dify}_default' in text
    assert 'operations-api' not in text
    assert 'operations-web' not in text
    assert 'openbao' not in text.lower()
    assert 'fleet-agent' not in text

def test_public_api_disables_request_target_access_logging_for_oauth_callback() -> None:
    compose = read(COMPOSE)
    api = service_block(compose, 'aibox-api')
    caddy = read(LINE_PUBLIC_CADDY)
    assert 'exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --no-access-log' in api
    assert '\n    log {' not in caddy

def test_line_public_edge_is_independent_and_has_no_secret_environment() -> None:
    compose = read(LINE_PUBLIC_COMPOSE)
    assert 'aibox-line-public' in compose
    assert '"443:443"' in compose
    assert 'Caddyfile.line-public' in compose
    assert 'line_public_caddy_data' in compose
    assert 'aibox-customer-preprod_frontend' in compose
    for forbidden in ('SECRETSTORE_MASTER_KEY', 'POSTGRES_PASSWORD', 'BOOTSTRAP_TOKEN', 'CHANNEL_SECRET', 'ACCESS_TOKEN', 'DIFY_'):
        assert forbidden not in compose

def test_line_public_same_domain_oidc_and_dedicated_web_build_are_exact() -> None:
    preprod = read(COMPOSE)
    public = read(LINE_PUBLIC_COMPOSE)
    caddy = read(LINE_PUBLIC_CADDY)
    for expected in ('AI_BOX_PUBLIC_ORIGIN: ${AI_BOX_PUBLIC_ORIGIN:?AI_BOX_PUBLIC_ORIGIN is required}', 'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN: ${AI_BOX_KEYCLOAK_PUBLIC_ORIGIN:?AI_BOX_KEYCLOAK_PUBLIC_ORIGIN is required}', 'KEYCLOAK_ISSUER: ${KEYCLOAK_ISSUER:?KEYCLOAK_ISSUER is required}', 'VITE_AI_BOX_PUBLIC_ORIGIN: ${AI_BOX_PUBLIC_ORIGIN:?AI_BOX_PUBLIC_ORIGIN is required}', 'VITE_OIDC_AUTHORITY: ${KEYCLOAK_ISSUER:?KEYCLOAK_ISSUER is required}'):
        assert expected in preprod
    assert 'aibox.example.com' not in preprod
    for expected in ('line-public-web:', 'VITE_AI_BOX_PUBLIC_ORIGIN: https://aibox.example.com', 'VITE_OIDC_AUTHORITY: https://aibox.example.com/realms/aibox', 'VITE_OIDC_CLIENT_ID: ai-box-web', 'VITE_PUBLIC_DEMO_MODE: "true"', 'aibox-customer-preprod_identity'):
        assert expected in public
    assert 'reverse_proxy line-public-web:8080' in caddy
    dockerfile = read(ROOT / 'web' / 'Dockerfile')
    for expected in ('ARG VITE_AI_BOX_PUBLIC_ORIGIN', 'ARG VITE_OIDC_AUTHORITY', 'ARG VITE_OIDC_CLIENT_ID=ai-box-web', 'ARG VITE_PUBLIC_DEMO_MODE=false', 'ENV VITE_AI_BOX_PUBLIC_ORIGIN=${VITE_AI_BOX_PUBLIC_ORIGIN}', 'ENV VITE_OIDC_AUTHORITY=${VITE_OIDC_AUTHORITY}', 'ENV VITE_OIDC_CLIENT_ID=${VITE_OIDC_CLIENT_ID}', 'ENV VITE_PUBLIC_DEMO_MODE=${VITE_PUBLIC_DEMO_MODE}'):
        assert expected in dockerfile
    for expected in ('Cache-Control "no-store"', '@line_browser_root Referrer-Policy "no-referrer"', '@line_account_link_document Referrer-Policy "same-origin"', 'X-Frame-Options "DENY"', 'X-Content-Type-Options "nosniff"', 'Cross-Origin-Opener-Policy "same-origin"', 'Content-Security-Policy', '/realms/aibox/.well-known/openid-configuration', '/realms/aibox/protocol/openid-connect/auth', '/realms/aibox/protocol/openid-connect/token', '/realms/aibox/protocol/openid-connect/userinfo', '/realms/aibox/protocol/openid-connect/certs', '/realms/aibox/login-actions/*', '/resources/*', 'reverse_proxy keycloak:8080'):
        assert expected in caddy
    assert 'path /admin' not in caddy
    assert 'path /realms/master' not in caddy
    assert '/realms/master' not in caddy

def test_line_public_userinfo_allows_browser_cors_preflight() -> None:
    caddy = read(LINE_PUBLIC_CADDY)
    assert '@oidc_userinfo_preflight {\n        method OPTIONS' in caddy
    assert 'header_regexp Origin ^http://(?:localhost|127\\.0\\.0\\.1):8080$' in caddy
    assert 'header Access-Control-Request-Method GET' in caddy
    assert '@oidc_userinfo_preflight_rejected {\n        method OPTIONS' in caddy
    assert 'handle @oidc_userinfo_preflight_rejected {\n        respond 403' in caddy
    assert '@oidc_userinfo {\n        method GET POST' in caddy

def test_line_public_edge_exactly_allowlists_reviewed_methods_and_paths() -> None:
    caddy = read(LINE_PUBLIC_CADDY)
    for expected in ('aibox.example.com', 'method POST', 'path /', '/api/v1/me', '/api/v1/tenant', '/api/v1/knowledge-bases/current', '/api/v1/chat/query', '/api/v1/knowledge-sources/google-drive/status', '/api/v1/knowledge-sources/google-drive/sync', '^/api/v1/knowledge-bases/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/documents/uploads$', '^/api/v1/conversations/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/messages$', '/api/v1/capabilities/line-account-link', '/api/v1/identity/line-link', '/api/v1/integrations/line/account-links/handoff', '/api/v1/integrations/line/account-links/confirm', '/api/v1/integrations/line/account-links/redirect', '/api/v1/admin/exports/customer-data', '/api/v1/admin/reports/usage-evidence', '/line/account-link', '/line/account-link/result', '/auth/callback', '/assets/*', 'respond 404'):
        assert expected in caddy
    assert 'handle /api/*' not in caddy
    assert '/api/v1/health' not in caddy
    assert '/api/v1/admin/model-provider' not in caddy
    assert '/api/v1/admin/knowledge-sources/google-drive' not in caddy
    assert 'reverse_proxy api:5001' not in caddy

def test_line_public_edge_only_exposes_exact_nas_admin_surface() -> None:
    caddy = read(LINE_PUBLIC_CADDY)
    assert 'path /api/v1/admin/knowledge-sources/nas-smb' in caddy
    assert 'path /api/v1/admin/knowledge-sources/nas-smb/sync' in caddy
    assert '@nas_smb_admin_config {\n        method GET POST' in caddy
    assert '@nas_smb_admin_sync {\n        method POST' in caddy
    assert 'max_size 8KiB' in caddy
    assert caddy.count('max_size 1KiB') == LINE_PUBLIC_ONE_KIB_LIMIT_COUNT
    assert 'path /api/v1/admin/*' not in caddy

def test_line_public_edge_appends_only_the_two_customer_artifact_posts() -> None:
    caddy = read(LINE_PUBLIC_CADDY)
    assert '@customer_artifact_download {\n        method POST' in caddy
    assert 'path /api/v1/admin/exports/customer-data /api/v1/admin/reports/usage-evidence' in caddy
    assert '@customer_artifact_download_oversize {\n        method POST' in caddy
    assert caddy.count('max_size 1KiB') == LINE_PUBLIC_ONE_KIB_LIMIT_COUNT
NAS_ACL_ONE_KIB_HANDLERS = ('@nasAclRead', '@nasAclActivate', '@nasAclRevoke')
LINE_PUBLIC_ONE_KIB_LIMIT_COUNT = 4 + len(NAS_ACL_ONE_KIB_HANDLERS)

def _assert_line_public_one_kib_limits(caddy: str) -> None:
    expected_handlers = (('@google_drive_sync', '@google_drive_sync_oversize'), ('@google_drive_oauth_mutation', '@google_drive_oauth_mutation_oversize'), ('@nas_smb_admin_sync', '@nas_smb_admin_sync_oversize'), ('@customer_artifact_download', '@customer_artifact_download_oversize'))
    assert caddy.count('max_size 1KiB') == len(expected_handlers) + len(NAS_ACL_ONE_KIB_HANDLERS)
    for handler in NAS_ACL_ONE_KIB_HANDLERS:
        block = caddy.split(f'handle {handler} {{', 1)[1].split('\n    }', 1)[0]
        assert 'max_size 1KiB' in block
    for handler, oversize_handler in expected_handlers:
        block = caddy.split(f'handle {handler} {{', 1)[1].split('\n    }', 1)[0]
        assert 'request_body {' in block
        assert 'max_size 1KiB' in block
        oversize_block = caddy.split(f'handle {oversize_handler} {{', 1)[1].split('\n    }', 1)[0]
        assert 'respond 413' in oversize_block

def test_nas_smb_sync_host_executor_is_bounded_root_oneshot() -> None:
    service = read(NAS_SMB_SYNC_SERVICE)
    timer = read(NAS_SMB_SYNC_TIMER)
    for expected in ('Type=oneshot', 'User=root', 'UMask=0077', 'EnvironmentFile=@NAS_HOST_EXECUTOR_ENV@', 'WorkingDirectory=@EXACT_CANDIDATE_ROOT@', '/usr/bin/unshare --mount --propagation private', 'app.nas_smb_host_executor:worker_factory', '--mode drain', 'NoNewPrivileges=true', 'PrivateTmp=true'):
        assert expected in service
    for forbidden in ('docker.sock', '--endpoint', '--share', '--username', '--password'):
        assert forbidden not in service
    assert 'OnUnitActiveSec=60s' in timer
    assert 'Persistent=false' in timer

def test_nas_smb_drain_template_is_serial_to_match_runbook_bound() -> None:
    service = read(NAS_SMB_SYNC_SERVICE)
    executor = read(ROOT / 'gateway' / 'app' / 'nas_smb_host_executor.py')
    runbook = read(VPS_RUNBOOK)
    assert '--batch-size 1 --max-concurrent-tasks 2' in service
    assert '--max-concurrent-tasks 1' not in service
    assert 'NAS_SMB_SYNC_ENTRYPOINT,\n        concurrency_limit=1,' in executor
    assert 'PgQueuer drain 會持續處理到 queue empty' in runbook
    assert 'Timer 每次只 drain 一筆' not in runbook
    assert '`batch-size=1`／`max-concurrent-tasks=2`' in runbook
    assert 'Persistent=false' in runbook

def test_preprod_script_installs_and_observes_only_reviewed_nas_units() -> None:
    script = read(SCRIPT)
    for expected in ('nas-smb-host-worker-install', 'nas-smb-host-worker-status', 'nas-smb-host-worker-disable', 'aibox-nas-smb-sync-drain.service', 'aibox-nas-smb-sync-drain.timer', 'systemctl daemon-reload', 'systemctl enable --now aibox-nas-smb-sync-drain.timer', 'systemctl status --no-pager aibox-nas-smb-sync-drain.timer'):
        assert expected in script
    start = script.index('nas_smb_host_worker_install()')
    end = script.index('\nnas_smb_host_worker_status()', start)
    install = script[start:end]
    for expected in ('verify_bundle "${ROOT_DIR}"', 'runtime_root="${runtime_parent}/${source_commit_sha}"', 'python3 -m venv "${staging_root}/venv"', 'pip==26.2.1', 'uv==0.11.7', '"${ROOT_DIR}/gateway/constraints-normalizer.txt"', 'app.normalizer_artifact_provisioner', 'install -m 0600 /dev/null "${executor_env}"', 'postgres_socket_dir="$(postgres_socket_dir)"', 'append_systemd_environment_value "${executor_env}" POSTGRES_HOST "${postgres_socket_dir}"', 'mv "${staging_root}" "${runtime_root}"', '"${runtime_root}/venv/bin/python" -m pgqueuer --schema aibox_queue verify --expect present', 'verify_reviewed_cifs_tools; verify_reviewed_cifs_tools()', 'systemctl enable --now aibox-nas-smb-sync-drain.timer'):
        assert expected in install
    assert 'source "${runtime_root}/executor.env"' not in install
    assert '"${runtime_root}/venv/bin/pgq"' not in install
    assert 'POSTGRES_HOST 127.0.0.1' not in install
    assert 'POSTGRES_HOST_PORT' not in install
    assert install.index('verify_reviewed_cifs_tools') < install.index('service_template=')
    assert install.index('verify_reviewed_cifs_tools') < install.index('systemctl enable --now aibox-nas-smb-sync-drain.timer')
    service = read(ROOT / 'deploy' / 'cloud-private' / 'systemd' / 'aibox-nas-smb-sync-drain.service.in')
    assert '@NAS_HOST_VENV@/bin/python -m pgqueuer run' in service
    assert '@NAS_HOST_VENV@/bin/pgq' not in service
    assert '--batch-size 1 --max-concurrent-tasks 2' in service
    assert '--max-concurrent-tasks 1' not in service
    assert 'RuntimeDirectory=' not in service
    assert 'RuntimeDirectoryMode=' not in service
    assert 'RuntimeDirectoryPreserve=' not in service
    assert 'ExecStartPre=@NAS_HOST_VENV@/bin/python -m app.nas_smb_host_executor mountpoint-prepare' in service
    assert 'ExecStopPost=@NAS_HOST_VENV@/bin/python -m app.nas_smb_host_executor mountpoint-cleanup' in service
    assert service.index('ExecStartPre=') < service.index('ExecStart=/usr/bin/unshare')
    environment_lines = '\n'.join((line for line in install.splitlines() if 'append_systemd_environment_value "${executor_env}"' in line))
    for required in ('POSTGRES_PASSWORD', 'SECRETSTORE_MASTER_KEY', 'SECRETSTORE_KEY_VERSION', 'SECRETSTORE_PREVIOUS_KEYS_JSON', 'DIFY_INTERNAL_URL', 'NORMALIZER_ARTIFACT_MANIFEST', 'NORMALIZER_TOKENIZER_ROOT', 'DOCLING_ARTIFACTS_ROOT'):
        assert required in environment_lines
    for forbidden in ('BOOTSTRAP_TOKEN', 'KC_BOOTSTRAP_ADMIN_PASSWORD', 'GOOGLE_OAUTH_CLIENT_SECRET', 'LINE_CHANNEL_ACCESS_TOKEN', 'DIFY_SMOKE_ADMIN_PASSWORD'):
        assert forbidden not in environment_lines

def test_preprod_script_provisions_postgres_socket_without_tcp_fallback() -> None:
    script = read(SCRIPT)
    assert 'printf \'%s\\n\' "${STATE_ROOT}/postgres-socket"' in script
    assert 'AI_BOX_POSTGRES_SOCKET_DIR="$(postgres_socket_dir)" \\\n  AI_BOX_DIFY_COMPOSE_PROJECT_NAME=' in script
    assert 'docker compose --env-file' in script
    assert 'install -d -m 0770 "${socket_dir}"' in script
    assert 'chown "${postgres_uid}:${postgres_gid}" "${socket_dir}"' in script
    assert 'ensure_postgres_socket_dir' in script
    assert 'POSTGRES_HOST_PORT=15432' not in script

def test_line_public_demo_post_bodies_have_edge_limits() -> None:
    caddy = read(LINE_PUBLIC_CADDY)
    assert caddy.count('max_size 51MiB') == 2
    assert caddy.count('max_size 64KiB') == 1
    _assert_line_public_one_kib_limits(caddy)
    for matcher in ('handle @demo_document_create_oversize', 'handle @demo_document_version_create_oversize', 'handle @demo_query_oversize', 'handle @google_drive_sync_oversize', 'handle @nas_smb_admin_sync_oversize'):
        block = caddy.split(f'{matcher} {{', 1)[1].split('\n    }', 1)[0]
        assert 'respond 413' in block
    for matcher in ('handle @demo_document_create', 'handle @demo_document_version_create', 'handle @demo_query'):
        block = caddy.split(f'{matcher} {{', 1)[1].split('\n    }', 1)[0]
        assert 'request_body {' in block
        assert 'reverse_proxy aibox-api:8000' in block

@pytest.mark.parametrize('handler', ['@google_drive_sync', '@google_drive_oauth_mutation', '@nas_smb_admin_sync', '@customer_artifact_download'])
@pytest.mark.parametrize('replacement', ['max_size 2KiB', ''])
def test_line_public_one_kib_limit_contract_rejects_missing_or_relaxed_limit(handler: str, replacement: str) -> None:
    caddy = read(LINE_PUBLIC_CADDY)
    handler_start = caddy.index(f'handle {handler} {{')
    limit_start = caddy.index('max_size 1KiB', handler_start)
    mutated = caddy[:limit_start] + replacement + caddy[limit_start + len('max_size 1KiB'):]
    with pytest.raises(AssertionError):
        _assert_line_public_one_kib_limits(mutated)

def test_public_demo_runbook_distinguishes_declared_and_streamed_body_limits() -> None:
    runbook = read(VPS_RUNBOOK)
    assert '已知 Content-Length 超限會由 edge 在開啟 API upstream 前回 413' in runbook
    assert 'unknown-length／chunked body' in runbook
    assert '最多只向 upstream 傳遞設定上限內的 partial body' in runbook
    assert '超限請求須在Gateway前回413' not in runbook

def test_same_sha_validation_unconditionally_runs_caddy_black_box() -> None:
    backend_job = yaml.safe_load(read(VALIDATION_WORKFLOW))['jobs']['backend-and-database']
    assert backend_job['env']['RUN_CADDY_INTEGRATION'] == '1'
    step, = [item for item in backend_job['steps']
             if item.get('name') == 'Run backend and PostgreSQL invariant tests']
    assert step['working-directory'] == 'gateway'
    assert step.get('env', {}).get('RUN_CADDY_INTEGRATION', '1') == '1'
    argv = shlex.split(step['run'])
    assert argv[0] == 'pytest' and argv[-1] == '../tests'
    assert all(argument in {'-q', '-ra', '--rootdir=..'} or argument.startswith('--junitxml=')
               for argument in argv[1:-1])
    for job_part in (backend_job, step):
        assert 'if' not in job_part
        assert 'continue-on-error' not in job_part

def test_preprod_script_has_bounded_line_public_up_and_probe_only() -> None:
    script = read(SCRIPT)
    assert 'LINE_PUBLIC_COMPOSE_FILE="${ROOT_DIR}/deploy/cloud-private/compose.line-public.yaml"' in script
    assert 'AI_BOX_LINE_PUBLIC_PROJECT_NAME="aibox-line-public"' in script
    assert 'line-public-up)' in script
    assert 'line-public-probe)' in script
    assert 'line-live-activation-preflight)' in script
    assert 'Access-Control-Request-Method: GET' in script
    assert 'Access-Control-Request-Headers: authorization' in script
    assert 'positive.get("access-control-allow-origin")' in script
    assert 'header_tokens(positive, "access-control-allow-methods")' in script
    assert 'header_tokens(positive, "access-control-allow-headers")' in script
    assert '"https://evil.invalid"' in script
    assert 'in {"*", "https://evil.invalid"}' in script
    assert 'LINE public internal Web userinfo CORS preflight failed' in script
    assert 'require_line_public_dependencies' in script
    assert 'require_line_public_origin_configuration' in script
    assert 'AI_BOX_PUBLIC_ORIGIN|https://aibox.example.com' in script
    assert 'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN|https://aibox.example.com' in script
    assert 'KEYCLOAK_ISSUER|https://aibox.example.com/realms/aibox' in script
    assert 'LINE public edge requires the existing API and Identity services' in script
    assert 'line_public_compose up --build -d' in script
    assert '"https://aibox.example.com${path}"' in script
    assert '"GET" "/api/v1/capabilities/line-account-link"' in script
    assert '{"status": "HANDOFF_PRIMITIVE_READY"}' in script
    assert 'require_line_binding_metadata_ready' in script
    assert 'require_service_running_without_restart candidate aibox-api' in script
    for expected in ('"GET" "/realms/aibox/.well-known/openid-configuration"', '"https://aibox.example.com/realms/aibox"', '"https://aibox.example.com/realms/aibox/protocol/openid-connect/auth"', '"https://aibox.example.com/realms/aibox/protocol/openid-connect/token"', '"https://aibox.example.com/realms/aibox/protocol/openid-connect/userinfo"', '"https://aibox.example.com/realms/aibox/protocol/openid-connect/certs"', '"S256"', 'client_id=ai-box-web', 'code_challenge_method=S256', '/realms/aibox/login-actions/', '/resources/'):
        assert expected in script
    for expected in ('line_public_expect_html_root', 'line_public_expect_404 "GET" "/api/v1/health"', 'line_public_expect_404 "GET" "/api/v1/anything"', 'line_public_expect_404 "GET" "/api/v1/admin/line-channel"', 'line_public_expect_404 "GET" "/api/v1/admin/model-provider"', 'line_public_expect_404 "POST" "/api/v1/admin/model-provider/validate"', 'line_public_expect_404 "GET" "/api/v1/runtime/health"', 'line_public_expect_404 "POST" "/api/v1/bootstrap/tenant"', 'line_public_expect_404 "POST" "/api/v1/identity/tenant-admin-enrollment/claim"', 'line_public_expect_404 "GET" "/dify"', 'line_public_expect_404 "GET" "/fleet"', 'line_public_expect_404 "GET" "/operations"', 'line_public_expect_404 "GET" "/api/v1/integrations/line/00000000-0000-0000-0000-000000000000/webhook"', 'line_public_expect_404 "POST" "/api/v1/capabilities/line-account-link"', 'line_public_expect_404 "PUT" "/api/v1/integrations/line/account-links/handoff"', 'line_public_expect_404 "GET" "/api/v1/integrations/line/account-links/confirm"', 'line_public_expect_404 "GET" "/api/v1/integrations/line/account-links/redirect"', 'line_public_expect_404 "POST" "/line/account-link"', 'line_public_expect_404 "POST" "/line/account-link/result"', 'line_public_expect_404 "POST" "/auth/callback"', 'line_public_expect_404 "POST" "/assets/probe.js"', 'line_public_expect_404 "GET" "/realms/aibox"', 'line_public_expect_404 "GET" "/realms/master/.well-known/openid-configuration"', 'line_public_expect_404 "GET" "/admin/"', 'line_public_expect_404 "GET" "/realms/aibox/account"', 'line_public_expect_auth_rejected "GET" "/api/v1/me"', 'line_public_expect_auth_rejected "GET" "/api/v1/tenant"', 'line_public_expect_auth_rejected "GET" "/api/v1/knowledge-bases/current"', 'line_public_expect_auth_rejected "POST" "/api/v1/chat/query"'):
        assert expected in script
    assert '--connect-timeout 5 --max-time 15' in script
    assert 'line-public-down)' not in script

@pytest.mark.parametrize(('key', 'invalid_value'), [('AI_BOX_PUBLIC_ORIGIN', 'http://aibox.example.com'), ('AI_BOX_PUBLIC_ORIGIN', 'https://other.example.test'), ('AI_BOX_PUBLIC_ORIGIN', 'https://aibox.example.com/'), ('AI_BOX_PUBLIC_ORIGIN', 'https://aibox.example.com:443'), ('KEYCLOAK_ISSUER', 'https://aibox.example.com/realms/aibo'), ('KEYCLOAK_PUBLIC_ORIGIN', ''), ('AI_BOX_KEYCLOAK_PUBLIC_ORIGIN', None)])
def test_line_public_up_rejects_nonexact_or_partial_public_origin_before_docker(tmp_path: Path, key: str, invalid_value: str | None) -> None:
    env_file = tmp_path / 'candidate.env'
    environment = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin', 'AI_BOX_PREPROD_ENV_FILE': str(env_file)}
    subprocess.run(['bash', str(SCRIPT), 'init-env'], cwd=ROOT, env={**environment, 'AI_BOX_PUBLIC_ORIGIN': 'https://aibox.example.com', 'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN': 'https://aibox.example.com', 'AI_BOX_INITIAL_ADMIN_EMAIL': 'admin@example.invalid'}, check=True, capture_output=True, text=True)
    values = env_file.read_text(encoding='utf-8').splitlines()
    env_file.write_text('\n'.join((f'{key}={invalid_value}' if line.startswith(f'{key}=') else line for line in values if invalid_value is not None or not line.startswith(f'{key}='))) + '\n', encoding='utf-8')
    completed = subprocess.run(['bash', str(SCRIPT), 'line-public-up'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    assert f'LINE public origin configuration {key} is invalid' in completed.stderr
    assert 'docker' not in completed.stderr.lower()

def _initialize_line_public_test_env(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    env_file = tmp_path / 'candidate.env'
    environment = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin', 'AI_BOX_PREPROD_ENV_FILE': str(env_file)}
    subprocess.run(['bash', str(SCRIPT), 'init-env'], cwd=ROOT, env={**environment, 'AI_BOX_PUBLIC_ORIGIN': 'https://aibox.example.com', 'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN': 'https://aibox.example.com', 'AI_BOX_INITIAL_ADMIN_EMAIL': 'admin@example.invalid'}, check=True, capture_output=True, text=True)
    values = env_file.read_text(encoding='utf-8')
    values = values.replace('AI_BOX_LINE_HANDOFF_ENABLED=false\n', 'AI_BOX_LINE_HANDOFF_ENABLED=true\n').replace('AI_BOX_LINE_HANDOFF_CONFIG_GENERATION=1\n', 'AI_BOX_LINE_HANDOFF_CONFIG_GENERATION=2\n')
    env_file.write_text(values, encoding='utf-8')
    return (env_file, environment)

def test_init_env_keeps_line_handoff_at_the_safe_inactive_baseline(tmp_path: Path) -> None:
    env_file = tmp_path / 'candidate.env'
    environment = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin', 'AI_BOX_PREPROD_ENV_FILE': str(env_file)}
    subprocess.run(['bash', str(SCRIPT), 'init-env'], cwd=ROOT, env={**environment, 'AI_BOX_PUBLIC_ORIGIN': 'https://aibox.example.com', 'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN': 'https://aibox.example.com', 'AI_BOX_INITIAL_ADMIN_EMAIL': 'admin@example.invalid'}, check=True, capture_output=True, text=True)
    values = dict((line.split('=', 1) for line in env_file.read_text(encoding='utf-8').splitlines()))
    assert values['AI_BOX_LINE_HANDOFF_ENABLED'] == 'false'
    assert values['AI_BOX_LINE_HANDOFF_KEY_POLICY_JSON'] == '{"v1":null}'
    assert values['AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE'] == '0'
    assert values['AI_BOX_LINE_HANDOFF_CONFIG_GENERATION'] == '1'

def test_line_public_up_rejects_duplicate_origin_key_before_docker(tmp_path: Path) -> None:
    env_file, environment = _initialize_line_public_test_env(tmp_path)
    env_file.write_text(env_file.read_text(encoding='utf-8') + 'AI_BOX_PUBLIC_ORIGIN=https://aibox.example.com\n', encoding='utf-8')
    completed = subprocess.run(['bash', str(SCRIPT), 'line-public-up'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    assert 'Duplicate AI_BOX_PUBLIC_ORIGIN in' in completed.stderr
    assert 'docker' not in completed.stderr.lower()

@pytest.mark.parametrize('shadow_value', ['https://shadow.example.test', 'https://aibox.example.com'])
def test_line_public_up_rejects_process_environment_origin_shadow_before_docker(tmp_path: Path, shadow_value: str) -> None:
    _env_file, environment = _initialize_line_public_test_env(tmp_path)
    environment['AI_BOX_PUBLIC_ORIGIN'] = shadow_value
    completed = subprocess.run(['bash', str(SCRIPT), 'line-public-up'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    assert 'Process environment shadows AI_BOX_PUBLIC_ORIGIN' in completed.stderr
    assert 'docker' not in completed.stderr.lower()

def _write_fake_line_public_docker(tmp_path: Path, *, resolved_public_origin: str='https://aibox.example.com', running_public_origin: str='https://aibox.example.com', running_keycloak_hostname: str='https://aibox.example.com', running_source_sha: str | None=None, running_handoff_enabled: str='true', running_handoff_policy: str='{"v1":null}', running_recovery_not_before: str='0', running_generation: str='2', resolved_public_demo_mode: str='true', reconcile_exit_code: int=0, ntp_synchronized: str='yes', binding_metadata_state: str='READY', capability_status: str='HANDOFF_PRIMITIVE_READY', capability_code: str='200') -> tuple[Path, Path]:
    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    log_path = tmp_path / 'docker.log'
    source_sha = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()
    running_source_sha = running_source_sha or source_sha
    docker = fake_bin / 'docker'
    docker.write_text(f"""#!/bin/sh\nprintf '%s\\n' "$*" >> '{log_path}'\ncase " $* " in\n  *" config --format json "*)\n    case " $* " in\n      *"compose.preprod.yaml"*)\n        printf '%s\\n' '{{"services":{{"aibox-api":{{"environment":{{"AI_BOX_PUBLIC_ORIGIN":"{resolved_public_origin}","AI_BOX_KEYCLOAK_PUBLIC_ORIGIN":"https://aibox.example.com","KEYCLOAK_ISSUER":"https://aibox.example.com/realms/aibox"}}}},"keycloak":{{"environment":{{"KC_HOSTNAME":"https://aibox.example.com"}}}},"web":{{"build":{{"args":{{"VITE_AI_BOX_PUBLIC_ORIGIN":"https://aibox.example.com","VITE_OIDC_AUTHORITY":"https://aibox.example.com/realms/aibox","VITE_OIDC_CLIENT_ID":"ai-box-web"}}}}}}}}}}'\n        ;;\n      *)\n        printf '%s\\n' '{{"services":{{"line-public-web":{{"build":{{"args":{{"VITE_AI_BOX_PUBLIC_ORIGIN":"https://aibox.example.com","VITE_OIDC_AUTHORITY":"https://aibox.example.com/realms/aibox","VITE_OIDC_CLIENT_ID":"ai-box-web","VITE_PUBLIC_DEMO_MODE":"{resolved_public_demo_mode}"}}}}}}}}}}'\n        ;;\n    esac\n    ;;\n  *" ps --status running --services aibox-api keycloak "*)\n    printf '%s\\n' aibox-api keycloak\n    ;;\n  *" ps -q aibox-api "*) printf '%s\\n' api-container ;;\n  *" ps -q keycloak "*) printf '%s\\n' keycloak-container ;;\n  *" ps -q line-public-web "*) printf '%s\\n' line-public-web-container ;;\n  *" ps -q line-public "*) printf '%s\\n' line-public-container ;;\n  *" exec api-container printenv AI_BOX_PUBLIC_ORIGIN "*) printf '%s\\n' '{running_public_origin}' ;;\n  *" exec api-container printenv AI_BOX_KEYCLOAK_PUBLIC_ORIGIN "*) printf '%s\\n' 'https://aibox.example.com' ;;\n  *" exec api-container printenv KEYCLOAK_ISSUER "*) printf '%s\\n' 'https://aibox.example.com/realms/aibox' ;;\n  *" exec api-container printenv AI_BOX_SOURCE_COMMIT_SHA "*) printf '%s\\n' '{running_source_sha}' ;;\n  *" exec api-container printenv AI_BOX_LINE_HANDOFF_ENABLED "*) printf '%s\\n' '{running_handoff_enabled}' ;;\n  *" exec api-container printenv AI_BOX_LINE_HANDOFF_KEY_POLICY_JSON "*) printf '%s\\n' '{running_handoff_policy}' ;;\n  *" exec api-container printenv AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE "*) printf '%s\\n' '{running_recovery_not_before}' ;;\n  *" exec api-container printenv AI_BOX_LINE_HANDOFF_CONFIG_GENERATION "*) printf '%s\\n' '{running_generation}' ;;\n  *" exec keycloak-container printenv KC_HOSTNAME "*) printf '%s\\n' '{running_keycloak_hostname}' ;;\n  *" exec -T aibox-api python -c "*) printf '%s\\n' '{binding_metadata_state}' ;;\n  *" inspect -f "*) printf '%s\\n' 'running 0' ;;\n  *" up --build -d "*) exit 0 ;;\n  *) exit 2 ;;\nesac\n""", encoding='utf-8')
    docker.chmod(493)
    python = fake_bin / 'python3'
    python.write_text(f"""#!/bin/sh\ncase "${{1:-}}" in\n  *"reconcile-keycloak-browser-client.py")\n    [ "$#" -eq 1 ] || exit 96\n    IFS= read -r admin_base_url || exit 95\n    IFS= read -r realm || exit 95\n    IFS= read -r admin_username || exit 95\n    IFS= read -r admin_password || exit 95\n    ! IFS= read -r extra || exit 95\n    [ "$admin_base_url" = "http://127.0.0.1:8081" ] || exit 94\n    [ "$realm" = "aibox" ] || exit 94\n    [ -n "$admin_username" ] || exit 94\n    [ -n "$admin_password" ] || exit 94\n    printf '%s\\n' keycloak-client-reconcile >> '{log_path}'\n    exit {reconcile_exit_code}\n    ;;\n  *) exec /usr/bin/python3 "$@" ;;\nesac\n""", encoding='utf-8')
    python.chmod(493)
    timedatectl = fake_bin / 'timedatectl'
    timedatectl.write_text(f"""#!/bin/sh\n[ "$*" = "show --property=NTPSynchronized --value" ] || exit 2\nprintf '%s\\n' {ntp_synchronized}\n""", encoding='utf-8')
    timedatectl.chmod(493)
    curl = fake_bin / 'curl'
    curl.write_text(f"""#!/bin/sh\noutput=\nwhile [ "$#" -gt 0 ]; do\n  if [ "$1" = "--output" ]; then output=$2; shift 2; else shift; fi\ndone\n[ -n "$output" ] && printf '%s' '{{"status":"{capability_status}"}}' > "$output"\nprintf '%s' '{capability_code}'\n""", encoding='utf-8')
    curl.chmod(493)
    return (fake_bin, log_path)

def test_line_public_up_rejects_stale_resolved_compose_configuration(tmp_path: Path) -> None:
    _env_file, environment = _initialize_line_public_test_env(tmp_path)
    fake_bin, log_path = _write_fake_line_public_docker(tmp_path, resolved_public_origin='http://localhost:8080')
    environment['PATH'] = f"{fake_bin}:{environment['PATH']}"
    completed = subprocess.run(['bash', str(SCRIPT), 'line-public-up'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    assert 'resolved configuration AI_BOX_PUBLIC_ORIGIN is invalid' in completed.stderr
    assert ' up --build -d ' not in f" {log_path.read_text(encoding='utf-8')} "

def test_line_public_up_rejects_non_public_demo_bundle_before_docker_up(tmp_path: Path) -> None:
    _env_file, environment = _initialize_line_public_test_env(tmp_path)
    fake_bin, log_path = _write_fake_line_public_docker(tmp_path, resolved_public_demo_mode='false')
    environment['PATH'] = f"{fake_bin}:{environment['PATH']}"
    completed = subprocess.run(['bash', str(SCRIPT), 'line-public-up'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    assert 'resolved configuration public VITE_PUBLIC_DEMO_MODE is invalid' in completed.stderr
    assert ' up --build -d ' not in f" {log_path.read_text(encoding='utf-8')} "

def test_line_public_up_rejects_stale_running_api_configuration(tmp_path: Path) -> None:
    _env_file, environment = _initialize_line_public_test_env(tmp_path)
    fake_bin, log_path = _write_fake_line_public_docker(tmp_path, running_public_origin='http://localhost:8080')
    environment['PATH'] = f"{fake_bin}:{environment['PATH']}"
    completed = subprocess.run(['bash', str(SCRIPT), 'line-public-up'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    assert 'running API configuration AI_BOX_PUBLIC_ORIGIN is stale' in completed.stderr
    assert ' up --build -d ' not in f" {log_path.read_text(encoding='utf-8')} "

def test_line_public_up_rejects_stale_running_keycloak_configuration(tmp_path: Path) -> None:
    _env_file, environment = _initialize_line_public_test_env(tmp_path)
    fake_bin, log_path = _write_fake_line_public_docker(tmp_path, running_keycloak_hostname='http://keycloak:8080')
    environment['PATH'] = f"{fake_bin}:{environment['PATH']}"
    completed = subprocess.run(['bash', str(SCRIPT), 'line-public-up'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    assert 'running Identity configuration KC_HOSTNAME is stale' in completed.stderr
    assert ' up --build -d ' not in f" {log_path.read_text(encoding='utf-8')} "

def test_line_public_up_accepts_only_exact_resolved_and_running_configuration(tmp_path: Path) -> None:
    env_file, environment = _initialize_line_public_test_env(tmp_path)
    admin_secret = next((line.split('=', 1)[1] for line in env_file.read_text(encoding='utf-8').splitlines() if line.startswith('KC_BOOTSTRAP_ADMIN_PASSWORD=')))
    fake_bin, log_path = _write_fake_line_public_docker(tmp_path)
    environment['PATH'] = f"{fake_bin}:{environment['PATH']}"
    completed = subprocess.run(['bash', str(SCRIPT), 'line-public-up'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    log = log_path.read_text(encoding='utf-8')
    assert 'config --format json' in log
    assert 'exec api-container printenv AI_BOX_PUBLIC_ORIGIN' in log
    assert 'exec keycloak-container printenv KC_HOSTNAME' in log
    assert 'up --build -d' in log
    assert log.index('keycloak-client-reconcile') < log.index('up --build -d')
    assert admin_secret not in completed.stdout + completed.stderr + log

@pytest.mark.parametrize(('capability_status', 'capability_code'), [('DISABLED_READY', '503'), ('RECOVERY_FENCED', '503'), ('KEY_CACHE_UNAVAILABLE', '503'), ('HANDOFF_PRIMITIVE_READY', '503')])
def test_line_live_activation_preflight_requires_exact_ready_capability(tmp_path: Path, capability_status: str, capability_code: str) -> None:
    _env_file, environment = _initialize_line_public_test_env(tmp_path)
    fake_bin, log_path = _write_fake_line_public_docker(tmp_path, capability_status=capability_status, capability_code=capability_code)
    environment['PATH'] = f"{fake_bin}:{environment['PATH']}"
    completed = subprocess.run(['bash', str(SCRIPT), 'line-live-activation-preflight'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    assert 'capability is not HANDOFF_PRIMITIVE_READY' in completed.stderr
    assert 'up --build -d' not in log_path.read_text(encoding='utf-8')

def test_line_live_activation_preflight_rejects_inactive_baseline(tmp_path: Path) -> None:
    env_file, environment = _initialize_line_public_test_env(tmp_path)
    env_file.write_text(env_file.read_text(encoding='utf-8').replace('AI_BOX_LINE_HANDOFF_ENABLED=true\n', 'AI_BOX_LINE_HANDOFF_ENABLED=false\n'), encoding='utf-8')
    fake_bin, log_path = _write_fake_line_public_docker(tmp_path)
    environment['PATH'] = f"{fake_bin}:{environment['PATH']}"
    completed = subprocess.run(['bash', str(SCRIPT), 'line-live-activation-preflight'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    assert 'security bundle is invalid' in completed.stderr
    assert not log_path.exists() or log_path.read_text(encoding='utf-8') == ''

def test_line_live_activation_preflight_rejects_unbumped_generation(tmp_path: Path) -> None:
    env_file, environment = _initialize_line_public_test_env(tmp_path)
    env_file.write_text(env_file.read_text(encoding='utf-8').replace('AI_BOX_LINE_HANDOFF_CONFIG_GENERATION=2\n', 'AI_BOX_LINE_HANDOFF_CONFIG_GENERATION=1\n'), encoding='utf-8')
    fake_bin, log_path = _write_fake_line_public_docker(tmp_path, running_generation='1')
    environment['PATH'] = f"{fake_bin}:{environment['PATH']}"
    completed = subprocess.run(['bash', str(SCRIPT), 'line-live-activation-preflight'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    assert 'security bundle is invalid' in completed.stderr
    assert not log_path.exists() or log_path.read_text(encoding='utf-8') == ''

def test_line_live_activation_preflight_rejects_stale_running_generation(tmp_path: Path) -> None:
    _env_file, environment = _initialize_line_public_test_env(tmp_path)
    fake_bin, log_path = _write_fake_line_public_docker(tmp_path, running_generation='1')
    environment['PATH'] = f"{fake_bin}:{environment['PATH']}"
    completed = subprocess.run(['bash', str(SCRIPT), 'line-live-activation-preflight'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    assert 'AI_BOX_LINE_HANDOFF_CONFIG_GENERATION is stale' in completed.stderr
    assert 'up --build -d' not in log_path.read_text(encoding='utf-8')

def test_line_live_activation_preflight_rejects_stale_running_source_sha(tmp_path: Path) -> None:
    _env_file, environment = _initialize_line_public_test_env(tmp_path)
    fake_bin, log_path = _write_fake_line_public_docker(tmp_path, running_source_sha='0' * 40)
    environment['PATH'] = f"{fake_bin}:{environment['PATH']}"
    completed = subprocess.run(['bash', str(SCRIPT), 'line-live-activation-preflight'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    assert 'AI_BOX_SOURCE_COMMIT_SHA is stale' in completed.stderr
    assert 'up --build -d' not in log_path.read_text(encoding='utf-8')

def test_line_live_activation_preflight_rejects_unsynchronized_clock(tmp_path: Path) -> None:
    _env_file, environment = _initialize_line_public_test_env(tmp_path)
    fake_bin, log_path = _write_fake_line_public_docker(tmp_path, ntp_synchronized='no')
    environment['PATH'] = f"{fake_bin}:{environment['PATH']}"
    completed = subprocess.run(['bash', str(SCRIPT), 'line-live-activation-preflight'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    assert 'requires synchronized NTP' in completed.stderr
    assert not log_path.exists() or log_path.read_text(encoding='utf-8') == ''

def test_line_live_activation_preflight_rejects_incomplete_binding_metadata(tmp_path: Path) -> None:
    _env_file, environment = _initialize_line_public_test_env(tmp_path)
    fake_bin, log_path = _write_fake_line_public_docker(tmp_path, binding_metadata_state='NOT_READY')
    environment['PATH'] = f"{fake_bin}:{environment['PATH']}"
    completed = subprocess.run(['bash', str(SCRIPT), 'line-live-activation-preflight'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    assert 'exactly one complete ACTIVE binding' in completed.stderr
    assert 'up --build -d' not in log_path.read_text(encoding='utf-8')

def test_line_public_up_fails_closed_before_up_when_client_reconciliation_fails(tmp_path: Path) -> None:
    env_file, environment = _initialize_line_public_test_env(tmp_path)
    admin_secret = next((line.split('=', 1)[1] for line in env_file.read_text(encoding='utf-8').splitlines() if line.startswith('KC_BOOTSTRAP_ADMIN_PASSWORD=')))
    fake_bin, log_path = _write_fake_line_public_docker(tmp_path, reconcile_exit_code=1)
    environment['PATH'] = f"{fake_bin}:{environment['PATH']}"
    completed = subprocess.run(['bash', str(SCRIPT), 'line-public-up'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    log = log_path.read_text(encoding='utf-8')
    assert 'keycloak-client-reconcile' in log
    assert 'up --build -d' not in log
    assert 'KC_BOOTSTRAP_ADMIN_PASSWORD=' not in completed.stdout + completed.stderr
    assert admin_secret not in completed.stdout + completed.stderr + log

def test_line_public_up_rejects_ambiguous_admin_credential_before_reconciliation(tmp_path: Path) -> None:
    env_file, environment = _initialize_line_public_test_env(tmp_path)
    env_file.write_text(env_file.read_text(encoding='utf-8') + 'KC_BOOTSTRAP_ADMIN_USERNAME=duplicate-admin\n', encoding='utf-8')
    fake_bin, log_path = _write_fake_line_public_docker(tmp_path)
    environment['PATH'] = f"{fake_bin}:{environment['PATH']}"
    completed = subprocess.run(['bash', str(SCRIPT), 'line-public-up'], cwd=ROOT, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 1
    assert 'Keycloak reconciliation configuration KC_BOOTSTRAP_ADMIN_USERNAME is ambiguous' in completed.stderr
    log = log_path.read_text(encoding='utf-8')
    assert 'keycloak-client-reconcile' not in log
    assert 'up --build -d' not in log

class _UpstreamMarkerHandler(BaseHTTPRequestHandler):
    marker = ''
    artifact_payloads: dict[str, tuple[bytes, str, str]] = {}
    received_lengths: list[int] = []
    received_authorizations: list[str | None] = []

    def _respond(self, *, include_body: bool=True) -> None:
        length = int(self.headers.get('Content-Length', '0'))
        if length:
            self.rfile.read(length)
        elif self.headers.get('Transfer-Encoding', '').lower() == 'chunked':
            while True:
                size_line = self.rfile.readline().strip()
                if not size_line:
                    break
                chunk_size = int(size_line.split(b';', 1)[0], 16)
                if chunk_size == 0:
                    self.rfile.readline()
                    break
                length += len(self.rfile.read(chunk_size))
                self.rfile.read(2)
        self.received_lengths.append(length)
        self.received_authorizations.append(self.headers.get('Authorization'))
        artifact = self.artifact_payloads.get(urlsplit(self.path).path)
        if artifact is None:
            body = self.marker.encode('ascii')
            content_type = 'text/plain'
            filename = None
        else:
            body, content_type, filename = artifact
        self.send_response(200)
        self.send_header('X-Test-Upstream', self.marker)
        self.send_header('Content-Type', content_type)
        if filename is not None:
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if include_body:
            self.wfile.write(body)
    do_GET = _respond
    do_POST = _respond
    do_PUT = _respond
    do_DELETE = _respond
    do_OPTIONS = _respond

    def do_HEAD(self) -> None:
        self._respond(include_body=False)

    def log_message(self, *_args: object) -> None:
        return

def _replace_caddy_upstreams(value: object, *, api_port: int, web_port: int, keycloak_port: int) -> None:
    if isinstance(value, dict):
        if value.get('dial') == 'aibox-api:8000':
            value['dial'] = f'host.docker.internal:{api_port}'
        elif value.get('dial') == 'web:8080':
            value['dial'] = f'host.docker.internal:{web_port}'
        elif value.get('dial') == 'line-public-web:8080':
            value['dial'] = f'host.docker.internal:{web_port}'
        elif value.get('dial') == 'keycloak:8080':
            value['dial'] = f'host.docker.internal:{keycloak_port}'
        for child in value.values():
            _replace_caddy_upstreams(child, api_port=api_port, web_port=web_port, keycloak_port=keycloak_port)
    elif isinstance(value, list):
        for child in value:
            _replace_caddy_upstreams(child, api_port=api_port, web_port=web_port, keycloak_port=keycloak_port)

def _adapted_method_path_matchers(value: object) -> set[tuple[tuple[str, ...], str, tuple[str, ...]]]:
    matchers: set[tuple[tuple[str, ...], str, tuple[str, ...]]] = set()
    if isinstance(value, dict):
        for match_group in value.get('match', []):
            methods = tuple(sorted(match_group.get('method', [])))
            if methods and 'path' in match_group:
                matchers.add((methods, 'path', tuple(sorted(match_group['path']))))
            if methods and 'path_regexp' in match_group:
                matchers.add((methods, 'path_regexp', (match_group['path_regexp']['pattern'],)))
        for child in value.values():
            matchers.update(_adapted_method_path_matchers(child))
    elif isinstance(value, list):
        for child in value:
            matchers.update(_adapted_method_path_matchers(child))
    return matchers

def _adapted_auth_match_groups(value: object) -> list[dict[str, object]]:
    groups: list[dict[str, object]] = []
    if isinstance(value, dict):
        for match_group in value.get('match', []):
            if match_group.get('method') == ['GET'] and match_group.get('path') == ['/realms/aibox/protocol/openid-connect/auth']:
                groups.append(match_group)
        for child in value.values():
            groups.extend(_adapted_auth_match_groups(child))
    elif isinstance(value, list):
        for child in value:
            groups.extend(_adapted_auth_match_groups(child))
    return groups

def _request_edge_details(port: int, method: str, path: str, *, data: bytes | Iterable[bytes] | None=None, headers: dict[str, str] | None=None) -> tuple[int, str | None, dict[str, str]]:
    request_headers = {'Host': 'aibox.example.com'}
    request_headers.update(headers or {})
    request = Request(f'http://127.0.0.1:{port}{path}', data=data if data is not None else b'{}' if method in {'POST', 'PUT', 'DELETE'} else None, headers=request_headers, method=method)
    try:
        with urlopen(request, timeout=2) as response:
            return (response.status, response.headers.get('X-Test-Upstream'), dict(response.headers.items()))
    except HTTPError as exc:
        return (exc.code, exc.headers.get('X-Test-Upstream'), dict(exc.headers.items()))

def _request_edge(port: int, method: str, path: str) -> tuple[int, str | None]:
    status, upstream, _headers = _request_edge_details(port, method, path)
    return (status, upstream)

def _request_edge_payload(port: int, method: str, path: str, *, headers: dict[str, str] | None=None) -> tuple[int, dict[str, str], bytes]:
    request_headers = {'Host': 'aibox.example.com'}
    request_headers.update(headers or {})
    request = Request(f'http://127.0.0.1:{port}{path}', data=b'{}' if method == 'POST' else None, headers=request_headers, method=method)
    with urlopen(request, timeout=2) as response:
        return (response.status, dict(response.headers.items()), response.read())
REMINDER_PROBE_ID = '00000000-0000-0000-0000-000000000040'

@pytest.mark.skipif(os.getenv('RUN_CADDY_INTEGRATION') != '1', reason='Caddy black-box integration requires RUN_CADDY_INTEGRATION=1')
def test_pinned_caddy_black_box_exact_allowlist_and_complete_deny_matrix() -> None:
    runtime = read(RUNTIME_ENV)
    image = re.search('^CADDY_IMAGE=(\\S+)$', runtime, re.MULTILINE).group(1)
    assert image == 'caddy:2.11.4-alpine'
    export_payload = b'PK\x03\x04' + bytes(range(256)) * 4
    usage_payload = json.dumps({'format': 'AI_BOX_USAGE_EVIDENCE', 'padding': 'evidence-' * 1024}, separators=(',', ':')).encode('utf-8')
    api_handler = type('ApiHandler', (_UpstreamMarkerHandler,), {'marker': 'api', 'received_lengths': [], 'received_authorizations': [], 'artifact_payloads': {'/api/v1/admin/exports/customer-data': (export_payload, 'application/zip', 'aibox-customer-data-export-v1.zip'), '/api/v1/admin/reports/usage-evidence': (usage_payload, 'application/json', 'aibox-usage-evidence-v1.json')}})
    web_handler = type('WebHandler', (_UpstreamMarkerHandler,), {'marker': 'web', 'received_lengths': []})
    keycloak_handler = type('KeycloakHandler', (_UpstreamMarkerHandler,), {'marker': 'keycloak', 'received_lengths': []})
    api = ThreadingHTTPServer(('0.0.0.0', 0), api_handler)
    web = ThreadingHTTPServer(('0.0.0.0', 0), web_handler)
    keycloak = ThreadingHTTPServer(('0.0.0.0', 0), keycloak_handler)
    threads = [threading.Thread(target=server.serve_forever) for server in (api, web, keycloak)]
    for thread in threads:
        thread.start()
    container_id = None
    try:
        mount = f'{LINE_PUBLIC_CADDY}:/etc/caddy/Caddyfile:ro'
        validate = subprocess.run(['docker', 'run', '--rm', '-v', mount, image, 'caddy', 'validate', '--config', '/etc/caddy/Caddyfile', '--adapter', 'caddyfile'], check=False, capture_output=True, text=True)
        assert validate.returncode == 0, validate.stderr
        adapted = subprocess.run(['docker', 'run', '--rm', '-v', mount, image, 'caddy', 'adapt', '--config', '/etc/caddy/Caddyfile', '--adapter', 'caddyfile'], check=True, capture_output=True, text=True)
        config = json.loads(adapted.stdout)
        uuid_pattern = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
        webhook_pattern = '^/api/v1/integrations/line/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/webhook$'
        demo_document_create_pattern = f'^/api/v1/knowledge-bases/{uuid_pattern}/documents/uploads$'
        demo_document_version_create_pattern = f'^/api/v1/knowledge-bases/{uuid_pattern}/documents/{uuid_pattern}/versions/uploads$'
        demo_document_version_read_pattern = f'^/api/v1/knowledge-bases/{uuid_pattern}/documents/{uuid_pattern}/versions/{uuid_pattern}$'
        demo_document_delete_pattern = f'^/api/v1/knowledge-bases/{uuid_pattern}/documents/{uuid_pattern}$'
        demo_messages_pattern = f'^/api/v1/conversations/{uuid_pattern}/messages$'
        assert _adapted_method_path_matchers(config) == {(('POST',), 'path_regexp', (webhook_pattern,)), (('POST',), 'path_regexp', (demo_document_create_pattern,)), (('POST',), 'path_regexp', (demo_document_version_create_pattern,)), (('GET',), 'path_regexp', (demo_document_version_read_pattern,)), (('DELETE',), 'path_regexp', (demo_document_delete_pattern,)), (('GET',), 'path_regexp', (demo_messages_pattern,)), (('GET',), 'path', ('/api/v1/capabilities/line-account-link',)), (('DELETE', 'GET'), 'path', ('/api/v1/identity/line-link',)), (('GET',), 'path', ('/api/v1/knowledge-bases/current', '/api/v1/me', '/api/v1/tenant')), (('GET',), 'path', ('/api/v1/knowledge-sources/google-drive/status',)), (('POST',), 'path', ('/api/v1/knowledge-sources/google-drive/sync',)), (('POST',), 'path', ('/api/v1/knowledge-sources/google-drive/oauth/finalize', '/api/v1/knowledge-sources/google-drive/oauth/start')), (('GET',), 'path', ('/api/v1/integrations/google-drive/oauth/callback',)), (('GET', 'POST'), 'path', ('/api/v1/admin/knowledge-sources/nas-smb',)), (('POST',), 'path', ('/api/v1/admin/knowledge-sources/nas-smb',)), (('POST',), 'path', ('/api/v1/admin/knowledge-sources/nas-smb/sync',)), (('POST',), 'path', ('/api/v1/admin/exports/customer-data', '/api/v1/admin/reports/usage-evidence')), (('POST',), 'path', ('/api/v1/chat/query',)), (('DELETE', 'GET', 'POST'), 'path', ('/api/v1/integrations/line/account-links/handoff',)), (('POST',), 'path', ('/api/v1/integrations/line/account-links/confirm',)), (('POST',), 'path', ('/api/v1/integrations/line/account-links/redirect',)), (('POST',), 'path', ('/api/v1/integrations/line/account-links/confirm', '/api/v1/integrations/line/account-links/handoff', '/api/v1/integrations/line/account-links/redirect')), (('GET', 'HEAD'), 'path', ('/assets/*',)), (('GET', 'HEAD'), 'path', ('/', '/auth/callback', '/google-drive/oauth/result', '/line/account-link', '/line/account-link/result')), (('GET', 'HEAD'), 'path', ('/',)), (('GET', 'HEAD'), 'path', ('/auth/callback', '/line/account-link', '/line/account-link/result')), (('GET',), 'path', ('/realms/aibox/.well-known/openid-configuration',)), (('GET',), 'path', ('/realms/aibox/protocol/openid-connect/auth',)), (('POST',), 'path', ('/realms/aibox/protocol/openid-connect/token',)), (('GET', 'POST'), 'path', ('/realms/aibox/protocol/openid-connect/userinfo',)), (('OPTIONS',), 'path', ('/realms/aibox/protocol/openid-connect/userinfo',)), (('GET',), 'path', ('/realms/aibox/protocol/openid-connect/certs',)), (('GET', 'POST'), 'path', ('/realms/aibox/login-actions/*',)), (('GET', 'HEAD'), 'path', ('/resources/*',)), (('GET',), 'path', ('/api/v1/admin/knowledge-sources/nas-smb/acl-policy',)), (('PUT',), 'path', ('/api/v1/admin/knowledge-sources/nas-smb/acl-policy',)), (('POST',), 'path', ('/api/v1/admin/knowledge-sources/nas-smb/acl-policy/activate',)), (('POST',), 'path', ('/api/v1/admin/knowledge-sources/nas-smb/acl-policy/revoke',)), (('GET',), 'path', ('/api/v1/admin/security/events',)), (('GET',), 'path', ('/api/v1/reminders',)), (('POST',), 'path', ('/api/v1/reminders',)), (('GET',), 'path_regexp', (f'^/api/v1/reminders/{uuid_pattern}/runs$',)), (('POST',), 'path_regexp', (f'^/api/v1/reminders/{uuid_pattern}/run-now$',)), (('POST',), 'path_regexp', (f'^/api/v1/reminders/{uuid_pattern}/enabled$',))}
        assert _adapted_auth_match_groups(config) == [{'method': ['GET'], 'path': ['/realms/aibox/protocol/openid-connect/auth'], 'expression': {'expr': f'{{http.request.uri.query.client_id}} == "ai-box-web" && {{http.request.uri.query.redirect_uri}} == "{redirect_uri}" && {{http.request.uri.query.response_type}} == "code" && {{http.request.uri.query.code_challenge_method}} == "S256"', 'name': matcher_name}, 'query': {'client_id': ['ai-box-web'], 'redirect_uri': [redirect_uri], 'response_type': ['code'], 'code_challenge_method': ['S256']}} for matcher_name, redirect_uri in zip(('oidc_auth_public', 'oidc_auth_localhost_8080', 'oidc_auth_loopback_8080'), OIDC_AUTH_REDIRECT_URIS, strict=True)]
        server = config['apps']['http']['servers']['srv0']
        server['listen'] = [':8080']
        server['automatic_https'] = {'disable': True}
        server.pop('tls_connection_policies', None)
        _replace_caddy_upstreams(config, api_port=api.server_port, web_port=web.server_port, keycloak_port=keycloak.server_port)
        with TemporaryDirectory() as directory:
            config_path = Path(directory) / 'caddy.json'
            config_path.write_text(json.dumps(config), encoding='utf-8')
            container_id = subprocess.run(['docker', 'run', '--rm', '-d', '--add-host', 'host.docker.internal:host-gateway', '-p', '127.0.0.1::8080', '-v', f'{config_path}:/etc/caddy/caddy.json:ro', image, 'caddy', 'run', '--config', '/etc/caddy/caddy.json'], check=True, capture_output=True, text=True).stdout.strip()
            published = subprocess.run(['docker', 'port', container_id, '8080/tcp'], check=True, capture_output=True, text=True).stdout.strip()
            edge_port = int(published.rsplit(':', 1)[1])
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    if _request_edge(edge_port, 'GET', '/') == (200, 'web'):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                logs = subprocess.run(['docker', 'logs', container_id], check=False, capture_output=True, text=True)
                pytest.fail(f'Caddy black-box edge did not become ready: {logs.stderr[-4000:]}')
            webhook = '/api/v1/integrations/line/00000000-0000-0000-0000-000000000000/webhook'
            knowledge_base_id = '00000000-0000-0000-0000-000000000010'
            document_id = '00000000-0000-0000-0000-000000000020'
            version_id = '00000000-0000-0000-0000-000000000021'
            conversation_id = '00000000-0000-0000-0000-000000000030'
            oidc_auth_path = '/realms/aibox/protocol/openid-connect/auth'

            def normal_pkce_query(redirect_uri: str) -> list[tuple[str, str]]:
                return [('client_id', 'ai-box-web'), ('redirect_uri', redirect_uri), ('response_type', 'code'), ('code_challenge_method', 'S256'), ('scope', 'openid'), ('state', 'line-public-test'), ('code_challenge', 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA')]
            oidc_auth_requests = {f'{oidc_auth_path}?{urlencode(normal_pkce_query(redirect_uri))}' for redirect_uri in OIDC_AUTH_REDIRECT_URIS}
            userinfo_path = '/realms/aibox/protocol/openid-connect/userinfo'
            approved = {webhook: ({'POST'}, 'api'), '/': ({'GET', 'HEAD'}, 'web'), '/api/v1/capabilities/line-account-link': ({'GET'}, 'api'), '/api/v1/identity/line-link': ({'GET', 'DELETE'}, 'api'), '/api/v1/me': ({'GET'}, 'api'), '/api/v1/tenant': ({'GET'}, 'api'), '/api/v1/knowledge-bases/current': ({'GET'}, 'api'), f'/api/v1/knowledge-bases/{knowledge_base_id}/documents/uploads': ({'POST'}, 'api'), f'/api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}/versions/uploads': ({'POST'}, 'api'), f'/api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}/versions/{version_id}': ({'GET'}, 'api'), f'/api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}': ({'DELETE'}, 'api'), '/api/v1/chat/query': ({'POST'}, 'api'), '/api/v1/knowledge-sources/google-drive/status': ({'GET'}, 'api'), '/api/v1/knowledge-sources/google-drive/sync': ({'POST'}, 'api'), '/api/v1/admin/exports/customer-data': ({'POST'}, 'api'), '/api/v1/admin/reports/usage-evidence': ({'POST'}, 'api'), f'/api/v1/conversations/{conversation_id}/messages': ({'GET'}, 'api'), '/api/v1/integrations/line/account-links/handoff': ({'GET', 'POST', 'DELETE'}, 'api'), '/api/v1/integrations/line/account-links/confirm': ({'POST'}, 'api'), '/api/v1/integrations/line/account-links/redirect': ({'POST'}, 'api'), '/line/account-link': ({'GET', 'HEAD'}, 'web'), '/line/account-link/result': ({'GET', 'HEAD'}, 'web'), '/auth/callback': ({'GET', 'HEAD'}, 'web'), '/assets/probe.js': ({'GET', 'HEAD'}, 'web'), '/realms/aibox/.well-known/openid-configuration': ({'GET'}, 'keycloak'), '/realms/aibox/protocol/openid-connect/token': ({'POST'}, 'keycloak'), userinfo_path: ({'GET', 'POST'}, 'keycloak'), '/realms/aibox/protocol/openid-connect/certs': ({'GET'}, 'keycloak'), '/realms/aibox/login-actions/authenticate': ({'GET', 'POST'}, 'keycloak'), '/resources/probe.css': ({'GET', 'HEAD'}, 'keycloak'), '/api/v1/admin/knowledge-sources/nas-smb/acl-policy': ({'GET', 'PUT'}, 'api'), '/api/v1/admin/knowledge-sources/nas-smb/acl-policy/activate': ({'POST'}, 'api'), '/api/v1/admin/knowledge-sources/nas-smb/acl-policy/revoke': ({'POST'}, 'api'), '/api/v1/admin/security/events': ({'GET'}, 'api'), '/api/v1/reminders': ({'GET', 'POST'}, 'api'), f'/api/v1/reminders/{REMINDER_PROBE_ID}/runs': ({'GET'}, 'api'), f'/api/v1/reminders/{REMINDER_PROBE_ID}/run-now': ({'POST'}, 'api'), f'/api/v1/reminders/{REMINDER_PROBE_ID}/enabled': ({'POST'}, 'api')}
            approved.update({path: ({'GET'}, 'keycloak') for path in oidc_auth_requests})
            for path, (allowed_methods, upstream) in approved.items():
                for method in COMMON_HTTP_METHODS:
                    if path == userinfo_path and method == 'OPTIONS':
                        expected = (403, None)
                    else:
                        expected = (200, upstream) if method in allowed_methods else (404, None)
                    assert _request_edge(edge_port, method, path) == expected
            authorization_probe = 'Bearer public-demo-test-token'
            assert _request_edge_details(edge_port, 'GET', '/api/v1/me', headers={'Authorization': authorization_probe})[:2] == (200, 'api')
            assert api_handler.received_authorizations[-1] == authorization_probe
            export_status, export_headers, downloaded_export = _request_edge_payload(edge_port, 'POST', '/api/v1/admin/exports/customer-data', headers={'Authorization': authorization_probe})
            assert export_status == 200
            assert export_headers['Content-Type'] == 'application/zip'
            assert export_headers['Content-Disposition'] == 'attachment; filename="aibox-customer-data-export-v1.zip"'
            assert downloaded_export == export_payload
            assert hashlib.sha256(downloaded_export).hexdigest() == hashlib.sha256(export_payload).hexdigest()
            usage_status, usage_headers, downloaded_usage = _request_edge_payload(edge_port, 'POST', '/api/v1/admin/reports/usage-evidence?period_start=2028-02-01T00%3A00%3A00Z&period_end=2028-03-01T00%3A00%3A00Z', headers={'Authorization': authorization_probe, 'Accept-Encoding': 'gzip'})
            assert usage_status == 200
            assert usage_headers['Content-Type'] == 'application/json'
            assert usage_headers['Content-Disposition'] == 'attachment; filename="aibox-usage-evidence-v1.json"'
            assert usage_headers['Content-Encoding'] == 'gzip'
            decoded_usage = gzip.decompress(downloaded_usage)
            assert decoded_usage == usage_payload
            assert hashlib.sha256(decoded_usage).hexdigest() == hashlib.sha256(usage_payload).hexdigest()
            node_helper_probe = subprocess.run(['node', '--experimental-strip-types', '--input-type=module', '-e', '\nimport {\n  downloadCustomerDataExport,\n  downloadUsageEvidence,\n} from "./web/src/api.ts";\nimport { createHash } from "node:crypto";\nimport { request as httpRequest } from "node:http";\nimport { gunzipSync } from "node:zlib";\n\nconst baseURL = process.argv[1];\nconst encodings = {};\nglobalThis.fetch = (path, init = {}) => new Promise((resolve, reject) => {\n  const target = new URL(path, baseURL);\n  const headers = {\n    ...Object.fromEntries(new Headers(init.headers).entries()),\n    "Accept-Encoding": "gzip",\n    Host: "aibox.example.com",\n  };\n  const request = httpRequest(target, { method: init.method, headers }, (response) => {\n    const chunks = [];\n    response.on("data", (chunk) => chunks.push(Buffer.from(chunk)));\n    response.on("end", () => {\n      const transferred = Buffer.concat(chunks);\n      const encoding = response.headers["content-encoding"] ?? null;\n      encodings[new URL(path, "https://ai-box.invalid").pathname] = encoding;\n      const browserBytes = encoding === "gzip"\n        ? gunzipSync(transferred)\n        : transferred;\n      resolve(new Response(browserBytes, {\n        status: response.statusCode,\n        headers: response.headers,\n      }));\n    });\n  });\n  request.on("error", reject);\n  request.end(init.body);\n});\nconst customer = await downloadCustomerDataExport("public-demo-test-token");\nconst usage = await downloadUsageEvidence(\n  "2028-02-01T00:00:00Z",\n  "2028-03-01T00:00:00Z",\n  "public-demo-test-token",\n);\nconst result = Object.fromEntries(\n  [["customer", customer], ["usage", usage]].map(([name, artifact]) => [\n    name,\n    {\n      size: artifact.bytes.byteLength,\n      sha256: artifact.sha256,\n      independentSha256: createHash("sha256").update(artifact.bytes).digest("hex"),\n    },\n  ]),\n);\nconsole.log(JSON.stringify({ artifacts: result, encodings }));\n', f'http://127.0.0.1:{edge_port}'], cwd=ROOT, check=False, capture_output=True, text=True, timeout=10)
            assert node_helper_probe.returncode == 0, node_helper_probe.stderr
            helper_result = json.loads(node_helper_probe.stdout)
            assert helper_result['encodings'] == {'/api/v1/admin/exports/customer-data': None, '/api/v1/admin/reports/usage-evidence': 'gzip'}
            assert helper_result['artifacts'] == {'customer': {'size': len(export_payload), 'sha256': hashlib.sha256(export_payload).hexdigest(), 'independentSha256': hashlib.sha256(export_payload).hexdigest()}, 'usage': {'size': len(usage_payload), 'sha256': hashlib.sha256(usage_payload).hexdigest(), 'independentSha256': hashlib.sha256(usage_payload).hexdigest()}}
            preflight_headers = {'Origin': 'http://localhost:8080', 'Access-Control-Request-Method': 'GET', 'Access-Control-Request-Headers': 'authorization'}
            assert _request_edge_details(edge_port, 'OPTIONS', userinfo_path, headers=preflight_headers)[:2] == (200, 'keycloak')
            assert _request_edge_details(edge_port, 'OPTIONS', userinfo_path, headers={**preflight_headers, 'Origin': 'http://127.0.0.1:8080'})[:2] == (200, 'keycloak')
            assert _request_edge_details(edge_port, 'OPTIONS', userinfo_path, headers={**preflight_headers, 'Origin': 'https://evil.invalid'})[:2] == (403, None)
            wrong_authority_values = {'client_id': 'wrong-client', 'redirect_uri': 'https://evil.invalid/auth/callback', 'response_type': 'token', 'code_challenge_method': 'plain'}
            duplicate_authority_queries = set()
            for redirect_uri in OIDC_AUTH_REDIRECT_URIS:
                authority_query = normal_pkce_query(redirect_uri)[:4]
                full_query = normal_pkce_query(redirect_uri)
                for key, approved_value in authority_query:
                    remaining = [pair for pair in full_query if pair[0] != key]
                    wrong_value = wrong_authority_values[key]
                    for duplicated in ([(key, wrong_value), (key, approved_value)], [(key, approved_value), (key, wrong_value)], [(key, approved_value), (key, approved_value)]):
                        duplicate_authority_queries.add(f'{oidc_auth_path}?{urlencode(duplicated + remaining)}')
            for path in duplicate_authority_queries:
                before = len(keycloak_handler.received_lengths)
                assert _request_edge(edge_port, 'GET', path) == (404, None)
                assert len(keycloak_handler.received_lengths) == before
            denied_redirect_uris = ('http://localhost:5173/auth/callback', 'http://127.0.0.1:5173/auth/callback', 'http://localhost:8081/auth/callback', 'https://evil.invalid/auth/callback', 'http://localhost:8080/auth/callback/', 'HTTP://localhost:8080/auth/callback', 'http://LOCALHOST:8080/auth/callback', 'http://localhost/auth/callback')
            for redirect_uri in denied_redirect_uris:
                path = f'{oidc_auth_path}?{urlencode(normal_pkce_query(redirect_uri))}'
                before = len(keycloak_handler.received_lengths)
                assert _request_edge(edge_port, 'GET', path) == (404, None)
                assert len(keycloak_handler.received_lengths) == before
            for path in ('/', '/line/account-link', '/line/account-link/result', '/auth/callback'):
                status, upstream, headers = _request_edge_details(edge_port, 'GET', path)
                assert (status, upstream) == (200, 'web')
                expected_headers = {'Cache-Control': 'no-store', 'Pragma': 'no-cache', 'Referrer-Policy': 'no-referrer' if path == '/' else 'same-origin', 'X-Frame-Options': 'DENY', 'X-Content-Type-Options': 'nosniff', 'Cross-Origin-Opener-Policy': 'same-origin', 'Content-Security-Policy': "default-src 'none'; script-src 'self'; connect-src 'self' https://aibox.example.com; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; worker-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self' https://access.line.me"}
                for name, expected in expected_headers.items():
                    assert headers[name] == expected
            for path, limit in ((webhook, 256 * 1024), ('/api/v1/chat/query', 64 * 1024), ('/api/v1/knowledge-sources/google-drive/sync', 1024), ('/api/v1/admin/exports/customer-data', 1024), ('/api/v1/admin/reports/usage-evidence', 1024), ('/api/v1/integrations/line/account-links/handoff', 4096), ('/api/v1/integrations/line/account-links/confirm', 4096), ('/api/v1/integrations/line/account-links/redirect', 4096)):
                before = len(api_handler.received_lengths)
                assert _request_edge_details(edge_port, 'POST', path, data=b'x' * limit)[:2] == (200, 'api')
                assert api_handler.received_lengths[-1] == limit
                assert _request_edge_details(edge_port, 'POST', path, data=b'x', headers={'Content-Length': str(limit + 1)})[:2] == (413, None)
                assert len(api_handler.received_lengths) == before + 1
            for path, declared_length in ((f'/api/v1/knowledge-bases/{knowledge_base_id}/documents/uploads', 51 * 1024 * 1024 + 1), (f'/api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}/versions/uploads', 51 * 1024 * 1024 + 1), ('/api/v1/chat/query', 64 * 1024 + 1), ('/api/v1/knowledge-sources/google-drive/sync', 1025)):
                before = len(api_handler.received_lengths)
                assert _request_edge_details(edge_port, 'POST', path, data=b'x', headers={'Content-Length': str(declared_length)})[:2] == (413, None)
                assert len(api_handler.received_lengths) == before
            before = len(api_handler.received_lengths)
            chunked_body = (b'x' * (32 * 1024) for _ in range(3))
            assert _request_edge_details(edge_port, 'POST', '/api/v1/chat/query', data=chunked_body)[:2] == (413, None)
            assert len(api_handler.received_lengths) in {before, before + 1}
            if len(api_handler.received_lengths) == before + 1:
                assert api_handler.received_lengths[-1] <= 64 * 1024
            denied_paths = {'/api/v1/health', '/api/v1/anything', '/api/v1/admin/line-channel', '/api/v1/admin/model-provider', '/api/v1/runtime/health', '/api/v1/version', '/api/v1/bootstrap', '/api/v1/identity/tenant-admin-enrollment/claim', '/dify', '/fleet', '/operations', '/api/v1/integrations/line/AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA/webhook', '/api/v1/integrations/line/00000000000000000000000000000000/webhook', '/api/v1/integrations/line/00000000-0000-0000-0000-00000000000/webhook', f'{webhook}/', f'{webhook}/extra', f'{webhook}-extra', '/api/v1/knowledge-bases/AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA/documents/uploads', '/api/v1/knowledge-bases/00000000000000000000000000000010/documents/uploads', f'/api/v1/knowledge-bases/{knowledge_base_id}/documents/uploads/', f'/api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}/versions/uploads/', f'/api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}/versions/{version_id}/', f'/api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}/', f'/api/v1/conversations/{conversation_id}/messages/', '/realms/aibox', '/realms/aibox/', '/realms/master/.well-known/openid-configuration', '/admin/', '/realms/aibox/account', '/realms/aibox/.well-known/openid-configuration/', '/realms/aibox/protocol/openid-connect/auth/', '/realms/aibox/protocol/openid-connect/token/extra', '/realms/aibox/protocol/openid-connect/certs/', '/realms/aibox/login-actions', '/resources', '/realms/aibox/protocol/openid-connect/auth', '/realms/aibox/protocol/openid-connect/auth?redirect_uri=https%3A%2F%2Faibox.example.com%2Fauth%2Fcallback&response_type=code&code_challenge_method=S256', '/realms/aibox/protocol/openid-connect/auth?client_id=wrong-client&redirect_uri=https%3A%2F%2Faibox.example.com%2Fauth%2Fcallback&response_type=code&code_challenge_method=S256', '/realms/aibox/protocol/openid-connect/auth?client_id=ai-box-web&redirect_uri=https%3A%2F%2Fevil.invalid%2Fauth%2Fcallback&response_type=code&code_challenge_method=S256', '/realms/aibox/protocol/openid-connect/auth?client_id=ai-box-web&redirect_uri=https%3A%2F%2Faibox.example.com%2Fauth%2Fcallback&response_type=token&code_challenge_method=S256', '/realms/aibox/protocol/openid-connect/auth?client_id=ai-box-web&redirect_uri=https%3A%2F%2Faibox.example.com%2Fauth%2Fcallback&response_type=code&code_challenge_method=plain'}
            for path in denied_paths:
                for method in COMMON_HTTP_METHODS:
                    assert _request_edge(edge_port, method, path) == (404, None), (method, path)
    finally:
        if container_id:
            subprocess.run(['docker', 'rm', '-f', container_id], check=False, capture_output=True)
        api.shutdown()
        web.shutdown()
        keycloak.shutdown()
        for thread in threads:
            thread.join(timeout=2)
        api.server_close()
        web.server_close()
        keycloak.server_close()

def test_api_and_worker_share_the_exact_deployed_source_commit_identity() -> None:
    text = read(COMPOSE)
    for service in ('aibox-api', 'worker'):
        assert 'AI_BOX_SOURCE_COMMIT_SHA:' in service_block(text, service)

def test_stock_product_builds_label_the_exact_source_commit() -> None:
    preprod = read(COMPOSE)
    public = read(LINE_PUBLIC_COMPOSE)
    revision_arg = 'AI_BOX_SOURCE_COMMIT_SHA: ${AI_BOX_SOURCE_COMMIT_SHA:?'
    for service in ('queue-init', 'aibox-api', 'normalizer-artifacts-init', 'worker', 'cleanup-worker', 'model-provider-admin-worker', 'web'):
        assert revision_arg in service_block(preprod, service)
    assert revision_arg in service_block(public, 'line-public-web')
    for dockerfile in (ROOT / 'gateway' / 'Dockerfile', ROOT / 'gateway' / 'Dockerfile.worker', ROOT / 'web' / 'Dockerfile'):
        text = read(dockerfile)
        assert 'ARG AI_BOX_SOURCE_COMMIT_SHA' in text
        assert 'LABEL org.opencontainers.image.revision=${AI_BOX_SOURCE_COMMIT_SHA}' in text

def test_model_provider_admin_secret_is_confined_to_dedicated_worker() -> None:
    text = read(COMPOSE)
    admin_worker = service_block(text, 'model-provider-admin-worker')
    assert 'DIFY_RUNTIME_ADMIN_PASSWORD: ${DIFY_SMOKE_ADMIN_PASSWORD:?' in admin_worker
    assert 'app.model_provider_admin_worker:worker_factory' in admin_worker
    assert '      - data\n' in admin_worker
    assert '      - dify\n' in admin_worker
    for service in ('aibox-api', 'worker', 'cleanup-worker', 'web', 'caddy'):
        assert 'DIFY_RUNTIME_ADMIN_PASSWORD' not in service_block(text, service)

def test_operator_script_uses_isolated_projects_and_never_manages_unknown_state() -> None:
    script = read(SCRIPT)
    assert 'AI_BOX_COMPOSE_PROJECT_NAME="${AI_BOX_PREPROD_COMPOSE_PROJECT_NAME:-aibox-customer-preprod}"' in script
    assert 'AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${AI_BOX_PREPROD_DIFY_COMPOSE_PROJECT_NAME:-aibox-customer-preprod-dify}"' in script
    assert 'down -v' not in script
    assert 'docker system prune' not in script
    assert 'git clean' not in script
    assert 'git reset' not in script
    assert 'product-manual-upload-smoke' in script
    assert 'product-manual-upload-fixture-inventory' in script
    assert 'product-manual-upload-fixture-remediate' in script
    assert 'product-demo-upload-runtime-rebuild' in script
    assert 'rebuild-dify-knowledge-runtime-binding.py' in script
    assert 'AI_BOX_DEMO_EXPECTED_RUNTIME_BINDING_ID' in script
    assert 'AI_BOX_DEMO_EXPECTED_RUNTIME_GENERATION_ID' in script
    assert 'AI_BOX_DEMO_EXPECTED_RUNTIME_DATASET_ID' in script
    assert 'AI_BOX_DEMO_EXPECTED_RUNTIME_CREDENTIAL_REF' in script
    rebuild_block = script[script.index('run_dify_knowledge_runtime_rebuild()'):script.index('run_demo_google_drive_probe()')]
    assert 'password="$(read_env_value DIFY_SMOKE_ADMIN_PASSWORD)"' in rebuild_block
    assert '-e DIFY_SMOKE_ADMIN_PASSWORD \\' in rebuild_block
    assert '-e DIFY_SMOKE_ADMIN_PASSWORD="${password}"' not in rebuild_block
    assert '--api-token' not in rebuild_block
    assert 'psql' not in rebuild_block
    assert 'alembic' not in rebuild_block
    assert 'queue' not in rebuild_block.lower()
    assert 'AI_BOX_DEMO_FIXTURE_ACTION' in script
    assert 'AI_BOX_DEMO_RECOVERY_POINT_RECEIPT_SHA256' in script
    assert 'AI_BOX_DEMO_EXPECTED_SURVIVOR_FINGERPRINT_SHA256' in script
    assert 'AI_BOX_DEMO_EXPECTED_SURVIVOR_FINGERPRINT_SHA256 must be an exact lowercase SHA-256' in script
    assert 'runtime-compatibility' in script
    assert 'worker-liveness' in script

def test_operator_script_allows_explicit_dev_project_overrides_without_changing_defaults() -> None:
    script = read(SCRIPT)
    assert 'AI_BOX_COMPOSE_PROJECT_NAME="${AI_BOX_PREPROD_COMPOSE_PROJECT_NAME:-aibox-customer-preprod}"' in script
    assert 'AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${AI_BOX_PREPROD_DIFY_COMPOSE_PROJECT_NAME:-aibox-customer-preprod-dify}"' in script
    assert 'AI_BOX_PREPROD_COMPOSE_PROJECT_NAME' in script
    assert 'AI_BOX_PREPROD_DIFY_COMPOSE_PROJECT_NAME' in script
    candidate_compose_block = script[script.index('candidate_compose()'):script.index('line_public_compose()')]
    assert 'AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${AI_BOX_DIFY_COMPOSE_PROJECT_NAME}" ' in candidate_compose_block
    sanitized_candidate_compose_block = script[script.index('sanitized_candidate_compose()'):script.index('sanitized_line_public_compose()')]
    assert 'AI_BOX_DIFY_COMPOSE_PROJECT_NAME="${AI_BOX_DIFY_COMPOSE_PROJECT_NAME}" ' in sanitized_candidate_compose_block
    dify_block = script[script.index('dify()'):script.index('wait_for_candidate_api()')]
    assert 'DIFY_HTTPS_PORT="$(read_env_value DIFY_HTTPS_PORT)" \\' in dify_block
    assert 'DIFY_PLUGIN_DEBUGGING_PORT="$(read_env_value DIFY_PLUGIN_DEBUGGING_PORT)" \\' in dify_block
    assert 'bundle_candidate' in script
    assert 'verify_bundle' in script
    assert 'provision_initial_admin' in script
    assert 'resolve-or-create-keycloak-user.py' in script
    assert 'bootstrap-initial-tenant-admin.py' in script
    assert 'reconcile-dify-integrated-bootstrap.py' in script
    assert 'reconcile-dify-knowledge-runtime.py' in script
    assert 'provision-dify-answer-runtime.py' in script
    assert 'ensure_initial_admin_configuration' in script
    assert 'persist_initial_admin_target_pair' in script
    assert 'require_canonical_uuid' in script
    assert 'AI_BOX_INITIAL_ADMIN_TENANT_ID' in script
    assert 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID' in script
    assert 'printf \'AI_BOX_INITIAL_ADMIN_PASSWORD=%s\\n\' "$(random_password)"' in script
    up_block = script[script.index('  up)'):script.index('  down)')]
    assert 'ensure_initial_admin_configuration' in up_block
    assert 'provision_initial_admin' in up_block
    assert 'reconcile_dify_integrated_bootstrap' in up_block
    assert up_block.index('provision_initial_admin') < up_block.index('reconcile_dify_integrated_bootstrap')
    integrated_block = script[script.index('reconcile_dify_integrated_bootstrap()'):script.index('run_api_probe()')]
    assert 'password="$(read_env_value DIFY_SMOKE_ADMIN_PASSWORD)"' in integrated_block
    assert '-e DIFY_SMOKE_ADMIN_PASSWORD \\' in integrated_block
    assert '-e DIFY_SMOKE_ADMIN_PASSWORD="${password}"' not in integrated_block
    assert '--tenant-id "${tenant_id}"' in integrated_block
    assert '--deployment-id "${deployment_id}"' in integrated_block
    assert '--api-token' not in integrated_block
    knowledge_reconcile_block = script[script.index('reconcile_dify_knowledge_runtime()'):script.index('reconcile_dify_answer_runtime()')]
    assert 'AI_BOX_DEMO_TENANT_ID:-' in knowledge_reconcile_block
    assert 'AI_BOX_DEMO_DEPLOYMENT_ID:-' in knowledge_reconcile_block
    assert 'AI_BOX_DEMO_KNOWLEDGE_BASE_ID:-' in knowledge_reconcile_block
    assert 'reconcile-dify-knowledge-runtime.py' in knowledge_reconcile_block
    assert 'DIFY_SMOKE_ADMIN_PASSWORD' not in knowledge_reconcile_block
    assert '--api-token' not in knowledge_reconcile_block
    assert '--credential' not in knowledge_reconcile_block
    assert '--runtime-base-url http://api:5001' in knowledge_reconcile_block
    assert 'integrated-knowledge-runtime-reconcile' in script
    assert 'reconcile_dify_knowledge_runtime' not in up_block
    answer_reconcile_block = script[script.index('reconcile_dify_answer_runtime()'):script.index('run_api_probe()')]
    assert 'AI_BOX_DEMO_TENANT_ID:-' in answer_reconcile_block
    assert 'AI_BOX_DEMO_DEPLOYMENT_ID:-' in answer_reconcile_block
    assert 'password="$(read_env_value DIFY_SMOKE_ADMIN_PASSWORD)"' in answer_reconcile_block
    assert '-e DIFY_SMOKE_ADMIN_PASSWORD \\' in answer_reconcile_block
    assert '-e DIFY_SMOKE_ADMIN_PASSWORD="${password}"' not in answer_reconcile_block
    assert 'deploy/dify/enterprise-knowledge-answer-v1.yml' in answer_reconcile_block
    assert 'umask 077' in answer_reconcile_block
    assert 'chmod 600' in answer_reconcile_block
    assert 'rm -f -- "${remote_dsl_path}"' in answer_reconcile_block
    copy_start = answer_reconcile_block.index('if ! candidate_compose exec -T aibox-api sh -c')
    copy_failure_end = answer_reconcile_block.index('\n  fi', copy_start)
    copy_failure_block = answer_reconcile_block[copy_start:copy_failure_end]
    operator_start = answer_reconcile_block.index('DIFY_SMOKE_ADMIN_PASSWORD="${password}" candidate_compose exec -T')
    assert 'rm -f -- "${remote_dsl_path}"' in copy_failure_block
    assert 'return 1' in copy_failure_block
    assert copy_failure_end < operator_start
    assert '--dsl-path "${remote_dsl_path}"' in answer_reconcile_block
    assert 'AI_BOX_ANSWER_RUNTIME_REPLACE_ACTIVE_IF_DSL_CHANGED' in answer_reconcile_block
    assert '--replace-active-if-dsl-changed' in answer_reconcile_block
    for forbidden in ('--api-token', '--credential-ref', '--app-id', '--workflow-id', '--generation-id'):
        assert forbidden not in answer_reconcile_block
    assert 'integrated-answer-runtime-reconcile' in script
    assert 'reconcile_dify_answer_runtime' not in up_block

def test_runbook_documents_the_legacy_initial_admin_env_transition() -> None:
    runbook = read(ROOT / 'docs' / 'VPS_DEPLOYMENT_RUNBOOK.md')
    assert 'Legacy candidate env transition' in runbook
    assert 'AI_BOX_INITIAL_ADMIN_TENANT_NAME' in runbook
    assert 'AI_BOX_INITIAL_ADMIN_USERNAME' in runbook
    assert 'AI_BOX_INITIAL_ADMIN_DISPLAY_NAME' in runbook
    assert 'AI_BOX_INITIAL_ADMIN_EMAIL' in runbook
    assert 'AI_BOX_INITIAL_ADMIN_PASSWORD' in runbook
    assert 'random_password' in read(SCRIPT)

def test_base_up_reconciles_customer_browser_after_admin_without_hardening() -> None:
    script = read(SCRIPT)
    up = script.split('  up)\n', 1)[1].split('    ;;', 1)[0]
    assert up.index('provision_initial_admin') < up.index('reconcile_base_keycloak_browser_client')
    base = script.split('reconcile_base_keycloak_browser_client()', 1)[1].split('\n}\n', 1)[0]
    assert 'read_env_value AI_BOX_PUBLIC_ORIGIN' in base
    assert '--browser-only' in base
    assert '--public-origin' in base

@pytest.mark.parametrize('oauth', [None, ('client$literal', "secret$literal'quoted")])
def test_stock_compose_resolves_customer_origins_without_fake_google_credentials(tmp_path, oauth):
    docker = shutil.which('docker')
    if docker is None:
        pytest.skip('Docker Compose CLI required; daemon is not used')
    env_file = tmp_path / 'candidate.env'
    environment = {'PATH': os.environ['PATH'], 'AI_BOX_PREPROD_ENV_FILE': str(env_file), 'AI_BOX_POSTGRES_SOCKET_DIR': str(tmp_path / 'postgres-socket')}
    inputs = {**environment, 'AI_BOX_PUBLIC_ORIGIN': 'https://customer.example.test:8443', 'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN': 'https://login.example.test', 'AI_BOX_INITIAL_ADMIN_EMAIL': 'admin@example.invalid'}
    if oauth:
        inputs.update(GOOGLE_OAUTH_CLIENT_ID=oauth[0], GOOGLE_OAUTH_CLIENT_SECRET=oauth[1])
    subprocess.run(['bash', str(SCRIPT), 'init-env'], cwd=ROOT, env=inputs, check=True, capture_output=True)
    subprocess.run(['bash', str(SCRIPT), 'config'], cwd=ROOT, env=environment, check=True, capture_output=True)
    rendered = subprocess.run([docker, 'compose', '--env-file', str(env_file), '-f', str(COMPOSE), 'config', '--format', 'json'], cwd=ROOT, env=environment, check=True, capture_output=True, text=True)
    services = json.loads(rendered.stdout)['services']
    api = services['aibox-api']['environment']
    assert api['GOOGLE_OAUTH_CLIENT_ID'].replace('$$', '$') == (oauth[0] if oauth else '')
    assert api['GOOGLE_OAUTH_CLIENT_SECRET'].replace('$$', '$') == (oauth[1] if oauth else '')
    if oauth:
        effective = subprocess.run([docker, 'compose', '--env-file', str(env_file), '-f', str(COMPOSE), 'config', '--environment'], cwd=ROOT, env=environment, check=True, capture_output=True, text=True)
        assert f'GOOGLE_OAUTH_CLIENT_ID={oauth[0]}' in effective.stdout.splitlines()
        assert f'GOOGLE_OAUTH_CLIENT_SECRET={oauth[1]}' in effective.stdout.splitlines()
    assert api['AI_BOX_PUBLIC_ORIGIN'] == inputs['AI_BOX_PUBLIC_ORIGIN']
    assert api['KEYCLOAK_ISSUER'] == 'https://login.example.test/realms/aibox'
    source_sha = api['AI_BOX_SOURCE_COMMIT_SHA']
    for service in ('queue-init', 'aibox-api', 'normalizer-artifacts-init', 'worker', 'cleanup-worker', 'model-provider-admin-worker', 'web'):
        assert services[service]['build']['args']['AI_BOX_SOURCE_COMMIT_SHA'] == source_sha
    public_rendered = subprocess.run([docker, 'compose', '--env-file', str(env_file), '-f', str(LINE_PUBLIC_COMPOSE), 'config', '--format', 'json'], cwd=ROOT, env=environment, check=True, capture_output=True, text=True)
    public_services = json.loads(public_rendered.stdout)['services']
    assert public_services['line-public-web']['build']['args']['AI_BOX_SOURCE_COMMIT_SHA'] == source_sha
    assert services['web']['build']['args']['VITE_AI_BOX_PUBLIC_ORIGIN'] == inputs['AI_BOX_PUBLIC_ORIGIN']
    assert services['web']['build']['args']['VITE_OIDC_AUTHORITY'] == api['KEYCLOAK_ISSUER']
    assert services['keycloak']['environment']['KC_HOSTNAME'] == 'https://login.example.test'
    assert services['caddy']['environment']['AI_BOX_KEYCLOAK_PUBLIC_ORIGIN'] == 'https://login.example.test'

def test_init_env_generates_an_exact_secretstore_master_key(tmp_path: Path) -> None:
    env_file = tmp_path / 'candidate.env'
    completed = subprocess.run(['bash', str(SCRIPT), 'init-env'], cwd=ROOT, env={'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin', 'AI_BOX_PREPROD_ENV_FILE': str(env_file), 'AI_BOX_PUBLIC_ORIGIN': 'https://customer.example.test', 'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN': 'https://login.example.test', 'AI_BOX_INITIAL_ADMIN_EMAIL': 'admin@example.invalid'}, check=True, capture_output=True, text=True)
    values = dict((line.split('=', 1) for line in env_file.read_text(encoding='utf-8').splitlines() if '=' in line))
    provider = EnvironmentMasterKeyProvider(values)
    assert provider.get_key('v1')
    assert len(provider.get_key('v1')) == 32
    assert 'candidate secret configuration: PASS' in completed.stdout
    assert values['SECRETSTORE_MASTER_KEY'] not in completed.stdout
    assert values['AI_BOX_INITIAL_ADMIN_PASSWORD'] not in completed.stdout
    assert values['AI_BOX_INITIAL_ADMIN_USERNAME'] == 'tenant-admin'
    assert values['AI_BOX_INITIAL_ADMIN_TENANT_NAME'] == 'AI Box'
    assert values['AI_BOX_INITIAL_ADMIN_DISPLAY_NAME'] == 'AI Box 管理員'
    assert 'AI_BOX_INITIAL_ADMIN_TENANT_ID' not in values
    assert 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID' not in values
    assert env_file.stat().st_mode & 511 == 384
    assert values['AI_BOX_PUBLIC_ORIGIN'] == 'https://customer.example.test'
    assert values['AI_BOX_KEYCLOAK_PUBLIC_ORIGIN'] == 'https://login.example.test'
    assert values['KEYCLOAK_PUBLIC_ORIGIN'] == 'https://login.example.test'
    assert values['KEYCLOAK_ISSUER'] == 'https://login.example.test/realms/aibox'
    assert 'GOOGLE_OAUTH_CLIENT_ID' not in values
    assert 'GOOGLE_OAUTH_CLIENT_SECRET' not in values

def test_init_env_requires_initial_admin_email_before_creating_file(tmp_path: Path) -> None:
    env_file = tmp_path / 'candidate.env'
    result = subprocess.run(['bash', str(SCRIPT), 'init-env'], cwd=ROOT, env={'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin', 'AI_BOX_PREPROD_ENV_FILE': str(env_file), 'AI_BOX_PUBLIC_ORIGIN': 'https://customer.example.test', 'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN': 'https://login.example.test'}, capture_output=True, text=True)
    assert result.returncode != 0
    assert 'AI_BOX_INITIAL_ADMIN_EMAIL' in result.stderr
    assert not env_file.exists()

def test_init_env_persists_exact_initial_admin_email(tmp_path: Path) -> None:
    env_file = tmp_path / 'candidate.env'
    result = subprocess.run(['bash', str(SCRIPT), 'init-env'], cwd=ROOT, env={'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin', 'AI_BOX_PREPROD_ENV_FILE': str(env_file), 'AI_BOX_PUBLIC_ORIGIN': 'https://customer.example.test', 'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN': 'https://login.example.test', 'AI_BOX_INITIAL_ADMIN_EMAIL': 'admin@example.invalid'}, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert 'AI_BOX_INITIAL_ADMIN_EMAIL=admin@example.invalid' in env_file.read_text(encoding='utf-8').splitlines()

def test_init_env_creates_private_parent_on_empty_install(tmp_path: Path) -> None:
    env_file = tmp_path / 'new-deployment' / 'candidate.env'
    assert not env_file.parent.exists()
    completed = subprocess.run(['bash', str(SCRIPT), 'init-env'], cwd=ROOT, env={'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin', 'AI_BOX_PREPROD_ENV_FILE': str(env_file), 'AI_BOX_PUBLIC_ORIGIN': 'https://customer.example.test', 'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN': 'https://login.example.test', 'AI_BOX_INITIAL_ADMIN_EMAIL': 'admin@example.invalid'}, check=False, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    assert env_file.parent.stat().st_mode & 511 == 448
    assert env_file.stat().st_mode & 511 == 384

@pytest.mark.parametrize('overrides', [{'AI_BOX_PUBLIC_ORIGIN': ''}, {'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN': ''}, {'AI_BOX_PUBLIC_ORIGIN': 'https://*.example.test'}, {'GOOGLE_OAUTH_CLIENT_ID': 'client-id'}, {'GOOGLE_OAUTH_CLIENT_SECRET': 'secret'}, {'GOOGLE_OAUTH_CLIENT_ID': 'changeme', 'GOOGLE_OAUTH_CLIENT_SECRET': 'secret'}])
def test_init_env_rejects_invalid_origins_or_partial_oauth_before_creating_file(tmp_path, overrides):
    env_file = tmp_path / 'candidate.env'
    completed = subprocess.run(['bash', str(SCRIPT), 'init-env'], cwd=ROOT, env={'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin', 'AI_BOX_PREPROD_ENV_FILE': str(env_file), 'AI_BOX_PUBLIC_ORIGIN': 'https://customer.example.test', 'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN': 'https://login.example.test', 'AI_BOX_INITIAL_ADMIN_EMAIL': 'admin@example.invalid', **overrides}, capture_output=True, text=True)
    assert completed.returncode != 0
    assert not env_file.exists()

def test_initial_admin_target_pair_is_strict_and_persisted_for_idempotent_up() -> None:
    script = read(SCRIPT)
    ensure_block = script[script.index('ensure_initial_admin_configuration()'):script.index('candidate_compose()')]
    provision_block = script[script.index('provision_initial_admin()'):script.index('run_api_probe()')]
    assert 'Partial initial admin target configuration' in ensure_block
    assert 'Duplicate ${key}' in ensure_block
    assert 'must be provided together' in ensure_block
    assert 'must be a canonical UUID' in ensure_block
    assert 'Initial admin target inputs do not match' in ensure_block
    assert 'AI_BOX_INITIAL_ADMIN_TENANT_ID=%s' in ensure_block
    assert 'AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID=%s' in ensure_block
    assert 'persist_initial_admin_target_pair' in provision_block
    assert 'json.load(sys.stdin)["tenant_id"]' in provision_block
    assert 'json.load(sys.stdin)["deployment_id"]' in provision_block

@pytest.mark.parametrize('command', FORMAL_CANDIDATE_STATE_ROOT_COMMANDS)
def test_formal_candidate_requires_explicit_state_root_before_any_docker_call(tmp_path: Path, command: str) -> None:
    script, _, environment, marker = _formal_candidate_guard_fixture(tmp_path)
    completed = subprocess.run(['bash', str(script), command], cwd=script.parents[1], env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 2
    assert 'STOP=DIFY_STATE_ROOT_REQUIRED' in completed.stderr
    assert not marker.exists()

@pytest.mark.parametrize('command', ('config', 'up'))
def test_candidate_rejects_stale_source_commit_before_any_docker_call(tmp_path: Path, command: str) -> None:
    script, env_file, environment, marker = _formal_candidate_guard_fixture(tmp_path)
    env_file.write_text('AI_BOX_SOURCE_COMMIT_SHA=' + 'b' * 40 + '\n', encoding='utf-8')
    environment['AI_BOX_PREPROD_STATE_ROOT'] = str(tmp_path / 'deployment-state')
    completed = subprocess.run(['bash', str(script), command], cwd=script.parents[1], env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 2
    assert 'STOP=CANDIDATE_SOURCE_COMMIT_SHA_MISMATCH' in completed.stderr
    assert not marker.exists()

@pytest.mark.parametrize('process_value', (None, '/var/lib/aibox-customer-preprod'))
def test_formal_candidate_rejects_state_root_in_env_file_as_ambiguous(tmp_path: Path, process_value: str | None) -> None:
    script, env_file, environment, marker = _formal_candidate_guard_fixture(tmp_path)
    env_file.write_text('AI_BOX_PREPROD_STATE_ROOT=/var/lib/aibox-customer-preprod\n', encoding='utf-8')
    if process_value is not None:
        environment['AI_BOX_PREPROD_STATE_ROOT'] = process_value
    completed = subprocess.run(['bash', str(script), 'config'], cwd=script.parents[1], env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 2
    assert 'STOP=DIFY_STATE_ROOT_SOURCE_AMBIGUOUS' in completed.stderr
    assert not marker.exists()

@pytest.mark.parametrize('process_value', (None, '/var/lib/aibox-customer-preprod'))
def test_formal_candidate_rejects_state_root_in_runtime_manifest_as_ambiguous(tmp_path: Path, process_value: str | None) -> None:
    script, _, environment, marker = _formal_candidate_guard_fixture(tmp_path)
    runtime_env = script.parents[1] / 'deploy' / 'runtime.env'
    runtime_env.write_text(runtime_env.read_text(encoding='utf-8') + '\nAI_BOX_PREPROD_STATE_ROOT=/var/lib/aibox-customer-preprod\n', encoding='utf-8')
    if process_value is not None:
        environment['AI_BOX_PREPROD_STATE_ROOT'] = process_value
    completed = subprocess.run(['bash', str(script), 'config'], cwd=script.parents[1], env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 2
    assert 'STOP=DIFY_STATE_ROOT_SOURCE_AMBIGUOUS' in completed.stderr
    assert not marker.exists()

@pytest.mark.parametrize('state_root_kind', ('empty', 'relative', 'root', 'candidate', 'child', 'symlink'))
def test_formal_candidate_rejects_invalid_or_candidate_local_state_roots(tmp_path: Path, state_root_kind: str) -> None:
    script, _, environment, marker = _formal_candidate_guard_fixture(tmp_path)
    candidate = script.parents[1]
    candidate_child = candidate / '.runtime-preprod'
    candidate_child.mkdir()
    symlink = tmp_path / 'candidate-alias'
    symlink.symlink_to(candidate, target_is_directory=True)
    values = {'empty': '', 'relative': 'relative/state', 'root': '/', 'candidate': str(candidate), 'child': str(candidate_child), 'symlink': str(symlink / '.runtime-preprod')}
    environment['AI_BOX_PREPROD_STATE_ROOT'] = values[state_root_kind]
    completed = subprocess.run(['bash', str(script), 'config'], cwd=candidate, env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 2
    expected = 'STOP=DIFY_STATE_ROOT_REQUIRED' if state_root_kind == 'empty' else 'STOP=DIFY_STATE_ROOT_INVALID'
    assert expected in completed.stderr
    assert not marker.exists()

def test_formal_candidate_accepts_canonical_external_state_root_for_config(tmp_path: Path) -> None:
    script, env_file, environment, marker = _formal_candidate_guard_fixture(tmp_path)
    state_root = tmp_path / 'deployment-state'
    state_root.mkdir()
    environment['AI_BOX_PREPROD_STATE_ROOT'] = str(state_root)
    env_file.write_text('AI_BOX_SOURCE_COMMIT_SHA=' + 'a' * 40 + '\n', encoding='utf-8')
    completed = subprocess.run(['bash', str(script), 'config'], cwd=script.parents[1], env=environment, check=False, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    assert marker.read_text(encoding='utf-8') == 'invoked'

def test_source_checkout_keeps_local_state_root_default_for_config(tmp_path: Path) -> None:
    source_root = _isolated_customer_git_checkout(tmp_path)
    script = source_root / 'scripts' / 'cloud-private-preprod.sh'
    env_file = tmp_path / 'candidate.env'
    source_sha = subprocess.check_output(['git', '-C', str(source_root), 'rev-parse', 'HEAD'], text=True).strip()
    env_file.write_text(f'AI_BOX_SOURCE_COMMIT_SHA={source_sha}\n', encoding='utf-8')
    env_file.chmod(384)
    marker = tmp_path / 'docker-invoked'
    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    fake_docker = fake_bin / 'docker'
    fake_docker.write_text('#!/bin/sh\nprintf invoked > "${AI_BOX_TEST_DOCKER_MARKER}"\n', encoding='utf-8')
    fake_docker.chmod(493)
    completed = subprocess.run(['bash', str(script), 'config'], cwd=source_root, env={'PATH': f'{fake_bin}:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin', 'AI_BOX_PREPROD_ENV_FILE': str(env_file), 'AI_BOX_TEST_DOCKER_MARKER': str(marker)}, check=False, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    assert marker.read_text(encoding='utf-8') == 'invoked'

def test_state_root_guard_command_matrix_is_explicit_and_complete() -> None:
    script = read(SCRIPT)
    guard_block = script[script.index('command_requires_explicit_state_root()'):script.index('require_formal_candidate_state_root()')]
    guarded = set(re.findall('[a-z][a-z0-9-]+', guard_block.split('in', 1)[1]))
    assert set(FORMAL_CANDIDATE_STATE_ROOT_COMMANDS) <= guarded
    for exempt in ('bundle', 'archive', 'verify-bundle', 'init-env', 'line-live-activation-preflight', 'line-public-up', 'line-public-probe', 'product-manual-upload-fixture-inventory', 'bootstrap-initial-admin', 'prepare-interactive-tenant-admin-invitation', 'worker-liveness'):
        assert exempt not in guarded
    snapshot_index = script.index('PROCESS_STATE_ROOT_PRESENT=')
    state_root_index = script.index('STATE_ROOT=')
    dispatch_index = script.index('COMMAND="${1:-status}"')
    source_index = script.index('source "${RUNTIME_ENV}"')
    assert snapshot_index < state_root_index < dispatch_index < source_index
    assert 'STATE_ROOT="${PROCESS_STATE_ROOT_VALUE}"' in script
    guard_function = script[script.index('require_formal_candidate_state_root()'):source_index]
    assert 'PROCESS_STATE_ROOT_PRESENT' in guard_function
    assert 'PROCESS_STATE_ROOT_VALUE' in guard_function
    assert 'for authority_file in "${ENV_FILE}" "${RUNTIME_ENV}"' in guard_function
    assert "grep -q '^AI_BOX_PREPROD_STATE_ROOT='" in guard_function
    assert 'configured_root="${AI_BOX_PREPROD_STATE_ROOT:-}"' not in guard_function

def test_fixture_remediation_rejects_malformed_survivor_fingerprint_before_compose(tmp_path: Path) -> None:
    env_file = tmp_path / 'candidate.env'
    base_environment = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin', 'AI_BOX_PREPROD_ENV_FILE': str(env_file)}
    subprocess.run(['bash', str(SCRIPT), 'init-env'], cwd=ROOT, env={**base_environment, 'AI_BOX_PUBLIC_ORIGIN': 'https://customer.example.test', 'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN': 'https://login.example.test', 'AI_BOX_INITIAL_ADMIN_EMAIL': 'admin@example.invalid'}, check=True, capture_output=True, text=True)
    completed = subprocess.run(['bash', str(SCRIPT), 'product-manual-upload-fixture-remediate'], cwd=ROOT, env={**base_environment, 'AI_BOX_DEMO_TENANT_ID': '11111111-1111-1111-1111-111111111111', 'AI_BOX_DEMO_DEPLOYMENT_ID': '22222222-2222-2222-2222-222222222222', 'AI_BOX_DEMO_RECOVERY_POINT_RECEIPT_SHA256': 'a' * 64, 'AI_BOX_DEMO_EXPECTED_SURVIVOR_FINGERPRINT_SHA256': 'NOT-A-DIGEST'}, check=False, capture_output=True, text=True)
    assert completed.returncode == 2
    assert 'AI_BOX_DEMO_EXPECTED_SURVIVOR_FINGERPRINT_SHA256 must be an exact lowercase SHA-256' in completed.stderr
    assert 'docker' not in completed.stderr.lower()

def test_bundle_contains_dirty_and_untracked_bytes_and_detects_tampering(tmp_path: Path) -> None:
    source_root = _isolated_customer_git_checkout(tmp_path)
    script = source_root / 'scripts' / 'cloud-private-preprod.sh'
    dirty_source = source_root / 'deploy' / 'runtime.env'
    dirty_source.write_text(dirty_source.read_text() + '\nPUBLIC_FIXTURE_DIRTY=true\n')
    untracked_source = source_root / 'scripts' / 'public-untracked-fixture.py'
    untracked_source.write_text('# Synthetic untracked source fixture.\n')
    bundle = tmp_path / 'bundle'
    environment = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin'}
    subprocess.run(['bash', str(script), 'bundle', str(bundle)], cwd=source_root, env=environment, check=True, capture_output=True, text=True)
    verified = subprocess.run(['bash', str(script), 'verify-bundle', str(bundle)], cwd=source_root, env=environment, check=True, capture_output=True, text=True)
    assert (bundle / 'deploy' / 'runtime.env').read_bytes() == dirty_source.read_bytes()
    assert (bundle / 'scripts' / 'public-untracked-fixture.py').read_bytes() == untracked_source.read_bytes()
    assert (bundle / 'candidate-tracked.diff').stat().st_size > 0
    assert (bundle / 'gateway/app/normalizer_artifact_provisioner.py').is_file()
    assert (bundle / 'scripts/product-manual-upload-smoke.py').is_file()
    assert (bundle / 'scripts/rebuild-dify-knowledge-runtime-binding.py').is_file()
    assert (bundle / 'deploy/cloud-private/compose.preprod.yaml').is_file()
    assert not list(bundle.rglob('.env'))
    assert not list(bundle.rglob('.env.*'))
    manifest = (bundle / 'candidate-manifest.txt').read_text(encoding='utf-8')
    assert 'base_head=' in manifest
    assert 'git_status_sha256=' in manifest
    assert 'tracked_diff_sha256=' in manifest
    assert 'deploy_runtime.env_sha256=' in manifest
    assert 'candidate bundle verification: PASS' in verified.stdout
    with (bundle / 'deploy/runtime.env').open('a', encoding='utf-8') as handle:
        handle.write('\nTAMPERED=true\n')
    tampered = subprocess.run(['bash', str(script), 'verify-bundle', str(bundle)], cwd=source_root, env=environment, check=False, capture_output=True, text=True)
    assert tampered.returncode != 0
    assert 'mismatch' in tampered.stderr

def test_bundle_remains_readable_by_non_root_runtime_with_restrictive_umask(tmp_path: Path) -> None:
    source_root = _isolated_customer_git_checkout(tmp_path)
    script = source_root / 'scripts' / 'cloud-private-preprod.sh'
    bundle = tmp_path / 'bundle'
    environment = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin'}
    completed = subprocess.run(['bash', '-c', 'umask 077; bash "$1" bundle "$2"', 'bash', str(script), str(bundle)], cwd=source_root, env=environment, check=True, capture_output=True, text=True)
    assert 'Candidate bundle created' in completed.stdout
    assert bundle.joinpath('gateway', 'app', '__init__.py').stat().st_mode & 4
    assert bundle.joinpath('gateway', 'app', 'main.py').stat().st_mode & 4
    assert bundle.joinpath('gateway', 'app').stat().st_mode & 1
    archive = tmp_path / 'candidate.tar'
    archived = subprocess.run(['bash', '-c', 'umask 077; bash "$1" archive "$2" "$3"', 'bash', str(script), str(bundle), str(archive)], cwd=source_root, env=environment, check=False, capture_output=True, text=True)
    assert archived.returncode == 0, archived.stderr

def test_bundle_verification_rejects_unreadable_runtime_module(tmp_path: Path) -> None:
    source_root = _isolated_customer_git_checkout(tmp_path)
    script = source_root / 'scripts' / 'cloud-private-preprod.sh'
    bundle = tmp_path / 'bundle'
    environment = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin'}
    subprocess.run(['bash', str(script), 'bundle', str(bundle)], cwd=source_root, env=environment, check=True, capture_output=True, text=True)
    module = bundle / 'gateway/app/__init__.py'
    module.chmod(384)
    verified = subprocess.run(['bash', str(script), 'verify-bundle', str(bundle)], cwd=source_root, env=environment, check=False, capture_output=True, text=True)
    assert verified.returncode != 0
    assert 'non-root' in verified.stderr

def test_bundle_verification_rejects_unmanifested_appledouble_files(tmp_path: Path) -> None:
    source_root = _isolated_customer_git_checkout(tmp_path)
    script = source_root / 'scripts' / 'cloud-private-preprod.sh'
    bundle = tmp_path / 'bundle'
    environment = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin'}
    subprocess.run(['bash', str(script), 'bundle', str(bundle)], cwd=source_root, env=environment, check=True, capture_output=True, text=True)
    poison = bundle / 'gateway' / 'alembic' / 'versions' / '._0001_poison.py'
    poison.write_bytes(b'\x00AppleDouble')
    verified = subprocess.run(['bash', str(script), 'verify-bundle', str(bundle)], cwd=source_root, env=environment, check=False, capture_output=True, text=True)
    assert verified.returncode != 0
    assert 'unmanifested file' in verified.stderr

def test_archive_round_trip_remains_a_verified_candidate_bundle(tmp_path: Path) -> None:
    source_root = _isolated_customer_git_checkout(tmp_path)
    script = source_root / 'scripts' / 'cloud-private-preprod.sh'
    bundle = tmp_path / 'bundle'
    archive = tmp_path / 'candidate.tar'
    extracted = tmp_path / 'extracted'
    environment = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin'}
    subprocess.run(['bash', str(script), 'bundle', str(bundle)], cwd=source_root, env=environment, check=True, capture_output=True, text=True)
    archived = subprocess.run(['bash', str(script), 'archive', str(bundle), str(archive)], cwd=source_root, env=environment, check=False, capture_output=True, text=True)
    assert archived.returncode == 0, archived.stderr
    assert archive.is_file()
    extracted.mkdir()
    subprocess.run(['tar', '-C', str(extracted), '-xf', str(archive)], check=True, capture_output=True, text=True)
    verified = subprocess.run(['bash', str(script), 'verify-bundle', str(extracted)], cwd=source_root, env=environment, check=True, capture_output=True, text=True)
    assert not list(extracted.rglob('._*'))
    assert 'candidate bundle verification: PASS' in verified.stdout

def test_verify_bundle_binds_file_manifest_to_candidate_manifest(tmp_path: Path) -> None:
    source_root = _isolated_customer_git_checkout(tmp_path)
    script = source_root / 'scripts' / 'cloud-private-preprod.sh'
    bundle = tmp_path / 'bundle'
    environment = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin'}
    subprocess.run(['bash', str(script), 'bundle', str(bundle)], cwd=source_root, env=environment, check=True, capture_output=True, text=True)
    runtime_env = bundle / 'deploy' / 'runtime.env'
    runtime_env.write_text(runtime_env.read_text(encoding='utf-8') + '\nTAMPERED=true\n', encoding='utf-8')
    replacement = hashlib.sha256(runtime_env.read_bytes()).hexdigest()
    file_manifest = bundle / 'candidate-files.sha256'
    file_manifest.write_text('\n'.join((f'{replacement}  deploy/runtime.env' if line.endswith('  deploy/runtime.env') else line for line in file_manifest.read_text(encoding='utf-8').splitlines())) + '\n', encoding='utf-8')
    verified = subprocess.run(['bash', str(script), 'verify-bundle', str(bundle)], cwd=source_root, env=environment, check=False, capture_output=True, text=True)
    assert verified.returncode != 0
    assert 'file_manifest_sha256 mismatch' in verified.stderr

def test_verify_bundle_rejects_duplicate_and_invalid_candidate_manifest_keys(tmp_path: Path) -> None:
    source_root = _isolated_customer_git_checkout(tmp_path)
    script = source_root / 'scripts' / 'cloud-private-preprod.sh'
    environment = {'PATH': '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin'}
    for mutation, expected in (('duplicate', 'duplicate key'), ('invalid', 'invalid SHA-256')):
        bundle = tmp_path / mutation
        subprocess.run(['bash', str(script), 'bundle', str(bundle)], cwd=source_root, env=environment, check=True, capture_output=True, text=True)
        candidate_manifest = bundle / 'candidate-manifest.txt'
        if mutation == 'duplicate':
            candidate_manifest.write_text(candidate_manifest.read_text(encoding='utf-8') + 'file_manifest_sha256=' + '0' * 64 + '\n', encoding='utf-8')
        else:
            candidate_manifest.write_text(candidate_manifest.read_text(encoding='utf-8').replace('file_manifest_sha256=', 'file_manifest_sha256=not-a-digest', 1), encoding='utf-8')
        verified = subprocess.run(['bash', str(script), 'verify-bundle', str(bundle)], cwd=source_root, env=environment, check=False, capture_output=True, text=True)
        assert verified.returncode != 0
        assert expected in verified.stderr

@pytest.mark.parametrize('compose_path', [ROOT / 'deploy' / 'cloud-private' / 'compose.dev.yaml', ROOT / 'deploy' / 'cloud-private' / 'compose.preprod.yaml'])
def test_line_v2_settings_are_optional_compose_passthroughs_without_enabling_v2(compose_path: Path) -> None:
    lines = {line.strip() for line in compose_path.read_text(encoding='utf-8').splitlines()}
    assert 'AI_BOX_LINE_ACCOUNT_LINK_ISSUER_MODE: ${AI_BOX_LINE_ACCOUNT_LINK_ISSUER_MODE:-V1}' in lines
    assert 'AI_BOX_LINE_HANDOFF_V2_KEY_VERSION: ${AI_BOX_LINE_HANDOFF_V2_KEY_VERSION:-}' in lines
    assert 'AI_BOX_LINE_HANDOFF_V2_RECOVERY_GENERATION: ${AI_BOX_LINE_HANDOFF_V2_RECOVERY_GENERATION:-}' in lines
    assert not any((line.startswith('AI_BOX_LINE_ACCOUNT_LINK_ISSUER_MODE:') and '${AI_BOX_LINE_ACCOUNT_LINK_ISSUER_MODE:-V1}' not in line for line in lines))
    assert not any((line.startswith('AI_BOX_LINE_HANDOFF_V2_KEY_VERSION:') and '${AI_BOX_LINE_HANDOFF_V2_KEY_VERSION:-}' not in line for line in lines))
    assert not any((line.startswith('AI_BOX_LINE_HANDOFF_V2_RECOVERY_GENERATION:') and '${AI_BOX_LINE_HANDOFF_V2_RECOVERY_GENERATION:-}' not in line for line in lines))

@pytest.mark.parametrize(('compose_path', 'default_project'), [(ROOT / 'deploy' / 'cloud-private' / 'compose.dev.yaml', 'aibox-dify'), (ROOT / 'deploy' / 'cloud-private' / 'compose.preprod.yaml', 'aibox-customer-preprod-dify')])
def test_dify_external_network_follows_selected_compose_project(compose_path: Path, default_project: str) -> None:
    text = compose_path.read_text(encoding='utf-8')
    expected_network_name = 'name: ${AI_BOX_DIFY_COMPOSE_PROJECT_NAME:-' + default_project + '}_default'
    assert expected_network_name in text
    assert f'name: {default_project}_default' not in text

def test_line_public_oversize_guards_do_not_depend_on_route_order() -> None:
    """Every plain body-limited matcher excludes its declared-oversize twin.

    Caddy reorders sibling handle blocks; without the exclusion a later route addition
    can let the plain handler win and proxy oversize requests.
    """
    caddy = read(LINE_PUBLIC_CADDY)
    oversize = re.findall('    @(\\w+)_oversize \\{\\n(?:        .*\\n)*?        header_regexp Content-Length (\\S+)\\n', caddy)
    assert len(oversize) >= 10
    plain_for = {'line_account_link': ('line_handoff', 'line_confirm', 'line_redirect')}
    for name, limit_regex in oversize:
        for plain in plain_for.get(name, (name,)):
            block = caddy.split(f'    @{plain} {{\n', 1)[1].split('\n    }\n', 1)[0]
            assert f'header_regexp Content-Length {limit_regex}' in block, plain
            assert 'not ' in block, plain

def _isolated_customer_git_checkout(tmp_path: Path) -> Path:
    """Create a synthetic customer-only Git baseline without private history."""
    checkout = tmp_path / 'customer-source'
    checkout.mkdir()
    directories = ('.github', 'compliance-evidence', 'deploy', 'docs', 'gateway', 'monitoring', 'scripts', 'tests', 'web', 'workflows')
    excluded_parts = {'.git', '.venv', 'venv', 'node_modules', 'dist', '__pycache__', '.pytest_cache', '.runtime', '.codex-tmp', 'playwright-report', 'test-results', 'data', 'backups', 'htmlcov'}
    roots = [ROOT / name for name in directories if (ROOT / name).is_dir()]
    roots.extend((path for path in ROOT.iterdir() if path.is_file() and path.name not in {'.git', '.DS_Store'} and (not path.name.startswith('.env') or path.name == '.env.example')))
    for source_root in roots:
        sources = source_root.rglob('*') if source_root.is_dir() else (source_root,)
        for source in sources:
            relative = source.relative_to(ROOT)
            if any((part in excluded_parts for part in relative.parts)):
                continue
            if source.name.startswith('.env') and source.name != '.env.example':
                continue
            if source.is_symlink():
                raise AssertionError('Synthetic source fixture refuses symlinks')
            if not source.is_file():
                continue
            destination = checkout / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    subprocess.run(['git', 'init', '--initial-branch=main', str(checkout)], check=True, capture_output=True, text=True)
    _commit_synthetic_customer_source(checkout, 'Synthetic customer-only test baseline')
    return checkout

def _commit_synthetic_customer_source(checkout: Path, message: str) -> None:
    environment = {**os.environ, 'GIT_AUTHOR_NAME': 'Public Candidate Test Fixture', 'GIT_AUTHOR_EMAIL': 'fixture@example.invalid', 'GIT_COMMITTER_NAME': 'Public Candidate Test Fixture', 'GIT_COMMITTER_EMAIL': 'fixture@example.invalid'}
    subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'add', '--all'], cwd=checkout, env=environment, check=True, capture_output=True, text=True)
    subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'commit', '--no-gpg-sign', '-m', message], cwd=checkout, env=environment, check=True, capture_output=True, text=True)

def test_bundle_refuses_private_source_head_before_creating_output(tmp_path: Path) -> None:
    checkout = _isolated_customer_git_checkout(tmp_path)
    private_marker = checkout / 'operations-contracts' / 'private-marker.txt'
    private_marker.parent.mkdir()
    private_marker.write_text('Synthetic private marker; no original private data.\n')
    subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'add', '--force', '--', str(private_marker.relative_to(checkout))], cwd=checkout, check=True, capture_output=True, text=True)
    _commit_synthetic_customer_source(checkout, 'Synthetic private source boundary')
    output = tmp_path / 'refused-bundle'
    completed = subprocess.run(['bash', str(checkout / 'scripts' / 'cloud-private-preprod.sh'), 'bundle', str(output)], cwd=checkout, capture_output=True, text=True, check=False)
    assert completed.returncode != 0
    assert 'PUBLIC_BUNDLE_REQUIRES_CLEAN_CUSTOMER_SOURCE' in completed.stderr
    assert 'public bundle refuses private history in source HEAD' in completed.stderr
    assert not output.exists()


def _assert_bundle_refuses_tracked_sensitive_diff(tmp_path: Path, filename: str) -> None:
    checkout = _isolated_customer_git_checkout(tmp_path)
    sensitive = checkout / filename
    sensitive.write_text("SYNTHETIC_PUBLIC_PREP_TEST=baseline\n")
    subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "add", "--force", "--", filename],
        cwd=checkout, check=True, capture_output=True, text=True,
    )
    _commit_synthetic_customer_source(checkout, "Synthetic excluded-path baseline")
    sensitive.write_text("SYNTHETIC_PUBLIC_PREP_TEST=changed\n")
    output = tmp_path / "refused-sensitive-diff-bundle"

    completed = subprocess.run(
        ["bash", str(checkout / "scripts" / "cloud-private-preprod.sh"), "bundle", str(output)],
        cwd=checkout, capture_output=True, text=True, check=False,
    )

    assert completed.returncode == 2
    assert "PUBLIC_BUNDLE_REQUIRES_CLEAN_CUSTOMER_SOURCE" in completed.stderr
    assert not output.exists()


def test_bundle_refuses_tracked_environment_diff_before_creating_output(tmp_path: Path) -> None:
    _assert_bundle_refuses_tracked_sensitive_diff(tmp_path, ".env")


def test_bundle_refuses_tracked_private_key_diff_before_creating_output(tmp_path: Path) -> None:
    _assert_bundle_refuses_tracked_sensitive_diff(tmp_path, "synthetic-fixture.pem")
