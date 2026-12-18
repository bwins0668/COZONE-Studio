"""Zero-dependency pure-string netdisk share password extraction helpers."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

_PWD_NAMES = ("pwd", "pass", "passcode", "password", "code")
_TEXT_PWD = re.compile(
    r"(?<!解压)(?<!压缩)(?<!压缩包)(?<!解压缩)"
    r"(?<!unpack_)(?<!unpack-)(?<!unpack )"
    r"(?<!unzip_)(?<!unzip-)(?<!unzip )"
    r"(?<!archive_)(?<!archive-)(?<!archive )"
    r"(?<![A-Za-z0-9_])"
    r"(?:提取码|访问码|提取密码|访问密码|提取|密码|口令|pwd|code)"
    r"\s*(?:为|是)?\s*[：:=\s]\s*([A-Za-z0-9]{3,8})(?![A-Za-z0-9/])",
    re.I,
)
_HASH_SHORT_PWD_RE = re.compile(r"#(?:pwd=)?([A-Za-z0-9]{4})$")


def pwd_from_query(url: str, names: tuple = _PWD_NAMES) -> str:
    """The access code a share URL carries (?pwd= / ?pass= / ?passcode= / ?password= / #pwd= / #abcd)."""
    try:
        sp = urlsplit(str(url or ""))
        query = parse_qs(sp.query)
    except ValueError:
        return ""
    for name in names:
        for key, values in query.items():
            if key.lower() == name and values and values[0].strip():
                return values[0].strip()
    frag = (sp.fragment or "").strip()
    if frag:
        m = _HASH_SHORT_PWD_RE.match("#" + frag)
        if m and m.group(1).lower() not in ("top", "home", "list", "main"):
            return m.group(1)
    return ""


def text_pwd(text: str) -> str:
    """The access code written in share prose (e.g. '提取码：abcd' or '密码 abcd'); '' when none."""
    match = _TEXT_PWD.search(str(text or ""))
    if not match:
        return ""
    val = match.group(1).strip()
    if val.lower() in ("http", "https", "none", "null", "void"):
        return ""
    return val


__all__ = ["pwd_from_query", "text_pwd"]
