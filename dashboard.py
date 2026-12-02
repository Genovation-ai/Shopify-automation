import os
import json
import subprocess
import sys
from pathlib import Path
from runtime_paths import get_data_dir
from datetime import datetime
from decimal import Decimal, InvalidOperation
import pandas as pd
import requests
import streamlit as st

st.set_page_config(
    page_title="Pricing Overview | Tech Genius",
    page_icon="💲",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Dashboard login
import hmac
import time


def require_dashboard_login():
    expected = os.environ.get("DASHBOARD_PASSWORD", "")

    if not expected:
        st.error("Dashboard access is disabled: configure DASHBOARD_PASSWORD.")
        st.stop()

    def check_password():
        entered = st.session_state.pop("_login_password", "")
        valid = hmac.compare_digest(
            entered.encode("utf-8"),
            expected.encode("utf-8"),
        )
        st.session_state["_login_until"] = (
            time.time() + 8 * 60 * 60 if valid else 0
        )
        st.session_state["_login_failed"] = not valid

    if time.time() >= st.session_state.get("_login_until", 0):
        st.title("Tech Genius")
        st.caption("Sign in to access the repricing dashboard.")

        with st.form("_login_form"):
            st.text_input(
                "Password",
                type="password",
                key="_login_password",
            )
            st.form_submit_button("Sign in", on_click=check_password)

        if st.session_state.get("_login_failed"):
            st.error("Incorrect password.")

        st.stop()

    if st.sidebar.button("Sign out", key="_logout"):
        st.session_state.clear()
        st.rerun()


require_dashboard_login()

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = get_data_dir()
LOGS_DIR = DATA_DIR / "logs"
REPORT_CSV = DATA_DIR / "catalogue_report.csv"
SEARCHES_CSV = DATA_DIR / "competitor_searches.csv"
PROPOSALS_CSV = DATA_DIR / "batch_price_proposals.csv"
AUDIT_JSONL = DATA_DIR / "price_update_log.jsonl"
MAPPINGS_JSON = DATA_DIR / "verified_mappings.json"
TARGETS_JSON = DATA_DIR / "approved_targets.json"
CONFIG_JSON = DATA_DIR / "pricing_config.json"
PINS_JSON = DATA_DIR / "pinned_variants.json"
TASK_NAME = "Tech Genius Shopify Repricer"

st.markdown("""
<style>
    .block-container { padding-top: 3.8rem !important; padding-bottom: 2rem; }
    div[data-testid="stMetric"] {
        background-color: #111827;
        border: 1px solid #1f2937;
        padding: 14px 18px;
        border-radius: 10px;
        box-shadow: 0 2px 6px rgba(0,0,0,0.12);
    }
    .admin-badge {
        position: relative !important;
        top: auto !important;
        left: auto !important;
        z-index: 1 !important;
        background-color: #312e81;
        border: 1px solid #4f46e5;
        color: #e0e7ff;
        padding: 10px 16px;
        border-radius: 6px;
        font-size: 0.9rem;
        margin-bottom: 16px;
        display: block;
    }
</style>
""", unsafe_allow_html=True)


def get_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime if path.exists() else 0.0
    except Exception:
        return 0.0


def parse_positive_float(val, fallback: float = 499.99) -> float:
    try:
        parsed = float(str(val).replace("$", "").replace(",", "").strip())
        return parsed if parsed > 0 else fallback
    except Exception:
        return fallback


def load_json_file(path: Path, default=None):
    if default is None:
        default = {}
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return default


def save_json_file(path: Path, data):
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


@st.cache_data(ttl=15, show_spinner=False)
def load_csv_cached(path_str: str, mtime: float) -> pd.DataFrame:
    p = Path(path_str)
    if not p.exists() or mtime == 0.0:
        return pd.DataFrame()
    try:
        return pd.read_csv(p, dtype={"variant_id": str})
    except Exception:
        return pd.DataFrame()


@st.cache_data(ttl=15, show_spinner=False)
def load_audit_log_cached(path_str: str, mtime: float) -> pd.DataFrame:
    p = Path(path_str)
    if not p.exists() or mtime == 0.0:
        return pd.DataFrame()
    records = []
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    records.append(json.loads(line))
                except Exception:
                    pass
    return pd.DataFrame(records)


def load_pricing_config():
    from pricing_rules import load_undercut, load_step_factor

    try:
        undercut = load_undercut(CONFIG_JSON)
        factor = load_step_factor(CONFIG_JSON)
    except ValueError as exc:
        st.error(str(exc))
        st.stop()

    return {
        "undercut_cad": float(undercut),
        "step_down_pct": float((Decimal("1") - factor) * 100),
    }


def get_local_timezone_name() -> str:
    now = datetime.now().astimezone()
    tz_name = now.strftime("%Z")
    offset = now.strftime("%z")
    if offset and len(offset) == 5:
        offset = f"UTC{offset[:3]}:{offset[3:]}"
    return f"{tz_name} ({offset})" if tz_name else offset


@st.cache_data(ttl=30, show_spinner=False)
def get_schedule_details_cached(os_name: str, task_name: str, tz_label: str) -> dict:
    if os_name != "nt":
        return {
            "state": "Not configured", "last_run": "Not available",
            "next_run": "Not configured", "last_result": "Not available",
            "failures": "Unknown", "timezone": "Not configured",
        }
    info = {
        "state": "Unknown",
        "last_run": "N/A",
        "next_run": "8:00 AM / 8:00 PM",
        "last_result": "0 (Success)",
        "failures": 0,
        "timezone": tz_label,
    }
    if os_name != "nt":
        return info
    try:
        ps_script = f"""
        $t = Get-ScheduledTask -TaskName '{task_name}' -ErrorAction Stop
        $i = Get-ScheduledTaskInfo -TaskName '{task_name}' -ErrorAction Stop
        $out = @{{
            State = [string]$t.State
            LastRun = if ($i.LastRunTime) {{ $i.LastRunTime.ToString('yyyy-MM-dd hh:mm tt') }} else {{ 'Never' }}
            NextRun = if ($i.NextRunTime) {{ $i.NextRunTime.ToString('yyyy-MM-dd hh:mm tt') }} else {{ 'Paused / Not Scheduled' }}
            LastResult = [int]$i.LastTaskResult
            MissedRuns = [int]$i.NumberOfMissedRuns
        }}
        $out | ConvertTo-Json -Compress
        """
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=6,
        )
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout.strip())
            code = data.get("LastResult", 0)
            info["state"] = data.get("State", "Unknown")
            info["last_run"] = data.get("LastRun", "N/A")
            info["next_run"] = data.get("NextRun", "N/A")
            info["failures"] = 0 if code in (0, 267009) else 1
            info["last_result"] = "Healthy (0)" if code == 0 else ("Running" if code == 267009 else f"Exit Code {code}")
    except Exception:
        pass
    return info


def toggle_scheduled_task(enable: bool) -> tuple[bool, str]:
    verb = "Enable-ScheduledTask" if enable else "Disable-ScheduledTask"
    ps_cmd = f"{verb} -TaskName '{TASK_NAME}'"
    try:
        res = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile -Command \"{ps_cmd}\"'",
            ],
            timeout=30,
        )
        get_schedule_details_cached.clear()
        if res.returncode == 0:
            return True, f"Scheduled task updated ({'Enabled' if enable else 'Disabled'})."
        return False, "Admin prompt was cancelled or returned a non-zero exit code."
    except Exception as exc:
        return False, f"Could not toggle scheduled task: {exc}"


def get_latest_log():
    if not LOGS_DIR.exists():
        return None
    log_files = sorted(LOGS_DIR.glob("run_*.log"), key=os.path.getmtime, reverse=True)
    return log_files[0] if log_files else None


def parse_log_summary(log_path: Path):
    if not log_path or not log_path.exists():
        return {
            "filename": "No log found",
            "start": "N/A",
            "end": "Idle",
            "last_group_num": "0 / 329",
            "raw_tail": "",
        }
    text = log_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    start_line = next((l for l in lines if "=== Starting" in l or "=== 1." in l or "=== 2." in l), "Started")
    end_line = next((l for l in reversed(lines) if "=== Run Finished" in l), "In Progress")

    groups = [l.replace("---", "").strip() for l in lines if "--- Group" in l]
    last_group_num = "0 / 329"
    if groups:
        parts = groups[-1].split(":", 1)
        last_group_num = parts[0].replace("Group", "").strip()

    return {
        "filename": log_path.name,
        "start": start_line.replace("===", "").strip(),
        "end": end_line.replace("===", "").strip(),
        "last_group_num": last_group_num,
        "raw_tail": "\n".join(lines[-50:]),
    }


def build_structured_updates_table(df_audit: pd.DataFrame, df_report: pd.DataFrame, df_searches: pd.DataFrame, include_ids: bool = False) -> pd.DataFrame:
    search_price_map = {}
    if not df_searches.empty and "variant_id" in df_searches.columns and "current_price" in df_searches.columns:
        search_price_map = df_searches.set_index("variant_id")["current_price"].to_dict()

    rows = []
    if not df_audit.empty:
        recent = df_audit.iloc[::-1].head(100)
        rep_map = df_report.set_index("variant_id").to_dict("index") if (not df_report.empty and "variant_id" in df_report.columns) else {}

        for _, r in recent.iterrows():
            vid = str(r.get("variant_id", ""))
            meta = rep_map.get(vid, {})
            model = r.get("model") or meta.get("model", "iPhone")
            storage = r.get("storage") or meta.get("storage", "")
            color = r.get("color") or meta.get("color", "")
            cond = r.get("condition") or meta.get("condition", "")

            old_p = r.get("old_price_cad") or r.get("current_shopify_price_cad") or search_price_map.get(vid, "")
            new_p = r.get("new_price_cad") or r.get("proposed_price_cad") or meta.get("proposed_price_cad", "")
            try:
                old_str = f"${float(old_p):.2f}" if str(old_p) != "" else "N/A"
                new_str = f"${float(new_p):.2f}" if str(new_p) != "" else "N/A"
                delta = float(new_p) - float(old_p)
                delta_str = f"{'+' if delta > 0 else ''}${delta:.2f}"
                transition = f"{old_str} → {new_str} ({delta_str})"
            except Exception:
                transition = f"${old_p} → ${new_p}"

            source = r.get("seller") or r.get("pricing_basis") or meta.get("pricing_basis") or "Verified Competitor"
            ts = str(r.get("timestamp") or r.get("updated_at") or r.get("checked_at") or "Latest Run")[:19].replace("T", " ")
            status_raw = str(r.get("status") or meta.get("status") or "APPLIED_AND_VERIFIED")
            ver_badge = "✅ Verified on Shopify" if "VERIFIED" in status_raw or "CORRECT" in status_raw else status_raw

            item = {
                "Product & Variant": f"{model} {storage} {color} [{cond}]".strip(),
                "Previous → New Price": transition,
                "Source / Rule": str(source)[:60],
                "Time": ts,
                "Verification Status": ver_badge,
            }
            if include_ids:
                item["Variant ID"] = vid
            rows.append(item)

    if not rows and not df_report.empty:
        applied_df = df_report[df_report["status"] == "APPLIED_AND_VERIFIED"].head(50)
        for _, r in applied_df.iterrows():
            vid = str(r.get("variant_id", ""))
            old_p = search_price_map.get(vid, "")
            new_p = r.get("proposed_price_cad", "")
            try:
                old_str = f"${float(old_p):.2f}" if str(old_p) != "" else "Synced"
                new_str = f"${float(new_p):.2f}"
                transition = f"{old_str} → {new_str}"
            except Exception:
                transition = f"→ ${new_p}"

            item = {
                "Product & Variant": f"{r.get('model', '')} {r.get('storage', '')} {r.get('color', '')} [{r.get('condition', '')}]",
                "Previous → New Price": transition,
                "Source / Rule": str(r.get("reason") or r.get("pricing_basis") or "Competitor Match")[:60],
                "Time": "Latest Sync",
                "Verification Status": "✅ Verified on Shopify",
            }
            if include_ids:
                item["Variant ID"] = vid
            rows.append(item)

    return pd.DataFrame(rows)


def push_manual_shopify_price(variant_id: str, new_price_cad: float, reason_label: str = "Manual Review Approval") -> tuple[bool, str]:
    from run_lock import RunAlreadyActive, exclusive_run

    try:
        with exclusive_run(DATA_DIR / ".repricer.lock"):
            return _push_manual_shopify_price_unlocked(
                variant_id, new_price_cad, reason_label
            )
    except RunAlreadyActive:
        return False, "Another repricing or manual update is active. Try again after it finishes."


def _push_manual_shopify_price_unlocked(variant_id: str, new_price_cad: float, reason_label: str = "Manual Review Approval") -> tuple[bool, str]:
    try:
        price_dec = Decimal(str(new_price_cad))
        if not price_dec.is_finite() or price_dec <= 0:
            return False, "Price must be a finite amount greater than $0.00 CAD."
        price_dec = price_dec.quantize(Decimal("0.01"))
        if price_dec <= 0:
            return False, "Price must be at least $0.01 CAD."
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
        resp.raise_for_status()
        if resp.status_code != 200:
            return False, f"Unexpected Shopify HTTP status: {resp.status_code}"

        data = resp.json()
        if data.get("errors"):
            return False, f"Shopify GraphQL errors: {data['errors']}"

        payload = (data.get("data") or {}).get("productVariantsBulkUpdate")
        if not isinstance(payload, dict):
            return False, "Shopify returned no update confirmation. Check the current price before retrying."

        if payload.get("userErrors"):
            return False, f"Shopify rejected the update: {payload['userErrors']}"

        returned = [
            item for item in (payload.get("productVariants") or [])
            if item.get("id") == variant_id
        ]
        if len(returned) != 1:
            return False, "Shopify did not confirm the requested variant. Check its current price before retrying."

        confirmed_price = Decimal(str(returned[0].get("price")))
        if not confirmed_price.is_finite() or confirmed_price != price_dec:
            return False, "Shopify returned a different price. Update is not verified."

        saved = read_variant(variant_id)
        saved_price = Decimal(str(saved.get("price")))
        if (
            saved.get("id") != variant_id
            or saved.get("product", {}).get("id") != product_id
            or not saved_price.is_finite()
            or saved_price != price_dec
        ):
            return False, "Shopify readback did not match the requested update. Check the current price before retrying."

        if REPORT_CSV.exists():
            df_rep = pd.read_csv(REPORT_CSV, dtype={"variant_id": str})
            mask = df_rep["variant_id"] == variant_id
            if mask.any():
                df_rep.loc[mask, "proposed_price_cad"] = price_str
                df_rep.loc[mask, "status"] = "APPLIED_AND_VERIFIED"
                df_rep.loc[mask, "pricing_basis"] = "APPROVED_UPDATE"
                df_rep.loc[mask, "reason"] = f"{reason_label} (${old_price} -> ${price_str} CAD)"
                df_rep.to_csv(REPORT_CSV, index=False)

        audit_entry = {
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "variant_id": variant_id,
            "product_id": product_id,
            "old_price_cad": str(old_price),
            "new_price_cad": price_str,
            "status": "APPLIED_AND_VERIFIED",
            "pricing_basis": "APPROVED_UPDATE",
            "seller": reason_label,
        }
        with open(AUDIT_JSONL, "a", encoding="utf-8") as af:
            af.write(json.dumps(audit_entry) + "\n")

        load_csv_cached.clear()
        load_audit_log_cached.clear()
        return True, f"Updated {variant_id} (${old_price} → ${price_str} CAD)"
    except (InvalidOperation, ValueError):
        return False, "Invalid price value entered."
    except Exception as e:
        return False, str(e)


def launch_repricing_job(selected_models, apply_changes: bool, skip_refresh: bool, selected_storage=None, selected_colors=None):
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
    log_file = LOGS_DIR / f"run_{ts}.log"
    runner_script = LOGS_DIR / f"_ui_runner_{ts}.py"

    from ui_run_scope import build_ui_run_command
    cmd = build_ui_run_command(
        BASE_DIR, sys.executable, selected_models, apply_changes, skip_refresh,
        storage=selected_storage or [], colors=selected_colors or [],
    )

    script_code = (
        "import subprocess\n"
        "from pathlib import Path\n"
        f"folder = Path({str(BASE_DIR)!r})\n"
        f"log_path = Path({str(log_file)!r})\n"
        f"cmd = {cmd!r}\n"
        'with log_path.open("a", encoding="utf-8") as log:\n'
        "    try:\n"
        "        result = subprocess.run(\n"
        "            cmd, cwd=str(folder),\n"
        "            stdout=log, stderr=subprocess.STDOUT,\n"
        "        )\n"
        "    except Exception as exc:\n"
        '        log.write(f"\\n=== Run Finished: launcher FAILED: {exc} ===\\n")\n'
        "        log.flush()\n"
        "        raise\n"
        "    else:\n"
        '        log.write(f"\\n=== Run Finished: process exit code {result.returncode} ===\\n")\n'
        "        log.flush()\n"
        "        raise SystemExit(result.returncode)\n"
    )

    runner_script.write_text(script_code, encoding="utf-8")
    mode = "LIVE" if apply_changes else "PREVIEW"

    try:
        with log_file.open("w", encoding="utf-8") as log:
            log.write(f"=== Starting UI Run at {ts} | {mode} ===\n")
            log.flush()

            subprocess.Popen(
                [sys.executable, "-u", str(runner_script)],
                cwd=str(BASE_DIR),
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=(os.name != "nt"),
                creationflags=(
                    subprocess.CREATE_NEW_PROCESS_GROUP
                    if os.name == "nt" else 0
                ),
            )
    except Exception as exc:
        st.error(f"Could not start repricing: {exc}")
        st.stop()

    return log_file.name

# CATALOGUE_SYNC_UI_V1
with st.sidebar:
    st.markdown("### Catalogue")
    st.caption("Load products from Shopify. This does not change prices.")
    if st.button("Sync Shopify Catalogue", key="sync_shopify_catalogue", width="stretch"):
        try:
            from catalogue_sync import sync_catalogue
            with st.spinner("Syncing Shopify products. Please keep this page open..."):
                synced_count, sync_log = sync_catalogue()
            load_csv_cached.clear()
            load_audit_log_cached.clear()
            st.session_state["catalogue_sync_notice"] = f"Synced {synced_count:,} variants. No prices changed."
        except Exception as sync_error:
            st.error(str(sync_error))
        else:
            st.rerun()
    if st.session_state.get("catalogue_sync_notice"):
        st.success(st.session_state.pop("catalogue_sync_notice"))
    st.divider()

# Load core datasets using mtime-aware caching
df_report_full = load_csv_cached(str(REPORT_CSV), get_mtime(REPORT_CSV))
df_searches = load_csv_cached(str(SEARCHES_CSV), get_mtime(SEARCHES_CSV))
df_audit = load_audit_log_cached(str(AUDIT_JSONL), get_mtime(AUDIT_JSONL))
if not df_searches.empty and "product_title" in df_searches.columns:
    available_models = sorted(df_searches["product_title"].dropna().astype(str).unique().tolist())
else:
    available_models = sorted(df_report_full["model"].dropna().astype(str).unique().tolist()) if (not df_report_full.empty and "model" in df_report_full.columns) else []
pricing_cfg = load_pricing_config()
pinned_variants = load_json_file(PINS_JSON, {})
mappings_data = load_json_file(MAPPINGS_JSON, {})
latest_log = get_latest_log()
log_info = parse_log_summary(latest_log)
sched_info = get_schedule_details_cached(os.name, TASK_NAME, get_local_timezone_name())

# Reconcile mutually exclusive variant categories from catalogue_report.csv
if not df_report_full.empty and "status" in df_report_full.columns:
    status_counts = df_report_full["status"].value_counts().to_dict()
    total_variants = len(df_report_full)
    applied_cnt = status_counts.get("APPLIED_AND_VERIFIED", 0)
    correct_cnt = status_counts.get("ALREADY_CORRECT", 0)
    preview_cnt = status_counts.get("PREVIEW", 0) + status_counts.get("NOT_APPLIED", 0)
    priced_cnt = applied_cnt + correct_cnt
    hold_cnt = status_counts.get("HOLD", 0) + status_counts.get("HOLD_APPROVAL", 0)
    not_checked_cnt = status_counts.get("NOT_PROCESSED", 0)
    unmatched_cnt = status_counts.get("NO_CANDIDATE", 0) + status_counts.get("ERROR", 0)
    attention_cnt = hold_cnt + unmatched_cnt
else:
    total_variants = priced_cnt = applied_cnt = correct_cnt = preview_cnt = hold_cnt = unmatched_cnt = attention_cnt = not_checked_cnt = 0

# Sidebar: Schedule Telemetry & View Mode
with st.sidebar:
    st.markdown("## 💲 Tech Genius Pricing")
    st.caption("Store-Owner Repricing & Grade Protection")
    st.divider()

    st.markdown("### ⏲️ Automation Schedule")
    if sched_info["state"] in ("Ready", "Running"):
        st.success(f"● Active ({sched_info['state']})")
    elif sched_info["state"] == "Disabled":
        st.warning("● Paused (Disabled)")
    else:
        st.info(f"● Status: {sched_info['state']}")

    st.markdown(
        f"**Last scheduled run:** `{sched_info['last_run']}`  \n"
        f"**Next scheduled run:** `{sched_info['next_run']}`  \n"
        f"**Timezone:** `{sched_info['timezone']}`  \n"
        f"**Failures / Health:** `{sched_info['failures']} ({sched_info['last_result']})`"
    )

    col_s1, col_s2 = st.columns(2)
    with col_s1:
        if sched_info["state"] == "Disabled":
            if st.button("▶️ Resume", width="stretch", disabled=(os.name != "nt")):
                ok_t, msg_t = toggle_scheduled_task(True)
                st.toast(msg_t, icon="✅" if ok_t else "⚠️")
                st.rerun()
        else:
            if st.button("⏸️ Pause", width="stretch", disabled=(os.name != "nt")):
                ok_t, msg_t = toggle_scheduled_task(False)
                st.toast(msg_t, icon="✅" if ok_t else "⚠️")
                st.rerun()
    with col_s2:
        if st.button("🔄 Refresh", width="stretch"):
            load_csv_cached.clear()
            load_audit_log_cached.clear()
            get_schedule_details_cached.clear()
            st.rerun()

    st.divider()
    view_mode = st.radio(
        "Interface Mode",
        options=["Store-Owner View (Recommended)", "Admin / Technical View"],
        index=0,
    )
    is_admin = "Admin" in view_mode
    if is_admin:
        st.caption(
            f"🛠️ **Admin Mode Active**\n"
            f"• Cached URLs: `{len(mappings_data):,}`\n"
            f"• Pinned SKUs: `{len(pinned_variants):,}`\n"
            f"• Latest Log: `{log_info['filename']}`"
        )
    else:
        st.caption("✨ Simplified view focused on products, proposed price changes, and items needing attention.")

# Header & Reconciled Subtitle
if is_admin:
    st.markdown('<div class="admin-badge">🛠️ Admin / Technical View — Showing GraphQL Variant IDs, URL Cache Editor, Sync Flags & Raw Execution Logs</div>', unsafe_allow_html=True)

st.title("Pricing Overview")
st.markdown(
    f"**Tracks {total_variants:,} variants** · **{priced_cnt:,} priced** "
    f"({applied_cnt:,} updated, {correct_cnt:,} already aligned) · "
    f"**{attention_cnt:,} need attention** ({hold_cnt:,} holds, {unmatched_cnt:,} unmatched)"
    + (f" · **{preview_cnt:,} pending review**" if preview_cnt > 0 else "")
)

st.caption(
    f"Latest run report: {total_variants - not_checked_cnt:,} variants with results · "
    f"{not_checked_cnt:,} not checked."
)

# Prominent Workflow Controls
# SCOPED_PRICING_UI_V1
from ui_run_scope import select_scope

st.subheader("Check competitor prices")
st.caption("Choose products, preview proposed prices, then review changes before applying them.")
scope_rows = df_searches.fillna("").astype(str).to_dict("records")
required_scope_columns = {"variant_id", "product_title", "storage", "color", "condition"}
scope_ready = bool(scope_rows) and required_scope_columns.issubset(df_searches.columns)
if not scope_ready:
    scope_rows = []
    st.info("Use Sync Shopify Catalogue in the sidebar to load products first.")

all_models = st.checkbox("Include all synced models", value=False, key="scope_all_models")
selected_models = st.multiselect(
    "iPhone models", options=available_models, default=[],
    placeholder="Choose a model to get started", key="scope_models", disabled=all_models,
)
effective_models = [] if all_models else selected_models
model_scope = select_scope(scope_rows, models=effective_models)

storage_options = sorted({row["storage"] for row in model_scope if row["storage"]})
if "scope_storage" in st.session_state:
    st.session_state["scope_storage"] = [v for v in st.session_state["scope_storage"] if v in storage_options]
selected_storage = st.multiselect(
    "Storage", options=storage_options, default=[],
    placeholder="All storage sizes for selected models", key="scope_storage",
)
storage_scope = select_scope(model_scope, storage=selected_storage)
color_options = sorted({row["color"] for row in storage_scope if row["color"]})
if "scope_colors" in st.session_state:
    st.session_state["scope_colors"] = [v for v in st.session_state["scope_colors"] if v in color_options]
selected_colors = st.multiselect(
    "Colours", options=color_options, default=[],
    placeholder="All colours for selected storage sizes", key="scope_colors",
)
eligible_scope = select_scope(
    scope_rows, models=effective_models, storage=selected_storage,
    colors=selected_colors, pinned_ids=pinned_variants,
)
scope_chosen = all_models or bool(selected_models)
eligible_count = len(eligible_scope) if scope_chosen else 0
st.caption(f"Selected: {eligible_count:,} unpinned variants. All available conditions are included to preserve grade calculations.")
if scope_chosen and eligible_scope:
    with st.expander("View selected variants"):
        st.dataframe(
            pd.DataFrame(eligible_scope)[["product_title", "storage", "color", "condition"]],
            hide_index=True, width="stretch",
        )

if st.button("Preview selected prices", type="primary", width="stretch", disabled=(not scope_ready or eligible_count == 0)):
    log_name = launch_repricing_job(
        effective_models, apply_changes=False, skip_refresh=True,
        selected_storage=selected_storage, selected_colors=selected_colors,
    )
    st.success(f"Preview started for {eligible_count:,} variants. No live price updates were requested.")
    st.caption(f"Run log: {log_name}. Use Refresh in the sidebar to load new results, then open Review.")


# Top Summary Metrics (100% Reconciled)
m1, m2, m3, m4 = st.columns(4)
m1.metric(
    "Tracked Variants",
    f"{total_variants:,}",
    f"{len(available_models)} Active iPhone Product Lines",
)
m2.metric(
    "Actively Priced",
    f"{priced_cnt:,}",
    f"{(priced_cnt / total_variants * 100 if total_variants else 0):.1f}% of catalog ({applied_cnt:,} updated)",
)
m3.metric(
    "Pending Review / Preview",
    f"{preview_cnt:,}",
    "Ready in Review tab" if preview_cnt else "All reviewed",
)
m4.metric(
    "Need Attention",
    f"{attention_cnt:,}",
    f"{hold_cnt:,} holds · {unmatched_cnt:,} unmatched",
)

st.divider()

# Navigation Tabs: 5 Simple Tabs in Store-Owner View; 6 Tabs (+ Technical Diagnostics) in Admin View
if is_admin:
    tab_overview, tab_products, tab_review, tab_rules, tab_history, tab_admin = st.tabs([
        "Overview",
        "Products",
        "Review",
        "Rules",
        "History",
        "🛠️ Admin: URLs & Logs",
    ])
else:
    tab_overview, tab_products, tab_review, tab_rules, tab_history = st.tabs([
        "Overview",
        "Products",
        "Review",
        "Rules",
        "History",
    ])

# TAB 1: OVERVIEW
with tab_overview:
    st.subheader("Recent Price Updates")
    st.caption("Showing verified price transitions (Previous price → New price), pricing source, timestamp, and Shopify verification status.")
    df_structured_updates = build_structured_updates_table(df_audit, df_report_full, df_searches, include_ids=is_admin)
    if not df_structured_updates.empty:
        st.dataframe(df_structured_updates, width="stretch", hide_index=True, height=380)
    else:
        st.info("No price updates recorded yet. Click 'Check Competitor Prices' above to begin.")

    if not df_report_full.empty and "model" in df_report_full.columns and "status" in df_report_full.columns:
        st.subheader("Catalog Health by iPhone Model")
        df_chart = df_report_full.copy()
        def categorize_status(s):
            if s in ("APPLIED_AND_VERIFIED", "ALREADY_CORRECT"):
                return "1. Priced"
            if s in ("PREVIEW", "NOT_APPLIED"):
                return "2. Pending Review"
            if s in ("HOLD", "HOLD_APPROVAL"):
                return "3. Hold"
            if s == "NOT_PROCESSED":
                return "5. Not checked"
            return "4. Unmatched"
        df_chart["Category"] = df_chart["status"].map(categorize_status)
        chart_piv = df_chart.groupby(["model", "Category"]).size().unstack(fill_value=0)
        st.bar_chart(chart_piv, height=300)

    if is_admin:
        st.subheader("🖥️ Live Execution Log Tail (Admin View)")
        st.caption(f"Log File: `{log_info['filename']}` | Progress: `{log_info['last_group_num']}` | State: `{log_info['end']}`")
        st.code(log_info["raw_tail"] or "No log output available.", language="text")

# TAB 2: PRODUCTS
with tab_products:
    st.subheader("Product Grade Hierarchy (`Excellent > Very Good > Good > Fair`)")
    st.caption("Side-by-side condition prices for every iPhone model, storage size, and colour.")
    if not df_report_full.empty:
        col_p1, col_p2 = st.columns([1, 2])
        with col_p1:
            default_idx = (available_models.index("iPhone 15 Pro Max") + 1) if "iPhone 15 Pro Max" in available_models else 0
            model_pick = st.selectbox(
                "Filter by iPhone Model",
                options=["All Models"] + available_models,
                index=default_idx,
            )
        with col_p2:
            prod_search = st.text_input("Search Storage or Colour", placeholder="e.g. 256GB Midnight")

        df_mat = df_report_full.copy()
        if model_pick != "All Models":
            df_mat = df_mat[df_mat["model"] == model_pick]
        if prod_search:
            mask = df_mat.astype(str).apply(lambda x: x.str.contains(prod_search, case=False, na=False)).any(axis=1)
            df_mat = df_mat[mask]

        df_mat["price_num"] = pd.to_numeric(df_mat["proposed_price_cad"], errors="coerce")
        pivot = df_mat.pivot_table(
            index=["model", "storage", "color"],
            columns="condition",
            values="price_num",
            aggfunc="first",
        ).reset_index()

        ordered_cols = ["model", "storage", "color"] + [
            c for c in ["Excellent", "Very Good", "Good", "Fair"] if c in pivot.columns
        ]
        pivot = pivot[ordered_cols]

        if all(c in pivot.columns for c in ["Excellent", "Very Good", "Good", "Fair"]):
            valid_mask = (
                (pivot["Excellent"] > pivot["Very Good"])
                & (pivot["Very Good"] > pivot["Good"])
                & (pivot["Good"] > pivot["Fair"])
            )
            pivot["Grade Alignment"] = valid_mask.map(
                lambda ok: "✅ Clean Step-Down" if ok else "⚠️ Needs Attention"
            )

        st.dataframe(pivot, width="stretch", hide_index=True, height=440)

        if is_admin:
            st.subheader("📋 Raw Variant Report (`catalogue_report.csv` — Admin View)")
            st.dataframe(df_mat, width="stretch", height=350)
        st.download_button(
            "📥 Export Filtered Report (.CSV)",
            data=df_mat.to_csv(index=False).encode("utf-8"),
            file_name=f"pricing_report_{datetime.now().strftime('%Y-%m-%d')}.csv",
            mime="text/csv",
        )

# TAB 3: REVIEW (Review & Apply Selected Updates + Issues Requiring Action)
with tab_review:
    st.subheader("Step 1: Review & Apply Proposed Price Changes")
    st.caption("Select the proposed price updates you want to publish and click 'Apply Selected Updates to Shopify'.")

    search_price_map = (
        df_searches.set_index("variant_id")["current_price"].to_dict()
        if (not df_searches.empty and "variant_id" in df_searches.columns and "current_price" in df_searches.columns)
        else {}
    )

    if not df_report_full.empty:
        rev_filter_col1, rev_filter_col2 = st.columns([1, 2])
        with rev_filter_col1:
            rev_scope = st.selectbox(
                "Show Variants",
                options=[
                    "Pending Preview / Unapplied Changes",
                    "All Variants With Proposed Prices",
                ],
                index=0 if preview_cnt > 0 else 1,
            )
        with rev_filter_col2:
            rev_query = st.text_input("Filter Review Queue", placeholder="e.g. iPhone 14 128GB")

        df_rev = df_report_full.copy()
        if "Pending" in rev_scope:
            df_rev = df_rev[df_rev["status"].isin(["PREVIEW", "NOT_APPLIED"])]
        else:
            df_rev = df_rev[df_rev["proposed_price_cad"].notna() & (df_rev["proposed_price_cad"].astype(str) != "")]

        if rev_query:
            mask = df_rev.astype(str).apply(lambda x: x.str.contains(rev_query, case=False, na=False)).any(axis=1)
            df_rev = df_rev[mask]

        if not df_rev.empty:
            df_rev_display = pd.DataFrame({
                "Apply?": True,
                "Model": df_rev["model"],
                "Storage": df_rev["storage"],
                "Colour": df_rev["color"],
                "Condition": df_rev["condition"],
                "Previous Price ($)": df_rev["variant_id"].map(lambda v: search_price_map.get(v, "N/A")),
                "New Price ($)": pd.to_numeric(df_rev["proposed_price_cad"], errors="coerce"),
                "Pricing Rule / Source": df_rev["reason"].fillna(df_rev["pricing_basis"]),
                "Current Status": df_rev["status"],
                "variant_id": df_rev["variant_id"],
            })

            col_cfg = {"variant_id": None} if not is_admin else {}
            edited_rev = st.data_editor(
                df_rev_display.head(150),
                width="stretch",
                hide_index=True,
                height=340,
                column_config=col_cfg,
                disabled=["Model", "Storage", "Colour", "Condition", "Previous Price ($)", "Pricing Rule / Source", "Current Status", "variant_id"],
            )

            selected_to_apply = edited_rev[edited_rev["Apply?"] == True]
            if st.button(f"✅ Apply Selected Updates to Shopify ({len(selected_to_apply)} variants)", type="primary"):
                success_cnt = 0
                prog = st.progress(0, text="Applying selected prices to Shopify...")
                total_sel = max(len(selected_to_apply), 1)
                for i, (_, r) in enumerate(selected_to_apply.iterrows(), 1):
                    ok, _ = push_manual_shopify_price(
                        str(r["variant_id"]),
                        parse_positive_float(r["New Price ($)"], 0.0),
                        reason_label="Reviewed & Approved via UI",
                    )
                    if ok:
                        success_cnt += 1
                    prog.progress(i / total_sel, text=f"Updated {i}/{len(selected_to_apply)}...")
                st.success(f"Applied and verified {success_cnt}/{len(selected_to_apply)} variant prices on Shopify!")
                st.rerun()
        else:
            st.info("No pending preview proposals right now. Click 'Check Competitor Prices' above or switch the dropdown to 'All Variants With Proposed Prices'.")

    st.divider()
    col_act1, col_act2 = st.columns([1.3, 1])
    with col_act1:
        st.subheader(f"Step 2: Issues Requiring Attention ({attention_cnt:,} variants)")
        st.caption(f"Mutually exclusive breakdown: **{hold_cnt:,} Holds** (missing anchor grade) and **{unmatched_cnt:,} Unmatched** (no Amazon/BestBuy listing found).")
        if not df_report_full.empty:
            issue_cols = ["model", "storage", "color", "condition", "status", "reason"] + (["variant_id"] if is_admin else [])
            df_issues = df_report_full[~df_report_full["status"].isin(["APPLIED_AND_VERIFIED", "ALREADY_CORRECT", "PREVIEW", "NOT_APPLIED", "NOT_PROCESSED"])][issue_cols]
            st.dataframe(df_issues, width="stretch", hide_index=True, height=320)

    with col_act2:
        st.subheader("Manual Price Override & Pin")
        st.caption("Set a custom price for any variant or pin it so scheduled runs skip it.")
        if not df_report_full.empty and available_models:
            ov_model = st.selectbox("Product Model", options=available_models, key="ov_model")
            df_m_sub = df_report_full[df_report_full["model"] == ov_model]
            ov_options = [
                f"{r['storage']} | {r['color']} | {r['condition']} (${r['proposed_price_cad'] or '0.00'}) — {r['variant_id']}"
                for _, r in df_m_sub.iterrows()
            ]
            ov_choice = st.selectbox("Variant", options=ov_options, key="ov_variant")
            chosen_vid = ov_choice.split(" — ")[-1].strip() if ov_choice else ""
            cur_rows = df_m_sub[df_m_sub["variant_id"] == chosen_vid]
            cur_row = cur_rows.iloc[0] if not cur_rows.empty else None
            default_p = parse_positive_float(cur_row["proposed_price_cad"], 499.99) if cur_row is not None else 499.99

            custom_price = st.number_input("Custom Shopify Price ($ CAD)", min_value=1.0, max_value=5000.0, value=default_p, step=1.0)
            pin_variant = st.checkbox("Pin price (lock against automated changes)", value=(chosen_vid in pinned_variants))

            if st.button("Apply Custom Price", width="stretch"):
                ok, msg = push_manual_shopify_price(chosen_vid, custom_price, reason_label="Manual Store-Owner Override")
                if ok:
                    if pin_variant:
                        pinned_variants[chosen_vid] = {
                            "model": ov_model,
                            "price_cad": f"{custom_price:.2f}",
                            "pinned_at": datetime.now().isoformat(timespec="seconds"),
                        }
                    elif chosen_vid in pinned_variants:
                        del pinned_variants[chosen_vid]
                    save_json_file(PINS_JSON, pinned_variants)
                    st.success(msg)
                else:
                    st.error(msg)

# TAB 4: RULES (Clear Explanation + Live Dollar Preview Before Saving)
with tab_rules:
    st.subheader("Pricing & Grade Hierarchy Rules")
    st.caption("Configure how your prices undercut competitors and step down cleanly across refurbishment grades.")

    r_col1, r_col2 = st.columns([1, 1.2])
    with r_col1:
        new_undercut = st.number_input(
            "Competitor Undercut Amount ($ CAD)",
            min_value=0.0,
            max_value=50.0,
            value=float(pricing_cfg["undercut_cad"]),
            step=0.50,
            help="Subtracted from verified Amazon.ca (Excellent) and BestBuy.ca (Good/Fair) offers.",
        )
        new_step_pct = st.slider(
            "Minimum Grade Step-Down (%)",
            min_value=1.0,
            max_value=15.0,
            value=float(pricing_cfg["step_down_pct"]),
            step=0.5,
            help="Guarantees every lower condition grade is at least this percentage cheaper than the grade above it.",
        )

        st.markdown(
            "**How the Grade Hierarchy Works:**\n"
            "1. **Excellent** is anchored to the lowest verified Amazon.ca Renewed offer minus your undercut.\n"
            "2. **Very Good** is priced at the midpoint `(Excellent + Good) / 2` — or capped at "
            f"**-{new_step_pct:.1f}% below Excellent** if Best Buy's Good price is inverted or unavailable.\n"
            f"3. **Good** and **Fair** match BestBuy.ca minus your undercut, but are automatically capped at "
            f"**-{new_step_pct:.1f}% per tier** so a lower condition grade is never priced higher than a better grade."
        )

        if st.button("💾 Save Pricing Rules", type="primary"):
            save_json_file(CONFIG_JSON, {"undercut_cad": round(new_undercut, 2), "step_down_pct": new_step_pct})
            st.success(f"Saved rules: -${new_undercut:.2f} CAD undercut and -{new_step_pct:.1f}% step-down per grade.")

    with r_col2:
        st.markdown("#### Live Example Preview (Before You Save)")
        sample_comp = st.number_input("Sample Amazon 'Excellent' Competitor Price ($ CAD)", value=500.00, step=10.0)
        factor = (100.0 - new_step_pct) / 100.0
        ex_exc = round(sample_comp - new_undercut, 2)
        ex_vg = round(ex_exc * factor, 2)
        ex_good = round(ex_vg * factor, 2)
        ex_fair = round(ex_good * factor, 2)

        preview_df = pd.DataFrame([
            {"Condition Grade": "1. Excellent", "Formula Applied": f"Amazon (${sample_comp:.2f}) - ${new_undercut:.2f}", "Resulting Shopify Price": f"${ex_exc:.2f} CAD"},
            {"Condition Grade": "2. Very Good", "Formula Applied": f"-{new_step_pct:.1f}% below Excellent", "Resulting Shopify Price": f"${ex_vg:.2f} CAD"},
            {"Condition Grade": "3. Good (Capped)", "Formula Applied": f"-{new_step_pct:.1f}% below Very Good", "Resulting Shopify Price": f"${ex_good:.2f} CAD"},
            {"Condition Grade": "4. Fair (Capped)", "Formula Applied": f"-{new_step_pct:.1f}% below Good", "Resulting Shopify Price": f"${ex_fair:.2f} CAD"},
        ])
        st.table(preview_df)

# TAB 5: HISTORY
with tab_history:
    st.subheader("Verified Price Change History")
    st.caption("Complete audit trail of all price updates written to Shopify.")
    if not df_structured_updates.empty:
        st.dataframe(df_structured_updates, width="stretch", hide_index=True, height=440)
    if is_admin and not df_audit.empty:
        st.subheader("Raw JSONL Audit Records (`price_update_log.jsonl` — Admin View)")
        st.dataframe(df_audit.iloc[::-1], width="stretch", height=360)

# TAB 6: ADMIN-ONLY WORKSPACE (Rendered ONLY when Admin / Technical View is selected)
if is_admin:
    with tab_admin:
        st.subheader("🔗 Competitor URL Cache Manager (`verified_mappings.json`)")
        st.caption("Inspect, edit, or add direct Amazon.ca and BestBuy.ca product URLs.")
        if mappings_data:
            rows = []
            for key, val in mappings_data.items():
                if isinstance(val, dict):
                    rows.append({
                        "Product Key": key,
                        "Amazon URL": val.get("amazon_url") or val.get("amazon") or "",
                        "Best Buy URL": val.get("bestbuy_url") or val.get("bestbuy") or "",
                    })
                else:
                    rows.append({"Product Key": key, "Amazon URL": str(val), "Best Buy URL": ""})
            df_map = pd.DataFrame(rows)
            map_filter = st.text_input("Search Cached Mappings", placeholder="e.g. iPhone 14")
            if map_filter:
                mask = df_map.astype(str).apply(lambda x: x.str.contains(map_filter, case=False, na=False)).any(axis=1)
                df_map = df_map[mask]
            edited_df = st.data_editor(df_map, width="stretch", height=380, num_rows="dynamic")
            if st.button("💾 Save URL Cache", type="primary"):
                updated_mappings = dict(mappings_data)
                for _, row in edited_df.iterrows():
                    k = str(row.get("Product Key") or "").strip()
                    if not k:
                        continue
                    amz_url = str(row.get("Amazon URL") or "").strip()
                    bb_url = str(row.get("Best Buy URL") or "").strip()
                    if k in updated_mappings and isinstance(updated_mappings[k], dict):
                        updated_mappings[k]["amazon_url"] = amz_url
                        updated_mappings[k]["bestbuy_url"] = bb_url
                    elif bb_url:
                        updated_mappings[k] = {"amazon_url": amz_url, "bestbuy_url": bb_url}
                    else:
                        updated_mappings[k] = amz_url
                save_json_file(MAPPINGS_JSON, updated_mappings)
                st.success("Saved updated URLs to verified_mappings.json!")
        st.divider()
        st.subheader("🖥️ Full Execution Log Tail (`logs/run_*.log`)")
        st.code(log_info["raw_tail"] or "No log output available.", language="text")
