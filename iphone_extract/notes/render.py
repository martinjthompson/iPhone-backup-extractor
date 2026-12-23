"""Render notes as HTML or Markdown.

`place(attachment)` supplies the links for an attachment's files as
(href or None, name, is_image) tuples.
"""

import copy
import html
import re
from html.parser import HTMLParser

from . import body

_SAFE_LINK = re.compile(r"^(https?|mailto|tel|sms|facetime|notes|applenotes|mobilenotes):", re.I)

_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self' file: data:; style-src 'unsafe-inline'">
<title>%s</title>
<style>
body { font: 16px/1.5 -apple-system, system-ui, sans-serif; max-width: 44em; margin: 2em auto; padding: 0 1em; overflow-wrap: break-word; }
.meta { color: #666; font-size: .85em; border-bottom: 1px solid #ccc; padding-bottom: .7em; }
p { margin: 0; min-height: 1.5em; }
p, h1, h2, h3, li { white-space: pre-wrap; }
img { max-width: 100%%; }
table { border-collapse: collapse; margin: .5em 0; }
td { border: 1px solid #bbb; padding: .3em .6em; vertical-align: top; }
pre { background: #f4f4f4; padding: .6em; white-space: pre-wrap; }
blockquote { border-left: 3px solid #bbb; margin: 0; padding-left: .8em; }
ul.dash { list-style-type: "\\2013\\00a0\\00a0"; }
ul.check, li.nest { list-style-type: none; }
.problem { color: #a40000; }
@media print { body { max-width: none; margin: 0; padding: 0; } img { max-height: 95vh; } h1, h2, h3 { break-after: avoid; } }
</style>
</head>
<body>
%s
</body>
</html>
"""


def _meta(note):
    parts = [" / ".join(x for x in [note.account] + note.folder if x)]
    for label, date in (("Created", note.created), ("Modified", note.modified)):
        if date:
            parts.append("%s %s" % (label, date.astimezone().strftime("%Y-%m-%d %H:%M")))
    if note.deleting:
        parts.append("Marked for deletion")
    return [p for p in parts if p]


def _groups(paragraphs):
    """Consecutive monospaced paragraphs together, everything else singly."""
    block = []
    for p in paragraphs:
        if p.style == body.MONOSPACED:
            block.append(p)
            continue
        if block:
            yield block
            block = []
        yield [p]
    if block:
        yield block


class _Renderer:
    formatting = ()             # Span attributes this format can express

    def __init__(self, resolve, place):
        self._resolve = resolve
        self._place = place

    def _spans(self, spans):
        out = []
        for s in self._merged(spans):
            out.append(self._attachment(self._resolve(*s.attachment)) if s.attachment
                       else self._span(s))
        return "".join(out)

    def _merged(self, spans):
        """Join neighbouring spans that would look the same."""
        result = []
        for s in spans:
            last = result[-1] if result else None
            if (last and not s.attachment and not last.attachment
                    and all(getattr(s, f) == getattr(last, f) for f in self.formatting)):
                joined = copy.copy(last)
                joined.text += s.text
                result[-1] = joined
            else:
                result.append(s)
        return result


class Html(_Renderer):
    extension = ".html"
    formatting = ("bold", "italic", "underline", "strike", "script", "colour", "link")
    line_break = "<br>"
    lists = body.LISTS

    def document(self, note):
        meta = '<p class="meta">%s</p>\n' % html.escape(" \u00b7 ".join(_meta(note)))
        content = note.html if note.html is not None else self.blocks(body.decode(note.blob))
        return _PAGE % (html.escape(note.title or "Untitled"), meta + content)

    def blocks(self, paragraphs):
        out = []
        stack = []              # open lists, outermost first: (tag, class)

        def close(depth):
            while len(stack) > depth:
                out.append("</li></%s>" % stack.pop()[0])

        for group in _groups(paragraphs):
            p = group[0]
            if p.style in self.lists:
                kind = {body.NUMBERED: ("ol", ""), body.DASH: ("ul", "dash"),
                        body.CHECKBOX: ("ul", "check")}.get(p.style, ("ul", ""))
                depth = p.indent + 1
                close(depth)
                if len(stack) == depth and stack[-1] != kind:
                    close(depth - 1)
                if len(stack) == depth:
                    out.append("</li>")
                while len(stack) < depth:
                    stack.append(kind)
                    out.append("<%s%s>" % (kind[0], self._class(kind[1])))
                    if len(stack) < depth:
                        out.append("<li%s>" % self._class("nest"))
                mark = ("\u2611 " if p.done else "\u2610 ") if p.style == body.CHECKBOX else ""
                out.append("<li>" + mark + self._spans(p.spans))
                continue
            close(0)
            out.append(self._block(group) + "\n")
        close(0)
        return "".join(out)

    def _class(self, name):
        return ' class="%s"' % name if name else ""

    def _block(self, group):
        p = group[0]
        if p.style == body.MONOSPACED:
            text = "<pre>%s</pre>" % "\n".join(self._spans(q.spans) for q in group)
        else:
            tag = {body.TITLE: "h1", body.HEADING: "h2", body.SUBHEADING: "h3"}.get(p.style, "p")
            # <p> cannot contain block-level content such as tables.
            if tag == "p" and any(s.attachment for s in p.spans):
                tag = "div"
            styles = []
            if p.align in (1, 2, 3):
                styles.append("text-align:" + ("center", "right", "justify")[p.align - 1])
            if p.indent:
                styles.append("margin-left:%dem" % (2 * p.indent))
            style = ' style="%s"' % ";".join(styles) if styles else ""
            text = "<%s%s>%s</%s>" % (tag, style, self._spans(p.spans), tag)
        return "<blockquote>%s</blockquote>" % text if p.quote else text

    def _span(self, s):
        text = html.escape(s.text).replace("\u2028", self.line_break)
        for on, tag in ((s.bold, "b"), (s.italic, "i"), (s.underline, "u"), (s.strike, "s"),
                        (s.script > 0, "sup"), (s.script < 0, "sub")):
            if on:
                text = "<%s>%s</%s>" % (tag, text, tag)
        if s.colour:
            text = '<span style="color:%s">%s</span>' % (s.colour, text)
        if _SAFE_LINK.match(s.link):
            text = '<a href="%s">%s</a>' % (html.escape(s.link), text)
        return text

    def _attachment(self, a):
        out = ""
        if a.kind == "text":
            out = html.escape(a.text)
        elif a.kind == "link":
            shown = html.escape(a.url)
            out = '<a href="%s">%s</a>' % (shown, shown) if _SAFE_LINK.match(a.url) else shown
        elif a.kind == "table" and a.table and a.table[0]:
            out = "<table>%s</table>" % "".join(
                "<tr>%s</tr>" % "".join("<td>%s</td>" % self.blocks(c) for c in row)
                for row in a.table)
        for href, name, is_image in self._place(a) if a.files else ():
            out += "<div>%s</div>" % self._file(href, html.escape(name), is_image)
        if a.problem:
            out += "<div%s>[%s]</div>" % (self._class("problem"), html.escape(a.problem))
        return out


    def _file(self, href, name, is_image):
        if href is None:
            return "[%s]" % name
        if is_image:
            return '<a href="%s"><img src="%s" alt="%s"></a>' % (href, href, name)
        return '<a href="%s">%s</a>' % (href, name)


class Pdf(Html):
    """HTML for printing: files are named, not linked, as links would not survive a move."""
    extension = ".pdf"

    def _file(self, href, name, is_image):
        if href and is_image:
            return '<img src="%s" alt="%s">' % (href, name)
        return "[%s]" % name


class _TextOnly(HTMLParser):
    _BREAKS = {"br", "div", "p", "li", "tr", "h1", "h2", "h3", "ul", "ol", "table"}

    def __init__(self):
        super().__init__()
        self.out = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in self._BREAKS and self.out and not self.out[-1].endswith("\n"):
            self.out.append("\n")
        elif tag == "br":
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and data:
            self.out.append(data)


def html_to_text(source):
    parser = _TextOnly()
    parser.feed(source)
    parser.close()
    return "".join(parser.out).strip()


class Markdown(_Renderer):
    extension = ".md"
    formatting = ("bold", "italic", "strike", "link")

    def document(self, note):
        if note.html is not None:
            content = html_to_text(note.html)
        else:
            content = self.blocks(body.decode(note.blob))
        return "*%s*\n\n%s\n" % (_escape(" \u00b7 ".join(_meta(note))), content)

    def blocks(self, paragraphs):
        out = []
        counters = {}
        previous_list = False
        for group in _groups(paragraphs):
            p = group[0]
            is_list = p.style in body.LISTS
            if is_list:
                counters = {k: v for k, v in counters.items() if k <= p.indent}
                counters[p.indent] = counters.get(p.indent, 0) + 1 if p.style == body.NUMBERED else 0
                mark = {body.NUMBERED: "%d. " % counters[p.indent],
                        body.CHECKBOX: "- [x] " if p.done else "- [ ] "}.get(p.style, "- ")
                text = "    " * p.indent + mark + self._spans(p.spans)
            else:
                counters = {}
                if p.style == body.MONOSPACED:
                    code = "\n".join(q.text for q in group)
                    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", code)), default=0))
                    text = "%s\n%s\n%s" % (fence, code, fence)
                    extra = [s for q in group for s in q.spans if s.attachment]
                    text += "".join("\n\n" + self._spans([s]) for s in extra)
                else:
                    mark = {body.TITLE: "# ", body.HEADING: "## ", body.SUBHEADING: "### "}
                    text = _LEADING_SPACE.sub(_hard_space, self._spans(p.spans))
                    if text.strip():
                        text = mark.get(p.style, "") + text
                if p.quote:
                    text = "\n".join("> " + line for line in text.split("\n"))
            if out:
                out.append("\n" if is_list and previous_list else "\n\n")
            out.append(text)
            previous_list = is_list
        return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip("\n")

    def _span(self, s):
        text = _escape(s.text).replace("\u2028", "  \n")
        core = text.strip()
        if not core:
            return text
        start = text.index(core)
        before, after = text[:start], text[start + len(core):]
        for on, mark in ((s.bold, "**"), (s.italic, "*"), (s.strike, "~~")):
            if on:
                core = mark + core + mark
        if _SAFE_LINK.match(s.link):
            core = "[%s](<%s>)" % (core, re.sub(r"[<>\s]", _percent, s.link))
        return before + core + after

    def _attachment(self, a):
        parts = []
        if a.kind == "text":
            return _escape(a.text)
        if a.kind == "link":
            if _SAFE_LINK.match(a.url):
                return "<%s>" % re.sub(r"[<>\s]", _percent, a.url)
            return _escape(a.url)
        if a.kind == "table" and a.table and a.table[0]:
            rows = ["| %s |" % " | ".join(
                self.blocks(c).replace("|", "\\|").replace("\n\n", "<br>").replace("\n", "<br>")
                for c in row) for row in a.table]
            rows.insert(1, "|" + " --- |" * len(a.table[0]))
            parts.append("\n\n" + "\n".join(rows) + "\n\n")
        for href, name, is_image in self._place(a) if a.files else ():
            if href is None:
                parts.append("[%s]" % _escape(name))
            else:
                parts.append("%s[%s](%s)" % ("!" if is_image else "", _escape(name), href))
        if a.problem:
            parts.append("*[%s]*" % _escape(a.problem))
        return " ".join(parts)


# Leading spaces or tabs would otherwise start a Markdown code block.
_LEADING_SPACE = re.compile(r"^[ \t]+")


def _hard_space(match):
    return match.group().replace("\t", "    ").replace(" ", "\u00a0")


def _percent(match):
    return "".join("%%%02X" % b for b in match.group().encode("utf-8"))


def _escape(text):
    text = re.sub(r"([\\`*_\[\]<>])", r"\\\1", text)
    return re.sub(r"^(\s*)(#+\s|[-+]\s|\d+(?=[.)]\s))",
                  lambda m: m.group(1) + (m.group(2) + "\\" if m.group(2)[0].isdigit()
                                          else "\\" + m.group(2)), text)
