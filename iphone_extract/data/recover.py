"""Recovers photos, videos, notes, voice memos and messages to one folder, and keeps it up to date.

A file is skipped when its size and modification time in the backup's index are
as they were when it was recovered, and the recovered file still has the size
and time it was given. No file is read from the backup to decide this. The
record is a hidden file in the folder; without it, files with the expected name,
size and time are taken as already recovered.

A changed note or list replaces the recovered one. Changed photos, videos and
recordings go beside it, because a phone can reuse a file name after a reset. A
recovered file that has since been altered is never overwritten. Nothing is
deleted when it goes from the backup.

Photos, videos, recordings and attachments of messages with the same content are
stored once: the record and the lists of messages refer to the one that is kept.
Attachments of notes stay with their notes.
"""

import datetime
import filecmp
import hashlib
import itertools
import json
import os
import re
import shutil
import sys
import time
import unicodedata
from collections import Counter

from .. import pdf, version
from ..backup import BackupError
from ..notes import body
from ..notes import export as notes_export
from ..notes.store import OK
from . import chat
from . import export as data_export
from .kinds import BY_KEY
from .progress import Progress

KINDS = {"photos": "Photos", "videos": "Videos", "notes": "Notes", "voice-memos": "Voice memos",
         "messages": "Messages", "whatsapp": "WhatsApp", "contacts": "Contacts"}
LISTS = ("messages", "whatsapp", "contacts")
LIST_FORMATS = ("html", "csv", "json")
LAYOUTS = ("together", "type", "month")
VERSIONS = ("both", "original", "edited")
NOTE_FORMATS = tuple(notes_export.PAGES)
DEFAULT = "~/iPhone Recovered"

_RECORD = ".iphone-recovered.json"
_STAGING = ".iphone-recovering"
_CAMERA = "CameraRollDomain"
_HEIC = (".heic", ".heif")
_PHOTO_TYPES = _HEIC + (".jpg", ".jpeg", ".png", ".gif", ".tif", ".tiff", ".webp", ".dng", ".bmp")
_VIDEO_TYPES = (".mov", ".mp4", ".m4v", ".3gp", ".avi")
_SAVE_EVERY = 5             # seconds

# Expected seconds, measured on Linux with synthetic backups. Only their proportions matter.
_COPY = 3e-9                # per byte copied out of the backup
_READ = 8e-9                # per byte of a database, until its number of rows is known
_READ_ROW = 1e-5
_HASH = 2e-9                # per byte of the files that have the same size as another
_COMPARE = 5e-5             # per file or note
_RECOVER = {"file": 2e-4, "note": 5e-3, "pdf": 0.3, "jpeg": 0.5}


def _day(text):
    try:
        return datetime.datetime.strptime(text, "%Y-%m-%d") if text else None
    except ValueError:
        raise BackupError("Not a date in the form YYYY-MM-DD: %s" % text)


class Options:
    def __init__(self, layout="together", since="", until="", versions="both", live=True, jpeg=False,
                 note_format="html", list_format="html"):
        for value, allowed in ((layout, LAYOUTS), (versions, VERSIONS), (note_format, NOTE_FORMATS),
                               (list_format, LIST_FORMATS)):
            if value not in allowed:
                raise BackupError("Unknown option: %s" % value)
        if jpeg and not can_convert():
            raise BackupError("Converting HEIC to JPEG needs macOS")
        self.layout, self.versions, self.live, self.jpeg = layout, versions, live, jpeg
        self.note_format, self.list_format = note_format, list_format
        # Whole days in local time.
        start, end = _day(since), _day(until)
        if start and end and end < start:
            raise BackupError("The end date is before the start date")
        self._start = start.timestamp() if start else None
        self._end = (end + datetime.timedelta(days=1)).timestamp() if end else None
        self.period = " ".join(filter(None, [since and "from " + since, until and "to " + until]))

    def includes(self, date):
        """Whether Unix seconds are in the period. Items without a date are left out of a period."""
        if not self.period:
            return True
        return date is not None and (self._start is None or date >= self._start) and (
            self._end is None or date < self._end)


def can_convert():
    return sys.platform == "darwin"


class Part:
    """One file of an item: the item's name plus a suffix such as '.HEIC' or ' edited.JPG'."""

    def __init__(self, suffix, state, size=0, entry=None, jpeg=False):
        self.suffix = suffix
        self.state = state          # changes when the content changes
        self.size = size
        self.entry = entry
        self.jpeg = jpeg            # a JPEG copy of the entry


class Item:
    def __init__(self, kind, key, stem, date=None, parts=(), note=None, table=None):
        self.kind = kind
        self.key = key              # identifies it in later backups of the same phone
        self.stem = stem            # path in the folder, without a suffix
        self.date = date            # Unix seconds, given to the recovered files
        self.parts = list(parts)
        self.note = note
        self.table = table
        self.others = []            # a list's parts in the other formats

    def taken_suffixes(self):
        """Every suffix that must be free for a new item's name to be used."""
        return [p.suffix for p in self.parts] + ([" files"] if self.note else [])


class _Record:
    def __init__(self, folder, device):
        self._path = os.path.join(folder, _RECORD)
        self._device = device
        self._items = {}
        self.spare = []             # [path, path of the file kept]: copies to delete once no list links to them
        try:
            with open(self._path, encoding="utf-8") as f:
                saved = json.load(f)
                self.spare = [[str(p), str(kept)] for p, kept in saved.get("spare", ())
                              if self._inside(p) and self._inside(kept)]
                for key, item in saved["items"].items():
                    parts = {}
                    for suffix, part in item["parts"].items():
                        files = [(str(p), int(s), float(t)) for p, s, t in part["files"]]
                        if files and all(self._inside(p) for p, _, _ in files):
                            parts[suffix] = {"state": part["state"], "files": files,
                                             "problems": [str(p) for p in part["problems"]],
                                             "shared": bool(part.get("shared")),
                                             "sha256": part.get("sha256")}
                    if parts and self._inside(item["stem"]):
                        self._items[key] = {"stem": item["stem"], "parts": parts}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        self._owners = {}
        for key, part in sorted(self.parts(), key=lambda p: not p[1]["shared"]):
            self._owners.update({_fold(path): key for path, _, _ in part["files"]})

    @staticmethod
    def _inside(path):
        return not os.path.isabs(path) and ".." not in path.split("/") and path not in ("", ".")

    def _key(self, item):
        return "%s %s" % (self._device, item.key)

    def stem(self, item):
        found = self._items.get(self._key(item))
        return found and found["stem"]

    def part(self, item, part):
        return self._items.get(self._key(item), {"parts": {}})["parts"].get(part.suffix)

    def owner(self, path):
        """(device, key) of the item that a file was recovered for, or None."""
        key = self._owners.get(_fold(path))
        return key and tuple(key.split(" ", 1))

    def may_adopt(self, path, item=None):
        """Whether a file is not already some item's; it can be the same item's of another phone."""
        owner = self.owner(path)
        return owner is None or owner[0] != self._device and item in (None, owner[1])

    def parts(self):
        """[(key, part)] of every phone, in the order they were recovered."""
        return [(key, part) for key, item in self._items.items() for part in item["parts"].values()]

    def lists(self, kind):
        """[(list's key as in Item, suffix, part)] of the lists made of a kind for this phone."""
        start = "%s list/%s/" % (self._device, kind)
        return [(key.split(" ", 1)[1], suffix, part) for key, item in self._items.items()
                if key.startswith(start) for suffix, part in item["parts"].items()]

    def put(self, item, part, stem, files, problems=(), shared=False):
        """`shared` files are kept for another item with the same content."""
        key = self._key(item)
        found = self._items.setdefault(key, {"stem": stem, "parts": {}})
        found["parts"][part.suffix] = {"state": part.state, "files": files, "problems": list(problems),
                                       "shared": shared, "sha256": None}
        for path, _, _ in files:
            if shared:
                self._owners.setdefault(_fold(path), key)
            else:
                self._owners[_fold(path)] = key

    def save(self):
        with open(self._path + ".new", "w", encoding="utf-8") as f:
            json.dump({"version": 1, "items": self._items, "spare": self.spare}, f, ensure_ascii=False)
        os.replace(self._path + ".new", self._path)


class Recovery:
    def __init__(self, backup, store, library, destination="", options=None):
        self.root = os.path.abspath(os.path.expanduser(destination or DEFAULT))
        if notes_export.is_inside(self.root, backup.path):
            raise BackupError("Choose a destination outside the backup folder")
        self._backup, self._store, self._library = backup, store, library
        self._options = options or Options()
        self._record = _Record(self.root, backup.device_id())
        self._found = {}
        self._loose = None      # files in the folder that no item is recorded for
        self._next = {}         # the next number to try for a name
        self._progress = Progress()

    # What there is to recover

    def items(self, kind):
        """([Item], [(name, reason it cannot be recovered)])"""
        if kind not in self._found:
            if kind in ("photos", "videos"):
                self._found.update(self._camera())
            elif kind == "notes":
                self._found[kind] = self._notes()
            elif kind == "voice-memos":
                self._found[kind] = self._voice_memos()
            elif kind in LISTS:
                self._found[kind] = self._list(kind)
            else:
                raise BackupError("Cannot recover this kind of data: %s" % kind)
        return self._found[kind]

    def _place(self, kind, name, date, folder=""):
        """Path of an item without its suffix, in the chosen layout."""
        parts = []
        if self._options.layout == "type":
            parts.append(KINDS[kind])
        elif self._options.layout == "month" and not folder and kind not in LISTS:
            parts.append(_month(date))
        return "/".join(parts + [folder] * bool(folder) + [name])

    def _parts(self, entry, suffix):
        """The part for a file, and one for its JPEG copy if wanted."""
        size, modified = entry.details()
        parts = [Part(suffix, [size, modified], size or 0, entry)]
        if self._options.jpeg and entry.path.lower().endswith(_HEIC):
            parts.append(Part(suffix + ".jpg", [size, modified, "jpeg"], size or 0, entry, jpeg=True))
        return parts

    def _single(self, kind, entry, name, date, folder=""):
        """An item with one file. Without a date of its own, it has the file's."""
        stem, extension = os.path.splitext(name)
        if date is None:
            date = entry.details()[1]
        return Item(kind, "%s/%s" % (entry.domain, entry.path),
                    self._place(kind, notes_export.safe_name(stem, "file"), date, folder), date,
                    self._parts(entry, notes_export.safe_name(extension, "") and extension))

    def _camera(self):
        """Library items with their edited versions and Live Photo videos, then any other camera files."""
        entries = {e.path: e for folder in ("Media/DCIM", "Media/PhotoData")
                   for e in self._backup.files(_CAMERA, folder)}
        found = {"photos": ([], []), "videos": ([], [])}
        used = set()
        table = self._library.table("photos")
        for index, row in enumerate(table.rows):
            self._compared(index, len(table.rows), 0, 0.8)
            date = row.values[0].timestamp() if row.values[0] else None
            kind = "videos" if row.values[1] == "Video" else "photos"
            main = row.files[0][2]
            paths = [p for _, _, p in row.files if p in entries and p not in used
                     and p.lower().endswith(_PHOTO_TYPES + _VIDEO_TYPES)]
            used.update(paths)
            if not self._options.includes(date):
                continue
            if main not in entries:
                found[kind][1].append((row.values[3], "not in the backup; it may be only in iCloud"))
            paths = self._chosen(kind, paths)
            if not paths:
                continue
            stem = os.path.splitext(main.rpartition("/")[2])[0]
            parts = []
            for path in paths:
                extension = os.path.splitext(path)[1]
                parts += self._parts(entries[path], (" edited" if _edited(path) else "") + extension)
            # Two files of one item can differ only in the case of their extension.
            unique = {p.suffix.casefold(): p for p in reversed(parts)}
            found[kind][0].append(Item(
                kind, "%s/%s" % (_CAMERA, main), self._place(kind, notes_export.safe_name(stem), date),
                date, [p for p in parts if unique[p.suffix.casefold()] is p]))
        for path in sorted(entries):
            if (path not in used and path.startswith("Media/DCIM/")
                    and path.lower().endswith(_PHOTO_TYPES + _VIDEO_TYPES)):
                kind = "videos" if path.lower().endswith(_VIDEO_TYPES) else "photos"
                item = self._single(kind, entries[path], path.rpartition("/")[2], None)
                if self._options.includes(item.date):
                    found[kind][0].append(item)
        return found

    def _chosen(self, kind, paths):
        """The versions wanted. An item without an edited version keeps its original."""
        if kind == "photos" and not self._options.live:
            paths = [p for p in paths if not p.lower().endswith(_VIDEO_TYPES)]
        edited = [p for p in paths if _edited(p)]
        if self._options.versions == "original":
            return [p for p in paths if p not in edited] or paths
        if self._options.versions == "edited":
            return edited or paths
        return paths

    def _voice_memos(self):
        items, missing, used = [], [], set()
        for row in self._library.table("voice-memos").rows:
            date = row.values[0].timestamp() if row.values[0] else None
            for name, domain, path in row.files:
                entry = self._backup.find(domain, path)
                title = row.values[1] or name
                if entry is not None:
                    used.add(entry.file_id)
                if not self._options.includes(date):
                    continue
                if entry is None:
                    missing.append((title, "not in the backup"))
                    continue
                extension = os.path.splitext(name)[1]
                stem = title[:-len(extension)] if extension and title.endswith(extension) else title
                items.append(self._single("voice-memos", entry, stem + extension, date))
        for extension in (".m4a", ".qta"):
            for entry in self._backup.find_containing(None, extension):
                folder, _, name = entry.path.rpartition("/")
                if (entry.file_id not in used and name.endswith(extension)
                        and folder in ("Recordings", "Media/Recordings")):
                    item = self._single("voice-memos", entry, name, None)
                    if self._options.includes(item.date):
                        items.append(item)
        return items, missing

    def _notes(self):
        items, unreadable = [], []
        suffix = notes_export.PAGES[self._options.note_format].extension
        for note in self._store.notes:
            date = note.modified.timestamp() if note.modified else None
            if not self._options.includes(date):
                continue
            if note.status != OK:
                unreadable.append((note.title or "Untitled", note.problem))
                continue
            # Each format is an item of its own, because each has its own folder of attachments.
            # Its creation date tells it from another note that has the same key after a reset.
            created = int(note.created.timestamp()) if note.created else ""
            items.append(Item("notes", "note/%s/%s/%s" % (note.key, created, self._options.note_format),
                              self._place("notes", notes_export.safe_name(note.title), date), date,
                              [Part(suffix, [date])], note=note))
        return items, unreadable

    def _rows(self, kind):
        """[(row, its date in Unix seconds)] in the period. Contacts are not dated."""
        rows = []
        for row in self._library.table(kind).rows:
            date = row.values[0].timestamp() if kind != "contacts" and row.values[0] else None
            if kind == "contacts" or self._options.includes(date):
                rows.append((row, date))
        return rows

    def _compared(self, done, total, start, share):
        if done % 100 == 0:
            self._progress.step(start + share * done / total, done, total)

    def _list(self, kind):
        """The attachments of a list, then the list itself, which refers to them."""
        sources = BY_KEY[kind].find(self._backup)
        if not sources:
            return [], []
        table, rows = self._library.table(kind), self._rows(kind)
        items, missing, used = [], [("The list", w) for w in table.warnings], set()
        for index, (row, date) in enumerate(rows):
            self._compared(index, len(rows), 0, 0.8)
            for name, domain, path in row.files:
                if (domain, path) in used:
                    continue
                used.add((domain, path))
                entry = self._backup.find(domain, path)
                if entry is None:
                    missing.append((name, "not in the backup"))
                else:
                    items.append(self._single(kind, entry, name, date, table.title + " files"))
        if rows:
            state = []
            for source in sources + BY_KEY["contacts"].find(self._backup):    # names come from contacts
                for entry in (source, self._backup.find(source.domain, source.path + "-wal")):
                    state.append(list(entry.details()) if entry else None)
            file_format = self._options.list_format
            if file_format == "html" and kind == "contacts":
                file_format = "csv"         # the page is for conversations
            period = self._options.period if kind != "contacts" else ""
            parts = {f: Part("." + f, state + [chat.VERSION, self._options.jpeg] if f == "html" else state)
                     for f in LIST_FORMATS}
            item = Item(kind, "list/%s/%s" % (kind, period),
                        self._place(kind, " ".join(filter(None, [table.title, period])), None),
                        None, [parts.pop(file_format)], table=table)
            item.others = list(parts.values())
            items.append(item)
        return items, missing

    # What has been recovered already

    def _intact(self, files):
        """Whether recovered files still have the size and time they were given."""
        for path, size, modified in files:
            found = self._stat(path)
            if found is None or found.st_size != size or not _same_time(found.st_mtime, modified):
                return False
        return True

    def _stat(self, path):
        try:
            return os.stat(os.path.join(self.root, path))
        except OSError:
            return None

    def _done(self, item, part):
        known = self._record.part(item, part)
        return known is not None and known["state"] == part.state and self._intact(known["files"])

    def _adopt(self, item):
        """Record files of an unrecorded item that are already in the folder."""
        if self._record.stem(item) or item.date is None:
            return
        if self._loose is None:
            self._loose = self._find_loose()
        first = item.parts[0].suffix
        candidates = self._loose.get(_fold(_unnumbered(item.stem + first)), ())
        for path in candidates:
            stem = path[:len(path) - len(first)]
            if not re.fullmatch(re.escape(_fold(item.stem)) + r"( \(\d+\))?", _fold(stem)):
                continue
            matched = [p for p in item.parts if self._matches(item, p, stem + p.suffix)]
            if item.parts[0] in matched:
                for part in matched:
                    found = self._stat(stem + part.suffix)
                    self._record.put(item, part, stem, [(stem + part.suffix, found.st_size, found.st_mtime)])
                candidates.remove(path)
                return

    def _find_loose(self):
        """{name without its number: [path]}"""
        loose = {}
        for folder, folders, names in os.walk(self.root):
            folders[:] = [f for f in folders if f != _STAGING]
            for name in sorted(names):
                path = os.path.relpath(os.path.join(folder, name), self.root).replace(os.sep, "/")
                if self._record.may_adopt(path):
                    loose.setdefault(_fold(_unnumbered(path)), []).append(path)
        return loose

    def _matches(self, item, part, path):
        found = self._stat(path)
        return (found is not None and _same_time(found.st_mtime, item.date)
                and (item.note is not None or part.jpeg or found.st_size == part.size)
                and self._record.may_adopt(path, item.key))

    def _pending(self, kind):
        """[(item, parts still to recover)]"""
        pending = []
        items = self.items(kind)[0]
        for index, item in enumerate(items):
            self._compared(index, len(items), 0.8, 0.2)
            self._adopt(item)
            parts = [p for p in item.parts if not self._done(item, p)]
            if item.table and pending:
                parts = item.parts          # it refers to the attachments, which come before it
            if parts:
                pending.append((item, parts))
        return pending

    def plan(self, kinds, progress=None):
        """What a run would do, from the backup's index, its databases and the folder."""
        self._progress = progress or Progress()
        self._progress.expect(self._plan_costs(kinds))
        result = {}
        for kind in kinds:
            self._read(kind)
            self._progress.begin((kind, "compare"), KINDS[kind], "comparing")
            result[kind] = self._plan(kind)
        return {"kinds": result, "free": self._free()}

    @staticmethod
    def _source(kind):
        """The list that a kind is read from; notes are read when the backup is opened."""
        return {"videos": "photos", "notes": None}.get(kind, kind)

    def _plan_costs(self, kinds):
        costs, read = {}, set()
        for kind in kinds:
            source = self._source(kind)
            if source and source not in read and not self._library.is_read(source):
                read.add(source)
                size = 0
                for found in BY_KEY[source].find(self._backup):
                    for entry in (found, self._backup.find(found.domain, found.path + "-wal")):
                        size += (entry.details()[0] or 0) if entry else 0
                costs[kind, "copy"], costs[kind, "read"] = size * _COPY, size * _READ
            # Photos and videos are compared together.
            files = {"photos": (_CAMERA, "Media/DCIM/"),
                     "messages": ("MediaDomain", "Library/SMS/Attachments/")}.get(kind)
            count = len(self._backup.paths(*files)) if files else 0
            costs[kind, "compare"] = _COMPARE * (len(self._store.notes) if kind == "notes" else count + 10)
        return costs

    def _read(self, kind):
        """Read the list a kind comes from, showing how much is copied and then read."""
        source = self._source(kind)
        if source is None or self._library.is_read(source):
            return
        progress = self._progress
        reading = []

        def copied(done, total):
            if not reading:
                progress.step(done / max(total, 1), done // 10**6, total // 10**6, "MB")

        def rows(done, total):
            if not reading:
                reading.append(True)
                progress.revise((kind, "read"), total * _READ_ROW)
                progress.begin((kind, "read"), KINDS[kind], "reading")
            progress.step(done / max(total, 1), done, total)

        progress.begin((kind, "copy"), KINDS[kind], "copying the database,")
        self._backup.on_read, self._library.on_rows = copied, rows
        try:
            self._library.table(source)
        finally:
            del self._backup.on_read
            self._library.on_rows = None
        if not reading:
            progress.begin((kind, "read"), KINDS[kind], "reading")

    def _plan(self, kind):
        items, missing = self.items(kind)
        pending = self._pending(kind)
        listed = kind in LISTS and any(i.table for i in items)
        return {"total": len(items), "new": len(pending), "done": len(items) - len(pending),
                "bytes": sum(p.size for _, parts in pending for p in parts),
                "unavailable": len(missing), "entries": len(self._rows(kind)) if listed else None}

    def _free(self):
        folder = self.root
        while not os.path.isdir(folder) and os.path.dirname(folder) != folder:
            folder = os.path.dirname(folder)
        return shutil.disk_usage(folder).free

    # Recovering

    def run(self, kinds, progress=None):
        kinds = [k for k in KINDS if k in kinds]
        if not kinds:
            raise BackupError("Choose something to recover")
        browser = pdf.find_browser() if self._options.note_format == "pdf" and "notes" in kinds else None
        if self._options.note_format == "pdf" and "notes" in kinds and browser is None:
            raise BackupError("PDF needs Chrome, Chromium, Edge or Brave to be installed")
        todo, unavailable, counts = [], [], {}
        for kind in kinds:
            items, missing = self.items(kind)
            unavailable += [("%s: %s" % (KINDS[kind], name), reason) for name, reason in missing]
            pending = self._pending(kind)
            counts[kind] = {"recovered": 0, "unchanged": len(items) - len(pending)}
            todo += pending
        needed, free = sum(p.size for _, parts in todo for p in parts), self._free()
        if needed > free:
            raise BackupError("Not enough disk space: up to %.1f GB needed, %.1f GB free"
                              % (needed / 1e9, free / 1e9))
        failed, printer = [], None
        progress = progress or Progress()
        files = [(item, parts) for item, parts in todo if not item.table]
        lists = [(item, parts) for item, parts in todo if item.table]
        expected = {kind: sum(self._cost(*t) for t in files if t[0].kind == kind) for kind in kinds}
        expected["copies"] = self._copies_cost(files)
        expected.update({(kind, "list"): sum(self._cost(i, i.parts) for i in self.items(kind)[0] if i.table)
                         for kind in kinds if kind in LISTS})
        progress.expect(expected)
        self._saved, self._pause = time.monotonic(), _SAVE_EVERY
        self._staging = os.path.join(self.root, _STAGING)
        try:
            os.makedirs(self.root, exist_ok=True)
            self._clear_staging()
            if browser and any(item.note for item, _ in files):
                printer = pdf.Printer(browser)
            for kind in kinds:
                wanted = [t for t in files if t[0].kind == kind]
                if wanted:
                    progress.begin(kind, KINDS[kind], "recovering")
                    failed += self._recover_all(wanted, progress, counts[kind], printer)
            self._share(kinds, progress)
            lists = self._lists_to_write(kinds, lists, counts)
            for kind in kinds:
                if kind not in lists:
                    progress.revise((kind, "list"), 0)
            for kind, wanted in lists.items():
                progress.begin((kind, "list"), KINDS[kind], "writing the list")
                failed += self._recover_all(wanted, progress, counts[kind], printer)
            self._remove_spare()
        except OSError as e:
            raise BackupError("Recovery stopped: %s. Run it again to continue from here." % e)
        finally:
            vars(self._backup).pop("on_read", None)
            if printer:
                printer.close()
            shutil.rmtree(self._staging, ignore_errors=True)
            try:
                self._record.save()
            except OSError:
                pass                # the files themselves are recognised next time
        recorded = [(KINDS[kind], item.stem, part, self._record.part(item, part))
                    for kind in kinds for item in self.items(kind)[0] for part in item.parts]
        problems = [("%s: %s" % (title, stem), problem) for title, stem, _, known in recorded if known
                    for problem in known["problems"]]
        shared = [("%s: %s" % (title, stem + part.suffix), known["files"][0])
                  for title, stem, part, known in recorded if known and known["shared"]]
        self._report(counts, failed, unavailable, problems, [(name, f[0]) for name, f in shared])
        return {"folder": self.root, "counts": counts, "failed": [list(f) for f in failed],
                "shared": len(shared), "shared_bytes": sum(f[1] for _, f in shared),
                "unavailable": [list(u) for u in unavailable], "problems": [list(p) for p in problems]}

    def _recover_all(self, todo, progress, counts, printer):
        """Recover [(item, parts)] as one section of the progress. Returns [(name, problem)]."""
        failed, spent = [], 0
        costs = [self._cost(item, parts) for item, parts in todo]
        expected = sum(costs) or 1
        for number, ((item, parts), cost) in enumerate(zip(todo, costs), 1):
            progress.step(spent / expected, number, len(todo))

            def copied(done, size, spent=spent, cost=cost / len(parts)):
                # Shows movement within a long video.
                progress.step((spent + cost * done / max(size, 1)) / expected)
            self._backup.on_read = copied
            spent += cost
            failures = self._recover(item, parts, printer)
            failed += [("%s: %s" % (KINDS[item.kind], item.stem + suffix), problem)
                       for suffix, problem in failures]
            counts["recovered"] += not failures
            self._save_sometimes()
        return failed

    def _save_sometimes(self):
        if time.monotonic() - self._saved > self._pause:
            before = time.monotonic()
            self._record.save()
            self._saved = time.monotonic()
            # A long record takes a while to write; spend at most a twentieth of the time on it.
            self._pause = max(_SAVE_EVERY, 20 * (self._saved - before))

    # Storing files with the same content once

    def _copies_cost(self, files):
        """Expected seconds to compare files of the same size, before the new ones are recovered."""
        sizes = {part["files"][0][0]: (part["files"][0][1], part["sha256"])
                 for key, part in self._record.parts() if _shareable(key)}
        sizes = list(sizes.values()) + [(p.size, None) for item, parts in files if not item.note for p in parts]
        count = Counter(size for size, _ in sizes)
        return sum(size for size, known in sizes if count[size] > 1 and not known) * _HASH

    def _share(self, kinds, progress):
        """Refer items with the same content to one file, and mark the lists that link to them.

        The other files are deleted after the lists are written, so that no list
        has broken links if this is interrupted.
        """
        sizes = {}                  # {size: {path: [(key, part)]}}
        for key, part in self._record.parts():
            path, size, _ = part["files"][0]
            if size and _shareable(key):
                sizes.setdefault(size, {}).setdefault(path, []).append((key, part))
        groups = [paths for paths in sizes.values() if len(paths) > 1]
        unread = sum(users[0][1]["files"][0][1] for paths in groups for users in paths.values()
                     if not users[0][1]["sha256"])
        progress.revise("copies", unread * _HASH)
        progress.begin("copies", "Identical files", "comparing")
        kept, read = {}, 0          # {id of a part: the part whose file is kept}
        for paths in groups:
            same = {}
            for path, users in paths.items():
                part = users[0][1]
                if not self._intact(part["files"]):
                    continue
                if not part["sha256"]:
                    digest = self._digest(path)
                    for _, user in users:
                        user["sha256"] = digest
                    read += part["files"][0][1]
                    progress.step(read / unread, read // 10**6, unread // 10**6, "MB")
                    self._save_sometimes()
                same.setdefault(part["sha256"], []).append((path, users))
            for files in same.values():
                # A photo's own file is kept rather than a message's, and a name with an extension.
                _, users = min(files, key=lambda f: (min(_attached(key) for key, _ in f[1]),
                                                     not os.path.splitext(f[0])[1]))
                kept.update({id(part): users[0][1] for path, others in files for _, part in others
                             if others is not users})
        relinked = set()
        for kind in kinds:
            if kind == "notes" or not self._may_relink(kind):
                continue
            for item in self.items(kind)[0]:
                for part in item.parts:
                    known = self._record.part(item, part)
                    if known and id(known) in kept:
                        keep = kept[id(known)]
                        self._record.spare.append([known["files"][0][0], keep["files"][0][0]])
                        self._record.put(item, part, self._record.stem(item), keep["files"],
                                         known["problems"], shared=True)
                        self._record.part(item, part).update(state=known["state"], sha256=keep["sha256"])
                        relinked.add(kind)
        for kind in relinked:
            for _, _, part in self._record.lists(kind):
                part["state"] = None        # written again next time if this run stops first
        if relinked:
            self._record.save()

    def _lists_to_write(self, kinds, pending, counts):
        """{kind: [(item, parts)]}: the new and changed lists, and every format of those with new links."""
        found = {}
        for item, parts in pending:
            found[item.kind] = [(item, parts)]
        for kind in kinds:
            for item in self.items(kind)[0] if kind in LISTS else ():
                marked = [p for p in item.parts + item.others
                          if self._marked(self._record.part(item, p))] if item.table else []
                if marked:
                    counts[kind]["unchanged"] -= kind not in found
                    parts = found[kind][0][1] if kind in found else []
                    found[kind] = [(item, parts + [p for p in marked if p not in parts])]
        return found

    def _marked(self, part):
        """Whether a recorded list is in the folder with links that are to change."""
        return bool(part) and part["state"] is None and self._exists(part["files"][0][0])

    def _may_relink(self, kind):
        """Whether every list that links to files of a kind can be written again now.

        One for another period, or one that has been altered, cannot.
        """
        current = {i.key for i in self.items(kind)[0] if i.table}
        return all(key in current and self._intact(part["files"])
                   for key, _, part in self._record.lists(kind) if self._exists(part["files"][0][0]))

    def _digest(self, path):
        digest = hashlib.sha256()
        with open(os.path.join(self.root, path), "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                digest.update(block)
        return digest.hexdigest()

    def _remove_spare(self):
        """Delete files whose items now refer to another file with the same content."""
        parts = self._record.parts()
        if any(self._marked(part) for _, part in parts):
            return                  # a list still links to them
        used = {_fold(path) for _, part in parts for path, _, _ in part["files"]}
        for path, kept in self._record.spare:
            mine, other = (os.path.join(self.root, p) for p in (path, kept))
            if (_fold(path) not in used and os.path.isfile(mine) and os.path.isfile(other)
                    and not os.path.samefile(mine, other) and filecmp.cmp(mine, other, shallow=False)):
                os.remove(mine)
                self._remove_empty(os.path.dirname(path))
        self._record.spare = []

    def _cost(self, item, parts):
        """Expected seconds to recover parts of an item."""
        if item.note:
            return _RECOVER["pdf" if self._options.note_format == "pdf" else "note"]
        if item.table:
            return len(item.table.rows) * _READ_ROW
        return sum(_RECOVER["jpeg" if p.jpeg else "file"] + p.size * _COPY for p in parts)

    def _clear_staging(self):
        shutil.rmtree(self._staging, ignore_errors=True)
        os.makedirs(self._staging)

    def _recover(self, item, parts, printer):
        """Recover parts of an item. Returns [(suffix, problem)] for those that failed."""
        stem = self._record.stem(item)
        if stem is None:
            name = _fold(item.stem)
            for number, stem in _numbered(item.stem, self._next.get(name, 1)):
                if not any(self._exists(stem + x) for x in item.taken_suffixes()):
                    break
            self._next[name] = number + 1
        failures = []
        for part in parts:
            known = self._record.part(item, part)
            intact = known["files"] if known and self._intact(known["files"]) else []
            shared = False
            replace = intact if part.entry is None else []
            if replace:
                final = os.path.splitext(replace[0][0])[0]
            else:
                final = next(s for _, s in _numbered(stem) if not self._exists(s + part.suffix)
                             and not (item.note and self._exists(s + " files")))
            try:
                problems = self._write(item, part, final, printer)
                staged = os.path.join(self._staging, final + part.suffix)
                if intact and part.entry and filecmp.cmp(
                        staged, os.path.join(self.root, intact[0][0]), shallow=False):
                    self._clear_staging()       # only its time in the backup changed
                    files, shared = intact, known["shared"]
                else:
                    files = self._move(final + part.suffix, replace)
                self._record.put(item, part, stem, files, problems, shared)
            except (BackupError, body.BodyError) as e:
                failures.append((part.suffix, str(e)))
                self._clear_staging()
        return failures

    def _exists(self, path):
        return os.path.lexists(os.path.join(self.root, path))

    def _write(self, item, part, stem, printer):
        """Write one part to the staging folder, in its place in the layout. Returns its problems."""
        target = os.path.join(self._staging, stem + part.suffix)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if item.note:
            return notes_export.write_note(self._store, item.note, os.path.dirname(target),
                                           os.path.basename(stem),
                                           notes_export.PAGES[self._options.note_format], printer)
        if item.table:
            return self._write_list(item, part, stem, target)
        problems = []
        if part.jpeg:
            source = self._backup.temporary_file()
            try:
                self._backup.extract(part.entry, source)
                if not pdf.to_jpeg(source, target):
                    raise BackupError("could not be converted to JPEG")
            finally:
                shutil.rmtree(os.path.dirname(source), ignore_errors=True)
        else:
            self._backup.extract(part.entry, target)
            size = os.path.getsize(target)
            if part.state[0] is not None and size != part.state[0]:
                problems.append("%s is %d bytes, but the backup's index says %d"
                                % (os.path.basename(target), size, part.state[0]))
        if item.date is not None:
            try:
                os.utime(target, (item.date, item.date))
            except (OSError, OverflowError, ValueError):
                pass
        return problems

    def _write_list(self, item, list_part, stem, target):
        copies, jpegs = {}, {}
        for attachment in self.items(item.kind)[0]:
            for part in attachment.parts:
                known = self._record.part(attachment, part) if part.entry else None
                if known:
                    found = jpegs if part.jpeg else copies
                    found[part.entry.domain, part.entry.path] = known["files"][0][0]
        if list_part.suffix == ".html":
            folder = os.path.dirname(stem) or "."

            def find(*source):
                paths = [copies.get(source), jpegs.get(source)]
                return paths[0] and [p and os.path.relpath(p, folder).replace(os.sep, "/") for p in paths]
            chat.write(target, item.table, [row for row, _ in self._rows(item.kind)], find,
                       os.path.basename(stem), {"whatsapp": "#177a5b"}.get(item.kind, "#0b66d0"))
            return []
        lines = [list(row.values) + [[copies[d, p] for _, d, p in row.files if (d, p) in copies]]
                 for row, _ in self._rows(item.kind)]
        headings = [name for name, _ in item.table.columns] + ["Recovered files"]
        if item.kind == "contacts":
            headings, lines = headings[:-1], [line[:-1] for line in lines]
        data_export.write_list(target, headings, lines, list_part.suffix[1:])
        return []

    def _move(self, main, replace):
        """Move staged files into place. Returns [(path, size, time)], the item's own file first."""
        written = [os.path.relpath(os.path.join(folder, name), self._staging).replace(os.sep, "/")
                   for folder, _, names in os.walk(self._staging) for name in names]
        if main not in written:     # a note saved as HTML because it could not be made a PDF
            main = next(p for p in written if os.path.dirname(p) == os.path.dirname(main))
        for path, _, _ in replace:
            os.remove(os.path.join(self.root, path))
            self._remove_empty(os.path.dirname(path))
        files = []
        for path in sorted(written, key=lambda p: (p != main, p)):
            final = os.path.join(self.root, path)
            os.makedirs(os.path.dirname(final), exist_ok=True)
            os.replace(os.path.join(self._staging, path), final)
            found = os.stat(final)
            files.append((path, found.st_size, found.st_mtime))
        return files

    def _remove_empty(self, folder):
        while folder:
            try:
                os.rmdir(os.path.join(self.root, folder))
            except OSError:
                return              # holds something else
            folder = os.path.dirname(folder)

    def _report(self, counts, failed, unavailable, problems, shared):
        try:
            with open(os.path.join(self.root, "Recovery report.txt"), "w", encoding="utf-8") as f:
                f.write("Notes Extractor %s\nBackup: %s\n" % (version(), self._backup.path))
                if self._options.period:
                    f.write("Period: %s\n" % self._options.period)
                for kind, n in counts.items():
                    f.write("%s: %d recovered, %d already recovered\n"
                            % (KINDS[kind], n["recovered"], n["unchanged"]))
                for heading, items in (("FAILED", failed), ("NOT RECOVERABLE FROM THIS BACKUP", unavailable),
                                       ("PROBLEMS", problems),
                                       ("SAME CONTENT AS ANOTHER FILE, STORED ONCE", shared)):
                    if items:
                        f.write("\n%s (%d)\n" % (heading, len(items)))
                        f.writelines("- %s: %s\n" % i for i in items)
        except OSError as e:
            raise BackupError("The report could not be written: %s" % e)


def _shareable(key):
    """Whether a recorded item is a file of its own, and not a note or a list."""
    return not key.split(" ", 1)[1].startswith(("note/", "list/"))


def _attached(key):
    """Whether a recorded item is an attachment of a message."""
    return "/Library/SMS/" in key or "net.whatsapp" in key


def _edited(path):
    return path.startswith("Media/PhotoData/Mutations/")


def _month(date):
    try:
        return datetime.datetime.fromtimestamp(date).strftime("%Y/%Y-%m")
    except (TypeError, ValueError, OverflowError, OSError):
        return "Undated"


def _fold(path):
    return unicodedata.normalize("NFC", path).casefold()


def _numbered(stem, start=1):
    """(number, name) for the names to try; the first has no number."""
    for n in itertools.count(start):
        yield n, stem if n == 1 else "%s (%d)" % (stem, n)


def _unnumbered(path):
    return re.sub(r" \(\d+\)(?=(?: edited)?(?:\.[^./]*){0,2}$)", "", path)


def _same_time(a, b):
    return abs(a - b) <= 2          # some disks store times to two seconds
