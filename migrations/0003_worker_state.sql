-- Small durable key/value state for the Worker itself (not per-job data):
-- the last successful /setup webhook registration (throttling repeat
-- Telegram calls), and each in-flight upload's declared size.
CREATE TABLE IF NOT EXISTS worker_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at INTEGER NOT NULL
);
