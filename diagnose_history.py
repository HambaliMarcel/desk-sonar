"""Diagnose every past motion event that has no diagnosis yet (see diagnose.py).

Only fills events.kind / kind_conf / kind_why and files one-minute machine-timer events as artifact='periodic'.
Nothing is deleted; a full copy of the database is saved first as data/sonar-before-diagnose-*.db.
Keyboard/mouse idle time was not logged in the past, so old events are diagnosed without it.

    python diagnose_history.py          # dry run: prints what it would do
    python diagnose_history.py --apply
    python diagnose_history.py --apply --redo   # re-diagnose everything after diagnose.py changed
"""
import collections
import sqlite3
import sys
import time
from contextlib import closing

import diagnose
from store import DATA, DB_PATH, Store


def main():
    apply = "--apply" in sys.argv
    if apply:
        copy = DATA / f"sonar-before-diagnose-{time.strftime('%Y%m%d-%H%M%S')}.db"
        with closing(sqlite3.connect(DB_PATH)) as src, closing(sqlite3.connect(copy)) as dst:
            src.backup(dst)
        print("backup:", copy)
    store = Store(DB_PATH)
    rows = store.q("SELECT id,start,end,max_speed,approach_s,recede_s,range_m,artifact,sig,idle_s FROM events "
                   "WHERE sim=0" + ("" if "--redo" in sys.argv else " AND kind IS NULL") + " ORDER BY start")
    cnt, periodic = collections.Counter(), 0
    for i, s, e, v, a, r, rm, art, sig, idle in rows:
        ev = {"start": s, "end": e, "speed": v, "approach": a, "recede": r, "range_m": rm, "artifact": art}
        f = diagnose.sig_features(sig) if sig else None
        kind, conf, why = diagnose.diagnose(ev, f, diagnose.context(store, ev, idle))
        cnt[kind] += 1
        mark = "periodic" if kind == "machine-timer" and art is None else None
        if apply and art == "periodic" and kind != "machine-timer":    # rules changed: un-file it
            with store.lock:
                store.db.execute("UPDATE events SET artifact=NULL WHERE id=?", (i,))
        periodic += bool(mark)
        if apply:
            store.set_kind(i, kind, conf, why, None, mark)
    print(f"{len(rows)} events {'diagnosed' if apply else 'would be diagnosed'}:", dict(cnt.most_common()))
    print(f"{periodic} machine-timer events {'filed' if apply else 'would be filed'} as artifact='periodic'")
    if apply:
        store.health("info", f"diagnose_history: {len(rows)} past events diagnosed, {periodic} filed as periodic (marked, not deleted)")
    store.close()


if __name__ == "__main__":
    main()
