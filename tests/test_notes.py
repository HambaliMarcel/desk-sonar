"""The written notes cost money: when one is due, that nothing is paid twice, and that they count both halves of the data."""
import sys
import time
import unittest
from unittest import mock

import support
from support import Note

import analysis
import patterns
import retention


def at(day, hour=6, minute=30):
    return time.mktime(time.strptime(f"{day} {hour:02d}:{minute:02d}", "%Y-%m-%d %H:%M"))


class Notes(support.WithStore):
    def setUp(self):
        super().setUp()
        self.build()
        self.model = Note()
        for p in (mock.patch.dict(sys.modules, anthropic=self.model), mock.patch.dict("os.environ", DESK_SONAR_ANTHROPIC_KEY="test")):
            p.start()
            self.addCleanup(p.stop)

    def heard(self, day, hour=12):
        t = int(at(day, hour))
        with self.store.tx() as db:
            db.executemany("INSERT INTO samples(ts, motion) VALUES (?,0)", [(t + i,) for i in range(600)])

    def written(self, label, when):
        self.store.q("INSERT INTO reports(day, created, body) VALUES (?,?,'{}')", (label, when))


class Due(Notes):
    """2026-03-02 is a Monday."""
    def due(self, now):
        return patterns.due(self.store, now)

    def test_nothing_before_six(self):
        self.heard("2026-03-01")
        self.assertEqual(self.due(at("2026-03-02", 5, 59)), [])

    def test_a_day_is_written_once_whoever_wrote_it(self):
        self.heard("2026-03-03")
        now = at("2026-03-04")
        self.assertIn(("day", "2026-03-03"), self.due(now))
        self.written("day:2026-03-03", at("2026-03-03", 20))                                    # by hand, that evening
        self.assertNotIn(("day", "2026-03-03"), self.due(now))

    def test_a_note_about_the_last_hours_is_not_the_note_of_the_day(self):
        self.heard("2026-03-03")
        self.written("live:2026-03-03 20:00", at("2026-03-03", 20))
        self.assertIn(("day", "2026-03-03"), self.due(at("2026-03-04")))

    def test_a_day_without_data_has_no_note(self):
        self.assertEqual([scope for scope, _ in self.due(at("2026-03-04"))], ["month", "all"])

    def test_on_the_first_the_month_that_ended_is_written(self):
        self.assertIn(("month", "2026-02"), self.due(at("2026-03-01")))
        self.assertIn(("month", "2026-03"), self.due(at("2026-03-02")))

    def test_the_month_so_far_is_written_once_a_day(self):
        self.written("month:2026-03", at("2026-03-04"))
        self.assertNotIn(("month", "2026-03"), self.due(at("2026-03-04", 23)))
        self.assertIn(("month", "2026-03"), self.due(at("2026-03-05")))

    def test_all_time_is_written_on_monday(self):
        self.written("all:2026-03-02", at("2026-03-02"))
        for day, due in (("2026-03-02", False), ("2026-03-05", False), ("2026-03-08", False), ("2026-03-09", True)):
            self.assertEqual(("all", day) in self.due(at(day, 7)), due, day)


class Writing(Notes):
    def test_one_note_that_fails_does_not_hold_up_the_others(self):
        self.heard("2026-03-03")
        with mock.patch.object(patterns, "day_digest", side_effect=RuntimeError("broken")):
            patterns.write_due(self.store, at("2026-03-04"))
        self.assertEqual(self.faults(), ["day note failed: RuntimeError('broken')"])
        self.assertEqual(len(self.model.sent), 2)
        labels = {day for day, in self.store.q("SELECT day FROM reports")}
        self.assertIn("month:2026-03", labels)

    def test_without_a_key_nothing_is_counted_or_reported(self):
        self.heard("2026-03-03")
        with mock.patch.object(analysis, "api_key", return_value=None), mock.patch.object(patterns, "day_digest") as count:
            patterns.write_due(self.store, at("2026-03-04"))
            self.assertIn("no API key", patterns.write_note(self.store, "day", "2026-03-03")["skipped"])
            self.assertIn("no API key", self.pulse.tick(0, 600)["skipped"])
        count.assert_not_called()
        self.assertEqual((self.faults(), self.model.sent), ([], []))

    def test_the_cap_also_stops_a_live_note_that_was_asked_for(self):
        now = time.time()
        self.assertEqual(self.pulse.tick(now - 600, now, force=True)["headline"], "ok")
        self.store.set_setting("pulse_cap_idr", "0")
        self.assertIn("daily cap", self.pulse.tick(now - 600, now, force=True)["skipped"])
        self.assertEqual(len(self.model.sent), 1)


class Counting(Notes):
    def ping(self, t0, minutes, rtt):
        with self.store.tx() as db:
            db.executemany("INSERT INTO ping VALUES (?,'1.1.1.1',?)", [(t0 + i * 5, rtt) for i in range(minutes * 12)])

    def test_an_outage_that_is_still_going_on_is_counted(self):
        t0 = at("2026-03-03", 12)
        self.ping(t0, 5, 9.0)
        self.ping(t0 + 300, 10, None)
        self.assertEqual([o["from"] for o in patterns._outages(self.store, t0, t0 + 900)], [patterns._hm(t0 + 300)])
        self.assertAlmostEqual(patterns._outages(self.store, t0, t0 + 900)[0]["min"], 10, delta=0.2)

    def test_the_numbers_stay_the_same_when_half_the_readings_became_minutes(self):
        t0 = int(time.time() - retention.RAW_DAYS * 86400) // 3600 * 3600 - 1800          # half an hour on each side of the cut
        with self.store.tx() as db:
            db.executemany("INSERT INTO pc(ts, cpu_load, wall_w) VALUES (?,?,100)", [(t0 + i, 10 if i < 1800 else 40) for i in range(0, 3600, 10)])
            db.executemany("INSERT INTO audio(ts, low, mid, high, mid_peak, high_peak) VALUES (?,?,-50,-60,-40,-50)",
                           [(t0 + i, -30 if i < 1800 else -40) for i in range(3600)])
        self.ping(t0, 30, 10.0)
        self.ping(t0 + 1800, 30, 30.0)

        def numbers():
            pc, net, sound = (f(self.store, t0, t0 + 3600) for f in (patterns._pc_slice, patterns._net_slice, patterns._sound_slice))
            return pc["cpu_load"], pc["wall_w"], net["ping_ms"], net["loss_pct"], sound["low"], sound["mid"]
        before = numbers()
        with mock.patch.object(time, "sleep"):
            self.retention.roll()
        self.assertEqual(self.store.q("SELECT (SELECT COUNT(*) FROM pc_min), (SELECT COUNT(*) FROM pc)"), [(30, 180)])
        for old, new in zip(before, numbers()):
            self.assertAlmostEqual(old, new, delta=0.2)


if __name__ == "__main__":
    unittest.main()
