"""Poll loop: claim jobs from the Worker and run them one at a time.

Outbound only: the runner listens on no ports. It is safe to run behind NAT
or on a home connection; docker compose restarts it after crashes/reboots.
Logs never include secrets, full source URLs (signed links can carry
tokens), or message bodies.
"""

from __future__ import annotations

import os
import signal
import socket
import sys
import time
import urllib.parse
from typing import Callable

from .config import RunnerConfig
from .downloader import Downloader
from .jobrunner import JobRunner
from .state import StateStore
from .uploader import R2Uploader
from .worker_client import WorkerClient, WorkerUnavailable

ALIVE_FILE = "/tmp/runner-alive"


def _log(message: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {message}", flush=True)


def _touch_alive() -> None:
    try:
        with open(ALIVE_FILE, "w", encoding="utf-8") as handle:
            handle.write(str(int(time.time())))
    except OSError:
        pass


def _host_of(url: str) -> str:
    try:
        return urllib.parse.urlparse(url).hostname or "unknown-host"
    except ValueError:
        return "unknown-host"


def build_runner(config: RunnerConfig) -> JobRunner:
    worker = WorkerClient(config.worker_base_url, config.runner_secret)
    return JobRunner(
        config=config,
        worker=worker,
        downloader=Downloader(config),
        uploader=R2Uploader(config),
        state_store=StateStore(config.state_dir),
    )


def poll_loop(
    config: RunnerConfig,
    runner: JobRunner,
    should_stop: Callable[[], bool] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    stop = should_stop or (lambda: False)
    backoff = 5.0
    _log(
        f"runner {config.runner_id} polling {config.worker_base_url} "
        f"(mode={config.post_mode}, host={socket.gethostname()})"
    )
    while not stop():
        _touch_alive()
        try:
            job = runner.worker.claim(config.runner_id)
        except WorkerUnavailable as exc:
            _log(f"claim failed ({exc.__class__.__name__}); backing off {backoff:.0f}s")
            sleep(backoff)
            backoff = min(60.0, backoff * 2)
            continue
        backoff = 5.0
        if job is None:
            sleep(config.poll_interval_sec)
            continue
        _log(f"claimed job {job.get('id')} from {_host_of(str(job.get('url') or ''))}")
        outcome = runner.run_job(job)
        _log(f"job {job.get('id')} finished: {outcome}")
        _touch_alive()


def main() -> int:
    try:
        config = RunnerConfig.from_env()
    except ValueError as exc:
        print(f"config error: {exc}", file=sys.stderr, flush=True)
        return 2

    os.makedirs(config.state_dir, exist_ok=True)
    os.makedirs(config.work_dir, exist_ok=True)

    stopping = {"flag": False}

    def _handle(signum, frame):  # noqa: ANN001 - signal handler signature
        stopping["flag"] = True

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)

    runner = build_runner(config)
    poll_loop(config, runner, should_stop=lambda: stopping["flag"])
    _log("runner stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
