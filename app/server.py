"""The app. Run:  python app/server.py   then open http://127.0.0.1:8765

Only this computer can open it (it listens on 127.0.0.1). Data stays in the data/ folder.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import garmin_walks
import gcal
import store
import sync

HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("PORT", "8765"))
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}

SETTINGS = "map_settings.json"
DRAWINGS = "map_drawings.json"
EDITS = "walk_edits.json"
_edits_lock = threading.Lock()
_drawings_hist_at = 0.0


def walks_payload() -> dict:
    return store.read_json(sync.WALKS, {"walks": {}}) or {"walks": {}}


def read_edits() -> dict:
    return store.read_json(EDITS, {}) or {}


def valid_coords(value) -> list[list[float]]:
    if not isinstance(value, list) or not 2 <= len(value) <= 50000:
        raise ValueError("coords must be a list of 2..50000 points")
    out = []
    for point in value:
        if (not isinstance(point, list) or len(point) != 2
                or not all(isinstance(v, (int, float)) for v in point)
                or not (-90 <= point[0] <= 90 and -180 <= point[1] <= 180)):
            raise ValueError("bad point")
        out.append([round(float(point[0]), 6), round(float(point[1]), 6)])
    return out


def clean_drawings(value) -> list:
    if not isinstance(value, list) or len(value) > 500:
        raise ValueError("drawings must be a list")
    out = []
    for d in value:
        if not isinstance(d, dict):
            raise ValueError("bad drawing")
        coords = d.get("coords")
        if not isinstance(coords, list) or len(coords) > 20000:
            raise ValueError("bad coords")
        out.append({"id": str(d.get("id") or "")[:40], "name": str(d.get("name") or "")[:80],
                    "color": str(d.get("color") or "#8e44ad")[:9],
                    "opacity": min(1.0, max(0.05, float(d.get("opacity") or 0.7))),
                    "weight": min(20, max(1, int(d.get("weight") or 5))), "show": d.get("show") is not False,
                    "coords": [[float(p[0]), float(p[1])] for p in coords]})
    return out


def clean_config(body: dict) -> dict:
    conf = store.config()
    goals = body.get("goals") or {}
    for kind, cast, lo, hi in (("distance", float, 0.1, 200), ("steps", int, 100, 200000), ("workouts", int, 1, 50)):
        g = goals.get(kind)
        if isinstance(g, dict):
            conf["goals"][kind] = {"on": bool(g.get("on")), "value": min(hi, max(lo, cast(g.get("value") or lo)))}
    if isinstance(body.get("workoutTypes"), list):
        conf["workoutTypes"] = [str(t)[:40] for t in body["workoutTypes"] if str(t).strip()][:30] or ["strength_training"]
    if "calendarId" in body:
        conf["calendarId"] = str(body.get("calendarId") or "")[:300]
        conf["calendarName"] = str(body.get("calendarName") or "")[:200]
    if "syncMinutes" in body:
        conf["syncMinutes"] = min(24 * 60, max(10, int(body.get("syncMinutes") or 60)))
    return conf


def state() -> dict:
    conf = store.config()
    return {
        "garmin": {"connected": sync.garmin_connected(), "name": sync.garmin_name(), "waitingCode": sync._pending_mfa is not None},
        "google": {"hasClient": bool(gcal.client()), "connected": gcal.connected()},
        "config": conf,
        "sync": sync.status,
        "walks": len(walks_payload().get("walks", {})),
        "redirectUri": f"http://127.0.0.1:{PORT}/oauth/callback",
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        if os.environ.get("WALK_MAP_VERBOSE"):
            print("%s %s" % (self.address_string(), format % args))

    def send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, value, status: int = 200) -> None:
        self.send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def host_ok(self) -> bool:
        # Blocks other web pages from reaching this app through a made-up host name (DNS rebinding).
        return self.headers.get("Host", "") in ALLOWED_HOSTS

    def do_GET(self) -> None:
        if not self.host_ok():
            self.send(403, b"forbidden", "text/plain")
            return
        url = urlparse(self.path)
        path, query = url.path, parse_qs(url.query)
        try:
            if path in ("/", "/index.html"):
                if not sync.garmin_connected() and not walks_payload().get("walks"):
                    self.send(302, b"", "text/plain", {"Location": "/setup"})
                    return
                self.send(200, (HERE / "map.html").read_bytes(), "text/html; charset=utf-8")
            elif path == "/setup":
                self.send(200, (HERE / "setup.html").read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/state":
                self.send_json(state())
            elif path == "/api/google/calendars":
                self.send_json(gcal.calendars())
            elif path == "/oauth/start":
                self.send(302, b"", "text/plain", {"Location": gcal.start_url(f"http://127.0.0.1:{PORT}/oauth/callback")})
            elif path == "/oauth/callback":
                if query.get("error"):
                    raise ValueError("Googleで許可されませんでした: " + query["error"][0])
                gcal.finish((query.get("state") or [""])[0], (query.get("code") or [""])[0])
                self.send(302, b"", "text/plain", {"Location": "/setup#google"})
            elif path == "/api/walks":
                body = garmin_walks.to_geojson(walks_payload(), raw="raw=1" in url.query, edits=read_edits())
                self.send_json(body)
            elif path in ("/api/walk", "/api/track"):
                walk_id = (query.get("id") or [""])[0]
                walk = walks_payload().get("walks", {}).get(walk_id)
                if not walk:
                    self.send(404, b"unknown walk", "text/plain")
                    return
                edit = read_edits().get(walk_id)
                hand = edit.get("raw") if isinstance(edit, dict) else None
                if path == "/api/walk":
                    ai = garmin_walks.edit_line(edit) or walk.get("matched") or None
                    self.send_json({"raw": walk["coords"], "hand": hand, "ai": ai, "aiFromHand": bool(garmin_walks.edit_line(edit)),
                                    "kind": walk.get("kind", "walk")})
                else:
                    self.send_json({"coords": hand or walk["coords"], "fixed": bool(hand), "kind": walk.get("kind", "walk"),
                                    "ai": garmin_walks.edit_line(edit), "final": bool(isinstance(edit, dict) and edit.get("final"))})
            elif path == "/api/settings":
                self.send(200, store.read_bytes(SETTINGS) or b"{}", "application/json; charset=utf-8")
            elif path == "/api/drawings":
                self.send(200, store.read_bytes(DRAWINGS) or b"[]", "application/json; charset=utf-8")
            elif path == "/walks.kml":
                self.send(200, garmin_walks.build_kml(walks_payload()).encode("utf-8"), "application/vnd.google-earth.kml+xml",
                          {"Content-Disposition": 'attachment; filename="walks.kml"'})
            else:
                self.send(404, b"Not found", "text/plain")
        except Exception as error:
            if path == "/oauth/callback":
                self.send(400, f"<meta charset=utf-8><p>{error}</p><p><a href='/setup'>設定に戻る</a></p>".encode("utf-8"),
                          "text/html; charset=utf-8")
            else:
                self.send_json({"error": str(error)}, 500)

    def read_json(self, max_bytes: int):
        # JSON only: a form on some other web page cannot send this, and the browser blocks cross-site JSON.
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            raise PermissionError("json only")
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > max_bytes:
            raise OverflowError("too large")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_POST(self) -> None:
        global _drawings_hist_at
        if not self.host_ok():
            self.send(403, b"forbidden", "text/plain")
            return
        path = urlparse(self.path).path
        try:
            if path == "/api/garmin/login":
                body = self.read_json(5000)
                result = sync.garmin_login(str(body.get("email") or "").strip(), str(body.get("password") or ""))
                if result == "ok":
                    sync.run_in_background()
                self.send_json({"result": result})
            elif path == "/api/garmin/code":
                sync.garmin_mfa(str(self.read_json(1000).get("code") or ""))
                sync.run_in_background()
                self.send_json({"result": "ok"})
            elif path == "/api/garmin/logout":
                sync.garmin_logout()
                self.send_json({"result": "ok"})
            elif path == "/api/google/client":
                self.send_json({"clientId": gcal.save_client_file(self.read_json(20000))})
            elif path == "/api/google/disconnect":
                gcal.disconnect()
                self.send_json({"result": "ok"})
            elif path == "/api/config":
                conf = clean_config(self.read_json(20000))
                store.save_config(conf)
                self.send_json(conf)
            elif path == "/api/sync":
                self.send_json({"started": sync.run_in_background()})
            elif path == "/api/settings":
                settings = self.read_json(20000)
                if not isinstance(settings, dict) or not all(isinstance(v, str) for v in settings.values()):
                    raise ValueError("settings must be an object of strings")
                store.write_json(SETTINGS, settings)
                self.send(204, b"", "text/plain")
            elif path == "/api/drawings":
                drawings = clean_drawings(self.read_json(2_000_000))
                old = store.read_bytes(DRAWINGS)
                if old.strip() not in (b"", b"[]") and time.time() - _drawings_hist_at > 600:
                    _drawings_hist_at = time.time()
                    store.write_bytes(f"history/drawings/{time.strftime('%Y%m%d-%H%M%S')}.json", old)
                store.write_json(DRAWINGS, drawings)
                self.send(204, b"", "text/plain")
            elif path == "/api/edit":
                # {"id", "coords": AI line, "raw": hand-fixed line, "final"}; both null = remove the fix
                body = self.read_json(3_000_000)
                walk_id = str(body.get("id") or "")
                if walk_id not in walks_payload().get("walks", {}):
                    raise ValueError("unknown walk")
                with _edits_lock:
                    edits = read_edits()
                    entry = {}
                    if body.get("coords") is not None:
                        entry["line"] = valid_coords(body["coords"])
                    if body.get("raw") is not None:
                        entry["raw"] = valid_coords(body["raw"])
                    if body.get("final") and "line" in entry:
                        entry["final"] = True
                    if walk_id in edits:  # keep the previous version, in case of a wrong click
                        store.write_json(f"history/edits/{walk_id}/{time.strftime('%Y%m%d-%H%M%S')}.json", edits[walk_id])
                    if entry:
                        edits[walk_id] = entry
                    else:
                        edits.pop(walk_id, None)
                    store.write_json(EDITS, edits)
                self.send(204, b"", "text/plain")
            elif path == "/api/match":
                body = self.read_json(3_000_000)
                coords = garmin_walks.clean_line(valid_coords(body.get("coords")), str(body.get("kind") or "walk"))
                self.send_json({"coords": coords})
            elif path == "/api/route":
                body = self.read_json(20000)
                coords = garmin_walks.route_between(valid_coords(body.get("points"))[:50], str(body.get("kind") or "walk"))
                self.send_json({"coords": coords})
            else:
                self.send(404, b"Not found", "text/plain")
        except PermissionError:
            self.send(415, b"json only", "text/plain")
        except OverflowError:
            self.send(413, b"too large", "text/plain")
        except Exception as error:
            self.send_json({"error": str(error) or type(error).__name__}, 400)


def main() -> None:
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print(f"もう動いています: http://127.0.0.1:{PORT}")
        webbrowser.open(f"http://127.0.0.1:{PORT}/")
        return
    print(f"ウォーキング地図: http://127.0.0.1:{PORT}  （この窓を閉じると止まります）", flush=True)
    if "--no-sync" not in sys.argv:
        threading.Thread(target=sync.loop_forever, daemon=True).start()
    if "--no-browser" not in sys.argv:
        threading.Timer(1.0, lambda: webbrowser.open(f"http://127.0.0.1:{PORT}/")).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
