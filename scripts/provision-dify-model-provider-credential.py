#!/usr/bin/env python3
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import uuid
from argparse import Namespace
from collections.abc import Callable, Mapping
from typing import NoReturn
from urllib.parse import urlsplit

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db import get_session_factory
from app.dify_answer_runtime_bootstrap import (
    DifyAnswerRuntimeBootstrapClient,
    DifyModelCredentialTarget,
)
from app.models import Deployment, Tenant, secret_records
from app.model_provider_configuration import (
    ACTIVE_SECRET_TYPE,
    MAX_ENVELOPE_BYTES,
    MODEL_TYPE,
    PLUGIN_PACKAGE_DIGEST,
    PLUGIN_UNIQUE_IDENTIFIER,
    PLUGIN_VERSION,
    PROVIDER_ID,
    ModelProviderConfigurationInput,
    build_provider_envelope,
    dify_credentials,
    parse_provider_envelope,
)
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore


_SUPPORTED_RUNTIME = "DIFY"
_SUPPORTED_RUNTIME_VERSION = "1.17.0"
_MODEL_SECRET_TYPE = ACTIVE_SECRET_TYPE
_ADMIN_EMAIL = "runtime-smoke@aibox.invalid"
_ALLOWED_DEPLOYMENT_MODES = frozenset({"CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"})
_PROVIDER = PROVIDER_ID
_MODEL = "ai-box"
_MODEL_TYPE = MODEL_TYPE
_PLUGIN_VERSION = PLUGIN_VERSION
_PLUGIN_PACKAGE_DIGEST = PLUGIN_PACKAGE_DIGEST
_PLUGIN_UNIQUE_IDENTIFIER = PLUGIN_UNIQUE_IDENTIFIER
_MODEL_CREDENTIAL_ENV_NAMES: tuple[str, ...] = ()
_MAX_ENVELOPE_BYTES = MAX_ENVELOPE_BYTES


class ProvisioningStop(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _stop(code: str) -> NoReturn:
    raise ProvisioningStop(code)


def _preflight_target(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    deployment_id: uuid.UUID,
    deployment_mode: str,
    environment: str,
) -> None:
    if deployment_mode not in _ALLOWED_DEPLOYMENT_MODES or not environment.strip():
        _stop("TARGET_IDENTITY_MISMATCH")
    try:
        tenant = db.scalar(
            select(Tenant)
            .where(Tenant.tenant_id == tenant_id, Tenant.status == "ACTIVE")
            .with_for_update()
        )
        deployment = db.scalar(
            select(Deployment).where(
                Deployment.tenant_id == tenant_id,
                Deployment.deployment_id == deployment_id,
            )
        )
    except SQLAlchemyError:
        _stop("TARGET_PREFLIGHT_UNAVAILABLE")
    if (
        tenant is None
        or deployment is None
        or deployment.deployment_mode != deployment_mode
        or deployment.environment != environment
        or deployment.lifecycle_status != "ACTIVE"
    ):
        _stop("TARGET_IDENTITY_MISMATCH")


def _active_provider_secret_refs(
    db: Session,
    *,
    tenant_id: uuid.UUID,
) -> tuple[uuid.UUID, ...]:
    try:
        values = tuple(
            db.scalars(
                select(secret_records.c.secret_id)
                .where(
                    secret_records.c.tenant_id == tenant_id,
                    secret_records.c.secret_type == _MODEL_SECRET_TYPE,
                    secret_records.c.status == "ACTIVE",
                )
                .order_by(secret_records.c.secret_id)
            ).all()
        )
    except SQLAlchemyError:
        _stop("MODEL_PROVIDER_CREDENTIAL_CUSTODY_UNAVAILABLE")
    if not all(isinstance(value, uuid.UUID) for value in values):
        _stop("MODEL_PROVIDER_CREDENTIAL_CUSTODY_UNAVAILABLE")
    return values


def _validate_arguments(args: Namespace) -> None:
    if (
        args.mode not in {"adopt", "rebind"}
        or args.runtime != _SUPPORTED_RUNTIME
        or args.runtime_version != _SUPPORTED_RUNTIME_VERSION
        or args.deployment_mode not in _ALLOWED_DEPLOYMENT_MODES
    ):
        _stop("MODEL_PROVIDER_CONFIGURATION_INVALID")
    if args.mode == "rebind":
        return
    if args.provider != _PROVIDER or args.model != _MODEL:
        _stop("MODEL_PROVIDER_CONFIGURATION_INVALID")
    endpoint = urlsplit(args.endpoint_url)
    if (
        endpoint.scheme not in {"http", "https"}
        or not endpoint.hostname
        or endpoint.username is not None
        or endpoint.password is not None
        or endpoint.query
        or endpoint.fragment
        or not 1 <= args.max_tokens_to_sample <= args.context_size <= 2_000_000
    ):
        _stop("MODEL_PROVIDER_CONFIGURATION_INVALID")


def _build_envelope(args: Namespace, api_key: SecretStr) -> dict[str, object]:
    _validate_arguments(args)
    try:
        configuration = ModelProviderConfigurationInput(
            base_url=args.endpoint_url,
            model_name=_MODEL,
            endpoint_model_name=args.endpoint_model_name,
            context_size=args.context_size,
            max_output_tokens=args.max_tokens_to_sample,
            api_key=api_key,
            runtime_profile=getattr(args, "runtime_profile", "STRICT"),
        )
        return json.loads(build_provider_envelope(configuration))
    except Exception:
        _stop("MODEL_PROVIDER_CREDENTIAL_INPUT_INVALID")


def _serialize_envelope(envelope: Mapping[str, object]) -> str:
    try:
        candidate = json.dumps(
            dict(envelope),
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        )
        return build_provider_envelope(parse_provider_envelope(candidate))
    except Exception:
        _stop("MODEL_PROVIDER_CREDENTIAL_ENVELOPE_INVALID")


def _parse_envelope(encoded: str) -> dict[str, str]:
    try:
        configuration = parse_provider_envelope(encoded)
        if configuration.model_name != _MODEL:
            raise ValueError
        return dify_credentials(configuration)
    except Exception:
        _stop("MODEL_PROVIDER_CREDENTIAL_ENVELOPE_INVALID")


def _credential_name(secret_id: uuid.UUID) -> str:
    return f"aibox-{secret_id.hex[:16]}"


def _pass_receipt() -> dict[str, object]:
    return {
        "format": "AI_BOX_DIFY_MODEL_PROVIDER_CUSTODY_RESULT",
        "version": 1,
        "status": "PASS",
        "runtime": _SUPPORTED_RUNTIME,
        "runtime_version": _SUPPORTED_RUNTIME_VERSION,
        "credential_custody": "SECRETSTORE",
        "runtime_rebind": "PASS",
        "model_validation": "PASS",
    }


def _serialize_receipt(receipt: Mapping[str, object]) -> str:
    if dict(receipt) != _pass_receipt():
        _stop("RECEIPT_INVALID")
    return json.dumps(dict(receipt), ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _execute(
    args: Namespace,
    *,
    session_factory: Callable[[], object],
    secret_store: LocalEncryptedSecretStore,
    client: DifyAnswerRuntimeBootstrapClient,
    api_key_reader: Callable[[], str],
) -> dict[str, object]:
    _validate_arguments(args)
    try:
        client.validate_model_provider_plugin_identity(
            provider=_PROVIDER,
            version=_PLUGIN_VERSION,
            plugin_unique_identifier=_PLUGIN_UNIQUE_IDENTIFIER,
        )
    except Exception:  # noqa: BLE001 - closed exact-version runtime preflight
        _stop("DIFY_MODEL_PROVIDER_PLUGIN_IDENTITY_MISMATCH")
    secret_id: uuid.UUID
    credentials: dict[str, str]
    with session_factory() as db:
        _preflight_target(
            db,
            tenant_id=args.tenant_id,
            deployment_id=args.deployment_id,
            deployment_mode=args.deployment_mode,
            environment=args.environment,
        )
        refs = _active_provider_secret_refs(db, tenant_id=args.tenant_id)
        if len(refs) > 1:
            _stop("MODEL_PROVIDER_CREDENTIAL_CUSTODY_AMBIGUOUS")
        if args.mode == "adopt":
            if refs:
                _stop("MODEL_PROVIDER_CREDENTIAL_CUSTODY_ALREADY_EXISTS")
            try:
                raw_key = api_key_reader()
            except Exception:  # noqa: BLE001 - hidden operator input boundary
                _stop("MODEL_PROVIDER_CREDENTIAL_INPUT_UNAVAILABLE")
            envelope = _build_envelope(args, SecretStr(raw_key))
            try:
                secret_id = secret_store.store(
                    db,
                    args.tenant_id,
                    _MODEL_SECRET_TYPE,
                    _serialize_envelope(envelope),
                )
                db.commit()
            except ProvisioningStop:
                raise
            except Exception:  # noqa: BLE001 - SecretStore/DB boundary
                _stop("MODEL_PROVIDER_CREDENTIAL_CUSTODY_WRITE_FAILED")
        else:
            if not refs:
                _stop("MODEL_PROVIDER_CREDENTIAL_CUSTODY_UNAVAILABLE")
            secret_id = refs[0]
            try:
                encoded = secret_store.read(db, args.tenant_id, secret_id)
                credentials = _parse_envelope(encoded)
            except ProvisioningStop:
                raise
            except Exception:  # noqa: BLE001 - SecretStore/DB boundary
                _stop("MODEL_PROVIDER_CREDENTIAL_CUSTODY_UNAVAILABLE")
            db.rollback()

    if args.mode == "adopt":
        credentials = _parse_envelope(_serialize_envelope(envelope))
    target = DifyModelCredentialTarget(
        provider=_PROVIDER,
        model=_MODEL,
        model_type=_MODEL_TYPE,
        credential_name=_credential_name(secret_id),
    )
    try:
        client.rebind_model_credential(target, credentials)
    except Exception:  # noqa: BLE001 - never surface provider credential values
        _stop("DIFY_MODEL_PROVIDER_RUNTIME_REBIND_FAILED")
    return _pass_receipt()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="mode", required=True)
    for mode in ("adopt", "rebind"):
        command = subparsers.add_parser(mode)
        command.add_argument("--tenant-id", type=uuid.UUID, required=True)
        command.add_argument("--deployment-id", type=uuid.UUID, required=True)
        command.add_argument("--deployment-mode", choices=sorted(_ALLOWED_DEPLOYMENT_MODES), required=True)
        command.add_argument("--environment", required=True)
        command.add_argument("--runtime", choices=[_SUPPORTED_RUNTIME], required=True)
        command.add_argument("--runtime-version", choices=[_SUPPORTED_RUNTIME_VERSION], required=True)
        command.add_argument("--runtime-base-url", required=True)
        command.add_argument("--timeout-seconds", type=float, default=20)
        if mode == "adopt":
            command.add_argument("--runtime-profile", choices=["STRICT", "MIMO_OFFICIAL_THINKING_DISABLED"], default="STRICT")
            command.add_argument("--provider", choices=[_PROVIDER], required=True)
            command.add_argument("--model", choices=[_MODEL], required=True)
            command.add_argument("--endpoint-url", required=True)
            command.add_argument("--endpoint-model-name", required=True)
            command.add_argument("--context-size", type=int, default=200000)
            command.add_argument("--max-tokens-to-sample", type=int, default=4096)
    return parser


def main() -> int:
    try:
        args = _parser().parse_args()
        if args.mode == "adopt" and not sys.stdin.isatty():
            _stop("MODEL_PROVIDER_CREDENTIAL_INPUT_REQUIRES_TTY")
        console_password = os.environ.get("DIFY_SMOKE_ADMIN_PASSWORD", "")
        if not console_password or len(console_password) > 1024:
            _stop("DIFY_CONSOLE_CREDENTIAL_UNAVAILABLE")
        client = DifyAnswerRuntimeBootstrapClient(
            base_url=args.runtime_base_url,
            runtime_version=args.runtime_version,
            timeout_seconds=args.timeout_seconds,
        )
        client.login(_ADMIN_EMAIL, SecretStr(console_password))
        receipt = _execute(
            args,
            session_factory=get_session_factory(),
            secret_store=LocalEncryptedSecretStore(EnvironmentMasterKeyProvider()),
            client=client,
            api_key_reader=lambda: getpass.getpass("Provider API key: "),
        )
    except ProvisioningStop as exc:
        print(f"STOP={exc.code}", file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001 - bounded operator result only
        print("STOP=MODEL_PROVIDER_CREDENTIAL_PROVISIONING_FAILED", file=sys.stderr)
        return 2
    print(_serialize_receipt(receipt))
    return 0


if __name__ == "__main__":
    sys.exit(main())
