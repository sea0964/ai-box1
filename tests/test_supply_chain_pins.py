import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
VALIDATION_WORKFLOW = WORKFLOWS_DIR / "validation.yml"
GATEWAY_DOCKERFILE = ROOT / "gateway" / "Dockerfile"
WORKER_DOCKERFILE = ROOT / "gateway" / "Dockerfile.worker"
WEB_DOCKERFILE = ROOT / "web" / "Dockerfile.dev"
NORMALIZER_ARTIFACTS = ROOT / "gateway" / "normalizer-artifacts.json"
NORMALIZER_WORKFLOW = WORKFLOWS_DIR / "normalizer-compatibility.yml"

ACTION_PIN = re.compile(
    r"-\s+uses:\s+actions/[A-Za-z0-9_.-]+@([0-9a-f]{40})(?:\s+#\s+[^\n]+)?$"
)


def test_github_actions_are_pinned_to_immutable_commits_in_every_workflow() -> None:
    workflow_paths = sorted(WORKFLOWS_DIR.glob("*.yml"))
    assert workflow_paths

    action_lines: list[str] = []
    for path in workflow_paths:
        action_lines.extend(
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if "uses: actions/" in line
        )

    assert action_lines
    unpinned = [line for line in action_lines if not ACTION_PIN.fullmatch(line)]
    assert not unpinned, unpinned


def test_ci_postgres_service_is_pinned_by_digest() -> None:
    text = VALIDATION_WORKFLOW.read_text(encoding="utf-8")
    assert re.search(
        r"image:\s+postgres:16\.[0-9]+-bookworm@sha256:[0-9a-f]{64}",
        text,
    )
    assert "pgvector/pgvector" not in text


def test_application_base_images_are_pinned_by_digest() -> None:
    gateway_first = GATEWAY_DOCKERFILE.read_text(encoding="utf-8").splitlines()[0]
    web_first = WEB_DOCKERFILE.read_text(encoding="utf-8").splitlines()[0]

    assert re.fullmatch(r"FROM python:3\.12-slim@sha256:[0-9a-f]{64}", gateway_first)
    assert re.fullmatch(r"FROM node:22-alpine@sha256:[0-9a-f]{64}", web_first)


def test_python_images_bootstrap_fixed_pip_and_remove_it_from_runtime() -> None:
    for path in (GATEWAY_DOCKERFILE, WORKER_DOCKERFILE):
        text = path.read_text(encoding="utf-8")
        assert "pip==26.2.1" in text
        assert "pip uninstall --yes" in text
        assert text.index("pip==26.2.1") < text.index("pip uninstall --yes")


def test_worker_install_consumes_normalizer_lock_without_optional_login_or_dev() -> None:
    text = WORKER_DOCKERFILE.read_text(encoding="utf-8")
    assert "COPY pyproject.toml constraints-normalizer.txt ./" in text
    install_lines = [line.strip() for line in text.splitlines() if "uv pip install" in line]
    assert len(install_lines) == 2
    dependencies, project = install_lines
    for required in (
        "uv pip install --system",
        "--constraint constraints-normalizer.txt",
        "--torch-backend cpu",
        "--requirements pyproject.toml --extra normalizer",
    ):
        assert required in dependencies
    assert "uv pip install --system --no-deps ." in project
    assert text.index(dependencies) < text.index("COPY app ./app") < text.index(project)
    assert "dev" not in dependencies
    assert "google-oauth" not in dependencies


def test_normalizer_model_manifest_uses_immutable_revisions_and_digests() -> None:
    manifest = json.loads(NORMALIZER_ARTIFACTS.read_text(encoding="utf-8"))

    assert manifest["schema_version"] == 1
    assert manifest["layout"]["source"] == "docling-project/docling-layout-heron"
    assert manifest["layout"]["revision"] == "8f39ad3c0b4c58e9c2d2c84a38465abf757272d8"
    assert manifest["tableformer"]["source"] == "docling-project/docling-models"
    assert manifest["tableformer"]["revision"] == "fc0f2d45e2218ea24bce5045f58a389aed16dc23"
    assert manifest["tokenizer"]["source"] == "sentence-transformers/all-MiniLM-L6-v2"
    assert manifest["tokenizer"]["revision"] == "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
    assert manifest["rapidocr"]["source"] == "rapidocr"
    assert manifest["rapidocr"]["revision"] == "3.9.2"

    assert manifest["tokenizer"]["directory"] == "."
    assert manifest["layout"]["directory"] == "docling-project--docling-layout-heron"
    assert manifest["tableformer"]["directory"] == "docling-project--docling-models"
    assert manifest["rapidocr"]["directory"] == "RapidOcr"

    for artifact_name in ("layout", "tableformer", "tokenizer", "rapidocr"):
        artifact = manifest[artifact_name]
        assert artifact["directory"] == "." or re.fullmatch(
            r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*",
            artifact["directory"],
        )
        assert ".." not in artifact["directory"].split("/")
        files = artifact["files"]
        assert files
        assert all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in files.values())


def test_normalizer_compatibility_workflow_is_offline_and_isolated() -> None:
    text = NORMALIZER_WORKFLOW.read_text(encoding="utf-8")
    validation = VALIDATION_WORKFLOW.read_text(encoding="utf-8")

    assert "workflow_call:" in text
    assert "uses: ./.github/workflows/normalizer-compatibility.yml" in validation
    assert "${{ runner.temp }}" not in text
    assert 'AIBOX_NORMALIZER_TOKENIZER_ROOT=${RUNNER_TEMP}/aibox-tokenizer' in text
    assert "gateway/constraints-normalizer.txt" in text
    assert "./gateway[dev,normalizer]" in text
    assert "python -m pip install uv==0.11.7" in text
    assert "--torch-backend cpu" in text
    assert "--extra-index-url" not in text
    assert "RUN_DOCLING_COMPATIBILITY: \"1\"" in text
    assert "HF_HUB_OFFLINE: \"1\"" in text
    assert "TRANSFORMERS_OFFLINE: \"1\"" in text
    assert "snapshot_download" in text
    assert "normalizer-artifacts.json" in text
    assert "pytest -q tests/test_docling_compatibility.py" in text
    assert "playwright" not in text.lower()
    assert "chromium" not in text.lower()
