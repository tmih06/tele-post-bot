"""R2 upload over the S3 API (the runner holds its own R2 credentials).

The object key is assigned by the Worker (`jobs/<jobId>/video.mp4`) and is
stable across retries, so re-uploads overwrite the same key instead of
accumulating copies. boto3 switches to multipart automatically for large
files. A HEAD check before upload lets a retry (or a different runner)
skip work that is already stored.
"""

from __future__ import annotations

import os
from typing import Callable

from .config import RunnerConfig


class UploadError(Exception):
    def __init__(self, message: str, retryable: bool = True):
        super().__init__(message)
        self.message = message
        self.retryable = retryable


class R2Uploader:
    def __init__(self, config: RunnerConfig, client=None):
        self.config = config
        self._client = client

    @property
    def client(self):
        if self._client is None:
            missing = [
                name
                for name, value in (
                    ("R2_ENDPOINT_URL", self.config.r2_endpoint_url),
                    ("R2_BUCKET", self.config.r2_bucket),
                    ("R2_ACCESS_KEY_ID", self.config.r2_access_key_id),
                    ("R2_SECRET_ACCESS_KEY", self.config.r2_secret_access_key),
                )
                if not value
            ]
            if missing:
                raise UploadError(
                    "Runner R2 settings are missing: " + ", ".join(missing),
                    retryable=False,
                )
            import boto3
            from botocore.config import Config

            self._client = boto3.client(
                "s3",
                endpoint_url=self.config.r2_endpoint_url,
                aws_access_key_id=self.config.r2_access_key_id,
                aws_secret_access_key=self.config.r2_secret_access_key,
                region_name="auto",
                # R2 does not need checksum-when-supported framing; keep
                # plain requests and let boto3 retry transient failures.
                config=Config(request_checksum_calculation="when_required"),
            )
        return self._client

    def head(self, key: str) -> dict | None:
        """Return {size, metadata} for an existing object, else None."""
        try:
            response = self.client.head_object(Bucket=self.config.r2_bucket, Key=key)
        except Exception as exc:  # botocore ClientError and friends
            status = getattr(exc, "response", {}).get("ResponseMetadata", {}).get("HTTPStatusCode")
            code = str(
                getattr(exc, "response", {})
                .get("Error", {})
                .get("Code", "")
            )
            if status == 404 or code in ("404", "NoSuchKey", "NotFound"):
                return None
            raise UploadError(f"Checking the stored video failed: {exc}", retryable=True) from exc
        metadata = {
            str(k).lower(): str(v) for k, v in (response.get("Metadata") or {}).items()
        }
        return {"size": int(response.get("ContentLength", 0) or 0), "metadata": metadata}

    def upload(
        self,
        file_path: str,
        key: str,
        job_id: str,
        on_progress: Callable[[int | None], None] | None = None,
    ) -> int:
        size = os.path.getsize(file_path)
        seen = {"bytes": 0}

        def _callback(bytes_transferred: int) -> None:
            seen["bytes"] = bytes_transferred
            if on_progress is not None and size > 0:
                on_progress(min(100, int(bytes_transferred * 100 / size)))

        try:
            self.client.upload_file(
                file_path,
                self.config.r2_bucket,
                key,
                ExtraArgs={
                    "ContentType": "video/mp4",
                    "Metadata": {"job-id": job_id},
                },
                Callback=_callback if on_progress is not None else None,
            )
        except Exception as exc:
            status = getattr(exc, "response", {}).get("ResponseMetadata", {}).get("HTTPStatusCode")
            retryable = status not in (401, 403)
            raise UploadError(
                self.config.redact(f"Upload to storage failed: {exc}"),
                retryable=retryable,
            ) from exc
        return size
