from __future__ import annotations

import json
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.background_jobs import (
    DocumentCleanupJobPayload,
    GoogleDriveSyncJobPayload,
    ModelProviderAdminJobPayload,
    RuntimeIngestionJobPayload,
)


TENANT_ID = UUID("11111111-1111-4111-8111-111111111111")
VERSION_ID = UUID("22222222-2222-4222-8222-222222222222")
DOCUMENT_ID = UUID("33333333-3333-4333-8333-333333333333")
DEPLOYMENT_ID = UUID("44444444-4444-4444-8444-444444444444")
OPERATION_ID = UUID("55555555-5555-4555-8555-555555555555")
CANDIDATE_SECRET_ID = UUID("66666666-6666-4666-8666-666666666666")
ACTOR_ID = UUID("77777777-7777-4777-8777-777777777777")
SOURCE_ID = UUID("88888888-8888-4888-8888-888888888888")
MEMBERSHIP_ID = UUID("99999999-9999-4999-8999-999999999999")


def make_payload(**overrides: object) -> RuntimeIngestionJobPayload:
    values: dict[str, object] = {
        "schema_version": 1,
        "tenant_id": TENANT_ID,
        "document_version_id": VERSION_ID,
        "runtime_type": " dify ",
        "runtime_generation_id": " generation-1 ",
        "runtime_dataset_id": " dataset-1 ",
    }
    values.update(overrides)
    return RuntimeIngestionJobPayload(**values)


def test_runtime_ingestion_job_payload_is_canonical_and_secret_free() -> None:
    payload = make_payload()

    assert payload.runtime_type == "DIFY"
    assert payload.runtime_generation_id == "generation-1"
    assert payload.runtime_dataset_id == "dataset-1"
    assert payload.to_bytes() == (
        b'{"document_version_id":"22222222-2222-4222-8222-222222222222",'
        b'"runtime_dataset_id":"dataset-1","runtime_generation_id":"generation-1",'
        b'"runtime_type":"DIFY","schema_version":1,'
        b'"tenant_id":"11111111-1111-4111-8111-111111111111"}'
    )

    keys = set(json.loads(payload.to_bytes()))
    assert keys == {
        "schema_version",
        "tenant_id",
        "document_version_id",
        "runtime_type",
        "runtime_generation_id",
        "runtime_dataset_id",
    }
    assert not keys & {
        "filename",
        "file_bytes",
        "evidence_text",
        "api_token",
        "credential_ref",
        "secret",
    }


def test_runtime_ingestion_job_payload_round_trips_and_has_stable_bounded_dedupe_key(
) -> None:
    payload = make_payload()

    assert RuntimeIngestionJobPayload.from_bytes(payload.to_bytes()) == payload
    assert payload.dedupe_key == (
        "runtime-ingestion:1:"
        "e4d92f9e728ef572bfbd1c81c5433dc92b1184e77d704a34896d974eab0bd249"
    )
    assert len(payload.dedupe_key) < 100
    assert make_payload(runtime_dataset_id="dataset-2").dedupe_key != payload.dedupe_key


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", 2),
        ("runtime_type", " "),
        ("runtime_generation_id", " "),
        ("runtime_dataset_id", " "),
    ],
)
def test_runtime_ingestion_job_payload_rejects_invalid_contract(
    field: str,
    value: object,
) -> None:
    with pytest.raises(ValidationError):
        make_payload(**{field: value})


def test_runtime_ingestion_job_payload_rejects_unknown_fields_without_echoing_through(
) -> None:
    raw = json.loads(make_payload().to_bytes())
    raw["api_token"] = "must-not-survive"

    with pytest.raises(ValidationError):
        RuntimeIngestionJobPayload.model_validate(raw)


def test_document_cleanup_payload_is_canonical_minimal_and_secret_free() -> None:
    payload = DocumentCleanupJobPayload(
        tenant_id=TENANT_ID,
        document_id=DOCUMENT_ID,
    )

    assert payload.to_bytes() == (
        b'{"document_id":"33333333-3333-4333-8333-333333333333",'
        b'"schema_version":1,'
        b'"tenant_id":"11111111-1111-4111-8111-111111111111"}'
    )
    assert DocumentCleanupJobPayload.from_bytes(payload.to_bytes()) == payload
    assert payload.dedupe_key.startswith("document-cleanup:1:")
    assert len(payload.dedupe_key) < 100
    assert set(json.loads(payload.to_bytes())) == {
        "schema_version",
        "tenant_id",
        "document_id",
    }


def test_document_cleanup_payload_rejects_unknown_fields_and_schema_versions() -> None:
    with pytest.raises(ValidationError):
        DocumentCleanupJobPayload(
            tenant_id=TENANT_ID,
            document_id=DOCUMENT_ID,
            schema_version=2,
        )
    with pytest.raises(ValidationError):
        DocumentCleanupJobPayload.model_validate(
            {
                "tenant_id": TENANT_ID,
                "document_id": DOCUMENT_ID,
                "credential_ref": "must-not-survive",
            }
        )


def test_model_provider_admin_job_payload_is_closed_and_secret_free() -> None:
    payload = ModelProviderAdminJobPayload(
        action="apply",
        tenant_id=TENANT_ID,
        deployment_id=DEPLOYMENT_ID,
        operation_id=OPERATION_ID,
        candidate_secret_id=CANDIDATE_SECRET_ID,
        actor_id=ACTOR_ID,
        credential_changed=True,
    )

    encoded = payload.to_bytes()

    assert payload.action == "APPLY"
    assert ModelProviderAdminJobPayload.from_bytes(encoded) == payload
    assert set(json.loads(encoded)) == {
        "schema_version",
        "action",
        "tenant_id",
        "deployment_id",
        "operation_id",
        "candidate_secret_id",
        "actor_id",
        "credential_changed",
    }
    assert b"api_key" not in encoded
    assert b"base_url" not in encoded
    assert b"model_name" not in encoded
    assert payload.dedupe_key.startswith("model-provider-admin:1:")


def test_model_provider_admin_job_payload_rejects_config_plaintext() -> None:
    with pytest.raises(ValidationError):
        ModelProviderAdminJobPayload.model_validate(
            {
                "action": "APPLY",
                "tenant_id": TENANT_ID,
                "deployment_id": DEPLOYMENT_ID,
                "operation_id": OPERATION_ID,
                "candidate_secret_id": CANDIDATE_SECRET_ID,
                "actor_id": ACTOR_ID,
                "credential_changed": True,
                "base_url": "https://model.example.invalid/v1",
            }
        )


def test_google_drive_sync_payload_is_secret_free_and_dedupes_by_source_generation() -> None:
    payload = GoogleDriveSyncJobPayload(
        tenant_id=TENANT_ID,
        source_id=SOURCE_ID,
        selected_folder_id="demo-folder-1",
        actor_membership_id=MEMBERSHIP_ID,
        observed_sync_generation=4,
    )
    same_operation_other_actor = GoogleDriveSyncJobPayload(
        tenant_id=TENANT_ID,
        source_id=SOURCE_ID,
        selected_folder_id="demo-folder-1",
        actor_membership_id=ACTOR_ID,
        observed_sync_generation=4,
    )

    encoded = payload.to_bytes()
    assert GoogleDriveSyncJobPayload.from_bytes(encoded) == payload
    assert set(json.loads(encoded)) == {
        "schema_version",
        "tenant_id",
        "source_id",
        "selected_folder_id",
        "actor_membership_id",
        "observed_sync_generation",
    }
    assert payload.dedupe_key == same_operation_other_actor.dedupe_key
    assert payload.dedupe_key.startswith("google-drive-sync:1:")
    assert GoogleDriveSyncJobPayload(
        tenant_id=TENANT_ID,
        source_id=SOURCE_ID,
        selected_folder_id="demo-folder-1",
        actor_membership_id=MEMBERSHIP_ID,
        observed_sync_generation=5,
    ).dedupe_key != payload.dedupe_key
    for forbidden in (b"credential", b"oauth", b"token", b"secret", b"runtime"):
        assert forbidden not in encoded.lower()


def test_google_drive_sync_payload_rejects_client_or_secret_fields() -> None:
    with pytest.raises(ValidationError):
        GoogleDriveSyncJobPayload.model_validate(
            {
                "tenant_id": TENANT_ID,
                "source_id": SOURCE_ID,
                "selected_folder_id": "demo-folder-1",
                "actor_membership_id": MEMBERSHIP_ID,
                "observed_sync_generation": 0,
                "credential_ref": "must-not-survive",
            }
        )
