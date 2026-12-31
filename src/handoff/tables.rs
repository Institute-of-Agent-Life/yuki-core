//! Explicit fields only. Credentials, process launch settings, permission
//! approvals, raw tool requests and installation tokens never cross the boundary.
pub(super) struct Table {
    pub name: &'static str,
    pub key: &'static str,
    pub fields: &'static str,
    pub since: u32,
    pub required: bool,
}
/// What a live import leaves to the history file: keys, receipts and states of work, payments and
/// deliveries that are not started again.
pub(super) const WORK: [&str; 12] = [
    "runtime_work",
    "runtime_work_inputs",
    "runtime_work_budgets",
    "runtime_work_effects",
    "runtime_work_journal",
    "runtime_work_moves",
    "runtime_work_recovery",
    "runtime_delivery_intents",
    "model_invocations",
    "external_agent_sessions",
    "external_agent_executions",
    "client_update_operations",
];
/// Their columns that can repeat what somebody wrote.
pub(super) const WORDS: [&str; 2] = ["reason", "exit_reason"];
pub(super) const ALL: &[Table] = &[
    Table {
        name: "persons",
        key: "id",
        fields: "id merged_into_person_id enabled revision created_at updated_at",
        since: 157,
        required: true,
    },
    Table {
        name: "accounts",
        key: "id",
        fields: "id platform external_account_id created_at updated_at",
        since: 157,
        required: true,
    },
    Table {
        name: "account_assignments",
        key: "id",
        fields: "id account_id kind person_id status started_at ended_at first_seen_at last_seen_at revision",
        since: 157,
        required: true,
    },
    Table {
        name: "spaces",
        key: "id",
        fields: "id enabled revision created_at updated_at",
        since: 157,
        required: true,
    },
    Table {
        name: "space_bindings",
        key: "id",
        fields: "id space_id platform external_space_id status revision first_seen_at last_seen_at",
        since: 157,
        required: true,
    },
    Table {
        name: "memberships",
        key: "canonical_person_id",
        fields: "canonical_person_id canonical_space_id first_seen_at last_seen_at",
        since: 157,
        required: false,
    },
    Table {
        name: "canonical_conversations",
        key: "id",
        fields: "id kind person_id space_id identity_binding_id space_binding_id generation starts_after_event_id last_event_id revision created_at updated_at",
        since: 157,
        required: true,
    },
    Table {
        name: "chat_events",
        key: "id",
        fields: "id origin_key native_message_id event_kind content segments_json caused_by_event_id reply_to_event_id reply_to_message_id occurred_at observed_at canonical_event_id canonical_conversation_id author_kind author_account_id author_person_id suppression_status",
        since: 157,
        required: true,
    },
    Table {
        name: "memory_facts",
        key: "id",
        fields: "id scope_type visibility_type kind memory_key category content title authority status review_state conflict_state supersedes_id valid_from valid_until created_at updated_at canonical_subject_person_id canonical_subject_space_id canonical_visibility_person_id canonical_visibility_space_id",
        since: 157,
        required: true,
    },
    Table {
        name: "memory_evidence",
        key: "id",
        fields: "id fact_id event_id tool_receipt_id relation authority created_at",
        since: 157,
        required: true,
    },
    Table {
        name: "memory_resident_sets",
        key: "id",
        fields: "id owner_kind owner_person_id owner_space_id fact_ids_json source revision selected_at updated_at",
        since: 157,
        required: false,
    },
    Table {
        name: "memory_episode_indexes",
        key: "id",
        fields: "id owner_kind owner_person_id owner_space_id recent_fact_ids_json through_fact_id locked revision updated_at",
        since: 157,
        required: false,
    },
    Table {
        name: "memory_profiles",
        key: "id",
        fields: "id person_id audience current_version locked updated_at",
        since: 157,
        required: false,
    },
    Table {
        name: "memory_profile_versions",
        key: "id",
        fields: "id profile_id version created_at",
        since: 157,
        required: false,
    },
    Table {
        name: "memory_distill_pending",
        key: "fact_id",
        fields: "fact_id",
        since: 182,
        required: false,
    },
    Table {
        name: "skills",
        key: "id",
        fields: "id status common pinned version teacher_person_id created_at updated_at",
        since: 184,
        required: false,
    },
    Table {
        name: "skill_versions",
        key: "id",
        fields: "id skill_id version author_person_id source_event_id created_at",
        since: 184,
        required: false,
    },
    Table {
        name: "runtime_work",
        key: "id",
        fields: "id parent_work_id conversation_id generation source_key revision state reason model_requests tool_calls active_seconds sent_messages created updated",
        since: 157,
        required: false,
    },
    Table {
        name: "runtime_work_inputs",
        key: "id",
        fields: "id work_id conversation_id generation source_key event_id kind state attempt_id disposition effect_key created",
        since: 157,
        required: false,
    },
    Table {
        name: "runtime_work_budgets",
        key: "root_id",
        fields: "root_id models tools model_limit tool_limit",
        since: 157,
        required: false,
    },
    Table {
        name: "runtime_work_effects",
        key: "effect_key",
        fields: "effect_key work_id kind state receipt_json created updated",
        since: 157,
        required: false,
    },
    Table {
        name: "runtime_work_journal",
        key: "work_id",
        fields: "work_id chain_id contract source_revision phase payload_json updated",
        since: 157,
        required: false,
    },
    Table {
        name: "runtime_work_moves",
        key: "id",
        fields: "id work_id conversation_id generation after_event_id actor_person_id previous_id command_key",
        since: 157,
        required: false,
    },
    Table {
        name: "runtime_work_recovery",
        key: "work_id",
        fields: "work_id activation_id exit_reason stage attempts not_before updated",
        since: 157,
        required: false,
    },
    Table {
        name: "runtime_delivery_intents",
        key: "id",
        fields: "id work_id kind message_count state receipt_json created updated",
        since: 157,
        required: false,
    },
    Table {
        name: "model_invocations",
        key: "id",
        fields: "id runtime_turn_id task profile_id provider model success reported_cost plan_account plan_credits prompt_tokens completion_tokens total_tokens physical_request_count unknown_usage_request_count created_at canonical_conversation_id request_kind request_chain_id",
        since: 157,
        required: false,
    },
    Table {
        name: "external_agent_sessions",
        key: "id",
        fields: "id instance_id",
        since: 157,
        required: false,
    },
    Table {
        name: "external_agent_executions",
        key: "id",
        fields: "id session_id",
        since: 157,
        required: false,
    },
    Table {
        name: "client_update_operations",
        key: "operation_id",
        fields: "operation_id person_id device_id status updated_at",
        since: 187,
        required: false,
    },
    Table {
        name: "plugin_installations",
        key: "plugin_id",
        fields: "plugin_id version plugin_api manifest_hash status updated_at",
        since: 157,
        required: false,
    },
    Table {
        name: "plugin_agent_sessions",
        key: "session_id",
        fields: "session_id plugin_id scope_type status next_sequence turn_count created_at updated_at expires_at canonical_owner_person_id canonical_space_id",
        since: 157,
        required: false,
    },
    Table {
        name: "plugin_agent_messages",
        key: "id",
        fields: "id session_id sequence role content created_at canonical_sender_person_id",
        since: 157,
        required: false,
    },
];
impl Table {
    /// Missing identity columns must never degrade a scoped row into a public row.
    pub fn identities(&self) -> &'static str {
        match self.name {
            "persons" | "spaces" => "enabled",
            "accounts" => "platform external_account_id",
            "account_assignments" => "account_id kind person_id status",
            "space_bindings" => "space_id",
            "canonical_conversations" => "kind space_id person_id",
            "chat_events" => "canonical_conversation_id author_person_id",
            "memory_facts" => {
                "scope_type status canonical_subject_person_id canonical_subject_space_id canonical_visibility_person_id canonical_visibility_space_id"
            }
            "memory_evidence" => "fact_id event_id",
            "plugin_agent_sessions" => {
                "plugin_id scope_type canonical_owner_person_id canonical_space_id next_sequence"
            }
            "plugin_agent_messages" => "session_id sequence role canonical_sender_person_id",
            _ => "",
        }
    }
}
