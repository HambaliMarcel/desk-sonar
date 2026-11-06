"""
Claude cost page ("Cost" next to Sewa/Talk): what Cursor's Claude usage on this PC costs, in USD and IDR.

The scanning, price table and USD->IDR lookup live in ONE place, the Cursor-side tool
C:\\Users\\you\\.cursor\\tools\\cursor-cost-meter\\cursor_cost_meter.py, so the CLI and this page can never disagree.
This module only runs it on click (a scan takes ~3 s), keeps the last result in data/cost-last.json and serves it.
"""
import json
import sys
import threading
import time
from pathlib import Path

TOOL_DIR = r"C:\Users\you\.cursor\tools\cursor-cost-meter"
LAST = Path(__file__).parent / "data" / "cost-last.json"
_lock = threading.Lock()


def _meter():
    if TOOL_DIR not in sys.path:
        sys.path.insert(0, TOOL_DIR)
    import cursor_cost_meter
    return cursor_cost_meter


def last():
    try:
        return json.loads(LAST.read_text(encoding="utf8"))
    except Exception:
        return None


def balance(usd):
    """Log a Console credit-balance reading (USD) next to the meter's totals; refits the cache-hit rate."""
    with _lock:
        res = _meter().record_balance(float(usd))
        res["ran_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        LAST.parent.mkdir(exist_ok=True)
        LAST.write_text(json.dumps(res), encoding="utf8")
        return res


def run(refresh_fx=False, exact=False):
    """Scan now. One scan at a time; a second click while one runs just gets the previous result."""
    if not _lock.acquire(blocking=False):
        return dict(last() or {}, busy=True)
    try:
        t0 = time.time()
        res = _meter().compute(exact=exact, refresh_fx=refresh_fx)
        res["ran_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        res["took_s"] = round(time.time() - t0, 1)
        LAST.parent.mkdir(exist_ok=True)
        LAST.write_text(json.dumps(res), encoding="utf8")
        return res
    except Exception as e:
        return dict(last() or {}, error="%s: %s" % (type(e).__name__, e))
    finally:
        _lock.release()
