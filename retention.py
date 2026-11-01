"""Keep everything, forever, without the database growing without bound.

  * Full detail (per second / per ping / per 10 s) is kept for RAW_DAYS.
  * Older detail is rolled up into per-minute tables (`*_min`) that are never deleted, then the raw rows go.
  * Events, odd motion, health log, AI notes, speed tests, weather and settings are small and never deleted.
  * A full copy of the database is saved every BACKUP_EVERY_DAYS into data/backups (newest BACKUPS_KEPT kept).
  * The rental leads database (Hermes profile `sewa`) is copied there daily (newest LEADS_KEPT kept).

Runs in its own thread inside service.py, once an hour.
"""
import sqlite3
import threading
import time
from pathlib import Path

RAW_DAYS = 30
BACKUP_EVERY_DAYS, BACKUPS_KEPT = 7, 2
LEADS_KEPT = 14              # daily copies of the rental leads database (see backup_leads)

ROLLUPS = {   # raw table -> (rollup table definition, insert-select over rows older than the cut)
    "samples": ("samples_min(ts INTEGER PRIMARY KEY, n INTEGER, motion_s INTEGER, score REAL, peak REAL, carrier_db REAL)",
                "INSERT OR IGNORE INTO samples_min SELECT ts/60*60, COUNT(*), SUM(motion), AVG(score), MAX(peak), AVG(carrier_db) "
                "FROM samples WHERE ts < ? GROUP BY ts/60"),
    "audio": ("audio_min(ts INTEGER PRIMARY KEY, low REAL, mid REAL, high REAL, mid_peak REAL, high_peak REAL)",
              "INSERT OR IGNORE INTO audio_min SELECT ts/60*60, AVG(low), AVG(mid), AVG(high), MAX(mid_peak), MAX(high_peak) "
              "FROM audio WHERE ts < ? GROUP BY ts/60"),
    "ping": ("ping_min(ts INTEGER, target TEXT, n INTEGER, lost INTEGER, avg REAL, max REAL, PRIMARY KEY(ts, target))",
             "INSERT OR IGNORE INTO ping_min SELECT CAST(ts/60 AS INTEGER)*60, target, COUNT(*), SUM(rtt IS NULL), AVG(rtt), MAX(rtt) "
             "FROM ping WHERE ts < ? GROUP BY CAST(ts/60 AS INTEGER), target"),
    "procs": ("procs_hour(ts INTEGER, name TEXT, cpu REAL, cpu_max REAL, mb REAL, minutes INTEGER, PRIMARY KEY(ts, name))",
              "INSERT OR IGNORE INTO procs_hour SELECT ts/3600*3600, name, AVG(cpu), MAX(cpu), AVG(mb), COUNT(*) "
              "FROM procs WHERE ts < ? GROUP BY ts/3600, name"),
}


def _pc_rollup(cols):
    avgs = ", ".join(f"AVG({c})" for c in cols)
    return (f"pc_min(ts INTEGER PRIMARY KEY, {', '.join(c + ' REAL' for c in cols)})",
            f"INSERT OR IGNORE INTO pc_min SELECT ts/60*60, {avgs} FROM pc WHERE ts < ? GROUP BY ts/60")


class Retention(threading.Thread):
    def __init__(self, store, pc_cols, db_path):
        super().__init__(daemon=True)
        self.store, self.db_path = store, Path(db_path)
        self.rollups = dict(ROLLUPS, pc=_pc_rollup(pc_cols))
        with store.lock:
            for ddl, _ in self.rollups.values():
                store.db.execute(f"CREATE TABLE IF NOT EXISTS {ddl}")

    def run(self):
        time.sleep(300)
        while True:
            try:
                self.roll()
                self.backup()
                self.backup_leads()
            except Exception as e:
                self.store.health("warn", f"retention: {e!r}")
            time.sleep(3600)

    def roll(self):
        # cut on a whole hour so no minute (or hour, for procs) is ever split between raw and rollup
        cut = int(time.time() - RAW_DAYS * 86400) // 3600 * 3600
        moved = {}
        for raw, (_, insert) in self.rollups.items():
            with self.store.lock:
                if not self.store.db.execute(f"SELECT 1 FROM {raw} WHERE ts < ? LIMIT 1", (cut,)).fetchone():
                    continue
                self.store.db.execute("BEGIN")
                self.store.db.execute(insert, (cut,))
                n = self.store.db.execute(f"DELETE FROM {raw} WHERE ts < ?", (cut,)).rowcount
                self.store.db.execute("COMMIT")
            moved[raw] = n
            time.sleep(1)                       # let the sonar and the dashboard in between tables
        if moved:
            self.store.health("info", f"rolled up detail older than {RAW_DAYS} days into per-minute history: {moved}")

    def backup(self):
        folder = self.db_path.parent / "backups"
        folder.mkdir(exist_ok=True)
        old = sorted(folder.glob("sonar-*.db"))
        if old and time.time() - old[-1].stat().st_mtime < BACKUP_EVERY_DAYS * 86400:
            return
        dst_path = folder / f"sonar-{time.strftime('%Y%m%d-%H%M')}.db"
        src = sqlite3.connect(self.db_path, timeout=30)
        dst = sqlite3.connect(dst_path)
        src.backup(dst, pages=2048, sleep=0.05)      # small steps: never blocks the live writers for long
        dst.close(); src.close()
        for f in sorted(folder.glob("sonar-*.db"))[:-BACKUPS_KEPT]:
            f.unlink()
        self.store.health("info", f"weekly backup saved: backups/{dst_path.name} ({dst_path.stat().st_size / 1e6:.0f} MB)")

    def backup_leads(self):
        """The rental leads (Hermes profile `sewa`, managed from the Sewa page) are a few hundred KB and are
        customer conversations, so they get a daily copy here, two weeks kept."""
        import sewa
        if not sewa.DB.exists():
            return
        folder = self.db_path.parent / "backups"
        folder.mkdir(exist_ok=True)
        old = sorted(folder.glob("leads-*.db"))
        if old and time.time() - old[-1].stat().st_mtime < 86400:
            return
        dst_path = folder / f"leads-{time.strftime('%Y%m%d-%H%M')}.db"
        src, dst = sqlite3.connect(sewa.DB, timeout=30), sqlite3.connect(dst_path)
        src.backup(dst)
        dst.close(); src.close()
        for f in sorted(folder.glob("leads-*.db"))[:-LEADS_KEPT]:
            f.unlink()
        self.store.health("info", f"daily leads backup saved: backups/{dst_path.name}")
