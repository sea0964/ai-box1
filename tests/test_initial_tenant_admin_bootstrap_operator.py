from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts" / "resolve-or-create-keycloak-user.py"
BOOTSTRAP_HELPER = ROOT / "scripts" / "bootstrap-initial-tenant-admin.py"


def load_helper():
    spec = importlib.util.spec_from_file_location("initial_admin_keycloak", HELPER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_bootstrap_helper():
    spec = importlib.util.spec_from_file_location("initial_admin_product", BOOTSTRAP_HELPER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Response:
    def __init__(self, status: int, payload: object | None = None):
        self.status = status
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self) -> bytes:
        if self._payload is None:
            return b""
        return json.dumps(self._payload).encode("utf-8")


class FakeKeycloak:
    def __init__(self, users: list[dict[str, object]]):
        self.users = users
        self.requests: list[dict[str, object]] = []

    def open(self, request, timeout: int):
        body = request.data or b""
        self.requests.append(
            {
                "url": request.full_url,
                "method": request.method,
                "headers": dict(request.header_items()),
                "body": body,
                "timeout": timeout,
            }
        )
        parsed = urlparse(request.full_url)
        if parsed.path.endswith("/protocol/openid-connect/token"):
            assert parse_qs(body.decode("ascii"))["password"] == ["kc-admin-secret"]
            return Response(200, {"access_token": "admin-access-token"})
        if parsed.path.endswith("/admin/realms/aibox/users") and request.method == "GET":
            username = parse_qs(parsed.query)["username"][0]
            matches = [item for item in self.users if item["username"] == username]
            return Response(200, matches)
        if parsed.path.endswith("/admin/realms/aibox/users") and request.method == "POST":
            payload = json.loads(body)
            assert payload["credentials"] == [
                {
                    "type": "password",
                    "value": "human-login-secret",
                    "temporary": False,
                }
            ]
            self.users.append(
                {
                    "id": "human-subject",
                    "username": payload["username"],
                    "enabled": payload["enabled"],
                }
            )
            return Response(201)
        raise AssertionError(f"unexpected request: {request.method} {request.full_url}")


def test_creates_exact_keycloak_user_and_sets_password_once() -> None:
    helper = load_helper()
    fake = FakeKeycloak([])

    subject, created = helper.resolve_or_create_user(
        base_url="http://127.0.0.1:8081",
        realm="aibox",
        admin_username="aibox-admin",
        admin_password="kc-admin-secret",
        username="tenant-admin",
        password="human-login-secret",
        display_name="AI Box 管理員",
        email="admin@example.invalid",
        opener=fake.open,
    )

    assert (subject, created) == ("human-subject", True)
    assert [request["method"] for request in fake.requests] == ["POST", "GET", "POST", "GET"]
    serialized = repr(fake.requests)
    assert "human-login-secret" in serialized
    assert "admin-access-token" in serialized


@pytest.mark.parametrize(
    ("display_name", "expected_first", "expected_last"),
    [
        ("Customer B Test Admin", "Customer B Test", "Admin"),
        ("AI Box 管理員", "AI Box", "管理員"),
        ("管理員", "管理員", "管理員"),
    ],
)
def test_new_user_has_required_keycloak_profile_names(
    display_name: str, expected_first: str, expected_last: str
) -> None:
    helper = load_helper()
    fake = FakeKeycloak([])

    helper.resolve_or_create_user(
        base_url="http://127.0.0.1:8081",
        realm="aibox",
        admin_username="aibox-admin",
        admin_password="kc-admin-secret",
        username="tenant-admin",
        password="human-login-secret",
        display_name=display_name,
        email="admin@example.invalid",
        opener=fake.open,
    )

    create_request = next(
        request for request in fake.requests
        if request["method"] == "POST"
        and request["url"].endswith("/admin/realms/aibox/users")
    )
    payload = json.loads(create_request["body"])
    assert payload["firstName"] == expected_first
    assert payload["lastName"] == expected_last


def test_existing_exact_user_is_idempotent_and_password_is_not_reset() -> None:
    helper = load_helper()
    fake = FakeKeycloak(
        [{"id": "existing-subject", "username": "tenant-admin", "enabled": True}]
    )

    subject, created = helper.resolve_or_create_user(
        base_url="http://127.0.0.1:8081",
        realm="aibox",
        admin_username="aibox-admin",
        admin_password="kc-admin-secret",
        username="tenant-admin",
        password="unused-secret",
        display_name="AI Box 管理員",
        email=None,
        opener=fake.open,
    )

    assert (subject, created) == ("existing-subject", False)
    assert [request["method"] for request in fake.requests] == ["POST", "GET"]
    assert "unused-secret" not in repr(fake.requests)


def test_new_keycloak_user_without_required_email_stops_before_creation() -> None:
    helper = load_helper()
    fake = FakeKeycloak([])

    with pytest.raises(RuntimeError, match="ai_box_initial_admin_email_required"):
        helper.resolve_or_create_user(
            base_url="http://127.0.0.1:8081",
            realm="aibox",
            admin_username="aibox-admin",
            admin_password="kc-admin-secret",
            username="tenant-admin",
            password="human-login-secret",
            display_name="AI Box 管理員",
            email=None,
            opener=fake.open,
        )

    assert [request["method"] for request in fake.requests] == ["POST", "GET"]


@pytest.mark.parametrize(
    "users",
    [
        [{"id": "disabled", "username": "tenant-admin", "enabled": False}],
        [
            {"id": "one", "username": "tenant-admin", "enabled": True},
            {"id": "two", "username": "tenant-admin", "enabled": True},
        ],
    ],
)
def test_ambiguous_or_disabled_user_is_rejected(users) -> None:
    helper = load_helper()
    fake = FakeKeycloak(users)

    with pytest.raises(RuntimeError):
        helper.resolve_or_create_user(
            base_url="http://127.0.0.1:8081",
            realm="aibox",
            admin_username="aibox-admin",
            admin_password="kc-admin-secret",
            username="tenant-admin",
            password="unused-secret",
            display_name="AI Box 管理員",
            email=None,
            opener=fake.open,
        )


def test_cli_prints_only_non_secret_result(monkeypatch, capsys) -> None:
    helper = load_helper()
    monkeypatch.setattr(
        helper,
        "resolve_or_create_user",
        lambda **_kwargs: ("human-subject", True),
    )
    monkeypatch.setattr(
        helper,
        "_required_environment",
        lambda: {
            "base_url": "http://127.0.0.1:8081",
            "realm": "aibox",
            "admin_username": "aibox-admin",
            "admin_password": "kc-admin-secret",
            "username": "tenant-admin",
            "password": "human-login-secret",
            "display_name": "AI Box 管理員",
            "email": None,
        },
    )

    assert helper.main() == 0
    output = capsys.readouterr().out
    assert output == "human-subject\n"
    assert "secret" not in output


def test_product_helper_accepts_only_an_optional_canonical_target_pair(monkeypatch) -> None:
    helper = load_bootstrap_helper()
    tenant_id = "fdbbfcd5-e559-4ba7-90c9-93eb2d3d1ef1"
    deployment_id = "e13bc737-839b-4877-8fd3-2782aa75b71d"

    monkeypatch.delenv("AI_BOX_INITIAL_ADMIN_TENANT_ID", raising=False)
    monkeypatch.delenv("AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID", raising=False)
    assert helper._optional_target_pair() == (None, None)

    monkeypatch.setenv("AI_BOX_INITIAL_ADMIN_TENANT_ID", tenant_id)
    monkeypatch.setenv("AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID", deployment_id)
    resolved = helper._optional_target_pair()
    assert tuple(str(value) for value in resolved) == (tenant_id, deployment_id)

    invalid_pairs = (
        (tenant_id, ""),
        ("", deployment_id),
        (tenant_id.upper(), deployment_id),
        (tenant_id, "not-a-uuid"),
    )
    for invalid_tenant_id, invalid_deployment_id in invalid_pairs:
        monkeypatch.setenv("AI_BOX_INITIAL_ADMIN_TENANT_ID", invalid_tenant_id)
        monkeypatch.setenv("AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID", invalid_deployment_id)
        with pytest.raises(SystemExit, match="AI_BOX_INITIAL_ADMIN_TARGET_PAIR_INVALID"):
            helper._optional_target_pair()


def test_product_helper_does_not_add_an_operator_issuer_migration_surface() -> None:
    source = BOOTSTRAP_HELPER.read_text(encoding="utf-8")

    assert "issuer=settings.keycloak_issuer" in source
    assert "AI_BOX_INITIAL_ADMIN_LEGACY_ISSUER" not in source
    assert "AI_BOX_INITIAL_ADMIN_CURRENT_ISSUER" not in source
    assert "--legacy-issuer" not in source
    assert "--current-issuer" not in source
