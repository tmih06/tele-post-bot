import { parsePositiveInt, parseUserIdAllowlist } from "./config.ts";
import type { Env } from "./env.ts";
import { createApp } from "./handler.ts";
import type { AppDeps } from "./handler.ts";
import { createD1JobRepo } from "./jobs.ts";
import { sendTelegramMessage, setTelegramWebhook } from "./telegram-api.ts";

function buildApp(env: Env): ReturnType<typeof createApp> {
  const token = env.TELEGRAM_BOT_TOKEN;
  const deps: AppDeps = {
    config: {
      webhookSecret: env.TELEGRAM_WEBHOOK_SECRET,
      botToken: token,
      runnerSecret: env.RUNNER_SECRET,
      allowedUserIds: parseUserIdAllowlist(env.ALLOWED_TELEGRAM_USER_IDS),
      leaseSeconds: parsePositiveInt(env.LEASE_SECONDS, 1800),
      maxAttempts: parsePositiveInt(env.MAX_ATTEMPTS, 3),
    },
    repo: createD1JobRepo(env.DB),
    r2: env.VIDEOS,
    setWebhook: (url, secretToken) => {
      if (token === undefined || token === "") {
        return Promise.resolve({
          ok: false,
          description: "TELEGRAM_BOT_TOKEN is not configured",
        });
      }
      return setTelegramWebhook(token, url, secretToken);
    },
    sendMessage: (chatId, text) => {
      if (token === undefined || token === "") {
        return Promise.reject(new Error("TELEGRAM_BOT_TOKEN is not configured"));
      }
      return sendTelegramMessage(token, chatId, text);
    },
  };
  return createApp(deps);
}

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext) {
    return buildApp(env).fetch(request, ctx);
  },
  async scheduled(_controller: ScheduledController, env: Env, ctx: ExecutionContext) {
    await buildApp(env).scheduled(ctx);
  },
} satisfies ExportedHandler<Env>;
