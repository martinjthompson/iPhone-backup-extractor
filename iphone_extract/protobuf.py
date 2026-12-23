"""Minimal protobuf wire-format decoder: enough to read known field numbers."""

import struct


class ProtobufError(ValueError):
    pass


def _varint(data, pos):
    result = shift = 0
    while True:
        if pos >= len(data) or shift > 63:
            raise ProtobufError("Bad varint")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


class Message:
    """Accessors take a field number; missing fields give a default."""

    def __init__(self, data=b""):
        self._fields = {}
        pos = 0
        while pos < len(data):
            tag, pos = _varint(data, pos)
            number, wire = tag >> 3, tag & 7
            if wire == 0:
                value, pos = _varint(data, pos)
            elif wire in (1, 5):
                size = 8 if wire == 1 else 4
                value, pos = data[pos:pos + size], pos + size
            elif wire == 2:
                size, pos = _varint(data, pos)
                value, pos = data[pos:pos + size], pos + size
            else:
                raise ProtobufError("Unsupported wire type %d" % wire)
            if pos > len(data):
                raise ProtobufError("Truncated message")
            self._fields.setdefault(number, []).append(value)

    def has(self, number):
        return number in self._fields

    def int(self, number, default=0):
        value = self._fields.get(number, [default])[-1]
        if not isinstance(value, int):
            raise ProtobufError("Field %d is not an integer" % number)
        return value - (1 << 64) if value >= 1 << 63 else value

    def bytes(self, number):
        value = self._fields.get(number, [b""])[-1]
        if not isinstance(value, bytes):
            raise ProtobufError("Field %d is not bytes" % number)
        return value

    def str(self, number):
        return self.bytes(number).decode("utf-8", "replace")

    def float(self, number):
        value = self.bytes(number)
        return struct.unpack("<f", value)[0] if len(value) == 4 else 0.0

    def msg(self, number):
        return Message(self.bytes(number))

    def all(self, number):
        return self._fields.get(number, [])

    def msgs(self, number):
        for value in self.all(number):
            if not isinstance(value, bytes):
                raise ProtobufError("Field %d is not a message" % number)
            yield Message(value)
