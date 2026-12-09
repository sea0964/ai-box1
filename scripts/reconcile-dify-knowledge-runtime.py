#!/usr/bin/env python3
"""Reconcile one AI Box-owned Knowledge Runtime binding against Dify."""

from __future__ import annotations

import argparse
import json
import uuid
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from typing import NoReturn

from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db import get_session_factory
from app.dify_runtime_adapter import UrllibJsonTransport
from app.dify_runtime_bootstrap_adapter import DifyRuntimeBootstrapAdapter
from app.models import (
    AnswerRuntimeBinding,
    Deployment,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    Tenant,
    secret_records,
)
from app.runtime_adapter import RuntimeAdapterError
from app.runtime_binding import RuntimeBindingError, RuntimeBindingService
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore, SecretStore


_SUPPORTED_RUNTIME = "DIFY"
_SUPPORTED_RUNTIME_VERSION = "1.17.0"
_SUPPORTED_RUNTIME_BASE_URL = "http://api:5001"
_ALLOWED_DEPLOYMENT_MODES = frozenset({"CUSTOMER_OWNED_CLOUD_PRIVATE", "ON_SITE"})
_SERVICE_SECRET_TYPE = "DIFY_DATASET_SERVICE_TOKEN"
_DIFY_BOOTSTRAP_ADVISORY_LOCK_ID = 1_017_215_496_789_451_139


class KnowledgeRuntimeReconcileStop(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class CandidateIdentity:
    __slots__ = (
        "binding_id",
        "runtime_generation_id",
        "runtime_dataset_id",
        "credential_ref",
    )

    def __init__(
        self,
        *,
        binding_id: uuid.UUID,
        runtime_generation_id: str,
        runtime_dataset_id: str | None,
        credential_ref: uuid.UUID,
    ) -> None:
        self.binding_id = binding_id
        self.runtime_generation_id = runtime_generation_id
        self.runtime_dataset_id = runtime_dataset_id
        self.credential_ref = credential_ref


def _candidate_identity(binding: object) -> CandidateIdentity:
    binding_id = getattr(binding, "binding_id", None)
    generation = getattr(binding, "runtime_generation_id", None)
    credential_ref = getattr(binding, "credential_ref", None)
    if (
        not isinstance(binding_id, uuid.UUID)
        or not isinstance(generation, str)
        or not generation.strip()
        or not isinstance(credential_ref, uuid.UUID)
    ):
        _stop("KNOWLEDGE_RUNTIME_BINDING_AMBIGUOUS")
    return CandidateIdentity(
        binding_id=binding_id,
        runtime_generation_id=generation,
        runtime_dataset_id=getattr(binding, "runtime_dataset_id", None),
        credential_ref=credential_ref,
    )


def _stop(code: str) -> NoReturn:
    raise KnowledgeRuntimeReconcileStop(code)


def _uuid(value: str) -> uuid.UUID:
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, ValueError):
        raise argparse.ArgumentTypeError("value must be a canonical UUID") from None
    if str(parsed) != value:
        raise argparse.ArgumentTypeError("value must be a canonical UUID")
    return parsed


def _identifier(value: str) -> str:
    normalized = value.strip()
    if not normalized or len(normalized) > 255 or "\n" in normalized or "\r" in normalized:
        raise argparse.ArgumentTypeError("value must be a bounded identifier")
    return normalized


def _pass_receipt(*, mode: str) -> dict[str, object]:
    if mode not in {"CREATED", "RESUMED", "VALIDATED"}:
        _stop("KNOWLEDGE_RUNTIME_RECEIPT_INVALID")
    return {
        "format": "AI_BOX_DIFY_KNOWLEDGE_RUNTIME_RECONCILE_RESULT",
        "version": 1,
        "status": "PASS",
        "runtime": _SUPPORTED_RUNTIME,
        "runtime_version": _SUPPORTED_RUNTIME_VERSION,
        "mode": mode,
        "binding": "ACTIVE",
    }


def _serialize_receipt(receipt: dict[str, object]) -> str:
    return json.dumps(receipt, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _target_matches(db: Session, args: argparse.Namespace, *, for_update: bool) -> bool:
    tenant_query = select(Tenant).where(
        Tenant.tenant_id == args.tenant_id,
        Tenant.status == "ACTIVE",
    )
    deployment_query = select(Deployment).where(
        Deployment.tenant_id == args.tenant_id,
        Deployment.deployment_id == args.deployment_id,
    )
    knowledge_base_query = select(KnowledgeBase).where(
        KnowledgeBase.tenant_id == args.tenant_id,
        KnowledgeBase.knowledge_base_id == args.knowledge_base_id,
    )
    if for_update:
        tenant_query = tenant_query.with_for_update()
        deployment_query = deployment_query.with_for_update()
        knowledge_base_query = knowledge_base_query.with_for_update()
    tenant = db.scalar(tenant_query)
    deployment = db.scalar(deployment_query)
    knowledge_base = db.scalar(knowledge_base_query)
    return bool(
        tenant is not None
        and deployment is not None
        and deployment.deployment_mode == args.deployment_mode
        and deployment.environment == args.environment
        and deployment.lifecycle_status == "ACTIVE"
        and knowledge_base is not None
        and knowledge_base.status == "ACTIVE"
    )


def _preflight_target(db: Session, args: argparse.Namespace) -> None:
    try:
        matches = _target_matches(db, args, for_update=False)
    except SQLAlchemyError:
        _stop("TARGET_PREFLIGHT_UNAVAILABLE")
    finally:
        db.rollback()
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


def _lock_target(db: Session, args: argparse.Namespace) -> None:
    try:
        matches = _target_matches(db, args, for_update=True)
    except SQLAlchemyError:
        _stop("TARGET_PREFLIGHT_UNAVAILABLE")
    if not matches:
        _stop("TARGET_IDENTITY_MISMATCH")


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
        item is not None
        for item in (other_service_secret, other_knowledge_binding, other_answer_binding)
    ):
        _stop("DIFY_WORKSPACE_TENANT_OWNERSHIP_AMBIGUOUS")


def _active_service_credential_ref(db: Session, *, tenant_id: uuid.UUID) -> uuid.UUID:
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
        _stop("DIFY_DATASET_SERVICE_CREDENTIAL_UNAVAILABLE")
    if len(refs) == 0:
        _stop("DIFY_DATASET_SERVICE_CREDENTIAL_UNAVAILABLE")
    if len(refs) > 1 or not isinstance(refs[0], uuid.UUID):
        _stop("DIFY_DATASET_SERVICE_CREDENTIAL_AMBIGUOUS")
    return refs[0]


def _load_bindings(
    db: Session,
    args: argparse.Namespace,
    *,
    for_update: bool = True,
) -> tuple[KnowledgeRuntimeBinding, ...]:
    query = (
        select(KnowledgeRuntimeBinding)
        .where(
            KnowledgeRuntimeBinding.tenant_id == args.tenant_id,
            KnowledgeRuntimeBinding.knowledge_base_id == args.knowledge_base_id,
            KnowledgeRuntimeBinding.runtime_type == _SUPPORTED_RUNTIME,
        )
        .order_by(KnowledgeRuntimeBinding.created_at, KnowledgeRuntimeBinding.binding_id)
    )
    if for_update:
        query = query.with_for_update()
    try:
        return tuple(db.scalars(query).all())
    except SQLAlchemyError:
        _stop("KNOWLEDGE_RUNTIME_BINDING_UNAVAILABLE")


def _binding_plan(
    bindings: Iterable[object],
    credential_ref: uuid.UUID,
) -> tuple[str, object | None]:
    rows = tuple(bindings)
    active = tuple(row for row in rows if getattr(row, "status", None) == "ACTIVE")
    provisioning = tuple(
        row for row in rows if getattr(row, "status", None) == "PROVISIONING"
    )
    if not active and not provisioning:
        return "START", None
    if len(active) == 0 and len(provisioning) == 1:
        candidate = provisioning[0]
        valid = (
            getattr(candidate, "credential_ref", None) == credential_ref
            and isinstance(getattr(candidate, "runtime_generation_id", None), str)
            and bool(getattr(candidate, "runtime_generation_id", "").strip())
            and getattr(candidate, "runtime_dataset_id", None) is None
            and getattr(candidate, "last_validated_at", None) is None
            and getattr(candidate, "last_error", None) is None
        )
        if valid:
            return "RESUME", candidate
    if len(active) == 1 and len(provisioning) == 0:
        candidate = active[0]
        valid = (
            getattr(candidate, "credential_ref", None) == credential_ref
            and isinstance(getattr(candidate, "runtime_generation_id", None), str)
            and bool(getattr(candidate, "runtime_generation_id", "").strip())
            and isinstance(getattr(candidate, "runtime_dataset_id", None), str)
            and bool(getattr(candidate, "runtime_dataset_id", "").strip())
            and getattr(candidate, "last_validated_at", None) is not None
            and getattr(candidate, "last_error", None) is None
        )
        if valid:
            return "VALIDATE", candidate
    _stop("KNOWLEDGE_RUNTIME_BINDING_AMBIGUOUS")


def _read_service_token(
    db: Session,
    *,
    secret_store: SecretStore,
    tenant_id: uuid.UUID,
    credential_ref: uuid.UUID,
) -> str:
    try:
        raw = secret_store.read(db, tenant_id, credential_ref)
    except Exception:
        _stop("DIFY_DATASET_SERVICE_CREDENTIAL_UNAVAILABLE")
    if (
        not isinstance(raw, str)
        or not raw.strip()
        or len(raw.strip()) > 4096
        or any(ord(character) < 32 or ord(character) == 127 for character in raw.strip())
    ):
        _stop("DIFY_DATASET_SERVICE_CREDENTIAL_UNAVAILABLE")
    return raw.strip()


def _same_binding(row: object, candidate: object, *, dataset_id: str | None = None) -> bool:
    return bool(
        getattr(row, "binding_id", None) == getattr(candidate, "binding_id", None)
        and getattr(row, "runtime_generation_id", None)
        == getattr(candidate, "runtime_generation_id", None)
        and getattr(row, "credential_ref", None) == getattr(candidate, "credential_ref", None)
        and (dataset_id is None or getattr(row, "runtime_dataset_id", None) == dataset_id)
    )


def _adapter_factory(args: argparse.Namespace) -> Callable[[str], DifyRuntimeBootstrapAdapter]:
    def build(token: str) -> DifyRuntimeBootstrapAdapter:
        return DifyRuntimeBootstrapAdapter(
            UrllibJsonTransport(
                base_url=args.runtime_base_url,
                api_token=SecretStr(token),
                timeout_seconds=args.timeout_seconds,
            ),
            profile="multilingual-v1",
        )

    return build


def _execute(
    args: argparse.Namespace,
    *,
    session_factory: Callable[[], object],
    secret_store: SecretStore,
    adapter_factory: Callable[[str], DifyRuntimeBootstrapAdapter],
) -> dict[str, object]:
    if (
        args.runtime != _SUPPORTED_RUNTIME
        or args.runtime_version != _SUPPORTED_RUNTIME_VERSION
        or args.runtime_base_url != _SUPPORTED_RUNTIME_BASE_URL
        or args.deployment_mode not in _ALLOWED_DEPLOYMENT_MODES
    ):
        _stop("RUNTIME_TARGET_UNSUPPORTED")

    with session_factory() as db:
        _preflight_target(db, args)
        _assert_dify_workspace_ownership(db, tenant_id=args.tenant_id)
        preflight_credential_ref = _active_service_credential_ref(db, tenant_id=args.tenant_id)
        preflight_token = _read_service_token(
            db, secret_store=secret_store, tenant_id=args.tenant_id,
            credential_ref=preflight_credential_ref,
        )
        db.rollback()
    try:
        adapter_factory(preflight_token).validate_embedding_capability()
    except RuntimeAdapterError:
        _stop("KNOWLEDGE_RUNTIME_EMBEDDING_UNAVAILABLE")

    candidate: object | None
    with session_factory() as db:
        try:
            _acquire_workspace_lock(db)
            _lock_target(db, args)
            _assert_dify_workspace_ownership(db, tenant_id=args.tenant_id)
            credential_ref = _active_service_credential_ref(db, tenant_id=args.tenant_id)
            if credential_ref != preflight_credential_ref:
                _stop("KNOWLEDGE_RUNTIME_BINDING_DRIFT")
            mode, candidate = _binding_plan(_load_bindings(db, args), credential_ref)
            if mode == "START":
                candidate = RuntimeBindingService.begin(
                    db,
                    tenant_id=args.tenant_id,
                    knowledge_base_id=args.knowledge_base_id,
                    runtime_type=_SUPPORTED_RUNTIME,
                    credential_ref=credential_ref,
                )
                candidate_identity = _candidate_identity(candidate)
                db.commit()
            else:
                assert candidate is not None
                candidate_identity = _candidate_identity(candidate)
                db.rollback()
        except KnowledgeRuntimeReconcileStop:
            raise
        except (RuntimeBindingError, SQLAlchemyError):
            _stop("KNOWLEDGE_RUNTIME_BEGIN_FAILED")

    candidate = candidate_identity
    with session_factory() as db:
        current_credential_ref = _active_service_credential_ref(
            db,
            tenant_id=args.tenant_id,
        )
        if current_credential_ref != credential_ref:
            _stop("KNOWLEDGE_RUNTIME_BINDING_DRIFT")
        token = _read_service_token(
            db,
            secret_store=secret_store,
            tenant_id=args.tenant_id,
            credential_ref=credential_ref,
        )
        db.rollback()
    adapter = adapter_factory(token)

    if mode == "VALIDATE":
        try:
            adapter.validate_existing_provisioned_dataset(
                knowledge_base_id=args.knowledge_base_id,
                runtime_generation_id=candidate.runtime_generation_id,
                runtime_dataset_id=candidate.runtime_dataset_id,
            )
        except RuntimeAdapterError:
            _stop("KNOWLEDGE_RUNTIME_RECONCILIATION_INCOMPLETE")
        with session_factory() as db:
            _acquire_workspace_lock(db)
            _lock_target(db, args)
            _assert_dify_workspace_ownership(db, tenant_id=args.tenant_id)
            current_credential_ref = _active_service_credential_ref(
                db,
                tenant_id=args.tenant_id,
            )
            if current_credential_ref != credential_ref:
                _stop("KNOWLEDGE_RUNTIME_BINDING_DRIFT")
            current_mode, current = _binding_plan(
                _load_bindings(db, args),
                credential_ref,
            )
            if (
                current_mode != "VALIDATE"
                or not _same_binding(
                    current,
                    candidate,
                    dataset_id=candidate.runtime_dataset_id,
                )
            ):
                _stop("KNOWLEDGE_RUNTIME_BINDING_DRIFT")
            db.rollback()
        return _pass_receipt(mode="VALIDATED")

    try:
        provisioned = adapter.provision_dataset(
            knowledge_base_id=args.knowledge_base_id,
            runtime_generation_id=candidate.runtime_generation_id,
        )
    except RuntimeAdapterError:
        _stop("KNOWLEDGE_RUNTIME_RECONCILIATION_INCOMPLETE")

    try:
        with session_factory() as db:
            _acquire_workspace_lock(db)
            _lock_target(db, args)
            _assert_dify_workspace_ownership(db, tenant_id=args.tenant_id)
            current_credential_ref = _active_service_credential_ref(
                db,
                tenant_id=args.tenant_id,
            )
            if current_credential_ref != credential_ref:
                _stop("KNOWLEDGE_RUNTIME_BINDING_DRIFT")
            current_mode, current = _binding_plan(
                _load_bindings(db, args),
                credential_ref,
            )
            if current_mode == "VALIDATE":
                if not _same_binding(
                    current,
                    candidate,
                    dataset_id=provisioned.runtime_dataset_id,
                ):
                    _stop("KNOWLEDGE_RUNTIME_BINDING_DRIFT")
                db.rollback()
            elif current_mode == "RESUME" and _same_binding(current, candidate):
                RuntimeBindingService.activate(
                    db,
                    tenant_id=args.tenant_id,
                    binding_id=candidate.binding_id,
                    runtime_dataset_id=provisioned.runtime_dataset_id,
                    credential_ref=credential_ref,
                    validated_at=datetime.now(timezone.utc),
                )
                db.commit()
            else:
                _stop("KNOWLEDGE_RUNTIME_BINDING_DRIFT")
    except KnowledgeRuntimeReconcileStop:
        raise
    except Exception:
        with session_factory() as db:
            matches = tuple(
                db.scalars(
                    select(KnowledgeRuntimeBinding).where(
                        KnowledgeRuntimeBinding.tenant_id == args.tenant_id,
                        KnowledgeRuntimeBinding.binding_id == candidate.binding_id,
                    )
                ).all()
            )
            if len(matches) != 1:
                _stop("KNOWLEDGE_RUNTIME_BINDING_DRIFT")
            readback = matches[0]
            if (
                readback.status == "ACTIVE"
                and _same_binding(
                    readback,
                    candidate,
                    dataset_id=provisioned.runtime_dataset_id,
                )
            ):
                try:
                    adapter.validate_existing_provisioned_dataset(
                        knowledge_base_id=args.knowledge_base_id,
                        runtime_generation_id=candidate.runtime_generation_id,
                        runtime_dataset_id=provisioned.runtime_dataset_id,
                    )
                except RuntimeAdapterError:
                    _stop("KNOWLEDGE_RUNTIME_ACTIVATION_UNCONFIRMED")
            elif readback.status == "PROVISIONING" and _same_binding(readback, candidate):
                _stop("KNOWLEDGE_RUNTIME_ACTIVATION_UNCONFIRMED")
            else:
                _stop("KNOWLEDGE_RUNTIME_BINDING_DRIFT")

    return _pass_receipt(mode="CREATED" if mode == "START" else "RESUMED")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tenant-id", required=True, type=_uuid)
    parser.add_argument("--deployment-id", required=True, type=_uuid)
    parser.add_argument("--knowledge-base-id", required=True, type=_uuid)
    parser.add_argument("--runtime", default=_SUPPORTED_RUNTIME, choices=(_SUPPORTED_RUNTIME,))
    parser.add_argument("--runtime-version", default=_SUPPORTED_RUNTIME_VERSION)
    parser.add_argument(
        "--runtime-base-url",
        default=_SUPPORTED_RUNTIME_BASE_URL,
        choices=(_SUPPORTED_RUNTIME_BASE_URL,),
    )
    parser.add_argument(
        "--deployment-mode",
        required=True,
        choices=tuple(sorted(_ALLOWED_DEPLOYMENT_MODES)),
    )
    parser.add_argument("--environment", required=True, type=_identifier)
    parser.add_argument("--timeout-seconds", type=float, default=20.0)
    return parser


def main() -> int:
    try:
        args = _parser().parse_args()
        receipt = _execute(
            args,
            session_factory=get_session_factory(),
            secret_store=LocalEncryptedSecretStore(EnvironmentMasterKeyProvider()),
            adapter_factory=_adapter_factory(args),
        )
    except KnowledgeRuntimeReconcileStop as exc:
        print(f"STOP={exc.code}")
        return 1
    except Exception:
        print("STOP=KNOWLEDGE_RUNTIME_RECONCILIATION_UNEXPECTED")
        return 1
    print(_serialize_receipt(receipt))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
