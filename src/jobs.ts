/**
 * Job queue persistence on D1.
 *
 * Idempotency and fencing rules:
 * - Enqueue dedupes on UNIQUE(update_id, url_index); a redelivered Telegram
 *   update inserts nothing and reports inserted=false.
 * - Claim leases a job to one runner with a random lease token. Only the
 *   token holder may report progress, complete, or fail the job. A progress
 *   report renews the lease; an expired lease makes the job claimable again.
 * - Complete/fail are guarded by the same token, so a runner that lost its
 *   lease (another runner claimed the job) cannot overwrite the outcome.
 */

import { r2KeyForJob } from "./config.ts";

export type JobStatus = "pending" | "processing" | "done" | "failed";
export type JobStage =
  | "queued"
  | "claimed"
  | "download"
  | "upload"
  | "post"
  | "done"
  | "failed";

export interface JobRecord {
  id: string;
  updateId: number;
  urlIndex: number;
  chatId: string;
  userId: string;
  sourceUrl: string;
  caption: string | null;
  r2Key: string;
  status: JobStatus;
  stage: string;
  attempts: number;
  maxAttempts: number;
  leaseToken: string | null;
  leasedBy: string | null;
  leaseExpiresAt: number | null;
  progressStage: string | null;
  progressDetail: string | null;
  progressPercent: number | null;
  videoTitle: string | null;
  r2Size: number | null;
  durationSec: number | null;
  trypostPostIds: Array<string> | null;
  trypostMode: string | null;
  /** Runner note for the done reply (skipped destinations), if any. */
  postNote?: string | null;
  error: string | null;
  errorStage: string | null;
  createdAt: number;
  updatedAt: number;
  finishedAt: number | null;
}

interface JobRow {
  id: string;
  update_id: number;
  url_index: number;
  chat_id: string;
  user_id: string;
  source_url: string;
  caption: string | null;
  r2_key: string;
  status: JobStatus;
  stage: string;
  attempts: number;
  max_attempts: number;
  lease_token: string | null;
  leased_by: string | null;
  lease_expires_at: number | null;
  progress_stage: string | null;
  progress_detail: string | null;
  progress_percent: number | null;
  video_title: string | null;
  r2_size: number | null;
  duration_sec: number | null;
  trypost_post_ids: string | null;
  trypost_mode: string | null;
  post_note: string | null;
  error: string | null;
  error_stage: string | null;
  created_at: number;
  updated_at: number;
  finished_at: number | null;
}

function toRecord(row: JobRow): JobRecord {
  let postIds: Array<string> | null = null;
  if (row.trypost_post_ids !== null) {
    try {
      const parsed: unknown = JSON.parse(row.trypost_post_ids);
      postIds = Array.isArray(parsed)
        ? parsed.filter((entry): entry is string => typeof entry === "string")
        : null;
    } catch {
      postIds = null;
    }
  }
  return {
    id: row.id,
    updateId: row.update_id,
    urlIndex: row.url_index,
    chatId: row.chat_id,
    userId: row.user_id,
    sourceUrl: row.source_url,
    caption: row.caption,
    r2Key: row.r2_key,
    status: row.status,
    stage: row.stage,
    attempts: row.attempts,
    maxAttempts: row.max_attempts,
    leaseToken: row.lease_token,
    leasedBy: row.leased_by,
    leaseExpiresAt: row.lease_expires_at,
    progressStage: row.progress_stage,
    progressDetail: row.progress_detail,
    progressPercent: row.progress_percent,
    videoTitle: row.video_title,
    r2Size: row.r2_size,
    durationSec: row.duration_sec,
    trypostPostIds: postIds,
    trypostMode: row.trypost_mode,
    postNote: row.post_note ?? null,
    error: row.error,
    errorStage: row.error_stage,
    createdAt: row.created_at,
    updatedAt: row.updated_at,
    finishedAt: row.finished_at,
  };
}

export interface EnqueueInput {
  updateId: number;
  urlIndex: number;
  chatId: string;
  userId: string;
  sourceUrl: string;
  caption: string | null;
  maxAttempts: number;
}

export interface ProgressInput {
  jobId: string;
  leaseToken: string;
  stage: JobStage;
  percent?: number | null;
  detail?: string | null;
  /** Seconds added to the lease from now; every progress report renews. */
  leaseSeconds: number;
}

export interface CompleteInput {
  jobId: string;
  leaseToken: string;
  r2Key: string;
  r2Size?: number | null;
  durationSec?: number | null;
  videoTitle?: string | null;
  trypostPostIds?: Array<string>;
  trypostMode?: string | null;
  postNote?: string | null;
}

export interface FailInput {
  jobId: string;
  leaseToken: string;
  stage: string;
  error: string;
  retryable: boolean;
}

export interface ClaimedJob extends JobRecord {
  leaseToken: string;
}

export interface WorkerStateRecord {
  value: string;
  updatedAt: number;
}

export interface JobRepo {
  enqueue(input: EnqueueInput): Promise<{ job: JobRecord; inserted: boolean }>;
  getJob(jobId: string): Promise<JobRecord | null>;
  sweepExpired(): Promise<Array<JobRecord>>;
  claimNext(runnerId: string, leaseSeconds: number): Promise<ClaimedJob | null>;
  reportProgress(input: ProgressInput): Promise<JobRecord | null>;
  complete(input: CompleteInput): Promise<JobRecord | null>;
  fail(input: FailInput): Promise<JobRecord | null>;
  /** Durable Worker state (setup throttle, declared upload sizes). */
  getState(key: string): Promise<WorkerStateRecord | null>;
  setState(key: string, value: string): Promise<void>;
}

function nowSeconds(): number {
  return Math.floor(Date.now() / 1000);
}

function truncate(value: string, max: number): string {
  return value.length > max ? value.slice(0, max) : value;
}

/** Minimal prepared-statement surface the repo needs (D1 satisfies it). */
export interface JobPreparedStatement {
  bind(...values: Array<unknown>): JobPreparedStatement;
  first<T = Record<string, unknown>>(): Promise<T | null>;
  all<T = Record<string, unknown>>(): Promise<{ results: Array<T> }>;
  run(): Promise<unknown>;
}

export interface JobDatabase {
  prepare(query: string): JobPreparedStatement;
}

export function createD1JobRepo(db: JobDatabase): JobRepo {
  const recordEvent = async (
    jobId: string,
    stage: string,
    detail: string | null,
  ): Promise<void> => {
    await db
      .prepare(
        "INSERT INTO job_events (job_id, stage, detail, created_at) VALUES (?, ?, ?, ?)",
      )
      .bind(jobId, stage, detail === null ? null : truncate(detail, 500), nowSeconds())
      .run();
  };

  return {
    async enqueue(input) {
      const now = nowSeconds();
      const id = crypto.randomUUID();
      const row = await db
        .prepare(
          `INSERT INTO jobs
             (id, update_id, url_index, chat_id, user_id, source_url, caption,
              r2_key, status, stage, max_attempts, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'queued', ?, ?, ?)
           ON CONFLICT(update_id, url_index) DO NOTHING
           RETURNING *`,
        )
        .bind(
          id,
          input.updateId,
          input.urlIndex,
          input.chatId,
          input.userId,
          input.sourceUrl,
          input.caption,
          r2KeyForJob(id),
          input.maxAttempts,
          now,
          now,
        )
        .first<JobRow>();
      if (row !== null) {
        return { job: toRecord(row), inserted: true };
      }
      const existing = await db
        .prepare("SELECT * FROM jobs WHERE update_id = ? AND url_index = ?")
        .bind(input.updateId, input.urlIndex)
        .first<JobRow>();
      if (existing === null) {
        throw new Error("enqueue failed and no existing job row found");
      }
      return { job: toRecord(existing), inserted: false };
    },

    async getJob(jobId) {
      const row = await db
        .prepare("SELECT * FROM jobs WHERE id = ?")
        .bind(jobId)
        .first<JobRow>();
      return row === null ? null : toRecord(row);
    },

    async sweepExpired() {
      const now = nowSeconds();
      const stale = await db
        .prepare(
          `SELECT * FROM jobs
           WHERE status = 'processing'
             AND (lease_expires_at IS NULL OR lease_expires_at <= ?)
             AND attempts >= max_attempts`,
        )
        .bind(now)
        .all<JobRow>();
      const failed: Array<JobRecord> = [];
      for (const row of stale.results) {
        const updated = await db
          .prepare(
            `UPDATE jobs
             SET status = 'failed', stage = 'failed',
                 error = 'Runner lease expired before the job finished.',
                 error_stage = stage, lease_token = NULL,
                 finished_at = ?, updated_at = ?
             WHERE id = ? AND status = 'processing' AND lease_token IS ?
             RETURNING *`,
          )
          .bind(now, now, row.id, row.lease_token)
          .first<JobRow>();
        if (updated !== null) {
          failed.push(toRecord(updated));
        }
      }
      return failed;
    },

    async claimNext(runnerId, leaseSeconds) {
      const now = nowSeconds();
      const leaseToken = crypto.randomUUID();
      const row = await db
        .prepare(
          `UPDATE jobs
           SET status = 'processing', stage = 'claimed',
               attempts = attempts + 1, lease_token = ?, leased_by = ?,
               lease_expires_at = ?, claimed_at = ?,
               progress_stage = 'claimed', progress_reported_at = ?,
               error = NULL, updated_at = ?
           WHERE id = (
             SELECT id FROM jobs
             WHERE (status = 'pending'
                    OR (status = 'processing'
                        AND (lease_expires_at IS NULL
                             OR lease_expires_at <= ?)))
               AND attempts < max_attempts
             ORDER BY created_at ASC, id ASC
             LIMIT 1
           )
           RETURNING *`,
        )
        .bind(leaseToken, runnerId, now + leaseSeconds, now, now, now, now)
        .first<ClaimedJobRow>();
      if (row === null) {
        return null;
      }
      await recordEvent(row.id, "claimed", runnerId);
      return { ...toRecord(row), leaseToken };
    },

    async reportProgress(input) {
      const now = nowSeconds();
      const row = await db
        .prepare(
          `UPDATE jobs
           SET stage = ?, progress_stage = ?, progress_percent = ?,
               progress_detail = ?, progress_reported_at = ?,
               lease_expires_at = ?, updated_at = ?
           WHERE id = ? AND lease_token = ? AND status = 'processing'
             AND lease_expires_at IS NOT NULL AND lease_expires_at > ?
           RETURNING *`,
        )
        .bind(
          input.stage,
          input.stage,
          input.percent ?? null,
          input.detail === null || input.detail === undefined
            ? null
            : truncate(input.detail, 500),
          now,
          now + input.leaseSeconds,
          now,
          input.jobId,
          input.leaseToken,
          now,
        )
        .first<JobRow>();
      return row === null ? null : toRecord(row);
    },

    async complete(input) {
      const now = nowSeconds();
      const row = await db
        .prepare(
          `UPDATE jobs
           SET status = 'done', stage = 'done', r2_key = ?,
               r2_size = COALESCE(?, r2_size),
               duration_sec = COALESCE(?, duration_sec),
               video_title = COALESCE(?, video_title),
               trypost_post_ids = COALESCE(?, trypost_post_ids),
               trypost_mode = COALESCE(?, trypost_mode),
               post_note = COALESCE(?, post_note),
               lease_token = NULL, finished_at = ?, updated_at = ?
           WHERE id = ? AND lease_token = ? AND status = 'processing'
           RETURNING *`,
        )
        .bind(
          input.r2Key,
          input.r2Size ?? null,
          input.durationSec ?? null,
          input.videoTitle === undefined || input.videoTitle === null
            ? null
            : truncate(input.videoTitle, 300),
          input.trypostPostIds === undefined
            ? null
            : JSON.stringify(input.trypostPostIds),
          input.trypostMode ?? null,
          input.postNote === undefined || input.postNote === null
            ? null
            : truncate(input.postNote, 1000),
          now,
          now,
          input.jobId,
          input.leaseToken,
        )
        .first<JobRow>();
      if (row === null) {
        return null;
      }
      await recordEvent(row.id, "done", null);
      return toRecord(row);
    },

    async fail(input) {
      const now = nowSeconds();
      // Retryable failures go back to pending while attempts remain; the
      // attempts counter only advances on claim, so this cannot loop forever.
      const row = await db
        .prepare(
          `UPDATE jobs
           SET status = CASE
                 WHEN ? = 1 AND attempts < max_attempts THEN 'pending'
                 ELSE 'failed' END,
               stage = CASE
                 WHEN ? = 1 AND attempts < max_attempts THEN 'queued'
                 ELSE 'failed' END,
               error = ?, error_stage = ?, lease_token = NULL,
               lease_expires_at = NULL,
               finished_at = CASE
                 WHEN ? = 1 AND attempts < max_attempts THEN NULL
                 ELSE ? END,
               updated_at = ?
           WHERE id = ? AND lease_token = ? AND status = 'processing'
           RETURNING *`,
        )
        .bind(
          input.retryable ? 1 : 0,
          input.retryable ? 1 : 0,
          truncate(input.error, 1000),
          truncate(input.stage, 100),
          input.retryable ? 1 : 0,
          now,
          now,
          input.jobId,
          input.leaseToken,
        )
        .first<JobRow>();
      if (row === null) {
        return null;
      }
      await recordEvent(
        row.id,
        row.status === "failed" ? "failed" : "queued",
        input.error,
      );
      return toRecord(row);
    },

    async getState(key) {
      const row = await db
        .prepare("SELECT value, updated_at FROM worker_state WHERE key = ?")
        .bind(key)
        .first<{ value: string; updated_at: number }>();
      return row === null ? null : { value: row.value, updatedAt: row.updated_at };
    },

    async setState(key, value) {
      await db
        .prepare(
          `INSERT INTO worker_state (key, value, updated_at) VALUES (?, ?, ?)
           ON CONFLICT(key) DO UPDATE SET value = excluded.value,
             updated_at = excluded.updated_at`,
        )
        .bind(key, value, nowSeconds())
        .run();
    },
  };
}

type ClaimedJobRow = JobRow;
