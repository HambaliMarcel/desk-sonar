"""Ask the live rental admin some one-off questions, each in a fresh chat, against a throwaway leads.db.
Usage: python probe.py "q1" "q2" ..."""
import sys
import tempfile
from pathlib import Path

from admin import leads, reply

sys.stdout.reconfigure(encoding="utf-8")
with tempfile.TemporaryDirectory() as folder:
    leads.DB = Path(folder) / "leads.db"
    for i, question in enumerate(sys.argv[1:]):
        answer, why = reply(f"6209000000{i:02d}@s.whatsapp.net", question, [])
        print(f"> {question}\n   " + (answer or f"(DIAM: {why})").replace("\n\n", "\n   ") + "\n")
