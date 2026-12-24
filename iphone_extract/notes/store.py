"""Notes databases inside a backup.

NoteStore.sqlite holds iCloud and "On My iPhone" notes (iOS 9 and later).
notes.sqlite holds notes in the older HTML format, e.g. from email accounts.

Column names vary between iOS versions, so queries use the columns present.
"""

import datetime
import re
import sqlite3

from ..backup import BackupError
from . import body, drawing

GROUP = "AppDomainGroup-group.com.apple.notes"
MODERN = (GROUP, "NoteStore.sqlite")
LEGACY = ("HomeDomain", "Library/Notes/notes.sqlite")

OK, LOCKED, EMPTY, DAMAGED = "ok", "locked", "no body", "damaged"

_EPOCH = datetime.datetime(2001, 1, 1, tzinfo=datetime.timezone.utc)
_IMAGE_NAME = re.compile(r"\.(jpe?g|png|gif|heic|heif|tiff?|webp|bmp|svg)$", re.I)


def _date(seconds):
    try:
        return _EPOCH + datetime.timedelta(seconds=seconds)
    except (TypeError, ValueError, OverflowError):
        return None


class Note:
    def __init__(self, key):
        self.key = key
        self.title = ""
        self.account = ""
        self.folder = []            # path from the top-level folder down
        self.created = None
        self.modified = None
        self.pinned = False
        self.deleting = False       # marked for deletion, not yet purged
        self.status = OK
        self.problem = ""
        self.blob = None            # modern body
        self.html = None            # legacy body

    def _fail(self, status, problem):
        self.status, self.problem = status, problem


class Attachment:
    """One of: inline text, a web link, a table, files, or a problem."""

    def __init__(self, kind):
        self.kind = kind
        self.text = ""
        self.url = ""
        self.table = None
        self.files = []             # (name, BackupFile or bytes, is_image)
        self.problem = ""


class _Database:
    def __init__(self, db):
        self.db = db
        self.tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def columns(self, table):
        return {r[1] for r in self.db.execute('PRAGMA table_info("%s")' % table)}

    def rows(self, table, wanted, where="1", args=()):
        """Rows as dicts; columns the table lacks are None."""
        present = self.columns(table)
        selected = [c for c in wanted if c in present]
        sql = "SELECT %s FROM %s WHERE %s" % (", ".join(selected), table, where)
        for row in self.db.execute(sql, args):
            record = dict.fromkeys(wanted)
            record.update(zip(selected, row))
            yield record


class NotesStore:
    def __init__(self, backup):
        self._backup = backup
        self.modern = self._legacy = None
        self.notes = []
        self.warnings = []
        self._account_dirs = []
        try:
            for source, load in ((MODERN, self._load_modern), (LEGACY, self._load_legacy)):
                try:
                    db = backup.open_database(*source)
                    if db is not None:
                        load(_Database(db))
                except (sqlite3.DatabaseError, BackupError) as e:
                    self.warnings.append("%s could not be read: %s" % (source[1], e))
            if self.modern is None and self._legacy is None and not self.warnings:
                self.warnings.append("This backup contains no Notes database.")
        except Exception:
            self.close()
            raise

    def close(self):
        for database in (self.modern, self._legacy):
            if database is not None:
                database.db.close()

    # NoteStore.sqlite

    def _load_modern(self, database):
        self.modern = database
        if not {"ZICCLOUDSYNCINGOBJECT", "ZICNOTEDATA"} <= database.tables:
            self.warnings.append("NoteStore.sqlite has an unrecognised layout.")
            return
        objects = "ZICCLOUDSYNCINGOBJECT"
        accounts = {r["Z_PK"]: r for r in database.rows(
            objects, ["Z_PK", "ZNAME", "ZIDENTIFIER"], "ZNAME IS NOT NULL")}
        self._account_dirs = ["Accounts/%s/" % r["ZIDENTIFIER"] for r in accounts.values()] + [""]
        folders = {r["Z_PK"]: r for r in database.rows(
            objects, ["Z_PK", "ZTITLE2", "ZPARENT", "ZOWNER"], "ZTITLE2 IS NOT NULL")}

        bodies = {}
        for row in database.rows("ZICNOTEDATA", ["ZNOTE", "ZDATA"]):
            if row["ZDATA"] is not None or row["ZNOTE"] not in bodies:
                bodies[row["ZNOTE"]] = row["ZDATA"]

        entity = None
        if "Z_PRIMARYKEY" in database.tables:
            found = database.db.execute(
                "SELECT Z_ENT FROM Z_PRIMARYKEY WHERE Z_NAME = 'ICNote'").fetchone()
            entity = found[0] if found else None

        # The note's account column has been renamed repeatedly; newest first.
        account_columns = ["ZACCOUNT7", "ZACCOUNT4", "ZACCOUNT3", "ZACCOUNT2"]
        wanted = ["Z_PK", "Z_ENT", "ZTITLE1", "ZFOLDER", "ZCREATIONDATE3", "ZCREATIONDATE1",
                  "ZMODIFICATIONDATE1", "ZISPINNED", "ZISPASSWORDPROTECTED",
                  "ZMARKEDFORDELETION"] + account_columns
        for row in database.rows(objects, wanted):
            if row["Z_PK"] not in bodies and (entity is None or row["Z_ENT"] != entity):
                continue
            note = Note("n%d" % row["Z_PK"])
            note.title = row["ZTITLE1"] or ""
            note.folder, owner = self._folder_path(folders, row["ZFOLDER"])
            for candidate in [row[c] for c in account_columns] + [owner]:
                if candidate in accounts:
                    note.account = accounts[candidate]["ZNAME"]
                    break
            created = row["ZCREATIONDATE3"]
            note.created = _date(row["ZCREATIONDATE1"] if created is None else created)
            note.modified = _date(row["ZMODIFICATIONDATE1"])
            note.pinned = row["ZISPINNED"] == 1
            note.deleting = row["ZMARKEDFORDELETION"] == 1
            note.blob = bodies.pop(row["Z_PK"], None)
            self._check(note, row["ZISPASSWORDPROTECTED"] == 1)
            self.notes.append(note)

        for key, blob in bodies.items():
            if blob is not None:
                note = Note("o%s" % key)
                note.blob = blob
                note.folder = ["Bodies without a note record"]
                self._check(note, False)
                self.notes.append(note)

    @staticmethod
    def _folder_path(folders, key):
        path, owner, seen = [], None, set()
        while key in folders and key not in seen:
            seen.add(key)
            path.insert(0, folders[key]["ZTITLE2"])
            owner = folders[key]["ZOWNER"] if owner is None else owner
            key = folders[key]["ZPARENT"]
        return path, owner

    @staticmethod
    def _check(note, locked):
        if locked:
            note._fail(LOCKED, "Locked note: encrypted separately from the backup")
        elif note.blob is None:
            note._fail(EMPTY, "No body in the backup; it may not have been downloaded from iCloud")
        else:
            try:
                paragraphs = body.decode(note.blob)
            except body.BodyError as e:
                note._fail(DAMAGED, "Damaged or unsupported: %s" % e)
            else:
                if not note.title:
                    note.title = next((p.text.strip() for p in paragraphs if p.text.strip()), "")

    def attachment(self, identifier, uti):
        """Resolve an attachment reference found in a note body."""
        row = next(self.modern.rows(
            "ZICCLOUDSYNCINGOBJECT",
            ["ZTYPEUTI", "ZTYPEUTI1", "ZALTTEXT", "ZURLSTRING", "ZMEDIA",
             "ZMERGEABLEDATA1", "ZMERGEABLEDATA", "ZMERGEABLEDATA2",
             "ZSIZEWIDTH", "ZSIZEHEIGHT"],
            "ZIDENTIFIER = ?", (identifier,)), None)
        if row is None:
            return self._problem("attachment record missing (%s)" % (uti or "unknown type"))
        uti = row["ZTYPEUTI1"] or row["ZTYPEUTI"] or uti
        if uti.startswith("com.apple.notes.inlinetextattachment"):
            result = Attachment("text")
            result.text = row["ZALTTEXT"] or ""
            return result
        if uti == "public.url":
            result = Attachment("link")
            result.url = row["ZURLSTRING"] or ""
            return result if result.url else self._problem("web link has no address")
        merged = row["ZMERGEABLEDATA1"] or row["ZMERGEABLEDATA"] or row["ZMERGEABLEDATA2"]
        if uti in ("com.apple.notes.table", "com.apple.notes.gallery"):
            if merged is None:
                return self._problem("%s has no data" % uti.rsplit(".", 1)[1])
            try:
                if uti == "com.apple.notes.table":
                    result = Attachment("table")
                    result.table = body.decode_table(merged)
                    return result
                children = body.decode_gallery(merged)
            except body.BodyError as e:
                return self._problem(str(e))
            return self._gallery(children)
        return self._files(identifier, uti, row["ZMEDIA"], merged,
                           (row["ZSIZEWIDTH"], row["ZSIZEHEIGHT"]))

    @staticmethod
    def _problem(message):
        result = Attachment("problem")
        result.problem = message
        return result

    def _gallery(self, children):
        result = Attachment("files")
        missing = 0
        for child in children:
            found = self.attachment(child, "")
            result.files += found.files
            missing += bool(found.problem)
        if missing or not children:
            result.problem = "%d of %d scanned pages missing or incomplete" % (missing, len(children))
        return result

    def _files(self, identifier, uti, media_key, merged, sized):
        result = Attachment("files")
        media = next(self.modern.rows(
            "ZICCLOUDSYNCINGOBJECT", ["ZIDENTIFIER", "ZFILENAME"], "Z_PK = ?", (media_key,)), None)
        if media and media["ZIDENTIFIER"]:
            # Media/<id>/[<generation>/]<file name>; the file name can be a folder (a package).
            result.files = self._under("Media/%s/" % media["ZIDENTIFIER"], media["ZFILENAME"])
        if not result.files:
            # Drawings and scans keep a rendered copy.
            for place in ("FallbackImages", "FallbackPDFs"):
                result.files = self._under("%s/%s" % (place, identifier), None)
                if result.files:
                    break
        if result.files:
            return result
        previews = [(e.path.rsplit("/", 1)[1], e, True)
                    for e in self._backup.find_containing(GROUP, identifier)
                    if _IMAGE_NAME.search(e.path)]
        if previews:
            result.files = [max(previews, key=self._preview_area)]
            result.problem = "original file not in the backup; exported a preview (%s)" % uti
        if uti in ("com.apple.drawing", "com.apple.drawing.2"):
            if merged:
                self._redraw(result, merged, uti)
            elif not previews:
                result.problem = (
                    "the drawing is empty in the backup: no image, strokes or size recorded (%s)"
                    if sized == (0, 0) else
                    "neither an image nor strokes are in the backup (%s)") % uti
        elif not previews:
            result.problem = "file not in the backup (%s)" % uti
        return result

    @staticmethod
    def _redraw(result, data, uti):
        try:
            result.files.append(("Drawing.svg", drawing.to_svg(data).encode("utf-8"), True))
            result.problem = ("Notes' own image is not in the backup; redrawn from the strokes, "
                              "so shading may differ and erased parts may show")
        except drawing.DrawingError as e:
            result.files.append(("Drawing data.bin", data, False))
            result.problem = ("drawing could not be redrawn (%s; %s, %d bytes, starts %s); "
                              "saved its raw data" % (e, uti, len(data), data[:8].hex()))

    def save(self, source, target):
        """Write an attachment's file, from the backup or from memory."""
        if isinstance(source, bytes):
            with open(target, "wb") as f:
                f.write(source)
        else:
            self._backup.extract(source, target)

    @staticmethod
    def _preview_area(item):
        size = re.search(r"-(\d+)x(\d+)-", item[1].path)
        return int(size.group(1)) * int(size.group(2)) if size else 0

    def _under(self, prefix, filename):
        for account in self._account_dirs:
            entries = self._backup.find_prefix(GROUP, account + prefix)
            if filename:
                named = [e for e in entries if "/%s/" % filename in e.path + "/"]
                entries = named or entries
            if entries:
                files = []
                for entry in entries:
                    name = entry.path.rsplit("/", 1)[1]
                    if filename and "/%s/" % filename in entry.path:
                        name = filename + "/" + entry.path.split("/%s/" % filename, 1)[1]
                    files.append((name, entry, bool(_IMAGE_NAME.search(name))))
                return files
        return []

    # notes.sqlite

    def _load_legacy(self, database):
        self._legacy = database
        if not {"ZNOTE", "ZNOTEBODY", "ZSTORE", "ZACCOUNT"} <= database.tables:
            self.warnings.append("notes.sqlite has an unrecognised layout.")
            return
        accounts = {r["Z_PK"]: r["ZNAME"] for r in database.rows("ZACCOUNT", ["Z_PK", "ZNAME"])}
        stores = {r["Z_PK"]: r for r in database.rows("ZSTORE", ["Z_PK", "ZNAME", "ZACCOUNT"])}
        bodies = {r["Z_PK"]: r["ZCONTENT"] for r in database.rows("ZNOTEBODY", ["Z_PK", "ZCONTENT"])}
        for row in database.rows("ZNOTE", ["Z_PK", "ZTITLE", "ZCREATIONDATE",
                                           "ZMODIFICATIONDATE", "ZBODY", "ZSTORE"]):
            note = Note("l%d" % row["Z_PK"])
            note.title = row["ZTITLE"] or ""
            store = stores.get(row["ZSTORE"])
            if store:
                note.folder = [store["ZNAME"]] if store["ZNAME"] else []
                note.account = accounts.get(store["ZACCOUNT"]) or ""
            note.created = _date(row["ZCREATIONDATE"])
            note.modified = _date(row["ZMODIFICATIONDATE"])
            note.html = bodies.get(row["ZBODY"])
            if isinstance(note.html, bytes):
                note.html = note.html.decode("utf-8", "replace")
            if note.html is None:
                note._fail(EMPTY, "No body in the backup")
            self.notes.append(note)
