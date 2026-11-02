"""Offline checks for owner modes, slash rewriting and the lead brief. Nothing is sent to WhatsApp."""
import importlib.util, json, sys, types
from pathlib import Path
sys.stdout.reconfigure(encoding="utf-8")
H = Path(r"C:\Users\you\AppData\Local\hermes")
sys.path.insert(0, str(H / "hermes-agent"))
from gateway.session_context import set_session_vars, clear_session_vars


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m


ok = lambda c, msg: print(("PASS " if c else "FAIL ") + msg)
g = load("og", H / "plugins/owner-guard/__init__.py")
s = load("sl", H / "profiles/sewa/plugins/sewa-leads/__init__.py")
import tempfile
s.DB = Path(tempfile.mkdtemp()) / "leads.db"          # never touch the real leads.db
g.MODES = Path(__file__).with_name("modes_test.json"); g.MODES.unlink(missing_ok=True)
sent = []
g._sewa = types.SimpleNamespace(                      # stand-in for the sewa plugin: record calls, touch no DB
    on_pre_llm_call=lambda **k: sent.append(("in", k["user_message"])) or {"context": "SEWA-CONTEXT"},
    on_transform_llm_output=lambda **k: sent.append(("out", k["response_text"])) or None,
    ADMIN_MODEL="claude-sonnet-5-5", ADMIN_EFFORT="low", with_voice=lambda r: {**r, "system": r["system"] + " VOICE"},
    archive_test_lead=lambda jid: None)
g.LEADS_DB = Path(__file__).with_name("nope.db")

SARI = dict(platform="whatsapp", chat_id="100000000000002@lid", user_id="100000000000002@lid", chat_type="dm")
BUDI = dict(platform="whatsapp", chat_id="6281200000001@s.whatsapp.net", user_id="6281200000001@s.whatsapp.net", chat_type="dm")
STRANGER = dict(platform="whatsapp", chat_id="6281234567890@s.whatsapp.net", user_id="6281234567890@s.whatsapp.net", chat_type="dm")
req = lambda text: {"system": "CINDY SOUL", "tools": [1], "messages": [{"role": "user", "content": text}]}
skill_admin = (H / "skills/admin/SKILL.md").read_text(encoding="utf-8")
skill_cindy = (H / "skills/cindy/SKILL.md").read_text(encoding="utf-8")


def turn(ctx, text):
    tok = set_session_vars(**ctx)
    try:
        pre = g.on_pre_llm_call(user_message=text, platform="whatsapp", sender_id=ctx.get("user_id", ""))
        r = g.on_llm_request(req(text), api_mode="anthropic_messages")
        t = g.on_pre_tool_call(tool_name="terminal")
        g.on_transform_llm_output(response_text="reply")
        return pre, r, t, g.mode()
    finally:
        clear_session_vars(tok)


pre, r, t, m = turn(SARI, "halo cindy")
ok(m == "cindy" and r is None and t is None, "Sari starts in Cindy mode with tools")
tok = set_session_vars(**SARI)
g.on_pre_llm_call(user_message=skill_admin, platform="whatsapp", sender_id=SARI["user_id"])
sw = g.on_llm_request(req(skill_admin), api_mode="anthropic_messages")["request"]
ok(sw["system"].endswith(g.CONFIRM["admin"]) and sw["messages"] == [{"role": "user", "content": "ok"}] and "tools" not in sw,
   "switch turn: the model is asked for exactly the confirmation, no Cindy prompt, no history, no tools")
conf = g.on_transform_llm_output(response_text="Gue nggak bisa aktifin mode admin...")
clear_session_vars(tok)
m = g._modes().get("6281200000002")
ok(m == "admin" and conf == g.CONFIRM["admin"], "/admin switches Sari and the reply is the fixed confirmation")
# admin-mode history: only since /admin, no thinking blocks, starts with the user
hist = {"system": "x", "messages": [{"role": "user", "content": "old cindy chat"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "..", "signature": "s"}, {"type": "text", "text": "old"}]},
        {"role": "user", "content": "[[URANIUM-MODE:admin]] skill"}, {"role": "assistant", "content": [{"type": "thinking", "thinking": "..", "signature": "s"}, {"type": "text", "text": "Mode admin sewa aktif"}]},
        {"role": "user", "content": "Halo kak unit masih ada?"}]}
h = g._admin_history(hist)["messages"]
ok(h[0]["role"] == "user" and h[0]["content"] == "Halo kak unit masih ada?" and len(h) == 1,
   "admin mode sends only the chat after the confirmation, without Cindy's history or thinking blocks")
pre, r, t, m = turn(SARI, "Halo kak, unit masih ada?")
ok(r and "tools" not in r["request"] and "NestHaven Arunika" in r["request"]["system"] and t["action"] == "block"
   and pre == {"context": "SEWA-CONTEXT"} and ("in", "Halo kak, unit masih ada?") in sent and ("out", "reply") in sent,
   "Sari in admin mode: rental SOUL, no tools, logged through the sewa plugin")
ok(r["request"]["model"] == "claude-sonnet-5-5" and r["request"]["output_config"]["effort"] == "low"
   and r["request"]["system"].endswith("VOICE"), "admin mode runs the rental admin's model, effort and voice")
pre, r, t, m = turn(BUDI, "jam berapa?")
ok(m == "cindy" and r is None and t is None, "Budi is unaffected by Sari's mode")
pre, r, t, m = turn(SARI, skill_cindy)
pre, r, t, m = turn(SARI, "cek suhu PC dong")
ok(m == "cindy" and r is None and t is None, "/cindy brings Sari back to Cindy with tools")
pre, r, t, m = turn(STRANGER, skill_admin)
ok(m == "cindy" and r and "tools" not in r["request"] and "admin" not in json.loads(g.MODES.read_text()).get("6281234567890", ""),
   "a stranger carrying the /admin text gets no mode and no tools")


def ev(text, uid):
    src = types.SimpleNamespace(platform=types.SimpleNamespace(value="whatsapp"), user_id=uid, user_id_alt=None, chat_id=uid, chat_type="dm")
    return types.SimpleNamespace(source=src, text=text)


for name, mod in (("owner-guard", g), ("sewa-leads", s)):
    r1 = mod.on_pre_gateway_dispatch(event=ev("/help", "6281234567890@s.whatsapp.net"))
    r2 = mod.on_pre_gateway_dispatch(event=ev("/admin", "100000000000002@lid"))
    r3 = mod.on_pre_gateway_dispatch(event=ev("/status", "6281200000001@s.whatsapp.net"))
    r4 = mod.on_pre_gateway_dispatch(event=ev("halo", "6281234567890@s.whatsapp.net"))
    ok(r1 == {"action": "rewrite", "text": "help"} and r2 is None and r3 is None and r4 is None,
       f"{name}: a stranger's /help becomes plain text; owners keep slash commands")
g.MODES.unlink(missing_ok=True)
