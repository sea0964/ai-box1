from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.dify_runtime_adapter import DifyKnowledgeRuntimeAdapter
from app.evidence_normalizer import PptxLocator, make_evidence_chunk
from app.runtime_adapter import (
    RuntimeAdapterError,
    RuntimeAdapterErrorCode,
    RuntimeIngestRequest,
    RuntimeRetrievalRequest,
)


class SequenceTransport:
    def __init__(self, responses: list[dict[str, Any] | RuntimeAdapterError]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, object]] = []

    def request(
        self,
        method: str,
        path: str,
        json_body: Mapping[str, object] | None = None,
        query: Mapping[str, str | int] | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "method": method,
                "path": path,
                "json_body": dict(json_body) if json_body is not None else None,
                "query": dict(query) if query is not None else None,
            }
        )
        if not self.responses:
            raise AssertionError("unexpected transport call")
        response = self.responses.pop(0)
        if isinstance(response, RuntimeAdapterError):
            raise response
        return response


@pytest.mark.parametrize(
    ("indexing_technique", "expected_search"),
    [("economy", "keyword_search"), ("high_quality", "semantic_search")],
)
def test_indexing_profile_selects_native_search_without_changing_scope(
    indexing_technique: str, expected_search: str,
) -> None:
    transport = SequenceTransport([{"records": []}])
    mapping = uuid4()
    adapter = DifyKnowledgeRuntimeAdapter(
        transport, indexing_technique=indexing_technique,
    )
    adapter.retrieve(RuntimeRetrievalRequest(
        runtime_dataset_id=str(uuid4()), query="驗收標記是什麼？",
        allowed_runtime_mapping_ids=(mapping,), top_k=5,
    ))
    model = transport.calls[0]["json_body"]["retrieval_model"]
    assert model["search_method"] == expected_search
    assert model["metadata_filtering_conditions"] == {
        "logical_operator": "and",
        "conditions": [{"name": "aibox_runtime_mapping_id",
                        "comparison_operator": "is", "value": str(mapping)}],
    }
    assert model["reranking_enable"] is False
    assert model["score_threshold_enabled"] is False


@pytest.mark.parametrize("technique,method", [("economy", "keyword_search"), ("high_quality", "semantic_search")])
def test_discovered_dataset_profile_controls_retrieval(technique, method):
    dataset = str(uuid4())
    payload = {"id": dataset, "provider": "vendor", "permission": "only_me",
               "indexing_technique": technique, "embedding_model": "bge-m3",
               "embedding_model_provider": "langgenius/ollama/ollama",
               "retrieval_model_dict": {"search_method": method,
                                        "reranking_enable": False,
                                        "score_threshold_enabled": False}}
    transport = SequenceTransport([payload, {"records": []}])
    adapter = DifyKnowledgeRuntimeAdapter(transport, discover_dataset_profile=True)
    adapter.retrieve(RuntimeRetrievalRequest(runtime_dataset_id=dataset, query="標記？",
        allowed_runtime_mapping_ids=(uuid4(),), top_k=5))
    assert transport.calls[0]["method"] == "GET"
    assert transport.calls[0]["path"] == f"/v1/datasets/{dataset}"
    assert transport.calls[1]["json_body"]["retrieval_model"]["search_method"] == method


def test_profile_discovery_does_not_call_runtime_for_empty_scope():
    transport = SequenceTransport([])
    adapter = DifyKnowledgeRuntimeAdapter(transport, discover_dataset_profile=True)
    assert adapter.retrieve(RuntimeRetrievalRequest(runtime_dataset_id=str(uuid4()),
        query="標記？", allowed_runtime_mapping_ids=(), top_k=5)) == ()
    assert transport.calls == []


@pytest.mark.parametrize("field,value", [
    ("id", str(uuid4())), ("provider", "external"), ("permission", "all_team_members"),
    ("indexing_technique", "unknown"), ("embedding_model", "other"),
    ("embedding_model_provider", "other"), ("retrieval_model_dict", None),
    ("retrieval_model_dict", {"search_method": "hybrid_search", "reranking_enable": False,
                              "score_threshold_enabled": False}),
])
def test_profile_discovery_rejects_unknown_profile_without_retrieval(field, value):
    dataset = str(uuid4())
    payload = {"id": dataset, "provider": "vendor", "permission": "only_me",
               "indexing_technique": "high_quality", "embedding_model": "bge-m3",
               "embedding_model_provider": "langgenius/ollama/ollama",
               "retrieval_model_dict": {"search_method": "semantic_search",
                                        "reranking_enable": False,
                                        "score_threshold_enabled": False}}
    payload[field] = value
    transport = SequenceTransport([payload])
    adapter = DifyKnowledgeRuntimeAdapter(transport, discover_dataset_profile=True)
    with pytest.raises(RuntimeAdapterError):
        adapter.retrieve(RuntimeRetrievalRequest(runtime_dataset_id=dataset, query="標記？",
            allowed_runtime_mapping_ids=(uuid4(),), top_k=5))
    assert len(transport.calls) == 1


def ids() -> dict[str, UUID]:
    return {
        "dataset": uuid4(),
        "document": uuid4(),
        "batch": uuid4(),
        "metadata": uuid4(),
        "mapping": uuid4(),
        "version": uuid4(),
        "segment_1": uuid4(),
        "segment_2": uuid4(),
    }


def make_ingest_request(values: dict[str, UUID]) -> RuntimeIngestRequest:
    return RuntimeIngestRequest(
        runtime_dataset_id=str(values["dataset"]),
        runtime_mapping_id=values["mapping"],
        document_version_id=values["version"],
        chunks=(
            make_evidence_chunk("退貨期限為七天", PptxLocator(slide=1)),
            make_evidence_chunk("特價品不適用退貨", PptxLocator(slide=2)),
        ),
    )


def metadata_response(values: dict[str, UUID]) -> dict[str, object]:
    return {
        "doc_metadata": [
            {
                "id": str(values["metadata"]),
                "name": "aibox_runtime_mapping_id",
                "type": "string",
                "count": 0,
            }
        ],
        "built_in_field_enabled": False,
    }


def segment_response(segment_id: UUID, document_id: UUID, content: str) -> dict[str, object]:
    return {
        "id": str(segment_id),
        "document_id": str(document_id),
        "position": 1,
        "content": content,
        "enabled": True,
        "status": "completed",
    }


def runtime_segment_content(values: dict[str, UUID], text: str, position: int) -> str:
    return f"{text}\n\n[aibox-runtime-segment:{values['mapping']}:{position}]"


def successful_ingest_responses(values: dict[str, UUID]) -> list[dict[str, Any]]:
    responses: list[dict[str, Any]] = [
        metadata_response(values),
        {
            "document": {"id": str(values["document"])},
            "batch": str(values["batch"]),
        },
        {
            "data": [
                {
                    "id": str(values["document"]),
                    "indexing_status": "indexing",
                    "error": None,
                }
            ]
        },
        {
            "data": [
                {
                    "id": str(values["document"]),
                    "indexing_status": "completed",
                    "error": None,
                }
            ]
        },
        {
            "data": [
                segment_response(uuid4(), values["document"], "AI Box runtime bootstrap")
            ],
            "has_more": False,
            "page": 1,
            "limit": 100,
            "total": 1,
            "doc_form": "text_model",
        },
        {},
        {
            "data": [
                segment_response(values["segment_1"], values["document"],
                                 runtime_segment_content(values, "退貨期限為七天", 1)),
                segment_response(values["segment_2"], values["document"],
                                 runtime_segment_content(values, "特價品不適用退貨", 2)),
            ],
            "doc_form": "text_model",
        },
        {"result": "success"},
    ]
    responses.extend(
        [
            {
                "query": {"content": "退貨期限為七天"},
                "records": [
                    retrieval_record(
                        mapping_id=values["mapping"],
                        document_id=values["document"],
                        segment_id=values["segment_1"],
                        text=runtime_segment_content(values, "退貨期限為七天", 1),
                    )
                ],
            },
            {
                "query": {"content": "特價品不適用退貨"},
                "records": [
                    retrieval_record(
                        mapping_id=values["mapping"],
                        document_id=values["document"],
                        segment_id=values["segment_2"],
                        text=runtime_segment_content(values, "特價品不適用退貨", 2),
                    )
                ],
            },
        ]
    )
    return responses


@pytest.mark.parametrize(
    "kwargs",
    [
        {"indexing_technique": "invalid"},
        {"indexing_timeout_seconds": float("nan")},
        {"indexing_timeout_seconds": 0},
        {"poll_interval_seconds": float("inf")},
        {"poll_interval_seconds": -1},
        {"segment_batch_size": 0},
        {"segment_batch_size": True},
    ],
)
def test_adapter_rejects_invalid_runtime_configuration(kwargs: dict[str, object]) -> None:
    with pytest.raises(RuntimeAdapterError) as exc_info:
        DifyKnowledgeRuntimeAdapter(SequenceTransport([]), **kwargs)

    assert exc_info.value.code is RuntimeAdapterErrorCode.CONFIGURATION


def test_ingest_discovers_profile_before_write_and_uses_it_for_readiness():
    values = ids()
    profile = {"id": str(values["dataset"]), "provider": "vendor", "permission": "only_me",
               "indexing_technique": "high_quality", "embedding_model": "bge-m3",
               "embedding_model_provider": "langgenius/ollama/ollama",
               "retrieval_model_dict": {"search_method": "semantic_search",
                                        "reranking_enable": False, "score_threshold_enabled": False}}
    responses = successful_ingest_responses(values)
    transport = SequenceTransport([profile, *responses[:-2], profile, responses[-2], profile, responses[-1]])
    adapter = DifyKnowledgeRuntimeAdapter(transport, discover_dataset_profile=True, sleep=lambda _: None)
    result = adapter.ingest(make_ingest_request(values))
    assert result.runtime_document_id == str(values["document"])
    create = next(c for c in transport.calls if c["path"].endswith("/create-by-text"))
    assert create["json_body"]["indexing_technique"] == "high_quality"
    searches = [c for c in transport.calls if c["path"].endswith("/retrieve")]
    assert len(searches) == 2
    assert all(c["json_body"]["retrieval_model"]["search_method"] == "semantic_search" for c in searches)


def test_ingest_replaces_seed_with_exact_chunks_then_publishes_mapping_metadata() -> None:
    values = ids()
    transport = SequenceTransport(successful_ingest_responses(values))
    sleeps: list[float] = []
    adapter = DifyKnowledgeRuntimeAdapter(
        transport,
        indexing_timeout_seconds=10,
        poll_interval_seconds=0.25,
        sleep=sleeps.append,
    )
    request = make_ingest_request(values)

    result = adapter.ingest(request)

    assert result.runtime_document_id == str(values["document"])
    assert [segment.runtime_segment_id for segment in result.segments] == [
        str(values["segment_1"]),
        str(values["segment_2"]),
    ]
    assert [segment.content_hash for segment in result.segments] == [
        chunk.content_hash for chunk in request.chunks
    ]
    assert sleeps == [0.25]

    assert transport.calls[0] == {
        "method": "GET",
        "path": f"/v1/datasets/{values['dataset']}/metadata",
        "json_body": None,
        "query": None,
    }
    create_document = transport.calls[1]
    assert create_document["method"] == "POST"
    assert create_document["path"] == f"/v1/datasets/{values['dataset']}/document/create-by-text"
    assert create_document["json_body"] == {
        "name": f"aibox-{values['version']}",
        "text": "AI Box runtime bootstrap",
        "indexing_technique": "economy",
        "doc_form": "text_model",
        "doc_language": "Chinese",
    }

    create_segments = transport.calls[6]
    assert create_segments["method"] == "POST"
    assert create_segments["json_body"] == {
        "segments": [
            {"content": runtime_segment_content(values, "退貨期限為七天", 1)},
            {"content": runtime_segment_content(values, "特價品不適用退貨", 2)},
        ]
    }

    publish_metadata = transport.calls[7]
    assert publish_metadata["path"] == f"/v1/datasets/{values['dataset']}/documents/metadata"
    assert publish_metadata["json_body"] == {
        "operation_data": [
            {
                "document_id": str(values["document"]),
                "metadata_list": [
                    {
                        "id": str(values["metadata"]),
                        "name": "aibox_runtime_mapping_id",
                        "value": str(values["mapping"]),
                    }
                ],
                "partial_update": True,
            }
        ]
    }


def test_identical_evidence_chunks_have_distinct_runtime_content_per_mapping_and_position() -> None:
    class EchoSegmentTransport:
        def __init__(self) -> None:
            self.contents: list[str] = []

        def request(self, method, path, json_body=None, query=None):
            assert method == "POST" and path.endswith("/segments")
            document_id = UUID(path.split("/")[5])
            contents = [item["content"] for item in json_body["segments"]]
            self.contents.extend(contents)
            return {"data": [
                segment_response(uuid4(), document_id, content)
                for content in contents
            ]}

    values_a = ids()
    values_b = ids()
    request_a = make_ingest_request(values_a)
    request_b = RuntimeIngestRequest(
        runtime_dataset_id=request_a.runtime_dataset_id,
        runtime_mapping_id=values_b["mapping"],
        document_version_id=values_b["version"],
        chunks=request_a.chunks,
    )
    transport = EchoSegmentTransport()
    adapter = DifyKnowledgeRuntimeAdapter(transport)

    refs_a = adapter._create_exact_segments(
        dataset_id=str(values_a["dataset"]),
        document_id=str(values_a["document"]), request=request_a,
    )
    refs_b = adapter._create_exact_segments(
        dataset_id=str(values_a["dataset"]),
        document_id=str(values_b["document"]), request=request_b,
    )

    assert len(transport.contents) == 4
    assert len(set(transport.contents)) == 4
    assert transport.contents[0].startswith(request_a.chunks[0].text)
    assert transport.contents[2].startswith(request_b.chunks[0].text)
    assert [ref.content_hash for ref in refs_a] == [chunk.content_hash for chunk in request_a.chunks]
    assert [ref.content_hash for ref in refs_b] == [chunk.content_hash for chunk in request_b.chunks]


def test_ingest_waits_after_empty_retrieval_until_each_exact_segment_is_retrievable() -> None:
    values = ids()
    responses = successful_ingest_responses(values)
    responses[-2:] = [
        {"query": {"content": "退貨期限為七天"}, "records": []},
        {"query": {"content": "特價品不適用退貨"}, "records": []},
        {
            "query": {"content": "退貨期限為七天"},
            "records": [
                retrieval_record(
                    mapping_id=values["mapping"],
                    document_id=values["document"],
                    segment_id=values["segment_1"],
                    text=runtime_segment_content(values, "退貨期限為七天", 1),
                )
            ],
        },
        {
            "query": {"content": "特價品不適用退貨"},
            "records": [
                retrieval_record(
                    mapping_id=values["mapping"],
                    document_id=values["document"],
                    segment_id=values["segment_2"],
                    text=runtime_segment_content(values, "特價品不適用退貨", 2),
                )
            ],
        },
    ]
    transport = SequenceTransport(responses)
    sleeps: list[float] = []

    result = DifyKnowledgeRuntimeAdapter(
        transport, poll_interval_seconds=0, sleep=sleeps.append
    ).ingest(make_ingest_request(values))

    assert result.runtime_document_id == str(values["document"])
    assert [call["path"] for call in transport.calls[-4:]] == [
        f"/v1/datasets/{values['dataset']}/retrieve",
        f"/v1/datasets/{values['dataset']}/retrieve",
        f"/v1/datasets/{values['dataset']}/retrieve",
        f"/v1/datasets/{values['dataset']}/retrieve",
    ]
    assert sleeps == [0, 0]


def test_ingest_fails_before_writes_when_mapping_metadata_is_missing_or_duplicated() -> None:
    values = ids()
    for response in (
        {"doc_metadata": [], "built_in_field_enabled": False},
        {
            "doc_metadata": [
                {"id": str(uuid4()), "name": "aibox_runtime_mapping_id", "type": "string"},
                {"id": str(uuid4()), "name": "aibox_runtime_mapping_id", "type": "string"},
            ]
        },
    ):
        transport = SequenceTransport([response])
        adapter = DifyKnowledgeRuntimeAdapter(transport)

        with pytest.raises(RuntimeAdapterError) as exc_info:
            adapter.ingest(make_ingest_request(values))

        assert exc_info.value.code is RuntimeAdapterErrorCode.CONFIGURATION
        assert [call["method"] for call in transport.calls] == ["GET"]


@pytest.mark.parametrize("status", ["error", "paused", "stopped"])
def test_ingest_rejects_terminal_seed_indexing_failure(status: str) -> None:
    values = ids()
    transport = SequenceTransport(
        [
            metadata_response(values),
            {"document": {"id": str(values["document"])}, "batch": str(values["batch"])},
            {
                "data": [
                    {
                        "id": str(values["document"]),
                        "indexing_status": status,
                        "error": "provider internal details",
                    }
                ]
            },
        ]
    )

    with pytest.raises(RuntimeAdapterError) as exc_info:
        DifyKnowledgeRuntimeAdapter(transport).ingest(make_ingest_request(values))

    assert exc_info.value.code is RuntimeAdapterErrorCode.REJECTED
    assert "provider internal details" not in str(exc_info.value)


def test_ingest_rejects_segment_content_or_status_mismatch_before_metadata_publish() -> None:
    values = ids()
    responses = successful_ingest_responses(values)
    responses[6] = {
        "data": [
            segment_response(values["segment_1"], values["document"], "被 Runtime 改寫"),
            {
                **segment_response(values["segment_2"], values["document"], "特價品不適用退貨"),
                "status": "error",
                "enabled": False,
            },
        ],
        "doc_form": "text_model",
    }
    transport = SequenceTransport(responses)

    with pytest.raises(RuntimeAdapterError) as exc_info:
        DifyKnowledgeRuntimeAdapter(transport, poll_interval_seconds=0).ingest(
            make_ingest_request(values)
        )

    assert exc_info.value.code is RuntimeAdapterErrorCode.INVALID_RESPONSE
    assert len(transport.calls) == 7
    assert not any(call["path"].endswith("/documents/metadata") for call in transport.calls)


def retrieval_record(
    *,
    mapping_id: UUID | None,
    document_id: UUID,
    segment_id: UUID,
    text: str = "退貨期限為七天",
    enabled: bool = True,
    status: str = "completed",
) -> dict[str, object]:
    metadata = None if mapping_id is None else {"aibox_runtime_mapping_id": str(mapping_id)}
    return {
        "segment": {
            "id": str(segment_id),
            "document_id": str(document_id),
            "content": text,
            "enabled": enabled,
            "status": status,
            "document": {
                "id": str(document_id),
                "doc_metadata": metadata,
            },
        },
        "score": 0.91,
    }


def test_retrieve_uses_metadata_allowlist_and_post_validates_every_candidate() -> None:
    values = ids()
    other_mapping = uuid4()
    transport = SequenceTransport(
        [
            {
                "query": {"content": "退貨期限"},
                "records": [
                    retrieval_record(
                        mapping_id=values["mapping"],
                        document_id=values["document"],
                        segment_id=values["segment_1"],
                    )
                ],
            },
            {
                "query": {"content": "退貨期限"},
                "records": [
                    retrieval_record(
                        mapping_id=other_mapping,
                        document_id=values["document"],
                        segment_id=values["segment_2"],
                    )
                ],
            },
        ]
    )
    adapter = DifyKnowledgeRuntimeAdapter(transport)

    candidates = adapter.retrieve(
        RuntimeRetrievalRequest(
            runtime_dataset_id=str(values["dataset"]),
            query="退貨期限",
            allowed_runtime_mapping_ids=(values["mapping"], other_mapping),
            top_k=4,
        )
    )

    assert len(candidates) == 2
    assert candidates[0].runtime_mapping_id == values["mapping"]
    assert candidates[0].runtime_segment_id == str(values["segment_1"])
    assert candidates[1].runtime_mapping_id == other_mapping
    assert candidates[1].runtime_segment_id == str(values["segment_2"])
    assert len(transport.calls) == 2
    for call, mapping_id in zip(transport.calls, (values["mapping"], other_mapping)):
        assert call["json_body"] == {
            "query": "退貨期限",
            "retrieval_model": {
                "search_method": "keyword_search",
                "reranking_enable": False,
                "top_k": 4,
                "score_threshold_enabled": False,
                "metadata_filtering_conditions": {
                    "logical_operator": "and",
                    "conditions": [
                        {
                            "name": "aibox_runtime_mapping_id",
                            "comparison_operator": "is",
                            "value": str(mapping_id),
                        }
                    ],
                },
            },
        }


@pytest.mark.parametrize("indexing_technique", ["economy", "high_quality"])
@pytest.mark.parametrize("top_k", [3, 10])
def test_retrieve_repeated_text_does_not_evict_distinct_deadlines(
    indexing_technique: str, top_k: int,
) -> None:
    mappings = tuple(uuid4() for _ in range(14))
    documents = tuple(uuid4() for _ in mappings)
    segments = tuple(uuid4() for _ in mappings)
    repeated = "報修時請提供設備序號、安裝地址與照片。"
    texts = ((repeated,) * 8
             + ("資料備齊後，服務台在三個工作小時內確認收到。",) * 5
             + ("資料備齊後，服務台在五個工作小時內確認收到。",))
    records = []
    for index, (mapping, document, segment, text) in enumerate(
        zip(mappings, documents, segments, texts)
    ):
        # Real deployments append a mapping-scoped marker to each copy.
        record = retrieval_record(
            mapping_id=mapping,
            document_id=document,
            segment_id=segment,
            text=f"{text}\n\n[aibox-runtime-segment:{mapping}:1]",
        )
        record["score"] = 0.95 - index * 0.02
        records.append(record)
    transport = SequenceTransport([{"records": [record]} for record in records])
    adapter = DifyKnowledgeRuntimeAdapter(
        transport, indexing_technique=indexing_technique,
    )

    candidates = adapter.retrieve(RuntimeRetrievalRequest(
        runtime_dataset_id=str(uuid4()),
        query="資料都備齊了，大概多久能確認收到報修？",
        allowed_runtime_mapping_ids=mappings,
        top_k=top_k,
    ))

    # First retain the highest-scored original representative of each exact
    # text, then backfill copies in their original score order, without merging.
    retained = ([0, 8, 13] + list(range(1, 8)) + list(range(9, 13)))[:top_k]
    assert len(candidates) == top_k
    assert [candidate.text for candidate in candidates] == [texts[i] for i in retained]
    assert [candidate.runtime_mapping_id for candidate in candidates] == [
        mappings[i] for i in retained
    ]
    assert [candidate.runtime_document_id for candidate in candidates] == [
        str(documents[i]) for i in retained
    ]
    assert [candidate.runtime_segment_id for candidate in candidates] == [
        str(segments[i]) for i in retained
    ]
    assert [candidate.score for candidate in candidates] == [records[i]["score"] for i in retained]
    assert all(call["json_body"]["retrieval_model"]["top_k"] == top_k
               for call in transport.calls)
    assert len(transport.calls) == len(mappings)


def test_retrieve_restores_original_evidence_text_from_mapping_scoped_runtime_segment() -> None:
    values = ids()
    original = "退貨期限為七天"
    runtime_content = (
        f"{original}\n\n[aibox-runtime-segment:{values['mapping']}:1]"
    )
    transport = SequenceTransport([
        {"records": [retrieval_record(
            mapping_id=values["mapping"], document_id=values["document"],
            segment_id=values["segment_1"], text=runtime_content,
        )]},
        {"records": [retrieval_record(
            mapping_id=values["mapping"], document_id=values["document"],
            segment_id=values["segment_2"], text=original,
        )]},
    ])
    adapter = DifyKnowledgeRuntimeAdapter(transport)
    scope = RuntimeRetrievalRequest(
        runtime_dataset_id=str(values["dataset"]), query="退貨期限",
        allowed_runtime_mapping_ids=(values["mapping"],), top_k=5,
    )

    tagged = adapter.retrieve(scope)
    legacy = adapter.retrieve(scope)

    assert tagged[0].text == original
    assert legacy[0].text == original


@pytest.mark.parametrize("indexing_technique", ["economy", "high_quality"])
def test_retrieve_empty_scope_returns_without_runtime_call(indexing_technique) -> None:
    values = ids()
    transport = SequenceTransport([])

    result = DifyKnowledgeRuntimeAdapter(
        transport, indexing_technique=indexing_technique,
    ).retrieve(
        RuntimeRetrievalRequest(
            runtime_dataset_id=str(values["dataset"]),
            query="退貨期限",
            allowed_runtime_mapping_ids=(),
        )
    )

    assert result == ()
    assert transport.calls == []


def test_retrieve_retries_transient_runtime_unavailability() -> None:
    values = ids()
    transport = SequenceTransport(
        [
            RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE),
            {
                "query": {"content": "退貨期限"},
                "records": [
                    retrieval_record(
                        mapping_id=values["mapping"],
                        document_id=values["document"],
                        segment_id=values["segment_1"],
                    )
                ],
            },
        ]
    )
    adapter = DifyKnowledgeRuntimeAdapter(transport, poll_interval_seconds=0)

    result = adapter.retrieve(
        RuntimeRetrievalRequest(
            runtime_dataset_id=str(values["dataset"]),
            query="退貨期限",
            allowed_runtime_mapping_ids=(values["mapping"],),
        )
    )

    assert len(result) == 1
    assert len(transport.calls) == 2


@pytest.mark.parametrize(
    "record",
    [
        lambda v: retrieval_record(
            mapping_id=None,
            document_id=v["document"],
            segment_id=v["segment_1"],
        ),
        lambda v: retrieval_record(
            mapping_id=uuid4(),
            document_id=v["document"],
            segment_id=v["segment_1"],
        ),
        lambda v: retrieval_record(
            mapping_id=v["mapping"],
            document_id=v["document"],
            segment_id=v["segment_1"],
            enabled=False,
        ),
        lambda v: retrieval_record(
            mapping_id=v["mapping"],
            document_id=v["document"],
            segment_id=v["segment_1"],
            status="error",
        ),
    ],
)
@pytest.mark.parametrize("indexing_technique", ["economy", "high_quality"])
def test_retrieve_fails_closed_on_missing_unauthorized_or_inactive_metadata(record, indexing_technique) -> None:
    values = ids()
    transport = SequenceTransport(
        [{"query": {"content": "退貨期限"}, "records": [record(values)]}]
    )

    with pytest.raises(RuntimeAdapterError) as exc_info:
        DifyKnowledgeRuntimeAdapter(
            transport, indexing_technique=indexing_technique,
        ).retrieve(
            RuntimeRetrievalRequest(
                runtime_dataset_id=str(values["dataset"]),
                query="退貨期限",
                allowed_runtime_mapping_ids=(values["mapping"],),
            )
        )

    assert exc_info.value.code is RuntimeAdapterErrorCode.INVALID_RESPONSE


def test_retrieve_wraps_candidate_validation_without_echoing_enterprise_text() -> None:
    values = ids()
    sensitive_text = "customer-sensitive-invalid-score"
    record = retrieval_record(
        mapping_id=values["mapping"],
        document_id=values["document"],
        segment_id=values["segment_1"],
        text=sensitive_text,
    )
    record["score"] = "not-a-number"
    transport = SequenceTransport(
        [{"query": {"content": "退貨期限"}, "records": [record]}]
    )

    with pytest.raises(RuntimeAdapterError) as exc_info:
        DifyKnowledgeRuntimeAdapter(transport).retrieve(
            RuntimeRetrievalRequest(
                runtime_dataset_id=str(values["dataset"]),
                query="退貨期限",
                allowed_runtime_mapping_ids=(values["mapping"],),
            )
        )

    assert exc_info.value.code is RuntimeAdapterErrorCode.INVALID_RESPONSE
    assert sensitive_text not in str(exc_info.value)


def test_ingest_does_not_retry_ambiguous_runtime_write() -> None:
    values = ids()
    transport = SequenceTransport(
        [
            metadata_response(values),
            RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE),
        ]
    )

    with pytest.raises(RuntimeAdapterError) as exc_info:
        DifyKnowledgeRuntimeAdapter(transport).ingest(make_ingest_request(values))

    assert exc_info.value.code is RuntimeAdapterErrorCode.AMBIGUOUS_WRITE
    assert len(transport.calls) == 2


def test_ingest_reconciles_ambiguous_segment_post_without_second_write() -> None:
    values = ids()
    responses = successful_ingest_responses(values)
    exact_segments = responses[6]["data"]
    responses[6:7] = [
        RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE),
        {
            "data": exact_segments,
            "has_more": False,
            "page": 1,
            "limit": 100,
            "total": 2,
            "doc_form": "text_model",
        },
    ]
    transport = SequenceTransport(responses)

    result = DifyKnowledgeRuntimeAdapter(
        transport, poll_interval_seconds=0,
    ).ingest(make_ingest_request(values))

    assert result.runtime_document_id == str(values["document"])
    assert [segment.runtime_segment_id for segment in result.segments] == [
        str(values["segment_1"]), str(values["segment_2"]),
    ]
    segment_posts = [
        call for call in transport.calls
        if call["method"] == "POST" and call["path"].endswith("/segments")
    ]
    assert len(segment_posts) == 1


def test_ingest_keeps_ambiguous_segment_failed_when_readback_is_not_exact() -> None:
    values = ids()
    responses = successful_ingest_responses(values)
    exact_segments = responses[6]["data"]
    responses[6:7] = [
        RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE),
        {
            "data": [
                exact_segments[0],
                {**exact_segments[1], "content": runtime_segment_content(values, "wrong", 2)},
            ],
            "has_more": False,
            "page": 1,
            "limit": 100,
            "total": 2,
            "doc_form": "text_model",
        },
    ]
    transport = SequenceTransport(responses)

    with pytest.raises(RuntimeAdapterError) as exc_info:
        DifyKnowledgeRuntimeAdapter(
            transport, poll_interval_seconds=0,
        ).ingest(make_ingest_request(values))

    assert exc_info.value.code is RuntimeAdapterErrorCode.AMBIGUOUS_WRITE
    assert not any(
        call["method"] == "POST" and call["path"].endswith("/documents/metadata")
        for call in transport.calls
    )


def test_ingest_rejects_duplicate_segment_even_if_one_is_not_ready() -> None:
    values = ids()
    responses = successful_ingest_responses(values)
    exact_segments = responses[6]["data"]
    responses[6:7] = [
        RuntimeAdapterError(RuntimeAdapterErrorCode.AMBIGUOUS_WRITE),
        {
            "data": [
                {**exact_segments[0], "status": "indexing"},
                exact_segments[0],
                exact_segments[1],
            ],
            "has_more": False,
        },
    ]
    transport = SequenceTransport(responses)

    with pytest.raises(RuntimeAdapterError) as exc_info:
        DifyKnowledgeRuntimeAdapter(
            transport, poll_interval_seconds=0,
        ).ingest(make_ingest_request(values))

    assert exc_info.value.code is RuntimeAdapterErrorCode.AMBIGUOUS_WRITE
    assert len([
        call for call in transport.calls
        if call["method"] == "POST" and call["path"].endswith("/segments")
    ]) == 1


@pytest.mark.parametrize("discover_profile", [False, True])
def test_retire_document_calls_exact_delete_endpoint(discover_profile: bool) -> None:
    values = ids()
    transport = SequenceTransport([{}])

    DifyKnowledgeRuntimeAdapter(
        transport, discover_dataset_profile=discover_profile
    ).retire_document(
        str(values["dataset"]), str(values["document"])
    )

    assert transport.calls == [
        {
            "method": "DELETE",
            "path": f"/v1/datasets/{values['dataset']}/documents/{values['document']}",
            "json_body": None,
            "query": None,
        }
    ]


@pytest.mark.parametrize("discover_profile", [False, True])
def test_retire_document_treats_only_remote_not_found_as_idempotent_success(discover_profile: bool) -> None:
    values = ids()
    transport = SequenceTransport(
        [RuntimeAdapterError(RuntimeAdapterErrorCode.NOT_FOUND)]
    )

    DifyKnowledgeRuntimeAdapter(
        transport, discover_dataset_profile=discover_profile
    ).retire_document(
        str(values["dataset"]), str(values["document"])
    )

    assert len(transport.calls) == 1


@pytest.mark.parametrize("discover_profile", [False, True])
@pytest.mark.parametrize(
    "code",
    [
        RuntimeAdapterErrorCode.UNAUTHORIZED,
        RuntimeAdapterErrorCode.REJECTED,
        RuntimeAdapterErrorCode.AMBIGUOUS_WRITE,
        RuntimeAdapterErrorCode.INVALID_RESPONSE,
    ],
)
def test_retire_document_propagates_every_non_not_found_failure(
    code: RuntimeAdapterErrorCode,
    discover_profile: bool,
) -> None:
    values = ids()
    adapter = DifyKnowledgeRuntimeAdapter(
        SequenceTransport([RuntimeAdapterError(code)]),
        discover_dataset_profile=discover_profile,
    )

    with pytest.raises(RuntimeAdapterError) as exc_info:
        adapter.retire_document(str(values["dataset"]), str(values["document"]))

    assert exc_info.value.code is code


def test_non_retirement_operations_still_fail_closed_on_not_found() -> None:
    values = ids()
    adapter = DifyKnowledgeRuntimeAdapter(
        SequenceTransport([RuntimeAdapterError(RuntimeAdapterErrorCode.NOT_FOUND)])
    )

    with pytest.raises(RuntimeAdapterError) as exc_info:
        adapter.ingest(make_ingest_request(values))

    assert exc_info.value.code is RuntimeAdapterErrorCode.NOT_FOUND
