"""Persistent schedule configuration and run records. No network access."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

from agent_support import read_rows
from review_guard import atomic_json
from run_lock import RunAlreadyActive, exclusive_run

UTC = timezone.utc
ZONE = "America/Toronto"
ACTIVE = {"QUEUED", "RUNNING"}


def now_utc():
    return datetime.now(UTC)


def defaults():
    return dict(schema_version=1, enabled=False, timezone=ZONE, times=["08:00", "20:00"],
                mode="PREVIEW", all_models=False, models=["iPhone 12"], storage=["64GB"],
                colors=["Black"], effective_from=now_utc().isoformat(), live_scope_hash="")


def scope_hash(config):
    scope = {key: config[key] for key in ("all_models", "models", "storage", "colors")}
    return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()


def validate(config):
    if (config.get("schema_version") != 1 or type(config.get("enabled")) is not bool
            or config.get("timezone") != ZONE or config.get("mode") not in {"PREVIEW", "AUTOMATIC"}
            or type(config.get("all_models")) is not bool):
        raise ValueError("Invalid automation configuration. No scheduled updates will start.")
    times = config.get("times")
    if not isinstance(times, list) or len(times) != 2 or len(set(times)) != 2 or any(not isinstance(t, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", t) for t in times):
        raise ValueError("Choose two different daily times.")
    for key in ("models", "storage", "colors"):
        values = config.get(key)
        if not isinstance(values, list) or len(set(values)) != len(values) or any(not isinstance(v, str) or not v.strip() or v.startswith("-") for v in values):
            raise ValueError("Invalid schedule product selection.")
    if not config["all_models"] and not config["models"]:
        raise ValueError("Select models or explicitly include all models.")
    effective = datetime.fromisoformat(config["effective_from"])
    if effective.tzinfo is None:
        raise ValueError("Schedule activation time must include its timezone.")
    return config


def load_config(folder):
    path = Path(folder) / "automation_schedule.json"
    if not path.exists():
        return defaults()
    return validate(json.loads(path.read_text(encoding="utf-8")))


def save_config(folder, config, authorize_live=False):
    folder = Path(folder)
    with exclusive_run(folder / ".schedule-config.lock"):
        previous = load_config(folder)
        config = dict(config, effective_from=now_utc().isoformat())
        validate(config)
        approved = authorize_live or previous.get("live_scope_hash") == scope_hash(config)
        config["live_scope_hash"] = scope_hash(config) if approved else ""
        if config["mode"] == "AUTOMATIC" and config["enabled"] and not approved:
            raise ValueError("Authorize automatic Shopify updates for this selection before enabling it.")
        atomic_json(folder / "automation_schedule.json", config)
        return config


def slots(config, start, end):
    """Local wall-clock slots, first occurrence only; nonexistent DST times are skipped."""
    zone = ZoneInfo(config["timezone"])
    date = start.astimezone(zone).date() - timedelta(days=1)
    last = end.astimezone(zone).date() + timedelta(days=1)
    effective = datetime.fromisoformat(config["effective_from"])
    output = []
    while date <= last:
        for clock in config["times"]:
            hour, minute = map(int, clock.split(":"))
            local = datetime(date.year, date.month, date.day, hour, minute, tzinfo=zone, fold=0)
            utc = local.astimezone(UTC)
            if utc.astimezone(zone).replace(tzinfo=None) != local.replace(tzinfo=None):
                continue
            if start < utc <= end and utc > effective:
                output.append((f"{date.isoformat()}_{clock.replace(':', '')}", utc))
        date += timedelta(days=1)
    return sorted(output, key=lambda item: item[1])


def next_slot(config, now=None):
    now = now or now_utc()
    future = slots(config, now, now + timedelta(days=3))
    return future[0][1] if config["enabled"] and future else None


def cycle_active(folder):
    try:
        with exclusive_run(Path(folder) / ".automation-run.lock"):
            return False
    except RunAlreadyActive:
        return True


def job_path(folder, job_id):
    if not re.fullmatch(r"(?:\d{4}-\d{2}-\d{2}_\d{4}|manual_[a-f0-9]{32})", job_id):
        raise ValueError("Invalid automation run ID.")
    return Path(folder) / "automation_jobs" / (job_id + ".json")


def load_jobs(folder, limit=100):
    paths = sorted((p for p in (Path(folder) / "automation_jobs").glob("*.json") if not p.name.endswith(".progress.json")), key=lambda p: p.stat().st_mtime, reverse=True)
    result = []
    for path in paths[:limit]:
        try:
            result.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return result


def create_job(folder, job_id, config, origin, scheduled_at, state="QUEUED", reason=""):
    path = job_path(folder, job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return None
    job = dict(job_id=job_id, state=state, origin=origin, config=dict(config),
               scheduled_at=scheduled_at.isoformat(), created_at=now_utc().isoformat(), reason=reason)
    # Caller holds the scheduler/config lock. The claimed slot is durable before launch.
    atomic_json(path, job)
    return job


def request_run(folder):
    folder = Path(folder)
    with exclusive_run(folder / ".schedule-config.lock"):
        if not (folder / "automation_schedule.json").exists():
            raise ValueError("Save automation settings before requesting a cycle.")
        config = load_config(folder)
        if config["mode"] == "AUTOMATIC" and config.get("live_scope_hash") != scope_hash(config):
            raise ValueError("Save authorization for this automatic selection first.")
        if cycle_active(folder) or any(job["state"] in ACTIVE for job in load_jobs(folder, 200)):
            raise ValueError("Another automation cycle is queued or running.")
        return create_job(folder, "manual_" + uuid4().hex, config, "MANUAL", now_utc())


def request_stop(folder, job_id):
    path = job_path(folder, job_id).with_suffix(".stop")
    atomic_json(path, {"requested_at": now_utc().isoformat()})


def selected_groups(folder, config):
    from ui_run_scope import select_scope
    folder = Path(folder)
    targets = read_rows(folder / "competitor_searches.csv")
    pins_path = folder / "pinned_variants.json"
    pins = json.loads(pins_path.read_text(encoding="utf-8-sig")) if pins_path.exists() else {}
    if not isinstance(pins, dict):
        raise ValueError("Invalid pinned variant settings.")
    filtered = select_scope(targets, [] if config["all_models"] else config["models"], config["storage"], config["colors"])
    groups = {}
    for row in filtered:
        key = (row["product_title"], row["storage"], row["color"])
        groups.setdefault(key, []).append(row)
    # Skip a whole grade group if any sibling is pinned; never silently weaken the gap check.
    return [group for _, group in sorted(groups.items()) if not any(row["variant_id"] in pins for row in group)]
