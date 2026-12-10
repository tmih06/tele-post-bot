"""Per-job durable state for idempotent steps.

Stored as one JSON file per job inside the state volume. Each pipeline step
checks this state before doing work, and writes its outcome before the next
step starts, so a lease takeover or a process restart resumes instead of
repeating side effects:

- download: a recorded local file with a matching size is reused.
- R2 upload: a finished object that already exists with the job metadata
  is reused (checked through the Worker status endpoint, which also covers
  a different runner host); an in-progress multipart upload resumes from
  the recorded upload id and per-part etags.
- TryPost: once the batch call has started, its upload URL is recorded so a
  retry can reconcile against GET /posts instead of posting twice.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field


@dataclass
class TryPostState:
    # none: no batch in flight (safe to upload fresh).
    # started: a batch call may have committed; its outcome is ambiguous
    #   until reconciliation proves otherwise. Never re-post from here.
    # done: post_ids are recorded.
    phase: str = "none"
    upload_url: str = ""
    post_ids: list[str] = field(default_factory=list)
    # Reconciliation anchors, recorded before the batch call. TryPost copies
    # the media per destination (new url/path per post), so the upload URL
    # alone matches at most one post; size + original_filename, the
    # destination account, the content, and created-after carry the match.
    upload_size: int = 0
    upload_filename: str = ""
    destination_account_ids: list[str] = field(default_factory=list)
    content: str = ""
    batch_started_at: float = 0.0  # epoch seconds, wall clock
    skipped_notes: list[str] = field(default_factory=list)


@dataclass
class JobState:
    job_id: str
    stage: str = "new"
    file_path: str = ""
    file_size: int = 0
    file_sha256: str = ""
    title: str = ""
    duration_sec: float = 0.0
    width: int = 0
    height: int = 0
    r2_key: str = ""
    uploaded: bool = False
    # Worker-proxied R2 multipart upload progress (resumable per part).
    upload_id: str = ""
    upload_part_size: int = 0
    uploaded_parts: dict = field(default_factory=dict)
    trypost: TryPostState = field(default_factory=TryPostState)

    @classmethod
    def from_dict(cls, data: dict) -> "JobState":
        trypost_data = data.get("trypost") or {}
        return cls(
            job_id=str(data.get("job_id", "")),
            stage=str(data.get("stage", "new")),
            file_path=str(data.get("file_path", "")),
            file_size=int(data.get("file_size", 0) or 0),
            file_sha256=str(data.get("file_sha256", "")),
            title=str(data.get("title", "")),
            duration_sec=float(data.get("duration_sec", 0) or 0),
            width=int(data.get("width", 0) or 0),
            height=int(data.get("height", 0) or 0),
            r2_key=str(data.get("r2_key", "")),
            uploaded=bool(data.get("uploaded", False)),
            upload_id=str(data.get("upload_id", "")),
            upload_part_size=int(data.get("upload_part_size", 0) or 0),
            uploaded_parts={
                str(k): str(v)
                for k, v in (data.get("uploaded_parts") or {}).items()
            }
            if isinstance(data.get("uploaded_parts"), dict)
            else {},
            trypost=TryPostState(
                phase=str(trypost_data.get("phase", "none")),
                upload_url=str(trypost_data.get("upload_url", "")),
                post_ids=[str(p) for p in trypost_data.get("post_ids", [])],
                upload_size=int(trypost_data.get("upload_size", 0) or 0),
                upload_filename=str(trypost_data.get("upload_filename", "")),
                destination_account_ids=[
                    str(a) for a in trypost_data.get("destination_account_ids", [])
                ],
                content=str(trypost_data.get("content", "")),
                batch_started_at=float(trypost_data.get("batch_started_at", 0) or 0),
                skipped_notes=[str(s) for s in trypost_data.get("skipped_notes", [])],
            ),
        )

    def to_dict(self) -> dict:
        return asdict(self)


class StateStore:
    def __init__(self, state_dir: str):
        self.state_dir = state_dir

    def path_for(self, job_id: str) -> str:
        safe = "".join(ch for ch in job_id if ch.isalnum() or ch in "-_")
        return os.path.join(self.state_dir, f"{safe}.json")

    def load(self, job_id: str) -> JobState:
        path = self.path_for(job_id)
        try:
            with open(path, encoding="utf-8") as handle:
                return JobState.from_dict(json.load(handle))
        except (OSError, ValueError, TypeError):
            return JobState(job_id=job_id)

    def delete(self, job_id: str) -> None:
        try:
            os.unlink(self.path_for(job_id))
        except OSError:
            pass

    def save(self, state: JobState) -> None:
        os.makedirs(self.state_dir, exist_ok=True)
        path = self.path_for(state.job_id)
        fd, tmp_path = tempfile.mkstemp(dir=self.state_dir, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(state.to_dict(), handle, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
