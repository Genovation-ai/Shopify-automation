"""Browser controls and truthful status for the persistent cloud scheduler."""
from datetime import datetime, time, timezone
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from automation_store import (ZONE, cycle_active, load_config, load_jobs, next_slot,
                              request_run, request_stop, save_config, scope_hash, selected_groups)


def local_time(value):
    if not value:
        return "Not available"
    try:
        return datetime.fromisoformat(value).astimezone(ZoneInfo(ZONE)).strftime("%b %d, %I:%M %p %Z")
    except (ValueError, TypeError):
        return str(value)


def worker_status(folder):
    path = Path(folder) / "automation_heartbeat.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        stamp = datetime.fromisoformat(data["heartbeat_at"])
        healthy = -5 <= (datetime.now(timezone.utc) - stamp).total_seconds() <= 20
        return healthy, data
    except (OSError, ValueError, KeyError, TypeError):
        return False, {}


def render_status(st, folder):
    st.markdown("### Automation schedule")
    try:
        config = load_config(folder)
        healthy, worker = worker_status(folder)
        active = cycle_active(folder)
        if not healthy:
            st.warning("Scheduler offline or restarting")
        elif worker.get("error"):
            st.error("Scheduler configuration error: " + worker["error"])
        elif active:
            st.info("Automation cycle running" + (" · future slots paused" if not config["enabled"] else ""))
        elif not (Path(folder) / "automation_schedule.json").exists():
            st.info("Schedule not configured")
        elif config["enabled"]:
            st.success("Schedule active · " + config["mode"])
        else:
            st.info("Schedule paused")
        upcoming = next_slot(config)
        label = upcoming.astimezone(ZoneInfo(ZONE)).strftime("%b %d, %I:%M %p %Z") if upcoming else "Paused"
        st.caption(f"Timezone: Toronto/Burlington · {ZONE}")
        st.write("Next planned run:", label)
        jobs = load_jobs(folder, 100)
        completed = next((job for job in jobs if job["state"] in {"SUCCESS", "COMPLETED_WITH_HOLDS"}), None)
        st.caption("Last completed cycle: " + (local_time(completed.get("finished_at")) + " · " + completed["state"] if completed else "No completed cycle yet"))
        if st.button("Pause future runs" if config["enabled"] else "Resume saved schedule", key="automation_toggle", width="stretch",
                     disabled=not (Path(folder) / "automation_schedule.json").exists()):
            save_config(folder, dict(config, enabled=not config["enabled"]))
            st.rerun()
        if st.button("Refresh dashboard", key="automation_refresh", width="stretch"):
            st.cache_data.clear()
            st.rerun()
    except Exception as error:
        st.error(str(error))


def render_controls(st, folder, searches):
    st.subheader("Automation")
    st.caption("Runs in Railway even when your browser and computer are closed. Pause prevents future cycles; stop requests take effect after the current grade group.")
    try:
        config = load_config(folder)
    except Exception as error:
        st.error(str(error))
        return
    if searches.empty:
        st.info("Sync the Shopify catalogue before configuring automation.")
        return
    rows = searches.fillna("").astype(str).to_dict("records")
    models = sorted({row["product_title"] for row in rows})
    st.write("Schedule timezone: Toronto/Burlington (America/Toronto); daylight saving is handled automatically.")
    clocks = [time.fromisoformat(clock) for clock in config["times"]]
    first = st.time_input("First daily run", value=clocks[0], key="auto_first_time")
    second = st.time_input("Second daily run", value=clocks[1], key="auto_second_time")
    mode = st.selectbox("Scheduled mode", ["PREVIEW", "AUTOMATIC"], index=0 if config["mode"] == "PREVIEW" else 1,
                        format_func=lambda value: "Preview for review" if value == "PREVIEW" else "Automatically apply and verify eligible prices", key="auto_mode")
    all_models = st.checkbox("Include all synced models in scheduled runs", value=config["all_models"], key="auto_all_models")
    chosen_models = st.multiselect("Scheduled iPhone models", models,
        default=[m for m in config["models"] if m in models], disabled=all_models, key="auto_models")
    peers = [row for row in rows if all_models or row["product_title"] in chosen_models]
    sizes = sorted({row["storage"] for row in peers})
    if "auto_storage" in st.session_state:
        st.session_state["auto_storage"] = [s for s in st.session_state["auto_storage"] if s in sizes]
    storage = st.multiselect("Scheduled storage sizes", sizes, default=[s for s in config["storage"] if s in sizes], placeholder="Empty means all sizes", key="auto_storage")
    colours = sorted({row["color"] for row in peers if not storage or row["storage"] in storage})
    if "auto_colors" in st.session_state:
        st.session_state["auto_colors"] = [c for c in st.session_state["auto_colors"] if c in colours]
    colors = st.multiselect("Scheduled colours", colours, default=[c for c in config["colors"] if c in colours], placeholder="Empty means all colours", key="auto_colors")
    enabled = st.checkbox("Enable the saved daily schedule", value=config["enabled"], key="auto_enabled")
    candidate = dict(config, enabled=enabled, mode=mode, all_models=all_models,
                     models=[] if all_models else chosen_models, storage=storage, colors=colors,
                     times=[first.strftime("%H:%M"), second.strftime("%H:%M")])
    groups = selected_groups(folder, candidate) if (all_models or chosen_models) else []
    st.caption(f"Selection: {sum(len(group) for group in groups):,} eligible variants in {len(groups):,} complete grade groups. Groups containing a pinned sibling are excluded.")
    st.caption("Groups run sequentially with fresh previews. Missed slots are recorded without replaying old updates; an overlapping scheduled slot is skipped.")
    authorized = False
    if mode == "AUTOMATIC" and config.get("live_scope_hash") != scope_hash(candidate):
        authorized = st.checkbox("I authorize automatic live Shopify updates for this scheduled selection, using the saved pricing rules and guardrails.", key="auto_live_authorize")
    if st.button("Save automation settings", type="primary", disabled=not groups):
        try:
            save_config(folder, candidate, authorize_live=authorized)
        except Exception as error:
            st.error(str(error))
        else:
            st.success("Automation settings saved. Changes apply to future runs.")
            st.rerun()
    st.divider()
    st.write("Run the saved configuration once, even while the daily schedule is paused.")
    active = cycle_active(folder)
    if st.button("Run saved " + config["mode"].lower() + " cycle once", disabled=active or not (Path(folder) / "automation_schedule.json").exists()):
        try:
            job = request_run(folder)
        except Exception as error:
            st.error(str(error))
        else:
            st.success(f"Cycle queued: {job['job_id']}. Refresh to see progress.")
    healthy, worker = worker_status(folder)
    if worker.get("active_job"):
        job_id = worker["active_job"]
        progress_path = Path(folder) / "automation_jobs" / (job_id + ".progress.json")
        if progress_path.exists():
            progress = json.loads(progress_path.read_text())
            st.write(progress.get("reason", "Cycle running"))
            total = progress.get("total_groups", 0)
            if total:
                st.progress(min(progress.get("completed_groups", 0) / total, 1))
        if st.button("Stop after current grade group"):
            request_stop(folder, job_id)
            st.info("Stop requested. The current group may finish before the cycle stops.")
    st.subheader("Automation run history")
    jobs = load_jobs(folder, 30)
    if not jobs:
        st.info("No automation cycles yet.")
        return
    st.dataframe([dict(Run=j["job_id"], Mode=j["config"]["mode"], State=j["state"],
                       Scheduled=local_time(j["scheduled_at"]), Reason=j.get("reason", ""), Summary=str(j.get("summary", {}))) for j in jobs],
                 hide_index=True, width="stretch")
    selected = st.selectbox("Cycle log", [job["job_id"] for job in jobs], key="automation_log")
    log_path = Path(folder) / "logs" / ("automation_" + selected + ".log")
    if log_path.exists():
        text = log_path.read_text(encoding="utf-8", errors="replace")
        st.download_button("Download cycle log", text, file_name=log_path.name, mime="text/plain")
        with st.expander("Recent log output"):
            st.code("\n".join(text.splitlines()[-100:]), language="text")
