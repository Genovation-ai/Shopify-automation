"""Read-only Shopify catalogue refresh for the dashboard. No repricing."""
from datetime import datetime, timezone
import subprocess
import sys

from agent_support import REPORT_FIELDS, read_rows, write_rows
from run_lock import exclusive_run
from runtime_paths import CODE_DIR, get_data_dir


def sync_catalogue():
    data_dir = get_data_dir()
    logs = data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    log_path = logs / f"catalogue_sync_{stamp}.log"
    with exclusive_run(data_dir / ".repricer.lock"):
        with log_path.open("w", encoding="utf-8") as log:
            log.write("Read-only catalogue sync. No competitor checks or price updates.\n")
            try:
                for name in ("shopify_catalog.py", "catalog_check.py", "prepare_searches.py"):
                    log.write(f"Starting {name}\n")
                    log.flush()
                    subprocess.run(
                        [sys.executable, "-u", str(CODE_DIR / name)],
                        cwd=data_dir, stdout=log, stderr=subprocess.STDOUT,
                        check=True, timeout=300,
                    )
                targets = read_rows(data_dir / "competitor_searches.csv")
                required = {"variant_id", "product_title", "storage", "color", "condition"}
                if not targets or any(not required.issubset(t) for t in targets):
                    raise ValueError("Catalogue is empty or missing required columns.")
                ids = [t["variant_id"] for t in targets]
                if any(not v for v in ids) or len(set(ids)) != len(ids):
                    raise ValueError("Catalogue contains missing or duplicate variant IDs.")
                report_path = data_dir / "catalogue_report.csv"
                if not read_rows(report_path):
                    baseline = []
                    for target in targets:
                        row = {field: "" for field in REPORT_FIELDS}
                        row.update(
                            model=target["product_title"], storage=target["storage"],
                            color=target["color"], condition=target["condition"],
                            variant_id=target["variant_id"], status="NOT_PROCESSED",
                            reason="Catalogue synced; competitor prices not checked yet.",
                            candidate_count=0, verified_count=0,
                        )
                        baseline.append(row)
                    write_rows(report_path, baseline, REPORT_FIELDS)
                log.write(f"SUCCESS: {len(targets)} variants synced. No prices changed.\n")
                return len(targets), log_path
            except Exception as error:
                log.write(f"FAILED: {type(error).__name__}: {error}\n")
                raise RuntimeError(
                    f"Catalogue sync failed. See {log_path.name} in the data folder's logs. "
                    "No pricing run was started."
                ) from error
