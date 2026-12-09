import json
from pathlib import Path
import os
import runpy
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'run-specialized-validation.py'


def test_harness_rejects_non_test_environment_before_docker(tmp_path):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), '--postgres-container', 'a' * 64, str(tmp_path / 'receipts')],
        env={**os.environ, 'DEPLOYMENT_ENVIRONMENT': 'PRODUCTION', 'RUN_DATABASE_INTEGRATION': '1'},
        capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert 'requires DEPLOYMENT_ENVIRONMENT=TEST and RUN_DATABASE_INTEGRATION=1' in result.stderr
    assert not (tmp_path / 'receipts').exists()


def test_preexisting_fixture_database_is_rejected():
    harness = runpy.run_path(str(SCRIPT))
    with pytest.raises(ValueError, match='fresh PostgreSQL service'):
        harness['check_fresh_catalog'](
            {'postgres', 'template0', 'template1', 'aibox_validation', 'reminder145'},
            {'aibox_validation'},
            True,
        )


def test_pytest_exit_zero_is_insufficient_when_reporting_xfail(tmp_path):
    harness = runpy.run_path(str(SCRIPT))
    report = tmp_path / 'junit.xml'
    report.write_text(
        '<testsuites><testsuite><testcase name="passed"/>'
        '<testcase name="expected_failure"><skipped type="pytest.xfail"/>'
        '</testcase></testsuite></testsuites>',
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='expected_failure'):
        harness['verify_junit'](report, 2)


@pytest.mark.parametrize('storage_problem', ['named-volume', 'pgdata', 'server-directory', 'canonical-path'])
def test_unsafe_postgres_storage_stops_before_provision(monkeypatch, tmp_path, storage_problem):
    harness = runpy.run_path(str(SCRIPT))['main'].__globals__
    container = 'a' * 64
    data = '/var/lib/postgresql/data'
    external = '/persistent/postgres'
    env = [f'PGDATA={external if storage_problem == "pgdata" else data}']
    env.extend(f'{key}={value}' for key, value in {
        'POSTGRES_USER': 'aibox_validation', 'POSTGRES_DB': 'aibox_validation',
        'POSTGRES_PASSWORD': 'synthetic-validation-only',
    }.items())
    mounts = [{'Type': 'volume', 'Destination': external}] if storage_problem == 'named-volume' else []
    inspected = {
        'Id': container, 'State': {'Running': True},
        'Config': {'Image': harness['PG_IMAGE'], 'Labels': {'org.aibox.validation': 'specialized-postgres'},
                   'Env': env},
        'HostConfig': {'Tmpfs': {data: ''}}, 'Mounts': mounts,
        'NetworkSettings': {'Ports': {'5432/tcp': [
            {'HostIp': '127.0.0.1', 'HostPort': str(port)} for port in (5432, 32815, 32817, 32818)
        ]}},
    }

    def docker_output(command, **kwargs):
        if 'inspect' in command:
            return json.dumps([inspected])
        if 'info' in command:
            return 'local-docker-id\n'
        if 'readlink' in command:
            return f'{external if storage_problem == "canonical-path" else data}\n'
        if 'stat' in command:
            return 'tmpfs\n'
        if command[-1] == 'SHOW data_directory':
            return f'{external if storage_problem == "server-directory" else data}\n'
        return '141\n'

    class ReadOnlyConnection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, query):
            assert query == 'SELECT system_identifier FROM pg_control_system()'
            return self

        def fetchone(self):
            return (141,)

    def reject_provision(*args):
        pytest.fail('Unsafe storage reached the DDL boundary')

    monkeypatch.setenv('DEPLOYMENT_ENVIRONMENT', 'TEST')
    monkeypatch.setenv('RUN_DATABASE_INTEGRATION', '1')
    monkeypatch.setattr(sys, 'argv', [str(SCRIPT), '--postgres-container', container, str(tmp_path / 'receipts')])
    monkeypatch.setitem(harness, 'local_docker', lambda: ('docker', '--host', 'unix:///fake-socket'))
    monkeypatch.setitem(harness, 'admin_connection', lambda port: ReadOnlyConnection())
    monkeypatch.setitem(harness, 'provision', reject_provision)
    monkeypatch.setattr(subprocess, 'check_output', docker_output)
    monkeypatch.setattr(subprocess, 'run', lambda *args, **kwargs: None)
    with pytest.raises(ValueError, match='temporary data storage|data directory'):
        harness['main']()
    assert not (tmp_path / 'receipts').exists()


def test_public_junit_excludes_diagnostics_and_properties(tmp_path):
    harness = runpy.run_path(str(SCRIPT))
    raw = tmp_path / 'raw-junit'
    cleaned = tmp_path / 'public.xml'
    raw.write_text('''<testsuites><testsuite>
        <properties><property name="environment" value="never-publish"/></properties>
        <testcase classname="tests.test_fixture" name="test_fixture" time="0.500">
            <failure message="never-publish">never-publish</failure>
            <system-out>never-publish</system-out>
        </testcase>
    </testsuite></testsuites>''', encoding='utf-8')
    cases = harness['publish_junit'](raw, cleaned)
    assert cases == [{'classname': 'tests.test_fixture', 'name': 'test_fixture',
                      'outcome': 'failed', 'elapsed_seconds': 0.5}]
    artifact = cleaned.read_text(encoding='utf-8')
    assert 'never-publish' not in artifact
    assert '<failure' in artifact


def test_public_junit_preserves_module_collection_skip_identity(tmp_path):
    harness = runpy.run_path(str(SCRIPT))
    raw = tmp_path / 'raw-junit'
    cleaned = tmp_path / 'public.xml'
    raw.write_text('''<testsuites><testsuite>
        <testcase classname="" name="tests.test_module" time="0.000">
            <skipped message="runner detail">never-publish</skipped>
        </testcase>
    </testsuite></testsuites>''', encoding='utf-8')
    cases = harness['publish_junit'](raw, cleaned)
    assert cases == [{'classname': '', 'name': 'tests.test_module',
                      'outcome': 'skipped', 'elapsed_seconds': 0.0}]
    artifact = cleaned.read_text(encoding='utf-8')
    assert 'classname="" name="tests.test_module"' in artifact
    assert '<skipped' in artifact
    assert 'never-publish' not in artifact
