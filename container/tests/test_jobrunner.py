import hashlib
import os
import tempfile
import unittest

from runner.config import RunnerConfig
from runner.downloader import DownloadResult
from runner.jobrunner import JobRunner
from runner.state import StateStore
from runner.trypost_client import TryPostError


class FakeWorker:
    def __init__(self, progress_ok=True, complete_failures=0):
        self.progress_ok = progress_ok
        self.complete_failures = complete_failures
        self.progress_calls = []
        self.completed = []
        self.failed = []

    def progress(self, job_id, lease_token, stage, percent=None, detail=None):
        self.progress_calls.append((stage, percent))
        return self.progress_ok

    def complete(self, job_id, lease_token, payload):
        if self.complete_failures > 0:
            self.complete_failures -= 1
            from runner.worker_client import WorkerUnavailable

            raise WorkerUnavailable("connection dropped while reporting completion")
        self.completed.append(payload)
        return True

    def fail(self, job_id, lease_token, stage, error, retryable):
        self.failed.append((stage, error, retryable))
        return "pending" if retryable else "failed"


class FakeDownloader:
    def __init__(self):
        self.calls = 0

    def download(self, url, dest_dir, on_progress=None):
        self.calls += 1
        os.makedirs(dest_dir, exist_ok=True)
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


class FakeUploader:
    def __init__(self):
        self.upload_calls = 0
        self.stored = {}
        self.part_lengths = {}
        self.init_calls = []

    def head(self, job_id, lease_token):
        return self.stored.get(job_id)

    def init_upload(self, job_id, lease_token, size, upload_id=""):
        self.init_calls.append((job_id, lease_token, size, upload_id))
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


class FakeTryPost:
    def __init__(self, accounts=None, batch_error=None, found_posts=None):
        self.accounts = accounts or [
            {"id": "acc-tiktok", "platform": "tiktok", "status": "connected", "max_content_length": 2200},
            {"id": "acc-x", "platform": "x", "status": "connected", "max_content_length": 280},
            {"id": "acc-old", "platform": "youtube", "status": "token_expired", "max_content_length": 5000},
        ]
        self.batch_error = batch_error
        self.found_posts = found_posts or []
        self.upload_calls = 0
        self.batch_calls = 0
        self.batch_payloads = []

    def list_social_accounts(self):
        return list(self.accounts)

    def get_tiktok_creator_info(self, account_id):
        return {"can_post": True, "privacy_level_options": ["PUBLIC_TO_EVERYONE", "SELF_ONLY"]}

    def upload_media(self, file_path, filename="video.mp4"):
        self.upload_calls += 1
        return {
            "upload_token": "tok-1",
            "url": "https://media.example/video.mp4",
            "type": "video",
            "mime_type": "video/mp4",
            "size": os.path.getsize(file_path),
            "original_filename": "video.mp4",
        }

    def create_posts_batch(self, payload):
        self.batch_calls += 1
        self.batch_payloads.append(payload)
        if self.batch_error is not None:
            raise self.batch_error
        return [{"id": "post-1"}, {"id": "post-2"}]

    def find_posts_by_media_url(self, media_url, expected_count):
        return list(self.found_posts)

    def reconcile_batch_posts(self, **kwargs):
        return list(self.found_posts)


def make_job(job_id="job-1"):
    return {
        "id": job_id,
        "url": "https://example.com/clip",
        "caption": "my caption",
        "chatId": "chat-1",
        "r2Key": f"jobs/{job_id}/video.mp4",
        "leaseToken": "lease-1",
        "attempt": 1,
        "maxAttempts": 3,
    }


class JobRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = RunnerConfig(
            worker_base_url="https://worker.example",
            runner_secret="runner-secret",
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

    def test_happy_path_downloads_uploads_posts_and_completes(self):
        worker = FakeWorker()
        downloader = FakeDownloader()
        uploader = FakeUploader()
        trypost = FakeTryPost()
        runner = self.make_runner(worker, downloader, uploader, trypost)

        outcome = runner.run_job(make_job())

        self.assertEqual(outcome, "done")
        self.assertEqual(downloader.calls, 1)
        self.assertEqual(uploader.upload_calls, 1)
        self.assertEqual(trypost.batch_calls, 1)
        payload = trypost.batch_payloads[0]
        self.assertEqual(payload["status"], "draft")
        self.assertEqual(payload["content"], "my caption")
        self.assertEqual(payload["media"], [{"upload_token": "tok-1"}])
        self.assertEqual(len(payload["destinations"]), 2)
        self.assertEqual(worker.completed[0]["trypostPostIds"], ["post-1", "post-2"])

    def test_retry_after_lost_complete_ack_reuses_every_step(self):
        # First attempt posts successfully but the completion report is lost
        # (WorkerUnavailable). The retry must not re-download, re-upload,
        # or double-post; it only re-reports completion.
        worker = FakeWorker(complete_failures=1)
        downloader = FakeDownloader()
        uploader = FakeUploader()
        trypost = FakeTryPost()
        runner = self.make_runner(worker, downloader, uploader, trypost)

        first = runner.run_job(make_job())
        self.assertTrue(first.startswith("worker_unavailable"), first)
        self.assertEqual(trypost.batch_calls, 1)

        second = make_job()
        second["leaseToken"] = "lease-2"
        self.assertEqual(runner.run_job(second), "done")

        self.assertEqual(downloader.calls, 1)
        self.assertEqual(uploader.upload_calls, 1)
        self.assertEqual(trypost.batch_calls, 1)
        self.assertEqual(len(worker.completed), 1)

    def test_ambiguous_batch_failure_reconciles_instead_of_reposting(self):
        worker = FakeWorker()
        downloader = FakeDownloader()
        uploader = FakeUploader()
        broken = FakeTryPost(
            batch_error=TryPostError("network reset", status=None)
        )
        runner = self.make_runner(worker, downloader, uploader, broken)

        self.assertEqual(runner.run_job(make_job()), "failed")
        self.assertEqual(broken.batch_calls, 1)

        reconciling = FakeTryPost(found_posts=[{"id": "post-1"}, {"id": "post-2"}])
        retry_runner = self.make_runner(FakeWorker(), downloader, uploader, reconciling)
        second = make_job()
        second["leaseToken"] = "lease-2"
        self.assertEqual(retry_runner.run_job(second), "done")

        self.assertEqual(reconciling.batch_calls, 0)
        self.assertEqual(reconciling.upload_calls, 0)
        self.assertEqual(downloader.calls, 1)

    def test_redownload_with_different_sha_clears_previous_upload_state(self):
        # A previous attempt recorded a multipart upload for different file
        # bytes. When the re-downloaded file's sha256 differs, the stale
        # upload_id/parts must be cleared so init starts a fresh upload
        # instead of resuming parts of the old file.
        from runner.state import JobState

        store = StateStore(self.config.state_dir)
        seeded = JobState(
            job_id="job-1",
            stage="upload",
            file_path=os.path.join(self.config.work_dir, "job-1", "missing.mp4"),
            file_size=999,
            file_sha256="old-file-sha256",
            title="Old title",
            duration_sec=12.0,
            upload_id="stale-upload",
            upload_part_size=1024 * 1024,
            uploaded_parts={"1": "etag-old"},
        )
        store.save(seeded)

        uploader = FakeUploader()
        runner = self.make_runner(FakeWorker(), FakeDownloader(), uploader, FakeTryPost())

        self.assertEqual(runner.run_job(make_job()), "done")
        self.assertEqual(uploader.init_calls[0][3], "")
        self.assertEqual(uploader.upload_calls, 1)

    def test_lease_loss_stops_before_any_side_effects(self):
        worker = FakeWorker(progress_ok=False)
        downloader = FakeDownloader()
        uploader = FakeUploader()
        trypost = FakeTryPost()
        runner = self.make_runner(worker, downloader, uploader, trypost)

        outcome = runner.run_job(make_job())

        self.assertEqual(outcome, "lease_lost")
        self.assertEqual(downloader.calls, 0)
        self.assertEqual(trypost.batch_calls, 0)
        self.assertEqual(worker.failed, [])


if __name__ == "__main__":
    unittest.main()
