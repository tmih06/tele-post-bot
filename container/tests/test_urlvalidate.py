import unittest

from runner.urlvalidate import resolve_host_is_public, validate_and_resolve, validate_source_url


def fake_resolver(mapping):
    def resolve(host, port, *args, **kwargs):
        return [(None, None, None, None, (mapping[host], 0))]

    return resolve


class ValidateSourceUrlTests(unittest.TestCase):
    def test_accepts_public_https(self):
        ok, _ = validate_source_url("https://www.tiktok.com/@someone/video/123")
        self.assertTrue(ok)

    def test_rejects_private_and_local(self):
        for url in (
            "http://192.168.1.20/video.mp4",
            "http://10.0.0.5/clip",
            "http://172.16.0.9/clip",
            "http://127.0.0.1/admin",
            "http://[::1]/clip",
            "http://localhost:8787/hook",
            "http://printer.local/status",
            "http://nas.internal/share",
            "http://intranet-server/clip",
            "http://169.254.169.254/latest/meta-data/",
        ):
            ok, _reason = validate_source_url(url)
            self.assertFalse(ok, url)

    def test_rejects_userinfo_and_other_schemes(self):
        self.assertFalse(validate_source_url("https://user:pass@example.com/v")[0])
        self.assertFalse(validate_source_url("ftp://example.com/v.mp4")[0])
        self.assertFalse(validate_source_url("not a url")[0])
        self.assertFalse(validate_source_url("")[0])


class ResolveHostTests(unittest.TestCase):
    def test_rejects_host_resolving_to_private_ip(self):
        resolver = fake_resolver({"sneaky.example.com": "10.1.2.3"})
        ok, reason = resolve_host_is_public("sneaky.example.com", resolver=resolver)
        self.assertFalse(ok)
        self.assertIn("private", reason)

    def test_accepts_host_resolving_to_public_ips(self):
        resolver = fake_resolver({"videos.example.com": "93.184.216.34"})
        ok, _ = resolve_host_is_public("videos.example.com", resolver=resolver)
        self.assertTrue(ok)

    def test_validate_and_resolve_combines_both(self):
        resolver = fake_resolver({"clips.example.com": "8.8.8.8"})
        ok, _ = validate_and_resolve("https://clips.example.com/v", resolver=resolver)
        self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main()
