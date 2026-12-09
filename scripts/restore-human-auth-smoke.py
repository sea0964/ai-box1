#!/usr/bin/env python3
"""Check a restored synthetic Web identity with normal OIDC code + PKCE."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import secrets
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlparse, urlunparse

import requests


class LoginForm(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.action: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "form" and dict(attrs).get("id") == "kc-form-login":
            self.action = dict(attrs).get("action")


def resolve_login_action(html: str, keycloak_origin: str) -> str:
    form = LoginForm()
    form.feed(html)
    action = urlparse(form.action or "")
    if (
        action.scheme not in {"http", "https"}
        or action.hostname not in {"localhost", "127.0.0.1"}
        or not action.path.startswith("/realms/aibox/login-actions/")
        or action.username is not None
        or action.password is not None
    ):
        raise ValueError("LOGIN_ACTION_INVALID")
    internal = urlparse(keycloak_origin)
    if internal.scheme != "http" or not internal.netloc:
        raise ValueError("KEYCLOAK_ORIGIN_INVALID")
    return urlunparse(
        (internal.scheme, internal.netloc, action.path, action.params, action.query, "")
    )


def callback_code(status_code: int, location: str, expected_state: str) -> str:
    if status_code not in {302, 303}:
        raise ValueError("RESTORE_HUMAN_LOGIN_NOT_REDIRECTED")
    callback = urlparse(location)
    if urlunparse((callback.scheme, callback.netloc, callback.path, "", "", "")) != (
        "http://localhost:8080/auth/callback"
    ):
        raise ValueError("RESTORE_HUMAN_REDIRECT_INVALID")
    query = parse_qs(callback.query)
    if query.get("state") != [expected_state]:
        raise ValueError("RESTORE_HUMAN_STATE_INVALID")
    if len(query.get("code", [])) != 1:
        raise ValueError("RESTORE_HUMAN_CODE_MISSING")
    return query["code"][0]


SAFE_FAILURE_CODES = frozenset({
    "LOGIN_ACTION_INVALID",
    "KEYCLOAK_ORIGIN_INVALID",
    "RESTORE_HUMAN_CREDENTIAL_INVALID",
    "RESTORE_HUMAN_CALLBACK_INVALID",
    "RESTORE_HUMAN_LOGIN_NOT_REDIRECTED",
    "RESTORE_HUMAN_REDIRECT_INVALID",
    "RESTORE_HUMAN_STATE_INVALID",
    "RESTORE_HUMAN_CODE_MISSING",
    "RESTORE_HUMAN_TOKEN_INVALID",
    "RESTORE_HUMAN_IDENTITY_MISMATCH",
    "RESTORE_HUMAN_KNOWLEDGE_BASE_MISMATCH",
})


def safe_failure_code(exc: Exception) -> str:
    if isinstance(exc, ValueError) and str(exc) in SAFE_FAILURE_CODES:
        return str(exc)
    return type(exc).__name__


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("credential_file", type=Path)
    parser.add_argument("--keycloak-origin", required=True)
    parser.add_argument("--gateway-origin", required=True)
    parser.add_argument("--expected-tenant-id", required=True)
    args = parser.parse_args()
    try:
        credential = json.loads(args.credential_file.read_bytes())
        if set(credential) != {
            "username", "password", "expected_user_id", "expected_knowledge_base_id"
        } or any(not isinstance(value, str) or not value for value in credential.values()):
            raise ValueError("RESTORE_HUMAN_CREDENTIAL_INVALID")

        redirect_uri = "http://localhost:8080/auth/callback"
        verifier = secrets.token_urlsafe(48)
        state = secrets.token_urlsafe(24)
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii")).digest()
        ).rstrip(b"=").decode("ascii")
        keycloak = args.keycloak_origin.rstrip("/")
        gateway = args.gateway_origin.rstrip("/")
        with requests.Session() as session:
            session.trust_env = False
            auth = session.get(
                keycloak + "/realms/aibox/protocol/openid-connect/auth",
                params={
                    "client_id": "ai-box-web",
                    "redirect_uri": redirect_uri,
                    "response_type": "code",
                    "scope": "openid profile email",
                    "state": state,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                },
                timeout=20,
            )
            auth.raise_for_status()
            login = session.post(
                resolve_login_action(auth.text, keycloak),
                data={
                    "username": credential["username"],
                    "password": credential["password"],
                    "credentialId": "",
                },
                allow_redirects=False,
                timeout=20,
            )
            code = callback_code(login.status_code, login.headers.get("Location", ""), state)
            token_response = session.post(
                keycloak + "/realms/aibox/protocol/openid-connect/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": "ai-box-web",
                    "redirect_uri": redirect_uri,
                    "code_verifier": verifier,
                    "code": code,
                },
                timeout=20,
            )
            token_response.raise_for_status()
            token = token_response.json().get("access_token")
            if not isinstance(token, str) or not token:
                raise ValueError("RESTORE_HUMAN_TOKEN_INVALID")
            headers = {"Authorization": "Bearer " + token}
            me_response = session.get(gateway + "/api/v1/me", headers=headers, timeout=20)
            me_response.raise_for_status()
            me = me_response.json()
            if (
                me.get("tenant_id") != args.expected_tenant_id
                or me.get("user_id") != credential["expected_user_id"]
                or me.get("membership_status") != "ACTIVE"
            ):
                raise ValueError("RESTORE_HUMAN_IDENTITY_MISMATCH")
            kb_response = session.get(
                gateway + "/api/v1/knowledge-bases/current", headers=headers, timeout=20
            )
            kb_response.raise_for_status()
            kb = kb_response.json()
            if kb.get("knowledge_base_id") != credential["expected_knowledge_base_id"]:
                raise ValueError("RESTORE_HUMAN_KNOWLEDGE_BASE_MISMATCH")
        print("RESTORE_HUMAN_WEB_OIDC:PASS")
        return 0
    except Exception as exc:
        print(f"RESTORE_HUMAN_WEB_OIDC:FAIL:{safe_failure_code(exc)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
