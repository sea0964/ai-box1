from __future__ import annotations

import base64
import hashlib
import inspect
import json
import logging
from collections.abc import Callable
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.line_account_link_handoff import (
    BrowserHandoffPayload,
    BrowserHandoffV2Payload,
    HandoffConfigurationError,
    HandoffDisabledError,
    HandoffExpiredTokenError,
    HandoffV2ExpiredTokenError,
    HandoffInvalidTokenError,
    HandoffKeyUnavailableError,
    HandoffKeyPolicy,
    HandoffPayload,
    HandoffV2Payload,
    LineAccountLinkHandoffCodec,
    RedirectTicketPayload,
    RedirectTicketV2Payload,
    V2SealedEnvelope,
    build_line_account_link_location,
)
from app.line_account_link_gateway import _set_cookie
from app.secret_store import EnvironmentMasterKeyProvider, SecretConfigurationError
from app import line_account_link_handoff as handoff_module


ORIGIN = "https://ai-box.example"
MASTER_KEY = bytes.fromhex("000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f")
BINDING_ID = "11111111-1111-4111-8111-111111111111"
LINK_SESSION_ID = "22222222-2222-4222-8222-222222222222"
TENANT_ID_V2 = "11111111-1111-4111-8111-111111111111"
BINDING_ID_V2 = "22222222-2222-4222-8222-222222222222"
INTENT_ID_V2 = "33333333-3333-4333-8333-333333333333"
TARGET_USER_ID_V2 = "44444444-4444-4444-8444-444444444444"
TARGET_MEMBERSHIP_ID_V2 = "55555555-5555-4555-8555-555555555555"
ATTEMPT_ID_V2 = "66666666-6666-4666-8666-666666666666"
LINK_SESSION_ID_V2 = "77777777-7777-4777-8777-777777777777"
ISSUER_V2 = "line:provider:LINE_MESSAGING_API"
LINE_USER_ID_V2 = "U0123456789abcdef0123456789abcdef"
HANDOFF_ID_V2 = "A" * 43
FLOW_ID_V2 = "MDAwMDAwMDAwMDAwMDAwMA"
NONCE_V2 = "ICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICA"
HANDOFF_DIGEST_V2 = "0f007385b6f9d4b7eeb2748605afe1a984a0a3bfa3f014d09e2a784ce9e5cd1a"
SUBJECT_COMMITMENT_V2 = "d67756a2014f6fafcc1bee13d3961cd1695ec799d91935d4876210bd1c2c9d44"


class RecordingMasterKeyProvider:
    def __init__(
        self,
        *,
        current: str = "v1",
        keys: dict[str, bytes] | None = None,
        advertised: tuple[str, ...] | None = None,
    ) -> None:
        self.current = current
        self.keys = keys or {"v1": MASTER_KEY}
        self.advertised = advertised or tuple(self.keys)
        self.get_key_calls: list[str] = []

    def current_key_version(self) -> str:
        return self.current

    def available_key_versions(self) -> tuple[str, ...]:
        return self.advertised

    def get_key(self, key_version: str) -> bytes:
        self.get_key_calls.append(key_version)
        return self.keys[key_version]


class MutableClock:
    def __init__(self, epoch: int) -> None:
        self.epoch = epoch

    def __call__(self) -> datetime:
        return datetime.fromtimestamp(self.epoch, tz=timezone.utc)


class SequenceNonceSource:
    def __init__(self, *values: bytes) -> None:
        self._values = iter(values)

    def __call__(self) -> bytes:
        return next(self._values)


def utc_clock(epoch: int) -> Callable[[], datetime]:
    return lambda: datetime.fromtimestamp(epoch, tz=timezone.utc)


# Literal fixtures generated with Node.js v22.22.2 using node:crypto
# hkdfSync('sha256', ...) and createCipheriv('aes-256-gcm'), then independently
# cross-checked once with repository-locked Python cryptography 50.0.1. Test
# runtime never derives an expected key/token or serializes expected AAD/plaintext.
GOLDEN_VECTORS: tuple[dict[str, Any], ...] = (
    {
        "kind": "handoff",
        "provenance": "Node.js v22.22.2 node:crypto; cryptography 50.0.1 cross-check",
        "master_key_hex": "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f",
        "now": 2_000_000_000,
        "nonce_hex": "000102030405060708090a0b",
        "aad": '["AIBox.LineAccountLink.Envelope.v1","lalh1","v1","https://ai-box.example"]',
        "plaintext": '{"purpose":"handoff","handoff_id":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA","binding_id":"11111111-1111-4111-8111-111111111111","audience":"https://ai-box.example","link_token":"line-link-token-123","provider_deadline":2000000600,"issued_at":2000000000,"expires_at":2000000300}',
        "derived_key_hex": "76778e16ed86bb6bb6e89bebecd561af0e9754196cd7a14bffaa2904c96b39aa",
        "payload": HandoffPayload(
            handoff_id="A" * 43,
            binding_id=BINDING_ID,
            audience=ORIGIN,
            link_token="line-link-token-123",
            provider_deadline=2_000_000_600,
            issued_at=2_000_000_000,
            expires_at=2_000_000_300,
        ),
        "token": "lalh1.v1.AAECAwQFBgcICQoL.sNMNk8WClGsKs6k5qI3bGt3P1f6TTE-IvJhsNtl8nB1zCBAxt21O_-bfstPG87jwGWDmIWE7yPXSKg_e3cIOvCFFr407xn-VD-3Z2oOjCgQkp8B0yl_1sQ6YB4UZWj6UwiRXN6x0AmAharp5BvT21m0EGG_M-jf3qr7WaCOeqIie94I6GrnkU4chl4QEYWim_7OU-3xzl7_mWcY5GrhG962yeXxfqoiSgKWrGuMJcGigXk54BsBR7FzR8-adYssk8cH-9u9w3cf_CX72PNE0rvTBe6HK09Km7pKRy8DoXHGpaeUji07T_iFVE6qIjOdA5LUpFZtTbf7CtKReawHWrD3ggSPqGSWlb-5Txn554vW2A2cixrUHXldjrVv_GPCPBvusXI_9G9XX",
    },
    {
        "kind": "browser",
        "provenance": "Node.js v22.22.2 node:crypto; cryptography 50.0.1 cross-check",
        "master_key_hex": "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f",
        "now": 2_000_000_000,
        "nonce_hex": "101112131415161718191a1b",
        "aad": '["AIBox.LineAccountLink.Envelope.v1","lalb1","v1","https://ai-box.example"]',
        "plaintext": '{"purpose":"browser","handoff_id":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA","flow_id":"BBBBBBBBBBBBBBBBBBBBBB","binding_id":"11111111-1111-4111-8111-111111111111","audience":"https://ai-box.example","link_token":"line-link-token-123","provider_deadline":2000000600,"issued_at":2000000000,"expires_at":2000000300}',
        "derived_key_hex": "505bb64e3c746dea743238c713356cc87aca04937aad4de3c88be676c59f3682",
        "payload": BrowserHandoffPayload(
            handoff_id="A" * 43,
            flow_id="B" * 22,
            binding_id=BINDING_ID,
            audience=ORIGIN,
            link_token="line-link-token-123",
            provider_deadline=2_000_000_600,
            issued_at=2_000_000_000,
            expires_at=2_000_000_300,
        ),
        "token": "lalb1.v1.EBESExQVFhcYGRob.k9GnekB9NJN163wAVekYjswoGl9rh62asyBFQZN0X_klza2Xc-CM06uwuLP5b6NnwOi3WhBI3WXFsNPS4pRphrvu41E_gPgTN-RgTWRy4a3_xabGkg-lfi2JKDKpbft4Bp0-9JorkdX-w_A0SsguXgSJiNCIdo7oDyA0A1TaRIDIZnKaZSlID_kHcBAbhkUJcexuOARhx2GTEoBi2FQDXkeWf4dtSXhrlA5AfPpREsfUlXVCpUZwINvS5w3NkYJ2_eW43RN2KOHxE4BbUtp-VUHcS7-yUJEvIPzYWCfV307uas61WZlm0aOwYrWGbkYYXsxVeX_rZbUw81V9nGtmlIxrLzGCjTCt8eSWCv2BCYjnVBqRI3tE_knDCRMgNqczehp3SZwCEyl9vV_ezJil_3Z9fhsvc9mthzi1V_U_5JRR56VoFxE7PXyh_gA",
    },
    {
        "kind": "redirect",
        "provenance": "Node.js v22.22.2 node:crypto; cryptography 50.0.1 cross-check",
        "master_key_hex": "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f",
        "now": 2_000_000_100,
        "nonce_hex": "202122232425262728292a2b",
        "aad": '["AIBox.LineAccountLink.Envelope.v1","lalr1","v1","https://ai-box.example"]',
        "plaintext": '{"purpose":"redirect","link_session_id":"22222222-2222-4222-8222-222222222222","binding_id":"11111111-1111-4111-8111-111111111111","audience":"https://ai-box.example","handoff_digest":"dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd","flow_id":"BBBBBBBBBBBBBBBBBBBBBB","link_token":"line-link-token-123","nonce":"CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC","issued_at":2000000100,"expires_at":2000000160}',
        "derived_key_hex": "7f4b7a87e6c423a2c9d61f36f869f569aa50d7d6459f023e06bc67232658b175",
        "payload": RedirectTicketPayload(
            link_session_id=LINK_SESSION_ID,
            binding_id=BINDING_ID,
            audience=ORIGIN,
            handoff_digest="d" * 64,
            flow_id="B" * 22,
            link_token="line-link-token-123",
            nonce="C" * 43,
            issued_at=2_000_000_100,
            expires_at=2_000_000_160,
        ),
        "token": "lalr1.v1.ICEiIyQlJicoKSor.8RWLLjdYooFLwikQxsRsoiQjo6e33I8zp5PWcWrKxoK_4_JMn2zQWlmh77tKAzfJVD8C8cOPfUMNpJOYpaQtdeOI0cQngrstFMBpx2XWfWmYNm1FIw64AMw8Mo175m9NbocHOxd47UXCN9IlMdVqvhSTCGbWdRI7mVtbpon00rCR-S-S5OUwn388ByMaW3xIvpL6T2E5WjoOGNcu1yfMb8_rXrHIADbHL4Tzm5QgppGcXB6_dB0kdzZwPZOEg1-p4KBK9wzfdjfA-LTXHk-ff_mbD61j9RuAqmUJVZ7AQUPbrx1oH3VDgHPPKvyjq6Vk7SEb5xLoq6VFqR50zMXe0_hoTKm2d-RfU_NPDYxV4gng1915egowZnvvrknaTzMxHl6tav5UmH86Iplaaj_L6Uh_b90AKpqfHSgAL5n6EfryNZS7LIYtazMuQv5xzdmWzbpXiJyZFFHocc7z9XZiKasjK63lspHbwFph5usdQ5HYcHkFycM518hS_fE2kBzpak8Zmk00Z-4_aqf8WZJJ-XG0V9Cs_5YA10awnPKhLUTHXf7fnmmuN_QsCLInu4b4omGOCWAN",
    },
)


@pytest.mark.parametrize("vector", GOLDEN_VECTORS, ids=lambda vector: str(vector["kind"]))
def test_literal_node22_golden_vectors_seal_and_open(vector: dict[str, Any]) -> None:
    assert vector["provenance"] == (
        "Node.js v22.22.2 node:crypto; cryptography 50.0.1 cross-check"
    )
    assert bytes.fromhex(vector["master_key_hex"]) == MASTER_KEY
    provider = RecordingMasterKeyProvider()
    policy = HandoffKeyPolicy.from_canonical_json(
        '{"v1":null}',
        provider=provider,
    )
    codec = LineAccountLinkHandoffCodec.build(
        public_origin=ORIGIN,
        master_key_provider=provider,
        key_policy=policy,
        clock=utc_clock(vector["now"]),
        _test_nonce_source=lambda: bytes.fromhex(vector["nonce_hex"]),
    )

    seal = getattr(codec, f"seal_{vector['kind']}")
    open_envelope = getattr(codec, f"open_{vector['kind']}")
    sealed = seal(vector["payload"])

    assert sealed.token == vector["token"]
    assert open_envelope(vector["token"]) == vector["payload"]
    assert provider.get_key_calls == ["v1"]
    assert vector["derived_key_hex"] not in repr(codec)


def make_codec(
    *,
    now: int = 2_000_000_000,
    provider: RecordingMasterKeyProvider | None = None,
    policy_json: str = '{"v1":null}',
    enabled: bool = True,
    nonce_source: Callable[[], bytes] | None = None,
    public_origin: str = ORIGIN,
    allow_test_loopback_http: bool = False,
) -> tuple[LineAccountLinkHandoffCodec, RecordingMasterKeyProvider]:
    effective_provider = provider or RecordingMasterKeyProvider()
    policy = HandoffKeyPolicy.from_canonical_json(
        policy_json,
        provider=effective_provider,
    )
    codec = LineAccountLinkHandoffCodec.build(
        public_origin=public_origin,
        master_key_provider=effective_provider,
        key_policy=policy,
        clock=utc_clock(now),
        enabled=enabled,
        allow_test_loopback_http=allow_test_loopback_http,
        _test_nonce_source=nonce_source,
    )
    return codec, effective_provider


def valid_handoff_payload(**changes: Any) -> HandoffPayload:
    return replace(GOLDEN_VECTORS[0]["payload"], **changes)


def literal_handoff_token(plaintext: bytes, *, nonce: bytes = bytes.fromhex("303132333435363738393a3b")) -> str:
    """Craft a negative fixture with only committed vector literals, never production helpers."""
    ciphertext = AESGCM(bytes.fromhex(GOLDEN_VECTORS[0]["derived_key_hex"])).encrypt(
        nonce,
        plaintext,
        GOLDEN_VECTORS[0]["aad"].encode("utf-8"),
    )
    nonce_text = base64.urlsafe_b64encode(nonce).decode("ascii").rstrip("=")
    ciphertext_text = base64.urlsafe_b64encode(ciphertext).decode("ascii").rstrip("=")
    return f"lalh1.v1.{nonce_text}.{ciphertext_text}"


@pytest.mark.parametrize(
    "raw",
    [
        '{}',
        '{"v1":null }',
        '{"v1":null,"v1":null}',
        '{"bad.version":null,"v1":null}',
        '{"v1":false}',
        '{"v1":0}',
        '{"v1":1.0}',
        '{"v1":"1"}',
        '{"v1":253402300740}',
    ],
)
def test_key_policy_rejects_noncanonical_duplicate_or_invalid_entries(raw: str) -> None:
    provider = RecordingMasterKeyProvider()

    with pytest.raises(HandoffConfigurationError) as raised:
        HandoffKeyPolicy.from_canonical_json(raw, provider=provider)

    assert raised.value.__cause__ is None
    assert "bad.version" not in repr(raised.value)


def test_key_policy_is_bounded_and_subset_of_valid_provider_snapshot() -> None:
    keys = {f"v{index}": bytes([index]) * 32 for index in range(1, 11)}
    provider = RecordingMasterKeyProvider(current="v1", keys=keys)
    nine = json.dumps(
        {f"v{index}": None for index in range(1, 10)},
        sort_keys=True,
        separators=(",", ":"),
    )
    over_bytes = '{"v1":null}' + (" " * 1_024)

    for raw in (nine, over_bytes, '{"unknown":null,"v1":null}'):
        with pytest.raises(HandoffConfigurationError):
            HandoffKeyPolicy.from_canonical_json(raw, provider=provider)

    duplicate_snapshot = RecordingMasterKeyProvider(advertised=("v1", "v1"))
    with pytest.raises(HandoffConfigurationError):
        HandoffKeyPolicy.from_canonical_json('{"v1":null}', provider=duplicate_snapshot)


def test_environment_provider_publishes_immutable_validated_available_snapshot() -> None:
    encoded_v1 = base64.urlsafe_b64encode(bytes([1]) * 32).decode("ascii").rstrip("=")
    encoded_v2 = base64.urlsafe_b64encode(bytes([2]) * 32).decode("ascii").rstrip("=")
    provider = EnvironmentMasterKeyProvider(
        {
            "SECRETSTORE_MASTER_KEY": encoded_v2,
            "SECRETSTORE_KEY_VERSION": "v2",
            "SECRETSTORE_PREVIOUS_KEYS_JSON": json.dumps({"v1": encoded_v1}),
        }
    )

    assert provider.available_key_versions() == ("v2", "v1")
    assert isinstance(provider.available_key_versions(), tuple)

    for previous in (
        json.dumps({"bad.version": encoded_v1}),
        '{"v1":"first","v1":"second"}',
        json.dumps({"v2": encoded_v2}),
    ):
        invalid = EnvironmentMasterKeyProvider(
            {
                "SECRETSTORE_MASTER_KEY": encoded_v2,
                "SECRETSTORE_KEY_VERSION": "v2",
                "SECRETSTORE_PREVIOUS_KEYS_JSON": previous,
            }
        )
        with pytest.raises(SecretConfigurationError):
            invalid.available_key_versions()


def test_cache_build_is_complete_startup_only_and_failure_has_no_partial_codec() -> None:
    class FailingProvider(RecordingMasterKeyProvider):
        def get_key(self, key_version: str) -> bytes:
            self.get_key_calls.append(key_version)
            if key_version == "v2":
                raise RuntimeError("provider-secret-canary")
            return self.keys[key_version]

    provider = FailingProvider(
        current="v1",
        keys={"v1": MASTER_KEY, "v2": bytes([2]) * 32},
    )
    policy = HandoffKeyPolicy.from_canonical_json(
        '{"v1":null,"v2":null}',
        provider=provider,
    )

    with pytest.raises(HandoffKeyUnavailableError) as raised:
        LineAccountLinkHandoffCodec.build(
            public_origin=ORIGIN,
            master_key_provider=provider,
            key_policy=policy,
            clock=utc_clock(2_000_000_000),
        )

    assert provider.get_key_calls == ["v1", "v2"]
    assert "provider-secret-canary" not in repr(raised.value)
    assert raised.value.__cause__ is None


def test_staged_rotation_cross_opens_and_retirement_equality_skips_old_key() -> None:
    final_seal = 2_000_000_000
    keys = {"v1": MASTER_KEY, "v2": bytes(range(32, 64))}
    provider_v1 = RecordingMasterKeyProvider(current="v1", keys=keys)
    provider_v2 = RecordingMasterKeyProvider(current="v2", keys=keys)
    node_v1, _ = make_codec(
        now=final_seal,
        provider=provider_v1,
        policy_json='{"v1":null,"v2":null}',
        nonce_source=lambda: bytes.fromhex("404142434445464748494a4b"),
    )
    node_v2, _ = make_codec(
        now=final_seal,
        provider=provider_v2,
        policy_json='{"v1":null,"v2":null}',
        nonce_source=lambda: bytes.fromhex("505152535455565758595a5b"),
    )
    payload = valid_handoff_payload(
        provider_deadline=final_seal + 600,
        issued_at=final_seal + 5,
        expires_at=final_seal + 305,
    )

    old_token = node_v1.seal_handoff(payload).token
    new_token = node_v2.seal_handoff(payload).token
    assert node_v2.open_handoff(old_token) == payload
    assert node_v1.open_handoff(new_token) == payload

    grace_provider = RecordingMasterKeyProvider(current="v2", keys=keys)
    grace_node, _ = make_codec(
        now=final_seal + 304,
        provider=grace_provider,
        policy_json=f'{{"v1":{final_seal + 305},"v2":null}}',
    )
    assert grace_node.open_handoff(old_token) == payload
    assert grace_provider.get_key_calls == ["v1", "v2"]

    equality_provider = RecordingMasterKeyProvider(current="v2", keys=keys)
    equality_node, _ = make_codec(
        now=final_seal + 305,
        provider=equality_provider,
        policy_json=f'{{"v1":{final_seal + 305},"v2":null}}',
    )
    with pytest.raises(HandoffInvalidTokenError):
        equality_node.open_handoff(old_token)
    assert equality_provider.get_key_calls == ["v2"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda token: token.replace("lalh1", "lalb1", 1),
        lambda token: token.rsplit(".", 1)[0],
        lambda token: token + ".extra",
        lambda token: token.replace(".v1.", ".bad.version.", 1),
        lambda token: token.replace("AAECAwQFBgcICQoL", "AAECAwQFBgcICQoL=", 1),
        lambda token: token.replace("AAECAwQFBgcICQoL", "AAECAwQFBgcICQo+", 1),
        lambda token: token + "\N{SNOWMAN}",
    ],
)
def test_open_rejects_wrong_purpose_noncanonical_or_nonascii_grammar_before_lookup(
    mutate: Callable[[str], str],
) -> None:
    codec, provider = make_codec()
    initial_calls = list(provider.get_key_calls)
    token = str(GOLDEN_VECTORS[0]["token"])

    with pytest.raises(HandoffInvalidTokenError) as raised:
        codec.open_handoff(mutate(token))

    assert provider.get_key_calls == initial_calls
    assert raised.value.__cause__ is None
    assert token not in repr(raised.value)


@pytest.mark.parametrize(
    "plaintext",
    [
        b"not-json",
        b"\xff",
        GOLDEN_VECTORS[0]["plaintext"].replace('"purpose":"handoff",', '').encode(),
        GOLDEN_VECTORS[0]["plaintext"].replace(
            '"purpose":"handoff",',
            '"purpose":"handoff","purpose":"handoff",',
        ).encode(),
        GOLDEN_VECTORS[0]["plaintext"].replace(
            '"handoff_id":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA","binding_id"',
            '"binding_id":"11111111-1111-4111-8111-111111111111","handoff_id":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA","unused"',
        ).encode(),
        GOLDEN_VECTORS[0]["plaintext"].replace("2000000000", "true").encode(),
        GOLDEN_VECTORS[0]["plaintext"].replace("2000000000", "2000000000.0").encode(),
        GOLDEN_VECTORS[0]["plaintext"].replace("2000000000", "NaN").encode(),
        (GOLDEN_VECTORS[0]["plaintext"] + " ").encode(),
        b" " * 1_281,
    ],
)
def test_open_rejects_noncanonical_or_unbounded_authenticated_plaintext(plaintext: bytes) -> None:
    codec, _ = make_codec()

    with pytest.raises(HandoffInvalidTokenError):
        codec.open_handoff(literal_handoff_token(plaintext))


def test_disabled_codec_builds_cache_but_all_public_crypto_operations_fail_closed() -> None:
    codec, provider = make_codec(enabled=False)
    payloads = [vector["payload"] for vector in GOLDEN_VECTORS]
    tokens = [str(vector["token"]) for vector in GOLDEN_VECTORS]

    for method_name, argument in (
        ("seal_handoff", payloads[0]),
        ("open_handoff", tokens[0]),
        ("seal_browser", payloads[1]),
        ("open_browser", tokens[1]),
        ("seal_redirect", payloads[2]),
        ("open_redirect", tokens[2]),
    ):
        with pytest.raises(HandoffDisabledError):
            getattr(codec, method_name)(argument)

    assert provider.get_key_calls == ["v1"]


def test_public_methods_never_accept_a_caller_nonce() -> None:
    for method_name in (
        "seal_handoff",
        "seal_browser",
        "seal_redirect",
        "seal_handoff_v2",
        "seal_browser_v2",
        "seal_redirect_v2",
    ):
        assert "nonce" not in inspect.signature(getattr(LineAccountLinkHandoffCodec, method_name)).parameters


def test_injected_nonce_must_be_exact_and_never_reused() -> None:
    short_codec, _ = make_codec(nonce_source=lambda: b"short")
    with pytest.raises(HandoffKeyUnavailableError):
        short_codec.seal_handoff(valid_handoff_payload())

    repeated = bytes.fromhex("606162636465666768696a6b")
    reuse_codec, _ = make_codec(nonce_source=lambda: repeated)
    reuse_codec.seal_handoff(valid_handoff_payload())
    with pytest.raises(HandoffKeyUnavailableError):
        reuse_codec.seal_handoff(valid_handoff_payload())


def test_default_randomness_produces_distinct_tokens_for_identical_plaintext() -> None:
    codec, _ = make_codec()
    first = codec.seal_handoff(valid_handoff_payload()).token
    second = codec.seal_handoff(valid_handoff_payload()).token

    assert first != second


def test_sensitive_values_and_raw_crypto_errors_are_absent_from_repr_error_and_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    vector = GOLDEN_VECTORS[0]
    payload = vector["payload"]
    codec, _ = make_codec()
    sealed = codec.seal_handoff(payload)
    tampered = sealed.token[:-1] + ("A" if sealed.token[-1] != "A" else "B")

    with pytest.raises(HandoffInvalidTokenError) as raised:
        codec.open_handoff(tampered)

    for secret in (payload.handoff_id, payload.link_token, sealed.token, tampered):
        assert secret not in repr(payload)
        assert secret not in repr(sealed)
        assert secret not in repr(codec)
        assert secret not in repr(raised.value)
        assert secret not in caplog.text
    assert raised.value.__cause__ is None


def test_complete_outbound_uri_and_fixed_line_location_are_bounded_and_canonical() -> None:
    codec, _ = make_codec(
        nonce_source=lambda: bytes.fromhex("707172737475767778797a7b"),
    )
    sealed = codec.seal_handoff(valid_handoff_payload())
    uri = codec.build_outbound_uri(sealed.token)

    assert uri == f"{ORIGIN}/line/account-link#handoff={sealed.token}"
    assert len(uri) <= 1_000
    assert len(sealed.token.encode("ascii")) <= 2_048 < 4_096

    location = build_line_account_link_location("line?token&value", "N" * 43)
    assert location == (
        "https://access.line.me/dialog/bot/accountLink?"
        "linkToken=line%3Ftoken%26value&nonce=" + ("N" * 43)
    )
    assert len(location.encode("ascii")) <= 2_048

    long_payload = valid_handoff_payload(link_token="!" * 512)
    long_codec, _ = make_codec(
        nonce_source=lambda: bytes.fromhex("808182838485868788898a8b"),
    )
    long_token = long_codec.seal_handoff(long_payload).token
    with pytest.raises(HandoffInvalidTokenError):
        long_codec.build_outbound_uri(long_token)


@pytest.mark.parametrize(
    "origin",
    [
        "HTTPS://ai-box.example",
        "https://AI-box.example",
        "https://ai-box.example/",
        "https://ai-box.example:443",
        "http://ai-box.example",
        "https://user@ai-box.example",
        "https://*.ai-box.example",
        "https://ai-box.example.",
        "https://ai-box.example?x=1",
        "https://\N{SNOWMAN}.example",
        "https://xn--a.example",
    ],
)
def test_codec_rejects_noncanonical_public_origin(origin: str) -> None:
    with pytest.raises(HandoffConfigurationError):
        make_codec(public_origin=origin)


def test_test_profile_allows_only_exact_loopback_http_origin() -> None:
    for origin in (
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://[::1]:5173",
    ):
        codec, _ = make_codec(
            public_origin=origin,
            allow_test_loopback_http=True,
        )
        assert origin not in repr(codec)

    for origin in ("http://dev.example:5173", "http://127.0.0.2:5173"):
        with pytest.raises(HandoffConfigurationError):
            make_codec(
                public_origin=origin,
                allow_test_loopback_http=True,
            )


@pytest.mark.parametrize(
    "changes",
    [
        {"handoff_id": "short"},
        {"binding_id": "11111111-1111-4111-8111-11111111111A"},
        {"binding_id": "not-a-uuid"},
        {"audience": "https://other.example"},
        {"link_token": ""},
        {"link_token": "x" * 513},
        {"link_token": "contains space"},
        {"link_token": "contains\ncontrol"},
        {"link_token": "非ascii"},
        {"provider_deadline": True},
        {"issued_at": 2_000_000_000.0},
        {"expires_at": 253_402_300_740},
        {"expires_at": 2_000_000_000},
        {"expires_at": 2_000_000_301},
        {"provider_deadline": 2_000_000_329},
    ],
)
def test_handoff_seal_rejects_invalid_shape_or_deadline(changes: dict[str, Any]) -> None:
    codec, _ = make_codec()

    with pytest.raises(HandoffInvalidTokenError):
        codec.seal_handoff(valid_handoff_payload(**changes))


def test_handoff_provider_delivery_boundary_and_max_link_token_are_accepted() -> None:
    codec, _ = make_codec(
        nonce_source=SequenceNonceSource(
            bytes.fromhex("909192939495969798999a9b"),
            bytes.fromhex("a0a1a2a3a4a5a6a7a8a9aaab"),
        )
    )
    boundary = valid_handoff_payload(
        link_token="x" * 512,
        provider_deadline=2_000_000_330,
    )

    sealed = codec.seal_handoff(boundary)
    assert codec.open_handoff(sealed.token) == boundary
    assert len(sealed.token.encode("ascii")) <= 2_048


def test_five_second_issuance_skew_is_inclusive_but_expiry_has_no_grace() -> None:
    clock = MutableClock(2_000_000_000)
    provider = RecordingMasterKeyProvider()
    policy = HandoffKeyPolicy.from_canonical_json('{"v1":null}', provider=provider)
    codec = LineAccountLinkHandoffCodec.build(
        public_origin=ORIGIN,
        master_key_provider=provider,
        key_policy=policy,
        clock=clock,
        _test_nonce_source=lambda: bytes.fromhex("b0b1b2b3b4b5b6b7b8b9babb"),
    )
    payload = valid_handoff_payload(
        issued_at=2_000_000_005,
        expires_at=2_000_000_305,
        provider_deadline=2_000_000_600,
    )
    token = codec.seal_handoff(payload).token
    assert codec.open_handoff(token) == payload

    future_plaintext = GOLDEN_VECTORS[0]["plaintext"].replace(
        '"issued_at":2000000000,"expires_at":2000000300',
        '"issued_at":2000000006,"expires_at":2000000300',
    ).encode()
    with pytest.raises(HandoffInvalidTokenError):
        codec.open_handoff(literal_handoff_token(future_plaintext))

    clock.epoch = payload.expires_at
    with pytest.raises(HandoffInvalidTokenError):
        codec.open_handoff(token)


@pytest.mark.parametrize(
    "payload",
    [
        replace(GOLDEN_VECTORS[1]["payload"], flow_id="short"),
        replace(GOLDEN_VECTORS[1]["payload"], audience="https://other.example"),
        replace(GOLDEN_VECTORS[2]["payload"], link_session_id="not-a-uuid"),
        replace(GOLDEN_VECTORS[2]["payload"], handoff_digest="D" * 64),
        replace(GOLDEN_VECTORS[2]["payload"], flow_id="short"),
        replace(GOLDEN_VECTORS[2]["payload"], nonce="short"),
        replace(GOLDEN_VECTORS[2]["payload"], expires_at=2_000_000_161),
        replace(GOLDEN_VECTORS[2]["payload"], expires_at=2_000_000_114),
    ],
)
def test_browser_and_redirect_seals_reject_invalid_shape_or_window(payload: object) -> None:
    codec, _ = make_codec(now=2_000_000_100)
    method = codec.seal_browser if isinstance(payload, BrowserHandoffPayload) else codec.seal_redirect

    with pytest.raises(HandoffInvalidTokenError):
        method(payload)  # type: ignore[arg-type]


def test_redirect_fifteen_second_window_is_inclusive() -> None:
    now = 2_000_000_100
    codec, _ = make_codec(
        now=now,
        nonce_source=lambda: bytes.fromhex("c0c1c2c3c4c5c6c7c8c9cacb"),
    )
    payload = replace(
        GOLDEN_VECTORS[2]["payload"],
        issued_at=now,
        expires_at=now + 15,
    )

    token = codec.seal_redirect(payload).token
    assert codec.open_redirect(token) == payload


def test_authenticated_redirect_expiry_preserves_only_nonsensitive_flow_identity() -> None:
    clock = MutableClock(2_000_000_100)
    provider = RecordingMasterKeyProvider()
    policy = HandoffKeyPolicy.from_canonical_json('{"v1":null}', provider=provider)
    codec = LineAccountLinkHandoffCodec.build(
        public_origin=ORIGIN,
        master_key_provider=provider,
        key_policy=policy,
        clock=clock,
        _test_nonce_source=lambda: bytes.fromhex("c0c1c2c3c4c5c6c7c8c9cacb"),
    )
    payload = GOLDEN_VECTORS[2]["payload"]
    token = codec.seal_redirect(payload).token
    clock.epoch = payload.expires_at

    with pytest.raises(HandoffExpiredTokenError) as raised:
        codec.open_redirect(token)

    assert raised.value.flow_id == payload.flow_id
    assert payload.link_token not in repr(raised.value)
    assert payload.nonce not in repr(raised.value)
    assert token not in repr(raised.value)


def test_cross_deployment_origin_aad_and_audience_prevent_replay() -> None:
    source, _ = make_codec(
        nonce_source=lambda: bytes.fromhex("d0d1d2d3d4d5d6d7d8d9dadb"),
    )
    target, _ = make_codec(public_origin="https://other.example")
    token = source.seal_handoff(valid_handoff_payload()).token

    with pytest.raises(HandoffInvalidTokenError):
        target.open_handoff(token)


def test_valid_unknown_and_runtime_retired_versions_never_trigger_provider_lookup() -> None:
    final_seal = 2_000_000_000
    keys = {"v1": MASTER_KEY, "v2": bytes(range(32, 64))}
    old_provider = RecordingMasterKeyProvider(current="v1", keys=keys)
    old_node, _ = make_codec(
        now=final_seal,
        provider=old_provider,
        policy_json='{"v1":null,"v2":null}',
        nonce_source=lambda: bytes.fromhex("e0e1e2e3e4e5e6e7e8e9eaeb"),
    )
    payload = valid_handoff_payload(
        issued_at=final_seal + 5,
        expires_at=final_seal + 305,
        provider_deadline=final_seal + 600,
    )
    token = old_node.seal_handoff(payload).token

    clock = MutableClock(final_seal + 304)
    reader_provider = RecordingMasterKeyProvider(current="v2", keys=keys)
    policy = HandoffKeyPolicy.from_canonical_json(
        f'{{"v1":{final_seal + 305},"v2":null}}',
        provider=reader_provider,
    )
    reader = LineAccountLinkHandoffCodec.build(
        public_origin=ORIGIN,
        master_key_provider=reader_provider,
        key_policy=policy,
        clock=clock,
    )
    startup_calls = list(reader_provider.get_key_calls)

    unknown = token.replace(".v1.", ".v9.", 1)
    with pytest.raises(HandoffInvalidTokenError):
        reader.open_handoff(unknown)
    clock.epoch = final_seal + 305
    with pytest.raises(HandoffInvalidTokenError):
        reader.open_handoff(token)
    assert reader_provider.get_key_calls == startup_calls


def test_compromised_version_replacement_does_not_retain_old_opener() -> None:
    old_codec, _ = make_codec(
        nonce_source=lambda: bytes.fromhex("f0f1f2f3f4f5f6f7f8f9fafb"),
    )
    old_token = old_codec.seal_handoff(valid_handoff_payload()).token
    replacement_provider = RecordingMasterKeyProvider(
        current="v2",
        keys={"v2": bytes(range(32, 64))},
    )
    replacement, _ = make_codec(
        provider=replacement_provider,
        policy_json='{"v2":null}',
    )

    with pytest.raises(HandoffInvalidTokenError):
        replacement.open_handoff(old_token)
    assert replacement_provider.get_key_calls == ["v2"]


def test_token_and_ciphertext_bounds_tampering_and_truncation_fail_uniformly() -> None:
    codec, _ = make_codec()
    valid = str(GOLDEN_VECTORS[0]["token"])
    nonce_text = valid.split(".")[2]
    oversized_ciphertext = base64.urlsafe_b64encode(b"x" * 1_297).decode("ascii").rstrip("=")
    cases = [
        f"lalh1.v1.{nonce_text}.{oversized_ciphertext}",
        valid[:-1],
        valid[:-1] + ("A" if valid[-1] != "A" else "B"),
        "lalh1.v1.AB.AA",
        "x" * 2_049,
    ]

    for token in cases:
        with pytest.raises(HandoffInvalidTokenError) as raised:
            codec.open_handoff(token)
        assert repr(raised.value) == f"HandoffInvalidTokenError('{_expected_invalid_message()}')"
        assert raised.value.__cause__ is None


def _expected_invalid_message() -> str:
    return "LINE account-link handoff is invalid"


@pytest.mark.parametrize(
    ("link_token", "nonce"),
    [
        ("", "N" * 43),
        ("x" * 513, "N" * 43),
        ("line\r\ntoken", "N" * 43),
        ("valid", "short"),
        ("valid", "N" * 42 + "!"),
    ],
)
def test_fixed_line_location_rejects_unbounded_or_control_values(
    link_token: str,
    nonce: str,
) -> None:
    with pytest.raises(HandoffInvalidTokenError):
        build_line_account_link_location(link_token, nonce)


def test_result_dataclasses_are_immutable_and_hide_every_sensitive_field() -> None:
    browser = GOLDEN_VECTORS[1]["payload"]
    redirect = GOLDEN_VECTORS[2]["payload"]

    for payload, secrets_to_hide in (
        (browser, (browser.handoff_id, browser.link_token)),
        (
            redirect,
            (redirect.handoff_digest, redirect.link_token, redirect.nonce),
        ),
    ):
        for secret in secrets_to_hide:
            assert secret not in repr(payload)
        with pytest.raises(FrozenInstanceError):
            payload.expires_at = 0  # type: ignore[misc]


def test_clock_must_be_aware_at_build_and_remains_fail_closed_after_build() -> None:
    provider = RecordingMasterKeyProvider()
    policy = HandoffKeyPolicy.from_canonical_json('{"v1":null}', provider=provider)
    with pytest.raises(HandoffConfigurationError):
        LineAccountLinkHandoffCodec.build(
            public_origin=ORIGIN,
            master_key_provider=provider,
            key_policy=policy,
            clock=lambda: datetime(2033, 5, 18),
        )

    calls = 0

    def changing_clock() -> datetime:
        nonlocal calls
        calls += 1
        if calls == 1:
            return datetime.fromtimestamp(2_000_000_000, tz=timezone.utc)
        return datetime(2033, 5, 18)

    codec = LineAccountLinkHandoffCodec.build(
        public_origin=ORIGIN,
        master_key_provider=provider,
        key_policy=policy,
        clock=changing_clock,
    )
    with pytest.raises(HandoffKeyUnavailableError) as raised:
        codec.open_handoff(str(GOLDEN_VECTORS[0]["token"]))
    assert raised.value.__cause__ is None


def test_unexpected_crypto_backend_failure_is_503_class_and_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    codec, _ = make_codec()

    def fail_decrypt(*_: object, **__: object) -> bytes:
        raise RuntimeError("crypto-backend-secret-canary")

    monkeypatch.setattr(AESGCM, "decrypt", fail_decrypt)
    with pytest.raises(HandoffKeyUnavailableError) as raised:
        codec.open_handoff(str(GOLDEN_VECTORS[0]["token"]))

    assert "crypto-backend-secret-canary" not in repr(raised.value)
    assert raised.value.__cause__ is None


def test_outbound_uri_builder_authenticates_capsule_before_exposing_it() -> None:
    codec, _ = make_codec()
    valid = str(GOLDEN_VECTORS[0]["token"])

    for untrusted in (
        valid.replace(".v1.", ".v9.", 1),
        valid[:-1] + ("A" if valid[-1] != "A" else "B"),
    ):
        with pytest.raises(HandoffInvalidTokenError):
            codec.build_outbound_uri(untrusted)


def test_startup_provider_or_clock_failure_is_bounded_and_has_no_partial_codec() -> None:
    class FailingCurrentProvider(RecordingMasterKeyProvider):
        fail_current = False

        def current_key_version(self) -> str:
            if self.fail_current:
                raise RuntimeError("current-version-secret-canary")
            return super().current_key_version()

    provider = FailingCurrentProvider()
    policy = HandoffKeyPolicy.from_canonical_json('{"v1":null}', provider=provider)
    provider.fail_current = True

    with pytest.raises(HandoffKeyUnavailableError) as provider_failure:
        LineAccountLinkHandoffCodec.build(
            public_origin=ORIGIN,
            master_key_provider=provider,
            key_policy=policy,
            clock=utc_clock(2_000_000_000),
        )
    assert "current-version-secret-canary" not in repr(provider_failure.value)
    assert provider_failure.value.__cause__ is None

    healthy = RecordingMasterKeyProvider()
    healthy_policy = HandoffKeyPolicy.from_canonical_json('{"v1":null}', provider=healthy)

    def failing_clock() -> datetime:
        raise RuntimeError("clock-secret-canary")

    with pytest.raises(HandoffKeyUnavailableError) as clock_failure:
        LineAccountLinkHandoffCodec.build(
            public_origin=ORIGIN,
            master_key_provider=healthy,
            key_policy=healthy_policy,
            clock=failing_clock,
        )
    assert "clock-secret-canary" not in repr(clock_failure.value)
    assert clock_failure.value.__cause__ is None


# Literal ciphertexts generated independently with Node.js v26.8.1 node:crypto,
# then byte-for-byte cross-checked with Python 3.12.13 / cryptography 50.0.1.
V2_GOLDEN_VECTORS: tuple[dict[str, Any], ...] = (
    {
        "kind": "handoff",
        "nonce_hex": "000102030405060708090a0b",
        "derived_key_hex": "17f9293c6e6ff1025813a4603548d8c5e9f0c6ada9368d08c2acc735820e11ff",
        "plaintext": '{"purpose":"handoff_v2","tenant_id":"11111111-1111-4111-8111-111111111111","binding_id":"22222222-2222-4222-8222-222222222222","intent_id":"33333333-3333-4333-8333-333333333333","recovery_generation":7,"issuer":"line:provider:LINE_MESSAGING_API","handoff_id":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA","line_user_id":"U0123456789abcdef0123456789abcdef","issued_at":"2030-01-01T00:00:00.000000Z","expires_at":"2030-01-01T01:00:15.000000Z"}',
        "token": "lalh2.v1.AAECAwQFBgcICQoL.JHcf2h9IChSS2ZfYgPnd9zxFYGCVxv5k9JUafrburgsqvUi9YZuKLjH9EeX2l7KSg3ChzZbPPNQDigAELu0MdPkC4gtAYC8S7RzG3-YgwmQONRvBC_CQGOjYQwveR8aCZ6dXLQJSrDwiyCQtYCFN-OuKvHbrz03waZXWvAdZZYpgURtpLBBqVuwDoGBKjL9scBlor44ATWHUP-PDetBv5orWPoSUZIzmsAYkmsFKaUO9r_ql13HsYYtg5MvFFPZiQyRB2qES5koGrdesGTr9tFiD1zeJP3fg55mQWoUs4oDwa9FLBPidJBs0O1c4eJyw3Se04akT-pI1O_gUYfddTSdZzCiMaiYuzbxrqXb09LI3qAsJn1CFVd7Dtj4re_dyQMsPAwNjuC2bKYdWM5Z9xGu1Lc8Luo9z3m3HJHy6juxIl4EOv5fFBI9oVGOdEO_LsoaMP12vI9WZ73HAp3m_P1j7nL4mnObiGkVsCJKg20kMbAY8ZFqpnXG-B_b13r1scblj7mcFpnrYsTjkwO10AHH32ByCTQMPlqybhyxH1i4tUIv_xNPLncp79Rf_m3_FeDXHZA4uDNjBJ5ayNxIGPhWVf1XozUgbpg",
    },
    {
        "kind": "browser",
        "nonce_hex": "101112131415161718191a1b",
        "derived_key_hex": "ac61a0929818a87eff3c1dfe5ff24c2408790f3f6c5dad914abb607efaa2fdc8",
        "plaintext": '{"purpose":"browser_v2","tenant_id":"11111111-1111-4111-8111-111111111111","binding_id":"22222222-2222-4222-8222-222222222222","intent_id":"33333333-3333-4333-8333-333333333333","recovery_generation":7,"issuer":"line:provider:LINE_MESSAGING_API","handoff_id":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA","line_user_id":"U0123456789abcdef0123456789abcdef","flow_id":"MDAwMDAwMDAwMDAwMDAwMA","target_user_id":null,"target_membership_id":null,"created_at":"2030-01-01T00:00:00.000000Z","ready_at":"2030-01-01T00:00:15.000000Z","human_expires_at":"2030-01-01T01:00:15.000000Z","issued_at":"2030-01-01T00:00:15.000000Z","expires_at":"2030-01-01T02:11:33.000000Z"}',
        "token": "lalb2.v1.EBESExQVFhcYGRob.gn8Bc-d-_eiA91mtQBBvoMh8c1IlnRhQgF73pbnJKShlUCqUkS2OET0dFbjhMkSRDql8eoKwhe2l_TYlLcRz9N16VCHT06SPgBEOosNIcBmsJlQ-AkkGx0NnnWWVjARX2WCAFfMRvYeDAzNrpB1AfZ_BR71GJAjyid0gjpJUtc8kbVImrFvHFUx0P_U4JsDos-Wm53PYSlJWPfYIYKdfBSyt99PRjHwXNm4Fhg8EHJuS6uwaJ33JbtUXYWHHi2ANqZA4JgodLaUSg3LdZguKSR5IpmtUqhN3B5dpYLlADgZpxDJnJyj_hKIEURkqlJph8kJgmUNQjw9sgCv2fmgVTJZKqQfwdV1jnUbVrFWuR1YDbNKstIGMtB4BxKxxYGopCy1KLj3TxfvaD9MoE9CjPk0ox-UX6Gho3cv_gz9eaNzHRXnEIxUHTdkwOSFBD-peaRz-x4R1ma2Wza0uVmQ6XfbRC8fp2S0ref5Q9tpv71cIGINsolmBvyoXD-TIYAFJxZBIbiuOT51YJG0R9JDcO0fikg5kK5usIdfQz2a5q_eUmrsl0mD8ij_kvymGSkTfYaUCLoW213UPvcGVaslQGki8JUotix8doD_EOh_WXC4WIfMNRyhDCNt7XBUgZ-BsSqsixbzNKnDQygz3Oz16Up0-Ij9sB149yDIfPdcxZvYO_QFEI7FsmsXUi0EGjhmMAlrLbQwarrtDAM5Ysn-ArvLNZV4CfEugDZwBE3_gjGbiNHx0QJPDv4th6OcTo7nCSr41OlrgZ5vQo-Ypq_QVM2ZHgBceLym0L5E0pgzyZLrjjoFG1EqP13CV8FiVLVUwShe_JAT_EvwBdI74zcA6x6aFmKh1Utdu9ft6Tj3TWkgNhJ6_OwBjqp8ayxHynmQo82-S",
    },
    {
        "kind": "browser",
        "nonce_hex": "303132333435363738393a3b",
        "derived_key_hex": "ac61a0929818a87eff3c1dfe5ff24c2408790f3f6c5dad914abb607efaa2fdc8",
        "plaintext": '{"purpose":"browser_v2","tenant_id":"11111111-1111-4111-8111-111111111111","binding_id":"22222222-2222-4222-8222-222222222222","intent_id":"33333333-3333-4333-8333-333333333333","recovery_generation":7,"issuer":"line:provider:LINE_MESSAGING_API","handoff_id":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA","line_user_id":"U0123456789abcdef0123456789abcdef","flow_id":"MDAwMDAwMDAwMDAwMDAwMA","target_user_id":"44444444-4444-4444-8444-444444444444","target_membership_id":"55555555-5555-4555-8555-555555555555","created_at":"2030-01-01T00:00:00.000000Z","ready_at":"2030-01-01T00:00:15.000000Z","human_expires_at":"2030-01-01T01:00:15.000000Z","issued_at":"2030-01-01T00:00:15.000000Z","expires_at":"2030-01-01T02:11:33.000000Z"}',
        "token": "lalb2.v1.MDEyMzQ1Njc4OTo7.64HwxHkiMT7WyK0me_aTDLk8bsVSVjqBiDfecL6fWelmg6PiPJfR8xcMjgOQYutzmE8PTyySh5tNzmOkp_gf_HmiUCI9f8kpJgmXP-QBrBiXrv5k4R-YkVxrd1zET2jdZ98N6VndIYcIp36LP14vUL_Xl66xOwe8VDl4JaAGHNRSKKFGh73YxDx8xx3smZb5QJVXqkhKt-xBLfGsQ0Fizvm_HoFyvOq0lkXR0MnTPiCbv-svmunVzb2n_F612a0DIoB1OYpotrkvcp-tcDmsTQRdHL1Te8XatHRtaB9732jVsQ_JsgIyubvwrvKMj6kwcyeiN113C5rJWNGCNx603MPH_o3HRCZze0-qCKaIDhHAh_lLtKh8a7kTrerbf4hoD_5-l2WB2SMO60YWQcayE2gHzM1oKAgYDRwvCNU02VS1_LyOWvBZBLMNGa36i5xIWKzAbACYhvz8lE6BdsiDTly_CaIiRbfbVbRiwv47L0Vv0U81-89ocqUgMutkKmwNiqo237u1RlthYQ1WzTzWwhi0h8oF5g4hzckJywCfYiVjgjIu4O_BF8X6bdvhjq3GREuSOF9J_j9e_nUWbQ1S7Nf3v0RA3fm2_Wsa_JQxvanD1_fc9v4NZEjm1-MNu6bVY2KvRZ1QviHflb9nQCz7AMeX0Fr6toWkU78sDccxqltMjvGtm-F8njd8tDML8sw-Zd-oZka-ipdTi7H3KvSLmOPFaiWmYZnpr3gRBKmrVQ1pYVZ2X6Xm78awk7VtMZDTb77eKwcp2BfWXqymE5b7hXg0BYjSrj9mBCNQLLVnPwNLOPmBR9SIsZKhugzdOmGG7_92NXO6G5L2ktjCE3kLah9KkqWmxlKLDo2JmzEoKh2hCV0ClajL0W5rKaoyPfGIiV47MDhmZrWGSyKUJO1DSjBNBVOgpsUgs2Ufxg6wg9U9HCFEysr_3um0JIyjxPB9hAlV2iSeJ0nz3xX3Udbl4dh-gCF0JvI",
    },
    {
        "kind": "redirect",
        "nonce_hex": "202122232425262728292a2b",
        "derived_key_hex": "701ceaf9905fcb8126742fb18f5f84bd85fe1710262aca22a1d2512e15130b3d",
        "plaintext": '{"purpose":"redirect_v2","tenant_id":"11111111-1111-4111-8111-111111111111","binding_id":"22222222-2222-4222-8222-222222222222","intent_id":"33333333-3333-4333-8333-333333333333","recovery_generation":7,"issuer":"line:provider:LINE_MESSAGING_API","target_user_id":"44444444-4444-4444-8444-444444444444","target_membership_id":"55555555-5555-4555-8555-555555555555","attempt_id":"66666666-6666-4666-8666-666666666666","link_session_id":"77777777-7777-4777-8777-777777777777","handoff_digest":"0f007385b6f9d4b7eeb2748605afe1a984a0a3bfa3f014d09e2a784ce9e5cd1a","subject_commitment":"d67756a2014f6fafcc1bee13d3961cd1695ec799d91935d4876210bd1c2c9d44","flow_id":"MDAwMDAwMDAwMDAwMDAwMA","link_token":"line-link-token-v2","nonce":"ICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICA","created_at":"2030-01-01T00:00:00.000000Z","reservation_at":"2030-01-01T00:10:00.000000Z","provider_request_started_at":"2030-01-01T00:10:04.000000Z","provider_response_received_at":"2030-01-01T00:10:07.000000Z","provider_admission_deadline":"2030-01-01T00:19:29.000000Z","session_expires_at":"2030-01-01T00:21:07.000000Z","issued_at":"2030-01-01T00:10:08.000000Z","expires_at":"2030-01-01T00:11:08.000000Z"}',
        "token": "lalr2.v1.ICEiIyQlJicoKSor.DriNXNdEqKFoaYj4kWn7S_jZ9zVBLGEpcnjeOCX6H4QjA51cb0ErkGei6oRqpDdUp__P7NG5VNJlK-SZMHn5ePshPUxT2yMVXyWR01DTEni8rUDX_o1lQq6gi27VDa_OYsc0_s-nd9V2GL444q-0fivzwYfJ0MOn9lAR_ac_QP-HCCunjbYNgsJJwjXLKi8zpJLEJbffH07ZYY4dbGuHVJVlpVdKICB3u7fmdwOaGfQUU7gTbXVgmBs5ZmaVdpycT8ljQi9S6zAbCMUosXfNXoz3p-JBnwkW-I7wtGnjJK8HqK2MXkm7YfZcb44oP1cmwm15Im6oWz0OSa9AXSqHmLeSoltYQCUPlq1ExDqcUjiwy3RGDYJIuBKE4AGaFLVFPFmItaga2J_aMQxHt0UxYpYYnD6PkjYy5cl2iVTE35IbfwO8d6dNBJSSf3GgsvYl4NVCuJf3W0u7FHMwSI93GKaM7bGVTDyz0_iifF685Zwm_107vQ0Ie4hB1qgUvZhaXeQC0MOsu7Zz7xGkPofW7yNyHk-RSBZPE8ECvnKldeO1Os-HE9zIXFoMS7MQn8__Z7iJL0OSbpG_yCH8LbOpQUx0hsLiHjXeGWVHe_vfYA_bxjOJtbguUnNU1PBAOupFRaXIGPBLR0W6HsOHnMhtKRSBHiFrmutPyNJSalgzklwzlPWFu3RkRZGmLlCBgW1Zjytsc93NYSQEh_P6N7k5mdxkrK2qjcdP8vV92zTYiDHdF_pqkRmzr2HFPO8aX1yRmm6Ubi1yPBz3NlaX5ur7J2X4-iTrIbmlTaYu0NXeSTety_BhChbdvJm4zqhcdJdQW7sPJv-A1D_TY6OWj3By_HhnT-ZHGdNKzcK0QXXvMdp_k1lO4iFd80SPxYDG1vmoQ_ExEenyL0FU3WW4WCxa8IOWHkfDqfDBLj0AHnTeVrlwNPGGunQ0_Slp-gjHS-_bloMKsQWK09GDeBIqQQ46ByLep2LX8YRl0KER034OqIcDz5m6UCtSX2WHo9U--hFWpB32sMzp6BxK3E45KLIjzecwlIdkJe8MJn7dEvp36ftfSZoc8txzD7xSm9y95ye7tMoy8_MNupowMvHVpUS8lhpHYv08c8oM_vYzBYFo1ZjrYcT7EyoTGWXGrXC8Yw1JeeCeLv6YDojbDOf8hqpvissZPd-2Uq2ptUJu1YHWBvRbkgfGlOt17t1gzdEeZti1xqonV-qV9Y6HoZZUUryyMnZXEpzyqixvAANilCU4Ii1e6kjGCvLzjlcu22rxuqFU8qs88nOPE508WqzEcXSTI1_-3Nj-r9iXqa6ZbF6DYfivE--ajNBHsKgmDP6BubUAzGCvVJfRuvaFV3V5C_SQIZX83HBEOHys_rSplqYHQOh7qukjgjtHmgsFP-bFk_QPI3aoZIqkOspGyxiz67angDm41COARSHd_XwQ3MZVQPwUHDWlx6vkclhkeD8bxaFUxjaYmri8aOZgXyfya2WB7dvRKQfiwDjApXMve6jj-_9BtSdiT34MdcPZl8uSESphA-yLqzhUed90gD7yO-dZ9Ga37Zv3JbjcaYqpIrZ7qgM1Kg0mwZZP5i4",
    },
)


def _dt(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


def _v2_payload(vector: dict[str, Any]) -> object:
    values = json.loads(vector["plaintext"])
    values.pop("purpose")
    payload_type = {
        "handoff": HandoffV2Payload,
        "browser": BrowserHandoffV2Payload,
        "redirect": RedirectTicketV2Payload,
    }[vector["kind"]]
    return payload_type(**values)


def _v2_codec(
    *,
    now: str,
    nonce_source: Callable[[], bytes] | None = None,
    origin: str = ORIGIN,
    generation: int = 7,
) -> LineAccountLinkHandoffCodec:
    provider = RecordingMasterKeyProvider()
    policy = HandoffKeyPolicy.from_canonical_json('{"v1":null}', provider=provider)
    return LineAccountLinkHandoffCodec.build(
        public_origin=origin,
        master_key_provider=provider,
        key_policy=policy,
        clock=lambda: _dt(now),
        v2_recovery_generation=generation,
        v2_key_version="v1",
        _test_nonce_source=nonce_source,
    )


@pytest.mark.parametrize("vector", V2_GOLDEN_VECTORS)
def test_v2_literal_cross_language_golden_vectors(vector: dict[str, Any]) -> None:
    payload = _v2_payload(vector)
    now = payload.issued_at
    codec = _v2_codec(
        now=now,
        nonce_source=lambda: bytes.fromhex(vector["nonce_hex"]),
    )

    sealed = getattr(codec, f"seal_{vector['kind']}_v2")(payload)

    assert type(sealed) is V2SealedEnvelope
    assert sealed.token == vector["token"]
    assert sealed.expires_at == payload.expires_at
    assert getattr(codec, f"open_{vector['kind']}_v2")(sealed.token) == payload
    assert vector["derived_key_hex"] not in repr(codec)


def test_v1_golden_vectors_remain_byte_for_byte_unchanged() -> None:
    material = "\n".join(str(vector["token"]) for vector in GOLDEN_VECTORS).encode("ascii")
    assert hashlib.sha256(material).hexdigest() == (
        "ffb5948e45fd415bfd9c2321878b9ae35e21dc5985d7f5f8087f833417a77505"
    )


def test_v2_build_parameters_are_paired_and_v1_default_has_no_v2_authority() -> None:
    provider = RecordingMasterKeyProvider()
    policy = HandoffKeyPolicy.from_canonical_json('{"v1":null}', provider=provider)
    for overrides in ({"v2_recovery_generation": 7}, {"v2_key_version": "v1"}):
        with pytest.raises(HandoffConfigurationError):
            LineAccountLinkHandoffCodec.build(
                public_origin=ORIGIN,
                master_key_provider=provider,
                key_policy=policy,
                **overrides,
            )
    v1_only, _ = make_codec()
    with pytest.raises(HandoffDisabledError):
        v1_only.open_handoff_v2(V2_GOLDEN_VECTORS[0]["token"])


def test_v2_subject_commitment_uses_pinned_generation_scope_and_hides_subject() -> None:
    codec = _v2_codec(now="2030-01-01T00:00:00.000000Z")
    result = codec.subject_commitment_v2(
        tenant_id=TENANT_ID_V2,
        binding_id=BINDING_ID_V2,
        issuer=ISSUER_V2,
        line_user_id=LINE_USER_ID_V2,
    )
    assert result == SUBJECT_COMMITMENT_V2
    assert LINE_USER_ID_V2 not in repr(codec)


def _literal_v2_token(vector: dict[str, Any], plaintext: bytes, *, nonce_hex: str) -> str:
    prefix = {"handoff": "lalh2", "browser": "lalb2", "redirect": "lalr2"}[vector["kind"]]
    nonce = bytes.fromhex(nonce_hex)
    aad = json.dumps(
        ["AIBox.LineAccountLink.Envelope.v2", prefix, "v1", ORIGIN, 7],
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode()
    ciphertext = AESGCM(bytes.fromhex(vector["derived_key_hex"])).encrypt(nonce, plaintext, aad)
    encode = lambda value: base64.urlsafe_b64encode(value).decode().rstrip("=")
    return f"{prefix}.v1.{encode(nonce)}.{encode(ciphertext)}"


@pytest.mark.parametrize(
    "mutation",
    [
        lambda text: text.replace('{"purpose":"handoff_v2","tenant_id"', '{"tenant_id":"11111111-1111-4111-8111-111111111111","purpose":"handoff_v2","discard"', 1),
        lambda text: text.replace('"recovery_generation":7', '"recovery_generation":true'),
        lambda text: text.replace('"issued_at":"2030-01-01T00:00:00.000000Z"', '"issued_at":"2030-01-01T00:00:00Z"'),
        lambda text: text.replace('"tenant_id":"11111111-1111-4111-8111-111111111111"', '"tenant_id":"11111111-1111-4111-8111-11111111111A"'),
        lambda text: text.replace('"issuer":"line:provider:LINE_MESSAGING_API"', '"issuer":"line:provider:bad%2fissuer"'),
    ],
)
def test_v2_authenticated_noncanonical_type_context_and_time_fail_closed(
    mutation: Callable[[str], str],
) -> None:
    vector = V2_GOLDEN_VECTORS[0]
    token = _literal_v2_token(
        vector,
        mutation(vector["plaintext"]).encode(),
        nonce_hex="404142434445464748494a4b",
    )
    codec = _v2_codec(now="2030-01-01T00:00:00.000000Z")
    with pytest.raises(HandoffInvalidTokenError) as raised:
        codec.open_handoff_v2(token)
    assert raised.value.__cause__ is None


def test_v1_v2_cross_prefix_purpose_origin_and_generation_never_fallback() -> None:
    codec = _v2_codec(now="2030-01-01T00:00:00.000000Z")
    with pytest.raises(HandoffInvalidTokenError):
        codec.open_handoff_v2(GOLDEN_VECTORS[0]["token"])
    with pytest.raises(HandoffInvalidTokenError):
        codec.open_browser_v2(V2_GOLDEN_VECTORS[0]["token"])
    with pytest.raises(HandoffInvalidTokenError):
        _v2_codec(now="2030-01-01T00:00:00.000000Z", origin="https://other.example").open_handoff_v2(V2_GOLDEN_VECTORS[0]["token"])
    with pytest.raises(HandoffInvalidTokenError):
        _v2_codec(now="2030-01-01T00:00:00.000000Z", generation=8).open_handoff_v2(V2_GOLDEN_VECTORS[0]["token"])


def test_v2_browser_target_pair_and_redirect_strict_deadlines() -> None:
    browser = _v2_payload(V2_GOLDEN_VECTORS[1])
    redirect = _v2_payload(V2_GOLDEN_VECTORS[3])
    codec = _v2_codec(
        now=browser.issued_at,
        nonce_source=SequenceNonceSource(
            bytes.fromhex("505152535455565758595a5b"),
            bytes.fromhex("606162636465666768696a6b"),
        ),
    )
    with pytest.raises(HandoffInvalidTokenError):
        codec.seal_browser_v2(replace(browser, target_user_id=TARGET_USER_ID_V2))
    with pytest.raises(HandoffInvalidTokenError):
        codec.seal_redirect_v2(
            replace(redirect, provider_request_started_at="2030-01-01T00:10:05.000000Z")
        )
    with pytest.raises(HandoffInvalidTokenError):
        codec.seal_redirect_v2(
            replace(redirect, provider_response_received_at="2030-01-01T00:10:08.000000Z")
        )


@pytest.mark.parametrize(("index", "disclosed"), [(0, None), (1, FLOW_ID_V2), (3, FLOW_ID_V2)])
def test_v2_authenticated_exact_expiry_has_purpose_bounded_disclosure(
    index: int,
    disclosed: str | None,
) -> None:
    vector = V2_GOLDEN_VECTORS[index]
    payload = _v2_payload(vector)
    codec = _v2_codec(
        now=payload.issued_at,
        nonce_source=lambda: bytes.fromhex(vector["nonce_hex"]),
    )
    token = getattr(codec, f"seal_{vector['kind']}_v2")(payload).token
    codec._clock = lambda: _dt(payload.expires_at)  # exact trusted-boundary assertion
    with pytest.raises(HandoffV2ExpiredTokenError) as raised:
        getattr(codec, f"open_{vector['kind']}_v2")(token)
    assert raised.value.flow_id == disclosed
    assert HANDOFF_ID_V2 not in repr(raised.value)
    assert NONCE_V2 not in repr(raised.value)


def test_v2_repr_uri_and_per_purpose_bounds_are_closed() -> None:
    handoff = _v2_payload(V2_GOLDEN_VECTORS[0])
    browser = _v2_payload(V2_GOLDEN_VECTORS[2])
    redirect = _v2_payload(V2_GOLDEN_VECTORS[3])
    for payload, hidden in (
        (handoff, (HANDOFF_ID_V2, LINE_USER_ID_V2)),
        (browser, (HANDOFF_ID_V2, LINE_USER_ID_V2)),
        (redirect, (HANDOFF_DIGEST_V2, SUBJECT_COMMITMENT_V2, "line-link-token-v2", NONCE_V2)),
    ):
        for value in hidden:
            assert value not in repr(payload)

    codec = _v2_codec(
        now=handoff.issued_at,
        nonce_source=lambda: bytes.fromhex(V2_GOLDEN_VECTORS[0]["nonce_hex"]),
    )
    sealed = codec.seal_handoff_v2(handoff)
    assert sealed.token not in repr(sealed)
    uri = codec.build_outbound_uri_v2(sealed.token)
    assert uri.endswith(sealed.token)
    assert len(uri.encode("ascii")) <= 1_000

    for prefix, maximum in (("lalh2", 1_102), ("lalb2", 1_784), ("lalr2", 3_491)):
        token = f"{prefix}.v1.AAECAwQFBgcICQoL." + ("A" * maximum)
        with pytest.raises(HandoffInvalidTokenError):
            getattr(codec, {"lalh2": "open_handoff_v2", "lalb2": "open_browser_v2", "lalr2": "open_redirect_v2"}[prefix])(token)


def test_v2_future_issued_token_is_not_accepted_before_issuance() -> None:
    vector = V2_GOLDEN_VECTORS[0]
    codec = _v2_codec(now="2029-12-31T23:59:59.999999Z")
    with pytest.raises(HandoffInvalidTokenError):
        codec.open_handoff_v2(vector["token"])


def test_v2_exact_expiry_minus_one_microsecond_remains_valid() -> None:
    for index in (0, 1, 3):
        vector = V2_GOLDEN_VECTORS[index]
        payload = _v2_payload(vector)
        now = (_dt(payload.expires_at) - timedelta(microseconds=1)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        )
        codec = _v2_codec(now=now)
        assert getattr(codec, f"open_{vector['kind']}_v2")(vector["token"]) == payload


@pytest.mark.parametrize(
    "changes",
    [
        {"recovery_generation": True},
        {"recovery_generation": 8},
        {"line_user_id": "U" + "A" * 32},
        {"handoff_id": "B" * 43},
        {"issuer": "line:provider:bad%2fissuer"},
        {"expires_at": "2030-01-01T01:00:14.999999Z"},
    ],
)
def test_v2_handoff_scalar_bounds_and_exact_formula(changes: dict[str, Any]) -> None:
    payload = replace(_v2_payload(V2_GOLDEN_VECTORS[0]), **changes)
    codec = _v2_codec(
        now="2030-01-01T00:00:00.000000Z",
        nonce_source=lambda: bytes.fromhex("707172737475767778797a7b"),
    )
    with pytest.raises(HandoffInvalidTokenError):
        codec.seal_handoff_v2(payload)


def test_v2_redirect_exact_provider_and_delivery_boundaries() -> None:
    payload = _v2_payload(V2_GOLDEN_VECTORS[3])
    exact_start = replace(
        payload,
        provider_request_started_at="2030-01-01T00:10:05.000000Z",
        provider_admission_deadline="2030-01-01T00:19:30.000000Z",
    )
    exact_response = replace(
        payload,
        provider_response_received_at="2030-01-01T00:10:08.000000Z",
        session_expires_at="2030-01-01T00:21:08.000000Z",
    )
    for candidate in (exact_start, exact_response):
        codec = _v2_codec(
            now=payload.issued_at,
            nonce_source=lambda: bytes.fromhex("808182838485868788898a8b"),
        )
        with pytest.raises(HandoffInvalidTokenError):
            codec.seal_redirect_v2(candidate)

    exact_remaining = _v2_codec(
        now="2030-01-01T00:10:53.000000Z",
        nonce_source=lambda: bytes.fromhex("909192939495969798999a9b"),
    )
    assert exact_remaining.open_redirect_v2(
        exact_remaining.seal_redirect_v2(payload).token
    ) == payload
    under_remaining = _v2_codec(
        now="2030-01-01T00:10:53.000001Z",
        nonce_source=lambda: bytes.fromhex("a0a1a2a3a4a5a6a7a8a9aaab"),
    )
    with pytest.raises(HandoffInvalidTokenError):
        under_remaining.seal_redirect_v2(payload)


def test_v2_authenticated_wrong_purpose_duplicate_extra_and_trailing_bytes_are_generic() -> None:
    vector = V2_GOLDEN_VECTORS[0]
    mutations = (
        vector["plaintext"].replace('"purpose":"handoff_v2"', '"purpose":"browser_v2"'),
        vector["plaintext"].replace(
            '"tenant_id":',
            '"tenant_id":"11111111-1111-4111-8111-111111111111","tenant_id":',
        ),
        vector["plaintext"][:-1] + ',"extra":null}',
        vector["plaintext"] + " ",
    )
    codec = _v2_codec(now="2030-01-01T00:00:00.000000Z")
    for offset, plaintext in enumerate(mutations):
        token = _literal_v2_token(
            vector,
            plaintext.encode(),
            nonce_hex=f"b0b1b2b3b4b5b6b7b8b9ba{offset:02x}",
        )
        with pytest.raises(HandoffInvalidTokenError) as raised:
            codec.open_handoff_v2(token)
        assert type(raised.value) is HandoffInvalidTokenError
        assert HANDOFF_ID_V2 not in repr(raised.value)


def test_v2_unauthenticated_expired_tamper_never_gets_expiry_disclosure() -> None:
    token = V2_GOLDEN_VECTORS[3]["token"]
    tampered = token[:-1] + ("A" if token[-1] != "A" else "B")
    codec = _v2_codec(now="2030-01-01T00:11:08.000000Z")
    with pytest.raises(HandoffInvalidTokenError) as raised:
        codec.open_redirect_v2(tampered)
    assert type(raised.value) is HandoffInvalidTokenError
    assert FLOW_ID_V2 not in repr(raised.value)


@pytest.mark.parametrize("generation", [True, 0, -1, 9_223_372_036_854_775_808])
def test_v2_build_rejects_non_integer_or_out_of_range_generation(generation: object) -> None:
    provider = RecordingMasterKeyProvider()
    policy = HandoffKeyPolicy.from_canonical_json('{"v1":null}', provider=provider)
    with pytest.raises(HandoffConfigurationError):
        LineAccountLinkHandoffCodec.build(
            public_origin=ORIGIN,
            master_key_provider=provider,
            key_policy=policy,
            v2_recovery_generation=generation,  # type: ignore[arg-type]
            v2_key_version="v1",
        )


@pytest.mark.parametrize(
    ("index", "changes"),
    [
        (
            0,
            {
                "issued_at": "9999-12-31T23:59:59.999999Z",
                "expires_at": "9999-12-31T23:59:59.999999Z",
            },
        ),
        (
            1,
            {
                "created_at": "9999-12-31T23:59:59.999999Z",
                "ready_at": "9999-12-31T23:59:59.999999Z",
                "human_expires_at": "9999-12-31T23:59:59.999999Z",
                "issued_at": "9999-12-31T23:59:59.999999Z",
                "expires_at": "9999-12-31T23:59:59.999999Z",
            },
        ),
        (
            3,
            {
                "provider_request_started_at": "9999-12-31T23:59:59.999999Z",
                "provider_response_received_at": "9999-12-31T23:59:59.999999Z",
                "provider_admission_deadline": "9999-12-31T23:59:59.999999Z",
                "session_expires_at": "9999-12-31T23:59:59.999999Z",
                "issued_at": "9999-12-31T23:59:59.999999Z",
                "expires_at": "9999-12-31T23:59:59.999999Z",
            },
        ),
        (3, {"session_expires_at": "0001-01-01T00:00:00.000000Z"}),
    ],
)
def test_v2_seal_datetime_arithmetic_overflow_is_generic_invalid(
    index: int,
    changes: dict[str, str],
) -> None:
    vector = V2_GOLDEN_VECTORS[index]
    payload = replace(_v2_payload(vector), **changes)
    codec = _v2_codec(
        now=payload.issued_at,
        nonce_source=lambda: bytes.fromhex("c0c1c2c3c4c5c6c7c8c9cacb"),
    )

    with pytest.raises(HandoffInvalidTokenError) as raised:
        getattr(codec, f"seal_{vector['kind']}_v2")(payload)

    assert type(raised.value) is HandoffInvalidTokenError
    assert raised.value.__cause__ is None


@pytest.mark.parametrize(
    ("index", "changes"),
    [
        (
            0,
            {
                "issued_at": "9999-12-31T23:59:59.999999Z",
                "expires_at": "9999-12-31T23:59:59.999999Z",
            },
        ),
        (
            1,
            {
                "created_at": "9999-12-31T23:59:59.999999Z",
                "ready_at": "9999-12-31T23:59:59.999999Z",
                "human_expires_at": "9999-12-31T23:59:59.999999Z",
                "issued_at": "9999-12-31T23:59:59.999999Z",
                "expires_at": "9999-12-31T23:59:59.999999Z",
            },
        ),
        (
            3,
            {
                "provider_request_started_at": "9999-12-31T23:59:59.999999Z",
                "provider_response_received_at": "9999-12-31T23:59:59.999999Z",
                "provider_admission_deadline": "9999-12-31T23:59:59.999999Z",
                "session_expires_at": "9999-12-31T23:59:59.999999Z",
                "issued_at": "9999-12-31T23:59:59.999999Z",
                "expires_at": "9999-12-31T23:59:59.999999Z",
            },
        ),
        (3, {"session_expires_at": "0001-01-01T00:00:00.000000Z"}),
    ],
)
def test_v2_open_authenticated_datetime_overflow_is_generic_invalid_not_503(
    index: int,
    changes: dict[str, str],
) -> None:
    vector = V2_GOLDEN_VECTORS[index]
    values = json.loads(vector["plaintext"])
    values.update(changes)
    token = _literal_v2_token(
        vector,
        json.dumps(
            values,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode(),
        nonce_hex="d0d1d2d3d4d5d6d7d8d9dadb",
    )
    codec = _v2_codec(now=values["issued_at"])

    with pytest.raises(HandoffInvalidTokenError) as raised:
        getattr(codec, f"open_{vector['kind']}_v2")(token)

    assert type(raised.value) is HandoffInvalidTokenError
    assert raised.value.__cause__ is None


def test_v2_genuine_crypto_backend_failure_remains_key_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    codec = _v2_codec(now="2030-01-01T00:00:00.000000Z")

    def fail_decrypt(*_: object, **__: object) -> bytes:
        raise RuntimeError("v2-crypto-backend-secret-canary")

    monkeypatch.setattr(AESGCM, "decrypt", fail_decrypt)
    with pytest.raises(HandoffKeyUnavailableError) as raised:
        codec.open_handoff_v2(V2_GOLDEN_VECTORS[0]["token"])
    assert "v2-crypto-backend-secret-canary" not in repr(raised.value)
    assert raised.value.__cause__ is None


def _v2_codec_with_open_until(
    *,
    open_until: int,
    now: str,
    nonce_source: Callable[[], bytes],
) -> LineAccountLinkHandoffCodec:
    provider = RecordingMasterKeyProvider(
        current="v2",
        keys={"v1": MASTER_KEY, "v2": bytes(range(32, 64))},
    )
    policy = HandoffKeyPolicy.from_canonical_json(
        json.dumps(
            {"v1": open_until, "v2": None},
            sort_keys=True,
            separators=(",", ":"),
        ),
        provider=provider,
    )
    return LineAccountLinkHandoffCodec.build(
        public_origin=ORIGIN,
        master_key_provider=provider,
        key_policy=policy,
        clock=lambda: _dt(now),
        v2_recovery_generation=7,
        v2_key_version="v1",
        _test_nonce_source=nonce_source,
    )


def _v2_creation_time(payload: object) -> datetime:
    value = payload.issued_at if isinstance(payload, HandoffV2Payload) else payload.created_at
    return _dt(value)


@pytest.mark.parametrize("offset", [30, 3_615])
def test_v2_handoff_seal_rejects_key_retiring_before_absolute_horizon(
    offset: int,
) -> None:
    payload = _v2_payload(V2_GOLDEN_VECTORS[0])
    creation = _v2_creation_time(payload)
    nonce_calls = 0

    def nonce_source() -> bytes:
        nonlocal nonce_calls
        nonce_calls += 1
        return bytes.fromhex("e0e1e2e3e4e5e6e7e8e9eaeb")

    codec = _v2_codec_with_open_until(
        open_until=int((creation + timedelta(seconds=offset)).timestamp()),
        now=payload.issued_at,
        nonce_source=nonce_source,
    )
    with pytest.raises(HandoffInvalidTokenError) as raised:
        codec.seal_handoff_v2(payload)
    assert type(raised.value) is HandoffInvalidTokenError
    assert raised.value.__cause__ is None
    assert nonce_calls == 0


@pytest.mark.parametrize("index", [0, 1, 3])
def test_every_v2_public_seal_rejects_key_retiring_before_c_plus_7893(
    index: int,
) -> None:
    vector = V2_GOLDEN_VECTORS[index]
    payload = _v2_payload(vector)
    creation = _v2_creation_time(payload)
    nonce_calls = 0

    def nonce_source() -> bytes:
        nonlocal nonce_calls
        nonce_calls += 1
        return bytes.fromhex("f0f1f2f3f4f5f6f7f8f9fafb")

    codec = _v2_codec_with_open_until(
        open_until=int((creation + timedelta(seconds=3_615)).timestamp()),
        now=payload.issued_at,
        nonce_source=nonce_source,
    )
    with pytest.raises(HandoffInvalidTokenError):
        getattr(codec, f"seal_{vector['kind']}_v2")(payload)
    assert nonce_calls == 0


@pytest.mark.parametrize("index", [0, 1, 3])
def test_every_v2_public_seal_allows_key_retirement_at_exact_absolute_horizon(
    index: int,
) -> None:
    vector = V2_GOLDEN_VECTORS[index]
    payload = _v2_payload(vector)
    creation = _v2_creation_time(payload)
    codec = _v2_codec_with_open_until(
        open_until=int((creation + timedelta(seconds=7_893)).timestamp()),
        now=payload.issued_at,
        nonce_source=lambda: bytes.fromhex(vector["nonce_hex"]),
    )

    sealed = getattr(codec, f"seal_{vector['kind']}_v2")(payload)

    assert sealed.token == vector["token"]
    assert getattr(codec, f"open_{vector['kind']}_v2")(sealed.token) == payload


@pytest.mark.parametrize("index", [0, 1, 3])
def test_every_v2_public_seal_allows_unbounded_key_policy(index: int) -> None:
    vector = V2_GOLDEN_VECTORS[index]
    payload = _v2_payload(vector)
    codec = _v2_codec(
        now=payload.issued_at,
        nonce_source=lambda: bytes.fromhex(vector["nonce_hex"]),
    )
    assert getattr(codec, f"seal_{vector['kind']}_v2")(payload).token == vector["token"]


def test_v2_horizon_comparison_preserves_creation_microseconds() -> None:
    payload = replace(
        _v2_payload(V2_GOLDEN_VECTORS[0]),
        issued_at="2030-01-01T00:00:00.000001Z",
        expires_at="2030-01-01T01:00:15.000001Z",
    )
    creation = _v2_creation_time(payload)
    nonce_calls = 0

    def nonce_source() -> bytes:
        nonlocal nonce_calls
        nonce_calls += 1
        return bytes.fromhex("0102030405060708090a0b0c")

    codec = _v2_codec_with_open_until(
        open_until=int((creation + timedelta(seconds=7_893)).timestamp()),
        now=payload.issued_at,
        nonce_source=nonce_source,
    )
    with pytest.raises(HandoffInvalidTokenError):
        codec.seal_handoff_v2(payload)
    assert nonce_calls == 0


def test_v2_reader_rejects_at_exact_key_retirement_boundary() -> None:
    vector = V2_GOLDEN_VECTORS[1]
    payload = _v2_payload(vector)
    retirement = _v2_creation_time(payload) + timedelta(seconds=7_893)
    codec = _v2_codec_with_open_until(
        open_until=int(retirement.timestamp()),
        now=payload.issued_at,
        nonce_source=lambda: bytes.fromhex(vector["nonce_hex"]),
    )
    token = codec.seal_browser_v2(payload).token
    codec._clock = lambda: retirement - timedelta(microseconds=1)
    assert codec.open_browser_v2(token) == payload

    codec._clock = lambda: retirement
    with pytest.raises(HandoffInvalidTokenError) as raised:
        codec.open_browser_v2(token)
    assert type(raised.value) is HandoffInvalidTokenError
    assert raised.value.__cause__ is None


def test_v2_finite_reader_opens_existing_token_before_short_retirement_only() -> None:
    vector = V2_GOLDEN_VECTORS[0]
    payload = _v2_payload(vector)
    writer = _v2_codec(
        now=payload.issued_at,
        nonce_source=lambda: bytes.fromhex(vector["nonce_hex"]),
    )
    token = writer.seal_handoff_v2(payload).token
    retirement = _v2_creation_time(payload) + timedelta(seconds=3_615)
    reader = _v2_codec_with_open_until(
        open_until=int(retirement.timestamp()),
        now=(retirement - timedelta(microseconds=1)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        ),
        nonce_source=lambda: bytes.fromhex("1112131415161718191a1b1c"),
    )

    assert reader.open_handoff_v2(token) == payload

    reader._clock = lambda: retirement
    with pytest.raises(HandoffInvalidTokenError) as raised:
        reader.open_handoff_v2(token)
    assert type(raised.value) is HandoffInvalidTokenError
    assert raised.value.__cause__ is None


def test_direct_v3_handoff_is_purpose_separated_and_restore_fenced() -> None:
    issued_at = "2030-01-01T00:00:00.000000Z"
    expires_at = "2030-01-01T01:00:15.000000Z"
    payload = handoff_module.DirectHandoffV3Payload(
        tenant_id=TENANT_ID_V2,
        binding_id=BINDING_ID_V2,
        intent_id=INTENT_ID_V2,
        recovery_generation=7,
        issuer=ISSUER_V2,
        handoff_id=HANDOFF_ID_V2,
        line_user_id=LINE_USER_ID_V2,
        issued_at=issued_at,
        expires_at=expires_at,
    )
    writer = _v2_codec(
        now=issued_at,
        nonce_source=lambda: bytes.fromhex("1112131415161718191a1b1c"),
    )
    token = writer.seal_direct_v3(payload).token
    assert token.startswith("lald3.")
    assert writer.build_outbound_uri_direct_v3(token) == (
        f"{ORIGIN}/line/account-link#handoff={token}"
    )
    assert writer.open_direct_v3(token) == payload
    assert LINE_USER_ID_V2 not in repr(payload)
    with pytest.raises(HandoffInvalidTokenError):
        writer.open_handoff_v2(token)
    with pytest.raises(HandoffInvalidTokenError):
        _v2_codec(now=issued_at, generation=8).open_direct_v3(token)
    writer._clock = lambda: _dt(expires_at)
    with pytest.raises(HandoffV2ExpiredTokenError):
        writer.open_direct_v3(token)


def test_direct_v3_sealed_handoff_uses_its_own_browser_cookie_without_v2_reseal() -> None:
    issued_at = "2030-01-01T00:00:00.000000Z"
    payload = handoff_module.DirectHandoffV3Payload(
        tenant_id=TENANT_ID_V2,
        binding_id=BINDING_ID_V2,
        intent_id=INTENT_ID_V2,
        recovery_generation=7,
        issuer=ISSUER_V2,
        handoff_id=HANDOFF_ID_V2,
        line_user_id=LINE_USER_ID_V2,
        issued_at=issued_at,
        expires_at="2030-01-01T01:00:15.000000Z",
    )
    codec = _v2_codec(now=issued_at)
    envelope = codec.seal_direct_v3(payload)

    cookie = _set_cookie(
        public_origin=ORIGIN,
        flow_id=FLOW_ID_V2,
        redirect=False,
        envelope=envelope,
        clock=lambda: _dt(issued_at),
    )

    assert cookie.startswith(f"__Secure-aibox-line-handoff-v3-{FLOW_ID_V2}={envelope.token}; ")
    assert "Path=/api/v1/integrations/line/account-links; HttpOnly; Secure; SameSite=Strict" in cookie
    assert "lalb2." not in cookie

    with pytest.raises(HandoffInvalidTokenError):
        _set_cookie(
            public_origin=ORIGIN,
            flow_id=FLOW_ID_V2,
            redirect=True,
            envelope=envelope,
            clock=lambda: _dt(issued_at),
        )
