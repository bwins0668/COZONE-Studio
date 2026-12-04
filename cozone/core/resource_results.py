"""Aggregation and bounded filtering of the results already loaded in memory."""
from __future__ import annotations

from dataclasses import replace
from datetime import date
import json
import re
import subprocess
import sys
import threading
import time

from .resource_models import MAX_DOWNLOAD_MAGNET, MAX_RESULTS, ResourceHit, SearchOptions
from .torrent_meta import merge_magnet_endpoints


class ResourceRegexError(ValueError):
    """Invalid pattern, oversized request, or failed worker."""


class ResourceRegexTimeout(ResourceRegexError):
    pass


class ResourceRegexCancelled(ResourceRegexError):
    pass


# Compatibility for callers of the earlier restricted-pattern implementation.
UnsupportedResourceRegex = ResourceRegexError


# Only complete, unambiguous year-first calendar values are sortable. Numeric
# API fields may be IDs or epochs, so their meaning is deliberately not guessed.
_DATE_VALUE = re.compile(
    r'(?P<year>[0-9]{4})(?:'
    r'(?P<separator>[-/.])(?P<month>[0-9]{1,2})(?P=separator)(?P<day>[0-9]{1,2})|'
    r'年(?P<cn_month>[0-9]{1,2})月(?P<cn_day>[0-9]{1,2})日?)'
    r'(?:[ T](?P<hour>[0-9]{1,2}):(?P<minute>[0-9]{2})'
    r'(?::(?P<second>[0-9]{2})(?:\.(?P<fraction>[0-9]{1,9}))?)?'
    r'(?P<zone>Z|[+-][0-9]{2}:?[0-9]{2})?)?'
)


def _date_sort_key(value):
    """Return a calendar key without changing the reported text or precision.

    Explicit offsets use UTC calendar fields; missing zones retain their
    floating civil fields, never the machine timezone. Mixed inputs therefore
    have deterministic calendar order, not an inferred common physical instant.
    Date-only and minute-only values precede finer times in the same period.
    """
    if not isinstance(value, str) or len(value) > 128:
        return None
    match = _DATE_VALUE.fullmatch(value.strip())
    if match is None:
        return None
    try:
        ordinal = date(int(match['year']), int(match['month'] or match['cn_month']),
                       int(match['day'] or match['cn_day'])).toordinal()
    except ValueError:
        return None
    if match['hour'] is None:
        return (ordinal, -1, 0, -1, 0)
    hour, minute = int(match['hour']), int(match['minute'])
    second = int(match['second']) if match['second'] is not None else -1
    if hour > 23 or minute > 59 or second > 59:
        return None
    zone = match['zone']
    if zone and zone != 'Z':
        offset = zone[1:].replace(':', '')
        offset_hour, offset_minute = int(offset[:2]), int(offset[2:])
        # RFC 3339's negative zero reports an unknown offset, not UTC.
        if offset_hour > 23 or offset_minute > 59 or zone[0] == '-' and offset == '0000':
            return None
        offset_minutes = (offset_hour * 60 + offset_minute) * (1 if zone[0] == '+' else -1)
        # Integer arithmetic also handles UTC normalization beyond years 1/9999
        # without overflowing a datetime or consulting the operating system.
        ordinal, day_minute = divmod(ordinal * 1440 + hour * 60 + minute - offset_minutes, 1440)
        hour, minute = divmod(day_minute, 60)
    nanosecond = int((match['fraction'] or '').ljust(9, '0'))
    return (ordinal, hour, minute, second, nanosecond)


def _stopped(stop):
    return bool(stop and (stop() if callable(stop) else stop.is_set()))


def _regex_indices(pattern, titles, *, stop=None, deadline=None):
    """Run only from a background thread; the process is killed and reaped on failure."""
    from . import resource_regex_worker
    from .resource_regex_worker import MAX_PATTERN, MAX_REQUEST, MAX_TITLES
    if not isinstance(pattern, str) or len(pattern) > MAX_PATTERN:
        raise ResourceRegexError('正则表达式过长或无效')
    if len(titles) > MAX_TITLES or any(not isinstance(t, str) or len(t) > 16384 for t in titles):
        raise ResourceRegexError('正则输入过多或过长')
    payload = json.dumps({'pattern': pattern, 'titles': titles}, ensure_ascii=True).encode('ascii')
    if len(payload) > MAX_REQUEST:
        raise ResourceRegexError('正则请求过大')
    if _stopped(stop):
        raise ResourceRegexCancelled('正则筛选已取消')
    end = min(deadline, time.monotonic() + 2.0) if deadline is not None else time.monotonic() + 2.0
    if end <= time.monotonic():
        raise ResourceRegexTimeout('正则筛选超时')
    command = ([sys.executable, '--resource-regex'] if getattr(sys, 'frozen', False) else
               [sys.executable, '-I', '-B', resource_regex_worker.__file__])
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    completed = threading.Event()
    outcome = []

    def exchange():
        try:
            outcome.append((process.communicate(input=payload), None))
        except BaseException as exc:
            outcome.append((None, exc))
        finally:
            completed.set()

    thread = threading.Thread(target=exchange, name='resource-regex-io', daemon=True)
    try:
        thread.start()
        while not completed.is_set():
            if _stopped(stop):
                raise ResourceRegexCancelled('正则筛选已取消')
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise ResourceRegexTimeout('正则筛选超时')
            completed.wait(min(remaining, 0.05))
        if _stopped(stop):
            raise ResourceRegexCancelled('正则筛选已取消')
        if time.monotonic() > end:
            raise ResourceRegexTimeout('正则筛选超时')
        if outcome[0][1] is not None:
            raise ResourceRegexError('正则筛选进程通信失败') from outcome[0][1]
        output, _ = outcome[0][0]
        if process.returncode != 0:
            raise ResourceRegexError('正则筛选进程失败')
        try:
            response = json.loads(output.decode('utf-8'))
            if not isinstance(response, dict):
                raise ValueError()
            if 'error' in response:
                raise ResourceRegexError('正则表达式无效：' + str(response['error']))
            indices = response['indices']
            if (not isinstance(indices, list) or any(type(i) is not int or i < 0 or i >= len(titles) for i in indices)
                    or indices != sorted(set(indices))):
                raise ValueError()
            return set(indices)
        except (ValueError, KeyError, UnicodeError, TypeError) as exc:
            if isinstance(exc, ResourceRegexError):
                raise
            raise ResourceRegexError('正则筛选进程返回无效数据') from exc
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        if thread.ident is not None:
            thread.join()
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()


def _merged_origins(*groups):
    """Preserve UI aliases without treating them as torrent identities."""
    unique = {}
    for group in groups:
        for key in group:
            if not isinstance(key, str) or len(key) > 256 or '\x00' in key:
                raise ValueError('资源选择标识无效')
            unique[key] = None
            if len(unique) > 256:
                raise ValueError('资源选择标识过多，无法安全合并')
    return tuple(unique)


def merge_hits(hits):
    """Merge identical DTO keys, preserving order and all reported sources.

    A hybrid's key is the DTO's v1 key; a separate v2-only key is not guessed
    to be equivalent. Conflicting nonempty metadata is kept from the first hit.
    """
    result = {}
    for hit in hits:
        if not isinstance(hit, ResourceHit):
            raise TypeError('需要 ResourceHit')
        old = result.get(hit.key)
        if old is None:
            result[hit.key] = replace(hit, sources=tuple(dict.fromkeys((*hit.sources, hit.source_name or hit.source_id))),
                                      origin_keys=_merged_origins(hit.origin_keys))
            continue
        sources = tuple(dict.fromkeys((*old.sources, *hit.sources, hit.source_name or hit.source_id)))
        result[hit.key] = replace(old, sources=sources, origin_keys=_merged_origins(old.origin_keys, hit.origin_keys),
            magnet=merge_magnet_endpoints(old.magnet, hit.magnet, max_length=MAX_DOWNLOAD_MAGNET),
            detail_url=old.detail_url or hit.detail_url,
            size_bytes=old.size_bytes if old.size_bytes is not None else hit.size_bytes,
            date_text=old.date_text or hit.date_text, raw_size=old.raw_size or hit.raw_size)
    return tuple(result.values())


def filter_hits(hits, keyword, options, *, stop=None, deadline=None):
    """Filter and stably sort loaded hits. Call from a worker when regex is set.

    The optional deadline is a monotonic-clock absolute time; regex matching
    has its own two-second maximum. Unknown size/date sort last both ways.
    """
    if options is None:
        options = SearchOptions()
    if not isinstance(options, SearchOptions):
        raise TypeError('需要 SearchOptions')
    if options.sort_by not in ('relevance', 'title', 'size', 'date'):
        raise ValueError('不支持的排序')
    if type(options.max_results) is not int or not 0 <= options.max_results <= MAX_RESULTS:
        raise ValueError('结果上限无效')
    keyword = keyword.strip().casefold()
    excluded = tuple(w.casefold() for w in options.exclude_words if w)
    min_day = _date_sort_key(options.date_after)[0] if (options.date_after or "").strip() and _date_sort_key(options.date_after) else None
    max_day = _date_sort_key(options.date_before)[0] if (options.date_before or "").strip() and _date_sort_key(options.date_before) else None
    if (options.date_after or "").strip() and min_day is None:
        raise ValueError("起始日期格式无效（需 YYYY-MM-DD）")
    if (options.date_before or "").strip() and max_day is None:
        raise ValueError("结束日期格式无效（需 YYYY-MM-DD）")
    want_formats = tuple(f.strip().lstrip(".").lower() for f in (options.formats or ()) if str(f).strip())
    max_size = options.maximum_size
    if max_size is not None and max_size > 0 and max_size < options.minimum_size:
        raise ValueError("最大大小不能小于最小大小")
    if want_formats:
        from .netdisk_search_models import FORMAT_CATEGORY_EXTENSIONS, extract_formats_and_category
    data = merge_hits(hits) if options.deduplicate else tuple(hits)
    found = []
    for hit in data:
        title = hit.title.casefold()
        if keyword and ((title != keyword) if options.exact else (keyword not in title)):
            continue
        if any(word in title for word in excluded):
            continue
        if hit.size_bytes is None:
            if not options.include_unknown_size:
                continue
        else:
            if hit.size_bytes < options.minimum_size:
                continue
            if max_size is not None and max_size > 0 and hit.size_bytes > max_size:
                continue
        if min_day is not None or max_day is not None:
            dkey = _date_sort_key(hit.date_text)
            if dkey is None:
                continue
            if min_day is not None and dkey[0] < min_day:
                continue
            if max_day is not None and dkey[0] > max_day:
                continue
        if want_formats:
            exts, cat = extract_formats_and_category(hit.title)
            matched = False
            for wf in want_formats:
                if wf in exts or wf == cat or (wf in FORMAT_CATEGORY_EXTENSIONS and any(e in FORMAT_CATEGORY_EXTENSIONS[wf] for e in exts)):
                    matched = True
                    break
            if not matched:
                continue
        found.append(hit)
    if options.regex:
        indices = _regex_indices(options.regex, [hit.title for hit in found], stop=stop, deadline=deadline)
        found = [hit for i, hit in enumerate(found) if i in indices]
    if options.sort_by == 'title':
        found.sort(key=lambda h: h.title.casefold(), reverse=options.descending)
    elif options.sort_by == 'size':
        known = [h for h in found if h.size_bytes is not None]
        unknown = [h for h in found if h.size_bytes is None]
        known.sort(key=lambda h: h.size_bytes, reverse=options.descending)
        found = known + unknown
    elif options.sort_by == 'date':
        keyed = [(_date_sort_key(h.date_text), h) for h in found]
        known = [(key, hit) for key, hit in keyed if key is not None]
        unknown = [hit for key, hit in keyed if key is None]
        known.sort(key=lambda pair: pair[0], reverse=options.descending)
        found = [hit for key, hit in known] + unknown
    return tuple(found[:options.max_results])
