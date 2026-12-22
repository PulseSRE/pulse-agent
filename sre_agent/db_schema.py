"""PostgreSQL table schemas for Pulse Agent.

Schemas are PostgreSQL-native and are passed directly to ``Database.executescript()``.
"""

INCIDENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id SERIAL PRIMARY KEY,
    timestamp TEXT NOT NULL,
    query TEXT NOT NULL,
    query_keywords TEXT NOT NULL,
    tool_sequence TEXT NOT NULL,
    resolution TEXT NOT NULL,
    outcome TEXT DEFAULT 'unknown',
    namespace TEXT DEFAULT '',
    resource_type TEXT DEFAULT '',
    error_type TEXT DEFAULT '',
    tool_count INTEGER DEFAULT 0,
    rejected_tools INTEGER DEFAULT 0,
    duration_seconds REAL DEFAULT 0,
    score REAL DEFAULT 0,
    owner TEXT NOT NULL DEFAULT ''
);
"""

RUNBOOKS_SCHEMA = """
CREATE TABLE IF NOT EXISTS runbooks (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    trigger_keywords TEXT NOT NULL,
    tool_sequence TEXT NOT NULL,
    success_count INTEGER DEFAULT 1,
    failure_count INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    source_incident_id INTEGER
);
"""

PATTERNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS patterns (
    id SERIAL PRIMARY KEY,
    pattern_type TEXT NOT NULL,
    description TEXT NOT NULL,
    keywords TEXT NOT NULL,
    incident_ids TEXT NOT NULL,
    frequency INTEGER DEFAULT 1,
    last_seen TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    metadata TEXT DEFAULT '{}'
);
"""

METRICS_SCHEMA = """
CREATE TABLE IF NOT EXISTS metrics (
    id SERIAL PRIMARY KEY,
    timestamp TEXT NOT NULL,
    metric_name TEXT NOT NULL,
    value REAL NOT NULL,
    time_window TEXT DEFAULT 'session'
);
"""

ACTIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS actions (
    id TEXT PRIMARY KEY,
    finding_id TEXT,
    timestamp BIGINT,
    category TEXT,
    tool TEXT,
    input TEXT,
    status TEXT DEFAULT 'pending',
    before_state TEXT,
    after_state TEXT,
    error TEXT,
    reasoning TEXT,
    duration_ms INTEGER,
    rollback_available INTEGER DEFAULT 0,
    rollback_action TEXT,
    resources TEXT,
    verification_status TEXT,
    verification_evidence TEXT,
    verification_timestamp BIGINT,
    outcome TEXT NOT NULL DEFAULT 'unknown'
);
"""

INVESTIGATIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS investigations (
    id TEXT PRIMARY KEY,
    finding_id TEXT,
    timestamp INTEGER,
    category TEXT,
    severity TEXT,
    status TEXT,
    summary TEXT,
    suspected_cause TEXT,
    recommended_fix TEXT,
    confidence REAL,
    error TEXT,
    resources TEXT,
    evidence TEXT,
    alternatives_considered TEXT,
    evidence_detail TEXT
);
"""

CONTEXT_ENTRIES_SCHEMA = """
CREATE TABLE IF NOT EXISTS context_entries (
    id SERIAL PRIMARY KEY,
    source TEXT NOT NULL,
    category TEXT NOT NULL,
    summary TEXT NOT NULL,
    details TEXT NOT NULL,
    timestamp BIGINT NOT NULL,
    namespace TEXT DEFAULT '',
    resources TEXT DEFAULT '[]',
    owner TEXT NOT NULL DEFAULT ''
);
"""

FINDINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS findings (
    id TEXT PRIMARY KEY,
    cluster TEXT NOT NULL,
    namespace TEXT DEFAULT '',
    resource TEXT DEFAULT '',
    severity TEXT DEFAULT 'info',
    message TEXT NOT NULL,
    timestamp BIGINT,
    resolved INTEGER DEFAULT 0
);
"""

VIEWS_SCHEMA = """
CREATE TABLE IF NOT EXISTS views (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT DEFAULT '',
    icon TEXT DEFAULT '',
    layout TEXT NOT NULL,
    positions TEXT DEFAULT '{}',
    view_type TEXT NOT NULL DEFAULT 'custom',
    status TEXT NOT NULL DEFAULT 'active',
    trigger_source TEXT NOT NULL DEFAULT 'user',
    finding_id TEXT,
    cluster_id TEXT NOT NULL DEFAULT '',
    claimed_by TEXT,
    claimed_at TEXT,
    visibility TEXT NOT NULL DEFAULT 'private',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

VIEW_VERSIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS view_versions (
    id SERIAL PRIMARY KEY,
    view_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    action TEXT NOT NULL,
    layout TEXT NOT NULL,
    positions TEXT DEFAULT '{}',
    title TEXT NOT NULL,
    description TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
"""

TOOL_USAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_usage (
    id              SERIAL PRIMARY KEY,
    timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    session_id      TEXT NOT NULL,
    turn_number     INTEGER NOT NULL,
    agent_mode      TEXT NOT NULL,
    tool_name       TEXT NOT NULL,
    tool_category   TEXT,
    input_summary   JSONB,
    status          TEXT NOT NULL,
    error_message   TEXT,
    error_category  TEXT,
    duration_ms     INTEGER,
    result_bytes    INTEGER,
    requires_confirmation BOOLEAN DEFAULT FALSE,
    was_confirmed   BOOLEAN,
    tool_source     TEXT DEFAULT 'native'
);
"""

TOOL_TURNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_turns (
    id              SERIAL PRIMARY KEY,
    timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    session_id      TEXT NOT NULL,
    turn_number     INTEGER NOT NULL,
    agent_mode      TEXT NOT NULL,
    query_summary   TEXT,
    tools_offered   TEXT[],
    tools_called    TEXT[],
    feedback        TEXT,
    input_tokens    INTEGER,
    output_tokens   INTEGER,
    cache_read_tokens INTEGER,
    cache_creation_tokens INTEGER,
    UNIQUE(session_id, turn_number)
);
"""

TOOL_USAGE_INDEX_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_tool_usage_timestamp ON tool_usage(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_tool_usage_tool_name ON tool_usage(tool_name);
CREATE INDEX IF NOT EXISTS idx_tool_usage_session ON tool_usage(session_id);
CREATE INDEX IF NOT EXISTS idx_tool_usage_mode ON tool_usage(agent_mode);
CREATE INDEX IF NOT EXISTS idx_tool_usage_status ON tool_usage(status);
CREATE INDEX IF NOT EXISTS idx_tool_turns_session ON tool_turns(session_id);
CREATE INDEX IF NOT EXISTS idx_tool_turns_feedback ON tool_turns(feedback) WHERE feedback IS NOT NULL;
"""

PROMQL_QUERIES_SCHEMA = """
CREATE TABLE IF NOT EXISTS promql_queries (
    id SERIAL PRIMARY KEY,
    query_hash TEXT NOT NULL,
    query_template TEXT NOT NULL,
    category TEXT DEFAULT '',
    success_count INT DEFAULT 0,
    failure_count INT DEFAULT 0,
    last_success TIMESTAMPTZ,
    last_failure TIMESTAMPTZ,
    avg_series_count FLOAT DEFAULT 0,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(query_hash)
);
"""

SCAN_RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS scan_runs (
    id SERIAL PRIMARY KEY,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    duration_ms INTEGER,
    total_findings INTEGER,
    scanner_results JSONB,
    session_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_scan_runs_timestamp ON scan_runs (timestamp DESC);
"""

INDEX_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_incidents_keywords ON incidents(query_keywords);
CREATE INDEX IF NOT EXISTS idx_incidents_error_type ON incidents(error_type);
CREATE INDEX IF NOT EXISTS idx_runbooks_keywords ON runbooks(trigger_keywords);
CREATE INDEX IF NOT EXISTS idx_patterns_keywords ON patterns(keywords);
CREATE INDEX IF NOT EXISTS idx_actions_status ON actions(status);
CREATE INDEX IF NOT EXISTS idx_actions_ts ON actions(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_actions_category ON actions(category);
CREATE INDEX IF NOT EXISTS idx_findings_cluster ON findings(cluster);
CREATE INDEX IF NOT EXISTS idx_investigations_ts ON investigations(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_investigations_finding ON investigations(finding_id);
CREATE INDEX IF NOT EXISTS idx_context_entries_ts ON context_entries(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_context_entries_ns ON context_entries(namespace);
CREATE INDEX IF NOT EXISTS idx_views_owner ON views(owner);
CREATE UNIQUE INDEX IF NOT EXISTS idx_views_owner_title ON views(owner, title);
CREATE INDEX IF NOT EXISTS idx_view_versions_view ON view_versions(view_id, version DESC);
"""

EVAL_RUNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS eval_runs (
    id              SERIAL PRIMARY KEY,
    timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    suite_name      TEXT NOT NULL,
    source          TEXT NOT NULL DEFAULT 'cli',
    model           TEXT DEFAULT '',
    scenario_count  INTEGER NOT NULL,
    passed_count    INTEGER NOT NULL,
    gate_passed     BOOLEAN NOT NULL,
    average_overall REAL NOT NULL,
    dimensions      JSONB,
    blocker_counts  JSONB,
    scenarios       JSONB,
    prompt_audit    JSONB,
    judge_avg       REAL
);
CREATE INDEX IF NOT EXISTS idx_eval_runs_suite ON eval_runs(suite_name, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_eval_runs_ts ON eval_runs(timestamp DESC);
"""

CHAT_SESSIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_sessions (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT 'New Chat',
    agent_mode TEXT NOT NULL DEFAULT 'auto',
    message_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_chat_sessions_owner ON chat_sessions(owner);
CREATE INDEX IF NOT EXISTS idx_chat_sessions_updated ON chat_sessions(updated_at DESC);
"""

CHAT_MESSAGES_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_messages (
    id SERIAL PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    components_json TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id);
"""

SKILL_USAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS skill_usage (
    id              SERIAL PRIMARY KEY,
    timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    session_id      TEXT NOT NULL,
    user_id         TEXT NOT NULL,
    skill_name      TEXT NOT NULL,
    skill_version   INTEGER NOT NULL DEFAULT 1,
    query_summary   TEXT,
    tools_called    TEXT[],
    tool_count      INTEGER DEFAULT 0,
    handoff_from    TEXT,
    handoff_to      TEXT,
    duration_ms     INTEGER,
    input_tokens    INTEGER,
    output_tokens   INTEGER,
    feedback        TEXT,
    eval_score      REAL
);
CREATE INDEX IF NOT EXISTS idx_skill_usage_skill ON skill_usage(skill_name, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_skill_usage_user ON skill_usage(user_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_skill_usage_session ON skill_usage(session_id);
"""

PROMPT_LOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS prompt_log (
    id              SERIAL PRIMARY KEY,
    timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    session_id      TEXT NOT NULL,
    turn_number     INTEGER NOT NULL,
    skill_name      TEXT NOT NULL,
    skill_version   INTEGER NOT NULL,
    prompt_hash     TEXT NOT NULL,
    static_chars    INTEGER NOT NULL,
    dynamic_chars   INTEGER NOT NULL,
    total_tokens    INTEGER NOT NULL,
    sections        JSONB,
    input_tokens    INTEGER,
    output_tokens   INTEGER,
    cache_read_tokens INTEGER,
    cache_creation_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS idx_prompt_log_session ON prompt_log(session_id);
CREATE INDEX IF NOT EXISTS idx_prompt_log_hash ON prompt_log(prompt_hash);
CREATE INDEX IF NOT EXISTS idx_prompt_log_skill ON prompt_log(skill_name, timestamp DESC);
"""

TOOL_PREDICTIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_predictions (
    token       TEXT NOT NULL,
    tool_name   TEXT NOT NULL,
    score       FLOAT NOT NULL DEFAULT 1.0,
    hit_count   DOUBLE PRECISION NOT NULL DEFAULT 1,
    miss_count  DOUBLE PRECISION NOT NULL DEFAULT 0,
    last_seen   TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (token, tool_name)
);
CREATE INDEX IF NOT EXISTS idx_tool_predictions_token ON tool_predictions(token);
"""

TOOL_COOCCURRENCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_cooccurrence (
    tool_a      TEXT NOT NULL,
    tool_b      TEXT NOT NULL,
    frequency   INT NOT NULL DEFAULT 1,
    PRIMARY KEY (tool_a, tool_b)
);
"""

SKILL_SELECTION_LOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS skill_selection_log (
    id              SERIAL PRIMARY KEY,
    timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    session_id      TEXT NOT NULL,
    query_summary   TEXT NOT NULL,
    channel_scores  JSONB NOT NULL,
    fused_scores    JSONB NOT NULL,
    selected_skill  TEXT NOT NULL,
    threshold_used  FLOAT NOT NULL,
    conflicts_detected JSONB,
    skill_overridden TEXT,
    tools_requested_missing TEXT[],
    selection_ms    INTEGER,
    incident_priority TEXT,
    channel_weights JSONB
);
CREATE INDEX IF NOT EXISTS idx_skill_selection_log_ts ON skill_selection_log(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_skill_selection_log_skill ON skill_selection_log(selected_skill);
CREATE INDEX IF NOT EXISTS idx_skill_selection_log_session ON skill_selection_log(session_id);
"""

POSTMORTEMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS postmortems (
    id TEXT PRIMARY KEY,
    incident_type TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    timeline TEXT,
    root_cause TEXT,
    contributing_factors JSONB,
    blast_radius JSONB,
    actions_taken JSONB,
    prevention JSONB,
    metrics_impact TEXT,
    confidence FLOAT DEFAULT 0.0,
    generated_at BIGINT DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_postmortems_type ON postmortems(incident_type);
"""

SLO_DEFINITIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS slo_definitions (
    id SERIAL PRIMARY KEY,
    service_name TEXT NOT NULL,
    slo_type TEXT NOT NULL,
    target FLOAT NOT NULL,
    window_days INTEGER DEFAULT 30,
    description TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(service_name, slo_type)
);
"""

PLAN_EXECUTIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS plan_executions (
    id              TEXT PRIMARY KEY,
    timestamp       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    template_id     TEXT NOT NULL,
    template_name   TEXT NOT NULL,
    incident_type   TEXT NOT NULL,
    finding_id      TEXT,
    status          TEXT NOT NULL,
    phases_total    INTEGER NOT NULL,
    phases_completed INTEGER NOT NULL,
    total_duration_ms INTEGER,
    phase_details   JSONB,
    confidence      FLOAT DEFAULT 0.0,
    postmortem_id   TEXT
);
CREATE INDEX IF NOT EXISTS idx_plan_executions_template ON plan_executions(template_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_plan_executions_ts ON plan_executions(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_plan_executions_status ON plan_executions(status);
"""

USER_EVENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_events (
    id          SERIAL PRIMARY KEY,
    timestamp   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    session_id  TEXT NOT NULL,
    user_id     TEXT NOT NULL DEFAULT '',
    event_type  TEXT NOT NULL,
    page        TEXT NOT NULL DEFAULT '',
    data        JSONB DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_user_events_ts ON user_events(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_user_events_page ON user_events(page, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_user_events_type ON user_events(event_type);
"""

INBOX_ITEMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox_items (
    id TEXT PRIMARY KEY,
    item_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new',
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    severity TEXT,
    priority_score REAL NOT NULL DEFAULT 0,
    confidence REAL DEFAULT 0,
    noise_score REAL DEFAULT 0,
    namespace TEXT,
    resources TEXT DEFAULT '[]',
    correlation_key TEXT,
    claimed_by TEXT,
    claimed_at BIGINT,
    created_by TEXT NOT NULL,
    due_date BIGINT,
    finding_id TEXT,
    view_id TEXT,
    cluster_id TEXT,
    pinned_by TEXT DEFAULT '[]',
    metadata TEXT DEFAULT '{}',
    created_at BIGINT NOT NULL,
    updated_at BIGINT NOT NULL,
    resolved_at BIGINT,
    snoozed_until BIGINT
);

CREATE INDEX IF NOT EXISTS idx_inbox_items_status ON inbox_items (status);
CREATE INDEX IF NOT EXISTS idx_inbox_items_type ON inbox_items (item_type);
CREATE INDEX IF NOT EXISTS idx_inbox_items_correlation ON inbox_items (correlation_key);
CREATE INDEX IF NOT EXISTS idx_inbox_items_cluster ON inbox_items (cluster_id);
CREATE INDEX IF NOT EXISTS idx_inbox_items_priority ON inbox_items (priority_score DESC);
CREATE INDEX IF NOT EXISTS idx_inbox_items_claimed_by ON inbox_items (claimed_by);
CREATE INDEX IF NOT EXISTS idx_inbox_items_namespace ON inbox_items (namespace);
CREATE INDEX IF NOT EXISTS idx_inbox_items_finding_id ON inbox_items (finding_id);
"""

USER_INTERACTIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_interactions (
    id SERIAL PRIMARY KEY,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    actor TEXT NOT NULL,
    interaction_type TEXT NOT NULL,
    item_id TEXT,
    action_id TEXT,
    decision TEXT DEFAULT '',
    metadata JSONB DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_user_interactions_actor ON user_interactions(actor);
CREATE INDEX IF NOT EXISTS idx_user_interactions_type ON user_interactions(interaction_type);
CREATE INDEX IF NOT EXISTS idx_user_interactions_item ON user_interactions(item_id);
"""

ALL_SCHEMAS = (
    INCIDENTS_SCHEMA
    + RUNBOOKS_SCHEMA
    + PATTERNS_SCHEMA
    + METRICS_SCHEMA
    + ACTIONS_SCHEMA
    + INVESTIGATIONS_SCHEMA
    + CONTEXT_ENTRIES_SCHEMA
    + FINDINGS_SCHEMA
    + VIEWS_SCHEMA
    + VIEW_VERSIONS_SCHEMA
    + TOOL_USAGE_SCHEMA
    + TOOL_TURNS_SCHEMA
    + INDEX_SCHEMA
    + TOOL_USAGE_INDEX_SCHEMA
    + PROMQL_QUERIES_SCHEMA
    + SCAN_RUNS_SCHEMA
    + EVAL_RUNS_SCHEMA
    + CHAT_SESSIONS_SCHEMA
    + CHAT_MESSAGES_SCHEMA
    + SKILL_USAGE_SCHEMA
    + PROMPT_LOG_SCHEMA
    + TOOL_PREDICTIONS_SCHEMA
    + TOOL_COOCCURRENCE_SCHEMA
    + SKILL_SELECTION_LOG_SCHEMA
    + POSTMORTEMS_SCHEMA
    + SLO_DEFINITIONS_SCHEMA
    + PLAN_EXECUTIONS_SCHEMA
    + USER_EVENTS_SCHEMA
    + INBOX_ITEMS_SCHEMA
    + USER_INTERACTIONS_SCHEMA
)

OPERATIONAL_FLAGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS operational_flags (
    key TEXT PRIMARY KEY,
    value BOOLEAN NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by TEXT
);
"""

EPISODES_SCHEMA = """
CREATE TABLE IF NOT EXISTS episodes (
    id                TEXT PRIMARY KEY,
    status            TEXT NOT NULL DEFAULT 'open',
    cause_category    TEXT NOT NULL,
    cause_title       TEXT NOT NULL,
    cause_finding_id  TEXT,
    cause_layer       INTEGER NOT NULL,
    started_at        BIGINT NOT NULL,
    ended_at          BIGINT,
    last_seen_at      BIGINT NOT NULL,
    symptom_count     INTEGER NOT NULL DEFAULT 0,
    namespaces        TEXT NOT NULL DEFAULT '[]',
    correlation_key   TEXT NOT NULL,
    recurrence_of     TEXT,
    dismissed_by      TEXT
);

CREATE INDEX IF NOT EXISTS idx_episodes_status ON episodes (status);
CREATE INDEX IF NOT EXISTS idx_episodes_corr   ON episodes (correlation_key);

-- One row per finding attached to an episode. Detachment is recorded rather
-- than deleted: an operator saying "this was not caused by that" is the only
-- ground truth this system ever gets about its own correlation, and throwing
-- it away would waste the most valuable signal the product produces.
CREATE TABLE IF NOT EXISTS episode_symptoms (
    episode_id      TEXT NOT NULL,
    correlation_key TEXT NOT NULL,
    category        TEXT NOT NULL,
    title           TEXT NOT NULL,
    namespace       TEXT NOT NULL DEFAULT '',
    attached_at     BIGINT NOT NULL,
    detached_at     BIGINT,
    detached_by     TEXT,
    PRIMARY KEY (episode_id, correlation_key)
);

CREATE INDEX IF NOT EXISTS idx_episode_symptoms_key ON episode_symptoms (correlation_key);
"""

INBOX_MUTES_SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox_mutes (
    correlation_key TEXT PRIMARY KEY,
    muted_until     BIGINT,
    muted_by        TEXT NOT NULL,
    reason          TEXT NOT NULL,
    created_at      BIGINT NOT NULL
);
"""


CLUSTER_MEMORY_SCHEMA = """
-- What Pulse knows about THIS cluster, as opposed to what it knows about
-- Kubernetes. Facts an operator states or the agent establishes: ownership,
-- retention windows, GitOps topology, local conventions.
CREATE TABLE IF NOT EXISTS environment_facts (
    scope        TEXT NOT NULL,
    fact_key     TEXT NOT NULL,
    fact_value   TEXT NOT NULL,
    source       TEXT NOT NULL DEFAULT '',
    confidence   REAL NOT NULL DEFAULT 0.8,
    created_at   BIGINT NOT NULL,
    updated_at   BIGINT NOT NULL,
    PRIMARY KEY (scope, fact_key)
);

CREATE INDEX IF NOT EXISTS idx_environment_facts_scope ON environment_facts(scope);

-- Learned norms per workload, so "600MB" can be reported as "three times this
-- service's normal" rather than as a number with no reference point.
CREATE TABLE IF NOT EXISTS workload_baselines (
    namespace     TEXT NOT NULL,
    workload      TEXT NOT NULL,
    metric        TEXT NOT NULL,
    p50           REAL NOT NULL,
    p95           REAL NOT NULL,
    sample_count  INTEGER NOT NULL DEFAULT 0,
    window_hours  INTEGER NOT NULL DEFAULT 24,
    updated_at    BIGINT NOT NULL,
    PRIMARY KEY (namespace, workload, metric)
);

CREATE INDEX IF NOT EXISTS idx_workload_baselines_ns ON workload_baselines(namespace, workload);
"""


LEARNING_CANDIDATES_SCHEMA = """
-- Trajectories held between an investigation and the verdict on its fix.
--
-- This lived in a dict on a module global, which meant every pod restart wiped
-- the pending set. The gate records a candidate at investigation time and
-- promotes it only when verification confirms the fix on a LATER scan cycle, so
-- an in-memory store could only ever learn from an investigation whose
-- verification happened to land in the same pod lifetime. In practice it learned
-- nothing at all.
--
-- Rows are kept after resolution rather than deleted: the history is what shows
-- whether the learning loop is working — how much was promoted versus discarded,
-- and how that ratio moves.
CREATE TABLE IF NOT EXISTS learning_candidates (
    id             SERIAL PRIMARY KEY,
    candidate_key  TEXT NOT NULL,
    category       TEXT NOT NULL DEFAULT '',
    title          TEXT NOT NULL DEFAULT '',
    root_cause     TEXT NOT NULL DEFAULT '',
    summary        TEXT NOT NULL DEFAULT '',
    confidence     REAL NOT NULL DEFAULT 0,
    evidence_json  TEXT NOT NULL DEFAULT '[]',
    tools_json     TEXT NOT NULL DEFAULT '[]',
    status         TEXT NOT NULL DEFAULT 'pending',
    reason         TEXT NOT NULL DEFAULT '',
    created_at     BIGINT NOT NULL,
    resolved_at    BIGINT
);

CREATE INDEX IF NOT EXISTS idx_learning_candidates_key ON learning_candidates(candidate_key, status);
CREATE INDEX IF NOT EXISTS idx_learning_candidates_status ON learning_candidates(status);
"""


USER_SKILLS_SCHEMA = """
-- Skills created or refined at runtime, so they outlive the pod that made them.
--
-- Skill definitions were written only to the filesystem: create_skill/edit_skill
-- to PULSE_AGENT_USER_SKILLS_DIR (default /tmp/pulse_agent/skills), the
-- scaffolder into the installed package directory. Both are the container's
-- overlay filesystem, so every restart, deploy and reschedule erased them.
--
-- That silently broke the half of the learning flywheel this table's sibling
-- already fixed. learning_candidates (migration 033) made the *input* to
-- learning durable, while the skill it produces was still thrown away. A skill could
-- be scaffolded from a verified trajectory, refined to v2 and v3 by later
-- cases, and be gone on the next rollout with nothing recording that it existed.
--
-- The filesystem stays the read path — skill_loader scans directories and is
-- unchanged. This table is the durable copy: written through on every create,
-- edit and refinement, and replayed into the skills directory at startup.
CREATE TABLE IF NOT EXISTS user_skills (
    name          TEXT PRIMARY KEY,
    dir_name      TEXT NOT NULL,
    content       TEXT NOT NULL,
    source        TEXT NOT NULL DEFAULT 'user',
    version       INTEGER NOT NULL DEFAULT 1,
    created_by    TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_user_skills_source ON user_skills(source);
"""


RUNTIME_ARTIFACTS_SCHEMA = """
-- Everything the agent writes at runtime that must outlive the pod.
--
-- Generalises user_skills (migration 035). Four things were being written to
-- the container's overlay filesystem and erased by every restart, deploy and
-- reschedule: skills (create/edit/scaffold/refine), plan templates (the PUT
-- handler rewrites YAML inside the installed package), scaffolded eval
-- scenarios and fixtures, and the .versions/.archive directories that were
-- supposed to make a skill edit reversible.
--
-- They are the same shape -- a named text document with a version -- so they
-- share one table rather than four near-identical ones. `kind` distinguishes
-- them and `rel_path` records where the document belongs on disk, so hydration
-- can rebuild any of them without the store knowing their layouts.
CREATE TABLE IF NOT EXISTS runtime_artifacts (
    kind          TEXT NOT NULL,
    name          TEXT NOT NULL,
    rel_path      TEXT NOT NULL,
    content       TEXT NOT NULL,
    source        TEXT NOT NULL DEFAULT 'user',
    version       INTEGER NOT NULL DEFAULT 1,
    created_by    TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (kind, name)
);

CREATE INDEX IF NOT EXISTS idx_runtime_artifacts_kind ON runtime_artifacts(kind);

-- Every prior revision. Replaces the .versions/ directory beside a skill,
-- which was as ephemeral as the skill it was meant to make recoverable.
-- Retiring an artifact deletes its row above and leaves this history intact,
-- so a retired skill stays recoverable rather than merely being unloaded.
CREATE TABLE IF NOT EXISTS runtime_artifact_versions (
    id            SERIAL PRIMARY KEY,
    kind          TEXT NOT NULL,
    name          TEXT NOT NULL,
    version       INTEGER NOT NULL,
    content       TEXT NOT NULL,
    created_by    TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_runtime_artifact_versions_lookup
    ON runtime_artifact_versions(kind, name, version DESC);
"""


FIX_OUTCOMES_SCHEMA = """
CREATE TABLE IF NOT EXISTS fix_outcomes (
    action_id    TEXT PRIMARY KEY,
    cause        TEXT NOT NULL,
    strategy     TEXT NOT NULL,
    verdict      TEXT NOT NULL,
    recorded_at  BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fix_outcomes_cause ON fix_outcomes(cause, recorded_at);
"""


NOISE_MEMORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS monitor_noise (
    finding_key      TEXT PRIMARY KEY,
    transient_count  INTEGER NOT NULL,
    updated_at       BIGINT NOT NULL
);
"""


READINESS_WAIVERS_SCHEMA = """
-- Readiness gates an administrator accepted the risk of, for the cluster this
-- agent is installed on (one agent, one database, one cluster). Gate ids are
-- defined by the UI's readiness checks. Times are epoch milliseconds, and
-- expires_at NULL means the waiver stands until someone lifts it.
CREATE TABLE IF NOT EXISTS readiness_waivers (
    gate_id     TEXT PRIMARY KEY,
    reason      TEXT NOT NULL,
    waived_by   TEXT NOT NULL,
    created_at  BIGINT NOT NULL,
    expires_at  BIGINT
);
"""

RBAC_HISTORY_SCHEMA = """
-- Observed versions of RBAC, SCC and admission-webhook objects, so a change
-- can be shown with what it replaced and restored. The agent lists these
-- objects on each audit scan and stores a row only when one appears, changes
-- or disappears. change: baseline (first time the kind was observed: not a
-- change), created, updated, deleted. content is the object without
-- server-owned fields (managedFields, resourceVersion, uid, ...), NULL for a
-- deletion, whose last content is the previous row. manager/operation/
-- manager_time are the newest managedFields entry: a client name, not a
-- person. Times are epoch milliseconds.
CREATE TABLE IF NOT EXISTS rbac_object_versions (
    id               BIGSERIAL PRIMARY KEY,
    kind             TEXT NOT NULL,
    namespace        TEXT NOT NULL DEFAULT '',
    name             TEXT NOT NULL,
    uid              TEXT NOT NULL DEFAULT '',
    resource_version TEXT NOT NULL DEFAULT '',
    change           TEXT NOT NULL,
    observed_at      BIGINT NOT NULL,
    manager          TEXT NOT NULL DEFAULT '',
    operation        TEXT NOT NULL DEFAULT '',
    manager_time     TEXT,
    content          JSONB
);
CREATE INDEX IF NOT EXISTS idx_rbac_versions_object ON rbac_object_versions (kind, namespace, name, id DESC);
CREATE INDEX IF NOT EXISTS idx_rbac_versions_observed ON rbac_object_versions (observed_at DESC);

-- Writes made through Pulse (the UI or the agent): who, what, before and
-- after. actor is the authenticated user from the login proxy, never a name
-- the client sends. source: ui or agent.
CREATE TABLE IF NOT EXISTS pulse_write_ledger (
    id         BIGSERIAL PRIMARY KEY,
    at         BIGINT NOT NULL,
    actor      TEXT NOT NULL,
    source     TEXT NOT NULL,
    verb       TEXT NOT NULL,
    kind       TEXT NOT NULL,
    namespace  TEXT NOT NULL DEFAULT '',
    name       TEXT NOT NULL,
    reason     TEXT NOT NULL DEFAULT '',
    outcome    TEXT NOT NULL DEFAULT 'ok',
    before     JSONB,
    after      JSONB,
    detail     JSONB
);
CREATE INDEX IF NOT EXISTS idx_pulse_write_ledger_at ON pulse_write_ledger (at DESC);
CREATE INDEX IF NOT EXISTS idx_pulse_write_ledger_object ON pulse_write_ledger (kind, namespace, name, at DESC);
"""

RBAC_LEDGER_VERIFY_SCHEMA = """
-- The ledger entry's resourceVersion (the version the write produced, or for a
-- delete the version deleted): a change is credited to an entry only when it
-- matches. actor_verified: the actor came from the caller's own token
-- (SelfSubjectReview), not only from the login proxy's X-Forwarded-User.
ALTER TABLE pulse_write_ledger ADD COLUMN IF NOT EXISTS resource_version TEXT NOT NULL DEFAULT '';
ALTER TABLE pulse_write_ledger ADD COLUMN IF NOT EXISTS actor_verified BOOLEAN NOT NULL DEFAULT FALSE
"""


INBOX_ACTIVITY_SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox_activity (
    id SERIAL PRIMARY KEY,
    item_id TEXT NOT NULL,
    at BIGINT NOT NULL,
    actor TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    metadata JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_inbox_activity_item ON inbox_activity (item_id, at);
"""


# Pulse in Slack (docs/SLACK.md). Tokens and PKCE verifiers are stored only
# AES-GCM encrypted (sre_agent/slack/crypto.py); a link state only as its
# SHA-256, so a database read gives no usable sign-in link.
SLACK_IDENTITY_SCHEMA = """
CREATE TABLE IF NOT EXISTS slack_identities (
    team_id TEXT NOT NULL,
    slack_user_id TEXT NOT NULL,
    username TEXT NOT NULL,
    auth_mode TEXT NOT NULL,
    access_token BYTEA NOT NULL,
    refresh_token BYTEA,
    expires_at BIGINT NOT NULL DEFAULT 0,
    linked_at BIGINT NOT NULL,
    last_used_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (team_id, slack_user_id)
);
CREATE TABLE IF NOT EXISTS slack_link_states (
    state_hash TEXT PRIMARY KEY,
    team_id TEXT NOT NULL,
    slack_user_id TEXT NOT NULL,
    code_verifier BYTEA NOT NULL,
    created_at BIGINT NOT NULL,
    expires_at BIGINT NOT NULL,
    used_at BIGINT
);
CREATE INDEX IF NOT EXISTS idx_slack_link_states_expiry ON slack_link_states (expires_at);
"""
