"""Non-interactive twice-daily orchestrator for Amazon.ca + BestBuy.ca + 5% Grade Hierarchy -> Shopify."""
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
from bestbuy_auto import process_targets as run_bestbuy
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


def build_fallback_grade_proposals(group_targets, condition, grade_prices):
    """When BestBuy has 0 verified offers for Good or Fair, step down 5% per tier from Excellent/Good."""
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    proposals = []
    report = []

    for t in group_targets:
        key = (t["product_title"], t["storage"], t["color"])
        exc_info = get_fresh_grade_anchor(grade_prices, (key[0], key[1], key[2], "Excellent"))
        vg_info = get_fresh_grade_anchor(grade_prices, (key[0], key[1], key[2], "Very Good"))
        good_info = get_fresh_grade_anchor(grade_prices, (key[0], key[1], key[2], "Good"))

        est_price = None
        basis_note = ""
        ref_info = None

        if condition == "Good" and exc_info:
            exc_price = Decimal(exc_info["price"])
            vg_target = q2(exc_price * STEP_FACTOR)
            est_price = q2(vg_target * STEP_FACTOR)
            basis_note = f"{(1 - STEP_FACTOR) * 100:.1f}% below Very Good (Exc=${exc_price:.2f}; no BestBuy Good offer)"
            ref_info = exc_info
        elif condition == "Fair":
            if good_info:
                good_price = Decimal(good_info["price"])
                est_price = q2(good_price * STEP_FACTOR)
                basis_note = f"{(1 - STEP_FACTOR) * 100:.1f}% below Good (${good_price:.2f}; no BestBuy Fair offer)"
                ref_info = good_info
            elif vg_info:
                vg_price = Decimal(vg_info["price"])
                est_price = q2(q2(vg_price * STEP_FACTOR) * STEP_FACTOR)
                basis_note = f"Stepped down from Very Good (${vg_price:.2f})"
                ref_info = vg_info
            elif exc_info:
                exc_price = Decimal(exc_info["price"])
                est_price = q2(q2(q2(exc_price * STEP_FACTOR) * STEP_FACTOR) * STEP_FACTOR)
                basis_note = f"Stepped down from Excellent (${exc_price:.2f})"
                ref_info = exc_info

        if est_price is None or ref_info is None:
            continue

        variant = read_variant(t["variant_id"])
        validate_identity(variant, t["variant_id"], t["product_title"], t["storage"], t["color"], condition)
        current = Decimal(variant["price"])
        change = est_price - current
        action = "INCREASE" if change > 0 else "DECREASE" if change < 0 else "NO CHANGE"

        proposals.append(dict(
            prepared_at=now,
            offer_checked_at=oldest_grade_check(ref_info),
            model=t["product_title"],
            storage=t["storage"],
            color=t["color"],
            condition=condition,
            product_id=variant["product"]["id"],
            variant_id=t["variant_id"],
            current_shopify_price_cad=f"{current:.2f}",
            competitor_price_cad=f"{est_price:.2f}",
            discount_cad="0.00",
            proposed_price_cad=f"{est_price:.2f}",
            change_cad=f"{change:.2f}",
            action=action,
            seller=basis_note,
            source_url=ref_info["url"],
            status="PROPOSAL ONLY - NOT APPLIED",
            pricing_basis="ESTIMATED_GRADE_PRICE",
            source_color=t["color"],
            source_variant_id=ref_info["variant_id"],
            capped="1",
        ))
        print(
            f"[{condition.upper()} FALLBACK STEP-DOWN] {t['product_title']} {t['storage']} {t['color']}: "
            f"${current:.2f} -> ${est_price:.2f} CAD ({basis_note})",
            flush=True,
        )
        report.append(dict(
            model=t["product_title"], storage=t["storage"], color=t["color"],
            condition=condition, variant_id=t["variant_id"], status="PREVIEW",
            reason=basis_note, candidate_count=0, verified_count=1,
            proposed_price_cad=f"{est_price:.2f}", pricing_basis="ESTIMATED_GRADE_PRICE",
            source_color=t["color"], source_variant_id=ref_info["variant_id"],
        ))

    return proposals, report


def cap_proposals_below_upper_grades(proposals, condition, grade_prices):
    """Ensure Good and Fair never exceed higher condition grades (5% step-down per tier)."""
    modified = False
    for p in proposals:
        key = (p["model"], p["storage"], p["color"])
        proposed = Decimal(p["proposed_price_cad"])
        current = Decimal(p["current_shopify_price_cad"])
        exc_info = get_fresh_grade_anchor(grade_prices, (key[0], key[1], key[2], "Excellent"))
        vg_info = get_fresh_grade_anchor(grade_prices, (key[0], key[1], key[2], "Very Good"))
        good_info = get_fresh_grade_anchor(grade_prices, (key[0], key[1], key[2], "Good"))

        cap_price = None
        cap_note = ""

        if condition == "Good" and exc_info:
            exc_price = Decimal(exc_info["price"])
            vg_target = q2(exc_price * STEP_FACTOR)
            max_good = q2(vg_target * STEP_FACTOR)
            if proposed >= exc_price or proposed > max_good:
                cap_price = max_good
                cap_note = f"Capped -{(1 - STEP_FACTOR) * 100:.1f}% below Very Good (Exc=${exc_price:.2f})"
        elif condition == "Fair":
            if good_info:
                good_price = Decimal(good_info["price"])
                max_fair = q2(good_price * STEP_FACTOR)
                if proposed > max_fair:
                    cap_price = max_fair
                    cap_note = f"Capped -{(1 - STEP_FACTOR) * 100:.1f}% below Good (${good_price:.2f})"
            elif vg_info:
                vg_price = Decimal(vg_info["price"])
                max_fair = q2(q2(vg_price * STEP_FACTOR) * STEP_FACTOR)
                if proposed > max_fair:
                    cap_price = max_fair
                    cap_note = f"Capped below Very Good (${vg_price:.2f})"
            elif exc_info:
                exc_price = Decimal(exc_info["price"])
                max_fair = q2(q2(q2(exc_price * STEP_FACTOR) * STEP_FACTOR) * STEP_FACTOR)
                if proposed > max_fair:
                    cap_price = max_fair
                    cap_note = f"Capped below Excellent (${exc_price:.2f})"

        if cap_price is not None and cap_price != proposed:
            cap_anchor = (
                exc_info if condition == "Good"
                else (good_info or vg_info or exc_info)
            )
            source_checked_at = oldest_grade_check(
                cap_anchor,
                checked_at=p.get("offer_checked_at", ""),
            )
            change = cap_price - current
            action = "INCREASE" if change > 0 else "DECREASE" if change < 0 else "NO CHANGE"
            print(
                f"[{condition.upper()} CAP] {p['model']} {p['storage']} {p['color']}: "
                f"Competitor proposal ${proposed:.2f} -> capped at ${cap_price:.2f} CAD ({cap_note})",
                flush=True,
            )
            p["offer_checked_at"] = source_checked_at
            p["proposed_price_cad"] = f"{cap_price:.2f}"
            p["competitor_price_cad"] = f"{cap_price:.2f}"
            p["discount_cad"] = "0.00"
            p["change_cad"] = f"{change:.2f}"
            p["action"] = action
            p["seller"] = f"{p['seller']} ({cap_note})"
            p["pricing_basis"] = "ESTIMATED_GRADE_PRICE"
            p["source_color"] = p["color"]
            p["source_variant_id"] = p["variant_id"]
            p["capped"] = "1"
            modified = True

    return modified


def build_very_good_proposals(vg_targets, grade_prices):
    """Compute Very Good = (Good + Excellent) / 2, or 5% below Excellent when Good was inverted/capped."""
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    proposals = []
    report = []

    for t in vg_targets:
        key = (t["product_title"], t["storage"], t["color"])
        good_info = get_fresh_grade_anchor(grade_prices, (key[0], key[1], key[2], "Good"))
        exc_info = get_fresh_grade_anchor(grade_prices, (key[0], key[1], key[2], "Excellent"))

        if not good_info and not exc_info:
            reason = f"HOLD: Missing fresh Good & Excellent price for exact colour {t['color']}."
            print(f"[VERY GOOD HOLD] {t['product_title']} {t['storage']} {t['color']}: {reason}", flush=True)
            report.append(dict(
                model=t["product_title"], storage=t["storage"], color=t["color"],
                condition="Very Good", variant_id=t["variant_id"], status="HOLD",
                reason=reason, candidate_count=0, verified_count=0,
                proposed_price_cad="", pricing_basis="", source_color="", source_variant_id="",
            ))
            continue
        elif exc_info and not good_info:
            exc_price = Decimal(exc_info["price"])
            est_price = q2(exc_price * STEP_FACTOR)
            basis_note = f"{(1 - STEP_FACTOR) * 100:.1f}% below Excellent (${exc_price:.2f}); no Good offer"
            src_url = exc_info["url"]
            src_vid = exc_info["variant_id"]
        elif good_info and not exc_info:
            reason = f"HOLD: Missing fresh Excellent price for exact colour {t['color']}."
            print(f"[VERY GOOD HOLD] {t['product_title']} {t['storage']} {t['color']}: {reason}", flush=True)
            report.append(dict(
                model=t["product_title"], storage=t["storage"], color=t["color"],
                condition="Very Good", variant_id=t["variant_id"], status="HOLD",
                reason=reason, candidate_count=0, verified_count=0,
                proposed_price_cad="", pricing_basis="", source_color="", source_variant_id="",
            ))
            continue
        else:
            good_price = Decimal(good_info["price"])
            exc_price = Decimal(exc_info["price"])
            vg_cap = q2(exc_price * STEP_FACTOR)

            if good_info.get("capped") or good_price >= exc_price:
                est_price = vg_cap
                basis_note = f"{(1 - STEP_FACTOR) * 100:.1f}% below Excellent (${exc_price:.2f}); Good capped at ${good_price:.2f}"
            else:
                est_price = q2((good_price + exc_price) / Decimal("2"))
                if est_price > vg_cap:
                    est_price = vg_cap
                basis_note = f"Good=${good_price:.2f}; Excellent=${exc_price:.2f}"
            src_url = f"{good_info['url']} | {exc_info['url']}"
            src_vid = f"{good_info['variant_id']}|{exc_info['variant_id']}"

        variant = read_variant(t["variant_id"])
        validate_identity(variant, t["variant_id"], t["product_title"], t["storage"], t["color"], "Very Good")
        current = Decimal(variant["price"])
        change = est_price - current
        action = "INCREASE" if change > 0 else "DECREASE" if change < 0 else "NO CHANGE"

        proposals.append(dict(
            prepared_at=now,
            offer_checked_at=oldest_grade_check(exc_info, good_info),
            model=t["product_title"],
            storage=t["storage"],
            color=t["color"],
            condition="Very Good",
            product_id=variant["product"]["id"],
            variant_id=t["variant_id"],
            current_shopify_price_cad=f"{current:.2f}",
            competitor_price_cad=f"{est_price:.2f}",
            discount_cad="0.00",
            proposed_price_cad=f"{est_price:.2f}",
            change_cad=f"{change:.2f}",
            action=action,
            seller=basis_note,
            source_url=src_url,
            status="PROPOSAL ONLY - NOT APPLIED",
            pricing_basis="ESTIMATED_GRADE_PRICE",
            source_color=t["color"],
            source_variant_id=src_vid,
        ))
        print(
            f"[VERY GOOD ESTIMATED] {t['product_title']} {t['storage']} {t['color']}: "
            f"${current:.2f} -> ${est_price:.2f} CAD ({basis_note})",
            flush=True,
        )
        report.append(dict(
            model=t["product_title"], storage=t["storage"], color=t["color"],
            condition="Very Good", variant_id=t["variant_id"], status="PREVIEW",
            reason=basis_note, candidate_count=0, verified_count=2,
            proposed_price_cad=f"{est_price:.2f}", pricing_basis="ESTIMATED_GRADE_PRICE",
            source_color=t["color"], source_variant_id=src_vid,
        ))

    return proposals, report




def get_fresh_grade_anchor(grade_prices, key):
    from agent_support import fresh

    anchor = grade_prices.get(key)
    if not anchor:
        return None

    try:
        fresh(anchor["offer_checked_at"])
        price = Decimal(str(anchor["price"]))
        if not price.is_finite() or price <= 0:
            return None
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return None

    return anchor


def oldest_grade_check(*anchors, checked_at=None):
    from agent_support import fresh

    timestamps = [
        anchor["offer_checked_at"]
        for anchor in anchors if anchor is not None
    ]
    if checked_at is not None:
        timestamps.append(checked_at)

    if not timestamps:
        raise ValueError("HOLD: Missing source verification timestamp.")

    for timestamp in timestamps:
        fresh(timestamp)

    return min(timestamps, key=datetime.fromisoformat)


def record_grade_anchors(proposals, report, grade_prices, apply_changes):
    from agent_support import fresh
    from review_guard import capture_proposals
    capture_proposals(folder, proposals, report)

    accepted = (
        {"APPLIED_AND_VERIFIED", "ALREADY_CORRECT"}
        if apply_changes else {"PREVIEW", "ALREADY_CORRECT"}
    )
    statuses = {row["variant_id"]: row["status"] for row in report}

    for proposal in proposals:
        key = (
            proposal["model"], proposal["storage"],
            proposal["color"], proposal["condition"],
        )
        grade_prices.pop(key, None)

        if statuses.get(proposal["variant_id"]) not in accepted:
            continue

        checked_at = proposal.get("offer_checked_at", "")
        try:
            fresh(checked_at)
        except (ValueError, TypeError):
            continue

        grade_prices[key] = {
            "price": proposal["proposed_price_cad"],
            "url": proposal["source_url"],
            "variant_id": proposal["variant_id"],
            "capped": proposal.get("capped") == "1",
            "offer_checked_at": checked_at,
        }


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

    grade_order = {"Excellent": 0, "Good": 1, "Very Good": 2, "Fair": 3}
    groups = {}
    for t in targets:
        key = (t["product_title"], t["storage"], t["condition"])
        groups.setdefault(key, []).append(t)

    sorted_groups = sorted(groups.items(), key=lambda item: (item[0][0], item[0][1], grade_order.get(item[0][2], 9)))

    grade_prices = {}
    print(f"=== 2. Processing {len(targets)} variants across {len(sorted_groups)} groups ===", flush=True)

    for idx, ((model, storage, condition), group_targets) in enumerate(sorted_groups, 1):
        print(f"\n--- Group {idx}/{len(sorted_groups)}: {model} {storage} [{condition}] ({len(group_targets)} colours) ---", flush=True)
        write_rows(folder / "batch_targets.csv", group_targets, list(group_targets[0].keys()))

        if condition == "Very Good":
            vg_proposals, vg_report = build_very_good_proposals(group_targets, grade_prices)
            write_rows(folder / "batch_price_proposals.csv", vg_proposals, PROPOSAL_FIELDS)
            if vg_proposals:
                cmd = [sys.executable, "-u", str(CODE_DIR / "batch_update.py"), "--use-existing-proposals"]
                if args.apply:
                    cmd.append("--apply")
                subprocess.run(cmd, cwd=folder, check=True)
                updates = {r["variant_id"]: r for r in read_rows(folder / "batch_update_results.csv")}
                for r in vg_report:
                    if r["variant_id"] in updates:
                        r["status"] = updates[r["variant_id"]]["status"]
                        if updates[r["variant_id"]]["reason"]:
                            r["reason"] += f" | {updates[r['variant_id']]['reason']}"
            record_grade_anchors(
                vg_proposals, vg_report, grade_prices, args.apply
            )
            for r in vg_report:
                master_report[r["variant_id"]] = r
            write_rows(folder / "catalogue_report.csv", list(master_report.values()), REPORT_FIELDS)
            continue

        source = group_targets[0]["competitor_source"]
        if source == "Amazon.ca":
            offers = run_amazon(group_targets)
        elif source == "BestBuy.ca":
            offers = run_bestbuy(group_targets)
        else:
            continue

        write_rows(folder / "verified_offers.csv", offers, OFFER_FIELDS)
        capture_offers(folder, offers)

        # BESTBUY_ERROR_GUARD_V1
        if source == "BestBuy.ca":
            from bestbuy_safety import bestbuy_group_hold_reason
            hold_reason = bestbuy_group_hold_reason(group_targets, offers)
            if hold_reason:
                print(f"[BESTBUY GROUP HOLD] {hold_reason}", flush=True)
                group_rep = report_rows(group_targets, [], offers, [], [], "HOLD")
                for row in group_rep:
                    row["status"] = "HOLD"
                    row["reason"] = hold_reason
                    row["proposed_price_cad"] = ""
                    row["pricing_basis"] = ""
                    row["source_color"] = ""
                    row["source_variant_id"] = ""
                    master_report[row["variant_id"]] = row
                write_rows(folder / "catalogue_report.csv", list(master_report.values()), REPORT_FIELDS)
                continue

        if any(o["status"] == "VERIFIED" for o in offers):
            prop_res = subprocess.run([sys.executable, "-u", str(CODE_DIR / "batch_proposals.py")], cwd=folder, check=True)
            if prop_res.returncode == 0:
                proposals = read_rows(folder / "batch_price_proposals.csv")
                was_capped = cap_proposals_below_upper_grades(proposals, condition, grade_prices)
                if was_capped:
                    clean_proposals = [{k: p[k] for k in PROPOSAL_FIELDS} for p in proposals]
                    write_rows(folder / "batch_price_proposals.csv", clean_proposals, PROPOSAL_FIELDS)
                cmd = [sys.executable, "-u", str(CODE_DIR / "batch_update.py"), "--use-existing-proposals"]
                if args.apply:
                    cmd.append("--apply")
                subprocess.run(cmd, cwd=folder, check=True)
                updates = read_rows(folder / "batch_update_results.csv")
                state = "PREVIEW" if not args.apply else "HOLD"
                group_rep = report_rows(group_targets, [], offers, proposals, updates, state)
            else:
                proposals = []
                group_rep = report_rows(group_targets, [], offers, [], [], "HOLD")
        elif condition in ("Good", "Fair"):
            fb_proposals, fb_report = build_fallback_grade_proposals(group_targets, condition, grade_prices)
            if fb_proposals:
                clean_proposals = [{k: p[k] for k in PROPOSAL_FIELDS} for p in fb_proposals]
                write_rows(folder / "batch_price_proposals.csv", clean_proposals, PROPOSAL_FIELDS)
                cmd = [sys.executable, "-u", str(CODE_DIR / "batch_update.py"), "--use-existing-proposals"]
                if args.apply:
                    cmd.append("--apply")
                subprocess.run(cmd, cwd=folder, check=True)
                updates = {r["variant_id"]: r for r in read_rows(folder / "batch_update_results.csv")}
                for r in fb_report:
                    if r["variant_id"] in updates:
                        r["status"] = updates[r["variant_id"]]["status"]
                        if updates[r["variant_id"]]["reason"]:
                            r["reason"] += f" | {updates[r['variant_id']]['reason']}"
                proposals = fb_proposals
                group_rep = fb_report
            else:
                proposals = []
                group_rep = report_rows(group_targets, [], offers, [], [], "HOLD")
        else:
            proposals = []
            group_rep = report_rows(group_targets, [], offers, [], [], "HOLD")

        record_grade_anchors(
            proposals, group_rep, grade_prices, args.apply
        )

        for r in group_rep:
            master_report[r["variant_id"]] = r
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