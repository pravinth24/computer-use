"""Fixture web server for the simulated desktop: serves the fake Mac apps and
keeps the state each app reports, so a scenario can check the outcome."""
from __future__ import annotations

import json
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

APPS = Path(__file__).parent / "apps"
STATE: dict[str, dict] = {}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(APPS), **kw)

    def log_message(self, *a):
        pass

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/state":
            return self._json(STATE)
        if path in ("/search", "/page", "/"):
            self.path = {"/search": "/search.html", "/page": "/page.html", "/": "/search.html"}[path] + (
                "?" + urlsplit(self.path).query if urlsplit(self.path).query else "")
        return super().do_GET()

    def do_POST(self):
        path = urlsplit(self.path).path
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        if path == "/reset":
            STATE.clear()
        elif path.startswith("/state/"):
            STATE[path.removeprefix("/state/")] = json.loads(body or b"{}")
        return self._json({"ok": True})

    def _json(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 8800), Handler).serve_forever()
