"""One web page holding every conversation of a list of messages.

The messages are data inside the page, which draws one conversation at a time.
Photos, videos and other files are linked, not embedded, so the page has to stay
beside the folder that holds them.
"""

import datetime
import html
import json
import os
import urllib.parse

VERSION = 1                 # part of the recovery state: a new layout replaces older pages

_TEMPLATE = os.path.join(os.path.dirname(__file__), "chat.html")
_TYPES = {"i": (".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".tif", ".tiff", ".bmp"),
          "v": (".mov", ".mp4", ".m4v", ".3gp"),
          "a": (".m4a", ".mp3", ".aac", ".amr", ".caf", ".opus", ".ogg", ".wav")}


def _type(name):
    extension = os.path.splitext(name)[1].lower()
    return next((t for t, known in _TYPES.items() if extension in known), "")


def _link(path):
    return urllib.parse.quote(path)


def write(path, table, rows, find, title, colour):
    """Write the page for some rows of a table of messages.

    `find` takes (domain, path) and returns (path of the file, path of its JPEG
    copy or None) relative to the page, or None if the file was not recovered.
    """
    columns = {name: i for i, (name, _) in enumerate(table.columns)}
    conversations, senders, numbers = {}, [], {}
    for row in rows:
        date = row.values[columns["Date"]]
        kind = row.values[columns["Kind"]] if "Kind" in columns else "Message"
        sender = "" if row.sent else row.values[columns["From"]]
        if sender not in numbers:
            numbers[sender] = len(senders)
            senders.append(sender)
        files = []
        for name, domain, source in row.files:
            found = find(domain, source)
            files.append([name, _type(name)] + ([_link(p) for p in found if p] if found else []))
        message = [int(date.timestamp()) if isinstance(date, datetime.datetime) else None,
                   -1 if row.sent else numbers[sender], row.values[columns["Text"]] or "", files,
                   (0 if kind == "Message" else 1)
                   + (2 if "Deleted" in columns and row.values[columns["Deleted"]] else 0)]
        group = row.group or row.values[columns["Conversation"]] or sender
        name = row.values[columns["Conversation"]] or sender or "No conversation"
        conversations.setdefault(group, {"name": name, "id": row.group, "messages": []})["messages"].append(message)
    for conversation in conversations.values():
        conversation["messages"].sort(key=lambda m: m[0] or 0)
    ordered = sorted(conversations.values(), key=lambda c: c["messages"][-1][0] or 0, reverse=True)
    data = json.dumps({"senders": senders, "conversations": ordered}, ensure_ascii=False,
                      separators=(",", ":"))
    # Nothing in a message can end the script element or start a comment in it.
    data = data.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    with open(_TEMPLATE, encoding="utf-8") as f:
        page = f.read()
    before, after = page.replace("{{title}}", html.escape(title)).replace("{{colour}}", colour).split("{{data}}")
    with open(path, "w", encoding="utf-8", errors="replace", newline="\n") as f:
        f.writelines((before, data, after))
