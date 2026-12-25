"""python tests/test_gateway.py  (no audio device, no other service needed)"""
import http.client
import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import gateway, service  # noqa: E402

seen = []


class Other(BaseHTTPRequestHandler):
    """Stands in for the service behind the gateway and answers with what it got."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *a): pass

    def answer(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        seen.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body))
        same = self.headers.get("If-None-Match") == '"v1"'
        out = b"" if same else b"x" * 5000
        self.send_response(304 if same else 200)
        self.send_header("ETag", '"v1"'); self.send_header("Content-Type", "text/javascript"); self.send_header("Set-Cookie", "no=1")
        self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)

    do_GET = do_POST = do_PATCH = do_DELETE = answer


def serve(handler):
    srv = service.Site(("127.0.0.1", 0), handler); srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_port


def ask(method, path, body=None, **headers):
    c = http.client.HTTPConnection("127.0.0.1", site, timeout=10)
    c.request(method, path, body, {k.replace("_", "-"): v for k, v in headers.items()})
    r = c.getresponse(); data = r.read(); c.close()
    return r, data


other, port = serve(Other)
_, site = serve(service.Handler)
gateway.SERVICES["workshop"] = port

# a file comes back whole, with its own type, and with the headers every answer of this site has
r, data = ask("GET", "/workshop/app.js?v=2")
assert r.status == 200 and len(data) == 5000 and r.headers["Content-Type"] == "text/javascript" and r.headers["ETag"] == '"v1"'
assert r.headers["X-Content-Type-Options"] == "nosniff" and "Set-Cookie" not in r.headers
assert seen[-1][1] == "/app.js?v=2" and seen[-1][2]["host"] == f"127.0.0.1:{port}"
r, data = ask("GET", "/workshop/app.js", If_None_Match='"v1"')
assert r.status == 304 and not data

# changes go through with their guard header and body; cookies and other headers stay here
for method in ("POST", "PATCH", "DELETE"):
    r, _ = ask(method, "/workshop/api/item/x", b'{"a":1}', X_Uranium="1", Content_Type="application/json", Cookie="secret=1")
    assert r.status == 200 and seen[-1][0] == method and seen[-1][3] == b'{"a":1}' and seen[-1][2]["x-uranium"] == "1" and "cookie" not in seen[-1][2]

# only this site's own names, only sane sizes, only the services that are listed
n = len(seen)
for name in ("evil.example", "pc.example.com.evil.example"):
    assert ask("GET", "/workshop/api/state", Host=name)[0].status == 403
for name in ("uranium.tail1234.ts.net", "pc.example.com"):
    assert ask("GET", "/workshop/api/state", Host=name)[0].status == 200
assert ask("POST", "/workshop/api/item", b"", Content_Length="-5")[0].status == 400
assert ask("POST", "/workshop/api/item", b"", Content_Length=str(gateway.MOST + 1))[0].status == 413
assert ask("PATCH", "/api/settings")[0].status == 404 and ask("GET", "/nothing/here")[0].status == 404
assert len(seen) == n + 2

# the pages of this site: only the workshop page may load script files from here
r, page = ask("GET", "/workshop")
assert r.status == 200 and b"data-workshop" in page and "script-src https://cdnjs" in r.headers["Content-Security-Policy"] and "'self' 'sha256-" in r.headers["Content-Security-Policy"].split(";")[1]
r, _ = ask("GET", "/sewa")
assert r.status == 200 and "'self'" not in r.headers["Content-Security-Policy"].split(";")[1]
for name in ("dashboard.html", "sewa.html", "bridge.html", "cost.html"):
    assert 'href="/workshop"' in (service.HERE / name).read_text(encoding="utf-8"), name

# a page full of pictures: over Tailscale the browser asks for all of them at the same moment, before the first is answered
late = service.Site(("127.0.0.1", 0), service.Handler)
waiting = [socket.create_connection(late.server_address, timeout=5) for _ in range(60)]
for c in waiting: c.close()
late.server_close()

# the service is off: a clear answer, not a crash
other.shutdown(); other.server_close()
r, data = ask("GET", "/workshop/api/state")
assert r.status == 502 and "not running" in json.loads(data)["error"]
print("gateway ok")
