"""Read settings from a .env file in the project folder, so keys don't have to be typed into every terminal.

Only fills variables that are not already set (a value typed in the terminal wins). No extra package needed.
The tests set HEALER_NO_DOTENV=1 so a developer's real key is never used by accident.
"""
from __future__ import annotations

import os
import pathlib

ENV_FILE = pathlib.Path(__file__).resolve().parent.parent / ".env"


def load(path: pathlib.Path = ENV_FILE) -> list[str]:
    if os.getenv("HEALER_NO_DOTENV", "").lower() in ("1", "true", "yes") or not path.is_file():
        return []
    loaded = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.split(" #", 1)[0].strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded
