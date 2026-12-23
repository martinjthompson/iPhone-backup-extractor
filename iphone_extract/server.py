"""Local web interface. Listens on 127.0.0.1 only.

Every API call needs a random per-run token, so other web pages cannot use it.
Passwords arrive in a request body, are used once, and are not logged or stored.
"""

import hmac
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import backup as backups
from .notes import export as notes_export
from .notes.store import NotesStore

_UI = os.path.join(os.path.dirname(__file__), "ui.html")
_MAX_REQUEST = 16 << 20


class App:
    def __init__(self):
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.backup = None
        self.store = None
        self.progress = [0, 0]
        self.last_export = None

    def close(self):
        if self.store is not None:
            self.store.close()
        if self.backup is not None:
            self.backup.close()
        self.store = self.backup = None

    # Each api_* method takes the decoded request and returns a JSON-able value.

    def api_backups(self, request):
        path = request.get("path") or backups.DEFAULT_ROOT
        return {"root": path, "backups": backups.find_backups(path), "mac": sys.platform == "darwin",
                "destination": os.path.expanduser("~/iPhone Notes")}

    def api_open(self, request):
        self.close()
        self.backup = backups.Backup(request["path"], request.pop("password", None))
        self.store = NotesStore(self.backup)
        notes = [{"key": n.key, "title": n.title or "Untitled",
                  "folder": " / ".join(p for p in [n.account] + n.folder if p),
                  "created": n.created and n.created.isoformat(),
                  "modified": n.modified and n.modified.isoformat(),
                  "pinned": n.pinned, "deleting": n.deleting,
                  "status": n.status, "problem": n.problem} for n in self.store.notes]
        return {"notes": notes, "warnings": self.store.warnings}

    def _require_store(self):
        if self.store is None:
            raise backups.BackupError("Open a backup first")

    def api_preview(self, request):
        self._require_store()
        for note in self.store.notes:
            if note.key == request["key"]:
                if note.problem:
                    raise backups.BackupError(note.problem)
                return {"html": notes_export.preview(self.store, note)}
        raise backups.BackupError("No such note")

    def api_export(self, request):
        self._require_store()

        def progress(done, total):
            self.progress = [done, total]

        self.progress = [0, 0]
        result = notes_export.export(self.backup, self.store, request["keys"],
                                     request["destination"], request["format"], progress)
        self.last_export = result["folder"]
        return result

    def api_choose(self, request):
        """macOS folder dialog. The prompt is fixed text, not user input."""
        script = 'POSIX path of (choose folder with prompt "Choose a folder")'
        done = subprocess.run(["/usr/bin/osascript", "-e", script],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return {"path": done.stdout.decode("utf-8").strip()}

    def api_reveal(self, request):
        if self.last_export:
            opener = "/usr/bin/open" if sys.platform == "darwin" else "xdg-open"
            subprocess.Popen([opener, self.last_export], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        return {}


def _handler(app):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, content, kind):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(content)

        def _json(self, status, value):
            self._send(status, json.dumps(value).encode("utf-8"), "application/json")

        def _host_ok(self):
            return self.headers.get("Host") == "127.0.0.1:%d" % self.server.server_port

        def do_GET(self):
            if not self._host_ok() or self.path != "/":
                return self._send(404, b"Not found", "text/plain")
            with open(_UI, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")

        def do_POST(self):
            token = self.headers.get("X-Token", "").encode("utf-8", "replace")
            if not self._host_ok() or not hmac.compare_digest(token, app.token.encode()):
                return self._json(403, {"error": "Not authorised"})
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 <= size <= _MAX_REQUEST:
                    raise ValueError
                request = json.loads(self.rfile.read(size) or b"{}")
                if not isinstance(request, dict):
                    raise ValueError
            except ValueError:
                return self._json(400, {"error": "Bad request"})
            if self.path == "/api/progress":
                return self._json(200, {"progress": app.progress})
            if self.path == "/api/quit":
                self._json(200, {})
                threading.Thread(target=self.server.shutdown).start()
                return None
            method = {"/api/" + n: getattr(app, "api_" + n) for n in
                      ("backups", "open", "preview", "export", "choose", "reveal")}.get(self.path)
            if method is None:
                return self._json(404, {"error": "Not found"})
            try:
                with app.lock:
                    result = method(request)
            except backups.BackupError as e:
                return self._json(200, {"error": str(e), "type": type(e).__name__})
            except Exception as e:
                # Exception text can contain note content, so only its type and origin are shown.
                print("Unexpected %s at:" % type(e).__name__, file=sys.stderr)
                traceback.print_tb(e.__traceback__)
                return self._json(200, {"error": "Unexpected error: %s" % type(e).__name__,
                                        "type": "Unexpected"})
            return self._json(200, result)

    return Handler


def main(open_browser=True):
    app = App()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(app))
    server.daemon_threads = True
    url = "http://127.0.0.1:%d/#%s" % (server.server_port, app.token)
    print("Notes Extractor is running. If no browser window opens, go to:\n  %s" % url)
    print("Press Ctrl-C or use Quit in the page to stop.", flush=True)

    def stop(*_):
        raise KeyboardInterrupt

    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), stop)
    if open_browser:
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.close()
