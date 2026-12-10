import json
import os
import tempfile
import unittest

from runner.trypost_client import (
    TryPostClient,
    TryPostError,
    build_batch_payload,
    destination_for_account,
    pick_tiktok_privacy,
    sanitize_youtube_title,
    truncate_codepoints,
)


class PayloadBuilderTests(unittest.TestCase):
    def test_youtube_title_strips_angle_brackets_and_truncates(self):
        title = sanitize_youtube_title("<b>hello</b> " + "x" * 200)
        self.assertNotIn("<", title)
        self.assertNotIn(">", title)
        self.assertLessEqual(len(list(title)), 100)

    def test_youtube_title_falls_back_when_empty(self):
        self.assertEqual(sanitize_youtube_title("  "), "Untitled video")

    def test_truncate_counts_codepoints_not_bytes(self):
        text = "🎬" * 10
        self.assertEqual(truncate_codepoints(text, 3), "🎬🎬🎬")

    def test_mode_mapping(self):
        destinations = [{"social_account_id": "a1"}]
        draft = build_batch_payload("draft", "cap", "tok", destinations)
        self.assertEqual(draft["status"], "draft")
        self.assertNotIn("queue", draft)

        queue = build_batch_payload("queue", "cap", "tok", destinations)
        self.assertEqual(queue["status"], "scheduled")
        self.assertEqual(queue["queue"], "next")

        now = build_batch_payload("now", "cap", "tok", destinations)
        self.assertEqual(now["status"], "publishing")

        for payload in (draft, queue, now):
            # One shared upload token at the top level for the whole batch.
            self.assertEqual(payload["media"], [{"upload_token": "tok"}])

    def test_tiktok_destination_gets_privacy_meta(self):
        account = {"id": "acc-1", "platform": "tiktok", "max_content_length": 2200}
        dest = destination_for_account(
            account, "my caption", "Video title", "draft", tiktok_privacy="SELF_ONLY"
        )
        self.assertEqual(dest["content_type"], "tiktok_video")
        self.assertEqual(dest["meta"]["privacy_level"], "SELF_ONLY")

    def test_youtube_destination_gets_sanitized_title(self):
        account = {"id": "acc-2", "platform": "youtube", "max_content_length": 5000}
        dest = destination_for_account(account, "cap", "<My> Video", "draft")
        self.assertEqual(dest["content_type"], "youtube_short")
        self.assertEqual(dest["meta"]["title"], "My Video")

    def test_content_truncated_only_when_publishing(self):
        account = {"id": "acc-3", "platform": "x", "max_content_length": 5}
        draft = destination_for_account(account, "123456789", "t", "draft")
        self.assertEqual(draft["content"], "123456789")
        now = destination_for_account(account, "123456789", "t", "now")
        self.assertEqual(now["content"], "12345")

    def test_unknown_platform_is_skipped(self):
        account = {"id": "acc-4", "platform": "unknown-network", "max_content_length": 5}
        self.assertIsNone(destination_for_account(account, "c", "t", "draft"))

    def test_pick_tiktok_privacy_respects_creator_options(self):
        info = {"privacy_level_options": ["SELF_ONLY", "PUBLIC_TO_EVERYONE"]}
        self.assertEqual(pick_tiktok_privacy("", info), "PUBLIC_TO_EVERYONE")
        self.assertEqual(pick_tiktok_privacy("SELF_ONLY", info), "SELF_ONLY")
        self.assertEqual(pick_tiktok_privacy("FOLLOWER_OF_CREATOR", info), "PUBLIC_TO_EVERYONE")


class RetryTests(unittest.TestCase):
    def test_honours_retry_after_then_succeeds(self):
        sleeps = []
        client = TryPostClient("https://app.trypost.it/api", "key", sleep=sleeps.append)
        attempts = {"n": 0}

        def operation():
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise TryPostError("rate limited", status=429, retry_after_sec=7)
            return {"ok": True}

        self.assertEqual(client._with_retry(operation), {"ok": True})
        self.assertEqual(sleeps, [7.0, 7.0])
        self.assertEqual(attempts["n"], 3)

    def test_non_retryable_error_is_not_retried(self):
        client = TryPostClient("https://app.trypost.it/api", "key", sleep=lambda s: None)
        calls = {"n": 0}

        def operation():
            calls["n"] += 1
            raise TryPostError("validation failed", status=422)

        with self.assertRaises(TryPostError):
            client._with_retry(operation)
        self.assertEqual(calls["n"], 1)

    def test_list_social_accounts_paginates(self):
        client = TryPostClient("https://app.trypost.it/api", "key", sleep=lambda s: None)
        pages = {
            1: {"data": [{"id": "a"}], "meta": {"current_page": 1, "last_page": 2}},
            2: {"data": [{"id": "b"}], "meta": {"current_page": 2, "last_page": 2}},
        }
        client._request_json = lambda method, path, body=None: pages[int(path.split("page=")[1])]
        accounts = client.list_social_accounts()
        self.assertEqual([a["id"] for a in accounts], ["a", "b"])


class _FakeResponse:
    def __init__(self, payload, status=201):
        self._payload = payload
        self.status = status
        self.headers = {}

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


class _FakeConnection:
    captured = {}

    def __init__(self, host, port, timeout=None):
        _FakeConnection.captured = {"host": host, "port": port}

    def request(self, method, path, body=None, headers=None):
        chunks = []
        if body is not None:
            for chunk in body:
                chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode("utf-8"))
        _FakeConnection.captured.update(
            {"method": method, "path": path, "headers": headers or {}, "body": b"".join(chunks)}
        )

    def getresponse(self):
        return _FakeResponse(
            {
                "upload_token": "tok-123",
                "type": "video",
                "mime_type": "video/mp4",
                "size": 5,
                "original_filename": "video.mp4",
                "url": "https://media.example/video.mp4",
                "expires_at": "2026-12-11T00:00:00Z",
            }
        )

    def close(self):
        pass


class UploadTests(unittest.TestCase):
    def test_multipart_upload_streams_file_with_correct_framing(self):
        client = TryPostClient(
            "https://app.trypost.it/api", "secret-key", connection_factory=_FakeConnection
        )
        with tempfile.NamedTemporaryFile("wb", suffix=".mp4", delete=False) as handle:
            handle.write(b"video-bytes")
            path = handle.name
        try:
            result = client.upload_media(path)
            self.assertEqual(result["upload_token"], "tok-123")
            captured = _FakeConnection.captured
            self.assertEqual(captured["method"], "POST")
            self.assertEqual(captured["path"], "/api/uploads")
            self.assertEqual(captured["headers"]["Authorization"], "Bearer secret-key")
            body = captured["body"]
            self.assertIn(b'name="media"; filename="video.mp4"', body)
            self.assertIn(b"video-bytes", body)
            self.assertTrue(body.rstrip().endswith(b"--"))
            self.assertEqual(int(captured["headers"]["Content-Length"]), len(body))
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
