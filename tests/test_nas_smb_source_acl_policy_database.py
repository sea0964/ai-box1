"""Bounded NAS policy authority: real PostgreSQL schema contract.

Run only against the explicitly selected disposable integration database.
"""

from __future__ import annotations

import os
import importlib.util
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

if os.getenv("RUN_DATABASE_INTEGRATION") != "1":
    pytest.skip("explicit disposable PostgreSQL required", allow_module_level=True)

ENGINE = create_engine(
    URL.create(
        "postgresql+psycopg",
        username=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        host=os.environ["POSTGRES_HOST"],
        port=int(os.environ["POSTGRES_PORT"]),
        database=os.environ["POSTGRES_DB"],
    )
)

from app.external_source_document_service import ExternalSourceDocumentService
from app.models import (
    Base,
    Event,
    KnowledgeAclEntry,
    KnowledgeSourceAclGrantProvenance,
    KnowledgeSourceAclPolicy,
    Tenant,
    TenantMembership,
    User,
)
from app.auth import ExternalIdentity
from app.context_services import AIBoxIdentityContext
from test_external_source_document_service_database import _object, _seed


@pytest.fixture(autouse=True)
def clean_database():
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with ENGINE.begin() as connection:
        connection.execute(text("TRUNCATE TABLE tenants CASCADE"))


def _policy(db, context, *, version=1, status="DRAFT"):
    policy_id = uuid4()
    db.execute(
        text("""
        INSERT INTO knowledge_source_acl_policies
        (policy_id,tenant_id,source_id,policy_version,status,legacy_resolution,
         created_by_membership_id,created_at,updated_at)
        VALUES (:id,:tenant,:source,:version,:status,'NONE',:actor,now(),now())
    """),
        dict(
            id=policy_id,
            tenant=context.tenant_id,
            source=context.source_id,
            version=version,
            status=status,
            actor=context.actor_membership_id,
        ),
    )
    return policy_id


@pytest.mark.parametrize("changed", ["policy", "subject", "provenance", "grant"])
def test_runtime_rebuild_snapshot_detects_nas_authority_changes(changed):
    from test_dify_knowledge_runtime_rebuild_operator import _load_script
    from app.models import KnowledgeSourceAclPolicySubject, utcnow

    operator = _load_script()
    with Session(ENGINE, expire_on_commit=False) as db:
        source = _seed(db)
        admin = _admin_context(db, source)
        ExternalSourceDocumentService.prepare_version(
            db, context=source, source_object=_object("a" * 64)
        )
        service = _service()
        service.save_draft(
            db,
            context=admin,
            expected_version=0,
            subjects=(("MEMBERSHIP", source.actor_membership_id),),
        )
        service.activate(
            db,
            context=admin,
            expected_version=1,
            legacy_resolution="SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS",
        )
        before = operator._product_snapshot(
            db, tenant_id=source.tenant_id, knowledge_base_id=source.knowledge_base_id
        )
        operator._require_product_snapshot_unchanged(
            before,
            operator._product_snapshot(
                db,
                tenant_id=source.tenant_id,
                knowledge_base_id=source.knowledge_base_id,
            ),
        )
        if changed == "policy":
            db.scalar(select(KnowledgeSourceAclPolicy)).legacy_resolution = "NONE"
        elif changed == "subject":
            db.delete(db.scalar(select(KnowledgeSourceAclPolicySubject)))
        elif changed == "provenance":
            db.scalar(
                select(KnowledgeSourceAclGrantProvenance).where(
                    KnowledgeSourceAclGrantProvenance.kind == "SOURCE_POLICY_MANAGED"
                )
            ).kind = "LEGACY_SUPERSEDED"
        else:
            grant = db.scalar(
                select(KnowledgeAclEntry).where(KnowledgeAclEntry.status == "ACTIVE")
            )
            grant.status, grant.revoked_at = "REVOKED", utcnow()
        db.flush()
        after = operator._product_snapshot(
            db, tenant_id=source.tenant_id, knowledge_base_id=source.knowledge_base_id
        )
        with pytest.raises(operator.RebuildStop, match="PRODUCT_STATE_CHANGED"):
            operator._require_product_snapshot_unchanged(before, after)


def test_product_metadata_matches_migrated_authority_tables():
    inspector = inspect(ENGINE)
    for name in (
        "knowledge_source_acl_policies",
        "knowledge_source_acl_policy_subjects",
        "knowledge_source_acl_grant_provenance",
    ):
        assert name in Base.metadata.tables, (
            "Product models must own migrated NAS authority"
        )
        table = Base.metadata.tables[name]
        assert set(table.columns.keys()) == {
            c["name"] for c in inspector.get_columns(name)
        }
        actual = {
            (
                tuple(fk["constrained_columns"]),
                fk["referred_table"],
                tuple(fk["referred_columns"]),
            )
            for fk in inspector.get_foreign_keys(name)
        }
        expected = {
            (
                tuple(fk.column_keys),
                next(iter(fk.elements)).column.table.name,
                tuple(element.column.name for element in fk.elements),
            )
            for fk in table.foreign_key_constraints
        }
        assert actual == expected


def test_policy_provenance_exact_tenant_source_document_relations() -> None:
    inspector = inspect(ENGINE)
    tables = set(inspector.get_table_names())
    expected = {
        "knowledge_source_acl_policies",
        "knowledge_source_acl_policy_subjects",
        "knowledge_source_acl_grant_provenance",
    }
    assert expected <= tables, "NAS policy authoritative tables are missing"
    relations = {
        (
            tuple(fk["constrained_columns"]),
            fk["referred_table"],
            tuple(fk["referred_columns"]),
        )
        for fk in inspector.get_foreign_keys("knowledge_source_acl_grant_provenance")
    }
    assert (
        ("tenant_id", "source_id", "policy_id"),
        "knowledge_source_acl_policies",
        ("tenant_id", "source_id", "policy_id"),
    ) in relations
    assert (
        ("tenant_id", "source_id", "document_id"),
        "documents",
        ("tenant_id", "source_id", "document_id"),
    ) in relations
    assert (
        ("tenant_id", "acl_entry_id", "document_id"),
        "knowledge_acl_entries",
        ("tenant_id", "acl_entry_id", "document_id"),
    ) in relations
    unique_columns = {
        tuple(item["column_names"])
        for item in inspector.get_unique_constraints(
            "knowledge_source_acl_grant_provenance"
        )
    }
    assert ("tenant_id", "acl_entry_id") in unique_columns


@pytest.mark.parametrize("status", ["DRAFT", "ACTIVE", "REVOKED"])
def test_at_most_one_draft_or_effective_policy(status):
    with Session(ENGINE) as db:
        context = _seed(db)
        _policy(db, context, status=status)
        db.commit()
        with pytest.raises(IntegrityError) as failure:
            _policy(
                db,
                context,
                version=2,
                status="ACTIVE" if status == "REVOKED" else status,
            )
        assert failure.value.orig.sqlstate == "23505"
        db.rollback()


def test_subject_membership_cross_tenant_rejected_by_database():
    with Session(ENGINE) as db:
        context = _seed(db)
        policy_id = _policy(db, context)
        other_tenant = Tenant(name="other", status="ACTIVE")
        user = User(primary_display_name="other", status="ACTIVE")
        db.add_all([other_tenant, user])
        db.flush()
        member = TenantMembership(
            tenant_id=other_tenant.tenant_id,
            user_id=user.user_id,
            membership_status="ACTIVE",
        )
        db.add(member)
        db.flush()
        db.commit()
        with pytest.raises(IntegrityError) as failure:
            db.execute(
                text("""
                INSERT INTO knowledge_source_acl_policy_subjects
                (subject_id,tenant_id,policy_id,subject_type,membership_id)
                VALUES (:id,:tenant,:policy,'MEMBERSHIP',:member)
            """),
                dict(
                    id=uuid4(),
                    tenant=context.tenant_id,
                    policy=policy_id,
                    member=member.membership_id,
                ),
            )
        assert failure.value.orig.sqlstate == "23503"
        db.rollback()


def test_provenance_cannot_attach_another_documents_acl():
    with Session(ENGINE) as db:
        context = _seed(db)
        first, _ = ExternalSourceDocumentService.prepare_version(
            db, context=context, source_object=_object("a" * 64)
        )
        second, _ = ExternalSourceDocumentService.prepare_version(
            db,
            context=context,
            source_object=replace(
                _object("b" * 64), source_item_id="other.pdf", source_path="/other.pdf"
            ),
        )
        acl = db.scalar(
            select(KnowledgeAclEntry).where(
                KnowledgeAclEntry.document_id == first.document_id
            )
        )
        policy_id = _policy(db, context)
        acl_id = acl.acl_entry_id
        document_id = second.document_id
        db.commit()
        with pytest.raises(IntegrityError) as failure:
            db.execute(
                text("""
                INSERT INTO knowledge_source_acl_grant_provenance
                (provenance_id,tenant_id,source_id,policy_id,document_id,acl_entry_id,kind,created_at)
                VALUES (:id,:tenant,:source,:policy,:document,:acl,'SOURCE_POLICY_MANAGED',now())
            """),
                dict(
                    id=uuid4(),
                    tenant=context.tenant_id,
                    source=context.source_id,
                    policy=policy_id,
                    document=document_id,
                    acl=acl_id,
                ),
            )
        assert failure.value.orig.sqlstate == "23503"
        db.rollback()


FRESH_AUTH_TIME = int(__import__("time").time()) + 3600


def _admin_context(db, source_context, *, roles=None):
    member = db.get(TenantMembership, source_context.actor_membership_id)
    return AIBoxIdentityContext(
        external_identity=ExternalIdentity(
            provider="KEYCLOAK",
            issuer="https://identity.example.test/realms/aibox",
            subject=str(member.user_id),
            username="test-admin",
            email=None,
            assurance="STANDARD",
            # Fresh authentication after any draft created during the test (PM79 activation gate).
            auth_time=FRESH_AUTH_TIME,
            issued_at=FRESH_AUTH_TIME,
        ),
        user=db.get(User, member.user_id),
        membership=member,
        tenant=db.get(Tenant, source_context.tenant_id),
        roles=["TENANT_ADMIN"] if roles is None else roles,
    )


def _service():
    assert (
        importlib.util.find_spec("app.nas_smb_source_acl_policy_service") is not None
    ), "NAS policy service missing"
    from app.nas_smb_source_acl_policy_service import NasSmbSourceAclPolicyService

    return NasSmbSourceAclPolicyService()


@pytest.mark.parametrize("case", ["stale", "fresh", "wrong_version"])
def test_pm79_endpoint_real_pg_atomic_draft_gate(case):
    from datetime import datetime, timezone
    from fastapi import HTTPException
    from app.main import activate_nas_smb_acl_policy
    from app.schemas import NasSmbAclActivateRequest

    def proof(context, value):
        return replace(context, external_identity=replace(
            context.external_identity, auth_time=value, issued_at=value + 10,
        ))

    def snapshot(db, model):
        return sorted(tuple(row) for row in db.execute(select(model.__table__)).all())

    with Session(ENGINE, expire_on_commit=False) as db:
        source = _seed(db)
        admin = _admin_context(db, source)
        ExternalSourceDocumentService.prepare_version(
            db, context=source, source_object=_object("a" * 64)
        )
        service = _service()
        service.save_draft(db, context=admin, expected_version=0,
                           subjects=(("MEMBERSHIP", source.actor_membership_id),))
        first = db.scalar(select(KnowledgeSourceAclPolicy).where(KnowledgeSourceAclPolicy.status == "DRAFT"))
        first.created_at = first.updated_at = datetime.fromtimestamp(1760000000.5, timezone.utc)
        db.commit()
        service.activate(db, context=proof(admin, 1760000001), expected_version=1,
                         legacy_resolution="SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS")
        service.save_draft(db, context=admin, expected_version=1,
                           subjects=(("MEMBERSHIP", source.actor_membership_id),))
        draft = db.scalar(select(KnowledgeSourceAclPolicy).where(KnowledgeSourceAclPolicy.status == "DRAFT"))
        draft.created_at = draft.updated_at = datetime.fromtimestamp(1760000100.5, timezone.utc)
        db.commit()
        draft_id, first_id = draft.policy_id, first.policy_id
        acl_before = snapshot(db, KnowledgeAclEntry)
        provenance_before = snapshot(db, KnowledgeSourceAclGrantProvenance)
        events_before = len(db.scalars(select(Event).where(Event.event_type == "knowledge_source.acl_policy.activated")).all())
        context = proof(admin, 1760000101 if case == "fresh" else 1760000001)
        payload = NasSmbAclActivateRequest(expected_version=1 if case == "wrong_version" else 2,
                                         legacy_resolution="NONE")
        if case == "fresh":
            activate_nas_smb_acl_policy(payload, context=context, db=db, service=service)
        else:
            with pytest.raises(HTTPException) as failure:
                activate_nas_smb_acl_policy(payload, context=context, db=db, service=service)
            assert failure.value.status_code == (409 if case == "wrong_version" else 403)
            assert failure.value.detail["code"] == (
                "SOURCE_ACL_POLICY_VERSION_CONFLICT" if case == "wrong_version"
                else "SOURCE_ACL_POLICY_REAUTH_REQUIRED"
            )
        db.expire_all()
        assert db.get(KnowledgeSourceAclPolicy, draft_id).status == ("ACTIVE" if case == "fresh" else "DRAFT")
        assert db.get(KnowledgeSourceAclPolicy, first_id).status == ("SUPERSEDED" if case == "fresh" else "ACTIVE")
        if case != "fresh":
            assert snapshot(db, KnowledgeAclEntry) == acl_before
            assert snapshot(db, KnowledgeSourceAclGrantProvenance) == provenance_before
        else:
            assert snapshot(db, KnowledgeSourceAclGrantProvenance) != provenance_before
        activated = db.scalars(select(Event).where(Event.event_type == "knowledge_source.acl_policy.activated")).all()
        denied = db.scalars(select(Event).where(Event.event_type == "knowledge_source.configuration.denied")).all()
        assert len(activated) == events_before + (1 if case == "fresh" else 0)
        assert len(denied) == (1 if case == "stale" else 0)
        if denied:
            assert denied[0].payload == {
                "action": "activate_nas_smb_acl_policy", "result": "DENIED",
                "safe_reason_code": "REAUTHENTICATION_REQUIRED", "source_type": "NAS_SMB",
            }


def test_admin_status_catalog_is_tenant_scoped_and_secret_free():
    service = _service()
    with Session(ENGINE, expire_on_commit=False) as db:
        source = _seed(db)
        admin = _admin_context(db, source)
        ExternalSourceDocumentService.prepare_version(
            db, context=source, source_object=_object("a" * 64)
        )
        other = _seed(db)
        status = service.status(db, context=admin)
        from app.schemas import NasSmbAclPolicyResponse

        NasSmbAclPolicyResponse.model_validate(status)
        assert status["expected_version"] == 0
        assert status["legacy_unclassified_grant_count"] == 1
        assert status["requires_legacy_resolution"] is True
        assert status["effective"] is None and status["draft"] is None
        members = [
            entry
            for entry in status["catalog"]
            if entry["subject_type"] == "MEMBERSHIP"
        ]
        assert {entry["subject_id"] for entry in members} == {
            source.actor_membership_id
        }
        assert other.actor_membership_id not in {
            entry["subject_id"] for entry in members
        }
        assert all(
            set(entry) == {"subject_type", "subject_id", "display_name"}
            for entry in status["catalog"]
        )
        service.save_draft(
            db,
            context=admin,
            expected_version=0,
            subjects=(("MEMBERSHIP", source.actor_membership_id),),
        )
        status = service.status(db, context=admin)
        assert status["draft"]["policy_version"] == status["expected_version"] == 1
        assert (
            status["draft"]["subjects"][0]["subject_id"] == source.actor_membership_id
        )


@pytest.mark.parametrize("status", ["ACTIVE", "REVOKED"])
def test_actual_alembic_downgrade_refuses_effective_authority_without_changes(status):
    import subprocess
    import sys
    from pathlib import Path

    with Session(ENGINE, expire_on_commit=False) as db:
        source = _seed(db)
        _policy(db, source, status=status)
        db.commit()
        before_revisions = tuple(sorted(db.scalars(text("SELECT version_num FROM alembic_version"))))
        from alembic.script import ScriptDirectory

        scripts = ScriptDirectory(str(Path(__file__).resolve().parents[1] / "gateway" / "alembic"))
        assert len(before_revisions) == 1
        assert "0024_nas_source_acl_policy" in {
            rev.revision for rev in scripts.walk_revisions("base", before_revisions[0])
        }
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "alembic",
                "downgrade",
                "0023_line_cross_identity_rebind",
            ],
            cwd=Path(__file__).resolve().parents[1] / "gateway",
            env=dict(
                os.environ,
                BOOTSTRAP_TOKEN="isolated-nas-migration-fixture-only",
                PYTHONPATH=str(Path(__file__).resolve().parents[1] / "gateway"),
            ),
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert "cannot downgrade effective NAS source ACL authority" in result.stderr
        assert tuple(sorted(db.scalars(text("SELECT version_num FROM alembic_version")))) == before_revisions
        assert db.scalar(select(KnowledgeSourceAclPolicy.status)) == status


@pytest.mark.parametrize("revoked", [False, True])
def test_actual_pg_dump_restore_preserves_policy_and_missing_provenance_denies(revoked):
    import json
    import subprocess
    from sqlalchemy import create_engine
    from app.knowledge_permission_scope import KnowledgePermissionScopeService

    if "TEST_POSTGRES_CONTAINER" not in os.environ:
        pytest.skip("requires a disposable Docker PostgreSQL container (TEST_POSTGRES_CONTAINER)")
    container = os.environ["TEST_POSTGRES_CONTAINER"]
    assert ENGINE.url.host == "127.0.0.1", "explicit loopback disposable DB required"
    metadata = json.loads(subprocess.check_output(["docker", "inspect", container]))[0]
    assert metadata["Name"] == "/" + container
    assert metadata["NetworkSettings"]["Ports"]["5432/tcp"][0] == {
        "HostIp": "127.0.0.1",
        "HostPort": str(ENGINE.url.port),
    }
    restore_db = "nas_acl_restore_" + uuid4().hex
    restore_engine = create_engine(ENGINE.url.set(database=restore_db))
    with Session(ENGINE, expire_on_commit=False) as db:
        source = _seed(db)
        admin = _admin_context(db, source)
        version, _ = ExternalSourceDocumentService.prepare_version(
            db, context=source, source_object=_object("e" * 64)
        )
        service = _service()
        service.save_draft(
            db,
            context=admin,
            expected_version=0,
            subjects=(("MEMBERSHIP", source.actor_membership_id),),
        )
        service.activate(
            db,
            context=admin,
            expected_version=1,
            legacy_resolution="SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS",
        )
        if revoked:
            service.revoke(db, context=admin, expected_version=1)
        assert KnowledgePermissionScopeService.can_read_document(
            db,
            context=admin,
            knowledge_base_id=source.knowledge_base_id,
            document_id=version.document_id,
        ) is (not revoked)
        policy_id = db.scalar(select(KnowledgeSourceAclPolicy.policy_id))
        event_ids = set(db.scalars(select(Event.event_id)))
        provenance_count = len(
            tuple(db.scalars(select(KnowledgeSourceAclGrantProvenance)))
        )
        user, membership, tenant = admin.user, admin.membership, admin.tenant
        db.commit()
        dump = subprocess.check_output(
            [
                "docker",
                "exec",
                container,
                "pg_dump",
                "-U",
                os.environ["POSTGRES_USER"],
                "-d",
                os.environ["POSTGRES_DB"],
                "-Fc",
            ]
        )
    created = False
    try:
        with ENGINE.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as connection:
            connection.execute(text(f'CREATE DATABASE "{restore_db}"'))
        created = True
        result = subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                container,
                "pg_restore",
                "-U",
                os.environ["POSTGRES_USER"],
                "-d",
                restore_db,
                "--exit-on-error",
            ],
            input=dump,
            capture_output=True,
        )
        assert result.returncode == 0, (
            "isolated pg_restore failed (no dump content logged)"
        )
        with Session(restore_engine, expire_on_commit=False) as restored:
            context = replace(
                admin,
                user=restored.get(User, user.user_id),
                membership=restored.get(TenantMembership, membership.membership_id),
                tenant=restored.get(Tenant, tenant.tenant_id),
            )
            assert (
                restored.scalar(select(KnowledgeSourceAclPolicy.policy_id)) == policy_id
            )
            assert set(restored.scalars(select(Event.event_id))) == event_ids
            provenance = tuple(
                restored.scalars(select(KnowledgeSourceAclGrantProvenance))
            )
            assert len(provenance) == provenance_count
            assert KnowledgePermissionScopeService.can_read_document(
                restored,
                context=context,
                knowledge_base_id=source.knowledge_base_id,
                document_id=version.document_id,
            ) is (not revoked)
            for row in provenance:
                restored.delete(row)
            restored.commit()
            assert not KnowledgePermissionScopeService.can_read_document(
                restored,
                context=context,
                knowledge_base_id=source.knowledge_base_id,
                document_id=version.document_id,
            )
    finally:
        restore_engine.dispose()
        if created:
            with ENGINE.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as connection:
                connection.execute(text(f'DROP DATABASE "{restore_db}"'))


@pytest.mark.parametrize(
    "population, expected_count, truncated", [(200, 200, False), (1001, 1000, True)]
)
def test_status_catalog_does_not_silently_omit_a_200_person_tenant(
    population, expected_count, truncated
):
    service = _service()
    with Session(ENGINE, expire_on_commit=False) as db:
        source = _seed(db)
        admin = _admin_context(db, source)
        for index in range(population - 1):
            user = User(primary_display_name=f"Test reader {index}", status="ACTIVE")
            db.add(user)
            db.flush()
            db.add(
                TenantMembership(
                    tenant_id=source.tenant_id,
                    user_id=user.user_id,
                    membership_status="ACTIVE",
                )
            )
        db.commit()
        status = service.status(db, context=admin)
        assert len(status["catalog"]) == expected_count
        assert status["catalog_truncated"] is truncated


@pytest.mark.parametrize("revoked", [False, True])
def test_sync_new_document_respects_effective_policy_without_creator_grant(revoked):
    service = _service()
    with Session(ENGINE, expire_on_commit=False) as db:
        source = _seed(db)
        admin = _admin_context(db, source)
        reader = User(primary_display_name="Policy reader", status="ACTIVE")
        db.add(reader)
        db.flush()
        member = TenantMembership(
            tenant_id=source.tenant_id,
            user_id=reader.user_id,
            membership_status="ACTIVE",
        )
        db.add(member)
        db.commit()
        policy = service.save_draft(
            db,
            context=admin,
            expected_version=0,
            subjects=(("MEMBERSHIP", member.membership_id),),
        )
        service.activate(db, context=admin, expected_version=1)
        if revoked:
            service.revoke(db, context=admin, expected_version=1)
        obj = _object("c" * 64)
        version, _ = ExternalSourceDocumentService.prepare_version(
            db, context=source, source_object=obj
        )
        grants = tuple(
            db.scalars(
                select(KnowledgeAclEntry).where(
                    KnowledgeAclEntry.document_id == version.document_id,
                    KnowledgeAclEntry.status == "ACTIVE",
                )
            )
        )
        assert len(grants) == (0 if revoked else 1)
        if not revoked:
            assert grants[0].membership_id == member.membership_id
            provenance = db.scalar(
                select(KnowledgeSourceAclGrantProvenance).where(
                    KnowledgeSourceAclGrantProvenance.acl_entry_id
                    == grants[0].acl_entry_id
                )
            )
            assert provenance is not None
            assert provenance.policy_id == policy.policy_id
            assert provenance.kind == "SOURCE_POLICY_MANAGED"
        replay, _ = ExternalSourceDocumentService.prepare_version(
            db, context=source, source_object=obj
        )
        assert replay.document_version_id == version.document_version_id
        assert len(tuple(db.scalars(select(KnowledgeAclEntry)))) == len(grants)


@pytest.mark.parametrize("owner", ["sync", "activate"])
def test_sync_and_activation_serialize_to_one_current_policy(owner, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as ThreadEvent
    import time

    service = _service()
    with Session(ENGINE, expire_on_commit=False) as db:
        source = _seed(db)
        admin = _admin_context(db, source)
        reader = User(primary_display_name="Next policy reader", status="ACTIVE")
        db.add(reader)
        db.flush()
        member = TenantMembership(
            tenant_id=source.tenant_id,
            user_id=reader.user_id,
            membership_status="ACTIVE",
        )
        db.add(member)
        db.commit()
        service.save_draft(
            db,
            context=admin,
            expected_version=0,
            subjects=(("MEMBERSHIP", source.actor_membership_id),),
        )
        service.activate(db, context=admin, expected_version=1)
        second = service.save_draft(
            db,
            context=admin,
            expected_version=1,
            subjects=(("MEMBERSHIP", member.membership_id),),
        )
        policy_id, reader_id = second.policy_id, member.membership_id
    locked, release, waiter_started = ThreadEvent(), ThreadEvent(), ThreadEvent()
    waiter_pids = []
    refresh = ExternalSourceDocumentService._refresh_metadata
    audit = service._audit

    def pause():
        locked.set()
        assert release.wait(10), "bounded race owner timed out"

    def controlled_refresh(item, document, obj):
        if owner == "sync":
            pause()
        refresh(item, document, obj)

    def controlled_audit(db, context, source, policy, operation, count):
        audit(db, context, source, policy, operation, count)
        if owner == "activate" and operation == "activated":
            pause()

    monkeypatch.setattr(
        ExternalSourceDocumentService, "_refresh_metadata", controlled_refresh
    )
    monkeypatch.setattr(service, "_audit", controlled_audit)

    def run(operation, *, waiter=False):
        with Session(ENGINE, expire_on_commit=False) as db:
            if waiter:
                waiter_pids.append(db.scalar(text("SELECT pg_backend_pid()")))
                waiter_started.set()
            if operation == "sync":
                return ExternalSourceDocumentService.prepare_version(
                    db, context=source, source_object=_object("f" * 64)
                )[0].document_id
            return service.activate(db, context=admin, expected_version=2).policy_id

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(run, owner)
        try:
            assert locked.wait(3), "owner did not reach locked transaction"
            competitor = "activate" if owner == "sync" else "sync"
            second = executor.submit(run, competitor, waiter=True)
            assert waiter_started.wait(3)
            blocked = False
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with ENGINE.connect() as observer:
                    blocked = (
                        observer.scalar(
                            text("SELECT cardinality(pg_blocking_pids(:pid))"),
                            dict(pid=waiter_pids[0]),
                        )
                        > 0
                    )
                if blocked:
                    break
                time.sleep(0.02)
            assert blocked, "competitor was not blocked on the owner's transaction"
        finally:
            release.set()
        first.result(timeout=8)
        second.result(timeout=8)
    with Session(ENGINE) as db:
        active = tuple(
            db.scalars(
                select(KnowledgeAclEntry).where(KnowledgeAclEntry.status == "ACTIVE")
            )
        )
        assert len(active) == 1 and active[0].membership_id == reader_id
        provenance = db.scalar(
            select(KnowledgeSourceAclGrantProvenance).where(
                KnowledgeSourceAclGrantProvenance.acl_entry_id == active[0].acl_entry_id
            )
        )
        assert (
            provenance.policy_id == policy_id
            and provenance.kind == "SOURCE_POLICY_MANAGED"
        )
        assert (
            db.scalar(
                select(KnowledgeSourceAclPolicy.policy_id).where(
                    KnowledgeSourceAclPolicy.status == "ACTIVE"
                )
            )
            == policy_id
        )


def test_sync_holds_source_lock_until_document_transaction_finishes(monkeypatch):
    """Supplemental real-DB lock coverage, not an external-provider race claim."""
    with Session(ENGINE, expire_on_commit=False) as db:
        source = _seed(db)
        refresh = ExternalSourceDocumentService._refresh_metadata
        observed = []

        def verify_lock(item, document, obj):
            with Session(ENGINE) as competitor:
                with pytest.raises(OperationalError) as failure:
                    competitor.execute(
                        text(
                            "SELECT source_id FROM knowledge_sources "
                            "WHERE tenant_id=:tenant AND source_id=:source "
                            "FOR UPDATE NOWAIT"
                        ),
                        dict(tenant=source.tenant_id, source=source.source_id),
                    )
                assert failure.value.orig.sqlstate == "55P03"
                competitor.rollback()
                observed.append(True)
            refresh(item, document, obj)

        monkeypatch.setattr(
            ExternalSourceDocumentService, "_refresh_metadata", verify_lock
        )
        ExternalSourceDocumentService.prepare_version(
            db, context=source, source_object=_object("d" * 64)
        )
        assert observed == [True]
        with Session(ENGINE) as competitor:
            assert (
                competitor.scalar(
                    text(
                        "SELECT source_id FROM knowledge_sources "
                        "WHERE tenant_id=:tenant AND source_id=:source FOR UPDATE NOWAIT"
                    ),
                    dict(tenant=source.tenant_id, source=source.source_id),
                )
                == source.source_id
            )


def test_draft_replacement_is_immutable_and_version_conflict_has_zero_mutation():
    service = _service()
    with Session(ENGINE, expire_on_commit=False) as db:
        source = _seed(db)
        admin = _admin_context(db, source)
        ExternalSourceDocumentService.prepare_version(
            db, context=source, source_object=_object("a" * 64)
        )
        db.commit()
        first = service.save_draft(
            db,
            context=admin,
            expected_version=0,
            subjects=(("MEMBERSHIP", source.actor_membership_id),),
        )
        second = service.save_draft(db, context=admin, expected_version=1, subjects=())
        assert first.policy_id != second.policy_id
        assert (first.policy_version, second.policy_version) == (1, 2)
        assert first.status == "SUPERSEDED" and second.status == "DRAFT"
        assert (
            len(
                list(
                    db.scalars(
                        select(KnowledgeAclEntry).where(
                            KnowledgeAclEntry.status == "ACTIVE"
                        )
                    )
                )
            )
            == 1
        )
        with pytest.raises(RuntimeError) as error:
            service.save_draft(db, context=admin, expected_version=1, subjects=())
        assert error.value.code == "SOURCE_ACL_POLICY_VERSION_CONFLICT"
        assert len(list(db.scalars(select(KnowledgeSourceAclPolicy)))) == 2
        assert (
            len(
                list(
                    db.scalars(
                        select(Event).where(
                            Event.event_type
                            == "knowledge_source.acl_policy.draft_saved"
                        )
                    )
                )
            )
            == 2
        )


def test_draft_rejects_non_admin_and_cross_tenant_subject_without_writes():
    service = _service()
    with Session(ENGINE, expire_on_commit=False) as db:
        source = _seed(db)
        admin = _admin_context(db, source)
        with pytest.raises(RuntimeError) as error:
            service.save_draft(
                db, context=replace(admin, roles=[]), expected_version=0, subjects=()
            )
        assert error.value.code == "SOURCE_ACL_POLICY_ADMIN_REQUIRED"
        other = Tenant(name="other", status="ACTIVE")
        user = User(primary_display_name="other", status="ACTIVE")
        db.add_all([other, user])
        db.flush()
        member = TenantMembership(
            tenant_id=other.tenant_id, user_id=user.user_id, membership_status="ACTIVE"
        )
        db.add(member)
        db.commit()
        with pytest.raises(RuntimeError) as error:
            service.save_draft(
                db,
                context=admin,
                expected_version=0,
                subjects=(("MEMBERSHIP", member.membership_id),),
            )
        assert error.value.code == "SOURCE_ACL_POLICY_SUBJECT_INVALID"
        assert list(db.scalars(select(KnowledgeSourceAclPolicy))) == []


def test_first_activation_requires_explicit_legacy_replacement_and_is_atomic():
    service = _service()
    assert callable(getattr(service, "activate", None)), "NAS activation missing"
    with Session(ENGINE, expire_on_commit=False) as db:
        source = _seed(db)
        admin = _admin_context(db, source)
        ExternalSourceDocumentService.prepare_version(
            db, context=source, source_object=_object("a" * 64)
        )
        db.commit()
        original = db.scalar(select(KnowledgeAclEntry))
        draft = service.save_draft(
            db,
            context=admin,
            expected_version=0,
            subjects=(("MEMBERSHIP", source.actor_membership_id),),
        )
        with pytest.raises(RuntimeError) as error:
            service.activate(db, context=admin, expected_version=1)
        assert error.value.code == "SOURCE_ACL_POLICY_LEGACY_RESOLUTION_REQUIRED"
        assert original.status == "ACTIVE" and draft.status == "DRAFT"
        assert list(db.scalars(select(KnowledgeSourceAclGrantProvenance))) == []
        active = service.activate(
            db,
            context=admin,
            expected_version=1,
            legacy_resolution="SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS",
        )
        assert active.status == "ACTIVE" and original.status == "REVOKED"
        assert {
            p.kind for p in db.scalars(select(KnowledgeSourceAclGrantProvenance))
        } == {"LEGACY_SUPERSEDED", "SOURCE_POLICY_MANAGED"}
        assert (
            len(
                list(
                    db.scalars(
                        select(KnowledgeAclEntry).where(
                            KnowledgeAclEntry.status == "ACTIVE"
                        )
                    )
                )
            )
            == 1
        )
        assert (
            len(
                list(
                    db.scalars(
                        select(Event).where(
                            Event.event_type == "knowledge_source.acl_policy.activated"
                        )
                    )
                )
            )
            == 1
        )


def test_revoke_retains_deny_authority_and_reopen_supersedes_revoked_policy():
    service = _service()
    assert callable(getattr(service, "revoke", None)), "NAS revoke missing"
    with Session(ENGINE, expire_on_commit=False) as db:
        source = _seed(db)
        admin = _admin_context(db, source)
        first = service.save_draft(
            db,
            context=admin,
            expected_version=0,
            subjects=(("MEMBERSHIP", source.actor_membership_id),),
        )
        service.activate(db, context=admin, expected_version=1)
        service.revoke(db, context=admin, expected_version=1)
        assert first.status == "REVOKED"
        second = service.save_draft(
            db,
            context=admin,
            expected_version=1,
            subjects=(("MEMBERSHIP", source.actor_membership_id),),
        )
        service.activate(db, context=admin, expected_version=2)
        assert first.status == "SUPERSEDED" and second.status == "ACTIVE"


@pytest.mark.parametrize("drift", ["missing", "wrong_subject"])
def test_managed_subject_drift_rejects_draft_without_new_authority(drift):
    service = _service()
    with Session(ENGINE, expire_on_commit=False) as db:
        source = _seed(db)
        admin = _admin_context(db, source)
        ExternalSourceDocumentService.prepare_version(
            db, context=source, source_object=_object("a" * 64)
        )
        service.save_draft(
            db,
            context=admin,
            expected_version=0,
            subjects=(("MEMBERSHIP", source.actor_membership_id),),
        )
        service.activate(
            db,
            context=admin,
            expected_version=1,
            legacy_resolution="SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS",
        )
        grant = db.scalar(
            select(KnowledgeAclEntry).where(KnowledgeAclEntry.status == "ACTIVE")
        )
        if drift == "missing":
            grant.status = "REVOKED"
            from app.models import utcnow

            grant.revoked_at = utcnow()
        else:
            grant.subject_type = "TENANT"
            grant.membership_id = None
        db.commit()
        events_before = set(db.scalars(select(Event.event_id)))
        with pytest.raises(RuntimeError) as error:
            service.save_draft(db, context=admin, expected_version=1, subjects=())
        assert error.value.code == "SOURCE_ACL_PROVENANCE_DRIFT"
        assert len(tuple(db.scalars(select(KnowledgeSourceAclPolicy)))) == 1
        assert set(db.scalars(select(Event.event_id))) == events_before


def test_effective_policy_drift_rejects_draft_write_without_swallowing_grant():
    service = _service()
    with Session(ENGINE, expire_on_commit=False) as db:
        source = _seed(db)
        admin = _admin_context(db, source)
        version, _ = ExternalSourceDocumentService.prepare_version(
            db, context=source, source_object=_object("a" * 64)
        )
        db.commit()
        service.save_draft(
            db,
            context=admin,
            expected_version=0,
            subjects=(("MEMBERSHIP", source.actor_membership_id),),
        )
        service.activate(
            db,
            context=admin,
            expected_version=1,
            legacy_resolution="SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS",
        )
        unmanaged = KnowledgeAclEntry(
            tenant_id=source.tenant_id,
            knowledge_base_id=source.knowledge_base_id,
            document_id=version.document_id,
            subject_type="TENANT",
            created_by_membership_id=source.actor_membership_id,
        )
        db.add(unmanaged)
        db.commit()
        with pytest.raises(RuntimeError) as error:
            service.save_draft(db, context=admin, expected_version=1, subjects=())
        assert error.value.code == "SOURCE_ACL_PROVENANCE_DRIFT"
        assert unmanaged.status == "ACTIVE"
        assert len(list(db.scalars(select(KnowledgeSourceAclPolicy)))) == 1
