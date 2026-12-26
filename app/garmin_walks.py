"""Fetch Garmin Connect walking activities and merge their GPS tracks.

sync.py calls sync_walks() with a logged-in Garmin client and stores the result in
data/walks.json. server.py reads it and serves the map page.
"""

from __future__ import annotations

import json
import math
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from xml.sax.saxutils import escape

GPX_NS = {"g": "http://www.topografix.com/GPX/1/1"}
WALK_ACTIVITY_TYPE = "walking"
# 地図に載せる種類: Garmin の activitytype -> 地図での呼び名
ACTIVITY_KINDS = {"walking": "walk", "cycling": "bike"}
PAGE_SIZE = 100
SIMPLIFY_TOLERANCE_M = 4.0
# Colors per year (KML uses aabbggrr).
YEAR_COLORS = ["#e4572e", "#2e86ab", "#3bb273", "#7768ae", "#f3a712", "#d81159"]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# ---------------------------------------------------------------- GPX


def parse_gpx(data: bytes) -> list[list[float]]:
    root = ET.fromstring(data)
    coords: list[list[float]] = []
    for point in root.iterfind(".//g:trkpt", GPX_NS):
        try:
            lat = float(point.attrib["lat"])
            lon = float(point.attrib["lon"])
        except (KeyError, ValueError):
            continue
        if lat == 0 and lon == 0:
            continue
        coords.append([round(lat, 6), round(lon, 6)])
    return coords


def _perpendicular_m(p, a, b) -> float:
    # Equirectangular projection around the segment; fine for short walks.
    lat0 = math.radians((a[0] + b[0]) / 2)
    kx = 111320.0 * math.cos(lat0)
    ky = 110540.0
    ax, ay = a[1] * kx, a[0] * ky
    bx, by = b[1] * kx, b[0] * ky
    px, py = p[1] * kx, p[0] * ky
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def simplify(coords: list[list[float]], tolerance_m: float = SIMPLIFY_TOLERANCE_M) -> list[list[float]]:
    """Douglas-Peucker without recursion."""
    if len(coords) < 3:
        return coords
    keep = [False] * len(coords)
    keep[0] = keep[-1] = True
    stack = [(0, len(coords) - 1)]
    while stack:
        start, end = stack.pop()
        max_dist, index = 0.0, -1
        for i in range(start + 1, end):
            dist = _perpendicular_m(coords[i], coords[start], coords[end])
            if dist > max_dist:
                max_dist, index = dist, i
        if index != -1 and max_dist > tolerance_m:
            keep[index] = True
            stack.append((start, index))
            stack.append((index, end))
    return [point for point, flag in zip(coords, keep) if flag]


# ---------------------------------------------------------------- Garmin


def walk_summary(activity: dict, kind: str = "walk") -> dict:
    return {
        "id": str(activity.get("activityId")),
        "kind": kind,
        "name": activity.get("activityName") or ("自転車" if kind == "bike" else "ウォーク"),
        "start": activity.get("startTimeLocal"),
        "distanceKm": round(float(activity.get("distance") or 0) / 1000, 2),
        "durationMin": round(float(activity.get("duration") or 0) / 60, 1),
        "avgHr": activity.get("averageHR"),
    }


def list_new_walks(client, known: set[str]) -> list[tuple[str, dict]]:
    """(kind, activity) for every walk and bike ride not yet known, newest first."""
    found: list[tuple[str, dict]] = []
    for activity_type, kind in ACTIVITY_KINDS.items():
        found.extend((kind, a) for a in _list_new(client, known, activity_type))
    found.sort(key=lambda item: item[1].get("startTimeLocal") or "", reverse=True)
    return found


def _list_new(client, known: set[str], activity_type: str) -> list[dict]:
    """Newest first. Stops after a full page that is already known."""
    found: list[dict] = []
    start = 0
    while True:
        page = client.get_activities(start, PAGE_SIZE, activitytype=activity_type) or []
        if not page:
            break
        new_in_page = [a for a in page if str(a.get("activityId")) not in known]
        found.extend(new_in_page)
        if not new_in_page and known:
            break
        if len(page) < PAGE_SIZE:
            break
        start += PAGE_SIZE
    return found


def sync_walks(client, payload: dict, max_new: int = 200) -> dict:
    """Add new walks (with simplified GPS) to payload in place. Uses an already logged-in client."""
    from garminconnect import Garmin

    payload.setdefault("walks", {})
    walks = payload["walks"]
    candidates = list_new_walks(client, set(walks))
    added, failed = 0, []
    for kind, activity in candidates[:max_new]:
        summary = walk_summary(activity, kind)
        try:
            gpx = client.download_activity(summary["id"], dl_fmt=Garmin.ActivityDownloadFormat.GPX)
            summary["coords"] = simplify(parse_gpx(gpx))
        except Exception as exc:  # retry on the next run
            failed.append(summary["id"])
            print(f"  ウォーク {summary['id']} のGPSを取れませんでした: {exc!r}"[:300])
            continue
        walks[summary["id"]] = summary
        added += 1
    payload["updatedAt"] = utc_now_iso()
    return {"added": added, "failed": failed, "remaining": max(0, len(candidates) - max_new), "total": len(walks)}


# ---------------------------------------------------------------- road matching

# GPS の線を地図の道に合わせる。OpenStreetMap の道(歩道・公園の道も)を使う Valhalla の
# 公開サーバー(FOSSGIS 運営、無料・鍵なし)。行儀よく 1 秒に 1 回まで。
VALHALLA_URL = "https://valhalla1.openstreetmap.de/trace_attributes"
MATCH_COSTING = {"walk": "pedestrian", "bike": "bicycle"}
AUTO_MATCH = False  # 2026-12-08: 自動では道に合わせない(本人が手で直してから AI)
MATCH_VERSION = 8  # 合わせ方を変えたら上げる
MATCH_KEEP_FROM = 8  # この版以降でうまく合わせられた記録はやり直さない
# 大きい道(歩道が別の線で描かれていない所)は、道の真ん中ではなく GPS があった側の歩道にずらす
BIG_ROADS = {"motorway": 3, "trunk": 3, "primary": 2, "secondary": 2, "tertiary": 1}  # 片側の車線数の目安
LANE_M = 3.25
SIDEWALK_M = 2.0
WALK_USES = {"sidewalk", "footway", "path", "pedestrian", "steps", "pedestrian_crossing", "cycleway", "elevator", "bridleway"}
# 1 回目はふつうに。合わなかったら GPS のぶれを大きめに見てもう一度(短い歩きで線が街区をジグザグするとき用)
MATCH_TRIES = [{}, {"gps_accuracy": 40, "search_radius": 60}]


def haversine_m(a, b) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def path_length_m(coords) -> float:
    return sum(haversine_m(coords[i - 1], coords[i]) for i in range(1, len(coords)))


def decode_polyline6(text: str) -> list[list[float]]:
    coords, index, lat, lon = [], 0, 0, 0
    while index < len(text):
        values = []
        for _ in range(2):
            shift = result = 0
            while True:
                byte = ord(text[index]) - 63
                index += 1
                result |= (byte & 0x1F) << shift
                shift += 5
                if byte < 0x20:
                    break
            values.append(~(result >> 1) if result & 1 else result >> 1)
        lat += values[0]
        lon += values[1]
        coords.append([round(lat / 1e6, 6), round(lon / 1e6, 6)])
    return coords


def densify(coords, step_m: float = 15.0) -> list[list[float]]:
    """間引いた線のままだと途中で合わせるのをやめてしまうので、15m ごとに点を足す。"""
    out = [coords[0]]
    for a, b in zip(coords, coords[1:]):
        n = int(haversine_m(a, b) // step_m)
        for i in range(1, n + 1):
            t = i / (n + 1)
            out.append([a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t])
        out.append(b)
    return out


def match_to_roads(coords: list[list[float]], kind: str) -> list[list[float]] | None:
    """Return the track snapped to OSM paths, or None when it does not fit well."""
    if len(coords) < 2:
        return None
    raw_len = path_length_m(coords)
    for options in MATCH_TRIES:
        matched = _valhalla_match(coords, kind, options)
        if len(matched) < 2:
            continue
        # 合わせた線が元より極端に長い/短いときは、道を間違えたとみなして次のやり方を試す
        if raw_len > 0 and not (0.7 <= path_length_m(matched) / raw_len <= 1.4):
            continue
        matched = tidy(matched)
        # 合わせた線が元の GPS から 50m 以上離れる所があれば、道を間違えたとみなす(街区を突っ切る等)
        if max_gap_m(matched, coords) > MAX_GAP_M:
            continue
        return matched
    return None


def clean_line(coords: list[list[float]], kind: str) -> list[list[float]] | None:
    """手で直したGPSの線を道に合わせる。うまく合わなくても、道が見つかればその線を返す。"""
    matched = match_to_roads(coords, kind)
    if not matched:
        matched = _valhalla_match(coords, kind, {})
        matched = tidy(matched) if len(matched) >= 2 else None
    return trim_to_ends(matched, coords) if matched else None


def _project(line_xy, p, lo, hi):
    """line_xy の lo..hi 区間で p にいちばん近い点 (距離, 区間番号, 点)。"""
    best = None
    for i in range(lo, hi):
        a, b = line_xy[i], line_xy[i + 1]
        dx, dy = b[0] - a[0], b[1] - a[1]
        n = dx * dx + dy * dy
        t = 0.0 if n == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / n))
        q = (a[0] + t * dx, a[1] + t * dy)
        d = math.dist(p, q)
        if best is None or d < best[0]:
            best = (d, i, q)
    return best


def trim_to_ends(line, coords):
    """AI の線を、手で置いた最初の点から最後の点までにそろえる(端のはみ出し・ひげを切る)。"""
    if not line or len(line) < 2 or len(coords) < 2:
        return line
    lat0 = coords[0][0]
    xy = [_xy(p, lat0) for p in line]
    n = len(xy) - 1
    first = _xy(coords[0], lat0)
    last = _xy(coords[-1], lat0)
    # 始まりは前半、終わりは後半から探す(行って戻る道で反対側を拾わないように)
    s = _project(xy, first, 0, max(1, n // 2))
    e = _project(xy, last, min(n - 1, n // 2), n)
    if not s or not e or s[1] > e[1]:
        return line
    mid = xy[s[1] + 1:e[1] + 1]
    # 近ければ手の点そのものから始めて、手の点で終わる(小さなかぎ型を作らない)
    while len(mid) > 1 and s[0] < 15 and math.dist(mid[0], first) < 15:
        mid = mid[1:]
    while len(mid) > 1 and e[0] < 15 and math.dist(mid[-1], last) < 15:
        mid = mid[:-1]
    head = [first] if s[0] < 15 else [first, s[2]]
    tail = [last] if e[0] < 15 else [e[2], last]
    out_xy = head + mid + tail
    cleaned = []
    for q in out_xy:
        if not cleaned or math.dist(cleaned[-1], q) > 0.5:
            cleaned.append(q)
    return [_ll(x, y, lat0) for x, y in cleaned]


def edit_line(edit) -> list[list[float]] | None:
    """walk_edits.json の1件から地図に出す線を取り出す(古い形式=線だけ のリストにも対応)。"""
    if isinstance(edit, dict):
        edit = edit.get("line")
    return edit if isinstance(edit, list) and len(edit) >= 2 else None


def _valhalla_match(coords: list[list[float]], kind: str, options: dict) -> list[list[float]]:
    import urllib.error
    import urllib.request

    dense = densify(coords)
    body = {
        "shape": [{"lat": round(c[0], 6), "lon": round(c[1], 6)} for c in dense],
        "costing": MATCH_COSTING.get(kind, "pedestrian"),
        "shape_match": "map_snap",
        # trace_route は途中で道が切れるとそこで終わってしまうので、線の形だけを返す trace_attributes を使う
        "filters": {"attributes": [
            "shape", "edge.begin_shape_index", "edge.end_shape_index", "edge.use", "edge.road_class",
            "edge.lane_count", "matched.point", "matched.edge_index", "matched.type"], "action": "include"},
    }
    if options:
        body["trace_options"] = options
    request = urllib.request.Request(
        VALHALLA_URL, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "walk-map/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=40) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code == 400:  # 近くに道がない等
            print(f"  道が見つかりません: {error.read()[:150]!r}")
            return []
        raise
    finally:
        time.sleep(1.0)  # 公開サーバーなので 1 秒に 1 回まで
    shape = decode_polyline6(result.get("shape", ""))
    points = result.get("matched_points") or []
    for mp, orig in zip(points, dense):  # 送った点と同じ順に返ってくる
        mp["_orig"] = orig
    try:
        shape = offset_big_roads(shape, result.get("edges") or [], points)
    except Exception as exc:  # ずらせなくても線は使う
        print(f"  歩道側にずらせませんでした: {exc!r}"[:200])
    matched: list[list[float]] = []
    for point in shape:
        if not matched or matched[-1] != point:
            matched.append(point)
    return matched


def _xy(p, lat0):
    """緯度経度 -> メートル(狭い範囲の平面近似)。"""
    return (p[1] * 111320.0 * math.cos(math.radians(lat0)), p[0] * 110540.0)


def _ll(x, y, lat0):
    return [round(y / 110540.0, 6), round(x / (111320.0 * math.cos(math.radians(lat0))), 6)]


def offset_big_roads(shape, edges, points):
    """大きい道の区間だけ、GPS の点が多かった側(右か左)へ道の半分の幅+歩道ぶんずらす。"""
    if len(shape) < 2 or not edges:
        return shape
    lat0 = shape[0][0]
    xy = [_xy(p, lat0) for p in shape]
    # 区間ごとに GPS がどちら側にあったか(+左 / -右)を足し合わせる
    side = [0.0] * len(edges)
    dists: list[list[float]] = [[] for _ in edges]
    for mp in points:
        ei = mp.get("edge_index")
        if not isinstance(ei, int) or not (0 <= ei < len(edges)) or "lat" not in mp:
            continue
        orig = mp.get("_orig")
        if orig is None:
            continue
        e = edges[ei]
        b, en = e.get("begin_shape_index", 0), e.get("end_shape_index", 0)
        mx, my = _xy([mp["lat"], mp["lon"]], lat0)
        ox, oy = _xy(orig, lat0)
        best = None
        for i in range(max(b, 0), min(en, len(xy) - 1)):
            (ax, ay), (bx, by) = xy[i], xy[i + 1]
            d = (ax + bx) / 2 - mx, (ay + by) / 2 - my
            dist = d[0] ** 2 + d[1] ** 2
            if best is None or dist < best[0]:
                best = (dist, bx - ax, by - ay)
        if best is None:
            continue
        _, dx, dy = best
        n = math.hypot(dx, dy) or 1.0
        d = (dx * (oy - my) - dy * (ox - mx)) / n  # 外積: + なら進む向きの左(メートル)
        side[ei] += d
        dists[ei].append(d)
    # 大きい道の区間が続く所は1本の道とみなし、幅もずらす側も揃える(区間ごとにばらばらだと段々になる)
    def is_big(e):
        return BIG_ROADS.get(e.get("road_class")) and e.get("use", "road") not in WALK_USES
    shift = [0.0] * len(edges)
    run_of: list = [None] * len(edges)
    n_runs = 0
    ei = 0
    while ei < len(edges):
        if not is_big(edges[ei]):
            ei += 1
            continue
        ej = ei
        while ej + 1 < len(edges) and is_big(edges[ej + 1]):
            ej += 1
        # ずらす幅は道だけで決める(ログごとに変えると、同じ歩道を歩いたのに線が重ならない)
        lanes = max(int(edges[k].get("lane_count") or 0) for k in range(ei, ej + 1))
        half = max(max(lanes * LANE_M / 2, BIG_ROADS[edges[k]["road_class"]] * LANE_M) for k in range(ei, ej + 1))
        width = half + SIDEWALK_M
        total = sum(side[ei:ej + 1])
        run_sign = 1 if total > 0 else -1 if total < 0 else 0
        for k in range(ei, ej + 1):
            # 1つの区間で GPS がはっきり反対側にあれば(道を渡った)、その区間だけ反対側
            sign = (1 if side[k] > 0 else -1) if abs(side[k]) > 3 * max(1, abs(total)) / (ej - ei + 1) else run_sign
            shift[k] = width * sign
            run_of[k] = n_runs
        n_runs += 1
        ei = ej + 1
    # ずらす量が同じ区間をまとめて1本(piece)にする
    pieces: list = []
    for ei, e in enumerate(edges):
        b, en = e.get("begin_shape_index"), e.get("end_shape_index")
        if not isinstance(b, int) or not isinstance(en, int) or en <= b:
            continue
        seg = xy[b:en + 1]
        same = pieces and pieces[-1][2] == run_of[ei] and pieces[-1][0] == shift[ei]
        if same:
            pieces[-1][1].extend(seg[1:] if pieces[-1][1] and math.dist(pieces[-1][1][-1], seg[0]) < 0.5 else seg)
        else:
            pieces.append((shift[ei], list(seg), run_of[ei]))
    moved_pieces = []
    for w, seg, run in pieces:
        if w:
            # 道のデータの細かい揺れは無視して、交差点の間はまっすぐにしてから、右か左の歩道へずらす
            moved = _offset_polyline(_simplify_xy(seg, ROAD_STRAIGHT_M, lat0), w)
        else:
            moved = seg
        moved_pieces.append((w, moved))
    # ずらした線どうしの間の短い横断(25m 未満、ずらしていない部分)は捨てて、角で直接つなぐ
    kept = []
    for i, (w, seg) in enumerate(moved_pieces):
        between = 0 < i < len(moved_pieces) - 1 and not w and _plen(seg) < 25 \
            and moved_pieces[i - 1][0] and moved_pieces[i + 1][0]
        if not between:
            kept.append((w, seg))
    out_xy: list = []
    for i, (w, seg) in enumerate(kept):
        seg = list(seg)
        if out_xy and (w or kept[i - 1][0]):
            corner = _corner(out_xy, seg)
            if corner is not None:
                out_xy[-1] = corner
                seg = seg[1:]
        if out_xy and seg and math.dist(out_xy[-1], seg[0]) < 0.5:
            seg = seg[1:]
        out_xy.extend(seg)
    out = [_ll(x, y, lat0) for x, y in out_xy]
    return out if len(out) >= 2 else shape


def _offset_polyline(seg, w):
    """線を横に w メートル平行移動する。曲がり角は、ずらした2本の線が交わる点にする(角が斜めに欠けない)。"""
    pts = [p for i, p in enumerate(seg) if i == 0 or math.dist(p, seg[i - 1]) > 0.3]
    if len(pts) < 2:
        return list(seg)
    lines = []
    for (ax, ay), (bx, by) in zip(pts, pts[1:]):
        n = math.hypot(bx - ax, by - ay)
        ox, oy = -(by - ay) / n * w, (bx - ax) / n * w
        lines.append(((ax + ox, ay + oy), (bx + ox, by + oy)))
    out = [lines[0][0]]
    for (a1, b1), (a2, b2) in zip(lines, lines[1:]):
        corner = _corner([a1, b1], [a2, b2], max_m=4 * abs(w) + 10)
        out.append(corner if corner is not None else ((b1[0] + a2[0]) / 2, (b1[1] + a2[1]) / 2))
    out.append(lines[-1][1])
    return out


def _simplify_xy(pts, tol, lat0):
    ll = [_ll(x, y, lat0) for x, y in pts]
    return [_xy(p, lat0) for p in simplify(ll, tol)]


def _plen(seg):
    return sum(math.dist(seg[i - 1], seg[i]) for i in range(1, len(seg)))


def _corner(prev, seg, max_m: float = 40.0):
    """前の線の最後の向きと次の線の最初の向きを伸ばして交わる点(角)。ほぼ平行・遠すぎるときは None。"""
    if len(prev) < 2 or len(seg) < 2:
        return None
    (ax, ay), (bx, by) = prev[-2], prev[-1]
    (cx, cy), (dx, dy) = seg[0], seg[1]
    r, q = (bx - ax, by - ay), (dx - cx, dy - cy)
    den = r[0] * q[1] - r[1] * q[0]
    nr, nq = math.hypot(*r), math.hypot(*q)
    if nr == 0 or nq == 0 or abs(den) / (nr * nq) < 0.34:  # 20 度より小さい曲がりは角にしない
        return None
    t = ((cx - ax) * q[1] - (cy - ay) * q[0]) / den
    x, y = ax + t * r[0], ay + t * r[1]
    if math.dist((x, y), (bx, by)) > max_m or math.dist((x, y), (cx, cy)) > max_m:
        return None
    return (x, y)


STRAIGHT_TOL_M = 3.5
ROAD_STRAIGHT_M = 6.0  # 大きい道: これ以下の道の揺れはまっすぐとみなす
MAX_GAP_M = 50.0
GAP_SKIP_END_M = 80.0  # 歩き始め・終わりは GPS がずれやすいので見ない


def tidy(line):
    """交差点の小さな輪・段差を消して、少し間引く。"""
    # 最後は 3.5m で間引く: 交差点で歩道⇔車道が切り替わる小さな折れ(2〜3m)を消して、まっすぐな道はまっすぐに
    return simplify(remove_spikes(simplify(remove_notches(remove_loops(line)), 1.0)), STRAIGHT_TOL_M)


def remove_spikes(line, short_m: float = 25.0, angle_deg: float = 50.0):
    """とがった小さな三角(行って鋭く戻る短い線)を消す。"""
    if len(line) < 3:
        return line
    lat0 = line[0][0]
    pts = list(line)
    changed = True
    while changed and len(pts) >= 3:
        changed = False
        xy = [_xy(p, lat0) for p in pts]
        for k in range(1, len(pts) - 1):
            a, b, c = xy[k - 1], xy[k], xy[k + 1]
            v1, v2 = (a[0] - b[0], a[1] - b[1]), (c[0] - b[0], c[1] - b[1])
            n1, n2 = math.hypot(*v1), math.hypot(*v2)
            if n1 == 0 or n2 == 0:
                continue
            ang = math.degrees(math.acos(max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))))
            if ang < angle_deg and min(n1, n2) < short_m:
                del pts[k]
                changed = True
                break
    return pts


def _seg_dist(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    n = dx * dx + dy * dy
    t = 0.0 if n == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / n))
    return math.dist(p, (a[0] + t * dx, a[1] + t * dy))


def max_gap_m(line, raw):
    """line の各点から元の GPS の線までの距離の最大。"""
    if len(line) < 2 or len(raw) < 2:
        return 0.0
    lat0 = raw[0][0]
    r = [_xy(p, lat0) for p in raw]
    worst = 0.0
    pts = densify(line, 10.0)
    total = path_length_m(pts)
    along = 0.0
    for idx, p in enumerate(pts):
        if idx:
            along += haversine_m(pts[idx - 1], p)
        if along < GAP_SKIP_END_M or total - along < GAP_SKIP_END_M:
            continue
        q = _xy(p, lat0)
        d = min(_seg_dist(q, r[i], r[i + 1]) for i in range(len(r) - 1))
        worst = max(worst, d)
    return worst


def remove_loops(line, max_loop_m: float = 120.0, close_m: float = 6.0):
    """交差点や折り返し地点でできる小さな輪(五角形など)を、行って戻る1本の線にする。"""
    if len(line) < 4:
        return line
    lat0 = line[0][0]
    xy = [_xy(p, lat0) for p in line]
    out, i = [], 0
    while i < len(xy):
        out.append(line[i])
        path, j_found = 0.0, None
        for j in range(i + 1, len(xy)):
            path += math.dist(xy[j - 1], xy[j])
            if path > max_loop_m:
                break
            if j - i >= 3 and math.dist(xy[i], xy[j]) < close_m:
                j_found = j
        if j_found:
            far = max(range(i + 1, j_found), key=lambda k: math.dist(xy[i], xy[k]))
            if math.dist(xy[i], xy[far]) > 15:  # 折り返し: いちばん遠い所まで行って戻る
                out.append(line[far])
            i = j_found
            continue
        i += 1
    return out


def _neighbor_sidewalk(edges, xy, ei, ej):
    """大きい道の区間 ei..ej の前後3本以内にある、平行な歩道の横の距離(+左 / -右, メートル)の平均。なければ None。"""
    found = []
    for k, ref in [(k, ei) for k in range(ei - 1, max(ei - 4, -1), -1)] + [(k, ej) for k in range(ej + 1, min(ej + 4, len(edges)))]:
        e = edges[k]
        if e.get("use") not in ("sidewalk", "footway"):
            continue
        b, en = edges[ref].get("begin_shape_index"), edges[ref].get("end_shape_index")
        wb, we = e.get("begin_shape_index"), e.get("end_shape_index")
        if not all(isinstance(v, int) for v in (b, en, wb, we)) or en <= b or we <= wb:
            continue
        (ax, ay), (bx, by) = xy[b], xy[en]
        (cx, cy), (dx2, dy2) = xy[wb], xy[we]
        rx, ry = bx - ax, by - ay
        sx, sy = dx2 - cx, dy2 - cy
        rn, sn = math.hypot(rx, ry), math.hypot(sx, sy)
        if rn < 1 or sn < 5:
            continue
        cos = abs(rx * sx + ry * sy) / (rn * sn)
        if cos < 0.87:  # 30度より斜めなら別の道
            continue
        mx, my = (cx + dx2) / 2, (cy + dy2) / 2
        d = (rx * (my - ay) - ry * (mx - ax)) / rn
        if 3 <= abs(d) <= 30:
            found.append(d)
    return sum(found) / len(found) if found else None


def _bearing(a, b):
    return math.degrees(math.atan2(b[1] - a[1], b[0] - a[0]))


def remove_notches(line, span_m: float = 40.0):
    """交差点の手前の小さな段差や横断歩道でのくるっとした回り道を、まっすぐにする。
    入る向きと出る向きがほぼ同じなのに、40m 以内で横にぶれて戻っている所だけを直す(角を曲がる所はそのまま)。"""
    if len(line) < 4:
        return line
    lat0 = line[0][0]
    xy = [_xy(p, lat0) for p in line]
    keep = [True] * len(xy)
    i = 1
    while i < len(xy) - 2:
        path = 0.0
        best = None
        for j in range(i + 1, len(xy) - 1):
            path += math.dist(xy[j - 1], xy[j])
            if path > span_m:
                break
            direct = math.dist(xy[i], xy[j])
            turn = abs((_bearing(xy[j], xy[j + 1]) - _bearing(xy[i - 1], xy[i]) + 180) % 360 - 180)
            if j - i >= 2 and turn < 35 and direct < 0.9 * path and path - direct > 3:
                best = j
        if best:
            for k in range(i + 1, best):
                keep[k] = False
            i = best
        else:
            i += 1
    return [p for p, k in zip(line, keep) if k]


def route_between(points: list[list[float]], kind: str) -> list[list[float]]:
    """地図で手直しするとき、置いた点と点のあいだを道に沿ってつなぐ。道が見つからなければ直線。"""
    import urllib.error
    import urllib.request

    body = {
        "locations": [{"lat": p[0], "lon": p[1], "type": "break"} for p in points],
        "costing": MATCH_COSTING.get(kind, "pedestrian"),
        "directions_type": "none",
    }
    request = urllib.request.Request(
        VALHALLA_URL.rsplit("/", 1)[0] + "/route", data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "walk-map/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError:
        return [list(p) for p in points]
    line: list[list[float]] = []
    for leg in result.get("trip", {}).get("legs", []):
        for point in decode_polyline6(leg.get("shape", "")):
            if not line or line[-1] != point:
                line.append(point)
    return line if len(line) >= 2 else [list(p) for p in points]


def match_pending(payload: dict, deadline: float, max_n: int = 100) -> dict:
    """Snap not-yet-matched walks until the deadline (epoch seconds)."""
    if not AUTO_MATCH:  # AI で道に合わせるのは、手で直した線を本人が頼んだときだけ
        return {"matched": 0, "failed": 0, "left": 0}
    done = failed = 0
    walks = sorted(payload.get("walks", {}).values(), key=lambda w: w.get("start") or "", reverse=True)
    for walk in walks:
        if done + failed >= max_n or time.time() > deadline:
            break
        version = walk.get("matchVersion") or 0
        if version == MATCH_VERSION or (walk.get("matched") and version >= MATCH_KEEP_FROM) or len(walk.get("coords") or []) < 2:
            continue
        try:
            matched = match_to_roads(walk["coords"], walk_kind(walk))
        except Exception as exc:  # 次の回にもう一度
            failed += 1
            print(f"  {walk.get('id')} を道に合わせられませんでした: {exc!r}"[:200])
            time.sleep(1.0)
            continue
        walk["matched"] = matched or []
        walk["matchVersion"] = MATCH_VERSION
        done += 1
    left = sum(1 for w in payload.get("walks", {}).values()
               if (w.get("matchVersion") or 0) != MATCH_VERSION and not (w.get("matched") and (w.get("matchVersion") or 0) >= MATCH_KEEP_FROM)
               and len(w.get("coords") or []) >= 2)
    return {"matched": done, "failed": failed, "left": left}


# ---------------------------------------------------------------- outputs

# 「ウォーク」で記録していても、平均がこれより速ければ自転車とみなす(実データの歩きは最大で約6km/h)
BIKE_SPEED_KMH = 7.0


def avg_speed_kmh(walk: dict) -> float:
    minutes = float(walk.get("durationMin") or 0)
    return float(walk.get("distanceKm") or 0) / (minutes / 60) if minutes > 0 else 0.0


def walk_kind(walk: dict) -> str:
    kind = walk.get("kind") or "walk"
    if kind == "walk" and avg_speed_kmh(walk) >= BIKE_SPEED_KMH:
        return "bike"
    return kind


def _year(walk: dict) -> str:
    return (walk.get("start") or "????")[:4]


def year_color(year: str, years: list[str]) -> str:
    return YEAR_COLORS[years.index(year) % len(YEAR_COLORS)] if year in years else YEAR_COLORS[0]


def sorted_walks(payload: dict) -> list[dict]:
    items = [w for w in payload.get("walks", {}).values() if len(w.get("coords") or []) >= 2]
    return sorted(items, key=lambda w: w.get("start") or "")


def walk_label(walk: dict) -> str:
    date = (walk.get("start") or "")[:10]
    return f"{date} {walk.get('distanceKm', 0):.2f}km"


def _line(walk: dict, raw: bool, edits: dict | None = None) -> list[list[float]]:
    edited = edit_line((edits or {}).get(str(walk.get("id"))))
    if edited and not raw:
        return edited
    matched = walk.get("matched")
    return walk["coords"] if raw or not matched or len(matched) < 2 else matched


def to_geojson(payload: dict, raw: bool = False, edits: dict | None = None) -> dict:
    walks = sorted_walks(payload)
    years = sorted({_year(w) for w in walks})
    features = []
    for walk in walks:
        year = _year(walk)
        features.append(
            {
                "type": "Feature",
                "properties": {
                    "id": walk["id"],
                    "name": walk_label(walk),
                    "title": walk.get("name"),
                    "start": walk.get("start"),
                    "distanceKm": walk.get("distanceKm"),
                    "durationMin": walk.get("durationMin"),
                    "avgHr": walk.get("avgHr"),
                    "year": year,
                    "month": (walk.get("start") or "")[:7],
                    "kind": walk_kind(walk),
                    "speedKmh": round(avg_speed_kmh(walk), 1),
                    "color": year_color(year, years),
                    "edited": bool((edits or {}).get(str(walk["id"]))),
                },
                "geometry": {"type": "LineString", "coordinates": [[c[1], c[0]] for c in _line(walk, raw, edits)]},
            }
        )
    return {"type": "FeatureCollection", "updatedAt": payload.get("updatedAt"), "years": years, "features": features}


def _kml_color(hex_color: str) -> str:
    r, g, b = hex_color[1:3], hex_color[3:5], hex_color[5:7]
    return f"ff{b}{g}{r}"


def build_kml(payload: dict) -> str:
    walks = sorted_walks(payload)
    years = sorted({_year(w) for w in walks})
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<kml xmlns="http://www.opengis.net/kml/2.2"><Document>',
        "<name>ウォーキング</name>",
    ]
    for year in years:
        out.append(
            f'<Style id="y{year}"><LineStyle><color>{_kml_color(year_color(year, years))}</color>'
            "<width>3</width></LineStyle></Style>"
        )
    for year in years:
        out.append(f"<Folder><name>{year}</name>")
        for walk in (w for w in walks if _year(w) == year):
            coords = " ".join(f"{c[1]},{c[0]}" for c in walk["coords"])
            desc = f"{walk.get('name', '')} / {walk.get('durationMin', 0)}分"
            out.append(
                f"<Placemark><name>{escape(walk_label(walk))}</name>"
                f"<description>{escape(desc)}</description><styleUrl>#y{year}</styleUrl>"
                f"<LineString><tessellate>1</tessellate><coordinates>{coords}</coordinates></LineString>"
                "</Placemark>"
            )
        out.append("</Folder>")
    out.append("</Document></kml>")
    return "\n".join(out)
