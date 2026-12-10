import { describe, expect, test } from "bun:test";
import { createApp } from "../src/handler.ts";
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
  private counter = 0;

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

function makeApp() {
  const repo = new FakeRepo();
  const sent: Array<{ chatId: string; text: string }> = [];
  const deps: AppDeps = {
    config: {
      webhookSecret: "whsec",
      runnerSecret: "runner-secret",
      allowedUserIds: new Set(["42"]),
      leaseSeconds: 1800,
      maxAttempts: 3,
    },
    repo,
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
  return { app, repo, sent, ctx, flush };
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
