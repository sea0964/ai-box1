from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]

def test_public_probe_covers_internal_callbacks_without_development_ports():
    script = (ROOT / 'scripts/cloud-private-preprod.sh').read_text()
    for callback in ('http%3A%2F%2Flocalhost%3A8080%2Fauth%2Fcallback', 'http%3A%2F%2F127.0.0.1%3A8080%2Fauth%2Fcallback'):
        assert callback in script
    assert 'http%3A%2F%2Flocalhost%3A5173%2Fauth%2Fcallback' in script
