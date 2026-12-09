#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping
from xml.sax.saxutils import escape

from pydantic import SecretStr
from sqlalchemy import func, select, update

from app.auth import ExternalIdentity
from app.background_jobs import DocumentCleanupJobPayload, DocumentCleanupProcessFailed
from app.answer_contract import AnswerStatus
from app.answer_runtime_binding import (
    AnswerRuntimeBindingError,
    AnswerRuntimeBindingResolver,
    DifyAnswerWorkflowProvider,
)
from app.context_services import AIBoxIdentityContext
from app.conversation_query_service import (
    ConversationQueryRequest,
    ConversationQueryService,
)
from app.db import get_session_factory
from app.document_cleanup_worker import BoundDocumentCleanupJobProcessor
from app.dify_runtime_adapter import UrllibJsonTransport
from app.dify_runtime_bootstrap_adapter import (
    DifyConsoleBootstrapClient,
    DifyRuntimeBootstrapAdapter,
)
from app.knowledge_permission_scope import (
    KnowledgePermissionScopeService,
    KnowledgeScopeDecision,
)
from app.manual_upload_cleanup_service import ManualUploadCleanupService
from app.manual_upload_service import ManualUploadService
from app.models import (
    CitationEvidenceMapping,
    Conversation,
    Deployment,
    Document,
    DocumentVersion,
    Event,
    KnowledgeAclEntry,
    KnowledgeBase,
    KnowledgeRuntimeBinding,
    KnowledgeRuntimeMapping,
    KnowledgeSource,
    KnowledgeSourceItem,
    KnowledgeSourceSyncState,
    Message,
    MessageCitation,
    Tenant,
    TenantMembership,
    UploadedFile,
    User,
    secret_records,
)
from app.nas_smb_hero_profile import NAS_SMB_HERO_SCOPE_REF
from app.original_file_store import (
    LocalOriginalFileStore,
    OriginalFileStore,
    OriginalFileStoreError,
)
from app.pgqueuer_runtime import PgQueuerBackgroundJobDispatcher
from app.runtime_adapter import RuntimeAdapterError, RuntimeAdapterErrorCode
from app.runtime_binding import (
    RuntimeBindingAdapterFactory,
    RuntimeBindingResolver,
    RuntimeBindingService,
)
from app.secret_store import EnvironmentMasterKeyProvider, LocalEncryptedSecretStore
from app.secure_retrieval_service import (
    DifyRetrievalAdapterProvider,
    SecureRetrievalRequest,
    SecureRetrievalService,
)
from app.config import get_settings


class ProductSmokeError(RuntimeError):
    pass


_DEFAULT_DEMO_DEADLINE_SECONDS = 3600
_MAX_DEMO_DEADLINE_SECONDS = 24 * 3600


def _demo_deadline_seconds(environment_name: str) -> int:
    raw_value = os.environ.get(environment_name, "").strip()
    if not raw_value:
        return _DEFAULT_DEMO_DEADLINE_SECONDS
    try:
        value = int(raw_value)
    except ValueError:
        raise ProductSmokeError(
            f"{environment_name} must be an integer number of seconds"
        ) from None
    if value < _DEFAULT_DEMO_DEADLINE_SECONDS:
        raise ProductSmokeError(
            f"{environment_name} must be at least "
            f"{_DEFAULT_DEMO_DEADLINE_SECONDS} seconds"
        )
    if value > _MAX_DEMO_DEADLINE_SECONDS:
        raise ProductSmokeError(
            f"{environment_name} must be at most "
            f"{_MAX_DEMO_DEADLINE_SECONDS} seconds"
        )
    return value


def _demo_ready_deadline_seconds() -> int:
    return _demo_deadline_seconds("AI_BOX_DEMO_READY_DEADLINE_SECONDS")


def _demo_cleanup_deadline_seconds() -> int:
    return _demo_deadline_seconds("AI_BOX_DEMO_CLEANUP_DEADLINE_SECONDS")


_MARKER = "aiboxproductsmoke warranty evidence alpha 20260902"
_DIFY_ADMIN_EMAIL = "runtime-smoke@aibox.invalid"
_FORMAT_ORDER = ("PDF", "DOCX", "XLSX", "PPTX")
_DEMO_GATE_NAMES = frozenset(
    {
        "four_format_qna",
        "citation",
        "incremental_update",
        "permission_denial",
        "permission_denied_audit",
        "conversation_persistence",
        "delete_invalidation",
        "cleanup_audit",
    }
)
_SOURCE_COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_EXACT_NOT_FOUND_ORPHAN = "EXACT_NOT_FOUND_ORPHAN"
_NAS_PRODUCT_SURVIVOR_KIND = "PRODUCT_SOURCE_SURVIVOR_NAS_SMB_V1"
_COMBINED_PRODUCT_SURVIVOR_KIND = (
    "PRODUCT_SOURCE_SURVIVOR_NAS_SMB_GOOGLE_DRIVE_V1"
)
_COMBINED_PRODUCT_BINDING_HISTORY_SURVIVOR_KIND = (
    "PRODUCT_SOURCE_SURVIVOR_NAS_SMB_GOOGLE_DRIVE_BINDING_HISTORY_V1"
)
_COMBINED_PRODUCT_SURVIVOR_KINDS = frozenset(
    {
        _COMBINED_PRODUCT_SURVIVOR_KIND,
        _COMBINED_PRODUCT_BINDING_HISTORY_SURVIVOR_KIND,
    }
)
_PRODUCT_SOURCE_SURVIVOR_KINDS = frozenset(
    {_NAS_PRODUCT_SURVIVOR_KIND, *_COMBINED_PRODUCT_SURVIVOR_KINDS}
)
_GOOGLE_DRIVE_HERO_MIME_TYPES = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    }
)
_GOOGLE_DRIVE_FOLDER_ID_PATTERN = re.compile(
    r"[A-Za-z0-9_-]{1,255}\Z",
    re.ASCII,
)
_FOUR_FORMAT_ORPHAN_KINDS = frozenset(
    {
        "LEGACY_FOUR_FORMAT_V1",
        "LEGACY_FOUR_FORMAT_V1_PDF_CONVERSION_FAILED",
    }
)
_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
_CANONICAL_KB_NAME = "AI Box DEMO-UPLOAD Smoke Fixture v1"
_CANONICAL_UPLOADER_NAME = "AI Box DEMO-UPLOAD Smoke Uploader v1"
_CANONICAL_DENIED_NAME = "AI Box DEMO-UPLOAD Smoke Denied v1"
_LEGACY_KB_NAME_PATTERN = re.compile(r"Demo Upload [0-9]+\Z", re.ASCII)
_HISTORICAL_PRODUCT_SMOKE_KB_NAME = "Product Manual Upload Smoke"
_HISTORICAL_PRODUCT_SMOKE_UPLOADER_NAME = "Product Smoke Uploader"
_HISTORICAL_PRODUCT_SMOKE_TITLE = "Product Manual Upload Smoke"
_HISTORICAL_PRODUCT_SMOKE_FILENAME = "product-smoke.docx"
_HISTORICAL_PRODUCT_SMOKE_MIME = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)
_SMOKE_DOCUMENT_TITLES = frozenset(
    {
        "Demo PDF Evidence",
        "Demo DOCX Evidence",
        "Demo XLSX Evidence",
        "Demo PPTX Evidence",
    }
)
_SMOKE_UPLOAD_FILENAMES = frozenset(
    {
        "demo-four-format.pdf",
        "demo-four-format-v2.pdf",
        "demo-four-format.docx",
        "demo-four-format.xlsx",
        "demo-four-format.pptx",
    }
)
_SMOKE_INITIAL_UPLOAD_FILENAMES = frozenset(
    {
        "demo-four-format.pdf",
        "demo-four-format.docx",
        "demo-four-format.xlsx",
        "demo-four-format.pptx",
    }
)
_SMOKE_INITIAL_UPLOAD_BY_TITLE = {
    "Demo PDF Evidence": "demo-four-format.pdf",
    "Demo DOCX Evidence": "demo-four-format.docx",
    "Demo XLSX Evidence": "demo-four-format.xlsx",
    "Demo PPTX Evidence": "demo-four-format.pptx",
}
_SMOKE_INITIAL_MIME_BY_TITLE = {
    "Demo PDF Evidence": "application/pdf",
    "Demo DOCX Evidence": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    ),
    "Demo XLSX Evidence": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    ),
    "Demo PPTX Evidence": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    ),
}
_HISTORICAL_PRODUCT_SMOKE_V0_PARTS = {
    "[Content_Types].xml": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>""",
    "_rels/.rels": """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>""",
    "word/document.xml": f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Product Smoke Evidence</w:t></w:r></w:p>
    <w:p><w:r><w:t>{escape(_MARKER)}. The approved warranty period is three years.</w:t></w:r></w:p>
    <w:sectPr/>
  </w:body>
</w:document>""",
}
_HISTORICAL_PRODUCT_SMOKE_MAX_BYTES = 64 * 1024


def _deterministic_zip(parts: Mapping[str, str]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(parts):
            info = zipfile.ZipInfo(name, date_time=_ZIP_TIMESTAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            archive.writestr(info, parts[name].encode("utf-8"))
    return output.getvalue()


def _docx_fixture(marker: str) -> bytes:
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
  <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
</Types>"""
    relationships = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""
    document_relationships = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""
    styles = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:style w:type="paragraph" w:default="1" w:styleId="Normal">
    <w:name w:val="Normal"/>
    <w:qFormat/>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading1">
    <w:name w:val="heading 1"/>
    <w:basedOn w:val="Normal"/>
    <w:next w:val="Normal"/>
    <w:uiPriority w:val="9"/>
    <w:qFormat/>
    <w:pPr>
      <w:keepNext/>
      <w:keepLines/>
      <w:outlineLvl w:val="0"/>
    </w:pPr>
  </w:style>
</w:styles>"""
    document = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Product Smoke Evidence</w:t></w:r></w:p>
    <w:p><w:r><w:t>{escape(marker)}. The approved warranty period is three years.</w:t></w:r></w:p>
    <w:sectPr/>
  </w:body>
</w:document>"""
    return _deterministic_zip(
        {
            "[Content_Types].xml": content_types,
            "_rels/.rels": relationships,
            "word/_rels/document.xml.rels": document_relationships,
            "word/document.xml": document,
            "word/styles.xml": styles,
        }
    )


def _pdf_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _pdf_fixture(marker: str) -> bytes:
    text = _pdf_escape(f"{marker}. The approved PDF warranty period is eleven months.")
    stream = f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode("ascii")
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        f"<< /Length {len(stream)} >>\nstream\n".encode("ascii")
        + stream
        + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    )
    output = io.BytesIO()
    output.write(b"%PDF-1.4\n%AIBox\n")
    offsets = [0]
    for object_number, payload in enumerate(objects, start=1):
        offsets.append(output.tell())
        output.write(f"{object_number} 0 obj\n".encode("ascii"))
        output.write(payload)
        output.write(b"\nendobj\n")
    xref_offset = output.tell()
    output.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    output.write(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.write(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.write(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode("ascii")
    )
    return output.getvalue()


def _xlsx_fixture(marker: str) -> bytes:
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>"""
    root_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""
    workbook = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets><sheet name="Demo Evidence" sheetId="1" r:id="rId1"/></sheets>
</workbook>"""
    workbook_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>"""
    sheet = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <sheetData>
    <row r="1"><c r="A1" t="inlineStr"><is><t>Marker</t></is></c><c r="B1" t="inlineStr"><is><t>Approved term</t></is></c></row>
    <row r="2"><c r="A2" t="inlineStr"><is><t>{escape(marker)}</t></is></c><c r="B2" t="inlineStr"><is><t>twenty two months</t></is></c></row>
  </sheetData>
</worksheet>"""
    return _deterministic_zip(
        {
            "[Content_Types].xml": content_types,
            "_rels/.rels": root_rels,
            "xl/_rels/workbook.xml.rels": workbook_rels,
            "xl/workbook.xml": workbook,
            "xl/worksheets/sheet1.xml": sheet,
        }
    )


def _pptx_fixture(marker: str) -> bytes:
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>
  <Override PartName="/ppt/slides/slide1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>
</Types>"""
    root_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>
</Relationships>"""
    presentation = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst>
  <p:sldSz cx="9144000" cy="6858000" type="screen4x3"/>
  <p:notesSz cx="6858000" cy="9144000"/>
</p:presentation>"""
    presentation_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>
</Relationships>"""
    slide = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:cSld><p:spTree>
    <p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>
    <p:sp><p:nvSpPr><p:cNvPr id="2" name="Demo Evidence"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:spPr/>
      <p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:rPr lang="en-US"/><a:t>{escape(marker)}. The approved slide term is thirty three months.</a:t></a:r><a:endParaRPr lang="en-US"/></a:p></p:txBody>
    </p:sp>
  </p:spTree></p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>
</p:sld>"""
    return _deterministic_zip(
        {
            "[Content_Types].xml": content_types,
            "_rels/.rels": root_rels,
            "ppt/_rels/presentation.xml.rels": presentation_rels,
            "ppt/presentation.xml": presentation,
            "ppt/slides/slide1.xml": slide,
        }
    )


def build_demo_fixtures(marker: str) -> dict[str, bytes]:
    if not isinstance(marker, str) or not marker.strip():
        raise ProductSmokeError("demo marker is unavailable")
    normalized = marker.strip()
    return {
        "PDF": _pdf_fixture(f"{normalized} pdf"),
        "DOCX": _docx_fixture(f"{normalized} docx"),
        "XLSX": _xlsx_fixture(f"{normalized} xlsx"),
        "PPTX": _pptx_fixture(f"{normalized} pptx"),
    }


def _canonical_utc_seconds(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ProductSmokeError("receipt timestamp must be timezone aware")
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def build_demo_receipt(
    *,
    source_commit_sha: str,
    started_at: datetime,
    finished_at: datetime,
    duration_seconds: int,
    format_results: Mapping[str, str],
    gates: Mapping[str, str],
    runtime: str = "DIFY",
    runtime_version: str = "1.17.0",
) -> dict[str, object]:
    if _SOURCE_COMMIT_PATTERN.fullmatch(source_commit_sha) is None:
        raise ProductSmokeError("source commit must be exact lowercase SHA-1")
    if not isinstance(duration_seconds, int) or duration_seconds < 0:
        raise ProductSmokeError("duration must be a nonnegative integer")
    if runtime != "DIFY":
        raise ProductSmokeError("runtime must be DIFY")
    if runtime_version != "1.17.0":
        raise ProductSmokeError("runtime version must be 1.17.0")
    if set(format_results) != set(_FORMAT_ORDER):
        raise ProductSmokeError("receipt requires exactly four formats")
    if any(format_results[name] != "PASS" for name in _FORMAT_ORDER):
        raise ProductSmokeError("all formats must pass")
    if set(gates) != _DEMO_GATE_NAMES:
        raise ProductSmokeError("receipt requires the exact gate set")
    if any(gates[name] != "PASS" for name in _DEMO_GATE_NAMES):
        raise ProductSmokeError("all gates must pass")

    receipt: dict[str, object] = {
        "format": "AI_BOX_DEMO_UPLOAD_RECEIPT",
        "version": 1,
        "plan_item": "DEMO-UPLOAD",
        "status": "PASS",
        "source_commit_sha": source_commit_sha,
        "deployment_mode": "CUSTOMER_OWNED_CLOUD_PRIVATE",
        "formats": {name: format_results[name] for name in sorted(_FORMAT_ORDER)},
        **{name: gates[name] for name in sorted(_DEMO_GATE_NAMES)},
        "runtime": runtime,
        "runtime_version": runtime_version,
        "started_at": _canonical_utc_seconds(started_at),
        "finished_at": _canonical_utc_seconds(finished_at),
        "duration_seconds": duration_seconds,
    }
    return receipt


def canonical_demo_receipt(receipt: Mapping[str, object]) -> str:
    return json.dumps(
        dict(receipt),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )


def _identity(subject: str) -> ExternalIdentity:
    return ExternalIdentity(
        provider="KEYCLOAK",
        issuer="https://identity.example.invalid/realms/aibox-smoke",
        subject=subject,
        username=subject,
        email=None,
        assurance="STANDARD",
    )


def _console(base_url: str) -> tuple[DifyConsoleBootstrapClient, SecretStr]:
    raw_password = os.environ.get("DIFY_SMOKE_ADMIN_PASSWORD", "").strip()
    if len(raw_password) < 32:
        raise ProductSmokeError("DIFY_SMOKE_ADMIN_PASSWORD is unavailable")
    password = SecretStr(raw_password)
    console = DifyConsoleBootstrapClient(
        base_url=base_url,
        runtime_version="1.17.0",
    )
    try:
        console.setup_owner(
            email=_DIFY_ADMIN_EMAIL,
            display_name="AI Box Runtime Smoke",
            password=password,
        )
    except RuntimeAdapterError as exc:
        if exc.code is not RuntimeAdapterErrorCode.REJECTED:
            raise
    console.login(_DIFY_ADMIN_EMAIL, password)
    return console, console.ensure_dataset_service_token()


def _context(
    *,
    tenant: Tenant,
    user: User,
    membership: TenantMembership,
) -> AIBoxIdentityContext:
    return AIBoxIdentityContext(
        external_identity=_identity(f"smoke-{membership.membership_id}"),
        user=user,
        membership=membership,
        tenant=tenant,
        roles=[],
    )


@dataclass(frozen=True)
class _DemoTarget:
    tenant_id: uuid.UUID
    deployment_id: uuid.UUID


@dataclass(frozen=True)
class _ReadyEvidence:
    mapping_id: uuid.UUID
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    evidence: tuple[tuple[dict[str, object], str], ...]


@dataclass(frozen=True)
class _HistoricalCitationSnapshot:
    citation_id: uuid.UUID
    message_id: uuid.UUID
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    locator_json: dict[str, object]
    display_snapshot_json: dict[str, object]
    source_snapshot_json: dict[str, object]


@dataclass(frozen=True)
class _HistoricalOriginalProof:
    knowledge_base_id: uuid.UUID
    document_id: uuid.UUID
    document_version_id: uuid.UUID
    uploaded_file_id: uuid.UUID
    storage_key: str
    profile: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class _FixtureCandidate:
    knowledge_base_id: uuid.UUID
    created_at: datetime
    kind: str
    binding_id: uuid.UUID
    credential_ref: uuid.UUID
    runtime_generation_id: str
    runtime_dataset_id: str
    ownership_fingerprint: tuple[object, ...] = ()
    requires_document_cleanup: bool = False
    historical_original_proof: _HistoricalOriginalProof | None = None


@dataclass(frozen=True)
class _FixtureInventory:
    active_kb_count: int
    canonical_candidates: tuple[_FixtureCandidate, ...]
    product_survivor_candidates: tuple[_FixtureCandidate, ...]
    legacy_owned_candidates: tuple[_FixtureCandidate, ...]
    unowned_active_count: int
    tenant_source_count: int = 0
    credential_reference_fingerprint: tuple[
        tuple[str, tuple[tuple[str, str, str, str, str], ...]], ...
    ] = ()


@dataclass(frozen=True)
class _FixtureRemediation:
    survivor_knowledge_base_id: uuid.UUID
    survivor_kind: str
    survivor_fingerprint_sha256: str
    retired_root_count: int
    retiring_runtime_dataset_orphan_count: int = 0
    retiring_runtime_dataset_probe_sha256: str | None = None
    document_cleanup_target_count: int = 0


@dataclass(frozen=True)
class _RetiringDatasetProbe:
    knowledge_base_id: uuid.UUID
    candidate_kind: str
    ownership_fingerprint_sha256: str
    binding_id: uuid.UUID
    credential_ref: uuid.UUID
    runtime_generation_id: str
    runtime_dataset_id: str
    disposition: str


@dataclass(frozen=True)
class _HistoricalFixtureCleanupTarget:
    knowledge_base_id: uuid.UUID
    document_id: uuid.UUID
    uploader_user_id: uuid.UUID
    uploader_membership_id: uuid.UUID
    expected_ownership_fingerprint: tuple[object, ...]
    historical_original_proof: _HistoricalOriginalProof


@dataclass
class _CapturedDocumentCleanupDispatcher:
    tenant_id: uuid.UUID
    document_id: uuid.UUID
    payload: DocumentCleanupJobPayload | None = None

    def enqueue_document_cleanup(self, payload: DocumentCleanupJobPayload) -> bool:
        if (
            self.payload is not None
            or payload.tenant_id != self.tenant_id
            or payload.document_id != self.document_id
        ):
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
        self.payload = payload
        return True


@dataclass(frozen=True)
class _DemoUploadFixture:
    tenant: Tenant
    knowledge_base: KnowledgeBase
    binding: KnowledgeRuntimeBinding
    uploader: User
    uploader_membership: TenantMembership
    denied_user: User
    denied_membership: TenantMembership


@dataclass(frozen=True)
class _FixtureSurvivorValidation:
    inventory: _FixtureInventory
    knowledge_base_id: uuid.UUID
    survivor_kind: str
    survivor_fingerprint: tuple[object, ...]
    survivor_fingerprint_sha256: str
    binding_id: uuid.UUID
    credential_ref: uuid.UUID
    runtime_generation_id: str
    runtime_dataset_id: str
    retiring_dataset_probes: tuple[_RetiringDatasetProbe, ...] = ()
    retiring_dataset_probe_sha256: str | None = None


def _is_legacy_kb_name(value: object) -> bool:
    return isinstance(value, str) and _LEGACY_KB_NAME_PATTERN.fullmatch(value) is not None


def _canonical_fixture_inventory(
    *,
    active_kb_count: int,
    canonical_candidate_count: int,
    product_survivor_candidates: tuple[_FixtureCandidate, ...],
    legacy_owned_candidates: tuple[_FixtureCandidate, ...],
    unowned_active_count: int,
) -> str:
    payload = {
        "format": "AI_BOX_DEMO_UPLOAD_FIXTURE_INVENTORY",
        "version": 2,
        "active_kb_count": active_kb_count,
        "canonical_candidate_count": canonical_candidate_count,
        "product_survivor_candidate_count": len(product_survivor_candidates),
        "product_survivors": [
            {
                "kind": candidate.kind,
                "knowledge_base_id": str(candidate.knowledge_base_id),
                "fingerprint_sha256": _fingerprint_sha256(
                    candidate.ownership_fingerprint
                ),
            }
            for candidate in product_survivor_candidates
        ],
        "legacy_owned_candidate_count": len(legacy_owned_candidates),
        "unowned_active_count": unowned_active_count,
        "legacy_owned_candidates": [
            {
                "knowledge_base_id": str(candidate.knowledge_base_id),
                "created_at": _canonical_utc_seconds(candidate.created_at),
                "kind": candidate.kind,
            }
            for candidate in legacy_owned_candidates
        ],
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _canonical_fixture_remediation(
    *,
    remediation: _FixtureRemediation,
    recovery_point_receipt_sha256: str,
) -> str:
    if _SHA256_PATTERN.fullmatch(recovery_point_receipt_sha256) is None:
        raise ProductSmokeError("recovery point receipt must be exact lowercase SHA-256")
    payload = {
        "format": "AI_BOX_DEMO_UPLOAD_FIXTURE_REMEDIATION",
        "version": 3,
        "status": "PASS",
        "survivor_kind": remediation.survivor_kind,
        "survivor_knowledge_base_id": str(remediation.survivor_knowledge_base_id),
        "survivor_fingerprint_sha256": remediation.survivor_fingerprint_sha256,
        "retired_root_count": remediation.retired_root_count,
        "recovery_point_receipt_sha256": recovery_point_receipt_sha256,
    }
    if remediation.retiring_runtime_dataset_orphan_count:
        if (
            remediation.retiring_runtime_dataset_orphan_count != 8
            or remediation.document_cleanup_target_count != 0
            or remediation.retiring_runtime_dataset_probe_sha256 is None
            or _SHA256_PATTERN.fullmatch(
                remediation.retiring_runtime_dataset_probe_sha256
            )
            is None
        ):
            raise ProductSmokeError("invalid runtime orphan remediation evidence")
        payload.update(
            {
                "retiring_runtime_dataset_disposition": _EXACT_NOT_FOUND_ORPHAN,
                "retiring_runtime_dataset_orphan_count": (
                    remediation.retiring_runtime_dataset_orphan_count
                ),
                "retiring_runtime_dataset_probe_sha256": (
                    remediation.retiring_runtime_dataset_probe_sha256
                ),
                "document_cleanup_target_count": (
                    remediation.document_cleanup_target_count
                ),
            }
        )
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _fingerprint_sha256(fingerprint: tuple[object, ...]) -> str:
    canonical = json.dumps(
        fingerprint,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _retiring_dataset_probe_sha256(
    probes: tuple[_RetiringDatasetProbe, ...],
) -> str:
    return _fingerprint_sha256(
        tuple(
            (
                str(probe.knowledge_base_id),
                probe.candidate_kind,
                probe.ownership_fingerprint_sha256,
                str(probe.binding_id),
                str(probe.credential_ref),
                probe.runtime_generation_id,
                probe.runtime_dataset_id,
                probe.disposition,
            )
            for probe in probes
        )
    )


def _exact_product_orphan_candidates(
    inventory: _FixtureInventory,
    survivor: _FixtureCandidate,
) -> tuple[_FixtureCandidate, ...] | None:
    candidates = tuple(
        candidate
        for candidate in inventory.legacy_owned_candidates
        if candidate.knowledge_base_id != survivor.knowledge_base_id
    )
    if (
        survivor.kind != "PRODUCT_SOURCE_SURVIVOR_NAS_SMB_V1"
        or inventory.active_kb_count != 9
        or inventory.tenant_source_count != 1
        or len(inventory.product_survivor_candidates) != 1
        or inventory.canonical_candidates
        or len(candidates) != 8
        or inventory.unowned_active_count != 0
        or any(
            candidate.kind not in _FOUR_FORMAT_ORPHAN_KINDS
            or candidate.requires_document_cleanup
            for candidate in candidates
        )
    ):
        return None
    return candidates


def _expected_retiring_dataset_probes(
    candidates: tuple[_FixtureCandidate, ...],
) -> tuple[_RetiringDatasetProbe, ...]:
    return tuple(
        _RetiringDatasetProbe(
            knowledge_base_id=candidate.knowledge_base_id,
            candidate_kind=candidate.kind,
            ownership_fingerprint_sha256=_fingerprint_sha256(
                candidate.ownership_fingerprint
            ),
            binding_id=candidate.binding_id,
            credential_ref=candidate.credential_ref,
            runtime_generation_id=candidate.runtime_generation_id,
            runtime_dataset_id=candidate.runtime_dataset_id,
            disposition=_EXACT_NOT_FOUND_ORPHAN,
        )
        for candidate in candidates
    )


def _active_dify_binding_and_credential(db, *, tenant_id: uuid.UUID, knowledge_base_id: uuid.UUID):
    bindings = tuple(
        db.scalars(
            select(KnowledgeRuntimeBinding).where(
                KnowledgeRuntimeBinding.tenant_id == tenant_id,
                KnowledgeRuntimeBinding.knowledge_base_id == knowledge_base_id,
                KnowledgeRuntimeBinding.runtime_type == "DIFY",
                KnowledgeRuntimeBinding.status == "ACTIVE",
            )
        )
    )
    if len(bindings) != 1:
        return None
    binding = bindings[0]
    if binding.credential_ref is None or binding.runtime_dataset_id is None:
        return None
    credential = db.execute(
        select(
            secret_records.c.secret_id,
            secret_records.c.tenant_id,
            secret_records.c.secret_type,
            secret_records.c.status,
        ).where(
            secret_records.c.secret_id == binding.credential_ref,
            secret_records.c.tenant_id == tenant_id,
        )
    ).one_or_none()
    if (
        credential is None
        or credential.secret_type != "DIFY_DATASET_SERVICE_TOKEN"
        or credential.status != "ACTIVE"
    ):
        return None
    return binding


def _fixture_creator_fingerprint(
    db,
    *,
    tenant_id: uuid.UUID,
    membership_id: uuid.UUID,
    display_name: str,
) -> tuple[object, ...] | None:
    match = db.execute(
        select(User, TenantMembership)
        .join(TenantMembership, TenantMembership.user_id == User.user_id)
        .where(
            TenantMembership.tenant_id == tenant_id,
            TenantMembership.membership_id == membership_id,
        )
    ).one_or_none()
    if match is None:
        return None
    user, membership = match
    if (
        user.primary_display_name != display_name
        or user.status != "ACTIVE"
        or membership.membership_status != "ACTIVE"
    ):
        return None
    return (
        str(user.user_id),
        user.status,
        str(membership.membership_id),
        membership.membership_status,
    )


def _document_rows_fingerprint(
    db,
    *,
    tenant_id: uuid.UUID,
    knowledge_base_id: uuid.UUID,
) -> tuple[
    tuple[Document, ...],
    tuple[DocumentVersion, ...],
    tuple[UploadedFile, ...],
    tuple[KnowledgeRuntimeMapping, ...],
]:
    documents = tuple(
        db.scalars(
            select(Document)
            .where(
                Document.tenant_id == tenant_id,
                Document.knowledge_base_id == knowledge_base_id,
            )
            .order_by(Document.document_id)
        )
    )
    document_ids = tuple(document.document_id for document in documents)
    if not document_ids:
        return documents, (), (), ()
    versions = tuple(
        db.scalars(
            select(DocumentVersion)
            .where(DocumentVersion.document_id.in_(document_ids))
            .order_by(DocumentVersion.document_id, DocumentVersion.version_number)
        )
    )
    uploaded = tuple(
        db.scalars(
            select(UploadedFile)
            .where(
                UploadedFile.tenant_id == tenant_id,
                UploadedFile.document_id.in_(document_ids),
            )
            .order_by(UploadedFile.document_id, UploadedFile.document_version_id)
        )
    )
    mappings = tuple(
        db.scalars(
            select(KnowledgeRuntimeMapping)
            .where(
                KnowledgeRuntimeMapping.tenant_id == tenant_id,
                KnowledgeRuntimeMapping.knowledge_base_id == knowledge_base_id,
                KnowledgeRuntimeMapping.document_id.in_(document_ids),
            )
            .order_by(
                KnowledgeRuntimeMapping.document_id,
                KnowledgeRuntimeMapping.document_version_id,
                KnowledgeRuntimeMapping.mapping_id,
            )
        )
    )
    return documents, versions, uploaded, mappings


def _read_bounded_original(
    file_store: OriginalFileStore,
    *,
    storage_key: str,
) -> bytes | None:
    try:
        with file_store.open(storage_key) as original:
            payload = original.read(_HISTORICAL_PRODUCT_SMOKE_MAX_BYTES + 1)
    except (OSError, OriginalFileStoreError):
        return None
    if not isinstance(payload, bytes) or len(payload) > _HISTORICAL_PRODUCT_SMOKE_MAX_BYTES:
        return None
    return payload


def _matches_historical_product_smoke_v0(payload: bytes) -> bool:
    try:
        with zipfile.ZipFile(io.BytesIO(payload), "r") as archive:
            members = archive.infolist()
            names = [member.filename for member in members]
            if (
                len(names) != len(set(names))
                or set(names) != set(_HISTORICAL_PRODUCT_SMOKE_V0_PARTS)
                or any(
                    member.is_dir()
                    or member.flag_bits & 0x1
                    or member.file_size
                    != len(
                        _HISTORICAL_PRODUCT_SMOKE_V0_PARTS[member.filename].encode(
                            "utf-8"
                        )
                    )
                    for member in members
                )
            ):
                return False
            return all(
                archive.read(member)
                == _HISTORICAL_PRODUCT_SMOKE_V0_PARTS[member.filename].encode(
                    "utf-8"
                )
                for member in members
            )
    except (KeyError, OSError, RuntimeError, UnicodeError, zipfile.BadZipFile):
        return False


def _historical_product_original_proof(
    *,
    knowledge_base_id: uuid.UUID,
    document: Document,
    version: DocumentVersion,
    upload: UploadedFile,
    cleanup_state: str,
    file_store: OriginalFileStore | None,
    captured_proof: _HistoricalOriginalProof | None,
) -> _HistoricalOriginalProof | None:
    if upload.mime_type != _HISTORICAL_PRODUCT_SMOKE_MIME:
        return None
    expected_v1 = _docx_fixture(_MARKER)
    expected_v1_sha256 = hashlib.sha256(expected_v1).hexdigest()
    if cleanup_state == "POST_CLEANUP":
        if (
            upload.size_bytes == len(expected_v1)
            and upload.sha256 == expected_v1_sha256
            and version.content_hash == expected_v1_sha256
        ):
            return _HistoricalOriginalProof(
                knowledge_base_id=knowledge_base_id,
                document_id=document.document_id,
                document_version_id=version.document_version_id,
                uploaded_file_id=upload.uploaded_file_id,
                storage_key=upload.storage_key,
                profile="LEGACY_PRODUCT_MANUAL_UPLOAD_ORIGINAL_V1",
                size_bytes=upload.size_bytes,
                sha256=upload.sha256,
            )
        if (
            captured_proof is None
            or captured_proof.profile != "LEGACY_PRODUCT_MANUAL_UPLOAD_ORIGINAL_V0"
            or captured_proof.knowledge_base_id != knowledge_base_id
            or captured_proof.document_id != document.document_id
            or captured_proof.document_version_id != version.document_version_id
            or captured_proof.uploaded_file_id != upload.uploaded_file_id
            or captured_proof.storage_key != upload.storage_key
            or captured_proof.size_bytes != upload.size_bytes
            or captured_proof.sha256 != upload.sha256
            or version.content_hash != captured_proof.sha256
        ):
            return None
        return captured_proof
    if file_store is None or upload.size_bytes > _HISTORICAL_PRODUCT_SMOKE_MAX_BYTES:
        return None
    payload = _read_bounded_original(file_store, storage_key=upload.storage_key)
    if payload is None:
        return None
    actual_sha256 = hashlib.sha256(payload).hexdigest()
    if (
        len(payload) != upload.size_bytes
        or actual_sha256 != upload.sha256
        or version.content_hash != actual_sha256
    ):
        return None
    if payload == expected_v1:
        profile = "LEGACY_PRODUCT_MANUAL_UPLOAD_ORIGINAL_V1"
    elif _matches_historical_product_smoke_v0(payload):
        profile = "LEGACY_PRODUCT_MANUAL_UPLOAD_ORIGINAL_V0"
    else:
        return None
    proof = _HistoricalOriginalProof(
        knowledge_base_id=knowledge_base_id,
        document_id=document.document_id,
        document_version_id=version.document_version_id,
        uploaded_file_id=upload.uploaded_file_id,
        storage_key=upload.storage_key,
        profile=profile,
        size_bytes=len(payload),
        sha256=actual_sha256,
    )
    if captured_proof is not None and proof != captured_proof:
        return None
    return proof


def _legacy_four_format_fingerprint(
    db,
    *,
    tenant_id: uuid.UUID,
    knowledge_base_id: uuid.UUID,
    binding: KnowledgeRuntimeBinding,
) -> tuple[object, ...] | None:
    source_count = db.scalar(
        select(func.count())
        .select_from(KnowledgeSource)
        .where(
            KnowledgeSource.tenant_id == tenant_id,
            KnowledgeSource.knowledge_base_id == knowledge_base_id,
        )
    )
    if source_count != 0:
        return None
    documents, versions, uploaded, mappings = _document_rows_fingerprint(
        db,
        tenant_id=tenant_id,
        knowledge_base_id=knowledge_base_id,
    )
    if (
        len(documents) != len(_SMOKE_DOCUMENT_TITLES)
        or {document.title for document in documents} != _SMOKE_DOCUMENT_TITLES
    ):
        return None
    if any(
        document.source_id is not None
        or document.title not in _SMOKE_DOCUMENT_TITLES
        or document.lifecycle_status != "DELETED"
        or document.active_document_version_id is not None
        or document.created_by_membership_id is None
        for document in documents
    ):
        return None
    creator_ids = {document.created_by_membership_id for document in documents}
    if len(creator_ids) != 1:
        return None
    creators = tuple(
        db.execute(
            select(TenantMembership, User)
            .join(User, User.user_id == TenantMembership.user_id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.membership_id.in_(creator_ids),
            )
        )
    )
    if len(creators) != 1:
        return None
    creator_membership, creator_user = creators[0]
    if (
        creator_user.primary_display_name != "Demo Upload Uploader"
        or creator_user.status != "ACTIVE"
        or creator_membership.membership_status != "ACTIVE"
    ):
        return None
    version_ids = {version.document_version_id for version in versions}
    uploaded_by_version = {row.document_version_id: row for row in uploaded}
    mappings_by_version = {mapping.document_version_id: mapping for mapping in mappings}
    if (
        len(uploaded_by_version) != len(uploaded)
        or len(mappings_by_version) != len(mappings)
        or {row.document_version_id for row in uploaded} != version_ids
        or {mapping.document_version_id for mapping in mappings} != version_ids
        or any(row.deleted_at is None for row in uploaded)
        or any(mapping.status != "RETIRED" for mapping in mappings)
    ):
        return None
    success_profile = (
        len(versions) == 5
        and len(uploaded) == 5
        and len(mappings) == 5
        and all(version.readiness_status == "READY" for version in versions)
        and {row.original_filename for row in uploaded} == _SMOKE_UPLOAD_FILENAMES
    )
    failure_profile = False
    if (
        len(versions) == 4
        and len(uploaded) == 4
        and len(mappings) == 4
        and {row.original_filename for row in uploaded}
        == _SMOKE_INITIAL_UPLOAD_FILENAMES
        and all(version.version_number == 1 for version in versions)
    ):
        documents_by_id = {document.document_id: document for document in documents}
        version_by_document = {version.document_id: version for version in versions}
        failure_profile = len(version_by_document) == 4
        for document_id, document in documents_by_id.items():
            version = version_by_document.get(document_id)
            if version is None:
                failure_profile = False
                break
            upload = uploaded_by_version.get(version.document_version_id)
            mapping = mappings_by_version.get(version.document_version_id)
            expected_filename = _SMOKE_INITIAL_UPLOAD_BY_TITLE.get(document.title)
            expected_mime = _SMOKE_INITIAL_MIME_BY_TITLE.get(document.title)
            if (
                upload is None
                or mapping is None
                or upload.document_id != document_id
                or mapping.document_id != document_id
                or upload.original_filename != expected_filename
                or upload.mime_type != expected_mime
                or upload.size_bytes <= 0
                or _SHA256_PATTERN.fullmatch(upload.sha256) is None
                or upload.sha256 != version.content_hash
                or mapping.runtime_type != "DIFY"
                or mapping.runtime_generation_id != binding.runtime_generation_id
                or mapping.runtime_dataset_id != binding.runtime_dataset_id
            ):
                failure_profile = False
                break
            if document.title == "Demo PDF Evidence":
                if (
                    version.readiness_status != "FAILED"
                    or mapping.last_error != "NORMALIZER:CONVERSION_FAILED"
                    or mapping.runtime_document_id is not None
                ):
                    failure_profile = False
                    break
            elif (
                version.readiness_status != "READY"
                or mapping.last_error is not None
                or mapping.runtime_document_id is None
            ):
                failure_profile = False
                break
    if not success_profile and not failure_profile:
        return None
    profile = (
        "LEGACY_FOUR_FORMAT_V1"
        if success_profile
        else "LEGACY_FOUR_FORMAT_V1_PDF_CONVERSION_FAILED"
    )
    return (
        profile,
        str(creator_user.user_id),
        str(creator_membership.membership_id),
        tuple(
            (
                str(document.document_id),
                document.title,
                document.lifecycle_status,
                str(document.created_by_membership_id),
            )
            for document in documents
        ),
        tuple(
            (
                str(version.document_version_id),
                str(version.document_id),
                version.version_number,
                version.readiness_status,
                version.content_hash,
            )
            for version in versions
        ),
        tuple(
            (
                str(row.uploaded_file_id),
                str(row.document_id),
                str(row.document_version_id),
                row.original_filename,
                row.sha256,
                _canonical_utc_seconds(row.deleted_at),
            )
            for row in uploaded
            if row.deleted_at is not None
        ),
        tuple(
            (
                str(mapping.mapping_id),
                str(mapping.document_id),
                str(mapping.document_version_id),
                mapping.status,
                mapping.runtime_type,
                mapping.runtime_generation_id,
                mapping.runtime_dataset_id,
                mapping.runtime_document_id,
            )
            for mapping in mappings
        ),
    )


def _historical_product_smoke_fingerprint(
    db,
    *,
    tenant_id: uuid.UUID,
    knowledge_base_id: uuid.UUID,
    binding: KnowledgeRuntimeBinding,
    file_store: OriginalFileStore | None,
    captured_original_proof: _HistoricalOriginalProof | None,
) -> tuple[tuple[object, ...], bool, _HistoricalOriginalProof] | None:
    source_count = db.scalar(
        select(func.count())
        .select_from(KnowledgeSource)
        .where(
            KnowledgeSource.tenant_id == tenant_id,
            KnowledgeSource.knowledge_base_id == knowledge_base_id,
        )
    )
    if source_count != 0:
        return None
    documents, versions, uploaded, mappings = _document_rows_fingerprint(
        db,
        tenant_id=tenant_id,
        knowledge_base_id=knowledge_base_id,
    )
    if len(documents) != 1 or len(versions) != 1 or len(uploaded) != 1 or len(mappings) != 1:
        return None
    document = documents[0]
    version = versions[0]
    upload = uploaded[0]
    mapping = mappings[0]
    if document.created_by_membership_id is None:
        return None
    uploader = _fixture_creator_fingerprint(
        db,
        tenant_id=tenant_id,
        membership_id=document.created_by_membership_id,
        display_name=_HISTORICAL_PRODUCT_SMOKE_UPLOADER_NAME,
    )
    if uploader is None:
        return None
    acls = tuple(
        db.scalars(
            select(KnowledgeAclEntry)
            .where(
                KnowledgeAclEntry.tenant_id == tenant_id,
                KnowledgeAclEntry.knowledge_base_id == knowledge_base_id,
                KnowledgeAclEntry.document_id == document.document_id,
            )
            .order_by(KnowledgeAclEntry.acl_entry_id)
        )
    )
    if len(acls) != 1:
        return None
    acl = acls[0]
    if (
        acl.subject_type != "MEMBERSHIP"
        or acl.membership_id != document.created_by_membership_id
        or acl.department_id is not None
        or acl.role_id is not None
        or acl.status != "ACTIVE"
        or acl.created_by_membership_id != document.created_by_membership_id
        or acl.revoked_at is not None
    ):
        return None
    if (
        document.title != _HISTORICAL_PRODUCT_SMOKE_TITLE
        or document.source_id is not None
        or version.document_id != document.document_id
        or version.version_number != 1
        or version.readiness_status != "READY"
        or upload.document_id != document.document_id
        or upload.document_version_id != version.document_version_id
        or upload.original_filename != _HISTORICAL_PRODUCT_SMOKE_FILENAME
        or mapping.document_id != document.document_id
        or mapping.document_version_id != version.document_version_id
        or mapping.runtime_type != "DIFY"
        or mapping.runtime_generation_id != binding.runtime_generation_id
        or mapping.runtime_dataset_id != binding.runtime_dataset_id
        or mapping.runtime_document_id is None
    ):
        return None
    pre_cleanup = (
        document.lifecycle_status == "ACTIVE"
        and document.active_document_version_id == version.document_version_id
        and upload.deleted_at is None
        and mapping.status == "READY"
    )
    cleanup_in_progress = (
        document.lifecycle_status == "DELETING"
        and document.active_document_version_id is None
        and upload.deleted_at is None
        and mapping.status == "READY"
    )
    post_cleanup = (
        document.lifecycle_status == "DELETED"
        and document.active_document_version_id is None
        and upload.deleted_at is not None
        and mapping.status == "RETIRED"
    )
    cleanup_state = (
        "PRE_CLEANUP"
        if pre_cleanup
        else "CLEANUP_IN_PROGRESS"
        if cleanup_in_progress
        else "POST_CLEANUP"
        if post_cleanup
        else None
    )
    if cleanup_state is None:
        return None
    original_proof = _historical_product_original_proof(
        knowledge_base_id=knowledge_base_id,
        document=document,
        version=version,
        upload=upload,
        cleanup_state=cleanup_state,
        file_store=file_store,
        captured_proof=captured_original_proof,
    )
    if original_proof is None:
        return None
    return (
        (
            "LEGACY_PRODUCT_MANUAL_UPLOAD_V1",
            uploader,
            (
                str(acl.acl_entry_id),
                str(acl.tenant_id),
                str(acl.knowledge_base_id),
                str(acl.document_id),
                acl.subject_type,
                str(acl.membership_id),
                acl.status,
                str(acl.created_by_membership_id),
            ),
            (
                str(document.document_id),
                document.title,
                str(document.created_by_membership_id),
            ),
            (
                str(version.document_version_id),
                str(version.document_id),
                version.version_number,
                version.readiness_status,
                version.content_hash,
            ),
            (
                str(upload.uploaded_file_id),
                str(upload.document_id),
                str(upload.document_version_id),
                upload.original_filename,
                upload.mime_type,
                upload.size_bytes,
                upload.sha256,
                upload.storage_key,
                original_proof.profile,
            ),
            (
                str(mapping.mapping_id),
                str(mapping.document_id),
                str(mapping.document_version_id),
                mapping.runtime_type,
                mapping.runtime_generation_id,
                mapping.runtime_dataset_id,
                mapping.runtime_document_id,
            ),
            cleanup_state,
        ),
        cleanup_state != "POST_CLEANUP",
        original_proof,
    )


def _fixture_root_ownership(
    db,
    *,
    tenant_id: uuid.UUID,
    knowledge_base: KnowledgeBase,
    file_store: OriginalFileStore | None = None,
    historical_original_proofs: Mapping[
        uuid.UUID, _HistoricalOriginalProof
    ] | None = None,
) -> tuple[
    str,
    tuple[object, ...],
    KnowledgeRuntimeBinding,
    bool,
    _HistoricalOriginalProof | None,
] | None:
    canonical = knowledge_base.name == _CANONICAL_KB_NAME
    legacy_four_format = _is_legacy_kb_name(knowledge_base.name)
    historical_product_smoke = knowledge_base.name == _HISTORICAL_PRODUCT_SMOKE_KB_NAME
    if not canonical and not legacy_four_format and not historical_product_smoke:
        return None
    if knowledge_base.default_acl_scope != "PRIVATE_TO_CREATOR":
        return None
    binding = _active_dify_binding_and_credential(
        db,
        tenant_id=tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
    )
    if binding is None:
        return None
    if canonical:
        return "CANONICAL_OWNED", ("CANONICAL_OWNED",), binding, False, None
    if legacy_four_format:
        fingerprint = _legacy_four_format_fingerprint(
            db,
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base.knowledge_base_id,
            binding=binding,
        )
        if fingerprint is None:
            return None
        return str(fingerprint[0]), fingerprint, binding, False, None
    historical = _historical_product_smoke_fingerprint(
        db,
        tenant_id=tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
        binding=binding,
        file_store=file_store,
        captured_original_proof=(historical_original_proofs or {}).get(
            knowledge_base.knowledge_base_id
        ),
    )
    if historical is None:
        return None
    fingerprint, requires_document_cleanup, original_proof = historical
    return (
        "LEGACY_PRODUCT_MANUAL_UPLOAD_V1",
        fingerprint,
        binding,
        requires_document_cleanup,
        original_proof,
    )


def _fixture_root_is_owned(
    db,
    *,
    tenant_id: uuid.UUID,
    knowledge_base: KnowledgeBase,
    file_store: OriginalFileStore | None = None,
    historical_original_proofs: Mapping[
        uuid.UUID, _HistoricalOriginalProof
    ] | None = None,
) -> bool:
    return _fixture_root_ownership(
        db,
        tenant_id=tenant_id,
        knowledge_base=knowledge_base,
        file_store=file_store,
        historical_original_proofs=historical_original_proofs,
    ) is not None


def _json_fingerprint(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )


def _product_source_survivor_fingerprint(
    db,
    *,
    tenant_id: uuid.UUID,
    knowledge_base: KnowledgeBase,
    source_override: KnowledgeSource | None = None,
) -> tuple[tuple[object, ...], KnowledgeRuntimeBinding] | None:
    """Recognize the exact NAS product-source fixture graph.

    This fingerprint authorizes preservation only. The exact generation and
    lifecycle checks stop fixture maintenance for review after any NAS sync or
    graph drift.
    """

    sources = tuple(
        db.scalars(
            select(KnowledgeSource)
            .where(KnowledgeSource.tenant_id == tenant_id)
            .order_by(KnowledgeSource.source_id)
        )
    )
    if source_override is None:
        if len(sources) != 1:
            return None
        source = sources[0]
    else:
        matching_sources = tuple(
            source
            for source in sources
            if source.source_id == source_override.source_id
        )
        if len(matching_sources) != 1:
            return None
        source = matching_sources[0]
    if (
        knowledge_base.tenant_id != tenant_id
        or knowledge_base.status != "ACTIVE"
        or source.knowledge_base_id != knowledge_base.knowledge_base_id
        or source.source_type != "NAS_SMB"
        or source.source_name != "NAS / SMB"
        or source.health_status != "HEALTHY"
        or source.freshness_status != "CURRENT"
    ):
        return None
    try:
        source_credential_ref = uuid.UUID(str(source.credential_ref))
    except (ValueError, TypeError, AttributeError):
        return None
    source_credential = db.execute(
        select(
            secret_records.c.secret_id,
            secret_records.c.tenant_id,
            secret_records.c.secret_type,
            secret_records.c.status,
        ).where(
            secret_records.c.secret_id == source_credential_ref,
            secret_records.c.tenant_id == tenant_id,
        )
    ).one_or_none()
    if (
        source_credential is None
        or source_credential.secret_type != "NAS_SMB_USERNAME_PASSWORD"
        or source_credential.status != "ACTIVE"
    ):
        return None
    states = tuple(
        db.scalars(
            select(KnowledgeSourceSyncState).where(
                KnowledgeSourceSyncState.tenant_id == tenant_id,
                KnowledgeSourceSyncState.source_id == source.source_id,
            )
        )
    )
    if len(states) != 1:
        return None
    state = states[0]
    if (
        state.scope_kind != "SMB_SHARE"
        or state.scope_ref != NAS_SMB_HERO_SCOPE_REF
        or state.status != "HEALTHY"
        or state.sync_generation != 3
        or not state.change_cursor
        or state.last_successful_sync_at is None
        or state.last_error_code is not None
    ):
        return None
    binding = _active_dify_binding_and_credential(
        db,
        tenant_id=tenant_id,
        knowledge_base_id=knowledge_base.knowledge_base_id,
    )
    if binding is None:
        return None

    items = tuple(
        db.scalars(
            select(KnowledgeSourceItem)
            .where(
                KnowledgeSourceItem.tenant_id == tenant_id,
                KnowledgeSourceItem.source_id == source.source_id,
            )
            .order_by(KnowledgeSourceItem.source_item_mapping_id)
        )
    )
    if len(items) != 4:
        return None
    item_statuses = sorted(item.status for item in items)
    if item_statuses != ["ACTIVE", "ACTIVE", "ACTIVE", "DELETED"]:
        return None
    documents = tuple(
        db.scalars(
            select(Document)
            .where(
                Document.tenant_id == tenant_id,
                Document.knowledge_base_id == knowledge_base.knowledge_base_id,
                Document.source_id == source.source_id,
            )
            .order_by(Document.document_id)
        )
    )
    if len(documents) != 4:
        return None
    document_by_id = {document.document_id: document for document in documents}
    if set(document_by_id) != {item.document_id for item in items}:
        return None
    for item in items:
        document = document_by_id.get(item.document_id)
        if (
            document is None
            or document.source_id != source.source_id
            or (item.status == "ACTIVE" and document.lifecycle_status != "ACTIVE")
            or (item.status == "DELETED" and document.lifecycle_status != "DELETED")
            or (
                document.lifecycle_status == "ACTIVE"
                and document.active_document_version_id is None
            )
            or (
                document.lifecycle_status == "DELETED"
                and document.active_document_version_id is not None
            )
        ):
            return None
    document_ids = tuple(document_by_id)
    versions = tuple(
        db.scalars(
            select(DocumentVersion)
            .where(DocumentVersion.document_id.in_(document_ids))
            .order_by(DocumentVersion.document_id, DocumentVersion.version_number)
        )
    )
    mappings = tuple(
        db.scalars(
            select(KnowledgeRuntimeMapping)
            .where(
                KnowledgeRuntimeMapping.tenant_id == tenant_id,
                KnowledgeRuntimeMapping.knowledge_base_id
                == knowledge_base.knowledge_base_id,
                KnowledgeRuntimeMapping.document_id.in_(document_ids),
            )
            .order_by(KnowledgeRuntimeMapping.mapping_id)
        )
    )
    mapping_ids = tuple(mapping.mapping_id for mapping in mappings)
    evidence = tuple(
        db.scalars(
            select(CitationEvidenceMapping)
            .where(CitationEvidenceMapping.runtime_mapping_id.in_(mapping_ids))
            .order_by(
                CitationEvidenceMapping.runtime_mapping_id,
                CitationEvidenceMapping.runtime_segment_id,
            )
        )
    ) if mapping_ids else ()
    acls = tuple(
        db.scalars(
            select(KnowledgeAclEntry)
            .where(
                KnowledgeAclEntry.tenant_id == tenant_id,
                KnowledgeAclEntry.knowledge_base_id
                == knowledge_base.knowledge_base_id,
                KnowledgeAclEntry.document_id.in_(document_ids),
            )
            .order_by(KnowledgeAclEntry.acl_entry_id)
        )
    )
    if (
        not versions
        or not mappings
        or not evidence
        or {acl.document_id for acl in acls} != set(document_ids)
    ):
        return None

    fingerprint: tuple[object, ...] = (
        _NAS_PRODUCT_SURVIVOR_KIND,
        (
            str(knowledge_base.knowledge_base_id),
            knowledge_base.name,
            knowledge_base.status,
            knowledge_base.default_acl_scope,
        ),
        (
            str(binding.binding_id),
            binding.runtime_type,
            binding.runtime_generation_id,
            binding.runtime_dataset_id,
            str(binding.credential_ref),
            binding.status,
        ),
        (
            str(source.source_id),
            source.source_type,
            source.source_name,
            str(source_credential_ref),
            source_credential.secret_type,
            source_credential.status,
            source.health_status,
            source.freshness_status,
        ),
        (
            str(state.source_sync_state_id),
            state.scope_kind,
            state.scope_ref,
            state.change_cursor,
            state.sync_generation,
            state.status,
            _canonical_utc_seconds(state.last_successful_sync_at),
            state.last_error_code,
        ),
        tuple(
            (
                str(item.source_item_mapping_id),
                item.source_item_id,
                str(item.document_id),
                item.source_path,
                item.source_version,
                _canonical_utc_seconds(item.source_modified_at),
                item.mime_type,
                _canonical_utc_seconds(item.last_seen_at),
                item.status,
            )
            for item in items
        ),
        tuple(
            (
                str(document.document_id),
                str(document.source_id),
                document.title,
                document.lifecycle_status,
                str(document.active_document_version_id)
                if document.active_document_version_id is not None
                else None,
                str(document.created_by_membership_id)
                if document.created_by_membership_id is not None
                else None,
            )
            for document in documents
        ),
        tuple(
            (
                str(version.document_version_id),
                str(version.document_id),
                version.version_number,
                version.source_version,
                version.content_hash,
                version.readiness_status,
                _canonical_utc_seconds(version.active_from)
                if version.active_from is not None
                else None,
                _canonical_utc_seconds(version.retired_at)
                if version.retired_at is not None
                else None,
            )
            for version in versions
        ),
        tuple(
            (
                str(mapping.mapping_id),
                str(mapping.document_id),
                str(mapping.document_version_id),
                mapping.runtime_type,
                mapping.runtime_generation_id,
                mapping.runtime_dataset_id,
                mapping.runtime_document_id,
                mapping.status,
                mapping.last_error,
            )
            for mapping in mappings
        ),
        tuple(
            (
                str(row.runtime_mapping_id),
                row.runtime_segment_id,
                _json_fingerprint(row.locator_json),
                row.content_hash,
            )
            for row in evidence
        ),
        tuple(
            (
                str(acl.acl_entry_id),
                str(acl.document_id),
                acl.subject_type,
                str(acl.membership_id) if acl.membership_id is not None else None,
                str(acl.department_id) if acl.department_id is not None else None,
                str(acl.role_id) if acl.role_id is not None else None,
                acl.status,
                str(acl.created_by_membership_id)
                if acl.created_by_membership_id is not None
                else None,
            )
            for acl in acls
        ),
    )
    return fingerprint, binding


def _combined_product_source_survivor_fingerprint(
    db,
    *,
    tenant_id: uuid.UUID,
    knowledge_base: KnowledgeBase,
    binding_history: bool = False,
) -> tuple[tuple[object, ...], KnowledgeRuntimeBinding] | None:
    """Recognize only the reviewed NAS plus Google Drive Product graph.

    The combined profile is preservation-only.  It never provisions, repairs,
    rebinds, or retires either source and it deliberately rejects every other
    multi-source shape.
    """

    sources = tuple(
        db.scalars(
            select(KnowledgeSource)
            .where(KnowledgeSource.tenant_id == tenant_id)
            .order_by(KnowledgeSource.source_type, KnowledgeSource.source_id)
        )
    )
    if len(sources) != 2:
        return None
    source_by_type = {source.source_type: source for source in sources}
    if (
        len(source_by_type) != 2
        or set(source_by_type) != {"NAS_SMB", "GOOGLE_DRIVE"}
        or source_by_type["NAS_SMB"].source_name != "NAS / SMB"
        or source_by_type["GOOGLE_DRIVE"].source_name != "Google Drive"
        or any(
            source.knowledge_base_id != knowledge_base.knowledge_base_id
            for source in sources
        )
    ):
        return None

    nas = _product_source_survivor_fingerprint(
        db,
        tenant_id=tenant_id,
        knowledge_base=knowledge_base,
        source_override=source_by_type["NAS_SMB"],
    )
    if nas is None:
        return None
    nas_fingerprint, binding = nas

    source = source_by_type["GOOGLE_DRIVE"]
    if (
        knowledge_base.tenant_id != tenant_id
        or knowledge_base.status != "ACTIVE"
        or source.health_status != "HEALTHY"
        or source.freshness_status != "CURRENT"
    ):
        return None
    try:
        source_credential_ref = uuid.UUID(str(source.credential_ref))
    except (ValueError, TypeError, AttributeError):
        return None
    source_credential = db.execute(
        select(
            secret_records.c.secret_id,
            secret_records.c.tenant_id,
            secret_records.c.secret_type,
            secret_records.c.status,
        ).where(
            secret_records.c.secret_id == source_credential_ref,
            secret_records.c.tenant_id == tenant_id,
        )
    ).one_or_none()
    if (
        source_credential is None
        or source_credential.secret_type != "GOOGLE_DRIVE_AUTHORIZED_USER_OAUTH"
        or source_credential.status != "ACTIVE"
    ):
        return None
    states = tuple(
        db.scalars(
            select(KnowledgeSourceSyncState).where(
                KnowledgeSourceSyncState.tenant_id == tenant_id,
                KnowledgeSourceSyncState.source_id == source.source_id,
            )
        )
    )
    if len(states) != 1:
        return None
    state = states[0]
    if (
        state.scope_kind != "GOOGLE_DRIVE_FOLDER"
        or _GOOGLE_DRIVE_FOLDER_ID_PATTERN.fullmatch(state.scope_ref) is None
        or state.status != "HEALTHY"
        or state.sync_generation != 3
        or not state.change_cursor
        or state.last_successful_sync_at is None
        or state.last_error_code is not None
    ):
        return None

    items = tuple(
        db.scalars(
            select(KnowledgeSourceItem)
            .where(
                KnowledgeSourceItem.tenant_id == tenant_id,
                KnowledgeSourceItem.source_id == source.source_id,
            )
            .order_by(KnowledgeSourceItem.source_item_mapping_id)
        )
    )
    if (
        len(items) != 4
        or any(item.status != "ACTIVE" for item in items)
        or {item.mime_type for item in items} != _GOOGLE_DRIVE_HERO_MIME_TYPES
    ):
        return None
    documents = tuple(
        db.scalars(
            select(Document)
            .where(
                Document.tenant_id == tenant_id,
                Document.knowledge_base_id == knowledge_base.knowledge_base_id,
                Document.source_id == source.source_id,
            )
            .order_by(Document.document_id)
        )
    )
    if len(documents) != 4:
        return None
    document_by_id = {document.document_id: document for document in documents}
    if set(document_by_id) != {item.document_id for item in items}:
        return None
    if any(
        document.source_id != source.source_id
        or document.lifecycle_status != "ACTIVE"
        or document.active_document_version_id is None
        for document in documents
    ):
        return None
    document_ids = tuple(document_by_id)
    versions = tuple(
        db.scalars(
            select(DocumentVersion)
            .where(DocumentVersion.document_id.in_(document_ids))
            .order_by(DocumentVersion.document_id, DocumentVersion.version_number)
        )
    )
    active_version_ids = {
        document.active_document_version_id for document in documents
    }
    active_versions = {
        version.document_version_id: version
        for version in versions
        if version.document_version_id in active_version_ids
    }
    if (
        set(active_versions) != active_version_ids
        or any(
            version.readiness_status != "READY" or version.retired_at is not None
            for version in active_versions.values()
        )
    ):
        return None
    mappings = tuple(
        db.scalars(
            select(KnowledgeRuntimeMapping)
            .where(
                KnowledgeRuntimeMapping.tenant_id == tenant_id,
                KnowledgeRuntimeMapping.knowledge_base_id
                == knowledge_base.knowledge_base_id,
                KnowledgeRuntimeMapping.document_id.in_(document_ids),
            )
            .order_by(KnowledgeRuntimeMapping.mapping_id)
        )
    )
    current_mappings = tuple(
        mapping
        for mapping in mappings
        if mapping.document_version_id in active_version_ids
        and mapping.status == "READY"
    )
    current_mapping_shape_invalid = (
        len(current_mappings) != 4
        or {mapping.document_id for mapping in current_mappings}
        != set(document_ids)
        or any(
            mapping.runtime_type != "DIFY"
            or not mapping.runtime_document_id
            or mapping.last_error is not None
            for mapping in current_mappings
        )
    )
    if current_mapping_shape_invalid:
        return None
    if not binding_history and any(
        mapping.runtime_generation_id != binding.runtime_generation_id
        or mapping.runtime_dataset_id != binding.runtime_dataset_id
        for mapping in current_mappings
    ):
        return None
    mapping_ids = tuple(mapping.mapping_id for mapping in mappings)
    evidence = tuple(
        db.scalars(
            select(CitationEvidenceMapping)
            .where(CitationEvidenceMapping.runtime_mapping_id.in_(mapping_ids))
            .order_by(
                CitationEvidenceMapping.runtime_mapping_id,
                CitationEvidenceMapping.runtime_segment_id,
            )
        )
    ) if mapping_ids else ()
    evidence_mapping_ids = {row.runtime_mapping_id for row in evidence}
    if any(
        mapping.mapping_id not in evidence_mapping_ids for mapping in current_mappings
    ):
        return None
    acls = tuple(
        db.scalars(
            select(KnowledgeAclEntry)
            .where(
                KnowledgeAclEntry.tenant_id == tenant_id,
                KnowledgeAclEntry.knowledge_base_id
                == knowledge_base.knowledge_base_id,
                KnowledgeAclEntry.document_id.in_(document_ids),
            )
            .order_by(KnowledgeAclEntry.acl_entry_id)
        )
    )
    if {acl.document_id for acl in acls} != set(document_ids):
        return None

    google_drive_fingerprint: tuple[object, ...] = (
        (
            str(source.source_id),
            source.source_type,
            source.source_name,
            str(source_credential_ref),
            source_credential.secret_type,
            source_credential.status,
            source.health_status,
            source.freshness_status,
        ),
        (
            str(state.source_sync_state_id),
            state.scope_kind,
            state.scope_ref,
            state.change_cursor,
            state.sync_generation,
            state.status,
            _canonical_utc_seconds(state.last_successful_sync_at),
            state.last_error_code,
        ),
        tuple(
            (
                str(item.source_item_mapping_id),
                item.source_item_id,
                str(item.document_id),
                item.source_path,
                item.source_version,
                _canonical_utc_seconds(item.source_modified_at),
                item.mime_type,
                _canonical_utc_seconds(item.last_seen_at),
                item.status,
            )
            for item in items
        ),
        tuple(
            (
                str(document.document_id),
                str(document.source_id),
                document.title,
                document.lifecycle_status,
                str(document.active_document_version_id),
                str(document.created_by_membership_id)
                if document.created_by_membership_id is not None
                else None,
            )
            for document in documents
        ),
        tuple(
            (
                str(version.document_version_id),
                str(version.document_id),
                version.version_number,
                version.source_version,
                version.content_hash,
                version.readiness_status,
                _canonical_utc_seconds(version.active_from)
                if version.active_from is not None
                else None,
                _canonical_utc_seconds(version.retired_at)
                if version.retired_at is not None
                else None,
            )
            for version in versions
        ),
        tuple(
            (
                str(mapping.mapping_id),
                str(mapping.document_id),
                str(mapping.document_version_id),
                mapping.runtime_type,
                mapping.runtime_generation_id,
                mapping.runtime_dataset_id,
                mapping.runtime_document_id,
                mapping.status,
                mapping.last_error,
            )
            for mapping in mappings
        ),
        tuple(
            (
                str(row.runtime_mapping_id),
                row.runtime_segment_id,
                _json_fingerprint(row.locator_json),
                row.content_hash,
            )
            for row in evidence
        ),
        tuple(
            (
                str(acl.acl_entry_id),
                str(acl.document_id),
                acl.subject_type,
                str(acl.membership_id) if acl.membership_id is not None else None,
                str(acl.department_id) if acl.department_id is not None else None,
                str(acl.role_id) if acl.role_id is not None else None,
                acl.status,
                str(acl.created_by_membership_id)
                if acl.created_by_membership_id is not None
                else None,
            )
            for acl in acls
        ),
    )
    if not binding_history:
        fingerprint: tuple[object, ...] = (
            _COMBINED_PRODUCT_SURVIVOR_KIND,
            nas_fingerprint,
            google_drive_fingerprint,
        )
        return fingerprint, binding

    all_bindings = tuple(
        db.scalars(
            select(KnowledgeRuntimeBinding)
            .where(
                KnowledgeRuntimeBinding.tenant_id == tenant_id,
                KnowledgeRuntimeBinding.knowledge_base_id
                == knowledge_base.knowledge_base_id,
            )
            .order_by(KnowledgeRuntimeBinding.binding_id)
        )
    )
    active_bindings = tuple(row for row in all_bindings if row.status == "ACTIVE")
    if (
        len(active_bindings) != 1
        or active_bindings[0].binding_id != binding.binding_id
        or any(
            row.runtime_type != "DIFY" or row.status not in {"ACTIVE", "RETIRED"}
            for row in all_bindings
        )
    ):
        return None

    def current_mapping_history(source_row: KnowledgeSource):
        active_documents = tuple(
            db.scalars(
                select(Document)
                .where(
                    Document.tenant_id == tenant_id,
                    Document.knowledge_base_id == knowledge_base.knowledge_base_id,
                    Document.source_id == source_row.source_id,
                    Document.lifecycle_status == "ACTIVE",
                    Document.active_document_version_id.is_not(None),
                )
                .order_by(Document.document_id)
            )
        )
        if not active_documents:
            return None
        active_ids = {
            document.active_document_version_id for document in active_documents
        }
        source_versions = tuple(
            db.scalars(
                select(DocumentVersion)
                .where(DocumentVersion.document_id.in_(tuple(
                    document.document_id for document in active_documents
                )))
                .order_by(DocumentVersion.document_id, DocumentVersion.version_number)
            )
        )
        nonretired_by_document = {
            document.document_id: tuple(
                version
                for version in source_versions
                if version.document_id == document.document_id
                and version.retired_at is None
            )
            for document in active_documents
        }
        if any(
            len(nonretired_by_document[document.document_id]) != 1
            or nonretired_by_document[document.document_id][0].document_version_id
            != document.active_document_version_id
            for document in active_documents
        ):
            return None
        source_current_mappings = tuple(
            db.scalars(
                select(KnowledgeRuntimeMapping)
                .where(
                    KnowledgeRuntimeMapping.tenant_id == tenant_id,
                    KnowledgeRuntimeMapping.knowledge_base_id
                    == knowledge_base.knowledge_base_id,
                    KnowledgeRuntimeMapping.document_id.in_(tuple(
                        document.document_id for document in active_documents
                    )),
                    KnowledgeRuntimeMapping.document_version_id.in_(active_ids),
                    KnowledgeRuntimeMapping.status == "READY",
                )
                .order_by(KnowledgeRuntimeMapping.mapping_id)
            )
        )
        if (
            len(source_current_mappings) != len(active_documents)
            or {row.document_id for row in source_current_mappings}
            != {document.document_id for document in active_documents}
            or any(
                row.runtime_type != "DIFY"
                or not row.runtime_generation_id
                or not row.runtime_dataset_id
                or not row.runtime_document_id
                or row.last_validated_at is None
                or row.last_error is not None
                for row in source_current_mappings
            )
        ):
            return None
        mapping_runtime_roles = {
            (row.runtime_generation_id, row.runtime_dataset_id)
            for row in source_current_mappings
        }
        if len(mapping_runtime_roles) != 1:
            return None
        runtime_generation_id, runtime_dataset_id = next(iter(mapping_runtime_roles))
        matching_retired_bindings = tuple(
            row
            for row in all_bindings
            if row.status == "RETIRED"
            and row.runtime_generation_id == runtime_generation_id
            and row.runtime_dataset_id == runtime_dataset_id
        )
        if len(matching_retired_bindings) != 1:
            return None
        retired_binding = matching_retired_bindings[0]
        if (
            retired_binding.credential_ref is None
            or not retired_binding.runtime_generation_id
            or not retired_binding.runtime_dataset_id
            or retired_binding.last_validated_at is None
            or retired_binding.last_error is not None
        ):
            return None
        return (
            retired_binding,
            tuple(
                (
                    str(row.mapping_id),
                    str(row.document_id),
                    str(row.document_version_id),
                    row.runtime_generation_id,
                    row.runtime_dataset_id,
                    row.runtime_document_id,
                    _canonical_utc_seconds(row.last_validated_at),
                )
                for row in source_current_mappings
            ),
        )

    nas_history = current_mapping_history(source_by_type["NAS_SMB"])
    google_history = current_mapping_history(source_by_type["GOOGLE_DRIVE"])
    if nas_history is None or google_history is None:
        return None
    nas_retired_binding, nas_current_mapping_fingerprint = nas_history
    google_retired_binding, google_current_mapping_fingerprint = google_history
    if len(
        {
            binding.binding_id,
            nas_retired_binding.binding_id,
            google_retired_binding.binding_id,
        }
    ) != 3:
        return None

    def binding_fingerprint(row: KnowledgeRuntimeBinding) -> tuple[object, ...]:
        return (
            str(row.binding_id),
            row.runtime_type,
            row.runtime_generation_id,
            row.runtime_dataset_id,
            str(row.credential_ref) if row.credential_ref is not None else None,
            row.status,
            _canonical_utc_seconds(row.last_validated_at)
            if row.last_validated_at is not None
            else None,
            row.last_error,
        )

    fingerprint = (
        _COMBINED_PRODUCT_BINDING_HISTORY_SURVIVOR_KIND,
        nas_fingerprint,
        google_drive_fingerprint,
        binding_fingerprint(binding),
        (binding_fingerprint(nas_retired_binding), nas_current_mapping_fingerprint),
        (
            binding_fingerprint(google_retired_binding),
            google_current_mapping_fingerprint,
        ),
        tuple(binding_fingerprint(row) for row in all_bindings),
    )
    return fingerprint, binding


def _inventory_fixture_roots(
    db,
    *,
    tenant_id: uuid.UUID,
    lock_tenant: bool = False,
    file_store: OriginalFileStore | None = None,
    historical_original_proofs: Mapping[
        uuid.UUID, _HistoricalOriginalProof
    ] | None = None,
) -> _FixtureInventory:
    tenant_query = select(Tenant).where(Tenant.tenant_id == tenant_id)
    if lock_tenant:
        tenant_query = tenant_query.with_for_update()
    tenant = db.scalar(tenant_query)
    if tenant is None or tenant.status != "ACTIVE":
        raise ProductSmokeError("DEMO_UPLOAD:BLOCKED:TARGET_UNAVAILABLE")
    active = tuple(
        db.scalars(
            select(KnowledgeBase)
            .where(
                KnowledgeBase.tenant_id == tenant_id,
                KnowledgeBase.status == "ACTIVE",
            )
            .order_by(KnowledgeBase.created_at, KnowledgeBase.knowledge_base_id)
        )
    )
    canonical: list[_FixtureCandidate] = []
    product_survivors: list[_FixtureCandidate] = []
    legacy: list[_FixtureCandidate] = []
    unowned = 0
    tenant_source_count = db.scalar(
        select(func.count())
        .select_from(KnowledgeSource)
        .where(KnowledgeSource.tenant_id == tenant_id)
    ) or 0
    for knowledge_base in active:
        source_count = db.scalar(
            select(func.count())
            .select_from(KnowledgeSource)
            .where(
                KnowledgeSource.tenant_id == tenant_id,
                KnowledgeSource.knowledge_base_id == knowledge_base.knowledge_base_id,
            )
        ) or 0
        if source_count:
            product_survivor = _product_source_survivor_fingerprint(
                db,
                tenant_id=tenant_id,
                knowledge_base=knowledge_base,
            )
            product_survivor_kind = _NAS_PRODUCT_SURVIVOR_KIND
            if product_survivor is None:
                product_survivor = _combined_product_source_survivor_fingerprint(
                    db,
                    tenant_id=tenant_id,
                    knowledge_base=knowledge_base,
                )
                product_survivor_kind = _COMBINED_PRODUCT_SURVIVOR_KIND
            if product_survivor is None:
                product_survivor = _combined_product_source_survivor_fingerprint(
                    db,
                    tenant_id=tenant_id,
                    knowledge_base=knowledge_base,
                    binding_history=True,
                )
                product_survivor_kind = (
                    _COMBINED_PRODUCT_BINDING_HISTORY_SURVIVOR_KIND
                )
            if product_survivor is None:
                unowned += 1
                continue
            product_fingerprint, product_binding = product_survivor
            if (
                product_binding.credential_ref is None
                or product_binding.runtime_dataset_id is None
            ):
                unowned += 1
                continue
            product_survivors.append(
                _FixtureCandidate(
                    knowledge_base_id=knowledge_base.knowledge_base_id,
                    created_at=knowledge_base.created_at,
                    kind=product_survivor_kind,
                    binding_id=product_binding.binding_id,
                    credential_ref=product_binding.credential_ref,
                    runtime_generation_id=product_binding.runtime_generation_id,
                    runtime_dataset_id=product_binding.runtime_dataset_id,
                    ownership_fingerprint=product_fingerprint,
                )
            )
            continue
        ownership = _fixture_root_ownership(
            db,
            tenant_id=tenant_id,
            knowledge_base=knowledge_base,
            file_store=file_store,
            historical_original_proofs=historical_original_proofs,
        )
        if ownership is None:
            unowned += 1
            continue
        (
            kind,
            ownership_fingerprint,
            binding,
            requires_document_cleanup,
            historical_original_proof,
        ) = ownership
        if (
            binding is None
            or binding.credential_ref is None
            or binding.runtime_dataset_id is None
        ):
            unowned += 1
            continue
        candidate = _FixtureCandidate(
            knowledge_base_id=knowledge_base.knowledge_base_id,
            created_at=knowledge_base.created_at,
            kind=kind,
            binding_id=binding.binding_id,
            credential_ref=binding.credential_ref,
            runtime_generation_id=binding.runtime_generation_id,
            runtime_dataset_id=binding.runtime_dataset_id,
            ownership_fingerprint=ownership_fingerprint,
            requires_document_cleanup=requires_document_cleanup,
            historical_original_proof=historical_original_proof,
        )
        if knowledge_base.name == _CANONICAL_KB_NAME:
            canonical.append(candidate)
        else:
            legacy.append(candidate)
    credential_refs = {
        candidate.credential_ref
        for candidate in (*canonical, *product_survivors, *legacy)
    }
    credential_reference_fingerprint = tuple(
        (
            str(credential_ref),
            tuple(
                sorted(
                    (
                        str(binding_id),
                        str(binding_tenant_id),
                        str(binding_knowledge_base_id),
                        runtime_type,
                        status,
                    )
                    for (
                        binding_id,
                        binding_tenant_id,
                        binding_knowledge_base_id,
                        runtime_type,
                        status,
                    ) in db.execute(
                        select(
                            KnowledgeRuntimeBinding.binding_id,
                            KnowledgeRuntimeBinding.tenant_id,
                            KnowledgeRuntimeBinding.knowledge_base_id,
                            KnowledgeRuntimeBinding.runtime_type,
                            KnowledgeRuntimeBinding.status,
                        ).where(
                            KnowledgeRuntimeBinding.credential_ref == credential_ref,
                            KnowledgeRuntimeBinding.status.in_(("PROVISIONING", "ACTIVE")),
                        )
                    )
                )
            ),
        )
        for credential_ref in sorted(credential_refs, key=str)
    )
    return _FixtureInventory(
        active_kb_count=len(active),
        canonical_candidates=tuple(canonical),
        product_survivor_candidates=tuple(product_survivors),
        legacy_owned_candidates=tuple(legacy),
        unowned_active_count=unowned,
        tenant_source_count=tenant_source_count,
        credential_reference_fingerprint=credential_reference_fingerprint,
    )


def _select_fixture_survivor(inventory: _FixtureInventory) -> _FixtureCandidate:
    if inventory.unowned_active_count != 0:
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
    if inventory.tenant_source_count:
        if len(inventory.product_survivor_candidates) != 1:
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
        product_survivor = inventory.product_survivor_candidates[0]
        expected_source_count = {
            _NAS_PRODUCT_SURVIVOR_KIND: 1,
            _COMBINED_PRODUCT_SURVIVOR_KIND: 2,
            _COMBINED_PRODUCT_BINDING_HISTORY_SURVIVOR_KIND: 2,
        }.get(product_survivor.kind)
        if (
            expected_source_count is None
            or inventory.tenant_source_count != expected_source_count
            or inventory.canonical_candidates
        ):
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
        return product_survivor
    if inventory.product_survivor_candidates or len(inventory.canonical_candidates) > 1:
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
    if inventory.canonical_candidates:
        return inventory.canonical_candidates[0]
    if not inventory.legacy_owned_candidates:
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
    newest_created_at = max(
        candidate.created_at for candidate in inventory.legacy_owned_candidates
    )
    newest = tuple(
        candidate
        for candidate in inventory.legacy_owned_candidates
        if candidate.created_at == newest_created_at
    )
    if len(newest) != 1:
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
    return newest[0]


def _assert_retiring_credential_groups_closed(
    inventory: _FixtureInventory,
) -> None:
    survivor = _select_fixture_survivor(inventory)
    expected_by_credential: dict[uuid.UUID, set[uuid.UUID]] = {}
    for candidate in (
        *inventory.canonical_candidates,
        *inventory.product_survivor_candidates,
        *inventory.legacy_owned_candidates,
    ):
        expected_by_credential.setdefault(candidate.credential_ref, set()).add(
            candidate.binding_id
        )
    survivor_credential = survivor.credential_ref
    if expected_by_credential.get(survivor_credential) != {survivor.binding_id}:
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
    actual_by_credential = {
        uuid.UUID(credential_ref): {
            uuid.UUID(binding_reference[0]) for binding_reference in binding_references
        }
        for credential_ref, binding_references in (
            inventory.credential_reference_fingerprint
        )
    }
    if any(
        actual_by_credential.get(credential_ref, set()) != binding_ids
        for credential_ref, binding_ids in expected_by_credential.items()
    ):
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")


def _historical_fixture_cleanup_targets(
    db,
    *,
    tenant_id: uuid.UUID,
    validation: _FixtureSurvivorValidation,
    file_store: OriginalFileStore,
) -> tuple[_HistoricalFixtureCleanupTarget, ...]:
    inventory = _inventory_fixture_roots(
        db,
        tenant_id=tenant_id,
        lock_tenant=True,
        file_store=file_store,
    )
    if inventory != validation.inventory:
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
    _assert_retiring_credential_groups_closed(inventory)
    targets: list[_HistoricalFixtureCleanupTarget] = []
    for candidate in inventory.legacy_owned_candidates:
        if (
            candidate.kind != "LEGACY_PRODUCT_MANUAL_UPLOAD_V1"
            or not candidate.requires_document_cleanup
            or candidate.historical_original_proof is None
        ):
            continue
        documents, _versions, _uploaded, _mappings = _document_rows_fingerprint(
            db,
            tenant_id=tenant_id,
            knowledge_base_id=candidate.knowledge_base_id,
        )
        if len(documents) != 1:
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
        document = documents[0]
        if document.created_by_membership_id is None:
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
        uploader = _fixture_creator_fingerprint(
            db,
            tenant_id=tenant_id,
            membership_id=document.created_by_membership_id,
            display_name=_HISTORICAL_PRODUCT_SMOKE_UPLOADER_NAME,
        )
        if uploader is None:
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
        targets.append(
            _HistoricalFixtureCleanupTarget(
                knowledge_base_id=candidate.knowledge_base_id,
                document_id=document.document_id,
                uploader_user_id=uuid.UUID(str(uploader[0])),
                uploader_membership_id=uuid.UUID(str(uploader[2])),
                expected_ownership_fingerprint=(
                    str(candidate.binding_id),
                    str(candidate.credential_ref),
                    candidate.runtime_generation_id,
                    candidate.runtime_dataset_id,
                    candidate.ownership_fingerprint,
                ),
                historical_original_proof=candidate.historical_original_proof,
            )
        )
    return tuple(targets)


def _request_historical_fixture_cleanup(
    session_factory,
    *,
    tenant_id: uuid.UUID,
    target: _HistoricalFixtureCleanupTarget,
    file_store: OriginalFileStore,
    workspace_validation: _FixtureSurvivorValidation | None = None,
    secret_store=None,
    dify_base_url: str | None = None,
) -> None:
    workspace_transport = None
    captured_dispatcher = None
    with session_factory() as db:
        tenant = db.scalar(
            select(Tenant)
            .where(Tenant.tenant_id == tenant_id)
            .with_for_update()
        )
        knowledge_base = db.scalar(
            select(KnowledgeBase)
            .where(
                KnowledgeBase.tenant_id == tenant_id,
                KnowledgeBase.knowledge_base_id == target.knowledge_base_id,
            )
            .with_for_update()
        )
        document = db.scalar(
            select(Document)
            .where(
                Document.tenant_id == tenant_id,
                Document.knowledge_base_id == target.knowledge_base_id,
                Document.document_id == target.document_id,
            )
            .with_for_update()
        )
        membership = db.scalar(
            select(TenantMembership)
            .where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.membership_id == target.uploader_membership_id,
            )
            .with_for_update()
        )
        user = db.scalar(
            select(User)
            .where(User.user_id == target.uploader_user_id)
            .with_for_update()
        )
        if (
            tenant is None
            or tenant.status != "ACTIVE"
            or knowledge_base is None
            or knowledge_base.tenant_id != tenant_id
            or knowledge_base.status != "ACTIVE"
            or document is None
            or document.tenant_id != tenant_id
            or document.knowledge_base_id != target.knowledge_base_id
            or document.created_by_membership_id != target.uploader_membership_id
            or user is None
            or user.status != "ACTIVE"
            or membership is None
            or membership.tenant_id != tenant_id
            or membership.user_id != target.uploader_user_id
            or membership.membership_status != "ACTIVE"
        ):
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
        tuple(
            db.scalars(
                select(DocumentVersion)
                .where(DocumentVersion.document_id == target.document_id)
                .with_for_update()
            )
        )
        tuple(
            db.scalars(
                select(UploadedFile)
                .where(
                    UploadedFile.tenant_id == tenant_id,
                    UploadedFile.document_id == target.document_id,
                )
                .with_for_update()
            )
        )
        tuple(
            db.scalars(
                select(KnowledgeRuntimeMapping)
                .where(
                    KnowledgeRuntimeMapping.tenant_id == tenant_id,
                    KnowledgeRuntimeMapping.knowledge_base_id
                    == target.knowledge_base_id,
                    KnowledgeRuntimeMapping.document_id == target.document_id,
                )
                .with_for_update()
            )
        )
        tuple(
            db.scalars(
                select(KnowledgeAclEntry)
                .where(
                    KnowledgeAclEntry.tenant_id == tenant_id,
                    KnowledgeAclEntry.knowledge_base_id == target.knowledge_base_id,
                    KnowledgeAclEntry.document_id == target.document_id,
                )
                .with_for_update()
            )
        )
        expected_binding_id = uuid.UUID(
            str(target.expected_ownership_fingerprint[0])
        )
        expected_credential_ref = uuid.UUID(
            str(target.expected_ownership_fingerprint[1])
        )
        binding = db.scalar(
            select(KnowledgeRuntimeBinding)
            .where(
                KnowledgeRuntimeBinding.tenant_id == tenant_id,
                KnowledgeRuntimeBinding.knowledge_base_id
                == target.knowledge_base_id,
                KnowledgeRuntimeBinding.binding_id == expected_binding_id,
                KnowledgeRuntimeBinding.status == "ACTIVE",
            )
            .with_for_update()
        )
        credential = db.execute(
            select(secret_records.c.secret_id)
            .where(
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_id == expected_credential_ref,
                secret_records.c.secret_type == "DIFY_DATASET_SERVICE_TOKEN",
                secret_records.c.status == "ACTIVE",
            )
            .with_for_update()
        ).one_or_none()
        if binding is None or credential is None:
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
        ownership = _fixture_root_ownership(
            db,
            tenant_id=tenant_id,
            knowledge_base=knowledge_base,
            file_store=file_store,
            historical_original_proofs={
                target.knowledge_base_id: target.historical_original_proof
            },
        )
        if ownership is None or ownership[0] != "LEGACY_PRODUCT_MANUAL_UPLOAD_V1":
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
        ownership_fingerprint = ownership[1]
        current_fingerprint = (
            str(binding.binding_id),
            str(binding.credential_ref),
            binding.runtime_generation_id,
            binding.runtime_dataset_id,
            ownership_fingerprint,
        )
        expected_fingerprint = target.expected_ownership_fingerprint
        exact_post_cleanup = (
            current_fingerprint[:-1] == expected_fingerprint[:-1]
            and ownership_fingerprint[:-1]
            == expected_fingerprint[-1][:-1]
            and ownership_fingerprint[-1] == "POST_CLEANUP"
        )
        if current_fingerprint != expected_fingerprint and not exact_post_cleanup:
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
        if exact_post_cleanup:
            pass
        else:
            if workspace_validation is not None:
                if secret_store is None or not dify_base_url:
                    raise ProductSmokeError(
                        "DEMO_UPLOAD_FIXTURE_SURVIVOR_UNAVAILABLE"
                    )
                try:
                    survivor_descriptor = RuntimeBindingResolver.resolve(
                        db,
                        tenant_id=tenant_id,
                        knowledge_base_id=workspace_validation.knowledge_base_id,
                        runtime_type="DIFY",
                    )
                except Exception:
                    raise ProductSmokeError(
                        "DEMO_UPLOAD_FIXTURE_STATE_DRIFTED"
                    ) from None
                if (
                    survivor_descriptor.binding_id != workspace_validation.binding_id
                    or survivor_descriptor.credential_ref
                    != workspace_validation.credential_ref
                    or survivor_descriptor.runtime_generation_id
                    != workspace_validation.runtime_generation_id
                    or survivor_descriptor.runtime_dataset_id
                    != workspace_validation.runtime_dataset_id
                ):
                    raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
                try:
                    workspace_transport = RuntimeBindingAdapterFactory.dify_transport(
                        db,
                        binding=survivor_descriptor,
                        secret_store=secret_store,
                        base_url=dify_base_url,
                        timeout_seconds=30,
                    )
                except Exception:
                    raise ProductSmokeError(
                        "DEMO_UPLOAD_FIXTURE_SURVIVOR_UNAVAILABLE"
                    ) from None
                try:
                    DifyRuntimeBootstrapAdapter(
                        workspace_transport
                    ).validate_existing_dataset(
                        runtime_dataset_id=target.expected_ownership_fingerprint[3],
                        expected_name=DifyRuntimeBootstrapAdapter.dataset_name(
                            target.knowledge_base_id,
                            target.expected_ownership_fingerprint[2],
                        ),
                    )
                except Exception:
                    raise ProductSmokeError(
                        "DEMO_UPLOAD_FIXTURE_RUNTIME_DATASET_UNAVAILABLE"
                    ) from None
                captured_dispatcher = _CapturedDocumentCleanupDispatcher(
                    tenant_id=tenant_id,
                    document_id=target.document_id,
                )
            context = _context(tenant=tenant, user=user, membership=membership)
            result = ManualUploadCleanupService.request(
                db,
                context=context,
                knowledge_base_id=target.knowledge_base_id,
                document_id=target.document_id,
                dispatcher=(
                    captured_dispatcher
                    if captured_dispatcher is not None
                    else PgQueuerBackgroundJobDispatcher(db)
                ),
            )
            if result.status not in {"DELETING", "DELETED"}:
                raise ProductSmokeError("historical fixture cleanup did not start")
            db.commit()
    if captured_dispatcher is not None:
        payload = captured_dispatcher.payload
        if payload is None or workspace_transport is None or dify_base_url is None:
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")

        expected_binding_id = uuid.UUID(str(target.expected_ownership_fingerprint[0]))
        expected_credential_ref = uuid.UUID(
            str(target.expected_ownership_fingerprint[1])
        )
        expected_generation_id = str(target.expected_ownership_fingerprint[2])
        expected_dataset_id = str(target.expected_ownership_fingerprint[3])

        def maintenance_transport_factory(
            db,
            *,
            binding,
            secret_store,
            base_url,
        ):
            del db, secret_store
            if (
                base_url != dify_base_url
                or binding.tenant_id != tenant_id
                or binding.knowledge_base_id != target.knowledge_base_id
                or binding.binding_id != expected_binding_id
                or binding.credential_ref != expected_credential_ref
                or binding.runtime_generation_id != expected_generation_id
                or binding.runtime_dataset_id != expected_dataset_id
            ):
                raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
            return workspace_transport

        processor = BoundDocumentCleanupJobProcessor(
            session_factory=session_factory,
            file_store=file_store,
            secret_store=secret_store,
            dify_base_url=dify_base_url,
            transport_factory=maintenance_transport_factory,
        )
        try:
            processor.process(payload)
        except DocumentCleanupProcessFailed as exc:
            processor.record_terminal_failure(payload, exc.code)
            raise ProductSmokeError(
                "DEMO_UPLOAD_FIXTURE_HISTORICAL_CLEANUP_FAILED"
            ) from None
    _wait_until_deleted(
        session_factory,
        tenant_id=tenant_id,
        document_id=target.document_id,
    )


def _validate_fixture_survivor(
    db,
    *,
    tenant_id: uuid.UUID,
    secret_store,
    base_url: str,
    file_store: OriginalFileStore | None = None,
    historical_original_proofs: Mapping[
        uuid.UUID, _HistoricalOriginalProof
    ] | None = None,
    expected_survivor_fingerprint_sha256: str | None = None,
) -> _FixtureSurvivorValidation:
    inventory = _inventory_fixture_roots(
        db,
        tenant_id=tenant_id,
        file_store=file_store,
        historical_original_proofs=historical_original_proofs,
    )
    survivor = _select_fixture_survivor(inventory)
    _assert_retiring_credential_groups_closed(inventory)
    survivor_fingerprint_sha256 = _fingerprint_sha256(
        survivor.ownership_fingerprint
    )
    product_survivor = survivor.kind in _PRODUCT_SOURCE_SURVIVOR_KINDS
    if product_survivor:
        if (
            expected_survivor_fingerprint_sha256 is None
            or _SHA256_PATTERN.fullmatch(
                expected_survivor_fingerprint_sha256
            )
            is None
        ):
            raise ProductSmokeError(
                "DEMO_UPLOAD_EXPECTED_SURVIVOR_FINGERPRINT_REQUIRED"
            )
        if expected_survivor_fingerprint_sha256 != survivor_fingerprint_sha256:
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
    orphan_candidates = _exact_product_orphan_candidates(inventory, survivor)
    try:
        descriptor = RuntimeBindingResolver.resolve(
            db,
            tenant_id=tenant_id,
            knowledge_base_id=survivor.knowledge_base_id,
            runtime_type="DIFY",
        )
        if (
            descriptor.binding_id != survivor.binding_id
            or descriptor.credential_ref != survivor.credential_ref
            or descriptor.runtime_generation_id != survivor.runtime_generation_id
            or descriptor.runtime_dataset_id != survivor.runtime_dataset_id
        ):
            raise ProductSmokeError("fixture binding changed during validation")
        transport = RuntimeBindingAdapterFactory.dify_transport(
            db,
            binding=descriptor,
            secret_store=secret_store,
            base_url=base_url,
            timeout_seconds=30,
        )
        adapter = DifyRuntimeBootstrapAdapter(transport)
        adapter.validate_existing_dataset(
            runtime_dataset_id=descriptor.runtime_dataset_id,
            expected_name=DifyRuntimeBootstrapAdapter.dataset_name(
                survivor.knowledge_base_id,
                descriptor.runtime_generation_id,
            ),
        )
    except Exception:
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_SURVIVOR_UNAVAILABLE") from None

    retiring_dataset_probes: list[_RetiringDatasetProbe] = []
    orphan_candidate_ids = {
        candidate.knowledge_base_id for candidate in (orphan_candidates or ())
    }
    for candidate in (
        *inventory.canonical_candidates,
        *inventory.product_survivor_candidates,
        *inventory.legacy_owned_candidates,
    ):
        if candidate.knowledge_base_id == survivor.knowledge_base_id:
            continue
        try:
            candidate_descriptor = RuntimeBindingResolver.resolve(
                db,
                tenant_id=tenant_id,
                knowledge_base_id=candidate.knowledge_base_id,
                runtime_type="DIFY",
            )
            if (
                candidate_descriptor.binding_id != candidate.binding_id
                or candidate_descriptor.credential_ref != candidate.credential_ref
                or candidate_descriptor.runtime_generation_id
                != candidate.runtime_generation_id
                or candidate_descriptor.runtime_dataset_id
                != candidate.runtime_dataset_id
            ):
                raise ProductSmokeError("fixture binding changed during validation")
            adapter.validate_existing_dataset(
                runtime_dataset_id=candidate.runtime_dataset_id,
                expected_name=DifyRuntimeBootstrapAdapter.dataset_name(
                    candidate.knowledge_base_id,
                    candidate.runtime_generation_id,
                ),
            )
        except RuntimeAdapterError as exc:
            if (
                orphan_candidates is not None
                and candidate.knowledge_base_id in orphan_candidate_ids
                and exc.code is RuntimeAdapterErrorCode.NOT_FOUND
            ):
                retiring_dataset_probes.append(
                    _RetiringDatasetProbe(
                        knowledge_base_id=candidate.knowledge_base_id,
                        candidate_kind=candidate.kind,
                        ownership_fingerprint_sha256=_fingerprint_sha256(
                            candidate.ownership_fingerprint
                        ),
                        binding_id=candidate.binding_id,
                        credential_ref=candidate.credential_ref,
                        runtime_generation_id=candidate.runtime_generation_id,
                        runtime_dataset_id=candidate.runtime_dataset_id,
                        disposition=_EXACT_NOT_FOUND_ORPHAN,
                    )
                )
                continue
            raise ProductSmokeError(
                "DEMO_UPLOAD_FIXTURE_RUNTIME_DATASET_UNAVAILABLE"
            ) from None
        except Exception:
            raise ProductSmokeError(
                "DEMO_UPLOAD_FIXTURE_RUNTIME_DATASET_UNAVAILABLE"
            ) from None
        if (
            orphan_candidates is not None
            and candidate.knowledge_base_id in orphan_candidate_ids
        ):
            raise ProductSmokeError(
                "DEMO_UPLOAD_FIXTURE_RUNTIME_ORPHAN_SET_MISMATCH"
            )
    probes = tuple(retiring_dataset_probes)
    probe_sha256 = None
    if orphan_candidates is not None:
        expected_probes = _expected_retiring_dataset_probes(orphan_candidates)
        if probes != expected_probes or len(probes) != 8:
            raise ProductSmokeError(
                "DEMO_UPLOAD_FIXTURE_RUNTIME_ORPHAN_SET_MISMATCH"
            )
        probe_sha256 = _retiring_dataset_probe_sha256(probes)
    return _FixtureSurvivorValidation(
        inventory=inventory,
        knowledge_base_id=survivor.knowledge_base_id,
        survivor_kind=survivor.kind,
        survivor_fingerprint=survivor.ownership_fingerprint,
        survivor_fingerprint_sha256=survivor_fingerprint_sha256,
        binding_id=descriptor.binding_id,
        credential_ref=descriptor.credential_ref,
        runtime_generation_id=descriptor.runtime_generation_id,
        runtime_dataset_id=descriptor.runtime_dataset_id,
        retiring_dataset_probes=probes,
        retiring_dataset_probe_sha256=probe_sha256,
    )


def _remediate_fixture_roots(
    db,
    *,
    tenant_id: uuid.UUID,
    validation: _FixtureSurvivorValidation,
    file_store: OriginalFileStore | None = None,
    historical_original_proofs: Mapping[
        uuid.UUID, _HistoricalOriginalProof
    ] | None = None,
) -> _FixtureRemediation:
    inventory = _inventory_fixture_roots(
        db,
        tenant_id=tenant_id,
        lock_tenant=True,
        file_store=file_store,
        historical_original_proofs=historical_original_proofs,
    )
    if inventory != validation.inventory:
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
    survivor = _select_fixture_survivor(inventory)
    _assert_retiring_credential_groups_closed(inventory)
    if any(candidate.requires_document_cleanup for candidate in inventory.legacy_owned_candidates):
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_HISTORICAL_CLEANUP_REQUIRED")
    if survivor.knowledge_base_id != validation.knowledge_base_id:
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
    if (
        survivor.kind != validation.survivor_kind
        or survivor.ownership_fingerprint != validation.survivor_fingerprint
        or _fingerprint_sha256(survivor.ownership_fingerprint)
        != validation.survivor_fingerprint_sha256
    ):
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
    survivor_binding = _active_dify_binding_and_credential(
        db,
        tenant_id=tenant_id,
        knowledge_base_id=survivor.knowledge_base_id,
    )
    if (
        survivor_binding is None
        or survivor_binding.binding_id != validation.binding_id
        or survivor_binding.credential_ref != validation.credential_ref
        or survivor_binding.runtime_generation_id != validation.runtime_generation_id
        or survivor_binding.runtime_dataset_id != validation.runtime_dataset_id
    ):
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
    if survivor.kind in _COMBINED_PRODUCT_SURVIVOR_KINDS:
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
    product_survivor = survivor.kind == _NAS_PRODUCT_SURVIVOR_KIND
    if product_survivor and (
        inventory.active_kb_count != 9
        or inventory.tenant_source_count != 1
        or len(inventory.product_survivor_candidates) != 1
        or inventory.canonical_candidates
        or len(inventory.legacy_owned_candidates) != 8
        or inventory.unowned_active_count != 0
    ):
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
    if product_survivor:
        orphan_candidates = _exact_product_orphan_candidates(inventory, survivor)
        if orphan_candidates is None:
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
        expected_probes = _expected_retiring_dataset_probes(orphan_candidates)
        expected_probe_sha256 = _retiring_dataset_probe_sha256(expected_probes)
        if (
            validation.retiring_dataset_probes != expected_probes
            or validation.retiring_dataset_probe_sha256
            != expected_probe_sha256
        ):
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
    retiring = tuple(
        candidate
        for candidate in inventory.legacy_owned_candidates
        if candidate.knowledge_base_id != survivor.knowledge_base_id
    )
    survivor_row = db.get(KnowledgeBase, survivor.knowledge_base_id)
    if survivor_row is None or survivor_row.tenant_id != tenant_id:
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
    if not product_survivor:
        survivor_row.name = _CANONICAL_KB_NAME

    retiring_credential_refs: set[uuid.UUID] = set()
    for candidate in retiring:
        if candidate.knowledge_base_id == survivor.knowledge_base_id:
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
        source_count = db.scalar(
            select(func.count())
            .select_from(KnowledgeSource)
            .where(
                KnowledgeSource.tenant_id == tenant_id,
                KnowledgeSource.knowledge_base_id == candidate.knowledge_base_id,
            )
        ) or 0
        source_document_count = db.scalar(
            select(func.count())
            .select_from(Document)
            .where(
                Document.tenant_id == tenant_id,
                Document.knowledge_base_id == candidate.knowledge_base_id,
                Document.source_id.is_not(None),
            )
        ) or 0
        if source_count != 0 or source_document_count != 0:
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_STATE_DRIFTED")
        knowledge_base = db.get(KnowledgeBase, candidate.knowledge_base_id)
        if knowledge_base is None or knowledge_base.tenant_id != tenant_id:
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
        binding = db.get(KnowledgeRuntimeBinding, candidate.binding_id)
        if (
            binding is None
            or binding.tenant_id != tenant_id
            or binding.knowledge_base_id != candidate.knowledge_base_id
            or binding.status != "ACTIVE"
            or binding.credential_ref != candidate.credential_ref
        ):
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
        retiring_credential_refs.add(candidate.credential_ref)
        binding.status = "RETIRED"
        knowledge_base.status = "INACTIVE"
    db.flush()
    for credential_ref in sorted(retiring_credential_refs, key=str):
        live_references = db.scalar(
            select(func.count())
            .select_from(KnowledgeRuntimeBinding)
            .where(
                KnowledgeRuntimeBinding.credential_ref == credential_ref,
                KnowledgeRuntimeBinding.status.in_(("PROVISIONING", "ACTIVE")),
            )
        )
        if live_references != 0:
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
        result = db.execute(
            update(secret_records)
            .where(
                secret_records.c.secret_id == credential_ref,
                secret_records.c.tenant_id == tenant_id,
                secret_records.c.secret_type == "DIFY_DATASET_SERVICE_TOKEN",
                secret_records.c.status == "ACTIVE",
            )
            .values(status="RETIRED", updated_at=datetime.now(timezone.utc))
        )
        if result.rowcount != 1:
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
    db.flush()
    postcondition = _inventory_fixture_roots(db, tenant_id=tenant_id)
    if product_survivor:
        if (
            postcondition.active_kb_count != 1
            or len(postcondition.product_survivor_candidates) != 1
            or postcondition.canonical_candidates
            or postcondition.legacy_owned_candidates
            or postcondition.unowned_active_count != 0
            or postcondition.product_survivor_candidates[0].ownership_fingerprint
            != validation.survivor_fingerprint
        ):
            raise ProductSmokeError(
                "DEMO_UPLOAD_FIXTURE_REMEDIATION_POSTCONDITION_FAILED"
            )
    elif (
        postcondition.active_kb_count != 1
        or len(postcondition.canonical_candidates) != 1
        or postcondition.product_survivor_candidates
        or postcondition.legacy_owned_candidates
        or postcondition.unowned_active_count != 0
    ):
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_REMEDIATION_POSTCONDITION_FAILED")
    return _FixtureRemediation(
        survivor_knowledge_base_id=survivor.knowledge_base_id,
        survivor_kind=survivor.kind,
        survivor_fingerprint_sha256=validation.survivor_fingerprint_sha256,
        retired_root_count=len(retiring),
        retiring_runtime_dataset_orphan_count=(
            len(validation.retiring_dataset_probes) if product_survivor else 0
        ),
        retiring_runtime_dataset_probe_sha256=(
            validation.retiring_dataset_probe_sha256 if product_survivor else None
        ),
        document_cleanup_target_count=0,
    )


def _resolve_or_create_fixture_identity(
    db,
    *,
    tenant_id: uuid.UUID,
    display_name: str,
) -> tuple[User, TenantMembership]:
    matches = tuple(
        db.execute(
            select(User, TenantMembership)
            .join(TenantMembership, TenantMembership.user_id == User.user_id)
            .where(
                TenantMembership.tenant_id == tenant_id,
                User.primary_display_name == display_name,
            )
        )
    )
    if len(matches) > 1:
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_IDENTITY_AMBIGUOUS")
    if matches:
        user, membership = matches[0]
        if user.status != "ACTIVE" or membership.membership_status != "ACTIVE":
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_IDENTITY_AMBIGUOUS")
        return user, membership
    user = User(primary_display_name=display_name, status="ACTIVE")
    db.add(user)
    db.flush()
    membership = TenantMembership(
        tenant_id=tenant_id,
        user_id=user.user_id,
        membership_status="ACTIVE",
    )
    db.add(membership)
    db.flush()
    return user, membership


def _resolve_demo_upload_fixture(db, *, tenant_id: uuid.UUID) -> _DemoUploadFixture:
    inventory = _inventory_fixture_roots(
        db,
        tenant_id=tenant_id,
        lock_tenant=True,
    )
    if (
        inventory.active_kb_count != 1
        or (
            len(inventory.canonical_candidates)
            + len(inventory.product_survivor_candidates)
            != 1
        )
        or inventory.legacy_owned_candidates
        or inventory.unowned_active_count != 0
    ):
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
    candidate = _select_fixture_survivor(inventory)
    tenant = db.get(Tenant, tenant_id)
    knowledge_base = db.get(KnowledgeBase, candidate.knowledge_base_id)
    binding = _active_dify_binding_and_credential(
        db,
        tenant_id=tenant_id,
        knowledge_base_id=candidate.knowledge_base_id,
    )
    if tenant is None or knowledge_base is None or binding is None:
        raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
    uploader, uploader_membership = _resolve_or_create_fixture_identity(
        db,
        tenant_id=tenant_id,
        display_name=_CANONICAL_UPLOADER_NAME,
    )
    denied_user, denied_membership = _resolve_or_create_fixture_identity(
        db,
        tenant_id=tenant_id,
        display_name=_CANONICAL_DENIED_NAME,
    )
    return _DemoUploadFixture(
        tenant=tenant,
        knowledge_base=knowledge_base,
        binding=binding,
        uploader=uploader,
        uploader_membership=uploader_membership,
        denied_user=denied_user,
        denied_membership=denied_membership,
    )


def _owned_stale_document_ids(
    db,
    *,
    tenant_id: uuid.UUID,
    knowledge_base_id: uuid.UUID,
    uploader_membership_id: uuid.UUID,
) -> tuple[uuid.UUID, ...]:
    documents = tuple(
        db.scalars(
            select(Document)
            .where(
                Document.tenant_id == tenant_id,
                Document.knowledge_base_id == knowledge_base_id,
                Document.source_id.is_(None),
                Document.created_by_membership_id == uploader_membership_id,
                Document.lifecycle_status.in_(("ACTIVE", "DELETING")),
            )
            .order_by(Document.created_at, Document.document_id)
        )
    )
    for document in documents:
        uploaded = tuple(
            db.scalars(
                select(UploadedFile).where(
                    UploadedFile.tenant_id == tenant_id,
                    UploadedFile.document_id == document.document_id,
                )
            )
        )
        if (
            document.title not in _SMOKE_DOCUMENT_TITLES
            or not uploaded
            or any(row.original_filename not in _SMOKE_UPLOAD_FILENAMES for row in uploaded)
        ):
            raise ProductSmokeError("DEMO_UPLOAD_FIXTURE_OWNERSHIP_AMBIGUOUS")
    return tuple(document.document_id for document in documents)


def _reconcile_owned_fixture_state(
    session_factory,
    *,
    context: AIBoxIdentityContext,
    knowledge_base_id: uuid.UUID,
) -> None:
    with session_factory() as db:
        document_ids = _owned_stale_document_ids(
            db,
            tenant_id=context.tenant.tenant_id,
            knowledge_base_id=knowledge_base_id,
            uploader_membership_id=context.membership.membership_id,
        )
    for document_id in document_ids:
        with session_factory() as db:
            result = ManualUploadCleanupService.request(
                db,
                context=context,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
                dispatcher=PgQueuerBackgroundJobDispatcher(db),
            )
            if result.status not in {"DELETING", "DELETED"}:
                raise ProductSmokeError("stale fixture cleanup did not start")
        _wait_until_deleted(
            session_factory,
            tenant_id=context.tenant.tenant_id,
            document_id=document_id,
        )


class _RuntimeMustNotBeCalled:
    def resolve(self, *args, **kwargs):
        del args, kwargs
        raise ProductSmokeError("runtime called for denied query")


def _required_uuid_environment(name: str) -> uuid.UUID:
    raw = os.environ.get(name, "").strip()
    try:
        return uuid.UUID(raw)
    except (ValueError, AttributeError):
        raise ProductSmokeError(f"{name} must be an exact UUID") from None


def _preflight_target(db, *, settings, secret_store) -> _DemoTarget:
    tenant_id = _required_uuid_environment("AI_BOX_DEMO_TENANT_ID")
    deployment_id = _required_uuid_environment("AI_BOX_DEMO_DEPLOYMENT_ID")
    tenant = db.get(Tenant, tenant_id)
    deployment = db.get(Deployment, deployment_id)
    if tenant is None or tenant.status != "ACTIVE":
        raise ProductSmokeError("DEMO_UPLOAD:BLOCKED:TARGET_UNAVAILABLE")
    if (
        deployment is None
        or deployment.tenant_id != tenant_id
        or deployment.deployment_mode != settings.deployment_mode
        or deployment.environment != settings.deployment_environment
        or deployment.lifecycle_status != "ACTIVE"
    ):
        raise ProductSmokeError("DEMO_UPLOAD:BLOCKED:TARGET_UNAVAILABLE")
    try:
        binding = AnswerRuntimeBindingResolver.resolve(
            db,
            tenant_id=tenant_id,
            runtime_type="DIFY",
        )
        credential = secret_store.read(db, tenant_id, binding.credential_ref)
    except Exception:
        db.rollback()
        raise ProductSmokeError(
            "DEMO_UPLOAD:BLOCKED:ANSWER_RUNTIME_BINDING_UNAVAILABLE"
        ) from None
    if not isinstance(credential, str) or not credential.strip():
        db.rollback()
        raise ProductSmokeError(
            "DEMO_UPLOAD:BLOCKED:ANSWER_RUNTIME_BINDING_UNAVAILABLE"
        )
    db.rollback()
    return _DemoTarget(tenant_id=tenant_id, deployment_id=deployment_id)


def _assert_locator(locator: dict[str, object], expected_kind: str) -> None:
    if locator.get("kind") != expected_kind:
        raise ProductSmokeError("citation locator kind mismatch")
    if expected_kind == "pdf" and not isinstance(locator.get("page"), int):
        raise ProductSmokeError("PDF citation page is unavailable")
    if expected_kind == "pptx" and not isinstance(locator.get("slide"), int):
        raise ProductSmokeError("PPTX citation slide is unavailable")
    if expected_kind == "xlsx" and not (
        isinstance(locator.get("sheet"), str)
        and all(
            isinstance(locator.get(name), int)
            for name in (
                "row_start",
                "row_end",
                "column_start",
                "column_end",
            )
        )
    ):
        raise ProductSmokeError("XLSX citation range is unavailable")
    if expected_kind == "docx" and not (
        isinstance(locator.get("heading_path"), list)
        and isinstance(locator.get("block_start"), int)
        and isinstance(locator.get("block_end"), int)
    ):
        raise ProductSmokeError("DOCX citation section is unavailable")


def _wait_until_ready(
    session_factory,
    *,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    document_version_id: uuid.UUID,
    expected_kind: str,
    deadline_seconds: int | None = None,
) -> _ReadyEvidence:
    if deadline_seconds is None:
        deadline_seconds = _demo_ready_deadline_seconds()
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        with session_factory() as db:
            version = db.get(DocumentVersion, document_version_id)
            document = db.get(Document, document_id)
            mapping = db.scalar(
                select(KnowledgeRuntimeMapping)
                .where(
                    KnowledgeRuntimeMapping.tenant_id == tenant_id,
                    KnowledgeRuntimeMapping.document_version_id
                    == document_version_id,
                )
                .order_by(KnowledgeRuntimeMapping.created_at.desc())
                .limit(1)
            )
            if version is None or document is None:
                raise ProductSmokeError("Product upload rows disappeared")
            if version.readiness_status == "FAILED" or (
                mapping is not None and mapping.status == "FAILED"
            ):
                code = mapping.last_error if mapping is not None else "UNKNOWN"
                raise ProductSmokeError(f"runtime ingestion failed: {code}")
            if (
                version.readiness_status == "READY"
                and document.active_document_version_id == document_version_id
                and mapping is not None
                and mapping.status == "READY"
                and mapping.runtime_document_id is not None
                and mapping.last_validated_at is not None
            ):
                rows = tuple(
                    db.scalars(
                        select(CitationEvidenceMapping).where(
                            CitationEvidenceMapping.runtime_mapping_id
                            == mapping.mapping_id
                        )
                    )
                )
                if rows:
                    evidence = tuple(
                        (dict(row.locator_json), row.content_hash) for row in rows
                    )
                    for locator, content_hash in evidence:
                        _assert_locator(locator, expected_kind)
                        if re.fullmatch(r"[0-9a-f]{64}", content_hash) is None:
                            raise ProductSmokeError("citation content hash is invalid")
                    return _ReadyEvidence(
                        mapping_id=mapping.mapping_id,
                        document_id=document_id,
                        document_version_id=document_version_id,
                        evidence=evidence,
                    )
        time.sleep(1)
    raise ProductSmokeError("Product READY deadline exceeded")


def _assert_original(
    session_factory,
    *,
    file_store: LocalOriginalFileStore,
    uploaded_file_id: uuid.UUID,
    document_version_id: uuid.UUID,
    fixture: bytes,
) -> None:
    with session_factory() as db:
        version = db.get(DocumentVersion, document_version_id)
        uploaded = db.get(UploadedFile, uploaded_file_id)
        if version is None or uploaded is None:
            raise ProductSmokeError("upload integrity rows are unavailable")
        fixture_hash = hashlib.sha256(fixture).hexdigest()
        if (
            uploaded.size_bytes != len(fixture)
            or uploaded.sha256 != fixture_hash
            or version.content_hash != fixture_hash
        ):
            raise ProductSmokeError("Product original metadata mismatch")
        with file_store.open(uploaded.storage_key) as original:
            if original.read() != fixture:
                raise ProductSmokeError("OriginalFileStore content mismatch")


def _execute_and_validate_qna(
    session_factory,
    *,
    context: AIBoxIdentityContext,
    knowledge_base_id: uuid.UUID,
    question: str,
    ready: _ReadyEvidence,
    retrieval_provider: DifyRetrievalAdapterProvider,
    workflow_provider: DifyAnswerWorkflowProvider,
) -> tuple[_HistoricalCitationSnapshot, ...]:
    with session_factory() as db:
        turn = ConversationQueryService.execute(
            db,
            context=context,
            request=ConversationQueryRequest(
                knowledge_base_id=knowledge_base_id,
                question=question,
            ),
            retrieval_provider=retrieval_provider,
            workflow_provider=workflow_provider,
        )
        if turn.message.answer_status not in {AnswerStatus.ANSWERED, AnswerStatus.PARTIAL}:
            raise ProductSmokeError("Product Q&A did not return a citable answer")
        if not turn.message.content.strip() or not turn.citations:
            raise ProductSmokeError("Product Q&A answer or citation is unavailable")
        if any(
            citation.document_id != ready.document_id
            or citation.document_version_id != ready.document_version_id
            for citation in turn.citations
        ):
            raise ProductSmokeError("Product Q&A cited the wrong document version")

        conversation = db.get(Conversation, turn.conversation_id)
        message = db.get(Message, turn.message.message_id)
        messages = tuple(
            db.scalars(
                select(Message)
                .where(Message.conversation_id == turn.conversation_id)
                .order_by(Message.ordinal)
            )
        )
        citations = tuple(
            db.scalars(
                select(MessageCitation).where(
                    MessageCitation.message_id == turn.message.message_id
                )
            )
        )
        if (
            conversation is None
            or message is None
            or [row.role for row in messages] != ["USER", "ASSISTANT"]
            or len(citations) != len(turn.citations)
        ):
            raise ProductSmokeError("Conversation or Citation persistence mismatch")
        evidence_locators = [locator for locator, _hash in ready.evidence]
        for citation in citations:
            if (
                citation.document_id != ready.document_id
                or citation.document_version_id != ready.document_version_id
                or citation.locator_json not in evidence_locators
            ):
                raise ProductSmokeError("Persisted Citation evidence mismatch")
        return tuple(
            _HistoricalCitationSnapshot(
                citation_id=citation.citation_id,
                message_id=citation.message_id,
                document_id=citation.document_id,
                document_version_id=citation.document_version_id,
                locator_json=dict(citation.locator_json),
                display_snapshot_json=dict(citation.display_snapshot_json),
                source_snapshot_json=dict(citation.source_snapshot_json),
            )
            for citation in citations
        )


def _assert_permission_denied_audit(
    session_factory,
    *,
    tenant_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> None:
    with session_factory() as db:
        event = db.scalar(
            select(Event)
            .where(
                Event.tenant_id == tenant_id,
                Event.actor_id == actor_id,
                Event.event_type == "permission.denied",
            )
            .order_by(Event.occurred_at.desc())
            .limit(1)
        )
        if event is None or event.payload.get("requested_scope") != "KNOWLEDGE_QUERY":
            raise ProductSmokeError("permission.denied audit is unavailable")


def _wait_until_deleted(
    session_factory,
    *,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    deadline_seconds: int | None = None,
) -> None:
    if deadline_seconds is None:
        deadline_seconds = _demo_cleanup_deadline_seconds()
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        with session_factory() as db:
            document = db.get(Document, document_id)
            if document is None or document.tenant_id != tenant_id:
                raise ProductSmokeError("cleanup target disappeared")
            if document.lifecycle_status == "DELETED":
                mappings = tuple(
                    db.scalars(
                        select(KnowledgeRuntimeMapping).where(
                            KnowledgeRuntimeMapping.tenant_id == tenant_id,
                            KnowledgeRuntimeMapping.document_id == document_id,
                        )
                    )
                )
                uploaded = tuple(
                    db.scalars(
                        select(UploadedFile).where(
                            UploadedFile.tenant_id == tenant_id,
                            UploadedFile.document_id == document_id,
                        )
                    )
                )
                if (
                    document.active_document_version_id is not None
                    or any(mapping.status != "RETIRED" for mapping in mappings)
                    or any(row.deleted_at is None for row in uploaded)
                ):
                    raise ProductSmokeError("cleanup postcondition mismatch")
                return
        time.sleep(1)
    raise ProductSmokeError("Product cleanup deadline exceeded")


def _assert_cleanup_audit(
    session_factory,
    *,
    tenant_id: uuid.UUID,
    document_ids: tuple[uuid.UUID, ...],
) -> None:
    with session_factory() as db:
        for document_id in document_ids:
            for event_type in (
                "document.cleanup_requested",
                "document.cleanup_succeeded",
            ):
                event = db.scalar(
                    select(Event.event_id)
                    .where(
                        Event.tenant_id == tenant_id,
                        Event.event_type == event_type,
                        Event.resource_type == "document",
                        Event.resource_id == str(document_id),
                    )
                    .limit(1)
                )
                if event is None:
                    raise ProductSmokeError("cleanup audit is unavailable")


def _assert_historical_citations_preserved(
    session_factory,
    *,
    snapshots: tuple[_HistoricalCitationSnapshot, ...],
) -> None:
    if not snapshots:
        raise ProductSmokeError("historical Citation snapshot is unavailable")
    with session_factory() as db:
        for snapshot in snapshots:
            citation = db.get(MessageCitation, snapshot.citation_id)
            message = db.get(Message, snapshot.message_id)
            if citation is None or message is None:
                raise ProductSmokeError("historical Citation was removed by cleanup")
            if (
                citation.message_id != snapshot.message_id
                or citation.document_id != snapshot.document_id
                or citation.document_version_id != snapshot.document_version_id
                or citation.locator_json != snapshot.locator_json
                or citation.display_snapshot_json != snapshot.display_snapshot_json
                or citation.source_snapshot_json != snapshot.source_snapshot_json
            ):
                raise ProductSmokeError("historical Citation changed during cleanup")


def _assert_post_delete_invalidation(
    session_factory,
    *,
    context: AIBoxIdentityContext,
    knowledge_base_id: uuid.UUID,
    document_ids: tuple[uuid.UUID, ...],
    questions: tuple[str, ...],
    retrieval_provider: DifyRetrievalAdapterProvider,
    workflow_provider: DifyAnswerWorkflowProvider,
) -> None:
    for question in questions:
        with session_factory() as db:
            turn = ConversationQueryService.execute(
                db,
                context=context,
                request=ConversationQueryRequest(
                    knowledge_base_id=knowledge_base_id,
                    question=question,
                ),
                retrieval_provider=retrieval_provider,
                workflow_provider=workflow_provider,
            )
            if turn.message.answer_status is not AnswerStatus.DENIED or turn.citations:
                raise ProductSmokeError("deleted evidence remained queryable")
    with session_factory() as db:
        active = db.scalar(
            select(KnowledgeRuntimeMapping.mapping_id)
            .where(
                KnowledgeRuntimeMapping.tenant_id == context.tenant.tenant_id,
                KnowledgeRuntimeMapping.knowledge_base_id == knowledge_base_id,
                KnowledgeRuntimeMapping.document_id.in_(document_ids),
                KnowledgeRuntimeMapping.status == "READY",
            )
            .limit(1)
        )
        owned_mapping_ids = set(
            db.scalars(
                select(KnowledgeRuntimeMapping.mapping_id).where(
                    KnowledgeRuntimeMapping.tenant_id == context.tenant.tenant_id,
                    KnowledgeRuntimeMapping.knowledge_base_id == knowledge_base_id,
                    KnowledgeRuntimeMapping.document_id.in_(document_ids),
                )
            )
        )
        scope = KnowledgePermissionScopeService.resolve(
            db,
            context=context,
            runtime_type="DIFY",
            knowledge_base_id=knowledge_base_id,
        )
        allowed_mapping_ids = {
            mapping_id
            for target in scope.targets
            for mapping_id in target.allowed_runtime_mapping_ids
        }
        if active is not None or owned_mapping_ids.intersection(allowed_mapping_ids):
            raise ProductSmokeError("deleted runtime mapping remained authorized")


def run_four_format_demo() -> str:
    started_at = datetime.now(timezone.utc)
    monotonic_start = time.monotonic()
    settings = get_settings()
    source_commit_sha = (settings.source_commit_sha or "").strip()
    if _SOURCE_COMMIT_PATTERN.fullmatch(source_commit_sha) is None:
        raise ProductSmokeError("source commit must be exact lowercase SHA-1")
    base_url = os.environ.get("DIFY_COMPAT_BASE_URL", "http://127.0.0.1:8082")
    session_factory = get_session_factory()
    secret_store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
    file_store = LocalOriginalFileStore(settings.original_filestore_root)

    with session_factory() as db:
        target = _preflight_target(
            db,
            settings=settings,
            secret_store=secret_store,
        )

    with session_factory() as db:
        fixture = _resolve_demo_upload_fixture(db, tenant_id=target.tenant_id)
        db.commit()
        uploader_context = _context(
            tenant=fixture.tenant,
            user=fixture.uploader,
            membership=fixture.uploader_membership,
        )
        denied_context = _context(
            tenant=fixture.tenant,
            user=fixture.denied_user,
            membership=fixture.denied_membership,
        )
        knowledge_base_id = fixture.knowledge_base.knowledge_base_id

    _reconcile_owned_fixture_state(
        session_factory,
        context=uploader_context,
        knowledge_base_id=knowledge_base_id,
    )
    marker_base = f"aibox demo upload {time.time_ns()}"
    fixtures = build_demo_fixtures(marker_base)
    extensions = {"PDF": "pdf", "DOCX": "docx", "XLSX": "xlsx", "PPTX": "pptx"}
    uploads = {}
    for format_name in _FORMAT_ORDER:
        with session_factory() as db:
            uploads[format_name] = ManualUploadService.create(
                db,
                context=uploader_context,
                knowledge_base_id=knowledge_base_id,
                file_stream=io.BytesIO(fixtures[format_name]),
                original_filename=f"demo-four-format.{extensions[format_name]}",
                title=f"Demo {format_name} Evidence",
                file_store=file_store,
                max_bytes=settings.manual_upload_max_bytes,
                dispatcher=PgQueuerBackgroundJobDispatcher(db),
            )

    ready = {}
    for format_name in _FORMAT_ORDER:
        upload = uploads[format_name]
        ready[format_name] = _wait_until_ready(
            session_factory,
            tenant_id=target.tenant_id,
            document_id=upload.document_id,
            document_version_id=upload.document_version_id,
            expected_kind=format_name.lower(),
        )
        _assert_original(
            session_factory,
            file_store=file_store,
            uploaded_file_id=upload.uploaded_file_id,
            document_version_id=upload.document_version_id,
            fixture=fixtures[format_name],
        )

    retrieval_provider = DifyRetrievalAdapterProvider(
        secret_store=secret_store,
        base_url=base_url,
        timeout_seconds=20,
    )
    workflow_provider = DifyAnswerWorkflowProvider(
        secret_store=secret_store,
        base_url=base_url,
        timeout_seconds=120,
    )
    questions = {
        format_name: f"What approved term is listed for {marker_base} {format_name.lower()}?"
        for format_name in _FORMAT_ORDER
    }
    historical_citations: list[_HistoricalCitationSnapshot] = []
    for format_name in _FORMAT_ORDER:
        historical_citations.extend(
            _execute_and_validate_qna(
                session_factory,
                context=uploader_context,
                knowledge_base_id=knowledge_base_id,
                question=questions[format_name],
                ready=ready[format_name],
                retrieval_provider=retrieval_provider,
                workflow_provider=workflow_provider,
            )
        )

    pdf_v1 = ready["PDF"]
    pdf_v2_fixture = _pdf_fixture(f"{marker_base} pdf version two")
    with session_factory() as db:
        document = db.get(Document, uploads["PDF"].document_id)
        if document is None or document.active_document_version_id != pdf_v1.document_version_id:
            raise ProductSmokeError("PDF v1 is not active before incremental update")
        pdf_v2 = ManualUploadService.create_version(
            db,
            context=uploader_context,
            knowledge_base_id=knowledge_base_id,
            document_id=uploads["PDF"].document_id,
            file_stream=io.BytesIO(pdf_v2_fixture),
            original_filename="demo-four-format-v2.pdf",
            file_store=file_store,
            max_bytes=settings.manual_upload_max_bytes,
            dispatcher=PgQueuerBackgroundJobDispatcher(db),
        )
    with session_factory() as db:
        document = db.get(Document, pdf_v2.document_id)
        if document is None or document.active_document_version_id != pdf_v1.document_version_id:
            raise ProductSmokeError("PDF v1 changed before v2 validation")
    pdf_v2_ready = _wait_until_ready(
        session_factory,
        tenant_id=target.tenant_id,
        document_id=pdf_v2.document_id,
        document_version_id=pdf_v2.document_version_id,
        expected_kind="pdf",
    )
    with session_factory() as db:
        scope = KnowledgePermissionScopeService.resolve(
            db,
            context=uploader_context,
            runtime_type="DIFY",
            knowledge_base_id=knowledge_base_id,
        )
        allowed = {
            mapping_id
            for target_scope in scope.targets
            for mapping_id in target_scope.allowed_runtime_mapping_ids
        }
        if pdf_v2_ready.mapping_id not in allowed or pdf_v1.mapping_id in allowed:
            raise ProductSmokeError("incremental active mapping switch failed")
    v2_question = f"What approved term is listed for {marker_base} pdf version two?"
    historical_citations.extend(
        _execute_and_validate_qna(
            session_factory,
            context=uploader_context,
            knowledge_base_id=knowledge_base_id,
            question=v2_question,
            ready=pdf_v2_ready,
            retrieval_provider=retrieval_provider,
            workflow_provider=workflow_provider,
        )
    )

    denied_guard = _RuntimeMustNotBeCalled()
    with session_factory() as db:
        denied = ConversationQueryService.execute(
            db,
            context=denied_context,
            request=ConversationQueryRequest(
                knowledge_base_id=knowledge_base_id,
                question=v2_question,
            ),
            retrieval_provider=denied_guard,
            workflow_provider=denied_guard,
        )
        if denied.message.answer_status is not AnswerStatus.DENIED or denied.citations:
            raise ProductSmokeError("ungranted membership did not fail closed")
    _assert_permission_denied_audit(
        session_factory,
        tenant_id=target.tenant_id,
        actor_id=denied_context.user.user_id,
    )

    document_ids = tuple(uploads[name].document_id for name in _FORMAT_ORDER)
    for document_id in document_ids:
        with session_factory() as db:
            result = ManualUploadCleanupService.request(
                db,
                context=uploader_context,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
                dispatcher=PgQueuerBackgroundJobDispatcher(db),
            )
            if result.status != "DELETING":
                raise ProductSmokeError("document cleanup did not start")
    for document_id in document_ids:
        _wait_until_deleted(
            session_factory,
            tenant_id=target.tenant_id,
            document_id=document_id,
        )
    _assert_cleanup_audit(
        session_factory,
        tenant_id=target.tenant_id,
        document_ids=document_ids,
    )
    _assert_historical_citations_preserved(
        session_factory,
        snapshots=tuple(historical_citations),
    )
    _assert_post_delete_invalidation(
        session_factory,
        context=uploader_context,
        knowledge_base_id=knowledge_base_id,
        document_ids=document_ids,
        questions=tuple(questions.values()) + (v2_question,),
        retrieval_provider=retrieval_provider,
        workflow_provider=workflow_provider,
    )

    finished_at = datetime.now(timezone.utc)
    receipt = build_demo_receipt(
        source_commit_sha=source_commit_sha,
        started_at=started_at,
        finished_at=finished_at,
        duration_seconds=int(time.monotonic() - monotonic_start),
        format_results={name: "PASS" for name in _FORMAT_ORDER},
        gates={name: "PASS" for name in _DEMO_GATE_NAMES},
    )
    return canonical_demo_receipt(receipt)


def _run_ci_single_format_smoke() -> None:
    settings = get_settings()
    base_url = os.environ.get("DIFY_COMPAT_BASE_URL", "http://127.0.0.1:8082")
    console, api_token = _console(base_url)
    del console

    session_factory = get_session_factory()
    secret_store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
    file_store = LocalOriginalFileStore(settings.original_filestore_root)

    with session_factory() as db:
        tenant = Tenant(name=f"Product smoke {time.time_ns()}", status="ACTIVE")
        uploader = User(primary_display_name="Product Smoke Uploader", status="ACTIVE")
        denied_user = User(primary_display_name="Product Smoke Denied", status="ACTIVE")
        db.add_all([tenant, uploader, denied_user])
        db.flush()
        deployment = Deployment(
            tenant_id=tenant.tenant_id,
            deployment_mode=settings.deployment_mode,
            compliance_profile="STANDARD",
            compliance_policy_version=None,
            environment=settings.deployment_environment,
            lifecycle_status="ACTIVE",
            health_status="UNKNOWN",
            platform_version=settings.app_version,
        )
        uploader_membership = TenantMembership(
            tenant_id=tenant.tenant_id,
            user_id=uploader.user_id,
            membership_status="ACTIVE",
        )
        denied_membership = TenantMembership(
            tenant_id=tenant.tenant_id,
            user_id=denied_user.user_id,
            membership_status="ACTIVE",
        )
        knowledge_base = KnowledgeBase(
            tenant_id=tenant.tenant_id,
            name="Product Manual Upload Smoke",
            status="ACTIVE",
        )
        db.add_all(
            [deployment, uploader_membership, denied_membership, knowledge_base]
        )
        db.flush()
        binding = RuntimeBindingService.begin(
            db,
            tenant_id=tenant.tenant_id,
            knowledge_base_id=knowledge_base.knowledge_base_id,
            runtime_type="DIFY",
        )
        db.commit()

        transport = UrllibJsonTransport(
            base_url=base_url,
            api_token=api_token,
            timeout_seconds=20,
        )
        provisioned = DifyRuntimeBootstrapAdapter(transport).provision_dataset(
            knowledge_base_id=knowledge_base.knowledge_base_id,
            runtime_generation_id=binding.runtime_generation_id,
        )
        credential_ref = secret_store.store(
            db,
            tenant.tenant_id,
            "DIFY_DATASET_SERVICE_TOKEN",
            api_token.get_secret_value(),
        )
        RuntimeBindingService.activate(
            db,
            tenant_id=tenant.tenant_id,
            binding_id=binding.binding_id,
            runtime_dataset_id=provisioned.runtime_dataset_id,
            credential_ref=credential_ref,
            validated_at=datetime.now(timezone.utc),
        )
        db.commit()

        uploader_context = _context(
            tenant=tenant,
            user=uploader,
            membership=uploader_membership,
        )
        denied_context = _context(
            tenant=tenant,
            user=denied_user,
            membership=denied_membership,
        )
        fixture = _docx_fixture(_MARKER)
        upload = ManualUploadService.create(
            db,
            context=uploader_context,
            knowledge_base_id=knowledge_base.knowledge_base_id,
            file_stream=io.BytesIO(fixture),
            original_filename="product-smoke.docx",
            title="Product Manual Upload Smoke",
            file_store=file_store,
            max_bytes=settings.manual_upload_max_bytes,
            dispatcher=PgQueuerBackgroundJobDispatcher(db),
        )
        if upload.status != "PROCESSING":
            raise ProductSmokeError("manual upload did not start in PROCESSING")
        tenant_id = tenant.tenant_id
        knowledge_base_id = knowledge_base.knowledge_base_id

    deadline = time.monotonic() + _demo_ready_deadline_seconds()
    mapping_id = None
    citations: tuple[CitationEvidenceMapping, ...] = ()
    while time.monotonic() < deadline:
        with session_factory() as db:
            version = db.get(DocumentVersion, upload.document_version_id)
            document = db.get(Document, upload.document_id)
            mapping = db.scalar(
                select(KnowledgeRuntimeMapping)
                .where(
                    KnowledgeRuntimeMapping.tenant_id == tenant_id,
                    KnowledgeRuntimeMapping.document_version_id
                    == upload.document_version_id,
                )
                .order_by(KnowledgeRuntimeMapping.created_at.desc())
                .limit(1)
            )
            if version is None or document is None:
                raise ProductSmokeError("Product upload rows disappeared")
            if version.readiness_status == "FAILED" or (
                mapping is not None and mapping.status == "FAILED"
            ):
                code = mapping.last_error if mapping is not None else "UNKNOWN"
                raise ProductSmokeError(f"runtime ingestion failed: {code}")
            if (
                version.readiness_status == "READY"
                and document.active_document_version_id
                == upload.document_version_id
                and mapping is not None
                and mapping.status == "READY"
                and mapping.runtime_document_id is not None
                and mapping.last_validated_at is not None
            ):
                citations = tuple(
                    db.scalars(
                        select(CitationEvidenceMapping).where(
                            CitationEvidenceMapping.runtime_mapping_id
                            == mapping.mapping_id
                        )
                    )
                )
                if citations:
                    mapping_id = mapping.mapping_id
                    break
        time.sleep(1)
    if mapping_id is None:
        raise ProductSmokeError("Product READY deadline exceeded")

    with session_factory() as db:
        version = db.get(DocumentVersion, upload.document_version_id)
        uploaded = db.get(UploadedFile, upload.uploaded_file_id)
        if version is None or uploaded is None:
            raise ProductSmokeError("upload integrity rows are unavailable")
        fixture_hash = hashlib.sha256(fixture).hexdigest()
        if (
            uploaded.size_bytes != len(fixture)
            or uploaded.sha256 != fixture_hash
            or version.content_hash != fixture_hash
        ):
            raise ProductSmokeError("Product original metadata mismatch")
        with file_store.open(uploaded.storage_key) as original:
            stored = original.read()
        if stored != fixture:
            raise ProductSmokeError("OriginalFileStore content mismatch")

        request = SecureRetrievalRequest(
            knowledge_base_id=knowledge_base_id,
            question=_MARKER,
            top_k=10,
        )
        provider = DifyRetrievalAdapterProvider(
            secret_store=secret_store,
            base_url=base_url,
            timeout_seconds=20,
        )
        authorized = SecureRetrievalService.retrieve(
            db,
            context=uploader_context,
            request=request,
            adapter_provider=provider,
        )
        if (
            authorized.decision is not KnowledgeScopeDecision.AUTHORIZED
            or authorized.context.is_empty
        ):
            raise ProductSmokeError("authorized Product retrieval returned no evidence")
        persisted = {
            (row.runtime_mapping_id, row.runtime_segment_id): row
            for row in citations
        }
        for item in authorized.context.items:
            evidence = persisted.get((item.runtime_mapping_id, item.runtime_segment_id))
            if (
                item.runtime_mapping_id != mapping_id
                or evidence is None
                or item.content_hash != evidence.content_hash
                or item.locator.model_dump(mode="json") != evidence.locator_json
            ):
                raise ProductSmokeError("Product citation evidence mismatch")
        if not any(_MARKER in item.text for item in authorized.context.items):
            raise ProductSmokeError("authorized evidence marker is missing")

        denied = SecureRetrievalService.retrieve(
            db,
            context=denied_context,
            request=request,
            adapter_provider=provider,
        )
        if (
            denied.decision is not KnowledgeScopeDecision.DENIED
            or not denied.context.is_empty
        ):
            raise ProductSmokeError("ungranted membership did not fail closed")

    print("Product Manual Upload to Dify 1.17 Product READY: PASS")


def main() -> None:
    tenant_target = os.environ.get("AI_BOX_DEMO_TENANT_ID", "").strip()
    deployment_target = os.environ.get("AI_BOX_DEMO_DEPLOYMENT_ID", "").strip()
    fixture_action = os.environ.get("AI_BOX_DEMO_FIXTURE_ACTION", "").strip()
    if bool(tenant_target) != bool(deployment_target):
        raise ProductSmokeError("both explicit Demo target IDs are required")
    if tenant_target and deployment_target:
        if fixture_action:
            if fixture_action not in {"INVENTORY", "REMEDIATE"}:
                raise ProductSmokeError(
                    "AI_BOX_DEMO_FIXTURE_ACTION must be INVENTORY or REMEDIATE"
                )
            settings = get_settings()
            session_factory = get_session_factory()
            secret_store = LocalEncryptedSecretStore(EnvironmentMasterKeyProvider())
            file_store = LocalOriginalFileStore(settings.original_filestore_root)
            with session_factory() as db:
                target = _preflight_target(
                    db,
                    settings=settings,
                    secret_store=secret_store,
                )
            if fixture_action == "INVENTORY":
                with session_factory() as db:
                    inventory = _inventory_fixture_roots(
                        db,
                        tenant_id=target.tenant_id,
                        file_store=file_store,
                    )
                print(
                    _canonical_fixture_inventory(
                        active_kb_count=inventory.active_kb_count,
                        canonical_candidate_count=len(inventory.canonical_candidates),
                        product_survivor_candidates=(
                            inventory.product_survivor_candidates
                        ),
                        legacy_owned_candidates=inventory.legacy_owned_candidates,
                        unowned_active_count=inventory.unowned_active_count,
                    )
                )
                return
            recovery_point_receipt_sha256 = os.environ.get(
                "AI_BOX_DEMO_RECOVERY_POINT_RECEIPT_SHA256", ""
            ).strip()
            if _SHA256_PATTERN.fullmatch(recovery_point_receipt_sha256) is None:
                raise ProductSmokeError(
                    "AI_BOX_DEMO_RECOVERY_POINT_RECEIPT_SHA256 must be an exact lowercase SHA-256"
                )
            expected_survivor_fingerprint_sha256 = os.environ.get(
                "AI_BOX_DEMO_EXPECTED_SURVIVOR_FINGERPRINT_SHA256", ""
            ).strip()
            with session_factory() as db:
                validation = _validate_fixture_survivor(
                    db,
                    tenant_id=target.tenant_id,
                    secret_store=secret_store,
                    base_url=settings.dify_internal_url,
                    file_store=file_store,
                    expected_survivor_fingerprint_sha256=(
                        expected_survivor_fingerprint_sha256 or None
                    ),
                )
            with session_factory() as db:
                historical_cleanup_targets = _historical_fixture_cleanup_targets(
                    db,
                    tenant_id=target.tenant_id,
                    validation=validation,
                    file_store=file_store,
                )
            if validation.retiring_dataset_probes and historical_cleanup_targets:
                raise ProductSmokeError(
                    "DEMO_UPLOAD_FIXTURE_HISTORICAL_CLEANUP_REQUIRED"
                )
            historical_original_proofs = {
                cleanup_target.knowledge_base_id:
                cleanup_target.historical_original_proof
                for cleanup_target in historical_cleanup_targets
            }
            for cleanup_target in historical_cleanup_targets:
                _request_historical_fixture_cleanup(
                    session_factory,
                    tenant_id=target.tenant_id,
                    target=cleanup_target,
                    file_store=file_store,
                    workspace_validation=validation,
                    secret_store=secret_store,
                    dify_base_url=settings.dify_internal_url,
                )
            with session_factory() as db:
                validation = _validate_fixture_survivor(
                    db,
                    tenant_id=target.tenant_id,
                    secret_store=secret_store,
                    base_url=settings.dify_internal_url,
                    file_store=file_store,
                    historical_original_proofs=historical_original_proofs,
                    expected_survivor_fingerprint_sha256=(
                        expected_survivor_fingerprint_sha256 or None
                    ),
                )
            with session_factory() as db:
                remediation = _remediate_fixture_roots(
                    db,
                    tenant_id=target.tenant_id,
                    validation=validation,
                    file_store=file_store,
                    historical_original_proofs=historical_original_proofs,
                )
                db.commit()
            print(
                _canonical_fixture_remediation(
                    remediation=remediation,
                    recovery_point_receipt_sha256=recovery_point_receipt_sha256,
                )
            )
            return
        print(run_four_format_demo())
        return
    if get_settings().deployment_environment != "TEST":
        raise ProductSmokeError("explicit Demo target IDs are required")
    _run_ci_single_format_smoke()


if __name__ == "__main__":
    main()
