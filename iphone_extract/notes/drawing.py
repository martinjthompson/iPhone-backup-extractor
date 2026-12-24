"""Redraw Notes drawings from their stored strokes, as SVG.

Two encodings are read, after decompression if compressed:

- PencilKit: the bytes "wrd\\xf0", a 16-bit version, then a protobuf message.
  Each stroke has a bit mask of the values stored per point; the others are
  stored once.
- Older: a protobuf message in the same wrapper as notes, with 24-byte points.
"""

import math
import struct

from ..protobuf import Message, ProtobufError
from .body import BodyError, inflate

_MAGIC = b"wrd\xf0"
# PencilKit point values in bit order: name, struct format
_CHANNELS = [("location", "ff"), ("time", "f"), ("width", "f"), ("aspect", "H"), ("", "H"),
             ("force", "H"), ("azimuth", "H"), ("altitude", "H"), ("opacity", "H"),
             ("secondary", "f"), ("", "H")]
_MARGIN = 10


class DrawingError(ValueError):
    pass


class Stroke:
    def __init__(self, colour, alpha, points, transform=None):
        self.colour = colour
        self.alpha = alpha
        self.points = points            # (x, y, width)
        self.transform = transform


def _ink(message):
    rgba = [message.msg(1).float(i) for i in (1, 2, 3, 4)]
    if not all(0 <= c <= 1 for c in rgba):
        rgba = [min(1, max(0, c)) if math.isfinite(c) else 0 for c in rgba]
    return "#%02x%02x%02x" % tuple(round(c * 255) for c in rgba[:3]), rgba[3], message.str(2)


def _layout(mask):
    chosen = [c for bit, c in enumerate(_CHANNELS) if mask >> bit & 1]
    names = [n for name, form in chosen for n in ([name] if len(form) == 1 else ["x", "y"])]
    return struct.Struct("<" + "".join(form for _, form in chosen)), names


def _pencilkit(data):
    top = Message(data[6:])
    inks = [_ink(i) for i in top.msgs(4)]
    strokes = []
    for item in top.msgs(5):
        path = item.msg(5)
        varying, constant = path.int(4), path.int(5)
        if varying & constant or varying | constant != 0x7FF or not varying & 1:
            raise DrawingError("unrecognised point layout")
        shared, shared_names = _layout(constant)
        record, names = _layout(varying)
        points = path.bytes(7)
        if len(points) != path.int(3) * record.size or len(path.bytes(6)) != shared.size:
            raise DrawingError("unexpected point data length")
        fixed = dict(zip(shared_names, shared.unpack(path.bytes(6))))
        colour, alpha, _ = inks[item.int(4)]
        decoded = [dict(fixed, **dict(zip(names, values))) for values in record.iter_unpack(points)]
        if decoded:
            opacity = sum(p["opacity"] for p in decoded) / len(decoded) * 2 / 65535
            strokes.append(Stroke(colour, alpha * min(1, opacity),
                                  [(p["x"], p["y"], p["width"]) for p in decoded]))
    return strokes


def _older(data):
    drawing = Message(data).msg(2).msg(3)
    if drawing.bytes(3).startswith(_MAGIC):
        return _pencilkit(drawing.bytes(3))
    if not drawing.has(4) and not drawing.has(5) and not drawing.has(8):
        raise DrawingError("unrecognised structure")
    inks = [_ink(i) for i in drawing.msgs(4)]
    record = struct.Struct("<3f5H2B")
    strokes = []
    for item in drawing.msgs(5):
        points = item.bytes(5)
        if item.int(9) or not points:   # 9: hidden
            continue
        if len(points) % record.size:
            raise DrawingError("unexpected point data length")
        colour, alpha, kind = inks[item.int(3)]
        marker = kind.endswith(".marker")
        transform = None
        if item.has(10):
            transform = [item.msg(10).float(i) for i in range(1, 7)]
        # The stored radius is in tenths; markers are drawn at a nominal width.
        strokes.append(Stroke(colour, 0.5 if marker else alpha, [
            (x, y, 15 if marker else max(1, 2 * radius / 10))
            for _, x, y, radius, *_ in record.iter_unpack(points)], transform))
    return strokes


def strokes(blob):
    try:
        if blob[:2] == b"\x1f\x8b" or blob[:1] == b"\x78":
            blob = inflate(blob)
        found = _pencilkit(blob) if blob.startswith(_MAGIC) else _older(blob)
    except (ProtobufError, BodyError, IndexError, struct.error) as e:
        raise DrawingError(str(e) or type(e).__name__)
    if not found:
        raise DrawingError("no visible strokes")
    for s in found:
        if not all(math.isfinite(v) for p in s.points for v in p):
            raise DrawingError("invalid coordinates")
        if s.transform and not all(math.isfinite(v) for v in s.transform):
            raise DrawingError("invalid transform")
    return found


def _segments(points):
    """Bezier segments (path data, width) of a uniform cubic B-spline through its end points."""
    p = [points[0]] * 2 + points + [points[-1]] * 2
    for a, b, c, d in zip(p, p[1:], p[2:], p[3:]):
        def mix(*weights):
            return tuple(sum(w * q[i] for w, q in zip(weights, (a, b, c, d))) for i in (0, 1))
        start, end = mix(1/6, 4/6, 1/6, 0), mix(0, 1/6, 4/6, 1/6)
        yield start, "C%.2f %.2f %.2f %.2f %.2f %.2f" % (
            mix(0, 2/3, 1/3, 0) + mix(0, 1/3, 2/3, 0) + end), (b[2] + c[2]) / 2


def _stroke_svg(s):
    paths = []
    current = None
    for start, curve, width in _segments(s.points):
        width = max(0.5, round(width * 2) / 2)
        if width != current:
            paths.append('%s<path stroke-width="%g" d="M%.2f %.2f' % (
                '"/>' if paths else "", width, start[0], start[1]))
            current = width
        paths.append(curve)
    attributes = 'stroke="%s"' % s.colour
    if s.alpha < 0.995:
        # Group opacity, so that overlapping segments do not darken.
        attributes += ' opacity="%.3g"' % s.alpha
    if s.transform:
        attributes += ' transform="matrix(%s)"' % " ".join("%.6g" % v for v in s.transform)
    return "<g %s>%s\"/></g>" % (attributes, "".join(paths))


def to_svg(blob):
    found = strokes(blob)
    xs, ys = [], []
    for s in found:
        a, b, c, d, tx, ty = s.transform or (1, 0, 0, 1, 0, 0)
        for x, y, width in s.points:
            for sign in (-1, 1):
                xs.append(a * x + c * y + tx + sign * width / 2)
                ys.append(b * x + d * y + ty + sign * width / 2)
    left, top = min(xs) - _MARGIN, min(ys) - _MARGIN
    width, height = max(xs) + _MARGIN - left, max(ys) + _MARGIN - top
    box = "%.2f %.2f %.2f %.2f" % (left, top, width, height)
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="%.0f" height="%.0f" viewBox="%s">\n'
            '<rect x="%.2f" y="%.2f" width="%.2f" height="%.2f" fill="#fff"/>\n'
            '<g fill="none" stroke-linecap="round" stroke-linejoin="round">\n%s\n</g>\n</svg>\n'
            % (width, height, box, left, top, width, height, "\n".join(map(_stroke_svg, found))))
