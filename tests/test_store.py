"""The database keeps working after a write that failed."""
import sqlite3
import time
import unittest
from contextlib import closing
from unittest import mock

import support

import sewa
from store import Store


class Writes(support.WithStore):
    def test_a_failed_write_leaves_nothing_behind_and_the_next_one_works(self):
        with self.assertRaises(ZeroDivisionError), self.store.tx() as db:
            db.execute("INSERT INTO settings VALUES ('a', '1')")
            1 / 0
        self.assertIsNone(self.store.setting("a"))
        self.store.set_setting("a", "2")
        self.assertEqual(self.store.setting("a"), "2")

    def test_seconds_wait_in_memory_until_they_can_be_saved(self):
        self.store.sample((100, 1, 2, 3, 4, 0, None, None))
        self.store.audio((100, -50, -50, -50, -40, -40))
        self.store.q("ALTER TABLE audio RENAME TO gone")
        for _ in range(2):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.flush()
        self.assertEqual(self.store.q("SELECT COUNT(*) FROM samples")[0][0], 0)
        self.store.q("ALTER TABLE gone RENAME TO audio")
        self.store.flush()
        self.assertEqual(self.store.q("SELECT (SELECT COUNT(*) FROM samples), (SELECT COUNT(*) FROM audio)"), [(1, 1)])
        self.assertFalse(self.store.pending or self.store.pending_audio)

    def test_a_failed_roll_up_loses_no_readings(self):
        self.build()
        self.store.q("INSERT INTO ping VALUES (?, 'router', 1.5)", (time.time() - 40 * 86400,))
        self.store.q("CREATE TRIGGER full BEFORE DELETE ON ping BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        with mock.patch.object(time, "sleep"):
            with self.assertRaises(sqlite3.Error):
                self.retention.roll()
            self.assertEqual(self.store.q("SELECT (SELECT COUNT(*) FROM ping), (SELECT COUNT(*) FROM ping_min)"), [(1, 0)])
            self.store.q("DROP TRIGGER full")
            self.retention.roll()
        self.assertEqual(self.store.q("SELECT (SELECT COUNT(*) FROM ping), (SELECT COUNT(*) FROM ping_min)"), [(0, 1)])


class Backups(support.WithStore):
    def test_a_copy_that_failed_does_not_count_as_one(self):
        self.build()
        sewa.DB.write_text("this is not a database")
        with self.assertRaises(sqlite3.DatabaseError):
            self.retention.backup_leads()
        sewa.DB.unlink()
        with sewa._db():
            pass
        for _ in range(2):                          # the second one has nothing to do
            self.retention.backup_leads()
        copy, = (self.dir / "backups").glob("leads-*.db")
        with closing(sqlite3.connect(copy)) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM leads").fetchone(), (0,))

    def test_the_database_is_copied_once_a_week(self):
        self.build()
        self.store.set_setting("a", "1")
        for _ in range(2):
            self.retention.backup()
        copy, = (self.dir / "backups").iterdir()
        with closing(sqlite3.connect(copy)) as c:
            self.assertEqual(c.execute("SELECT v FROM settings WHERE k='a'").fetchone(), ("1",))


class Health(support.WithStore):
    def count(self):
        return self.store.q("SELECT COUNT(*) FROM health")[0][0]

    def test_a_warning_that_repeats_is_kept_once_an_hour(self):
        for _ in range(5):
            self.store.health("warn", "tailscale is not there")
        self.assertEqual(self.count(), 1)
        self.store.health("warn", "something else")
        self.assertEqual(self.count(), 2)
        with mock.patch.object(time, "time", return_value=time.time() + 3601):
            self.store.health("warn", "tailscale is not there")
        self.assertEqual(self.count(), 3)

    def test_it_is_news_again_after_a_recovery(self):
        for level, msg in (("warn", "sensors gone"), ("info", "sensors back"), ("warn", "sensors gone")):
            self.store.health(level, msg)
        self.assertEqual(self.count(), 3)

    def test_it_never_raises(self):
        with mock.patch.object(self.store, "db", mock.Mock(execute=mock.Mock(side_effect=sqlite3.OperationalError("disk full")))):
            self.store.health("error", "no space")


class Upgrade(support.Case):
    def test_reports_from_the_first_releases_get_the_new_names(self):
        old = Store(self.dir / "sonar.db")
        for name in ("2026-10-25", "live 2026-10-26 13:21", "day:2026-11-02", "month:2026-11", "all:2026-11-02"):
            old.q("INSERT INTO reports(day) VALUES (?)", (name,))
        old.close()
        names = [r[0] for r in self.new_store().q("SELECT day FROM reports ORDER BY rowid")]
        self.assertEqual(names, ["live:2026-10-25", "live:2026-10-26 13:21", "day:2026-11-02", "month:2026-11", "all:2026-11-02"])


if __name__ == "__main__":
    unittest.main()
