"""Pure scope selection and argument construction for the pricing dashboard."""
from pathlib import Path


def select_scope(rows, models=(), storage=(), colors=(), pinned_ids=()):
    models = set(models)
    storage = {str(value).replace(" ", "").casefold() for value in storage}
    colors = {str(value).strip().casefold() for value in colors}
    pinned_ids = set(pinned_ids)
    return [row for row in rows
            if row["variant_id"] not in pinned_ids
            and (not models or row["product_title"] in models)
            and (not storage or row["storage"].replace(" ", "").casefold() in storage)
            and (not colors or row["color"].strip().casefold() in colors)]


def build_ui_run_command(code_dir, python_executable, models, apply_changes,
                         skip_refresh, storage=(), colors=()):
    cmd = [python_executable, "-u", str(Path(code_dir) / "scheduled_run.py"), "--approve-all"]
    if apply_changes:
        cmd.append("--apply")
    if skip_refresh:
        cmd.append("--skip-catalog-refresh")
    for flag, values in (("--models", models), ("--storage", storage), ("--colors", colors)):
        if values:
            if isinstance(values, str) or any(not isinstance(v, str) or not v.strip() or v.startswith("-") for v in values):
                raise ValueError(f"Invalid selection for {flag}.")
            cmd.extend([flag, *values])
    return cmd
