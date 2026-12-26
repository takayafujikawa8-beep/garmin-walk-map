"""Google Calendar: sign in with the user's own Google account and write one band per goal per day.

The user creates their own OAuth client ("Desktop app") in their own Google Cloud project and
gives us its JSON file. We sign in through the browser (loopback redirect + PKCE) and keep only
the refresh token in data/google_token.json.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

import store

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/calendar/v3"
SCOPES = "https://www.googleapis.com/auth/calendar.calendarlist.readonly https://www.googleapis.com/auth/calendar.events"
CLIENT_FILE = "google_client.json"
TOKEN_FILE = "google_token.json"

# Google Calendar colorId: 3 = grape (purple), 9 = blueberry (dark blue), 10 = basil (green).
# Not met = no colorId, so the band takes the calendar's own color.
MET_COLORS = {"distance": "9", "steps": "10", "workouts": "3"}
MARK = "○"
MARK_KEY = "walkMark"
# The calendar sorts all-day events by title. An invisible first character keeps the order distance -> steps -> workouts.
ORDER = {"distance": "\u200b", "steps": "\u200c", "workouts": "\u200d"}

_pending: dict[str, tuple[str, str, float]] = {}  # state -> (verifier, redirect_uri, created)
_access: dict[str, float | str] = {"token": "", "until": 0.0}


class NotConnected(Exception):
    pass


# ---------------------------------------------------------------- client + sign-in


def save_client_file(raw: dict) -> str:
    """Accept the JSON downloaded from Google Cloud (Desktop app client). Returns the client id."""
    info = raw.get("installed") or raw.get("web") or raw
    client_id, secret = info.get("client_id"), info.get("client_secret")
    if not client_id or not secret or not str(client_id).endswith(".apps.googleusercontent.com"):
        raise ValueError("Googleの「OAuth クライアント」のJSONファイルではないようです")
    if "web" in raw:
        raise ValueError("種類が「ウェブ アプリケーション」です。「デスクトップ アプリ」で作り直してください")
    store.write_json(CLIENT_FILE, {"client_id": client_id, "client_secret": secret})
    return client_id


def client() -> dict | None:
    return store.read_json(CLIENT_FILE)


def connected() -> bool:
    return bool((store.read_json(TOKEN_FILE) or {}).get("refresh_token"))


def disconnect() -> None:
    store.delete(TOKEN_FILE)
    _access.update(token="", until=0.0)


def start_url(redirect_uri: str) -> str:
    c = client()
    if not c:
        raise NotConnected("先にGoogleのJSONファイルを入れてください")
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    _pending[state] = (verifier, redirect_uri, time.time())
    query = {
        "client_id": c["client_id"], "redirect_uri": redirect_uri, "response_type": "code", "scope": SCOPES,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
        "access_type": "offline", "prompt": "consent",
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(query)}"


def finish(state: str, code: str) -> None:
    pending = _pending.pop(state, None)
    if not pending or time.time() - pending[2] > 900:
        raise ValueError("時間がたちすぎました。もう一度「Googleにつなぐ」を押してください")
    verifier, redirect_uri, _ = pending
    c = client() or {}
    body = {"client_id": c.get("client_id"), "client_secret": c.get("client_secret"), "code": code,
            "code_verifier": verifier, "grant_type": "authorization_code", "redirect_uri": redirect_uri}
    token = _post_form(TOKEN_URL, body)
    if not token.get("refresh_token"):
        raise ValueError("Googleから鍵がもらえませんでした。もう一度つないでください")
    store.write_json(TOKEN_FILE, {"refresh_token": token["refresh_token"], "scope": token.get("scope", "")})
    _access.update(token=token.get("access_token", ""), until=time.time() + int(token.get("expires_in", 0)) - 60)


def _post_form(url: str, body: dict) -> dict:
    data = urllib.parse.urlencode(body).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        if "invalid_grant" in detail:
            disconnect()
            raise NotConnected("Googleとのつながりが切れました。設定画面で「Googleにつなぐ」をもう一度押してください") from e
        raise RuntimeError(f"Google: {e.code} {detail}") from e


def access_token() -> str:
    if _access["token"] and time.time() < float(_access["until"]):
        return str(_access["token"])
    saved, c = store.read_json(TOKEN_FILE) or {}, client() or {}
    if not saved.get("refresh_token") or not c:
        raise NotConnected("Googleカレンダーにまだつないでいません")
    token = _post_form(TOKEN_URL, {"client_id": c["client_id"], "client_secret": c["client_secret"],
                                   "refresh_token": saved["refresh_token"], "grant_type": "refresh_token"})
    _access.update(token=token["access_token"], until=time.time() + int(token.get("expires_in", 3600)) - 60)
    return str(_access["token"])


# ---------------------------------------------------------------- calendar API


def _api(method: str, url: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Authorization", f"Bearer {access_token()}")
    request.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        with urllib.request.urlopen(request, timeout=30) as r:
            text = r.read().decode()
            return json.loads(text) if text else {}
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Googleカレンダー: {e.code} {e.read().decode('utf-8', 'replace')[:300]}") from e


def calendars() -> list[dict]:
    items = _api("GET", f"{API}/users/me/calendarList?minAccessRole=writer&maxResults=250").get("items", [])
    return [{"id": c["id"], "name": c.get("summaryOverride") or c.get("summary") or c["id"], "primary": bool(c.get("primary"))}
            for c in items]


def _events_url(calendar_id: str) -> str:
    return f"{API}/calendars/{urllib.parse.quote(calendar_id, safe='')}/events"


def _day_range(day: date) -> tuple[str, str]:
    tz = datetime.now().astimezone().tzinfo
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    return start.isoformat(), (start + timedelta(days=1)).isoformat()


def put_band(calendar_id: str, day: date, kind: str, text: str, label: str, met: bool) -> str:
    """One band per day and kind. If it is already there, rewrite it with the new numbers."""
    fields = {
        "summary": ORDER[kind] + (f"{MARK} {text}" if met else text),
        "description": f"Garminの{label}: {text}",
        "colorId": MET_COLORS[kind] if met else None,
    }
    time_min, time_max = _day_range(day)
    query = urllib.parse.urlencode({"timeMin": time_min, "timeMax": time_max, "privateExtendedProperty": f"{MARK_KEY}={kind}"})
    items = _api("GET", f"{_events_url(calendar_id)}?{query}").get("items") or []
    if items:
        _api("PATCH", f"{_events_url(calendar_id)}/{items[0]['id']}", fields)
        return "更新"
    _api("POST", _events_url(calendar_id), {
        **fields,
        "start": {"date": day.isoformat()},
        "end": {"date": (day + timedelta(days=1)).isoformat()},
        "transparency": "transparent",
        "extendedProperties": {"private": {MARK_KEY: kind}},
    })
    return "追加"


def remove_band(calendar_id: str, day: date, kind: str) -> bool:
    """When a goal is turned off, take that day's band away again."""
    time_min, time_max = _day_range(day)
    query = urllib.parse.urlencode({"timeMin": time_min, "timeMax": time_max, "privateExtendedProperty": f"{MARK_KEY}={kind}"})
    items = _api("GET", f"{_events_url(calendar_id)}?{query}").get("items") or []
    for item in items:
        _api("DELETE", f"{_events_url(calendar_id)}/{item['id']}")
    return bool(items)
