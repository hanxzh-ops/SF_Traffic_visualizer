# SF Transit Visualizer

A lightweight, always-on **live transit map** for the desktop corner — a PCB-style board where
every BART train and bus glides along its line in real time. Stations are dots, routes are
colored traces, and each vehicle is a glowing dot in its official line color.

The interesting part isn't the map — it's the **control and estimation** underneath. The public
feed is rate-limited to 60 requests/hour, so real positions arrive only once every ~4–5 minutes.
Turning that sparse, laggy signal into smooth, believable real-time motion is a filtering problem,
and most of this repo is the solution to it.

> Runtime dependency: **Python 3 only** (already on macOS / most Linux). No Node, no build step,
> no framework, no pip installs.

---

## Demo

*30-second screen recording, 4× speed — the live map during rush hour.*

<!--
  To show the demo here, either:
  1. Edit this README on github.com and DRAG your .mov/.gif into the text box (GitHub
     uploads it and inserts a link automatically), or
  2. Add files to a docs/ folder and uncomment:
       ![demo](docs/demo.gif)
       ![board](docs/board.png)
-->
_(demo clip — add via the GitHub editor; see the comment in this file)_

---

## Highlights

- **Real-time from a once-every-4-minutes feed.** Per-vehicle predict/correct estimation fills the
  gap between updates and snaps back to truth on each sync (details below).
- **BART with no GPS.** BART doesn't broadcast train positions — only predicted stop times. Trains
  are reconstructed from the schedule and placed on the actual curved route geometry.
- **Dependency-free GTFS-Realtime.** A small hand-rolled protobuf decoder reads 511's
  `VehiclePositions` + `TripUpdates` (no `protobuf` package).
- **Rate-budget aware.** Round-robin polling and disk caching keep the widget under the 60 req/hour
  cap without the UI ever stalling.
- **Extensible.** SF Bay Area and Seattle presets out of the box; add a city with one JSON block.
- **Tiny footprint.** Stdlib Python proxy + a single vanilla-JS canvas; idles near 0% CPU.

---

## Real-time from a sparse signal (the estimator)

Because ground-truth fixes arrive only every ~4–5 minutes, each vehicle runs a lightweight
**predict / correct** loop, modeled in **one dimension: distance along its route line**.

- **Predict — schedule-paced motion.** Between fixes the vehicle follows the *shape* of its
  timetable (stop spacing, dwell at stations) rather than a constant velocity, so it accelerates,
  crawls, and pauses where the real vehicle would.
- **Correct — α–β filter with integral feedback.** At each real fix the filter corrects position
  (α) and velocity (β) toward the measurement, and an **integral "pace" term** learns the
  systematic bias and cancels it. Real rush-hour logs showed agency ETAs run **~15% optimistic**,
  so the loop settles the pace near 0.85 (per-line *and* fleet-wide) and drives the chronic
  over-prediction to zero instead of letting it accumulate.
- **On-shape placement.** Positions are interpolated **along the route polyline**, so a train on a
  curved segment (e.g. the Berkeley-hills BART tunnel) rides the track instead of cutting across
  the map on a straight chord.

Every gain was tuned against **real drift logs** (see [Diagnostics](#diagnostics)), not by eye.

---

## Quick start

### macOS / Linux

```bash
cd "SF Transit Visualizer"
cp config.example.json config.json     # first time only
./start.sh
```

`start.sh` boots the local proxy and opens the widget as a frameless corner window. It works
immediately in **demo mode** (simulated motion) so you can see it run; add a free API key (below)
and it switches to live data. Stop with `./stop.sh`.

### Windows

Double-click `start-windows.bat` (requires Python 3 + Chrome or Edge).

---

## Getting live data (free API keys)

Open the widget → **⚙ gear** → paste your key → **Apply**. Keys are stored only in your local
`config.json` and never sent to the browser.

- **SF Bay Area** (BART, Muni, AC Transit, Caltrain, …): free key at
  <https://511.org/open-data/token>. Bay Area uses 511's **GTFS-Realtime** feeds.
- **Seattle / Puget Sound** (Sound Transit, King County Metro, …): works out of the box on the
  shared `TEST` key; request your own from `oba_api_key@soundtransit.org`.

> 511 hard-limits each token to **60 requests/hour**. The proxy respects this automatically
> (round-robin polling + caching), so it never 429s — at the cost of a ~4–5 min position refresh,
> which the estimator bridges.

---

## Configuration (`config.json`)

| Field | Meaning |
|---|---|
| `active_city` | Which preset is shown (`bayarea`, `seattle`, or one you add). |
| `location` | `{label, lat, lon}` — the center of the map. |
| `range_km` | Display radius (the widget fills the viewport out to ~2× this). |
| `refresh_seconds` | Minimum poll interval (also bounded by the rate budget). |
| `window` | Corner, size, margin of the frameless window. |
| `theme` | Board / trace / stop colors and glow toggle. |
| `cities.<id>.api_key` | Your key (kept local; `config.json` is git-ignored). |
| `cities.bayarea.max_requests_per_hour` | Rate budget the poller stays under. |

Everything except keys is also editable live from the ⚙ panel.

---

## How it works

```
 browser widget  ──fetch──▶  local Python proxy  ──poll──▶  511 / OneBusAway
 (canvas, vanilla JS)        (server.py, stdlib)            (your free key)
        ▲                          │  decode · normalize · cache
        └────── /api/vehicles ◀────┘  (decouples 60 fps UI from the rate limit)
```

- **`server.py`** — stdlib HTTP server. Holds keys, decodes GTFS-Realtime (custom protobuf reader),
  synthesizes BART from `TripUpdates`, normalizes every feed to `{vehicles, stops, lines}`, and
  serves the widget. Polls upstream on a rate-budgeted round-robin and caches to disk.
- **`web/`** — a single canvas page. Projects lat/lon locally, runs the per-vehicle estimator each
  frame, colors by route, and idles (skips redraws) when nothing moves.

---

## Adding a city

Most US systems publish either a **511-style** or **OneBusAway** feed, so a new city is usually
one block under `cities` in `config.json`:

```jsonc
"mycity": {
  "name": "My City",
  "adapter": "onebusaway",                 // or "gtfsrt511" / "siri511"
  "base": "https://api.<region>.onebusaway.org/api/where",
  "api_key": "TEST"
}
```

For a different feed format, add an adapter in `server.py` and register it in `ADAPTERS`; each
adapter just returns the shared normalized schema.

---

## Diagnostics

`drift_probe.py` polls the running widget and logs, at every real fix, how far each prediction
model drifted from the new ground-truth position — split into velocity vs schedule model and bus
vs rail — plus the sync intervals. This is how the pace correction (~0.85) was measured.

```bash
python3 drift_probe.py     # Ctrl-C after ~20 min → prints a summary, writes drift_log.csv
```

---

## Notes & limitations

- Prediction accuracy is bounded by the feed: buses have GPS (ground truth), BART is only as good
  as its published stop-time predictions (no train GPS exists in the feed).
- With a 60 req/hour cap, the position *refresh* is inherently slow; the estimator makes motion
  smooth between refreshes but can't beat the underlying update rate.
- The frameless window docks to a corner; true always-on-top needs a small OS helper (see below).

<details>
<summary>Always-on-top (optional)</summary>

- **macOS:** a one-line [Hammerspoon](https://www.hammerspoon.org) rule, or keep it on a corner.
- **Linux:** `wmctrl -r "Transit Visualizer" -b add,above`, or the WM's *Always on Top*.
- **Windows:** Microsoft PowerToys → Always on Top (`Win+Ctrl+T`).
</details>

---

## Tech

Python 3 standard library (HTTP server, custom GTFS-RT protobuf decoder, zip/csv for static GTFS)
· vanilla JavaScript + Canvas (no framework, no build) · 511 GTFS-Realtime & OneBusAway feeds.
