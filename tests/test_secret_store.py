from __future__ import annotations

import base64
import json
import os
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip("database integration tests require RUN_DATABASE_INTEGRATION=1", allow_module_level=True)

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")

from app.models import Tenant
from app.runtime_binding import (
    RuntimeBindingAdapterFactory,
    RuntimeBindingDescriptor,
    RuntimeBindingError,
    RuntimeBindingErrorCode,
)
from app.secret_store import (
    EnvironmentMasterKeyProvider,
    LocalEncryptedSecretStore,
    SecretConfigurationError,
    SecretDecryptionError,
    SecretNotFoundError,
    secret_records,
)


def integration_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "aibox")
    user = os.environ.get("POSTGRES_USER", "aibox")
    password = os.environ["POSTGRES_PASSWORD"]
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{database}"


ENGINE = create_engine(integration_database_url(), pool_pre_ping=True)


def encoded_key(byte_value: int) -> str:
    return base64.urlsafe_b64encode(bytes([byte_value]) * 32).decode("ascii").rstrip("=")


def make_store(byte_value: int = 7) -> LocalEncryptedSecretStore:
    provider = EnvironmentMasterKeyProvider(
        {
            "SECRETSTORE_MASTER_KEY": encoded_key(byte_value),
            "SECRETSTORE_KEY_VERSION": "v1",
        }
    )
    return LocalEncryptedSecretStore(provider)


@pytest.fixture(autouse=True)
def clean_secret_state() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE secret_records, tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE secret_records, tenants CASCADE"))


def create_tenant(session: Session, name: str) -> Tenant:
    tenant = Tenant(name=name, status="ACTIVE")
    session.add(tenant)
    session.flush()
    return tenant


def test_local_encrypted_store_store_read_replace_and_no_plaintext_at_rest() -> None:
    store = make_store()
    original = "sk-test-super-secret-original"
    replacement = "sk-test-super-secret-replacement"

    with Session(ENGINE, expire_on_commit=False) as session:
        tenant = create_tenant(session, "Secret Tenant")
        secret_id = store.store(session, tenant.tenant_id, "MODEL_API_KEY", original)
        session.commit()

        assert store.read(session, tenant.tenant_id, secret_id) == original

        before = session.execute(
            select(
                secret_records.c.ciphertext,
                secret_records.c.wrapped_dek,
                secret_records.c.data_nonce,
                secret_records.c.wrap_nonce,
            ).where(secret_records.c.secret_id == secret_id)
        ).one()
        assert original.encode("utf-8") not in bytes(before.ciphertext)
        assert original.encode("utf-8") not in bytes(before.wrapped_dek)

        store.replace(session, tenant.tenant_id, secret_id, replacement)
        session.commit()

        after = session.execute(
            select(secret_records.c.ciphertext, secret_records.c.wrapped_dek).where(
                secret_records.c.secret_id == secret_id
            )
        ).one()
        assert bytes(after.ciphertext) != bytes(before.ciphertext)
        assert bytes(after.wrapped_dek) != bytes(before.wrapped_dek)
        assert replacement.encode("utf-8") not in bytes(after.ciphertext)
        assert store.read(session, tenant.tenant_id, secret_id) == replacement


def test_secret_read_is_tenant_scoped() -> None:
    store = make_store()

    with Session(ENGINE, expire_on_commit=False) as session:
        tenant_a = create_tenant(session, "Tenant A")
        tenant_b = create_tenant(session, "Tenant B")
        secret_id = store.store(session, tenant_a.tenant_id, "LINE_TOKEN", "tenant-a-only")
        session.commit()

        with pytest.raises(SecretNotFoundError):
            store.read(session, tenant_b.tenant_id, secret_id)


def test_runtime_binding_factory_maps_wrong_tenant_disabled_and_corrupt_secret() -> None:
    store = make_store()
    sentinel = "dify-dataset-service-token-super-secret"

    with Session(ENGINE, expire_on_commit=False) as session:
        tenant_a = create_tenant(session, "Runtime Tenant A")
        tenant_b = create_tenant(session, "Runtime Tenant B")
        secret_id = store.store(
            session,
            tenant_a.tenant_id,
            "DIFY_DATASET_SERVICE_TOKEN",
            sentinel,
        )
        session.flush()

        def binding(tenant_id: uuid.UUID) -> RuntimeBindingDescriptor:
            return RuntimeBindingDescriptor(
                binding_id=uuid.uuid4(),
                tenant_id=tenant_id,
                knowledge_base_id=uuid.uuid4(),
                runtime_type="DIFY",
                runtime_generation_id="generation-1",
                runtime_dataset_id=str(uuid.uuid4()),
                credential_ref=secret_id,
                last_validated_at=datetime.now(timezone.utc),
            )

        transport = RuntimeBindingAdapterFactory.dify_transport(
            session,
            binding=binding(tenant_a.tenant_id),
            secret_store=store,
            base_url="http://runtime.internal:5001",
        )
        assert sentinel not in repr(transport)

        with pytest.raises(RuntimeBindingError) as wrong_tenant:
            RuntimeBindingAdapterFactory.dify_transport(
                session,
                binding=binding(tenant_b.tenant_id),
                secret_store=store,
                base_url="http://runtime.internal:5001",
            )
        assert wrong_tenant.value.code is RuntimeBindingErrorCode.CREDENTIAL_UNAVAILABLE

        session.execute(
            secret_records.update()
            .where(secret_records.c.secret_id == secret_id)
            .values(status="DISABLED")
        )
        session.flush()
        with pytest.raises(RuntimeBindingError) as disabled:
            RuntimeBindingAdapterFactory.dify_transport(
                session,
                binding=binding(tenant_a.tenant_id),
                secret_store=store,
                base_url="http://runtime.internal:5001",
            )
        assert disabled.value.code is RuntimeBindingErrorCode.CREDENTIAL_UNAVAILABLE

        session.execute(
            secret_records.update()
            .where(secret_records.c.secret_id == secret_id)
            .values(status="ACTIVE", data_nonce=b"corrupt")
        )
        session.flush()
        with pytest.raises(RuntimeBindingError) as corrupt:
            RuntimeBindingAdapterFactory.dify_transport(
                session,
                binding=binding(tenant_a.tenant_id),
                secret_store=store,
                base_url="http://runtime.internal:5001",
            )
        assert corrupt.value.code is RuntimeBindingErrorCode.CREDENTIAL_UNAVAILABLE
        assert sentinel not in repr(corrupt.value)


def test_corrupted_nonce_and_ciphertext_fail_closed() -> None:
    store = make_store()

    with Session(ENGINE, expire_on_commit=False) as session:
        tenant = create_tenant(session, "Corruption Tenant")
        nonce_secret_id = store.store(session, tenant.tenant_id, "MODEL_API_KEY", "nonce-protected")
        ciphertext_secret_id = store.store(session, tenant.tenant_id, "LINE_TOKEN", "ciphertext-protected")
        session.commit()

        session.execute(
            secret_records.update()
            .where(secret_records.c.secret_id == nonce_secret_id)
            .values(data_nonce=b"x")
        )

        original_ciphertext = bytes(
            session.execute(
                select(secret_records.c.ciphertext).where(secret_records.c.secret_id == ciphertext_secret_id)
            ).scalar_one()
        )
        tampered_ciphertext = bytes([original_ciphertext[0] ^ 0x01]) + original_ciphertext[1:]
        session.execute(
            secret_records.update()
            .where(secret_records.c.secret_id == ciphertext_secret_id)
            .values(ciphertext=tampered_ciphertext)
        )
        session.commit()

        with pytest.raises(SecretDecryptionError):
            store.read(session, tenant.tenant_id, nonce_secret_id)
        with pytest.raises(SecretDecryptionError):
            store.read(session, tenant.tenant_id, ciphertext_secret_id)


def test_previous_keyring_keeps_existing_secrets_readable_after_rotation() -> None:
    v1_key = encoded_key(11)
    v2_key = encoded_key(22)
    environment = {
        "SECRETSTORE_MASTER_KEY": v1_key,
        "SECRETSTORE_KEY_VERSION": "v1",
        "SECRETSTORE_PREVIOUS_KEYS_JSON": "{}",
    }
    store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider(environment))

    with Session(ENGINE, expire_on_commit=False) as session:
        tenant = create_tenant(session, "Rotation Tenant")
        secret_id = store.store(session, tenant.tenant_id, "MODEL_API_KEY", "before-rotation")
        session.commit()

        environment["SECRETSTORE_MASTER_KEY"] = v2_key
        environment["SECRETSTORE_KEY_VERSION"] = "v2"
        environment["SECRETSTORE_PREVIOUS_KEYS_JSON"] = json.dumps({"v1": v1_key})

        assert store.read(session, tenant.tenant_id, secret_id) == "before-rotation"

        store.replace(session, tenant.tenant_id, secret_id, "after-rotation")
        session.commit()

        row = session.execute(
            select(secret_records.c.key_version).where(secret_records.c.secret_id == secret_id)
        ).one()
        assert row.key_version == "v2"

        environment["SECRETSTORE_PREVIOUS_KEYS_JSON"] = "{}"
        assert store.read(session, tenant.tenant_id, secret_id) == "after-rotation"


def test_restore_recovery_wrong_key_fails_even_when_source_key_remains_available() -> None:
    source_environment = {
        "SECRETSTORE_MASTER_KEY": encoded_key(31),
        "SECRETSTORE_KEY_VERSION": "v1",
        "SECRETSTORE_PREVIOUS_KEYS_JSON": "{}",
    }
    source_store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider(source_environment))
    recovery_store = LocalEncryptedSecretStore(
        EnvironmentMasterKeyProvider(
            {
                "SECRETSTORE_MASTER_KEY": encoded_key(32),
                "SECRETSTORE_KEY_VERSION": "v1",
                "SECRETSTORE_PREVIOUS_KEYS_JSON": "{}",
            }
        )
    )

    with Session(ENGINE, expire_on_commit=False) as session:
        tenant = create_tenant(session, "Wrong Restore Key Tenant")
        secret_id = source_store.store(
            session,
            tenant.tenant_id,
            "RESTORE_TEST_SENTINEL",
            "source-runtime-key-must-not-rescue-restore",
        )
        session.commit()

        assert source_store.read(session, tenant.tenant_id, secret_id) == (
            "source-runtime-key-must-not-rescue-restore"
        )
        with pytest.raises(SecretDecryptionError):
            recovery_store.read(session, tenant.tenant_id, secret_id)


def test_master_key_provider_rejects_placeholder_wrong_length_and_bad_keyring() -> None:
    placeholder = EnvironmentMasterKeyProvider(
        {"SECRETSTORE_MASTER_KEY": "replace-with-32-byte-base64url-key"}
    )
    with pytest.raises(SecretConfigurationError):
        placeholder.get_key("v1")

    short = EnvironmentMasterKeyProvider(
        {
            "SECRETSTORE_MASTER_KEY": base64.urlsafe_b64encode(b"too-short").decode("ascii"),
            "SECRETSTORE_KEY_VERSION": "v1",
        }
    )
    with pytest.raises(SecretConfigurationError):
        short.get_key("v1")

    malformed_keyring = EnvironmentMasterKeyProvider(
        {
            "SECRETSTORE_MASTER_KEY": encoded_key(1),
            "SECRETSTORE_KEY_VERSION": "v2",
            "SECRETSTORE_PREVIOUS_KEYS_JSON": "not-json",
        }
    )
    with pytest.raises(SecretConfigurationError):
        malformed_keyring.get_key("v1")

    current = encoded_key(2)
    previous = encoded_key(1)
    rotated = EnvironmentMasterKeyProvider(
        {
            "SECRETSTORE_MASTER_KEY": current,
            "SECRETSTORE_KEY_VERSION": "v2",
            "SECRETSTORE_PREVIOUS_KEYS_JSON": json.dumps({"v1": previous}),
        }
    )
    assert rotated.available_key_versions() == ("v2", "v1")

    for invalid_environment in (
        {
            "SECRETSTORE_MASTER_KEY": current,
            "SECRETSTORE_KEY_VERSION": "bad.version",
        },
        {
            "SECRETSTORE_MASTER_KEY": current,
            "SECRETSTORE_KEY_VERSION": "v2",
            "SECRETSTORE_PREVIOUS_KEYS_JSON": json.dumps({"v2": previous}),
        },
        {
            "SECRETSTORE_MASTER_KEY": current,
            "SECRETSTORE_KEY_VERSION": "v2",
            "SECRETSTORE_PREVIOUS_KEYS_JSON": '{"v1":"first","v1":"second"}',
        },
    ):
        with pytest.raises(SecretConfigurationError):
            EnvironmentMasterKeyProvider(invalid_environment).available_key_versions()


def test_previous_keyring_rejects_oversized_recursive_or_non_string_json() -> None:
    base = {
        "SECRETSTORE_MASTER_KEY": encoded_key(2),
        "SECRETSTORE_KEY_VERSION": "v2",
    }
    recursive_json = '{"v1":' + ("[" * 1_200) + "0" + ("]" * 1_200) + "}"
    cases: tuple[object, ...] = (
        " " * 8_193,
        recursive_json,
        42,
    )

    for raw in cases:
        provider = EnvironmentMasterKeyProvider(
            {**base, "SECRETSTORE_PREVIOUS_KEYS_JSON": raw}  # type: ignore[dict-item]
        )
        with pytest.raises(SecretConfigurationError):
            provider.available_key_versions()
