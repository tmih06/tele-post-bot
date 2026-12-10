"""Client for the Worker runner API (claim / progress / complete / fail)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request


class WorkerUnavailable(Exception):
    """The Worker could not be reached or answered an unexpected status."""


class WorkerClient:
    def __init__(self, base_url: str, runner_secret: str, timeout_sec: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.runner_secret = runner_secret
        self.timeout_sec = timeout_sec

    def _request(self, method: str, path: str, body: dict | None) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.runner_secret}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_sec) as response:
                raw = response.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw else {}
                return response.status, parsed if isinstance(parsed, dict) else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {}
            return exc.code, parsed if isinstance(parsed, dict) else {}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise WorkerUnavailable(str(exc)) from exc

    def claim(self, runner_id: str) -> dict | None:
        status, body = self._request("POST", "/runner/claim", {"runnerId": runner_id})
        if status != 200:
            raise WorkerUnavailable(f"claim returned HTTP {status}")
        job = body.get("job")
        return job if isinstance(job, dict) else None

    def progress(
        self,
        job_id: str,
        lease_token: str,
        stage: str,
        percent: int | None = None,
        detail: str | None = None,
    ) -> bool:
        status, _ = self._request(
            "POST",
            f"/runner/jobs/{job_id}/progress",
            {
                "leaseToken": lease_token,
                "stage": stage,
                "percent": percent,
                "detail": detail,
            },
        )
        # 409 means the lease was lost; network errors raise and the caller
        # treats a single failed heartbeat as non-fatal.
        return status == 200

    def complete(self, job_id: str, lease_token: str, payload: dict) -> bool:
        body = {"leaseToken": lease_token}
        body.update(payload)
        status, _ = self._request("POST", f"/runner/jobs/{job_id}/complete", body)
        return status == 200

    def fail(
        self,
        job_id: str,
        lease_token: str,
        stage: str,
        error: str,
        retryable: bool,
    ) -> str | bool:
        """Job status after failing ("pending"/"failed"), or True legacy.

        The runner needs the Worker's verdict, not just its own retryable
        flag: a retryable error on the final attempt is terminal there,
        and the local job files must be cleaned up in that case.
        """
        status, body = self._request(
            "POST",
            f"/runner/jobs/{job_id}/fail",
            {
                "leaseToken": lease_token,
                "stage": stage,
                "error": error,
                "retryable": retryable,
            },
        )
        if status == 200 and isinstance(body.get("status"), str):
            return body["status"]
        return status == 200
