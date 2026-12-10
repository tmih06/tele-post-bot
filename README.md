# tele-post-bot (clipdrop)

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/tmih06/tele-post-bot)

Send a video link to a Telegram bot. The bot downloads the video, stores it
in Cloudflare R2 for 7 days, and posts it to your TryPost accounts. You get a
Telegram reply at each step, or a clear error.

Everything runs on free tiers:

- **Worker** (Cloudflare Workers Free, bot token stays here): Telegram
  webhook, allowlist, job queue in D1 (dedupe by `update_id`), runner API
  with leases, all Telegram replies.
- **Runner** (one Docker container, arm64 or amd64, outbound only): polls
  the Worker, runs yt-dlp/ffmpeg, streams the video to the Worker (which
  writes it into its R2 bucket — the runner holds no storage keys), posts
  to TryPost. Runs on a VPS, a home machine, or anywhere Docker runs.

## Set up in 3 steps

1. **Turn on R2 once, then click the Deploy button above.** In the
   Cloudflare dashboard, open **R2** in the left menu and enable it (the
   free tier is enough; you do not need to create a bucket). Enabling R2
   takes you through a checkout where you add a payment method — usage
   under the free quota costs nothing, you only pay if you ever go over
   the quota. Click
   **Deploy to Cloudflare** and fill in the three values it asks for:
   your Telegram bot token (from [@BotFather](https://t.me/BotFather) →
   `/newbot`), your numeric Telegram ID (any "my ID" Telegram bot can
   tell you; once deployed you can also just message your bot `/id`), and
   a long random **runner secret** you invent. The button creates the
   database and bucket and deploys everything.
2. **Run one command on your runner server.** Open
   `https://<your-worker>.workers.dev/setup` in a browser — the page sets
   the Telegram webhook and shows the exact install command with your
   Worker address already filled in. Paste it into a terminal on the
   machine that will download videos (a small VPS or a home computer with
   Docker installed; the command is also shown in the manual setup
   below). Answer its three prompts (your runner secret and TryPost API
   key are hidden while you type).
3. **Send a video link to your bot.** TikTok, YouTube, Instagram,
   Facebook — the bot replies at each step with the result or a clear
   error.

```mermaid
flowchart LR
  U[You in Telegram] -->|video link| W[Worker<br/>webhook + D1 queue]
  W -->|claim with lease| R[Runner container]
  R -->|yt-dlp / ffmpeg| V[Video site]
  R -->|upload via Worker| W
  W -->|R2 binding| R2[(R2 bucket<br/>7-day cron expiry)]
  R -->|POST /uploads, /posts/batch| TP[TryPost]
  R -->|progress / done / fail| W
  W -->|status replies| U
```

## How a job moves

1. You send a message with one or more video links. Telegram entities are
   parsed (UTF-16 offsets), bare links are a fallback, and each URL becomes
   one job. Redelivered updates dedupe on `(update_id, url_index)`.
2. Only Telegram user IDs in `ALLOWED_TELEGRAM_USER_IDS` are served for
   video jobs. The allowlist is mandatory: empty means deny everyone —
   except `/id` and `/start`, which always answer with the sender's own
   Telegram ID (and nothing else).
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

5. The runner streams the file to the Worker in parts (each well under
   the 100 MB Free-plan request limit, authenticated with the runner
   bearer plus the job lease token); the Worker writes it into R2 at
   `jobs/<jobId>/video.mp4` (stable key, resumable per part). A daily
   Worker cron deletes `jobs/` objects older than 7 days (a Deploy
   button cannot set bucket lifecycle rules), aborts stale multipart
   uploads, and expires dead jobs.
6. The runner creates one TryPost upload, then one `POST /posts/batch`
   with that single `upload_token` shared as top-level media across all
   destinations, per-network settings filled in (TikTok `privacy_level`,
   YouTube title from the video title, etc.). Default `POST_MODE=draft`.
7. The Worker replies: queued, downloading, uploaded, posting, done
   (with platform count), or the failure stage and reason.

### Retries never double-post

Each step records durable state before the next step starts:

- **Download** reuses a recorded local file of the expected size.
- **R2 upload** asks the Worker for the stable key first and reuses a
  matching finished object; mid-upload retries resume the recorded
  multipart upload from the last completed part.
- **TryPost** records reconciliation anchors before the batch call
  (upload URL, media size + original filename, destination accounts,
  content, batch start time). The batch call is never blind-retried on
  network errors or 5xx — the response may have been lost after the batch
  committed, with the single-use upload token spent — only pre-commit
  429/409 responses retry. Because TryPost copies the media per
  destination post (new URL per post), reconciliation matches per
  destination account by media size + original filename, content, and
  created-after time, listing posts without a `status` filter (the API
  rejects `status=publishing`) and filtering locally. An expired-token
  422 is reconciled the same way, never answered with a fresh upload.
  If the outcome still cannot be proven, the job fails with "check
  TryPost before resending" instead of risking a duplicate post.

Known residual risks: two runners racing during a lease takeover window
can still duplicate. When reconciliation cannot prove the outcome the
bot errs toward asking you to check TryPost before resending, rather
than posting twice.

## Setup

You need: a Cloudflare account (Free plan is enough), a Telegram bot from
[@BotFather](https://t.me/BotFather), a TryPost Cloud subscription (or a
self-hosted TryPost URL) with an admin API key, and a host for the runner
with Docker (for example a small Oracle VPS).

### 1. Worker and queue (Cloudflare)

The Deploy button above does all of this automatically. Manual equivalent:

```bash
git clone https://github.com/tmih06/tele-post-bot
cd tele-post-bot
bun install
bun x wrangler login

# Turn on R2 once in the Cloudflare dashboard (R2 menu; enabling it asks
# for a payment method at checkout, free under the quota), then create the
# database (paste the printed database_id into wrangler.jsonc). The bucket
# is created by `wrangler deploy` from the r2_buckets binding.
bun x wrangler d1 create tele-post-bot
bun run db:migrate:remote

# Secrets (never commit these). RUNNER_SECRET: openssl rand -hex 32
bun x wrangler secret put TELEGRAM_BOT_TOKEN
bun x wrangler secret put RUNNER_SECRET
bun x wrangler secret put ALLOWED_TELEGRAM_USER_IDS # your numeric Telegram ID(s), comma-separated
# TELEGRAM_WEBHOOK_SECRET is optional: when unset, the Worker derives the
# webhook secret from the bot token itself.

bun run deploy   # applies D1 migrations, then deploys
```

Then open `https://<your-worker>.workers.dev/setup` in a browser: the page
registers the Telegram webhook for its own address (safe to reload) and
shows the one-command runner install for this Worker. No curl-with-token
command needed; the page never prints secret values.

For local development, copy `.dev.vars.example` to `.dev.vars`, fill it in,
run `bun run db:migrate:local`, then `bun run dev`.

### 2. Runner (any Docker host)

The runner makes outbound calls only. On a fresh VPS over SSH:

```bash
# On the VPS: install Docker (Debian/Ubuntu; the installer needs sudo)
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"   # then log out/in

# One command (the /setup page shows this with your Worker URL filled in):
bash <(curl -fsSL https://raw.githubusercontent.com/tmih06/tele-post-bot/main/scripts/install-runner.sh)
# It clones/updates ~/tele-post-bot, asks for WORKER_BASE_URL, RUNNER_SECRET
# and TRYPOST_API_KEY (secrets hidden while typing), writes .env mode 600,
# and runs: docker compose up -d --build
docker compose logs -f runner   # run inside ~/tele-post-bot to watch it
```

Manual equivalent: `git clone https://github.com/tmih06/tele-post-bot`,
`cd tele-post-bot`, `cp runner.env.example .env`, fill in the three values
(`WORKER_BASE_URL`, `RUNNER_SECRET`, `TRYPOST_API_KEY` — the runner needs
nothing else), then `docker compose up -d --build`. Keep `.env` on the host
only; it is gitignored. The runner refuses to start while required values
still contain the `runner.env.example` placeholders (`replace-me`,
`YOUR_...`): fill in real values first. After editing `.env`, recreate the
container with `docker compose up -d` — values from `env_file` are read
when the container is created, so a plain restart keeps running with the
old values. Re-running the install command later updates the code and
keeps your existing `.env` values (press Enter to keep each one).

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
retry once through WARP after a block error. YouTube bot blocks are
intermittent per WARP session, so the runner also retries those once
in-process (fresh WARP session where WARP is the egress, plus YouTube's
`web_embedded`/`mweb` player clients; a bare HTTP 403 gets the same retry);
if still blocked, the job is reported
retryable and the queue tries again on a later attempt. Private,
age-restricted, and login-gated videos still fail immediately.

If a failure reply still names a bot wall, it tells you exactly which
runner variables to set. Both knobs apply to yt-dlp traffic only — never
to Worker or TryPost calls:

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

| Name                        | Meaning                                                                  |
| --------------------------- | ------------------------------------------------------------------------ |
| `TELEGRAM_BOT_TOKEN`        | Bot token (secret, Worker only)                                          |
| `TELEGRAM_WEBHOOK_SECRET`   | Optional webhook secret override; when unset, derived from the bot token |
| `RUNNER_SECRET`             | Bearer token for runner API (secret)                                     |
| `ALLOWED_TELEGRAM_USER_IDS` | Comma-separated allowlist (secret, mandatory)                            |
| `LEASE_SECONDS`             | Runner lease length, renewed per progress report (default 1800)          |
| `MAX_ATTEMPTS`              | Claims per job before terminal failure (default 3)                       |

Runner (`.env`, see `runner.env.example` for every key; only the three
required values are asked by the install command):

| Name                                                | Meaning                                                                                                                                                                                                                                                      |
| --------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `WORKER_BASE_URL`, `RUNNER_SECRET`                  | Worker API endpoint and token                                                                                                                                                                                                                                |
| `TRYPOST_BASE_URL`                                  | Default `https://app.trypost.it/api` (TryPost Cloud); override for self-hosted                                                                                                                                                                               |
| `TRYPOST_API_KEY`                                   | TryPost workspace API key (admin)                                                                                                                                                                                                                            |
| `POST_MODE`                                         | `draft` (default), `queue`, or `now`                                                                                                                                                                                                                         |
| `TARGET_ACCOUNT_IDS`                                | Empty = all connected accounts that accept video                                                                                                                                                                                                             |
| `TIKTOK_PRIVACY_LEVEL`                              | Optional override (`PUBLIC_TO_EVERYONE`, `SELF_ONLY`, ...); default validated against TikTok creator info                                                                                                                                                    |
| `MAX_FILE_BYTES`, `MAX_DURATION_SEC`                | Download guards                                                                                                                                                                                                                                              |
| `PROXY_URL`, `COOKIES_FILE`                         | Optional yt-dlp-only egress/cookies; per-platform overrides `PROXY_URL_<PLATFORM>`, `COOKIES_FILE_<PLATFORM>` win (see bot-wall section above)                                                                                                               |
| `WARP_ENABLED`, `WARP_PROXY_PORT`, `WARP_PROXY_URL` | In-container Cloudflare WARP proxy (default `socks5h://127.0.0.1:40000`): YouTube egress + block retry, loopback only. `WARP_PROXY_PORT` is the one knob for the loopback port (entrypoint and runner both use it); `WARP_PROXY_URL` overrides the whole URL |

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
scripts/        install-runner.sh (one-command runner setup)
docker-compose.yml, runner.env.example, .dev.vars.example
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
