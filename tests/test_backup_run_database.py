"""Backup194 transaction contract in task-owned PostgreSQL only."""
import importlib.util
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import models
from app import backup_run_service as service


def test_backup_run_product_sot_exists():
    assert hasattr(models, "BackupRun"), "Product BackupRun SOT is missing"


@pytest.fixture(scope="module")
def engine():
    assert hasattr(models, "BackupRun"), "Product BackupRun SOT is missing"
    if "CAPABILITY_TEST_DATABASE_URL" not in os.environ:
        pytest.skip("Requires the dedicated capability184 PostgreSQL (CAPABILITY_TEST_DATABASE_URL)")
    url = make_url(os.environ["CAPABILITY_TEST_DATABASE_URL"])
    assert url.host == "127.0.0.1" and url.port == 32815
    assert url.database == url.username == "capability184"
    schema = "backup196_" + uuid4().hex
    admin = create_engine(url)
    with admin.begin() as conn:
        assert conn.scalar(text("select current_database()")) == "capability184"
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    # Existing metadata supplies prerequisites, but BackupRun is created by 0027.
    with scoped.begin() as conn:
        models.Base.metadata.create_all(conn, tables=[t for t in models.Base.metadata.sorted_tables
                                                     if t.name != "backup_runs"])
        assert conn.scalar(text("select to_regclass('backup_runs')")) is None
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        path = Path(__file__).parents[1] / "gateway/alembic/versions/0027_backup_runs.py"
        spec = importlib.util.spec_from_file_location("backup196_migration", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
    print(f"isolated_schema={schema}; public untouched; 0027 upgrade executed")
    yield scoped
    scoped.dispose()
    admin.dispose()  # Retain isolated schema as evidence; no broad cleanup.


def scope(engine):
    tenant, deployment, target = uuid4(), uuid4(), uuid4()
    with Session(engine) as db, db.begin():
        db.add(models.Tenant(tenant_id=tenant, name="backup196-test"))
        db.flush()
        db.add(models.Deployment(tenant_id=tenant, deployment_id=deployment,
                                deployment_mode="CUSTOMER_OWNED_CLOUD_PRIVATE", lifecycle_status="ACTIVE"))
    return dict(tenant_id=tenant, deployment_id=deployment, target_id=target)


def start(db, expected, run_id):
    return service.start_run(db, expected_scope=expected, backup_run_id=run_id,
                             source_commit_sha="a"*40, release="test196")


def terminal(row, **changes):
    values = dict(fact_schema_version=1, backup_run_id=str(row.backup_run_id),
                  tenant_id=str(row.tenant_id), deployment_id=str(row.deployment_id),
                  target_id=str(row.target_id), started_at=row.started_at.isoformat().replace("+00:00", "Z"),
                  finished_at=(row.started_at + timedelta(seconds=2)).isoformat().replace("+00:00", "Z"),
                  status="SUCCEEDED", backup_type="AUTHORITATIVE", size_bytes=None,
                  restore_point_id="b"*64, integrity_check_status="PASSED", encryption_status="VERIFIED",
                  error_class=None, error_code=None, source_commit_sha=row.source_commit_sha, release=row.release)
    values.update(changes)
    return json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def counts(db, run_id):
    return (db.scalar(select(func.count()).select_from(models.BackupRun).where(models.BackupRun.backup_run_id == run_id)),
            db.scalar(select(func.count()).select_from(models.Event).where(models.Event.resource_id == str(run_id))))


def test_atomic_start_terminal_replay_and_conflict(engine):
    expected, run_id = scope(engine), uuid4()
    with Session(engine) as db:
        row = start(db, expected, run_id)
        assert counts(db, run_id) == (1, 1)
        raw = terminal(row)
        db.rollback()
        assert counts(db, run_id) == (0, 0)
    with Session(engine) as db, db.begin():
        row = start(db, expected, run_id)
        raw = terminal(row)
    with Session(engine) as db:
        service.publish_terminal(db, expected_scope=expected, raw=raw)
        assert counts(db, run_id) == (1, 2)
        db.rollback()
        assert db.get(models.BackupRun, run_id).status == "RUNNING"
        assert counts(db, run_id) == (1, 1)
    with Session(engine) as db, db.begin():
        service.publish_terminal(db, expected_scope=expected, raw=raw)
        service.publish_terminal(db, expected_scope=expected, raw=raw)
        assert counts(db, run_id) == (1, 2)
        with pytest.raises(service.BackupFactError):
            changed = json.loads(raw)
            changed["restore_point_id"] = "c"*64
            service.publish_terminal(db, expected_scope=expected, raw=json.dumps(changed, sort_keys=True, separators=(",", ":")).encode())
        assert db.get(models.BackupRun, run_id).terminal_digest == service.validate_terminal_fact(raw)[1]


@pytest.mark.parametrize("lifecycle", ["MAINTENANCE", "SUSPENDED", "RETIRED"])
def test_lifecycle_start_gate_does_not_discard_existing_terminal(engine, lifecycle):
    expected, run_id = scope(engine), uuid4()
    with Session(engine) as db, db.begin():
        row = start(db, expected, run_id)
        raw = terminal(row)
    with Session(engine) as db, db.begin():
        db.get(models.Deployment, expected["deployment_id"]).lifecycle_status = lifecycle
    with Session(engine) as db, db.begin():
        service.publish_terminal(db, expected_scope=expected, raw=raw)
        assert db.get(models.BackupRun, run_id).status == "SUCCEEDED"
        with pytest.raises(service.BackupFactError):
            start(db, expected, uuid4())


def test_concurrent_start_and_terminal_have_one_event_each(engine):
    expected, run_id = scope(engine), uuid4()
    def begin():
        with Session(engine) as db, db.begin():
            return terminal(start(db, expected, run_id))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(lambda _: begin(), range(2)))
    assert first == second
    def finish():
        with Session(engine) as db, db.begin():
            service.publish_terminal(db, expected_scope=expected, raw=first)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: finish(), range(2)))
    with Session(engine) as db:
        assert counts(db, run_id) == (1, 2)


def test_unknown_run_and_foreign_scope_are_rejected(engine):
    own, foreign, run_id = scope(engine), scope(engine), uuid4()
    with Session(engine) as db, db.begin():
        row = start(db, own, run_id)
        raw = terminal(row)
        for expected, attempted in [(foreign, raw), (own, terminal(row, backup_run_id=str(uuid4()))),
                                    ({**own, "target_id": uuid4()}, raw)]:
            with pytest.raises(service.BackupFactError):
                service.publish_terminal(db, expected_scope=expected, raw=attempted)
        assert counts(db, run_id) == (1, 1)


@pytest.mark.parametrize("changes", [dict(finished_at=__import__('datetime').datetime(2026, 1, 1)), dict(status="UNKNOWN"),
    dict(size_bytes=1), dict(integrity_check_status="PASSED"), dict(terminal_digest="a"*64)])
def test_database_rejects_invalid_running_shape(engine, changes):
    expected, run_id = scope(engine), uuid4()
    with Session(engine) as db:
        row = start(db, expected, run_id)
        for key, value in changes.items():
            setattr(row, key, value)
        with pytest.raises((IntegrityError, TypeError)):
            db.flush()
        db.rollback()
        assert counts(db, run_id) == (0, 0)


def test_composite_fk_rejects_other_tenant_deployment(engine):
    own, foreign, run_id = scope(engine), scope(engine), uuid4()
    with Session(engine) as db:
        row = start(db, own, run_id)
        row.deployment_id = foreign["deployment_id"]
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()
        assert counts(db, run_id) == (0, 0)


@pytest.mark.parametrize("changes", [dict(restore_point_id=None), dict(terminal_digest=None),
    dict(error_code="RAW_EXCEPTION"), dict(encryption_status="PENDING"), dict(size_bytes=-1)])
def test_database_rejects_invalid_succeeded_shape(engine, changes):
    expected, run_id = scope(engine), uuid4()
    with Session(engine) as db:
        row = start(db, expected, run_id)
        service.publish_terminal(db, expected_scope=expected, raw=terminal(row))
        for key, value in changes.items():
            setattr(row, key, value)
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()
        assert counts(db, run_id) == (0, 0)


def test_failed_terminal_and_older_late_run_preserve_newer_fact(engine):
    expected, older, newer = scope(engine), uuid4(), uuid4()
    with Session(engine) as db, db.begin():
        raw_old = terminal(start(db, expected, older), status="FAILED", restore_point_id=None,
                           integrity_check_status="FAILED", encryption_status="PENDING",
                           error_class="INTEGRITY", error_code="INTEGRITY_FAILED")
        raw_new = terminal(start(db, expected, newer))
        service.publish_terminal(db, expected_scope=expected, raw=raw_new)
    with Session(engine) as db, db.begin():
        service.publish_terminal(db, expected_scope=expected, raw=raw_old)
        assert db.get(models.BackupRun, newer).terminal_digest == service.validate_terminal_fact(raw_new)[1]
        assert db.get(models.BackupRun, older).status == "FAILED"
        failure = db.scalar(select(models.Event).where(models.Event.resource_id == str(older),
                            models.Event.event_type == "backup.failed"))
        assert failure.severity == "MEDIUM" and failure.source == "backup_run.publisher"
        assert "restore_point_id" not in failure.payload and "release" not in failure.payload


@pytest.mark.parametrize("phase", ["start", "terminal"])
def test_event_failure_rolls_back_run_atomically(engine, phase):
    from sqlalchemy import event
    expected, run_id = scope(engine), uuid4()
    if phase == "terminal":
        with Session(engine) as db, db.begin():
            raw = terminal(start(db, expected, run_id))
    def fail_event(session, _context, _instances):
        if any(isinstance(obj, models.Event) and obj.resource_id == str(run_id) for obj in session.new):
            raise RuntimeError("injected Event persistence failure")
    with Session(engine) as db:
        event.listen(db, "before_flush", fail_event)
        with pytest.raises(RuntimeError, match="injected"):
            with db.begin():
                if phase == "start":
                    start(db, expected, run_id)
                else:
                    service.publish_terminal(db, expected_scope=expected, raw=raw)
        event.remove(db, "before_flush", fail_event)
    with Session(engine) as independent:
        assert counts(independent, run_id) == ((0, 0) if phase == "start" else (1, 1))
        if phase == "terminal":
            assert independent.get(models.BackupRun, run_id).status == "RUNNING"


def test_preloaded_session_cannot_overwrite_other_committed_terminal(engine):
    expected, run_id = scope(engine), uuid4()
    with Session(engine) as db, db.begin():
        raw = terminal(start(db, expected, run_id))
    with Session(engine) as stale:
        cached = stale.get(models.BackupRun, run_id)
        assert cached.status == "RUNNING"
        with Session(engine) as writer, writer.begin():
            service.publish_terminal(writer, expected_scope=expected, raw=raw)
        changed = json.loads(raw)
        changed["restore_point_id"] = "c"*64
        with pytest.raises(service.BackupFactError, match="TERMINAL_FACT_MISMATCH"):
            service.publish_terminal(stale, expected_scope=expected,
                raw=json.dumps(changed, sort_keys=True, separators=(",", ":")).encode())
        stale.rollback()
    with Session(engine) as independent:
        assert counts(independent, run_id) == (1, 2)
        assert independent.get(models.BackupRun, run_id).terminal_digest == service.validate_terminal_fact(raw)[1]


def test_preloaded_deployment_lifecycle_is_refreshed_under_lock(engine):
    expected = scope(engine)
    with Session(engine) as stale:
        parent = stale.get(models.Deployment, expected["deployment_id"])
        assert parent.lifecycle_status == "ACTIVE"
        with Session(engine) as writer, writer.begin():
            writer.get(models.Deployment, expected["deployment_id"]).lifecycle_status = "RETIRED"
        with pytest.raises(service.BackupFactError, match="DEPLOYMENT_NOT_ACTIVE"):
            start(stale, expected, uuid4())
        stale.rollback()


@pytest.mark.parametrize("changes", [dict(error_class=None), dict(error_code=None),
    dict(error_class="EXECUTION"), dict(finished_at=None), dict(terminal_digest=None)])
def test_database_rejects_invalid_failed_shape(engine, changes):
    expected, run_id = scope(engine), uuid4()
    with Session(engine) as db:
        row = start(db, expected, run_id)
        service.publish_terminal(db, expected_scope=expected, raw=terminal(row, status="FAILED",
            restore_point_id=None, integrity_check_status="FAILED", encryption_status="PENDING",
            error_class="INTEGRITY", error_code="INTEGRITY_FAILED"))
        for key, value in changes.items():
            setattr(row, key, value)
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()
        assert counts(db, run_id) == (0, 0)


def test_conflict197_scope_terminal_replay_and_unknown_are_bounded(engine):
    callback = getattr(service, "record_terminal_conflict", None)
    assert callable(callback), "bounded conflict Event missing"
    expected, run_id = scope(engine), uuid4()
    with Session(engine) as db, db.begin():
        raw = terminal(start(db, expected, run_id))
        service.publish_terminal(db, expected_scope=expected, raw=raw)
    wrong_scope = json.loads(raw)
    wrong_scope["target_id"] = str(uuid4())
    attempted = json.dumps(wrong_scope, sort_keys=True, separators=(",", ":")).encode()
    def conflict():
        with Session(engine) as db, db.begin():
            callback(db, expected_scope=expected, raw=attempted)
    conflict()
    conflict()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: conflict(), range(2)))
    with Session(engine) as db, db.begin():
        events = list(db.scalars(select(models.Event).where(models.Event.resource_id == str(run_id),
                            models.Event.event_type == "backup.run_conflict")))
        assert len(events) == 1 and events[0].severity == "MEDIUM"
        assert events[0].payload == dict(run_id=str(run_id), reason="SCOPE_MISMATCH",
                                        attempt_digest=service.validate_terminal_fact(attempted)[1])
        assert str(wrong_scope["target_id"]) not in json.dumps(events[0].payload)
        changed = json.loads(raw)
        changed["restore_point_id"] = "c"*64
        callback(db, expected_scope=expected, raw=json.dumps(changed, sort_keys=True, separators=(",", ":")).encode())
        unknown = json.loads(raw)
        unknown["backup_run_id"] = str(uuid4())
        assert callback(db, expected_scope=expected, raw=json.dumps(unknown, sort_keys=True, separators=(",", ":")).encode()) is None
        assert db.get(models.BackupRun, run_id).terminal_digest == service.validate_terminal_fact(raw)[1]
        assert counts(db, run_id) == (1, 4)
    foreign = scope(engine)
    with Session(engine) as db, db.begin():
        assert callback(db, expected_scope=foreign, raw=raw) is None
        assert db.scalar(select(func.count()).select_from(models.Event).where(models.Event.tenant_id == foreign["tenant_id"])) == 0


def test_publisher197_real_transaction_safe_output_and_separate_conflict(engine, tmp_path, monkeypatch, capsys):
    path = Path(__file__).parents[1] / "scripts/backup_run_publisher.py"
    spec = importlib.util.spec_from_file_location("backup197_real_publisher", path)
    pub = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pub)
    expected, run_id = scope(engine), uuid4()
    scope_path, result_path = tmp_path / "scope", tmp_path / "PRIVATE_SENTINEL"
    scope_path.write_bytes(json.dumps({k: str(v) for k, v in expected.items()}, sort_keys=True, separators=(",", ":")).encode())
    scope_path.chmod(0o600)
    monkeypatch.setattr(pub, "EXPECTED_SCOPE_PATH", scope_path)
    private = pub.read_private
    handoff_root = tmp_path / "runs"
    handoff_root.mkdir(mode=0o700)
    monkeypatch.setattr(pub, "START_HANDOFF_ROOT", handoff_root)
    writer = pub.write_start_handoff
    def handoff_owner(root, identifier, raw, *, expected_uid):
        assert expected_uid == 0
        return writer(root, identifier, raw, expected_uid=os.getuid())
    monkeypatch.setattr(pub, "write_start_handoff", handoff_owner)
    def test_owner(path, *, expected_uid):
        assert expected_uid == 0  # Production call still explicitly demands root.
        return private(path, expected_uid=os.getuid())
    monkeypatch.setattr(pub, "read_private", test_owner)
    monkeypatch.setattr(pub, "session_factory", lambda: lambda: Session(engine))
    monkeypatch.setenv("AI_BOX_SOURCE_COMMIT_SHA", "a"*40)
    monkeypatch.setenv("APP_VERSION", "test197")
    assert pub.main(["start", "--run-id", str(run_id)]) == 0
    with Session(engine) as db:
        raw = terminal(db.get(models.BackupRun, run_id))
    result_path.write_bytes(raw)
    result_path.chmod(0o600)
    assert pub.main(["terminal", "--result-file", str(result_path)]) == 0
    assert pub.main(["terminal", "--result-file", str(result_path)]) == 0
    changed = json.loads(raw)
    changed["restore_point_id"] = "c"*64
    result_path.write_bytes(json.dumps(changed, sort_keys=True, separators=(",", ":")).encode())
    assert pub.main(["terminal", "--result-file", str(result_path)]) == 2
    assert pub.main(["terminal", "--result-file", str(result_path)]) == 2
    output = capsys.readouterr()
    assert "PRIVATE_SENTINEL" not in output.out + output.err

    assert "tenant_id" not in output.out + output.err
    assert "TERMINAL_FACT_MISMATCH" in output.err
    with Session(engine) as db:
        assert counts(db, run_id) == (1, 3)
        assert db.get(models.BackupRun, run_id).terminal_digest == service.validate_terminal_fact(raw)[1]
        baseline = db.scalar(select(func.count()).select_from(models.Event))
    result_path.write_bytes(b'{"secret":"PRIVATE_SENTINEL"}')
    assert pub.main(["terminal", "--result-file", str(result_path)]) == 2
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(models.Event)) == baseline
    output = capsys.readouterr()
    assert "PRIVATE_SENTINEL" not in output.out + output.err


def test_handoff199_committed_frozen_run_replay_and_write_failure(engine, tmp_path, monkeypatch, capsys):
    path = Path(__file__).parents[1] / "scripts/backup_run_publisher.py"
    spec = importlib.util.spec_from_file_location("backup199_publisher", path)
    pub = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pub)
    assert hasattr(pub, "START_HANDOFF_ROOT"), "fixed private handoff root missing"
    expected, run_id = scope(engine), uuid4()
    scope_path = tmp_path / "scope"
    scope_path.write_bytes(json.dumps({k:str(v) for k,v in expected.items()},sort_keys=True,separators=(",", ":")).encode())
    scope_path.chmod(0o600)
    root = tmp_path / "runs"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(pub, "EXPECTED_SCOPE_PATH", scope_path)
    monkeypatch.setattr(pub, "START_HANDOFF_ROOT", root)
    private, writer = pub.read_private, pub.write_start_handoff
    monkeypatch.setattr(pub, "read_private", lambda p, *, expected_uid: private(p, expected_uid=os.getuid()))
    def local_writer(r, identifier, raw, *, expected_uid):
        assert expected_uid == 0
        # Commit must be observable from an independent connection before file publication.
        with Session(engine) as db:
            assert counts(db, run_id) == (1, 1)
        return writer(r, identifier, raw, expected_uid=os.getuid())
    monkeypatch.setattr(pub, "write_start_handoff", local_writer)
    monkeypatch.setattr(pub, "session_factory", lambda: lambda: Session(engine))
    monkeypatch.setenv("AI_BOX_SOURCE_COMMIT_SHA", "a"*40)
    monkeypatch.setenv("APP_VERSION", "test199")
    assert pub.main(["start", "--run-id", str(run_id)]) == 0
    artifact = root / (str(run_id)+".start.json")
    raw = artifact.read_bytes()
    with Session(engine) as db:
        row = db.get(models.BackupRun, run_id)
        expected_fact = dict(handoff_schema_version=1,fact_schema_version=1,
            backup_run_id=str(run_id), **{k:str(v) for k,v in expected.items()},
            started_at=row.started_at.isoformat().replace("+00:00","Z"),
            backup_type=row.backup_type,source_commit_sha=row.source_commit_sha,release=row.release,status=row.status)
    assert raw == json.dumps(expected_fact,ensure_ascii=False,sort_keys=True,separators=(",", ":")).encode()
    assert pub.main(["start", "--run-id", str(run_id)]) == 0
    assert artifact.read_bytes() == raw
    artifact.write_bytes(b'{"different":true}')
    assert pub.main(["start", "--run-id", str(run_id)]) == 2
    assert artifact.read_bytes() == b'{"different":true}'
    with Session(engine) as db:
        assert counts(db,run_id) == (1,1) and db.get(models.BackupRun,run_id).status == "RUNNING"
    output = capsys.readouterr()
    assert "started_at" not in output.out + output.err
    assert "tenant_id" not in output.out + output.err
    assert str(root) not in output.out + output.err
    # Fresh Run commit survives filesystem failure, and retry repairs only handoff.
    next_run = uuid4()
    root.chmod(0o755)
    assert pub.main(["start", "--run-id", str(next_run)]) == 2
    with Session(engine) as db:
        assert counts(db,next_run) == (1,1)
        before = db.get(models.BackupRun,next_run).started_at
        assert db.get(models.BackupRun,next_run).status == "RUNNING"
    assert not (root / (str(next_run)+".start.json")).exists()
    root.chmod(0o700)
    assert pub.main(["start", "--run-id", str(next_run)]) == 0
    with Session(engine) as db:
        assert counts(db,next_run) == (1,1)
        assert db.get(models.BackupRun,next_run).started_at == before
