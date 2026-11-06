"""
Talk page backend ("Talk" tab next to Sewa): chat with the Cursor agent on this PC from the phone.

  phone  --(Tailscale HTTPS, X-Token)-->  service.py /api/bridge/send (+ /upload) --> data/bridge.jsonl
  agent  <-- watch.py (tools/phone-bridge) reads the same file, prints PHONE_MSG, Cursor wakes the agent
  agent  --> say.py [--file ...] --> /api/bridge/say --> shown in the page (images, video, audio, files)
  the page's "Session" view merges the newest Cursor chat (read-only transcript) with the phone messages

Security: every route here needs the secret in data/bridge-token.txt (+ the X-Uranium header, like Sewa), except
file downloads, which use an unguessable 128-bit id in the URL (an <img>/<video> tag cannot send headers).
A message accepted here is an instruction to an agent that can run commands on this PC, so the token is the whole
gate: do not share the page link that contains it. 10 wrong tokens from one address = locked out for 10 minutes.
Uploads are never served as HTML/script: only a whitelist of media types is shown inline, everything else downloads.
"""
import hmac
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
DATA = HERE / "data"
LOG = DATA / "bridge.jsonl"
FILES = DATA / "bridge-files"
TOKEN_FILE = DATA / "bridge-token.txt"
TRANSCRIPTS = Path(r"C:\Users\you\.cursor\projects\c-Users\agent-transcripts")
MAX_MSG = 4000
MAX_FILE = 200 * 1024 * 1024
MAX_FILES_PER_MSG = 10
MAX_FAILS = 10
LOCKOUT_S = 600

# what a browser may show inline (everything else is sent as a download); no html, no svg, no js
INLINE = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
    ".heic": "image/heic", ".heif": "image/heif", ".bmp": "image/bmp",
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".wav": "audio/wav", ".ogg": "audio/ogg", ".opus": "audio/ogg",
    ".pdf": "application/pdf",
}

_cond = threading.Condition()
_fails = {}
_seq = 0


def _token():
    DATA.mkdir(exist_ok=True)
    if not TOKEN_FILE.exists():
        TOKEN_FILE.write_text(secrets.token_urlsafe(24))
    return TOKEN_FILE.read_text().strip()


def check(token, ip):
    """True if the token is right. Wrong tries are counted per address and lock it out."""
    n, first = _fails.get(ip, (0, 0.0))
    if n and time.time() - first > LOCKOUT_S:       # the lockout wears off, so a typo on the phone is not forever
        n = 0
    if n >= MAX_FAILS:
        return False
    ok = hmac.compare_digest((token or "").encode(), _token().encode())
    if not ok:
        _fails[ip] = (n + 1, first if n else time.time())
    return ok


def _read():
    rows = []
    if LOG.exists():
        for line in LOG.read_text(encoding="utf8").splitlines():
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    return rows


def init():
    global _seq
    rows = _read()
    _seq = rows[-1]["seq"] if rows else 0
    FILES.mkdir(parents=True, exist_ok=True)
    _token()
    _load_acks()


# ---------------------------------------------------------------- files

def _safe_name(name):
    name = re.sub(r"[^\w.\- ()\[\]]+", "_", (name or "file").replace("\\", "/").split("/")[-1], flags=re.U).strip(" .")
    return (name or "file")[:120]


def _kind(mime):
    return mime.split("/")[0] if mime.split("/")[0] in ("image", "video", "audio") else ("pdf" if mime == "application/pdf" else "file")


def begin_upload(name, sender):
    """Reserve an id and a path; the caller streams the body into it, then calls finish_upload."""
    if sender not in ("phone", "agent"):
        return None
    fid = secrets.token_urlsafe(16)
    d = FILES / fid
    d.mkdir(parents=True)
    return fid, d / _safe_name(name)


def finish_upload(fid, path, sender):
    ext = path.suffix.lower()
    mime = INLINE.get(ext) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    inline = ext in INLINE
    meta = {"id": fid, "name": path.name, "mime": mime if inline else "application/octet-stream", "size": path.stat().st_size,
            "kind": _kind(mime) if inline else "file", "from": sender, "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    (path.parent / "meta.json").write_text(json.dumps(meta), encoding="utf8")
    return public(meta)


def abort_upload(fid):
    d = FILES / fid
    for p in d.glob("*"):
        p.unlink(missing_ok=True)
    d.rmdir()


def public(meta):
    return {"id": meta["id"], "name": meta["name"], "mime": meta["mime"], "size": meta["size"], "kind": meta["kind"],
            "url": "/api/bridge/f/%s/%s" % (meta["id"], meta["name"])}


def file_info(fid):
    """(path, meta) for a file id, or None. The id is an unguessable capability, the name in the URL is decoration."""
    if not re.fullmatch(r"[A-Za-z0-9_\-]{10,40}", fid or ""):
        return None
    try:
        meta = json.loads((FILES / fid / "meta.json").read_text(encoding="utf8"))
    except (OSError, ValueError):
        return None
    p = FILES / fid / meta["name"]
    return (p, meta) if p.is_file() else None


def local_path(fid):
    i = file_info(fid)
    return str(i[0]) if i else None


# ---------------------------------------------------------------- messages

def append(sender, text, file_ids=()):
    global _seq
    text = (text or "").strip()[:MAX_MSG]
    files = []
    for fid in list(file_ids or [])[:MAX_FILES_PER_MSG]:
        i = file_info(fid)
        if i:
            files.append(public(i[1]))
    if (not text and not files) or sender not in ("phone", "agent"):
        return None
    with _cond:
        _seq += 1
        rec = {"seq": _seq, "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "from": sender, "text": text}
        if files:
            rec["files"] = files
        with LOG.open("a", encoding="utf8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        _cond.notify_all()
    return rec


def poll(since=0, wait=0, who=""):
    """Messages after `since`; holds the request open up to `wait` seconds when there are none."""
    end = time.time() + min(max(wait, 0), 25)
    while True:
        msgs = [m for m in _read() if m["seq"] > since and (not who or m["from"] == who)]
        if msgs or time.time() >= end:
            return {"messages": msgs}
        with _cond:
            _cond.wait(timeout=1.0)


# ---------------------------------------------------------------- session mirror

_TS_RE = re.compile(r"<timestamp>\s*(.*?)\s*</timestamp>", re.S)
_WAKE_RE = re.compile(r"^Briefly inform the user about the task result")
_cache = {"key": None, "items": [], "chat": None}


def _newest_transcript():
    best, best_t = None, 0
    try:
        for p in TRANSCRIPTS.glob("*/*.jsonl"):
            t = p.stat().st_mtime
            if t > best_t:
                best, best_t = p, t
    except OSError:
        pass
    return best


def _minute(s):
    """'Saturday, Nov 7, 2026, 3:00 AM (UTC+7)' -> 'YYYY-MM-DD HH:MM' (this PC's local time), or None."""
    s = re.sub(r"\s*\(.*?\)\s*$", "", s or "")
    for fmt in ("%A, %b %d, %Y, %I:%M %p",):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            pass
    return None


def _transcript_items(p):
    st = p.stat()
    key = (str(p), st.st_mtime_ns, st.st_size)
    if _cache["key"] == key:
        return _cache["items"]
    items, minute, turn, ended = [], "", 0, set()
    for line in p.read_text(encoding="utf8", errors="ignore").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("type") == "turn_ended":
            ended.add(turn)
        role = r.get("role")
        if role == "user":
            turn += 1
        content = (r.get("message") or {}).get("content")
        if role not in ("user", "assistant") or not isinstance(content, list):
            continue
        # an assistant line that also calls a tool is a working note ("I'm checking..."), not an answer
        work = role == "assistant" and any(c.get("type") == "tool_use" for c in content)
        for c in content:
            if c.get("type") != "text":
                continue
            t = c.get("text") or ""
            if role == "user":
                m = _TS_RE.search(t)
                if m:
                    minute = _minute(m.group(1)) or minute
                q = re.search(r"<user_query>\s*(.*?)\s*</user_query>", t, re.S)
                t = q.group(1) if q else ""         # system notices / attachments are not shown
                if _WAKE_RE.match(t.strip()):        # the automatic "a task finished" wake-ups are not you
                    continue
            t = t.strip()
            if t and items and items[-1]["kind"] == ("user" if role == "user" else "assistant") and items[-1]["text"] == t[:8000]:
                continue                            # the transcript repeats the first message after a context summary
            if t:
                it = {"kind": "user" if role == "user" else "assistant", "text": t[:8000], "minute": minute, "_turn": turn}
                if work:
                    it["work"] = True
                items.append(it)
    # Within a turn only the LAST assistant text is the answer; the earlier ones ("I'm checking...") are narration between tool
    # calls. While a turn is still open nothing is an answer yet (the status line shows what is going on instead).
    last_answer = {}
    for i, it in enumerate(items):
        if it["kind"] == "assistant" and not it.get("work"):
            last_answer[it["_turn"]] = i
    # Cursor only writes {"type":"turn_ended"} for some turns, so every turn except the newest counts as finished;
    # the newest one is open until its turn_ended arrives.
    ended.update(range(turn))
    for i, it in enumerate(items):
        if it["kind"] == "assistant" and not it.get("work") and (it["_turn"] not in ended or last_answer.get(it["_turn"]) != i):
            it["work"] = True
    for it in items:
        it.pop("_turn", None)
    _cache.update(key=key, items=items, chat=p.stem[:8])
    return items


# ---------------------------------------------------------------- live status (what is the agent doing right now?)
# Nothing has to be reported by the agent: Cursor writes every step of a turn into the transcript (a tool call, a text
# block, or {"type":"turn_ended"}), and every background shell into terminals/<id>.txt with status/pid/started_at.
# `status.py "text"` lets the agent add a free-text note for long tasks.

TERMINALS = Path(r"C:\Users\you\.cursor\projects\c-Users\terminals")
ACKS = DATA / "bridge-acks.json"
_acks = {}                      # phone message seq -> time the watcher handed it to the agent
_ack_ver = 0
_note = {"text": "", "ts": 0.0}
_st = {"key": None, "kind": None, "label": "", "tool": "", "turn_since": 0.0, "step_since": 0.0}
_bgc = {"t": 0.0, "v": ([], None)}
STALE_S = 1200                  # a turn with no new transcript line for 20 min is treated as finished/abandoned
_VERB = {"Read": "Reading", "Write": "Writing file", "StrReplace": "Editing", "Delete": "Deleting", "EditNotebook": "Editing notebook"}


def _load_acks():
    global _acks
    try:
        _acks = {int(k): v for k, v in json.loads(ACKS.read_text(encoding="utf8")).items()}
    except (OSError, ValueError):
        _acks = {}


def clientlog(d):
    """Append one error report from the Talk page to data/client-errors.log (size-capped)."""
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), json.dumps({k: str(d.get(k, ""))[:700] for k in ("kind", "msg", "stack", "ua", "where")}, ensure_ascii=False))
    f = DATA / "client-errors.log"
    try:
        if f.exists() and f.stat().st_size > 200_000:
            f.write_text("", encoding="utf8")
        with f.open("a", encoding="utf8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def ack(seq):
    """The watcher printed this phone message, so the agent session has been woken up for it."""
    global _ack_ver
    with _cond:
        _acks[int(seq)] = time.time()
        for k in sorted(_acks)[:-300]:
            _acks.pop(k, None)
        ACKS.write_text(json.dumps(_acks), encoding="utf8")
        _ack_ver += 1
        _cond.notify_all()


def set_note(text):
    with _cond:
        _note.update(text=(text or "").strip()[:140], ts=time.time())
        _cond.notify_all()


def _last_record(p):
    size = p.stat().st_size
    with p.open("rb") as f:
        f.seek(max(0, size - 400000))
        data = f.read()
    for line in reversed(data.splitlines()):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and (r.get("type") == "turn_ended" or r.get("role") in ("user", "assistant")):
            return r
    return None


def _tool_label(name, inp):
    inp = inp if isinstance(inp, dict) else {}
    base = lambda k: Path(str(inp.get(k, ""))).name
    if name == "Task":
        return "subagent", "Subagent: " + str(inp.get("description") or inp.get("subagent_type") or "working")[:80]
    if name == "Shell":
        return "tool", "Running: " + (str(inp.get("description") or "").strip()[:80] or "a command")
    if name in ("CallDynamicTool", "GetDynamicTools"):
        d = (inp.get("mcpDetails") or {}).get("description") if isinstance(inp.get("mcpDetails"), dict) else ""
        return "tool", (d or "Using " + str(inp.get("toolName") or inp.get("namespace") or "a tool"))[:90]
    if name in _VERB:
        return "tool", "%s %s" % (_VERB[name], base("path") or "a file")
    if name in ("Grep", "Glob"):
        return "tool", "Searching the code"
    if name in ("WebFetch", "WebSearch"):
        return "tool", "Looking something up online"
    return "tool", "Using " + str(name)


def _classify(r):
    """(state, label, subagent?) from the newest transcript record."""
    if r is None or r.get("type") == "turn_ended":
        return "idle", "", False
    content = (r.get("message") or {}).get("content")
    content = content if isinstance(content, list) else []
    if r.get("role") == "user":
        return "thinking", "Thinking", False
    tools = [c for c in content if c.get("type") == "tool_use"]
    if tools:
        kind, label = _tool_label(tools[-1].get("name"), tools[-1].get("input"))
        return "tool", label, kind == "subagent"
    return "writing", "Writing the answer", False


# Cursor's own database (state.vscdb, read-only) is live: every tool call / text block of the chat is a "bubble" the moment it
# starts, with toolFormerData.status "loading" until it finishes. The transcript file is only flushed in batches, so it is
# used just to know whether a turn is open (user line written, no turn_ended yet); the database says what is happening.
CURSOR_DB = Path(os.path.expandvars(r"%APPDATA%\Cursor\User\globalStorage\state.vscdb"))
_dbc = {"cid": None, "created": {}, "t": 0.0, "v": None}
_DIRECT = {"run_terminal_command_v2": "Running a command", "ripgrep_raw_search": "Searching the code", "glob_file_search": "Searching the code",
           "codebase_search": "Searching the code", "web_fetch": "Looking something up online", "web_search": "Looking something up online",
           "todo_write": "Updating the todo list", "get_mcp_tools": "Looking up tools", "read_lints": "Checking for errors"}


def _iso(s):
    try:
        return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() + (float("0" + s[19:].rstrip("Z")) if len(s) > 20 else 0)
    except ValueError:
        return 0.0


def _db_label(name, params):
    name = name or ""
    params = params or ""
    fm = re.search(r'"(?:relativeWorkspacePath|targetFile|filePath|path|file)"\s*:\s*"([^"]+)"', params)
    base = Path(fm.group(1).replace("\\\\", "\\")).name if fm else ""
    if name == "run_terminal_command_v2":
        names = [n for n in re.findall(r'\{\s*"name"\s*:\s*"([^"]+)"\s*,\s*"args"', params)
                 if n.lower() not in ("cd", "set-location", "sl", "echo", "write-output", "write-host", "start-sleep", "sleep", "get-date")]
        return "Running " + names[0] if names else "Running a command", False
    if name.startswith("task") or "subagent" in name:
        d = re.search(r'"description"\s*:\s*"([^"]{1,80})', params)
        return "Subagent: " + (d.group(1) if d else "working"), True
    if name == "edit_file_v2":
        return "Editing " + (base or "a file"), False
    if name.startswith("read_file"):
        return "Reading " + (base or "a file"), False
    if name.startswith("mcp-"):
        tool = name.rstrip("-").rsplit("-", 1)[-1].replace("_", " ").strip()
        return "Using " + (tool or "a tool"), False
    return _DIRECT.get(name) or ("Using " + name if name else "Working"), False


def _db_state(cid):
    """{loading: [{label, sub, since}], newest_ts, newest_text, key} for the chat `cid`, or None if the database is unreadable."""
    now = time.time()
    if _dbc["cid"] == cid and now - _dbc["t"] < 0.25:
        return _dbc["v"]
    if _dbc["cid"] != cid:
        _dbc.update(cid=cid, created={})
    out = None
    try:
        con = sqlite3.connect("file:%s?mode=ro" % CURSOR_DB.as_posix(), uri=True, timeout=1.5)
        try:
            lo = "bubbleId:%s:" % cid
            keys = [k for (k,) in con.execute("select key from cursorDiskKV where key >= ? and key < ?", (lo, lo[:-1] + ";"))]
            cr = _dbc["created"]
            for k in keys:
                if not cr.get(k):
                    r = con.execute("select json_extract(value,'$.createdAt') from cursorDiskKV where key=?", (k,)).fetchone()
                    cr[k] = (r[0] or "") if r else ""
            recent = sorted(keys, key=lambda k: cr.get(k, ""))[-10:]
            loading, newest_ts, newest_text, newest_key = [], 0.0, False, ""
            seen = []
            for k in recent:
                r = con.execute("select json_extract(value,'$.toolFormerData.name'), json_extract(value,'$.toolFormerData.status'), "
                                "substr(json_extract(value,'$.toolFormerData.params'),1,1200), length(json_extract(value,'$.text')) "
                                "from cursorDiskKV where key=?", (k,)).fetchone()
                if r:
                    seen.append((_iso(cr.get(k, "")), k, r))
            if seen:
                newest_ts, newest_key, r = seen[-1]
                newest_text = bool(r[3]) and not r[0]
                # Cursor marks a finished tool "completed" lazily, so older "loading" rows are usually stale. Steps run one after
                # another, so what is running is the newest bubble if it is loading (+ a parallel batch started within 3 s of it).
                if r[1] == "loading" and now - newest_ts < 3600:
                    for ts, k, rr in seen:
                        if rr[1] == "loading" and newest_ts - ts < 1.0:
                            label, sub = _db_label(rr[0], rr[2])
                            loading.append({"label": label, "sub": sub, "since": ts})
            out = {"loading": loading, "newest_ts": newest_ts, "newest_text": newest_text, "key": newest_key}
        finally:
            con.close()
    except sqlite3.Error as e:
        out = None
        _dbc["err"] = "%s: %s" % (type(e).__name__, e)
    _dbc.update(t=now, v=out)
    return out


def _pid_alive(pid):
    try:
        import psutil
        return psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


def _bg():
    """Running background shells of the Cursor chat: ([{pid,title,since}], watcher_since or None). Cached 2 s."""
    if time.time() - _bgc["t"] < 2.0:
        return _bgc["v"]
    tasks, watcher = [], None
    try:
        files = list(TERMINALS.glob("*.txt"))
    except OSError:
        files = []
    for f in files:
        try:
            with f.open(encoding="utf8", errors="ignore") as fh:
                head = fh.read(2500)
        except OSError:
            continue
        m = re.match(r"---\r?\n(.*?)\r?\n---", head, re.S)
        if not m:
            continue
        meta = dict(re.findall(r"^(\w+):\s*(.*?)\s*$", m.group(1), re.M))
        if meta.get("status") != "running":
            continue
        try:
            pid = int(meta.get("pid", "0"))
            since = datetime.strptime(meta["started_at"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        except (ValueError, KeyError):
            continue
        if not pid or not _pid_alive(pid):
            continue
        cmd = meta.get("command", "")
        if "phone-bridge" in cmd and "watch.py" in cmd:
            watcher = since if watcher is None else min(watcher, since)
            continue
        tasks.append({"pid": pid, "title": (meta.get("title") or cmd).strip('"')[:70], "since": since})
    tasks.sort(key=lambda t: t["since"])
    _bgc.update(t=time.time(), v=(tasks, watcher))
    return tasks, watcher


def agent_status():
    now = time.time()
    p = _newest_transcript()
    last, kind, label, sub = 0.0, "idle", "", False
    if p is not None:
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
        if _st["key"] != key:
            kind, label, sub = _classify(_last_record(p))
            prev = _st["kind"]
            if kind != "idle" and prev in (None, "idle"):
                _st["turn_since"] = now if prev == "idle" else st.st_mtime
            _st.update(key=key, kind=kind, label=label, tool="subagent" if sub else "", step_since=st.st_mtime)
        kind, label, sub, last = _st["kind"], _st["label"], _st["tool"] == "subagent", st.st_mtime
    subs, step_since = [], _st["step_since"]
    if kind != "idle" and p is not None:                 # a turn is open: ask the live database what exactly is going on
        db = _db_state(p.stem)
        if not (db and db["loading"]) and now - max(last, db["newest_ts"] if db else 0) > STALE_S:
            kind, label, sub, db = "idle", "", False, None       # open for 20 min with no activity at all: abandoned/blocked turn
        if not db:                                       # database unreadable right now: do not guess from the lagging transcript
            kind, label, sub = "thinking", "Working", False
        if db:
            last = max(last, db["newest_ts"])
            if db["loading"]:
                cur = db["loading"][-1]
                kind, label, step_since = "tool", cur["label"] + (" (+%d more)" % (len(db["loading"]) - 1) if len(db["loading"]) > 1 else ""), cur["since"]
                subs = [{"label": x["label"], "since": x["since"]} for x in db["loading"] if x["sub"]]
            elif db["newest_text"] and now - db["newest_ts"] < 25:
                kind, label, step_since = "writing", "Writing the answer", db["newest_ts"]
            else:
                kind, label = "thinking", "Thinking"
                step_since = db["newest_ts"] or step_since
    elif sub:
        subs = [{"label": label, "since": step_since}]
    tasks, watcher = _bg()
    rows = _read()
    phone = [m for m in rows if m["from"] == "phone"]
    inbox = None
    if phone:
        L = phone[-1]
        answered = any(m["from"] == "agent" and m["seq"] > L["seq"] for m in rows)
        try:
            age = now - time.mktime(time.strptime(L["ts"], "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            age = 9999
        if not answered and age < 300:
            inbox = "seen" if L["seq"] in _acks else "delivered"
    note = _note["text"] if (_note["text"] and (kind != "idle" or now - _note["ts"] < 120)) else ""
    return {"state": kind, "label": label, "turn_since": _st["turn_since"], "step_since": step_since, "last": last,
            "subagents": subs,
            "bg": [{"title": t["title"], "since": t["since"]} for t in tasks],
            "watcher": {"on": watcher is not None, "since": watcher or 0}, "inbox": inbox, "note": note,
            "dberr": _dbc.get("err", "") if (_dbc["v"] is None and _dbc["cid"]) else ""}


def version():
    p = _newest_transcript()
    try:
        s = p.stat() if p else None
        t = "%d.%d" % (s.st_mtime_ns, s.st_size) if s else "0"
    except OSError:
        t = "0"
    tasks, watcher = _bg()
    a = agent_status()                                   # label/state changes (a tool starts, the answer starts) must wake the page too
    return "%d|%d|%s|%s|%s|%d|%s|%s|%s" % (_seq, _ack_ver, t, _note["ts"], ",".join(str(x["pid"]) for x in tasks), 1 if watcher else 0,
                                          a["state"], a["label"], int(a["last"]))


def chat_view(n=100):
    items = []
    for m in _read()[-n:]:
        it = {"kind": m["from"], "text": m["text"], "ts": m["ts"], "seq": m["seq"]}
        if m.get("files"):
            it["files"] = m["files"]
        if m["from"] == "phone":
            it["ack"] = m["seq"] in _acks
        items.append(it)
    return {"items": items, "chat": None}


def live(view="session", ver="", wait=0, steps=False):
    """Everything the Talk page shows, held open (long poll) until something changed or `wait` seconds passed."""
    end = time.time() + min(max(wait, 0), 25)
    while True:
        v = version()
        if v != ver or time.time() >= end:
            break
        with _cond:
            _cond.wait(timeout=0.3)
    d = chat_view() if view == "chat" else mirror(steps=steps)
    try:
        build = (HERE / "bridge.html").stat().st_mtime_ns // 1000000
    except OSError:
        build = 0
    d.update(ver=v, status=agent_status(), now=time.time(), build=build)
    return d


def mirror(n=150, steps=True):
    """The newest Cursor chat (your messages + my replies, no tool output) merged with the phone messages by time.
    Transcript entries only carry the minute of their turn, so a phone message sorts before the entries of its own minute."""
    p = _newest_transcript()
    if p is None:
        return {"items": [{"kind": "system", "text": "no Cursor transcript found"}], "chat": None}
    allitems = list(_transcript_items(p))
    answers = [i for i in allitems if not i.get("work")][-n:]
    # keep the working notes that sit inside the window of the answers we return, so "show steps" has something to show
    items = allitems[allitems.index(answers[0]):] if answers else allitems[-n:]
    if not steps:                                       # narration is only sent when the page asks for it (5x smaller payload)
        items = [it for it in items if not it.get("work")]
    first = items[0]["minute"] if items else ""
    merged = [(it["minute"], 1, i, it) for i, it in enumerate(items)]
    for m in _read():
        if m["from"] == "phone" or m.get("files"):      # agent texts duplicate my chat replies; agent media does not
            mi = m["ts"][:16]
            if mi >= first:
                it = {"kind": m["from"], "text": m["text"], "ts": m["ts"], "seq": m["seq"], "minute": mi}
                if m["from"] == "phone":
                    it["ack"] = m["seq"] in _acks
                if m.get("files"):
                    it["files"] = m["files"]
                merged.append((mi, 0 if m["from"] == "phone" else 2, m["seq"], it))
    merged.sort(key=lambda x: (x[0], x[1], x[2]))
    return {"items": [x[3] for x in merged], "chat": p.stem[:8], "seq": _seq}
