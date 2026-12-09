#!/usr/bin/env python3
"""Run the opt-in backend tests against disposable, synthetic CI fixtures."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid
from xml.etree import ElementTree

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parents[1]
PG_IMAGE = 'postgres:16.10-bookworm@sha256:38471f330eb885e04de130b768d6db4e10469e2311879c7e5c699f6d2d8a1c74'
SERVICE_LABEL = 'org.aibox.validation=specialized-postgres'
ADMIN = 'aibox_validation'
PASSWORD = 'synthetic-validation-only'
HOST = '127.0.0.1'
FIXED_PORTS = {32815, 32817, 32818}
PG_DATA = '/var/lib/postgresql/data'


@dataclass(frozen=True)
class Database:
    name: str
    role: str
    port: int
    revision: str | None = None
    create_database: bool = False

    def dsn(self, driver: str = 'postgresql+psycopg', password: bool = True) -> str:
        credentials = f'{self.role}:{PASSWORD}' if password else self.role
        return f'{driver}://{credentials}@{HOST}:{self.port}/{self.name}'


@dataclass(frozen=True)
class Suite:
    name: str
    expected: int
    tests: tuple[str, ...]
    database: Database | None = None
    env: dict[str, str] = field(default_factory=dict)
    queue: bool = False


def check_fresh_catalog(databases: set[str], roles: set[str], empty: bool) -> None:
    if databases != {'postgres', 'template0', 'template1', ADMIN} or roles != {ADMIN} or not empty:
        raise ValueError('A fresh PostgreSQL service is required; existing databases, roles or objects found')


def verify_junit(path: Path, expected: int) -> None:
    cases = list(ElementTree.parse(path).iter('testcase'))
    flagged = [case.get('name', '') for case in cases if any(
        child.tag in {'skipped', 'failure', 'error'} for child in case
    )]
    if flagged or len(cases) != expected:
        raise ValueError(f'Expected {expected} clean passes, got {len(cases)} JUnit cases; non-passing: {flagged}')


def publish_junit(raw_report: Path, report: Path) -> list[dict]:
    xml = ElementTree.Element('testsuites')
    suite = ElementTree.SubElement(xml, 'testsuite', {'name': report.stem})
    results = []
    outcomes = {'error': 'error', 'failure': 'failed', 'skipped': 'skipped'}
    for item in ElementTree.parse(raw_report).iter('testcase'):
        identity = {field: item.get(field, '') for field in ('classname', 'name')}
        if not identity['name'] or (
            not identity['classname'] and item.find('skipped') is None and item.find('error') is None
        ):
            raise ValueError('JUnit testcase identity is required')
        elapsed = float(item.get('time', '0'))
        if not math.isfinite(elapsed) or elapsed < 0:
            raise ValueError('JUnit test duration must be finite and nonnegative')
        case = ElementTree.SubElement(suite, 'testcase', {**identity, 'time': str(elapsed)})
        verdict = 'passed'
        for tag, outcome in outcomes.items():
            result = item.find(tag)
            if result is not None:
                verdict = outcome
                status = ElementTree.SubElement(case, tag)
                if tag == 'skipped' and result.get('type') == 'pytest.xfail':
                    verdict = 'xfailed'
                    status.set('type', 'pytest.xfail')
                break
        results.append({**identity, 'outcome': verdict, 'elapsed_seconds': elapsed})
    status_counts = {outcome: sum(row['outcome'] == outcome for row in results)
                     for outcome in ('failed', 'error', 'skipped', 'xfailed')}
    suite.attrib.update({
        'tests': str(len(results)), 'failures': str(status_counts['failed']), 'errors': str(status_counts['error']),
        'skipped': str(status_counts['skipped'] + status_counts['xfailed']),
        'time': str(sum(row['elapsed_seconds'] for row in results)),
    })
    ElementTree.ElementTree(xml).write(report, encoding='utf-8', xml_declaration=True)
    return results


def check_base_environment() -> None:
    if os.getenv('DEPLOYMENT_ENVIRONMENT') != 'TEST' or os.getenv('RUN_DATABASE_INTEGRATION') != '1':
        raise ValueError('Specialized validation requires DEPLOYMENT_ENVIRONMENT=TEST and RUN_DATABASE_INTEGRATION=1')
    if any(os.path.lexists(path / '.env') for path in (ROOT, ROOT / 'gateway')):
        raise ValueError('Specialized validation requires a checkout without .env files')


def local_docker() -> tuple[str, ...]:
    endpoint = subprocess.check_output(
        ['docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'], text=True,
    ).strip()
    if not endpoint.startswith('unix:///') or not Path(endpoint.removeprefix('unix://')).is_socket():
        raise ValueError('Specialized validation requires a local Docker Unix socket')
    return ('docker', '--host', endpoint)


def service_ports(docker: tuple[str, ...], container: str, *, isolated: bool) -> set[int]:
    if not re.fullmatch(r'[0-9a-f]{64}', container):
        raise ValueError('An exact PostgreSQL container ID is required')
    values, = json.loads(subprocess.check_output([*docker, 'inspect', '--type', 'container', container]))
    config = values['Config']
    label, _, expected_value = SERVICE_LABEL.partition('=')
    if (values['Id'] != container or config['Image'] != PG_IMAGE or
            config['Labels'].get(label) != expected_value or not values['State']['Running']):
        raise ValueError('The PostgreSQL container does not match the specialized validation service')
    settings = dict(entry.split('=', 1) for entry in config['Env'])
    if any(settings.get(key) != value for key, value in {
        'POSTGRES_USER': ADMIN, 'POSTGRES_DB': ADMIN, 'POSTGRES_PASSWORD': PASSWORD,
    }.items()):
        raise ValueError('The PostgreSQL service must use the synthetic validation bootstrap')
    host_config = values['HostConfig']
    mounts = (values.get('Mounts') or []) + (host_config.get('Mounts') or [])
    if (settings.get('PGDATA') != PG_DATA or set(host_config.get('Tmpfs') or {}) != {PG_DATA} or
            host_config.get('Binds') or host_config.get('VolumesFrom') or any(
                mount.get('Type') != 'tmpfs' or mount.get('Destination', mount.get('Target')) != PG_DATA
                for mount in mounts
            )):
        raise ValueError('The PostgreSQL service requires temporary data storage at the configured PGDATA path only')
    ports = values['NetworkSettings']['Ports']
    if set(ports) != {'5432/tcp'} or not ports['5432/tcp'] or any(
        binding['HostIp'] != HOST for binding in ports['5432/tcp']
    ):
        raise ValueError('The PostgreSQL service must publish only loopback PostgreSQL ports')
    published = {int(binding['HostPort']) for binding in ports['5432/tcp']}
    if isolated:
        if len(published) != 1 or published & FIXED_PORTS:
            raise ValueError('The backup fixture requires a single dedicated loopback port')
    elif not FIXED_PORTS < published or len(published) != len(FIXED_PORTS) + 1:
        raise ValueError('The PostgreSQL service must expose its three fixed fixture ports and a primary port')
    return published


def admin_connection(port: int) -> psycopg.Connection:
    return psycopg.connect(
        host=HOST, hostaddr=HOST, port=port, dbname=ADMIN, user=ADMIN, password=PASSWORD,
        connect_timeout=5, autocommit=True,
    )


def verify_cluster(docker: tuple[str, ...], container: str, ports: set[int]) -> None:
    query = 'SELECT system_identifier FROM pg_control_system()'
    directory_query = 'SHOW data_directory'
    execute = (*docker, 'exec', container)
    psql = (*execute, 'psql', '-X', '-U', ADMIN, '-d', ADMIN, '-Atc')
    subprocess.run(
        [*execute, 'pg_isready', '-U', ADMIN, '-d', ADMIN],
        check=True, stdout=subprocess.DEVNULL,
    )
    directory = subprocess.check_output([*psql, directory_query], text=True).strip()
    target = subprocess.check_output([*execute, 'readlink', '-f', '--', PG_DATA], text=True).strip()
    kind = subprocess.check_output([*execute, 'stat', '-f', '-c', '%T', '--', PG_DATA], text=True).strip()
    if directory != PG_DATA or target != PG_DATA or kind != 'tmpfs':
        raise ValueError('The PostgreSQL data directory is not the canonical fixture tmpfs')
    identifier = int(subprocess.check_output([*psql, query], text=True))
    for port in sorted(ports):
        with admin_connection(port) as connection:
            reported, = connection.execute(query).fetchone()
            if reported != identifier:
                raise ValueError('A fixture port does not belong to the dedicated PostgreSQL cluster')
            tcp_directory, = connection.execute(directory_query).fetchone()
            if tcp_directory != PG_DATA:
                raise ValueError('The PostgreSQL data directory reported via a fixture port differs from its tmpfs')


def provision(port: int, databases: list[Database]) -> None:
    with admin_connection(port) as connection:
        database_names = {row[0] for row in connection.execute('SELECT datname FROM pg_database')}
        roles = {row[0] for row in connection.execute("SELECT rolname FROM pg_roles WHERE rolname !~ '^pg_'")}
        empty, = connection.execute("""
            SELECT NOT EXISTS (SELECT 1 FROM pg_namespace
               WHERE nspname NOT IN ('pg_catalog', 'information_schema', 'public', 'pg_toast'))
               AND NOT EXISTS (SELECT 1 FROM pg_class WHERE relnamespace = 'public'::regnamespace)
               AND NOT EXISTS (SELECT 1 FROM pg_proc WHERE pronamespace = 'public'::regnamespace)
               AND NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname <> 'plpgsql')
        """).fetchone()
        check_fresh_catalog(database_names, roles, empty)
        for database in databases:
            if database.role not in roles:
                privilege = sql.SQL(' CREATEDB') if database.create_database else sql.SQL('')
                connection.execute(sql.SQL('CREATE ROLE {} LOGIN PASSWORD {}{}').format(
                    sql.Identifier(database.role), sql.Literal(PASSWORD), privilege,
                ))
                roles.add(database.role)
            connection.execute(sql.SQL('CREATE DATABASE {} OWNER {} TEMPLATE template0').format(
                sql.Identifier(database.name), sql.Identifier(database.role),
            ))
            connection.execute(sql.SQL('REVOKE CONNECT ON DATABASE {} FROM PUBLIC').format(
                sql.Identifier(database.name),
            ))


def fixture_env(docker: tuple[str, ...]) -> dict[str, str]:
    operating_system = ('PATH', 'HOME', 'TMPDIR', 'TEMP', 'TMP', 'LANG', 'LC_ALL')
    return {key: os.environ[key] for key in operating_system if key in os.environ} | {
        'DOCKER_HOST': docker[-1],
        'PATH': os.pathsep.join((str(Path(sys.executable).parent), os.environ.get('PATH', os.defpath))),
        'PYTHONDONTWRITEBYTECODE': '1',
        'BOOTSTRAP_TOKEN': PASSWORD,
        'POSTGRES_PASSWORD': PASSWORD,
        'DEPLOYMENT_MODE': 'CUSTOMER_OWNED_CLOUD_PRIVATE',
        'DEPLOYMENT_ENVIRONMENT': 'TEST',
        'AI_BOX_PUBLIC_ORIGIN': 'http://localhost:8080',
        'AI_BOX_KEYCLOAK_PUBLIC_ORIGIN': 'http://localhost:8081',
        'AI_BOX_LINE_HANDOFF_ENABLED': 'false',
        'AI_BOX_LINE_HANDOFF_KEY_POLICY_JSON': '{"v1":null}',
        'AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE': '0',
        'AI_BOX_LINE_HANDOFF_CONFIG_GENERATION': '1',
        'RUN_DATABASE_INTEGRATION': '1',
    }


def database_env(database: Database) -> dict[str, str]:
    return {
        'POSTGRES_DB': database.name, 'POSTGRES_USER': database.role,
        'POSTGRES_HOST': HOST, 'POSTGRES_PORT': str(database.port),
    }


def seed_nas_branch() -> None:
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    docker = local_docker()
    container = os.environ.get('AIBOX_VALIDATION_POSTGRES_CONTAINER', '')
    ports = service_ports(docker, container, isolated=False)
    if int(os.environ['POSTGRES_PORT']) not in ports - FIXED_PORTS:
        raise ValueError('The NAS branch seed requires the primary fixture port')
    verify_cluster(docker, container, ports)
    sys.path[:0] = [str(ROOT / 'gateway'), str(ROOT / 'tests')]
    from app.external_source_document_service import ExternalSourceDocumentService
    from app.models import Conversation, Message, MessageCitation
    from test_nas_smb_source_acl_policy_database import ENGINE, _admin_context, _object, _seed, _service

    if ENGINE.url.host != HOST or ENGINE.url.database != 'aibox_merge_nas_validation':
        raise ValueError('The NAS seed requires its specialized migration database')
    with Session(ENGINE) as db:
        identity = db.execute(text('SELECT current_database(), current_user')).one()
        revision = db.scalar(text('SELECT version_num FROM alembic_version'))
        if (tuple(identity) != ('aibox_merge_nas_validation', 'aibox') or
                revision != '0024_nas_source_acl_policy' or db.scalar(text('SELECT count(*) FROM tenants')) != 0):
            raise ValueError('The NAS seed requires a fresh NAS-branch migration fixture')
        context = _seed(db)
        admin = _admin_context(db, context)
        version, _ = ExternalSourceDocumentService.prepare_version(
            db, context=context, source_object=_object('e' * 64),
        )
        service = _service()
        service.save_draft(db, context=admin, expected_version=0,
                           subjects=(('MEMBERSHIP', context.actor_membership_id),))
        service.activate(db, context=admin, expected_version=1,
                         legacy_resolution='SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS')
        conversation = Conversation(
            tenant_id=context.tenant_id, owner_membership_id=context.actor_membership_id, origin_channel='WEB',
        )
        db.add(conversation)
        db.flush()
        message = Message(
            tenant_id=context.tenant_id, conversation_id=conversation.conversation_id,
            ordinal=1, role='ASSISTANT', channel='WEB', content='Synthetic migration fixture',
            answer_status='PARTIAL', trace_id='synthetic-nas-migration',
        )
        db.add(message)
        db.flush()
        db.add(MessageCitation(
            tenant_id=context.tenant_id,
            message_id=message.message_id, message_role='ASSISTANT', ordinal=1,
            document_id=version.document_id, document_version_id=version.document_version_id,
            locator_json={'page': 1}, display_snapshot_json={'title': 'Synthetic document'},
            source_snapshot_json={'source': 'Synthetic fixture'},
        ))
        db.commit()


def pg_suites(port: int) -> tuple[list[Suite], tuple[Database, Database]]:
    capability = Database('capability184', 'capability184', 32815)
    once = Database('reminder145', 'reminder145', port, 'head', create_database=True)
    recipient = Database('aibox_reminder242_test', 'aibox_reminder242_test', 32817, 'head')
    push = Database('aibox_reminder248_test', 'aibox_reminder248_test', 32818, '0028_periodic_reminder_schedules')
    merge = Database('aibox_merge_validation', 'aibox', port, 'head')
    nas = Database('aibox_merge_nas_validation', 'aibox', port, '0024_nas_source_acl_policy')
    line = Database('aibox_merge_line_validation', 'aibox', port, '0024_line_direct_link_v3_schema')
    security = Database('aibox_security67', 'aibox_security67', port)
    export = Database('aibox_pm79_83', 'aibox_export_validation', port)
    delete = Database('aibox_pm79_delete88', 'aibox_delete_validation', port)
    scheduler = Database('scheduler_probe_145', 'scheduler_probe', port)
    return [
        Suite('reminder-push', 99, ('test_reminder_push_run_database.py',
              'test_reminder_push_worker_database.py', 'test_reminder_push_worker_queue.py'), push,
              {'REMINDER_TEST_DATABASE_URL': push.dsn(), 'PGQUEUER_DSN': push.dsn('postgresql')}, queue=True),
        Suite('reminder', 37, ('test_once_reminder_database.py', 'test_periodic_reminder_database.py'), once,
              {'REMINDER_TEST_DATABASE_URL': once.dsn()}),
        Suite('reminder-recipient', 48, ('test_reminder_line_recipient_authority_database.py',), recipient,
              {'REMINDER_TEST_DATABASE_URL': recipient.dsn()}),
        Suite('capability-backup', 31, ('test_backup_run_database.py',), capability,
              {'CAPABILITY_TEST_DATABASE_URL': capability.dsn()}),
        Suite('branch-migrations', 5, ('test_alembic_nas_line_merge.py',), merge,
              {'AI_BOX_MERGE_UPGRADE_NAS_DB': nas.name, 'AI_BOX_MERGE_UPGRADE_LINE_DB': line.name}),
        Suite('scheduler-probe', 1, ('test_scheduler_queue_capability.py',), scheduler,
              {'SCHEDULER_PROBE_DATABASE_URL': scheduler.dsn(password=False), 'PGPASSWORD': PASSWORD}),
        Suite('security-event-view', 3, ('test_security_event_view_database.py',), security),
        Suite('customer-export-reauthentication', 2, ('test_customer_export_reauthentication_database.py',), export,
              {'RUN_PM79_DATABASE_INTEGRATION': '1'}),
        Suite('manual-upload-reauthentication', 4, ('test_manual_upload_reauthentication_database.py',), delete,
              {'RUN_PM79_DELETE_DATABASE': '1'}),
    ], (nas, line)


def migrate(database: Database, env: dict[str, str], log) -> None:
    if database.revision:
        subprocess.run([sys.executable, '-m', 'alembic', 'upgrade', database.revision], check=True,
                       cwd=ROOT / 'gateway', env=env | database_env(database), stdout=log, stderr=subprocess.STDOUT)


def run_suite(suite: Suite, base: dict[str, str], output: Path, branches: tuple[Database, Database]) -> bool:
    started = time.monotonic()
    log_path = output / f'{suite.name}.log'
    junit = output / f'{suite.name}.xml'
    raw_junit = output / f'{suite.name}.raw-junit'
    env = base | (database_env(suite.database) if suite.database else {}) | suite.env
    test_exit = None
    cases = []
    try:
        with log_path.open('w', encoding='utf-8') as log:
            if suite.database:
                migrate(suite.database, base, log)
            if suite.name == 'branch-migrations':
                for branch in branches:
                    migrate(branch, base, log)
                subprocess.run([sys.executable, __file__, '--seed-nas-branch'], check=True,
                               cwd=ROOT / 'gateway', env=base | database_env(branches[0]),
                               stdout=log, stderr=subprocess.STDOUT)
            if suite.queue:
                for action in ('install', 'verify'):
                    subprocess.run(['bash', '../scripts/pgqueuer-schema.sh', action], check=True,
                                   cwd=ROOT / 'gateway', env=env, stdout=log, stderr=subprocess.STDOUT)
            # The three Reminder push modules execute in argument order on their shared fixture DB.
            result = subprocess.run([sys.executable, '-m', 'pytest', '-q', '-ra', '--rootdir=..', '-p', 'no:cacheprovider',
                                     '-o', 'xfail_strict=true', f'--junitxml={raw_junit}',
                                     *[f'../tests/{test}' for test in suite.tests]],
                                    cwd=ROOT / 'gateway', env=env, umask=0o022, stdout=log, stderr=subprocess.STDOUT)
            test_exit = result.returncode
            if raw_junit.is_file():
                raw_junit.chmod(0o600)
                cases = publish_junit(raw_junit, junit)
            if test_exit != 0:
                raise ValueError(f'pytest exited {test_exit}')
            verify_junit(junit, suite.expected)
    except (OSError, subprocess.CalledProcessError, ElementTree.ParseError, ValueError) as error:
        print(f'{suite.name} FAIL ({error})', flush=True)
        if log_path.exists():
            print(log_path.read_text(encoding='utf-8')[-3500:], flush=True)
        passed = False
    else:
        print(f'{suite.name} PASS ({suite.expected} cases, exit {test_exit})', flush=True)
        passed = True
    (output / f'{suite.name}.json').write_text(json.dumps({
        'status': 'PASS' if passed else 'FAIL', 'pytest_exit': test_exit, 'expected_cases': suite.expected,
        'elapsed_seconds': round(time.monotonic() - started, 3), 'testcases': cases,
    }) + '\n', encoding='utf-8')
    return passed


def launch_nas_postgres(docker: tuple[str, ...]) -> tuple[str, str]:
    name = f'aibox-specialized-nas-{uuid.uuid4().hex}'
    container = subprocess.check_output([
        *docker, 'run', '-d', '--pull', 'never', '--name', name,
        '--label', SERVICE_LABEL, '-p', f'{HOST}::5432', '--tmpfs', PG_DATA,
        '-e', f'POSTGRES_USER={ADMIN}', '-e', f'POSTGRES_DB={ADMIN}', '-e', f'POSTGRES_PASSWORD={PASSWORD}', PG_IMAGE,
    ], text=True).strip()
    return container, name


def prepare_nas(docker: tuple[str, ...], container: str, name: str) -> Suite:
    ports = service_ports(docker, container, isolated=True)
    port, = ports
    for _ in range(30):
        try:
            with admin_connection(port):
                break
        except psycopg.OperationalError:
            time.sleep(1)
    else:
        raise ValueError('The NAS PostgreSQL container did not become ready')
    database = Database('aibox_nas_dump_validation', 'aibox_nas_dump', port, 'head', create_database=True)
    verify_cluster(docker, container, ports)
    provision(port, [database])
    return Suite('nas-dump-restore', 2, ('test_nas_smb_source_acl_policy_database.py::'
                 'test_actual_pg_dump_restore_preserves_policy_and_missing_provenance_denies',), database,
                 {'TEST_POSTGRES_CONTAINER': name})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--postgres-container', required=True)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    check_base_environment()
    docker = local_docker()
    env = fixture_env(docker)
    env['AIBOX_VALIDATION_POSTGRES_CONTAINER'] = args.postgres_container
    daemon_id = subprocess.check_output([*docker, 'info', '--format', '{{.ID}}'], text=True).strip()
    if not daemon_id:
        raise ValueError('Docker daemon identity is required')
    ports = service_ports(docker, args.postgres_container, isolated=False)
    primary, = ports - FIXED_PORTS
    verify_cluster(docker, args.postgres_container, ports)
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    output = args.output.resolve()
    suites, branches = pg_suites(primary)
    provision(primary, [suite.database for suite in suites] + list(branches))
    nas_container, nas_name = launch_nas_postgres(docker)
    try:
        suites.append(prepare_nas(docker, nas_container, nas_name))
        suites.extend([
            Suite('docker-logging', 1, ('test_cloud_private_preprod_contract.py::'
                  'test_docker_none_logging_keeps_attached_stdout_without_log_path',),
                  env={'RUN_DOCKER_LOGGING_INTEGRATION': '1'}),
            Suite('restic-metadata-reader', 1, ('test_backup_restore_contract.py::'
                  'test_restic_metadata_reader_local_round_trip',), env={
                      'RUN_RESTIC_METADATA_READER_LOCAL': '1',
                      'AI_BOX_LOCAL_DOCKER_ENDPOINT': docker[-1],
                      'AI_BOX_LOCAL_DOCKER_DAEMON_ID': daemon_id,
                      'DOCKER_DEFAULT_PLATFORM': 'linux/amd64',
                  }),
        ])
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda suite: run_suite(suite, env, output, branches), suites))
    finally:
        subprocess.run([*docker, 'rm', '-f', '-v', nas_container], check=True, stdout=subprocess.DEVNULL)
    return 0 if all(results) else 1


if __name__ == '__main__':
    os.umask(0o077)
    try:
        if sys.argv[1:] == ['--seed-nas-branch']:
            check_base_environment()
            seed_nas_branch()
        else:
            raise SystemExit(main())
    except (OSError, ValueError, psycopg.Error, subprocess.CalledProcessError) as error:
        raise SystemExit(f'Specialized validation failed: {error}') from None
