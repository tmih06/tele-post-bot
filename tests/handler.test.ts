import { describe, expect, test } from "bun:test";
import { UPLOAD_PART_SIZE_BYTES, createApp } from "../src/handler.ts";
import { deriveWebhookSecret } from "../src/telegram-api.ts";
import type { AppDeps } from "../src/handler.ts";
import type {
  ClaimedJob,
  CompleteInput,
  EnqueueInput,
  FailInput,
  JobRecord,
  JobRepo,
  ProgressInput,
} from "../src/jobs.ts";

/** In-memory JobRepo fake with the same dedupe and lease-token semantics. */
class FakeRepo implements JobRepo {
  jobs = new Map<string, JobRecord>();
  byUpdateIndex = new Map<string, string>();
  stateValues = new Map<string, { value: string; updatedAt: number }>();
  private counter = 0;

  async getState(key: string): Promise<{ value: string; updatedAt: number } | null> {
    const entry = this.stateValues.get(key);
    return entry === undefined ? null : { ...entry };
  }

  async setState(key: string, value: string): Promise<void> {
    this.stateValues.set(key, { value, updatedAt: Math.floor(Date.now() / 1000) });
  }

  async enqueue(input: EnqueueInput): Promise<{ job: JobRecord; inserted: boolean }> {
    const key = `${input.updateId}:${input.urlIndex}`;
    const existingId = this.byUpdateIndex.get(key);
    if (existingId !== undefined) {
      return { job: this.jobs.get(existingId) as JobRecord, inserted: false };
    }
    this.counter += 1;
    const job: JobRecord = {
      id: `job-${this.counter}`,
      updateId: input.updateId,
      urlIndex: input.urlIndex,
      chatId: input.chatId,
      userId: input.userId,
      sourceUrl: input.sourceUrl,
      caption: input.caption,
      r2Key: `jobs/job-${this.counter}/video.mp4`,
      status: "pending",
      stage: "queued",
      attempts: 0,
      maxAttempts: input.maxAttempts,
      leaseToken: null,
      leasedBy: null,
      leaseExpiresAt: null,
      progressStage: null,
      progressDetail: null,
      progressPercent: null,
      videoTitle: null,
      r2Size: null,
      durationSec: null,
      trypostPostIds: null,
      trypostMode: null,
      postNote: null,
      error: null,
      errorStage: null,
      createdAt: 1000 + this.counter,
      updatedAt: 1000 + this.counter,
      finishedAt: null,
    };
    this.jobs.set(job.id, job);
    this.byUpdateIndex.set(key, job.id);
    return { job, inserted: true };
  }

  async getJob(jobId: string): Promise<JobRecord | null> {
    const job = this.jobs.get(jobId);
    // Copy, like a fresh D1 row read: later mutations must not rewrite the
    // snapshot the handler captured before reporting progress.
    return job === undefined ? null : { ...job };
  }

  async sweepExpired(): Promise<Array<JobRecord>> {
    return [];
  }

  async claimNext(runnerId: string): Promise<ClaimedJob | null> {
    for (const job of this.jobs.values()) {
      if (job.status === "pending" && job.attempts < job.maxAttempts) {
        job.status = "processing";
        job.stage = "claimed";
        job.attempts += 1;
        job.leaseToken = "lease-1";
        job.leasedBy = runnerId;
        return { ...job, leaseToken: "lease-1" };
      }
    }
    return null;
  }

  async reportProgress(input: ProgressInput): Promise<JobRecord | null> {
    const job = this.jobs.get(input.jobId);
    if (!job || job.status !== "processing" || job.leaseToken !== input.leaseToken) {
      return null;
    }
    job.stage = input.stage;
    job.progressStage = input.stage;
    job.progressPercent = input.percent ?? job.progressPercent;
    return { ...job };
  }

  async complete(input: CompleteInput): Promise<JobRecord | null> {
    const job = this.jobs.get(input.jobId);
    if (!job || job.status !== "processing" || job.leaseToken !== input.leaseToken) {
      return null;
    }
    job.status = "done";
    job.stage = "done";
    job.r2Key = input.r2Key;
    job.videoTitle = input.videoTitle ?? job.videoTitle;
    job.trypostPostIds = input.trypostPostIds ?? null;
    job.trypostMode = input.trypostMode ?? null;
    job.postNote = input.postNote ?? job.postNote ?? null;
    job.leaseToken = null;
    return { ...job };
  }

  async fail(input: FailInput): Promise<JobRecord | null> {
    const job = this.jobs.get(input.jobId);
    if (!job || job.status !== "processing" || job.leaseToken !== input.leaseToken) {
      return null;
    }
    job.error = input.error;
    job.errorStage = input.stage;
    job.leaseToken = null;
    if (input.retryable && job.attempts < job.maxAttempts) {
      job.status = "pending";
      job.stage = "queued";
    } else {
      job.status = "failed";
      job.stage = "failed";
    }
    return { ...job };
  }
}

interface FakeObject {
  size: number;
  customMetadata: Record<string, string>;
  uploaded: Date;
}

class FakeMultipart {
  parts = new Map<number, Uint8Array>();
  /** Mirrors real R2: a dead upload still resumes, then part/complete throw. */
  dead = false;

  constructor(
    private r2: FakeR2,
    readonly key: string,
    readonly uploadId: string,
    private metadata: Record<string, string>,
  ) {}

  private noSuchUpload(): Error {
    return Object.assign(
      new Error("NoSuchUpload: The specified multipart upload does not exist (10024)"),
      { code: 10_024 },
    );
  }

  async uploadPart(
    partNumber: number,
    value: ArrayBuffer | ReadableStream,
  ): Promise<{ etag: string }> {
    if (this.dead) {
      throw this.noSuchUpload();
    }
    const bytes =
      "byteLength" in value
        ? new Uint8Array(value)
        : new Uint8Array(await new Response(value).arrayBuffer());
    this.parts.set(partNumber, bytes);
    return { etag: `etag-${partNumber}` };
  }

  async complete(
    parts: Array<{ partNumber: number; etag: string }>,
  ): Promise<FakeObject> {
    if (this.dead) {
      throw this.noSuchUpload();
    }
    let size = 0;
    for (const part of [...parts].sort((a, b) => a.partNumber - b.partNumber)) {
      size += this.parts.get(part.partNumber)?.length ?? 0;
    }
    const object: FakeObject = {
      size,
      customMetadata: this.metadata,
      uploaded: new Date(),
    };
    this.r2.objects.set(this.key, object);
    this.r2.uploads.delete(this.uploadId);
    return object;
  }

  async abort(): Promise<void> {
    if (!this.dead) {
      this.r2.aborted.push(this.uploadId);
    }
    this.r2.uploads.delete(this.uploadId);
  }
}

class FakeR2 {
  objects = new Map<string, FakeObject>();
  uploads = new Map<string, FakeMultipart>();
  initiated = new Map<string, Date>();
  aborted: Array<string> = [];
  deleted: Array<string> = [];
  private counter = 0;

  async head(key: string): Promise<FakeObject | null> {
    return this.objects.get(key) ?? null;
  }

  async createMultipartUpload(
    key: string,
    options?: { customMetadata?: Record<string, string> },
  ): Promise<FakeMultipart> {
    this.counter += 1;
    const uploadId = `up-${this.counter}`;
    const multipart = new FakeMultipart(
      this,
      key,
      uploadId,
      options?.customMetadata ?? {},
    );
    this.uploads.set(uploadId, multipart);
    this.initiated.set(uploadId, new Date());
    return multipart;
  }

  // Real R2 resume never validates the uploadId: it returns a handle and a
  // dead upload only fails later at uploadPart/complete with NoSuchUpload.
  async resumeMultipartUpload(key: string, uploadId: string): Promise<FakeMultipart> {
    const multipart = this.uploads.get(uploadId);
    if (!multipart || multipart.key !== key) {
      const dead = new FakeMultipart(this, key, uploadId, {});
      dead.dead = true;
      return dead;
    }
    return multipart;
  }

  async list(options?: { prefix?: string }): Promise<{
    objects: Array<{ key: string; uploaded: Date }>;
    truncated: boolean;
  }> {
    const prefix = options?.prefix ?? "";
    const objects: Array<{ key: string; uploaded: Date }> = [];
    for (const [key, object] of this.objects.entries()) {
      if (key.startsWith(prefix)) {
        objects.push({ key, uploaded: object.uploaded });
      }
    }
    return { objects, truncated: false };
  }

  async delete(keys: Array<string>): Promise<void> {
    for (const key of keys) {
      this.objects.delete(key);
      this.deleted.push(key);
    }
  }

  async listMultipartUploads(options?: { prefix?: string }): Promise<{
    uploads: Array<{ key: string; uploadId: string; initiated: Date }>;
  }> {
    const prefix = options?.prefix ?? "";
    const uploads: Array<{ key: string; uploadId: string; initiated: Date }> = [];
    for (const multipart of this.uploads.values()) {
      if (multipart.key.startsWith(prefix)) {
        uploads.push({
          key: multipart.key,
          uploadId: multipart.uploadId,
          initiated: this.initiated.get(multipart.uploadId) ?? new Date(),
        });
      }
    }
    return { uploads };
  }
}

function makeApp() {
  const repo = new FakeRepo();
  const sent: Array<{ chatId: string; text: string }> = [];
  const r2 = new FakeR2();
  const webhookCalls: Array<{ url: string; secret: string }> = [];
  const deps: AppDeps = {
    config: {
      webhookSecret: "whsec",
      botToken: "123:FAKE_TOKEN",
      runnerSecret: "runner-secret",
      allowedUserIds: new Set(["42"]),
      leaseSeconds: 1800,
      maxAttempts: 3,
    },
    repo,
    r2,
    setWebhook: async (url: string, secret: string) => {
      webhookCalls.push({ url, secret });
      return { ok: true };
    },
    sendMessage: async (chatId: string, text: string) => {
      sent.push({ chatId, text });
      return { ok: true };
    },
  };
  const app = createApp(deps);
  const pending: Array<Promise<unknown>> = [];
  const ctx = {
    waitUntil(promise: Promise<unknown>) {
      pending.push(promise);
    },
  };
  const flush = async () => {
    await Promise.all(pending.splice(0));
  };
  return { app, repo, sent, ctx, flush, r2, webhookCalls };
}

function webhookRequest(body: unknown, secret = "whsec"): Request {
  return new Request("https://worker.test/telegram", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-telegram-bot-api-secret-token": secret,
    },
    body: JSON.stringify(body),
  });
}

function runnerRequest(
  path: string,
  body?: unknown,
  auth = "Bearer runner-secret",
): Request {
  return new Request(`https://worker.test${path}`, {
    method: "POST",
    headers: { "content-type": "application/json", authorization: auth },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}

const VIDEO_UPDATE = {
  update_id: 9001,
  message: {
    message_id: 5,
    chat: { id: 555, type: "private" },
    from: { id: 42, first_name: "Allowed" },
    text: "🎬 https://example.com/clip",
    entities: [{ type: "url", offset: 3, length: 24 }],
  },
};

describe("telegram webhook", () => {
  test("rejects a bad webhook secret", async () => {
    const { app, repo, ctx } = makeApp();
    const response = await app.fetch(webhookRequest(VIDEO_UPDATE, "wrong"), ctx);
    expect(response.status).toBe(401);
    expect(repo.jobs.size).toBe(0);
  });

  test("silently ignores users outside the allowlist", async () => {
    const { app, repo, sent, ctx, flush } = makeApp();
    const update = structuredClone(VIDEO_UPDATE);
    (update.message.from as { id: number }).id = 777;
    const response = await app.fetch(webhookRequest(update), ctx);
    await flush();
    expect(response.status).toBe(200);
    expect(repo.jobs.size).toBe(0);
    expect(sent).toEqual([]);
  });

  test("enqueues allowlisted links once and acks; redelivery does not ack again", async () => {
    const { app, repo, sent, ctx, flush } = makeApp();
    const first = await app.fetch(webhookRequest(VIDEO_UPDATE), ctx);
    await flush();
    expect(first.status).toBe(200);
    expect(repo.jobs.size).toBe(1);
    expect(sent.map((m) => m.text)).toEqual([
      "Queued. I will download it, store it for 7 days, and post it to TryPost.",
    ]);

    const second = await app.fetch(webhookRequest(VIDEO_UPDATE), ctx);
    await flush();
    expect(second.status).toBe(200);
    expect(repo.jobs.size).toBe(1);
    expect(sent.length).toBe(1);
  });

  test("replies with guidance when the message has no link", async () => {
    const { app, repo, sent, ctx, flush } = makeApp();
    const update = {
      update_id: 9002,
      message: {
        message_id: 6,
        chat: { id: 555 },
        from: { id: 42 },
        text: "hello",
      },
    };
    const response = await app.fetch(webhookRequest(update), ctx);
    await flush();
    expect(response.status).toBe(200);
    expect(repo.jobs.size).toBe(0);
    expect(sent[0]?.text).toContain("Send me a video link");
  });

  test("rejects private-host links with a clear error", async () => {
    const { app, repo, sent, ctx, flush } = makeApp();
    const update = {
      update_id: 9003,
      message: {
        message_id: 7,
        chat: { id: 555 },
        from: { id: 42 },
        text: "http://192.168.1.10/clip.mp4",
      },
    };
    const response = await app.fetch(webhookRequest(update), ctx);
    await flush();
    expect(response.status).toBe(200);
    expect(repo.jobs.size).toBe(0);
    expect(sent[0]?.text).toContain("Private or local addresses are not accepted.");
  });
});

describe("runner API", () => {
  test("requires the bearer secret for claim and job calls", async () => {
    const { app, ctx } = makeApp();
    const claim = await app.fetch(
      runnerRequest("/runner/claim", { runnerId: "r1" }, "Bearer nope"),
      ctx,
    );
    expect(claim.status).toBe(401);
    const progress = await app.fetch(
      runnerRequest(
        "/runner/jobs/job-1/progress",
        { leaseToken: "lease-1", stage: "download" },
        "",
      ),
      ctx,
    );
    expect(progress.status).toBe(401);
  });

  test("claim leases a job; progress is fenced by the lease token", async () => {
    const { app, repo, sent, ctx, flush } = makeApp();
    await app.fetch(webhookRequest(VIDEO_UPDATE), ctx);
    await flush();
    sent.length = 0;

    const claimResponse = await app.fetch(
      runnerRequest("/runner/claim", { runnerId: "r1" }),
      ctx,
    );
    const claimBody: { job: Record<string, unknown> | null } = await claimResponse.json();
    expect(claimBody.job?.id).toBe("job-1");
    expect(claimBody.job?.leaseToken).toBe("lease-1");
    expect(claimBody.job?.r2Key).toBe("jobs/job-1/video.mp4");

    const wrongToken = await app.fetch(
      runnerRequest("/runner/jobs/job-1/progress", {
        leaseToken: "other",
        stage: "download",
      }),
      ctx,
    );
    expect(wrongToken.status).toBe(409);

    const progress = await app.fetch(
      runnerRequest("/runner/jobs/job-1/progress", {
        leaseToken: "lease-1",
        stage: "download",
        percent: 40,
      }),
      ctx,
    );
    await flush();
    expect(progress.status).toBe(200);
    expect(repo.jobs.get("job-1")?.progressPercent).toBe(40);
    expect(sent.map((m) => m.text)).toEqual(["Downloading your video…"]);

    // Same stage again: stored, but no second chat message.
    const again = await app.fetch(
      runnerRequest("/runner/jobs/job-1/progress", {
        leaseToken: "lease-1",
        stage: "download",
        percent: 80,
      }),
      ctx,
    );
    await flush();
    expect(again.status).toBe(200);
    expect(sent.length).toBe(1);
  });

  test("complete with the lease token sends the done message", async () => {
    const { app, sent, ctx, flush } = makeApp();
    await app.fetch(webhookRequest(VIDEO_UPDATE), ctx);
    await app.fetch(runnerRequest("/runner/claim", { runnerId: "r1" }), ctx);
    await flush();
    sent.length = 0;

    const wrong = await app.fetch(
      runnerRequest("/runner/jobs/job-1/complete", {
        leaseToken: "nope",
        r2Key: "jobs/job-1/video.mp4",
      }),
      ctx,
    );
    expect(wrong.status).toBe(409);

    const done = await app.fetch(
      runnerRequest("/runner/jobs/job-1/complete", {
        leaseToken: "lease-1",
        r2Key: "jobs/job-1/video.mp4",
        r2Size: 12_345,
        videoTitle: "Funny clip",
        trypostPostIds: ["p1", "p2"],
        trypostMode: "draft",
      }),
      ctx,
    );
    await flush();
    expect(done.status).toBe(200);
    expect(sent[0]?.text).toContain("Saved as a draft in TryPost (2 posts)");
    expect(sent[0]?.text).toContain("Funny clip");
  });

  test("complete with a postNote appends the skipped-destination note", async () => {
    const { app, sent, ctx, flush } = makeApp();
    await app.fetch(webhookRequest(VIDEO_UPDATE), ctx);
    await app.fetch(runnerRequest("/runner/claim", { runnerId: "r1" }), ctx);
    await flush();
    sent.length = 0;

    const done = await app.fetch(
      runnerRequest("/runner/jobs/job-1/complete", {
        leaseToken: "lease-1",
        r2Key: "jobs/job-1/video.mp4",
        videoTitle: "Funny clip",
        trypostPostIds: ["p1"],
        trypostMode: "queue",
        postNote: "Discord destination skipped: DISCORD_CHANNEL_ID is not set.",
      }),
      ctx,
    );
    await flush();
    expect(done.status).toBe(200);
    expect(sent[0]?.text).toContain("Queued in TryPost (1 post)");
    expect(sent[0]?.text).toContain("Discord destination skipped");
  });

  test("a failed telegram reply (ok:false) is logged without failing the request", async () => {
    const repo = new FakeRepo();
    const logged: Array<string> = [];
    const originalError = console.error;
    console.error = (...args: Array<unknown>) => {
      logged.push(args.map(String).join(" "));
    };
    try {
      const app = createApp({
        config: {
          webhookSecret: "whsec",
          runnerSecret: "runner-secret",
          allowedUserIds: new Set(["42"]),
          leaseSeconds: 1800,
          maxAttempts: 3,
        },
        repo,
        sendMessage: async () => ({ ok: false, description: "chat not found" }),
      });
      const pending: Array<Promise<unknown>> = [];
      const notifyCtx = {
        waitUntil(promise: Promise<unknown>) {
          pending.push(promise);
        },
      };
      const response = await app.fetch(
        webhookRequest({
          update_id: 9100,
          message: { message_id: 9, chat: { id: 555 }, from: { id: 42 }, text: "hello" },
        }),
        notifyCtx,
      );
      await Promise.all(pending.splice(0));
      expect(response.status).toBe(200);
    } finally {
      console.error = originalError;
    }
    expect(logged.join("\n")).toContain("telegram reply failed");
    expect(logged.join("\n")).toContain("chat not found");
  });

  test("retryable failure requeues silently; terminal failure messages the user", async () => {
    const { app, sent, ctx, flush } = makeApp();
    await app.fetch(webhookRequest(VIDEO_UPDATE), ctx);
    await app.fetch(runnerRequest("/runner/claim", { runnerId: "r1" }), ctx);
    await flush();
    sent.length = 0;

    const retryable = await app.fetch(
      runnerRequest("/runner/jobs/job-1/fail", {
        leaseToken: "lease-1",
        stage: "download",
        error: "network timed out",
        retryable: true,
      }),
      ctx,
    );
    await flush();
    expect(retryable.status).toBe(200);
    const retryableBody: { status: string } = await retryable.json();
    expect(retryableBody.status).toBe("pending");
    expect(sent).toEqual([]);

    await app.fetch(runnerRequest("/runner/claim", { runnerId: "r1" }), ctx);
    const terminal = await app.fetch(
      runnerRequest("/runner/jobs/job-1/fail", {
        leaseToken: "lease-1",
        stage: "download",
        error: "That link is private.",
        retryable: false,
      }),
      ctx,
    );
    await flush();
    expect(terminal.status).toBe(200);
    expect(sent[0]?.text).toContain("Could not post that video (download)");
    expect(sent[0]?.text).toContain("That link is private.");
  });
});

describe("setup page, /id and /start", () => {
  test("GET /setup registers the webhook for its own origin and shows the runner command without secrets", async () => {
    const { app, ctx, webhookCalls } = makeApp();
    const response = await app.fetch(new Request("https://worker.test/setup"), ctx);
    expect(response.status).toBe(200);
    const body = await response.text();
    expect(webhookCalls).toEqual([
      { url: "https://worker.test/telegram", secret: "whsec" },
    ]);
    expect(body).toContain("WORKER_BASE_URL=https://worker.test");
    expect(body).toContain("install-runner.sh");
    expect(body).not.toContain("123:FAKE_TOKEN");
    expect(body).not.toContain("runner-secret");
  });

  test("/setup derives the webhook secret from the bot token when none is configured", async () => {
    const repo = new FakeRepo();
    const webhookCalls: Array<{ url: string; secret: string }> = [];
    const app = createApp({
      config: {
        webhookSecret: undefined,
        botToken: "999:REAL_TOKEN",
        runnerSecret: "runner-secret",
        allowedUserIds: new Set(["42"]),
        leaseSeconds: 1800,
        maxAttempts: 3,
      },
      repo,
      setWebhook: async (url: string, secret: string) => {
        webhookCalls.push({ url, secret });
        return { ok: true };
      },
      sendMessage: async () => ({ ok: true }),
    });
    const ctx = { waitUntil: () => {} };
    const response = await app.fetch(new Request("https://worker.test/setup"), ctx);
    expect(response.status).toBe(200);
    expect(webhookCalls[0]?.secret).toBe(await deriveWebhookSecret("999:REAL_TOKEN"));
    expect(webhookCalls[0]?.secret).not.toContain("REAL_TOKEN");
    const body = await response.text();
    expect(body).not.toContain("999:REAL_TOKEN");
  });

  test("/setup is throttled for about an hour, then calls again; a token change calls at once", async () => {
    const { app, repo, ctx, webhookCalls } = makeApp();
    await app.fetch(new Request("https://worker.test/setup"), ctx);
    await app.fetch(new Request("https://worker.test/setup"), ctx);
    await app.fetch(new Request("https://worker.test/setup"), ctx);
    expect(webhookCalls.length).toBe(1);

    // Backdate the recorded success by two hours: the next visit re-registers.
    for (const entry of repo.stateValues.values()) {
      entry.updatedAt -= 7200;
    }
    await app.fetch(new Request("https://worker.test/setup"), ctx);
    expect(webhookCalls.length).toBe(2);

    // Same stored success, different bot token: fingerprint differs, so the
    // webhook is registered again immediately.
    const changedCalls: Array<{ url: string; secret: string }> = [];
    const changed = createApp({
      config: {
        webhookSecret: "whsec",
        botToken: "999:CHANGED_TOKEN",
        runnerSecret: "runner-secret",
        allowedUserIds: new Set(["42"]),
        leaseSeconds: 1800,
        maxAttempts: 3,
      },
      repo,
      setWebhook: async (url: string, secret: string) => {
        changedCalls.push({ url, secret });
        return { ok: true };
      },
      sendMessage: async () => ({ ok: true }),
    });
    await changed.fetch(new Request("https://worker.test/setup"), ctx);
    expect(changedCalls.length).toBe(1);
    await changed.fetch(new Request("https://worker.test/setup"), ctx);
    expect(changedCalls.length).toBe(1);
  });

  test("/id answers a non-allowlisted sender with only their own ID and enqueues nothing", async () => {
    const { app, repo, sent, ctx, flush } = makeApp();
    const update = {
      update_id: 9200,
      message: {
        message_id: 11,
        chat: { id: 555 },
        from: { id: 777 },
        text: "/id",
      },
    };
    const response = await app.fetch(webhookRequest(update), ctx);
    await flush();
    expect(response.status).toBe(200);
    expect(repo.jobs.size).toBe(0);
    expect(sent.map((m) => m.text)).toEqual(["Your Telegram ID: 777"]);
  });

  test("/start@botname also answers with the sender ID", async () => {
    const { app, repo, sent, ctx, flush } = makeApp();
    const update = {
      update_id: 9201,
      message: {
        message_id: 12,
        chat: { id: 555 },
        from: { id: 42 },
        text: "/start@tele_post_bot",
      },
    };
    await app.fetch(webhookRequest(update), ctx);
    await flush();
    expect(repo.jobs.size).toBe(0);
    expect(sent.map((m) => m.text)).toEqual(["Your Telegram ID: 42"]);
  });
});

async function claimedJob() {
  const made = makeApp();
  await made.app.fetch(webhookRequest(VIDEO_UPDATE), made.ctx);
  await made.app.fetch(runnerRequest("/runner/claim", { runnerId: "r1" }), made.ctx);
  await made.flush();
  made.sent.length = 0;
  return made;
}

function uploadRequest(path: string, init: RequestInit): Request {
  return new Request(`https://worker.test${path}`, init);
}

describe("runner upload through the Worker into R2", () => {
  test("init/part/complete stores the object and status reports it", async () => {
    const { app, ctx, r2 } = await claimedJob();

    const statusBefore = await app.fetch(
      uploadRequest("/runner/jobs/job-1/upload/status", {
        method: "GET",
        headers: { authorization: "Bearer runner-secret", "x-lease-token": "lease-1" },
      }),
      ctx,
    );
    expect(statusBefore.status).toBe(200);
    expect(await statusBefore.json()).toEqual({ exists: false });

    const init = await app.fetch(
      runnerRequest("/runner/jobs/job-1/upload/init", {
        leaseToken: "lease-1",
        size: 11,
        uploadId: "",
      }),
      ctx,
    );
    expect(init.status).toBe(200);
    const initBody: { uploadId: string; partSize: number } = await init.json();
    expect(initBody.uploadId).toBe("up-1");
    expect(initBody.partSize).toBe(UPLOAD_PART_SIZE_BYTES);

    const part = await app.fetch(
      uploadRequest("/runner/jobs/job-1/upload/part?partNumber=1", {
        method: "POST",
        headers: {
          authorization: "Bearer runner-secret",
          "x-lease-token": "lease-1",
          "x-upload-id": "up-1",
          "content-type": "application/octet-stream",
        },
        body: "hello-video",
      }),
      ctx,
    );
    expect(part.status).toBe(200);
    expect(await part.json()).toEqual({ etag: "etag-1", partNumber: 1 });

    const complete = await app.fetch(
      runnerRequest("/runner/jobs/job-1/upload/complete", {
        leaseToken: "lease-1",
        uploadId: "up-1",
        parts: [{ partNumber: 1, etag: "etag-1" }],
      }),
      ctx,
    );
    expect(complete.status).toBe(200);
    expect(r2.objects.get("jobs/job-1/video.mp4")?.size).toBe(11);
    expect(r2.objects.get("jobs/job-1/video.mp4")?.customMetadata).toEqual({
      "job-id": "job-1",
      "declared-size": "11",
    });

    const statusAfter = await app.fetch(
      uploadRequest("/runner/jobs/job-1/upload/status", {
        method: "GET",
        headers: { authorization: "Bearer runner-secret", "x-lease-token": "lease-1" },
      }),
      ctx,
    );
    const statusBody: {
      exists: boolean;
      size?: number;
      metadata?: Record<string, string>;
    } = await statusAfter.json();
    expect(statusBody.exists).toBe(true);
    expect(statusBody.size).toBe(11);
    expect(statusBody.metadata).toEqual({ "job-id": "job-1", "declared-size": "11" });
  });

  test("wrong lease token is fenced with 409 on init and part", async () => {
    const { app, ctx } = await claimedJob();
    const init = await app.fetch(
      runnerRequest("/runner/jobs/job-1/upload/init", {
        leaseToken: "other-lease",
        size: 11,
        uploadId: "",
      }),
      ctx,
    );
    expect(init.status).toBe(409);

    const made = await claimedJob();
    const initOk = await made.app.fetch(
      runnerRequest("/runner/jobs/job-1/upload/init", {
        leaseToken: "lease-1",
        size: 11,
        uploadId: "",
      }),
      made.ctx,
    );
    const { uploadId } = await initOk.json<{ uploadId: string }>();
    const part = await made.app.fetch(
      uploadRequest("/runner/jobs/job-1/upload/part?partNumber=1", {
        method: "POST",
        headers: {
          authorization: "Bearer runner-secret",
          "x-lease-token": "stale-lease",
          "x-upload-id": uploadId,
        },
        body: "hello-video",
      }),
      made.ctx,
    );
    expect(part.status).toBe(409);
  });

  test("oversized part is rejected", async () => {
    const { app, ctx } = await claimedJob();
    const init = await app.fetch(
      runnerRequest("/runner/jobs/job-1/upload/init", {
        leaseToken: "lease-1",
        size: UPLOAD_PART_SIZE_BYTES + 1,
        uploadId: "",
      }),
      ctx,
    );
    const { uploadId } = await init.json<{ uploadId: string }>();
    const part = await app.fetch(
      uploadRequest("/runner/jobs/job-1/upload/part?partNumber=1", {
        method: "POST",
        headers: {
          authorization: "Bearer runner-secret",
          "x-lease-token": "lease-1",
          "x-upload-id": uploadId,
          // The real runner always sends Content-Length; Bun's Request
          // does not add one for a string body, so set it explicitly.
          "content-length": String(UPLOAD_PART_SIZE_BYTES + 1),
        },
        body: "x".repeat(UPLOAD_PART_SIZE_BYTES + 1),
      }),
      ctx,
    );
    expect(part.status).toBe(413);
  });

  test("dead multipart upload: part returns 409 unknown_upload, not 502", async () => {
    const { app, ctx, r2 } = await claimedJob();
    const init = await app.fetch(
      runnerRequest("/runner/jobs/job-1/upload/init", {
        leaseToken: "lease-1",
        size: 11,
        uploadId: "",
      }),
      ctx,
    );
    const { uploadId } = await init.json<{ uploadId: string }>();
    // Server-side the upload was aborted/expired; resume still returns a
    // handle (real R2 behavior) whose uploadPart throws NoSuchUpload.
    r2.uploads.delete(uploadId);

    const part = await app.fetch(
      uploadRequest("/runner/jobs/job-1/upload/part?partNumber=1", {
        method: "POST",
        headers: {
          authorization: "Bearer runner-secret",
          "x-lease-token": "lease-1",
          "x-upload-id": uploadId,
        },
        body: "hello-video",
      }),
      ctx,
    );
    expect(part.status).toBe(409);
    expect(await part.json()).toEqual({ ok: false, error: "unknown_upload" });
  });

  test("dead multipart upload: complete returns 409 unknown_upload, not 502", async () => {
    const { app, ctx, r2 } = await claimedJob();
    const init = await app.fetch(
      runnerRequest("/runner/jobs/job-1/upload/init", {
        leaseToken: "lease-1",
        size: 11,
        uploadId: "",
      }),
      ctx,
    );
    const { uploadId } = await init.json<{ uploadId: string }>();
    const part = await app.fetch(
      uploadRequest("/runner/jobs/job-1/upload/part?partNumber=1", {
        method: "POST",
        headers: {
          authorization: "Bearer runner-secret",
          "x-lease-token": "lease-1",
          "x-upload-id": uploadId,
        },
        body: "hello-video",
      }),
      ctx,
    );
    expect(part.status).toBe(200);
    r2.uploads.delete(uploadId);

    const complete = await app.fetch(
      runnerRequest("/runner/jobs/job-1/upload/complete", {
        leaseToken: "lease-1",
        uploadId,
        parts: [{ partNumber: 1, etag: "etag-1" }],
      }),
      ctx,
    );
    expect(complete.status).toBe(409);
    expect(await complete.json()).toEqual({ ok: false, error: "unknown_upload" });
  });

  test("partNumber beyond the declared size cap is rejected", async () => {
    const { app, ctx } = await claimedJob();
    const init = await app.fetch(
      runnerRequest("/runner/jobs/job-1/upload/init", {
        leaseToken: "lease-1",
        size: 11,
        uploadId: "",
      }),
      ctx,
    );
    const { uploadId } = await init.json<{ uploadId: string }>();
    const part = await app.fetch(
      uploadRequest("/runner/jobs/job-1/upload/part?partNumber=2", {
        method: "POST",
        headers: {
          authorization: "Bearer runner-secret",
          "x-lease-token": "lease-1",
          "x-upload-id": uploadId,
        },
        body: "x",
      }),
      ctx,
    );
    expect(part.status).toBe(422);
  });

  test("part shorter than the declared size expects is rejected", async () => {
    const { app, ctx } = await claimedJob();
    const init = await app.fetch(
      runnerRequest("/runner/jobs/job-1/upload/init", {
        leaseToken: "lease-1",
        size: 11,
        uploadId: "",
      }),
      ctx,
    );
    const { uploadId } = await init.json<{ uploadId: string }>();
    const part = await app.fetch(
      uploadRequest("/runner/jobs/job-1/upload/part?partNumber=1", {
        method: "POST",
        headers: {
          authorization: "Bearer runner-secret",
          "x-lease-token": "lease-1",
          "x-upload-id": uploadId,
          "content-length": "5",
        },
        body: "hello",
      }),
      ctx,
    );
    expect(part.status).toBe(422);
  });

  test("complete whose object size differs from the declared size deletes the object and returns 422", async () => {
    const { app, ctx, r2 } = await claimedJob();
    const init = await app.fetch(
      runnerRequest("/runner/jobs/job-1/upload/init", {
        leaseToken: "lease-1",
        size: 11,
        uploadId: "",
      }),
      ctx,
    );
    const { uploadId } = await init.json<{ uploadId: string }>();
    const part = await app.fetch(
      uploadRequest("/runner/jobs/job-1/upload/part?partNumber=1", {
        method: "POST",
        headers: {
          authorization: "Bearer runner-secret",
          "x-lease-token": "lease-1",
          "x-upload-id": uploadId,
        },
        body: "hello-video",
      }),
      ctx,
    );
    expect(part.status).toBe(200);

    // Listing the same part twice makes the fake object 22 bytes, not the
    // declared 11: the Worker must refuse and delete the stored object.
    const complete = await app.fetch(
      runnerRequest("/runner/jobs/job-1/upload/complete", {
        leaseToken: "lease-1",
        uploadId,
        parts: [
          { partNumber: 1, etag: "etag-1" },
          { partNumber: 1, etag: "etag-1" },
        ],
      }),
      ctx,
    );
    expect(complete.status).toBe(422);
    expect(r2.objects.has("jobs/job-1/video.mp4")).toBe(false);
    expect(r2.deleted).toContain("jobs/job-1/video.mp4");
  });
});

describe("scheduled sweep", () => {
  test("cron fails dead jobs, deletes objects older than 7 days, aborts old multipart uploads", async () => {
    const { app, repo, sent, r2 } = makeApp();
    await app.fetch(webhookRequest(VIDEO_UPDATE), { waitUntil: () => {} });
    await app.fetch(runnerRequest("/runner/claim", { runnerId: "r1" }), {
      waitUntil: () => {},
    });
    const job = repo.jobs.get("job-1");
    expect(job).toBeDefined();
    repo.sweepExpired = async () => [job as JobRecord];

    const eightDaysAgo = new Date(Date.now() - 8 * 24 * 60 * 60 * 1000);
    r2.objects.set("jobs/old/video.mp4", {
      size: 10,
      customMetadata: { "job-id": "old" },
      uploaded: eightDaysAgo,
    });
    r2.objects.set("jobs/new/video.mp4", {
      size: 10,
      customMetadata: { "job-id": "new" },
      uploaded: new Date(),
    });
    const stale = await r2.createMultipartUpload("jobs/stale/video.mp4");
    r2.initiated.set(stale.uploadId, eightDaysAgo);
    const fresh = await r2.createMultipartUpload("jobs/fresh/video.mp4");

    const pending: Array<Promise<unknown>> = [];
    await app.scheduled({
      waitUntil(promise: Promise<unknown>) {
        pending.push(promise);
      },
    });
    await Promise.all(pending.splice(0));

    expect(r2.deleted).toEqual(["jobs/old/video.mp4"]);
    expect(r2.objects.has("jobs/new/video.mp4")).toBe(true);
    expect(r2.aborted).toEqual([stale.uploadId]);
    expect(r2.uploads.has(fresh.uploadId)).toBe(true);
    expect(sent.map((m) => m.text).join("\n")).toContain("Could not post that video");
  });

  test("cron does not abort a fresh multipart upload just because a completed object exists at its key", async () => {
    const { app, repo, r2 } = makeApp();
    r2.objects.set("jobs/job-1/video.mp4", {
      size: 10,
      customMetadata: { "job-id": "job-1" },
      uploaded: new Date(),
    });
    const live = await r2.createMultipartUpload("jobs/job-1/video.mp4");

    await app.scheduled({ waitUntil: () => {} });

    expect(r2.aborted).not.toContain(live.uploadId);
    expect(r2.uploads.has(live.uploadId)).toBe(true);
    expect(repo.jobs.size).toBe(0);
  });
});
