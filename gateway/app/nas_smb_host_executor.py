from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, Protocol
from uuid import UUID

import psycopg
from pgqueuer import PgQueuer
from pgqueuer.adapters.drivers.psycopg import PsycopgDriver
from pgqueuer.adapters.persistence.qb import (
    QueryBuilderEnvironment,
    QueryQueueBuilder,
    QuerySchedulerBuilder,
)
from pgqueuer.domain.settings import DBSettings
from pgqueuer.models import Job
from pgqueuer.queries import Queries
from sqlalchemy import URL, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.background_jobs import NasSmbSyncJobPayload
from app.config import (
    DeploymentMode,
    RuntimeIngestionWorkerSettings,
    get_runtime_ingestion_worker_settings,
)
from app.dify_runtime_adapter import DifyKnowledgeRuntimeAdapter
from app.docling_evidence_normalizer import (
    DoclingEvidenceNormalizer,
    FixedDoclingBackend,
    LocalArtifactPreflight,
)
from app.evidence_normalizer import EvidenceNormalizer
from app.models import (
    KnowledgeSource,
    KnowledgeSourceSyncState,
    MembershipRole,
    Role,
    Tenant,
    TenantMembership,
    secret_records,
)
from app.nas_smb_cifs_mount import (
    CifsMountError,
    CifsMountProfile,
    _findmnt_record,
    mounted_cifs_share,
    require_private_mount_namespace,
)
from app.nas_smb_hero_profile import (
    NAS_SMB_HERO_APPROVED_IPV4,
    NAS_SMB_HERO_SCOPE_REF,
    NAS_SMB_HERO_SHARE_NAME,
    NAS_SMB_HERO_USERNAME,
)
from app.nas_smb_mounted_share_adapter import (
    MaterializedShareSnapshot,
    MountedShareAdapter,
    MountedShareError,
)
from app.nas_smb_sync_service import NasSmbSyncFailed, NasSmbSyncService
from app.pgqueuer_runtime import (
    NAS_SMB_SYNC_ENTRYPOINT,
    PGQUEUER_SCHEMA,
    PgQueuerBackgroundJobDispatcher,
)
from app.runtime_adapter import KnowledgeRuntimeAdapter
from app.runtime_binding import RuntimeBindingAdapterFactory, RuntimeBindingResolver
from app.secret_store import (
    EnvironmentMasterKeyProvider,
    LocalEncryptedSecretStore,
    SecretStore,
    SecretStoreError,
)


_SECRET_TYPE = "NAS_SMB_USERNAME_PASSWORD"
_MOUNTPOINT = Path("/run/aibox-nas-smb")
_MOUNTPOINT_GUARD = Path("/run/aibox-nas-smb.guard")
_MAX_SOURCE_FILE_BYTES = 52_428_800
_SAFE_CODE = re.compile(r"^[A-Z0-9_:-]{1,96}$")
_SYSTEMD_INVOCATION_ID = re.compile(r"^[0-9a-f]{32}$")


class SessionFactory(Protocol):
    def __call__(self) -> AbstractContextManager[Session]: ...


@dataclass(frozen=True)
class NasSmbSyncAuthority:
    credential_ref: UUID


class NasSmbSyncPreparationFailed(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code if _SAFE_CODE.fullmatch(code) else "NAS_SMB:PREPARATION_FAILED"
        super().__init__("NAS / SMB sync preparation failed.")


class NasSmbSyncWorkerError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code if _SAFE_CODE.fullmatch(code) else "WORKER:INVALID_FAILURE_CODE"
        super().__init__("NAS / SMB host worker failed.")


class NasSmbMountpointLifecycleError(RuntimeError):
    code = "NAS_SMB:MOUNTPOINT_LIFECYCLE_REJECTED"

    def __init__(self) -> None:
        super().__init__("NAS / SMB mountpoint lifecycle rejected.")


FindmntOperation = Callable[[CifsMountProfile], Mapping[str, object] | None]


def _invocation_id(value: str | None, effective_uid: int | None) -> str:
    candidate = value if value is not None else os.environ.get("INVOCATION_ID", "")
    current_uid = os.geteuid() if effective_uid is None else effective_uid
    if current_uid != 0 or _SYSTEMD_INVOCATION_ID.fullmatch(candidate) is None:
        raise NasSmbMountpointLifecycleError
    return candidate


def _lstat_absent(path: Path) -> None:
    try:
        path.lstat()
    except FileNotFoundError:
        return
    except OSError:
        raise NasSmbMountpointLifecycleError from None
    raise NasSmbMountpointLifecycleError


def _require_owned_mode(
    metadata: os.stat_result,
    *,
    expected_uid: int,
    expected_gid: int,
    expected_mode: int,
    directory: bool,
) -> None:
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not expected_type(metadata.st_mode)
        or metadata.st_uid != expected_uid
        or metadata.st_gid != expected_gid
        or stat.S_IMODE(metadata.st_mode) != expected_mode
    ):
        raise NasSmbMountpointLifecycleError


def _require_plain_empty_directory(
    path: Path,
    *,
    expected_uid: int,
    expected_gid: int,
) -> None:
    try:
        metadata = path.lstat()
        _require_owned_mode(
            metadata,
            expected_uid=expected_uid,
            expected_gid=expected_gid,
            expected_mode=0o700,
            directory=True,
        )
        if any(path.iterdir()):
            raise NasSmbMountpointLifecycleError
    except NasSmbMountpointLifecycleError:
        raise
    except OSError:
        raise NasSmbMountpointLifecycleError from None


def _guard_contents(
    path: Path,
    *,
    expected_uid: int,
    expected_gid: int,
) -> str:
    flags = os.O_RDONLY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
        try:
            metadata = os.fstat(descriptor)
            _require_owned_mode(
                metadata,
                expected_uid=expected_uid,
                expected_gid=expected_gid,
                expected_mode=0o600,
                directory=False,
            )
            path_metadata = path.lstat()
            if (
                path_metadata.st_dev != metadata.st_dev
                or path_metadata.st_ino != metadata.st_ino
            ):
                raise NasSmbMountpointLifecycleError
            payload = os.read(descriptor, 128)
        finally:
            os.close(descriptor)
        return payload.decode("ascii")
    except NasSmbMountpointLifecycleError:
        raise
    except (OSError, UnicodeDecodeError):
        raise NasSmbMountpointLifecycleError from None


def prepare_mountpoint(
    *,
    mountpoint: Path = _MOUNTPOINT,
    guard_path: Path = _MOUNTPOINT_GUARD,
    invocation_id: str | None = None,
    effective_uid: int | None = None,
    expected_uid: int = 0,
    expected_gid: int = 0,
    findmnt_operation: FindmntOperation = _findmnt_record,
) -> None:
    """Create one invocation-owned plain mountpoint before any credential read."""

    current_invocation = _invocation_id(invocation_id, effective_uid)
    _lstat_absent(mountpoint)
    _lstat_absent(guard_path)
    try:
        os.mkdir(mountpoint, 0o700)
        _require_plain_empty_directory(
            mountpoint,
            expected_uid=expected_uid,
            expected_gid=expected_gid,
        )
        profile = CifsMountProfile(
            NAS_SMB_HERO_APPROVED_IPV4,
            NAS_SMB_HERO_SHARE_NAME,
            mountpoint,
        )
        if findmnt_operation(profile) is not None:
            raise NasSmbMountpointLifecycleError
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_CLOEXEC
            | getattr(os, "O_NOFOLLOW", 0)
        )
        descriptor = os.open(guard_path, flags, 0o600)
        try:
            os.write(descriptor, f"{current_invocation}\n".encode("ascii"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if _guard_contents(
            guard_path,
            expected_uid=expected_uid,
            expected_gid=expected_gid,
        ) != f"{current_invocation}\n":
            raise NasSmbMountpointLifecycleError
    except NasSmbMountpointLifecycleError:
        raise
    except (CifsMountError, OSError):
        raise NasSmbMountpointLifecycleError from None


def cleanup_mountpoint(
    *,
    mountpoint: Path = _MOUNTPOINT,
    guard_path: Path = _MOUNTPOINT_GUARD,
    invocation_id: str | None = None,
    effective_uid: int | None = None,
    expected_uid: int = 0,
    expected_gid: int = 0,
    findmnt_operation: FindmntOperation = _findmnt_record,
) -> None:
    """Remove only the plain mountpoint proven to belong to this invocation."""

    current_invocation = _invocation_id(invocation_id, effective_uid)
    if _guard_contents(
        guard_path,
        expected_uid=expected_uid,
        expected_gid=expected_gid,
    ) != f"{current_invocation}\n":
        raise NasSmbMountpointLifecycleError
    _require_plain_empty_directory(
        mountpoint,
        expected_uid=expected_uid,
        expected_gid=expected_gid,
    )
    try:
        profile = CifsMountProfile(
            NAS_SMB_HERO_APPROVED_IPV4,
            NAS_SMB_HERO_SHARE_NAME,
            mountpoint,
        )
        if findmnt_operation(profile) is not None:
            raise NasSmbMountpointLifecycleError
        mountpoint.rmdir()
        guard_path.unlink()
    except NasSmbMountpointLifecycleError:
        raise
    except (CifsMountError, OSError):
        raise NasSmbMountpointLifecycleError from None


class NasSmbSyncJobProcessor(Protocol):
    def process(self, payload: NasSmbSyncJobPayload) -> None: ...


class NasSmbSyncJobHandler:
    def __init__(self, processor: NasSmbSyncJobProcessor) -> None:
        self._processor = processor

    async def __call__(self, job: Job) -> None:
        try:
            if job.payload is None:
                raise ValueError("payload is required")
            payload = NasSmbSyncJobPayload.from_bytes(job.payload)
        except Exception:
            raise NasSmbSyncWorkerError("WORKER:INVALID_PAYLOAD") from None
        try:
            await asyncio.to_thread(self._processor.process, payload)
        except Exception:
            raise NasSmbSyncWorkerError("WORKER:UNEXPECTED") from None


def register_nas_smb_sync_entrypoint(
    pgqueuer: Any,
    handler: NasSmbSyncJobHandler,
) -> Any:
    @pgqueuer.entrypoint(
        NAS_SMB_SYNC_ENTRYPOINT,
        concurrency_limit=1,
        on_failure="hold",
    )
    async def nas_smb_sync(job: Job) -> None:
        await handler(job)

    return nas_smb_sync


def _canonical_uuid(value: object) -> UUID:
    if not isinstance(value, str):
        raise NasSmbSyncPreparationFailed("NAS_SMB:CREDENTIAL_INVALID")
    try:
        parsed = UUID(value)
    except ValueError:
        raise NasSmbSyncPreparationFailed("NAS_SMB:CREDENTIAL_INVALID") from None
    if str(parsed) != value:
        raise NasSmbSyncPreparationFailed("NAS_SMB:CREDENTIAL_INVALID")
    return parsed


def load_current_nas_smb_authority(
    db: Session,
    payload: NasSmbSyncJobPayload,
) -> NasSmbSyncAuthority:
    tenant = db.scalar(
        select(Tenant).where(
            Tenant.tenant_id == payload.tenant_id,
            Tenant.status == "ACTIVE",
        )
    )
    sources = tuple(
        db.scalars(
            select(KnowledgeSource).where(
                KnowledgeSource.tenant_id == payload.tenant_id,
                KnowledgeSource.source_type == "NAS_SMB",
            )
        ).all()
    )
    if tenant is None or len(sources) != 1 or sources[0].source_id != payload.source_id:
        raise NasSmbSyncPreparationFailed("NAS_SMB:TARGET_NOT_FOUND")
    source = sources[0]
    state = db.scalar(
        select(KnowledgeSourceSyncState).where(
            KnowledgeSourceSyncState.tenant_id == payload.tenant_id,
            KnowledgeSourceSyncState.source_id == payload.source_id,
        )
    )
    if (
        state is None
        or state.scope_kind != "SMB_SHARE"
        or state.scope_ref != NAS_SMB_HERO_SCOPE_REF
        or state.sync_generation != payload.observed_sync_generation
    ):
        raise NasSmbSyncPreparationFailed("NAS_SMB:STALE_REQUEST")
    membership = db.scalar(
        select(TenantMembership).where(
            TenantMembership.tenant_id == payload.tenant_id,
            TenantMembership.membership_id == payload.actor_membership_id,
            TenantMembership.membership_status == "ACTIVE",
        )
    )
    admin_membership_id = db.scalar(
        select(MembershipRole.membership_id)
        .join(
            Role,
            (Role.tenant_id == MembershipRole.tenant_id)
            & (Role.role_id == MembershipRole.role_id),
        )
        .where(
            MembershipRole.tenant_id == payload.tenant_id,
            MembershipRole.membership_id == payload.actor_membership_id,
            Role.name == "TENANT_ADMIN",
            Role.status == "ACTIVE",
        )
    )
    if membership is None or admin_membership_id is None:
        raise NasSmbSyncPreparationFailed("NAS_SMB:ACTOR_UNAUTHORIZED")
    credential_ref = _canonical_uuid(source.credential_ref)
    credential_id = db.scalar(
        select(secret_records.c.secret_id).where(
            secret_records.c.tenant_id == payload.tenant_id,
            secret_records.c.secret_id == credential_ref,
            secret_records.c.secret_type == _SECRET_TYPE,
            secret_records.c.status == "ACTIVE",
        )
    )
    if credential_id != credential_ref:
        raise NasSmbSyncPreparationFailed("NAS_SMB:CREDENTIAL_INVALID")
    return NasSmbSyncAuthority(credential_ref=credential_ref)


def _credentials(value: str) -> tuple[str, str]:
    try:
        decoded = json.loads(value)
        username = decoded["username"]
        password = decoded["password"]
        if (
            not isinstance(username, str)
            or username != NAS_SMB_HERO_USERNAME
            or not isinstance(password, str)
            or not password
        ):
            raise ValueError
        return username, password
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise NasSmbSyncPreparationFailed("NAS_SMB:CREDENTIAL_INVALID") from None


def _runtime_adapter(
    db: Session,
    payload: NasSmbSyncJobPayload,
    secret_store: SecretStore,
    dify_base_url: str,
) -> KnowledgeRuntimeAdapter:
    source = db.scalar(
        select(KnowledgeSource).where(
            KnowledgeSource.tenant_id == payload.tenant_id,
            KnowledgeSource.source_id == payload.source_id,
            KnowledgeSource.source_type == "NAS_SMB",
        )
    )
    if source is None:
        raise NasSmbSyncPreparationFailed("NAS_SMB:TARGET_NOT_FOUND")
    binding = RuntimeBindingResolver.resolve(
        db,
        tenant_id=payload.tenant_id,
        knowledge_base_id=source.knowledge_base_id,
        runtime_type="DIFY",
    )
    transport = RuntimeBindingAdapterFactory.dify_transport(
        db,
        binding=binding,
        secret_store=secret_store,
        base_url=dify_base_url,
        timeout_seconds=30,
    )
    return DifyKnowledgeRuntimeAdapter(transport, discover_dataset_profile=True)


AuthorityOperation = Callable[[Session, NasSmbSyncJobPayload], NasSmbSyncAuthority]
RuntimeAdapterFactory = Callable[[Session, NasSmbSyncJobPayload, SecretStore, str], KnowledgeRuntimeAdapter]
FailureOperation = Callable[..., None]


class BoundNasSmbSyncJobProcessor:
    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        secret_store: SecretStore,
        normalizer: EvidenceNormalizer,
        runtime_adapter_factory: RuntimeAdapterFactory,
        scratch_directory: Path,
        max_file_bytes: int,
        configured_deployment_mode: DeploymentMode,
        app_version: str,
        source_commit_sha: str | None,
        dify_base_url: str = "http://api:5001",
        namespace_guard: Callable[[], None] = require_private_mount_namespace,
        authority_operation: AuthorityOperation = load_current_nas_smb_authority,
        mount_operation: Callable[..., AbstractContextManager[Path]] = mounted_cifs_share,
        share_adapter_factory: Callable[..., MountedShareAdapter] = MountedShareAdapter,
        sync_operation: Callable[..., object] = NasSmbSyncService.sync_once,
        failure_operation: FailureOperation = NasSmbSyncService.record_pre_reconcile_failure,
        mountpoint: Path = _MOUNTPOINT,
    ) -> None:
        self._session_factory = session_factory
        self._secret_store = secret_store
        self._normalizer = normalizer
        self._runtime_adapter_factory = runtime_adapter_factory
        self._scratch_directory = scratch_directory
        self._max_file_bytes = max_file_bytes
        self._configured_deployment_mode = configured_deployment_mode
        self._app_version = app_version
        self._source_commit_sha = source_commit_sha
        self._dify_base_url = dify_base_url
        self._namespace_guard = namespace_guard
        self._authority_operation = authority_operation
        self._mount_operation = mount_operation
        self._share_adapter_factory = share_adapter_factory
        self._sync_operation = sync_operation
        self._failure_operation = failure_operation
        self._mountpoint = mountpoint

    def _record_failure(self, payload: NasSmbSyncJobPayload, code: str) -> None:
        safe_code = code if _SAFE_CODE.fullmatch(code) else "NAS_SMB:PREPARATION_FAILED"
        with self._session_factory() as db:
            self._failure_operation(
                db,
                tenant_id=payload.tenant_id,
                source_id=payload.source_id,
                code=safe_code,
            )

    def process(self, payload: NasSmbSyncJobPayload) -> None:
        snapshot: MaterializedShareSnapshot | None = None
        failure_code: str | None = None
        credential_read_started = False
        try:
            self._namespace_guard()
            with self._session_factory() as db:
                before_authority = self._authority_operation(db, payload)
                credential_read_started = True
                username, password = _credentials(
                    self._secret_store.read(
                        db,
                        payload.tenant_id,
                        before_authority.credential_ref,
                    )
                )
            profile = CifsMountProfile(
                NAS_SMB_HERO_APPROVED_IPV4,
                NAS_SMB_HERO_SHARE_NAME,
                self._mountpoint,
            )
            with self._mount_operation(
                profile,
                username=username,
                password=password,
            ) as mounted_root:
                snapshot = self._share_adapter_factory(
                    mounted_root,
                    expected_scope_ref=NAS_SMB_HERO_SCOPE_REF,
                    max_file_bytes=self._max_file_bytes,
                ).materialize_snapshot(self._scratch_directory)
            with self._session_factory() as db:
                after_authority = self._authority_operation(db, payload)
                if after_authority.credential_ref != before_authority.credential_ref:
                    raise NasSmbSyncPreparationFailed("NAS_SMB:STALE_REQUEST")
                runtime_adapter = self._runtime_adapter_factory(
                    db,
                    payload,
                    self._secret_store,
                    self._dify_base_url,
                )
                self._sync_operation(
                    db,
                    tenant_id=payload.tenant_id,
                    source_id=payload.source_id,
                    actor_membership_id=payload.actor_membership_id,
                    snapshot=snapshot,
                    cleanup_dispatcher=PgQueuerBackgroundJobDispatcher(db),
                    normalizer=self._normalizer,
                    runtime_adapter=runtime_adapter,
                    configured_deployment_mode=self._configured_deployment_mode,
                    app_version=self._app_version,
                    source_commit_sha=self._source_commit_sha,
                )
        except NasSmbSyncPreparationFailed as exc:
            if credential_read_started and exc.code == "NAS_SMB:CREDENTIAL_INVALID":
                failure_code = exc.code
            else:
                return
        except SecretStoreError:
            failure_code = "NAS_SMB:CREDENTIAL_INVALID"
        except NasSmbSyncFailed:
            return
        except (CifsMountError, MountedShareError) as exc:
            failure_code = exc.code
        finally:
            if snapshot is not None:
                try:
                    snapshot.cleanup()
                except MountedShareError as exc:
                    failure_code = exc.code
        if failure_code is not None:
            self._record_failure(payload, failure_code)


def _executor_database_url(settings: RuntimeIngestionWorkerSettings) -> URL:
    if Path(settings.postgres_host).is_absolute():
        return URL.create(
            drivername="postgresql+psycopg",
            username=settings.postgres_user,
            password=settings.postgres_password.get_secret_value(),
            database=settings.postgres_db,
            query={"host": settings.postgres_host},
        )
    return settings.database_url


def build_nas_smb_sync_processor(
    settings: RuntimeIngestionWorkerSettings,
) -> BoundNasSmbSyncJobProcessor:
    preflight = LocalArtifactPreflight(
        manifest_path=settings.normalizer_artifact_manifest,
        tokenizer_root=settings.normalizer_tokenizer_root,
        docling_artifacts_root=settings.docling_artifacts_root,
    )
    normalizer = DoclingEvidenceNormalizer(
        FixedDoclingBackend(
            preflight=preflight,
            tokenizer_root=settings.normalizer_tokenizer_root,
            docling_artifacts_root=settings.docling_artifacts_root,
            ocr_enabled=settings.normalizer_ocr_enabled,
            max_tokens=settings.normalizer_max_tokens,
            num_threads=settings.normalizer_num_threads,
        )
    )
    session_factory = sessionmaker(
        bind=create_engine(
            _executor_database_url(settings),
            pool_pre_ping=True,
            future=True,
        ),
        autoflush=False,
        expire_on_commit=False,
    )
    return BoundNasSmbSyncJobProcessor(
        session_factory=session_factory,
        secret_store=LocalEncryptedSecretStore(EnvironmentMasterKeyProvider()),
        normalizer=normalizer,
        runtime_adapter_factory=_runtime_adapter,
        scratch_directory=settings.runtime_ingestion_scratch_root,
        max_file_bytes=_MAX_SOURCE_FILE_BYTES,
        configured_deployment_mode=settings.deployment_mode,
        app_version=settings.app_version,
        source_commit_sha=settings.source_commit_sha,
        dify_base_url=settings.dify_internal_url,
    )


def _psycopg_database_url(settings: RuntimeIngestionWorkerSettings) -> str:
    return _executor_database_url(settings).render_as_string(hide_password=False).replace(
        "postgresql+psycopg://",
        "postgresql://",
        1,
    )


@asynccontextmanager
async def worker_factory():
    settings = get_runtime_ingestion_worker_settings()
    processor = build_nas_smb_sync_processor(settings)
    queue_settings = DBSettings(db_schema=PGQUEUER_SCHEMA)
    connection = await psycopg.AsyncConnection.connect(
        _psycopg_database_url(settings),
        autocommit=True,
        application_name="aibox-nas-smb-sync-drain",
    )
    driver = PsycopgDriver(connection)
    queries = Queries(
        driver=driver,
        qbe=QueryBuilderEnvironment(settings=queue_settings),
        qbq=QueryQueueBuilder(settings=queue_settings),
        qbs=QuerySchedulerBuilder(settings=queue_settings),
    )
    pgqueuer = PgQueuer(driver, channel=queue_settings.channel, queries=queries)
    register_nas_smb_sync_entrypoint(
        pgqueuer,
        NasSmbSyncJobHandler(processor),
    )
    try:
        async with driver:
            yield pgqueuer
    finally:
        await connection.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI Box NAS / SMB host executor")
    parser.add_argument(
        "operation",
        choices=("mountpoint-prepare", "mountpoint-cleanup"),
    )
    args = parser.parse_args(argv)
    try:
        if args.operation == "mountpoint-prepare":
            prepare_mountpoint()
        else:
            cleanup_mountpoint()
    except NasSmbMountpointLifecycleError as exc:
        print(exc.code, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
