"""The web side: the pages, the JSON behind them, and the one gate every request passes first.

The server listens on 127.0.0.1 only. A phone reaches it through a tunnel that passes on the name the phone asked for.
A name that OURS below does not cover goes in DESK_SONAR_HOSTS (environment or .env, comma separated).
"""
import base64
import gzip
import hashlib
import http.client
import json
import math
import os
import queue
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import numpy as np

import analysis
import bridge
import costpage
import echo
import gateway
import homeintel
import patterns
import pcmon
import pulse
import sewa
from engine import CARRIER, HOP, NFFT, SIG_COLS, SR, VIEW_HZ

HERE = Path(__file__).parent
# the names this site answers to; nobody but Tailscale can hand out a ts.net name
OURS = re.compile(r"127\.0\.0\.1|localhost|::1|[\w-]+\.[\w-]+\.ts\.net")
MAX_BODY = 20_000             # JSON a page may post; files have their own limits in bridge.py and gateway.py
SESSION_GAP_S = 90            # events closer than this belong to one "presence session"
PAGES = {"/": "dashboard.html", "/sewa": "sewa.html", "/talk": "bridge.html", "/cost": "cost.html", "/workshop": "workshop.html"}
UPLOAD, FILE = "/api/bridge/upload", "/api/bridge/f/"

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


# ---------------------------------------------------------------- the gate
class Refused(Exception):
    """This request gets a status and a reason instead of an answer."""
    def __init__(self, code, why):
        super().__init__(why)
        self.code = code


def more_hosts():
    listed = os.environ.get("DESK_SONAR_HOSTS") or analysis.env_file().get("DESK_SONAR_HOSTS", "")
    return {h.strip().lower() for h in listed.split(",") if h.strip()}


def check_request(method, headers, hosts):
    """Refuse what another website open in the same browser could send here.

    Host: a foreign name pointed at 127.0.0.1 would count as the same site and could read everything.
    X-Uranium: a custom header makes the browser ask this server first, and it never says yes to another site.
    Origin: the browser's own word on which site is asking."""
    host, origin = (headers.get("Host") or "").lower(), headers.get("Origin")
    try:
        name = urlsplit("//" + host).hostname
    except ValueError:                       # not an address at all
        name = None
    if not name or not (OURS.fullmatch(name) or name in hosts):
        raise Refused(403, "this address is not allowed: add its name to DESK_SONAR_HOSTS and restart the service")
    if method != "GET" and headers.get("X-Uranium") != "1":
        raise Refused(403, "the X-Uranium header is missing")
    if method != "GET" and origin is not None and origin.lower().partition("://")[2] != host:
        raise Refused(403, "another website asked for this")


# ---------------------------------------------------------------- longer answers
EVENT_COLS = "id,start,end,peak_db,max_speed,approach_s,recede_s,sim,gesture,sig IS NOT NULL,range_m,kind,kind_why"


def event_json(row):
    e = dict(zip(("id", "start", "end", "peak", "speed", "approach", "recede", "sim", "gesture", "has_sig", "range_m", "kind", "why"), row))
    return dict(e, sim=bool(e["sim"]), has_sig=bool(e["has_sig"]))


def api_summary(store, engine):
    now = time.time()
    day0 = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    # artifacts (audio dropouts under CPU load) stay in the table for audit but never count as activity
    all_ev = [event_json(r) for r in store.q(f"SELECT {EVENT_COLS} FROM events WHERE start>? AND artifact IS NULL ORDER BY start", (now - 7 * 86400,))]
    artifacts = store.q("SELECT COUNT(*) FROM events WHERE start>? AND artifact IS NOT NULL", (now - 7 * 86400,))[0][0]
    ev = [(e["start"], e["end"]) for e in all_ev if not e["sim"]]            # simulated checks never count as real activity
    gestures = [{"id": e["id"], "t": e["end"], "gesture": e["gesture"], "sim": e["sim"]} for e in all_ev if e["gesture"]][-12:][::-1]
    today = [(s, e) for s, e in ev if s >= day0]
    sessions = []
    for s, e in ev:
        if sessions and s - sessions[-1][1] <= SESSION_GAP_S:
            sessions[-1][1] = max(sessions[-1][1], e)
        else:
            sessions.append([s, e])
    heat = [[0] * 24 for _ in range(7)]
    for s, e in ev:
        lt = time.localtime(s)
        heat[lt.tm_wday][lt.tm_hour] += max(e - s, 0.5)
    by_hour = [sum(day[h] for day in heat) for h in range(24)]
    quiet_gap = max([b[0] - a[1] for a, b in zip(ev, ev[1:])] + [now - ev[-1][1]]) if ev else 0
    health = store.q("SELECT ts,level,msg FROM health ORDER BY ts DESC LIMIT 8")
    return {
        "now": now, "uptime_s": now - engine.started,
        "state": engine.status.get("state"), "health": engine.health_now(),
        "events_today": len(today), "active_s_today": sum(e - s for s, e in today),
        "sessions_today": sum(1 for s, _ in sessions if s >= day0),
        "last_motion": ev[-1][1] if ev else None, "longest_quiet_s": quiet_gap,
        "busiest_hour": int(np.argmax(by_hour)) if any(by_hour) else None, "heat": heat,
        "logged_since": store.q("SELECT COALESCE((SELECT MIN(ts) FROM samples_min), (SELECT MIN(ts) FROM samples))")[0][0],
        "samples_total": store.logged_seconds(), "db_mb": round(Path(store.path).stat().st_size / 1e6, 2),
        "last_sample": store.q("SELECT MAX(ts) FROM samples")[0][0],
        "last_report": (store.q("SELECT day, created FROM reports ORDER BY created DESC LIMIT 1") or [[None, None]])[0],
        "events": all_ev[-40:][::-1],
        "gestures": gestures, "wave_action": store.setting("wave_action", "off"), "artifacts_7d": artifacts,
        "desk_24h": [[s, e] for s, e in sessions if e >= now - 86400], "day0": day0,
        "at_desk_since": sessions[-1][0] if sessions and now - sessions[-1][1] <= SESSION_GAP_S else None,
        "health_log": [{"ts": t, "level": l, "msg": m} for t, l, m in health],
        "carrier": CARRIER,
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


def api_sound(store, ears, hours):
    """What the mic heard: labels, transcript, and the motion events beside them."""
    since, q = time.time() - hours * 3600, store.q
    groups = {g: round(s or 0) for g, s in q("SELECT grp, SUM(secs) FROM sounds WHERE end>=? GROUP BY grp", (since,))}
    hourly = q("SELECT CAST(ts/3600 AS INT)*3600, grp, SUM(secs) FROM sounds WHERE ts>=? GROUP BY 1, 2 ORDER BY 1", (since,))
    return {
        "status": ears.status if ears else {"state": "off"}, "on": bool(ears and ears.on()),
        "groups": groups, "hourly": [{"t": t, "grp": g, "s": round(s or 0)} for t, g, s in hourly],
        "sounds": [{"t": t, "end": e, "label": l, "grp": g, "secs": s, "score": sc} for t, e, l, g, s, sc in
                   q("SELECT ts, end, label, grp, secs, score FROM sounds WHERE end>=? ORDER BY ts DESC LIMIT 300", (since,))],
        "speech": [{"t": t, "dur": d, "text": x} for t, d, x in
                   q("SELECT ts, dur, text FROM speech WHERE ts>=? ORDER BY ts DESC LIMIT 300", (since,))],
        "events": [{"start": s, "end": e, "kind": k, "conf": c, "why": w, "range_m": r} for s, e, k, c, w, r in
                   q("SELECT start, end, kind, kind_conf, kind_why, range_m FROM events WHERE sim=0 AND artifact IS NULL "
                     "AND start>=? ORDER BY start DESC LIMIT 100", (since,))]}


def api_intel(store, intel):
    """Presence, map layers and alert settings."""
    quakes = store.q("SELECT ts, mag, depth_km, lat, lon, place, felt, km_home FROM quakes WHERE ts>? ORDER BY ts DESC LIMIT 60",
                     (time.time() - 30 * 86400,))
    return {
        "presence": intel.presence,
        "presence_log": [{"ts": t, "device": d, "state": s} for t, d, s in
                         store.q("SELECT ts, device, state FROM presence ORDER BY ts DESC LIMIT 30")],
        "quakes": [dict(zip(("ts", "mag", "depth_km", "lat", "lon", "place", "felt", "km_home"), q)) for q in quakes],
        "airq": intel.airq, "path": intel.path, "ntfy_topic": store.setting("ntfy_topic"),
        "rules": [{"key": k, "desc": d, "on": store.setting("alert_" + k, dv) == "on"} for k, (dv, d) in homeintel.ALERT_RULES.items()],
        "alerts": [dict(zip(("ts", "rule", "title", "body", "sent", "err"), a)) for a in
                   store.q("SELECT ts, rule, title, body, sent, err FROM alerts ORDER BY ts DESC LIMIT 30")],
    }


# ---------------------------------------------------------------- the server
ROUTES = {}                                  # (method, path) -> the Handler method that answers it


def route(method, *paths):
    def add(fn):
        ROUTES.update({(method, p): fn for p in paths})
        return fn
    return add


class Handler(BaseHTTPRequestHandler):
    store = engine = mon = intel = pulse = None              # set by make_server
    hosts = frozenset()                                      # more names than OURS
    timeout = 60                                             # a silent client must not hold its thread for ever
    paid_lock, paid_at = threading.Lock(), 0.0               # last paid note started by hand, see _paid

    def version_string(self):
        return "BaseHTTP"                    # no Python version for strangers

    def log_message(self, *a):
        pass

    def end_headers(self):
        sent = b"".join(getattr(self, "_headers_buffer", [])).lower()
        for name, value in SECURITY_HEADERS.items():
            if b"\n" + name.lower().encode() + b":" not in sent:
                self.send_header(name, value)
        self.answered = True
        super().end_headers()

    def _answer(self):
        url, self.answered = urlsplit(self.path), False
        self.address, self.qs = url.path, parse_qs(url.query)
        try:
            try:
                self._take_body()
                answer = self._find()
                check_request(self.command, self.headers, self.hosts)
                answer(self)
            except Refused as e:
                self._json({"error": str(e)}, e.code)
            except (ConnectionError, TimeoutError):
                raise
            except Exception as e:
                self.store.health("error", f"{self.command} {url.path} failed: {e!r}")
                if not self.answered:
                    self._json({"error": repr(e)}, 500)
        except (ConnectionError, TimeoutError):              # the browser went away
            pass
    do_GET = do_POST = do_PATCH = do_DELETE = _answer

    def _find(self):
        """The method that answers this address."""
        if gateway.find(self.path):
            return Handler.other_service
        if self.command == "GET" and self.address.startswith(FILE):
            return Handler.bridge_file
        fn = ROUTES.get((self.command, self.address))
        if fn is None:
            other = {"GET": "POST", "POST": "GET"}.get(self.command)
            raise Refused(405, f"use {other} here") if (other, self.address) in ROUTES else Refused(404, "no such address")
        return fn

    # what came in ------------------------------------------------------
    def _take_body(self):
        """Check the size and read a small body at once: an answer sent while it still waits is lost.
        A big one waits until its own route reads it, so nobody fills the memory before the gate."""
        most = gateway.MOST if gateway.find(self.path) else bridge.MAX_FILE if self.address == UPLOAD else MAX_BODY
        try:
            self.size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.size = -1
        if self.size < 0:
            raise Refused(400, "bad Content-Length")
        if self.size > most:
            raise Refused(413, "too big")
        self.body = self._read(self.size) if self.size <= MAX_BODY else None

    def _read(self, n):
        data = self.rfile.read(n)
        if len(data) < n:
            raise ConnectionResetError("cut short")
        return data

    def _pieces(self):
        """The body, 1 MB at a time."""
        if self.body is not None:
            yield self.body
            return
        for at in range(0, self.size, 1 << 20):
            yield self._read(min(1 << 20, self.size - at))

    def _posted(self):
        """The JSON object a page sent."""
        try:
            body = json.loads(self.body or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise Refused(400, "expected a JSON object")
        return body

    def _text(self, name, default=""):
        return self.qs.get(name, [default])[0]

    def _number(self, name, default, low, high):
        """A number from the query, kept inside low..high. Text, NaN and infinity are refused."""
        raw = self._text(name, None)
        if raw is None:
            return default
        try:
            v = float(raw)
        except ValueError:
            v = math.nan
        if not math.isfinite(v):
            raise Refused(400, f"{name} must be a number")
        return max(low, min(v, high))

    def _whole(self, name, default, low, high):
        return int(self._number(name, default, low, high))

    def _amount(self, name, high):
        """A number that will be saved: outside 0..high it is refused, not corrected."""
        v = self._number(name, -1, -math.inf, math.inf)
        if not 0 <= v <= high:
            raise Refused(400, f"{name} must be 0 to {high}")
        return v

    def _choice(self, name, options):
        v = self._text(name)
        if v not in options:
            raise Refused(400, f"{name} must be one of: {', '.join(options)}")
        return v

    # what goes out -----------------------------------------------------
    def _send(self, body, headers, code=200):
        self.send_response(code)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        body = json.dumps(obj, separators=(",", ":")).encode()
        headers = {"Content-Type": "application/json", "Cache-Control": "no-store"}
        # the Sewa page over Tailscale on a phone: 100 KB of chat JSON gzips to ~15 KB
        if len(body) > 2048 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body, 5)
            headers.update({"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
        self._send(body, headers, code)

    # pages ---------------------------------------------------------------
    @route("GET", *PAGES)
    def page(self):
        body = (HERE / PAGES[self.address]).read_bytes()
        self._send(body, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-cache",     # a phone otherwise keeps an old page
                          "Content-Security-Policy": page_csp(body, files=self.address == "/workshop")})

    @route("GET", "/skin.css")                               # the look shared by Workshop, Sewa, Talk and Cost
    def skin(self):
        self._send((HERE / "skin.css").read_bytes(), {"Content-Type": "text/css; charset=utf-8", "Cache-Control": "no-cache"})

    def other_service(self):
        """An address like /workshop/app.js: another service of this PC answers it (see gateway.py)."""
        name, path = gateway.find(self.path)
        body = b"".join(self._pieces())
        try:
            code, headers, answer = gateway.ask(name, self.command, path, self.headers, body)
        except (OSError, http.client.HTTPException):
            raise Refused(502, f"{name} is not running")
        self._send(answer, headers, code)

    # sonar -----------------------------------------------------------------
    @route("GET", "/meta")
    def meta(self):
        self._json({"carrier": CARRIER, "view_hz": VIEW_HZ, "bins": int(self.engine.view.sum()), "bin_hz": SR / NFFT, "hop_s": HOP / SR})

    @route("GET", "/stream")
    def stream(self):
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
        finally:
            self.engine.subs.remove(qq)

    @route("GET", "/api/summary")
    def summary(self):
        presence = {k: self.intel.presence.get(k) for k in ("state", "device", "since", "asleep", "seen")}
        self._json(dict(api_summary(self.store, self.engine), presence=presence))

    @route("GET", "/api/timeline")
    def timeline(self):
        self._json(api_timeline(self.store, self._whole("hours", 24, 1, 720)))

    @route("GET", "/api/waterfall")
    def waterfall(self):
        minutes = self._whole("minutes", 10, 1, 120)
        rows = self.store.q("SELECT ts, spec FROM samples WHERE ts>=? AND spec IS NOT NULL ORDER BY ts", (int(time.time()) - minutes * 60,))
        self._json({"rows": [[ts, list(b)] for ts, b in rows]})

    @route("GET", "/api/anomalies")
    def anomalies(self):
        # whole history by default; the scope plots `days`, the log pages through everything in range
        since = 0 if self._text("days", "all") == "all" else time.time() - self._number("days", 0, 0, 36500) * 86400
        off, lim = self._whole("offset", 0, 0, 10 ** 9), self._whole("limit", 50, 1, 500)
        found = analysis.anomalies(self.store, since)[::-1]
        first = self.store.q("SELECT MIN(start) FROM events WHERE sim=0 AND artifact IS NULL")[0][0]
        self._json({"total": len(found), "offset": off, "anomalies": found[off:off + lim], "since": since, "first_event": first})

    @route("GET", "/api/events")                             # older motion events, page by page (newest first)
    def events(self):
        before, lim = self._number("before", time.time(), 0, 1e12), self._whole("limit", 40, 1, 200)
        rows = self.store.q(f"SELECT {EVENT_COLS} FROM events WHERE start<? AND artifact IS NULL ORDER BY start DESC LIMIT ?", (before, lim))
        total = self.store.q("SELECT COUNT(*) FROM events WHERE artifact IS NULL")[0][0]
        self._json({"total": total, "events": [event_json(r) for r in rows]})

    @route("GET", "/api/sig")                                # Doppler fingerprint of one event
    def sig(self):
        r = self.store.q("SELECT sig, start, end, gesture FROM events WHERE id=?", (self._whole("id", 0, 0, 2 ** 53),))
        if not r or r[0][0] is None:
            raise Refused(404, "no fingerprint for this event")
        sig, start, end, gesture = r[0]
        self._json({"cols": SIG_COLS, "bins": len(sig) // SIG_COLS, "data": list(sig), "start": start, "end": end,
                    "gesture": gesture, "view_hz": VIEW_HZ})

    @route("GET", "/api/echo")                               # room echo profile (distance only, see echo.py)
    def echo_profile(self):
        snap = self.engine.echo.snapshot()
        old = (self.store.q("SELECT ts, prof FROM echo WHERE ts<=? ORDER BY ts DESC LIMIT 1", (time.time() - 86400,))
               or self.store.q("SELECT ts, prof FROM echo ORDER BY ts LIMIT 1"))
        if old:                                              # yesterday's (or the first) baseline, to spot what changed
            v = np.frombuffer(old[0][1], np.uint8) / 255 * -echo.FLOOR_DB + echo.FLOOR_DB
            snap["then"] = {"ts": old[0][0], "static": [round(float(x), 1) for x in v]}
        self._json(snap)

    @route("GET", "/api/sound")
    def sound(self):
        self._json(api_sound(self.store, self.engine.ears, self._number("hours", 6, 0.1, 168)))

    @route("POST", "/api/sound/settings")                    # off: motion only, nothing the mic hears is labelled or written down
    def sound_setting(self):
        on = self._choice("on", ("0", "1")) == "1"
        self.store.set_setting("asr", "on" if on else "off")
        self.store.health("info", f"listening for sounds and speech {'on' if on else 'off'}")
        self._json({"on": on})

    @route("POST", "/api/settings")
    def wave_setting(self):
        v = self._choice("wave_action", ("off", "media"))
        self.store.set_setting("wave_action", v)
        self.store.health("info", f"wave action set to {v}")
        self._json({"wave_action": v})

    @route("POST", "/api/echo/settings")
    def echo_setting(self):
        on = self._choice("on", ("0", "1")) == "1"
        self.engine.echo.set_on(on)
        self.store.health("info", f"echo ranging {'on' if on else 'off'}")
        self._json({"on": on})

    @route("POST", "/debug/simulate")                        # a fake echo for an end-to-end check
    def simulate(self):
        secs, shift = self._number("seconds", 5, 0, 15), self._number("shift", 60, -VIEW_HZ, VIEW_HZ)
        self.engine.sim_pattern = "wave" if self._text("pattern") == "wave" else "steady"
        self.engine.sim_shift, self.engine.sim_until = shift, time.time() + secs
        self.store.health("info", f"simulated echo {shift:+.0f} Hz for {secs:.0f} s (test)")
        self._json({"ok": True, "seconds": secs, "shift_hz": shift})

    # notes -----------------------------------------------------------------
    @route("GET", "/api/reports")
    def reports(self):
        rows = self.store.q("SELECT day, created, model, input_tokens, output_tokens, cost_usd, body FROM reports ORDER BY created DESC LIMIT 120")
        cleaned = self.store.q("SELECT MAX(ts) FROM health WHERE msg LIKE 'cleanup:%'")[0][0]
        spent = self.store.q("SELECT COUNT(*), SUM(cost_usd) FROM reports")[0]
        self._json({"has_key": bool(analysis.api_key()), "key_source": analysis.key_source(), "model": analysis.MODEL,
                    "cleanup_ts": cleaned, "count_all": spent[0], "spent_usd_all": spent[1] or 0,
                    "reports": [{"day": d, "created": c, "model": m, "input_tokens": i, "output_tokens": o,
                                 "cost_usd": cu, "body": json.loads(b)} for d, c, m, i, o, cu, b in rows]})

    @route("GET", "/api/pulse")                              # the 10-minute live notes
    def pulse_feed(self):
        self._json(self.pulse.feed(self._whole("limit", 40, 1, 200), self._number("before", 0, 0, 1e12) or None))

    def _paid(self, name, pause_s, write):
        """A paid note asked for by hand: one at a time with a pause in between, so two quick clicks pay once."""
        cls = type(self)
        with cls.paid_lock:
            wait = pause_s - (time.time() - cls.paid_at)
            if wait <= 0:
                cls.paid_at = time.time()
        if wait > 0:
            self._json({"skipped": f"just ran one; try again in {math.ceil(wait)} s"})
            return
        try:
            r = write()
            m = r.get("_meta")
            if m:
                self.store.health("info", f"manual {name}: {m['input_tokens']} in / {m['output_tokens']} out, ~Rp{m['cost_idr']}")
        except Exception as e:
            self.store.health("error", f"manual {name} failed: {e!r}")
            r = {"error": repr(e)}
        self._json(r)

    @route("POST", "/api/pulse/run")
    def pulse_run(self):
        now = time.time()
        self._paid("live note", 60, lambda: self.pulse.tick(now - pulse.WINDOW_S, now, force=True))

    @route("POST", "/api/notes/run")
    def notes_run(self):
        scope = self._choice("scope", ("day", "month", "all"))
        today = time.strftime("%Y-%m-%d") if scope == "day" else None
        self._paid(f"{scope} note", 60, lambda: patterns.write_note(self.store, scope, today))

    @route("POST", "/api/analyze_now")                       # dashboard "Re-analyze now" button
    def analyze_now(self):
        hours = self._whole("hours", 24, 1, 24)
        self._paid("analysis", 120, lambda: analysis.analyze_recent(self.store, hours))

    @route("POST", "/api/pulse/settings")
    def pulse_settings(self):
        changed = {}
        if "on" in self.qs:
            changed["on"] = self._choice("on", ("0", "1")) == "1"
        if "cap" in self.qs:
            changed["cap_idr"] = self._amount("cap", 20_000)
        if "on" in changed:
            self.store.set_setting("pulse", "on" if changed["on"] else "off")
        if "cap_idr" in changed:
            self.store.set_setting("pulse_cap_idr", str(changed["cap_idr"]))
        self.store.health("info", f"pulse settings: {changed}")
        self._json(changed)

    # PC, power, network ------------------------------------------------------
    @route("GET", "/api/pc/now")
    def pc_now(self):
        self._json(pcmon.pc_now(self.store, self.mon))

    @route("GET", "/api/pc/power")
    def pc_power(self):
        self._json(pcmon.power_summary(self.store, self.mon))

    @route("GET", "/api/pc/months")
    def pc_months(self):
        self._json({"months": pcmon.months(self.store)})

    @route("GET", "/api/pc/sensors")
    def pc_sensors(self):
        self._json({"sensors": self.mon.sensors})

    @route("GET", "/api/pc/timeline")
    def pc_timeline(self):
        hours = self._whole("hours", 24, 1, 192)
        cols = [c for c in self._text("cols", "cpu_temp,gpu_temp,cpu_load,gpu_load,wall_w").split(",") if c in pcmon.COLS]
        if not cols:
            raise Refused(400, "cols names no known sensor")
        self._json(pcmon.timeline(self.store, cols, hours, 60 if hours <= 24 else 600))

    @route("GET", "/api/pc/procs")                           # heaviest programs over a window, from the per-minute top 5
    def pc_procs(self):
        hours = self._whole("hours", 24, 1, 192)
        rows = self.store.q("SELECT name, AVG(cpu), MAX(cpu), AVG(mb), COUNT(*) FROM procs WHERE ts>=? GROUP BY name "
                            "ORDER BY SUM(cpu) DESC LIMIT 10", (int(time.time()) - hours * 3600,))
        self._json({"hours": hours, "rows": [{"name": n, "avg_cpu": a, "max_cpu": m, "avg_mb": mb, "minutes": k} for n, a, m, mb, k in rows]})

    @route("POST", "/api/pc/settings")
    def pc_settings(self):
        new = {k: self._text(k)[:60] for k in pcmon.DEFAULTS if k in self.qs}
        for k, v in new.items():                             # all of them first: one bad value saves nothing
            if k != "tariff_label" and pcmon.usable(k, v) is None:
                raise Refused(400, f"{k} cannot be {v}")
        for k, v in new.items():
            self.store.set_setting(k, v)
        self.store.health("info", f"power/network settings changed: {new}")
        self._json({"saved": new})

    @route("GET", "/api/net/summary")
    def net_summary(self):
        self._json(pcmon.net_summary(self.store, self.mon))

    @route("GET", "/api/net/timeline")
    def net_timeline(self):
        hours = self._whole("hours", 24, 1, 192)
        t0, b = time.time() - hours * 3600, 60 if hours <= 24 else 600
        rows = self.store.q(f"SELECT CAST(ts/{b} AS INTEGER)*{b} AS k, target, AVG(rtt), MAX(rtt), "
                            "SUM(rtt IS NULL)*1.0/COUNT(*) FROM ping WHERE ts>=? GROUP BY k, target ORDER BY k", (t0,))
        sp = self.store.q("SELECT ts, down, up FROM speed WHERE ts>=? AND err IS NULL ORDER BY ts", (t0,))
        self._json({"t0": t0, "bucket": b, "ping": rows, "speed": sp})

    @route("POST", "/api/net/speedtest")
    def speedtest(self):
        threading.Thread(target=self.mon.run_speedtest, daemon=True).start()
        self._json({"started": True})

    def _locate(self, find):
        """Looking up a place needs the internet: say what went wrong instead of failing."""
        try:
            self._json(find())
        except Exception as e:
            self._json({"error": repr(e)})

    @route("POST", "/api/net/pin")                           # the owner pins the PC's real location, or clears the pin
    def pin(self):
        body = self._posted()                                # in the body, so the coordinates never end up in an address
        if body.get("clear") is True:
            self._locate(lambda: self.mon.pin(None, None))
            return
        lat, lon = body.get("lat"), body.get("lon")
        if not all(isinstance(v, (int, float)) and abs(v) <= most for v, most in ((lat, 90), (lon, 180))):
            raise Refused(400, "lat and lon must be coordinates")
        self.store.health("info", "location pinned by owner")
        self._locate(lambda: self.mon.pin(lat, lon, str(body.get("label") or "")[:60] or None))

    @route("POST", "/api/net/geo")
    def geo(self):
        self._locate(self.mon.refresh_geo)

    # presence, map, alerts -----------------------------------------------------
    @route("GET", "/api/intel")
    def intel_state(self):
        self._json(api_intel(self.store, self.intel))

    @route("POST", "/api/intel/settings")
    def intel_settings(self):
        changed = {"alert_" + k: self._choice("alert_" + k, ("on", "off")) for k in homeintel.ALERT_RULES if "alert_" + k in self.qs}
        if "presence_device" in self.qs:
            changed["presence_device"] = self._text("presence_device")[:80]
        for k, v in changed.items():
            self.store.set_setting(k, v)
        if changed:
            self.store.health("info", f"alert/presence settings changed: {changed}")
        threading.Thread(target=self.intel.check_presence, daemon=True).start()
        self._json({"saved": changed})

    @route("POST", "/api/intel/test")
    def intel_test(self):
        ok = self.intel.notify("test", "Uranium: test alert", "If this reached your phone, alerts work. Sent from the dashboard.", "default", "bell", force=True)
        self._json({"sent": ok})

    @route("POST", "/api/intel/trace")
    def intel_trace(self):
        threading.Thread(target=self.intel.trace_path, daemon=True).start()
        self._json({"started": True})

    # Cost page -------------------------------------------------------------------
    @route("GET", "/api/cost")                               # the last scan; {} before the first one
    def cost(self):
        self._json(costpage.last() or {})

    @route("POST", "/api/cost/run")
    def cost_run(self):
        self._json(costpage.run(refresh_fx=self._text("fx") == "1", exact=self._text("exact") == "1"))

    @route("POST", "/api/cost/balance")
    def cost_balance(self):
        self._json(costpage.balance(self._amount("usd", 10_000_000)))

    # Sewa page: rental admin (Hermes profile `sewa`) ---------------------------------
    @route("GET", "/api/sewa")
    def sewa_overview(self):
        self._json(sewa.overview())

    @route("GET", "/api/sewa/rev")                           # cheap "did anything change?" for the page's polling
    def sewa_rev(self):
        self._json({"rev": sewa.revision()})

    def _found(self, answer, why):
        if answer is None:
            raise Refused(*why)
        self._json(answer)

    @route("GET", "/api/sewa/lead")
    def sewa_lead(self):
        self._found(sewa.lead(self._text("jid")), (404, "no such lead"))

    @route("POST", "/api/sewa/settings")
    def sewa_settings(self):
        self._found(sewa.save_settings(self._posted()), (400, "not saved"))

    @route("POST", "/api/sewa/lead")
    def sewa_update(self):
        self._found(sewa.update_lead(self._posted()), (400, "not saved"))

    @route("POST", "/api/sewa/send")
    def sewa_send(self):
        self._found(sewa.send_owner(self._posted()), (400, "not sent"))

    @route("POST", "/api/sewa/booking")
    def sewa_booking(self):
        self._found(sewa.booking(self._posted()), (400, "not saved"))

    # Talk page: chat with the agent on this PC ------------------------------------------
    def _check_token(self):
        # the tunnel puts the phone's own address last in X-Forwarded-For; whatever the phone wrote there comes before it
        ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[-1].strip()
        if not bridge.check(self.headers.get("X-Token"), ip):
            raise Refused(403, "wrong token")

    @route("GET", "/api/bridge/live")                        # long poll: answers the moment a message, status or transcript changes
    def bridge_live(self):
        self._check_token()
        self._json(bridge.live("chat" if self._text("view") == "chat" else "session", self._text("ver"),
                               self._whole("wait", 0, 0, 25), self._text("steps") == "1"))

    @route("GET", "/api/bridge/session")
    def bridge_session(self):
        self._check_token()
        self._json(bridge.mirror())

    @route("GET", "/api/bridge/poll")
    def bridge_poll(self):
        self._check_token()
        self._json(bridge.poll(self._whole("since", 0, 0, 2 ** 53), self._whole("wait", 0, 0, 25), self._text("from")))

    def _bridge_message(self, sender):
        self._check_token()
        body = self._posted()
        files = body.get("files") if isinstance(body.get("files"), list) else []
        rec = bridge.append(sender, str(body.get("text") or ""), [f for f in files if isinstance(f, str)])
        if rec is None:
            raise Refused(400, "nothing to send")
        self._json({"ok": True, "seq": rec["seq"]})

    @route("POST", "/api/bridge/send")
    def bridge_send(self):
        self._bridge_message("phone")

    @route("POST", "/api/bridge/say")
    def bridge_say(self):
        self._bridge_message("agent")

    @route("POST", "/api/bridge/ack")                        # the watcher handed phone message `seq` to the agent
    def bridge_ack(self):
        self._check_token()
        seq = self._posted().get("seq")
        if not isinstance(seq, (int, str)) or not str(seq).isdecimal():
            raise Refused(400, "seq must be a message number")
        bridge.ack(int(seq))
        self._json({"ok": True})

    @route("POST", "/api/bridge/status")                     # the agent's own note for long tasks ("" clears it)
    def bridge_status(self):
        self._check_token()
        bridge.set_note(str(self._posted().get("text") or ""))
        self._json({"ok": True})

    @route("POST", "/api/bridge/clientlog")                  # the Talk page reports its own errors (phone browsers have no console)
    def bridge_clientlog(self):
        self._check_token()
        bridge.clientlog(self._posted())
        self._json({"ok": True})

    @route("POST", UPLOAD)
    def bridge_upload(self):
        self._check_token()
        if not self.size:
            raise Refused(400, "the file is empty")
        sender = self._text("from", "phone")
        started = bridge.begin_upload(self._text("name", "file"), sender)
        if started is None:
            raise Refused(400, "unknown sender")
        fid, path = started
        try:
            with path.open("wb") as f:
                f.writelines(self._pieces())
            meta = bridge.finish_upload(fid, path, sender)
        except BaseException:
            bridge.abort_upload(fid)
            raise
        self._json(meta)

    def bridge_file(self):
        """An attachment of the Talk page. The 128-bit id in the address is the key, the name after it is decoration."""
        found = bridge.file_info(self.address[len(FILE):].split("/")[0])
        if found is None:
            raise Refused(404, "no such file")
        path, meta = found
        size = meta["size"]
        start, end, code = 0, size - 1, 200
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", (self.headers.get("Range") or "").strip())     # iPhone Safari plays no video without byte ranges
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1)); end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end or start >= size:
                self.send_response(416); self.send_header("Content-Range", "bytes */%d" % size); self.end_headers(); return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", meta["mime"])
        self.send_header("Content-Length", str(end - start + 1)); self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Content-Disposition", ("attachment" if meta["kind"] == "file" else "inline") + "; filename*=UTF-8''" + quote(meta["name"]))
        self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")   # an upload can never run as a page here
        self.send_header("Cache-Control", "private, max-age=86400")
        self.end_headers()
        with path.open("rb") as f:
            f.seek(start); left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 16, left))           # small pieces: `timeout` counts per piece, and phones are slow
                if not chunk:
                    break
                self.wfile.write(chunk); left -= len(chunk)


class Site(ThreadingHTTPServer):                             # one daemon thread per request
    request_queue_size = 128      # over a tunnel a page asks for all its pictures at once; with the usual 5 some are refused


def make_server(address, **parts):
    """The server at `address`. `parts` are what the answers come from: store, engine, mon, intel, pulse."""
    return Site(address, type("Handler", (Handler,), dict(parts, hosts=more_hosts())))
