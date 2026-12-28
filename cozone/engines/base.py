"""Engine interface plus helpers every engine can share.

An engine runs inside a worker process (one process per task) and reports
progress through ``Emitter`` (see core/events.py). Engines must:
  * save files under ``user_dir(spec, <user name or id>, account=<stable id>)`` (v0.12: engines/accounts.py)
  * call ``em.add_total(n)`` when they discover media, ``em.file(...)`` per file
  * honour ``spec.options`` (max_items, images, videos, file_workers, chunks, sleep)
  * raise ``NeedLogin`` when the content cannot be fetched without cookies
"""
from __future__ import annotations

import http.cookiejar
import io
import json
import os
import re
import threading
import time
import zlib
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

from ..core import durable
from ..core.errors import LOCAL_LABELS, DiskFullError, LocalError, NetworkDownError, local_kind
from ..core.events import Emitter
from ..core.models import TaskSpec
from ..core.task_state import RESERVE_TAG, free_space, gb_text, root_available

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")


class NeedLogin(Exception):
    """Raised when content needs a logged-in session (cookies)."""


class Engine:
    name = "base"

    def run(self, spec: TaskSpec, em: Emitter) -> None:  # pragma: no cover
        raise NotImplementedError


# ---------------------------------------------------------------- dry-run (probe) mode
# One task per worker process, so the task's ``TaskOptions.dry_run`` can be a process-wide flag:
# ``core/worker.run_worker`` sets it before the engine starts and ``MediaDownloader`` mirrors it.
# In dry-run an engine resolves / lists exactly as usual but writes no media file and no caption
# .txt; every planned file is reported as ``em.file("ok", path, "dry-run", dry_run=True)``.
DRY_RUN = False


def set_dry_run(on: bool) -> None:
    global DRY_RUN
    DRY_RUN = bool(on)


def is_dry_run(spec: Optional[TaskSpec] = None) -> bool:
    if spec is not None and bool(getattr(getattr(spec, "options", None), "dry_run", False)):
        return True
    return DRY_RUN


def report_planned(em: Emitter, path, exists: Optional[bool] = None, count: bool = False) -> bool:
    """Dry-run accounting for one planned file: ``skip`` when it exists, else ``ok`` + ``dry-run``.
    Returns True when the file existed (same contract as ``MediaDownloader.add``)."""
    path = Path(path)
    if count:
        em.add_total(1)
    existed = file_exists(path) if exists is None else bool(exists)
    if existed:
        em.file("skip", str(path), "已存在")
    else:
        em.file("ok", str(path), "dry-run", dry_run=True)
    return existed


# ---------------------------------------------------------------- quality / size caps (v0.8)
# ``TaskOptions.max_height``: the best video stream whose quality is <= the cap (0 = best available);
# when no stream fits, the smallest one is taken - a cap never makes a video disappear.
# A stream's "quality" is its ``p`` number: the platform's own label when it has one (Weibo
# ``quality_index`` 480 for a 540x888 file, Instagram ``FBQualityLabel``), else the **short side** of
# width x height (a portrait 720x1280 video is "720p", like every platform labels it), else the height.
# ``TaskOptions.max_file_mb``: a media file whose size is known before the download (format filesize,
# Content-Length / Content-Range of the first response) and larger than this is skipped:
# ``em.file("skip", path, "超过大小上限 N MB")``; no .part is left behind.  Unknown size = downloaded.
MB = 1024 * 1024


class TooLarge(Exception):
    """A media file is larger than ``options.max_file_mb`` (``str(e)`` = the skip message)."""


def _opts(spec_or_options):
    return getattr(spec_or_options, "options", spec_or_options)


def size_cap(spec_or_options) -> int:
    """``max_file_mb`` in bytes (0 = no limit)."""
    try:
        return max(0, int(getattr(_opts(spec_or_options), "max_file_mb", 0) or 0)) * MB
    except (TypeError, ValueError):
        return 0


def height_cap(spec_or_options) -> int:
    try:
        return max(0, int(getattr(_opts(spec_or_options), "max_height", 0) or 0))
    except (TypeError, ValueError):
        return 0


def cap_message(spec_or_options) -> str:
    return f"超过大小上限 {size_cap(spec_or_options) // MB} MB"


def over_size_cap(size, spec_or_options) -> bool:
    """True when ``size`` (bytes, None / 0 = unknown) is known and larger than ``max_file_mb``."""
    cap = size_cap(spec_or_options)
    try:
        return bool(cap and size and int(size) > cap)
    except (TypeError, ValueError):
        return False


def quality_of(width=0, height=0, label=None) -> int:
    """The ``p`` number of a video stream (see above): label ("720p" / 720) > short side > height."""
    if label not in (None, "", 0):
        m = re.search(r"(\d{3,4})", str(label))
        if m:
            return int(m.group(1))
    try:
        w, h = int(width or 0), int(height or 0)
    except (TypeError, ValueError):
        return 0
    if w > 0 and h > 0:
        return min(w, h)
    return max(w, h, 0)


def pick_quality(cands: list, max_height: int, q=lambda c: c["q"], rank=None):
    """-> (chosen, best) among ``cands`` (None, None when empty).

    ``best`` = highest ``q(c)`` (ties broken by ``rank(c)``, larger wins); ``chosen`` = the best
    candidate with ``q <= max_height`` or, when none fits, the **smallest** one; ``max_height <= 0``
    -> ``chosen is best``.  Candidates of unknown quality (``q == 0``) only count when no candidate
    has a known one."""
    cands = list(cands or [])
    if not cands:
        return None, None
    rk = rank or (lambda c: 0)
    known = [c for c in cands if (q(c) or 0) > 0]
    pool = known or cands
    best = max(pool, key=lambda c: (q(c) or 0, rk(c)))
    if max_height <= 0 or not known:
        return best, best
    fit = [c for c in pool if q(c) <= max_height]
    if fit:
        return max(fit, key=lambda c: (q(c), rk(c))), best
    lo = min(q(c) for c in pool)
    return max((c for c in pool if q(c) == lo), key=rk), best


def note_quality(em, max_height: int, chosen_q: int, best_q: int) -> None:
    """One log line per task when the quality cap changed the choice:
    「画质上限 720p：选择 720p（原画 1080p）」 (later videos of the task stay quiet)."""
    if not max_height or not chosen_q or not best_q or chosen_q == best_q or em is None:
        return
    try:
        if getattr(em, "_og_quality_noted", False):
            return
        em._og_quality_noted = True
    except Exception:  # noqa: BLE001  (an emitter double without attributes: log every time)
        pass
    if chosen_q <= max_height:
        em.log(f"画质上限 {max_height}p：选择 {chosen_q}p（原画 {best_q}p）")
    else:
        em.log(f"画质上限 {max_height}p：没有不高于 {max_height}p 的画质，选择最低的 {chosen_q}p（原画 {best_q}p）")


def add_media(dl, url, path, headers: Optional[dict] = None, size=None) -> bool:
    """``dl.add`` with the known ``size`` hint passed only when a size cap is active (downloader doubles
    in older tests take ``add(url, path, headers)``)."""
    if size and size_cap(dl.spec):
        return dl.add(url, path, headers=headers, size=size)
    return dl.add(url, path, headers=headers)


# ---------------------------------------------------------------- file names
_BAD =re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# zero-width / bidi control characters: invisible in a directory listing or they reverse the
# displayed order.  U+200C / U+200D (ZWNJ / ZWJ) are deliberately kept: they are part of emoji
# sequences and of Persian / Indic words, and dropping them would rename existing author folders.
_INVISIBLE = re.compile("[​‎‏‪-‮⁠-⁤﻿]")
# Windows reserved device names (also with any extension): CON, PRN, AUX, NUL, COM1-9, LPT1-9
_RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$", re.I)


def safe_name(name: str, max_len: int = 80) -> str:
    """A file-system safe single path segment.  Ordinary names come out unchanged (existing
    author folders keep their names); illegal characters become ``_``, whitespace is collapsed,
    trailing / leading dots and spaces are removed (also after the length cut), zero-width and
    bidi controls are dropped and reserved device names get a ``_`` prefix."""
    name = _BAD.sub("_", _INVISIBLE.sub("", str(name)))
    name = re.sub(r"\s+", " ", name).strip(" .")
    if len(name) > max_len:
        name = name[:max_len].rstrip(" .")
    if _RESERVED.match(name):
        name = "_" + name
    return name or "_"


def user_dir(spec: TaskSpec, user: str, account: str = "", create: bool = True) -> Optional[Path]:
    """The author folder ``<out_dir>/<platform>/<user>`` (``accounts.author_folder``): ``account`` = the author's
    stable id on 抖音 / B站 / 微博 / 小红书 ('' elsewhere).  Created unless dry run; ``create=False`` -> None when
    there is no such folder."""
    from . import accounts                     # (late: accounts imports this module)
    return accounts.author_folder(spec, user, account, create)


# ---------------------------------------------------------------- cookies
_COOKIE_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})


def _cookie_domain_allowed(domain: str, allowed_domains: tuple[str, ...]) -> bool:
    dom = str(domain or "").strip().lower().lstrip(".")
    if not dom:
        return False
    if dom in _COOKIE_LOOPBACK_HOSTS:
        return True
    for allowed in allowed_domains:
        a = str(allowed or "").strip().lower().lstrip(".")
        if a and (dom == a or dom.endswith("." + a)):
            return True
    return False


def _filter_cookiejar_for_platform(jar: http.cookiejar.CookieJar, spec: TaskSpec | dict | None) -> http.cookiejar.CookieJar:
    if isinstance(spec, dict) or spec is None:
        return jar
    platform = str(getattr(spec, "platform", "") or "").strip().lower()
    if not platform:
        return jar
    from ..core import cookies as _cookies

    allowed = _cookies.SESSION_DOMAINS.get(platform)
    if not allowed:
        return jar
    to_drop = [
        (ck.domain, ck.path, ck.name)
        for ck in jar
        if not _cookie_domain_allowed(ck.domain, allowed)
    ]
    for dom, ck_path, name in to_drop:
        try:
            jar.clear(dom, ck_path, name)
        except KeyError:
            pass
    return jar


def load_cookiejar(spec: TaskSpec | dict | None) -> Optional[http.cookiejar.CookieJar]:
    """Return a cookie jar from spec.cookies (or a cookie_spec dict), or None when no cookies are configured."""
    c = (spec if isinstance(spec, dict) else getattr(spec, "cookies", None)) or {}
    if c.get("file") and os.path.exists(c["file"]):
        path = c["file"]
        raw = Path(path).read_text(encoding="utf-8-sig", errors="replace")
        sanitized: list[str] = []
        httponly_keys: set[tuple[str, str, str]] = set()
        for line in raw.splitlines():
            stripped = line.lstrip()
            if stripped[:10].lower() == "#httponly_":
                body = stripped[10:]
                parts = body.split("\t")
                if len(parts) >= 7:
                    dom, _sub, ck_path, _sec, _exp, name = parts[:6]
                    if not name:
                        name = parts[6]
                    httponly_keys.add((dom.lower(), ck_path, name))
                sanitized.append(body)
            else:
                sanitized.append(line)
        jar = http.cookiejar.MozillaCookieJar()
        jar._really_load(io.StringIO("\n".join(sanitized) + "\n"), path,
                         ignore_discard=True, ignore_expires=True)
        for ck in jar:
            if (ck.domain.lower(), ck.path, ck.name) in httponly_keys:
                ck._rest["HttpOnly"] = None
            # expiry 0 = a session cookie (the login helper writes 0 for those, so do many exporters):
            # MozillaCookieJar loads it as expired, and requests never sends an expired cookie
            if ck.expires is not None and ck.expires <= 0:
                ck.expires, ck.discard = None, True
        return jar
    if c.get("browser"):
        from yt_dlp.cookies import extract_cookies_from_browser
        jar = extract_cookies_from_browser(c["browser"])
        return _filter_cookiejar_for_platform(jar, spec) if jar is not None else None
    return None


def make_session(spec: TaskSpec, headers: Optional[dict] = None):
    import requests
    from requests.adapters import HTTPAdapter

    s = requests.Session()
    s.trust_env = False
    # chunked downloads open several connections to one host at a time
    for scheme in ("http://", "https://"):
        s.mount(scheme, HTTPAdapter(pool_connections=16, pool_maxsize=32))
    s.headers["User-Agent"] = DEFAULT_UA
    if headers:
        s.headers.update(headers)
    if spec.proxy:
        s.proxies = {"http": spec.proxy, "https": spec.proxy}
    jar = load_cookiejar(spec)
    if jar is not None:
        for ck in jar:
            s.cookies.set_cookie(ck)
    else:
        # anonymous task: start as the visitor this platform saw last time, and keep whatever visitor
        # cookies this session collects for the next task (core/visitor.py; never mixed with a login)
        from ..core import visitor
        visitor.apply(s, spec.platform)
        visitor.track(s, spec.platform)
    return s


# ---------------------------------------------------------------- downloader
class SlowNode(Exception):
    """Raised inside a transfer when the current CDN node is too slow and another URL is available."""


class _Preempt(Exception):
    """P7 watchdog: a single-URL range stalled below the absolute floor; reconnect from the received offset.

    Not a failure (does not spend the retry budget); capped per range so a genuinely dead link still fails."""


class _NoRange(Exception):
    """A server answered a mid-file Range request with a full body (200)."""


class _Mismatch(Exception):
    """A mirror serves a file of a different size than the one being downloaded."""


class _Refused(Exception):
    """v0.14, only for a ``fetch(..., refresh=...)``: the server refused this file's link (HTTP 403 / 410, or a 404
    once the link's ``expire`` time has passed).  ``error`` is the HTTP error; ``parallel``: a range request of a
    parallel chunked download got it."""

    def __init__(self, msg: str, error: Optional[BaseException] = None, parallel: bool = False):
        super().__init__(msg)
        self.error = error
        self.parallel = parallel


class RateLimiter:
    """Token bucket shared by every stream (parallel files and byte ranges) of one task.

    ``throttle(n)`` is called after ``n`` bytes were received; when the bucket runs into debt
    the calling thread sleeps until the debt is paid, so the sum of all streams stays at about
    ``rate`` bytes/s.  Idle time only earns up to one second of credit (no large bursts).
    ``rate <= 0`` disables the limiter (``throttle`` returns at once).
    """

    def __init__(self, rate: float, *, control=None):
        self._control = control
        self.rate = float(rate or 0)
        self.burst = self.rate                     # at most 1 s of credit
        self._tokens = 0.0
        self._ts = time.monotonic()
        self._lock = threading.Lock()

    @property
    def active(self) -> bool:
        return self.rate > 0

    def throttle(self, n: int) -> None:
        if self.rate <= 0 or n <= 0:
            return
        with self._lock:
            now = time.monotonic()
            self._tokens = min(self.burst, self._tokens + (now - self._ts) * self.rate)
            self._ts = now
            self._tokens -= n
            wait = -self._tokens / self.rate if self._tokens < 0 else 0.0
        # Each caller owns the deadline reserved under the shared debt lock.
        # Later reservations must not postpone an earlier caller indefinitely.
        deadline = now + wait
        while True:
            if self._control is not None:
                self._control.check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            interval = min(remaining, 5.0)
            if self._control is not None:
                self._control.wait(interval)
                self._control.check()
            else:
                time.sleep(interval)


# ------------------------------------------------------------ .part sidecar
# ``<name>.part.json`` next to a ``.part`` records where the partial data came from, so a later
# process never splices it with a different file:
#   {"total": <full size or null>, "host": <netloc>, "etag": <normalised ETag or null>,
#    "last_modified": <header or null>,
#    "chunks": [[start, end, done], ...], "crc": [crc32 of the last TAIL bytes of each range | null]}
# ``chunks`` / ``crc`` exist only for a parallel (byte-range) download.
TAIL = 64 * 1024            # bytes at the end of every range whose CRC32 is kept in the chunk table
ZERO_PROBE = 1024           # legacy tables (no CRC): this many trailing zero bytes mean "lost buffer"


def _read_side(side: Path) -> Optional[dict]:
    try:
        if not side.exists():
            return None
        d = json.loads(side.read_text("utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _write_side(side: Path, text: str) -> bool:
    tmp = durable.tmp_path(side)
    try:
        tmp.write_text(text, "utf-8")
        durable._replace(tmp, side, retries=durable.BACKGROUND_RETRIES, max_wait=durable.BACKGROUND_MAX_WAIT)
        return True
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _host_of(url: str) -> str:
    try:
        return (urlsplit(url).netloc or "").lower()
    except ValueError:
        return ""


def _norm_etag(value) -> Optional[str]:
    if not value:
        return None
    v = str(value).strip()
    if v[:2].upper() == "W/":
        v = v[2:]
    return v.strip().strip('"') or None


def _source_meta(url: str, headers) -> dict:
    """host + validators of the response that is about to be written into the .part."""
    return {"host": _host_of(url), "etag": _norm_etag(headers.get("ETag")),
            "last_modified": str(headers.get("Last-Modified") or "").strip() or None}


def _meta_of(info: dict) -> dict:
    return {"host": str(info.get("host") or "").lower(), "etag": _norm_etag(info.get("etag")),
            "last_modified": str(info.get("last_modified") or "").strip() or None}


def _source_differs(meta: Optional[dict], url: str, headers) -> bool:
    """True when ``url`` points at the very host the .part was written from and that host now
    serves a different entity (ETag / Last-Modified changed).  Another host (a mirror) cannot
    be compared by validators; for mirrors only the total size is checked (as before).

    Callers apply this only to a ``.part`` / chunk table **left by an earlier process**: inside
    one task the downloader rotates through the mirror set of one file, and a CDN front host
    (Douyin ``www.douyin.com/aweme/v1/play/``) answers every request from another node with
    its own ETag for identical bytes - there the identical Content-Length is the check."""
    if not meta or not meta.get("host") or meta["host"] != _host_of(url):
        return False
    now = _source_meta(url, headers)
    return any(meta.get(k) and now.get(k) and meta[k] != now[k] for k in ("etag", "last_modified"))


class _ChunkMap:
    """Chunk table of a parallel download, persisted next to the .part file as
    ``<name>.part.json`` so an interrupted download resumes exactly where each
    range stopped. ``chunks`` is a list of ``[start, end, done]`` (end exclusive).

    ``done`` is advanced only after the bytes left the Python write buffer (``advance`` is
    called after ``flush()``), the file is ``fsync``-ed before the table is saved, and the
    CRC32 of the last ``TAIL`` bytes of every range is stored with it: on resume the tail of
    each range is verified and a range whose data is missing (killed before the data reached
    the disk) restarts from its beginning instead of leaving a hole in a "complete" file."""

    SAVE_INTERVAL = 1.0

    def __init__(self, total: int, chunks: list, meta: Optional[dict] = None, strict: bool = False):
        self.total = int(total)
        self.chunks = [[int(a), int(b), int(c)] for a, b, c in chunks]
        self.tails: list[bytes] = [b""] * len(self.chunks)    # last <= TAIL bytes written per range
        self.meta = dict(meta or {})                          # host / etag / last_modified of the source
        self.reset: list[int] = []                            # ranges restarted by load()
        # strict: the table was left by an earlier process -> same-host validators are compared on
        # every range request (a table built by this process trusts the mirror set + total size)
        self.strict = bool(strict)
        self.lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._seq = 0
        self._written_seq = 0
        self._saved = 0.0

    @classmethod
    def build(cls, have: int, total: int, n: int, meta: Optional[dict] = None) -> "_ChunkMap":
        chunks = [[0, have, have]] if have else []
        rem = total - have
        n = max(1, min(n, rem // (1024 * 1024) or 1))     # at least ~1 MB per range
        size = -(-rem // n)
        pos = have
        while pos < total:
            end = min(total, pos + size)
            chunks.append([pos, end, 0])
            pos = end
        return cls(total, chunks, meta)

    @classmethod
    def load(cls, info: dict, part: Path) -> Optional["_ChunkMap"]:
        """The map described by sidecar ``info``, or None when it does not fit the .part file.
        Ranges whose tail does not verify (CRC mismatch, or all zeros for a table without CRCs)
        are reset to ``done = 0`` and listed in ``reset``."""
        try:
            m = cls(info["total"], info["chunks"], _meta_of(info), strict=True)
            if (m.total <= 0 or not m.chunks or not part.exists() or part.stat().st_size != m.total
                    or any(not (0 <= c[0] <= c[0] + c[2] <= c[1] <= m.total) for c in m.chunks)):
                return None
            crcs = info.get("crc") if isinstance(info.get("crc"), list) else []
            with open(part, "rb") as f:
                for i, c in enumerate(m.chunks):
                    if c[2] <= 0:
                        continue
                    n = min(c[2], TAIL)
                    f.seek(c[0] + c[2] - n)
                    tail = f.read(n)
                    want = crcs[i] if i < len(crcs) else None
                    if want is not None:
                        ok = len(tail) == n and (zlib.crc32(tail) & 0xFFFFFFFF) == int(want)
                    else:                                  # legacy table: a run of zeros = lost buffer
                        probe = tail[-ZERO_PROBE:]
                        ok = len(tail) == n and probe.count(0) < len(probe)
                    if ok:
                        m.tails[i] = tail
                    else:
                        c[2] = 0
                        m.reset.append(i)
            return m
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def prime(self, part: Path) -> None:
        """Read the tails of already-present ranges from ``part`` (a .part converted to chunked)."""
        try:
            with open(part, "rb") as f:
                for i, c in enumerate(self.chunks):
                    if c[2] > 0 and not self.tails[i]:
                        n = min(c[2], TAIL)
                        f.seek(c[0] + c[2] - n)
                        self.tails[i] = f.read(n)
        except OSError:
            pass

    def advance(self, ci: int, block: bytes) -> int:
        """Record ``block`` as written (and flushed) for range ``ci``; returns the overall done count."""
        with self.lock:
            c = self.chunks[ci]
            c[2] += len(block)
            t = self.tails[ci]
            self.tails[ci] = block[-TAIL:] if len(block) >= TAIL else (t + block)[-TAIL:]
            return sum(x[2] for x in self.chunks)

    def done(self) -> int:
        with self.lock:
            return sum(c[2] for c in self.chunks)

    def complete(self) -> bool:
        return all(c[2] >= c[1] - c[0] for c in self.chunks)

    def _write_side(self, side: Path, text: str, seq: int) -> None:
        with self._io_lock:
            if seq <= self._written_seq:
                return
            if _write_side(side, text):
                self._written_seq = seq

    def save(self, side: Path, force: bool = False, fsync_fd: Optional[int] = None) -> None:
        """Persist the table (throttled to one write per ``SAVE_INTERVAL`` unless ``force``).
        With ``fsync_fd`` the .part is synced to disk first, so the table never claims bytes the
        file does not hold (the table is replaced atomically after the data)."""
        with self.lock:
            now = time.monotonic()
            if not force and now - self._saved < self.SAVE_INTERVAL:
                return
            self._saved = now
            self._seq += 1
            seq = self._seq
            data = json.dumps({"total": self.total, "chunks": [list(c) for c in self.chunks],
                               "crc": [(zlib.crc32(t) & 0xFFFFFFFF) if (t and c[2] > 0) else None
                                       for t, c in zip(self.tails, self.chunks, strict=False)],
                               **self.meta})
        if fsync_fd is not None:
            try:
                os.fsync(fsync_fd)
            except OSError:
                pass
        self._write_side(side, data, seq)


# back-off between download attempts / mirrors: 0.8×2^(n-1) seconds capped at 30; a Retry-After header takes
# priority (capped at 120s).  Module constants so the offline tests can shrink them (tests/conftest.py) instead of
# waiting per failing-server test.
RETRY_BACKOFF_STEP = 0.8
RETRY_BACKOFF_MAX = 30.0


def _retry_sleep(attempt: int, retry_after: Optional[float] = None) -> None:
    from ..core.download_resilience import retry_delay
    time.sleep(retry_delay(attempt, retry_after=retry_after,
                           base=RETRY_BACKOFF_STEP, cap=RETRY_BACKOFF_MAX))


def _retry_after_of(error) -> Optional[float]:
    """A Retry-After header carried by an HTTP error's response, in seconds (None when absent)."""
    from ..core.download_resilience import parse_retry_after
    headers = getattr(getattr(error, "response", None), "headers", None)
    if headers is None:
        return None
    try:
        return parse_retry_after(headers.get("Retry-After"))
    except Exception:  # noqa: BLE001 - a malformed header must not break the retry loop
        return None


# ------------------------------------------------------------ v0.14 sparse .part files
# The .part of a chunked download is preallocated sparse on a local volume that supports it (NTFS): FSCTL_SET_SPARSE,
# then SetEndOfFile sets the length at once and nothing is allocated - f.truncate writes zeros (about 2 s per GiB on
# this machine) and makes every later fsync slow.  The ranges take their space as their data arrives.  exFAT / FAT32 /
# network drives, other systems and any failure use f.truncate as before.  A complete file is made an ordinary one
# again before it gets its name.
FSCTL_SET_SPARSE = 0x000900C4
FILE_ATTRIBUTE_SPARSE_FILE = 0x200
FILE_SUPPORTS_SPARSE_FILES = 0x40
DRIVE_REMOTE = 4
_sparse_volumes: dict[str, bool] = {}
_k32 = None


def _kernel32():
    """kernel32 with the signatures used here (loaded once), None outside Windows."""
    global _k32
    if _k32 is None and os.name == "nt":
        import ctypes
        from ctypes import wintypes

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                      wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        k.DeviceIoControl.restype = wintypes.BOOL
        k.SetFilePointerEx.argtypes = [wintypes.HANDLE, ctypes.c_longlong, ctypes.POINTER(ctypes.c_longlong),
                                       wintypes.DWORD]
        k.SetFilePointerEx.restype = wintypes.BOOL
        k.SetEndOfFile.argtypes = [wintypes.HANDLE]
        k.SetEndOfFile.restype = wintypes.BOOL
        k.GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        k.GetVolumePathNameW.restype = wintypes.BOOL
        k.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        k.GetDriveTypeW.restype = wintypes.UINT
        k.GetVolumeInformationW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
                                            ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                                            ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD]
        k.GetVolumeInformationW.restype = wintypes.BOOL
        _k32 = k
    return _k32


def sparse_capable(path) -> bool:
    """True when the folder of ``path`` lies on a local volume that supports sparse files (cached per volume)."""
    k = _kernel32()
    if k is None:
        return False
    import ctypes
    from ctypes import wintypes

    folder = os.path.dirname(os.path.abspath(str(path))) or str(path)
    buf = ctypes.create_unicode_buffer(1024)
    if not k.GetVolumePathNameW(folder, buf, len(buf)):
        return False
    root = buf.value
    hit = _sparse_volumes.get(root.lower())
    if hit is not None:
        return hit
    ok = False
    if k.GetDriveTypeW(root) != DRIVE_REMOTE:
        flags = wintypes.DWORD()
        fs = ctypes.create_unicode_buffer(64)
        if k.GetVolumeInformationW(root, None, 0, None, None, ctypes.byref(flags), fs, len(fs)):
            ok = bool(flags.value & FILE_SUPPORTS_SPARSE_FILES)
    _sparse_volumes[root.lower()] = ok
    return ok


def _set_sparse(f, on: bool = True) -> bool:
    """FSCTL_SET_SPARSE on the open file ``f`` (``on=False`` clears the flag); False when it failed."""
    k = _kernel32()
    if k is None:
        return False
    import ctypes
    import msvcrt
    from ctypes import wintypes

    handle = msvcrt.get_osfhandle(f.fileno())
    n = wintypes.DWORD()
    if on:
        return bool(k.DeviceIoControl(handle, FSCTL_SET_SPARSE, None, 0, None, 0, ctypes.byref(n), None))
    flag = ctypes.c_ubyte(0)                     # FILE_SET_SPARSE_BUFFER {SetSparse = FALSE}
    return bool(k.DeviceIoControl(handle, FSCTL_SET_SPARSE, ctypes.byref(flag), 1, None, 0, ctypes.byref(n), None))


def _set_length(f, size: int) -> bool:
    """SetEndOfFile at ``size`` (writes nothing; on a sparse file nothing is allocated); False when it failed."""
    k = _kernel32()
    if k is None:
        return False
    import msvcrt

    handle = msvcrt.get_osfhandle(f.fileno())
    return bool(k.SetFilePointerEx(handle, int(size), None, 0) and k.SetEndOfFile(handle))


def preallocate(f, size: int, sparse: bool) -> bool:
    """Give the open .part ``f`` its full length ``size``: sparse when ``sparse`` (the volume supports it) and that
    works, else ``f.truncate`` as in v0.13.  True when the file is sparse now."""
    if sparse:
        try:
            f.flush()
            if _set_sparse(f) and _set_length(f, size):
                return True
        except (OSError, ValueError, AttributeError):
            pass
    f.truncate(size)
    return is_sparse(getattr(f, "name", ""))


def is_sparse(path) -> bool:
    """True when ``path`` is a sparse file (False when it is none, or does not exist)."""
    try:
        return bool(getattr(os.stat(path), "st_file_attributes", 0) & FILE_ATTRIBUTE_SPARSE_FILE)
    except (OSError, TypeError, ValueError):
        return False


def _hollow(part: Path, info: dict) -> bool:
    """v0.14 review core-5: a .part with a single-stream sidecar that cannot be the prefix it claims - sparse (only a
    chunked download makes one: its table was never written), or as long as the whole file with zeros at its end (a
    chunked attempt killed between its preallocation and its table, also v0.13's truncate)."""
    if is_sparse(part):
        return True
    try:
        total, size = int(info.get("total") or 0), part.stat().st_size
        if not total or size != total:
            return False
        with open(part, "rb") as f:
            f.seek(max(0, size - ZERO_PROBE))
            tail = f.read(ZERO_PROBE)
        return bool(tail) and tail.count(0) == len(tail)
    except (OSError, ValueError, TypeError):
        return False


def _clear_sparse(path) -> bool:
    """Make a complete sparse file an ordinary one; True when it worked (a failure changes nothing else)."""
    try:
        with open(path, "r+b") as f:
            return _set_sparse(f, on=False)
    except OSError:
        return False


class _Pending:
    """v0.14: the bytes the sparse .part files of one task still have to write (one registry per task, kept on its
    emitter).  A sparse file takes its space as its data arrives, so the 保留空间 check of the task's next file counts
    them - as the zero-filled .part of v0.13 had taken that space at once."""

    def __init__(self):
        self.lock = threading.Lock()
        self._left: dict = {}                    # key -> int or a callable that returns the bytes still to write

    def total(self, exclude=None) -> int:
        """(with ``lock`` held) The bytes still to write of every file but ``exclude``."""
        n = 0
        for key, left in self._left.items():
            if key is exclude:
                continue
            try:
                n += max(0, int(left() if callable(left) else left))
            except Exception:  # noqa: BLE001 - a count that cannot be read counts nothing
                pass
        return n

    def put(self, key, left) -> None:
        """(with ``lock`` held)"""
        self._left[key] = left

    def drop(self, key) -> None:
        with self.lock:
            self._left.pop(key, None)


_pending_lock = threading.Lock()


def _pending_of(em) -> _Pending:
    """The task's registry, kept on its emitter (``em.side()`` and every downloader of the task share it)."""
    with _pending_lock:
        reg = getattr(em, "_og_pending", None)
        if isinstance(reg, _Pending):
            return reg
        reg = _Pending()
        try:
            em._og_pending = reg
        except Exception:  # noqa: BLE001 - an emitter double without attributes: this downloader only
            pass
        return reg


REFUSED_STATUS = (403, 410, 412)


def _expired(url: str) -> bool:
    """True when ``url`` carries an ``expire`` / ``expires`` time (Unix seconds) that has passed."""
    try:
        from urllib.parse import parse_qs

        q = parse_qs(urlsplit(url).query)
    except ValueError:
        return False
    for k in ("expire", "expires"):
        v = (q.get(k) or [""])[0]
        if v.isdigit():
            return time.time() > int(v)
    return False


def _check_refused(r, url: str, parallel: bool = False) -> None:
    """With ``refresh``: raise :class:`_Refused` when the response refuses ``url`` (403 / 410 / 412, or a 404 of an
    expired link).  A plain 404 of a link without an expiry is a genuine missing resource, not a refusal."""
    if r.status_code in REFUSED_STATUS or (r.status_code == 404 and _expired(url)):
        try:
            r.raise_for_status()
        except Exception as err:  # noqa: BLE001 - requests.HTTPError
            raise _Refused(f"HTTP {r.status_code}", err, parallel) from err
        raise _Refused(f"HTTP {r.status_code}", None, parallel)


class MediaDownloader:
    """Parallel file downloader with resume (HTTP Range on .part files), fallback
    URLs for the same file (CDN mirrors / lower qualities), chunked parallel
    transfer of big files and skip-if-exists.

    usage:
        dl = MediaDownloader(spec, em, session)
        dl.add(url_or_list_of_urls, folder / "name.jpg", headers={"Referer": ...})
        dl.wait()

    * A failed or interrupted transfer is resumed from the .part file when the
      server honours Range (206); otherwise it restarts. A ``.part`` left by a
      previous run is reused the same way -- its ``.part.json`` sidecar records the
      source's total size, host and ETag / Last-Modified; when the server now
      reports another size, or the same host serves other validators, the leftover
      is discarded and the download starts over (two different files are never
      spliced, not even across processes).
    * When several URLs are given and the current one delivers less than
      ``MIN_SPEED`` for ``SLOW_WINDOW`` seconds, the next URL is tried at once
      (the partial data is kept if the mirror serves the same file size).
    * Files of at least ``CHUNK_MIN`` bytes on a Range-capable server are split
      into ``spec.options.chunks`` byte ranges downloaded concurrently (each
      range rotates URLs / switches slow nodes on its own). The chunk table is
      kept in ``<name>.part.json`` so an interrupted download resumes exactly.
      Connections per task are capped at ``MAX_CONNECTIONS`` (file_workers x
      chunks), and servers answering 200 / without a length use one stream.
    * ``spec.options.speed_limit_kb > 0`` throttles the sum of all streams of
      this task through one shared :class:`RateLimiter`; the slow-node switch
      is disabled then (a throttled stream is slow on purpose).
    * ``spec.options.dry_run`` (probe mode): ``add`` / ``download`` / ``submit`` report
      every planned file (``skip`` when it exists, else ``ok`` + ``"dry-run"`` with
      ``dry_run=True`` on the event) and open no connection; ``fetch`` returns at once
      without creating the file.
    * v0.12 this machine's problems: before each file the drive must keep ``spec.options.min_free_mb`` (保留空间,
      0 = no check) free, with the file's size when it is known (a hint, else Content-Length); a full disk (ENOSPC,
      WinError 112, ...) is never retried and a network that is down (``core.errors.is_network_down``, after the usual
      retries) stops the task: the error goes to ``em.stop_local`` (``Emitter.local_error``), every other file of the
      pool is reported ``fail`` with ``local=True`` without a request, and ``add`` / ``submit`` / ``wait`` / ``fetch``
      raise the ``DiskFullError`` / ``NetworkDownError`` from then on, so the engine stops and the worker records the
      gap (``LOCAL_CUT_REASON``).  Such files are never given up.  A file error while the download drive itself is gone
      (``root_available``: USB disk unplugged, share dropped) stops the task the same way as ``LocalError`` ``root``.
    * v0.14 (a declared change for every platform): the .part of a chunked download is sparse where the volume allows
      it (``preallocate``), so it takes its space as the data arrives.  Therefore a full disk keeps a sparse chunked
      .part and its chunk table (the next attempt resumes there; the task waits at the disk gate) - a single-stream
      .part still goes - and the 保留空间 check of a file also counts what the task's other sparse files still have to
      write (``_Pending``).  A .part + chunk table of v0.13 resumes as before.
    * v0.14 ``fetch(..., refresh=callable)`` (YouTube): when the server refuses the link (403 / 410, or a 404 once its
      ``expire`` time has passed) ``refresh()`` is called once for fresh links of the same file and the download goes
      on from the .part and its table; when the ranges of a parallel download are still refused, the rest of the file
      is fetched one range at a time on one connection; after the last failure the .part stays.  Without ``refresh``
      nothing of this happens.
    """

    MIN_SPEED = 150 * 1024      # bytes/s
    SLOW_WINDOW = 12.0          # seconds
    CHUNK_MIN = 8 * 1024 * 1024  # smallest file worth splitting
    MAX_CONNECTIONS = 16        # per task: file_workers * chunks
    # a range is fetched in fresh requests of at most this size: some CDNs (Bilibili)
    # throttle a long-lived connection to ~100 KB/s after an initial burst
    REQUEST_MAX = 4 * 1024 * 1024
    BLOCK = 256 * 1024

    def __init__(self, spec: TaskSpec, em: Emitter, session=None, retries: int = 3):
        self.spec = spec
        self.em = em
        self._owns_session = session is None
        self.session = make_session(spec) if self._owns_session else session
        self._closed = False
        self.retries = retries
        self.timeout = spec.options.timeout
        workers = max(1, spec.options.file_workers)
        self.pool = ThreadPoolExecutor(max_workers=workers)
        want = max(1, int(getattr(spec.options, "chunks", 1) or 1))
        self.chunks = max(1, min(want, self.MAX_CONNECTIONS // workers))
        self.added = 0
        self._lock = threading.Lock()
        self.dry_run = is_dry_run(spec)
        # optional speed limit (options.speed_limit_kb), shared by all streams of this task
        limit_kb = int(getattr(spec.options, "speed_limit_kb", 0) or 0)
        from .bandwidth_runtime import active_budget
        media_budget = active_budget()
        self.limiter = media_budget or RateLimiter(limit_kb * 1024, control=getattr(em, "control", None))
        if media_budget is not None:
            self.block = media_budget.quantum
            self.min_speed = 0.0
        elif self.limiter.active:
            # smaller reads keep the throttle smooth (several sleeps per second instead of one long one)
            self.block = max(32 * 1024, min(self.BLOCK, int(self.limiter.rate // 4)))
            # a throttled stream is slow by design: never mistake it for a slow CDN node
            self.min_speed = 0.0
        else:
            self.block = self.BLOCK
            self.min_speed = self.MIN_SPEED
        # options.max_file_mb in bytes (0 = no limit): see TooLarge / check_size
        self.max_bytes = size_cap(spec)
        # v0.12: options.min_free_mb in bytes (0 = no check), the free space last read (1 s) and the local stop
        try:
            self.reserve = max(0, int(getattr(spec.options, "min_free_mb", 0) or 0)) * MB
        except (TypeError, ValueError):
            self.reserve = 0
        self._room: Optional[tuple] = None          # (monotonic time, free_space result) of the last look
        self.local_error: Optional[LocalError] = None
        self._pending = _pending_of(em)             # v0.14: what the task's sparse .part files still have to write

    # ------------------------------------------------------------ v0.12: this machine's problems
    def stopped(self) -> Optional[LocalError]:
        """The full disk / network down that stopped this task (this downloader's or another one's), else None."""
        if self.local_error is not None:
            return self.local_error
        err = getattr(self.em, "local_error", None)
        return err if isinstance(err, LocalError) else None

    def _stop(self, err: BaseException) -> LocalError:
        """``err`` (this machine's problem) stops the task: the first one is kept (also on the emitter).  Returns
        ``err`` as a LocalError to raise (the original text kept)."""
        le = err if isinstance(err, LocalError) else None
        if le is None:
            cls = DiskFullError if local_kind(err) == "disk" else NetworkDownError
            le = cls(f"{LOCAL_LABELS[cls.local]}：{type(err).__name__}: {err}")
            le.__cause__ = err
        with self._lock:
            first = self.local_error is None
            if first:
                self.local_error = le
        stop = getattr(self.em, "stop_local", None)
        if first and callable(stop):
            try:
                stop(le)
            except Exception:  # noqa: BLE001 - an emitter double
                pass
        if first:
            self.em.warn(f"{LOCAL_LABELS.get(le.local, '本机问题')}：本任务停止下载，"
                         f"已下载的文件保留，问题解决后自动继续（{str(le)[:160]}）")
        return le

    def _gone(self, err: BaseException) -> Optional[LocalError]:
        """A file error while the download drive itself is gone (USB disk unplugged, share dropped): this machine's
        problem ``root`` (the task waits for the drive, the file is no failed file).  None for anything else."""
        if not isinstance(err, OSError) or isinstance(err, (ConnectionError, TimeoutError, LocalError)):
            return None
        try:
            import requests
            if isinstance(err, requests.exceptions.RequestException):
                return None                     # (the network, not the drive)
        except ImportError:
            pass
        if root_available(self.spec.out_dir):
            return None
        le = LocalError(f"{LOCAL_LABELS['root']}：{type(err).__name__}: {err}", local="root")
        le.__cause__ = err
        return le

    def _raise_if_stopped(self) -> None:
        stop = self.stopped()
        if stop is not None:
            raise type(stop)(str(stop), local=stop.local)          # a fresh one (raised in several threads)

    def _check_room(self, need=0, hold: Optional[tuple] = None) -> None:
        """保留空间: raise ``DiskFullError`` when writing ``need`` more bytes would leave less than ``min_free_mb`` on
        the download drive.  Numbers that cannot be read never stop anything.
        v0.14: what the task's other sparse .part files still have to write counts as taken (``_Pending``; with none
        in flight the check and its text are as before); ``hold`` = ``(key, bytes left or a callable)`` registers this
        file there when it passes, in the same step."""
        if not self.reserve:
            return
        now = time.monotonic()
        with self._lock:
            last = self._room
        if last is not None and now - last[0] <= 1.0:
            got = last[1]
        else:
            got = free_space(self.spec.out_dir)
            with self._lock:
                self._room = (now, got)
        if got is None:
            return
        try:
            need = max(0, int(need or 0))
        except (TypeError, ValueError):
            need = 0
        with self._pending.lock:
            free = got[0] - self._pending.total(exclude=hold[0] if hold else None)
            fits = free - need >= self.reserve
            if fits and hold is not None:
                self._pending.put(*hold)
        if not fits:
            size = gb_text(need) if need >= 1024 * MB else f"{max(1, round(need / MB))} MB"
            what = f"，这个文件需要 {size}，下载后会" if need else "，"
            # (RESERVE_TAG: the scheduler tells this refusal from a disk that is really full)
            text = f"磁盘空间不足：剩余 {gb_text(free)}{what}{RESERVE_TAG} {gb_text(self.reserve)}"
            raise self._stop(DiskFullError(text))

    def add(self, url, path: Path, headers: Optional[dict] = None, size: Optional[int] = None,
            refresh: Optional[Callable] = None) -> bool:
        """Queue one file (``url`` may be a list of alternatives, best first).
        Returns True when the file already exists (it will be reported as skipped).

        ``size``: the file size when the platform tells it up front (only used for the
        ``max_file_mb`` cap).  A file over the cap is reported as ``skip`` "超过大小上限 N MB" at once;
        otherwise the first response's Content-Length decides (dry-run probes it with a HEAD request).
        ``refresh``: optional per-file hook (as in ``fetch``) giving a refused expired link one re-resolve.
        v0.12: raises the ``LocalError`` that stopped the task (see the class docstring)."""
        self._raise_if_stopped()
        path = Path(path)
        with self._lock:
            self.added += 1
        self.em.add_total(1)
        existed = file_exists(path)
        if not existed and self.max_bytes:
            if size is None and self.dry_run:
                size = self.probe_size(url, headers)
            if self.too_big(size):
                self.em.file("skip", str(path), cap_message(self.spec))
                return False
        if self.dry_run:
            return report_planned(self.em, path, existed)
        self.pool.submit(self._download, url, path, headers or {}, refresh)
        return existed

    # ------------------------------------------------------------ size cap
    def too_big(self, size) -> bool:
        try:
            return bool(self.max_bytes and size and int(size) > self.max_bytes)
        except (TypeError, ValueError):
            return False

    def check_size(self, size) -> None:
        """Raise ``TooLarge`` when ``size`` is known and over ``max_file_mb``."""
        if self.too_big(size):
            raise TooLarge(cap_message(self.spec))

    def probe_size(self, url, headers: Optional[dict] = None) -> Optional[int]:
        """Size of the file behind ``url`` (first of a list that answers) without downloading it:
        HEAD (redirects followed) -> Content-Length, else a ``Range: bytes=0-0`` GET -> Content-Range
        total.  None when unknown.  Used by dry-run for the ``max_file_mb`` decision."""
        urls = [u for u in ([url] if isinstance(url, str) else list(url or [])) if u]
        hdr = dict(headers or {})
        for u in urls[:2]:
            try:
                r = self.session.head(u, headers=hdr, timeout=self.timeout, allow_redirects=True)
                try:
                    if r.status_code < 400:
                        n = int(r.headers.get("Content-Length") or 0)
                        if n > 0:
                            return n
                finally:
                    r.close()
                with self.session.get(u, headers={**hdr, "Range": "bytes=0-0"}, stream=True,
                                      timeout=self.timeout) as g:
                    if g.status_code == 206:
                        n = _content_range_total(g.headers.get("Content-Range"))
                        if n:
                            return n
                    elif g.status_code < 400:
                        n = int(g.headers.get("Content-Length") or 0)
                        if n > 0:
                            return n
            except Exception as e:  # noqa: BLE001
                self.em.log(f"探测文件大小失败（{type(e).__name__}: {e}）", "debug")
        return None

    # ------------------------------------------------------------ transfer
    def _download(self, url, path: Path, headers: dict, refresh: Optional[Callable] = None) -> None:
        """Fetch + report: one em.file("ok"|"skip"|"fail") per call."""
        try:
            reason = existing_reason(path)
            if reason:
                report_existing_skip(self.em, path, reason)
                return
            if self.dry_run:
                self.em.file("ok", str(path), "dry-run", dry_run=True)
                return
            if refresh is None:
                self.fetch(url, path, headers)
            else:
                self.fetch(url, path, headers, refresh=refresh)
            self.em.file("ok", str(path))
        except TooLarge as e:
            self.em.file("skip", str(path), str(e))
        except Exception as e:  # noqa: BLE001
            if isinstance(e, LocalError) or local_kind(e) == "disk":
                # v0.12: this machine's problem (it stopped the task): never a failed file of the listing
                self._stop(e)
                self.em.file("fail", str(path), f"{type(e).__name__}: {e}", local=True)
            else:
                self.em.file("fail", str(path), f"{type(e).__name__}: {e}")

    def fetch(self, url, path: Path, headers: Optional[dict] = None, size: Optional[int] = None,
              refresh: Optional[Callable] = None) -> None:
        """Download ``url`` (or the first working one of a list) to ``path`` in the
        calling thread. Emits progress/log events only; raises on failure (the
        caller does its own em.file accounting, e.g. for a video+audio mux).
        In dry-run nothing is fetched and ``path`` is not created (callers that need the
        file afterwards must check ``dry_run`` themselves and call ``report_planned``).
        v0.14 ``refresh``: a callable (no arguments) that returns fresh links (a str or a list) for this very file; with
        it a refused link (403 / 410, or a 404 once its ``expire`` time has passed) gets one ``refresh()`` and the
        download goes on from the .part and its chunk table, ranges still refused in parallel go on one at a time on
        one connection, and the .part stays after the last failure (class docstring).  ``refresh=None``: as in v0.13.

        ``max_file_mb``: raises ``TooLarge`` (message "超过大小上限 N MB") when ``size``, the total
        recorded by a leftover .part or the first response's length is over the cap - before a
        byte is written; the .part / .part.json are removed.
        v0.12: raises ``DiskFullError`` / ``NetworkDownError`` (class docstring): without a request once the task was
        stopped or when 保留空间 is short; a full disk on the first try, a network that is down after the retries."""
        path = Path(path)
        headers = headers or {}
        urls = [u for u in ([url] if isinstance(url, str) else list(url or [])) if u]
        if not urls:
            raise ValueError("没有可用的下载地址")
        self.check_size(size)
        if self.dry_run:
            self.em.log(f"dry-run: 不下载 {path.name}", "debug")
            return
        self._raise_if_stopped()
        self._check_room(size)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            if local_kind(e) == "disk":
                raise self._stop(e) from e
            gone = self._gone(e)
            if gone is not None:
                raise self._stop(gone) from e
            raise
        key = object()                           # v0.14: this file's entry in the task's ``_Pending``
        try:
            self._fetch(urls, path, headers, refresh, key)
        finally:
            self._pending.drop(key)

    def _fetch(self, urls: list, path: Path, headers: dict, refresh: Optional[Callable], key) -> None:
        """``fetch`` once the folder exists: resume or start the .part, the attempts, the final name."""
        headers = dict(headers)
        part = path.with_name(path.name + ".part")
        side = part.with_name(part.name + ".json")
        if self.max_bytes:
            info0 = _read_side(side)
            try:
                known = int((info0 or {}).get("total") or 0)
            except (TypeError, ValueError):
                known = 0
            if self.too_big(known):
                _unlink(side, part)              # a leftover of a file that is now over the cap
                raise TooLarge(cap_message(self.spec))
        last_err: Optional[Exception] = None
        # expected: full size learnt from the first response that reported one (set as soon as
        #   the headers arrive, so an interrupted transfer still pins the size for later resumes)
        # meta: host + validators of the source the .part is written from (see _source_meta)
        # resumed: the .part / chunk table was left by an earlier process (validated lazily by
        #   the first response; a mismatch then restarts instead of failing)
        # v0.14 key: the file's entry in ``_Pending``; sparse: the chunked .part is sparse; fast: ``refresh`` is
        #   given (a refused link raises ``_Refused``); serial: the ranges go one at a time on one connection
        state: dict = {"expected": None, "map": None, "meta": None, "resumed": False, "key": key, "sparse": False,
                       "fast": refresh is not None, "serial": False}
        info = _read_side(side)
        cmap = _ChunkMap.load(info, part) if info and info.get("chunks") else None
        if cmap is not None:
            state.update(expected=cmap.total, map=cmap, meta=cmap.meta, resumed=True)
            if is_sparse(part):
                # v0.14: a sparse .part of an earlier run takes the space of its missing ranges as they arrive
                state["sparse"] = True
                self._check_room(cmap.total - cmap.done(), hold=(key, lambda m=cmap: m.total - m.done()))
            for ci in cmap.reset:
                self.em.log(f"{path.name}: 分段{ci} 末尾数据校验失败（上次未写完），重新下载该段", "debug")
        elif (info is not None and not info.get("chunks") and part.exists() and part.stat().st_size > 0
              and (not info.get("total") or part.stat().st_size <= int(info["total"])) and not _hollow(part, info)):
            total = int(info["total"]) if info.get("total") else None
            state.update(expected=total, meta=_meta_of(info), resumed=True)
        elif side.exists():
            # unusable sidecar / chunk table: start over (v0.14 review core-5: also a chunk table that does not fit its
            # .part - never resumed as one stream - and a single-stream .part that cannot hold what it claims)
            _unlink(side, part)
        idx = 0
        max_attempts = self.retries + len(urls) - 1
        attempt = 0
        refreshed = False
        commit_failed = False
        while attempt < max_attempts:
            if attempt:
                self._raise_if_stopped()         # v0.12: another file stopped the task meanwhile
            attempt += 1
            cur = urls[idx % len(urls)]
            try:
                commit_failed = False
                self._transfer(cur, part, headers, state, len(urls) > 1, urls, idx, side)
                expected = state["expected"]
                have = part.stat().st_size if part.exists() else 0
                if have == 0:
                    raise OSError("空文件")
                if expected and have < expected:
                    raise OSError(f"下载不完整 {have}/{expected}")
                if is_sparse(part) and not _clear_sparse(part):
                    self.em.log(f"{path.name}: 无法清除稀疏文件标记（不影响文件内容）", "debug")
                commit_failed = True
                durable._replace(
                    part,
                    path,
                    retries=durable.BACKGROUND_RETRIES,
                    max_wait=durable.BACKGROUND_MAX_WAIT,
                )
                _unlink(side)
                return
            except TooLarge:
                _unlink(side, part)              # never leave a .part of a file skipped by the cap
                raise
            except LocalError as e:
                # v0.12: the 保留空间 check refused the file before this attempt wrote a byte: no retry, and a .part
                # an earlier run left stays for the resume
                raise self._stop(e) from None
            except _Refused as e:
                # v0.14 (only with ``refresh``): fresh links once, then the ranges one at a time, then give up
                last_err = e
                if not refreshed:
                    refreshed = True
                    fresh, new_headers = self._refreshed(refresh, path)
                    if fresh:
                        if new_headers:
                            headers.update(new_headers)
                        self.em.log(f"{path.name}: 下载地址被拒绝（{e}），已重新获取地址，从断点继续", "debug")
                        urls, idx, attempt = fresh, 0, 0
                        max_attempts = self.retries + len(urls) - 1
                        continue
                    break
                if e.parallel and state["map"] is not None and not state["serial"]:
                    state["serial"] = True
                    self.em.log(f"{path.name}: 并行分段一直被拒绝（{e}），剩下的分段改为逐段单连接下载", "debug")
                    attempt = 0
                    continue
                break
            except OSError as e:
                if local_kind(e) != "disk":
                    gone = self._gone(e)
                    if gone is not None:
                        raise self._stop(gone) from e    # v0.12: the drive is gone (no retry, no failed file)
                    last_err = e
                    idx += 1
                    _retry_sleep(attempt, _retry_after_of(e))
                    continue
                # v0.12: a full disk -- requested once, no back-off
                if state["sparse"] and state["map"] is not None:
                    # v0.14 (declared change): a sparse chunked .part only holds what it received: it keeps that and
                    # its chunk table, the task waits at the disk gate and the next attempt resumes here
                    raise self._stop(e) from e
                _unlink(side, part)                      # (the .part only holds the space)
                raise self._stop(e) from e
            except SlowNode as e:
                self.em.log(f"{path.name}: {e}，切换备用地址", "debug")
                idx += 1
                continue                     # no back-off: just try the next mirror
            except _NoRange:
                # a server stopped honouring Range in the middle of a chunked transfer:
                # drop the chunk table and restart as one stream
                _unlink(side, part)
                state.update(expected=None, map=None, meta=None, resumed=False, sparse=False)
                self._pending.drop(state["key"])
                idx += 1
                continue
            except _Mismatch as e:
                if state["resumed"]:
                    # the leftover of an earlier process is not this file: discard, start over
                    self.em.log(f"{path.name}: {e}，上次残留的 .part 来源不同，重新下载", "debug")
                    _unlink(side, part)
                    state.update(expected=None, map=None, meta=None, resumed=False, sparse=False)
                    self._pending.drop(state["key"])
                    continue
                last_err = e                 # a mirror serves another file: try the next URL
                idx += 1
                _retry_sleep(attempt)
            except Exception as e:  # noqa: BLE001
                last_err = e
                idx += 1                     # rotate through the alternatives on errors too
                _retry_sleep(attempt, _retry_after_of(e))
        if not state["fast"] and not commit_failed:
            _unlink(side, part)              # (v0.14: with ``refresh`` or a locked complete .part, keep for next attempt)
        if isinstance(last_err, _Refused) and last_err.error is not None:
            last_err = last_err.error
        if last_err is not None and local_kind(last_err) == "net":
            raise self._stop(last_err) from last_err        # v0.12: the network is down (after the retries)
        raise last_err if last_err else OSError("下载失败")

    def _refreshed(self, refresh: Optional[Callable], path: Path) -> tuple[Optional[list], Optional[dict]]:
        """v0.14: the fresh links (and optional updated headers) ``refresh()`` returns for ``path``."""
        if refresh is None:
            return None, None
        try:
            got = refresh()
        except Exception as e:  # noqa: BLE001 - a failed refresh ends this file's attempts
            self.em.log(f"{path.name}: 重新获取下载地址失败（{type(e).__name__}: {e}）", "debug")
            return None, None
        new_headers = None
        if isinstance(got, tuple) and len(got) == 2 and isinstance(got[1], Mapping):
            got, new_headers = got[0], dict(got[1])
        fresh = [u for u in ([got] if isinstance(got, str) else list(got or [])) if isinstance(u, str) and u]
        return (fresh or None), new_headers

    def _transfer(self, url: str, part: Path, headers: dict, state: dict, can_switch: bool,
                  urls: Optional[list] = None, idx: int = 0, side: Optional[Path] = None) -> None:
        """Download ``url`` into ``part`` (resuming it when possible). Records the full
        file size in ``state["expected"]`` as soon as a server reports one. Big files
        on a Range-capable server are handed to ``_chunked``."""
        urls = urls or [url]
        side = side or part.with_name(part.name + ".json")
        fast = bool(state.get("fast"))           # v0.14: a refused link raises _Refused (``fetch(refresh=...)``)
        if state.get("map") is not None:         # resume an interrupted chunked download
            return self._chunked(urls, idx, part, side, headers, state["map"], fast=fast,
                                 serial=bool(state.get("serial")))
        have = part.stat().st_size if part.exists() else 0
        expected = state["expected"]
        hdr = dict(headers)
        if have or self.chunks > 1:
            hdr["Range"] = f"bytes={have}-"      # bytes=0- probes Range support (206 vs 200)
        split: Optional[_ChunkMap] = None
        with self.session.get(url, headers=hdr, stream=True, timeout=self.timeout) as r:
            if r.status_code == 416 and have and expected and have >= expected:
                return                           # the .part is already complete
            if r.status_code == 416:
                r.close()                        # unusable .part: start over
                return self._transfer_fresh(url, part, headers, state, can_switch)
            if fast:
                _check_refused(r, url)
            r.raise_for_status()
            if r.status_code == 206:
                total = _content_range_total(r.headers.get("Content-Range")) or (
                    have + int(r.headers.get("Content-Length") or 0) or None)
                mode = "ab" if have else "wb"
            else:
                have = 0                         # fresh body (Range ignored or no .part)
                total = int(r.headers.get("Content-Length") or 0) or None
                mode = "wb"
            if self.too_big(total):
                r.close()
                raise TooLarge(cap_message(self.spec))
            if self.reserve and total:
                self._check_room(total - have)       # v0.12 保留空间 with the size the server told
            if expected and total and total != expected:
                # a different file (e.g. the fallback is a lower quality): never splice them
                r.close()
                state["expected"] = None
                return self._transfer_fresh(url, part, headers, state, can_switch)
            if have and state.get("resumed") and _source_differs(state.get("meta"), url, r.headers):
                # a .part left by an earlier process, written from this very server, which now
                # serves another entity (a .part of this task only has to match in size: the
                # mirror set of one file may answer with per-node ETags)
                r.close()
                state["expected"] = None
                return self._transfer_fresh(url, part, headers, state, can_switch)
            if total and not expected:
                state["expected"] = total
            if mode == "wb" or not state.get("meta"):
                state["meta"] = _source_meta(url, r.headers)
            state["resumed"] = False             # validated against this response
            if (r.status_code == 206 and total and self.chunks > 1
                    and total - have >= self.CHUNK_MIN):
                split = _ChunkMap.build(have, total, self.chunks, state["meta"])
                r.close()
            else:
                _write_side(side, json.dumps({"total": total, **state["meta"]}))
                self._stream(r, part, mode, have, total, can_switch)
        if split is not None:
            sparse = sparse_capable(part)
            key = state.get("key")
            if sparse and key is not None:
                # v0.14: this file will take its space as its data arrives: checked against what the task's other
                # sparse files still need and counted for its next files, in one step
                self._check_room(split.total - have, hold=(key, lambda m=split: m.total - m.done()))
            # v0.14 review core-5: the chunk table goes to disk before the .part gets its full length - a process killed
            # in between leaves a short .part with a table that does not fit it (unusable: started over, ``_fetch``),
            # never a full-length .part with the single-stream sidecar (renamed as complete, zeros after the prefix);
            # the .part itself exists first, so the table never names a file that is not there
            if have:
                split.prime(part)
            with open(part, "r+b" if part.exists() else "wb") as f:
                split.save(side, force=True)
                sparse = preallocate(f, split.total, sparse)     # ranges are written in place
            if not sparse and key is not None:
                self._pending.drop(key)          # (f.truncate took the space at once, as in v0.13)
            state["sparse"] = sparse
            state["map"] = split
            self._chunked(urls, idx, part, side, headers, split, fast=fast, serial=bool(state.get("serial")))

    def _transfer_fresh(self, url: str, part: Path, headers: dict, state: dict, can_switch: bool) -> None:
        side = part.with_name(part.name + ".json")
        with self.session.get(url, headers=headers, stream=True, timeout=self.timeout) as r:
            if state.get("fast"):
                _check_refused(r, url)           # v0.14
            r.raise_for_status()
            total = int(r.headers.get("Content-Length") or 0) or None
            self.check_size(total)
            if self.reserve and total:
                self._check_room(total)              # v0.12 保留空间
            state.update(expected=total, meta=_source_meta(url, r.headers), resumed=False)
            _write_side(side, json.dumps({"total": total, **state["meta"]}))
            self._stream(r, part, "wb", 0, total, can_switch)

    def _stream(self, r, part: Path, mode: str, have: int, total: Optional[int], can_switch: bool) -> Optional[int]:
        name = _display_name(part)
        done = have
        win_t, win_b = time.monotonic(), 0
        with open(part, mode) as f:
            for chunk in r.iter_content(chunk_size=self.block):
                if not chunk:
                    continue
                f.write(chunk)
                done += len(chunk)
                win_b += len(chunk)
                self.em.bytes(name, done, total)
                self.limiter.throttle(len(chunk))
                if can_switch and self.min_speed and (total is None or done < total):
                    el = time.monotonic() - win_t
                    if el >= self.SLOW_WINDOW:
                        speed = win_b / el
                        if speed < self.min_speed:
                            f.flush()
                            raise SlowNode(f"当前节点太慢 ({speed / 1024:.0f} KB/s)")
                        win_t, win_b = time.monotonic(), 0
        return total

    # ------------------------------------------------------------ chunked
    def _chunked(self, urls: list, idx: int, part: Path, side: Path, headers: dict, cmap: _ChunkMap,
                 fast: bool = False, serial: bool = False) -> None:
        """Fetch every unfinished range of ``cmap`` concurrently into the preallocated
        ``part``. Raises when a range could not be completed (the chunk table stays on
        disk, so the next attempt resumes), or ``_NoRange`` to fall back to one stream.
        v0.14 ``fast``: a refused range raises ``_Refused`` at once; ``serial``: the ranges one after the other in
        this thread (one connection)."""
        name = _display_name(part)
        todo = [i for i, c in enumerate(cmap.chunks) if c[2] < c[1] - c[0]]
        if not todo:
            return
        errors: list = []
        stop = threading.Event()
        lock = threading.Lock()
        if serial:
            self.em.log(f"{name}: {cmap.total / 1048576:.1f} MB，剩下 {len(todo)} 段逐段单连接下载", "debug")
            try:
                for ci in todo:
                    self._chunk(ci, urls, idx, part, side, headers, cmap, stop, name, fast=fast, parallel=False)
            finally:
                cmap.save(side, force=True)
            if not cmap.complete():
                raise OSError("分段下载未完成")
            self.em.bytes(name, cmap.total, cmap.total)
            return
        self.em.log(f"{name}: {cmap.total / 1048576:.1f} MB，分 {len(todo)} 段并行下载", "debug")

        def worker(ci: int) -> None:
            try:
                self._chunk(ci, urls, idx, part, side, headers, cmap, stop, name, fast=fast)
            except Exception as e:  # noqa: BLE001
                with lock:
                    errors.append(e)
                stop.set()

        threads = [threading.Thread(target=worker, args=(ci,), daemon=True, name=f"og-chunk-{ci}")
                   for ci in todo]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        cmap.save(side, force=True)
        if errors:
            for e in errors:
                if isinstance(e, _NoRange):
                    raise e
            for e in errors:
                if isinstance(e, _Refused):     # v0.14 (``fast`` only)
                    raise e
            raise errors[0]
        if not cmap.complete():
            raise OSError("分段下载未完成")
        self.em.bytes(name, cmap.total, cmap.total)

    def _chunk(self, ci: int, urls: list, idx: int, part: Path, side: Path, headers: dict,
               cmap: _ChunkMap, stop: threading.Event, name: str, fast: bool = False, parallel: bool = True) -> None:
        """One byte range: resumes from its own ``done`` offset, rotates URLs on errors
        and switches to the next mirror when the current node is slow.  Every block is
        flushed before the table learns about it (see _ChunkMap).  v0.14 ``fast``: a refused
        link raises ``_Refused`` (``parallel`` says how the range was fetched) instead of a retry."""
        c = cmap.chunks[ci]
        start, end = c[0], c[1]
        u = idx
        attempt, max_attempts = 0, self.retries + len(urls) - 1
        win_t, win_b = time.monotonic(), 0       # speed window spans the sub-requests
        from ..core import range_scheduler as _RS
        wd_preempts, wd_last, wd_runtime = 0, -1e9, 0.0   # P7 single-URL stall watchdog
        while c[2] < end - start and not stop.is_set():
            cur = urls[u % len(urls)]
            pos = start + c[2]
            req_end = min(end, pos + self.REQUEST_MAX)
            hdr = dict(headers)
            hdr["Range"] = f"bytes={pos}-{req_end - 1}"
            try:
                with self.session.get(cur, headers=hdr, stream=True, timeout=self.timeout) as r:
                    if r.status_code == 200:
                        raise _NoRange("服务器不支持分段下载")
                    if fast:
                        _check_refused(r, cur, parallel)
                    r.raise_for_status()
                    if r.status_code != 206:
                        raise OSError(f"HTTP {r.status_code}")
                    total = _content_range_total(r.headers.get("Content-Range"))
                    if total and total != cmap.total:
                        raise _Mismatch(f"镜像文件大小不同 ({total} != {cmap.total})")
                    if cmap.strict and _source_differs(cmap.meta, cur, r.headers):
                        raise _Mismatch("服务器上的文件已变化 (ETag/Last-Modified 不同)")
                    got = 0
                    with open(part, "r+b") as f:
                        f.seek(pos)
                        for block in r.iter_content(chunk_size=self.block):
                            if not block:
                                continue
                            room = req_end - pos - got
                            if len(block) > room:
                                block = block[:room]
                            f.write(block)
                            f.flush()            # out of the Python buffer before the table may claim it
                            got += len(block)
                            done = cmap.advance(ci, block)
                            self.em.bytes(name, done, cmap.total)
                            cmap.save(side, fsync_fd=f.fileno())
                            self.limiter.throttle(len(block))
                            if got >= req_end - pos:
                                break
                            if stop.is_set():
                                return
                            win_b += len(block)
                            el = time.monotonic() - win_t
                            if len(urls) > 1 and self.min_speed:
                                if el >= self.SLOW_WINDOW:
                                    speed = win_b / el
                                    if speed < self.min_speed:
                                        raise SlowNode(f"当前节点太慢 ({speed / 1024:.0f} KB/s)")
                                    win_t, win_b = time.monotonic(), 0
                            elif len(urls) == 1 and self.min_speed and el >= _RS.SAMPLE_INTERVAL:
                                speed = win_b / el
                                wd_runtime += el
                                remaining = (end - start) - c[2]
                                if (speed < _RS.SLOW_ABSOLUTE and wd_runtime >= _RS.SLOW_MIN_RUNTIME
                                        and remaining >= _RS.SLOW_MIN_REMAINING
                                        and wd_preempts < _RS.MAX_PREEMPTS
                                        and time.monotonic() - wd_last >= _RS.PREEMPT_COOLDOWN):
                                    raise _Preempt(f"连接停滞 ({speed / 1024:.0f} KB/s)")
                                win_t, win_b = time.monotonic(), 0
                if got < req_end - pos:
                    raise OSError(f"分段 {ci} 数据不完整")
                attempt = 0                      # a finished sub-request resets the error budget
            except SlowNode as e:
                win_t, win_b = time.monotonic(), 0
                self.em.log(f"{name} 分段{ci}: {e}，切换备用地址", "debug")
                u += 1
                continue
            except _Preempt as e:
                wd_preempts += 1
                wd_last = time.monotonic()
                wd_runtime = 0.0
                win_t, win_b = time.monotonic(), 0
                self.em.log(f"{name} 分段{ci}: {e}，抢占重连 ({wd_preempts}/{_RS.MAX_PREEMPTS})", "debug")
                continue                       # reconnect the same URL from the received offset; not a failure
            except (_NoRange, _Refused):
                raise
            except Exception as e:  # noqa: BLE001
                attempt += 1
                u += 1
                if attempt >= max_attempts or local_kind(e) == "disk" or self.stopped() is not None:
                    raise                        # (v0.12: a full disk is never retried)
                self.em.log(f"{name} 分段{ci}: {type(e).__name__}: {e}，重试 ({attempt}/{max_attempts})", "debug")
                _retry_sleep(attempt, _retry_after_of(e))
        cmap.save(side, force=True)

    # ------------------------------------------------------------ misc
    def download(self, url, path: Path, headers: Optional[dict] = None) -> None:
        """Download synchronously in the calling thread (already counted by the caller)."""
        self._download(url, Path(path), headers or {})

    def submit(self, fn, *args, count: bool = True, **kwargs):
        """Run a custom job (e.g. DASH download + ffmpeg mux) on the shared pool.
        The job must report its own em.file(...) result.

        Dry-run: the job is **not** run; its target (``kwargs["path"]`` or the first
        ``pathlib.Path`` argument) is reported through ``report_planned`` instead.
        v0.12: raises the ``LocalError`` that stopped the task (see the class docstring)."""
        self._raise_if_stopped()
        if count:
            with self._lock:
                self.added += 1
            self.em.add_total(1)
        if self.dry_run:
            target = kwargs.get("path")
            if target is None:
                target = next((a for a in args if isinstance(a, Path)), None)
            report_planned(self.em, target if target is not None else getattr(fn, "__name__", "job"))
            fut: Future = Future()
            fut.set_result(None)
            return fut
        return self.pool.submit(fn, *args, **kwargs)

    def wait(self) -> None:
        """Wait for every queued file.  v0.12: then raises the ``LocalError`` that stopped the task, if any."""
        self.pool.shutdown(wait=True)
        self._raise_if_stopped()

    def close(self) -> None:
        """Idempotently shut down the worker pool and close ``self.session`` only when self-owned."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        pool = getattr(self, "pool", None)
        if pool is not None:
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except Exception:  # noqa: BLE001
                pass
        if self._owns_session:
            sess = getattr(self, "session", None)
            close_fn = getattr(sess, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:  # noqa: BLE001
                    pass


def _display_name(part: Path) -> str:
    return part.name[:-5] if part.name.endswith(".part") else part.name


def _unlink(*paths: Path) -> None:
    for p in paths:
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def _content_range_total(value: Optional[str]) -> Optional[int]:
    """'bytes 100-999/1000' -> 1000"""
    try:
        if value and "/" in value:
            n = value.rsplit("/", 1)[1].strip()
            return int(n) if n.isdigit() else None
    except ValueError:
        pass
    return None


def _one_line(value) -> str:
    """A caption header value: CR / LF collapsed to a space, surrounding whitespace removed."""
    return re.sub(r"[\r\n]+", " ", str(value)).strip()


def write_caption(folder: Path, stem: str, *, platform: str, author: str, date: str, url: str,
                  title: str = "", text: str = "", extra: Optional[dict] = None) -> bool:
    """Save ``<folder>/<stem>.txt`` with the post's text (title / caption / date / link).

    ``date`` is "YYYYMMDD" (or any display string). Existing files are left alone, and so is the caption
    of a post the user deleted from the library (``caption_exists``: no orphan .txt comes back).
    Returns True when a file was written. Engines call this only when
    ``spec.options.captions`` is on; the .txt is never counted as a media file.
    Nothing is written in dry-run (``set_dry_run`` / ``TaskOptions.dry_run``).
    """
    if DRY_RUN:
        return False
    try:
        path = Path(folder) / f"{stem}.txt"
        if caption_exists(path):
            return False
        d = str(date or "")
        if len(d) == 8 and d.isdigit():
            d = f"{d[:4]}-{d[4:6]}-{d[6:]}"
        # header values are forced onto one line: a newline inside e.g. a tag or title would
        # otherwise fabricate another "链接:" header (library.parse_caption takes the last one)
        lines = [f"平台: {_one_line(platform)}", f"作者: {_one_line(author)}", f"发布时间: {_one_line(d)}",
                 f"链接: {_one_line(url)}"]
        if title and title.strip() and title.strip() != (text or "").strip():
            lines.append(f"标题: {_one_line(title)}")
        for k, v in (extra or {}).items():
            if v not in (None, "", [], {}):
                lines.append(f"{_one_line(k)}: {_one_line(v)}")
        lines += ["", (text or "").strip()]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines).rstrip() + "\n", "utf-8", errors="replace")
        return True
    except OSError:
        return False


def date_check(day: str, options) -> int:
    """Compare a post's day ("YYYYMMDD") with options.date_from / date_to.

    Returns 0 = inside the range (download), 1 = newer than date_to (skip, keep
    paging), -1 = older than date_from (skip; a newest-first listing can stop paging).
    Unknown dates ("00000000", "") count as inside the range.
    """
    if not day or not str(day).isdigit() or len(str(day)) != 8 or str(day) == "00000000":
        return 0
    if options.date_to and str(day) > str(options.date_to):
        return 1
    if options.date_from and str(day) < str(options.date_from):
        return -1
    return 0


# ---------------------------------------------------------------- deleted works (v0.11)
# ``<author folder>/.og_deleted.txt`` (written by core.trash when posts go to the recycle bin): one file name
# per line, optionally ``<TAB><time>``; ``#`` lines are comments.  ``file_exists`` treats a recorded name - and
# any media file of the same work (``<date>_<work id>...``) - as present, so no engine downloads it again.
DELETED_FILE = ".og_deleted.txt"
_deleted_cache: dict[str, tuple[tuple, frozenset, frozenset]] = {}
_deleted_lock = threading.Lock()


def deleted_work_key(name: str) -> str:
    """``'20240101_ABC123_2.jpg'`` -> ``'20240101_abc123'``: date + work id of an engine-named media file (another
    index / extension / title of the same work matches it); '' for other names (no ``YYYYMMDD_`` prefix, temp
    files) and for ids under 3 characters - an Instagram / Threads shortcode cut at its own ``_`` (``C_xY…``) must
    never stand for other posts, such names match by their exact name only."""
    from ..core.cleanup import is_part_file

    if not name or is_part_file(name):
        return ""
    stem = os.path.splitext(name)[0]
    parts = stem.split("_")
    if len(parts) >= 2 and len(parts[0]) == 8 and parts[0].isdigit() and len(parts[1]) >= 3:
        return f"{parts[0]}_{parts[1]}".casefold()
    return ""


def parse_deleted(text: str) -> list[tuple[str, str]]:
    """The ``(name, time)`` entries of a ``.og_deleted.txt`` text (comments / blank lines skipped)."""
    out = []
    for line in text.splitlines():
        line = line.rstrip("\r\n")
        if not line.strip() or line.startswith("#"):
            continue
        name, _, when = line.partition("\t")
        name = name.strip()
        if name and "/" not in name and "\\" not in name:
            out.append((name, when.strip()))
    return out


def deleted_names(folder) -> tuple[frozenset, frozenset]:
    """``(file names, work keys)`` recorded in ``<folder>/.og_deleted.txt`` (casefolded).  Re-read only when the
    file's mtime / size changed; empty when there is none."""
    p = os.path.join(str(folder), DELETED_FILE)
    try:
        st = os.stat(p)
    except OSError:
        with _deleted_lock:
            _deleted_cache.pop(p, None)
        return frozenset(), frozenset()
    sig = (st.st_mtime_ns, st.st_size)
    with _deleted_lock:
        hit = _deleted_cache.get(p)
        if hit is not None and hit[0] == sig:
            return hit[1], hit[2]
    try:
        with open(p, encoding="utf-8-sig", errors="replace") as f:
            entries = parse_deleted(f.read())
    except OSError:
        return frozenset(), frozenset()
    names = frozenset(n.casefold() for n, _ in entries)
    keys = frozenset(k for k in (deleted_work_key(n) for n, _ in entries) if k)
    with _deleted_lock:
        if len(_deleted_cache) > 512:
            _deleted_cache.clear()
        _deleted_cache[p] = (sig, names, keys)
    return names, keys


def is_deleted(path) -> bool:
    """True when ``path`` (or another file of the same work) was deleted to the recycle bin from that folder."""
    p = Path(path)
    names, keys = deleted_names(p.parent)
    if not names:
        return False
    if p.name.casefold() in names:
        return True
    key = deleted_work_key(p.name)
    return bool(key) and key in keys


# An explicit single-work task (a pasted post / video link, also a share link that resolved to one work) asks for
# that very work again, also when the user deleted it: ``core/worker.run_worker`` turns ``IGNORE_DELETED`` on for it
# (one task per worker process, like ``DRY_RUN``) and off again after the task.  Profile / collection runs
# (subscriptions) keep honouring the records.  The paths whose record was ignored are remembered: the worker drops
# the records of those that were saved (``take_revived`` -> ``core.trash.forget_redownloaded``).  v0.13: the other
# works such a task carries along (quoted / forwarded originals) keep honouring them (``secondary_deleted``).
IGNORE_DELETED = False
_revived: dict[str, None] = {}


def set_ignore_deleted(on: bool) -> None:
    global IGNORE_DELETED
    with _deleted_lock:
        IGNORE_DELETED = bool(on)
        _revived.clear()


def take_revived() -> list[str]:
    """The paths whose deletion record this task ignored (``IGNORE_DELETED``), in order; the list is cleared."""
    with _deleted_lock:
        out = list(_revived)
        _revived.clear()
    return out


def skip_deleted(path) -> bool:
    """True when ``path`` must not be downloaded because its work was deleted to the recycle bin (``is_deleted``).
    A task that re-downloads deleted works on purpose (``IGNORE_DELETED``) gets False and the path is remembered."""
    try:
        if not is_deleted(path):
            return False
    except Exception:  # noqa: BLE001 - a broken record must never break a download
        return False
    if not IGNORE_DELETED:
        return True
    with _deleted_lock:
        _revived.setdefault(str(path), None)
    return False


def caption_exists(path) -> bool:
    """A caption ``.txt`` counts as there when it is on disk (any size) - or when its post was deleted from the
    library (``is_deleted``: its recorded name or any file of the same work): no engine writes it again and the
    incremental ledgers (微博 ``.og_posts.txt``, 小红书 ``.og_notes.txt``) do not request the post's page for it.
    A task that re-downloads deleted works (``IGNORE_DELETED``) writes it as usual."""
    p = Path(path)
    try:
        if p.exists():
            return True
    except OSError:
        pass
    if IGNORE_DELETED:
        return False
    try:
        return is_deleted(p)
    except Exception:  # noqa: BLE001 - a broken record must never break a download
        return False


def report_existing_skip(em, path, explanation: str) -> None:
    """Actual Emitter carries a separate explanation; old three-argument emitter adapters keep their contract."""
    report = getattr(em, 'existing_skip', None)
    if callable(report):
        report(str(path), explanation)
    else:
        em.file('skip', str(path), '已存在')


def existing_reason(path: Path) -> str:
    """Explain the existing skip decision without equating deletion memory with a present file.

    Keeps the same existence/deletion checks and revival side effects as the original ``file_exists``.
    The message describes this decision, not a later proof that the file is still there.
    """
    path = Path(path)
    try:
        if path.exists() and path.stat().st_size > 0:
            return '已存在'
    except OSError:
        pass
    return '此前已删除，按删除记录跳过（当前位置需主动检查）' if skip_deleted(path) else ''


def file_exists(path: Path) -> bool:
    """Preserve the legacy boolean skip decision, including deletion memory and explicit revival."""
    return bool(existing_reason(path))


SECONDARY_DELETED_NOTE = "被引用 / 转发的原作之前已删除，未重新下载（直接粘贴它的链接可以重新下载）"


def secondary_deleted(path, em=None) -> bool:
    """v0.13: True when ``path`` belongs to a work that was deleted to the recycle bin from its folder before
    (``is_deleted``: the record ``file_exists`` honours), whatever ``IGNORE_DELETED`` says.  For the works a task only
    carries along -- a quoted tweet / Threads post, the original of a B站 forward, the video a 动态 shares --: the
    engine asks before it queues each of their files and before it writes their caption, so a single-work task brings
    back the pasted work only (``IGNORE_DELETED`` / ``take_revived`` are about that one).  The record is never changed
    and nothing is remembered for ``take_revived``.  With ``em``: ``SECONDARY_DELETED_NOTE`` is logged once per task
    (per emitter; its ``side()`` shares it)."""
    try:
        gone = is_deleted(path)
    except Exception:  # noqa: BLE001 - a broken record must never break a download
        return False
    if gone and em is not None:
        try:
            told = bool(getattr(em, "_og_secondary_told", False))
            if not told:
                em._og_secondary_told = True
        except Exception:  # noqa: BLE001  (an emitter double without attributes: log every time)
            told = False
        if not told:
            em.log(SECONDARY_DELETED_NOTE)
    return gone


class ExistingStreak:
    """Incremental update helper: counts consecutive posts whose files all existed
    already and tells the engine when to stop paging a profile.

        streak = ExistingStreak(spec.options.stop_on_existing, em)
        n_files, n_existing = queue_post(...)
        if streak.update(n_files, n_existing):
            break
    """

    def __init__(self, limit: int | None, em: Emitter):
        self.limit = int(limit or 0)
        self.em = em
        self.n = 0
        self.stopped = False

    def update(self, n_files: int, n_existing: int) -> bool:
        if not self.limit or n_files <= 0:   # posts without wanted media don't count
            return False
        self.n = self.n + 1 if n_existing >= n_files else 0
        if self.n >= self.limit:
            self.stopped = True
            self.em.log(f"增量更新：连续 {self.n} 个作品都已下载过，停止继续翻页"
                        "（想完整重新扫描可在主界面取消勾选「只补新内容」）")
            return True
        return False


def ext_from_url(url: str, default: str = ".jpg") -> str:
    path = url.split("?", 1)[0].split("#", 1)[0]
    m = re.search(r"\.(jpe?g|png|webp|gif|heic|mp4|mov|m4a|mp3|webm)$", path, re.I)
    return "." + m.group(1).lower() if m else default
