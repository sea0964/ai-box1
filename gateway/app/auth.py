from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated

import jwt
from fastapi import Header, HTTPException, status
from jwt import PyJWKClient
from jwt.exceptions import InvalidTokenError, PyJWKClientError

from app.config import get_settings


@dataclass(frozen=True)
class ExternalIdentity:
    provider: str
    issuer: str
    subject: str
    username: str | None
    email: str | None
    assurance: str
    # Only populated from the signature-verified access-token claims.
    auth_time: int | None = None
    issued_at: int | None = None


@lru_cache
def get_jwks_client(jwks_url: str) -> PyJWKClient:
    # Authentication is on the request path. A broken IdP/DNS route must fail
    # closed within a bounded time instead of tying up a worker for the library
    # default network timeout.
    return PyJWKClient(jwks_url, cache_keys=True, timeout=5)


def _extract_bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authorization header",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return token.strip()


def _decode_keycloak_token(token: str) -> dict:
    settings = get_settings()
    try:
        signing_key = get_jwks_client(settings.keycloak_jwks_url).get_signing_key_from_jwt(token)
        return jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=settings.keycloak_audience,
            issuer=settings.keycloak_issuer,
            options={
                "require": ["exp", "iat", "iss", "sub"],
            },
        )
    except (InvalidTokenError, PyJWKClientError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired identity token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


def _optional_string_claim(claims: dict, name: str) -> str | None:
    value = claims.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Identity token contains an invalid claim type",
            headers={"WWW-Authenticate": "Bearer"},
        )
    normalized = value.strip()
    return normalized or None


def authenticate_external_identity(
    authorization: Annotated[str | None, Header()] = None,
) -> ExternalIdentity:
    token = _extract_bearer_token(authorization)
    claims = _decode_keycloak_token(token)

    subject = str(claims.get("sub") or "").strip()
    issuer = str(claims.get("iss") or "").strip()
    if not subject or not issuer:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Identity token is missing required subject information",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return ExternalIdentity(
        provider="KEYCLOAK",
        issuer=issuer,
        subject=subject,
        username=_optional_string_claim(claims, "preferred_username"),
        email=_optional_string_claim(claims, "email"),
        assurance="STANDARD",
        auth_time=claims.get("auth_time") if type(claims.get("auth_time")) is int else None,
        issued_at=claims.get("iat") if type(claims.get("iat")) is int else None,
    )
