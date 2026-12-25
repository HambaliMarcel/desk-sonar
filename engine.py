"""The audio loop: plays the 21.5 kHz carrier, listens for Doppler shifts and turns them into motion events.

Streams heal themselves: a missing, unplugged or stuck device is reported and tried again.
"""
import json
import logging
import math
import os
import queue
import sqlite3
import threading
import time
from collections import Counter, deque

import numpy as np
import psutil
import sounddevice as sd

import diagnose
import sonar as cfg

SR, CARRIER, NFFT, HOP = cfg.SR, cfg.CARRIER, cfg.NFFT, cfg.HOP
AMP = cfg.AMP
SPEED_OF_SOUND = 343.0
VIEW_HZ = 250                 # waterfall span either side of the carrier
LEARN_S = 6.0
ENTER_FRAMES, EXIT_FRAMES = 3, 12
CARRIER_DROP_DB = 15          # carrier this far below normal = speaker muted/unplugged
RECAL_DB, RECAL_S = 6, 10     # carrier this far off normal for this long = speaker/mic moved: calibrate again
MUTED_DB = 30                 # ...unless it's this far below the first calibration (muted, not moved)
GESTURE_MAX_S = 3.0           # longer events are activity, not gestures
GLITCH_HOLD_S = (NFFT + cfg.AVG_FRAMES * HOP) / SR + 0.1    # ~0.6 s: FFT window + averaging after a dropout
FROZEN_S = 6                  # no new microphone audio for this long = the stream is stuck, open it again
RETRY_S = 10                  # wait before the speaker and the microphone are opened again
WEAK_DB = -34                 # calibrated carrier below this = speaker too quiet: small movements drown in noise
FAR_JUMP_DB = 6               # broadband rise that marks a click/dropout
LIMIT_MAX_DB = 8              # the motion limit is never more than this above the usual quiet score
LIMIT_EVERY = 50              # frames between updates of the limit (~2 s)
DIR_FRAMES = 3                # spectra averaged to tell toward from away (the score averages more, which smears a wave)
DIR_DB = 4                    # one side of the carrier must beat the other by this much to count as moving that way
DIR_MIN_DB = 6                # ...and rise this far above its own quiet level
SPIKE_MAX_S, BUSY_CPU = 1.0, 70   # a lone spike this short while the CPU is this busy is filed as an artifact
SIG_COLS = 48                 # stored Doppler fingerprint: 48 time steps x ~42 frequency cells, 1 byte each
VK_MEDIA_PLAY_PAUSE = 0xB3

log = logging.getLogger("sonar")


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
        self.echo = None                     # echo.Echo, attached in service.main()
        self.ears = None                     # transcribe.Ears, attached in service.main()
        self.fed, self.last_block = time.time(), None      # when the microphone last delivered new audio
        self.streaming = False
        self.stale_devices = False           # after a failure: the device list may have changed, see sonar.reload_devices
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
            except Exception as e:                      # device missing or unplugged, sleep/resume, driver reset
                self.store.health("error", f"audio session stopped: {e!r}; retrying every {RETRY_S} s")
            finally:
                self.streaming = False
            self._set_state("offline")
            time.sleep(RETRY_S)
            self._reset()
            self.stale_devices = True

    def _session(self):
        if self.stale_devices:
            cfg.reload_devices()
            self.stale_devices = False
        speaker, microphone = cfg.find(cfg.SPEAKER, "output"), cfg.find(cfg.MIC, "input")
        sec_bucket, last_flush, frame_i = None, time.time(), 0
        # one after the other in the same `with`: a microphone that will not open still closes the speaker
        with sd.OutputStream(device=speaker, samplerate=SR, channels=2, callback=self._out, blocksize=1024, latency="high") as out, \
                sd.InputStream(device=microphone, samplerate=SR, channels=1, callback=self._in, blocksize=1024, latency="high") as mic:
            self.store.health("info", "audio session started")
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
                    last_flush = now
                    self._save()
                if sec != getattr(self, "_cpu_sec", None):        # whole-PC CPU %, once a second (one cheap syscall)
                    self._cpu_sec = sec
                    self.cpu_now = psutil.cpu_percent(None)

    def _save(self):
        try:
            self.store.flush()
        except sqlite3.Error as e:                      # the sound goes on; the seconds wait in memory
            self.store.health("error", f"could not save the last seconds, trying again: {e!r}")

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
