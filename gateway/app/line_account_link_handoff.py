from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import math
import re
import secrets
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any, ClassVar
from urllib.parse import quote, unquote_to_bytes, urlencode, urlsplit

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.secret_store import MasterKeyProvider


_HKDF_SALT = b"AIBox.LineAccountLink.HKDF-SHA256.v1"
_AAD_MARKER = "AIBox.LineAccountLink.Envelope.v1"
_LINE_ACCOUNT_LINK_BASE = "https://access.line.me/dialog/bot/accountLink?"
_KEY_VERSION = re.compile(r"[A-Za-z0-9_-]{1,32}\Z", re.ASCII)
_B64URL = re.compile(r"[A-Za-z0-9_-]+\Z", re.ASCII)
_TOKEN_ID_256 = re.compile(r"[A-Za-z0-9_-]{43}\Z", re.ASCII)
_FLOW_ID_128 = re.compile(r"[A-Za-z0-9_-]{22}\Z", re.ASCII)
_SHA256_HEX = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_DNS_NAME = re.compile(
    r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?))*\Z",
    re.ASCII,
)
_MAX_EPOCH = 253_402_300_739
_MAX_TOKEN_BYTES = 2_048
_MAX_PLAINTEXT_BYTES = 1_280
_MAX_CIPHERTEXT_BYTES = _MAX_PLAINTEXT_BYTES + 16
_INVALID_MESSAGE = "LINE account-link handoff is invalid"
_V2_HKDF_SALT = b"AIBox.LineAccountLink.HKDF-SHA256.v2"
_V2_AAD_MARKER = "AIBox.LineAccountLink.Envelope.v2"
_V3_HKDF_SALT = b"AIBox.LineAccountLink.HKDF-SHA256.v3"
_V3_AAD_MARKER = "AIBox.LineAccountLink.Envelope.v3"
_V2_SUBJECT_INFO = b"AIBox.LineAccountLink.SubjectCommitment.HMAC-SHA256.v2"
_V2_SUBJECT_DOMAIN = b"AIBox.LineAccountLink.SubjectCommitment.v2\x00"
_V2_PROTOCOL = "LINE_ACCOUNT_LINK_V2"
_V2_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z\Z", re.ASCII)
_V2_LINE_USER_ID = re.compile(r"U[0-9a-f]{32}\Z", re.ASCII)
_V2_MAX_GENERATION = 9_223_372_036_854_775_807


class HandoffConfigurationError(RuntimeError):
    pass


class HandoffInvalidTokenError(ValueError):
    pass


class HandoffExpiredTokenError(HandoffInvalidTokenError):
    """Authenticated redirect expiry carrying only its non-sensitive flow ID."""

    def __init__(self, *, flow_id: str) -> None:
        self.flow_id = flow_id
        super().__init__(_INVALID_MESSAGE)


class HandoffV2ExpiredTokenError(HandoffInvalidTokenError):
    """Authenticated V2 expiry disclosing no ID, or only a bounded flow ID."""

    def __init__(self, *, flow_id: str | None = None) -> None:
        self.flow_id = flow_id
        super().__init__(_INVALID_MESSAGE)


class HandoffKeyUnavailableError(RuntimeError):
    pass


class HandoffDisabledError(RuntimeError):
    pass


class _ExpiredPayload(ValueError):
    def __init__(self, *, flow_id: str | None) -> None:
        self.flow_id = flow_id
        super().__init__("payload expired")


def _invalid_configuration() -> HandoffConfigurationError:
    return HandoffConfigurationError("LINE handoff configuration is invalid")


def _validate_token_id(value: object, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError("invalid token identifier")
    return value


def _validate_link_token(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid provider token")
    try:
        encoded = value.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError("invalid provider token") from None
    if not 1 <= len(encoded) <= 512 or any(byte < 0x21 or byte > 0x7E for byte in encoded):
        raise ValueError("invalid provider token")
    return value


def _validate_public_origin(value: str, *, allow_test_loopback_http: bool) -> str:
    try:
        encoded = value.encode("ascii")
    except (AttributeError, UnicodeEncodeError):
        raise _invalid_configuration() from None
    if not 1 <= len(encoded) <= 255 or any(byte < 0x21 or byte > 0x7E for byte in encoded):
        raise _invalid_configuration()
    if "%" in value:
        raise _invalid_configuration()
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise _invalid_configuration() from None
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise _invalid_configuration()
    host = parsed.hostname
    if host is None or host != host.lower() or host.endswith(".") or "*" in host:
        raise _invalid_configuration()

    host_text: str
    is_loopback = False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if _DNS_NAME.fullmatch(host) is None:
            raise _invalid_configuration() from None
        try:
            for label in host.split("."):
                if label.startswith("xn--"):
                    decoded = label.encode("ascii").decode("idna")
                    if decoded.encode("idna").decode("ascii") != label:
                        raise UnicodeError("noncanonical IDNA A-label")
        except UnicodeError:
            raise _invalid_configuration() from None
        host_text = host
        is_loopback = host == "localhost"
    else:
        canonical_address = address.compressed.lower()
        if canonical_address != host:
            raise _invalid_configuration()
        host_text = f"[{host}]" if address.version == 6 else host
        is_loopback = host in {"127.0.0.1", "::1"}

    if port is not None and not 1 <= port <= 65_535:
        raise _invalid_configuration()
    if (parsed.scheme == "https" and port == 443) or (parsed.scheme == "http" and port == 80):
        raise _invalid_configuration()
    if parsed.scheme == "http" and not (allow_test_loopback_http and is_loopback):
        raise _invalid_configuration()
    canonical = f"{parsed.scheme}://{host_text}" + (f":{port}" if port is not None else "")
    if canonical != value:
        raise _invalid_configuration()
    return value


def build_line_account_link_location(link_token: str, nonce: str) -> str:
    try:
        bounded_link_token = _validate_link_token(link_token)
        bounded_nonce = _validate_token_id(nonce, _TOKEN_ID_256)
        query = urlencode(
            [("linkToken", bounded_link_token), ("nonce", bounded_nonce)],
            quote_via=quote,
            safe="",
        )
        location = _LINE_ACCOUNT_LINK_BASE + query
        encoded = location.encode("ascii")
        if len(encoded) > _MAX_TOKEN_BYTES:
            raise ValueError("location too long")
        return location
    except (TypeError, ValueError):
        raise HandoffInvalidTokenError(_INVALID_MESSAGE) from None


@dataclass(frozen=True)
class HandoffPayload:
    handoff_id: str = field(repr=False)
    binding_id: str
    audience: str
    link_token: str = field(repr=False)
    provider_deadline: int
    issued_at: int
    expires_at: int


@dataclass(frozen=True)
class BrowserHandoffPayload:
    handoff_id: str = field(repr=False)
    flow_id: str
    binding_id: str
    audience: str
    link_token: str = field(repr=False)
    provider_deadline: int
    issued_at: int
    expires_at: int


@dataclass(frozen=True)
class RedirectTicketPayload:
    link_session_id: str
    binding_id: str
    audience: str
    handoff_digest: str = field(repr=False)
    flow_id: str
    link_token: str = field(repr=False)
    nonce: str = field(repr=False)
    issued_at: int
    expires_at: int


@dataclass(frozen=True)
class SealedEnvelope:
    token: str = field(repr=False)
    expires_at: int


@dataclass(frozen=True)
class HandoffV2Payload:
    tenant_id: str
    binding_id: str
    intent_id: str
    recovery_generation: int
    issuer: str
    handoff_id: str = field(repr=False)
    line_user_id: str = field(repr=False)
    issued_at: str
    expires_at: str


@dataclass(frozen=True)
class DirectHandoffV3Payload:
    tenant_id: str
    binding_id: str
    intent_id: str
    recovery_generation: int
    issuer: str
    handoff_id: str = field(repr=False)
    line_user_id: str = field(repr=False)
    issued_at: str
    expires_at: str


@dataclass(frozen=True)
class BrowserHandoffV2Payload:
    tenant_id: str
    binding_id: str
    intent_id: str
    recovery_generation: int
    issuer: str
    handoff_id: str = field(repr=False)
    line_user_id: str = field(repr=False)
    flow_id: str
    target_user_id: str | None
    target_membership_id: str | None
    created_at: str
    ready_at: str
    human_expires_at: str
    issued_at: str
    expires_at: str


@dataclass(frozen=True)
class RedirectTicketV2Payload:
    tenant_id: str
    binding_id: str
    intent_id: str
    recovery_generation: int
    issuer: str
    target_user_id: str
    target_membership_id: str
    attempt_id: str
    link_session_id: str
    handoff_digest: str = field(repr=False)
    subject_commitment: str = field(repr=False)
    flow_id: str
    link_token: str = field(repr=False)
    nonce: str = field(repr=False)
    created_at: str
    reservation_at: str
    provider_request_started_at: str
    provider_response_received_at: str
    provider_admission_deadline: str
    session_expires_at: str
    issued_at: str
    expires_at: str


@dataclass(frozen=True)
class V2SealedEnvelope:
    token: str = field(repr=False)
    expires_at: str


class _ObjectPairs(list[tuple[str, object]]):
    pass


@dataclass(frozen=True)
class _Purpose:
    name: str
    prefix: str
    info: bytes
    payload_type: type[HandoffPayload | BrowserHandoffPayload | RedirectTicketPayload]
    field_names: tuple[str, ...]


_PURPOSES: Mapping[str, _Purpose] = MappingProxyType(
    {
        "handoff": _Purpose(
            name="handoff",
            prefix="lalh1",
            info=b"AIBox.LineAccountLink.Handoff.AES-256-GCM.v1",
            payload_type=HandoffPayload,
            field_names=(
                "handoff_id",
                "binding_id",
                "audience",
                "link_token",
                "provider_deadline",
                "issued_at",
                "expires_at",
            ),
        ),
        "browser": _Purpose(
            name="browser",
            prefix="lalb1",
            info=b"AIBox.LineAccountLink.Browser.AES-256-GCM.v1",
            payload_type=BrowserHandoffPayload,
            field_names=(
                "handoff_id",
                "flow_id",
                "binding_id",
                "audience",
                "link_token",
                "provider_deadline",
                "issued_at",
                "expires_at",
            ),
        ),
        "redirect": _Purpose(
            name="redirect",
            prefix="lalr1",
            info=b"AIBox.LineAccountLink.Redirect.AES-256-GCM.v1",
            payload_type=RedirectTicketPayload,
            field_names=(
                "link_session_id",
                "binding_id",
                "audience",
                "handoff_digest",
                "flow_id",
                "link_token",
                "nonce",
                "issued_at",
                "expires_at",
            ),
        ),
    }
)


@dataclass(frozen=True)
class _V2Purpose:
    name: str
    prefix: str
    info: bytes
    payload_type: type[HandoffV2Payload | DirectHandoffV3Payload | BrowserHandoffV2Payload | RedirectTicketV2Payload]
    field_names: tuple[str, ...]
    max_plaintext_bytes: int
    max_ciphertext_bytes: int
    max_token_bytes: int


_V2_PURPOSES: Mapping[str, _V2Purpose] = MappingProxyType(
    {
        "direct_v3": _V2Purpose(
            name="direct_v3",
            prefix="lald3",
            info=b"AIBox.LineAccountLink.DirectHandoff.AES-256-GCM.v3",
            payload_type=DirectHandoffV3Payload,
            field_names=(
                "tenant_id", "binding_id", "intent_id", "recovery_generation", "issuer",
                "handoff_id", "line_user_id", "issued_at", "expires_at",
            ),
            max_plaintext_bytes=768,
            max_ciphertext_bytes=784,
            max_token_bytes=1_102,
        ),
        "handoff": _V2Purpose(
            name="handoff_v2",
            prefix="lalh2",
            info=b"AIBox.LineAccountLink.Handoff.AES-256-GCM.v2",
            payload_type=HandoffV2Payload,
            field_names=(
                "tenant_id", "binding_id", "intent_id", "recovery_generation", "issuer",
                "handoff_id", "line_user_id", "issued_at", "expires_at",
            ),
            max_plaintext_bytes=768,
            max_ciphertext_bytes=784,
            max_token_bytes=1_102,
        ),
        "browser": _V2Purpose(
            name="browser_v2",
            prefix="lalb2",
            info=b"AIBox.LineAccountLink.Browser.AES-256-GCM.v2",
            payload_type=BrowserHandoffV2Payload,
            field_names=(
                "tenant_id", "binding_id", "intent_id", "recovery_generation", "issuer",
                "handoff_id", "line_user_id", "flow_id", "target_user_id",
                "target_membership_id", "created_at", "ready_at", "human_expires_at",
                "issued_at", "expires_at",
            ),
            max_plaintext_bytes=1_280,
            max_ciphertext_bytes=1_296,
            max_token_bytes=1_784,
        ),
        "redirect": _V2Purpose(
            name="redirect_v2",
            prefix="lalr2",
            info=b"AIBox.LineAccountLink.Redirect.AES-256-GCM.v2",
            payload_type=RedirectTicketV2Payload,
            field_names=(
                "tenant_id", "binding_id", "intent_id", "recovery_generation", "issuer",
                "target_user_id", "target_membership_id", "attempt_id", "link_session_id",
                "handoff_digest", "subject_commitment", "flow_id", "link_token", "nonce",
                "created_at", "reservation_at", "provider_request_started_at",
                "provider_response_received_at", "provider_admission_deadline",
                "session_expires_at", "issued_at", "expires_at",
            ),
            max_plaintext_bytes=2_560,
            max_ciphertext_bytes=2_576,
            max_token_bytes=3_491,
        ),
    }
)


@dataclass(frozen=True)
class HandoffKeyPolicy:
    _entries: tuple[tuple[str, int | None], ...] = field(repr=False)

    MAX_BYTES: ClassVar[int] = 1_024
    MAX_ENTRIES: ClassVar[int] = 8
    MAX_PROVIDER_VERSIONS: ClassVar[int] = 32

    @classmethod
    def from_canonical_json(
        cls,
        raw: str,
        *,
        provider: MasterKeyProvider,
    ) -> HandoffKeyPolicy:
        def reject_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
            parsed_object: dict[str, object] = {}
            for name, value in pairs:
                if name in parsed_object:
                    raise ValueError("duplicate")
                parsed_object[name] = value
            return parsed_object

        def reject_constant(_: str) -> object:
            raise ValueError("non-finite")

        try:
            raw_bytes = raw.encode("utf-8")
            if len(raw_bytes) > cls.MAX_BYTES:
                raise ValueError("oversize")
            parsed = json.loads(
                raw,
                object_pairs_hook=reject_duplicate_pairs,
                parse_constant=reject_constant,
            )
            if not isinstance(parsed, dict) or not 1 <= len(parsed) <= cls.MAX_ENTRIES:
                raise ValueError("shape")
            canonical = json.dumps(
                parsed,
                ensure_ascii=True,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            if canonical != raw:
                raise ValueError("noncanonical")
            entries: list[tuple[str, int | None]] = []
            for version, deadline in parsed.items():
                if _KEY_VERSION.fullmatch(version) is None:
                    raise ValueError("version")
                if deadline is not None and (
                    type(deadline) is not int or not 0 <= deadline <= _MAX_EPOCH
                ):
                    raise ValueError("deadline")
                entries.append((version, deadline))  # type: ignore[arg-type]

            available = provider.available_key_versions()
            current = provider.current_key_version()
            if (
                type(available) is not tuple
                or not 1 <= len(available) <= cls.MAX_PROVIDER_VERSIONS
                or len(set(available)) != len(available)
                or any(
                    not isinstance(version, str) or _KEY_VERSION.fullmatch(version) is None
                    for version in available
                )
                or _KEY_VERSION.fullmatch(current) is None
                or current not in available
                or current not in parsed
                or parsed[current] is not None
                or any(version not in available for version in parsed)
            ):
                raise ValueError("provider")
            return cls(tuple(entries))
        except Exception:  # noqa: BLE001 - configuration/provider details remain private
            raise HandoffConfigurationError("LINE handoff key policy is invalid") from None

    def open_until(self, version: str) -> int | None:
        for candidate, deadline in self._entries:
            if candidate == version:
                return deadline
        raise KeyError(version)

    def versions(self) -> tuple[str, ...]:
        return tuple(version for version, _ in self._entries)


@dataclass(frozen=True)
class _CachedVersion:
    open_until: int | None
    keys: Mapping[str, bytes] = field(repr=False)


@dataclass(frozen=True)
class _HandoffKeyCache:
    current_version: str = field(repr=False)
    versions: Mapping[str, _CachedVersion] = field(repr=False)

    @classmethod
    def build(
        cls,
        *,
        provider: MasterKeyProvider,
        policy: HandoffKeyPolicy,
        now: int,
    ) -> _HandoffKeyCache:
        built: dict[str, _CachedVersion] = {}
        try:
            current = provider.current_key_version()
            for version in policy.versions():
                open_until = policy.open_until(version)
                if open_until is not None and now >= open_until:
                    continue
                master_key = provider.get_key(version)
                if len(master_key) != 32:
                    raise ValueError("wrong master key length")
                keys = {
                    name: HKDF(
                        algorithm=hashes.SHA256(),
                        length=32,
                        salt=_HKDF_SALT,
                        info=purpose.info,
                    ).derive(master_key)
                    for name, purpose in _PURPOSES.items()
                }
                built[version] = _CachedVersion(
                    open_until=open_until,
                    keys=MappingProxyType(keys),
                )
            if current not in built:
                raise ValueError("current key unavailable")
        except Exception:  # noqa: BLE001 - replaceable provider boundary
            raise HandoffKeyUnavailableError("LINE handoff key cache is unavailable") from None
        return cls(current_version=current, versions=MappingProxyType(built))


@dataclass(frozen=True)
class _V2KeyCache:
    key_version: str
    recovery_generation: int
    open_until: int | None
    keys: Mapping[str, bytes] = field(repr=False)
    subject_key: bytes = field(repr=False)

    @classmethod
    def build(
        cls,
        *,
        provider: MasterKeyProvider,
        policy: HandoffKeyPolicy,
        key_version: str,
        recovery_generation: int,
        now: int,
    ) -> _V2KeyCache:
        if (
            type(recovery_generation) is not int
            or not 1 <= recovery_generation <= _V2_MAX_GENERATION
            or not isinstance(key_version, str)
            or _KEY_VERSION.fullmatch(key_version) is None
            or key_version not in policy.versions()
        ):
            raise _invalid_configuration()
        open_until = policy.open_until(key_version)
        if open_until is not None and now >= open_until:
            raise _invalid_configuration()
        try:
            master_key = provider.get_key(key_version)
            if not isinstance(master_key, bytes) or len(master_key) != 32:
                raise ValueError("wrong master key length")
            keys = {
                name: HKDF(
                    algorithm=hashes.SHA256(),
                    length=32,
                        salt=_V3_HKDF_SALT if name == "direct_v3" else _V2_HKDF_SALT,
                    info=purpose.info,
                ).derive(master_key)
                for name, purpose in _V2_PURPOSES.items()
            }
            subject_key = HKDF(
                algorithm=hashes.SHA256(),
                length=32,
                salt=_V2_HKDF_SALT,
                info=_V2_SUBJECT_INFO,
            ).derive(master_key)
        except Exception:  # noqa: BLE001 - replaceable provider boundary
            raise HandoffKeyUnavailableError("LINE handoff V2 key cache is unavailable") from None
        return cls(
            key_version=key_version,
            recovery_generation=recovery_generation,
            open_until=open_until,
            keys=MappingProxyType(keys),
            subject_key=subject_key,
        )


class LineAccountLinkHandoffCodec:
    def __init__(
        self,
        *,
        public_origin: str,
        key_cache: _HandoffKeyCache,
        v2_key_cache: _V2KeyCache | None,
        clock: Callable[[], datetime],
        enabled: bool,
        nonce_source: Callable[[], bytes],
        reject_nonce_reuse: bool,
    ) -> None:
        self._public_origin = public_origin
        self._key_cache = key_cache
        self._v2_key_cache = v2_key_cache
        self._clock = clock
        self._enabled = enabled
        self._nonce_source = nonce_source
        self._reject_nonce_reuse = reject_nonce_reuse
        self._used_test_nonces: set[bytes] = set()

    def __repr__(self) -> str:
        return f"{type(self).__name__}(enabled={self._enabled!r})"

    @classmethod
    def build(
        cls,
        *,
        public_origin: str,
        master_key_provider: MasterKeyProvider,
        key_policy: HandoffKeyPolicy,
        clock: Callable[[], datetime] | None = None,
        enabled: bool = True,
        allow_test_loopback_http: bool = False,
        v2_recovery_generation: int | None = None,
        v2_key_version: str | None = None,
        _test_nonce_source: Callable[[], bytes] | None = None,
    ) -> LineAccountLinkHandoffCodec:
        canonical_origin = _validate_public_origin(
            public_origin,
            allow_test_loopback_http=allow_test_loopback_http,
        )
        effective_clock = clock or (lambda: datetime.now(timezone.utc))
        try:
            startup_time = effective_clock()
        except Exception:  # noqa: BLE001 - trusted clock is an infrastructure boundary
            raise HandoffKeyUnavailableError("LINE handoff clock is unavailable") from None
        now = cls._epoch(startup_time)
        cache = _HandoffKeyCache.build(
            provider=master_key_provider,
            policy=key_policy,
            now=now,
        )
        if (v2_recovery_generation is None) != (v2_key_version is None):
            raise _invalid_configuration()
        v2_cache = None
        if v2_recovery_generation is not None and v2_key_version is not None:
            v2_cache = _V2KeyCache.build(
                provider=master_key_provider,
                policy=key_policy,
                key_version=v2_key_version,
                recovery_generation=v2_recovery_generation,
                now=now,
            )
        return cls(
            public_origin=canonical_origin,
            key_cache=cache,
            v2_key_cache=v2_cache,
            clock=effective_clock,
            enabled=enabled,
            nonce_source=_test_nonce_source or (lambda: secrets.token_bytes(12)),
            reject_nonce_reuse=_test_nonce_source is not None,
        )

    @staticmethod
    def _epoch(value: datetime) -> int:
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise HandoffConfigurationError("LINE handoff clock must be timezone-aware")
        return math.floor(value.timestamp())

    @staticmethod
    def _b64url(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")

    @classmethod
    def _decode_b64url(
        cls,
        value: str,
        *,
        minimum: int,
        maximum: int,
    ) -> bytes:
        if _B64URL.fullmatch(value) is None:
            raise ValueError("invalid base64url")
        padded = value + "=" * (-len(value) % 4)
        decoded = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        if not minimum <= len(decoded) <= maximum or cls._b64url(decoded) != value:
            raise ValueError("noncanonical base64url")
        return decoded

    @classmethod
    def _parse_wire(cls, purpose: _Purpose, token: object) -> tuple[str, bytes, bytes]:
        if not isinstance(token, str):
            raise ValueError("token type")
        try:
            raw = token.encode("ascii")
        except UnicodeEncodeError:
            raise ValueError("token ascii") from None
        if not 1 <= len(raw) <= _MAX_TOKEN_BYTES:
            raise ValueError("token size")
        parts = token.split(".")
        if len(parts) != 4:
            raise ValueError("token segments")
        prefix, version, nonce_text, ciphertext_text = parts
        if prefix != purpose.prefix or _KEY_VERSION.fullmatch(version) is None:
            raise ValueError("token purpose/version")
        nonce = cls._decode_b64url(nonce_text, minimum=12, maximum=12)
        ciphertext = cls._decode_b64url(
            ciphertext_text,
            minimum=16,
            maximum=_MAX_CIPHERTEXT_BYTES,
        )
        return version, nonce, ciphertext

    @staticmethod
    def _validate_uuid(value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("uuid type")
        try:
            parsed = uuid.UUID(value)
        except (ValueError, AttributeError):
            raise ValueError("uuid shape") from None
        if str(parsed) != value:
            raise ValueError("uuid canonical")
        return value

    @staticmethod
    def _validate_epoch(value: object) -> int:
        if type(value) is not int or not 0 <= value <= _MAX_EPOCH:
            raise ValueError("epoch")
        return value

    def _validate_payload(
        self,
        purpose: _Purpose,
        payload: object,
        *,
        now: int,
        sealing: bool,
    ) -> HandoffPayload | BrowserHandoffPayload | RedirectTicketPayload:
        if type(payload) is not purpose.payload_type:
            raise ValueError("payload type")
        if payload.audience != self._public_origin:
            raise ValueError("audience")
        issued_at = self._validate_epoch(payload.issued_at)
        expires_at = self._validate_epoch(payload.expires_at)
        if issued_at > now + 5 or issued_at >= expires_at:
            raise ValueError("payload time")
        expired = now >= expires_at

        if isinstance(payload, (HandoffPayload, BrowserHandoffPayload)):
            _validate_token_id(payload.handoff_id, _TOKEN_ID_256)
            self._validate_uuid(payload.binding_id)
            _validate_link_token(payload.link_token)
            provider_deadline = self._validate_epoch(payload.provider_deadline)
            if expires_at > min(issued_at + 300, provider_deadline - 30):
                raise ValueError("handoff lifetime")
            if isinstance(payload, BrowserHandoffPayload):
                _validate_token_id(payload.flow_id, _FLOW_ID_128)
        else:
            self._validate_uuid(payload.link_session_id)
            self._validate_uuid(payload.binding_id)
            _validate_token_id(payload.handoff_digest, _SHA256_HEX)
            _validate_token_id(payload.flow_id, _FLOW_ID_128)
            _validate_link_token(payload.link_token)
            _validate_token_id(payload.nonce, _TOKEN_ID_256)
            if expires_at > issued_at + 60:
                raise ValueError("redirect lifetime")
            if sealing and expires_at - now < 15:
                raise ValueError("redirect delivery window")
        if expired:
            raise _ExpiredPayload(
                flow_id=payload.flow_id
                if isinstance(payload, RedirectTicketPayload)
                else None
            )
        return payload

    @staticmethod
    def _reject_json_constant(_: str) -> object:
        raise ValueError("non-finite")

    def _decode_plaintext(
        self,
        purpose: _Purpose,
        plaintext: bytes,
        *,
        now: int,
    ) -> HandoffPayload | BrowserHandoffPayload | RedirectTicketPayload:
        if len(plaintext) > _MAX_PLAINTEXT_BYTES:
            raise ValueError("plaintext size")
        text = plaintext.decode("utf-8", errors="strict")
        parsed = json.loads(
            text,
            object_pairs_hook=_ObjectPairs,
            parse_constant=self._reject_json_constant,
        )
        if type(parsed) is not _ObjectPairs:
            raise ValueError("payload object")
        expected_names = ("purpose", *purpose.field_names)
        actual_names = tuple(name for name, _ in parsed)
        if actual_names != expected_names:
            raise ValueError("payload shape/order")
        values = {name: value for name, value in parsed}
        if values["purpose"] != purpose.name:
            raise ValueError("payload purpose")
        canonical = json.dumps(
            values,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if canonical != plaintext:
            raise ValueError("payload canonical")
        payload = purpose.payload_type(**{name: values[name] for name in purpose.field_names})
        return self._validate_payload(purpose, payload, now=now, sealing=False)

    def _seal(
        self,
        purpose: _Purpose,
        payload: HandoffPayload | BrowserHandoffPayload | RedirectTicketPayload,
    ) -> SealedEnvelope:
        if not self._enabled:
            raise HandoffDisabledError("LINE handoff is disabled")
        try:
            now = self._epoch(self._clock())
        except Exception:  # noqa: BLE001 - trusted clock is an infrastructure boundary
            raise HandoffKeyUnavailableError("LINE handoff clock is unavailable") from None
        try:
            validated = self._validate_payload(purpose, payload, now=now, sealing=True)
        except (TypeError, ValueError):
            raise HandoffInvalidTokenError(_INVALID_MESSAGE) from None

        version = self._key_cache.current_version
        cached = self._key_cache.versions[version]
        try:
            nonce = self._nonce_source()
        except Exception:  # noqa: BLE001 - CSPRNG/test seam is an infrastructure boundary
            raise HandoffKeyUnavailableError("LINE handoff nonce source is unavailable") from None
        if (
            not isinstance(nonce, bytes)
            or len(nonce) != 12
            or (self._reject_nonce_reuse and nonce in self._used_test_nonces)
        ):
            raise HandoffKeyUnavailableError("LINE handoff nonce source is unavailable")
        if self._reject_nonce_reuse:
            self._used_test_nonces.add(nonce)

        plaintext_object: dict[str, Any] = {"purpose": purpose.name}
        plaintext_object.update({name: getattr(validated, name) for name in purpose.field_names})
        try:
            plaintext = json.dumps(
                plaintext_object,
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(plaintext) > _MAX_PLAINTEXT_BYTES:
                raise ValueError("plaintext size")
            aad = self._aad(purpose.prefix, version)
            ciphertext = AESGCM(cached.keys[purpose.name]).encrypt(nonce, plaintext, aad)
            token = ".".join(
                (purpose.prefix, version, self._b64url(nonce), self._b64url(ciphertext))
            )
            if len(token.encode("ascii")) > _MAX_TOKEN_BYTES:
                raise ValueError("token size")
            return SealedEnvelope(token=token, expires_at=validated.expires_at)
        except (TypeError, ValueError):
            raise HandoffInvalidTokenError(_INVALID_MESSAGE) from None
        except Exception:  # noqa: BLE001 - crypto implementation is an infrastructure boundary
            raise HandoffKeyUnavailableError("LINE handoff crypto is unavailable") from None

    def _aad(self, prefix: str, version: str) -> bytes:
        return json.dumps(
            [_AAD_MARKER, prefix, version, self._public_origin],
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode("utf-8")

    def _open(
        self,
        purpose: _Purpose,
        token: str,
    ) -> HandoffPayload | BrowserHandoffPayload | RedirectTicketPayload:
        if not self._enabled:
            raise HandoffDisabledError("LINE handoff is disabled")
        try:
            now = self._epoch(self._clock())
        except Exception:  # noqa: BLE001 - trusted clock is an infrastructure boundary
            raise HandoffKeyUnavailableError("LINE handoff clock is unavailable") from None
        try:
            version, nonce, ciphertext = self._parse_wire(purpose, token)
            cached = self._key_cache.versions[version]
            if cached.open_until is not None and now >= cached.open_until:
                raise ValueError("retired key")
        except (KeyError, TypeError, ValueError, UnicodeError):
            raise HandoffInvalidTokenError(_INVALID_MESSAGE) from None
        try:
            plaintext = AESGCM(cached.keys[purpose.name]).decrypt(
                nonce,
                ciphertext,
                self._aad(purpose.prefix, version),
            )
        except (InvalidTag, ValueError):
            raise HandoffInvalidTokenError(_INVALID_MESSAGE) from None
        except Exception:  # noqa: BLE001 - unexpected crypto backend failure is infrastructure
            raise HandoffKeyUnavailableError("LINE handoff crypto is unavailable") from None
        try:
            return self._decode_plaintext(purpose, plaintext, now=now)
        except _ExpiredPayload as exc:
            if purpose.name == "redirect" and exc.flow_id is not None:
                raise HandoffExpiredTokenError(flow_id=exc.flow_id) from None
            raise HandoffInvalidTokenError(_INVALID_MESSAGE) from None
        except (json.JSONDecodeError, KeyError, RecursionError, TypeError, UnicodeError, ValueError):
            raise HandoffInvalidTokenError(_INVALID_MESSAGE) from None
        except Exception:  # noqa: BLE001 - unexpected parser/runtime failure is infrastructure
            raise HandoffKeyUnavailableError("LINE handoff parser is unavailable") from None

    def _require_v2(self) -> _V2KeyCache:
        if not self._enabled or self._v2_key_cache is None:
            raise HandoffDisabledError("LINE handoff V2 is disabled")
        return self._v2_key_cache

    def _v2_now(self) -> datetime:
        try:
            value = self._clock()
            if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("naive clock")
            return value.astimezone(timezone.utc)
        except Exception:  # noqa: BLE001 - trusted clock is an infrastructure boundary
            raise HandoffKeyUnavailableError("LINE handoff clock is unavailable") from None

    @staticmethod
    def _v2_timestamp(value: object) -> datetime:
        if not isinstance(value, str) or _V2_TIMESTAMP.fullmatch(value) is None:
            raise ValueError("timestamp shape")
        try:
            parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            raise ValueError("timestamp value") from None
        if parsed.strftime("%Y-%m-%dT%H:%M:%S.%fZ") != value:
            raise ValueError("timestamp canonical")
        return parsed

    @staticmethod
    def _v2_shift(value: datetime, *, seconds: int) -> datetime:
        try:
            return value + timedelta(seconds=seconds)
        except OverflowError:
            raise ValueError("timestamp arithmetic") from None

    @classmethod
    def _v2_token_id(cls, value: object, *, decoded_bytes: int) -> str:
        if not isinstance(value, str):
            raise ValueError("identifier type")
        cls._decode_b64url(value, minimum=decoded_bytes, maximum=decoded_bytes)
        return value

    @staticmethod
    def _v2_issuer(value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("issuer type")
        try:
            encoded = value.encode("ascii")
        except UnicodeEncodeError:
            raise ValueError("issuer ascii") from None
        marker = "line:provider:"
        if not 15 <= len(encoded) <= 255 or not value.startswith(marker):
            raise ValueError("issuer bound")
        suffix = value[len(marker) :]
        try:
            provider_id = unquote_to_bytes(suffix).decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise ValueError("issuer encoding") from None
        if not provider_id or quote(provider_id, safe="") != suffix:
            raise ValueError("issuer canonical")
        return value

    def _validate_v2_payload(
        self,
        purpose: _V2Purpose,
        payload: object,
        *,
        now: datetime,
        sealing: bool,
    ) -> HandoffV2Payload | DirectHandoffV3Payload | BrowserHandoffV2Payload | RedirectTicketV2Payload:
        cache = self._require_v2()
        if type(payload) is not purpose.payload_type:
            raise ValueError("payload type")
        for value in (payload.tenant_id, payload.binding_id, payload.intent_id):
            self._validate_uuid(value)
        if (
            type(payload.recovery_generation) is not int
            or payload.recovery_generation != cache.recovery_generation
        ):
            raise ValueError("generation")
        self._v2_issuer(payload.issuer)
        expires_at = self._v2_timestamp(payload.expires_at)

        if isinstance(payload, (HandoffV2Payload, DirectHandoffV3Payload)):
            self._v2_token_id(payload.handoff_id, decoded_bytes=32)
            if _V2_LINE_USER_ID.fullmatch(payload.line_user_id) is None:
                raise ValueError("LINE user")
            issued_at = self._v2_timestamp(payload.issued_at)
            if expires_at != self._v2_shift(issued_at, seconds=3_615):
                raise ValueError("handoff lifetime")
            absolute_horizon = self._v2_shift(issued_at, seconds=7_893)
            flow_id = None
        elif isinstance(payload, BrowserHandoffV2Payload):
            self._v2_token_id(payload.handoff_id, decoded_bytes=32)
            self._v2_token_id(payload.flow_id, decoded_bytes=16)
            if _V2_LINE_USER_ID.fullmatch(payload.line_user_id) is None:
                raise ValueError("LINE user")
            if (payload.target_user_id is None) != (payload.target_membership_id is None):
                raise ValueError("target pair")
            if payload.target_user_id is not None and payload.target_membership_id is not None:
                self._validate_uuid(payload.target_user_id)
                self._validate_uuid(payload.target_membership_id)
            created_at = self._v2_timestamp(payload.created_at)
            ready_at = self._v2_timestamp(payload.ready_at)
            human_expires_at = self._v2_timestamp(payload.human_expires_at)
            issued_at = self._v2_timestamp(payload.issued_at)
            absolute_horizon = self._v2_shift(created_at, seconds=7_893)
            if (
                not created_at <= ready_at < self._v2_shift(created_at, seconds=3_615)
                or human_expires_at != self._v2_shift(ready_at, seconds=3_600)
                or expires_at != absolute_horizon
                or not created_at <= issued_at < expires_at
            ):
                raise ValueError("browser lifetime")
            flow_id = payload.flow_id
        else:
            for value in (
                payload.target_user_id,
                payload.target_membership_id,
                payload.attempt_id,
                payload.link_session_id,
            ):
                self._validate_uuid(value)
            _validate_token_id(payload.handoff_digest, _SHA256_HEX)
            _validate_token_id(payload.subject_commitment, _SHA256_HEX)
            self._v2_token_id(payload.flow_id, decoded_bytes=16)
            self._v2_token_id(payload.nonce, decoded_bytes=32)
            _validate_link_token(payload.link_token)
            created_at = self._v2_timestamp(payload.created_at)
            reservation_at = self._v2_timestamp(payload.reservation_at)
            request_at = self._v2_timestamp(payload.provider_request_started_at)
            response_at = self._v2_timestamp(payload.provider_response_received_at)
            admission_at = self._v2_timestamp(payload.provider_admission_deadline)
            session_at = self._v2_timestamp(payload.session_expires_at)
            issued_at = self._v2_timestamp(payload.issued_at)
            absolute_horizon = self._v2_shift(created_at, seconds=7_893)
            expected_expiry = min(
                self._v2_shift(issued_at, seconds=60),
                admission_at,
                self._v2_shift(session_at, seconds=-60),
            )
            if (
                not created_at <= reservation_at <= request_at <= response_at <= issued_at < expires_at
                or not request_at < self._v2_shift(reservation_at, seconds=5)
                or not response_at < self._v2_shift(reservation_at, seconds=8)
                or admission_at != self._v2_shift(request_at, seconds=565)
                or session_at != self._v2_shift(response_at, seconds=660)
                or expires_at != expected_expiry
                or not timedelta(seconds=15) <= expires_at - issued_at <= timedelta(seconds=60)
                or expires_at > absolute_horizon
                or (sealing and expires_at - now < timedelta(seconds=15))
            ):
                raise ValueError("redirect lifetime")
            flow_id = payload.flow_id
        if sealing and cache.open_until is not None:
            retirement = datetime.fromtimestamp(cache.open_until, tz=timezone.utc)
            if retirement < absolute_horizon:
                raise ValueError("key retires before absolute horizon")
        if now < issued_at:
            raise ValueError("not yet issued")
        if now >= expires_at:
            raise _ExpiredPayload(flow_id=flow_id)
        return payload

    @staticmethod
    def _v2_aad_for(
        purpose: _V2Purpose,
        *,
        version: str,
        origin: str,
        generation: int,
    ) -> bytes:
        return json.dumps(
            [
                _V3_AAD_MARKER if purpose.name == "direct_v3" else _V2_AAD_MARKER,
                purpose.prefix, version, origin, generation,
            ],
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")

    @classmethod
    def _parse_v2_wire(
        cls,
        purpose: _V2Purpose,
        token: object,
    ) -> tuple[str, bytes, bytes]:
        if not isinstance(token, str):
            raise ValueError("token type")
        try:
            raw = token.encode("ascii")
        except UnicodeEncodeError:
            raise ValueError("token ascii") from None
        if not 1 <= len(raw) <= purpose.max_token_bytes:
            raise ValueError("token size")
        parts = token.split(".")
        if len(parts) != 4:
            raise ValueError("token segments")
        prefix, version, nonce_text, ciphertext_text = parts
        if prefix != purpose.prefix or _KEY_VERSION.fullmatch(version) is None:
            raise ValueError("token purpose/version")
        nonce = cls._decode_b64url(nonce_text, minimum=12, maximum=12)
        ciphertext = cls._decode_b64url(
            ciphertext_text,
            minimum=16,
            maximum=purpose.max_ciphertext_bytes,
        )
        return version, nonce, ciphertext

    def _decode_v2_plaintext(
        self,
        purpose: _V2Purpose,
        plaintext: bytes,
        *,
        now: datetime,
    ) -> HandoffV2Payload | DirectHandoffV3Payload | BrowserHandoffV2Payload | RedirectTicketV2Payload:
        if len(plaintext) > purpose.max_plaintext_bytes:
            raise ValueError("plaintext size")
        parsed = json.loads(
            plaintext.decode("utf-8", errors="strict"),
            object_pairs_hook=_ObjectPairs,
            parse_constant=self._reject_json_constant,
        )
        if type(parsed) is not _ObjectPairs:
            raise ValueError("payload object")
        expected_names = ("purpose", *purpose.field_names)
        if tuple(name for name, _ in parsed) != expected_names:
            raise ValueError("payload shape/order")
        values = {name: value for name, value in parsed}
        if values["purpose"] != purpose.name:
            raise ValueError("payload purpose")
        canonical = json.dumps(
            values,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if canonical != plaintext:
            raise ValueError("payload canonical")
        payload = purpose.payload_type(**{name: values[name] for name in purpose.field_names})
        return self._validate_v2_payload(purpose, payload, now=now, sealing=False)

    def _seal_v2(
        self,
        purpose: _V2Purpose,
        payload: HandoffV2Payload | DirectHandoffV3Payload | BrowserHandoffV2Payload | RedirectTicketV2Payload,
    ) -> V2SealedEnvelope:
        cache = self._require_v2()
        now = self._v2_now()
        try:
            validated = self._validate_v2_payload(purpose, payload, now=now, sealing=True)
            if cache.open_until is not None and self._epoch(now) >= cache.open_until:
                raise ValueError("retired key")
        except (TypeError, ValueError):
            raise HandoffInvalidTokenError(_INVALID_MESSAGE) from None
        try:
            nonce = self._nonce_source()
        except Exception:  # noqa: BLE001 - CSPRNG/test seam is infrastructure
            raise HandoffKeyUnavailableError("LINE handoff nonce source is unavailable") from None
        if (
            not isinstance(nonce, bytes)
            or len(nonce) != 12
            or (self._reject_nonce_reuse and nonce in self._used_test_nonces)
        ):
            raise HandoffKeyUnavailableError("LINE handoff nonce source is unavailable")
        if self._reject_nonce_reuse:
            self._used_test_nonces.add(nonce)
        try:
            values: dict[str, Any] = {"purpose": purpose.name}
            values.update({name: getattr(validated, name) for name in purpose.field_names})
            plaintext = json.dumps(
                values,
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(plaintext) > purpose.max_plaintext_bytes:
                raise ValueError("plaintext size")
            ciphertext = AESGCM(cache.keys[purpose.name.removesuffix("_v2")]).encrypt(
                nonce,
                plaintext,
                self._v2_aad_for(
                    purpose,
                    version=cache.key_version,
                    origin=self._public_origin,
                    generation=cache.recovery_generation,
                ),
            )
            token = ".".join(
                (purpose.prefix, cache.key_version, self._b64url(nonce), self._b64url(ciphertext))
            )
            if len(ciphertext) > purpose.max_ciphertext_bytes or len(token.encode("ascii")) > purpose.max_token_bytes:
                raise ValueError("wire size")
            return V2SealedEnvelope(token=token, expires_at=validated.expires_at)
        except (TypeError, ValueError):
            raise HandoffInvalidTokenError(_INVALID_MESSAGE) from None
        except Exception:  # noqa: BLE001 - crypto implementation is infrastructure
            raise HandoffKeyUnavailableError("LINE handoff crypto is unavailable") from None

    def _open_v2(
        self,
        purpose: _V2Purpose,
        token: str,
    ) -> HandoffV2Payload | DirectHandoffV3Payload | BrowserHandoffV2Payload | RedirectTicketV2Payload:
        cache = self._require_v2()
        now = self._v2_now()
        try:
            version, nonce, ciphertext = self._parse_v2_wire(purpose, token)
            if (
                version != cache.key_version
                or (cache.open_until is not None and self._epoch(now) >= cache.open_until)
            ):
                raise ValueError("unavailable key")
        except (KeyError, TypeError, ValueError, UnicodeError):
            raise HandoffInvalidTokenError(_INVALID_MESSAGE) from None
        try:
            plaintext = AESGCM(cache.keys[purpose.name.removesuffix("_v2")]).decrypt(
                nonce,
                ciphertext,
                self._v2_aad_for(
                    purpose,
                    version=version,
                    origin=self._public_origin,
                    generation=cache.recovery_generation,
                ),
            )
        except (InvalidTag, ValueError):
            raise HandoffInvalidTokenError(_INVALID_MESSAGE) from None
        except Exception:  # noqa: BLE001 - crypto implementation is infrastructure
            raise HandoffKeyUnavailableError("LINE handoff crypto is unavailable") from None
        try:
            return self._decode_v2_plaintext(purpose, plaintext, now=now)
        except _ExpiredPayload as exc:
            raise HandoffV2ExpiredTokenError(flow_id=exc.flow_id) from None
        except (json.JSONDecodeError, KeyError, RecursionError, TypeError, UnicodeError, ValueError):
            raise HandoffInvalidTokenError(_INVALID_MESSAGE) from None
        except Exception:  # noqa: BLE001 - unexpected parser/runtime failure is infrastructure
            raise HandoffKeyUnavailableError("LINE handoff parser is unavailable") from None

    def seal_handoff(self, payload: HandoffPayload) -> SealedEnvelope:
        return self._seal(_PURPOSES["handoff"], payload)

    def open_handoff(self, token: str) -> HandoffPayload:
        return self._open(_PURPOSES["handoff"], token)  # type: ignore[return-value]

    def seal_browser(self, payload: BrowserHandoffPayload) -> SealedEnvelope:
        return self._seal(_PURPOSES["browser"], payload)

    def open_browser(self, token: str) -> BrowserHandoffPayload:
        return self._open(_PURPOSES["browser"], token)  # type: ignore[return-value]

    def seal_redirect(self, payload: RedirectTicketPayload) -> SealedEnvelope:
        return self._seal(_PURPOSES["redirect"], payload)

    def open_redirect(self, token: str) -> RedirectTicketPayload:
        return self._open(_PURPOSES["redirect"], token)  # type: ignore[return-value]

    def build_outbound_uri(self, token: str) -> str:
        try:
            self.open_handoff(token)
            uri = f"{self._public_origin}/line/account-link#handoff={token}"
            if len(uri) > 1_000:
                raise ValueError("outbound URI too long")
            return uri
        except (TypeError, ValueError):
            raise HandoffInvalidTokenError(_INVALID_MESSAGE) from None

    def seal_handoff_v2(self, payload: HandoffV2Payload) -> V2SealedEnvelope:
        return self._seal_v2(_V2_PURPOSES["handoff"], payload)

    def seal_direct_v3(self, payload: DirectHandoffV3Payload) -> V2SealedEnvelope:
        return self._seal_v2(_V2_PURPOSES["direct_v3"], payload)

    def open_direct_v3(self, token: str) -> DirectHandoffV3Payload:
        return self._open_v2(_V2_PURPOSES["direct_v3"], token)  # type: ignore[return-value]

    def build_outbound_uri_direct_v3(self, token: str) -> str:
        self.open_direct_v3(token)
        uri = f"{self._public_origin}/line/account-link#handoff={token}"
        if len(uri.encode("ascii")) > 1_000:
            raise HandoffInvalidTokenError(_INVALID_MESSAGE)
        return uri

    def open_handoff_v2(self, token: str) -> HandoffV2Payload:
        return self._open_v2(_V2_PURPOSES["handoff"], token)  # type: ignore[return-value]

    def seal_browser_v2(self, payload: BrowserHandoffV2Payload) -> V2SealedEnvelope:
        return self._seal_v2(_V2_PURPOSES["browser"], payload)

    def open_browser_v2(self, token: str) -> BrowserHandoffV2Payload:
        return self._open_v2(_V2_PURPOSES["browser"], token)  # type: ignore[return-value]

    def seal_redirect_v2(self, payload: RedirectTicketV2Payload) -> V2SealedEnvelope:
        return self._seal_v2(_V2_PURPOSES["redirect"], payload)

    def open_redirect_v2(self, token: str) -> RedirectTicketV2Payload:
        return self._open_v2(_V2_PURPOSES["redirect"], token)  # type: ignore[return-value]

    def subject_commitment_v2(
        self,
        *,
        tenant_id: str,
        binding_id: str,
        issuer: str,
        line_user_id: str,
    ) -> str:
        cache = self._require_v2()
        try:
            self._validate_uuid(tenant_id)
            self._validate_uuid(binding_id)
            self._v2_issuer(issuer)
            if _V2_LINE_USER_ID.fullmatch(line_user_id) is None:
                raise ValueError("LINE user")
            subject_input = json.dumps(
                [
                    _V2_PROTOCOL,
                    cache.key_version,
                    cache.recovery_generation,
                    tenant_id,
                    binding_id,
                    issuer,
                    line_user_id,
                ],
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
            return hmac.new(
                cache.subject_key,
                _V2_SUBJECT_DOMAIN + subject_input,
                hashlib.sha256,
            ).hexdigest()
        except (TypeError, ValueError):
            raise HandoffInvalidTokenError(_INVALID_MESSAGE) from None

    def build_outbound_uri_v2(self, token: str) -> str:
        try:
            self.open_handoff_v2(token)
            uri = f"{self._public_origin}/line/account-link#handoff={token}"
            encoded = uri.encode("ascii")
            if len(encoded) > 1_000:
                raise ValueError("outbound URI too long")
            return uri
        except (TypeError, ValueError):
            raise HandoffInvalidTokenError(_INVALID_MESSAGE) from None
