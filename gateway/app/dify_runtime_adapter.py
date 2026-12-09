from __future__ import annotations

import json
import math
import re
import socket
import time
from collections.abc import Mapping
from collections.abc import Callable
from typing import Any, Literal, Protocol
from urllib.parse import quote
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, OpenerDirector, ProxyHandler, Request, build_opener
from uuid import UUID

from pydantic import SecretStr, ValidationError

from app.runtime_adapter import (
    RuntimeAdapterError,
    RuntimeAdapterErrorCode,
    RuntimeIngestRequest,
    RuntimeIngestResult,
    RuntimeRetrievalCandidate,
    RuntimeRetrievalRequest,
    RuntimeSegmentRef,
)


def _reject_nonstandard_json_constant(_value: str) -> None:
    raise ValueError("non-standard JSON constant")


class JsonTransport(Protocol):
    def request(
        self,
        method: str,
        path: str,
        json_body: Mapping[str, object] | None = None,
        query: Mapping[str, str | int] | None = None,
    ) -> dict[str, Any]: ...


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


class UrllibJsonTransport:
    _MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

    def __init__(
        self,
        *,
        base_url: str,
        api_token: SecretStr,
        timeout_seconds: float = 10,
        max_response_bytes: int = 1_048_576,
        opener: OpenerDirector | None = None,
    ) -> None:
        try:
            parsed = urlsplit(base_url.strip())
            port = parsed.port
        except ValueError:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION) from None

        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
            or isinstance(max_response_bytes, bool)
            or max_response_bytes <= 0
            or not api_token.get_secret_value().strip()
        ):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)

        netloc = parsed.hostname
        if ":" in netloc and not netloc.startswith("["):
            netloc = f"[{netloc}]"
        if port is not None:
            netloc = f"{netloc}:{port}"

        normalized_token = api_token.get_secret_value().strip()
        if any(ord(character) < 32 or ord(character) == 127 for character in normalized_token):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)

        self._origin = urlunsplit((parsed.scheme, netloc, "", "", ""))
        self._api_token = SecretStr(normalized_token)
        self._timeout_seconds = float(timeout_seconds)
        self._max_response_bytes = max_response_bytes
        self._opener = (
            opener
            if opener is not None
            else build_opener(ProxyHandler({}), _NoRedirectHandler())
        )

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
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)
        return parsed.path

    @classmethod
    def _http_error_code(cls, method: str, status: int) -> RuntimeAdapterErrorCode:
        if status in {401, 403}:
            return RuntimeAdapterErrorCode.UNAUTHORIZED
        if status == 429:
            return RuntimeAdapterErrorCode.RATE_LIMITED
        if status == 404:
            return RuntimeAdapterErrorCode.NOT_FOUND
        if 300 <= status < 400:
            return RuntimeAdapterErrorCode.INVALID_RESPONSE
        if status >= 500:
            if method in cls._MUTATING_METHODS:
                return RuntimeAdapterErrorCode.AMBIGUOUS_WRITE
            return RuntimeAdapterErrorCode.UNAVAILABLE
        return RuntimeAdapterErrorCode.REJECTED

    def request(
        self,
        method: str,
        path: str,
        json_body: Mapping[str, object] | None = None,
        query: Mapping[str, str | int] | None = None,
    ) -> dict[str, Any]:
        normalized_method = method.strip().upper()
        if normalized_method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)
        normalized_path = self._validate_path(path)

        data = None
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._api_token.get_secret_value()}",
        }
        if json_body is not None:
            try:
                data = json.dumps(
                    dict(json_body),
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
            except (TypeError, ValueError):
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION) from None
            headers["Content-Type"] = "application/json"

        query_string = ""
        if query:
            if any(not str(key).strip() for key in query):
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)
            query_string = f"?{urlencode(query)}"

        request = Request(
            f"{self._origin}{normalized_path}{query_string}",
            data=data,
            headers=headers,
            method=normalized_method,
        )

        try:
            with self._opener.open(request, timeout=self._timeout_seconds) as response:
                status = int(response.status)
                payload = response.read(self._max_response_bytes + 1)
        except HTTPError as exc:
            raise RuntimeAdapterError(self._http_error_code(normalized_method, exc.code)) from None
        except (TimeoutError, socket.timeout):
            code = (
                RuntimeAdapterErrorCode.AMBIGUOUS_WRITE
                if normalized_method in self._MUTATING_METHODS
                else RuntimeAdapterErrorCode.TIMEOUT
            )
            raise RuntimeAdapterError(code) from None
        except (URLError, OSError):
            code = (
                RuntimeAdapterErrorCode.AMBIGUOUS_WRITE
                if normalized_method in self._MUTATING_METHODS
                else RuntimeAdapterErrorCode.UNAVAILABLE
            )
            raise RuntimeAdapterError(code) from None

        if status < 200 or status >= 300:
            raise RuntimeAdapterError(self._http_error_code(normalized_method, status))
        if len(payload) > self._max_response_bytes:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
        if not payload:
            if status == 204:
                return {}
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)

        try:
            decoded = json.loads(
                payload,
                parse_constant=_reject_nonstandard_json_constant,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE) from None
        if not isinstance(decoded, dict):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
        return decoded


class DifyKnowledgeRuntimeAdapter:
    MAPPING_METADATA_NAME = "aibox_runtime_mapping_id"
    _SEED_TEXT = "AI Box runtime bootstrap"
    _RUNTIME_SEGMENT_SUFFIX = re.compile(
        r"\n\n\[aibox-runtime-segment:([0-9a-f-]{36}):([1-9][0-9]*)\]$"
    )
    _TERMINAL_INDEXING_FAILURES = frozenset({"error", "paused", "stopped"})
    # Dify exposes retrieval as POST even though it is read-only.  A short
    # service restart or indexing hand-off can therefore surface as the
    # generic AMBIGUOUS_WRITE transport code.  Retrying only this retrieval
    # boundary is safe and prevents READY -> immediate TOOL_FAILED races.
    _RETRIEVE_TRANSIENT_ERRORS = frozenset(
        {
            RuntimeAdapterErrorCode.AMBIGUOUS_WRITE,
            RuntimeAdapterErrorCode.RATE_LIMITED,
            RuntimeAdapterErrorCode.TIMEOUT,
            RuntimeAdapterErrorCode.UNAVAILABLE,
        }
    )
    _RETRIEVE_RETRY_ATTEMPTS = 30

    def __init__(
        self,
        transport: JsonTransport,
        *,
        indexing_technique: Literal["economy", "high_quality"] = "economy",
        discover_dataset_profile: bool = False,
        indexing_timeout_seconds: float = 60,
        poll_interval_seconds: float = 1,
        segment_batch_size: int = 100,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if (
            indexing_technique not in {"economy", "high_quality"}
            or not math.isfinite(indexing_timeout_seconds)
            or indexing_timeout_seconds <= 0
            or not math.isfinite(poll_interval_seconds)
            or poll_interval_seconds < 0
            or isinstance(segment_batch_size, bool)
            or segment_batch_size <= 0
        ):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)
        self._transport = transport
        self._indexing_technique = indexing_technique
        self._discover_dataset_profile = discover_dataset_profile
        self._indexing_timeout_seconds = indexing_timeout_seconds
        self._poll_interval_seconds = poll_interval_seconds
        self._segment_batch_size = segment_batch_size
        self._sleep = sleep
        self._monotonic = monotonic

    @staticmethod
    def _uuid_segment(value: str) -> str:
        try:
            return str(UUID(value.strip()))
        except (AttributeError, ValueError):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION) from None

    @staticmethod
    def _response_uuid(value: object) -> str:
        if not isinstance(value, str):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
        try:
            return str(UUID(value.strip()))
        except ValueError:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE) from None

    def _metadata_id(self, dataset_id: str) -> str:
        response = self._transport.request("GET", f"/v1/datasets/{dataset_id}/metadata")
        metadata = response.get("doc_metadata")
        if not isinstance(metadata, list):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)

        matches: list[str] = []
        for item in metadata:
            if not isinstance(item, dict):
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
            if item.get("name") == self.MAPPING_METADATA_NAME:
                matches.append(self._response_uuid(item.get("id")))
        if len(matches) != 1:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)
        return matches[0]

    def _wait_for_document(self, dataset_id: str, document_id: str, batch_id: str) -> None:
        deadline = self._monotonic() + self._indexing_timeout_seconds
        encoded_batch = quote(batch_id, safe="")
        while True:
            response = self._transport.request(
                "GET",
                f"/v1/datasets/{dataset_id}/documents/{encoded_batch}/indexing-status",
            )
            data = response.get("data")
            if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
            status_item = data[0]
            if self._response_uuid(status_item.get("id")) != document_id:
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
            status = status_item.get("indexing_status")
            if status == "completed":
                return
            if not isinstance(status, str):
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
            if status in self._TERMINAL_INDEXING_FAILURES:
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.REJECTED)
            if self._monotonic() >= deadline:
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.TIMEOUT)
            self._sleep(self._poll_interval_seconds)

    def _seed_segment_ids(self, dataset_id: str, document_id: str) -> tuple[str, ...]:
        page = 1
        segment_ids: list[str] = []
        while True:
            response = self._transport.request(
                "GET",
                f"/v1/datasets/{dataset_id}/documents/{document_id}/segments",
                query={"page": page, "limit": 100},
            )
            data = response.get("data")
            if not isinstance(data, list):
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
            for item in data:
                if not isinstance(item, dict):
                    raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
                segment_ids.append(self._response_uuid(item.get("id")))
            has_more = response.get("has_more")
            if not isinstance(has_more, bool):
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
            if not has_more:
                break
            page += 1
        if not segment_ids or len(segment_ids) != len(set(segment_ids)):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
        return tuple(segment_ids)

    def _create_exact_segments(
        self,
        *,
        dataset_id: str,
        document_id: str,
        request: RuntimeIngestRequest,
    ) -> tuple[RuntimeSegmentRef, ...]:
        created: list[RuntimeSegmentRef] = []
        for offset in range(0, len(request.chunks), self._segment_batch_size):
            batch = request.chunks[offset : offset + self._segment_batch_size]
            # Dify's vector object identity is content-derived. Exact copies in
            # one dataset otherwise overwrite each other's document ownership.
            runtime_contents = [
                self._runtime_segment_content(
                    chunk.text, request.runtime_mapping_id, offset + index
                )
                for index, chunk in enumerate(batch, start=1)
            ]
            try:
                response = self._transport.request(
                    "POST",
                    f"/v1/datasets/{dataset_id}/documents/{document_id}/segments",
                    {"segments": [{"content": content} for content in runtime_contents]},
                )
            except RuntimeAdapterError as exc:
                if exc.code is not RuntimeAdapterErrorCode.AMBIGUOUS_WRITE:
                    raise
                created.extend(
                    self._reconcile_ambiguous_segments(
                        dataset_id=dataset_id,
                        document_id=document_id,
                        request=request,
                        offset=offset,
                        runtime_contents=runtime_contents,
                    )
                )
                continue
            data = response.get("data")
            if not isinstance(data, list) or len(data) != len(batch):
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
            for index, (item, chunk, runtime_content) in enumerate(
                zip(data, batch, runtime_contents, strict=True), start=offset + 1
            ):
                if (
                    not isinstance(item, dict)
                    or item.get("document_id") != document_id
                    or item.get("content") != runtime_content
                    or item.get("status") != "completed"
                    or item.get("enabled") is not True
                ):
                    raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
                try:
                    created.append(
                        RuntimeSegmentRef(
                            runtime_segment_id=self._response_uuid(item.get("id")),
                            position=index,
                            content_hash=chunk.content_hash,
                        )
                    )
                except ValidationError:
                    raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE) from None
        if len({item.runtime_segment_id for item in created}) != len(created):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
        return tuple(created)

    def _reconcile_ambiguous_segments(
        self,
        *,
        dataset_id: str,
        document_id: str,
        request: RuntimeIngestRequest,
        offset: int,
        runtime_contents: list[str],
    ) -> tuple[RuntimeSegmentRef, ...]:
        """Read back an uncertain Dify POST; never write the same batch twice."""
        expected = {content: index for index, content in enumerate(runtime_contents)}
        deadline = self._monotonic() + self._indexing_timeout_seconds
        while True:
            matched: dict[int, RuntimeSegmentRef] = {}
            seen: set[int] = set()
            page = 1
            try:
                while True:
                    response = self._transport.request(
                        "GET",
                        f"/v1/datasets/{dataset_id}/documents/{document_id}/segments",
                        query={"page": page, "limit": 100},
                    )
                    data = response.get("data")
                    has_more = response.get("has_more")
                    if not isinstance(data, list) or not isinstance(has_more, bool):
                        raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
                    for item in data:
                        if not isinstance(item, dict) or item.get("document_id") != document_id:
                            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
                        content = item.get("content")
                        if not isinstance(content, str):
                            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
                        index = expected.get(content)
                        if index is None:
                            marker = self._RUNTIME_SEGMENT_SUFFIX.search(content)
                            if (
                                marker is not None
                                and marker.group(1) == str(request.runtime_mapping_id)
                                and offset < int(marker.group(2)) <= offset + len(runtime_contents)
                            ):
                                raise RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE)
                            continue
                        if index in seen:
                            raise RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE)
                        seen.add(index)
                        if item.get("status") != "completed" or item.get("enabled") is not True:
                            continue
                        matched[index] = RuntimeSegmentRef(
                            runtime_segment_id=self._response_uuid(item.get("id")),
                            position=offset + index + 1,
                            content_hash=request.chunks[offset + index].content_hash,
                        )
                    if not has_more:
                        break
                    page += 1
            except RuntimeAdapterError as exc:
                if exc.code not in {
                    RuntimeAdapterErrorCode.RATE_LIMITED,
                    RuntimeAdapterErrorCode.TIMEOUT,
                    RuntimeAdapterErrorCode.UNAVAILABLE,
                }:
                    raise
            else:
                if len(matched) == len(runtime_contents):
                    return tuple(matched[index] for index in range(len(runtime_contents)))
            if self._monotonic() >= deadline:
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE)
            self._sleep(self._poll_interval_seconds)

    @staticmethod
    def _runtime_segment_content(text: str, mapping_id: UUID, position: int) -> str:
        return f"{text}\n\n[aibox-runtime-segment:{mapping_id}:{position}]"

    @classmethod
    def _original_segment_content(cls, text: str, expected_mapping_id: UUID) -> str:
        match = cls._RUNTIME_SEGMENT_SUFFIX.search(text)
        if match is None:
            return text  # Existing segments remain readable until their normal rebuild.
        if match.group(1) != str(expected_mapping_id):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
        original = text[:match.start()]
        if not original.strip():
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
        return original

    def _wait_for_exact_segments_searchable(
        self,
        *,
        dataset_id: str,
        request: RuntimeIngestRequest,
        segments: tuple[RuntimeSegmentRef, ...],
    ) -> None:
        """Wait until every exact segment is visible to Dify retrieval.

        Dify reports newly-created segments as ``completed`` before its
        asynchronous index/delete tasks have made them searchable.  Product
        readiness must not be published during that window: a user query can
        otherwise hit a refused/empty retrieval endpoint immediately after a
        document is marked READY.
        """
        pending = {
            segment.runtime_segment_id: chunk.text
            for segment, chunk in zip(segments, request.chunks, strict=True)
        }
        deadline = self._monotonic() + self._indexing_timeout_seconds
        top_k = min(50, max(1, len(request.chunks)))
        while pending:
            for segment_id, text in tuple(pending.items()):
                try:
                    candidates = self.retrieve(
                        RuntimeRetrievalRequest(
                            runtime_dataset_id=dataset_id,
                            query=text[:250],
                            allowed_runtime_mapping_ids=(request.runtime_mapping_id,),
                            top_k=top_k,
                        )
                    )
                except RuntimeAdapterError as exc:
                    if exc.code not in self._RETRIEVE_TRANSIENT_ERRORS:
                        raise
                    continue
                if any(
                    candidate.runtime_segment_id == segment_id
                    for candidate in candidates
                ):
                    pending.pop(segment_id, None)
            if not pending:
                return
            if self._monotonic() >= deadline:
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.TIMEOUT)
            self._sleep(self._poll_interval_seconds)

    def ingest(self, request: RuntimeIngestRequest) -> RuntimeIngestResult:
        dataset_id = self._uuid_segment(request.runtime_dataset_id)
        indexing_technique = self._dataset_indexing_technique(dataset_id)
        metadata_id = self._metadata_id(dataset_id)
        create_response = self._transport.request(
            "POST",
            f"/v1/datasets/{dataset_id}/document/create-by-text",
            {
                "name": f"aibox-{request.document_version_id}",
                "text": self._SEED_TEXT,
                "indexing_technique": indexing_technique,
                "doc_form": "text_model",
                "doc_language": "Chinese",
            },
        )
        document = create_response.get("document")
        batch_id = create_response.get("batch")
        if not isinstance(document, dict) or not isinstance(batch_id, str) or not batch_id.strip():
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
        document_id = self._response_uuid(document.get("id"))

        self._wait_for_document(dataset_id, document_id, batch_id.strip())
        for segment_id in self._seed_segment_ids(dataset_id, document_id):
            self._transport.request(
                "DELETE",
                f"/v1/datasets/{dataset_id}/documents/{document_id}/segments/{segment_id}",
            )

        segments = self._create_exact_segments(
            dataset_id=dataset_id,
            document_id=document_id,
            request=request,
        )
        publish_response = self._transport.request(
            "POST",
            f"/v1/datasets/{dataset_id}/documents/metadata",
            {
                "operation_data": [
                    {
                        "document_id": document_id,
                        "metadata_list": [
                            {
                                "id": metadata_id,
                                "name": self.MAPPING_METADATA_NAME,
                                "value": str(request.runtime_mapping_id),
                            }
                        ],
                        "partial_update": True,
                    }
                ]
            },
        )
        if publish_response.get("result") != "success":
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
        self._wait_for_exact_segments_searchable(
            dataset_id=dataset_id,
            request=request,
            segments=segments,
        )
        return RuntimeIngestResult(runtime_document_id=document_id, segments=segments)

    def _dataset_indexing_technique(self, dataset_id: str) -> str:
        if not self._discover_dataset_profile:
            return self._indexing_technique
        payload = self._transport.request("GET", f"/v1/datasets/{dataset_id}")
        if (
            payload.get("id") != dataset_id
            or payload.get("provider") != "vendor"
            or payload.get("permission") != "only_me"
        ):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)
        technique = payload.get("indexing_technique")
        if technique == "economy":
            return "economy"
        retrieval = payload.get("retrieval_model_dict")
        if (
            technique != "high_quality"
            or payload.get("embedding_model") != "bge-m3"
            or payload.get("embedding_model_provider") != "langgenius/ollama/ollama"
            or not isinstance(retrieval, dict)
            or retrieval.get("search_method") != "semantic_search"
            or retrieval.get("reranking_enable") is not False
            or retrieval.get("score_threshold_enabled") is not False
        ):
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.CONFIGURATION)
        return "high_quality"

    def retrieve(self, request: RuntimeRetrievalRequest) -> tuple[RuntimeRetrievalCandidate, ...]:
        if not request.allowed_runtime_mapping_ids:
            return ()
        if len(request.query) > 250:
            raise RuntimeAdapterError(RuntimeAdapterErrorCode.REJECTED)
        dataset_id = self._uuid_segment(request.runtime_dataset_id)
        indexing_technique = self._dataset_indexing_technique(dataset_id)
        search_method = (
            "semantic_search"
            if indexing_technique == "high_quality"
            else "keyword_search"
        )
        candidates: list[RuntimeRetrievalCandidate] = []
        seen_segments: set[str] = set()
        # Dify's metadata filtering endpoint does not reliably implement an
        # ``in`` condition with a list value.  Query each allowed mapping with
        # the provider-supported single-value ``is`` condition, then merge the
        # independently scoped results locally.  This preserves the product
        # allowlist while avoiding an empty result for a multi-document scope.
        for expected_mapping_id in request.allowed_runtime_mapping_ids:
            condition: dict[str, object] = {
                "name": self.MAPPING_METADATA_NAME,
                "comparison_operator": "is",
                "value": str(expected_mapping_id),
            }
            request_body = {
                "query": request.query,
                "retrieval_model": {
                    "search_method": search_method,
                    "reranking_enable": False,
                    "top_k": request.top_k,
                    "score_threshold_enabled": False,
                    "metadata_filtering_conditions": {
                        "logical_operator": "and",
                        "conditions": [condition],
                    },
                },
            }
            for attempt in range(1, self._RETRIEVE_RETRY_ATTEMPTS + 1):
                try:
                    response = self._transport.request(
                        "POST",
                        f"/v1/datasets/{dataset_id}/retrieve",
                        request_body,
                    )
                    break
                except RuntimeAdapterError as exc:
                    if (
                        exc.code not in self._RETRIEVE_TRANSIENT_ERRORS
                        or attempt == self._RETRIEVE_RETRY_ATTEMPTS
                    ):
                        raise
                    self._sleep(self._poll_interval_seconds)
            records = response.get("records")
            if not isinstance(records, list) or len(records) > request.top_k:
                raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)

            for record in records:
                if not isinstance(record, dict):
                    raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
                segment = record.get("segment")
                if not isinstance(segment, dict):
                    raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
                document = segment.get("document")
                if not isinstance(document, dict) or document.get("id") != segment.get("document_id"):
                    raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
                metadata = document.get("doc_metadata")
                if not isinstance(metadata, dict):
                    raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
                raw_mapping_id = metadata.get(self.MAPPING_METADATA_NAME)
                try:
                    mapping_id = UUID(str(raw_mapping_id))
                except (TypeError, ValueError):
                    raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE) from None
                if (
                    mapping_id != expected_mapping_id
                    or segment.get("enabled") is not True
                    or segment.get("status") != "completed"
                ):
                    raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)

                segment_id = self._response_uuid(segment.get("id"))
                if segment_id in seen_segments:
                    raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
                seen_segments.add(segment_id)
                raw_content = segment.get("content")
                if not isinstance(raw_content, str):
                    raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE)
                try:
                    candidates.append(
                        RuntimeRetrievalCandidate(
                            runtime_mapping_id=mapping_id,
                            runtime_document_id=self._response_uuid(segment.get("document_id")),
                            runtime_segment_id=segment_id,
                            text=self._original_segment_content(raw_content, expected_mapping_id),
                            score=record.get("score"),
                        )
                    )
                except ValidationError:
                    raise RuntimeAdapterError(RuntimeAdapterErrorCode.INVALID_RESPONSE) from None

        candidates.sort(
            key=lambda candidate: (
                candidate.score if candidate.score is not None else -math.inf
            ),
            reverse=True,
        )
        # Copies in different authorized documents keep distinct citation
        # lineage, but must not crowd different exact evidence out of top_k.
        # Preserve the score order within both groups and backfill copies when
        # the pool has fewer distinct texts than the requested limit.
        distinct: list[RuntimeRetrievalCandidate] = []
        repeats: list[RuntimeRetrievalCandidate] = []
        seen_text: set[str] = set()
        for candidate in candidates:
            if candidate.text in seen_text:
                repeats.append(candidate)
            else:
                seen_text.add(candidate.text)
                distinct.append(candidate)
        return tuple((distinct + repeats)[: request.top_k])

    def retire_document(self, runtime_dataset_id: str, runtime_document_id: str) -> None:
        dataset_id = self._uuid_segment(runtime_dataset_id)
        document_id = self._uuid_segment(runtime_document_id)
        try:
            self._transport.request(
                "DELETE",
                f"/v1/datasets/{dataset_id}/documents/{document_id}",
            )
        except RuntimeAdapterError as exc:
            if exc.code is RuntimeAdapterErrorCode.NOT_FOUND:
                return
            raise
