#!/usr/bin/env python3
from __future__ import annotations

import argparse
import copy
import ipaddress
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any, TextIO


OpenUrl = Callable[..., Any]

_REALM = "aibox"
_CLIENT_ID = "ai-box-web"
_ADMIN_CLI_CLIENT_ID = "admin-cli"
_RESTORE_CLIENT_ID = "ai-box-restore-test"
_RESTORE_AUDIENCE_MAPPER_NAME = "restore-test-audience"
_PUBLIC_ORIGIN = "https://aibox.example.com"
_LOCAL_ORIGINS = frozenset(
    {
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:8080",
        "http://127.0.0.1:8080",
    }
)
_EXPECTED_ORIGINS = _LOCAL_ORIGINS | {_PUBLIC_ORIGIN}
_EXPECTED_REDIRECTS = {f"{origin}/auth/callback" for origin in _EXPECTED_ORIGINS}
_MANAGED_FIELDS = frozenset(
    {
        "publicClient",
        "standardFlowEnabled",
        "implicitFlowEnabled",
        "directAccessGrantsEnabled",
        "serviceAccountsEnabled",
        "redirectUris",
        "webOrigins",
    }
)


class ReconciliationError(RuntimeError):
    pass


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


_NO_REDIRECT_OPEN = urllib.request.build_opener(_RejectRedirects()).open


def _request_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    payload: object | None = None,
    form: dict[str, str] | None = None,
    expected_statuses: frozenset[int] = frozenset({200}),
    opener: OpenUrl = _NO_REDIRECT_OPEN,
) -> object | None:
    headers = {"Accept": "application/json"}
    body = None
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    elif form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urllib.parse.urlencode(form).encode("ascii")
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with opener(request, timeout=15) as response:
            if 300 <= response.status < 400:
                raise ReconciliationError("keycloak_redirect_rejected")
            if response.status not in expected_statuses:
                raise ReconciliationError("keycloak_response_status_invalid")
            raw = response.read()
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            raise ReconciliationError("keycloak_redirect_rejected") from None
        raise
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        raise ReconciliationError("keycloak_response_invalid") from None


def _validate_base_url(base_url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(base_url)
        port = parsed.port
    except ValueError:
        raise ReconciliationError("keycloak_admin_base_url_invalid") from None
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or port is None
        or not 1 <= port <= 65535
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ReconciliationError("keycloak_admin_base_url_invalid")
    return f"http://127.0.0.1:{port}"


def validate_public_origin(value: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
        host = parsed.hostname or ""
        if ":" in host:
            rendered_host = f"[{ipaddress.IPv6Address(host).compressed}]"
        else:
            rendered_host = host
            if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split(".")):
                raise ValueError
        canonical = f"{parsed.scheme}://{rendered_host}"
        if port is not None:
            canonical += f":{port}"
        if (
            not value.isascii() or len(value) > 255 or value != canonical
            or parsed.scheme not in {"http", "https"}
            or parsed.username is not None or parsed.password is not None
            or parsed.path or parsed.query or parsed.fragment
            or (port is not None and not 1 <= port <= 65535)
            or (parsed.scheme, port) in {("http", 80), ("https", 443)}
            or (parsed.scheme == "http" and host not in {"localhost", "127.0.0.1", "::1"})
        ):
            raise ValueError
    except (ValueError, TypeError):
        raise ReconciliationError("keycloak_public_origin_invalid") from None
    return value


def _client_matches_contract(client: object, public_origin: str = _PUBLIC_ORIGIN) -> bool:
    if not isinstance(client, dict):
        return False
    attributes = client.get("attributes")
    return (
        client.get("clientId") == _CLIENT_ID
        and client.get("publicClient") is True
        and client.get("standardFlowEnabled") is True
        and client.get("implicitFlowEnabled") is False
        and client.get("directAccessGrantsEnabled") is False
        and client.get("serviceAccountsEnabled") is False
        and isinstance(client.get("redirectUris"), list)
        and set(client["redirectUris"]) == {f"{origin}/auth/callback" for origin in _LOCAL_ORIGINS | {public_origin}}
        and isinstance(client.get("webOrigins"), list)
        and set(client["webOrigins"]) == _LOCAL_ORIGINS | {public_origin}
        and isinstance(attributes, dict)
        and attributes.get("pkce.code.challenge.method") == "S256"
        and all("*" not in value for value in client["redirectUris"])
        and all("*" not in value for value in client["webOrigins"])
    )


def _desired_client(current: object, public_origin: str = _PUBLIC_ORIGIN) -> dict[str, object]:
    if (
        not isinstance(current, dict)
        or current.get("clientId") != _CLIENT_ID
        or not isinstance(current.get("id"), str)
        or not current["id"]
    ):
        raise ReconciliationError("keycloak_browser_client_invalid")
    attributes = current.get("attributes")
    if attributes is None:
        attributes = {}
    if not isinstance(attributes, dict):
        raise ReconciliationError("keycloak_browser_client_attributes_invalid")
    desired = copy.deepcopy(current)
    desired.update(
        {
            "publicClient": True,
            "standardFlowEnabled": True,
            "implicitFlowEnabled": False,
            "directAccessGrantsEnabled": False,
            "serviceAccountsEnabled": False,
            "redirectUris": sorted(f"{origin}/auth/callback" for origin in _LOCAL_ORIGINS | {public_origin}),
            "webOrigins": sorted(_LOCAL_ORIGINS | {public_origin}),
        }
    )
    desired_attributes = copy.deepcopy(attributes)
    desired_attributes["pkce.code.challenge.method"] = "S256"
    desired["attributes"] = desired_attributes
    return desired


def _unmanaged_client_fields(client: object) -> dict[str, object]:
    if not isinstance(client, dict):
        raise ReconciliationError("keycloak_browser_client_readback_mismatch")
    unmanaged = copy.deepcopy(client)
    for field in _MANAGED_FIELDS:
        unmanaged.pop(field, None)
    attributes = unmanaged.get("attributes")
    if attributes is None:
        return unmanaged
    if not isinstance(attributes, dict):
        raise ReconciliationError("keycloak_browser_client_readback_mismatch")
    attributes.pop("pkce.code.challenge.method", None)
    return unmanaged


def _lookup_unique_client_id(
    clients_url: str,
    *,
    client_id: str,
    token: str,
    opener: OpenUrl,
    error_code: str,
) -> str:
    query = urllib.parse.urlencode({"clientId": client_id, "search": "true"})
    matches = _request_json(f"{clients_url}?{query}", token=token, opener=opener)
    if not isinstance(matches, list):
        raise ReconciliationError(error_code)
    exact = [
        item
        for item in matches
        if isinstance(item, dict) and item.get("clientId") == client_id
    ]
    if (
        len(exact) != 1
        or not isinstance(exact[0].get("id"), str)
        or not exact[0]["id"]
    ):
        raise ReconciliationError(error_code)
    return exact[0]["id"]


def _desired_admin_cli(current: object) -> dict[str, object]:
    if (
        not isinstance(current, dict)
        or current.get("clientId") != _ADMIN_CLI_CLIENT_ID
        or not isinstance(current.get("id"), str)
        or not current["id"]
    ):
        raise ReconciliationError("keycloak_admin_cli_invalid")
    desired = copy.deepcopy(current)
    desired["directAccessGrantsEnabled"] = False
    return desired


def _admin_cli_readback_matches(current: object, readback: object) -> bool:
    if not isinstance(current, dict) or not isinstance(readback, dict):
        return False
    current_unmanaged = copy.deepcopy(current)
    readback_unmanaged = copy.deepcopy(readback)
    current_unmanaged.pop("directAccessGrantsEnabled", None)
    readback_unmanaged.pop("directAccessGrantsEnabled", None)
    return (
        readback.get("clientId") == _ADMIN_CLI_CLIENT_ID
        and readback.get("directAccessGrantsEnabled") is False
        and readback_unmanaged == current_unmanaged
    )


def _validate_realm_client_inventory(inventory: object) -> str | None:
    if not isinstance(inventory, list) or len(inventory) >= 1000:
        raise ReconciliationError("keycloak_client_inventory_invalid")
    restore_internal_id = None
    for client in inventory:
        if (
            not isinstance(client, dict)
            or not isinstance(client.get("clientId"), str)
            or not client["clientId"]
        ):
            raise ReconciliationError("keycloak_client_inventory_invalid")
        if client["clientId"] == _RESTORE_CLIENT_ID:
            if (
                restore_internal_id is not None
                or not isinstance(client.get("id"), str)
                or not client["id"]
                or type(client.get("directAccessGrantsEnabled")) is not bool
                or client["directAccessGrantsEnabled"] is not False
                or type(client.get("serviceAccountsEnabled")) is not bool
                or client["serviceAccountsEnabled"] is not True
            ):
                raise ReconciliationError("keycloak_restore_client_invalid")
            restore_internal_id = client["id"]
            continue
        direct_grant = client.get("directAccessGrantsEnabled")
        service_account = client.get("serviceAccountsEnabled")
        if type(direct_grant) is not bool or type(service_account) is not bool:
            raise ReconciliationError("keycloak_client_inventory_invalid")
        if direct_grant or service_account:
            raise ReconciliationError("keycloak_client_inventory_unsafe")
    return restore_internal_id


def _validate_restore_client(client: object, *, expected_id: str) -> None:
    if not isinstance(client, dict):
        raise ReconciliationError("keycloak_restore_client_invalid")
    expected_boolean_fields = {
        "enabled": True,
        "publicClient": False,
        "serviceAccountsEnabled": True,
        "standardFlowEnabled": False,
        "directAccessGrantsEnabled": False,
        "implicitFlowEnabled": False,
    }
    if (
        client.get("id") != expected_id
        or client.get("clientId") != _RESTORE_CLIENT_ID
    ):
        raise ReconciliationError("keycloak_restore_client_invalid")
    for field, expected in expected_boolean_fields.items():
        value = client.get(field)
        if type(value) is not bool or value is not expected:
            raise ReconciliationError("keycloak_restore_client_invalid")


def _validate_restore_audience_mapper(mappers: object) -> None:
    if not isinstance(mappers, list):
        raise ReconciliationError("keycloak_restore_mapper_invalid")
    matches = [
        mapper
        for mapper in mappers
        if isinstance(mapper, dict)
        and mapper.get("name") == _RESTORE_AUDIENCE_MAPPER_NAME
    ]
    if len(matches) != 1:
        raise ReconciliationError("keycloak_restore_mapper_invalid")
    mapper = matches[0]
    config = mapper.get("config")
    if (
        mapper.get("protocol") != "openid-connect"
        or mapper.get("protocolMapper") != "oidc-audience-mapper"
        or not isinstance(config, dict)
        or config.get("included.client.audience") != _CLIENT_ID
        or config.get("access.token.claim") != "true"
    ):
        raise ReconciliationError("keycloak_restore_mapper_invalid")


def reconcile_browser_client(
    *,
    base_url: str,
    realm: str,
    admin_username: str,
    admin_password: str,
    public_origin: str = _PUBLIC_ORIGIN,
    harden_admin_cli: bool = True,
    opener: OpenUrl = _NO_REDIRECT_OPEN,
) -> bool:
    if realm != _REALM or not admin_username or not admin_password:
        raise ReconciliationError("keycloak_admin_input_invalid")
    base_url = _validate_base_url(base_url)
    public_origin = validate_public_origin(public_origin)
    if type(harden_admin_cli) is not bool:
        raise ReconciliationError("keycloak_admin_input_invalid")
    try:
        token_payload = _request_json(
            f"{base_url}/realms/master/protocol/openid-connect/token",
            method="POST",
            form={
                "client_id": "admin-cli",
                "grant_type": "password",
                "username": admin_username,
                "password": admin_password,
            },
            opener=opener,
        )
        if (
            not isinstance(token_payload, dict)
            or not isinstance(token_payload.get("access_token"), str)
            or not token_payload["access_token"]
        ):
            raise ReconciliationError("keycloak_admin_authentication_failed")
        token = token_payload["access_token"]
        clients_url = f"{base_url}/admin/realms/{_REALM}/clients"
        internal_id = _lookup_unique_client_id(
            clients_url,
            client_id=_CLIENT_ID,
            token=token,
            opener=opener,
            error_code="keycloak_browser_client_ambiguous",
        )
        client_url = f"{clients_url}/{urllib.parse.quote(internal_id, safe='')}"
        current = _request_json(client_url, token=token, opener=opener)
        desired = _desired_client(current, public_origin)
        changed = desired != current
        if changed:
            _request_json(
                client_url,
                method="PUT",
                token=token,
                payload=desired,
                expected_statuses=frozenset({204}),
                opener=opener,
            )
        readback = _request_json(client_url, token=token, opener=opener)
        if (
            not _client_matches_contract(readback, public_origin)
            or _unmanaged_client_fields(readback)
            != _unmanaged_client_fields(current)
        ):
            raise ReconciliationError("keycloak_browser_client_readback_mismatch")

        if not harden_admin_cli:
            return changed

        admin_internal_id = _lookup_unique_client_id(
            clients_url,
            client_id=_ADMIN_CLI_CLIENT_ID,
            token=token,
            opener=opener,
            error_code="keycloak_admin_cli_ambiguous",
        )
        admin_url = f"{clients_url}/{urllib.parse.quote(admin_internal_id, safe='')}"
        current_admin = _request_json(admin_url, token=token, opener=opener)
        desired_admin = _desired_admin_cli(current_admin)
        admin_changed = desired_admin != current_admin
        if admin_changed:
            _request_json(
                admin_url,
                method="PUT",
                token=token,
                payload=desired_admin,
                expected_statuses=frozenset({204}),
                opener=opener,
            )
        admin_readback = _request_json(admin_url, token=token, opener=opener)
        if not _admin_cli_readback_matches(current_admin, admin_readback):
            raise ReconciliationError("keycloak_admin_cli_readback_mismatch")

        inventory = _request_json(
            f"{clients_url}?max=1000", token=token, opener=opener
        )
        restore_internal_id = _validate_realm_client_inventory(inventory)
        if restore_internal_id is not None:
            restore_url = (
                f"{clients_url}/"
                f"{urllib.parse.quote(restore_internal_id, safe='')}"
            )
            restore_client = _request_json(
                restore_url, token=token, opener=opener
            )
            _validate_restore_client(
                restore_client,
                expected_id=restore_internal_id,
            )
            restore_mappers = _request_json(
                f"{restore_url}/protocol-mappers/models",
                token=token,
                opener=opener,
            )
            _validate_restore_audience_mapper(restore_mappers)
        return changed or admin_changed
    except ReconciliationError:
        raise
    except Exception:
        raise ReconciliationError("keycloak_admin_unavailable") from None


def _read_stdin_configuration(stdin: TextIO) -> tuple[str, str, str, str]:
    values = stdin.read().splitlines()
    if len(values) != 4 or any(not value or value.strip() != value for value in values):
        raise ReconciliationError("keycloak_admin_input_invalid")
    return values[0], values[1], values[2], values[3]


def main(
    *,
    stdin: TextIO = sys.stdin,
    opener: OpenUrl = _NO_REDIRECT_OPEN,
    argv: list[str] | None = None,
) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--public-origin", default=_PUBLIC_ORIGIN)
    parser.add_argument("--browser-only", action="store_true")
    args = parser.parse_args([] if argv is None else argv)
    try:
        base_url, realm, admin_username, admin_password = _read_stdin_configuration(
            stdin
        )
        reconcile_browser_client(
            base_url=base_url,
            realm=realm,
            admin_username=admin_username,
            admin_password=admin_password,
            public_origin=args.public_origin,
            harden_admin_cli=not args.browser_only,
            opener=opener,
        )
    except ReconciliationError:
        print("KEYCLOAK_BROWSER_CLIENT_RECONCILIATION_FAILED", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(argv=sys.argv[1:]))
