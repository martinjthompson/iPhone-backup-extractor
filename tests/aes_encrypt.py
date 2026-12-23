"""Slow pure-Python AES-256 encryption, for building test backups.

Independent of iphone_extract.crypto, so the two check each other.
"""

import struct


def _xtime(a):
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else a << 1


def _make_sbox():
    p = q = 1
    box = [0x63] + [0] * 255
    while True:
        p = p ^ _xtime(p)                       # multiply p by 3
        q ^= q << 1                             # divide q by 3
        q ^= q << 2
        q ^= q << 4
        q &= 0xFF
        if q & 0x80:
            q ^= 0x09
        x = q
        for shift in range(1, 5):
            x ^= ((q << shift) | (q >> (8 - shift))) & 0xFF
        box[p] = x ^ 0x63
        if p == 1:
            return box


SBOX = _make_sbox()


class Aes256:
    def __init__(self, key):
        words = [list(key[i:i + 4]) for i in range(0, 32, 4)]
        rcon = 1
        for i in range(8, 60):
            t = list(words[i - 1])
            if i % 8 == 0:
                t = [SBOX[b] for b in t[1:] + t[:1]]
                t[0] ^= rcon
                rcon = _xtime(rcon)
            elif i % 8 == 4:
                t = [SBOX[b] for b in t]
            words.append([a ^ b for a, b in zip(words[i - 8], t)])
        self._keys = [sum(words[i:i + 4], []) for i in range(0, 60, 4)]

    def encrypt_block(self, block):
        s = [a ^ b for a, b in zip(block, self._keys[0])]
        for n in range(1, 15):
            s = [SBOX[s[(i + 4 * (i % 4)) % 16]] for i in range(16)]
            if n < 14:
                mixed = []
                for c in range(0, 16, 4):
                    a = s[c:c + 4]
                    whole = a[0] ^ a[1] ^ a[2] ^ a[3]
                    mixed += [a[i] ^ whole ^ _xtime(a[i] ^ a[(i + 1) % 4]) for i in range(4)]
                s = mixed
            s = [a ^ b for a, b in zip(s, self._keys[n])]
        return bytes(s)


def cbc_encrypt(key, data):
    pad = 16 - len(data) % 16
    data += bytes([pad]) * pad
    aes, previous, out = Aes256(key), bytes(16), []
    for i in range(0, len(data), 16):
        previous = aes.encrypt_block(bytes(a ^ b for a, b in zip(data[i:i + 16], previous)))
        out.append(previous)
    return b"".join(out)


def wrap(kek, key):
    """RFC 3394 key wrap."""
    aes, a = Aes256(kek), b"\xa6" * 8
    r = [key[i:i + 8] for i in range(0, len(key), 8)]
    for j in range(6):
        for i in range(len(r)):
            b = aes.encrypt_block(a + r[i])
            a = struct.pack(">Q", struct.unpack(">Q", b[:8])[0] ^ (len(r) * j + i + 1))
            r[i] = b[8:]
    return a + b"".join(r)
