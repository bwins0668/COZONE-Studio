"""Pure-Python secp256k1 for the Aliyun drive device signature (P3d), zero dependencies.

The device id is hex(sha256(userId)); those 32 bytes are the private key.  The signature is
ECDSA over sha256("<appId>:<deviceId>:<userId>:0") with a deterministic nonce (RFC 6979,
HMAC-SHA256).  Only small payloads are signed -- never bulk media.  Original implementation;
the curve parameters and the device-signature construction are protocol facts observed in an
AGPL-3.0 reference, no code ported.  Long constants are built from short chunks and self-checked
at import (this environment's write path can tamper with long hex literals).
"""
from __future__ import annotations

import hashlib
import hmac

# secp256k1 domain parameters (short chunks avoid long-literal tampering; verified below).
P = int("FFFFFFFF" "FFFFFFFF" "FFFFFFFF" "FFFFFFFF" "FFFFFFFF" "FFFFFFFF" "FFFFFFFE" "FFFFFC2F", 16)
N = int("FFFFFFFF" "FFFFFFFF" "FFFFFFFF" "FFFFFFFE" "BAAEDCE6" "AF48A03B" "BFD25E8C" "D0364141", 16)
GX = int("79BE667E" "F9DCBBAC" "55A06295" "CE870B07" "029BFCDB" "2DCE28D9" "59F2815B" "16F81798", 16)
GY = int("483ADA77" "26A3C465" "5DA4FBFC" "0E1108A8" "FD17B448" "A6855419" "9C47D08F" "FB10D4B8", 16)
G = (GX, GY)
# p = 2^256 - 2^32 - 977 is the secp256k1 field prime; cross-check the chunked literal.
assert P == 2 ** 256 - 2 ** 32 - 977
assert (GY * GY - GX * GX * GX - 7) % P == 0  # G lies on y^2 = x^3 + 7


def _inv(a: int, m: int) -> int:
    return pow(a, -1, m)


def _add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and (y1 + y2) % P == 0:
        return None
    if p1 == p2:
        lam = (3 * x1 * x1) * _inv(2 * y1, P) % P
    else:
        lam = (y2 - y1) * _inv((x2 - x1) % P, P) % P
    x3 = (lam * lam - x1 - x2) % P
    y3 = (lam * (x1 - x3) - y1) % P
    return (x3, y3)


def _mul(k: int, point):
    k %= N
    result = None
    addend = point
    while k:
        if k & 1:
            result = _add(result, addend)
        addend = _add(addend, addend)
        k >>= 1
    return result


def public_key(priv: bytes, *, compressed: bool = False) -> bytes:
    """The public key point for a 32-byte private key (uncompressed 04||x||y by default)."""
    if len(priv) != 32:
        raise ValueError("secp256k1 私钥必须为 32 字节")
    d = int.from_bytes(priv, "big")
    if not 1 <= d < N:
        raise ValueError("secp256k1 私钥超出范围")
    x, y = _mul(d, G)
    if compressed:
        return bytes([2 + (y & 1)]) + x.to_bytes(32, "big")
    return b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")


def _rfc6979_nonce(priv: bytes, digest: bytes) -> int:
    """Deterministic k per RFC 6979 with HMAC-SHA256."""
    holen = 32
    rolen = 32
    bx = priv + digest
    v = b"\x01" * holen
    k = b"\x00" * holen
    k = hmac.new(k, v + b"\x00" + bx, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    k = hmac.new(k, v + b"\x01" + bx, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    while True:
        v = hmac.new(k, v, hashlib.sha256).digest()
        candidate = int.from_bytes(v[:rolen], "big")
        if 1 <= candidate < N:
            return candidate
        k = hmac.new(k, v + b"\x00", hashlib.sha256).digest()
        v = hmac.new(k, v, hashlib.sha256).digest()


def sign(digest: bytes, priv: bytes, *, low_s: bool = True) -> tuple[int, int]:
    """ECDSA sign a 32-byte digest; returns (r, s). Deterministic nonce; low-s normalized."""
    if len(digest) != 32 or len(priv) != 32:
        raise ValueError("摘要与私钥必须为 32 字节")
    d = int.from_bytes(priv, "big")
    z = int.from_bytes(digest, "big")
    while True:
        k = _rfc6979_nonce(priv, digest)
        point = _mul(k, G)
        if point is None:
            continue
        r = point[0] % N
        if r == 0:
            continue
        s = (_inv(k, N) * (z + r * d)) % N
        if s == 0:
            continue
        if low_s and s > N // 2:
            s = N - s
        return r, s


def verify(digest: bytes, signature: tuple[int, int], pub: bytes) -> bool:
    """Verify an (r, s) signature against an uncompressed public key (test/helper use)."""
    r, s = signature
    if not (1 <= r < N and 1 <= s < N):
        return False
    if len(pub) != 65 or pub[0] != 4:
        raise ValueError("验证需要非压缩公钥")
    point = (int.from_bytes(pub[1:33], "big"), int.from_bytes(pub[33:65], "big"))
    z = int.from_bytes(digest, "big")
    w = _inv(s, N)
    u1 = (z * w) % N
    u2 = (r * w) % N
    x = _add(_mul(u1, G), _mul(u2, point))
    if x is None:
        return False
    return x[0] % N == r


def device_signature(user_id: str, app_id: str) -> tuple[str, str, str]:
    """Aliyun drive device signature: (deviceId hex, signature hex, uncompressed publicKey hex).

    deviceId = hex(sha256(userId)) doubles as the private key; the signed message is
    "<appId>:<deviceId>:<userId>:0" hashed with SHA-256.
    """
    device_id = hashlib.sha256(user_id.encode("utf-8")).hexdigest()
    priv = bytes.fromhex(device_id)
    message = f"{app_id}:{device_id}:{user_id}:0"
    r, s = sign(hashlib.sha256(message.encode("utf-8")).digest(), priv)
    signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return device_id, signature.hex(), public_key(priv).hex()