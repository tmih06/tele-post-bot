-- tele-post-bot job queue.
-- One row per (Telegram update, URL index): the UNIQUE constraint is the
-- dedupe guarantee, so a redelivered webhook can never enqueue twice.

CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  update_id INTEGER NOT NULL,
  url_index INTEGER NOT NULL DEFAULT 0,
  chat_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  source_url TEXT NOT NULL,
  caption TEXT,
  r2_key TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'processing', 'done', 'failed')),
  stage TEXT NOT NULL DEFAULT 'queued',
  attempts INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL DEFAULT 3,
  lease_token TEXT,
  leased_by TEXT,
  lease_expires_at INTEGER,
  claimed_at INTEGER,
  progress_stage TEXT,
  progress_detail TEXT,
  progress_percent INTEGER,
  progress_reported_at INTEGER,
  video_title TEXT,
  r2_size INTEGER,
  duration_sec REAL,
  trypost_post_ids TEXT,
  trypost_mode TEXT,
  error TEXT,
  error_stage TEXT,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  finished_at INTEGER,
  UNIQUE (update_id, url_index)
);

CREATE INDEX IF NOT EXISTS idx_jobs_claimable
  ON jobs (status, lease_expires_at, created_at);

CREATE TABLE IF NOT EXISTS job_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id TEXT NOT NULL REFERENCES jobs (id),
  stage TEXT NOT NULL,
  detail TEXT,
  created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_job_events_job ON job_events (job_id, created_at);
