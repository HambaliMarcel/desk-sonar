"""Ask the live rental-admin setup (Sonnet + SOUL + VOICE + plugin context) a list of one-off questions, each in a
fresh chat, against a throwaway leads.db. Usage: python probe.py "q1" "q2" ..."""
import os, sys, json, tempfile, importlib.util
from pathlib import Path
import anthropic
sys.stdout.reconfigure(encoding="utf-8")
H = Path(r"C:\Users\you\AppData\Local\hermes")
sys.path.insert(0, str(H / "hermes-agent"))
from gateway.session_context import set_session_vars, clear_session_vars
key = next(l.split("=", 1)[1].strip() for l in (H / ".env").read_text(encoding="utf-8").splitlines() if l.startswith("ANTHROPIC_API_KEY="))
os.environ["ANTHROPIC_API_KEY"] = key
spec = importlib.util.spec_from_file_location("sl", H / "profiles/sewa/plugins/sewa-leads/__init__.py")
s = importlib.util.module_from_spec(spec); spec.loader.exec_module(s)
s.DB = Path(tempfile.mkdtemp()) / "leads.db"; s._start_loop = lambda: None; s.HUMAN_DELAY = False; s._send_rest = lambda j, p: None
cl = anthropic.Anthropic(api_key=key)
SOUL = (H / "profiles/sewa/SOUL.md").read_text(encoding="utf-8")
for i, q in enumerate(sys.argv[1:]):
    jid = f"6299000000{i:02d}@s.whatsapp.net"
    tok = set_session_vars(platform="whatsapp", chat_id=jid, user_id=jid, chat_type="dm")
    try:
        ctx = s.on_pre_llm_call(user_message=q, platform="whatsapp", sender_id=jid)["context"]
        req = s.with_voice({"model": s.ADMIN_MODEL, "max_tokens": 4000, "system": [{"type": "text", "text": SOUL}]})
        r = cl.messages.create(messages=[{"role": "user", "content": ctx + "\n\n" + q}], **req)
        draft = "".join(b.text for b in r.content if b.type == "text")
        first = s.on_transform_llm_output(response_text=draft)
        with s._db() as c:
            sent = c.execute("SELECT text FROM msgs WHERE jid=? AND role='admin' ORDER BY ts DESC LIMIT 1", (jid,)).fetchone()[0]
        for t in list(s._timers.values()): t.cancel()
        print(f"> {q}\n   " + sent.replace("\n\n", "\n   ") + "\n")
    finally:
        clear_session_vars(tok)
