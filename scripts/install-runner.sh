#!/usr/bin/env bash
# tele-post-bot runner installer: one command on a fresh or existing Docker host.
#
#   bash <(curl -fsSL https://raw.githubusercontent.com/tmih06/tele-post-bot/main/scripts/install-runner.sh)
#
# Clones (or updates) ~/tele-post-bot, asks for the three values the runner
# needs (Worker URL, runner secret, TryPost API key) without echoing the
# secrets, writes .env with mode 600, and starts the runner with
# `docker compose up -d --build`. Safe to re-run: existing .env values are
# kept when you just press Enter at a prompt, and preset environment
# variables (WORKER_BASE_URL=..., RUNNER_SECRET=..., TRYPOST_API_KEY=...)
# skip their prompt entirely.
set -euo pipefail

REPO_URL="${TELE_POST_BOT_REPO_URL:-https://github.com/tmih06/tele-post-bot.git}"
TARGET_DIR="${TELE_POST_BOT_DIR:-$HOME/tele-post-bot}"

log() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

command -v git >/dev/null 2>&1 || die "git is not installed. Install it first (e.g. sudo apt install git), then re-run this command."
command -v docker >/dev/null 2>&1 || die "Docker is not installed. Install it first: curl -fsSL https://get.docker.com | sudo sh — then re-run this command."
docker compose version >/dev/null 2>&1 || die "Docker Compose plugin is missing. Install it with Docker Desktop or your distro package, then re-run this command."

# --- get or update the code -------------------------------------------------
if [ -d "$TARGET_DIR/.git" ]; then
  log "Updating existing checkout in $TARGET_DIR ..."
  if ! git -C "$TARGET_DIR" pull --ff-only; then
    log "warning: git pull failed (local changes?); continuing with the existing checkout."
  fi
elif [ -e "$TARGET_DIR" ] && [ -n "$(ls -A "$TARGET_DIR" 2>/dev/null)" ]; then
  if [ -f "$TARGET_DIR/docker-compose.yml" ]; then
    log "Using existing directory $TARGET_DIR (not a git checkout; skipping clone/update)."
  else
    die "$TARGET_DIR already exists and is not a tele-post-bot checkout. Move it aside or set TELE_POST_BOT_DIR to a fresh path, then re-run."
  fi
else
  log "Cloning tele-post-bot into $TARGET_DIR ..."
  git clone "$REPO_URL" "$TARGET_DIR"
fi
cd "$TARGET_DIR"

# --- values: preset env > existing .env > prompt ----------------------------
existing_value() {
  # Print the KEY=value value from an existing .env, or nothing.
  local key="$1"
  [ -f .env ] || return 0
  local line
  line="$(grep -E "^${key}=" .env | tail -n 1 || true)"
  printf '%s' "${line#*=}"
}

ask_value() {
  # $1=env var name, $2=prompt label, $3=secret(1/0), $4=preset value, $5=existing value
  local name="$1" label="$2" secret="$3" preset="$4" existing="$5"
  if [ -n "$preset" ]; then
    printf '%s' "$preset"
    return 0
  fi
  local value=""
  if [ "$secret" = "1" ]; then
    # -s: no echo; input is not part of the command line or shell history.
    # The trailing newline after a silent read must go to stderr: this
    # function's stdout is captured by $(...) and becomes the value.
    read -rsp "$label " value || value=""
    printf '\n' >&2
  else
    read -rp "$label " value || value=""
  fi
  if [ -z "$value" ]; then
    value="$existing"
  fi
  printf '%s' "$value"
}

WORKER_BASE_URL_VALUE="$(ask_value WORKER_BASE_URL "Worker URL (e.g. https://tele-post-bot-abc123.user.workers.dev):" 0 "${WORKER_BASE_URL:-}" "$(existing_value WORKER_BASE_URL)")"
RUNNER_SECRET_VALUE="$(ask_value RUNNER_SECRET "Runner secret (the RUNNER_SECRET from your Worker deploy; hidden while typing):" 1 "${RUNNER_SECRET:-}" "$(existing_value RUNNER_SECRET)")"
TRYPOST_API_KEY_VALUE="$(ask_value TRYPOST_API_KEY "TryPost API key (hidden while typing):" 1 "${TRYPOST_API_KEY:-}" "$(existing_value TRYPOST_API_KEY)")"

WORKER_BASE_URL_VALUE="${WORKER_BASE_URL_VALUE%/}"

[ -n "$WORKER_BASE_URL_VALUE" ] || die "Worker URL is empty. Re-run and paste your Worker address (from the /setup page)."
[ -n "$RUNNER_SECRET_VALUE" ] || die "Runner secret is empty. Re-run and paste the RUNNER_SECRET you set when deploying the Worker."
[ -n "$TRYPOST_API_KEY_VALUE" ] || die "TryPost API key is empty. Re-run and paste your TryPost workspace API key."

reject_bad_chars() {
  # $1=label, $2=value: no spaces, tabs, line breaks, or control chars.
  case "$2" in
    *" "*|*$'\t'*|*$'\n'*|*$'\r'*)
      die "$1 must not contain spaces or line breaks. Paste it again without spaces." ;;
  esac
  if printf '%s' "$2" | LC_ALL=C grep -q '[^ -~]'; then
    die "$1 contains control characters. Paste a plain value without line breaks."
  fi
}
reject_bad_chars "Worker URL" "$WORKER_BASE_URL_VALUE"
reject_bad_chars "Runner secret" "$RUNNER_SECRET_VALUE"
reject_bad_chars "TryPost API key" "$TRYPOST_API_KEY_VALUE"

case "$WORKER_BASE_URL_VALUE" in
  https://*) ;;
  http://localhost|http://localhost:*|http://localhost/*|\
  http://127.0.0.1|http://127.0.0.1:*|http://127.0.0.1/*|\
  http://[::1]|http://[::1]:*|http://[::1]/*) ;;
  *) die "Worker URL must start with https:// (plain http:// is only allowed for localhost testing). Copy the https://... address from the /setup page." ;;
esac
case "$RUNNER_SECRET_VALUE" in
  replace-me) die "Runner secret is still the placeholder. Paste your real RUNNER_SECRET." ;;
esac
case "$TRYPOST_API_KEY_VALUE" in
  replace-me) die "TryPost API key is still the placeholder. Paste your real key." ;;
esac

# --- write .env (mode 600) ---------------------------------------------------
# Preserve any other existing settings (POST_MODE, proxies, ...) by keeping
# unrelated lines from the previous .env, then setting our three keys.
tmp_env="$(mktemp)"
trap 'rm -f "$tmp_env"' EXIT
{
  printf '# tele-post-bot runner configuration (written by scripts/install-runner.sh)\n'
  printf 'WORKER_BASE_URL=%s\n' "$WORKER_BASE_URL_VALUE"
  printf 'RUNNER_SECRET=%s\n' "$RUNNER_SECRET_VALUE"
  printf 'TRYPOST_API_KEY=%s\n' "$TRYPOST_API_KEY_VALUE"
  if [ -f .env ]; then
    grep -v -E '^(WORKER_BASE_URL|RUNNER_SECRET|TRYPOST_API_KEY)=' .env \
      | grep -v -E '^\s*#' | grep -v -E '^\s*$' || true
  fi
} > "$tmp_env"
chmod 600 "$tmp_env"
mv "$tmp_env" .env
trap - EXIT
log "Wrote $TARGET_DIR/.env (mode 600)."

# --- start -------------------------------------------------------------------
log "Building and starting the runner (docker compose up -d --build) ..."
docker compose up -d --build

log ""
log "Done. The runner is starting in the background."
log "  Watch it:   cd $TARGET_DIR && docker compose logs -f runner"
log "  Send a video link (TikTok, YouTube, Instagram, Facebook, ...) to your Telegram bot."
