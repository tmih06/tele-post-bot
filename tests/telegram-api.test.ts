import { describe, expect, test } from "bun:test";
import {
  deriveWebhookSecret,
  sendTelegramMessage,
  setTelegramWebhook,
} from "../src/telegram-api.ts";

describe("sendTelegramMessage", () => {
  test("posts chat_id and text to the Bot API", async () => {
    let seenUrl = "";
    let seenBody: Record<string, unknown> = {};
    const fakeFetch = (async (input: string | URL | Request, init?: RequestInit) => {
      seenUrl = String(input);
      seenBody = JSON.parse(String(init?.body)) as Record<string, unknown>;
      return Response.json({ ok: true, result: {} });
    }) as typeof fetch;

    const result = await sendTelegramMessage("TOKEN", "555", "hello", fakeFetch);
    expect(result.ok).toBe(true);
    expect(seenUrl).toBe("https://api.telegram.org/botTOKEN/sendMessage");
    expect(seenBody).toEqual({ chat_id: "555", text: "hello" });
  });

  test("reports failure descriptions", async () => {
    let calls = 0;
    const fakeFetch: typeof fetch = Object.assign(
      async () => {
        calls += 1;
        return Response.json(
          { ok: false, description: "chat not found" },
          { status: 400 },
        );
      },
      { preconnect: async () => {} },
    );
    const result = await sendTelegramMessage(
      "TOKEN",
      "555",
      "hello",
      fakeFetch,
      async () => {},
    );
    expect(result.ok).toBe(false);
    expect(result.description).toBe("chat not found");
    expect(calls).toBe(1);
  });

  test("retries 429 honouring parameters.retry_after, then succeeds", async () => {
    const sleeps: Array<number> = [];
    let calls = 0;
    const fakeFetch: typeof fetch = Object.assign(
      async () => {
        calls += 1;
        if (calls === 1) {
          return Response.json(
            {
              ok: false,
              error_code: 429,
              description: "Too Many Requests: retry after 2",
              parameters: { retry_after: 2 },
            },
            { status: 429 },
          );
        }
        return Response.json({ ok: true, result: {} });
      },
      { preconnect: async () => {} },
    );

    const result = await sendTelegramMessage(
      "TOKEN",
      "555",
      "hello",
      fakeFetch,
      async (ms) => {
        sleeps.push(ms);
      },
    );
    expect(result.ok).toBe(true);
    expect(calls).toBe(2);
    expect(sleeps).toEqual([2000]);
  });

  test("retries 5xx with backoff, then succeeds", async () => {
    const sleeps: Array<number> = [];
    let calls = 0;
    const fakeFetch: typeof fetch = Object.assign(
      async () => {
        calls += 1;
        if (calls < 3) {
          return Response.json(
            { ok: false, error_code: 502, description: "Bad Gateway" },
            { status: 502 },
          );
        }
        return Response.json({ ok: true, result: {} });
      },
      { preconnect: async () => {} },
    );

    const result = await sendTelegramMessage(
      "TOKEN",
      "555",
      "hello",
      fakeFetch,
      async (ms) => {
        sleeps.push(ms);
      },
    );
    expect(result.ok).toBe(true);
    expect(calls).toBe(3);
    expect(sleeps).toEqual([500, 1000]);
  });

  test("gives up after a few retries on persistent 5xx", async () => {
    let calls = 0;
    const fakeFetch: typeof fetch = Object.assign(
      async () => {
        calls += 1;
        return Response.json(
          { ok: false, error_code: 500, description: "Internal Server Error" },
          { status: 500 },
        );
      },
      { preconnect: async () => {} },
    );

    const result = await sendTelegramMessage(
      "TOKEN",
      "555",
      "hello",
      fakeFetch,
      async () => {},
    );
    expect(result.ok).toBe(false);
    expect(result.description).toBe("Internal Server Error");
    expect(calls).toBe(4);
  });

  test("retries a network throw, then succeeds", async () => {
    let calls = 0;
    const fakeFetch: typeof fetch = Object.assign(
      async () => {
        calls += 1;
        if (calls === 1) {
          throw new Error("socket reset");
        }
        return Response.json({ ok: true, result: {} });
      },
      { preconnect: async () => {} },
    );

    const result = await sendTelegramMessage(
      "TOKEN",
      "555",
      "hello",
      fakeFetch,
      async () => {},
    );
    expect(result.ok).toBe(true);
    expect(calls).toBe(2);
  });
});

describe("webhook secret derivation and setWebhook", () => {
  test("derived secret is deterministic, token-shaped, and different per token", async () => {
    const first = await deriveWebhookSecret("111:AAA");
    const again = await deriveWebhookSecret("111:AAA");
    const other = await deriveWebhookSecret("222:BBB");
    expect(first).toBe(again);
    expect(first).not.toBe(other);
    expect(first).not.toContain("AAA");
    expect(first).toMatch(/^[0-9a-f]{64}$/);
  });

  test("setTelegramWebhook posts url, secret_token and allowed_updates", async () => {
    let seenUrl = "";
    let seenBody: Record<string, unknown> = {};
    const fakeFetch: typeof fetch = Object.assign(
      async (input: string | URL | Request, init?: RequestInit) => {
        seenUrl = String(input);
        seenBody = JSON.parse(String(init?.body)) as Record<string, unknown>;
        return Response.json({ ok: true, result: true });
      },
      { preconnect: async () => {} },
    );
    const result = await setTelegramWebhook(
      "TOKEN",
      "https://worker.example/telegram",
      "s3cret",
      fakeFetch,
    );
    expect(result.ok).toBe(true);
    expect(seenUrl).toBe("https://api.telegram.org/botTOKEN/setWebhook");
    expect(seenBody).toEqual({
      url: "https://worker.example/telegram",
      secret_token: "s3cret",
      allowed_updates: ["message"],
    });
  });
});
