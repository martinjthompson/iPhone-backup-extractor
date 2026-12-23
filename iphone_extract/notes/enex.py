"""Evernote export files (ENEX), which Apple Notes can import.

One file per Notes folder, holding notes, dates and attachments. Structure
follows evernote-export4.dtd and enml2.dtd, published at xml.evernote.com/pub.
"""

import base64
import datetime
import hashlib
import html
import mimetypes
import os
import re
import shutil
import tempfile

from ..backup import BackupError
from . import body, render

_HEADER = ('<?xml version="1.0" encoding="UTF-8"?>\n'
           '<!DOCTYPE en-export SYSTEM "http://xml.evernote.com/pub/evernote-export4.dtd">\n'
           '<en-export export-date="%s" application="Notes Extractor" version="1">\n')
_CONTENT = ('<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n'
            '<!DOCTYPE en-note SYSTEM "http://xml.evernote.com/pub/enml2.dtd">\n'
            '<en-note>%s</en-note>')
_NOT_XML = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_MIME = {".heic": "image/heic", ".heif": "image/heif", ".m4a": "audio/mp4", ".webp": "image/webp"}


def _zulu(date):
    return date.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


class _Enml(render.Html):
    """Note content. `place` gives (MD5, name, MIME type) for each file."""
    line_break = "<br/>"
    lists = (body.BULLET, body.DASH, body.NUMBERED)

    def _class(self, name):
        return ""

    def _block(self, group):
        p = group[0]
        embedded = any(s.attachment for q in group for s in q.spans)
        if p.style == body.CHECKBOX:
            indent = ' style="margin-left:%dem"' % (2 * p.indent) if p.indent else ""
            text = '<div%s><en-todo checked="%s"/>%s</div>' % (
                indent, "true" if p.done else "false", self._spans(p.spans))
            return "<blockquote>%s</blockquote>" % text if p.quote else text
        if embedded or p.style not in (body.TITLE, body.HEADING, body.SUBHEADING, body.MONOSPACED):
            return "".join("<div>%s</div>" % (self._spans(q.spans) or "<br/>") for q in group)
        return super()._block(group)

    def _file(self, digest, name, mime):
        if digest is None:
            return "[%s]" % name
        return '<en-media type="%s" hash="%s"/>' % (html.escape(mime), digest)

    def content(self, note):
        if note.html is not None:
            lines = render.html_to_text(note.html).split("\n")
            if lines[0].strip() == note.title.strip():
                del lines[0]
            text = "".join("<div>%s</div>" % (html.escape(s) or "<br/>") for s in lines)
        else:
            paragraphs = body.decode(note.blob)
            # The title is a separate field, so its line is not repeated in the content.
            first = next((i for i, p in enumerate(paragraphs) if p.spans), None)
            if (first is not None and paragraphs[first].text.strip() == note.title.strip()
                    and not any(s.attachment for s in paragraphs[first].spans)):
                del paragraphs[:first + 1]
            text = self.blocks(paragraphs)
        return _CONTENT % _NOT_XML.sub("", text)


class Writer:
    def __init__(self, backup, store):
        self._backup = backup
        self._store = store
        self._files = set()
        self._temp = tempfile.mkdtemp(prefix="iphone-extract-enex-")

    def add(self, note, path):
        """Append a note to the ENEX file at `path`. Returns a list of problems."""
        problems, resources = [], {}
        if note.html is not None and "cid:" in note.html:
            problems.append("attachments in older-format notes are not exported")

        def resolve(identifier, uti):
            attachment = self._store.attachment(identifier, uti)
            if attachment.problem:
                problems.append(attachment.problem)
            return attachment

        def place(attachment):
            placed = []
            for name, entry, _ in attachment.files:
                target = os.path.join(self._temp, "file%d" % len(os.listdir(self._temp)))
                try:
                    self._backup.extract(entry, target)
                except BackupError as e:
                    problems.append("%s: %s" % (name, e))
                    placed.append((None, "%s: could not be read" % name, ""))
                    continue
                digest = hashlib.md5()          # required by the format; not for security
                with open(target, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        digest.update(chunk)
                extension = os.path.splitext(name)[1].lower()
                mime = (_MIME.get(extension) or mimetypes.guess_type(name)[0]
                        or "application/octet-stream")
                resources[digest.hexdigest()] = (target, name.rsplit("/", 1)[-1], mime)
                placed.append((digest.hexdigest(), name, mime))
            return placed

        try:
            content = _Enml(resolve, place).content(note)
            title = " ".join(_NOT_XML.sub("", note.title).split())[:255].strip() or "Untitled"
            draft = os.path.join(self._temp, "note")
            with open(draft, "w", encoding="utf-8", newline="\n") as f:
                f.write("<note><title>%s</title>\n<content><![CDATA[%s]]></content>\n"
                        % (html.escape(title), content.replace("]]>", "]]&gt;")))
                for tag, date in (("created", note.created), ("updated", note.modified)):
                    if date:
                        f.write("<%s>%s</%s>\n" % (tag, _zulu(date), tag))
                for source, name, mime in resources.values():
                    f.write('<resource><data encoding="base64">')
                    with open(source, "rb") as r:
                        for chunk in iter(lambda: r.read(3 << 18), b""):
                            f.write(base64.b64encode(chunk).decode("ascii"))
                    f.write("</data><mime>%s</mime><resource-attributes><file-name>%s</file-name>"
                            "</resource-attributes></resource>\n"
                            % (html.escape(mime), html.escape(_NOT_XML.sub("", name))))
                f.write("</note>\n")
            # Appended only once complete, so a failed note cannot damage the file.
            with open(path, "ab") as out, open(draft, "rb") as f:
                if path not in self._files:
                    now = datetime.datetime.now(datetime.timezone.utc)
                    out.write((_HEADER % _zulu(now)).encode("utf-8"))
                    self._files.add(path)
                shutil.copyfileobj(f, out)
        finally:
            for name in os.listdir(self._temp):
                os.remove(os.path.join(self._temp, name))
        return problems

    def close(self):
        for path in self._files:
            with open(path, "ab") as f:
                f.write(b"</en-export>\n")
        shutil.rmtree(self._temp, ignore_errors=True)
