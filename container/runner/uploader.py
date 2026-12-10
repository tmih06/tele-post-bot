"""Video upload through the Worker into its R2 binding.

The runner holds no R2 credentials. It streams the file to the Worker in
parts (the Worker picks a part size well under the 100 MB Free-plan
request limit) authenticated with the runner bearer secret plus the job
lease token; the Worker writes each part into an R2 multipart upload on
the stable job key (`jobs/<jobId>/video.mp4`). Completed part numbers and
etags are persisted by the job runner between parts, so a restart resumes
the same multipart upload instead of starting over.
"""

from __future__ import annotations

import http.client
import json
import os
import urllib.parse
from typing import Callable

from .config import RunnerConfig


class UploadError(Exception):
    def __init__(
        self,
        message: str,
        retryable: bool = True,
        lease_lost: bool = False,
        code: str = "",
    ):
        super().__init__(message)
        self.message = message
        self.retryable = retryable
        self.lease_lost = lease_lost
        self.code = code


class _SliceReader:
    """File-like view of exactly `length` bytes from the current position."""

    def __init__(self, handle, length: int):
        self._handle = handle
        self._remaining = length

    def read(self, size: int = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        want = self._remaining if size is None or size < 0 else min(size, self._remaining)
        data = self._handle.read(want)
        self._remaining -= len(data)
        return data


class WorkerR2Uploader:
    def __init__(self, config: RunnerConfig, timeout_sec: float = 300.0):
        self.config = config
        self.timeout_sec = timeout_sec
        parsed = urllib.parse.urlparse(config.worker_base_url)
        self._scheme = parsed.scheme or "https"
        self._host = parsed.hostname or ""
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")

    def _connect(self) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return http.client.HTTPSConnection(
                self._host, self._port, timeout=self.timeout_sec
            )
        return http.client.HTTPConnection(
            self._host, self._port, timeout=self.timeout_sec
        )

    def _auth_headers(self, extra: dict | None = None) -> dict:
        headers = {
            "Authorization": f"Bearer {self.config.runner_secret}",
            "Accept": "application/json",
        }
        if extra:
            headers.update(extra)
        return headers

    @staticmethod
    def _parse_body(raw: bytes) -> dict:
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace") or "{}")
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _error(self, status: int, body: dict, what: str) -> UploadError:
        code = str(body.get("error") or "")
        detail = str(body.get("description") or body.get("message") or code or "")
        retryable = status in (408, 425, 429) or status >= 500
        if code == "unknown_upload":
            retryable = True
        return UploadError(
            self.config.redact(f"{what} failed (HTTP {status})" + (f": {detail}" if detail else "")),
            retryable=retryable,
            lease_lost=(status == 409 and code != "unknown_upload"),
            code=code,
        )

    def _request_json(
        self, method: str, path: str, body: dict | None = None, extra_headers: dict | None = None
    ) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = self._auth_headers(
            {**(extra_headers or {}), **({"Content-Type": "application/json"} if data is not None else {})}
        )
        connection = self._connect()
        try:
            connection.request(method, f"{self._base_path}{path}", body=data, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            status = response.status
        except (OSError, http.client.HTTPException) as exc:
            raise UploadError(
                self.config.redact(f"Upload via Worker failed: {exc}"), retryable=True
            ) from exc
        finally:
            connection.close()
        return status, self._parse_body(raw)

    def head(self, job_id: str, lease_token: str) -> dict | None:
        """{size, metadata} when the finished object already exists, else None."""
        path = f"/runner/jobs/{urllib.parse.quote(job_id, safe='')}/upload/status"
        status, body = self._request_json(
            "GET", path, extra_headers={"x-lease-token": lease_token}
        )
        if status != 200:
            raise self._error(status, body, "Checking the stored video")
        if not body.get("exists"):
            return None
        metadata = {
            str(k).lower(): str(v) for k, v in (body.get("metadata") or {}).items()
        }
        return {"size": int(body.get("size") or 0), "metadata": metadata}

    def init_upload(
        self, job_id: str, lease_token: str, size: int, upload_id: str = ""
    ) -> tuple[str, int]:
        path = f"/runner/jobs/{urllib.parse.quote(job_id, safe='')}/upload/init"
        status, body = self._request_json(
            "POST",
            path,
            {"leaseToken": lease_token, "size": size, "uploadId": upload_id},
        )
        if status != 200:
            raise self._error(status, body, "Starting the upload")
        new_upload_id = str(body.get("uploadId") or "")
        try:
            part_size = int(body.get("partSize") or 0)
        except (TypeError, ValueError):
            part_size = 0
        if not new_upload_id or part_size <= 0:
            raise UploadError("Worker returned an invalid upload init response.", retryable=True)
        return new_upload_id, part_size

    def upload_part(
        self,
        job_id: str,
        lease_token: str,
        upload_id: str,
        part_number: int,
        file_path: str,
        offset: int,
        length: int,
    ) -> str:
        path = (
            f"/runner/jobs/{urllib.parse.quote(job_id, safe='')}/upload/part"
            f"?partNumber={part_number}"
        )
        headers = self._auth_headers(
            {
                "x-lease-token": lease_token,
                "x-upload-id": upload_id,
                "Content-Type": "application/octet-stream",
                "Content-Length": str(length),
            }
        )
        connection = self._connect()
        try:
            with open(file_path, "rb") as handle:
                handle.seek(offset)
                connection.request(
                    "POST",
                    f"{self._base_path}{path}",
                    body=_SliceReader(handle, length),
                    headers=headers,
                    encode_chunked=False,
                )
                response = connection.getresponse()
                raw = response.read()
                status = response.status
        except (OSError, http.client.HTTPException) as exc:
            raise UploadError(
                self.config.redact(f"Uploading a video part failed: {exc}"), retryable=True
            ) from exc
        finally:
            connection.close()
        body = self._parse_body(raw)
        if status != 200:
            raise self._error(status, body, "Uploading a video part")
        etag = str(body.get("etag") or "")
        if not etag:
            raise UploadError("Worker did not return a part etag.", retryable=True)
        return etag

    def complete_upload(
        self,
        job_id: str,
        lease_token: str,
        upload_id: str,
        parts: list[dict],
    ) -> int:
        path = f"/runner/jobs/{urllib.parse.quote(job_id, safe='')}/upload/complete"
        status, body = self._request_json(
            "POST",
            path,
            {"leaseToken": lease_token, "uploadId": upload_id, "parts": parts},
        )
        if status != 200:
            raise self._error(status, body, "Finishing the upload")
        return int(body.get("size") or 0)


# Backwards-compatible name for existing wiring.
R2Uploader = WorkerR2Uploader
