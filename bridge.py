"""
Talk page backend ("Talk" tab next to Sewa): chat with the Cursor agent on this PC from the phone.

  phone  --(Tailscale HTTPS, X-Token)-->  service.py /api/bridge/send --> data/bridge.jsonl
  agent  <-- watch.py (tools/phone-bridge) reads the same file, prints PHONE_MSG, Cursor wakes the agent
  agent  --> say.py --> /api/bridge/say --> shown in the page
  the page's "Cursor session" view mirrors the newest Cursor chat transcript (read-only)

Security: everything here needs the secret in data/bridge-token.txt (+ the X-Uranium header, like Sewa).
A message accepted here is an instruction to an agent that can run commands on this PC, so the token is
the whole gate: do not share the page link that contains it. 10 wrong tokens from one address = locked out.
"""
import hmac
import json
import re
import secrets
import threading
import time
from pathlib import Path

HERE = Path(__file__).parent
DATA = HERE / "data"
LOG = DATA / "bridge.jsonl"
TOKEN_FILE = DATA / "bridge-token.txt"
TRANSCRIPTS = Path(r"C:\Users\you\.cursor\projects\c-Users\agent-transcripts")
MAX_MSG = 4000
MAX_FAILS = 10
LOCKOUT_S = 600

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
    _token()


def append(sender, text):
    global _seq
    text = (text or "").strip()[:MAX_MSG]
    if not text or sender not in ("phone", "agent"):
        return None
    with _cond:
        _seq += 1
        rec = {"seq": _seq, "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "from": sender, "text": text}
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


def mirror(n=80):
    """User + assistant text of the newest Cursor chat (tool calls and their output are left out)."""
    p = _newest_transcript()
    if p is None:
        return {"messages": [{"role": "system", "text": "no Cursor transcript found"}], "chat": None}
    out = []
    for line in p.read_text(encoding="utf8", errors="ignore").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        role = r.get("role")
        content = (r.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for c in content:
            if c.get("type") != "text":
                continue
            t = c.get("text") or ""
            if role == "user":
                m = re.search(r"<user_query>\s*(.*?)\s*</user_query>", t, re.S)
                t = m.group(1) if m else ""     # system notices / attachments are not shown
            t = t.strip()
            if t:
                out.append({"role": role, "text": t[:6000]})
    return {"messages": out[-n:], "chat": p.stem[:8]}
