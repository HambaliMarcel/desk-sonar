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
import re
import secrets
import threading
import time
from datetime import datetime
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
    items, minute = [], ""
    for line in p.read_text(encoding="utf8", errors="ignore").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        role = r.get("role")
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
                it = {"kind": "user" if role == "user" else "assistant", "text": t[:8000], "minute": minute}
                if work:
                    it["work"] = True
                items.append(it)
    _cache.update(key=key, items=items, chat=p.stem[:8])
    return items


def mirror(n=70):
    """The newest Cursor chat (your messages + my replies, no tool output) merged with the phone messages by time.
    Transcript entries only carry the minute of their turn, so a phone message sorts before the entries of its own minute."""
    p = _newest_transcript()
    if p is None:
        return {"items": [{"kind": "system", "text": "no Cursor transcript found"}], "chat": None}
    allitems = list(_transcript_items(p))
    answers = [i for i in allitems if not i.get("work")][-n:]
    # keep the working notes that sit inside the window of the answers we return, so "show steps" has something to show
    items = allitems[allitems.index(answers[0]):] if answers else allitems[-n:]
    first = items[0]["minute"] if items else ""
    merged = [(it["minute"], 1, i, it) for i, it in enumerate(items)]
    for m in _read():
        if m["from"] == "phone" or m.get("files"):      # agent texts duplicate my chat replies; agent media does not
            mi = m["ts"][:16]
            if mi >= first:
                it = {"kind": m["from"], "text": m["text"], "ts": m["ts"], "seq": m["seq"], "minute": mi}
                if m.get("files"):
                    it["files"] = m["files"]
                merged.append((mi, 0 if m["from"] == "phone" else 2, m["seq"], it))
    merged.sort(key=lambda x: (x[0], x[1], x[2]))
    return {"items": [x[3] for x in merged], "chat": p.stem[:8], "seq": _seq}
