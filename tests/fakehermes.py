"""What the plugin tests share: a Hermes folder with the files of this repo and made-up owners, and a stand-in for the
parts of Hermes the plugins import."""
import importlib.util
import logging
import shutil
import sys
import types
from unittest import mock

import support

OWNER, OTHER_OWNER, BOT = "6281200000001", "6281200000002", "6281200000003"           # as in sewa.example.json
OTHER_LID, STRANGER = "100000000000002@lid", "6281300000009@s.whatsapp.net"           # the other owner, as WhatsApp names her
for name in ("owner-guard", "sewa-leads"):
    logging.getLogger(name).addHandler(logging.NullHandler())                         # the tests cause warnings on purpose
    logging.getLogger(name).propagate = False


def module(name, **names):
    m = types.ModuleType(name)
    vars(m).update(names)
    return m


def aliases(ident):
    ident = ident.split("@")[0].split(":")[0]
    return {ident, OTHER_OWNER, OTHER_LID[:-4]} if ident in (OTHER_OWNER, OTHER_LID[:-4]) else {ident}


class Hermes(support.Case):
    def setUp(self):
        super().setUp()
        home = self.dir / "hermes"
        self.sewa = home / "profiles/sewa"
        self.guard_file, self.leads_file = home / "plugins/owner-guard/__init__.py", self.sewa / "plugins/sewa-leads/__init__.py"
        shutil.copytree(support.ROOT / "hermes", home, ignore=shutil.ignore_patterns("sim", "__pycache__"))
        for example in self.sewa.glob("*.example.*"):           # over the real ones, which are here on the owner's PC
            shutil.copy(example, self.sewa / example.name.replace(".example", ""))
        self.session = {}
        modules = mock.patch.dict(sys.modules, {
            "gateway": module("gateway", __path__=[]),
            "gateway.session_context": module("gateway.session_context", get_session_env=self.session.get),
            "gateway.whatsapp_identity": module("gateway.whatsapp_identity", expand_whatsapp_aliases=aliases)})
        modules.start()
        self.addCleanup(modules.stop)
        self.patch(sys, path=list(sys.path))                    # the leads plugin adds its folder

    def load(self, file):
        spec = importlib.util.spec_from_file_location("plugin", file)
        plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin)
        return plugin

    def load_leads(self):
        """The leads plugin; what it sends is in `sent` as (to, kind, text), and the model says what is in `answers`."""
        self.leads, self.sent, self.asked, self.answers = self.load(self.leads_file), [], [], []
        self.patch(self.leads, HUMAN_DELAY=False, ask=self.model, _typing=lambda jid: None, _start_loop=lambda: None,
                   send=lambda to, text, kind: self.sent.append((to, kind, text)) or 1,
                   _report=lambda text: self.sent.extend((to, "abuse-report", text) for to in self.leads.OWNERS))
        self.addCleanup(lambda: [t.cancel() for t in self.leads._timers.values()])

    def model(self, system, messages, **settings):
        self.asked.append((system, messages, settings))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def writes(self, jid, chat_type="dm", platform="whatsapp"):
        """From here on it is this person's turn."""
        self.session.clear()
        self.session.update(HERMES_SESSION_PLATFORM=platform, HERMES_SESSION_CHAT_ID=jid, HERMES_SESSION_USER_ID=jid,
                            HERMES_SESSION_CHAT_TYPE=chat_type)

    @staticmethod
    def event(jid, text, name="Tamu", sent=None):
        """A message as the gateway hands it to the plugins before anything else."""
        source = types.SimpleNamespace(platform=types.SimpleNamespace(value="whatsapp"), chat_id=jid, user_id=jid,
                                       user_id_alt=None, user_name=name, chat_type="dm")
        return types.SimpleNamespace(source=source, text=text, raw_message={"timestamp": sent})
