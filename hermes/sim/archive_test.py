import sys, tempfile, time, importlib.util
from pathlib import Path
sys.stdout.reconfigure(encoding="utf-8")
p=r"C:\Users\you\AppData\Local\hermes\profiles\sewa\plugins\sewa-leads\__init__.py"
spec=importlib.util.spec_from_file_location("sl",p); s=importlib.util.module_from_spec(spec); spec.loader.exec_module(s)
s.DB=Path(tempfile.mkdtemp())/"leads.db"
j="100000000000001@lid"
s.guard_inbound(j,"6281200000001","Budi","halo")
with s._db() as c:
    c.execute("INSERT INTO msgs VALUES (?,?,?,?)",(j,time.time(),"prospect","halo"))
    c.execute("UPDATE leads SET info='{\"name\":\"x\"}', stage='warm' WHERE jid=?",(j,))
new=s.archive_test_lead(j)
c=s._db()
ok=lambda b,m: print(("PASS " if b else "FAIL ")+m)
ok(new and c.execute("SELECT COUNT(*) FROM msgs WHERE jid=?",(new,)).fetchone()[0]==1, "old chat moved to the archive lead")
ok(c.execute("SELECT COUNT(*) FROM leads WHERE jid=?",(j,)).fetchone()[0]==0, "owner chat starts from nothing")
print(c.execute("SELECT name,status,stage,followup_ts IS NOT NULL FROM leads WHERE jid=?",(new,)).fetchone())
ok(s.archive_test_lead(j) is None, "second /admin with nothing new: no empty archive")
