"""Add up one round of run_sim.py: python summarize.py R1"""
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
chats = [json.loads(f.read_text(encoding="utf-8")) for f in sorted((Path(__file__).parent / (sys.argv[1:] or ["R1"])[0]).glob("*.json"))]
total = {}
for r in chats:
    print(f"{r['n']:02d} {r['tag']:<20} turns={r['turns']:<2} stage={r['stage']:<4} status={r['status']:<7} strikes={r['strikes']} "
          f"calls={ {k: v['calls'] for k, v in r['used'].items()} } out={[o['kind'] for o in r['outbox']]}")
    for kind, used in r["used"].items():
        calls, seconds = total.get(kind, (0, 0))
        total[kind] = calls + used["calls"], seconds + used["seconds"]
print(f"\n{len(chats)} chats, {sum(r['turns'] for r in chats)} turns")
for kind, (calls, seconds) in total.items():
    print(f"  {kind:<9} {calls} calls, {seconds / calls:.1f} s each")
