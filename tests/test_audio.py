"""The sonar goes on when a sound device or the database is gone for a while."""
import sqlite3
import unittest
from unittest import mock

import support
from support import Done, sound

import engine
import sonar


class Devices(support.WithStore):
    def run_engine(self, *between):
        """Run it until a session is up. `between` is what happens in the pause after each session that failed."""
        steps = list(between)

        def sleep(seconds):
            if seconds != engine.RETRY_S or not steps:
                raise Done
            steps.pop(0)()

        self.engine = engine.Engine(self.store)
        with mock.patch.object(engine.time, "sleep", sleep), mock.patch.object(engine.Engine, "_watch"), self.assertRaises(Done):
            self.engine.run()

    def started(self):
        return bool(self.store.q("SELECT 1 FROM health WHERE msg='audio session started'"))

    def test_a_microphone_that_is_plugged_in_later_is_found(self):
        sound.plugged = sound.listed = [sound.SPEAKER]
        self.run_engine(lambda: setattr(sound, "plugged", [sound.SPEAKER, sound.MIC]))
        self.assertTrue(self.started())
        self.assertEqual(len(self.faults()), 1)
        self.assertIn("input device not found: Microphone (KiiP M9)", self.faults()[0])

    def test_a_missing_device_is_tried_again_and_reported_once(self):
        sound.plugged = sound.listed = []
        self.run_engine(*[lambda: self.assertEqual(self.engine.status["state"], "offline")] * 3)
        self.assertFalse(self.started())
        self.assertEqual(len(self.faults()), 1)

    def test_a_stream_that_does_not_open_leaves_none_open(self):
        for kind in ("in", "out"):
            sound.fails = kind
            self.run_engine(lambda: self.assertEqual(sound.open, []))
        self.assertFalse(self.started())

    def test_the_command_line_tool_closes_its_streams_too(self):
        s = sonar.Sonar(sonar.SPEAKER, sonar.MIC)
        sound.fails = "in"
        with self.assertRaises(RuntimeError):
            s.run(1)
        self.assertEqual(sound.open, [])

    def test_a_database_error_does_not_end_the_session(self):
        e = engine.Engine(self.store)
        with mock.patch.object(self.store, "flush", side_effect=sqlite3.OperationalError("database is locked")):
            e._save()
        self.assertIn("database is locked", self.faults()[0])


if __name__ == "__main__":
    unittest.main()
