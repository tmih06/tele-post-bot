/**
 * Worker environment. Secrets are set with `wrangler secret put` (or the
 * dashboard) and must never be committed:
 * - TELEGRAM_BOT_TOKEN        bot token, used by the Worker to reply
 * - TELEGRAM_WEBHOOK_SECRET   optional; when unset, the webhook secret is
 *                             derived from the bot token (see /setup)
 * - RUNNER_SECRET             bearer token the Docker runner presents
 * - ALLOWED_TELEGRAM_USER_IDS comma-separated Telegram user IDs (mandatory;
 *                             empty means deny everyone, except /id replies)
 *
 * Plain vars (wrangler.jsonc):
 * - LEASE_SECONDS             runner lease length, renewed by progress
 *                             reports (default 1800)
 * - MAX_ATTEMPTS              claims per job before it fails (default 3)
 */
export interface Env {
  DB: D1Database;
  VIDEOS?: R2Bucket;
  TELEGRAM_BOT_TOKEN?: string;
  TELEGRAM_WEBHOOK_SECRET?: string;
  RUNNER_SECRET?: string;
  ALLOWED_TELEGRAM_USER_IDS?: string;
  LEASE_SECONDS?: string;
  MAX_ATTEMPTS?: string;
}
