"""Mark sonar events that were audio dropouts, not motion. Nothing is deleted.

An event is filed as an artifact (events.artifact) when it is a short spike while the CPU was pinned,
the signature of a dropout under heavy load (see README "Load and false motion"):
  * any time:  real event <= 1.0 s long with whole-PC CPU >= 70% within 12 s of it
  * before the dropout guard existed (2026-10-26 01:51:52 - 03:11:54): every real event. The empty room
    produced 131 events in 80 min there (~1.6/min) against 1-3 per hour before and after; dropouts then came
    from whisper/blender load and from this service's own process scan holding the GIL, so CPU % alone does
    not separate them and no raw audio is kept to judge events one by one.
Test echoes and events outside these rules are left alone. A full copy of the database is
saved first. Usage:  python cleanup_artifacts.py            (dry run, prints what it would mark)
                     python cleanup_artifacts.py --apply
"""
import sqlite3
import sys
import time
from pathlib import Path

DB = Path(__file__).parent / "data" / "sonar.db"
PRE0 = time.mktime((2026, 10, 26, 1, 51, 52, 0, 0, -1))      # whisper-cli started
PRE1 = time.mktime((2026, 10, 26, 3, 11, 54, 0, 0, -1))      # dropout guard + child process scan live
BUSY = 70


def main(apply):
    db = sqlite3.connect(DB, timeout=30)
    rows = db.execute("SELECT id, start, end FROM events WHERE sim=0 AND artifact IS NULL ORDER BY start").fetchall()
    marks = []
    for i, s, e in rows:
        cpu = db.execute("SELECT MAX(cpu_load) FROM pc WHERE ts BETWEEN ? AND ?", (int(s) - 12, int(e) + 12)).fetchone()[0]
        dur = e - s
        if PRE0 <= s < PRE1:
            marks.append((i, s, dur, cpu, "dropout before guard"))
        elif dur <= 1.0 and (cpu or 0) >= BUSY:
            marks.append((i, s, dur, cpu, "cpu-spike"))
    kept = len(rows) - len(marks)
    by = {}
    for m in marks:
        by[m[4]] = by.get(m[4], 0) + 1
    print(f"real events: {len(rows)}  ->  mark as artifact: {len(marks)} {by}  keep: {kept}")
    if not apply:
        print("dry run; add --apply to write")
        return
    backup = DB.with_name(f"sonar-before-cleanup-{time.strftime('%Y%m%d-%H%M%S')}.db")
    dst = sqlite3.connect(backup)
    db.backup(dst)
    dst.close()
    print("backup:", backup)
    db.executemany("UPDATE events SET artifact=? WHERE id=?", [(m[4], m[0]) for m in marks])
    db.execute("INSERT INTO health VALUES (?,?,?)", (time.time(), "info",
               f"cleanup: {len(marks)} past events marked as audio-dropout artifacts (not deleted); backup {backup.name}"))
    db.commit()
    print("done")


if __name__ == "__main__":
    main("--apply" in sys.argv)
