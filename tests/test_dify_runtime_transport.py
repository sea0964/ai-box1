from __future__ import annotations

import io
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest
from pydantic import SecretStr

from app.dify_runtime_adapter import UrllibJsonTransport
from app.runtime_adapter import RuntimeAdapterError, RuntimeAdapterErrorCode


class FakeResponse:
    def __init__(self, payload: bytes, status: int = 200) -> None:
        self._payload = payload
        self.status = status

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self, limit: int = -1) -> bytes:
        return self._payload if limit < 0 else self._payload[:limit]


class FakeOpener:
    def __init__(self, response: FakeResponse | Exception) -> None:
        self.response = response
        self.requests: list[tuple[Request, float]] = []

    def open(self, request: Request, timeout: float) -> FakeResponse:
        self.requests.append((request, timeout))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def make_transport(
    response: FakeResponse | Exception,
    *,
    base_url: str = "http://runtime.internal:5001",
    token: str = "dataset-super-secret-token",
    max_response_bytes: int = 1024,
) -> tuple[UrllibJsonTransport, FakeOpener]:
    opener = FakeOpener(response)
    transport = UrllibJsonTransport(
        base_url=base_url,
        api_token=SecretStr(token),
        timeout_seconds=3,
        max_response_bytes=max_response_bytes,
        opener=opener,
    )
    return transport, opener


def test_transport_sends_bearer_json_to_exact_service_api_path() -> None:
    transport, opener = make_transport(FakeResponse(b'{"result":"ok"}'))

    result = transport.request("POST", "/v1/datasets/dataset-1/retrieve", {"query": "test"})

    assert result == {"result": "ok"}
    request, timeout = opener.requests[0]
    assert request.full_url == "http://runtime.internal:5001/v1/datasets/dataset-1/retrieve"
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer dataset-super-secret-token"
    assert request.get_header("Content-type") == "application/json"
    assert request.data == b'{"query":"test"}'
    assert timeout == 3


@pytest.mark.parametrize(
    "base_url",
    [
        "",
        "runtime.internal:5001",
        "ftp://runtime.internal",
        "http://user:password@runtime.internal",
        "http://runtime.internal/base",
        "http://runtime.internal?token=bad",
        "http://runtime.internal#fragment",
    ],
)
def test_transport_rejects_unsafe_base_urls(base_url: str) -> None:
    with pytest.raises(RuntimeAdapterError) as exc_info:
        make_transport(FakeResponse(b"{}"), base_url=base_url)

    assert exc_info.value.code is RuntimeAdapterErrorCode.CONFIGURATION


@pytest.mark.parametrize(
    "path",
    [
        "v1/datasets",
        "//attacker.example/v1/datasets",
        "/v1/../console/api",
        "/v1/datasets?token=bad",
        "/v1/datasets#fragment",
        "https://attacker.example/v1/datasets",
    ],
)
def test_transport_rejects_noncanonical_paths(path: str) -> None:
    transport, opener = make_transport(FakeResponse(b"{}"))

    with pytest.raises(RuntimeAdapterError) as exc_info:
        transport.request("GET", path)

    assert exc_info.value.code is RuntimeAdapterErrorCode.CONFIGURATION
    assert opener.requests == []


def test_transport_accepts_empty_204_and_rejects_empty_success_body() -> None:
    transport, _ = make_transport(FakeResponse(b"", status=204))
    assert transport.request("DELETE", "/v1/datasets/d/documents/x") == {}

    transport, _ = make_transport(FakeResponse(b"", status=200))
    with pytest.raises(RuntimeAdapterError) as exc_info:
        transport.request("GET", "/v1/datasets/d/documents")
    assert exc_info.value.code is RuntimeAdapterErrorCode.INVALID_RESPONSE


def test_transport_rejects_oversized_non_json_and_non_object_responses() -> None:
    transport, _ = make_transport(FakeResponse(b'{"long":"value"}'), max_response_bytes=5)
    with pytest.raises(RuntimeAdapterError) as oversized:
        transport.request("GET", "/v1/datasets/d/documents")
    assert oversized.value.code is RuntimeAdapterErrorCode.INVALID_RESPONSE

    transport, _ = make_transport(FakeResponse(b"not-json"))
    with pytest.raises(RuntimeAdapterError) as invalid_json:
        transport.request("GET", "/v1/datasets/d/documents")
    assert invalid_json.value.code is RuntimeAdapterErrorCode.INVALID_RESPONSE

    transport, _ = make_transport(FakeResponse(b"[]"))
    with pytest.raises(RuntimeAdapterError) as non_object:
        transport.request("GET", "/v1/datasets/d/documents")
    assert non_object.value.code is RuntimeAdapterErrorCode.INVALID_RESPONSE


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, RuntimeAdapterErrorCode.UNAUTHORIZED),
        (403, RuntimeAdapterErrorCode.UNAUTHORIZED),
        (404, RuntimeAdapterErrorCode.NOT_FOUND),
        (422, RuntimeAdapterErrorCode.REJECTED),
        (429, RuntimeAdapterErrorCode.RATE_LIMITED),
        (302, RuntimeAdapterErrorCode.INVALID_RESPONSE),
    ],
)
def test_transport_maps_http_failures_without_exposing_response_body(
    status: int, expected: RuntimeAdapterErrorCode
) -> None:
    secret = "dataset-super-secret-token"
    error = HTTPError(
        url="http://runtime.internal/v1/test",
        code=status,
        msg=f"body has {secret}",
        hdrs=None,
        fp=io.BytesIO(f"payload has {secret}".encode()),
    )
    transport, _ = make_transport(error, token=secret)

    with pytest.raises(RuntimeAdapterError) as exc_info:
        transport.request("GET", "/v1/test")

    assert exc_info.value.code is expected
    assert secret not in str(exc_info.value)
    assert secret not in repr(exc_info.value)


def test_transport_marks_uncertain_writes_ambiguous_but_reads_unavailable() -> None:
    write_transport, _ = make_transport(URLError("connection reset"))
    with pytest.raises(RuntimeAdapterError) as write_error:
        write_transport.request("POST", "/v1/datasets/d/documents", {"value": 1})
    assert write_error.value.code is RuntimeAdapterErrorCode.AMBIGUOUS_WRITE

    read_transport, _ = make_transport(URLError("connection reset"))
    with pytest.raises(RuntimeAdapterError) as read_error:
        read_transport.request("GET", "/v1/datasets/d/documents")
    assert read_error.value.code is RuntimeAdapterErrorCode.UNAVAILABLE


def test_transport_secret_is_masked_in_repr() -> None:
    secret = "dataset-super-secret-token"
    transport, _ = make_transport(FakeResponse(b"{}"), token=secret)

    assert secret not in repr(transport)


def test_transport_rejects_header_injection_and_nonstandard_json_numbers() -> None:
    with pytest.raises(RuntimeAdapterError) as token_error:
        make_transport(FakeResponse(b"{}"), token="token\r\nX-Leak: yes")
    assert token_error.value.code is RuntimeAdapterErrorCode.CONFIGURATION

    transport, opener = make_transport(FakeResponse(b"{}"))
    with pytest.raises(RuntimeAdapterError) as outbound_error:
        transport.request("POST", "/v1/test", {"score": float("nan")})
    assert outbound_error.value.code is RuntimeAdapterErrorCode.CONFIGURATION
    assert opener.requests == []

    transport, _ = make_transport(FakeResponse(b'{"score":NaN}'))
    with pytest.raises(RuntimeAdapterError) as inbound_error:
        transport.request("GET", "/v1/test")
    assert inbound_error.value.code is RuntimeAdapterErrorCode.INVALID_RESPONSE


@pytest.mark.parametrize(
    "kwargs",
    [
        {"timeout_seconds": float("nan")},
        {"timeout_seconds": float("inf")},
        {"timeout_seconds": 0},
        {"max_response_bytes": 0},
        {"max_response_bytes": True},
    ],
)
def test_transport_rejects_invalid_resource_limits(kwargs: dict[str, object]) -> None:
    with pytest.raises(RuntimeAdapterError) as exc_info:
        UrllibJsonTransport(
            base_url="http://runtime.internal:5001",
            api_token=SecretStr("test-token"),
            **kwargs,
        )

    assert exc_info.value.code is RuntimeAdapterErrorCode.CONFIGURATION
