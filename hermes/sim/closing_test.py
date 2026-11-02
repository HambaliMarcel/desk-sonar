"""Offline checks for the closing features (2026-11-02): follow-ups, quiet hours, morning digest + update, booking-ready."""
import sys, time, json, tempfile, importlib.util
from pathlib import Path
sys.stdout.reconfigure(encoding="utf-8")
spec = importlib.util.spec_from_file_location("sl", r"C:\Users\you\AppData\Local\hermes\profiles\sewa\plugins\sewa-leads\__init__.py")
s = importlib.util.module_from_spec(spec); spec.loader.exec_module(s)
s.DB = Path(tempfile.mkdtemp()) / "leads.db"; s.HUMAN_DELAY = False
out, composed = [], []
s.send = lambda to, text, kind: out.append((to, kind, text)) or 1
s._typing = lambda j: None
s._compose = lambda jid, task: composed.append((jid, task)) or [f"pesan buat {jid}"]
ok = lambda b, m: print(("PASS " if b else "FAIL ") + m)
at = lambda h, m=0, d=0: time.mktime((2026, 11, 3 + d, h, m, 0, 0, 0, -1))
c = s._db()
def lead(j, **kw):
    cols = {"jid": j, "phone": j[:6], "name": j, "first_ts": at(0, d=-5), "stage": "cold", **kw}
    c.execute(f"INSERT INTO leads({','.join(cols)}) VALUES ({','.join('?'*len(cols))})", tuple(cols.values())); c.commit()

lead("a", last_in_ts=at(9, d=-1), last_out_ts=at(9, 5, d=-1))                 # quiet for 25 h
lead("b", last_in_ts=at(9, d=-4), last_out_ts=at(9, 5, d=-4), stage="warm",   # day-3 candidate
     followup_ts=at(9, d=-3))
lead("b2", last_in_ts=at(9, d=-4), last_out_ts=at(9, 5, d=-4), stage="cold", followup_ts=at(9, d=-3))
ok(s.follow_up_due(at(2)) == [], "no follow-ups at 02.00")
done = s.follow_up_due(at(10, 30))
ok(set(done) == {"a", "b"} and not any(j == "b2" for j, _ in composed), f"10.30: 24 h follow-up for a, day-3 for warm b only ({done})")
ok(s.follow_up_due(at(11)) == [], "each follow-up goes out once")
row = c.execute("SELECT role FROM msgs WHERE jid='a'").fetchall()
ok(row == [("follow-up",)], "follow-up logged as follow-up, last_out_ts untouched")

out.clear(); composed.clear()
lead("m1", last_in_ts=at(23, d=-1), last_out_ts=at(23, 1, d=-1), asked=json.dumps(["kosong 7-9 Nov?"]), awaiting_ts=at(23, 2, d=-1))
lead("m2", last_in_ts=at(23, d=-1), last_out_ts=at(23, 1, d=-1), asked=json.dumps(["boleh bawa stroller?"]), awaiting_ts=at(23, 3, d=-1),
     instruction="iya tgl 7-9 kosong, transfer ke BCA owner")
c.execute("INSERT INTO trail VALUES (?,?,?,?)", (at(7, 50), "m2", "Budi", "arahan untuk chat ini: iya tgl 7-9 kosong")); c.commit()
s.morning_due(at(7, 0))
ok(not out, "nothing before 07.30")
s.morning_due(at(7, 35))
dig = [t for _, k, t in out if k == "owner-digest"]
ok(len(dig) == 2 and "kosong 7-9 Nov?" in dig[0] and "m2" in dig[0], "07.35: one digest to each owner listing who waits")
s.morning_due(at(7, 45))
ok(len([1 for _, k, _ in out if k == "owner-digest"]) == 2, "digest only once a day")
done = s.morning_due(at(8, 35))
ok(set(done) == {"m1", "m2"}, f"08.35: both prospects get a morning update ({done})")
ok("Owner udah jawab" in [t for j, t in composed if j == "m2"][0] and "belum ngasih jawaban" in [t for j, t in composed if j == "m1"][0],
   "m2's update uses the owner's Arahan, m1's says it's still being confirmed")
ok(s.morning_due(at(9, 0)) == [], "morning update once per waiting episode")

out.clear()
lead("bk", stage="hot")
s._booking_ready("bk", "6281", "Dimas", {"bk_dates": "7-9 Nov", "bk_people": "2", "bk_price": "Rp900rb", "source": "Mamikos"})
s._booking_ready("bk", "6281", "Dimas", {"bk_dates": "7-9 Nov"})
bk = [t for _, k, t in out if k == "booking-ready"]
ok(len(bk) == 2 and "BOOKING SIAP" in bk[0] and "7-9 Nov" in bk[0], "booking-ready goes to both owners once")
ok(c.execute("SELECT awaiting_ts IS NOT NULL FROM leads WHERE jid='bk'").fetchone()[0] == 1, "a booking marks the lead as waiting on the owners")
