from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import BinaryIO

from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload

from app.secret_store import SecretStore


DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
_MAX_CREDENTIAL_BYTES = 16_384
_MAX_TOKEN_CHARS = 4_096
_MAX_IDENTIFIER_CHARS = 255
_DOWNLOAD_CHUNK_BYTES = 1024 * 1024
_DRIVE_ID = re.compile(r"[A-Za-z0-9_-]{1,255}\Z", re.ASCII)
_CREDENTIAL_KEYS = {
    "token",
    "refresh_token",
    "token_uri",
    "client_id",
    "client_secret",
    "scopes",
}
_REQUIRED_CREDENTIAL_KEYS = {
    "refresh_token",
    "token_uri",
    "client_id",
    "client_secret",
    "scopes",
}
_FILE_FIELDS = "id,name,mimeType,modifiedTime,version,parents,size,trashed"
_FOLDER_FIELDS = "id,name,mimeType,trashed,driveId"
_FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"


class GoogleDriveErrorCode(StrEnum):
    CREDENTIAL_INVALID = "CREDENTIAL_INVALID"
    OAUTH_REFRESH_REVOKED = "OAUTH_REFRESH_REVOKED"
    UNAUTHORIZED = "UNAUTHORIZED"
    RATE_LIMITED = "RATE_LIMITED"
    NOT_FOUND = "NOT_FOUND"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    INVALID_RESPONSE = "INVALID_RESPONSE"
    TEMPORARILY_UNAVAILABLE = "TEMPORARILY_UNAVAILABLE"


_SAFE_MESSAGES = {
    GoogleDriveErrorCode.CREDENTIAL_INVALID: "Google Drive credential is invalid.",
    GoogleDriveErrorCode.OAUTH_REFRESH_REVOKED: "Google Drive OAuth authorization was revoked.",
    GoogleDriveErrorCode.UNAUTHORIZED: "Google Drive authorization failed.",
    GoogleDriveErrorCode.RATE_LIMITED: "Google Drive rate limit was reached.",
    GoogleDriveErrorCode.NOT_FOUND: "Google Drive object was not found.",
    GoogleDriveErrorCode.FILE_TOO_LARGE: "Google Drive file exceeds the configured limit.",
    GoogleDriveErrorCode.INVALID_RESPONSE: "Google Drive returned an invalid response.",
    GoogleDriveErrorCode.TEMPORARILY_UNAVAILABLE: "Google Drive is temporarily unavailable.",
}


class GoogleDriveAdapterError(RuntimeError):
    def __init__(self, code: GoogleDriveErrorCode) -> None:
        self.code = code
        super().__init__(_SAFE_MESSAGES[code])


@dataclass(frozen=True)
class GoogleDriveFile:
    file_id: str
    name: str
    mime_type: str
    modified_at: datetime | None
    version: str | None
    parents: tuple[str, ...]
    size_bytes: int | None
    trashed: bool


@dataclass(frozen=True)
class GoogleDriveFilesPage:
    files: tuple[GoogleDriveFile, ...]
    next_page_token: str | None


@dataclass(frozen=True)
class GoogleDriveFolder:
    folder_id: str
    name: str


@dataclass(frozen=True)
class GoogleDriveChange:
    file_id: str
    removed: bool
    file: GoogleDriveFile | None


@dataclass(frozen=True)
class GoogleDriveChangesPage:
    changes: tuple[GoogleDriveChange, ...]
    next_page_token: str | None
    new_start_page_token: str | None


def _json_object_without_duplicates(value: str) -> dict[str, object]:
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        raise GoogleDriveAdapterError(GoogleDriveErrorCode.CREDENTIAL_INVALID) from None
    if not encoded or len(encoded) > _MAX_CREDENTIAL_BYTES:
        raise GoogleDriveAdapterError(GoogleDriveErrorCode.CREDENTIAL_INVALID)

    def object_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, item in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = item
        return result

    try:
        decoded = json.loads(value, object_pairs_hook=object_pairs)
    except (TypeError, ValueError, json.JSONDecodeError):
        raise GoogleDriveAdapterError(GoogleDriveErrorCode.CREDENTIAL_INVALID) from None
    if not isinstance(decoded, dict):
        raise GoogleDriveAdapterError(GoogleDriveErrorCode.CREDENTIAL_INVALID)
    return decoded


def _credential_info(value: str) -> dict[str, object]:
    decoded = _json_object_without_duplicates(value)
    keys = set(decoded)
    if not _REQUIRED_CREDENTIAL_KEYS <= keys or not keys <= _CREDENTIAL_KEYS:
        raise GoogleDriveAdapterError(GoogleDriveErrorCode.CREDENTIAL_INVALID)
    scopes = decoded.get("scopes")
    if scopes != [DRIVE_READONLY_SCOPE]:
        raise GoogleDriveAdapterError(GoogleDriveErrorCode.CREDENTIAL_INVALID)
    for key in _REQUIRED_CREDENTIAL_KEYS - {"scopes"}:
        item = decoded.get(key)
        if not isinstance(item, str) or not item.strip() or len(item) > _MAX_TOKEN_CHARS:
            raise GoogleDriveAdapterError(GoogleDriveErrorCode.CREDENTIAL_INVALID)
    token = decoded.get("token")
    if token is not None and (
        not isinstance(token, str) or not token.strip() or len(token) > _MAX_TOKEN_CHARS
    ):
        raise GoogleDriveAdapterError(GoogleDriveErrorCode.CREDENTIAL_INVALID)
    return decoded


def _identifier(value: object) -> str:
    if not isinstance(value, str) or _DRIVE_ID.fullmatch(value) is None:
        raise GoogleDriveAdapterError(GoogleDriveErrorCode.INVALID_RESPONSE)
    return value


def _page_token(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > _MAX_TOKEN_CHARS:
        raise GoogleDriveAdapterError(GoogleDriveErrorCode.INVALID_RESPONSE)
    return value


def _parse_file(value: object) -> GoogleDriveFile:
    if not isinstance(value, Mapping):
        raise GoogleDriveAdapterError(GoogleDriveErrorCode.INVALID_RESPONSE)
    try:
        name = value["name"]
        mime_type = value["mimeType"]
        modified_raw = value.get("modifiedTime")
        version = value.get("version")
        parents = value["parents"]
        size_raw = value.get("size")
        trashed = value.get("trashed", False)
        if not isinstance(name, str) or not name or len(name) > 1024:
            raise ValueError
        if not isinstance(mime_type, str) or not mime_type or len(mime_type) > 255:
            raise ValueError
        modified_at = None
        if modified_raw is not None:
            if not isinstance(modified_raw, str):
                raise ValueError
            modified_at = datetime.fromisoformat(modified_raw.replace("Z", "+00:00"))
            if modified_at.tzinfo is None:
                raise ValueError
        if version is not None and (
            not isinstance(version, str)
            or not version
            or len(version) > _MAX_IDENTIFIER_CHARS
        ):
            raise ValueError
        if not isinstance(parents, list) or any(
            not isinstance(parent, str) or _DRIVE_ID.fullmatch(parent) is None
            for parent in parents
        ):
            raise ValueError
        size_bytes = None
        if size_raw is not None:
            size_bytes = int(size_raw)
            if size_bytes < 0 or isinstance(size_raw, bool):
                raise ValueError
        if not isinstance(trashed, bool):
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise GoogleDriveAdapterError(GoogleDriveErrorCode.INVALID_RESPONSE) from exc
    return GoogleDriveFile(
        file_id=_identifier(value.get("id")),
        name=name,
        mime_type=mime_type,
        modified_at=modified_at,
        version=version,
        parents=tuple(parents),
        size_bytes=size_bytes,
        trashed=trashed,
    )


def _map_provider_error(exc: Exception) -> GoogleDriveAdapterError:
    if isinstance(exc, GoogleDriveAdapterError):
        return exc
    if isinstance(exc, RefreshError):
        response = exc.args[1] if len(exc.args) > 1 else None
        if isinstance(response, Mapping) and response.get("error") == "invalid_grant":
            return GoogleDriveAdapterError(GoogleDriveErrorCode.OAUTH_REFRESH_REVOKED)
        return GoogleDriveAdapterError(GoogleDriveErrorCode.UNAUTHORIZED)
    if isinstance(exc, HttpError):
        status = getattr(exc.resp, "status", None)
        if status in (401, 403):
            return GoogleDriveAdapterError(GoogleDriveErrorCode.UNAUTHORIZED)
        if status == 404:
            return GoogleDriveAdapterError(GoogleDriveErrorCode.NOT_FOUND)
        if status == 429:
            return GoogleDriveAdapterError(GoogleDriveErrorCode.RATE_LIMITED)
    return GoogleDriveAdapterError(GoogleDriveErrorCode.TEMPORARILY_UNAVAILABLE)


class _BoundedWriter:
    def __init__(self, destination: BinaryIO, maximum: int) -> None:
        self._destination = destination
        self._maximum = maximum
        self.count = 0

    def write(self, payload: bytes) -> int:
        if not isinstance(payload, bytes) or self.count + len(payload) > self._maximum:
            raise GoogleDriveAdapterError(GoogleDriveErrorCode.FILE_TOO_LARGE)
        written = self._destination.write(payload)
        if written != len(payload):
            raise GoogleDriveAdapterError(GoogleDriveErrorCode.TEMPORARILY_UNAVAILABLE)
        self.count += written
        return written


class GoogleDriveAdapter:
    def __init__(
        self,
        service: object,
        *,
        downloader_factory: Callable[..., object] = MediaIoBaseDownload,
    ) -> None:
        self._service = service
        self._downloader_factory = downloader_factory

    @classmethod
    def from_secret_store(
        cls,
        session: object,
        *,
        tenant_id: uuid.UUID,
        credential_ref: object,
        secret_store: SecretStore,
        service_builder: Callable[..., object] = build,
    ) -> "GoogleDriveAdapter":
        if not isinstance(tenant_id, uuid.UUID) or not isinstance(credential_ref, uuid.UUID):
            raise GoogleDriveAdapterError(GoogleDriveErrorCode.CREDENTIAL_INVALID)
        try:
            raw = secret_store.read(session, tenant_id, credential_ref)
            info = _credential_info(raw)
            credentials = Credentials.from_authorized_user_info(
                info,
                scopes=[DRIVE_READONLY_SCOPE],
            )
            service = service_builder(
                "drive",
                "v3",
                credentials=credentials,
                cache_discovery=False,
            )
        except GoogleDriveAdapterError:
            raise
        except Exception as exc:
            if isinstance(exc, RefreshError):
                raise _map_provider_error(exc) from None
            raise GoogleDriveAdapterError(GoogleDriveErrorCode.CREDENTIAL_INVALID) from None
        return cls(service)

    @staticmethod
    def _execute(request: object) -> object:
        try:
            return request.execute()
        except Exception as exc:  # provider boundary intentionally collapses details
            raise _map_provider_error(exc) from None

    def get_start_page_token(self) -> str:
        response = self._execute(self._service.changes().getStartPageToken())
        if not isinstance(response, Mapping):
            raise GoogleDriveAdapterError(GoogleDriveErrorCode.INVALID_RESPONSE)
        token = _page_token(response.get("startPageToken"))
        if token is None:
            raise GoogleDriveAdapterError(GoogleDriveErrorCode.INVALID_RESPONSE)
        return token

    def inspect_selected_folder(self, folder_id: str) -> GoogleDriveFolder:
        normalized_folder_id = _identifier(folder_id)
        response = self._execute(
            self._service.files().get(
                fileId=normalized_folder_id,
                fields=_FOLDER_FIELDS,
            )
        )
        if not isinstance(response, Mapping):
            raise GoogleDriveAdapterError(GoogleDriveErrorCode.INVALID_RESPONSE)
        name = response.get("name")
        if (
            response.get("id") != normalized_folder_id
            or response.get("mimeType") != _FOLDER_MIME_TYPE
            or response.get("trashed") is not False
            or response.get("driveId") is not None
            or not isinstance(name, str)
            or not name
            or len(name) > 1024
        ):
            raise GoogleDriveAdapterError(GoogleDriveErrorCode.INVALID_RESPONSE)
        return GoogleDriveFolder(folder_id=normalized_folder_id, name=name)

    def get_file_metadata(self, file_id: str) -> GoogleDriveFile:
        normalized_file_id = _identifier(file_id)
        response = self._execute(
            self._service.files().get(
                fileId=normalized_file_id,
                fields=_FILE_FIELDS,
            )
        )
        file = _parse_file(response)
        if file.file_id != normalized_file_id:
            raise GoogleDriveAdapterError(GoogleDriveErrorCode.INVALID_RESPONSE)
        return file

    def list_selected_folder_page(
        self,
        folder_id: str,
        *,
        page_token: str | None,
    ) -> GoogleDriveFilesPage:
        normalized_folder_id = _identifier(folder_id)
        if page_token is not None:
            _page_token(page_token)
        response = self._execute(
            self._service.files().list(
                q=f"'{normalized_folder_id}' in parents and trashed = false",
                spaces="drive",
                pageSize=1000,
                pageToken=page_token,
                fields=f"nextPageToken,files({_FILE_FIELDS})",
            )
        )
        if not isinstance(response, Mapping) or not isinstance(response.get("files"), list):
            raise GoogleDriveAdapterError(GoogleDriveErrorCode.INVALID_RESPONSE)
        return GoogleDriveFilesPage(
            files=tuple(_parse_file(item) for item in response["files"]),
            next_page_token=_page_token(response.get("nextPageToken")),
        )

    def list_changes_page(self, page_token: str) -> GoogleDriveChangesPage:
        normalized_page_token = _page_token(page_token)
        if normalized_page_token is None:
            raise GoogleDriveAdapterError(GoogleDriveErrorCode.INVALID_RESPONSE)
        response = self._execute(
            self._service.changes().list(
                pageToken=normalized_page_token,
                spaces="drive",
                includeRemoved=True,
                pageSize=1000,
                fields=(
                    "nextPageToken,newStartPageToken,changes("
                    f"fileId,removed,file({_FILE_FIELDS}))"
                ),
            )
        )
        if not isinstance(response, Mapping) or not isinstance(response.get("changes"), list):
            raise GoogleDriveAdapterError(GoogleDriveErrorCode.INVALID_RESPONSE)
        changes: list[GoogleDriveChange] = []
        for item in response["changes"]:
            if not isinstance(item, Mapping) or not isinstance(item.get("removed", False), bool):
                raise GoogleDriveAdapterError(GoogleDriveErrorCode.INVALID_RESPONSE)
            removed = item.get("removed", False)
            file_id = _identifier(item.get("fileId"))
            file_value = item.get("file")
            parsed_file = None if removed else _parse_file(file_value)
            changes.append(
                GoogleDriveChange(file_id=file_id, removed=removed, file=parsed_file)
            )
        return GoogleDriveChangesPage(
            changes=tuple(changes),
            next_page_token=_page_token(response.get("nextPageToken")),
            new_start_page_token=_page_token(response.get("newStartPageToken")),
        )

    def download_file(self, file_id: str, destination: BinaryIO, *, max_bytes: int) -> int:
        normalized_file_id = _identifier(file_id)
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer")
        try:
            request = self._service.files().get_media(fileId=normalized_file_id)
            writer = _BoundedWriter(destination, max_bytes)
            downloader = self._downloader_factory(
                writer,
                request,
                chunksize=min(_DOWNLOAD_CHUNK_BYTES, max_bytes),
            )
            done = False
            while not done:
                _status, done = downloader.next_chunk()
            return writer.count
        except Exception as exc:  # provider boundary intentionally collapses details
            raise _map_provider_error(exc) from None
