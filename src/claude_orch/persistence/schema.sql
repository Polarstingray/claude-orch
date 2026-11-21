-- claude-orch state store schema (design doc section 3.2).
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS runs (
    run_id      TEXT PRIMARY KEY,
    prompt      TEXT NOT NULL,
    status      TEXT NOT NULL,
    repo_path   TEXT NOT NULL,
    integration_branch TEXT,
    base_ref    TEXT,
    base_branch TEXT,
    replans_used INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nodes (
    node_id          TEXT NOT NULL,
    run_id           TEXT NOT NULL REFERENCES runs(run_id),
    role_name        TEXT NOT NULL,
    role_prompt      TEXT NOT NULL,
    task             TEXT NOT NULL DEFAULT '',
    permission_tier  TEXT NOT NULL,
    requested_tier   TEXT,
    status           TEXT NOT NULL,
    dependency_ids   TEXT NOT NULL DEFAULT '[]',
    branch_name      TEXT,
    checks           TEXT NOT NULL DEFAULT '[]',
    expects_change   INTEGER NOT NULL DEFAULT 1,
    retry_base       INTEGER NOT NULL DEFAULT 0,
    position         INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, node_id)
);

CREATE TABLE IF NOT EXISTS node_attempts (
    attempt_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id              TEXT NOT NULL REFERENCES runs(run_id),
    node_id             TEXT NOT NULL,
    attempt_number      INTEGER NOT NULL,
    started_at          TEXT,
    ended_at            TEXT,
    self_report         TEXT,
    verification_result TEXT,
    final_status        TEXT
);

CREATE TABLE IF NOT EXISTS graph_changes (
    change_id    TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL REFERENCES runs(run_id),
    seq          INTEGER NOT NULL,
    change_type  TEXT NOT NULL,
    payload      TEXT NOT NULL,
    decision     TEXT NOT NULL,
    applied_at   TEXT,
    reverted_at  TEXT
);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id  TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL REFERENCES runs(run_id),
    kind         TEXT NOT NULL,
    title        TEXT NOT NULL DEFAULT '',
    payload      TEXT NOT NULL,
    status       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    resolved_at  TEXT
);

CREATE TABLE IF NOT EXISTS cost_ledger (
    entry_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL REFERENCES runs(run_id),
    node_id      TEXT,
    tokens       INTEGER NOT NULL DEFAULT 0,
    cost_usd     REAL NOT NULL DEFAULT 0,
    recorded_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL REFERENCES runs(run_id),
    node_id      TEXT NOT NULL,
    path         TEXT NOT NULL,
    kind         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_approvals_run_status ON approvals(run_id, status);
CREATE INDEX IF NOT EXISTS idx_attempts_node ON node_attempts(run_id, node_id);
CREATE INDEX IF NOT EXISTS idx_changes_run ON graph_changes(run_id, seq);
CREATE INDEX IF NOT EXISTS idx_cost_run ON cost_ledger(run_id, node_id);
