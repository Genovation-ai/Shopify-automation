"""Save listing candidates for fresh verification; never update Shopify prices."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.parse import urlsplit

from agent_support import read_rows
from bestbuy_support import canonical_url
from run_lock import exclusive_run


def save_listing_candidate(data_dir, variant_id, url):
    data_dir = Path(data_dir)
    with exclusive_run(data_dir / ".repricer.lock"):
        matches = [row for row in read_rows(data_dir / "competitor_searches.csv")
                   if row.get("variant_id") == variant_id]
        if len(matches) != 1:
            raise ValueError("Select exactly one variant from the synced catalogue.")
        target = matches[0]
        url = url.strip()
        condition = target.get("condition")
        if condition in {"Good", "Fair"}:
            store = "BestBuy.ca"
            url = canonical_url(url)
        elif condition == "Excellent":
            store = "Amazon.ca"
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or parsed.hostname not in {"amazon.ca", "www.amazon.ca"}
                    or parsed.port not in {None, 443} or parsed.username or parsed.password):
                raise ValueError("Use an HTTPS Amazon Canada product URL.")
            match = re.fullmatch(r"/(?:[^/]+/)?dp/([A-Z0-9]{10})/?", parsed.path)
            if not match:
                raise ValueError("Use an Amazon product URL containing /dp/ and its 10-character ASIN.")
            url = "https://www.amazon.ca/dp/" + match.group(1)
        else:
            raise ValueError("Very Good is calculated from grade anchors; it does not use a listing URL.")
        path = data_dir / "verified_mappings.json"
        cache = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
        if not isinstance(cache, dict):
            raise ValueError("The URL cache is invalid. No changes were saved.")
        cache[variant_id] = {
            "store": store, "url": url, "product_title": "",
            "candidate_only": True,
            "added_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=data_dir,
                                             prefix="listing_candidate_", suffix=".tmp", delete=False) as file:
                temporary = Path(file.name)
                json.dump(cache, file, indent=2, sort_keys=True)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return store, url


def render_listing_candidates(st, searches, data_dir):
    st.subheader("Competitor listing URLs")
    st.caption("Save a candidate link for one variant. Every preview checks the page again before using its price.")
    if searches.empty or not {"variant_id", "product_title", "storage", "color", "condition"}.issubset(searches.columns):
        st.info("Sync the Shopify catalogue first.")
        return
    rows = searches.fillna("").astype(str).to_dict("records")
    rows = [row for row in rows if row["condition"] in {"Excellent", "Good", "Fair"}]
    query = st.text_input("Find a variant for its listing URL", placeholder="e.g. iPhone 12 64GB Black Fair", key="listing_variant_filter")
    words = query.casefold().split()
    labels = {row["variant_id"]: " | ".join(row[key] for key in ("product_title", "storage", "color", "condition", "variant_id")) for row in rows}
    choices = [vid for vid, label in labels.items() if all(word in label.casefold() for word in words)]
    if not choices:
        st.info("No matching catalogue variants.")
        return
    variant_id = st.selectbox("Variant for listing URL", choices, format_func=lambda vid: labels[vid], key="listing_variant_choice", index=None, placeholder="Select the exact variant")
    if variant_id is None:
        return
    target = next(row for row in rows if row["variant_id"] == variant_id)
    store = "Amazon.ca" if target["condition"] == "Excellent" else "BestBuy.ca"
    st.caption(f"Expected source: {store}. Very Good uses calculated grade prices.")
    with st.form("save_listing_candidate_form"):
        url = st.text_input("Candidate product URL", key="listing_candidate_url_" + variant_id)
        submitted = st.form_submit_button("Save candidate URL")
    if submitted:
        try:
            store, saved_url = save_listing_candidate(data_dir, variant_id, url)
        except Exception as error:
            st.error(str(error))
        else:
            st.success(f"Saved a candidate for {store}. No scraping or price updates were performed.")
            st.caption("Run Preview selected prices to verify the saved page. Saving a URL does not confirm its product, condition, stock or price.")
    path = Path(data_dir) / "verified_mappings.json"
    try:
        cache = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
        record = cache.get(variant_id, {})
        if isinstance(record, dict) and record.get("url"):
            st.write("Saved URL:", record["url"])
            st.caption("Candidate — not yet verified" if record.get("candidate_only") else "Saved listing — rechecked during each preview")
    except (OSError, ValueError, AttributeError):
        st.warning("Could not read the saved URL cache.")
