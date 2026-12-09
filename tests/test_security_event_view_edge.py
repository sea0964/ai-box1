"""Plan-Item: V1-INTEGRATED-DELIVERY; exact public GET, no broader admin exposure."""
import re
from pathlib import Path


def test_security_event_view_has_only_exact_public_get_route():
    config = (Path(__file__).parents[1] / "deploy/cloud-private/Caddyfile.line-public").read_text()
    blocks = re.findall(r"^\s*@security_event_view\s*\{([^}]*)\}", config, re.MULTILINE)
    assert len(blocks) == 1
    assert blocks[0].split() == ["method", "GET", "path", "/api/v1/admin/security/events"]
    assert "*" not in blocks[0]
    handlers = re.findall(r"handle @security_event_view\s*\{([^}]*)\}", config)
    assert len(handlers) == 1
    assert handlers[0].split() == ["reverse_proxy", "aibox-api:8000"]
    assert re.search(r"handle\s*\{\s*respond 404\s*\}", config)
    assert not re.search(r"path\s+/api/v1/admin/\*", config)
