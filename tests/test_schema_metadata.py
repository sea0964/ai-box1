from app.models import Base
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint

EXPECTED_CHECKS = {
    "deployments": {
        "ck_deployments_deployment_mode",
        "ck_deployments_lifecycle_status",
        "ck_deployments_health_status",
    },
    "instances": {
        "ck_instances_lifecycle_status",
        "ck_instances_health_status",
    },
}

EXPECTED_SPRINT1_COLUMNS = {
    "uploaded_files": {
        "uploaded_file_id",
        "tenant_id",
        "document_id",
        "document_version_id",
        "storage_key",
        "original_filename",
        "mime_type",
        "size_bytes",
        "sha256",
        "retention_until",
        "deleted_at",
        "created_at",
    },
    "knowledge_runtime_mappings": {
        "mapping_id",
        "tenant_id",
        "knowledge_base_id",
        "document_id",
        "document_version_id",
        "runtime_type",
        "runtime_generation_id",
        "runtime_dataset_id",
        "runtime_document_id",
        "status",
        "last_validated_at",
        "last_error",
        "created_at",
        "updated_at",
    },
    "citation_evidence_mappings": {
        "runtime_mapping_id",
        "runtime_segment_id",
        "locator_json",
        "content_hash",
        "created_at",
    },
    "knowledge_runtime_bindings": {
        "binding_id",
        "tenant_id",
        "knowledge_base_id",
        "runtime_type",
        "runtime_generation_id",
        "runtime_dataset_id",
        "credential_ref",
        "status",
        "last_validated_at",
        "last_error",
        "created_at",
        "updated_at",
    },
    "knowledge_acl_entries": {
        "acl_entry_id",
        "tenant_id",
        "knowledge_base_id",
        "document_id",
        "subject_type",
        "membership_id",
        "department_id",
        "role_id",
        "status",
        "created_by_membership_id",
        "created_at",
        "updated_at",
        "revoked_at",
    },
}

EXPECTED_SPRINT2_CONVERSATION_COLUMNS = {
    "conversations": {
        "conversation_id",
        "tenant_id",
        "owner_membership_id",
        "origin_channel",
        "visibility",
        "status",
        "created_at",
        "updated_at",
    },
    "messages": {
        "message_id",
        "tenant_id",
        "conversation_id",
        "ordinal",
        "role",
        "membership_id",
        "channel",
        "content",
        "answer_status",
        "trace_id",
        "runtime_metadata_json",
        "created_at",
    },
    "message_citations": {
        "citation_id",
        "tenant_id",
        "message_id",
        "message_role",
        "ordinal",
        "document_id",
        "document_version_id",
        "source_id",
        "locator_json",
        "display_snapshot_json",
        "source_snapshot_json",
        "created_at",
    },
}

EXPECTED_ANSWER_RUNTIME_BINDING_COLUMNS = {
    "binding_id",
    "tenant_id",
    "runtime_type",
    "runtime_generation_id",
    "runtime_app_id",
    "runtime_workflow_id",
    "credential_ref",
    "status",
    "last_validated_at",
    "last_error",
    "created_at",
    "updated_at",
}

EXPECTED_LINE_CHANNEL_BINDING_COLUMNS = {
    "binding_id",
    "tenant_id",
    "line_provider_id",
    "line_channel_id",
    "line_destination",
    "channel_secret_ref",
    "channel_access_token_ref",
    "status",
    "last_validated_at",
    "last_error",
    "created_at",
    "updated_at",
}

EXPECTED_LINE_LINK_SESSION_COLUMNS = {
    "link_session_id",
    "tenant_id",
    "binding_id",
    "membership_id",
    "user_id",
    "nonce_digest",
    "handoff_digest",
    "status",
    "expires_at",
    "completed_at",
    "redirect_committed_at",
    "identity_link_id",
    "created_at",
    "updated_at",
}

EXPECTED_LINE_LINK_INTENT_COLUMNS = {
    "intent_id",
    "tenant_id",
    "binding_id",
    "protocol_version",
    "recovery_generation",
    "handoff_digest",
    "source_event_digest",
    "subject_commitment",
    "created_at",
    "cta_dispatch_committed_at",
    "activation_expires_at",
    "ready_at",
    "human_expires_at",
    "absolute_not_after",
    "target_user_id",
    "target_membership_id",
    "reserved_flow_digest",
    "attempt_id",
    "reservation_at",
    "provider_call_started_at",
    "provider_result_accepted_at",
    "state",
    "reason_code",
    "link_session_id",
    "state_version",
    "audit_event_id",
    "identity_link_id",
    "direct_identity_provider",
    "direct_consumed_at",
    "notification_state",
    "updated_at",
}


def _constraint_names(table, constraint_type: type) -> set[str | None]:
    return {
        constraint.name
        for constraint in table.constraints
        if isinstance(constraint, constraint_type)
    }


def test_migrated_state_constraints_are_present_in_canonical_metadata() -> None:
    for table_name, expected_names in EXPECTED_CHECKS.items():
        table = Base.metadata.tables[table_name]
        actual_names = {
            constraint.name
            for constraint in table.constraints
            if isinstance(constraint, CheckConstraint)
        }
        assert expected_names <= actual_names


def test_document_active_version_fk_is_marked_as_post_create_to_break_ddl_cycle() -> None:
    documents = Base.metadata.tables["documents"]
    constraint = next(
        constraint
        for constraint in documents.constraints
        if isinstance(constraint, ForeignKeyConstraint)
        and constraint.name == "fk_documents_active_version"
    )
    assert constraint.use_alter is True


def test_document_version_uses_product_readiness_not_runtime_stage_statuses() -> None:
    columns = set(Base.metadata.tables["document_versions"].columns.keys())
    assert "readiness_status" in columns
    assert "parse_status" not in columns
    assert "index_status" not in columns


def test_sprint1_mapping_tables_have_exact_product_columns() -> None:
    for table_name, expected_columns in EXPECTED_SPRINT1_COLUMNS.items():
        assert set(Base.metadata.tables[table_name].columns.keys()) == expected_columns

    banned = {"chunks", "evidence_chunks", "embeddings", "vectors", "search_indexes"}
    assert banned.isdisjoint(Base.metadata.tables)


def test_sprint1_mapping_tables_expose_database_invariants() -> None:
    uploaded = Base.metadata.tables["uploaded_files"]
    runtime = Base.metadata.tables["knowledge_runtime_mappings"]
    citation = Base.metadata.tables["citation_evidence_mappings"]

    assert {
        "fk_uploaded_files_tenant_document",
        "fk_uploaded_files_document_version",
    } <= _constraint_names(uploaded, ForeignKeyConstraint)
    assert {
        "uq_uploaded_files_document_version",
        "uq_uploaded_files_tenant_storage_key",
    } <= _constraint_names(uploaded, UniqueConstraint)
    assert {
        "ck_uploaded_files_size_nonnegative",
        "ck_uploaded_files_sha256",
    } <= _constraint_names(uploaded, CheckConstraint)

    assert {
        "fk_runtime_mappings_tenant_document",
        "fk_runtime_mappings_document_version",
    } <= _constraint_names(runtime, ForeignKeyConstraint)
    assert {
        "ck_runtime_mappings_status",
        "ck_runtime_mappings_ready_complete",
    } <= _constraint_names(runtime, CheckConstraint)
    assert "uq_runtime_mappings_runtime_object" not in _constraint_names(
        runtime, UniqueConstraint
    )
    assert {
        "uq_runtime_mappings_one_ready",
        "uq_runtime_mappings_remote_object",
    } <= {index.name for index in runtime.indexes}

    assert [column.name for column in citation.primary_key.columns] == [
        "runtime_mapping_id",
        "runtime_segment_id",
    ]
    assert "fk_citation_evidence_runtime_mapping" in _constraint_names(
        citation, ForeignKeyConstraint
    )
    assert {
        "ck_citation_evidence_locator_object",
        "ck_citation_evidence_content_hash",
    } <= _constraint_names(citation, CheckConstraint)


def test_runtime_binding_metadata_exposes_tenant_and_lifecycle_invariants() -> None:
    secret_records = Base.metadata.tables["secret_records"]
    binding = Base.metadata.tables["knowledge_runtime_bindings"]

    assert "uq_secret_records_tenant_secret" in _constraint_names(
        secret_records, UniqueConstraint
    )
    assert {
        "fk_runtime_bindings_tenant_base",
        "fk_runtime_bindings_tenant_credential",
    } <= _constraint_names(binding, ForeignKeyConstraint)
    assert {
        "ck_runtime_bindings_status",
        "ck_runtime_bindings_active_complete",
        "ck_runtime_bindings_failed_error",
        "ck_runtime_bindings_error_code",
    } <= _constraint_names(binding, CheckConstraint)
    assert {
        "uq_runtime_bindings_one_active",
        "uq_runtime_bindings_remote_dataset",
    } <= {index.name for index in binding.indexes}


def test_answer_runtime_binding_metadata_exposes_separate_tenant_safe_contract() -> (
    None
):
    binding = Base.metadata.tables["answer_runtime_bindings"]

    assert set(binding.columns.keys()) == EXPECTED_ANSWER_RUNTIME_BINDING_COLUMNS
    assert {
        "fk_answer_runtime_bindings_tenant",
        "fk_answer_runtime_bindings_tenant_credential",
    } <= _constraint_names(binding, ForeignKeyConstraint)
    assert {
        "ck_answer_runtime_bindings_status",
        "ck_answer_runtime_bindings_active_complete",
        "ck_answer_runtime_bindings_failed_error",
        "ck_answer_runtime_bindings_error_code",
    } <= _constraint_names(binding, CheckConstraint)
    assert "uq_answer_runtime_bindings_one_active" in {
        index.name for index in binding.indexes
    }


def test_line_linking_metadata_exposes_tenant_secret_and_nonce_invariants() -> None:
    binding = Base.metadata.tables["line_channel_bindings"]
    link_session = Base.metadata.tables["line_account_link_sessions"]
    memberships = Base.metadata.tables["tenant_memberships"]
    identity_links = Base.metadata.tables["identity_links"]

    assert "uq_memberships_tenant_membership_user" in _constraint_names(
        memberships, UniqueConstraint
    )
    assert "uq_identity_links_user_link" in _constraint_names(
        identity_links, UniqueConstraint
    )

    assert set(binding.columns.keys()) == EXPECTED_LINE_CHANNEL_BINDING_COLUMNS
    assert {
        "fk_line_channel_bindings_tenant",
        "fk_line_channel_bindings_tenant_secret",
        "fk_line_channel_bindings_tenant_access_token",
    } <= _constraint_names(binding, ForeignKeyConstraint)
    assert {
        "uq_line_channel_bindings_tenant_binding",
        "uq_line_channel_bindings_provider_channel",
        "uq_line_channel_bindings_destination",
    } <= _constraint_names(binding, UniqueConstraint)
    assert {
        "ck_line_channel_bindings_status",
        "ck_line_channel_bindings_identifiers_nonempty",
        "ck_line_channel_bindings_destination",
        "ck_line_channel_bindings_credentials_distinct",
        "ck_line_channel_bindings_active_complete",
        "ck_line_channel_bindings_failed_error",
        "ck_line_channel_bindings_error_code",
    } <= _constraint_names(binding, CheckConstraint)
    assert "ix_line_channel_bindings_tenant_status" in {
        index.name for index in binding.indexes
    }

    assert set(link_session.columns.keys()) == EXPECTED_LINE_LINK_SESSION_COLUMNS
    assert {
        "fk_line_link_sessions_tenant_binding",
        "fk_line_link_sessions_tenant_membership_user",
        "fk_line_link_sessions_identity_link",
    } <= _constraint_names(link_session, ForeignKeyConstraint)
    assert "uq_line_link_sessions_nonce_digest" in _constraint_names(
        link_session, UniqueConstraint
    )
    assert {
        "ck_line_link_sessions_status",
        "ck_line_link_sessions_nonce_digest",
        "ck_line_link_sessions_expiry_window",
        "ck_line_link_sessions_completion_window",
        "ck_line_link_sessions_state_shape",
        "ck_line_link_sessions_handoff_digest",
        "ck_line_link_sessions_pending_handoff",
        "ck_line_link_sessions_redirect_requires_handoff",
        "ck_line_link_sessions_redirect_window",
        "ck_line_link_sessions_handoff_terminal_authorized",
        "ck_line_link_sessions_handoff_terminal_commit",
    } <= _constraint_names(link_session, CheckConstraint)
    assert {
        "uq_line_link_sessions_one_pending",
        "uq_line_link_sessions_handoff_digest",
        "ix_line_link_sessions_expiry",
    } <= {index.name for index in link_session.indexes}

    assert link_session.c.handoff_digest.nullable is True
    assert link_session.c.handoff_digest.type.length == 64
    assert link_session.c.redirect_committed_at.nullable is True
    assert link_session.c.redirect_committed_at.type.timezone is True

    checks = {
        constraint.name: " ".join(str(constraint.sqltext).split())
        for constraint in link_session.constraints
        if isinstance(constraint, CheckConstraint)
    }
    assert checks["ck_line_link_sessions_pending_handoff"] == (
        "status <> 'PENDING' OR handoff_digest IS NOT NULL"
    )
    handoff_index = next(
        index
        for index in link_session.indexes
        if index.name == "uq_line_link_sessions_handoff_digest"
    )
    assert handoff_index.unique is True
    assert [column.name for column in handoff_index.columns] == ["handoff_digest"]
    assert str(handoff_index.dialect_options["postgresql"]["where"]) == (
        "handoff_digest IS NOT NULL"
    )


def test_line_link_intent_metadata_exposes_bounded_tenant_safe_contract() -> None:
    intent = Base.metadata.tables["line_account_link_intents"]
    link_session = Base.metadata.tables["line_account_link_sessions"]
    events = Base.metadata.tables["events"]

    assert set(intent.columns.keys()) == EXPECTED_LINE_LINK_INTENT_COLUMNS
    assert {
        "fk_line_link_intents_tenant_binding",
        "fk_line_link_intents_target_membership_user",
        "fk_line_link_intents_completion_session",
        "fk_line_link_intents_audit_event",
        "fk_line_link_intents_direct_identity_link_provider",
    } <= _constraint_names(intent, ForeignKeyConstraint)
    assert "uq_line_link_sessions_intent_relation" in _constraint_names(
        link_session, UniqueConstraint
    )
    assert "uq_events_tenant_event" in _constraint_names(events, UniqueConstraint)
    assert {
        "ck_line_link_intents_state",
        "ck_line_link_intents_source_fields",
        "ck_line_link_intents_digests",
        "ck_line_link_intents_dispatch_tuple",
        "ck_line_link_intents_dispatch_window",
        "ck_line_link_intents_ready_tuple",
        "ck_line_link_intents_ready_window",
        "ck_line_link_intents_target_tuple",
        "ck_line_link_intents_reservation_tuple",
        "ck_line_link_intents_reservation_window",
        "ck_line_link_intents_provider_start_window",
        "ck_line_link_intents_provider_result_window",
        "ck_line_link_intents_session_tuple",
        "ck_line_link_intents_absolute_window",
        "ck_line_link_intents_state_version",
        "ck_line_link_intents_reason_code",
        "ck_line_link_intents_state_shape",
        "ck_line_link_intents_direct_completion",
    } <= _constraint_names(intent, CheckConstraint)
    assert {
        "uq_line_link_intents_handoff_digest",
        "uq_line_link_intents_source_event_digest",
        "uq_line_link_intents_attempt_id",
        "uq_line_link_intents_reserved_flow_digest",
        "uq_line_link_intents_one_live_subject",
        "ix_line_link_intents_absolute_not_after",
        "ix_line_link_intents_tenant_binding",
        "ix_line_link_intents_target_membership_user",
        "ix_line_link_intents_completion_session",
        "ix_line_link_intents_audit_event",
    } <= {index.name for index in intent.indexes}

    for column_name in (
        "created_at",
        "cta_dispatch_committed_at",
        "activation_expires_at",
        "ready_at",
        "human_expires_at",
        "absolute_not_after",
        "reservation_at",
        "provider_call_started_at",
        "provider_result_accepted_at",
        "direct_consumed_at",
        "updated_at",
    ):
        assert intent.c[column_name].type.timezone is True

    assert intent.c.target_user_id.nullable is True
    assert intent.c.target_membership_id.nullable is True
    assert intent.c.handoff_digest.nullable is False
    assert intent.c.source_event_digest.nullable is False
    assert intent.c.subject_commitment.nullable is False
    assert intent.c.absolute_not_after.nullable is False

    checks = {
        constraint.name: " ".join(str(constraint.sqltext).split())
        for constraint in intent.constraints
        if isinstance(constraint, CheckConstraint)
    }
    assert checks["ck_line_link_intents_absolute_window"] == (
        "absolute_not_after > created_at AND absolute_not_after <= "
        "created_at + interval '7893 seconds'"
    )
    assert "interval '3600 seconds'" in checks[
        "ck_line_link_intents_dispatch_window"
    ]
    assert "interval '3600 seconds'" in checks[
        "ck_line_link_intents_ready_window"
    ]
    assert "interval '5 seconds'" in checks[
        "ck_line_link_intents_provider_start_window"
    ]
    assert "interval '8 seconds'" in checks[
        "ck_line_link_intents_provider_result_window"
    ]
    assert (
        "state = 'PENDING_DELIVERY' AND ready_at IS NULL "
        "AND target_user_id IS NULL AND reservation_at IS NULL"
    ) in checks["ck_line_link_intents_state_shape"]
    assert (
        "state = 'PENDING_HUMAN' AND ready_at IS NOT NULL "
        "AND target_user_id IS NULL AND reservation_at IS NULL"
    ) in checks["ck_line_link_intents_state_shape"]
    assert (
        "state = 'UNKNOWN' AND ((target_user_id IS NULL "
        "AND target_membership_id IS NULL AND reserved_flow_digest IS NULL "
        "AND attempt_id IS NULL AND reservation_at IS NULL "
        "AND provider_call_started_at IS NULL "
        "AND provider_result_accepted_at IS NULL "
        "AND link_session_id IS NULL)"
    ) in checks["ck_line_link_intents_state_shape"]
    assert (
        "OR (target_user_id IS NOT NULL AND target_membership_id IS NOT NULL "
        "AND reserved_flow_digest IS NOT NULL AND attempt_id IS NOT NULL "
        "AND reservation_at IS NOT NULL "
        "AND provider_result_accepted_at IS NULL "
        "AND link_session_id IS NULL))"
    ) in checks["ck_line_link_intents_state_shape"]

    live_subject_index = next(
        index
        for index in intent.indexes
        if index.name == "uq_line_link_intents_one_live_subject"
    )
    assert live_subject_index.unique is True
    assert [column.name for column in live_subject_index.columns] == [
        "tenant_id",
        "binding_id",
        "subject_commitment",
    ]
    assert str(live_subject_index.dialect_options["postgresql"]["where"]) == (
        "state IN ('PENDING_DELIVERY', 'PENDING_HUMAN', "
        "'ISSUANCE_RESERVED', 'SESSION_COMMITTED', 'PENDING_DIRECT')"
    )

    expected_fk_indexes = {
        "ix_line_link_intents_tenant_binding": (
            ["tenant_id", "binding_id"],
            None,
        ),
        "ix_line_link_intents_target_membership_user": (
            ["tenant_id", "target_membership_id", "target_user_id"],
            "target_membership_id IS NOT NULL AND target_user_id IS NOT NULL",
        ),
        "ix_line_link_intents_completion_session": (
            [
                "tenant_id",
                "binding_id",
                "target_user_id",
                "target_membership_id",
                "link_session_id",
            ],
            "link_session_id IS NOT NULL",
        ),
        "ix_line_link_intents_audit_event": (
            ["tenant_id", "audit_event_id"],
            "audit_event_id IS NOT NULL",
        ),
    }
    for index_name, (columns, predicate) in expected_fk_indexes.items():
        supporting_index = next(
            index for index in intent.indexes if index.name == index_name
        )
        assert supporting_index.unique is False
        assert [column.name for column in supporting_index.columns] == columns
        actual_predicate = supporting_index.dialect_options["postgresql"]["where"]
        assert (
            None if actual_predicate is None else str(actual_predicate)
        ) == predicate

    audit_fk = next(
        constraint
        for constraint in intent.constraints
        if constraint.name == "fk_line_link_intents_audit_event"
    )
    assert list(audit_fk.column_keys) == ["tenant_id", "audit_event_id"]
    assert [element.target_fullname for element in audit_fk.elements] == [
        "events.tenant_id",
        "events.event_id",
    ]


def test_knowledge_acl_metadata_exposes_tenant_subject_and_lifecycle_invariants() -> None:
    acl = Base.metadata.tables["knowledge_acl_entries"]

    assert {
        "fk_knowledge_acl_tenant_base",
        "fk_knowledge_acl_tenant_document",
        "fk_knowledge_acl_tenant_membership",
        "fk_knowledge_acl_tenant_department",
        "fk_knowledge_acl_tenant_role",
        "fk_knowledge_acl_tenant_actor",
    } <= _constraint_names(acl, ForeignKeyConstraint)
    assert {
        "ck_knowledge_acl_subject_shape",
        "ck_knowledge_acl_status",
        "ck_knowledge_acl_revocation_state",
    } <= _constraint_names(acl, CheckConstraint)
    assert "ix_knowledge_acl_resource" in {index.name for index in acl.indexes}


def test_sprint2_conversation_tables_have_exact_product_columns() -> None:
    for table_name, expected_columns in EXPECTED_SPRINT2_CONVERSATION_COLUMNS.items():
        assert set(Base.metadata.tables[table_name].columns.keys()) == expected_columns


def test_sprint2_conversation_metadata_exposes_tenant_and_shape_invariants() -> None:
    conversation = Base.metadata.tables["conversations"]
    message = Base.metadata.tables["messages"]
    citation = Base.metadata.tables["message_citations"]

    assert {
        "fk_conversations_tenant",
        "fk_conversations_tenant_owner",
    } <= _constraint_names(conversation, ForeignKeyConstraint)
    assert "uq_conversations_tenant_conversation" in _constraint_names(
        conversation, UniqueConstraint
    )
    assert "uq_conversations_tenant_conversation_owner" in _constraint_names(
        conversation, UniqueConstraint
    )
    assert {
        "ck_conversations_origin_channel",
        "ck_conversations_visibility",
        "ck_conversations_status",
    } <= _constraint_names(conversation, CheckConstraint)
    assert "ix_conversations_owner_status" in {
        index.name for index in conversation.indexes
    }

    assert {
        "fk_messages_tenant_conversation",
        "fk_messages_tenant_membership",
        "fk_messages_conversation_owner",
    } <= _constraint_names(message, ForeignKeyConstraint)
    assert {
        "uq_messages_tenant_message",
        "uq_messages_tenant_message_role",
        "uq_messages_conversation_ordinal",
    } <= _constraint_names(message, UniqueConstraint)
    assert {
        "ck_messages_ordinal_positive",
        "ck_messages_role",
        "ck_messages_channel",
        "ck_messages_role_shape",
        "ck_messages_answer_status",
        "ck_messages_content_nonempty",
        "ck_messages_trace_nonempty",
        "ck_messages_runtime_metadata_object",
    } <= _constraint_names(message, CheckConstraint)
    assert "ix_messages_tenant_trace" in {index.name for index in message.indexes}

    assert {
        "fk_message_citations_tenant_message_role",
        "fk_message_citations_tenant_document",
        "fk_message_citations_document_version",
        "fk_message_citations_tenant_source",
        "fk_message_citations_tenant_document_source",
    } <= _constraint_names(citation, ForeignKeyConstraint)
    assert "uq_message_citations_message_ordinal" in _constraint_names(
        citation, UniqueConstraint
    )
    assert {
        "ck_message_citations_assistant",
        "ck_message_citations_ordinal_positive",
        "ck_message_citations_locator_object",
        "ck_message_citations_display_object",
        "ck_message_citations_source_object",
    } <= _constraint_names(citation, CheckConstraint)
    assert "ix_message_citations_document_history" in {
        index.name for index in citation.indexes
    }
