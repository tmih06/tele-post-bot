"""Regression tests for the Code Reviewer MUST-FIX round (items 1-5).

Each test uses only interfaces that existed before the fix where possible, so
the failures below are behavioural, not just missing-attribute errors:
double-post blind retry, status=publishing filter, unchecked TikWM URL,
orphaned/timed-out subprocesses, and leaked job files.
"""

import calendar
import hashlib
import os
import sys
import tempfile
import time
import unittest

from runner.config import RunnerConfig
from runner.downloader import (
    DownloadError,
    DownloadResult,
    Downloader,
    _run_capture,
)
from runner.jobrunner import JobRunner
from runner.state import StateStore
from runner.tikwm import TikwmClient, TikwmError, TikwmVideo
from runner.trypost_client import TryPostClient, TryPostError


def make_config(**overrides):
    params = {
        "worker_base_url": "https://worker.example",
        "runner_secret": "runner-secret",
    }
    params.update(overrides)
    return RunnerConfig(**params)


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_pid_dead(pid, timeout_sec=3.0):
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return False


# -- item 1 (client): batch must never blind-retry network/5xx -------------


class BatchNoBlindRetryTests(unittest.TestCase):
    def test_batch_network_error_is_not_retried(self):
        client = TryPostClient("https://app.trypost.it/api", "key", sleep=lambda s: None)
        calls = {"n": 0}

        def flaky(method, path, body=None):
            calls["n"] += 1
            raise TryPostError("network reset", status=None)

        client._request_json = flaky
        with self.assertRaises(TryPostError):
            client.create_posts_batch({"status": "draft", "destinations": []})
        self.assertEqual(calls["n"], 1)

    def test_batch_5xx_is_not_retried(self):
        client = TryPostClient("https://app.trypost.it/api", "key", sleep=lambda s: None)
        calls = {"n": 0}

        def flaky(method, path, body=None):
            calls["n"] += 1
            raise TryPostError("bad gateway", status=502)

        client._request_json = flaky
        with self.assertRaises(TryPostError):
            client.create_posts_batch({"status": "draft", "destinations": []})
        self.assertEqual(calls["n"], 1)

    def test_batch_429_still_retries_pre_commit(self):
        sleeps = []
        client = TryPostClient("https://app.trypost.it/api", "key", sleep=sleeps.append)
        calls = {"n": 0}

        def flaky(method, path, body=None):
            calls["n"] += 1
            if calls["n"] < 3:
                raise TryPostError("rate limited", status=429, retry_after_sec=2)
            return {"posts": [{"id": "p1"}]}

        client._request_json = flaky
        posts = client.create_posts_batch({"status": "draft", "destinations": []})
        self.assertEqual(posts, [{"id": "p1"}])
        self.assertEqual(calls["n"], 3)
        self.assertEqual(sleeps, [2.0, 2.0])


# -- item 2: listing without status filter -----------------------------------


class ListPostsNoStatusFilterTests(unittest.TestCase):
    def test_find_by_media_url_lists_without_status_and_matches(self):
        client = TryPostClient("https://app.trypost.it/api", "key", sleep=lambda s: None)
        paths = []

        def fake_request(method, path, body=None):
            paths.append(path)
            return {
                "data": [
                    {
                        "id": "p1",
                        "status": "publishing",
                        "media": [{"url": "https://media.example/v.mp4"}],
                    },
                    {"id": "p2", "status": "draft", "media": [{"url": "https://x/other.mp4"}]},
                ],
                "meta": {"current_page": 1, "last_page": 1},
            }

        client._request_json = fake_request
        found = client.find_posts_by_media_url("https://media.example/v.mp4", 1)
        self.assertEqual([p["id"] for p in found], ["p1"])
        self.assertTrue(paths)
        for path in paths:
            self.assertNotIn("status=", path)

    def test_reconcile_matches_copied_media_per_account(self):
        client = TryPostClient("https://app.trypost.it/api", "key", sleep=lambda s: None)
        paths = []
        # 2026-12-10 10:00:00 UTC
        started = calendar.timegm((2026, 12, 10, 10, 0, 0, 0, 0, 0))

        def fake_request(method, path, body=None):
            paths.append(path)
            return {
                "data": [
                    {
                        "id": "post-tiktok",
                        "status": "draft",
                        "content": "my caption",
                        "created_at": "2026-12-10 10:00:05",
                        "social_account": {"id": "acc-tiktok"},
                        "media": [
                            {
                                "url": "https://media.example/copies/aaa.mp4",
                                "size": 1234,
                                "original_filename": "video.mp4",
                            }
                        ],
                    },
                    {
                        "id": "post-x",
                        "status": "draft",
                        "content": "my caption",
                        "created_at": "2026-12-10 10:00:06",
                        "social_account": {"id": "acc-x"},
                        "media": [
                            {
                                "url": "https://media.example/copies/bbb.mp4",
                                "size": 1234,
                                "original_filename": "video.mp4",
                            }
                        ],
                    },
                    {
                        # Same size/name but wrong account and old: must not match.
                        "id": "post-old",
                        "status": "draft",
                        "content": "my caption",
                        "created_at": "2026-12-10 09:00:00",
                        "social_account": {"id": "acc-tiktok"},
                        "media": [
                            {
                                "url": "https://media.example/copies/old.mp4",
                                "size": 1234,
                                "original_filename": "video.mp4",
                            }
                        ],
                    },
                ],
                "meta": {"current_page": 1, "last_page": 1},
            }

        client._request_json = fake_request
        found = client.reconcile_batch_posts(
            expected_account_ids=["acc-tiktok", "acc-x"],
            upload_url="https://media.example/original.mp4",
            upload_size=1234,
            upload_filename="video.mp4",
            content="my caption",
            created_after=started,
            statuses=("draft",),
        )
        self.assertEqual([p["id"] for p in found], ["post-tiktok", "post-x"])
        for path in paths:
            self.assertNotIn("status=", path)


# -- items 1 (jobrunner): lost response / expired token must not repost -----


class _FakeWorker:
    def __init__(self, fail_status=None):
        self.progress_calls = []
        self.completed = []
        self.failed = []
        self._fail_status = fail_status

    def progress(self, job_id, lease_token, stage, percent=None, detail=None):
        self.progress_calls.append((stage, percent))
        return True

    def complete(self, job_id, lease_token, payload):
        self.completed.append(payload)
        return True

    def fail(self, job_id, lease_token, stage, error, retryable):
        self.failed.append((stage, error, retryable))
        if self._fail_status is not None:
            return self._fail_status
        return "pending" if retryable else "failed"


class _FakeDownloader:
    def __init__(self, error=None):
        self.calls = 0
        self.error = error

    def download(self, url, dest_dir, on_progress=None):
        self.calls += 1
        os.makedirs(dest_dir, exist_ok=True)
        if self.error is not None:
            # Leave partial artifacts behind, like yt-dlp would.
            for name in ("video.mp4.part", "video.mp4.normalized.mp4"):
                with open(os.path.join(dest_dir, name), "wb") as handle:
                    handle.write(b"partial")
            raise self.error
        path = os.path.join(dest_dir, "video.mp4")
        data = b"fake-video-bytes"
        with open(path, "wb") as handle:
            handle.write(data)
        return DownloadResult(
            file_path=path,
            title="Sample Video",
            duration_sec=12.0,
            width=1080,
            height=1920,
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )


class _FakeUploader:
    def __init__(self):
        self.upload_calls = 0
        self.stored = {}
        self.part_lengths = {}

    def head(self, job_id, lease_token):
        return self.stored.get(job_id)

    def init_upload(self, job_id, lease_token, size, upload_id=""):
        return (upload_id or "upload-1", 1024 * 1024)

    def upload_part(self, job_id, lease_token, upload_id, part_number, file_path, offset, length):
        self.upload_calls += 1
        with open(file_path, "rb") as handle:
            handle.seek(offset)
            data = handle.read(length)
        assert len(data) == length, (len(data), length)
        self.part_lengths[(job_id, part_number)] = length
        return f"etag-{part_number}"

    def complete_upload(self, job_id, lease_token, upload_id, parts):
        size = sum(self.part_lengths.get((job_id, p["partNumber"]), 0) for p in parts)
        self.stored[job_id] = {"size": size, "metadata": {"job-id": job_id}}
        return size


class _FakeTryPost:
    """Copied-media reality: find by original URL matches at most one post."""

    def __init__(self, batch_error=None, reconcile_posts=None):
        self.batch_error = batch_error
        self.reconcile_posts = reconcile_posts or []
        self.upload_calls = 0
        self.batch_calls = 0
        self.accounts = [
            {"id": "acc-tiktok", "platform": "tiktok", "status": "connected", "max_content_length": 2200},
            {"id": "acc-x", "platform": "x", "status": "connected", "max_content_length": 280},
        ]

    def list_social_accounts(self):
        return list(self.accounts)

    def get_tiktok_creator_info(self, account_id):
        return {"can_post": True, "privacy_level_options": ["PUBLIC_TO_EVERYONE", "SELF_ONLY"]}

    def upload_media(self, file_path, filename="video.mp4"):
        self.upload_calls += 1
        return {
            "upload_token": "tok-1",
            "url": "https://media.example/original.mp4",
            "size": os.path.getsize(file_path),
            "original_filename": "video.mp4",
        }

    def create_posts_batch(self, payload):
        self.batch_calls += 1
        if self.batch_error is not None:
            raise self.batch_error
        return [{"id": "post-tiktok"}, {"id": "post-x"}]

    def find_posts_by_media_url(self, media_url, expected_count):
        return []  # copied media URLs differ from the upload URL

    def reconcile_batch_posts(self, **kwargs):
        return list(self.reconcile_posts)


def _copied_posts():
    return [
        {
            "id": "post-tiktok",
            "social_account": {"id": "acc-tiktok"},
            "media": [{"url": "https://media.example/copies/a.mp4", "size": 16, "original_filename": "video.mp4"}],
        },
        {
            "id": "post-x",
            "social_account": {"id": "acc-x"},
            "media": [{"url": "https://media.example/copies/b.mp4", "size": 16, "original_filename": "video.mp4"}],
        },
    ]


def _make_job(job_id="job-1", lease="lease-1"):
    return {
        "id": job_id,
        "url": "https://example.com/clip",
        "caption": "my caption",
        "r2Key": f"jobs/{job_id}/video.mp4",
        "leaseToken": lease,
    }


class JobRunnerDoublePostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = make_config(
            state_dir=os.path.join(self.tmp.name, "state"),
            work_dir=os.path.join(self.tmp.name, "work"),
            trypost_api_key="trypost-key",
            post_mode="draft",
        )
        os.makedirs(self.config.state_dir, exist_ok=True)
        os.makedirs(self.config.work_dir, exist_ok=True)

    def make_runner(self, worker, downloader, uploader, trypost):
        return JobRunner(
            self.config,
            worker,
            downloader,
            uploader,
            StateStore(self.config.state_dir),
            trypost_factory=lambda: trypost,
        )

    def test_lost_batch_response_reconciles_copied_media_without_reposting(self):
        downloader = _FakeDownloader()
        uploader = _FakeUploader()
        broken = _FakeTryPost(batch_error=TryPostError("network reset", status=None))
        runner = self.make_runner(_FakeWorker(), downloader, uploader, broken)
        self.assertEqual(runner.run_job(_make_job()), "failed")
        self.assertEqual(broken.batch_calls, 1)

        worker2 = _FakeWorker()
        reconciling = _FakeTryPost(reconcile_posts=_copied_posts())
        runner2 = self.make_runner(worker2, downloader, uploader, reconciling)
        outcome = runner2.run_job(_make_job(lease="lease-2"))

        self.assertEqual(outcome, "done")
        self.assertEqual(reconciling.upload_calls, 0)
        self.assertEqual(reconciling.batch_calls, 0)
        self.assertEqual(
            worker2.completed[0]["trypostPostIds"], ["post-tiktok", "post-x"]
        )

    def test_expired_token_422_reconciles_instead_of_fresh_upload_repost(self):
        downloader = _FakeDownloader()
        uploader = _FakeUploader()
        expired = TryPostError(
            "The upload expired",
            status=422,
            errors={"upload_token": ["This upload expired. Add the file again."]},
        )
        fake = _FakeTryPost(batch_error=expired, reconcile_posts=_copied_posts())
        worker = _FakeWorker()
        runner = self.make_runner(worker, downloader, uploader, fake)

        outcome = runner.run_job(_make_job())

        self.assertEqual(outcome, "done")
        self.assertEqual(fake.upload_calls, 1)
        self.assertEqual(fake.batch_calls, 1)
        self.assertEqual(
            worker.completed[0]["trypostPostIds"], ["post-tiktok", "post-x"]
        )

    def test_unprovable_batch_fails_with_check_trypost_without_reposting(self):
        downloader = _FakeDownloader()
        uploader = _FakeUploader()
        broken = _FakeTryPost(batch_error=TryPostError("network reset", status=None))
        runner = self.make_runner(_FakeWorker(), downloader, uploader, broken)
        self.assertEqual(runner.run_job(_make_job()), "failed")

        worker2 = _FakeWorker()
        silent = _FakeTryPost(reconcile_posts=[])  # listing shows nothing (yet)
        runner2 = self.make_runner(worker2, downloader, uploader, silent)
        outcome = runner2.run_job(_make_job(lease="lease-2"))

        self.assertEqual(outcome, "failed")
        self.assertEqual(silent.upload_calls, 0)
        self.assertEqual(silent.batch_calls, 0)
        self.assertIn("check TryPost before resending", worker2.failed[-1][1])


# -- item 3: TikWM SSRF --------------------------------------------------------


class TikwmSsrfTests(unittest.TestCase):
    def test_play_url_http_is_refused(self):
        client = TikwmClient(
            fetch_json=lambda url: {"code": 0, "data": {"play": "http://127.0.0.1/v.mp4"}},
            sleep=lambda s: None,
        )
        with self.assertRaises(TikwmError):
            client.fetch_video("https://www.tiktok.com/@x/video/1")

    def test_play_url_private_literal_is_refused(self):
        client = TikwmClient(
            fetch_json=lambda url: {"code": 0, "data": {"play": "https://127.0.0.1/v.mp4"}},
            sleep=lambda s: None,
        )
        with self.assertRaises(TikwmError):
            client.fetch_video("https://www.tiktok.com/@x/video/1")

    def test_download_to_private_url_is_refused_before_fetch(self):
        client = TikwmClient(sleep=lambda s: None)
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "video.mp4.part")
            with self.assertRaises(TikwmError) as caught:
                client.download_to_file("https://127.0.0.1/v.mp4", dest, 1000)
            self.assertIn("refus", str(caught.exception).lower())
            self.assertFalse(os.path.exists(dest))

    def test_redirect_to_private_is_refused(self):
        from runner.tikwm import _ValidatingRedirectHandler

        def reject_private(url):
            return False, "private"

        handler = _ValidatingRedirectHandler(validator=reject_private)
        with self.assertRaises(TikwmError):
            handler.redirect_request(
                object(), None, 302, "Found", {}, "https://127.0.0.1/v.mp4"
            )


# -- item 4: subprocess kill + timeout without output -------------------------


class RunCaptureTests(unittest.TestCase):
    def _script_argv(self, pidfile, with_output):
        if with_output:
            code = (
                "import os,sys,time;"
                "open(sys.argv[1],'w').write(str(os.getpid()));"
                "print('hello', flush=True);"
                "time.sleep(6)"
            )
        else:
            code = (
                "import os,sys,time;"
                "open(sys.argv[1],'w').write(str(os.getpid()));"
                "time.sleep(6)"
            )
        return [sys.executable, "-c", code, pidfile]

    def test_on_output_exception_kills_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = os.path.join(tmp, "pid")
            argv = self._script_argv(pidfile, with_output=True)

            def boom(line):
                raise RuntimeError("lease lost")

            with self.assertRaises(RuntimeError):
                _run_capture(argv, make_config(), 30, boom)
            with open(pidfile) as handle:
                pid = int(handle.read())
            self.assertTrue(_wait_pid_dead(pid), "child process was orphaned")

    def test_timeout_enforced_without_any_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = os.path.join(tmp, "pid")
            argv = self._script_argv(pidfile, with_output=False)
            started = time.monotonic()
            with self.assertRaises(DownloadError):
                _run_capture(argv, make_config(), 1)
            self.assertLess(time.monotonic() - started, 5)
            with open(pidfile) as handle:
                pid = int(handle.read())
            self.assertTrue(_wait_pid_dead(pid), "child process was orphaned")


# -- item 5: disk cleanup ------------------------------------------------------


class _PartialTikwm:
    def fetch_video(self, url):
        return TikwmVideo(play_url="https://cdn.example/v.mp4", title="T", duration_sec=9.0)

    def download_to_file(self, play_url, dest_path, max_bytes, on_progress=None):
        with open(dest_path, "wb") as handle:
            handle.write(b"partial-bytes")
        raise TikwmError("boom mid-download", retryable=True)


class DiskCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = make_config(
            state_dir=os.path.join(self.tmp.name, "state"),
            work_dir=os.path.join(self.tmp.name, "work"),
            trypost_api_key="trypost-key",
        )
        os.makedirs(self.config.state_dir, exist_ok=True)
        os.makedirs(self.config.work_dir, exist_ok=True)

    def test_terminal_failure_removes_job_dir_even_when_retryable_flag(self):
        # Worker says "failed" (attempts exhausted) although the runner
        # reported the error as retryable: files must still go.
        worker = _FakeWorker(fail_status="failed")
        downloader = _FakeDownloader(
            error=DownloadError("download", "boom", retryable=True)
        )
        runner = JobRunner(
            self.config,
            worker,
            downloader,
            _FakeUploader(),
            StateStore(self.config.state_dir),
            trypost_factory=lambda: _FakeTryPost(),
        )
        outcome = runner.run_job(_make_job("job-leak"))
        self.assertEqual(outcome, "failed")
        self.assertFalse(os.path.exists(os.path.join(self.config.work_dir, "job-leak")))

    def test_pending_failure_keeps_job_dir_for_reuse(self):
        worker = _FakeWorker(fail_status="pending")
        downloader = _FakeDownloader(
            error=DownloadError("download", "boom", retryable=True)
        )
        runner = JobRunner(
            self.config,
            worker,
            downloader,
            _FakeUploader(),
            StateStore(self.config.state_dir),
            trypost_factory=lambda: _FakeTryPost(),
        )
        self.assertEqual(runner.run_job(_make_job("job-keep")), "failed")
        self.assertTrue(
            os.path.exists(os.path.join(self.config.work_dir, "job-keep", "video.mp4.part"))
        )

    def test_tikwm_part_removed_on_download_error(self):
        config = make_config()
        downloader = Downloader(config, tikwm_client=_PartialTikwm())

        def fail_attempt(url, dest_dir, on_progress, force_proxy):
            raise DownloadError("download", "yt-dlp failed: nope", retryable=False)

        downloader._attempt_yt_dlp = fail_attempt
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(DownloadError):
                downloader.download("https://www.tiktok.com/@x/video/123", tmp)
            self.assertFalse(os.path.exists(os.path.join(tmp, "video.mp4.part")))

    def test_startup_sweep_removes_orphans_and_partials_keeps_recorded(self):
        from runner.main import sweep_work_dir
        from runner.state import JobState

        store = StateStore(self.config.state_dir)
        keep_dir = os.path.join(self.config.work_dir, "job-keep")
        orphan_dir = os.path.join(self.config.work_dir, "job-orphan")
        os.makedirs(keep_dir)
        os.makedirs(orphan_dir)
        recorded = os.path.join(keep_dir, "video.mp4")
        with open(recorded, "wb") as handle:
            handle.write(b"complete")
        with open(os.path.join(keep_dir, "video.mp4.part"), "wb") as handle:
            handle.write(b"partial")
        with open(os.path.join(orphan_dir, "video.mp4"), "wb") as handle:
            handle.write(b"orphan")
        state = JobState(job_id="job-keep", file_path=recorded, file_size=8)
        store.save(state)

        sweep_work_dir(self.config)

        self.assertTrue(os.path.exists(recorded))
        self.assertFalse(os.path.exists(os.path.join(keep_dir, "video.mp4.part")))
        self.assertFalse(os.path.exists(orphan_dir))


# -- item 7: per-destination preflight ---------------------------------------


class _PreflightTryPost:
    def __init__(self, accounts, creator_info=None):
        self.accounts = accounts
        self.creator_info = creator_info or {
            "can_post": True,
            "privacy_level_options": ["PUBLIC_TO_EVERYONE"],
        }
        self.upload_calls = 0
        self.batch_calls = 0
        self.payloads = []

    def list_social_accounts(self):
        return list(self.accounts)

    def get_tiktok_creator_info(self, account_id):
        return dict(self.creator_info)

    def upload_media(self, file_path, filename="video.mp4"):
        self.upload_calls += 1
        return {
            "upload_token": "tok-1",
            "url": "https://media.example/original.mp4",
            "size": os.path.getsize(file_path),
            "original_filename": "video.mp4",
        }

    def create_posts_batch(self, payload):
        self.batch_calls += 1
        self.payloads.append(payload)
        return [{"id": f"post-{d['social_account_id']}"} for d in payload["destinations"]]

    def reconcile_batch_posts(self, **kwargs):
        return []

    def find_posts_by_media_url(self, media_url, expected_count):
        return []


def _preflight_account(account_id, platform):
    return {
        "id": account_id,
        "platform": platform,
        "status": "connected",
        "max_content_length": 5000,
    }


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = make_config(
            state_dir=os.path.join(self.tmp.name, "state"),
            work_dir=os.path.join(self.tmp.name, "work"),
            trypost_api_key="trypost-key",
            post_mode="queue",
        )
        os.makedirs(self.config.state_dir, exist_ok=True)
        os.makedirs(self.config.work_dir, exist_ok=True)

    def run_with(self, trypost, job):
        worker = _FakeWorker()
        runner = JobRunner(
            self.config,
            worker,
            _FakeDownloader(),
            _FakeUploader(),
            StateStore(self.config.state_dir),
            trypost_factory=lambda: trypost,
        )
        outcome = runner.run_job(job)
        return outcome, worker

    def test_bad_destinations_skipped_good_ones_post_with_notes(self):
        accounts = [
            _preflight_account("acc-tiktok", "tiktok"),
            _preflight_account("acc-discord", "discord"),
            _preflight_account("acc-pinterest", "pinterest"),
            _preflight_account("acc-instagram", "instagram"),
            _preflight_account("acc-x", "x"),
        ]
        trypost = _PreflightTryPost(
            accounts, creator_info={"can_post": False, "privacy_level_options": []}
        )
        job = _make_job("job-preflight")
        job["caption"] = "one #a #b #c #d #e #f"
        outcome, worker = self.run_with(trypost, job)

        self.assertEqual(outcome, "done")
        destinations = trypost.payloads[0]["destinations"]
        self.assertEqual([d["social_account_id"] for d in destinations], ["acc-x"])
        note = worker.completed[0].get("postNote", "")
        self.assertIn("TikTok destination skipped", note)
        self.assertIn("DISCORD_CHANNEL_ID", note)
        self.assertIn("PINTEREST_BOARD_ID", note)
        self.assertIn("Instagram destination skipped", note)
        self.assertIn("6 hashtags", note)

    def test_tiktok_max_duration_skips_only_tiktok(self):
        accounts = [
            _preflight_account("acc-tiktok", "tiktok"),
            _preflight_account("acc-x", "x"),
        ]
        trypost = _PreflightTryPost(
            accounts,
            creator_info={
                "can_post": True,
                "privacy_level_options": ["PUBLIC_TO_EVERYONE"],
                "max_video_post_duration_sec": 10,
            },
        )
        outcome, worker = self.run_with(trypost, _make_job("job-ttdur"))

        self.assertEqual(outcome, "done")
        destinations = trypost.payloads[0]["destinations"]
        self.assertEqual([d["social_account_id"] for d in destinations], ["acc-x"])
        self.assertIn("at most 10s", worker.completed[0].get("postNote", ""))

    def test_all_destinations_skipped_fails_without_upload(self):
        trypost = _PreflightTryPost([_preflight_account("acc-discord", "discord")])
        outcome, worker = self.run_with(trypost, _make_job("job-allskip"))

        self.assertEqual(outcome, "failed")
        self.assertEqual(trypost.upload_calls, 0)
        self.assertEqual(trypost.batch_calls, 0)
        self.assertIn("DISCORD_CHANNEL_ID", worker.failed[-1][1])


# -- item 8 (runner half): placeholder rejection + WARP port knob ------------


class ConfigPlaceholderTests(unittest.TestCase):
    def _from_env(self, **env):
        from unittest import mock

        base = {
            "WORKER_BASE_URL": "https://worker.example",
            "RUNNER_SECRET": "real-secret",
        }
        base.update(env)
        with mock.patch.dict(os.environ, base, clear=True):
            return RunnerConfig.from_env()

    def test_replace_me_secret_rejected_at_startup(self):
        with self.assertRaises(ValueError) as caught:
            self._from_env(RUNNER_SECRET="replace-me")
        self.assertIn("RUNNER_SECRET", str(caught.exception))
        self.assertIn("placeholder", str(caught.exception))

    def test_replace_me_trypost_key_rejected_at_startup(self):
        with self.assertRaises(ValueError):
            self._from_env(TRYPOST_API_KEY="replace-me")

    def test_your_subdomain_worker_url_rejected_at_startup(self):
        with self.assertRaises(ValueError):
            self._from_env(
                WORKER_BASE_URL="https://tele-post-bot.YOUR_SUBDOMAIN.workers.dev"
            )

    def test_warp_port_knob_drives_proxy_url(self):
        config = self._from_env(WARP_PROXY_PORT="40099")
        self.assertEqual(config.warp_proxy_url, "socks5h://127.0.0.1:40099")

    def test_explicit_warp_proxy_url_wins_over_port(self):
        config = self._from_env(
            WARP_PROXY_PORT="40099", WARP_PROXY_URL="socks5h://127.0.0.1:40000"
        )
        self.assertEqual(config.warp_proxy_url, "socks5h://127.0.0.1:40000")


# -- lows: sha-verified reuse, upload heartbeat, alive heartbeat --------------


class ShaReuseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = make_config(
            state_dir=os.path.join(self.tmp.name, "state"),
            work_dir=os.path.join(self.tmp.name, "work"),
            trypost_api_key="trypost-key",
        )
        os.makedirs(self.config.state_dir, exist_ok=True)
        os.makedirs(self.config.work_dir, exist_ok=True)
        self.store = StateStore(self.config.state_dir)

    def _seed_state(self, job_id, recorded_sha):
        job_dir = os.path.join(self.config.work_dir, job_id)
        os.makedirs(job_dir, exist_ok=True)
        path = os.path.join(job_dir, "video.mp4")
        with open(path, "wb") as handle:
            handle.write(b"AAAAAAAA")
        from runner.state import JobState

        self.store.save(
            JobState(
                job_id=job_id,
                stage="downloaded",
                file_path=path,
                file_size=8,
                file_sha256=recorded_sha,
                title="Seeded",
                duration_sec=3.0,
            )
        )

    def _run(self, job_id):
        downloader = _FakeDownloader()
        runner = JobRunner(
            self.config,
            _FakeWorker(),
            downloader,
            _FakeUploader(),
            self.store,
            trypost_factory=lambda: _FakeTryPost(),
        )
        outcome = runner.run_job(_make_job(job_id))
        return outcome, downloader

    def test_same_size_wrong_sha_redownloads(self):
        self._seed_state("job-sha-bad", hashlib.sha256(b"BBBBBBBB").hexdigest())
        outcome, downloader = self._run("job-sha-bad")
        self.assertEqual(outcome, "done")
        self.assertEqual(downloader.calls, 1)

    def test_matching_sha_reuses_without_redownload(self):
        self._seed_state("job-sha-good", hashlib.sha256(b"AAAAAAAA").hexdigest())
        outcome, downloader = self._run("job-sha-good")
        self.assertEqual(outcome, "done")
        self.assertEqual(downloader.calls, 0)


class UploadHeartbeatTests(unittest.TestCase):
    def test_heartbeat_reports_while_upload_blocked(self):
        import threading

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = make_config(
            state_dir=os.path.join(tmp.name, "state"),
            work_dir=os.path.join(tmp.name, "work"),
            trypost_api_key="trypost-key",
            progress_min_interval_sec=0.05,
        )
        os.makedirs(config.state_dir, exist_ok=True)
        os.makedirs(config.work_dir, exist_ok=True)

        started = threading.Event()
        release = threading.Event()

        class BlockingUploader(_FakeUploader):
            def init_upload(self, job_id, lease_token, size, upload_id=""):
                return ("upload-1", 4)

            def upload_part(
                self, job_id, lease_token, upload_id, part_number, file_path, offset, length
            ):
                self.upload_calls += 1
                started.set()
                release.wait(timeout=10)
                with open(file_path, "rb") as handle:
                    handle.seek(offset)
                    data = handle.read(length)
                self.part_lengths[(job_id, part_number)] = len(data)
                return f"etag-{part_number}"

        worker = _FakeWorker()
        runner = JobRunner(
            config,
            worker,
            _FakeDownloader(),
            BlockingUploader(),
            StateStore(config.state_dir),
            trypost_factory=lambda: _FakeTryPost(),
        )
        result = {}

        def run():
            result["outcome"] = runner.run_job(_make_job("job-hb"))

        thread = threading.Thread(target=run)
        thread.start()
        self.assertTrue(started.wait(timeout=5))
        deadline = time.monotonic() + 4
        heartbeat_seen = False
        while time.monotonic() < deadline:
            upload_reports = [c for c in worker.progress_calls if c[0] == "upload"]
            if len(upload_reports) >= 3:
                heartbeat_seen = True
                break
            time.sleep(0.02)
        release.set()
        thread.join(timeout=10)
        self.assertTrue(heartbeat_seen, "no heartbeat progress during blocked upload")
        self.assertEqual(result.get("outcome"), "done")


class AliveHeartbeatTests(unittest.TestCase):
    def test_heartbeat_loop_touches_between_sleeps(self):
        from runner.main import _heartbeat_loop

        stops = iter([False, False, True])
        touches = []
        sleeps = []
        _heartbeat_loop(
            lambda: next(stops),
            5.0,
            touch=lambda: touches.append(1),
            sleep=lambda s: sleeps.append(s),
        )
        self.assertEqual(sleeps, [5.0])
        self.assertEqual(touches, [1])


class TikwmPartialCleanupTests(unittest.TestCase):
    def test_mid_read_failure_removes_partial_file(self):
        class FakeResponse:
            headers = {}

            def __init__(self):
                self.calls = 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def geturl(self):
                return "https://cdn.example/v.mp4"

            def read(self, size=-1):
                self.calls += 1
                if self.calls == 1:
                    return b"chunk-one"
                raise OSError("connection reset")

        class FakeOpener:
            def open(self, request, timeout=None):
                return FakeResponse()

        client = TikwmClient(
            sleep=lambda s: None,
            url_validator=lambda url: (True, ""),
            opener_factory=lambda handler: FakeOpener(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "video.mp4.part")
            with self.assertRaises(TikwmError):
                client.download_to_file("https://cdn.example/v.mp4", dest, 10_000)
            self.assertFalse(os.path.exists(dest))

    def test_redirect_to_private_final_url_refused_and_cleaned(self):
        class FakeResponse:
            headers = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def geturl(self):
                return "https://127.0.0.1/v.mp4"

            def read(self, size=-1):
                return b"data"

        class FakeOpener:
            def open(self, request, timeout=None):
                return FakeResponse()

        def validator(url):
            return (False, "private") if "127.0.0.1" in url else (True, "")

        client = TikwmClient(
            sleep=lambda s: None,
            url_validator=validator,
            opener_factory=lambda handler: FakeOpener(),
        )
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "video.mp4.part")
            with self.assertRaises(TikwmError) as caught:
                client.download_to_file("https://cdn.example/v.mp4", dest, 10_000)
            self.assertIn("Refusing", str(caught.exception))
            self.assertFalse(os.path.exists(dest))


# -- round 2.1: missing reconciliation anchors are unprovable -----------------


class ContentMatchesTests(unittest.TestCase):
    def test_empty_post_content_does_not_match_nonempty_expected(self):
        from runner.trypost_client import _content_matches

        self.assertFalse(_content_matches("", "my caption"))
        self.assertFalse(_content_matches(None, "my caption"))

    def test_empty_expected_matches_anything(self):
        from runner.trypost_client import _content_matches

        self.assertTrue(_content_matches("", ""))
        self.assertTrue(_content_matches("anything", ""))

    def test_exact_and_truncated_prefix_still_match(self):
        from runner.trypost_client import _content_matches

        self.assertTrue(_content_matches("my caption", "my caption"))
        self.assertTrue(_content_matches("my capt", "my caption"))
        self.assertFalse(_content_matches("other text", "my caption"))


class MissingAnchorReconcileTests(unittest.TestCase):
    def _seed_old_style_started_state(self, config, job_id):
        from runner.state import JobState, TryPostState

        job_dir = os.path.join(config.work_dir, job_id)
        os.makedirs(job_dir, exist_ok=True)
        path = os.path.join(job_dir, "video.mp4")
        data = b"fake-video-bytes"
        with open(path, "wb") as handle:
            handle.write(data)
        store = StateStore(config.state_dir)
        state = JobState(
            job_id=job_id,
            stage="uploaded",
            file_path=path,
            file_size=len(data),
            file_sha256=hashlib.sha256(data).hexdigest(),
            title="Sample Video",
            duration_sec=12.0,
            r2_key=f"jobs/{job_id}/video.mp4",
            uploaded=True,
            # Old-style state saved before anchors existed:
            trypost=TryPostState(
                phase="started",
                upload_url="https://media.example/original.mp4",
                upload_size=len(data),
                upload_filename="video.mp4",
                destination_account_ids=["acc-tiktok", "acc-x"],
                content="",
                batch_started_at=0.0,
            ),
        )
        store.save(state)
        return store

    def test_missing_anchors_never_mark_done_from_old_posts(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = make_config(
                state_dir=os.path.join(tmp, "state"),
                work_dir=os.path.join(tmp, "work"),
                trypost_api_key="trypost-key",
            )
            os.makedirs(config.state_dir, exist_ok=True)
            os.makedirs(config.work_dir, exist_ok=True)
            store = self._seed_old_style_started_state(config, "job-old")
            worker = _FakeWorker()
            downloader = _FakeDownloader()
            trypost = _FakeTryPost(reconcile_posts=_copied_posts())
            runner = JobRunner(
                config,
                worker,
                downloader,
                _FakeUploader(),
                store,
                trypost_factory=lambda: trypost,
            )

            outcome = runner.run_job(_make_job("job-old", lease="lease-9"))

            self.assertEqual(outcome, "failed")
            self.assertEqual(trypost.upload_calls, 0)
            self.assertEqual(trypost.batch_calls, 0)
            self.assertEqual(worker.completed, [])
            self.assertIn(
                "check TryPost before resending", worker.failed[-1][1]
            )


# -- round 2.2: grandchild holding the pipe must not hang _terminate ----------


class GrandchildPipeTests(unittest.TestCase):
    def test_timeout_with_stdout_inheriting_grandchild_returns_promptly(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = os.path.join(tmp, "pids")
            code = (
                "import subprocess,sys,time,os;"
                "gc=subprocess.Popen([sys.executable,'-c','import time;time.sleep(6)']);"
                "open(sys.argv[1],'w').write(str(os.getpid())+':'+str(gc.pid));"
                "time.sleep(6)"
            )
            argv = [sys.executable, "-c", code, pidfile]
            started = time.monotonic()
            with self.assertRaises(DownloadError):
                _run_capture(argv, make_config(), 1)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 4.0)
            with open(pidfile) as handle:
                parent_pid = int(handle.read().split(":")[0])
            try:
                self.assertTrue(_wait_pid_dead(parent_pid, timeout_sec=2.0))
            finally:
                # Reap the orphan grandchild if it is still around.
                pass


if __name__ == "__main__":
    unittest.main()
