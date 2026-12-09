#!/usr/bin/env python3
from __future__ import annotations

import os
from uuid import uuid4

from pydantic import SecretStr

from app.dify_runtime_adapter import DifyKnowledgeRuntimeAdapter, UrllibJsonTransport
from app.dify_runtime_bootstrap_adapter import (
    DifyConsoleBootstrapClient,
    DifyRuntimeBootstrapAdapter,
)
from app.evidence_normalizer import PptxLocator, make_evidence_chunk
from app.runtime_adapter import (
    RuntimeAdapterError,
    RuntimeAdapterErrorCode,
    RuntimeIngestRequest,
    RuntimeRetrievalRequest,
)


class CompatibilityProbeError(RuntimeError):
    pass


def main() -> None:
    base_url = os.environ.get("DIFY_COMPAT_BASE_URL", "http://127.0.0.1:8082")
    console = DifyConsoleBootstrapClient(
        base_url=base_url,
        runtime_version="1.17.0",
    )
    raw_password = os.environ.get("DIFY_SMOKE_ADMIN_PASSWORD", "").strip()
    if len(raw_password) < 32:
        raise CompatibilityProbeError("DIFY_SMOKE_ADMIN_PASSWORD is unavailable")
    admin_password = SecretStr(raw_password)
    admin_email = "runtime-smoke@aibox.invalid"
    try:
        console.setup_owner(
            email=admin_email,
            display_name="AI Box Runtime Smoke",
            password=admin_password,
        )
    except RuntimeAdapterError as exc:
        if exc.code is not RuntimeAdapterErrorCode.REJECTED:
            raise
    console.login(admin_email, admin_password)
    api_token = console.ensure_dataset_service_token()

    transport = UrllibJsonTransport(
        base_url=base_url,
        api_token=api_token,
        timeout_seconds=20,
    )
    provisioned = DifyRuntimeBootstrapAdapter(transport).provision_dataset(
        knowledge_base_id=uuid4(),
        runtime_generation_id=uuid4().hex,
    )
    dataset_id = provisioned.runtime_dataset_id

    adapter = DifyKnowledgeRuntimeAdapter(
        transport,
        indexing_timeout_seconds=120,
        poll_interval_seconds=1,
    )
    mapping_a = uuid4()
    mapping_b = uuid4()
    version_a = uuid4()
    version_b = uuid4()
    ingested_documents: list[str] = []
    try:
        result_a = adapter.ingest(
            RuntimeIngestRequest(
                runtime_dataset_id=dataset_id,
                runtime_mapping_id=mapping_a,
                document_version_id=version_a,
                chunks=(
                    make_evidence_chunk(
                        "aiboxscopeprobe alpha authorized evidence",
                        PptxLocator(slide=1),
                    ),
                    make_evidence_chunk(
                        "aiboxsecondprobe exact segment mapping",
                        PptxLocator(slide=2),
                    ),
                ),
            )
        )
        ingested_documents.append(result_a.runtime_document_id)
        result_b = adapter.ingest(
            RuntimeIngestRequest(
                runtime_dataset_id=dataset_id,
                runtime_mapping_id=mapping_b,
                document_version_id=version_b,
                chunks=(
                    make_evidence_chunk(
                        "aiboxscopeprobe beta unauthorized evidence",
                        PptxLocator(slide=3),
                    ),
                ),
            )
        )
        ingested_documents.append(result_b.runtime_document_id)

        candidates = adapter.retrieve(
            RuntimeRetrievalRequest(
                runtime_dataset_id=dataset_id,
                query="aiboxscopeprobe",
                allowed_runtime_mapping_ids=(mapping_a,),
                top_k=5,
            )
        )
        if not candidates:
            raise CompatibilityProbeError("Dify scoped retrieval returned no authorized evidence")
        if any(candidate.runtime_mapping_id != mapping_a for candidate in candidates):
            raise CompatibilityProbeError("Dify scoped retrieval returned an unauthorized mapping")
        if any("beta unauthorized" in candidate.text for candidate in candidates):
            raise CompatibilityProbeError("Dify metadata filter leaked an unauthorized document")

        empty_scope = adapter.retrieve(
            RuntimeRetrievalRequest(
                runtime_dataset_id=dataset_id,
                query="aiboxscopeprobe",
                allowed_runtime_mapping_ids=(),
                top_k=5,
            )
        )
        if empty_scope != ():
            raise CompatibilityProbeError("Empty runtime mapping scope did not fail closed")
    finally:
        for document_id in reversed(ingested_documents):
            try:
                adapter.retire_document(dataset_id, document_id)
            except Exception:
                pass

    print("Dify 1.17 runtime adapter compatibility: PASS")


if __name__ == "__main__":
    main()
