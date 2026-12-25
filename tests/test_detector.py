"""What counts as motion, which way it goes and which gesture it is."""
import unittest

import numpy as np

import support  # noqa: F401

import engine


class Detector(support.WithStore):
    def setUp(self):
        super().setUp()
        self.rng = np.random.default_rng(1)

    def test_the_limit_sits_above_a_quiet_room_and_fidgeting_does_not_raise_it(self):
        quiet = 3.4 + 1.3 * self.rng.standard_normal(2800)
        moving = np.r_[quiet, 3.4 + 15 * self.rng.random(1400)]           # someone fidgeting for a third of the time
        self.assertTrue(8 < engine.motion_limit(quiet) < 11.5)
        self.assertLess(engine.motion_limit(moving), np.median(moving) + engine.LIMIT_MAX_DB + 0.01)

    def test_the_limit_keeps_following_the_room(self):
        """It froze at frame 2800, when the list of scores was full, until 2026-12-24."""
        e = engine.Engine(self.store)
        self.assertTrue(e.score_hist.maxlen % 200, "the old check could never be true with this length")
        t, carrier = np.arange(engine.NFFT) / engine.SR, 0.1
        e.ref, e.view_ref = np.full(int(e.side.sum()), 1e-6), np.full(int(e.view.sum()), 1e-6)
        e.learn = [(e.ref, e.view_ref, 0.0)] * 20
        e.score_hist.extend([30.0] * e.score_hist.maxlen)
        e.limit = 99.0
        for _ in range(engine.LIMIT_EVERY + 5):
            e.ring.extend((carrier * np.sin(2 * np.pi * engine.CARRIER * t) + 1e-4 * self.rng.standard_normal(len(t))).tolist())
            if e.carrier_norm is None:
                e.ref = None
            e._frame(100)
        self.assertLess(e.limit, 99)

    def test_direction_needs_one_side_to_stand_out(self):
        off = np.linspace(-250, 250, 80)
        one = np.ones(80)
        one[60:63] = 40
        both = one.copy()
        both[17:20] = 40
        self.assertEqual(engine.direction(one, off), 1)
        self.assertEqual(engine.direction(one[::-1], off), -1)
        self.assertEqual(engine.direction(both, off), 0)
        self.assertEqual(engine.direction(np.ones(80), off), 0)

    def test_gestures(self):
        self.assertEqual(engine.classify_gesture([0, 1, 1, 1, 0], .3), "push")
        self.assertEqual(engine.classify_gesture([1, 1, 1, -1, -1, 0, -1, 1, 1], .5), "wave")
        self.assertIsNone(engine.classify_gesture([0] * 12, .5))


if __name__ == "__main__":
    unittest.main()
