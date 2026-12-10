"""Runner configuration from environment variables.

Secrets arrive via the host `.env` file (docker compose `env_file`) and are
never baked into the image. See README.md / .env.example for the full list.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

DEFAULT_TRYPOST_BASE_URL = "https://app.trypost.it/api"
# 950 MiB stays under TryPost's 1 GB video cap under either reading of "GB".
DEFAULT_MAX_FILE_BYTES = 950 * 1024 * 1024
DEFAULT_MAX_DURATION_SEC = 3600


def _env_int(name: str, fallback: int) -> int:
    raw = os.environ.get(name, "").strip()
    if raw == "":
        return fallback
    try:
        value = int(raw)
    except ValueError:
        return fallback
    return value if value > 0 else fallback


def _env_list(name: str) -> list[str]:
    return [part.strip() for part in os.environ.get(name, "").split(",") if part.strip()]


def _env_platform_overrides(prefix: str) -> dict:
    overrides = {}
    for key, value in os.environ.items():
        if key.startswith(prefix) and len(key) > len(prefix) and value.strip():
            overrides[key[len(prefix):].lower()] = value.strip()
    return overrides


def _reject_placeholder(name: str, value: str) -> None:
    """Startup guard: .env.example placeholders must never run as real config."""
    lowered = (value or "").lower()
    if "replace-me" in lowered or "your_" in lowered:
        raise ValueError(
            f"{name} still has the example placeholder value from .env.example; "
            "set a real value in .env (then run: docker compose up -d)"
        )


def normalize_post_mode(raw: str) -> str:
    mode = raw.strip().lower()
    aliases = {
        "draft": "draft",
        "queue": "queue",
        "queued": "queue",
        "scheduled": "queue",
        "now": "now",
        "publish": "now",
        "publishing": "now",
    }
    if mode not in aliases:
        raise ValueError(f"POST_MODE must be draft, queue, or now (got {raw!r})")
    return aliases[mode]


@dataclass
class RunnerConfig:
    worker_base_url: str
    runner_secret: str
    runner_id: str = "runner"
    poll_interval_sec: float = 10.0
    progress_min_interval_sec: float = 15.0
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_duration_sec: int = DEFAULT_MAX_DURATION_SEC
    download_timeout_sec: int = 1800
    state_dir: str = "/state"
    work_dir: str = "/work"
    trypost_base_url: str = DEFAULT_TRYPOST_BASE_URL
    trypost_api_key: str = ""
    post_mode: str = "draft"
    target_account_ids: list[str] = field(default_factory=list)
    tiktok_privacy_level: str = ""
    discord_channel_id: str = ""
    pinterest_board_id: str = ""
    r2_endpoint_url: str = ""
    r2_bucket: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    cookies_file: str = ""
    proxy_url: str = ""
    # Per-platform overrides, for example PROXY_URL_YOUTUBE or
    # COOKIES_FILE_TIKTOK. Keys are lowercase platform names (see
    # downloader.detect_platform). These apply to yt-dlp traffic only,
    # never to Worker/R2/TryPost calls.
    proxy_by_platform: dict = field(default_factory=dict)
    cookies_by_platform: dict = field(default_factory=dict)
    # Cloudflare WARP (socks5 proxy on loopback, started by entrypoint.sh)
    # is the default egress for YouTube and the retry path for bot-blocked
    # direct downloads. Direct construction in tests defaults it off;
    # from_env defaults it on unless WARP_ENABLED=0.
    warp_enabled: bool = False
    warp_proxy_url: str = "socks5h://127.0.0.1:40000"

    @classmethod
    def from_env(cls) -> "RunnerConfig":
        worker_base_url = os.environ.get("WORKER_BASE_URL", "").strip().rstrip("/")
        if worker_base_url == "":
            raise ValueError("WORKER_BASE_URL is required (for example https://tele-post-bot.example.workers.dev)")
        runner_secret = os.environ.get("RUNNER_SECRET", "").strip()
        if runner_secret == "":
            raise ValueError("RUNNER_SECRET is required and must match the Worker secret")
        _reject_placeholder("WORKER_BASE_URL", worker_base_url)
        _reject_placeholder("RUNNER_SECRET", runner_secret)
        _reject_placeholder("TRYPOST_API_KEY", os.environ.get("TRYPOST_API_KEY", ""))
        _reject_placeholder("R2_ENDPOINT_URL", os.environ.get("R2_ENDPOINT_URL", ""))
        _reject_placeholder("R2_ACCESS_KEY_ID", os.environ.get("R2_ACCESS_KEY_ID", ""))
        _reject_placeholder("R2_SECRET_ACCESS_KEY", os.environ.get("R2_SECRET_ACCESS_KEY", ""))
        import socket

        runner_id = os.environ.get("RUNNER_ID", "").strip() or socket.gethostname()
        return cls(
            worker_base_url=worker_base_url,
            runner_secret=runner_secret,
            runner_id=runner_id,
            poll_interval_sec=_env_int("POLL_INTERVAL_SEC", 10),
            progress_min_interval_sec=_env_int("PROGRESS_MIN_INTERVAL_SEC", 15),
            max_file_bytes=_env_int("MAX_FILE_BYTES", DEFAULT_MAX_FILE_BYTES),
            max_duration_sec=_env_int("MAX_DURATION_SEC", DEFAULT_MAX_DURATION_SEC),
            download_timeout_sec=_env_int("DOWNLOAD_TIMEOUT_SEC", 1800),
            state_dir=os.environ.get("STATE_DIR", "/state").strip() or "/state",
            work_dir=os.environ.get("WORK_DIR", "/work").strip() or "/work",
            trypost_base_url=(
                os.environ.get("TRYPOST_BASE_URL", "").strip().rstrip("/")
                or DEFAULT_TRYPOST_BASE_URL
            ),
            trypost_api_key=os.environ.get("TRYPOST_API_KEY", "").strip(),
            post_mode=normalize_post_mode(os.environ.get("POST_MODE", "draft")),
            target_account_ids=_env_list("TARGET_ACCOUNT_IDS"),
            tiktok_privacy_level=os.environ.get("TIKTOK_PRIVACY_LEVEL", "").strip(),
            discord_channel_id=os.environ.get("DISCORD_CHANNEL_ID", "").strip(),
            pinterest_board_id=os.environ.get("PINTEREST_BOARD_ID", "").strip(),
            r2_endpoint_url=os.environ.get("R2_ENDPOINT_URL", "").strip().rstrip("/"),
            r2_bucket=os.environ.get("R2_BUCKET", "").strip(),
            r2_access_key_id=os.environ.get("R2_ACCESS_KEY_ID", "").strip(),
            r2_secret_access_key=os.environ.get("R2_SECRET_ACCESS_KEY", "").strip(),
            cookies_file=os.environ.get("COOKIES_FILE", "/run/secrets/cookies.txt").strip(),
            proxy_url=os.environ.get("PROXY_URL", "").strip(),
            proxy_by_platform=_env_platform_overrides("PROXY_URL_"),
            cookies_by_platform=_env_platform_overrides("COOKIES_FILE_"),
            warp_enabled=os.environ.get("WARP_ENABLED", "1").strip() != "0",
            # One knob: WARP_PROXY_PORT drives both entrypoint.sh (warp-cli
            # proxy port) and this URL. WARP_PROXY_URL, when set, overrides
            # the whole URL.
            warp_proxy_url=(
                os.environ.get("WARP_PROXY_URL", "").strip()
                or f"socks5h://127.0.0.1:{_env_int('WARP_PROXY_PORT', 40000)}"
            ),
        )

    def redact(self, text: str) -> str:
        """Strip configured secrets out of text that may reach logs or errors."""
        redacted = text
        secrets = [
            self.runner_secret,
            self.trypost_api_key,
            self.r2_secret_access_key,
            self.r2_access_key_id,
            self.proxy_url,
            *self.proxy_by_platform.values(),
        ]
        for secret in secrets:
            if secret:
                redacted = redacted.replace(secret, "***")
        return redacted
