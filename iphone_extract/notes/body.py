"""Decode note bodies: gzip-compressed protobuf into styled paragraphs."""

import zlib

from ..protobuf import Message, ProtobufError

TITLE, HEADING, SUBHEADING, MONOSPACED = 0, 1, 2, 4
BULLET, DASH, NUMBERED, CHECKBOX = 100, 101, 102, 103
LISTS = (BULLET, DASH, NUMBERED, CHECKBOX)

_MAX_SIZE = 256 << 20


class BodyError(ValueError):
    pass


class Span:
    __slots__ = ("text", "bold", "italic", "underline", "strike", "script", "link",
                 "colour", "attachment")

    def __init__(self, text, run=None):
        run = run or Message()
        weight = run.int(5)
        self.text = text
        self.bold = weight in (1, 3)
        self.italic = weight in (2, 3)
        self.underline = bool(run.int(6))
        self.strike = bool(run.int(7))
        self.script = run.int(8)                # > 0 superscript, < 0 subscript
        self.link = run.str(9)
        self.colour = None
        if run.has(10):
            rgb = [run.msg(10).float(i) for i in (1, 2, 3)]
            if all(0 <= c <= 1 for c in rgb):   # also rejects NaN
                self.colour = "#%02x%02x%02x" % tuple(round(c * 255) for c in rgb)
        self.attachment = None                  # (identifier, type)
        if run.has(12):
            self.attachment = (run.msg(12).str(1), run.msg(12).str(2))


class Paragraph:
    __slots__ = ("style", "align", "indent", "quote", "done", "spans")

    def __init__(self, run=None):
        style = run.msg(2) if run else Message()
        self.style = style.int(1, -1)
        self.align = style.int(2)
        self.indent = max(0, min(style.int(4), 20))
        self.quote = style.int(8) == 1
        self.done = style.has(5) and bool(style.msg(5).int(2))
        self.spans = []

    @property
    def text(self):
        return "".join(s.text for s in self.spans if not s.attachment)


def inflate(blob):
    try:
        stream = zlib.decompressobj(47)         # gzip or zlib header
        data = stream.decompress(blob, _MAX_SIZE)
    except zlib.error as e:
        raise BodyError("body is not valid compressed data (%s)" % e)
    if not stream.eof:
        raise BodyError("body is truncated or too large")
    return data


def _runs(note):
    """(text, run) pairs. Run lengths count UTF-16 code units."""
    units = note.str(2).encode("utf-16-le")
    pos = 0
    for run in note.msgs(5):
        if pos >= len(units):
            return
        end = min(pos + 2 * max(0, run.int(1)), len(units))
        # Keep surrogate pairs whole when a run boundary falls inside one.
        if pos < end < len(units) and 0xD8 <= units[end - 1] <= 0xDB:
            end += 2
        if end > pos:
            yield units[pos:end].decode("utf-16-le", "replace"), run
            pos = end
    if pos < len(units):
        yield units[pos:].decode("utf-16-le", "replace"), None


def paragraphs(note):
    """Paragraphs of a Note message (a note body or a table cell)."""
    result = []
    current = None
    for text, run in _runs(note):
        for i, piece in enumerate(text.split("\n")):
            if i:
                # The newline belongs to the paragraph it ends.
                result.append(current if current is not None else Paragraph(run))
                current = None
            if piece:
                if current is None:
                    current = Paragraph(run)
                current.spans.append(Span(piece, run))
    if current is not None:
        result.append(current)
    return result


def decode(blob):
    try:
        root = Message(inflate(blob))
        if not root.has(2) or not root.msg(2).has(3):
            raise BodyError("body has an unrecognised structure")
        return paragraphs(root.msg(2).msg(3))
    except ProtobufError as e:
        raise BodyError("body could not be decoded (%s)" % e)


def _mergeable(blob):
    return Message(inflate(blob)).msg(2).msg(3)


def decode_table(blob):
    """Rows of cells; each cell is a list of paragraphs."""
    try:
        data = _mergeable(blob)
        objects = list(data.msgs(3))
        keys = [k.decode("utf-8", "replace") for k in data.all(4)]
        types = [t.decode("utf-8", "replace") for t in data.all(5)]
        uuids = {u: i for i, u in reversed(list(enumerate(data.all(6))))}

        def first_value(entry):
            return next(entry.msg(13).msgs(3)).msg(2)

        def target(ref):
            return first_value(objects[ref.int(6)]).int(2)

        def positions(entry):
            ordering = entry.msg(16).msg(1)
            order = {}
            count = 0
            for item in ordering.msg(1).msgs(2):
                order[uuids.get(item.bytes(2))] = count
                count += 1
            for pair in ordering.msg(2).msgs(1):
                source = target(pair.msg(1))
                if source in order:
                    order[target(pair.msg(2))] = order[source]
            return order, count

        rows = columns = cells = None
        right_to_left = False
        for entry in objects:
            if not entry.has(13):
                continue
            custom = entry.msg(13)
            if any(m.msg(2).str(4) == "CRTableColumnDirectionRightToLeft" for m in custom.msgs(3)):
                right_to_left = True
            if types[custom.int(1)] != "com.apple.notes.ICTable":
                continue
            for item in custom.msgs(3):
                key = keys[item.int(1)]
                if key in ("crRows", "crColumns", "cellColumns"):
                    value = objects[item.msg(2).int(6)]
                    if key == "crRows":
                        rows = positions(value)
                    elif key == "crColumns":
                        columns = positions(value)
                    else:
                        cells = value
        if rows is None or columns is None:
            raise BodyError("table has an unrecognised structure")
        table = [[[] for _ in range(columns[1])] for _ in range(rows[1])]
        for column in (cells.msg(6).msgs(1) if cells else ()):
            x = columns[0].get(target(column.msg(1)))
            for cell in objects[column.msg(2).int(6)].msg(6).msgs(1):
                y = rows[0].get(target(cell.msg(1)))
                if x is not None and y is not None:
                    table[y][x] = paragraphs(objects[cell.msg(2).int(6)].msg(10))
        if right_to_left:
            for row in table:
                row.reverse()
        return table
    except (ProtobufError, IndexError, StopIteration) as e:
        raise BodyError("table could not be decoded (%s)" % (e or type(e).__name__))


def decode_gallery(blob):
    """Identifiers of the images in a scanned-document gallery, in order."""
    try:
        found = []
        identifier = order = None
        for entry in _mergeable(blob).msgs(3):
            if entry.has(13):
                first = next(entry.msg(13).msgs(3), None)
                identifier = first.msg(2).str(4) if first else None
            if entry.has(9):
                order = entry.msg(9).msg(1).int(2)
            if identifier and order is not None:
                found.append((order, identifier))
                identifier = order = None
        return [i for _, i in sorted(found)]
    except ProtobufError as e:
        raise BodyError("gallery could not be decoded (%s)" % e)
