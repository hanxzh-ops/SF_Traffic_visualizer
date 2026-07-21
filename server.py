#!/usr/bin/env python3
"""
Transit Visualizer - local proxy + static server.

Pure Python standard library. No pip installs required.

What it does:
  * Serves the PCB-style widget (web/) on http://127.0.0.1:<port>/
  * Holds your free API keys (config.json) so the browser never sees them
  * Polls the active city's upstream feed on an interval and caches the result,
    so the widget can refresh smoothly without hammering rate-limited APIs
  * Normalizes every city/agency feed into one schema the frontend understands:
        vehicle = {id, lat, lon, route, color, mode, bearing}
        stop    = {lat, lon}
        line    = {color, coords: [[lat, lon], ...]}

Add a city by adding an entry under "cities" in config.json and pointing it at
one of the adapters below (siri511 / onebusaway), or write a new adapter
function and register it in ADAPTERS.
"""

import json
import math
import os
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
import zipfile
import io
import csv
import struct
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(ROOT, "web")
CONFIG_PATH = os.path.join(ROOT, "config.json")
CACHE_DIR = os.path.join(ROOT, ".cache")
os.makedirs(CACHE_DIR, exist_ok=True)

SSL_CTX = ssl.create_default_context()
USER_AGENT = "TransitVisualizer/1.0 (local widget)"

# --------------------------------------------------------------------------
# Shared state
# --------------------------------------------------------------------------
LOCK = threading.RLock()
STATE = {
    "vehicles": [],          # latest normalized vehicles
    "network": {"stops": [], "lines": []},
    "status": "starting",    # starting | live | demo | error
    "message": "",
    "updated": 0,            # epoch of last vehicle update
    "city": None,
    "generation": 0,         # bumped on config change to cancel old threads
}


def log(*a):
    print("[server]", *a, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG_PATH)


def public_config(cfg):
    """Config safe to hand the browser - strips API keys."""
    cities = {}
    for cid, c in cfg.get("cities", {}).items():
        cities[cid] = {
            "name": c.get("name", cid),
            "has_key": bool(c.get("api_key")),
            "adapter": c.get("adapter"),
        }
    return {
        "active_city": cfg.get("active_city"),
        "location": cfg.get("location"),
        "range_km": cfg.get("range_km"),
        "refresh_seconds": cfg.get("refresh_seconds"),
        "window": cfg.get("window", {}),
        "theme": cfg.get("theme", {}),
        "cities": cities,
    }


# --------------------------------------------------------------------------
# Geo helpers
# --------------------------------------------------------------------------
def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p = math.pi / 180.0
    a = (0.5 - math.cos((lat2 - lat1) * p) / 2 +
         math.cos(lat1 * p) * math.cos(lat2 * p) *
         (1 - math.cos((lon2 - lon1) * p)) / 2)
    return 2 * r * math.asin(math.sqrt(a))


def deg_spans(lat, range_km):
    """Full lat/lon span (degrees) covering +/- range_km from center."""
    lat_span = (range_km / 111.0) * 2.0
    lon_span = (range_km / (111.0 * max(0.2, math.cos(math.radians(lat))))) * 2.0
    return lat_span, lon_span


def decode_polyline(s):
    """Decode a Google encoded polyline into [[lat, lon], ...]."""
    coords, index, lat, lon = [], 0, 0, 0
    n = len(s)
    while index < n:
        for is_lon in (False, True):
            shift, result = 0, 0
            while True:
                if index >= n:
                    return coords
                b = ord(s[index]) - 63
                index += 1
                result |= (b & 0x1f) << shift
                shift += 5
                if b < 0x20:
                    break
            dv = ~(result >> 1) if (result & 1) else (result >> 1)
            if is_lon:
                lon += dv
            else:
                lat += dv
        coords.append([lat / 1e5, lon / 1e5])
    return coords


def norm_color(c, fallback):
    if not c:
        return fallback
    c = str(c).strip()
    if not c:
        return fallback
    if not c.startswith("#"):
        c = "#" + c
    if len(c) == 7:
        return c.upper()
    return fallback


# The widget viewport is rectangular (portrait) but range is a radius; fetch a radius large
# enough to cover the viewport corners so vehicles fill the whole window (the client fades
# them at the real screen edge). ~2x covers up to a 2:1 portrait aspect.
VIEW_FACTOR = 2.0

# Signature colors used as a fallback when a feed doesn't supply a route color.
AGENCY_COLORS = {
    "BA": "#0099D8", "SF": "#E4002B", "AC": "#19A974", "CT": "#E31837",
    "GG": "#0067A0", "SM": "#005DAA", "SC": "#0B6E4F", "SS": "#7A5CC0",
    "DEFAULT": "#46C7C7",
}
MODE_BY_ROUTE_TYPE = {0: "tram", 1: "subway", 2: "rail", 3: "bus", 4: "ferry"}
RAIL_MODES = ("rail", "subway", "metro", "tram", "ferry", "lightRail", "light_rail")


def _hsl_to_hex(h, s, l):
    c = (1 - abs(2 * l - 1)) * s
    x = c * (1 - abs((h / 60.0) % 2 - 1))
    m = l - c / 2
    if h < 60:   r, g, b = c, x, 0
    elif h < 120: r, g, b = x, c, 0
    elif h < 180: r, g, b = 0, c, x
    elif h < 240: r, g, b = 0, x, c
    elif h < 300: r, g, b = x, 0, c
    else:         r, g, b = c, 0, x
    return "#%02X%02X%02X" % (int((r + m) * 255), int((g + m) * 255), int((b + m) * 255))


def hash_color(s):
    """Stable, vivid color per line id - so each bus route gets its own dot color."""
    h = 2166136261
    for ch in str(s):
        h = ((h ^ ord(ch)) * 16777619) & 0xFFFFFFFF
    hue = h % 360
    sat = 0.62 + (h >> 9 & 0xFF) / 255.0 * 0.28      # 0.62 - 0.90
    lig = 0.55 + (h >> 17 & 0xFF) / 255.0 * 0.12     # 0.55 - 0.67 (bright on dark board)
    return _hsl_to_hex(hue, sat, lig)


def line_color(mode, line_ref, meta_color, agency):
    """Rail/metro -> official route color (from the feed). Bus -> distinct per line."""
    if mode in RAIL_MODES:
        return meta_color or hash_color("%s:%s" % (agency, line_ref))
    return hash_color("%s:%s" % (agency, line_ref))


def rkey(ag, x):
    """Normalized route key used to match a vehicle to its own route geometry."""
    if x is None:
        return None
    s = str(x).strip().upper().replace(" ", "")
    return ("%s:%s" % (ag, s)) if s else None


def _parse_iso_epoch(s):
    if not s:
        return None
    try:
        from datetime import datetime
        s = s.strip().replace("Z", "+00:00")
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def _parse_duration(s):
    """ISO-8601 duration like 'PT2M30S' or '-PT1M' -> signed seconds (SIRI Delay field)."""
    if not s:
        return None
    import re
    m = re.match(r"(-)?P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", str(s).strip())
    if not m:
        return None
    sign = -1 if m.group(1) else 1
    d, h, mi, se = (int(x) if x else 0 for x in m.group(2, 3, 4, 5))
    return sign * (d * 86400 + h * 3600 + mi * 60 + se)


# Stop id -> (lat, lon) per agency, used to turn OnwardCall stop refs into positions.
_STOP_COORDS_CACHE = {}
_BG_TASKS = set()


def _bg(key, fn):
    """Run fn once in the background (deduped by key). Used to warm slow caches
    without blocking the first vehicle render."""
    with LOCK:
        if key in _BG_TASKS:
            return
        _BG_TASKS.add(key)

    def run():
        try:
            fn()
        except Exception as e:
            log("bg task failed", key, e)
        finally:
            with LOCK:
                _BG_TASKS.discard(key)
    threading.Thread(target=run, daemon=True).start()


def _load_stop_coords(city, ag):
    """Blocking fetch+parse of an agency's stop coordinates; populates the cache."""
    if ag in _STOP_COORDS_CACHE:
        return _STOP_COORDS_CACHE[ag]
    cf = os.path.join(CACHE_DIR, "stops_%s.json" % ag)
    coords = None
    if os.path.exists(cf) and (time.time() - os.path.getmtime(cf) < 86400):
        try:
            coords = json.load(open(cf, encoding="utf-8"))
        except Exception:
            coords = None
    if coords is None:
        coords = {}
        try:
            url = "%s/stops?api_key=%s&operator_id=%s&format=json" % (
                city["base"], urllib.parse.quote(city.get("api_key", "")), ag)
            data = json.loads(http_get(url))
            root = data.get("Siri", data) if isinstance(data, dict) else {}
            contents = root.get("Contents", root) if isinstance(root, dict) else {}
            sd = contents.get("dataObjects", contents) if isinstance(contents, dict) else {}
            arr = sd.get("ScheduledStopPoint", []) if isinstance(sd, dict) else []
            if isinstance(arr, dict):
                arr = [arr]
            for s in arr:
                loc = s.get("Location", {}) or {}
                sid = str(s.get("id") or s.get("Id") or "")
                try:
                    coords[sid] = [float(loc.get("Latitude")), float(loc.get("Longitude"))]
                except (TypeError, ValueError):
                    continue
            json.dump(coords, open(cf, "w", encoding="utf-8"))
        except Exception as e:
            log("511 stop coords failed for", ag, e)
    _STOP_COORDS_CACHE[ag] = coords
    return coords


def _stop_coords(city, ag):
    """Non-blocking accessor: returns cached coords or {} now and warms in the
    background, so vehicle positions render immediately (schedule tracks fill in)."""
    if ag in _STOP_COORDS_CACHE:
        return _STOP_COORDS_CACHE[ag]
    _bg("stops:" + ag, lambda: _load_stop_coords(city, ag))
    return {}


DEFAULT_DWELL = 20.0   # seconds a vehicle waits at a stop when the feed gives no departure time
DWELL_BY_MODE = {"rail": 30.0, "subway": 30.0, "metro": 30.0, "tram": 20.0,
                 "ferry": 120.0, "bus": 15.0}


def _siri_onward_track(j, t0, lat0, lon0, coords, limit=8, dwell=DEFAULT_DWELL):
    """Build a [[epoch, lat, lon], ...] schedule track: current position, then for each
    upcoming stop BOTH an arrival and a departure waypoint at the same location.

    Using EXPECTED arrival/departure times (which already include real-time delay) means:
      * travel segments take the predicted travel time, and
      * the vehicle PAUSES at each station for its dwell (arrival -> departure).
    Without the dwell pause the dot runs ahead of the real vehicle within every segment;
    modelling it keeps predicted speed honest. Dwell comes from ExpectedDepartureTime when
    the feed provides it, otherwise a small default."""
    track = [[round(t0, 1), round(lat0, 6), round(lon0, 6)]]
    oc = j.get("OnwardCalls")
    if not oc:
        return track
    calls = oc.get("OnwardCall") if isinstance(oc, dict) else oc
    if isinstance(calls, dict):
        calls = [calls]
    last_t = t0
    for c in (calls or [])[:limit]:
        arr = _parse_iso_epoch(c.get("ExpectedArrivalTime") or c.get("AimedArrivalTime"))
        dep = _parse_iso_epoch(c.get("ExpectedDepartureTime") or c.get("AimedDepartureTime"))
        if arr is None:
            arr = dep
        co = coords.get(str(c.get("StopPointRef") or ""))
        if not (arr and co) or arr <= last_t + 1:
            continue
        la, lo = round(co[0], 6), round(co[1], 6)
        track.append([round(arr, 1), la, lo])          # arrive at the station
        d = dep if (dep and dep > arr) else (arr + dwell)
        track.append([round(d, 1), la, lo])            # ... and dwell there until departure
        last_t = d
    return track


# Per-vehicle last fix, used to estimate velocity for the predict/correct estimator.
VEH_HISTORY = {}   # id -> {"lat","lon","t"}
SPEED_CAP = {"rail": 45.0, "subway": 45.0, "ferry": 20.0, "bus": 30.0, "tram": 25.0}


def estimate_velocity(vid, lat, lon, t, bearing, mode, fallback_speed=None):
    """Return (vlat_per_s, vlon_per_s). Predict step uses constant velocity; this is
    the 'state estimator' that gets corrected on every real API fix.

    Priority: (1) velocity from the previous fix of this vehicle; (2) bearing +
    schedule-derived speed (or a mode default) when only one sample exists."""
    cap = SPEED_CAP.get(mode, 30.0)
    prev = VEH_HISTORY.get(vid)
    VEH_HISTORY[vid] = {"lat": lat, "lon": lon, "t": t}
    vlat = vlon = 0.0
    if prev:
        dt = t - prev["t"]
        if 1.0 <= dt <= 600.0:
            vlat = (lat - prev["lat"]) / dt
            vlon = (lon - prev["lon"]) / dt
            # clamp to a sane top speed
            spd = haversine_km(prev["lat"], prev["lon"], lat, lon) * 1000.0 / dt
            if spd > cap and spd > 0:
                k = cap / spd
                vlat *= k; vlon *= k
            return vlat, vlon
    # single sample: project along bearing at an estimated speed
    if bearing is not None:
        spd = fallback_speed if (fallback_speed and fallback_speed > 0) else \
            (16.0 if mode in RAIL_MODES else 8.0)
        spd = min(spd, cap)
        br = math.radians(bearing)
        vnorth = spd * math.cos(br)
        veast = spd * math.sin(br)
        vlat = vnorth / 111000.0
        vlon = veast / (111000.0 * max(0.2, math.cos(math.radians(lat))))
    return vlat, vlon


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
        raw = r.read()
    # 511 occasionally returns a UTF-8 BOM
    return raw.decode("utf-8-sig", errors="replace")


def http_get_bytes(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
        return r.read()


# ==========================================================================
# Adapter: 511.org SF Bay Area (SIRI JSON + GTFS static for line geometry)
# ==========================================================================
_LINE_META_CACHE = {}  # (city_id, agency) -> {lineRef: {color, mode, name}}


def _siri511_line_meta(city, agency):
    """Non-blocking route color/mode lookup. Returns cached data immediately, or {} now
    while warming in the background - so the first vehicle render isn't gated on the large
    /lines feed. Cached to disk for 24h (it's nearly static)."""
    if agency in _LINE_META_CACHE:
        return _LINE_META_CACHE[agency]
    cache_file = os.path.join(CACHE_DIR, "lines_%s.json" % agency)
    if os.path.exists(cache_file) and (time.time() - os.path.getmtime(cache_file) < 86400):
        try:
            meta = json.load(open(cache_file, encoding="utf-8"))
            _LINE_META_CACHE[agency] = meta
            return meta
        except Exception:
            pass
    _bg("lines:" + agency, lambda: _load_line_meta(city, agency))
    return {}


def _load_line_meta(city, agency):
    if agency in _LINE_META_CACHE:
        return _LINE_META_CACHE[agency]
    cache_file = os.path.join(CACHE_DIR, "lines_%s.json" % agency)
    meta = {}
    try:
        url = "%s/lines?api_key=%s&operator_id=%s&format=json" % (
            city["base"], urllib.parse.quote(city.get("api_key", "")), agency)
        data = json.loads(http_get(url))
        if isinstance(data, dict):
            data = data.get("Lines", data.get("lines", []))
        for ln in data or []:
            lid = str(ln.get("Id") or ln.get("id") or "")
            meta[lid] = {
                "color": norm_color(ln.get("Color"),
                                    AGENCY_COLORS.get(agency, AGENCY_COLORS["DEFAULT"])),
                "mode": (ln.get("TransportMode") or ln.get("transport_mode") or "bus"),
                "name": ln.get("PublicCode") or ln.get("Name") or lid,
            }
        try:
            json.dump(meta, open(cache_file, "w", encoding="utf-8"))
        except Exception:
            pass
    except Exception as e:
        log("511 lines meta failed for", agency, e)
    _LINE_META_CACHE[agency] = meta
    return meta


_GTFS_ROUTE_META = {}   # agency -> {ROUTE_ID(upper): {color, mode, short}}


def _gtfs_route_meta(ag):
    """Authoritative route color + mode from the agency's GTFS routes.txt (the /lines
    SIRI feed often omits colors - e.g. it returns every BART line as plain blue).
    Reads the GTFS zip the network builder already downloads; {} until it's present."""
    if ag in _GTFS_ROUTE_META:
        return _GTFS_ROUTE_META[ag]
    cache_zip = os.path.join(CACHE_DIR, "gtfs_%s.zip" % ag)
    if not os.path.exists(cache_zip):
        return {}
    meta = {}
    try:
        with zipfile.ZipFile(cache_zip) as z:
            names = {n.lower(): n for n in z.namelist()}
            if "routes.txt" in names:
                with z.open(names["routes.txt"]) as fh:
                    for row in csv.DictReader(io.TextIOWrapper(fh, "utf-8-sig")):
                        rid = str(row.get("route_id") or "")
                        try:
                            rtype = int(row.get("route_type"))
                        except (TypeError, ValueError):
                            rtype = 3
                        meta[rid.upper()] = {
                            "color": norm_color(row.get("route_color"), None),
                            "mode": MODE_BY_ROUTE_TYPE.get(rtype, "bus"),
                            "short": row.get("route_short_name") or "",
                        }
        _GTFS_ROUTE_META[ag] = meta
    except Exception as e:
        log("gtfs route meta failed for", ag, e)
    return meta


# ==========================================================================
# GTFS-Realtime (protobuf) decoder - dependency-free.
# SIRI VehicleMonitoring doesn't carry BART train positions and often omits
# OnwardCalls; GTFS-RT VehiclePositions + TripUpdates carry both, for every agency.
# ==========================================================================
def _pb_read_varint(buf, i):
    shift = 0
    result = 0
    while True:
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, i
        shift += 7


def _pb_fields(buf):
    """Yield (field_number, wire_type, value) for a protobuf message.
    value is an int (varint / 32 / 64 bit) or bytes (length-delimited)."""
    i, n = 0, len(buf)
    while i < n:
        key, i = _pb_read_varint(buf, i)
        fn, wt = key >> 3, key & 7
        if wt == 0:
            val, i = _pb_read_varint(buf, i)
        elif wt == 2:
            ln, i = _pb_read_varint(buf, i)
            val = buf[i:i + ln]; i += ln
        elif wt == 5:
            val = buf[i:i + 4]; i += 4
        elif wt == 1:
            val = buf[i:i + 8]; i += 8
        else:
            return
        yield fn, wt, val


def _pb_f32(b):
    return struct.unpack("<f", b)[0] if len(b) == 4 else None


# GTFS-RT field numbers (from the gtfs-realtime.proto spec)
def parse_vehicle_positions(blob):
    """-> [{trip_id, route_id, id, lat, lon, bearing, t}] from a FeedMessage."""
    out = []
    for fn, wt, val in _pb_fields(blob):            # FeedMessage.entity = field 2
        if fn != 2 or wt != 2:
            continue
        vp = ent_id = None
        for f, w, v in _pb_fields(val):             # FeedEntity
            if f == 1 and w == 2:
                ent_id = v.decode("utf-8", "replace")
            elif f == 4 and w == 2:                 # .vehicle (VehiclePosition)
                vp = v
        if vp is None:
            continue
        trip_id = route_id = veh_id = stop_id = None
        lat = lon = bearing = t = None
        for f, w, v in _pb_fields(vp):
            if f == 1 and w == 2:                   # .trip (TripDescriptor)
                for f2, w2, v2 in _pb_fields(v):
                    if f2 == 1 and w2 == 2: trip_id = v2.decode("utf-8", "replace")
                    elif f2 == 5 and w2 == 2: route_id = v2.decode("utf-8", "replace")
            elif f == 2 and w == 2:                 # .position (Position)
                for f2, w2, v2 in _pb_fields(v):
                    if f2 == 1 and w2 == 5: lat = _pb_f32(v2)
                    elif f2 == 2 and w2 == 5: lon = _pb_f32(v2)
                    elif f2 == 3 and w2 == 5: bearing = _pb_f32(v2)
            elif f == 8 and w == 2:                 # .vehicle (VehicleDescriptor)
                for f2, w2, v2 in _pb_fields(v):
                    if f2 == 1 and w2 == 2: veh_id = v2.decode("utf-8", "replace")
            elif f == 7 and w == 2:                 # .stop_id (current stop)
                stop_id = v.decode("utf-8", "replace")
            elif f == 5 and w == 0:                 # .timestamp
                t = v
        # keep vehicles with either coordinates OR a stop_id (BART reports stop, not GPS)
        if (lat is None or lon is None) and not stop_id:
            continue
        out.append({"trip_id": trip_id, "route_id": route_id,
                    "id": veh_id or trip_id or ent_id, "stop_id": stop_id,
                    "lat": lat, "lon": lon, "bearing": bearing, "t": t})
    return out


def parse_trip_updates(blob):
    """-> {trip_id: {"route_id": str, "stus": [(stop_id, arrival_epoch, departure_epoch)]}}."""
    res = {}
    for fn, wt, val in _pb_fields(blob):            # FeedMessage.entity = field 2
        if fn != 2 or wt != 2:
            continue
        tu = None
        for f, w, v in _pb_fields(val):             # FeedEntity.trip_update = field 3
            if f == 3 and w == 2:
                tu = v
        if tu is None:
            continue
        trip_id = route_id = None
        stus = []
        for f, w, v in _pb_fields(tu):
            if f == 1 and w == 2:                   # .trip (TripDescriptor)
                for f2, w2, v2 in _pb_fields(v):
                    if f2 == 1 and w2 == 2: trip_id = v2.decode("utf-8", "replace")
                    elif f2 == 5 and w2 == 2: route_id = v2.decode("utf-8", "replace")
            elif f == 2 and w == 2:                 # .stop_time_update (repeated)
                stop_id = arr = dep = None
                for f2, w2, v2 in _pb_fields(v):
                    if f2 == 4 and w2 == 2:         # .stop_id
                        stop_id = v2.decode("utf-8", "replace")
                    elif f2 == 2 and w2 == 2:       # .arrival (StopTimeEvent)
                        for f3, w3, v3 in _pb_fields(v2):
                            if f3 == 2 and w3 == 0: arr = v3   # .time (int64)
                    elif f2 == 3 and w2 == 2:       # .departure
                        for f3, w3, v3 in _pb_fields(v2):
                            if f3 == 2 and w3 == 0: dep = v3
                stus.append((stop_id, arr, dep))
        if trip_id:
            res[trip_id] = {"route_id": route_id, "stus": stus}
    return res


def _stus_waypoints(stus, gstops):
    """Turn stop-time updates into time-ordered [epoch, lat, lon] waypoints (arrival +
    departure at each stop, so dwell is represented)."""
    wps = []
    for stop_id, arr, dep in stus:
        co = gstops.get(str(stop_id))
        if not co:
            continue
        a = arr or dep
        if a is None:
            continue
        wps.append([a, co[0], co[1]])
        d = dep or arr
        if d and d > a:
            wps.append([d, co[0], co[1]])
    wps.sort(key=lambda w: w[0])
    return wps


def _interp_waypoints(wps, now):
    """Position at time `now` along the waypoint timeline, or None if outside it."""
    if not wps:
        return None
    if now < wps[0][0] - 1:
        return None                                 # trip hasn't reached its first listed stop
    if now > wps[-1][0]:
        return None                                 # trip is finished
    for i in range(len(wps) - 1):
        t0, la0, lo0 = wps[i]
        t1, la1, lo1 = wps[i + 1]
        if t0 <= now <= t1:
            f = (now - t0) / ((t1 - t0) or 1)
            return la0 + (la1 - la0) * f, lo0 + (lo1 - lo0) * f
    return wps[0][1], wps[0][2]


_GTFS_STOP_CACHE = {}   # agency -> {stop_id: [lat, lon]}  (from GTFS stops.txt)
_TU_CACHE = {}          # agency -> {"t": epoch, "data": {trip_id: [(stop_id, arr, dep)]}}


def _gtfs_stop_coords(ag):
    """Stop coordinates keyed by GTFS stop_id (matches TripUpdates stop_ids)."""
    if ag in _GTFS_STOP_CACHE:
        return _GTFS_STOP_CACHE[ag]
    cache_zip = os.path.join(CACHE_DIR, "gtfs_%s.zip" % ag)
    if not os.path.exists(cache_zip):
        return {}
    coords = {}
    try:
        with zipfile.ZipFile(cache_zip) as z:
            names = {n.lower(): n for n in z.namelist()}
            if "stops.txt" in names:
                with z.open(names["stops.txt"]) as fh:
                    for row in csv.DictReader(io.TextIOWrapper(fh, "utf-8-sig")):
                        try:
                            coords[str(row.get("stop_id"))] = [float(row["stop_lat"]),
                                                               float(row["stop_lon"])]
                        except (TypeError, ValueError, KeyError):
                            continue
        _GTFS_STOP_CACHE[ag] = coords
    except Exception as e:
        log("gtfs stop coords failed for", ag, e)
    return coords


def _gtfsrt511_agency_vehicles(city, ag, center, range_km):
    """GTFS-Realtime source: actual VehiclePositions (incl. BART) + TripUpdates for
    delay-aware, dwell-modelled schedule tracks. Raises on HTTP error (429 handling)."""
    apikey = urllib.parse.quote(city.get("api_key", ""))
    base = city["base"]
    vlist = parse_vehicle_positions(
        http_get_bytes("%s/vehiclepositions?api_key=%s&agency=%s" % (base, apikey, ag), timeout=30))
    # trip updates change slowly; cache to spend fewer requests
    tu = _TU_CACHE.get(ag)
    if not tu or time.time() - tu["t"] > 240:
        try:
            data = parse_trip_updates(
                http_get_bytes("%s/tripupdates?api_key=%s&agency=%s" % (base, apikey, ag), timeout=30))
            tu = {"t": time.time(), "data": data}
            _TU_CACHE[ag] = tu
        except Exception as e:
            log("gtfsrt tripupdates failed for", ag, e)
            tu = tu or {"t": time.time(), "data": {}}
    trip_stus = tu["data"]
    gmeta = _gtfs_route_meta(ag)
    gstops = _gtfs_stop_coords(ag)
    edge = range_km * VIEW_FACTOR
    now = time.time()
    out = []

    def build(vid, rid, lat, lon, t, bearing, wps):
        gm = gmeta.get((rid or "").upper(), {})
        mode = gm.get("mode", "bus")
        color = line_color(mode, rid, gm.get("color"), ag)
        vlat, vlon = estimate_velocity(vid, lat, lon, t, bearing, mode)
        # schedule track: current pos, then upcoming arrival/departure (dwell) waypoints
        dwell = DWELL_BY_MODE.get(mode, DEFAULT_DWELL)
        track = [[round(t, 1), round(lat, 6), round(lon, 6)]]
        last = t
        for w in wps:
            wt, wla, wlo = w[0], w[1], w[2]
            if wt <= last + 1:
                continue
            track.append([round(wt, 1), round(wla, 6), round(wlo, 6)])
            last = wt
        rec = {"id": vid, "lat": lat, "lon": lon, "route": gm.get("short") or rid or "",
               "color": color, "mode": mode, "bearing": bearing,
               "t": t, "vlat": vlat, "vlon": vlon,
               "rk": [k for k in (rkey(ag, rid),) if k]}
        if len(track) >= 2:
            rec["track"] = track
        return rec

    # --- 1) vehicles with real GPS (buses) ---
    seen_trips = set()
    for v in vlist:
        tid = v.get("trip_id")
        if tid:
            seen_trips.add(tid)
        lat, lon = v.get("lat"), v.get("lon")
        if lat is None or lon is None:               # no GPS -> use current stop if known
            co = gstops.get(str(v.get("stop_id")))
            if not co:
                continue
            lat, lon = co[0], co[1]
        if haversine_km(center["lat"], center["lon"], lat, lon) > edge:
            continue
        info = trip_stus.get(tid) or {}
        wps = _stus_waypoints(info.get("stus", []), gstops) if info else []
        wps = [w for w in wps if w[0] > (v.get("t") or now)]
        out.append(build("%s-%s" % (ag, v.get("id")), v.get("route_id") or "",
                         lat, lon, v.get("t") or now, v.get("bearing"), wps))

    # --- 2) trips WITHOUT GPS (e.g. BART): synthesize position from the schedule ---
    for tid, info in trip_stus.items():
        if tid in seen_trips:
            continue
        wps = _stus_waypoints(info.get("stus", []), gstops)
        pos = _interp_waypoints(wps, now)
        if pos is None:                              # not currently running
            continue
        lat, lon = pos
        if haversine_km(center["lat"], center["lon"], lat, lon) > edge:
            continue
        # Send a WINDOW of real stops (the one just passed + all upcoming) rather than the raw
        # straight-line-interpolated point. The client snaps these stops to the route shape and
        # interpolates ALONG the curve, so the train follows the actual track (e.g. the curved
        # Berkeley-hills tunnel) instead of floating across the hills on a straight chord.
        fut_idx = next((i for i, w in enumerate(wps) if w[0] > now), len(wps))
        window = wps[max(0, fut_idx - 1):]
        rec = build("%s-%s" % (ag, tid), info.get("route_id") or "",
                    lat, lon, now, None, [])
        if len(window) >= 2:
            rec["track"] = [[round(w[0], 1), round(w[1], 6), round(w[2], 6)] for w in window]
        else:
            continue                                 # not enough schedule to place it on the line
        rec["synth"] = True          # GPS-less: position derived from schedule
        out.append(rec)
    return out


def gtfsrt511_vehicles(cfg, city, center, range_km):
    """Batch wrapper (demo-key check / non-rotating callers)."""
    if not city.get("api_key"):
        return None
    out = []
    for ag in city.get("agencies", []):
        try:
            out.extend(_gtfsrt511_agency_vehicles(city, ag, center, range_km))
        except Exception as e:
            log("gtfsrt agency failed", ag, e)
    return out


def _siri511_agency_vehicles(city, ag, center, range_km):
    """Fetch one agency's live vehicles. Raises on HTTP error so the caller can
    preserve the previous cache (e.g. on a transient 429)."""
    apikey = city.get("api_key", "")
    meta = _siri511_line_meta(city, ag)
    gmeta = _gtfs_route_meta(ag)               # GTFS colors/modes (authoritative)
    coords = _stop_coords(city, ag)            # stop id -> [lat, lon] for schedule tracks
    url = "%s/VehicleMonitoring?api_key=%s&agency=%s&format=json" % (
        city["base"], urllib.parse.quote(apikey), ag)
    data = json.loads(http_get(url))
    root = data.get("Siri", data) if isinstance(data, dict) else {}
    sd = root.get("ServiceDelivery", {}) or {}
    vmd = sd.get("VehicleMonitoringDelivery", {}) or {}
    if isinstance(vmd, list):
        vmd = vmd[0] if vmd else {}
    acts = vmd.get("VehicleActivity") or []
    if isinstance(acts, dict):
        acts = [acts]
    out = []
    edge = range_km * VIEW_FACTOR   # fill the rectangular viewport; client fades at screen edge
    for act in acts:
        j = act.get("MonitoredVehicleJourney", {})
        loc = j.get("VehicleLocation", {}) or {}
        try:
            lat = float(loc.get("Latitude")); lon = float(loc.get("Longitude"))
        except (TypeError, ValueError):
            continue
        if haversine_km(center["lat"], center["lon"], lat, lon) > edge:
            continue
        lref = str(j.get("LineRef") or "")
        gm = gmeta.get(lref.upper())
        if gm:                                   # GTFS: real color + mode (e.g. BART line colors)
            mode, mcolor = gm["mode"], gm["color"]
        else:                                    # fallback to the /lines feed
            m = meta.get(lref, {})
            mode, mcolor = m.get("mode", "bus"), m.get("color")
        color = line_color(mode, lref, mcolor, ag)
        try:
            bearing = float(j.get("Bearing"))
        except (TypeError, ValueError):
            bearing = None
        fjr = j.get("FramedVehicleJourneyRef", {}) or {}
        vid = "%s-%s" % (ag, j.get("VehicleRef") or fjr.get("DatedVehicleJourneyRef") or lref)
        # timestamp of this fix (when the vehicle actually reported)
        t = _parse_iso_epoch(act.get("RecordedAtTime")) or time.time()
        # schedule-derived speed from the next onward call (distance / ETA), if present
        sched_speed = _siri_onward_speed(j, lat, lon, t)
        vlat, vlon = estimate_velocity(vid, lat, lon, t, bearing, mode, sched_speed)
        # schedule track: upcoming stops at their expected (delay-aware) arrival times,
        # with a dwell pause at each station so the dot doesn't run ahead
        track = _siri_onward_track(j, t, lat, lon, coords,
                                   dwell=DWELL_BY_MODE.get(mode, DEFAULT_DWELL))
        delay = _parse_duration(j.get("Delay"))
        pln = j.get("PublishedLineName")
        rk = [k for k in (rkey(ag, lref), rkey(ag, pln)) if k]
        rec = {
            "id": vid,
            "lat": lat, "lon": lon, "route": pln or lref,
            "color": color, "mode": mode, "bearing": bearing,
            "t": t, "vlat": vlat, "vlon": vlon, "rk": rk,
        }
        if len(track) >= 2:
            rec["track"] = track
        if delay is not None:
            rec["delay"] = delay
        out.append(rec)
    return out


def _siri_onward_speed(j, lat, lon, t):
    """Estimate speed (m/s) from the next OnwardCall: distance to it / time until ETA."""
    oc = j.get("OnwardCalls")
    if not oc:
        return None
    calls = oc.get("OnwardCall") if isinstance(oc, dict) else oc
    if isinstance(calls, dict):
        calls = [calls]
    if not calls:
        return None
    c0 = calls[0]
    try:
        dist = float(c0.get("DistanceFromCall"))
    except (TypeError, ValueError):
        dist = None
    eta = _parse_iso_epoch(c0.get("ExpectedArrivalTime") or c0.get("AimedArrivalTime"))
    if dist and eta:
        dtt = eta - t
        if 5.0 < dtt < 3600.0 and dist > 0:
            return dist / dtt
    return None


def siri511_vehicles(cfg, city, center, range_km):
    """Batch fetch (used by demo-key check / non-rotating callers)."""
    if not city.get("api_key", ""):
        return None  # signal: no key -> caller may use demo
    out = []
    for ag in city.get("agencies", []):
        try:
            out.extend(_siri511_agency_vehicles(city, ag, center, range_km))
        except Exception as e:
            log("511 vehicles failed for", ag, e)
    return out


def siri511_network(cfg, city, center, range_km):
    """Stops via /stops; line geometry via GTFS static shapes (cached to disk)."""
    stops, lines = [], []
    apikey = city.get("api_key", "")
    for ag in city.get("agencies", []):
        # --- stops (blocking load here; the vehicle path uses the non-blocking accessor) ---
        try:
            for lat, lon in _load_stop_coords(city, ag).values():
                if haversine_km(center["lat"], center["lon"], lat, lon) <= range_km * VIEW_FACTOR:
                    stops.append({"lat": lat, "lon": lon})
        except Exception as e:
            log("511 stops failed for", ag, e)
        # --- line geometry from GTFS shapes ---
        try:
            lines.extend(_siri511_gtfs_lines(city, ag, center, range_km))
        except Exception as e:
            log("511 gtfs lines failed for", ag, e)
    return {"stops": stops, "lines": lines}


def _siri511_gtfs_lines(city, ag, center, range_km):
    """Download & parse GTFS once per agency (cached to disk), return colored polylines in range."""
    apikey = city.get("api_key", "")
    cache_zip = os.path.join(CACHE_DIR, "gtfs_%s.zip" % ag)
    if (not os.path.exists(cache_zip)) or (time.time() - os.path.getmtime(cache_zip) > 7 * 86400):
        url = "%s/datafeeds?api_key=%s&operator_id=%s" % (
            city["base"], urllib.parse.quote(apikey), ag)
        blob = http_get_bytes(url, timeout=90)
        with open(cache_zip, "wb") as f:
            f.write(blob)
    out = []
    with zipfile.ZipFile(cache_zip) as z:
        names = {n.lower(): n for n in z.namelist()}
        if "shapes.txt" not in names:
            return out
        route_color = {}
        route_short = {}
        if "routes.txt" in names:
            with z.open(names["routes.txt"]) as fh:
                for row in csv.DictReader(io.TextIOWrapper(fh, "utf-8-sig")):
                    route_color[row.get("route_id")] = norm_color(
                        row.get("route_color"), AGENCY_COLORS.get(ag, AGENCY_COLORS["DEFAULT"]))
                    route_short[row.get("route_id")] = row.get("route_short_name") or ""
        shape_route = {}   # shape_id -> (route_id, direction_id)
        if "trips.txt" in names:
            with z.open(names["trips.txt"]) as fh:
                for row in csv.DictReader(io.TextIOWrapper(fh, "utf-8-sig")):
                    sid = row.get("shape_id")
                    if sid and sid not in shape_route:
                        shape_route[sid] = (row.get("route_id"), row.get("direction_id", "0"))
        shapes = {}
        with z.open(names["shapes.txt"]) as fh:
            for row in csv.DictReader(io.TextIOWrapper(fh, "utf-8-sig")):
                sid = row.get("shape_id")
                try:
                    lat = float(row["shape_pt_lat"]); lon = float(row["shape_pt_lon"])
                    seq = int(row["shape_pt_sequence"])
                except (TypeError, ValueError, KeyError):
                    continue
                shapes.setdefault(sid, []).append((seq, lat, lon))
        # Keep the LONGEST shape per (route, direction) - so a vehicle can snap to the
        # geometry that matches its actual direction of travel, not an arbitrary pattern.
        best = {}   # (route_id, direction_id) -> (npoints, shape_id)
        for sid, pts in shapes.items():
            key = shape_route.get(sid, (sid, "0"))
            if key not in best or len(pts) > best[key][0]:
                best[key] = (len(pts), sid)
        for (rid, _dir), (_n, sid) in best.items():
            pts = sorted(shapes[sid])
            coords = [[la, lo] for _, la, lo in pts]
            if not any(haversine_km(center["lat"], center["lon"], la, lo) <= range_km
                       for la, lo in coords):
                continue
            keys = [k for k in (rkey(ag, rid), rkey(ag, route_short.get(rid))) if k]
            out.append({"color": route_color.get(rid, AGENCY_COLORS.get(ag, AGENCY_COLORS["DEFAULT"])),
                        "coords": coords, "rk": keys})
    return out


# ==========================================================================
# Adapter: OneBusAway (Puget Sound / Seattle) - JSON REST
# ==========================================================================
def _oba_url(city, method, **params):
    params["key"] = city.get("api_key", "TEST")
    return "%s/%s.json?%s" % (city["base"], method, urllib.parse.urlencode(params))


def onebusaway_vehicles(cfg, city, center, range_km):
    lat_span, lon_span = deg_spans(center["lat"], range_km)
    url = _oba_url(city, "trips-for-location", lat=center["lat"], lon=center["lon"],
                   latSpan=lat_span, lonSpan=lon_span, includeStatus="true", includeTrip="true")
    data = json.loads(http_get(url))
    d = data.get("data", {})
    refs = d.get("references", {})
    routes = {r["id"]: r for r in refs.get("routes", [])}
    trips = {t["id"]: t for t in refs.get("trips", [])}
    oba_stops = {s["id"]: s for s in refs.get("stops", [])}
    out = []
    for item in d.get("list", []):
        st = item.get("status") or {}
        pos = st.get("position") or {}
        try:
            lat = float(pos["lat"]); lon = float(pos["lon"])
        except (TypeError, KeyError, ValueError):
            continue
        if haversine_km(center["lat"], center["lon"], lat, lon) > range_km * VIEW_FACTOR:
            continue
        trip = trips.get(item.get("tripId"), {})
        route = routes.get(trip.get("routeId"), {})
        rid = route.get("id") or trip.get("routeId") or item.get("tripId")
        mode = MODE_BY_ROUTE_TYPE.get(route.get("type"), "bus")
        meta_color = norm_color(route.get("color"), None) if route.get("color") else None
        color = line_color(mode, rid, meta_color, "OBA")
        bearing = st.get("orientation")
        try:
            bearing = float(bearing)
        except (TypeError, ValueError):
            bearing = None
        vid = item.get("tripId")
        tms = st.get("lastUpdateTime") or st.get("lastLocationUpdateTime")
        t = (tms / 1000.0) if isinstance(tms, (int, float)) and tms > 1e11 else time.time()
        vlat, vlon = estimate_velocity(vid, lat, lon, t, bearing, mode)
        rec = {
            "id": vid,
            "lat": lat, "lon": lon,
            "route": route.get("shortName") or route.get("longName") or "",
            "color": color, "mode": mode, "bearing": bearing,
            "t": t, "vlat": vlat, "vlon": vlon,
        }
        rec["rk"] = [k for k in (rkey("OBA", rid),) if k]
        # minimal schedule track: current pos -> next stop at its expected time
        ns = oba_stops.get(st.get("nextStop"))
        off = st.get("nextStopTimeOffset")
        dev = st.get("scheduleDeviation")
        if ns and isinstance(off, (int, float)) and off > 1:
            try:
                nslat, nslon = round(float(ns["lat"]), 6), round(float(ns["lon"]), 6)
                dwell = DWELL_BY_MODE.get(mode, DEFAULT_DWELL)
                rec["track"] = [[round(t, 1), round(lat, 6), round(lon, 6)],
                                [round(t + off, 1), nslat, nslon],            # arrive next stop
                                [round(t + off + dwell, 1), nslat, nslon]]    # dwell there
            except (TypeError, KeyError, ValueError):
                pass
        if isinstance(dev, (int, float)):
            rec["delay"] = dev
        out.append(rec)
    return out


def onebusaway_network(cfg, city, center, range_km, max_routes=70):
    lat_span, lon_span = deg_spans(center["lat"], range_km)
    stops, lines = [], []
    try:
        url = _oba_url(city, "stops-for-location", lat=center["lat"], lon=center["lon"],
                       latSpan=lat_span, lonSpan=lon_span)
        data = json.loads(http_get(url))
        for s in data.get("data", {}).get("list", []):
            try:
                stops.append({"lat": float(s["lat"]), "lon": float(s["lon"])})
            except (TypeError, KeyError, ValueError):
                continue
    except Exception as e:
        log("oba stops failed", e)
    try:
        url = _oba_url(city, "routes-for-location", lat=center["lat"], lon=center["lon"],
                       latSpan=lat_span, lonSpan=lon_span)
        data = json.loads(http_get(url))
        route_list = data.get("data", {}).get("list", [])[:max_routes]
        for r in route_list:
            try:
                rtype = MODE_BY_ROUTE_TYPE.get(r.get("type"), "bus")
                mc = norm_color(r.get("color"), None) if r.get("color") else None
                color = line_color(rtype, r["id"], mc, "OBA")
                keys = [k for k in (rkey("OBA", r["id"]),) if k]
                u2 = _oba_url(city, "stops-for-route/" + r["id"])
                rd = json.loads(http_get(u2)).get("data", {})
                entry = rd.get("entry", {})
                for pl in entry.get("polylines", []):
                    coords = decode_polyline(pl.get("points", ""))
                    if coords:
                        lines.append({"color": color, "coords": coords, "rk": keys})
            except Exception as e:
                log("oba route shape failed", r.get("id"), e)
    except Exception as e:
        log("oba routes failed", e)
    return {"stops": stops, "lines": lines}


ADAPTERS = {
    "siri511": (siri511_vehicles, siri511_network),
    "gtfsrt511": (gtfsrt511_vehicles, siri511_network),   # GTFS-RT positions, GTFS static map
    "onebusaway": (onebusaway_vehicles, onebusaway_network),
}

# Adapters that support one-agency-at-a-time fetching (round-robin under the rate budget).
AGENCY_VEHICLE_FN = {
    "siri511": _siri511_agency_vehicles,
    "gtfsrt511": _gtfsrt511_agency_vehicles,
}


# ==========================================================================
# Demo fallback - synthesize vehicles so the board lights up without a key
# ==========================================================================
def demo_vehicles(center, range_km, lines, t):
    palette = ["#E4002B", "#0099D8", "#19A974", "#F5A623", "#9B59B6",
               "#FF6B35", "#00C2A8", "#FF4FA3"]
    out = []
    paths = [ln["coords"] for ln in lines if len(ln.get("coords", [])) > 4][:24]

    def pos_on_path(path, tt, i):
        speed = 0.04 + (i % 5) * 0.012
        f = ((tt * speed) + i * 0.13) % 1.0
        idx = f * (len(path) - 1)
        a = path[int(idx)]; b = path[min(int(idx) + 1, len(path) - 1)]
        fr = idx - int(idx)
        return a[0] + (b[0] - a[0]) * fr, a[1] + (b[1] - a[1]) * fr

    def pos_orbit(tt, i):
        ang = tt * 0.2 + i
        rad = (range_km * 0.6) * (0.3 + 0.6 * ((i % 5) / 5.0))
        dlat = (rad / 111.0) * math.sin(ang + i)
        dlon = (rad / (111.0 * math.cos(math.radians(center["lat"])))) * math.cos(ang * 1.3 + i)
        return center["lat"] + dlat, center["lon"] + dlon

    now = time.time()
    if paths:
        for i, path in enumerate(paths):
            lat, lon = pos_on_path(path, t, i)
            lat1, lon1 = pos_on_path(path, t + 1, i)   # +1s -> velocity per second
            out.append({"id": "demo-%d" % i, "lat": lat, "lon": lon, "route": "DEMO",
                        "color": palette[i % len(palette)], "mode": "rail", "bearing": None,
                        "t": now, "vlat": lat1 - lat, "vlon": lon1 - lon})
    else:
        for i in range(14):
            lat, lon = pos_orbit(t, i)
            lat1, lon1 = pos_orbit(t + 1, i)
            out.append({"id": "demo-%d" % i, "lat": lat, "lon": lon, "route": "DEMO",
                        "color": palette[i % len(palette)], "mode": "bus", "bearing": None,
                        "t": now, "vlat": lat1 - lat, "vlon": lon1 - lon})
    return out


# ==========================================================================
# Background workers
# ==========================================================================
def build_network(cfg, gen):
    cfg2 = cfg
    city_id = cfg2["active_city"]
    city = cfg2["cities"][city_id]
    center = cfg2["location"]
    range_km = cfg2["range_km"]
    _, net_fn = ADAPTERS[city["adapter"]]
    try:
        net = net_fn(cfg2, city, center, range_km)
    except Exception as e:
        log("network build error", e)
        net = {"stops": [], "lines": []}
    with LOCK:
        if STATE["generation"] == gen:
            STATE["network"] = net
            log("network ready: %d stops, %d lines" % (len(net["stops"]), len(net["lines"])))


def _safe_interval(cfg, city):
    """Seconds between upstream calls. If the city declares max_requests_per_hour,
    never exceed it: one call per interval => interval >= 3600 / budget."""
    refresh = max(5, int(cfg.get("refresh_seconds", 15)))
    budget = city.get("max_requests_per_hour")
    if budget:
        return max(refresh, int(math.ceil(3600.0 / float(budget))))
    return refresh


def _sleep_gen(gen, seconds):
    for _ in range(max(1, int(seconds * 2))):
        with LOCK:
            if STATE["generation"] != gen:
                return False
        time.sleep(0.5)
    return True


def _publish(gen, **kw):
    with LOCK:
        if STATE["generation"] == gen:
            kw["updated"] = time.time()
            STATE.update(**kw)


def poll_vehicles(gen):
    agency_cache = {}   # ag -> vehicles, preserved across cycles (so a 429 doesn't blank the map)
    rr = 0              # round-robin pointer
    first_pass = True   # on startup, sweep ALL agencies so the map populates at once
    while True:
        with LOCK:
            if STATE["generation"] != gen:
                return
        cfg = load_config()
        city_id = cfg["active_city"]
        city = cfg["cities"][city_id]
        center = cfg["location"]
        range_km = cfg["range_km"]
        adapter = city["adapter"]
        interval = _safe_interval(cfg, city)
        if adapter == "gtfsrt511":
            interval *= 2   # two endpoints per cycle (vehiclepositions + tripupdates)
        # prune stale estimator history (vehicles not seen in over an hour)
        cutoff = time.time() - 3600
        for k in [k for k, hv in VEH_HISTORY.items() if hv["t"] < cutoff]:
            VEH_HISTORY.pop(k, None)
        try:
            if adapter in AGENCY_VEHICLE_FN and city.get("api_key"):
                agency_fn = AGENCY_VEHICLE_FN[adapter]
                ags = city.get("agencies", []) or []
                msg = ""
                # First pass: fetch every agency so vehicles appear right away. After that,
                # one agency per cycle (round-robin) to respect the 60 req/hour budget.
                targets = list(ags) if first_pass else ([ags[rr % len(ags)]] if ags else [])
                if not first_pass and ags:
                    rr += 1
                # a vehicle absent from ONE poll (feed hiccup / BART past its schedule horizon)
                # is kept this long so it doesn't blink out mid-map; it keeps moving meanwhile.
                grace = 1.5 * max(1, len(ags)) * interval + 30
                merged = lambda: [rec["v"] for b in agency_cache.values() for rec in b.values()]
                for ag in targets:
                    try:
                        fresh = agency_fn(city, ag, center, range_km)
                        now_s = time.time()
                        bucket = agency_cache.setdefault(ag, {})
                        for veh in fresh:
                            bucket[veh["id"]] = {"v": veh, "seen": now_s}
                        for vid in [k for k, r in bucket.items() if now_s - r["seen"] > grace]:
                            del bucket[vid]
                        if first_pass:
                            _publish(gen, vehicles=merged(), status="live", message="", city=city_id)
                    except urllib.error.HTTPError as he:
                        if he.code == 429:
                            msg = "511 rate limit hit - backing off (limit is 60/hour)."
                            interval = max(interval, 120)
                        else:
                            msg = "%s: HTTP %s" % (ag, he.code)
                    except Exception as e:
                        log("511 agency failed", ag, e)
                for k in list(agency_cache):          # drop agencies no longer configured
                    if k not in ags:
                        agency_cache.pop(k, None)
                first_pass = False
                vehicles = merged()
                if not vehicles and not msg:
                    msg = "Connected - waiting for vehicles..."
                _publish(gen, vehicles=vehicles, status="live", message=msg, city=city_id)
            elif adapter in AGENCY_VEHICLE_FN:     # no key -> demo
                with LOCK:
                    net = STATE["network"]
                vehicles = demo_vehicles(center, range_km, net["lines"], time.time())
                _publish(gen, vehicles=vehicles, status="demo", city=city_id,
                         message="No API key set - showing demo motion. Add a key in Settings.")
                interval = max(5, int(cfg.get("refresh_seconds", 15)))
            else:
                veh_fn, _ = ADAPTERS[adapter]
                vehicles = veh_fn(cfg, city, center, range_km)
                if vehicles is None:
                    with LOCK:
                        net = STATE["network"]
                    vehicles = demo_vehicles(center, range_km, net["lines"], time.time())
                    _publish(gen, vehicles=vehicles, status="demo", city=city_id,
                             message="No API key set - showing demo motion. Add a key in Settings.")
                else:
                    _publish(gen, vehicles=vehicles, status="live", city=city_id,
                             message="" if vehicles else "Connected - no vehicles in range right now.")
        except Exception as e:
            log("poll error", e)
            _publish(gen, status="error", message=str(e))
        if not _sleep_gen(gen, interval):
            return


def start_workers(cfg):
    with LOCK:
        STATE["generation"] += 1
        gen = STATE["generation"]
        STATE.update(vehicles=[], network={"stops": [], "lines": []},
                     status="starting", message="", city=cfg["active_city"])
    threading.Thread(target=build_network, args=(cfg, gen), daemon=True).start()
    threading.Thread(target=poll_vehicles, args=(gen,), daemon=True).start()


# ==========================================================================
# HTTP
# ==========================================================================
CONTENT_TYPES = {".html": "text/html", ".js": "application/javascript",
                 ".css": "text/css", ".json": "application/json",
                 ".svg": "image/svg+xml", ".ico": "image/x-icon"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/api/config":
            return self._send(200, public_config(load_config()))
        if path == "/api/vehicles":
            now = time.time()
            with LOCK:
                vs = STATE["vehicles"]
                # stamp each vehicle's age so the client can dead-reckon from its last fix
                out = []
                for v in vs:
                    v2 = dict(v)
                    v2["age"] = max(0.0, now - v.get("t", now))
                    out.append(v2)
                return self._send(200, {
                    "vehicles": out, "status": STATE["status"],
                    "message": STATE["message"], "updated": STATE["updated"],
                    "server_now": now, "city": STATE["city"]})
        if path == "/api/network":
            with LOCK:
                return self._send(200, STATE["network"])
        # static
        rel = path.lstrip("/") or "index.html"
        full = os.path.normpath(os.path.join(WEB_DIR, rel))
        if not full.startswith(WEB_DIR) or not os.path.isfile(full):
            return self._send(404, {"error": "not found"})
        ext = os.path.splitext(full)[1].lower()
        with open(full, "rb") as f:
            data = f.read()
        return self._send(200, data, CONTENT_TYPES.get(ext, "application/octet-stream"))

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/config":
            return self._send(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length", 0))
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        cfg = load_config()
        # whitelist of editable fields
        for k in ("active_city", "range_km", "refresh_seconds"):
            if k in payload:
                cfg[k] = payload[k]
        if "location" in payload and isinstance(payload["location"], dict):
            cfg["location"].update({kk: payload["location"][kk]
                                    for kk in ("label", "lat", "lon")
                                    if kk in payload["location"]})
        if "api_keys" in payload and isinstance(payload["api_keys"], dict):
            for cid, key in payload["api_keys"].items():
                if cid in cfg.get("cities", {}):
                    cfg["cities"][cid]["api_key"] = key
        save_config(cfg)
        _LINE_META_CACHE.clear()
        start_workers(cfg)
        return self._send(200, {"ok": True, "config": public_config(cfg)})


def main():
    cfg = load_config()
    host = cfg.get("server", {}).get("host", "127.0.0.1")
    port = int(cfg.get("server", {}).get("port", 8770))
    start_workers(cfg)
    httpd = ThreadingHTTPServer((host, port), Handler)
    log("Transit Visualizer running at http://%s:%d/" % (host, port))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("shutting down")


if __name__ == "__main__":
    main()
