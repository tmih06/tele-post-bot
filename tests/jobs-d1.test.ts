import { Database } from "bun:sqlite";
import { describe, expect, test } from "bun:test";
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { createD1JobRepo } from "../src/jobs.ts";

/** Minimal D1 shim over bun:sqlite so the real SQL runs in tests. */
type SqlArg = string | number | null;

class Stmt {
  private args: Array<SqlArg> = [];

  constructor(
    private db: Database,
    private sql: string,
  ) {}

  bind(...args: Array<SqlArg>): Stmt {
    this.args = args;
    return this;
  }

  async first<T = Record<string, unknown>>(): Promise<T | null> {
    const row = this.db
      .query<Record<string, unknown>, Array<SqlArg>>(this.sql)
      .get(...this.args);
    return (row ?? null) as T | null;
  }

  async all<T = Record<string, unknown>>(): Promise<{ results: Array<T> }> {
    const results = this.db
      .query<Record<string, unknown>, Array<SqlArg>>(this.sql)
      .all(...this.args);
    return { results: [...results] as Array<T> };
  }

  async run(): Promise<{ success: boolean }> {
    this.db.query(this.sql).run(...this.args);
    return { success: true };
  }
}

class FakeD1 {
  constructor(private db: Database) {}

  prepare(sql: string): Stmt {
    return new Stmt(this.db, sql);
  }
}

function makeRepo() {
  const db = new Database(":memory:");
  const root = join(import.meta.dir, "..");
  const migrationDir = join(root, "migrations");
  const names = readdirSync(migrationDir)
    .filter((name) => name.endsWith(".sql"))
    .sort();
  for (const name of names) {
    db.exec(readFileSync(join(migrationDir, name), "utf8"));
  }
  const repo = createD1JobRepo(new FakeD1(db));
  return { db, repo };
}

async function enqueue(repo: ReturnType<typeof createD1JobRepo>, maxAttempts = 3) {
  const { job } = await repo.enqueue({
    updateId: 42,
    urlIndex: 0,
    chatId: "555",
    userId: "42",
    sourceUrl: "https://example.com/clip",
    caption: null,
    maxAttempts,
  });
  return job;
}

function expireLease(db: Database, jobId: string, extra = ""): void {
  db.query(`UPDATE jobs SET lease_expires_at = 0 ${extra} WHERE id = ?`).run(jobId);
}

describe("D1 job repo claim/sweep edge cases", () => {
  test("claims a pending job and fences completion by lease", async () => {
    const { repo } = makeRepo();
    const job = await enqueue(repo);
    const claimed = await repo.claimNext("runner-1", 1800);
    expect(claimed?.id).toBe(job.id);
    expect(claimed?.attempts).toBe(1);
    const wrong = await repo.complete({
      jobId: job.id,
      leaseToken: "nope",
      r2Key: job.r2Key,
    });
    expect(wrong).toBeNull();
    const done = await repo.complete({
      jobId: job.id,
      leaseToken: claimed?.leaseToken ?? "",
      r2Key: job.r2Key,
      postNote: "Discord destination skipped: DISCORD_CHANNEL_ID is not set.",
    });
    expect(done?.status).toBe("done");
    expect(done?.postNote).toContain("Discord destination skipped");
  });

  test("reclaims an expired processing job whose lease_expires_at is NULL", async () => {
    const { db, repo } = makeRepo();
    const job = await enqueue(repo);
    const first = await repo.claimNext("runner-1", 1800);
    db.query("UPDATE jobs SET lease_expires_at = NULL WHERE id = ?").run(job.id);

    const second = await repo.claimNext("runner-2", 1800);
    expect(second?.id).toBe(job.id);
    expect(second?.attempts).toBe(2);
    expect(second?.leaseToken).not.toBe(first?.leaseToken);
  });

  test("sweep fails an exhausted expired job even when lease_token is NULL", async () => {
    const { db, repo } = makeRepo();
    const job = await enqueue(repo, 3);
    for (let claim = 0; claim < 3; claim += 1) {
      const claimed = await repo.claimNext("runner-1", 1800);
      expect(claimed?.id).toBe(job.id);
      expireLease(db, job.id);
    }
    db.query("UPDATE jobs SET lease_token = NULL WHERE id = ?").run(job.id);

    const failed = await repo.sweepExpired();
    expect(failed.map((entry) => entry.id)).toEqual([job.id]);
    expect(failed[0]?.status).toBe("failed");
    expect(await repo.claimNext("runner-1", 1800)).toBeNull();
  });

  test("sweep leaves expired jobs with attempts remaining claimable", async () => {
    const { db, repo } = makeRepo();
    const job = await enqueue(repo, 3);
    await repo.claimNext("runner-1", 1800);
    expireLease(db, job.id);

    expect(await repo.sweepExpired()).toEqual([]);
    const reclaimed = await repo.claimNext("runner-2", 1800);
    expect(reclaimed?.id).toBe(job.id);
    expect(reclaimed?.attempts).toBe(2);
  });

  test("retryable fail on the final attempt is terminal, earlier is pending", async () => {
    const { repo } = makeRepo();
    const job = await enqueue(repo, 1);
    const claimed = await repo.claimNext("runner-1", 1800);
    const failed = await repo.fail({
      jobId: job.id,
      leaseToken: claimed?.leaseToken ?? "",
      stage: "download",
      error: "boom",
      retryable: true,
    });
    expect(failed?.status).toBe("failed");

    const second = makeRepo();
    const job2 = await enqueue(second.repo, 3);
    const claimed2 = await second.repo.claimNext("runner-1", 1800);
    const pending = await second.repo.fail({
      jobId: job2.id,
      leaseToken: claimed2?.leaseToken ?? "",
      stage: "download",
      error: "boom",
      retryable: true,
    });
    expect(pending?.status).toBe("pending");
  });

  test("worker state round-trips and overwrites by key", async () => {
    const { repo } = makeRepo();
    expect(await repo.getState("setup-webhook")).toBeNull();
    await repo.setState("setup-webhook", "fingerprint-1");
    const stored = await repo.getState("setup-webhook");
    expect(stored?.value).toBe("fingerprint-1");
    expect(typeof stored?.updatedAt).toBe("number");
    await repo.setState("setup-webhook", "fingerprint-2");
    expect((await repo.getState("setup-webhook"))?.value).toBe("fingerprint-2");
  });
});
