import importlib.util
from pathlib import Path
import pytest
ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'scripts' / 'nas-smb-samba-fixture.sh'
PROBE = ROOT / 'scripts' / 'nas-smb-cifs-dedicated-share-probe.py'
REQUIRED_RUNTIME_FLAGS = {'ro', 'seal', 'nodfs', 'nosharesock', 'nosuid', 'nodev', 'noexec'}
REQUIRED_RUNTIME_VALUES = {'addr': '127.0.0.1', 'cache': 'none', 'sec': 'ntlmssp', 'vers': '3.1.1'}

def load_probe_module():
    spec = importlib.util.spec_from_file_location('nas_smb_cifs_probe', PROBE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def test_probe_normalizes_and_rejects_runtime_mount_options_fail_closed() -> None:
    module = load_probe_module()
    record = {'source': '//127.0.0.1/aibox-demo-nas', 'fstype': 'cifs', 'options': 'ro,nosuid,nodev,noexec,vers=3.1.1,sec=ntlmssp,cache=none,addr=127.0.0.1,seal,nodfs,nosharesock,soft'}
    normalized = module.normalize_mount_runtime(record, 'aibox-demo-nas')
    assert set(normalized['required_flags']) == REQUIRED_RUNTIME_FLAGS
    assert normalized['required_values'] == REQUIRED_RUNTIME_VALUES
    for unsafe in ({**record, 'source': '//127.0.0.1/other'}, {**record, 'fstype': 'fuse.smb'}, {**record, 'options': record['options'].replace('nodfs,', '')}, {**record, 'options': record['options'].replace('ro,', 'rw,')}, {**record, 'options': record['options'].replace('vers=3.1.1', 'vers=1.0')}, {**record, 'options': record['options'].replace('addr=127.0.0.1', 'addr=45.253.244.146')}):
        with pytest.raises(ValueError):
            module.normalize_mount_runtime(unsafe, 'aibox-demo-nas')

def test_upcall_exclusion_requires_every_live_gate() -> None:
    module = load_probe_module()
    result = {'exact_share_mount': 'PASS', 'approved_file_read': 'PASS', 'share_root_parent_escape': 'DENIED', 'other_share_with_same_credential': 'DENIED', 'read_only': 'PASS', 'scanner_capabilities': 'EMPTY', 'scanner_share_enumeration': 'UNREACHABLE'}
    assert module.upcall_exclusion_proven(result) is True
    for key in result:
        unsafe = dict(result)
        unsafe[key] = 'FAIL'
        assert module.upcall_exclusion_proven(unsafe) is False

def test_fixture_is_loopback_only_smb3_read_only_and_ephemeral() -> None:
    text = FIXTURE.read_text(encoding='utf-8')
    for required in ('interfaces = lo', 'bind interfaces only = yes', 'smb ports = 445', 'server min protocol = SMB3_11', 'host msdfs = no', 'read only = yes', 'smb encrypt = required', 'follow symlinks = no', 'wide links = no', 'ncalrpc dir = $state_dir/ncalrpc', 'install -d -m 0755 "$state_dir"', 'install -d -m 0700 "$state_dir/private"', '/run/aibox-nas-fixture', 'smbpasswd -s -c', 'trap teardown EXIT', 'wait "$smbd_pid"', 'kill -TERM "$target_pid"', 'kill -0 "$target_pid"'):
        assert required in text
    assert '0.0.0.0' not in text
    assert 'password=' not in text.lower()
    assert 'exec smbd' not in text

def test_probe_pins_safe_mount_options_and_memfd_credential() -> None:
    text = PROBE.read_text(encoding='utf-8')
    for required in ('vers=3.1.1', 'sec=ntlmssp', 'seal', 'ro', 'nodfs', 'ip=127.0.0.1', 'port=14445', 'nosharesock', 'cache=none', 'nosuid', 'nodev', 'noexec', 'os.memfd_create', 'F_ADD_SEALS', '/proc/self/fd/', 'os.chmod(root, 0o755)', '"findmnt", "-J", "-T"', '"private_mount_namespace": "PASS"'):
        assert required in text
    assert 'f"password=' not in text.lower()
    assert text.count('password={credential}') == 1
    assert 'vers=1.0' not in text.lower()
