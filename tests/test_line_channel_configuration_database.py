from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip("database integration requires RUN_DATABASE_INTEGRATION=1", allow_module_level=True)

os.environ.setdefault("POSTGRES_PASSWORD", "test-only")

from app.line_channel_configuration_service import (
    LineChannelConfigurationError,
    LineChannelConfigurationRequest,
    LineChannelConfigurationService,
)
from app.models import Event, LineChannelBinding, MembershipRole, Role, Tenant, TenantMembership, User, secret_records
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore


ENGINE = create_engine(
    "postgresql+psycopg://"
    f"{os.environ.get('POSTGRES_USER', 'aibox')}:{os.environ['POSTGRES_PASSWORD']}"
    f"@{os.environ.get('POSTGRES_HOST', 'localhost')}:{os.environ.get('POSTGRES_PORT', '5432')}"
    f"/{os.environ.get('POSTGRES_DB', 'aibox')}",
    pool_pre_ping=True,
)
DESTINATION = "U" + "b" * 32


@pytest.fixture(autouse=True)
def clean_database():
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants, users CASCADE"))


def store():
    return LocalEncryptedSecretStore(EnvironmentMasterKeyProvider({
        "SECRETSTORE_MASTER_KEY": "BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc",
        "SECRETSTORE_KEY_VERSION": "v1",
    }))


def seed(db: Session):
    tenant = Tenant(name="LINE Tenant", status="ACTIVE")
    user = User(primary_display_name="Admin", status="ACTIVE")
    db.add_all([tenant, user])
    db.flush()
    membership = TenantMembership(tenant_id=tenant.tenant_id, user_id=user.user_id, membership_status="ACTIVE")
    role = Role(tenant_id=tenant.tenant_id, name="TENANT_ADMIN", status="ACTIVE")
    db.add_all([membership, role])
    db.flush()
    db.add(MembershipRole(tenant_id=tenant.tenant_id, membership_id=membership.membership_id, role_id=role.role_id))
    db.commit()
    context = SimpleNamespace(tenant=tenant, user=user, membership=membership, roles=["TENANT_ADMIN"])
    return context


def request():
    return LineChannelConfigurationRequest(
        line_channel_id="2000000000",
        channel_secret="line-channel-secret-sentinel",
        channel_access_token="line-access-token-sentinel",
    )


def detached_context(context):
    return SimpleNamespace(
        tenant=SimpleNamespace(tenant_id=context.tenant.tenant_id),
        user=SimpleNamespace(user_id=context.user.user_id),
        membership=SimpleNamespace(
            membership_id=context.membership.membership_id
        ),
        roles=["TENANT_ADMIN"],
    )


def test_create_revalidates_admin_and_atomically_stores_distinct_secrets_binding_and_audit():
    with Session(ENGINE, expire_on_commit=False) as db:
        context = seed(db)
        result = LineChannelConfigurationService(
            secret_store=store(), token_validator=lambda _token: DESTINATION
        ).configure(db, context=context, request=request())

        binding = db.scalar(select(LineChannelBinding))
        records = db.execute(select(secret_records)).mappings().all()
        event = db.scalar(select(Event).where(Event.event_type == "line_channel.configuration.succeeded"))
        assert result.status == "PROVISIONING"
        assert result.last_validated_at is None
        assert result.line_destination == DESTINATION
        assert result.credentials_configured is True
        assert binding.channel_secret_ref != binding.channel_access_token_ref
        assert binding.last_validated_at is None
        assert {row["secret_type"] for row in records} == {
            "LINE_CHANNEL_SECRET", "LINE_CHANNEL_ACCESS_TOKEN"
        }
        rendered = f"{result.model_dump()} {event.payload}"
        for secret in ("line-channel-secret-sentinel", "line-access-token-sentinel"):
            assert secret not in rendered
        assert "ref" not in rendered.lower()


def test_duplicate_and_post_validation_authority_drift_leave_no_partial_state():
    with Session(ENGINE, expire_on_commit=False) as db:
        context = seed(db)
        service = LineChannelConfigurationService(secret_store=store(), token_validator=lambda _token: DESTINATION)
        service.configure(db, context=context, request=request())
        with pytest.raises(LineChannelConfigurationError) as exc_info:
            service.configure(db, context=context, request=request())
        assert exc_info.value.code == "LINE_CHANNEL_ALREADY_CONFIGURED"
        assert db.scalar(select(text("count(*)")).select_from(LineChannelBinding)) == 1
        assert db.scalar(select(text("count(*)")).select_from(secret_records)) == 2

        db.execute(update(TenantMembership).values(membership_status="DISABLED"))
        db.execute(text("DELETE FROM line_channel_bindings"))
        db.execute(text("DELETE FROM secret_records"))
        db.commit()
        with pytest.raises(LineChannelConfigurationError) as exc_info:
            service.configure(db, context=context, request=request())
        assert exc_info.value.code == "LINE_CHANNEL_ADMIN_CONTEXT_INVALID"
        assert db.scalar(select(LineChannelBinding.binding_id)) is None
        assert db.scalar(select(secret_records.c.secret_id)) is None


def test_provider_or_second_secret_failure_rolls_back_everything():
    with Session(ENGINE, expire_on_commit=False) as db:
        context = seed(db)
        with pytest.raises(LineChannelConfigurationError):
            LineChannelConfigurationService(
                secret_store=store(),
                token_validator=lambda _token: (_ for _ in ()).throw(RuntimeError("token-sentinel")),
            ).configure(db, context=context, request=request())
        assert db.scalar(select(LineChannelBinding.binding_id)) is None
        assert db.scalar(select(secret_records.c.secret_id)) is None

        real_store = store()
        class FailSecondStore:
            calls = 0
            def store(self, *args):
                self.calls += 1
                if self.calls == 2:
                    raise RuntimeError("second write failed")
                return real_store.store(*args)
        with pytest.raises(LineChannelConfigurationError):
            LineChannelConfigurationService(
                secret_store=FailSecondStore(), token_validator=lambda _token: DESTINATION
            ).configure(db, context=context, request=request())
        assert db.scalar(select(LineChannelBinding.binding_id)) is None
        assert db.scalar(select(secret_records.c.secret_id)) is None


def test_status_fails_closed_on_cross_tenant_or_secret_type_drift_without_decrypting():
    with Session(ENGINE, expire_on_commit=False) as db:
        context = seed(db)
        service = LineChannelConfigurationService(secret_store=store(), token_validator=lambda _token: DESTINATION)
        service.configure(db, context=context, request=request())
        db.execute(update(secret_records).where(secret_records.c.secret_type == "LINE_CHANNEL_SECRET").values(secret_type="LINE_CHANNEL_ACCESS_TOKEN"))
        db.commit()
        with pytest.raises(LineChannelConfigurationError) as exc_info:
            service.status(db, tenant_id=context.tenant.tenant_id)
        assert exc_info.value.code == "LINE_CHANNEL_CONFIGURATION_INCOMPLETE"


def test_concurrent_singleton_put_creates_one_binding_two_secrets_and_one_audit():
    with Session(ENGINE, expire_on_commit=False) as db:
        context = detached_context(seed(db))
    validation_barrier = Barrier(2)

    def configure() -> str:
        def validate(_token: str) -> str:
            validation_barrier.wait(timeout=5)
            return DESTINATION

        with Session(ENGINE, expire_on_commit=False) as db:
            try:
                result = LineChannelConfigurationService(
                    secret_store=store(),
                    token_validator=validate,
                ).configure(db, context=context, request=request())
                return result.status
            except LineChannelConfigurationError as exc:
                return exc.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda _index: configure(), range(2)))

    assert sorted(outcomes) == ["LINE_CHANNEL_ALREADY_CONFIGURED", "PROVISIONING"]
    with Session(ENGINE) as db:
        binding = db.scalar(select(LineChannelBinding))
        records = db.execute(select(secret_records)).mappings().all()
        assert db.scalar(select(text("count(*)")).select_from(LineChannelBinding)) == 1
        assert len(records) == 2
        assert binding.channel_secret_ref != binding.channel_access_token_ref
        assert binding.last_validated_at is None
        assert {
            (row["tenant_id"], row["secret_type"], row["status"])
            for row in records
        } == {
            (binding.tenant_id, "LINE_CHANNEL_SECRET", "ACTIVE"),
            (binding.tenant_id, "LINE_CHANNEL_ACCESS_TOKEN", "ACTIVE"),
        }
        assert db.scalar(
            select(text("count(*)"))
            .select_from(Event)
            .where(Event.event_type == "line_channel.configuration.succeeded")
        ) == 1


def test_late_configuration_commit_failure_rolls_back_secrets_binding_and_audit():
    with Session(ENGINE, expire_on_commit=False) as db:
        context = detached_context(seed(db))

    class FlushThenFailCommitSession(Session):
        def commit(self) -> None:
            self.flush()
            raise RuntimeError("late configuration commit failure")

    with FlushThenFailCommitSession(ENGINE, expire_on_commit=False) as db:
        with pytest.raises(LineChannelConfigurationError) as exc_info:
            LineChannelConfigurationService(
                secret_store=store(),
                token_validator=lambda _token: DESTINATION,
            ).configure(db, context=context, request=request())
        assert exc_info.value.code == "LINE_CHANNEL_CONFIGURATION_FAILED"
        assert not db.in_transaction()

    with Session(ENGINE) as db:
        assert db.scalar(select(LineChannelBinding.binding_id)) is None
        assert db.scalar(select(secret_records.c.secret_id)) is None
        assert db.scalar(
            select(Event.event_id).where(
                Event.event_type == "line_channel.configuration.succeeded"
            )
        ) is None
