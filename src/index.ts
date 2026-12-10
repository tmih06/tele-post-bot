import { parsePositiveInt, parseUserIdAllowlist } from "./config.ts";
import type { Env } from "./env.ts";
import { createApp } from "./handler.ts";
import { createD1JobRepo } from "./jobs.ts";
import { sendTelegramMessage } from "./telegram-api.ts";

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext) {
    const app = createApp({
      config: {
        webhookSecret: env.TELEGRAM_WEBHOOK_SECRET,
        runnerSecret: env.RUNNER_SECRET,
        allowedUserIds: parseUserIdAllowlist(env.ALLOWED_TELEGRAM_USER_IDS),
        leaseSeconds: parsePositiveInt(env.LEASE_SECONDS, 1800),
        maxAttempts: parsePositiveInt(env.MAX_ATTEMPTS, 3),
      },
      repo: createD1JobRepo(env.DB),
      sendMessage: (chatId, text) => {
        const token = env.TELEGRAM_BOT_TOKEN;
        if (token === undefined || token === "") {
          return Promise.reject(new Error("TELEGRAM_BOT_TOKEN is not configured"));
        }
        return sendTelegramMessage(token, chatId, text);
      },
    });
    return app.fetch(request, ctx);
  },
} satisfies ExportedHandler<Env>;
