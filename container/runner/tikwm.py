"""TikTok downloads via the TikWM API (no key), yt-dlp stays the fallback.

Lead's VPS tests: yt-dlp fails on TikTok even through WARP, while
`GET https://www.tikwm.com/api/?hd=1&url=<encoded>` passed 4/4. The JSON
carries `data.hdplay` (HD, no watermark) or `data.play` (may be relative to
https://www.tikwm.com), plus `data.title` / `data.duration`. Photo posts
return `data.images` instead of a video: those are reported clearly rather
than guessed at. TikWM allows about 1 request/second; calls are throttled.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable

from .urlvalidate import validate_and_resolve

DEFAULT_BASE_URL = "https://www.tikwm.com"
_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


class TikwmError(Exception):
    def __init__(self, message: str, retryable: bool = True):
        super().__init__(message)
        self.message = message
        self.retryable = retryable


class PhotoPostError(TikwmError):
    """The TikTok post is photos, not a video. Terminal, never retried."""

    def __init__(self, message: str):
        super().__init__(message, retryable=False)


def validate_play_url(url: str, validator=None) -> tuple[bool, str]:
    """SSRF gate for TikWM-returned media URLs (untrusted third-party JSON).

    Only https, and only hosts that pass the same literal + DNS checks as
    user-supplied source URLs. Applied to the initial play URL, to every
    redirect target, and to the final URL after redirects.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        return False, "TikWM video URL is not https; refusing to fetch it."
    check = validator or validate_and_resolve
    return check(url)


class _ValidatingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuses redirects to URLs that fail validate_play_url."""

    def __init__(self, validator=None):
        super().__init__()
        self._validator = validator

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        ok, reason = validate_play_url(newurl, self._validator)
        if not ok:
            raise TikwmError(
                f"Refusing TikWM redirect to a URL that failed safety checks: {reason}",
                retryable=False,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _remove_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


@dataclass
class TikwmVideo:
    play_url: str
    title: str
    duration_sec: float


class TikwmClient:
    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        min_interval_sec: float = 1.1,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        fetch_json: Callable[[str], dict] | None = None,
        fetch_to_file: Callable[[str, str, int, Callable[[int | None], None] | None], int] | None = None,
        timeout_sec: float = 60.0,
        url_validator=None,
        opener_factory=None,
    ):
        self.base_url = base_url.rstrip("/")
        self.min_interval_sec = min_interval_sec
        self.sleep = sleep
        self.clock = clock
        self.timeout_sec = timeout_sec
        self._url_validator = url_validator
        self._opener_factory = opener_factory
        self._fetch_json = fetch_json or self._default_fetch_json
        self._fetch_to_file = fetch_to_file or self._default_fetch_to_file
        self._last_call_at: float | None = None

    def _throttle(self) -> None:
        now = self.clock()
        if self._last_call_at is not None:
            wait = self.min_interval_sec - (now - self._last_call_at)
            if wait > 0:
                self.sleep(wait)
        self._last_call_at = self.clock()

    def _default_fetch_json(self, url: str) -> dict:
        request = urllib.request.Request(
            url,
            headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_sec) as response:
                raw = response.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TikwmError(f"TikWM lookup failed: {exc}", retryable=True) from exc
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise TikwmError("TikWM returned unreadable JSON.", retryable=True) from exc
        return parsed if isinstance(parsed, dict) else {}

    def _default_fetch_to_file(
        self,
        url: str,
        dest_path: str,
        max_bytes: int,
        on_progress: Callable[[int | None], None] | None,
    ) -> int:
        ok, reason = validate_play_url(url, self._url_validator)
        if not ok:
            raise TikwmError(
                f"Refusing to download TikWM video URL: {reason}", retryable=False
            )
        request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        handler = _ValidatingRedirectHandler(self._url_validator)
        opener = (
            self._opener_factory(handler)
            if self._opener_factory is not None
            else urllib.request.build_opener(handler)
        )
        total_written = 0
        try:
            with opener.open(request, timeout=self.timeout_sec) as response, open(
                dest_path, "wb"
            ) as handle:
                final_url = response.geturl() if hasattr(response, "geturl") else ""
                if final_url and final_url != url:
                    final_ok, final_reason = validate_play_url(
                        final_url, self._url_validator
                    )
                    if not final_ok:
                        raise TikwmError(
                            "Refusing TikWM download after redirect to a URL that "
                            f"failed safety checks: {final_reason}",
                            retryable=False,
                        )
                content_length = response.headers.get("Content-Length")
                expected = int(content_length) if content_length else 0
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    total_written += len(chunk)
                    if total_written > max_bytes:
                        raise TikwmError(
                            "TikTok video is larger than the maximum allowed size.",
                            retryable=False,
                        )
                    handle.write(chunk)
                    if on_progress is not None and expected > 0:
                        on_progress(min(100, int(total_written * 100 / expected)))
        except TikwmError:
            _remove_quietly(dest_path)
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            _remove_quietly(dest_path)
            raise TikwmError(f"TikTok download failed: {exc}", retryable=True) from exc
        except BaseException:
            _remove_quietly(dest_path)
            raise
        return total_written

    def fetch_video(self, page_url: str) -> TikwmVideo:
        self._throttle()
        api_url = f"{self.base_url}/api/?hd=1&url={urllib.parse.quote(page_url, safe='')}"
        payload = self._fetch_json(api_url)
        code = payload.get("code")
        data = payload.get("data")
        if code != 0 or not isinstance(data, dict):
            detail = payload.get("msg") or payload.get("message") or "unknown error"
            raise TikwmError(f"TikWM could not resolve that TikTok link: {detail}", retryable=True)
        if data.get("images"):
            raise PhotoPostError(
                "That TikTok post is a photo post, not a video. "
                "Send a TikTok video link and I will post it."
            )
        play = data.get("hdplay") or data.get("play")
        if not play or not isinstance(play, str):
            raise TikwmError("TikWM returned no playable video URL for that link.", retryable=True)
        play_url = urllib.parse.urljoin(f"{self.base_url}/", play)
        url_ok, url_reason = validate_play_url(play_url, self._url_validator)
        if not url_ok:
            raise TikwmError(
                "TikWM returned a video URL that failed safety checks "
                f"({url_reason}); refusing to download it.",
                retryable=False,
            )
        duration = data.get("duration")
        return TikwmVideo(
            play_url=play_url,
            title=str(data.get("title") or "")[:300],
            duration_sec=float(duration) if isinstance(duration, (int, float)) else 0.0,
        )

    def download_to_file(
        self,
        play_url: str,
        dest_path: str,
        max_bytes: int,
        on_progress: Callable[[int | None], None] | None = None,
    ) -> int:
        return self._fetch_to_file(play_url, dest_path, max_bytes, on_progress)
