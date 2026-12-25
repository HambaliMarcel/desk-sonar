"""Home intelligence without extra hardware: who is home, the map layers around the house, and phone alerts.

  * Presence: the owner's phone on Tailscale reports the addresses it can be reached at. When one of them
    is inside this PC's LAN subnet the phone is on the home Wi-Fi -> "home"; reachable elsewhere -> "away";
    phone offline -> "unknown". Checked every 60 s with `tailscale status --json`.
  * GIS feeds for the map: BMKG earthquakes (every 10 min), air quality from Open-Meteo (hourly, position
    rounded to ~10 km) and the internet path to 1.1.1.1 with each public hop geolocated (every 6 h).
  * Alerts: rules checked every 30 s, pushed to the owner's phone through ntfy (https://ntfy.sh) on a random
    private topic. Each rule can be switched off; every rule has a cooldown and there is a daily cap.
"""
import calendar
import ctypes
import ipaddress
import json
import math
import re
import secrets
import subprocess
import threading
import time
import urllib.request
from urllib.parse import quote

NO_WINDOW = 0x08000000
UA = {"User-Agent": "uranium-bench/1.0 (personal PC monitor)"}
ALERT_RULES = {   # key: (default, description shown in the dashboard)
    "net_down": ("on", "Internet down for a minute or more, and when it comes back"),
    "pc_hot": ("on", "CPU at 95 °C or GPU hot spot at 100 °C for 2 minutes"),
    "ram_full": ("on", "Memory at 95% or committed memory at 92% for 3 minutes"),
    "motion_away": ("on", "Motion at the desk while your phone is away (or at night if the phone is offline)"),
    "sensors_down": ("on", "Sonar audio or hardware sensors offline for 5 minutes"),
    "daily_note": ("on", "The automatic daily note, when it is written"),
}
DAILY_CAP = 40
STALE_S = 6 * 3600            # an idle phone keeps its last known place for this long


def _get_json(url, timeout=20):
    return json.loads(urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout).read())


def km(a_lat, a_lon, b_lat, b_lon):
    r = math.pi / 180
    h = math.sin((b_lat - a_lat) * r / 2) ** 2 + math.cos(a_lat * r) * math.cos(b_lat * r) * math.sin((b_lon - a_lon) * r / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))


def memory_now():
    """RAM %, committed %, commit limit in GB, straight from Windows. The alert used to read RAM from the hardware
    sensors, so it was blind while those are off. Committed memory is what froze this PC (99.7% on 2026-12-19)."""
    class Status(ctypes.Structure):
        _fields_ = [("size", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
            (k, ctypes.c_ulonglong) for k in ("phys", "phys_free", "commit", "commit_free", "virt", "virt_free", "ext")]
    m = Status(); m.size = ctypes.sizeof(m)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
        return 0.0, 0.0, 0.0
    return float(m.load), 100.0 * (1 - m.commit_free / m.commit), m.commit / 2 ** 30


class HomeIntel:
    def __init__(self, store, engine, mon):
        self.store, self.engine, self.mon = store, engine, mon
        with store.lock:
            store.db.executescript("""
                CREATE TABLE IF NOT EXISTS presence(ts REAL PRIMARY KEY, device TEXT, state TEXT);
                CREATE TABLE IF NOT EXISTS alerts(ts REAL PRIMARY KEY, rule TEXT, title TEXT, body TEXT, sent INTEGER, err TEXT);
                CREATE TABLE IF NOT EXISTS quakes(id TEXT PRIMARY KEY, ts REAL, mag REAL, depth_km REAL, lat REAL, lon REAL,
                    place TEXT, felt TEXT, km_home REAL);
                CREATE TABLE IF NOT EXISTS airq(ts REAL PRIMARY KEY, pm25 REAL, pm10 REAL, aqi REAL, o3 REAL, no2 REAL);
            """)
        if not store.setting("ntfy_topic"):
            store.set_setting("ntfy_topic", "uranium-" + secrets.token_hex(10))
        for k, (d, _) in ALERT_RULES.items():
            if store.setting("alert_" + k) is None:
                store.set_setting("alert_" + k, d)
        last = store.q("SELECT ts, device, state FROM presence ORDER BY ts DESC LIMIT 1")
        self.presence = {"state": last[0][2] if last else "unknown", "device": store.setting("presence_device"),
                         "since": last[0][0] if last else time.time(), "seen": float(store.setting("presence_seen", "0")), "peers": []}
        self.path, self.airq = json.loads(store.setting("net_path", "null") or "null"), None
        self._since = {}            # condition -> first time it was seen true
        self._last = {}             # rule -> last alert time
        self._net_down_at = None

    def start(self):
        for fn, every in ((self.check_presence, 60), (self.fetch_quakes, 600), (self.fetch_airq, 3600),
                          (self.trace_path, 6 * 3600), (self.check_alerts, 30)):
            threading.Thread(target=self._loop, args=(fn, every), daemon=True).start()

    def _loop(self, fn, every):
        time.sleep(20)
        while True:
            try:
                fn()
            except Exception as e:
                self.store.health("warn", f"{fn.__name__}: {e!r}"[:200])
            time.sleep(every)

    # presence ------------------------------------------------------------
    def check_presence(self):
        if not self.mon.gateway:                          # without the home network nobody can be placed: keep the last state
            return
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=20, creationflags=NO_WINDOW).stdout
        st = json.loads(out)
        lan = ipaddress.ip_network(self.mon.gateway + "/24", strict=False)
        # the house's public address: a phone on a Wi-Fi behind the same internet line (another router or AP with its
        # own subnet) shows up with it instead of a 192.168.1.x address
        home_pub = {a.rsplit(":", 1)[0].strip("[]") for a in ((st.get("Self") or {}).get("Addrs") or [])}
        home_pub = {a for a in home_pub if _public(a)}
        peers = []
        for p in (st.get("Peer") or {}).values():
            addrs = [a.rsplit(":", 1)[0].strip("[]") for a in (p.get("Addrs") or []) + ([p["CurAddr"]] if p.get("CurAddr") else [])]
            on_lan = any(_in(a, lan) or a in home_pub for a in addrs)
            peers.append({"name": p.get("HostName"), "os": p.get("OS"), "online": bool(p.get("Online")), "on_lan": on_lan,
                          "addrs": len(addrs), "last_seen": p.get("LastSeen")})
        self.presence["peers"] = peers
        dev = self.store.setting("presence_device")
        if not dev:                                       # default: the most recently seen phone
            phones = sorted((p for p in peers if p["os"] in ("iOS", "android")), key=lambda p: (p["online"], p["last_seen"] or ""), reverse=True)
            dev = phones[0]["name"] if phones else None
            if dev:
                self.store.set_setting("presence_device", dev)
        me = next((p for p in peers if p["name"] == dev), None)
        if me and me["online"] and me["addrs"]:
            state = "home" if me["on_lan"] else "away"
            self.presence.update(seen=time.time(), asleep=False)
            self.store.set_setting("presence_seen", str(time.time()))      # survives restarts
        elif dev == self.presence["device"] and self.presence["state"] in ("home", "away") and time.time() - self.presence.get("seen", 0) < STALE_S:
            # iPhones drop off Tailscale when idle, and an idle one that is still online only talks through the DERP
            # relay with no endpoints listed (2026-11-01: that read as "away" while the owner sat at the desk). Neither
            # says where the phone is, so keep the last place it was actually seen.
            state = self.presence["state"]
            self.presence["asleep"] = True
        else:
            state = "unknown"
        if state != self.presence["state"] or dev != self.presence["device"]:
            self.presence.update(state=state, since=time.time())
            with self.store.lock:
                self.store.db.execute("INSERT OR REPLACE INTO presence(ts, device, state) VALUES (?,?,?)", (time.time(), dev, state))
        self.presence["device"] = dev

    # map feeds -------------------------------------------------------------
    def fetch_quakes(self):
        rows = []
        for feed in ("gempaterkini", "gempadirasakan"):
            for q in _get_json(f"https://data.bmkg.go.id/DataMKG/TEWS/{feed}.json")["Infogempa"]["gempa"]:
                try:
                    rows.append(self._quake(q, felt=feed == "gempadirasakan"))
                except (AttributeError, KeyError, TypeError, ValueError):
                    pass                                      # a field is missing or broken: skip this one, keep the others
        if not rows:
            raise ValueError("no readable earthquake in the feeds")
        with self.store.tx() as db:                           # `felt` is only in one of the feeds, so the other must not erase it
            db.executemany("INSERT INTO quakes VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET mag=excluded.mag, "
                           "depth_km=excluded.depth_km, place=excluded.place, felt=COALESCE(excluded.felt, felt), "
                           "km_home=COALESCE(excluded.km_home, km_home)", rows)

    def _quake(self, q, felt):
        home = self.mon.geo
        lat, lon = (float(x) for x in q["Coordinates"].split(","))
        ts = calendar.timegm(time.strptime(q["DateTime"][:19], "%Y-%m-%dT%H:%M:%S"))      # BMKG gives UTC
        return (q["DateTime"] + q["Coordinates"], ts, float(q["Magnitude"]), float(re.sub(r"[^\d.]", "", q["Kedalaman"]) or 0),
                lat, lon, q.get("Wilayah"), q.get("Dirasakan") if felt else None,
                km(home["lat"], home["lon"], lat, lon) if home else None)

    def fetch_airq(self):
        g = self.mon.geo
        if not g:
            return
        u = ("https://air-quality-api.open-meteo.com/v1/air-quality?latitude=%.1f&longitude=%.1f"
             "&current=pm2_5,pm10,us_aqi,ozone,nitrogen_dioxide&timezone=auto") % (g["lat"], g["lon"])
        c = _get_json(u)["current"]
        self.airq = {"ts": time.time(), "pm25": c.get("pm2_5"), "pm10": c.get("pm10"), "aqi": c.get("us_aqi"),
                     "o3": c.get("ozone"), "no2": c.get("nitrogen_dioxide")}
        with self.store.lock:
            self.store.db.execute("INSERT OR REPLACE INTO airq VALUES (?,?,?,?,?,?)", tuple(self.airq[k] for k in ("ts", "pm25", "pm10", "aqi", "o3", "no2")))

    def trace_path(self):
        out = subprocess.run(["tracert", "-d", "-h", "20", "-w", "800", "1.1.1.1"], capture_output=True, text=True,
                             timeout=120, creationflags=NO_WINDOW).stdout
        hops = []
        for line in out.splitlines():
            m = re.match(r"\s*(\d+)\s+(.*?)\s+(\d+\.\d+\.\d+\.\d+)\s*$", line)
            if not m:
                continue
            ms = [int(x) for x in re.findall(r"(\d+) ms", m.group(2))] + [0 for _ in re.findall(r"<1 ms", m.group(2))]
            ip = m.group(3)
            hop = {"n": int(m.group(1)), "ip": ip, "ms": min(ms) if ms else None, "private": ipaddress.ip_address(ip).is_private}
            if not hop["private"]:                       # only public router addresses are looked up
                try:
                    info = _get_json(f"https://ipinfo.io/{ip}/json", 10)
                    hop.update(city=info.get("city"), org=info.get("org"))
                    if info.get("loc"):
                        lat, lon = (float(x) for x in info["loc"].split(","))
                        # light in fibre covers ~200 km per ms, so a reply after `ms` round trip came from
                        # within ms/2*200 km; a registry location farther than that is wrong (anycast, HQ address)
                        home = self.mon.geo
                        reach = (hop["ms"] or 0) / 2 * 200 + 150
                        if home and km(home["lat"], home["lon"], lat, lon) > reach:
                            hop["registry_city"], hop["city"] = hop.get("city"), f"near you (registry says {hop.get('city')}, impossible at {hop['ms']} ms)"
                        else:
                            hop["lat"], hop["lon"] = lat, lon
                except Exception:
                    pass
            hops.append(hop)
        self.path = {"ts": time.time(), "target": "1.1.1.1", "hops": hops}
        self.store.set_setting("net_path", json.dumps(self.path))

    # alerts ----------------------------------------------------------------
    def notify(self, rule, title, body, priority="default", tags="", force=False):
        if not force and self.store.setting("alert_" + rule, "on") != "on":
            return False
        sent_today = self.store.q("SELECT COUNT(*) FROM alerts WHERE ts>? AND sent=1", (time.time() - 86400,))[0][0]
        if not force and sent_today >= DAILY_CAP:
            return False
        err = None
        try:
            req = urllib.request.Request(f"https://ntfy.sh/{quote(self.store.setting('ntfy_topic'), safe='')}", data=body.encode(), method="POST",
                                         headers={"Title": title.encode("ascii", "ignore").decode(), "Priority": priority, "Tags": tags})
            urllib.request.urlopen(req, timeout=15).read()
        except Exception as e:
            err = repr(e)[:200]
        with self.store.lock:
            self.store.db.execute("INSERT OR REPLACE INTO alerts VALUES (?,?,?,?,?,?)", (time.time(), rule, title, body, int(err is None), err))
        return err is None

    def _held(self, key, cond, secs):
        """True once `cond` has been true for `secs` seconds without a break."""
        if not cond:
            self._since.pop(key, None)
            return False
        self._since.setdefault(key, time.time())
        return time.time() - self._since[key] >= secs

    def _cool(self, rule, secs):
        if time.time() - self._last.get(rule, 0) < secs:
            return False
        self._last[rule] = time.time()
        return True

    def check_alerts(self):
        now, L = time.time(), self.mon.latest or {}
        # internet: both public targets silent
        lost = all(self.mon.last_ping.get(t) is None for t in ("1.1.1.1", "8.8.8.8")) and bool(self.mon.last_ping)
        if self._held("net", lost, 60) and self._net_down_at is None:
            self._net_down_at = self._since["net"]
            self.notify("net_down", "Uranium: internet down", f"No reply from 1.1.1.1 or 8.8.8.8 since {time.strftime('%H:%M', time.localtime(self._net_down_at))}. "
                        "This alert waits in the queue until the line is back.", "high", "warning")
        if not lost and self._net_down_at is not None:
            dur = now - self._net_down_at
            self.notify("net_down", "Uranium: internet back", f"Down for {int(dur // 60)} min {int(dur % 60)} s from {time.strftime('%H:%M', time.localtime(self._net_down_at))}.", "default", "white_check_mark")
            self._net_down_at = None
        hot = (L.get("cpu_temp") or 0) >= 95 or (L.get("gpu_hot") or 0) >= 100
        if self._held("hot", hot, 120) and self._cool("pc_hot", 1800):
            self.notify("pc_hot", "Uranium: running hot", f"CPU {L.get('cpu_temp')} °C, GPU hot spot {L.get('gpu_hot')} °C, CPU busy {L.get('cpu_load')}%. "
                        f"Top program: {(self.mon.top or [{}])[0].get('name', '?')}.", "high", "fire")
        ram, commit, limit_gb = memory_now()
        if self._held("ram", ram >= 95 or commit >= 92, 180) and self._cool("ram_full", 3600):
            self.notify("ram_full", "Uranium: memory full", f"RAM {ram:.0f}%, committed {commit:.0f}% of {limit_gb:.0f} GB (Windows freezes near 100%). Top: "
                        + ", ".join(f"{p['name']} {p['mb']} MB" for p in sorted(self.mon.top, key=lambda p: -p['mb'])[:3]), "high", "warning")
        # motion while away (or at night when the phone can't be seen)
        st = self.presence["state"]
        night = time.localtime().tm_hour < 5
        if st == "away" or (st == "unknown" and night):
            ev = self.store.q("SELECT COUNT(*), MAX(end) FROM events WHERE end>? AND sim=0 AND artifact IS NULL", (now - 60,))[0]
            if ev[0] and self._cool("motion_away", 900):
                why = "your phone is away" if st == "away" else "it is night and your phone is offline"
                self.notify("motion_away", "Uranium: motion at the desk", f"{ev[0]} movement(s) at {time.strftime('%H:%M', time.localtime(ev[1]))} while {why}. "
                            "Open the dashboard to see the echo fingerprint.", "high", "eyes")
        down = self.engine.status.get("state") == "offline" or self.mon.lhm_ok is False
        if self._held("sensors", down, 300) and self._cool("sensors_down", 3600):
            what = "sonar audio" if self.engine.status.get("state") == "offline" else "hardware sensors (LibreHardwareMonitor)"
            self.notify("sensors_down", "Uranium: sensor offline", f"The {what} has been offline for 5 minutes.", "default", "electric_plug")
        rep = self.store.q("SELECT SUBSTR(day, 5), created, body FROM reports WHERE day LIKE 'day:%' ORDER BY created DESC LIMIT 1")
        if rep and rep[0][1] > now - 120 and self._cool("daily_note:" + rep[0][0], 10 ** 9):
            b = json.loads(rep[0][2])
            self.notify("daily_note", f"Uranium daily note {rep[0][0]}", b.get("summary", "")[:400], "low", "memo")


def _in(addr, net):
    try:
        return ipaddress.ip_address(addr) in net
    except ValueError:
        return False


def _public(addr):
    try:
        return ipaddress.ip_address(addr).is_global
    except ValueError:
        return False
