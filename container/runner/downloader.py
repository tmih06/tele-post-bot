"""yt-dlp download + ffprobe/ffmpeg normalization.

User input is only ever passed as a single argv element via subprocess
without a shell. Output goes to a fixed filename inside the job directory,
never to a user-controlled path.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass
from typing import Callable

from .config import RunnerConfig
from .tikwm import PhotoPostError, TikwmClient, TikwmError
from .urlvalidate import validate_and_resolve

# Format choice: selector takes the best video+audio pair (or the best
# single file), and the sort prefers h264 video first, then resolution
# closest to the cap, stereo, then AAC audio. Sorting (not filtering) by
# codec matters: YouTube reports its h264 streams as avc1, so the old
# selector filtering on vcodec^=h264 missed them entirely and fell through
# to /best (format 18, 360p). Highest quality means long videos can exceed
# MAX_FILE_BYTES, so _attempt_yt_dlp steps the resolution cap down
# (1080 -> 720 -> ... -> 240) on a size failure instead of failing the job. The
# same selector+sort applies to the probe, so probing prices the format
# that would actually download.
FORMAT_SELECTOR = "bv*+ba/b"
_RES_CAPS = (1080, 720, 480, 360, 240)


def _format_sort(res_cap: int) -> str:
    return f"vcodec:h264,res:{res_cap},channels:2,acodec:aac"


_SIZE_MARKERS = ("max-filesize", "file is larger than")


def _is_size_error(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _SIZE_MARKERS)

_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)% of")

_NON_RETRYABLE_MARKERS = (
    "unsupported url",
    "private video",
    "video unavailable",
    "has been deleted",
    "deleted video",
    "age-restricted",
    "login required",
    "sign in to confirm",
    "copyright",
    "file is larger than",
    "max-filesize",
    "this live stream",
    "premieres in",
    "private or local",
    "not available in your country",
    "geo-restricted",
    "members-only",
    "join this channel",
)


class DownloadError(Exception):
    def __init__(self, stage: str, message: str, retryable: bool = True):
        super().__init__(message)
        self.stage = stage
        self.message = message
        self.retryable = retryable


@dataclass
class DownloadResult:
    file_path: str
    title: str
    duration_sec: float
    width: int
    height: int
    size_bytes: int
    sha256: str


ProgressCallback = Callable[[int | None], None]


def _is_retryable(tail: str) -> bool:
    lowered = tail.lower()
    return not any(marker in lowered for marker in _NON_RETRYABLE_MARKERS)


_KNOWN_PLATFORM_HOSTS = {
    "tiktok.com": "tiktok",
    "vm.tiktok.com": "tiktok",
    "youtube.com": "youtube",
    "m.youtube.com": "youtube",
    "youtu.be": "youtube",
    "instagram.com": "instagram",
    "facebook.com": "facebook",
    "m.facebook.com": "facebook",
    "fb.watch": "facebook",
}


def detect_platform(url: str) -> str | None:
    """Best-effort platform key for per-platform egress overrides."""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except ValueError:
        return None
    if host in _KNOWN_PLATFORM_HOSTS:
        return _KNOWN_PLATFORM_HOSTS[host]
    labels = [label for label in host.split(".") if label]
    while labels and labels[0] in ("www", "m", "music", "web"):
        labels.pop(0)
    if len(labels) >= 2:
        return labels[-2]
    return labels[0] if labels else None


_BOT_BLOCK_MARKERS = (
    "sign in to confirm",
    "not a bot",
    "login required",
    "unexpected response from webpage",
    "confirm you are not a bot",
    "requires authentication",
    "age-restricted",
)

# YouTube's bot wall ("Sign in to confirm you're not a bot") is intermittent
# per WARP session: a fresh WARP session and/or the web_embedded/mweb player
# clients often pass right away, so that one case gets an in-process retry
# (see Downloader._youtube_bot_block_retry) and, if still blocked, a
# retryable failure so the queue tries again on a later attempt. A bare
# HTTP 403 from YouTube is treated the same way (the previous android_vr
# client answers simulate OK but 403s the actual download, hence the
# web_embedded/mweb pair). Deliberately NOT
# matched: age gates ("confirm your age", age-restricted) and private or
# loginwall videos — including when they surface as a 403 — which no retry
# fixes and which must keep failing fast via _NON_RETRYABLE_MARKERS, hence
# the permanent-marker exclusion in _is_youtube_bot_block.
_YOUTUBE_BOT_BLOCK_MARKERS = ("not a bot",)
_YOUTUBE_FORBIDDEN_MARKERS = ("http error 403", "403: forbidden", "error 403")
_YOUTUBE_PERMANENT_MARKERS = (
    "this video is private",
    "private video",
    "video unavailable",
    "has been deleted",
    "deleted video",
    "age-restricted",
    "confirm your age",
    "login required",
    "members-only",
    "join this channel",
    "copyright",
    "premieres in",
    "not available in your country",
    "geo-restricted",
)
_YOUTUBE_RETRY_PLAYER_CLIENT = "web_embedded,mweb"
_YOUTUBE_BOT_BLOCK_RETRY_DELAY_SEC = 30


def _is_youtube_bot_block(text: str) -> bool:
    lowered = text.lower()
    if any(marker in lowered for marker in _YOUTUBE_BOT_BLOCK_MARKERS):
        return True
    if any(marker in lowered for marker in _YOUTUBE_PERMANENT_MARKERS):
        return False
    return any(marker in lowered for marker in _YOUTUBE_FORBIDDEN_MARKERS)


def platform_block_hint(url: str, text: str) -> str:
    """User-facing guidance when a site blocks automated downloads.

    configurables are per-platform: PROXY_URL_<PLATFORM> (http/socks5) used
    by yt-dlp only, and/or COOKIES_FILE_<PLATFORM>. The Worker relays this
    text in the bot's failure reply.
    """
    lowered = text.lower()
    if not any(marker in lowered for marker in _BOT_BLOCK_MARKERS):
        return ""
    platform = detect_platform(url) or "video site"
    env_key = platform.upper()
    return (
        f" {platform} is blocking automated downloads from this runner. "
        f"Fix on the runner: set PROXY_URL_{env_key} (http/socks5, yt-dlp only) "
        f"and/or COOKIES_FILE_{env_key} (Netscape cookies), then resend the link."
    )


def _tail_text(lines: deque) -> str:
    return "\n".join(lines)[-2000:]


def _default_warp_cli(argv: list[str]) -> bool:
    """Run one warp-cli command best-effort; True only on a clean exit.

    The Python runner runs as the unprivileged `runner` user while
    entrypoint.sh starts warp-svc/dbus as root, so warp-cli may be denied
    for this user (and HOME may still point at /root through the inherited
    environment, hence the ~runner home). Any failure — missing binary,
    timeout, non-zero exit — returns False and callers simply skip the
    WARP reconnect; the download itself must never fail because of it.
    """
    try:
        completed = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            env={
                **os.environ,
                "HOME": os.path.expanduser("~runner"),
                "PYTHONWARNINGS": "ignore",
            },
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def _terminate(process: subprocess.Popen) -> None:
    try:
        if process.poll() is None:
            process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=5)
    except Exception:
        try:
            process.kill()
        except OSError:
            pass
    # Deliberately do not close process.stdout here: the daemon reader
    # thread owns the pipe, and closing it from this thread can block
    # behind the reader when a grandchild inherited stdout and holds the
    # pipe open. The reader ends when the pipe closes or the process
    # (and this daemon) exits.


def _run_capture(
    argv: list[str],
    config: RunnerConfig,
    timeout_sec: int,
    on_output: Callable[[str], None] | None = None,
) -> tuple[int, deque]:
    """Run argv without a shell; stream merged output line by line.

    A reader thread feeds lines through a queue so the deadline is enforced
    even when the child produces no output at all (a blocking readline loop
    would wait forever). Any exception escaping this function, including a
    LeaseLost raised by on_output, kills the child first: an orphaned
    yt-dlp/ffmpeg must never outlive the runner's lease.
    """
    tail: deque = deque(maxlen=50)
    try:
        process = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env={**os.environ, "PYTHONWARNINGS": "ignore"},
        )
    except OSError as exc:
        raise DownloadError("download", f"Could not start {_binary_name(argv)}: {exc}", retryable=False) from exc
    deadline = time.monotonic() + timeout_sec
    assert process.stdout is not None
    lines: queue.Queue = queue.Queue()

    def _reader() -> None:
        try:
            for line in process.stdout:  # type: ignore[union-attr]
                lines.put(line)
        except Exception:
            pass
        finally:
            lines.put(None)

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DownloadError(
                    "download",
                    f"Download timed out after {timeout_sec} seconds.",
                    retryable=True,
                )
            try:
                item = lines.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                continue
            if item is None:
                break
            tail.append(item.rstrip())
            if on_output is not None:
                on_output(item)
        try:
            process.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise DownloadError(
                "download",
                f"Download timed out after {timeout_sec} seconds.",
                retryable=True,
            ) from None
    except BaseException:
        _terminate(process)
        raise
    return process.returncode, tail


def _binary_name(argv: list[str]) -> str:
    return os.path.basename(argv[0]) if argv else "process"


class Downloader:
    def __init__(self, config: RunnerConfig, tikwm_client=None, warp_cli_runner=None, sleep=None):
        self.config = config
        self._tikwm_client = tikwm_client
        self._warp_cli_runner = warp_cli_runner or _default_warp_cli
        self._sleep = sleep or time.sleep

    @property
    def tikwm(self) -> TikwmClient:
        if self._tikwm_client is None:
            self._tikwm_client = TikwmClient()
        return self._tikwm_client

    def _egress_for(self, url: str, force_proxy: str | None = None) -> tuple[str, str]:
        """(proxy, cookies_file) for yt-dlp only.

        Priority: an explicitly forced proxy (the WARP retry) wins; then a
        per-platform PROXY_URL_<PLATFORM>; then, for YouTube, the in-container
        WARP proxy when enabled; then the generic PROXY_URL. Worker, R2, and
        TryPost traffic never uses these settings.
        """
        platform = detect_platform(url)
        cookies_file = self.config.cookies_file
        if platform is not None:
            cookies_file = self.config.cookies_by_platform.get(platform, cookies_file)
        if force_proxy is not None:
            return force_proxy, cookies_file
        if platform is not None and platform in self.config.proxy_by_platform:
            return self.config.proxy_by_platform[platform], cookies_file
        if platform == "youtube" and self.config.warp_enabled:
            return self.config.warp_proxy_url, cookies_file
        return self.config.proxy_url, cookies_file

    def _base_argv(
        self,
        url: str,
        force_proxy: str | None = None,
        player_client: str | None = None,
        res_cap: int = 1080,
    ) -> list[str]:
        argv = [
            "yt-dlp",
            "--no-playlist",
            "--socket-timeout",
            "30",
            "--retries",
            "3",
            "--fragment-retries",
            "3",
            "--format",
            FORMAT_SELECTOR,
            "--format-sort",
            _format_sort(res_cap),
        ]
        if player_client:
            argv += ["--extractor-args", f"youtube:player_client={player_client}"]
        proxy, cookies_file = self._egress_for(url, force_proxy)
        if cookies_file and os.path.isfile(cookies_file):
            argv += ["--cookies", cookies_file]
        if proxy:
            argv += ["--proxy", proxy]
        argv.append(url)
        return argv

    def probe_info(
        self,
        url: str,
        force_proxy: str | None = None,
        player_client: str | None = None,
        res_cap: int = 1080,
    ) -> dict:
        argv = self._base_argv(url, force_proxy, player_client=player_client, res_cap=res_cap)
        argv = argv[:-1] + ["-J", "--skip-download", url]
        try:
            completed = subprocess.run(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=min(300, self.config.download_timeout_sec),
                env={**os.environ, "PYTHONWARNINGS": "ignore"},
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DownloadError("download", f"Could not probe that link: {exc}", retryable=True) from exc
        if completed.returncode != 0:
            text = self.config.redact((completed.stderr or completed.stdout or "").strip())
            last = text.splitlines()[-1] if text else "unknown error"
            raise DownloadError(
                "download",
                f"yt-dlp could not read that link: {last}{platform_block_hint(url, text)}",
                retryable=_is_retryable(text),
            )
        try:
            parsed = json.loads(completed.stdout)
        except ValueError as exc:
            raise DownloadError("download", "yt-dlp returned unreadable info.", retryable=False) from exc
        return parsed if isinstance(parsed, dict) else {}

    def download(
        self,
        url: str,
        dest_dir: str,
        on_progress: ProgressCallback | None = None,
    ) -> DownloadResult:
        config = self.config
        ok, reason = validate_and_resolve(url)
        if not ok:
            raise DownloadError("download", reason, retryable=False)
        os.makedirs(dest_dir, exist_ok=True)

        tikwm_note = ""
        if detect_platform(url) == "tiktok":
            try:
                return self._download_via_tikwm(url, dest_dir, on_progress)
            except PhotoPostError as exc:
                raise DownloadError("download", exc.message, retryable=False) from exc
            except TikwmError as exc:
                if not exc.retryable:
                    raise DownloadError("download", exc.message, retryable=False) from exc
                tikwm_note = f" (TikWM also failed: {exc.message})"

        try:
            return self._attempt_yt_dlp(url, dest_dir, on_progress, force_proxy=None)
        except DownloadError as exc:
            # YouTube bot walls are intermittent per WARP session: retry
            # once in-process (fresh WARP session where WARP is the egress,
            # plus the web_embedded,mweb player client) before giving up, and if
            # still blocked report a retryable failure so the queue tries
            # again on a later attempt instead of dying permanently here.
            if detect_platform(url) == "youtube" and _is_youtube_bot_block(exc.message):
                return self._youtube_bot_block_retry(url, dest_dir, on_progress, exc)
            already_warp = self._egress_for(url)[0] == self.config.warp_proxy_url
            blocked = platform_block_hint(url, exc.message) != ""
            if self.config.warp_enabled and not already_warp and blocked:
                try:
                    return self._attempt_yt_dlp(
                        url,
                        dest_dir,
                        on_progress,
                        force_proxy=self.config.warp_proxy_url,
                    )
                except DownloadError as warp_exc:
                    raise DownloadError(
                        warp_exc.stage,
                        warp_exc.message + tikwm_note,
                        retryable=warp_exc.retryable,
                    ) from warp_exc
            if tikwm_note:
                raise DownloadError(
                    exc.stage, exc.message + tikwm_note, retryable=exc.retryable
                ) from exc
            raise

    def _youtube_bot_block_retry(
        self,
        url: str,
        dest_dir: str,
        on_progress: ProgressCallback | None,
        first_error: DownloadError,
    ) -> DownloadResult:
        """One in-process retry after a YouTube bot-wall block.

        Reconnects WARP when WARP is the current egress (best effort: the
        unprivileged runner user may not be allowed, in which case this is
        skipped), then retries the whole attempt with the web_embedded,mweb
        player client. Still blocked afterwards means the wall may be a
        per-session coin flip, so pause briefly and fail retryable: the
        job queue reclaims it on a later attempt (bounded by MAX_ATTEMPTS
        in the Worker). Any other failure from the retry attempt (private,
        age-restricted, network, ...) propagates with its own retryable
        flag unchanged.
        """
        if self._egress_for(url)[0] == self.config.warp_proxy_url:
            self._reconnect_warp()
        try:
            return self._attempt_yt_dlp(
                url,
                dest_dir,
                on_progress,
                force_proxy=None,
                player_client=_YOUTUBE_RETRY_PLAYER_CLIENT,
            )
        except DownloadError as retry_error:
            if not _is_youtube_bot_block(retry_error.message):
                raise
            self._sleep(_YOUTUBE_BOT_BLOCK_RETRY_DELAY_SEC)
            raise DownloadError(
                "download",
                (
                    f"{retry_error.message} Still blocked after retrying with "
                    "a fresh WARP session and the web_embedded,mweb player client; "
                    "this job will be retried automatically."
                ),
                retryable=True,
            ) from retry_error

    def _reconnect_warp(self) -> bool:
        """Disconnect/reconnect WARP so yt-dlp egresses on a fresh session.

        Best effort only: warp-cli as the unprivileged runner user may be
        denied by warp-svc/dbus, and a failed reconnect must never fail the
        download — the web_embedded,mweb retry runs regardless.
        """
        connected = False
        for command in ("disconnect", "connect"):
            try:
                ok = bool(self._warp_cli_runner(["warp-cli", "--accept-tos", command]))
            except Exception:
                ok = False
            if command == "connect":
                connected = ok
        return connected

    def _download_via_tikwm(
        self,
        url: str,
        dest_dir: str,
        on_progress: ProgressCallback | None,
    ) -> DownloadResult:
        config = self.config
        video = self.tikwm.fetch_video(url)
        if video.duration_sec and video.duration_sec > config.max_duration_sec:
            raise DownloadError(
                "download",
                f"Video is {int(video.duration_sec)}s long; the limit is {config.max_duration_sec}s.",
                retryable=False,
            )
        part_path = os.path.join(dest_dir, "video.mp4.part")
        final_path = os.path.join(dest_dir, "video.mp4")
        try:
            self.tikwm.download_to_file(
                video.play_url, part_path, config.max_file_bytes, on_progress
            )
        except BaseException:
            _safe_remove(part_path)
            raise
        os.replace(part_path, final_path)
        return self._finalize(
            final_path, video.title or "Untitled video", video.duration_sec or None
        )

    def _attempt_yt_dlp(
        self,
        url: str,
        dest_dir: str,
        on_progress: ProgressCallback | None,
        force_proxy: str | None,
        player_client: str | None = None,
    ) -> DownloadResult:
        config = self.config
        # Highest quality first; a size failure (yt-dlp --max-filesize or
        # the post-download check in _finalize) steps the resolution cap
        # down instead of failing the job. Every other error propagates
        # immediately with its own retryable flag.
        for res_cap in _RES_CAPS:
            try:
                return self._attempt_yt_dlp_at_cap(
                    url, dest_dir, on_progress, force_proxy, player_client, res_cap
                )
            except DownloadError as exc:
                if not _is_size_error(exc.message):
                    raise
                if res_cap == _RES_CAPS[-1]:
                    raise DownloadError(
                        "download",
                        f"Video is larger than the maximum allowed size "
                        f"({config.max_file_bytes // (1024 * 1024)} MiB) even at "
                        f"{_RES_CAPS[-1]}p; try a shorter clip.",
                        retryable=False,
                    ) from exc
                _clear_partial_downloads(dest_dir)

    def _attempt_yt_dlp_at_cap(
        self,
        url: str,
        dest_dir: str,
        on_progress: ProgressCallback | None,
        force_proxy: str | None,
        player_client: str | None,
        res_cap: int,
    ) -> DownloadResult:
        config = self.config
        info = self.probe_info(
            url, force_proxy=force_proxy, player_client=player_client, res_cap=res_cap
        )
        title = str(info.get("title") or "Untitled video")[:300]
        duration = info.get("duration")
        if info.get("is_live"):
            raise DownloadError("download", "Live streams are not supported.", retryable=False)
        if isinstance(duration, (int, float)) and duration > config.max_duration_sec:
            raise DownloadError(
                "download",
                f"Video is {int(duration)}s long; the limit is {config.max_duration_sec}s.",
                retryable=False,
            )

        argv = [
            "yt-dlp",
            "--no-playlist",
            "--socket-timeout",
            "30",
            "--retries",
            "3",
            "--fragment-retries",
            "3",
            "--newline",
            "--no-mtime",
            "--format",
            FORMAT_SELECTOR,
            "--format-sort",
            _format_sort(res_cap),
            "--merge-output-format",
            "mp4",
            "--max-filesize",
            str(config.max_file_bytes),
            "-o",
            os.path.join(dest_dir, "video.%(ext)s"),
        ]
        proxy, cookies_file = self._egress_for(url, force_proxy)
        if player_client:
            argv += ["--extractor-args", f"youtube:player_client={player_client}"]
        if cookies_file and os.path.isfile(cookies_file):
            argv += ["--cookies", cookies_file]
        if proxy:
            argv += ["--proxy", proxy]
        argv.append(url)

        saw_size_abort = False

        def _on_output(line: str) -> None:
            nonlocal saw_size_abort
            # yt-dlp's HTTP downloader prints "File is larger than
            # max-filesize ... Aborting." and returns False for that one
            # format only: the other requested format still downloads,
            # merging is skipped, and yt-dlp exits 0. Progress lines from
            # the surviving format can evict that line from the tail, so
            # the abort is also flagged here while streaming.
            if _is_size_error(line):
                saw_size_abort = True
            if on_progress is None:
                return
            match = _PERCENT_RE.search(line)
            if match:
                try:
                    on_progress(int(float(match.group(1))))
                except ValueError:
                    pass

        returncode, tail = _run_capture(argv, config, config.download_timeout_sec, _on_output)
        output_text = config.redact(_tail_text(tail))
        if saw_size_abort or _is_size_error(output_text):
            raise DownloadError(
                "download",
                "File is larger than max-filesize; that stream was skipped.",
                retryable=False,
            )
        if returncode != 0:
            text = output_text
            last = text.splitlines()[-1] if text else "unknown error"
            raise DownloadError(
                "download",
                f"yt-dlp failed: {last}{platform_block_hint(url, text)}",
                retryable=_is_retryable(text),
            )

        file_path = self._find_downloaded_file(dest_dir)
        if file_path is None:
            raise DownloadError("download", "yt-dlp finished but no file was produced.", retryable=False)
        return self._finalize(file_path, title, duration)

    def _finalize(
        self, file_path: str, title: str, duration_hint: float | int | None
    ) -> DownloadResult:
        """Verify the downloaded bytes really are a video, then normalize.

        A file with no video stream (an image, an error page saved as .mp4,
        a truncated body) is rejected before anything is uploaded.
        """
        config = self.config
        probe = self._ffprobe(file_path)
        if not probe.get("vcodec"):
            _safe_remove(file_path)
            raise DownloadError(
                "download",
                "Downloaded file is not a readable video.",
                retryable=False,
            )
        duration_sec = float(probe.get("duration") or duration_hint or 0)
        if duration_sec > config.max_duration_sec:
            _safe_remove(file_path)
            raise DownloadError(
                "download",
                f"Video is {int(duration_sec)}s long; the limit is {config.max_duration_sec}s.",
                retryable=False,
            )
        file_path = self._normalize_to_h264_aac_mp4(file_path, probe)
        size = os.path.getsize(file_path)
        if size > config.max_file_bytes:
            _safe_remove(file_path)
            raise DownloadError(
                "download",
                "File is larger than the maximum allowed size.",
                retryable=False,
            )
        final_probe = self._ffprobe(file_path)
        if not final_probe.get("vcodec"):
            _safe_remove(file_path)
            raise DownloadError(
                "download",
                "Downloaded file is not a readable video.",
                retryable=False,
            )
        return DownloadResult(
            file_path=file_path,
            title=title,
            duration_sec=duration_sec,
            width=int(final_probe.get("width") or 0),
            height=int(final_probe.get("height") or 0),
            size_bytes=size,
            sha256=_sha256_of(file_path),
        )

    def _find_downloaded_file(self, dest_dir: str) -> str | None:
        candidates: list[str] = []
        for name in os.listdir(dest_dir):
            path = os.path.join(dest_dir, name)
            if name.startswith("video.") and os.path.isfile(path):
                if not name.endswith((".part", ".ytdl", ".temp")):
                    candidates.append(path)
        if not candidates:
            return None
        candidates.sort(key=lambda p: (not p.endswith(".mp4"), p))
        return candidates[0]

    def _ffprobe(self, file_path: str) -> dict:
        argv = [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height",
            "-show_entries",
            "format=duration,format_name",
            "-of",
            "json",
            file_path,
        ]
        # Audio codec needs a second look: probe audio streams too.
        argv_audio = [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "csv=p=0",
            file_path,
        ]
        try:
            video = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
            audio = subprocess.run(argv_audio, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DownloadError("download", f"ffprobe failed: {exc}", retryable=True) from exc
        if video.returncode != 0:
            raise DownloadError("download", "ffprobe could not read the downloaded file.", retryable=False)
        try:
            parsed = json.loads(video.stdout or "{}")
        except ValueError:
            parsed = {}
        streams = parsed.get("streams") or []
        first = streams[0] if streams else {}
        fmt = parsed.get("format") or {}
        return {
            "vcodec": str(first.get("codec_name") or ""),
            "width": first.get("width") or 0,
            "height": first.get("height") or 0,
            "duration": fmt.get("duration"),
            "format_name": str(fmt.get("format_name") or ""),
            "acodec": (audio.stdout or "").strip().splitlines()[0] if (audio.stdout or "").strip() else "",
        }

    def _normalize_to_h264_aac_mp4(self, file_path: str, probe: dict) -> str:
        is_mp4_container = "mp4" in probe["format_name"] or "mov" in probe["format_name"]
        needs_transcode = probe["vcodec"] != "h264" or (
            probe["acodec"] not in ("", "aac")
        )
        if is_mp4_container and not needs_transcode:
            return file_path
        tmp_path = file_path + ".normalized.mp4"
        if needs_transcode:
            argv = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                file_path,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+faststart",
                tmp_path,
            ]
        else:
            argv = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                file_path,
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                tmp_path,
            ]
        try:
            returncode, tail = _run_capture(argv, self.config, self.config.download_timeout_sec)
        except DownloadError as exc:
            _safe_remove(tmp_path)
            raise DownloadError("download", exc.message, retryable=exc.retryable) from exc
        except BaseException:
            _safe_remove(tmp_path)
            raise
        if returncode != 0:
            _safe_remove(tmp_path)
            raise DownloadError(
                "download",
                f"ffmpeg conversion failed: {_tail_text(tail).splitlines()[-1] if tail else 'unknown error'}",
                retryable=True,
            )
        os.replace(tmp_path, file_path)
        return file_path


def _clear_partial_downloads(dest_dir: str) -> None:
    """Remove a failed attempt's video.* artifacts before a quality step-down.

    yt-dlp resumes fragments from .part/.ytdl state keyed by the output
    name, so leftovers from the too-large attempt must not leak into the
    next (lower-resolution) attempt writing the same output template.
    """
    try:
        names = os.listdir(dest_dir)
    except OSError:
        return
    for name in names:
        if name.startswith("video."):
            _safe_remove(os.path.join(dest_dir, name))


def _safe_remove(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass
    # Also remove yt-dlp part files next to it.
    for sibling in (path + ".part",):
        try:
            os.unlink(sibling)
        except OSError:
            pass


def _sha256_of(file_path: str) -> str:
    digest = hashlib.sha256()
    with open(file_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def existing_file_matches(
    file_path: str, expected_size: int, expected_sha256: str = ""
) -> bool:
    """Reuse check for a recorded download: size, and sha256 when recorded.

    The hash is verified whenever a real (64-hex) digest was stored, so a
    same-size but different file (partial overwrite, stale artifact) is
    never reused. Legacy/short digests fall back to the size check.
    """
    if not file_path or expected_size <= 0:
        return False
    try:
        if not os.path.isfile(file_path) or os.path.getsize(file_path) != expected_size:
            return False
    except OSError:
        return False
    digest = (expected_sha256 or "").strip().lower()
    if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
        try:
            return _sha256_of(file_path) == digest
        except OSError:
            return False
    return True


# shutil is used by operators/tests probing the environment; keep the import
# honest by exposing the binary check the health path relies on.
def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
