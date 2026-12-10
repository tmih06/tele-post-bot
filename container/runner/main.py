"""Poll loop: claim jobs from the Worker and run them one at a time.

Outbound only: the runner listens on no ports. It is safe to run behind NAT
or on a home connection; docker compose restarts it after crashes/reboots.
Logs never include secrets, full source URLs (signed links can carry
tokens), or message bodies.
"""

from __future__ import annotations

import os
import shutil
import signal
import socket
import sys
import threading
import time
import urllib.parse
from typing import Callable

from .config import RunnerConfig
from .downloader import Downloader
from .jobrunner import JobRunner
from .state import StateStore
from .uploader import WorkerR2Uploader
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


_PARTIAL_MARKERS = (".part", ".ytdl", ".temp", ".normalized.mp4")


def _is_partial_name(name: str) -> bool:
    return any(marker in name for marker in _PARTIAL_MARKERS)


def sweep_work_dir(config: RunnerConfig) -> int:
    """Reclaim leaked work files on startup; returns dirs removed.

    - A job directory with no state file is an orphan (its state was
      cleaned up, or it crashed before saving): remove it whole.
    - In a job directory that still has state, remove partial artifacts
      (.part/.ytdl/.temp/.normalized) but keep the recorded download, which
      a retried job may legitimately reuse.
    """
    removed_dirs = 0
    if not os.path.isdir(config.work_dir):
        return 0
    store = StateStore(config.state_dir)
    for name in sorted(os.listdir(config.work_dir)):
        path = os.path.join(config.work_dir, name)
        if not os.path.isdir(path):
            try:
                os.unlink(path)
            except OSError:
                pass
            continue
        if not os.path.isfile(store.path_for(name)):
            shutil.rmtree(path, ignore_errors=True)
            removed_dirs += 1
            continue
        state = store.load(name)
        keep_name = ""
        if state.file_path and os.path.dirname(state.file_path) == path:
            keep_name = os.path.basename(state.file_path)
        for entry in sorted(os.listdir(path)):
            if entry == keep_name or not _is_partial_name(entry):
                continue
            entry_path = os.path.join(path, entry)
            if os.path.isfile(entry_path):
                try:
                    os.unlink(entry_path)
                except OSError:
                    pass
    return removed_dirs


def _heartbeat_loop(should_stop, interval_sec: float, touch=_touch_alive, sleep=time.sleep) -> None:
    """Touch the alive file periodically, including during long jobs."""
    while not should_stop():
        sleep(interval_sec)
        if should_stop():
            break
        touch()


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
        uploader=WorkerR2Uploader(config),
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
    # Keep /tmp/runner-alive fresh during long jobs too, not only between
    # poll iterations, so the healthcheck reflects a live process.
    heartbeat_stop = threading.Event()
    heartbeat = threading.Thread(
        target=_heartbeat_loop,
        args=(heartbeat_stop.is_set, 15.0),
        daemon=True,
    )
    heartbeat.start()
    try:
        return _poll_loop_inner(config, runner, stop, sleep, backoff)
    finally:
        heartbeat_stop.set()
        heartbeat.join(timeout=2.0)


def _poll_loop_inner(config, runner, stop, sleep, backoff) -> None:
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
    try:
        removed = sweep_work_dir(config)
        if removed:
            _log(f"startup sweep removed {removed} orphaned job dir(s)")
    except OSError as exc:
        _log(f"startup sweep failed ({exc.__class__.__name__}); continuing")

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
