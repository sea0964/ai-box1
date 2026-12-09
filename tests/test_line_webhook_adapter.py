from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import Callable
from types import SimpleNamespace

import pytest
import app.line_webhook_adapter as line_webhook_module
from app.line_webhook_adapter import (
    LineWebhookAdapter,
    LineWebhookAdapterError,
    LineWebhookErrorCode,
    ParsedLineSignature,
    VerifiedLineTextEvent,
    _parse_line_webhook_payload,
    parse_line_signature_headers,
    parse_line_webhook_payload,
    verify_line_webhook_signature,
)

DESTINATION = "U00000000000000000000000000000001"
LINE_USER_ID = "U00000000000000000000000000000002"
RAW_NONCE = "nonce_value-0123456789"
CHANNEL_SECRET = "line-channel-secret"
FIXED_RAW_BODY = b'{"destination":"U00000000000000000000000000000001","events":[]}'
FIXED_SIGNATURE = "xaMnzbU8ocLFZOoMOJFc3ebA3QgDxewMq77scElmT4g="
V2_WEBHOOK_EVENT_ID = "01J7Z6M7VY5Q2K8R4N1T3C9D0F"
V2_SOURCE_EVENT_DIGEST = "67f8271050a01456a6ad4755464779776a70f2d965149e267d7df641a46713b1"


def _json_body(
    events: list[object],
    *,
    destination: object = DESTINATION,
    extra: dict[str, object] | None = None,
) -> bytes:
    payload: dict[str, object] = {
        "destination": destination,
        "events": events,
    }
    if extra:
        payload.update(extra)
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()


def _success_event(
    *,
    nonce: object = RAW_NONCE,
    source: object = None,
) -> dict[str, object]:
    resolved_source = (
        {"type": "user", "userId": LINE_USER_ID} if source is None else source
    )
    return {
        "type": "accountLink",
        "replyToken": "reply-token-must-not-be-forwarded",
        "timestamp": 1_788_128_000_000,
        "source": resolved_source,
        "link": {"result": "ok", "nonce": nonce},
        "webhookEventId": "event-id-must-not-be-forwarded",
    }


def _failed_event(
    *,
    nonce: object = RAW_NONCE,
    source: object | None = None,
) -> dict[str, object]:
    event: dict[str, object] = {
        "type": "accountLink",
        "timestamp": 1_788_128_000_000,
        "link": {"result": "failed", "nonce": nonce},
    }
    if source is not None:
        event["source"] = source
    return event


def _message_event(
    *,
    text: object = "保固多久？",
    redelivery: object = False,
    source: object = None,
    message_type: object = "text",
    webhook_event_id: str = "event-id-not-authority",
) -> dict[str, object]:
    return {
        "type": "message",
        "replyToken": "reply-token-request-memory-only",
        "source": (
            {"type": "user", "userId": LINE_USER_ID}
            if source is None
            else source
        ),
        "message": {"type": message_type, "text": text},
        "deliveryContext": {"isRedelivery": redelivery},
        "webhookEventId": webhook_event_id,
    }


class _FakeWebhookDB:
    def __init__(self, destination: str) -> None:
        self.binding = SimpleNamespace(
            tenant_id=uuid.uuid4(),
            binding_id=uuid.uuid4(),
            line_provider_id="LINE",
            line_destination=destination,
            status="ACTIVE",
            channel_secret_ref=uuid.uuid4(),
            channel_access_token_ref=uuid.uuid4(),
        )

    def rollback(self) -> None:
        pass

    def scalar(self, statement: object) -> object:
        return self.binding


class _FakeChannelSecretStore:
    def read(self, db: object, tenant_id: object, secret_ref: object) -> str:
        return CHANNEL_SECRET


class _CapturingInitiator:
    def __init__(self) -> None:
        self.events: list[object] = []

    def process(self, db: object, **kwargs: object) -> bool:
        self.events.append(kwargs["event"])
        return True


def _signed(raw_body: bytes) -> ParsedLineSignature:
    return ParsedLineSignature(
        digest=hmac.new(CHANNEL_SECRET.encode(), raw_body, hashlib.sha256).digest()
    )


def _process_signed_command(
    raw_body: bytes,
    *,
    destination: str = DESTINATION,
    signature: ParsedLineSignature | None = None,
) -> tuple[object, object, _CapturingInitiator]:
    db = _FakeWebhookDB(destination)
    initiator = _CapturingInitiator()
    receipt = LineWebhookAdapter(
        secret_store=_FakeChannelSecretStore(),
        account_link_initiator=initiator,
    ).process(
        db,
        binding_id=db.binding.binding_id,
        raw_body=raw_body,
        signature=signature or _signed(raw_body),
    )
    return receipt, db, initiator


def test_v2_source_event_digest_matches_fixed_canonical_vector() -> None:
    raw_body = _json_body(
        [
            _message_event(
                text="連結帳號",
                webhook_event_id=V2_WEBHOOK_EVENT_ID,
            )
        ]
    )

    receipt, _, initiator = _process_signed_command(raw_body)

    assert receipt.processed_messages == 1
    assert len(initiator.events) == 1
    assert initiator.events[0].source_event_digest == V2_SOURCE_EVENT_DIGEST


def test_v2_source_event_digest_is_independent_of_raw_json_order_and_whitespace() -> None:
    event = _message_event(
        text="連結帳號",
        webhook_event_id=V2_WEBHOOK_EVENT_ID,
    )
    compact = _json_body([event])
    reordered = json.dumps(
        {"events": [dict(reversed(tuple(event.items())))], "destination": DESTINATION},
        ensure_ascii=False,
        indent=2,
    ).encode()

    _, _, first = _process_signed_command(compact)
    _, _, second = _process_signed_command(reordered)

    assert first.events[0].source_event_digest == second.events[0].source_event_digest


def test_v2_source_event_digest_separates_destination_and_provider_event_id() -> None:
    other_destination = "U00000000000000000000000000000003"
    first_body = _json_body(
        [_message_event(text="連結帳號", webhook_event_id=V2_WEBHOOK_EVENT_ID)]
    )
    other_event_body = _json_body(
        [_message_event(text="連結帳號", webhook_event_id="other-event-id")]
    )
    other_destination_body = _json_body(
        [_message_event(text="連結帳號", webhook_event_id=V2_WEBHOOK_EVENT_ID)],
        destination=other_destination,
    )

    _, _, first = _process_signed_command(first_body)
    _, _, second = _process_signed_command(other_event_body)
    _, _, third = _process_signed_command(
        other_destination_body,
        destination=other_destination,
    )

    assert len(
        {
            first.events[0].source_event_digest,
            second.events[0].source_event_digest,
            third.events[0].source_event_digest,
        }
    ) == 3


@pytest.mark.parametrize("webhook_event_id", [None, "", 7, "x" * 256])
def test_v2_source_event_id_must_be_a_nonempty_bounded_string(
    webhook_event_id: object,
) -> None:
    event = _message_event(text="連結帳號")
    event["webhookEventId"] = webhook_event_id
    raw_body = _json_body([event])

    with pytest.raises(LineWebhookAdapterError) as exc_info:
        _process_signed_command(raw_body)

    assert exc_info.value.code is LineWebhookErrorCode.INVALID_REQUEST


def test_v2_source_event_id_accepts_the_255_character_product_boundary() -> None:
    raw_body = _json_body(
        [_message_event(text="連結帳號", webhook_event_id="x" * 255)]
    )

    receipt, _, initiator = _process_signed_command(raw_body)

    assert receipt.processed_messages == 1
    assert len(initiator.events[0].source_event_digest) == 64


def test_v2_redelivery_is_ignored_without_deriving_or_forwarding_a_digest() -> None:
    raw_body = _json_body(
        [
            _message_event(
                text="連結帳號",
                redelivery=True,
                webhook_event_id=V2_WEBHOOK_EVENT_ID,
            )
        ]
    )

    receipt, _, initiator = _process_signed_command(raw_body)

    assert receipt.processed_messages == 0
    assert receipt.ignored_events == 1
    assert initiator.events == []


def test_v2_digest_requires_the_signature_verified_handler_path() -> None:
    raw_body = _json_body(
        [_message_event(text="連結帳號", webhook_event_id=V2_WEBHOOK_EVENT_ID)]
    )
    standalone = _parse_line_webhook_payload(
        raw_body,
        DESTINATION,
        trace_id_factory=_trace_factory(),
    )

    assert standalone.text_events[0].source_event_digest is None

    mutated = raw_body + b"\n"
    with pytest.raises(LineWebhookAdapterError) as exc_info:
        _process_signed_command(mutated, signature=_signed(raw_body))

    assert exc_info.value.code is LineWebhookErrorCode.UNAUTHORIZED


def test_v2_private_parser_rejects_a_caller_forged_binding_authority() -> None:
    raw_body = _json_body(
        [_message_event(text="連結帳號", webhook_event_id=V2_WEBHOOK_EVENT_ID)]
    )
    forged = line_webhook_module._VerifiedLineWebhookBinding(
        tenant_id=uuid.uuid4(),
        binding_id=uuid.uuid4(),
        line_provider_id="LINE",
        destination=DESTINATION,
        status="ACTIVE",
        channel_secret_ref=uuid.uuid4(),
        channel_access_token_ref=uuid.uuid4(),
    )

    with pytest.raises(TypeError):
        _parse_line_webhook_payload(
            raw_body,
            DESTINATION,
            trace_id_factory=_trace_factory(),
            _source_digest_authority=forged,
        )


def test_v2_parser_keeps_event_id_only_in_a_redacted_request_local_field() -> None:
    raw_body = _json_body(
        [_message_event(text="連結帳號", webhook_event_id=V2_WEBHOOK_EVENT_ID)]
    )

    parsed = _parse_line_webhook_payload(
        raw_body,
        DESTINATION,
        trace_id_factory=_trace_factory(),
    )

    assert parsed.webhook_event_ids == (V2_WEBHOOK_EVENT_ID,)
    assert parsed.text_events[0].source_event_digest is None
    assert V2_WEBHOOK_EVENT_ID not in repr(parsed)


def test_v2_source_event_digest_is_not_a_caller_constructor_parameter() -> None:
    with pytest.raises(TypeError):
        VerifiedLineTextEvent(
            line_user_id=LINE_USER_ID,
            reply_token="request-memory-token",
            question="連結帳號",
            is_account_link_command=True,
            source_event_digest="0" * 64,
        )


def test_v2_request_local_event_repr_never_exposes_raw_provider_identifiers() -> None:
    raw_body = _json_body(
        [_message_event(text="連結帳號", webhook_event_id=V2_WEBHOOK_EVENT_ID)]
    )

    _, _, initiator = _process_signed_command(raw_body)

    event = initiator.events[0]
    assert event.source_event_digest == V2_SOURCE_EVENT_DIGEST
    assert V2_WEBHOOK_EVENT_ID not in event.source_event_digest
    assert not hasattr(event, "webhook_event_id")
    rendered = repr(event)
    for raw_identifier in (
        V2_WEBHOOK_EVENT_ID,
        LINE_USER_ID,
        "reply-token-request-memory-only",
        raw_body.decode(),
    ):
        assert raw_identifier not in rendered


def test_fresh_user_text_event_is_normalized_and_redacted() -> None:
    parsed = _parse_line_webhook_payload(
        _json_body([_message_event(text="  保固多久？  ")]),
        DESTINATION,
        trace_id_factory=_trace_factory(),
    )

    assert parsed.account_link_events == ()
    assert len(parsed.text_events) == 1
    event = parsed.text_events[0]
    assert event.question == "保固多久？"
    assert event.line_user_id == LINE_USER_ID
    assert event.reply_token == "reply-token-request-memory-only"
    rendered = repr(event)
    assert "保固" not in rendered
    assert LINE_USER_ID not in rendered
    assert "reply-token" not in rendered
    assert "event-id" not in rendered


def test_text_redelivery_is_ignored_using_delivery_context_only() -> None:
    first = _parse_line_webhook_payload(
        _json_body([_message_event(redelivery=True, webhook_event_id="first")]),
        DESTINATION,
        trace_id_factory=_trace_factory(),
    )
    second = _parse_line_webhook_payload(
        _json_body([_message_event(redelivery=True, webhook_event_id="changed")]),
        DESTINATION,
        trace_id_factory=_trace_factory(),
    )

    assert first.text_events == second.text_events == ()
    assert first.ignored_events == second.ignored_events == 1


@pytest.mark.parametrize("redelivery", [None, "false", 0, 1])
def test_text_event_requires_boolean_redelivery_authority(redelivery: object) -> None:
    with pytest.raises(LineWebhookAdapterError) as exc_info:
        _parse_line_webhook_payload(
            _json_body([_message_event(redelivery=redelivery)]),
            DESTINATION,
            trace_id_factory=_trace_factory(),
        )
    assert exc_info.value.code is LineWebhookErrorCode.INVALID_REQUEST


@pytest.mark.parametrize(
    "event",
    [
        _message_event(source={"type": "group", "groupId": "G1"}),
        _message_event(source={"type": "room", "roomId": "R1"}),
        _message_event(message_type="image"),
    ],
)
def test_out_of_scope_message_types_are_ignored(event: dict[str, object]) -> None:
    parsed = _parse_line_webhook_payload(
        _json_body([event]),
        DESTINATION,
        trace_id_factory=_trace_factory(),
    )
    assert parsed.text_events == ()
    assert parsed.ignored_events == 1


@pytest.mark.parametrize("text", ["", "   ", "x" * 251, None])
def test_text_question_is_bounded_before_product_processing(text: object) -> None:
    with pytest.raises(LineWebhookAdapterError) as exc_info:
        _parse_line_webhook_payload(
            _json_body([_message_event(text=text)]),
            DESTINATION,
            trace_id_factory=_trace_factory(),
        )
    assert exc_info.value.code is LineWebhookErrorCode.INVALID_REQUEST


def _trace_factory(*values: str) -> Callable[[], str]:
    iterator = iter(values)
    return lambda: next(iterator)


def _assert_error_is_bounded_and_safe(
    exc: LineWebhookAdapterError,
    expected_code: LineWebhookErrorCode,
    *sensitive_values: str,
) -> None:
    assert exc.code is expected_code
    rendered = f"{exc!s} {exc!r}"
    assert len(rendered) <= 256
    for value in sensitive_values:
        if value:
            assert value not in rendered


def test_signature_verification_uses_fixed_hmac_vector_over_exact_bytes() -> None:
    signature = parse_line_signature_headers([FIXED_SIGNATURE])

    assert isinstance(signature, ParsedLineSignature)
    assert (
        verify_line_webhook_signature(
            FIXED_RAW_BODY,
            CHANNEL_SECRET,
            signature,
        )
        is None
    )
    assert FIXED_SIGNATURE not in repr(signature)


@pytest.mark.parametrize(
    "mutated_body",
    [
        FIXED_RAW_BODY + b"\n",
        FIXED_RAW_BODY.replace(b'"events":[]', b'"events": [ ]'),
        FIXED_RAW_BODY.replace(b'"destination"', b'"events2"'),
    ],
)
def test_signature_verification_rejects_any_exact_byte_mutation(
    mutated_body: bytes,
) -> None:
    signature = parse_line_signature_headers([FIXED_SIGNATURE])

    with pytest.raises(LineWebhookAdapterError) as exc_info:
        verify_line_webhook_signature(mutated_body, CHANNEL_SECRET, signature)

    _assert_error_is_bounded_and_safe(
        exc_info.value,
        LineWebhookErrorCode.UNAUTHORIZED,
        FIXED_SIGNATURE,
        CHANNEL_SECRET,
        mutated_body.decode(errors="ignore"),
    )


@pytest.mark.parametrize("values", [[], [FIXED_SIGNATURE, FIXED_SIGNATURE]])
def test_signature_header_requires_exactly_one_value(values: list[str]) -> None:
    with pytest.raises(LineWebhookAdapterError) as exc_info:
        parse_line_signature_headers(values)

    _assert_error_is_bounded_and_safe(
        exc_info.value,
        LineWebhookErrorCode.UNAUTHORIZED,
        FIXED_SIGNATURE,
    )


@pytest.mark.parametrize(
    "value",
    [
        "",
        FIXED_SIGNATURE.rstrip("="),
        f" {FIXED_SIGNATURE}",
        f"{FIXED_SIGNATURE}\n",
        f"{FIXED_SIGNATURE},{FIXED_SIGNATURE}",
        f"-{FIXED_SIGNATURE[1:]}",
        "YQ==",
        "*" * 44,
    ],
)
def test_signature_header_rejects_noncanonical_or_wrong_length_base64(
    value: str,
) -> None:
    with pytest.raises(LineWebhookAdapterError) as exc_info:
        parse_line_signature_headers([value])

    _assert_error_is_bounded_and_safe(
        exc_info.value,
        LineWebhookErrorCode.UNAUTHORIZED,
        value,
    )


@pytest.mark.parametrize(
    "raw_body",
    [
        b"\xff",
        b"",
        b"null",
        b"[]",
        b'{"destination":',
        (
            b'{"destination":"'
            + DESTINATION.encode()
            + b'","destination":"'
            + DESTINATION.encode()
            + b'","events":[]}'
        ),
        (
            b'{"destination":"'
            + DESTINATION.encode()
            + b'","events":[],"metadata":{"key":1,"key":2}}'
        ),
        (b'{"destination":"' + DESTINATION.encode() + b'","events":[],"number":NaN}'),
        (
            b'{"destination":"'
            + DESTINATION.encode()
            + b'","events":[],"number":Infinity}'
        ),
        (
            b'{"destination":"'
            + DESTINATION.encode()
            + b'","events":[],"number":-Infinity}'
        ),
    ],
)
def test_payload_rejects_invalid_utf8_or_non_strict_json(raw_body: bytes) -> None:
    with pytest.raises(LineWebhookAdapterError) as exc_info:
        parse_line_webhook_payload(raw_body, DESTINATION)

    _assert_error_is_bounded_and_safe(
        exc_info.value,
        LineWebhookErrorCode.INVALID_REQUEST,
        raw_body.decode(errors="ignore"),
        DESTINATION,
    )


def test_payload_converts_deep_json_recursion_to_bounded_invalid_request() -> None:
    nested = b"[" * 2_000 + b"{}" + b"]" * 2_000
    raw_body = (
        b'{"destination":"' + DESTINATION.encode() + b'","events":' + nested + b"}"
    )

    with pytest.raises(LineWebhookAdapterError) as exc_info:
        parse_line_webhook_payload(raw_body, DESTINATION)

    _assert_error_is_bounded_and_safe(
        exc_info.value,
        LineWebhookErrorCode.INVALID_REQUEST,
        DESTINATION,
        raw_body[:128].decode(),
        "maximum recursion depth",
    )


@pytest.mark.parametrize(
    "raw_body, expected_destination",
    [
        (b'{"events":[]}', DESTINATION),
        (_json_body([], destination=None), DESTINATION),
        (_json_body([], destination="not-a-line-destination"), DESTINATION),
        (_json_body([], destination=f"U{'f' * 32}"), DESTINATION),
        (_json_body([], destination=DESTINATION), "not-a-line-destination"),
    ],
)
def test_payload_requires_exact_valid_resolved_destination(
    raw_body: bytes,
    expected_destination: str,
) -> None:
    with pytest.raises(LineWebhookAdapterError) as exc_info:
        parse_line_webhook_payload(raw_body, expected_destination)

    _assert_error_is_bounded_and_safe(
        exc_info.value,
        LineWebhookErrorCode.INVALID_REQUEST,
        DESTINATION,
        expected_destination,
    )


@pytest.mark.parametrize(
    "raw_body",
    [
        b'{"destination":"U00000000000000000000000000000001"}',
        _json_body([], extra={"events": None}),
        _json_body([], extra={"events": {}}),
        _json_body([None]),
        _json_body([[]]),
        _json_body([{}]),
        _json_body([{"type": None}]),
    ],
)
def test_payload_requires_a_list_of_well_formed_event_objects(
    raw_body: bytes,
) -> None:
    with pytest.raises(LineWebhookAdapterError) as exc_info:
        parse_line_webhook_payload(raw_body, DESTINATION)

    _assert_error_is_bounded_and_safe(
        exc_info.value,
        LineWebhookErrorCode.INVALID_REQUEST,
        DESTINATION,
    )


def test_payload_accepts_empty_events_as_an_immutable_tuple() -> None:
    parsed = parse_line_webhook_payload(_json_body([]), DESTINATION)

    assert parsed == ()
    assert isinstance(parsed, tuple)


def test_payload_accepts_50_events_and_rejects_51() -> None:
    ignored_event = {"type": "follow", "source": {"type": "user"}}

    assert (
        parse_line_webhook_payload(
            _json_body([ignored_event] * 50),
            DESTINATION,
        )
        == ()
    )

    raw_body = _json_body([ignored_event] * 51)
    with pytest.raises(LineWebhookAdapterError) as exc_info:
        parse_line_webhook_payload(raw_body, DESTINATION)

    _assert_error_is_bounded_and_safe(
        exc_info.value,
        LineWebhookErrorCode.INVALID_REQUEST,
        DESTINATION,
    )


def test_payload_ignores_other_events_and_maps_account_links_in_order() -> None:
    first_trace = "1" * 32
    second_trace = "2" * 32
    malicious_failed_source = {
        "type": "user",
        "userId": "Uffffffffffffffffffffffffffffffff",
    }
    raw_body = _json_body(
        [
            {"type": "follow", "replyToken": "ignored-reply-token"},
            _success_event(),
            {"type": "follow", "source": {"type": "user"}},
            _failed_event(source=malicious_failed_source),
        ]
    )

    parsed = parse_line_webhook_payload(
        raw_body,
        DESTINATION,
        trace_id_factory=_trace_factory(first_trace, second_trace),
    )

    assert isinstance(parsed, tuple)
    assert len(parsed) == 2
    assert (
        parsed[0].destination,
        parsed[0].result,
        parsed[0].raw_nonce,
        parsed[0].line_user_id,
        parsed[0].trace_id,
    ) == (DESTINATION, "ok", RAW_NONCE, LINE_USER_ID, first_trace)
    assert (
        parsed[1].destination,
        parsed[1].result,
        parsed[1].raw_nonce,
        parsed[1].line_user_id,
        parsed[1].trace_id,
    ) == (DESTINATION, "failed", RAW_NONCE, None, second_trace)
    rendered = repr(parsed)
    for sensitive in (
        DESTINATION,
        RAW_NONCE,
        LINE_USER_ID,
        malicious_failed_source["userId"],
        "ignored-reply-token",
    ):
        assert sensitive not in rendered


def test_success_reply_token_stays_in_private_request_envelope() -> None:
    parsed = _parse_line_webhook_payload(
        _json_body([_success_event()]),
        DESTINATION,
        trace_id_factory=_trace_factory("4" * 32),
    )

    assert len(parsed.account_link_events) == 1
    envelope = parsed.account_link_events[0]
    assert envelope.product_event.result == "ok"
    assert envelope.reply_token == "reply-token-must-not-be-forwarded"
    assert not hasattr(envelope.product_event, "reply_token")
    assert "reply-token-must-not-be-forwarded" not in repr(envelope)


@pytest.mark.parametrize("reply_token", [None, "", 7, "x" * 256])
def test_missing_or_malformed_success_reply_token_does_not_block_link(
    reply_token: object,
) -> None:
    event = _success_event()
    if reply_token is None:
        event.pop("replyToken")
    else:
        event["replyToken"] = reply_token

    parsed = _parse_line_webhook_payload(
        _json_body([event]),
        DESTINATION,
        trace_id_factory=_trace_factory("5" * 32),
    )

    assert parsed.account_link_events[0].product_event.result == "ok"
    assert parsed.account_link_events[0].reply_token is None


def test_failed_account_link_never_retains_injected_reply_token() -> None:
    event = _failed_event()
    event["replyToken"] = "must-not-be-used"

    parsed = _parse_line_webhook_payload(
        _json_body([event]),
        DESTINATION,
        trace_id_factory=_trace_factory("6" * 32),
    )

    assert parsed.account_link_events[0].product_event.result == "failed"
    assert parsed.account_link_events[0].reply_token is None
    assert "must-not-be-used" not in repr(parsed.account_link_events[0])


def test_failed_account_link_never_forwards_a_provider_source() -> None:
    provider_source = {
        "type": "group",
        "userId": LINE_USER_ID,
        "groupId": "sensitive-provider-group",
    }

    (parsed,) = parse_line_webhook_payload(
        _json_body([_failed_event(source=provider_source)]),
        DESTINATION,
        trace_id_factory=_trace_factory("3" * 32),
    )

    assert parsed.result == "failed"
    assert parsed.line_user_id is None
    assert LINE_USER_ID not in repr(parsed)
    assert "sensitive-provider-group" not in repr(parsed)


@pytest.mark.parametrize(
    "event",
    [
        {"type": "accountLink"},
        {"type": "accountLink", "link": None},
        {"type": "accountLink", "link": {}},
        {"type": "accountLink", "link": {"result": "unknown", "nonce": RAW_NONCE}},
        _success_event(source=None) | {"source": None},
        _success_event(source={"type": "group", "userId": LINE_USER_ID}),
        _success_event(source={"type": "user"}),
        _success_event(source={"type": "user", "userId": "invalid"}),
        _success_event(source={"type": "user", "userId": f"u{'a' * 32}"}),
        _success_event(source={"type": "user", "userId": f"U{'A' * 32}"}),
    ],
)
def test_account_link_requires_a_known_result_and_strict_success_source(
    event: dict[str, object],
) -> None:
    raw_body = _json_body([event])

    with pytest.raises(LineWebhookAdapterError) as exc_info:
        parse_line_webhook_payload(raw_body, DESTINATION)

    _assert_error_is_bounded_and_safe(
        exc_info.value,
        LineWebhookErrorCode.INVALID_REQUEST,
        raw_body.decode(),
        DESTINATION,
        LINE_USER_ID,
        RAW_NONCE,
    )


@pytest.mark.parametrize(
    "nonce",
    [
        None,
        "",
        "a" * 9,
        "a" * 256,
        "contains+plus",
        "contains/slash",
        "contains space",
        "含敏感字元123456",
    ],
)
@pytest.mark.parametrize("result", ["ok", "failed"])
def test_account_link_requires_a_bounded_url_safe_nonce(
    nonce: object,
    result: str,
) -> None:
    event = (
        _success_event(nonce=nonce) if result == "ok" else _failed_event(nonce=nonce)
    )
    raw_body = _json_body([event])

    with pytest.raises(LineWebhookAdapterError) as exc_info:
        parse_line_webhook_payload(raw_body, DESTINATION)

    _assert_error_is_bounded_and_safe(
        exc_info.value,
        LineWebhookErrorCode.INVALID_REQUEST,
        raw_body.decode(),
        DESTINATION,
        str(nonce),
    )


@pytest.mark.parametrize("nonce", ["a" * 10, "a" * 255])
@pytest.mark.parametrize("result", ["ok", "failed"])
def test_account_link_accepts_nonce_length_boundaries(
    nonce: str,
    result: str,
) -> None:
    event = (
        _success_event(nonce=nonce) if result == "ok" else _failed_event(nonce=nonce)
    )

    (parsed,) = parse_line_webhook_payload(
        _json_body([event]),
        DESTINATION,
        trace_id_factory=_trace_factory("4" * 32),
    )

    assert parsed.result == result
    assert parsed.raw_nonce == nonce


def test_payload_validation_is_eager_and_never_returns_a_partial_mapping() -> None:
    trace_calls: list[str] = []

    def trace_id_factory() -> str:
        trace_calls.append("called")
        return "4" * 32

    raw_body = _json_body(
        [
            _success_event(),
            _success_event(source={"type": "group", "userId": LINE_USER_ID}),
        ]
    )

    with pytest.raises(LineWebhookAdapterError) as exc_info:
        parse_line_webhook_payload(
            raw_body,
            DESTINATION,
            trace_id_factory=trace_id_factory,
        )

    assert len(trace_calls) <= 1
    _assert_error_is_bounded_and_safe(
        exc_info.value,
        LineWebhookErrorCode.INVALID_REQUEST,
        raw_body.decode(),
        DESTINATION,
        RAW_NONCE,
        LINE_USER_ID,
    )
