"""A narrow composition of already shipped BT retention and HTTP recovery.

The v018 declaration's invalid-prefix recursion uses an HTTP-only reference.
This helper keeps literal BT tokens from the old observation while that same
independent reference judges HTTP tokens. It never calls the product extractor.
"""
from __future__ import annotations

import re


def legacy_retained_bt_and_invalid_http(old, new, *, text):
    """Only plain token lists combining retained BT headers and no-xt recovery.

    Every old item must be an unchanged, independently delimited BT-header
    magnet. Every HTTP item must follow a separately delimited magnet with no
    ``xt`` key. Its value and end come from the frozen v017 HTTP reference.
    Trackers and query URLs inside retained magnets are masked before reading
    HTTP, and the exact unique union must preserve source order.
    """
    from tests.test_contracts_v017_platforms import ref_link_start, ref_links

    if (not isinstance(text, str) or not isinstance(old, list) or not isinstance(new, list)
            or not old or any(not isinstance(value, str) or not value for value in [*old, *new])
            or len(old) != len(set(old)) or len(new) != len(set(new))):
        return False
    header = re.compile(r'[?&]xt(?:\.[0-9]+)?=urn:bt(?:ih|mh):', re.I)
    if any(not value.lower().startswith('magnet:?') or not header.search(value) for value in old):
        return False

    separators = " \t\r\n,;|，；。\u200b.()[]{}（）【】"
    positions = {}
    ranges = []
    for value in old:
        occurrences = [match for match in re.finditer(re.escape(value), text)
                       if (match.start() == 0 or text[match.start() - 1] in separators)
                       and (match.end() == len(text) or text[match.end()] in separators)]
        if not occurrences:
            return False
        positions[value] = occurrences[0].start()
        ranges.extend((match.start(), match.end()) for match in occurrences)
    ranges.sort()
    if any(end > next_start for (_, end), (next_start, _) in zip(ranges, ranges[1:])):
        return False
    masked = list(text)
    for start, end in ranges:
        masked[start:end] = ' ' * (end - start)
    masked = ''.join(masked)

    invalid = re.compile(r'magnet:\?[^\s<>"\']+?[,;|，；。\u200b](?=https?://)', re.I)
    recovered = []
    invalid_ranges = []
    for match in invalid.finditer(masked):
        prefix = match.group(0)
        if (match.start() and masked[match.start() - 1] not in separators
                or re.search(r'[?&]xt(?:\.[0-9]+)?=', prefix, re.I)
                or prefix.lower().count('magnet:?') != 1 or ref_links(prefix[:-1])):
            return False
        value = ref_link_start(masked[match.end():])
        if not value or masked[match.end():match.end() + len(value)] != value:
            return False
        recovered.append((value, match.end()))
        invalid_ranges.append((match.start(), match.end()))
    if not recovered:
        return False

    restored = list(masked)
    for start, end in invalid_ranges:
        restored[start:end] = ' ' * (end - start)
    restored = ''.join(restored)
    recovered_urls = list(dict.fromkeys(value for value, _ in recovered))
    if ref_links(restored) != recovered_urls:
        return False  # No third, unexplained HTTP recovery or bare-host upgrade.
    residue = list(restored)
    for value, start in recovered:
        residue[start:start + len(value)] = ' ' * len(value)
        positions.setdefault(value, start)
    if any(character not in separators for character in residue):
        return False
    expected = sorted([*old, *recovered_urls], key=positions.__getitem__)
    return [value for value in expected if value in old] == old and new == expected
