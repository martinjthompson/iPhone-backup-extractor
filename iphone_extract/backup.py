"""Read-only access to a local iPhone backup (iOS 10 and later).

Files in the backup folder are only ever opened for reading. Databases are
copied (and decrypted if needed) to a private temporary folder before SQLite
opens them, so SQLite never touches the backup.
"""

import contextlib
import datetime
import hashlib
import os
import plistlib
import re
import shutil
import sqlite3
import struct
import tempfile

from . import crypto

DEFAULT_ROOT = os.path.expanduser("~/Library/Application Support/MobileSync/Backup")

_FILE_ID = re.compile(r"^[0-9a-f]{40}$")
_WRAP_PASSPHRASE = 2
_MAX_ITERATIONS = 20000000


class BackupError(Exception):
    """Message is suitable for showing to the user."""


class AccessDenied(BackupError):
    pass


class PasswordRequired(BackupError):
    pass


class WrongPassword(BackupError):
    pass


def _load_plist(path):
    try:
        with open(path, "rb") as f:
            return plistlib.load(f)
    except PermissionError:
        raise AccessDenied("macOS refused access to %s" % path)
    except FileNotFoundError:
        return {}
    except Exception:
        raise BackupError("%s is damaged or not a property list" % os.path.basename(path))


def is_backup(path):
    return os.path.isfile(os.path.join(path, "Manifest.plist"))


def describe(path):
    """Summary of one backup folder, without opening its databases."""
    info = {"path": path, "name": os.path.basename(path), "ios": "", "date": None,
            "encrypted": False, "problem": ""}
    try:
        manifest = _load_plist(os.path.join(path, "Manifest.plist"))
    except BackupError as e:
        info["problem"] = str(e)
        return info
    try:
        extra = _load_plist(os.path.join(path, "Info.plist"))
    except BackupError:
        extra = {}
    lockdown = manifest.get("Lockdown") or {}
    info["name"] = str(extra.get("Device Name") or lockdown.get("DeviceName") or info["name"])
    info["ios"] = str(extra.get("Product Version") or lockdown.get("ProductVersion") or "")
    info["encrypted"] = bool(manifest.get("IsEncrypted"))
    date = extra.get("Last Backup Date") or manifest.get("Date")
    if isinstance(date, datetime.datetime):
        info["date"] = date.replace(tzinfo=datetime.timezone.utc).isoformat()
    if not os.path.isfile(os.path.join(path, "Manifest.db")):
        info["problem"] = "No Manifest.db: incomplete, or made before iOS 10"
    return info


def folders(root):
    """Names of the visible folders in `root`; empty if it cannot be listed."""
    try:
        with os.scandir(root) as entries:
            return sorted((e.name for e in entries if not e.name.startswith(".") and e.is_dir()),
                          key=str.casefold)
    except OSError:
        return []


def _holds_backups(path):
    """Whether a folder is a backup or directly contains one."""
    try:
        return is_backup(path) or any(is_backup(os.path.join(path, n)) for n in os.listdir(path))
    except OSError:
        return False


def _named_backup(path):
    """The entry of a folder that is named BACKUP in any case, even if it is a broken link."""
    try:
        found = sorted(n for n in os.listdir(path) if n.casefold() == "backup")
    except OSError:
        return None
    found = [os.path.join(path, n) for n in found]
    return next((f for f in found if not os.path.isfile(f)), None)


def enter(path):
    """`path`, or the folder of backups at or up to three folders below its BACKUP folder or link."""
    if is_backup(path):
        return path
    top = _named_backup(path)
    if top is None:
        return path
    level = [top]
    for _ in range(4):
        found = next((f for f in level if _holds_backups(f)), None)
        if found:
            return found
        level = [os.path.join(f, n) for f in level for n in folders(f)]
    return top


def default_root():
    """Where to look first: BACKUP in the current folder or the program's own, the current
    folder if it holds backups, or the standard macOS folder."""
    here = os.getcwd()
    for folder in (here, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))):
        found = enter(folder)
        if found != folder:
            return found
    return here if _holds_backups(here) else DEFAULT_ROOT


def find_backups(root=DEFAULT_ROOT):
    """Backups in `root`, or `root` itself if it is one. Newest first."""
    root = os.path.abspath(os.path.expanduser(root))
    try:
        names = os.listdir(root)
    except PermissionError:
        raise AccessDenied("macOS refused access to %s" % root)
    except (FileNotFoundError, NotADirectoryError):
        if os.path.islink(root):
            raise BackupError("%s is a link to %s, which does not exist or cannot be reached"
                              % (root, os.readlink(root)))
        if root == DEFAULT_ROOT:
            raise BackupError("There is no BACKUP folder in %s, and no standard backup folder on this "
                              "computer. Browse to, or enter, the folder that holds the backup." % os.getcwd())
        raise BackupError("No such folder: %s" % root)
    if is_backup(root):
        return [describe(root)]
    found = [describe(os.path.join(root, n)) for n in names if is_backup(os.path.join(root, n))]
    return sorted(found, key=lambda b: b["date"] or "", reverse=True)


class _Keybag:
    """Class keys from Manifest.plist, unwrapped with the backup password."""

    def __init__(self, blob):
        self.attrs = {}
        self.classes = []
        self.keys = {}
        current = None
        pos = 0
        seen_uuid = False
        while pos + 8 <= len(blob):
            tag = blob[pos:pos + 4]
            size = struct.unpack(">L", blob[pos + 4:pos + 8])[0]
            value = blob[pos + 8:pos + 8 + size]
            pos += 8 + size
            if tag == b"UUID" and seen_uuid:
                current = {}
                self.classes.append(current)
            elif tag == b"UUID":
                seen_uuid = True
            (self.attrs if current is None else current)[tag] = value

    @staticmethod
    def _number(attrs, tag):
        value = attrs.get(tag, b"")
        if len(value) != 4:
            raise BackupError("Unrecognised keybag: field %s" % tag.decode("ascii", "replace"))
        return struct.unpack(">L", value)[0]

    def unlock(self, password):
        rounds1 = self._number(self.attrs, b"DPIC")
        rounds2 = self._number(self.attrs, b"ITER")
        if not (0 < rounds1 <= _MAX_ITERATIONS and 0 < rounds2 <= _MAX_ITERATIONS):
            raise BackupError("Unrecognised keybag: iteration count out of range")
        key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                  self.attrs[b"DPSL"], rounds1, 32)
        key = hashlib.pbkdf2_hmac("sha1", key, self.attrs[b"SALT"], rounds2, 32)
        for entry in self.classes:
            if b"WPKY" in entry and self._number(entry, b"WRAP") & _WRAP_PASSPHRASE:
                class_key = crypto.aes_unwrap(key, entry[b"WPKY"])
                if class_key is None:
                    raise WrongPassword("The backup password is not correct")
                self.keys[self._number(entry, b"CLAS")] = class_key
        if not self.keys:
            raise BackupError("Unrecognised keybag: no password-protected keys")

    def unwrap(self, blob):
        """`blob` is a little-endian class number followed by the wrapped key."""
        class_id = struct.unpack("<L", blob[:4])[0]
        if class_id not in self.keys:
            raise BackupError("No key for protection class %d" % class_id)
        key = crypto.aes_unwrap(self.keys[class_id], blob[4:])
        if key is None:
            raise BackupError("File key could not be unwrapped")
        return key


class BackupFile:
    """One file listed in the backup's manifest."""

    def __init__(self, file_id, domain, path, metadata):
        self.file_id = file_id
        self.domain = domain
        self.path = path
        self._metadata = metadata

    def encryption_key_blob(self):
        archive = plistlib.loads(self._metadata)
        objects = archive["$objects"]
        root = objects[archive["$top"]["root"].data]
        ref = root.get("EncryptionKey")
        return objects[ref.data]["NS.data"] if ref is not None else None

    def details(self):
        """(size in bytes, modification time in Unix seconds); None where not recorded."""
        try:
            archive = plistlib.loads(self._metadata)
            root = archive["$objects"][archive["$top"]["root"].data]
            return root.get("Size"), root.get("LastModified")
        except Exception:       # malformed records raise many types
            return None, None


class _Counted:
    """A file that reports how much of it has been read, as (done, total) bytes."""

    def __init__(self, source, report):
        self._source, self._report = source, report
        self._done, self._total = 0, os.fstat(source.fileno()).st_size

    def read(self, size=-1):
        data = self._source.read(size)
        self._done += len(data)
        self._report(self._done, self._total)
        return data


class Backup:
    def __init__(self, path, password=None):
        self.path = os.path.abspath(path)
        self._keybag = None
        self._db = None
        manifest = _load_plist(os.path.join(self.path, "Manifest.plist"))
        if not manifest:
            raise BackupError("Not an iPhone backup folder: %s" % self.path)
        self.manifest = manifest
        self.encrypted = bool(manifest.get("IsEncrypted"))
        if self.encrypted:
            if not password:
                raise PasswordRequired("This backup is encrypted")
            self._keybag = _Keybag(manifest["BackupKeyBag"])
            self._keybag.unlock(password)
        self._temp = tempfile.mkdtemp(prefix="iphone-extract-")
        try:
            self._open_manifest(manifest)
        except Exception:
            self.close()
            raise

    def device_id(self):
        """Identifies the phone, so that later backups of it are recognised."""
        lockdown = self.manifest.get("Lockdown") or {}
        return str(lockdown.get("UniqueDeviceID") or self.info().get("Unique Identifier")
                   or os.path.basename(self.path)).replace(" ", "-").lower()

    def info(self):
        """Contents of Info.plist; empty if it cannot be read."""
        try:
            return _load_plist(os.path.join(self.path, "Info.plist"))
        except BackupError:
            return {}

    def on_read(self, done, total):
        """Called while a file is copied out; can be replaced to show progress."""

    def _open_manifest(self, manifest):
        source = os.path.join(self.path, "Manifest.db")
        target = os.path.join(self._temp, "Manifest.db")
        if not os.path.isfile(source):
            raise BackupError("No Manifest.db: incomplete, or made before iOS 10")
        key = None
        if self.encrypted and "ManifestKey" in manifest:
            key = self._keybag.unwrap(manifest["ManifestKey"])
        self._copy(source, target, key)
        if key is None and os.path.isfile(source + "-wal"):
            self._copy(source + "-wal", target + "-wal", None)
        self._db = sqlite3.connect(target, check_same_thread=False)
        try:
            self._db.execute("SELECT fileID, domain, relativePath, flags, file FROM Files LIMIT 1").fetchone()
        except sqlite3.DatabaseError:
            raise BackupError("Manifest.db could not be read")

    def _copy(self, source, target, key):
        try:
            with open(source, "rb") as opened, open(target, "wb") as dst:
                src = _Counted(opened, self.on_read)
                if key is None:
                    shutil.copyfileobj(src, dst, 1 << 20)
                else:
                    crypto.cbc_decrypt_stream(src, dst, key)
        except crypto.CryptoError as e:
            raise BackupError("%s: %s" % (os.path.basename(source), e))
        except PermissionError as e:
            raise AccessDenied("macOS refused access to %s" % e.filename)
        except FileNotFoundError as e:
            raise BackupError("Missing file: %s" % e.filename)

    def _query(self, where, args):
        rows = self._db.execute(
            "SELECT fileID, domain, relativePath, file FROM Files WHERE flags = 1 AND " + where
            + " ORDER BY relativePath", args)
        return [BackupFile(*row) for row in rows]

    def find(self, domain, path):
        found = self._query("domain = ? AND relativePath = ?", (domain, path))
        return found[0] if found else None

    def by_id(self, file_id):
        found = self._query("fileID = ?", (file_id,))
        if not found:
            raise BackupError("No such file in the backup")
        return found[0]

    def domains(self):
        """[(domain, number of files)]"""
        return self._db.execute("SELECT domain, COUNT(*) FROM Files WHERE flags = 1 "
                                "GROUP BY domain ORDER BY domain").fetchall()

    def paths(self, domain, prefix=""):
        """[(file ID, path)] of a domain's files, without their metadata."""
        return self._db.execute(
            "SELECT fileID, relativePath FROM Files WHERE flags = 1 AND domain = ? "
            "AND substr(relativePath, 1, ?) = ? ORDER BY relativePath",
            (domain, len(prefix), prefix)).fetchall()

    def files(self, domain="", path=""):
        """Every file in a folder and below, or `path` itself; all domains if `domain` is empty."""
        return self._query("(?1 = '' OR domain = ?1) AND (?2 = '' OR relativePath = ?2 "
                           "OR substr(relativePath, 1, length(?2) + 1) = ?2 || '/')", (domain, path))

    def find_prefix(self, domain, prefix):
        """Files whose path starts with `prefix` (case-sensitive)."""
        return self._query("domain = ? AND substr(relativePath, 1, ?) = ?",
                           (domain, len(prefix), prefix))

    def find_containing(self, domain, text):
        """Files whose path contains `text` (case-sensitive); any domain if None."""
        return self._query("(?1 IS NULL OR domain = ?1) AND instr(relativePath, ?2) > 0",
                           (domain, text))

    def read(self, entry):
        """Contents of a file in the backup."""
        target = os.path.join(tempfile.mkdtemp(dir=self._temp), "file")
        try:
            self.extract(entry, target)
            with open(target, "rb") as f:
                return f.read()
        finally:
            shutil.rmtree(os.path.dirname(target), ignore_errors=True)

    def extract(self, entry, target):
        """Copy a file out of the backup, decrypting it if needed."""
        if not _FILE_ID.match(entry.file_id):
            raise BackupError("Invalid file ID in manifest")
        key = None
        if self.encrypted:
            blob = entry.encryption_key_blob()
            key = self._keybag.unwrap(blob) if blob else None
        self._copy(os.path.join(self.path, entry.file_id[:2], entry.file_id), target, key)

    def open_database(self, domain, path):
        """Private copy of an SQLite database, or None if it is not in the backup."""
        entry = self.find(domain, path)
        if entry is None:
            return None
        target = os.path.join(tempfile.mkdtemp(dir=self._temp), "db.sqlite")
        self.extract(entry, target)
        wal = self.find(domain, path + "-wal")
        if wal is not None:
            self.extract(wal, target + "-wal")
        db = sqlite3.connect(target, check_same_thread=False)
        db.row_factory = sqlite3.Row
        return db

    @contextlib.contextmanager
    def database(self, entry):
        """Like open_database, for a BackupFile; the copy is deleted afterwards."""
        db = self.open_database(entry.domain, entry.path)
        db.text_factory = lambda data: data.decode("utf-8", "replace")
        try:
            yield db
        finally:
            path = db.execute("PRAGMA database_list").fetchone()[2]
            db.close()
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)

    def temporary_file(self):
        """Path for a private temporary file, deleted on close."""
        return os.path.join(tempfile.mkdtemp(dir=self._temp), "file")

    def close(self):
        if self._db is not None:
            self._db.close()
            self._db = None
        shutil.rmtree(self._temp, ignore_errors=True)
