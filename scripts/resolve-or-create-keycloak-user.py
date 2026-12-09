#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any


OpenUrl = Callable[..., Any]


def _request_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    payload: object | None = None,
    form: dict[str, str] | None = None,
    opener: OpenUrl = urllib.request.urlopen,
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
    with opener(request, timeout=15) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


def resolve_or_create_user(
    *,
    base_url: str,
    realm: str,
    admin_username: str,
    admin_password: str,
    username: str,
    password: str,
    display_name: str,
    email: str | None,
    opener: OpenUrl = urllib.request.urlopen,
) -> tuple[str, bool]:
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
    if not isinstance(token_payload, dict) or not isinstance(
        token_payload.get("access_token"), str
    ):
        raise RuntimeError("keycloak_admin_authentication_failed")
    token = token_payload["access_token"]
    users_url = f"{base_url}/admin/realms/{urllib.parse.quote(realm, safe='')}/users"
    lookup_url = f"{users_url}?{urllib.parse.urlencode({'username': username, 'exact': 'true'})}"

    users = _request_json(lookup_url, token=token, opener=opener)
    if not isinstance(users, list):
        raise RuntimeError("keycloak_user_lookup_invalid")
    created = False
    if not users:
        if not email:
            raise RuntimeError("ai_box_initial_admin_email_required")
        name_parts = display_name.rsplit(" ", 1)
        first_name, last_name = (
            (name_parts[0], name_parts[1])
            if len(name_parts) == 2
            else (display_name, display_name)
        )
        user_payload: dict[str, object] = {
            "username": username,
            "enabled": True,
            "firstName": first_name,
            "lastName": last_name,
            "credentials": [
                {"type": "password", "value": password, "temporary": False}
            ],
        }
        user_payload.update({"email": email, "emailVerified": True})
        _request_json(
            users_url,
            method="POST",
            token=token,
            payload=user_payload,
            opener=opener,
        )
        users = _request_json(lookup_url, token=token, opener=opener)
        created = True
    if not isinstance(users, list) or len(users) != 1:
        raise RuntimeError("keycloak_user_ambiguous")
    user = users[0]
    if (
        not isinstance(user, dict)
        or user.get("username") != username
        or user.get("enabled") is not True
        or not isinstance(user.get("id"), str)
        or not user["id"]
    ):
        raise RuntimeError("keycloak_user_incompatible")
    subject = user["id"]
    return subject, created


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value or value.strip() != value:
        raise RuntimeError(f"{name.lower()}_invalid")
    return value


def _required_environment() -> dict[str, str | None]:
    email = os.environ.get("AI_BOX_INITIAL_ADMIN_EMAIL", "")
    if email and email.strip() != email:
        raise RuntimeError("ai_box_initial_admin_email_invalid")
    return {
        "base_url": _required("AI_BOX_KEYCLOAK_ADMIN_BASE_URL").rstrip("/"),
        "realm": os.environ.get("AI_BOX_KEYCLOAK_REALM", "aibox"),
        "admin_username": _required("AI_BOX_KEYCLOAK_ADMIN_USERNAME"),
        "admin_password": _required("AI_BOX_KEYCLOAK_ADMIN_PASSWORD"),
        "username": _required("AI_BOX_INITIAL_ADMIN_USERNAME"),
        "password": _required("AI_BOX_INITIAL_ADMIN_PASSWORD"),
        "display_name": _required("AI_BOX_INITIAL_ADMIN_DISPLAY_NAME"),
        "email": email or None,
    }


def main() -> int:
    environment = _required_environment()
    last_error: urllib.error.URLError | None = None
    for attempt in range(30):
        try:
            subject, _created = resolve_or_create_user(**environment)
            break
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500:
                raise
            last_error = exc
        except urllib.error.URLError as exc:
            last_error = exc
        if attempt < 29:
            time.sleep(2)
    else:
        raise RuntimeError("keycloak_not_ready") from last_error
    print(subject)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
