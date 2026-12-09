from __future__ import annotations

import base64
import asyncio
import json
import socket
import ssl
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

import app.line_account_link_auth as handoff_auth_module
from app.line_account_link_auth import (
    HandoffJwksFetchResult,
    HttpcoreHandoffJwksFetcher,
    LineAccountLinkAuthError,
    LineAccountLinkAuthErrorCode,
    LineAccountLinkJwksCache,
    build_line_account_link_jwks_cache,
    decode_handoff_external_identity,
    parse_handoff_authorization_headers,
    select_handoff_signing_key,
)


ISSUER = "https://auth.example.test/realms/aibox"
AUDIENCE = "ai-box-web"
KID = "realm-signing-key"


def b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def integer_b64url(value: int) -> str:
    return b64url(value.to_bytes((value.bit_length() + 7) // 8, "big"))


@pytest.fixture(scope="module")
def signing_material() -> tuple[rsa.RSAPrivateKey, dict[str, object]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = private_key.public_key().public_numbers()
    return private_key, {
        "kty": "RSA",
        "kid": KID,
        "use": "sig",
        "alg": "RS256",
        "n": integer_b64url(numbers.n),
        "e": integer_b64url(numbers.e),
    }


def token_with_header_payload_signature(
    header: bytes,
    payload: bytes,
    signature: bytes = b"signature",
) -> str:
    return ".".join((b64url(header), b64url(payload), b64url(signature)))


def encode_arbitrary_claims(
    claims: dict[str, object],
    private_key: rsa.RSAPrivateKey,
) -> str:
    header = json.dumps(
        {"alg": "RS256", "kid": KID, "typ": "JWT"},
        separators=(",", ":"),
    ).encode()
    payload = json.dumps(claims, separators=(",", ":")).encode()
    signing_input = f"{b64url(header)}.{b64url(payload)}".encode("ascii")
    signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input.decode('ascii')}.{b64url(signature)}"


def assert_auth_error(code: LineAccountLinkAuthErrorCode, callback) -> None:
    with pytest.raises(LineAccountLinkAuthError) as exc_info:
        callback()
    assert exc_info.value.code is code


def test_bounded_authorization_parser_accepts_exact_rs256_header_without_payload_decode() -> None:
    header = b'{"alg":"RS256","kid":"realm-signing-key","typ":"JWT"}'
    token = token_with_header_payload_signature(header, b"not-json-at-this-stage")

    parsed = parse_handoff_authorization_headers((f"Bearer {token}".encode("ascii"),))

    assert parsed.kid == KID
    assert parsed.token == token
    assert token not in repr(parsed)
    assert b64url(payload := b"not-json-at-this-stage") in parsed.token
    assert payload == b"not-json-at-this-stage"


@pytest.mark.parametrize(
    "headers",
    [
        (),
        (b"Bearer one.two.three", b"Bearer four.five.six"),
        (b"Basic one.two.three",),
        (b"bearer one.two.three",),
        (b"Bearer one.two",),
        (b"Bearer one.two.three.four",),
        (b"Bearer one=.two.three",),
        (b"Bearer one.two.three\xff",),
        (b"Bearer " + b"a" * 8193,),
    ],
)
def test_authorization_parser_rejects_missing_duplicate_noncanonical_or_oversized_values(
    headers: tuple[bytes, ...],
) -> None:
    assert_auth_error(
        LineAccountLinkAuthErrorCode.UNAUTHORIZED,
        lambda: parse_handoff_authorization_headers(headers),
    )


@pytest.mark.parametrize(
    "header",
    [
        b'{"alg":"HS256","kid":"realm-signing-key"}',
        b'{"alg":"RS256","kid":"bad kid"}',
        b'{"alg":"RS256","kid":"realm-signing-key","typ":"at+jwt"}',
        b'{"alg":"RS256","kid":"realm-signing-key","jku":"https://evil.invalid"}',
        b'{"alg":"RS256","kid":"realm-signing-key","kid":"other"}',
        b'{"alg":"RS256","kid":"realm-signing-key","extra":1}',
        b"[]",
        b"{not-json}",
    ],
)
def test_authorization_parser_rejects_unapproved_or_ambiguous_protected_headers(
    header: bytes,
) -> None:
    token = token_with_header_payload_signature(header, b"{}")
    assert_auth_error(
        LineAccountLinkAuthErrorCode.UNAUTHORIZED,
        lambda: parse_handoff_authorization_headers((f"Bearer {token}".encode("ascii"),)),
    )


def test_keycloak_mixed_jwks_validates_whole_set_but_constructs_only_selected_signing_key(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    _, signing_jwk = signing_material
    encryption_jwk = {
        **signing_jwk,
        "kid": "realm-encryption-key",
        "use": "enc",
        "alg": "RSA-OAEP",
    }
    ec_jwk = {
        "kty": "EC",
        "kid": "unrelated-ec",
        "use": "sig",
        "alg": "ES256",
        "crv": "P-256",
        "x": b64url(b"x" * 32),
        "y": b64url(b"y" * 32),
    }
    okp_jwk = {
        "kty": "OKP",
        "kid": "unrelated-okp",
        "use": "sig",
        "alg": "EdDSA",
        "crv": "Ed25519",
        "x": b64url(b"z" * 32),
    }
    body = json.dumps(
        {"keys": [encryption_jwk, ec_jwk, okp_jwk, signing_jwk]},
        separators=(",", ":"),
    ).encode()

    selected = select_handoff_signing_key(body, requested_kid=KID)

    assert selected.key_size == 2048
    assert selected.public_numbers() == signing_material[0].public_key().public_numbers()


def test_valid_provider_set_without_requested_kid_is_authoritative_unauthorized(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    _, jwk = signing_material
    body = json.dumps({"keys": [{**jwk, "kid": "other"}]}, separators=(",", ":")).encode()

    assert_auth_error(
        LineAccountLinkAuthErrorCode.UNAUTHORIZED,
        lambda: select_handoff_signing_key(body, requested_kid=KID),
    )


@pytest.mark.parametrize(
    "mutator",
    [
        lambda jwk: {"keys": [jwk, {**jwk, "alg": "RSA-OAEP"}]},
        lambda jwk: {"keys": [{**jwk, "d": "private"}]},
        lambda jwk: {"keys": [{**jwk, "jku": "https://evil.invalid"}]},
        lambda jwk: {"keys": [{**jwk, "nested": {"x": 1}}]},
        lambda jwk: {"keys": [{**jwk, "key_ops": ["sign"]}]},
        lambda jwk: {"keys": [{**jwk, "x": b64url(b"unexpected")}]},
        lambda jwk: {"keys": [{**jwk, "use": "enc"}]},
        lambda jwk: {"keys": [{**jwk, "alg": "RSA-OAEP"}]},
        lambda jwk: {"keys": [{**jwk, "n": b64url(b"\x03" * 128)}]},
        lambda jwk: {"keys": [{**jwk, "n": b64url(b"\x00" + b"\xff" * 256)}]},
        lambda jwk: {"keys": [{**jwk, "e": b64url(b"\x02")}]},
    ],
)
def test_provider_or_selected_key_shape_failures_are_temporary_unavailability(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
    mutator,
) -> None:
    _, jwk = signing_material
    body = json.dumps(mutator(jwk), separators=(",", ":")).encode()

    assert_auth_error(
        LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
        lambda: select_handoff_signing_key(body, requested_kid=KID),
    )


def test_jwk_canonical_size_boundary_is_exact(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    _, jwk = signing_material
    base_size = len(
        json.dumps(jwk, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    )
    payload_size = 8192 - base_size - len(',"x5c":["",""]')
    at_limit = {**jwk, "x5c": ["a" * 4096, "a" * (payload_size - 4096)]}
    assert len(
        json.dumps(
            at_limit,
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ) == 8192
    body = json.dumps({"keys": [at_limit]}, separators=(",", ":")).encode()
    assert select_handoff_signing_key(body, requested_kid=KID).key_size == 2048

    over_limit = {
        **at_limit,
        "x5c": [at_limit["x5c"][0], at_limit["x5c"][1] + "a"],
    }
    over_body = json.dumps({"keys": [over_limit]}, separators=(",", ":")).encode()
    assert_auth_error(
        LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
        lambda: select_handoff_signing_key(over_body, requested_kid=KID),
    )


def test_verified_rs256_claims_map_to_existing_external_identity_contract(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    private_key, jwk = signing_material
    now = int(time.time())
    token = jwt.encode(
        {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": "keycloak-user-123",
            "iat": now,
            "exp": now + 300,
            "preferred_username": "demo.user",
            "email": "demo@example.invalid",
        },
        private_key,
        algorithm="RS256",
        headers={"kid": KID, "typ": "JWT"},
    )
    parsed = parse_handoff_authorization_headers((f"Bearer {token}".encode(),))
    key = select_handoff_signing_key(
        json.dumps({"keys": [jwk]}, separators=(",", ":")).encode(),
        requested_kid=KID,
    )

    identity = decode_handoff_external_identity(
        parsed,
        signing_key=key,
        issuer=ISSUER,
        audience=AUDIENCE,
    )

    assert identity.provider == "KEYCLOAK"
    assert identity.issuer == ISSUER
    assert identity.subject == "keycloak-user-123"
    assert identity.username == "demo.user"
    assert identity.email == "demo@example.invalid"
    assert identity.assurance == "STANDARD"


@pytest.mark.parametrize(
    "claim_update",
    [
        {"exp": None},
        {"exp": True},
        {"iat": True},
        {"iss": 123},
        {"sub": ""},
        {"aud": "wrong-audience"},
        {"nbf": True},
    ],
)
def test_invalid_or_wrong_type_signed_claims_are_unauthorized(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
    claim_update: dict[str, object],
) -> None:
    private_key, jwk = signing_material
    now = int(time.time())
    claims: dict[str, object] = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": "keycloak-user-123",
        "iat": now,
        "exp": now + 300,
    }
    claims.update(claim_update)
    token = encode_arbitrary_claims(claims, private_key)
    parsed = parse_handoff_authorization_headers((f"Bearer {token}".encode(),))
    key = select_handoff_signing_key(
        json.dumps({"keys": [jwk]}, separators=(",", ":")).encode(),
        requested_kid=KID,
    )

    assert_auth_error(
        LineAccountLinkAuthErrorCode.UNAUTHORIZED,
        lambda: decode_handoff_external_identity(
            parsed,
            signing_key=key,
            issuer=ISSUER,
            audience=AUDIENCE,
        ),
    )


def test_signature_failure_does_not_echo_token_or_parse_error(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    _, jwk = signing_material
    header = b'{"alg":"RS256","kid":"realm-signing-key"}'
    token = token_with_header_payload_signature(header, b'{"duplicate":1,"duplicate":2}')
    parsed = parse_handoff_authorization_headers((f"Bearer {token}".encode(),))
    key = select_handoff_signing_key(
        json.dumps({"keys": [jwk]}, separators=(",", ":")).encode(),
        requested_kid=KID,
    )

    with pytest.raises(LineAccountLinkAuthError) as exc_info:
        decode_handoff_external_identity(
            parsed,
            signing_key=key,
            issuer=ISSUER,
            audience=AUDIENCE,
        )

    assert exc_info.value.code is LineAccountLinkAuthErrorCode.UNAUTHORIZED
    assert token not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


@dataclass
class MutableClock:
    value: float = 0.0

    def __call__(self) -> float:
        return self.value


class FakeJwksFetcher:
    def __init__(
        self,
        *,
        clock: MutableClock,
        keys: dict[str, rsa.RSAPublicKey],
        release: asyncio.Event | None = None,
        body_validated_at: float | None = None,
        close_completed_at: float | None = None,
    ) -> None:
        self.clock = clock
        self.keys = keys
        self.release = release
        self.body_validated_at = body_validated_at
        self.close_completed_at = close_completed_at
        self.calls: list[tuple[str, float]] = []
        self.started = asyncio.Event()
        self.closed = False

    async def fetch_signing_key(
        self, requested_kid: str, *, deadline: float
    ) -> HandoffJwksFetchResult:
        self.calls.append((requested_kid, deadline))
        self.started.set()
        if self.release is not None:
            await self.release.wait()
        now = self.clock()
        return HandoffJwksFetchResult(
            requested_kid=requested_kid,
            signing_key=self.keys.get(requested_kid),
            body_validated_at=now if self.body_validated_at is None else self.body_validated_at,
            close_completed_at=now if self.close_completed_at is None else self.close_completed_at,
        )

    async def aclose(self) -> None:
        self.closed = True


async def assert_async_auth_error(code: LineAccountLinkAuthErrorCode, awaitable) -> None:
    with pytest.raises(LineAccountLinkAuthError) as exc_info:
        await awaitable
    assert exc_info.value.code is code
    assert exc_info.value.__cause__ is None


def test_jwks_positive_and_negative_cache_ttls_are_monotonic_and_expire_at_equality(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    async def scenario() -> None:
        clock = MutableClock()
        public_key = signing_material[0].public_key()
        fetcher = FakeJwksFetcher(clock=clock, keys={KID: public_key})
        cache = LineAccountLinkJwksCache(fetcher=fetcher, clock=clock)

        assert await cache.resolve_signing_key(KID) is public_key
        clock.value = 299.999
        assert await cache.resolve_signing_key(KID) is public_key
        assert len(fetcher.calls) == 1
        clock.value = 300.0
        replacement = rsa.generate_private_key(
            public_exponent=65537, key_size=2048
        ).public_key()
        fetcher.keys[KID] = replacement
        assert await cache.resolve_signing_key(KID) is replacement
        assert len(fetcher.calls) == 2

        missing = "missing-kid"
        clock.value = 305.0
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.UNAUTHORIZED,
            cache.resolve_signing_key(missing),
        )
        clock.value = 334.999
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.UNAUTHORIZED,
            cache.resolve_signing_key(missing),
        )
        assert len(fetcher.calls) == 3
        clock.value = 335.0
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.UNAUTHORIZED,
            cache.resolve_signing_key(missing),
        )
        assert len(fetcher.calls) == 4
        await cache.aclose()
        assert fetcher.closed

    asyncio.run(scenario())


def test_jwks_refresh_cooldown_and_single_flight_fail_followers_closed_without_waiting(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    async def scenario() -> None:
        clock = MutableClock()
        release = asyncio.Event()
        public_key = signing_material[0].public_key()
        fetcher = FakeJwksFetcher(
            clock=clock,
            keys={KID: public_key},
            release=release,
        )
        cache = LineAccountLinkJwksCache(
            fetcher=fetcher,
            clock=clock,
            caller_timeout=0.25,
        )
        owner = asyncio.create_task(cache.resolve_signing_key(KID))
        await fetcher.started.wait()

        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            cache.resolve_signing_key("different-kid"),
        )
        assert len(fetcher.calls) == 1
        release.set()
        assert await owner is public_key

        clock.value = 1.0
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            cache.resolve_signing_key("another-kid"),
        )
        assert len(fetcher.calls) == 1
        await cache.aclose()

    asyncio.run(scenario())


def test_caller_timeout_detaches_strong_whole_task_and_later_harvest_never_refetches(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    async def scenario() -> None:
        clock = MutableClock()
        release = asyncio.Event()
        public_key = signing_material[0].public_key()
        fetcher = FakeJwksFetcher(
            clock=clock,
            keys={KID: public_key},
            release=release,
            body_validated_at=0.003,
            close_completed_at=0.005,
        )
        cache = LineAccountLinkJwksCache(
            fetcher=fetcher,
            clock=clock,
            caller_timeout=0.01,
        )

        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            cache.resolve_signing_key(KID),
        )
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            cache.resolve_signing_key(KID),
        )
        assert len(fetcher.calls) == 1

        release.set()
        await asyncio.sleep(0)
        clock.value = 0.008
        assert await cache.resolve_signing_key(KID) is public_key
        assert len(fetcher.calls) == 1
        await cache.aclose()

    asyncio.run(scenario())


def test_late_close_result_is_harvested_once_as_failure_without_cache_or_retry(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    async def scenario() -> None:
        clock = MutableClock()
        release = asyncio.Event()
        fetcher = FakeJwksFetcher(
            clock=clock,
            keys={KID: signing_material[0].public_key()},
            release=release,
            body_validated_at=0.005,
            close_completed_at=0.01,
        )
        cache = LineAccountLinkJwksCache(
            fetcher=fetcher,
            clock=clock,
            caller_timeout=0.01,
        )
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            cache.resolve_signing_key(KID),
        )
        release.set()
        await asyncio.sleep(0)
        clock.value = 0.01
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            cache.resolve_signing_key(KID),
        )
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            cache.resolve_signing_key(KID),
        )
        assert len(fetcher.calls) == 1
        await cache.aclose()

    asyncio.run(scenario())


class FakeHttpcoreResponse:
    def __init__(
        self,
        *,
        status: int,
        headers: list[tuple[bytes, bytes]],
        chunks: list[bytes],
        close_release: asyncio.Event | None = None,
    ) -> None:
        self.status = status
        self.headers = headers
        self._chunks = chunks
        self.close_release = close_release
        self.close_count = 0

    async def aiter_stream(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.close_count += 1
        if self.close_release is not None:
            await self.close_release.wait()


class FakeHttpcorePool:
    def __init__(self, response: FakeHttpcoreResponse) -> None:
        self.response = response
        self.requests: list[dict[str, object]] = []
        self.closed = False

    @asynccontextmanager
    async def stream(self, method, url, *, headers, content, extensions):
        self.requests.append(
            {
                "method": method,
                "url": url,
                "headers": headers,
                "content": content,
                "extensions": extensions,
            }
        )
        try:
            yield self.response
        finally:
            await self.response.aclose()

    async def aclose(self) -> None:
        self.closed = True


def jwks_body(jwk: dict[str, object]) -> bytes:
    return json.dumps({"keys": [jwk]}, separators=(",", ":")).encode()


def test_httpcore_fetcher_uses_one_credential_free_get_and_validates_stream_before_close(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    async def scenario() -> None:
        body = jwks_body(signing_material[1])
        response = FakeHttpcoreResponse(
            status=200,
            headers=[
                (b"Content-Type", b"application/json; charset=utf-8"),
                (b"Content-Length", str(len(body)).encode()),
            ],
            chunks=[body[:17], body[17:]],
        )
        pool = FakeHttpcorePool(response)
        clock = MutableClock(5.0)
        fetcher = HttpcoreHandoffJwksFetcher(
            "https://auth.example.test/realms/aibox/protocol/openid-connect/certs",
            clock=clock,
            pool=pool,
        )

        result = await fetcher.fetch_signing_key(KID, deadline=6.0)

        assert result.signing_key is not None
        assert result.body_validated_at == 5.0
        assert result.close_completed_at == 5.0
        assert response.close_count == 1
        assert pool.requests == [
            {
                "method": b"GET",
                "url": b"https://auth.example.test/realms/aibox/protocol/openid-connect/certs",
                "headers": [
                    (b"Host", b"auth.example.test"),
                    (b"Accept", b"application/json"),
                    (b"Accept-Encoding", b"identity"),
                ],
                "content": None,
                "extensions": {
                    "timeout": {
                        "connect": 1.0,
                        "read": 1.0,
                        "write": 1.0,
                        "pool": 1.0,
                    }
                },
            }
        ]
        await fetcher.aclose()
        assert pool.closed

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("status", "headers", "chunks"),
    [
        (302, [(b"Content-Type", b"application/json")], [b"{}"]),
        (200, [(b"Content-Type", b"text/plain")], [b"{}"]),
        (200, [(b"Content-Type", b"application/json"), (b"Content-Encoding", b"gzip")], [b"{}"]),
        (200, [(b"Content-Type", b"application/json"), (b"Location", b"https://evil.invalid")], [b"{}"]),
        (200, [(b"Content-Type", b"application/json"), (b"Set-Cookie", b"x=y")], [b"{}"]),
        (200, [(b"Content-Type", b"application/json"), (b"Content-Length", b"02")], [b"{}"]),
        (200, [(b"Content-Type", b"application/json"), (b"Content-Length", b"1")], [b"{}"]),
        (200, [(b"Content-Type", b"application/json")], [b"x" * 65_537]),
        (200, [(b"Content-Type", b"application/json")] * 65, [b"{}"]),
    ],
)
def test_httpcore_fetcher_rejects_redirect_header_and_body_contract_failures(
    status: int,
    headers: list[tuple[bytes, bytes]],
    chunks: list[bytes],
) -> None:
    async def scenario() -> None:
        response = FakeHttpcoreResponse(status=status, headers=headers, chunks=chunks)
        pool = FakeHttpcorePool(response)
        fetcher = HttpcoreHandoffJwksFetcher(
            "https://auth.example.test/realms/aibox/protocol/openid-connect/certs",
            clock=MutableClock(),
            pool=pool,
        )
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            fetcher.fetch_signing_key(KID, deadline=1.0),
        )
        assert response.close_count == 1
        assert len(pool.requests) == 1
        await fetcher.aclose()

    asyncio.run(scenario())


def test_response_header_pair_and_byte_boundaries_are_exact(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    async def fetch(headers: list[tuple[bytes, bytes]]) -> LineAccountLinkAuthErrorCode | None:
        body = jwks_body(signing_material[1])
        response = FakeHttpcoreResponse(status=200, headers=headers, chunks=[body])
        fetcher = HttpcoreHandoffJwksFetcher(
            "https://auth.example.test/realms/aibox/protocol/openid-connect/certs",
            clock=MutableClock(),
            pool=FakeHttpcorePool(response),
        )
        try:
            await fetcher.fetch_signing_key(KID, deadline=1.0)
        except LineAccountLinkAuthError as exc:
            return exc.code
        finally:
            await fetcher.aclose()
        return None

    content_type = (b"Content-Type", b"application/json")
    base = len(content_type[0]) + len(content_type[1]) + 4
    at_limit = [content_type, (b"X-Pad", b"a" * (16_384 - base - len(b"X-Pad") - 4))]
    assert asyncio.run(fetch(at_limit)) is None
    over_limit = [content_type, (b"X-Pad", at_limit[1][1] + b"a")]
    assert asyncio.run(fetch(over_limit)) is LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE


def test_production_builder_owns_cache_fetcher_and_rejects_use_after_close() -> None:
    async def scenario() -> None:
        cache = build_line_account_link_jwks_cache(
            "http://keycloak:8080/realms/aibox/protocol/openid-connect/certs"
        )
        await cache.aclose()
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            cache.resolve_signing_key(KID),
        )

    asyncio.run(scenario())


def test_provider_array_ascii_and_empty_set_contract_is_strict(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    _, jwk = signing_material
    assert_auth_error(
        LineAccountLinkAuthErrorCode.UNAUTHORIZED,
        lambda: select_handoff_signing_key(b'{"keys":[]}', requested_kid=KID),
    )
    for invalid in (
        {**jwk, "x5c": ["a"] * 5},
        {**jwk, "x5c": ["a" * 4097]},
        {**jwk, "x5c": ["cert-非-ascii"]},
        {**jwk, "x5t": "非-ascii"},
    ):
        assert_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            lambda invalid=invalid: select_handoff_signing_key(
                jwks_body(invalid), requested_kid=KID
            ),
        )


def test_cache_bounds_positive_32_and_negative_128_entries(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    async def scenario() -> None:
        clock = MutableClock()
        public_key = signing_material[0].public_key()
        keys = {f"positive-{index}": public_key for index in range(33)}
        fetcher = FakeJwksFetcher(clock=clock, keys=keys)
        cache = LineAccountLinkJwksCache(fetcher=fetcher, clock=clock)
        for index, kid in enumerate(keys):
            clock.value = index * 5.0
            assert await cache.resolve_signing_key(kid) is public_key
        assert cache.cache_sizes == (32, 0)

        for index in range(129):
            clock.value = 200.0 + index * 5.0
            await assert_async_auth_error(
                LineAccountLinkAuthErrorCode.UNAUTHORIZED,
                cache.resolve_signing_key(f"negative-{index}"),
            )
        assert cache.cache_sizes == (32, 128)
        await cache.aclose()

    asyncio.run(scenario())


def test_completed_result_harvest_age_five_seconds_is_rejected_without_refetch(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    async def scenario() -> None:
        clock = MutableClock()
        release = asyncio.Event()
        fetcher = FakeJwksFetcher(
            clock=clock,
            keys={KID: signing_material[0].public_key()},
            release=release,
            body_validated_at=0.003,
            close_completed_at=0.005,
        )
        cache = LineAccountLinkJwksCache(
            fetcher=fetcher,
            clock=clock,
            caller_timeout=0.01,
        )
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            cache.resolve_signing_key(KID),
        )
        release.set()
        await asyncio.sleep(0)
        clock.value = 5.003
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            cache.resolve_signing_key(KID),
        )
        assert len(fetcher.calls) == 1
        await cache.aclose()

    asyncio.run(scenario())


def test_hanging_response_close_keeps_one_task_and_one_get_then_late_result_fails_closed(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    async def scenario() -> None:
        close_release = asyncio.Event()
        body = jwks_body(signing_material[1])
        response = FakeHttpcoreResponse(
            status=200,
            headers=[(b"Content-Type", b"application/json")],
            chunks=[body],
            close_release=close_release,
        )
        pool = FakeHttpcorePool(response)
        fetcher = HttpcoreHandoffJwksFetcher(
            "https://auth.example.test/realms/aibox/protocol/openid-connect/certs",
            pool=pool,
        )
        cache = LineAccountLinkJwksCache(fetcher=fetcher, caller_timeout=0.05)

        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            cache.resolve_signing_key(KID),
        )
        assert cache.network_task_count == 1
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            cache.resolve_signing_key(KID),
        )
        assert len(pool.requests) == 1
        close_release.set()
        for _ in range(10):
            await asyncio.sleep(0)
            if cache.network_task_count == 0:
                break
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            cache.resolve_signing_key(KID),
        )
        assert len(pool.requests) == 1
        await cache.aclose()

    asyncio.run(scenario())


def test_malformed_provider_response_never_enters_authoritative_negative_cache() -> None:
    async def scenario() -> None:
        response = FakeHttpcoreResponse(
            status=200,
            headers=[(b"Content-Type", b"application/json")],
            chunks=[b'{"keys":[{"kid":"missing-kid","kty":"RSA","d":"private"}]}'],
        )
        fetcher = HttpcoreHandoffJwksFetcher(
            "https://auth.example.test/realms/aibox/protocol/openid-connect/certs",
            clock=MutableClock(),
            pool=FakeHttpcorePool(response),
        )
        cache = LineAccountLinkJwksCache(fetcher=fetcher, clock=MutableClock())
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            cache.resolve_signing_key("missing-kid"),
        )
        assert cache.cache_sizes == (0, 0)
        await cache.aclose()

    asyncio.run(scenario())


def test_slow_drip_body_respects_original_deadline_closes_once_and_never_negative_caches() -> None:
    class SlowBodyResponse(FakeHttpcoreResponse):
        async def aiter_stream(self):
            await asyncio.sleep(0.1)
            yield b'{"keys":[]}'

    async def scenario() -> None:
        response = SlowBodyResponse(
            status=200,
            headers=[(b"Content-Type", b"application/json")],
            chunks=[],
        )
        pool = FakeHttpcorePool(response)
        fetcher = HttpcoreHandoffJwksFetcher(
            "https://auth.example.test/realms/aibox/protocol/openid-connect/certs",
            pool=pool,
        )
        cache = LineAccountLinkJwksCache(fetcher=fetcher, caller_timeout=0.02)
        started = time.monotonic()
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            cache.resolve_signing_key(KID),
        )
        assert time.monotonic() - started < 0.08
        await cache.aclose()
        assert response.close_count == 1
        assert len(pool.requests) == 1
        assert cache.cache_sizes == (0, 0)

    asyncio.run(scenario())


def test_response_accepts_exact_64_pairs_16384_bytes_and_65536_body(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    async def scenario() -> None:
        compact = jwks_body(signing_material[1])
        body = compact + b" " * (65_536 - len(compact))
        headers = [(b"Content-Type", b"application/json")]
        headers.extend((f"X-{index}".encode(), b"v") for index in range(62))
        current = sum(len(name) + len(value) + 4 for name, value in headers)
        headers.append((b"X-Pad", b"a" * (16_384 - current - len(b"X-Pad") - 4)))
        assert len(headers) == 64
        assert sum(len(name) + len(value) + 4 for name, value in headers) == 16_384
        response = FakeHttpcoreResponse(status=200, headers=headers, chunks=[body])
        fetcher = HttpcoreHandoffJwksFetcher(
            "https://auth.example.test/realms/aibox/protocol/openid-connect/certs",
            clock=MutableClock(),
            pool=FakeHttpcorePool(response),
        )
        assert (
            await fetcher.fetch_signing_key(KID, deadline=1.0)
        ).signing_key is not None
        await fetcher.aclose()

    asyncio.run(scenario())


def test_resolver_reuses_one_strong_future_during_stall_and_ttl_expires_at_60() -> None:
    async def scenario() -> None:
        clock = MutableClock()
        started = threading.Event()
        release = threading.Event()
        calls = 0

        def resolve(_host: str, _port: int) -> object:
            nonlocal calls
            calls += 1
            started.set()
            release.wait()
            return ["127.0.0.1"]

        resolver = handoff_auth_module._BoundedHandoffResolver(
            "auth.example.test",
            443,
            clock=clock,
            resolver=resolve,
        )
        owner = asyncio.create_task(resolver.addresses(deadline=1.0))
        while not started.is_set():
            await asyncio.sleep(0)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(owner), timeout=0.01)
        follower = asyncio.create_task(resolver.addresses(deadline=1.0))
        await asyncio.sleep(0)
        assert resolver.in_flight_count == 1
        assert calls == 1
        release.set()
        assert await owner == ("127.0.0.1",)
        assert await follower == ("127.0.0.1",)
        clock.value = 59.999
        assert await resolver.addresses(deadline=61.0) == ("127.0.0.1",)
        assert calls == 1
        clock.value = 60.0
        assert await resolver.addresses(deadline=61.0) == ("127.0.0.1",)
        assert calls == 2
        resolver.close()

    asyncio.run(scenario())


def test_completed_resolver_failure_can_be_retried_in_a_later_admission() -> None:
    async def scenario() -> None:
        calls = 0

        def resolve(_host: str, _port: int) -> object:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise socket.gaierror("temporary")
            return ["127.0.0.1"]

        resolver = handoff_auth_module._BoundedHandoffResolver(
            "auth.example.test",
            443,
            clock=time.monotonic,
            resolver=resolve,
        )
        with pytest.raises(socket.gaierror):
            await resolver.addresses(deadline=time.monotonic() + 1.0)
        assert await resolver.addresses(deadline=time.monotonic() + 1.0) == (
            "127.0.0.1",
        )
        assert calls == 2
        resolver.close()

    asyncio.run(scenario())


class RecordingNetworkStream(handoff_auth_module.httpcore.AsyncNetworkStream):
    def __init__(self, *, tls_failure: bool = False) -> None:
        self.tls_failure = tls_failure
        self.server_names: list[str | None] = []
        self.closed = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return b""

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        return None

    async def aclose(self) -> None:
        self.closed = True

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ):
        self.server_names.append(server_hostname)
        if self.tls_failure:
            raise handoff_auth_module.httpcore.ConnectError()
        return self

    def get_extra_info(self, info: str):
        return None


class RecordingNetworkBackend(handoff_auth_module.httpcore.AsyncNetworkBackend):
    def __init__(self, streams: dict[str, RecordingNetworkStream] | None = None) -> None:
        self.streams = streams or {}
        self.calls: list[tuple[str, int, float | None]] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ):
        self.calls.append((host, port, timeout))
        stream = self.streams.get(host)
        if stream is None:
            raise handoff_auth_module.httpcore.ConnectError()
        return stream

    async def connect_unix_socket(self, path: str, timeout=None, socket_options=None):
        raise handoff_auth_module.httpcore.ConnectError()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class ScriptedHttpStream(handoff_auth_module.httpcore.AsyncNetworkStream):
    def __init__(self, reads: list[bytes]) -> None:
        self.reads = list(reads)
        self.writes: list[bytes] = []
        self.closed = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if not self.reads:
            return b""
        chunk = self.reads.pop(0)
        assert len(chunk) <= max_bytes
        return chunk

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.writes.append(buffer)

    async def aclose(self) -> None:
        self.closed = True

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ):
        return self

    def get_extra_info(self, info: str):
        return None


class SingleStreamBackend(handoff_auth_module.httpcore.AsyncNetworkBackend):
    def __init__(self, stream: ScriptedHttpStream) -> None:
        self.stream = stream
        self.connect_count = 0

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ):
        self.connect_count += 1
        return self.stream

    async def connect_unix_socket(self, path: str, timeout=None, socket_options=None):
        raise handoff_auth_module.httpcore.ConnectError()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


@pytest.mark.parametrize(
    "reads",
    [
        [
            b"HTTP/1.1 200 OK\r\nX-Pad: " + b"a" * (65_536 - 24),
            b"a" * 36_865,
        ],
        [
            b"HTTP/1.1 200 OK\r\nX-Pad: " + b"a" * (65_536 - 24),
            b"a" * 36_864,
            b"a" * (65_536 - 4) + b"\r\n\r\n",
        ],
    ],
)
def test_pinned_h11_incomplete_and_complete_late_terminator_bounds_fail_closed(
    reads: list[bytes],
) -> None:
    async def scenario() -> None:
        stream = ScriptedHttpStream(reads)
        backend = SingleStreamBackend(stream)
        pool = handoff_auth_module.httpcore.AsyncConnectionPool(
            max_connections=1,
            max_keepalive_connections=0,
            keepalive_expiry=0.0,
            http1=True,
            http2=False,
            retries=0,
            proxy=None,
            network_backend=backend,
        )
        fetcher = HttpcoreHandoffJwksFetcher(
            "http://auth.example.test/realms/aibox/protocol/openid-connect/certs",
            pool=pool,
        )
        await assert_async_auth_error(
            LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
            fetcher.fetch_signing_key(KID, deadline=time.monotonic() + 1.0),
        )
        assert backend.connect_count == 1
        await fetcher.aclose()
        assert stream.closed

    asyncio.run(scenario())


def test_numeric_backend_preserves_original_sni_and_falls_back_with_one_deadline() -> None:
    async def scenario() -> None:
        first = RecordingNetworkStream(tls_failure=True)
        second = RecordingNetworkStream()
        delegate = RecordingNetworkBackend(
            {"192.0.2.1": first, "192.0.2.2": second}
        )
        resolver = handoff_auth_module._BoundedHandoffResolver(
            "auth.example.test",
            443,
            clock=time.monotonic,
            resolver=lambda _host, _port: ["192.0.2.1", "192.0.2.2"],
        )
        backend = handoff_auth_module._ResolvedAddressBackend(
            original_host="auth.example.test",
            original_port=443,
            resolver=resolver,
            clock=time.monotonic,
            delegate=delegate,
        )
        token = backend.set_deadline(time.monotonic() + 1.0)
        try:
            stream = await backend.connect_tcp("auth.example.test", 443)
            secured = await stream.start_tls(
                ssl.create_default_context(),
                server_hostname="auth.example.test",
            )
            assert secured is not None
        finally:
            backend.reset_deadline(token)
            resolver.close()
        assert [call[:2] for call in delegate.calls] == [
            ("192.0.2.1", 443),
            ("192.0.2.2", 443),
        ]
        assert first.server_names == ["auth.example.test"]
        assert second.server_names == ["auth.example.test"]
        assert first.closed

    asyncio.run(scenario())


def test_dns_crossing_original_deadline_performs_zero_tcp_connects() -> None:
    async def scenario() -> None:
        release = threading.Event()

        def resolve(_host: str, _port: int) -> object:
            release.wait()
            return ["127.0.0.1"]

        delegate = RecordingNetworkBackend({"127.0.0.1": RecordingNetworkStream()})
        resolver = handoff_auth_module._BoundedHandoffResolver(
            "auth.example.test",
            443,
            clock=time.monotonic,
            resolver=resolve,
        )
        backend = handoff_auth_module._ResolvedAddressBackend(
            original_host="auth.example.test",
            original_port=443,
            resolver=resolver,
            clock=time.monotonic,
            delegate=delegate,
        )
        token = backend.set_deadline(time.monotonic() + 0.01)
        asyncio.get_running_loop().call_later(0.02, release.set)
        try:
            with pytest.raises(handoff_auth_module.httpcore.ConnectTimeout):
                await backend.connect_tcp("auth.example.test", 443)
        finally:
            backend.reset_deadline(token)
            resolver.close()
        assert delegate.calls == []

    asyncio.run(scenario())


def test_production_fetcher_pins_httpcore_pool_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class CapturingPool:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)

        async def aclose(self) -> None:
            captured["closed"] = True

    monkeypatch.setattr(
        handoff_auth_module.httpcore,
        "AsyncConnectionPool",
        CapturingPool,
    )
    context = ssl.create_default_context()
    fetcher = HttpcoreHandoffJwksFetcher(
        "https://auth.example.test/realms/aibox/protocol/openid-connect/certs",
        ssl_context=context,
        resolver=lambda _host, _port: ["127.0.0.1"],
    )
    assert captured["ssl_context"] is context
    assert captured["proxy"] is None
    assert captured["max_connections"] == 1
    assert captured["max_keepalive_connections"] == 0
    assert captured["keepalive_expiry"] == 0.0
    assert captured["http1"] is True
    assert captured["http2"] is False
    assert captured["retries"] == 0
    assert isinstance(
        captured["network_backend"],
        handoff_auth_module.httpcore.AsyncNetworkBackend,
    )
    asyncio.run(fetcher.aclose())
    assert captured["closed"] is True


def test_fetcher_preserves_bracketed_ipv6_and_nondefault_port_in_host_header(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    async def scenario() -> None:
        body = jwks_body(signing_material[1])
        pool = FakeHttpcorePool(
            FakeHttpcoreResponse(
                status=200,
                headers=[(b"Content-Type", b"application/json")],
                chunks=[body],
            )
        )
        fetcher = HttpcoreHandoffJwksFetcher(
            "https://[2001:db8::1]:8443/realms/aibox/protocol/openid-connect/certs",
            clock=MutableClock(),
            pool=pool,
        )
        await fetcher.fetch_signing_key(KID, deadline=1.0)
        assert pool.requests[0]["headers"][0] == (
            b"Host",
            b"[2001:db8::1]:8443",
        )
        await fetcher.aclose()

    asyncio.run(scenario())


def test_real_httpcore_pool_connects_only_to_resolved_numeric_address_and_sends_original_host(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
) -> None:
    async def scenario() -> None:
        requests: list[bytes] = []
        body = jwks_body(signing_material[1])

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            request = await reader.readuntil(b"\r\n\r\n")
            requests.append(request)
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n".encode()
                + b"Connection: close\r\n\r\n"
                + body
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        try:
            server = await asyncio.start_server(handle, "127.0.0.1", 0)
        except PermissionError:
            pytest.skip("local sandbox does not permit loopback listeners")
        port = server.sockets[0].getsockname()[1]
        fetcher = HttpcoreHandoffJwksFetcher(
            f"http://auth.example.test:{port}/realms/aibox/protocol/openid-connect/certs",
            resolver=lambda _host, _port: ["127.0.0.1"],
        )
        try:
            result = await fetcher.fetch_signing_key(
                KID, deadline=time.monotonic() + 1.0
            )
            assert result.signing_key is not None
        finally:
            await fetcher.aclose()
            server.close()
            await server.wait_closed()
        assert len(requests) == 1
        assert requests[0].startswith(
            b"GET /realms/aibox/protocol/openid-connect/certs HTTP/1.1\r\n"
        )
        assert f"Host: auth.example.test:{port}\r\n".encode() in requests[0]
        assert b"Accept: application/json\r\n" in requests[0]
        assert b"Accept-Encoding: identity\r\n" in requests[0]
        assert b"Authorization:" not in requests[0]
        assert b"Cookie:" not in requests[0]

    asyncio.run(scenario())


def test_local_tls_fixture_proves_original_sni_and_wrong_hostname_failure(
    signing_material: tuple[rsa.RSAPrivateKey, dict[str, object]],
    tmp_path,
) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "auth.example.test")]
    )
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("auth.example.test")]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .sign(private_key, hashes.SHA256())
    )
    cert_pem = certificate.public_bytes(serialization.Encoding.PEM)
    cert_path = tmp_path / "jwks-cert.pem"
    key_path = tmp_path / "jwks-key.pem"
    cert_path.write_bytes(cert_pem)
    key_path.write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )

    async def scenario() -> None:
        requests: list[bytes] = []
        sni_names: list[str | None] = []
        body = jwks_body(signing_material[1])
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(cert_path, key_path)
        server_context.sni_callback = (
            lambda _socket, server_name, _context: sni_names.append(server_name)
        )

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            request = await reader.readuntil(b"\r\n\r\n")
            requests.append(request)
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n".encode()
                + b"Connection: close\r\n\r\n"
                + body
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        try:
            server = await asyncio.start_server(
                handle,
                "127.0.0.1",
                0,
                ssl=server_context,
            )
        except PermissionError:
            pytest.skip("local sandbox does not permit loopback listeners")
        port = server.sockets[0].getsockname()[1]
        client_context = ssl.create_default_context(cadata=cert_pem.decode("ascii"))
        valid_fetcher = HttpcoreHandoffJwksFetcher(
            f"https://auth.example.test:{port}/realms/aibox/protocol/openid-connect/certs",
            resolver=lambda _host, _port: ["127.0.0.1"],
            ssl_context=client_context,
        )
        wrong_host_fetcher = HttpcoreHandoffJwksFetcher(
            f"https://wrong.example.test:{port}/realms/aibox/protocol/openid-connect/certs",
            resolver=lambda _host, _port: ["127.0.0.1"],
            ssl_context=client_context,
        )
        try:
            assert (
                await valid_fetcher.fetch_signing_key(
                    KID, deadline=time.monotonic() + 1.0
                )
            ).signing_key is not None
            await assert_async_auth_error(
                LineAccountLinkAuthErrorCode.TEMPORARILY_UNAVAILABLE,
                wrong_host_fetcher.fetch_signing_key(
                    KID, deadline=time.monotonic() + 1.0
                ),
            )
        finally:
            await valid_fetcher.aclose()
            await wrong_host_fetcher.aclose()
            server.close()
            await server.wait_closed()
        assert sni_names == ["auth.example.test", "wrong.example.test"]
        assert len(requests) == 1
        assert f"Host: auth.example.test:{port}\r\n".encode() in requests[0]

    asyncio.run(scenario())
