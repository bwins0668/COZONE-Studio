"""Exporters for Netdisk search hits: plain TXT (with codes), batch thunder:// list, and Markdown table."""
from __future__ import annotations

from typing import Iterable

from .netdisk_search_models import NetdiskHit
from .resource_handoff import encode_thunder_uri


def export_netdisk_hits(hits: Iterable[NetdiskHit], fmt: str = "txt") -> str:
    """Serialize NetdiskHit items into ``txt``, ``thunder``, or ``markdown`` text."""
    items = list(hits or ())
    kind = str(fmt or "txt").strip().lower()
    if kind == "thunder":
        lines: list[str] = []
        for h in items:
            try:
                lines.append(encode_thunder_uri(h.url))
            except ValueError:
                continue
        return "\n".join(lines)

    if kind == "markdown":
        lines = [
            "| 平台 | 资源标题 | 提取码 | 链接 | 来源 |",
            "|---|---|---|---|---|",
        ]
        for h in items:
            title = (h.title or "").replace("|", "\\|").replace("\n", " ").strip()
            pwd = (h.password or "—").replace("|", "\\|")
            src = (h.channel or h.source_name or "—").replace("|", "\\|")
            lines.append(f"| {h.platform_label} | {title} | {pwd} | {h.url} | {src} |")
        return "\n".join(lines)

    # Default: plain text consumable directly by COZONE Capture / Thunder / notes
    out_lines: list[str] = []
    for h in items:
        title = (h.title or "").replace("\n", " ").strip()
        admit = h.admit_line()
        out_lines.append(f"[{h.platform_label}] {title}\n{admit}")
    return "\n\n".join(out_lines)
