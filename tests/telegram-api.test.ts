import { describe, expect, test } from "bun:test";
import { sendTelegramMessage } from "../src/telegram-api.ts";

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
    const fakeFetch: typeof fetch = Object.assign(
      async () =>
        Response.json({ ok: false, description: "chat not found" }, { status: 400 }),
      { preconnect: async () => {} },
    );
    const result = await sendTelegramMessage("TOKEN", "555", "hello", fakeFetch);
    expect(result.ok).toBe(false);
    expect(result.description).toBe("chat not found");
  });
});
