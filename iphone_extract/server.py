"""Local web interface. Listens on 127.0.0.1 only.

Every API call needs a random per-run token, so other web pages cannot use it.
Passwords arrive in a request body, are used once, and are not logged or stored.
"""

import datetime
import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import backup as backups
from .data import export as data_export
from .data.files import Browser
from .data.kinds import Library
from .data.recover import DEFAULT, KINDS, Options, Recovery, can_convert
from .notes import export as notes_export
from .notes.store import NotesStore

_UI = os.path.join(os.path.dirname(__file__), "ui.html")
_MAX_REQUEST = 16 << 20
_PAGE = 500                 # rows sent at a time
_CELL = 300                 # characters of a value shown in a list


class App:
    def __init__(self):
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.backup = None
        self.store = None
        self.library = None
        self.browser = None
        self.progress = [0, 0]
        self.checking = [0, ""]     # fraction and kind, while a recovery is planned
        self.last_export = None

    def close(self):
        if self.store is not None:
            self.store.close()
        if self.backup is not None:
            self.backup.close()
        self.store = self.backup = self.library = self.browser = None

    # Each api_* method takes the decoded request and returns a JSON-able value.

    def api_backups(self, request):
        """Backups and folders in a folder. Goes into a BACKUP folder unless `exact`."""
        path = os.path.abspath(os.path.expanduser(request.get("path") or backups.default_root()))
        if not request.get("exact"):
            path = backups.enter(path)
        found = backups.find_backups(path)
        shown = {b["path"] for b in found}
        return {"root": path, "backups": found, "parent": os.path.dirname(path),
                "folders": [f for f in ([os.path.join(path, n) for n in backups.folders(path)]
                                        if path not in shown else []) if f not in shown],
                "mac": sys.platform == "darwin",
                "destination": os.path.expanduser("~/iPhone Notes"),
                "recover_to": os.path.expanduser(DEFAULT)}

    def api_open(self, request):
        self.close()
        self.backup = backups.Backup(request["path"], request.pop("password", None))
        self.store = NotesStore(self.backup)
        self.library = Library(self.backup)
        self.browser = Browser(self.backup)
        notes = [{"key": n.key, "title": n.title or "Untitled",
                  "folder": " / ".join(p for p in [n.account] + n.folder if p),
                  "created": n.created and n.created.isoformat(),
                  "modified": n.modified and n.modified.isoformat(),
                  "pinned": n.pinned, "deleting": n.deleting,
                  "status": n.status, "problem": n.problem} for n in self.store.notes]
        return {"notes": notes, "warnings": self.store.warnings, "kinds": self.library.kinds(),
                "encrypted": self.backup.encrypted, "name": backups.describe(self.backup.path)["name"],
                "recoverable": KINDS, "can_convert": can_convert()}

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

    def api_count(self, request):
        self._require_store()
        table = self.library.table(request["kind"])
        return {"count": len(table.rows), "warnings": table.warnings}

    def _recovery(self, request):
        self._require_store()
        return Recovery(self.backup, self.store, self.library, request["destination"],
                        Options(**request["options"]))

    def api_plan(self, request):
        def progress(fraction, title):
            # Several databases can be read for one kind; the bar does not go back.
            self.checking = [max(fraction, self.checking[0]), title]

        try:
            return self._recovery(request).plan(KINDS, progress)
        finally:
            self.checking = [0, ""]

    def api_recover(self, request):
        def progress(done, total):
            self.progress = [done, total]

        self.progress = [0, 0]
        result = self._recovery(request).run(request["kinds"], progress)
        self.last_export = result["folder"]
        return result

    def _table(self, request):
        """A kind of data, or a table of a database in the backup."""
        self._require_store()
        if request.get("file"):
            return self.browser.database_table(request["file"], request["table"])
        return self.library.table(request["kind"])

    def api_table(self, request):
        table = self._table(request)
        found = table.select(request.get("search", ""), request.get("sort"), request.get("down", False))
        start = request.get("offset", 0)

        def cell(value):
            value = _value(value)
            return value[:_CELL] + "…" if isinstance(value, str) and len(value) > _CELL else value
        return {"title": table.title, "columns": table.columns, "warnings": table.warnings,
                "total": len(table.rows), "found": len(found),
                "rows": [[i] + [cell(v) for v in table.rows[i].values] for i in found[start:start + _PAGE]]}

    def api_row(self, request):
        row = self._table(request).rows[request["row"]]
        files = []
        for name, domain, path in row.files:
            entry = self.backup.find(domain, path)
            files.append({"name": name, "domain": domain, "path": path, "id": entry and entry.file_id})
        return {"values": [_value(v) for v in row.values], "files": files}

    def api_files(self, request):
        self._require_store()
        return self.browser.list(request.get("domain", ""), request.get("path", ""),
                                 request.get("search", ""), request.get("offset", 0))

    def api_inspect(self, request):
        self._require_store()
        return self.browser.inspect(request["id"])

    def content(self, request):
        """(open file, size, media type) of a file in the backup."""
        self._require_store()
        return self.browser.content(request["id"])

    def api_dump(self, request):
        """Export a list as filtered, every list, one file, or a folder of files."""
        self._require_store()

        def progress(done, total):
            self.progress = [done, total]

        self.progress = [0, 0]
        what, destination = request["what"], request["destination"]
        if what == "files":
            if request.get("id"):
                entries = [self.backup.by_id(request["id"])]
            else:
                entries = self.backup.files(request.get("domain", ""), request.get("path", ""))
            result = data_export.files(self.backup, entries, destination, progress)
        else:
            if what == "all":
                present = [k["key"] for k in self.library.kinds() if k["present"]]
                chosen = [(self.library.table(key), None) for key in present]
            else:
                table = self._table(request)
                chosen = [(table, table.select(request.get("search", ""), request.get("sort"),
                                               request.get("down", False)))]
            result = data_export.tables(self.backup, chosen, destination, request["format"],
                                        request.get("with_files", True), progress)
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


def _value(value):
    return value.isoformat() if isinstance(value, datetime.datetime) else value


def _handler(app):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, content, kind):
            self._headers(status, len(content), kind)
            self.wfile.write(content)

        def _headers(self, status, size, kind):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()

        def _content(self, request):
            with app.lock:
                source, size, kind = app.content(request)
            with source:
                self._headers(200, size, kind)
                shutil.copyfileobj(source, self.wfile, 1 << 20)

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
                return self._json(200, {"progress": app.progress, "checking": app.checking})
            if self.path == "/api/quit":
                self._json(200, {})
                threading.Thread(target=self.server.shutdown).start()
                return None
            method = {"/api/" + n: getattr(app, "api_" + n) for n in
                      ("backups", "open", "preview", "export", "choose", "reveal",
                       "table", "row", "files", "inspect", "dump", "count", "plan", "recover")}.get(self.path)
            if method is None and self.path != "/api/content":
                return self._json(404, {"error": "Not found"})
            try:
                if method is None:
                    return self._content(request)
                with app.lock:
                    result = method(request)
            except backups.BackupError as e:
                return self._json(200, {"error": str(e), "type": type(e).__name__})
            except ConnectionError:
                return None         # the page stopped waiting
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

    if open_browser:
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.close()
