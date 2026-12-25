"""Deep notes at three scales: a day (hour by hour), a month (day by day) and all time (month by month).

Python does the counting first, from every table in the database, so the model reads patterns instead of raw rows:
  * every motion event already carries a diagnosis (diagnose.py) with its evidence;
  * each slice (hour / day / month) is set against what is usual for it;
  * per-cause rhythms (which hours each cause shows up) expose things like an AC that only runs at night.
Claude Haiku 5.5 then writes the note in Indonesian with the evidence behind every claim.
Typical cost: Rp15-40 per note (measured cost is stored with each note in `reports`).
"""
import collections
import json
import statistics
import time

import analysis
import diagnose
import pcmon

HUMAN = {"person-desk", "typing", "person-room", "someone-away", "pet-or-small"}
ARTIFACT = {"glitch", "machine-timer"}
MAX_OUTPUT = 7000      # Indonesian runs long in tokens; a full note is usually 3-5K


def _r(x, d=1):
    return None if x is None else round(x, d)


def _med(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def _hm(t):
    return time.strftime("%H:%M", time.localtime(t))


def _day0(t):
    return time.mktime(time.localtime(t)[:3] + (0, 0, 0, 0, 0, -1))


# After 30 days only minutes are left of the detail (retention.py). These read both parts of a window as one table, where
# `n` says how many readings a row stands for, so a month that is half rolled up still weighs every reading once.
def _both(raw, minutes, per_minute, cols):
    return (f"(SELECT 1 AS n, {cols} FROM {raw} WHERE ts>=? AND ts<? UNION ALL "
            f"SELECT {per_minute}, {cols} FROM {minutes} WHERE ts>=? AND ts<?)")


def _avg(col):
    return f"SUM({col} * n) / SUM(({col} IS NOT NULL) * n)"


def _logged(store, t0, t1):
    """Seconds the sonar was measuring."""
    return store.q("SELECT (SELECT COUNT(*) FROM samples WHERE ts>=? AND ts<?) + (SELECT COALESCE(SUM(n), 0) FROM samples_min WHERE ts>=? AND ts<?)",
                   (int(t0), int(t1)) * 2)[0][0]


def _events(store, t0, t1):
    return store.q("SELECT start,end,max_speed,kind,kind_conf,kind_why,range_m,gesture,artifact,sig FROM events "
                   "WHERE start>=? AND start<? AND sim=0 ORDER BY start", (t0, t1))


def _sessions(times, gap=600):
    """Merge human events closer than `gap` s into desk/room sessions."""
    out = []
    for s, e in times:
        if out and s - out[-1][1] <= gap:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def _kind_block(evs):
    """Per cause: how many, when in the day, typical fingerprint numbers and two pieces of evidence."""
    by = collections.defaultdict(list)
    for s, e, v, k, c, why, rng, g, art, sig in evs:
        by[k or "undiagnosed"].append((s, e, v, c, why, rng, sig))
    out = []
    for k, xs in sorted(by.items(), key=lambda kv: -len(kv[1])):
        hours = collections.Counter(time.localtime(x[0]).tm_hour for x in xs)
        feats = [diagnose.sig_features(x[6]) for x in xs if x[6]]
        feats = [f for f in feats if f]
        out.append({
            "cause": k, "meaning": diagnose.KINDS.get(k, k), "n": len(xs),
            "counted_as_activity": k not in ARTIFACT,
            "by_hour": {f"{h:02d}": n for h, n in sorted(hours.items())},
            "median_s": _r(_med([x[1] - x[0] for x in xs])), "median_speed_ms": _r(_med([x[2] for x in xs]), 2),
            "median_conf": _r(_med([x[3] for x in xs]), 2),
            "ranges_m": sorted({round(x[5], 1) for x in xs if x[5] is not None})[:8] or None,
            "fingerprint_median": None if not feats else {
                "mirror": _r(_med([f["mirror"] for f in feats]), 2), "band_lit": _r(_med([f["width"] for f in feats]), 2),
                "shift_hz": _r(_med([f["shift_hz"] for f in feats])), "strength_db": _r(_med([f["strength_db"] for f in feats]))},
            "evidence": [f"{time.strftime('%m-%d %H:%M:%S', time.localtime(x[0]))}: {x[4]}" for x in (xs[0], xs[len(xs) // 2]) if x[4]][:2],
        })
    return out


def _odd(evs, limit=12):
    """The events most worth explaining: away-time movement, night activity, low-confidence and unexplained ones."""
    pick = []
    for s, e, v, k, c, why, rng, g, art, sig in evs:
        if k in ARTIFACT:
            continue
        hour = time.localtime(s).tm_hour
        score = (3 if k in ("someone-away", "unexplained") else 0) + (2 if hour < 5 and k in HUMAN | {"insect"} else 0) \
            + (1 if (c or 0) < 0.45 else 0) + (1 if k == "pet-or-small" else 0)
        if score:
            pick.append((score, s, {"when": time.strftime("%m-%d %H:%M:%S", time.localtime(s)), "cause": k,
                                    "conf": c, "s": _r(e - s), "speed_ms": _r(v, 2), "evidence": why}))
    pick.sort(key=lambda x: (-x[0], x[1]))
    return [p[2] for p in pick[:limit]]


def _pc_slice(store, t0, t1):
    p = store.q(f"SELECT COUNT(*), {_avg('cpu_load')}, MAX(cpu_temp), {_avg('gpu_load')}, MAX(gpu_hot), {_avg('ram_pct')}, "
                f"{_avg('wall_w')}, MAX(wall_w), {_avg('ssd_w')}, MAX(ssd_temp) FROM "
                + _both("pc", "pc_min", 6, "cpu_load, cpu_temp, gpu_load, gpu_hot, ram_pct, wall_w, ssd_w, ssd_temp"), (int(t0), int(t1)) * 2)[0]
    if not p[0]:
        return None
    return {"cpu_load": _r(p[1], 0), "cpu_temp_max": _r(p[2]), "gpu_load": _r(p[3], 0), "gpu_hot_max": _r(p[4]),
            "ram_pct": _r(p[5], 0), "wall_w": _r(p[6], 0), "wall_w_max": _r(p[7], 0), "ssd_write_mbs": _r(p[8], 2), "ssd_temp_max": _r(p[9])}


def _net_slice(store, t0, t1):
    g = store.q("SELECT SUM(avg * (n - lost)) / SUM(n - lost), MAX(max), SUM(lost) * 100.0 / SUM(n), SUM(n) FROM ("
                "SELECT 1 AS n, rtt IS NULL AS lost, rtt AS avg, rtt AS max FROM ping WHERE ts>=? AND ts<? AND target='1.1.1.1' UNION ALL "
                "SELECT n, lost, avg, max FROM ping_min WHERE ts>=? AND ts<? AND target='1.1.1.1')", (t0, t1) * 2)[0]
    if not g[3]:
        return None
    sp = [x[0] for x in store.q("SELECT down FROM speed WHERE ts>=? AND ts<? AND err IS NULL", (t0, t1))]
    fails = store.q("SELECT COUNT(*) FROM speed WHERE ts>=? AND ts<? AND err IS NOT NULL", (t0, t1))[0][0]
    return {"ping_ms": _r(g[0]), "ping_max_ms": _r(g[1], 0), "loss_pct": _r(g[2], 2), "down_mbps_median": _r(_med(sp), 0),
            "down_mbps_min": _r(min(sp), 0) if sp else None, "speedtest_fails": fails}


def _sound_slice(store, t0, t1):
    a = store.q(f"SELECT {_avg('low')}, {_avg('mid')}, {_avg('high')}, MAX(mid_peak), MAX(high_peak) FROM "
                + _both("audio", "audio_min", 60, "low, mid, high, mid_peak, high_peak"), (int(t0), int(t1)) * 2)[0]
    return None if a[0] is None else {"low": _r(a[0]), "mid": _r(a[1]), "high": _r(a[2]), "mid_peak": _r(a[3]), "high_peak": _r(a[4])}


def _energy(store, t0, t1):
    kwh, peak, secs = pcmon._kwh(store, t0, t1)
    return {"kwh": _r(kwh, 3), "rp": round(kwh * pcmon.cfg(store, "tariff_rp")), "peak_w": _r(peak, 0), "logged_h": _r(secs / 3600)}


def _counts(evs):
    return dict(collections.Counter(x[3] or "undiagnosed" for x in evs).most_common())


def _human_times(evs):
    return [(s, e) for s, e, v, k, *_ in evs if k in HUMAN]


def _outages(store, t0, t1):
    """Runs of >=30 s with every ping to 1.1.1.1 lost, one that is still going on included."""
    rows = store.q("SELECT ts, ts AS until, rtt IS NULL FROM ping WHERE ts>=? AND ts<? AND target='1.1.1.1' UNION ALL "
                   "SELECT ts, ts + 60, lost = n FROM ping_min WHERE ts>=? AND ts<? AND target='1.1.1.1' ORDER BY ts", (t0, t1) * 2)
    runs, up = [], True
    for ts, until, lost in rows:
        if lost and up:
            runs.append([ts, until])
        elif lost:
            runs[-1][1] = until
        up = not lost
    return [{"from": _hm(a), "min": _r((b - a) / 60)} for a, b in runs if b - a >= 30]


def _echo_change(store, t0, t1):
    import numpy as np
    first = store.q("SELECT prof FROM echo WHERE ts>=? AND ts<? ORDER BY ts LIMIT 1", (t0, t1))
    last = store.q("SELECT prof FROM echo WHERE ts>=? AND ts<? ORDER BY ts DESC LIMIT 1", (t0, t1))
    if not first or not last:
        return None
    dec = lambda b: np.frombuffer(b, np.uint8) / 255 * 60 - 60
    a, b = dec(first[0][0]), dec(last[0][0])
    n = min(len(a), len(b))                     # older profiles reached further (6.5 m)
    d = b[:n] - a[:n]
    ch = [{"m": round((i + 0.5) * 0.05, 2), "db": round(float(d[i]), 1)} for i in range(6, len(d))
          if abs(d[i]) >= 6 and abs(d[i]) == np.abs(d[max(0, i - 3):i + 4]).max()]
    return {"changed_between_first_and_last_profile": sorted(ch, key=lambda x: -abs(x["db"]))[:5]}


# ---------------------------------------------------------------- the three scopes
def day_digest(store, day):
    t0 = time.mktime(time.strptime(day, "%Y-%m-%d")); t1 = min(t0 + 86400, time.time())
    evs = _events(store, t0, t1)
    hours = []
    for h in range(24):
        a, b = t0 + h * 3600, t0 + (h + 1) * 3600
        if a >= t1:
            break
        logged = _logged(store, a, b)
        if not logged:
            continue
        he = [x for x in evs if a <= x[0] < b]
        hk = ",".join("'%s'" % k for k in HUMAN)
        usual = [store.q(f"SELECT COUNT(*) FROM events WHERE start>=? AND start<? AND sim=0 AND kind IN ({hk})",
                         (a - k * 86400, b - k * 86400))[0][0] for k in range(1, 8)]
        top = store.q("SELECT name, ROUND(AVG(cpu),1) FROM procs WHERE ts>=? AND ts<? GROUP BY name ORDER BY SUM(cpu) DESC LIMIT 1", (int(a), int(b)))
        pr = store.q("SELECT state FROM presence WHERE ts<? ORDER BY ts DESC LIMIT 1", (b,))
        hours.append({"h": f"{h:02d}", "logged_min": round(logged / 60), "causes": _counts(he),
                      "human_events_usual_7d": _r(_med(usual)), "sound": _sound_slice(store, a, b), "pc": _pc_slice(store, a, b),
                      "net": _net_slice(store, a, b), "top_program": top[0][0] if top else None, "phone": pr[0][0] if pr else None})
    sess = _sessions(_human_times(evs))
    return {
        "scope": "day", "day": day, "weekday": time.strftime("%A", time.localtime(t0 + 43200)),
        "hours": hours, "causes": _kind_block(evs), "worth_explaining": _odd(evs),
        "human_sessions": [{"from": _hm(s), "to": _hm(e), "min": _r((e - s) / 60)} for s, e in sess][:20],
        "first_human": _hm(sess[0][0]) if sess else None, "last_human": _hm(sess[-1][1]) if sess else None,
        "energy": _energy(store, t0, t1), "pc_day": _pc_slice(store, t0, t1), "net_day": _net_slice(store, t0, t1),
        "outages": _outages(store, t0, t1)[:10], "echo": _echo_change(store, t0, t1),
        "presence_changes": [{"t": _hm(t), "state": s} for t, s in store.q("SELECT ts, state FROM presence WHERE ts>=? AND ts<?", (t0, t1))][:20],
        "alerts": [{"t": _hm(t), "title": ti} for t, ti in store.q("SELECT ts, title FROM alerts WHERE ts>=? AND ts<?", (t0, t1))][:15],
        "weather": _weather(store, t0, t1),
        "previous_day": _day_row(store, t0 - 86400),
    }


def _weather(store, t0, t1):
    w = store.q("SELECT AVG(temp), MIN(temp), MAX(temp), AVG(rh) FROM weather WHERE ts>=? AND ts<?", (t0, t1))[0]
    aq = store.q("SELECT AVG(aqi), MAX(aqi) FROM airq WHERE ts>=? AND ts<?", (t0, t1))[0]
    qk = store.q("SELECT mag, km_home, felt FROM quakes WHERE ts>=? AND ts<? AND (km_home<400 OR felt IS NOT NULL)", (t0, t1))
    return {"temp_avg": _r(w[0]), "temp_min": _r(w[1]), "temp_max": _r(w[2]), "rh": _r(w[3], 0), "aqi_avg": _r(aq[0], 0),
            "aqi_max": _r(aq[1], 0), "quakes_near": [{"mag": m, "km": _r(k, 0), "felt": bool(f)} for m, k, f in qk][:5]}


def _day_row(store, t0):
    t1 = min(t0 + 86400, time.time())
    logged = _logged(store, t0, t1)
    if not logged:
        return None
    evs = _events(store, t0, t1)
    c = _counts(evs)
    sess = _sessions(_human_times(evs))
    night = sum(1 for x in evs if x[3] in HUMAN | {"insect", "unexplained"} and time.localtime(x[0]).tm_hour < 5)
    pc, net = _pc_slice(store, t0, t1) or {}, _net_slice(store, t0, t1) or {}
    snd = _sound_slice(store, t0, t1) or {}
    home = store.q("SELECT state FROM presence WHERE ts<? ORDER BY ts DESC LIMIT 1", (t1,))
    return {"date": time.strftime("%Y-%m-%d %a", time.localtime(t0 + 43200)), "coverage_pct": round(logged / 864),
            "human": sum(v for k, v in c.items() if k in HUMAN), "causes": c, "night_events": night,
            "first_human": _hm(sess[0][0]) if sess else None, "last_human": _hm(sess[-1][1]) if sess else None,
            "human_session_min": _r(sum(e - s for s, e in sess) / 60),
            "rp": _energy(store, t0, t1)["rp"], "wall_w": pc.get("wall_w"), "cpu_temp_max": pc.get("cpu_temp_max"),
            "gpu_hot_max": pc.get("gpu_hot_max"), "ssd_write_mbs": pc.get("ssd_write_mbs"),
            "ping_ms": net.get("ping_ms"), "loss_pct": net.get("loss_pct"), "down_mbps": net.get("down_mbps_median"),
            "outage_min": _r(sum(o["min"] for o in _outages(store, t0, t1))), "sound_mid": snd.get("mid"),
            "phone_last": home[0][0] if home else None}


def month_digest(store, month):
    y, m = map(int, month.split("-"))
    t0 = time.mktime((y, m, 1, 0, 0, 0, 0, 0, -1))
    t1 = min(time.mktime((y + (m == 12), m % 12 + 1, 1, 0, 0, 0, 0, 0, -1)), time.time())
    days, t = [], t0
    while t < t1:
        r = _day_row(store, t)
        if r:
            days.append(r)
        t = _day0(t + 86400 + 3600)
    evs = _events(store, t0, t1)
    def avg(key, rows):
        return _r(_med([d[key] for d in rows]))
    wk = [d for d in days if d["date"][-3:] not in ("Sat", "Sun")]
    we = [d for d in days if d["date"][-3:] in ("Sat", "Sun")]
    keys = ("human", "night_events", "human_session_min", "rp", "wall_w", "ping_ms", "sound_mid")
    return {"scope": "month", "month": month, "days_logged": len(days), "days": days,
            "weekday_median": {k: avg(k, wk) for k in keys} if wk else None,
            "weekend_median": {k: avg(k, we) for k in keys} if we else None,
            "causes": _kind_block(evs), "worth_explaining": _odd(evs, 10),
            "energy": _energy(store, t0, t1), "previous_month": _month_row(store, y, m - 1) if m > 1 else _month_row(store, y - 1, 12)}


def _month_row(store, y, m):
    t0 = time.mktime((y, m, 1, 0, 0, 0, 0, 0, -1))
    t1 = min(time.mktime((y + (m == 12), m % 12 + 1, 1, 0, 0, 0, 0, 0, -1)), time.time())
    logged = _logged(store, t0, t1)
    if not logged:
        return None
    evs = _events(store, t0, t1)
    c = _counts(evs)
    pc, net = _pc_slice(store, t0, t1) or {}, _net_slice(store, t0, t1) or {}
    return {"month": f"{y}-{m:02d}", "logged_days": _r(logged / 86400), "events_by_cause": c,
            "human": sum(v for k, v in c.items() if k in HUMAN), "energy": _energy(store, t0, t1),
            "cpu_temp_max": pc.get("cpu_temp_max"), "wall_w": pc.get("wall_w"), "ping_ms": net.get("ping_ms"),
            "loss_pct": net.get("loss_pct"), "down_mbps": net.get("down_mbps_median")}


def all_digest(store):
    now = time.time()
    first = store.q("SELECT COALESCE((SELECT MIN(ts) FROM samples_min), (SELECT MIN(ts) FROM samples))")[0][0] or now
    lt = time.localtime(first)
    months, y, m = [], lt.tm_year, lt.tm_mon
    while (y, m) <= time.localtime(now)[:2]:
        r = _month_row(store, y, m)
        if r:
            months.append(r)
        y, m = (y + (m == 12), m % 12 + 1)
    evs = _events(store, first, now)
    # the room's rhythm: per cause, share of its events in each hour of the day, over everything logged
    rhythm = collections.defaultdict(lambda: [0] * 24)
    wd = collections.defaultdict(lambda: [0] * 7)
    for s, e, v, k, *_ in evs:
        lt = time.localtime(s)
        rhythm[k or "undiagnosed"][lt.tm_hour] += 1
        if k in HUMAN:
            wd["human"][lt.tm_wday] += 1
    days = []
    t = _day0(first)
    while t < now:
        r = _day_row(store, t)
        if r:
            days.append(r)
        t = _day0(t + 86400 + 3600)
    rec = lambda key, rev=True: max(((d[key], d["date"]) for d in days if d.get(key) is not None), default=None) if rev \
        else min(((d[key], d["date"]) for d in days if d.get(key) is not None), default=None)
    pc = _pc_slice(store, first, now) or {}
    sp = store.q("SELECT MIN(down), MAX(down), COUNT(*) FROM speed WHERE err IS NULL")[0]
    return {
        "scope": "all", "since": time.strftime("%Y-%m-%d %H:%M", time.localtime(first)), "days_covered": _r((now - first) / 86400),
        "months": months, "causes_total": _counts(evs), "causes": _kind_block(evs),
        "rhythm_by_hour": {k: v for k, v in rhythm.items() if sum(v) >= 5},
        "human_by_weekday_mon_to_sun": wd.get("human"),
        "records": {"busiest_human_day": rec("human"), "most_night_events": rec("night_events"), "costliest_day_rp": rec("rp"),
                    "longest_outage_min": rec("outage_min"), "hottest_cpu_c": pc.get("cpu_temp_max"), "hottest_gpu_hotspot_c": pc.get("gpu_hot_max"),
                    "max_wall_w": pc.get("wall_w_max"), "slowest_download_mbps": _r(sp[0], 0), "fastest_download_mbps": _r(sp[1], 0),
                    "speed_tests": sp[2]},
        "days": [{k: d[k] for k in ("date", "coverage_pct", "human", "night_events", "first_human", "last_human", "rp", "outage_min")} for d in days][-45:],
        "artifacts_caught": dict(store.q("SELECT artifact, COUNT(*) FROM events WHERE artifact IS NOT NULL GROUP BY artifact")),
        "echo_room": _echo_change(store, first, now),
        "total_energy": _energy(store, first, now),
        "notes_written": store.q("SELECT COUNT(*), COALESCE(SUM(cost_usd),0) FROM reports")[0],
    }


# ---------------------------------------------------------------- the note
SYSTEM = """You are the analyst of "Uranium", an always-on home PC in Indonesia that watches itself and the room around its desk.
You get one JSON digest for a DAY (hour by hour), a MONTH (day by day) or ALL TIME (month by month). Python already did the counting.
Write a deep, specific diagnostic note. The owner explicitly does NOT want generic notes: read every slice, compare it with its
usual/neighbour, and say what the numbers reveal about this room and this PC.

How the sensors work, so your reasoning is physically right:
- Doppler sonar: 21.5 kHz carrier from the desk speaker, heard by the desk mic. It reacts to MOVING or VIBRATING matter within about
  0.3-3 m. Each motion event has already been diagnosed from its fingerprint + context ("causes"):
  * one-sided shift (mirror < 0.5) = a reflector really moving: person-desk, person-room, someone-away (phone was away), pet-or-small.
  * mirrored, narrow = the echo strength wobbles but nothing travels: "flutter" (fan/AC airflow, vibration, curtain) or "insect".
  * broadband (band_lit >= 0.25) = an impulsive sound, not motion: "typing" (keyboard/mouse used within seconds), "sound".
  * "glitch" (audio dropout under CPU load) and "machine-timer" (repeats on the same second every minute) are artifacts, not counted.
  Each cause comes with by_hour counts, fingerprint medians and evidence lines. Confidence is in kind_conf/median_conf (0-1).
- Room sound: loudness only (dBFS; low 60-300 Hz fans/traffic, mid 300-3000 Hz voices/TV, high 3-10 kHz hiss/clatter). Nothing recorded.
- Echo: a 22-23.5 kHz chirp measures distances of surfaces; "changed" means a surface at that distance appeared/disappeared (door, furniture).
- PC: LibreHardwareMonitor sensors; wall_w and rp are ESTIMATES from CPU+GPU package power, PLN 900 VA tariff.
- Network: ping to 1.1.1.1 every 5 s, Cloudflare speed tests. Phone presence via Tailscale (home/away/unknown).

What a great note does:
- Tells the story of the room: its rhythm (when people are there, first/last activity, sessions), what non-human things move it
  (e.g. flutter concentrated 22:00-06:00 with low sound = AC or fan running at night), and how today/this month differs from usual.
- Diagnoses causes with a verdict per cause: is it what the label says? Use by_hour, fingerprint, ranges, phone presence and sound to
  confirm or doubt it, and say how sure you are. Movement while the phone was away is someone else (family, guest) or a pet; say which
  numbers lean which way. Insects: weak (strength < 10 dB), short, near, often night. Pets: fast short one-sided moves low and erratic.
- Explains the worth_explaining events one by one with the most likely physical cause and an honest confidence. Never supernatural:
  if the owner might wonder about ghosts, say plainly what physics fits better and why.
- Connects sources: CPU/GPU load vs typing/person-desk (someone using the PC), power cost vs sessions, ping spikes vs speed tests,
  room loudness vs events, night activity vs presence.
- Numbers over adjectives; every claim names the number or evidence behind it. If data is thin (coverage), say so in data_quality.
- Casual Indonesian (gw/lu), clear and specific. Every text value in Indonesian even though keys are English.
Length (hard limits, keep it dense): headline <= 12 words; summary <= 3 sentences; room_story <= 4 sentences; 3-5 patterns,
3-6 diagnoses, up to 5 anomalies, up to 4 tips; every text/verdict/evidence field <= 2 short sentences; pc/power/network/compare
1-2 sentences each. Evidence fields quote numbers, not prose."""

SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["headline", "summary", "room_story", "patterns", "diagnosis", "anomalies", "pc", "power", "network", "compare", "tips", "data_quality"],
    "properties": {
        "headline": {"type": "string"}, "summary": {"type": "string"}, "room_story": {"type": "string"},
        "patterns": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["title", "text", "evidence"],
                     "properties": {"title": {"type": "string"}, "text": {"type": "string"}, "evidence": {"type": "string"}}}},
        "diagnosis": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                      "required": ["cause", "count", "verdict", "confidence", "evidence"],
                      "properties": {"cause": {"type": "string"}, "count": {"type": "integer"}, "verdict": {"type": "string"},
                                     "confidence": {"type": "string", "enum": ["low", "medium", "high"]}, "evidence": {"type": "string"}}}},
        "anomalies": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                      "required": ["when", "what", "likely", "confidence", "evidence"],
                      "properties": {"when": {"type": "string"}, "what": {"type": "string"}, "likely": {"type": "string"},
                                     "confidence": {"type": "string", "enum": ["low", "medium", "high"]}, "evidence": {"type": "string"}}}},
        "pc": {"type": "string"}, "power": {"type": "string"}, "network": {"type": "string"}, "compare": {"type": "string"},
        "tips": {"type": "array", "items": {"type": "string"}}, "data_quality": {"type": "string"},
    },
}


def write_note(store, scope, key=None):
    """Write and save one note, which costs money. `key` is its day or month; without one it is the month so far."""
    k = analysis.api_key()
    if not k:
        return {"skipped": analysis.NO_KEY}
    if scope == "day":
        d = day_digest(store, key)
        if not d["hours"]:
            return {"skipped": "nothing logged that day"}
    elif scope == "month":
        key = key or time.strftime("%Y-%m")
        d = month_digest(store, key)
    else:
        key = time.strftime("%Y-%m-%d")
        d = all_digest(store)
    import anthropic
    client = anthropic.Anthropic(api_key=k, timeout=180, max_retries=2)
    resp = client.messages.create(
        model=analysis.MODEL, max_tokens=MAX_OUTPUT, thinking={"type": "disabled"},
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
        system=SYSTEM,
        messages=[{"role": "user", "content": json.dumps(d, separators=(",", ":"), ensure_ascii=False)}],
    )
    if resp.stop_reason == "refusal":
        body = {"headline": "(ditolak model)", "summary": "", "error": "refusal"}
    else:
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        try:
            body = json.loads(text)
        except json.JSONDecodeError:
            body = {"headline": "(catatan kepotong)", "summary": "", "error": resp.stop_reason}
    tin, tout = resp.usage.input_tokens, resp.usage.output_tokens
    cost = tin * analysis.PRICE_IN / 1e6 + tout * analysis.PRICE_OUT / 1e6
    body["_meta"] = {"scope": scope, "key": key, "input_tokens": tin, "output_tokens": tout,
                     "cost_idr": round(cost * analysis.IDR_PER_USD, 1),
                     "causes": {c["cause"]: c["n"] for c in d.get("causes", [])}}
    store.q("INSERT OR REPLACE INTO reports VALUES (?,?,?,?,?,?,?)", (f"{scope}:{key}", time.time(), resp.model, tin, tout, cost, json.dumps(body, ensure_ascii=False)))
    return body


def due(store, now):
    """The notes to write now. After 06:00: yesterday's, unless it has one or nothing was logged; the month so far (on the
    1st: the month that just ended) once a day; everything once a week, on Monday."""
    lt = time.localtime(now)
    if lt.tm_hour < 6:
        return []
    day0 = _day0(now)
    today, yesterday = time.strftime("%Y-%m-%d", lt), time.strftime("%Y-%m-%d", time.localtime(day0 - 43200))
    month, jobs = yesterday[:7], []
    if _logged(store, day0 - 86400, day0) and not store.q("SELECT 1 FROM reports WHERE day=?", (f"day:{yesterday}",)):
        jobs.append(("day", yesterday))
    if not store.q("SELECT 1 FROM reports WHERE day=? AND created>?", (f"month:{month}", now - 20 * 3600)):
        jobs.append(("month", month))
    last = store.q("SELECT day, created FROM reports WHERE day LIKE 'all:%' ORDER BY created DESC LIMIT 1")
    if not last or now - last[0][1] > 6.5 * 86400 or (lt.tm_wday == 0 and last[0][0] != f"all:{today}"):
        jobs.append(("all", today))
    return jobs


def write_due(store, now):
    """One that fails is tried again in 15 minutes and does not hold up the others."""
    if not analysis.api_key():
        return
    for scope, key in due(store, now):
        try:
            m = write_note(store, scope, key).get("_meta", {})
            store.health("info", f"{scope} note {key}: {m.get('input_tokens')} in / {m.get('output_tokens')} out tokens, ~Rp{m.get('cost_idr')}")
        except Exception as e:
            store.health("error", f"{scope} note failed: {e!r}")


def scheduler(store):
    while True:
        try:
            write_due(store, time.time())
        except Exception as e:
            store.health("error", f"notes failed: {e!r}")
        time.sleep(900)
