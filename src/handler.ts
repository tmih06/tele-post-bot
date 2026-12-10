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

export interface AppConfig {
  webhookSecret: string | undefined;
  runnerSecret: string | undefined;
  allowedUserIds: Set<string>;
  leaseSeconds: number;
  maxAttempts: number;
}

export interface AppDeps {
  config: AppConfig;
  repo: JobRepo;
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

  const handleTelegram = async (
    request: Request,
    ctx: WaitUntilContext,
  ): Promise<Response> => {
    const presented = request.headers.get("x-telegram-bot-api-secret-token") ?? "";
    const secretOk =
      config.webhookSecret !== undefined &&
      (await secretsEqual(presented, config.webhookSecret));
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
    if (userId === undefined || !config.allowedUserIds.has(String(userId))) {
      // Deny everyone else silently; Telegram gets its 200 so it does not
      // redeliver, and strangers get no reply to spam.
      return json(200, { ok: true });
    }

    const chatId = String(message.chat.id);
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

      const runnerMatch = /^\/runner\/jobs\/([^/]+)\/(progress|complete|fail)$/.exec(
        path,
      );
      const isClaim = request.method === "POST" && path === "/runner/claim";
      if (isClaim || runnerMatch !== null) {
        if (!(await runnerAuthorized(request))) {
          return json(401, { ok: false, error: "unauthorized" });
        }
        if (isClaim) {
          return handleClaim(request, ctx);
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
  };
}
