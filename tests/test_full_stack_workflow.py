import base64
import json
import os
import re
import shlex
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "full-stack-smoke.yml"
VALIDATION_WORKFLOW = ROOT / ".github" / "workflows" / "validation.yml"
DIFY_SCRIPT = ROOT / "scripts" / "dify-dev.sh"
DEV_STACK_SCRIPT = ROOT / "scripts" / "dev-stack.sh"
DIFY_RUNTIME_COMPATIBILITY = ROOT / "scripts" / "dify-runtime-compatibility.py"
PRODUCT_MANUAL_UPLOAD_SMOKE = ROOT / "scripts" / "product-manual-upload-smoke.py"
PRODUCT_GOOGLE_DRIVE_DEMO = ROOT / "scripts" / "product-google-drive-demo.py"
CLOUD_PRIVATE_PREPROD = ROOT / "scripts" / "cloud-private-preprod.sh"
NORMALIZER_ARTIFACT_PROVISIONER = (
    ROOT / "gateway" / "app" / "normalizer_artifact_provisioner.py"
)
DIFY_RUNTIME_BOOTSTRAP = ROOT / "gateway" / "app" / "dify_runtime_bootstrap_adapter.py"
DIFY_COMPOSE_OVERRIDE = ROOT / "deploy" / "cloud-private" / "dify.compose.override.yaml"
PGQUEUER_SCHEMA_SCRIPT = ROOT / "scripts" / "pgqueuer-schema.sh"
LINE_ACCOUNT_LINK_E2E = ROOT / "web" / "e2e" / "line-account-link.spec.ts"
FULL_STACK_RUNNER_PREPARATION = ROOT / "scripts" / "prepare-full-stack-runner.sh"
WORKER_DOCKERFILE = ROOT / "gateway" / "Dockerfile.worker"
COMPOSE = ROOT / "deploy" / "cloud-private" / "compose.dev.yaml"
RUNTIME_INGESTION_WORKER = ROOT / "gateway" / "app" / "pgqueuer_runtime.py"
DOCUMENT_CLEANUP_WORKER = ROOT / "gateway" / "app" / "document_cleanup_worker.py"
EXPECTED_RUNNER_CLEANUP_COMMAND = [
    "sudo",
    "rm",
    "-rf",
    "--",
    "/usr/local/lib/android",
    "/usr/share/dotnet",
    "/usr/local/.ghcup",
    "/opt/hostedtoolcache/CodeQL",
]


def _full_stack_runner_preparation_text() -> str:
    assert FULL_STACK_RUNNER_PREPARATION.is_file(), (
        "missing repository-owned full-stack runner preparation script"
    )
    return FULL_STACK_RUNNER_PREPARATION.read_text(encoding="utf-8")


def _shell_logical_commands(script: str) -> list[list[str]]:
    commands = []
    continued = ""
    for raw_line in script.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        continued = f"{continued} {line}".strip()
        if continued.endswith("\\"):
            continued = continued.removesuffix("\\").rstrip()
            continue
        commands.append(shlex.split(continued, comments=True, posix=True))
        continued = ""
    assert not continued
    return commands


def _runner_rm_commands(script: str) -> list[list[str]]:
    return [
        command
        for command in _shell_logical_commands(script)
        if any(Path(token).name == "rm" for token in command)
    ]


def _workflow_named_step(workflow: str, name: str) -> str:
    prefix = f"      - name: {name}\n"
    assert workflow.count(prefix) == 1
    start = workflow.index(prefix)
    next_step = workflow.find("\n      - ", start + len(prefix))
    assert next_step != -1
    return workflow[start:next_step]


def _compose_service_block(name: str, next_name: str) -> str:
    compose = COMPOSE.read_text(encoding="utf-8")
    start = compose.index(f"  {name}:\n")
    end = compose.index(f"  {next_name}:\n", start)
    return compose[start:end]


def _compose_list_command(service: str, next_service: str) -> list[str]:
    block = _compose_service_block(service, next_service)
    command_start = block.index("    command:\n") + len("    command:\n")
    command = []
    for line in block[command_start:].splitlines():
        if not line.startswith("      - "):
            break
        token = shlex.split(line.removeprefix("      - "), posix=True)
        assert len(token) == 1
        command.append(token[0])
    return command


def _cli_flag_int(command: list[str], flag: str) -> int:
    assert command.count(flag) == 1
    return int(command[command.index(flag) + 1])


def _dev_stack_worker_liveness_branch() -> str:
    script = DEV_STACK_SCRIPT.read_text(encoding="utf-8")
    assert "  worker-liveness)\n" in script
    start = script.index("  worker-liveness)\n")
    end = script.index("  *)\n", start)
    return script[start:end]


def _worker_liveness_helper_text() -> str:
    script = DEV_STACK_SCRIPT.read_text(encoding="utf-8")
    start = script.index("verify_worker_liveness() {\n")
    end = script.index("\n}\n\ncase ", start) + len("\n}")
    return script[start:end]


def _worker_liveness_mock_environment(
    trace_file: Path,
    **environment_overrides: str,
) -> dict[str, str]:
    environment = {
        "TRACE_FILE": str(trace_file),
        "MOCK_WORKER_ID": "worker-container-id",
        "MOCK_WORKER_IDS": "worker-container-id",
        "MOCK_WORKER_PS_EXIT": "0",
        "MOCK_WORKER_INSPECT_OUTPUT": "running 0",
        "MOCK_WORKER_INSPECT_EXIT": "0",
        "MOCK_CLEANUP_ID": "cleanup-worker-container-id",
        "MOCK_CLEANUP_IDS": "cleanup-worker-container-id",
        "MOCK_CLEANUP_PS_EXIT": "0",
        "MOCK_CLEANUP_INSPECT_OUTPUT": "running 0",
        "MOCK_CLEANUP_INSPECT_EXIT": "0",
        "MOCK_MODEL_PROVIDER_ADMIN_ID": "model-provider-admin-worker-container-id",
        "MOCK_MODEL_PROVIDER_ADMIN_IDS": "model-provider-admin-worker-container-id",
        "MOCK_MODEL_PROVIDER_ADMIN_PS_EXIT": "0",
        "MOCK_MODEL_PROVIDER_ADMIN_INSPECT_OUTPUT": "running 0",
        "MOCK_MODEL_PROVIDER_ADMIN_INSPECT_EXIT": "0",
    }
    environment.update(environment_overrides)
    return environment


def _run_worker_liveness(
    tmp_path: Path,
    **environment_overrides: str,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    trace_file = tmp_path / "worker-liveness.trace"
    environment = _worker_liveness_mock_environment(
        trace_file,
        **environment_overrides,
    )
    mocks = r'''
ai_box_compose() {
  if [[ "$#" -ne 4 || "$1" != "ps" || "$2" != "--all" || "$3" != "-q" ]]; then
    echo "Unexpected Compose invocation in worker-liveness test." >&2
    return 97
  fi

  local service="$4"
  printf 'ps:%s\n' "${service}" >> "${TRACE_FILE}"
  case "${service}" in
    worker)
      if [[ "${MOCK_WORKER_PS_EXIT}" -ne 0 ]]; then
        return "${MOCK_WORKER_PS_EXIT}"
      fi
      printf '%s' "${MOCK_WORKER_IDS}"
      ;;
    cleanup-worker)
      if [[ "${MOCK_CLEANUP_PS_EXIT}" -ne 0 ]]; then
        return "${MOCK_CLEANUP_PS_EXIT}"
      fi
      printf '%s' "${MOCK_CLEANUP_IDS}"
      ;;
    model-provider-admin-worker)
      if [[ "${MOCK_MODEL_PROVIDER_ADMIN_PS_EXIT}" -ne 0 ]]; then
        return "${MOCK_MODEL_PROVIDER_ADMIN_PS_EXIT}"
      fi
      printf '%s' "${MOCK_MODEL_PROVIDER_ADMIN_IDS}"
      ;;
    *)
      echo "Unexpected service in worker-liveness test." >&2
      return 96
      ;;
  esac
}

docker() {
  if [[ "$#" -ne 4 || "$1" != "inspect" || "$2" != "--format" || "$3" != '{{.State.Status}} {{.RestartCount}}' ]]; then
    echo "Unexpected Docker invocation in worker-liveness test." >&2
    return 95
  fi

  local container_id="$4"
  local inspect_exit inspect_output
  printf 'inspect:%s\n' "${container_id}" >> "${TRACE_FILE}"
  case "${container_id}" in
    "${MOCK_WORKER_ID}")
      inspect_exit="${MOCK_WORKER_INSPECT_EXIT}"
      inspect_output="${MOCK_WORKER_INSPECT_OUTPUT}"
      ;;
    "${MOCK_CLEANUP_ID}")
      inspect_exit="${MOCK_CLEANUP_INSPECT_EXIT}"
      inspect_output="${MOCK_CLEANUP_INSPECT_OUTPUT}"
      ;;
    "${MOCK_MODEL_PROVIDER_ADMIN_ID}")
      inspect_exit="${MOCK_MODEL_PROVIDER_ADMIN_INSPECT_EXIT}"
      inspect_output="${MOCK_MODEL_PROVIDER_ADMIN_INSPECT_OUTPUT}"
      ;;
    *)
      echo "Unexpected container in worker-liveness test." >&2
      return 94
      ;;
  esac

  if [[ "${inspect_exit}" -ne 0 ]]; then
    return "${inspect_exit}"
  fi
  printf '%s\n' "${inspect_output}"
}
'''
    script = (
        "set -euo pipefail\n"
        + mocks
        + "\n"
        + _worker_liveness_helper_text()
        + "\nverify_worker_liveness\n"
    )
    result = subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    trace = trace_file.read_text(encoding="utf-8").splitlines() if trace_file.exists() else []
    return result, trace


def _run_worker_liveness_cli(
    tmp_path: Path,
    **environment_overrides: str,
) -> tuple[subprocess.CompletedProcess[str], list[str], Path]:
    isolated_root = tmp_path / "isolated-repo"
    scripts_dir = isolated_root / "scripts"
    deploy_dir = isolated_root / "deploy" / "cloud-private"
    mock_bin = isolated_root / "mock-bin"
    scripts_dir.mkdir(parents=True)
    deploy_dir.mkdir(parents=True)
    mock_bin.mkdir(parents=True)

    isolated_script = scripts_dir / "dev-stack.sh"
    isolated_script.write_text(
        DEV_STACK_SCRIPT.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    isolated_script.chmod(0o700)

    master_key = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
    isolated_env = isolated_root / ".env"
    isolated_env.write_text(
        "\n".join(
            [
                "POSTGRES_PASSWORD=isolated-postgres-password",
                "BOOTSTRAP_TOKEN=" + "b" * 48,
                f"SECRETSTORE_MASTER_KEY={master_key}",
                "KC_BOOTSTRAP_ADMIN_PASSWORD=isolated-keycloak-password",
                "DIFY_SMOKE_ADMIN_PASSWORD=" + "DifySmokePassword9_" * 3,
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (isolated_root / "deploy" / "runtime.env").write_text("\n", encoding="utf-8")
    (deploy_dir / "compose.dev.yaml").write_text("services: {}\n", encoding="utf-8")

    mock_docker = mock_bin / "docker"
    mock_docker.write_text(
        r'''#!/usr/bin/env bash
set -euo pipefail

if [[ "${1:-}" == "compose" ]]; then
  shift
  while [[ "$#" -gt 0 && "$1" != "ps" ]]; do
    shift
  done
  if [[ "$#" -ne 4 || "$1" != "ps" || "$2" != "--all" || "$3" != "-q" ]]; then
    echo "Unexpected Compose invocation in worker-liveness CLI test." >&2
    exit 97
  fi

  service="$4"
  printf 'ps:%s\n' "${service}" >> "${TRACE_FILE}"
  case "${service}" in
    worker)
      if [[ "${MOCK_WORKER_PS_EXIT}" -ne 0 ]]; then
        exit "${MOCK_WORKER_PS_EXIT}"
      fi
      printf '%s' "${MOCK_WORKER_IDS}"
      ;;
    cleanup-worker)
      if [[ "${MOCK_CLEANUP_PS_EXIT}" -ne 0 ]]; then
        exit "${MOCK_CLEANUP_PS_EXIT}"
      fi
      printf '%s' "${MOCK_CLEANUP_IDS}"
      ;;
    model-provider-admin-worker)
      if [[ "${MOCK_MODEL_PROVIDER_ADMIN_PS_EXIT}" -ne 0 ]]; then
        exit "${MOCK_MODEL_PROVIDER_ADMIN_PS_EXIT}"
      fi
      printf '%s' "${MOCK_MODEL_PROVIDER_ADMIN_IDS}"
      ;;
    *)
      exit 96
      ;;
  esac
elif [[ "${1:-}" == "inspect" ]]; then
  if [[ "$#" -ne 4 || "$2" != "--format" || "$3" != '{{.State.Status}} {{.RestartCount}}' ]]; then
    echo "Unexpected Docker invocation in worker-liveness CLI test." >&2
    exit 95
  fi

  container_id="$4"
  printf 'inspect:%s\n' "${container_id}" >> "${TRACE_FILE}"
  case "${container_id}" in
    "${MOCK_WORKER_ID}")
      inspect_exit="${MOCK_WORKER_INSPECT_EXIT}"
      inspect_output="${MOCK_WORKER_INSPECT_OUTPUT}"
      ;;
    "${MOCK_CLEANUP_ID}")
      inspect_exit="${MOCK_CLEANUP_INSPECT_EXIT}"
      inspect_output="${MOCK_CLEANUP_INSPECT_OUTPUT}"
      ;;
    "${MOCK_MODEL_PROVIDER_ADMIN_ID}")
      inspect_exit="${MOCK_MODEL_PROVIDER_ADMIN_INSPECT_EXIT}"
      inspect_output="${MOCK_MODEL_PROVIDER_ADMIN_INSPECT_OUTPUT}"
      ;;
    *)
      exit 94
      ;;
  esac

  if [[ "${inspect_exit}" -ne 0 ]]; then
    exit "${inspect_exit}"
  fi
  printf '%s\n' "${inspect_output}"
else
  echo "Unexpected Docker command in worker-liveness CLI test." >&2
  exit 93
fi
''',
        encoding="utf-8",
    )
    mock_docker.chmod(0o700)

    trace_file = tmp_path / "worker-liveness-cli.trace"
    environment = _worker_liveness_mock_environment(
        trace_file,
        **environment_overrides,
    )
    environment["PATH"] = f"{mock_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"
    result = subprocess.run(
        ["/bin/bash", str(isolated_script), "worker-liveness"],
        cwd=isolated_root,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    trace = trace_file.read_text(encoding="utf-8").splitlines() if trace_file.exists() else []
    return result, trace, isolated_env


def test_full_stack_readiness_has_one_bounded_wait_budget() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert text.count("for attempt in") == 1
    assert "seq 1 120" not in text
    assert "api/v1/version" in text
    assert "api/v1/health" in text
    assert "api/v1/runtime/health" in text
    assert "runtime['checks']['dify'] is True" in text
    assert "runtime['checks']['model_compliance'] is False" in text
    assert "runtime['status'] == 'DEGRADED'" in text


def test_pgqueuer_worker_supervisors_respect_upstream_two_times_batch_invariant() -> None:
    dockerfile = WORKER_DOCKERFILE.read_text(encoding="utf-8")
    cmd_match = re.search(r"(?m)^CMD (\[.*\])$", dockerfile)
    assert cmd_match is not None
    ingestion_command = json.loads(cmd_match.group(1))
    cleanup_command = _compose_list_command("cleanup-worker", "web")
    model_provider_admin_command = _compose_list_command(
        "model-provider-admin-worker",
        "web",
    )

    for command in (
        ingestion_command,
        cleanup_command,
        model_provider_admin_command,
    ):
        batch_size = _cli_flag_int(command, "--batch-size")
        max_concurrent_tasks = _cli_flag_int(command, "--max-concurrent-tasks")
        assert batch_size == 1
        assert max_concurrent_tasks == 2
        assert max_concurrent_tasks >= 2 * batch_size
        assert "--restart-on-failure" in command

    for source in (RUNTIME_INGESTION_WORKER, DOCUMENT_CLEANUP_WORKER):
        worker = source.read_text(encoding="utf-8")
        assert re.search(r"@pgqueuer\.entrypoint\([\s\S]*?concurrency_limit=1,", worker)


def test_worker_liveness_checks_both_exact_compose_containers_fail_closed() -> None:
    script = DEV_STACK_SCRIPT.read_text(encoding="utf-8")
    branch = _dev_stack_worker_liveness_branch()
    helper = _worker_liveness_helper_text()

    assert 'for service in worker cleanup-worker model-provider-admin-worker; do' in script
    assert 'ai_box_compose ps --all -q "${service}"' in script
    assert 'if [[ "${container_count}" -ne 1 ]]; then' in script
    assert (
        "docker inspect --format '{{.State.Status}} {{.RestartCount}}' "
        '"${container_id}"'
    ) in script
    assert 'if [[ "${inspect_state}" != "running 0" ]]; then' in script
    failure_guards = [
        'if ! container_ids="$(ai_box_compose ps --all -q "${service}")"; then',
        'if [[ "${container_count}" -ne 1 ]]; then',
        (
            "if ! inspect_state=\"$(docker inspect --format "
            "'{{.State.Status}} {{.RestartCount}}' \"${container_id}\")\"; then"
        ),
        'if [[ "${inspect_state}" != "running 0" ]]; then',
    ]
    for guard in failure_guards:
        guard_start = helper.index(guard)
        guard_end = helper.index("\n    fi", guard_start)
        assert "return 1" in helper[guard_start:guard_end]
    assert branch == (
        "  worker-liveness)\n"
        "    require_env\n"
        "    verify_worker_liveness\n"
        "    ;;\n"
    )
    assert "worker-liveness" in script[script.index("Usage:") :]


def test_worker_liveness_dynamic_success_queries_and_inspects_both_workers(
    tmp_path: Path,
) -> None:
    result, trace = _run_worker_liveness(tmp_path)

    assert result.returncode == 0
    assert result.stdout == "AI Box background workers are running without restarts.\n"
    assert result.stderr == ""
    assert trace == [
        "ps:worker",
        "inspect:worker-container-id",
        "ps:cleanup-worker",
        "inspect:cleanup-worker-container-id",
        "ps:model-provider-admin-worker",
        "inspect:model-provider-admin-worker-container-id",
    ]


def test_worker_liveness_dynamic_compose_failure_is_fail_closed(tmp_path: Path) -> None:
    result, trace = _run_worker_liveness(tmp_path, MOCK_WORKER_PS_EXIT="9")

    assert result.returncode != 0
    assert "unable to resolve its Compose container" in result.stderr
    assert trace == ["ps:worker"]


def test_worker_liveness_dynamic_missing_container_is_fail_closed(tmp_path: Path) -> None:
    result, trace = _run_worker_liveness(tmp_path, MOCK_WORKER_IDS="")

    assert result.returncode != 0
    assert "expected exactly one Compose container" in result.stderr
    assert trace == ["ps:worker"]


def test_worker_liveness_dynamic_multiple_containers_are_fail_closed(tmp_path: Path) -> None:
    result, trace = _run_worker_liveness(
        tmp_path,
        MOCK_WORKER_IDS="worker-container-id\nunexpected-second-container-id",
    )

    assert result.returncode != 0
    assert "expected exactly one Compose container" in result.stderr
    assert trace == ["ps:worker"]


def test_worker_liveness_dynamic_inspect_failure_is_fail_closed(tmp_path: Path) -> None:
    result, trace = _run_worker_liveness(tmp_path, MOCK_WORKER_INSPECT_EXIT="8")

    assert result.returncode != 0
    assert "unable to inspect its container state" in result.stderr
    assert trace == ["ps:worker", "inspect:worker-container-id"]


def test_worker_liveness_dynamic_non_running_container_is_fail_closed(tmp_path: Path) -> None:
    result, trace = _run_worker_liveness(
        tmp_path,
        MOCK_WORKER_INSPECT_OUTPUT="exited 0",
    )

    assert result.returncode != 0
    assert "container is not running without restarts" in result.stderr
    assert trace == ["ps:worker", "inspect:worker-container-id"]


def test_worker_liveness_dynamic_restarted_container_is_fail_closed(tmp_path: Path) -> None:
    result, trace = _run_worker_liveness(
        tmp_path,
        MOCK_WORKER_INSPECT_OUTPUT="running 1",
    )

    assert result.returncode != 0
    assert "container is not running without restarts" in result.stderr
    assert trace == ["ps:worker", "inspect:worker-container-id"]


def test_worker_liveness_dynamic_missing_cleanup_worker_is_fail_closed(
    tmp_path: Path,
) -> None:
    result, trace = _run_worker_liveness(tmp_path, MOCK_CLEANUP_IDS="")

    assert result.returncode != 0
    assert "expected exactly one Compose container" in result.stderr
    assert trace == [
        "ps:worker",
        "inspect:worker-container-id",
        "ps:cleanup-worker",
    ]


def test_worker_liveness_dynamic_cleanup_compose_failure_is_fail_closed(
    tmp_path: Path,
) -> None:
    result, trace = _run_worker_liveness(tmp_path, MOCK_CLEANUP_PS_EXIT="7")

    assert result.returncode != 0
    assert "unable to resolve its Compose container" in result.stderr
    assert trace == [
        "ps:worker",
        "inspect:worker-container-id",
        "ps:cleanup-worker",
    ]


def test_worker_liveness_cli_runs_success_path_through_exact_case_branch(
    tmp_path: Path,
) -> None:
    result, trace, isolated_env = _run_worker_liveness_cli(tmp_path)

    assert result.returncode == 0
    assert result.stdout == "AI Box background workers are running without restarts.\n"
    assert result.stderr == ""
    assert isolated_env.stat().st_mode & 0o777 == 0o600
    assert trace == [
        "ps:worker",
        "inspect:worker-container-id",
        "ps:cleanup-worker",
        "inspect:cleanup-worker-container-id",
        "ps:model-provider-admin-worker",
        "inspect:model-provider-admin-worker-container-id",
    ]


def test_worker_liveness_cli_propagates_helper_failure_as_nonzero(
    tmp_path: Path,
) -> None:
    result, trace, isolated_env = _run_worker_liveness_cli(
        tmp_path,
        MOCK_WORKER_PS_EXIT="9",
    )

    assert result.returncode != 0
    assert result.stdout == ""
    assert "unable to resolve its Compose container" in result.stderr
    assert isolated_env.stat().st_mode & 0o777 == 0o600
    assert trace == ["ps:worker"]


def test_full_stack_worker_liveness_runs_after_probes_before_final_status() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    liveness = "if ! bash scripts/dev-stack.sh worker-liveness; then"
    final_status = "bash scripts/dev-stack.sh status"

    assert liveness in workflow
    positions = [
        workflow.index("bash scripts/dev-stack.sh runtime-compatibility"),
        workflow.index("python3 scripts/verify-line-account-link-edge.py"),
        workflow.index("npx playwright test e2e/line-account-link.spec.ts --grep '@caddy'"),
        workflow.index("aibox-stack-logs-after-callback.txt"),
        workflow.index(liveness),
        workflow.rindex(final_status),
    ]
    assert positions == sorted(positions)
    assert workflow.count(liveness) == 1


def test_full_stack_worker_liveness_failure_prints_bounded_logs_then_exits() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    liveness = "if ! bash scripts/dev-stack.sh worker-liveness; then"
    assert liveness in workflow
    start = workflow.index(liveness)
    end = workflow.index("\n          fi", start) + len("\n          fi")
    failure_branch = workflow[start:end]

    assert failure_branch == (
        "if ! bash scripts/dev-stack.sh worker-liveness; then\n"
        "            bash scripts/dev-stack.sh logs || true\n"
        "            exit 1\n"
        "          fi"
    )
    assert 'ai_box_compose logs --tail=200' in DEV_STACK_SCRIPT.read_text(encoding="utf-8")
    assert 'compose logs --tail=200' in DIFY_SCRIPT.read_text(encoding="utf-8")


def test_full_stack_runner_cleanup_is_guarded_to_github_ubuntu24_linux() -> None:
    script = _full_stack_runner_preparation_text()
    expected_prefix = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "",
        (
            'if [[ "${GITHUB_ACTIONS:-}" != "true" '
            '|| "${RUNNER_OS:-}" != "Linux" '
            '|| "${ImageOS:-}" != "ubuntu24" '
            '|| "${RUNNER_ENVIRONMENT:-}" != "github-hosted" ]]; then'
        ),
        '  echo "Refusing to clean disk outside the GitHub-hosted ubuntu-24.04 Linux runner." >&2',
        "  exit 64",
        "fi",
    ]

    assert script.splitlines()[: len(expected_prefix)] == expected_prefix
    assert script.count("exit 64") == 1
    assert script.index("\nfi\n") < script.index("sudo rm -rf --")


def test_full_stack_runner_cleanup_requires_github_hosted_environment_guard() -> None:
    script = _full_stack_runner_preparation_text()
    runner_environment_guard = (
        '"${RUNNER_ENVIRONMENT:-}" != "github-hosted"'
    )

    assert script.count(runner_environment_guard) == 1
    assert script.index(runner_environment_guard) < script.index("exit 64")
    assert script.index("exit 64") < script.index("sudo rm -rf --")


def test_full_stack_runner_cleanup_uses_exact_literal_allowlist() -> None:
    script = _full_stack_runner_preparation_text()

    assert _runner_rm_commands(script) == [EXPECTED_RUNNER_CLEANUP_COMMAND]


def test_full_stack_runner_cleanup_forbids_other_sudo_and_delete_primitives() -> None:
    script = _full_stack_runner_preparation_text()
    commands = _shell_logical_commands(script)
    sudo_commands = [
        command
        for command in commands
        if any(Path(token).name == "sudo" for token in command)
    ]
    forbidden_command_names = {
        "bash",
        "dash",
        "eval",
        "find",
        "rmdir",
        "sh",
        "unlink",
        "xargs",
        "zsh",
    }

    assert sudo_commands == [EXPECTED_RUNNER_CLEANUP_COMMAND]
    assert all(
        not any(Path(token).name in forbidden_command_names for token in command)
        for command in commands
    )


def test_full_stack_runner_cleanup_rejects_broad_or_dynamic_targets() -> None:
    script = _full_stack_runner_preparation_text()
    rm_commands = _runner_rm_commands(script)
    assert len(rm_commands) == 1
    targets = rm_commands[0][4:]
    forbidden_targets = {
        "/",
        "/usr",
        "/usr/local",
        "/usr/share",
        "/opt",
        "/opt/hostedtoolcache",
    }

    assert forbidden_targets.isdisjoint(targets)
    assert all("$" not in target for target in targets)
    assert all(not any(character in target for character in "*?[") for target in targets)


def test_full_stack_runner_cleanup_requires_20_gib_free_after_cleanup() -> None:
    script = _full_stack_runner_preparation_text()
    cleanup_index = script.index("sudo rm -rf --")
    after_label = 'echo "Root filesystem after runner cleanup:"'
    threshold = "readonly MINIMUM_AVAILABLE_KIB=$((20 * 1024 * 1024))"
    available_assignment = "available_kib=\"$(df -Pk / | awk 'NR == 2 { print $4 }')\""
    comparison = "if (( available_kib < MINIMUM_AVAILABLE_KIB )); then"
    assignments = re.findall(r"(?m)^[ \t]*available_kib[ \t]*=.*$", script)

    assert threshold in script
    assert script.count("df -Pk /") == 3
    assert assignments == [available_assignment]
    assert script.index('echo "Root filesystem before runner cleanup:"') < cleanup_index
    assert cleanup_index < script.index(after_label) < script.index(available_assignment)
    assert script.index(available_assignment) < script.index(comparison)
    assert script.index(threshold) < script.index(comparison) < script.rindex("exit 1")


def test_full_stack_exact_checkout_step_executes_candidate_sha_equality() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert _workflow_named_step(workflow, "Verify exact candidate checkout") == (
        "      - name: Verify exact candidate checkout\n"
        "        env:\n"
        "          CANDIDATE_SHA: ${{ github.event.pull_request.head.sha || github.sha }}\n"
        '        run: test "$(git rev-parse HEAD)" = "${CANDIDATE_SHA}"'
    )


def test_full_stack_prepares_runner_before_dependencies_and_keeps_browser_install() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    exact_checkout = "Verify exact candidate checkout"
    runner_preparation = "bash scripts/prepare-full-stack-runner.sh"
    setup_node = "actions/setup-node@"
    npm_install = "npm ci --no-audit --no-fund"
    browser_install = "npx playwright install --with-deps chromium"
    stack_start = "bash scripts/dev-stack.sh up"

    positions = [
        workflow.index(exact_checkout),
        workflow.index(runner_preparation),
        workflow.index(setup_node),
        workflow.index(npm_install),
        workflow.index(browser_install),
        workflow.index(stack_start),
    ]
    assert positions == sorted(positions)


def test_failure_diagnostics_include_non_following_dify_logs() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    dify_script = DIFY_SCRIPT.read_text(encoding="utf-8")
    dev_stack_script = DEV_STACK_SCRIPT.read_text(encoding="utf-8")

    assert "bash scripts/dev-stack.sh logs" in workflow
    assert 'compose logs --tail=200' in dify_script
    assert 'bash "${ROOT_DIR}/scripts/dify-dev.sh" logs' in dev_stack_script
    assert 'logs -f --tail=200' not in dify_script
    assert 'logs -f --tail=200' not in dev_stack_script


def test_full_stack_cleanup_uses_repository_absolute_script_path() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert (
        'trap \'bash "${GITHUB_WORKSPACE}/scripts/dev-stack.sh" down || true\' EXIT'
        in workflow
    )


def test_caddy_csp_form_probe_cannot_replace_the_security_page() -> None:
    e2e = LINE_ACCOUNT_LINK_E2E.read_text(encoding="utf-8")
    start = "// CADDY_CSP_FORM_PROBE_START"
    end = "// CADDY_CSP_FORM_PROBE_END"
    assert e2e.count(start) == 1
    assert e2e.count(end) == 1
    start_index = e2e.index(start)
    end_index = e2e.index(end)
    assert start_index < end_index
    caddy_probe = e2e[start_index + len(start) : end_index]

    evidence = [
        'context.on("request"',
        '"forbidden.example"',
        '"/caddy-frame-probe"',
        'form.target = "_blank";',
        'submit.textContent = "Caddy CSP form probe";',
        'page.waitForEvent("popup", { timeout: 500 })',
        'page.getByRole("button", { name: "Caddy CSP form probe" }).click()',
        "await caddyPopupPromise",
        "await caddyPopup.close();",
        "expect(forbiddenRequests).toEqual([]);",
        r"await expect(page).toHaveURL(/\/line\/account-link\/result\?status=restart$/u);",
        "caddyCspFormProbeCompleted = true;",
    ]
    positions = []
    for fragment in evidence:
        assert fragment in caddy_probe, f"missing Caddy CSP evidence: {fragment}"
        positions.append(caddy_probe.index(fragment))
    assert positions == sorted(positions)
    assert "form.submit();" not in caddy_probe
    declaration = "let caddyCspFormProbeCompleted = false;"
    completion = "expect(caddyCspFormProbeCompleted).toBe(true);"
    assert e2e.index(declaration) < start_index
    assert e2e.index(completion) > end_index


def test_dify_plugin_debug_port_keeps_internal_port_numeric() -> None:
    dify_script = DIFY_SCRIPT.read_text(encoding="utf-8")
    validation = VALIDATION_WORKFLOW.read_text(encoding="utf-8")

    assert 'EXPOSE_PLUGIN_DEBUGGING_PORT "5003"' in dify_script
    assert 'EXPOSE_PLUGIN_DEBUGGING_PORT "127.0.0.1:' not in dify_script
    assert 'DIFY_COMPOSE_OVERRIDE' in dify_script
    assert DIFY_COMPOSE_OVERRIDE.is_file()

    override = DIFY_COMPOSE_OVERRIDE.read_text(encoding="utf-8")
    assert "ports: !override" in override
    assert "host_ip: 127.0.0.1" in override
    assert "published: \"${DIFY_PLUGIN_DEBUGGING_PORT:-5003}\"" in override
    assert "target: 5003" in override
    assert 'EXPOSE_PLUGIN_DEBUGGING_PORT "5003"' in validation
    assert (
        'grep -Fq \'set_env_value "${DIFY_ENV_FILE}" '
        'EXPOSE_PLUGIN_DEBUGGING_PORT "127.0.0.1:${DIFY_PLUGIN_DEBUGGING_PORT}"\''
        not in validation
    )
    assert "deploy/cloud-private/dify.compose.override.yaml" in validation


def test_full_stack_runs_fixed_dify_runtime_adapter_probe_without_browser() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    dev_stack = DEV_STACK_SCRIPT.read_text(encoding="utf-8")
    probe = DIFY_RUNTIME_COMPATIBILITY.read_text(encoding="utf-8")
    bootstrap = DIFY_RUNTIME_BOOTSTRAP.read_text(encoding="utf-8")

    assert "bash scripts/dev-stack.sh runtime-compatibility" in workflow
    assert workflow.index("bash scripts/dev-stack.sh runtime-compatibility") > workflow.index(
        "assert runtime['checks']['model_compliance'] is False"
    )
    assert "DIFY_COMPAT_BASE_URL=http://api:5001" in dev_stack
    assert 'aibox-api python - < "${ROOT_DIR}/scripts/dify-runtime-compatibility.py"' in dev_stack
    assert "if ! bash scripts/dev-stack.sh runtime-compatibility; then" in workflow
    assert "DifyConsoleBootstrapClient" in probe
    assert "DifyRuntimeBootstrapAdapter" in probe
    assert "console.ensure_dataset_service_token()" in probe
    assert "console.mint_dataset_service_token()" not in probe
    assert "/console/api/setup" in bootstrap
    assert "/console/api/datasets/api-keys" in bootstrap
    assert '"/v1/datasets"' in bootstrap
    assert "aibox_runtime_mapping_id" not in probe
    assert "aibox_runtime_mapping_id" in bootstrap
    assert "playwright" not in (probe + bootstrap).lower()
    assert "chromium" not in (probe + bootstrap).lower()


def test_full_stack_runs_real_product_manual_upload_to_ready_probe() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    dev_stack = DEV_STACK_SCRIPT.read_text(encoding="utf-8")
    preprod = CLOUD_PRIVATE_PREPROD.read_text(encoding="utf-8")
    assert PRODUCT_MANUAL_UPLOAD_SMOKE.is_file(), (
        "missing Product-level Manual Upload full-stack smoke probe"
    )
    probe = PRODUCT_MANUAL_UPLOAD_SMOKE.read_text(encoding="utf-8")

    command = "bash scripts/dev-stack.sh product-manual-upload-smoke"
    compatibility = "bash scripts/dev-stack.sh runtime-compatibility"
    liveness = "if ! bash scripts/dev-stack.sh worker-liveness; then"
    assert command in workflow
    assert workflow.index(command) > workflow.index(compatibility)
    assert workflow.index(command) < workflow.index(liveness)
    assert "  product-manual-upload-smoke)\n" in dev_stack
    assert (
        'aibox-api python - < "${ROOT_DIR}/scripts/product-manual-upload-smoke.py"'
        in dev_stack
    )
    assert "run_demo_upload_probe()" in preprod
    assert 'local tenant_id="${AI_BOX_DEMO_TENANT_ID:-}"' in preprod
    assert 'local deployment_id="${AI_BOX_DEMO_DEPLOYMENT_ID:-}"' in preprod
    assert '-e AI_BOX_DEMO_TENANT_ID="${tenant_id}"' in preprod
    assert '-e AI_BOX_DEMO_DEPLOYMENT_ID="${deployment_id}"' in preprod
    assert '-e AI_BOX_SOURCE_COMMIT_SHA="${source_commit_sha}"' in preprod
    assert "    run_demo_upload_probe\n" in preprod

    for required_contract in (
        "ManualUploadService.create",
        "LocalOriginalFileStore",
        "PgQueuerBackgroundJobDispatcher",
        "Deployment(",
        "deployment_mode=settings.deployment_mode",
        'compliance_profile="STANDARD"',
        "DocumentVersion",
        "KnowledgeRuntimeMapping",
        "CitationEvidenceMapping",
        "SecureRetrievalService.retrieve",
        "DifyRetrievalAdapterProvider",
        "KnowledgeScopeDecision.AUTHORIZED",
        "active_document_version_id",
        "last_validated_at",
        "content_hash",
        "build_demo_fixtures",
        "DifyAnswerWorkflowProvider",
        "ConversationQueryService.execute",
        "ManualUploadService.create_version",
        "ManualUploadCleanupService.request",
        "document.cleanup_succeeded",
        "canonical_demo_receipt",
    ):
        assert required_contract in probe

    assert "DifyKnowledgeRuntimeAdapter" not in probe
    assert "RuntimeIngestionService.process" not in probe
    assert ".ingest(" not in probe
    assert "TRUNCATE" not in probe.upper()
    assert "time.sleep(" in probe


def test_preprod_exposes_bounded_google_drive_demo_runner_without_ci_secret_input() -> None:
    preprod = CLOUD_PRIVATE_PREPROD.read_text(encoding="utf-8")
    assert PRODUCT_GOOGLE_DRIVE_DEMO.is_file()
    probe = PRODUCT_GOOGLE_DRIVE_DEMO.read_text(encoding="utf-8")

    assert "run_demo_google_drive_probe()" in preprod
    assert "  product-google-drive-demo)\n" in preprod
    assert (
        'worker python - < "${ROOT_DIR}/scripts/product-google-drive-demo.py"'
        in preprod
    )
    assert "GoogleDriveSyncService.sync_once(" in probe
    assert "ConversationQueryService.execute(" in probe
    assert "DEMO-GDRIVE" in probe
    assert "product-google-drive-demo" not in WORKFLOW.read_text(encoding="utf-8")


def test_full_stack_provisions_pinned_normalizer_artifacts_through_compose() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    compose = COMPOSE.read_text(encoding="utf-8")
    worker_image = WORKER_DOCKERFILE.read_text(encoding="utf-8")
    dev_stack = DEV_STACK_SCRIPT.read_text(encoding="utf-8")

    assert NORMALIZER_ARTIFACT_PROVISIONER.is_file()
    provisioner = NORMALIZER_ARTIFACT_PROVISIONER.read_text(encoding="utf-8")
    assert "normalizer-artifacts-init:" in compose
    assert "service_completed_successfully" in compose
    assert "hashlib.sha256" in provisioner
    assert "normalizer-artifacts.json" in worker_image
    assert "snapshot_download" not in worker_image
    assert "hf_hub_download" not in worker_image
    assert "local_files_only=False" not in provisioner + worker_image
    assert "latest" not in provisioner
    assert "bash scripts/dev-stack.sh up" in workflow
    assert "snapshot_download" not in workflow
    assert "hf_hub_download" not in workflow
    assert "normalizer-artifacts-init" not in dev_stack


def test_smoke_credential_is_injected_only_for_explicit_smoke_commands() -> None:
    compose = COMPOSE.read_text(encoding="utf-8")
    dev_stack = DEV_STACK_SCRIPT.read_text(encoding="utf-8")

    assert "\n      DIFY_SMOKE_ADMIN_PASSWORD:" not in compose
    assert dev_stack.count("require_dev_secret DIFY_SMOKE_ADMIN_PASSWORD") == 3
    assert dev_stack.count("-e DIFY_SMOKE_ADMIN_PASSWORD=") == 2


def test_pgqueuer_schema_lifecycle_is_durable_and_separate_from_alembic() -> None:
    script = PGQUEUER_SCHEMA_SCRIPT.read_text(encoding="utf-8")
    assert 'QUEUE_SCHEMA="${PGQUEUER_SCHEMA:-aibox_queue}"' in script
    assert 'install --durability durable' in script
    assert 'upgrade --durability durable' in script
    assert 'verify --expect present' in script
    assert "alembic" not in script.lower()
