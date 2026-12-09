#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hmac
import json
import math
import os
import sys
import time
import uuid
from collections.abc import Callable
from typing import NoReturn

from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db import get_session_factory
from app.dify_runtime_bootstrap_adapter import (
    DifyConsoleBootstrapClient,
    DifyOwnerSetupState,
)
from app.models import (
    AnswerRuntimeBinding,
    Deployment,
    Event,
    KnowledgeRuntimeBinding,
    Tenant,
    secret_records,
)
from app.runtime_adapter import RuntimeAdapterError, RuntimeAdapterErrorCode
from app.secret_store import (
    EnvironmentMasterKeyProvider,
    LocalEncryptedSecretStore,
    SecretStore,
    SecretStoreError,
)


_SUPPORTED_RUNTIME = "DIFY"
_SUPPORTED_RUNTIME_VERSION = "1.17.0"
_ALLOWED_DEPLOYMENT_MODES = frozenset({"CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"})
_OWNER_EMAIL = "runtime-smoke@aibox.invalid"
_OWNER_DISPLAY_NAME = "AI Box Runtime Smoke"
_SERVICE_SECRET_TYPE = "DIFY_DATASET_SERVICE_TOKEN"
_DIFY_BOOTSTRAP_ADVISORY_LOCK_ID = 1_017_215_496_789_451_139
_DIFY_READINESS_TIMEOUT_SECONDS = 180.0
_DIFY_READINESS_RETRY_INTERVAL_SECONDS = 2.0


class IntegratedBootstrapStop(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _stop(code: str) -> NoReturn:
    raise IntegratedBootstrapStop(code)


def _target_matches(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    deployment_id: uuid.UUID,
    deployment_mode: str,
    environment: str,
    for_update: bool,
) -> bool:
    tenant_query = select(Tenant).where(
        Tenant.tenant_id == tenant_id,
        Tenant.status == "ACTIVE",
    )
    deployment_query = select(Deployment).where(
        Deployment.tenant_id == tenant_id,
        Deployment.deployment_id == deployment_id,
    )
    if for_update:
        tenant_query = tenant_query.with_for_update()
        deployment_query = deployment_query.with_for_update()
    tenant = db.scalar(tenant_query)
    deployment = db.scalar(deployment_query)
    return bool(
        tenant is not None
        and deployment is not None
        and deployment.deployment_mode == deployment_mode
        and deployment.environment == environment
        and deployment.lifecycle_status == "ACTIVE"
    )


def _preflight_target(db: Session, args: argparse.Namespace) -> None:
    try:
        matches = _target_matches(
            db,
            tenant_id=args.tenant_id,
            deployment_id=args.deployment_id,
            deployment_mode=args.deployment_mode,
            environment=args.environment,
            for_update=False,
        )
    except SQLAlchemyError:
        _stop("TARGET_PREFLIGHT_UNAVAILABLE")
    finally:
        db.rollback()
    if not matches:
        _stop("TARGET_IDENTITY_MISMATCH")


def _lock_target(db: Session, args: argparse.Namespace) -> None:
    try:
        matches = _target_matches(
            db,
            tenant_id=args.tenant_id,
            deployment_id=args.deployment_id,
            deployment_mode=args.deployment_mode,
            environment=args.environment,
            for_update=True,
        )
    except SQLAlchemyError:
        _stop("TARGET_PREFLIGHT_UNAVAILABLE")
    if not matches:
        _stop("TARGET_IDENTITY_MISMATCH")


def _acquire_workspace_lock(db: Session) -> None:
    try:
        db.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": _DIFY_BOOTSTRAP_ADVISORY_LOCK_ID},
        )
    except SQLAlchemyError:
        _stop("DIFY_WORKSPACE_OWNERSHIP_UNAVAILABLE")


def _assert_dify_workspace_ownership(db: Session, *, tenant_id: uuid.UUID) -> None:
    try:
        other_service_secret = db.scalar(
            select(secret_records.c.secret_id)
            .where(
                secret_records.c.tenant_id != tenant_id,
                secret_records.c.secret_type == _SERVICE_SECRET_TYPE,
                secret_records.c.status == "ACTIVE",
            )
            .limit(1)
        )
        other_knowledge_binding = db.scalar(
            select(KnowledgeRuntimeBinding.binding_id)
            .where(
                KnowledgeRuntimeBinding.tenant_id != tenant_id,
                KnowledgeRuntimeBinding.runtime_type == _SUPPORTED_RUNTIME,
                KnowledgeRuntimeBinding.status.in_(("PROVISIONING", "ACTIVE")),
            )
            .limit(1)
        )
        other_answer_binding = db.scalar(
            select(AnswerRuntimeBinding.binding_id)
            .where(
                AnswerRuntimeBinding.tenant_id != tenant_id,
                AnswerRuntimeBinding.runtime_type == _SUPPORTED_RUNTIME,
                AnswerRuntimeBinding.status.in_(("PROVISIONING", "ACTIVE")),
            )
            .limit(1)
        )
    except SQLAlchemyError:
        _stop("DIFY_WORKSPACE_OWNERSHIP_UNAVAILABLE")
    if any(
        value is not None
        for value in (
            other_service_secret,
            other_knowledge_binding,
            other_answer_binding,
        )
    ):
        _stop("DIFY_WORKSPACE_TENANT_OWNERSHIP_AMBIGUOUS")


def _active_product_secret_refs(db: Session, *, tenant_id: uuid.UUID) -> tuple[uuid.UUID, ...]:
    try:
        refs = tuple(
            db.scalars(
                select(secret_records.c.secret_id)
                .where(
                    secret_records.c.tenant_id == tenant_id,
                    secret_records.c.secret_type == _SERVICE_SECRET_TYPE,
                    secret_records.c.status == "ACTIVE",
                )
                .order_by(secret_records.c.secret_id)
            ).all()
        )
    except SQLAlchemyError:
        _stop("DIFY_SERVICE_TOKEN_PRODUCT_INVENTORY_UNAVAILABLE")
    if not all(isinstance(ref, uuid.UUID) for ref in refs):
        _stop("DIFY_SERVICE_TOKEN_PRODUCT_INVENTORY_UNAVAILABLE")
    return refs


def _reconcile_owner(
    client: DifyConsoleBootstrapClient,
    owner_password: SecretStr,
) -> str:
    try:
        state = client.owner_setup_state()
    except RuntimeAdapterError:
        _stop("DIFY_OWNER_STATE_UNAVAILABLE")

    result = "RECONCILED"
    if state is DifyOwnerSetupState.NOT_STARTED:
        try:
            client.create_owner(
                email=_OWNER_EMAIL,
                display_name=_OWNER_DISPLAY_NAME,
                password=owner_password,
            )
            result = "INITIALIZED"
        except RuntimeAdapterError as exc:
            if exc.code is not RuntimeAdapterErrorCode.AMBIGUOUS_WRITE:
                _stop("DIFY_OWNER_SETUP_FAILED")
            try:
                client.login(_OWNER_EMAIL, owner_password)
            except RuntimeAdapterError:
                _stop("DIFY_OWNER_SETUP_AMBIGUOUS")
            return "RECONCILED"
    elif state is not DifyOwnerSetupState.FINISHED:
        _stop("DIFY_OWNER_STATE_UNAVAILABLE")

    try:
        client.login(_OWNER_EMAIL, owner_password)
    except RuntimeAdapterError:
        _stop("DIFY_OWNER_LOGIN_FAILED")
    return result


def _wait_for_owner_readiness(
    client: DifyConsoleBootstrapClient,
    *,
    timeout_seconds: float,
    retry_interval_seconds: float,
    request_timeout_seconds: float,
    monotonic: Callable[[], float],
    sleeper: Callable[[float], None],
) -> None:
    if (
        not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
        or not math.isfinite(retry_interval_seconds)
        or retry_interval_seconds <= 0
        or not math.isfinite(request_timeout_seconds)
        or request_timeout_seconds <= 0
    ):
        _stop("DIFY_OWNER_READINESS_CONFIGURATION_INVALID")
    deadline = monotonic() + timeout_seconds
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            _stop("DIFY_OWNER_READINESS_TIMEOUT")
        try:
            client.owner_setup_state(
                timeout_seconds=min(request_timeout_seconds, remaining),
            )
            return
        except RuntimeAdapterError as exc:
            if exc.code is not RuntimeAdapterErrorCode.UNAVAILABLE:
                _stop("DIFY_OWNER_STATE_UNAVAILABLE")
        remaining = deadline - monotonic()
        if remaining <= 0:
            _stop("DIFY_OWNER_READINESS_TIMEOUT")
        sleeper(min(retry_interval_seconds, remaining))


def _remote_inventory(client: DifyConsoleBootstrapClient) -> tuple[SecretStr, ...]:
    try:
        inventory = client.dataset_service_token_inventory()
    except RuntimeAdapterError:
        _stop("DIFY_SERVICE_TOKEN_AMBIGUOUS")
    if len(inventory) > 1 or not all(isinstance(token, SecretStr) for token in inventory):
        _stop("DIFY_SERVICE_TOKEN_AMBIGUOUS")
    return inventory


def _mint_or_reconcile_after_ambiguous_write(
    client: DifyConsoleBootstrapClient,
) -> SecretStr:
    try:
        return client.mint_dataset_service_token()
    except RuntimeAdapterError as exc:
        if exc.code is not RuntimeAdapterErrorCode.AMBIGUOUS_WRITE:
            _stop("DIFY_SERVICE_TOKEN_MINT_FAILED")
    inventory = _remote_inventory(client)
    if len(inventory) != 1:
        _stop("DIFY_SERVICE_TOKEN_MINT_AMBIGUOUS")
    return inventory[0]


def _reconciled_event(
    *,
    args: argparse.Namespace,
    result: str,
) -> Event:
    return Event(
        event_type="runtime.dify.service_credential.reconciled",
        tenant_id=args.tenant_id,
        deployment_id=args.deployment_id,
        actor_type="SYSTEM",
        source="installer.dify",
        severity="INFO",
        sensitivity="RESTRICTED",
        resource_type="runtime",
        resource_id=_SUPPORTED_RUNTIME,
        payload={
            "runtime": _SUPPORTED_RUNTIME,
            "runtime_version": _SUPPORTED_RUNTIME_VERSION,
            "result": result,
        },
    )


def _pass_receipt(*, owner: str, service_credential: str) -> dict[str, object]:
    return {
        "format": "AI_BOX_DIFY_INTEGRATED_BOOTSTRAP_RESULT",
        "version": 1,
        "status": "PASS",
        "runtime": _SUPPORTED_RUNTIME,
        "runtime_version": _SUPPORTED_RUNTIME_VERSION,
        "owner": owner,
        "service_credential": service_credential,
    }


def _serialize_receipt(receipt: dict[str, object]) -> str:
    return json.dumps(receipt, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _execute(
    args: argparse.Namespace,
    *,
    session_factory: Callable[[], object],
    secret_store: SecretStore,
    client: DifyConsoleBootstrapClient,
    owner_password: SecretStr,
    readiness_timeout_seconds: float = _DIFY_READINESS_TIMEOUT_SECONDS,
    readiness_retry_interval_seconds: float = _DIFY_READINESS_RETRY_INTERVAL_SECONDS,
    monotonic: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    if (
        args.runtime != _SUPPORTED_RUNTIME
        or args.runtime_version != _SUPPORTED_RUNTIME_VERSION
        or args.deployment_mode not in _ALLOWED_DEPLOYMENT_MODES
        or not isinstance(owner_password, SecretStr)
        or len(owner_password.get_secret_value()) < 32
        or len(owner_password.get_secret_value()) > 1024
    ):
        _stop("RUNTIME_TARGET_UNSUPPORTED")

    with session_factory() as db:
        _preflight_target(db, args)

    _wait_for_owner_readiness(
        client,
        timeout_seconds=readiness_timeout_seconds,
        retry_interval_seconds=readiness_retry_interval_seconds,
        request_timeout_seconds=args.timeout_seconds,
        monotonic=monotonic,
        sleeper=sleeper,
    )

    with session_factory() as db:
        try:
            _acquire_workspace_lock(db)
            _lock_target(db, args)
            _assert_dify_workspace_ownership(db, tenant_id=args.tenant_id)
            owner_result = _reconcile_owner(client, owner_password)
            product_refs = _active_product_secret_refs(db, tenant_id=args.tenant_id)
            if len(product_refs) > 1:
                _stop("DIFY_SERVICE_TOKEN_AMBIGUOUS")
            remote_tokens = _remote_inventory(client)

            if not product_refs:
                token = (
                    remote_tokens[0]
                    if remote_tokens
                    else _mint_or_reconcile_after_ambiguous_write(client)
                )
                secret_store.store(
                    db,
                    args.tenant_id,
                    _SERVICE_SECRET_TYPE,
                    token.get_secret_value(),
                )
                service_result = "INITIALIZED" if not remote_tokens else "RECONCILED"
                db.add(_reconciled_event(args=args, result=service_result))
                db.commit()
            else:
                try:
                    product_token = secret_store.read(db, args.tenant_id, product_refs[0])
                except (SecretStoreError, TypeError, ValueError):
                    _stop("DIFY_SERVICE_TOKEN_PRODUCT_UNAVAILABLE")
                if not remote_tokens:
                    recovered_token = _mint_or_reconcile_after_ambiguous_write(client)
                    secret_store.replace(
                        db,
                        args.tenant_id,
                        product_refs[0],
                        recovered_token.get_secret_value(),
                    )
                    db.add(_reconciled_event(args=args, result="REMOTE_MISSING_RECOVERED"))
                    db.commit()
                elif not hmac.compare_digest(
                    product_token,
                    remote_tokens[0].get_secret_value(),
                ):
                    _stop("DIFY_SERVICE_TOKEN_DRIFT")
                service_result = "RECONCILED"
                if remote_tokens:
                    db.rollback()
        except IntegratedBootstrapStop:
            db.rollback()
            raise
        except (SQLAlchemyError, SecretStoreError, RuntimeAdapterError, TypeError, ValueError):
            db.rollback()
            _stop("DIFY_SERVICE_TOKEN_RECONCILIATION_FAILED")
        except Exception:  # noqa: BLE001 - never disclose secret-bearing dependency errors
            db.rollback()
            _stop("DIFY_SERVICE_TOKEN_RECONCILIATION_FAILED")

    return _pass_receipt(owner=owner_result, service_credential=service_result)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant-id", type=uuid.UUID, required=True)
    parser.add_argument("--deployment-id", type=uuid.UUID, required=True)
    parser.add_argument(
        "--deployment-mode",
        choices=sorted(_ALLOWED_DEPLOYMENT_MODES),
        required=True,
    )
    parser.add_argument("--environment", required=True)
    parser.add_argument("--runtime", choices=[_SUPPORTED_RUNTIME], required=True)
    parser.add_argument("--runtime-version", choices=[_SUPPORTED_RUNTIME_VERSION], required=True)
    parser.add_argument("--runtime-base-url", required=True)
    parser.add_argument("--timeout-seconds", type=float, default=20)
    return parser


def main() -> int:
    args = _parser().parse_args()
    raw_password = os.environ.get("DIFY_SMOKE_ADMIN_PASSWORD", "")
    if len(raw_password) < 32 or len(raw_password) > 1024:
        print("STOP=DIFY_CONSOLE_CREDENTIAL_UNAVAILABLE", file=sys.stderr)
        return 2
    client = DifyConsoleBootstrapClient(
        base_url=args.runtime_base_url,
        runtime_version=args.runtime_version,
        timeout_seconds=args.timeout_seconds,
    )
    try:
        receipt = _execute(
            args,
            session_factory=get_session_factory(),
            secret_store=LocalEncryptedSecretStore(EnvironmentMasterKeyProvider()),
            client=client,
            owner_password=SecretStr(raw_password),
        )
    except IntegratedBootstrapStop as exc:
        print(f"STOP={exc.code}", file=sys.stderr)
        return 2
    print(_serialize_receipt(receipt))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
