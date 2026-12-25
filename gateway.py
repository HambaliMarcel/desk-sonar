"""Other services of this PC, shown inside this site.

Each service lives in its own repository and listens on its own port of 127.0.0.1. This file only passes requests on, so a
browser sees one site: no extra port to open, no CORS, and it works at every address of this site (this PC, Tailscale,
pc.example.com behind the Cloudflare login).
"""
import http.client
import json
import re

SERVICES = {"workshop": 8760}            # first part of the path -> port
MOST = 16 << 20                          # largest body passed on: a photo from a phone
TIMEOUT = 30
FORTH = ("Accept", "Accept-Encoding", "Content-Type", "If-None-Match", "X-Uranium")
BACK = ("Cache-Control", "Content-Disposition", "Content-Encoding", "Content-Type", "ETag", "Vary")
# The service sees 127.0.0.1 as its own address, so the check against a stranger's domain that points at this PC happens here
OURS = re.compile(r"(127\.0\.0\.1|localhost)(:\d+)?|[\w-]+\.[\w-]+\.ts\.net|pc\.example\.com")


def forward(h):
    """Pass request `h` (a BaseHTTPRequestHandler) to the service it is for. False: it is not for any of them."""
    name, slash, rest = h.path[1:].partition("/")
    port = SERVICES.get(name)
    if port is None or not slash or not rest:
        return False
    if not OURS.fullmatch(h.headers.get("Host") or ""):
        return _say(h, 403, "This address is not allowed.")
    try:
        size = int(h.headers.get("Content-Length") or 0)
    except ValueError:
        size = -1
    if not 0 <= size <= MOST:
        return _say(h, 413 if size > 0 else 400, "The file is too big." if size > 0 else "Bad request.")
    link = http.client.HTTPConnection("127.0.0.1", port, timeout=TIMEOUT)
    try:
        body = h.rfile.read(size) if size else None
        link.request(h.command, "/" + rest, body, {k: h.headers[k] for k in FORTH if h.headers[k]})
        r = link.getresponse()
        answer = r.read()
    except (OSError, http.client.HTTPException):
        return _say(h, 502, f"{name} is not running.")
    finally:
        link.close()
    h.send_response(r.status)
    for k in BACK:
        if r.headers[k]:
            h.send_header(k, r.headers[k])
    h.send_header("Content-Length", str(len(answer)))
    h.end_headers()
    h.wfile.write(answer)
    return True


def _say(h, code, text):
    body = json.dumps({"error": text}).encode()
    h.send_response(code)
    h.send_header("Content-Type", "application/json"); h.send_header("Cache-Control", "no-store")
    h.send_header("Content-Length", str(len(body))); h.end_headers(); h.wfile.write(body)
    return True
