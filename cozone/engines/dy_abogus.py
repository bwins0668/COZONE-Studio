"""Pure-Python signing helpers for Douyin's web API (no browser, no native deps).

What an anonymous ``www.douyin.com/aweme/v1/web/*`` GET needs in 2026:
  * ``a_bogus``  query parameter - SM3/RC4 based signature over the query string,
                 the (empty) body and the User-Agent (``ABogus`` below);
  * ``msToken``  query parameter + cookie - any 107/128/182-char random token is
                 accepted for the read-only endpoints we use (``gen_mstoken``);
  * ``ttwid``    cookie - minted by ttwid.bytedance.com (``register_ttwid``);
  * ``s_v_web_id`` cookie / ``verifyFp`` + ``fp`` params (``gen_verify_fp``).
The User-Agent sent must be the one the signature was computed with.

The a_bogus algorithm is ported from the ``f2`` project by JohnserfSeed
(https://github.com/Johnserf-Seed/f2, f2/utils/abogus.py, Apache License 2.0).
The SM3 hash is implemented from the public GB/T 32905-2016 specification so
that no third-party package (gmssl) is required.
"""
from __future__ import annotations

import random
import struct
import time
from typing import List, Optional, Sequence, Union

# ---------------------------------------------------------------- SM3 (GB/T 32905-2016)
_SM3_IV = (0x7380166F, 0x4914B2B9, 0x172442D7, 0xDA8A0600,
           0xA96F30BC, 0x163138AA, 0xE38DEE4D, 0xB0FB0E4E)
_MASK = 0xFFFFFFFF


def _rotl(x: int, n: int) -> int:
    n %= 32
    return ((x << n) | (x >> (32 - n))) & _MASK


def _p0(x: int) -> int:
    return x ^ _rotl(x, 9) ^ _rotl(x, 17)


def _p1(x: int) -> int:
    return x ^ _rotl(x, 15) ^ _rotl(x, 23)


def _sm3_compress(v: Sequence[int], block: bytes) -> list[int]:
    w = list(struct.unpack(">16I", block))
    for j in range(16, 68):
        w.append(_p1(w[j - 16] ^ w[j - 9] ^ _rotl(w[j - 3], 15)) ^ _rotl(w[j - 13], 7) ^ w[j - 6])
    w1 = [w[j] ^ w[j + 4] for j in range(64)]
    a, b, c, d, e, f, g, h = v
    for j in range(64):
        if j < 16:
            t = 0x79CC4519
            ff = a ^ b ^ c
            gg = e ^ f ^ g
        else:
            t = 0x7A879D8A
            ff = (a & b) | (a & c) | (b & c)
            gg = (e & f) | ((~e & _MASK) & g)
        a12 = _rotl(a, 12)
        ss1 = _rotl((a12 + e + _rotl(t, j)) & _MASK, 7)
        ss2 = ss1 ^ a12
        tt1 = (ff + d + ss2 + w1[j]) & _MASK
        tt2 = (gg + h + ss1 + w[j]) & _MASK
        d, c, b, a = c, _rotl(b, 9), a, tt1
        h, g, f, e = g, _rotl(f, 19), e, _p0(tt2)
    return [x ^ y for x, y in zip(v, (a, b, c, d, e, f, g, h))]


def sm3_digest(data: bytes) -> bytes:
    """SM3 hash of ``data`` (32 bytes)."""
    bit_len = len(data) * 8
    data = data + b"\x80"
    data += b"\x00" * ((56 - len(data) % 64) % 64)
    data += struct.pack(">Q", bit_len)
    v = list(_SM3_IV)
    for i in range(0, len(data), 64):
        v = _sm3_compress(v, data[i:i + 64])
    return struct.pack(">8I", *v)


# ---------------------------------------------------------------- a_bogus (port of f2)
_BIG_ARRAY = [
    121, 243, 55, 234, 103, 36, 47, 228, 30, 231, 106, 6, 115, 95, 78, 101, 250, 207, 198, 50,
    139, 227, 220, 105, 97, 143, 34, 28, 194, 215, 18, 100, 159, 160, 43, 8, 169, 217, 180, 120,
    247, 45, 90, 11, 27, 197, 46, 3, 84, 72, 5, 68, 62, 56, 221, 75, 144, 79, 73, 161,
    178, 81, 64, 187, 134, 117, 186, 118, 16, 241, 130, 71, 89, 147, 122, 129, 65, 40, 88, 150,
    110, 219, 199, 255, 181, 254, 48, 4, 195, 248, 208, 32, 116, 167, 69, 201, 17, 124, 125, 104,
    96, 83, 80, 127, 236, 108, 154, 126, 204, 15, 20, 135, 112, 158, 13, 1, 188, 164, 210, 237,
    222, 98, 212, 77, 253, 42, 170, 202, 26, 22, 29, 182, 251, 10, 173, 152, 58, 138, 54, 141,
    185, 33, 157, 31, 252, 132, 233, 235, 102, 196, 191, 223, 240, 148, 39, 123, 92, 82, 128, 109,
    57, 24, 38, 113, 209, 245, 2, 119, 153, 229, 189, 214, 230, 174, 232, 63, 52, 205, 86, 140,
    66, 175, 111, 171, 246, 133, 238, 193, 99, 60, 74, 91, 225, 51, 76, 37, 145, 211, 166, 151,
    213, 206, 0, 200, 244, 176, 218, 44, 184, 172, 49, 216, 93, 168, 53, 21, 183, 41, 67, 85,
    224, 155, 226, 242, 87, 177, 146, 70, 190, 12, 162, 19, 137, 114, 25, 165, 163, 192, 23, 59,
    9, 94, 179, 107, 35, 7, 142, 131, 239, 203, 149, 136, 61, 249, 14, 156,
]
_ALPHABETS = (
    "Dkdpgh2ZmsQB80/MfvV36XI1R45-WUAlEixNLwoqYTOPuzKFjJnry79HbGcaStCe",
    "ckdp1h4ZKsUB80/Mfvw36XIgR25+WQAlEi7NLboqYTOPuzmFjJnryx9HVGDaStCe",
)
_SORT_INDEX = [18, 20, 52, 26, 30, 34, 58, 38, 40, 53, 42, 21, 27, 54, 55, 31, 35, 57, 39, 41, 43, 22, 28,
               32, 60, 36, 23, 29, 33, 37, 44, 45, 59, 46, 47, 48, 49, 50, 24, 25, 65, 66, 70, 71]
_SORT_INDEX_2 = [18, 20, 26, 30, 34, 38, 40, 42, 21, 27, 31, 35, 39, 41, 43, 22, 28, 32, 36, 23, 29, 33, 37,
                 44, 45, 46, 47, 48, 49, 50, 24, 25, 52, 53, 54, 55, 57, 58, 59, 60, 65, 66, 70, 71]
_SALT = "cus"
_UA_KEY = b"\x00\x01\x0e"
_AID = 6383
_PAGE_ID = 0

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")


def _sm3_array(data: Union[str, List[int], bytes]) -> List[int]:
    if isinstance(data, str):
        raw = data.encode("utf-8")
    else:
        raw = bytes(data)
    return list(sm3_digest(raw))


def _rc4(key: bytes, text: str) -> bytes:
    s = list(range(256))
    j = 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) & 255
        s[i], s[j] = s[j], s[i]
    i = j = 0
    out = bytearray()
    for ch in text:
        i = (i + 1) & 255
        j = (j + s[i]) & 255
        s[i], s[j] = s[j], s[i]
        out.append(ord(ch) ^ s[(s[i] + s[j]) & 255])
    return bytes(out)


def _b64_custom(text: str, alphabet: str) -> str:
    bits = "".join(f"{ord(c):08b}" for c in text)
    pad = (6 - len(bits) % 6) % 6
    bits += "0" * pad
    out = "".join(alphabet[int(bits[i:i + 6], 2)] for i in range(0, len(bits), 6))
    return out + "=" * (pad // 2)


def _abogus_encode(s: str, alphabet: str) -> str:
    out = []
    n_len = len(s)
    for i in range(0, n_len, 3):
        if i + 2 < n_len:
            n = (ord(s[i]) << 16) | (ord(s[i + 1]) << 8) | ord(s[i + 2])
        elif i + 1 < n_len:
            n = (ord(s[i]) << 16) | (ord(s[i + 1]) << 8)
        else:
            n = ord(s[i]) << 16
        for j, k in zip((18, 12, 6, 0), (0xFC0000, 0x03F000, 0x0FC0, 0x3F)):
            if j == 6 and i + 1 >= n_len:
                break
            if j == 0 and i + 2 >= n_len:
                break
            out.append(alphabet[(n & k) >> j])
    out.append("=" * ((4 - len(out) % 4) % 4))
    return "".join(out)


def _transform_bytes(values: List[int]) -> str:
    """RC4-like keystream mixing over ``_BIG_ARRAY`` (fresh copy per call)."""
    arr = list(_BIG_ARRAY)
    n = len(arr)
    out = []
    index_b = arr[1]
    initial = 0
    value_e = 0
    for idx, ch in enumerate(values):
        if idx == 0:
            initial = arr[index_b]
            total = index_b + initial
            arr[1] = initial
            arr[index_b] = index_b
        else:
            total = initial + value_e
        total %= n
        out.append(chr(ch ^ arr[total]))
        value_e = arr[(idx + 2) % n]
        total = (index_b + value_e) % n
        initial = arr[total]
        arr[total] = arr[(idx + 2) % n]
        arr[(idx + 2) % n] = initial
        index_b = total
    return "".join(out)


def _random_prefix(length: int = 3) -> str:
    out = []
    for _ in range(length):
        rd = int(random.random() * 10000)
        hi = (rd % 0x100000000) >> 8
        out += [chr(((rd & 255) & 170) | 1), chr(((rd & 255) & 85) | 2),
                chr((hi & 170) | 5), chr((hi & 85) | 40)]
    return "".join(out)


def gen_browser_fp(platform: str = "Win32") -> str:
    """window-size fingerprint string embedded in a_bogus (any plausible values work)."""
    iw, ih = random.randint(1024, 1920), random.randint(768, 1080)
    ow, oh = iw + random.randint(24, 32), ih + random.randint(75, 90)
    sw, sh = random.randint(1024, 1920), random.randint(768, 1080)
    aw, ah = random.randint(1280, 1920), random.randint(800, 1080)
    return f"{iw}|{ih}|{ow}|{oh}|0|{random.choice([0, 30])}|0|0|{sw}|{sh}|{aw}|{ah}|{iw}|{ih}|24|24|{platform}"


class ABogus:
    """Generate the ``a_bogus`` value for a query string / body / User-Agent triple."""

    def __init__(self, user_agent: str = DEFAULT_UA, fp: str = "", options: Sequence[int] = (0, 1, 14)):
        self.user_agent = user_agent or DEFAULT_UA
        self.browser_fp = fp or gen_browser_fp()
        self.options = list(options)  # GET [0,1,8] / POST [0,1,14]; 14 covers both

    def sign(self, params: str, body: str = "") -> str:
        ab: dict = {
            8: 3,
            15: {"aid": _AID, "pageId": _PAGE_ID, "boe": False, "ddrt": 8.5,
                 "paths": ["^/webcast/", "^/aweme/v1/", "^/aweme/v2/", "/v1/message/send",
                           "^/live/", "^/captcha/", "^/ecom/"],
                 "track": {"mode": 0, "delay": 300, "paths": []}, "dump": True, "rpU": ""},
            18: 44, 19: [1, 0, 1, 0, 1], 66: 0, 69: 0, 70: 0, 71: 0,
        }
        start = int(time.time() * 1000)
        arr1 = _sm3_array(_sm3_array(params + _SALT))
        arr2 = _sm3_array(_sm3_array(body + _SALT))
        ua_enc = "".join(chr(b) for b in _rc4(_UA_KEY, self.user_agent))
        arr3 = _sm3_array(_b64_custom(ua_enc, _ALPHABETS[1]))
        end = int(time.time() * 1000)

        ab[20] = (start >> 24) & 255
        ab[21] = (start >> 16) & 255
        ab[22] = (start >> 8) & 255
        ab[23] = start & 255
        ab[24] = int(start / 256 / 256 / 256 / 256)
        ab[25] = int(start / 256 / 256 / 256 / 256 / 256)
        o0, o1, o2 = self.options
        ab[26] = (o0 >> 24) & 255
        ab[27] = (o0 >> 16) & 255
        ab[28] = (o0 >> 8) & 255
        ab[29] = o0 & 255
        ab[30] = int(o1 / 256) & 255
        ab[31] = (o1 % 256) & 255
        ab[32] = (o1 >> 24) & 255
        ab[33] = (o1 >> 16) & 255
        ab[34] = (o2 >> 24) & 255
        ab[35] = (o2 >> 16) & 255
        ab[36] = (o2 >> 8) & 255
        ab[37] = o2 & 255
        ab[38], ab[39] = arr1[21], arr1[22]
        ab[40], ab[41] = arr2[21], arr2[22]
        ab[42], ab[43] = arr3[23], arr3[24]
        ab[44] = (end >> 24) & 255
        ab[45] = (end >> 16) & 255
        ab[46] = (end >> 8) & 255
        ab[47] = end & 255
        ab[48] = ab[8]
        ab[49] = int(end / 256 / 256 / 256 / 256)
        ab[50] = int(end / 256 / 256 / 256 / 256 / 256)
        ab[51] = (_PAGE_ID >> 24) & 255
        ab[52] = (_PAGE_ID >> 16) & 255
        ab[53] = (_PAGE_ID >> 8) & 255
        ab[54] = _PAGE_ID & 255
        ab[55] = _PAGE_ID
        ab[56] = _AID
        ab[57] = _AID & 255
        ab[58] = (_AID >> 8) & 255
        ab[59] = (_AID >> 16) & 255
        ab[60] = (_AID >> 24) & 255
        ab[64] = len(self.browser_fp)
        ab[65] = len(self.browser_fp)

        values = [ab.get(i, 0) for i in _SORT_INDEX]
        xor = 0
        for idx in range(len(_SORT_INDEX_2) - 1):
            if idx == 0:
                xor = ab.get(_SORT_INDEX_2[idx], 0)
            xor ^= ab.get(_SORT_INDEX_2[idx + 1], 0)
        values += [ord(c) for c in self.browser_fp]
        values.append(xor)
        raw = _random_prefix() + _transform_bytes(values)
        return _abogus_encode(raw, _ALPHABETS[0])


# ---------------------------------------------------------------- tokens / ids
_B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def gen_random_str(n: int, alphabet: str = _B62) -> str:
    return "".join(random.choice(alphabet) for _ in range(n))


def gen_mstoken(length: int = 182) -> str:
    """Client-side msToken (the server accepts random tokens for read-only web endpoints)."""
    return gen_random_str(length, _B62 + "-_") + "=="


def gen_verify_fp() -> str:
    """``verifyFp`` / ``s_v_web_id`` value: verify_<base36 ms>_<uuid-ish>."""
    ms = int(time.time() * 1000)
    b36 = ""
    while ms > 0:
        ms, r = divmod(ms, 36)
        b36 = (str(r) if r < 10 else chr(ord("a") + r - 10)) + b36
    o = [""] * 36
    o[8] = o[13] = o[18] = o[23] = "_"
    o[14] = "4"
    for i in range(36):
        if not o[i]:
            n = int(random.random() * len(_B62))
            if i == 19:
                n = (3 & n) | 8
            o[i] = _B62[n]
    return f"verify_{b36}_{''.join(o)}"


TTWID_URL = "https://ttwid.bytedance.com/ttwid/union/register/"
TTWID_BODY = ('{"region":"cn","aid":1768,"needFid":false,"service":"www.ixigua.com",'
              '"migrate_info":{"ticket":"","source":"node"},"cbUrlProtocol":"https","union":true}')


def register_ttwid(session, user_agent: str = DEFAULT_UA, timeout: float = 15) -> Optional[str]:
    """POST to ttwid.bytedance.com and return the ``ttwid`` cookie value (None on failure)."""
    try:
        r = session.post(TTWID_URL, data=TTWID_BODY.encode(), timeout=timeout,
                         headers={"User-Agent": user_agent, "Content-Type": "application/json; charset=utf-8"})
        tt = r.cookies.get("ttwid")
        if not tt:
            for ck in r.cookies:
                if ck.name == "ttwid":
                    tt = ck.value
        return tt or None
    except Exception:  # noqa: BLE001
        return None


if __name__ == "__main__":  # quick self-test
    assert sm3_digest(b"abc").hex() == "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0"
    assert sm3_digest(b"abcd" * 16).hex() == "debe9ff92275b8a138604889c18e5a4d6fdb70e5387e5765293dcba39c0c5732"
    print("sm3 ok;", len(ABogus().sign("device_platform=webapp&aid=6383&aweme_id=1")) > 0)
    # Never print token material: only shape/validity facts.
    print("verify_fp ok;", bool(gen_verify_fp()))
    print("mstoken ok;", len(gen_mstoken()) > 0)
