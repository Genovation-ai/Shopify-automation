"""Start the protected Streamlit dashboard using Railway's PORT."""
import os
import sys

from bootstrap_data import initialize_data_dir
from runtime_paths import CODE_DIR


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
    os.chdir(CODE_DIR)
    command = [
        sys.executable, "-m", "streamlit", "run",
        str(CODE_DIR / "dashboard.py"),
        "--server.address=0.0.0.0",
        f"--server.port={port}",
        "--server.headless=true",
        "--browser.gatherUsageStats=false",
    ]
    os.execv(sys.executable, command)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError) as exc:
        raise SystemExit(f"STARTUP BLOCKED: {exc}") from None
