"""The SQLite store everything shares: one connection that writes, behind a lock, and a few that only read."""
import contextlib
import logging
import queue
import sqlite3
import threading
import time
from collections import deque
from pathlib import Path

DATA = Path(__file__).parent / "data"
DB_PATH = DATA / "sonar.db"
READERS = 4                   # read connections shared by the dashboard, notes and alerts
UNSAVED_MAX = 3600            # seconds of samples kept in memory while the database cannot be written
SAME_FAULT_S = 3600           # a warning that repeats is written down once an hour, not on every try

log = logging.getLogger("sonar")


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript("""
                PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;
                CREATE TABLE IF NOT EXISTS samples(ts INTEGER PRIMARY KEY, score REAL, peak REAL, limit_db REAL,
                    carrier_db REAL, motion INTEGER, shift_hz REAL, spec BLOB);
                CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, start REAL, end REAL, peak_db REAL,
                    max_speed REAL, approach_s REAL, recede_s REAL, sim INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS health(ts REAL, level TEXT, msg TEXT);
                CREATE TABLE IF NOT EXISTS audio(ts INTEGER PRIMARY KEY, low REAL, mid REAL, high REAL,
                    mid_peak REAL, high_peak REAL);
                CREATE TABLE IF NOT EXISTS reports(day TEXT PRIMARY KEY, created REAL, model TEXT,
                    input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL, body TEXT);
                CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
                CREATE TABLE IF NOT EXISTS echo(ts REAL PRIMARY KEY, bin_m REAL, prof BLOB);
                CREATE INDEX IF NOT EXISTS ev_start ON events(start);
                -- a report is named scope:key (day, month, all, live); the first releases wrote '2026-10-25' and 'live 2026-10-25 12:30'
                UPDATE OR IGNORE reports SET day = 'live:' || REPLACE(day, 'live ', '') WHERE day NOT LIKE '%:%' OR day LIKE 'live %';
            """)
            for col in ("gesture TEXT", "sig BLOB", "artifact TEXT", "range_m REAL", "kind TEXT", "kind_conf REAL", "kind_why TEXT", "idle_s REAL"):    # added after the first release
                try:
                    self.db.execute(f"ALTER TABLE events ADD COLUMN {col}")
                except sqlite3.OperationalError:
                    pass
            self.db.execute("CREATE INDEX IF NOT EXISTS health_ts ON health(ts)")
        self.pending, self.pending_audio = deque(maxlen=UNSAVED_MAX), deque(maxlen=UNSAVED_MAX)
        # reads get their own connections: a slow dashboard query must never hold the lock the audio loop writes under
        self.path, self.readers = path, queue.LifoQueue()
        for _ in range(READERS):
            self.readers.put(None)
        self.total = None                    # (seconds logged, counted up to ts), see logged_seconds()
        self.warned = {}                     # warning -> when it was last written down, see health()

    @contextlib.contextmanager
    def tx(self):
        """A write that lands as a whole or not at all. A failure rolls back, so the shared connection stays usable."""
        with self.lock:
            self.db.execute("BEGIN")
            try:
                yield self.db
                self.db.execute("COMMIT")
            except BaseException:
                if self.db.in_transaction:           # a full disk ends the transaction by itself
                    self.db.execute("ROLLBACK")
                raise

    def setting(self, k, default=None):
        r = self.q("SELECT v FROM settings WHERE k=?", (k,))
        return r[0][0] if r else default

    def set_setting(self, k, v):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (k, v))

    def sample(self, row):
        self.pending.append(row)

    def audio(self, row):
        self.pending_audio.append(row)

    def flush(self):
        """Save the seconds that are waiting. After a failed write they stay in line for the next try."""
        if not self.pending and not self.pending_audio:
            return
        with self.tx() as db:
            db.executemany("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?,?)", self.pending)
            db.executemany("INSERT OR REPLACE INTO audio VALUES (?,?,?,?,?,?)", self.pending_audio)
        self.pending.clear()
        self.pending_audio.clear()

    def event(self, ev):
        with self.lock:
            cur = self.db.execute("INSERT INTO events(start,end,peak_db,max_speed,approach_s,recede_s,sim,gesture,sig,artifact,range_m) "
                                  "VALUES (?,?,?,?,?,?,?,?,?,?,?)", ev)
            return cur.lastrowid

    def set_kind(self, eid, kind, conf, why, idle, artifact=None):
        with self.lock:
            self.db.execute("UPDATE events SET kind=?, kind_conf=?, kind_why=?, idle_s=COALESCE(?, idle_s), artifact=COALESCE(artifact, ?) WHERE id=?",
                            (kind, conf, why, idle, artifact, eid))

    def echo(self, row):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO echo VALUES (?,?,?)", row)

    def health(self, level, msg):
        """Note something in the log and on the dashboard. Error handlers call this, so it never raises."""
        now = time.time()
        if level == "info":
            self.warned = {}                 # news in between: the same warning after this is a new one
        elif now - self.warned.get(msg, 0) < SAME_FAULT_S:
            return
        else:
            self.warned = {m: t for m, t in self.warned.items() if now - t < SAME_FAULT_S} | {msg: now}
        log.log(logging.WARNING if level != "info" else logging.INFO, msg)
        try:
            with self.lock:
                self.db.execute("INSERT INTO health VALUES (?,?,?)", (now, level, msg))
        except sqlite3.Error as e:
            log.error("could not save that health message: %r", e)

    def q(self, sql, args=()):
        if not sql.lstrip()[:6].upper().startswith(("SELECT", "WITH")):
            with self.lock:
                return self.db.execute(sql, args).fetchall()
        db = self.readers.get()
        try:
            if db is None:
                db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
                db.execute("PRAGMA query_only=1")
            return db.execute(sql, args).fetchall()
        finally:
            self.readers.put(db)

    def close(self):
        self.db.close()
        while not self.readers.empty():
            db = self.readers.get()
            if db:
                db.close()

    def count_logged(self):
        """Seconds logged since the first day, rolled-up history included. The full count reads the whole table
        (~25 s), so it runs once ever; after that only new rows are added and the result is kept in settings."""
        saved = self.setting("logged_seconds")
        if saved:
            n, upto = map(int, saved.split(":"))
        else:
            upto = int(time.time()) - 15                          # rows are flushed every 5 s
            n = (self.q("SELECT COUNT(*) FROM samples WHERE ts<=?", (upto,))[0][0]
                 + (self.q("SELECT SUM(n) FROM samples_min")[0][0] or 0))
        self.total = (n, upto)
        self.set_setting("logged_seconds", f"{n}:{upto}")

    def logged_seconds(self):
        if self.total is None:
            return 0
        n, upto = self.total
        new = int(time.time()) - 15
        if new > upto:
            n += self.q("SELECT COUNT(*) FROM samples WHERE ts>? AND ts<=?", (upto, new))[0][0]
            if new // 3600 != upto // 3600:
                self.set_setting("logged_seconds", f"{n}:{new}")
            self.total = (n, new)
        return n
