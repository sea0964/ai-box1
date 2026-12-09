from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import math
import re
import socket
import ssl
import time
import urllib.parse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Callable, Protocol

import httpcore
import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from jwt import PyJWKSet
from jwt.exceptions import InvalidTokenError

from app.auth import ExternalIdentity


_JWT_SEGMENT = re.compile(r"[A-Za-z0-9_-]+\Z", re.ASCII)
_JWT_KID = re.compile(r"[A-Za-z0-9._-]{1,128}\Z", re.ASCII)
_ALLOWED_PROTECTED_HEADERS = {"alg", "kid", "typ"}
_ALLOWED_JWK_FIELDS = {
    "kty",
    "kid",
    "use",
    "alg",
    "key_ops",
    "x5c",
    "x5t",
    "x5t#S256",
    "n",
    "e",
    "crv",
    "x",
    "y",
}
_ARRAY_JWK_FIELDS = {"key_ops", "x5c"}
_SELECTED_RSA_JWK_FIELDS = {
    "kty",
    "kid",
    "use",
    "alg",
    "key_ops",
    "x5c",
    "x5t",
    "x5t#S256",
    "n",
    "e",
}


class LineAccountLinkAuthErrorCode(StrEnum):
    UNAUTHORIZED = "UNAUTHORIZED"
    TEMPORARILY_UNAVAILABLE = "TEMPORARILY_UNAVAILABLE"


class LineAccountLinkAuthError(RuntimeError):
    def __init__(self, code: LineAccountLinkAuthErrorCode) -> None:
        self.code = code
        message = (
            "請重新登入後再開始 LINE 帳號連結。"
            if code is LineAccountLinkAuthErrorCode.UNAUTHORIZED
            else "LINE 帳號連結服務暫時無法使用，請稍後重新開始。"
        )
        super().__init__(message)


@dataclass(frozen=True)
class ParsedHandoffJwt:
    token: str = field(repr=False)
    kid: str


@dataclass(frozen=True)
class HandoffJwksFetchResult:
    requested_kid: str
    signing_key: RSAPublicKey | None
    body_validated_at: float
    close_completed_at: float


class HandoffJwksFetcher(Protocol):
    async def fetch_signing_key(
        self, requested_kid: str, *, deadline: float
    ) -> HandoffJwksFetchResult: ...

    async def aclose(self) -> None: ...


def _raise_unauthorized() -> None:
    raise LineAccountLinkAuthError(LineAccountLinkAuthErrorCode.UNAUTHORIZED) from None


def _raise_unavailable() -> None:
    raise LineAccountLinkAuthError(
        LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE
    ) from None


def _decode_base64url(value: str, *, maximum: int, unauthorized: bool = True) -> bytes:
    try:
        if not value or _JWT_SEGMENT.fullmatch(value) is None:
            raise ValueError("noncanonical alphabet")
        padding = "=" * ((4 - len(value) % 4) % 4)
        decoded = base64.b64decode(
            (value + padding).encode("ascii"),
            altchars=b"-_",
            validate=True,
        )
        if len(decoded) > maximum or base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") != value:
            raise ValueError("noncanonical encoding")
        return decoded
    except (UnicodeEncodeError, ValueError):
        if unauthorized:
            _raise_unauthorized()
        _raise_unavailable()


def _strict_json(raw: bytes, *, unauthorized: bool) -> object:
    def pairs_hook(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate")
            result[key] = value
        return result

    try:
        if raw.startswith(b"\xef\xbb\xbf"):
            raise ValueError("BOM")
        text = raw.decode("utf-8", errors="strict")
        return json.loads(
            text,
            object_pairs_hook=pairs_hook,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite")),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        if unauthorized:
            _raise_unauthorized()
        _raise_unavailable()


def parse_handoff_authorization_headers(
    values: tuple[bytes, ...] | list[bytes],
) -> ParsedHandoffJwt:
    try:
        if len(values) != 1:
            raise ValueError("header count")
        raw = values[0]
        if not isinstance(raw, bytes) or len(raw) > 8192:
            raise ValueError("header bound")
        normalized = raw.strip(b" \t")
        text = normalized.decode("ascii", errors="strict")
        if not text.startswith("Bearer "):
            raise ValueError("scheme")
        token = text[7:]
        if not token or token != token.strip() or len(token.encode("ascii")) > 8185:
            raise ValueError("token")
        segments = token.split(".")
        if len(segments) != 3 or any(_JWT_SEGMENT.fullmatch(segment) is None for segment in segments):
            raise ValueError("segments")
        protected = _decode_base64url(segments[0], maximum=1024)
        header = _strict_json(protected, unauthorized=True)
        if not isinstance(header, dict) or set(header) - _ALLOWED_PROTECTED_HEADERS:
            raise ValueError("protected shape")
        if header.get("alg") != "RS256":
            raise ValueError("algorithm")
        kid = header.get("kid")
        if not isinstance(kid, str) or _JWT_KID.fullmatch(kid) is None:
            raise ValueError("kid")
        if "typ" in header and header["typ"] != "JWT":
            raise ValueError("typ")
        return ParsedHandoffJwt(token=token, kid=kid)
    except (UnicodeDecodeError, ValueError):
        _raise_unauthorized()


def _validate_string_array(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) <= 4
        and all(
            isinstance(item, str) and item.isascii() and len(item) <= 4096
            for item in value
        )
    )


def _validate_whole_jwks(body: bytes) -> list[dict[str, object]]:
    if not isinstance(body, bytes) or len(body) > 65_536:
        _raise_unavailable()
    parsed = _strict_json(body, unauthorized=False)
    if not isinstance(parsed, dict) or set(parsed) != {"keys"}:
        _raise_unavailable()
    keys = parsed["keys"]
    if not isinstance(keys, list) or len(keys) > 32:
        _raise_unavailable()

    result: list[dict[str, object]] = []
    seen_kids: set[str] = set()
    for candidate in keys:
        if not isinstance(candidate, dict) or not 1 <= len(candidate) <= 12:
            _raise_unavailable()
        if set(candidate) - _ALLOWED_JWK_FIELDS:
            _raise_unavailable()
        try:
            canonical_size = len(
                json.dumps(
                    candidate,
                    ensure_ascii=True,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            )
        except (TypeError, ValueError, RecursionError):
            _raise_unavailable()
        if canonical_size > 8192:
            _raise_unavailable()

        for name, value in candidate.items():
            if name in _ARRAY_JWK_FIELDS:
                if not _validate_string_array(value):
                    _raise_unavailable()
            elif not isinstance(value, str) or not value.isascii():
                _raise_unavailable()
        kid = candidate.get("kid")
        if not isinstance(kid, str) or _JWT_KID.fullmatch(kid) is None or kid in seen_kids:
            _raise_unavailable()
        seen_kids.add(kid)
        if candidate.get("kty") not in {"RSA", "EC", "OKP"}:
            _raise_unavailable()
        result.append(candidate)
    return result


def _decode_jwk_integer(value: object, *, maximum: int) -> tuple[int, bytes]:
    if not isinstance(value, str):
        _raise_unavailable()
    decoded = _decode_base64url(value, maximum=maximum, unauthorized=False)
    if not decoded or decoded[0] == 0:
        _raise_unavailable()
    return int.from_bytes(decoded, "big"), decoded


def _select_handoff_signing_key(
    keys: list[dict[str, object]], *, requested_kid: str
) -> RSAPublicKey:
    selected = next((key for key in keys if key["kid"] == requested_kid), None)
    if selected is None:
        _raise_unauthorized()
    if (
        set(selected) - _SELECTED_RSA_JWK_FIELDS
        or selected.get("kty") != "RSA"
        or selected.get("use") not in {None, "sig"}
        or selected.get("alg") not in {None, "RS256"}
    ):
        _raise_unavailable()
    if "key_ops" in selected and selected["key_ops"] != ["verify"]:
        _raise_unavailable()

    modulus, modulus_bytes = _decode_jwk_integer(selected.get("n"), maximum=1024)
    exponent, _ = _decode_jwk_integer(selected.get("e"), maximum=4)
    if (
        not 2048 <= modulus.bit_length() <= 8192
        or len(modulus_bytes) * 8 < 2048
        or modulus % 2 == 0
        or not 3 <= exponent <= 4_294_967_295
        or exponent % 2 == 0
    ):
        _raise_unavailable()
    try:
        jwk_set = PyJWKSet.from_dict({"keys": [selected]})
        if len(jwk_set.keys) != 1 or not isinstance(jwk_set.keys[0].key, RSAPublicKey):
            raise ValueError("unexpected signing key")
        return jwk_set.keys[0].key
    except (InvalidTokenError, TypeError, ValueError):
        _raise_unavailable()


def select_handoff_signing_key(body: bytes, *, requested_kid: str) -> RSAPublicKey:
    if not isinstance(requested_kid, str) or _JWT_KID.fullmatch(requested_kid) is None:
        _raise_unauthorized()
    return _select_handoff_signing_key(
        _validate_whole_jwks(body), requested_kid=requested_kid
    )


@dataclass(frozen=True)
class _DnsCompletion:
    addresses: tuple[str, ...]
    completed_at: float


def _default_resolver(host: str, port: int) -> object:
    return socket.getaddrinfo(
        host,
        port,
        family=socket.AF_UNSPEC,
        type=socket.SOCK_STREAM,
        proto=socket.IPPROTO_TCP,
    )


def _canonical_resolved_addresses(records: object) -> tuple[str, ...]:
    if not isinstance(records, (list, tuple)):
        raise ValueError("resolver result")
    addresses: list[str] = []
    seen: set[str] = set()
    for record in records:
        family: int | None = None
        raw_address: object
        if isinstance(record, str):
            raw_address = record
        elif (
            isinstance(record, tuple)
            and len(record) >= 5
            and isinstance(record[4], tuple)
            and record[4]
        ):
            family = record[0] if isinstance(record[0], int) else None
            raw_address = record[4][0]
        else:
            raise ValueError("resolver record")
        if family not in {None, socket.AF_INET, socket.AF_INET6}:
            continue
        if not isinstance(raw_address, str) or not raw_address.isascii():
            raise ValueError("resolver address")
        address = ipaddress.ip_address(raw_address)
        canonical = str(address)
        if raw_address != canonical:
            raise ValueError("noncanonical resolver address")
        if canonical not in seen:
            seen.add(canonical)
            addresses.append(canonical)
            if len(addresses) == 8:
                break
    if not addresses:
        raise ValueError("empty resolver result")
    return tuple(addresses)


class _BoundedHandoffResolver:
    def __init__(
        self,
        host: str,
        port: int,
        *,
        clock: Callable[[], float],
        resolver: Callable[[str, int], object] | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._clock = clock
        self._resolver = resolver or _default_resolver
        self._executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="ai-box-handoff-jwks-dns",
        )
        self._future: asyncio.Future[_DnsCompletion] | None = None
        self._cached: _DnsCompletion | None = None
        self._closed = False
        try:
            numeric = ipaddress.ip_address(host)
        except ValueError:
            self._numeric_address: str | None = None
        else:
            if str(numeric) != host:
                raise ValueError("JWKS numeric host must be canonical")
            self._numeric_address = host

    @property
    def in_flight_count(self) -> int:
        return int(self._future is not None and not self._future.done())

    def _resolve_in_worker(self) -> _DnsCompletion:
        records = self._resolver(self._host, self._port)
        return _DnsCompletion(
            addresses=_canonical_resolved_addresses(records),
            completed_at=self._clock(),
        )

    async def addresses(self, *, deadline: float) -> tuple[str, ...]:
        if self._closed:
            raise RuntimeError("resolver closed")
        if self._numeric_address is not None:
            return (self._numeric_address,)
        now = self._clock()
        if self._cached is not None:
            if now - self._cached.completed_at < 60.0:
                return self._cached.addresses
            self._cached = None
        if self._future is None:
            if now >= deadline:
                raise TimeoutError("resolution deadline")
            loop = asyncio.get_running_loop()
            self._future = loop.run_in_executor(
                self._executor, self._resolve_in_worker
            )
        future = self._future
        try:
            completion = await asyncio.shield(future)
        except asyncio.CancelledError:
            raise
        except Exception:
            if future.done():
                self._future = None
            raise
        self._future = None
        now = self._clock()
        if now - completion.completed_at >= 60.0:
            raise TimeoutError("stale resolution")
        self._cached = completion
        if now >= deadline:
            raise TimeoutError("resolution crossed deadline")
        return completion.addresses

    def close(self) -> None:
        self._closed = True
        self._executor.shutdown(wait=False, cancel_futures=False)


def _remaining_timeout(
    deadline: float,
    clock: Callable[[], float],
    requested: float | None = None,
) -> float:
    remaining = deadline - clock()
    if remaining <= 0:
        raise httpcore.ConnectTimeout()
    return remaining if requested is None else min(remaining, requested)


class _DeadlineNetworkStream(httpcore.AsyncNetworkStream):
    def __init__(
        self,
        stream: httpcore.AsyncNetworkStream,
        *,
        deadline: float,
        clock: Callable[[], float],
    ) -> None:
        self._stream = stream
        self._deadline = deadline
        self._clock = clock

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return await self._stream.read(
            max_bytes,
            timeout=_remaining_timeout(self._deadline, self._clock, timeout),
        )

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        await self._stream.write(
            buffer,
            timeout=_remaining_timeout(self._deadline, self._clock, timeout),
        )

    async def aclose(self) -> None:
        await self._stream.aclose()

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        stream = await self._stream.start_tls(
            ssl_context,
            server_hostname=server_hostname,
            timeout=_remaining_timeout(self._deadline, self._clock, timeout),
        )
        return _DeadlineNetworkStream(
            stream,
            deadline=self._deadline,
            clock=self._clock,
        )

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)


class _FallbackTlsStream(_DeadlineNetworkStream):
    def __init__(
        self,
        stream: httpcore.AsyncNetworkStream,
        *,
        backend: _ResolvedAddressBackend,
        remaining_addresses: tuple[str, ...],
        port: int,
        deadline: float,
        local_address: str | None,
        socket_options: Any,
    ) -> None:
        super().__init__(stream, deadline=deadline, clock=backend.clock)
        self._backend = backend
        self._remaining_addresses = remaining_addresses
        self._port = port
        self._local_address = local_address
        self._socket_options = socket_options

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        streams: list[
            tuple[httpcore.AsyncNetworkStream | None, str | None]
        ] = [
            (self._stream, None)
        ]
        streams.extend(
            (None, address) for address in self._remaining_addresses
        )
        last_error: Exception | None = None
        for stream, address in streams:
            if stream is None:
                try:
                    stream = await self._backend.connect_numeric(
                        address or "",
                        self._port,
                        deadline=self._deadline,
                        local_address=self._local_address,
                        socket_options=self._socket_options,
                    )
                except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                    last_error = exc
                    continue
            try:
                secured = await stream.start_tls(
                    ssl_context,
                    server_hostname=server_hostname,
                    timeout=_remaining_timeout(
                        self._deadline, self._clock, timeout
                    ),
                )
                return _DeadlineNetworkStream(
                    secured,
                    deadline=self._deadline,
                    clock=self._clock,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
                await stream.aclose()
        if last_error is not None:
            raise last_error
        raise httpcore.ConnectError()


class _ResolvedAddressBackend(httpcore.AsyncNetworkBackend):
    def __init__(
        self,
        *,
        original_host: str,
        original_port: int,
        resolver: _BoundedHandoffResolver,
        clock: Callable[[], float],
        delegate: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self._original_host = original_host
        self._original_port = original_port
        self._resolver = resolver
        self.clock = clock
        self._delegate = delegate or httpcore.AnyIOBackend()
        self._deadline: ContextVar[float | None] = ContextVar(
            "handoff_jwks_deadline", default=None
        )

    def set_deadline(self, deadline: float) -> Token[float | None]:
        return self._deadline.set(deadline)

    def reset_deadline(self, token: Token[float | None]) -> None:
        self._deadline.reset(token)

    async def connect_numeric(
        self,
        address: str,
        port: int,
        *,
        deadline: float,
        local_address: str | None,
        socket_options: Any,
    ) -> httpcore.AsyncNetworkStream:
        return await self._delegate.connect_tcp(
            address,
            port,
            timeout=_remaining_timeout(deadline, self.clock),
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        if host != self._original_host or port != self._original_port:
            raise httpcore.ConnectError()
        deadline = self._deadline.get()
        if deadline is None:
            raise httpcore.ConnectError()
        try:
            addresses = await self._resolver.addresses(deadline=deadline)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise httpcore.ConnectTimeout() from None
        last_error: Exception | None = None
        for index, address in enumerate(addresses):
            try:
                stream = await self._delegate.connect_tcp(
                    address,
                    port,
                    timeout=_remaining_timeout(deadline, self.clock, timeout),
                    local_address=local_address,
                    socket_options=socket_options,
                )
                return _FallbackTlsStream(
                    stream,
                    backend=self,
                    remaining_addresses=addresses[index + 1 :],
                    port=port,
                    deadline=deadline,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        raise httpcore.ConnectError()

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError()

    async def sleep(self, seconds: float) -> None:
        await self._delegate.sleep(seconds)


def _validate_response_headers(
    status: int, headers: object
) -> int | None:
    if status != 200 or not isinstance(headers, (list, tuple)):
        _raise_unavailable()
    if len(headers) > 64:
        _raise_unavailable()
    total = 0
    normalized: dict[bytes, list[bytes]] = {}
    for pair in headers:
        if (
            not isinstance(pair, tuple)
            or len(pair) != 2
            or not isinstance(pair[0], bytes)
            or not isinstance(pair[1], bytes)
        ):
            _raise_unavailable()
        name, value = pair
        total += len(name) + len(value) + 4
        if total > 16_384:
            _raise_unavailable()
        normalized.setdefault(name.lower(), []).append(value)
    content_types = normalized.get(b"content-type", [])
    if len(content_types) != 1 or content_types[0] not in {
        b"application/json",
        b"application/json; charset=utf-8",
    }:
        _raise_unavailable()
    if any(
        name in normalized
        for name in (b"content-encoding", b"location", b"set-cookie")
    ):
        _raise_unavailable()
    lengths = normalized.get(b"content-length", [])
    if not lengths:
        return None
    if len(lengths) != 1:
        _raise_unavailable()
    raw_length = lengths[0]
    if not re.fullmatch(rb"0|[1-9][0-9]*", raw_length):
        _raise_unavailable()
    length = int(raw_length)
    if length > 65_536:
        _raise_unavailable()
    return length


class HttpcoreHandoffJwksFetcher:
    def __init__(
        self,
        jwks_url: str,
        *,
        clock: Callable[[], float] = time.monotonic,
        resolver: Callable[[str, int], object] | None = None,
        ssl_context: ssl.SSLContext | None = None,
        pool: Any | None = None,
    ) -> None:
        try:
            split = urllib.parse.urlsplit(jwks_url)
            if (
                split.scheme not in {"http", "https"}
                or not split.hostname
                or split.username is not None
                or split.password is not None
                or split.query
                or split.fragment
            ):
                raise ValueError("invalid JWKS URL")
            host = split.hostname
            host.encode("ascii")
            default_port = 443 if split.scheme == "https" else 80
            port = split.port or default_port
            host_header = f"[{host}]" if ":" in host else host
            if port != default_port:
                host_header = f"{host_header}:{port}"
            encoded_url = jwks_url.encode("ascii")
        except (UnicodeEncodeError, ValueError):
            raise ValueError("invalid JWKS URL") from None
        self._clock = clock
        self._url = encoded_url
        self._host_header = host_header.encode("ascii")
        self._closed = False
        self._resolver: _BoundedHandoffResolver | None = None
        self._backend: _ResolvedAddressBackend | None = None
        if pool is not None:
            self._pool = pool
        else:
            self._resolver = _BoundedHandoffResolver(
                host,
                port,
                clock=clock,
                resolver=resolver,
            )
            self._backend = _ResolvedAddressBackend(
                original_host=host,
                original_port=port,
                resolver=self._resolver,
                clock=clock,
            )
            self._pool = httpcore.AsyncConnectionPool(
                ssl_context=ssl_context,
                proxy=None,
                max_connections=1,
                max_keepalive_connections=0,
                keepalive_expiry=0.0,
                http1=True,
                http2=False,
                retries=0,
                network_backend=self._backend,
            )

    @property
    def resolver_in_flight_count(self) -> int:
        return 0 if self._resolver is None else self._resolver.in_flight_count

    async def fetch_signing_key(
        self, requested_kid: str, *, deadline: float
    ) -> HandoffJwksFetchResult:
        if self._closed or not isinstance(requested_kid, str):
            _raise_unavailable()
        remaining = deadline - self._clock()
        if remaining <= 0:
            _raise_unavailable()
        deadline_token = (
            self._backend.set_deadline(deadline)
            if self._backend is not None
            else None
        )
        body_validated_at: float | None = None
        signing_key: RSAPublicKey | None = None
        try:
            async with self._pool.stream(
                b"GET",
                self._url,
                headers=[
                    (b"Host", self._host_header),
                    (b"Accept", b"application/json"),
                    (b"Accept-Encoding", b"identity"),
                ],
                content=None,
                extensions={
                    "timeout": {
                        "connect": remaining,
                        "read": remaining,
                        "write": remaining,
                        "pool": remaining,
                    }
                },
            ) as response:
                expected_length = _validate_response_headers(
                    response.status, response.headers
                )
                body = bytearray()
                iterator = response.aiter_stream().__aiter__()
                while True:
                    read_timeout = deadline - self._clock()
                    if read_timeout <= 0:
                        _raise_unavailable()
                    try:
                        async with asyncio.timeout(read_timeout):
                            chunk = await anext(iterator)
                    except StopAsyncIteration:
                        break
                    except TimeoutError:
                        _raise_unavailable()
                    if not isinstance(chunk, bytes):
                        _raise_unavailable()
                    if len(body) + len(chunk) > 65_536:
                        _raise_unavailable()
                    body.extend(chunk)
                if expected_length is not None and expected_length != len(body):
                    _raise_unavailable()
                keys = _validate_whole_jwks(bytes(body))
                try:
                    signing_key = _select_handoff_signing_key(
                        keys, requested_kid=requested_kid
                    )
                except LineAccountLinkAuthError as exc:
                    if exc.code is not LineAccountLinkAuthErrorCode.UNAUTHORIZED:
                        raise
                    signing_key = None
                body_validated_at = self._clock()
        except asyncio.CancelledError:
            raise
        except LineAccountLinkAuthError:
            raise
        except Exception:
            _raise_unavailable()
        finally:
            if self._backend is not None and deadline_token is not None:
                self._backend.reset_deadline(deadline_token)
        if body_validated_at is None:
            _raise_unavailable()
        return HandoffJwksFetchResult(
            requested_kid=requested_kid,
            signing_key=signing_key,
            body_validated_at=body_validated_at,
            close_completed_at=self._clock(),
        )

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._pool.aclose()
        finally:
            if self._resolver is not None:
                self._resolver.close()


@dataclass(frozen=True)
class _PositiveCacheEntry:
    key: RSAPublicKey
    validated_at: float


class LineAccountLinkJwksCache:
    def __init__(
        self,
        *,
        fetcher: HandoffJwksFetcher,
        clock: Callable[[], float] = time.monotonic,
        caller_timeout: float = 1.0,
    ) -> None:
        if caller_timeout <= 0:
            raise ValueError("caller_timeout must be positive")
        self._fetcher = fetcher
        self._clock = clock
        self._caller_timeout = caller_timeout
        self._positive: OrderedDict[str, _PositiveCacheEntry] = OrderedDict()
        self._negative: OrderedDict[str, float] = OrderedDict()
        self._network_task: asyncio.Task[HandoffJwksFetchResult] | None = None
        self._network_deadline: float | None = None
        self._network_requested_kid: str | None = None
        self._network_admitted_at: float | None = None
        self._last_admitted_at: float | None = None
        self._closed = False

    @property
    def cache_sizes(self) -> tuple[int, int]:
        return len(self._positive), len(self._negative)

    @property
    def network_task_count(self) -> int:
        return int(self._network_task is not None and not self._network_task.done())

    @staticmethod
    def _mark_exception_retrieved(
        task: asyncio.Task[HandoffJwksFetchResult],
    ) -> None:
        if task.cancelled():
            return
        task.exception()

    def _positive_hit(self, kid: str, now: float) -> RSAPublicKey | None:
        entry = self._positive.get(kid)
        if entry is None:
            return None
        if now - entry.validated_at >= 300.0:
            del self._positive[kid]
            return None
        return entry.key

    def _negative_hit(self, kid: str, now: float) -> bool:
        validated_at = self._negative.get(kid)
        if validated_at is None:
            return False
        if now - validated_at >= 30.0:
            del self._negative[kid]
            return False
        return True

    def _publish(self, result: HandoffJwksFetchResult) -> None:
        if result.signing_key is None:
            self._negative[result.requested_kid] = result.body_validated_at
            self._negative.move_to_end(result.requested_kid)
            while len(self._negative) > 128:
                self._negative.popitem(last=False)
            self._positive.pop(result.requested_kid, None)
        else:
            self._positive[result.requested_kid] = _PositiveCacheEntry(
                key=result.signing_key,
                validated_at=result.body_validated_at,
            )
            self._positive.move_to_end(result.requested_kid)
            while len(self._positive) > 32:
                self._positive.popitem(last=False)
            self._negative.pop(result.requested_kid, None)

    def _harvest(
        self,
        *,
        requested_kid: str,
        now: float,
    ) -> RSAPublicKey:
        task = self._network_task
        deadline = self._network_deadline
        admitted_kid = self._network_requested_kid
        admitted_at = self._network_admitted_at
        if (
            task is None
            or deadline is None
            or admitted_kid is None
            or admitted_at is None
            or not task.done()
        ):
            _raise_unavailable()
        self._network_task = None
        self._network_deadline = None
        self._network_requested_kid = None
        self._network_admitted_at = None
        try:
            result = task.result()
        except asyncio.CancelledError:
            _raise_unavailable()
        except Exception:
            _raise_unavailable()
        timestamps = (
            result.body_validated_at,
            result.close_completed_at,
        )
        if (
            result.requested_kid != admitted_kid
            or any(
                type(value) not in {int, float} or not math.isfinite(value)
                for value in timestamps
            )
            or (
                result.signing_key is not None
                and not isinstance(result.signing_key, RSAPublicKey)
            )
            or result.body_validated_at < admitted_at
            or result.close_completed_at > now
            or result.close_completed_at >= deadline
            or result.body_validated_at > now
            or now - result.body_validated_at >= 5.0
            or result.close_completed_at < result.body_validated_at
        ):
            _raise_unavailable()
        self._publish(result)
        if result.requested_kid != requested_kid:
            _raise_unavailable()
        if result.signing_key is None:
            _raise_unauthorized()
        return result.signing_key

    async def resolve_signing_key(self, requested_kid: str) -> RSAPublicKey:
        if (
            self._closed
            or not isinstance(requested_kid, str)
            or _JWT_KID.fullmatch(requested_kid) is None
        ):
            _raise_unavailable()
        now = self._clock()
        hit = self._positive_hit(requested_kid, now)
        if hit is not None:
            return hit
        if self._negative_hit(requested_kid, now):
            _raise_unauthorized()
        if self._network_task is not None:
            if self._network_task.done():
                return self._harvest(requested_kid=requested_kid, now=now)
            _raise_unavailable()
        if (
            self._last_admitted_at is not None
            and now - self._last_admitted_at < 5.0
        ):
            _raise_unavailable()
        deadline = now + self._caller_timeout
        self._last_admitted_at = now
        task = asyncio.create_task(
            self._fetcher.fetch_signing_key(requested_kid, deadline=deadline),
            name="ai-box-line-handoff-jwks-refresh",
        )
        task.add_done_callback(self._mark_exception_retrieved)
        self._network_task = task
        self._network_deadline = deadline
        self._network_requested_kid = requested_kid
        self._network_admitted_at = now
        try:
            async with asyncio.timeout(max(0.0, deadline - self._clock())):
                await asyncio.shield(task)
        except TimeoutError:
            _raise_unavailable()
        now = self._clock()
        if self._network_task is task:
            return self._harvest(requested_kid=requested_kid, now=now)
        hit = self._positive_hit(requested_kid, now)
        if hit is not None:
            return hit
        if self._negative_hit(requested_kid, now):
            _raise_unauthorized()
        _raise_unavailable()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        task = self._network_task
        if task is not None:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
        await self._fetcher.aclose()


def build_line_account_link_jwks_cache(
    jwks_url: str,
    *,
    clock: Callable[[], float] = time.monotonic,
    resolver: Callable[[str, int], object] | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> LineAccountLinkJwksCache:
    fetcher = HttpcoreHandoffJwksFetcher(
        jwks_url,
        clock=clock,
        resolver=resolver,
        ssl_context=ssl_context,
    )
    return LineAccountLinkJwksCache(fetcher=fetcher, clock=clock)


def _check_claim_tree(value: object, *, depth: int = 1) -> int:
    if depth > 8:
        _raise_unauthorized()
    if isinstance(value, dict):
        count = len(value)
        for key, child in value.items():
            if not isinstance(key, str):
                _raise_unauthorized()
            count += _check_claim_tree(child, depth=depth + 1)
        return count
    if isinstance(value, list):
        return sum(_check_claim_tree(child, depth=depth + 1) for child in value)
    if isinstance(value, float) and not math.isfinite(value):
        _raise_unauthorized()
    if value is None or isinstance(value, (str, int, float, bool)):
        return 0
    _raise_unauthorized()


def _optional_identity_claim(claims: dict[str, object], name: str) -> str | None:
    value = claims.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        _raise_unauthorized()
    normalized = value.strip()
    return normalized or None


def decode_handoff_external_identity(
    parsed: ParsedHandoffJwt,
    *,
    signing_key: RSAPublicKey,
    issuer: str,
    audience: str,
) -> ExternalIdentity:
    try:
        claims = jwt.decode(
            parsed.token,
            signing_key,
            algorithms=["RS256"],
            audience=audience,
            issuer=issuer,
            options={"require": ["exp", "iat", "iss", "sub"]},
            leeway=0,
        )
    except (InvalidTokenError, TypeError, ValueError):
        _raise_unauthorized()
    try:
        payload_segment = parsed.token.split(".", 2)[1]
        raw_payload = _decode_base64url(payload_segment, maximum=6144)
        strict_claims = _strict_json(raw_payload, unauthorized=True)
        if not isinstance(strict_claims, dict) or _check_claim_tree(strict_claims) > 128:
            raise ValueError("claim shape")
        if strict_claims != claims:
            raise ValueError("claim semantic drift")
        if type(claims.get("exp")) is not int or type(claims.get("iat")) is not int:
            raise ValueError("claim type")
        if "nbf" in claims and type(claims["nbf"]) is not int:
            raise ValueError("claim type")
        if claims.get("iss") != issuer:
            raise ValueError("issuer")
        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject.strip():
            raise ValueError("subject")
        return ExternalIdentity(
            provider="KEYCLOAK",
            issuer=issuer,
            subject=subject.strip(),
            username=_optional_identity_claim(claims, "preferred_username"),
            email=_optional_identity_claim(claims, "email"),
            assurance="STANDARD",
        )
    except (AttributeError, TypeError, ValueError):
        _raise_unauthorized()
