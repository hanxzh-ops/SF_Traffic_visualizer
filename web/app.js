"use strict";

// ---- state ----
let CFG = null;
let NET = { stops: [], lines: [] };
let VEH = new Map();          // id -> vehicle render state
let ACTIVE_KEYS = new Set();  // route keys with a live vehicle right now (lines light up)
let lastVehFetch = 0;
let netRetries = 0;

const canvas = document.getElementById("map");
const ctx = canvas.getContext("2d");
let W = 0, H = 0, DPR = 1;

// ---- projection ----
function project(lat, lon) {
  const c = CFG.location;
  const latRad = c.lat * Math.PI / 180;
  const pad = 18;
  const S = (Math.min(W, H) / 2 - pad) / (CFG.range_km / 111);
  const x = W / 2 + (lon - c.lon) * Math.cos(latRad) * S;
  const y = H / 2 - (lat - c.lat) * S;
  return [x, y];
}

function resize() {
  DPR = Math.min(window.devicePixelRatio || 1, 2);
  W = window.innerWidth; H = window.innerHeight;
  canvas.width = Math.round(W * DPR);
  canvas.height = Math.round(H * DPR);
  ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
}
window.addEventListener("resize", resize);

// ---- route geometry: vehicles travel ALONG the line, not along a free vector ----
let PATHS = [];          // [{pts, cum(meters), len, bbox, rk}]
let PATH_BY_KEY = {};    // route key -> [pathIdx, ...]  (for route-matched snapping)
function mLatLon(lat) { return [110540, 111320 * Math.cos(lat * Math.PI / 180)]; }
function metersBetween(aLat, aLon, bLat, bLon) {
  const [mLa, mLo] = mLatLon((aLat + bLat) / 2);
  return Math.hypot((bLat - aLat) * mLa, (bLon - aLon) * mLo);
}
function buildPaths() {
  PATHS = []; PATH_BY_KEY = {};
  for (const ln of NET.lines) {
    const pts = ln.coords;
    if (!pts || pts.length < 2) continue;
    const cum = [0];
    let minLat = 90, maxLat = -90, minLon = 180, maxLon = -180;
    for (let i = 0; i < pts.length; i++) {
      const p = pts[i];
      minLat = Math.min(minLat, p[0]); maxLat = Math.max(maxLat, p[0]);
      minLon = Math.min(minLon, p[1]); maxLon = Math.max(maxLon, p[1]);
      if (i > 0) cum.push(cum[i - 1] + metersBetween(pts[i - 1][0], pts[i - 1][1], p[0], p[1]));
    }
    const idx = PATHS.length;
    PATHS.push({ pts, cum, len: cum[cum.length - 1], rk: ln.rk || [],
                 bbox: { minLat, maxLat, minLon, maxLon } });
    for (const k of (ln.rk || [])) (PATH_BY_KEY[k] || (PATH_BY_KEY[k] = [])).push(idx);
  }
}
// Snap a point to one path (or all). Returns {idx, dist, s, tEast, tNorth} where
// s = distance along the path (m) and (tEast,tNorth) is the unit tangent there.
function snapOne(pi, lat, lon, mLa, mLo) {
  const P = PATHS[pi], pts = P.pts;
  const px = lon * mLo, py = lat * mLa;
  let best = null;
  for (let i = 0; i + 1 < pts.length; i++) {
    const ax = pts[i][1] * mLo, ay = pts[i][0] * mLa;
    const bx = pts[i + 1][1] * mLo, by = pts[i + 1][0] * mLa;
    const vx = bx - ax, vy = by - ay;
    const wl = vx * vx + vy * vy || 1e-9;
    let t = ((px - ax) * vx + (py - ay) * vy) / wl;
    t = t < 0 ? 0 : t > 1 ? 1 : t;
    const cx = ax + vx * t, cy = ay + vy * t;
    const dd = Math.hypot(px - cx, py - cy);
    if (!best || dd < best.dist) {
      const segLen = Math.sqrt(wl) || 1;
      best = { idx: pi, dist: dd, s: P.cum[i] + segLen * t, tEast: vx / segLen, tNorth: vy / segLen };
    }
  }
  return best;
}
function snapAll(lat, lon) {
  const [mLa, mLo] = mLatLon(lat);
  let best = null;
  for (let pi = 0; pi < PATHS.length; pi++) {
    const b = PATHS[pi].bbox;
    if (lat < b.minLat - 0.004 || lat > b.maxLat + 0.004 ||
        lon < b.minLon - 0.004 || lon > b.maxLon + 0.004) continue;
    const s = snapOne(pi, lat, lon, mLa, mLo);
    if (s && (!best || s.dist < best.dist)) best = s;
  }
  return best;
}
function pointAtDistance(P, d) {
  const cum = P.cum, pts = P.pts;
  if (d <= 0) return pts[0];
  if (d >= P.len) return pts[pts.length - 1];
  let lo = 0, hi = cum.length - 1;
  while (lo + 1 < hi) { const mid = (lo + hi) >> 1; if (cum[mid] <= d) lo = mid; else hi = mid; }
  const seg = cum[hi] - cum[lo] || 1e-9, f = (d - cum[lo]) / seg;
  return [pts[lo][0] + (pts[hi][0] - pts[lo][0]) * f, pts[lo][1] + (pts[hi][1] - pts[lo][1]) * f];
}
// Candidate paths that belong to the vehicle's OWN route (route-matched snapping).
function routePaths(v) {
  if (!v.rk || !v.rk.length) return null;
  const set = new Set();
  for (const k of v.rk) for (const i of (PATH_BY_KEY[k] || [])) set.add(i);
  return set.size ? [...set] : null;
}
// Lock a vehicle onto a path at its current fix: choose path, along-distance, direction, speed.
function railVehicle(v) {
  if (!PATHS.length) { v.pathIdx = -1; return; }
  const [mLa, mLo] = mLatLon(v.fixLat);
  let snap = null, matched = false;
  // 1) snap among the vehicle's OWN route lines (correct direction/pattern), if known
  const cand = routePaths(v);
  if (cand) {
    for (const pi of cand) {
      const s = snapOne(pi, v.fixLat, v.fixLon, mLa, mLo);
      if (s && (!snap || s.dist < snap.dist)) snap = s;
    }
    // The route key is authoritative, so trust it even if the reported point is off the curve
    // (synthesized BART is a straight-line estimate; the schedule then places it on the shape).
    if (snap) matched = true;
  }
  // 2) otherwise prefer staying on the current line
  if (!snap && v.pathIdx >= 0 && PATHS[v.pathIdx]) {
    const s = snapOne(v.pathIdx, v.fixLat, v.fixLon, mLa, mLo);
    if (s && s.dist <= 90) snap = s;
  }
  // 3) last resort: nearest line of any route
  if (!snap) snap = snapAll(v.fixLat, v.fixLon);
  // If we matched the vehicle's own route, allow up to 250 m; otherwise (foreign line) only
  // accept if it's essentially ON it (<70 m). This stops a vehicle whose route has no geometry
  // from gliding along an unrelated nearby line - a source of large phantom drift.
  // Matched to the vehicle's own route -> trust it at any distance (synth BART's raw point can
  // be km off the curve; the schedule then places it on the shape). Foreign line -> must be ~on it.
  if (!snap || (!matched && snap.dist > 70)) { v.pathIdx = -1; return; }
  // velocity in meter space, to choose travel direction and speed magnitude
  const vEast = v.vlon * mLo, vNorth = v.vlat * mLa;
  const speed = Math.hypot(vEast, vNorth);                    // m/s ALONG the line
  let dir = (snap.tEast * vEast + snap.tNorth * vNorth) >= 0 ? 1 : -1;
  if (speed < 0.3 && v.dir) dir = v.dir;                      // keep heading if nearly stopped
  v.pathIdx = snap.idx; v.fixDist = snap.s; v.dir = dir; v.speed = speed;
}

// ---- drawing ----
function drawBoard() {
  const g = ctx.createRadialGradient(W / 2, H / 2, Math.min(W, H) * 0.1,
                                     W / 2, H / 2, Math.max(W, H) * 0.75);
  const board = (CFG.theme && CFG.theme.board) || "#0b3d3a";
  g.addColorStop(0, shade(board, 14));
  g.addColorStop(1, shade(board, -22));
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, W, H);
}

function drawLines() {
  ctx.lineJoin = "round";
  ctx.lineCap = "round";
  for (const ln of NET.lines) {
    const pts = ln.coords;
    if (!pts || pts.length < 2) continue;
    // A line is "active" if its route currently has a vehicle. Inactive lines (e.g. a
    // night-only route in the daytime) stay as a dim trace; active ones light up.
    const active = ln.rk && ln.rk.some(k => ACTIVE_KEYS.has(k));
    ctx.beginPath();
    let started = false;
    for (let i = 0; i < pts.length; i++) {
      const [x, y] = project(pts[i][0], pts[i][1]);
      if (x < -40 || x > W + 40 || y < -40 || y > H + 40) { started = false; continue; }
      if (!started) { ctx.moveTo(x, y); started = true; }
      else ctx.lineTo(x, y);
    }
    ctx.strokeStyle = hexAlpha(ln.color, active ? 0.9 : 0.5);
    ctx.lineWidth = active ? 2.1 : 1.4;
    ctx.stroke();
  }
}

function drawStops() {
  const color = (CFG.theme && CFG.theme.stop) || "#1f6f68";
  ctx.fillStyle = color;
  for (const s of NET.stops) {
    const [x, y] = project(s.lat, s.lon);
    if (x < -6 || x > W + 6 || y < -6 || y > H + 6) continue;
    ctx.beginPath();
    ctx.arc(x, y, 1.9, 0, 6.283);
    ctx.fill();
  }
}

// Transport type -> visual style. Heavy rail biggest, then ferry/LRT, buses smallest;
// each type also gets a distinct glyph so they're separable beyond size alone.
function vehStyle(mode) {
  switch ((mode || "").toLowerCase()) {
    case "subway": case "metro": case "rail": case "heavyrail":
      return { kind: "rail", r: 5.0, glyph: "disc" };
    case "ferry": case "water":
      return { kind: "ferry", r: 5.2, glyph: "diamond" };
    case "tram": case "lightrail": case "light_rail": case "streetcar":
    case "cablecar": case "funicular":
      return { kind: "lrt", r: 4.2, glyph: "ring" };
    default:
      return { kind: "bus", r: 3.0, glyph: "disc" };
  }
}

function drawVehicles() {
  const glow = !CFG.theme || CFG.theme.glow !== false;
  for (const v of VEH.values()) {
    const a = v.alpha == null ? 1 : v.alpha;
    if (a < 0.02) continue;                       // invisible (fading / outside range)
    const [x, y] = project(v.dlat, v.dlon);
    if (x < -20 || x > W + 20 || y < -20 || y > H + 20) continue;
    const st = vehStyle(v.mode), r = st.r;
    ctx.globalAlpha = a;
    if (glow) { ctx.shadowColor = v.color; ctx.shadowBlur = r >= 4.2 ? 14 : 8; }
    ctx.fillStyle = v.color;
    if (st.glyph === "diamond") {                 // ferry
      ctx.beginPath();
      ctx.moveTo(x, y - r); ctx.lineTo(x + r, y); ctx.lineTo(x, y + r); ctx.lineTo(x - r, y);
      ctx.closePath(); ctx.fill();
      ctx.shadowBlur = 0;
    } else if (st.glyph === "ring") {             // light rail / tram: thick colored ring
      ctx.beginPath(); ctx.arc(x, y, r, 0, 6.283); ctx.fill();
      ctx.shadowBlur = 0;
      ctx.beginPath(); ctx.arc(x, y, r * 0.5, 0, 6.283);
      ctx.fillStyle = (CFG.theme && CFG.theme.board) || "#0b3d3a"; ctx.fill();
    } else {                                       // rail / bus: filled disc
      ctx.beginPath(); ctx.arc(x, y, r, 0, 6.283); ctx.fill();
      ctx.shadowBlur = 0;
    }
    if (st.glyph !== "ring") {                     // bright core for discs/diamonds
      ctx.beginPath(); ctx.arc(x, y, r * 0.4, 0, 6.283);
      ctx.fillStyle = "rgba(255,255,255,0.92)"; ctx.fill();
    }
    ctx.globalAlpha = 1;
  }
}

let needDraw = true;
const MAX_PREDICT = 360;   // never extrapolate a stale fix more than this many seconds
function nowSec() { return performance.now() / 1000; }

// Wall-clock aligned to the server/feed (corrects client clock skew), for schedule tracks.
let CLOCK_OFFSET = 0;
function nowEpoch() { return Date.now() / 1000 + CLOCK_OFFSET; }

// Map a vehicle's schedule track (epoch,lat,lon stops) onto distances along its path.
function buildSched(v) {
  v.sched = null;
  if (!v.track || v.track.length < 2 || v.pathIdx < 0 || !PATHS[v.pathIdx]) return;
  const [mLa, mLo] = mLatLon(v.track[0][1]);
  const pts = [];
  for (const wp of v.track) {
    const s = snapOne(v.pathIdx, wp[1], wp[2], mLa, mLo);
    if (s) pts.push({ te: wp[0], dist: s.s });
  }
  pts.sort((a, b) => a.te - b.te);
  const out = [];
  for (const e of pts) if (!out.length || e.te > out[out.length - 1].te + 0.5) out.push(e);
  if (out.length >= 2) v.sched = out;
}

// ---- along-track alpha-beta filter with integral bias cancellation ----
// State per vehicle (metres along its route): fs = position, fv = velocity, fb = velocity
// bias. Between API syncs we predict fs += (fv - fb)*dt. At each sync we measure the true
// along-track position (fixDist), correct fs/fv (alpha/beta), and let an integral loop learn
// the persistent bias fb so the systematic over-speed is cancelled instead of accumulating.
const AB_ALPHA = 0.5;     // position correction gain
const AB_BETA = 0.5;      // velocity correction gain (blends toward measured velocity)
const AB_KI = 0.1;        // integral (bias) gain - gentle; velocity blend does the heavy lifting
const AB_VMAX = 60;       // m/s clamp (~216 km/h)
const AB_BIAS_DECAY = 0.88;

function filterSync(v) {
  if (v.pathIdx < 0 || !PATHS[v.pathIdx]) return;
  const sMeas = v.fixDist;
  if (v.fs == null || v.fPath !== v.pathIdx) {     // (re)initialize on first fix / path change
    v.fs = sMeas;
    v.fv = (v.dir || 1) * (v.speed || 0);          // seed from feed-forward; bias loop de-biases
    v.fb = 0; v.fPath = v.pathIdx;
    v.mT = v.t; v.mS = sMeas; v.fT = nowSec();
    return;
  }
  const dtSync = Math.max(1, v.t - v.mT);          // seconds between real measurements
  const age = Math.max(0, nowEpoch() - v.t);       // fix may be a little old
  const sMeasNow = sMeas + v.fv * age;             // roll measurement forward to "now"
  const r = sMeasNow - v.fs;                        // residual: <0 means we over-shot
  v.fs += AB_ALPHA * r;                             // alpha: correct position
  // beta: velocity is directly observable from the measured displacement, so blend fv
  // toward it - this removes the structural over-speed within a couple of syncs.
  const vMeas = (sMeas - v.mS) / dtSync;
  v.fv += AB_BETA * (vMeas - v.fv);
  // integral feedback: accumulate the position residual that remains after the alpha step
  // and turn it into a velocity bias, so any leftover systematic drift is cancelled.
  v.fb = v.fb * AB_BIAS_DECAY + AB_KI * ((v.fs - sMeasNow) / dtSync);
  v.fb = Math.max(-AB_VMAX, Math.min(AB_VMAX, v.fb));
  v.fv = Math.max(-AB_VMAX, Math.min(AB_VMAX, v.fv));
  v.mT = v.t; v.mS = sMeas;
}

// ---- schedule-paced motion with learned pace (integral) correction ----
// The vehicle follows its schedule track's SHAPE (dwell, stop spacing) but its overall pace
// is scaled by `pace` = actual displacement / scheduled displacement. Real rush-hour data
// shows bus ETAs run ~15% optimistic (pace ~0.85) and BART ETAs slip too (~0.9); both are
// learned per-vehicle and per-fleet (buses vs rail kept separate) and cancel the over-run.
const SCHED_ALPHA = 0.5;      // position correction toward a real fix
const SCHED_PACE_BETA = 0.3;  // per-vehicle pace learning rate
let GLOBAL_PACE = 1.0;        // fleet-wide bus pace (seeds new buses de-biased)
let GLOBAL_PACE_RAIL = 1.0;   // separate rail pace (BART schedules slip differently than buses)

function schedDistAt(sched, tt) {
  if (tt <= sched[0].te) return sched[0].dist;
  const last = sched[sched.length - 1];
  if (tt >= last.te) return last.dist;
  for (let i = 0; i + 1 < sched.length; i++) {
    if (tt <= sched[i + 1].te) {
      const f = (tt - sched[i].te) / ((sched[i + 1].te - sched[i].te) || 1);
      return sched[i].dist + (sched[i + 1].dist - sched[i].dist) * f;
    }
  }
  return last.dist;
}

function schedSync(v) {
  if (v.pathIdx < 0 || !PATHS[v.pathIdx] || !v.sched) return;
  const sMeas = v.fixDist;
  if (v.ps == null || v.pPath !== v.pathIdx) {          // (re)init on first fix / path change
    v.ps = sMeas;
    v.pace = v.synth ? GLOBAL_PACE_RAIL : GLOBAL_PACE;   // seed from the matching fleet pace
    v.pPath = v.pathIdx; v.pSchedPrev = null;
    v.pSyncT = v.t; v.pSyncS = sMeas; v.prevSched = v.sched;
    return;
  }
  v.ps += SCHED_ALPHA * (sMeas - v.ps);                 // correct position toward the fix
  // Learn pace from displacement vs schedule. The current track starts at the new fix, so it
  // says nothing about the interval just finished - we must use the PREVIOUS interval's
  // schedule (v.prevSched) to know what motion was expected, then compare to what happened.
  const dtSync = v.t - v.pSyncT;
  const psched = v.prevSched || v.sched;
  if (dtSync > 5) {
    const dSched = schedDistAt(psched, v.t) - schedDistAt(psched, v.pSyncT);
    const dAct = sMeas - v.pSyncS;
    if (Math.abs(dSched) > 30) {                         // only when the schedule expected motion
      const paceObs = dAct / dSched;
      if (paceObs > 0.05 && paceObs < 3) {
        v.pace += SCHED_PACE_BETA * (paceObs - v.pace);
        v.pace = Math.max(0.2, Math.min(2, v.pace));
        if (v.synth) {
          GLOBAL_PACE_RAIL += 0.05 * (paceObs - GLOBAL_PACE_RAIL);
          GLOBAL_PACE_RAIL = Math.max(0.4, Math.min(1.5, GLOBAL_PACE_RAIL));
        } else {
          GLOBAL_PACE += 0.05 * (paceObs - GLOBAL_PACE);
          GLOBAL_PACE = Math.max(0.4, Math.min(1.5, GLOBAL_PACE));
        }
      }
    }
  }
  v.pSyncT = v.t; v.pSyncS = sMeas; v.prevSched = v.sched;
  // Rebaseline the schedule cursor to the (possibly rebuilt) track at the corrected position,
  // so the next frame's dS is a small schedule step - NOT the whole drift gap (which schedSync
  // already applied via the alpha correction). Without this the dot darts on every refresh.
  v.pSchedPrev = schedDistAt(v.sched, nowEpoch());
}

function frame() {
  let moved = false;
  const t = nowSec();
  for (const [id, v] of VEH) {
    const elapsed = Math.min(MAX_PREDICT, v.ageAtFetch + (t - v.receipt));
    let predLat, predLon;
    if (v.sched && v.pathIdx >= 0 && PATHS[v.pathIdx] && v.ps != null) {
      // SCHEDULE-PACED: follow the timetable's shape (dwell, stop spacing) at a learned pace
      // so it neither over-runs (buses, pace<1) nor sits still (BART, pace=1 keeps it moving).
      const P = PATHS[v.pathIdx], now = nowEpoch();
      const sNow = schedDistAt(v.sched, now);
      let dS = (v.pSchedPrev == null) ? 0 : (sNow - v.pSchedPrev);
      v.pSchedPrev = sNow;
      if (dS > 150) dS = 150; else if (dS < -150) dS = -150;   // safety: never teleport in one frame
      v.ps += v.pace * dS;
      if (v.ps < 0) v.ps = 0; else if (v.ps > P.len) v.ps = P.len;
      const p = pointAtDistance(P, v.ps);
      predLat = p[0]; predLon = p[1];
    } else if (v.pathIdx >= 0 && PATHS[v.pathIdx] && v.fs != null) {
      // no schedule track: alpha-beta + integral constant-velocity along the line
      const P = PATHS[v.pathIdx];
      const dt = Math.min(2, t - (v.fT || t)); v.fT = t;
      let veff = v.fv - v.fb;
      if (veff > AB_VMAX) veff = AB_VMAX; else if (veff < -AB_VMAX) veff = -AB_VMAX;
      v.fs += veff * dt;
      if (v.fs < 0) v.fs = 0; else if (v.fs > P.len) v.fs = P.len;
      const p = pointAtDistance(P, v.fs);
      predLat = p[0]; predLon = p[1];
    } else {
      // no line geometry: straight-line dead reckoning
      predLat = v.fixLat + v.vlat * elapsed;
      predLon = v.fixLon + v.vlon * elapsed;
    }
    const dx = predLat - v.dlat, dy = predLon - v.dlon;
    if (Math.abs(dx) > 1e-7 || Math.abs(dy) > 1e-7) {
      v.dlat += dx * 0.2; v.dlon += dy * 0.2; moved = true;
    }
    // --- opacity / lifecycle: fade in on enter, fade out on leave / edge / stale ---
    // A vehicle whose schedule track still extends into the future keeps moving
    // accurately (from TripUpdates), so it isn't "stale" even if its GPS fix is old.
    const schedActive = v.sched && v.sched.length && nowEpoch() < v.sched[v.sched.length - 1].te + 30;
    let target = 1;
    if (v.leaving) target = 0;                                  // gone from feed
    else if (!schedActive && elapsed >= MAX_PREDICT - 1) target = 0;   // stale & no schedule
    else target *= edgeFade(v.dlat, v.dlon);                   // fade across the range boundary
    const da = target - (v.alpha || 0);
    if (Math.abs(da) > 0.003) { v.alpha = (v.alpha || 0) + da * 0.12; moved = true; }
    else v.alpha = target;
    if (v.leaving && v.alpha < 0.02) VEH.delete(id);            // fully faded -> drop
  }
  if (moved || needDraw) {
    ctx.clearRect(0, 0, W, H);
    drawBoard();
    drawLines();
    drawStops();
    drawVehicles();
    needDraw = false;
  }
  requestAnimationFrame(frame);
}

// Opacity by SCREEN position, not geographic range. The viewport is rectangular (usually
// portrait) while range is circular, so a range-based fade would blink vehicles out in the
// MIDDLE of a tall screen where the range circle crosses. Fading within a pixel band of the
// actual window edges keeps the whole viewport populated and only fades true off-screen exits.
function edgeFade(lat, lon) {
  const [x, y] = project(lat, lon);
  const band = 26;                       // px fade band at the window edge
  const f = Math.min(x, W - x, y, H - y) / band;
  return Math.max(0, Math.min(1, f));
}

// ---- color helpers ----
function hexAlpha(hex, a) {
  const h = (hex || "#46c7c7").replace("#", "");
  const r = parseInt(h.substr(0, 2), 16), g = parseInt(h.substr(2, 2), 16), b = parseInt(h.substr(4, 2), 16);
  return `rgba(${r},${g},${b},${a})`;
}
function shade(hex, amt) {
  const h = (hex || "#0b3d3a").replace("#", "");
  let r = parseInt(h.substr(0, 2), 16) + amt;
  let g = parseInt(h.substr(2, 2), 16) + amt;
  let b = parseInt(h.substr(4, 2), 16) + amt;
  r = Math.max(0, Math.min(255, r)); g = Math.max(0, Math.min(255, g)); b = Math.max(0, Math.min(255, b));
  return `rgb(${r},${g},${b})`;
}

// ---- data ----
async function fetchVehicles() {
  try {
    const r = await fetch("/api/vehicles");
    const d = await r.json();
    // Align our clock to the server's CURRENT time (fresh each request) so schedule-track
    // times line up. NB: must use server_now, not the stale poll-time `updated` - using
    // `updated` made nowEpoch jump backwards every poll, freezing/resetting the prediction.
    if (d.server_now) CLOCK_OFFSET = d.server_now - Date.now() / 1000;
    const seen = new Set();
    const t = nowSec();
    ACTIVE_KEYS = new Set();          // route keys that currently have a vehicle (for line lighting)
    for (const v of d.vehicles) {
      seen.add(v.id);
      for (const k of (v.rk || [])) ACTIVE_KEYS.add(k);
      const age = v.age || 0;
      const vlat = v.vlat || 0, vlon = v.vlon || 0;
      let cur = VEH.get(v.id);
      if (cur) {
        const newFix = cur.serverT !== v.t;     // a genuinely new measurement (not a cache repeat)
        cur.serverT = v.t;
        cur.fixLat = v.lat; cur.fixLon = v.lon; cur.vlat = vlat; cur.vlon = vlon;
        cur.ageAtFetch = age; cur.receipt = t; cur.track = v.track || null; cur.synth = !!v.synth;
        cur.color = v.color; cur.mode = v.mode; cur.route = v.route; cur.rk = v.rk || null;
        cur.leaving = false;                    // re-seen: cancel any pending fade-out
        railVehicle(cur);                       // re-lock onto the line geometry
        buildSched(cur);                        // schedule track drives motion + liveness
        // synth (BART) has no true GPS: its measured position IS the schedule position on the
        // shape, not the straight-line raw estimate. Use the on-shape value as the measurement.
        if (cur.synth && cur.sched && cur.pathIdx >= 0 && PATHS[cur.pathIdx])
          cur.fixDist = schedDistAt(cur.sched, cur.serverT);
        if (newFix) { if (cur.sched) schedSync(cur); else filterSync(cur); }
      } else {
        cur = { fixLat: v.lat, fixLon: v.lon, vlat, vlon, ageAtFetch: age, receipt: t,
                serverT: v.t, track: v.track || null, synth: !!v.synth, rk: v.rk || null,
                pathIdx: -1, dir: 1, speed: 0, alpha: 0, leaving: false,
                color: v.color, mode: v.mode, route: v.route };
        railVehicle(cur);
        buildSched(cur);
        if (cur.synth && cur.sched && cur.pathIdx >= 0 && PATHS[cur.pathIdx])
          cur.fixDist = schedDistAt(cur.sched, cur.serverT);
        if (cur.sched) schedSync(cur); else filterSync(cur);
        let s0 = null;
        if (cur.sched && cur.pathIdx >= 0) s0 = cur.ps;
        else if (cur.fs != null && cur.pathIdx >= 0) s0 = cur.fs;
        if (s0 != null && cur.pathIdx >= 0 && PATHS[cur.pathIdx]) {
          const p = pointAtDistance(PATHS[cur.pathIdx], s0);
          cur.dlat = p[0]; cur.dlon = p[1];
        } else { cur.dlat = v.lat; cur.dlon = v.lon; }
        VEH.set(v.id, cur);
      }
    }
    // vehicles gone from the feed: fade out, then drop (handled in frame())
    for (const [id, v] of VEH) if (!seen.has(id)) v.leaving = true;
    setStatus(d.status, d.message, seen.size);
    updateLegend();
    needDraw = true;
  } catch (e) { setStatus("error", "Cannot reach local server", 0); }
}

// Legend: one entry per transport type currently on the map, drawn with its own glyph.
const LEGEND_LABELS = { rail: "Metro / rail", lrt: "Light rail / tram", ferry: "Ferry", bus: "Bus" };
let legendSig = "";
function glyphSVG(kind, color) {
  const board = (CFG && CFG.theme && CFG.theme.board) || "#0b3d3a";
  if (kind === "ferry")
    return `<svg width="14" height="14"><polygon points="7,1 13,7 7,13 1,7" fill="${color}"/></svg>`;
  if (kind === "lrt")
    return `<svg width="14" height="14"><circle cx="7" cy="7" r="6" fill="${color}"/>` +
           `<circle cx="7" cy="7" r="3" fill="${board}"/></svg>`;
  const r = kind === "rail" ? 6 : 4;
  return `<svg width="14" height="14"><circle cx="7" cy="7" r="${r}" fill="${color}"/>` +
         `<circle cx="7" cy="7" r="${r * 0.4}" fill="#fff"/></svg>`;
}
function updateLegend() {
  const kinds = new Set();
  for (const v of VEH.values()) kinds.add(vehStyle(v.mode).kind);
  const order = ["rail", "lrt", "ferry", "bus"].filter(k => kinds.has(k));
  const sig = order.join(",");
  if (sig === legendSig) return;
  legendSig = sig;
  const el = document.getElementById("legend");
  el.innerHTML = order.map(k =>
    `<div class="row">${glyphSVG(k, k === "bus" ? "#9fb3ad" : "#cfe9e4")}<span>${LEGEND_LABELS[k]}</span></div>`
  ).join("");
}

async function fetchNetwork() {
  try {
    const r = await fetch("/api/network");
    const d = await r.json();
    NET = d;
    buildPaths();                 // rebuild route geometry for path-following
    for (const v of VEH.values()) { v.pathIdx = -1; railVehicle(v); buildSched(v); }
    needDraw = true;
    // network builds in the background; retry a few times until populated
    if ((!d.lines || !d.lines.length) && (!d.stops || !d.stops.length) && netRetries < 12) {
      netRetries++;
      setTimeout(fetchNetwork, 3000);
    }
  } catch (e) { /* ignore */ }
}

function setStatus(status, message, count) {
  const dot = document.getElementById("statusDot");
  dot.className = "dot " + status;
  document.getElementById("count").textContent = count + " ▸";
  document.getElementById("msg").textContent = message || "";
}

// ---- settings ----
function buildSettings() {
  const sel = document.getElementById("citySel");
  sel.innerHTML = "";
  for (const [id, c] of Object.entries(CFG.cities)) {
    const o = document.createElement("option");
    o.value = id; o.textContent = c.name + (c.has_key ? "" : "  (no key)");
    if (id === CFG.active_city) o.selected = true;
    sel.appendChild(o);
  }
  document.getElementById("locLabel").value = CFG.location.label || "";
  document.getElementById("locLat").value = CFG.location.lat;
  document.getElementById("locLon").value = CFG.location.lon;
  const rg = document.getElementById("rangeInput");
  rg.value = CFG.range_km; document.getElementById("rangeVal").textContent = CFG.range_km;
  rg.oninput = () => document.getElementById("rangeVal").textContent = rg.value;
  const rf = document.getElementById("refreshInput");
  rf.value = CFG.refresh_seconds; document.getElementById("refreshVal").textContent = CFG.refresh_seconds;
  rf.oninput = () => document.getElementById("refreshVal").textContent = rf.value;

  const kf = document.getElementById("keyFields");
  kf.innerHTML = "";
  for (const [id, c] of Object.entries(CFG.cities)) {
    const lab = document.createElement("label");
    lab.innerHTML = `${c.name} API key <small>(${c.has_key ? "set" : "empty"})</small>`;
    const inp = document.createElement("input");
    inp.type = "text"; inp.placeholder = c.has_key ? "•••• (leave blank to keep)" : "paste key";
    inp.dataset.city = id;
    lab.appendChild(inp); kf.appendChild(lab);
  }
}

async function saveSettings() {
  const keys = {};
  document.querySelectorAll("#keyFields input").forEach(i => {
    if (i.value.trim()) keys[i.dataset.city] = i.value.trim();
  });
  const payload = {
    active_city: document.getElementById("citySel").value,
    range_km: parseInt(document.getElementById("rangeInput").value, 10),
    refresh_seconds: parseInt(document.getElementById("refreshInput").value, 10),
    location: {
      label: document.getElementById("locLabel").value,
      lat: parseFloat(document.getElementById("locLat").value),
      lon: parseFloat(document.getElementById("locLon").value),
    },
    api_keys: keys,
  };
  await fetch("/api/config", { method: "POST", headers: { "Content-Type": "application/json" },
                               body: JSON.stringify(payload) });
  VEH.clear(); NET = { stops: [], lines: [] }; netRetries = 0;
  document.getElementById("settings").classList.add("hidden");
  await init(false);
}

// ---- init ----
async function init(first) {
  const r = await fetch("/api/config");
  CFG = await r.json();
  document.getElementById("cityName").textContent = CFG.cities[CFG.active_city].name;
  document.documentElement.style.setProperty("--board", (CFG.theme && CFG.theme.board) || "#0b3d3a");
  resize();
  buildSettings();
  await fetchNetwork();
  await fetchVehicles();
  needDraw = true;
}

document.getElementById("gear").onclick = () => {
  buildSettings();
  document.getElementById("settings").classList.toggle("hidden");
};
document.getElementById("closeBtn").onclick = () =>
  document.getElementById("settings").classList.add("hidden");
document.getElementById("saveBtn").onclick = saveSettings;

// Poll the LOCAL proxy cache every few seconds (free, no upstream cost).
// The proxy decides how often to actually hit the transit API based on its
// rate budget, so this just keeps the widget in sync with the cache.
setInterval(() => { if (CFG) fetchVehicles(); }, 5000);

init(true).then(() => requestAnimationFrame(frame));
