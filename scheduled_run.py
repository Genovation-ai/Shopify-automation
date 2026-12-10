"""Non-interactive twice-daily orchestrator for Amazon.ca Excellent/Good/Acceptable + protected grade fallbacks -> Shopify."""
import argparse
import json
import subprocess
import sys
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from runtime_paths import CODE_DIR, get_data_dir

from agent_support import (
    REPORT_FIELDS,
    approve_targets,
    read_rows,
    report_rows,
    write_rows,
)
from amazon_auto import OFFER_FIELDS, process_targets as run_amazon
from batch_proposals import FIELDS as PROPOSAL_FIELDS, read_variant, validate_identity

folder = get_data_dir()
def get_step_factor() -> Decimal:
    from pricing_rules import load_step_factor
    return load_step_factor(folder / "pricing_config.json")

STEP_FACTOR = get_step_factor()


def q2(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def refresh_catalogue():
    for script in ("shopify_catalog.py", "catalog_check.py", "prepare_searches.py"):
        res = subprocess.run([sys.executable, "-u", str(CODE_DIR / script)], cwd=folder)
        if res.returncode != 0:
            raise RuntimeError(f"{script} failed with exit code {res.returncode}")


def load_master_report_map(all_targets):
    """Initialize current-run results without importing historical statuses."""
    master = {}

    for target in all_targets:
        vid = target["variant_id"]
        master[vid] = dict(
            model=target["product_title"],
            storage=target["storage"],
            color=target["color"],
            condition=target["condition"],
            variant_id=vid,
            status="NOT_PROCESSED",
            reason="Not evaluated in this run.",
            candidate_count=0,
            verified_count=0,
            proposed_price_cad="",
            pricing_basis="",
            source_color="",
            source_variant_id="",
        )

    return master


def _main_unlocked():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Apply price changes to Shopify.")
    parser.add_argument("--approve-all", action="store_true", help="Approve only the selected, unpinned catalogue targets before running.")
    parser.add_argument("--models", nargs="+", help="Optional filter for specific iPhone models.")
    parser.add_argument("--skip-catalog-refresh", action="store_true", help="Reuse existing competitor_searches.csv.")
    parser.add_argument("--storage", nargs="+", help="Filter storage sizes, e.g. 64GB.")
    parser.add_argument("--colors", nargs="+", help="Filter colours, e.g. Black.")
    args = parser.parse_args()
    from review_guard import begin_preview, finish_preview, capture_offers
    requested_apply = args.apply
    # Build and validate a whole preview before any live mutation.
    args.apply = False
    begin_preview(folder)

    if not args.skip_catalog_refresh:
        print("=== 1. Refreshing Shopify Catalogue ===", flush=True)
        refresh_catalogue()

    all_targets = read_rows(folder / "competitor_searches.csv")
    master_report = load_master_report_map(all_targets)

    pins_p = folder / "pinned_variants.json"
    pinned_ids = set(json.loads(pins_p.read_text(encoding="utf-8")).keys()) if pins_p.exists() else set()
    if pinned_ids:
        print(f"Skipping {len(pinned_ids)} pinned variant(s) from pinned_variants.json.", flush=True)
    targets = [t for t in all_targets if t["variant_id"] not in pinned_ids]
    if args.models:
        wanted = set(args.models)
        targets = [t for t in targets if t["product_title"] in wanted]

    if args.storage:
        wanted_storage = {
            "".join(value.split()).casefold() for value in args.storage
        }
        targets = [
            t for t in targets
            if "".join(t["storage"].split()).casefold() in wanted_storage
        ]

    if args.colors:
        wanted_colors = {value.strip().casefold() for value in args.colors}
        targets = [
            t for t in targets
            if t["color"].strip().casefold() in wanted_colors
        ]

    if not targets:
        raise SystemExit("HOLD: No eligible targets found in competitor_searches.csv.")

    # Publish an honest initial report before processing selected groups.
    write_rows(
        folder / "catalogue_report.csv",
        list(master_report.values()),
        REPORT_FIELDS,
    )

    if args.approve_all:
        approve_targets(folder, targets)
        print(f"Approved {len(targets)} selected eligible variants in approved_targets.json.", flush=True)

    from amazon_grade_policy import POLICY, build_group, valid_offer
    from pricing_rules import load_undercut, load_step_factor
    from review_guard import _ACTIVE, capture_proposals
    data = _ACTIVE[str(Path(folder).resolve())]
    data["pricing_policy"] = POLICY
    groups = {}
    for target in targets:
        groups.setdefault((target["product_title"], target["storage"], target["color"]), []).append(target)
    undercut = load_undercut(folder / "pricing_config.json")
    factor = load_step_factor(folder / "pricing_config.json")
    print(f"=== Amazon-only: {len(targets)} variants across {len(groups)} exact-colour groups ===", flush=True)
    for key, group in sorted(groups.items()):
        offers = {}; variants = {}
        try:
            grades = {t["condition"]: t for t in group}
            if len(grades) != len(group):
                raise ValueError("Duplicate catalogue grades.")
            # A pinned sibling blocks this whole group before any scraper requests.
            if any(t["variant_id"] in pinned_ids for t in all_targets
                   if (t["product_title"], t["storage"], t["color"]) == key):
                raise ValueError("Group contains a pinned sibling; prices unchanged.")
            excellent = grades.get("Excellent")
            anchor_ok = False
            if excellent:
                records = run_amazon([dict(excellent, competitor_source="Amazon.ca")])
                if len(records) != 1 or records[0]["shopify_variant_id"] != excellent["variant_id"]:
                    raise ValueError("Amazon returned an unexpected target set.")
                offers[excellent["variant_id"]] = records[0]
                anchor_ok = valid_offer(excellent, records[0], data["started_at"])
            if anchor_ok:
                for grade in ("Good", "Fair"):
                    target = grades.get(grade)
                    if target:
                        records = run_amazon([dict(target, competitor_source="Amazon.ca")])
                        if len(records) != 1 or records[0]["shopify_variant_id"] != target["variant_id"]:
                            raise ValueError("Amazon returned an unexpected target set.")
                        offers[target["variant_id"]] = records[0]
                for target in group:
                    variants[target["variant_id"]] = read_variant(target["variant_id"])
            proposals, reports = build_group(group, offers, variants, undercut, factor,
                                               data["started_at"], datetime.now().astimezone().isoformat(timespec="seconds"))
        except Exception as error:
            proposals = []
            reports = [dict(model=t["product_title"], storage=t["storage"], color=t["color"], condition=t["condition"],
                            variant_id=t["variant_id"], status="HOLD", reason="Price unchanged: "+str(error).splitlines()[0],
                            candidate_count=0, verified_count=0, proposed_price_cad="", pricing_basis="", source_color="", source_variant_id="") for t in group]
        capture_offers(folder, list(offers.values()))
        capture_proposals(folder, proposals, reports)
        for report in reports:
            master_report[report["variant_id"]] = report
            print(f"[AMAZON GROUP] {key} {report['condition']}: {report['status']} {report['reason']}", flush=True)
        write_rows(folder / "verified_offers.csv", list(data["offers"].values()), OFFER_FIELDS)
        write_rows(folder / "catalogue_report.csv", list(master_report.values()), REPORT_FIELDS)

    finish_preview(folder, master_report)
    if requested_apply:
        from review_guard import apply_review, read_snapshot
        preview = read_snapshot(folder)
        selections = [
            {"variant_id": vid, "price": p["proposed_price_cad"]}
            for vid, p in preview["proposals"].items()
            if preview["reports"][vid]["status"] == "PREVIEW" and p["action"] != "NO CHANGE"
        ]
        if selections:
            results = apply_review(folder, preview["run_id"], selections, already_locked=True)
            for result in results:
                print(f"[GUARDED APPLY] {result['variant_id']}: {result['status']} — {result['reason']}", flush=True)
            if any(row["status"] != "APPLIED_AND_VERIFIED" for row in results):
                raise SystemExit("Guarded application stopped. Review results and Shopify before retrying.")
        else:
            print("No accepted changes to apply.", flush=True)

    print(f"\n=== Run Finished at {datetime.now().astimezone().isoformat(timespec='seconds')} ===", flush=True)
    print(f"Summary saved to catalogue_report.csv ({len(master_report)} total variants) and price_update_log.jsonl.")


def main():
    from run_lock import RunAlreadyActive, exclusive_run

    try:
        import os
        from contextlib import nullcontext
        cycle_context = nullcontext() if os.getenv("AUTOMATION_CHILD") == "1" else exclusive_run(folder / ".automation-run.lock")
        with cycle_context, exclusive_run(folder / ".repricer.lock"):
            _main_unlocked()
    except RunAlreadyActive as exc:
        print(f"HOLD: {exc}", flush=True)
        raise SystemExit(75)


if __name__ == "__main__":
    main()