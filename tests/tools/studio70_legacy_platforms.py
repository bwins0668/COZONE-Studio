"""Explicit later-platform declarations for pre-v019 compatibility probes.

The checked-in fixture freezes added descriptors/defaults. Old fields are never
rewritten, candidate routing is never used to decide whether a drift is allowed.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from urllib.parse import urlsplit

DECLARATION = json.loads((Path(__file__).resolve().parents[1] /
                         "fixtures/studio70/post-v018-platforms.json").read_text("utf-8"))
ROWS = {row["key"]: row for row in DECLARATION["introduced_platforms"]}


def host_owner(url):
    try:
        host = (urlsplit(url if "://" in url else "https://" + url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""
    for key, row in ROWS.items():
        if (host in row["hosts"] or host in row["short_hosts"]
                or any(host == domain or host.endswith("." + domain) for domain in row["domains"])):
            return key
    return ""


def declared_route(url, old, new):
    owner = host_owner(url)
    return bool(owner and old.get("platform") == "unknown" and new.get("platform") == owner)


def legacy_registry_rows(rows):
    found = {row["key"]: row for row in rows if row["key"] in ROWS}
    assert found == ROWS, "later platform descriptors differ from the explicit declaration"
    result = copy.deepcopy([row for row in rows if row["key"] not in ROWS])
    # The revived native BT component is bundled, never updated by the
    # gallery-dl/yt-dlp updater. Preserve the historical metadata projection.
    bt = next(row for row in result if row["key"] == "bt")
    current = {"auto_update": False, "engine": "", "failure_notice": False, "net_host": "",
               "naming": r"下载目录\bt\<种子名>", "links": "磁力链接与 .torrent（内置下载）"}
    legacy_help = json.loads((Path(__file__).resolve().parents[1] /
                             "fixtures/v018/registry-help.json").read_text("utf-8"))["bt"]
    legacy = {"auto_update": True, "engine": "bt_engine:BtEngine", "failure_notice": True,
              "net_host": "router.bittorrent.com", "naming": legacy_help["naming"], "links": legacy_help["links"]}
    for key, expected in current.items():
        assert type(bt[key]) is type(expected) and bt[key] == expected, key
        bt[key] = legacy[key]
    return result


def legacy_table_defaults(document):
    result = copy.deepcopy(document)
    # v0.91 (declared): the fresh default download folder follows the product rename
    # (Downloads\OmniGrab -> Downloads\COZONE). A migrated user keeps the existing folder
    # (cozone.core.data_migration._update_settings rewrites it), so only the fresh
    # default moves; project it back onto the legacy view for the old rules.
    out_dir = result.get("out_dir")
    if isinstance(out_dir, str) and out_dir.endswith("\\Downloads\\COZONE"):
        result["out_dir"] = out_dir[: -len("COZONE")] + "OmniGrab"
    for field, defaults in DECLARATION["table_defaults"].items():
        values = result.get(field)
        if not isinstance(values, dict):
            continue
        for key in set(values) & set(defaults):
            assert type(values[key]) is type(defaults[key]) and values[key] == defaults[key], (field, key)
            del values[key]
    return result
