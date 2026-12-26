"""Files in the data/ folder. Everything personal lives there, and data/ is never committed."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("WALK_MAP_DATA") or ROOT / "data")
_lock = threading.Lock()

DEFAULT_CONFIG = {
    # Goals written to the calendar every day. Each can be turned off.
    "goals": {
        "distance": {"on": True, "value": 5.0},
        "steps": {"on": True, "value": 10000},
        "workouts": {"on": False, "value": 3},
    },
    # Garmin activity types that count as one workout (typeKey). "*" = every activity.
    "workoutTypes": ["strength_training"],
    "calendarId": "",
    "calendarName": "",
    "syncMinutes": 60,
}


def path(name: str) -> Path:
    DATA.mkdir(parents=True, exist_ok=True)
    return DATA / name


def read_bytes(name: str) -> bytes:
    p = path(name)
    return p.read_bytes() if p.exists() else b""


def write_bytes(name: str, data: bytes) -> None:
    p = path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    with _lock:
        tmp.write_bytes(data)
        os.replace(tmp, p)


def read_json(name: str, default=None):
    data = read_bytes(name)
    if not data:
        return default
    try:
        return json.loads(data.decode("utf-8"))
    except ValueError:
        return default


def write_json(name: str, value, pretty: bool = False) -> None:
    text = json.dumps(value, ensure_ascii=False, indent=2 if pretty else None, separators=None if pretty else (",", ":"))
    write_bytes(name, text.encode("utf-8"))


def delete(name: str) -> None:
    p = path(name)
    if p.exists():
        p.unlink()


def config() -> dict:
    saved = read_json("config.json", {}) or {}
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    for key, value in saved.items():
        if key == "goals" and isinstance(value, dict):
            for goal, conf in value.items():
                if goal in merged["goals"] and isinstance(conf, dict):
                    merged["goals"][goal].update(conf)
        else:
            merged[key] = value
    return merged


def save_config(value: dict) -> None:
    write_json("config.json", value, pretty=True)
