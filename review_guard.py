"""Durable previews and guarded application. Importing this module makes no requests."""
from collections import defaultdict
from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4

from agent_support import (ALL_CONDITIONS, REPORT_FIELDS, approval_records,
                           choose_offer, fresh, is_approved, read_rows, write_rows)
from pricing_rules import load_undercut, load_step_factor
from run_lock import exclusive_run

SNAPSHOT = "review_preview.json"
EXPECTED_STORE = "shop-techgenius.myshopify.com"
ORDER = {"Excellent": 0, "Good": 1, "Very Good": 2, "Fair": 3}
GRADE_ORDER = {"Excellent": 0, "Very Good": 1, "Good": 2, "Fair": 3}
_ACTIVE = {}
URLS = {
    "Amazon.ca": r"https://www\.amazon\.ca/dp/[A-Z0-9]{10}",
    "BestBuy.ca": r"https://www\.bestbuy\.ca/en-ca/product/[a-zA-Z0-9-]+/\d{7,10}",
}


class UpdateRejected(ValueError):
    """Shopify explicitly rejected the whole product mutation."""


def atomic_json(path, data):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.stem + "_", suffix=".tmp", delete=False) as file:
            temporary = Path(file.name)
            json.dump(data, file, indent=2, sort_keys=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def read_snapshot(folder, run_id=None):
    path = Path(folder) / SNAPSHOT
    if run_id is not None:
        if not re.fullmatch(r"[a-f0-9]{32}", run_id):
            raise ValueError("Invalid saved preview ID.")
        archive = Path(folder) / "review_previews" / (run_id + ".json")
        if archive.exists():
            path = archive
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1:
        raise ValueError("Unsupported preview snapshot. Run a new preview.")
    return data


def save_snapshot(folder, data):
    directory = Path(folder) / "review_previews"
    directory.mkdir(parents=True, exist_ok=True)
    atomic_json(directory / (data["run_id"] + ".json"), data)
    try:
        latest = read_snapshot(folder)
    except FileNotFoundError:
        latest = {}
    if latest.get("run_id") in {None, data["run_id"]}:
        atomic_json(Path(folder) / SNAPSHOT, data)


def list_previews(folder, limit=500):
    paths = sorted((Path(folder) / "review_previews").glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    result = []
    for path in paths[:limit]:
        try:
            data = read_snapshot(folder, path.stem)
            proposals = list(data["proposals"].values())
            label = " / ".join(proposals[0][key] for key in ("model", "storage", "color")) if proposals else "No accepted proposals"
            result.append((data["run_id"], f"{data.get('finished_at', '')} · {label} · {data['state']}"))
        except (ValueError, OSError, KeyError):
            continue
    return result


def config_digest(folder):
    path = Path(folder) / "pricing_config.json"
    load_undercut(path)
    load_step_factor(path)
    from amazon_grade_policy import POLICY
    return hashlib.sha256(POLICY.encode() + b"\0" + path.read_bytes()).hexdigest()


def begin_preview(folder):
    data = dict(schema_version=1, run_id=uuid4().hex, state="RUNNING",
                started_at=datetime.now(timezone.utc).isoformat(),
                config_digest=config_digest(folder), offers={}, proposals={}, reports={},
                automation_job_id=os.getenv("AUTOMATION_JOB_ID"))
    atomic_json(Path(folder) / SNAPSHOT, data)
    _ACTIVE[str(Path(folder).resolve())] = data


def capture_offers(folder, offers):
    data = _ACTIVE[str(Path(folder).resolve())]
    if data["state"] != "RUNNING":
        raise ValueError("Preview snapshot is not running.")
    for offer in offers:
        vid = offer["shopify_variant_id"]
        if vid in data["offers"]:
            raise ValueError("Duplicate source variant in preview snapshot.")
        data["offers"][vid] = dict(offer)


def capture_proposals(folder, proposals, reports):
    data = _ACTIVE[str(Path(folder).resolve())]
    for row in reports:
        data["reports"][row["variant_id"]] = dict(row)
    for proposal in proposals:
        vid = proposal["variant_id"]
        if vid in data["proposals"]:
            raise ValueError("Duplicate proposal in preview snapshot.")
        if data["reports"].get(vid, {}).get("status") in {"PREVIEW", "ALREADY_CORRECT"}:
            data["proposals"][vid] = dict(proposal)


def finish_preview(folder, reports):
    data = _ACTIVE[str(Path(folder).resolve())]
    if data["config_digest"] != config_digest(folder):
        raise ValueError("Pricing settings changed during the run. Run a new preview.")
    data.update(state="COMPLETE", reports={vid: row for vid, row in reports.items() if row["status"] != "NOT_PROCESSED"},
                finished_at=datetime.now(timezone.utc).isoformat())
    save_snapshot(folder, data)
    _ACTIVE.pop(str(Path(folder).resolve()), None)


def money(value, zero=False):
    result = Decimal(str(value))
    if not result.is_finite() or result < 0 or (not zero and result == 0) or result != result.quantize(Decimal(".01")):
        raise ValueError("Invalid CAD amount in preview.")
    return result


def q2(value):
    return value.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)


def identity(row):
    return row["model"], row["storage"], row["color"], row["condition"]


def target_identity(row):
    return row["product_title"], row["storage"], row["color"], row["condition"]


def recalculate(data, folder, catalogue):
    """Rebuild expected amounts from saved raw offers, never from derived competitor fields."""
    from amazon_grade_policy import POLICY
    if data.get("pricing_policy") == POLICY:
        return recalculate_amazon(data, folder, catalogue)
    undercut = load_undercut(Path(folder) / "pricing_config.json")
    factor = load_step_factor(Path(folder) / "pricing_config.json")
    offers = data["offers"]
    for vid, offer in offers.items():
        target = catalogue.get(vid)
        if target is None or offer["shopify_variant_id"] != vid or identity(offer) != target_identity(target):
            raise ValueError("Source offer identity changed. Run a new preview.")
        if offer["status"] != "VERIFIED":
            continue
        fresh(offer["checked_at"])
        expected_store = "Amazon.ca" if offer["condition"] == "Excellent" else "BestBuy.ca"
        if (offer["condition"] not in {"Excellent", "Good", "Fair"}
                or offer.get("store") != expected_store
                or not re.fullmatch(URLS[expected_store], offer.get("source_url", ""))
                or not offer.get("seller", "").strip() or not offer.get("product_title", "").strip()
                or money(offer["price_cad"]) <= undercut):
            raise ValueError("Invalid verified offer evidence.")
    calculated = {}
    for vid, proposal in sorted(data["proposals"].items(), key=lambda item: ORDER[item[1]["condition"]]):
        target = catalogue.get(vid)
        if target is None or proposal["variant_id"] != vid or identity(proposal) != target_identity(target):
            raise ValueError("Proposal identity changed. Run a new preview.")
        if data["reports"].get(vid, {}).get("status") not in {"PREVIEW", "ALREADY_CORRECT"}:
            raise ValueError("Proposal was not accepted by its preview run.")
        fresh(proposal["offer_checked_at"])
        key = identity(proposal)[:3]
        condition = proposal["condition"]
        exc = calculated.get((*key, "Excellent"))
        good = calculated.get((*key, "Good"))
        vg = calculated.get((*key, "Very Good"))
        anchor = None
        chosen = None
        capped = False
        checked = []
        if condition == "Very Good":
            if not exc:
                raise ValueError("Very Good lacks its fresh Excellent anchor.")
            price = q2(exc["price"] * factor)
            if good and not good["capped"] and good["price"] < exc["price"]:
                price = min(q2((good["price"] + exc["price"]) / 2), price)
            checked = [exc["checked"]] + ([good["checked"]] if good else [])
        else:
            group_offers = [offer for offer in offers.values() if
                            (offer["model"], offer["storage"], offer["condition"]) ==
                            (proposal["model"], proposal["storage"], condition)]
            if condition in {"Good", "Fair"} and any(o["status"] not in {"VERIFIED", "NO_MATCH"} for o in group_offers):
                raise ValueError("Best Buy verification failed; fallback is blocked.")
            chosen = choose_offer(target, group_offers)
            if chosen:
                source, basis = chosen
                price = money(source["price_cad"]) - undercut
                checked = [source["checked_at"]]
            elif condition in {"Good", "Fair"} and group_offers and all(o["status"] == "NO_MATCH" for o in group_offers):
                if condition == "Good" and exc:
                    anchor, steps = exc, 2
                elif condition == "Fair" and (good or vg or exc):
                    anchor = good or vg or exc
                    steps = 1 if good else 2 if vg else 3
                else:
                    raise ValueError("Missing fallback anchor.")
                price = anchor["price"]
                for _ in range(steps):
                    price = q2(price * factor)
                checked = [anchor["checked"]]
                capped = True
            else:
                raise ValueError("No verified offer or eligible fallback evidence.")
            cap_anchor = exc if condition == "Good" else (good or vg or exc) if condition == "Fair" else None
            if chosen and cap_anchor:
                steps = 2 if condition == "Good" else 1 if good else 2 if vg else 3
                cap = cap_anchor["price"]
                for _ in range(steps):
                    cap = q2(cap * factor)
                if price > cap:
                    price, capped = cap, True
                    checked.append(cap_anchor["checked"])
            if chosen and not capped:
                if (proposal.get("pricing_basis") != basis
                        or proposal["source_variant_id"] != source["shopify_variant_id"]
                        or proposal["source_color"] != source["color"]
                        or proposal["source_url"] != source["source_url"]
                        or proposal["seller"] != source["seller"]
                        or money(proposal["competitor_price_cad"]) != money(source["price_cad"])
                        or money(proposal["discount_cad"], zero=True) != undercut):
                    raise ValueError("Source provenance does not match the saved offer.")
        expected_checked = min(checked, key=datetime.fromisoformat)
        if (money(proposal["proposed_price_cad"]) != price
                or proposal["offer_checked_at"] != expected_checked
                or money(data["reports"][vid]["proposed_price_cad"]) != price):
            raise ValueError("Preview amount or source timestamp does not match its evidence.")
        if condition == "Very Good" or capped:
            if (proposal.get("pricing_basis") != "ESTIMATED_GRADE_PRICE"
                    or money(proposal["competitor_price_cad"]) != price
                    or money(proposal["discount_cad"], zero=True) != 0):
                raise ValueError("Invalid derived-grade proposal.")
        current = money(proposal["current_shopify_price_cad"], zero=True)
        change = price - current
        expected_action = "INCREASE" if change > 0 else "DECREASE" if change < 0 else "NO CHANGE"
        if proposal["action"] != expected_action or Decimal(proposal["change_cad"]) != change:
            raise ValueError("Proposal change does not match its current price.")
        calculated[(*key, condition)] = dict(price=price, capped=capped, checked=expected_checked)
    return calculated



def recalculate_amazon(data, folder, catalogue):
    from amazon_grade_policy import build_group
    groups = defaultdict(list)
    for vid, proposal in data["proposals"].items():
        target = catalogue.get(vid)
        if target is None or proposal["variant_id"] != vid or identity(proposal) != target_identity(target):
            raise ValueError("Proposal identity changed. Run a new preview.")
        groups[identity(proposal)[:3]].append(target)
    for key, group in groups.items():
        # All currently existing sibling grades must be represented by this preview.
        expected = {vid for vid,t in catalogue.items() if target_identity(t)[:3] == key}
        if expected != {t["variant_id"] for t in group}:
            raise ValueError("Amazon group preview is incomplete.")
        variants = {}
        for target in group:
            vid = target["variant_id"]; p = data["proposals"][vid]
            fresh(p["offer_checked_at"])
            variants[vid] = dict(id=vid, price=p["current_shopify_price_cad"],
                product=dict(id=p["product_id"], title=p["model"], status="ACTIVE"),
                selectedOptions=[dict(name="Size",value=p["storage"]),dict(name="Color",value=p["color"]),dict(name="Condition",value=p["condition"])])
        rebuilt, reports = build_group(group, data["offers"], variants,
            load_undercut(Path(folder)/"pricing_config.json"), load_step_factor(Path(folder)/"pricing_config.json"),
            data["started_at"], next(iter(data["proposals"].values()))["prepared_at"])
        canonical={p["variant_id"]:p for p in rebuilt}
        canonical_reports={r["variant_id"]:r for r in reports}
        if set(canonical) != expected:
            raise ValueError("Current-run Excellent anchor is missing; prices unchanged.")
        for vid in expected:
            actual=data["proposals"][vid]; wanted=canonical[vid]
            for field in wanted:
                if field != "prepared_at" and actual.get(field) != wanted[field]:
                    raise ValueError("Amazon preview amount or provenance differs from its evidence.")
            report=data["reports"].get(vid,{})
            for field in ("status","proposed_price_cad","pricing_basis","source_color","source_variant_id","verified_count"):
                if str(report.get(field)) != str(canonical_reports[vid].get(field)):
                    raise ValueError("Amazon report differs from its source evidence.")
    return {}


def validate_variant(variant, proposal, expected_price):
    if not isinstance(variant, dict):
        raise ValueError("Shopify variant is missing.")
    options = {option["name"].casefold(): option["value"] for option in variant["selectedOptions"]}
    if (variant["id"] != proposal["variant_id"]
            or variant["product"]["id"] != proposal["product_id"]
            or variant["product"]["title"] != proposal["model"]
            or variant["product"]["status"] != "ACTIVE"
            or options.get("size", options.get("storage")) != proposal["storage"]
            or options.get("color", options.get("colour")) != proposal["color"]
            or options.get("condition") != proposal["condition"]
            or money(variant["price"], zero=True) != expected_price):
        raise ValueError("Shopify identity or price changed. Run a new preview.")


def prepare_selection(data, folder, selections):
    if data["state"] != "COMPLETE":
        raise ValueError("A completed, unused preview is required. Run a new preview.")
    fresh(data["finished_at"])
    if data["config_digest"] != config_digest(folder):
        raise ValueError("Pricing settings changed. Run a new preview.")
    targets = read_rows(Path(folder) / "competitor_searches.csv")
    catalogue = {target["variant_id"]: target for target in targets}
    if len(catalogue) != len(targets):
        raise ValueError("Duplicate catalogue variant IDs.")
    recalculate(data, folder, catalogue)
    pins_path = Path(folder) / "pinned_variants.json"
    pins = json.loads(pins_path.read_text(encoding="utf-8-sig")) if pins_path.exists() else {}
    if not isinstance(pins, dict):
        raise ValueError("Invalid pin settings.")
    approved = approval_records(Path(folder))
    selected = {}
    for item in selections:
        vid = item["variant_id"]
        if vid in selected:
            raise ValueError("Duplicate Review selection.")
        proposal = data["proposals"].get(vid)
        if (not proposal or data["reports"][vid]["status"] != "PREVIEW"
                or money(item["price"]) != money(proposal["proposed_price_cad"])):
            raise ValueError("Review selection differs from the saved preview. Refresh the page.")
        selected[vid] = proposal
    if not selected:
        raise ValueError("Select at least one proposed change.")
    groups = {identity(proposal)[:3] for proposal in selected.values()}
    siblings = {}
    for target in targets:
        if target_identity(target)[:3] not in groups or target["condition"] not in ALL_CONDITIONS:
            continue
        vid = target["variant_id"]
        proposal = data["proposals"].get(vid)
        if vid in pins:
            raise ValueError("A selected grade group contains a pinned variant. Review pins and run a new preview.")
        if not proposal:
            raise ValueError("Every existing grade in a selected model/storage/colour group needs an accepted preview.")
        if not is_approved(proposal, set(), approved):
            raise ValueError("Variant identity is not approved by this catalogue run.")
        if proposal["action"] != "NO CHANGE" and vid not in selected:
            raise ValueError("Select all changed conditions for each chosen model/storage/colour group.")
        siblings[vid] = proposal
    for group in groups:
        peers = sorted([p for p in siblings.values() if identity(p)[:3] == group], key=lambda p: GRADE_ORDER[p["condition"]])
        if len({p["product_id"] for p in peers}) != 1:
            raise ValueError("Grades span multiple Shopify products; this group cannot be applied together.")
        if len({p["condition"] for p in peers}) != len(peers):
            raise ValueError("Duplicate grades in the selected catalogue group.")
        for upper, lower in zip(peers, peers[1:]):
            cap = money(upper["proposed_price_cad"])
            for _ in range(GRADE_ORDER[lower["condition"]] - GRADE_ORDER[upper["condition"]]):
                cap = q2(cap * load_step_factor(Path(folder) / "pricing_config.json"))
            if money(lower["proposed_price_cad"]) > cap:
                raise ValueError("Selected prices would violate the grade gap. Run a new preview.")
    return selected, siblings



def prepare_single_amazon(data, folder, selections):
    """Validate only one exact-colour Amazon Excellent source; never relax full-group mode."""
    if data["state"] != "COMPLETE":
        raise ValueError("A completed, unused preview is required. Run a new preview.")
    fresh(data["finished_at"])
    if data["config_digest"] != config_digest(folder):
        raise ValueError("Pricing settings changed. Run a new preview.")
    if len(selections) != 1:
        raise ValueError("Single Amazon mode requires exactly one Excellent variant.")
    from amazon_grade_policy import POLICY
    if data.get("pricing_policy") == POLICY:
        raise ValueError("Amazon grade pricing requires full-group Review; single demo mode is unavailable.")
    item = selections[0]
    vid = item["variant_id"]
    proposal = data["proposals"].get(vid)
    if (not proposal or proposal.get("condition") != "Excellent"
            or proposal.get("pricing_basis") != "EXACT_COLOUR"
            or proposal.get("source_variant_id") != vid
            or proposal.get("source_color") != proposal.get("color")
            or data["reports"].get(vid, {}).get("status") != "PREVIEW"
            or money(item["price"]) != money(proposal["proposed_price_cad"])):
        raise ValueError("Select one unchanged, exact-colour Amazon Excellent proposal.")
    offer = data["offers"].get(vid)
    if not offer or offer.get("store") != "Amazon.ca" or offer.get("status") != "VERIFIED":
        raise ValueError("A verified Amazon offer is required.")
    targets = read_rows(Path(folder) / "competitor_searches.csv")
    catalogue = {t["variant_id"]: t for t in targets}
    if len(catalogue) != len(targets):
        raise ValueError("Duplicate catalogue variant IDs.")
    # Ignore unrelated held or stale sources; the selected source remains fully validated.
    evidence = dict(data, proposals={vid: proposal}, offers={vid: offer})
    recalculate(evidence, folder, catalogue)
    return {vid: proposal}, catalogue


def single_amazon_siblings(client, selected, catalogue, folder, after_update=False):
    proposal = next(iter(selected.values()))
    product = client.read_product_variants(proposal["product_id"])
    if (not isinstance(product, dict) or product.get("id") != proposal["product_id"]
            or product.get("title") != proposal["model"] or product.get("status") != "ACTIVE"):
        raise ValueError("Shopify product identity changed. Run a new preview.")
    peers = {}
    for variant in product["variants"]:
        options = {o["name"].casefold(): o["value"] for o in variant["selectedOptions"]}
        if (options.get("size", options.get("storage")) != proposal["storage"]
                or options.get("color", options.get("colour")) != proposal["color"]):
            continue
        grade = options.get("condition")
        if grade not in ALL_CONDITIONS or variant["id"] in peers:
            raise ValueError("Unknown or duplicate live grade; single update is blocked.")
        vid = variant["id"]
        current = money(variant["price"], zero=True)
        row = dict(proposal, variant_id=vid, condition=grade,
                   current_shopify_price_cad=str(current), proposed_price_cad=str(current))
        if vid in selected:
            validate_variant(dict(variant, product={k: product[k] for k in ("id", "title", "status")}),
                             proposal, money(proposal["proposed_price_cad"] if after_update else proposal["current_shopify_price_cad"], zero=True))
            row = dict(proposal)
        peers[vid] = row
    expected = {vid for vid, t in catalogue.items()
                if target_identity(t)[:3] == identity(proposal)[:3]}
    if set(peers) != expected or not set(selected).issubset(peers):
        raise ValueError("Live grade membership differs from the catalogue. Sync and preview again.")
    approved = approval_records(Path(folder))
    pins_path = Path(folder) / "pinned_variants.json"
    pins = json.loads(pins_path.read_text(encoding="utf-8-sig")) if pins_path.exists() else {}
    if not isinstance(pins, dict):
        raise ValueError("Invalid pin settings.")
    for vid, row in peers.items():
        if identity(row) != target_identity(catalogue[vid]) or vid in pins:
            raise ValueError("A live grade identity differs or a sibling is pinned.")
        if not is_approved(row, set(), approved):
            raise ValueError("Variant identity is not approved by this catalogue run.")
    ordered = sorted(peers.values(), key=lambda row: GRADE_ORDER[row["condition"]])
    if len({r["condition"] for r in ordered}) != len(ordered):
        raise ValueError("Duplicate live grades; single update is blocked.")
    factor = load_step_factor(Path(folder) / "pricing_config.json")
    for upper, lower in zip(ordered, ordered[1:]):
        cap = money(upper["proposed_price_cad"])
        for _ in range(GRADE_ORDER[lower["condition"]] - GRADE_ORDER[upper["condition"]]):
            cap = q2(cap * factor)
        if money(lower["proposed_price_cad"], zero=True) > cap:
            raise ValueError("Single update would violate the grade gap against unchanged live prices. No prices changed.")
    return peers


def update_report(folder, results):
    path = Path(folder) / "catalogue_report.csv"
    rows = read_rows(path)
    for row in rows:
        result = results.get(row["variant_id"])
        if result:
            row["status"] = result["status"]
            row["reason"] = result["reason"]
    write_rows(path, rows, REPORT_FIELDS)


def set_pin(folder, variant_id, enabled):
    folder = Path(folder)
    with exclusive_run(folder / ".repricer.lock"):
        targets = [row for row in read_rows(folder / "competitor_searches.csv") if row["variant_id"] == variant_id]
        if len(targets) != 1:
            raise ValueError("Pin target is missing or ambiguous in the synced catalogue.")
        path = folder / "pinned_variants.json"
        pins = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
        if not isinstance(pins, dict):
            raise ValueError("Invalid pin settings. No changes saved.")
        if enabled:
            pins[variant_id] = dict(model=targets[0]["product_title"], pinned_at=datetime.now(timezone.utc).isoformat())
        else:
            pins.pop(variant_id, None)
        atomic_json(path, pins)


def append_audit(folder, run_id, proposal, status, reason=""):
    entry = dict(timestamp=datetime.now(timezone.utc).isoformat(), run_id=run_id,
                 variant_id=proposal["variant_id"], product_id=proposal["product_id"],
                 model=proposal["model"], storage=proposal["storage"], color=proposal["color"],
                 condition=proposal["condition"], old_price_cad=proposal["current_shopify_price_cad"],
                 new_price_cad=proposal["proposed_price_cad"], pricing_basis=proposal["pricing_basis"],
                 source_url=proposal["source_url"], offer_checked_at=proposal["offer_checked_at"],
                 status=status, reason=reason)
    with (Path(folder) / "price_update_log.jsonl").open("a", encoding="utf-8") as file:
        file.write(json.dumps(entry) + "\n")
        file.flush()
        os.fsync(file.fileno())


def apply_review(folder, run_id, selections, client=None, already_locked=False, *, single_amazon=False):
    if single_amazon and already_locked:
        raise ValueError("Single Amazon mode is manual Review only.")
    folder = Path(folder)
    cycle_context = nullcontext() if already_locked else exclusive_run(folder / ".automation-run.lock")
    with cycle_context, nullcontext() if already_locked else exclusive_run(folder / ".repricer.lock"):
        data = read_snapshot(folder, run_id)
        if data["run_id"] != run_id:
            raise ValueError("A newer preview replaced this selection. Refresh Review.")
        if single_amazon:
            selected, catalogue = prepare_single_amazon(data, folder, selections)
        else:
            selected, siblings = prepare_selection(data, folder, selections)
        if client is None:
            from review_shopify import ShopifyReviewClient
            client = ShopifyReviewClient()
        client.check_store()
        if single_amazon:
            siblings = single_amazon_siblings(client, selected, catalogue, folder)
            data["application_mode"] = "SINGLE_AMAZON_EXCELLENT"
            data["unchanged_grade_prices"] = {
                vid: p["current_shopify_price_cad"] for vid, p in siblings.items() if vid not in selected}
        # All selected groups pass live identity/price preflight before any mutation.
        for proposal in siblings.values():
            validate_variant(client.read_variant(proposal["variant_id"]), proposal,
                             money(proposal["current_shopify_price_cad"], zero=True))
            from amazon_grade_policy import POLICY
            if single_amazon or data.get("pricing_policy") == POLICY:
                continue
            # Colour fallback must still refer to a real sibling of this product.
            group_offers = [o for o in data["offers"].values() if
                            (o["model"], o["storage"], o["condition"]) ==
                            (proposal["model"], proposal["storage"], proposal["condition"])]
            chosen = choose_offer(dict(product_title=proposal["model"], **{k: proposal[k] for k in ("variant_id", "storage", "color", "condition")}), group_offers)
            if chosen and chosen[0]["shopify_variant_id"] != proposal["variant_id"]:
                source = chosen[0]
                source_live = client.read_variant(source["shopify_variant_id"])
                source_identity = dict(source, variant_id=source["shopify_variant_id"], product_id=proposal["product_id"])
                validate_variant(source_live, source_identity, money(source_live["price"], zero=True))
        products = defaultdict(list)
        for proposal in selected.values():
            products[proposal["product_id"]].append(proposal)
        if any(len(proposals) > 250 for proposals in products.values()):
            raise ValueError("Select at most 250 changed variants per Shopify product.")
        data["state"] = "APPLYING"
        data["results"] = {vid: dict(variant_id=vid, status="NOT_APPLIED", reason="Not attempted.") for vid in selected}
        save_snapshot(folder, data)
        failed = False
        for product_id, proposals in products.items():
            sent = False
            try:
                # Settings, pins, identities and evidence can change while preflight runs.
                if data["config_digest"] != config_digest(folder):
                    raise ValueError("Pricing settings changed during preflight.")
                pins_path = folder / "pinned_variants.json"
                pins = json.loads(pins_path.read_text(encoding="utf-8-sig")) if pins_path.exists() else {}
                if not isinstance(pins, dict):
                    raise ValueError("Invalid pin settings during preflight.")
                current_approvals = approval_records(folder)
                for proposal in siblings.values():
                    if proposal["product_id"] == product_id:
                        if proposal["variant_id"] in pins:
                            raise ValueError("A grade was pinned during preflight.")
                        if not is_approved(proposal, set(), current_approvals):
                            raise ValueError("Variant approval changed during preflight.")
                        fresh(proposal["offer_checked_at"])
                        validate_variant(client.read_variant(proposal["variant_id"]), proposal,
                                         money(proposal["current_shopify_price_cad"], zero=True))
                if single_amazon:
                    # Re-enumerate membership and prices immediately before sending.
                    current_peers = single_amazon_siblings(client, selected, catalogue, folder)
                    if current_peers != siblings:
                        raise ValueError("Live sibling prices changed during preflight.")
                for proposal in proposals:
                    append_audit(folder, run_id, proposal, "UPDATE_UNCONFIRMED", "Update request is starting; do not retry blindly.")
                    data["results"][proposal["variant_id"]].update(status="UPDATE_UNCONFIRMED", reason="Update request is starting.")
                save_snapshot(folder, data)
                update_report(folder, data["results"])
                sent = True
                returned = client.update_variants(product_id, proposals)
                expected = {p["variant_id"]: money(p["proposed_price_cad"]) for p in proposals}
                if (not isinstance(returned, list) or len(returned) != len(expected)
                        or len({r["id"] for r in returned}) != len(returned)
                        or {r["id"]: money(r["price"]) for r in returned} != expected):
                    raise ValueError("Shopify mutation did not confirm all requested prices.")
                # Verify every grade in the changed groups before marking any row confirmed.
                for proposal in siblings.values():
                    if proposal["product_id"] == product_id:
                        validate_variant(client.read_variant(proposal["variant_id"]), proposal,
                                         money(proposal["proposed_price_cad"]))
                if single_amazon:
                    after = single_amazon_siblings(client, selected, catalogue, folder, after_update=True)
                    if after != siblings:
                        raise ValueError("Unselected grade prices changed; inspect Shopify before retrying.")
                for proposal in proposals:
                    append_audit(folder, run_id, proposal, "APPLIED_AND_VERIFIED")
                    data["results"][proposal["variant_id"]].update(status="APPLIED_AND_VERIFIED", reason="Reviewed preview applied; independently verified on Shopify.")
                save_snapshot(folder, data)
                update_report(folder, data["results"])
            except Exception as error:
                failed = True
                status = "REJECTED" if isinstance(error, UpdateRejected) else "UPDATE_UNCONFIRMED" if sent else "HOLD"
                for proposal in proposals:
                    data["results"][proposal["variant_id"]].update(status=status, reason=str(error))
                    append_audit(folder, run_id, proposal, status, str(error))
                data["state"] = "BLOCKED"
                save_snapshot(folder, data)
                update_report(folder, data["results"])
                break
        data["state"] = "BLOCKED" if failed else "APPLIED"
        save_snapshot(folder, data)
        return list(data["results"].values())
