"""SQLite migration for durable run events, login limits, and provider observations."""

OPERATIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS run_events (
    run_id TEXT NOT NULL REFERENCES runs(id),
    sequence INTEGER NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    reason TEXT,
    cancel_requested INTEGER NOT NULL,
    queue_wait_ms REAL,
    at REAL NOT NULL,
    PRIMARY KEY (run_id,sequence)
);
INSERT OR IGNORE INTO run_events
SELECT id,1,status,attempts,reason,cancel_requested,
       round(1000*(first_started_at-created_at),1),COALESCE(finished_at,first_started_at,created_at)
FROM runs;
CREATE TRIGGER IF NOT EXISTS run_events_insert AFTER INSERT ON runs
BEGIN
    INSERT INTO run_events VALUES (NEW.id,1,NEW.status,NEW.attempts,NEW.reason,
                                   NEW.cancel_requested,NULL,NEW.created_at);
END;
CREATE TRIGGER IF NOT EXISTS run_events_update AFTER UPDATE OF status,attempts,reason,cancel_requested ON runs
WHEN NEW.status IS NOT OLD.status OR NEW.attempts IS NOT OLD.attempts
  OR NEW.reason IS NOT OLD.reason OR NEW.cancel_requested IS NOT OLD.cancel_requested
BEGIN
    INSERT INTO run_events VALUES (NEW.id,
        (SELECT COALESCE(max(sequence),0)+1 FROM run_events WHERE run_id=NEW.id),
        NEW.status,NEW.attempts,NEW.reason,NEW.cancel_requested,
        round(1000*(NEW.first_started_at-NEW.created_at),1),
        (julianday('now')-2440587.5)*86400.0);
END;
CREATE INDEX IF NOT EXISTS runs_actor_window ON runs(actor_id,created_at);
CREATE TABLE IF NOT EXISTS login_windows (
    bucket TEXT PRIMARY KEY,
    started_at INTEGER NOT NULL,
    hits INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_observations (
    id INTEGER PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id),
    attempt INTEGER NOT NULL,
    operation TEXT NOT NULL CHECK(operation IN ('triage','specialist','reviewer','embedding_query','count_tokens')),
    model TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('ok','error')),
    duration_ms REAL NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cached_input_tokens INTEGER,
    reasoning_tokens INTEGER,
    counted_tokens INTEGER,
    estimated_usd REAL,
    at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS provider_observations_run ON provider_observations(run_id,id);
PRAGMA user_version = 6;
"""
