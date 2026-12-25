"""The "Sewa" page: managing the WhatsApp rental admin from the Uranium dashboard.

The admin itself runs in Hermes (profile `sewa`, plugin `sewa-leads`); this module only reads and edits that plugin's
leads.db and sends the owner's own messages through the same local WhatsApp bridge. Whatever is set here (stage,
take-over, per-lead and general instructions, admin on/off) the plugin reads on the prospect's next message.
The unit, the owners and the bot's number are in sewa.json beside leads.db (hermes/profiles/sewa/sewa.example.json).
"""
import datetime as dt
import json
import os
import sqlite3
import time
import urllib.request
from contextlib import closing, contextmanager
from pathlib import Path

import analysis
import costpage

HERMES = Path(os.path.expandvars(r"%LOCALAPPDATA%\hermes"))
DB, SETTINGS = HERMES / "profiles/sewa/leads.db", HERMES / "profiles/sewa/sewa.json"
BRIDGE = "http://127.0.0.1:3000/send"
TOKEN = HERMES / "platforms/whatsapp/session/.bridge-token"
STAGES = ("cold", "warm", "hot")
STATUSES = {"active": "dikembalikan ke admin", "paused": "diambil alih pemilik (admin diam)", "won": "ditandai DEAL",
            "lost": "ditandai batal", "blocked": "diblokir manual (tidak dibalas, tanpa biaya AI)"}


@contextmanager
def _db():
    """The plugin's database: saves at the end, takes everything back on an error, always closes."""
    with closing(sqlite3.connect(DB, timeout=20)) as c:
        if "hidden" not in _lead_columns(c):          # the newest column: with it, everything is there
            _make_tables(c)
        with c:
            yield c


def _lead_columns(c):
    return {r[1] for r in c.execute("PRAGMA table_info(leads)")}


def _make_tables(c):
    """The tables the plugin makes too, so the page works before the first chat. IMMEDIATE: the plugin has to wait, else
    both add the same column."""
    c.executescript("""
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS leads(jid TEXT PRIMARY KEY, phone TEXT, name TEXT, first_ts REAL, last_in_ts REAL,
            last_out_ts REAL, stage TEXT DEFAULT 'cold', stage_ts REAL, reported TEXT DEFAULT '', followup_ts REAL,
            info TEXT, summary TEXT, cost_usd REAL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS msgs(jid TEXT, ts REAL, role TEXT, text TEXT);
        CREATE TABLE IF NOT EXISTS sent(ts REAL, jid TEXT, kind TEXT, ok INTEGER, err TEXT);
        CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS trail(ts REAL, jid TEXT, who TEXT, what TEXT);
        CREATE TABLE IF NOT EXISTS bookings(id INTEGER PRIMARY KEY, start TEXT, end TEXT, source TEXT, name TEXT,
            note TEXT, jid TEXT, created REAL);
    """)
    have = _lead_columns(c)
    for col, ddl in (("status", "TEXT DEFAULT 'active'"), ("note", "TEXT"), ("instruction", "TEXT"), ("stage_lock", "INTEGER DEFAULT 0"),
                     ("strikes", "INTEGER DEFAULT 0"), ("blocked_until", "REAL"), ("flag_reason", "TEXT"), ("abuse_report_ts", "REAL"),
                     ("hidden", "INTEGER DEFAULT 0")):          # archived: kept in the database, not shown on the page
        if col not in have:
            c.execute(f"ALTER TABLE leads ADD COLUMN {col} {ddl}")
    c.commit()


def _setting(c, k, default=""):
    r = c.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return r[0] if r and r[0] is not None else default


def _trail(c, jid, what):
    c.execute("INSERT INTO trail VALUES (?,?,?,?)", (time.time(), jid, "Pemilik", what))


def _known(c, body):
    """The lead a page asks about, None when there is no such lead."""
    jid = str(body.get("jid") or "")
    return jid if c.execute("SELECT 1 FROM leads WHERE jid=?", (jid,)).fetchone() else None


def _text(body, key, most):
    return str(body.get(key) or "")[:most]            # null is an empty text


def _unit():
    try:
        saved = json.loads(SETTINGS.read_text(encoding="utf-8"))
        unit = dict(saved.get("unit") or {}, bot=saved.get("bot"))
    except (OSError, ValueError, AttributeError):
        unit = {"name": "sewa.json belum diisi"}
    return {k: str(unit.get(k) or "") for k in ("name", "where", "price", "listing", "bot")}


def revision():
    """Changes whenever anything the Sewa page shows changes: a message, an event, a lead's stage/status/summary, a
    setting or a booking. The page polls this (a few bytes) and only reloads the full data when it moves."""
    with _db() as c:
        r = c.execute("SELECT (SELECT COALESCE(MAX(rowid),0) FROM msgs), (SELECT COALESCE(MAX(rowid),0) FROM trail), "
                      "(SELECT COUNT(*) || ':' || COALESCE(SUM(LENGTH(COALESCE(summary,'')) + LENGTH(COALESCE(status,'')) "
                      "+ LENGTH(COALESCE(stage,'')) + LENGTH(COALESCE(note,'')) + LENGTH(COALESCE(instruction,''))),0) "
                      "|| ':' || COALESCE(SUM(cost_usd),0) || ':' || COALESCE(SUM(hidden),0) FROM leads), "
                      "(SELECT COALESCE(GROUP_CONCAT(v, '|'),'') FROM settings), "
                      "(SELECT COUNT(*) || ':' || COALESCE(MAX(id),0) FROM bookings)").fetchone()
    return "-".join(str(x) for x in r)


def overview():
    rev = revision()                 # before the data: a change in between then shows up at the next poll
    with _db() as c:
        rows = c.execute("SELECT l.jid, phone, name, stage, COALESCE(status,'active'), first_ts, last_in_ts, last_out_ts, reported, "
                         "followup_ts, summary, info, note, instruction, cost_usd, "
                         "(SELECT text FROM msgs m WHERE m.jid=l.jid ORDER BY ts DESC LIMIT 1), "
                         "(SELECT role FROM msgs m WHERE m.jid=l.jid ORDER BY ts DESC LIMIT 1), "
                         "(SELECT COUNT(*) FROM msgs m WHERE m.jid=l.jid), COALESCE(stage_lock,0), COALESCE(strikes,0), "
                         "blocked_until, flag_reason FROM leads l WHERE COALESCE(hidden,0)=0 "
                         "ORDER BY COALESCE(last_in_ts, first_ts) DESC").fetchall()
        settings = {"instruction": _setting(c, "instruction"), "bot_on": _setting(c, "bot_on", "1") == "1"}
        sent = c.execute("SELECT kind, COUNT(*), SUM(ok) FROM sent GROUP BY kind").fetchall()
        trail = c.execute("SELECT t.ts, t.jid, t.who, t.what, l.name, l.phone FROM trail t LEFT JOIN leads l ON l.jid=t.jid "
                          "WHERE COALESCE(l.hidden,0)=0 ORDER BY t.ts DESC LIMIT 60").fetchall()
        bookings = c.execute("SELECT id, start, end, source, name, note, jid FROM bookings WHERE end>=? ORDER BY start",
                             (time.strftime("%Y-%m-%d", time.localtime(time.time() - 30 * 86400)),)).fetchall()
    keys = ("jid", "phone", "name", "stage", "status", "first_ts", "last_in_ts", "last_out_ts", "reported", "followup_ts",
            "summary", "info", "note", "instruction", "cost_usd", "last_text", "last_role", "n_msgs", "stage_lock",
            "strikes", "blocked_until", "flag_reason")
    leads = []
    for r in rows:
        d = dict(zip(keys, r))
        d["info"] = json.loads(d["info"]) if d["info"] else {}
        d["last_text"] = " ".join((d["last_text"] or "").split())[:160]   # the list shows one line anyway
        d["waiting"] = d["last_role"] == "prospect"            # their message is the newest: someone owes a reply
        if d["status"] == "blocked" and d["blocked_until"] and d["blocked_until"] < time.time():
            d["status"] = "active"                             # the 24 h block ran out; the plugin clears it on their next message
        leads.append(d)
    rate = ((costpage.last() or {}).get("fx") or {}).get("rate") or analysis.IDR_PER_USD      # the Cost page's rate
    return {"unit": _unit(), "settings": settings, "leads": leads, "now": time.time(), "rev": rev,
            "bookings": [dict(zip(("id", "start", "end", "source", "name", "note", "jid"), b)) for b in bookings],
            "sent": {k: {"n": n, "ok": ok or 0} for k, n, ok in sent},
            "cost_idr": round(sum(l["cost_usd"] or 0 for l in leads) * rate),
            "trail": [{"ts": t, "jid": j, "who": w, "what": x, "name": n, "phone": p} for t, j, w, x, n, p in trail]}


def lead(jid):
    with _db() as c:
        if not c.execute("SELECT 1 FROM leads WHERE jid=?", (jid,)).fetchone():
            return None
        msgs = c.execute("SELECT ts, role, text FROM msgs WHERE jid=? ORDER BY ts", (jid,)).fetchall()
        trail = c.execute("SELECT ts, who, what FROM trail WHERE jid=? ORDER BY ts", (jid,)).fetchall()
        sent = c.execute("SELECT ts, kind, ok, err FROM sent WHERE jid=? ORDER BY ts", (jid,)).fetchall()
    return {"msgs": [{"ts": t, "role": r, "text": x} for t, r, x in msgs],
            "trail": [{"ts": t, "who": w, "what": x} for t, w, x in trail],
            "sent": [{"ts": t, "kind": k, "ok": bool(o), "err": e} for t, k, o, e in sent]}


def save_settings(body):
    if "bot_on" in body and not isinstance(body["bot_on"], bool):       # the text "false" must not switch the admin on
        return None
    with _db() as c:
        if "instruction" in body:
            text = _text(body, "instruction", 1500).strip()
            c.execute("INSERT OR REPLACE INTO settings VALUES ('instruction', ?)", (text,))
            _trail(c, "", "arahan umum diubah: " + (text[:160] or "(dikosongkan)"))
        if "bot_on" in body:
            c.execute("INSERT OR REPLACE INTO settings VALUES ('bot_on', ?)", ("1" if body["bot_on"] else "0",))
            _trail(c, "", f"admin otomatis {'dinyalakan' if body['bot_on'] else 'dimatikan'}")
    return {"ok": True}


def update_lead(body):
    stage, status = str(body.get("stage")), str(body.get("status"))
    note, instr = _text(body, "note", 2000), _text(body, "instruction", 1000).strip()
    with _db() as c:
        jid = _known(c, body)
        if jid is None:
            return None
        old_note, old_instr = c.execute("SELECT COALESCE(note,''), COALESCE(instruction,'') FROM leads WHERE jid=?", (jid,)).fetchone()
        if stage in STAGES:
            c.execute("UPDATE leads SET stage=?, stage_ts=?, stage_lock=1 WHERE jid=?", (stage, time.time(), jid))
            _trail(c, jid, f"tahap diubah manual ke {stage.upper()} (AI tidak mengubahnya lagi)")
        if status in STATUSES:
            c.execute("UPDATE leads SET status=? WHERE jid=?", (status, jid))
            if status == "blocked":                  # a manual block has no end; the guard's own blocks last 24 h
                c.execute("UPDATE leads SET blocked_until=NULL WHERE jid=?", (jid,))
            elif status == "active":                 # unblocking also forgives the strikes
                c.execute("UPDATE leads SET strikes=0, blocked_until=NULL WHERE jid=?", (jid,))
            _trail(c, jid, STATUSES[status])
        if "note" in body and note != old_note:
            c.execute("UPDATE leads SET note=? WHERE jid=?", (note, jid))
            _trail(c, jid, "catatan diubah")
        if "instruction" in body and instr != old_instr:
            c.execute("UPDATE leads SET instruction=? WHERE jid=?", (instr, jid))
            _trail(c, jid, "arahan untuk chat ini: " + (instr[:160] or "(dikosongkan)"))
        if "name" in body:
            c.execute("UPDATE leads SET name=? WHERE jid=?", (_text(body, "name", 80), jid))
    return {"ok": True}


def booking(body):
    """Add or remove a booked stay. The admin reads these (dates only) to tell prospects what is taken."""
    with _db() as c:
        if body.get("action") == "delete":
            which = (str(body.get("id")),)
            r = c.execute("SELECT start, end, source FROM bookings WHERE id=?", which).fetchone()
            if not r:
                return None
            c.execute("DELETE FROM bookings WHERE id=?", which)
            _trail(c, "", f"booking {r[0]} s/d {r[1]} ({r[2]}) dihapus")
            return {"ok": True}
        try:
            s, e = dt.date.fromisoformat(str(body.get("start"))), dt.date.fromisoformat(str(body.get("end")))
        except ValueError:
            return None
        if e < s:
            return None
        src, jid = _text(body, "source", 30) or "lain", _known(c, body)
        clash = c.execute("SELECT start, end, source FROM bookings WHERE start<? AND end>?", (e.isoformat(), s.isoformat())).fetchall()
        c.execute("INSERT INTO bookings(start, end, source, name, note, jid, created) VALUES (?,?,?,?,?,?,?)",
                  (s.isoformat(), e.isoformat(), src, _text(body, "name", 80), _text(body, "note", 300), jid, time.time()))
        _trail(c, jid or "", f"booking {s} s/d {e} dicatat ({src})")
    return {"ok": True, "clash": [f"{a} s/d {b} ({x})" for a, b, x in clash]}


def _headers():
    """The bridge answers 401 without its token; read on every send, a new bridge session writes a new one."""
    return {"Content-Type": "application/json", "Authorization": "Bearer " + TOKEN.read_text(encoding="utf-8").strip()}


def send_owner(body):
    """The owner writes to the prospect from the page; it goes out from the bot number like the admin's replies."""
    text = str(body.get("text") or "").strip()
    with _db() as c:
        jid = _known(c, body)
    if jid is None or not text or len(text) > 3000:
        return None
    ok, err = False, None
    try:
        req = urllib.request.Request(BRIDGE, json.dumps({"chatId": jid, "message": text}).encode(), _headers())
        r = json.loads(urllib.request.urlopen(req, timeout=30).read() or b"{}")
        ok, err = bool(r.get("success", True)) and not r.get("error"), r.get("error")
    except Exception as e:
        err = repr(e)[:200]
    with _db() as c:
        c.execute("INSERT INTO sent VALUES (?,?,?,?,?)", (time.time(), jid, "owner", int(ok), err))
        if ok:
            c.execute("INSERT INTO msgs VALUES (?,?,?,?)", (jid, time.time(), "owner", text))
            _trail(c, jid, "kirim pesan dari halaman Sewa")
    return {"ok": ok, "error": err}
