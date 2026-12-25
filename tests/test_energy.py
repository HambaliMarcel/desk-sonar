"""Energy is money on the screen: what counts as on, and that a day, a month and all time add up to the same total."""
import time
import unittest

from support import WithStore, mock

import patterns
import pcmon
import retention

DAY = 86400


def midnight(days_ago):
    lt = time.localtime()
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday - days_ago, 0, 0, 0, 0, 0, -1))


class Energy(WithStore):
    def log(self, t0, seconds, watts, every=10):
        """One reading every 10 s, from t0 up to and including t0 + seconds."""
        rows = [(int(t0) + s, watts) for s in range(0, seconds + 1, every)]
        with self.store.tx() as db:
            db.executemany("INSERT OR REPLACE INTO pc(ts, wall_w) VALUES (?,?)", rows)

    def heard(self, t0, seconds):
        """Sonar seconds, so that the notes know the service ran that day."""
        with self.store.tx() as db:
            db.executemany("INSERT INTO samples(ts, motion) VALUES (?,0)", [(int(t0) + s,) for s in range(seconds)])

    def energy(self, t0, t1):
        return pcmon._kwh(self.store, t0, t1)

    def roll(self):
        with mock.patch.object(time, "sleep"):
            self.retention.roll()


class WhatCounts(Energy):
    def setUp(self):
        super().setUp()
        self.build()
        self.t0 = midnight(1)

    def test_one_hour_at_100_watts_is_a_tenth_of_a_kwh(self):
        self.log(self.t0, 3600, 100)
        kwh, peak, seconds = self.energy(self.t0, self.t0 + DAY)
        self.assertAlmostEqual(kwh, 0.1, 9)
        self.assertEqual((peak, seconds), (100, 3600))

    def test_a_gap_counts_as_off(self):
        self.log(self.t0, 600, 100)
        self.log(self.t0 + 7200, 600, 100)
        kwh, _, seconds = self.energy(self.t0, self.t0 + DAY)
        self.assertEqual(seconds, 1200)
        self.assertAlmostEqual(kwh, 100 * 1200 / 3.6e6, 9)

    def test_time_without_a_wattage_counts_as_off(self):
        self.log(self.t0, 600, 100)
        self.log(self.t0 + 100, 200, None)
        self.assertEqual(self.energy(self.t0, self.t0 + DAY)[2], 90 + 290)

    def test_one_missed_reading_is_not_a_gap(self):
        self.log(self.t0, 600, 100)
        self.store.q("DELETE FROM pc WHERE ts=?", (int(self.t0) + 300,))
        self.assertEqual(self.energy(self.t0, self.t0 + DAY)[2], 600)

    def test_nothing_logged_is_zero(self):
        self.assertEqual(self.energy(self.t0, self.t0 + DAY), (0, 0, 0))


class Totals(Energy):
    def test_days_add_up_to_any_longer_period(self):
        self.build()
        t0 = midnight(4)
        for day, watts in enumerate((80, 120, 95)):
            self.log(t0 + day * DAY + 20 * 3600, 8 * 3600, watts)            # evening until 4 in the morning
        days = [self.energy(t0 + d * DAY, t0 + (d + 1) * DAY) for d in range(4)]
        whole = self.energy(t0, t0 + 4 * DAY)
        self.assertAlmostEqual(sum(d[0] for d in days), whole[0], 9)
        self.assertEqual(sum(d[2] for d in days), whole[2])
        self.assertEqual(whole[2], 3 * 8 * 3600)

    def test_a_day_costs_the_same_after_its_readings_became_minutes(self):
        self.build()
        t0 = midnight(40)
        self.log(t0 + 3600, 3 * 3600 + 25, 90)
        self.log(t0 + 9 * 3600 + 17, 7000, 140)
        self.log(midnight(2), 3600, 110)
        before = self.energy(t0, t0 + DAY), self.energy(t0, time.time())
        self.roll()
        self.assertEqual(self.store.q("SELECT COUNT(*) FROM pc WHERE ts<?", (int(t0 + DAY),))[0][0], 0)
        after = self.energy(t0, t0 + DAY), self.energy(t0, time.time())
        for (kwh, peak, seconds), (kwh2, peak2, seconds2) in zip(before, after):
            self.assertAlmostEqual(kwh, kwh2, 9)
            self.assertEqual((peak, seconds), (peak2, seconds2))

    def test_a_day_that_is_half_minutes_and_half_readings(self):
        self.build()
        with mock.patch.object(retention, "RAW_DAYS", 0.5):                  # cut in the middle of the last day
            t0 = time.time() // 3600 * 3600 - 20 * 3600
            self.log(t0, 20 * 3600, 100)
            before = self.energy(t0, t0 + DAY)
            self.roll()
        self.assertTrue(self.store.q("SELECT 1 FROM pc LIMIT 1") and self.store.q("SELECT 1 FROM pc_min LIMIT 1"))
        after = self.energy(t0, t0 + DAY)
        self.assertAlmostEqual(before[0], after[0], 9)
        self.assertEqual(before[1:], after[1:])

    def test_minutes_from_before_this_version_count_in_full(self):
        cols = ", ".join(c + " REAL" for c in pcmon.COLS)
        self.store.q(f"CREATE TABLE pc_min(ts INTEGER PRIMARY KEY, {cols})")
        t0 = midnight(50)
        for minute in range(60):
            self.store.q("INSERT INTO pc_min(ts, wall_w) VALUES (?,?)", (int(t0) + minute * 60, 100 if minute < 30 else None))
        self.build()
        kwh, _, seconds = self.energy(t0, t0 + DAY)
        self.assertAlmostEqual(kwh, 0.05, 9)
        self.assertEqual(seconds, 1800)

    def test_every_month_is_listed_and_together_they_are_the_total(self):
        self.build()
        with mock.patch.object(time, "localtime", side_effect=time.localtime) as clock:
            real, now = clock.side_effect, time.mktime((2026, 2, 10, 12, 0, 0, 0, 0, -1))
            clock.side_effect = lambda t=None: real(now if t is None else t)
            for month, day, watts in ((11, 30, 100), (13, 31, 50), (14, 9, 200)):          # November, January, February
                self.log(time.mktime((2025, month, day, 23, 0, 0, 0, 0, -1)), 7200, watts)  # two of them run past midnight
            rows = pcmon.months(self.store)
        self.assertEqual([(m["year"], m["month"]) for m in rows], [(2026, 2), (2026, 1), (2025, 12), (2025, 11)])
        self.assertEqual([round(m["kwh"], 3) for m in rows], [0.45, 0.05, 0.1, 0.1])
        self.assertAlmostEqual(sum(m["kwh"] for m in rows), self.energy(0, now)[0], 9)
        self.assertEqual(rows[2]["peak_w"], 100)

    def test_no_readings_no_months(self):
        self.build()
        self.assertEqual(pcmon.months(self.store), [])

    def test_the_notes_agree_with_each_other_across_the_roll(self):
        self.build()
        for ago in (45, 44, 20, 1):
            self.log(midnight(ago) + 8 * 3600, 3600, 100)
            self.heard(midnight(ago) + 8 * 3600, 60)
        self.roll()
        d = patterns.all_digest(self.store)
        self.assertEqual(d["total_energy"]["kwh"], 0.4)
        self.assertAlmostEqual(sum(m["energy"]["kwh"] for m in d["months"]), 0.4, 3)
        self.assertEqual([x["rp"] for x in d["days"]], [135] * 4)             # 0.1 kWh at Rp1352, four days, old ones included
        self.assertEqual(d["records"]["max_wall_w"], 100)


if __name__ == "__main__":
    unittest.main()
