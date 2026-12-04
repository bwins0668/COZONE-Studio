"""Pure-Python AES-128 for small cloud-drive protocol parameters, zero dependencies.

Used by the Lanzou Youxiang (蓝奏优享版) protocol for AES-128-ECB parameter encryption and by
C139 for AES-128-CBC request bodies.  ECB is selected with ``iv=b""``, CBC with a 16-byte IV;
PKCS#7 padding is always added (a full extra block for block-aligned input) and stripped on
decrypt.  The S-box comes from the GF(2^8) inverse plus the affine transform, generated at
import time instead of a hardcoded table; the state is column-major (``state[4*c + r]``) like
the fixture encryptor in tests/test_v027_media_streams.py.

Pure Python is slow: this is only for payloads of a few KB at most, never bulk media --
media decryption stays inside FFmpeg.
"""
from __future__ import annotations


def _mult(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return p


def _rot(x: int, n: int) -> int:
    return ((x << n) | (x >> (8 - n))) & 0xFF


def _build_tables() -> tuple[list[int], list[int], dict[int, list[int]]]:
    # log/exp tables over the generator 3 yield every GF(2^8) inverse in O(256).
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x = _mult(x, 3)
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    sbox, inv_sbox = [0] * 256, [0] * 256
    for i in range(256):
        inv = exp[255 - log[i]] if i else 0
        sbox[i] = inv ^ _rot(inv, 1) ^ _rot(inv, 2) ^ _rot(inv, 3) ^ _rot(inv, 4) ^ 0x63
        inv_sbox[sbox[i]] = i
    mul = {c: [_mult(c, v) for v in range(256)] for c in (2, 3, 9, 11, 13, 14)}
    return sbox, inv_sbox, mul


_SBOX, _INV_SBOX, _MUL = _build_tables()


def expand_key(key: bytes) -> list[list[int]]:
    """The 44 round-key words (4 bytes each) of the AES-128 key schedule."""
    words = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    rcon = 1
    for i in range(4, 44):
        temp = list(words[i - 1])
        if i % 4 == 0:
            temp = [_SBOX[b] for b in temp[1:] + temp[:1]]
            temp[0] ^= rcon
            rcon = _MUL[2][rcon]
        words.append([words[i - 4][j] ^ temp[j] for j in range(4)])
    return words


def encrypt_block(block: bytes, words: list[list[int]]) -> bytes:
    # Column-major state: state[4*c + r] = S(r, c).
    state = [block[r + 4 * c] ^ words[c][r] for c in range(4) for r in range(4)]
    for round_no in range(1, 11):
        state = [_SBOX[b] for b in state]
        state = [state[4 * ((c + r) % 4) + r] for c in range(4) for r in range(4)]
        if round_no != 10:
            mixed = []
            for c in range(4):
                a = state[4 * c:4 * c + 4]
                mixed += [_MUL[2][a[0]] ^ _MUL[3][a[1]] ^ a[2] ^ a[3],
                          a[0] ^ _MUL[2][a[1]] ^ _MUL[3][a[2]] ^ a[3],
                          a[0] ^ a[1] ^ _MUL[2][a[2]] ^ _MUL[3][a[3]],
                          _MUL[3][a[0]] ^ a[1] ^ a[2] ^ _MUL[2][a[3]]]
            state = mixed
        for c in range(4):
            for r in range(4):
                state[4 * c + r] ^= words[round_no * 4 + c][r]
    return bytes(state[r + 4 * c] for c in range(4) for r in range(4))


def decrypt_block(block: bytes, words: list[list[int]]) -> bytes:
    state = [block[r + 4 * c] ^ words[40 + c][r] for c in range(4) for r in range(4)]
    for round_no in range(9, -1, -1):
        state = [state[4 * ((c - r) % 4) + r] for c in range(4) for r in range(4)]
        state = [_INV_SBOX[b] for b in state]
        for c in range(4):
            for r in range(4):
                state[4 * c + r] ^= words[round_no * 4 + c][r]
        if round_no:
            mixed = []
            for c in range(4):
                a = state[4 * c:4 * c + 4]
                mixed += [_MUL[14][a[0]] ^ _MUL[11][a[1]] ^ _MUL[13][a[2]] ^ _MUL[9][a[3]],
                          _MUL[9][a[0]] ^ _MUL[14][a[1]] ^ _MUL[11][a[2]] ^ _MUL[13][a[3]],
                          _MUL[13][a[0]] ^ _MUL[9][a[1]] ^ _MUL[14][a[2]] ^ _MUL[11][a[3]],
                          _MUL[11][a[0]] ^ _MUL[13][a[1]] ^ _MUL[9][a[2]] ^ _MUL[14][a[3]]]
            state = mixed
    return bytes(state[r + 4 * c] for c in range(4) for r in range(4))


def _validate(key: bytes, iv: bytes) -> None:
    if len(key) != 16:
        raise ValueError("AES-128 密钥必须为 16 字节")
    if iv and len(iv) != 16:
        raise ValueError("CBC 初始向量必须为 16 字节")


def aes128_encrypt(data: bytes, key: bytes, *, iv: bytes = b"") -> bytes:
    """PKCS#7-pad ``data`` and encrypt it with AES-128; empty ``iv`` means ECB, else CBC."""
    _validate(key, iv)
    words = expand_key(key)
    pad = 16 - len(data) % 16
    data = data + bytes([pad]) * pad
    out, previous = bytearray(), iv
    for offset in range(0, len(data), 16):
        block = data[offset:offset + 16]
        if iv:
            block = bytes(a ^ b for a, b in zip(block, previous, strict=True))
        previous = encrypt_block(block, words)
        out += previous
    return bytes(out)


def aes128_decrypt(data: bytes, key: bytes, *, iv: bytes = b"") -> bytes:
    """Decrypt AES-128 ciphertext (ECB with empty ``iv``, else CBC) and strip PKCS#7 padding."""
    _validate(key, iv)
    if not data or len(data) % 16:
        raise ValueError("密文长度必须为非空的 16 字节整数倍")
    words = expand_key(key)
    out, previous = bytearray(), iv
    for offset in range(0, len(data), 16):
        block = data[offset:offset + 16]
        plain = decrypt_block(block, words)
        if iv:
            plain = bytes(a ^ b for a, b in zip(plain, previous, strict=True))
            previous = block
        out += plain
    pad = out[-1]
    if not 1 <= pad <= 16 or any(b != pad for b in out[-pad:]):
        raise ValueError("PKCS#7 填充非法")
    return bytes(out[:-pad])
