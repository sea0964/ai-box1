from __future__ import annotations

import importlib.util
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import urllib.error
from urllib.parse import parse_qs, urlparse

import pytest


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts" / "reconcile-keycloak-browser-client.py"


def test_narrow_keycloak_browser_client_reconciler_is_available() -> None:
    assert HELPER.is_file()
    spec = importlib.util.spec_from_file_location("keycloak_browser_client", HELPER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert callable(module.reconcile_browser_client)


def load_helper():
    spec = importlib.util.spec_from_file_location("keycloak_browser_client", HELPER)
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


LOCAL_ORIGINS = {
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
}
PUBLIC_ORIGIN = "https://aibox.example.com"
EXPECTED_ORIGINS = LOCAL_ORIGINS | {PUBLIC_ORIGIN}
EXPECTED_REDIRECTS = {f"{origin}/auth/callback" for origin in EXPECTED_ORIGINS}


def browser_client(*, configured: bool = False) -> dict[str, object]:
    origins = EXPECTED_ORIGINS if configured else LOCAL_ORIGINS | {"https://*.invalid"}
    redirects = (
        EXPECTED_REDIRECTS
        if configured
        else {f"{origin}/auth/callback" for origin in LOCAL_ORIGINS}
        | {"https://*.invalid/auth/callback"}
    )
    return {
        "id": "browser-client-id",
        "clientId": "ai-box-web",
        "name": "AI Box Web",
        "description": "must survive reconciliation",
        "enabled": True,
        "publicClient": False,
        "protocol": "openid-connect",
        "standardFlowEnabled": False,
        "directAccessGrantsEnabled": True,
        "implicitFlowEnabled": True,
        "serviceAccountsEnabled": True,
        "redirectUris": sorted(redirects),
        "webOrigins": sorted(origins),
        "attributes": {
            "pkce.code.challenge.method": "plain",
            "post.logout.redirect.uris": "http://localhost:8080/*",
        },
        "protocolMappers": [{"id": "unmanaged-mapper", "name": "preserve-me"}],
    }


def exact_browser_client() -> dict[str, object]:
    exact = browser_client(configured=True)
    exact.update(
        {
            "publicClient": True,
            "standardFlowEnabled": True,
            "implicitFlowEnabled": False,
            "directAccessGrantsEnabled": False,
            "serviceAccountsEnabled": False,
        }
    )
    exact["attributes"]["pkce.code.challenge.method"] = "S256"
    return exact


def admin_cli_client(*, direct_grant: bool = False) -> dict[str, object]:
    return {
        "id": "aibox-admin-cli-id",
        "clientId": "admin-cli",
        "name": "Admin CLI",
        "publicClient": True,
        "standardFlowEnabled": False,
        "implicitFlowEnabled": False,
        "directAccessGrantsEnabled": direct_grant,
        "serviceAccountsEnabled": False,
        "attributes": {"unmanaged": "preserve-me"},
        "protocolMappers": [{"id": "admin-cli-unmanaged-mapper"}],
    }


def restore_client() -> dict[str, object]:
    return {
        "id": "restore-client-id",
        "clientId": "ai-box-restore-test",
        "name": "AI Box Restore Test",
        "enabled": True,
        "publicClient": False,
        "serviceAccountsEnabled": True,
        "standardFlowEnabled": False,
        "directAccessGrantsEnabled": False,
        "implicitFlowEnabled": False,
        "description": "existing restore drill client",
    }


def restore_audience_mapper() -> dict[str, object]:
    return {
        "id": "restore-audience-mapper-id",
        "name": "restore-test-audience",
        "protocol": "openid-connect",
        "protocolMapper": "oidc-audience-mapper",
        "config": {
            "included.client.audience": "ai-box-web",
            "access.token.claim": "true",
        },
    }


class FakeKeycloak:
    def __init__(
        self,
        *,
        lookup_clients: list[dict[str, object]] | None = None,
        current: dict[str, object] | None = None,
        readback_override: dict[str, object] | None = None,
        unauthorized: bool = False,
        unavailable: bool = False,
        admin_lookup_clients: list[dict[str, object]] | None = None,
        admin_current: dict[str, object] | None = None,
        admin_readback_override: dict[str, object] | None = None,
        extra_clients: list[dict[str, object]] | None = None,
        restore_current: dict[str, object] | None = None,
        restore_mappers: list[dict[str, object]] | None = None,
    ) -> None:
        self.lookup_clients = (
            [{"id": "browser-client-id", "clientId": "ai-box-web"}]
            if lookup_clients is None
            else lookup_clients
        )
        self.current = current or browser_client()
        self.readback_override = readback_override
        self.unauthorized = unauthorized
        self.unavailable = unavailable
        self.requests: list[dict[str, object]] = []
        self.put_payload: dict[str, object] | None = None
        self.full_reads = 0
        self.admin_lookup_clients = (
            [{"id": "aibox-admin-cli-id", "clientId": "admin-cli"}]
            if admin_lookup_clients is None
            else admin_lookup_clients
        )
        self.admin_current = admin_current or admin_cli_client()
        self.admin_readback_override = admin_readback_override
        self.admin_put_payload: dict[str, object] | None = None
        self.admin_full_reads = 0
        self.extra_clients = extra_clients or []
        self.restore_current = restore_current or restore_client()
        self.restore_mappers = (
            [restore_audience_mapper()]
            if restore_mappers is None
            else restore_mappers
        )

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
            if self.unavailable:
                raise urllib.error.URLError("network details must remain internal")
            if self.unauthorized:
                raise urllib.error.HTTPError(
                    request.full_url, 401, "unauthorized", {}, None
                )
            form = parse_qs(body.decode("ascii"))
            assert form == {
                "client_id": ["admin-cli"],
                "grant_type": ["password"],
                "username": ["aibox-admin"],
                "password": ["kc-admin-secret"],
            }
            return Response(200, {"access_token": "admin-access-token"})
        if parsed.path.endswith("/admin/realms/aibox/clients"):
            assert request.method == "GET"
            query = parse_qs(parsed.query)
            if query == {"clientId": ["ai-box-web"], "search": ["true"]}:
                return Response(200, self.lookup_clients)
            if query == {"clientId": ["admin-cli"], "search": ["true"]}:
                return Response(200, self.admin_lookup_clients)
            if query == {"max": ["1000"]}:
                return Response(
                    200,
                    [
                        self.put_payload or self.current,
                        self.admin_put_payload or self.admin_current,
                        *self.extra_clients,
                    ],
                )
            raise AssertionError(f"unexpected client query: {query}")
        if parsed.path.endswith("/admin/realms/aibox/clients/browser-client-id"):
            if request.method == "PUT":
                self.put_payload = json.loads(body)
                return Response(204)
            assert request.method == "GET"
            self.full_reads += 1
            if self.full_reads > 1 and self.readback_override is not None:
                return Response(200, self.readback_override)
            return Response(200, self.put_payload or self.current)
        if parsed.path.endswith("/admin/realms/aibox/clients/aibox-admin-cli-id"):
            if request.method == "PUT":
                self.admin_put_payload = json.loads(body)
                return Response(204)
            assert request.method == "GET"
            self.admin_full_reads += 1
            if self.admin_full_reads > 1 and self.admin_readback_override is not None:
                return Response(200, self.admin_readback_override)
            return Response(200, self.admin_put_payload or self.admin_current)
        if parsed.path.endswith(
            "/admin/realms/aibox/clients/restore-client-id/protocol-mappers/models"
        ):
            assert request.method == "GET"
            return Response(200, self.restore_mappers)
        if parsed.path.endswith("/admin/realms/aibox/clients/restore-client-id"):
            assert request.method == "GET"
            return Response(200, self.restore_current)
        raise AssertionError(f"unexpected request: {request.method} {request.full_url}")


def reconcile(helper, fake: FakeKeycloak) -> bool:
    return helper.reconcile_browser_client(
        base_url="http://127.0.0.1:8081",
        realm="aibox",
        admin_username="aibox-admin",
        admin_password="kc-admin-secret",
        opener=fake.open,
    )


def test_customer_origin_reconciliation_is_exact_and_repeatable_without_admin_hardening() -> None:
    helper = load_helper()
    fake = FakeKeycloak(admin_current=admin_cli_client(direct_grant=True))
    kwargs = dict(
        base_url="http://127.0.0.1:8081",
        realm="aibox",
        admin_username="aibox-admin",
        admin_password="kc-admin-secret",
        public_origin="https://customer.example.test:8443",
        harden_admin_cli=False,
        opener=fake.open,
    )
    assert helper.reconcile_browser_client(**kwargs) is True
    expected = LOCAL_ORIGINS | {"https://customer.example.test:8443"}
    assert set(fake.put_payload["webOrigins"]) == expected
    assert set(fake.put_payload["redirectUris"]) == {
        f"{origin}/auth/callback" for origin in expected
    }
    fake.current = fake.put_payload
    fake.put_payload = None
    assert helper.reconcile_browser_client(**kwargs) is False
    assert fake.admin_put_payload is None
    assert not any("clientId=admin-cli" in item["url"] for item in fake.requests)


@pytest.mark.parametrize("origin", ["", "https://*.example.test", "https://a.test/path", "https://a.test?x=1", "https://user@a.test", "https://a.test\n", "http://remote.test"])
def test_customer_origin_rejects_invalid_input_before_any_admin_request(origin: str) -> None:
    helper = load_helper()
    fake = FakeKeycloak()
    with pytest.raises(helper.ReconciliationError):
        helper.reconcile_browser_client(
            base_url="http://127.0.0.1:8081", realm="aibox",
            admin_username="aibox-admin", admin_password="kc-admin-secret",
            public_origin=origin, harden_admin_cli=False, opener=fake.open,
        )
    assert fake.requests == []


def test_existing_realm_client_is_reconciled_without_touching_users_or_unmanaged_fields() -> None:
    helper = load_helper()
    fake = FakeKeycloak()

    assert reconcile(helper, fake) is True

    updated = fake.put_payload
    assert updated is not None
    assert set(updated["redirectUris"]) == EXPECTED_REDIRECTS
    assert set(updated["webOrigins"]) == EXPECTED_ORIGINS
    assert updated["publicClient"] is True
    assert updated["standardFlowEnabled"] is True
    assert updated["implicitFlowEnabled"] is False
    assert updated["directAccessGrantsEnabled"] is False
    assert updated["serviceAccountsEnabled"] is False
    assert updated["attributes"] == {
        "pkce.code.challenge.method": "S256",
        "post.logout.redirect.uris": "http://localhost:8080/*",
    }
    assert updated["description"] == "must survive reconciliation"
    assert updated["protocolMappers"] == [
        {"id": "unmanaged-mapper", "name": "preserve-me"}
    ]
    assert all("/users" not in str(request["url"]) for request in fake.requests)
    assert all(
        request["method"] != "PUT"
        or str(request["url"]).endswith("/clients/browser-client-id")
        for request in fake.requests
    )
    assert all("*" not in value for value in updated["redirectUris"])
    assert all("*" not in value for value in updated["webOrigins"])


def test_exact_existing_client_is_idempotent_but_still_read_back() -> None:
    helper = load_helper()
    exact = exact_browser_client()
    fake = FakeKeycloak(current=exact)

    assert reconcile(helper, fake) is False
    assert fake.put_payload is None
    assert fake.full_reads == 2


def test_aibox_admin_cli_direct_grant_is_disabled_without_touching_other_fields(
) -> None:
    helper = load_helper()
    current_admin = admin_cli_client(direct_grant=True)
    fake = FakeKeycloak(current=exact_browser_client(), admin_current=current_admin)

    assert reconcile(helper, fake) is True

    assert fake.put_payload is None
    assert fake.admin_put_payload is not None
    assert fake.admin_put_payload["directAccessGrantsEnabled"] is False
    assert {
        key: value
        for key, value in fake.admin_put_payload.items()
        if key != "directAccessGrantsEnabled"
    } == {
        key: value
        for key, value in current_admin.items()
        if key != "directAccessGrantsEnabled"
    }
    assert fake.admin_full_reads == 2
    assert not any(
        request["method"] == "PUT" and "/admin/realms/master/" in str(request["url"])
        for request in fake.requests
    )


@pytest.mark.parametrize("failure", ["missing", "duplicate", "readback_drift"])
def test_aibox_admin_cli_missing_duplicate_or_readback_drift_fails_closed(
    failure: str,
) -> None:
    helper = load_helper()
    if failure == "missing":
        fake = FakeKeycloak(
            current=exact_browser_client(),
            admin_lookup_clients=[],
        )
    elif failure == "duplicate":
        fake = FakeKeycloak(
            current=exact_browser_client(),
            admin_lookup_clients=[
                {"id": "aibox-admin-cli-id", "clientId": "admin-cli"},
                {"id": "duplicate-admin-cli-id", "clientId": "admin-cli"},
            ],
        )
    else:
        current_admin = admin_cli_client(direct_grant=True)
        drifted_admin = admin_cli_client(direct_grant=True)
        fake = FakeKeycloak(
            current=exact_browser_client(),
            admin_current=current_admin,
            admin_readback_override=drifted_admin,
        )

    with pytest.raises(helper.ReconciliationError):
        reconcile(helper, fake)


@pytest.mark.parametrize(
    "extra_client",
    [
        {
            "id": "unsafe-direct-client-id",
            "clientId": "unsafe-direct-client",
            "directAccessGrantsEnabled": True,
            "serviceAccountsEnabled": False,
        },
        {
            "id": "unsafe-service-client-id",
            "clientId": "unsafe-service-client",
            "directAccessGrantsEnabled": False,
            "serviceAccountsEnabled": True,
        },
    ],
)
def test_other_aibox_client_with_direct_grant_or_service_account_fails_without_mutation(
    extra_client: dict[str, object],
) -> None:
    helper = load_helper()
    fake = FakeKeycloak(
        current=exact_browser_client(),
        extra_clients=[extra_client],
    )

    with pytest.raises(
        helper.ReconciliationError,
        match="^keycloak_client_inventory_unsafe$",
    ):
        reconcile(helper, fake)

    unsafe_id = extra_client["id"]
    assert not any(
        request["method"] == "PUT"
        and str(request["url"]).endswith(f"/clients/{unsafe_id}")
        for request in fake.requests
    )


def test_exact_existing_restore_service_client_and_audience_mapper_are_allowed_read_only() -> None:
    helper = load_helper()
    restored = restore_client()
    fake = FakeKeycloak(
        current=exact_browser_client(),
        extra_clients=[restored],
        restore_current=restored,
    )

    assert reconcile(helper, fake) is False
    assert any(
        str(request["url"]).endswith("/clients/restore-client-id")
        for request in fake.requests
    )
    assert any(
        str(request["url"]).endswith(
            "/clients/restore-client-id/protocol-mappers/models"
        )
        for request in fake.requests
    )
    assert not any(
        request["method"] == "PUT"
        and "/clients/restore-client-id" in str(request["url"])
        for request in fake.requests
    )


def test_duplicate_restore_service_client_inventory_fails_closed() -> None:
    helper = load_helper()
    first = restore_client()
    second = {**restore_client(), "id": "duplicate-restore-client-id"}
    fake = FakeKeycloak(
        current=exact_browser_client(),
        extra_clients=[first, second],
    )

    with pytest.raises(
        helper.ReconciliationError,
        match="^keycloak_restore_client_invalid$",
    ):
        reconcile(helper, fake)
    assert not any(
        "/clients/restore-client-id" in str(request["url"])
        for request in fake.requests
    )


@pytest.mark.parametrize(
    ("field", "malformed"),
    [
        ("directAccessGrantsEnabled", None),
        ("directAccessGrantsEnabled", "false"),
        ("serviceAccountsEnabled", None),
        ("serviceAccountsEnabled", "false"),
    ],
)
def test_nonexception_inventory_capability_fields_require_boolean_false(
    field: str,
    malformed: object,
) -> None:
    helper = load_helper()
    client = {
        "id": "ordinary-client-id",
        "clientId": "ordinary-client",
        "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": False,
    }
    client[field] = malformed
    fake = FakeKeycloak(current=exact_browser_client(), extra_clients=[client])

    with pytest.raises(
        helper.ReconciliationError,
        match="^keycloak_client_inventory_invalid$",
    ):
        reconcile(helper, fake)


@pytest.mark.parametrize(
    "missing_field",
    ["directAccessGrantsEnabled", "serviceAccountsEnabled"],
)
def test_nonexception_inventory_missing_capability_field_fails_closed(
    missing_field: str,
) -> None:
    helper = load_helper()
    client = {
        "id": "ordinary-client-id",
        "clientId": "ordinary-client",
        "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": False,
    }
    client.pop(missing_field)
    fake = FakeKeycloak(current=exact_browser_client(), extra_clients=[client])

    with pytest.raises(
        helper.ReconciliationError,
        match="^keycloak_client_inventory_invalid$",
    ):
        reconcile(helper, fake)


@pytest.mark.parametrize(
    ("field", "drifted"),
    [
        ("enabled", False),
        ("publicClient", True),
        ("serviceAccountsEnabled", False),
        ("standardFlowEnabled", True),
        ("directAccessGrantsEnabled", True),
        ("implicitFlowEnabled", True),
    ],
)
def test_restore_client_hardened_contract_drift_fails_closed(
    field: str,
    drifted: object,
) -> None:
    helper = load_helper()
    inventory_client = restore_client()
    current = restore_client()
    current[field] = drifted
    fake = FakeKeycloak(
        current=exact_browser_client(),
        extra_clients=[inventory_client],
        restore_current=current,
    )

    with pytest.raises(
        helper.ReconciliationError,
        match="^keycloak_restore_client_invalid$",
    ):
        reconcile(helper, fake)


@pytest.mark.parametrize("failure", ["missing", "duplicate", "contract"])
def test_restore_audience_mapper_missing_duplicate_or_contract_drift_fails_closed(
    failure: str,
) -> None:
    helper = load_helper()
    mapper = restore_audience_mapper()
    if failure == "missing":
        mappers = []
    elif failure == "duplicate":
        mappers = [mapper, {**mapper, "id": "duplicate-mapper-id"}]
    else:
        drifted_mapper = {
            **mapper,
            "config": {**mapper["config"], "included.client.audience": "other"},
        }
        mappers = [drifted_mapper]
    restored = restore_client()
    fake = FakeKeycloak(
        current=exact_browser_client(),
        extra_clients=[restored],
        restore_current=restored,
        restore_mappers=mappers,
    )

    with pytest.raises(
        helper.ReconciliationError,
        match="^keycloak_restore_mapper_invalid$",
    ):
        reconcile(helper, fake)


def test_inventory_at_requested_1000_item_boundary_fails_as_truncated() -> None:
    helper = load_helper()
    safe_clients = [
        {
            "id": f"safe-client-{index}",
            "clientId": f"safe-client-{index}",
            "directAccessGrantsEnabled": False,
            "serviceAccountsEnabled": False,
        }
        for index in range(998)
    ]
    fake = FakeKeycloak(
        current=exact_browser_client(),
        extra_clients=safe_clients,
    )

    with pytest.raises(
        helper.ReconciliationError,
        match="^keycloak_client_inventory_invalid$",
    ):
        reconcile(helper, fake)


@pytest.mark.parametrize(
    "failure",
    ["ambiguous", "unauthorized", "unavailable", "readback", "unmanaged_readback"],
)
def test_ambiguous_unauthorized_and_readback_mismatch_fail_closed(failure: str) -> None:
    helper = load_helper()
    if failure == "ambiguous":
        fake = FakeKeycloak(
            lookup_clients=[
                {"id": "browser-client-id", "clientId": "ai-box-web"},
                {"id": "other-id", "clientId": "ai-box-web"},
            ]
        )
    elif failure == "unauthorized":
        fake = FakeKeycloak(unauthorized=True)
    elif failure == "unavailable":
        fake = FakeKeycloak(unavailable=True)
    elif failure == "readback":
        mismatched = browser_client(configured=True)
        mismatched["publicClient"] = False
        fake = FakeKeycloak(readback_override=mismatched)
    else:
        mismatched = browser_client(configured=True)
        mismatched.update(
            {
                "publicClient": True,
                "standardFlowEnabled": True,
                "implicitFlowEnabled": False,
                "directAccessGrantsEnabled": False,
                "serviceAccountsEnabled": False,
                "description": "unexpected read-back drift",
            }
        )
        mismatched["attributes"]["pkce.code.challenge.method"] = "S256"
        fake = FakeKeycloak(readback_override=mismatched)

    with pytest.raises(helper.ReconciliationError):
        reconcile(helper, fake)


def test_cli_uses_stdin_and_never_outputs_credentials_or_token(capsys) -> None:
    helper = load_helper()
    fake = FakeKeycloak()
    secret_input = io.StringIO(
        "http://127.0.0.1:8081\naibox\naibox-admin\nkc-admin-secret\n"
    )

    assert helper.main(stdin=secret_input, opener=fake.open) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert "kc-admin-secret" not in captured.out + captured.err
    assert "admin-access-token" not in captured.out + captured.err


def test_cli_customer_browser_only_mode_preserves_admin_cli(capsys) -> None:
    helper = load_helper()
    fake = FakeKeycloak(admin_current=admin_cli_client(direct_grant=True))
    secret_input = io.StringIO("http://127.0.0.1:8081\naibox\naibox-admin\nkc-admin-secret\n")
    assert helper.main(
        stdin=secret_input, opener=fake.open,
        argv=["--public-origin", "https://customer.example.test", "--browser-only"],
    ) == 0
    assert "https://customer.example.test" in fake.put_payload["webOrigins"]
    assert fake.admin_put_payload is None
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_cli_failure_output_is_fixed_and_contains_no_secret_or_provider_detail(
    capsys,
) -> None:
    helper = load_helper()
    fake = FakeKeycloak(unavailable=True)
    secret_input = io.StringIO(
        "http://127.0.0.1:8081\naibox\naibox-admin\nkc-admin-secret\n"
    )

    assert helper.main(stdin=secret_input, opener=fake.open) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "KEYCLOAK_BROWSER_CLIENT_RECONCILIATION_FAILED\n"
    assert "secret" not in captured.err.lower()
    assert "network details" not in captured.err


class _RedirectingKeycloakHandler(BaseHTTPRequestHandler):
    scenario = ""
    redirect_status = 302
    alternate_base_url = ""
    full_reads = 0
    put_payload: dict[str, object] | None = None

    def _json(self, status: int, payload: object | None = None) -> None:
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        if body:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _redirect(self) -> None:
        self.send_response(self.redirect_status)
        self.send_header(
            "Location", f"{self.alternate_base_url}/capture/{self.scenario}"
        )
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b""
        path = urlparse(self.path).path
        if path.endswith("/protocol/openid-connect/token"):
            if self.scenario == "token":
                self._redirect()
            else:
                self._json(200, {"access_token": "admin-access-token"})
            return
        if path.endswith("/admin/realms/aibox/clients"):
            if self.scenario == "lookup":
                self._redirect()
            else:
                self._json(
                    200,
                    [{"id": "browser-client-id", "clientId": "ai-box-web"}],
                )
            return
        if path.endswith("/admin/realms/aibox/clients/browser-client-id"):
            if self.command == "PUT":
                if self.scenario == "put":
                    self._redirect()
                else:
                    type(self).put_payload = json.loads(body)
                    self._json(204)
                return
            type(self).full_reads += 1
            if self.scenario == "full" and self.full_reads == 1:
                self._redirect()
            elif self.scenario == "readback" and self.full_reads == 2:
                self._redirect()
            else:
                self._json(200, self.put_payload or browser_client())
            return
        self._json(404)

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle

    def log_message(self, *_args: object) -> None:
        return


class _AlternateUrlHandler(BaseHTTPRequestHandler):
    requests: list[dict[str, object]] = []

    def _capture(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length else b""
        self.requests.append(
            {
                "method": self.command,
                "authorization": self.headers.get("Authorization"),
                "body": body,
            }
        )
        scenario = self.path.rsplit("/", 1)[-1]
        if scenario == "token":
            payload: object | None = {"access_token": "redirected-token"}
            status = 200
        elif scenario == "lookup":
            payload = [{"id": "browser-client-id", "clientId": "ai-box-web"}]
            status = 200
        elif scenario == "full":
            payload = browser_client()
            status = 200
        elif scenario == "readback":
            payload = exact_browser_client()
            status = 200
        else:
            payload = None
            status = 204
        raw = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        if raw:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        if raw:
            self.wfile.write(raw)

    do_GET = _capture
    do_POST = _capture
    do_PUT = _capture

    def log_message(self, *_args: object) -> None:
        return


@pytest.mark.parametrize(
    ("scenario", "redirect_status"),
    [
        ("token", 301),
        ("lookup", 302),
        ("full", 303),
        ("put", 307),
        ("readback", 308),
    ],
)
def test_every_admin_rest_redirect_fails_without_sending_a_second_request(
    scenario: str,
    redirect_status: int,
) -> None:
    helper = load_helper()
    alternate = ThreadingHTTPServer(("127.0.0.1", 0), _AlternateUrlHandler)
    primary = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectingKeycloakHandler)
    _AlternateUrlHandler.requests = []
    _RedirectingKeycloakHandler.scenario = scenario
    _RedirectingKeycloakHandler.redirect_status = redirect_status
    _RedirectingKeycloakHandler.alternate_base_url = (
        f"http://127.0.0.1:{alternate.server_port}"
    )
    _RedirectingKeycloakHandler.full_reads = 0
    _RedirectingKeycloakHandler.put_payload = None
    threads = [
        threading.Thread(target=server.serve_forever)
        for server in (alternate, primary)
    ]
    for thread in threads:
        thread.start()
    try:
        with pytest.raises(
            helper.ReconciliationError,
            match="^keycloak_redirect_rejected$",
        ):
            helper.reconcile_browser_client(
                base_url=f"http://127.0.0.1:{primary.server_port}",
                realm="aibox",
                admin_username="aibox-admin",
                admin_password="kc-admin-secret",
            )
    finally:
        primary.shutdown()
        alternate.shutdown()
        primary.server_close()
        alternate.server_close()
        for thread in threads:
            thread.join(timeout=5)

    assert not any(thread.is_alive() for thread in threads)
    assert _AlternateUrlHandler.requests == []


@pytest.mark.parametrize("status_code", range(300, 400))
def test_entire_3xx_status_class_is_a_typed_reconciliation_failure(
    status_code: int,
) -> None:
    helper = load_helper()
    calls = 0

    def respond_once(_request, timeout: int):
        nonlocal calls
        calls += 1
        assert timeout == 15
        return Response(status_code)

    with pytest.raises(
        helper.ReconciliationError,
        match="^keycloak_redirect_rejected$",
    ):
        helper._request_json(
            "http://127.0.0.1:8081/admin/realms/aibox/clients",
            opener=respond_once,
        )
    assert calls == 1


def test_default_public_origin_is_generic_and_not_a_private_deployment():
    helper = load_helper()
    fake = FakeKeycloak()

    helper.reconcile_browser_client(
        base_url="http://127.0.0.1:8081",
        realm="aibox",
        admin_username="aibox-admin",
        admin_password="kc-admin-secret",
        opener=fake.open,
    )

    assert set(fake.put_payload["webOrigins"]) == LOCAL_ORIGINS | {"https://aibox.example.com"}
