from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from test_nas_smb_source_admin_api import _identity, RecordingDB, NeverService
from app import main, schemas
from app.nas_smb_source_acl_policy_service import NasSmbSourceAclPolicyError

BASE = "/api/v1/admin/knowledge-sources/nas-smb/acl-policy"


@pytest.mark.parametrize(
    "auth_time,issued_at,bound_shift,version,error_code",
    [(None, 1760000010, 0, 1, "SOURCE_ACL_POLICY_REAUTH_REQUIRED"),
     ("1760000001", 1760000010, 0, 1, "SOURCE_ACL_POLICY_REAUTH_REQUIRED"),
     (True, 1760000010, 0, 1, "SOURCE_ACL_POLICY_REAUTH_REQUIRED"),
     (-1, 1760000010, 0, 1, "SOURCE_ACL_POLICY_REAUTH_REQUIRED"),
     (1760000000, 1760000010, 0, 1, "SOURCE_ACL_POLICY_REAUTH_REQUIRED"),
     (1760000001, 1760000000, 0, 1, "SOURCE_ACL_POLICY_REAUTH_REQUIRED"),
     (1759999999, 1760000010, 0, 1, "SOURCE_ACL_POLICY_REAUTH_REQUIRED"),
     (1760000001, 1760000010, 2, 1, "SOURCE_ACL_POLICY_REAUTH_REQUIRED"),
     (None, 1760000010, 0, 0, "SOURCE_ACL_POLICY_VERSION_CONFLICT"),
     (1760000001, 1760000010, 0, 1, None)],
    ids=["missing", "string", "bool", "negative", "same-second", "after-iat",
         "stale", "newer-draft", "version-before-proof", "fresh-with-later-iat"],
)
def test_pm79_activate_exact_draft_boundaries(monkeypatch, auth_time, issued_at, bound_shift, version, error_code):
    """Plan-Item: V1-INTEGRATED-DELIVERY; bounded service RED, not live ACL proof."""
    from datetime import datetime, timezone
    from app.nas_smb_source_acl_policy_service import NasSmbSourceAclPolicyService

    context = _identity(roles=["TENANT_ADMIN"])
    context.external_identity = SimpleNamespace(auth_time=auth_time, issued_at=issued_at)
    bound = datetime.fromtimestamp(1760000000 + bound_shift, timezone.utc).replace(microsecond=500000)
    draft = SimpleNamespace(policy_id=uuid4(), policy_version=1, status="DRAFT",
                            created_at=bound, updated_at=bound)
    source = SimpleNamespace(tenant_id=uuid4(), source_id=uuid4())
    subject = SimpleNamespace(subject_type="MEMBERSHIP", membership_id=uuid4())

    class DB:
        def __init__(self):
            self.events = []
            self.commits = 0

        def scalars(self, statement):
            return [subject]

        def add(self, row):
            self.events.append(row)

        def commit(self):
            self.commits += 1

        def rollback(self):
            pass

    service = NasSmbSourceAclPolicyService()
    monkeypatch.setattr(service, "_lock_source", lambda db, ctx: source)
    monkeypatch.setattr(service, "_policies", lambda db, src: [draft])
    monkeypatch.setattr(service, "_validate_subjects", lambda *a, **k: None)
    monkeypatch.setattr(service, "_locked_documents_and_grants", lambda *a: ([], [], {}))
    monkeypatch.setattr(service, "_check_drift", lambda *a: None)
    monkeypatch.setattr(service, "_audit", lambda *a: None)
    db = DB()
    if error_code:
        with pytest.raises(NasSmbSourceAclPolicyError) as error:
            service.activate(db, context=context, expected_version=version)
        assert error.value.code == error_code
        assert draft.status == "DRAFT"
        assert db.commits == 0
    else:
        assert service.activate(db, context=context, expected_version=version) is draft
        assert draft.status == "ACTIVE"
        assert db.commits == 1


def test_http_acl_routes_use_authenticated_context_and_validated_payloads():
    import json
    from test_line_account_link_edge import _run_asgi

    context = _identity(roles=["TENANT_ADMIN"])
    calls = []

    class Service:
        def status(self, db, *, context):
            calls.append(("status", context))
            return dict(
                source_id=uuid4(),
                expected_version=0,
                effective=None,
                draft=None,
                legacy_unclassified_grant_count=0,
                requires_legacy_resolution=False,
                catalog=[],
            )

        def save_draft(self, db, **kwargs):
            calls.append(("draft", kwargs))

        def activate(self, db, **kwargs):
            calls.append(("activate", kwargs))

        def revoke(self, db, **kwargs):
            calls.append(("revoke", kwargs))

    previous = dict(main.app.dependency_overrides)
    main.app.dependency_overrides.update(
        {
            main.resolve_identity_context: lambda: context,
            main.get_db: lambda: RecordingDB(),
            main.get_nas_smb_acl_policy_service: lambda: Service(),
        }
    )
    subject = uuid4()

    def request(method, path, payload=None):
        messages = _run_asgi(
            main.app,
            method=method,
            path=path,
            headers=[(b"content-type", b"application/json")],
            body_chunks=(json.dumps(payload).encode(),) if payload is not None else (),
        )
        return next(m["status"] for m in messages if m["type"] == "http.response.start")

    try:
        assert request("GET", BASE) == 200
        assert (
            request(
                "PUT",
                BASE,
                dict(
                    expected_version=0,
                    subjects=[dict(subject_type="ROLE", subject_id=str(subject))],
                ),
            )
            == 200
        )
        assert (
            request(
                "POST",
                BASE + "/activate",
                dict(
                    expected_version=1,
                    legacy_resolution="SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS",
                ),
            )
            == 200
        )
        assert request("POST", BASE + "/revoke", dict(expected_version=1)) == 200
        assert (
            request(
                "PUT",
                BASE,
                dict(expected_version=0, subjects=[], tenant_id=str(uuid4())),
            )
            == 422
        )
        mutations = {name: kwargs for name, kwargs in calls if name != "status"}
        assert mutations["draft"]["subjects"] == (("ROLE", subject),)
        assert (
            mutations["activate"]["legacy_resolution"]
            == "SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS"
        )
        assert all(kwargs["context"] is context for kwargs in mutations.values())
    finally:
        main.app.dependency_overrides.clear()
        main.app.dependency_overrides.update(previous)


def test_public_acl_routes_are_exact_and_body_bounded():
    from pathlib import Path

    config = (
        Path(__file__).resolve().parents[1]
        / "deploy/cloud-private/Caddyfile.line-public"
    ).read_text()
    for marker, method, path in (
        ("nasAclRead", "GET", BASE),
        ("nasAclDraft", "PUT", BASE),
        ("nasAclActivate", "POST", BASE + "/activate"),
        ("nasAclRevoke", "POST", BASE + "/revoke"),
    ):
        matcher = config.split("@" + marker + " {", 1)
        assert len(matcher) == 2, marker
        block = matcher[1].split("}", 1)[0]
        assert f"method {method}" in block and f"path {path}\n" in block
        assert "*" not in block
        assert f"handle @{marker}" in config
    assert "max_size 32KB" in config


def test_acl_openapi_has_only_exact_bounded_routes():
    paths = main.app.openapi()["paths"]
    assert BASE in paths
    assert set(paths[BASE]) == {"get", "put"}
    assert set(paths[BASE + "/activate"]) == {"post"}
    assert set(paths[BASE + "/revoke"]) == {"post"}


def test_acl_requests_forbid_tenant_injection_and_invalid_subjects():
    request = getattr(schemas, "NasSmbAclDraftRequest", None)
    assert request is not None
    with pytest.raises(ValidationError):
        request(expected_version=0, subjects=[], tenant_id=str(uuid4()))
    for version in (True, -1, "0"):
        with pytest.raises(ValidationError):
            request(expected_version=version, subjects=[])
    with pytest.raises(ValidationError):
        request(
            expected_version=0,
            subjects=[{"subject_type": "TENANT", "subject_id": uuid4()}],
        )
    subject = {"subject_type": "MEMBERSHIP", "subject_id": uuid4()}
    with pytest.raises(ValidationError):
        request(expected_version=0, subjects=[subject, subject])
    with pytest.raises(ValidationError):
        request(
            expected_version=0,
            subjects=[
                {"subject_type": "ROLE", "subject_id": uuid4()} for _ in range(101)
            ],
        )


@pytest.mark.parametrize(
    "name",
    [
        "get_nas_smb_acl_policy",
        "save_nas_smb_acl_policy",
        "activate_nas_smb_acl_policy",
        "revoke_nas_smb_acl_policy",
    ],
)
def test_non_admin_acl_denied_before_service(name):
    endpoint = getattr(main, name, None)
    assert endpoint is not None
    kwargs = dict(
        context=_identity(roles=["MEMBER"]), db=RecordingDB(), service=NeverService()
    )
    if name != "get_nas_smb_acl_policy":
        kwargs["payload"] = SimpleNamespace(
            expected_version=1, subjects=[], legacy_resolution="NONE"
        )
    with pytest.raises(HTTPException) as error:
        endpoint(**kwargs)
    assert error.value.status_code == 403


def test_acl_conflict_maps_to_409_without_leaking_internal_detail():
    endpoint = getattr(main, "revoke_nas_smb_acl_policy", None)
    assert endpoint is not None

    class ConflictService:
        def revoke(self, db, *, context, expected_version):
            raise NasSmbSourceAclPolicyError("SOURCE_ACL_POLICY_VERSION_CONFLICT")

    with pytest.raises(HTTPException) as error:
        endpoint(
            payload=SimpleNamespace(expected_version=1),
            context=_identity(roles=["TENANT_ADMIN"]),
            db=RecordingDB(),
            service=ConflictService(),
        )
    assert error.value.status_code == 409
    assert error.value.detail["code"] == "SOURCE_ACL_POLICY_VERSION_CONFLICT"


def test_pm79_reauth_denial_maps_to_403_and_safe_existing_audit():
    class ReauthService:
        def activate(self, db, **kwargs):
            raise NasSmbSourceAclPolicyError("SOURCE_ACL_POLICY_REAUTH_REQUIRED")

    db = RecordingDB()
    with pytest.raises(HTTPException) as error:
        main.activate_nas_smb_acl_policy(
            payload=SimpleNamespace(expected_version=1, legacy_resolution="NONE"),
            context=_identity(roles=["TENANT_ADMIN"]), db=db, service=ReauthService(),
        )
    assert error.value.status_code == 403
    assert error.value.detail["code"] == "SOURCE_ACL_POLICY_REAUTH_REQUIRED"
    assert len(db.added) == 1
    assert db.added[0].event_type == "knowledge_source.configuration.denied"
    assert db.added[0].payload == {
        "action": "activate_nas_smb_acl_policy", "result": "DENIED",
        "safe_reason_code": "REAUTHENTICATION_REQUIRED", "source_type": "NAS_SMB",
    }
    assert db.commits == 1
