"""The kinds of data that can be listed, each read from the app's own database."""

import collections
import plistlib
import re
import sqlite3
import struct

from ..backup import BackupError
from ..database import Database
from .table import (DATE, DURATION, NUMBER, TEXT, Row, Table, apple_date, join, text, unix_date, yes)

_HOME = "HomeDomain"
_CAMERA = "CameraRollDomain"
_REMINDERS = "AppDomainGroup-group.com.apple.reminders"
_ATTRIBUTED_TEXT = re.compile(rb"NSString\x01[\x94\x95]\x84\x01\+", re.S)


# Finding each kind's databases

def _at(path, domain=_HOME):
    def find(backup):
        entry = backup.find(domain, path)
        return [entry] if entry else []
    return find


def _ending(*endings, domain=None):
    """Files in any or one domain whose path is, or ends in a folder boundary and, one of `endings`."""
    def find(backup):
        found = {}
        for ending in endings:
            for entry in backup.find_containing(domain, ending):
                if ("/" + entry.path).endswith("/" + ending):
                    found[entry.file_id] = entry
        return list(found.values())
    return find


def _safari_history(backup):
    return [e for e in backup.find_containing(None, "History.db")
            if "Library/Safari/" in e.path and e.path.endswith("/History.db")]


def _reminder_stores(backup):
    return [e for e in backup.find_prefix(_REMINDERS, "") if e.path.endswith(".sqlite")]


def _voice_memos(backup):
    return _ending("Recordings/CloudRecordings.db")(backup) or _ending("Recordings/Recordings.db")(backup)


def _whatsapp(backup):
    return [e for e in backup.find_containing(None, "ChatStorage.sqlite")
            if e.path == "ChatStorage.sqlite" and "net.whatsapp" in e.domain]


# Contacts

def _label(value):
    """Apple wraps its own labels, such as Home, in _$!<...>!$_."""
    return re.sub(r"^_\$!<(.*)>!\$_$", r"\1", text(value))


def _birthday(value):
    date = apple_date(value)
    if date is None:
        return ""
    # 1604 stands for a birthday without a year.
    return date.strftime("%d %B") if date.year == 1604 else date.date().isoformat()


def _contacts(library, entry, db, table):
    labels = {r["ROWID"]: _label(r["value"]) for r in db.rows("ABMultiValueLabel", ["ROWID", "value"])}
    parts = collections.defaultdict(list)
    for r in db.rows("ABMultiValueEntry", ["parent_id", "key", "value"], "1 ORDER BY parent_id, key"):
        parts[r["parent_id"]].append(text(r["value"]))
    multiple = collections.defaultdict(list)
    for r in db.rows("ABMultiValue", ["UID", "record_id", "property", "label", "value"]):
        value = text(r["value"]) or ", ".join(parts.get(r["UID"], ()))
        if value:
            multiple[r["record_id"], r["property"]].append(
                join(labels.get(r["label"]), value, separator=": "))
    for r in db.rows("ABPerson", ["ROWID", "Prefix", "First", "Middle", "Last", "Suffix", "Nickname",
                                  "Organization", "Department", "JobTitle", "Birthday", "Note",
                                  "CreationDate", "ModificationDate"]):
        def many(number):
            return "\n".join(multiple.get((r["ROWID"], number), ()))
        name = join(r["Prefix"], r["First"], r["Middle"], r["Last"], r["Suffix"])
        table.rows.append(Row((
            name or text(r["Nickname"]) or text(r["Organization"]), text(r["Organization"]),
            join(r["JobTitle"], r["Department"], separator=", "), many(3), many(4), many(5), many(22),
            _birthday(r["Birthday"]), text(r["Nickname"]), text(r["Note"]),
            apple_date(r["CreationDate"]), apple_date(r["ModificationDate"]))))


class Names:
    """Contact names by email address or phone number.

    Phone numbers match on their last nine digits, because a contact and a
    message may differ in country code.
    """

    def __init__(self, backup):
        self._names = {}
        entry = backup.find(_HOME, "Library/AddressBook/AddressBook.sqlitedb")
        if entry is None:
            return
        with backup.database(entry) as raw:
            db = Database(raw)
            people = {r["ROWID"]: join(r["First"], r["Middle"], r["Last"]) or text(r["Organization"])
                      for r in db.rows("ABPerson", ["ROWID", "First", "Middle", "Last", "Organization"])}
            for r in db.rows("ABMultiValue", ["record_id", "property", "value"], "property IN (3, 4)"):
                name = people.get(r["record_id"])
                if name and r["value"]:
                    found = self._names.setdefault(self._key(text(r["value"])), [])
                    if name not in found:
                        found.append(name)

    @staticmethod
    def _key(address):
        if "@" in address:
            return address.strip().casefold()
        digits = re.sub(r"\D", "", re.split(r"[,;xX#]", address)[0])
        return digits[-9:] or address

    def __call__(self, address):
        return " or ".join(self._names.get(self._key(address), ())) if address else ""


# Messages

def attributed_text(blob):
    """Plain text of a message whose text is stored only as an archived attributed string."""
    found = _ATTRIBUTED_TEXT.search(blob or b"")
    if not found:
        return ""
    pos = found.end()
    size = blob[pos] if pos < len(blob) else 0
    pos += 1
    if size in (0x81, 0x82):
        width, code = (2, "<H") if size == 0x81 else (4, "<L")
        if pos + width > len(blob):
            return ""
        size = struct.unpack(code, blob[pos:pos + width])[0]
        pos += width
    return blob[pos:pos + size].decode("utf-8", "replace")


def _messages(library, entry, db, table):
    names = library.names
    handles = {r["ROWID"]: text(r["id"]) for r in db.rows("handle", ["ROWID", "id"])}
    members = collections.defaultdict(list)
    for r in db.rows("chat_handle_join", ["chat_id", "handle_id"]):
        address = handles.get(r["handle_id"], "")
        members[r["chat_id"]].append(names(address) or address)
    # A person's SMS and iMessage chats share an identifier.
    identifiers = {r["ROWID"]: text(r["chat_identifier"])
                   for r in db.rows("chat", ["ROWID", "chat_identifier"])}
    chats = {r["ROWID"]: text(r["display_name"]) or ", ".join(dict.fromkeys(members[r["ROWID"]]))
             or text(r["chat_identifier"])
             for r in db.rows("chat", ["ROWID", "display_name", "chat_identifier"])}
    chat_of, deleted = {}, {}
    for r in db.rows("chat_recoverable_message_join", ["chat_id", "message_id", "delete_date"]):
        chat_of[r["message_id"]] = r["chat_id"]
        deleted[r["message_id"]] = apple_date(r["delete_date"])
    for r in db.rows("chat_message_join", ["chat_id", "message_id"]):
        chat_of[r["message_id"]] = r["chat_id"]
        deleted.pop(r["message_id"], None)
    attachments = {r["ROWID"]: r for r in db.rows("attachment", ["ROWID", "filename", "transfer_name"])}
    attached = collections.defaultdict(list)
    for r in db.rows("message_attachment_join", ["message_id", "attachment_id"]):
        if r["attachment_id"] in attachments:
            attached[r["message_id"]].append(attachments[r["attachment_id"]])

    for r in db.rows("message", ["ROWID", "date", "date_read", "text", "attributedBody", "service",
                                 "is_from_me", "handle_id", "item_type", "associated_message_type"]):
        files = []
        for a in attached.get(r["ROWID"], ()):
            path = text(a["filename"])
            name = text(a["transfer_name"]) or path.rpartition("/")[2] or "attachment"
            start = path.find("Library/SMS/")
            files.append((name, "MediaDomain", path[start:] if start >= 0 else path))
        body = (text(r["text"]) or attributed_text(r["attributedBody"])).replace("\ufffc", "").strip()
        kind = "Message"
        if r["item_type"]:
            kind = "Event"      # such as a change to a group's name or members
        elif (r["associated_message_type"] or 0) >= 1000:
            kind = "Reaction or sticker"
        address = "" if r["is_from_me"] else handles.get(r["handle_id"], "")
        table.rows.append(Row((
            apple_date(r["date"]), "Me" if r["is_from_me"] else names(address) or address, address,
            chats.get(chat_of.get(r["ROWID"]), ""), body, ", ".join(f[0] for f in files), kind,
            text(r["service"]), apple_date(r["date_read"]), deleted.get(r["ROWID"])), files,
            identifiers.get(chat_of.get(r["ROWID"]), ""), bool(r["is_from_me"])))


def _whatsapp_messages(library, entry, db, table):
    chats = {r["Z_PK"]: r for r in db.rows("ZWACHATSESSION", ["Z_PK", "ZPARTNERNAME", "ZCONTACTJID"])}
    media = {r["ZMESSAGE"]: r for r in db.rows("ZWAMEDIAITEM", ["ZMESSAGE", "ZMEDIALOCALPATH", "ZTITLE"])}
    members = {r["Z_PK"]: r for r in db.rows("ZWAGROUPMEMBER", ["Z_PK", "ZCONTACTNAME", "ZMEMBERJID"])}
    pushed = {r["ZJID"]: text(r["ZPUSHNAME"]) for r in db.rows("ZWAPROFILEPUSHNAME", ["ZJID", "ZPUSHNAME"])}
    for r in db.rows("ZWAMESSAGE", ["Z_PK", "ZMESSAGEDATE", "ZISFROMME", "ZFROMJID", "ZTEXT",
                                    "ZCHATSESSION", "ZGROUPMEMBER"]):
        chat = chats.get(r["ZCHATSESSION"]) or {}
        member = members.get(r["ZGROUPMEMBER"]) or {}
        jid = text(member.get("ZMEMBERJID")) or text(r["ZFROMJID"])
        known = text(chat.get("ZPARTNERNAME")) if jid == chat.get("ZCONTACTJID") else ""
        sender = (text(member.get("ZCONTACTNAME")) or known or library.names(jid.partition("@")[0])
                  or pushed.get(jid) or jid)
        item = media.get(r["Z_PK"]) or {}
        path, files = text(item.get("ZMEDIALOCALPATH")), []
        if path:
            path = path.lstrip("/")
            files = [(path.rpartition("/")[2], entry.domain,
                      path if path.startswith("Message/") else "Message/" + path)]
        table.rows.append(Row((
            apple_date(r["ZMESSAGEDATE"]), "Me" if r["ZISFROMME"] else sender,
            text(chat.get("ZPARTNERNAME")) or text(chat.get("ZCONTACTJID")),
            text(r["ZTEXT"]) or text(item.get("ZTITLE")), ", ".join(f[0] for f in files)), files,
            text(chat.get("ZCONTACTJID")), bool(r["ZISFROMME"])))


# Calls and voicemail

_CALL_TYPES = {0: "Third-party app", 1: "Phone", 8: "FaceTime video", 16: "FaceTime audio"}


def _calls(library, entry, db, table):
    for r in db.rows("ZCALLRECORD", ["ZDATE", "ZDURATION", "ZADDRESS", "ZORIGINATED", "ZANSWERED",
                                     "ZCALLTYPE", "ZSERVICE_PROVIDER", "ZLOCATION", "ZNAME"]):
        address = text(r["ZADDRESS"])
        # Answered is not meaningful for outgoing calls.
        outcome = "" if r["ZORIGINATED"] else "Answered" if r["ZANSWERED"] else "Not answered"
        table.rows.append(Row((
            apple_date(r["ZDATE"]), "Outgoing" if r["ZORIGINATED"] else "Incoming",
            library.names(address) or text(r["ZNAME"]), address, r["ZDURATION"], outcome,
            _CALL_TYPES.get(r["ZCALLTYPE"], text(r["ZCALLTYPE"])),
            text(r["ZSERVICE_PROVIDER"]), text(r["ZLOCATION"]))))


def _voicemail(library, entry, db, table):
    folder = entry.path.rpartition("/")[0] + "/"
    present = {path: file_id for file_id, path in library.backup.paths(entry.domain, folder)}
    for r in db.rows("voicemail", ["ROWID", "date", "sender", "duration", "trashed_date"]):
        stem, transcript = "%s%s" % (folder, r["ROWID"]), ""
        if stem + ".transcript" in present:
            try:
                saved = plistlib.loads(library.backup.read(
                    library.backup.by_id(present[stem + ".transcript"])))
                transcript = text(saved.get("transcriptionString"))
            except Exception as e:      # malformed property lists raise many types
                table.warnings.append("Transcript %s could not be read: %s" % (r["ROWID"], type(e).__name__))
        sender = text(r["sender"])
        table.rows.append(Row((
            unix_date(r["date"]), library.names(sender), sender, r["duration"], transcript,
            apple_date(r["trashed_date"])), [("%s.amr" % r["ROWID"], entry.domain, stem + ".amr")]))


# Photos and recordings

def _photo_name(path, original):
    """File name; every edited version is called FullSizeRender, so it is named after its original."""
    name = path.rpartition("/")[2]
    if not name.startswith("FullSizeRender"):
        return name
    stem = original.rpartition("/")[2].rpartition(".")[0]
    return stem + " edited" + name[len("FullSizeRender"):]


def _photos(library, entry, db, table):
    assets = "ZASSET" if "ZASSET" in db.tables else "ZGENERICASSET"
    names = {r["ZASSET"]: r["ZORIGINALFILENAME"] for r in db.rows(
        "ZADDITIONALASSETATTRIBUTES", ["ZASSET", "ZORIGINALFILENAME"])}
    # An edited version, a Live Photo's video and the original share a folder and stem.
    related = collections.defaultdict(list)
    for _, path in library.backup.paths(_CAMERA, "Media/"):
        edited = re.match(r"Media/PhotoData/Mutations/(.+?)/Adjustments/FullSizeRender[^/]*$", path)
        stem = edited.group(1) if edited else path[len("Media/"):].rpartition(".")[0]
        if not path.startswith("Media/PhotoData/") or edited or "/CPLAssets/" in path:
            related[stem].append(path)
    for r in db.rows(assets, ["Z_PK", "ZDATECREATED", "ZKIND", "ZDIRECTORY", "ZFILENAME", "ZWIDTH",
                              "ZHEIGHT", "ZDURATION", "ZFAVORITE", "ZHIDDEN", "ZTRASHEDSTATE",
                              "ZTRASHEDDATE", "ZLATITUDE", "ZLONGITUDE"]):
        path = join(r["ZDIRECTORY"], r["ZFILENAME"], separator="/")
        main = "Media/" + path
        found = related.get(path.rpartition(".")[0], [])
        paths = [main] + [p for p in found if p != main]
        # -180 stands for no location.
        placed = r["ZLATITUDE"] is not None and r["ZLATITUDE"] > -180
        table.rows.append(Row((
            apple_date(r["ZDATECREATED"]), {0: "Photo", 1: "Video"}.get(r["ZKIND"], text(r["ZKIND"])),
            text(names.get(r["Z_PK"])) or text(r["ZFILENAME"]), path, yes(main in found),
            "%s × %s" % (r["ZWIDTH"], r["ZHEIGHT"]) if r["ZWIDTH"] else "", r["ZDURATION"] or None,
            yes(r["ZFAVORITE"]), yes(r["ZHIDDEN"]),
            (apple_date(r["ZTRASHEDDATE"]) if r["ZTRASHEDSTATE"] else None),
            r["ZLATITUDE"] if placed else None, r["ZLONGITUDE"] if placed else None),
            [(_photo_name(p, path), _CAMERA, p) for p in paths]))


def _recordings(library, entry, db, table):
    source = "ZCLOUDRECORDING" if "ZCLOUDRECORDING" in db.tables else "ZRECORDING"
    folders = {r["Z_PK"]: text(r["ZENCRYPTEDNAME"]) for r in db.rows("ZFOLDER", ["Z_PK", "ZENCRYPTEDNAME"])}
    parent = entry.path.rpartition("/")[0]
    for r in db.rows(source, ["ZDATE", "ZDURATION", "ZCUSTOMLABELFORSORTING", "ZENCRYPTEDTITLE",
                              "ZCUSTOMLABEL", "ZPATH", "ZFOLDER"]):
        name = text(r["ZPATH"]).rpartition("/")[2]
        title = text(r["ZCUSTOMLABELFORSORTING"]) or text(r["ZENCRYPTEDTITLE"]) or text(r["ZCUSTOMLABEL"])
        table.rows.append(Row((
            apple_date(r["ZDATE"]), title or name, r["ZDURATION"], folders.get(r["ZFOLDER"], ""), name),
            [(name, entry.domain, parent + "/" + name)] if name else []))


# Calendar, reminders and Safari

def _calendar(library, entry, db, table):
    calendars = {r["ROWID"]: text(r["title"]) for r in db.rows("Calendar", ["ROWID", "title"])}
    places = {r["ROWID"]: join(r["title"], r["address"], separator=", ")
              for r in db.rows("Location", ["ROWID", "title", "address"])}
    people = {r["ROWID"]: text(r["display_name"]) for r in db.rows("Identity", ["ROWID", "display_name"])}
    invited = collections.defaultdict(list)
    for r in db.rows("Participant", ["owner_id", "identity_id", "email"]):
        person = people.get(r["identity_id"]) or text(r["email"])
        if person and person not in invited[r["owner_id"]]:
            invited[r["owner_id"]].append(person)
    for r in db.rows("CalendarItem", ["ROWID", "summary", "description", "start_date", "end_date",
                                      "start_tz", "all_day", "calendar_id", "location_id", "url",
                                      "creation_date", "last_modified"]):
        def moment(value):
            date = apple_date(value)
            # These are not tied to a time zone.
            floating = r["all_day"] or r["start_tz"] == "_float"
            return date.replace(tzinfo=None) if date and floating else date
        table.rows.append(Row((
            moment(r["start_date"]), moment(r["end_date"]), yes(r["all_day"]), text(r["summary"]),
            calendars.get(r["calendar_id"], ""), places.get(r["location_id"], ""),
            ", ".join(invited.get(r["ROWID"], ())), text(r["description"]), text(r["url"]),
            apple_date(r["creation_date"]), apple_date(r["last_modified"]))))


def _reminders(library, entry, db, table):
    if "ZREMCDREMINDER" not in db.tables:
        if "ZREMCDOBJECT" in db.tables:
            table.warnings.append("%s has an older layout that is not listed here. "
                                  "Its tables can be read under All files." % entry.path)
        return
    for r in db.rows("ZREMCDREMINDER", ["ZTITLE", "ZNOTES", "ZDUEDATE", "ZCOMPLETED", "ZCOMPLETIONDATE",
                                        "ZFLAGGED", "ZCREATIONDATE", "ZLASTMODIFIEDDATE",
                                        "ZMARKEDFORDELETION"]):
        table.rows.append(Row((
            text(r["ZTITLE"]), text(r["ZNOTES"]), apple_date(r["ZDUEDATE"]), yes(r["ZCOMPLETED"]),
            apple_date(r["ZCOMPLETIONDATE"]), yes(r["ZFLAGGED"]), apple_date(r["ZCREATIONDATE"]),
            apple_date(r["ZLASTMODIFIEDDATE"]), yes(r["ZMARKEDFORDELETION"]))))


def _history(library, entry, db, table):
    pages = {r["id"]: text(r["url"]) for r in db.rows("history_items", ["id", "url"])}
    for r in db.rows("history_visits", ["history_item", "visit_time", "title"]):
        table.rows.append(Row((apple_date(r["visit_time"]), text(r["title"]),
                               pages.get(r["history_item"], ""))))


def _bookmarks(library, entry, db, table):
    marks = {r["id"]: r for r in db.rows("bookmarks", ["id", "parent", "title", "url"])}
    for r in marks.values():
        if r["url"]:
            parent = marks.get(r["parent"]) or {}
            table.rows.append(Row((text(r["title"]), text(r["url"]), text(parent.get("title")))))


# Apps

def _apps(library, table):
    info = library.backup.info()
    versions = library.backup.manifest.get("Applications") or {}
    details = info.get("Applications") or {}
    counts = collections.Counter()
    for domain, count in library.backup.domains():
        if domain.startswith("AppDomain-"):
            counts[domain[len("AppDomain-"):]] = count
    for app in sorted(set(info.get("Installed Applications") or ()) | set(counts) | set(details)):
        name = version = ""
        try:
            bought = plistlib.loads(details[app]["iTunesMetadata"])
            name, version = text(bought.get("itemName")), text(bought.get("bundleShortVersionString"))
        except Exception:       # absent for many apps; malformed ones raise many types
            pass
        version = version or text((versions.get(app) or {}).get("CFBundleVersion"))
        table.rows.append(Row((name, app, version, counts[app])))


class Kind:
    def __init__(self, key, title, find, load, columns, encrypted_only=False, main=()):
        self.key, self.title = key, title
        self.main = main        # the tables whose rows are the entries, for showing progress
        self.find, self.load = find, load
        self.columns = [c if isinstance(c, tuple) else (c, TEXT) for c in columns]
        self.encrypted_only = encrypted_only


KINDS = [
    Kind("messages", "Messages", _at("Library/SMS/sms.db"), _messages,
         [("Date", DATE), "From", "Address", "Conversation", "Text", "Attachments", "Kind", "Service",
          ("Read", DATE), ("Deleted", DATE)], main=("message",)),
    Kind("whatsapp", "WhatsApp", _whatsapp, _whatsapp_messages,
         [("Date", DATE), "From", "Conversation", "Text", "Attachments"], main=("ZWAMESSAGE",)),
    Kind("contacts", "Contacts", _at("Library/AddressBook/AddressBook.sqlitedb"), _contacts,
         ["Name", "Organisation", "Job", "Phone", "Email", "Address", "Web", "Birthday", "Nickname",
          "Notes", ("Created", DATE), ("Modified", DATE)], main=("ABPerson",)),
    Kind("calls", "Calls", _at("Library/CallHistoryDB/CallHistory.storedata"), _calls,
         [("Date", DATE), "Direction", "Name", "Address", ("Duration", DURATION), "Outcome", "Type",
          "Service", "Location"], encrypted_only=True),
    Kind("voicemail", "Voicemail", _at("Library/Voicemail/voicemail.db"), _voicemail,
         [("Date", DATE), "Name", "From", ("Duration", DURATION), "Transcript", ("Deleted", DATE)]),
    Kind("photos", "Photos and videos", _at("Media/PhotoData/Photos.sqlite", _CAMERA), _photos,
         [("Date", DATE), "Type", "Name", "File", "In backup", "Size", ("Duration", DURATION), "Favourite",
          "Hidden", ("Deleted", DATE), ("Latitude", NUMBER), ("Longitude", NUMBER)], main=("ZASSET", "ZGENERICASSET")),
    Kind("voice-memos", "Voice memos", _voice_memos, _recordings,
         [("Date", DATE), "Title", ("Duration", DURATION), "Folder", "File"]),
    Kind("calendar", "Calendar", _at("Library/Calendar/Calendar.sqlitedb"), _calendar,
         [("Start", DATE), ("End", DATE), "All day", "Title", "Calendar", "Location", "People", "Notes",
          "Link", ("Created", DATE), ("Modified", DATE)]),
    Kind("reminders", "Reminders", _reminder_stores, _reminders,
         ["Title", "Notes", ("Due", DATE), "Completed", ("Completed on", DATE), "Flagged",
          ("Created", DATE), ("Modified", DATE), "Marked for deletion"]),
    Kind("safari-history", "Safari history", _safari_history, _history,
         [("Date", DATE), "Title", "Address"], encrypted_only=True),
    Kind("safari-bookmarks", "Safari bookmarks", _ending("Library/Safari/Bookmarks.db"), _bookmarks,
         ["Title", "Address", "Folder"]),
    Kind("apps", "Apps", None, _apps, ["Name", "Bundle ID", "Version", ("Files", NUMBER)]),
]
BY_KEY = {k.key: k for k in KINDS}


class Library:
    """The kinds of data in one backup. Each is read when first asked for."""

    def __init__(self, backup):
        self.backup = backup
        self._tables = {}
        self._names = None
        self.on_rows = None     # given (rows read, rows in all) while a kind is read

    def is_read(self, key):
        return key in self._tables

    @property
    def names(self):
        if self._names is None:
            try:
                self._names = Names(self.backup)
            except (sqlite3.DatabaseError, BackupError):
                self._names = lambda address: ""
        return self._names

    def kinds(self):
        return [{"key": k.key, "title": k.title, "present": k.find is None or bool(k.find(self.backup)),
                 "encrypted_only": k.encrypted_only} for k in KINDS]

    def table(self, key):
        if key not in BY_KEY:
            raise BackupError("Unknown kind of data: %s" % key)
        if key not in self._tables:
            self._tables[key] = self._load(BY_KEY[key])
        return self._tables[key]

    def _load(self, kind):
        table = Table(kind.title, kind.columns)
        if kind.find is None:
            kind.load(self, table)
            return table
        entries = kind.find(self.backup)
        if not entries:
            table.warnings.append("Not in this backup.")
        for entry in entries:
            try:
                with self.backup.database(entry) as db:
                    before = len(table.rows)
                    kind.load(self, entry, Database(db, kind.main, self.on_rows), table)
                    if len(table.rows) == before and not table.warnings:
                        table.warnings.append("%s has no entries, or a layout that is not recognised." % entry.path)
            except (sqlite3.Error, BackupError) as e:
                table.warnings.append("%s could not be read: %s" % (entry.path, e))
        return table
