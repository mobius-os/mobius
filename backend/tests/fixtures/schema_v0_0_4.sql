-- The schema and migration ledger of a new database made by Möbius v0.0.4
-- (tag commit 06b09e3746399542dce4f053a63c7a6d81ed3fbb), the upgrade floor
-- (backend/app/data_floor.py). Made by running that commit's own boot
-- (app.main._init_db) on an empty file and writing out every schema object
-- in creation order, without SQLite's FTS5 shadow tables, then the ledger.
-- Frozen upgrade input: never regenerate it from current code, which would
-- hide a missing migration behind create_all. Replace it only when the
-- floor is raised (COMPATIBILITY.md, "Raising the upgrade floor").
BEGIN TRANSACTION;
CREATE TABLE owner (
	id INTEGER NOT NULL, 
	username VARCHAR(64) NOT NULL, 
	hashed_password VARCHAR(255) NOT NULL, 
	sso_subject VARCHAR(128), 
	sso_email VARCHAR(320), 
	auth_mode VARCHAR(16) DEFAULT 'local' NOT NULL, 
	provider VARCHAR(32) NOT NULL, 
	auto_resume_on_limit_default BOOLEAN DEFAULT 0 NOT NULL, 
	model_prefs_json JSON, 
	walkthrough_completed_at DATETIME, 
	timezone VARCHAR(64), 
	token_epoch INTEGER NOT NULL, 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	UNIQUE (username)
);
CREATE TABLE system_prompt_snapshots (
	id VARCHAR(64) NOT NULL, 
	content TEXT NOT NULL, 
	created_at DATETIME, 
	PRIMARY KEY (id)
);
CREATE TABLE delegation_questions (
	id VARCHAR(64) NOT NULL, 
	delegation_id VARCHAR(64) NOT NULL, 
	child_chat_id VARCHAR(64) NOT NULL, 
	root_run_id VARCHAR(64) NOT NULL, 
	asking_run_id VARCHAR(64) NOT NULL, 
	answer_run_id VARCHAR(64) NOT NULL, 
	question TEXT NOT NULL, 
	options_json JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (asking_run_id), 
	UNIQUE (answer_run_id)
);
CREATE INDEX ix_delegation_questions_delegation_id ON delegation_questions (delegation_id);
CREATE TABLE platform_boot_snapshots (
	boot_id VARCHAR(160) NOT NULL, 
	source_kind VARCHAR(32) NOT NULL, 
	source_sha VARCHAR(64), 
	loaded_files_json JSON NOT NULL, 
	service_ready BOOLEAN NOT NULL, 
	captured_at DATETIME NOT NULL, 
	PRIMARY KEY (boot_id)
);
CREATE TABLE provider_availability (
	provider VARCHAR(32) NOT NULL, 
	limited_until DATETIME, 
	unavailable_reason VARCHAR(32), 
	updated_at DATETIME, 
	PRIMARY KEY (provider)
);
CREATE TABLE owner_grants (
	id INTEGER NOT NULL, 
	owner_epoch INTEGER NOT NULL, 
	app_id INTEGER NOT NULL, 
	app_nonce VARCHAR(64) NOT NULL, 
	action VARCHAR(32) NOT NULL, 
	binding_sha256 VARCHAR(64) NOT NULL, 
	seen_sha256 VARCHAR(64) NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	consumed_at DATETIME, 
	consumed_by VARCHAR(160), 
	PRIMARY KEY (id)
);
CREATE INDEX ix_owner_grants_expires_at ON owner_grants (expires_at);
CREATE INDEX ix_owner_grants_binding ON owner_grants (app_id, action, binding_sha256);
CREATE TABLE apps (
	id INTEGER NOT NULL, 
	name VARCHAR(128) NOT NULL, 
	description TEXT NOT NULL, 
	jsx_source TEXT NOT NULL, 
	compiled_path VARCHAR(512) NOT NULL, 
	slug VARCHAR(128) NOT NULL, 
	token_nonce VARCHAR(32), 
	install_id VARCHAR(32), 
	manifest_url VARCHAR(1024), 
	package_id VARCHAR(128), 
	source_identity VARCHAR(256), 
	service_id VARCHAR(128), 
	published_manifest_url VARCHAR(1024), 
	public_name VARCHAR(255), 
	public_bundle_path VARCHAR(512), 
	public_bundle_digest VARCHAR(64), 
	public_source_commit VARCHAR(64), 
	public_access_contract JSON, 
	public_access_digest VARCHAR(64), 
	public_token_nonce VARCHAR(32), 
	public_published_at DATETIME, 
	deleted_at DATETIME, 
	version VARCHAR(32), 
	theme_color VARCHAR(16), 
	background_color VARCHAR(16), 
	display VARCHAR(16), 
	icon_png BLOB, 
	icon_override_png BLOB, 
	source_dir VARCHAR(512) NOT NULL, 
	chat_id VARCHAR(64), 
	pinned_at DATETIME, 
	cross_app_access VARCHAR(16) NOT NULL, 
	share_with_apps VARCHAR(16) NOT NULL, 
	manage_apps BOOLEAN NOT NULL, 
	manage_skills BOOLEAN NOT NULL, 
	github_access BOOLEAN NOT NULL, 
	github_connect BOOLEAN NOT NULL, 
	filesystem_access BOOLEAN NOT NULL, 
	connections_manage BOOLEAN NOT NULL, 
	connect_manage BOOLEAN NOT NULL, 
	offline_capable BOOLEAN NOT NULL, 
	embeds_agent BOOLEAN NOT NULL, 
	shell_shortcuts BOOLEAN NOT NULL, 
	chat_log_access VARCHAR(24) NOT NULL, 
	upstream_commit VARCHAR(64), 
	source_commit VARCHAR(64), 
	runtime_revision VARCHAR(64), 
	conflict_resolver_chat_id VARCHAR(64), 
	conflict_resolver_upstream_commit VARCHAR(64), 
	upstream_jsx_sha VARCHAR(64), 
	offline_contract JSON, 
	system_prompt_file VARCHAR(255), 
	system_app BOOLEAN NOT NULL, 
	capability_contract JSON, 
	accepted_consent JSON, 
	project_templates_json JSON, 
	runtime_models JSON, 
	created_at DATETIME, 
	updated_at DATETIME, icon_ownership_split BOOLEAN NOT NULL DEFAULT FALSE, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_apps_slug_nonempty CHECK (length(trim(slug)) > 0), 
	CONSTRAINT ck_apps_source_dir_nonempty CHECK (length(trim(source_dir)) > 0)
);
CREATE INDEX ix_apps_source_identity ON apps (source_identity);
CREATE UNIQUE INDEX ix_apps_service_id ON apps (service_id);
CREATE INDEX ix_apps_id ON apps (id);
CREATE INDEX ix_apps_manifest_url ON apps (manifest_url);
CREATE UNIQUE INDEX ix_apps_slug ON apps (slug);
CREATE UNIQUE INDEX ix_apps_source_dir ON apps (source_dir);
CREATE UNIQUE INDEX ix_apps_package_id ON apps (package_id);
CREATE UNIQUE INDEX ix_apps_install_id ON apps (install_id);
CREATE TABLE app_tool_revisions (
	id INTEGER NOT NULL, 
	app_id INTEGER NOT NULL, 
	revision INTEGER NOT NULL, 
	digest VARCHAR(64) NOT NULL, 
	app_slug VARCHAR(128) NOT NULL, 
	app_version VARCHAR(32), 
	source_commit VARCHAR(64), 
	tools JSON NOT NULL, 
	changes JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_app_tool_revision UNIQUE (app_id, revision)
);
CREATE INDEX ix_app_tool_revisions_app_id ON app_tool_revisions (app_id);
CREATE TABLE default_pin_initialization (
	id VARCHAR(32) NOT NULL, 
	initialized_at DATETIME, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE agent_coordination_note_bodies (
	id VARCHAR(64) NOT NULL, 
	body TEXT NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE TABLE agent_relay_grants (
	id VARCHAR(64) NOT NULL, 
	host VARCHAR(253) NOT NULL, 
	remote_project_id VARCHAR(64) NOT NULL, 
	invite_id VARCHAR(64), 
	secret_hash VARCHAR(64) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id)
);
CREATE UNIQUE INDEX ix_agent_relay_grants_secret_hash ON agent_relay_grants (secret_hash);
CREATE TABLE received_project_invites (
	id VARCHAR(64) NOT NULL, 
	delivery_key VARCHAR(64) NOT NULL, 
	from_handle VARCHAR(32) NOT NULL, 
	from_host VARCHAR(253) NOT NULL, 
	project_name VARCHAR(256) NOT NULL, 
	project_type VARCHAR(128), 
	role VARCHAR(16) NOT NULL, 
	invite_secret_sealed TEXT, 
	redeem_key_sealed TEXT, 
	received_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	responded_at DATETIME, 
	remote_project_id VARCHAR(64), 
	access_token_sealed TEXT, 
	access_expires_at DATETIME, 
	remote_project BOOLEAN DEFAULT 0 NOT NULL, live_copy BOOLEAN NOT NULL DEFAULT 0, 
	PRIMARY KEY (id)
);
CREATE INDEX ix_received_project_invites_status ON received_project_invites (status);
CREATE UNIQUE INDEX ix_received_project_invites_delivery_key ON received_project_invites (delivery_key);
CREATE TABLE app_source_reviews (
	source_dir VARCHAR(512) NOT NULL, 
	changed_at DATETIME NOT NULL, 
	PRIMARY KEY (source_dir)
);
CREATE TABLE connectors (
	id INTEGER NOT NULL, 
	capability_id VARCHAR(64) NOT NULL, 
	slug VARCHAR(64) NOT NULL, 
	name VARCHAR(128) NOT NULL, 
	url VARCHAR(2048) NOT NULL, 
	auth_header VARCHAR(64), 
	auth_value_encrypted TEXT, 
	enabled BOOLEAN DEFAULT 1 NOT NULL, 
	tools_json JSON NOT NULL, 
	est_tokens INTEGER DEFAULT '0' NOT NULL, 
	status VARCHAR(16) DEFAULT 'ok' NOT NULL, 
	status_detail TEXT, 
	created_at DATETIME, 
	last_checked_at DATETIME, 
	PRIMARY KEY (id)
);
CREATE UNIQUE INDEX ix_connectors_capability_id ON connectors (capability_id);
CREATE INDEX ix_connectors_id ON connectors (id);
CREATE UNIQUE INDEX ix_connectors_slug ON connectors (slug);
CREATE TABLE oauth_client_registrations (
	issuer VARCHAR(512) NOT NULL, 
	mode VARCHAR(16) NOT NULL, 
	client_id VARCHAR(512) NOT NULL, 
	client_secret_encrypted TEXT, 
	registered_at DATETIME, 
	PRIMARY KEY (issuer)
);
CREATE TABLE credits_adoptions (
	package_id VARCHAR(128) NOT NULL, 
	install_id VARCHAR(32) NOT NULL, 
	PRIMARY KEY (package_id, install_id)
);
CREATE TABLE credits_stable_installations (
	install_id VARCHAR(32) NOT NULL, 
	app_id INTEGER NOT NULL, 
	PRIMARY KEY (install_id)
);
CREATE TABLE shell_install_pass_grants (
	id INTEGER NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	owner_id INTEGER NOT NULL, 
	owner_epoch INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	consumed_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES owner (id)
);
CREATE INDEX ix_shell_install_pass_grants_owner_id ON shell_install_pass_grants (owner_id);
CREATE INDEX ix_shell_install_pass_grants_consumed_at ON shell_install_pass_grants (consumed_at);
CREATE INDEX ix_shell_install_pass_grants_expires_at ON shell_install_pass_grants (expires_at);
CREATE UNIQUE INDEX ix_shell_install_pass_grants_token_hash ON shell_install_pass_grants (token_hash);
CREATE TABLE identity_link_attempts (
	owner_id INTEGER NOT NULL, 
	attempt_id VARCHAR(64) NOT NULL, 
	state_digest VARCHAR(64) NOT NULL, 
	verifier_encrypted TEXT NOT NULL, 
	expires_at DATETIME NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (owner_id), 
	FOREIGN KEY(owner_id) REFERENCES owner (id) ON DELETE CASCADE
);
CREATE INDEX ix_identity_link_attempts_expires_at ON identity_link_attempts (expires_at);
CREATE UNIQUE INDEX ix_identity_link_attempts_attempt_id ON identity_link_attempts (attempt_id);
CREATE TABLE identity_account_links (
	owner_id INTEGER NOT NULL, 
	access_token_encrypted TEXT NOT NULL, 
	scopes_json JSON NOT NULL, 
	linked_at DATETIME NOT NULL, 
	PRIMARY KEY (owner_id), 
	FOREIGN KEY(owner_id) REFERENCES owner (id) ON DELETE CASCADE
);
CREATE TABLE chats (
	id VARCHAR(64) NOT NULL, 
	title VARCHAR(256) NOT NULL, 
	title_locked BOOLEAN NOT NULL, 
	has_messages BOOLEAN DEFAULT 0 NOT NULL, 
	owner_block_run_id VARCHAR(64), 
	owner_requests_version INTEGER DEFAULT 0 NOT NULL, 
	active_assistant_message_id VARCHAR(128), 
	pending_question_id VARCHAR(64), 
	pending_messages JSON NOT NULL, 
	pending_revision INTEGER DEFAULT '0' NOT NULL, 
	agent_access JSON, 
	uploads JSON NOT NULL, 
	deleted_at DATETIME, 
	session_id VARCHAR(128), 
	provider VARCHAR(32) NOT NULL, 
	agent_settings_json JSON, 
	branch_origin JSON, 
	room_start JSON, 
	system_prompt_snapshot_id VARCHAR(64), 
	auto_resume_on_limit BOOLEAN DEFAULT 0 NOT NULL, 
	auto_resume_on_restart BOOLEAN DEFAULT 1 NOT NULL, 
	dismissed_goal_id VARCHAR(64), 
	pinned_at DATETIME, 
	archived_at DATETIME, 
	created_by_app_id INTEGER, 
	project_id VARCHAR(64), 
	created_at DATETIME, 
	updated_at DATETIME, 
	activity_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(created_by_app_id) REFERENCES apps (id)
);
CREATE INDEX ix_chats_pending_queue ON chats (id) WHERE deleted_at IS NULL AND CAST(pending_messages AS TEXT) != '[]';
CREATE INDEX ix_chats_prompt_unsnapshotted ON chats (created_at, id) WHERE system_prompt_snapshot_id IS NULL;
CREATE INDEX ix_chats_project_id ON chats (project_id);
CREATE TABLE install_pass_grants (
	id INTEGER NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	app_id INTEGER NOT NULL, 
	owner_epoch INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	consumed_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(app_id) REFERENCES apps (id)
);
CREATE INDEX ix_install_pass_grants_consumed_at ON install_pass_grants (consumed_at);
CREATE UNIQUE INDEX ix_install_pass_grants_token_hash ON install_pass_grants (token_hash);
CREATE INDEX ix_install_pass_grants_expires_at ON install_pass_grants (expires_at);
CREATE INDEX ix_install_pass_grants_app_id ON install_pass_grants (app_id);
CREATE TABLE mobius_login_handoff_grants (
	id INTEGER NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	owner_id INTEGER NOT NULL, 
	owner_epoch INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	consumed_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES owner (id)
);
CREATE INDEX ix_mobius_login_handoff_grants_expires_at ON mobius_login_handoff_grants (expires_at);
CREATE INDEX ix_mobius_login_handoff_grants_consumed_at ON mobius_login_handoff_grants (consumed_at);
CREATE UNIQUE INDEX ix_mobius_login_handoff_grants_token_hash ON mobius_login_handoff_grants (token_hash);
CREATE INDEX ix_mobius_login_handoff_grants_owner_id ON mobius_login_handoff_grants (owner_id);
CREATE TABLE app_service_aliases (
	service_id VARCHAR(128) NOT NULL, 
	app_id INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (service_id), 
	FOREIGN KEY(app_id) REFERENCES apps (id) ON DELETE CASCADE
);
CREATE INDEX ix_app_service_aliases_app_id ON app_service_aliases (app_id);
CREATE TABLE agent_relay_tickets (
	id VARCHAR(64) NOT NULL, 
	grant_id VARCHAR(64) NOT NULL, 
	run VARCHAR(64) NOT NULL, 
	provider VARCHAR(16) NOT NULL, 
	requests INTEGER DEFAULT '0' NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(grant_id) REFERENCES agent_relay_grants (id) ON DELETE CASCADE
);
CREATE INDEX ix_agent_relay_tickets_grant_id ON agent_relay_tickets (grant_id);
CREATE TABLE agent_relay_chats (
	grant_id VARCHAR(64) NOT NULL, 
	chat_id VARCHAR(64) NOT NULL, 
	acted_at DATETIME NOT NULL, 
	PRIMARY KEY (grant_id, chat_id), 
	FOREIGN KEY(grant_id) REFERENCES agent_relay_grants (id) ON DELETE CASCADE
);
CREATE TABLE app_activity_state (
	app_id INTEGER NOT NULL, 
	activity_at DATETIME NOT NULL, 
	activity_version INTEGER DEFAULT '1' NOT NULL, 
	unseen BOOLEAN DEFAULT 1 NOT NULL, 
	PRIMARY KEY (app_id), 
	FOREIGN KEY(app_id) REFERENCES apps (id)
);
CREATE TABLE app_badge_state (
	app_id INTEGER NOT NULL, 
	count INTEGER NOT NULL, 
	revision INTEGER, 
	kind VARCHAR DEFAULT 'unread' NOT NULL, 
	PRIMARY KEY (app_id), 
	FOREIGN KEY(app_id) REFERENCES apps (id)
);
CREATE TABLE app_recency_state (
	app_id INTEGER NOT NULL, 
	last_opened_at DATETIME NOT NULL, 
	PRIMARY KEY (app_id), 
	FOREIGN KEY(app_id) REFERENCES apps (id)
);
CREATE TABLE app_chat_scope_starts (
	app_id INTEGER NOT NULL, 
	scope VARCHAR(160) NOT NULL, 
	chat_id VARCHAR(64), 
	cancelled_at DATETIME, 
	admitted_at DATETIME, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (app_id, scope), 
	CONSTRAINT ck_app_chat_scope_starts_outcome CHECK (chat_id IS NOT NULL OR cancelled_at IS NOT NULL), 
	CONSTRAINT ck_app_chat_scope_starts_admitted CHECK (admitted_at IS NULL OR (chat_id IS NOT NULL AND cancelled_at IS NULL)), 
	FOREIGN KEY(app_id) REFERENCES apps (id)
);
CREATE TABLE push_subscriptions (
	id VARCHAR(64) NOT NULL, 
	owner_id INTEGER NOT NULL, 
	endpoint TEXT NOT NULL, 
	p256dh TEXT NOT NULL, 
	auth TEXT NOT NULL, 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES owner (id), 
	UNIQUE (endpoint)
);
CREATE TABLE push_devices (
	id VARCHAR(64) NOT NULL, 
	owner_id INTEGER NOT NULL, 
	token TEXT NOT NULL, 
	registered_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES owner (id) ON DELETE CASCADE, 
	UNIQUE (token)
);
CREATE INDEX ix_push_devices_owner_id ON push_devices (owner_id);
CREATE TABLE notification_channels (
	id VARCHAR(64) NOT NULL, 
	owner_id INTEGER NOT NULL, 
	kind VARCHAR(16) NOT NULL, 
	label VARCHAR(80) NOT NULL, 
	url_encrypted TEXT NOT NULL, 
	url_hint VARCHAR(200) NOT NULL, 
	app_ids JSON, 
	include_body BOOLEAN NOT NULL, 
	copy_notifications BOOLEAN NOT NULL, 
	accept_posts BOOLEAN NOT NULL, 
	created_at DATETIME NOT NULL, 
	last_sent_at DATETIME, 
	last_error VARCHAR(300), 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES owner (id) ON DELETE CASCADE
);
CREATE INDEX ix_notification_channels_owner_id ON notification_channels (owner_id);
CREATE TABLE notifications (
	id VARCHAR(64) NOT NULL, 
	owner_id INTEGER NOT NULL, 
	source_type VARCHAR(16) NOT NULL, 
	source_id VARCHAR(64), 
	title VARCHAR(256) NOT NULL, 
	body TEXT, 
	icon TEXT, 
	target TEXT, 
	actions JSON, 
	sent_at DATETIME, 
	clicked_at DATETIME, 
	read_at DATETIME, 
	seen_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES owner (id)
);
CREATE TABLE connector_oauth (
	connector_id INTEGER NOT NULL, 
	resource VARCHAR(2048) NOT NULL, 
	issuer VARCHAR(512) NOT NULL, 
	authorization_endpoint VARCHAR(2048) NOT NULL, 
	token_endpoint VARCHAR(2048) NOT NULL, 
	registration_endpoint VARCHAR(2048), 
	revocation_endpoint VARCHAR(2048), 
	scopes_advertised JSON NOT NULL, 
	access_token_encrypted TEXT, 
	refresh_token_encrypted TEXT, 
	access_expires_at DATETIME, 
	scopes_granted JSON NOT NULL, 
	connected_at DATETIME, 
	auth_mode VARCHAR(16) DEFAULT 'browser' NOT NULL, 
	client_id VARCHAR(512), 
	client_secret_encrypted TEXT, 
	user_project VARCHAR(256), 
	PRIMARY KEY (connector_id), 
	FOREIGN KEY(connector_id) REFERENCES connectors (id) ON DELETE CASCADE
);
CREATE TABLE reviewer_automation_grants (
	app_id INTEGER NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	repositories_json JSON NOT NULL, 
	guide_hash VARCHAR(64) NOT NULL, 
	max_rounds_per_pr INTEGER NOT NULL, 
	daily_post_ceiling INTEGER NOT NULL, 
	daily_window VARCHAR(10), 
	daily_posts_used INTEGER NOT NULL, 
	rounds_json JSON NOT NULL, 
	granted_at DATETIME, 
	updated_at DATETIME, 
	PRIMARY KEY (app_id), 
	FOREIGN KEY(app_id) REFERENCES apps (id)
);
CREATE TABLE reviewer_automation_posts (
	app_id INTEGER NOT NULL, 
	identity VARCHAR(64) NOT NULL, 
	repository VARCHAR(256) NOT NULL, 
	pr_number INTEGER NOT NULL, 
	head_sha VARCHAR(64) NOT NULL, 
	base_sha VARCHAR(64) NOT NULL, 
	guide_hash VARCHAR(64) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	github_url VARCHAR(1024), 
	error VARCHAR(500), 
	claimed_at DATETIME, 
	posted_at DATETIME, 
	PRIMARY KEY (app_id, identity), 
	FOREIGN KEY(app_id) REFERENCES apps (id)
);
CREATE TABLE contribution_direct_merge_attempts (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	work_key VARCHAR(256) NOT NULL, 
	state VARCHAR(16) NOT NULL, 
	armed_at VARCHAR(32) NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_direct_merge_attempt_key UNIQUE (owner_id, work_key), 
	FOREIGN KEY(owner_id) REFERENCES owner (id)
);
CREATE TABLE location_positions (
	id INTEGER NOT NULL, 
	owner_id INTEGER NOT NULL, 
	device_id VARCHAR(128) DEFAULT '' NOT NULL, 
	device_timestamp_ms INTEGER NOT NULL, 
	latitude FLOAT NOT NULL, 
	longitude FLOAT NOT NULL, 
	accuracy FLOAT, 
	altitude FLOAT, 
	speed FLOAT, 
	heading FLOAT, 
	received_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_location_owner_device_ts UNIQUE (owner_id, device_id, device_timestamp_ms), 
	FOREIGN KEY(owner_id) REFERENCES owner (id)
);
CREATE INDEX ix_location_owner_ts ON location_positions (owner_id, device_timestamp_ms);
CREATE TABLE location_tracking_devices (
	owner_id INTEGER NOT NULL, 
	device_id VARCHAR(128) NOT NULL, 
	enabled BOOLEAN DEFAULT 0 NOT NULL, 
	options_json JSON NOT NULL, 
	reported_at_ms INTEGER NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (owner_id, device_id), 
	FOREIGN KEY(owner_id) REFERENCES owner (id)
);
CREATE TABLE browser_access_grants (
	id VARCHAR(64) NOT NULL, 
	owner_id INTEGER NOT NULL, 
	label VARCHAR(128) NOT NULL, 
	epoch INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	revoked_at DATETIME, 
	kind VARCHAR(16) NOT NULL, 
	issuer VARCHAR(255), 
	subject VARCHAR(128), 
	recipient_handle VARCHAR(128), 
	origin VARCHAR(255), 
	remote_status VARCHAR(24), 
	grantor_binding VARCHAR(128), 
	full_access BOOLEAN DEFAULT 0 NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(owner_id) REFERENCES owner (id)
);
CREATE INDEX ix_browser_access_grants_owner_id ON browser_access_grants (owner_id);
CREATE TABLE saved_secure_inputs (
	request_id VARCHAR(64) NOT NULL, 
	chat_id VARCHAR(64) NOT NULL, 
	command_json JSON NOT NULL, 
	cwd TEXT NOT NULL, 
	action VARCHAR(32) NOT NULL, 
	status VARCHAR(24) NOT NULL, 
	outcome VARCHAR(320), 
	settlement_json JSON, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (request_id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE
);
CREATE INDEX ix_saved_secure_inputs_status ON saved_secure_inputs (status);
CREATE INDEX ix_saved_secure_inputs_chat_id ON saved_secure_inputs (chat_id);
CREATE TABLE chat_live_assistants (
	chat_id VARCHAR(64) NOT NULL, 
	snapshot JSON, 
	PRIMARY KEY (chat_id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE
);
CREATE TABLE chat_compaction_drafts (
	id VARCHAR(64) NOT NULL, 
	chat_id VARCHAR(64) NOT NULL, 
	state JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE
);
CREATE INDEX ix_chat_compaction_drafts_chat_id ON chat_compaction_drafts (chat_id);
CREATE TABLE chat_goals (
	id VARCHAR(64) NOT NULL, 
	chat_id VARCHAR(36) NOT NULL, 
	objective TEXT NOT NULL, 
	status VARCHAR(16) DEFAULT 'open' NOT NULL, 
	plan_json JSON, 
	hold_json JSON, 
	revision INTEGER DEFAULT '0' NOT NULL, 
	checkpoint TEXT, 
	next_action TEXT, 
	result TEXT, 
	completion_run_id VARCHAR(64), 
	created_at DATETIME NOT NULL, 
	completed_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE
);
CREATE INDEX ix_chat_goals_chat_id ON chat_goals (chat_id);
CREATE INDEX ix_chat_goals_completion_run_id ON chat_goals (completion_run_id);
CREATE TABLE chat_runs (
	id VARCHAR(64) NOT NULL, 
	root_run_id VARCHAR(64), 
	chat_id VARCHAR(64) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	provider_execution_admitted BOOLEAN, 
	admitted_wait_results_json JSON, 
	admitted_dependency_results_json JSON, 
	owner_superseded_by_run_id VARCHAR(64), 
	browser_grant_id VARCHAR(64), 
	peer_message_through_created_at DATETIME, 
	peer_message_through_id VARCHAR(64), 
	peer_message_delivery_pending BOOLEAN, 
	activity_delivery_json JSON, 
	continuation_json JSON, 
	note_recovery_attempted BOOLEAN DEFAULT '0' NOT NULL, 
	owner_input_at DATETIME, 
	provider VARCHAR(32), 
	goal_objective TEXT, 
	goal_id VARCHAR(64), 
	initiated_by_app_id INTEGER, 
	cost_usd FLOAT, 
	provider_session_id VARCHAR(128), 
	input_tokens INTEGER, 
	output_tokens INTEGER, 
	cache_read_input_tokens INTEGER, 
	cache_creation_input_tokens INTEGER, 
	reasoning_output_tokens INTEGER, 
	total_tokens INTEGER, 
	model_context_window INTEGER, 
	usage_json JSON, 
	started_at DATETIME, 
	ended_at DATETIME, 
	parked_until DATETIME, 
	park_reason VARCHAR(32), 
	end_reason VARCHAR(32), 
	restart_nonce VARCHAR(128), goal_plan_json JSON NULL, goal_plan_revision INTEGER NOT NULL DEFAULT 0, goal_plan_revision_at_admission INTEGER NULL, progress_expires_at TIMESTAMP NULL, delivered_message_count INTEGER NULL, delivered_prefix_hash VARCHAR(64) NULL, browser_grant_epoch INTEGER, 
	PRIMARY KEY (id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id), 
	FOREIGN KEY(initiated_by_app_id) REFERENCES apps (id)
);
CREATE INDEX ix_chat_runs_root_run_id ON chat_runs (root_run_id);
CREATE INDEX ix_chat_runs_chat_id ON chat_runs (chat_id);
CREATE INDEX ix_chat_runs_lifecycle_snapshot ON chat_runs (id, chat_id, provider, status, started_at, ended_at);
CREATE INDEX ix_chat_runs_browser_grant_id ON chat_runs (browser_grant_id);
CREATE INDEX ix_chat_runs_ended_at ON chat_runs (ended_at);
CREATE INDEX ix_chat_runs_goal_id ON chat_runs (goal_id);
CREATE INDEX ix_chat_runs_status ON chat_runs (status);
CREATE TABLE chat_failure_activity (
	chat_id VARCHAR(64) NOT NULL, 
	run_id VARCHAR(64) NOT NULL, 
	failed_at DATETIME NOT NULL, 
	activity_version INTEGER DEFAULT '1' NOT NULL, 
	unseen BOOLEAN DEFAULT 1 NOT NULL, 
	PRIMARY KEY (chat_id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE
);
CREATE TABLE delegations (
	id VARCHAR(64) NOT NULL, 
	app_id INTEGER, 
	parent_chat_id VARCHAR(64) NOT NULL, 
	parent_root_run_id VARCHAR(64) NOT NULL, 
	goal_id VARCHAR(64), 
	browser_grant_id VARCHAR(64), 
	task_key VARCHAR(128) NOT NULL, 
	goal_task_id VARCHAR(128), 
	child_chat_id VARCHAR(64) NOT NULL, 
	provider VARCHAR(32) NOT NULL, 
	model VARCHAR(256), 
	effort VARCHAR(32), 
	scope VARCHAR(16) NOT NULL, 
	cwd VARCHAR(1024) NOT NULL, 
	prompt_sha256 VARCHAR(64) NOT NULL, 
	startup_prompt TEXT, 
	created_at DATETIME NOT NULL, 
	cancelled_at DATETIME, 
	interrupted_at DATETIME, 
	notify_parent_on_complete BOOLEAN NOT NULL, 
	delivered_run_id VARCHAR(64), 
	incorporated_run_id VARCHAR(64), 
	stop_boundary_run_id VARCHAR(64), 
	stop_resume_question_id VARCHAR(64), 
	source_work_id VARCHAR(64), 
	source_work_intent VARCHAR(32), 
	source_work_context_app_id INTEGER, 
	source_work_envelope JSON, 
	source_work_status VARCHAR(32), 
	source_work_result TEXT, 
	source_work_active_chat_id VARCHAR(64), parent_woken_at DATETIME NULL, result_incorporated_at DATETIME NULL, browser_grant_epoch INTEGER, 
	PRIMARY KEY (id), 
	FOREIGN KEY(app_id) REFERENCES apps (id), 
	FOREIGN KEY(parent_chat_id) REFERENCES chats (id), 
	FOREIGN KEY(child_chat_id) REFERENCES chats (id), 
	FOREIGN KEY(source_work_context_app_id) REFERENCES apps (id)
);
CREATE INDEX ix_delegations_source_work_context_app_id ON delegations (source_work_context_app_id);
CREATE UNIQUE INDEX ix_delegations_source_work_active_chat_id ON delegations (source_work_active_chat_id);
CREATE INDEX ix_delegations_parent_root_run_id ON delegations (parent_root_run_id);
CREATE UNIQUE INDEX uq_delegations_no_goal_root_task ON delegations (parent_root_run_id, task_key) WHERE goal_id IS NULL;
CREATE UNIQUE INDEX uq_delegations_goal_root_task ON delegations (parent_root_run_id, goal_id, task_key) WHERE goal_id IS NOT NULL;
CREATE UNIQUE INDEX ix_delegations_child_chat_id ON delegations (child_chat_id);
CREATE INDEX ix_delegations_goal_id ON delegations (goal_id);
CREATE UNIQUE INDEX ix_delegations_source_work_id ON delegations (source_work_id);
CREATE INDEX ix_delegations_parent_chat_id ON delegations (parent_chat_id);
CREATE INDEX ix_delegations_app_id ON delegations (app_id);
CREATE INDEX ix_delegations_browser_grant_id ON delegations (browser_grant_id);
CREATE TABLE chat_waits (
	id VARCHAR(64) NOT NULL, 
	chat_id VARCHAR(64) NOT NULL, 
	created_by_run_id VARCHAR(64), 
	description VARCHAR(500) NOT NULL, 
	condition_owner VARCHAR(160), 
	kind VARCHAR(32) NOT NULL, 
	command TEXT, 
	condition_json JSON, 
	root_run_id VARCHAR(64), 
	goal_id VARCHAR(64), 
	linked_question_id VARCHAR(64), 
	action_approved_at DATETIME, 
	due_at DATETIME, 
	interval_secs INTEGER NOT NULL, 
	deadline_at DATETIME NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	next_check_at DATETIME NOT NULL, 
	checks_count INTEGER NOT NULL, 
	last_exit_code INTEGER, 
	last_output TEXT, 
	last_checked_at DATETIME, 
	met_at DATETIME, 
	cancelled_at DATETIME, 
	resume_delivered_at DATETIME, 
	result_disposition VARCHAR(32), 
	result_disposed_at DATETIME, 
	received_run_id VARCHAR(64), 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id)
);
CREATE INDEX ix_chat_waits_goal_id ON chat_waits (goal_id);
CREATE INDEX ix_chat_waits_status ON chat_waits (status);
CREATE INDEX ix_chat_waits_next_check_at ON chat_waits (next_check_at);
CREATE UNIQUE INDEX ix_chat_waits_linked_question_id ON chat_waits (linked_question_id);
CREATE INDEX ix_chat_waits_chat_id ON chat_waits (chat_id);
CREATE INDEX ix_chat_waits_root_run_id ON chat_waits (root_run_id);
CREATE TABLE chat_session_links (
	provider VARCHAR(32) NOT NULL, 
	session_id VARCHAR(128) NOT NULL, 
	chat_id VARCHAR(64) NOT NULL, 
	first_seen_at DATETIME, 
	last_seen_at DATETIME, 
	resume_retired_at DATETIME, 
	PRIMARY KEY (provider, session_id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id)
);
CREATE INDEX ix_chat_session_links_chat_id ON chat_session_links (chat_id);
CREATE TABLE chat_run_updates (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	chat_id VARCHAR(64) NOT NULL, 
	chat_run_id VARCHAR(64) NOT NULL, 
	provider VARCHAR(32), 
	status VARCHAR(16) NOT NULL, 
	started_at DATETIME, 
	ended_at DATETIME, 
	observed_at DATETIME NOT NULL, 
	FOREIGN KEY(chat_id) REFERENCES chats (id)
);
CREATE INDEX ix_chat_run_updates_chat_id ON chat_run_updates (chat_id);
CREATE INDEX ix_chat_run_updates_chat_run_id ON chat_run_updates (chat_run_id);
CREATE TABLE projects (
	id VARCHAR(64) NOT NULL, 
	name VARCHAR(256) NOT NULL, 
	color VARCHAR(7), 
	project_type VARCHAR(128) NOT NULL, 
	root_path VARCHAR(1024) NOT NULL, 
	chat_id VARCHAR(64), 
	source_app_id INTEGER, 
	template_snapshot_json JSON NOT NULL, 
	artifacts_json JSON, 
	trusted_at DATETIME, 
	github_repository VARCHAR(256), 
	deleted_at DATETIME, 
	created_at DATETIME, 
	updated_at DATETIME, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_projects_chat_id UNIQUE (chat_id), 
	UNIQUE (root_path), 
	FOREIGN KEY(chat_id) REFERENCES chats (id), 
	FOREIGN KEY(source_app_id) REFERENCES apps (id) ON DELETE SET NULL
);
CREATE UNIQUE INDEX ix_projects_chat_id ON projects (chat_id);
CREATE INDEX ix_projects_source_app_id ON projects (source_app_id);
CREATE TABLE agent_coordination_messages (
	id VARCHAR(64) NOT NULL, 
	room_kind VARCHAR(16) NOT NULL, 
	room_id VARCHAR(64) NOT NULL, 
	from_chat_id VARCHAR(64) NOT NULL, 
	from_run_id VARCHAR(64), 
	send_id VARCHAR(64), 
	send_target_key VARCHAR(64), 
	to_chat_id VARCHAR(64), 
	kind VARCHAR(16) DEFAULT 'note' NOT NULL, 
	delivery VARCHAR(16) DEFAULT 'next_turn' NOT NULL, 
	body TEXT NOT NULL, 
	body_id VARCHAR(64), 
	audience_project_id VARCHAR(64), 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_agent_coordination_run_send_target UNIQUE (from_run_id, send_id, send_target_key), 
	FOREIGN KEY(from_chat_id) REFERENCES chats (id), 
	FOREIGN KEY(to_chat_id) REFERENCES chats (id)
);
CREATE INDEX ix_agent_coordination_messages_send_id ON agent_coordination_messages (send_id);
CREATE INDEX ix_agent_coordination_messages_to_chat_id ON agent_coordination_messages (to_chat_id);
CREATE INDEX ix_agent_coordination_messages_body_id ON agent_coordination_messages (body_id);
CREATE INDEX ix_agent_coordination_room_created ON agent_coordination_messages (room_kind, room_id, created_at, id);
CREATE INDEX ix_agent_coordination_messages_from_chat_id ON agent_coordination_messages (from_chat_id);
CREATE TABLE project_shared_chats (
	chat_id VARCHAR(64) NOT NULL, 
	shared_at DATETIME NOT NULL, 
	PRIMARY KEY (chat_id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE
);
CREATE TABLE agent_work_claims (
	id VARCHAR(64) NOT NULL, 
	acquisition_id VARCHAR(64), 
	owner_id INTEGER NOT NULL, 
	work_key VARCHAR(256) NOT NULL, 
	summary TEXT NOT NULL, 
	owner_chat_id VARCHAR(64), 
	owner_run_id VARCHAR(64) NOT NULL, 
	owner_goal_id VARCHAR(64), 
	previous_owner_chat_id VARCHAR(64), 
	takeover_reason TEXT, 
	revision INTEGER DEFAULT '1' NOT NULL, 
	notification_revision INTEGER DEFAULT '1' NOT NULL, 
	transfer_notice_revision INTEGER, 
	claimed_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	released_at DATETIME, 
	completed_at DATETIME, 
	outcome TEXT, 
	work_report JSON, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_agent_work_claim_key UNIQUE (owner_id, work_key), 
	FOREIGN KEY(owner_id) REFERENCES owner (id) ON DELETE CASCADE, 
	FOREIGN KEY(owner_chat_id) REFERENCES chats (id) ON DELETE SET NULL
);
CREATE INDEX ix_agent_work_claims_acquisition_id ON agent_work_claims (acquisition_id);
CREATE INDEX ix_agent_work_claims_owner_id ON agent_work_claims (owner_id);
CREATE INDEX ix_agent_work_claims_owner_goal_id ON agent_work_claims (owner_goal_id);
CREATE INDEX ix_agent_work_claims_owner_chat_id ON agent_work_claims (owner_chat_id);
CREATE TABLE saved_decision_cards (
	chat_id VARCHAR(64) NOT NULL, 
	question_id VARCHAR(64) NOT NULL, 
	source_goal_id VARCHAR(64), 
	family VARCHAR(16) NOT NULL, 
	summary TEXT NOT NULL, 
	outcome_json JSON, 
	resolved_at DATETIME, 
	PRIMARY KEY (chat_id, question_id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE
);
CREATE TABLE owner_input_requests (
	id VARCHAR(64) NOT NULL, 
	chat_id VARCHAR(64) NOT NULL, 
	goal_id VARCHAR(64), 
	created_by_run_id VARCHAR(64), 
	"key" VARCHAR(80) NOT NULL, 
	revision INTEGER NOT NULL, 
	spec_json JSON NOT NULL, 
	blocks_json JSON NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	answer_json JSON, 
	answered_revision INTEGER, 
	answered_by VARCHAR(32), 
	answered_at DATETIME, 
	outcome_json JSON, 
	shown_revision INTEGER, 
	shown_spec_json JSON, 
	muted_revision INTEGER, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE
);
CREATE INDEX ix_owner_input_requests_chat_status ON owner_input_requests (chat_id, status);
CREATE UNIQUE INDEX uq_owner_input_requests_open_key ON owner_input_requests (chat_id, "key") WHERE status = 'open';
CREATE TABLE goal_dependencies (
	id VARCHAR(64) NOT NULL, 
	waiting_goal_id VARCHAR(64) NOT NULL, 
	waiting_chat_id VARCHAR(64) NOT NULL, 
	created_by_run_id VARCHAR(64), 
	task_id VARCHAR(64), 
	target_kind VARCHAR(32) NOT NULL, 
	target_key VARCHAR(160) NOT NULL, 
	target_claim_id VARCHAR(64), 
	target_acquisition_id VARCHAR(64), 
	target_chat_id VARCHAR(64), 
	target_question_id VARCHAR(64), 
	outcome_json JSON, 
	resolved_at DATETIME, 
	result_disposition VARCHAR(32), 
	result_disposed_at DATETIME, 
	received_run_id VARCHAR(64), 
	withdrawn_at DATETIME, 
	owner_suppressed_at DATETIME, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_goal_dependency_target UNIQUE (waiting_goal_id, target_key), 
	FOREIGN KEY(waiting_chat_id) REFERENCES chats (id) ON DELETE CASCADE
);
CREATE INDEX ix_goal_dependencies_waiting_goal_id ON goal_dependencies (waiting_goal_id);
CREATE INDEX ix_goal_dependencies_owed ON goal_dependencies (waiting_goal_id, resolved_at, result_disposition);
CREATE UNIQUE INDEX uq_goal_dependencies_live_claim_acquisition ON goal_dependencies (waiting_goal_id, target_acquisition_id) WHERE target_kind = 'claim_acquisition' AND result_disposition IS NULL AND withdrawn_at IS NULL;
CREATE INDEX ix_goal_dependencies_waiting_chat_id ON goal_dependencies (waiting_chat_id);
CREATE INDEX ix_goal_dependencies_target_claim_id ON goal_dependencies (target_claim_id);
CREATE INDEX ix_goal_dependencies_source ON goal_dependencies (target_kind, target_acquisition_id, resolved_at);
CREATE TABLE chat_app_artifacts (
	chat_id VARCHAR(64) NOT NULL, 
	app_id INTEGER NOT NULL, 
	touched_at DATETIME NOT NULL, 
	seen_at DATETIME, 
	PRIMARY KEY (chat_id, app_id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE, 
	FOREIGN KEY(app_id) REFERENCES apps (id) ON DELETE CASCADE
);
CREATE INDEX ix_chat_app_artifacts_app_id ON chat_app_artifacts (app_id);
CREATE TABLE channel_deliveries (
	id INTEGER NOT NULL, 
	channel_id VARCHAR(64) NOT NULL, 
	sent_at DATETIME NOT NULL, 
	source VARCHAR(16) NOT NULL, 
	title VARCHAR(200) NOT NULL, 
	error VARCHAR(300), 
	PRIMARY KEY (id), 
	FOREIGN KEY(channel_id) REFERENCES notification_channels (id) ON DELETE CASCADE
);
CREATE INDEX ix_channel_deliveries_channel_id ON channel_deliveries (channel_id);
CREATE TABLE tool_outputs (
	chat_id VARCHAR(64) NOT NULL, 
	tool_use_id VARCHAR(128) NOT NULL, 
	output TEXT NOT NULL, 
	created_at DATETIME, 
	PRIMARY KEY (chat_id, tool_use_id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id)
);
CREATE INDEX ix_tool_outputs_chat_id ON tool_outputs (chat_id);
CREATE TABLE generated_files (
	chat_id VARCHAR(64) NOT NULL, 
	name VARCHAR(255) NOT NULL, 
	path VARCHAR(128) NOT NULL, 
	size INTEGER NOT NULL, 
	mime_type VARCHAR(128) NOT NULL, 
	created_at DATETIME, 
	PRIMARY KEY (chat_id, name), 
	FOREIGN KEY(chat_id) REFERENCES chats (id)
);
CREATE INDEX ix_generated_files_chat_id ON generated_files (chat_id);
CREATE TABLE thinking_traces (
	chat_id VARCHAR(64) NOT NULL, 
	thinking_id VARCHAR(128) NOT NULL, 
	content TEXT NOT NULL, 
	revision INTEGER NOT NULL, 
	complete BOOLEAN NOT NULL, 
	created_at DATETIME, 
	PRIMARY KEY (chat_id, thinking_id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id)
);
CREATE INDEX ix_thinking_traces_chat_id ON thinking_traces (chat_id);
CREATE TABLE contribution_autopilot (
	app_id INTEGER NOT NULL, 
	record_id VARCHAR(128) NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	granted_at DATETIME, 
	granted_head_sha VARCHAR(64), 
	target_repo VARCHAR(256), 
	target_pr_number INTEGER, 
	target_head_repository VARCHAR(256), 
	target_branch VARCHAR(256), 
	target_repo_path VARCHAR(1024), 
	push_mode VARCHAR(8) DEFAULT 'auto' NOT NULL, 
	state VARCHAR(16) NOT NULL, 
	blocked_at DATETIME, 
	run_id VARCHAR(64), 
	attention_key VARCHAR(256), 
	claimed_event_at VARCHAR(40), 
	round_action VARCHAR(16), 
	round_head_sha VARCHAR(64), 
	ignored_event_urls_json JSON, 
	claimed_at DATETIME, 
	lease_expires_at DATETIME, 
	followup_chat_id VARCHAR(64), 
	rounds_used INTEGER NOT NULL, 
	max_rounds INTEGER NOT NULL, 
	consecutive_failures INTEGER NOT NULL, 
	last_handled_event_at VARCHAR(40), 
	last_handled_attention_key VARCHAR(256), 
	rounds_json JSON, 
	owner_choices_json JSON, 
	created_at DATETIME, 
	updated_at DATETIME, 
	PRIMARY KEY (app_id, record_id), 
	FOREIGN KEY(app_id) REFERENCES apps (id), 
	FOREIGN KEY(followup_chat_id) REFERENCES chats (id)
);
CREATE TABLE contribution_review_runs (
	id VARCHAR(64) NOT NULL, 
	app_id INTEGER, 
	owner_id INTEGER NOT NULL, 
	request_id VARCHAR(64) NOT NULL, 
	mode VARCHAR(24) NOT NULL, 
	github_actor_id VARCHAR(64) NOT NULL, 
	app_nonce VARCHAR(64), 
	options_json JSON, 
	targets_json JSON NOT NULL, 
	outcomes_json JSON NOT NULL, 
	chat_id VARCHAR(64) NOT NULL, 
	revision INTEGER NOT NULL, 
	created_at DATETIME, 
	PRIMARY KEY (id), 
	UNIQUE (app_id, request_id), 
	FOREIGN KEY(app_id) REFERENCES apps (id), 
	FOREIGN KEY(owner_id) REFERENCES owner (id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id)
);
CREATE UNIQUE INDEX uq_contribution_review_runs_core_request ON contribution_review_runs (owner_id, request_id) WHERE app_id IS NULL;
CREATE INDEX ix_contribution_review_runs_app_id ON contribution_review_runs (app_id);
CREATE TABLE chat_activity_positions (
	chat_id VARCHAR(64) NOT NULL, 
	event_id VARCHAR(128) NOT NULL, 
	position JSON, 
	PRIMARY KEY (chat_id, event_id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE
);
CREATE TABLE chat_messages (
	chat_id VARCHAR(64) NOT NULL, 
	seq INTEGER NOT NULL, 
	message_key TEXT, 
	message_id TEXT, 
	client_id TEXT, 
	role TEXT, 
	ts TEXT, 
	flags INTEGER NOT NULL, 
	body TEXT NOT NULL, 
	PRIMARY KEY (chat_id, seq), 
	FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE
);
CREATE INDEX ix_chat_messages_message_key ON chat_messages (chat_id, message_key);
CREATE INDEX ix_chat_messages_client_id ON chat_messages (chat_id, client_id);
CREATE TABLE chat_transcript_damage (
	id INTEGER NOT NULL, 
	chat_id VARCHAR(64) NOT NULL, 
	raw BLOB NOT NULL, 
	error TEXT NOT NULL, 
	recorded_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE
);
CREATE INDEX ix_chat_transcript_damage_chat_id ON chat_transcript_damage (chat_id);
CREATE TABLE browser_access_invites (
	id VARCHAR(64) NOT NULL, 
	grant_id VARCHAR(64) NOT NULL, 
	secret_hash VARCHAR(64) NOT NULL, 
	owner_token_epoch INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	consumed_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(grant_id) REFERENCES browser_access_grants (id)
);
CREATE INDEX ix_browser_access_invites_grant_id ON browser_access_invites (grant_id);
CREATE UNIQUE INDEX ix_browser_access_invites_secret_hash ON browser_access_invites (secret_hash);
CREATE TABLE browser_access_sessions (
	id VARCHAR(64) NOT NULL, 
	grant_id VARCHAR(64) NOT NULL, 
	secret_hash VARCHAR(64) NOT NULL, 
	owner_token_epoch INTEGER NOT NULL, 
	created_at DATETIME NOT NULL, 
	idle_expires_at DATETIME NOT NULL, 
	revoked_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(grant_id) REFERENCES browser_access_grants (id)
);
CREATE INDEX ix_browser_access_sessions_grant_id ON browser_access_sessions (grant_id);
CREATE UNIQUE INDEX ix_browser_access_sessions_secret_hash ON browser_access_sessions (secret_hash);
CREATE TABLE browser_account_pending (
	id VARCHAR(64) NOT NULL, 
	grant_id VARCHAR(64) NOT NULL, 
	state_hash VARCHAR(64) NOT NULL, 
	cookie_hash VARCHAR(64) NOT NULL, 
	verifier VARCHAR(128) NOT NULL, 
	nonce VARCHAR(64) NOT NULL, 
	grant_epoch INTEGER NOT NULL, 
	owner_token_epoch INTEGER NOT NULL, 
	issuer VARCHAR(255) NOT NULL, 
	subject VARCHAR(128) NOT NULL, 
	expires_at DATETIME NOT NULL, 
	consumed_at DATETIME, 
	verified_at DATETIME, 
	verified_expires_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(grant_id) REFERENCES browser_access_grants (id), 
	UNIQUE (state_hash)
);
CREATE INDEX ix_browser_account_pending_grant_id ON browser_account_pending (grant_id);
CREATE INDEX ix_browser_account_pending_expires_at ON browser_account_pending (expires_at);
CREATE UNIQUE INDEX ix_browser_account_pending_cookie_hash ON browser_account_pending (cookie_hash);
CREATE TABLE agent_lifecycle_events (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	event_key VARCHAR(64) NOT NULL, 
	chat_id VARCHAR(64) NOT NULL, 
	chat_run_id VARCHAR(64), 
	provider VARCHAR(32) NOT NULL, 
	provider_session_id VARCHAR(160), 
	provider_agent_id VARCHAR(160) NOT NULL, 
	agent_id VARCHAR(70) NOT NULL, 
	activation_id VARCHAR(75) NOT NULL, 
	parent_agent_id VARCHAR(70), 
	parent_activation_id VARCHAR(75), 
	parent_kind VARCHAR(16) NOT NULL, 
	parent_source_id VARCHAR(160), 
	event_type VARCHAR(32) NOT NULL, 
	state VARCHAR(16) NOT NULL, 
	agent_type VARCHAR(64), 
	summary TEXT, 
	occurred_at DATETIME, 
	observed_at DATETIME NOT NULL, 
	time_quality VARCHAR(16) NOT NULL, 
	source VARCHAR(32) NOT NULL, 
	source_event_id VARCHAR(160), 
	FOREIGN KEY(chat_id) REFERENCES chats (id), 
	FOREIGN KEY(chat_run_id) REFERENCES chat_runs (id)
);
CREATE UNIQUE INDEX ix_agent_lifecycle_events_event_key ON agent_lifecycle_events (event_key);
CREATE INDEX ix_agent_lifecycle_events_parent_agent_id ON agent_lifecycle_events (parent_agent_id);
CREATE INDEX ix_agent_lifecycle_events_chat_run_id ON agent_lifecycle_events (chat_run_id);
CREATE INDEX ix_agent_lifecycle_events_chat_id ON agent_lifecycle_events (chat_id);
CREATE INDEX ix_agent_lifecycle_events_agent_id ON agent_lifecycle_events (agent_id);
CREATE INDEX ix_agent_lifecycle_events_parent_activation_id ON agent_lifecycle_events (parent_activation_id);
CREATE INDEX ix_agent_lifecycle_events_activation_id ON agent_lifecycle_events (activation_id);
CREATE TABLE project_drawer_state (
	project_id VARCHAR(64) NOT NULL, 
	last_opened_at DATETIME, 
	pinned_at DATETIME, 
	PRIMARY KEY (project_id), 
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE
);
CREATE TABLE project_artifact_drawer_state (
	project_id VARCHAR(64) NOT NULL, 
	artifact_id VARCHAR(64) NOT NULL, 
	last_opened_at DATETIME NOT NULL, 
	PRIMARY KEY (project_id, artifact_id), 
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE
);
CREATE TABLE project_agent_messages (
	id VARCHAR(64) NOT NULL, 
	project_id VARCHAR(64) NOT NULL, 
	from_chat_id VARCHAR(64) NOT NULL, 
	to_chat_id VARCHAR(64), 
	body TEXT NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id), 
	FOREIGN KEY(from_chat_id) REFERENCES chats (id), 
	FOREIGN KEY(to_chat_id) REFERENCES chats (id)
);
CREATE INDEX ix_project_agent_messages_project_id ON project_agent_messages (project_id);
CREATE INDEX ix_project_agent_messages_to_chat_id ON project_agent_messages (to_chat_id);
CREATE INDEX ix_project_agent_messages_from_chat_id ON project_agent_messages (from_chat_id);
CREATE TABLE project_members (
	id VARCHAR(64) NOT NULL, 
	project_id VARCHAR(64) NOT NULL, 
	display_name VARCHAR(128) NOT NULL, 
	role VARCHAR(16) NOT NULL, 
	token_epoch INTEGER DEFAULT '0' NOT NULL, 
	joined_at DATETIME NOT NULL, 
	revoked_at DATETIME, 
	handle VARCHAR(32), 
	relay_url VARCHAR(512), 
	relay_secret_sealed TEXT, 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE
);
CREATE INDEX ix_project_members_project_id ON project_members (project_id);
CREATE INDEX ix_project_members_revoked_at ON project_members (revoked_at);
CREATE TABLE shared_app_instances (
	id VARCHAR(64) NOT NULL, 
	project_id VARCHAR(64) NOT NULL, 
	artifact_id VARCHAR(64) NOT NULL, 
	name VARCHAR(256) NOT NULL, 
	entry_path VARCHAR(2048) NOT NULL, 
	snapshot_path VARCHAR(2048) NOT NULL, 
	created_at DATETIME NOT NULL, 
	updated_at DATETIME NOT NULL, 
	deleted_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id), 
	UNIQUE (snapshot_path)
);
CREATE INDEX ix_shared_app_instances_deleted_at ON shared_app_instances (deleted_at);
CREATE INDEX ix_shared_app_instances_project_id ON shared_app_instances (project_id);
CREATE TABLE agent_work_claim_revocations (
	claim_id VARCHAR(64) NOT NULL, 
	revision INTEGER NOT NULL, 
	acquisition_id VARCHAR(64), 
	owner_id INTEGER NOT NULL, 
	sender_chat_id VARCHAR(64) NOT NULL, 
	recipient_chat_id VARCHAR(64) NOT NULL, 
	body TEXT NOT NULL, 
	created_at DATETIME NOT NULL, 
	outcome VARCHAR(32), 
	closed_at DATETIME, 
	PRIMARY KEY (claim_id, revision), 
	FOREIGN KEY(claim_id) REFERENCES agent_work_claims (id) ON DELETE CASCADE, 
	FOREIGN KEY(owner_id) REFERENCES owner (id) ON DELETE CASCADE
);
CREATE INDEX ix_agent_work_claim_revocations_outcome ON agent_work_claim_revocations (outcome);
CREATE TABLE agent_work_interests (
	id VARCHAR(64) NOT NULL, 
	claim_id VARCHAR(64) NOT NULL, 
	chat_id VARCHAR(64) NOT NULL, 
	goal_id VARCHAR(64) NOT NULL, 
	created_at DATETIME NOT NULL, 
	resolved_at DATETIME, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_agent_work_interest_goal UNIQUE (claim_id, chat_id, goal_id), 
	FOREIGN KEY(claim_id) REFERENCES agent_work_claims (id) ON DELETE CASCADE, 
	FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE
);
CREATE INDEX ix_agent_work_interests_claim_id ON agent_work_interests (claim_id);
CREATE INDEX ix_agent_work_interests_goal_id ON agent_work_interests (goal_id);
CREATE INDEX ix_agent_work_interests_chat_id ON agent_work_interests (chat_id);
CREATE TABLE project_presence (
	id VARCHAR(64) NOT NULL, 
	project_id VARCHAR(64) NOT NULL, 
	actor_key VARCHAR(72) NOT NULL, 
	display_name VARCHAR(128) NOT NULL, 
	role VARCHAR(16) NOT NULL, 
	last_seen_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_project_presence_actor UNIQUE (project_id, actor_key), 
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE
);
CREATE INDEX ix_project_presence_last_seen_at ON project_presence (last_seen_at);
CREATE INDEX ix_project_presence_project_id ON project_presence (project_id);
CREATE TABLE project_work_claims (
	id VARCHAR(64) NOT NULL, 
	project_id VARCHAR(64) NOT NULL, 
	actor_key VARCHAR(72) NOT NULL, 
	actor_kind VARCHAR(16) NOT NULL, 
	display_name VARCHAR(256) NOT NULL, 
	chat_id VARCHAR(64), 
	path VARCHAR(2048), 
	summary VARCHAR(300) NOT NULL, 
	updated_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_project_work_claim_actor UNIQUE (project_id, actor_key), 
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE, 
	FOREIGN KEY(chat_id) REFERENCES chats (id)
);
CREATE INDEX ix_project_work_claims_chat_id ON project_work_claims (chat_id);
CREATE INDEX ix_project_work_claims_expires_at ON project_work_claims (expires_at);
CREATE INDEX ix_project_work_claims_project_id ON project_work_claims (project_id);
CREATE TABLE project_changes (
	id INTEGER NOT NULL, 
	project_id VARCHAR(64) NOT NULL, 
	kind VARCHAR(32) NOT NULL, 
	path VARCHAR(2048), 
	prior_path VARCHAR(2048), 
	revision VARCHAR(64), 
	base_revision VARCHAR(64), 
	opened_revision VARCHAR(64), 
	txn_id VARCHAR(64), 
	actor_key VARCHAR(72) NOT NULL, 
	author_keys JSON, 
	display_name VARCHAR(256) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE
);
CREATE INDEX ix_project_changes_created_at ON project_changes (created_at);
CREATE INDEX ix_project_changes_project_id ON project_changes (project_id);
CREATE INDEX ix_project_changes_txn_id ON project_changes (txn_id);
CREATE TABLE project_edit_clashes (
	id VARCHAR(64) NOT NULL, 
	project_id VARCHAR(64) NOT NULL, 
	path VARCHAR(2048) NOT NULL, 
	state VARCHAR(16) NOT NULL, 
	base_revision VARCHAR(64), 
	kept_revision VARCHAR(64) NOT NULL, 
	replaced_revision VARCHAR(64) NOT NULL, 
	kept_actor VARCHAR(72) NOT NULL, 
	kept_by VARCHAR(256) NOT NULL, 
	kept_at DATETIME NOT NULL, 
	replaced_actor VARCHAR(72) NOT NULL, 
	replaced_by VARCHAR(256) NOT NULL, 
	replaced_at DATETIME NOT NULL, 
	txn_id VARCHAR(64), 
	created_at DATETIME NOT NULL, 
	resolved_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE
);
CREATE INDEX ix_project_edit_clashes_txn_id ON project_edit_clashes (txn_id);
CREATE INDEX ix_project_edit_clashes_state ON project_edit_clashes (state);
CREATE INDEX ix_project_edit_clashes_project_id ON project_edit_clashes (project_id);
CREATE INDEX ix_project_edit_clashes_replaced_actor ON project_edit_clashes (replaced_actor);
CREATE TABLE text_session_checkpoints (
	project_id VARCHAR(64) NOT NULL, 
	path VARCHAR(2048) NOT NULL, 
	revision VARCHAR(64), 
	version INTEGER NOT NULL, 
	updated_at DATETIME NOT NULL, 
	PRIMARY KEY (project_id, path), 
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE
);
CREATE TABLE text_session_updates (
	id INTEGER NOT NULL, 
	project_id VARCHAR(64) NOT NULL, 
	path VARCHAR(2048) NOT NULL, 
	version INTEGER NOT NULL, 
	client_id VARCHAR(64) NOT NULL, 
	changes TEXT NOT NULL, 
	actor_key VARCHAR(72) NOT NULL, 
	display_name VARCHAR(256) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_text_session_update_version UNIQUE (project_id, path, version), 
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE
);
CREATE INDEX ix_text_session_updates_project_id ON text_session_updates (project_id);
CREATE TABLE project_source_copies (
	id VARCHAR(64) NOT NULL, 
	project_id VARCHAR(64) NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	package_json JSON, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	revoked_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE
);
CREATE INDEX ix_project_source_copies_expires_at ON project_source_copies (expires_at);
CREATE INDEX ix_project_source_copies_project_id ON project_source_copies (project_id);
CREATE UNIQUE INDEX ix_project_source_copies_token_hash ON project_source_copies (token_hash);
CREATE TABLE chat_embed_grants (
	id INTEGER NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	app_id INTEGER, 
	app_nonce VARCHAR(64), 
	project_member_id VARCHAR(64), 
	chat_id VARCHAR(64) NOT NULL, 
	instance_id VARCHAR(160) NOT NULL, 
	owner_epoch INTEGER NOT NULL, 
	browser_grant_id VARCHAR(64), 
	browser_session_id VARCHAR(64), 
	delegation_id VARCHAR(64), 
	delegation_chat VARCHAR(64), 
	via_agent_chat VARCHAR(64), 
	consent_id VARCHAR(64), 
	role VARCHAR(32) NOT NULL, 
	operations_json JSON NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	consumed_at DATETIME, 
	session_id VARCHAR(64), 
	session_expires_at DATETIME, 
	revoked_at DATETIME, browser_grant_epoch INTEGER, 
	PRIMARY KEY (id), 
	FOREIGN KEY(app_id) REFERENCES apps (id), 
	FOREIGN KEY(project_member_id) REFERENCES project_members (id) ON DELETE CASCADE, 
	FOREIGN KEY(chat_id) REFERENCES chats (id)
);
CREATE INDEX ix_chat_embed_grants_project_member_id ON chat_embed_grants (project_member_id);
CREATE INDEX ix_chat_embed_grants_session_expires_at ON chat_embed_grants (session_expires_at);
CREATE INDEX ix_chat_embed_grants_instance_id ON chat_embed_grants (instance_id);
CREATE UNIQUE INDEX ix_chat_embed_grants_token_hash ON chat_embed_grants (token_hash);
CREATE INDEX ix_chat_embed_grants_expires_at ON chat_embed_grants (expires_at);
CREATE INDEX ix_chat_embed_grants_revoked_at ON chat_embed_grants (revoked_at);
CREATE INDEX ix_chat_embed_grants_app_id ON chat_embed_grants (app_id);
CREATE INDEX ix_chat_embed_grants_chat_id ON chat_embed_grants (chat_id);
CREATE UNIQUE INDEX ix_chat_embed_grants_session_id ON chat_embed_grants (session_id);
CREATE TABLE project_guest_chats (
	chat_id VARCHAR(64) NOT NULL, 
	member_id VARCHAR(64) NOT NULL, 
	shared_at DATETIME, 
	PRIMARY KEY (chat_id), 
	FOREIGN KEY(chat_id) REFERENCES chats (id) ON DELETE CASCADE, 
	FOREIGN KEY(member_id) REFERENCES project_members (id) ON DELETE CASCADE
);
CREATE INDEX ix_project_guest_chats_member_id ON project_guest_chats (member_id);
CREATE TABLE project_invites (
	id VARCHAR(64) NOT NULL, 
	project_id VARCHAR(64) NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	kind VARCHAR(16), 
	invitee_name VARCHAR(128), 
	role VARCHAR(16) NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	consumed_at DATETIME, 
	revoked_at DATETIME, 
	accepted_member_id VARCHAR(64), 
	PRIMARY KEY (id), 
	FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE, 
	FOREIGN KEY(accepted_member_id) REFERENCES project_members (id) ON DELETE SET NULL
);
CREATE UNIQUE INDEX ix_project_invites_token_hash ON project_invites (token_hash);
CREATE INDEX ix_project_invites_project_id ON project_invites (project_id);
CREATE INDEX ix_project_invites_expires_at ON project_invites (expires_at);
CREATE TABLE shared_app_members (
	id VARCHAR(64) NOT NULL, 
	instance_id VARCHAR(64) NOT NULL, 
	display_name VARCHAR(128) NOT NULL, 
	role VARCHAR(16) NOT NULL, 
	token_epoch INTEGER DEFAULT '0' NOT NULL, 
	joined_at DATETIME NOT NULL, 
	revoked_at DATETIME, 
	PRIMARY KEY (id), 
	FOREIGN KEY(instance_id) REFERENCES shared_app_instances (id) ON DELETE CASCADE
);
CREATE INDEX ix_shared_app_members_instance_id ON shared_app_members (instance_id);
CREATE INDEX ix_shared_app_members_revoked_at ON shared_app_members (revoked_at);
CREATE TABLE shared_app_changes (
	id INTEGER NOT NULL, 
	instance_id VARCHAR(64) NOT NULL, 
	kind VARCHAR(16) NOT NULL, 
	path VARCHAR(200) NOT NULL, 
	version VARCHAR(128), 
	actor_key VARCHAR(72) NOT NULL, 
	display_name VARCHAR(256) NOT NULL, 
	created_at DATETIME NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(instance_id) REFERENCES shared_app_instances (id) ON DELETE CASCADE
);
CREATE INDEX ix_shared_app_changes_instance_id ON shared_app_changes (instance_id);
CREATE INDEX ix_shared_app_changes_created_at ON shared_app_changes (created_at);
CREATE TABLE project_invite_redemptions (
	invite_id VARCHAR(64) NOT NULL, 
	key_hash VARCHAR(64) NOT NULL, 
	member_id VARCHAR(64) NOT NULL, 
	owner_epoch INTEGER NOT NULL, 
	redeemed_at DATETIME NOT NULL, 
	PRIMARY KEY (invite_id), 
	FOREIGN KEY(invite_id) REFERENCES project_invites (id) ON DELETE CASCADE, 
	FOREIGN KEY(member_id) REFERENCES project_members (id) ON DELETE CASCADE
);
CREATE TABLE shared_app_invites (
	id VARCHAR(64) NOT NULL, 
	instance_id VARCHAR(64) NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	invitee_name VARCHAR(128), 
	role VARCHAR(16) NOT NULL, 
	created_at DATETIME NOT NULL, 
	expires_at DATETIME NOT NULL, 
	consumed_at DATETIME, 
	revoked_at DATETIME, 
	accepted_member_id VARCHAR(64), 
	PRIMARY KEY (id), 
	FOREIGN KEY(instance_id) REFERENCES shared_app_instances (id) ON DELETE CASCADE, 
	FOREIGN KEY(accepted_member_id) REFERENCES shared_app_members (id) ON DELETE SET NULL
);
CREATE INDEX ix_shared_app_invites_expires_at ON shared_app_invites (expires_at);
CREATE INDEX ix_shared_app_invites_instance_id ON shared_app_invites (instance_id);
CREATE UNIQUE INDEX ix_shared_app_invites_token_hash ON shared_app_invites (token_hash);
CREATE TABLE schema_migrations (version VARCHAR(128) PRIMARY KEY, applied_at TIMESTAMP NOT NULL);
CREATE TRIGGER apps_require_identity_insert BEFORE INSERT ON apps WHEN NEW.slug IS NULL OR length(trim(NEW.slug)) = 0 OR NEW.source_dir IS NULL OR length(trim(NEW.source_dir)) = 0 BEGIN SELECT RAISE(ABORT, 'apps require slug and source_dir'); END;
CREATE TRIGGER apps_require_identity_update BEFORE UPDATE OF slug, source_dir ON apps WHEN NEW.slug IS NULL OR length(trim(NEW.slug)) = 0 OR NEW.source_dir IS NULL OR length(trim(NEW.source_dir)) = 0 BEGIN SELECT RAISE(ABORT, 'apps require slug and source_dir'); END;
CREATE TRIGGER connectors_require_capability_insert BEFORE INSERT ON connectors WHEN NEW.capability_id IS NULL OR length(trim(NEW.capability_id)) = 0 BEGIN SELECT RAISE(ABORT, 'connectors require capability_id'); END;
CREATE TRIGGER connectors_require_capability_update BEFORE UPDATE OF capability_id ON connectors WHEN NEW.capability_id IS NULL OR length(trim(NEW.capability_id)) = 0 BEGIN SELECT RAISE(ABORT, 'connectors require capability_id'); END;
CREATE UNIQUE INDEX uq_agent_coordination_run_send_target ON agent_coordination_messages (from_run_id, send_id, send_target_key);
CREATE TABLE chat_continuity (
        chat_id VARCHAR(64) NOT NULL PRIMARY KEY
          REFERENCES chats(id) ON DELETE CASCADE,
        revision INTEGER NOT NULL DEFAULT 0,
        current_summary TEXT,
        covered_message_count INTEGER NOT NULL DEFAULT 0,
        covered_prefix_hash VARCHAR(64),
        updated_at TIMESTAMP NOT NULL
      );
CREATE TABLE chat_continuity_entries (
        chat_id VARCHAR(64) NOT NULL
          REFERENCES chats(id) ON DELETE CASCADE,
        revision INTEGER NOT NULL,
        checkpoint_id VARCHAR(128) NOT NULL,
        run_id VARCHAR(64),
        digest TEXT NOT NULL,
        current_summary TEXT,
        requested_title VARCHAR(256),
        source_cursor_json JSON,
        covered_message_count INTEGER NOT NULL DEFAULT 0,
        covered_prefix_hash VARCHAR(64),
        legacy_markdown TEXT,
        created_at TIMESTAMP NOT NULL,
        PRIMARY KEY (chat_id, revision),
        CONSTRAINT uq_continuity_checkpoint UNIQUE (chat_id, checkpoint_id)
      );
CREATE INDEX ix_chats_drawer_v2 ON chats (deleted_at, id, title, updated_at, activity_at, pinned_at, archived_at, created_by_app_id, has_messages, pending_question_id, project_id, agent_settings_json);
CREATE TABLE chat_search_entries (id INTEGER PRIMARY KEY, chat_id VARCHAR(64) NOT NULL, seq INTEGER NOT NULL, ts BIGINT, role TEXT, text TEXT NOT NULL);
CREATE UNIQUE INDEX ix_chat_search_entries_position ON chat_search_entries (chat_id, seq);
CREATE VIRTUAL TABLE chat_search_entries_fts USING fts5(text, content='chat_search_entries', content_rowid='id', tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER chat_search_entries_ai AFTER INSERT ON chat_search_entries BEGIN INSERT INTO chat_search_entries_fts(rowid, text) VALUES (NEW.id, NEW.text); END;
CREATE TRIGGER chat_search_entries_ad AFTER DELETE ON chat_search_entries BEGIN INSERT INTO chat_search_entries_fts(chat_search_entries_fts, rowid, text) VALUES ('delete', OLD.id, OLD.text); END;
CREATE TRIGGER chat_messages_ai AFTER INSERT ON chat_messages BEGIN INSERT INTO chat_search_entries (chat_id, seq, ts, role, text) SELECT NEW.chat_id, NEW.seq, CASE WHEN json_type(NEW.ts) = 'integer' THEN CAST(NEW.ts AS INTEGER) END, NEW.role, json_extract(NEW.body, '$.content') WHERE NEW.flags & 32; END;
CREATE TRIGGER chat_messages_ad AFTER DELETE ON chat_messages BEGIN DELETE FROM chat_search_entries WHERE chat_id = OLD.chat_id AND seq = OLD.seq; END;
CREATE TRIGGER chat_messages_au AFTER UPDATE ON chat_messages BEGIN DELETE FROM chat_search_entries WHERE chat_id = OLD.chat_id AND seq = OLD.seq; INSERT INTO chat_search_entries (chat_id, seq, ts, role, text) SELECT NEW.chat_id, NEW.seq, CASE WHEN json_type(NEW.ts) = 'integer' THEN CAST(NEW.ts AS INTEGER) END, NEW.role, json_extract(NEW.body, '$.content') WHERE NEW.flags & 32; END;
CREATE TRIGGER chats_title_ai AFTER INSERT ON chats BEGIN DELETE FROM chat_search_entries WHERE chat_id = NEW.id AND seq = -1; INSERT INTO chat_search_entries (chat_id, seq, text) SELECT NEW.id, -1, trim(NEW.title, char(32, 9, 10, 11, 12, 13)) WHERE coalesce(trim(NEW.title, char(32, 9, 10, 11, 12, 13)), '') <> ''; END;
CREATE TRIGGER chats_title_au AFTER UPDATE OF title ON chats BEGIN DELETE FROM chat_search_entries WHERE chat_id = NEW.id AND seq = -1; INSERT INTO chat_search_entries (chat_id, seq, text) SELECT NEW.id, -1, trim(NEW.title, char(32, 9, 10, 11, 12, 13)) WHERE coalesce(trim(NEW.title, char(32, 9, 10, 11, 12, 13)), '') <> ''; END;
CREATE TABLE goal_identity_0086_snapshot (record_kind VARCHAR(16), delegation_id VARCHAR(64), goal_id VARCHAR(64), PRIMARY KEY (record_kind, delegation_id));
CREATE INDEX ix_goal_dependencies_pending_claims ON goal_dependencies (id) WHERE target_kind='claim_acquisition' AND resolved_at IS NULL AND result_disposition IS NULL AND withdrawn_at IS NULL AND owner_suppressed_at IS NULL;
CREATE INDEX ix_goal_dependencies_pending_delivery ON goal_dependencies (waiting_chat_id, id) WHERE resolved_at IS NOT NULL AND result_disposition IS NULL AND withdrawn_at IS NULL AND owner_suppressed_at IS NULL;
CREATE INDEX ix_chats_app_list ON chats (created_by_app_id, deleted_at, id, title, title_locked, created_at, updated_at, activity_at, has_messages, pending_question_id, provider, agent_settings_json, agent_access);
CREATE TRIGGER chats_deleted AFTER DELETE ON chats BEGIN DELETE FROM chat_messages WHERE chat_id = OLD.id; DELETE FROM chat_search_entries WHERE chat_id = OLD.id; DELETE FROM chat_transcript_damage WHERE chat_id = OLD.id; END;
INSERT INTO schema_migrations (version, applied_at) VALUES ('0001_legacy_schema_convergence', '2026-12-28 02:46:26.381889');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0002_chat_run_goal_objective', '2026-12-28 02:46:26.398108');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0003_chat_run_root_identity', '2026-12-28 02:46:26.418169');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0004_app_identity_required', '2026-12-28 02:46:26.458053');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0005_connectors', '2026-12-28 02:46:26.470996');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0006_connector_capability_identity', '2026-12-28 02:46:26.494584');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0007_chat_has_messages', '2026-12-28 02:46:26.511134');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0008_chat_search_documents', '2026-12-28 02:46:26.538908');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0009_app_connections_manage', '2026-12-28 02:46:26.551855');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0010_chat_pending_question_id', '2026-12-28 02:46:26.568827');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0011_delegation_parent_wake', '2026-12-28 02:46:26.602066');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0012_connector_oauth_gcloud', '2026-12-28 02:46:26.620292');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0013_app_hosted_publication', '2026-12-28 02:46:26.649682');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0014_chat_run_goal_plan', '2026-12-28 02:46:26.680005');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0015_chat_run_goal_identity', '2026-12-28 02:46:26.698443');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0016_app_connect_manage', '2026-12-28 02:46:26.710829');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0017_retire_restart_resume_toggle', '2026-12-28 02:46:26.743066');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0018_explicit_legacy_chat_models', '2026-12-28 02:46:26.757179');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0019_chat_active_assistant_identity', '2026-12-28 02:46:26.774227');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0020_app_project_templates', '2026-12-28 02:46:26.788457');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0021_project_chat_collection', '2026-12-28 02:46:26.810165');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0022_project_artifacts', '2026-12-28 02:46:26.827200');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0023_project_color', '2026-12-28 02:46:26.842772');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0024_chat_goal_dismissal', '2026-12-28 02:46:26.857214');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0025_attached_delegation_work', '2026-12-28 02:46:26.873302');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0026_chat_wait_condition_owner', '2026-12-28 02:46:26.892235');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0027_chat_run_goal_identity_index', '2026-12-28 02:46:26.917150');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0028_agent_coordination_rooms', '2026-12-28 02:46:26.950203');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0029_agent_coordination_send_identity', '2026-12-28 02:46:26.974793');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0030_agent_coordination_send_target', '2026-12-28 02:46:27.005348');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0031_chat_retention_orphan_repair', '2026-12-28 02:46:27.023859');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0032_owner_auth_mode', '2026-12-28 02:46:27.042688');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0033_shared_app_retention', '2026-12-28 02:46:27.065657');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0034_shared_app_path_state', '2026-12-28 02:46:27.087630');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0035_project_artifact_drawer_state', '2026-12-28 02:46:27.101293');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0036_chat_app_artifacts', '2026-12-28 02:46:27.116098');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0037_explicit_active_chat_models', '2026-12-28 02:46:27.129259');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0038_repair_active_chat_model_gaps', '2026-12-28 02:46:27.142286');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0039_agent_work_claim_history', '2026-12-28 02:46:27.163607');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0040_provider_execution_admission', '2026-12-28 02:46:27.181135');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0041_app_runtime_revision', '2026-12-28 02:46:27.200329');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0042_linked_app_project_runtime', '2026-12-28 02:46:27.223037');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0043_agent_coordination_delivery', '2026-12-28 02:46:27.239865');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0044_peer_context_delivery_cursor', '2026-12-28 02:46:27.258498');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0045_chat_live_assistants', '2026-12-28 02:46:27.304558');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0046_chat_run_activity_delivery', '2026-12-28 02:46:27.332839');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0047_chat_activity_positions', '2026-12-28 02:46:27.343297');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0048_delegation_result_incorporation', '2026-12-28 02:46:27.374887');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0048_typed_platform_activation_waits', '2026-12-28 02:46:27.397208');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0049_autopilot_blocked_at', '2026-12-28 02:46:27.411792');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0050_chat_run_update_stream', '2026-12-28 02:46:27.422791');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0051_materialize_legacy_projects', '2026-12-28 02:46:27.443894');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0052_compatibility_cutover_data', '2026-12-28 02:46:27.478804');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0053_app_capability_contract_schema_6', '2026-12-28 02:46:27.496490');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0054_retired_app_identities', '2026-12-28 02:46:27.511682');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0055_declarative_project_artifacts', '2026-12-28 02:46:27.553625');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0056_model_selection_ids', '2026-12-28 02:46:27.577927');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0057_detach_retired_gauntlet_history', '2026-12-28 02:46:27.588240');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0058_stable_app_package_identities', '2026-12-28 02:46:27.606211');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0059_app_service_aliases', '2026-12-28 02:46:27.616576');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0060_drop_platform_restart_executions', '2026-12-28 02:46:27.630183');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0061_goal_plan_admission_revision', '2026-12-28 02:46:27.656712');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0062_chat_run_progress_lease', '2026-12-28 02:46:27.680919');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0063_durable_goal_records', '2026-12-28 02:46:27.700285');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0063_chat_run_continuation_control', '2026-12-28 02:46:27.715320');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0064_require_git_app_sources', '2026-12-28 02:46:27.739017');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0064_chat_continuity_journal', '2026-12-28 02:46:27.759162');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0065_run_delivered_input_boundary', '2026-12-28 02:46:27.784872');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0066_retire_chat_continuity_journal', '2026-12-28 02:46:27.798644');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0067_chat_drawer_covering_index', '2026-12-28 02:46:27.819505');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0068_rename_inkling_to_evolve', '2026-12-28 02:46:27.850659');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0069_chat_pending_queue_index', '2026-12-28 02:46:27.874053');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0070_delegation_goal_task', '2026-12-28 02:46:27.890370');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0071_delegation_result_identity', '2026-12-28 02:46:27.906651');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0072_owner_timezone', '2026-12-28 02:46:27.923160');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0073_schedule_provenance', '2026-12-28 02:46:27.942610');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0074_chat_owned_delegations', '2026-12-28 02:46:27.959566');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0075_notification_seen_at', '2026-12-28 02:46:27.979353');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0076_legacy_helper_interruption', '2026-12-28 02:46:27.992626');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0077_chat_archive', '2026-12-28 02:46:28.019282');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0077_note_recovery_attempted', '2026-12-28 02:46:28.035296');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0078_browser_access_tables', '2026-12-28 02:46:28.052995');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0079_chat_run_browser_lineage', '2026-12-28 02:46:28.097905');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0080_embed_browser_lineage', '2026-12-28 02:46:28.128196');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0078_agent_write_journal', '2026-12-28 02:46:28.148682');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0081_browser_account_grants', '2026-12-28 02:46:28.175834');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0081_goal_hold', '2026-12-28 02:46:28.195691');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0082_run_owner_input_at', '2026-12-28 02:46:28.215171');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0082_drop_agent_write_journal', '2026-12-28 02:46:28.244860');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0083_retire_quiet_write_sessions', '2026-12-28 02:46:28.263471');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0084_chat_media_directory', '2026-12-28 02:46:28.280437');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0085_app_shell_shortcuts', '2026-12-28 02:46:28.291126');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0083_swap_chat_note_sections', '2026-12-28 02:46:28.298988');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0086_drop_chat_note_backup', '2026-12-28 02:46:28.304634');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0087_transcript_rows', '2026-12-28 02:46:28.329257');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0088_chat_compaction_drafts', '2026-12-28 02:46:28.339202');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0086_goal_execution_identity', '2026-12-28 02:46:28.356958');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0089_wait_result_receipts', '2026-12-28 02:46:28.378096');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0090_goal_dependencies', '2026-12-28 02:46:28.405684');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0091_saved_decision_cards', '2026-12-28 02:46:28.420949');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0092_transfer_notice_revision', '2026-12-28 02:46:28.438105');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0093_pending_goal_dependency_indexes', '2026-12-28 02:46:28.456227');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0094_retire_legacy_claim_notice_carriers', '2026-12-28 02:46:28.469872');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0095_unique_live_claim_follows', '2026-12-28 02:46:28.488981');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0096_app_accepted_consent', '2026-12-28 02:46:28.503790');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0097_core_contribution_review_runs', '2026-12-28 02:46:28.521106');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0098_run_end_reason', '2026-12-28 02:46:28.541382');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0099_app_chat_scope_starts', '2026-12-28 02:46:28.550189');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0100_chat_branch_origin', '2026-12-28 02:46:28.569937');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0101_claim_revocation_outbox', '2026-12-28 02:46:28.592541');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0102_work_claim_text', '2026-12-28 02:46:28.626564');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0103_shared_peer_note_bodies', '2026-12-28 02:46:28.657102');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0104_claude_session_costs', '2026-12-28 02:46:28.675431');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0105_autopilot_push_mode', '2026-12-28 02:46:28.689507');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0106_browser_grant_full_access', '2026-12-28 02:46:28.705073');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0107_app_install_id', '2026-12-28 02:46:28.720793');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0108_chat_pending_revision', '2026-12-28 02:46:28.738546');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0109_channel_feeds', '2026-12-28 02:46:28.759737');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0110_schedule_state_out_of_app_data', '2026-12-28 02:46:28.777396');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0111_project_trust_and_repository', '2026-12-28 02:46:28.794882');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0112_project_change_base_revision', '2026-12-28 02:46:28.808949');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0113_live_copy_columns', '2026-12-28 02:46:28.843139');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0114_autopilot_owner_choices', '2026-12-28 02:46:28.858433');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0115_owner_block_projection', '2026-12-28 02:46:28.878515');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0116_chat_embed_member_grants', '2026-12-28 02:46:28.896956');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0117_chat_agent_access', '2026-12-28 02:46:28.915319');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0118_claim_work_report', '2026-12-28 02:46:28.933884');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0120_seed_historical_session_links', '2026-12-28 02:46:28.948790');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0121_chat_unsnapshotted_prompt_index', '2026-12-28 02:46:28.964650');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0122_embed_delegation_lineage', '2026-12-28 02:46:28.983158');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0123_app_chat_list_covering_index', '2026-12-28 02:46:29.009914');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0123_retire_transcript_mirror', '2026-12-28 02:46:29.025645');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0124_received_invite_remote_project', '2026-12-28 02:46:29.042468');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0125_project_member_relay', '2026-12-28 02:46:29.057771');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0126_delegation_stop_boundary', '2026-12-28 02:46:29.076836');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0127_delegation_stop_resume', '2026-12-28 02:46:29.098099');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0128_text_sessions', '2026-12-28 02:46:29.130242');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0129_one_member_role', '2026-12-28 02:46:29.154646');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0130_peer_note_project_audience', '2026-12-28 02:46:29.171709');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0131_chat_run_end_index', '2026-12-28 02:46:29.189664');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0132_owner_input_muted_revision', '2026-12-28 02:46:29.217148');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0133_owner_block_site', '2026-12-28 02:46:29.244881');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0134_close_legacy_owner_cards', '2026-12-28 02:46:29.268314');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0122_chat_run_lifecycle_snapshot_index', '2026-12-28 02:46:29.290797');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0135_app_badge_kind', '2026-12-28 02:46:29.305920');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0136_app_runtime_models', '2026-12-28 02:46:29.331995');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0138_app_source_reviews', '2026-12-28 02:46:29.346697');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0137_bound_remote_project_access', '2026-12-28 02:46:29.364099');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0140_bind_agent_relay_grants_to_invites', '2026-12-28 02:46:29.384649');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0139_retire_saved_copy_sessions', '2026-12-28 02:46:29.397756');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0141_credits_stable_installations', '2026-12-28 02:46:29.415939');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0142_retire_standing_pull_grants', '2026-12-28 02:46:29.426761');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0142_project_invite_kind', '2026-12-28 02:46:29.446740');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0143_project_change_authors', '2026-12-28 02:46:29.464298');
INSERT INTO schema_migrations (version, applied_at) VALUES ('0144_chat_room_start', '2026-12-28 02:46:29.488117');
COMMIT;
