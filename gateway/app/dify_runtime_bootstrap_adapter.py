from __future__ import annotations

import base64
import hashlib
import json
import math
import socket
import uuid
from dataclasses import dataclass
from enum import StrEnum
from http.cookiejar import CookieJar
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import (
    HTTPRedirectHandler,
    HTTPCookieProcessor,
    OpenerDirector,
    ProxyHandler,
    Request,
    build_opener,
)

from pydantic import SecretStr

from app.dify_runtime_adapter import JsonTransport
from app.runtime_adapter import RuntimeAdapterError, RuntimeAdapterErrorCode


_SUPPORTED_DIFY_VERSION = "1.17.0"
_MAPPING_METADATA_NAME = "aibox_runtime_mapping_id"
_MAPPING_METADATA_TYPE = "string"
_MAX_RECONCILIATION_PAGES = 20


class DifyOwnerSetupState(StrEnum):
    NOT_STARTED = "NOT_STARTED"
    FINISHED = "FINISHED"


def _reject_nonstandard_json_constant(_value: str) -> None:
    raise ValueError("non-standard JSON constant")


def _configuration_error() -> RuntimeAdapterError:
    return RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)


def _invalid_response() -> RuntimeAdapterError:
    return RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)


def _normalized_text(value: object, *, maximum_length: int) -> str:
    if not isinstance(value, str):
        raise _configuration_error()
    normalized = value.strip()
    if not normalized or len(normalized) > maximum_length:
        raise _configuration_error()
    return normalized


def _response_uuid(value: object) -> str:
    if not isinstance(value, str):
        raise _invalid_response()
    try:
        return str(uuid.UUID(value.strip()))
    except ValueError:
        raise _invalid_response() from None


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
        newurl: str,
    ) -> None:
        return None


class _ConsoleOpener(Protocol):
    def open(self, request: Request, timeout: float) -> object: ...


class DifyConsoleBootstrapClient:
    """Exact-version installer boundary for Dify's first Dataset Service token."""

    def __init__(
        self,
        *,
        base_url: str,
        runtime_version: str,
        timeout_seconds: float = 15,
        max_response_bytes: int = 1_048_576,
        opener: _ConsoleOpener | None = None,
        cookies: CookieJar | None = None,
    ) -> None:
        try:
            parsed = urlsplit(base_url.strip())
            port = parsed.port
        except (AttributeError, ValueError):
            raise _configuration_error() from None
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or runtime_version.strip() != _SUPPORTED_DIFY_VERSION
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
            or isinstance(max_response_bytes, bool)
            or max_response_bytes <= 0
        ):
            raise _configuration_error()

        hostname = parsed.hostname
        if ":" in hostname and not hostname.startswith("["):
            hostname = f"[{hostname}]"
        netloc = hostname if port is None else f"{hostname}:{port}"
        self._origin = urlunsplit((parsed.scheme, netloc, "", "", ""))
        self._timeout_seconds = float(timeout_seconds)
        self._max_response_bytes = max_response_bytes
        self._cookies = cookies if cookies is not None else CookieJar()
        self._opener = (
            opener
            if opener is not None
            else build_opener(
                ProxyHandler({}),
                HTTPCookieProcessor(self._cookies),
                _NoRedirectHandler(),
            )
        )

    def _csrf_token(self) -> str | None:
        matches = [
            cookie.value
            for cookie in self._cookies
            if cookie.name == "csrf_token" and cookie.value
        ]
        if len(matches) != 1:
            return None
        return matches[0]

    @staticmethod
    def _validate_path(path: str) -> str:
        parsed = urlsplit(path)
        if (
            not path.startswith("/")
            or path.startswith("//")
            or parsed.scheme
            or parsed.netloc
            or parsed.query
            or parsed.fragment
            or any(part == ".." for part in parsed.path.split("/"))
        ):
            raise _configuration_error()
        return parsed.path

    @staticmethod
    def _network_error_code(method: str, path: str) -> RuntimeAdapterErrorCode:
        if method == "POST" and path in {
            "/console/api/setup",
            "/console/api/datasets/api-keys",
        }:
            return RuntimeAdapterErrorCode.AMBIGUOUS_WRITE
        return RuntimeAdapterErrorCode.UNAVAILABLE

    @classmethod
    def _http_error_code(
        cls,
        method: str,
        path: str,
        status: int,
    ) -> RuntimeAdapterErrorCode:
        if status in {401, 403}:
            return RuntimeAdapterErrorCode.UNAUTHORIZED
        if status == 429:
            return RuntimeAdapterErrorCode.RATE_LIMITED
        if 300 <= status < 400:
            return RuntimeAdapterErrorCode.INVALID_RESPONSE
        if status >= 500:
            return cls._network_error_code(method, path)
        return RuntimeAdapterErrorCode.REJECTED

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, object] | None = None,
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, object]:
        normalized_method = method.strip().upper()
        if normalized_method not in {"GET", "POST"}:
            raise _configuration_error()
        normalized_path = self._validate_path(path)
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            try:
                data = json.dumps(
                    payload,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
            except (TypeError, ValueError):
                raise _configuration_error() from None
            headers["Content-Type"] = "application/json"
        csrf_token = self._csrf_token()
        if csrf_token is not None:
            headers["X-CSRF-Token"] = csrf_token
        request = Request(
            f"{self._origin}{normalized_path}",
            data=data,
            headers=headers,
            method=normalized_method,
        )
        self._cookies.add_cookie_header(request)
        request_timeout = self._timeout_seconds
        if timeout_seconds is not None:
            if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
                raise _configuration_error()
            request_timeout = float(timeout_seconds)
            if not math.isfinite(request_timeout) or request_timeout <= 0:
                raise _configuration_error()

        try:
            with self._opener.open(request, timeout=request_timeout) as response:
                status = int(response.status)
                body = response.read(self._max_response_bytes + 1)
        except HTTPError as exc:
            raise RuntimeAdapterError(
                self._http_error_code(
                    normalized_method,
                    normalized_path,
                    exc.code,
                )
            ) from None
        except (TimeoutError, socket.timeout, URLError, OSError):
            raise RuntimeAdapterError(
                self._network_error_code(normalized_method, normalized_path)
            ) from None

        if status < 200 or status >= 300:
            raise RuntimeAdapterError(
                self._http_error_code(normalized_method, normalized_path, status)
            )
        if len(body) > self._max_response_bytes or not body:
            raise _invalid_response()
        try:
            decoded = json.loads(
                body,
                parse_constant=_reject_nonstandard_json_constant,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise _invalid_response() from None
        if not isinstance(decoded, dict):
            raise _invalid_response()
        return decoded

    @staticmethod
    def _secret_value(password: SecretStr) -> str:
        if not isinstance(password, SecretStr):
            raise _configuration_error()
        value = password.get_secret_value()
        if not value or len(value) > 1024:
            raise _configuration_error()
        return value

    def owner_setup_state(
        self,
        *,
        timeout_seconds: float | None = None,
    ) -> DifyOwnerSetupState:
        status = self._request(
            "GET",
            "/console/api/setup",
            timeout_seconds=timeout_seconds,
        )
        step = status.get("step")
        if step == "not_started":
            return DifyOwnerSetupState.NOT_STARTED
        if step == "finished":
            return DifyOwnerSetupState.FINISHED
        raise _invalid_response()

    def create_owner(
        self,
        *,
        email: str,
        display_name: str,
        password: SecretStr,
    ) -> None:
        normalized_email = _normalized_text(email, maximum_length=320)
        normalized_display_name = _normalized_text(display_name, maximum_length=255)
        password_value = self._secret_value(password)
        result = self._request(
            "POST",
            "/console/api/setup",
            {
                "email": normalized_email,
                "name": normalized_display_name,
                "password": password_value,
                "language": "en-US",
            },
        )
        if result.get("result") != "success":
            raise _invalid_response()

    def setup_owner(
        self,
        *,
        email: str,
        display_name: str,
        password: SecretStr,
    ) -> None:
        if self.owner_setup_state() is not DifyOwnerSetupState.NOT_STARTED:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.REJECTED)
        self.create_owner(
            email=email,
            display_name=display_name,
            password=password,
        )

    def login(self, email: str, password: SecretStr) -> None:
        normalized_email = _normalized_text(email, maximum_length=320)
        password_value = self._secret_value(password)
        encoded_password = base64.b64encode(password_value.encode("utf-8")).decode("ascii")
        result = self._request(
            "POST",
            "/console/api/login",
            {
                "email": normalized_email,
                "password": encoded_password,
                "remember_me": False,
            },
        )
        if result.get("result") != "success" or self._csrf_token() is None:
            raise _invalid_response()

    @staticmethod
    def _validated_dataset_service_token(raw_token: object) -> SecretStr:
        if not isinstance(raw_token, str):
            raise _invalid_response()
        token = raw_token.strip()
        if (
            not token
            or len(token) > 1024
            or any(ord(character) < 32 or ord(character) == 127 for character in token)
        ):
            raise _invalid_response()
        return SecretStr(token)

    def mint_dataset_service_token(self) -> SecretStr:
        if self._csrf_token() is None:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.UNAUTHORIZED)
        result = self._request("POST", "/console/api/datasets/api-keys")
        return self._validated_dataset_service_token(result.get("token"))

    def dataset_service_token_inventory(self) -> tuple[SecretStr, ...]:
        if self._csrf_token() is None:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.UNAUTHORIZED)
        result = self._request("GET", "/console/api/datasets/api-keys")
        rows = result.get("data")
        if not isinstance(rows, list):
            raise _invalid_response()
        if not rows:
            return ()
        if len(rows) != 1 or not isinstance(rows[0], dict):
            raise _invalid_response()
        return (self._validated_dataset_service_token(rows[0].get("token")),)

    def ensure_dataset_service_token(self) -> SecretStr:
        inventory = self.dataset_service_token_inventory()
        if not inventory:
            return self.mint_dataset_service_token()
        return inventory[0]


@dataclass(frozen=True)
class DifyProvisionedDataset:
    runtime_dataset_id: str
    dataset_name: str
    metadata_id: str


class DifyRuntimeBootstrapAdapter:
    MAPPING_METADATA_NAME = _MAPPING_METADATA_NAME

    def __init__(self, transport: JsonTransport, *, profile: str = "economy") -> None:
        if profile not in {"economy", "multilingual-v1"}:
            raise _configuration_error()
        self._transport = transport
        self._profile = profile

    @staticmethod
    def dataset_name(
        knowledge_base_id: uuid.UUID,
        runtime_generation_id: str,
    ) -> str:
        if not isinstance(knowledge_base_id, uuid.UUID):
            raise _configuration_error()
        generation = _normalized_text(runtime_generation_id, maximum_length=255)
        generation_hash = hashlib.sha256(generation.encode("utf-8")).hexdigest()[:12]
        return f"aibox-{knowledge_base_id.hex[:12]}-{generation_hash}"

    def validate_existing_dataset(
        self,
        *,
        runtime_dataset_id: str,
        expected_name: str,
    ) -> str:
        dataset_id = _response_uuid(runtime_dataset_id)
        name = _normalized_text(expected_name, maximum_length=255)
        response = self._transport.request("GET", f"/v1/datasets/{dataset_id}")
        return self._validate_dataset(
            response,
            expected_name=name,
            expected_id=dataset_id,
        )

    def validate_existing_provisioned_dataset(
        self,
        *,
        knowledge_base_id: uuid.UUID,
        runtime_generation_id: str,
        runtime_dataset_id: str,
    ) -> DifyProvisionedDataset:
        dataset_id = _response_uuid(runtime_dataset_id)
        name = self.dataset_name(knowledge_base_id, runtime_generation_id)
        dataset = self._transport.request("GET", f"/v1/datasets/{dataset_id}")
        self._validate_dataset(
            dataset,
            expected_name=name,
            expected_id=dataset_id,
        )
        metadata = self._transport.request(
            "GET",
            f"/v1/datasets/{dataset_id}/metadata",
        )
        metadata_id = self._metadata_id(
            metadata,
            created_id=None,
            missing_or_duplicate_code=RuntimeAdapterErrorCode.INVALID_RESPONSE,
        )
        return DifyProvisionedDataset(
            runtime_dataset_id=dataset_id,
            dataset_name=name,
            metadata_id=metadata_id,
        )

    def _validate_dataset(
        self,
        payload: object,
        *,
        expected_name: str,
        expected_id: str | None = None,
    ) -> str:
        if not isinstance(payload, dict):
            raise _invalid_response()
        dataset_id = _response_uuid(payload.get("id"))
        if (
            (expected_id is not None and dataset_id != expected_id)
            or payload.get("name") != expected_name
            or payload.get("provider") != "vendor"
            or payload.get("permission") != "only_me"
            or payload.get("indexing_technique") != (
                "high_quality" if self._profile == "multilingual-v1" else "economy"
            )
        ):
            raise _invalid_response()
        if self._profile == "multilingual-v1":
            retrieval = payload.get("retrieval_model_dict")
            if (
                payload.get("embedding_model") != "bge-m3"
                or payload.get("embedding_model_provider") != "langgenius/ollama/ollama"
                or not isinstance(retrieval, dict)
                or retrieval.get("search_method") != "semantic_search"
                or retrieval.get("reranking_enable") is not False
                or retrieval.get("score_threshold_enabled") is not False
            ):
                raise _invalid_response()
        return dataset_id

    def _reconcile_dataset(self, expected_name: str) -> str:
        matches: list[str] = []
        page = 1
        while page <= _MAX_RECONCILIATION_PAGES:
            response = self._transport.request(
                "GET",
                "/v1/datasets",
                query={"page": page, "limit": 100, "keyword": expected_name},
            )
            data = response.get("data")
            has_more = response.get("has_more")
            if (
                not isinstance(data, list)
                or not isinstance(has_more, bool)
                or response.get("page") != page
                or response.get("limit") != 100
                or not isinstance(response.get("total"), int)
            ):
                raise _invalid_response()
            for item in data:
                if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                    raise _invalid_response()
                if item.get("name") == expected_name:
                    matches.append(
                        self._validate_dataset(item, expected_name=expected_name)
                    )
            if not has_more:
                break
            page += 1
        else:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE)
        if len(matches) != 1:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE)
        return matches[0]

    def validate_embedding_capability(self) -> None:
        """Check native model availability without creating derived state."""
        if self._profile != "multilingual-v1":
            return
        response = self._transport.request(
            "GET", "/v1/workspaces/current/models/model-types/text-embedding"
        )
        providers = response.get("data")
        if not isinstance(providers, list):
            raise _invalid_response()
        for provider in providers:
            if not isinstance(provider, dict) or provider.get("provider") != "langgenius/ollama/ollama":
                continue
            models = provider.get("models")
            if isinstance(models, list) and any(
                isinstance(model, dict)
                and model.get("model") == "bge-m3"
                and model.get("model_type") == "text-embedding"
                and model.get("status") == "active"
                for model in models
            ):
                return
        raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)

    def _create_or_reconcile_dataset(self, expected_name: str) -> str:
        profile_fields: dict[str, object] = {"indexing_technique": "economy"}
        if self._profile == "multilingual-v1":
            profile_fields = {
                "indexing_technique": "high_quality",
                "embedding_model": "bge-m3",
                "embedding_model_provider": "langgenius/ollama/ollama",
                "retrieval_model": {
                    "search_method": "semantic_search", "reranking_enable": False,
                    "score_threshold_enabled": False, "top_k": 10,
                },
            }
        try:
            response = self._transport.request(
                "POST",
                "/v1/datasets",
                {
                    "name": expected_name,
                    "description": "AI Box managed runtime dataset",
                    **profile_fields,
                    "permission": "only_me",
                    "provider": "vendor",
                },
            )
        except RuntimeAdapterError as exc:
            if exc.code not in {
                RuntimeAdapterErrorCode.AMBIGUOUS_WRITE,
                RuntimeAdapterErrorCode.REJECTED,
            }:
                raise
            return self._reconcile_dataset(expected_name)
        return self._validate_dataset(response, expected_name=expected_name)

    @staticmethod
    def _metadata_id(
        response: object,
        *,
        created_id: str | None,
        missing_or_duplicate_code: RuntimeAdapterErrorCode = (
            RuntimeAdapterErrorCode.AMBIGUOUS_WRITE
        ),
    ) -> str:
        if not isinstance(response, dict):
            raise _invalid_response()
        items = response.get("doc_metadata")
        if not isinstance(items, list):
            raise _invalid_response()
        matches: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                raise _invalid_response()
            name = item.get("name")
            metadata_type = item.get("type")
            if name == _MAPPING_METADATA_NAME and metadata_type != _MAPPING_METADATA_TYPE:
                raise _invalid_response()
            if name == _MAPPING_METADATA_NAME and metadata_type == _MAPPING_METADATA_TYPE:
                matches.append(_response_uuid(item.get("id")))
        if len(matches) != 1:
            code = (
                missing_or_duplicate_code
                if created_id is None
                else RuntimeAdapterErrorCode.INVALID_RESPONSE
            )
            raise RuntimeAdapterError(code)
        if created_id is not None and matches[0] != created_id:
            raise _invalid_response()
        return matches[0]

    def _create_or_reconcile_metadata(self, dataset_id: str) -> str:
        created_id: str | None = None
        try:
            created = self._transport.request(
                "POST",
                f"/v1/datasets/{dataset_id}/metadata",
                {"type": _MAPPING_METADATA_TYPE, "name": _MAPPING_METADATA_NAME},
            )
            if (
                created.get("name") != _MAPPING_METADATA_NAME
                or created.get("type") != _MAPPING_METADATA_TYPE
            ):
                raise _invalid_response()
            created_id = _response_uuid(created.get("id"))
        except RuntimeAdapterError as exc:
            if exc.code not in {
                RuntimeAdapterErrorCode.AMBIGUOUS_WRITE,
                RuntimeAdapterErrorCode.REJECTED,
            }:
                raise
        response = self._transport.request(
            "GET",
            f"/v1/datasets/{dataset_id}/metadata",
        )
        return self._metadata_id(response, created_id=created_id)

    def provision_dataset(
        self,
        *,
        knowledge_base_id: uuid.UUID,
        runtime_generation_id: str,
    ) -> DifyProvisionedDataset:
        name = self.dataset_name(knowledge_base_id, runtime_generation_id)
        dataset_id = self._create_or_reconcile_dataset(name)
        metadata_id = self._create_or_reconcile_metadata(dataset_id)
        validated = self.validate_existing_provisioned_dataset(
            knowledge_base_id=knowledge_base_id,
            runtime_generation_id=runtime_generation_id,
            runtime_dataset_id=dataset_id,
        )
        if validated.metadata_id != metadata_id:
            raise _invalid_response()
        return DifyProvisionedDataset(
            runtime_dataset_id=dataset_id,
            dataset_name=name,
            metadata_id=metadata_id,
        )
