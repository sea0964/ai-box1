"""Bounded direct tests for the Reminder-specific LINE Provider operation."""

from __future__ import annotations

import uuid
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from inspect import signature
from types import SimpleNamespace

import pytest
from linebot.v3.messaging.exceptions import ApiException
from urllib3 import PoolManager
from urllib3.response import HTTPResponse
from urllib3.util.retry import Retry
from urllib3.exceptions import MaxRetryError, NewConnectionError, ReadTimeoutError

import app.line_messaging_adapter as messaging
from app.secret_store import SecretNotFoundError


MARKER = datetime(2026, 10, 4, 9, tzinfo=timezone.utc)


class FakeCredentialSession:
    def __init__(self, tenant_id: uuid.UUID, binding_id: uuid.UUID, secret_ref: uuid.UUID):
        self.tenant_id = tenant_id
        self.binding_id = binding_id
        self.binding = SimpleNamespace(
            tenant_id=tenant_id,
            binding_id=binding_id,
            status="ACTIVE",
            line_provider_id="provider-123",
            line_channel_id="channel-456",
            channel_access_token_ref=secret_ref,
        )
        self.secret_ref = secret_ref
        self.credential_marker = MARKER
        self.scalar_calls = 0
        self.rollback_calls = 0
        self.close_calls = 0
        self.tenant_status = "ACTIVE"

    def get(self, model, identity):
        assert model is messaging.Tenant
        assert identity == self.tenant_id
        assert not self.close_calls
        return SimpleNamespace(status=self.tenant_status)

    def scalar(self, statement):
        assert not self.close_calls
        assert statement._for_update_arg is not None
        self.scalar_calls += 1
        parameters = tuple(statement.compile().params.values())
        if self.scalar_calls == 1:
            assert self.tenant_id in parameters
            assert self.binding_id in parameters
        else:
            assert self.tenant_id in parameters
            assert messaging._ACCESS_TOKEN_TYPE in parameters
            assert "ACTIVE" in parameters
        return self.binding if self.scalar_calls == 1 else (
            self.credential_marker if self.secret_ref is not None else None
        )

    def rollback(self):
        self.rollback_calls += 1

    def close(self):
        self.close_calls += 1


class FakeSecretStore:
    def __init__(self, token: str):
        self.token = token
        self.read_calls = 0
        self.read_refs = []

    def read(self, session, tenant_id, secret_ref):
        assert not session.close_calls
        self.read_calls += 1
        self.read_refs.append(secret_ref)
        return self.token


def valid_request():
    return messaging.ReminderLinePushRequest(
        tenant_id=uuid.uuid4(), binding_id=uuid.uuid4(),
        line_provider_id="provider-123", line_channel_id="channel-456",
        channel_access_token_ref=uuid.uuid4(),
        expected_credential_metadata_marker=MARKER,
        line_subject="U" + "a" * 32, body="保養提醒。", retry_key=uuid.uuid4(),
    )


def invoke_with_provider(monkeypatch, provider_result, *, request=None):
    request = request or valid_request()
    secret_ref = request.channel_access_token_ref
    session = FakeCredentialSession(request.tenant_id, request.binding_id, secret_ref)
    observed = []

    class FakeApiClient:
        def __init__(self, configuration):
            assert session.close_calls == 1

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    class FakeMessagingApi:
        def __init__(self, client):
            pass

        def push_message_with_http_info(self, push, **kwargs):
            observed.append((push, kwargs))
            if isinstance(provider_result, BaseException):
                raise provider_result
            return provider_result

    monkeypatch.setattr(messaging, "ApiClient", FakeApiClient)
    monkeypatch.setattr(messaging, "MessagingApi", FakeMessagingApi)
    adapter = messaging.LineMessagingAdapter(
        secret_store=FakeSecretStore("synthetic-test-token"),
        credential_session_factory=lambda: session,
    )
    return adapter.push_reminder(request), observed, session


def api_error(status, *, headers=None):
    error = ApiException(status=status, reason="synthetic-private-token must not escape")
    error.headers = headers or {}
    error.body = "synthetic-private-token and private request body"
    return error


def test_reminder_push_returns_accepted_after_closing_only_its_credential_session(monkeypatch):
    tenant_id, binding_id, secret_ref, retry_key = (uuid.uuid4() for _ in range(4))
    line_subject = "U" + "a" * 32
    session = FakeCredentialSession(tenant_id, binding_id, secret_ref)
    store = FakeSecretStore("synthetic-test-token")
    observed = {}
    request_id = str(uuid.uuid4())

    class FakeApiClient:
        def __init__(self, configuration):
            assert session.close_calls == 1
            observed["configured_token"] = configuration.access_token

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    class FakeMessagingApi:
        def __init__(self, client):
            pass

        def push_message_with_http_info(self, request, **kwargs):
            observed["request"] = request
            observed["kwargs"] = kwargs
            return SimpleNamespace(
                status_code=200,
                headers={"x-line-request-id": request_id},
                data=None,
                raw_data=None,
            )

    monkeypatch.setattr(messaging, "ApiClient", FakeApiClient)
    monkeypatch.setattr(messaging, "MessagingApi", FakeMessagingApi)
    request = messaging.ReminderLinePushRequest(
        tenant_id=tenant_id,
        binding_id=binding_id,
        line_provider_id="provider-123",
        line_channel_id="channel-456",
        channel_access_token_ref=secret_ref,
        expected_credential_metadata_marker=MARKER,
        line_subject=line_subject,
        body="明天保養設備。",
        retry_key=retry_key,
    )
    result = messaging.LineMessagingAdapter(
        secret_store=store,
        credential_session_factory=lambda: session,
    ).push_reminder(request)

    assert result.kind is messaging.ReminderLinePushKind.ACCEPTED
    assert result.http_status == 200
    assert result.request_id == request_id
    assert result.accepted_request_id is None
    assert observed["configured_token"] == "synthetic-test-token"
    assert observed["request"].to == line_subject
    assert observed["request"].messages[0].text == "明天保養設備。"
    assert observed["kwargs"]["x_line_retry_key"] == str(retry_key)
    assert observed["kwargs"]["_request_timeout"] == (3.0, 5.0)
    assert session.rollback_calls == 1 and session.close_calls == 1
    assert store.read_calls == 1


@pytest.mark.parametrize("override", [
    {"tenant_id": "not-a-uuid"},
    {"binding_id": "not-a-uuid"},
    {"line_provider_id": ""},
    {"line_provider_id": None},
    {"line_channel_id": ""},
    {"line_channel_id": None},
    {"channel_access_token_ref": "not-a-uuid"},
    {"retry_key": "not-a-uuid"},
    {"line_subject": "not-a-line-subject"},
    {"line_subject": ""},
    {"body": ""},
    {"body": " "},
    {"body": "a" * 5001},
    {"expected_credential_metadata_marker": datetime(2026, 10, 4)},
    {"expected_credential_metadata_marker": "2026-10-04T09:00:00Z"},
])
def test_invalid_reminder_push_request_is_rejected_before_credential_or_sdk(monkeypatch, override):
    calls = []
    monkeypatch.setattr(messaging, "ApiClient", lambda configuration: calls.append("SDK"))
    base = dict(
        tenant_id=uuid.uuid4(), binding_id=uuid.uuid4(),
        line_provider_id="provider-123", line_channel_id="channel-456",
        channel_access_token_ref=uuid.uuid4(),
        expected_credential_metadata_marker=MARKER,
        line_subject="U" + "a" * 32, body="保養提醒。", retry_key=uuid.uuid4(),
    )
    request = messaging.ReminderLinePushRequest(**(base | override))
    adapter = messaging.LineMessagingAdapter(
        secret_store=FakeSecretStore("synthetic-test-token"),
        credential_session_factory=lambda: calls.append("DB"),
    )

    result = adapter.push_reminder(request)

    assert result.kind is messaging.ReminderLinePushKind.INPUT_REJECTED
    assert result.reason == "INVALID_REQUEST"
    assert calls == []


def test_reminder_push_request_is_immutable_and_redacted():
    request = messaging.ReminderLinePushRequest(
        tenant_id=uuid.uuid4(), binding_id=uuid.uuid4(),
        line_provider_id="provider-123", line_channel_id="channel-456",
        channel_access_token_ref=uuid.uuid4(),
        expected_credential_metadata_marker=MARKER,
        line_subject="U" + "a" * 32, body="private reminder body",
        retry_key=uuid.uuid4(),
    )
    with pytest.raises(FrozenInstanceError):
        request.body = "changed"
    assert "private reminder body" not in repr(request)
    assert request.line_subject not in repr(request)


@pytest.mark.parametrize("changed_fact", [
    "line_provider_id", "line_channel_id", "channel_access_token_ref",
])
def test_reminder_push_rejects_changed_binding_facts_before_secret_or_sdk(monkeypatch, changed_fact):
    request = valid_request()
    session = FakeCredentialSession(
        request.tenant_id, request.binding_id, request.channel_access_token_ref,
    )
    setattr(
        session.binding, changed_fact,
        uuid.uuid4() if changed_fact == "channel_access_token_ref" else "different",
    )
    store = FakeSecretStore("synthetic-test-token")
    monkeypatch.setattr(messaging, "ApiClient", lambda config: pytest.fail("SDK must not run"))

    result = messaging.LineMessagingAdapter(
        secret_store=store, credential_session_factory=lambda: session,
    ).push_reminder(request)

    assert result.kind is messaging.ReminderLinePushKind.PERMISSION_REJECTED
    assert result.reason == "BINDING_CHANGED"
    assert session.scalar_calls == 1
    assert session.rollback_calls == session.close_calls == 1
    assert store.read_calls == 0


def test_reminder_push_rejects_credential_marker_drift_without_read_or_sdk(monkeypatch):
    request = valid_request()
    session = FakeCredentialSession(request.tenant_id, request.binding_id, request.channel_access_token_ref)
    session.credential_marker = MARKER.replace(second=1)
    store = FakeSecretStore("synthetic-test-token")
    monkeypatch.setattr(messaging, "ApiClient", lambda config: pytest.fail("SDK must not run"))
    result = messaging.LineMessagingAdapter(
        secret_store=store, credential_session_factory=lambda: session,
    ).push_reminder(request)
    assert result.kind is messaging.ReminderLinePushKind.CREDENTIAL_REJECTED
    assert result.reason == "CREDENTIAL_CHANGED"
    assert store.read_calls == 0
    assert session.rollback_calls == session.close_calls == 1


def test_reminder_push_disables_real_sdk_transport_retries(monkeypatch):
    request = valid_request()
    session = FakeCredentialSession(
        request.tenant_id, request.binding_id, request.channel_access_token_ref,
    )
    actual_pool_options = []

    def fake_network_edge(api, push, **kwargs):
        # Keep the real SDK Configuration, ApiClient and urllib3 PoolManager.
        pool = api.api_client.rest_client.pool_manager
        assert isinstance(pool, PoolManager)
        actual_pool_options.append(pool.connection_pool_kw.copy())
        return SimpleNamespace(status_code=200, headers={}, data=None, raw_data=None)

    monkeypatch.setattr(messaging.MessagingApi, "push_message_with_http_info", fake_network_edge)
    result = messaging.LineMessagingAdapter(
        secret_store=FakeSecretStore("synthetic-test-token"),
        credential_session_factory=lambda: session,
    ).push_reminder(request)

    assert result.kind is messaging.ReminderLinePushKind.ACCEPTED
    assert len(actual_pool_options) == 1
    retries = actual_pool_options[0].get("retries")
    assert isinstance(retries, Retry)
    assert retries.total is False


def test_reminder_push_valid_409_means_already_accepted(monkeypatch):
    accepted_id = str(uuid.uuid4())
    request_id = str(uuid.uuid4())
    result, observed, session = invoke_with_provider(
        monkeypatch,
        api_error(409, headers={
            "X-Line-Accepted-Request-Id": accepted_id,
            "x-line-request-id": request_id,
        }),
    )
    assert result.kind is messaging.ReminderLinePushKind.ALREADY_ACCEPTED
    assert result.http_status == 409
    assert result.accepted_request_id == accepted_id
    assert result.request_id == request_id
    assert len(observed) == 1 and session.close_calls == 1


@pytest.mark.parametrize("headers", [
    {},
    {"x-line-accepted-request-id": ""},
    {"x-line-accepted-request-id": "synthetic-private-token"},
])
def test_reminder_push_409_without_valid_acceptance_evidence_is_not_success(monkeypatch, headers):
    result, _, _ = invoke_with_provider(monkeypatch, api_error(409, headers=headers))
    assert result.kind is messaging.ReminderLinePushKind.PROVIDER_REJECTED
    assert result.http_status == 409
    assert result.accepted_request_id is None
    assert "synthetic-private-token" not in repr(result)


@pytest.mark.parametrize("error", [
    api_error(500),
    api_error(502),
    api_error(503),
    api_error(504),
    ReadTimeoutError(None, "/message/push", "synthetic-private-token"),
    NewConnectionError(None, "synthetic-private-token"),
])
def test_reminder_push_typed_5xx_or_transport_uncertainty_is_unknown_transient(monkeypatch, error):
    result, _, _ = invoke_with_provider(monkeypatch, error)
    assert result.kind is messaging.ReminderLinePushKind.UNKNOWN_TRANSIENT
    assert "synthetic-private-token" not in repr(result)
    assert "synthetic-private-token" not in str(result)


@pytest.mark.parametrize("status,kind", [
    (400, "INPUT_REJECTED"),
    (401, "CREDENTIAL_REJECTED"),
    (403, "PERMISSION_REJECTED"),
    (404, "PROVIDER_REJECTED"),
    (422, "INPUT_REJECTED"),
    (429, "PROVIDER_REJECTED"),
    (501, "PROVIDER_REJECTED"),
    (505, "PROVIDER_REJECTED"),
])
def test_reminder_push_deterministic_provider_rejection_does_not_retry(monkeypatch, status, kind):
    result, _, _ = invoke_with_provider(monkeypatch, api_error(status))
    assert result.kind.value == kind
    assert result.http_status == status
    assert "synthetic-private-token" not in repr(result)


def test_reminder_push_unexpected_programming_exception_is_loud_but_redacted(monkeypatch):
    with pytest.raises(Exception) as caught:
        invoke_with_provider(monkeypatch, ValueError("synthetic-private-token"))
    assert "synthetic-private-token" not in repr(caught.value)
    assert "synthetic-private-token" not in str(caught.value)


def test_reminder_push_sdk_error_without_http_status_is_loud_not_provider_rejection(monkeypatch):
    with pytest.raises(messaging.ReminderLinePushUnexpectedError) as caught:
        invoke_with_provider(monkeypatch, api_error(0))
    assert "synthetic-private-token" not in repr(caught.value)


def test_reminder_push_max_retry_with_connection_cause_is_transport_unknown(monkeypatch):
    cause = NewConnectionError(None, "synthetic-private-token")
    error = MaxRetryError(None, "/message/push", cause)
    result, _, _ = invoke_with_provider(monkeypatch, error)
    assert result.kind is messaging.ReminderLinePushKind.UNKNOWN_TRANSIENT
    assert "synthetic-private-token" not in repr(result)


def test_reminder_push_session_factory_programming_failure_is_loud_and_redacted():
    def broken_factory():
        raise ValueError("synthetic-private-token")

    adapter = messaging.LineMessagingAdapter(
        secret_store=FakeSecretStore("synthetic-test-token"),
        credential_session_factory=broken_factory,
    )
    with pytest.raises(messaging.ReminderLinePushUnexpectedError) as caught:
        adapter.push_reminder(valid_request())
    assert "synthetic-private-token" not in repr(caught.value)


def test_reminder_push_closes_owned_session_even_when_rollback_fails():
    request = valid_request()
    session = FakeCredentialSession(request.tenant_id, request.binding_id, request.channel_access_token_ref)

    def broken_rollback():
        session.rollback_calls += 1
        raise ValueError("synthetic-private-token")

    session.rollback = broken_rollback
    adapter = messaging.LineMessagingAdapter(
        secret_store=FakeSecretStore("synthetic-test-token"),
        credential_session_factory=lambda: session,
    )
    with pytest.raises(messaging.ReminderLinePushUnexpectedError) as caught:
        adapter.push_reminder(request)
    assert session.close_calls == 1
    assert "synthetic-private-token" not in repr(caught.value)


@pytest.mark.parametrize("change,expected", [
    ("tenant_inactive", "PERMISSION_REJECTED"),
    ("binding_inactive", "PERMISSION_REJECTED"),
    ("binding_other_tenant", "PERMISSION_REJECTED"),
    ("binding_other_id", "PERMISSION_REJECTED"),
    ("missing_secret_ref", "CREDENTIAL_REJECTED"),
    ("secret_record_inactive", "CREDENTIAL_REJECTED"),
    ("secret_store_missing", "CREDENTIAL_REJECTED"),
    ("empty_token", "CREDENTIAL_REJECTED"),
])
def test_reminder_push_denies_inactive_authority_or_credential_before_sdk(monkeypatch, change, expected):
    request = valid_request()
    session = FakeCredentialSession(request.tenant_id, request.binding_id, request.channel_access_token_ref)
    store = FakeSecretStore("synthetic-test-token")
    if change == "tenant_inactive":
        session.tenant_status = "DISABLED"
    elif change == "binding_inactive":
        session.binding.status = "RETIRED"
    elif change == "binding_other_tenant":
        session.binding.tenant_id = uuid.uuid4()
    elif change == "binding_other_id":
        session.binding.binding_id = uuid.uuid4()
    elif change == "missing_secret_ref":
        session.binding.channel_access_token_ref = None
    elif change == "secret_record_inactive":
        session.secret_ref = None
    elif change == "secret_store_missing":
        store.read = lambda *args: (_ for _ in ()).throw(
            SecretNotFoundError("synthetic-private-token")
        )
    elif change == "empty_token":
        store.token = ""
    monkeypatch.setattr(messaging, "ApiClient", lambda config: pytest.fail("SDK must not run"))
    adapter = messaging.LineMessagingAdapter(
        secret_store=store, credential_session_factory=lambda: session,
    )

    result = adapter.push_reminder(request)

    assert result.kind.value == expected
    assert session.rollback_calls == 1 and session.close_calls == 1
    assert "synthetic-private-token" not in repr(result)


def test_reminder_push_reuses_exact_recipient_body_retry_key_across_two_calls(monkeypatch):
    request = valid_request()
    sessions = []
    observed = []

    def new_session():
        session = FakeCredentialSession(request.tenant_id, request.binding_id, request.channel_access_token_ref)
        sessions.append(session)
        return session

    class FakeApiClient:
        def __init__(self, configuration):
            assert sessions[-1].close_calls == 1

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    class FakeMessagingApi:
        def __init__(self, client):
            pass

        def push_message_with_http_info(self, push, **kwargs):
            observed.append((push.to, push.messages[0].text, kwargs["x_line_retry_key"]))
            return SimpleNamespace(status_code=200, headers={}, data=None, raw_data=None)

    monkeypatch.setattr(messaging, "ApiClient", FakeApiClient)
    monkeypatch.setattr(messaging, "MessagingApi", FakeMessagingApi)
    store = FakeSecretStore("synthetic-test-token")
    adapter = messaging.LineMessagingAdapter(
        secret_store=store,
        credential_session_factory=new_session,
    )
    first = adapter.push_reminder(request)
    second = adapter.push_reminder(request)

    assert first.kind is second.kind is messaging.ReminderLinePushKind.ACCEPTED
    assert observed == [(request.line_subject, request.body, str(request.retry_key))] * 2
    assert store.read_refs == [request.channel_access_token_ref] * 2
    assert len(sessions) == 2 and all(s.close_calls == s.rollback_calls == 1 for s in sessions)


def test_reminder_push_does_not_touch_an_unrelated_caller_transaction(monkeypatch):
    request = valid_request()

    class CallerTransaction:
        active = True

        def rollback(self):
            pytest.fail("caller transaction rolled back")

        def close(self):
            pytest.fail("caller transaction closed")

    caller = CallerTransaction()
    response = SimpleNamespace(status_code=200, headers={}, data=None, raw_data=None)
    result, _, _ = invoke_with_provider(monkeypatch, response, request=request)
    assert result.kind is messaging.ReminderLinePushKind.ACCEPTED
    assert caller.active is True
    assert "db" not in signature(messaging.LineMessagingAdapter.push_reminder).parameters


def test_reminder_push_omits_untrusted_request_id_header_from_safe_result(monkeypatch):
    response = SimpleNamespace(
        status_code=200,
        headers={"x-line-request-id": "synthetic-private-token\nAuthorization: bearer"},
        data="synthetic-private-token", raw_data="synthetic-private-token",
    )
    result, _, _ = invoke_with_provider(monkeypatch, response)
    assert result.kind is messaging.ReminderLinePushKind.ACCEPTED
    assert result.request_id is None
    assert "synthetic-private-token" not in repr(result)
