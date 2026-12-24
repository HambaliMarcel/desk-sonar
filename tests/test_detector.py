"""python tests/test_detector.py  (no audio device needed)"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent.parent))
import service, transcribe  # noqa: E402

rng = np.random.default_rng(1)
quiet = 3.4 + 1.3 * rng.standard_normal(2800)
moving = np.r_[quiet, 3.4 + 15 * rng.random(1400)]               # someone fidgeting for a third of the time
assert 8 < service.motion_limit(quiet) < 11.5
assert service.motion_limit(moving) < np.median(moving) + service.LIMIT_MAX_DB + 0.01


class Store:
    def health(self, *a): pass
    def event(self, e): return 1
    def setting(self, k, d=None): return d


# the limit must keep following the room after score_hist is full (it froze at frame 2800 until 2026-12-24)
e = service.Engine(Store())
assert e.score_hist.maxlen % 200, "the old check could never be true with this length"
t, carrier = np.arange(service.NFFT) / service.SR, 0.1
e.ref = np.full(int(e.side.sum()), 1e-6); e.view_ref = np.full(int(e.view.sum()), 1e-6)
e.carrier_norm = e.carrier_first = None
e.learn = [(e.ref, e.view_ref, 0.0)] * 20
e.score_hist.extend([30.0] * e.score_hist.maxlen); e.limit = 99.0
for i in range(service.LIMIT_EVERY + 5):
    e.ring.extend((carrier * np.sin(2 * np.pi * service.CARRIER * t) + 1e-4 * rng.standard_normal(len(t))).tolist())
    if e.ref is None or e.carrier_norm is None:
        e.ref = None
    e._frame(100)
assert e.limit < 99

off = np.linspace(-250, 250, 80)
one = np.ones(80); one[60:63] = 40
both = one.copy(); both[17:20] = 40
assert service.direction(one, off) == 1 and service.direction(one[::-1], off) == -1
assert service.direction(both, off) == 0 and service.direction(np.ones(80), off) == 0
assert service.classify_gesture([0, 1, 1, 1, 0], .3) == "push"
assert service.classify_gesture([1, 1, 1, -1, -1, 0, -1, 1, 1], .5) == "wave"
assert service.classify_gesture([0] * 12, .5) is None

for text, dur, made_up in (("Sampai jumpa di video selanjutnya.", 9, True), ("selamat menikmati", 2, True), ("Allah", 6, True),
                           ("sampai jumpa besok di kantor", 2, False), ("Terima kasih sudah datang ke rumah", 3, False), ("Oke.", 1.8, False)):
    assert transcribe.invented(text, dur) == made_up, text
print("ok")
