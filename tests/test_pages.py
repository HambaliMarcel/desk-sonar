"""The pages against the server: every address they ask for exists, every change carries the header, every element they fill is there."""
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from support import ROOT

import web

PAGES = {name: (ROOT / name).read_text(encoding="utf-8") for name in web.PAGES.values()}
CALL = re.compile(r"""(\w+)\((?:'POST', )?['"`](/(?:api|debug|meta|stream)[^'"`?$]*)(.{0,90})""")
SCRIPT = re.compile(r"<script>(.*?)</script>", re.S)


def method(page, function, rest):
    """What a call sends: post() of the dashboard, api(path, body) of Sewa, or whatever fetch is told."""
    if function in ("post", "open") or "method: 'POST'" in rest or (page == "sewa.html" and re.match(r"['`], \{", rest)):
        return "POST"
    return "GET"


class Pages(unittest.TestCase):
    def test_every_address_exists_with_that_method(self):
        calls = [(page, method(page, function, rest), path) for page, text in PAGES.items() for function, path, rest in CALL.findall(text)]
        self.assertGreater(len(calls), 50)
        self.assertEqual([c for c in calls if c[1:] not in web.ROUTES], [])

    def test_every_change_carries_the_header(self):
        for page, text in PAGES.items():
            for line in text.splitlines():
                if "fetch(" in line and "'POST'" in line:
                    self.assertRegex(line, r"X-Uranium|hdr\(\)", page)

    def test_every_element_a_script_names_is_on_the_page(self):
        for page, text in PAGES.items():
            named = {i for script in SCRIPT.findall(text) for i in re.findall(r"\$\('([\w-]+)'\)", script)}
            there = {i for i in named if re.search(rf"""\bid=["']({i}["']|{i.rstrip('0123456789')}\$\{{)""", text)}     # id="cm${n}" makes cm0
            self.assertEqual(named - there, set(), page)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_scripts_parse(self):
        with tempfile.TemporaryDirectory() as folder:
            for page, text in PAGES.items():
                for n, script in enumerate(SCRIPT.findall(text)):
                    file = Path(folder) / f"{page}-{n}.js"
                    file.write_text(script, encoding="utf-8")
                    done = subprocess.run(["node", "--check", str(file)], capture_output=True, text=True, timeout=60)
                    self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
