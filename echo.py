"""Room echo ranging: the bat's other trick, next to the Doppler carrier.

The speaker plays a short rising chirp (22.1 -> 23.5 kHz, 20 ms, every 80 ms) on top of the 21.5 kHz carrier.
Every 2 s the last 2 s of microphone audio are run through a matched filter (pulse compression): each echo
of the chirp collapses into a sharp peak whose delay is the distance to whatever reflected it.

Speaker and microphone run on separate clocks, so absolute delay is unknown. The direct speaker->mic sound
is always the first and strongest peak, so every chirp is aligned on it and distances are measured from it.
The ~25 chirps of one update are added coherently (phase-aligned on the direct path), which lifts the
echoes ~14 dB out of the mic noise.

Measured on this PC: the chirp adds nothing (<0.1 dB) to the Doppler bands, the audible bands or the
19.5-20.9 kHz click detector, so motion detection is unaffected. One speaker + one mic gives distance
only, not direction: a 1-D profile of the room, not a map.
"""
import threading
import time

import numpy as np

SR = 48000
C = 343.0
F0, F1 = 22100.0, 23500.0          # ~1.4 kHz sweep: ~12 cm range resolution
CHIRP_S, PERIOD_S = 0.020, 0.080   # period sets the unambiguous range (13.7 m)
AMP = 0.10
WINDOW_S = 0.040                   # profile covers 0 .. 6.86 m
EVERY_S = 2.0                      # one update per 2 s of audio (~25 chirps)
BIN_M = 0.05
MAX_M = 5.5                        # the last few ms of the window pick up the next chirp's lead-in
NEAR_M = 0.30                      # inside this the direct-path peak's own skirt hides echoes
FLOOR_DB = -60.0
STATIC_TAU = 60                    # updates (~2 min) for the room baseline to follow slow changes
MOVED_CORR = 0.5                   # baseline this unlike the live profile for MOVED_N updates = gear was moved
MOVED_N = 5
SAVE_EVERY_S = 300
MIN_SNR_DB = 9.0                   # folded chirp peak over the rest of the period; noise alone gives ~2 dB
MOVED_LOG_S = 600                  # log a changed room at most this often


def _chirp():
    n = int(CHIRP_S * SR)
    t = np.arange(n) / SR
    ph = 2 * np.pi * (F0 * t + (F1 - F0) / (2 * CHIRP_S) * t * t)
    w = np.hanning(n)
    period = np.zeros(int(PERIOD_S * SR), np.float32)
    period[:n] = AMP * np.sin(ph) * w
    return period, np.exp(1j * ph) * w


class Echo(threading.Thread):
    def __init__(self, store, engine):
        super().__init__(daemon=True)
        self.store, self.engine = store, engine
        self.period, self.tpl = _chirp()
        self.per = len(self.period)
        self.out_pos = 0
        self.buf = np.zeros(int(SR * (EVERY_S + 0.5)), np.float32)    # mic ring for the analysis window
        self.w = 0
        self.filled = 0
        self.lock = threading.Lock()
        nb = int(MAX_M / BIN_M)
        self.r = (np.arange(nb) + 0.5) * BIN_M
        self.live = self.static = None
        self.diff = self.dnoise = None
        self.mover_m, self.mover_t = None, 0.0
        self.updated = 0.0
        self.direct_db = None
        self.unlike, self.moved_log = 0, 0.0
        self.soft = 0                      # updates in a row with the direct sound far below its usual level
        self.snr_db, self.deaf = None, 0
        self.last_save = 0.0
        self.status = "starting"
        self.on = store.setting("echo", "on") != "off"

    # audio side: called from the stream callbacks, must stay cheap -------------
    def out(self, frames):
        if not self.on:
            return 0.0
        idx = (np.arange(frames) + self.out_pos) % self.per
        self.out_pos = (self.out_pos + frames) % self.per
        return self.period[idx]

    def feed(self, x):
        n = len(x)
        with self.lock:
            end = self.w + n
            if end <= len(self.buf):
                self.buf[self.w:end] = x
            else:
                k = len(self.buf) - self.w
                self.buf[self.w:] = x[:k]; self.buf[:n - k] = x[k:]
            self.w = end % len(self.buf)
            self.filled = min(self.filled + n, len(self.buf))

    def set_on(self, on):
        self.on = bool(on)
        self.store.set_setting("echo", "on" if on else "off")
        if not on:
            self.status = "off"

    # analysis ---------------------------------------------------------------
    def run(self):
        while True:
            time.sleep(EVERY_S)
            try:
                self._update()
            except Exception as e:
                self.status = "error"
                self.store.health("warn", f"echo update failed: {e!r}")
                time.sleep(30)

    def _take(self):
        n = int(SR * EVERY_S)
        with self.lock:
            if self.filled < n:
                return None
            i = (self.w - n) % len(self.buf)
            return np.concatenate([self.buf[i:], self.buf[:self.w]]) if i + n > len(self.buf) else self.buf[i:i + n].copy()

    def profile(self, x):
        """Coherently averaged echo magnitude vs delay, normalised to the direct path."""
        x = x.astype(np.float64)
        f = np.fft.rfftfreq(len(x), 1 / SR)
        X = np.fft.rfft(x); X[(f < F0 - 200) | (f > F1 + 200)] = 0
        x = np.fft.irfft(X, len(x))
        m = 1 << int(np.ceil(np.log2(len(x) + len(self.tpl))))
        mf = np.fft.ifft(np.fft.fft(x, m) * np.conj(np.fft.fft(self.tpl, m)))[:len(x) - len(self.tpl)]
        # stack all periods: a chirp that is really heard stands out at one delay, noise averages flat
        n = len(mf) // self.per
        fold = np.mean(np.abs(mf[:n * self.per].reshape(n, self.per)) ** 2, axis=0)
        self.snr_db = float(10 * np.log10(fold.max() / (np.median(fold) + 1e-30) + 1e-30))
        base = int(np.argmax(np.abs(mf[:self.per])))
        win, lead = int(WINDOW_S * SR), int(0.003 * SR)
        acc, cnt, direct = np.zeros(win, complex), 0, []
        for s in range(base - lead, len(mf) - win - 2 * lead, self.per):
            if s < 0:
                continue
            seg = mf[s:s + win + 2 * lead]
            d = int(np.argmax(np.abs(seg[:2 * lead])))
            sg = seg[d:d + win]
            a0 = abs(sg[0])
            if a0 == 0:
                continue
            acc += sg * np.conj(sg[0]) / a0
            direct.append(a0); cnt += 1
        if cnt < 5:
            return None, None
        a = np.abs(acc / cnt)
        return a / a[0], float(np.median(direct))

    def _bin(self, a):
        dist = np.arange(len(a)) / SR * C / 2
        out = np.full(len(self.r), FLOOR_DB)
        k = np.minimum((dist / BIN_M).astype(int), len(self.r))
        for i in range(len(self.r)):
            v = a[k == i]
            if len(v):
                out[i] = max(FLOOR_DB, 20 * np.log10(float(v.max()) + 1e-12))
        return out

    def _update(self):
        if not self.on:
            return
        if time.time() - self.engine.last_glitch < EVERY_S + 0.5:
            self.status = "paused (audio dropout)"
            return
        x = self._take()
        if x is None:
            return
        a, direct = self.profile(x)
        if a is None:
            self.status = "no chirp heard"
            return
        # without this check the "room" was only noise, which looked like moved furniture every 10 s
        # (215,000 log lines from November to 2026-12-22, last seen with the speaker volume at 7%)
        if self.snr_db < MIN_SNR_DB:
            self.deaf += 1
            self.status = "chirp not heard: speaker volume too low?"
            if self.deaf == MOVED_N:
                self.live = self.static = self.diff = self.dnoise = self.direct_db = None
                self.unlike = 0
                self.store.health("warn", f"echo: chirp not heard ({self.snr_db:.1f} dB, needs {MIN_SNR_DB:.0f}), speaker volume too low?")
            return
        if self.deaf >= MOVED_N:
            self.store.health("info", f"echo: chirp heard again ({self.snr_db:.1f} dB)")
        self.deaf = 0
        ddb = 20 * np.log10(direct + 1e-12)
        self.soft = self.soft + 1 if self.direct_db is not None and ddb < self.direct_db - 15 else 0
        if 0 < self.soft < MOVED_N:
            self.status = "no chirp heard (speaker muted?)"
            return
        if self.soft:                      # still heard clearly after 10 s: the volume was turned down, not off
            self.direct_db, self.soft = None, 0
        self.direct_db = ddb if self.direct_db is None else 0.98 * self.direct_db + 0.02 * ddb
        live = self._bin(a)
        now = time.time()
        moving = bool(self.engine.motion)
        if self.static is None:
            self.static = live.copy()
        else:
            far = self.r >= NEAR_M
            cc = float(np.corrcoef(live[far], self.static[far])[0, 1])
            self.unlike = self.unlike + 1 if cc < MOVED_CORR and not moving else 0
            if self.unlike >= MOVED_N:
                self.static = live.copy(); self.unlike = 0
                if now - self.moved_log > MOVED_LOG_S:
                    self.moved_log = now
                    self.store.health("info", "echo: room profile changed a lot, new baseline (speaker or mic moved?)")
            elif not moving:          # people moving around must not be baked into the room
                p = 10 ** (self.static / 10) + (10 ** (live / 10) - 10 ** (self.static / 10)) / STATIC_TAU
                self.static = np.maximum(FLOOR_DB, 10 * np.log10(p))
        # anything moving makes its echo wobble, and coherent averaging over 2 s then changes its level
        d = np.abs(live - self.static)
        d = np.convolve(d, np.ones(3) / 3, mode="same")
        d[self.r < NEAR_M] = 0
        # faint far echoes wobble a few dB on their own; a mover has to stand out from that bin's usual wobble
        if self.dnoise is None:
            self.dnoise = d.copy()
        elif not moving:
            self.dnoise += (d - self.dnoise) / 30
        excess = d - np.maximum(2.5 * self.dnoise, 4.0)
        self.diff = d
        k = int(np.argmax(excess))
        simulated = now < self.engine.sim_until + 1        # the test echo is synthetic: nothing really moved
        if moving and excess[k] > 0 and not simulated:
            self.mover_m, self.mover_t = float(self.r[k]), now
        self.live, self.updated, self.status = live, now, "ok"
        if now - self.last_save > SAVE_EVERY_S:
            self.last_save = now
            prof = (np.clip((self.static - FLOOR_DB) / -FLOOR_DB, 0, 1) * 255).astype(np.uint8).tobytes()
            self.store.echo((now, BIN_M, prof))

    def reflectors(self, n=8):
        """Strongest distinct echoes of the room baseline: local maxima well above the far floor."""
        if self.static is None:
            return []
        s = self.static
        floor = float(np.median(s[self.r > 3.0])) if (self.r > 3.0).any() else FLOOR_DB
        pk = [i for i in range(2, len(s) - 2)
              if self.r[i] >= NEAR_M and s[i] == s[i - 2:i + 3].max() and s[i] > floor + 6]
        pk.sort(key=lambda i: -s[i])
        return [{"m": round(float(self.r[i]), 2), "db": round(float(s[i]), 1), "above_floor": round(float(s[i] - floor), 1)}
                for i in sorted(pk[:n])]

    def snapshot(self):
        rnd = lambda v: None if v is None else [round(float(x), 1) for x in v]
        fresh = self.mover_m is not None and time.time() - self.mover_t < 6
        return {"on": self.on, "status": self.status, "updated": self.updated,
                "snr_db": None if self.snr_db is None else round(self.snr_db, 1), "bin_m": BIN_M, "near_m": NEAR_M,
                "r": [round(float(x), 3) for x in self.r], "live": rnd(self.live), "static": rnd(self.static),
                "diff": rnd(self.diff), "reflectors": self.reflectors(),
                "mover_m": self.mover_m if fresh else None, "band": [F0, F1], "res_m": round(C / (2 * (F1 - F0)), 3)}
