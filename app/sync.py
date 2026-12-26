"""Garmin login, importing walks/rides to the map, and writing the daily goal bands to the calendar.

Runs inside server.py: once at start, then every N minutes, and when "今すぐ取り込む" is pressed.
Can also be run alone:  python app/sync.py
"""
from __future__ import annotations

import threading
import time
import traceback
from datetime import date, datetime, timedelta

import garmin_walks
import gcal
import store

GARMIN_TOKENS = "garmin_tokens.json"
WALKS = "walks.json"

_garmin = None  # logged-in client, kept while the app runs
_pending_mfa = None  # client waiting for the code Garmin sent by mail / app
_run_lock = threading.Lock()
status: dict = {"running": False, "lastRun": None, "lastOk": None, "log": [], "error": ""}


def log(message: str) -> None:
    line = f"{datetime.now():%m/%d %H:%M} {message}"
    print(line, flush=True)
    status["log"] = (status["log"] + [line])[-60:]


# ---------------------------------------------------------------- Garmin login


def _new_client(email: str | None = None, password: str | None = None):
    from garminconnect import Garmin

    return Garmin(email, password, return_on_mfa=True) if email else Garmin()


def _save_tokens(client) -> None:
    store.write_bytes(GARMIN_TOKENS, client.client.dumps().encode("utf-8"))


def garmin_client():
    """Logged-in client from the saved tokens (no password is ever stored)."""
    global _garmin
    if _garmin is not None:
        return _garmin
    tokens = store.read_bytes(GARMIN_TOKENS).decode("utf-8")
    if not tokens:
        return None
    client = _new_client()
    try:
        client.login(tokens)
    except Exception as error:
        raise RuntimeError("Garminのログインが切れました。設定画面でもう一度ログインしてください") from error
    _garmin = client
    _save_tokens(client)
    return client


def garmin_login(email: str, password: str) -> str:
    """Returns "ok" or "mfa" (then call garmin_mfa with the code)."""
    global _garmin, _pending_mfa
    client = _new_client(email, password)
    result, _ = client.login()
    if result == "needs_mfa":
        _pending_mfa = client
        return "mfa"
    _garmin, _pending_mfa = client, None
    _save_tokens(client)
    return "ok"


def garmin_mfa(code: str) -> None:
    global _garmin, _pending_mfa
    if _pending_mfa is None:
        raise ValueError("もう一度メールとパスワードからやり直してください")
    _pending_mfa.resume_login(None, code.strip())
    _garmin, _pending_mfa = _pending_mfa, None
    _save_tokens(_garmin)


def garmin_logout() -> None:
    global _garmin, _pending_mfa
    _garmin = _pending_mfa = None
    store.delete(GARMIN_TOKENS)


def garmin_name() -> str:
    client = _garmin
    return (getattr(client, "full_name", "") or getattr(client, "display_name", "") or "") if client else ""


def garmin_connected() -> bool:
    return _garmin is not None or bool(store.read_bytes(GARMIN_TOKENS))


# ---------------------------------------------------------------- map


def import_walks(client, batch: int = 25) -> int:
    """Add every new walk/ride. Saves after each batch, so a first run with years of history can be stopped any time."""
    payload = store.read_json(WALKS, {"walks": {}}) or {"walks": {}}
    total = 0
    while True:
        result = garmin_walks.sync_walks(client, payload, max_new=batch)
        if result["added"] or not store.read_bytes(WALKS):
            store.write_json(WALKS, payload)
        total += result["added"]
        if result["added"]:
            log(f"地図: {result['added']}件追加（全{result['total']}件、残り{result['remaining']}件）")
        if not result["remaining"] or not result["added"]:
            break
    if not total:
        log(f"地図: 新しい記録はありません（全{len(payload['walks'])}件）")
    return total


# ---------------------------------------------------------------- calendar


def day_numbers(client, day: date, workout_types: list[str]) -> tuple[float, int, int]:
    summary = client.get_user_summary(day.isoformat()) or {}
    km = (summary.get("totalDistanceMeters") or 0) / 1000
    steps = summary.get("totalSteps") or 0
    activities = client.get_activities_by_date(day.isoformat(), day.isoformat()) or []
    if "*" in workout_types:
        workouts = len(activities)
    else:
        workouts = sum(1 for a in activities if (a.get("activityType") or {}).get("typeKey") in workout_types)
    return km, steps, workouts


def write_calendar(client, days: list[date]) -> None:
    conf = store.config()
    calendar_id = conf.get("calendarId")
    if not gcal.connected() or not calendar_id:
        log("カレンダー: まだつないでいないので書きません")
        return
    goals = conf["goals"]
    for day in days:
        km, steps, workouts = day_numbers(client, day, conf.get("workoutTypes") or ["strength_training"])
        done = []
        rows = [
            ("distance", f"{km:.2f} km", "歩いた距離", km >= float(goals["distance"]["value"])),
            ("steps", f"{steps:,} Steps", "歩数", steps >= int(goals["steps"]["value"])),
            ("workouts", f"{workouts} Workout{'' if workouts == 1 else 's'}", "ワークアウト", workouts >= int(goals["workouts"]["value"])),
        ]
        for kind, text, label, met in rows:
            if goals[kind]["on"]:
                gcal.put_band(calendar_id, day, kind, text, label, met)
                done.append(("○ " if met else "") + text)
            else:
                gcal.remove_band(calendar_id, day, kind)
        log(f"カレンダー {day:%m/%d}: " + (" / ".join(done) if done else "目標が全部オフです"))


# ---------------------------------------------------------------- one run


def run_once() -> bool:
    if not _run_lock.acquire(blocking=False):
        return False
    status.update(running=True, error="")
    try:
        client = garmin_client()
        if client is None:
            log("Garminにまだログインしていません（設定画面から）")
            return True
        import_walks(client)
        today = date.today()
        write_calendar(client, [today - timedelta(days=1), today])
        _save_tokens(client)  # tokens refresh themselves while used
        status["lastOk"] = datetime.now().isoformat(timespec="seconds")
    except gcal.NotConnected as error:
        status["error"] = str(error)
        log(str(error))
    except Exception as error:
        status["error"] = f"{type(error).__name__}: {error}"[:300]
        log("失敗: " + status["error"])
        traceback.print_exc()
    finally:
        status.update(running=False, lastRun=datetime.now().isoformat(timespec="seconds"))
        _run_lock.release()
    return True


def run_in_background() -> bool:
    if status["running"]:
        return False
    threading.Thread(target=run_once, daemon=True).start()
    return True


def loop_forever() -> None:
    while True:
        run_once()
        minutes = max(10, int(store.config().get("syncMinutes") or 60))
        time.sleep(minutes * 60)


if __name__ == "__main__":
    run_once()
