"""Writes lists as CSV or JSON with their files, and copies files out of a backup."""

import csv
import datetime
import json
import os
import re
import unicodedata

from .. import version
from ..backup import BackupError
from ..notes.export import is_inside, safe_name

FORMATS = ["csv", "json"]


class _Folder:
    """A new export folder. Names that differ only by case are kept apart."""

    def __init__(self, backup, destination, title):
        destination = os.path.abspath(os.path.expanduser(destination))
        if is_inside(destination, backup.path):
            raise BackupError("Choose a destination outside the backup folder")
        self._taken = {}
        self._folders = {}
        self._next = {}         # the next number to try for a name
        self.backup = backup
        self.skipped = []
        self.files = 0
        try:
            os.makedirs(destination, exist_ok=True)
            self.root = os.path.join(destination, datetime.datetime.now().strftime(
                title + " %Y-%m-%d %H.%M.%S"))
            os.mkdir(self.root)
        except OSError as e:
            raise BackupError("Cannot create the export folder: %s" % e)

    def _take(self, folder, name):
        used = self._taken.setdefault(folder, set())
        stem, dot, extension = name.rpartition(".")
        if not stem:
            stem, dot, extension = name, "", ""
        key = folder, unicodedata.normalize("NFC", name).casefold()
        n = self._next.get(key, 1)
        candidate = name if n == 1 else "%s (%d)%s%s" % (stem, n, dot, extension)
        while unicodedata.normalize("NFC", candidate).casefold() in used:
            n += 1
            candidate = "%s (%d)%s%s" % (stem, n, dot, extension)
        self._next[key] = n + 1
        used.add(unicodedata.normalize("NFC", candidate).casefold())
        return os.path.join(folder, candidate)

    def path(self, parts):
        """Path for a new file; its folders are created."""
        folder, key = self.root, ()
        for part in parts[:-1]:
            key += (part,)
            if key not in self._folders:
                self._folders[key] = self._take(folder, part)
                os.mkdir(self._folders[key])
            folder = self._folders[key]
        return self._take(folder, parts[-1])

    def copy(self, entry, parts, date=None):
        """Copy a file out of the backup. Returns its path in the export, or None if it failed."""
        target = None
        try:
            target = self.path(parts)
            self.backup.extract(entry, target)
        except (BackupError, OSError) as e:
            if isinstance(e, OSError) and e.errno == 28:
                raise BackupError("The disk is full. The export in %s is incomplete." % self.root)
            if target and os.path.exists(target):
                os.remove(target)
            self.skipped.append(("%s/%s" % (entry.domain, entry.path), str(e)))
            return None
        self.files += 1
        if date:
            try:
                os.utime(target, (date, date))
            except (OSError, OverflowError, ValueError, TypeError):
                pass
        return os.path.relpath(target, self.root).replace(os.sep, "/")

    def report(self, lines):
        with open(self.path(["Export report.txt"]), "w", encoding="utf-8") as f:
            f.write("Notes Extractor %s\nBackup: %s\n" % (version(), self.backup.path))
            f.writelines(line + "\n" for line in lines)
            if self.skipped:
                f.write("\nFILES NOT EXPORTED (%d)\n" % len(self.skipped))
                f.writelines("- %s: %s\n" % s for s in self.skipped)

    def problems(self):
        if not self.skipped:
            return []
        return [["Files", "%d not exported; listed in Export report.txt" % len(self.skipped)]]


def _json_value(value):
    return value.isoformat() if isinstance(value, datetime.datetime) else value


def _csv_value(value):
    value = "" if value is None else _json_value(value)
    # Stops a spreadsheet running text from a message as a formula. Phone numbers are left alone.
    if isinstance(value, str) and re.match(r"[=@\t\r]|[+-](?![\d\s().-]*$)", value):
        return "'" + value
    return value


def write_list(path, headings, lines, file_format):
    """Write rows of values, where a value can be a list of text, as CSV or JSON."""
    if file_format == "csv":
        # The byte order mark tells Excel that the file is UTF-8.
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(headings)
            writer.writerows([_csv_value("\n".join(v) if isinstance(v, list) else v)
                              for v in line] for line in lines)
    else:
        with open(path, "w", encoding="utf-8") as f:
            json.dump([{h: _json_value(v) for h, v in zip(headings, line)} for line in lines],
                      f, indent=1, ensure_ascii=False)


def tables(backup, chosen, destination, file_format="csv", with_files=True,
           progress=lambda done, total: None):
    """Export [(Table, row indexes or None for all)]. Returns a summary dict."""
    if file_format not in FORMATS:
        raise BackupError("Unknown format: %s" % file_format)
    out = _Folder(backup, destination, "Data export")
    chosen = [(t, range(len(t.rows)) if rows is None else rows) for t, rows in chosen]
    total, done, records, summary, problems = sum(len(r) for _, r in chosen), 0, 0, [], []
    try:
        for table, rows in chosen:
            name = safe_name(table.title)
            headings = [c for c, _ in table.columns]
            has_files = with_files and any(table.rows[i].files for i in rows)
            if has_files:
                headings.append("Exported files")
            lines = []
            for index in rows:
                progress(done, total)
                done += 1
                row = table.rows[index]
                values = list(row.values)
                if has_files:
                    values.append(_copy_files(out, name + " files", row))
                lines.append(values)
            path = out.path(["%s.%s" % (name, file_format)])
            write_list(path, headings, lines, file_format)
            records += len(lines)
            summary.append("%s: %d" % (table.title, len(lines)))
            problems += [[table.title, w] for w in table.warnings]
        progress(total, total)
        out.report(summary + ["Files: %d" % out.files] + ["Warning: %s: %s" % tuple(p) for p in problems])
    except OSError as e:
        raise BackupError("The export in %s is incomplete: %s" % (out.root, e))
    return {"folder": out.root, "exported": records, "files": out.files, "skipped": [],
            "incomplete": problems + out.problems()}


def _copy_files(out, folder, row):
    date = next((v for v in row.values if isinstance(v, datetime.datetime)), None)
    copied = []
    for name, domain, path in row.files:
        entry = out.backup.find(domain, path)
        if entry is None:
            out.skipped.append(("%s/%s" % (domain, path), "not in the backup"))
            continue
        saved = out.copy(entry, [folder, safe_name(name, "file")], date and date.timestamp())
        if saved:
            copied.append(saved)
    return copied


def files(backup, entries, destination, progress=lambda done, total: None):
    """Copy files, keeping their domains, folders, names and modification times."""
    out = _Folder(backup, destination, "Files export")
    try:
        for index, entry in enumerate(entries):
            progress(index, len(entries))
            parts = [entry.domain] + entry.path.split("/")
            if any(p in ("", ".", "..") or "\0" in p for p in parts) or "/" in entry.domain:
                out.skipped.append(("%s/%s" % (entry.domain, entry.path), "unsafe path"))
                continue
            out.copy(entry, parts, entry.details()[1])
        progress(len(entries), len(entries))
        out.report(["Files: %d" % out.files])
    except OSError as e:
        raise BackupError("The export in %s is incomplete: %s" % (out.root, e))
    return {"folder": out.root, "exported": out.files, "files": out.files, "skipped": [],
            "incomplete": out.problems()}
