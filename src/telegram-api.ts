/** Minimal Telegram Bot API client (reply path only). The token never logs. */

export interface TelegramApiResult {
  ok: boolean;
  description?: string;
}

export async function sendTelegramMessage(
  token: string,
  chatId: string,
  text: string,
  fetchFn: typeof fetch = fetch,
): Promise<TelegramApiResult> {
  const response = await fetchFn(`https://api.telegram.org/bot${token}/sendMessage`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ chat_id: chatId, text }),
  });
  const body = (await response.json().catch(() => null)) as {
    ok?: unknown;
    description?: unknown;
  } | null;
  return {
    ok: response.ok && body?.ok === true,
    description: typeof body?.description === "string" ? body.description : undefined,
  };
}
