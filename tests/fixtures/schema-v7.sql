-- Frozen Core v7 schema (baseline 549e407, SCHEMA_VERSION=7); synthetic migration test fixture.

CREATE TABLE accounts (
	id VARCHAR NOT NULL, 
	platform VARCHAR NOT NULL, 
	reference VARCHAR NOT NULL, 
	display_name VARCHAR NOT NULL, 
	concurrency_limit INTEGER NOT NULL, 
	remote_user_id VARCHAR, 
	credential_reference VARCHAR, 
	enabled BOOLEAN DEFAULT '1' NOT NULL, 
	version INTEGER DEFAULT '1' NOT NULL, 
	preferences JSON DEFAULT '{}' NOT NULL, 
	PRIMARY KEY (id), 
	CHECK (concurrency_limit > 0), 
	UNIQUE (platform, remote_user_id), 
	CHECK (platform IN ('fake','bilibili','baidu')), 
	CHECK (platform != 'bilibili' OR (concurrency_limit <= 3 AND remote_user_id IS NOT NULL AND remote_user_id != '' AND remote_user_id NOT GLOB '*[^0-9]*' AND substr(remote_user_id,1,1) != '0' AND credential_reference IS NOT NULL)), 
	CHECK (platform != 'baidu' OR (concurrency_limit = 1 AND remote_user_id IS NOT NULL AND remote_user_id != '' AND remote_user_id NOT GLOB '*[^0-9]*' AND substr(remote_user_id,1,1) != '0' AND credential_reference IS NOT NULL)), 
	UNIQUE (reference)
);

CREATE TABLE attempts (
	id VARCHAR NOT NULL, 
	task_id VARCHAR NOT NULL, 
	attempt_number INTEGER NOT NULL, 
	worker_id VARCHAR NOT NULL, 
	status VARCHAR NOT NULL, 
	phase VARCHAR NOT NULL, 
	execution_id VARCHAR NOT NULL, 
	fence INTEGER NOT NULL, 
	execution JSON NOT NULL, 
	permission_at FLOAT, 
	handed_off_at FLOAT, 
	exit_confirmed BOOLEAN NOT NULL, 
	host_sequence INTEGER NOT NULL, 
	result JSON, 
	error VARCHAR, 
	recovery_owner VARCHAR, 
	recovery_generation INTEGER NOT NULL, 
	recovery_expires FLOAT, 
	started_at FLOAT NOT NULL, 
	heartbeat_at FLOAT NOT NULL, 
	ended_at FLOAT, 
	PRIMARY KEY (id), 
	UNIQUE (task_id, attempt_number), 
	CHECK (attempt_number > 0 AND fence > 0 AND host_sequence >= 0 AND recovery_generation >= 0), 
	CHECK (status IN ('CREATED','STARTING','RUNNING','RETRYABLE_FAILURE','PERMANENT_FAILURE','SUCCEEDED','UNCERTAIN','CANCELLED')), 
	FOREIGN KEY(task_id) REFERENCES tasks (id), 
	FOREIGN KEY(worker_id) REFERENCES workers (id), 
	UNIQUE (execution_id)
);

CREATE UNIQUE INDEX one_active_attempt ON attempts (task_id) WHERE status IN ('CREATED', 'STARTING', 'RUNNING');

CREATE TABLE directory_attempts (
	id VARCHAR NOT NULL, 
	operation_id VARCHAR NOT NULL, 
	attempt_number INTEGER NOT NULL, 
	worker_id VARCHAR NOT NULL, 
	status VARCHAR NOT NULL, 
	phase VARCHAR NOT NULL, 
	execution_id VARCHAR NOT NULL, 
	fence INTEGER NOT NULL, 
	execution JSON NOT NULL, 
	permission_at FLOAT, 
	exit_confirmed BOOLEAN NOT NULL, 
	host_sequence INTEGER NOT NULL, 
	result JSON, 
	error VARCHAR, 
	recovery_owner VARCHAR, 
	recovery_generation INTEGER NOT NULL, 
	recovery_expires FLOAT, 
	started_at FLOAT NOT NULL, 
	heartbeat_at FLOAT NOT NULL, 
	ended_at FLOAT, 
	PRIMARY KEY (id), 
	UNIQUE (operation_id, attempt_number), 
	CHECK (attempt_number > 0 AND fence > 0 AND host_sequence >= 0 AND recovery_generation >= 0), 
	CHECK (status IN ('CREATED','STARTING','RUNNING','RETRYABLE_FAILURE','PERMANENT_FAILURE','SUCCEEDED','UNCERTAIN','CANCELLED')), 
	FOREIGN KEY(operation_id) REFERENCES directory_operations (id), 
	FOREIGN KEY(worker_id) REFERENCES workers (id), 
	UNIQUE (execution_id)
);

CREATE UNIQUE INDEX one_active_directory_attempt ON directory_attempts (operation_id) WHERE status IN ('CREATED', 'STARTING', 'RUNNING');

CREATE TABLE directory_ledgers (
	id VARCHAR NOT NULL, 
	work_id VARCHAR NOT NULL, 
	unit_logical_id VARCHAR NOT NULL, 
	directory_logical_id VARCHAR NOT NULL, 
	platform VARCHAR NOT NULL, 
	account_id VARCHAR NOT NULL, 
	current_operation_id VARCHAR, 
	round INTEGER NOT NULL, 
	PRIMARY KEY (id), 
	CHECK (round >= 0), 
	UNIQUE (work_id, unit_logical_id, directory_logical_id, platform, account_id), 
	FOREIGN KEY(work_id) REFERENCES upload_works (id), 
	FOREIGN KEY(account_id) REFERENCES accounts (id), 
	FOREIGN KEY(current_operation_id) REFERENCES directory_operations (id)
);

CREATE TABLE directory_operations (
	id VARCHAR NOT NULL, 
	work_id VARCHAR NOT NULL, 
	unit_id VARCHAR NOT NULL, 
	target_id VARCHAR NOT NULL, 
	ledger_id VARCHAR NOT NULL, 
	account_id VARCHAR NOT NULL, 
	parent_operation_id VARCHAR, 
	previous_operation_id VARCHAR, 
	submission_round INTEGER NOT NULL, 
	logical_id VARCHAR NOT NULL, 
	remote_path VARCHAR NOT NULL, 
	status VARCHAR NOT NULL, 
	result_source VARCHAR, 
	remote_fs_id VARCHAR, 
	blocked_reason VARCHAR, 
	version INTEGER NOT NULL, 
	snapshot JSON NOT NULL, 
	execution_type VARCHAR NOT NULL, 
	scheduled_at FLOAT NOT NULL, 
	max_lateness_seconds INTEGER NOT NULL, 
	retry_policy JSON NOT NULL, 
	attempt_count INTEGER NOT NULL, 
	next_attempt_at FLOAT NOT NULL, 
	current_attempt_id VARCHAR, 
	fence INTEGER NOT NULL, 
	cancel_requested_at FLOAT, 
	evidence JSON, 
	last_observation JSON, 
	created_at FLOAT NOT NULL, 
	updated_at FLOAT NOT NULL, 
	completed_at FLOAT, 
	PRIMARY KEY (id), 
	UNIQUE (ledger_id, submission_round), 
	CHECK (submission_round > 0 AND version > 0 AND attempt_count >= 0 AND fence >= 0 AND max_lateness_seconds >= 0), 
	CHECK (execution_type IN ('immediate','scheduled')), 
	CHECK (result_source IS NULL OR result_source IN ('created','already_exists_dir','manual')), 
	CHECK (status IN ('WAITING_DEPENDENCY','QUEUED','CLAIMED','VALIDATING','RUNNING','RETRY_WAIT','RECOVERY_PENDING','UNCERTAIN','SUCCEEDED','FAILED','CANCELLED','EXPIRED','BLOCKED')), 
	FOREIGN KEY(work_id) REFERENCES upload_works (id), 
	FOREIGN KEY(unit_id) REFERENCES upload_units (id), 
	FOREIGN KEY(target_id) REFERENCES upload_targets (id), 
	FOREIGN KEY(ledger_id) REFERENCES directory_ledgers (id), 
	FOREIGN KEY(account_id) REFERENCES accounts (id), 
	FOREIGN KEY(parent_operation_id) REFERENCES directory_operations (id), 
	FOREIGN KEY(previous_operation_id) REFERENCES directory_operations (id), 
	FOREIGN KEY(current_attempt_id) REFERENCES directory_attempts (id)
);

CREATE INDEX dir_ops_claim_due ON directory_operations (next_attempt_at, created_at, id) WHERE status IN ('QUEUED', 'RETRY_WAIT');

CREATE INDEX dir_ops_waiting_parent ON directory_operations (parent_operation_id) WHERE status = 'WAITING_DEPENDENCY' AND parent_operation_id IS NOT NULL;

CREATE INDEX dir_ops_work_id ON directory_operations (work_id, id);

CREATE TABLE fencing_counters (
	id VARCHAR NOT NULL, 
	scope VARCHAR NOT NULL, 
	slot INTEGER NOT NULL, 
	generation INTEGER NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (scope, slot), 
	CHECK (generation > 0)
);

CREATE TABLE idempotency_keys (
	id VARCHAR NOT NULL, 
	scope VARCHAR NOT NULL, 
	"key" VARCHAR NOT NULL, 
	request VARCHAR NOT NULL, 
	http_status INTEGER NOT NULL, 
	response JSON NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (scope, "key")
);

CREATE TABLE schedules (
	id VARCHAR NOT NULL, 
	version INTEGER NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	config JSON NOT NULL, 
	next_fire_at FLOAT, 
	created_at FLOAT NOT NULL, 
	PRIMARY KEY (id), 
	CHECK (version > 0)
);

CREATE TABLE schema_version (
	id VARCHAR NOT NULL, 
	version INTEGER NOT NULL, 
	deployment_id VARCHAR NOT NULL, 
	PRIMARY KEY (id)
);

CREATE TABLE source_roots (
	id VARCHAR NOT NULL, 
	directory VARCHAR NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (directory)
);

CREATE TABLE submission_ledger (
	id VARCHAR NOT NULL, 
	work_id VARCHAR NOT NULL, 
	unit_logical_id VARCHAR NOT NULL, 
	mode VARCHAR NOT NULL, 
	item_key VARCHAR NOT NULL, 
	platform VARCHAR NOT NULL, 
	account_id VARCHAR NOT NULL, 
	current_task_id VARCHAR, 
	round INTEGER NOT NULL, 
	PRIMARY KEY (id), 
	CHECK (round >= 0), 
	UNIQUE (work_id, unit_logical_id, mode, item_key, platform, account_id), 
	FOREIGN KEY(work_id) REFERENCES upload_works (id), 
	FOREIGN KEY(account_id) REFERENCES accounts (id), 
	FOREIGN KEY(current_task_id) REFERENCES tasks (id)
);

CREATE TABLE tasks (
	id VARCHAR NOT NULL, 
	work_id VARCHAR NOT NULL, 
	unit_id VARCHAR NOT NULL, 
	target_id VARCHAR NOT NULL, 
	ledger_id VARCHAR NOT NULL, 
	account_id VARCHAR NOT NULL, 
	previous_task_id VARCHAR, 
	parent_directory_operation_id VARCHAR, 
	submission_round INTEGER NOT NULL, 
	status VARCHAR NOT NULL, 
	version INTEGER NOT NULL, 
	snapshot JSON NOT NULL, 
	execution_type VARCHAR NOT NULL, 
	scheduled_at FLOAT NOT NULL, 
	max_lateness_seconds INTEGER NOT NULL, 
	retry_policy JSON NOT NULL, 
	attempt_count INTEGER NOT NULL, 
	next_attempt_at FLOAT NOT NULL, 
	current_attempt_id VARCHAR, 
	fence INTEGER NOT NULL, 
	cancel_requested_at FLOAT, 
	created_at FLOAT NOT NULL, 
	updated_at FLOAT NOT NULL, 
	completed_at FLOAT, 
	PRIMARY KEY (id), 
	UNIQUE (ledger_id, submission_round), 
	CHECK (submission_round > 0 AND version > 0 AND attempt_count >= 0 AND fence >= 0 AND max_lateness_seconds >= 0), 
	CHECK (execution_type IN ('immediate','scheduled')), 
	CHECK (status IN ('WAITING_DEPENDENCY','QUEUED','CLAIMED','VALIDATING','RUNNING','RETRY_WAIT','RECOVERY_PENDING','UNCERTAIN','SUCCEEDED','FAILED','CANCELLED','EXPIRED','BLOCKED')), 
	FOREIGN KEY(work_id) REFERENCES upload_works (id), 
	FOREIGN KEY(unit_id) REFERENCES upload_units (id), 
	FOREIGN KEY(target_id) REFERENCES upload_targets (id), 
	FOREIGN KEY(ledger_id) REFERENCES submission_ledger (id), 
	FOREIGN KEY(account_id) REFERENCES accounts (id), 
	FOREIGN KEY(previous_task_id) REFERENCES tasks (id), 
	FOREIGN KEY(parent_directory_operation_id) REFERENCES directory_operations (id), 
	FOREIGN KEY(current_attempt_id) REFERENCES attempts (id)
);

CREATE INDEX tasks_account_created ON tasks (account_id, created_at, id);

CREATE INDEX tasks_claim_due ON tasks (next_attempt_at, created_at, id) WHERE status IN ('QUEUED', 'RETRY_WAIT');

CREATE INDEX tasks_created_id ON tasks (created_at, id);

CREATE INDEX tasks_incidents_updated ON tasks (updated_at) WHERE status IN ('FAILED', 'UNCERTAIN', 'EXPIRED');

CREATE INDEX tasks_status_created ON tasks (status, created_at, id);

CREATE INDEX tasks_waiting_parent ON tasks (parent_directory_operation_id) WHERE status = 'WAITING_DEPENDENCY' AND parent_directory_operation_id IS NOT NULL;

CREATE INDEX tasks_work_id ON tasks (work_id, id);

CREATE TABLE workers (
	id VARCHAR NOT NULL, 
	boot_id VARCHAR NOT NULL, 
	pid INTEGER NOT NULL, 
	heartbeat_at FLOAT NOT NULL, 
	status VARCHAR NOT NULL, 
	PRIMARY KEY (id)
);

CREATE TABLE account_blocks (
	id VARCHAR NOT NULL, 
	account_id VARCHAR NOT NULL, 
	reason VARCHAR NOT NULL, 
	owner VARCHAR NOT NULL, 
	created_at FLOAT NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (account_id, reason, owner), 
	FOREIGN KEY(account_id) REFERENCES accounts (id)
);

CREATE TABLE account_maintenance (
	id VARCHAR NOT NULL, 
	account_id VARCHAR, 
	platform VARCHAR DEFAULT 'bilibili' NOT NULL, 
	kind VARCHAR NOT NULL, 
	status VARCHAR NOT NULL, 
	generation INTEGER NOT NULL, 
	expected_mid VARCHAR, 
	old_credential_reference VARCHAR, 
	credential_reference VARCHAR, 
	execution JSON NOT NULL, 
	result JSON, 
	error VARCHAR, 
	created_at FLOAT NOT NULL, 
	updated_at FLOAT NOT NULL, 
	PRIMARY KEY (id), 
	CHECK (platform IN ('bilibili','baidu')), 
	CHECK (generation > 0), 
	CHECK (kind IN ('login','renew','validate')), 
	CHECK (status IN ('WAITING','READY','STARTING','RUNNING','VERIFYING','SUCCEEDED','FAILED','UNCERTAIN')), 
	FOREIGN KEY(account_id) REFERENCES accounts (id)
);

CREATE UNIQUE INDEX one_active_account_maintenance ON account_maintenance (account_id) WHERE status IN ('WAITING', 'READY', 'STARTING', 'RUNNING', 'VERIFYING', 'UNCERTAIN');

CREATE TABLE collection_creations (
	id VARCHAR NOT NULL, 
	account_id VARCHAR NOT NULL, 
	name VARCHAR NOT NULL, 
	season_id INTEGER, 
	PRIMARY KEY (id), 
	UNIQUE (account_id, name), 
	FOREIGN KEY(account_id) REFERENCES accounts (id)
);

CREATE TABLE collection_jobs (
	id VARCHAR NOT NULL, 
	task_id VARCHAR NOT NULL, 
	account_id VARCHAR NOT NULL, 
	name VARCHAR NOT NULL, 
	state VARCHAR NOT NULL, 
	aid INTEGER, 
	bvid VARCHAR, 
	season_id INTEGER, 
	match_count INTEGER, 
	add_sent BOOLEAN DEFAULT '0' NOT NULL, 
	error VARCHAR, 
	owner VARCHAR, 
	due FLOAT NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (task_id), 
	FOREIGN KEY(task_id) REFERENCES tasks (id), 
	FOREIGN KEY(account_id) REFERENCES accounts (id)
);

CREATE TABLE engine_operations (
	id VARCHAR NOT NULL, 
	platform VARCHAR NOT NULL, 
	owner_kind VARCHAR NOT NULL, 
	task_id VARCHAR, 
	directory_operation_id VARCHAR, 
	submission_round INTEGER NOT NULL, 
	account_id VARCHAR NOT NULL, 
	remote_user_id VARCHAR NOT NULL, 
	input_digest VARCHAR NOT NULL, 
	frozen_input JSON NOT NULL, 
	engine_build_id VARCHAR, 
	checkpoint_ref VARCHAR, 
	accepted_at FLOAT, 
	finalize_intent JSON, 
	created_at FLOAT NOT NULL, 
	updated_at FLOAT NOT NULL, 
	PRIMARY KEY (id), 
	CHECK (platform IN ('baidu','bilibili','fake')), 
	CHECK (owner_kind IN ('task','directory_operation')), 
	CHECK (submission_round > 0), 
	CHECK ((owner_kind = 'task' AND task_id IS NOT NULL AND directory_operation_id IS NULL) OR (owner_kind = 'directory_operation' AND directory_operation_id IS NOT NULL AND task_id IS NULL)), 
	FOREIGN KEY(task_id) REFERENCES tasks (id), 
	FOREIGN KEY(directory_operation_id) REFERENCES directory_operations (id), 
	FOREIGN KEY(account_id) REFERENCES accounts (id)
);

CREATE UNIQUE INDEX one_engine_op_per_dir_round ON engine_operations (directory_operation_id, submission_round) WHERE directory_operation_id IS NOT NULL;

CREATE UNIQUE INDEX one_engine_op_per_task_round ON engine_operations (task_id, submission_round) WHERE task_id IS NOT NULL;

CREATE TABLE events (
	id VARCHAR NOT NULL, 
	aggregate_id VARCHAR NOT NULL, 
	sequence INTEGER NOT NULL, 
	task_id VARCHAR, 
	attempt_id VARCHAR, 
	directory_operation_id VARCHAR, 
	directory_attempt_id VARCHAR, 
	type VARCHAR NOT NULL, 
	payload JSON NOT NULL, 
	created_at FLOAT NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (aggregate_id, sequence), 
	CHECK (sequence > 0), 
	FOREIGN KEY(task_id) REFERENCES tasks (id), 
	FOREIGN KEY(attempt_id) REFERENCES attempts (id), 
	FOREIGN KEY(directory_operation_id) REFERENCES directory_operations (id), 
	FOREIGN KEY(directory_attempt_id) REFERENCES directory_attempts (id)
);

CREATE TABLE leases (
	id INTEGER NOT NULL, 
	scope VARCHAR NOT NULL, 
	slot INTEGER NOT NULL, 
	owner_kind VARCHAR DEFAULT 'task' NOT NULL, 
	attempt_id VARCHAR, 
	directory_attempt_id VARCHAR, 
	generation INTEGER NOT NULL, 
	expires_at FLOAT NOT NULL, 
	released_at FLOAT, 
	PRIMARY KEY (id), 
	CHECK (slot >= 0 AND generation > 0), 
	CHECK (owner_kind IN ('task','directory_operation')), 
	CHECK ((owner_kind = 'task' AND attempt_id IS NOT NULL AND directory_attempt_id IS NULL) OR (owner_kind = 'directory_operation' AND directory_attempt_id IS NOT NULL AND attempt_id IS NULL)), 
	FOREIGN KEY(attempt_id) REFERENCES attempts (id), 
	FOREIGN KEY(directory_attempt_id) REFERENCES directory_attempts (id)
);

CREATE INDEX leases_active_attempt ON leases (attempt_id) WHERE released_at IS NULL AND attempt_id IS NOT NULL;

CREATE INDEX leases_active_dir_attempt ON leases (directory_attempt_id) WHERE released_at IS NULL AND directory_attempt_id IS NOT NULL;

CREATE UNIQUE INDEX one_occupied_slot ON leases (scope, slot) WHERE released_at IS NULL;

CREATE TABLE receipts (
	id VARCHAR NOT NULL, 
	task_id VARCHAR NOT NULL, 
	attempt_id VARCHAR NOT NULL, 
	source VARCHAR NOT NULL, 
	fake BOOLEAN NOT NULL, 
	evidence JSON NOT NULL, 
	review_status JSON, 
	last_query_at FLOAT, 
	query_started_at FLOAT, 
	query_generation INTEGER DEFAULT '0' NOT NULL, 
	query_error VARCHAR, 
	PRIMARY KEY (id), 
	UNIQUE (task_id), 
	FOREIGN KEY(task_id) REFERENCES tasks (id), 
	FOREIGN KEY(attempt_id) REFERENCES attempts (id)
);

CREATE TABLE remote_queries (
	id VARCHAR NOT NULL, 
	account_id VARCHAR NOT NULL, 
	task_id VARCHAR, 
	directory_operation_id VARCHAR, 
	status VARCHAR NOT NULL, 
	generation INTEGER NOT NULL, 
	execution JSON NOT NULL, 
	result JSON, 
	error VARCHAR, 
	started_at FLOAT NOT NULL, 
	ended_at FLOAT, 
	PRIMARY KEY (id), 
	CHECK (status IN ('STARTING','RUNNING','FINISHED','UNCERTAIN')), 
	CHECK (generation > 0), 
	CHECK ((task_id IS NOT NULL AND directory_operation_id IS NULL) OR (directory_operation_id IS NOT NULL AND task_id IS NULL)), 
	FOREIGN KEY(account_id) REFERENCES accounts (id), 
	FOREIGN KEY(task_id) REFERENCES tasks (id), 
	FOREIGN KEY(directory_operation_id) REFERENCES directory_operations (id)
);

CREATE UNIQUE INDEX one_dir_remote_query_gen ON remote_queries (directory_operation_id, generation) WHERE directory_operation_id IS NOT NULL;

CREATE UNIQUE INDEX one_task_remote_query_gen ON remote_queries (task_id, generation) WHERE task_id IS NOT NULL;

CREATE TABLE resolutions (
	id VARCHAR NOT NULL, 
	task_id VARCHAR, 
	attempt_id VARCHAR, 
	directory_operation_id VARCHAR, 
	directory_attempt_id VARCHAR, 
	conclusion VARCHAR NOT NULL, 
	reason VARCHAR NOT NULL, 
	evidence_refs JSON NOT NULL, 
	source VARCHAR NOT NULL, 
	created_at FLOAT NOT NULL, 
	PRIMARY KEY (id), 
	CHECK ((task_id IS NOT NULL AND attempt_id IS NOT NULL AND directory_operation_id IS NULL AND directory_attempt_id IS NULL) OR (directory_operation_id IS NOT NULL AND directory_attempt_id IS NOT NULL AND task_id IS NULL AND attempt_id IS NULL)), 
	FOREIGN KEY(task_id) REFERENCES tasks (id), 
	FOREIGN KEY(attempt_id) REFERENCES attempts (id), 
	FOREIGN KEY(directory_operation_id) REFERENCES directory_operations (id), 
	FOREIGN KEY(directory_attempt_id) REFERENCES directory_attempts (id)
);

CREATE TABLE schedule_runs (
	id VARCHAR NOT NULL, 
	schedule_id VARCHAR NOT NULL, 
	version INTEGER NOT NULL, 
	planned_at FLOAT NOT NULL, 
	started_at FLOAT NOT NULL, 
	first_missed_at FLOAT NOT NULL, 
	merged_count INTEGER NOT NULL, 
	config JSON NOT NULL, 
	status VARCHAR NOT NULL, 
	candidates JSON, 
	owner VARCHAR, 
	generation INTEGER NOT NULL, 
	expires_at FLOAT, 
	error VARCHAR, 
	PRIMARY KEY (id), 
	UNIQUE (schedule_id, version, planned_at), 
	CHECK (status IN ('PENDING','DISPATCHING','COMPLETED','COMPLETED_WITH_ERRORS','SKIPPED')), 
	FOREIGN KEY(schedule_id) REFERENCES schedules (id)
);

CREATE INDEX schedule_runs_active ON schedule_runs (status, expires_at) WHERE status IN ('PENDING', 'DISPATCHING');

CREATE INDEX schedule_runs_schedule_planned ON schedule_runs (schedule_id, planned_at);

CREATE TABLE schedule_versions (
	id VARCHAR NOT NULL, 
	schedule_id VARCHAR NOT NULL, 
	version INTEGER NOT NULL, 
	config JSON NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (schedule_id, version), 
	FOREIGN KEY(schedule_id) REFERENCES schedules (id)
);

CREATE TABLE upload_works (
	id VARCHAR NOT NULL, 
	root_id VARCHAR NOT NULL, 
	manifest JSON NOT NULL, 
	manifest_path VARCHAR, 
	config_version VARCHAR, 
	source JSON, 
	created_at FLOAT NOT NULL, 
	updated_at FLOAT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(root_id) REFERENCES source_roots (id)
);

CREATE INDEX upload_works_created_id ON upload_works (created_at, id);

CREATE TABLE schedule_run_works (
	id VARCHAR NOT NULL, 
	run_id VARCHAR NOT NULL, 
	directory VARCHAR NOT NULL, 
	work_id VARCHAR, 
	status VARCHAR NOT NULL, 
	error JSON, 
	PRIMARY KEY (id), 
	UNIQUE (run_id, directory), 
	FOREIGN KEY(run_id) REFERENCES schedule_runs (id), 
	FOREIGN KEY(work_id) REFERENCES upload_works (id)
);

CREATE TABLE submission_batches (
	id VARCHAR NOT NULL, 
	work_id VARCHAR NOT NULL, 
	root_id VARCHAR NOT NULL, 
	config_version VARCHAR, 
	manifest_snapshot JSON NOT NULL, 
	source JSON, 
	kind VARCHAR NOT NULL, 
	execution_type VARCHAR NOT NULL, 
	created_at FLOAT NOT NULL, 
	PRIMARY KEY (id), 
	CHECK (kind IN ('video','file_set','mixed')), 
	CHECK (execution_type IN ('immediate','scheduled')), 
	FOREIGN KEY(work_id) REFERENCES upload_works (id), 
	FOREIGN KEY(root_id) REFERENCES source_roots (id)
);

CREATE INDEX submission_batches_created_id ON submission_batches (created_at, id);

CREATE INDEX submission_batches_reuse ON submission_batches (work_id, root_id, execution_type, config_version, created_at);

CREATE TABLE upload_units (
	id VARCHAR NOT NULL, 
	work_id VARCHAR NOT NULL, 
	logical_id VARCHAR NOT NULL, 
	mode VARCHAR NOT NULL, 
	snapshot JSON NOT NULL, 
	PRIMARY KEY (id), 
	CHECK (mode IN ('multipart','independent','file_set')), 
	FOREIGN KEY(work_id) REFERENCES upload_works (id)
);

CREATE TABLE batch_members (
	id VARCHAR NOT NULL, 
	batch_id VARCHAR NOT NULL, 
	member_kind VARCHAR NOT NULL, 
	task_id VARCHAR, 
	directory_operation_id VARCHAR, 
	ownership VARCHAR NOT NULL, 
	position INTEGER NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (batch_id, position), 
	CHECK (member_kind IN ('task','directory_operation')), 
	CHECK (ownership IN ('owned','referenced_terminal')), 
	CHECK ((member_kind = 'task' AND task_id IS NOT NULL AND directory_operation_id IS NULL) OR (member_kind = 'directory_operation' AND directory_operation_id IS NOT NULL AND task_id IS NULL)), 
	FOREIGN KEY(batch_id) REFERENCES submission_batches (id), 
	FOREIGN KEY(task_id) REFERENCES tasks (id), 
	FOREIGN KEY(directory_operation_id) REFERENCES directory_operations (id)
);

CREATE TABLE schedule_run_directory_operations (
	id VARCHAR NOT NULL, 
	run_id VARCHAR NOT NULL, 
	run_work_id VARCHAR NOT NULL, 
	directory_operation_id VARCHAR NOT NULL, 
	created BOOLEAN NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (run_work_id, directory_operation_id), 
	FOREIGN KEY(run_id) REFERENCES schedule_runs (id), 
	FOREIGN KEY(run_work_id) REFERENCES schedule_run_works (id), 
	FOREIGN KEY(directory_operation_id) REFERENCES directory_operations (id)
);

CREATE TABLE schedule_run_tasks (
	id VARCHAR NOT NULL, 
	run_id VARCHAR NOT NULL, 
	run_work_id VARCHAR NOT NULL, 
	task_id VARCHAR NOT NULL, 
	created BOOLEAN NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (run_work_id, task_id), 
	FOREIGN KEY(run_id) REFERENCES schedule_runs (id), 
	FOREIGN KEY(run_work_id) REFERENCES schedule_run_works (id), 
	FOREIGN KEY(task_id) REFERENCES tasks (id)
);

CREATE TABLE upload_targets (
	id VARCHAR NOT NULL, 
	unit_id VARCHAR NOT NULL, 
	account_id VARCHAR NOT NULL, 
	platform VARCHAR NOT NULL, 
	enabled BOOLEAN NOT NULL, 
	options JSON NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(unit_id) REFERENCES upload_units (id), 
	FOREIGN KEY(account_id) REFERENCES accounts (id)
);
