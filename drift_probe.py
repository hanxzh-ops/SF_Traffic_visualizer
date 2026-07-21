#!/usr/bin/env python3
"""
drift_probe.py  -  measure the real prediction error of the transit widget.

It polls the running widget's /api/vehicles endpoint. Every time a vehicle reports a
NEW fix, it compares where our motion models *predicted* it would be against the new
ground-truth position, and records the drift (in metres). This isolates the real cause
of the "runs ahead" problem using live data.

Two models are scored per sync:
  * velocity model : predict = last fix + (server velocity) x elapsed
  * schedule model : predict = interpolate the last fix's schedule track at the new time

Positive "signed" drift  = the model moved the dot FARTHER than the vehicle actually went
(i.e. over-estimation). Negative = under-estimation.

Run it (while the widget is running):   python3 drift_probe.py
Stop it with Ctrl-C to print the summary. A full CSV is written to drift_log.csv.

Pure standard library. Nothing is sent anywhere; it only reads localhost.
"""

import json
import math
import time
import csv
import os
import signal
import sys
import urllib.request
from datetime import datetime

URL = "http://127.0.0.1:8770/api/vehicles"
POLL_SECONDS = 2.0
OUT_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "drift_log.csv")

FIELDS = ["wall_time", "vehicle_id", "agency", "route", "mode", "gap_s",
          "actual_move_m", "vel_pred_m", "vel_signed_m",
          "sched_pred_m", "sched_signed_m", "sched_off_m"]


def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p = math.pi / 180.0
    a = (0.5 - math.cos((lat2 - lat1) * p) / 2 +
         math.cos(lat1 * p) * math.cos(lat2 * p) * (1 - math.cos((lon2 - lon1) * p)) / 2)
    return 2 * r * math.asin(math.sqrt(max(0.0, a)))


def speed_ms(vlat, vlon, lat):
    return math.hypot((vlat or 0) * 110540.0, (vlon or 0) * 111320.0 * math.cos(math.radians(lat)))


def sched_pos(track, tt):
    """Interpolate a schedule track [[epoch,lat,lon],...] at time tt -> (lat,lon)."""
    if not track or len(track) < 2:
        return None
    if tt <= track[0][0]:
        return track[0][1], track[0][2]
    if tt >= track[-1][0]:
        return track[-1][1], track[-1][2]
    for i in range(len(track) - 1):
        t0, la0, lo0 = track[i]
        t1, la1, lo1 = track[i + 1]
        if t0 <= tt <= t1:
            f = (tt - t0) / ((t1 - t0) or 1)
            return la0 + (la1 - la0) * f, lo0 + (lo1 - lo0) * f
    return track[-1][1], track[-1][2]


state = {}     # vehicle_id -> last observed record
rows = []       # accumulated drift records (dicts)
start_time = time.time()


def fetch():
    req = urllib.request.Request(URL, headers={"User-Agent": "drift-probe"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def process(data, writer, fh):
    for v in data.get("vehicles", []):
        vid = v.get("id")
        t = v.get("t")
        if vid is None or t is None:
            continue
        prev = state.get(vid)
        if prev and t != prev["t"]:
            gap = t - prev["t"]
            if 1.0 < gap < 1800.0:
                actual = haversine_m(prev["lat"], prev["lon"], v["lat"], v["lon"])
                sp = speed_ms(prev["vlat"], prev["vlon"], prev["lat"])
                vel_pred = sp * gap
                row = {
                    "wall_time": datetime.now().strftime("%H:%M:%S"),
                    "vehicle_id": vid,
                    "agency": str(vid).split("-")[0],
                    "route": v.get("route", ""),
                    "mode": v.get("mode", ""),
                    "gap_s": round(gap, 1),
                    "actual_move_m": round(actual, 1),
                    "vel_pred_m": round(vel_pred, 1),
                    "vel_signed_m": round(vel_pred - actual, 1),
                    "sched_pred_m": "",
                    "sched_signed_m": "",
                    "sched_off_m": "",
                }
                track = prev.get("track")
                sp2 = sched_pos(track, t) if track else None
                if sp2:
                    sched_pred = haversine_m(prev["lat"], prev["lon"], sp2[0], sp2[1])
                    sched_off = haversine_m(sp2[0], sp2[1], v["lat"], v["lon"])
                    row["sched_pred_m"] = round(sched_pred, 1)
                    row["sched_signed_m"] = round(sched_pred - actual, 1)
                    row["sched_off_m"] = round(sched_off, 1)
                rows.append(row)
                writer.writerow(row)
                fh.flush()
        state[vid] = {"t": t, "lat": v["lat"], "lon": v["lon"],
                      "vlat": v.get("vlat", 0), "vlon": v.get("vlon", 0),
                      "track": v.get("track"), "route": v.get("route"),
                      "mode": v.get("mode")}


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    if n == 0:
        return float("nan")
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0


def _pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return float("nan")
    return xs[min(len(xs) - 1, int(p / 100.0 * len(xs)))]


def summarize():
    print("\n" + "=" * 66)
    mins = (time.time() - start_time) / 60.0
    print("DRIFT SUMMARY  (%.1f min, %d syncs across %d vehicles)" %
          (mins, len(rows), len(state)))
    print("=" * 66)
    if not rows:
        print("No syncs captured yet - let it run longer (fixes arrive every 1-4 min).")
        return

    def block(label, sel):
        rs = [r for r in rows if sel(r)]
        if not rs:
            return
        gaps = [r["gap_s"] for r in rs]
        vsign = [r["vel_signed_m"] for r in rs]
        vratio = [r["vel_pred_m"] / r["actual_move_m"] for r in rs if r["actual_move_m"] > 3]
        ssign = [r["sched_signed_m"] for r in rs if r["sched_signed_m"] != ""]
        soff = [r["sched_off_m"] for r in rs if r["sched_off_m"] != ""]
        print("\n[%s]  n=%d" % (label, len(rs)))
        print("  sync gap s      : median %.0f   (p10 %.0f, p90 %.0f)" %
              (_median(gaps), _pct(gaps, 10), _pct(gaps, 90)))
        print("  actual move m   : median %.0f" % _median([r["actual_move_m"] for r in rs]))
        print("  VELOCITY model  : signed drift median %+.0f m  mean %+.0f m   (+ = overshoots)"
              % (_median(vsign), sum(vsign) / len(vsign)))
        if vratio:
            print("                    predicted/actual ratio median %.2fx  (>1 = too fast)"
                  % _median(vratio))
        if ssign:
            print("  SCHEDULE model  : signed drift median %+.0f m  mean %+.0f m"
                  % (_median(ssign), sum(ssign) / len(ssign)))
            print("                    abs offset from truth median %.0f m" % _median(soff))

    block("ALL", lambda r: True)
    block("BUS (GPS ground truth)", lambda r: r["mode"] == "bus")
    block("RAIL / METRO", lambda r: r["mode"] in ("rail", "subway", "metro", "tram"))
    print("\nFull log: %s" % OUT_CSV)
    print("Send me this summary (and the CSV if you can) and I'll pinpoint the fix.")


def main():
    print("drift_probe: polling %s every %.0fs" % (URL, POLL_SECONDS))
    print("Let it run through rush hour, then press Ctrl-C for the summary.\n")
    try:
        fetch()
    except Exception as e:
        print("Could not reach the widget at %s\n  (%s)\n"
              "Make sure it's running: ./start.sh" % (URL, e))
        sys.exit(1)

    fh = open(OUT_CSV, "w", newline="", encoding="utf-8")
    writer = csv.DictWriter(fh, fieldnames=FIELDS)
    writer.writeheader()

    def on_sigint(*_):
        summarize()
        fh.close()
        sys.exit(0)
    signal.signal(signal.SIGINT, on_sigint)

    last_print = 0
    while True:
        try:
            process(fetch(), writer, fh)
        except Exception as e:
            print("poll error:", e)
        if time.time() - last_print > 30:
            last_print = time.time()
            n = len(rows)
            if n:
                recent = rows[-min(n, 50):]
                vs = [r["vel_signed_m"] for r in recent]
                print("  ... %d syncs logged | recent velocity drift median %+.0f m"
                      % (n, _median(vs)))
            else:
                print("  ... waiting for first fixes (arrive every 1-4 min)")
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
