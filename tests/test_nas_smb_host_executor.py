from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import URL

from app.background_jobs import NasSmbSyncJobPayload
from app.nas_smb_cifs_mount import CifsMountError
from app.nas_smb_host_executor import (
    BoundNasSmbSyncJobProcessor,
    NasSmbMountpointLifecycleError,
    NasSmbSyncAuthority,
    NasSmbSyncJobHandler,
    NasSmbSyncPreparationFailed,
    NasSmbSyncWorkerError,
    _executor_database_url,
    _psycopg_database_url,
    cleanup_mountpoint,
    prepare_mountpoint,
    register_nas_smb_sync_entrypoint,
)
from app.nas_smb_hero_profile import NAS_SMB_HERO_SCOPE_REF, NAS_SMB_HERO_USERNAME
from app.secret_store import SecretDecryptionError


_INVOCATION_ID = "0123456789abcdef0123456789abcdef"


def _lifecycle_kwargs(tmp_path: Path) -> dict[str, object]:
    return {
        "mountpoint": tmp_path / "aibox-nas-smb",
        "guard_path": tmp_path / "aibox-nas-smb.guard",
        "invocation_id": _INVOCATION_ID,
        "effective_uid": 0,
        "expected_uid": os.getuid(),
        "expected_gid": os.getgid(),
        "findmnt_operation": lambda _profile: None,
    }


def test_mountpoint_lifecycle_prepares_and_cleans_exact_invocation(
    tmp_path: Path,
) -> None:
    kwargs = _lifecycle_kwargs(tmp_path)

    prepare_mountpoint(**kwargs)

    mountpoint = kwargs["mountpoint"]
    guard_path = kwargs["guard_path"]
    assert isinstance(mountpoint, Path)
    assert isinstance(guard_path, Path)
    assert mountpoint.is_dir()
    assert oct(mountpoint.stat().st_mode & 0o777) == "0o700"
    assert guard_path.read_text(encoding="ascii") == f"{_INVOCATION_ID}\n"
    assert oct(guard_path.stat().st_mode & 0o777) == "0o600"

    cleanup_mountpoint(**kwargs)

    assert not mountpoint.exists()
    assert not guard_path.exists()


@pytest.mark.parametrize("kind", ("directory", "file", "symlink"))
def test_mountpoint_prepare_rejects_any_preexisting_path(
    tmp_path: Path,
    kind: str,
) -> None:
    kwargs = _lifecycle_kwargs(tmp_path)
    mountpoint = kwargs["mountpoint"]
    assert isinstance(mountpoint, Path)
    if kind == "directory":
        mountpoint.mkdir()
    elif kind == "file":
        mountpoint.write_text("occupied", encoding="utf-8")
    else:
        target = tmp_path / "target"
        target.mkdir()
        mountpoint.symlink_to(target, target_is_directory=True)

    with pytest.raises(NasSmbMountpointLifecycleError):
        prepare_mountpoint(**kwargs)


def test_mountpoint_prepare_rejects_preexisting_exact_mount(tmp_path: Path) -> None:
    kwargs = _lifecycle_kwargs(tmp_path)
    kwargs["findmnt_operation"] = lambda _profile: {"fstype": "tmpfs"}

    with pytest.raises(NasSmbMountpointLifecycleError):
        prepare_mountpoint(**kwargs)


@pytest.mark.parametrize("guard_state", ("missing", "wrong-invocation"))
def test_mountpoint_cleanup_refuses_without_matching_guard(
    tmp_path: Path,
    guard_state: str,
) -> None:
    kwargs = _lifecycle_kwargs(tmp_path)
    prepare_mountpoint(**kwargs)
    mountpoint = kwargs["mountpoint"]
    guard_path = kwargs["guard_path"]
    assert isinstance(mountpoint, Path)
    assert isinstance(guard_path, Path)
    if guard_state == "missing":
        guard_path.unlink()
    else:
        guard_path.write_text("f" * 32 + "\n", encoding="ascii")

    with pytest.raises(NasSmbMountpointLifecycleError):
        cleanup_mountpoint(**kwargs)

    assert mountpoint.is_dir()


def test_mountpoint_cleanup_refuses_nonempty_or_mounted_directory(
    tmp_path: Path,
) -> None:
    kwargs = _lifecycle_kwargs(tmp_path)
    prepare_mountpoint(**kwargs)
    mountpoint = kwargs["mountpoint"]
    assert isinstance(mountpoint, Path)
    (mountpoint / "unexpected").write_text("preserve", encoding="utf-8")

    with pytest.raises(NasSmbMountpointLifecycleError):
        cleanup_mountpoint(**kwargs)
    assert mountpoint.is_dir()

    (mountpoint / "unexpected").unlink()
    kwargs["findmnt_operation"] = lambda _profile: {"fstype": "cifs"}
    with pytest.raises(NasSmbMountpointLifecycleError):
        cleanup_mountpoint(**kwargs)
    assert mountpoint.is_dir()


def test_mountpoint_lifecycle_requires_root_and_canonical_invocation(
    tmp_path: Path,
) -> None:
    kwargs = _lifecycle_kwargs(tmp_path)
    kwargs["effective_uid"] = 501
    with pytest.raises(NasSmbMountpointLifecycleError):
        prepare_mountpoint(**kwargs)

    kwargs["effective_uid"] = 0
    kwargs["invocation_id"] = "not-an-invocation"
    with pytest.raises(NasSmbMountpointLifecycleError):
        prepare_mountpoint(**kwargs)


def _database_settings(*, host: str, port: int = 5432) -> SimpleNamespace:
    canonical = URL.create(
        drivername="postgresql+psycopg",
        username="aibox",
        password="secret",
        host=host,
        port=port,
        database="aibox",
    )
    return SimpleNamespace(
        postgres_host=host,
        postgres_port=port,
        postgres_db="aibox",
        postgres_user="aibox",
        postgres_password=SecretStr("secret"),
        database_url=canonical,
    )


def test_executor_database_url_uses_unix_socket_without_tcp_authority() -> None:
    settings = _database_settings(host="/var/lib/aibox/postgres-socket")

    url = _executor_database_url(settings)

    assert url.host is None
    assert url.port is None
    assert url.query["host"] == "/var/lib/aibox/postgres-socket"
    rendered = url.render_as_string(hide_password=False)
    assert "?host=%2Fvar%2Flib%2Faibox%2Fpostgres-socket" in rendered
    assert "@:5432" not in rendered
    assert _psycopg_database_url(settings).startswith("postgresql://")


def test_executor_database_url_preserves_normal_container_database_url() -> None:
    settings = _database_settings(host="postgres")

    assert _executor_database_url(settings) is settings.database_url


def _payload() -> NasSmbSyncJobPayload:
    return NasSmbSyncJobPayload(
        tenant_id=uuid4(),
        source_id=uuid4(),
        actor_membership_id=uuid4(),
        observed_sync_generation=3,
    )


class _SessionFactory:
    @contextmanager
    def __call__(self):
        yield object()


class _SecretStore:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def read(self, _db: object, _tenant_id: object, _secret_id: object) -> str:
        self.events.append("secret-read")
        return json.dumps({"username": NAS_SMB_HERO_USERNAME, "password": "secret"})


class _Snapshot:
    scope_ref = NAS_SMB_HERO_SCOPE_REF

    def __init__(self, events: list[str]) -> None:
        self.events = events

    def cleanup(self) -> None:
        self.events.append("snapshot-cleanup")


def _processor(
    events: list[str],
    *,
    authority_operation=None,
    mount_operation=None,
    failure_operation=None,
) -> BoundNasSmbSyncJobProcessor:
    credential_ref = uuid4()
    authority_calls = 0

    def default_authority(_db: object, _payload: object) -> NasSmbSyncAuthority:
        nonlocal authority_calls
        authority_calls += 1
        events.append(f"authority-{authority_calls}")
        return NasSmbSyncAuthority(credential_ref=credential_ref)

    @contextmanager
    def default_mount(_profile: object, *, username: str, password: str):
        assert username == NAS_SMB_HERO_USERNAME
        assert password == "secret"
        events.append("mount-enter")
        try:
            yield Path("/mounted")
        finally:
            events.append("mount-exit")

    class Adapter:
        def materialize_snapshot(self, _scratch: Path) -> _Snapshot:
            events.append("materialize")
            return _Snapshot(events)

    def adapter_factory(_root: Path, *, expected_scope_ref: str, max_file_bytes: int):
        assert expected_scope_ref == NAS_SMB_HERO_SCOPE_REF
        assert max_file_bytes == 52_428_800
        return Adapter()

    def runtime_adapter_factory(*_args: object):
        events.append("runtime-adapter")
        return object()

    def sync_operation(_db: object, **kwargs: object) -> None:
        assert kwargs["snapshot"].scope_ref == NAS_SMB_HERO_SCOPE_REF
        events.append("sync-once")

    def default_failure(_db: object, **kwargs: object) -> None:
        events.append(f"failure:{kwargs['code']}")

    return BoundNasSmbSyncJobProcessor(
        session_factory=_SessionFactory(),
        secret_store=_SecretStore(events),
        normalizer=object(),
        runtime_adapter_factory=runtime_adapter_factory,
        scratch_directory=Path("/scratch"),
        max_file_bytes=52_428_800,
        configured_deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE",
        app_version="0.1.0",
        source_commit_sha="a" * 40,
        namespace_guard=lambda: events.append("namespace"),
        authority_operation=authority_operation or default_authority,
        mount_operation=mount_operation or default_mount,
        share_adapter_factory=adapter_factory,
        sync_operation=sync_operation,
        failure_operation=failure_operation or default_failure,
    )


def test_exact_lifecycle_unmounts_and_revalidates_before_product_sync() -> None:
    events: list[str] = []
    payload = _payload()
    processor = _processor(events)
    processor.process(payload)
    assert events == [
        "namespace",
        "authority-1",
        "secret-read",
        "mount-enter",
        "materialize",
        "mount-exit",
        "authority-2",
        "runtime-adapter",
        "sync-once",
        "snapshot-cleanup",
    ]


def test_stale_authority_stops_before_secret_mount_and_product_sync() -> None:
    events: list[str] = []

    def reject(_db: object, _payload: object) -> NasSmbSyncAuthority:
        events.append("authority-rejected")
        raise NasSmbSyncPreparationFailed("NAS_SMB:ACTOR_UNAUTHORIZED")

    _processor(events, authority_operation=reject).process(_payload())
    assert events == ["namespace", "authority-rejected"]


def test_mount_failure_records_only_safe_bounded_failure() -> None:
    events: list[str] = []

    @contextmanager
    def fail_mount(_profile: object, **_kwargs: object):
        events.append("mount-enter")
        raise CifsMountError("NAS_SMB:MOUNT_FAILED")
        yield

    _processor(events, mount_operation=fail_mount).process(_payload())
    assert events == [
        "namespace",
        "authority-1",
        "secret-read",
        "mount-enter",
        "failure:NAS_SMB:MOUNT_FAILED",
    ]


def test_invalid_decrypted_credential_records_auth_required_without_mount() -> None:
    events: list[str] = []
    processor = _processor(events)
    processor._secret_store = SimpleNamespace(  # type: ignore[attr-defined]
        read=lambda *_args: json.dumps({"username": "wrong", "password": "secret"})
    )

    processor.process(_payload())

    assert events == [
        "namespace",
        "authority-1",
        "failure:NAS_SMB:CREDENTIAL_INVALID",
    ]


def test_secret_store_decryption_failure_records_auth_required_without_mount() -> None:
    events: list[str] = []
    processor = _processor(events)

    def fail_read(*_args: object) -> str:
        raise SecretDecryptionError("synthetic failure")

    processor._secret_store = SimpleNamespace(read=fail_read)  # type: ignore[attr-defined]

    processor.process(_payload())

    assert events == [
        "namespace",
        "authority-1",
        "failure:NAS_SMB:CREDENTIAL_INVALID",
    ]


def test_second_authority_failure_discards_snapshot_without_sync() -> None:
    events: list[str] = []
    calls = 0

    def drift(_db: object, _payload: object) -> NasSmbSyncAuthority:
        nonlocal calls
        calls += 1
        events.append(f"authority-{calls}")
        if calls == 2:
            raise NasSmbSyncPreparationFailed("NAS_SMB:STALE_REQUEST")
        return NasSmbSyncAuthority(credential_ref=uuid4())

    _processor(events, authority_operation=drift).process(_payload())
    assert events == [
        "namespace",
        "authority-1",
        "secret-read",
        "mount-enter",
        "materialize",
        "mount-exit",
        "authority-2",
        "snapshot-cleanup",
    ]


def test_second_authority_rejects_replaced_credential_after_unmount() -> None:
    events: list[str] = []
    credential_before = uuid4()
    credential_after = uuid4()
    calls = 0

    def replace_credential(_db: object, _payload: object) -> NasSmbSyncAuthority:
        nonlocal calls
        calls += 1
        events.append(f"authority-{calls}")
        return NasSmbSyncAuthority(
            credential_ref=credential_before if calls == 1 else credential_after,
        )

    class RecordingSecretStore:
        def read(self, _db: object, _tenant_id: object, secret_id: object) -> str:
            assert secret_id == credential_before
            events.append("secret-read-before")
            return json.dumps(
                {"username": NAS_SMB_HERO_USERNAME, "password": "secret"},
            )

    processor = _processor(events, authority_operation=replace_credential)
    processor._secret_store = RecordingSecretStore()  # type: ignore[attr-defined]
    processor.process(_payload())

    assert events == [
        "namespace",
        "authority-1",
        "secret-read-before",
        "mount-enter",
        "materialize",
        "mount-exit",
        "authority-2",
        "snapshot-cleanup",
    ]


def test_decryption_failure_is_consumed_by_handler_for_future_retry() -> None:
    events: list[str] = []
    processor = _processor(events)

    def fail_read(*_args: object) -> str:
        raise SecretDecryptionError("synthetic failure")

    processor._secret_store = SimpleNamespace(read=fail_read)  # type: ignore[attr-defined]
    handler = NasSmbSyncJobHandler(processor)

    asyncio.run(handler(SimpleNamespace(payload=_payload().to_bytes())))

    assert events == [
        "namespace",
        "authority-1",
        "failure:NAS_SMB:CREDENTIAL_INVALID",
    ]


def test_handler_rejects_invalid_payload_and_registration_is_purpose_closed() -> None:
    handler = NasSmbSyncJobHandler(SimpleNamespace(process=lambda _payload: None))
    with pytest.raises(NasSmbSyncWorkerError) as exc_info:
        asyncio.run(handler(SimpleNamespace(payload=b"{}")))
    assert exc_info.value.code == "WORKER:INVALID_PAYLOAD"

    class FakePgQueuer:
        def __init__(self) -> None:
            self.registrations: list[tuple[str, int, str]] = []

        def entrypoint(self, name: str, *, concurrency_limit: int, on_failure: str):
            self.registrations.append((name, concurrency_limit, on_failure))
            return lambda function: function

    queue = FakePgQueuer()
    register_nas_smb_sync_entrypoint(queue, handler)
    assert queue.registrations == [("aibox.nas_smb_sync.v1", 1, "hold")]
