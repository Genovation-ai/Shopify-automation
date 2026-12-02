"""Supervise the dashboard and scheduler in one always-on Railway service."""
import os
import signal
import subprocess
import sys
import time

from bootstrap_data import initialize_data_dir
from runtime_paths import CODE_DIR


def stop_children(children, timeout=20):
    for child in children:
        try:
            if os.name != "nt":
                # An exited group leader can still have live descendants.
                os.killpg(child.pid, signal.SIGTERM)
            elif child.poll() is None:
                child.terminate()
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive = False
        for child in children:
            child.poll()
            if os.name == "nt":
                alive = alive or child.poll() is None
            else:
                try:
                    os.killpg(child.pid, 0)
                    alive = True
                except ProcessLookupError:
                    pass
        if not alive:
            break
        time.sleep(.1)
    for child in children:
        try:
            if os.name != "nt":
                os.killpg(child.pid, signal.SIGKILL)
            elif child.poll() is None:
                child.kill()
        except ProcessLookupError:
            pass
        child.wait()


def main():
    if not os.getenv("DASHBOARD_PASSWORD", "").strip():
        raise ValueError("DASHBOARD_PASSWORD must be configured before startup.")
    try:
        port = int(os.getenv("PORT", "8501"))
    except ValueError:
        raise ValueError("PORT must be an integer.") from None
    if not 1 <= port <= 65535:
        raise ValueError("PORT must be between 1 and 65535.")
    initialize_data_dir()
    from zoneinfo import ZoneInfo
    ZoneInfo("America/Toronto")
    os.chdir(CODE_DIR)
    stopping = False
    def shutdown(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    commands = [
        [sys.executable, "-u", str(CODE_DIR / "automation_worker.py")],
        [sys.executable, "-m", "streamlit", "run", str(CODE_DIR / "dashboard.py"),
         "--server.address=0.0.0.0", f"--server.port={port}", "--server.headless=true", "--browser.gatherUsageStats=false"],
    ]
    children = []
    try:
        for command in commands:
            children.append(subprocess.Popen(command, cwd=CODE_DIR, start_new_session=(os.name != "nt")))
        while not stopping and all(child.poll() is None for child in children):
            time.sleep(.5)
        return 0 if stopping else 1
    finally:
        stop_children(children)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, RuntimeError, OSError) as error:
        raise SystemExit(f"STARTUP BLOCKED: {error}") from None
