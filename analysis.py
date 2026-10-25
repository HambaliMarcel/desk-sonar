"""Daily features, anomaly classification and the once-a-day Claude summary.

Nothing here is paranormal: an "anomaly" is motion the sonar cannot attribute to an
ordinary pattern (night-time, isolated, very short, no clear direction). Each one
carries the physical explanations that fit its signature.
"""
import json
import os
import time
from pathlib import Path

HERE = Path(__file__).parent
MODEL = "claude-sonnet-5-5"
PRICE_IN, PRICE_OUT = 2.0, 10.0          # USD per million tokens (Claude Sonnet 5.5)
MAX_OUTPUT = 2500                        # keeps one call under ~Rp1000 even at full length
IDR_PER_USD = 16500


def day_bounds(day):
    t0 = time.mktime(time.strptime(day, "%Y-%m-%d"))
    return t0, t0 + 86400


def _hhmm(t):
    return time.strftime("%H:%M:%S", time.localtime(t))


def classify(ev, all_starts):
    """Label one motion event with a signature and the physical causes that fit it."""
    start, end, peak, speed, app, rec = ev
    dur = end - start
    hour = time.localtime(start).tm_hour
    # look back only: an event's label must not change when later events arrive,
    # otherwise blips vanish from the scanner after the fact
    neighbours = sum(1 for s in all_starts if start - 1800 < s < start)
    directed = (app + rec) > 0 and max(app, rec) / (app + rec) > 0.7
    tags, causes = [], []
    if hour < 5:
        tags.append("night")
    if neighbours == 0:
        tags.append("isolated")             # nothing in the 30 min before it
    if dur < 1.5:
        tags.append("brief")
    if not directed:
        tags.append("no clear direction")
    if speed < 0.25:
        tags.append("slow")
    if "brief" in tags and "slow" in tags:
        causes += ["curtain or paper moved by airflow", "insect near the speaker"]
    if "no clear direction" in tags and "slow" in tags:
        causes += ["fan or AC airflow modulating the echo", "something swaying (plant, hanging cable)"]
    if "night" in tags or "isolated" in tags:
        causes += ["pet or household member passing", "door draught"]
    if speed > 0.8:
        causes += ["person walking past", "object falling or being moved"]
    if not causes:
        causes = ["ordinary movement in range"]
    anomaly = len([t for t in tags if t in ("night", "isolated", "brief", "no clear direction")]) >= 2
    return {"start": start, "end": end, "duration_s": round(dur, 1), "peak_db": round(peak, 1),
            "speed_ms": round(speed, 2), "toward_s": round(app, 1), "away_s": round(rec, 1),
            "tags": tags, "likely_causes": list(dict.fromkeys(causes))[:3], "anomaly": anomaly}


def anomalies(store, since):
    ev = store.q("SELECT start,end,peak_db,max_speed,approach_s,recede_s FROM events WHERE start>? AND sim=0 ORDER BY start", (since,))
    starts = [e[0] for e in ev]
    return [c for c in (classify(e, starts) for e in ev) if c["anomaly"]]


def features(store, day):
    """Compact per-day summary sent to the model (numbers, never audio)."""
    t0, t1 = day_bounds(day)
    return features_range(store, t0, t1, day)


def features_range(store, t0, t1, label):
    """Same summary for any window: hourly buckets from t0 (up to 24)."""
    ev = store.q("SELECT start,end,peak_db,max_speed,approach_s,recede_s FROM events WHERE start>=? AND start<? AND sim=0 ORDER BY start", (t0, t1))
    starts = [e[0] for e in ev]
    # seconds that belong to simulated test echoes must not count as room activity
    sims = store.q("SELECT start, end FROM events WHERE sim=1 AND end>=? AND start<?", (t0, t1))
    def sim_secs(a, b):
        return sum(store.q("SELECT COUNT(*) FROM samples WHERE motion=1 AND ts>=? AND ts<? AND ts>=? AND ts<=?",
                           (int(a), int(b), int(s) - 1, int(e) + 1))[0][0] for s, e in sims)
    hours = []
    n_hours = max(1, min(24, int((t1 - t0 + 3599) // 3600)))
    for h in range(n_hours):
        a, b = t0 + h * 3600, min(t1, t0 + (h + 1) * 3600)
        s = store.q("SELECT COUNT(*), SUM(motion), AVG(carrier_db) FROM samples WHERE ts>=? AND ts<?", (int(a), int(b)))[0]
        au = store.q("SELECT AVG(low), AVG(mid), AVG(high), MAX(mid_peak), MAX(high_peak) FROM audio WHERE ts>=? AND ts<?", (int(a), int(b)))[0]
        if not s[0]:
            continue                                   # nothing logged: don't spend tokens on empty hours
        hours.append({"from": time.strftime("%Y-%m-%d %H:%M", time.localtime(a)), "logged_s": s[0],
                      "motion_s": max(0, (s[1] or 0) - sim_secs(a, b)),
                      "events": sum(1 for x in starts if a <= x < b),
                      "audio_db": None if au[0] is None else {"low": round(au[0], 1), "mid": round(au[1], 1), "high": round(au[2], 1),
                                                               "mid_peak": round(au[3], 1), "high_peak": round(au[4], 1)}})
    classified = [classify(e, starts) for e in ev]
    for c in classified:
        c["time"] = _hhmm(c.pop("start")); c.pop("end")
    health = store.q("SELECT ts,level,msg FROM health WHERE ts>=? AND ts<? AND level!='info'", (t0, t1))
    logged = sum(h["logged_s"] for h in hours)
    loud = store.q("SELECT ts, mid_peak, high_peak FROM audio WHERE ts>=? AND ts<? AND (mid_peak > (SELECT AVG(mid)+15 FROM audio WHERE ts>=? AND ts<?)) ORDER BY mid_peak DESC LIMIT 15",
                   (int(t0), int(t1), int(t0), int(t1)))
    return {
        "window": label, "from": time.strftime("%Y-%m-%d %H:%M", time.localtime(t0)), "to": time.strftime("%Y-%m-%d %H:%M", time.localtime(t1)),
        "timezone": time.strftime("%z"), "logged_minutes": round(logged / 60, 1),
        "coverage_pct": round(logged / max(1, (t1 - t0)) * 100, 1),
        "loud_moments": [{"time": _hhmm(t), "mid_peak_dbfs": round(m, 1), "high_peak_dbfs": round(h, 1)} for t, m, h in loud],
        "sensor": "21.5 kHz CW Doppler sonar at a desk: detects moving matter within ~1-2 m; "
                  "audio_db are broadband loudness levels in dB re full scale (low 60-300 Hz, mid 300-3000 Hz, high 3-10 kHz), no recordings",
        "hours": hours, "events": classified[:80], "events_total": len(classified),
        "health_warnings": [{"time": _hhmm(t), "level": l, "msg": m} for t, l, m in health],
    }


SYSTEM = """You analyse a window of data (a whole day, or the last few hours) from a home-made desk sonar (21.5 kHz Doppler, speaker + mic on a PC) and the room's loudness levels.
Write in casual Indonesian (gw/lu ok), plain and honest. Base every claim on the numbers given; give a confidence (low/medium/high) for each guess
and say which numbers support it. The sonar only sees moving matter near the desk; it cannot see through walls, identify people, or detect anything
supernatural, so never claim ghosts or the paranormal - explain unusual events with physical causes. If coverage is low or data is thin, say so."""

SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["summary", "room_condition", "activity_guesses", "sound_guesses", "notable_events", "anomalies_explained", "data_quality"],
    "properties": {
        "summary": {"type": "string"},
        "room_condition": {"type": "string"},
        "activity_guesses": {"type": "array", "items": {"type": "object", "additionalProperties": False,
            "required": ["when", "guess", "confidence", "evidence"],
            "properties": {"when": {"type": "string"}, "guess": {"type": "string"},
                           "confidence": {"type": "string", "enum": ["low", "medium", "high"]}, "evidence": {"type": "string"}}}},
        "sound_guesses": {"type": "array", "items": {"type": "object", "additionalProperties": False,
            "required": ["when", "guess", "confidence", "evidence"],
            "properties": {"when": {"type": "string"}, "guess": {"type": "string"},
                           "confidence": {"type": "string", "enum": ["low", "medium", "high"]}, "evidence": {"type": "string"}}}},
        "notable_events": {"type": "array", "items": {"type": "string"}},
        "anomalies_explained": {"type": "array", "items": {"type": "string"}},
        "data_quality": {"type": "string"},
    },
}


def _read_env(path):
    out = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def api_key():
    """Key from env var, desk-sonar/.env, or the env file that ANTHROPIC_KEY_FILE points at (read live, never copied)."""
    key = os.environ.get("DESK_SONAR_ANTHROPIC_KEY")
    local = _read_env(HERE / ".env")
    key = key or local.get("ANTHROPIC_API_KEY") or local.get("DESK_SONAR_ANTHROPIC_KEY")
    if not key and local.get("ANTHROPIC_KEY_FILE"):
        key = _read_env(Path(local["ANTHROPIC_KEY_FILE"])).get("ANTHROPIC_API_KEY")
    return key or None


def key_source():
    local = _read_env(HERE / ".env")
    if os.environ.get("DESK_SONAR_ANTHROPIC_KEY"):
        return "env var"
    if local.get("ANTHROPIC_API_KEY"):
        return "desk-sonar/.env"
    if local.get("ANTHROPIC_KEY_FILE"):
        return local["ANTHROPIC_KEY_FILE"]
    return None


def analyze_day(store, day, force=False):
    if not force and store.q("SELECT 1 FROM reports WHERE day=?", (day,)):
        return {"skipped": "already analysed"}
    feats = features(store, day)
    if feats["coverage_pct"] < 5:
        return {"skipped": f"too little data ({feats['coverage_pct']}% of the day)"}
    return _call(store, day, feats)


def analyze_recent(store, hours=24):
    """Manual 'analyse now': the last N hours of whatever has been logged."""
    t1 = time.time()
    t0 = t1 - hours * 3600
    first = store.q("SELECT MIN(ts) FROM samples WHERE ts>=?", (int(t0),))[0][0]
    if first is None:
        return {"skipped": "no data logged yet"}
    t0 = max(t0, first)
    label = "live " + time.strftime("%Y-%m-%d %H:%M", time.localtime(t1))
    feats = features_range(store, t0, t1, label)
    if feats["logged_minutes"] < 5:
        return {"skipped": f"only {feats['logged_minutes']} min logged; need at least 5"}
    return _call(store, label, feats)


def _call(store, label, feats):
    key = api_key()
    if not key:
        return {"skipped": "no API key: put ANTHROPIC_API_KEY=... in desk-sonar/.env"}
    import anthropic
    client = anthropic.Anthropic(api_key=key, timeout=120, max_retries=2)
    resp = client.beta.messages.create(
        model=MODEL,
        max_tokens=MAX_OUTPUT,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
        system=SYSTEM,
        messages=[{"role": "user", "content": "Data window " + label + ":\n" + json.dumps(feats, separators=(",", ":"))}],
    )
    if resp.stop_reason == "refusal":
        body = {"error": "model declined", "details": str(getattr(resp, "stop_details", ""))}
    else:
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        try:
            body = json.loads(text)
        except json.JSONDecodeError:
            body = {"summary": text, "error": "unstructured output"}
    tin, tout = resp.usage.input_tokens, resp.usage.output_tokens
    cost = tin * PRICE_IN / 1e6 + tout * PRICE_OUT / 1e6
    body["_meta"] = {"model": resp.model, "input_tokens": tin, "output_tokens": tout,
                     "cost_usd": round(cost, 4), "cost_idr": round(cost * IDR_PER_USD), "events": feats["events_total"],
                     "coverage_pct": feats["coverage_pct"]}
    body["_meta"]["window"] = f"{feats['from']} – {feats['to']}"
    body["_meta"]["logged_minutes"] = feats["logged_minutes"]
    store.q("INSERT OR REPLACE INTO reports VALUES (?,?,?,?,?,?,?)",
            (label, time.time(), resp.model, tin, tout, cost, json.dumps(body)))
    return body
