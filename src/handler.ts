/**
 * HTTP routing for the Worker: Telegram webhook + runner API.
 *
 * The Worker is the only side that talks to Telegram (the bot token never
 * leaves it). The runner authenticates with a bearer secret and drives job
 * state through claim / progress / complete / fail calls. Job state lives in
 * D1 (see jobs.ts for the lease and dedupe rules).
 *
 * Telegram replies are Telegram-facing status text only: queued ack, one
 * message per stage change, a final success line, or a clear failure.
 * Percentage progress is stored on the job but not messaged (chat rate
 * limits would punish per-percent messages).
 */

import { bearerToken, secretsEqual } from "./auth.ts";
import type { ClaimedJob, JobRecord, JobRepo, JobStage } from "./jobs.ts";
import { extractUrlsAndCaption, parseUpdate } from "./telegram.ts";
import type { TelegramMessage } from "./telegram.ts";
import { validateSourceUrl } from "./source-url.ts";
import { deriveWebhookSecret, setTelegramWebhook } from "./telegram-api.ts";

export interface AppConfig {
  webhookSecret: string | undefined;
  /** Bot token, when the Worker should derive its webhook secret / run /setup. */
  botToken?: string;
  runnerSecret: string | undefined;
  allowedUserIds: Set<string>;
  leaseSeconds: number;
  maxAttempts: number;
}

/** Minimal R2 surface the upload endpoints and cron sweep need. */
export interface R2ObjectLike {
  size: number;
  customMetadata?: Record<string, string>;
  uploaded?: Date;
}

export interface R2MultipartUploadLike {
  uploadId: string;
  uploadPart(
    partNumber: number,
    value: ArrayBuffer | ReadableStream,
  ): Promise<{ etag: string }>;
  complete(parts: Array<{ partNumber: number; etag: string }>): Promise<R2ObjectLike>;
  abort(): Promise<void>;
}

export interface R2BucketLike {
  head(key: string): Promise<R2ObjectLike | null>;
  createMultipartUpload(
    key: string,
    options?: {
      httpMetadata?: { contentType?: string };
      customMetadata?: Record<string, string>;
    },
  ): Promise<R2MultipartUploadLike>;
  resumeMultipartUpload(
    key: string,
    uploadId: string,
  ): R2MultipartUploadLike | Promise<R2MultipartUploadLike>;
  list(options?: { prefix?: string; limit?: number; cursor?: string }): Promise<{
    objects: Array<{ key: string; uploaded?: Date }>;
    truncated: boolean;
    cursor?: string;
  }>;
  delete(keys: Array<string>): Promise<void>;
  listMultipartUploads?(options?: { prefix?: string }): Promise<{
    uploads: Array<{ key: string; uploadId: string; initiated?: Date }>;
  }>;
}

/** Runner uploads in parts of this size; Workers Free caps a request at 100 MB. */
export const UPLOAD_PART_SIZE_BYTES = 16 * 1024 * 1024;

const MAX_UPLOAD_BYTES = 1024 * 1024 * 1024;
const RETENTION_MS = 7 * 24 * 60 * 60 * 1000;
const MAX_PARTS_WITHOUT_DECLARED = Math.ceil(MAX_UPLOAD_BYTES / UPLOAD_PART_SIZE_BYTES);
const SETUP_STATE_KEY = "setup-webhook";
const SETUP_THROTTLE_SECONDS = 3600;

export interface AppDeps {
  config: AppConfig;
  repo: JobRepo;
  r2?: R2BucketLike;
  setWebhook?(
    url: string,
    secretToken: string,
  ): Promise<{ ok: boolean; description?: string }>;
  sendMessage(chatId: string, text: string): Promise<unknown>;
}

export interface WaitUntilContext {
  waitUntil(promise: Promise<unknown>): void;
}

const STAGE_MESSAGES: Record<string, string> = {
  download: "Downloading your video…",
  upload: "Downloaded. Uploading it now…",
  post: "Stored. Posting to TryPost…",
};

const JOB_STAGES = new Set<string>([
  "claimed",
  "download",
  "upload",
  "post",
  "done",
  "failed",
]);

function json(status: number, body: unknown): Response {
  return Response.json(body, { status });
}

function escapeHtml(value: string): string {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

async function sha256Hex(value: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(value));
  return [...new Uint8Array(digest)]
    .map((byte) => byte.toString(16).padStart(2, "0"))
    .join("");
}

/**
 * Real R2 `resumeMultipartUpload` never validates the uploadId: a dead
 * (aborted/expired) upload only fails at uploadPart/complete with a
 * NoSuchUpload error (code 10024). Detect that shape so the upload
 * endpoints can answer 409 unknown_upload and the runner restarts fresh.
 */
function errorText(error: unknown): string {
  if (typeof error === "object" && error !== null) {
    const record = error as { name?: unknown; code?: unknown; message?: unknown };
    return [record.name, record.code, record.message]
      .map((value) =>
        typeof value === "string" || typeof value === "number" ? String(value) : "",
      )
      .join(" ");
  }
  return String(error);
}

function isNoSuchUpload(error: unknown): boolean {
  const text = errorText(error).toLowerCase();
  return (
    text.includes("nosuchupload") ||
    text.includes("10024") ||
    text.includes("multipart upload does not exist")
  );
}

/** Declared-size record key/value stored at upload init (`<uploadId>:<size>`). */
function declaredStateKey(jobId: string): string {
  return `upload-declared:${jobId}`;
}

function parseDeclaredState(value: string, uploadId: string): number | null {
  const separator = value.indexOf(":");
  if (separator <= 0) {
    return null;
  }
  if (value.slice(0, separator) !== uploadId) {
    return null;
  }
  const size = Number(value.slice(separator + 1));
  return Number.isInteger(size) && size > 0 ? size : null;
}

function parseDeclaredMetadata(object: R2ObjectLike): number | null {
  const raw = object.customMetadata?.["declared-size"];
  if (raw === undefined || !/^\d+$/.test(raw)) {
    return null;
  }
  const size = Number(raw);
  return size > 0 ? size : null;
}

async function findMultipart(
  r2: R2BucketLike,
  key: string,
  uploadId: string,
): Promise<R2MultipartUploadLike | null> {
  if (uploadId !== "") {
    try {
      return await r2.resumeMultipartUpload(key, uploadId);
    } catch {
      return null;
    }
  }
  if (r2.listMultipartUploads !== undefined) {
    try {
      const listed = await r2.listMultipartUploads({ prefix: key });
      const found = listed.uploads.find((entry) => entry.key === key);
      if (found !== undefined) {
        return await r2.resumeMultipartUpload(key, found.uploadId);
      }
    } catch {
      return null;
    }
  }
  return null;
}

async function readJson(request: Request): Promise<unknown> {
  try {
    return await request.json();
  } catch {
    return null;
  }
}

function stringField(body: unknown, key: string): string | null {
  if (typeof body !== "object" || body === null) {
    return null;
  }
  const value = (body as Record<string, unknown>)[key];
  return typeof value === "string" ? value : null;
}

function numberField(body: unknown, key: string): number | null {
  if (typeof body !== "object" || body === null) {
    return null;
  }
  const value = (body as Record<string, unknown>)[key];
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function doneMessage(job: JobRecord, extraNote?: string | null): string {
  const count = job.trypostPostIds?.length ?? 0;
  const destinations = count > 0 ? ` (${count} post${count === 1 ? "" : "s"})` : "";
  const title =
    job.videoTitle !== null && job.videoTitle !== "" ? `\n${job.videoTitle}` : "";
  const note = job.postNote ?? extraNote ?? null;
  const noteText = note !== null && note !== "" ? `\nNote: ${note}` : "";
  switch (job.trypostMode) {
    case "queue":
      return `Done. Queued in TryPost${destinations}.${title}${noteText}`;
    case "now":
      return `Done. Published to TryPost${destinations}.${title}${noteText}`;
    default:
      return `Done. Saved as a draft in TryPost${destinations}.${title}${noteText}`;
  }
}

function failedMessage(job: JobRecord): string {
  const stage = job.errorStage ?? job.stage ?? "unknown stage";
  const error = job.error ?? "Unknown error.";
  return `Could not post that video (${stage}). ${error}`.slice(0, 1000);
}

function leaseTokenOf(body: unknown): string | null {
  return stringField(body, "leaseToken");
}

export function createApp(deps: AppDeps): {
  fetch(request: Request, ctx: WaitUntilContext): Promise<Response>;
  scheduled(ctx: WaitUntilContext): Promise<void>;
} {
  const { config, repo } = deps;

  const notify = (ctx: WaitUntilContext, chatId: string, text: string): void => {
    ctx.waitUntil(
      (async () => {
        try {
          const result: unknown = await deps.sendMessage(chatId, text);
          if (
            typeof result === "object" &&
            result !== null &&
            (result as { ok?: unknown }).ok === false
          ) {
            const description = (result as { description?: unknown }).description;
            console.error(
              typeof description === "string"
                ? `telegram reply failed: ${description}`
                : "telegram reply failed",
            );
          }
        } catch {
          console.error("telegram reply failed");
        }
      })(),
    );
  };

  const notifyFailure = (ctx: WaitUntilContext, job: JobRecord): void => {
    notify(ctx, job.chatId, failedMessage(job));
  };

  let derivedSecret: Promise<string> | null = null;
  const effectiveWebhookSecret = async (): Promise<string | undefined> => {
    if (config.webhookSecret !== undefined) {
      return config.webhookSecret;
    }
    if (config.botToken === undefined || config.botToken === "") {
      return undefined;
    }
    derivedSecret ??= deriveWebhookSecret(config.botToken);
    return derivedSecret;
  };

  const handleSetup = async (request: Request): Promise<Response> => {
    const origin = new URL(request.url).origin;
    const command =
      `WORKER_BASE_URL=${origin} bash <(curl -fsSL ` +
      "https://raw.githubusercontent.com/tmih06/tele-post-bot/main/scripts/install-runner.sh)";
    let statusLine: string;
    const token = config.botToken;
    if (token === undefined || token === "") {
      statusLine =
        "Webhook is not set yet: the TELEGRAM_BOT_TOKEN secret is missing on this Worker.";
    } else {
      const secret = await effectiveWebhookSecret();
      // Throttle Telegram calls: /setup is a public GET, so repeat visits
      // reuse the last successful registration for about an hour. The
      // stored fingerprint covers token, origin, and secret, so a token
      // (or URL) change re-registers immediately; failures never cache.
      const fingerprint = await sha256Hex(
        `tele-post-bot-setup-v1:${token}:${origin}:${secret ?? ""}`,
      );
      let cachedFresh = false;
      try {
        const cached = await repo.getState(SETUP_STATE_KEY);
        if (cached !== null && cached.value === fingerprint) {
          const age = Math.floor(Date.now() / 1000) - cached.updatedAt;
          cachedFresh = age < SETUP_THROTTLE_SECONDS;
        }
      } catch {
        cachedFresh = false;
      }
      if (cachedFresh) {
        statusLine = "Webhook is set. Telegram will now send video links to this Worker.";
      } else {
        try {
          const result =
            deps.setWebhook !== undefined
              ? await deps.setWebhook(`${origin}/telegram`, secret ?? "")
              : await setTelegramWebhook(token, `${origin}/telegram`, secret ?? "");
          statusLine = result.ok
            ? "Webhook is set. Telegram will now send video links to this Worker."
            : "Webhook could not be set" +
              (result.description ? `: ${result.description}` : "") +
              ". Check the TELEGRAM_BOT_TOKEN secret, then reload this page.";
          if (result.ok) {
            try {
              await repo.setState(SETUP_STATE_KEY, fingerprint);
            } catch {
              // Throttle state is best-effort; the webhook is still set.
            }
          }
        } catch {
          statusLine =
            "Webhook could not be set (network error talking to Telegram). Reload this page to retry.";
        }
      }
    }
    const html = [
      "<!doctype html>",
      '<html lang="en"><head><meta charset="utf-8"><title>tele-post-bot setup</title></head><body>',
      "<h1>tele-post-bot is almost ready</h1>",
      `<p>${escapeHtml(statusLine)}</p>`,
      "<h2>One command for your runner server</h2>",
      `<pre>${escapeHtml(command)}</pre>`,
      "<p>Paste that command into a terminal on the computer that will download videos. " +
        "It asks for your runner secret and TryPost API key.</p>",
      "<p>Then send a video link to your Telegram bot.</p>",
      "</body></html>",
    ].join("\n");
    return new Response(html, {
      headers: { "content-type": "text/html; charset=utf-8" },
    });
  };

  const handleTelegram = async (
    request: Request,
    ctx: WaitUntilContext,
  ): Promise<Response> => {
    const presented = request.headers.get("x-telegram-bot-api-secret-token") ?? "";
    const expectedSecret = await effectiveWebhookSecret();
    const secretOk =
      expectedSecret !== undefined && (await secretsEqual(presented, expectedSecret));
    if (!secretOk) {
      return json(401, { ok: false, error: "bad webhook secret" });
    }

    const update = parseUpdate(await readJson(request));
    if (update === null) {
      return json(400, { ok: false, error: "invalid update" });
    }
    const message: TelegramMessage | undefined = update.message;
    if (message === undefined) {
      return json(200, { ok: true });
    }

    const userId = message.from?.id;
    const chatId = String(message.chat.id);
    // /id and /start answer anyone with their own Telegram ID (needed to
    // fill ALLOWED_TELEGRAM_USER_IDS at deploy time), before the allowlist.
    const command = (message.text ?? message.caption ?? "")
      .trim()
      .split(/\s+/)[0]
      ?.split("@")[0]
      ?.toLowerCase();
    if (userId !== undefined && (command === "/id" || command === "/start")) {
      notify(ctx, chatId, `Your Telegram ID: ${userId}`);
      return json(200, { ok: true });
    }

    if (userId === undefined || !config.allowedUserIds.has(String(userId))) {
      // Deny everyone else silently; Telegram gets its 200 so it does not
      // redeliver, and strangers get no reply to spam.
      return json(200, { ok: true });
    }
    const extracted = extractUrlsAndCaption(message);
    if (extracted.urls.length === 0) {
      notify(
        ctx,
        chatId,
        "Send me a video link (TikTok, Instagram, Facebook, YouTube, or " +
          "anything yt-dlp supports) and I will post it to TryPost.",
      );
      return json(200, { ok: true });
    }

    let insertedCount = 0;
    const invalidReasons: Array<string> = [];
    for (const [index, rawUrl] of extracted.urls.entries()) {
      const verdict = validateSourceUrl(rawUrl);
      if (!verdict.ok) {
        invalidReasons.push(verdict.reason);
        continue;
      }
      const { inserted } = await repo.enqueue({
        updateId: update.update_id,
        urlIndex: index,
        chatId,
        userId: String(userId),
        sourceUrl: verdict.url.toString(),
        caption: extracted.caption === "" ? null : extracted.caption,
        maxAttempts: config.maxAttempts,
      });
      if (inserted) {
        insertedCount += 1;
      }
    }

    if (insertedCount > 0) {
      notify(
        ctx,
        chatId,
        insertedCount === 1
          ? "Queued. I will download it, store it for 7 days, and post it to TryPost."
          : `Queued ${insertedCount} videos. I will download each one, store it for 7 days, and post it to TryPost.`,
      );
    } else if (invalidReasons.length > 0) {
      notify(ctx, chatId, `I could not use that link. ${invalidReasons[0] ?? ""}`);
    }
    return json(200, { ok: true });
  };

  const runnerAuthorized = async (request: Request): Promise<boolean> => {
    if (config.runnerSecret === undefined) {
      return false;
    }
    return secretsEqual(bearerToken(request), config.runnerSecret);
  };

  const handleClaim = async (
    request: Request,
    ctx: WaitUntilContext,
  ): Promise<Response> => {
    const body = await readJson(request);
    const runnerId =
      stringField(body, "runnerId") ??
      request.headers.get("x-runner-id") ??
      "unknown-runner";

    for (const failed of await repo.sweepExpired()) {
      notifyFailure(ctx, failed);
    }
    const claimed: ClaimedJob | null = await repo.claimNext(
      runnerId,
      config.leaseSeconds,
    );
    if (claimed === null) {
      return json(200, { job: null });
    }
    return json(200, {
      job: {
        id: claimed.id,
        url: claimed.sourceUrl,
        caption: claimed.caption,
        chatId: claimed.chatId,
        r2Key: claimed.r2Key,
        leaseToken: claimed.leaseToken,
        leaseExpiresAt: claimed.leaseExpiresAt,
        attempt: claimed.attempts,
        maxAttempts: claimed.maxAttempts,
      },
    });
  };

  const handleProgress = async (
    request: Request,
    ctx: WaitUntilContext,
    jobId: string,
  ): Promise<Response> => {
    const body = await readJson(request);
    const leaseToken = leaseTokenOf(body);
    const stage = stringField(body, "stage");
    if (leaseToken === null || stage === null || !JOB_STAGES.has(stage)) {
      return json(400, { ok: false, error: "leaseToken and valid stage required" });
    }
    const previous = await repo.getJob(jobId);
    const updated = await repo.reportProgress({
      jobId,
      leaseToken,
      stage: stage as JobStage,
      percent: numberField(body, "percent"),
      detail: stringField(body, "detail"),
      leaseSeconds: config.leaseSeconds,
    });
    if (updated === null) {
      return json(409, { ok: false, error: "lease_lost" });
    }
    const stageMessage = STAGE_MESSAGES[stage];
    if (stageMessage !== undefined && (previous === null || previous.stage !== stage)) {
      notify(ctx, updated.chatId, stageMessage);
    }
    return json(200, { ok: true, status: updated.status, stage: updated.stage });
  };

  const handleComplete = async (
    request: Request,
    ctx: WaitUntilContext,
    jobId: string,
  ): Promise<Response> => {
    const body = await readJson(request);
    const leaseToken = leaseTokenOf(body);
    if (leaseToken === null) {
      return json(400, { ok: false, error: "leaseToken required" });
    }
    const postIdsRaw = (body as Record<string, unknown> | null)?.trypostPostIds;
    const postNote = stringField(body, "postNote") ?? stringField(body, "note");
    const updated = await repo.complete({
      jobId,
      leaseToken,
      r2Key: stringField(body, "r2Key") ?? "",
      r2Size: numberField(body, "r2Size"),
      durationSec: numberField(body, "durationSec"),
      videoTitle: stringField(body, "videoTitle"),
      trypostPostIds: Array.isArray(postIdsRaw)
        ? postIdsRaw.filter((entry): entry is string => typeof entry === "string")
        : undefined,
      trypostMode: stringField(body, "trypostMode"),
      postNote: postNote === null ? undefined : postNote.slice(0, 1000),
    });
    if (updated === null) {
      return json(409, { ok: false, error: "lease_lost" });
    }
    notify(ctx, updated.chatId, doneMessage(updated, postNote));
    return json(200, { ok: true, status: updated.status });
  };

  const handleFail = async (
    request: Request,
    ctx: WaitUntilContext,
    jobId: string,
  ): Promise<Response> => {
    const body = await readJson(request);
    const leaseToken = leaseTokenOf(body);
    const error = stringField(body, "error");
    if (leaseToken === null || error === null) {
      return json(400, { ok: false, error: "leaseToken and error required" });
    }
    const updated = await repo.fail({
      jobId,
      leaseToken,
      stage: stringField(body, "stage") ?? "unknown",
      error,
      retryable: (body as Record<string, unknown>).retryable === true,
    });
    if (updated === null) {
      return json(409, { ok: false, error: "lease_lost" });
    }
    if (updated.status === "failed") {
      notifyFailure(ctx, updated);
    }
    return json(200, { ok: true, status: updated.status });
  };

  // -- runner upload into R2 (through this Worker, R2 binding) -----------

  const leasedJob = async (
    jobId: string,
    leaseToken: string,
  ): Promise<JobRecord | null> => {
    if (leaseToken === "") {
      return null;
    }
    const job = await repo.getJob(jobId);
    if (job === null || job.leaseToken !== leaseToken || job.status !== "processing") {
      return null;
    }
    if (
      job.leaseExpiresAt !== null &&
      job.leaseExpiresAt <= Math.floor(Date.now() / 1000)
    ) {
      return null;
    }
    return job;
  };

  /** Declared total size recorded at init for this upload, if known. */
  const declaredSizeFor = async (
    jobId: string,
    uploadId: string,
  ): Promise<number | null> => {
    try {
      const record = await repo.getState(declaredStateKey(jobId));
      if (record !== null) {
        return parseDeclaredState(record.value, uploadId);
      }
    } catch {
      return null;
    }
    return null;
  };

  const rememberDeclaredSize = async (
    jobId: string,
    uploadId: string,
    size: number,
  ): Promise<void> => {
    try {
      await repo.setState(declaredStateKey(jobId), `${uploadId}:${size}`);
    } catch {
      // The R2 customMetadata copy still covers complete-time verification.
    }
  };

  const handleUploadInit = async (request: Request, jobId: string): Promise<Response> => {
    const r2 = deps.r2;
    if (r2 === undefined) {
      return json(503, { ok: false, error: "r2_not_configured" });
    }
    const body = await readJson(request);
    const job = await leasedJob(jobId, stringField(body, "leaseToken") ?? "");
    if (job === null) {
      return json(409, { ok: false, error: "lease_lost" });
    }
    const size = numberField(body, "size");
    if (size === null || size <= 0 || size > MAX_UPLOAD_BYTES) {
      return json(422, { ok: false, error: "invalid_size" });
    }
    let multipart = await findMultipart(
      r2,
      job.r2Key,
      stringField(body, "uploadId") ?? "",
    );
    if (multipart === null) {
      multipart = await r2.createMultipartUpload(job.r2Key, {
        httpMetadata: { contentType: "video/mp4" },
        customMetadata: { "job-id": jobId, "declared-size": String(size) },
      });
    }
    await rememberDeclaredSize(jobId, multipart.uploadId, size);
    return json(200, { uploadId: multipart.uploadId, partSize: UPLOAD_PART_SIZE_BYTES });
  };

  const handleUploadPart = async (
    request: Request,
    jobId: string,
    url: URL,
  ): Promise<Response> => {
    const r2 = deps.r2;
    if (r2 === undefined) {
      return json(503, { ok: false, error: "r2_not_configured" });
    }
    const job = await leasedJob(jobId, request.headers.get("x-lease-token") ?? "");
    if (job === null) {
      return json(409, { ok: false, error: "lease_lost" });
    }
    const partNumber = Number(url.searchParams.get("partNumber") ?? "");
    if (!Number.isInteger(partNumber) || partNumber < 1) {
      return json(422, { ok: false, error: "invalid_part_number" });
    }
    const uploadId = request.headers.get("x-upload-id") ?? "";
    const declaredSize = await declaredSizeFor(jobId, uploadId);
    const maxParts =
      declaredSize !== null
        ? Math.ceil(declaredSize / UPLOAD_PART_SIZE_BYTES)
        : MAX_PARTS_WITHOUT_DECLARED;
    if (partNumber > maxParts) {
      return json(422, { ok: false, error: "part_number_out_of_range" });
    }
    const expectedLength =
      declaredSize !== null
        ? Math.min(
            UPLOAD_PART_SIZE_BYTES,
            declaredSize - (partNumber - 1) * UPLOAD_PART_SIZE_BYTES,
          )
        : null;
    // Fast path when the client declares its length (the runner always
    // does). A chunked body without Content-Length is streamed as-is and
    // caught by the declared-size verification at complete time.
    const lengthHeader = request.headers.get("content-length")?.trim() ?? "";
    const contentLength = /^\d+$/.test(lengthHeader) ? Number(lengthHeader) : null;
    if (contentLength !== null) {
      if (contentLength === 0) {
        return json(422, { ok: false, error: "empty_part" });
      }
      if (contentLength > UPLOAD_PART_SIZE_BYTES) {
        return json(413, { ok: false, error: "part_too_large" });
      }
      if (expectedLength !== null && contentLength !== expectedLength) {
        return json(422, { ok: false, error: "size_mismatch" });
      }
    }
    if (request.body === null) {
      return json(422, { ok: false, error: "empty_part" });
    }
    const multipart = await findMultipart(r2, job.r2Key, uploadId);
    if (multipart === null) {
      return json(409, { ok: false, error: "unknown_upload" });
    }
    try {
      // Stream the body straight into R2: no 16 MiB buffering in the
      // Worker. Do not pipeThrough a TransformStream: in wrangler dev
      // (Miniflare) R2 rejects part uploads fed through one.
      const { etag } = await multipart.uploadPart(partNumber, request.body);
      return json(200, { etag, partNumber });
    } catch (error) {
      if (isNoSuchUpload(error)) {
        return json(409, { ok: false, error: "unknown_upload" });
      }
      return json(502, { ok: false, error: "upload_part_failed" });
    }
  };

  const handleUploadComplete = async (
    request: Request,
    jobId: string,
  ): Promise<Response> => {
    const r2 = deps.r2;
    if (r2 === undefined) {
      return json(503, { ok: false, error: "r2_not_configured" });
    }
    const body = await readJson(request);
    const job = await leasedJob(jobId, stringField(body, "leaseToken") ?? "");
    if (job === null) {
      return json(409, { ok: false, error: "lease_lost" });
    }
    const rawParts = (body as Record<string, unknown> | null)?.parts;
    if (!Array.isArray(rawParts) || rawParts.length === 0) {
      return json(422, { ok: false, error: "invalid_parts" });
    }
    const parts: Array<{ partNumber: number; etag: string }> = [];
    for (const entry of rawParts) {
      if (typeof entry !== "object" || entry === null) {
        return json(422, { ok: false, error: "invalid_parts" });
      }
      const record = entry as Record<string, unknown>;
      const partNumber = record.partNumber;
      const etag = record.etag;
      if (
        typeof partNumber !== "number" ||
        !Number.isInteger(partNumber) ||
        partNumber < 1 ||
        typeof etag !== "string" ||
        etag === ""
      ) {
        return json(422, { ok: false, error: "invalid_parts" });
      }
      parts.push({ partNumber, etag });
    }
    parts.sort((a, b) => a.partNumber - b.partNumber);
    const uploadId = stringField(body, "uploadId") ?? "";
    const declaredSize = await declaredSizeFor(jobId, uploadId);
    const maxParts =
      declaredSize !== null
        ? Math.ceil(declaredSize / UPLOAD_PART_SIZE_BYTES)
        : MAX_PARTS_WITHOUT_DECLARED;
    if (parts.some((part) => part.partNumber > maxParts)) {
      return json(422, { ok: false, error: "part_number_out_of_range" });
    }
    const multipart = await findMultipart(r2, job.r2Key, uploadId);
    if (multipart === null) {
      return json(409, { ok: false, error: "unknown_upload" });
    }
    let object: R2ObjectLike;
    try {
      object = await multipart.complete(parts);
    } catch (error) {
      if (isNoSuchUpload(error)) {
        return json(409, { ok: false, error: "unknown_upload" });
      }
      return json(502, { ok: false, error: "upload_complete_failed" });
    }
    // The stored object must be exactly the size declared at init. A
    // mismatch means a truncated or padded part slipped through (for
    // example a chunked request with no Content-Length): delete the
    // object instead of letting the runner post a corrupt video.
    const expectedSize = declaredSize ?? parseDeclaredMetadata(object);
    if (expectedSize !== null && object.size !== expectedSize) {
      try {
        await r2.delete([job.r2Key]);
      } catch {
        // Best effort: the 422 below still stops this upload.
      }
      await rememberDeclaredSize(jobId, uploadId, 0).catch(() => undefined);
      return json(422, { ok: false, error: "size_mismatch" });
    }
    await rememberDeclaredSize(jobId, uploadId, 0).catch(() => undefined);
    return json(200, { ok: true, size: object.size, key: job.r2Key });
  };

  const handleUploadStatus = async (
    request: Request,
    jobId: string,
  ): Promise<Response> => {
    const r2 = deps.r2;
    if (r2 === undefined) {
      return json(503, { ok: false, error: "r2_not_configured" });
    }
    const job = await leasedJob(jobId, request.headers.get("x-lease-token") ?? "");
    if (job === null) {
      return json(409, { ok: false, error: "lease_lost" });
    }
    const object = await r2.head(job.r2Key);
    if (object === null) {
      return json(200, { exists: false });
    }
    return json(200, {
      exists: true,
      size: object.size,
      metadata: object.customMetadata ?? {},
    });
  };

  const scheduled = async (ctx: WaitUntilContext): Promise<void> => {
    for (const failed of await repo.sweepExpired()) {
      notifyFailure(ctx, failed);
    }
    const r2 = deps.r2;
    if (r2 === undefined) {
      return;
    }
    const cutoff = Date.now() - RETENTION_MS;
    let cursor: string | undefined;
    for (let page = 0; page < 20; page += 1) {
      const listOptions: { prefix: string; limit: number; cursor?: string } = {
        prefix: "jobs/",
        limit: 1000,
      };
      if (cursor !== undefined) {
        listOptions.cursor = cursor;
      }
      const listed = await r2.list(listOptions);
      const expired = listed.objects
        .filter(
          (object) => object.uploaded !== undefined && object.uploaded.getTime() < cutoff,
        )
        .map((object) => object.key);
      if (expired.length > 0) {
        await r2.delete(expired);
      }
      if (!listed.truncated || listed.cursor === undefined) {
        break;
      }
      cursor = listed.cursor;
    }
    if (r2.listMultipartUploads !== undefined) {
      try {
        const listed = await r2.listMultipartUploads({ prefix: "jobs/" });
        for (const entry of listed.uploads) {
          // Only age aborts a multipart upload. A completed object at the
          // same (stable) key does NOT make the upload orphaned: a retry
          // may legitimately be re-uploading over an earlier attempt's
          // object, and aborting it here would kill a live upload.
          const stale =
            entry.initiated !== undefined && entry.initiated.getTime() < cutoff;
          if (stale) {
            try {
              const multipart = await r2.resumeMultipartUpload(entry.key, entry.uploadId);
              await multipart.abort();
            } catch {
              // Already gone or completed concurrently; nothing to do.
            }
          }
        }
      } catch {
        // Listing multipart uploads is best-effort cleanup.
      }
    }
  };

  return {
    async fetch(request, ctx) {
      const url = new URL(request.url);
      const path = url.pathname;

      if (request.method === "GET" && path === "/healthz") {
        return json(200, { ok: true });
      }
      if (request.method === "POST" && path === "/telegram") {
        return handleTelegram(request, ctx);
      }
      if (request.method === "GET" && path === "/setup") {
        return handleSetup(request);
      }

      const runnerMatch = /^\/runner\/jobs\/([^/]+)\/(progress|complete|fail)$/.exec(
        path,
      );
      const uploadMatch =
        /^\/runner\/jobs\/([^/]+)\/upload(?:\/(init|part|complete|status))?$/.exec(path);
      const isClaim = request.method === "POST" && path === "/runner/claim";
      if (isClaim || runnerMatch !== null || uploadMatch !== null) {
        if (!(await runnerAuthorized(request))) {
          return json(401, { ok: false, error: "unauthorized" });
        }
        if (isClaim) {
          return handleClaim(request, ctx);
        }
        if (uploadMatch !== null) {
          const jobId = decodeURIComponent(uploadMatch[1] ?? "");
          const action = uploadMatch[2] ?? "";
          if (request.method === "POST" && action === "init") {
            return handleUploadInit(request, jobId);
          }
          if (request.method === "POST" && action === "part") {
            return handleUploadPart(request, jobId, url);
          }
          if (request.method === "POST" && action === "complete") {
            return handleUploadComplete(request, jobId);
          }
          if (request.method === "GET" && action === "status") {
            return handleUploadStatus(request, jobId);
          }
          return json(404, { ok: false, error: "not_found" });
        }
        if (runnerMatch === null) {
          return json(404, { ok: false, error: "not_found" });
        }
        const jobId = decodeURIComponent(runnerMatch[1] ?? "");
        const action = runnerMatch[2];
        if (action === "progress") {
          return handleProgress(request, ctx, jobId);
        }
        if (action === "complete") {
          return handleComplete(request, ctx, jobId);
        }
        return handleFail(request, ctx, jobId);
      }

      return json(404, { ok: false, error: "not_found" });
    },
    scheduled,
  };
}
