from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip(
        "database integration tests require RUN_DATABASE_INTEGRATION=1",
        allow_module_level=True,
    )

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")

from app import line_webhook_adapter as line_webhook_module
from app.auth import ExternalIdentity
from app.context_services import AIBoxIdentityContext
from app.line_account_link_service import (
    LineAccountLinkCompletion,
    LineAccountLinkCompletionStatus,
    LineAccountLinkError,
    LineAccountLinkErrorCode,
    LineAccountLinkService,
    VerifiedLineAccountLinkHandoff,
    VerifiedLineAccountLinkRedirect,
)
from app.line_messaging_adapter import LineMessagingError
from app.line_webhook_adapter import (
    LineWebhookAdapter,
    LineWebhookAdapterError,
    LineWebhookErrorCode,
    ParsedLineSignature,
    parse_line_signature_headers,
)
from app.models import (
    Event,
    IdentityLink,
    LineAccountLinkSession,
    LineChannelBinding,
    Tenant,
    TenantMembership,
    User,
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
NOW = datetime(2026, 8, 31, 15, 0, tzinfo=timezone.utc)
CHANNEL_SECRET = "channel-secret-without-normalization"
DESTINATION = f"U{1:032x}"
LINE_USER = f"U{2:032x}"
RAW_NONCE = "N" * 43


@pytest.fixture(autouse=True)
def clean_database() -> None:
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))


def insert_secret(
    session: Session,
    tenant_id: uuid.UUID,
    secret_type: str,
    *,
    status: str = "ACTIVE",
) -> uuid.UUID:
    secret_id = uuid.uuid4()
    session.execute(
        secret_records.insert().values(
            secret_id=secret_id,
            tenant_id=tenant_id,
            secret_type=secret_type,
            status=status,
            key_version="v1",
            ciphertext=b"fixture",
            data_nonce=b"fixture",
            wrapped_dek=b"fixture",
            wrap_nonce=b"fixture",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    return secret_id


def seed_binding(
    session: Session,
) -> tuple[Tenant, LineChannelBinding, uuid.UUID]:
    tenant = Tenant(name="Tenant A", status="ACTIVE")
    session.add(tenant)
    session.flush()
    channel_secret_ref = insert_secret(
        session,
        tenant.tenant_id,
        "LINE_CHANNEL_SECRET",
    )
    access_token_ref = insert_secret(
        session,
        tenant.tenant_id,
        "LINE_CHANNEL_ACCESS_TOKEN",
    )
    binding = LineChannelBinding(
        tenant_id=tenant.tenant_id,
        line_provider_id="provider-a",
        line_channel_id="channel-a",
        line_destination=DESTINATION,
        channel_secret_ref=channel_secret_ref,
        channel_access_token_ref=access_token_ref,
        status="ACTIVE",
        last_validated_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )
    session.add(binding)
    session.commit()
    return tenant, binding, channel_secret_ref


def account_link_body(
    *,
    destination: str = DESTINATION,
    nonce: str = RAW_NONCE,
    line_user_id: str = LINE_USER,
    reply_token: object = "request-memory-token",
) -> bytes:
    event: dict[str, object] = {
        "type": "accountLink",
        "source": {"type": "user", "userId": line_user_id},
        "link": {"result": "ok", "nonce": nonce},
    }
    if reply_token is not None:
        event["replyToken"] = reply_token
    return json.dumps(
        {"destination": destination, "events": [event]},
        separators=(",", ":"),
    ).encode("utf-8")


def account_link_batch_body(events: list[object]) -> bytes:
    return json.dumps(
        {"destination": DESTINATION, "events": events},
        separators=(",", ":"),
    ).encode("utf-8")


def success_event(raw_nonce: str, line_user_id: str) -> dict[str, object]:
    return {
        "type": "accountLink",
        "replyToken": "request-memory-token",
        "source": {"type": "user", "userId": line_user_id},
        "link": {"result": "ok", "nonce": raw_nonce},
    }


def text_event(
    *, text: str = "保固多久？", redelivery: bool = False
) -> dict[str, object]:
    return {
        "type": "message",
        "source": {"type": "user", "userId": LINE_USER},
        "message": {"type": "text", "text": text},
        "replyToken": "request-memory-token",
        "deliveryContext": {"isRedelivery": redelivery},
        "webhookEventId": "not-product-authority",
    }


def parsed_signature(body: bytes, secret: str = CHANNEL_SECRET):
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    return parse_line_signature_headers([base64.b64encode(digest).decode("ascii")])


class RecordingSecretStore:
    def __init__(self, value: str = CHANNEL_SECRET, error: Exception | None = None):
        self.value = value
        self.error = error
        self.read_calls: list[tuple[uuid.UUID, uuid.UUID, bool]] = []

    def read(
        self,
        session: Session,
        tenant_id: uuid.UUID,
        secret_id: uuid.UUID,
    ) -> str:
        self.read_calls.append((tenant_id, secret_id, session.in_transaction()))
        if self.error is not None:
            raise self.error
        return self.value


class RefMappedSecretStore:
    def __init__(self, values: dict[uuid.UUID, str]) -> None:
        self.values = values
        self.read_calls: list[tuple[uuid.UUID, uuid.UUID, bool]] = []

    def read(
        self,
        session: Session,
        tenant_id: uuid.UUID,
        secret_id: uuid.UUID,
    ) -> str:
        self.read_calls.append((tenant_id, secret_id, session.in_transaction()))
        return self.values[secret_id]


class SequencedSecretStore:
    def __init__(self, values: list[str]) -> None:
        self._values = iter(values)
        self.read_calls: list[tuple[uuid.UUID, uuid.UUID, bool]] = []

    def read(
        self,
        session: Session,
        tenant_id: uuid.UUID,
        secret_id: uuid.UUID,
    ) -> str:
        self.read_calls.append((tenant_id, secret_id, session.in_transaction()))
        return next(self._values)


class RecordingCompletionService:
    def __init__(
        self,
        *,
        idempotent: bool = False,
        linked_account_display_name: str | None = "User A",
    ) -> None:
        self.events: list[object] = []
        self.transaction_states: list[bool] = []
        self.idempotent = idempotent
        self.linked_account_display_name = linked_account_display_name

    def complete(self, db: Session, *, event: object) -> LineAccountLinkCompletion:
        self.transaction_states.append(db.in_transaction())
        self.events.append(event)
        return LineAccountLinkCompletion(
            status=LineAccountLinkCompletionStatus.LINKED,
            identity_link_id=uuid.uuid4(),
            idempotent=self.idempotent,
            linked_account_display_name=self.linked_account_display_name,
        )


class SequencedCompletionService(RecordingCompletionService):
    def __init__(self, errors: list[LineAccountLinkError | None]) -> None:
        super().__init__()
        self._errors = iter(errors)

    def complete(self, db: Session, *, event: object) -> object:
        result = super().complete(db, event=event)
        error = next(self._errors)
        if error is not None:
            raise error
        return result


class RecordingMessageProcessor:
    def __init__(self, order: list[str] | None = None) -> None:
        self.calls: list[dict[str, object]] = []
        self.order = order

    def process(self, db: Session, **kwargs: object) -> bool:
        if self.order is not None:
            self.order.append("message")
        self.calls.append({"in_transaction": db.in_transaction(), **kwargs})
        return True


class RecordingAccountLinkInitiator:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def process(self, db: Session, **kwargs: object) -> bool:
        self.calls.append({"in_transaction": db.in_transaction(), **kwargs})
        return kwargs["event"].question == "連結帳號"


class RecordingAccountLinkSuccessReplier:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, object]] = []

    def reply_account_link_success(self, db: Session, **kwargs: object) -> None:
        self.calls.append({"in_transaction": db.in_transaction(), **kwargs})
        if self.error is not None:
            raise self.error


def test_resolver_reads_only_exact_typed_secret_and_closes_transaction() -> None:
    store = RecordingSecretStore()
    completer = RecordingCompletionService()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant, binding, secret_ref = seed_binding(session)
        tenant_id = tenant.tenant_id
        body = account_link_body()

        receipt = LineWebhookAdapter(
            secret_store=store,
            account_link_service=completer,
            trace_id_factory=lambda: "a" * 32,
        ).process(
            session,
            binding_id=binding.binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )

    assert receipt.processed_account_links == 1
    assert receipt.ignored_events == 0
    assert store.read_calls == [(tenant_id, secret_ref, True)]
    assert completer.transaction_states == [False]
    assert len(completer.events) == 1


def test_fresh_link_completion_replies_once_with_verified_binding_context() -> None:
    store = RecordingSecretStore()
    completer = RecordingCompletionService()
    replier = RecordingAccountLinkSuccessReplier()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant, binding, _secret_ref = seed_binding(session)
        tenant_id = tenant.tenant_id
        binding_id = binding.binding_id
        body = account_link_body()

        receipt = LineWebhookAdapter(
            secret_store=store,
            account_link_service=completer,
            account_link_success_replier=replier,
            trace_id_factory=lambda: "a" * 32,
        ).process(
            session,
            binding_id=binding.binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )

    assert receipt.processed_account_links == 1
    assert len(replier.calls) == 1
    assert replier.calls[0] == {
        "in_transaction": False,
        "tenant_id": tenant_id,
        "binding_id": binding_id,
        "reply_token": "request-memory-token",
        "account_display_name": "User A",
    }


def test_known_line_reply_failure_does_not_request_webhook_redelivery() -> None:
    replier = RecordingAccountLinkSuccessReplier(error=LineMessagingError())
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)
        body = account_link_body()

        receipt = LineWebhookAdapter(
            secret_store=RecordingSecretStore(),
            account_link_service=RecordingCompletionService(),
            account_link_success_replier=replier,
        ).process(
            session,
            binding_id=binding.binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )

    assert receipt.processed_account_links == 1
    assert len(replier.calls) == 1


@pytest.mark.parametrize("reply_token", [None, "", 7, "x" * 256])
def test_unusable_reply_token_never_blocks_link_or_sends_success(
    reply_token: object,
) -> None:
    completer = RecordingCompletionService()
    replier = RecordingAccountLinkSuccessReplier()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)
        body = account_link_body(reply_token=reply_token)

        receipt = LineWebhookAdapter(
            secret_store=RecordingSecretStore(),
            account_link_service=completer,
            account_link_success_replier=replier,
        ).process(
            session,
            binding_id=binding.binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )

    assert receipt.processed_account_links == 1
    assert len(completer.events) == 1
    assert replier.calls == []


def test_idempotent_completion_never_sends_success_reply() -> None:
    replier = RecordingAccountLinkSuccessReplier()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)
        body = account_link_body()

        receipt = LineWebhookAdapter(
            secret_store=RecordingSecretStore(),
            account_link_service=RecordingCompletionService(
                idempotent=True,
                linked_account_display_name=None,
            ),
            account_link_success_replier=replier,
        ).process(
            session,
            binding_id=binding.binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )

    assert receipt.processed_account_links == 1
    assert replier.calls == []


def test_hmac_verification_holds_binding_and_secret_transaction_until_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RecordingSecretStore()
    completer = RecordingCompletionService()
    observed_transactions: list[bool] = []
    original_verify = line_webhook_module.verify_line_webhook_signature

    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)
        body = account_link_body()

        def inspect_transaction(
            raw_body: bytes,
            channel_secret: str,
            signature: ParsedLineSignature,
        ) -> None:
            observed_transactions.append(session.in_transaction())
            original_verify(raw_body, channel_secret, signature)

        monkeypatch.setattr(
            line_webhook_module,
            "verify_line_webhook_signature",
            inspect_transaction,
        )
        LineWebhookAdapter(
            secret_store=store,
            account_link_service=completer,
        ).process(
            session,
            binding_id=binding.binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )

    assert observed_transactions == [True]
    assert completer.transaction_states == [False]


def test_first_strict_signature_valid_webhook_activates_provisioning_without_processing_events() -> None:
    store = RecordingSecretStore()
    completer = RecordingCompletionService()
    messages = RecordingMessageProcessor()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant, binding, _secret_ref = seed_binding(session)
        binding.status = "PROVISIONING"
        binding.last_validated_at = None
        session.commit()
        body = account_link_batch_body([text_event(), success_event(RAW_NONCE, LINE_USER)])

        receipt = LineWebhookAdapter(
            secret_store=store,
            account_link_service=completer,
            message_processor=messages,
        ).process(
            session,
            binding_id=binding.binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )

        session.refresh(binding)
        event = session.scalar(
            select(Event).where(
                Event.event_type == "line_channel.webhook_validated",
                Event.resource_id == str(binding.binding_id),
            )
        )
        assert binding.status == "ACTIVE"
        assert binding.last_validated_at is not None
        assert receipt.processed_account_links == 0
        assert receipt.processed_messages == 0
        assert completer.events == []
        assert messages.calls == []
        assert event.payload == {"result": "ACTIVE"}
        assert str(tenant.tenant_id) not in str(event.payload)


def test_late_activation_commit_failure_rolls_back_status_timestamp_and_audit() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)
        binding.status = "PROVISIONING"
        binding.last_validated_at = None
        original_validated_at = binding.last_validated_at
        binding_id = binding.binding_id
        session.commit()

    class FlushThenFailCommitSession(Session):
        def commit(self) -> None:
            self.flush()
            raise RuntimeError("late activation commit failure")

    body = account_link_batch_body([text_event()])
    with FlushThenFailCommitSession(
        ENGINE,
        autoflush=False,
        expire_on_commit=False,
    ) as session:
        with pytest.raises(LineWebhookAdapterError) as exc_info:
            LineWebhookAdapter(
                secret_store=RecordingSecretStore(),
                message_processor=RecordingMessageProcessor(),
            ).process(
                session,
                binding_id=binding_id,
                raw_body=body,
                signature=parsed_signature(body),
            )
        assert exc_info.value.code is LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
        assert not session.in_transaction()

    with Session(ENGINE) as session:
        binding = session.get(LineChannelBinding, binding_id)
        assert binding.status == "PROVISIONING"
        assert binding.last_validated_at == original_validated_at
        assert session.scalar(
            select(Event.event_id).where(
                Event.event_type == "line_channel.webhook_validated",
                Event.resource_id == str(binding_id),
            )
        ) is None


@pytest.mark.parametrize("concurrent_status", ["PROVISIONING", "ACTIVE"])
def test_provisioning_activation_rejects_same_plaintext_under_a_new_secret_ref(
    monkeypatch: pytest.MonkeyPatch,
    concurrent_status: str,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant, binding, original_secret_ref = seed_binding(session)
        binding.status = "PROVISIONING"
        binding.last_validated_at = None
        replacement_secret_ref = insert_secret(
            session,
            tenant.tenant_id,
            "LINE_CHANNEL_SECRET",
        )
        tenant_id = tenant.tenant_id
        binding_id = binding.binding_id
        session.commit()

    store = RefMappedSecretStore(
        {
            original_secret_ref: CHANNEL_SECRET,
            replacement_secret_ref: CHANNEL_SECRET,
        }
    )
    barrier = threading.Barrier(2)
    worker_errors: list[BaseException] = []
    concurrent_validated_at = (
        datetime(2026, 1, 1, tzinfo=timezone.utc)
        if concurrent_status == "ACTIVE"
        else None
    )

    def replace_secret_ref() -> None:
        try:
            barrier.wait(timeout=5)
            with Session(ENGINE) as session:
                session.execute(
                    update(LineChannelBinding)
                    .where(LineChannelBinding.binding_id == binding_id)
                        .values(
                            channel_secret_ref=replacement_secret_ref,
                            status=concurrent_status,
                            last_validated_at=concurrent_validated_at,
                        )
                )
                session.commit()
            barrier.wait(timeout=5)
        except BaseException as exc:  # noqa: BLE001 - surfaced in the test thread
            worker_errors.append(exc)

    original_parse = line_webhook_module._parse_line_webhook_payload

    def parse_after_concurrent_ref_change(*args: object, **kwargs: object):
        parsed = original_parse(*args, **kwargs)
        barrier.wait(timeout=5)
        barrier.wait(timeout=5)
        return parsed

    monkeypatch.setattr(
        line_webhook_module,
        "_parse_line_webhook_payload",
        parse_after_concurrent_ref_change,
    )
    worker = threading.Thread(target=replace_secret_ref)
    worker.start()
    body = account_link_batch_body([text_event()])
    try:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
            with pytest.raises(LineWebhookAdapterError) as exc_info:
                LineWebhookAdapter(secret_store=store).process(
                    session,
                    binding_id=binding_id,
                    raw_body=body,
                    signature=parsed_signature(body),
                )
            assert exc_info.value.code is LineWebhookErrorCode.UNAVAILABLE
            assert not session.in_transaction()
    finally:
        worker.join(timeout=5)

    assert not worker.is_alive()
    assert worker_errors == []
    assert [call[1] for call in store.read_calls] == [original_secret_ref]
    with Session(ENGINE) as session:
        binding = session.get(LineChannelBinding, binding_id)
        assert binding.tenant_id == tenant_id
        assert binding.channel_secret_ref == replacement_secret_ref
        assert binding.status == concurrent_status
        assert binding.last_validated_at == concurrent_validated_at
        assert session.scalar(
            select(Event.event_id).where(
                Event.event_type == "line_channel.webhook_validated",
                Event.resource_id == str(binding_id),
            )
        ) is None


def test_concurrent_active_early_return_reverifies_same_ref_and_raw_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, secret_ref = seed_binding(session)
        binding.status = "PROVISIONING"
        binding.last_validated_at = None
        binding_id = binding.binding_id
        session.commit()

    store = SequencedSecretStore(
        [CHANNEL_SECRET, "concurrently-replaced-secret-plaintext"]
    )
    barrier = threading.Barrier(2)
    worker_errors: list[BaseException] = []
    concurrent_validated_at = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def activate_concurrently() -> None:
        try:
            barrier.wait(timeout=5)
            with Session(ENGINE) as session:
                session.execute(
                    update(LineChannelBinding)
                    .where(LineChannelBinding.binding_id == binding_id)
                    .values(
                        status="ACTIVE",
                        last_validated_at=concurrent_validated_at,
                    )
                )
                session.commit()
            barrier.wait(timeout=5)
        except BaseException as exc:  # noqa: BLE001 - surfaced in the test thread
            worker_errors.append(exc)

    original_parse = line_webhook_module._parse_line_webhook_payload

    def parse_after_concurrent_activation(*args: object, **kwargs: object):
        parsed = original_parse(*args, **kwargs)
        barrier.wait(timeout=5)
        barrier.wait(timeout=5)
        return parsed

    monkeypatch.setattr(
        line_webhook_module,
        "_parse_line_webhook_payload",
        parse_after_concurrent_activation,
    )
    worker = threading.Thread(target=activate_concurrently)
    worker.start()
    body = account_link_batch_body([text_event()])
    try:
        with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
            with pytest.raises(LineWebhookAdapterError) as exc_info:
                LineWebhookAdapter(secret_store=store).process(
                    session,
                    binding_id=binding_id,
                    raw_body=body,
                    signature=parsed_signature(body),
                )
            assert exc_info.value.code is LineWebhookErrorCode.UNAUTHORIZED
            assert not session.in_transaction()
    finally:
        worker.join(timeout=5)

    assert not worker.is_alive()
    assert worker_errors == []
    assert [call[1] for call in store.read_calls] == [secret_ref, secret_ref]
    with Session(ENGINE) as session:
        binding = session.get(LineChannelBinding, binding_id)
        assert binding.status == "ACTIVE"
        assert binding.last_validated_at == concurrent_validated_at
        assert session.scalar(
            select(Event.event_id).where(
                Event.event_type == "line_channel.webhook_validated",
                Event.resource_id == str(binding_id),
            )
        ) is None


@pytest.mark.parametrize("failure", ["signature", "payload"])
def test_provisioning_never_activates_on_invalid_signature_or_strict_payload(failure: str) -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)
        binding.status = "PROVISIONING"
        binding.last_validated_at = None
        session.commit()
        body = account_link_body(destination="U" + "f" * 32) if failure == "payload" else account_link_body()
        signature = parsed_signature(body, "wrong-secret") if failure == "signature" else parsed_signature(body)

        with pytest.raises(LineWebhookAdapterError):
            LineWebhookAdapter(secret_store=RecordingSecretStore()).process(
                session,
                binding_id=binding.binding_id,
                raw_body=body,
                signature=signature,
            )

        session.rollback()
        current = session.get(LineChannelBinding, binding.binding_id)
        assert current.status == "PROVISIONING"
        assert current.last_validated_at is None
        assert session.scalar(
            select(Event.event_id).where(Event.event_type == "line_channel.webhook_validated")
        ) is None


def test_provisioning_resolver_requires_both_distinct_same_tenant_active_typed_secrets() -> None:
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)
        binding.status = "PROVISIONING"
        binding.last_validated_at = None
        session.execute(
            update(secret_records)
            .where(secret_records.c.secret_id == binding.channel_access_token_ref)
            .values(secret_type="LINE_CHANNEL_SECRET")
        )
        session.commit()
        body = account_link_body()
        with pytest.raises(LineWebhookAdapterError) as exc_info:
            LineWebhookAdapter(secret_store=RecordingSecretStore()).process(
                session,
                binding_id=binding.binding_id,
                raw_body=body,
                signature=parsed_signature(body),
            )
        assert exc_info.value.code is LineWebhookErrorCode.UNAVAILABLE
        session.rollback()
        assert session.get(LineChannelBinding, binding.binding_id).last_validated_at is None


def test_unexpected_hmac_runtime_failure_releases_all_row_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RecordingSecretStore()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)
        body = account_link_body()

        def fail_hmac(*args: object, **kwargs: object) -> None:
            assert session.in_transaction()
            raise RuntimeError("crypto backend path=/secret")

        monkeypatch.setattr(
            line_webhook_module,
            "verify_line_webhook_signature",
            fail_hmac,
        )
        with pytest.raises(LineWebhookAdapterError) as exc_info:
            LineWebhookAdapter(secret_store=store).process(
                session,
                binding_id=binding.binding_id,
                raw_body=body,
                signature=parsed_signature(body),
            )

        assert exc_info.value.code is LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
        assert "crypto" not in str(exc_info.value)
        assert "/secret" not in str(exc_info.value)
        assert not session.in_transaction()


@pytest.mark.parametrize(
    "invalid_state",
    ["tenant", "binding", "secret", "secret_type"],
)
def test_resolver_fails_closed_before_secret_read_for_inactive_or_wrong_type(
    invalid_state: str,
) -> None:
    store = RecordingSecretStore()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant, binding, secret_ref = seed_binding(session)
        if invalid_state == "tenant":
            tenant.status = "DISABLED"
        elif invalid_state == "binding":
            binding.status = "RETIRED"
        elif invalid_state == "secret":
            session.execute(
                update(secret_records)
                .where(secret_records.c.secret_id == secret_ref)
                .values(status="REVOKED")
            )
        else:
            session.execute(
                update(secret_records)
                .where(secret_records.c.secret_id == secret_ref)
                .values(secret_type="LINE_CHANNEL_ACCESS_TOKEN")
            )
        session.commit()
        body = account_link_body()

        with pytest.raises(LineWebhookAdapterError) as exc_info:
            LineWebhookAdapter(secret_store=store).process(
                session,
                binding_id=binding.binding_id,
                raw_body=body,
                signature=parsed_signature(body),
            )

        assert exc_info.value.code is LineWebhookErrorCode.UNAVAILABLE
        assert not session.in_transaction()
    assert store.read_calls == []


def test_secret_store_failure_is_retryable_and_transaction_is_closed() -> None:
    store = RecordingSecretStore(
        error=RuntimeError("master key path=/secret password=do-not-leak")
    )
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)
        body = account_link_body()

        with pytest.raises(LineWebhookAdapterError) as exc_info:
            LineWebhookAdapter(secret_store=store).process(
                session,
                binding_id=binding.binding_id,
                raw_body=body,
                signature=parsed_signature(body),
            )

        assert exc_info.value.code is LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
        assert "password" not in str(exc_info.value)
        assert "/secret" not in str(exc_info.value)
        assert not session.in_transaction()


def test_unverified_destination_never_selects_or_scans_another_secret() -> None:
    store = RecordingSecretStore()
    completer = RecordingCompletionService()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant, binding, secret_ref = seed_binding(session)
        tenant_id = tenant.tenant_id
        body = account_link_body(destination=f"U{99:032x}")

        with pytest.raises(LineWebhookAdapterError) as exc_info:
            LineWebhookAdapter(
                secret_store=store,
                account_link_service=completer,
            ).process(
                session,
                binding_id=binding.binding_id,
                raw_body=body,
                signature=parsed_signature(body),
            )

        assert exc_info.value.code is LineWebhookErrorCode.INVALID_REQUEST
    assert store.read_calls == [(tenant_id, secret_ref, True)]
    assert completer.events == []


def test_adapter_completes_existing_product_session_without_sensitive_event_data() -> (
    None
):
    store = RecordingSecretStore()
    replier = RecordingAccountLinkSuccessReplier()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant, binding, _secret_ref = seed_binding(session)
        user = User(primary_display_name="User A", status="ACTIVE")
        session.add(user)
        session.flush()
        membership = TenantMembership(
            tenant_id=tenant.tenant_id,
            user_id=user.user_id,
            membership_status="ACTIVE",
        )
        session.add(membership)
        session.commit()
        context = AIBoxIdentityContext(
            external_identity=ExternalIdentity(
                provider="KEYCLOAK",
                issuer="https://identity.example.test/realms/aibox",
                subject="user-a",
                username="user-a",
                email=None,
                assurance="STANDARD",
            ),
            user=user,
            membership=membership,
            tenant=tenant,
            roles=[],
        )
        link_service = LineAccountLinkService(
            clock=lambda: NOW,
            nonce_factory=lambda byte_count: RAW_NONCE,
        )
        handoff_digest = hashlib.sha256(
            b"webhook-integration-handoff"
        ).hexdigest()
        challenge = link_service.start(
            session,
            context=context,
            handoff=VerifiedLineAccountLinkHandoff(
                binding_id=binding.binding_id,
                handoff_digest=handoff_digest,
                capsule_expires_at=NOW + timedelta(minutes=5),
                provider_deadline=NOW + timedelta(minutes=5, seconds=30),
            ),
        )
        link_service.mark_redirect_committed(
            session,
            redirect=VerifiedLineAccountLinkRedirect(
                link_session_id=challenge.link_session_id,
                binding_id=binding.binding_id,
                handoff_digest=handoff_digest,
                raw_nonce=challenge.raw_nonce,
                ticket_expires_at=NOW + timedelta(seconds=60),
                official_location=(
                    "https://access.line.me/dialog/bot/accountLink"
                    f"?linkToken=fixture-token&nonce={challenge.raw_nonce}"
                ),
            ),
        )
        body = account_link_body(nonce=challenge.raw_nonce)

        adapter = LineWebhookAdapter(
            secret_store=store,
            account_link_service=link_service,
            account_link_success_replier=replier,
            trace_id_factory=lambda: "b" * 32,
        )
        receipt = adapter.process(
            session,
            binding_id=binding.binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )
        duplicate_receipt = adapter.process(
            session,
            binding_id=binding.binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )

        link_session = session.get(LineAccountLinkSession, challenge.link_session_id)
        linked_event = session.scalar(
            select(Event).where(Event.event_type == "identity.linked")
        )
        assert receipt.processed_account_links == 1
        assert duplicate_receipt.processed_account_links == 1
        assert link_session is not None and link_session.status == "CONSUMED"
        assert session.scalar(select(func.count(IdentityLink.identity_link_id))) == 1
        assert linked_event is not None
        assert len(replier.calls) == 1
        assert replier.calls[0]["tenant_id"] == tenant.tenant_id
        assert replier.calls[0]["binding_id"] == binding.binding_id
        assert replier.calls[0]["reply_token"] == "request-memory-token"
        assert replier.calls[0]["account_display_name"] == "User A"
        serialized_event = json.dumps(linked_event.payload, default=str)
        for sensitive in (
            CHANNEL_SECRET,
            challenge.raw_nonce,
            LINE_USER,
            DESTINATION,
        ):
            assert sensitive not in serialized_event


def test_unknown_binding_is_uniform_unavailable_and_does_not_read_secret() -> None:
    store = RecordingSecretStore()
    body = account_link_body()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        seed_binding(session)

        with pytest.raises(LineWebhookAdapterError) as exc_info:
            LineWebhookAdapter(secret_store=store).process(
                session,
                binding_id=uuid.uuid4(),
                raw_body=body,
                signature=parsed_signature(body),
            )

        assert exc_info.value.code is LineWebhookErrorCode.UNAVAILABLE
        assert not session.in_transaction()
    assert store.read_calls == []


def test_later_malformed_event_prevents_every_product_mutation() -> None:
    store = RecordingSecretStore()
    completer = RecordingCompletionService()
    body = account_link_batch_body(
        [
            success_event("A" * 43, f"U{10:032x}"),
            {
                "type": "accountLink",
                "source": {"type": "group", "userId": f"U{11:032x}"},
                "link": {"result": "ok", "nonce": "B" * 43},
            },
        ]
    )
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)

        with pytest.raises(LineWebhookAdapterError) as exc_info:
            LineWebhookAdapter(
                secret_store=store,
                account_link_service=completer,
            ).process(
                session,
                binding_id=binding.binding_id,
                raw_body=body,
                signature=parsed_signature(body),
            )

    assert exc_info.value.code is LineWebhookErrorCode.INVALID_REQUEST
    assert completer.events == []


@pytest.mark.parametrize(
    "business_code",
    [
        LineAccountLinkErrorCode.EXPIRED,
        LineAccountLinkErrorCode.SUBJECT_CONFLICT,
        LineAccountLinkErrorCode.INACTIVE_CONTEXT,
        LineAccountLinkErrorCode.INVALID_OR_REPLAYED,
    ],
)
def test_durable_business_outcome_continues_to_later_event(
    business_code: LineAccountLinkErrorCode,
) -> None:
    store = RecordingSecretStore()
    completer = SequencedCompletionService([LineAccountLinkError(business_code), None])
    body = account_link_batch_body(
        [
            success_event("A" * 43, f"U{10:032x}"),
            success_event("B" * 43, f"U{11:032x}"),
        ]
    )
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)

        receipt = LineWebhookAdapter(
            secret_store=store,
            account_link_service=completer,
            trace_id_factory=iter(["a" * 32, "b" * 32]).__next__,
        ).process(
            session,
            binding_id=binding.binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )

    assert receipt.processed_account_links == 2
    assert len(completer.events) == 2


def test_persistence_failure_stops_batch_and_is_retryable() -> None:
    store = RecordingSecretStore()
    body = account_link_batch_body(
        [
            success_event("A" * 43, f"U{10:032x}"),
            success_event("B" * 43, f"U{11:032x}"),
            success_event("C" * 43, f"U{12:032x}"),
        ]
    )
    first_completer = SequencedCompletionService(
        [None, LineAccountLinkError(LineAccountLinkErrorCode.PERSISTENCE)]
    )
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)

        with pytest.raises(LineWebhookAdapterError) as exc_info:
            LineWebhookAdapter(
                secret_store=store,
                account_link_service=first_completer,
                trace_id_factory=iter(["a" * 32, "b" * 32, "c" * 32]).__next__,
            ).process(
                session,
                binding_id=binding.binding_id,
                raw_body=body,
                signature=parsed_signature(body),
            )

        assert exc_info.value.code is LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
        assert len(first_completer.events) == 2

        retry_completer = SequencedCompletionService([None, None, None])
        receipt = LineWebhookAdapter(
            secret_store=store,
            account_link_service=retry_completer,
            trace_id_factory=iter(["d" * 32, "e" * 32, "f" * 32]).__next__,
        ).process(
            session,
            binding_id=binding.binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )

    assert receipt.processed_account_links == 3
    assert len(retry_completer.events) == 3


def test_oversize_body_is_rejected_before_database_or_secret_access() -> None:
    store = RecordingSecretStore()
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        with pytest.raises(LineWebhookAdapterError) as exc_info:
            LineWebhookAdapter(secret_store=store).process(
                session,
                binding_id=uuid.uuid4(),
                raw_body=b"x" * (256 * 1024 + 1),
                signature=parsed_signature(b"irrelevant"),
            )

        assert exc_info.value.code is LineWebhookErrorCode.PAYLOAD_TOO_LARGE
        assert not session.in_transaction()
    assert store.read_calls == []


def test_verified_binding_context_is_the_only_line_message_tenant_authority() -> None:
    store = RecordingSecretStore()
    processor = RecordingMessageProcessor()
    body = account_link_batch_body([text_event()])
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant, binding, _secret_ref = seed_binding(session)
        receipt = LineWebhookAdapter(
            secret_store=store,
            message_processor=processor,
        ).process(
            session,
            binding_id=binding.binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )

        assert receipt.processed_messages == 1
        assert receipt.processed_account_links == 0
        assert len(processor.calls) == 1
        call = processor.calls[0]
        assert call["tenant_id"] == tenant.tenant_id
        assert call["binding_id"] == binding.binding_id
        assert call["line_provider_id"] == "provider-a"
        assert call["in_transaction"] is False
        assert call["event"].question == "保固多久？"


def test_exact_link_command_is_initiated_before_normal_message_processing() -> None:
    store = RecordingSecretStore()
    initiator = RecordingAccountLinkInitiator()
    processor = RecordingMessageProcessor()
    body = account_link_batch_body([text_event(text="連結帳號")])
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        tenant, binding, _secret_ref = seed_binding(session)
        tenant_id = tenant.tenant_id
        binding_id = binding.binding_id
        receipt = LineWebhookAdapter(
            secret_store=store,
            account_link_initiator=initiator,
            message_processor=processor,
        ).process(
            session,
            binding_id=binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )

    assert receipt.processed_messages == 1
    assert processor.calls == []
    assert len(initiator.calls) == 1
    call = initiator.calls[0]
    assert call["tenant_id"] == tenant_id
    assert call["binding_id"] == binding_id
    assert call["line_provider_id"] == "provider-a"
    assert call["in_transaction"] is False


@pytest.mark.parametrize("text_value", [" 連結帳號", "連結帳號 ", "\t連結帳號\n"])
def test_nonexact_link_command_never_reaches_issuer(text_value: str) -> None:
    initiator = RecordingAccountLinkInitiator()
    processor = RecordingMessageProcessor()
    body = account_link_batch_body([text_event(text=text_value)])
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)
        receipt = LineWebhookAdapter(
            secret_store=RecordingSecretStore(),
            account_link_initiator=initiator,
            message_processor=processor,
        ).process(
            session,
            binding_id=binding.binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )

    assert receipt.processed_messages == 1
    assert initiator.calls == []
    assert len(processor.calls) == 1
    assert processor.calls[0]["event"].question == "連結帳號"


def test_exact_link_command_fails_closed_when_initiator_is_unavailable() -> None:
    processor = RecordingMessageProcessor()
    body = account_link_batch_body([text_event(text="連結帳號")])
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)
        with pytest.raises(LineWebhookAdapterError) as error:
            LineWebhookAdapter(
                secret_store=RecordingSecretStore(),
                message_processor=processor,
            ).process(
                session,
                binding_id=binding.binding_id,
                raw_body=body,
                signature=parsed_signature(body),
            )

    assert error.value.code == LineWebhookErrorCode.TEMPORARILY_UNAVAILABLE
    assert processor.calls == []


def test_line_redelivery_is_acknowledged_without_product_processing() -> None:
    processor = RecordingMessageProcessor()
    body = account_link_batch_body([text_event(redelivery=True)])
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)
        receipt = LineWebhookAdapter(
            secret_store=RecordingSecretStore(),
            message_processor=processor,
        ).process(
            session,
            binding_id=binding.binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )

    assert receipt.processed_messages == 0
    assert receipt.ignored_events == 1
    assert processor.calls == []


def test_text_message_is_processed_before_same_batch_account_link() -> None:
    order: list[str] = []
    processor = RecordingMessageProcessor(order)

    class OrderedCompleter(RecordingCompletionService):
        def complete(self, db: Session, *, event: object) -> object:
            order.append("account-link")
            return super().complete(db, event=event)

    body = account_link_batch_body(
        [success_event("A" * 43, LINE_USER), text_event()]
    )
    with Session(ENGINE, autoflush=False, expire_on_commit=False) as session:
        _tenant, binding, _secret_ref = seed_binding(session)
        receipt = LineWebhookAdapter(
            secret_store=RecordingSecretStore(),
            account_link_service=OrderedCompleter(),
            message_processor=processor,
            trace_id_factory=lambda: "a" * 32,
        ).process(
            session,
            binding_id=binding.binding_id,
            raw_body=body,
            signature=parsed_signature(body),
        )

    assert receipt.processed_messages == 1
    assert receipt.processed_account_links == 1
    assert order == ["message", "account-link"]
