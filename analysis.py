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
    neighbours = sum(1 for s in all_starts if abs(s - start) < 1800) - 1
    directed = (app + rec) > 0 and max(app, rec) / (app + rec) > 0.7
    tags, causes = [], []
    if hour < 5:
        tags.append("night")
    if neighbours == 0:
        tags.append("isolated")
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
    ev = store.q("SELECT start,end,peak_db,max_speed,approach_s,recede_s FROM events WHERE start>=? AND start<? AND sim=0 ORDER BY start", (t0, t1))
    starts = [e[0] for e in ev]
    hours = []
    for h in range(24):
        a, b = t0 + h * 3600, t0 + (h + 1) * 3600
        s = store.q("SELECT COUNT(*), SUM(motion), AVG(carrier_db) FROM samples WHERE ts>=? AND ts<?", (int(a), int(b)))[0]
        au = store.q("SELECT AVG(low), AVG(mid), AVG(high), MAX(mid_peak), MAX(high_peak) FROM audio WHERE ts>=? AND ts<?", (int(a), int(b)))[0]
        hours.append({"hour": h, "logged_s": s[0] or 0, "motion_s": s[1] or 0,
                      "events": sum(1 for x in starts if a <= x < b),
                      "audio_db": None if au[0] is None else {"low": round(au[0], 1), "mid": round(au[1], 1), "high": round(au[2], 1),
                                                               "mid_peak": round(au[3], 1), "high_peak": round(au[4], 1)}})
    classified = [classify(e, starts) for e in ev]
    for c in classified:
        c["time"] = _hhmm(c.pop("start")); c.pop("end")
    health = store.q("SELECT ts,level,msg FROM health WHERE ts>=? AND ts<? AND level!='info'", (t0, t1))
    logged = sum(h["logged_s"] for h in hours)
    return {
        "date": day, "timezone": time.strftime("%z"), "coverage_pct": round(logged / 864, 1),
        "sensor": "21.5 kHz CW Doppler sonar at a desk: detects moving matter within ~1-2 m; "
                  "audio_db are broadband loudness levels in dB re full scale (low 60-300 Hz, mid 300-3000 Hz, high 3-10 kHz), no recordings",
        "hours": hours, "events": classified[:80], "events_total": len(classified),
        "health_warnings": [{"time": _hhmm(t), "level": l, "msg": m} for t, l, m in health],
    }


SYSTEM = """You analyse one day of data from a home-made desk sonar (21.5 kHz Doppler, speaker + mic on a PC) and the room's loudness levels.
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


def api_key():
    key = os.environ.get("DESK_SONAR_ANTHROPIC_KEY")
    env = HERE / ".env"
    if not key and env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith(("ANTHROPIC_API_KEY=", "DESK_SONAR_ANTHROPIC_KEY=")):
                key = line.split("=", 1)[1].strip().strip('"').strip("'")
    return key or None


def analyze_day(store, day, force=False):
    if not force and store.q("SELECT 1 FROM reports WHERE day=?", (day,)):
        return {"skipped": "already analysed"}
    feats = features(store, day)
    if feats["coverage_pct"] < 5:
        return {"skipped": f"too little data ({feats['coverage_pct']}% of the day)"}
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
        messages=[{"role": "user", "content": "Data for " + day + ":\n" + json.dumps(feats, separators=(",", ":"))}],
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
    store.q("INSERT OR REPLACE INTO reports VALUES (?,?,?,?,?,?,?)",
            (day, time.time(), resp.model, tin, tout, cost, json.dumps(body)))
    return body
