"""Run with: uv run python -m unittest discover tests"""

import base64
import csv
import datetime
import glob
import hashlib
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import zipfile
import xml.etree.ElementTree as ElementTree
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]

import make_backup
from iphone_extract import backup as backups, crypto, pdf, server
from iphone_extract.data import export as data_export, recover
from iphone_extract.data.files import Browser
from iphone_extract.data.kinds import KINDS, Library, attributed_text
from iphone_extract.data.progress import Progress
from iphone_extract.notes import body, drawing, export, render
from iphone_extract.notes.store import NotesStore

PASSWORD = "p\u00e4ss word"


def snapshot(folder):
    result = {}
    for path in glob.glob(os.path.join(folder, "**"), recursive=True):
        if os.path.isfile(path):
            with open(path, "rb") as f:
                result[path] = (hashlib.sha256(f.read()).digest(), os.stat(path).st_mtime_ns)
        else:
            result[path] = os.stat(path).st_mtime_ns
    return result


class Crypto(unittest.TestCase):
    def test_rfc3394_vector(self):
        # RFC 3394 section 4.6: 256-bit key data, 256-bit KEK
        kek = bytes(range(32))
        data = bytes.fromhex("00112233445566778899AABBCCDDEEFF000102030405060708090A0B0C0D0E0F")
        wrapped = bytes.fromhex("28C9F404C4B810F4CBCCB35CFB87F8263F5786E2D80ED326"
                                "CBC7F0E71A99F43BFB988B9B7A02DD21")
        self.assertEqual(crypto.aes_unwrap(kek, wrapped), data)
        self.assertEqual(make_backup.aes_encrypt.wrap(kek, data), wrapped)
        self.assertIsNone(crypto.aes_unwrap(bytes(32), wrapped))

    def test_fips197_vector(self):
        # FIPS 197 appendix C.3
        cipher = bytes.fromhex("8ea2b7ca516745bfeafc49904b496089")
        plain = bytes.fromhex("00112233445566778899aabbccddeeff")
        self.assertEqual(crypto.aes_ecb_decrypt(bytes(range(32)), cipher), plain)

    def test_cbc_across_chunks(self):
        key = b"k" * 32
        for size in (0, 1, 15, 16, 17, 64, 100):
            plain = os.urandom(size)
            out = io.BytesIO()
            crypto.cbc_decrypt_stream(io.BytesIO(make_backup.aes_encrypt.cbc_encrypt(key, plain)),
                                      out, key, chunk_size=32)
            self.assertEqual(out.getvalue(), plain)


class WithBackup(unittest.TestCase):
    password = None
    era = "new"

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = os.path.join(cls.temp.name, "Backup")
        cls.path = os.path.join(cls.root, "device")
        make_backup.build(cls.path, {**make_backup.sample_files(cls.era), **make_backup.other_files()},
                          cls.password)
        cls.before = snapshot(cls.root)
        cls.backup = backups.Backup(cls.path, cls.password)
        cls.store = NotesStore(cls.backup)

    @classmethod
    def tearDownClass(cls):
        cls.store.close()
        cls.backup.close()
        cls.temp.cleanup()


class Plain(WithBackup):
    def by_title(self, title):
        return next(n for n in self.store.notes if n.title == title)

    def test_discovery(self):
        found = backups.find_backups(self.root)
        self.assertEqual([(b["name"], b["encrypted"], b["ios"]) for b in found],
                         [("Test iPhone", self.password is not None, "26.1")])
        self.assertEqual(backups.find_backups(self.path)[0]["path"], self.path)

    def test_listing(self):
        self.assertEqual(self.store.warnings, [])
        self.assertEqual(len(self.store.notes), 13)
        first = self.by_title("Shopping \U0001F6D2 list")
        self.assertEqual((first.account, first.folder, first.pinned), ("iCloud", ["Work"], True))
        self.assertEqual(first.created.isoformat(), "2023-03-08T20:26:50+00:00")
        self.assertEqual(self.by_title("Attachments").folder, ["Work", "Plans/2024"])
        self.assertEqual(self.by_title("Title from body").account, "iCloud")
        self.assertEqual(self.by_title("Orphan body").status, "ok")
        self.assertEqual(self.by_title("Old style").account, "Gmail")
        self.assertTrue(self.by_title("../../escape").deleting)

    def test_unreadable_notes_are_reported(self):
        bad = {n.title: n.status for n in self.store.notes if n.status != "ok"}
        self.assertEqual(bad, {"Private thoughts": "locked", "Never downloaded": "no body",
                               "No data row": "no body", "Corrupt": "damaged"})

    def run_export(self, file_format):
        out = tempfile.TemporaryDirectory()
        self.addCleanup(out.cleanup)
        result = export.export(self.backup, self.store, [n.key for n in self.store.notes],
                               out.name, file_format)
        files = {}
        for path in glob.glob(os.path.join(result["folder"], "**"), recursive=True):
            if os.path.isfile(path):
                with open(path, "rb") as f:
                    files[os.path.relpath(path, result["folder"]).replace(os.sep, "/")] = f.read()
        self.assertEqual(os.listdir(out.name), [os.path.basename(result["folder"])])
        return result, files

    def test_export_html(self):
        result, files = self.run_export("html")
        self.assertEqual(result["exported"], 9)
        self.assertEqual(len(result["skipped"]), 4)
        self.assertEqual(sorted(p for p in files if p.endswith(".html")), sorted([
            "Gmail/Notes/Old style.html",
            "On My iPhone/Notes/Drawings without images.html",
            "No account/Bodies without a note record/Orphan body.html",
            "iCloud/No folder/Title from body.html",
            "iCloud/Work/-..-escape.html",
            "iCloud/Work/A-B- -same- title.html",
            "iCloud/Work/Plans-2024/Attachments.html",
            "iCloud/Work/Shopping \U0001F6D2 list.html",
            "iCloud/Work/a-b- -SAME- title (2).html"]))
        page = files["iCloud/Work/Shopping \U0001F6D2 list.html"].decode()
        for expected in ("<b>\U0001F34E apples</b> &amp; &lt;pears&gt;", "\u2611 Milk", "\u2610 Eggs",
                         "<ol><li>One<ol><li>Nested</li></ol></li><li>Two</li></ol>",
                         'href="https://example.org/a?b=1&amp;c=2"', "<pre>x = 1\ny = 2</pre>",
                         "<blockquote><p>Quoted</p></blockquote>"):
            self.assertIn(expected, page)
        self.assertNotIn("javascript:", page)
        folder = "iCloud/Work/Plans-2024/Attachments files/"
        page = files["iCloud/Work/Plans-2024/Attachments.html"].decode()
        self.assertEqual(files[folder + "Photo #1.png"], make_backup.PNG)
        self.assertIn('src="Attachments%20files/Photo%20%231.png"', page)
        self.assertEqual(files[folder + "Report.pdf"], b"%PDF-1.4 sample")
        self.assertEqual(files[folder + "Doc.rtfd/TXT.rtf"], b"{\\rtf1 hi}")
        self.assertEqual(files[folder + "Doc.rtfd/img/a.png"], make_backup.PNG)
        self.assertLess(page.index("page1.jpg"), page.index("page2.jpg"))
        self.assertEqual(files[folder + "ATT-PREVIEW-1-600x400-0.png"], b"large preview")
        self.assertIn("<td><p>e &amp; f</p>", page)
        self.assertIn("#tag", page)
        problems = [p for _, p in result["incomplete"]]
        self.assertEqual(len(problems), 6)
        self.assertIn("exported a preview", problems[0])
        self.assertIn("record missing", problems[1])
        folder = "On My iPhone/Notes/Drawings without images files/"
        shapes = ElementTree.fromstring(files[folder + "Drawing.svg"])
        self.assertEqual(len(shapes.findall(".//*[@stroke]")), 3)
        self.assertIn(b"matrix(1 0 0 1 100 0)", files[folder + "Drawing (2).svg"])
        self.assertEqual(files[folder + "Drawing data.bin"], b"drw?unknown")
        self.assertIn('<img src="Drawings%20without%20images%20files/Drawing.svg"',
                      files["On My iPhone/Notes/Drawings without images.html"].decode())
        self.assertEqual(sum("; redrawn from" in p for p in problems), 2)
        self.assertIn("starts 6472773f756e6b6e", problems[-2])
        self.assertIn("the drawing is empty in the backup", problems[-1])
        report = files["Export report.txt"].decode()
        for title in ("Private thoughts", "Never downloaded", "No data row", "Corrupt"):
            self.assertIn(title, report)

    def test_export_markdown(self):
        _, files = self.run_export("markdown")
        page = files["iCloud/Work/Shopping \U0001F6D2 list.md"].decode()
        for expected in ("# Shopping", "**\U0001F34E apples**", "- [x] Milk\n- [ ] Eggs",
                         "1. One\n    1. Nested\n2. Two", "```\nx = 1\ny = 2\n```", "> Quoted"):
            self.assertIn(expected, page)
        page = files["iCloud/Work/Plans-2024/Attachments.md"].decode()
        self.assertIn("| a\\|b | c |\n| --- | --- |\n| d | e & f |", page)
        self.assertIn("![Photo #1.png](Attachments%20files/Photo%20%231.png)", page)
        old = files["Gmail/Notes/Old style.md"].decode()
        self.assertIn("Old style\nline & two", old)
        self.assertNotIn("alert", old)

    @unittest.skipUnless(pdf.find_browser(), "no Chromium-family browser")
    def test_export_pdf(self):
        if os.geteuid() == 0:       # Chrome's sandbox does not run as root
            pdf.extra_arguments.append("--no-sandbox")
            self.addCleanup(pdf.extra_arguments.clear)
        result, files = self.run_export("pdf")
        self.assertEqual(result["exported"], 9)
        self.assertEqual(len(result["incomplete"]), 6)
        pages = [p for p in files if p.endswith(".pdf") and " files/" not in p]
        self.assertEqual(len(pages), 9)
        self.assertTrue(all(files[p].startswith(b"%PDF-") for p in pages))
        self.assertFalse([p for p in files if p.endswith(".html")])
        self.assertIn("iCloud/Work/Plans-2024/Attachments files/Photo #1.png", files)

    def test_failed_pdf_falls_back_to_html(self):
        find, pdf.find_browser = pdf.find_browser, lambda: "/bin/false"
        if not os.path.exists("/bin/false"):
            pdf.find_browser = lambda: "/usr/bin/false"
        try:
            result, files = self.run_export("pdf")
        finally:
            pdf.find_browser = find
        self.assertEqual(result["exported"], 9)
        self.assertEqual(len([p for p in files if p.endswith(".html")]), 9)
        self.assertEqual(sum("saved as HTML" in p for _, p in result["incomplete"]), 9)

    def test_export_enex(self):
        result, files = self.run_export("enex")
        self.assertEqual(result["exported"], 9)
        self.assertEqual(len(result["skipped"]), 4)
        self.assertEqual(sorted(files), sorted([
            "Export report.txt", "Gmail/Notes.enex", "On My iPhone/Notes.enex", "No account/Bodies without a note record.enex",
            "iCloud/No folder.enex", "iCloud/Work.enex", "iCloud/Work/Plans-2024.enex"]))
        notes = {}
        for path in files:
            if path.endswith(".enex"):
                for note in ElementTree.fromstring(files[path]).iter("note"):
                    content = ElementTree.fromstring(note.findtext("content").encode("utf-8"))
                    notes[note.findtext("title")] = note, content
        self.assertEqual(len(notes), 9)
        note, content = notes["Shopping \U0001F6D2 list"]
        self.assertEqual(note.findtext("created"), "20230308T202650Z")
        self.assertEqual([t.get("checked") for t in content.iter("en-todo")], ["true", "false"])
        self.assertNotIn("Shopping", "".join(content.itertext()))
        note, content = notes["Attachments"]
        hashes = {hashlib.md5(base64.b64decode(d.text)).hexdigest() for d in note.iter("data")}
        self.assertEqual({m.get("hash") for m in content.iter("en-media")}, hashes)
        self.assertIn("Report.pdf", [n.text for n in note.iter("file-name")])
        self.assertIn("line & two", "".join(notes["Old style"][1].itertext()))

    def test_pdf_without_browser_is_refused(self):
        find, pdf.find_browser = pdf.find_browser, lambda: None
        self.addCleanup(setattr, pdf, "find_browser", find)
        with self.assertRaises(backups.BackupError):
            export.export(self.backup, self.store, [], os.path.join(self.root, "..", "x"), "pdf")

    def test_destination_inside_backup_is_refused(self):
        with self.assertRaises(backups.BackupError):
            export.export(self.backup, self.store, [], os.path.join(self.path, "x"))

    def test_backup_is_unchanged(self):
        self.run_export("html")
        self.assertEqual(snapshot(self.root), self.before)


class Data(WithBackup):
    def setUp(self):
        self.library = Library(self.backup)

    def rows(self, key):
        table = self.library.table(key)
        self.assertEqual(table.warnings, [])
        names = [c for c, _ in table.columns]
        for row in table.rows:
            self.assertEqual(len(row.values), len(names))
        return [dict(zip(names, r.values)) for r in table.rows]

    def test_every_kind_is_found(self):
        for kind in self.library.kinds():
            self.assertTrue(kind["present"], kind["key"])
            self.assertTrue(self.rows(kind["key"]), kind["key"])

    def test_messages(self):
        rows = self.rows("messages")
        self.assertEqual([r["From"] for r in rows], ["Ada Lovelace", "Me", "Ada Lovelace", "+15550100", "Ada Lovelace"])
        self.assertEqual([r["Conversation"] for r in rows], ["Ada Lovelace"] * 3 + ["Book club"] * 2)
        self.assertEqual(rows[0]["Date"].isoformat(), "2025-09-19T18:40:00+00:00")
        self.assertEqual(rows[1]["Text"], "Long " * 60 + "end \u00e9")
        self.assertEqual((rows[2]["Text"], rows[2]["Attachments"]), ("", "pic.png, gone.mov"))
        self.assertEqual([bool(r["Deleted"]) for r in rows], [False] * 4 + [True])

    def test_attributed_text_damage(self):
        blob = make_backup.attributed("x" * 200)
        for i in range(len(blob)):
            attributed_text(blob[:i])
        self.assertEqual(attributed_text(None), "")

    def test_other_kinds(self):
        ada, dentist = self.rows("contacts")
        self.assertEqual((ada["Name"], ada["Phone"], ada["Email"], ada["Address"]),
                         ("Ada Lovelace", "Mobile: 07700 900123", "work: Ada@example.com", "work: 1 High St, London"))
        self.assertEqual(ada["Birthday"], "1904-01-01")
        self.assertEqual(dentist["Name"], "Dentist")
        calls = self.rows("calls")
        self.assertEqual([(c["Direction"], c["Name"], c["Outcome"], c["Type"]) for c in calls],
                         [("Incoming", "Ada Lovelace", "Answered", "Phone"), ("Outgoing", "", "", "FaceTime video")])
        self.assertEqual([(w["From"], w["Conversation"], w["Text"]) for w in self.rows("whatsapp")],
                         [("Grace", "Grace", "Hi"), ("Ada Lovelace", "Family", "Caption")])
        voicemail, = self.rows("voicemail")
        self.assertEqual((voicemail["Name"], voicemail["Transcript"]), ("Dentist", "Call me back"))
        photo, video = self.rows("photos")
        self.assertEqual((photo["Name"], photo["In backup"], photo["Latitude"]), ("Sunset.png", "Yes", 51.5))
        self.assertEqual((video["In backup"], video["Latitude"], bool(video["Deleted"])), ("", None, True))
        self.assertEqual([n for n, _, _ in self.library.table("photos").rows[0].files],
                         ["IMG_0001.PNG", "IMG_0001.MOV", "IMG_0001 edited.png"])
        lunch, holiday = self.rows("calendar")
        self.assertEqual((lunch["People"], lunch["Location"]), ("Ada", "Cafe, 2 Low Rd"))
        self.assertEqual(holiday["Start"].isoformat(), "2025-09-19T00:00:00")
        self.assertEqual(self.rows("voice-memos")[0]["Folder"], "Ideas")
        self.assertEqual(self.rows("reminders")[0]["Title"], "Buy ink")
        self.assertEqual(self.rows("safari-history")[0]["Address"], "https://example.com/")
        self.assertEqual(self.rows("safari-bookmarks"), [
            {"Title": "Example", "Address": "https://example.com/", "Folder": "News"}])
        self.assertIn("com.example.app", [r["Bundle ID"] for r in self.rows("apps")])

    def test_search_and_sort(self):
        table = self.library.table("messages")
        self.assertEqual(table.select("BOOK CLUB"), [3, 4])
        self.assertEqual(table.select(sort=0, down=True), [4, 3, 2, 1, 0])
        self.assertEqual(table.select(sort=9)[-1], 4)

    def test_browse(self):
        browser = Browser(self.backup)
        self.assertIn({"name": "MediaDomain", "count": 1}, browser.list()["folders"])
        found = browser.list("CameraRollDomain", "Media/DCIM/100APPLE")
        self.assertEqual([f["name"] for f in found["files"]], ["IMG_0001.MOV", "IMG_0001.PNG"])
        self.assertEqual(found["files"][1]["size"], len(make_backup.PNG))
        self.assertEqual(browser.list("CameraRollDomain", "Media")["folders"],
                         [{"name": "DCIM", "count": 2}, {"name": "PhotoData", "count": 3}])
        found = {f["path"]: f["id"] for f in browser.list(search=".")["files"]}
        kinds = {}
        for path, file_id in found.items():
            kinds[path] = browser.inspect(file_id)
        self.assertEqual(kinds["Library/SMS/Attachments/ab/01/G/pic.png"]["kind"], "image")
        self.assertIn('"count": 3', kinds["Library/Preferences/com.example.app.plist"]["text"])
        self.assertEqual(kinds["Documents/readme.txt"]["text"], "Plain text \u00e9")
        blob, = browser.list(search="blob.bin")["files"]
        self.assertIn("000040  40 41 42", browser.inspect(blob["id"])["text"])
        sms = kinds["Library/SMS/sms.db"]
        self.assertIn(["message", 5], sms["tables"])
        table = browser.database_table(sms["id"], "message")
        self.assertEqual(len(table.rows), 5)
        with self.assertRaises(backups.BackupError):
            browser.database_table(sms["id"], 'message" --')

    def export(self, run):
        out = tempfile.TemporaryDirectory()
        self.addCleanup(out.cleanup)
        result = run(out.name)
        self.assertEqual(os.listdir(out.name), [os.path.basename(result["folder"])])
        files = {}
        for folder, _, names in os.walk(result["folder"]):
            for name in names:
                path = os.path.join(folder, name)
                with open(path, "rb") as f:
                    files[os.path.relpath(path, result["folder"]).replace(os.sep, "/")] = f.read()
        return result, files

    def test_export_lists(self):
        chosen = [(self.library.table(k.key), None) for k in KINDS]
        result, files = self.export(lambda out: data_export.tables(self.backup, chosen, out))
        self.assertEqual(files["Messages files/pic.png"], make_backup.PNG + b"message")
        self.assertEqual(files["WhatsApp files/x.png"], make_backup.PNG + b"whatsapp")
        self.assertIn("Voicemail files/7.amr", files)
        rows = list(csv.DictReader(io.StringIO(files["Messages.csv"].decode("utf-8-sig"))))
        self.assertEqual((rows[3]["Text"], rows[3]["Address"]), ("'=1+1", "+15550100"))
        self.assertEqual(rows[2]["Exported files"], "Messages files/pic.png")
        self.assertIn("gone.mov: not in the backup", files["Export report.txt"].decode())
        self.assertEqual(len(result["incomplete"]), 1)
        _, files = self.export(lambda out: data_export.tables(
            self.backup, [(self.library.table("messages"), [3])], out, "json", False))
        self.assertEqual([m["Text"] for m in json.loads(files["Messages.json"])], ["=1+1"])

    def test_export_files(self):
        entries = self.backup.files("AppDomain-com.example.app")
        result, files = self.export(lambda out: data_export.files(self.backup, entries, out))
        self.assertEqual(result["files"], len(entries) - 1)
        self.assertEqual(sorted(files), [
            "AppDomain-com.example.app/Documents/README.txt", "AppDomain-com.example.app/Documents/blob.bin",
            "AppDomain-com.example.app/Documents/readme (2).txt",
            "AppDomain-com.example.app/Library/Preferences/com.example.app.plist", "Export report.txt"])
        self.assertIn("unsafe path", files["Export report.txt"].decode())
        self.assertEqual(len(self.backup.files("CameraRollDomain", "Media/DCIM")), 2)
        self.assertEqual(len(self.backup.files("CameraRollDomain", "Media/DCI")), 0)

    def test_backup_is_unchanged(self):
        self.test_every_kind_is_found()
        self.test_browse()
        self.assertEqual(snapshot(self.root), self.before)


class EncryptedData(Data):
    password = PASSWORD


class Recover(unittest.TestCase):
    password = None
    photo = "CameraRollDomain", "Media/DCIM/100APPLE/IMG_0001.PNG"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = temp.name
        self.out = os.path.join(temp.name, "out")
        self.count = 0
        self.files = {**make_backup.sample_files(), **make_backup.other_files()}
        self.open()

    def open(self, **changes):
        """Make a backup of self.files and open it."""
        self.count += 1
        self.path = os.path.join(self.temp, "b%d" % self.count)
        make_backup.build(self.path, self.files, self.password, **changes)
        self.backup = backups.Backup(self.path, self.password)
        self.addCleanup(self.backup.close)
        self.store = NotesStore(self.backup)
        self.addCleanup(self.store.close)

    def recovery(self, **options):
        return recover.Recovery(self.backup, self.store, Library(self.backup), self.out,
                                recover.Options(**options))

    def run_all(self, kinds=tuple(recover.KINDS), **options):
        result = self.recovery(**options).run(kinds)
        self.assertEqual(result["failed"], [])
        self.assertFalse(os.path.exists(os.path.join(self.out, ".iphone-recovering")))
        return sum(c["recovered"] for c in result["counts"].values())

    def names(self):
        return sorted(os.path.relpath(p, self.out).replace(os.sep, "/")
                      for p in glob.glob(os.path.join(self.out, "**"), recursive=True) if os.path.isfile(p))

    def read(self, name):
        with open(os.path.join(self.out, name), "rb") as f:
            return f.read()

    def test_second_run_does_nothing(self):
        seen = []
        watch = Progress(lambda p: seen.append((p.title, p.fraction, p.section_text())))
        plan = self.recovery().plan(recover.KINDS, watch)
        self.assertEqual(list(dict.fromkeys(t for t, _, _ in seen)), list(recover.KINDS.values()))
        self.assertEqual([f for _, f, _ in seen], sorted(f for _, f, _ in seen))
        texts = [t for _, _, t in seen]
        self.assertIn("Messages: reading 0 of 5", texts)
        self.assertIn("Notes: comparing 0 of 9", texts)
        self.assertFalse(os.path.exists(self.out))
        self.assertEqual(sum(k["new"] for k in plan["kinds"].values()), 16)
        seen.clear()
        self.recovery().run(recover.KINDS, watch)
        self.assertIn("Notes: recovering 9 of 9", [t for _, _, t in seen])
        names = self.names()
        for name in ("IMG_0001.PNG", "IMG_0001.MOV", "IMG_0001 edited.png", "Tune.m4a", "Attachments.html",
                     "Attachments files/Report.pdf", "Messages.html", "Messages files/pic.png",
                     "WhatsApp.html", "Contacts.csv", "Recovery report.txt"):
            self.assertIn(name, names)
        self.assertEqual(self.read("IMG_0001.PNG"), make_backup.PNG)
        self.assertIn(b"Messages%20files/pic.png", self.read("Messages.html"))
        self.assertEqual(os.stat(os.path.join(self.out, "IMG_0001.PNG")).st_mtime, 780000000 + 978307200)
        before = snapshot(self.out)
        self.open()             # a later backup without changes
        reads = []
        extract = self.backup.extract

        def watched(entry, target):
            if "sqlite" not in entry.path and ".db" not in entry.path:
                reads.append(entry.path)
            extract(entry, target)
        self.backup.extract = watched
        items = self.recovery()
        self.assertEqual(sum(k["new"] for k in items.plan(("photos", "videos", "voice-memos"))["kinds"].values()), 0)
        self.assertEqual(reads, [])
        del self.backup.extract
        self.assertEqual(self.run_all(), 0)
        after = snapshot(self.out)
        changed = {os.path.basename(p) for p in before if before[p] != after[p] and os.path.isfile(p)}
        self.assertLessEqual(changed, {".iphone-recovered.json", "Recovery report.txt"})
        self.assertEqual(self.names(), names)

    def test_changed_and_missing(self):
        self.run_all()
        os.remove(os.path.join(self.out, "Tune.m4a"))
        self.assertEqual(self.run_all(), 1)
        self.assertIn("Tune.m4a", self.names())
        # Only the time changed: nothing new is kept.
        self.open(modified={self.photo: 1760000000})
        self.run_all(["photos"])
        self.assertNotIn("IMG_0001 (2).PNG", self.names())
        self.assertEqual(self.run_all(["photos"]), 0)
        # A different photo under the same name goes beside the first.
        self.files[self.photo] = make_backup.PNG + b"new"
        self.open()
        self.assertEqual(self.run_all(["photos"]), 1)
        self.assertEqual(self.read("IMG_0001.PNG"), make_backup.PNG)
        self.assertEqual(self.read("IMG_0001 (2).PNG"), make_backup.PNG + b"new")
        self.assertEqual(self.run_all(["photos"]), 0)

    def test_changed_note_and_list_are_replaced_unless_altered(self):
        self.run_all()
        note = next(n for n in self.store.notes if n.title == "Attachments")
        page, before = "Attachments.html", self.names()
        note.modified += datetime.timedelta(days=1)
        self.assertEqual(self.run_all(["notes"]), 1)
        self.assertEqual(self.names(), before)
        with open(os.path.join(self.out, page), "ab") as f:
            f.write(b"mine")
        note.modified += datetime.timedelta(days=1)
        self.assertEqual(self.run_all(["notes"]), 1)
        self.assertTrue(self.read(page).endswith(b"mine"))
        self.assertIn("Attachments (2) files/Report.pdf", self.names())
        self.assertEqual(self.run_all(["notes"]), 0)
        self.open(modified={("HomeDomain", "Library/SMS/sms.db"): 1760000000})
        self.assertEqual(self.run_all(["messages"]), 1)
        self.assertNotIn("Messages (2).html", self.names())

    def test_lost_record(self):
        self.run_all(["photos", "voice-memos", "notes"])
        names = self.names()
        os.remove(os.path.join(self.out, ".iphone-recovered.json"))
        self.assertEqual(self.run_all(["photos", "voice-memos"]), 0)
        for damaged in ("", "[]", '{"items": {"x": 1}}',
                        '{"items": {"x y": {"stem": "../a", "parts": {"": {"state": 1, "files": [["../a", 1, 1]], "problems": []}}}}}'):
            with open(os.path.join(self.out, ".iphone-recovered.json"), "w") as f:
                f.write(damaged)
            self.assertEqual(self.run_all(["photos", "voice-memos"]), 0)
        self.assertEqual(self.names(), names)

    def test_many_files_with_one_name(self):
        for n in range(30):
            self.files["CameraRollDomain", "Media/DCIM/%dAPPLE/IMG_0001.JPG" % (200 + n)] = b"%03d" % n
        self.open(modified={k: 1750000000 + 60 * int(k[1][11:14]) for k in self.files if "APPLE/IMG_0001.JPG" in k[1]})
        self.assertEqual(self.run_all(["photos"]), 31)
        names = self.names()
        self.assertEqual({self.read(n) for n in names if n.endswith(".JPG")}, {b"%03d" % n for n in range(30)})
        os.remove(os.path.join(self.out, ".iphone-recovered.json"))
        self.assertEqual(self.run_all(["photos"]), 0)
        self.open(device="UDID-2", modified={
            k: 1750000000 + 60 * int(k[1][11:14]) for k in self.files if "APPLE/IMG_0001.JPG" in k[1]})
        self.assertEqual(self.run_all(["photos"]), 0)       # the same photos on a new phone
        self.assertEqual(self.names(), names)

    def test_resumes_after_interruption(self):
        extract, calls = self.backup.extract, []

        def failing(entry, target):
            if ".db" in entry.path or ".sqlite" in entry.path:
                return extract(entry, target)
            calls.append(entry)
            if len(calls) == 3:
                raise OSError(28, "No space left on device")
            extract(entry, target)
        self.backup.extract = failing
        with self.assertRaisesRegex(backups.BackupError, "Run it again"):
            self.recovery().run(["photos", "voice-memos"])
        self.backup.extract = extract
        self.assertEqual(self.names(), ["IMG_0001.MOV", "IMG_0001.PNG"])
        self.assertEqual(self.run_all(["photos", "voice-memos"]), 2)

    def test_options(self):
        self.run_all(["photos"], versions="original", live=False)
        self.assertEqual([n for n in self.names() if "IMG" in n], ["IMG_0001.PNG"])
        self.run_all(["photos"], versions="edited", live=False)     # adds, and deletes nothing
        self.assertEqual([n for n in self.names() if "IMG" in n], ["IMG_0001 edited.png", "IMG_0001.PNG"])
        self.assertEqual(self.run_all(["photos", "contacts"], since="2025-09-21"), 1)
        self.out += "2"
        self.run_all(["photos", "notes", "messages"], layout="type")
        self.assertIn("Photos/IMG_0001.PNG", self.names())
        self.assertIn("Notes/Attachments files/Report.pdf", self.names())
        self.assertIn("Messages/Messages files/pic.png", self.names())
        self.out += "3"
        self.run_all(["photos", "notes"], layout="month", note_format="markdown")
        self.assertIn("2025/2025-09/IMG_0001 edited.png", self.names())
        self.assertIn("2023/2023-07/Attachments.md", self.names())
        self.assertIn("Undated/Orphan body.md", self.names())
        self.assertEqual(self.run_all(["photos"], layout="together"), 0)    # stays where it is
        self.out += "4"
        self.assertEqual(self.run_all(["messages"], since="2025-01-01", until="2025-01-02"), 0)
        self.run_all(["messages"], since="2025-09-01", list_format="json")
        self.assertEqual(len(json.loads(self.read("Messages from 2025-09-01.json"))), 5)
        for bad in ({"since": "1 May"}, {"since": "2025-02-01", "until": "2025-01-01"}, {"layout": "x"}):
            with self.assertRaises(backups.BackupError):
                recover.Options(**bad)

    def test_conversation_page(self):
        self.files["HomeDomain", "Library/SMS/sms.db"], self.files["HomeDomain", "Library/SMS/sms.db-wal"] = (
            make_backup.database(os.path.join(self.temp, "x"), {
                "handle": [{"ROWID": 1, "id": "+15550100"}],
                "chat": [{"ROWID": 1, "chat_identifier": "+15550100"}, {"ROWID": 2, "chat_identifier": "+15550100"}],
                "chat_message_join": [{"chat_id": 1, "message_id": 1}, {"chat_id": 2, "message_id": 2}],
                "message": [
                    {"ROWID": 1, "date": 2 * 10**9, "text": "</script><img src=x onerror=alert(1)>{{title}}", "is_from_me": 0, "handle_id": 1},
                    {"ROWID": 2, "date": 10**9, "text": "first", "is_from_me": 1, "handle_id": 1}]}))
        self.open()
        self.run_all(["messages", "whatsapp", "contacts"], layout="type")
        self.assertIn("Contacts/Contacts.csv", self.names())
        page = self.read("Messages/Messages.html").decode()
        self.assertEqual(page.count("</script>"), 2)
        data = json.loads(page.split('type="application/json">')[1].split("</script>")[0])
        talk, = data["conversations"]        # SMS and iMessage with one person are together
        self.assertEqual([m[2] for m in talk["messages"]], ["first", "</script><img src=x onerror=alert(1)>{{title}}"])
        self.assertEqual([m[1] for m in talk["messages"]], [-1, 0])
        page = self.read("WhatsApp/WhatsApp.html").decode()
        self.assertIn('"WhatsApp%20files/x.png"', page)
        os.remove(os.path.join(self.out, "WhatsApp/WhatsApp files/x.png"))
        self.assertEqual(self.run_all(["whatsapp"], layout="type"), 2)     # the file and the page
        self.assertEqual(self.run_all(["whatsapp"], layout="type"), 0)
        self.run_all(["whatsapp"], layout="type", list_format="csv")
        self.assertIn("WhatsApp/WhatsApp.csv", self.names())
        self.assertIn("WhatsApp/WhatsApp.html", self.names())

    # Files with the same content

    pic = "MediaDomain", "Library/SMS/Attachments/ab/01/G/pic.png"

    def whatsapp_file(self):
        return next(k for k in self.files if k[1].endswith("a/b/x.png"))

    def test_same_content_is_stored_once(self):
        self.files[self.pic] = self.files[self.whatsapp_file()] = self.files[self.photo]
        self.open()
        result = self.recovery().run(list(recover.KINDS))
        self.assertEqual((result["shared"], result["shared_bytes"]), (2, 2 * len(self.files[self.photo])))
        self.assertEqual([n for n in self.names() if "Messages files" in n or "WhatsApp files" in n], [])
        photo = next(n for n in self.names() if n.startswith("IMG_0001.") and n.endswith("PNG"))
        for page in ("Messages.html", "WhatsApp.html"):
            self.assertIn('"%s"' % photo, self.read(page).decode())
        self.assertIn("Messages files/pic.png: %s" % photo, self.read("Recovery report.txt").decode())
        self.assertEqual(self.run_all(), 0)
        # The kept file is lost: both are recovered again, and one is kept.
        os.remove(os.path.join(self.out, photo))
        self.run_all()
        self.assertIn(photo, self.names())
        self.assertNotIn("Messages files/pic.png", self.names())
        self.assertEqual(self.run_all(), 0)
        # An attachment that changes gets a file of its own.
        self.files[self.pic] = b"different"
        self.open()
        self.run_all()
        self.assertEqual(self.read("Messages files/pic.png"), b"different")
        self.assertEqual(self.read(photo), self.files[self.photo])

    def test_same_content_in_an_existing_folder(self):
        self.files[self.pic] = self.files[self.photo]
        self.open()
        self.run_all(["messages"], list_format="csv")
        self.run_all(["messages"], layout="type")
        self.assertIn("Messages files/pic.png", self.names())
        self.run_all(["photos"], layout="type")         # does not change the messages' files
        self.assertIn("Messages files/pic.png", self.names())
        self.assertIn(b"Messages files/pic.png", self.read("Messages.csv"))
        self.run_all(["messages"])
        self.assertNotIn("Messages files/pic.png", self.names())
        for name in ("Messages.csv", "Messages.html"):
            self.assertIn(b"Photos/IMG_0001.PNG", self.read(name))
        self.assertEqual(self.run_all(["messages"]), 0)

    def test_same_size_is_not_enough(self):
        self.files[self.pic] = self.files[self.photo][:-1] + b"?"
        self.open()
        self.run_all()
        self.assertEqual(self.read("Messages files/pic.png"), self.files[self.pic])

    def test_shared_files_are_not_removed_from_other_lists(self):
        self.files[self.pic] = self.files[self.photo]
        self.open()
        self.run_all(["messages"], since="2001-01-01")
        self.run_all()
        page = next(n for n in self.names() if n.startswith("Messages from"))
        self.assertIn(b"Messages%20files/pic.png", self.read(page))
        self.assertIn("Messages files/pic.png", self.names())

    def test_interrupted_while_storing_once(self):
        self.files[self.pic] = self.files[self.photo]
        self.open()
        self.run_all(["messages"])
        with mock.patch.object(recover.chat, "write", side_effect=OSError("full")):
            with self.assertRaises(backups.BackupError):
                self.recovery().run(list(recover.KINDS))
        self.assertIn(b"Messages%20files/pic.png", self.read("Messages.html"))
        self.assertIn("Messages files/pic.png", self.names())       # still linked to
        self.run_all()
        self.assertNotIn("Messages files/pic.png", self.names())
        self.assertIn(b"IMG_0001.PNG", self.read("Messages.html"))
        self.assertEqual(self.run_all(), 0)

    def test_jpeg_copies(self):
        heic = "Media/DCIM/100APPLE/IMG_0009.HEIC"
        self.files["CameraRollDomain", heic] = b"\0\0\0\x18ftypheic picture"

        def convert(source, target):
            with open(target, "wb") as f:
                f.write(b"jpeg")
            return True
        for owner, name, fake in ((recover, "can_convert", lambda: True), (pdf, "to_jpeg", convert)):
            self.addCleanup(setattr, owner, name, getattr(owner, name))
            setattr(owner, name, fake)
        self.open()
        self.run_all(["photos"], jpeg=True)
        self.assertEqual(self.read("IMG_0009.HEIC.jpg"), b"jpeg")
        self.assertIn("IMG_0009.HEIC", self.names())
        self.assertEqual(self.run_all(["photos"], jpeg=True), 0)

    def test_another_phone_and_size_check(self):
        self.run_all(["photos"])
        self.files[self.photo] = make_backup.PNG + b"other phone"
        self.open(device="UDID-2")
        self.assertEqual(self.run_all(["photos"]), 1)
        self.assertEqual(self.read("IMG_0001.PNG"), make_backup.PNG)
        self.assertEqual(self.read("IMG_0001 (2).PNG"), make_backup.PNG + b"other phone")
        file_id = self.backup.find(*self.photo).file_id
        if not self.password:
            with open(os.path.join(self.path, file_id[:2], file_id), "wb") as f:
                f.write(b"short")
            self.out += "2"
            result = self.recovery().run(["photos"])
            self.assertIn("is 5 bytes, but the backup's index says", result["problems"][0][1])

    def test_inside_backup_is_refused(self):
        self.out = os.path.join(self.path, "x")
        with self.assertRaises(backups.BackupError):
            self.recovery()


class RecoverEncrypted(Recover):
    password = PASSWORD


class ProgressEstimate(unittest.TestCase):
    def test_time_left(self):
        now = [0]
        progress = Progress(clock=lambda: now[0])
        self.assertEqual(progress.section_text(), "Preparing")
        progress.expect({"a": 1, "b": 3})
        progress.begin("a", "Photos", "comparing")
        self.assertIsNone(progress.seconds_left())
        now[0] = 10
        progress.step(0.5, 1500, 3000)
        self.assertEqual(progress.section_text(), "Photos: comparing 1,500 of 3,000")
        self.assertEqual(progress.seconds_left(), 70)       # half a unit took 10 s; 3.5 remain
        self.assertEqual(progress.overall_text(), "12% overall, about 1 minute left")
        progress.begin("b", "Notes")
        progress.revise("b", 30)
        progress.step(0.1)
        self.assertEqual(progress.fraction, 0.25)           # does not go back
        progress.step(1)
        self.assertEqual((progress.fraction, progress.seconds_left()), (1, 0))


class BackupFolder(unittest.TestCase):
    def test_goes_into_backup(self):
        self.addCleanup(os.chdir, os.getcwd())
        with tempfile.TemporaryDirectory() as temp:
            temp = os.path.realpath(temp)
            device = os.path.join(temp, "elsewhere", "device")
            make_backup.build(device, {})
            home = os.path.join(temp, "home")
            os.mkdir(home)
            self.assertEqual(backups.enter(home), home)
            for target in (device, os.path.dirname(device)):
                link = os.path.join(home, "BACKUP")
                os.symlink(target, link)
                self.assertEqual(backups.enter(home), link)
                self.assertEqual(len(backups.find_backups(link)), 1)
                os.chdir(home)
                self.assertEqual(os.path.realpath(backups.default_root()), target)
                os.chdir(temp)
                os.remove(link)
            other = os.path.join(temp, "other")
            os.makedirs(os.path.join(other, "Backup", "MobileSync"))
            os.symlink(os.path.dirname(device), os.path.join(other, "Backup", "MobileSync", "x"))
            self.assertEqual(backups.enter(other), os.path.join(other, "Backup", "MobileSync", "x"))
            os.symlink("nowhere", os.path.join(home, "BACKUP"))
            with self.assertRaisesRegex(backups.BackupError, "link to nowhere"):
                backups.find_backups(backups.enter(home))
            os.chdir(os.path.dirname(device))
            self.assertEqual(backups.default_root(), os.path.dirname(device))
            os.chdir(temp)
            self.assertEqual(backups.enter(device), device)
            self.assertEqual(backups.default_root(), backups.DEFAULT_ROOT)


class NoOtherData(unittest.TestCase):
    def test_absent_and_damaged(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, "device")
            make_backup.build(path, {("HomeDomain", "Library/SMS/sms.db"): b"not a database" * 100})
            backup = backups.Backup(path)
            self.addCleanup(backup.close)
            library = Library(backup)
            self.assertEqual([k["key"] for k in library.kinds() if k["present"]], ["messages", "apps"])
            self.assertIn("could not be read", library.table("messages").warnings[0])
            self.assertEqual(library.table("calls").warnings, ["Not in this backup."])


class PlainOldColumns(Plain):
    era = "old"


class Encrypted(Plain):
    password = PASSWORD

    def test_wrong_password(self):
        with self.assertRaises(backups.WrongPassword):
            backups.Backup(self.path, "nope")
        with self.assertRaises(backups.PasswordRequired):
            backups.Backup(self.path)

    def test_temporary_files_are_removed(self):
        extra = backups.Backup(self.path, self.password)
        temp = extra._temp
        self.assertTrue(os.path.isdir(temp))
        extra.close()
        self.assertFalse(os.path.exists(temp))


class Names(unittest.TestCase):
    def test_safe_name(self):
        for text in ("", "...", "/", "a" * 500, "\U0001F600" * 200, "x\ny\0z", "..", None):
            name = export.safe_name(text)
            self.assertTrue(name and len(name.encode()) <= 180)
            self.assertFalse(set(name) & set("/\0\n") or name.startswith("."))


class Drawings(unittest.TestCase):
    def test_against_pencilkit(self):
        for name in ("case04-pressure-ramp", "case06-inks"):
            base = os.path.join(HERE, "fixtures", name)
            with open(base + ".pkdrawing", "rb") as f:
                data = f.read()
            with open(base + ".truth.json") as f:
                truth = json.load(f)["strokes"]
            for blob in (data, make_backup.gzip.compress(data)):
                found = drawing.strokes(blob)
                self.assertEqual(
                    [s.points for s in found],
                    [[(p["x"], p["y"], p["w"]) for p in t["controlPoints"]] for t in truth])
                self.assertEqual([s.colour for s in found], [
                    "#%02x%02x%02x" % tuple(int(t["color"][c] * 255) for c in "rgb") for t in truth])

    def test_damaged_drawings(self):
        for data in (make_backup.pencilkit_drawing(), make_backup.gzip.decompress(make_backup.older_drawing())):
            for i in range(len(data)):
                for bad in (data[:i], data[:i] + bytes([data[i] ^ 0xFF]) + data[i + 1:]):
                    try:
                        ElementTree.fromstring(drawing.to_svg(bad))
                    except drawing.DrawingError:
                        pass


class Damage(unittest.TestCase):
    def test_truncated_and_altered_bodies(self):
        import gzip
        raw = gzip.decompress(make_backup.body(("Hello\n", make_backup.style(0)), ("x" * 50,)))
        for i in range(len(raw)):
            for bad in (raw[:i], raw[:i] + bytes([raw[i] ^ 0xFF]) + raw[i + 1:]):
                try:
                    render.Html(None, None).blocks(body.decode(gzip.compress(bad)))
                except body.BodyError:
                    pass


class Server(WithBackup):
    password = PASSWORD

    def test_api(self):
        app = server.App()
        http_server = ThreadingHTTPServer(("127.0.0.1", 0), server._handler(app))
        http_server.daemon_threads = True
        threading.Thread(target=http_server.serve_forever).start()
        self.addCleanup(http_server.server_close)
        self.addCleanup(http_server.shutdown)
        self.addCleanup(app.close)
        port = http_server.server_port

        def call(name, request, token=app.token, host=None):
            connection = http.client.HTTPConnection("127.0.0.1", port)
            connection.request("POST", "/api/" + name, json.dumps(request),
                               {"X-Token": token, "Host": host or "127.0.0.1:%d" % port})
            reply = connection.getresponse()
            result = reply.status, json.loads(reply.read())
            connection.close()
            return result

        self.assertEqual(call("backups", {}, token="wrong")[0], 403)
        self.assertEqual(call("backups", {}, host="evil.example")[0], 403)
        self.assertEqual(len(call("backups", {"path": self.root})[1]["backups"]), 1)
        self.assertEqual(call("open", {"path": self.path})[1]["type"], "PasswordRequired")
        self.assertEqual(call("open", {"path": self.path, "password": "x"})[1]["type"], "WrongPassword")
        opened = call("open", {"path": self.path, "password": PASSWORD})[1]
        self.assertEqual(len(opened["notes"]), 13)
        note = next(n for n in opened["notes"] if n["title"] == "Attachments")
        self.assertIn("[Photo #1.png]", call("preview", {"key": note["key"]})[1]["html"])
        with tempfile.TemporaryDirectory() as out:
            done = call("export", {"keys": [note["key"]], "destination": out, "format": "html"})[1]
            self.assertEqual(done["exported"], 1)
            done = call("dump", {"what": "list", "kind": "messages", "search": "hello", "format": "csv",
                                 "destination": out})[1]
            self.assertEqual(done["exported"], 1)
        listed = call("backups", {"path": os.path.dirname(self.root), "exact": True})[1]
        self.assertEqual((listed["backups"], listed["folders"]), ([], [self.root]))
        self.assertTrue(all(k["present"] for k in opened["kinds"]))
        with tempfile.TemporaryDirectory() as out:
            wanted = {"destination": os.path.join(out, "r"), "options": {"layout": "type"}}
            self.assertEqual(call("plan", wanted)[1]["kinds"]["photos"]["new"], 1)
            done = call("recover", dict(wanted, kinds=["photos"]))[1]
            self.assertEqual(done["counts"], {"photos": {"recovered": 1, "unchanged": 0}})
        self.assertEqual(call("count", {"kind": "messages"})[1]["count"], 5)
        table = call("table", {"kind": "messages", "sort": 0, "down": True})[1]
        self.assertEqual((table["total"], table["rows"][0][5]), (5, "Deleted one"))
        row = call("row", {"kind": "messages", "row": 2})[1]
        self.assertEqual([bool(f["id"]) for f in row["files"]], [True, False])
        self.assertEqual(call("inspect", {"id": row["files"][0]["id"]})[1]["type"], "image/png")
        self.assertEqual(call("inspect", {"id": "../../etc/passwd"})[1]["type"], "BackupError")
        connection = http.client.HTTPConnection("127.0.0.1", port)
        for token, status in (("wrong", 403), (app.token, 200)):
            connection.request("POST", "/api/content", json.dumps({"id": row["files"][0]["id"]}), {"X-Token": token})
            reply = connection.getresponse()
            self.assertEqual((reply.status, reply.read() == make_backup.PNG + b"message"), (status, status == 200))
        connection.close()


class CommandLine(WithBackup):
    password = PASSWORD

    def run_cli(self, *args, password=PASSWORD):
        done = subprocess.run([sys.executable, "-m", "iphone_extract"] + list(args),
                              input=(password + "\n").encode("utf-8"), cwd=os.path.dirname(HERE),
                              env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1"),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return done.returncode, done.stdout.decode("utf-8"), done.stderr.decode("utf-8")

    def test_backups(self):
        status, out, _ = self.run_cli("backups", self.root, "--json")
        self.assertEqual((status, json.loads(out)[0]["path"]), (0, self.path))

    def test_list(self):
        status, out, err = self.run_cli("list", self.root, "--password-stdin", "--folder", "WORK")
        self.assertEqual(status, 0)
        self.assertRegex(out, r"n12 .*Private thoughts  \[iCloud / Work\]  \(locked\)")
        self.assertNotIn("Old style", out)
        _, out, _ = self.run_cli("list", self.path, "--password-stdin", "--json", "--search", "shop")
        self.assertEqual([n["id"] for n in json.loads(out)], ["n10"])

    def test_export(self):
        with tempfile.TemporaryDirectory() as temp:
            args = ["export", self.path, "--password-stdin", "-o", temp, "-f", "markdown"]
            status, out, _ = self.run_cli(*args, "--note", "n10")
            self.assertEqual(status, 0)
            self.assertTrue(os.path.isdir(os.path.join(out.strip(), "iCloud", "Work")))
        with tempfile.TemporaryDirectory() as temp:
            status, _, err = self.run_cli("export", self.path, "--password-stdin", "-o", temp)
            self.assertEqual(status, 3)
            self.assertIn("Locked note", err)

    def test_data_and_dump(self):
        status, out, _ = self.run_cli("data", self.path, "--password-stdin")
        self.assertEqual(status, 0)
        self.assertRegex(out, r"messages +5")
        with tempfile.TemporaryDirectory() as temp:
            args = ["dump", self.path, "--password-stdin", "-o", temp]
            status, out, _ = self.run_cli(*args, "--kind", "contacts", "--kind", "calls", "-f", "json")
            self.assertEqual((status, sorted(os.listdir(out.strip()))),
                             (0, ["Calls.json", "Contacts.json", "Export report.txt"]))
        with tempfile.TemporaryDirectory() as temp:
            args = ["dump", self.path, "--password-stdin", "-o", temp, "--kind", "files"]
            self.assertEqual(self.run_cli(*args, "--domain", "CameraRollDomain", "--path", "Media/DCIM/")[0], 0)
            self.assertEqual(self.run_cli(*args, "--path", "Media")[0], 1)

    def test_recover(self):
        with tempfile.TemporaryDirectory() as temp:
            out = os.path.join(temp, "out")
            args = ["recover", self.path, "--password-stdin", "-o", out]
            status, shown, _ = self.run_cli(*args, "--dry-run")
            self.assertEqual((status, os.path.exists(out)), (0, False))
            self.assertRegex(shown, r"notes +9 to recover")
            self.assertEqual(self.run_cli(*args, "--kind", "photos", "--kind", "contacts")[0], 0)
            self.assertEqual(self.run_cli(*args)[0], 3)
            self.assertIn("Photos: 0 recovered, 1 already recovered", self.run_cli(*args)[2])

    def test_debug(self):
        with tempfile.TemporaryDirectory() as temp:
            target = os.path.join(temp, "d.zip")
            args = ["debug", self.path, "--password-stdin", "-o", target]
            status, out, _ = self.run_cli(*args)
            self.assertEqual(status, 0)
            self.assertIn("com.apple.drawing.2: the drawing is empty in the backup", out)
            self.assertIn("starts 6472773f756e6b6e", out)
            with zipfile.ZipFile(target) as archive:
                report = json.loads(archive.read("report.json"))
                everything = b"".join(map(archive.read, archive.namelist()))
                notes = {n["id"]: n for n in report["notes"]}
                self.assertEqual(sorted(notes), ["n11", "n13", "n14", "n15", "n20"])
                bad = notes["n20"]["attachments"][2]["record"][0]
                blob = next(v for v in bad.values() if isinstance(v, dict))
                self.assertEqual(archive.read(blob["file"]), b"drw?unknown")
                preview = notes["n11"]["attachments"][0]
                self.assertIn(b"large preview", [archive.read(f["file"]) for f in preview["files"]])
            self.assertNotIn(b"private", everything)
            self.assertNotIn(b"pears", everything)
            self.assertEqual(self.run_cli(*args)[0], 1)     # does not overwrite
            self.assertEqual(self.run_cli("debug", self.path, "--password-stdin", "--note", "n10",
                                          "-o", target + "2")[0], 0)
            self.assertFalse(os.path.exists(target + "2"))

    def test_errors(self):
        for args, password, message in (
                (["list", self.path], PASSWORD, "--password-stdin"),
                (["list", self.path, "--password-stdin"], "wrong", "not correct"),
                (["list", self.path, "--password-stdin", "--note", "n999"], PASSWORD, "No such note"),
                (["list", os.path.join(self.root, "none")], PASSWORD, "No such folder")):
            status, out, err = self.run_cli(*args, password=password)
            self.assertEqual((status, out), (1, ""))
            self.assertIn(message, err)
            self.assertNotIn("Traceback", err)


if __name__ == "__main__":
    unittest.main()
