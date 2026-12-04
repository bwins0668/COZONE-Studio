"""Pure magnet handoff to an external BT client (v0.44 resource direct-download).

Validation reuses the same pure ``torrent_meta`` parser as resource search; the
handoff itself is only ``os.startfile`` on the magnet URI (the OS shell picks the
registered external client). No network, no settings, no Qt, no child process of
ours: every failure is a short sentence the GUI can show or log as-is.
"""
from __future__ import annotations

import os

from .torrent_meta import MAX_MAGNET, is_magnet, parse_magnet

__all__ = ["validate_magnet", "open_external", "encode_thunder_uri", "open_in_thunder"]


def encode_thunder_uri(url: str) -> str:
    """Encode an http(s):// or magnet:? link into a standard thunder:// URI."""
    import base64

    raw = str(url or "").strip()
    if not raw:
        raise ValueError("链接为空")
    if raw.lower().startswith("thunder://"):
        return raw
    if not raw.lower().startswith(("http://", "https://", "magnet:?", "ftp://")):
        raise ValueError("仅支持 HTTP(S) / FTP / Magnet 链接转换为迅雷专用链")
    token = base64.b64encode(f"AA{raw}ZZ".encode("utf-8")).decode("ascii")
    return f"thunder://{token}"


def open_in_thunder(url: str) -> str:
    """Hand a link (converted to thunder://) to the OS-registered Thunder client; '' on success."""
    try:
        uri = encode_thunder_uri(url)
    except ValueError as exc:
        return str(exc)
    startfile = getattr(os, "startfile", None)
    if startfile is None:
        return "当前系统不支持直接唤起迅雷客户端"
    try:
        startfile(uri)
    except OSError as exc:
        detail = str(getattr(exc, "strerror", "") or exc)[:120]
        return f"未能唤起系统迅雷客户端（{detail}），可改用「复制 thunder://」手动粘贴"
    except Exception:
        return "未能唤起系统迅雷客户端，可改用「复制 thunder://」手动粘贴"
    return ""


def validate_magnet(text) -> str:
    """The stripped magnet link when it carries a valid hash; ``ValueError`` with a short reason otherwise."""
    link = str(text or "").strip()
    if not link:
        raise ValueError("磁链为空")
    if len(link) > MAX_MAGNET:
        raise ValueError("磁链超过长度上限")
    if "\x00" in link:
        raise ValueError("磁链含无效字符")
    if not is_magnet(link):
        raise ValueError("不是磁链（需要 magnet:? 开头）")
    try:
        magnet = parse_magnet(link)
    except (TypeError, ValueError):
        raise ValueError("磁链无法解析") from None
    if not magnet.ident:
        raise ValueError("磁链缺少有效的 btih/btmh 哈希")
    return link


def open_external(magnet) -> str:
    """Hand a validated magnet to the OS default BT client; '' on success, a short error sentence otherwise.

    The caller keeps the magnet either way: a failed handoff never loses the link,
    and the GUI may suggest copying it into the external client manually.
    """
    try:
        link = validate_magnet(magnet)
    except ValueError as exc:
        return str(exc)
    startfile = getattr(os, "startfile", None)
    if startfile is None:
        return "当前系统不支持直接打开磁链"
    try:
        startfile(link)
    except OSError as exc:
        detail = str(getattr(exc, "strerror", "") or exc)[:120]
        return f"未能调用外部 BT 客户端（{detail}）"
    except Exception:
        return "未能调用外部 BT 客户端"
    return ""
