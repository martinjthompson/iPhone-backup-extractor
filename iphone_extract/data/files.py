"""Browses the files of a backup by domain and folder, and looks inside them."""

import datetime
import json
import os
import plistlib
import shutil
import sqlite3
import sys

from .. import pdf
from ..backup import BackupError
from ..database import Database
from .table import TEXT, Row, Table

PAGE = 500
_TEXT_LIMIT = 1 << 20
_ROW_LIMIT = 200000

_SIGNATURES = [
    (0, b"SQLite format 3\0", "database", ""), (0, b"\xff\xd8\xff", "image", "image/jpeg"),
    (0, b"\x89PNG\r\n\x1a\n", "image", "image/png"), (0, b"GIF8", "image", "image/gif"),
    (8, b"WEBP", "image", "image/webp"), (0, b"%PDF-", "pdf", "application/pdf"),
    (4, b"ftypheic", "heic", "image/jpeg"), (4, b"ftypheix", "heic", "image/jpeg"),
    (4, b"ftypmif1", "heic", "image/jpeg"), (4, b"ftypM4A", "audio", "audio/mp4"),
    (4, b"ftypqt", "video", "video/quicktime"), (4, b"ftyp", "video", "video/mp4"),
    (0, b"#!AMR", "audio", "audio/amr"), (0, b"caff", "audio", "audio/x-caf"),
    (0, b"ID3", "audio", "audio/mpeg"), (8, b"WAVE", "audio", "audio/wav"),
    (0, b"bplist00", "plist", ""), (0, b"<?xml", "plist", "")]


def describe(entry):
    size, modified = entry.details()
    date = None
    if modified:
        try:
            date = datetime.datetime.fromtimestamp(modified, datetime.timezone.utc).isoformat()
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    return {"id": entry.file_id, "name": entry.path.rpartition("/")[2] or entry.path,
            "domain": entry.domain, "path": entry.path, "size": size, "modified": date}


def _plain(value):
    """A property list value as JSON-able data."""
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, bytes):
        return _blob(value)
    if isinstance(value, plistlib.UID):
        return "<object %d>" % value.data
    return value if isinstance(value, (str, int, float, bool)) else str(value)


def _blob(value):
    return "<%d bytes: %s%s>" % (len(value), value[:16].hex(), "…" if len(value) > 16 else "")


def _hex(data):
    return "\n".join("%06x  %-47s  %s" % (i, data[i:i + 16].hex(" "), "".join(
        chr(b) if 32 <= b < 127 else "." for b in data[i:i + 16])) for i in range(0, len(data), 16))


class Browser:
    def __init__(self, backup):
        self._backup = backup
        self._copy = None       # (file ID, path) of the last file extracted
        self._tables = {}

    def list(self, domain="", path="", search="", offset=0):
        """Folders and files directly in a folder; with `search`, files anywhere below it."""
        if not domain and not search:
            return {"folders": [{"name": d, "count": n} for d, n in self._backup.domains()],
                    "files": [], "total": 0}
        prefix = path + "/" if path else ""
        folders, found = {}, []
        for d in [domain] if domain else [d for d, _ in self._backup.domains()]:
            for file_id, full in self._backup.paths(d, prefix):
                rest = full[len(prefix):]
                if search:
                    if search.casefold() in rest.casefold():
                        found.append(file_id)
                elif "/" in rest:
                    name = rest.partition("/")[0]
                    folders[name] = folders.get(name, 0) + 1
                else:
                    found.append(file_id)
        return {"folders": [{"name": n, "count": folders[n]} for n in sorted(folders, key=str.casefold)],
                "files": [describe(self._backup.by_id(i)) for i in found[offset:offset + PAGE]],
                "total": len(found)}

    def local(self, file_id):
        """Path of a private copy of a file, valid until the next call."""
        if self._copy is None or self._copy[0] != file_id:
            self._forget()
            path = self._backup.temporary_file()
            self._copy = file_id, path
            try:
                self._backup.extract(self._backup.by_id(file_id), path)
            except Exception:
                self._forget()
                raise
        return self._copy[1]

    def _forget(self):
        if self._copy:
            shutil.rmtree(os.path.dirname(self._copy[1]), ignore_errors=True)
            self._copy = None

    def _sniff(self, path):
        with open(path, "rb") as f:
            head = f.read(64)
        for offset, signature, kind, mime in _SIGNATURES:
            if head[offset:offset + len(signature)] == signature:
                return kind, mime
        return "other", ""

    def inspect(self, file_id):
        """What a file is, with its text or tables where it has them."""
        entry = self._backup.by_id(file_id)
        path = self.local(file_id)
        result = describe(entry)
        result["size"] = os.path.getsize(path)
        kind, result["type"] = self._sniff(path)
        if kind == "database":
            try:
                with self._backup.database(entry) as raw:
                    db = Database(raw)
                    result["tables"] = [[t, self._count(raw, t)] for t in sorted(db.tables, key=str.casefold)]
            except sqlite3.Error as e:
                kind = "other"
                result["problem"] = "The database could not be read: %s" % e
        if kind == "heic":
            kind = "image" if sys.platform == "darwin" else "none"
            if kind == "none":
                result["problem"] = "HEIC images are shown on macOS only. Export the file to view it."
        if kind in ("plist", "other"):
            result["text"], result["cut"] = self._text(path, kind)
            kind = "text"
        result["kind"] = kind
        return result

    @staticmethod
    def _count(db, table):
        try:
            return db.execute('SELECT COUNT(*) FROM "%s"' % table.replace('"', '""')).fetchone()[0]
        except sqlite3.Error:
            return None         # for example, a virtual table that needs an iOS module

    @staticmethod
    def _text(path, kind):
        with open(path, "rb") as f:
            data = f.read(_TEXT_LIMIT + 1)
        cut = len(data) > _TEXT_LIMIT
        if not cut:
            try:
                value = plistlib.loads(data) if kind == "plist" else json.loads(data)
                shown = json.dumps(_plain(value), indent=2, ensure_ascii=False)
                return shown[:_TEXT_LIMIT], len(shown) > _TEXT_LIMIT
            except Exception:       # not that format; parsers raise many types
                pass
        data = data[:_TEXT_LIMIT]
        try:
            shown = data.decode("utf-8", "ignore" if cut else "strict")
            if "\0" not in shown:
                return shown, cut
        except UnicodeDecodeError:
            pass
        return _hex(data[:4096]), len(data) > 4096

    def content(self, file_id):
        """(open file, size, media type) for display. HEIC images are converted to JPEG on macOS."""
        path = self.local(file_id)
        kind, mime = self._sniff(path)
        if kind == "heic" and sys.platform == "darwin":
            target = path + ".jpg"
            if os.path.exists(target) or pdf.to_jpeg(path, target):
                path = target
        return open(path, "rb"), os.path.getsize(path), mime or "application/octet-stream"

    def database_table(self, file_id, name):
        """A table of any SQLite database in the backup."""
        key = file_id, name
        if key not in self._tables:
            entry = self._backup.by_id(file_id)
            try:
                with self._backup.database(entry) as raw:
                    self._tables = {key: self._read(raw, name)}     # keeps only the last one
            except sqlite3.Error as e:
                raise BackupError("The table could not be read: %s" % e)
        return self._tables[key]

    @staticmethod
    def _read(db, name):
        if name not in Database(db).tables:
            raise BackupError("No such table")
        cursor = db.execute('SELECT * FROM "%s" LIMIT %d' % (name.replace('"', '""'), _ROW_LIMIT + 1))
        table = Table(name, [(c[0], TEXT) for c in cursor.description])
        for row in cursor:
            table.rows.append(Row(tuple(_blob(v) if isinstance(v, bytes) else v for v in row)))
        if len(table.rows) > _ROW_LIMIT:
            table.rows.pop()
            table.warnings.append("Only the first %d rows are shown and exported. "
                                  "Export the database file for the rest." % _ROW_LIMIT)
        return table
