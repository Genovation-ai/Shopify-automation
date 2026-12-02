"""Refresh once, then process whole grade groups with independent fresh previews."""
from collections import Counter
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

from agent_support import REPORT_FIELDS, read_rows, write_rows
from automation_store import job_path, now_utc, scope_hash, selected_groups, validate
from review_guard import apply_review, atomic_json, read_snapshot
from run_lock import exclusive_run
from runtime_paths import CODE_DIR, get_data_dir


def run_cycle(folder, job_id, execute=None, apply=None):
    folder = Path(folder)
    path = job_path(folder, job_id)
    progress_path = path.with_suffix(".progress.json")
    stop_path = path.with_suffix(".stop")
    job = json.loads(path.read_text(encoding="utf-8"))
    config = validate(job["config"])
    if config["mode"] == "AUTOMATIC" and config.get("live_scope_hash") != scope_hash(config):
        raise ValueError("Automatic cycle has no authorization for its saved scope.")
    aggregate = {}
    owned_snapshot = None
    current_ids = set()
    progress = dict(state="RUNNING", job_id=job_id, completed_groups=0, total_groups=0,
                    summary={}, reason="Refreshing Shopify catalogue.")
    child = None
    stopping = False
    def terminate(*_):
        nonlocal stopping
        stopping = True
        if child is not None and child.poll() is None:
            child.terminate()

    def publish(**changes):
        progress.update(changes, updated_at=now_utc().isoformat())
        progress["summary"] = dict(Counter(row["status"] for row in aggregate.values()))
        atomic_json(progress_path, progress)

    def launch(command):
        nonlocal child
        if execute is not None:
            return execute(command)
        env = dict(os.environ, AUTOMATION_CHILD="1", AUTOMATION_JOB_ID=job_id)
        child = subprocess.Popen(command, cwd=CODE_DIR, env=env)
        try:
            return child.wait()
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            child = None

    # Tests pass an executor and do not install process signal handlers.
    if execute is None:
        signal.signal(signal.SIGTERM, terminate)
        signal.signal(signal.SIGINT, terminate)
    try:
        with exclusive_run(folder / ".automation-run.lock"):
            publish()
            # Serial catalogue refresh under the same lock as UI sync and repricing.
            with exclusive_run(folder / ".repricer.lock"):
                for script in ("shopify_catalog.py", "catalog_check.py", "prepare_searches.py"):
                    if stopping or stop_path.exists():
                        publish(state="CANCELLED", reason="Stopped before pricing began.")
                        return 0
                    code = launch([sys.executable, "-u", str(CODE_DIR / script)])
                    if code != 0:
                        raise RuntimeError(f"Catalogue stage {script} failed with exit code {code}.")
            catalogue = read_rows(folder / "competitor_searches.csv")
            groups = selected_groups(folder, config)
            if not groups:
                raise ValueError("No unpinned complete grade groups match the saved selection.")
            for target in catalogue:
                aggregate[target["variant_id"]] = dict(model=target["product_title"], storage=target["storage"],
                    color=target["color"], condition=target["condition"], variant_id=target["variant_id"],
                    status="NOT_PROCESSED", reason="Not processed in this automation cycle.",
                    candidate_count=0, verified_count=0, proposed_price_cad="", pricing_basis="", source_color="", source_variant_id="")
            publish(total_groups=len(groups))
            for index, group in enumerate(groups, 1):
                if stopping or stop_path.exists():
                    publish(state="CANCELLED", reason="Stopped after the current grade group. Verified earlier updates remain recorded.")
                    return 0
                target = group[0]
                label = f"{target['product_title']} {target['storage']} {target['color']}"
                publish(reason=f"Group {index}/{len(groups)}: {label}")
                print(f"[AUTOMATION GROUP {index}/{len(groups)}] {label}", flush=True)
                owned_snapshot = None
                current_ids = {t["variant_id"] for t in group}
                before = None
                try:
                    before = read_snapshot(folder)["run_id"]
                except FileNotFoundError:
                    pass
                command = [sys.executable, "-u", str(CODE_DIR / "scheduled_run.py"), "--approve-all", "--skip-catalog-refresh",
                           "--models", target["product_title"], "--storage", target["storage"], "--colors", target["color"]]
                code = launch(command)
                if stopping:
                    publish(state="INTERRUPTED", reason="Service stopped during a group. Check its audit history before a new run.")
                    return 1
                snapshot = read_snapshot(folder)
                if code != 0 or snapshot["run_id"] == before or snapshot["state"] != "COMPLETE":
                    raise RuntimeError(f"Group {label} did not produce a completed new preview (exit {code}).")
                if snapshot.get("automation_job_id") != job_id:
                    raise ValueError("Preview does not belong to this automation cycle.")
                owned_snapshot = snapshot["run_id"]
                group_reason = ""
                if config["mode"] == "AUTOMATIC":
                    selections = [dict(variant_id=vid, price=p["proposed_price_cad"])
                                  for vid, p in snapshot["proposals"].items()
                                  if snapshot["reports"].get(vid, {}).get("status") == "PREVIEW" and p["action"] != "NO CHANGE"]
                    if selections:
                        try:
                            with exclusive_run(folder / ".repricer.lock"):
                                results = (apply or apply_review)(folder, snapshot["run_id"], selections, already_locked=True)
                        except Exception as error:
                            current = read_snapshot(folder, snapshot["run_id"])
                            if current["state"] != "COMPLETE":
                                raise RuntimeError("Application state is uncertain; cycle stopped. " + str(error)) from error
                            group_reason = "Group held before any update: " + str(error)
                        else:
                            if any(row["status"] != "APPLIED_AND_VERIFIED" for row in results):
                                raise RuntimeError("A Shopify update was rejected or unconfirmed. Cycle stopped; inspect application results.")
                rows = read_rows(folder / "catalogue_report.csv")
                ids = {t["variant_id"] for t in group}
                for row in rows:
                    if row["variant_id"] in ids:
                        if group_reason:
                            row.update(status="HOLD", reason=group_reason, proposed_price_cad="")
                        aggregate[row["variant_id"]] = row
                write_rows(folder / "catalogue_report.csv", list(aggregate.values()), REPORT_FIELDS)
                publish(completed_groups=index)
            issues = any(row["status"] in {"HOLD", "ERROR", "NO_CANDIDATE", "HOLD_APPROVAL"} for row in aggregate.values())
            publish(state="COMPLETED_WITH_HOLDS" if issues else "SUCCESS", reason="Cycle completed. Review held groups separately." if issues else "Cycle completed successfully.")
            return 0
    except Exception as error:
        # Preserve any final confirmed/unconfirmed rows from the failing group too.
        if aggregate:
            if owned_snapshot:
                for row in read_rows(folder / "catalogue_report.csv"):
                    if row.get("status") != "NOT_PROCESSED" and row.get("variant_id") in current_ids:
                        aggregate[row["variant_id"]] = row
            else:
                for vid in current_ids:
                    aggregate[vid].update(status="ERROR", reason="Group failed before producing a completed preview.")
            write_rows(folder / "catalogue_report.csv", list(aggregate.values()), REPORT_FIELDS)
        publish(state="FAILED", reason=str(error))
        print(f"[AUTOMATION FAILED] {error}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(run_cycle(get_data_dir(), sys.argv[1]))
