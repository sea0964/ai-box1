from __future__ import annotations

import io
import json
import uuid
from datetime import datetime, timezone

import pytest
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from app.google_drive_adapter import (
    DRIVE_READONLY_SCOPE,
    GoogleDriveAdapter,
    GoogleDriveAdapterError,
    GoogleDriveErrorCode,
    _map_provider_error,
    _parse_file,
)


class RecordingSecretStore:
    def __init__(self, value: str) -> None:
        self.value = value
        self.calls: list[tuple[object, uuid.UUID, uuid.UUID]] = []

    def read(self, session: object, tenant_id: uuid.UUID, secret_id: uuid.UUID) -> str:
        self.calls.append((session, tenant_id, secret_id))
        return self.value


class Executable:
    def __init__(self, response: object) -> None:
        self.response = response

    def execute(self) -> object:
        return self.response


class RecordingFilesResource:
    def __init__(self) -> None:
        self.list_calls: list[dict[str, object]] = []
        self.get_calls: list[dict[str, object]] = []
        self.folder_response: object = {
            "id": "folder-1",
            "name": "AI Box Demo",
            "mimeType": "application/vnd.google-apps.folder",
            "trashed": False,
        }

    def get(self, **kwargs: object) -> Executable:
        self.get_calls.append(kwargs)
        return Executable(self.folder_response)

    def list(self, **kwargs: object) -> Executable:
        self.list_calls.append(kwargs)
        return Executable(
            {
                "files": [
                    {
                        "id": "file-1",
                        "name": "annual.pdf",
                        "mimeType": "application/pdf",
                        "modifiedTime": "2026-09-04T01:02:03.000Z",
                        "version": "7",
                        "parents": ["folder-1"],
                        "size": "123",
                    }
                ],
                "nextPageToken": "files-next",
            }
        )

    def get_media(self, **kwargs: object) -> object:
        self.get_calls.append(kwargs)
        return object()


class RecordingChangesResource:
    def __init__(self) -> None:
        self.start_calls: list[dict[str, object]] = []
        self.list_calls: list[dict[str, object]] = []

    def getStartPageToken(self, **kwargs: object) -> Executable:  # noqa: N802 - SDK shape
        self.start_calls.append(kwargs)
        return Executable({"startPageToken": "start-1"})

    def list(self, **kwargs: object) -> Executable:
        self.list_calls.append(kwargs)
        return Executable(
            {
                "changes": [
                    {
                        "fileId": "file-1",
                        "removed": False,
                        "file": {
                            "id": "file-1",
                            "name": "annual.pdf",
                            "mimeType": "application/pdf",
                            "modifiedTime": "2026-09-04T01:02:03Z",
                            "version": "8",
                            "parents": ["folder-1"],
                            "size": "124",
                            "trashed": False,
                        },
                    },
                    {"fileId": "file-2", "removed": True},
                ],
                "newStartPageToken": "start-2",
            }
        )


class RecordingDriveService:
    def __init__(self) -> None:
        self.files_resource = RecordingFilesResource()
        self.changes_resource = RecordingChangesResource()

    def files(self) -> RecordingFilesResource:
        return self.files_resource

    def changes(self) -> RecordingChangesResource:
        return self.changes_resource


def credential_json(*, scopes: list[str] | None = None) -> str:
    return json.dumps(
        {
            "token": "access-token",
            "refresh_token": "refresh-token",
            "token_uri": "https://oauth2.googleapis.com/token",
            "client_id": "client-id",
            "client_secret": "client-secret",
            "scopes": scopes or [DRIVE_READONLY_SCOPE],
        }
    )


def build_adapter() -> tuple[GoogleDriveAdapter, RecordingDriveService, RecordingSecretStore]:
    tenant_id = uuid.uuid4()
    credential_ref = uuid.uuid4()
    store = RecordingSecretStore(credential_json())
    service = RecordingDriveService()
    build_calls: list[dict[str, object]] = []

    def builder(api: str, version: str, **kwargs: object) -> RecordingDriveService:
        build_calls.append({"api": api, "version": version, **kwargs})
        return service

    session = object()
    adapter = GoogleDriveAdapter.from_secret_store(
        session,
        tenant_id=tenant_id,
        credential_ref=credential_ref,
        secret_store=store,
        service_builder=builder,
    )
    assert store.calls == [(session, tenant_id, credential_ref)]
    assert build_calls[0]["api"] == "drive"
    assert build_calls[0]["version"] == "v3"
    assert build_calls[0]["cache_discovery"] is False
    assert tuple(build_calls[0]["credentials"].scopes) == (DRIVE_READONLY_SCOPE,)
    return adapter, service, store


def test_builds_authorized_user_client_and_calls_bounded_my_drive_apis() -> None:
    adapter, service, _ = build_adapter()

    assert adapter.get_start_page_token() == "start-1"
    files_page = adapter.list_selected_folder_page("folder-1", page_token=None)
    changes_page = adapter.list_changes_page("start-1")

    assert files_page.next_page_token == "files-next"
    assert files_page.files[0].file_id == "file-1"
    assert files_page.files[0].modified_at == datetime(
        2026, 9, 4, 1, 2, 3, tzinfo=timezone.utc
    )
    assert files_page.files[0].size_bytes == 123
    list_call = service.files_resource.list_calls[0]
    assert list_call["q"] == "'folder-1' in parents and trashed = false"
    assert list_call["spaces"] == "drive"
    assert "corpora" not in list_call
    assert "supportsAllDrives" not in list_call
    assert "includeItemsFromAllDrives" not in list_call

    assert changes_page.new_start_page_token == "start-2"
    assert changes_page.changes[0].file is not None
    assert changes_page.changes[1].removed is True
    change_call = service.changes_resource.list_calls[0]
    assert change_call["pageToken"] == "start-1"
    assert change_call["includeRemoved"] is True
    assert "driveId" not in change_call
    assert "supportsAllDrives" not in change_call


def test_inspects_exact_my_drive_folder_with_read_only_metadata_call() -> None:
    adapter, service, _ = build_adapter()

    folder = adapter.inspect_selected_folder("folder-1")

    assert folder.folder_id == "folder-1"
    assert folder.name == "AI Box Demo"
    assert service.files_resource.get_calls == [
        {
            "fileId": "folder-1",
            "fields": "id,name,mimeType,trashed,driveId",
        }
    ]
    assert service.files_resource.list_calls == []


def test_gets_exact_file_metadata_for_confirmed_delete_probe() -> None:
    adapter, service, _ = build_adapter()
    service.files_resource.folder_response = {
        "id": "file-1",
        "name": "annual.pdf",
        "mimeType": "application/pdf",
        "modifiedTime": "2026-09-04T01:02:03Z",
        "version": "8",
        "parents": ["folder-1"],
        "size": "124",
        "trashed": True,
    }

    file = adapter.get_file_metadata("file-1")

    assert file.file_id == "file-1"
    assert file.trashed is True
    assert service.files_resource.get_calls == [
        {"fileId": "file-1", "fields": "id,name,mimeType,modifiedTime,version,parents,size,trashed"}
    ]


@pytest.mark.parametrize(
    "response",
    [
        {
            "id": "other-folder",
            "name": "AI Box Demo",
            "mimeType": "application/vnd.google-apps.folder",
            "trashed": False,
        },
        {
            "id": "folder-1",
            "name": "AI Box Demo",
            "mimeType": "application/pdf",
            "trashed": False,
        },
        {
            "id": "folder-1",
            "name": "AI Box Demo",
            "mimeType": "application/vnd.google-apps.folder",
            "trashed": True,
        },
        {
            "id": "folder-1",
            "name": "AI Box Demo",
            "mimeType": "application/vnd.google-apps.folder",
            "trashed": False,
            "driveId": "shared-drive-1",
        },
    ],
)
def test_rejects_folder_metadata_outside_bounded_my_drive_scope(response: object) -> None:
    adapter, service, _ = build_adapter()
    service.files_resource.folder_response = response

    with pytest.raises(GoogleDriveAdapterError) as exc_info:
        adapter.inspect_selected_folder("folder-1")

    assert exc_info.value.code == GoogleDriveErrorCode.INVALID_RESPONSE


def test_unsupported_provider_shape_does_not_require_binary_metadata() -> None:
    native = _parse_file(
        {
            "id": "native-1",
            "name": "Native document",
            "mimeType": "application/vnd.google-apps.document",
            "parents": ["folder-1"],
            "trashed": False,
        }
    )

    assert native.file_id == "native-1"
    assert native.modified_at is None
    assert native.version is None
    assert native.size_bytes is None


class FakeDownloader:
    def __init__(self, writer: object, request: object, *, chunksize: int) -> None:
        self.writer = writer
        self.request = request
        self.chunksize = chunksize
        self.calls = 0

    def next_chunk(self) -> tuple[None, bool]:
        self.calls += 1
        self.writer.write(b"abc" if self.calls == 1 else b"def")
        return None, self.calls == 2


def test_download_streams_with_a_hard_byte_limit() -> None:
    adapter, service, _ = build_adapter()
    created: list[FakeDownloader] = []

    def downloader_factory(writer: object, request: object, *, chunksize: int) -> FakeDownloader:
        downloader = FakeDownloader(writer, request, chunksize=chunksize)
        created.append(downloader)
        return downloader

    adapter._downloader_factory = downloader_factory
    destination = io.BytesIO()
    assert adapter.download_file("file-1", destination, max_bytes=6) == 6
    assert destination.getvalue() == b"abcdef"
    assert service.files_resource.get_calls == [{"fileId": "file-1"}]
    assert created[0].chunksize <= 1024 * 1024

    destination = io.BytesIO()
    with pytest.raises(GoogleDriveAdapterError) as error:
        adapter.download_file("file-1", destination, max_bytes=5)
    assert error.value.code == GoogleDriveErrorCode.FILE_TOO_LARGE


@pytest.mark.parametrize(
    "payload",
    [
        "not-json",
        "[]",
        credential_json(scopes=["https://www.googleapis.com/auth/drive"]),
        json.dumps({"refresh_token": "x", "scopes": [DRIVE_READONLY_SCOPE]}),
        json.dumps(
            {
                "refresh_token": "x",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": "x",
                "client_secret": "x",
                "scopes": [DRIVE_READONLY_SCOPE],
                "unexpected": "x",
            }
        ),
    ],
)
def test_rejects_noncanonical_or_overbroad_credentials_without_leaking(payload: str) -> None:
    store = RecordingSecretStore(payload)
    with pytest.raises(GoogleDriveAdapterError) as error:
        GoogleDriveAdapter.from_secret_store(
            object(),
            tenant_id=uuid.uuid4(),
            credential_ref=uuid.uuid4(),
            secret_store=store,
            service_builder=lambda *_args, **_kwargs: None,
        )
    assert error.value.code == GoogleDriveErrorCode.CREDENTIAL_INVALID
    assert payload not in str(error.value)


def test_rejects_non_uuid_credential_reference_before_secret_read() -> None:
    store = RecordingSecretStore(credential_json())
    with pytest.raises(GoogleDriveAdapterError) as error:
        GoogleDriveAdapter.from_secret_store(
            object(),
            tenant_id=uuid.uuid4(),
            credential_ref="not-a-uuid",
            secret_store=store,
        )
    assert error.value.code == GoogleDriveErrorCode.CREDENTIAL_INVALID
    assert store.calls == []


def test_maps_only_structured_invalid_grant_to_verified_oauth_revocation() -> None:
    revoked = RefreshError(
        "invalid_grant: token revoked",
        {"error": "invalid_grant", "error_description": "token revoked"},
    )
    other_refresh_failure = RefreshError(
        "invalid_client: client rejected",
        {"error": "invalid_client", "error_description": "client rejected"},
    )

    assert (
        _map_provider_error(revoked).code
        == GoogleDriveErrorCode.OAUTH_REFRESH_REVOKED
    )
    assert (
        _map_provider_error(other_refresh_failure).code
        == GoogleDriveErrorCode.UNAUTHORIZED
    )


def test_generic_provider_forbidden_is_not_verified_oauth_revocation() -> None:
    class ForbiddenResponse:
        status = 403
        reason = "Forbidden"

    error = HttpError(ForbiddenResponse(), b'{"error":{"code":403}}')

    assert _map_provider_error(error).code == GoogleDriveErrorCode.UNAUTHORIZED
