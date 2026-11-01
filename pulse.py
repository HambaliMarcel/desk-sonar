"""Pulse: every 10 minutes Claude Haiku 5.5 reads everything logged in the last window and writes a short live note.

Every source goes in, as numbers: sonar events and motion, room loudness, the chirp echo profile, PC sensors,
power cost, top programs, ping and speed tests, phone presence, alerts, weather, air quality and earthquakes.
Each number comes with what is usual for this hour (last 7 days), so the model can tell odd from normal.

Cost control:
  * a window where nothing changed (empty room, steady PC, clean network) is skipped without calling the model,
    with a heartbeat call at most every 3 h so the feed never goes silent for long;
  * one compact JSON digest (~2-4K tokens), thinking off, effort low, short structured output;
  * the instructions are cached for an hour (cache reads are 0.1x);
  * a daily cap in rupiah (setting `pulse_cap_idr`, default 1500) after which windows are skipped.
Measured cost is stored per call in the `pulses` table.
"""
import json
import threading
import time

import analysis
import echo

WINDOW_S = 600
HEARTBEAT_S = 3 * 3600
CAP_IDR = 1500
MAX_OUTPUT = 900
SPEECH_CHARS = 12000      # a whole 10-minute conversation (~4k tokens, ~Rp7 on Haiku); speech never triggers a note alone
LAG_S = 150               # notes run 2.5 min after their window, once its transcript is in
# Haiku 5.5 USD per million tokens (prompt under 100K): input, output, 1-hour cache write (2x), cache read (0.1x)
P_IN, P_OUT, P_WRITE, P_READ = analysis.PRICE_IN, analysis.PRICE_OUT, analysis.PRICE_IN * 2, analysis.PRICE_IN * 0.1


def _r(x, d=1):
    return None if x is None else round(x, d)


def _t(ts):
    return time.strftime("%H:%M", time.localtime(ts))


SYSTEM = """You are the live voice of "Uranium", an always-on home PC in Indonesia, that watches itself and the room around it.
Every 10 minutes you get one JSON digest of what was logged in that window, each number next to what is usual for this hour
over the last 7 days ("usual"), plus today's totals and your own last few notes. Write one short live note.

Sensors, so you read them right:
- Each sonar event carries "cause" (already diagnosed from its Doppler fingerprint + context, with evidence): person-desk, typing,
  person-room, someone-away (phone away), pet-or-small, faint (small thing close or person far), flutter (airflow/vibration/insect
  wings: echo wobbles, nothing travels), insect, sound (impulsive sound, not motion). Use it, and say when the evidence is weak.
- sonar: a 21.5 kHz Doppler carrier from the desk speaker, heard by the desk mic. It only sees MOVING matter, roughly 0.3-3 m
  away, and tells toward/away and speed. "events" are movements; gesture names (push, pull, wave) come from the Doppler shape;
  range_m is how far away it moved, from the echo ranging. It cannot see through walls or recognise people.
- echo: a 22.1-23.5 kHz chirp every 80 ms gives the room's echo profile: "reflectors" are surfaces at those distances from the PC
  (desk, walls, furniture). Distance only, no direction. "changed" lists echoes that grew or faded versus 24 h ago: something
  was moved, a door opened or closed, or someone is standing there.
- room_sound: loudness in dB re full scale (low 60-300 Hz = fans, traffic, bass; mid 300-3000 Hz = voices, TV; high 3-10 kHz =
  hiss, clatter).
- speech: what was said near the desk mic, transcribed locally (Whisper small, Indonesian; no audio is kept). Lines can be
  misheard, cut mid-word, or come from a TV/video; voices are not identified, so don't name speakers. Use it as context (people
  talking, a call, a video playing, someone asking about something), quote at most a few words, and never invent what was said.
- sounds_heard: YAMNet labels (AudioSet classes) for what the mic heard, seconds and confidence, kind = person / animal / household /
  machine / media / weather / other. Sonar event causes already use these (see "heard" in the evidence). Tie motion to sound when the
  times match (footsteps with person-room motion, a cat meow with pet-or-small); a label is what a sound resembles, not proof.
- pc: LibreHardwareMonitor sensors (temps in C, loads in %, fans in RPM, volts, SSD writes in MB/s). wall_w is ESTIMATED from CPU+GPU
  package power plus overhead, not metered; cost uses the PLN 900 VA tariff.
- network: ping to the router and 1.1.1.1 every 5 s, Cloudflare speed test every 10 min (the line is unlimited).
- presence: the owner's iPhone over Tailscale: home (on the home Wi-Fi), away, or unknown. Motion while away is someone or something else.
- outside: weather, air quality (US AQI), BMKG earthquakes with distance from home.
- health: raw service log lines. Audio dropouts under heavy CPU load can fake sonar motion; those are already filtered out as artifacts.

How to write:
- Casual Indonesian (gw/lu), like a sharp friend glancing at the instruments. Every text value in Indonesian, even though keys are English.
- Lead with what is NEW or DIFFERENT from usual. Skip anything normal. Numbers over adjectives.
- The best notes connect sources: motion at 0.6 m right when CPU load and mid loudness jumped = someone at the desk working or gaming;
  a ping spike during a speed test is self-inflicted; GPU hot with fans at 0 RPM is worth a look; SSD writing a lot while the room is
  empty = a background job; an echo that faded at 2.2 m with no motion = a door or object moved earlier; extrapolate cost per month
  when power changed. Physics and plain reasoning, never paranormal.
- Only claim what the numbers show. A guess must say it is a guess and name the number behind it.
- Don't repeat your previous notes; if the same thing is still going on, say how it developed ("masih", "naik", "udah turun").
- Use level "wow" only for something genuinely surprising or delightful, "warn" only for something that needs action now
  (temps near limits, RAM full, internet down, motion while away), "watch" for a trend to keep an eye on.
- headline: at most 10 words. summary: at most 2 sentences. insights: 1-4 items, each one sentence of at most 28 words.
- If the window is quiet, say so in the headline and give one useful observation at most."""

SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["headline", "mood", "summary", "insights"],
    "properties": {
        "headline": {"type": "string"},
        "mood": {"type": "string", "enum": ["calm", "normal", "busy", "attention"]},
        "summary": {"type": "string"},
        "insights": {"type": "array", "items": {"type": "object", "additionalProperties": False,
            "required": ["area", "level", "text"],
            "properties": {"area": {"type": "string", "enum": ["room", "echo", "you", "pc", "power", "network", "outside"]},
                           "level": {"type": "string", "enum": ["good", "info", "watch", "warn", "wow"]},
                           "text": {"type": "string"}}}},
    },
}


class Pulse(threading.Thread):
    def __init__(self, store, engine, intel):
        super().__init__(daemon=True)
        self.store, self.engine, self.intel = store, engine, intel
        self.lock = threading.Lock()
        self.usual_cache = (None, None)       # (hour key, usual values)
        self.last_digest = None
        self.status = {"state": "starting"}
        with store.lock:
            store.db.execute("CREATE TABLE IF NOT EXISTS pulses(ts REAL PRIMARY KEY, t0 REAL, t1 REAL, model TEXT, "
                             "tin INTEGER, tout INTEGER, cache_w INTEGER, cache_r INTEGER, cost_usd REAL, why TEXT, body TEXT)")

    # settings -------------------------------------------------------------
    def on(self):
        return self.store.setting("pulse", "on") != "off"

    def cap(self):
        try:
            return float(self.store.setting("pulse_cap_idr", str(CAP_IDR)))
        except ValueError:
            return CAP_IDR

    def spent_today(self):
        day0 = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
        r = self.store.q("SELECT COUNT(*), COALESCE(SUM(cost_usd),0) FROM pulses WHERE ts>=?", (day0,))[0]
        return r[0], r[1] * analysis.IDR_PER_USD

    # loop -----------------------------------------------------------------
    def run(self):
        time.sleep(90)                                    # let the sensors fill a little after a restart
        nxt = (time.time() // WINDOW_S + 1) * WINDOW_S    # windows end on :00, :10, :20 ...
        while True:
            # the note waits LAG_S past the window so that window's 10-minute transcript (transcribe.py, cut on the
            # same boundaries) has been written; it still covers exactly t1-10 min .. t1
            time.sleep(max(1, nxt + LAG_S - time.time()))
            t1 = nxt
            nxt += WINDOW_S
            try:
                self.tick(t1 - WINDOW_S, t1)
            except Exception as e:
                self.status = {"state": "error", "t": time.time(), "why": repr(e)[:200]}
                self.store.health("warn", f"pulse failed: {e!r}")

    def tick(self, t0, t1, force=False):
        with self.lock:
            if not force and not self.on():
                self.status = {"state": "off", "t": time.time()}
                return self.status
            d = self.digest(t0, t1)
            why = self.novelty(d)
            last = self.store.q("SELECT MAX(ts) FROM pulses")[0][0] or 0
            if not why and time.time() - last >= HEARTBEAT_S and d["sonar"]["logged_min"] > 1:
                why = ["heartbeat (3 h without a note)"]
            n, spent = self.spent_today()
            if not force and not why:
                self.status = {"state": "skipped", "t": time.time(), "why": "quiet: nothing changed"}
                self._count_skip()
                self.last_digest = d
                return self.status
            if not force and spent >= self.cap():
                self.status = {"state": "skipped", "t": time.time(), "why": f"daily cap reached (Rp{spent:.0f} of Rp{self.cap():.0f})"}
                self._count_skip()
                return self.status
            d["why_now"] = why or ["asked from the dashboard"]
            body = self.call(d, t0, t1, why or ["manual"])
            self.last_digest = d
            self.status = {"state": "ok", "t": time.time()}
            return body

    def _count_skip(self):
        day = time.strftime("%Y-%m-%d")
        k, v = self.store.setting("pulse_skips", f"{day}:0").split(":")
        self.store.set_setting("pulse_skips", f"{day}:{int(v) + 1 if k == day else 1}")

    def skips_today(self):
        k, v = self.store.setting("pulse_skips", "x:0").split(":")
        return int(v) if k == time.strftime("%Y-%m-%d") else 0

    # what changed ----------------------------------------------------------
    def novelty(self, d):
        why = []
        s, pc, net, prev = d["sonar"], d.get("pc"), d.get("network"), self.last_digest
        if s["events"]:
            why.append(f"{len(s['events'])} motion events")
        if d["health"]:
            why.append("service warnings")
        if d["presence"]["changes"]:
            why.append("phone presence changed")
        if d["alerts"]:
            why.append("alerts fired")
        if d["outside"].get("quakes"):
            why.append("earthquake")
        if d["echo"].get("changed"):
            why.append("room echo changed")
        rs, ru = d["room_sound"], d["usual"].get("room_sound") or {}
        if rs.get("mid") is not None and ru.get("mid") is not None and rs["mid"] > ru["mid"] + 10:
            why.append("room much louder than usual")
        if pc:
            if (pc["cpu_temp"]["max"] or 0) >= 90 or (pc["gpu_hotspot_max"] or 0) >= 95 or (pc["ram_pct"]["max"] or 0) >= 90:
                why.append("PC near its limits")
            if prev and prev.get("pc"):
                p = prev["pc"]
                if abs((pc["cpu_load"]["avg"] or 0) - (p["cpu_load"]["avg"] or 0)) >= 20 or \
                   abs((pc["gpu_load"]["avg"] or 0) - (p["gpu_load"]["avg"] or 0)) >= 25:
                    why.append("load changed")
                w0, w1 = p["wall_w"]["avg"] or 0, pc["wall_w"]["avg"] or 0
                if w0 and abs(w1 - w0) / w0 >= 0.3:
                    why.append("power draw changed")
                old = {x["name"] for x in p["top_programs"][:3]}
                new = [x["name"] for x in pc["top_programs"][:3] if x["cpu_avg"] >= 10 and x["name"] not in old]
                if new:
                    why.append("new busy program: " + ", ".join(new))
        if net:
            for k in ("router", "internet"):
                v = net.get(k) or {}
                if (v.get("loss_pct") or 0) >= 2:
                    why.append(f"packet loss to {k}")
            u = (d["usual"].get("ping_internet_ms") or 0)
            v = (net.get("internet") or {}).get("avg_ms")
            if u and v and v > max(2 * u, u + 15):
                why.append("ping much higher than usual")
            for t in net.get("speedtests", []):
                if t.get("error") or (d["usual"].get("down_mbps") and t["down"] < 0.5 * d["usual"]["down_mbps"]):
                    why.append("slow or failed speed test")
                    break
        return why

    # the digest --------------------------------------------------------------
    def usual(self, t1):
        """Typical values for this hour of the day over the last 7 days (cached per hour)."""
        hk = int(t1 // 3600)
        if self.usual_cache[0] == hk:
            return self.usual_cache[1]
        hr = time.strftime("%H", time.localtime(t1))
        since = t1 - 7 * 86400
        q, out = self.store.q, {}
        a = q("SELECT AVG(low), AVG(mid), AVG(high) FROM audio WHERE ts>=? AND strftime('%H', ts, 'unixepoch', 'localtime')=?", (int(since), hr))[0]
        out["room_sound"] = None if a[0] is None else {"low": _r(a[0]), "mid": _r(a[1]), "high": _r(a[2])}
        m = q("SELECT COUNT(*), SUM(motion) FROM samples WHERE ts>=? AND strftime('%H', ts, 'unixepoch', 'localtime')=?", (int(since), hr))[0]
        out["motion_s_per_10min"] = _r((m[1] or 0) / max(1, m[0]) * 600) if m[0] else None
        p = q("SELECT AVG(cpu_load), AVG(cpu_temp), AVG(gpu_load), AVG(gpu_temp), AVG(ram_pct), AVG(wall_w), AVG(ssd_w) FROM pc "
              "WHERE ts>=? AND strftime('%H', ts, 'unixepoch', 'localtime')=?", (int(since), hr))[0]
        if p[0] is not None:
            out["pc"] = {"cpu_load": _r(p[0], 0), "cpu_temp": _r(p[1]), "gpu_load": _r(p[2], 0), "gpu_temp": _r(p[3]),
                         "ram_pct": _r(p[4], 0), "wall_w": _r(p[5], 0), "ssd_write_mbs": _r(p[6], 2)}
        g = q("SELECT AVG(rtt) FROM ping WHERE ts>=? AND target='1.1.1.1' AND rtt IS NOT NULL", (since,))[0][0]
        out["ping_internet_ms"] = _r(g)
        sp = sorted(x[0] for x in q("SELECT down FROM speed WHERE ts>=? AND err IS NULL", (since,)))
        out["down_mbps"] = _r(sp[len(sp) // 2], 0) if sp else None
        self.usual_cache = (hk, out)
        return out

    def digest(self, t0, t1):
        q = self.store.q
        lt = time.localtime(t1)
        d = {"window": f"{_t(t0)}-{_t(t1)}", "local_time": time.strftime("%A %Y-%m-%d %H:%M", lt), "usual": self.usual(t1)}

        # sonar
        sm = q("SELECT COUNT(*), SUM(motion), AVG(carrier_db), AVG(score), MAX(score) FROM samples WHERE ts>=? AND ts<?", (int(t0), int(t1)))[0]
        evs = q("SELECT start,end,max_speed,approach_s,recede_s,gesture,range_m,kind,kind_conf,kind_why FROM events "
                "WHERE start>=? AND start<? AND sim=0 AND artifact IS NULL ORDER BY start", (t0, t1))
        allst = [e[0] for e in q("SELECT start FROM events WHERE start>=? AND start<? AND sim=0 AND artifact IS NULL", (t0 - 1800, t1))]
        events = []
        for s, e, v, a, r, g, rm, kd, kc, kw in evs[:12]:
            c = analysis.classify((s, e, 0, v, a, r), allst)
            events.append({"t": time.strftime("%H:%M:%S", time.localtime(s)), "s": round(e - s, 1), "speed_ms": _r(v, 2),
                           "dir": "toward" if a > 2 * r else "away" if r > 2 * a else "mixed", "gesture": g,
                           "range_m": _r(rm), "odd": c["anomaly"] or None,
                           "cause": kd, "cause_conf": kc, "evidence": kw})
        arts = q("SELECT COUNT(*) FROM events WHERE start>=? AND start<? AND artifact IS NOT NULL", (t0, t1))[0][0]
        d["sonar"] = {"logged_min": _r((sm[0] or 0) / 60), "motion_s": sm[1] or 0, "events": events, "events_total": len(evs),
                      "dropout_artifacts_filtered": arts, "carrier_db": _r(sm[2]), "score_avg_db": _r(sm[3]), "score_max_db": _r(sm[4]),
                      "state_now": self.engine.status.get("state")}

        a = q("SELECT AVG(low), AVG(mid), AVG(high), MAX(mid_peak), MAX(high_peak) FROM audio WHERE ts>=? AND ts<?", (int(t0), int(t1)))[0]
        d["room_sound"] = {"low": _r(a[0]), "mid": _r(a[1]), "high": _r(a[2]), "mid_peak": _r(a[3]), "high_peak": _r(a[4])}

        # speech (text only); capped so a long conversation can't blow up the note's cost
        try:
            sp = q("SELECT ts, dur, text FROM speech WHERE ts>=? AND ts<? ORDER BY ts", (t0, t1))
        except Exception:
            sp = []
        if sp:
            lines, used = [], 0
            for ts_, du, tx in sp:
                if used + len(tx) > SPEECH_CHARS:
                    break
                lines.append({"t": time.strftime("%H:%M:%S", time.localtime(ts_)), "text": tx}); used += len(tx)
            d["speech"] = {"talk_s": _r(sum(x[1] for x in sp), 0), "lines_total": len(sp), "lines": lines}
        try:
            snd = q("SELECT label, grp, SUM(MIN(end, ?) - MAX(ts, ?)), MAX(score), MIN(ts) FROM sounds WHERE ts<? AND end>? "
                    "GROUP BY label ORDER BY 3 DESC LIMIT 12", (t1, t0, t1, t0))
        except Exception:
            snd = []
        if snd:
            d["sounds_heard"] = [{"label": l, "kind": g, "s": _r(s, 0), "sure": _r(sc, 2), "first": _t(f) if f >= t0 else "before"}
                                 for l, g, s, sc, f in snd if (s or 0) > 0]

        # echo
        ec = self.engine.echo
        e = {"status": (ec.status if ec.static is not None else "warming up after a service restart, no profile yet") if ec else "off"}
        if ec and ec.static is not None:
            e["reflectors"] = [{"m": x["m"], "db_above_floor": x["above_floor"]} for x in ec.reflectors(6)]
            old = q("SELECT prof FROM echo WHERE ts<=? ORDER BY ts DESC LIMIT 1", (t1 - 86400,))
            if old:
                import numpy as np
                then = np.frombuffer(old[0][0], np.uint8) / 255 * -echo.FLOOR_DB + echo.FLOOR_DB
                n = min(len(then), len(ec.static))
                diff = ec.static[:n] - then[:n]
                ch = []
                for i in range(n):
                    if ec.r[i] >= echo.NEAR_M and abs(diff[i]) >= 6 and abs(diff[i]) == max(abs(diff[max(0, i - 3):i + 4])):
                        ch.append({"m": round(float(ec.r[i]), 2), "db": round(float(diff[i]), 1)})
                e["changed_vs_24h_ago"] = sorted(ch, key=lambda x: -abs(x["db"]))[:4]
            resets = q("SELECT COUNT(*) FROM health WHERE ts>=? AND ts<? AND msg LIKE 'echo: room profile changed%'", (t0, t1))[0][0]
            e["changed"] = bool(resets)
        d["echo"] = e

        # pc + power
        p = q("SELECT COUNT(*), AVG(cpu_load), MAX(cpu_load), AVG(cpu_temp), MAX(cpu_temp), AVG(gpu_load), MAX(gpu_load), AVG(gpu_temp), "
              "MAX(gpu_hot), AVG(ram_pct), MAX(ram_pct), AVG(wall_w), MAX(wall_w), AVG(ssd_w), MAX(ssd_temp), AVG(cpu_fan), AVG(gpu_fan), "
              "MIN(vcore), MAX(vcore), MIN(v33), MAX(v33), AVG(net_rx), AVG(net_tx), AVG(mobo_temp) FROM pc WHERE ts>=? AND ts<?",
              (int(t0), int(t1)))[0]
        if p[0]:
            import pcmon
            kwh, _, _ = pcmon._kwh(self.store, t0, t1)
            tariff = float(self.store.setting("tariff_rp", "1352"))
            procs = q("SELECT name, AVG(cpu), MAX(cpu), AVG(mb) FROM procs WHERE ts>=? AND ts<? GROUP BY name ORDER BY SUM(cpu) DESC LIMIT 5",
                      (int(t0), int(t1)))
            d["pc"] = {
                "cpu_load": {"avg": _r(p[1], 0), "max": _r(p[2], 0)}, "cpu_temp": {"avg": _r(p[3]), "max": _r(p[4])},
                "gpu_load": {"avg": _r(p[5], 0), "max": _r(p[6], 0)}, "gpu_temp_avg": _r(p[7]), "gpu_hotspot_max": _r(p[8]),
                "ram_pct": {"avg": _r(p[9], 0), "max": _r(p[10], 0)}, "wall_w": {"avg": _r(p[11], 0), "max": _r(p[12], 0)},
                "ssd_write_mbs": _r(p[13], 2), "ssd_temp_max": _r(p[14]), "cpu_fan_rpm": _r(p[15], 0), "gpu_fan_rpm": _r(p[16], 0),
                "vcore_v": [_r(p[17], 3), _r(p[18], 3)], "v33_v": [_r(p[19], 2), _r(p[20], 2)],
                "net_mbps": {"rx": _r(p[21], 2), "tx": _r(p[22], 2)}, "mobo_temp": _r(p[23]),
                "top_programs": [{"name": n, "cpu_avg": _r(a, 1), "cpu_max": _r(m, 0), "mb": _r(mb, 0)} for n, a, m, mb in procs],
                "energy_rp": round(kwh * tariff, 1)}
        day0 = time.mktime(lt[:3] + (0, 0, 0, 0, 0, -1))
        try:
            import pcmon
            kwh_day, _, secs_day = pcmon._kwh(self.store, day0, t1)
            tariff = float(self.store.setting("tariff_rp", "1352"))
            d["today"] = {"energy_rp": round(kwh_day * tariff), "kwh": _r(kwh_day, 3),
                          "if_every_day_rp_per_month": round(kwh_day * tariff / max(secs_day, 1) * 86400 * 30) if secs_day > 3600 else None}
        except Exception:
            d["today"] = {}
        ts = q("SELECT COUNT(*), SUM(motion) FROM samples WHERE ts>=? AND ts<?", (int(day0), int(t1)))[0]
        d["today"].update({"motion_min": _r((ts[1] or 0) / 60), "events": q(
            "SELECT COUNT(*) FROM events WHERE start>=? AND sim=0 AND artifact IS NULL", (day0,))[0][0]})

        # network
        net = {}
        for tgt, key in (("router", "router"), ("1.1.1.1", "internet")):
            g = q("SELECT AVG(rtt), MAX(rtt), SUM(rtt IS NULL)*100.0/COUNT(*), COUNT(*) FROM ping WHERE ts>=? AND ts<? AND target=?", (t0, t1, tgt))[0]
            if g[3]:
                net[key] = {"avg_ms": _r(g[0]), "max_ms": _r(g[1], 0), "loss_pct": _r(g[2])}
        net["speedtests"] = [{"t": _t(t), "down": _r(dn, 0), "up": _r(up, 0), "latency_ms": _r(la), "error": er}
                             for t, dn, up, la, er in q("SELECT ts, down, up, latency, err FROM speed WHERE ts>=? AND ts<?", (t0, t1))]
        d["network"] = net

        pr = self.intel.presence if self.intel else {}
        d["presence"] = {"now": pr.get("state"),
                         "since": time.strftime("%a %d %b %H:%M", time.localtime(pr["since"])) if pr.get("since") else None,
                         "changes": [{"t": _t(t), "state": s} for t, s in q("SELECT ts, state FROM presence WHERE ts>=? AND ts<?", (t0, t1))]}
        d["alerts"] = [{"t": _t(t), "title": ti} for t, ti in q("SELECT ts, title FROM alerts WHERE ts>=? AND ts<?", (t0, t1))]
        hl = q("SELECT ts, level, msg FROM health WHERE ts>=? AND ts<? AND level!='info' ORDER BY ts", (t0, t1))
        seen, health = set(), []
        for t, lv, msg in hl:
            k = msg[:40]
            if k not in seen:
                seen.add(k); health.append({"t": _t(t), "level": lv, "msg": msg[:140]})
        d["health"] = health[:5]

        out = {}
        w = q("SELECT temp, rh FROM weather ORDER BY ts DESC LIMIT 1")
        if w:
            out["temp_c"], out["rh"] = _r(w[0][0]), _r(w[0][1], 0)
        aq = q("SELECT aqi, pm25 FROM airq ORDER BY ts DESC LIMIT 1")
        if aq:
            out["aqi_us"], out["pm25"] = _r(aq[0][0], 0), _r(aq[0][1])
        out["quakes"] = [{"mag": m, "km_from_home": _r(k, 0), "felt": f or None, "place": pl[:60]}
                         for m, k, f, pl in q("SELECT mag, km_home, felt, place FROM quakes WHERE ts>=? AND ts<? AND (km_home<400 OR mag>=6)", (t0, t1))]
        d["outside"] = out

        prev = q("SELECT ts, body FROM pulses ORDER BY ts DESC LIMIT 3")
        d["your_last_notes"] = []
        for t, b in prev:
            try:
                j = json.loads(b)
                d["your_last_notes"].append({"t": _t(t), "headline": j.get("headline"), "points": [i["text"] for i in j.get("insights", [])][:3]})
            except Exception:
                pass
        return d

    # the call ----------------------------------------------------------------
    def call(self, d, t0, t1, why):
        key = analysis.api_key()
        if not key:
            raise RuntimeError("no API key")
        import anthropic
        client = anthropic.Anthropic(api_key=key, timeout=60, max_retries=2)
        resp = client.messages.create(
            model=analysis.MODEL,
            max_tokens=MAX_OUTPUT,
            thinking={"type": "disabled"},
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
            # 10 minutes between calls outlives the default 5-minute cache, so the instructions use the 1-hour one
            system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
            messages=[{"role": "user", "content": json.dumps(d, separators=(",", ":"), ensure_ascii=False)}],
        )
        if resp.stop_reason == "refusal":
            body = {"headline": "(catatan ditolak model)", "mood": "normal", "summary": "", "insights": [], "error": "refusal"}
        else:
            text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
            try:
                body = json.loads(text)
            except json.JSONDecodeError:
                body = {"headline": "(catatan kepotong)", "mood": "normal", "summary": "", "insights": [], "error": resp.stop_reason}
        u = resp.usage
        tin, tout = u.input_tokens, u.output_tokens
        cw, cr = getattr(u, "cache_creation_input_tokens", 0) or 0, getattr(u, "cache_read_input_tokens", 0) or 0
        cost = (tin * P_IN + tout * P_OUT + cw * P_WRITE + cr * P_READ) / 1e6
        body["_meta"] = {"window": d["window"], "why": why, "input_tokens": tin + cw + cr, "output_tokens": tout,
                         "cached_tokens": cr, "cost_idr": round(cost * analysis.IDR_PER_USD, 1)}
        with self.store.lock:
            self.store.db.execute("INSERT OR REPLACE INTO pulses VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                  (time.time(), t0, t1, resp.model, tin, tout, cw, cr, cost, ", ".join(why), json.dumps(body, ensure_ascii=False)))
        return body

    def feed(self, limit=40, before=None):
        rows = self.store.q("SELECT ts, body FROM pulses WHERE ts<? ORDER BY ts DESC LIMIT ?", (before or time.time() + 1, limit))
        n, spent = self.spent_today()
        allc = self.store.q("SELECT COUNT(*), COALESCE(SUM(cost_usd),0) FROM pulses")[0]
        return {"on": self.on(), "cap_idr": self.cap(), "today": {"calls": n, "spent_idr": round(spent, 1), "skipped": self.skips_today()},
                "all_time": {"calls": allc[0], "spent_idr": round(allc[1] * analysis.IDR_PER_USD)},
                "status": self.status, "window_min": WINDOW_S // 60,
                "notes": [dict(json.loads(b), ts=t) for t, b in rows]}
