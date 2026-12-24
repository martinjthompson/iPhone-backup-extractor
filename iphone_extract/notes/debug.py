"""Collect what is needed to investigate unreadable notes and attachments.

Writes a zip holding the database records of the affected attachments, their
binary data and any related files in the backup. Text of readable notes is left
out. Encryption, sharing and account fields are listed by size only.
"""

import json
import platform
import re
import zipfile

from .. import version
from ..backup import BackupError
from . import body
from .store import DAMAGED, GROUP, LOCKED, OK

_OBJECTS = "ZICCLOUDSYNCINGOBJECT"
_WITHHELD = re.compile("CRYPT|SERVER|SHAR|PARTICIPANT|USERRECORD|ACCOUNTNAME|PASSWORD|HINT|DEVICE")


class _Dump:
    def __init__(self, backup, store, archive):
        self._backup = backup
        self._store = store
        self._db = store.modern
        self._zip = archive
        self._files = set()
        self._columns = {t: sorted(self._db.columns(t)) for t in sorted(self._db.tables)}

    def _value(self, name, column, value):
        if _WITHHELD.search(column):
            return "withheld (%s)" % type(value).__name__
        if isinstance(value, bytes):
            file = "data/%s-%s.bin" % (name, column)
            self._zip.writestr(file, value)
            return {"bytes": len(value), "starts": value[:16].hex(), "file": file}
        return value

    def rows(self, table, where, args):
        """Matching rows, without their empty columns."""
        found = []
        for row in self._db.rows(table, self._columns[table], where, args):
            name = "%s-%s" % (table, row.get("Z_PK"))
            found.append({c: self._value(name, c, v) for c, v in row.items() if v is not None})
        return found

    def related_rows(self, key, identifier):
        """Rows in any table that point to the attachment or share its identifier."""
        related = {}
        for table, columns in self._columns.items():
            tests, args = [], []
            for column in columns:
                if re.match(r"Z(PARENT)?ATTACHMENT\d*$", column):
                    tests.append("%s = ?" % column)
                    args.append(key)
            if "ZIDENTIFIER" in columns:
                tests.append("(instr(ZIDENTIFIER, ?) > 0 AND ZIDENTIFIER != ?)")
                args += [identifier, identifier]
            if tests:
                found = self.rows(table, " OR ".join(tests), args)
                if found:
                    related[table] = found
        return related

    def files(self, text):
        """Backup files whose path contains `text`, copied into the zip."""
        listed = []
        for entry in self._backup.find_containing(None, text):
            item = {"domain": entry.domain, "path": entry.path}
            try:
                data = self._backup.read(entry)
                item.update(bytes=len(data), starts=data[:16].hex(), file="files/" + entry.file_id)
                if entry.file_id not in self._files:
                    self._files.add(entry.file_id)
                    self._zip.writestr(item["file"], data)
            except BackupError as e:
                item["error"] = str(e)
            listed.append(item)
        return listed

    def attachment(self, identifier, uti):
        resolved = self._store.attachment(identifier, uti)
        rows = self.rows(_OBJECTS, "ZIDENTIFIER = ?", (identifier,))
        result = {"identifier": identifier, "type": uti, "problem": resolved.problem, "record": rows,
                  "files": self.files(identifier) if identifier else []}
        for row in rows:
            result["related"] = self.related_rows(row["Z_PK"], identifier)
            if row.get("ZMEDIA") is not None:
                result["media"] = self.rows(_OBJECTS, "Z_PK = ?", (row["ZMEDIA"],))
                for media in result["media"]:
                    if media.get("ZIDENTIFIER"):
                        result["files"] += self.files(media["ZIDENTIFIER"])
        return result

    def note(self, note):
        """Details of a note with problems, or None."""
        result = {"id": note.key, "folder": note.folder, "status": note.status,
                  "problem": note.problem, "attachments": []}
        if note.status == OK and note.blob is not None:
            for paragraph in body.decode(note.blob):
                for span in paragraph.spans:
                    if span.attachment and self._store.attachment(*span.attachment).problem:
                        result["attachments"].append(self.attachment(*span.attachment))
        elif note.status == DAMAGED:
            result["body"] = self._value("note-" + note.key, "ZDATA", note.blob)
        return result if result["attachments"] or note.status not in (OK, LOCKED) else None

    def summary(self, info):
        folders = {}
        for entry in self._backup.find_containing(GROUP, ""):
            # Account identifiers and file names are left out.
            path = re.sub(r"^Accounts/(?!LocalAccount/)[^/]+/", "Accounts/*/", entry.path)
            folder = "/".join(path.split("/")[:-1][:3])
            folders[folder] = folders.get(folder, 0) + 1
        return {"extractor": version(), "python": platform.python_version(),
                "system": "%s %s" % (platform.system(), platform.release()),
                "ios": info.get("ios"), "encrypted": self._backup.encrypted,
                "notes_files_by_folder": folders, "tables": self._columns}


def write(backup, store, notes, info, target):
    """Write the zip. Returns the details of each affected note."""
    if store.modern is None:
        raise BackupError("No NoteStore.sqlite in this backup")
    try:
        with zipfile.ZipFile(target, "x", zipfile.ZIP_DEFLATED) as archive:
            dump = _Dump(backup, store, archive)
            found = list(filter(None, map(dump.note, notes)))
            report = dict(dump.summary(info), notes=found)
            archive.writestr("report.json", json.dumps(report, indent=2, ensure_ascii=False))
    except FileExistsError:
        raise BackupError("%s already exists" % target)
    except OSError as e:
        raise BackupError("Cannot write %s: %s" % (target, e))
    return found
