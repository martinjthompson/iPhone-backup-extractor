"""AES primitives from the operating system, called through ctypes.

macOS: CommonCrypto (part of libSystem). Elsewhere: OpenSSL's libcrypto.
"""

import ctypes
import ctypes.util
import struct
import sys

BLOCK = 16
_ZERO_IV = b"\x00" * BLOCK


class CryptoError(Exception):
    pass


def _load_commoncrypto():
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    fn = lib.CCCrypt
    fn.restype = ctypes.c_int32
    fn.argtypes = [
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,      # op, algorithm, options
        ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p,      # key, key length, IV
        ctypes.c_char_p, ctypes.c_size_t,                       # input
        ctypes.c_void_p, ctypes.c_size_t,                       # output
        ctypes.POINTER(ctypes.c_size_t),
    ]
    k_decrypt, k_aes, k_ecb = 1, 0, 2

    def decrypt(key, iv, data):
        out = ctypes.create_string_buffer(len(data))
        moved = ctypes.c_size_t(0)
        status = fn(k_decrypt, k_aes, 0 if iv else k_ecb, key, len(key), iv,
                    data, len(data), out, len(data), ctypes.byref(moved))
        if status != 0 or moved.value != len(data):
            raise CryptoError("CCCrypt failed (status %d)" % status)
        return out.raw

    return decrypt


def _load_libcrypto():
    name = ctypes.util.find_library("crypto")
    if not name:
        raise CryptoError("No AES library found")
    lib = ctypes.CDLL(name)
    lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
    lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
    lib.EVP_CIPHER_CTX_set_padding.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.EVP_DecryptInit_ex.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                       ctypes.c_char_p, ctypes.c_char_p]
    lib.EVP_DecryptUpdate.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.POINTER(ctypes.c_int), ctypes.c_char_p, ctypes.c_int]

    def decrypt(key, iv, data):
        getter = getattr(lib, "EVP_aes_%d_%s" % (len(key) * 8, "cbc" if iv else "ecb"))
        getter.restype = ctypes.c_void_p
        ctx = lib.EVP_CIPHER_CTX_new()
        try:
            out = ctypes.create_string_buffer(len(data) + BLOCK)
            moved = ctypes.c_int(0)
            if not (lib.EVP_DecryptInit_ex(ctx, getter(), None, key, iv)
                    and lib.EVP_CIPHER_CTX_set_padding(ctx, 0)
                    and lib.EVP_DecryptUpdate(ctx, out, ctypes.byref(moved), data, len(data))
                    and moved.value == len(data)):
                raise CryptoError("libcrypto AES failed")
            return out.raw[:len(data)]
        finally:
            lib.EVP_CIPHER_CTX_free(ctx)

    return decrypt


_decrypt = _load_commoncrypto() if sys.platform == "darwin" else _load_libcrypto()


def aes_ecb_decrypt(key, data):
    return _decrypt(key, None, data)


def aes_unwrap(kek, wrapped):
    """RFC 3394 key unwrap. Returns None if the integrity check value is wrong."""
    if len(wrapped) < 24 or len(wrapped) % 8:
        raise CryptoError("Invalid wrapped key length")
    n = len(wrapped) // 8 - 1
    a = struct.unpack(">Q", wrapped[:8])[0]
    r = [wrapped[8 * i:8 * i + 8] for i in range(1, n + 1)]
    for j in range(5, -1, -1):
        for i in range(n, 0, -1):
            b = aes_ecb_decrypt(kek, struct.pack(">Q", a ^ (n * j + i)) + r[i - 1])
            a = struct.unpack(">Q", b[:8])[0]
            r[i - 1] = b[8:]
    if a != 0xA6A6A6A6A6A6A6A6:
        return None
    return b"".join(r)


def cbc_decrypt_stream(src, dst, key, chunk_size=1 << 20):
    """AES-CBC (zero IV, PKCS#7 padding) from one binary stream to another."""
    iv = _ZERO_IV
    chunk = src.read(chunk_size)
    while chunk:
        if len(chunk) % BLOCK:
            raise CryptoError("Encrypted file length is not a multiple of 16")
        following = src.read(chunk_size)
        plain = _decrypt(key, iv, chunk)
        iv = chunk[-BLOCK:]
        if not following:
            pad = plain[-1]
            if not 1 <= pad <= BLOCK or plain[-pad:] != bytes([pad]) * pad:
                raise CryptoError("Invalid padding after decryption")
            plain = plain[:-pad]
        dst.write(plain)
        chunk = following
