-- The schema of Python Yuki at revision 0187: its own migrations, run from an empty database, as
-- sqlite_schema holds it afterwards. Written by a tool, never edited; it has no rows.
CREATE TABLE alembic_version (
	version_num VARCHAR(32) NOT NULL, 
	CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num)
);
CREATE TABLE memory_claim_candidates (
	id INTEGER NOT NULL,
	fingerprint VARCHAR(64) NOT NULL,
	candidate_type VARCHAR(16) NOT NULL,
	target_scope VARCHAR(16) NOT NULL,
	subject_user_id VARCHAR(64),
	group_id VARCHAR(64),
	target_fingerprint VARCHAR(64) NOT NULL,
	normalized_memory_key VARCHAR(128) NOT NULL,
	content TEXT NOT NULL,
	subject_basis VARCHAR(32) NOT NULL,
	retention VARCHAR(32) NOT NULL,
	source_style VARCHAR(32) NOT NULL,
	confidence FLOAT NOT NULL,
	status VARCHAR(16) DEFAULT 'pending' NOT NULL,
	evidence_count INTEGER DEFAULT '1' NOT NULL,
	expires_at DATETIME NOT NULL,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_memory_claim_candidates_fingerprint UNIQUE (fingerprint),
	CONSTRAINT ck_memory_claim_candidates_type CHECK (candidate_type IN ('memory','self')),
	CONSTRAINT ck_memory_claim_candidates_status CHECK (status IN ('pending','accepted','rejected','expired')),
	CONSTRAINT ck_memory_claim_candidates_evidence CHECK (evidence_count >= 1)
);
CREATE TABLE memory_self_reflection_runtime (
	id INTEGER NOT NULL,
	last_scanned_event_id INTEGER NOT NULL,
	updated_at DATETIME NOT NULL, ingress_events_total INTEGER DEFAULT '0' NOT NULL,
	PRIMARY KEY (id)
);
CREATE TABLE memory_embedding_profiles (
	id INTEGER NOT NULL,
	fingerprint VARCHAR(64) NOT NULL,
	provider_id VARCHAR(64) NOT NULL,
	model_id VARCHAR(128) NOT NULL,
	dimensions INTEGER NOT NULL,
	output_type VARCHAR(16) NOT NULL,
	document_template_version INTEGER NOT NULL,
	endpoint_identity VARCHAR(512) NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_memory_embedding_profiles_dimensions CHECK (dimensions > 0),
	CONSTRAINT uq_memory_embedding_profiles_fingerprint UNIQUE (fingerprint)
);
CREATE TABLE admin_operation_events (
	id INTEGER NOT NULL,
	actor_user_id VARCHAR(64) NOT NULL,
	trigger_message_id VARCHAR(128) DEFAULT '' NOT NULL,
	conversation_key VARCHAR(255) DEFAULT '' NOT NULL,
	capability VARCHAR(64) NOT NULL,
	operation VARCHAR(128) NOT NULL,
	target_type VARCHAR(64) NOT NULL,
	target_id VARCHAR(128) DEFAULT '' NOT NULL,
	before_json TEXT DEFAULT 'null' NOT NULL,
	after_json TEXT DEFAULT 'null' NOT NULL,
	success BOOLEAN NOT NULL,
	error_category VARCHAR(64),
	duration_seconds FLOAT NOT NULL,
	created_at DATETIME NOT NULL, actor_principal_kind VARCHAR(8), actor_principal_id VARCHAR(36), control_request_id VARCHAR(36),
	PRIMARY KEY (id),
	CONSTRAINT ck_admin_operation_events_duration CHECK (duration_seconds >= 0)
);
CREATE TABLE tool_artifacts (
	handle_id VARCHAR(64) NOT NULL,
	provider_id VARCHAR(128) NOT NULL,
	tool_name VARCHAR(255) NOT NULL,
	relative_path VARCHAR(512) NOT NULL,
	media_type VARCHAR(128) NOT NULL,
	byte_size INTEGER NOT NULL,
	created_at DATETIME NOT NULL,
	expires_at DATETIME NOT NULL, work_id VARCHAR(36), effect_key VARCHAR(256), sha256 VARCHAR(64), deleting BOOLEAN DEFAULT '0' NOT NULL, access_json TEXT,
	PRIMARY KEY (handle_id)
);
CREATE TABLE conversation_legacy_aliases (
	id VARCHAR(36) NOT NULL,
	conversation_id VARCHAR(36) NOT NULL,
	scope_key VARCHAR(255) NOT NULL,
	is_primary INTEGER NOT NULL,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT fk_conversation_legacy_aliases_conversation FOREIGN KEY(conversation_id) REFERENCES canonical_conversations (id) ON DELETE NO ACTION ON UPDATE NO ACTION DEFERRABLE INITIALLY DEFERRED,
	CONSTRAINT uq_conversation_legacy_aliases_primary_target UNIQUE (conversation_id, id, is_primary),
	CONSTRAINT uq_conversation_legacy_aliases_scope_key UNIQUE (scope_key),
	CONSTRAINT ck_conversation_legacy_aliases_id CHECK (length(id) = 36 AND id = lower(id) AND id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'),
	CONSTRAINT ck_conversation_legacy_aliases_conversation_id CHECK (length(conversation_id) = 36 AND conversation_id = lower(conversation_id) AND conversation_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'),
	CONSTRAINT ck_conversation_legacy_aliases_scope_key CHECK (length(scope_key) > 0 AND length(scope_key) <= 255 AND scope_key = trim(scope_key)),
	CONSTRAINT ck_conversation_legacy_aliases_is_primary CHECK (is_primary IN (0, 1))
);
CREATE TABLE spaces (
	id VARCHAR(36) NOT NULL,
	name VARCHAR(128) NOT NULL,
	enabled BOOLEAN NOT NULL,
	autonomous_enabled BOOLEAN NOT NULL,
	require_mention BOOLEAN NOT NULL,
	revision INTEGER NOT NULL,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_spaces_id CHECK (length(id) = 36 AND id = lower(id) AND id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'),
	CONSTRAINT ck_spaces_enabled CHECK (enabled IN (0, 1)),
	CONSTRAINT ck_spaces_autonomous_enabled CHECK (autonomous_enabled IN (0, 1)),
	CONSTRAINT ck_spaces_require_mention CHECK (require_mention IN (0, 1)),
	CONSTRAINT ck_spaces_revision CHECK (revision >= 1)
);
CREATE TABLE "memory_dream_runs" (
	id INTEGER NOT NULL,
	public_id VARCHAR(36) NOT NULL,
	mode VARCHAR(16) NOT NULL,
	status VARCHAR(24) NOT NULL,
	scheduled_slot VARCHAR(64),
	snapshot_max_fact_id INTEGER NOT NULL,
	snapshot_created_at DATETIME NOT NULL,
	created_by_user_id VARCHAR(64),
	statistics_json TEXT NOT NULL,
	model_calls INTEGER DEFAULT '0' NOT NULL,
	completed_clusters INTEGER DEFAULT '0' NOT NULL,
	failed_clusters INTEGER DEFAULT '0' NOT NULL,
	error_category VARCHAR(64),
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	started_at DATETIME,
	completed_at DATETIME,
	cancelled_at DATETIME,
	rolled_back_at DATETIME, published_state_event_id INTEGER, published_at DATETIME, organize_planned_at DATETIME,
	PRIMARY KEY (id),
	CONSTRAINT uq_memory_dream_runs_public_id UNIQUE (public_id),
	CONSTRAINT uq_memory_dream_runs_scheduled_slot UNIQUE (scheduled_slot),
	CONSTRAINT ck_memory_dream_runs_mode CHECK (mode IN ('full','incremental')),
	CONSTRAINT ck_memory_dream_runs_status CHECK (status IN ('planned','running','partial_failed','completed','cancelled','rolling_back','rolled_back'))
);
CREATE TABLE memory_evidence_compaction_runs (
	id INTEGER NOT NULL,
	public_id VARCHAR(36) NOT NULL,
	status VARCHAR(24) NOT NULL,
	scan_after_fact_id INTEGER DEFAULT '0' NOT NULL,
	scanned_facts INTEGER DEFAULT '0' NOT NULL,
	completed_items INTEGER DEFAULT '0' NOT NULL,
	skipped_items INTEGER DEFAULT '0' NOT NULL,
	failed_items INTEGER DEFAULT '0' NOT NULL,
	evidence_before INTEGER DEFAULT '0' NOT NULL,
	evidence_after INTEGER DEFAULT '0' NOT NULL,
	error_category VARCHAR(64),
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	completed_at DATETIME,
	PRIMARY KEY (id),
	CONSTRAINT uq_evidence_compaction_runs_public_id UNIQUE (public_id),
	CONSTRAINT ck_evidence_compaction_runs_status CHECK (status IN ('running','completed','partial_failed','failed'))
);
CREATE TABLE plugin_installations (
	plugin_id VARCHAR(128) NOT NULL,
	name VARCHAR(128) NOT NULL,
	version VARCHAR(64) NOT NULL,
	plugin_api VARCHAR(32) NOT NULL,
	yuki_requires VARCHAR(128) NOT NULL,
	manifest_hash VARCHAR(64) NOT NULL,
	entrypoint VARCHAR(255) NOT NULL,
	status VARCHAR(32) NOT NULL,
	enabled BOOLEAN DEFAULT 0 NOT NULL,
	approved_permissions_json TEXT DEFAULT '[]' NOT NULL,
	requested_permissions_json TEXT DEFAULT '[]' NOT NULL,
	failure_count INTEGER DEFAULT '0' NOT NULL,
	last_error_category VARCHAR(64),
	discovered_at DATETIME NOT NULL,
	approved_at DATETIME,
	started_at DATETIME,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (plugin_id),
	CONSTRAINT ck_plugin_installations_failure_count CHECK (failure_count >= 0),
	CONSTRAINT ck_plugin_installations_status CHECK (status IN ('discovered', 'invalid', 'pending_approval', 'approved', 'registered', 'starting', 'running', 'stopping', 'disabled', 'failed', 'incompatible'))
);
CREATE TABLE plugin_audit_events (
	id INTEGER NOT NULL,
	plugin_id VARCHAR(128) NOT NULL,
	actor_user_id VARCHAR(64),
	operation VARCHAR(128) NOT NULL,
	permission VARCHAR(128),
	success BOOLEAN NOT NULL,
	error_category VARCHAR(64),
	detail_json TEXT DEFAULT '{}' NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id)
);
CREATE TABLE person_aliases (
	id INTEGER NOT NULL,
	alias VARCHAR(128) NOT NULL,
	alias_type VARCHAR(24) NOT NULL,
	first_seen_at DATETIME NOT NULL,
	last_seen_at DATETIME NOT NULL,
	canonical_person_id VARCHAR(36) NOT NULL,
	canonical_space_id VARCHAR(36),
	PRIMARY KEY (id),
	FOREIGN KEY(canonical_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
	FOREIGN KEY(canonical_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT
);
CREATE TABLE memory_facts (
	id INTEGER NOT NULL,
	scope_type VARCHAR(16) NOT NULL,
	visibility_type VARCHAR(16),
	kind VARCHAR(16) NOT NULL,
	memory_key VARCHAR(128) NOT NULL,
	category VARCHAR(64) NOT NULL,
	content TEXT NOT NULL,
	normalized_content TEXT NOT NULL,
	importance INTEGER NOT NULL,
	confidence FLOAT NOT NULL,
	source_type VARCHAR(16) NOT NULL,
	authority VARCHAR(16) DEFAULT 'self_report' NOT NULL,
	status VARCHAR(16) NOT NULL,
	conflict_state VARCHAR(16) DEFAULT 'clear' NOT NULL,
	supersedes_id INTEGER,
	valid_from DATETIME,
	valid_until DATETIME,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	last_confirmed_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	invalidated_reason VARCHAR(40),
	validation_version VARCHAR(32) DEFAULT 'legacy' NOT NULL,
	last_audited_at DATETIME,
	review_state VARCHAR(24) DEFAULT 'legacy_unreviewed' NOT NULL,
	canonical_subject_person_id VARCHAR(36),
	canonical_subject_space_id VARCHAR(36),
	canonical_visibility_person_id VARCHAR(36),
	canonical_visibility_space_id VARCHAR(36), title TEXT, prompt_before_title TEXT,
	PRIMARY KEY (id),
	CONSTRAINT ck_memory_facts_scope_type CHECK (scope_type IN ('person', 'person_group', 'group', 'self')),
	CONSTRAINT ck_memory_facts_kind CHECK (kind IN ('fact', 'preference', 'episode')),
	CONSTRAINT ck_memory_facts_source_type CHECK (source_type IN ('automatic', 'explicit', 'rebuild')),
	CONSTRAINT ck_memory_facts_status CHECK (status IN ('active', 'contested', 'superseded', 'invalidated')),
	CONSTRAINT ck_memory_facts_review_state CHECK (review_state IN ('legacy_unreviewed', 'verified', 'quarantined')),
	CONSTRAINT ck_memory_facts_authority CHECK (authority IN ('explicit', 'self_report', 'group_report', 'third_party', 'agent_reflection')),
	CONSTRAINT ck_memory_facts_agent_reflection_scope CHECK (authority != 'agent_reflection' OR scope_type = 'self'),
	CONSTRAINT ck_memory_facts_conflict_state CHECK (conflict_state IN ('clear', 'contested')),
	CONSTRAINT ck_memory_facts_contested_state CHECK (status != 'contested' OR conflict_state = 'contested'),
	CONSTRAINT ck_memory_facts_invalidation_reason CHECK ((status = 'invalidated' AND invalidated_reason IS NOT NULL) OR (status != 'invalidated' AND invalidated_reason IS NULL)),
	CONSTRAINT ck_memory_facts_importance CHECK (importance BETWEEN 1 AND 5),
	CONSTRAINT ck_memory_facts_confidence CHECK (confidence BETWEEN 0 AND 1),
	CONSTRAINT ck_memory_facts_scope_identity CHECK ((scope_type = 'person' AND canonical_subject_person_id IS NOT NULL AND canonical_subject_space_id IS NULL) OR (scope_type = 'person_group' AND canonical_subject_person_id IS NOT NULL AND canonical_subject_space_id IS NOT NULL) OR (scope_type = 'group' AND canonical_subject_person_id IS NULL AND canonical_subject_space_id IS NOT NULL) OR (scope_type = 'self' AND canonical_subject_person_id IS NULL AND canonical_subject_space_id IS NULL)),
	CONSTRAINT ck_memory_facts_self_visibility CHECK ((scope_type != 'self' AND visibility_type IS NULL AND canonical_visibility_person_id IS NULL AND canonical_visibility_space_id IS NULL) OR (scope_type = 'self' AND ((visibility_type = 'global' AND canonical_visibility_person_id IS NULL AND canonical_visibility_space_id IS NULL) OR (visibility_type = 'private' AND canonical_visibility_person_id IS NOT NULL AND canonical_visibility_space_id IS NULL) OR (visibility_type = 'group' AND canonical_visibility_person_id IS NULL AND canonical_visibility_space_id IS NOT NULL)))),
	FOREIGN KEY(supersedes_id) REFERENCES memory_facts (id) ON DELETE SET NULL,
	FOREIGN KEY(canonical_subject_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
	FOREIGN KEY(canonical_subject_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
	FOREIGN KEY(canonical_visibility_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
	FOREIGN KEY(canonical_visibility_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT
);
CREATE TABLE memory_self_reflection_states (
	id INTEGER NOT NULL,
	conversation_key_hash VARCHAR(64) NOT NULL,
	bot_user_id VARCHAR(64) NOT NULL,
	canonical_person_id VARCHAR(36),
	canonical_space_id VARCHAR(36),
	last_event_id INTEGER NOT NULL,
	latest_event_id INTEGER NOT NULL,
	pending_events INTEGER NOT NULL,
	pending_characters INTEGER NOT NULL,
	pending_since DATETIME,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_memory_self_reflection_states_owner CHECK ((canonical_person_id IS NOT NULL AND canonical_space_id IS NULL) OR (canonical_person_id IS NULL AND canonical_space_id IS NOT NULL)),
	CONSTRAINT ck_self_reflection_state_pending CHECK (pending_events >= 0 AND pending_characters >= 0),
	FOREIGN KEY(canonical_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
	FOREIGN KEY(canonical_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT
);
CREATE TABLE memory_self_reflection_runs (
	id INTEGER NOT NULL,
	conversation_key_hash VARCHAR(64) NOT NULL,
	bot_user_id VARCHAR(64) NOT NULL,
	canonical_person_id VARCHAR(36),
	canonical_space_id VARCHAR(36),
	scheduled_slot VARCHAR(32) NOT NULL,
	trigger_reason VARCHAR(32) NOT NULL,
	first_event_id INTEGER NOT NULL,
	last_event_id INTEGER NOT NULL,
	status VARCHAR(16) NOT NULL,
	proposal_count INTEGER NOT NULL,
	committed_count INTEGER NOT NULL,
	error_category VARCHAR(64),
	started_at DATETIME NOT NULL,
	completed_at DATETIME, cycle_id VARCHAR(64), attempt_count INTEGER DEFAULT '0' NOT NULL, retry_state VARCHAR(24), next_attempt_at DATETIME, first_failed_at DATETIME, input_fingerprint VARCHAR(64), processed_events INTEGER DEFAULT '0' NOT NULL, processed_characters INTEGER DEFAULT '0' NOT NULL, checkpoint_json TEXT,
	PRIMARY KEY (id),
	CONSTRAINT ck_memory_self_reflection_runs_owner CHECK ((canonical_person_id IS NOT NULL AND canonical_space_id IS NULL) OR (canonical_person_id IS NULL AND canonical_space_id IS NOT NULL)),
	CONSTRAINT ck_self_reflection_run_status CHECK (status IN ('processing','completed','failed')),
	FOREIGN KEY(canonical_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
	FOREIGN KEY(canonical_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT
);
CREATE TABLE web_search_runs (
	id INTEGER NOT NULL,
	conversation_key VARCHAR(255) NOT NULL,
	trigger_message_id VARCHAR(128) NOT NULL,
	"query" TEXT NOT NULL,
	provider VARCHAR(32) NOT NULL,
	created_at DATETIME NOT NULL,
	partial_failure BOOLEAN NOT NULL, canonical_conversation_id VARCHAR(36) REFERENCES canonical_conversations(id) ON UPDATE RESTRICT ON DELETE RESTRICT, trigger_event_id INTEGER, execution_id VARCHAR(255),
	PRIMARY KEY (id)
);
CREATE TABLE space_bindings (
	id VARCHAR(36) NOT NULL,
	space_id VARCHAR(36) NOT NULL,
	platform VARCHAR(32) NOT NULL,
	external_space_id VARCHAR(255) NOT NULL,
	display_name VARCHAR(128) NOT NULL,
	status VARCHAR(16) NOT NULL,
	revision INTEGER NOT NULL,
	first_seen_at DATETIME NOT NULL,
	last_seen_at DATETIME NOT NULL,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_space_bindings_platform_space UNIQUE (platform, external_space_id),
	CONSTRAINT ck_space_bindings_id CHECK (length(id) = 36 AND id = lower(id) AND id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'),
	CONSTRAINT ck_space_bindings_space_id CHECK (length(space_id) = 36 AND space_id = lower(space_id) AND space_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'),
	CONSTRAINT ck_space_bindings_platform CHECK (length(platform) > 0 AND length(platform) <= 32 AND platform = lower(platform) AND platform = trim(platform)),
	CONSTRAINT ck_space_bindings_external_space_id CHECK (length(external_space_id) > 0 AND length(external_space_id) <= 255 AND external_space_id = trim(external_space_id)),
	CONSTRAINT ck_space_bindings_status CHECK (status IN ('active', 'disabled')),
	CONSTRAINT ck_space_bindings_revision CHECK (revision >= 1),
	CONSTRAINT ck_space_bindings_seen_range CHECK (first_seen_at <= last_seen_at),
	FOREIGN KEY(space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT
);
CREATE TABLE memory_dream_clusters (
	id INTEGER NOT NULL,
	run_id INTEGER NOT NULL,
	cluster_key VARCHAR(64) NOT NULL,
	partition_key VARCHAR(64) NOT NULL,
	bot_user_id VARCHAR(64) NOT NULL,
	canonical_subject_person_id VARCHAR(36),
	canonical_subject_space_id VARCHAR(36),
	canonical_visibility_person_id VARCHAR(36),
	canonical_visibility_space_id VARCHAR(36),
	kind VARCHAR(16) NOT NULL,
	status VARCHAR(16) NOT NULL,
	fact_ids_json TEXT NOT NULL,
	fingerprint VARCHAR(64) NOT NULL,
	attempts INTEGER NOT NULL,
	model_calls INTEGER NOT NULL,
	operation_count INTEGER NOT NULL,
	error_category VARCHAR(64),
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	completed_at DATETIME, step VARCHAR(16) DEFAULT 'organize' NOT NULL CONSTRAINT ck_memory_dream_clusters_step CHECK (step IN ('distill','organize')),
	PRIMARY KEY (id),
	CONSTRAINT uq_memory_dream_clusters_run_key UNIQUE (run_id, cluster_key),
	CONSTRAINT ck_memory_dream_clusters_status CHECK (status IN ('pending','processing','completed','failed','stale','skipped','rolled_back')),
	CONSTRAINT ck_dream_cluster_kind CHECK (kind IN ('fact','preference','episode')),
	CONSTRAINT ck_memory_dream_clusters_owner CHECK (NOT (canonical_visibility_person_id IS NOT NULL AND canonical_visibility_space_id IS NOT NULL) AND NOT ((canonical_subject_person_id IS NOT NULL OR canonical_subject_space_id IS NOT NULL) AND (canonical_visibility_person_id IS NOT NULL OR canonical_visibility_space_id IS NOT NULL))),
	FOREIGN KEY(run_id) REFERENCES memory_dream_runs (id) ON DELETE CASCADE,
	FOREIGN KEY(canonical_subject_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
	FOREIGN KEY(canonical_subject_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
	FOREIGN KEY(canonical_visibility_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
	FOREIGN KEY(canonical_visibility_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT
);
CREATE TABLE model_invocations (
	id INTEGER NOT NULL,
	task VARCHAR(64) NOT NULL,
	profile_id VARCHAR(64) NOT NULL,
	provider VARCHAR(64) NOT NULL,
	model VARCHAR(256) NOT NULL,
	success BOOLEAN NOT NULL,
	prompt_tokens INTEGER,
	completion_tokens INTEGER,
	total_tokens INTEGER,
	cached_prompt_tokens INTEGER,
	latency_seconds FLOAT NOT NULL,
	error_category VARCHAR(128),
	created_at DATETIME NOT NULL, runtime_turn_id VARCHAR(64), canonical_conversation_id VARCHAR(36) REFERENCES canonical_conversations(id) ON UPDATE RESTRICT ON DELETE RESTRICT, physical_request_count INTEGER, unknown_usage_request_count INTEGER, native_search_requested BOOLEAN, cache_creation_input_tokens INTEGER, cache_creation_5m_input_tokens INTEGER, cache_creation_1h_input_tokens INTEGER, request_kind VARCHAR(32), request_chain_id VARCHAR(64), route_head_id VARCHAR(64), reported_cost FLOAT, plan_account VARCHAR, plan_credits FLOAT,
	PRIMARY KEY (id),
	CONSTRAINT ck_model_invocations_latency CHECK (latency_seconds >= 0)
);
CREATE TABLE plugin_state (
	id INTEGER NOT NULL,
	plugin_id VARCHAR(128) NOT NULL,
	namespace VARCHAR(128) NOT NULL,
	"key" VARCHAR(128) NOT NULL,
	value_json TEXT NOT NULL,
	version INTEGER NOT NULL,
	expires_at DATETIME,
	updated_at DATETIME NOT NULL,
	canonical_person_id VARCHAR(36),
	PRIMARY KEY (id),
	CONSTRAINT uq_plugin_state_namespace_key UNIQUE (plugin_id, namespace, "key"),
	CONSTRAINT ck_plugin_state_version CHECK (version >= 1),
	FOREIGN KEY(plugin_id) REFERENCES plugin_installations (plugin_id) ON DELETE CASCADE,
	FOREIGN KEY(canonical_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT
);
CREATE TABLE plugin_agent_sessions (
	session_id VARCHAR(64) NOT NULL,
	plugin_id VARCHAR(128) NOT NULL,
	scope_type VARCHAR(16) NOT NULL,
	name VARCHAR(128) NOT NULL,
	model VARCHAR(128) NOT NULL,
	instructions TEXT NOT NULL,
	persistence VARCHAR(16) NOT NULL,
	context_profile VARCHAR(32) NOT NULL,
	status VARCHAR(16) NOT NULL,
	next_sequence INTEGER NOT NULL,
	turn_count INTEGER NOT NULL,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	last_active_at DATETIME NOT NULL,
	expires_at DATETIME,
	canonical_owner_person_id VARCHAR(36),
	canonical_space_id VARCHAR(36),
	PRIMARY KEY (session_id),
	CONSTRAINT ck_plugin_agent_sessions_scope_type CHECK (scope_type IN ('user', 'group', 'plugin')),
	CONSTRAINT ck_plugin_agent_sessions_scope_owner CHECK ((scope_type = 'plugin' AND canonical_owner_person_id IS NULL AND canonical_space_id IS NULL) OR (scope_type = 'user' AND canonical_owner_person_id IS NOT NULL AND canonical_space_id IS NULL) OR (scope_type = 'group' AND canonical_space_id IS NOT NULL)),
	CONSTRAINT ck_plugin_agent_sessions_status CHECK (status IN ('active', 'closed', 'expired', 'blocked')),
	CONSTRAINT ck_plugin_agent_sessions_persistence CHECK (persistence IN ('ephemeral', 'durable')),
	CONSTRAINT ck_plugin_agent_sessions_context_profile CHECK (context_profile IN ('none', 'current_user', 'current_group')),
	CONSTRAINT ck_plugin_agent_sessions_instructions CHECK (length(instructions) >= 1 AND length(instructions) <= 8000),
	CONSTRAINT ck_plugin_agent_sessions_sequence CHECK (next_sequence >= 1),
	CONSTRAINT ck_plugin_agent_sessions_turn_count CHECK (turn_count >= 0),
	FOREIGN KEY(plugin_id) REFERENCES plugin_installations (plugin_id) ON DELETE CASCADE,
	FOREIGN KEY(canonical_owner_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
	FOREIGN KEY(canonical_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT
);
CREATE TABLE plugin_media_artifacts (
	handle_id VARCHAR(128) NOT NULL,
	plugin_id VARCHAR(128) NOT NULL,
	content_type VARCHAR(128) NOT NULL,
	filename VARCHAR(255) NOT NULL,
	byte_size INTEGER NOT NULL,
	sha256 VARCHAR(64) NOT NULL,
	storage_path TEXT NOT NULL,
	created_at DATETIME NOT NULL,
	expires_at DATETIME NOT NULL,
	PRIMARY KEY (handle_id),
	FOREIGN KEY(plugin_id) REFERENCES plugin_installations (plugin_id) ON DELETE CASCADE,
	CONSTRAINT ck_plugin_media_artifacts_size CHECK (byte_size > 0)
);
CREATE TABLE memory_self_reflection_results (
	id INTEGER NOT NULL,
	run_id INTEGER NOT NULL,
	fact_id INTEGER NOT NULL,
	result_kind VARCHAR(16) NOT NULL,
	result_index INTEGER NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(run_id) REFERENCES memory_self_reflection_runs (id) ON DELETE CASCADE,
	FOREIGN KEY(fact_id) REFERENCES memory_facts (id) ON DELETE CASCADE,
	CONSTRAINT uq_self_reflection_result_position UNIQUE (run_id, result_kind, result_index),
	CONSTRAINT ck_self_reflection_result_kind CHECK (result_kind IN ('episode','proposal'))
);
CREATE TABLE memory_embedding_jobs (
	id INTEGER NOT NULL,
	fact_id INTEGER NOT NULL,
	profile_id INTEGER NOT NULL,
	content_hash VARCHAR(64) NOT NULL,
	status VARCHAR(16) NOT NULL,
	attempts INTEGER NOT NULL,
	next_attempt_at DATETIME NOT NULL,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	error_category VARCHAR(64),
	PRIMARY KEY (id),
	CONSTRAINT ck_memory_embedding_jobs_status CHECK (status IN ('pending', 'processing', 'done', 'failed')),
	CONSTRAINT ck_memory_embedding_jobs_attempts CHECK (attempts >= 0),
	CONSTRAINT ck_memory_embedding_jobs_content_hash_length CHECK (length(content_hash) = 64),
	FOREIGN KEY(fact_id) REFERENCES memory_facts (id) ON DELETE CASCADE,
	FOREIGN KEY(profile_id) REFERENCES memory_embedding_profiles (id) ON DELETE CASCADE,
	CONSTRAINT uq_memory_embedding_jobs_fact_profile UNIQUE (fact_id, profile_id)
);
CREATE TABLE web_search_sources (
	id INTEGER NOT NULL,
	run_id INTEGER NOT NULL,
	ordinal INTEGER NOT NULL,
	title VARCHAR(512) NOT NULL,
	url TEXT NOT NULL,
	domain VARCHAR(255) NOT NULL,
	snippet TEXT NOT NULL,
	published_at DATETIME,
	provider_score FLOAT,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(run_id) REFERENCES web_search_runs (id) ON DELETE CASCADE,
	CONSTRAINT uq_web_search_sources_run_url UNIQUE (run_id, url)
);
CREATE TABLE "memory_dream_operations" (
	id INTEGER NOT NULL,
	public_id VARCHAR(36) NOT NULL,
	cluster_id INTEGER NOT NULL,
	action_index INTEGER NOT NULL,
	operation_type VARCHAR(16) NOT NULL,
	status VARCHAR(16) NOT NULL,
	anchor_fact_id INTEGER,
	output_fact_id INTEGER,
	source_fact_ids_json TEXT NOT NULL,
	added_evidence_ids_json TEXT DEFAULT '[]' NOT NULL,
	added_relation_ids_json TEXT DEFAULT '[]' NOT NULL,
	result_signature VARCHAR(64),
	created_at DATETIME NOT NULL,
	committed_at DATETIME,
	rolled_back_at DATETIME, decision_focuses_json TEXT DEFAULT '[]' NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_memory_dream_operations_status CHECK (status IN ('processing','committed','rolled_back')),
	CONSTRAINT uq_memory_dream_operations_public_id UNIQUE (public_id),
	CONSTRAINT uq_memory_dream_operations_cluster_action UNIQUE (cluster_id, action_index),
	CONSTRAINT ck_memory_dream_operations_type CHECK (operation_type IN ('keep','merge','synthesize','recompose','contest','resolve')),
	FOREIGN KEY(anchor_fact_id) REFERENCES memory_facts (id) ON DELETE SET NULL,
	FOREIGN KEY(output_fact_id) REFERENCES memory_facts (id) ON DELETE SET NULL,
	FOREIGN KEY(cluster_id) REFERENCES memory_dream_clusters (id) ON DELETE CASCADE
);
CREATE TABLE memory_dream_cluster_previews (
	id INTEGER NOT NULL,
	public_id VARCHAR(36) NOT NULL,
	cluster_id INTEGER NOT NULL,
	source_fingerprint VARCHAR(64) NOT NULL,
	proposal_json TEXT NOT NULL,
	schema_version INTEGER NOT NULL,
	model_calls INTEGER NOT NULL,
	source_characters INTEGER NOT NULL,
	output_characters INTEGER NOT NULL,
	status VARCHAR(16) NOT NULL,
	created_at DATETIME NOT NULL,
	applied_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(cluster_id) REFERENCES memory_dream_clusters (id) ON DELETE CASCADE,
	CONSTRAINT uq_memory_dream_previews_public_id UNIQUE (public_id),
	CONSTRAINT ck_memory_dream_previews_status CHECK (status IN ('ready','applied','stale','superseded'))
);
CREATE TABLE plugin_agent_messages (
	id INTEGER NOT NULL,
	session_id VARCHAR(64) NOT NULL,
	sequence INTEGER NOT NULL,
	role VARCHAR(16) NOT NULL,
	sender_user_id VARCHAR(64),
	content TEXT NOT NULL,
	metadata_json TEXT NOT NULL,
	created_at DATETIME NOT NULL,
	canonical_sender_person_id VARCHAR(36),
	PRIMARY KEY (id),
	CONSTRAINT uq_plugin_agent_messages_session_sequence UNIQUE (session_id, sequence),
	CONSTRAINT ck_plugin_agent_messages_role CHECK (role IN ('user', 'assistant', 'tool')),
	CONSTRAINT ck_plugin_agent_messages_sequence CHECK (sequence >= 1),
	CONSTRAINT ck_plugin_agent_messages_sender CHECK (canonical_sender_person_id IS NULL OR role = 'user'),
	FOREIGN KEY(session_id) REFERENCES plugin_agent_sessions (session_id) ON DELETE CASCADE,
	FOREIGN KEY(canonical_sender_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT
);
CREATE TABLE automation_step_runs (
	id INTEGER NOT NULL,
	run_id INTEGER NOT NULL,
	step_id VARCHAR(32) NOT NULL,
	capability VARCHAR(128) NOT NULL,
	status VARCHAR(16) NOT NULL,
	input_summary_json TEXT DEFAULT '{}' NOT NULL,
	output_summary_json TEXT DEFAULT '{}' NOT NULL,
	started_at DATETIME NOT NULL,
	finished_at DATETIME,
	error_category VARCHAR(64),
	PRIMARY KEY (id),
	FOREIGN KEY(run_id) REFERENCES automation_runs (id) ON DELETE CASCADE
);
CREATE TABLE memory_dream_operation_sources (
	id INTEGER NOT NULL,
	operation_id INTEGER NOT NULL,
	fact_id INTEGER NOT NULL,
	position INTEGER NOT NULL,
	before_status VARCHAR(16) NOT NULL,
	before_conflict_state VARCHAR(16) NOT NULL,
	before_invalidated_reason VARCHAR(40),
	before_authority VARCHAR(16) NOT NULL,
	before_confidence FLOAT NOT NULL,
	before_last_confirmed_at DATETIME NOT NULL,
	before_signature VARCHAR(64) NOT NULL,
	after_signature VARCHAR(64),
	PRIMARY KEY (id),
	FOREIGN KEY(operation_id) REFERENCES memory_dream_operations (id) ON DELETE CASCADE,
	FOREIGN KEY(fact_id) REFERENCES memory_facts (id) ON DELETE CASCADE,
	CONSTRAINT uq_memory_dream_operation_sources_fact UNIQUE (operation_id, fact_id)
);
CREATE TABLE memory_dream_operation_results (
	id INTEGER NOT NULL,
	operation_id INTEGER NOT NULL,
	fact_id INTEGER NOT NULL,
	position INTEGER NOT NULL,
	result_signature VARCHAR(64) NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(operation_id) REFERENCES memory_dream_operations (id) ON DELETE CASCADE,
	FOREIGN KEY(fact_id) REFERENCES memory_facts (id) ON DELETE CASCADE,
	CONSTRAINT uq_memory_dream_results_position UNIQUE (operation_id, position),
	CONSTRAINT uq_memory_dream_results_fact UNIQUE (operation_id, fact_id)
);
CREATE TABLE memory_dream_fact_checkpoints (
	fact_id INTEGER NOT NULL,
	signature VARCHAR(64) NOT NULL,
	last_operation_id INTEGER,
	checked_at DATETIME NOT NULL,
	PRIMARY KEY (fact_id),
	FOREIGN KEY(fact_id) REFERENCES memory_facts (id) ON DELETE CASCADE,
	FOREIGN KEY(last_operation_id) REFERENCES memory_dream_operations (id) ON DELETE SET NULL
);
CREATE TABLE memory_evidence_compaction_items (
	id INTEGER NOT NULL,
	run_id INTEGER NOT NULL,
	fact_id INTEGER NOT NULL,
	provenance_type VARCHAR(24) NOT NULL,
	dream_operation_id INTEGER,
	status VARCHAR(16) NOT NULL,
	evidence_before INTEGER DEFAULT '0' NOT NULL,
	evidence_after INTEGER DEFAULT '0' NOT NULL,
	deleted_count INTEGER DEFAULT '0' NOT NULL,
	error_category VARCHAR(64),
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	completed_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(run_id) REFERENCES memory_evidence_compaction_runs (id) ON DELETE CASCADE,
	FOREIGN KEY(fact_id) REFERENCES memory_facts (id) ON DELETE CASCADE,
	FOREIGN KEY(dream_operation_id) REFERENCES memory_dream_operations (id) ON DELETE SET NULL,
	CONSTRAINT uq_evidence_compaction_items_fact UNIQUE (run_id, fact_id),
	CONSTRAINT ck_evidence_compaction_items_provenance CHECK (provenance_type IN ('self_reflection','dream')),
	CONSTRAINT ck_evidence_compaction_items_status CHECK (status IN ('pending','processing','completed','skipped','failed'))
);
CREATE TABLE media_analyses (
	id INTEGER NOT NULL,
	source_event_id INTEGER,
	segment_index INTEGER DEFAULT '0' NOT NULL,
	content_hash VARCHAR(64) NOT NULL,
	analysis_mode VARCHAR(16) NOT NULL,
	question_hash VARCHAR(64) DEFAULT '' NOT NULL,
	provider VARCHAR(32) NOT NULL,
	model VARCHAR(128) NOT NULL,
	prompt_version VARCHAR(64) NOT NULL,
	observation_json TEXT NOT NULL,
	created_at DATETIME NOT NULL,
	expires_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_media_analyses_analysis_mode CHECK (analysis_mode IN ('general', 'meme', 'ocr', 'question')),
	CONSTRAINT ck_media_analyses_segment_index CHECK (segment_index >= 0),
	FOREIGN KEY(source_event_id) REFERENCES chat_events (id) ON DELETE CASCADE,
	CONSTRAINT uq_media_analyses_cache_key UNIQUE (content_hash, analysis_mode, question_hash, model, prompt_version)
);
CREATE TABLE memory_fact_relations (
            id INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL,
            source_fact_id INTEGER NOT NULL REFERENCES memory_facts(id) ON DELETE CASCADE,
            target_fact_id INTEGER NOT NULL REFERENCES memory_facts(id) ON DELETE CASCADE,
            relation_type VARCHAR(16) NOT NULL
                CHECK (relation_type IN ('supports', 'contradicts', 'refines', 'equivalent')),
            confidence FLOAT NOT NULL CHECK (confidence BETWEEN 0 AND 1),
            source_event_id INTEGER REFERENCES chat_events(id) ON DELETE SET NULL,
            created_at DATETIME NOT NULL,
            CONSTRAINT ck_memory_fact_relations_distinct
                CHECK (source_fact_id != target_fact_id),
            CONSTRAINT uq_memory_fact_relations_pair_type
                UNIQUE (source_fact_id, target_fact_id, relation_type)
        );
CREATE TABLE "memory_fact_state_events" (
            id INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL,
            fact_id INTEGER NOT NULL REFERENCES memory_facts(id) ON DELETE CASCADE,
            action VARCHAR(24) NOT NULL CHECK (
                action IN ('created', 'confirmed', 'superseded', 'contested',
                    'conflict_cleared', 'invalidated', 'restored', 'merged',
                    'expired', 'stale_invalidated')
            ),
            from_status VARCHAR(16),
            to_status VARCHAR(16),
            from_conflict_state VARCHAR(16),
            to_conflict_state VARCHAR(16),
            reason_code VARCHAR(64) NOT NULL,
            source_event_id INTEGER REFERENCES chat_events(id) ON DELETE SET NULL,
            actor_user_id VARCHAR(64),
            created_at DATETIME NOT NULL
        );
CREATE TABLE memory_claim_candidate_evidence (
	id INTEGER NOT NULL,
	candidate_id INTEGER NOT NULL,
	event_id INTEGER NOT NULL,
	created_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_memory_claim_candidate_evidence UNIQUE (candidate_id, event_id),
	FOREIGN KEY(candidate_id) REFERENCES memory_claim_candidates (id) ON DELETE CASCADE,
	FOREIGN KEY(event_id) REFERENCES chat_events (id) ON DELETE CASCADE
);
CREATE TABLE "memory_evidence" (
	id INTEGER NOT NULL,
	fact_id INTEGER NOT NULL,
	event_id INTEGER,
	source_speaker_user_id VARCHAR(64) NOT NULL,
	relation VARCHAR(24) NOT NULL,
	excerpt TEXT NOT NULL,
	created_at DATETIME NOT NULL,
	confidence FLOAT DEFAULT '1.0' NOT NULL,
	authority VARCHAR(16) DEFAULT 'self_report' NOT NULL,
	tool_receipt_id INTEGER,
	PRIMARY KEY (id),
	CONSTRAINT uq_memory_evidence_fact_event UNIQUE (fact_id, event_id),
	CONSTRAINT ck_memory_evidence_authority CHECK (authority IN ('explicit', 'self_report', 'group_report', 'third_party', 'agent_reflection')),
	CONSTRAINT ck_memory_evidence_confidence CHECK (confidence BETWEEN 0 AND 1),
	CONSTRAINT ck_memory_evidence_relation CHECK (relation IN ('self_statement', 'group_statement', 'third_party_statement', 'explicit_command', 'confirmation', 'correction', 'retraction', 'rebuild', 'agent_reflection')),
	CONSTRAINT fk_memory_evidence_tool_receipt FOREIGN KEY(tool_receipt_id) REFERENCES memory_tool_receipts (id) ON DELETE CASCADE,
	CONSTRAINT uq_memory_evidence_fact_tool_receipt UNIQUE (fact_id, tool_receipt_id),
	CONSTRAINT ck_memory_evidence_source CHECK ((event_id IS NOT NULL AND tool_receipt_id IS NULL) OR (event_id IS NULL AND tool_receipt_id IS NOT NULL)),
	FOREIGN KEY(event_id) REFERENCES chat_events (id) ON DELETE CASCADE,
	FOREIGN KEY(fact_id) REFERENCES memory_facts (id) ON DELETE CASCADE
);
CREATE VIRTUAL TABLE memory_facts_fts USING fts5(
                content,
                memory_key,
                category,
                content='memory_facts',
                content_rowid='id',
                tokenize='trigram'
            );
CREATE TABLE sandbox_task_runs (
	request_id VARCHAR(256) NOT NULL, 
	source_conversation_id VARCHAR(36) NOT NULL, 
	source_json TEXT NOT NULL, 
	payload_hash VARCHAR(64) NOT NULL, 
	run_id VARCHAR(36), 
	status VARCHAR(16) NOT NULL, 
	completion_json TEXT, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, progress_json TEXT DEFAULT '{}' NOT NULL, 
	PRIMARY KEY (request_id), 
	CONSTRAINT ck_sandbox_task_run_status CHECK (status IN ('waiting','completed')), 
	FOREIGN KEY(source_conversation_id) REFERENCES canonical_conversations (id) ON DELETE RESTRICT, 
	UNIQUE (run_id)
);
CREATE TABLE sandbox_task_continuations (
	request_id VARCHAR(256) NOT NULL, 
	state VARCHAR(16) NOT NULL, 
	claim_token VARCHAR(36), 
	attempts INTEGER NOT NULL, 
	reason VARCHAR(64), 
	outcome_json TEXT, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (request_id), 
	CONSTRAINT ck_sandbox_continuation_state CHECK (state IN ('ready','claimed','observed','finished','uncertain','blocked')), 
	CONSTRAINT ck_sandbox_continuation_attempts CHECK (attempts >= 0), 
	FOREIGN KEY(request_id) REFERENCES sandbox_task_runs (request_id) ON DELETE RESTRICT
);
CREATE TABLE prompt_projections (
	view_key VARCHAR(64) NOT NULL, 
	conversation_id VARCHAR(36) NOT NULL, 
	generation INTEGER NOT NULL, 
	source_revision INTEGER NOT NULL, 
	starts_after_event_id INTEGER NOT NULL, 
	epoch_id VARCHAR(36) NOT NULL, 
	context_key VARCHAR(64) NOT NULL, 
	revision INTEGER NOT NULL, 
	rebuild_reason VARCHAR(32) NOT NULL, 
	invalidated_reason VARCHAR(32), 
	byte_size INTEGER NOT NULL, 
	updated_at DATETIME NOT NULL, selected_summary_text TEXT, selected_summary_coverage INTEGER DEFAULT '0' NOT NULL, selected_summary_kind VARCHAR(32), selected_summary_renderer INTEGER, tail_ordinal INTEGER DEFAULT '0' NOT NULL, item_count INTEGER DEFAULT '0' NOT NULL, 
	PRIMARY KEY (view_key), 
	CONSTRAINT ck_prompt_projection_size CHECK (revision >= 1 AND byte_size >= 2), 
	FOREIGN KEY(conversation_id) REFERENCES canonical_conversations (id) ON DELETE CASCADE
);
CREATE TABLE runtime_work (
	id VARCHAR(36) NOT NULL, 
	conversation_id VARCHAR(36) NOT NULL, 
	generation INTEGER NOT NULL, 
	source_key VARCHAR(256) NOT NULL, 
	source_json TEXT NOT NULL, 
	goal TEXT NOT NULL, 
	revision INTEGER DEFAULT '1' NOT NULL, 
	state VARCHAR(24) NOT NULL, 
	reason VARCHAR(128), 
	model_requests INTEGER DEFAULT '0' NOT NULL, 
	tool_calls INTEGER DEFAULT '0' NOT NULL, 
	active_seconds FLOAT DEFAULT '0' NOT NULL, 
	sent_messages INTEGER DEFAULT '0' NOT NULL, 
	checkpoint_json TEXT DEFAULT '{}' NOT NULL, 
	created FLOAT NOT NULL, 
	updated FLOAT NOT NULL, parent_work_id VARCHAR(36) REFERENCES runtime_work(id) ON DELETE RESTRICT, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_runtime_work_state CHECK (state IN ('queued','running','waiting_external','waiting_user','suspended','completed','failed','cancelled')), 
	CONSTRAINT ck_runtime_work_counters CHECK (revision >= 1 AND model_requests >= 0 AND tool_calls >= 0 AND sent_messages >= 0), 
	FOREIGN KEY(conversation_id) REFERENCES canonical_conversations (id) ON DELETE RESTRICT, 
	UNIQUE (source_key)
);
CREATE TABLE runtime_work_scopes (
	conversation_id VARCHAR(36) NOT NULL, 
	generation INTEGER NOT NULL, 
	cancel_epoch INTEGER DEFAULT '0' NOT NULL, 
	fence INTEGER DEFAULT '0' NOT NULL, 
	owner VARCHAR(36), 
	lease_until FLOAT DEFAULT '0' NOT NULL, 
	PRIMARY KEY (conversation_id), 
	FOREIGN KEY(conversation_id) REFERENCES canonical_conversations (id) ON DELETE RESTRICT
);
CREATE TABLE runtime_work_inputs (
	id INTEGER NOT NULL, 
	conversation_id VARCHAR(36) NOT NULL, 
	generation INTEGER NOT NULL, 
	source_key VARCHAR(256) NOT NULL, 
	event_id INTEGER, 
	work_id VARCHAR(36), 
	kind VARCHAR(24) NOT NULL, 
	state VARCHAR(16) DEFAULT 'pending' NOT NULL, 
	attempt_id VARCHAR(36), 
	ready BOOLEAN DEFAULT '1' NOT NULL, 
	prepare_owner VARCHAR(36), 
	payload_json TEXT DEFAULT '{}' NOT NULL, 
	created FLOAT NOT NULL, disposition VARCHAR(16), effect_key VARCHAR(256), 
	PRIMARY KEY (id), 
	CONSTRAINT ck_runtime_work_input_state CHECK (state IN ('pending','staged','consumed','cancelled')), 
	FOREIGN KEY(conversation_id) REFERENCES canonical_conversations (id) ON DELETE RESTRICT, 
	UNIQUE (source_key), 
	FOREIGN KEY(event_id) REFERENCES chat_events (id) ON DELETE SET NULL, 
	FOREIGN KEY(work_id) REFERENCES runtime_work (id) ON DELETE RESTRICT
);
CREATE TABLE runtime_work_effects (
	effect_key VARCHAR(256) NOT NULL, 
	work_id VARCHAR(36) NOT NULL, 
	kind VARCHAR(24) NOT NULL, 
	state VARCHAR(16) NOT NULL, 
	receipt_json TEXT DEFAULT '{}' NOT NULL, 
	created FLOAT NOT NULL, 
	updated FLOAT NOT NULL, 
	PRIMARY KEY (effect_key), 
	CONSTRAINT ck_runtime_work_effect_state CHECK (state IN ('prepared','accepted','failed','unknown')), 
	FOREIGN KEY(work_id) REFERENCES runtime_work (id) ON DELETE RESTRICT
);
CREATE TABLE runtime_work_media (
	sha256 VARCHAR(64) NOT NULL, 
	content BLOB NOT NULL, 
	PRIMARY KEY (sha256)
);
CREATE TABLE runtime_work_media_refs (
	work_id VARCHAR(36) NOT NULL, 
	sha256 VARCHAR(64) NOT NULL, 
	PRIMARY KEY (work_id, sha256), 
	FOREIGN KEY(work_id) REFERENCES runtime_work (id) ON DELETE CASCADE, 
	FOREIGN KEY(sha256) REFERENCES runtime_work_media (sha256)
);
CREATE TABLE runtime_work_recovery (
	work_id VARCHAR(36) NOT NULL, 
	activation_id VARCHAR(36) NOT NULL, 
	exit_reason VARCHAR(64) DEFAULT 'running' NOT NULL, 
	stage VARCHAR(32) DEFAULT 'activation' NOT NULL, 
	failure_json TEXT DEFAULT '{}' NOT NULL, 
	attempts INTEGER DEFAULT '0' NOT NULL, 
	not_before FLOAT DEFAULT '0' NOT NULL, 
	updated FLOAT NOT NULL, 
	PRIMARY KEY (work_id), 
	FOREIGN KEY(work_id) REFERENCES runtime_work (id) ON DELETE CASCADE
);
CREATE TABLE runtime_delivery_intents (
	id VARCHAR(256) NOT NULL, 
	work_id VARCHAR(36) NOT NULL, 
	kind VARCHAR(24) NOT NULL, 
	message_count INTEGER DEFAULT '1' NOT NULL, 
	state VARCHAR(24) NOT NULL, 
	payload_json TEXT DEFAULT '{}' NOT NULL, 
	receipt_json TEXT DEFAULT '{}' NOT NULL, 
	created FLOAT NOT NULL, 
	updated FLOAT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(work_id) REFERENCES runtime_work (id) ON DELETE CASCADE
);
CREATE TABLE runtime_automation_cursors (
	run_id INTEGER NOT NULL, 
	script_hash VARCHAR(64) NOT NULL, 
	phase VARCHAR(24) NOT NULL, 
	payload_json TEXT NOT NULL, 
	updated FLOAT NOT NULL, 
	PRIMARY KEY (run_id), 
	FOREIGN KEY(run_id) REFERENCES automation_runs (id) ON DELETE CASCADE
);
CREATE TABLE memory_self_reflection_cycles (
	id VARCHAR(64) NOT NULL, 
	source_key VARCHAR(128) NOT NULL, 
	"trigger" VARCHAR(16) NOT NULL, 
	source_event_id INTEGER, 
	conversation_id VARCHAR(36), 
	status VARCHAR(24) NOT NULL, 
	created_at DATETIME NOT NULL, 
	started_at DATETIME, 
	completed_at DATETIME, 
	report_json TEXT NOT NULL, 
	delivery_state VARCHAR(24) NOT NULL, 
	delivery_receipt_json TEXT, 
	PRIMARY KEY (id), 
	UNIQUE (source_key)
);
CREATE TABLE memory_self_reflection_requests (
	id INTEGER NOT NULL, 
	attempt_kind VARCHAR(24) DEFAULT 'initial' NOT NULL, 
	run_id INTEGER NOT NULL, 
	local_date VARCHAR(10) NOT NULL, 
	created_at DATETIME NOT NULL, 
	status VARCHAR(24) NOT NULL, 
	output_tokens INTEGER, 
	PRIMARY KEY (id)
);
CREATE TABLE autonomy_initiative_feedback (
	run_id VARCHAR(36) NOT NULL, 
	sequence INTEGER NOT NULL, 
	outcome VARCHAR(16) NOT NULL, 
	payload_json TEXT NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (run_id, sequence), 
	FOREIGN KEY(run_id) REFERENCES autonomy_initiative_runs (id) ON DELETE RESTRICT, 
	CHECK (sequence >= 1)
);
CREATE TABLE memory_initiative_reflection_cursors (
	initiative_run_id VARCHAR(36) NOT NULL, 
	last_receipt_id INTEGER NOT NULL, 
	PRIMARY KEY (initiative_run_id), 
	FOREIGN KEY(initiative_run_id) REFERENCES autonomy_initiative_runs (id) ON DELETE RESTRICT
);
CREATE TABLE memory_initiative_reflection_windows (
	reflection_run_id INTEGER NOT NULL, 
	initiative_run_id VARCHAR(36) NOT NULL, 
	first_receipt_id INTEGER NOT NULL, 
	last_receipt_id INTEGER NOT NULL, 
	PRIMARY KEY (reflection_run_id), 
	UNIQUE (initiative_run_id, first_receipt_id), 
	FOREIGN KEY(reflection_run_id) REFERENCES memory_self_reflection_runs (id) ON DELETE CASCADE, 
	FOREIGN KEY(initiative_run_id) REFERENCES autonomy_initiative_runs (id) ON DELETE RESTRICT
);
CREATE TABLE runtime_work_waits (
	id VARCHAR(36) NOT NULL, 
	work_id VARCHAR(36) NOT NULL, 
	conversation_id VARCHAR(36) NOT NULL, 
	generation INTEGER NOT NULL, 
	principal_kind VARCHAR(8) NOT NULL, 
	principal_id VARCHAR(36) NOT NULL, 
	call_key VARCHAR(256) NOT NULL, 
	request_json TEXT NOT NULL, 
	mode VARCHAR(3) NOT NULL, 
	conditions_json TEXT NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	deadline FLOAT, 
	created FLOAT NOT NULL, 
	updated FLOAT NOT NULL, 
	delivered FLOAT, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_runtime_work_wait_mode CHECK (mode IN ('any','all')), 
	CONSTRAINT ck_runtime_work_wait_status CHECK (status IN ('active','delivered','cancelled','expired','invalidated')), 
	CONSTRAINT ck_runtime_work_wait_principal CHECK ((principal_kind = 'self' AND principal_id = 'self') OR (principal_kind = 'person' AND principal_id != '' AND principal_id != 'self')), 
	FOREIGN KEY(work_id) REFERENCES runtime_work (id) ON DELETE RESTRICT, 
	FOREIGN KEY(conversation_id) REFERENCES canonical_conversations (id) ON DELETE RESTRICT, 
	UNIQUE (call_key)
);
CREATE TABLE conversation_media_items (
	source_event_id INTEGER NOT NULL, 
	attachment_index INTEGER NOT NULL, 
	conversation_id VARCHAR(36) NOT NULL, 
	generation INTEGER NOT NULL, 
	segment_index INTEGER NOT NULL, 
	kind VARCHAR(16) NOT NULL, 
	display_name VARCHAR(80) DEFAULT '' NOT NULL, 
	declared_size INTEGER, 
	created_at DATETIME NOT NULL, 
	cache_status VARCHAR(16) DEFAULT 'uncached' NOT NULL, 
	content_sha256 VARCHAR(64), 
	cached_at DATETIME, 
	expires_at DATETIME, 
	cache_name VARCHAR(100), source_snapshot_json TEXT, 
	PRIMARY KEY (source_event_id, attachment_index), 
	CONSTRAINT ck_conversation_media_indices CHECK (attachment_index >= 0 AND segment_index >= 0), 
	CONSTRAINT ck_conversation_media_status CHECK (cache_status IN ('uncached', 'cached', 'expired')), 
	FOREIGN KEY(source_event_id) REFERENCES chat_events (id) ON DELETE CASCADE, 
	FOREIGN KEY(conversation_id) REFERENCES canonical_conversations (id) ON DELETE CASCADE
);
CREATE TABLE canonical_generation_reset_batches (
	batch_id VARCHAR(64) NOT NULL, 
	conversation_id VARCHAR(36) NOT NULL, 
	prior_generation INTEGER NOT NULL, 
	new_generation INTEGER NOT NULL, 
	floor_event_id INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (batch_id, conversation_id), 
	FOREIGN KEY(conversation_id) REFERENCES canonical_conversations (id) ON DELETE CASCADE
);
CREATE TABLE execution_trace_state (
	id INTEGER NOT NULL, 
	privacy_generation INTEGER NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE "execution_trace_entries" (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	conversation_id VARCHAR(36), 
	turn_id VARCHAR(64) NOT NULL, 
	operation_id VARCHAR(36) NOT NULL, 
	parent_operation_id VARCHAR(36), 
	work_id VARCHAR(36), 
	activation_id VARCHAR(64), 
	execution_id VARCHAR(128), 
	source_event_id INTEGER, 
	generation INTEGER, 
	origin VARCHAR(64), 
	kind VARCHAR(40) NOT NULL, 
	payload_status VARCHAR(24) NOT NULL, 
	payload_gzip BLOB, 
	payload_sha256 VARCHAR(64), 
	payload_bytes INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	delivered_event_id INTEGER, 
	CONSTRAINT fk_execution_trace_delivered_event FOREIGN KEY(delivered_event_id) REFERENCES chat_events (id) ON DELETE SET NULL, 
	FOREIGN KEY(source_event_id) REFERENCES chat_events (id) ON DELETE SET NULL, 
	FOREIGN KEY(conversation_id) REFERENCES canonical_conversations (id) ON DELETE CASCADE
);
CREATE TABLE "runtime_work_budgets" (
	root_id VARCHAR(36) NOT NULL, 
	models INTEGER DEFAULT '0' NOT NULL, 
	tools INTEGER DEFAULT '0' NOT NULL, 
	model_limit INTEGER, 
	tool_limit INTEGER, 
	PRIMARY KEY (root_id), 
	CONSTRAINT ck_runtime_budget_usage CHECK (models >= 0 AND tools >= 0), 
	FOREIGN KEY(root_id) REFERENCES runtime_work (id) ON DELETE CASCADE
);
CREATE TABLE runtime_protocol_objects (
	sha256 VARCHAR(64) NOT NULL, 
	byte_size INTEGER NOT NULL, 
	prepared_at FLOAT NOT NULL, 
	deleting BOOLEAN DEFAULT '0' NOT NULL, 
	PRIMARY KEY (sha256), 
	CONSTRAINT ck_protocol_object_bytes CHECK (byte_size >= 0)
);
CREATE TABLE runtime_protocol_refs (
	work_id VARCHAR(36) NOT NULL, 
	sha256 VARCHAR(64) NOT NULL, 
	PRIMARY KEY (work_id, sha256), 
	FOREIGN KEY(work_id) REFERENCES runtime_work (id) ON DELETE CASCADE, 
	FOREIGN KEY(sha256) REFERENCES runtime_protocol_objects (sha256) ON DELETE RESTRICT
);
CREATE TABLE runtime_protocol_usage (
	id INTEGER NOT NULL, 
	byte_size INTEGER DEFAULT '0' NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_protocol_usage_singleton CHECK (id = 1 AND byte_size >= 0)
);
CREATE TABLE tool_artifact_refs (
	owner_kind VARCHAR(24) NOT NULL, 
	owner_id VARCHAR(128) NOT NULL, 
	handle_id VARCHAR(64) NOT NULL, 
	PRIMARY KEY (owner_kind, owner_id, handle_id), 
	FOREIGN KEY(handle_id) REFERENCES tool_artifacts (handle_id) ON DELETE CASCADE
);
CREATE TABLE model_context_observations (
	id VARCHAR(36) NOT NULL, 
	conversation_id VARCHAR(36) NOT NULL, 
	generation INTEGER NOT NULL, 
	actor_id VARCHAR(128) NOT NULL, 
	read_scope TEXT NOT NULL, 
	source_key VARCHAR(256) NOT NULL, 
	source_work_id VARCHAR(36), 
	source_event_id INTEGER, 
	version INTEGER NOT NULL, 
	privacy_generation INTEGER DEFAULT '0' NOT NULL, 
	payload_json TEXT NOT NULL, 
	summary_view_key VARCHAR(64), 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_context_observation_source UNIQUE (source_key), 
	FOREIGN KEY(conversation_id) REFERENCES canonical_conversations (id) ON DELETE CASCADE, 
	FOREIGN KEY(source_work_id) REFERENCES runtime_work (id) ON DELETE SET NULL, 
	FOREIGN KEY(source_event_id) REFERENCES chat_events (id) ON DELETE CASCADE
);
CREATE TABLE ordinary_turn_admissions (
	event_id INTEGER NOT NULL, 
	conversation_id VARCHAR(36) NOT NULL, 
	generation INTEGER NOT NULL, 
	source_revision VARCHAR(128) NOT NULL, 
	actor_person_id VARCHAR(36) NOT NULL, 
	presence_id VARCHAR(36) NOT NULL, 
	activation_id VARCHAR(36) NOT NULL, 
	coordinator_version INTEGER NOT NULL, 
	unit_key VARCHAR(256), 
	target_hint VARCHAR(256), 
	basis_json TEXT NOT NULL, 
	route VARCHAR(16) NOT NULL, 
	work_id VARCHAR(36), 
	input_id INTEGER, 
	created FLOAT NOT NULL, interrupted_request VARCHAR(256), 
	PRIMARY KEY (event_id), 
	CHECK (generation >= 1 AND coordinator_version >= 0), 
	CHECK (route IN ('ordinary', 'work')), 
	FOREIGN KEY(event_id) REFERENCES chat_events (id) ON DELETE CASCADE, 
	FOREIGN KEY(conversation_id) REFERENCES canonical_conversations (id) ON DELETE CASCADE, 
	FOREIGN KEY(work_id) REFERENCES runtime_work (id) ON DELETE SET NULL, 
	FOREIGN KEY(input_id) REFERENCES runtime_work_inputs (id) ON DELETE SET NULL
);
CREATE TABLE "automation_runs" (
	id INTEGER NOT NULL, 
	automation_id INTEGER NOT NULL, 
	scheduled_for DATETIME NOT NULL, 
	actual_started_at DATETIME NOT NULL, 
	finished_at DATETIME, 
	status VARCHAR(16) NOT NULL, 
	idempotency_key VARCHAR(128) NOT NULL, 
	steps_completed INTEGER DEFAULT '0' NOT NULL, 
	llm_calls INTEGER DEFAULT '0' NOT NULL, 
	tool_calls INTEGER DEFAULT '0' NOT NULL, 
	messages_sent INTEGER DEFAULT '0' NOT NULL, 
	error_category VARCHAR(64), 
	result_summary_json TEXT DEFAULT '{}' NOT NULL, 
	created_at DATETIME NOT NULL, version_id INTEGER REFERENCES automation_versions(id) ON DELETE RESTRICT, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_automation_runs_scheduled_for UNIQUE (automation_id, scheduled_for), 
	CONSTRAINT uq_automation_runs_idempotency_key UNIQUE (idempotency_key), 
	CONSTRAINT ck_automation_runs_status CHECK (status IN ('running', 'succeeded', 'failed', 'cancelled', 'missed', 'uncertain', 'blocked')), 
	FOREIGN KEY(automation_id) REFERENCES automations (id) ON DELETE CASCADE
);
CREATE TABLE "runtime_subagents" (
	work_id VARCHAR(36) NOT NULL, 
	source_key VARCHAR(256) NOT NULL, 
	brief_json TEXT NOT NULL, 
	result_json TEXT DEFAULT '{}' NOT NULL, 
	owner VARCHAR(36), 
	fence INTEGER DEFAULT '0' NOT NULL, 
	lease_until FLOAT DEFAULT '0' NOT NULL, 
	cancel_epoch INTEGER DEFAULT '0' NOT NULL, 
	notified_revision INTEGER DEFAULT '0' NOT NULL, 
	archived_at FLOAT, executor_json TEXT, 
	PRIMARY KEY (work_id), 
	CONSTRAINT fk_runtime_subagents_work_id_runtime_work FOREIGN KEY(work_id) REFERENCES runtime_work (id) ON DELETE RESTRICT, 
	UNIQUE (source_key)
);
CREATE TABLE client_devices (
	id VARCHAR(36) NOT NULL, 
	person_id VARCHAR(36) NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	label VARCHAR(128) NOT NULL, 
	created_at DATETIME NOT NULL, 
	revoked_at DATETIME, purpose VARCHAR(16) DEFAULT 'chat' NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(person_id) REFERENCES persons (id) ON DELETE CASCADE, 
	UNIQUE (token_hash)
);
CREATE TABLE client_link_codes (
	id VARCHAR(36) NOT NULL, 
	code_hash VARCHAR(64) NOT NULL, 
	person_id VARCHAR(36) NOT NULL, 
	issuer_principal_id VARCHAR(36) NOT NULL, 
	issuer_source VARCHAR(32) NOT NULL, 
	source_binding_id VARCHAR(36), 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	used_at DATETIME, purpose VARCHAR(16) DEFAULT 'chat' NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (code_hash), 
	FOREIGN KEY(person_id) REFERENCES persons (id) ON DELETE CASCADE
);
CREATE TABLE "memory_mutation_receipts" (
	id INTEGER NOT NULL, 
	mutation_id VARCHAR(36) NOT NULL, 
	idempotency_key VARCHAR(64) NOT NULL, 
	claim_fingerprint VARCHAR(64) NOT NULL, 
	target_fingerprint VARCHAR(64) NOT NULL, 
	trigger_event_id INTEGER, 
	conversation_key VARCHAR(255) NOT NULL, 
	current_group_id VARCHAR(64), 
	turn_origin VARCHAR(32) NOT NULL, 
	delegation_mode VARCHAR(32) NOT NULL, 
	trigger_actor_user_id VARCHAR(64) NOT NULL, 
	decision_actor_type VARCHAR(16) NOT NULL, 
	decision_actor_id VARCHAR(64), 
	executed_by_bot_user_id VARCHAR(64), 
	requested_operation VARCHAR(24) NOT NULL, 
	applied_operation VARCHAR(24) NOT NULL, 
	old_fact_id INTEGER, 
	new_fact_id INTEGER, 
	outcome VARCHAR(32) NOT NULL, 
	reason_code VARCHAR(64) NOT NULL, 
	created_at DATETIME NOT NULL, 
	trigger_source_type VARCHAR(24) DEFAULT 'chat_event' NOT NULL, 
	dream_operation_id INTEGER, 
	initiative_run_id VARCHAR(36), 
	PRIMARY KEY (id), 
	CONSTRAINT ck_memory_mutation_decision_actor_type CHECK (decision_actor_type IN ('agent','worker','command','admin','plugin','reflection','system')), 
	CONSTRAINT fk_memory_mutation_receipts_dream_operation FOREIGN KEY(dream_operation_id) REFERENCES memory_dream_operations (id) ON DELETE CASCADE, 
	CONSTRAINT ck_memory_mutation_outcome CHECK (outcome IN ('processing','committed','committed_as_contested','deduplicated','no_change','rejected')), 
	CONSTRAINT uq_memory_mutation_receipts_mutation_id UNIQUE (mutation_id), 
	CONSTRAINT uq_memory_mutation_receipts_idempotency UNIQUE (idempotency_key), 
	CONSTRAINT fk_mutation_receipt_initiative FOREIGN KEY(initiative_run_id) REFERENCES autonomy_initiative_runs (id) ON DELETE RESTRICT, 
	CONSTRAINT ck_memory_mutation_applied_operation CHECK (applied_operation IN ('create','correct','invalidate','restore','contest','merge','reassign','update_metadata','merge_evidence','noop')), 
	CONSTRAINT ck_memory_mutation_requested_operation CHECK (requested_operation IN ('create','correct','invalidate','restore','contest','merge','reassign','update_metadata')), 
	FOREIGN KEY(new_fact_id) REFERENCES memory_facts (id) ON DELETE SET NULL, 
	FOREIGN KEY(old_fact_id) REFERENCES memory_facts (id) ON DELETE SET NULL, 
	FOREIGN KEY(trigger_event_id) REFERENCES chat_events (id) ON DELETE CASCADE
);
CREATE TABLE "persons" (
	id VARCHAR(36) NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	revision INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	display_name VARCHAR(128) DEFAULT '' NOT NULL, 
	merged_into_person_id VARCHAR(36), is_superuser BOOLEAN DEFAULT (0) NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_persons_revision CHECK (revision >= 1), 
	CONSTRAINT ck_persons_id CHECK (length(id) = 36 AND id = lower(id) AND id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_persons_enabled CHECK (enabled IN (0, 1)), 
	CONSTRAINT fk_persons_merged_into_person_id_persons FOREIGN KEY(merged_into_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT
);
CREATE TABLE "control_command_receipts" (
	id INTEGER NOT NULL, 
	principal_id VARCHAR(36) NOT NULL, 
	request_id VARCHAR(36) NOT NULL, 
	payload_hash VARCHAR(64) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	result_resource_id VARCHAR(255), 
	effective_state_json VARCHAR(4096), 
	result_revision INTEGER, 
	problem_code VARCHAR(64), 
	audit_id INTEGER, 
	operation_kind VARCHAR(64), 
	operation_ref VARCHAR(128), 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	request_person_id VARCHAR(36), request_conversation_id VARCHAR(36) REFERENCES canonical_conversations(id) ON DELETE RESTRICT, source_event_id INTEGER, expected_revision INTEGER, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_control_command_receipts_operation CHECK ((operation_kind IS NULL AND operation_ref IS NULL) OR (operation_kind IS NOT NULL AND operation_ref IS NOT NULL AND length(operation_kind) > 0 AND length(operation_kind) <= 64 AND operation_kind = trim(operation_kind) AND length(operation_ref) > 0 AND length(operation_ref) <= 128 AND operation_ref = trim(operation_ref))), 
	CONSTRAINT ck_control_command_receipts_result_resource_id CHECK (result_resource_id IS NULL OR (length(result_resource_id) > 0 AND length(result_resource_id) <= 255 AND result_resource_id = trim(result_resource_id))), 
	CONSTRAINT ck_control_command_receipts_payload_hash CHECK (length(payload_hash) = 64 AND payload_hash = lower(payload_hash) AND payload_hash GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT fk_control_command_receipts_audit FOREIGN KEY(audit_id) REFERENCES admin_operation_events (id) ON DELETE RESTRICT, 
	CONSTRAINT ck_control_command_receipts_effective_state CHECK (effective_state_json IS NULL OR (length(effective_state_json) > 0 AND length(effective_state_json) <= 4096 AND effective_state_json = trim(effective_state_json) AND json_valid(effective_state_json) AND substr(effective_state_json, 1, 1) = '{')), 
	CONSTRAINT ck_control_command_receipts_result_revision CHECK (result_revision IS NULL OR result_revision >= 1), 
	CONSTRAINT ck_control_command_receipts_principal_id CHECK (length(principal_id) = 36 AND principal_id = lower(principal_id) AND principal_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_control_command_receipts_audit_id CHECK (audit_id IS NULL OR audit_id >= 1), 
	CONSTRAINT ck_control_command_receipts_status CHECK (status IN ('succeeded', 'failed', 'running', 'unknown')), 
	CONSTRAINT ck_control_command_receipts_lifecycle CHECK ((status = 'succeeded' AND problem_code IS NULL AND audit_id IS NOT NULL AND audit_id >= 1 AND effective_state_json IS NOT NULL) OR (status = 'failed' AND problem_code IS NOT NULL AND length(problem_code) > 0 AND length(problem_code) <= 64 AND problem_code = trim(problem_code) AND effective_state_json IS NULL AND result_resource_id IS NULL AND result_revision IS NULL) OR (status IN ('running', 'unknown') AND audit_id IS NOT NULL AND audit_id >= 1 AND result_resource_id IS NULL AND result_revision IS NULL AND effective_state_json IS NULL AND operation_kind = 'control' AND operation_ref IS NOT NULL AND ((status = 'running' AND problem_code IS NULL) OR (status = 'unknown' AND problem_code IS NOT NULL)))), 
	CONSTRAINT ck_control_command_receipts_request_id CHECK (length(request_id) = 36 AND request_id = lower(request_id) AND request_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]')
);
CREATE TABLE prompt_projection_chunks (
	view_key VARCHAR(64) NOT NULL, 
	epoch_id VARCHAR(36) NOT NULL, 
	ordinal INTEGER NOT NULL, 
	payload_json TEXT NOT NULL, 
	PRIMARY KEY (view_key, epoch_id, ordinal), 
	CONSTRAINT ck_prompt_projection_chunk_ordinal CHECK (ordinal >= 1), 
	FOREIGN KEY(view_key) REFERENCES prompt_projections (view_key) ON DELETE CASCADE
);
CREATE TABLE social_emoji_intents (
	id VARCHAR(36) NOT NULL, 
	source_turn_id VARCHAR(128) NOT NULL, 
	tool_call_id VARCHAR(128) NOT NULL, 
	source_conversation_id VARCHAR(36) NOT NULL, 
	payload_hash VARCHAR(64) NOT NULL, 
	target_kind VARCHAR(16) NOT NULL, 
	target_id VARCHAR(36) NOT NULL, 
	source_json TEXT NOT NULL, 
	intent_json TEXT NOT NULL, 
	selected_json TEXT, 
	closed BOOLEAN DEFAULT 0 NOT NULL, 
	error_category VARCHAR(64), 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_social_emoji_call UNIQUE (source_turn_id, tool_call_id), 
	FOREIGN KEY(source_conversation_id) REFERENCES canonical_conversations (id) ON DELETE CASCADE
);
CREATE TABLE accounts (
	id VARCHAR(36) NOT NULL, 
	platform VARCHAR(32) NOT NULL, 
	external_account_id VARCHAR(255) NOT NULL, 
	display_name VARCHAR(128) DEFAULT '' NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_accounts_native_key UNIQUE (platform, external_account_id), 
	CONSTRAINT ck_accounts_id CHECK (length(id) = 36 AND id = lower(id) AND id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_accounts_platform CHECK (length(platform) > 0 AND length(platform) <= 32 AND platform = lower(platform) AND platform = trim(platform)), 
	CONSTRAINT ck_accounts_native_id CHECK (length(external_account_id) > 0 AND length(external_account_id) <= 255 AND external_account_id = trim(external_account_id))
);
CREATE TABLE account_assignments (
	id VARCHAR(36) NOT NULL, 
	account_id VARCHAR(36) NOT NULL, 
	kind VARCHAR(16) NOT NULL, 
	person_id VARCHAR(36), 
	status VARCHAR(16) DEFAULT 'active' NOT NULL, 
	started_at DATETIME, 
	ended_at DATETIME, 
	first_seen_at DATETIME NOT NULL, 
	last_seen_at DATETIME NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	revision INTEGER NOT NULL, 
	ingest_eligible BOOLEAN DEFAULT '1' NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_account_assignments_id CHECK (length(id) = 36 AND id = lower(id) AND id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_account_assignments_kind CHECK (kind IN ('person', 'yuki')), 
	CONSTRAINT ck_account_assignments_owner CHECK ((kind='person' AND person_id IS NOT NULL) OR (kind='yuki' AND person_id IS NULL)), 
	CONSTRAINT ck_account_assignments_status CHECK (status IN ('active', 'disabled', 'ended')), 
	CONSTRAINT ck_account_assignments_revision CHECK (revision >= 1), 
	FOREIGN KEY(account_id) REFERENCES accounts (id) ON DELETE RESTRICT, 
	FOREIGN KEY(person_id) REFERENCES persons (id) ON DELETE RESTRICT
);
CREATE TABLE account_space_profiles (
	account_id VARCHAR(36) NOT NULL, 
	space_binding_id VARCHAR(36) NOT NULL, 
	display_name VARCHAR(128) DEFAULT '' NOT NULL, 
	first_seen_at DATETIME NOT NULL, 
	last_seen_at DATETIME NOT NULL, 
	PRIMARY KEY (account_id, space_binding_id), 
	FOREIGN KEY(account_id) REFERENCES accounts (id) ON DELETE CASCADE, 
	FOREIGN KEY(space_binding_id) REFERENCES space_bindings (id) ON DELETE CASCADE
);
CREATE TABLE account_name_observations (
	id INTEGER NOT NULL, 
	account_id VARCHAR(36) NOT NULL, 
	assignment_id VARCHAR(36), 
	space_binding_id VARCHAR(36), 
	name VARCHAR(128) NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	first_seen_at DATETIME NOT NULL, 
	last_seen_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(account_id) REFERENCES accounts (id) ON DELETE CASCADE, 
	FOREIGN KEY(assignment_id) REFERENCES account_assignments (id) ON DELETE CASCADE, 
	FOREIGN KEY(space_binding_id) REFERENCES space_bindings (id) ON DELETE CASCADE
);
CREATE TABLE "automation_versions" (
	id INTEGER NOT NULL, 
	automation_id INTEGER NOT NULL, 
	version INTEGER NOT NULL, 
	script_json TEXT NOT NULL, 
	script_hash VARCHAR(64) NOT NULL, 
	authority_snapshot_json TEXT, 
	canonical_target_person_id VARCHAR(36), 
	canonical_target_space_id VARCHAR(36), 
	canonical_presence_id VARCHAR(36), 
	updated_by VARCHAR(64) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_automation_versions_number UNIQUE (automation_id, version), 
	FOREIGN KEY(automation_id) REFERENCES automations (id) ON DELETE CASCADE, 
	FOREIGN KEY(canonical_target_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_target_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_presence_id) REFERENCES account_assignments (id) ON DELETE RESTRICT ON UPDATE RESTRICT
);
CREATE TABLE "canonical_conversations" (
	id VARCHAR(36) NOT NULL, 
	kind VARCHAR(16) NOT NULL, 
	person_id VARCHAR(36), 
	identity_binding_id VARCHAR(36), 
	space_id VARCHAR(36), 
	entry_presence_id VARCHAR(36), 
	space_binding_id VARCHAR(36), 
	thread_id VARCHAR(128), 
	primary_alias_id VARCHAR(36) NOT NULL, 
	primary_marker INTEGER DEFAULT 1 NOT NULL, 
	generation INTEGER NOT NULL, 
	prompt_source_revision INTEGER DEFAULT 0 NOT NULL, 
	starts_after_event_id INTEGER NOT NULL, 
	last_event_id INTEGER NOT NULL, 
	last_generation_change_event_id INTEGER NOT NULL, 
	revision INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_canonical_conversations_person FOREIGN KEY(person_id) REFERENCES persons (id) ON DELETE RESTRICT, 
	CONSTRAINT fk_canonical_conversations_binding FOREIGN KEY(identity_binding_id) REFERENCES account_assignments (id) ON DELETE RESTRICT, 
	CONSTRAINT fk_canonical_conversations_space FOREIGN KEY(space_id) REFERENCES spaces (id) ON DELETE RESTRICT, 
	CONSTRAINT fk_conversations_entry_presence FOREIGN KEY(entry_presence_id) REFERENCES account_assignments (id) ON DELETE RESTRICT, 
	CONSTRAINT fk_conversations_space_binding FOREIGN KEY(space_binding_id) REFERENCES space_bindings (id) ON DELETE RESTRICT, 
	CONSTRAINT fk_canonical_conversations_primary_alias FOREIGN KEY(id, primary_alias_id, primary_marker) REFERENCES conversation_legacy_aliases (conversation_id, id, is_primary) ON DELETE NO ACTION ON UPDATE NO ACTION DEFERRABLE INITIALLY DEFERRED, 
	CONSTRAINT ck_canonical_conversations_id CHECK (length(id) = 36 AND id = lower(id) AND id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_canonical_conversations_kind CHECK (kind IN ('private', 'space')), 
	CONSTRAINT ck_canonical_conversations_owner_xor CHECK ((kind = 'private' AND person_id IS NOT NULL AND space_id IS NULL AND identity_binding_id IS NOT NULL) OR (kind = 'space' AND space_id IS NOT NULL AND person_id IS NULL AND identity_binding_id IS NULL)), 
	CONSTRAINT ck_canonical_conversations_person_id CHECK (person_id IS NULL OR (length(person_id) = 36 AND person_id = lower(person_id) AND person_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]')), 
	CONSTRAINT ck_canonical_conversations_space_id CHECK (space_id IS NULL OR (length(space_id) = 36 AND space_id = lower(space_id) AND space_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]')), 
	CONSTRAINT ck_canonical_conversations_primary_alias_id CHECK (length(primary_alias_id) = 36 AND primary_alias_id = lower(primary_alias_id) AND primary_alias_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_canonical_conversations_primary_marker CHECK (primary_marker = 1), 
	CONSTRAINT ck_canonical_conversations_generation CHECK (generation >= 1), 
	CONSTRAINT ck_canonical_conversations_revision CHECK (revision >= 1), 
	CONSTRAINT ck_canonical_conversations_watermarks CHECK (starts_after_event_id >= 0 AND last_event_id >= 0 AND last_generation_change_event_id >= 0 AND starts_after_event_id <= last_event_id AND last_generation_change_event_id <= last_event_id)
);
CREATE TABLE "person_active_routes" (
	person_id VARCHAR(36) NOT NULL, 
	identity_binding_id VARCHAR(36) NOT NULL, 
	presence_id VARCHAR(36) NOT NULL, 
	route_generation INTEGER NOT NULL, 
	paused BOOLEAN NOT NULL, 
	revision INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (person_id), 
	CONSTRAINT fk_person_active_routes_person FOREIGN KEY(person_id) REFERENCES persons (id) ON DELETE RESTRICT, 
	CONSTRAINT fk_person_active_routes_binding FOREIGN KEY(identity_binding_id) REFERENCES account_assignments (id) ON DELETE RESTRICT, 
	CONSTRAINT fk_person_active_routes_presence FOREIGN KEY(presence_id) REFERENCES account_assignments (id) ON DELETE RESTRICT, 
	CONSTRAINT ck_person_active_routes_person_id CHECK (length(person_id) = 36 AND person_id = lower(person_id) AND person_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_person_active_routes_binding_id CHECK (length(identity_binding_id) = 36 AND identity_binding_id = lower(identity_binding_id) AND identity_binding_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_person_active_routes_presence_id CHECK (length(presence_id) = 36 AND presence_id = lower(presence_id) AND presence_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_person_active_routes_generation CHECK (route_generation >= 1), 
	CONSTRAINT ck_person_active_routes_paused CHECK (paused IN (0, 1)), 
	CONSTRAINT ck_person_active_routes_revision CHECK (revision >= 1)
);
CREATE TABLE "space_binding_ingest_routes" (
	space_binding_id VARCHAR(36) NOT NULL, 
	ingest_presence_id VARCHAR(36) NOT NULL, 
	route_generation INTEGER NOT NULL, 
	paused BOOLEAN NOT NULL, 
	revision INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (space_binding_id), 
	CONSTRAINT fk_space_binding_ingest_routes_binding FOREIGN KEY(space_binding_id) REFERENCES space_bindings (id) ON DELETE RESTRICT, 
	CONSTRAINT fk_space_binding_ingest_routes_presence FOREIGN KEY(ingest_presence_id) REFERENCES account_assignments (id) ON DELETE RESTRICT, 
	CONSTRAINT ck_space_binding_ingest_routes_binding_id CHECK (length(space_binding_id) = 36 AND space_binding_id = lower(space_binding_id) AND space_binding_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_space_binding_ingest_routes_presence_id CHECK (length(ingest_presence_id) = 36 AND ingest_presence_id = lower(ingest_presence_id) AND ingest_presence_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_space_binding_ingest_routes_generation CHECK (route_generation >= 1), 
	CONSTRAINT ck_space_binding_ingest_routes_paused CHECK (paused IN (0, 1)), 
	CONSTRAINT ck_space_binding_ingest_routes_revision CHECK (revision >= 1)
);
CREATE TABLE "space_active_routes" (
	space_id VARCHAR(36) NOT NULL, 
	space_binding_id VARCHAR(36) NOT NULL, 
	presence_id VARCHAR(36) NOT NULL, 
	route_generation INTEGER NOT NULL, 
	paused BOOLEAN NOT NULL, 
	revision INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (space_id), 
	CONSTRAINT fk_space_active_routes_space FOREIGN KEY(space_id) REFERENCES spaces (id) ON DELETE RESTRICT, 
	CONSTRAINT fk_space_active_routes_binding FOREIGN KEY(space_binding_id) REFERENCES space_bindings (id) ON DELETE RESTRICT, 
	CONSTRAINT fk_space_active_routes_presence FOREIGN KEY(presence_id) REFERENCES account_assignments (id) ON DELETE RESTRICT, 
	CONSTRAINT ck_space_active_routes_space_id CHECK (length(space_id) = 36 AND space_id = lower(space_id) AND space_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_space_active_routes_binding_id CHECK (length(space_binding_id) = 36 AND space_binding_id = lower(space_binding_id) AND space_binding_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_space_active_routes_presence_id CHECK (length(presence_id) = 36 AND presence_id = lower(presence_id) AND presence_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_space_active_routes_generation CHECK (route_generation >= 1), 
	CONSTRAINT ck_space_active_routes_paused CHECK (paused IN (0, 1)), 
	CONSTRAINT ck_space_active_routes_revision CHECK (revision >= 1)
);
CREATE TABLE "plugin_background_target_grants" (
	id INTEGER NOT NULL, 
	plugin_id VARCHAR(128) NOT NULL, 
	target_type VARCHAR(16) NOT NULL, 
	target_id VARCHAR(64) NOT NULL, 
	bot_user_id VARCHAR(64) NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	created_by_user_id VARCHAR(64) NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	canonical_target_person_id VARCHAR(36), 
	canonical_target_space_id VARCHAR(36), 
	canonical_created_by_person_id VARCHAR(36), 
	canonical_presence_id VARCHAR(36), 
	canonical_conversation_id VARCHAR(36), 
	PRIMARY KEY (id), 
	CONSTRAINT ck_plugin_background_target_type CHECK (target_type IN ('group', 'private')), 
	CONSTRAINT ck_plugin_background_target_owner CHECK (NOT (canonical_target_person_id IS NOT NULL AND canonical_target_space_id IS NOT NULL) AND (canonical_target_person_id IS NULL OR target_type = 'private') AND (canonical_target_space_id IS NULL OR target_type = 'group') AND (enabled = 0 OR (canonical_created_by_person_id IS NOT NULL AND canonical_presence_id IS NOT NULL AND ((target_type = 'private' AND canonical_target_person_id IS NOT NULL AND canonical_target_space_id IS NULL) OR (target_type = 'group' AND canonical_target_person_id IS NULL AND canonical_target_space_id IS NOT NULL))))), 
	FOREIGN KEY(plugin_id) REFERENCES plugin_installations (plugin_id) ON DELETE CASCADE, 
	FOREIGN KEY(canonical_target_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_target_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_created_by_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_presence_id) REFERENCES account_assignments (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_conversation_id) REFERENCES canonical_conversations (id) ON DELETE RESTRICT
);
CREATE TABLE "plugin_notification_outbox" (
	id INTEGER NOT NULL, 
	source_person_id VARCHAR(36), 
	prepared_json TEXT, 
	notification_id VARCHAR(64) NOT NULL, 
	part_key VARCHAR(255) NOT NULL, 
	source_event_id INTEGER NOT NULL, 
	plugin_id VARCHAR(128) NOT NULL, 
	target_type VARCHAR(16) NOT NULL, 
	target_id VARCHAR(64) NOT NULL, 
	bot_user_id VARCHAR(64) NOT NULL, 
	part_type VARCHAR(16) NOT NULL, 
	text TEXT NOT NULL, 
	media_handle_id VARCHAR(128), 
	status VARCHAR(16) NOT NULL, 
	attempts INTEGER NOT NULL, 
	max_attempts INTEGER NOT NULL, 
	next_attempt_at DATETIME NOT NULL, 
	lease_until DATETIME, 
	platform_message_id VARCHAR(128), 
	last_error_category VARCHAR(64), 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	sent_at DATETIME, 
	canonical_target_person_id VARCHAR(36), 
	canonical_target_space_id VARCHAR(36), 
	canonical_conversation_id VARCHAR(36), 
	canonical_presence_id VARCHAR(36), event_id INTEGER REFERENCES chat_events(id) ON DELETE SET NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_plugin_notification_outbox_part UNIQUE (notification_id, part_key), 
	CONSTRAINT ck_plugin_outbox_target_type CHECK (target_type IN ('group', 'private')), 
	CONSTRAINT ck_plugin_outbox_target_owner CHECK (NOT (canonical_target_person_id IS NOT NULL AND canonical_target_space_id IS NOT NULL) AND (canonical_target_person_id IS NULL OR target_type = 'private') AND (canonical_target_space_id IS NULL OR target_type = 'group') AND (status NOT IN ('pending', 'processing') OR (canonical_conversation_id IS NOT NULL AND canonical_presence_id IS NOT NULL AND ((target_type = 'private' AND canonical_target_person_id IS NOT NULL AND canonical_target_space_id IS NULL) OR (target_type = 'group' AND canonical_target_person_id IS NULL AND canonical_target_space_id IS NOT NULL))))), 
	CONSTRAINT ck_plugin_notification_outbox_part_type CHECK (part_type IN ('text', 'media', 'agent_reply')), 
	CONSTRAINT ck_plugin_notification_outbox_status CHECK (status IN ('pending', 'processing', 'sent', 'failed', 'uncertain', 'cancelled')), 
	CONSTRAINT ck_plugin_outbox_attempts CHECK (attempts >= 0 AND max_attempts >= 1), 
	FOREIGN KEY(source_person_id) REFERENCES persons (id) ON DELETE RESTRICT, 
	FOREIGN KEY(source_event_id) REFERENCES chat_events (id) ON DELETE CASCADE, 
	FOREIGN KEY(plugin_id) REFERENCES plugin_installations (plugin_id) ON DELETE CASCADE, 
	FOREIGN KEY(canonical_target_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_target_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_conversation_id) REFERENCES canonical_conversations (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_presence_id) REFERENCES account_assignments (id) ON DELETE RESTRICT ON UPDATE RESTRICT
);
CREATE TABLE "plugin_background_turn_jobs" (
	id INTEGER NOT NULL, 
	source_person_id VARCHAR(36), 
	source_event_id INTEGER NOT NULL, 
	plugin_id VARCHAR(128) NOT NULL, 
	target_type VARCHAR(16) NOT NULL, 
	target_id VARCHAR(64) NOT NULL, 
	bot_user_id VARCHAR(64) NOT NULL, 
	agent_intent VARCHAR(1000) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	attempts INTEGER NOT NULL, 
	max_attempts INTEGER NOT NULL, 
	next_attempt_at DATETIME NOT NULL, 
	lease_until DATETIME, 
	generated_text TEXT NOT NULL, 
	tool_calls_used INTEGER NOT NULL, 
	model_requests INTEGER NOT NULL, 
	last_error_category VARCHAR(64), 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	completed_at DATETIME, 
	canonical_target_person_id VARCHAR(36), 
	canonical_target_space_id VARCHAR(36), 
	canonical_conversation_id VARCHAR(36), 
	canonical_presence_id VARCHAR(36), 
	work_id VARCHAR(36), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_plugin_background_turn_source UNIQUE (source_event_id), 
	CONSTRAINT ck_plugin_turn_target_type CHECK (target_type IN ('group', 'private')), 
	CONSTRAINT ck_plugin_turn_target_owner CHECK (NOT (canonical_target_person_id IS NOT NULL AND canonical_target_space_id IS NOT NULL) AND (canonical_target_person_id IS NULL OR target_type = 'private') AND (canonical_target_space_id IS NULL OR target_type = 'group') AND (status NOT IN ('pending', 'processing') OR (canonical_conversation_id IS NOT NULL AND canonical_presence_id IS NOT NULL AND ((target_type = 'private' AND canonical_target_person_id IS NOT NULL AND canonical_target_space_id IS NULL) OR (target_type = 'group' AND canonical_target_person_id IS NULL AND canonical_target_space_id IS NOT NULL))))), 
	CONSTRAINT ck_plugin_background_turn_status CHECK (status IN ('pending', 'processing', 'completed', 'failed', 'cancelled')), 
	CONSTRAINT ck_plugin_turn_attempts CHECK (attempts >= 0 AND max_attempts >= 1), 
	FOREIGN KEY(source_person_id) REFERENCES persons (id) ON DELETE RESTRICT, 
	FOREIGN KEY(source_event_id) REFERENCES chat_events (id) ON DELETE CASCADE, 
	FOREIGN KEY(plugin_id) REFERENCES plugin_installations (plugin_id) ON DELETE CASCADE, 
	FOREIGN KEY(canonical_target_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_target_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_conversation_id) REFERENCES canonical_conversations (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_presence_id) REFERENCES account_assignments (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(work_id) REFERENCES runtime_work (id) ON DELETE RESTRICT
);
CREATE TABLE "runtime_work_journal" (
	work_id VARCHAR(36) NOT NULL, 
	chain_id VARCHAR(36) NOT NULL, 
	contract VARCHAR(64) NOT NULL, 
	source_revision INTEGER NOT NULL, 
	phase VARCHAR(24) NOT NULL, 
	payload_json TEXT NOT NULL, 
	updated FLOAT NOT NULL, 
	PRIMARY KEY (work_id), 
	FOREIGN KEY(work_id) REFERENCES runtime_work (id) ON DELETE RESTRICT
);
CREATE TABLE "social_operation_receipts" (
	id VARCHAR(36) NOT NULL, 
	source_turn_id VARCHAR(128) NOT NULL, 
	tool_call_id VARCHAR(128) NOT NULL, 
	source_conversation_id VARCHAR(36) NOT NULL, 
	action VARCHAR(32) NOT NULL, 
	payload_hash VARCHAR(64) NOT NULL, 
	target_kind VARCHAR(16) NOT NULL, 
	target_id VARCHAR(36) NOT NULL, 
	presence_id VARCHAR(36), 
	status VARCHAR(16) NOT NULL, 
	platform_reference VARCHAR(255), 
	error_category VARCHAR(64), 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	event_id INTEGER, 
	planned_parts INTEGER, 
	prepared_json TEXT, original_event_id INTEGER, original_conversation_id VARCHAR(36), 
	PRIMARY KEY (id), 
	CONSTRAINT uq_social_operation_call UNIQUE (source_turn_id, tool_call_id), 
	CONSTRAINT ck_social_operation_status CHECK (status IN ('prepared','executing','succeeded','failed','uncertain')), 
	CONSTRAINT ck_social_target_kind CHECK (target_kind IN ('person','space')), 
	FOREIGN KEY(presence_id) REFERENCES account_assignments (id) ON DELETE RESTRICT, 
	FOREIGN KEY(event_id) REFERENCES chat_events (id) ON DELETE SET NULL ON UPDATE RESTRICT
);
CREATE TABLE "runtime_config_overrides" (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	config_key VARCHAR(128) NOT NULL, 
	scope_type VARCHAR(16) NOT NULL, 
	value_json TEXT NOT NULL, 
	value_type VARCHAR(16) NOT NULL, 
	apply_mode VARCHAR(32) NOT NULL, 
	version INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	updated_by VARCHAR(64) NOT NULL, 
	canonical_person_id VARCHAR(36), 
	canonical_space_id VARCHAR(36), 
	CONSTRAINT ck_runtime_config_overrides_scope_type CHECK (scope_type IN ('global', 'group', 'user')), 
	CONSTRAINT ck_runtime_config_overrides_scope_owner CHECK ((scope_type = 'global' AND canonical_person_id IS NULL AND canonical_space_id IS NULL) OR (scope_type = 'user' AND canonical_person_id IS NOT NULL AND canonical_space_id IS NULL) OR (scope_type = 'group' AND canonical_person_id IS NULL AND canonical_space_id IS NOT NULL)), 
	CONSTRAINT ck_runtime_config_overrides_value_type CHECK (value_type IN ('string', 'integer', 'number', 'boolean', 'enum')), 
	CONSTRAINT ck_runtime_config_overrides_apply_mode CHECK (apply_mode IN ('hot', 'future_only', 'restart_required')), 
	CONSTRAINT ck_runtime_config_overrides_version CHECK (version >= 1), 
	FOREIGN KEY(canonical_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT
);
CREATE TABLE "plugin_config_values" (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	plugin_id VARCHAR(128) NOT NULL, 
	scope_type VARCHAR(16) NOT NULL, 
	"key" VARCHAR(128) NOT NULL, 
	value_json TEXT NOT NULL, 
	version INTEGER NOT NULL, 
	updated_at DATETIME NOT NULL, 
	canonical_person_id VARCHAR(36), 
	canonical_space_id VARCHAR(36), 
	CONSTRAINT ck_plugin_config_values_scope_type CHECK (scope_type IN ('global', 'group', 'user')), 
	CONSTRAINT ck_plugin_config_values_scope_owner CHECK ((scope_type = 'global' AND canonical_person_id IS NULL AND canonical_space_id IS NULL) OR (scope_type = 'user' AND canonical_person_id IS NOT NULL AND canonical_space_id IS NULL) OR (scope_type = 'group' AND canonical_person_id IS NULL AND canonical_space_id IS NOT NULL)), 
	CONSTRAINT ck_plugin_config_values_version CHECK (version >= 1), 
	FOREIGN KEY(plugin_id) REFERENCES plugin_installations (plugin_id) ON DELETE CASCADE, 
	FOREIGN KEY(canonical_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT
);
CREATE TABLE "memberships" (
            first_seen_at DATETIME NOT NULL,
            last_seen_at DATETIME NOT NULL,
            canonical_person_id VARCHAR(36) NOT NULL,
            canonical_space_id VARCHAR(36) NOT NULL,
            PRIMARY KEY (canonical_person_id, canonical_space_id),
            FOREIGN KEY(canonical_person_id) REFERENCES persons (id)
                ON DELETE RESTRICT ON UPDATE RESTRICT,
            FOREIGN KEY(canonical_space_id) REFERENCES spaces (id)
                ON DELETE RESTRICT ON UPDATE RESTRICT
        );
CREATE TABLE chat_event_artifact_refs (
	event_id INTEGER NOT NULL, 
	artifact_id TEXT NOT NULL, 
	version TEXT NOT NULL, 
	PRIMARY KEY (event_id, artifact_id, version), 
	FOREIGN KEY(event_id) REFERENCES chat_events (id) ON DELETE CASCADE
);
CREATE VIRTUAL TABLE chat_history_fts USING fts5(tokens, content='', contentless_delete=1, detail=none, tokenize='ascii');
CREATE TABLE character_profile (
	id VARCHAR(36) NOT NULL, 
	singleton INTEGER NOT NULL, 
	slug VARCHAR NOT NULL, 
	display_name VARCHAR NOT NULL, 
	bio TEXT NOT NULL, 
	accent_light VARCHAR(7) NOT NULL, 
	accent_dark VARCHAR(7) NOT NULL, 
	avatar_sha256 VARCHAR(64), 
	default_avatar_sha256 VARCHAR(64), 
	avatar_revision INTEGER NOT NULL, 
	revision INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_character_singleton CHECK (singleton = 1), 
	UNIQUE (singleton)
);
CREATE TABLE character_owner_grants (
	person_id VARCHAR(36) NOT NULL, 
	granted_by_principal VARCHAR(36) NOT NULL, 
	granted_at DATETIME NOT NULL, 
	revoked_at DATETIME, 
	PRIMARY KEY (person_id), 
	FOREIGN KEY(person_id) REFERENCES persons (id) ON DELETE CASCADE
);
CREATE TABLE external_agent_instances (
            id VARCHAR(36) NOT NULL,
            device_id VARCHAR(36) NOT NULL,
            local_id TEXT NOT NULL,
            catalog_json TEXT NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (device_id, local_id),
            FOREIGN KEY(device_id) REFERENCES client_devices (id) ON DELETE CASCADE
        );
CREATE TABLE external_agent_sessions (
            id VARCHAR(36) NOT NULL,
            instance_id VARCHAR(36) NOT NULL,
            native_id TEXT NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (instance_id, native_id),
            FOREIGN KEY(instance_id) REFERENCES external_agent_instances (id) ON DELETE CASCADE
        );
CREATE TABLE external_agent_executions (
            id VARCHAR(36) NOT NULL,
            session_id VARCHAR(36) NOT NULL,
            native_id TEXT NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (session_id, native_id),
            FOREIGN KEY(session_id) REFERENCES external_agent_sessions (id) ON DELETE CASCADE
        );
CREATE TABLE external_agent_operations (
            id VARCHAR(256) NOT NULL,
            instance_id VARCHAR(36) NOT NULL,
            session_id VARCHAR(36),
            actor_person_id VARCHAR(36) NOT NULL,
            work_id VARCHAR(36),
            source_json TEXT NOT NULL,
            action VARCHAR(16) NOT NULL,
            payload_hash VARCHAR(64) NOT NULL,
            command_json TEXT NOT NULL,
            run_id VARCHAR(36),
            native_execution_id TEXT,
            result_json TEXT,
            created_at DATETIME NOT NULL,
            dispatched_at DATETIME,
            detached_at DATETIME, issuer_work_id VARCHAR(36), host_call_key VARCHAR(256),
            PRIMARY KEY (id),
            FOREIGN KEY(instance_id) REFERENCES external_agent_instances (id) ON DELETE CASCADE,
            FOREIGN KEY(session_id) REFERENCES external_agent_sessions (id) ON DELETE CASCADE,
            FOREIGN KEY(actor_person_id) REFERENCES persons (id) ON DELETE CASCADE,
            UNIQUE (run_id)
        );
CREATE TABLE external_agent_events (
            id INTEGER NOT NULL,
            device_id VARCHAR(36) NOT NULL,
            event_id TEXT NOT NULL,
            operation_id VARCHAR(256),
            kind VARCHAR(32) NOT NULL,
            payload_json TEXT NOT NULL,
            created_at DATETIME NOT NULL, instance_id VARCHAR(36), native_session_id TEXT,
            PRIMARY KEY (id),
            UNIQUE (device_id, event_id),
            FOREIGN KEY(device_id) REFERENCES client_devices (id) ON DELETE CASCADE,
            FOREIGN KEY(operation_id) REFERENCES external_agent_operations (id) ON DELETE CASCADE
        );
CREATE TABLE "automations" (
 id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
 creator_kind VARCHAR(8) DEFAULT 'person' NOT NULL,
 creator_user_id VARCHAR(64) NOT NULL,
 bot_user_id VARCHAR(64) NOT NULL,
 status VARCHAR(16) NOT NULL,
 created_from_message_id VARCHAR(128) NOT NULL,
 creation_source_key VARCHAR(255),
 next_run_at DATETIME,
 last_run_at DATETIME,
 run_count INTEGER NOT NULL,
 max_runs INTEGER, creation_max_runs INTEGER,
 claimed_by VARCHAR(64), claimed_until DATETIME,
 created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL,
 canonical_creator_person_id VARCHAR(36) REFERENCES persons(id) ON UPDATE RESTRICT ON DELETE RESTRICT,
 canonical_presence_id VARCHAR(36) REFERENCES account_assignments(id) ON UPDATE RESTRICT ON DELETE RESTRICT,
 canonical_conversation_id VARCHAR(36) REFERENCES canonical_conversations(id) ON DELETE RESTRICT,
 source_event_id INTEGER,
 CONSTRAINT ck_automations_status CHECK (status IN ('active','paused','completed','cancelled','failed','blocked')),
 CONSTRAINT ck_automations_run_count CHECK (run_count >= 0),
 CONSTRAINT ck_automations_canonical_owner CHECK (
  (creator_kind='person' AND (canonical_creator_person_id IS NOT NULL OR status IN ('completed','cancelled','failed','blocked')))
  OR (creator_kind='self' AND canonical_creator_person_id IS NULL AND creator_user_id='' AND created_from_message_id=''))
);
CREATE TABLE client_executors (
        id VARCHAR(36) PRIMARY KEY NOT NULL,
        person_id VARCHAR(36) NOT NULL REFERENCES persons(id) ON DELETE CASCADE,
        token_hash VARCHAR(64) NOT NULL UNIQUE,
        label VARCHAR(128) NOT NULL, platform VARCHAR(64) NOT NULL,
        revision INTEGER NOT NULL, paused BOOLEAN NOT NULL,
        created_at DATETIME NOT NULL, last_seen_at DATETIME, revoked_at DATETIME
    );
CREATE TABLE executor_grants (
        executor_id VARCHAR(36) NOT NULL REFERENCES client_executors(id) ON DELETE CASCADE,
        capability VARCHAR NOT NULL, scope_alias VARCHAR NOT NULL,
        scope_digest VARCHAR NOT NULL, revision INTEGER NOT NULL,
        PRIMARY KEY (executor_id, capability, scope_alias)
    );
CREATE TABLE executor_operations (
        op_id VARCHAR(36) PRIMARY KEY NOT NULL,
        executor_id VARCHAR(36) REFERENCES client_executors(id) ON DELETE SET NULL,
        person_id VARCHAR(36) REFERENCES persons(id) ON DELETE SET NULL,
        work_id VARCHAR, tool_call_key VARCHAR NOT NULL UNIQUE,
        capability VARCHAR, params_json TEXT, state VARCHAR NOT NULL,
        level VARCHAR, result_json TEXT, observation_json TEXT,
        receipt_hash VARCHAR(64) NOT NULL, created_at DATETIME,
        dispatched_at DATETIME, acknowledged_at DATETIME, settled_at DATETIME,
        CONSTRAINT ck_executor_operation_state CHECK (state IN (
            'registered','dispatched','acknowledged','awaiting_user','succeeded','failed','unknown'))
    );
CREATE TABLE memory_embeddings (
        id INTEGER NOT NULL PRIMARY KEY,
        fact_id INTEGER NOT NULL REFERENCES memory_facts(id) ON DELETE CASCADE,
        profile_id INTEGER NOT NULL REFERENCES memory_embedding_profiles(id) ON DELETE CASCADE,
        content_hash VARCHAR(64) NOT NULL,
        created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL,
        CONSTRAINT uq_memory_embeddings_fact_profile UNIQUE(fact_id,profile_id),
        CONSTRAINT ck_memory_embeddings_content_hash_length CHECK(length(content_hash)=64)
    );
CREATE TABLE "chat_events" (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	bot_user_id VARCHAR(64) NOT NULL, 
	origin_key VARCHAR, 
	scope_type VARCHAR(16) NOT NULL, 
	group_id VARCHAR(64), 
	private_peer_user_id VARCHAR(64), 
	sender_user_id VARCHAR(64) NOT NULL, 
	sender_nickname VARCHAR(128) DEFAULT ('') NOT NULL, 
	sender_group_card VARCHAR(128) DEFAULT ('') NOT NULL, 
	direction VARCHAR(16) NOT NULL, 
	event_kind VARCHAR(32) DEFAULT 'message' NOT NULL, 
	source_plugin_id VARCHAR(128), 
	external_source VARCHAR(64), 
	external_event_key VARCHAR(255), 
	external_event_type VARCHAR(128), 
	external_resume_wait BOOLEAN DEFAULT '0' NOT NULL, 
	external_payload_json TEXT, 
	external_target_id VARCHAR(64), 
	content TEXT NOT NULL, 
	visual_summary TEXT NOT NULL, 
	audio_transcript TEXT DEFAULT ('') NOT NULL, 
	segments_json TEXT NOT NULL, 
	reply_to_message_id VARCHAR(128), 
	reply_to_event_id INTEGER, 
	origin VARCHAR(32) NOT NULL, 
	automation_id INTEGER, 
	automation_run_id INTEGER, 
	occurred_at DATETIME NOT NULL, 
	observed_at DATETIME NOT NULL, 
	canonical_event_id VARCHAR(36) NOT NULL, 
	canonical_conversation_id VARCHAR(36), 
	author_account_id VARCHAR(36), 
	author_kind VARCHAR(16) NOT NULL, 
	author_person_id VARCHAR(36), 
	author_presence_id VARCHAR(36), 
	ingress_presence_id VARCHAR(36), 
	utterance_fingerprint VARCHAR(64), 
	suppression_status VARCHAR(16) NOT NULL, 
	ingress_provider VARCHAR(32), 
	ingress_gateway_instance_id VARCHAR(128), 
	caused_by_event_id INTEGER, 
	native_message_id VARCHAR, 
	CONSTRAINT ck_chat_events_conversation CHECK (canonical_conversation_id IS NOT NULL OR (author_kind = 'account' AND scope_type = 'private' AND direction = 'inbound')), 
	CONSTRAINT ck_chat_events_duplicate_fingerprint CHECK (suppression_status != 'duplicate' OR utterance_fingerprint IS NOT NULL), 
	CONSTRAINT ck_chat_events_author_kind CHECK (author_kind IN ('person', 'yuki', 'external_bot', 'system', 'account')), 
	CONSTRAINT ck_chat_events_kind_payload CHECK ((event_kind = 'message' AND source_plugin_id IS NULL AND external_source IS NULL AND external_event_key IS NULL AND external_event_type IS NULL AND external_payload_json IS NULL AND external_target_id IS NULL) OR (event_kind = 'external_event' AND source_plugin_id IS NOT NULL AND external_source IS NOT NULL AND external_event_key IS NOT NULL AND external_event_type IS NOT NULL AND external_payload_json IS NOT NULL AND external_target_id IS NOT NULL AND origin = 'plugin_background' AND direction = 'external')), 
	CONSTRAINT ck_chat_events_author CHECK ((author_kind = 'account' AND author_account_id IS NOT NULL AND author_person_id IS NULL AND author_presence_id IS NULL) OR (author_kind = 'person' AND author_person_id IS NOT NULL AND author_presence_id IS NULL AND author_account_id IS NULL) OR (author_kind = 'yuki' AND author_person_id IS NULL AND author_presence_id IS NOT NULL AND author_account_id IS NULL) OR (author_kind IN ('external_bot', 'system') AND author_person_id IS NULL AND author_presence_id IS NULL AND author_account_id IS NULL)), 
	CONSTRAINT ck_chat_events_canonical_event_id CHECK (length(canonical_event_id) = 36 AND canonical_event_id = lower(canonical_event_id) AND canonical_event_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_chat_events_suppression_status CHECK (suppression_status IN ('keeper', 'duplicate')), 
	FOREIGN KEY(reply_to_event_id) REFERENCES chat_events (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(author_presence_id) REFERENCES account_assignments (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(ingress_presence_id) REFERENCES account_assignments (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_conversation_id) REFERENCES canonical_conversations (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(automation_id) REFERENCES automations (id) ON DELETE SET NULL, 
	FOREIGN KEY(automation_run_id) REFERENCES automation_runs (id) ON DELETE SET NULL, 
	FOREIGN KEY(caused_by_event_id) REFERENCES chat_events (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(author_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(author_account_id) REFERENCES accounts (id) ON DELETE RESTRICT
);
CREATE TABLE "canonical_event_receipts" (
	id INTEGER NOT NULL, 
	ingress_account_id VARCHAR(36) NOT NULL, 
	transport_namespace VARCHAR NOT NULL, 
	ingress_presence_id VARCHAR(36) NOT NULL, 
	event_type VARCHAR(64) NOT NULL, 
	ingress_key VARCHAR NOT NULL, 
	canonical_event_id VARCHAR(36) NOT NULL, 
	created_at DATETIME NOT NULL, 
	observed_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_canonical_event_receipts_ingress_presence_id CHECK (length(ingress_presence_id) = 36 AND ingress_presence_id = lower(ingress_presence_id) AND ingress_presence_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT ck_canonical_event_receipts_canonical_event_id CHECK (length(canonical_event_id) = 36 AND canonical_event_id = lower(canonical_event_id) AND canonical_event_id GLOB '[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f]-4[0-9a-f][0-9a-f][0-9a-f]-[89ab][0-9a-f][0-9a-f][0-9a-f]-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]'), 
	CONSTRAINT uq_canonical_event_receipts_transport UNIQUE (ingress_account_id, transport_namespace, event_type, ingress_key), 
	CONSTRAINT fk_canonical_event_receipts_ingress_presence FOREIGN KEY(ingress_presence_id) REFERENCES account_assignments (id) ON DELETE RESTRICT, 
	CONSTRAINT ck_canonical_event_receipts_event_type CHECK (length(event_type) > 0 AND length(event_type) <= 64 AND event_type = trim(event_type)), 
	FOREIGN KEY(ingress_account_id) REFERENCES accounts (id) ON DELETE RESTRICT
);
CREATE TABLE qq_official_messages (
        presence_id VARCHAR(36) NOT NULL
            REFERENCES account_assignments(id) ON DELETE RESTRICT,
        message_id VARCHAR(255) NOT NULL,
        chat_kind VARCHAR(8) NOT NULL,
        chat_id VARCHAR(255) NOT NULL,
        direction VARCHAR(8) NOT NULL,
        ref_idx VARCHAR(255),
        reply_to VARCHAR(255),
        msg_seq INTEGER,
        created_at DATETIME NOT NULL,
        PRIMARY KEY (presence_id, message_id)
    );
CREATE TABLE proactive_turns (
            id VARCHAR(36) NOT NULL PRIMARY KEY,
            source_kind VARCHAR(32) NOT NULL,
            person_id VARCHAR(36) NOT NULL REFERENCES persons (id) ON DELETE RESTRICT,
            conversation_id VARCHAR(36),
            presence_id VARCHAR(36),
            state VARCHAR(16) NOT NULL,
            reason VARCHAR(128),
            attempts INTEGER DEFAULT '0' NOT NULL,
            result_json TEXT,
            created FLOAT NOT NULL,
            started FLOAT,
            updated FLOAT NOT NULL,
            CONSTRAINT ck_proactive_turns_state
                CHECK (state IN ('pending', 'running', 'finished', 'failed', 'unknown'))
        );
CREATE TABLE watchdog_issues (
            person_id VARCHAR(36) NOT NULL REFERENCES persons (id) ON DELETE CASCADE,
            issue_key VARCHAR(256) NOT NULL,
            opened FLOAT NOT NULL,
            facts_json TEXT NOT NULL,
            turn_id VARCHAR(36) REFERENCES proactive_turns (id) ON DELETE SET NULL,
            PRIMARY KEY (person_id, issue_key)
        );
CREATE TABLE "memory_resident_sets" (
	id INTEGER NOT NULL, 
	owner_kind VARCHAR(16) NOT NULL, 
	owner_person_id VARCHAR(36), 
	owner_space_id VARCHAR(36), 
	fact_ids_json TEXT DEFAULT '[]' NOT NULL, 
	source VARCHAR(16) NOT NULL, 
	considered_through_fact_id INTEGER DEFAULT '0' NOT NULL, 
	revision INTEGER DEFAULT '0' NOT NULL, 
	selected_at DATETIME, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, prompt_before_json TEXT, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_memory_resident_sets_owner CHECK ((owner_kind = 'space' AND owner_space_id IS NOT NULL AND owner_person_id IS NULL) OR (owner_kind = 'self' AND owner_person_id IS NULL AND owner_space_id IS NULL)), 
	CONSTRAINT ck_memory_resident_sets_source CHECK (source IN ('dream', 'owner') AND (owner_kind != 'self' OR source = 'owner')), 
	FOREIGN KEY(owner_person_id) REFERENCES persons (id) ON DELETE CASCADE, 
	FOREIGN KEY(owner_space_id) REFERENCES spaces (id) ON DELETE CASCADE
);
CREATE TABLE memory_profiles (
	id INTEGER NOT NULL, 
	person_id VARCHAR(36) NOT NULL, 
	audience VARCHAR(16) NOT NULL, 
	current_version INTEGER DEFAULT '0' NOT NULL, 
	considered_signature VARCHAR(64), 
	attempted_at DATETIME, 
	locked BOOLEAN DEFAULT '0' NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, prompt_before_version INTEGER, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_memory_profiles_person_audience UNIQUE (person_id, audience), 
	CONSTRAINT ck_memory_profiles_audience CHECK (audience IN ('public', 'private')), 
	CONSTRAINT ck_memory_profiles_version CHECK (current_version >= 0), 
	FOREIGN KEY(person_id) REFERENCES persons (id) ON DELETE CASCADE
);
CREATE TABLE memory_profile_versions (
	id INTEGER NOT NULL, 
	profile_id INTEGER NOT NULL, 
	version INTEGER NOT NULL, 
	entries_json TEXT NOT NULL, 
	source VARCHAR(16) NOT NULL, 
	reason TEXT NOT NULL, 
	dream_run_public_id VARCHAR(36), 
	created_at DATETIME NOT NULL, topics_json TEXT, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_memory_profile_versions_version UNIQUE (profile_id, version), 
	CONSTRAINT ck_memory_profile_versions_version CHECK (version >= 1), 
	CONSTRAINT ck_memory_profile_versions_source CHECK (source IN ('dream', 'owner', 'program')), 
	FOREIGN KEY(profile_id) REFERENCES memory_profiles (id) ON DELETE CASCADE
);
CREATE TABLE memory_space_members (
	space_id VARCHAR(36) NOT NULL, 
	position INTEGER NOT NULL, 
	person_id VARCHAR(36) NOT NULL, 
	source VARCHAR(16) NOT NULL, 
	dream_run_public_id VARCHAR(36), 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (space_id, position), 
	CONSTRAINT uq_memory_space_members_person UNIQUE (space_id, person_id), 
	CONSTRAINT ck_memory_space_members_position CHECK (position BETWEEN 1 AND 5), 
	CONSTRAINT ck_memory_space_members_source CHECK (source IN ('dream', 'owner')), 
	FOREIGN KEY(space_id) REFERENCES spaces (id) ON DELETE CASCADE, 
	FOREIGN KEY(person_id) REFERENCES persons (id) ON DELETE CASCADE
);
CREATE TABLE memory_episode_indexes (
	id INTEGER NOT NULL, 
	owner_kind VARCHAR(16) NOT NULL, 
	owner_person_id VARCHAR(36), 
	owner_space_id VARCHAR(36), 
	recent_fact_ids_json TEXT DEFAULT '[]' NOT NULL, 
	memorable_json TEXT DEFAULT '[]' NOT NULL, 
	month_counts_json TEXT DEFAULT '{}' NOT NULL, 
	through_fact_id INTEGER DEFAULT '0' NOT NULL, 
	locked BOOLEAN DEFAULT '0' NOT NULL, 
	revision INTEGER DEFAULT '0' NOT NULL, 
	as_of DATETIME, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, prompt_before_json TEXT, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_memory_episode_indexes_owner CHECK ((owner_kind = 'private' AND owner_person_id IS NOT NULL AND owner_space_id IS NULL) OR (owner_kind = 'space' AND owner_space_id IS NOT NULL AND owner_person_id IS NULL)), 
	FOREIGN KEY(owner_person_id) REFERENCES persons (id) ON DELETE CASCADE, 
	FOREIGN KEY(owner_space_id) REFERENCES spaces (id) ON DELETE CASCADE
);
CREATE TABLE "autonomy_initiative_runs" (
	id VARCHAR(36) NOT NULL, 
	proposal_id TEXT NOT NULL, 
	conversation_id VARCHAR(36) NOT NULL, 
	generation INTEGER NOT NULL, 
	owner VARCHAR(16) NOT NULL, 
	controller_epoch INTEGER NOT NULL, 
	space_id VARCHAR(36), 
	presence_id VARCHAR(36) NOT NULL, 
	target_person_id VARCHAR(36), 
	payload_hash VARCHAR(64) NOT NULL, 
	sources_json TEXT NOT NULL, 
	support_refs_json TEXT NOT NULL, 
	state VARCHAR(16) NOT NULL, 
	feedback_sequence INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	trigger_kind VARCHAR(16) DEFAULT 'source' NOT NULL, 
	thread_key TEXT, 
	PRIMARY KEY (id), 
	FOREIGN KEY(conversation_id) REFERENCES canonical_conversations (id) ON DELETE RESTRICT, 
	CONSTRAINT uq_autonomy_proposal_run UNIQUE (conversation_id, generation, owner, controller_epoch, proposal_id), 
	CHECK (generation >= 1 AND controller_epoch >= 0 AND feedback_sequence >= 0), 
	CHECK (owner IN ('legacy', 'semantic', 'timer')), 
	CHECK (state IN ('accepted', 'running', 'completed', 'no_reply', 'interrupted', 'failed')), 
	FOREIGN KEY(space_id) REFERENCES spaces (id) ON DELETE RESTRICT, 
	FOREIGN KEY(presence_id) REFERENCES account_assignments (id) ON DELETE RESTRICT, 
	FOREIGN KEY(target_person_id) REFERENCES persons (id) ON DELETE RESTRICT
);
CREATE TABLE "memory_tool_receipts" (
	id INTEGER NOT NULL, 
	conversation_key_hash VARCHAR(64) NOT NULL, 
	trigger_event_id INTEGER, 
	bot_user_id VARCHAR(64) NOT NULL, 
	canonical_person_id VARCHAR(36), 
	canonical_space_id VARCHAR(36), 
	provider_id VARCHAR(128) NOT NULL, 
	tool_name VARCHAR(255) NOT NULL, 
	success BOOLEAN NOT NULL, 
	result_excerpt TEXT NOT NULL, 
	result_characters INTEGER NOT NULL, 
	error_category VARCHAR(128), 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	initiative_run_id VARCHAR(36), 
	tool_call_id VARCHAR(255), 
	execution_id VARCHAR(255), 
	source_call_key VARCHAR(64), 
	source_event_ids_json TEXT DEFAULT '[]' NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT fk_tool_receipt_initiative FOREIGN KEY(initiative_run_id) REFERENCES autonomy_initiative_runs (id) ON DELETE RESTRICT, 
	CONSTRAINT ck_memory_tool_receipts_initiative_call CHECK (initiative_run_id IS NULL OR (tool_call_id IS NOT NULL AND execution_id IS NOT NULL AND source_call_key IS NOT NULL)), 
	CONSTRAINT ck_memory_tool_receipts_size CHECK (result_characters >= 0), 
	CONSTRAINT ck_memory_tool_receipts_owner CHECK ((canonical_person_id IS NOT NULL AND canonical_space_id IS NULL) OR (canonical_person_id IS NULL AND canonical_space_id IS NOT NULL)), 
	FOREIGN KEY(trigger_event_id) REFERENCES chat_events (id) ON DELETE CASCADE, 
	FOREIGN KEY(canonical_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT, 
	FOREIGN KEY(canonical_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT
);
CREATE TABLE external_agent_releases (
	id VARCHAR(256) NOT NULL, 
	work_id VARCHAR(36) NOT NULL, 
	issuer_work_id VARCHAR(36), 
	host_call_key VARCHAR(256) NOT NULL, 
	revision INTEGER NOT NULL, 
	targets_json TEXT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(work_id) REFERENCES runtime_work (id) ON DELETE CASCADE
);
CREATE TABLE runtime_prompt_cancellations (
	event_id INTEGER NOT NULL, 
	affected_json TEXT NOT NULL, 
	withdrawn BOOLEAN NOT NULL, 
	PRIMARY KEY (event_id), 
	FOREIGN KEY(event_id) REFERENCES chat_events (id) ON DELETE CASCADE
);
CREATE TABLE runtime_work_moves (
	id VARCHAR(36) NOT NULL, 
	work_id VARCHAR(36) NOT NULL, 
	conversation_id VARCHAR(36) NOT NULL, 
	generation INTEGER NOT NULL, 
	after_event_id INTEGER NOT NULL, 
	actor_person_id VARCHAR(36) NOT NULL, 
	previous_id VARCHAR(36), 
	command_key VARCHAR(256) NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(work_id) REFERENCES runtime_work (id) ON DELETE CASCADE, 
	FOREIGN KEY(conversation_id) REFERENCES canonical_conversations (id) ON DELETE CASCADE, 
	UNIQUE (command_key)
);
CREATE TABLE "external_agent_grants" (
	id VARCHAR(36) NOT NULL, 
	instance_id VARCHAR(36) NOT NULL, 
	owner_person_id VARCHAR(36) NOT NULL, 
	grantee_person_id VARCHAR(36) NOT NULL, 
	label TEXT NOT NULL, 
	request_id VARCHAR(256) NOT NULL, 
	created_at DATETIME NOT NULL, 
	revoked_at DATETIME, 
	revoke_request_id VARCHAR(256), 
	PRIMARY KEY (id), 
	FOREIGN KEY(instance_id) REFERENCES external_agent_instances (id) ON DELETE CASCADE, 
	FOREIGN KEY(owner_person_id) REFERENCES persons (id) ON DELETE CASCADE, 
	UNIQUE (request_id), 
	FOREIGN KEY(grantee_person_id) REFERENCES persons (id) ON DELETE CASCADE
);
CREATE TABLE memory_prompt_members (
	space_id VARCHAR(36) NOT NULL, 
	person_ids_json TEXT NOT NULL, 
	PRIMARY KEY (space_id), 
	FOREIGN KEY(space_id) REFERENCES spaces (id) ON DELETE CASCADE
);
CREATE TABLE memory_distill_pending (fact_id INTEGER NOT NULL, PRIMARY KEY (fact_id), FOREIGN KEY(fact_id) REFERENCES memory_facts (id) ON DELETE CASCADE);
CREATE TABLE client_device_grants (
	id VARCHAR(36) NOT NULL, 
	device_id VARCHAR(36) NOT NULL, 
	owner_person_id VARCHAR(36) NOT NULL, 
	grantee_person_id VARCHAR(36) NOT NULL, 
	access VARCHAR(32) NOT NULL, 
	label TEXT NOT NULL, 
	request_id VARCHAR(256) NOT NULL, 
	created_at DATETIME NOT NULL, 
	revoked_at DATETIME, 
	revoke_request_id VARCHAR(256), 
	PRIMARY KEY (id), 
	FOREIGN KEY(device_id) REFERENCES client_devices (id) ON DELETE CASCADE, 
	FOREIGN KEY(owner_person_id) REFERENCES persons (id) ON DELETE CASCADE, 
	FOREIGN KEY(grantee_person_id) REFERENCES persons (id) ON DELETE CASCADE, 
	UNIQUE (request_id)
);
CREATE TABLE skills (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	name VARCHAR(64) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	common BOOLEAN NOT NULL, 
	pinned BOOLEAN NOT NULL, 
	version INTEGER NOT NULL, 
	teacher_person_id VARCHAR(36), 
	source_url TEXT, 
	last_used_at DATETIME, 
	use_count INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	CONSTRAINT ck_skills_status CHECK (status IN ('active','retired')), 
	CONSTRAINT ck_skills_owner CHECK (common OR teacher_person_id IS NOT NULL), 
	UNIQUE (name), 
	FOREIGN KEY(teacher_person_id) REFERENCES persons (id) ON DELETE SET NULL
);
CREATE TABLE skill_versions (
	id INTEGER NOT NULL, 
	skill_id INTEGER NOT NULL, 
	version INTEGER NOT NULL, 
	purpose TEXT NOT NULL, 
	body TEXT NOT NULL, 
	author_person_id VARCHAR(36), 
	source_event_id INTEGER, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_skill_versions_number UNIQUE (skill_id, version), 
	FOREIGN KEY(skill_id) REFERENCES skills (id) ON DELETE CASCADE, 
	FOREIGN KEY(author_person_id) REFERENCES persons (id) ON DELETE SET NULL, 
	FOREIGN KEY(source_event_id) REFERENCES chat_events (id) ON DELETE SET NULL
);
CREATE TABLE skill_installs (
	digest VARCHAR(64) NOT NULL, 
	person_id VARCHAR(36) NOT NULL, 
	source_url TEXT NOT NULL, 
	name VARCHAR(64) NOT NULL, 
	purpose TEXT NOT NULL, 
	body TEXT NOT NULL, 
	PRIMARY KEY (digest), 
	FOREIGN KEY(person_id) REFERENCES persons (id) ON DELETE CASCADE
);
CREATE TABLE skill_directories (
	id INTEGER NOT NULL, 
	person_id VARCHAR(36), 
	entries_json TEXT NOT NULL, 
	published_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (person_id), 
	FOREIGN KEY(person_id) REFERENCES persons (id) ON DELETE CASCADE
);
CREATE TABLE autonomy_bindings (
	conversation_id VARCHAR(36) NOT NULL, 
	generation INTEGER NOT NULL, 
	master_enabled BOOLEAN NOT NULL, 
	external_enabled BOOLEAN NOT NULL, 
	effective_owner VARCHAR(16) NOT NULL, 
	controller_epoch INTEGER NOT NULL, 
	revision INTEGER NOT NULL, 
	fallback_reason VARCHAR(128), 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (conversation_id, generation), 
	FOREIGN KEY(conversation_id) REFERENCES canonical_conversations (id) ON DELETE RESTRICT, 
	CHECK (generation >= 1 AND controller_epoch >= 0 AND revision >= 1), 
	CHECK (effective_owner = 'off' OR (effective_owner = 'semantic' AND master_enabled = 1 AND external_enabled = 1))
);
CREATE TABLE client_update_offers (
	token VARCHAR(36) NOT NULL, 
	device_id VARCHAR(36) NOT NULL, 
	target JSON NOT NULL, 
	PRIMARY KEY (token), 
	FOREIGN KEY(device_id) REFERENCES client_devices (id) ON DELETE CASCADE
);
CREATE TABLE client_update_operations (
	id INTEGER NOT NULL, 
	operation_id VARCHAR(36) NOT NULL, 
	person_id VARCHAR(36) NOT NULL, 
	device_id VARCHAR(36), 
	token TEXT NOT NULL, 
	target JSON NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	detail TEXT NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (operation_id), 
	FOREIGN KEY(person_id) REFERENCES persons (id) ON DELETE CASCADE
);
CREATE TABLE client_update_selections (
	id INTEGER NOT NULL, 
	request_id TEXT NOT NULL, 
	person_id VARCHAR(36) NOT NULL, 
	trigger_event_id INTEGER, 
	operation_id VARCHAR(36) NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_client_update_selection UNIQUE (person_id, request_id, operation_id), 
	FOREIGN KEY(person_id) REFERENCES persons (id) ON DELETE CASCADE, 
	FOREIGN KEY(operation_id) REFERENCES client_update_operations (operation_id) ON DELETE CASCADE
);
CREATE INDEX ix_memory_claim_candidates_status_expiry ON memory_claim_candidates (status, expires_at);
CREATE INDEX ix_memory_claim_candidates_target ON memory_claim_candidates (target_fingerprint, status);
CREATE INDEX ix_admin_operation_events_actor_created ON admin_operation_events (actor_user_id, created_at);
CREATE INDEX ix_admin_operation_events_capability_created ON admin_operation_events (capability, created_at);
CREATE INDEX ix_admin_operation_events_target_created ON admin_operation_events (target_type, target_id, created_at);
CREATE INDEX ix_tool_artifacts_expires ON tool_artifacts (expires_at);
CREATE INDEX ix_conversation_legacy_aliases_conversation_id ON conversation_legacy_aliases (conversation_id);
CREATE UNIQUE INDEX uq_conversation_legacy_aliases_primary ON conversation_legacy_aliases (conversation_id) WHERE is_primary = 1;
CREATE INDEX ix_memory_dream_runs_status_created ON memory_dream_runs (status, created_at);
CREATE INDEX ix_evidence_compaction_runs_status_created ON memory_evidence_compaction_runs (status, created_at);
CREATE INDEX ix_plugin_installations_status_enabled ON plugin_installations (status, enabled);
CREATE INDEX ix_plugin_installations_updated ON plugin_installations (updated_at);
CREATE INDEX ix_plugin_audit_events_actor_created ON plugin_audit_events (actor_user_id, created_at);
CREATE INDEX ix_plugin_audit_events_plugin_created ON plugin_audit_events (plugin_id, created_at);
CREATE INDEX ix_person_aliases_canonical_person_id ON person_aliases (canonical_person_id);
CREATE INDEX ix_person_aliases_canonical_space_id ON person_aliases (canonical_space_id);
CREATE INDEX ix_person_aliases_person_last_seen ON person_aliases (canonical_person_id, last_seen_at);
CREATE UNIQUE INDEX uq_person_alias_scope ON person_aliases (canonical_person_id, COALESCE(canonical_space_id, ''), alias);
CREATE INDEX ix_memory_facts_canonical_subject_person_id ON memory_facts (canonical_subject_person_id);
CREATE INDEX ix_memory_facts_canonical_subject_space_id ON memory_facts (canonical_subject_space_id);
CREATE INDEX ix_memory_facts_canonical_visibility_person_id ON memory_facts (canonical_visibility_person_id);
CREATE INDEX ix_memory_facts_canonical_visibility_space_id ON memory_facts (canonical_visibility_space_id);
CREATE INDEX ix_memory_facts_scope_status_updated ON memory_facts (scope_type, canonical_subject_person_id, canonical_subject_space_id, status, updated_at);
CREATE INDEX ix_memory_self_reflection_state_pending ON memory_self_reflection_states (pending_since, last_event_id);
CREATE INDEX ix_memory_self_reflection_states_canonical_person_id ON memory_self_reflection_states (canonical_person_id);
CREATE INDEX ix_memory_self_reflection_states_canonical_space_id ON memory_self_reflection_states (canonical_space_id);
CREATE UNIQUE INDEX uq_memory_self_reflection_states_canonical_person ON memory_self_reflection_states (canonical_person_id) WHERE canonical_person_id IS NOT NULL AND canonical_space_id IS NULL;
CREATE UNIQUE INDEX uq_memory_self_reflection_states_canonical_space ON memory_self_reflection_states (canonical_space_id) WHERE canonical_space_id IS NOT NULL AND canonical_person_id IS NULL;
CREATE INDEX ix_memory_self_reflection_runs_canonical_person_id ON memory_self_reflection_runs (canonical_person_id);
CREATE INDEX ix_memory_self_reflection_runs_canonical_space_id ON memory_self_reflection_runs (canonical_space_id);
CREATE INDEX ix_memory_self_reflection_runs_slot ON memory_self_reflection_runs (scheduled_slot, status);
CREATE UNIQUE INDEX uq_memory_self_reflection_runs_canonical_person_slot ON memory_self_reflection_runs (canonical_person_id, scheduled_slot) WHERE canonical_person_id IS NOT NULL AND canonical_space_id IS NULL;
CREATE UNIQUE INDEX uq_memory_self_reflection_runs_canonical_space_slot ON memory_self_reflection_runs (canonical_space_id, scheduled_slot) WHERE canonical_space_id IS NOT NULL AND canonical_person_id IS NULL;
CREATE INDEX ix_web_search_runs_canonical_conversation_id ON web_search_runs (canonical_conversation_id);
CREATE INDEX ix_web_search_runs_conversation_created ON web_search_runs (conversation_key, created_at);
CREATE INDEX ix_web_search_runs_conversation_trigger ON web_search_runs (conversation_key, trigger_message_id);
CREATE INDEX ix_space_bindings_space_id ON space_bindings (space_id);
CREATE INDEX ix_memory_dream_clusters_canonical_subject_person_id ON memory_dream_clusters (canonical_subject_person_id);
CREATE INDEX ix_memory_dream_clusters_canonical_subject_space_id ON memory_dream_clusters (canonical_subject_space_id);
CREATE INDEX ix_memory_dream_clusters_canonical_visibility_person_id ON memory_dream_clusters (canonical_visibility_person_id);
CREATE INDEX ix_memory_dream_clusters_canonical_visibility_space_id ON memory_dream_clusters (canonical_visibility_space_id);
CREATE INDEX ix_memory_dream_clusters_run_status ON memory_dream_clusters (run_id, status, id);
CREATE INDEX ix_model_invocations_canonical_conversation_id ON model_invocations (canonical_conversation_id);
CREATE INDEX ix_model_invocations_profile_created ON model_invocations (profile_id, created_at);
CREATE INDEX ix_model_invocations_runtime_turn ON model_invocations (runtime_turn_id);
CREATE INDEX ix_model_invocations_task_created ON model_invocations (task, created_at);
CREATE INDEX ix_plugin_state_canonical_person_id ON plugin_state (canonical_person_id);
CREATE INDEX ix_plugin_state_expires ON plugin_state (expires_at);
CREATE INDEX ix_plugin_state_plugin_namespace ON plugin_state (plugin_id, namespace);
CREATE INDEX ix_plugin_agent_sessions_canonical_owner_person_id ON plugin_agent_sessions (canonical_owner_person_id);
CREATE INDEX ix_plugin_agent_sessions_canonical_space_id ON plugin_agent_sessions (canonical_space_id);
CREATE INDEX ix_plugin_agent_sessions_expires ON plugin_agent_sessions (expires_at);
CREATE INDEX ix_plugin_agent_sessions_plugin_scope ON plugin_agent_sessions (plugin_id, scope_type);
CREATE INDEX ix_plugin_media_artifacts_plugin_expires ON plugin_media_artifacts (plugin_id, expires_at);
CREATE INDEX ix_plugin_media_artifacts_sha ON plugin_media_artifacts (plugin_id, sha256);
CREATE INDEX ix_self_reflection_results_fact ON memory_self_reflection_results (fact_id, run_id);
CREATE INDEX ix_memory_embedding_jobs_profile_status ON memory_embedding_jobs (profile_id, status);
CREATE INDEX ix_memory_embedding_jobs_status_next ON memory_embedding_jobs (status, next_attempt_at);
CREATE INDEX ix_web_search_sources_run_ordinal ON web_search_sources (run_id, ordinal);
CREATE INDEX ix_memory_dream_operations_cluster ON memory_dream_operations (cluster_id, action_index);
CREATE INDEX ix_memory_dream_operations_output ON memory_dream_operations (output_fact_id);
CREATE INDEX ix_memory_dream_previews_cluster_status ON memory_dream_cluster_previews (cluster_id, status, id);
CREATE INDEX ix_plugin_agent_messages_canonical_sender_person_id ON plugin_agent_messages (canonical_sender_person_id);
CREATE INDEX ix_plugin_agent_messages_sender ON plugin_agent_messages (sender_user_id);
CREATE INDEX ix_plugin_agent_messages_session_created ON plugin_agent_messages (session_id, created_at);
CREATE INDEX ix_automation_step_runs_run_step ON automation_step_runs (run_id, step_id);
CREATE INDEX ix_memory_dream_operation_sources_fact ON memory_dream_operation_sources (fact_id, operation_id);
CREATE INDEX ix_memory_dream_results_fact ON memory_dream_operation_results (fact_id, operation_id);
CREATE INDEX ix_evidence_compaction_items_run_status ON memory_evidence_compaction_items (run_id, status, id);
CREATE INDEX ix_media_analyses_content_hash ON media_analyses (content_hash);
CREATE INDEX ix_media_analyses_source_event_segment ON media_analyses (source_event_id, segment_index);
CREATE INDEX ix_memory_fact_relations_source ON memory_fact_relations (source_fact_id);
CREATE INDEX ix_memory_fact_relations_target ON memory_fact_relations (target_fact_id);
CREATE INDEX ix_memory_fact_state_events_fact_created ON memory_fact_state_events (fact_id, created_at);
CREATE INDEX ix_memory_claim_candidate_evidence_event ON memory_claim_candidate_evidence (event_id);
CREATE INDEX ix_memory_evidence_event ON memory_evidence (event_id);
CREATE INDEX ix_memory_evidence_fact ON memory_evidence (fact_id);
CREATE INDEX ix_prompt_projections_conversation_id ON prompt_projections (conversation_id);
CREATE INDEX ix_runtime_work_scope_state ON runtime_work (conversation_id, state, updated);
CREATE INDEX ix_runtime_work_inputs_pending ON runtime_work_inputs (conversation_id, state, id);
CREATE INDEX ix_web_search_runs_trigger_event_id ON web_search_runs (trigger_event_id);
CREATE INDEX ix_work_recovery_ready ON runtime_work_recovery (not_before, work_id);
CREATE INDEX ix_delivery_work_state ON runtime_delivery_intents (work_id, state);
CREATE INDEX ix_runtime_media_refs_sha ON runtime_work_media_refs(sha256);
CREATE INDEX ix_memory_self_reflection_requests_local_date ON memory_self_reflection_requests (local_date);
CREATE INDEX ix_memory_self_reflection_requests_run_id ON memory_self_reflection_requests (run_id);
CREATE INDEX ix_memory_self_reflection_runs_cycle_id ON memory_self_reflection_runs (cycle_id);
CREATE UNIQUE INDEX uq_runtime_work_wait_active ON runtime_work_waits (work_id) WHERE status = 'active';
CREATE INDEX ix_runtime_work_wait_scope ON runtime_work_waits (conversation_id, generation, status);
CREATE INDEX ix_runtime_work_wait_deadline ON runtime_work_waits (status, deadline);
CREATE INDEX ix_conversation_media_scope_event ON conversation_media_items (conversation_id, source_event_id);
CREATE INDEX ix_conversation_media_expiry ON conversation_media_items (expires_at);
CREATE INDEX ix_admin_operation_events_control_request_id ON admin_operation_events (control_request_id);
CREATE INDEX ix_execution_trace_conversation_id ON execution_trace_entries (conversation_id, id);
CREATE INDEX ix_execution_trace_turn_id ON execution_trace_entries (turn_id, id);
CREATE INDEX ix_execution_trace_expires ON execution_trace_entries (expires_at, id);
CREATE INDEX ix_execution_trace_work_id ON execution_trace_entries (work_id, id);
CREATE INDEX ix_execution_trace_delivered_event ON execution_trace_entries (delivered_event_id, id);
CREATE INDEX ix_work_inputs_work_id ON runtime_work_inputs (work_id, id);
CREATE INDEX ix_work_effects_work_updated ON runtime_work_effects (work_id, updated, effect_key);
CREATE INDEX ix_work_waits_work_created ON runtime_work_waits (work_id, created, id);
CREATE INDEX ix_execution_trace_source_event ON execution_trace_entries (source_event_id, id) WHERE source_event_id IS NOT NULL;
CREATE INDEX ix_model_invocations_created ON model_invocations (created_at);
CREATE INDEX ix_memory_evidence_tool_receipt ON memory_evidence (tool_receipt_id) WHERE tool_receipt_id IS NOT NULL;
CREATE INDEX ix_media_analyses_expires_at ON media_analyses (expires_at);
CREATE INDEX ix_web_search_runs_created_at ON web_search_runs (created_at);
CREATE INDEX ix_runtime_work_state_updated ON runtime_work (state, updated);
CREATE INDEX ix_runtime_work_query_updated ON runtime_work (updated DESC, id DESC);
CREATE INDEX ix_runtime_work_query_state_updated ON runtime_work (state, updated DESC, id DESC);
CREATE INDEX ix_runtime_effects_work_key ON runtime_work_effects (work_id, effect_key);
CREATE INDEX ix_runtime_effects_work_state ON runtime_work_effects (work_id, state, effect_key);
CREATE INDEX ix_runtime_effects_work_updated ON runtime_work_effects (work_id, updated DESC, effect_key DESC);
CREATE INDEX ix_runtime_effects_work_pending ON runtime_work_effects (work_id, json_extract(receipt_json, '$.outcome.pending'), effect_key);
CREATE INDEX ix_runtime_effects_work_uncertain ON runtime_work_effects (work_id, json_extract(receipt_json, '$.outcome.uncertain'), effect_key);
CREATE INDEX ix_runtime_effects_work_run_id ON runtime_work_effects (work_id, json_extract(receipt_json, '$.outcome.run_id'), effect_key);
CREATE INDEX ix_tool_artifacts_work_id ON tool_artifacts (work_id);
CREATE INDEX ix_protocol_objects_gc ON runtime_protocol_objects (deleting, prepared_at);
CREATE INDEX ix_protocol_refs_digest ON runtime_protocol_refs (sha256);
CREATE INDEX ix_tool_artifact_refs_handle ON tool_artifact_refs (handle_id);
CREATE INDEX ix_context_observation_scope ON model_context_observations (conversation_id, generation, actor_id, read_scope, created_at, id);
CREATE INDEX ix_memory_dream_clusters_status_id ON memory_dream_clusters (status, id);
CREATE INDEX ix_protocol_objects_gc_cursor ON runtime_protocol_objects (deleting, prepared_at, sha256);
CREATE INDEX ix_evidence_compaction_items_fact_before_status ON memory_evidence_compaction_items (fact_id, evidence_before, status);
CREATE INDEX ix_runtime_work_inputs_abandoned ON runtime_work_inputs (id) WHERE state = 'pending' AND ready IS 0;
CREATE INDEX ix_runtime_work_query_scope_updated ON runtime_work (conversation_id, generation, json_extract(source_json, '$.actor_person_id'), json_extract(source_json, '$.origin'), json_extract(source_json, '$.plugin_id'), json_extract(source_json, '$.delegation_id'), json_extract(source_json, '$.execution_boundary'), json_extract(source_json, '$.principal_kind'), json_extract(source_json, '$.initiative_run_id'), updated DESC, id DESC);
CREATE INDEX ix_automation_runs_automation_created ON automation_runs (automation_id, created_at);
CREATE INDEX ix_runtime_work_parent ON runtime_work(parent_work_id);
CREATE INDEX ix_automation_runs_running ON automation_runs (automation_id, scheduled_for, id) WHERE status = 'running';
CREATE INDEX ix_runtime_work_wait_scan ON runtime_work_waits (status, created, id);
CREATE INDEX ix_person_aliases_nickname_current ON person_aliases (canonical_person_id, last_seen_at, id) WHERE alias_type = 'nickname' AND canonical_space_id IS NULL;
CREATE INDEX ix_sandbox_task_runs_waiting_run ON sandbox_task_runs(run_id) WHERE status='waiting' AND run_id IS NOT NULL;
CREATE INDEX ix_client_devices_person ON client_devices (person_id);
CREATE INDEX ix_client_link_codes_expiry ON client_link_codes (expires_at);
CREATE INDEX ix_memory_mutation_receipts_target_created ON memory_mutation_receipts (target_fingerprint, created_at);
CREATE INDEX ix_memory_mutation_receipts_event_created ON memory_mutation_receipts (trigger_event_id, created_at);
CREATE INDEX ix_memory_mutation_receipts_old_fact ON memory_mutation_receipts (old_fact_id);
CREATE INDEX ix_memory_mutation_receipts_new_fact ON memory_mutation_receipts (new_fact_id);
CREATE INDEX ix_persons_merged_into_person_id ON persons (merged_into_person_id);
CREATE INDEX ix_control_command_receipts_principal_created ON control_command_receipts (principal_id, created_at);
CREATE UNIQUE INDEX uq_control_command_receipts_principal_request ON control_command_receipts (principal_id, request_id) WHERE request_person_id IS NULL AND request_conversation_id IS NULL;
CREATE UNIQUE INDEX uq_control_command_receipts_person_request ON control_command_receipts (request_person_id, request_id) WHERE request_person_id IS NOT NULL AND request_conversation_id IS NULL;
CREATE UNIQUE INDEX uq_control_command_receipts_conversation_request ON control_command_receipts (request_conversation_id, request_id) WHERE request_conversation_id IS NOT NULL;
CREATE UNIQUE INDEX uq_control_command_receipts_source_event ON control_command_receipts (source_event_id) WHERE source_event_id IS NOT NULL;
CREATE INDEX ix_social_emoji_pending ON social_emoji_intents (closed, created_at, id);
CREATE INDEX ix_conversations_person ON canonical_conversations (person_id) WHERE person_id IS NOT NULL;
CREATE UNIQUE INDEX uq_canonical_conversations_binding ON canonical_conversations (identity_binding_id, entry_presence_id, coalesce(thread_id, '')) WHERE kind = 'private';
CREATE UNIQUE INDEX uq_canonical_conversations_legacy_space ON canonical_conversations (space_id) WHERE kind = 'space' AND space_binding_id IS NULL;
CREATE UNIQUE INDEX uq_canonical_conversations_space ON canonical_conversations (space_binding_id, coalesce(thread_id, '')) WHERE kind = 'space' AND space_binding_id IS NOT NULL;
CREATE INDEX ix_account_assignments_history ON account_assignments (account_id, started_at, id);
CREATE INDEX ix_account_assignments_person ON account_assignments (person_id, id);
CREATE UNIQUE INDEX uq_account_assignments_current ON account_assignments (account_id) WHERE status <> 'ended';
CREATE INDEX ix_account_space_profiles_space ON account_space_profiles (space_binding_id, account_id);
CREATE INDEX ix_account_names_scope_account ON account_name_observations (space_binding_id, account_id, assignment_id);
CREATE UNIQUE INDEX uq_account_names_observation ON account_name_observations (account_id, coalesce(assignment_id, ''), coalesce(space_binding_id, ''), name);
CREATE INDEX ix_plugin_background_target_enabled ON plugin_background_target_grants (plugin_id, enabled);
CREATE INDEX ix_plugin_background_target_grants_canonical_created_by_person_id ON plugin_background_target_grants (canonical_created_by_person_id);
CREATE INDEX ix_plugin_background_target_grants_canonical_presence_id ON plugin_background_target_grants (canonical_presence_id);
CREATE INDEX ix_plugin_background_target_grants_canonical_target_person_id ON plugin_background_target_grants (canonical_target_person_id);
CREATE INDEX ix_plugin_background_target_grants_canonical_target_space_id ON plugin_background_target_grants (canonical_target_space_id);
CREATE UNIQUE INDEX uq_plugin_background_target_conversation ON plugin_background_target_grants (plugin_id, canonical_conversation_id) WHERE canonical_conversation_id IS NOT NULL;
CREATE UNIQUE INDEX uq_plugin_background_target_person ON plugin_background_target_grants (plugin_id, canonical_target_person_id) WHERE target_type = 'private' AND canonical_conversation_id IS NULL;
CREATE UNIQUE INDEX uq_plugin_background_target_space ON plugin_background_target_grants (plugin_id, canonical_target_space_id) WHERE target_type = 'group' AND canonical_conversation_id IS NULL;
CREATE INDEX ix_plugin_notification_outbox_canonical_conversation_id ON plugin_notification_outbox (canonical_conversation_id);
CREATE INDEX ix_plugin_notification_outbox_canonical_presence_id ON plugin_notification_outbox (canonical_presence_id);
CREATE INDEX ix_plugin_notification_outbox_canonical_target_person_id ON plugin_notification_outbox (canonical_target_person_id);
CREATE INDEX ix_plugin_notification_outbox_canonical_target_space_id ON plugin_notification_outbox (canonical_target_space_id);
CREATE INDEX ix_plugin_notification_outbox_due ON plugin_notification_outbox (status, next_attempt_at);
CREATE INDEX ix_plugin_notification_outbox_plugin ON plugin_notification_outbox (plugin_id, status);
CREATE INDEX ix_plugin_notification_outbox_source ON plugin_notification_outbox (source_event_id);
CREATE INDEX ix_plugin_background_turn_due ON plugin_background_turn_jobs (status, next_attempt_at);
CREATE INDEX ix_plugin_background_turn_jobs_canonical_conversation_id ON plugin_background_turn_jobs (canonical_conversation_id);
CREATE INDEX ix_plugin_background_turn_jobs_canonical_presence_id ON plugin_background_turn_jobs (canonical_presence_id);
CREATE INDEX ix_plugin_background_turn_jobs_canonical_target_person_id ON plugin_background_turn_jobs (canonical_target_person_id);
CREATE INDEX ix_plugin_background_turn_jobs_canonical_target_space_id ON plugin_background_turn_jobs (canonical_target_space_id);
CREATE INDEX ix_plugin_background_turn_plugin ON plugin_background_turn_jobs (plugin_id, status);
CREATE UNIQUE INDEX ux_plugin_background_turn_work ON plugin_background_turn_jobs (work_id);
CREATE INDEX ix_social_operation_event_id ON social_operation_receipts (event_id);
CREATE INDEX ix_social_operation_scope_updated ON social_operation_receipts (source_conversation_id, updated_at);
CREATE INDEX ix_social_operation_target_time ON social_operation_receipts (target_id, created_at);
CREATE INDEX ix_runtime_config_overrides_canonical_person_id ON runtime_config_overrides (canonical_person_id);
CREATE INDEX ix_runtime_config_overrides_canonical_space_id ON runtime_config_overrides (canonical_space_id);
CREATE INDEX ix_runtime_config_overrides_scope_key ON runtime_config_overrides (scope_type, config_key);
CREATE UNIQUE INDEX uq_runtime_config_overrides_global_key ON runtime_config_overrides (config_key) WHERE scope_type = 'global';
CREATE UNIQUE INDEX uq_runtime_config_overrides_person_key ON runtime_config_overrides (config_key, canonical_person_id) WHERE scope_type = 'user';
CREATE UNIQUE INDEX uq_runtime_config_overrides_space_key ON runtime_config_overrides (config_key, canonical_space_id) WHERE scope_type = 'group';
CREATE INDEX ix_plugin_config_values_canonical_person_id ON plugin_config_values (canonical_person_id);
CREATE INDEX ix_plugin_config_values_canonical_space_id ON plugin_config_values (canonical_space_id);
CREATE INDEX ix_plugin_config_values_plugin_scope ON plugin_config_values (plugin_id, scope_type);
CREATE UNIQUE INDEX uq_plugin_config_values_global_key ON plugin_config_values (plugin_id, "key") WHERE scope_type = 'global';
CREATE UNIQUE INDEX uq_plugin_config_values_person_key ON plugin_config_values (plugin_id, canonical_person_id, "key") WHERE scope_type = 'user';
CREATE UNIQUE INDEX uq_plugin_config_values_space_key ON plugin_config_values (plugin_id, canonical_space_id, "key") WHERE scope_type = 'group';
CREATE INDEX ix_memberships_canonical_person_id ON memberships (canonical_person_id);
CREATE INDEX ix_memberships_canonical_space_id ON memberships (canonical_space_id);
CREATE INDEX ix_account_names_name_scope_account ON account_name_observations (name, space_binding_id, account_id);
CREATE INDEX ix_chat_event_artifact_refs_artifact_version ON chat_event_artifact_refs (artifact_id, version, event_id);
CREATE INDEX ix_runtime_effects_domain_ref ON runtime_work_effects (json_extract(receipt_json, '$.invocation.original_domain_ref'), work_id);
CREATE INDEX ix_plugin_background_turn_unbound_due ON plugin_background_turn_jobs (status, work_id, next_attempt_at);
CREATE INDEX ix_plugin_background_turn_expired_lease ON plugin_background_turn_jobs (status, lease_until, next_attempt_at);
CREATE INDEX ix_memory_facts_status_valid_until_id ON memory_facts (status, valid_until, id);
CREATE INDEX ix_memory_self_reflection_cycles_status_created ON memory_self_reflection_cycles (status, created_at);
CREATE INDEX ix_memory_self_reflection_runs_retry_next ON memory_self_reflection_runs (retry_state, next_attempt_at);
CREATE INDEX ix_memory_self_reflection_cycles_delivery ON memory_self_reflection_cycles ("trigger", delivery_state, status, created_at);
CREATE INDEX ix_prompt_projections_active_updated ON prompt_projections (updated_at, view_key, byte_size) WHERE invalidated_reason IS NULL;
CREATE INDEX ix_runtime_work_ready_scope ON runtime_work ((state IN ('queued', 'running')), conversation_id, updated, id) WHERE (state IN ('queued', 'running')) = 1;
CREATE INDEX ix_runtime_subagents_unarchived ON runtime_subagents (lease_until, work_id) WHERE archived_at IS NULL;
CREATE INDEX ix_conversations_space ON canonical_conversations (space_id, id) WHERE space_id IS NOT NULL;
CREATE INDEX ix_conversations_identity_binding ON canonical_conversations (identity_binding_id, id) WHERE identity_binding_id IS NOT NULL;
CREATE INDEX ix_conversations_space_binding ON canonical_conversations (space_binding_id, id) WHERE space_binding_id IS NOT NULL;
CREATE INDEX ix_external_agent_instances_device_id ON external_agent_instances (device_id);
CREATE INDEX ix_external_agent_sessions_instance_id ON external_agent_sessions (instance_id);
CREATE INDEX ix_external_agent_executions_session_id ON external_agent_executions (session_id);
CREATE INDEX ix_external_agent_operations_session ON external_agent_operations (session_id, action);
CREATE INDEX ix_external_agent_operations_work ON external_agent_operations (work_id);
CREATE INDEX ix_external_agent_events_operation ON external_agent_events (operation_id, id);
CREATE INDEX ix_automations_status_next ON automations (status,next_run_at);
CREATE INDEX ix_automations_creator_updated ON automations (creator_user_id,updated_at);
CREATE INDEX ix_automations_claim ON automations (claimed_until,claimed_by);
CREATE INDEX ix_automations_canonical_creator_person_id ON automations (canonical_creator_person_id);
CREATE INDEX ix_automations_canonical_presence_id ON automations (canonical_presence_id);
CREATE INDEX ix_automations_canonical_conversation_id ON automations (canonical_conversation_id);
CREATE INDEX ix_automations_creation_source_key ON automations (creation_source_key);
CREATE UNIQUE INDEX uq_automation_creation_call ON automations (canonical_creator_person_id,creation_source_key) WHERE creation_source_key LIKE 'call:%';
CREATE UNIQUE INDEX uq_automation_self_creation_call ON automations (creation_source_key) WHERE creator_kind='self' AND creation_source_key IS NOT NULL;
CREATE INDEX ix_runtime_work_trigger_event ON runtime_work(json_extract(source_json, '$.trigger_event_id'));
CREATE INDEX ix_client_executors_person ON client_executors(person_id);
CREATE INDEX ix_executor_operations_history ON executor_operations(executor_id, created_at, op_id);
CREATE INDEX ix_memory_embeddings_profile_fact ON memory_embeddings(profile_id,fact_id);
CREATE INDEX ix_plugin_notification_outbox_event ON plugin_notification_outbox (event_id);
CREATE UNIQUE INDEX uq_chat_events_external_event_target ON chat_events (source_plugin_id, external_event_key, canonical_conversation_id, scope_type, external_target_id) WHERE event_kind = 'external_event';
CREATE INDEX ix_chat_events_bot_scope_group_id ON chat_events (bot_user_id, scope_type, group_id, id);
CREATE INDEX ix_chat_events_caused_by_event_id ON chat_events (caused_by_event_id);
CREATE UNIQUE INDEX uq_chat_events_canonical_event_keeper ON chat_events (canonical_event_id) WHERE suppression_status = 'keeper';
CREATE INDEX ix_chat_events_automation ON chat_events (automation_id, automation_run_id);
CREATE INDEX ix_chat_events_social_source_author ON chat_events (author_person_id, id) WHERE direction = 'inbound' AND author_kind = 'person';
CREATE INDEX ix_chat_events_conversation_occurred ON chat_events (canonical_conversation_id, occurred_at);
CREATE INDEX ix_chat_events_canonical_event_id ON chat_events (canonical_event_id);
CREATE INDEX ix_chat_events_conversation_author ON chat_events (canonical_conversation_id, author_person_id);
CREATE INDEX ix_chat_events_scope_time ON chat_events (scope_type, occurred_at);
CREATE INDEX ix_chat_events_conversation_message_sender_time ON chat_events (canonical_conversation_id, sender_user_id, occurred_at, id) WHERE suppression_status = 'keeper' AND event_kind = 'message';
CREATE INDEX ix_chat_events_reply_to_event_id ON chat_events (reply_to_event_id);
CREATE INDEX ix_chat_events_canonical_conversation_id ON chat_events (canonical_conversation_id);
CREATE INDEX ix_canonical_event_receipts_canonical_event_id ON canonical_event_receipts (canonical_event_id);
CREATE INDEX ix_chat_events_native_reference ON chat_events (canonical_conversation_id, native_message_id) WHERE native_message_id IS NOT NULL AND suppression_status = 'keeper';
CREATE INDEX ix_qq_official_messages_ref ON qq_official_messages(presence_id, ref_idx) WHERE ref_idx IS NOT NULL;
CREATE INDEX ix_qq_official_messages_reply ON qq_official_messages(presence_id, reply_to, msg_seq) WHERE reply_to IS NOT NULL;
CREATE INDEX ix_qq_official_messages_inbound ON qq_official_messages(presence_id, chat_kind, chat_id, created_at) WHERE direction = 'inbound';
CREATE INDEX ix_external_agent_events_session ON external_agent_events (instance_id, native_session_id, kind, id);
CREATE INDEX ix_proactive_turns_state ON proactive_turns (state, updated);
CREATE INDEX ix_proactive_turns_person_started ON proactive_turns (person_id, started);
CREATE INDEX ix_watchdog_issues_turn ON watchdog_issues (turn_id);
CREATE UNIQUE INDEX uq_memory_resident_sets_owner ON memory_resident_sets (owner_kind, COALESCE(owner_person_id, ''), COALESCE(owner_space_id, ''));
CREATE INDEX ix_memory_space_members_person ON memory_space_members (person_id);
CREATE UNIQUE INDEX uq_memory_episode_indexes_private ON memory_episode_indexes (owner_person_id) WHERE owner_kind = 'private';
CREATE UNIQUE INDEX uq_memory_episode_indexes_space ON memory_episode_indexes (owner_space_id) WHERE owner_kind = 'space';
CREATE INDEX ix_memory_facts_supersedes_id ON memory_facts (supersedes_id) WHERE supersedes_id IS NOT NULL;
CREATE INDEX ix_autonomy_runs_active ON autonomy_initiative_runs (conversation_id, generation, state);
CREATE INDEX ix_autonomy_runs_reconcile ON autonomy_initiative_runs (created_at) WHERE state IN ('accepted', 'running');
CREATE INDEX ix_memory_tool_receipts_initiative ON memory_tool_receipts (initiative_run_id, id);
CREATE INDEX ix_memory_tool_receipts_canonical_person_id ON memory_tool_receipts (canonical_person_id);
CREATE UNIQUE INDEX uq_memory_tool_receipts_source_call ON memory_tool_receipts (source_call_key);
CREATE INDEX ix_memory_tool_receipts_canonical_space_id ON memory_tool_receipts (canonical_space_id);
CREATE INDEX ix_memory_tool_receipts_conversation_created ON memory_tool_receipts (conversation_key_hash, created_at);
CREATE INDEX ix_memory_tool_receipts_expires ON memory_tool_receipts (expires_at);
CREATE INDEX ix_chat_events_unreferenced_outbound ON chat_events (canonical_conversation_id, id) WHERE direction = 'outbound' AND native_message_id IS NULL AND suppression_status = 'keeper';
CREATE INDEX ix_runtime_work_inputs_event ON runtime_work_inputs (event_id);
CREATE INDEX ix_memory_tool_receipts_trigger_event ON memory_tool_receipts (trigger_event_id);
CREATE INDEX ix_memory_fact_relations_source_event ON memory_fact_relations (source_event_id);
CREATE INDEX ix_memory_fact_state_events_source_event ON memory_fact_state_events (source_event_id);
CREATE INDEX ix_context_observation_source_event ON model_context_observations (source_event_id);
CREATE INDEX ix_runtime_work_open_scope ON runtime_work (conversation_id, generation, created, id) WHERE state NOT IN ('completed', 'failed', 'cancelled');
CREATE INDEX ix_external_agent_operations_instance ON external_agent_operations (instance_id);
CREATE INDEX ix_runtime_effects_work_unresolved ON runtime_work_effects (work_id, effect_key) WHERE (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.side_effecting'), 'missing') != 'false' OR NOT (runtime_work_effects.kind = 'final' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome'), 'missing') = 'missing' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.result'), 'missing') = 'missing' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.status'), 'missing') = 'missing' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.ok'), 'missing') = 'missing' AND (runtime_work_effects.state = 'accepted' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.transport_accepted'), 'missing') = 'true' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.error'), 'missing') = 'missing' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.pending'), 'missing') IN ('missing', 'false') AND coalesce(json_type(runtime_work_effects.receipt_json, '$.uncertain'), 'missing') IN ('missing', 'false') AND coalesce(json_type(runtime_work_effects.receipt_json, '$.executed'), 'missing') IN ('missing', 'true') AND coalesce(json_type(runtime_work_effects.receipt_json, '$.mutation_committed'), 'missing') IN ('missing', 'true') OR runtime_work_effects.state = 'failed' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.error'), 'missing') = 'text' AND coalesce(json_extract(runtime_work_effects.receipt_json, '$.error'), '') = 'delivery_not_dispatched' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.executed'), 'missing') = 'false' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.mutation_committed'), 'missing') = 'false' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.transport_accepted'), 'missing') = 'missing' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.pending'), 'missing') IN ('missing', 'false') AND coalesce(json_type(runtime_work_effects.receipt_json, '$.uncertain'), 'missing') IN ('missing', 'false'))) AND ((coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome'), 'missing') NOT IN ('object', 'missing', 'null')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.ok'), 'missing') NOT IN ('missing', 'true', 'false')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.pending'), 'missing') NOT IN ('missing', 'true', 'false')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.uncertain'), 'missing') NOT IN ('missing', 'true', 'false')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.side_effecting'), 'missing') NOT IN ('missing', 'true', 'false')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.executed'), 'missing') NOT IN ('missing', 'true', 'false')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.retryable'), 'missing') NOT IN ('missing', 'true', 'false')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.mutation_committed'), 'missing') NOT IN ('missing', 'true', 'false', 'null')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.status'), 'missing') NOT IN ('missing', 'null', 'text')) OR NOT (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome'), 'missing') IN ('missing', 'null') OR json_extract(runtime_work_effects.receipt_json, '$.outcome') = '{}') AND NOT (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.ok'), 'missing') IN ('true', 'false') OR coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.pending'), 'missing') = 'true' OR coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.uncertain'), 'missing') = 'true' OR coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.side_effecting'), 'missing') = 'false') OR coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome'), 'missing') IN ('missing', 'null') OR json_extract(runtime_work_effects.receipt_json, '$.outcome') = '{}')) AND (json_extract(runtime_work_effects.receipt_json, '$.outcome.pending') = 1 OR json_extract(runtime_work_effects.receipt_json, '$.outcome.status') IN ('running', 'queued', 'waiting') OR json_extract(runtime_work_effects.receipt_json, '$.outcome.uncertain') = 1 OR json_extract(runtime_work_effects.receipt_json, '$.outcome.status') IN ('unknown', 'uncertain') OR runtime_work_effects.state IN ('prepared', 'unknown') OR NOT (runtime_work_effects.kind = 'final' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome'), 'missing') = 'missing' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.result'), 'missing') = 'missing' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.status'), 'missing') = 'missing' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.ok'), 'missing') = 'missing' AND (runtime_work_effects.state = 'accepted' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.transport_accepted'), 'missing') = 'true' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.error'), 'missing') = 'missing' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.pending'), 'missing') IN ('missing', 'false') AND coalesce(json_type(runtime_work_effects.receipt_json, '$.uncertain'), 'missing') IN ('missing', 'false') AND coalesce(json_type(runtime_work_effects.receipt_json, '$.executed'), 'missing') IN ('missing', 'true') AND coalesce(json_type(runtime_work_effects.receipt_json, '$.mutation_committed'), 'missing') IN ('missing', 'true') OR runtime_work_effects.state = 'failed' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.error'), 'missing') = 'text' AND coalesce(json_extract(runtime_work_effects.receipt_json, '$.error'), '') = 'delivery_not_dispatched' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.executed'), 'missing') = 'false' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.mutation_committed'), 'missing') = 'false' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.transport_accepted'), 'missing') = 'missing' AND coalesce(json_type(runtime_work_effects.receipt_json, '$.pending'), 'missing') IN ('missing', 'false') AND coalesce(json_type(runtime_work_effects.receipt_json, '$.uncertain'), 'missing') IN ('missing', 'false'))) AND ((coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome'), 'missing') NOT IN ('object', 'missing', 'null')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.ok'), 'missing') NOT IN ('missing', 'true', 'false')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.pending'), 'missing') NOT IN ('missing', 'true', 'false')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.uncertain'), 'missing') NOT IN ('missing', 'true', 'false')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.side_effecting'), 'missing') NOT IN ('missing', 'true', 'false')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.executed'), 'missing') NOT IN ('missing', 'true', 'false')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.retryable'), 'missing') NOT IN ('missing', 'true', 'false')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.mutation_committed'), 'missing') NOT IN ('missing', 'true', 'false', 'null')) OR (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.status'), 'missing') NOT IN ('missing', 'null', 'text')) OR NOT (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome'), 'missing') IN ('missing', 'null') OR json_extract(runtime_work_effects.receipt_json, '$.outcome') = '{}') AND NOT (coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.ok'), 'missing') IN ('true', 'false') OR coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.pending'), 'missing') = 'true' OR coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.uncertain'), 'missing') = 'true' OR coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome.side_effecting'), 'missing') = 'false') OR coalesce(json_type(runtime_work_effects.receipt_json, '$.outcome'), 'missing') IN ('missing', 'null') OR json_extract(runtime_work_effects.receipt_json, '$.outcome') = '{}')) AND NOT (runtime_work_effects.state = 'prepared' AND coalesce(json_extract(runtime_work_effects.receipt_json, '$.invocation.version'), 0) = 1 AND coalesce(json_extract(runtime_work_effects.receipt_json, '$.invocation.dispatch_started'), 1) = 0);
CREATE INDEX ix_external_agent_operations_call ON external_agent_operations (issuer_work_id, host_call_key);
CREATE INDEX ix_external_agent_operations_answer ON external_agent_operations (
            instance_id,
            json_extract(command_json, '$.arguments.operation_id'),
            CAST(json_extract(command_json, '$.arguments.native_request_id') AS TEXT),
            json_extract(command_json, '$.arguments.connection_id'),
            session_id
        ) WHERE action = 'respond'
        ;
CREATE INDEX ix_external_agent_releases_call ON external_agent_releases (issuer_work_id, host_call_key);
CREATE INDEX ix_work_inputs_foreground ON runtime_work_inputs (disposition, work_id, event_id) WHERE disposition IS NOT NULL;
CREATE INDEX ix_ordinary_interrupted ON ordinary_turn_admissions (interrupted_request) WHERE interrupted_request IS NOT NULL;
CREATE INDEX ix_runtime_moves_destination ON runtime_work_moves (conversation_id, generation, work_id);
CREATE INDEX ix_runtime_moves_work ON runtime_work_moves (work_id);
CREATE INDEX ix_external_agent_operations_grant ON external_agent_operations (json_extract(source_json, '$.grant_id'), work_id);
CREATE INDEX ix_external_agent_grants_instance ON external_agent_grants (instance_id, grantee_person_id);
CREATE INDEX ix_external_agent_grants_owner ON external_agent_grants (owner_person_id);
CREATE INDEX ix_external_agent_grants_grantee ON external_agent_grants (grantee_person_id);
CREATE INDEX ix_memory_dream_runs_published_state_event_id ON memory_dream_runs (published_state_event_id);
CREATE INDEX ix_memory_dream_runs_published_at ON memory_dream_runs (published_at);
CREATE INDEX ix_memory_facts_prompt_before_title ON memory_facts (id) WHERE prompt_before_title IS NOT NULL;
CREATE INDEX ix_memory_resident_sets_prompt_before_json ON memory_resident_sets (id) WHERE prompt_before_json IS NOT NULL;
CREATE INDEX ix_memory_episode_indexes_prompt_before_json ON memory_episode_indexes (id) WHERE prompt_before_json IS NOT NULL;
CREATE INDEX ix_memory_profiles_prompt_before_version ON memory_profiles (id) WHERE prompt_before_version IS NOT NULL;
CREATE INDEX ix_client_device_grants_device ON client_device_grants (device_id);
CREATE INDEX ix_client_device_grants_owner ON client_device_grants (owner_person_id);
CREATE INDEX ix_client_device_grants_grantee ON client_device_grants (grantee_person_id);
CREATE INDEX ix_memory_fact_state_events_written ON memory_fact_state_events (action, created_at, fact_id);
CREATE INDEX ix_skills_teacher ON skills (teacher_person_id);
CREATE INDEX ix_skill_versions_author ON skill_versions (author_person_id);
CREATE INDEX ix_skill_versions_source ON skill_versions (source_event_id);
CREATE INDEX ix_skill_installs_person_id ON skill_installs (person_id);
CREATE INDEX ix_model_invocations_plan_created ON model_invocations (plan_account, created_at) WHERE plan_account != '';
CREATE INDEX ix_client_update_offers_device ON client_update_offers (device_id);
CREATE INDEX ix_client_update_operations_token ON client_update_operations (token, status);
CREATE INDEX ix_client_update_operations_device ON client_update_operations (device_id, status);
CREATE INDEX ix_client_update_selections_person ON client_update_selections (person_id, id);
CREATE TRIGGER memory_facts_fts_ad
            AFTER DELETE ON memory_facts BEGIN
                INSERT INTO memory_facts_fts(
                    memory_facts_fts, rowid, content, memory_key, category
                ) VALUES ('delete', old.id, old.content, old.memory_key, old.category);
            END;
CREATE TRIGGER memory_facts_fts_ai
            AFTER INSERT ON memory_facts BEGIN
                INSERT INTO memory_facts_fts(rowid, content, memory_key, category)
                VALUES (new.id, new.content, new.memory_key, new.category);
            END;
CREATE TRIGGER memory_facts_fts_au
            AFTER UPDATE OF content, memory_key, category ON memory_facts BEGIN
                INSERT INTO memory_facts_fts(
                    memory_facts_fts, rowid, content, memory_key, category
                ) VALUES ('delete', old.id, old.content, old.memory_key, old.category);
                INSERT INTO memory_facts_fts(rowid, content, memory_key, category)
                VALUES (new.id, new.content, new.memory_key, new.category);
            END;
CREATE TRIGGER protocol_object_insert AFTER INSERT ON runtime_protocol_objects BEGIN UPDATE runtime_protocol_usage SET byte_size=byte_size+NEW.byte_size WHERE id=1; END;
CREATE TRIGGER protocol_object_delete AFTER DELETE ON runtime_protocol_objects BEGIN UPDATE runtime_protocol_usage SET byte_size=byte_size-OLD.byte_size WHERE id=1; END;
CREATE TRIGGER prompt_projection_reset
AFTER UPDATE OF generation, starts_after_event_id ON canonical_conversations
WHEN OLD.generation IS NOT NEW.generation
    OR OLD.starts_after_event_id IS NOT NEW.starts_after_event_id
BEGIN
    UPDATE prompt_projections
    SET tail_ordinal=0, item_count=0, byte_size=2, revision=revision+1,
        invalidated_reason='reset'
    WHERE conversation_id=NEW.id;
    UPDATE canonical_conversations SET prompt_source_revision=prompt_source_revision+1
    WHERE id=NEW.id;
END;
CREATE TRIGGER prompt_projection_retire_chunks
AFTER UPDATE OF epoch_id, invalidated_reason ON prompt_projections
WHEN OLD.epoch_id IS NOT NEW.epoch_id OR NEW.invalidated_reason IS NOT NULL
BEGIN
    DELETE FROM prompt_projection_chunks WHERE view_key=OLD.view_key;
END;
CREATE TRIGGER prompt_projection_source_revision
AFTER UPDATE OF prompt_source_revision ON canonical_conversations
WHEN OLD.prompt_source_revision IS NOT NEW.prompt_source_revision
BEGIN
    UPDATE prompt_projections
    SET tail_ordinal=0, item_count=0, byte_size=2, revision=revision+1,
        invalidated_reason='source_changed'
    WHERE conversation_id=NEW.id AND source_revision IS NOT NEW.prompt_source_revision
      AND invalidated_reason IS NULL;
END;
CREATE TRIGGER trg_canonical_conversations_primary_alias_immutable
BEFORE UPDATE OF primary_alias_id, primary_marker ON canonical_conversations
BEGIN
    SELECT RAISE(ABORT, 'canonical conversation primary alias pointer is immutable')
    WHERE NEW.primary_alias_id IS NOT OLD.primary_alias_id
       OR NEW.primary_marker IS NOT OLD.primary_marker;
END;
CREATE TRIGGER trg_conversation_legacy_aliases_primary_update
BEFORE UPDATE ON conversation_legacy_aliases
BEGIN
    SELECT RAISE(ABORT, 'pinned primary alias cannot be changed')
    WHERE EXISTS (
        SELECT 1 FROM canonical_conversations
        WHERE id = OLD.conversation_id AND primary_alias_id = OLD.id
    )
    AND (
        NEW.id IS NOT OLD.id
        OR NEW.conversation_id IS NOT OLD.conversation_id
        OR NEW.is_primary IS NOT OLD.is_primary
        OR NEW.scope_key IS NOT OLD.scope_key
    );
END;
CREATE TRIGGER trg_conversation_legacy_aliases_primary_delete
BEFORE DELETE ON conversation_legacy_aliases
BEGIN
    SELECT RAISE(ABORT, 'pinned primary alias cannot be deleted')
    WHERE EXISTS (
        SELECT 1 FROM canonical_conversations
        WHERE id = OLD.conversation_id AND primary_alias_id = OLD.id
    );
END;
CREATE TRIGGER trg_person_active_routes_consistency_insert
BEFORE INSERT ON person_active_routes
BEGIN
 SELECT RAISE(ABORT, 'person active route ownership or platform mismatch')
 WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments binding
  JOIN accounts ba ON ba.id=binding.account_id
  JOIN account_assignments presence ON presence.id=NEW.presence_id AND presence.kind='yuki'
  JOIN accounts pa ON pa.id=presence.account_id
  JOIN persons owner ON owner.id=binding.person_id
  JOIN persons target ON target.id=NEW.person_id
  WHERE binding.id=NEW.identity_binding_id AND binding.kind='person'
   AND COALESCE(owner.merged_into_person_id,owner.id)
       =COALESCE(target.merged_into_person_id,target.id)
   AND ba.platform=pa.platform);
END;
CREATE TRIGGER trg_person_active_routes_consistency_update
BEFORE UPDATE ON person_active_routes
BEGIN
 SELECT RAISE(ABORT, 'person active route ownership or platform mismatch')
 WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments binding
  JOIN accounts ba ON ba.id=binding.account_id
  JOIN account_assignments presence ON presence.id=NEW.presence_id AND presence.kind='yuki'
  JOIN accounts pa ON pa.id=presence.account_id
  JOIN persons owner ON owner.id=binding.person_id
  JOIN persons target ON target.id=NEW.person_id
  WHERE binding.id=NEW.identity_binding_id AND binding.kind='person'
   AND COALESCE(owner.merged_into_person_id,owner.id)
       =COALESCE(target.merged_into_person_id,target.id)
   AND ba.platform=pa.platform);
END;
CREATE TRIGGER trg_space_binding_ingest_routes_consistency_insert
BEFORE INSERT ON space_binding_ingest_routes
BEGIN
 SELECT RAISE(ABORT, 'space binding ingest route platform mismatch')
 WHERE NOT EXISTS (SELECT 1 FROM space_bindings binding
  JOIN account_assignments presence ON presence.id=NEW.ingest_presence_id AND presence.kind='yuki'
  JOIN accounts account ON account.id=presence.account_id
  WHERE binding.id=NEW.space_binding_id AND binding.platform=account.platform);
END;
CREATE TRIGGER trg_space_binding_ingest_routes_consistency_update
BEFORE UPDATE ON space_binding_ingest_routes
BEGIN
 SELECT RAISE(ABORT, 'space binding ingest route platform mismatch')
 WHERE NOT EXISTS (SELECT 1 FROM space_bindings binding
  JOIN account_assignments presence ON presence.id=NEW.ingest_presence_id AND presence.kind='yuki'
  JOIN accounts account ON account.id=presence.account_id
  WHERE binding.id=NEW.space_binding_id AND binding.platform=account.platform);
END;
CREATE TRIGGER trg_space_active_routes_consistency_insert
BEFORE INSERT ON space_active_routes
BEGIN
 SELECT RAISE(ABORT, 'space active route ownership or platform mismatch')
 WHERE NOT EXISTS (SELECT 1 FROM space_bindings binding
  JOIN account_assignments presence ON presence.id=NEW.presence_id AND presence.kind='yuki'
  JOIN accounts account ON account.id=presence.account_id
  WHERE binding.id=NEW.space_binding_id AND binding.space_id=NEW.space_id
   AND binding.platform=account.platform);
END;
CREATE TRIGGER trg_space_active_routes_consistency_update
BEFORE UPDATE ON space_active_routes
BEGIN
 SELECT RAISE(ABORT, 'space active route ownership or platform mismatch')
 WHERE NOT EXISTS (SELECT 1 FROM space_bindings binding
  JOIN account_assignments presence ON presence.id=NEW.presence_id AND presence.kind='yuki'
  JOIN accounts account ON account.id=presence.account_id
  WHERE binding.id=NEW.space_binding_id AND binding.space_id=NEW.space_id
   AND binding.platform=account.platform);
END;
CREATE TRIGGER trg_account_assignments_identity_immutable
BEFORE UPDATE OF id,account_id,kind,person_id ON account_assignments
BEGIN
 SELECT RAISE(ABORT, 'original assignment identity is immutable')
 WHERE NEW.id IS NOT OLD.id OR NEW.account_id IS NOT OLD.account_id
    OR NEW.kind IS NOT OLD.kind OR NEW.person_id IS NOT OLD.person_id;
END;
CREATE TRIGGER trg_accounts_native_identity_immutable
BEFORE UPDATE OF id,platform,external_account_id ON accounts
BEGIN
 SELECT RAISE(ABORT, 'stable account identity is immutable')
 WHERE NEW.id IS NOT OLD.id OR NEW.platform IS NOT OLD.platform
    OR NEW.external_account_id IS NOT OLD.external_account_id;
END;
CREATE TRIGGER trg_account_assignments_ended_immutable
BEFORE UPDATE OF status ON account_assignments
WHEN OLD.status='ended' AND NEW.status <> 'ended'
BEGIN
 SELECT RAISE(ABORT, 'an ended assignment cannot be resumed');
END;
CREATE TRIGGER trg_space_bindings_route_consistency_update
BEFORE UPDATE OF space_id,platform ON space_bindings
BEGIN
 SELECT RAISE(ABORT, 'space binding update would break space routes')
 WHERE EXISTS (SELECT 1 FROM space_binding_ingest_routes route
  JOIN account_assignments presence ON presence.id=route.ingest_presence_id
  JOIN accounts account ON account.id=presence.account_id
  WHERE route.space_binding_id=NEW.id AND NEW.platform IS NOT account.platform)
 OR EXISTS (SELECT 1 FROM space_active_routes route
  JOIN account_assignments presence ON presence.id=route.presence_id
  JOIN accounts account ON account.id=presence.account_id
  WHERE route.space_binding_id=NEW.id
    AND (route.space_id IS NOT NEW.space_id OR NEW.platform IS NOT account.platform));
END;
CREATE TRIGGER trg_canonical_conversations_identity_binding_id_kind_insert
BEFORE INSERT ON canonical_conversations
WHEN NEW.identity_binding_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.identity_binding_id AND kind='person'
  );
END;
CREATE TRIGGER trg_canonical_conversations_identity_binding_id_kind_update
BEFORE UPDATE ON canonical_conversations
WHEN NEW.identity_binding_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.identity_binding_id AND kind='person'
  );
END;
CREATE TRIGGER trg_canonical_conversations_entry_presence_id_kind_insert
BEFORE INSERT ON canonical_conversations
WHEN NEW.entry_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.entry_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_canonical_conversations_entry_presence_id_kind_update
BEFORE UPDATE ON canonical_conversations
WHEN NEW.entry_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.entry_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_person_active_routes_identity_binding_id_kind_insert
BEFORE INSERT ON person_active_routes
WHEN NEW.identity_binding_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.identity_binding_id AND kind='person'
  );
END;
CREATE TRIGGER trg_person_active_routes_identity_binding_id_kind_update
BEFORE UPDATE ON person_active_routes
WHEN NEW.identity_binding_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.identity_binding_id AND kind='person'
  );
END;
CREATE TRIGGER trg_person_active_routes_presence_id_kind_insert
BEFORE INSERT ON person_active_routes
WHEN NEW.presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_person_active_routes_presence_id_kind_update
BEFORE UPDATE ON person_active_routes
WHEN NEW.presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_space_binding_ingest_routes_ingest_presence_id_kind_insert
BEFORE INSERT ON space_binding_ingest_routes
WHEN NEW.ingest_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.ingest_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_space_binding_ingest_routes_ingest_presence_id_kind_update
BEFORE UPDATE ON space_binding_ingest_routes
WHEN NEW.ingest_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.ingest_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_space_active_routes_presence_id_kind_insert
BEFORE INSERT ON space_active_routes
WHEN NEW.presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_space_active_routes_presence_id_kind_update
BEFORE UPDATE ON space_active_routes
WHEN NEW.presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_canonical_event_receipts_ingress_presence_id_kind_insert
BEFORE INSERT ON canonical_event_receipts
WHEN NEW.ingress_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.ingress_presence_id AND kind='yuki'
  AND account_id=NEW.ingress_account_id);
END;
CREATE TRIGGER trg_canonical_event_receipts_ingress_presence_id_kind_update
BEFORE UPDATE ON canonical_event_receipts
WHEN NEW.ingress_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.ingress_presence_id AND kind='yuki'
  AND account_id=NEW.ingress_account_id);
END;
CREATE TRIGGER trg_automation_versions_canonical_presence_id_kind_insert
BEFORE INSERT ON automation_versions
WHEN NEW.canonical_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.canonical_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_automation_versions_canonical_presence_id_kind_update
BEFORE UPDATE ON automation_versions
WHEN NEW.canonical_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.canonical_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_plugin_background_target_grants_canonical_presence_id_kind_insert
BEFORE INSERT ON plugin_background_target_grants
WHEN NEW.canonical_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.canonical_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_plugin_background_target_grants_canonical_presence_id_kind_update
BEFORE UPDATE ON plugin_background_target_grants
WHEN NEW.canonical_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.canonical_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_plugin_notification_outbox_canonical_presence_id_kind_insert
BEFORE INSERT ON plugin_notification_outbox
WHEN NEW.canonical_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.canonical_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_plugin_notification_outbox_canonical_presence_id_kind_update
BEFORE UPDATE ON plugin_notification_outbox
WHEN NEW.canonical_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.canonical_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_plugin_background_turn_jobs_canonical_presence_id_kind_insert
BEFORE INSERT ON plugin_background_turn_jobs
WHEN NEW.canonical_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.canonical_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_plugin_background_turn_jobs_canonical_presence_id_kind_update
BEFORE UPDATE ON plugin_background_turn_jobs
WHEN NEW.canonical_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.canonical_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_social_operation_receipts_presence_id_kind_insert
BEFORE INSERT ON social_operation_receipts
WHEN NEW.presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_social_operation_receipts_presence_id_kind_update
BEFORE UPDATE ON social_operation_receipts
WHEN NEW.presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER chat_events_artifact_refs_ai AFTER INSERT ON chat_events BEGIN INSERT OR IGNORE INTO chat_event_artifact_refs(event_id,artifact_id,version) SELECT NEW.id, json_extract(part.value, '$.data.artifact_id'), json_extract(part.value, '$.data.version') FROM json_each(NEW.segments_json) AS part WHERE part.type='object' AND json_type(part.value, '$.data')='object' AND json_type(part.value, '$.data.artifact_id')='text' AND json_type(part.value, '$.data.version')='text'; END;
CREATE TRIGGER chat_events_artifact_refs_au AFTER UPDATE OF segments_json ON chat_events WHEN NEW.segments_json IS NOT OLD.segments_json BEGIN DELETE FROM chat_event_artifact_refs WHERE event_id=OLD.id; INSERT OR IGNORE INTO chat_event_artifact_refs(event_id,artifact_id,version) SELECT NEW.id, json_extract(part.value, '$.data.artifact_id'), json_extract(part.value, '$.data.version') FROM json_each(NEW.segments_json) AS part WHERE part.type='object' AND json_type(part.value, '$.data')='object' AND json_type(part.value, '$.data.artifact_id')='text' AND json_type(part.value, '$.data.version')='text'; END;
CREATE TRIGGER trg_chat_events_author_presence_id_kind_insert
BEFORE INSERT ON chat_events
WHEN NEW.author_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.author_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_chat_events_author_presence_id_kind_update
BEFORE UPDATE ON chat_events
WHEN NEW.author_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.author_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_chat_events_ingress_presence_id_kind_insert
BEFORE INSERT ON chat_events
WHEN NEW.ingress_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.ingress_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_chat_events_ingress_presence_id_kind_update
BEFORE UPDATE ON chat_events
WHEN NEW.ingress_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.ingress_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER chat_history_fts_ad AFTER DELETE ON chat_events BEGIN DELETE FROM chat_history_fts WHERE rowid=OLD.id; END;
CREATE TRIGGER trg_automations_canonical_presence_id_kind_insert
BEFORE INSERT ON automations
WHEN NEW.canonical_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.canonical_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_automations_canonical_presence_id_kind_update
BEFORE UPDATE ON automations
WHEN NEW.canonical_presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.canonical_presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER protocol_refs_closed_work AFTER UPDATE OF state ON runtime_work
    WHEN NEW.state IN ('completed', 'cancelled') AND OLD.state IS NOT NEW.state
    BEGIN DELETE FROM runtime_protocol_refs WHERE work_id=NEW.id AND (NEW.state='cancelled'
        OR NOT EXISTS (SELECT 1 FROM runtime_subagents WHERE work_id=NEW.id)); END;
CREATE TRIGGER trg_autonomy_initiative_runs_presence_id_kind_insert
BEFORE INSERT ON autonomy_initiative_runs
WHEN NEW.presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER trg_autonomy_initiative_runs_presence_id_kind_update
BEFORE UPDATE ON autonomy_initiative_runs
WHEN NEW.presence_id IS NOT NULL
BEGIN
 SELECT RAISE(ABORT, 'assignment kind mismatch') WHERE NOT EXISTS (
  SELECT 1 FROM account_assignments WHERE id=NEW.presence_id AND kind='yuki'
  );
END;
CREATE TRIGGER prompt_projection_event_delete AFTER DELETE ON chat_events
BEGIN
    UPDATE prompt_projections
    SET selected_summary_text=NULL, selected_summary_coverage=0,
        selected_summary_kind=NULL, selected_summary_renderer=NULL
    WHERE selected_summary_text IS NOT NULL AND conversation_id=OLD.canonical_conversation_id AND starts_after_event_id < OLD.id AND selected_summary_coverage >= OLD.id;
    UPDATE prompt_projections
    SET tail_ordinal=0, item_count=0, byte_size=2, revision=revision+1,
        invalidated_reason='deleted_event'
    WHERE conversation_id=OLD.canonical_conversation_id;
    UPDATE canonical_conversations SET prompt_source_revision=prompt_source_revision+1
    WHERE id=OLD.canonical_conversation_id;
END;
CREATE TRIGGER prompt_projection_event_update AFTER UPDATE OF content, segments_json,
        visual_summary, external_payload_json, suppression_status, canonical_conversation_id ON
        chat_events
        WHEN OLD.content IS NOT NEW.content OR OLD.segments_json IS NOT NEW.segments_json OR
        OLD.visual_summary IS NOT NEW.visual_summary OR OLD.external_payload_json IS NOT
        NEW.external_payload_json OR OLD.suppression_status IS NOT NEW.suppression_status OR
        OLD.canonical_conversation_id IS NOT NEW.canonical_conversation_id
    BEGIN
    UPDATE prompt_projections
    SET selected_summary_text=NULL, selected_summary_coverage=0,
        selected_summary_kind=NULL, selected_summary_renderer=NULL
    WHERE selected_summary_text IS NOT NULL AND conversation_id IN (OLD.canonical_conversation_id, NEW.canonical_conversation_id) AND starts_after_event_id < OLD.id AND selected_summary_coverage >= OLD.id;
        UPDATE canonical_conversations
        SET prompt_source_revision=prompt_source_revision+1 WHERE id IN
        (OLD.canonical_conversation_id, NEW.canonical_conversation_id);
        END;
CREATE TRIGGER prompt_projection_audio_update
    AFTER UPDATE OF audio_transcript ON chat_events
    WHEN OLD.audio_transcript IS NOT NEW.audio_transcript
    BEGIN
    UPDATE prompt_projections
    SET selected_summary_text=NULL, selected_summary_coverage=0,
        selected_summary_kind=NULL, selected_summary_renderer=NULL
    WHERE selected_summary_text IS NOT NULL AND conversation_id=NEW.canonical_conversation_id AND starts_after_event_id < NEW.id AND selected_summary_coverage >= NEW.id;
        UPDATE canonical_conversations
        SET prompt_source_revision=prompt_source_revision+1
        WHERE id = NEW.canonical_conversation_id;
        END;
CREATE TRIGGER prompt_projection_owner_update
    AFTER UPDATE OF kind, person_id, space_id ON canonical_conversations
    WHEN OLD.kind IS NOT NEW.kind OR OLD.person_id IS NOT NEW.person_id
        OR OLD.space_id IS NOT NEW.space_id
    BEGIN
    UPDATE prompt_projections
    SET selected_summary_text=NULL, selected_summary_coverage=0,
        selected_summary_kind=NULL, selected_summary_renderer=NULL
    WHERE selected_summary_text IS NOT NULL AND conversation_id=NEW.id;
        UPDATE canonical_conversations SET prompt_source_revision=prompt_source_revision+1
        WHERE id = NEW.id;
        END;
CREATE TRIGGER prompt_projection_event_metadata_update AFTER UPDATE OF id, bot_user_id, origin_key, scope_type, group_id, private_peer_user_id, sender_user_id, sender_nickname, sender_group_card, direction, event_kind, source_plugin_id, external_source, external_event_key, external_event_type, external_resume_wait, external_target_id, reply_to_message_id, reply_to_event_id, origin, automation_id, automation_run_id, occurred_at, observed_at, canonical_event_id, author_kind, author_person_id, author_presence_id, ingress_presence_id, utterance_fingerprint, ingress_provider, ingress_gateway_instance_id, caused_by_event_id, author_account_id ON chat_events
    WHEN OLD.id IS NOT NEW.id OR OLD.bot_user_id IS NOT NEW.bot_user_id OR OLD.origin_key IS NOT NEW.origin_key OR OLD.scope_type IS NOT NEW.scope_type OR OLD.group_id IS NOT NEW.group_id OR OLD.private_peer_user_id IS NOT NEW.private_peer_user_id OR OLD.sender_user_id IS NOT NEW.sender_user_id OR OLD.sender_nickname IS NOT NEW.sender_nickname OR OLD.sender_group_card IS NOT NEW.sender_group_card OR OLD.direction IS NOT NEW.direction OR OLD.event_kind IS NOT NEW.event_kind OR OLD.source_plugin_id IS NOT NEW.source_plugin_id OR OLD.external_source IS NOT NEW.external_source OR OLD.external_event_key IS NOT NEW.external_event_key OR OLD.external_event_type IS NOT NEW.external_event_type OR OLD.external_resume_wait IS NOT NEW.external_resume_wait OR OLD.external_target_id IS NOT NEW.external_target_id OR OLD.reply_to_message_id IS NOT NEW.reply_to_message_id OR OLD.reply_to_event_id IS NOT NEW.reply_to_event_id OR OLD.origin IS NOT NEW.origin OR OLD.automation_id IS NOT NEW.automation_id OR OLD.automation_run_id IS NOT NEW.automation_run_id OR OLD.occurred_at IS NOT NEW.occurred_at OR OLD.observed_at IS NOT NEW.observed_at OR OLD.canonical_event_id IS NOT NEW.canonical_event_id OR OLD.author_kind IS NOT NEW.author_kind OR OLD.author_person_id IS NOT NEW.author_person_id OR OLD.author_presence_id IS NOT NEW.author_presence_id OR OLD.ingress_presence_id IS NOT NEW.ingress_presence_id OR OLD.utterance_fingerprint IS NOT NEW.utterance_fingerprint OR OLD.ingress_provider IS NOT NEW.ingress_provider OR OLD.ingress_gateway_instance_id IS NOT NEW.ingress_gateway_instance_id OR OLD.caused_by_event_id IS NOT NEW.caused_by_event_id OR OLD.author_account_id IS NOT NEW.author_account_id
    BEGIN
    UPDATE prompt_projections
    SET selected_summary_text=NULL, selected_summary_coverage=0,
        selected_summary_kind=NULL, selected_summary_renderer=NULL
    WHERE selected_summary_text IS NOT NULL AND conversation_id IN (OLD.canonical_conversation_id, NEW.canonical_conversation_id) AND ((starts_after_event_id < OLD.id AND selected_summary_coverage >= OLD.id) OR (starts_after_event_id < NEW.id AND selected_summary_coverage >= NEW.id));
        UPDATE canonical_conversations SET prompt_source_revision=prompt_source_revision+1
        WHERE id IN (OLD.canonical_conversation_id, NEW.canonical_conversation_id);
    END;
CREATE TRIGGER context_observation_delete
    AFTER DELETE ON model_context_observations
    BEGIN
        DELETE FROM tool_artifact_refs WHERE owner_kind='observation' AND owner_id=OLD.id;
    END;
CREATE TRIGGER context_observation_privacy
    AFTER UPDATE OF privacy_generation ON execution_trace_state
    WHEN OLD.privacy_generation IS NOT NEW.privacy_generation
    BEGIN
        UPDATE model_context_observations
        SET actor_id='', read_scope='', source_work_id=NULL, source_event_id=NULL,
            payload_json='{"phase":"invalidated"}',
            summary_view_key=NULL, privacy_generation=NEW.privacy_generation
        WHERE privacy_generation != NEW.privacy_generation
          AND source_key GLOB 'compact:*'
          AND json_extract(payload_json,'$.phase') IN
              ('dispatched','response','paired','invalidated');
        DELETE FROM model_context_observations WHERE privacy_generation !=
        NEW.privacy_generation;
    END;
CREATE TRIGGER context_observation_privacy_initial
    AFTER INSERT ON execution_trace_state
    BEGIN
        UPDATE model_context_observations
        SET actor_id='', read_scope='', source_work_id=NULL, source_event_id=NULL,
            payload_json='{"phase":"invalidated"}',
            summary_view_key=NULL, privacy_generation=NEW.privacy_generation
        WHERE privacy_generation != NEW.privacy_generation
          AND source_key GLOB 'compact:*'
          AND json_extract(payload_json,'$.phase') IN
              ('dispatched','response','paired','invalidated');
        DELETE FROM model_context_observations WHERE privacy_generation !=
        NEW.privacy_generation;
    END;
INSERT INTO alembic_version VALUES('0187');
