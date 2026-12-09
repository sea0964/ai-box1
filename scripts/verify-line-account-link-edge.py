#!/usr/bin/env python3
"""Exercise the real Caddy request boundaries used by Full Stack Smoke."""

from __future__ import annotations

import argparse
import json
import socket
import time

MANUAL_UPLOAD_BYTES = 50 * 1024 * 1024
_HANDOFF_PATH = "/api/v1/integrations/line/account-links/handoff"
_OBSERVATION_PATH = "/api/v1/_test/edge-body-probe"
_UPLOAD_PATH = (
    "/api/v1/knowledge-bases/01234567-89ab-4cde-8f01-23456789abcd/documents/uploads"
)


def _connect(host: str, port: int, *, timeout: float = 12.0) -> socket.socket:
    connection = socket.create_connection((host, port), timeout=timeout)
    connection.settimeout(timeout)
    return connection


def _read_all(connection: socket.socket) -> bytes:
    chunks: list[bytes] = []
    while True:
        try:
            chunk = connection.recv(65_536)
        except ConnectionResetError:
            break
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _final_response_parts(
    response: bytes,
) -> tuple[int | None, tuple[tuple[bytes, bytes], ...], bytes]:
    if not response:
        return None, (), b""

    offset = 0
    while True:
        header_end = response.find(b"\r\n\r\n", offset)
        if header_end < 0:
            raise AssertionError(f"incomplete HTTP response prefix: {response[:120]!r}")
        first_line = response[offset:header_end].split(b"\r\n", 1)[0].split()
        if len(first_line) < 2 or not first_line[1].isdigit():
            raise AssertionError(f"invalid HTTP response prefix: {response[:120]!r}")
        status = int(first_line[1])
        headers: list[tuple[bytes, bytes]] = []
        for line in response[offset:header_end].split(b"\r\n")[1:]:
            if b":" not in line:
                raise AssertionError(f"invalid HTTP response header: {line[:120]!r}")
            name, value = line.split(b":", 1)
            headers.append((name.lower(), value.strip(b" \t")))
        body_start = header_end + 4
        if 100 <= status < 200:
            if body_start == len(response):
                return None, (), b""
            offset = body_start
            continue
        return status, tuple(headers), response[body_start:]


def _final_response(response: bytes) -> tuple[int | None, bytes]:
    status, _, body = _final_response_parts(response)
    return status, body


def _status(response: bytes) -> int | None:
    return _final_response(response)[0]


def _response_body(response: bytes) -> bytes:
    return _final_response(response)[1]


def _response_headers(response: bytes) -> tuple[tuple[bytes, bytes], ...]:
    return _final_response_parts(response)[1]


def _assert_no_redirect_or_cookie(response: bytes) -> None:
    names = {name for name, _ in _response_headers(response)}
    assert b"location" not in names, names
    assert b"set-cookie" not in names, names


def _assert_sanitized_flow_error(
    response: bytes,
    expected_status: int,
    *,
    forbidden: tuple[bytes, ...] = (),
) -> None:
    assert _status(response) == expected_status, response[:240]
    headers = _response_headers(response)
    assert (b"cache-control", b"no-store") in headers, headers
    assert (b"pragma", b"no-cache") in headers, headers
    assert (b"referrer-policy", b"no-referrer") in headers, headers
    _assert_no_redirect_or_cookie(response)
    try:
        payload = json.loads(_response_body(response))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AssertionError("flow error returned invalid JSON") from exc
    assert type(payload) is dict and set(payload) == {"detail"}, payload
    detail = payload["detail"]
    assert type(detail) is dict and set(detail) == {"code", "message"}, payload
    assert detail["code"] == "LINE_ACCOUNT_LINK_INVALID", payload
    assert type(detail["message"]) is str and detail["message"], payload
    for canary in forbidden:
        assert canary not in response, canary


def _assert_exact_drain_count(response: bytes, expected_bytes: int) -> None:
    assert _status(response) == 200, response[:240]
    try:
        payload = json.loads(_response_body(response))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AssertionError("drain upstream returned invalid JSON") from exc
    assert type(payload) is dict and set(payload) == {"bytes_received"}, payload
    observed = payload["bytes_received"]
    assert type(observed) is int, payload
    assert observed == expected_bytes, (observed, expected_bytes)


def _exchange(host: str, port: int, request: bytes, *, timeout: float = 12.0) -> bytes:
    with _connect(host, port, timeout=timeout) as connection:
        connection.sendall(request)
        return _read_all(connection)


def verify_oversize_header(host: str, port: int) -> None:
    request = (
        b"GET /api/v1/capabilities/line-account-link HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"X-AIBox-Oversize: " + (b"a" * 20_000) + b"\r\nConnection: close\r\n\r\n"
    )
    response = _exchange(host, port, request)
    assert _status(response) == 431, response[:240]
    print("oversize-header-431: PASS")


def verify_slow_header(host: str, port: int) -> None:
    with _connect(host, port, timeout=8.0) as connection:
        connection.sendall(
            b"GET /api/v1/capabilities/line-account-link HTTP/1.1\r\n"
            b"Host: localhost\r\nX-AIBox-Slow: "
        )
        started = time.monotonic()
        response = _read_all(connection)
        elapsed = time.monotonic() - started
    assert 4.0 <= elapsed <= 7.5, elapsed
    assert _status(response) in {None, 408}, response[:240]
    print("slow-header-terminated: PASS")


def _handoff_headers_for_target(
    target: str,
    content_length: int,
    *,
    test_probe: bool = False,
) -> bytes:
    probe_header = (
        "X-AIBox-Test-Edge-Body-Probe: handoff-chunked-v1\r\n" if test_probe else ""
    )
    return (
        f"POST {target} HTTP/1.1\r\n"
        "Host: localhost\r\n"
        "Origin: http://localhost:8080\r\n"
        "Sec-Fetch-Site: same-origin\r\n"
        "Sec-Fetch-Mode: cors\r\n"
        "Sec-Fetch-Dest: empty\r\n"
        "Content-Type: application/json\r\n"
        f"{probe_header}"
        f"Content-Length: {content_length}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")


def _handoff_headers(content_length: int, *, test_probe: bool = False) -> bytes:
    return _handoff_headers_for_target(
        _HANDOFF_PATH,
        content_length,
        test_probe=test_probe,
    )


def verify_oversize_body(host: str, port: int) -> None:
    body = b"x" * 4_097
    response = _exchange(host, port, _handoff_headers(len(body)) + body)
    assert _status(response) == 413, response[:240]
    print("oversize-body-413: PASS")


def _chunked_handoff_request(chunks: tuple[bytes, ...]) -> bytes:
    headers = (
        f"POST {_HANDOFF_PATH} HTTP/1.1\r\n"
        "Host: localhost\r\n"
        "Origin: http://localhost:8080\r\n"
        "Sec-Fetch-Site: same-origin\r\n"
        "Sec-Fetch-Mode: cors\r\n"
        "Sec-Fetch-Dest: empty\r\n"
        "Content-Type: application/json\r\n"
        "X-AIBox-Test-Edge-Body-Probe: handoff-chunked-v1\r\n"
        "Transfer-Encoding: chunked\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    encoded_chunks = b"".join(
        f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n" for chunk in chunks
    )
    return headers + encoded_chunks + b"0\r\n\r\n"


def _reset_edge_observation(host: str, port: int) -> None:
    request = (
        f"POST {_OBSERVATION_PATH} HTTP/1.1\r\n"
        "Host: localhost\r\n"
        "X-AIBox-Test-Edge-Body-Probe: reset-v1\r\n"
        "Content-Length: 0\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    response = _exchange(host, port, request)
    assert _status(response) == 204, response[:240]


def _edge_observation(host: str, port: int) -> dict[str, int]:
    request = (
        f"GET {_OBSERVATION_PATH} HTTP/1.1\r\n"
        "Host: localhost\r\n"
        "X-AIBox-Test-Edge-Body-Probe: observe-v1\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    response = _exchange(host, port, request)
    assert _status(response) == 200, response[:240]
    try:
        payload = json.loads(_response_body(response))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AssertionError("edge observation returned invalid JSON") from exc
    assert type(payload) is dict and set(payload) == {
        "bootstrap_calls",
        "inspect_calls",
    }, payload
    assert all(type(value) is int for value in payload.values()), payload
    return payload


def verify_chunked_oversize_body_without_product_work(host: str, port: int) -> None:
    _reset_edge_observation(host, port)
    control_body = b'{"handoff":"lalh1.v1.A.B"}'
    control_response = _exchange(
        host,
        port,
        _chunked_handoff_request((control_body,)),
    )
    assert _status(control_response) == 204, control_response[:240]
    _assert_no_redirect_or_cookie(control_response)
    control_observation = _edge_observation(host, port)
    assert control_observation == {
        "bootstrap_calls": 1,
        "inspect_calls": 0,
    }, control_observation
    print("flow-path-exact-production-parser: PASS")

    _reset_edge_observation(host, port)
    response = _exchange(
        host,
        port,
        _chunked_handoff_request((b"x" * 2_048,) * 3),
    )
    assert _status(response) == 413, response[:240]
    observation = _edge_observation(host, port)
    assert observation["bootstrap_calls"] == 0, observation
    assert observation["inspect_calls"] == 0, observation
    print("chunked-oversize-body-413-no-product-work: PASS")


def verify_flow_path_boundaries(host: str, port: int) -> None:
    _reset_edge_observation(host, port)
    body = b'{"handoff":"lalh1.v1.A.B"}'
    cases = (
        (
            f"{_HANDOFF_PATH}?unexpected=edge-query-canary",
            400,
            "flow-path-query-no-redirect",
            (b"edge-query-canary",),
        ),
        (
            f"{_HANDOFF_PATH}/",
            404,
            "flow-path-trailing-slash-no-redirect",
            (),
        ),
        (
            "/api/v1/integrations/line/account-links/%68andoff",
            404,
            "flow-path-encoded-alias-no-redirect",
            (),
        ),
    )
    for target, expected_status, marker, forbidden in cases:
        response = _exchange(
            host,
            port,
            _handoff_headers_for_target(
                target,
                len(body),
                test_probe=True,
            )
            + body,
        )
        _assert_sanitized_flow_error(
            response,
            expected_status,
            forbidden=forbidden,
        )
        print(f"{marker}: PASS")

    observation = _edge_observation(host, port)
    assert observation == {
        "bootstrap_calls": 0,
        "inspect_calls": 0,
    }, observation


def verify_flow_cookie_forwarding(host: str, port: int) -> None:
    _reset_edge_observation(host, port)
    flow_id = "A1234567890_B123456789"
    cookie_canary = f"aibox-line-handoff-test-v1-{flow_id}=lalb1.v1.iv.edge-probe"
    request = (
        f"GET {_HANDOFF_PATH} HTTP/1.1\r\n"
        "Host: localhost\r\n"
        "Sec-Fetch-Site: same-origin\r\n"
        "Sec-Fetch-Mode: cors\r\n"
        "Sec-Fetch-Dest: empty\r\n"
        "Authorization: Bearer test-probe\r\n"
        f"X-AIBox-Link-Flow: {flow_id}\r\n"
        "X-AIBox-Test-Edge-Body-Probe: handoff-chunked-v1\r\n"
        f"Cookie: {cookie_canary}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")
    response = _exchange(host, port, request)
    assert _status(response) == 204, response[:240]
    _assert_no_redirect_or_cookie(response)
    assert cookie_canary.encode("ascii") not in response, response[:240]
    observation = _edge_observation(host, port)
    assert observation == {
        "bootstrap_calls": 0,
        "inspect_calls": 1,
    }, observation
    print("flow-cookie-forwarding: PASS")


def verify_slow_body(host: str, port: int) -> None:
    with _connect(host, port, timeout=6.0) as connection:
        connection.sendall(_handoff_headers(64) + b"{")
        started = time.monotonic()
        response = _read_all(connection)
        elapsed = time.monotonic() - started
    assert 1.5 <= elapsed <= 5.0, elapsed
    assert _status(response) == 408, response[:240]
    assert b"LINE_ACCOUNT_LINK_REQUEST_TIMEOUT" in response
    print("slow-body-408: PASS")


def verify_manual_upload_negative_control(host: str, port: int) -> None:
    boundary = b"aibox-edge-negative-control"
    prefix = (
        b"--" + boundary + b'\r\nContent-Disposition: form-data; name="file"; '
        b'filename="edge-negative-control.pdf"\r\n'
        b"Content-Type: application/pdf\r\n\r\n"
    )
    suffix = b"\r\n--" + boundary + b"--\r\n"
    content_length = len(prefix) + MANUAL_UPLOAD_BYTES + len(suffix)
    request_headers = (
        f"POST {_UPLOAD_PATH} HTTP/1.1\r\n"
        "Host: localhost\r\n"
        f"Content-Type: multipart/form-data; boundary={boundary.decode('ascii')}\r\n"
        "X-AIBox-Test-Edge-Body-Probe: drain-v1\r\n"
        f"Content-Length: {content_length}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")

    with _connect(host, port, timeout=120.0) as connection:
        connection.sendall(request_headers)
        connection.sendall(prefix)
        block = bytes(65_536)
        sent = 0
        while sent < MANUAL_UPLOAD_BYTES:
            chunk = block[: min(len(block), MANUAL_UPLOAD_BYTES - sent)]
            connection.sendall(chunk)
            sent += len(chunk)
        connection.sendall(suffix)
        response = _read_all(connection)

    assert sent == MANUAL_UPLOAD_BYTES
    _assert_exact_drain_count(response, content_length)
    print("manual-upload-50mib-negative-control: PASS")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    verify_oversize_header(args.host, args.port)
    verify_slow_header(args.host, args.port)
    verify_oversize_body(args.host, args.port)
    verify_chunked_oversize_body_without_product_work(args.host, args.port)
    verify_flow_path_boundaries(args.host, args.port)
    verify_flow_cookie_forwarding(args.host, args.port)
    verify_slow_body(args.host, args.port)
    verify_manual_upload_negative_control(args.host, args.port)


if __name__ == "__main__":
    main()
