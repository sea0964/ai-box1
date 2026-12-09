from __future__ import annotations

import base64
import io
import json
import uuid
from collections.abc import Callable, Mapping
from http.cookiejar import Cookie, CookieJar
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest
from pydantic import SecretStr

from app.dify_runtime_bootstrap_adapter import (
    DifyConsoleBootstrapClient,
    DifyOwnerSetupState,
    DifyRuntimeBootstrapAdapter,
)
from app.runtime_adapter import RuntimeAdapterError, RuntimeAdapterErrorCode


class SequenceTransport:
    def __init__(self, responses: list[dict[str, Any] | RuntimeAdapterError]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, object]] = []

    def request(
        self,
        method: str,
        path: str,
        json_body: Mapping[str, object] | None = None,
        query: Mapping[str, str | int] | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "method": method,
                "path": path,
                "json_body": dict(json_body) if json_body is not None else None,
                "query": dict(query) if query is not None else None,
            }
        )
        if not self.responses:
            raise AssertionError("unexpected transport call")
        response = self.responses.pop(0)
        if isinstance(response, RuntimeAdapterError):
            raise response
        return response


@pytest.mark.parametrize("data", [[], [{"provider": "langgenius/ollama/ollama", "models": []}]])
def test_multilingual_capability_missing_fails_before_dataset_write(data):
    transport = SequenceTransport([{"data": data}])
    adapter = DifyRuntimeBootstrapAdapter(transport, profile="multilingual-v1")
    with pytest.raises(RuntimeAdapterError):
        adapter.validate_embedding_capability()
    assert [call["method"] for call in transport.calls] == ["GET"]


def test_multilingual_capability_accepts_active_bge_m3():
    transport = SequenceTransport([{"data": [{
        "provider": "langgenius/ollama/ollama", "models": [{
            "model": "bge-m3", "model_type": "text-embedding", "status": "active",
        }],
    }]}])
    DifyRuntimeBootstrapAdapter(transport, profile="multilingual-v1").validate_embedding_capability()


def test_multilingual_bootstrap_creates_exact_native_profile():
    dataset_id = uuid.uuid4()
    detail = dataset_detail(dataset_id, "isolated")
    detail.update(indexing_technique="high_quality", embedding_model="bge-m3",
        embedding_model_provider="langgenius/ollama/ollama",
        retrieval_model_dict={"search_method": "semantic_search", "reranking_enable": False,
                              "score_threshold_enabled": False})
    transport = SequenceTransport([detail])
    adapter = DifyRuntimeBootstrapAdapter(transport, profile="multilingual-v1")
    assert adapter._create_or_reconcile_dataset("isolated") == str(dataset_id)
    body = transport.calls[0]["json_body"]
    assert body["indexing_technique"] == "high_quality"
    assert body["embedding_model"] == "bge-m3"
    assert body["embedding_model_provider"] == "langgenius/ollama/ollama"
    assert body["retrieval_model"] == {"search_method": "semantic_search", "reranking_enable": False,
        "score_threshold_enabled": False, "top_k": 10}


def test_multilingual_bootstrap_refuses_legacy_dataset():
    dataset_id = uuid.uuid4()
    transport = SequenceTransport([dataset_detail(dataset_id, "isolated")])
    adapter = DifyRuntimeBootstrapAdapter(transport, profile="multilingual-v1")
    with pytest.raises(RuntimeAdapterError):
        adapter.validate_existing_dataset(runtime_dataset_id=str(dataset_id), expected_name="isolated")
    assert len(transport.calls) == 1


class FakeResponse:
    def __init__(self, payload: bytes, status: int = 200) -> None:
        self.payload = payload
        self.status = status

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self, limit: int = -1) -> bytes:
        return self.payload if limit < 0 else self.payload[:limit]


class SequenceOpener:
    def __init__(
        self,
        responses: list[FakeResponse | Exception],
        after_open: list[Callable[[], None] | None] | None = None,
    ) -> None:
        self.responses = list(responses)
        self.after_open = list(after_open or [None] * len(responses))
        self.requests: list[tuple[Request, float]] = []

    def open(self, request: Request, timeout: float) -> FakeResponse:
        self.requests.append((request, timeout))
        if not self.responses:
            raise AssertionError("unexpected console request")
        response = self.responses.pop(0)
        callback = self.after_open.pop(0)
        if callback is not None:
            callback()
        if isinstance(response, Exception):
            raise response
        return response


def csrf_cookie(value: str) -> Cookie:
    return Cookie(
        version=0,
        name="csrf_token",
        value=value,
        port=None,
        port_specified=False,
        domain="runtime.internal",
        domain_specified=True,
        domain_initial_dot=False,
        path="/",
        path_specified=True,
        secure=False,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest={},
        rfc2109=False,
    )


def dataset_detail(dataset_id: uuid.UUID, name: str) -> dict[str, object]:
    return {
        "id": str(dataset_id),
        "name": name,
        "provider": "vendor",
        "permission": "only_me",
        "indexing_technique": "economy",
    }


def metadata_detail(metadata_id: uuid.UUID) -> dict[str, object]:
    return {
        "id": str(metadata_id),
        "name": "aibox_runtime_mapping_id",
        "type": "string",
        "count": 0,
    }


def test_service_bootstrap_provisions_dataset_metadata_and_directly_validates_id() -> None:
    knowledge_base_id = uuid.uuid4()
    generation = "generation-2026-08-30"
    dataset_id = uuid.uuid4()
    metadata_id = uuid.uuid4()
    name = DifyRuntimeBootstrapAdapter.dataset_name(knowledge_base_id, generation)
    transport = SequenceTransport(
        [
            dataset_detail(dataset_id, name),
            metadata_detail(metadata_id),
            {"doc_metadata": [metadata_detail(metadata_id)], "built_in_field_enabled": False},
            dataset_detail(dataset_id, name),
            {"doc_metadata": [metadata_detail(metadata_id)], "built_in_field_enabled": False},
        ]
    )

    result = DifyRuntimeBootstrapAdapter(transport).provision_dataset(
        knowledge_base_id=knowledge_base_id,
        runtime_generation_id=generation,
    )

    assert result.runtime_dataset_id == str(dataset_id)
    assert result.dataset_name == name
    assert result.metadata_id == str(metadata_id)
    assert transport.calls == [
        {
            "method": "POST",
            "path": "/v1/datasets",
            "json_body": {
                "name": name,
                "description": "AI Box managed runtime dataset",
                "indexing_technique": "economy",
                "permission": "only_me",
                "provider": "vendor",
            },
            "query": None,
        },
        {
            "method": "POST",
            "path": f"/v1/datasets/{dataset_id}/metadata",
            "json_body": {"type": "string", "name": "aibox_runtime_mapping_id"},
            "query": None,
        },
        {
            "method": "GET",
            "path": f"/v1/datasets/{dataset_id}/metadata",
            "json_body": None,
            "query": None,
        },
        {
            "method": "GET",
            "path": f"/v1/datasets/{dataset_id}",
            "json_body": None,
            "query": None,
        },
        {
            "method": "GET",
            "path": f"/v1/datasets/{dataset_id}/metadata",
            "json_body": None,
            "query": None,
        },
    ]


def test_existing_dataset_identity_probe_is_read_only_and_exact() -> None:
    knowledge_base_id = uuid.uuid4()
    generation = "generation-2026-09-06"
    dataset_id = uuid.uuid4()
    name = DifyRuntimeBootstrapAdapter.dataset_name(knowledge_base_id, generation)
    transport = SequenceTransport([dataset_detail(dataset_id, name)])

    validated = DifyRuntimeBootstrapAdapter(transport).validate_existing_dataset(
        runtime_dataset_id=str(dataset_id),
        expected_name=name,
    )

    assert validated == str(dataset_id)
    assert transport.calls == [
        {
            "method": "GET",
            "path": f"/v1/datasets/{dataset_id}",
            "json_body": None,
            "query": None,
        }
    ]


def test_existing_provisioned_dataset_probe_validates_mapping_metadata_read_only() -> None:
    knowledge_base_id = uuid.uuid4()
    generation = "generation-2026-09-10"
    dataset_id = uuid.uuid4()
    metadata_id = uuid.uuid4()
    name = DifyRuntimeBootstrapAdapter.dataset_name(knowledge_base_id, generation)
    transport = SequenceTransport(
        [
            dataset_detail(dataset_id, name),
            {
                "doc_metadata": [metadata_detail(metadata_id)],
                "built_in_field_enabled": False,
            },
        ]
    )

    result = DifyRuntimeBootstrapAdapter(
        transport
    ).validate_existing_provisioned_dataset(
        knowledge_base_id=knowledge_base_id,
        runtime_generation_id=generation,
        runtime_dataset_id=str(dataset_id),
    )

    assert result.runtime_dataset_id == str(dataset_id)
    assert result.dataset_name == name
    assert result.metadata_id == str(metadata_id)
    assert [call["method"] for call in transport.calls] == ["GET", "GET"]
    assert transport.calls[0]["path"] == f"/v1/datasets/{dataset_id}"
    assert transport.calls[1]["path"] == f"/v1/datasets/{dataset_id}/metadata"


@pytest.mark.parametrize(
    "metadata_items",
    [
        [],
        [metadata_detail(uuid.uuid4()), metadata_detail(uuid.uuid4())],
        [{**metadata_detail(uuid.uuid4()), "type": "number"}],
    ],
)
def test_existing_provisioned_dataset_probe_rejects_mapping_metadata_drift(
    metadata_items: list[dict[str, object]],
) -> None:
    knowledge_base_id = uuid.uuid4()
    generation = "generation-metadata-drift"
    dataset_id = uuid.uuid4()
    name = DifyRuntimeBootstrapAdapter.dataset_name(knowledge_base_id, generation)
    transport = SequenceTransport(
        [
            dataset_detail(dataset_id, name),
            {"doc_metadata": metadata_items, "built_in_field_enabled": False},
        ]
    )

    with pytest.raises(RuntimeAdapterError) as exc_info:
        DifyRuntimeBootstrapAdapter(
            transport
        ).validate_existing_provisioned_dataset(
            knowledge_base_id=knowledge_base_id,
            runtime_generation_id=generation,
            runtime_dataset_id=str(dataset_id),
        )

    assert exc_info.value.code is RuntimeAdapterErrorCode.INVALID_RESPONSE
    assert all(call["method"] == "GET" for call in transport.calls)


def test_existing_provisioned_dataset_probe_rejects_dataset_name_drift_without_post() -> None:
    knowledge_base_id = uuid.uuid4()
    generation = "generation-name-drift"
    dataset_id = uuid.uuid4()
    transport = SequenceTransport(
        [dataset_detail(dataset_id, "wrong-name")]
    )

    with pytest.raises(RuntimeAdapterError) as exc_info:
        DifyRuntimeBootstrapAdapter(
            transport
        ).validate_existing_provisioned_dataset(
            knowledge_base_id=knowledge_base_id,
            runtime_generation_id=generation,
            runtime_dataset_id=str(dataset_id),
        )

    assert exc_info.value.code is RuntimeAdapterErrorCode.INVALID_RESPONSE
    assert [call["method"] for call in transport.calls] == ["GET"]


def test_dataset_name_is_deterministic_bounded_and_contains_no_customer_text() -> None:
    knowledge_base_id = uuid.uuid4()
    generation = "runtime generation with customer-name-and-document-title"

    first = DifyRuntimeBootstrapAdapter.dataset_name(knowledge_base_id, generation)
    second = DifyRuntimeBootstrapAdapter.dataset_name(knowledge_base_id, generation)

    assert first == second
    assert len(first) <= 40
    assert first.startswith("aibox-")
    assert "customer" not in first
    assert "document" not in first
    assert generation not in first


@pytest.mark.parametrize(
    "create_error",
    [
        RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE),
        RuntimeAdapterError(RuntimeAdapterErrorCode.REJECTED),
    ],
)
def test_ambiguous_or_duplicate_dataset_create_reconciles_one_exact_name(
    create_error: RuntimeAdapterError,
) -> None:
    knowledge_base_id = uuid.uuid4()
    generation = "generation-reconcile"
    dataset_id = uuid.uuid4()
    metadata_id = uuid.uuid4()
    name = DifyRuntimeBootstrapAdapter.dataset_name(knowledge_base_id, generation)
    transport = SequenceTransport(
        [
            create_error,
            {
                "data": [dataset_detail(dataset_id, name)],
                "has_more": False,
                "limit": 100,
                "total": 1,
                "page": 1,
            },
            metadata_detail(metadata_id),
            {"doc_metadata": [metadata_detail(metadata_id)], "built_in_field_enabled": False},
            dataset_detail(dataset_id, name),
            {"doc_metadata": [metadata_detail(metadata_id)], "built_in_field_enabled": False},
        ]
    )

    result = DifyRuntimeBootstrapAdapter(transport).provision_dataset(
        knowledge_base_id=knowledge_base_id,
        runtime_generation_id=generation,
    )

    assert result.runtime_dataset_id == str(dataset_id)
    assert transport.calls[1]["query"] == {"page": 1, "limit": 100, "keyword": name}


@pytest.mark.parametrize("matches", [0, 2])
def test_dataset_reconciliation_fails_closed_on_zero_or_multiple_exact_matches(
    matches: int,
) -> None:
    knowledge_base_id = uuid.uuid4()
    generation = "generation-ambiguous"
    name = DifyRuntimeBootstrapAdapter.dataset_name(knowledge_base_id, generation)
    data = [dataset_detail(uuid.uuid4(), name) for _ in range(matches)]
    transport = SequenceTransport(
        [
            RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE),
            {"data": data, "has_more": False, "limit": 100, "total": matches, "page": 1},
        ]
    )

    with pytest.raises(RuntimeAdapterError) as exc_info:
        DifyRuntimeBootstrapAdapter(transport).provision_dataset(
            knowledge_base_id=knowledge_base_id,
            runtime_generation_id=generation,
        )

    assert exc_info.value.code is RuntimeAdapterErrorCode.AMBIGUOUS_WRITE


def test_metadata_create_ambiguity_reconciles_exact_name_and_type() -> None:
    knowledge_base_id = uuid.uuid4()
    generation = "metadata-reconcile"
    dataset_id = uuid.uuid4()
    metadata_id = uuid.uuid4()
    name = DifyRuntimeBootstrapAdapter.dataset_name(knowledge_base_id, generation)
    transport = SequenceTransport(
        [
            dataset_detail(dataset_id, name),
            RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE),
            {"doc_metadata": [metadata_detail(metadata_id)], "built_in_field_enabled": False},
            dataset_detail(dataset_id, name),
            {"doc_metadata": [metadata_detail(metadata_id)], "built_in_field_enabled": False},
        ]
    )

    result = DifyRuntimeBootstrapAdapter(transport).provision_dataset(
        knowledge_base_id=knowledge_base_id,
        runtime_generation_id=generation,
    )

    assert result.metadata_id == str(metadata_id)


def test_direct_dataset_and_metadata_response_shapes_are_strictly_validated() -> None:
    knowledge_base_id = uuid.uuid4()
    generation = "strict-validation"
    dataset_id = uuid.uuid4()
    metadata_id = uuid.uuid4()
    name = DifyRuntimeBootstrapAdapter.dataset_name(knowledge_base_id, generation)
    transport = SequenceTransport(
        [
            dataset_detail(dataset_id, name),
            metadata_detail(metadata_id),
            {
                "doc_metadata": [
                    {**metadata_detail(metadata_id), "type": "number"},
                ],
                "built_in_field_enabled": False,
            },
        ]
    )

    with pytest.raises(RuntimeAdapterError) as exc_info:
        DifyRuntimeBootstrapAdapter(transport).provision_dataset(
            knowledge_base_id=knowledge_base_id,
            runtime_generation_id=generation,
        )

    assert exc_info.value.code is RuntimeAdapterErrorCode.INVALID_RESPONSE


def test_console_login_uses_secretstr_cookie_csrf_and_exact_token_path() -> None:
    password = "owner-password-super-secret"
    token = "dataset-token-super-secret"
    csrf = "csrf-super-secret"
    cookies = CookieJar()
    opener = SequenceOpener(
        [
            FakeResponse(b'{"result":"success"}'),
            FakeResponse(json.dumps({"token": token}).encode("utf-8")),
        ],
        after_open=[lambda: cookies.set_cookie(csrf_cookie(csrf)), None],
    )
    client = DifyConsoleBootstrapClient(
        base_url="http://runtime.internal:5001",
        runtime_version="1.17.0",
        opener=opener,
        cookies=cookies,
        timeout_seconds=3,
    )

    client.login("owner@aibox.invalid", SecretStr(password))
    minted = client.mint_dataset_service_token()

    assert isinstance(minted, SecretStr)
    assert minted.get_secret_value() == token
    login_request, login_timeout = opener.requests[0]
    login_body = json.loads(bytes(login_request.data or b"{}"))
    assert login_request.full_url == "http://runtime.internal:5001/console/api/login"
    assert login_body == {
        "email": "owner@aibox.invalid",
        "password": base64.b64encode(password.encode()).decode("ascii"),
        "remember_me": False,
    }
    assert login_timeout == 3
    token_request, _ = opener.requests[1]
    assert token_request.full_url == (
        "http://runtime.internal:5001/console/api/datasets/api-keys"
    )
    assert token_request.get_header("X-csrf-token") == csrf
    assert password not in repr(client)
    assert token not in repr(client)
    assert csrf not in repr(client)


def test_console_ensure_dataset_token_reuses_the_single_existing_key() -> None:
    token = "existing-dataset-token-super-secret"
    csrf = "csrf-super-secret"
    cookies = CookieJar()
    opener = SequenceOpener(
        [
            FakeResponse(b'{"result":"success"}'),
            FakeResponse(json.dumps({"data": [{"token": token}]}).encode("utf-8")),
        ],
        after_open=[lambda: cookies.set_cookie(csrf_cookie(csrf)), None],
    )
    client = DifyConsoleBootstrapClient(
        base_url="http://runtime.internal:5001",
        runtime_version="1.17.0",
        opener=opener,
        cookies=cookies,
        timeout_seconds=3,
    )

    client.login("owner@aibox.invalid", SecretStr("owner-password-super-secret"))
    ensured = client.ensure_dataset_service_token()

    assert ensured.get_secret_value() == token
    assert [request.get_method() for request, _ in opener.requests] == ["POST", "GET"]
    assert opener.requests[1][0].full_url == (
        "http://runtime.internal:5001/console/api/datasets/api-keys"
    )


def test_console_ensure_dataset_token_refuses_ambiguous_existing_keys() -> None:
    csrf = "csrf-super-secret"
    cookies = CookieJar()
    opener = SequenceOpener(
        [
            FakeResponse(b'{"result":"success"}'),
            FakeResponse(
                json.dumps(
                    {"data": [{"token": "dataset-token-one"}, {"token": "dataset-token-two"}]}
                ).encode("utf-8")
            ),
        ],
        after_open=[lambda: cookies.set_cookie(csrf_cookie(csrf)), None],
    )
    client = DifyConsoleBootstrapClient(
        base_url="http://runtime.internal:5001",
        runtime_version="1.17.0",
        opener=opener,
        cookies=cookies,
        timeout_seconds=3,
    )

    client.login("owner@aibox.invalid", SecretStr("owner-password-super-secret"))
    with pytest.raises(RuntimeAdapterError) as exc_info:
        client.ensure_dataset_service_token()

    assert exc_info.value.code is RuntimeAdapterErrorCode.INVALID_RESPONSE


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"step": "not_started"}, DifyOwnerSetupState.NOT_STARTED),
        ({"step": "finished", "setup_at": "2026-09-10T00:00:00Z"}, DifyOwnerSetupState.FINISHED),
    ],
)
def test_console_owner_setup_state_accepts_only_dify_117_contract(
    payload: dict[str, object],
    expected: DifyOwnerSetupState,
) -> None:
    client = DifyConsoleBootstrapClient(
        base_url="http://runtime.internal:5001",
        runtime_version="1.17.0",
        opener=SequenceOpener([FakeResponse(json.dumps(payload).encode("utf-8"))]),
    )

    assert client.owner_setup_state() is expected


@pytest.mark.parametrize("payload", [{}, {"step": "running"}, {"step": 1}])
def test_console_owner_setup_state_rejects_unknown_state(payload: dict[str, object]) -> None:
    client = DifyConsoleBootstrapClient(
        base_url="http://runtime.internal:5001",
        runtime_version="1.17.0",
        opener=SequenceOpener([FakeResponse(json.dumps(payload).encode("utf-8"))]),
    )

    with pytest.raises(RuntimeAdapterError) as exc_info:
        client.owner_setup_state()

    assert exc_info.value.code is RuntimeAdapterErrorCode.INVALID_RESPONSE


def test_console_owner_setup_state_timeout_override_is_request_local() -> None:
    opener = SequenceOpener(
        [
            FakeResponse(b'{"step":"not_started"}'),
            FakeResponse(b'{"step":"finished"}'),
        ]
    )
    client = DifyConsoleBootstrapClient(
        base_url="http://runtime.internal:5001",
        runtime_version="1.17.0",
        timeout_seconds=20,
        opener=opener,
    )

    assert client.owner_setup_state(timeout_seconds=0.5) is DifyOwnerSetupState.NOT_STARTED
    assert client.owner_setup_state() is DifyOwnerSetupState.FINISHED
    assert [timeout for _request, timeout in opener.requests] == [0.5, 20]


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_console_owner_setup_state_rejects_invalid_timeout_override(timeout: float) -> None:
    opener = SequenceOpener([FakeResponse(b'{"step":"finished"}')])
    client = DifyConsoleBootstrapClient(
        base_url="http://runtime.internal:5001",
        runtime_version="1.17.0",
        opener=opener,
    )

    with pytest.raises(RuntimeAdapterError) as exc_info:
        client.owner_setup_state(timeout_seconds=timeout)

    assert exc_info.value.code is RuntimeAdapterErrorCode.CONFIGURATION
    assert opener.requests == []


def test_console_dataset_service_token_inventory_is_read_only() -> None:
    token = "existing-dataset-token-super-secret"
    cookies = CookieJar()
    cookies.set_cookie(csrf_cookie("csrf-super-secret"))
    opener = SequenceOpener(
        [FakeResponse(json.dumps({"data": [{"token": token}]}).encode("utf-8"))]
    )
    client = DifyConsoleBootstrapClient(
        base_url="http://runtime.internal:5001",
        runtime_version="1.17.0",
        opener=opener,
        cookies=cookies,
    )

    inventory = client.dataset_service_token_inventory()

    assert len(inventory) == 1
    assert inventory[0].get_secret_value() == token
    assert [request.get_method() for request, _ in opener.requests] == ["GET"]


def test_console_dataset_service_token_inventory_returns_empty_without_minting() -> None:
    cookies = CookieJar()
    cookies.set_cookie(csrf_cookie("csrf-super-secret"))
    opener = SequenceOpener([FakeResponse(b'{"data":[]}')])
    client = DifyConsoleBootstrapClient(
        base_url="http://runtime.internal:5001",
        runtime_version="1.17.0",
        opener=opener,
        cookies=cookies,
    )

    assert client.dataset_service_token_inventory() == ()
    assert [request.get_method() for request, _ in opener.requests] == ["GET"]


def test_console_fresh_setup_uses_controlled_secret_input() -> None:
    password = "new-owner-password-super-secret"
    opener = SequenceOpener(
        [
            FakeResponse(b'{"step":"not_started"}'),
            FakeResponse(b'{"result":"success"}'),
        ]
    )
    client = DifyConsoleBootstrapClient(
        base_url="https://runtime.internal",
        runtime_version="1.17.0",
        opener=opener,
    )

    client.setup_owner(
        email="owner@aibox.invalid",
        display_name="AI Box Installer",
        password=SecretStr(password),
    )

    assert [request.full_url for request, _ in opener.requests] == [
        "https://runtime.internal/console/api/setup",
        "https://runtime.internal/console/api/setup",
    ]
    assert password in bytes(opener.requests[1][0].data or b"").decode("utf-8")
    assert password not in repr(client)


@pytest.mark.parametrize(
    ("base_url", "runtime_version"),
    [
        ("", "1.17.0"),
        ("runtime.internal", "1.17.0"),
        ("ftp://runtime.internal", "1.17.0"),
        ("http://user:password@runtime.internal", "1.17.0"),
        ("http://runtime.internal/base", "1.17.0"),
        ("http://runtime.internal?token=bad", "1.17.0"),
        ("http://runtime.internal", "1.18.0"),
    ],
)
def test_console_rejects_unsafe_origin_or_unreviewed_runtime_version(
    base_url: str,
    runtime_version: str,
) -> None:
    with pytest.raises(RuntimeAdapterError) as exc_info:
        DifyConsoleBootstrapClient(
            base_url=base_url,
            runtime_version=runtime_version,
            opener=SequenceOpener([]),
        )
    assert exc_info.value.code is RuntimeAdapterErrorCode.CONFIGURATION


def test_console_errors_and_limits_never_echo_credentials_or_response_body() -> None:
    sentinel = "owner-password-and-cookie-super-secret"
    http_error = HTTPError(
        url="http://runtime.internal/console/api/login",
        code=302,
        msg=sentinel,
        hdrs=None,
        fp=io.BytesIO(sentinel.encode()),
    )
    client = DifyConsoleBootstrapClient(
        base_url="http://runtime.internal",
        runtime_version="1.17.0",
        opener=SequenceOpener([http_error]),
    )

    with pytest.raises(RuntimeAdapterError) as exc_info:
        client.login("owner@aibox.invalid", SecretStr(sentinel))

    assert exc_info.value.code is RuntimeAdapterErrorCode.INVALID_RESPONSE
    assert sentinel not in str(exc_info.value)
    assert sentinel not in repr(exc_info.value)

    oversized = DifyConsoleBootstrapClient(
        base_url="http://runtime.internal",
        runtime_version="1.17.0",
        opener=SequenceOpener([FakeResponse(b"x" * 10)]),
        max_response_bytes=5,
    )
    with pytest.raises(RuntimeAdapterError) as oversized_error:
        oversized.login("owner@aibox.invalid", SecretStr(sentinel))
    assert oversized_error.value.code is RuntimeAdapterErrorCode.INVALID_RESPONSE

    unavailable = DifyConsoleBootstrapClient(
        base_url="http://runtime.internal",
        runtime_version="1.17.0",
        opener=SequenceOpener([URLError(sentinel)]),
    )
    with pytest.raises(RuntimeAdapterError) as unavailable_error:
        unavailable.login("owner@aibox.invalid", SecretStr(sentinel))
    assert unavailable_error.value.code is RuntimeAdapterErrorCode.UNAVAILABLE
