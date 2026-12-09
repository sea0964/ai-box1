#!/usr/bin/env python3
"""Replay one restored active Upload into a replacement Dify binding.

Run only against an isolated Product restore after the existing binding
replacement operator has activated a fresh Dify dataset.  This reuses the
profile migration's whole-KB Original/evidence checks and ingestion replay;
it does not claim Web, ACL or customer acceptance.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
import sys
from typing import Iterable

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import get_runtime_ingestion_worker_settings


_spec = importlib.util.spec_from_file_location(
    "_restored_upload_migration",
    Path(__file__).with_name("migrate-dify-knowledge-runtime-profile.py"),
)
assert _spec is not None and _spec.loader is not None
migration = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = migration
_spec.loader.exec_module(migration)
base = migration.base


class ReplayStop(RuntimeError):
    """Stable non-secret operator stop code."""


def require_binding_pair(rows: Iterable[object], args: argparse.Namespace) -> object:
    bindings = tuple(rows)
    if len(bindings) != 2:
        raise ReplayStop("BINDING_PAIR_MISMATCH")
    old = tuple(row for row in bindings if row.binding_id == args.expected_active_binding_id)
    new = tuple(row for row in bindings if row.binding_id == args.replacement_binding_id)
    if len(old) != 1 or len(new) != 1 or old[0] is new[0]:
        raise ReplayStop("BINDING_PAIR_MISMATCH")
    if (
        old[0].status != "RETIRED"
        or old[0].runtime_generation_id != args.expected_active_generation_id
        or old[0].runtime_dataset_id != args.expected_active_dataset_id
        or old[0].credential_ref != args.expected_active_credential_ref
        or new[0].status != "ACTIVE"
        or new[0].runtime_generation_id != args.replacement_generation_id
        or new[0].runtime_dataset_id != args.replacement_dataset_id
        or new[0].credential_ref != args.replacement_credential_ref
    ):
        raise ReplayStop("BINDING_PAIR_MISMATCH")
    return new[0]


def parser() -> argparse.ArgumentParser:
    result = base._parser()
    result.description = __doc__
    result.add_argument("--replacement-binding-id", required=True, type=base._uuid)
    result.add_argument("--replacement-generation-id", required=True, type=base._identifier)
    result.add_argument("--replacement-dataset-id", required=True, type=base._identifier)
    result.add_argument("--replacement-credential-ref", required=True, type=base._uuid)
    result.add_argument("--upload-only-count", required=True, type=int)
    result.set_defaults(source_id=None, nas_source_id=None,
                        nas_operation_id=None, drive_operation_id=None)
    return result


def replay(args: argparse.Namespace) -> dict[str, object]:
    migration._validate_scope_mode(args)
    if args.upload_only_count != 1:
        raise ReplayStop("UPLOAD_COUNT_UNSUPPORTED")
    if (
        args.runtime != base._RUNTIME
        or args.runtime_version != base._RUNTIME_VERSION
        or args.runtime_base_url != base._RUNTIME_BASE_URL
        or args.deployment_mode != base._DEPLOYMENT_MODE
        or args.environment != base._ENVIRONMENT
    ):
        raise ReplayStop("RUNTIME_TARGET_UNSUPPORTED")
    settings = get_runtime_ingestion_worker_settings()
    engine = create_engine(settings.database_url, pool_pre_ping=True, future=True)
    session_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    try:
        with session_factory() as db:
            base._preflight_target(db, args)
            require_binding_pair(base._load_bindings(db, args), args)
        manifest = migration._whole_kb_preflight(session_factory, args)
        if len(manifest) != 1 or manifest[0].source_id is not None:
            raise ReplayStop("UPLOAD_SCOPE_MISMATCH")
        with session_factory() as db:
            base._preflight_target(db, args)
            require_binding_pair(base._load_bindings(db, args), args)
            preserved = migration._preservation_snapshot(db, args)
        migration._replay_whole_kb(
            args, session_factory, manifest, preserved,
            args.replacement_binding_id, args.replacement_generation_id,
            args.replacement_dataset_id,
        )
        with session_factory() as db:
            require_binding_pair(base._load_bindings(db, args), args)
        return {
            "status": "UPLOAD_REPLAY_COMPLETE_PENDING_ACL_PROBE",
            "plan_item": "V1-INTEGRATED-DELIVERY",
            "knowledge_base_id": str(args.knowledge_base_id),
            "document_version_id": str(manifest[0].version_id),
            "replacement_binding_id": str(args.replacement_binding_id),
            "runtime_generation_id": args.replacement_generation_id,
            "runtime_dataset_id": args.replacement_dataset_id,
            "replay_count": 2,
        }
    finally:
        engine.dispose()


def main() -> int:
    try:
        result = replay(parser().parse_args())
    except (ReplayStop, base.RebuildStop) as exc:
        result = {"status": "FAILED", "error": str(exc)}
    except Exception:
        result = {"status": "FAILED", "error": "UPLOAD_REPLAY_FAILED"}
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0 if result["status"] == "UPLOAD_REPLAY_COMPLETE_PENDING_ACL_PROBE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
