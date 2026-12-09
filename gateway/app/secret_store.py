from __future__ import annotations

import base64
import json
import os
import re
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session

from app.models import secret_records


class SecretStoreError(RuntimeError):
    pass


class SecretNotFoundError(SecretStoreError):
    pass


class SecretConfigurationError(SecretStoreError):
    pass


class SecretDecryptionError(SecretStoreError):
    pass


class MasterKeyProvider(Protocol):
    def current_key_version(self) -> str: ...

    def available_key_versions(self) -> tuple[str, ...]: ...

    def get_key(self, key_version: str) -> bytes: ...


class SecretStore(Protocol):
    def store(self, session: Session, tenant_id: uuid.UUID, secret_type: str, value: str) -> uuid.UUID: ...

    def read(self, session: Session, tenant_id: uuid.UUID, secret_id: uuid.UUID) -> str: ...

    def replace(self, session: Session, tenant_id: uuid.UUID, secret_id: uuid.UUID, value: str) -> None: ...


class EnvironmentMasterKeyProvider:
    """Development/local key provider backed by injected environment variables.

    SECRETSTORE_MASTER_KEY holds the current 32-byte key. Historical keys that
    are still needed to decrypt existing rows can be supplied through
    SECRETSTORE_PREVIOUS_KEYS_JSON as a JSON object keyed by key version.

    Production deployments can replace this provider with a host secret, KMS,
    TPM, or HSM-backed implementation without changing LocalEncryptedSecretStore.
    """

    _KEY_VERSION = re.compile(r"[A-Za-z0-9_-]{1,32}\Z", re.ASCII)
    _MAX_AVAILABLE_VERSIONS = 32
    _MAX_PREVIOUS_KEYS_JSON_BYTES = 8_192

    def __init__(self, environment: Mapping[str, str] | None = None) -> None:
        self._environment = environment if environment is not None else os.environ

    def current_key_version(self) -> str:
        version = self._environment.get("SECRETSTORE_KEY_VERSION", "v1")
        if self._KEY_VERSION.fullmatch(version) is None:
            raise SecretConfigurationError(
                "SECRETSTORE_KEY_VERSION must use canonical key-version characters"
            )
        return version

    @staticmethod
    def _decode_key(encoded: str, source_name: str) -> bytes:
        value = encoded.strip()
        if not value or value.startswith("replace-with-"):
            raise SecretConfigurationError(f"{source_name} is missing or still a placeholder")

        try:
            padded = value + "=" * ((4 - len(value) % 4) % 4)
            key = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        except (ValueError, UnicodeEncodeError) as exc:
            raise SecretConfigurationError(f"{source_name} must be base64url encoded") from exc

        if len(key) != 32:
            raise SecretConfigurationError(f"{source_name} must decode to exactly 32 bytes")
        return key

    def _previous_keyring(self) -> Mapping[str, str]:
        raw_value = self._environment.get("SECRETSTORE_PREVIOUS_KEYS_JSON", "{}")
        if not isinstance(raw_value, str):
            raise SecretConfigurationError(
                "SECRETSTORE_PREVIOUS_KEYS_JSON must be a bounded JSON string"
            )
        try:
            raw_bytes = raw_value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise SecretConfigurationError(
                "SECRETSTORE_PREVIOUS_KEYS_JSON must be valid UTF-8"
            ) from exc
        if len(raw_bytes) > self._MAX_PREVIOUS_KEYS_JSON_BYTES:
            raise SecretConfigurationError(
                "SECRETSTORE_PREVIOUS_KEYS_JSON exceeds its byte bound"
            )
        raw = raw_value.strip() or "{}"

        def reject_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
            value: dict[str, object] = {}
            for name, item in pairs:
                if name in value:
                    raise SecretConfigurationError(
                        "SECRETSTORE_PREVIOUS_KEYS_JSON must not contain duplicate versions"
                    )
                value[name] = item
            return value

        try:
            parsed = json.loads(raw, object_pairs_hook=reject_duplicate_pairs)
        except (json.JSONDecodeError, RecursionError, TypeError) as exc:
            raise SecretConfigurationError("SECRETSTORE_PREVIOUS_KEYS_JSON must be valid JSON") from exc

        if not isinstance(parsed, dict):
            raise SecretConfigurationError("SECRETSTORE_PREVIOUS_KEYS_JSON must be a JSON object")
        if not all(isinstance(version, str) and isinstance(value, str) for version, value in parsed.items()):
            raise SecretConfigurationError("SECRETSTORE_PREVIOUS_KEYS_JSON must map string versions to string keys")
        current = self.current_key_version()
        if current in parsed:
            raise SecretConfigurationError(
                "SECRETSTORE_PREVIOUS_KEYS_JSON must not repeat the current version"
            )
        if len(parsed) + 1 > self._MAX_AVAILABLE_VERSIONS:
            raise SecretConfigurationError("Too many SecretStore master key versions are configured")
        if any(self._KEY_VERSION.fullmatch(version) is None for version in parsed):
            raise SecretConfigurationError(
                "SECRETSTORE_PREVIOUS_KEYS_JSON contains a non-canonical key version"
            )
        return parsed  # type: ignore[return-value]

    def available_key_versions(self) -> tuple[str, ...]:
        current = self.current_key_version()
        previous = self._previous_keyring()
        return (current, *sorted(previous))

    def get_key(self, key_version: str) -> bytes:
        current_version = self.current_key_version()
        if key_version == current_version:
            encoded = self._environment.get("SECRETSTORE_MASTER_KEY", "")
            return self._decode_key(encoded, "SECRETSTORE_MASTER_KEY")

        encoded = self._previous_keyring().get(key_version)
        if encoded is None:
            raise SecretConfigurationError(f"Master key version {key_version!r} is not available")
        return self._decode_key(encoded, f"SECRETSTORE_PREVIOUS_KEYS_JSON[{key_version!r}]")


def _aad(
    *,
    purpose: str,
    tenant_id: uuid.UUID,
    secret_id: uuid.UUID,
    secret_type: str,
    key_version: str,
) -> bytes:
    return json.dumps(
        ["aibox.secretstore.v1", purpose, str(tenant_id), str(secret_id), secret_type, key_version],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("utf-8")


class LocalEncryptedSecretStore:
    def __init__(self, master_key_provider: MasterKeyProvider) -> None:
        self._master_key_provider = master_key_provider

    @staticmethod
    def _validate_secret_type(secret_type: str) -> str:
        value = secret_type.strip()
        if not value or len(value) > 96:
            raise ValueError("secret_type must be 1-96 characters")
        return value

    @staticmethod
    def _validate_value(value: str) -> str:
        if not value:
            raise ValueError("secret value must not be empty")
        return value

    def _encrypt(
        self,
        *,
        tenant_id: uuid.UUID,
        secret_id: uuid.UUID,
        secret_type: str,
        value: str,
    ) -> dict[str, object]:
        key_version = self._master_key_provider.current_key_version()
        master_key = self._master_key_provider.get_key(key_version)
        dek = AESGCM.generate_key(bit_length=256)
        data_nonce = os.urandom(12)
        wrap_nonce = os.urandom(12)

        ciphertext = AESGCM(dek).encrypt(
            data_nonce,
            value.encode("utf-8"),
            _aad(
                purpose="data",
                tenant_id=tenant_id,
                secret_id=secret_id,
                secret_type=secret_type,
                key_version=key_version,
            ),
        )
        wrapped_dek = AESGCM(master_key).encrypt(
            wrap_nonce,
            dek,
            _aad(
                purpose="dek",
                tenant_id=tenant_id,
                secret_id=secret_id,
                secret_type=secret_type,
                key_version=key_version,
            ),
        )

        return {
            "key_version": key_version,
            "ciphertext": ciphertext,
            "data_nonce": data_nonce,
            "wrapped_dek": wrapped_dek,
            "wrap_nonce": wrap_nonce,
        }

    def store(self, session: Session, tenant_id: uuid.UUID, secret_type: str, value: str) -> uuid.UUID:
        normalized_type = self._validate_secret_type(secret_type)
        normalized_value = self._validate_value(value)
        secret_id = uuid.uuid4()
        encrypted = self._encrypt(
            tenant_id=tenant_id,
            secret_id=secret_id,
            secret_type=normalized_type,
            value=normalized_value,
        )
        now = datetime.now(timezone.utc)

        session.execute(
            insert(secret_records).values(
                secret_id=secret_id,
                tenant_id=tenant_id,
                secret_type=normalized_type,
                status="ACTIVE",
                created_at=now,
                updated_at=now,
                **encrypted,
            )
        )
        return secret_id

    def _load_active_record(self, session: Session, tenant_id: uuid.UUID, secret_id: uuid.UUID) -> Mapping[str, object]:
        row = session.execute(
            select(secret_records).where(
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_id == secret_id,
                secret_records.c.status == "ACTIVE",
            )
        ).mappings().one_or_none()
        if row is None:
            raise SecretNotFoundError("Secret does not exist in the requested tenant or is not active")
        return row

    def read(self, session: Session, tenant_id: uuid.UUID, secret_id: uuid.UUID) -> str:
        row = self._load_active_record(session, tenant_id, secret_id)
        secret_type = str(row["secret_type"])
        key_version = str(row["key_version"])
        master_key = self._master_key_provider.get_key(key_version)

        try:
            dek = AESGCM(master_key).decrypt(
                bytes(row["wrap_nonce"]),
                bytes(row["wrapped_dek"]),
                _aad(
                    purpose="dek",
                    tenant_id=tenant_id,
                    secret_id=secret_id,
                    secret_type=secret_type,
                    key_version=key_version,
                ),
            )
            plaintext = AESGCM(dek).decrypt(
                bytes(row["data_nonce"]),
                bytes(row["ciphertext"]),
                _aad(
                    purpose="data",
                    tenant_id=tenant_id,
                    secret_id=secret_id,
                    secret_type=secret_type,
                    key_version=key_version,
                ),
            )
        except (InvalidTag, ValueError) as exc:
            raise SecretDecryptionError("Secret authentication/decryption failed") from exc

        try:
            return plaintext.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SecretDecryptionError("Secret plaintext is not valid UTF-8") from exc

    def replace(self, session: Session, tenant_id: uuid.UUID, secret_id: uuid.UUID, value: str) -> None:
        normalized_value = self._validate_value(value)
        row = self._load_active_record(session, tenant_id, secret_id)
        secret_type = str(row["secret_type"])
        encrypted = self._encrypt(
            tenant_id=tenant_id,
            secret_id=secret_id,
            secret_type=secret_type,
            value=normalized_value,
        )

        result = session.execute(
            update(secret_records)
            .where(
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_id == secret_id,
                secret_records.c.status == "ACTIVE",
            )
            .values(updated_at=datetime.now(timezone.utc), **encrypted)
        )
        if result.rowcount != 1:
            raise SecretNotFoundError("Secret became unavailable before replacement completed")
