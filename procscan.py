"""Top programs by CPU, printed as one JSON line per minute.

Runs as a child of service.py: walking ~400 processes through psutil holds the GIL long enough
to starve the sonar's audio callbacks, so it lives in its own process.
"""
import json
import sys
import time

import psutil

INTERVAL = int(sys.argv[1]) if len(sys.argv) > 1 else 60
PARENT = int(sys.argv[2]) if len(sys.argv) > 2 else None

ncpu = psutil.cpu_count() or 1
for p in psutil.process_iter():                          # the first reading of a process is always 0: take it now
    try:
        p.cpu_percent(None)
    except psutil.Error:
        pass
time.sleep(1)
while PARENT is None or psutil.pid_exists(PARENT):          # never outlive the service
    agg = {}
    for p in psutil.process_iter(["name", "memory_info"]):
        if p.pid == 0:                                  # "System Idle Process" is idle time, not a program
            continue
        try:
            c = p.cpu_percent(None) / ncpu          # since the previous pass, as % of the whole CPU
            a = agg.setdefault(p.info["name"] or "?", [0.0, 0.0, 0])
            a[0] += c
            a[1] += (p.info["memory_info"].rss if p.info["memory_info"] else 0) / 2**20
            a[2] += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    top = sorted(agg.items(), key=lambda x: (-x[1][0], -x[1][1]))[:12]
    print(json.dumps([{"name": n, "cpu": round(c, 1), "mb": round(mb), "count": k} for n, (c, mb, k) in top]), flush=True)
    time.sleep(INTERVAL)
