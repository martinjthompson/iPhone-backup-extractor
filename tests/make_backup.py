#!/usr/bin/env python3
"""Make a synthetic iPhone backup with sample notes and other data.

Usage: uv run python tests/make_backup.py FOLDER [PASSWORD]
"""

import datetime
import gzip
import hashlib
import os
import plistlib
import sqlite3
import struct
import sys
import tempfile
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aes_encrypt

GROUP = "AppDomainGroup-group.com.apple.notes"
CLASS = 3


# Protobuf encoding

def varint(n):
    n &= (1 << 64) - 1
    out = bytearray()
    while True:
        out.append((n & 0x7F) | (0x80 if n > 0x7F else 0))
        n >>= 7
        if not n:
            return bytes(out)


def pb(*fields):
    """Message from (number, value) pairs: int, float, str or bytes."""
    out = b""
    for number, value in fields:
        if isinstance(value, int):
            out += varint(number << 3) + varint(value)
        elif isinstance(value, float):
            out += varint(number << 3 | 5) + struct.pack("<f", value)
        else:
            value = value.encode("utf-8") if isinstance(value, str) else value
            out += varint(number << 3 | 2) + varint(len(value)) + value
    return out


def style(kind=None, indent=0, done=None, quote=0):
    fields = [(1, kind)] if kind is not None else []
    if indent:
        fields.append((4, indent))
    if done is not None:
        fields.append((5, pb((1, b"u" * 16), (2, done))))
    if quote:
        fields.append((8, quote))
    return (2, pb(*fields))


def attached(identifier, uti):
    return ("\ufffc", (12, pb((1, identifier), (2, uti))))


def note(*runs):
    """Note message from (text, field, field...) runs."""
    text = "".join(r[0] for r in runs)
    return pb((2, text), *[(5, pb((1, len(r[0].encode("utf-16-le")) // 2), *r[1:])) for r in runs])


def body(*runs):
    return gzip.compress(pb((2, pb((2, 0), (3, note(*runs))))))


def mergeable(objects, keys=(), types=(), uuids=()):
    data = pb(*[(3, o) for o in objects], *[(4, k) for k in keys],
              *[(5, t) for t in types], *[(6, u) for u in uuids])
    return zlib.compress(pb((2, pb((2, 0), (3, data)))))


def table(rows):
    """ICTable data for a rectangular list of lists of strings."""
    objects = []
    uuids = [bytes([i + 1]) * 16 for i in range(len(rows) + len(rows[0]))]

    def add(o):
        objects.append(o)
        return len(objects) - 1

    def ref(i):
        return pb((6, i))

    ids = [add(pb((13, pb((1, 1), (3, pb((1, 0), (2, pb((2, i))))))))) for i in range(len(uuids))]

    def ordered(indices):
        array = pb((1, note(("x",))), *[(2, pb((1, n), (2, uuids[i]))) for n, i in enumerate(indices)])
        same = pb(*[(1, pb((1, ref(ids[i])), (2, ref(ids[i])))) for i in indices])
        return add(pb((16, pb((1, pb((1, array), (2, same))), (2, same)))))

    row_ids = range(len(rows))
    column_ids = range(len(rows), len(uuids))
    r, c = ordered(row_ids), ordered(column_ids)
    columns = []
    for x, column in enumerate(column_ids):
        cells = [(1, pb((1, ref(ids[y])), (2, ref(add(pb((10, note((rows[y][x],)))))))))
                 for y in row_ids]
        columns.append((1, pb((1, ref(ids[column])), (2, ref(add(pb((6, pb(*cells)))))))))
    cell_columns = add(pb((6, pb(*columns))))
    add(pb((13, pb((1, 0), *[(3, pb((1, k), (2, ref(o))))
                             for k, o in ((1, r), (2, c), (3, cell_columns))]))))
    return mergeable(objects, ["identity", "crRows", "crColumns", "cellColumns"],
                     ["com.apple.notes.ICTable", "com.apple.CRDT.NSUUID"], uuids)


def gallery(children):
    objects = []
    for order, child in children:
        objects += [pb((13, pb((1, 0), (3, pb((1, 0), (2, pb((4, child)))))))),
                    pb((9, pb((1, pb((1, 1), (2, order))))))]
    return mergeable(objects, ["identity"], ["x"])


def older_drawing():
    """Two strokes in the pre-PencilKit encoding, the second hidden."""
    points = b"".join(struct.pack("<3f5H2B", 0.0, x, x / 2, 20, 1000, 0, 500, 0, 0, 255)
                      for x in (10.0, 20.0, 30.0))
    ink = pb((1, pb((1, 1.0), (2, 0.0), (3, 0.0), (4, 1.0))), (2, "com.apple.ink.pen"))
    move = pb((1, 1.0), (2, 0.0), (3, 0.0), (4, 1.0), (5, 100.0), (6, 0.0))
    strokes = [(5, pb((3, 0), (4, 3), (5, points), (9, hidden), (10, move))) for hidden in (0, 1)]
    return gzip.compress(pb((2, pb((2, 0), (3, pb((1, 1), (4, ink), *strokes))))))


def pencilkit_drawing():
    """Three strokes written by PencilKit."""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures",
                           "case06-inks.pkdrawing"), "rb") as f:
        return f.read()


PNG = (b"\x89PNG\r\n\x1a\n" + b"".join(
    struct.pack(">L", len(d)) + k + d + struct.pack(">L", zlib.crc32(k + d)) for k, d in (
        (b"IHDR", struct.pack(">LLBBBBB", 60, 40, 8, 2, 0, 0, 0)),
        (b"IDAT", zlib.compress((b"\0" + b"\x30\x80\xd0" * 60) * 40)), (b"IEND", b""))))


def database(path, tables):
    """SQLite file from {table: [row dict, ...]}, left with its content in the WAL."""
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA wal_autocheckpoint=0")
    for name, rows in tables.items():
        columns = list(dict.fromkeys(c for r in rows for c in r))
        db.execute("CREATE TABLE %s (%s)" % (name, ", ".join(columns)))
        for row in rows:
            db.execute("INSERT INTO %s (%s) VALUES (%s)" % (
                name, ", ".join(row), ", ".join("?" * len(row))), list(row.values()))
    db.commit()
    with open(path, "rb") as f, open(path + "-wal", "rb") as w:
        result = f.read(), w.read()
    db.close()
    return result


def sample_files(era="new"):
    """{(domain, path): content}. `era` picks the column names of iOS 17+ or iOS 13."""
    new = era == "new"
    account = "ZACCOUNT7" if new else "ZACCOUNT3"
    created = "ZCREATIONDATE3" if new else "ZCREATIONDATE1"
    base = "Accounts/ACC-1/"
    generation = "1_GEN/" if new else ""
    objects = [
        {"Z_PK": 1, "Z_ENT": 14, "ZNAME": "iCloud", "ZIDENTIFIER": "ACC-1"},
        {"Z_PK": 2, "Z_ENT": 15, "ZTITLE2": "Work", "ZOWNER": 1, "ZIDENTIFIER": "F1"},
        {"Z_PK": 3, "Z_ENT": 15, "ZTITLE2": "Plans/2024", "ZPARENT": 2, "ZOWNER": 1, "ZIDENTIFIER": "F2"},
    ]
    datas = []

    def add_note(pk, title, data, folder=2, **extra):
        objects.append(dict({"Z_PK": pk, "Z_ENT": 12, "ZTITLE1": title, "ZFOLDER": folder,
                             account: 1, created: 700000000.0 + pk,
                             "ZMODIFICATIONDATE1": 710000000.0 + pk,
                             "ZISPASSWORDPROTECTED": 0, "ZMARKEDFORDELETION": 0}, **extra))
        if data is not False:
            datas.append({"Z_PK": pk, "ZNOTE": pk, "ZDATA": data})

    add_note(10, "Shopping \U0001F6D2 list", body(
        ("Shopping \U0001F6D2 list\n", style(0)),
        ("Buy ",), ("\U0001F34E apples", (5, 1)), (" & <pears>\n",),
        ("Milk\n", style(103, done=1)), ("Eggs\n", style(103, done=0)),
        ("One\n", style(102)), ("Nested\n", style(102, indent=1)), ("Two\n", style(102)),
        ("site", (9, "https://example.org/a?b=1&c=2")), (" and ",), ("bad\n", (9, "javascript:alert(1)")),
        ("x = 1\n", style(4)), ("y = 2\n", style(4)),
        ("Quoted", style(3, quote=1))), ZISPINNED=1)
    add_note(11, "Attachments", body(
        ("Attachments\n", style(0)), attached("ATT-IMG", "public.png"), ("\n",),
        attached("ATT-TAB", "com.apple.notes.table"), ("\n",),
        attached("ATT-URL", "public.url"), ("\n",),
        attached("ATT-TAG", "com.apple.notes.inlinetextattachment.hashtag"), ("\n",),
        attached("ATT-DRAW", "com.apple.paper"), ("\n",),
        attached("ATT-GAL", "com.apple.notes.gallery"), ("\n",),
        attached("ATT-PDF", "com.adobe.pdf"), ("\n",),
        attached("ATT-PREVIEW", "public.jpeg"), ("\n",),
        attached("ATT-PKG", "com.apple.rtfd"), ("\n",),
        attached("ATT-GONE", "public.jpeg")), folder=3)
    add_note(12, "Private thoughts", b"\x01\x02\x03 not gzip", ZISPASSWORDPROTECTED=1)
    add_note(13, "Never downloaded", None)
    add_note(14, "No data row", False)
    add_note(15, "Corrupt", b"\x1f\x8b garbage")
    add_note(16, "A/B: \"same\" title", body(("First",)))
    add_note(17, "a/b: \"SAME\" title", body(("Second",)))
    add_note(18, "../../escape", body(("Path test",)), ZMARKEDFORDELETION=1)
    add_note(19, None, body(("\nTitle from body\nmore",)), folder=None)
    add_note(20, "Drawings without images", body(
        attached("DRAW-NEW", "com.apple.drawing.2"), ("\n",),
        attached("DRAW-OLD", "com.apple.drawing"), ("\n",),
        attached("DRAW-BAD", "com.apple.drawing.2"), ("\n",),
        attached("DRAW-NONE", "com.apple.drawing.2")), folder=5, **{account: 4})
    objects += [{"Z_PK": 4, "Z_ENT": 14, "ZNAME": "On My iPhone", "ZIDENTIFIER": "LocalAccount"},
                {"Z_PK": 5, "Z_ENT": 15, "ZTITLE2": "Notes", "ZOWNER": 4, "ZIDENTIFIER": "F3"}]
    datas.append({"Z_PK": 99, "ZNOTE": 9999, "ZDATA": body(("Orphan body",))})

    merged = "ZMERGEABLEDATA1" if new else "ZMERGEABLEDATA"
    objects += [
        {"Z_PK": 50, "ZIDENTIFIER": "DRAW-NEW", "ZTYPEUTI": "com.apple.drawing.2", merged: pencilkit_drawing()},
        {"Z_PK": 51, "ZIDENTIFIER": "DRAW-OLD", "ZTYPEUTI": "com.apple.drawing", merged: older_drawing()},
        {"Z_PK": 53, "ZIDENTIFIER": "DRAW-NONE", "ZTYPEUTI": "com.apple.drawing.2",
         "ZSIZEWIDTH": 0.0, "ZSIZEHEIGHT": 0.0,
         "ZSERVERRECORDDATA": b"private"},
        {"Z_PK": 52, "ZIDENTIFIER": "DRAW-BAD", "ZTYPEUTI": "com.apple.drawing.2", merged: b"drw?unknown"},
    ]
    media = {"ZGENERATION1": "1_GEN"} if new else {}
    objects += [
        {"Z_PK": 30, "ZIDENTIFIER": "ATT-IMG", "ZTYPEUTI": "public.png", "ZMEDIA": 40},
        dict({"Z_PK": 40, "ZIDENTIFIER": "MED-IMG", "ZFILENAME": "Photo #1.png"}, **media),
        {"Z_PK": 31, "ZIDENTIFIER": "ATT-TAB", "ZTYPEUTI": "com.apple.notes.table",
         merged: table([["a|b", "c"], ["d", "e & f"], ["g", "h"]])},
        {"Z_PK": 32, "ZIDENTIFIER": "ATT-URL", "ZTYPEUTI": "public.url", "ZURLSTRING": "https://example.com/"},
        {"Z_PK": 33, "ZIDENTIFIER": "ATT-TAG", "ZALTTEXT": "#tag", "ZTYPEUTI1":
         "com.apple.notes.inlinetextattachment.hashtag"},
        {"Z_PK": 34, "ZIDENTIFIER": "ATT-DRAW", "ZTYPEUTI": "com.apple.paper"},
        {"Z_PK": 35, "ZIDENTIFIER": "ATT-GAL", "ZTYPEUTI": "com.apple.notes.gallery",
         merged: gallery([(2, "ATT-P2"), (1, "ATT-P1")])},
        {"Z_PK": 36, "ZIDENTIFIER": "ATT-P1", "ZTYPEUTI": "public.jpeg", "ZMEDIA": 41},
        {"Z_PK": 41, "ZIDENTIFIER": "MED-P1", "ZFILENAME": "page1.jpg"},
        {"Z_PK": 37, "ZIDENTIFIER": "ATT-P2", "ZTYPEUTI": "public.jpeg", "ZMEDIA": 42},
        {"Z_PK": 42, "ZIDENTIFIER": "MED-P2", "ZFILENAME": "page2.jpg"},
        {"Z_PK": 38, "ZIDENTIFIER": "ATT-PDF", "ZTYPEUTI": "com.adobe.pdf", "ZMEDIA": 43},
        {"Z_PK": 43, "ZIDENTIFIER": "MED-PDF", "ZFILENAME": "Report.pdf"},
        {"Z_PK": 39, "ZIDENTIFIER": "ATT-PREVIEW", "ZTYPEUTI": "public.jpeg", "ZMEDIA": 44},
        {"Z_PK": 44, "ZIDENTIFIER": "MED-LOST", "ZFILENAME": "lost.jpg"},
        {"Z_PK": 45, "ZIDENTIFIER": "ATT-PKG", "ZTYPEUTI": "com.apple.rtfd", "ZMEDIA": 46},
        {"Z_PK": 46, "ZIDENTIFIER": "MED-PKG", "ZFILENAME": "Doc.rtfd"},
    ]
    files = {
        (GROUP, base + "Media/MED-IMG/" + generation + "Photo #1.png"): PNG,
        (GROUP, base + "FallbackImages/ATT-DRAW" + ("/1_GEN/FallbackImage.png" if new else ".png")): PNG,
        (GROUP, base + "Media/MED-P1/page1.jpg"): b"page one",
        (GROUP, base + "Media/MED-P2/page2.jpg"): b"page two",
        (GROUP, base + "Media/MED-PDF/Report.pdf"): b"%PDF-1.4 sample",
        (GROUP, base + "Previews/ATT-PREVIEW-1-10x10-0.png"): b"small",
        (GROUP, base + "Previews/ATT-PREVIEW-1-600x400-0.png"): b"large preview",
        (GROUP, base + "Media/MED-PKG/Doc.rtfd/TXT.rtf"): b"{\\rtf1 hi}",
        (GROUP, base + "Media/MED-PKG/Doc.rtfd/img/a.png"): PNG,
    }
    with tempfile.TemporaryDirectory() as temp:
        db, wal = database(os.path.join(temp, "a"), {
            "ZICCLOUDSYNCINGOBJECT": objects, "ZICNOTEDATA": datas,
            "Z_PRIMARYKEY": [{"Z_ENT": 12, "Z_NAME": "ICNote"}]})
        files[GROUP, "NoteStore.sqlite"], files[GROUP, "NoteStore.sqlite-wal"] = db, wal
        db, wal = database(os.path.join(temp, "b"), {
            "ZACCOUNT": [{"Z_PK": 1, "ZNAME": "Gmail"}],
            "ZSTORE": [{"Z_PK": 1, "ZNAME": "Notes", "ZACCOUNT": 1}],
            "ZNOTE": [{"Z_PK": 1, "ZTITLE": "Old style", "ZCREATIONDATE": 400000000.0,
                       "ZMODIFICATIONDATE": 400000100.0, "ZBODY": 1, "ZSTORE": 1}],
            "ZNOTEBODY": [{"Z_PK": 1, "ZCONTENT": "Old style<div>line &amp; two</div><script>alert(1)</script>"}]})
        legacy = "Library/Notes/notes.sqlite"
        files["HomeDomain", legacy], files["HomeDomain", legacy + "-wal"] = db, wal
    return files


def attributed(text):
    """An archived attributed string laid out as Messages stores it."""
    data = text.encode("utf-8")
    size = bytes([len(data)]) if len(data) < 0x80 else b"\x81" + struct.pack("<H", len(data))
    return (b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00\x84\x84\x08NSObject"
            b"\x00\x85\x92\x84\x84\x84\x08NSString\x01\x94\x84\x01+" + size + data + b"\x86\x84\x02iI\x01")


def other_files():
    """Databases and files of the other kinds of data."""
    day = 86400
    t = 780000000               # 2025-09-19 UTC, in seconds from 2001
    files = {}

    def put(domain, path, tables):
        with tempfile.TemporaryDirectory() as temp:
            files[domain, path], files[domain, path + "-wal"] = database(os.path.join(temp, "d"), tables)

    put("HomeDomain", "Library/AddressBook/AddressBook.sqlitedb", {
        "ABPerson": [
            {"ROWID": 1, "First": "Ada", "Last": "Lovelace", "Organization": "Engines Ltd",
             "Birthday": str(-97 * 365.25 * day), "CreationDate": t, "ModificationDate": t},
            {"ROWID": 2, "First": None, "Last": None, "Organization": "Dentist"}],
        "ABMultiValueLabel": [{"value": "_$!<Mobile>!$_"}, {"value": "work"}],
        "ABMultiValue": [
            {"UID": 1, "record_id": 1, "property": 3, "label": 1, "value": "07700 900123"},
            {"UID": 2, "record_id": 1, "property": 4, "label": 2, "value": "Ada@example.com"},
            {"UID": 3, "record_id": 1, "property": 5, "label": 2, "value": None},
            {"UID": 4, "record_id": 2, "property": 3, "label": None, "value": "+44 20 7946 0000"}],
        "ABMultiValueEntry": [{"parent_id": 3, "key": 1, "value": "1 High St"},
                              {"parent_id": 3, "key": 2, "value": "London"}]})
    put("HomeDomain", "Library/SMS/sms.db", {
        "handle": [{"ROWID": 1, "id": "+447700900123"}, {"ROWID": 2, "id": "ada@example.com"},
                   {"ROWID": 3, "id": "+15550100"}],
        "chat": [{"ROWID": 1, "chat_identifier": "+447700900123", "display_name": None},
                 {"ROWID": 2, "chat_identifier": "chat99", "display_name": "Book club"}],
        "chat_handle_join": [{"chat_id": 1, "handle_id": 1}, {"chat_id": 2, "handle_id": 2},
                             {"chat_id": 2, "handle_id": 3}],
        "chat_message_join": [{"chat_id": 1, "message_id": m} for m in (1, 2, 3)]
                             + [{"chat_id": 2, "message_id": 4}],
        "chat_recoverable_message_join": [{"chat_id": 2, "message_id": 5, "delete_date": (t + 9) * 10**9}],
        "message": [
            {"ROWID": 1, "date": t * 10**9, "date_read": (t + 5) * 10**9, "text": "Hello \U0001F44B", "service": "iMessage",
             "is_from_me": 0, "handle_id": 1, "item_type": 0, "associated_message_type": 0},
            {"ROWID": 2, "date": (t + 1) * 10**9, "attributedBody": attributed("Long " * 60 + "end \u00e9"),
             "service": "iMessage", "is_from_me": 1, "handle_id": 1},
            {"ROWID": 3, "date": (t + 2) * 10**9, "text": "\ufffc", "is_from_me": 0, "handle_id": 1},
            {"ROWID": 4, "date": (t + 3) * 10**9, "text": "=1+1", "is_from_me": 0, "handle_id": 3},
            {"ROWID": 5, "date": (t + 4) * 10**9, "text": "Deleted one", "is_from_me": 0, "handle_id": 2}],
        "attachment": [
            {"ROWID": 1, "filename": "~/Library/SMS/Attachments/ab/01/G/pic.png", "transfer_name": "pic.png"},
            {"ROWID": 2, "filename": "/var/mobile/Library/SMS/Attachments/ab/01/G/gone.mov", "transfer_name": "gone.mov"}],
        "message_attachment_join": [{"message_id": 3, "attachment_id": 1}, {"message_id": 3, "attachment_id": 2}]})
    files["MediaDomain", "Library/SMS/Attachments/ab/01/G/pic.png"] = PNG + b"message"
    shared = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"
    put(shared, "ChatStorage.sqlite", {
        "ZWACHATSESSION": [{"Z_PK": 1, "ZPARTNERNAME": "Grace", "ZCONTACTJID": "447700900999@s.whatsapp.net"},
                           {"Z_PK": 2, "ZPARTNERNAME": "Family", "ZCONTACTJID": "1@g.us"}],
        "ZWAGROUPMEMBER": [{"Z_PK": 1, "ZMEMBERJID": "447700900123@s.whatsapp.net", "ZCONTACTNAME": None}],
        "ZWAMESSAGE": [
            {"Z_PK": 1, "ZMESSAGEDATE": t + 0.5, "ZISFROMME": 0, "ZTEXT": "Hi", "ZCHATSESSION": 1,
             "ZFROMJID": "447700900999@s.whatsapp.net", "ZGROUPMEMBER": None},
            {"Z_PK": 2, "ZMESSAGEDATE": t + 1.5, "ZISFROMME": 0, "ZTEXT": None, "ZCHATSESSION": 2,
             "ZFROMJID": "1@g.us", "ZGROUPMEMBER": 1}],
        "ZWAMEDIAITEM": [{"ZMESSAGE": 2, "ZMEDIALOCALPATH": "Media/1@g.us/a/b/x.png", "ZTITLE": "Caption"}]})
    files[shared, "Message/Media/1@g.us/a/b/x.png"] = PNG + b"whatsapp"
    put("HomeDomain", "Library/CallHistoryDB/CallHistory.storedata", {"ZCALLRECORD": [
        {"ZDATE": t, "ZDURATION": 65.4, "ZADDRESS": b"07700900123", "ZORIGINATED": 0, "ZANSWERED": 1,
         "ZCALLTYPE": 1, "ZSERVICE_PROVIDER": "com.apple.Telephony"},
        {"ZDATE": t + 100, "ZDURATION": 0, "ZADDRESS": "+15550100", "ZORIGINATED": 1, "ZANSWERED": 0,
         "ZCALLTYPE": 8}]})
    put("HomeDomain", "Library/Voicemail/voicemail.db", {"voicemail": [
        {"ROWID": 7, "date": t + 978307200, "sender": "+442079460000", "duration": 12, "trashed_date": 0}]})
    files["HomeDomain", "Library/Voicemail/7.amr"] = b"#!AMR\n" + bytes(20)
    files["HomeDomain", "Library/Voicemail/7.transcript"] = plistlib.dumps({"transcriptionString": "Call me back"})
    put("CameraRollDomain", "Media/PhotoData/Photos.sqlite", {
        "ZASSET": [
            {"Z_PK": 1, "ZDATECREATED": t, "ZKIND": 0, "ZDIRECTORY": "DCIM/100APPLE", "ZFILENAME": "IMG_0001.PNG",
             "ZWIDTH": 60, "ZHEIGHT": 40, "ZDURATION": 0, "ZFAVORITE": 1, "ZHIDDEN": 0, "ZTRASHEDSTATE": 0,
             "ZLATITUDE": 51.5, "ZLONGITUDE": -0.12},
            {"Z_PK": 2, "ZDATECREATED": t + day, "ZKIND": 1, "ZDIRECTORY": "DCIM/100APPLE", "ZFILENAME": "IMG_0002.MOV",
             "ZWIDTH": 1920, "ZHEIGHT": 1080, "ZDURATION": 3725.2, "ZTRASHEDSTATE": 1, "ZTRASHEDDATE": t + 2 * day,
             "ZLATITUDE": -180, "ZLONGITUDE": -180}],
        "ZADDITIONALASSETATTRIBUTES": [{"ZASSET": 1, "ZORIGINALFILENAME": "Sunset.png"}]})
    files["CameraRollDomain", "Media/DCIM/100APPLE/IMG_0001.PNG"] = PNG
    files["CameraRollDomain", "Media/DCIM/100APPLE/IMG_0001.MOV"] = b"\0\0\0\x14ftypqt  live"
    files["CameraRollDomain", "Media/PhotoData/Mutations/DCIM/100APPLE/IMG_0001/Adjustments/FullSizeRender.png"] = PNG + b"edited"
    memos = "AppDomainGroup-group.com.apple.VoiceMemos.shared"
    put(memos, "Recordings/CloudRecordings.db", {
        "ZFOLDER": [{"Z_PK": 1, "ZENCRYPTEDNAME": "Ideas"}],
        "ZCLOUDRECORDING": [{"ZDATE": t, "ZDURATION": 61.0, "ZCUSTOMLABELFORSORTING": "Tune",
                             "ZPATH": "20250919 120000.m4a", "ZFOLDER": 1}]})
    files[memos, "Recordings/20250919 120000.m4a"] = b"\0\0\0\x14ftypM4A sound"
    put("HomeDomain", "Library/Calendar/Calendar.sqlitedb", {
        "Calendar": [{"ROWID": 1, "title": "Home"}],
        "Location": [{"ROWID": 1, "title": "Cafe", "address": "2 Low Rd"}],
        "Identity": [{"ROWID": 1, "display_name": "Ada"}],
        "Participant": [{"owner_id": 1, "identity_id": 1, "email": "ada@example.com"}],
        "CalendarItem": [
            {"ROWID": 1, "summary": "Lunch", "description": "Bring book", "start_date": t, "end_date": t + 3600,
             "start_tz": "Europe/London", "all_day": 0, "calendar_id": 1, "location_id": 1},
            {"ROWID": 2, "summary": "Holiday", "start_date": t - t % day, "end_date": t - t % day + day - 1,
             "start_tz": "_float", "all_day": 1, "calendar_id": 1}]})
    put("AppDomainGroup-group.com.apple.reminders", "Container_v1/Stores/Data-1.sqlite", {"ZREMCDREMINDER": [
        {"ZTITLE": "Buy ink", "ZNOTES": "Blue", "ZDUEDATE": t, "ZCOMPLETED": 0, "ZFLAGGED": 1}]})
    put("HomeDomain", "Library/Safari/History.db", {
        "history_items": [{"id": 1, "url": "https://example.com/"}],
        "history_visits": [{"history_item": 1, "visit_time": t + 0.25, "title": "Example"}]})
    put("HomeDomain", "Library/Safari/Bookmarks.db", {"bookmarks": [
        {"id": 1, "parent": 0, "title": "News", "url": ""},
        {"id": 2, "parent": 1, "title": "Example", "url": "https://example.com/"}]})
    app = "AppDomain-com.example.app"
    files[app, "Library/Preferences/com.example.app.plist"] = plistlib.dumps(
        {"count": 3, "token": b"\x01" * 20}, fmt=plistlib.FMT_BINARY)
    files[app, "Documents/readme.txt"] = "Plain text \u00e9".encode("utf-8")
    files[app, "Documents/README.txt"] = b"Differs by case"
    files[app, "Documents/../../escape.txt"] = b"unsafe"
    files[app, "Documents/blob.bin"] = bytes(range(256))
    return files


def build(folder, files, password=None, modified=None, device="UDID-1"):
    """Write `files` as an iOS 10+ style backup, encrypted if a password is given.

    `modified` maps (domain, path) to a modification time in Unix seconds.
    """
    os.makedirs(folder)

    def digest(label):
        return hashlib.sha256(label.encode()).digest()

    manifest = {"IsEncrypted": password is not None, "Version": "10.0", "Lockdown": {"UniqueDeviceID": device}}
    if password is not None:
        def tlv(tag, value):
            value = struct.pack(">L", value) if isinstance(value, int) else value
            return tag + struct.pack(">L", len(value)) + value
        salt1, salt2 = digest("s1")[:20], digest("s2")[:20]
        key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt1, 1000, 32)
        key = hashlib.pbkdf2_hmac("sha1", key, salt2, 100, 32)
        manifest["BackupKeyBag"] = b"".join([
            tlv(b"VERS", 5), tlv(b"TYPE", 1), tlv(b"UUID", b"0" * 16), tlv(b"HMCK", b"0" * 40),
            tlv(b"WRAP", 1), tlv(b"SALT", salt2), tlv(b"ITER", 100), tlv(b"DPWT", 0),
            tlv(b"DPIC", 1000), tlv(b"DPSL", salt1)] + [
                tlv(b"UUID", bytes([c]) * 16) + tlv(b"CLAS", c) + tlv(b"WRAP", 2) + tlv(b"KTYP", 0)
                + tlv(b"WPKY", aes_encrypt.wrap(key, digest("class%d" % c))) for c in (1, 2, 3, 4)])
        manifest["ManifestKey"] = struct.pack("<L", 4) + aes_encrypt.wrap(digest("class4"), digest("manifest"))

    def write(path, content, key):
        with open(path, "wb") as f:
            f.write(content if password is None else aes_encrypt.cbc_encrypt(key, content))

    index = os.path.join(folder, "Manifest.db")
    db = sqlite3.connect(index)
    db.execute("CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
    for (domain, path), content in files.items():
        file_id = hashlib.sha1((domain + "-" + path).encode("utf-8")).hexdigest()
        root = {"LastModified": (modified or {}).get((domain, path), 1750000000), "Size": len(content), "ProtectionClass": CLASS, "RelativePath": path}
        objects = ["$null", root]
        if password is not None:
            root["EncryptionKey"] = plistlib.UID(2)
            objects.append({"NS.data": struct.pack("<L", CLASS)
                            + aes_encrypt.wrap(digest("class%d" % CLASS), digest(path))})
        record = plistlib.dumps({"$version": 100000, "$archiver": "NSKeyedArchiver",
                                 "$top": {"root": plistlib.UID(1)}, "$objects": objects},
                                fmt=plistlib.FMT_BINARY)
        db.execute("INSERT INTO Files VALUES (?, ?, ?, 1, ?)", (file_id, domain, path, record))
        os.makedirs(os.path.join(folder, file_id[:2]), exist_ok=True)
        write(os.path.join(folder, file_id[:2], file_id), content, digest(path))
    db.commit()
    db.close()
    if password is not None:
        with open(index, "rb") as f:
            plain = f.read()
        write(index, plain, digest("manifest"))
    with open(os.path.join(folder, "Manifest.plist"), "wb") as f:
        plistlib.dump(manifest, f, fmt=plistlib.FMT_BINARY)
    with open(os.path.join(folder, "Info.plist"), "wb") as f:
        plistlib.dump({"Device Name": "Test iPhone", "Product Version": "26.1",
                       "Last Backup Date": datetime.datetime(2026, 1, 2, 3, 4, 5)}, f)


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    build(sys.argv[1], {**sample_files(), **other_files()}, sys.argv[2] if len(sys.argv) == 3 else None)
