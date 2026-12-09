from __future__ import annotations

import io
import json
import zipfile
from copy import deepcopy
from datetime import datetime
from uuid import uuid4

import pytest

from app.customer_data_export_service import CustomerDataExportService
from app.export_artifact import (
    ArtifactGenerationError,
    ReleaseIdentityUnavailable,
    canonical_json_bytes,
    new_anonymous_spool,
    safe_zip_info,
    verify_customer_export_zip,
    write_zip_bytes,
)
from app.usage_evidence_service import UsageEvidenceService


class NoReadFileStore:
    def open(self, storage_key: str):
        raise AssertionError("release preflight must run before Original reads")


def no_session():
    raise AssertionError("release/time preflight must run before database reads")


def expected_manifest(entry) -> dict[str, object]:
    return {
        "format": "AI_BOX_CUSTOMER_DATA_EXPORT",
        "export_version": 1,
        "schema_version": 1,
        "export_id": str(uuid4()),
        "tenant_id": str(uuid4()),
        "deployment_id": str(uuid4()),
        "scope": "TENANT_CURRENT_DEPLOYMENT",
        "generated_at": "2028-03-01T00:00:00+00:00",
        "source_commit_sha": "a" * 40,
        "source_release": "1.2.3",
        "data_categories": ["originals", "tenant"],
        "object_counts": {"tenant": 1, "originals": 0},
        "entries": [entry.as_dict()],
        "exclusions": [
            "identity_links", "line_account_link_sessions", "secret_ciphertext",
            "wrapped_dek", "secret_key_material", "runtime_derived_state",
        ],
        "rebind_required": ["external_identity", "secret_credentials", "runtime"],
        "secret_recovery_material_included": False,
        "secret_rebind_required": True,
        "runtime_state_included": False,
        "runtime_rebuild_required": True,
    }


def test_customer_export_release_identity_preflight_runs_before_any_read() -> None:
    service = CustomerDataExportService(session_factory=no_session, file_store=NoReadFileStore())
    with pytest.raises(ReleaseIdentityUnavailable):
        service.generate(
            tenant_id=uuid4(),
            configured_deployment_mode="ON_SITE",
            source_commit_sha=None,
            release_version="1.2.3",
        )


def test_usage_release_identity_and_trusted_time_preflight_run_before_reads() -> None:
    service = UsageEvidenceService(session_factory=no_session)
    with pytest.raises(ReleaseIdentityUnavailable):
        service.generate(
            tenant_id=uuid4(),
            configured_deployment_mode="ON_SITE",
            period_start=datetime(2028, 1, 1),
            period_end=datetime(2028, 1, 2),
            source_commit_sha=None,
            release_version="1.2.3",
        )
    with pytest.raises(ArtifactGenerationError, match="trusted time"):
        service.generate(
            tenant_id=uuid4(),
            configured_deployment_mode="ON_SITE",
            period_start=datetime(2028, 1, 1),
            period_end=datetime(2028, 1, 2),
            source_commit_sha="a" * 40,
            release_version="1.2.3",
            clock=lambda: datetime(2028, 1, 3),
        )


@pytest.mark.parametrize(
    "path",
    ["", "/absolute", "../escape", "a/../escape", "a\\b", "directory/"],
)
def test_archive_entry_path_is_closed_and_traversal_safe(path: str) -> None:
    with pytest.raises(ArtifactGenerationError):
        safe_zip_info(path)


def test_completed_zip_verification_rejects_manifest_tampering() -> None:
    spool = new_anonymous_spool()
    try:
        with zipfile.ZipFile(spool, "w") as archive:
            entry = write_zip_bytes(archive, path="data/tenant.ndjson", payload=b"{}\n")
            expected = expected_manifest(entry)
            archive.writestr(
                safe_zip_info("manifest.json"),
                canonical_json_bytes({"entries": []}),
            )
        with pytest.raises(ArtifactGenerationError, match="manifest closed contract"):
            verify_customer_export_zip(
                spool,
                expected_entries=[entry],
                expected_manifest=expected,
            )
    finally:
        spool.close()


def test_completed_zip_verification_rejects_unknown_or_duplicate_entry() -> None:
    spool = new_anonymous_spool()
    try:
        with zipfile.ZipFile(spool, "w") as archive:
            entry = write_zip_bytes(archive, path="data/tenant.ndjson", payload=b"{}\n")
            expected = expected_manifest(entry)
            archive.writestr(safe_zip_info("unexpected.bin"), b"unexpected")
            archive.writestr(
                safe_zip_info("manifest.json"),
                canonical_json_bytes(expected),
            )
        with pytest.raises(ArtifactGenerationError, match="entry set"):
            verify_customer_export_zip(
                spool,
                expected_entries=[entry],
                expected_manifest=expected,
            )
    finally:
        spool.close()


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("tenant_id", "00000000-0000-0000-0000-000000000000"),
        ("deployment_id", "00000000-0000-0000-0000-000000000000"),
        ("source_commit_sha", "b" * 40),
        ("source_release", "9.9.9"),
        ("scope", "ARBITRARY"),
        ("object_counts", {"tenant": 999, "originals": 0}),
        ("data_categories", ["tenant"]),
        ("exclusions", []),
        ("secret_recovery_material_included", True),
        ("runtime_state_included", True),
    ],
)
def test_completed_zip_verification_rejects_closed_manifest_identity_mutation(
    field: str,
    replacement: object,
) -> None:
    spool = new_anonymous_spool()
    try:
        with zipfile.ZipFile(spool, "w") as archive:
            entry = write_zip_bytes(archive, path="data/tenant.ndjson", payload=b"{}\n")
            expected = expected_manifest(entry)
            mutated = deepcopy(expected)
            mutated[field] = replacement
            archive.writestr(safe_zip_info("manifest.json"), canonical_json_bytes(mutated))
        with pytest.raises(ArtifactGenerationError, match="manifest closed contract"):
            verify_customer_export_zip(
                spool,
                expected_entries=[entry],
                expected_manifest=expected,
            )
    finally:
        spool.close()


@pytest.mark.parametrize("mutation", ["missing", "unknown", "noncanonical"])
def test_completed_zip_verification_rejects_manifest_shape_or_encoding(mutation: str) -> None:
    spool = new_anonymous_spool()
    try:
        with zipfile.ZipFile(spool, "w") as archive:
            entry = write_zip_bytes(archive, path="data/tenant.ndjson", payload=b"{}\n")
            expected = expected_manifest(entry)
            actual = deepcopy(expected)
            if mutation == "missing":
                actual.pop("scope")
                payload = canonical_json_bytes(actual)
            elif mutation == "unknown":
                actual["unknown"] = True
                payload = canonical_json_bytes(actual)
            else:
                payload = json.dumps(actual, ensure_ascii=False, sort_keys=False, indent=2).encode()
            archive.writestr(safe_zip_info("manifest.json"), payload)
        with pytest.raises(ArtifactGenerationError, match="manifest closed contract"):
            verify_customer_export_zip(
                spool,
                expected_entries=[entry],
                expected_manifest=expected,
            )
    finally:
        spool.close()
