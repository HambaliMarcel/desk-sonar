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
import sqlite3
import threading
import time
from collections import Counter, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import numpy as np
import psutil
import sounddevice as sd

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
import sonar as cfg
import transcribe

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
CARRIER_DROP_DB = 15          # carrier this far below normal = speaker muted/unplugged
RECAL_DB, RECAL_S = 6, 10     # carrier this far off normal for this long = speaker/mic moved: calibrate again
MUTED_DB = 30                 # ...unless it's this far below the first calibration (muted, not moved)
GESTURE_MAX_S = 3.0           # longer events are activity, not gestures
GLITCH_HOLD_S = (NFFT + cfg.AVG_FRAMES * HOP) / SR + 0.1    # ~0.6 s: FFT window + averaging after a dropout
FROZEN_S = 6                  # no new microphone audio for this long = the stream is stuck, open it again
WEAK_DB = -34                 # calibrated carrier below this = speaker too quiet: small movements drown in noise
READERS = 4                   # read connections shared by the dashboard, notes and alerts
FAR_JUMP_DB = 6               # broadband rise that marks a click/dropout
LIMIT_MAX_DB = 8              # the motion limit is never more than this above the usual quiet score
LIMIT_EVERY = 50              # frames between updates of the limit (~2 s)
DIR_FRAMES = 3                # spectra averaged to tell toward from away (the score averages more, which smears a wave)
DIR_DB = 4                    # one side of the carrier must beat the other by this much to count as moving that way
DIR_MIN_DB = 6                # ...and rise this far above its own quiet level
SPIKE_MAX_S, BUSY_CPU = 1.0, 70   # a lone spike this short while the CPU is this busy is filed as an artifact
SIG_COLS = 48                 # stored Doppler fingerprint: 48 time steps x ~42 frequency cells, 1 byte each
VK_MEDIA_PLAY_PAUSE = 0xB3


def motion_limit(scores):
    """Score that counts as motion, from the recent scores without motion. Moving only ever raises the score, so the
    spread is measured below the median: someone fidgeting at the desk must not teach the sonar to ignore them."""
    med, low = np.percentile(scores, [50, 16])
    return float(med + min(max(cfg.THRESH_DB, cfg.THRESH_MAD * (med - low)), LIMIT_MAX_DB))


def direction(ratio, off):
    """+1 toward, -1 away, 0 neither. A hand shifts the echo to one side of the carrier; a fan, a vibrating desk, a
    fading carrier or a click raises both sides together and is no direction."""
    up, down = (float(np.mean(np.sort(ratio[k])[-cfg.TOP_BINS:])) for k in (off > 0, off < 0))
    hi, lo = max(up, down), min(up, down)
    if hi < 10 ** (DIR_MIN_DB / 10) or hi < lo * 10 ** (DIR_DB / 10):
        return 0
    return 1 if up > down else -1


def classify_gesture(shifts, dur):
    """Name a short motion from its frame-by-frame direction, after SoundWave (Gupta et al., CHI 2012).
    + = toward the speaker. Runs shorter than 2 frames are noise and dropped; no direction at all = no gesture."""
    if dur > GESTURE_MAX_S:
        return None
    runs = []
    for s in (x for x in shifts if x):
        if runs and runs[-1][0] == s:
            runs[-1][1] += 1
        else:
            runs.append([s, 1])
    runs = [r for r in runs if r[1] >= 2]
    merged = []
    for s, n in runs:                    # dropping a short run can leave two equal neighbours
        if merged and merged[-1][0] == s:
            merged[-1][1] += n
        else:
            merged.append([s, n])
    if not merged:
        return None
    if len(merged) >= 3:
        return "wave"
    if len(merged) == 2:
        return "push-pull" if merged[0][0] > 0 else "pull-push"
    return "push" if merged[0][0] > 0 else "pull"


def fingerprint(rows):
    """Resample an event's waterfall rows to SIG_COLS x SIG_BINS bytes (column-major)."""
    a = np.stack(rows).astype(np.uint8)
    a = a[np.linspace(0, len(a) - 1, SIG_COLS).round().astype(int)]
    a = a[:, : (a.shape[1] // 2) * 2].reshape(SIG_COLS, -1, 2).max(axis=2)    # pairs of 5.9 Hz bins
    return a.tobytes()


def press_media_key():
    import ctypes
    ctypes.windll.user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0, 0, 0)
    ctypes.windll.user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0, 2, 0)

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
                CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
                CREATE TABLE IF NOT EXISTS echo(ts REAL PRIMARY KEY, bin_m REAL, prof BLOB);
                CREATE INDEX IF NOT EXISTS ev_start ON events(start);
            """)
            for col in ("gesture TEXT", "sig BLOB", "artifact TEXT", "range_m REAL", "kind TEXT", "kind_conf REAL", "kind_why TEXT", "idle_s REAL"):    # added after the first release
                try:
                    self.db.execute(f"ALTER TABLE events ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass
            self.db.execute("CREATE INDEX IF NOT EXISTS health_ts ON health(ts)")
        self.pending, self.pending_audio = [], []
        # reads get their own connections: a slow dashboard query must never hold the lock the audio loop writes under
        self.path, self.readers = path, queue.LifoQueue()
        for _ in range(READERS):
            self.readers.put(None)
        self.total = None                    # (seconds logged, counted up to ts), see logged_seconds()

    def setting(self, k, default=None):
        r = self.q("SELECT v FROM settings WHERE k=?", (k,))
        return r[0][0] if r else default

    def set_setting(self, k, v):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (k, v))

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
            cur = self.db.execute("INSERT INTO events(start,end,peak_db,max_speed,approach_s,recede_s,sim,gesture,sig,artifact,range_m) "
                                  "VALUES (?,?,?,?,?,?,?,?,?,?,?)", ev)
            return cur.lastrowid

    def set_kind(self, eid, kind, conf, why, idle, artifact=None):
        with self.lock:
            self.db.execute("UPDATE events SET kind=?, kind_conf=?, kind_why=?, idle_s=COALESCE(?, idle_s), artifact=COALESCE(artifact, ?) WHERE id=?",
                            (kind, conf, why, idle, artifact, eid))

    def echo(self, row):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO echo VALUES (?,?,?)", row)

    def health(self, level, msg):
        log.log(logging.WARNING if level != "info" else logging.INFO, msg)
        with self.lock:
            self.db.execute("INSERT INTO health VALUES (?,?,?)", (time.time(), level, msg))

    def q(self, sql, args=()):
        if not sql.lstrip()[:6].upper().startswith(("SELECT", "WITH")):
            with self.lock:
                return self.db.execute(sql, args).fetchall()
        db = self.readers.get()
        try:
            if db is None:
                db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
                db.execute("PRAGMA query_only=1")
            return db.execute(sql, args).fetchall()
        finally:
            self.readers.put(db)

    def count_logged(self):
        """Seconds logged since the first day, rolled-up history included. The full count reads the whole table
        (~25 s), so it runs once ever; after that only new rows are added and the result is kept in settings."""
        saved = self.setting("logged_seconds")
        if saved:
            n, upto = map(int, saved.split(":"))
        else:
            upto = int(time.time()) - 15                          # rows are flushed every 5 s
            n = (self.q("SELECT COUNT(*) FROM samples WHERE ts<=?", (upto,))[0][0]
                 + (self.q("SELECT SUM(n) FROM samples_min")[0][0] or 0))
        self.total = (n, upto)
        self.set_setting("logged_seconds", f"{n}:{upto}")

    def logged_seconds(self):
        if self.total is None:
            return 0
        n, upto = self.total
        new = int(time.time()) - 15
        if new > upto:
            n += self.q("SELECT COUNT(*) FROM samples WHERE ts>? AND ts<=?", (upto, new))[0][0]
            if new // 3600 != upto // 3600:
                self.set_setting("logged_seconds", f"{n}:{new}")
            self.total = (n, new)
        return n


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
        # 600-2000 Hz below the carrier: no echo can be shifted this far (2 m/s = 250 Hz), so energy here
        # is broadband - the click of an audio dropout - and must never count as motion. Only the low side:
        # the echo-ranging chirp (echo.py) lives 600-2000 Hz above the carrier.
        self.far = (off <= -600) & (off >= -2000)
        # audible loudness bands (levels only - no audio is ever stored)
        self.bands = {"low": (freqs >= 60) & (freqs < 300), "mid": (freqs >= 300) & (freqs < 3000),
                      "high": (freqs >= 3000) & (freqs < 10000)}
        self.window = np.hanning(NFFT).astype(np.float32)
        self.fs_norm = float(self.window.sum()) ** 2 / 2
        self.subs = []                       # SSE subscriber queues
        self.sim_until, self.sim_shift = 0.0, 60.0   # simulated echo for end-to-end checks
        self.sim_pattern = "steady"
        self.last_gesture = None
        self.status = {"state": "starting", "since": time.time()}
        self.started = time.time()
        self.echo = None                     # echo.Echo, attached in main()
        self.ears = None                     # transcribe.Ears, attached in main()
        self.fed, self.last_block = time.time(), None      # when the microphone last delivered new audio
        self.streaming = False
        self.carrier_first = None            # first calibration this run: the muted-speaker reference
        self._reset()

    def _reset(self):
        self.ring = deque(maxlen=NFFT * 2)
        self.lock = threading.Lock()
        self.phase = 0
        self.fade = 0.0
        self.recent = deque(maxlen=cfg.AVG_FRAMES)
        self.view_recent = deque(maxlen=cfg.AVG_FRAMES)
        self.cpu_now = 0.0
        self._learn_again()

    def _learn_again(self):
        """Forget the calibration and learn the room again (also used when the speaker or mic is moved)."""
        self.learn, self.ref, self.view_ref = [], None, None
        self.score_hist = deque(maxlen=int(120 * SR / HOP))     # ~2 min of quiet scores
        self.limit, self.limit_n = None, 0
        self.carrier_norm = None
        self.motion, self.hits, self.miss = False, 0, 0
        self.ev = None
        self.pre_rows = deque(maxlen=ENTER_FRAMES + 3)      # frames just before motion is confirmed
        self.last_glitch, self.glitches, self.low_since = 0.0, 0, None
        self.glitch_why = Counter()          # what triggered each dropout hold, for the health log
        self.last_why, self.typing_frames = None, 0
        self.far_hist, self.far_lim = deque(maxlen=600), None
        self.carrier_recent = deque(maxlen=int(3 * SR / HOP))    # ~3 s of carrier levels, glitched frames too
        self.carrier_hist, self.dip_db = deque(maxlen=int(30 * SR / HOP)), 8.0   # ~30 s: how much it fades
        self.carrier_n = 0
        self.moved_since, self.drop_since = None, None
        self.t0 = time.time()

    def _glitch(self, why):
        if why == "click" and diagnose.input_idle_s() < 1.5:
            why = "click-while-typing"          # keyboard/mouse in use: likely the keys themselves, not a dropout
        self.last_glitch, self.last_why = time.time(), why
        self.glitch_why[why] += 1

    # audio callbacks ---------------------------------------------------
    def _out(self, outdata, frames, t, status):
        if status.output_underflow:
            self._glitch("underflow")
        n = (np.arange(frames) + self.phase) / SR
        ramp = np.clip(self.fade + np.arange(frames) / (SR * 0.5), 0, 1)
        self.fade = ramp[-1]
        x = AMP * ramp * np.sin(2 * np.pi * CARRIER * n)
        if time.time() < self.sim_until:
            shift = self.sim_shift
            if self.sim_pattern == "wave":            # flip direction every 0.4 s, like a hand waving
                shift *= 1 if int(time.time() / 0.4) % 2 else -1
            x = x + 0.08 * AMP * np.sin(2 * np.pi * (CARRIER + shift) * n)
        if self.echo:
            x = x + ramp * self.echo.out(frames)
        x = x.astype(np.float32)
        self.phase = (self.phase + frames) % SR      # whole cycles of 21.5 kHz fit in 1 s
        outdata[:] = x[:, None]

    def _in(self, indata, frames, t, status):
        if status.input_overflow:
            self._glitch("overflow")
        block = indata[:, 0]
        # a stuck driver either stops calling or repeats its last buffer (digital silence repeats too, and is fine)
        if self.last_block is None or not block.any() or not np.array_equal(block, self.last_block):
            self.fed = time.time()
        self.last_block = block.copy()
        with self.lock:
            self.ring.extend(indata[:, 0])
        if self.echo:
            self.echo.feed(indata[:, 0])
        if self.ears:
            self.ears.feed(indata[:, 0])

    # loop --------------------------------------------------------------
    def _watch(self):
        """Closing a stuck stream can hang too. Then only a new process helps: health.ps1 starts it again."""
        while True:
            time.sleep(15)
            if self.streaming and time.time() - self.fed > 90:
                log.error("audio stuck and the stream does not close: exiting for a clean restart")
                logging.shutdown()
                os._exit(3)

    def run(self):
        threading.Thread(target=self._watch, daemon=True).start()
        while True:
            try:
                self._session()
            except Exception as e:                      # device unplugged, sleep/resume, driver reset
                self.store.health("error", f"audio session stopped: {e!r}; retrying in 10 s")
                self._set_state("offline")
                time.sleep(10)
                self._reset()
            finally:
                self.streaming = False

    def _session(self):
        out = sd.OutputStream(device=cfg.find("Speakers (Realtek", "output"), samplerate=SR, channels=2,
                              callback=self._out, blocksize=1024, latency="high")
        mic = sd.InputStream(device=cfg.find("Microphone (KiiP M9)", "input"), samplerate=SR, channels=1,
                             callback=self._in, blocksize=1024, latency="high")
        self.store.health("info", "audio session started")
        sec_bucket, last_flush, frame_i = None, time.time(), 0
        with out, mic:
            self.fed, self.streaming = time.time(), True
            while True:
                time.sleep(HOP / SR)
                if not (out.active and mic.active):
                    raise RuntimeError("stream inactive")
                # 2026-12-19: the stream claimed to be active for 11 h without new audio, logged as a quiet room
                if time.time() - self.fed > FROZEN_S:
                    raise RuntimeError(f"no new microphone audio for {FROZEN_S} s")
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
                if frame_i % 2 == 0 or r["gesture"]:      # ~11 updates/s to the dashboard; never drop a gesture
                    self._broadcast(r)
                if now - last_flush > 5:
                    self.store.flush(); last_flush = now
                if sec != getattr(self, "_cpu_sec", None):        # whole-PC CPU %, once a second (one cheap syscall)
                    self._cpu_sec = sec
                    self.cpu_now = psutil.cpu_percent(None)

    def _frame(self, el):
        with self.lock:
            if len(self.ring) < NFFT:
                return None
            x = np.asarray(list(self.ring)[-NFFT:], dtype=np.float32)
        spec = np.abs(np.fft.rfft(x * self.window)) ** 2
        carrier = float(spec[self.carrier_bins].sum()) + 1e-18
        carrier_db = 10 * math.log10(carrier)
        # when the carrier fades for a moment, dividing by it would lift every bin at once and read as motion
        steady = max(carrier, 10 ** (float(np.median(self.carrier_recent)) / 10)) if self.carrier_recent else carrier
        side = spec[self.side] / steady
        view = spec[self.view] / steady
        self.recent.append(side); self.view_recent.append(view)
        avg = np.mean(self.recent, axis=0)
        vavg = np.mean(self.view_recent, axis=0)

        # speaker or mic moved: the carrier settles at a new level, and the dropout limits learned at the old
        # level flag every frame from then on (2026-11-01: 5000 frames dropped until a manual restart).
        # A level that stays off for RECAL_S is a new setup, so learn it again. CPU dropouts don't shift the
        # level, and a muted speaker (far below the first calibration) keeps its carrier-low warning instead.
        self.carrier_recent.append(carrier_db)
        if self.carrier_norm is not None:
            level = float(np.median(self.carrier_recent))
            moved = abs(level - self.carrier_norm) > RECAL_DB and level > self.carrier_first - MUTED_DB
            self.moved_since = (self.moved_since or time.time()) if moved else None
            if moved and time.time() - self.moved_since > RECAL_S:
                self.store.health("info", f"carrier moved {self.carrier_norm:.1f} -> {level:.1f} dB "
                                          f"(speaker or mic moved?): calibrating again")
                self._learn_again()
                return None

        # a brief carrier dip is a dropout the driver didn't flag; a long one is a muted speaker (reported below).
        # Someone moving near the desk makes the carrier fade in and out (their echo beats against the direct
        # sound), so the dip limit widens with the carrier's recent spread: with people in the room a fixed 8 dB
        # threw away a third of all frames - exactly while there was motion to see (2026-11-01).
        self.carrier_hist.append(carrier_db); self.carrier_n += 1
        if len(self.carrier_hist) >= 100 and self.carrier_n % 50 == 0:
            h = np.array(self.carrier_hist); med = float(np.median(h))
            self.dip_db = max(8.0, 4 * 1.4826 * float(np.median(np.abs(h - med))))
        if self.carrier_norm is not None and carrier_db < self.carrier_norm - self.dip_db:
            self.low_since = self.low_since or time.time()
            if time.time() - self.low_since < 3:
                self._glitch("carrier-dip")
            elif carrier_db < self.carrier_norm - CARRIER_DROP_DB:
                # speaker muted or off: nothing to measure echoes against, and dividing by a missing carrier
                # would read as motion - sit out until it comes back (reported once, cleared below)
                if self.status.get("health") != "carrier-low":
                    self.store.health("warn", f"carrier dropped to {carrier_db:.1f} dB (speaker muted or volume down?)")
                self.status["health"] = "carrier-low"
                self._set_state("offline")
                return None
        else:
            self.low_since = None
        # broadband click: energy far outside any possible Doppler shift jumps above its usual level.
        # Measured against the calibrated carrier, not this frame's: a fading carrier is not a click.
        ref_power = 10 ** (self.carrier_norm / 10) if self.carrier_norm is not None else carrier
        far_db = 10 * math.log10(float(spec[self.far].mean()) / ref_power + 1e-20)
        if self.far_lim is not None and far_db > self.far_lim:
            self._glitch("click")
        elif time.time() - self.last_glitch > GLITCH_HOLD_S:
            self.far_hist.append(far_db)
            if len(self.far_hist) >= 100 and (self.far_lim is None or len(self.far_hist) % 50 == 0):
                h = np.array(self.far_hist); med = float(np.median(h))
                self.far_lim = med + max(FAR_JUMP_DB, 5 * 1.4826 * float(np.median(np.abs(h - med))))
        # an audio dropout (PC under heavy load) splashes energy across every bin and looks like motion;
        # sit out (and don't calibrate) until the glitched samples have left the FFT window and the average
        if time.time() - self.last_glitch < GLITCH_HOLD_S:
            # key clicks are sat out the same way (they splash every bin too) but they aren't a fault, so they
            # don't feed the dropout warning; typing already proves someone is at the desk (2026-11-01: ~95% of
            # the remaining "dropouts" were keystrokes)
            if self.last_why == "click-while-typing":
                self.typing_frames += 1
                return None
            self.glitches += 1
            if self.glitches % 200 == 1:
                why = ", ".join(f"{k} {v}" for k, v in self.glitch_why.most_common())
                self.store.health("warn", f"audio dropouts: ignoring affected frames ({self.glitches} so far; triggers: {why})")
            return None

        learning = el < 0.8 + LEARN_S or len(self.learn) < 20
        if learning:
            self.learn.append((avg, vavg, carrier_db))
            self._set_state("calibrating")
            return None
        if self.ref is None:
            self.ref = np.median([a for a, _, _ in self.learn], axis=0)
            self.view_ref = np.median([v for _, v, _ in self.learn], axis=0)
            self.carrier_norm = float(np.median([c for _, _, c in self.learn]))
            if self.carrier_first is None:
                self.carrier_first = self.carrier_norm
            self.store.health("info", f"calibrated: carrier {self.carrier_norm:.1f} dB")

        ratio = avg / (self.ref + 1e-18)
        score = 10 * math.log10(float(np.mean(np.sort(ratio)[-cfg.TOP_BINS:])))
        peak = 10 * math.log10(float(ratio.max()))

        # adaptive threshold from recent quiet scores
        if not self.motion:
            self.score_hist.append(score)
            self.ref = 0.9995 * self.ref + 0.0005 * avg          # slow drift tracking (~90 s)
            self.view_ref = 0.9995 * self.view_ref + 0.0005 * vavg
        # counted in frames: the length of a full score_hist stops changing, which froze the limit after ~2 min
        self.limit_n += 1
        if self.limit is None or self.limit_n % LIMIT_EVERY == 0:
            self.limit = motion_limit(self.score_hist or [score])

        # Doppler: offset of the strongest echo bin (a centroid drifts outward with noise bins)
        k = int(np.argmax(ratio))
        shift = float(self.side_off[k]) if ratio[k] >= 2.0 else 0.0
        speed = shift * SPEED_OF_SOUND / (2 * CARRIER)

        row = (np.clip(10 * np.log10(vavg / (self.view_ref + 1e-18) + 1e-12), 0, 24) / 24 * 255).astype(np.uint8)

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
        gesture = None
        if self.motion and not was:
            self.ev = {"start": now, "peak": score, "speeds": [], "app": 0.0, "rec": 0.0,
                       "sim": int(time.time() < self.sim_until + 1), "rows": list(self.pre_rows), "dirs": [],
                       "cpu": self.cpu_now, "ranges": {}}
        if self.motion and self.ev:
            dt = HOP / SR
            self.ev["cpu"] = max(self.ev["cpu"], self.cpu_now)
            self.ev["peak"] = max(self.ev["peak"], score)
            if shift:
                self.ev["speeds"].append(abs(speed))
            if shift > 3: self.ev["app"] += dt
            elif shift < -3: self.ev["rec"] += dt
            self.ev["dirs"].append(direction(np.mean(list(self.recent)[-DIR_FRAMES:], axis=0) / (self.ref + 1e-18), self.side_off))
            if self.echo and self.echo.mover_m is not None and now - self.echo.mover_t < 3:
                self.ev["ranges"][self.echo.mover_t] = self.echo.mover_m      # one per echo update
            if len(self.ev["rows"]) < 2000:                # ~90 s; a fingerprint needs only the shape
                self.ev["rows"].append(row)
        else:
            self.pre_rows.append(row)
        if was and not self.motion and self.ev:
            e = self.ev
            # typical radial speed of the event; onset/fade frames give one-off spikes, so no max()
            spd = float(np.median(e["speeds"])) if e["speeds"] else 0.0
            # the last EXIT_FRAMES frames are the quiet tail that ended the event
            active = e["dirs"][:-EXIT_FRAMES] or e["dirs"]
            # a lone minimum-length spike while the CPU is pinned is almost always an audio dropout:
            # keep the row (and its fingerprint) but file it as an artifact so it never counts as activity
            artifact = "cpu-spike" if not e["sim"] and now - e["start"] <= SPIKE_MAX_S and e["cpu"] >= BUSY_CPU else None
            gesture = None if artifact else classify_gesture(active, len(active) * HOP / SR)
            sig = fingerprint(e["rows"]) if e["rows"] else None
            rng = float(np.median(list(e["ranges"].values()))) if e["ranges"] else None
            eid = self.store.event((e["start"], now, e["peak"], spd, e["app"], e["rec"], e["sim"], gesture, sig, artifact, rng))
            if not e["sim"]:                       # what caused it: fingerprint + context, off the audio thread
                ev = {"start": e["start"], "end": now, "speed": spd, "approach": e["app"], "recede": e["rec"],
                      "range_m": rng, "artifact": artifact}
                threading.Thread(target=self._diagnose, args=(eid, ev, sig, diagnose.input_idle_s()), daemon=True).start()
            if gesture:
                self.last_gesture = {"id": eid, "t": now, "gesture": gesture, "sim": bool(e["sim"])}
                self._gesture_action(gesture, e["sim"])
            self.ev = None

        health = "ok"
        was_low = self.status.get("health") == "carrier-low"
        # warn only when it stays down (a deep fade from someone walking past lasts well under a second),
        # with 3 dB of hysteresis so a carrier sitting right at the limit doesn't flap the warning
        if carrier_db < self.carrier_norm - CARRIER_DROP_DB + (3 if was_low else 0):
            self.drop_since = self.drop_since or now
        else:
            self.drop_since = None
        if self.drop_since and (was_low or now - self.drop_since >= 3):
            health = "carrier-low"
            if not was_low:
                self.store.health("warn", f"carrier dropped to {carrier_db:.1f} dB (speaker muted or volume down?)")
        elif was_low:
            self.store.health("info", "carrier back to normal")
        self.status["health"] = health
        self._set_state("motion" if self.motion else "still")

        # dBFS: a full-scale sine in the band reads ~0 dB
        audio = {k: 10 * math.log10(float(spec[m].sum()) / self.fs_norm + 1e-12) for k, m in self.bands.items()}
        return {"t": now, "score": score, "peak": peak, "limit": self.limit, "carrier_db": carrier_db,
                "snr_db": carrier_db - self.carrier_norm, "motion": self.motion, "shift": shift, "speed": speed,
                "audio": audio, "row": row, "gesture": self.last_gesture if gesture else None}

    def _diagnose(self, eid, ev, sig, idle):
        try:
            time.sleep(2)                          # let the audio/pc rows for this second land first
            f = diagnose.sig_features(sig) if sig else None
            kind, conf, why = diagnose.diagnose(ev, f, diagnose.context(self.store, ev, idle))
            # a one-minute machine timer is never activity: file it like the CPU spikes (kept, not counted)
            self.store.set_kind(eid, kind, conf, why, idle, "periodic" if kind == "machine-timer" else None)
        except Exception as e:
            self.store.health("warn", f"diagnosis failed for event {eid}: {e!r}")

    def rediagnose(self, t0, t1):
        """Called by transcribe.Ears once a chunk's sound labels are stored: diagnose that chunk's events again
        with what the mic heard (labels arrive 20-40 s after the event itself)."""
        rows = self.store.q("SELECT id, start, end, max_speed, approach_s, recede_s, range_m, sig, idle_s, artifact FROM events "
                            "WHERE sim=0 AND start<=? AND end>=?", (t1 + 2, t0 - 2))
        for eid, s, e, v, a, r, rm, sig, idle, art in rows:
            ev = {"start": s, "end": e, "speed": v, "approach": a, "recede": r, "range_m": rm, "artifact": art}
            f = diagnose.sig_features(sig) if sig else None
            kind, conf, why = diagnose.diagnose(ev, f, diagnose.context(self.store, ev, idle))
            self.store.set_kind(eid, kind, conf, why, idle, "periodic" if kind == "machine-timer" else None)

    def _gesture_action(self, gesture, sim):
        """Optional: a wave toggles media play/pause. Off unless switched on in the dashboard."""
        if sim or gesture != "wave" or self.store.setting("wave_action", "off") != "media":
            return
        try:
            press_media_key()
            self.store.health("info", "wave gesture -> media play/pause")
        except Exception as e:
            self.store.health("warn", f"wave action failed: {e!r}")

    def health_now(self):
        """What the dashboard shows next to the carrier: ok, carrier-low (gone) or carrier-weak (heard, but too quiet)."""
        h = self.status.get("health", "ok")
        return "carrier-weak" if h == "ok" and self.carrier_norm is not None and self.carrier_norm < WEAK_DB else h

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
        msg["health"] = self.health_now()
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
