"""Prevent uncertain Best Buy evidence from triggering fallback price updates."""


def bestbuy_group_hold_reason(targets, offers):
    expected = {target["variant_id"]: target for target in targets}
    seen = set()
    failures = []
    if not expected:
        return "No catalogue targets supplied."
    for offer in offers:
        vid = offer.get("shopify_variant_id")
        target = expected.get(vid)
        if target is None or vid in seen:
            return "Best Buy results have unexpected or duplicate variant IDs."
        seen.add(vid)
        identity = (("model", "product_title"), ("storage", "storage"),
                    ("color", "color"), ("condition", "condition"))
        if offer.get("store") != "BestBuy.ca" or any(offer.get(key) != target[field] for key, field in identity):
            return "Best Buy result identity does not match the selected catalogue target."
        status = offer.get("status", "")
        if status not in {"VERIFIED", "NO_MATCH"}:
            failures.append(f"{target['color']} [{status or 'UNKNOWN'}]: {offer.get('reason') or 'Verification incomplete.'}")
    if seen != set(expected):
        return "Best Buy results are missing one or more selected variants."
    if failures:
        return "Best Buy group held; no fallback prices generated. " + " | ".join(failures)
    return ""
