#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))

from app.restore_probe_receipt import write_probe_receipt  # noqa: E402


def post_form(url: str, values: dict[str, str]) -> dict[str, object]:
    request = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(values).encode("ascii"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read(256 * 1024))


def get_json(url: str, token: str | None = None) -> dict[str, object]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    request = urllib.request.Request(
        url,
        headers=headers,
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read(256 * 1024))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("credential_file", type=Path)
    parser.add_argument("--keycloak-origin", required=True)
    parser.add_argument("--gateway-origin", required=True)
    parser.add_argument("--expected-tenant-id", required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--restore-test-id", required=True)
    args = parser.parse_args()
    try:
        payload = json.loads(args.credential_file.read_bytes())
        if set(payload) != {"realm", "client_id", "client_secret"}:
            raise RuntimeError("RESTORE_OIDC_CREDENTIAL_CONTRACT_INVALID")
        token_response = post_form(
            f"{args.keycloak_origin}/realms/{payload['realm']}/protocol/openid-connect/token",
            {
                "grant_type": "client_credentials",
                "client_id": payload["client_id"],
                "client_secret": payload["client_secret"],
            },
        )
        token = token_response.get("access_token")
        if not isinstance(token, str) or not token:
            raise RuntimeError("RESTORE_OIDC_TOKEN_UNAVAILABLE")
        health = get_json(f"{args.gateway_origin}/api/v1/health")
        if health != {
            "status": "HEALTHY",
            "checks": {"database": True, "keycloak": True},
        }:
            raise RuntimeError("RESTORE_GATEWAY_HEALTH_FAILED")
        me = get_json(f"{args.gateway_origin}/api/v1/me", token)
        if me.get("tenant_id") != args.expected_tenant_id:
            raise RuntimeError("RESTORE_PRODUCT_AUTHORIZATION_TENANT_MISMATCH")
        write_probe_receipt(args.receipt, args.restore_test_id, "IDENTITY_AUTH")
        print("RESTORE_OIDC_AND_PRODUCT_AUTHORIZATION:PASS")
        return 0
    except Exception as exc:
        print(f"RESTORE_OIDC_AND_PRODUCT_AUTHORIZATION:FAIL:{type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
