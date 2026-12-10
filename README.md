# tele-post-bot (clipdrop)

Send a video link to a Telegram bot. The bot downloads the video, stores it
in Cloudflare R2 for 7 days, and posts it to your TryPost accounts. You get a
Telegram reply at each step, or a clear error.

Everything runs on free tiers:

- **Worker** (Cloudflare Workers Free, bot token stays here): Telegram
  webhook, allowlist, job queue in D1 (dedupe by `update_id`), runner API
  with leases, all Telegram replies.
- **Runner** (one Docker container, arm64 or amd64, outbound only): polls
  the Worker, runs yt-dlp/ffmpeg, uploads to R2 over the S3 API, posts to
  TryPost. Runs on a VPS, a home machine, or anywhere Docker runs.

```mermaid
flowchart LR
  U[You in Telegram] -->|video link| W[Worker<br/>webhook + D1 queue]
  W -->|claim with lease| R[Runner container]
  R -->|yt-dlp / ffmpeg| V[Video site]
  R -->|S3 upload| R2[(R2 bucket<br/>7-day expiry)]
  R -->|POST /uploads, /posts/batch| TP[TryPost]
  R -->|progress / done / fail| W
  W -->|status replies| U
```

## How a job moves

1. You send a message with one or more video links. Telegram entities are
   parsed (UTF-16 offsets), bare links are a fallback, and each URL becomes
   one job. Redelivered updates dedupe on `(update_id, url_index)`.
2. Only Telegram user IDs in `ALLOWED_TELEGRAM_USER_IDS` are served. The
   allowlist is mandatory: empty means deny everyone.
3. The runner claims the oldest pending job with a lease (30 min, renewed by
   progress reports). A lost/expired lease makes the job claimable again;
   after `MAX_ATTEMPTS` claims Worker marks it failed and tells you.
4. The runner validates the URL (http/https, no embedded credentials, no
   private/local hosts by literal or by DNS resolution), downloads the
   video, and normalizes to H.264+AAC MP4 with ffmpeg when needed. The
   downloaded bytes are probed with ffprobe and rejected if there is no
   video stream, before anything is uploaded. Download routes by platform:
   - **TikTok**: TikWM API first (`data.hdplay || data.play`, throttled to
     ~1 req/s), yt-dlp as fallback. Photo posts get a clear "photo post,
     not a video" error.
   - **YouTube**: yt-dlp through the in-container Cloudflare WARP socks5
     proxy (loopback only), which passes bot checks that block direct IPs.
   - **Everything else**: yt-dlp direct; on a bot-block error the runner
     retries once through WARP before failing.

   Guards: `MAX_FILE_BYTES` (default 950 MiB, also yt-dlp `--max-filesize`)
   and `MAX_DURATION_SEC` (default 3600).

5. The file uploads to R2 at `jobs/<jobId>/video.mp4` (stable key, so
   retries overwrite the same object). A bucket lifecycle rule expires
   `jobs/` objects after 7 days.
6. The runner creates one TryPost upload, then one `POST /posts/batch`
   with that single `upload_token` shared as top-level media across all
   destinations, per-network settings filled in (TikTok `privacy_level`,
   YouTube title from the video title, etc.). Default `POST_MODE=draft`.
7. The Worker replies: queued, downloading, uploaded, posting, done
   (with platform count), or the failure stage and reason.

### Retries never double-post

Each step records durable state before the next step starts:

- **Download** reuses a recorded local file of the expected size.
- **R2 upload** HEADs the stable key first and reuses a matching object.
- **TryPost** records the upload URL before the batch call. If the outcome
  is ambiguous, the retry reconciles by matching created posts to that
  media URL (`GET /posts`) instead of posting again. An expired upload
  token (24 h) triggers one fresh upload and batch retry.

Known residual risks: a batch that succeeds server-side while its media
URL cannot be matched, or two runners racing during a lease takeover
window, can still duplicate. Leases plus reconciliation make this narrow,
not impossible.

## Setup

You need: a Cloudflare account (Free plan is enough), a Telegram bot from
[@BotFather](https://t.me/BotFather), a TryPost Cloud subscription (or a
self-hosted TryPost URL) with an admin API key, and a host for the runner
with Docker (for example a small Oracle VPS).

### 1. Worker and queue (Cloudflare)

```bash
bun install
bun x wrangler login

# Database and bucket
bun x wrangler d1 create tele-post-bot
# Paste the printed database_id into wrangler.jsonc (d1_databases[0]).
bun run db:migrate:remote
bun x wrangler r2 bucket create tele-post-bot-videos
bun run r2:lifecycle          # 7-day expiry rule on jobs/

# Secrets (never commit these). RUNNER_SECRET: openssl rand -hex 32
bun x wrangler secret put TELEGRAM_BOT_TOKEN
bun x wrangler secret put TELEGRAM_WEBHOOK_SECRET   # any long random string
bun x wrangler secret put RUNNER_SECRET
bun x wrangler secret put ALLOWED_TELEGRAM_USER_IDS # your numeric Telegram ID(s), comma-separated

bun run deploy
```

Then register the webhook (`YOUR_TOKEN` and `YOUR_SECRET` are the values
above, `YOUR_WORKER` is your `*.workers.dev` host):

```bash
curl "https://api.telegram.org/botYOUR_TOKEN/setWebhook" \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://YOUR_WORKER/telegram","secret_token":"YOUR_SECRET","allowed_updates":["message"]}'
```

For local development, copy `.dev.vars.example` to `.dev.vars`, fill it in,
run `bun run db:migrate:local`, then `bun run dev`.

### 2. Runner (any Docker host)

The runner makes outbound calls only. On a fresh VPS over SSH:

```bash
# On the VPS: install Docker (Debian/Ubuntu)
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker "$USER"   # then log out/in

# Copy this repo to the VPS, then:
cd clipdrop
cp .env.example .env
nano .env        # WORKER_BASE_URL, RUNNER_SECRET, TRYPOST_API_KEY, R2 keys
docker compose up -d --build
docker compose logs -f runner
```

R2 keys come from the Cloudflare dashboard (R2 → Manage API tokens). Keep
`.env` on the host only; it is gitignored.

Optional: cookies for sites that demand login. Export a Netscape-format
`cookies.txt` from your browser, put it at `./secrets/cookies.txt` on the
host (`chmod 600`), uncomment the volume line in `docker-compose.yml`, and
`docker compose up -d`.

#### When a site blocks the runner ("not a bot" / login walls)

Some platforms (notably YouTube and TikTok from datacenter/VPS IPs) refuse
automated downloads. Built-in routes cover the known cases without any
configuration: YouTube goes through the in-container Cloudflare WARP proxy
(loopback socks5, registration persisted in the `warp-state` volume, no
NET_ADMIN needed), TikTok goes through the TikWM API, and other sites
retry once through WARP after a block error.

If a failure reply still names a bot wall, it tells you exactly which
runner variables to set. Both knobs apply to yt-dlp traffic only — never
to Worker, R2, or TryPost calls:

- `PROXY_URL` (http or socks5) for all yt-dlp downloads, or per platform:
  `PROXY_URL_YOUTUBE`, `PROXY_URL_TIKTOK`, `PROXY_URL_INSTAGRAM`,
  `PROXY_URL_FACEBOOK` (any site's name uppercased works). An explicit
  per-platform proxy beats WARP for that platform.
- `COOKIES_FILE` for all, or per platform: `COOKIES_FILE_YOUTUBE`,
  `COOKIES_FILE_TIKTOK`, ... pointing at Netscape cookies files mounted
  read-only into the container (see the commented volume in
  `docker-compose.yml`; mount each extra file the same way).

`WARP_ENABLED=0` disables WARP (YouTube then relies on its per-platform
proxy/cookies). A download-only residential proxy plus fresh cookies is
the usual cure for remaining bot walls.

## Configuration

Worker (secrets via `wrangler secret put`, plain vars in `wrangler.jsonc`):

| Name                        | Meaning                                                         |
| --------------------------- | --------------------------------------------------------------- |
| `TELEGRAM_BOT_TOKEN`        | Bot token (secret, Worker only)                                 |
| `TELEGRAM_WEBHOOK_SECRET`   | Expected `secret_token` header (secret)                         |
| `RUNNER_SECRET`             | Bearer token for runner API (secret)                            |
| `ALLOWED_TELEGRAM_USER_IDS` | Comma-separated allowlist (secret, mandatory)                   |
| `LEASE_SECONDS`             | Runner lease length, renewed per progress report (default 1800) |
| `MAX_ATTEMPTS`              | Claims per job before terminal failure (default 3)              |

Runner (`.env`, see `.env.example` for every key):

| Name                                                                       | Meaning                                                                                                                                        |
| -------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| `WORKER_BASE_URL`, `RUNNER_SECRET`                                         | Worker API endpoint and token                                                                                                                  |
| `TRYPOST_BASE_URL`                                                         | Default `https://app.trypost.it/api` (TryPost Cloud); override for self-hosted                                                                 |
| `TRYPOST_API_KEY`                                                          | TryPost workspace API key (admin)                                                                                                              |
| `POST_MODE`                                                                | `draft` (default), `queue`, or `now`                                                                                                           |
| `TARGET_ACCOUNT_IDS`                                                       | Empty = all connected accounts that accept video                                                                                               |
| `TIKTOK_PRIVACY_LEVEL`                                                     | Optional override (`PUBLIC_TO_EVERYONE`, `SELF_ONLY`, ...); default validated against TikTok creator info                                      |
| `R2_ENDPOINT_URL`, `R2_BUCKET`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` | S3 API upload settings                                                                                                                         |
| `MAX_FILE_BYTES`, `MAX_DURATION_SEC`                                       | Download guards                                                                                                                                |
| `PROXY_URL`, `COOKIES_FILE`                                                | Optional yt-dlp-only egress/cookies; per-platform overrides `PROXY_URL_<PLATFORM>`, `COOKIES_FILE_<PLATFORM>` win (see bot-wall section above) |
| `WARP_ENABLED`, `WARP_PROXY_URL`                                           | In-container Cloudflare WARP proxy (default `socks5h://127.0.0.1:40000`): YouTube egress + block retry, loopback only                          |

TryPost notes (from docs.trypost.it): 60 requests/minute per workspace,
`Retry-After` on 429 is honoured by the runner, 409 is retried, upload
tokens live 24 hours and are single-use outside a batch, video cap 1 GB.

## Development

```bash
bun run check        # vp check (lint/fmt/types) + tsc --noEmit
bun test tests       # Worker unit tests (webhook, leases, TryPost payloads are in Python)
bun run build        # wrangler deploy --dry-run (no deploy)
bun run docker:test  # build runner image, run Python unit tests inside it
PYTHONPATH=container python3 -m unittest discover -s container/tests   # same, on the host
docker compose config
```

Repo layout:

```text
src/            Worker: handler.ts (routes), jobs.ts (D1 queue+leases),
                telegram.ts (update parsing), source-url.ts, auth.ts
migrations/     D1 schema (jobs + job_events)
container/      Runner image: runner/ (poll, download, upload, post), tests/
scripts/        r2-lifecycle.mjs (7-day rule via wrangler)
docker-compose.yml, .env.example, .dev.vars.example
```

## Security notes

- Webhook secret and runner bearer are compared in constant time
  (SHA-256 digest compare). No secrets, user IDs, or account IDs belong in
  this repo; `.dev.vars`, `.env*`, and `cookies*.txt` are gitignored.
- The runner never passes user input through a shell, rejects
  private/local destinations before download, and redacts configured
  secrets from errors and logs. Residual DNS-rebinding risk between the
  runner's resolution check and yt-dlp's own lookups is documented in
  `container/runner/urlvalidate.py`.
- The runner image runs as a non-root user and opens no ports.
