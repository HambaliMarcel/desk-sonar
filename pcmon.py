"""PC health, power and network monitor for the always-on Uranium PC.

Runs as background threads inside service.py and shares its SQLite store.
  * sensors every 10 s from LibreHardwareMonitor's local JSON (http://127.0.0.1:8085/data.json),
    plus network throughput from psutil; wall power is estimated, not metered
  * ping every 5 s to the router, 1.1.1.1 and 8.8.8.8 (Windows ICMP API, no subprocess)
  * a Cloudflare speed test every 10 min (interval is a setting; 0 turns it off)
  * top processes every 60 s
  * location (Windows Location if allowed, else IP-based) every 6 h, outside weather every 30 min
"""
import ctypes
import json
import os
import re
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import psutil

LHM_URL = "http://127.0.0.1:8085/data.json"
SENSOR_S, PING_S, PROC_S = 10, 5, 60
UA = {"User-Agent": "Mozilla/5.0 (uranium-bench)", "Referer": "https://speed.cloudflare.com/"}
DOWN_BYTES, UP_BYTES = 25_000_000, 10_000_000

DEFAULTS = {                       # power model and tariff; all editable from the dashboard
    "tariff_rp": "1352",           # PLN R-1/900 VA RTM, unchanged through 2026
    "tariff_label": "R-1 900 VA (RTM)",
    "overhead_w": "30",            # board, RAM, SSD, fans, USB - not reported by any sensor
    "psu_eff": "0.85",
    "extra_w": "0",                # monitors, speakers, router... on the same meter
    "speedtest_min": "10",
}

# sensor id (regex) -> column. Ids come from LHM; regexes tolerate index shifts after hardware changes.
MAP = {
    "cpu_load": r"^/amdcpu/\d+/load/0$", "cpu_temp": r"^/amdcpu/\d+/temperature/2$", "cpu_w": r"^/amdcpu/\d+/power/0$",
    "cpu_clk": r"^/amdcpu/\d+/clock/2$", "vcore": r"^/lpc/[^/]+/\d+/voltage/0$", "v33": r"^/lpc/[^/]+/\d+/voltage/3$",
    "gpu_load": r"^/gpu-amd/\d+/load/0$", "gpu_temp": r"^/gpu-amd/\d+/temperature/0$", "gpu_hot": r"^/gpu-amd/\d+/temperature/7$",
    "gpu_w": r"^/gpu-amd/\d+/power/3$", "gpu_fan": r"^/gpu-amd/\d+/fan/0$", "gpu_clk": r"^/gpu-amd/\d+/clock/0$",
    "vram_mb": r"^/gpu-amd/\d+/smalldata/0$", "ram_pct": r"^/ram/load/0$", "ram_gb": r"^/ram/data/0$",
    "dimm_temp": r"^/memory/dimm/\d+/temperature/0$", "ssd_temp": r"^/nvme/0/temperature/0$",
    "ssd_r": r"^/nvme/0/throughput/54$", "ssd_w": r"^/nvme/0/throughput/55$",
    "mobo_temp": r"^/lpc/[^/]+/\d+/temperature/2$", "cpu_fan": r"^/lpc/[^/]+/\d+/fan/1$",
}
COLS = list(MAP) + ["net_rx", "net_tx", "wall_w"]
_num = re.compile(r"-?\d+(?:[.,]\d+)?")


def parse_value(s):
    m = _num.search(s or "")
    if not m:
        return None
    v = float(m.group().replace(",", "."))
    if s.strip().endswith("KB/s"):
        v /= 1024
    if s.strip().endswith("GB/s"):
        v *= 1024
    return v


def flatten(tree):
    out = []

    def walk(n, path):
        p = path + [n.get("Text", "")]
        if "SensorId" in n:
            out.append({"id": n["SensorId"], "hw": p[2] if len(p) > 2 else "", "group": p[-2], "name": n["Text"],
                        "value": n.get("Value"), "min": n.get("Min"), "max": n.get("Max")})
        for c in n.get("Children", []):
            walk(c, p)
    walk(tree, [])
    return out


# ---------------------------------------------------------------- ICMP without admin or subprocess
class _Reply(ctypes.Structure):
    _fields_ = [("Address", ctypes.c_ulong), ("Status", ctypes.c_ulong), ("RoundTripTime", ctypes.c_ulong)]


class Pinger:
    def __init__(self):
        self.api = ctypes.windll.iphlpapi
        self.api.IcmpCreateFile.restype = ctypes.c_void_p
        self.api.IcmpSendEcho.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ushort,
                                          ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong]
        self.h = self.api.IcmpCreateFile()
        self.buf = ctypes.create_string_buffer(256)
        self.data = ctypes.create_string_buffer(b"uranium-bench", 32)

    def ping(self, ip, timeout_ms=1000):
        addr = int.from_bytes(socket.inet_aton(ip), "little")
        n = self.api.IcmpSendEcho(self.h, addr, self.data, 32, None, self.buf, 256, timeout_ms)
        if not n:
            return None
        r = _Reply.from_buffer_copy(self.buf.raw[:ctypes.sizeof(_Reply)])
        return float(r.RoundTripTime) if r.Status == 0 else None


def default_gateway():
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "(Get-NetRoute -DestinationPrefix 0.0.0.0/0 | Sort-Object RouteMetric | Select-Object -First 1).NextHop"],
                             capture_output=True, text=True, timeout=20, creationflags=0x08000000).stdout.strip()
        socket.inet_aton(out)
        return out
    except Exception:
        return "192.168.1.1"


def _get(url, timeout=15):
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout)


# ---------------------------------------------------------------- monitor
class PcMon:
    def __init__(self, store):
        self.store = store
        with store.lock:
            store.db.executescript(f"""
                CREATE TABLE IF NOT EXISTS pc(ts INTEGER PRIMARY KEY, {', '.join(c + ' REAL' for c in COLS)});
                CREATE TABLE IF NOT EXISTS ping(ts REAL, target TEXT, rtt REAL);
                CREATE INDEX IF NOT EXISTS ping_ts ON ping(ts);
                CREATE TABLE IF NOT EXISTS speed(ts REAL PRIMARY KEY, down REAL, up REAL, latency REAL, jitter REAL,
                    colo TEXT, isp TEXT, err TEXT);
                CREATE TABLE IF NOT EXISTS procs(ts INTEGER, name TEXT, cpu REAL, mb REAL);
                CREATE INDEX IF NOT EXISTS procs_ts ON procs(ts);
                CREATE TABLE IF NOT EXISTS weather(ts REAL PRIMARY KEY, temp REAL, feels REAL, rh REAL, code INTEGER);
            """)
        for k, v in DEFAULTS.items():
            if store.setting(k) is None:
                store.set_setting(k, v)
        self.latest, self.sensors, self.top = {}, [], []
        self.lhm_ok = None
        self.gateway = default_gateway()
        self.targets = {"router": self.gateway, "1.1.1.1": "1.1.1.1", "8.8.8.8": "8.8.8.8"}
        self.last_ping = {}
        self.geo, self.wx = json.loads(store.setting("geo", "null") or "null"), None
        self.speed_running = False
        self._net = None

    def cfg(self, k):
        return float(self.store.setting(k, DEFAULTS[k]))

    def start(self):
        for fn in (self._fast_loop, self._speed_loop, self._geo_loop, self._proc_loop):
            threading.Thread(target=fn, daemon=True).start()

    # sensors + ping + processes ---------------------------------------
    def _fast_loop(self):
        pinger = Pinger()
        nxt = {"s": 0, "p": 0}
        rows = []
        while True:
            now = time.time()
            try:
                if now >= nxt["p"]:
                    nxt["p"] = now + PING_S
                    for name, ip in self.targets.items():
                        rtt = pinger.ping(ip)
                        self.last_ping[name] = rtt
                        rows.append((now, name, rtt))
                if now >= nxt["s"]:
                    nxt["s"] = now + SENSOR_S
                    self._sample(now)
                    with self.store.lock:
                        self.store.db.executemany("INSERT INTO ping VALUES (?,?,?)", rows)
                    rows = []
            except Exception as e:
                self.store.health("warn", f"pc monitor: {e!r}")
                time.sleep(5)
            time.sleep(max(0.2, min(nxt["p"], nxt["s"]) - time.time()))

    def _sample(self, now):
        vals = dict.fromkeys(COLS)
        try:
            with urllib.request.urlopen(LHM_URL, timeout=8) as r:      # LHM answers slowly when the CPU is pinned
                flat = flatten(json.loads(r.read()))
            if self.lhm_ok is False:
                self.store.health("info", "hardware sensors back (LibreHardwareMonitor)")
            self.lhm_ok, self.lhm_fails = True, 0
            self.sensors = flat
            for col, rx in MAP.items():
                for s in flat:
                    if re.match(rx, s["id"]):
                        vals[col] = parse_value(s["value"]); break
        except Exception as e:
            self.lhm_fails = getattr(self, "lhm_fails", 0) + 1
            if self.lhm_fails == 3:                                       # one slow answer under load is not an outage
                self.store.health("warn", f"hardware sensors unavailable for 30 s ({e!r}); is the UraniumSensors task running?")
                self.lhm_ok = False
        io = psutil.net_io_counters()
        if self._net:
            dt = now - self._net[0]
            vals["net_rx"] = (io.bytes_recv - self._net[1]) * 8 / dt / 1e6     # Mbit/s
            vals["net_tx"] = (io.bytes_sent - self._net[2]) * 8 / dt / 1e6
        self._net = (now, io.bytes_recv, io.bytes_sent)
        if vals["cpu_w"] is not None:
            vals["wall_w"] = ((vals["cpu_w"] or 0) + (vals["gpu_w"] or 0) + self.cfg("overhead_w")) / self.cfg("psu_eff") + self.cfg("extra_w")
        self.latest = {"ts": now, **vals}
        with self.store.lock:
            self.store.db.execute(f"INSERT OR REPLACE INTO pc VALUES ({','.join('?' * (len(COLS) + 1))})",
                                  (int(now), *[vals[c] for c in COLS]))

    def _proc_loop(self):
        """Reads procscan.py's one-line-per-minute output; the scan itself runs in a child process (see its docstring)."""
        exe = sys.executable.replace("pythonw.exe", "python.exe")
        while True:
            try:
                child = subprocess.Popen([exe, "-s", str(Path(__file__).with_name("procscan.py")), str(PROC_S), str(os.getpid())],
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                         creationflags=0x08000000 | 0x00004000)   # no window, below-normal priority
                for line in child.stdout:
                    self.top = json.loads(line)
                    with self.store.lock:
                        self.store.db.executemany("INSERT INTO procs VALUES (?,?,?,?)",
                                                  [(int(time.time()), x["name"], x["cpu"], x["mb"]) for x in self.top[:5]])
            except Exception as e:
                self.store.health("warn", f"process scan: {e!r}")
            time.sleep(30)                                # child died: restart it

    # speed test ---------------------------------------------------------
    def _speed_loop(self):
        time.sleep(60)
        while True:
            every = 10
            try:
                every = self.cfg("speedtest_min")
                if every > 0:
                    self.run_speedtest()
            except Exception as e:
                self.speed_running = False
                self.store.health("warn", f"speed test loop: {e!r}")
            time.sleep(every * 60 if every > 0 else 60)

    def run_speedtest(self):
        if self.speed_running:
            return {"skipped": "a test is already running"}
        self.speed_running = True
        res = {"ts": time.time(), "down": None, "up": None, "latency": None, "jitter": None, "colo": None, "isp": None, "err": None}
        try:
            meta = json.loads(_get("https://speed.cloudflare.com/meta").read())
            colo = meta.get("colo") or {}
            res["colo"] = f"{colo.get('iata', '?')} {colo.get('city', '')}".strip() if isinstance(colo, dict) else str(colo)
            res["isp"] = str(meta.get("asOrganization") or "")
            lat = []
            ip = socket.gethostbyname("speed.cloudflare.com")
            for _ in range(6):                                  # TCP handshake = exactly one round trip to the PoP
                t = time.perf_counter()
                socket.create_connection((ip, 443), timeout=5).close()
                lat.append((time.perf_counter() - t) * 1000)
            res["latency"] = statistics.median(lat)
            res["jitter"] = statistics.mean(abs(a - b) for a, b in zip(lat, lat[1:]))
            n, t_ramp, n_ramp = 0, None, 0
            with _get(f"https://speed.cloudflare.com/__down?bytes={DOWN_BYTES}", 60) as r:
                while chunk := r.read(1 << 16):
                    n += len(chunk)
                    if t_ramp is None and n >= 5_000_000:        # skip TCP slow start
                        t_ramp, n_ramp = time.perf_counter(), n
            res["down"] = (n - n_ramp) * 8 / (time.perf_counter() - t_ramp) / 1e6
            body = b"0" * UP_BYTES
            t = time.perf_counter()
            urllib.request.urlopen(urllib.request.Request("https://speed.cloudflare.com/__up", data=body, headers=UA,
                                                          method="POST"), timeout=60).read()
            res["up"] = UP_BYTES * 8 / (time.perf_counter() - t) / 1e6
        except Exception as e:
            res["err"] = repr(e)[:200]
        finally:
            self.speed_running = False
        with self.store.lock:
            self.store.db.execute("INSERT OR REPLACE INTO speed VALUES (?,?,?,?,?,?,?,?)",
                                  tuple(res[k] for k in ("ts", "down", "up", "latency", "jitter", "colo", "isp", "err")))
        return res

    # location + weather -------------------------------------------------
    def _geo_loop(self):
        last_geo = 0
        while True:
            try:
                if time.time() - last_geo > 6 * 3600 or not self.geo:
                    self.refresh_geo(); last_geo = time.time()
                self._weather()
            except Exception as e:
                self.store.health("warn", f"location/weather: {e!r}")
            time.sleep(1800)

    def refresh_geo(self):
        # Priority: a pin the owner placed > Windows Location (Wi-Fi positioning) > the ISP's guess.
        # The ISP point only says where the provider registers the address block, often tens of km away.
        m = json.loads(_get("https://speed.cloudflare.com/meta").read())
        isp = {"lat": float(m["latitude"]), "lon": float(m["longitude"]), "city": m.get("city"), "region": m.get("region")}
        g = {"lat": isp["lat"], "lon": isp["lon"], "acc_m": None, "source": "ip", "country": m.get("country"),
             "isp": m.get("asOrganization"), "isp_point": isp}
        w = self._windows_location()
        if w:
            g.update(w); g["windows"] = dict(w)
        pin = json.loads(self.store.setting("geo_manual", "null") or "null")
        if pin:
            g.update(lat=pin["lat"], lon=pin["lon"], acc_m=None, source="manual", label=pin.get("label"), pinned_ts=pin.get("ts"))
        g["area"] = self._area(g["lat"], g["lon"]) if g["source"] != "ip" else ", ".join(x for x in (isp["city"], isp["region"]) if x)
        g["ts"] = time.time()
        self.geo = g
        self.store.set_setting("geo", json.dumps(g))
        return g

    def pin(self, lat, lon, label=None):
        """Owner's own pin for the PC's location (None clears it)."""
        if lat is None:
            self.store.set_setting("geo_manual", "null")
        else:
            self.store.set_setting("geo_manual", json.dumps({"lat": lat, "lon": lon, "label": label, "ts": time.time()}))
        g = self.refresh_geo()
        self._weather()
        return g

    def _area(self, lat, lon):
        """Neighbourhood name from OpenStreetMap; only ~1 km-rounded coordinates leave the PC."""
        try:
            u = ("https://nominatim.openstreetmap.org/reverse?format=jsonv2&zoom=14&accept-language=id&lat=%.2f&lon=%.2f" % (lat, lon))
            a = json.loads(urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "uranium-bench/1.0 (personal PC monitor)"}),
                                                  timeout=15).read()).get("address", {})
            parts = [a.get(k) for k in ("suburb", "village", "city_district", "town", "city", "county", "state")]
            return ", ".join(dict.fromkeys(p for p in parts if p)) or None
        except Exception:
            return None

    def _windows_location(self):
        ps = ("Add-Type -AssemblyName System.Device; $w=New-Object System.Device.Location.GeoCoordinateWatcher('High');"
              "[void]$w.TryStart($false,[TimeSpan]::FromSeconds(20)); $i=0; while($w.Status -ne 'Ready' -and $i -lt 40){Start-Sleep -m 500;$i++};"
              "$c=$w.Position.Location; if($w.Permission -eq 'Granted' -and -not $c.IsUnknown){'{0}|{1}|{2}' -f $c.Latitude,$c.Longitude,$c.HorizontalAccuracy}"
              "else{'denied:'+$w.Permission}; $w.Stop()")
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                                 timeout=40, creationflags=0x08000000).stdout.strip()
            if "|" in out:
                lat, lon, acc = (float(x.replace(",", ".")) for x in out.split("|"))
                return {"lat": lat, "lon": lon, "acc_m": acc, "source": "windows"}
        except Exception:
            pass
        return None

    def _weather(self):
        if not self.geo:
            return
        # rounded to ~10 km: plenty for weather, and the precise spot never leaves the PC
        u = ("https://api.open-meteo.com/v1/forecast?latitude=%.1f&longitude=%.1f"
             "&current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code&timezone=auto") % (self.geo["lat"], self.geo["lon"])
        c = json.loads(_get(u).read())["current"]
        self.wx = {"ts": time.time(), "temp": c["temperature_2m"], "feels": c["apparent_temperature"],
                   "rh": c["relative_humidity_2m"], "code": c["weather_code"]}
        with self.store.lock:
            self.store.db.execute("INSERT OR REPLACE INTO weather VALUES (?,?,?,?,?)",
                                  (self.wx["ts"], self.wx["temp"], self.wx["feels"], self.wx["rh"], self.wx["code"]))


# ---------------------------------------------------------------- read side (HTTP API)
def _kwh(store, t0, t1):
    """Integrate estimated wall power; gaps over 30 s count as off (0 kWh)."""
    rows = store.q("SELECT ts, wall_w FROM pc WHERE ts>=? AND ts<? AND wall_w IS NOT NULL ORDER BY ts", (int(t0), int(t1)))
    wh, peak, secs = 0.0, 0.0, 0
    for (a, w), (b, _) in zip(rows, rows[1:]):
        dt = min(b - a, 30)
        wh += w * dt / 3600; secs += dt
    for _, w in rows:
        peak = max(peak, w)
    return wh / 1000, peak, secs


def power_summary(store, mon):
    now = time.time()
    day0 = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
    tariff = mon.cfg("tariff_rp")
    days = []
    for i in range(6, -1, -1):
        a = day0 - i * 86400
        kwh, peak, secs = _kwh(store, a, a + 86400)
        days.append({"day": time.strftime("%a %d %b", time.localtime(a)), "kwh": kwh, "rp": kwh * tariff, "peak_w": peak,
                     "avg_w": kwh * 1000 / (secs / 3600) if secs else None, "logged_h": secs / 3600})
    k24, p24, s24 = _kwh(store, now - 86400, now)
    avg24 = k24 * 1000 / (s24 / 3600) if s24 else None
    return {"now_w": mon.latest.get("wall_w"), "cpu_w": mon.latest.get("cpu_w"), "gpu_w": mon.latest.get("gpu_w"),
            "today": days[-1], "days": days, "kwh_24h": k24, "avg_w_24h": avg24, "logged_h_24h": s24 / 3600,
            "month_kwh": avg24 * 24 * 30 / 1000 if avg24 else None, "month_rp": avg24 * 24 * 30 / 1000 * tariff if avg24 else None,
            "settings": {k: store.setting(k, v) for k, v in DEFAULTS.items()}}


def pc_now(store, mon):
    static = {}
    for s in mon.sensors:
        if s["id"].startswith("/nvme/0/") and s["name"] in ("Life", "Data Written", "Data Read", "Power On Hours", "Free Space", "Total Space", "Used Space"):
            static["ssd_" + s["name"].lower().replace(" ", "_")] = parse_value(s["value"])
    up = time.time() - psutil.boot_time()
    return {"latest": mon.latest, "lhm_ok": mon.lhm_ok, "top": mon.top, "static": static, "boot_uptime_s": up,
            "hw": sorted({s["hw"] for s in mon.sensors})}


def timeline(store, table, cols, hours, bucket=60, extra_where=""):
    t0 = int(time.time()) - hours * 3600
    agg = ", ".join(f"AVG({c}), MAX({c})" for c in cols)
    rows = store.q(f"SELECT CAST(ts/{bucket} AS INTEGER)*{bucket} AS b, {agg} FROM {table} WHERE ts>=? {extra_where} GROUP BY b ORDER BY b", (t0,))
    return {"t0": t0, "bucket": bucket, "cols": cols, "rows": rows}


def net_summary(store, mon):
    now = time.time()
    out = {"targets": mon.targets, "now": mon.last_ping, "speed_running": mon.speed_running, "geo": mon.geo, "weather": mon.wx}
    for name in mon.targets:
        for win, label in ((3600, "1h"), (86400, "24h")):
            r = [x[0] for x in store.q("SELECT rtt FROM ping WHERE target=? AND ts>=?", (name, now - win))]
            ok = sorted(x for x in r if x is not None)
            out.setdefault("stats", {}).setdefault(name, {})[label] = {
                "n": len(r), "loss_pct": 100 * (len(r) - len(ok)) / len(r) if r else None,
                "avg": sum(ok) / len(ok) if ok else None, "p95": ok[int(len(ok) * 0.95) - 1] if ok else None,
                "max": ok[-1] if ok else None}
    # outages: both public targets lost for 3+ pings in a row (15 s); router lost = local problem
    rows = store.q("SELECT ts, target, rtt FROM ping WHERE ts>=? AND target IN ('1.1.1.1','8.8.8.8') ORDER BY ts", (now - 7 * 86400,))
    by_ts = {}
    for ts, tgt, rtt in rows:
        by_ts.setdefault(round(ts), []).append(rtt)
    outages, cur = [], None
    for ts in sorted(by_ts):
        down = all(v is None for v in by_ts[ts])
        if down:
            cur = cur or [ts, ts, 0]
            cur[1] = ts; cur[2] += 1
        elif cur:
            if cur[2] >= 3:
                outages.append({"start": cur[0], "end": cur[1] + PING_S})
            cur = None
    if cur and cur[2] >= 3:
        outages.append({"start": cur[0], "end": cur[1] + PING_S, "ongoing": True})
    out["outages"] = outages[::-1][:30]
    out["speedtests"] = [dict(zip(("ts", "down", "up", "latency", "jitter", "colo", "isp", "err"), r))
                         for r in store.q("SELECT * FROM speed WHERE ts>=? ORDER BY ts DESC", (now - 2 * 86400,))]
    out["speedtest_min"] = mon.cfg("speedtest_min")
    return out
