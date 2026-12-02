"""One persistent scheduler in the same Railway service and volume as the UI."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from automation_store import (ACTIVE, create_job, job_path, load_config, load_jobs,
                              next_slot, now_utc, scope_hash, slots)
from review_guard import atomic_json
from run_lock import exclusive_run
from runtime_paths import CODE_DIR, get_data_dir


def claim_due(folder, config, start, now):
    with exclusive_run(Path(folder) / ".schedule-config.lock"):
        busy = any(job["state"] in ACTIVE for job in load_jobs(folder, 1000))
        for job_id, due in slots(config, start, now):
            if not config["enabled"]:
                continue
            state, reason = "QUEUED", ""
            if now - due > timedelta(minutes=5):
                state, reason = "MISSED", "Service was unavailable beyond the 5-minute launch window; no catch-up update."
            elif busy:
                state, reason = "SKIPPED_BUSY", "Another automation cycle was queued or running."
            job = create_job(folder, job_id, config, "SCHEDULE", due, state, reason)
            if job and state == "QUEUED":
                busy = True


def run():
    folder = get_data_dir()
    stop = False
    def shutdown(*_):
        nonlocal stop
        stop = True
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    with exclusive_run(folder / ".scheduler.lock"):
        # The supervisor terminates old worker process groups before restart.
        for job in load_jobs(folder, 1000):
            if job["state"] == "RUNNING":
                job.update(state="INTERRUPTED", reason="Worker restarted. This run will not be retried automatically.", finished_at=now_utc().isoformat())
                atomic_json(job_path(folder, job["job_id"]), job)
        last = now_utc() - timedelta(minutes=5)
        heartbeat_path = folder / "automation_heartbeat.json"
        if heartbeat_path.exists():
            try:
                previous = datetime.fromisoformat(json.loads(heartbeat_path.read_text())["heartbeat_at"])
                last = max(previous, now_utc() - timedelta(days=2))
            except (ValueError, KeyError, TypeError):
                pass
        process = None
        active_job = None
        log_handle = None
        try:
            while not stop:
                now = now_utc()
                error = ""
                try:
                    config = load_config(folder)
                    claim_due(folder, config, last, now)
                    upcoming = next_slot(config, now)
                except Exception as exc:
                    config = None
                    upcoming = None
                    error = str(exc)
                last = now
                if process is not None and process.poll() is not None:
                    code = process.returncode
                    if code < 0:
                        raise RuntimeError("Automation runner terminated unexpectedly; restarting the worker group.")
                    progress_path = job_path(folder, active_job["job_id"]).with_suffix(".progress.json")
                    progress = json.loads(progress_path.read_text()) if progress_path.exists() else {}
                    active_job.update(state=progress.get("state", "FAILED"), summary=progress.get("summary", {}),
                                      reason=progress.get("reason", "Runner finished without a final status."),
                                      exit_code=code, finished_at=now.isoformat())
                    if active_job["state"] == "RUNNING":
                        active_job.update(state="FAILED", reason="Runner exited before recording completion.")
                    atomic_json(job_path(folder, active_job["job_id"]), active_job)
                    log_handle.close()
                    process = active_job = log_handle = None
                if process is None and config is not None:
                    queued = sorted([job for job in load_jobs(folder, 1000) if job["state"] == "QUEUED"], key=lambda job: job["created_at"])
                    if queued:
                        active_job = queued[0]
                        saved = active_job["config"]
                        config = load_config(folder)
                        if saved["mode"] == "AUTOMATIC" and saved.get("live_scope_hash") != scope_hash(saved):
                            active_job.update(state="BLOCKED", reason="Automatic selection has no live authorization.")
                            atomic_json(job_path(folder, active_job["job_id"]), active_job)
                            active_job = None
                        elif (active_job["origin"] == "SCHEDULE" and not config["enabled"]) or saved["effective_from"] != config["effective_from"]:
                            active_job.update(state="CANCELLED", reason="Schedule paused or changed before this cycle started.")
                            atomic_json(job_path(folder, active_job["job_id"]), active_job)
                            active_job = None
                        else:
                            active_job.update(state="RUNNING", started_at=now.isoformat())
                            atomic_json(job_path(folder, active_job["job_id"]), active_job)
                            logs = folder / "logs"
                            logs.mkdir(exist_ok=True)
                            path = logs / ("automation_" + active_job["job_id"] + ".log")
                            log_handle = path.open("a", encoding="utf-8")
                            active_job["log_name"] = path.name
                            atomic_json(job_path(folder, active_job["job_id"]), active_job)
                            process = subprocess.Popen([sys.executable, "-u", str(CODE_DIR / "automation_run.py"), active_job["job_id"]],
                                                       cwd=CODE_DIR, stdout=log_handle, stderr=subprocess.STDOUT)
                heartbeat = dict(heartbeat_at=now.isoformat(), worker_pid=os.getpid(), error=error,
                                 active_job=active_job["job_id"] if active_job else None,
                                 next_run=upcoming.isoformat() if upcoming else None)
                atomic_json(folder / "automation_heartbeat.json", heartbeat)
                time.sleep(2)
        finally:
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                active_job.update(state="INTERRUPTED", reason="Service stopped; this cycle will not be retried automatically.", finished_at=now_utc().isoformat())
                atomic_json(job_path(folder, active_job["job_id"]), active_job)
            if log_handle is not None:
                log_handle.close()


if __name__ == "__main__":
    run()
