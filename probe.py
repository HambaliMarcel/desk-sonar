"""Find which speaker -> mic path carries near-ultrasonic tones best.

Plays short, quiet, faded tones on every speaker and measures the tone-to-noise
ratio (dB) on the microphone set in sonar.py.

  python probe.py                    every speaker Windows has
  python probe.py Realtek "LG FHD"   only these
"""
import sys
import threading
import time

import numpy as np
import sounddevice as sd

from sonar import MIC, SR, devices, find

FREQS = [17500, 18500, 19500, 20500, 21500]
AMP = 0.03          # quiet
TONE_S = 0.6
GAP_S = 0.25
FADE_S = 0.05


def tone(f, seconds):
    t = np.arange(int(SR * seconds)) / SR
    x = AMP * np.sin(2 * np.pi * f * t)
    n = int(SR * FADE_S)
    ramp = np.linspace(0, 1, n)
    x[:n] *= ramp
    x[-n:] *= ramp[::-1]
    return x.astype(np.float32)


def snr_at(rec, f):
    w = rec * np.hanning(len(rec))
    spec = np.abs(np.fft.rfft(w))
    freqs = np.fft.rfftfreq(len(rec), 1 / SR)
    peak = spec[np.abs(freqs - f) < 15].max()
    band = (np.abs(freqs - f) > 150) & (np.abs(freqs - f) < 600)
    noise = np.median(spec[band]) + 1e-12
    return 20 * np.log10(peak / noise)


def probe(out, mic):
    seq = np.concatenate([np.concatenate([tone(f, TONE_S), np.zeros(int(SR * GAP_S), np.float32)]) for f in FREQS])
    rec = np.zeros(len(seq) + SR, np.float32)
    pos = {"i": 0}
    done = threading.Event()

    def cb(indata, frames, t, status):
        i = pos["i"]
        n = min(frames, len(rec) - i)
        rec[i:i + n] = indata[:n, 0]
        pos["i"] += n
        if pos["i"] >= len(rec):
            done.set()

    with sd.InputStream(device=mic, samplerate=SR, channels=1, callback=cb):
        time.sleep(0.3)
        sd.play(np.stack([seq, seq], 1), SR, device=out, blocking=True)
        done.wait(3)
    # locate each tone by searching for its energy in the recording
    res = {}
    seg = int(SR * TONE_S)
    for f in FREQS:
        best = -99
        for start in range(0, len(rec) - seg, seg // 4):
            best = max(best, snr_at(rec[start:start + seg], f))
        res[f] = round(best, 1)
    return res


def main():
    try:
        mic = find(MIC, "input")
    except RuntimeError as e:                 # without a device Windows would record from another microphone
        sys.exit(f"{e}. Set MIC in sonar.py to one of these: {', '.join(devices('input')) or 'none connected'}")
    for name in sys.argv[1:] or devices("output"):
        try:
            print(f"{name:28s} {probe(find(name, 'output'), mic)}")
        except RuntimeError as e:
            print(e)
        time.sleep(0.3)


if __name__ == "__main__":
    main()
