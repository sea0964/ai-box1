"""Plan-Item: V1-REMINDER / V1-INTEGRATED-DELIVERY; bounded edge regression."""
import hashlib
from pathlib import Path
import re

import pytest

CONFIG = Path(__file__).resolve().parents[1] / "deploy/cloud-private/Caddyfile.line-public"
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
CONTRACTS = (
    ("reminder_list", "GET", "path /api/v1/reminders"),
    ("reminder_create", "POST", "path /api/v1/reminders"),
    ("reminder_runs", "GET", f"path_regexp reminder_runs ^/api/v1/reminders/{UUID}/runs$"),
    ("reminder_run_now", "POST", f"path_regexp reminder_run_now ^/api/v1/reminders/{UUID}/run-now$"),
    ("reminder_enabled", "POST", f"path_regexp reminder_enabled ^/api/v1/reminders/{UUID}/enabled$"),
)


def contract_block(name, method, path):
    return (f"    @{name} {{\n        method {method}\n        {path}\n    }}\n"
            f"    handle @{name} {{\n        reverse_proxy aibox-api:8000\n    }}\n")


@pytest.mark.parametrize("name,method,path", CONTRACTS)
def test_only_exact_method_and_path_are_proxied(name, method, path):
    text = CONFIG.read_text()
    assert text.count(contract_block(name, method, path)) == 1


def test_existing_body_auth_and_all_other_routes_are_byte_unchanged():
    text = CONFIG.read_text()
    addition = contract_block(*CONTRACTS[-1]) + "\n"
    assert text.count(addition) == 1
    baseline = text.replace(addition, "", 1)
    # The public baseline uses the example host and retains the order-independent 413 guards.
    # This pins all existing body limits, header forwarding, auth, fallback, and unrelated routes.
    assert hashlib.sha256(baseline.encode()).hexdigest() == "4a7fedb1df61b5b37b32f4ca64f9b205abc1f161f490d2b31e3b0a9c46a06b15"
    assert "handle /api/*" not in text
    assert "/api/v1/reminders/*" not in text
    assert "    handle {\n        respond 404\n    }" in text


@pytest.mark.parametrize("suffix", ["runs", "run-now", "enabled"])
def test_uuid_regex_rejects_invalid_ids_and_extra_path(suffix):
    text = CONFIG.read_text()
    name = {"runs": "reminder_runs", "run-now": "reminder_run_now", "enabled": "reminder_enabled"}[suffix]
    pattern = re.search(rf"path_regexp {name} (.+)", text)
    assert pattern is not None
    valid = f"/api/v1/reminders/12345678-1234-1234-abcd-123456789abc/{suffix}"
    assert re.fullmatch(pattern.group(1), valid)
    for invalid in (valid + "/extra", valid.replace("abcd", "ABCD"), valid.replace("12345678-", "bad-")):
        assert not re.fullmatch(pattern.group(1), invalid)


def test_enabled_is_only_post_not_get_put_patch_or_adjacent_suffix():
    text = CONFIG.read_text()
    block = re.search(r"@reminder_enabled \{(.*?)\n    \}", text, re.S)
    assert block is not None
    assert re.findall(r"method (.+)", block.group(1)) == ["POST"]
    pattern = re.search(r"path_regexp reminder_enabled (.+)", block.group(1)).group(1)
    for suffix in ("enable", "disabled", "enabled/extra", "runs/enabled", "run-now"):
        assert not re.fullmatch(pattern, f"/api/v1/reminders/12345678-1234-1234-abcd-123456789abc/{suffix}")
