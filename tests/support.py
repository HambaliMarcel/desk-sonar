"""What the tests share: no sound device, no network, a database in a temporary folder, a server on a free port.

Import this before anything of the project. Nothing here reads or writes data/, .env or another program's files."""
import contextlib
import gzip
import http.client
import json
import logging
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))


class Sound(types.ModuleType):
    """Stands in for sounddevice. Like PortAudio it lists the devices once, when it starts."""
    SPEAKER, MIC = ("Speakers (Realtek(R) Audio)", 0, 2), ("Microphone (KiiP M9)", 1, 0)

    def __init__(self):
        super().__init__("sounddevice")
        self._initialized = 1
        self.reset()

    def reset(self):
        self.plugged = [self.SPEAKER, self.MIC]
        self.listed = list(self.plugged)
        self.open = []                      # streams that were opened and not closed
        self.fails = None                   # "in" or "out": that stream refuses to open

    def _terminate(self):
        self._initialized -= 1
        self.open.clear()

    def _initialize(self):
        self._initialized += 1
        self.listed = list(self.plugged)

    def query_devices(self):
        return [{"name": n, "hostapi": 0, "max_input_channels": i, "max_output_channels": o} for n, i, o in self.listed]

    def query_hostapis(self, _):
        return {"name": "Windows WASAPI"}

    def _stream(self, kind):
        if self.fails == kind:
            raise RuntimeError(f"{kind} stream does not open")
        s = mock.MagicMock(active=True)
        self.open.append(s)
        s.__enter__.return_value = s
        s.__exit__.side_effect = lambda *a: self.open.remove(s) and None
        return s

    def OutputStream(self, **_):
        return self._stream("out")

    def InputStream(self, **_):
        return self._stream("in")


class Web:
    """Stands in for the internet: answers what a test put in `answers` (part of the address -> bytes), else fails."""
    def __init__(self):
        self.reset()

    def reset(self):
        self.answers, self.asked = {}, []

    def open(self, request, data=None, timeout=None):
        url = request if isinstance(request, str) else request.full_url
        self.asked.append(url)
        for part, body in self.answers.items():
            if part in url:
                answer = mock.MagicMock()
                answer.read.return_value = body
                answer.__enter__.return_value = answer
                return answer
        raise OSError("no network in tests")


sound = sys.modules["sounddevice"] = Sound()
internet = Web()
urllib.request.install_opener(internet)
logging.getLogger("sonar").addHandler(logging.NullHandler())        # the tests cause warnings on purpose
logging.getLogger("sonar").propagate = False

import analysis  # noqa: E402
import bridge  # noqa: E402
import costpage  # noqa: E402
import echo  # noqa: E402
import gateway  # noqa: E402
import homeintel  # noqa: E402
import pcmon  # noqa: E402
import pulse  # noqa: E402
import retention  # noqa: E402
import sewa  # noqa: E402
import transcribe  # noqa: E402
import web  # noqa: E402
from engine import SR, Engine  # noqa: E402
from store import Store  # noqa: E402

NOWHERE = Path(tempfile.gettempdir()) / "desk-sonar-tests-nothing-here"       # until a test gives its own folder
analysis.ENV = NOWHERE / ".env"
sewa.DB, sewa.SETTINGS, sewa.TOKEN, costpage.LAST = NOWHERE / "leads.db", NOWHERE / "sewa.json", NOWHERE / "token", NOWHERE / "cost.json"


class Case(unittest.TestCase):
    """A test with a folder of its own; every path the project writes to or reads from outside points into it."""
    def setUp(self):
        sound.reset()
        internet.reset()
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.patch(analysis, ENV=self.dir / ".env")
        self.patch(sewa, DB=self.dir / "leads.db", SETTINGS=self.dir / "sewa.json", TOKEN=self.dir / "token")
        self.patch(costpage, LAST=self.dir / "cost.json")
        self.patch(gateway, SERVICES={"workshop": 0})        # never the real one
        self.patch(bridge, DATA=self.dir, LOG=self.dir / "bridge.jsonl", FILES=self.dir / "files", TOKEN_FILE=self.dir / "bridge-token.txt",
                   ACKS=self.dir / "acks.json", TRANSCRIPTS=self.dir / "transcripts", TERMINALS=self.dir / "terminals", CURSOR_DB=self.dir / "cursor.db",
                   _fails={}, _acks={}, _seq=0)

    def patch(self, target, **values):
        for name, value in values.items():
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def new_store(self):
        store = Store(self.dir / "sonar.db")
        self.addCleanup(store.close)
        return store


class WithStore(Case):
    def setUp(self):
        super().setUp()
        self.store = self.new_store()

    def faults(self):
        return [m for m, in self.store.q("SELECT msg FROM health WHERE level!='info' ORDER BY ts")]

    def build(self):
        """Everything service.main() builds, not started."""
        store = self.store
        self.engine = Engine(store)
        self.mon = pcmon.PcMon(store)
        self.retention = retention.Retention(store, store.path)
        self.engine.echo = echo.Echo(store, self.engine)
        self.engine.ears = transcribe.Ears(store, SR)
        self.intel = homeintel.HomeIntel(store, self.engine, self.mon)
        self.pulse = pulse.Pulse(store, self.engine, self.intel)


class WithServer(WithStore):
    """A running server; `ask` sends what a page on this PC would send."""
    def setUp(self):
        super().setUp()
        self.build()
        bridge.init()
        self.server = web.make_server(("127.0.0.1", 0), store=self.store, engine=self.engine, mon=self.mon, intel=self.intel, pulse=self.pulse)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close(), thread.join()))
        self.port = self.server.server_address[1]

    def ask(self, method, path, body=None, **headers):
        """(status, answer). A header set to None is left out."""
        sent = {"Host": f"127.0.0.1:{self.port}", "X-Uranium": "1"} | {k.replace("_", "-"): v for k, v in headers.items()}
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request(method, path, json.dumps(body) if isinstance(body, (dict, list)) else body, {k: v for k, v in sent.items() if v is not None})
            r = c.getresponse()
            raw = r.read()
            self.headers = r.headers
            if r.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return r.status, json.loads(raw) if r.headers.get_content_type() == "application/json" else raw
        finally:
            c.close()


def wait_for(true, seconds=5):
    """Wait for something another thread does."""
    end = time.time() + seconds
    while not true() and time.time() < end:
        time.sleep(0.01)
    return true()


class Done(BaseException):
    """Raised from a pause, to end one of the project's endless loops."""


def run_loop(loop, turns=1):
    """Run an endless loop of the project up to its pause number `turns`."""
    with mock.patch.object(time, "sleep", side_effect=[None] * (turns - 1) + [Done]), contextlib.suppress(Done):
        loop()


class Note:
    """Stands in for the anthropic package: counts what would have been paid and returns the same note each time."""
    def __init__(self, text='{"headline": "ok", "summary": "ok", "insights": []}'):
        self.text, self.sent = text, []
        self.messages = self

    def Anthropic(self, **_):
        return self

    def create(self, **request):
        self.sent.append(request)
        usage = types.SimpleNamespace(input_tokens=1000, output_tokens=100, cache_creation_input_tokens=0, cache_read_input_tokens=0)
        return types.SimpleNamespace(stop_reason="end_turn", model="test", usage=usage, content=[types.SimpleNamespace(type="text", text=self.text)])
