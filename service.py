"""Desk sonar background service: always-on engine + persistent log + live dashboard.

Runs one process with:
  * an audio engine (21.5 kHz carrier, Doppler detector, self-healing streams),
  * a SQLite store (per-second samples, motion events, health log; pruned after 8 days),
  * an HTTP server on 127.0.0.1:8740 (dashboard, JSON APIs, Server-Sent Events).

Start in the background with:  pythonw service.py
"""
import json
import logging
import logging.handlers
import math
import queue
import sqlite3
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np
import sounddevice as sd

import analysis
import sonar as cfg

HERE = Path(__file__).parent
DATA = HERE / "data"
DATA.mkdir(exist_ok=True)
DB_PATH = DATA / "sonar.db"
HOST, PORT = "127.0.0.1", 8740

SR, CARRIER, NFFT, HOP = cfg.SR, cfg.CARRIER, cfg.NFFT, cfg.HOP
AMP = cfg.AMP
SPEED_OF_SOUND = 343.0
VIEW_HZ = 250                 # waterfall span either side of the carrier
LEARN_S = 6.0
ENTER_FRAMES, EXIT_FRAMES = 3, 12
SESSION_GAP_S = 90            # events closer than this belong to one "presence session"
KEEP_DAYS = 8
CARRIER_DROP_DB = 15          # carrier this far below normal = speaker muted/unplugged

log = logging.getLogger("sonar")
log.setLevel(logging.INFO)
_h = logging.handlers.RotatingFileHandler(DATA / "service.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8")
_h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(_h)


# ---------------------------------------------------------------- storage
class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript("""
                PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;
                CREATE TABLE IF NOT EXISTS samples(ts INTEGER PRIMARY KEY, score REAL, peak REAL, limit_db REAL,
                    carrier_db REAL, motion INTEGER, shift_hz REAL, spec BLOB);
                CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, start REAL, end REAL, peak_db REAL,
                    max_speed REAL, approach_s REAL, recede_s REAL, sim INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS health(ts REAL, level TEXT, msg TEXT);
                CREATE TABLE IF NOT EXISTS audio(ts INTEGER PRIMARY KEY, low REAL, mid REAL, high REAL,
                    mid_peak REAL, high_peak REAL);
                CREATE TABLE IF NOT EXISTS reports(day TEXT PRIMARY KEY, created REAL, model TEXT,
                    input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL, body TEXT);
                CREATE INDEX IF NOT EXISTS ev_start ON events(start);
            """)
        self.pending, self.pending_audio = [], []

    def sample(self, row):
        self.pending.append(row)

    def audio(self, row):
        self.pending_audio.append(row)

    def flush(self):
        if not self.pending and not self.pending_audio:
            return
        rows, self.pending = self.pending, []
        arows, self.pending_audio = self.pending_audio, []
        with self.lock:
            self.db.execute("BEGIN")
            self.db.executemany("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?)", rows)
            self.db.executemany("INSERT OR REPLACE INTO audio VALUES (?,?,?,?,?,?)", arows)
            self.db.execute("COMMIT")

    def event(self, ev):
        with self.lock:
            self.db.execute("INSERT INTO events(start,end,peak_db,max_speed,approach_s,recede_s,sim) VALUES (?,?,?,?,?,?,?)", ev)

    def health(self, level, msg):
        log.log(logging.WARNING if level != "info" else logging.INFO, msg)
        with self.lock:
            self.db.execute("INSERT INTO health VALUES (?,?,?)", (time.time(), level, msg))

    def prune(self):
        cut = time.time() - KEEP_DAYS * 86400
        with self.lock:
            self.db.execute("DELETE FROM samples WHERE ts < ?", (int(cut),))
            self.db.execute("DELETE FROM events WHERE start < ?", (cut,))
            self.db.execute("DELETE FROM health WHERE ts < ?", (cut,))
            self.db.execute("DELETE FROM audio WHERE ts < ?", (int(cut),))

    def q(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchall()


# ---------------------------------------------------------------- engine
class Engine(threading.Thread):
    def __init__(self, store):
        super().__init__(daemon=True)
        self.store = store
        freqs = np.fft.rfftfreq(NFFT, 1 / SR)
        off = freqs - CARRIER
        self.carrier_bins = np.abs(off) < 8
        self.side = (np.abs(off) >= cfg.DOPPLER_MIN) & (np.abs(off) <= cfg.DOPPLER_MAX)
        self.side_off = off[self.side]
        self.view = np.abs(off) <= VIEW_HZ
        self.view_off = off[self.view]
        # audible loudness bands (levels only - no audio is ever stored)
        self.bands = {"low": (freqs >= 60) & (freqs < 300), "mid": (freqs >= 300) & (freqs < 3000),
                      "high": (freqs >= 3000) & (freqs < 10000)}
        self.window = np.hanning(NFFT).astype(np.float32)
        self.fs_norm = float(self.window.sum()) ** 2 / 2
        self.subs = []                       # SSE subscriber queues
        self.sim_until, self.sim_shift = 0.0, 60.0   # simulated echo for end-to-end checks
        self.status = {"state": "starting", "since": time.time()}
        self.started = time.time()
        self._reset()

    def _reset(self):
        self.ring = deque(maxlen=NFFT * 2)
        self.lock = threading.Lock()
        self.phase = 0
        self.fade = 0.0
        self.recent = deque(maxlen=cfg.AVG_FRAMES)
        self.view_recent = deque(maxlen=cfg.AVG_FRAMES)
        self.learn, self.ref, self.view_ref = [], None, None
        self.score_hist = deque(maxlen=int(120 * SR / HOP))     # ~2 min of quiet scores
        self.limit = None
        self.carrier_norm = None
        self.motion, self.hits, self.miss = False, 0, 0
        self.ev = None
        self.t0 = time.time()

    # audio callbacks ---------------------------------------------------
    def _out(self, outdata, frames, t, status):
        n = (np.arange(frames) + self.phase) / SR
        ramp = np.clip(self.fade + np.arange(frames) / (SR * 0.5), 0, 1)
        self.fade = ramp[-1]
        x = AMP * ramp * np.sin(2 * np.pi * CARRIER * n)
        if time.time() < self.sim_until:
            x = x + 0.08 * AMP * np.sin(2 * np.pi * (CARRIER + self.sim_shift) * n)
        x = x.astype(np.float32)
        self.phase = (self.phase + frames) % SR      # whole cycles of 21.5 kHz fit in 1 s
        outdata[:] = x[:, None]

    def _in(self, indata, frames, t, status):
        with self.lock:
            self.ring.extend(indata[:, 0])

    # loop --------------------------------------------------------------
    def run(self):
        while True:
            try:
                self._session()
            except Exception as e:                      # device unplugged, sleep/resume, driver reset
                self.store.health("error", f"audio session stopped: {e!r}; retrying in 10 s")
                self._set_state("offline")
                time.sleep(10)
                self._reset()

    def _session(self):
        out = sd.OutputStream(device=cfg.find("Speakers (Realtek", "output"), samplerate=SR, channels=2,
                              callback=self._out, blocksize=1024, latency="high")
        mic = sd.InputStream(device=cfg.find("Microphone (KiiP M9)", "input"), samplerate=SR, channels=1,
                             callback=self._in, blocksize=1024, latency="high")
        self.store.health("info", "audio session started")
        sec_bucket, last_flush, last_prune, frame_i = None, time.time(), 0, 0
        with out, mic:
            while True:
                time.sleep(HOP / SR)
                if not (out.active and mic.active):
                    raise RuntimeError("stream inactive")
                el = time.time() - self.t0
                if el < 0.8:
                    continue
                r = self._frame(el)
                if r is None:
                    continue
                frame_i += 1
                now = time.time()
                sec = int(now)
                if sec_bucket is None or sec_bucket["ts"] != sec:
                    if sec_bucket:
                        self._store_second(sec_bucket)
                    sec_bucket = {"ts": sec, "scores": [], "carrier": [], "motion": 0, "shift": [], "rows": [],
                                  "low": [], "mid": [], "high": []}
                for k in ("low", "mid", "high"):
                    sec_bucket[k].append(r["audio"][k])
                sec_bucket["scores"].append(r["score"]); sec_bucket["carrier"].append(r["carrier_db"])
                sec_bucket["motion"] |= int(r["motion"]); sec_bucket["rows"].append(r["row"])
                if r["motion"]:
                    sec_bucket["shift"].append(r["shift"])
                if frame_i % 2 == 0:                      # ~11 updates/s to the dashboard
                    self._broadcast(r)
                if now - last_flush > 5:
                    self.store.flush(); last_flush = now
                if now - last_prune > 3600:
                    self.store.prune(); last_prune = now

    def _frame(self, el):
        with self.lock:
            if len(self.ring) < NFFT:
                return None
            x = np.asarray(list(self.ring)[-NFFT:], dtype=np.float32)
        spec = np.abs(np.fft.rfft(x * self.window)) ** 2
        carrier = float(spec[self.carrier_bins].sum()) + 1e-18
        carrier_db = 10 * math.log10(carrier)
        side = spec[self.side] / carrier
        view = spec[self.view] / carrier
        self.recent.append(side); self.view_recent.append(view)
        avg = np.mean(self.recent, axis=0)
        vavg = np.mean(self.view_recent, axis=0)

        learning = el < 0.8 + LEARN_S
        if learning:
            self.learn.append((avg, vavg, carrier_db))
            self._set_state("calibrating")
            return None
        if self.ref is None:
            self.ref = np.median([a for a, _, _ in self.learn], axis=0)
            self.view_ref = np.median([v for _, v, _ in self.learn], axis=0)
            self.carrier_norm = float(np.median([c for _, _, c in self.learn]))
            self.store.health("info", f"calibrated: carrier {self.carrier_norm:.1f} dB")

        ratio = avg / (self.ref + 1e-18)
        score = 10 * math.log10(float(np.mean(np.sort(ratio)[-cfg.TOP_BINS:])))
        peak = 10 * math.log10(float(ratio.max()))

        # adaptive threshold from recent quiet scores
        if not self.motion:
            self.score_hist.append(score)
            self.ref = 0.9995 * self.ref + 0.0005 * avg          # slow drift tracking (~90 s)
            self.view_ref = 0.9995 * self.view_ref + 0.0005 * vavg
        if self.limit is None or len(self.score_hist) % 200 == 0:
            h = np.array(self.score_hist) if self.score_hist else np.array([score])
            med = float(np.median(h)); mad = float(np.median(np.abs(h - med))) * 1.4826
            self.limit = med + max(cfg.THRESH_DB, cfg.THRESH_MAD * mad)

        # Doppler: offset of the strongest echo bin (a centroid drifts outward with noise bins)
        k = int(np.argmax(ratio))
        shift = float(self.side_off[k]) if ratio[k] >= 2.0 else 0.0
        speed = shift * SPEED_OF_SOUND / (2 * CARRIER)

        # state machine with hysteresis
        if score > self.limit:
            self.hits += 1; self.miss = 0
        else:
            self.miss += 1; self.hits = 0
        was = self.motion
        if not self.motion and self.hits >= ENTER_FRAMES:
            self.motion = True
        elif self.motion and self.miss >= EXIT_FRAMES:
            self.motion = False
        now = time.time()
        if self.motion and not was:
            self.ev = {"start": now, "peak": score, "speeds": [], "app": 0.0, "rec": 0.0,
                       "sim": int(time.time() < self.sim_until + 1)}
        if self.motion and self.ev:
            dt = HOP / SR
            self.ev["peak"] = max(self.ev["peak"], score)
            if shift:
                self.ev["speeds"].append(abs(speed))
            if shift > 3: self.ev["app"] += dt
            elif shift < -3: self.ev["rec"] += dt
        if was and not self.motion and self.ev:
            e = self.ev
            # typical radial speed of the event; onset/fade frames give one-off spikes, so no max()
            spd = float(np.median(e["speeds"])) if e["speeds"] else 0.0
            self.store.event((e["start"], now, e["peak"], spd, e["app"], e["rec"], e["sim"]))
            self.ev = None

        health = "ok"
        if carrier_db < self.carrier_norm - CARRIER_DROP_DB:
            health = "carrier-low"
            if self.status.get("health") != "carrier-low":
                self.store.health("warn", f"carrier dropped to {carrier_db:.1f} dB (speaker muted or volume down?)")
        elif self.status.get("health") == "carrier-low":
            self.store.health("info", "carrier back to normal")
        self.status["health"] = health
        self._set_state("motion" if self.motion else "still")

        row = np.clip(10 * np.log10(vavg / (self.view_ref + 1e-18) + 1e-12), 0, 24) / 24 * 255
        # dBFS: a full-scale sine in the band reads ~0 dB
        audio = {k: 10 * math.log10(float(spec[m].sum()) / self.fs_norm + 1e-12) for k, m in self.bands.items()}
        return {"t": now, "score": score, "peak": peak, "limit": self.limit, "carrier_db": carrier_db,
                "snr_db": carrier_db - self.carrier_norm, "motion": self.motion, "shift": shift, "speed": speed,
                "audio": audio, "row": row.astype(np.uint8)}

    def _set_state(self, s):
        if self.status.get("state") != s:
            self.status["state"] = s
            self.status["since"] = time.time()

    def _store_second(self, b):
        row = np.max(np.stack(b["rows"]), axis=0).astype(np.uint8).tobytes() if b["rows"] else None
        shift = float(np.median(b["shift"])) if b["shift"] else 0.0
        self.store.sample((b["ts"], float(np.mean(b["scores"])), float(np.max(b["scores"])), float(self.limit or 0),
                           float(np.mean(b["carrier"])), b["motion"], shift, row))
        if b["mid"]:
            self.store.audio((b["ts"], float(np.mean(b["low"])), float(np.mean(b["mid"])), float(np.mean(b["high"])),
                              float(np.max(b["mid"])), float(np.max(b["high"]))))

    def _broadcast(self, r):
        msg = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in r.items() if k != "row"}
        msg["row"] = r["row"].tolist()
        msg["state"] = self.status["state"]; msg["since"] = self.status["since"]
        msg["health"] = self.status.get("health", "ok")
        data = json.dumps(msg)
        for qq in list(self.subs):
            try:
                qq.put_nowait(data)
            except queue.Full:
                pass


# ---------------------------------------------------------------- API
def api_summary(store, engine):
    now = time.time()
    day0 = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    all_ev = store.q("SELECT start,end,peak_db,max_speed,approach_s,recede_s,sim FROM events WHERE start>? ORDER BY start", (now - 7 * 86400,))
    listing = all_ev[-40:][::-1]
    ev = [e[:6] for e in all_ev if not e[6]]            # simulated checks never count as real activity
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
    total_secs = store.q("SELECT COUNT(*) FROM samples")[0][0]
    db_mb = DB_PATH.stat().st_size / 1e6 if DB_PATH.exists() else 0
    quiet_gap = 0
    if ev:
        gaps = [ev[i + 1][0] - ev[i][1] for i in range(len(ev) - 1)] + [now - ev[-1][1]]
        quiet_gap = max(gaps)
    health = store.q("SELECT ts,level,msg FROM health ORDER BY ts DESC LIMIT 8")
    return {
        "now": now, "uptime_s": now - engine.started,
        "state": engine.status.get("state"), "health": engine.status.get("health", "ok"),
        "events_today": len(today), "active_s_today": sum(e - s for s, e, *_ in today),
        "sessions_7d": len(sessions), "sessions_today": sum(1 for s, _ in sessions if s >= day0),
        "last_motion": last, "longest_quiet_s": quiet_gap,
        "busiest_hour": int(np.argmax(by_hour)) if any(by_hour) else None,
        "heat": heat, "by_hour": by_hour,
        "coverage_24h": coverage[0] / 86400, "logged_since": store.q("SELECT MIN(ts) FROM samples")[0][0],
        "samples_total": total_secs, "db_mb": round(db_mb, 2),
        "last_sample": store.q("SELECT MAX(ts) FROM samples")[0][0],
        "last_report": (store.q("SELECT day, created FROM reports ORDER BY created DESC LIMIT 1") or [[None, None]])[0],
        "events": [{"start": s, "end": e, "peak": p, "speed": v, "approach": a, "recede": r, "sim": bool(sm)} for s, e, p, v, a, r, sm in listing],
        "health_log": [{"ts": t, "level": l, "msg": m} for t, l, m in health],
        "carrier": CARRIER, "carrier_norm_db": engine.carrier_norm,
    }


def api_timeline(store, hours):
    now = int(time.time())
    start = now - hours * 3600
    rows = store.q("SELECT ts/60 AS m, MAX(peak), SUM(motion), COUNT(*), AVG(carrier_db) FROM samples WHERE ts>=? GROUP BY m ORDER BY m", (start,))
    return {"start": start, "minutes": [{"m": m * 60, "peak": p, "motion_s": ms, "n": n, "carrier": c} for m, p, ms, n, c in rows]}


def api_waterfall(store, minutes):
    rows = store.q("SELECT ts, spec FROM samples WHERE ts>=? AND spec IS NOT NULL ORDER BY ts", (int(time.time()) - minutes * 60,))
    return {"rows": [[ts, list(b)] for ts, b in rows]}


_last_manual = 0.0      # rate limit for manual analysis (protects the API budget)


class Handler(BaseHTTPRequestHandler):
    store = engine = None

    def log_message(self, *a):
        pass

    def _json(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json"); self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path); qs = parse_qs(u.query)
        try:
            if u.path == "/":
                body = (HERE / "dashboard.html").read_bytes()
                self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            elif u.path == "/api/summary":
                self._json(api_summary(self.store, self.engine))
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
                days = min(int(qs.get("days", ["7"])[0]), 8)
                self._json({"anomalies": analysis.anomalies(self.store, time.time() - days * 86400)[::-1][:60]})
            elif u.path == "/api/reports":
                rows = self.store.q("SELECT day, created, model, input_tokens, output_tokens, cost_usd, body FROM reports ORDER BY day DESC LIMIT 14")
                self._json({"has_key": bool(analysis.api_key()), "key_source": analysis.key_source(), "model": analysis.MODEL,
                            "reports": [{"day": d, "created": c, "model": m, "input_tokens": i, "output_tokens": o,
                                         "cost_usd": cu, "body": json.loads(b)} for d, c, m, i, o, cu, b in rows]})
            elif u.path == "/api/analyze":              # manual run for one day (default: yesterday)
                day = qs.get("day", [time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))])[0]
                try:
                    self._json(analysis.analyze_day(self.store, day, force=qs.get("force", ["0"])[0] == "1"))
                except Exception as e:
                    self.store.health("error", f"analysis {day} failed: {e!r}")
                    self._json({"error": repr(e)})
            elif u.path == "/api/analyze_now":           # dashboard "Re-analyze now" button
                global _last_manual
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
            elif u.path == "/debug/simulate":           # localhost-only server, so no remote trigger
                secs = min(float(qs.get("seconds", ["5"])[0]), 15)
                self.engine.sim_shift = float(qs.get("shift", ["60"])[0])
                self.engine.sim_until = time.time() + secs
                self.store.health("info", f"simulated echo {self.engine.sim_shift:+.0f} Hz for {secs:.0f} s (test)")
                self._json({"ok": True, "seconds": secs, "shift_hz": self.engine.sim_shift})
            else:
                self.send_error(404)
        except (BrokenPipeError, ConnectionResetError):
            pass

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
    engine = Engine(store)
    Handler.store, Handler.engine = store, engine
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=daily_reports, args=(store,), daemon=True).start()
    log.info("dashboard on http://%s:%d", HOST, PORT)
    engine.run()      # WASAPI streams fail to start from a worker thread here, so audio owns the main thread


if __name__ == "__main__":
    main()
