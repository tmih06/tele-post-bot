import unittest

from runner.config import RunnerConfig
from runner.downloader import Downloader, detect_platform, platform_block_hint


class DetectPlatformTests(unittest.TestCase):
    def test_known_short_and_regional_hosts(self):
        self.assertEqual(detect_platform("https://www.tiktok.com/@x/video/1"), "tiktok")
        self.assertEqual(detect_platform("https://vm.tiktok.com/abc"), "tiktok")
        self.assertEqual(detect_platform("https://youtu.be/dQw4w9WgXcQ"), "youtube")
        self.assertEqual(detect_platform("https://m.youtube.com/watch?v=x"), "youtube")
        self.assertEqual(detect_platform("https://www.instagram.com/reel/abc/"), "instagram")
        self.assertEqual(detect_platform("https://fb.watch/xyz"), "facebook")
        self.assertEqual(detect_platform("https://www.facebook.com/watch/?v=1"), "facebook")

    def test_unknown_host_uses_registrable_label(self):
        self.assertEqual(detect_platform("https://www.dailymotion.com/video/x1"), "dailymotion")


class PlatformBlockHintTests(unittest.TestCase):
    def test_youtube_bot_check_gets_named_fix(self):
        hint = platform_block_hint(
            "https://www.youtube.com/watch?v=x",
            "Sign in to confirm you're not a bot.",
        )
        self.assertIn("PROXY_URL_YOUTUBE", hint)
        self.assertIn("COOKIES_FILE_YOUTUBE", hint)
        self.assertIn("yt-dlp only", hint)

    def test_tiktok_webpage_error_gets_named_fix(self):
        hint = platform_block_hint(
            "https://www.tiktok.com/@x/video/1",
            "Unexpected response from webpage request",
        )
        self.assertIn("PROXY_URL_TIKTOK", hint)

    def test_unrelated_errors_get_no_hint(self):
        self.assertEqual(platform_block_hint("https://example.com/v", "Video unavailable"), "")


class EgressSelectionTests(unittest.TestCase):
    def make_downloader(self):
        config = RunnerConfig(
            worker_base_url="https://worker.example",
            runner_secret="runner-secret",
            proxy_url="http://generic-proxy:8080",
            cookies_file="/run/secrets/cookies.txt",
            proxy_by_platform={"youtube": "socks5://youtube-proxy:1080"},
            cookies_by_platform={"tiktok": "/run/secrets/cookies-tiktok.txt"},
        )
        return Downloader(config)

    def test_platform_proxy_wins_over_generic(self):
        downloader = self.make_downloader()
        proxy, cookies = downloader._egress_for("https://www.youtube.com/watch?v=x")
        self.assertEqual(proxy, "socks5://youtube-proxy:1080")
        self.assertEqual(cookies, "/run/secrets/cookies.txt")

    def test_platform_cookies_win_over_generic(self):
        downloader = self.make_downloader()
        proxy, cookies = downloader._egress_for("https://www.tiktok.com/@x/video/1")
        self.assertEqual(proxy, "http://generic-proxy:8080")
        self.assertEqual(cookies, "/run/secrets/cookies-tiktok.txt")

    def test_unlisted_platform_uses_generic(self):
        downloader = self.make_downloader()
        proxy, cookies = downloader._egress_for("https://www.instagram.com/reel/abc/")
        self.assertEqual(proxy, "http://generic-proxy:8080")
        self.assertEqual(cookies, "/run/secrets/cookies.txt")


if __name__ == "__main__":
    unittest.main()
