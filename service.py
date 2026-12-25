"""Desk sonar background service: always-on sonar + persistent log + live dashboard.

Runs one process with:
  * the audio loop (engine.py: 21.5 kHz carrier, Doppler detector, self-healing streams),
  * a SQLite store (store.py: per-second samples, motion events, health log; kept forever, see retention.py),
  * an HTTP server on 127.0.0.1:8740 (web.py: dashboard, JSON for the pages, Server-Sent Events).

Start in the background with:  pythonw service.py
"""
import logging
import logging.handlers
import os
import threading

import psutil

import bridge
import echo
import homeintel
import patterns
import pcmon
import pulse
import retention
import transcribe
import web
from engine import SR, Engine
from store import DATA, DB_PATH, Store, log

HOST, PORT = "127.0.0.1", 8740


def main():
    DATA.mkdir(exist_ok=True)
    log.setLevel(logging.INFO)
    to_file = logging.handlers.RotatingFileHandler(DATA / "service.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    to_file.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(to_file)

    store = Store(DB_PATH)
    store.health("info", f"service start (pid {os.getpid()})")
    try:                                    # keep the audio callbacks fed when other jobs max out the CPU
        psutil.Process().nice(psutil.ABOVE_NORMAL_PRIORITY_CLASS)
    except Exception as e:
        store.health("warn", f"could not raise priority: {e!r}")
    engine = Engine(store)
    mon = pcmon.PcMon(store)
    mon.start()
    retention.Retention(store, DB_PATH).start()
    threading.Thread(target=store.count_logged, daemon=True).start()     # needs the per-minute tables of the line above
    engine.echo = echo.Echo(store, engine)
    engine.echo.start()
    engine.ears = transcribe.Ears(store, SR)
    engine.ears.on_chunk = engine.rediagnose
    engine.ears.start()
    intel = homeintel.HomeIntel(store, engine, mon)
    intel.start()
    notes = pulse.Pulse(store, engine, intel)
    notes.start()
    bridge.init()
    srv = web.make_server((HOST, PORT), store=store, engine=engine, mon=mon, intel=intel, pulse=notes)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=patterns.scheduler, args=(store,), daemon=True).start()   # day / month / all-time notes
    log.info("dashboard on http://%s:%d", HOST, PORT)
    engine.run()      # WASAPI streams fail to start from a worker thread here, so audio owns the main thread


if __name__ == "__main__":
    main()
