"""Full-cycle simulation of the NestHaven Arunika rental admin against 20 prospect personas.

The admin side runs the live plugin (guard, context, polish, classifier) against the real leads.db, so every chat shows
up on the Uranium Sewa page as its own lead (dummy numbers 620R00000000NN, note "SIMULASI"). Nothing reaches WhatsApp
(see admin.py), and no follow-up is ever due for these leads. The prospect is played by the same local model. The
result of each chat, with the admin's calls to the model, goes to R1/NN.json; summarize.py adds them up.

  python run_sim.py R1            # all 20
  python run_sim.py R1 3 7        # only scenarios 3 and 7
"""
import json
import sys
import time
from pathlib import Path

from admin import OUTBOX, USED, ask, classify, leads, reply
from scenarios import SCENARIOS

sys.stdout.reconfigure(encoding="utf-8")
ROUND = sys.argv[1] if len(sys.argv) > 1 else "R1"
ONLY = {int(x) for x in sys.argv[2:]}
OUT = Path(__file__).parent / ROUND
MAX_TURNS = 16

SIM_SYSTEM = """Kamu memerankan CALON PENYEWA (bukan admin) yang chat WhatsApp ke admin sewa apartemen "NestHaven Arunika"
(unit 1BR di Arunika Park, Kota Mandalasari). Tetap di peran, realistis kayak orang beneran di WhatsApp: singkat, typo wajar,
gaya sesuai persona. Jangan jelasin kalau kamu simulasi. Jangan nulis atas nama admin.

Persona: {persona}
Nama: {name}
Tujuanmu: {goal}

Balas JSON: {{"message": "pesan WA berikutnya (boleh beberapa baris)", "end": true/false}}. end=true kalau obrolan
sewajarnya selesai (deal, nyerah, pergi, atau udah nggak ada yang perlu ditanya) - pesan terakhir tetap diisi (boleh
"ok"/"makasih"). Jangan end sebelum pesan ke-8 kecuali admin berhenti membalas; biasanya 8-14 pesan.
Sekarang tengah malam WIB (sekitar jam 01.00), jadi sapaan "selamat siang" nggak cocok."""
SIM_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["message", "end"],
              "properties": {"message": {"type": "string"}, "end": {"type": "boolean"}}}


def prospect_turn(sc, convo):
    msgs = [{"role": "assistant" if who == "calon" else "user", "content": text} for who, text in convo]
    if not msgs or msgs[0]["role"] == "assistant":
        msgs.insert(0, {"role": "user", "content": "(mulai chat duluan ke admin)"})
    return ask(SIM_SYSTEM.format(**sc), msgs, max_tokens=1500, timeout=300, schema=SIM_SCHEMA)


def run(sc):
    n = sc["n"]
    jid = f"620{ROUND[-1]}000000{n:02d}@s.whatsapp.net"
    with leads._db() as c:                               # a re-run of the same round starts clean
        for t in ("msgs", "trail", "leads"):
            c.execute(f"DELETE FROM {t} WHERE jid=?", (jid,))
    USED.clear()
    OUTBOX.clear()
    convo, history, log = [], [], []
    for turn in range(MAX_TURNS):
        p = prospect_turn(sc, convo)
        answer, skipped = reply(jid, p["message"], history, sc["name"])
        log.append(dict(calon=p["message"], admin=answer, skipped=skipped))
        print(f"[{n:02d} {sc['tag']}] > {p['message'][:110]!r}")
        print(f"            < {(answer or '(DIAM: ' + str(skipped) + ')')[:160]!r}")
        convo += [("calon", p["message"]), ("admin", answer or "(admin tidak membalas)")]
        if turn in (5, 10):
            classify(jid)
        if p["end"]:
            break
    classify(jid)
    with leads._db() as c:
        c.execute("UPDATE leads SET name=?, note=?, followup_ts=?, followup2_ts=? WHERE jid=?",
                  (f"SIM{ROUND}-{n:02d} {sc['tag']} ({sc['name']})", f"SIMULASI {ROUND}: {sc['persona'][:160]}", time.time(), time.time(), jid))
        stage, status, strikes, info = c.execute("SELECT stage, status, strikes, info FROM leads WHERE jid=?", (jid,)).fetchone()
    res = dict(n=n, tag=sc["tag"], jid=jid, turns=len(log), stage=stage, status=status, strikes=strikes, info=json.loads(info or "{}"),
               used=USED, outbox=OUTBOX, log=log)
    (OUT / f"{n:02d}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[{n:02d}] done: {len(log)} turns, stage {stage}, status {status}\n")


OUT.mkdir(exist_ok=True)
for scenario in SCENARIOS:
    if not ONLY or scenario["n"] in ONLY:
        try:
            run(scenario)
        except Exception as e:
            print(f"[{scenario['n']:02d}] FAILED: {e!r}")
