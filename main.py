import json
import os
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

try:
    from listing_matcher import compare_listing, extract_title_details
except ImportError:
    def extract_title_details(title: str) -> dict:
        storage_match = re.search(r"(\d{2,4})\s*GB", title, re.IGNORECASE)
        storage_gb = int(storage_match.group(1)) if storage_match else None
        colors = ["Black", "White", "Blue", "Green", "Red", "Purple", "Yellow", "Coral", "Midnight", "Starlight"]
        found_color = next((c for c in colors if re.search(rf"\b{c}\b", title, re.IGNORECASE)), None)
        model_match = re.search(r"(iPhone\s+\d+(?:\s+(?:Pro\s+Max|Pro|Mini|Plus))?)", title, re.IGNORECASE)
        return {
            "model": model_match.group(1).title() if model_match else "iPhone 12",
            "storage_gb": storage_gb,
            "color": found_color.title() if found_color else None,
        }

    def compare_listing(target: dict, listing: dict) -> dict:
        diffs = []
        if listing.get("storage_gb") and listing["storage_gb"] != target.get("storage_gb"):
            diffs.append("storage")
        if listing.get("color") and target.get("color") and listing["color"].lower() != target["color"].lower():
            diffs.append("color")
        if listing.get("condition") and target.get("condition") and listing["condition"].lower() != target["condition"].lower():
            diffs.append("condition")
        return {"matches": len(diffs) == 0, "differences": diffs}


SHOPIFY_STOREFRONT_JSON_URL = os.getenv(
    "SHOPIFY_STOREFRONT_JSON_URL",
    "https://shoptechgenius.ca/products/apple-iphone-12-64gb.js",
)
UNDERCUT_AMOUNT = float(os.getenv("PRICE_UNDERCUT_CAD", "5.00"))
DRY_RUN = os.getenv("DRY_RUN", "false").strip().lower() in {"1", "true", "yes"}
MIN_ALLOWED_PRICE = float(os.getenv("MIN_ALLOWED_PRICE_CAD", "100.00"))
MAX_ALLOWED_PRICE = float(os.getenv("MAX_ALLOWED_PRICE_CAD", "2000.00"))


def parse_variant_options(options: list[str]) -> dict:
    storage_gb = None
    color = None
    condition = None
    conditions = {"new", "open box", "refurbished", "renewed", "excellent", "very good", "good", "fair", "acceptable"}
    colors = {"black", "white", "blue", "green", "red", "purple", "yellow", "coral", "midnight", "starlight"}

    for opt in options or []:
        cleaned = str(opt).strip()
        gb_match = re.fullmatch(r"(\d{2,4})\s*GB", cleaned, re.IGNORECASE)
        if gb_match:
            storage_gb = int(gb_match.group(1))
            continue
        if cleaned.lower() in colors:
            color = cleaned.title()
            continue
        if cleaned.lower() in conditions:
            condition = cleaned.title()
            continue
        if color is None:
            color = cleaned

    return {
        "storage_gb": storage_gb,
        "color": color,
        "condition": condition or "Excellent",
    }


def load_competitor_listings() -> list[dict]:
    # Supports JSON array via COMPETITOR_LISTINGS_JSON, or single env fallback via AMAZON_PRICE_CAD
    raw_json = os.getenv("COMPETITOR_LISTINGS_JSON", "").strip()
    if raw_json:
        parsed = json.loads(raw_json)
        if isinstance(parsed, list):
            return parsed

    raw_price = os.getenv("AMAZON_PRICE_CAD", "").strip().lstrip("$")
    if raw_price:
        price = float(raw_price)
    elif sys.stdin.isatty():
        price = float(input("Enter the Amazon price you just checked (CAD): $"))
    else:
        raise ValueError("Missing COMPETITOR_LISTINGS_JSON or AMAZON_PRICE_CAD in non-interactive environment.")

    if price <= 0:
        raise ValueError("Competitor price must be greater than zero.")

    env_cond = os.getenv("AMAZON_CONDITION_GRADE", "").strip()
    if env_cond:
        condition = env_cond.title()
    elif sys.stdin.isatty():
        entered = input("Condition grade you verified on Amazon (or press Enter if unclear): ").strip()
        condition = entered.title() if entered else None
    else:
        condition = None

    return [
        {
            "store": "Amazon.ca",
            "title": "Apple iPhone 12, 64GB, Black - Unlocked (Renewed)",
            "condition": condition,
            "price": price,
            "url": os.getenv("AMAZON_LISTING_URL", "https://www.amazon.ca/dp/B08PP5MSVB"),
        }
    ]


def fetch_storefront_product(url: str) -> dict:
    req = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def update_shopify_variant_price(variant_id: int | str, new_price: float) -> dict:
    store_domain = os.getenv("SHOPIFY_STORE_DOMAIN", "").strip().replace("https://", "").replace("http://", "").rstrip("/")
    access_token = os.getenv("SHOPIFY_ADMIN_ACCESS_TOKEN", "").strip() or os.getenv("SHOPIFY_ACCESS_TOKEN", "").strip()
    api_version = os.getenv("SHOPIFY_API_VERSION", "2025-01").strip()

    if not store_domain or not access_token:
        raise RuntimeError(
            "Missing SHOPIFY_STORE_DOMAIN or SHOPIFY_ADMIN_ACCESS_TOKEN; cannot update live Shopify variant price."
        )

    endpoint = f"https://{store_domain}/admin/api/{api_version}/variants/{variant_id}.json"
    payload = json.dumps({"variant": {"id": int(variant_id), "price": f"{new_price:.2f}"}}).encode("utf-8")
    req = Request(
        endpoint,
        data=payload,
        method="PUT",
        headers={
            "Content-Type": "application/json",
            "X-Shopify-Access-Token": access_token,
        },
    )
    try:
        with urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Shopify API error ({exc.code}) updating variant {variant_id}: {body}") from exc
    except URLError as exc:
        raise RuntimeError(f"Network error updating Shopify variant {variant_id}: {exc}") from exc


def main() -> None:
    listings = load_competitor_listings()
    for listing in listings:
        extracted = extract_title_details(listing.get("title", ""))
        listing["model"] = extracted.get("model") or "iPhone 12"
        listing["storage_gb"] = listing.get("storage_gb") or extracted.get("storage_gb")
        listing["color"] = listing.get("color") or extracted.get("color")

    product = fetch_storefront_product(SHOPIFY_STOREFRONT_JSON_URL)
    product_title = product.get("title", "Product")
    variants = product.get("variants", [])
    print(f"Loaded {len(variants)} variants for: {product_title} (DRY_RUN={DRY_RUN})")

    for variant in variants:
        variant_id = variant["id"]
        variant_title = variant.get("title") or " / ".join(variant.get("options") or [])
        current_price = float(variant["price"]) / 100.0
        parsed_opts = parse_variant_options(variant.get("options") or [])

        target_profile = {
            "model": product_title,
            "storage_gb": parsed_opts["storage_gb"],
            "color": parsed_opts["color"],
            "condition": parsed_opts["condition"],
        }

        matches = []
        for listing in listings:
            cmp = compare_listing(target_profile, listing)
            if cmp.get("matches"):
                matches.append(listing)

        print(f"\n--- Variant {variant_id} ({variant_title}) | Current: ${current_price:.2f} ---")
        if not matches:
            print("No matching competitor listing; skipping price update.")
            continue

        cheapest = min(matches, key=lambda item: float(item["price"]))
        candidate_price = round(float(cheapest["price"]) - UNDERCUT_AMOUNT, 2)

        if not (MIN_ALLOWED_PRICE <= candidate_price <= MAX_ALLOWED_PRICE):
            print(
                f"Candidate ${candidate_price:.2f} outside allowed bounds "
                f"[${MIN_ALLOWED_PRICE:.2f}, ${MAX_ALLOWED_PRICE:.2f}]; skipping."
            )
            continue

        if round(current_price, 2) == candidate_price:
            print(f"Already priced at ${candidate_price:.2f}; no update needed.")
            continue

        print(f"Matched {cheapest.get('store', 'Competitor')} at ${float(cheapest['price']):.2f} -> Candidate: ${candidate_price:.2f}")
        if DRY_RUN:
            print("DRY_RUN enabled; skipping live Shopify PUT.")
            continue

        updated = update_shopify_variant_price(variant_id, candidate_price)
        confirmed_price = updated.get("variant", {}).get("price", f"{candidate_price:.2f}")
        print(f"UPDATED Shopify variant {variant_id} price -> ${confirmed_price}")


if __name__ == "__main__":
    main()