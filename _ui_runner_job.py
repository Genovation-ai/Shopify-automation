import subprocess, sys
from pathlib import Path

folder = Path('C:\\Users\\Harsh\\Desktop\\tech-genius-price-agent\\tech-genius-price-agent')
models = []
log_path = Path('C:\\Users\\Harsh\\Desktop\\tech-genius-price-agent\\tech-genius-price-agent\\logs\\run_2026-11-20_03-33.log')

cmd = [sys.executable, "-u", str(folder / "scheduled_run.py"), "--approve-all"]
if False:
    cmd.append("--apply")
if True:
    cmd.append("--skip-catalog-refresh")
if models:
    cmd.append("--models")
    cmd.extend(models)

with open(log_path, "w", encoding="utf-8") as lf:
    lf.write(f"=== Starting UI Run at { '2026-11-20_03-33' } ===\n")
    lf.flush()
    proc = subprocess.Popen(cmd, cwd=str(folder), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        lf.write(line)
        lf.flush()
    proc.wait()
