"""Initialize persistent pricing settings without overwriting saved settings."""
import os
import tempfile
from pathlib import Path

from pricing_rules import load_step_factor, load_undercut
from run_lock import exclusive_run
from runtime_paths import CODE_DIR, get_data_dir


def _validate(path):
    load_undercut(path)
    load_step_factor(path)


def initialize_data_dir():
    data_dir = get_data_dir()
    destination = data_dir / "pricing_config.json"
    if destination.exists():
        _validate(destination)
        return data_dir

    source = CODE_DIR / "pricing_config.json"
    if source.resolve() == destination.resolve():
        raise ValueError("pricing_config.json is missing from the project folder.")

    with exclusive_run(data_dir / ".bootstrap.lock"):
        if not destination.exists():
            _validate(source)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb", dir=data_dir, prefix=".pricing-config-",
                    suffix=".tmp", delete=False,
                ) as handle:
                    temporary = Path(handle.name)
                    handle.write(source.read_bytes())
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, destination)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

        _validate(destination)
    return data_dir


if __name__ == "__main__":
    print("Data folder ready:", initialize_data_dir())
    print("No catalogue refresh, scraping, or Shopify updates were run.")
