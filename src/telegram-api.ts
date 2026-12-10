/** Minimal Telegram Bot API client (reply path only). The token never logs. */

export interface TelegramApiResult {
  ok: boolean;
  description?: string;
  errorCode?: number;
  retryAfterSec?: number;
}

export type SleepFn = (ms: number) => Promise<void>;

const MAX_ATTEMPTS = 4;

const defaultSleep: SleepFn = (ms) =>
  new Promise((resolve) => {
    setTimeout(resolve, ms);
  });

function backoffMs(attempt: number): number {
  return Math.min(30_000, 500 * 2 ** (attempt - 1));
}

function retryAfterSecOf(body: Record<string, unknown> | null): number | undefined {
  const parameters = body?.parameters;
  if (typeof parameters !== "object" || parameters === null) {
    return undefined;
  }
  const value = (parameters as Record<string, unknown>).retry_after;
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? value
    : undefined;
}

/**
 * Webhook secret derived from the bot token (used when
 * TELEGRAM_WEBHOOK_SECRET is not set, e.g. a fresh deploy-button install).
 * SHA-256 hex: knowing the derived secret does not reveal the token.
 */
export async function deriveWebhookSecret(botToken: string): Promise<string> {
  const data = new TextEncoder().encode(`tele-post-bot-webhook-v1:${botToken}`);
  const digest = await crypto.subtle.digest("SHA-256", data);
  return [...new Uint8Array(digest)]
    .map((byte) => byte.toString(16).padStart(2, "0"))
    .join("");
}

export async function setTelegramWebhook(
  token: string,
  url: string,
  secretToken: string,
  fetchFn: typeof fetch = fetch,
): Promise<TelegramApiResult> {
  const response = await fetchFn(`https://api.telegram.org/bot${token}/setWebhook`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      url,
      secret_token: secretToken,
      allowed_updates: ["message"],
    }),
  });
  const body = (await response.json().catch(() => null)) as {
    ok?: unknown;
    description?: unknown;
    error_code?: unknown;
  } | null;
  return {
    ok: response.ok && body?.ok === true,
    description: typeof body?.description === "string" ? body.description : undefined,
    errorCode: typeof body?.error_code === "number" ? body.error_code : response.status,
  };
}

export async function sendTelegramMessage(
  token: string,
  chatId: string,
  text: string,
  fetchFn: typeof fetch = fetch,
  sleepFn: SleepFn = defaultSleep,
): Promise<TelegramApiResult> {
  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt += 1) {
    let response: Response;
    let body: Record<string, unknown> | null;
    try {
      response = await fetchFn(`https://api.telegram.org/bot${token}/sendMessage`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ chat_id: chatId, text }),
      });
      body = (await response.json().catch(() => null)) as Record<string, unknown> | null;
    } catch (error) {
      // Network throw: retry a few times, then surface the last failure.
      // The error (and URL) never includes the token in our logs: callers
      // log a fixed "telegram reply failed" line.
      if (attempt >= MAX_ATTEMPTS) {
        throw error;
      }
      await sleepFn(backoffMs(attempt));
      continue;
    }

    const description =
      typeof body?.description === "string" ? body.description : undefined;
    const errorCode =
      typeof body?.error_code === "number" ? body.error_code : response.status;
    const retryAfterSec = retryAfterSecOf(body);

    if (response.ok && body?.ok === true) {
      return { ok: true, description, errorCode, retryAfterSec };
    }

    const retryable =
      response.status === 429 ||
      response.status >= 500 ||
      errorCode === 429 ||
      errorCode >= 500;
    if (!retryable || attempt >= MAX_ATTEMPTS) {
      return { ok: false, description, errorCode, retryAfterSec };
    }

    const waitMs =
      (response.status === 429 || errorCode === 429) && retryAfterSec !== undefined
        ? Math.min(retryAfterSec * 1000, 60_000)
        : backoffMs(attempt);
    await sleepFn(waitMs);
  }
  return { ok: false, description: "telegram send failed" };
}
