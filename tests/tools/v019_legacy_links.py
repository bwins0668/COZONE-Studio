"""Compose two existing v018 boundaries without editing the frozen declaration or product parser."""
from __future__ import annotations

import re


def legacy_invalid_magnet_bare_lines(old, new, *, text):
    """Only independently complete source lines can repair the old recursive projection.

    Old generic bare fallback entries survive invalid-magnet recovery. Every recovered HTTP URL must
    independently be a whole physical line; the new vector must match the unique source-ordered union.
    No candidate extractor, arbitrary substring search or URL inferred from ``new`` is used.
    """
    from tests.test_contracts_v017_platforms import ref_links
    from tests.test_v018_link_ends import link_ends_declared_v018

    if (not isinstance(text, str) or not all(isinstance(u, str) for u in [*old, *new])
            or len(old) != len(set(old)) or len(new) != len(set(new))):
        return False
    if link_ends_declared_v018(old, new, text=text):
        return False  # This composition is only a fallback after the unchanged declaration refused.
    invalid = re.compile(r'magnet:\?[^\s<>"\']+?[,;|，；。\u200b](?=https?://)', re.I)

    def remove_invalid(match):
        prefix = match.group(0)
        header = re.search(r'[?&]xt(?:\.\d+)?=urn:bt(?:ih|mh):', prefix, re.I)
        return '' if not header and not ref_links(prefix[:-1]) else prefix

    restored = invalid.sub(remove_invalid, text)
    if restored == text:
        return False

    def whole_lines(source):
        positions, offset = {}, 0
        for line in source.splitlines(keepends=True):
            literal = line.strip()
            if literal:
                positions.setdefault(literal, offset + len(line) - len(line.lstrip()))
            offset += len(line)
        return positions

    original_lines, restored_lines = whole_lines(text), whole_lines(restored)
    reference = ref_links(restored)
    if not reference or any(u not in restored_lines for u in reference):
        return False
    positions = {u: restored_lines[u] for u in reference}
    fallback = []
    for u in old:
        if not u.startswith('https://'):
            continue
        bare = u[len('https://'):]
        if ('://' not in bare and re.fullmatch(r'(?:www\.|m\.)?[\w-]+\.(?:com|net|cn|tv)/\S+', bare)
                and bare in original_lines and bare in restored_lines):
            fallback.append(u)
            positions[u] = min(positions.get(u, restored_lines[bare]), restored_lines[bare])
    augmented = list(dict.fromkeys([*reference, *fallback]))
    if not fallback or any(u not in augmented for u in old):
        return False  # Do not lose an original magnet, wrapper, glued URL or any other unexplained entry.
    if len({positions[u] for u in augmented}) != len(augmented):
        return False
    augmented.sort(key=positions.__getitem__)
    return new == augmented and link_ends_declared_v018(augmented, new, text=restored)


def legacy_ed2k_then_bt_magnet(old, new, *, text):
    """Only the exact two-token ED2K/BT paste missed by the old boundary projection.

    ED2K is not a supported torrent header. A comma or semicolon separates it from
    an independent BT-header magnet; the original parser had swallowed both as one.
    This predicate uses literal source tokens, never the candidate extractor, and
    cannot excuse losing another link, keeping the ED2K prefix or changing the tail.
    Text extraction does not validate the BT hash (submission does that separately).
    """
    if not isinstance(text, str) or not isinstance(old, list) or not isinstance(new, list):
        return False
    source = text.rstrip(",;")
    pair = re.fullmatch(r"magnet:\?xt=urn:ed2k:[0-9a-f]{32}[,;]"
                        r"(magnet:\?xt(?:\.[0-9]+)?=urn:bt(?:ih|mh):[^,;\s<>\"']+)", source, re.I)
    if pair is None:
        return False
    tail = pair.group(1)
    if re.search(r"https?://|magnet:\?", tail[len("magnet:?"):], re.I):
        return False
    return old == [source] and new == [tail]
