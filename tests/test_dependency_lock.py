from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
CONSTRAINTS = ROOT / "gateway" / "constraints.txt"
NORMALIZER_CONSTRAINTS = ROOT / "gateway" / "constraints-normalizer.txt"
PYPROJECT = ROOT / "gateway" / "pyproject.toml"
GATEWAY_DOCKERFILE = ROOT / "gateway" / "Dockerfile"
THIRD_PARTY_REVIEW = ROOT / "docs" / "THIRD_PARTY_COMPONENT_REVIEW.md"

HEAVY_NORMALIZER_PACKAGES = {
    "docling",
    "docling-core",
    "docling-slim",
    "onnxruntime",
    "rapidocr",
    "torch",
    "torchvision",
    "transformers",
}


def normalized_lines(text: str) -> list[str]:
    return sorted(
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )


def canonical_distribution_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def canonical_lock_lines(text: str) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for line in normalized_lines(text):
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([^\s]+)", line)
        if match is None:
            raise ValueError(f"non-exact lock line: {line}")
        name = canonical_distribution_name(match.group(1))
        if name in seen:
            raise ValueError(f"duplicate canonical distribution: {name}")
        seen.add(name)
        result.append(f"{name}=={match.group(2)}")
    return sorted(result)


def test_lock_line_comparison_uses_pep503_distribution_names() -> None:
    assert canonical_lock_lines("pyasn1_modules==0.4.2") == canonical_lock_lines(
        "pyasn1-modules==0.4.2"
    )
    assert canonical_lock_lines("example_pkg.name==1.0") == canonical_lock_lines(
        "example-pkg-name==1.0"
    )


def test_lock_line_comparison_preserves_exact_package_and_version() -> None:
    assert canonical_lock_lines("pyasn1_modules==0.4.1") != canonical_lock_lines(
        "pyasn1-modules==0.4.2"
    )
    assert canonical_lock_lines("pyasn1==0.6.4") != canonical_lock_lines(
        "pyasn1-modules==0.4.2"
    )


def test_lock_line_comparison_rejects_canonical_name_collisions() -> None:
    with pytest.raises(ValueError, match="duplicate canonical distribution"):
        canonical_lock_lines("foo_bar==1.0\nfoo-bar==1.0")


@pytest.mark.skipif(
    os.getenv("GITHUB_ACTIONS") != "true",
    reason="exact environment lock comparison is a GitHub CI reproducibility gate",
)
def test_installed_python_dependency_set_matches_committed_constraints() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "pip", "freeze", "--exclude-editable"],
        check=True,
        capture_output=True,
        text=True,
    )
    actual = canonical_lock_lines(completed.stdout)
    expected = canonical_lock_lines(CONSTRAINTS.read_text(encoding="utf-8"))
    assert actual == expected


def requirement_name(line: str) -> str:
    return re.split(r"[<>=!~\[; ]", line, maxsplit=1)[0].lower()


def test_gateway_base_lock_and_image_exclude_normalizer_dependencies() -> None:
    base_lines = normalized_lines(CONSTRAINTS.read_text(encoding="utf-8"))
    base_names = {requirement_name(line) for line in base_lines}

    assert not (HEAVY_NORMALIZER_PACKAGES & base_names)
    dockerfile = GATEWAY_DOCKERFILE.read_text(encoding="utf-8")
    assert "[normalizer]" not in dockerfile
    assert "constraints-normalizer.txt" not in dockerfile


def test_background_queue_dependency_is_exact_and_in_base_lock() -> None:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    assert "pgqueuer[psycopg]==1.3.2" in project["project"]["dependencies"]

    base_versions = {
        requirement_name(line): line
        for line in normalized_lines(CONSTRAINTS.read_text(encoding="utf-8"))
    }
    normalizer_versions = {
        requirement_name(line): line
        for line in normalized_lines(
            NORMALIZER_CONSTRAINTS.read_text(encoding="utf-8")
        )
    }
    for versions in (base_versions, normalizer_versions):
        assert versions["pgqueuer"] == "pgqueuer==1.3.2"
        assert versions["psycopg-pool"] == "psycopg-pool==3.3.1"

    # SQLAlchemy installs greenlet on the Linux CI/runtime target even though
    # the dependency is absent from a macOS arm64 freeze.
    assert base_versions["greenlet"] == "greenlet==3.5.5"


def test_handoff_jwks_transport_is_a_direct_exact_dependency() -> None:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    assert "httpcore==1.0.9" in project["project"]["dependencies"]

    base_versions = {
        requirement_name(line): line
        for line in normalized_lines(CONSTRAINTS.read_text(encoding="utf-8"))
    }
    assert base_versions["httpcore"] == "httpcore==1.0.9"
    assert base_versions["certifi"] == "certifi==2026.7.22"
    assert base_versions["h11"] == "h11==0.16.0"


def test_google_drive_official_dependencies_are_direct_exact_and_locked() -> None:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    dependencies = project["project"]["dependencies"]
    assert "google-api-python-client==2.199.0" in dependencies
    assert "google-auth==2.57.1" in dependencies
    assert not any(
        requirement_name(line) == "google-auth-oauthlib" for line in dependencies
    )
    assert project["project"]["optional-dependencies"]["google-oauth"] == [
        "google-auth-oauthlib==1.4.1"
    ]
    assert "google-auth-oauthlib==1.4.1" in project["project"][
        "optional-dependencies"
    ]["dev"]

    versions = {
        requirement_name(line): line
        for line in normalized_lines(CONSTRAINTS.read_text(encoding="utf-8"))
    }
    expected = {
        "google-api-python-client": "google-api-python-client==2.199.0",
        "google-api-core": "google-api-core==2.36.0",
        "google-auth": "google-auth==2.57.1",
        "google-auth-httplib2": "google-auth-httplib2==0.4.2",
        "google-auth-oauthlib": "google-auth-oauthlib==1.4.1",
        "googleapis-common-protos": "googleapis-common-protos==1.75.3",
        "httplib2": "httplib2==0.32.0",
        "opentelemetry-api": "opentelemetry-api==1.44.0",
        "proto-plus": "proto-plus==1.28.4",
        "protobuf": "protobuf==7.36.1",
        "pyasn1": "pyasn1==0.6.4",
        "pyasn1-modules": "pyasn1-modules==0.4.2",
        "pyparsing": "pyparsing==3.3.2",
        "requests": "requests==2.34.2",
        "requests-oauthlib": "requests-oauthlib==2.0.0",
        "oauthlib": "oauthlib==3.3.1",
        "uritemplate": "uritemplate==4.2.0",
        "charset-normalizer": "charset-normalizer==3.5.1",
        "urllib3": "urllib3==2.7.0",
    }
    for package, requirement in expected.items():
        assert versions[package] == requirement
    assert versions["cryptography"] == "cryptography==50.0.1"

    normalizer_names = {
        requirement_name(line)
        for line in normalized_lines(NORMALIZER_CONSTRAINTS.read_text(encoding="utf-8"))
    }
    assert {"google-auth-oauthlib", "requests-oauthlib", "oauthlib"}.isdisjoint(
        normalizer_names
    )

    api_dockerfile = GATEWAY_DOCKERFILE.read_text(encoding="utf-8")
    worker_dockerfile = (ROOT / "gateway" / "Dockerfile.worker").read_text(
        encoding="utf-8"
    )
    assert "ARG AI_BOX_GATEWAY_INSTALL_TARGET=." in api_dockerfile
    assert '"${AI_BOX_GATEWAY_INSTALL_TARGET}"' in api_dockerfile
    assert "'.[google-oauth]'" not in api_dockerfile
    assert "google-oauth" not in worker_dockerfile


def test_line_official_sdk_dependency_is_direct_exact_and_locked() -> None:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    dependencies = project["project"]["dependencies"]
    assert "line-bot-sdk==3.25.0" in dependencies

    versions = {
        canonical_distribution_name(requirement_name(line)): line
        for line in normalized_lines(CONSTRAINTS.read_text(encoding="utf-8"))
    }
    expected = {
        "aenum": "aenum==3.1.17",
        "aiohappyeyeballs": "aiohappyeyeballs==2.7.1",
        "aiohttp": "aiohttp==3.14.3",
        "aiosignal": "aiosignal==1.4.0",
        "attrs": "attrs==26.1.0",
        "deprecated": "Deprecated==1.3.1",
        "frozenlist": "frozenlist==1.8.0",
        "future": "future==1.0.0",
        "line-bot-sdk": "line-bot-sdk==3.25.0",
        "multidict": "multidict==6.7.1",
        "propcache": "propcache==0.5.2",
        "wrapt": "wrapt==2.4.0",
        "yarl": "yarl==1.24.5",
    }
    assert {name: versions.get(name) for name in expected} == expected


def test_handoff_transport_exact_license_inventory_is_recorded() -> None:
    review = THIRD_PARTY_REVIEW.read_text(encoding="utf-8")
    for component, version, license_name in (
        ("HTTPcore", "1.0.9", "BSD-3-Clause"),
        ("h11", "0.16.0", "MIT"),
        ("AnyIO", "4.14.2", "MIT"),
        ("certifi", "2026.7.22", "MPL-2.0"),
    ):
        assert f"| {component} |" in review
        assert f"`{version}`" in review
        assert license_name in review


def test_security_fixed_versions_are_aligned_across_gateway_profiles() -> None:
    for constraints in (CONSTRAINTS, NORMALIZER_CONSTRAINTS):
        versions = {
            requirement_name(line): line
            for line in normalized_lines(constraints.read_text(encoding="utf-8"))
        }
        assert versions["cryptography"] == "cryptography==50.0.1"
        assert versions["pytest"] == "pytest==9.1.1"


def test_normalizer_optional_extra_matches_reviewed_fixed_profile() -> None:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    normalizer = project["project"]["optional-dependencies"]["normalizer"]

    assert normalizer == [
        "docling-slim[convert-core,format-office,format-pdf,models-local,feat-chunking,feat-ocr-rapidocr-onnx]==2.123.1",
        "docling-core==2.92.0",
    ]


def test_worker_lock_covers_core_runtime_dependency_names() -> None:
    # Worker installs core + normalizer, not the optional OAuth login helper.
    excluded_oauth_extra = {"google-auth-oauthlib", "requests-oauthlib", "oauthlib"}
    base_names = {
        canonical_distribution_name(requirement_name(line))
        for line in normalized_lines(CONSTRAINTS.read_text(encoding="utf-8"))
    }
    worker_names = {
        canonical_distribution_name(requirement_name(line))
        for line in normalized_lines(NORMALIZER_CONSTRAINTS.read_text(encoding="utf-8"))
    }
    missing = base_names - excluded_oauth_extra - worker_names
    assert not missing, sorted(missing)
    assert excluded_oauth_extra.isdisjoint(worker_names)


def test_worker_core_provider_pins_match_direct_dependencies() -> None:
    dependencies = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["dependencies"]
    worker_lines = normalized_lines(NORMALIZER_CONSTRAINTS.read_text(encoding="utf-8"))
    for name in ("google-api-python-client", "google-auth", "line-bot-sdk"):
        direct = [line for line in dependencies if requirement_name(line) == name]
        locked = [line for line in worker_lines if requirement_name(line) == name]
        assert len(direct) == 1 and "==" in direct[0]
        assert locked == direct


def test_normalizer_constraint_set_uses_only_exact_registry_versions() -> None:
    lines = normalized_lines(NORMALIZER_CONSTRAINTS.read_text(encoding="utf-8"))
    assert lines

    for line in lines:
        requirement = line.split(";", 1)[0].strip()
        assert " @ " not in requirement
        assert re.fullmatch(
            r"[A-Za-z0-9_.-]+(?:\[[A-Za-z0-9_,.-]+\])?==[^\s]+",
            requirement,
        ), line

    versions = {requirement_name(line): line for line in lines}
    assert versions["docling-slim"].startswith("docling-slim==2.123.1")
    assert versions["docling-core"].startswith("docling-core==2.92.0")
    assert versions["rapidocr"].startswith("rapidocr==3.9.2")
    assert versions["onnxruntime"].startswith("onnxruntime==1.29.0")
