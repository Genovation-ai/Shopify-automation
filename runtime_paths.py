import os
from pathlib import Path

from dotenv import load_dotenv


CODE_DIR = Path(__file__).resolve().parent
load_dotenv(CODE_DIR / ".env")


def get_data_dir():
    configured = os.getenv("DATA_DIR", "").strip()

    if not configured:
        return CODE_DIR

    path = Path(configured).expanduser()
    if not path.is_absolute():
        raise ValueError("DATA_DIR must be an absolute path.")

    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()