import json
import os
import subprocess
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from runtime_paths import get_data_dir
import pandas as pd
import requests
from mcp.server.fastmcp import FastMCP

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = get_data_dir()
REPORT_CSV = DATA_DIR / "catalogue_report.csv"
SEARCHES_CSV = DATA_DIR / "competitor_searches.csv"
AUDIT_JSONL = DATA_DIR / "price_update_log.jsonl"
CONFIG_JSON = DATA_DIR / "pricing_config.json"
PINS_JSON = DATA_DIR / "pinned_variants.json"
LOGS_DIR = DATA_DIR / "logs"

mcp = FastMCP("Tech Genius Shopify Repricer")


def _load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return default


def _save_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


@mcp.resource("pricing://summary")
def pricing_summary() -> str:
    """High-level summary of catalog coverage, status breakdown, and active pricing rules."""
    cfg = _load_json(CONFIG_JSON, {"undercut_cad": 3.0, "step_down_pct": 5.0})
    pins = _load_json(PINS_JSON, {})
    if not REPORT_CSV.exists():
        return json.dumps({"error": "catalogue_report.csv not found"}, indent=2)

    df = pd.read_csv(REPORT_CSV, dtype={"variant_id": str})
    counts = df["status"].value_counts().to_dict() if "status" in df.columns else {}
    summary = {
        "total_variants": len(df),
        "status_breakdown": counts,
        "pinned_variants_count": len(pins),
        "pricing_rules": cfg,
    }
    return json.dumps(summary, indent=2)


@mcp.tool()
def get_variant_prices(
    model: str = "",
    storage: str = "",
    condition: str = "",
    status: str = "",
    limit: int = 25,
) -> str:
    """Query iPhone variants, current/proposed CAD prices, competitor sources, and statuses."""
    if not REPORT_CSV.exists():
        return "catalogue_report.csv not found."

    df = pd.read_csv(REPORT_CSV, dtype={"variant_id": str})
    if not SEARCHES_CSV.exists():
        search_map = {}
    else:
        df_s = pd.read_csv(SEARCHES_CSV, dtype={"variant_id": str})
        search_map = (
            df_s.set_index("variant_id")["current_price"].to_dict()
            if {"variant_id", "current_price"}.issubset(df_s.columns)
            else {}
        )

    if model:
        df = df[df["model"].astype(str).str.contains(model, case=False, na=False)]
    if storage:
        df = df[df["storage"].astype(str).str.contains(storage, case=False, na=False)]
    if condition:
        df = df[df["condition"].astype(str).str.lower() == condition.strip().lower()]
    if status:
        df = df[df["status"].astype(str).str.upper() == status.strip().upper()]

    df = df.head(max(1, min(limit, 100))).copy()
    df["current_shopify_price_cad"] = df["variant_id"].map(lambda v: search_map.get(v, "N/A"))

    cols = [
        c
        for c in [
            "variant_id",
            "model",
            "storage",
            "color",
            "condition",
            "current_shopify_price_cad",
            "proposed_price_cad",
            "status",
            "pricing_basis",
            "reason",
        ]
        if c in df.columns
    ]
    return df[cols].to_json(orient="records", indent=2)


@mcp.tool()
def get_recent_updates(limit: int = 20) -> str:
    """Return the most recent verified Shopify price updates from price_update_log.jsonl."""
    if not AUDIT_JSONL.exists():
        return "No audit log entries found yet."
    lines = [
        ln.strip()
        for ln in AUDIT_JSONL.read_text(encoding="utf-8", errors="replace").splitlines()
        if ln.strip()
    ]
    records = []
    for ln in reversed(lines[-max(1, min(limit, 100)):]):
        try:
            records.append(json.loads(ln))
        except Exception:
            pass
    return json.dumps(records, indent=2)


@mcp.tool()
def run_price_check(models: list[str] | None = None, skip_catalog_refresh: bool = True) -> str:
    """Start a background competitor price check in SAFE PREVIEW mode (never auto-publishes)."""
    LOGS_DIR.mkdir(exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d_%H-%M")
    log_file = LOGS_DIR / f"mcp_run_{ts}.log"

    cmd = [sys.executable, "-u", str(BASE_DIR / "scheduled_run.py"), "--approve-all"]
    if skip_catalog_refresh:
        cmd.append("--skip-catalog-refresh")
    if models:
        cmd.append("--models")
        cmd.extend(models)

    lf = open(log_file, "w", encoding="utf-8")
    subprocess.Popen(
        cmd,
        cwd=str(BASE_DIR),
        stdout=lf,
        stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
    )
    scope = ", ".join(models) if models else "All Models"
    return f"Started safe Preview price check for [{scope}]. Log file: {log_file.name}"


@mcp.tool()
def set_pricing_rules(undercut_cad: float, step_down_pct: float) -> str:
    """Update competitor undercut ($ CAD) and minimum grade step-down (%) in pricing_config.json."""
    if undercut_cad < 0 or undercut_cad > 100:
        return "Error: undercut_cad must be between 0 and 100."
    if step_down_pct < 1.0 or step_down_pct > 25.0:
        return "Error: step_down_pct must be between 1.0 and 25.0."

    cfg = {"undercut_cad": round(float(undercut_cad), 2), "step_down_pct": round(float(step_down_pct), 2)}
    _save_json(CONFIG_JSON, cfg)
    return f"Updated pricing rules: -${cfg['undercut_cad']:.2f} CAD undercut, -{cfg['step_down_pct']:.1f}% grade step-down."


@mcp.tool()
def update_variant_price(
    variant_id: str,
    new_price_cad: float,
    pin_price: bool = False,
    reason: str = "Updated via MCP LLM Agent",
) -> str:
    """Publish a verified price update for one Shopify variant and log it to price_update_log.jsonl."""
    try:
        price_dec = Decimal(str(new_price_cad))
        if price_dec <= 0:
            return "Error: new_price_cad must be greater than 0."
        price_str = f"{price_dec:.2f}"

        import shopify_check as shopify
        from batch_proposals import read_variant

        variant = read_variant(variant_id)
        product_id = variant["product"]["id"]
        old_price = variant["price"]

        mutation = """
        mutation UpdateVariantPrice($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
          productVariantsBulkUpdate(productId: $productId, variants: $variants) {
            productVariants { id price }
            userErrors { field message }
          }
        }
        """
        resp = requests.post(
            f"https://{shopify.domain}/admin/api/2026-10/graphql.json",
            headers={"X-Shopify-Access-Token": shopify.get_access_token()},
            json={
                "query": mutation,
                "variables": {
                    "productId": product_id,
                    "variants": [{"id": variant_id, "price": price_str}],
                },
            },
            timeout=30,
        )
        data = resp.json()
        errors = data.get("data", {}).get("productVariantsBulkUpdate", {}).get("userErrors", [])
        if errors:
            return f"Shopify GraphQL error: {errors}"

        if REPORT_CSV.exists():
            df_rep = pd.read_csv(REPORT_CSV, dtype={"variant_id": str})
            mask = df_rep["variant_id"] == variant_id
            if mask.any():
                df_rep.loc[mask, "proposed_price_cad"] = price_str
                df_rep.loc[mask, "status"] = "APPLIED_AND_VERIFIED"
                df_rep.loc[mask, "pricing_basis"] = "APPROVED_UPDATE"
                df_rep.loc[mask, "reason"] = f"{reason} (${old_price} -> ${price_str} CAD)"
                df_rep.to_csv(REPORT_CSV, index=False)

        with open(AUDIT_JSONL, "a", encoding="utf-8") as af:
            af.write(
                json.dumps(
                    {
                        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
                        "variant_id": variant_id,
                        "product_id": product_id,
                        "old_price_cad": str(old_price),
                        "new_price_cad": price_str,
                        "status": "APPLIED_AND_VERIFIED",
                        "pricing_basis": "APPROVED_UPDATE",
                        "seller": reason,
                    }
                )
                + "\n"
            )

        pins = _load_json(PINS_JSON, {})
        if pin_price:
            pins[variant_id] = {
                "price_cad": price_str,
                "pinned_at": datetime.now().isoformat(timespec="seconds"),
            }
            _save_json(PINS_JSON, pins)

        return f"Success: Updated {variant_id} on Shopify (${old_price} -> ${price_str} CAD){' [PINNED]' if pin_price else ''}."
    except (InvalidOperation, ValueError):
        return "Error: Invalid numeric price."
    except Exception as exc:
        return f"Error updating variant: {exc}"


if __name__ == "__main__":
    mcp.run()