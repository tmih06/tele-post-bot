import os
import tempfile
import unittest

from runner.config import RunnerConfig
from runner.downloader import DownloadError, DownloadResult, Downloader
from runner.tikwm import PhotoPostError, TikwmClient, TikwmError


def make_config(**overrides):
    params = {
        "worker_base_url": "https://worker.example",
        "runner_secret": "runner-secret",
    }
    params.update(overrides)
    return RunnerConfig(**params)


class TikwmClientTests(unittest.TestCase):
    def test_hdplay_preferred_and_relative_url_joined(self):
        def fetch_json(url):
            self.assertIn("hd=1", url)
            self.assertIn("url=https%3A%2F%2Fwww.tiktok.com", url)
            return {
                "code": 0,
                "data": {
                    "hdplay": "/video-files/hd.mp4",
                    "play": "https://cdn.example/sd.mp4",
                    "title": "A clip",
                    "duration": 42,
                },
            }

        client = TikwmClient(
            fetch_json=fetch_json, sleep=lambda s: None, url_validator=lambda url: (True, "")
        )
        video = client.fetch_video("https://www.tiktok.com/@x/video/123")
        self.assertEqual(video.play_url, "https://www.tikwm.com/video-files/hd.mp4")
        self.assertEqual(video.title, "A clip")
        self.assertEqual(video.duration_sec, 42.0)

    def test_play_fallback_when_no_hdplay(self):
        client = TikwmClient(
            fetch_json=lambda url: {"code": 0, "data": {"play": "https://cdn.example/sd.mp4"}},
            sleep=lambda s: None,
            url_validator=lambda url: (True, ""),
        )
        video = client.fetch_video("https://www.tiktok.com/@x/video/123")
        self.assertEqual(video.play_url, "https://cdn.example/sd.mp4")

    def test_photo_post_is_a_clear_terminal_error(self):
        client = TikwmClient(
            fetch_json=lambda url: {"code": 0, "data": {"images": ["https://img/1.jpg"]}},
            sleep=lambda s: None,
        )
        with self.assertRaises(PhotoPostError) as caught:
            client.fetch_video("https://www.tiktok.com/@x/photo/123")
        self.assertIn("photo post", caught.exception.message)
        self.assertFalse(caught.exception.retryable)

    def test_calls_are_throttled_to_about_one_per_second(self):
        clock = {"now": 100.0}
        sleeps = []

        def fake_clock():
            return clock["now"]

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock["now"] += seconds

        client = TikwmClient(
            fetch_json=lambda url: {"code": 0, "data": {"play": "https://cdn.example/v.mp4"}},
            sleep=fake_sleep,
            clock=fake_clock,
            url_validator=lambda url: (True, ""),
        )
        client.fetch_video("https://www.tiktok.com/@x/video/1")
        client.fetch_video("https://www.tiktok.com/@x/video/2")
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 1.0)


class FakeTikwm:
    def __init__(self, payload=b"tikwm-video-bytes", error=None):
        self.payload = payload
        self.error = error
        self.calls = 0

    def fetch_video(self, url):
        self.calls += 1
        if self.error is not None:
            raise self.error
        from runner.tikwm import TikwmVideo

        return TikwmVideo(play_url="https://cdn.example/v.mp4", title="Tikwm Clip", duration_sec=9.0)

    def download_to_file(self, play_url, dest_path, max_bytes, on_progress=None):
        with open(dest_path, "wb") as handle:
            handle.write(self.payload)
        return len(self.payload)


class TikTokPathTests(unittest.TestCase):
    def test_tiktok_uses_tikwm_first_and_never_calls_yt_dlp(self):
        config = make_config()
        downloader = Downloader(config, tikwm_client=FakeTikwm())

        def forbidden(*args, **kwargs):
            raise AssertionError("yt-dlp must not run when TikWM succeeds")

        downloader.probe_info = forbidden
        with tempfile.TemporaryDirectory() as tmp:
            # _finalize probes with ffprobe; stub it to a valid video probe so
            # this test stays about routing, not codecs. Separate tests cover
            # the real ffprobe path in the built image.
            downloader._ffprobe = lambda path: {
                "vcodec": "h264",
                "acodec": "aac",
                "width": 720,
                "height": 1280,
                "duration": "9.0",
                "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
            }
            downloader._normalize_to_h264_aac_mp4 = lambda path, probe: path
            result = downloader.download("https://www.tiktok.com/@x/video/123", tmp)
            self.assertEqual(result.title, "Tikwm Clip")
            self.assertEqual(result.size_bytes, len(b"tikwm-video-bytes"))

    def test_tiktok_photo_post_gets_clear_error_without_yt_dlp(self):
        config = make_config()
        downloader = Downloader(
            config, tikwm_client=FakeTikwm(error=PhotoPostError("That TikTok post is a photo post, not a video."))
        )

        def forbidden(*args, **kwargs):
            raise AssertionError("yt-dlp must not run for photo posts")

        downloader.probe_info = forbidden
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(DownloadError) as caught:
                downloader.download("https://www.tiktok.com/@x/photo/123", tmp)
            self.assertIn("photo post", caught.exception.message)
            self.assertFalse(caught.exception.retryable)


class WarpRetryTests(unittest.TestCase):
    def test_youtube_defaults_to_warp_when_enabled(self):
        downloader = Downloader(make_config(warp_enabled=True))
        proxy, _cookies = downloader._egress_for("https://www.youtube.com/watch?v=x")
        self.assertEqual(proxy, "socks5h://127.0.0.1:40000")

    def test_explicit_youtube_proxy_beats_warp(self):
        downloader = Downloader(
            make_config(warp_enabled=True, proxy_by_platform={"youtube": "http://my-proxy:8080"})
        )
        proxy, _cookies = downloader._egress_for("https://www.youtube.com/watch?v=x")
        self.assertEqual(proxy, "http://my-proxy:8080")

    def test_blocked_direct_download_retries_once_through_warp(self):
        config = make_config(warp_enabled=True)
        downloader = Downloader(config, tikwm_client=FakeTikwm())
        calls = []

        def fake_attempt(url, dest_dir, on_progress, force_proxy):
            calls.append(force_proxy)
            if force_proxy is None:
                raise DownloadError(
                    "download",
                    "yt-dlp failed: Sign in to confirm you're not a bot. "
                    "youtube is blocking automated downloads from this runner. "
                    "Fix on the runner: set PROXY_URL_YOUTUBE (http/socks5, yt-dlp only) "
                    "and/or COOKIES_FILE_YOUTUBE (Netscape cookies), then resend the link.",
                    retryable=False,
                )
            return DownloadResult(
                file_path=os.path.join(dest_dir, "video.mp4"),
                title="Warped",
                duration_sec=5.0,
                width=1280,
                height=720,
                size_bytes=10,
                sha256="x",
            )

        downloader._attempt_yt_dlp = fake_attempt
        with tempfile.TemporaryDirectory() as tmp:
            result = downloader.download("https://www.instagram.com/reel/abc/", tmp)
            self.assertEqual(result.title, "Warped")
            self.assertEqual(calls, [None, "socks5h://127.0.0.1:40000"])

    def test_no_warp_retry_when_error_is_not_a_block(self):
        config = make_config(warp_enabled=True)
        downloader = Downloader(config)
        calls = []

        def fake_attempt(url, dest_dir, on_progress, force_proxy):
            calls.append(force_proxy)
            raise DownloadError("download", "yt-dlp failed: Video unavailable", retryable=False)

        downloader._attempt_yt_dlp = fake_attempt
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(DownloadError):
                downloader.download("https://www.instagram.com/reel/abc/", tmp)
            self.assertEqual(calls, [None])


_BOT_BLOCK_MESSAGE = (
    "yt-dlp could not read that link: ERROR: [youtube] abc: "
    "Sign in to confirm you're not a bot. Use --cookies to authenticate. "
    "youtube is blocking automated downloads from this runner. "
    "Fix on the runner: set PROXY_URL_YOUTUBE (http/socks5, yt-dlp only) "
    "and/or COOKIES_FILE_YOUTUBE (Netscape cookies), then resend the link."
)


class YouTubeBotBlockRetryTests(unittest.TestCase):
    def make_downloader(self, warp_enabled=True, warp_cli_runner=None):
        self.warp_calls = []
        self.sleeps = []

        def recording_warp_cli(argv):
            self.warp_calls.append(list(argv))
            if warp_cli_runner is not None:
                return warp_cli_runner(argv)
            return True

        config = make_config(warp_enabled=warp_enabled)
        return Downloader(
            config,
            warp_cli_runner=recording_warp_cli,
            sleep=lambda seconds: self.sleeps.append(seconds),
        )

    def fake_attempts(self, downloader, outcomes):
        """outcomes: list of DownloadError to raise, or None for success."""
        self.attempt_calls = []

        def fake_attempt(url, dest_dir, on_progress, force_proxy=None, player_client=None):
            self.attempt_calls.append(player_client)
            outcome = outcomes[len(self.attempt_calls) - 1]
            if outcome is not None:
                raise outcome
            return DownloadResult(
                file_path=os.path.join(dest_dir, "video.mp4"),
                title="Recovered",
                duration_sec=5.0,
                width=1280,
                height=720,
                size_bytes=10,
                sha256="x",
            )

        downloader._attempt_yt_dlp = fake_attempt

    def test_bot_block_reconnects_warp_and_retries_with_android_vr(self):
        downloader = self.make_downloader()
        self.fake_attempts(
            downloader,
            [DownloadError("download", _BOT_BLOCK_MESSAGE, retryable=False), None],
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = downloader.download("https://www.youtube.com/watch?v=abc", tmp)
        self.assertEqual(result.title, "Recovered")
        self.assertEqual(
            self.warp_calls,
            [
                ["warp-cli", "--accept-tos", "disconnect"],
                ["warp-cli", "--accept-tos", "connect"],
            ],
        )
        self.assertEqual(self.attempt_calls, [None, "android_vr"])
        self.assertEqual(self.sleeps, [])

    def test_still_blocked_after_retry_is_retryable_with_delay(self):
        downloader = self.make_downloader()
        self.fake_attempts(
            downloader,
            [
                DownloadError("download", _BOT_BLOCK_MESSAGE, retryable=False),
                DownloadError("download", _BOT_BLOCK_MESSAGE, retryable=False),
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(DownloadError) as caught:
                downloader.download("https://www.youtube.com/watch?v=abc", tmp)
        self.assertTrue(caught.exception.retryable)
        self.assertIn("retried automatically", caught.exception.message)
        self.assertEqual(self.attempt_calls, [None, "android_vr"])
        self.assertEqual(len(self.sleeps), 1)
        self.assertGreaterEqual(self.sleeps[0], 10)

    def test_private_and_age_restricted_still_fail_fast_without_retry(self):
        for message in (
            "yt-dlp failed: Video unavailable. This video is private.",
            "Sign in to confirm your age. This video is age-restricted.",
            "ERROR: Private video. Sign in if you've been granted access",
        ):
            downloader = self.make_downloader()
            self.fake_attempts(
                downloader,
                [DownloadError("download", message, retryable=False), None],
            )
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(DownloadError) as caught:
                    downloader.download("https://www.youtube.com/watch?v=abc", tmp)
            self.assertFalse(caught.exception.retryable, message)
            self.assertEqual(self.attempt_calls, [None], message)
            self.assertEqual(self.warp_calls, [], message)
            self.assertEqual(self.sleeps, [], message)

    def test_warp_reconnect_failure_is_skipped_and_android_retry_still_runs(self):
        def broken_warp_cli(argv):
            raise RuntimeError("warp-cli denied for unprivileged user")

        downloader = self.make_downloader(warp_cli_runner=broken_warp_cli)
        self.fake_attempts(
            downloader,
            [DownloadError("download", _BOT_BLOCK_MESSAGE, retryable=False), None],
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = downloader.download("https://www.youtube.com/watch?v=abc", tmp)
        self.assertEqual(result.title, "Recovered")
        self.assertEqual(self.attempt_calls, [None, "android_vr"])

    def test_no_warp_reconnect_when_warp_is_not_the_egress(self):
        downloader = self.make_downloader(warp_enabled=False)
        self.fake_attempts(
            downloader,
            [DownloadError("download", _BOT_BLOCK_MESSAGE, retryable=False), None],
        )
        with tempfile.TemporaryDirectory() as tmp:
            result = downloader.download("https://www.youtube.com/watch?v=abc", tmp)
        self.assertEqual(result.title, "Recovered")
        self.assertEqual(self.warp_calls, [])
        self.assertEqual(self.attempt_calls, [None, "android_vr"])

    def test_player_client_reaches_yt_dlp_argv(self):
        downloader = self.make_downloader()
        argv = downloader._base_argv(
            "https://www.youtube.com/watch?v=abc", player_client="android_vr"
        )
        self.assertIn("--extractor-args", argv)
        self.assertIn("youtube:player_client=android_vr", argv)
        plain = downloader._base_argv("https://www.youtube.com/watch?v=abc")
        self.assertNotIn("--extractor-args", plain)


class FinalizeVerificationTests(unittest.TestCase):
    def test_non_video_bytes_are_rejected_before_upload(self):
        config = make_config()
        downloader = Downloader(config)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "video.mp4")
            with open(path, "wb") as handle:
                handle.write(b"<html>not a video</html>")
            downloader._ffprobe = lambda p: {
                "vcodec": "",
                "acodec": "",
                "width": 0,
                "height": 0,
                "duration": None,
                "format_name": "",
            }
            with self.assertRaises(DownloadError) as caught:
                downloader._finalize(path, "Title", None)
            self.assertIn("not a readable video", caught.exception.message)
            self.assertFalse(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
