"""The tools that are started by hand: the device check and the second look at old events."""
import contextlib
import io
import sys
import unittest
from unittest import mock

import numpy as np

import support
from support import sound

import diagnose
import diagnose_history
import engine
import probe


class Probe(support.Case):
    def test_a_missing_microphone_stops_it_before_anything_is_recorded(self):
        sound.listed = [sound.SPEAKER, ("Webcam mic", 1, 0)]
        with mock.patch.object(sys, "argv", ["probe.py"]), mock.patch.object(probe, "probe") as record, self.assertRaises(SystemExit) as stop:
            probe.main()
        self.assertIn("not found: Microphone", str(stop.exception))
        self.assertIn("one of these: Webcam mic", str(stop.exception))
        record.assert_not_called()

    def test_every_speaker_is_tried_when_none_is_named(self):
        sound.listed = [sound.SPEAKER, sound.MIC, ("Monitor", 0, 2)]
        with mock.patch.object(sys, "argv", ["probe.py"]), mock.patch.object(probe, "probe", return_value={}) as record, \
                mock.patch.object(probe.time, "sleep"), contextlib.redirect_stdout(io.StringIO()):
            probe.main()
        self.assertEqual(record.call_args_list, [mock.call(0, 1), mock.call(2, 1)])

    def test_a_missing_speaker_is_named_and_the_others_are_tried(self):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["probe.py", "Old speaker", sound.SPEAKER[0]]), mock.patch.object(probe, "probe", return_value={}) as record, \
                mock.patch.object(probe.time, "sleep"), contextlib.redirect_stdout(out):
            probe.main()
        self.assertIn("not found: Old speaker", out.getvalue())
        record.assert_called_once_with(0, 1)


class Diagnose(support.WithStore):
    def setUp(self):
        super().setUp()
        self.build()

    def test_an_event_without_a_speed_gets_a_cause(self):
        one_sided = {"mirror": 0.1, "width": 0.3, "shift_hz": 40, "strength_db": 20}
        with mock.patch.object(diagnose, "shape", return_value="one-sided"):
            for speed in (None, 0.2, 2.0):
                ev = {"start": 1.0, "end": 3.0, "speed": speed, "approach": 1, "recede": 1, "range_m": None, "artifact": None}
                self.assertEqual(diagnose.diagnose(ev, one_sided, {})[0], "person-room" if speed == 2.0 else "person-desk")

    def test_a_database_fault_is_not_taken_for_silence(self):
        self.store.db.execute("ALTER TABLE sounds RENAME COLUMN score TO other")
        with self.assertRaises(Exception):
            diagnose.context(self.store, {"start": 1.0, "end": 2.0})

    def test_old_events_are_copied_first_and_then_get_a_cause(self):
        sig = np.zeros((engine.SIG_COLS, 8), np.uint8).tobytes()
        for start in (100.0, 5000.0):
            self.store.event((start, start + 2, 9.0, None, 1, 1, False, None, sig, None, None))
        with mock.patch.multiple(diagnose_history, DATA=self.dir, DB_PATH=self.store.path), contextlib.redirect_stdout(io.StringIO()):
            with mock.patch.object(sys, "argv", ["diagnose_history.py"]):
                diagnose_history.main()
            self.assertEqual(self.store.q("SELECT COUNT(kind) FROM events")[0][0], 0)
            with mock.patch.object(sys, "argv", ["diagnose_history.py", "--apply"]):
                diagnose_history.main()
        self.assertEqual(self.store.q("SELECT COUNT(kind) FROM events")[0][0], 2)
        self.assertEqual(len(list(self.dir.glob("sonar-before-diagnose-*.db"))), 1)


if __name__ == "__main__":
    unittest.main()
