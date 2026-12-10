"""Read-only run presentation shared by the dashboard, Automation and Review."""
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo
import re
import time

ACTIVE_STATES = {"QUEUED", "RUNNING"}
LABELS = {
    "QUEUED": "Queued", "RUNNING": "Running", "SUCCESS": "Completed",
    "COMPLETED_WITH_HOLDS": "Completed with items needing attention",
    "FAILED": "Failed", "INTERRUPTED": "Interrupted — check results",
    "BLOCKED": "Blocked — check results", "CANCELLED": "Stopped or cancelled",
    "MISSED": "Missed scheduled time", "SKIPPED_BUSY": "Skipped — another cycle was active",
    "COMPLETE": "Preview complete", "APPLIED": "Applied", "APPLYING": "Applying — verification pending",
    "PREVIEW": "Proposed change", "ALREADY_CORRECT": "Already at the correct price",
    "APPLIED_AND_VERIFIED": "Applied and verified", "HOLD": "Held for review",
    "HOLD_APPROVAL": "Approval needed", "ERROR": "Check failed",
    "NO_CANDIDATE": "No verified match", "NOT_PROCESSED": "Not checked in this cycle",
}


def status_label(value):
    return LABELS.get(value, str(value).replace("_", " ").capitalize())


def local_time(value):
    if not value:
        return "Not available"
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            return str(value) + " (timezone unavailable)"
        return stamp.astimezone(ZoneInfo("America/Toronto")).strftime("%b %d, %I:%M %p %Z")
    except (ValueError, TypeError):
        return str(value)


def summary_text(summary):
    if not isinstance(summary, dict) or not summary:
        return "No result counts recorded yet"
    labels = {"PREVIEW": ("proposed change", "proposed changes"),
              "NO_CANDIDATE": ("item without a verified match", "items without verified matches")}
    parts = []
    for key, count in summary.items():
        if not isinstance(count, int) or not count:
            continue
        label = labels[key][0 if count == 1 else 1] if key in labels else status_label(key).lower()
        parts.append(f"{count:,} {label}")
    return " · ".join(parts)


def hold_reason(reason):
    text = str(reason or "")
    low = text.casefold()
    if any(word in low for word in ("timeout", "fetch failed", "search failed", "provider error", "access denied", "not an identifiable", "product sections are missing", "complete html")):
        return "Competitor page could not be verified. This item is held; inspect the run log for details."
    return text or "Needs review. See the run log for details."


def money(value):
    try:
        number = Decimal(str(value))
        return f"${number:,.2f}" if number.is_finite() else "Unavailable"
    except (InvalidOperation, ValueError, TypeError):
        return "Unavailable"


def price_change(previous, proposed):
    try:
        delta = Decimal(str(proposed)) - Decimal(str(previous))
        return f"{delta:+,.2f}" if delta.is_finite() else "Unavailable"
    except (InvalidOperation, ValueError, TypeError):
        return "Unavailable"


def application_rows(results, snapshot):
    """Resolve names against the exact applied preview, never a newer preview."""
    proposals = snapshot.get("proposals", {})
    reports = snapshot.get("reports", {})
    rows = []
    for result in results:
        vid = result.get("variant_id", "")
        item = proposals.get(vid) or reports.get(vid, {})
        rows.append({"Model": item.get("model") or item.get("product_title") or "Unknown product",
                     "Storage": item.get("storage", ""), "Colour": item.get("color", ""),
                     "Condition": item.get("condition", ""),
                     "Previous (CAD)": money(item.get("current_shopify_price_cad")),
                     "Preview price (CAD)": money(item.get("proposed_price_cad")),
                     "Result": status_label(result.get("status", "")),
                     "Details": result.get("reason", ""), "Variant ID": vid})
    return rows


def refresh_fragment(st, renderer, *args):
    """Only the status region ticks; settings and approval forms stay outside it."""
    return st.fragment(run_every=5)(renderer)(st, *args)


def check_session(st):
    # Fragment ticks bypass dashboard.py's top-level login check.
    if time.time() >= st.session_state.get("_login_until", 0):
        st.rerun()
        st.stop()


def refresh_on_completion(st, jobs):
    current = {j["job_id"]: j["state"] for j in jobs}
    old = st.session_state.get("_ui_watched_jobs", {})
    finished = any(state in ACTIVE_STATES and current.get(job_id) is not None
                   and current[job_id] not in ACTIVE_STATES for job_id, state in old.items())
    # Store first so the full rerun happens only once per observed transition.
    st.session_state["_ui_watched_jobs"] = current
    if finished:
        st.cache_data.clear()
        st.rerun()


def log_tail(path, limit=65536):
    with Path(path).open("rb") as handle:
        handle.seek(0, 2)
        size = handle.tell()
        handle.seek(max(0, size - limit))
        return handle.read(limit).decode("utf-8", errors="replace")


def preview_log_state(text):
    endings = re.findall(r"=== Run Finished: process exit code (-?\d+) ===", text)
    if endings:
        return "COMPLETE" if int(endings[-1]) == 0 else "FAILED"
    if "=== Run Finished: launcher FAILED:" in text:
        return "FAILED"
    return "WAITING"


def render_manual_progress(st, folder, log_name):
    refresh_fragment(st, _render_manual_progress, folder, log_name)


def _render_manual_progress(st, folder, log_name):
    check_session(st)
    # Only accept the generated log basename, never a path supplied by a client.
    if not re.fullmatch(r"run_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_\d{6}\.log", log_name):
        st.error("Invalid preview log name.")
        return
    try:
        text = log_tail(Path(folder) / "logs" / log_name)
    except OSError:
        st.warning("Preview log is not available yet. This panel checks every 5 seconds.")
        return
    state = preview_log_state(text)
    done_key = "_ui_finished_" + log_name
    if state != "WAITING" and not st.session_state.get(done_key):
        st.session_state[done_key] = True
        st.cache_data.clear()
        st.rerun()
    if state == "COMPLETE":
        st.success("Preview finished. Open Review to inspect proposed prices and any held items.")
    elif state == "FAILED":
        st.error("Preview stopped with an error. Inspect its log before running it again.")
    else:
        st.info("Waiting for preview completion · updates every 5 seconds. No live updates were requested.")
        groups = re.findall(r"--- Group (\d+)/(\d+): (.*?) ---", text)
        if groups:
            current, total, label = groups[-1]
            st.write(f"Checking group {current} of {total}: {label}")
        st.caption("If the service restarts, a missing completion marker does not confirm that the job is still running.")
    with st.expander("Preview log details"):
        st.code("\n".join(text.splitlines()[-60:]), language="text")


def preview_label(label):
    """Format the guard's existing label for display without altering its run ID."""
    parts = str(label).split(" · ")
    if len(parts) < 3:
        return str(label)
    return " · ".join([local_time(parts[0]), *parts[1:-1], status_label(parts[-1])])


def pricing_rule_label(value):
    return {"AMAZON_DERIVED_EXCELLENT": "Calculated from Excellent", "EXACT_COLOUR": "Matching colour offer", "AMAZON_FALLBACK_EXCELLENT": "Calculated fallback from Excellent", "AMAZON_DERIVED_VERY_GOOD": "Calculated Very Good", "AMAZON_GRADE_CAPPED": "Amazon offer capped by grade rule", "ESTIMATED_GRADE_PRICE": "Calculated from condition prices"}.get(value, str(value).replace("_", " ").capitalize())
