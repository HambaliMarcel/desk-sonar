"""Desk sonar: detect motion near the PC with an inaudible tone and the mic.

The speaker plays a quiet 21.5 kHz carrier. Anything moving in front of the
desk reflects it with a Doppler shift (about 2*v/c*f, ~60 Hz at 0.5 m/s), so
energy appears in the sidebands next to the carrier. The detector compares
sideband energy to a learned quiet baseline.

  python sonar.py                 live: prints MOTION / still, writes status.json
  python sonar.py --selftest      quiet -> simulated echo -> quiet, saves selftest.png
"""
import argparse
import json
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np
import sounddevice as sd

SR = 48000
CARRIER = 21500.0
AMP = 0.12                 # still inaudible at 21.5 kHz; weaker carriers bury the echo in mic noise
NFFT = 8192                # ~170 ms window, ~5.9 Hz bins
HOP = 2048                 # ~43 ms between frames
DOPPLER_MIN, DOPPLER_MAX = 15.0, 250.0   # Hz away from the carrier
BASELINE_S = 4.0
THRESH_DB = 3.0            # minimum rise above the quiet score that counts as motion
THRESH_MAD = 5.0           # ...or this many robust std-devs of the quiet score, whichever is larger
HOLD_FRAMES = 3
AVG_FRAMES = 8             # spectra averaged per score (~340 ms)
TOP_BINS = 2               # strongest Doppler bins used for the score
SPEAKER, MIC = "Speakers (Realtek", "Microphone (KiiP M9)"      # start of the Windows device names

HERE = Path(__file__).parent


def devices(kind):
    """{name: number} of what Windows has to play ("output") or to record ("input") with."""
    return {d["name"]: i for i, d in enumerate(sd.query_devices())
            if d[f"max_{kind}_channels"] > 0 and sd.query_hostapis(d["hostapi"])["name"] == "Windows WASAPI"}


def find(name, kind):
    for full, i in devices(kind).items():
        if name.lower() in full.lower():
            return i
    raise RuntimeError(f"{kind} device not found: {name}")


def reload_devices():
    """PortAudio lists the sound devices once, when it starts. Start it again, or a microphone that is plugged in later
    is never found. This also closes any stream that is still open."""
    if sd._initialized:
        sd._terminate()
    sd._initialize()


class Sonar:
    def __init__(self, out_name, mic_name):
        self.out = find(out_name, "output")
        self.mic = find(mic_name, "input")
        self.phase = 0
        self.inject = 0.0          # amplitude of a simulated echo (self-test only)
        self.inject_shift = 60.0
        self.ring = deque(maxlen=NFFT * 2)
        self.lock = threading.Lock()
        self.fade = 0.0
        freqs = np.fft.rfftfreq(NFFT, 1 / SR)
        off = np.abs(freqs - CARRIER)
        self.carrier_bins = off < 8
        self.side_bins = (off >= DOPPLER_MIN) & (off <= DOPPLER_MAX)
        self.view = off <= 400
        self.view_freqs = freqs[self.view] - CARRIER
        self.window = np.hanning(NFFT)
        self.recent = deque(maxlen=AVG_FRAMES)
        self.base_frames = []
        self.base_ref = None
        self.limit = None          # motion threshold, set after the quiet baseline

    def _out_cb(self, outdata, frames, t, status):
        n = np.arange(frames) + self.phase
        tt = n / SR
        target = 1.0
        ramp = np.clip(self.fade + np.arange(frames) / (SR * 0.3), 0, target)   # 300 ms fade-in
        self.fade = ramp[-1]
        x = AMP * ramp * np.sin(2 * np.pi * CARRIER * tt)
        if self.inject:
            x += self.inject * AMP * np.sin(2 * np.pi * (CARRIER + self.inject_shift) * tt)
        self.phase += frames
        outdata[:] = np.repeat(x[:, None].astype(np.float32), outdata.shape[1], axis=1)

    def _in_cb(self, indata, frames, t, status):
        with self.lock:
            self.ring.extend(indata[:, 0])

    def frame(self, learning):
        """Score = how far the strongest Doppler bins rise above their own quiet level.

        Summing the whole sideband hides a weak echo under broadband noise, so each
        bin is compared with its learned quiet level and a few frames are averaged.
        """
        with self.lock:
            if len(self.ring) < NFFT:
                return None
            x = np.array(self.ring)[-NFFT:]
        spec = np.abs(np.fft.rfft(x * self.window)) ** 2
        carrier = spec[self.carrier_bins].sum() + 1e-18
        side = spec[self.side_bins] / carrier          # normalise to carrier level
        self.recent.append(side)
        avg = np.mean(self.recent, axis=0)
        if learning:
            self.base_frames.append(avg)
            ref = np.median(self.base_frames, axis=0)
        else:
            ref = self.base_ref
        ratio = avg / (ref + 1e-18)
        score = 10 * np.log10(np.mean(np.sort(ratio)[-TOP_BINS:]))
        return score, 10 * np.log10(carrier), 10 * np.log10(spec[self.view] + 1e-18)

    def run(self, seconds=None, on_frame=None, schedule=None):
        rows, base, hits = [], [], 0
        with sd.OutputStream(device=self.out, samplerate=SR, channels=2, callback=self._out_cb, blocksize=1024), \
                sd.InputStream(device=self.mic, samplerate=SR, channels=1, callback=self._in_cb, blocksize=1024):
            t0 = time.time()
            while seconds is None or time.time() - t0 < seconds:
                time.sleep(HOP / SR)
                el = time.time() - t0
                if schedule:
                    self.inject = schedule(el)
                if el < 0.6:                       # skip fade-in
                    continue
                learning = el < 0.6 + BASELINE_S
                if not learning and self.base_ref is None:
                    self.base_ref = np.median(self.base_frames, axis=0)
                f = self.frame(learning)
                if f is None:
                    continue
                score, carrier_db, view = f
                if learning:
                    base.append(score)
                    state = "learning"
                else:
                    b = float(np.median(base))
                    if self.limit is None:
                        mad = float(np.median(np.abs(np.array(base) - b))) * 1.4826
                        self.limit = b + max(THRESH_DB, THRESH_MAD * mad)
                    hits = hits + 1 if score > self.limit else 0
                    state = "MOTION" if hits >= HOLD_FRAMES else "still"
                if seconds is not None:            # live mode runs for days and nobody reads them
                    rows.append((el, score, carrier_db, state, view))
                if on_frame:
                    on_frame(el, score, carrier_db, state, float(np.median(base)) if base else None)
            # fade out to avoid a click
            self.fade = 0
        return rows, float(np.median(base)) if base else None


def live(args):
    s = Sonar(args.out, args.mic)
    status = HERE / "status.json"
    last = {"state": None}

    def cb(el, score, carrier, state, base):
        if state != last["state"] and state != "learning":
            print(time.strftime("%H:%M:%S"), state, f"score={score:.1f}dB base={base:.1f}dB carrier={carrier:.0f}dB", flush=True)
            last["state"] = state
        status.write_text(json.dumps({"time": time.time(), "state": state, "score_db": round(score, 2),
                                      "baseline_db": round(base, 2) if base else None, "carrier_db": round(carrier, 1)}))

    print(f"sonar live: {CARRIER/1000:.1f} kHz on '{args.out}', mic '{args.mic}'. Ctrl+C to stop.", flush=True)
    try:
        s.run(on_frame=cb)
    except KeyboardInterrupt:
        pass


def selftest(args):
    """Quiet -> simulated moving reflector (shifted tone) -> quiet, then plot."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plan = [(0, 10, 0.0), (10, 16, 0.08), (16, 22, 0.0), (22, 26, 0.04), (26, 30, 0.0)]
    shifts = {10: 60.0, 22: -120.0}

    s = Sonar(args.out, args.mic)

    def schedule(t):
        for a, b, amp in plan:
            if a <= t < b:
                if a in shifts:
                    s.inject_shift = shifts[a]
                return amp
        return 0.0

    rows, base = s.run(seconds=30, schedule=schedule)
    t = np.array([r[0] for r in rows]); score = np.array([r[1] for r in rows])
    carrier = np.array([r[2] for r in rows]); states = [r[3] for r in rows]
    spec = np.array([r[4] for r in rows]).T

    windows = [(a, b) for a, b, amp in plan if amp > 0]
    def in_win(x): return any(a + 0.4 <= x <= b for a, b in windows)
    def out_win(x): return all(not (a - 0.2 <= x <= b + 0.6) for a, b in windows) and x > 0.6 + BASELINE_S
    tp = sum(1 for x, st in zip(t, states) if in_win(x) and st == "MOTION")
    pos = sum(1 for x in t if in_win(x))
    fp = sum(1 for x, st in zip(t, states) if out_win(x) and st == "MOTION")
    neg = sum(1 for x in t if out_win(x))
    result = {"carrier_db_median": round(float(np.median(carrier)), 1), "baseline_db": round(base, 2),
              "detected_in_sim_windows": f"{tp}/{pos}", "false_alarms_while_quiet": f"{fp}/{neg}",
              "pass": tp / max(pos, 1) > 0.7 and fp / max(neg, 1) < 0.05}

    fig, (a1, a2) = plt.subplots(2, 1, figsize=(10, 6.5), sharex=True, gridspec_kw={"height_ratios": [1.2, 1]})
    a1.imshow(spec, aspect="auto", origin="lower", cmap="magma",
              extent=[t[0], t[-1], s.view_freqs[0], s.view_freqs[-1]], vmin=np.percentile(spec, 5), vmax=np.percentile(spec, 99.5))
    a1.set_ylabel("Hz from 21.5 kHz carrier"); a1.set_title("Mic spectrum around the carrier (echo shift shows up off-centre)")
    a2.plot(t, score, lw=1.2, label="sideband / carrier (dB)")
    a2.axhline(s.limit, color="r", ls="--", lw=1, label="motion threshold")
    for a, b in windows:
        for ax in (a1, a2):
            ax.axvspan(a, b, color="tab:green", alpha=0.12)
    m = np.array([st == "MOTION" for st in states])
    a2.fill_between(t, score.min(), score.max(), where=m, color="tab:orange", alpha=0.25, label="detected MOTION")
    a2.set_xlabel("seconds"); a2.set_ylabel("dB"); a2.legend(loc="upper right", fontsize=8)
    a2.set_title(f"green = simulated movement | detected {result['detected_in_sim_windows']} frames, false alarms {result['false_alarms_while_quiet']}")
    fig.tight_layout(); fig.savefig(HERE / "selftest.png", dpi=110)
    (HERE / "selftest.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--out", default=SPEAKER)
    p.add_argument("--mic", default=MIC)
    p.add_argument("--selftest", action="store_true")
    a = p.parse_args()
    try:
        selftest(a) if a.selftest else live(a)
    except RuntimeError as e:
        raise SystemExit(str(e))
