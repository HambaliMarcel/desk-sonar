"""Desk sonar background service: always-on engine + persistent log + live dashboard.

Runs one process with:
  * an audio engine (21.5 kHz carrier, Doppler detector, self-healing streams),
  * a SQLite store (per-second samples, motion events, health log; kept forever, see retention.py),
  * an HTTP server on 127.0.0.1:8740 (dashboard, JSON APIs, Server-Sent Events).

Start in the background with:  pythonw service.py
"""
import base64
import gzip
import hashlib
import json
import logging
import logging.handlers
import math
import os
import queue
import re
import threading
import time
from collections import Counter, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import numpy as np
import psutil

import analysis
import bridge
import costpage
import diagnose
import echo
import gateway
import homeintel
import patterns
import pcmon
import pulse
import retention
import sewa
import transcribe
from engine import CARRIER, HOP, NFFT, SIG_COLS, SR, VIEW_HZ, Engine
from store import DATA, DB_PATH, Store, log

HERE = Path(__file__).parent
HOST, PORT = "127.0.0.1", 8740

SESSION_GAP_S = 90            # events closer than this belong to one "presence session"
DATA.mkdir(exist_ok=True)
log.setLevel(logging.INFO)
_h = logging.handlers.RotatingFileHandler(DATA / "service.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8")
_h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(_h)




# ---------------------------------------------------------------- API
def api_summary(store, engine):
    now = time.time()
    day0 = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    # artifacts (audio dropouts under CPU load) stay in the table for audit but never count as activity
    all_ev = store.q("SELECT start,end,peak_db,max_speed,approach_s,recede_s,sim,id,gesture,sig IS NOT NULL,range_m,kind,kind_why FROM events "
                     "WHERE start>? AND artifact IS NULL ORDER BY start", (now - 7 * 86400,))
    artifacts = store.q("SELECT COUNT(*) FROM events WHERE start>? AND artifact IS NOT NULL", (now - 7 * 86400,))[0][0]
    listing = all_ev[-40:][::-1]
    ev = [e[:6] for e in all_ev if not e[6]]            # simulated checks never count as real activity
    gestures = [{"id": e[7], "t": e[1], "gesture": e[8], "sim": bool(e[6])} for e in all_ev if e[8]][-12:][::-1]
    today = [e for e in ev if e[0] >= day0]
    sessions = []
    for s, e, *_ in ev:
        if sessions and s - sessions[-1][1] <= SESSION_GAP_S:
            sessions[-1][1] = max(sessions[-1][1], e)
        else:
            sessions.append([s, e])
    heat = [[0] * 24 for _ in range(7)]
    for s, e, *_ in ev:
        lt = time.localtime(s)
        heat[lt.tm_wday][lt.tm_hour] += max(e - s, 0.5)
    by_hour = [sum(heat[d][h] for d in range(7)) for h in range(24)]
    last = ev[-1][1] if ev else None
    coverage = store.q("SELECT COUNT(*), MIN(ts) FROM samples WHERE ts>?", (now - 86400,))[0]
    total_secs = store.logged_seconds()
    db_mb = DB_PATH.stat().st_size / 1e6 if DB_PATH.exists() else 0
    quiet_gap = 0
    if ev:
        gaps = [ev[i + 1][0] - ev[i][1] for i in range(len(ev) - 1)] + [now - ev[-1][1]]
        quiet_gap = max(gaps)
    health = store.q("SELECT ts,level,msg FROM health ORDER BY ts DESC LIMIT 8")
    return {
        "now": now, "uptime_s": now - engine.started,
        "state": engine.status.get("state"), "health": engine.health_now(),
        "events_today": len(today), "active_s_today": sum(e - s for s, e, *_ in today),
        "sessions_7d": len(sessions), "sessions_today": sum(1 for s, _ in sessions if s >= day0),
        "last_motion": last, "longest_quiet_s": quiet_gap,
        "busiest_hour": int(np.argmax(by_hour)) if any(by_hour) else None,
        "heat": heat, "by_hour": by_hour,
        "coverage_24h": coverage[0] / 86400, "logged_since": store.q("SELECT COALESCE((SELECT MIN(ts) FROM samples_min), (SELECT MIN(ts) FROM samples))")[0][0],
        "samples_total": total_secs, "db_mb": round(db_mb, 2),
        "last_sample": store.q("SELECT MAX(ts) FROM samples")[0][0],
        "last_report": (store.q("SELECT day, created FROM reports ORDER BY created DESC LIMIT 1") or [[None, None]])[0],
        "events": [{"id": i, "start": s, "end": e, "peak": p, "speed": v, "approach": a, "recede": r, "sim": bool(sm),
                    "gesture": g, "has_sig": bool(hs), "range_m": rm, "kind": k, "why": kw}
                   for s, e, p, v, a, r, sm, i, g, hs, rm, k, kw in listing],
        "gestures": gestures, "wave_action": store.setting("wave_action", "off"), "artifacts_7d": artifacts,
        "desk_24h": [[s, e] for s, e in sessions if e >= now - 86400], "day0": day0,
        "at_desk_since": sessions[-1][0] if sessions and now - sessions[-1][1] <= SESSION_GAP_S else None,
        "health_log": [{"ts": t, "level": l, "msg": m} for t, l, m in health],
        "carrier": CARRIER, "carrier_norm_db": engine.carrier_norm,
    }


def api_timeline(store, hours):
    now = int(time.time())
    start = now - hours * 3600
    rows = store.q("SELECT ts/60 AS m, MAX(peak), SUM(motion), COUNT(*), AVG(carrier_db) FROM samples WHERE ts>=? GROUP BY m ORDER BY m", (start,))
    # motion seconds that belong to test echoes or artifacts are not activity
    skip = {}
    # CROSS JOIN and +s.motion keep SQLite on the few events first, then samples by time; left alone it indexes every sample (16 s)
    for (ts,) in store.q("SELECT s.ts FROM events e CROSS JOIN samples s ON s.ts BETWEEN CAST(e.start AS INTEGER) - 1 AND CAST(e.end AS INTEGER) + 1 "
                         "WHERE s.ts>=? AND +s.motion=1 AND (e.sim=1 OR e.artifact IS NOT NULL) AND e.end>=? AND e.start>=? GROUP BY s.ts",
                         (start, start, start - 86400)):      # start is the indexed column; no motion lasts a day
        skip[ts // 60] = skip.get(ts // 60, 0) + 1
    return {"start": start, "minutes": [{"m": m * 60, "peak": p, "motion_s": max(0, (ms or 0) - skip.get(m, 0)), "n": n, "carrier": c}
                                        for m, p, ms, n, c in rows]}


def api_waterfall(store, minutes):
    rows = store.q("SELECT ts, spec FROM samples WHERE ts>=? AND spec IS NOT NULL ORDER BY ts", (int(time.time()) - minutes * 60,))
    return {"rows": [[ts, list(b)] for ts, b in rows]}


_last_manual = 0.0      # rate limit for manual analysis (protects the API budget)


LEAFLET = "https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/"
PAGE_CSP = "; ".join((                       # where a page may load things from; every other address is refused
    "default-src 'none'",
    "script-src " + LEAFLET + "leaflet.min.js %s",      # %s = the hashes of the page's own inline scripts
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com " + LEAFLET + "leaflet.min.css",
    "font-src https://fonts.gstatic.com",
    "img-src 'self' data: blob: https://tile.openstreetmap.org https://tilecache.rainviewer.com " + LEAFLET + "images/",
    "media-src 'self' blob:",
    "connect-src 'self' https://api.rainviewer.com https://nominatim.openstreetmap.org",
    "base-uri 'none'", "form-action 'self'", "frame-ancestors 'none'"))
SECURITY_HEADERS = {                         # on every answer, unless that answer sets its own
    "Strict-Transport-Security": "max-age=31536000",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",     # the OpenStreetMap tiles need to see the site address
    "Permissions-Policy": "geolocation=(self), camera=(), microphone=(), payment=(), usb=()"}


def page_csp(body, files=False):
    """Policy for one page: only the inline scripts that are in the file run, so injected text never does.
    Read from the page each time, so a rebuilt page needs no change here.
    files=True also allows script files of this site, for a page whose content another service sends."""
    text = body.decode("utf-8").replace("\r\n", "\n")       # the browser hashes with plain newlines
    hashes = (base64.b64encode(hashlib.sha256(m.encode()).digest()).decode() for m in re.findall(r"<script>(.*?)</script>", text, re.S))
    return PAGE_CSP % " ".join(["'self'"] * files + ["'sha256-%s'" % h for h in hashes])


PAGES = {"/": "dashboard.html", "/sewa": "sewa.html", "/talk": "bridge.html", "/cost": "cost.html", "/workshop": "workshop.html"}


class Site(ThreadingHTTPServer):
    request_queue_size = 128      # over Tailscale a page asks for all its pictures at once; with the usual 5 some are refused


class Handler(BaseHTTPRequestHandler):
    store = engine = mon = intel = None

    def version_string(self):
        return "BaseHTTP"                    # no Python version for strangers

    def end_headers(self):
        sent = b"".join(getattr(self, "_headers_buffer", [])).lower()
        for name, value in SECURITY_HEADERS.items():
            if b"\n" + name.lower().encode() + b":" not in sent:
                self.send_header(name, value)
        super().end_headers()

    def log_message(self, *a):
        pass

    def _json(self, obj):
        body = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json"); self.send_header("Cache-Control", "no-store")
        # the Sewa page over Tailscale on a phone: 100 KB of chat JSON gzips to ~15 KB
        if len(body) > 2048 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body, 5)
            self.send_header("Content-Encoding", "gzip"); self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        global _last_manual
        u = urlparse(self.path); qs = parse_qs(u.query)
        try:
            if gateway.forward(self):                       # /workshop/... belongs to another service
                return
            if u.path == "/skin.css":                       # the look shared by dashboard, Sewa and Cost
                body = (HERE / "skin.css").read_bytes()
                self.send_response(200); self.send_header("Content-Type", "text/css; charset=utf-8"); self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            elif u.path in PAGES:
                body = (HERE / PAGES[u.path]).read_bytes()
                self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Security-Policy", page_csp(body, files=u.path == "/workshop"))
                self.send_header("Cache-Control", "no-cache")        # a phone otherwise keeps an old page after updates
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            elif u.path == "/api/summary":
                s = api_summary(self.store, self.engine)
                s["presence"] = {k: self.intel.presence.get(k) for k in ("state", "device", "since", "asleep", "seen")}
                self._json(s)
            elif u.path == "/api/timeline":
                self._json(api_timeline(self.store, int(qs.get("hours", ["24"])[0])))
            elif u.path == "/api/waterfall":
                self._json(api_waterfall(self.store, min(int(qs.get("minutes", ["10"])[0]), 120)))
            elif u.path == "/meta":
                self._json({"carrier": CARRIER, "view_hz": VIEW_HZ, "bins": int(self.engine.view.sum()),
                            "bin_hz": SR / NFFT, "hop_s": HOP / SR})
            elif u.path == "/stream":
                self._sse()
            elif u.path == "/api/anomalies":
                # whole history by default; the scope plots `days`, the log pages through everything in range
                d = qs.get("days", ["all"])[0]
                since = 0 if d == "all" else time.time() - float(d) * 86400
                off, lim = int(qs.get("offset", ["0"])[0]), min(int(qs.get("limit", ["50"])[0]), 500)
                allan = analysis.anomalies(self.store, since)[::-1]
                first = self.store.q("SELECT MIN(start) FROM events WHERE sim=0 AND artifact IS NULL")[0][0]
                self._json({"total": len(allan), "offset": off, "anomalies": allan[off:off + lim], "since": since, "first_event": first})
            elif u.path == "/api/events":               # older motion events, page by page (newest first)
                before = float(qs.get("before", [str(time.time())])[0])
                lim = min(int(qs.get("limit", ["40"])[0]), 200)
                rows = self.store.q("SELECT id,start,end,peak_db,max_speed,approach_s,recede_s,sim,gesture,sig IS NOT NULL,range_m,kind,kind_why FROM events "
                                    "WHERE start<? AND artifact IS NULL ORDER BY start DESC LIMIT ?", (before, lim))
                total = self.store.q("SELECT COUNT(*) FROM events WHERE artifact IS NULL")[0][0]
                self._json({"total": total, "events": [{"id": i, "start": s, "end": e, "peak": p, "speed": v, "approach": a, "recede": r,
                            "sim": bool(sm), "gesture": g, "has_sig": bool(hs), "range_m": rm, "kind": k, "why": kw}
                            for i, s, e, p, v, a, r, sm, g, hs, rm, k, kw in rows]})
            elif u.path == "/api/reports":
                rows = self.store.q("SELECT day, created, model, input_tokens, output_tokens, cost_usd, body FROM reports ORDER BY created DESC LIMIT 120")
                cleaned = self.store.q("SELECT MAX(ts) FROM health WHERE msg LIKE 'cleanup:%'")[0][0]
                spent = self.store.q("SELECT COUNT(*), SUM(cost_usd) FROM reports")[0]
                self._json({"has_key": bool(analysis.api_key()), "key_source": analysis.key_source(), "model": analysis.MODEL,
                            "cleanup_ts": cleaned, "count_all": spent[0], "spent_usd_all": spent[1] or 0,
                            "reports": [{"day": d, "created": c, "model": m, "input_tokens": i, "output_tokens": o,
                                         "cost_usd": cu, "body": json.loads(b)} for d, c, m, i, o, cu, b in rows]})
            elif u.path == "/api/analyze":              # manual run for one day (default: yesterday)
                day = qs.get("day", [time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))])[0]
                try:
                    self._json(analysis.analyze_day(self.store, day, force=qs.get("force", ["0"])[0] == "1"))
                except Exception as e:
                    self.store.health("error", f"analysis {day} failed: {e!r}")
                    self._json({"error": repr(e)})
            elif u.path == "/api/pulse":                # the 10-minute live notes
                self._json(self.pulse.feed(min(int(qs.get("limit", ["40"])[0]), 200), float(qs.get("before", ["0"])[0]) or None))
            elif u.path in ("/api/pulse/run", "/api/notes/run"):     # "write one now" buttons, one per minute at most
                wait = 60 - (time.time() - _last_manual)
                if wait > 0:
                    self._json({"skipped": f"just ran one; try again in {int(wait)} s"}); return
                _last_manual = time.time()
                try:
                    if u.path == "/api/pulse/run":
                        now = time.time()
                        r = self.pulse.tick(now - pulse.WINDOW_S, now, force=True)
                    else:
                        scope = qs.get("scope", ["day"])[0]
                        if scope not in ("day", "month", "all"):
                            self.send_error(400); return
                        key = qs.get("key", [None])[0] or (time.strftime("%Y-%m-%d") if scope == "day" else None)
                        r = patterns.write_note(self.store, scope, key)
                    m = r.get("_meta", {})
                    if m:
                        self.store.health("info", f"manual {u.path.split('/')[2]}: {m.get('input_tokens')} in / {m.get('output_tokens')} out, ~Rp{m.get('cost_idr')}")
                    self._json(r)
                except Exception as e:
                    self.store.health("error", f"{u.path} failed: {e!r}")
                    self._json({"error": repr(e)})
            elif u.path == "/api/analyze_now":           # dashboard "Re-analyze now" button
                wait = 120 - (time.time() - _last_manual)
                if wait > 0:
                    self._json({"skipped": f"just ran one; try again in {int(wait)} s"})
                    return
                _last_manual = time.time()
                hours = max(1, min(int(qs.get("hours", ["24"])[0]), 24))
                try:
                    r = analysis.analyze_recent(self.store, hours)
                    if "_meta" in r:
                        m = r["_meta"]
                        self.store.health("info", f"manual analysis: {m['input_tokens']} in / {m['output_tokens']} out, ~Rp{m['cost_idr']}")
                    self._json(r)
                except Exception as e:
                    self.store.health("error", f"manual analysis failed: {e!r}")
                    self._json({"error": repr(e)})
            elif u.path == "/api/audio":
                mins = min(int(qs.get("minutes", ["60"])[0]), 1440)
                rows = self.store.q("SELECT ts/60, AVG(low), AVG(mid), AVG(high), MAX(mid_peak) FROM audio WHERE ts>=? GROUP BY ts/60 ORDER BY ts/60",
                                    (int(time.time()) - mins * 60,))
                self._json({"minutes": [{"m": m * 60, "low": l, "mid": mi, "high": h, "mid_peak": p} for m, l, mi, h, p in rows]})
            elif u.path == "/api/intel":                # presence, map layers and alert settings
                hi = self.intel
                quakes = self.store.q("SELECT ts, mag, depth_km, lat, lon, place, felt, km_home FROM quakes WHERE ts>? ORDER BY ts DESC LIMIT 60",
                                      (time.time() - 30 * 86400,))
                self._json({
                    "presence": hi.presence,
                    "presence_log": [{"ts": t, "device": d, "state": s} for t, d, s in
                                     self.store.q("SELECT ts, device, state FROM presence ORDER BY ts DESC LIMIT 30")],
                    "quakes": [dict(zip(("ts", "mag", "depth_km", "lat", "lon", "place", "felt", "km_home"), q)) for q in quakes],
                    "airq": hi.airq, "path": hi.path, "ntfy_topic": self.store.setting("ntfy_topic"),
                    "rules": [{"key": k, "desc": d, "on": self.store.setting("alert_" + k, dv) == "on"} for k, (dv, d) in homeintel.ALERT_RULES.items()],
                    "alerts": [dict(zip(("ts", "rule", "title", "body", "sent", "err"), a)) for a in
                               self.store.q("SELECT ts, rule, title, body, sent, err FROM alerts ORDER BY ts DESC LIMIT 30")],
                })
            elif u.path == "/api/pc/now":
                self._json(pcmon.pc_now(self.store, self.mon))
            elif u.path == "/api/pc/power":
                self._json(pcmon.power_summary(self.store, self.mon))
            elif u.path == "/api/pc/sensors":
                self._json({"sensors": self.mon.sensors})
            elif u.path == "/api/pc/timeline":
                hours = max(1, min(int(qs.get("hours", ["24"])[0]), 192))
                cols = [c for c in qs.get("cols", ["cpu_temp,gpu_temp,cpu_load,gpu_load,wall_w"])[0].split(",") if c in pcmon.COLS]
                self._json(pcmon.timeline(self.store, "pc", cols, hours, 60 if hours <= 24 else 600))
            elif u.path == "/api/pc/procs":             # heaviest programs over a window, from the per-minute top 5
                hours = max(1, min(int(qs.get("hours", ["24"])[0]), 192))
                rows = self.store.q("SELECT name, AVG(cpu), MAX(cpu), AVG(mb), COUNT(*) FROM procs WHERE ts>=? GROUP BY name "
                                    "ORDER BY SUM(cpu) DESC LIMIT 10", (int(time.time()) - hours * 3600,))
                self._json({"hours": hours, "rows": [{"name": n, "avg_cpu": a, "max_cpu": m, "avg_mb": mb, "minutes": k} for n, a, m, mb, k in rows]})
            elif u.path == "/api/net/summary":
                self._json(pcmon.net_summary(self.store, self.mon))
            elif u.path == "/api/net/timeline":
                hours = max(1, min(int(qs.get("hours", ["24"])[0]), 192))
                b = 60 if hours <= 24 else 600
                rows = self.store.q(f"SELECT CAST(ts/{b} AS INTEGER)*{b} AS k, target, AVG(rtt), MAX(rtt), "
                                    "SUM(rtt IS NULL)*1.0/COUNT(*) FROM ping WHERE ts>=? GROUP BY k, target ORDER BY k",
                                    (time.time() - hours * 3600,))
                sp = self.store.q("SELECT ts, down, up FROM speed WHERE ts>=? AND err IS NULL ORDER BY ts", (time.time() - hours * 3600,))
                self._json({"t0": time.time() - hours * 3600, "bucket": b, "ping": rows, "speed": sp})
            elif u.path == "/api/sig":                  # Doppler fingerprint of one event
                r = self.store.q("SELECT sig, start, end, gesture FROM events WHERE id=?", (int(qs.get("id", ["0"])[0]),))
                if not r or r[0][0] is None:
                    self.send_error(404); return
                b = r[0][0]
                self._json({"cols": SIG_COLS, "bins": len(b) // SIG_COLS, "data": list(b), "start": r[0][1],
                            "end": r[0][2], "gesture": r[0][3], "view_hz": VIEW_HZ})
            elif u.path == "/api/cost":                 # last Claude-cost scan (the Cost page's Run button makes a new one)
                self._json(costpage.last() or costpage.run())
            elif u.path.startswith("/api/bridge/f/"):   # Talk page attachments: the 128-bit id in the URL is the key
                self._bridge_file(u.path.split("/")[4] if u.path.count("/") >= 4 else "")
            elif u.path in ("/api/bridge/poll", "/api/bridge/session", "/api/bridge/live"):     # Talk page: chat with the Cursor agent
                if not self._bridge_ok():
                    self.send_error(403); return
                if u.path == "/api/bridge/live":            # long poll: answers the moment a message/status/transcript changes
                    self._json(bridge.live("chat" if qs.get("view", [""])[0] == "chat" else "session",
                                           qs.get("ver", [""])[0], int(qs.get("wait", ["0"])[0]),
                                           qs.get("steps", ["0"])[0] == "1"))
                elif u.path == "/api/bridge/session":
                    self._json(bridge.mirror())
                else:
                    self._json(bridge.poll(int(qs.get("since", ["0"])[0]), int(qs.get("wait", ["0"])[0]), qs.get("from", [""])[0]))
            elif u.path == "/api/sewa":                 # rental admin (Hermes profile `sewa`): leads, settings, trail
                self._json(sewa.overview())
            elif u.path == "/api/sewa/rev":             # cheap "did anything change?" for the page's polling
                self._json({"rev": sewa.revision()})
            elif u.path == "/api/sewa/lead":
                d = sewa.lead(qs.get("jid", [""])[0])
                if d is None:
                    self.send_error(404); return
                self._json(d)
            elif u.path == "/api/sound":                # what the mic heard: labels, transcript, motion events beside them
                hrs = min(float(qs.get("hours", ["6"])[0]), 168.0)
                since, q = time.time() - hrs * 3600, self.store.q
                ears = self.engine.ears
                groups = {g: round(s or 0) for g, s in q("SELECT grp, SUM(secs) FROM sounds WHERE end>=? GROUP BY grp", (since,))}
                hourly = q("SELECT CAST(ts/3600 AS INT)*3600, grp, SUM(secs) FROM sounds WHERE ts>=? GROUP BY 1, 2 ORDER BY 1", (since,))
                self._json({
                    "status": ears.status if ears else {"state": "off"}, "on": bool(ears and ears.on()),
                    "groups": groups, "hourly": [{"t": t, "grp": g, "s": round(s or 0)} for t, g, s in hourly],
                    "sounds": [{"t": t, "end": e, "label": l, "grp": g, "secs": s, "score": sc} for t, e, l, g, s, sc in
                               q("SELECT ts, end, label, grp, secs, score FROM sounds WHERE end>=? ORDER BY ts DESC LIMIT 300", (since,))],
                    "speech": [{"t": t, "dur": d, "text": x} for t, d, x in
                               q("SELECT ts, dur, text FROM speech WHERE ts>=? ORDER BY ts DESC LIMIT 300", (since,))],
                    "events": [{"start": s, "end": e, "kind": k, "conf": c, "why": w, "range_m": r} for s, e, k, c, w, r in
                               q("SELECT start, end, kind, kind_conf, kind_why, range_m FROM events WHERE sim=0 AND artifact IS NULL "
                                 "AND start>=? ORDER BY start DESC LIMIT 100", (since,))]})
            elif u.path == "/api/echo":                 # room echo profile (distance only, see echo.py)
                snap = self.engine.echo.snapshot()
                old = (self.store.q("SELECT ts, prof FROM echo WHERE ts<=? ORDER BY ts DESC LIMIT 1", (time.time() - 86400,))
                       or self.store.q("SELECT ts, prof FROM echo ORDER BY ts LIMIT 1"))
                if old:                                 # yesterday's (or the first) baseline, to spot what changed
                    v = np.frombuffer(old[0][1], np.uint8) / 255 * -echo.FLOOR_DB + echo.FLOOR_DB
                    snap["then"] = {"ts": old[0][0], "static": [round(float(x), 1) for x in v]}
                self._json(snap)
            elif u.path == "/debug/simulate":           # localhost-only server, so no remote trigger
                secs = min(float(qs.get("seconds", ["5"])[0]), 15)
                self.engine.sim_pattern = qs.get("pattern", ["steady"])[0]
                self.engine.sim_shift = float(qs.get("shift", ["60"])[0])
                self.engine.sim_until = time.time() + secs
                self.store.health("info", f"simulated echo {self.engine.sim_shift:+.0f} Hz for {secs:.0f} s (test)")
                self._json({"ok": True, "seconds": secs, "shift_hz": self.engine.sim_shift})
            else:
                self.send_error(404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _bridge_ok(self):
        # same custom-header trick as Sewa (blocks other websites), plus the secret token from the Talk page.
        # Behind `tailscale serve` every request comes from 127.0.0.1, so lockouts key on X-Forwarded-For.
        ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
        return self.headers.get("X-Uranium") == "1" and bridge.check(self.headers.get("X-Token"), ip)

    def _bridge_file(self, fid):
        info = bridge.file_info(fid)
        if info is None:
            self.send_error(404); return
        path, meta = info
        size = meta["size"]
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")                     # iPhone Safari will not play a video without byte ranges
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", (rng or "").strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1)); end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end or start >= size:
                self.send_response(416); self.send_header("Content-Range", "bytes */%d" % size); self.end_headers(); return
            code = 206
        inline = meta["kind"] != "file"
        self.send_response(code)
        self.send_header("Content-Type", meta["mime"])
        self.send_header("Content-Length", str(end - start + 1)); self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Content-Disposition", ("inline" if inline else "attachment") + "; filename*=UTF-8''" + quote(meta["name"]))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")   # an upload can never run as a page here
        self.send_header("Cache-Control", "private, max-age=86400")
        self.end_headers()
        with path.open("rb") as f:
            f.seek(start); left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                self.wfile.write(chunk); left -= len(chunk)

    def _bridge_upload(self, qs):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n <= 0 or n > bridge.MAX_FILE:
            self.send_error(413 if n > 0 else 400); return
        started = bridge.begin_upload(qs.get("name", ["file"])[0], qs.get("from", ["phone"])[0])
        if started is None:
            self.send_error(400); return
        fid, path = started
        try:
            with path.open("wb") as f:
                left = n
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        raise ConnectionResetError("upload cut short")
                    f.write(chunk); left -= len(chunk)
            meta = bridge.finish_upload(fid, path, qs.get("from", ["phone"])[0])
        except Exception:
            bridge.abort_upload(fid)
            self.send_error(500); return
        self._json(meta)

    def do_PATCH(self):
        if not gateway.forward(self):
            self.send_error(404)
    do_DELETE = do_PATCH

    def do_POST(self):
        if gateway.forward(self):
            return
        u = urlparse(self.path); qs = parse_qs(u.query)
        if u.path == "/api/bridge/upload":
            if not self._bridge_ok():
                self.send_error(403); return
            self._bridge_upload(qs); return
        if u.path == "/api/cost/run":
            if self.headers.get("X-Uranium") != "1":    # same CORS guard as Sewa
                self.send_error(403); return
            self._json(costpage.run(refresh_fx=qs.get("fx", ["0"])[0] == "1", exact=qs.get("exact", ["0"])[0] == "1")); return
        if u.path == "/api/cost/balance":
            if self.headers.get("X-Uranium") != "1":
                self.send_error(403); return
            try:
                usd = float(qs.get("usd", [""])[0])
                if not (0 <= usd < 1e7):
                    raise ValueError
            except ValueError:
                self.send_error(400); return
            self._json(costpage.balance(usd)); return
        if u.path in ("/api/bridge/send", "/api/bridge/say", "/api/bridge/ack", "/api/bridge/status", "/api/bridge/clientlog"):
            if not self._bridge_ok():
                self.send_error(403); return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(n, 20000)) or b"{}")
            except ValueError:
                self.send_error(400); return
            body = body if isinstance(body, dict) else {}
            if u.path == "/api/bridge/clientlog":           # the Talk page reports its own errors (phone browsers have no console)
                bridge.clientlog(body)
                self._json({"ok": True}); return
            if u.path == "/api/bridge/ack":                 # the watcher handed phone message `seq` to the agent
                try:
                    bridge.ack(int(body.get("seq")))
                except (TypeError, ValueError):
                    self.send_error(400); return
                self._json({"ok": True}); return
            if u.path == "/api/bridge/status":              # agent's free-text note for long tasks ("" clears it)
                bridge.set_note(str(body.get("text", "")))
                self._json({"ok": True}); return
            rec = bridge.append("phone" if u.path.endswith("send") else "agent", str(body.get("text", "")),
                                [str(x) for x in body.get("files", []) if isinstance(x, str)] if isinstance(body.get("files"), list) else [])
            if rec is None:
                self.send_error(400); return
            self._json({"ok": True, "seq": rec["seq"]}); return
        if u.path in ("/api/sewa/settings", "/api/sewa/lead", "/api/sewa/send", "/api/sewa/booking"):
            # a custom header forces a CORS preflight this server never answers, so another site open in the
            # browser can't make the bot message people through these endpoints
            if self.headers.get("X-Uranium") != "1":
                self.send_error(403); return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(n, 20000)) or b"{}")
            except ValueError:
                self.send_error(400); return
            fn = {"/api/sewa/settings": sewa.save_settings, "/api/sewa/lead": sewa.update_lead, "/api/sewa/send": sewa.send_owner,
                  "/api/sewa/booking": sewa.booking}[u.path]
            r = fn(body) if isinstance(body, dict) else None
            if r is None:
                self.send_error(400); return
            self._json(r)
        elif u.path == "/api/settings":
            v = qs.get("wave_action", [""])[0]
            if v not in ("off", "media"):
                self.send_error(400); return
            self.store.set_setting("wave_action", v)
            self.store.health("info", f"wave action set to {v}")
            self._json({"wave_action": v})
        elif u.path == "/api/pulse/settings":
            changed = {}
            if qs.get("on", [""])[0] in ("0", "1"):
                self.store.set_setting("pulse", "on" if qs["on"][0] == "1" else "off"); changed["on"] = qs["on"][0] == "1"
            if "cap" in qs:
                try:
                    cap = float(qs["cap"][0])
                except ValueError:
                    self.send_error(400); return
                if not 0 <= cap <= 20000:
                    self.send_error(400); return
                self.store.set_setting("pulse_cap_idr", str(cap)); changed["cap_idr"] = cap
            self.store.health("info", f"pulse settings: {changed}")
            self._json(changed)
        elif u.path == "/api/echo/settings":
            v = qs.get("on", [""])[0]
            if v not in ("0", "1"):
                self.send_error(400); return
            self.engine.echo.set_on(v == "1")
            self.store.health("info", f"echo ranging {'on' if v == '1' else 'off'}")
            self._json({"on": v == "1"})
        elif u.path == "/api/pc/settings":
            changed = {}
            for k in pcmon.DEFAULTS:
                if k in qs:
                    v = qs[k][0]
                    if k != "tariff_label":
                        try:
                            f = float(v)
                        except ValueError:
                            self.send_error(400); return
                        if f < 0 or (k == "psu_eff" and not 0.5 <= f <= 1) or (k == "speedtest_min" and 0 < f < 5):
                            self.send_error(400); return
                    self.store.set_setting(k, v[:60]); changed[k] = v[:60]
            self.store.health("info", f"power/network settings changed: {changed}")
            self._json({"saved": changed})
        elif u.path == "/api/net/speedtest":
            threading.Thread(target=self.mon.run_speedtest, daemon=True).start()
            self._json({"started": True})
        elif u.path == "/api/intel/settings":
            changed = {}
            if "presence_device" in qs:
                self.store.set_setting("presence_device", qs["presence_device"][0][:80]); changed["presence_device"] = qs["presence_device"][0][:80]
            for k in homeintel.ALERT_RULES:
                v = qs.get("alert_" + k, [None])[0]
                if v in ("on", "off"):
                    self.store.set_setting("alert_" + k, v); changed[k] = v
            if changed:
                self.store.health("info", f"alert/presence settings changed: {changed}")
            threading.Thread(target=self.intel.check_presence, daemon=True).start()
            self._json({"saved": changed})
        elif u.path == "/api/intel/test":
            ok = self.intel.notify("test", "Uranium: test alert", "If this reached your phone, alerts work. Sent from the dashboard.", "default", "bell", force=True)
            self._json({"sent": ok})
        elif u.path == "/api/intel/trace":
            threading.Thread(target=self.intel.trace_path, daemon=True).start()
            self._json({"started": True})
        elif u.path == "/api/net/pin":                   # owner pins the PC's real location (or clears the pin)
            try:
                if qs.get("clear", ["0"])[0] == "1":
                    self._json(self.mon.pin(None, None)); return
                lat, lon = float(qs["lat"][0]), float(qs["lon"][0])
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    raise ValueError("coordinates out of range")
                g = self.mon.pin(lat, lon, qs.get("label", [""])[0][:60] or None)
                self.store.health("info", "location pinned by owner" + (f" ({g.get('area')})" if g.get("area") else ""))
                self._json(g)
            except (KeyError, ValueError) as e:
                self.send_error(400, str(e))
        elif u.path == "/api/net/geo":
            try:
                self._json(self.mon.refresh_geo())
            except Exception as e:
                self._json({"error": repr(e)})
        else:
            self.send_error(404)

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream"); self.send_header("Cache-Control", "no-store")
        self.end_headers()
        qq = queue.Queue(maxsize=50)
        self.engine.subs.append(qq)
        try:
            while True:
                try:
                    data = qq.get(timeout=15)
                    self.wfile.write(f"data: {data}\n\n".encode())
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.engine.subs.remove(qq)


def daily_reports(store):
    """Once a day after 06:00, summarise yesterday with Claude (skips quietly without a key)."""
    while True:
        try:
            lt = time.localtime()
            if lt.tm_hour >= 6:
                day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
                if not store.q("SELECT 1 FROM reports WHERE day=?", (day,)):
                    r = analysis.analyze_day(store, day)
                    if "skipped" not in r:
                        m = r.get("_meta", {})
                        store.health("info", f"daily analysis {day}: {m.get('input_tokens')} in / {m.get('output_tokens')} out tokens, ~Rp{m.get('cost_idr')}")
                    elif "no API key" in r["skipped"] and lt.tm_hour == 6 and lt.tm_min < 10:
                        store.health("warn", f"daily analysis {day} skipped: {r['skipped']}")
        except Exception as e:
            store.health("error", f"daily analysis failed: {e!r}")
        time.sleep(600)


def main():
    store = Store(DB_PATH)
    store.health("info", f"service start (pid {__import__('os').getpid()})")
    try:                                    # keep the audio callbacks fed when other jobs max out the CPU
        import psutil
        psutil.Process().nice(psutil.ABOVE_NORMAL_PRIORITY_CLASS)
    except Exception as e:
        store.health("warn", f"could not raise priority: {e!r}")
    engine = Engine(store)
    threading.Thread(target=store.count_logged, daemon=True).start()
    mon = pcmon.PcMon(store)
    mon.start()
    retention.Retention(store, pcmon.COLS, DB_PATH).start()
    engine.echo = echo.Echo(store, engine)
    engine.echo.start()
    engine.ears = transcribe.Ears(store, SR)
    engine.ears.on_chunk = engine.rediagnose
    engine.ears.start()
    intel =homeintel.HomeIntel(store, engine, mon)
    intel.start()
    pl = pulse.Pulse(store, engine, intel)
    pl.start()
    Handler.store, Handler.engine, Handler.mon, Handler.intel, Handler.pulse = store, engine, mon, intel, pl
    bridge.init()
    srv = Site((HOST, PORT), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=patterns.scheduler, args=(store,), daemon=True).start()   # day / month / all-time notes
    log.info("dashboard on http://%s:%d", HOST, PORT)
    engine.run()      # WASAPI streams fail to start from a worker thread here, so audio owns the main thread


if __name__ == "__main__":
    main()
