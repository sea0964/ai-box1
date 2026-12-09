"""Real ASGI/codec/Runtime/Product PG; only JWKS transport and LINE Push are local.

Requires the explicitly isolated database migrated through original LINE 0024.
This is not real LINE Provider or public deployment evidence.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from datetime import timedelta

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import func, select

import app.line_account_link_runtime as runtime_module
from app.line_account_link_api import LineAccountLinkASGIMiddleware
from app.line_account_link_handoff import (
    DirectHandoffV3Payload, HandoffKeyPolicy, LineAccountLinkHandoffCodec,
)
from app.line_account_link_intent_service import LineAccountLinkIntentService
from app.models import Event, IdentityLink, LineAccountLinkIntent, LineAccountLinkSession, User
from test_line_account_link_api import PUBLIC_ORIGIN, call_app, make_scope, security_headers
from test_line_account_link_intent_service import (
    LINE_USER, NOW, SOURCE_EVENT, MutableClock, _seed_authority,
    engine, factory, clean_database,  # noqa: F401 -- reuse isolated PG fixtures
)
from test_line_account_link_runtime import FakeMasterKeyProvider, settings

PREFIX = "/api/v1/integrations/line/account-links"
GENERATION = 7


class TransportLost(RuntimeError):
    pass


def _counts(factory):
    with factory() as db:
        return tuple(db.scalar(select(func.count()).select_from(model)) for model in (
            LineAccountLinkIntent, IdentityLink, Event, LineAccountLinkSession,
        ))


def _pending_state(factory, intent_id):
    with factory() as db:
        row = db.get(LineAccountLinkIntent, intent_id)
        return (row.intent_id, row.state, row.state_version, row.ready_at,
                row.human_expires_at, row.absolute_not_after)


@pytest.mark.parametrize("push_fails", [False, True])
def test_real_v3_transport_loss_completion_and_replay(factory, monkeypatch, push_fails):
    clock = MutableClock()
    provider = FakeMasterKeyProvider()
    codec = LineAccountLinkHandoffCodec.build(
        public_origin=PUBLIC_ORIGIN, master_key_provider=provider,
        key_policy=HandoffKeyPolicy.from_canonical_json('{"v1":null}', provider=provider),
        clock=clock, enabled=True, v2_key_version="v1",
        v2_recovery_generation=GENERATION,
    )
    service = LineAccountLinkIntentService(clock=clock,
                                          subject_commitment_factory=codec.subject_commitment_v2)
    handoff_id = "A" * 43
    digest = hashlib.sha256(handoff_id.encode("ascii")).hexdigest()
    oidc_issuer = "https://id.example.test/realms/aibox"
    with factory() as db:
        tenant, user, membership, binding = _seed_authority(db)
        tenant_id, user_id = tenant.tenant_id, user.user_id
        membership_id, binding_id = membership.membership_id, binding.binding_id
        account_name = user.primary_display_name
        issuer = f"line:provider:{binding.line_provider_id}"
        db.add(IdentityLink(user_id=user_id, provider="KEYCLOAK", issuer=oidc_issuer,
                            provider_subject="http-pg-allow-user",
                            status="ACTIVE"))
        db.commit()
        created = service.create_pending_delivery(
            db, tenant_id=tenant_id, binding_id=binding_id,
            protocol_version="LINE_DIRECT_LINK_V3", recovery_generation=GENERATION,
            handoff_digest=digest, source_event_digest=SOURCE_EVENT,
            subject_commitment=codec.subject_commitment_v2(
                tenant_id=str(tenant_id), binding_id=str(binding_id),
                issuer=issuer, line_user_id=LINE_USER),
        ).snapshot
        intent_id = created.intent_id
        clock.value = NOW + timedelta(seconds=1)
        service.commit_cta_dispatch(db, tenant_id=tenant_id, binding_id=binding_id,
                                   intent_id=intent_id, deterministic_no_side_effect=False)
        clock.value = NOW + timedelta(seconds=2)
        ready = service.activate_direct_window(
            db, tenant_id=tenant_id, binding_id=binding_id, handoff_digest=digest,
            trusted_current_generation=GENERATION)
    assert ready.human_expires_at == ready.ready_at + timedelta(hours=1)
    capsule = codec.seal_direct_v3(DirectHandoffV3Payload(
        tenant_id=str(tenant_id), binding_id=str(binding_id), intent_id=str(intent_id),
        recovery_generation=GENERATION, issuer=issuer, handoff_id=handoff_id,
        line_user_id=LINE_USER, issued_at=NOW.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        expires_at=(NOW + timedelta(seconds=3615)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    )).token
    before_state, before_counts = _pending_state(factory, intent_id), _counts(factory)

    # A locally generated signing key replaces only JWKS retrieval. The actual
    # bounded JWT parser/RS256 validator and Product identity resolution run.
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    class LocalJwks:
        async def resolve_signing_key(self, kid):
            assert kid == "http-pg-test"
            return signing_key.public_key()
        async def aclose(self):
            pass
    token = jwt.encode({"iss": oidc_issuer, "sub": "http-pg-allow-user",
                        "aud": "ai-box-web", "iat": int(time.time()) - 1,
                        "exp": int(time.time()) + 3600}, signing_key,
                       algorithm="RS256", headers={"kid": "http-pg-test"})
    pushes = []
    def push(_adapter, db, **values):
        # Read back through a separate DB connection at the Provider boundary.
        with factory() as check:
            persisted = check.get(LineAccountLinkIntent, intent_id)
            assert persisted.state == "DIRECT_CONSUMED"
            assert check.get(Event, persisted.audit_event_id) is not None
            assert check.get(IdentityLink, persisted.identity_link_id).status == "ACTIVE"
        pushes.append(values)
        if push_fails:
            raise RuntimeError("test-only Provider transport unavailable")
    monkeypatch.setattr(runtime_module.LineMessagingAdapter, "push_account_link_success", push)
    runtime = runtime_module.LineAccountLinkRuntime.build(
        settings=settings(line_handoff_enabled=True, line_account_link_issuer_mode="V3",
                          line_handoff_v2_key_version="v1",
                          line_handoff_v2_recovery_generation=GENERATION),
        clock=clock, master_key_provider=provider, jwks_cache_builder=lambda _: LocalJwks(),
        session_factory=factory,
    )
    async def downstream(scope, receive, send):
        raise AssertionError("V3 must not delegate to another application")
    app = LineAccountLinkASGIMiddleware(downstream, handler_provider=lambda: runtime.handler,
                                      public_origin=PUBLIC_ORIGIN)
    scope = make_scope(PREFIX + "/handoff", "POST", headers=security_headers() +
                       [(b"content-type", b"application/json")])
    body = json.dumps({"handoff": capsule}).encode()

    async def scenario():
        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}
        async def lose_response(message):
            if message["type"] == "http.response.start":
                assert message["status"] == 200, "real V3 bootstrap must reach Product"
                raise TransportLost("test-only send transport loss after handler")
        with pytest.raises(TransportLost):
            await app(scope, receive, lose_response)
        assert _pending_state(factory, intent_id) == before_state
        assert _counts(factory) == before_counts
        clock.value += timedelta(minutes=1)
        status, headers, raw = await call_app(app, scope, [body])
        assert status == 200
        result = json.loads(raw)
        assert result["status"] == "BOOTSTRAPPED"
        flow = result["flow_id"]
        cookie = next(value.decode() for name, value in headers if name == b"set-cookie")
        cookie_name = f"__Secure-aibox-line-handoff-v3-{flow}"
        assert cookie.startswith(cookie_name + "=" + capsule + ";")
        assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=Strict" in cookie
        assert _pending_state(factory, intent_id) == before_state
        assert _counts(factory) == before_counts
        original_cookie = cookie.split(";", 1)[0].encode()
        confirm = make_scope(PREFIX + "/confirm", "POST", headers=security_headers() + [
            (b"authorization", ("Bearer " + token).encode()),
            (b"x-aibox-link-flow", flow.encode()), (b"x-aibox-link-confirm", b"1"),
            (b"cookie", original_cookie),
        ])
        status, headers, raw = await call_app(app, confirm)
        assert status == 200
        expected = {"version": "V3", "status": "COMPLETED", "account_display_name": account_name}
        assert json.loads(raw) == expected
        tombstones = [value.decode() for name, value in headers if name == b"set-cookie"]
        assert len(tombstones) == 1 and tombstones[0].startswith(cookie_name + "=;")
        assert "Max-Age=0" in tombstones[0] and "HttpOnly" in tombstones[0]
        assert not any(name == b"location" for name, _ in headers)
        with factory() as db:
            row = db.get(LineAccountLinkIntent, intent_id)
            assert row.state == "DIRECT_CONSUMED"
            assert (row.target_user_id, row.target_membership_id) == (user_id, membership_id)
            assert row.link_session_id is None
            assert row.notification_state == ("UNKNOWN" if push_fails else "SENT")
            link_id = row.identity_link_id
            link = db.get(IdentityLink, link_id)
            assert (link.provider, link.issuer, link.provider_subject, link.user_id,
                    link.status) == ("LINE", issuer, LINE_USER, user_id, "ACTIVE")
            assert db.get(Event, row.audit_event_id) is not None
            assert db.scalar(select(func.count()).select_from(LineAccountLinkSession)) == 0
            db.get(User, user_id).primary_display_name = "Renamed after completion"
            db.commit()
        after_counts = _counts(factory)
        assert after_counts[0] == before_counts[0]
        assert after_counts[1] == before_counts[1] + 1
        assert after_counts[3] == 0
        assert len(pushes) == 1
        status, replay_headers, raw = await call_app(app, confirm)
        assert status == 200 and json.loads(raw) == expected
        assert not any(name == b"location" for name, _ in replay_headers)
        assert _counts(factory) == after_counts
        with factory() as db:
            assert db.get(LineAccountLinkIntent, intent_id).identity_link_id == link_id
        assert len(pushes) == (2 if push_fails else 1)
        assert all(value["retry_key"] == pushes[0]["retry_key"] for value in pushes)
        assert all(value["binding_id"] == binding_id and value["line_user_id"] == LINE_USER
                   and value["account_display_name"] == account_name for value in pushes)
        await runtime.aclose()
    asyncio.run(scenario())
