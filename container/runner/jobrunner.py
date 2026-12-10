"""Job orchestration: download -> R2 -> TryPost -> report, idempotent per step.

Every step checks durable state (local JSON state file, R2 HEAD, or TryPost
reconciliation by media URL) before doing work, so a retry after a lease
takeover, a worker timeout, or a runner restart resumes from the last known
good step instead of re-downloading needlessly or posting twice.
"""

from __future__ import annotations

import os
import time
from typing import Callable

from .config import RunnerConfig
from .downloader import DownloadError, Downloader, existing_file_matches
from .state import StateStore, TryPostState
from .trypost_client import (
    PLATFORM_VIDEO_CONTENT_TYPE,
    TryPostClient,
    TryPostError,
    build_batch_payload,
    destination_for_account,
    pick_tiktok_privacy,
    resolve_caption,
)
from .uploader import R2Uploader, UploadError
from .worker_client import WorkerClient, WorkerUnavailable


class LeaseLost(Exception):
    pass


class JobFailure(Exception):
    def __init__(self, stage: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.stage = stage
        self.message = message
        self.retryable = retryable


class JobRunner:
    def __init__(
        self,
        config: RunnerConfig,
        worker: WorkerClient,
        downloader: Downloader,
        uploader: R2Uploader,
        state_store: StateStore,
        trypost_factory: Callable[[], TryPostClient] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self.worker = worker
        self.downloader = downloader
        self.uploader = uploader
        self.state_store = state_store
        self.trypost_factory = trypost_factory or (
            lambda: TryPostClient(config.trypost_base_url, config.trypost_api_key)
        )
        self.clock = clock

    # -- progress plumbing ---------------------------------------------------

    def _reporter(self, job: dict):
        lease_token = str(job.get("leaseToken") or "")
        job_id = str(job.get("id") or "")
        last_call = {"at": 0.0, "stage": ""}

        def report(stage: str, percent: int | None = None, detail: str | None = None) -> None:
            now = self.clock()
            stage_changed = stage != last_call["stage"]
            if (
                not stage_changed
                and percent is not None
                and now - last_call["at"] < self.config.progress_min_interval_sec
            ):
                return
            last_call["at"] = now
            last_call["stage"] = stage
            try:
                ok = self.worker.progress(job_id, lease_token, stage, percent, detail)
            except WorkerUnavailable:
                # A dropped heartbeat is not fatal; the next report (or the
                # lease genuinely expiring) decides the outcome.
                return
            if not ok:
                raise LeaseLost(f"Lease lost at stage {stage}")

        return report

    # -- main entry ------------------------------------------------------------

    def run_job(self, job: dict) -> str:
        job_id = str(job.get("id") or "")
        url = str(job.get("url") or "")
        r2_key = str(job.get("r2Key") or "")
        lease_token = str(job.get("leaseToken") or "")
        report = self._reporter(job)
        state = self.state_store.load(job_id)
        state.job_id = job_id
        state.r2_key = r2_key
        current_stage = "download"

        try:
            result = self._download_step(job, state, report, url)
            current_stage = "upload"
            self._upload_step(job, state, report, result)
            current_stage = "post"
            post_ids = self._post_step(job, state, report, result)

            completed = self.worker.complete(
                job_id,
                lease_token,
                {
                    "r2Key": r2_key,
                    "r2Size": result["sizeBytes"],
                    "durationSec": result["durationSec"],
                    "videoTitle": result["title"],
                    "trypostPostIds": post_ids,
                    "trypostMode": self.config.post_mode,
                },
            )
            if not completed:
                return "lease_lost"
            self._cleanup_file(state)
            return "done"
        except LeaseLost:
            return "lease_lost"
        except DownloadError as exc:
            self._handle_failure(job, lease_token, exc.stage, exc.message, exc.retryable, state)
            return "failed"
        except UploadError as exc:
            self._handle_failure(job, lease_token, "upload", exc.message, exc.retryable, state)
            return "failed"
        except JobFailure as exc:
            self._handle_failure(job, lease_token, exc.stage, exc.message, exc.retryable, state)
            return "failed"
        except WorkerUnavailable as exc:
            # Could not even report; leave the lease to expire and be retried.
            return f"worker_unavailable: {exc}"
        except Exception as exc:  # keep the poll loop alive on surprises
            self._handle_failure(
                job,
                lease_token,
                current_stage,
                f"Unexpected runner error: {exc}",
                True,
                state,
            )
            return "failed"

    # -- steps -------------------------------------------------------------------

    def _download_step(self, job: dict, state, report, url: str) -> dict:
        job_id = str(job.get("id") or "")
        if existing_file_matches(state.file_path, state.file_size) and state.title:
            report("download", 100, "Reusing the already-downloaded file.")
            return {
                "filePath": state.file_path,
                "title": state.title,
                "durationSec": state.duration_sec,
                "sizeBytes": state.file_size,
            }

        report("download", 0, "Downloading your video…")
        dest_dir = os.path.join(self.config.work_dir, job_id)
        result = self.downloader.download(
            url,
            dest_dir,
            on_progress=lambda percent: report("download", percent),
        )
        state.stage = "downloaded"
        state.file_path = result.file_path
        state.file_size = result.size_bytes
        state.file_sha256 = result.sha256
        state.title = result.title
        state.duration_sec = result.duration_sec
        state.width = result.width
        state.height = result.height
        self.state_store.save(state)
        report("download", 100)
        return {
            "filePath": result.file_path,
            "title": result.title,
            "duration_sec": result.duration_sec,
            "durationSec": result.duration_sec,
            "sizeBytes": result.size_bytes,
        }

    def _upload_step(self, job: dict, state, report, result: dict) -> None:
        job_id = str(job.get("id") or "")
        r2_key = str(job.get("r2Key") or state.r2_key)
        report("upload", 0, "Uploading the video to storage…")

        head = self.uploader.head(r2_key)
        if (
            head is not None
            and head["size"] == result["sizeBytes"]
            and head["metadata"].get("job-id") == job_id
        ):
            state.uploaded = True
            state.stage = "uploaded"
            self.state_store.save(state)
            report("upload", 100, "Already stored; reusing the stored copy.")
            return

        self.uploader.upload(
            result["filePath"],
            r2_key,
            job_id,
            on_progress=lambda percent: report("upload", percent),
        )
        state.uploaded = True
        state.stage = "uploaded"
        self.state_store.save(state)
        report("upload", 100)

    def _post_step(self, job: dict, state, report, result: dict) -> list[str]:
        if state.trypost.phase == "done" and state.trypost.post_ids:
            return list(state.trypost.post_ids)

        if not self.config.trypost_api_key:
            raise JobFailure(
                "post",
                "Runner is missing TRYPOST_API_KEY, so it cannot post to TryPost.",
                retryable=False,
            )

        report("post", 0, "Posting to TryPost…")
        client = self.trypost_factory()
        caption = resolve_caption(job.get("caption"), str(result.get("title") or state.title))
        destinations = self._resolve_destinations(client, caption, str(result.get("title") or state.title))
        if not destinations:
            raise JobFailure(
                "post",
                "No connected TryPost accounts accept video (check TARGET_ACCOUNT_IDS).",
                retryable=False,
            )

        # Reconcile first when a previous attempt may have posted already:
        # the batch outcome can be ambiguous (lost response), and re-posting
        # would duplicate it. The upload URL returned by POST /uploads is
        # the media URL on created posts, so it anchors the match.
        if state.trypost.phase == "started" and state.trypost.upload_url:
            found = client.find_posts_by_media_url(
                state.trypost.upload_url, len(destinations)
            )
            if len(found) >= len(destinations):
                post_ids = [str(p.get("id")) for p in found if p.get("id")]
                state.trypost = TryPostState(phase="done", upload_url=state.trypost.upload_url, post_ids=post_ids)
                self.state_store.save(state)
                return post_ids

        payload = self._upload_and_build_payload(client, state, result, caption, destinations)
        try:
            posts = client.create_posts_batch(payload)
        except TryPostError as exc:
            if self._is_expired_upload(exc) and state.trypost.upload_url:
                # Stored token aged out between attempts; re-upload once and
                # retry the batch with a fresh token.
                state.trypost = TryPostState(phase="none")
                self.state_store.save(state)
                payload = self._upload_and_build_payload(client, state, result, caption, destinations)
                posts = client.create_posts_batch(payload)
            else:
                raise JobFailure("post", self._trypost_message(exc), retryable=exc.retryable) from exc

        post_ids = [str(p.get("id")) for p in posts if p.get("id")]
        if not post_ids:
            raise JobFailure("post", "TryPost accepted the batch but returned no posts.", retryable=True)
        state.trypost = TryPostState(
            phase="done",
            upload_url=state.trypost.upload_url,
            post_ids=post_ids,
        )
        state.stage = "posted"
        self.state_store.save(state)
        report("post", 100)
        return post_ids

    def _upload_and_build_payload(self, client, state, result, caption, destinations) -> dict:
        upload = client.upload_media(str(result["filePath"]))
        upload_url = str(upload.get("url") or "")
        state.trypost = TryPostState(phase="started", upload_url=upload_url)
        self.state_store.save(state)
        return build_batch_payload(
            self.config.post_mode,
            caption,
            str(upload.get("upload_token") or ""),
            destinations,
        )

    def _resolve_destinations(self, client, caption: str, video_title: str) -> list[dict]:
        try:
            accounts = client.list_social_accounts()
        except TryPostError as exc:
            raise JobFailure("post", self._trypost_message(exc), retryable=exc.retryable) from exc

        wanted = set(self.config.target_account_ids)
        destinations: list[dict] = []
        for account in accounts:
            if str(account.get("status") or "") != "connected":
                continue
            account_id = str(account.get("id") or "")
            platform = str(account.get("platform") or "")
            if wanted and account_id not in wanted:
                continue
            if not wanted and platform not in PLATFORM_VIDEO_CONTENT_TYPE:
                continue

            tiktok_privacy = None
            if platform == "tiktok" and self.config.post_mode != "draft":
                tiktok_privacy = self._resolve_tiktok_privacy(client, account_id)
            destination = destination_for_account(
                account,
                caption,
                video_title,
                self.config.post_mode,
                tiktok_privacy=tiktok_privacy,
                discord_channel_id=self.config.discord_channel_id,
                pinterest_board_id=self.config.pinterest_board_id,
            )
            if destination is not None:
                destinations.append(destination)
        return destinations

    def _resolve_tiktok_privacy(self, client, account_id: str) -> str:
        configured = self.config.tiktok_privacy_level
        try:
            info = client.get_tiktok_creator_info(account_id)
        except TryPostError as exc:
            raise JobFailure("post", self._trypost_message(exc), retryable=exc.retryable) from exc
        return pick_tiktok_privacy(configured, info)

    # -- failure/cleanup ----------------------------------------------------------

    def _is_expired_upload(self, exc: TryPostError) -> bool:
        if exc.status != 422:
            return False
        text = (exc.message + " " + " ".join(str(v) for v in exc.errors.values())).lower()
        return "upload expired" in text or "upload_token" in text

    def _trypost_message(self, exc: TryPostError) -> str:
        detail = exc.message
        if exc.errors:
            flat = []
            for field, messages in exc.errors.items():
                if isinstance(messages, list):
                    flat.extend(str(m) for m in messages)
                else:
                    flat.append(str(messages))
            if flat:
                detail = f"{detail} ({'; '.join(flat)})"
        return self.config.redact(detail)[:1000]

    def _handle_failure(self, job, lease_token, stage, message, retryable, state) -> None:
        job_id = str(job.get("id") or "")
        clean_message = self.config.redact(str(message))[:1000]
        try:
            self.worker.fail(job_id, lease_token, stage, clean_message, retryable)
        except WorkerUnavailable:
            return
        if not retryable:
            self._cleanup_file(state)

    def _cleanup_file(self, state) -> None:
        if state.file_path:
            try:
                os.unlink(state.file_path)
            except OSError:
                pass
            state.file_path = ""
            state.file_size = 0
            self.state_store.save(state)
