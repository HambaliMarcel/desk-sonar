"""Other services of this PC, shown inside this site.

Each service lives in its own repository and listens on its own port of 127.0.0.1. This file only passes requests on, so a
browser sees one site: no extra port to open, no CORS, and it works at every address of this site.

The service sees 127.0.0.1 as its own address, so it cannot tell a stranger's website from ours. The gate in web.py does,
before a request comes here.
"""
import http.client

SERVICES = {"workshop": 8760}            # first part of the path -> port
MOST = 16 << 20                          # largest body passed on: a photo from a phone
TIMEOUT = 30
FORTH = ("Accept", "Accept-Encoding", "Content-Type", "If-None-Match", "X-Uranium")
BACK = ("Cache-Control", "Content-Disposition", "Content-Encoding", "Content-Type", "ETag", "Vary")


def find(path):
    """(service, path there) for an address like /workshop/app.js, None for an address of our own."""
    name, _, rest = path[1:].partition("/")
    return (name, "/" + rest) if rest and name in SERVICES else None


def ask(name, method, path, headers, body):
    """What the service answers: (status, headers, body). Raises OSError or HTTPException when it is not there."""
    link = http.client.HTTPConnection("127.0.0.1", SERVICES[name], timeout=TIMEOUT)
    try:
        link.request(method, path, body or None, {k: headers[k] for k in FORTH if headers[k]})
        r = link.getresponse()
        return r.status, {k: r.headers[k] for k in BACK if r.headers[k]}, r.read()
    finally:
        link.close()
