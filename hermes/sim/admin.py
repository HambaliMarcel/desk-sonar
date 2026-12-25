"""The live rental admin without WhatsApp: the installed plugin and prompt on the local model. What it would send is
kept in OUTBOX. This goes past Hermes itself, so after a change in the Hermes settings try a real chat too."""
import importlib.util
import os
import sys
import time
import types
from pathlib import Path

HERMES = Path(os.environ["LOCALAPPDATA"]) / "hermes"
sys.path.insert(0, str(HERMES / "hermes-agent"))
from gateway.session_context import clear_session_vars, set_session_vars  # noqa: E402

spec = importlib.util.spec_from_file_location("sewa_leads", HERMES / "profiles/sewa/plugins/sewa-leads/__init__.py")
leads = importlib.util.module_from_spec(spec)
spec.loader.exec_module(leads)
OUTBOX = []
USED = {}                                       # the admin's calls to the model: kind -> calls and seconds
PROMPT = leads._fill_in((HERMES / "profiles/sewa/SOUL.md").read_text(encoding="utf-8")) + leads._voice()
ask = leads.ask
leads.send = lambda to, text, kind: OUTBOX.append(dict(to=to, kind=kind, text=text)) or 1
leads._report = lambda text: OUTBOX.append(dict(to="owners", kind="abuse-report", text=text))
leads._typing = lambda jid: None
leads._send_rest = lambda jid, parts: None
leads._start_loop = lambda: None
leads.HUMAN_DELAY = False
leads.CLASSIFY_AFTER_S = 3600                   # judged when classify() is called, not on a timer


def _count(kind):
    """From here on the plugin's calls to the model are counted under this name."""
    def counted(*a, **settings):
        start = time.time()
        try:
            return ask(*a, **settings)
        finally:
            used = USED.setdefault(kind, dict(calls=0, seconds=0.0))
            used["calls"] += 1
            used["seconds"] += time.time() - start
    leads.ask = counted


def reply(jid, text, history, name=""):
    """What the gateway does for one message, with the plugin's hooks in the same order. Returns (answer, None), or
    (None, why) when the plugin does not answer. `history` is this chat as the model sees it; it grows here."""
    session = set_session_vars(platform="whatsapp", chat_id=jid, user_id=jid, chat_type="dm", user_name=name)
    try:
        _count("gate")
        source = types.SimpleNamespace(platform=types.SimpleNamespace(value="whatsapp"), user_id=jid, user_id_alt=None,
                                       chat_id=jid, chat_type="dm", user_name=name)
        found = leads.dispatch_check(source, text, [jid]) or {}
        if found.get("action") == "skip":
            return None, found["reason"]
        text = found.get("text", text)
        context = leads.on_pre_llm_call(user_message=text, platform="whatsapp", sender_id=jid)["context"]
        _count("reply")
        draft = leads.ask(PROMPT, [*history, {"role": "user", "content": context + "\n\n" + text}], max_tokens=4000, timeout=300)
        leads._voiced.add(jid)
        leads.on_transform_llm_output(response_text=draft or "oke kak")
        leads._timers.pop(jid).cancel()
        history += [{"role": "user", "content": text}, {"role": "assistant", "content": draft}]
        with leads._db() as c:
            return c.execute("SELECT text FROM msgs WHERE jid=? AND role='admin' ORDER BY ts DESC LIMIT 1", (jid,)).fetchone()[0], None
    finally:
        clear_session_vars(session)


def classify(jid):
    _count("classify")
    leads._safe(leads.classify, jid)
