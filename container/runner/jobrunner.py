"""Job orchestration: download -> R2 -> TryPost -> report, idempotent per step.

Every step checks durable state (local JSON state file, R2 HEAD, or TryPost
reconciliation by media URL) before doing work, so a retry after a lease
takeover, a worker timeout, or a runner restart resumes from the last known
good step instead of re-downloading needlessly or posting twice.
"""

from __future__ import annotations

import os
import re
import shutil
import threading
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

            complete_payload = {
                "r2Key": r2_key,
                "r2Size": result["sizeBytes"],
                "durationSec": result["durationSec"],
                "videoTitle": result["title"],
                "trypostPostIds": post_ids,
                "trypostMode": self.config.post_mode,
            }
            skipped_notes = list(state.trypost.skipped_notes)
            if skipped_notes:
                complete_payload["postNote"] = "; ".join(skipped_notes)
            completed = self.worker.complete(job_id, lease_token, complete_payload)
            if not completed:
                return "lease_lost"
            self._cleanup_job_dir(job_id, state)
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
        if (
            existing_file_matches(state.file_path, state.file_size, state.file_sha256)
            and state.title
        ):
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
        # Different bytes than a previous attempt recorded: any multipart
        # upload in flight belongs to the old file, so its id and part
        # etags must be dropped or the upload step would resume slices of
        # the wrong video.
        if state.file_sha256 and result.sha256 != state.file_sha256:
            state.upload_id = ""
            state.upload_part_size = 0
            state.uploaded_parts = {}
            state.uploaded = False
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
        lease_token = str(job.get("leaseToken") or "")
        size = int(result["sizeBytes"])
        file_path = str(result["filePath"])
        report("upload", 0, "Uploading the video to storage…")

        try:
            head = self.uploader.head(job_id, lease_token)
        except UploadError as exc:
            if exc.lease_lost:
                raise LeaseLost(f"Lease lost checking upload for job {job_id}") from exc
            raise
        if (
            head is not None
            and head["size"] == size
            and head["metadata"].get("job-id") == job_id
        ):
            state.uploaded = True
            state.stage = "uploaded"
            state.upload_id = ""
            state.uploaded_parts = {}
            self.state_store.save(state)
            report("upload", 100, "Already stored; reusing the stored copy.")
            return

        def _do_upload() -> None:
            # One restart is allowed when the Worker says the multipart
            # upload is unknown (aborted/expired): start fresh and redo
            # the parts. Every other error propagates for the next attempt,
            # which resumes from the persisted per-part etags.
            for attempt in range(2):
                upload_id, part_size = self.uploader.init_upload(
                    job_id, lease_token, size, state.upload_id
                )
                if upload_id != state.upload_id or part_size != state.upload_part_size:
                    state.uploaded_parts = {}
                state.upload_id = upload_id
                state.upload_part_size = part_size
                self.state_store.save(state)
                try:
                    total_parts = (size + part_size - 1) // part_size
                    for part_number in range(1, total_parts + 1):
                        key = str(part_number)
                        if key in state.uploaded_parts:
                            continue
                        offset = (part_number - 1) * part_size
                        length = min(part_size, size - offset)
                        etag = self.uploader.upload_part(
                            job_id,
                            lease_token,
                            upload_id,
                            part_number,
                            file_path,
                            offset,
                            length,
                        )
                        state.uploaded_parts[key] = etag
                        self.state_store.save(state)
                        if size > 0:
                            report("upload", min(100, (offset + length) * 100 // size))
                    parts = [
                        {"partNumber": n, "etag": state.uploaded_parts[str(n)]}
                        for n in range(1, total_parts + 1)
                    ]
                    self.uploader.complete_upload(job_id, lease_token, upload_id, parts)
                    return
                except UploadError as exc:
                    if exc.code != "unknown_upload" or attempt == 1:
                        raise
                    state.upload_id = ""
                    state.uploaded_parts = {}
                    state.upload_part_size = 0
                    self.state_store.save(state)

        try:
            self._with_heartbeat(report, "upload", _do_upload)
        except UploadError as exc:
            if exc.lease_lost:
                raise LeaseLost(f"Lease lost during upload for job {job_id}") from exc
            raise
        state.uploaded = True
        state.stage = "uploaded"
        state.upload_id = ""
        state.uploaded_parts = {}
        self.state_store.save(state)
        report("upload", 100)

    def _with_heartbeat(self, report, stage: str, operation) -> None:
        """Run operation while a heartbeat thread renews the lease.

        Part uploads can be sparse on slow links (one report per part), so
        without this a long upload could outlive the lease window between
        progress reports. A lost lease in the heartbeat thread is surfaced
        after the operation returns, before the next step starts.
        """
        lost: dict = {}
        stop = threading.Event()
        interval = max(0.05, float(self.config.progress_min_interval_sec))

        def _beat() -> None:
            while not stop.wait(interval):
                try:
                    report(stage, None)
                except LeaseLost as exc:
                    lost["exc"] = exc
                    return
                except Exception:
                    return

        thread = threading.Thread(target=_beat, daemon=True)
        thread.start()
        try:
            operation()
        finally:
            stop.set()
            thread.join(timeout=2.0)
        if "exc" in lost:
            raise lost["exc"]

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
        destinations, skipped_notes = self._resolve_destinations(
            client, caption, str(result.get("title") or state.title), result
        )
        if not destinations:
            detail = "No connected TryPost accounts accept video (check TARGET_ACCOUNT_IDS)."
            if skipped_notes:
                detail += " Skipped: " + "; ".join(skipped_notes)
            raise JobFailure("post", detail, retryable=False)

        # A previous attempt left the batch outcome ambiguous (lost
        # response, 5xx, or an expired-token 422). Reconcile per destination
        # before doing anything else; if the posts cannot be proven to
        # exist, fail instead of risking a duplicate batch. A fresh upload
        # is only ever started from phase "none", which definitive
        # pre-commit rejections reset to below.
        if state.trypost.phase == "started":
            post_ids, found_count, expected_count = self._reconcile(
                client, state, destinations, result
            )
            if expected_count > 0 and found_count >= expected_count and post_ids:
                self._finish_posting(state, post_ids, skipped_notes)
                report("post", 100)
                return post_ids
            raise JobFailure(
                "post",
                self._ambiguous_message(
                    f"TryPost batch outcome is unproven (found {found_count} of "
                    f"{expected_count} expected posts)."
                ),
                retryable=True,
            )

        payload = self._upload_and_build_payload(
            client, state, result, caption, destinations, skipped_notes
        )
        try:
            posts = client.create_posts_batch(payload)
        except TryPostError as exc:
            if exc.may_have_committed:
                # Network/5xx: the batch may have committed server-side.
                # Keep phase "started" so the next attempt reconciles
                # instead of reposting.
                raise JobFailure(
                    "post", self._ambiguous_message(self._trypost_message(exc)[:700]), retryable=True
                ) from exc
            if self._is_expired_upload(exc):
                # A spent/expired token can mean an earlier call with this
                # token committed. Reconcile first; never fresh-upload and
                # repost on this signal alone.
                post_ids, found_count, expected_count = self._reconcile(
                    client, state, destinations, result
                )
                if expected_count > 0 and found_count >= expected_count and post_ids:
                    self._finish_posting(state, post_ids, skipped_notes)
                    report("post", 100)
                    return post_ids
                raise JobFailure(
                    "post",
                    self._ambiguous_message(self._trypost_message(exc)[:700]),
                    retryable=True,
                ) from exc
            # Definitive pre-commit rejection (429/409 exhausted, other
            # 422s, 4xx): nothing was created, so a later attempt may
            # safely upload fresh.
            state.trypost = TryPostState(phase="none", skipped_notes=list(skipped_notes))
            self.state_store.save(state)
            raise JobFailure("post", self._trypost_message(exc), retryable=exc.retryable) from exc

        post_ids = [str(p.get("id")) for p in posts if p.get("id")]
        if not post_ids:
            raise JobFailure("post", "TryPost accepted the batch but returned no posts.", retryable=True)
        self._finish_posting(state, post_ids, skipped_notes)
        report("post", 100)
        return post_ids

    def _ambiguous_message(self, detail: str) -> str:
        return (
            f"{detail} TryPost may already have created this post; "
            "check TryPost before resending this video."
        )

    def _finish_posting(self, state, post_ids: list[str], skipped_notes: list[str]) -> None:
        previous = state.trypost
        state.trypost = TryPostState(
            phase="done",
            upload_url=previous.upload_url,
            post_ids=list(post_ids),
            upload_size=previous.upload_size,
            upload_filename=previous.upload_filename,
            destination_account_ids=list(previous.destination_account_ids),
            content=previous.content,
            batch_started_at=previous.batch_started_at,
            skipped_notes=list(previous.skipped_notes or skipped_notes),
        )
        state.stage = "posted"
        self.state_store.save(state)

    def _statuses_for_mode(self) -> tuple[str, ...]:
        return {
            "draft": ("draft",),
            "queue": ("scheduled", "pending_approval"),
            "now": ("publishing", "published"),
        }.get(self.config.post_mode, ("draft",))

    def _reconcile(self, client, state, destinations: list[dict], result: dict):
        """(ordered post ids, found count, expected count) for state batch."""
        trypost = state.trypost
        expected_ids = list(trypost.destination_account_ids) or [
            str(d.get("social_account_id") or "") for d in destinations
        ]
        expected_ids = [a for a in expected_ids if a]
        if not expected_ids:
            return [], 0, 0
        # States saved before the anchors existed have no batch start time
        # or recorded content. Without them an old post with the same
        # account and media size could be mistaken for this batch, so the
        # outcome is unprovable: callers fail with the check-TryPost
        # message instead of marking the job done or reposting.
        if not trypost.batch_started_at or not trypost.content:
            return [], 0, len(expected_ids)
        posts: list[dict] = []
        reconcile = getattr(client, "reconcile_batch_posts", None)
        if callable(reconcile):
            posts = (
                reconcile(
                    expected_account_ids=expected_ids,
                    upload_url=trypost.upload_url,
                    upload_size=int(
                        trypost.upload_size
                        or result.get("sizeBytes")
                        or state.file_size
                        or 0
                    ),
                    upload_filename=trypost.upload_filename,
                    content=trypost.content,
                    created_after=trypost.batch_started_at or None,
                    statuses=self._statuses_for_mode(),
                )
                or []
            )
        elif trypost.upload_url and callable(getattr(client, "find_posts_by_media_url", None)):
            posts = client.find_posts_by_media_url(trypost.upload_url, len(expected_ids)) or []
        posts = [p for p in posts if isinstance(p, dict) and p.get("id")]
        by_account: dict[str, str] = {}
        for post in posts:
            account = post.get("social_account")
            account_id = ""
            if isinstance(account, dict):
                account_id = str(account.get("id") or "")
            account_id = account_id or str(post.get("social_account_id") or "")
            if account_id and account_id in expected_ids and account_id not in by_account:
                by_account[account_id] = str(post["id"])
        if len(by_account) == len(expected_ids):
            return [by_account[a] for a in expected_ids], len(by_account), len(expected_ids)
        return [str(p["id"]) for p in posts], len(posts), len(expected_ids)

    def _upload_and_build_payload(self, client, state, result, caption, destinations, skipped_notes) -> dict:
        try:
            upload = client.upload_media(str(result["filePath"]))
        except TryPostError as exc:
            # No batch was started, so a later attempt may upload fresh.
            raise JobFailure("post", self._trypost_message(exc), retryable=exc.retryable) from exc
        upload_url = str(upload.get("url") or "")
        try:
            upload_size = int(upload.get("size") or 0)
        except (TypeError, ValueError):
            upload_size = 0
        upload_size = int(result.get("sizeBytes") or upload_size or 0)
        upload_filename = str(
            upload.get("original_filename")
            or os.path.basename(str(result.get("filePath") or ""))
            or "video.mp4"
        )
        # Record every reconciliation anchor BEFORE the batch call.
        state.trypost = TryPostState(
            phase="started",
            upload_url=upload_url,
            upload_size=upload_size,
            upload_filename=upload_filename,
            destination_account_ids=[
                str(d.get("social_account_id") or "") for d in destinations
            ],
            content=caption,
            batch_started_at=time.time(),
            skipped_notes=list(skipped_notes),
        )
        self.state_store.save(state)
        return build_batch_payload(
            self.config.post_mode,
            caption,
            str(upload.get("upload_token") or ""),
            destinations,
        )

    def _resolve_destinations(self, client, caption: str, video_title: str, result: dict):
        """(destinations, skipped_notes) with per-destination preflight.

        In queue/now modes one destination that TryPost would reject with
        422 (TikTok cannot post / video too long for the account, Discord
        without a channel, Pinterest without a board, Instagram caption
        over 5 hashtags) must not fail the whole batch: it is skipped and
        the note travels to the user's done reply. Drafts need none of
        these settings, so preflight only applies when publishing.
        """
        try:
            accounts = client.list_social_accounts()
        except TryPostError as exc:
            raise JobFailure("post", self._trypost_message(exc), retryable=exc.retryable) from exc

        publishing = self.config.post_mode != "draft"
        duration_sec = float(result.get("durationSec") or result.get("duration_sec") or 0)
        wanted = set(self.config.target_account_ids)
        destinations: list[dict] = []
        skipped_notes: list[str] = []
        for account in accounts:
            if str(account.get("status") or "") != "connected":
                continue
            account_id = str(account.get("id") or "")
            platform = str(account.get("platform") or "")
            if wanted and account_id not in wanted:
                continue
            if not wanted and platform not in PLATFORM_VIDEO_CONTENT_TYPE:
                continue

            if publishing and platform == "discord" and not self.config.discord_channel_id:
                skipped_notes.append(
                    "Discord destination skipped: DISCORD_CHANNEL_ID is not set."
                )
                continue
            if publishing and platform == "pinterest" and not self.config.pinterest_board_id:
                skipped_notes.append(
                    "Pinterest destination skipped: PINTEREST_BOARD_ID is not set."
                )
                continue

            tiktok_privacy = None
            if platform == "tiktok" and publishing:
                info = self._fetch_tiktok_creator_info(client, account_id)
                if info.get("can_post") is False:
                    skipped_notes.append(
                        "TikTok destination skipped: TikTok says this account cannot post right now."
                    )
                    continue
                max_duration = info.get("max_video_post_duration_sec")
                if (
                    isinstance(max_duration, (int, float))
                    and duration_sec > 0
                    and duration_sec > float(max_duration)
                ):
                    skipped_notes.append(
                        f"TikTok destination skipped: video is {int(duration_sec)}s but this "
                        f"TikTok account allows at most {int(max_duration)}s."
                    )
                    continue
                tiktok_privacy = pick_tiktok_privacy(
                    self.config.tiktok_privacy_level, info
                )
            destination = destination_for_account(
                account,
                caption,
                video_title,
                self.config.post_mode,
                tiktok_privacy=tiktok_privacy,
                discord_channel_id=self.config.discord_channel_id,
                pinterest_board_id=self.config.pinterest_board_id,
            )
            if destination is None:
                continue
            if publishing and platform in ("instagram", "instagram-facebook"):
                hashtag_count = len(re.findall(r"#\w+", str(destination.get("content") or "")))
                if hashtag_count > 5:
                    skipped_notes.append(
                        f"Instagram destination skipped: caption has {hashtag_count} hashtags "
                        "(Instagram allows at most 5)."
                    )
                    continue
            destinations.append(destination)
        return destinations, skipped_notes

    def _fetch_tiktok_creator_info(self, client, account_id: str) -> dict:
        try:
            return client.get_tiktok_creator_info(account_id)
        except TryPostError as exc:
            raise JobFailure("post", self._trypost_message(exc), retryable=exc.retryable) from exc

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
            result = self.worker.fail(job_id, lease_token, stage, clean_message, retryable)
        except WorkerUnavailable:
            return
        # The Worker's returned status is authoritative: a retryable error
        # on the last attempt still ends terminally ("failed"), and only a
        # "pending" (requeued) job may keep its files for the next attempt.
        if self._worker_failure_is_terminal(result, retryable):
            self._cleanup_job_dir(job_id, state)

    @staticmethod
    def _worker_failure_is_terminal(result, retryable: bool) -> bool:
        if isinstance(result, str):
            return result == "failed"
        if isinstance(result, dict):
            return result.get("status") == "failed"
        if result is True:
            # Legacy boolean clients: success means the fail was recorded;
            # terminal exactly when the error itself was not retryable.
            return not retryable
        return False

    def _cleanup_job_dir(self, job_id: str, state) -> None:
        effective_id = job_id or str(getattr(state, "job_id", "") or "")
        removed_file = str(getattr(state, "file_path", "") or "")
        if effective_id:
            job_dir = os.path.join(self.config.work_dir, effective_id)
            _remove_tree(job_dir)
        if removed_file:
            try:
                os.unlink(removed_file)
            except OSError:
                pass
        state.file_path = ""
        state.file_size = 0
        state.file_sha256 = ""
        state.upload_id = ""
        state.uploaded_parts = {}
        # The job will never run again from this state; drop the record so
        # the startup sweep can reclaim anything left behind.
        delete = getattr(self.state_store, "delete", None)
        if callable(delete):
            delete(effective_id or state.job_id)
        else:
            self.state_store.save(state)

    def _cleanup_file(self, state) -> None:
        self._cleanup_job_dir(str(getattr(state, "job_id", "") or ""), state)


def _remove_tree(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)
