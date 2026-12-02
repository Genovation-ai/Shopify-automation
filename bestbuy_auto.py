"""Automated, non-interactive BestBuy.ca search & offer verifier (Good & Fair)."""
import argparse
import re
from datetime import datetime
from pathlib import Path
from runtime_paths import get_data_dir
from urllib.parse import quote_plus

from bs4 import BeautifulSoup
from agent_support import read_rows, search_model_name, write_rows
from bestbuy_support import canonical_url, title_check, verify_snapshot
from fetcher import fetch_html, invalidate_mapping, load_url_cache, record_verified_mapping

folder = get_data_dir()

OFFER_FIELDS = [
    "checked_at", "shopify_variant_id", "model", "storage", "color",
    "condition", "store", "product_title", "price_cad", "seller",
    "source_url", "status", "reason",
]


def search_bestbuy_urls(target):
    model = search_model_name(target["product_title"])
    query = f"Refurbished {target['condition']} {model} {target['storage']} {target['color']} Unlocked"
    search_url = f"https://www.bestbuy.ca/en-ca/search?search={quote_plus(query)}"
    html = fetch_html(search_url)
    soup = BeautifulSoup(html, "lxml")

    urls = []
    seen = set()
    for a in soup.select('a[href*="/en-ca/product/"]'):
        href = (a.get("href") or "").strip()
        if not href:
            continue
        full_url = href if href.startswith("http") else f"https://www.bestbuy.ca{href}"
        try:
            clean = canonical_url(full_url)
        except ValueError:
            continue
        if clean in seen:
            continue
        card = a.find_parent(["li", "article", "div"])
        card_text = " ".join((card.get_text(" ", strip=True) if card else a.get_text(" ", strip=True)).split())
        try:
            title_check(card_text, target)
        except ValueError:
            continue
        seen.add(clean)
        urls.append(clean)
        if len(urls) >= 2:
            break
    return urls


def embedded_specs_text(html, url, title):
    import json
    from bestbuy_support import web_code

    states = []
    soup = BeautifulSoup(html, "lxml")
    for node in soup.find_all("script"):
        script = node.string or node.get_text()
        match = re.match(r"\s*window\.__INITIAL_STATE__\s*=\s*", script)
        if match:
            try:
                state, _ = json.JSONDecoder().raw_decode(script[match.end():])
            except ValueError:
                raise ValueError("Best Buy embedded product data is invalid.") from None
            states.append(state)

    if not states:
        return ""
    if len(states) != 1:
        raise ValueError("Multiple Best Buy product states found.")

    try:
        product = states[0]["product"]["product"]
        if str(product["sku"]) != web_code(url):
            raise ValueError("Embedded specifications belong to a different SKU.")
        if " ".join(product["name"].split()).casefold() != " ".join(title.split()).casefold():
            raise ValueError("Embedded product title conflicts with the primary title.")

        specs = product["specs"]
        if not isinstance(specs, dict):
            raise ValueError("Invalid embedded specifications.")

        lines = []
        for rows in specs.values():
            if not isinstance(rows, list):
                raise ValueError("Invalid embedded specification group.")
            for row in rows:
                name, value = row["name"], row["value"]
                if not isinstance(name, str) or not isinstance(value, str):
                    raise ValueError("Invalid embedded specification value.")
                lines.extend([" ".join(name.split()), " ".join(value.split())])
        return "\n".join(lines)

    except (KeyError, TypeError, AttributeError):
        raise ValueError("Best Buy primary product specifications are incomplete.") from None


def build_snapshot_from_html(html, url):
    soup = BeautifulSoup(html, "lxml")
    summary = soup.select_one('[data-automation="layout-product-summary"]')
    offer_details = soup.select_one('[data-automation="layout-product-offer-details"]')
    if summary is None or offer_details is None:
        raise ValueError("Primary Best Buy product sections are missing.")

    h1 = summary.select_one("h1")
    if not h1:
        raise ValueError("Best Buy product title missing (blocked or page changed).")
    title = " ".join(h1.get_text(" ", strip=True).split())

    sku_el = summary.select_one('[data-automation="SKU_ID"]')
    sku_text = sku_el.get_text(" ", strip=True) if sku_el else soup.get_text(" ", strip=True)

    seller_el = summary.select_one('[data-testid="SoldByBestBuyOrMarketplaceSellerTestId"]')
    seller_text = seller_el.get_text("\n", strip=True) if seller_el else ""
    if not seller_text:
        m = re.search(r"(Sold and shipped by[^\n|]+)", soup.get_text("\n", strip=True), re.I)
        seller_text = m.group(1) if m else ""

    price_el = offer_details.select_one('[class*="pricingContainer_"]')
    offer_text = price_el.get_text("\n", strip=True) if price_el else ""
    embedded_primary_offer = None
    if not offer_text.strip():
        from bestbuy_primary_offer import extract_embedded_primary_offer
        embedded_primary_offer = extract_embedded_primary_offer(
            html, url, title, seller_text
        )

    ship_el = offer_details.select_one('[data-testid="shipping-container"]')
    avail_text = ship_el.get_text(" ", strip=True) if ship_el else offer_details.get_text(" ", strip=True)

    if offer_details.select_one('[data-automation="out-of-stock-availability-container"]'):
        raise ValueError("Primary Best Buy offer is out of stock.")

    cart_buttons = [
        button for button in offer_details.select(
            'button[data-automation="add-to-cart-button"]'
        )
        if button.find_parent(attrs={"data-testid": "NextOfferCard"}) is None
        and button.find_parent(attrs={"role": "dialog"}) is None
        and not button.has_attr("disabled")
        and button.get("aria-disabled") != "true"
    ]
    cart_btn = cart_buttons[0] if len(cart_buttons) == 1 else None
    cart_enabled = bool(
        cart_btn
        and not cart_btn.has_attr("disabled")
        and cart_btn.get("aria-disabled") != "true"
    )

    overview_el = soup.select_one('[data-automation="layout-product-overview"]')
    evidence_text = overview_el.get_text("\n", strip=True) if overview_el else ""

    specs_btn = soup.select_one('[data-automation="specifications-expandable-button"]')
    specs_text = specs_btn.parent.get_text("\n", strip=True) if specs_btn and specs_btn.parent else ""
    embedded_specs = embedded_specs_text(html, url, title)
    if embedded_specs:
        specs_text = specs_text + "\n" + embedded_specs

    return {
        "url": url,
        "title": title,
        "sku_text": sku_text,
        "seller_text": seller_text,
        "offer_text": offer_text,
        "embedded_primary_offer": embedded_primary_offer,
        "availability_text": avail_text,
        "cart_enabled": cart_enabled,
        "evidence_text": evidence_text,
        "specs_text": specs_text,
    }


def process_targets(targets):
    cache = load_url_cache()
    records = []
    for target in targets:
        vid = target["variant_id"]
        rec = dict(
            checked_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            shopify_variant_id=vid, model=target["product_title"],
            storage=target["storage"], color=target["color"],
            condition=target["condition"], store="BestBuy.ca",
            product_title="", price_cad="", seller="", source_url="",
            status="HOLD", reason="",
        )
        issues = []
        tried = set()
        cached = cache.get(vid)
        try:
            cached_urls = [cached["url"]] if cached and cached.get("store") == "BestBuy.ca" and cached.get("url") else []
            for attempt_round in range(2):
                if attempt_round == 0:
                    candidate_urls = cached_urls
                else:
                    if cached_urls:
                        invalidate_mapping(vid)
                    try:
                        candidate_urls = search_bestbuy_urls(target)
                    except Exception as exc:
                        issues.append(("ERROR", f"Search failed: {str(exc).splitlines()[0]}"))
                        break
                for url in candidate_urls:
                    if url in tried:
                        continue
                    tried.add(url)
                    rec["source_url"] = url
                    try:
                        html = fetch_html(url)
                    except Exception as exc:
                        issues.append(("ERROR", f"Product fetch failed: {str(exc).splitlines()[0]}"))
                        continue
                    try:
                        snapshot = build_snapshot_from_html(html, url)
                        price, seller = verify_snapshot(snapshot, target, url)
                    except ValueError as exc:
                        issues.append(("HOLD", f"Verification failed: {str(exc).splitlines()[0]}"))
                        continue
                    except Exception as exc:
                        issues.append(("ERROR", f"Product processing failed: {str(exc).splitlines()[0]}"))
                        continue
                    record_verified_mapping(vid, "BestBuy.ca", url, snapshot["title"])
                    rec.update(
                        checked_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                        product_title=snapshot["title"], price_cad=f"{price:.2f}",
                        seller=seller, source_url=url, status="VERIFIED", reason="",
                    )
                    break
                if rec["status"] == "VERIFIED":
                    break
            if rec["status"] != "VERIFIED":
                if issues:
                    rec["status"] = "ERROR" if any(status == "ERROR" for status, _ in issues) else "HOLD"
                    rec["reason"] = " | ".join(dict.fromkeys(reason for _, reason in issues))
                else:
                    rec["status"] = "NO_MATCH"
                    rec["reason"] = "Search completed without an eligible candidate; listing availability is not confirmed."
        except Exception as exc:
            rec.update(status="ERROR", price_cad="", seller="", reason=f"Best Buy processing failed: {str(exc).splitlines()[0]}")
        label = rec["status"]
        detail = f"${rec['price_cad']} CAD" if label == "VERIFIED" else rec["reason"]
        print(f"[BESTBUY {label}] {target['product_title']} {target['storage']} "
              f"{target['color']} ({target['condition']}): {detail}", flush=True)
        records.append(rec)
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--targets-file", type=Path, default=folder / "batch_targets.csv")
    parser.add_argument("--output", type=Path, default=folder / "bestbuy_verified_offers.csv")
    args = parser.parse_args()

    targets = [
        r for r in read_rows(args.targets_file)
        if r.get("competitor_source") == "BestBuy.ca"
    ]
    write_rows(args.output, [], OFFER_FIELDS)
    if not targets:
        print("No BestBuy.ca targets in batch_targets.csv.")
        return
    records = process_targets(targets)
    write_rows(args.output, records, OFFER_FIELDS)
    print(f"Saved {len(records)} BestBuy.ca records to {args.output.name}")


if __name__ == "__main__":
    main()