"""诊断包: one zip the user can attach to a bug report without leaking anything private.

:func:`build_bundle` writes ``%APPDATA%\\COZONE\\diagnostics\\COZONE-诊断-YYYYMMDD-HHMMSS.zip`` with

    info.json                  version / variant / Qt / ffmpeg / extractor versions / Python / Windows / DPI
    settings.json              the settings REDACTED by :func:`redact_settings` (see below)
    health.json                the platform-probe history as is
    env.txt                    OG_* / QT_* / PYTHON* variables only (paths inside them shortened)
    logs/app.log*              program log (rotations included)
    logs/scheduler.log*        scheduler log
    logs/dy_service.log*       the shared 抖音 signing service (v0.12: the last starts, ``.1`` = the one before)
    logs/<date>/<task>.log     per-task logs of the last :data:`LOG_DAYS` days, newest first, until
                               :data:`LOG_CAP` bytes are used
    tasks_summary.json         counts by status / platform + the last 50 finished tasks
    subscriptions_summary.json count, platforms, fail streaks (names only; v0.12: paused / interval / notify)
    library_stats.json         ``lib.stats()`` and ``lib.usage("platform")`` when available
    login_guard.json           platforms held for a human verification (v0.11; reason / since, URL cut)
    notify_state.json          v0.12: per notice key (login:<platform>, local:disk ...) when its balloon was last
                               told (core.notify_policy); platform-level keys only
    captures/<platform>/*.json structure-only samples of logged-in API answers (engines/capture.py, v0.11):
                               keys, types and list lengths, never a value; newest first up to CAPTURE_CAP

v0.11: the account nicknames the login window saved (``cookies/<platform>.meta.json``) are replaced by
``<昵称>`` in every text file, and every 「登录账号：…」 log line loses its name.  :func:`scrub_text` applies the
same redaction to any text (the task table's 「复制日志（已脱敏）」).

What is deliberately NOT in the bundle: cookie *values* (cookie files are never copied; their paths are
reduced to the file name), proxy credentials (``user:pass@`` is dropped from the global ``proxy`` and
from every ``proxy_custom.<platform>`` URL, only scheme + host + port stay; the credentials are also
scrubbed out of every text file), the full download directory (``C:\\…\\COZONE``) and the Windows
user name (``%USERPROFILE%`` and the download root are replaced inside every text file, the user name
only as a path component; the environment dump skips PATH / USERPROFILE / USERNAME altogether).  Task
URLs are cut after the id (no query string) -- in ``tasks_summary.json`` and in the ``链接:`` line of
every task log.

v0.13: the home dir, the download root and the proxy are also found where JSON and Python reprs write them (doubled
backslashes, ``\\uXXXX``): a download directory outside the user folder (``D:\\下载``) never shows in a JSON file or an
exception text of the bundle.

v0.14 (BT / YouTube): a magnet link keeps only the first 8 hex digits of its hash (``magnet:?xt=urn:btih:1a2b3c4d…``,
no name, no tracker), and so does every torrent ident in the text (40 hex, ``m`` + 64 hex, a ``.incomplete`` folder's
16); the names of the torrents this app knows (its state files, stored .torrent files, BT tasks, magnet ``dn``) become
``<种子名>``, their files' names ``<文件名>``, and a path below a BT folder ends at ``<BT 目录>\\<种子文件>``; YouTube's
share parameter ``si=`` goes like the other share tokens.  Nothing of bt\\ itself is put into the bundle.

v0.17 (contract C8): never in the bundle, wherever such a file turns up - ``notices.json`` (the notice history: its
texts name authors) and the copies ``core.durable`` keeps of whole files: ``*.bak`` (the last good settings.json /
tasks.json / login_guard.json) and the damaged files it set aside (``*.bad``, ``*.bad-<time>``).  See
:func:`never_bundled`.

v0.66 (robustness): a program log (``logs/app.log*`` / ``scheduler.log*`` / ``dy_service.log*`` / ``crash.log*``)
contributes at most :data:`PROGRAM_LOG_CAP` bytes, always its tail, with a 「…truncated…」 line naming the original
size - a multi-GB log cannot blow up the bundle's memory peak or its size.  Each build writes a unique temporary
file, claims the final zip name atomically (two builds in the same second never overwrite each other) and removes
the temporary file even when the build fails.

Pure standard library; Qt is only consulted (optionally) for the screen DPI when a QApplication exists.
Nothing here starts a child process or touches the network.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import math
import os
import platform as _platform
import re
import sqlite3
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import quote, unquote, urlsplit

from . import settings as _settings
from .db_pool_tuning import studio_db_tuning_profile

LOG_DAYS = 3                          # per-task log folders included (today counts as day 1)
# logs/<name>* that go in whole (scrubbed); v0.12: the 抖音 signing service's too
PROGRAM_LOGS = ("app.log", "scheduler.log", "dy_service.log", "crash.log")
LOG_CAP = 20 * 1024 * 1024            # total bytes of per-task logs in the bundle
PROGRAM_LOG_CAP = 8 * 1024 * 1024     # per-file bytes of logs/app.log* etc.: the tail is kept, see _read_text_tail
CAPTURE_CAP = 2 * 1024 * 1024         # total bytes of structure samples (captures/) in the bundle
RECENT_TASKS = 50                     # finished tasks listed in tasks_summary.json
NOTIFY_KEYS = 500                     # notice keys listed in notify_state.json (the app keeps at most 500)
ENV_PREFIXES = ("OG_", "QT_", "PYTHON")
ENV_NEVER = {"PATH", "USERPROFILE", "USERNAME", "HOMEPATH", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"}
HOME_TOKEN = "%USERPROFILE%"
OUT_DIR_TOKEN = "<下载目录>"
PROXY_TOKEN = "<代理>"
NICK_TOKEN = "<昵称>"
# v0.14: BT names and paths (bt_patterns)
TORRENT_TOKEN = "<种子名>"
FILE_TOKEN = "<文件名>"
BT_DIR_TOKEN = "<BT 目录>"
BT_FILES_TOKEN = "<种子文件>"
BT_NAMES_MAX = 300                    # names replaced literally (longest first); plain file names: any number
# v0.17 / v1.0.5: files that never go into the bundle, whatever folder they are in (never_bundled)
NEVER_NAMES = (
    "notices.json",
    "password_vault.json",
    "cnhifi_account.bin",
    "zlib_account.bin",
    "javdb_credentials.bin",
    "db_bookmarks.json",
    "db_p5_state.json",
    "db_cache_state.json",
    "cinema_state.db",
    "ebook_library.db",
    "comic_state.db",
    "music_library.db",
    "library.db",
    "resource_results.sqlite3",
    "bulk_queue.sqlite3",
    "search_history.json",
    "music_last_session.json",
    "music_download_history.json",
    "library_playback.json",
    "tasks_readonly_delta.json",
    "browser_bridge.json",
    "source_health_telemetry.json",
    "hifi_audio_prefs.json",
)
_DEFAULT_NEVER_NAMES = NEVER_NAMES
_NEVER_NAMES_SET = frozenset(n.lower() for n in NEVER_NAMES)
NEVER_DERIVATIVE_SUFFIXES = ("-wal", "-shm", "-journal", ".bak")
NEVER_SUFFIXES = (".bak", ".bad", ".dpapi", ".meta.json")
SUBSYSTEM_DBS: tuple[tuple[str, str], ...] = (
    ("library", "library.db"),
    ("cinema", "cinema_state.db"),
    ("music", "music_library.db"),
    ("comic", "comic_state.db"),
    ("ebook", "ebook_library.db"),
    ("resource", "resource_results.sqlite3"),
    ("bulk_queue", "bulk_queue.sqlite3"),
)
LEGACY_OPTIONAL_SUBSYSTEM_DBS: frozenset[str] = frozenset({"music_library.db"})
_NEVER_BAD_RE = re.compile(r"\.bad-\d{8}-\d{6}(-\d+)?$")      # durable.set_aside's second name
_NEVER_CORRUPT_RE = re.compile(r"\.corrupt(?:[.-]|$)")         # quarantine_corrupt_sqlite & ebook_store quarantine
_AUTH_BEARER_RE = re.compile(r"(Authorization\s*:\s*Bearer\s+)[^\s\"'<>\\,;]+", re.I)
# 「登录账号：小号」 (xiaohongshu / douyin engines, login checks): the name goes whatever it is.  The engines put it
# at the end of a line, so the rest of the line goes (a name may hold spaces or commas); a quote or backslash stops
# it so a JSON string in the bundle stays valid
_ACCOUNT_LINE_RE = re.compile(r"(登录账号[:：][ \t]*)[^\r\n\"\\]+")

_SECRET_KEY_RE = re.compile(r"(cookie|token|password|passwd|secret|api_?key|session)", re.I)
_PATH_KEY_RE = re.compile(r"(dir|path|folder|file)$", re.I)
_PROXY_KEY_RE = re.compile(r"prox(y|ies)", re.I)


def diagnostics_dir() -> Path:
    p = _settings.app_dir() / "diagnostics"
    p.mkdir(parents=True, exist_ok=True)
    return p


# ====================================================================== redaction primitives
def redact_proxy(value: Any) -> Any:
    """``http://user:pw@host:7890/x`` -> ``http://host:7890``; ``host:7890`` -> ``host:7890``.
    Anything that is not a string (or is empty) is returned unchanged."""
    if not isinstance(value, str) or not value.strip():
        return value
    s = value.strip()
    had_scheme = "://" in s
    parts = urlsplit(s if had_scheme else "//" + s)
    host = parts.hostname or ""
    if not host:                                   # unparsable: keep nothing but the scheme
        return (parts.scheme + "://") if parts.scheme else ""
    try:
        port = parts.port
    except ValueError:
        port = None
    out = host + (f":{port}" if port else "")
    return f"{parts.scheme}://{out}" if had_scheme and parts.scheme else out


def redact_path(value: Any) -> Any:
    """``C:\\Users\\me\\Downloads\\COZONE`` -> ``C:\\…\\COZONE``; ``\\\\nas\\share\\dl`` -> ``…\\dl``.
    A bare name (no separator) is returned unchanged; non-strings are returned unchanged."""
    if not isinstance(value, str) or not value.strip():
        return value
    s = value.strip()
    norm = s.replace("/", "\\").rstrip("\\")
    if "\\" not in norm:
        return s
    drive, rest = os.path.splitdrive(norm)
    last = rest.rstrip("\\").split("\\")[-1] if rest.strip("\\") else ""
    if drive and ":" in drive:
        return f"{drive}\\…\\{last}" if last else f"{drive}\\…"
    return f"…\\{last}" if last else "…"


def redact_basename(value: Any) -> Any:
    if not isinstance(value, str) or not value.strip():
        return value
    return value.strip().replace("/", "\\").rstrip("\\").split("\\")[-1]


def redact_settings(data: dict) -> dict:
    """A deep copy of a settings dict with everything private removed:

    * ``proxy`` (and any key containing *proxy*) -> scheme + host + port, credentials dropped
    * ``cookies.<platform>.file`` (and any ``file`` key inside ``cookies``) -> file name only
    * ``out_dir`` (and any key ending in dir / path / folder) -> drive + ``…`` + last folder
    * any key that looks like a secret (cookie / token / password / key / session) -> ``"<已隐去>"``
    * everything else is kept as is (numbers, flags, limits, window, theme ...)
    """
    def walk(key: str, v: Any, in_cookies: bool, in_proxy: bool = False) -> Any:
        # a key containing "proxy" taints everything below it: ``proxy_custom`` is {platform: url}, so the
        # recursion would otherwise see the platform name as the key and keep ``user:pass@`` (audit D1)
        in_proxy = in_proxy or bool(_PROXY_KEY_RE.search(key))
        if isinstance(v, dict):
            return {str(k): walk(str(k), x, in_cookies or key == "cookies", in_proxy) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(key, x, in_cookies, in_proxy) for x in v]
        if not isinstance(v, str):
            return v
        if in_proxy:
            return redact_proxy(v)
        if in_cookies:
            if key == "file":
                return redact_basename(v)
            return v if key in ("mode", "browser") else "<已隐去>"
        if _SECRET_KEY_RE.search(key) and key != "cookies":
            return "<已隐去>" if v else v
        if _PATH_KEY_RE.search(key):
            return redact_path(v)
        return v

    if not isinstance(data, dict):
        return {}
    return {str(k): walk(str(k), v, False) for k, v in data.items()}


def truncate_url(url: str) -> str:
    """Keep ``scheme://host/<path up to and including the id>``; the query string and fragment go.
    Falls back to scheme + host + first path segment when the id cannot be located.  v0.14: a magnet link keeps its
    first 8 hex digits only (:func:`short_magnet`)."""
    if not isinstance(url, str) or not url.strip():
        return ""
    s = url.strip()
    if s[:8].lower() == "magnet:?":
        return short_magnet(s)
    try:
        parts = urlsplit(s if "://" in s else "https://" + s)
    except ValueError:
        return s.split("?", 1)[0][:120]
    base = f"{parts.scheme}://{parts.netloc}"
    path = parts.path or "/"
    ident = ""
    try:
        from .router import classify

        ident = str(classify(s).ident or "")
    except Exception:  # noqa: BLE001 - the router is best effort here
        ident = ""
    if ident:
        low, want = path.lower(), ident.lower()
        i = low.find(want)
        if i >= 0:
            return base + path[: i + len(ident)]
    segs = [p for p in path.split("/") if p]
    return base + ("/" + "/".join(segs[:2]) if segs else "")


# task logs start with ``链接: <url>``; the query string (Instagram ``?igsh=`` sharer id, X ``?s=20&t=``) goes; v0.14: a
# magnet link is no URL with a query (bt_patterns shortens it)
_LOG_URL_QUERY_RE = re.compile(r"(链接[:：]\s*(?!magnet:)\S+?)[?#]\S*", re.I)
# v0.9: share links keep their query elsewhere in the logs too (e.g. the worker's 「→ <resolved short link>」 line):
# 小红书's xsec_token is a personal share token and appuid / shareRedId identify the person who shared it; v0.14:
# YouTube's si (who shared the link)
_LOG_SHARE_PARAM_RE = re.compile(r"\b(xsec_token|appuid|shareRedId|share_red_id|share_id|apptime|author_share|si)"
                                 r"=[^&\s\"'<>]*", re.I)

# v0.14 BT: a magnet link (up to white space, a quote or a bracket; never ending on a backslash, so a JSON escape
# after it stays whole), its first hash; a torrent ident in the text
_MAGNET_RE = re.compile(r"magnet:\?[^\s\"'<>（）【】「」]*(?<!\\)", re.I)
_MAGNET_HASH_RE = re.compile(r"xt(?:\.\d+)?=urn:(btih|btmh):(?:1220)?([0-9A-Za-z]{8})", re.I)
_IDENT_TEXT = ((re.compile(r"(?<![0-9A-Za-z])([0-9a-f]{8})[0-9a-f]{32}(?![0-9A-Za-z])"), r"\1…"),
               (re.compile(r"(?<![0-9A-Za-z])m([0-9a-f]{8})[0-9a-f]{56}(?![0-9A-Za-z])"), r"m\1…"),
               (re.compile(r"(\.incomplete(?:\\+|/+))(m?[0-9a-f]{8})[0-9a-f]{7,8}(?![0-9A-Za-z])", re.I), r"\1\2…"))
# a token that looks like a file name (an extension), for the torrents' file names
_FILE_TOKEN_RE = re.compile(r"[^\s\\/:*?\"<>|（）【】「」，。；、]+\.[0-9A-Za-z]{1,10}")


def short_magnet(uri: str) -> str:
    """A magnet link as the bundle shows it: its first hash's first 8 hex digits only, no name, no tracker
    (``magnet:?xt=urn:btih:1a2b3c4d…``; a base32 hash converted first); ``magnet:?`` when it names no hash."""
    from .torrent_meta import parse_magnet

    try:
        mg = parse_magnet(str(uri or ""))
        if mg.btih:
            return f"magnet:?xt=urn:btih:{mg.btih[:8]}…"
        if mg.btmh:
            return f"magnet:?xt=urn:btmh:1220{mg.btmh[4:12]}…"
    except ValueError:
        pass
    m = _MAGNET_HASH_RE.search(str(uri or ""))
    if not m:
        return "magnet:?"
    kind = m.group(1).lower()
    return f"magnet:?xt=urn:{kind}:{'1220' if kind == 'btmh' else ''}{m.group(2).lower()}…"


# the names of each stored .torrent, by its path and (mtime, size): 复制日志（已脱敏） runs on the GUI thread, so a
# big torrent is parsed once, not on every copy
_TORRENT_NAMES: dict = {}
_TORRENT_NAMES_MAX = 256


def _spellings(name, clean_name, visible) -> set:
    """Every spelling of a torrent / folder / file name the app writes: as the torrent spells it, as the safe layout
    does, as the rename notes of the log do, and (v0.14 review bt-1) as the task row, the notices and the engine's log
    show it - its hidden characters as 「�」 or left out (``bt_safety.shown`` / ``stripped``)."""
    from ..engines.bt_safety import shown, stripped

    s = str(name)
    return {s, clean_name(s), visible(s), shown(s), stripped(s)}


def _torrent_names(p: Path, clean_name, visible) -> Optional[tuple[frozenset, frozenset]]:
    """(folder / torrent names, file names) of the stored .torrent ``p``: each in every spelling the app writes
    (``_spellings``); None when it cannot be read."""
    from . import torrent_meta as TM

    try:
        stt = p.stat()
    except OSError:
        return None
    key, stamp = str(p), (stt.st_mtime_ns, stt.st_size)
    hit = _TORRENT_NAMES.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1], hit[2]
    try:
        info = TM.read_torrent(p)
    except (TM.TorrentError, ValueError, OSError):
        return None
    names = _spellings(info.name, clean_name, visible)
    files: set = set()
    for f in info.files:
        if not f.pad:
            files.update(_spellings(f.path[-1], clean_name, visible))
            for c in f.path[:-1]:
                names.update(_spellings(c, clean_name, visible))
    entry = (stamp, frozenset(names), frozenset(files))
    if len(_TORRENT_NAMES) >= _TORRENT_NAMES_MAX:
        _TORRENT_NAMES.clear()
    _TORRENT_NAMES[key] = entry                 # (the diagnostics bundle may clear it from another thread meanwhile)
    return entry[1], entry[2]


def _bt_names(root: Path, tasks: Optional[list] = None) -> tuple[set, set, list]:
    """(torrent and folder names, file names, BT folders) this app knows: the state files (name, final, root), the
    stored .torrent files (name, every file and folder name, also as the safe layout spells them), the BT tasks (their
    snapshot's name, their magnet's dn).  Read only."""
    from ..engines.bt_safety import clean_name, visible
    from . import torrent_meta as TM

    names: set = set()
    files: set = set()
    roots: list = []
    bt = root / TM.BT_APP_DIR
    for p in sorted((bt / TM.STATE_DIR).glob("*.json")) if (bt / TM.STATE_DIR).is_dir() else []:
        d = _load_json(p, {})
        if isinstance(d, dict):
            for k in ("name", "final"):
                if isinstance(d.get(k), str):
                    names.update(_spellings(d[k], clean_name, visible))
            if isinstance(d.get("root"), str) and d["root"].strip():
                roots.append(d["root"])
    for p in sorted((bt / TM.TORRENTS_DIR).glob("*.torrent")) if (bt / TM.TORRENTS_DIR).is_dir() else []:
        got = _torrent_names(p, clean_name, visible)
        if got is not None:
            names.update(got[0])
            files.update(got[1])
    for t in tasks if isinstance(tasks, list) else []:
        spec = t.get("spec") if isinstance(t, dict) and isinstance(t.get("spec"), dict) else {}
        if spec.get("platform") != "bt":
            continue
        x = t.get("xfer") if isinstance(t.get("xfer"), dict) else {}
        if isinstance(x.get("name"), str):
            names.update(_spellings(x["name"], clean_name, visible))
        try:
            names.update(_spellings(TM.parse_magnet(str(spec.get("url") or "")).name, clean_name, visible))
        except ValueError:
            pass
        if isinstance(spec.get("out_dir"), str) and spec["out_dir"].strip():
            roots.append(spec["out_dir"])
    return {n.strip() for n in names if n and len(n.strip()) >= 2}, \
        {f.strip() for f in files if f and len(f.strip()) >= 3}, roots


_SHORT_ASCII = re.compile(r"[0-9A-Za-z]{2,3}")


def _name_pattern(name: str) -> str:
    """The pattern of a torrent / folder / file name: the name anywhere, except a short ASCII one (「en」, 「SP」,
    「CD1」) - that one only as a word of its own (no ASCII letter or digit next to it; a JSON escape such as ``\\n``
    before it counts as a break), so 「token」 / 「speed」 stay readable."""
    pat = re.escape(name)
    if _SHORT_ASCII.fullmatch(name):
        pat = rf"(?:(?<=\\[nrtbf])|(?<![0-9A-Za-z])){pat}(?![0-9A-Za-z])"
    return pat


def bt_patterns(root: Path, raw_settings: Optional[dict] = None, tasks: Optional[list] = None) -> tuple[list, list]:
    """(needles, patterns) of the v0.14 BT redaction for :class:`_Scrubber` (module docstring): the BT folders as
    ``<BT 目录>`` needles; magnet links, torrent idents, a path below a BT folder, the torrents' names and their files'
    names as patterns."""
    s = raw_settings if isinstance(raw_settings, dict) else {}
    names, files, roots = _bt_names(root, tasks)
    if isinstance(s.get("bt_dir"), str) and s["bt_dir"].strip():
        roots.append(s["bt_dir"])
    needles = [(r, BT_DIR_TOKEN) for r in dict.fromkeys(roots)]
    tokens = re.escape(BT_DIR_TOKEN) + "|" + re.escape(OUT_DIR_TOKEN) + r"(?:\\+|/+)bt"
    patterns: list = [(_MAGNET_RE, lambda m: short_magnet(m.group(0))), *_IDENT_TEXT,
                      # (a path below a BT folder: the rest of it, up to the end of the line or a quote, never
                      # ending on a backslash; the separator kept as it is spelled, so a JSON string stays valid)
                      (re.compile(rf"({tokens})((?:\\+|/+))[^\r\n\"']+(?<!\\)"), rf"\1\2{BT_FILES_TOKEN}")]
    plain = {f.lower() for f in files if _FILE_TOKEN_RE.fullmatch(f)}
    odd = [(f, FILE_TOKEN) for f in files if not _FILE_TOKEN_RE.fullmatch(f)]          # (spaces, brackets ...)
    literal = [(n, TORRENT_TOKEN) for n in names] + odd
    for n, token in sorted(literal, key=lambda x: -len(x[0]))[:BT_NAMES_MAX]:
        patterns.append((re.compile(_name_pattern(n), re.I), token))
    if plain:
        patterns.append((_FILE_TOKEN_RE, lambda m: FILE_TOKEN if m.group(0).lower() in plain else m.group(0)))
    return needles, patterns


def proxy_credentials(settings_dict: dict) -> list[str]:
    """Every proxy URL carrying ``user:pass@`` anywhere under a key containing *proxy* (``proxy``,
    ``proxy_custom.<platform>``, nested lists ...), in the order found; duplicates removed."""
    out: list[str] = []

    def walk(key: str, v: Any, in_proxy: bool) -> None:
        in_proxy = in_proxy or bool(_PROXY_KEY_RE.search(key))
        if isinstance(v, dict):
            for k, x in v.items():
                walk(str(k), x, in_proxy)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(key, x, in_proxy)
        elif in_proxy and isinstance(v, str) and "@" in v and v.strip() and v.strip() not in out:
            out.append(v.strip())

    if isinstance(settings_dict, dict):
        walk("", settings_dict, False)
    return out


def _userinfo(url: str) -> str:
    """``user:pass`` of a proxy URL ('' when it has none)."""
    s = url.strip()
    parts = urlsplit(s if "://" in s else "//" + s)
    if parts.username is None:
        return ""
    return parts.username + (f":{parts.password}" if parts.password is not None else "")


class _Scrubber:
    """Replace the private strings (home dir, download root, proxy with credentials) inside free text.

    ``pairs`` are literal needles (matched case-insensitively, both slash flavours) -> token; ``patterns``
    are ready regexes -> replacement, applied after the literals.  URL query strings after ``链接:`` in
    task logs are always dropped."""

    def __init__(self, pairs: Iterable[tuple[str, str]], patterns: Iterable[tuple[re.Pattern[str], str]] = ()):
        self._pairs: list[tuple[re.Pattern[str], str]] = []
        for needle, token in pairs:
            n = (needle or "").strip().rstrip("\\/")
            if len(n) < 3:
                continue
            # v0.13: a separator is any run of backslashes or slashes - also as JSON and a Python repr write it
            # (doubled; a repr inside JSON: four) - and JSON with ensure_ascii spells the rest as \uXXXX
            parts = [p for p in re.split(r"[\\/]+", n) if p]
            sep = r"(?:\\+|/+)"
            forms = [sep.join(re.escape(p) for p in parts)]
            asc = sep.join(re.escape(json.dumps(p)[1:-1]) for p in parts)
            if asc != forms[0]:
                forms.append(asc)
            self._pairs.append((re.compile("|".join(forms), re.I), token))
        # longest needles first so "<home>\Downloads\COZONE" wins over "<home>"
        self._pairs.sort(key=lambda p: -len(p[0].pattern))
        self._patterns: list[tuple[re.Pattern[str], str]] = [(_LOG_URL_QUERY_RE, r"\1"),
                                                              (_LOG_SHARE_PARAM_RE, r"\1=<已隐去>"), *patterns]

    def __call__(self, text: str) -> str:
        for pat, token in self._pairs:
            text = pat.sub(token, text)
        for pat, repl in self._patterns:
            text = pat.sub(repl, text)
        return text


def username_pattern(name: str) -> Optional[re.Pattern[str]]:
    """The Windows user name as a *path component* only: ``C:\\Users\\<name>\\…`` / ``/home/<name>/``.
    A bare word match would turn ``max_tasks`` / ``sleep`` into ``<用户>…`` for a user called max / lee
    (audit D3); with the separator context even a 1–2 character name is safe to replace."""
    n = (name or "").strip()
    if not n or n in (".", ".."):
        return None
    return re.compile(r"(?<=[\\/])" + re.escape(n) + r"(?=[\\/]|$|[\s\"'`,;:)\]>])", re.I | re.M)


# ====================================================================== info.json
def _variant() -> str:
    try:
        from ..__main__ import _bundle_variant

        return _bundle_variant()
    except Exception:  # noqa: BLE001
        return "source" if not getattr(sys, "frozen", False) else "unknown"


def _qt_version() -> Optional[str]:
    try:
        from PySide6.QtCore import qVersion

        return qVersion()
    except Exception:  # noqa: BLE001
        return None


def _ffmpeg_present() -> bool:
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        return bool(exe) and os.path.exists(exe)
    except Exception:  # noqa: BLE001
        return False


def _extractor_versions() -> dict:
    out: dict = {}
    try:
        from . import updater

        for pkg, (ver, kind) in updater.active_versions().items():
            out[pkg] = {"version": ver, "source": kind}
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"[:200]
    return out


def _screens() -> list[dict]:
    try:
        from PySide6.QtGui import QGuiApplication

        app = QGuiApplication.instance()
        if app is None:
            return []
        out = []
        for s in app.screens():
            g = s.geometry()
            out.append({"name": s.name(), "size": [g.width(), g.height()], "dpi": round(s.logicalDotsPerInch(), 1),
                        "scale": round(s.devicePixelRatio(), 2)})
        return out
    except Exception:  # noqa: BLE001
        return []


def collect_info() -> dict:
    """The ``info.json`` content (no paths, no user name)."""
    try:
        from .. import __version__
    except Exception:  # noqa: BLE001
        __version__ = "?"
    we_loaded = "PySide6.QtWebEngineWidgets" in sys.modules
    try:
        we_importable = we_loaded or importlib.util.find_spec("PySide6.QtWebEngineWidgets") is not None
    except Exception:  # noqa: BLE001
        we_importable = False
    try:
        win = _platform.platform()
    except Exception:  # noqa: BLE001
        win = sys.platform
    return {
        "version": __version__,
        "variant": _variant(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "webengine": {"importable": we_importable, "loaded": we_loaded},
        "qt": _qt_version(),
        "ffmpeg": _ffmpeg_present(),
        "extractors": _extractor_versions(),
        "python": _platform.python_version(),
        "os": win,
        "screens": _screens(),
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


# ====================================================================== summaries
def _load_json(path: Path, default):
    try:
        if path.exists():
            return json.loads(path.read_text("utf-8-sig"))
    except Exception:  # noqa: BLE001
        pass
    return default


def tasks_summary(tasks: Optional[Iterable[dict]], recent: int = RECENT_TASKS) -> dict:
    """``{"total", "by_status", "by_platform", "recent": [...]}`` from ``TaskState.to_dict()`` dicts.
    Only platform / kind / status / message / error_kind / ended / counters / a truncated URL are kept."""
    rows = [t for t in (tasks or []) if isinstance(t, dict)]
    by_status: dict[str, int] = {}
    by_platform: dict[str, int] = {}
    finished = []
    for t in rows:
        spec = t.get("spec") if isinstance(t.get("spec"), dict) else {}
        status = str(t.get("status") or "?")
        platform = str(spec.get("platform") or "?")
        by_status[status] = by_status.get(status, 0) + 1
        by_platform[platform] = by_platform.get(platform, 0) + 1
        if status in ("queued", "running"):
            continue
        finished.append({
            "platform": platform, "kind": str(spec.get("kind") or ""), "status": status,
            "message": str(t.get("message") or "")[:300], "error_kind": str(t.get("error_kind") or ""),
            "url": truncate_url(str(spec.get("url") or "")),
            "ok": int(t.get("ok") or 0), "skip": int(t.get("skip") or 0), "fail": int(t.get("fail") or 0),
            "ended": _fmt_ts(t.get("ended")), "incomplete": bool(t.get("incomplete", False)),
        })
    finished.sort(key=lambda d: d["ended"], reverse=True)
    return {"total": len(rows), "by_status": by_status, "by_platform": by_platform, "recent": finished[:recent]}


def _fmt_ts(v) -> str:
    try:
        f = float(v or 0)
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(f)) if f > 0 else ""
    except (TypeError, ValueError, OverflowError, OSError):      # (a hand-edited 1e300 must not stop the bundle)
        return ""


def _int(v) -> int:
    """A count from a saved value; junk -> 0 (never an error)."""
    try:
        return int(float(v or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def subscriptions_summary(items: Optional[Iterable[dict]]) -> dict:
    rows = [s for s in (items or []) if isinstance(s, dict)]
    by_platform: dict[str, int] = {}
    out = []
    for s in rows:
        p = str(s.get("platform") or "?")
        by_platform[p] = by_platform.get(p, 0) + 1
        out.append({"name": str(s.get("name") or s.get("ident") or "")[:80], "platform": p,
                    "kind": str(s.get("kind") or ""), "fail_streak": _int(s.get("fail_streak")),
                    "last_ok": bool(s.get("last_ok", True)), "last_error_kind": str(s.get("last_error_kind") or ""),
                    "last_run": _fmt_ts(s.get("last_run")),
                    # v0.12: what decides whether / when it runs and pops a balloon, and this machine's last problem
                    "paused": s.get("paused") is True, "interval_hours": _int(s.get("interval_hours")),
                    "notify": s.get("notify") is not False, "local_at": _fmt_ts(s.get("local_at"))})
    failing = sum(1 for s in out if s["fail_streak"] > 0)
    return {"count": len(rows), "by_platform": by_platform, "failing": failing, "items": out}


def library_stats(lib) -> dict:
    if lib is None:
        return {"available": False}
    out: dict = {"available": True}
    try:
        out["stats"] = lib.stats()
    except Exception as e:  # noqa: BLE001
        out["stats_error"] = f"{type(e).__name__}: {e}"[:200]
    usage = getattr(lib, "usage", None)
    if callable(usage):
        try:
            out["usage"] = usage(group_by="platform")
        except Exception as e:  # noqa: BLE001
            out["usage_error"] = f"{type(e).__name__}: {e}"[:200]
    return out


def env_dump(environ: Optional[dict] = None) -> str:
    env = dict(os.environ if environ is None else environ)
    lines = []
    for k in sorted(env):
        if k.upper() in ENV_NEVER or not k.upper().startswith(ENV_PREFIXES):
            continue
        v = env[k]
        vals = [redact_path(x) if ("\\" in x or "/" in x) else x for x in v.split(os.pathsep)] if v else [""]
        lines.append(f"{k}={os.pathsep.join(str(x) for x in vals)}")
    return "\n".join(lines) + "\n"


# ====================================================================== logs
def _log_folders(logs: Path, days: int, now: float) -> list[Path]:
    """Per-task day folders of the last ``days`` days (by folder name, mtime as fallback), newest first."""
    out = []
    cutoff = now - days * 86400
    for d in sorted(logs.iterdir(), reverse=True) if logs.is_dir() else []:
        if not d.is_dir():
            continue
        try:
            stamp = time.mktime(time.strptime(d.name, "%Y-%m-%d")) + 86400     # end of that day
        except ValueError:
            try:
                stamp = d.stat().st_mtime
            except OSError:
                continue
        if stamp >= cutoff:
            out.append(d)
    return out


def _read_text(p: Path) -> str:
    try:
        return p.read_text("utf-8", errors="replace")
    except OSError:
        return ""


def _read_text_tail(p: Path, cap: int) -> str:
    """``_read_text`` for a file that may be huge: at most ``cap`` bytes from its end (started at a line boundary),
    preceded by a 「…truncated…」 line naming the original size - the newest lines of a log are the ones a diagnosis
    needs.  A file within ``cap`` is read whole, exactly as before."""
    try:
        size = p.stat().st_size
    except OSError:
        return ""
    if size <= cap:
        return _read_text(p)
    try:
        with p.open("rb") as fh:
            fh.seek(size - cap)
            data = fh.read(cap)
    except OSError:
        return ""
    cut = data.find(b"\n")                       # drop the partial first line (unless the chunk is one long line)
    if 0 <= cut < len(data) - 1:
        data = data[cut + 1:]
    return f"…truncated…（原文件 {size} 字节，仅保留最后 {cap} 字节）\n" + data.decode("utf-8", errors="replace")


# ====================================================================== nicknames (v0.11)
def nickname_patterns(nicknames: Iterable[str]) -> list[tuple[re.Pattern[str], str]]:
    """Replacement patterns for the saved account nicknames (2+ characters; a 1-character name would eat ordinary
    text -- the 「登录账号：」 pattern still covers it), then the 「登录账号：…」 line pattern (last, so a saved name
    with a space is replaced whole first)."""
    pats: list[tuple[re.Pattern[str], str]] = []
    seen = set()
    for n in sorted({str(x).strip() for x in nicknames or () if str(x).strip()}, key=lambda s: -len(s)):
        if len(n) >= 2 and n not in seen:
            seen.add(n)
            pats.append((re.compile(re.escape(n), re.I), NICK_TOKEN))
    pats.append((_ACCOUNT_LINE_RE, r"\1" + NICK_TOKEN))
    return pats


def _nicknames(root: Path) -> list[str]:
    """Nicknames from ``<root>/cookies/*.meta.json`` (the login window's meta, core/cookies.py)."""
    out = []
    folder = root / "cookies"
    try:
        files = sorted(folder.glob("*.meta.json")) if folder.is_dir() else []
    except OSError:
        files = []
    for f in files:
        d = _load_json(f, {})
        if not isinstance(d, dict):
            continue
        check = d.get("check") if isinstance(d.get("check"), dict) else {}
        for v in (d.get("nickname"), check.get("nickname")):
            if isinstance(v, str) and v.strip():
                out.append(v.strip())
    return out


def make_scrubber(raw_settings: Optional[dict] = None, nicknames: Optional[Iterable[str]] = None,
                  root: Optional[Path] = None, tasks: Optional[list] = None) -> "_Scrubber":
    """The redaction of the bundle's text files (home dir, download root, proxy credentials, user name, account
    nicknames, share tokens, task-log URL queries; v0.14: magnets, torrent idents, names and paths of torrents).
    ``nicknames`` default: the saved meta under ``root``; ``tasks`` (TaskState dicts) default: its tasks.json."""
    raw_settings = raw_settings if isinstance(raw_settings, dict) else {}
    out_dir = str(raw_settings.get("out_dir") or "")
    base = Path(root) if root is not None else _settings.app_dir()
    try:
        bt_needles, bt_pats = bt_patterns(base, raw_settings,
                                          tasks if tasks is not None else _load_json(base / "tasks.json", []))
    except Exception:  # noqa: BLE001 - the magnet and ident rules need nothing read
        bt_needles, bt_pats = [], [(_MAGNET_RE, lambda m: short_magnet(m.group(0))), *_IDENT_TEXT]
    pairs = [(str(Path.home()), HOME_TOKEN)]
    if out_dir:
        pairs.append((out_dir, OUT_DIR_TOKEN))
    pairs += bt_needles
    for url in proxy_credentials(raw_settings):
        pairs.append((url, PROXY_TOKEN))
        info = _userinfo(url)
        if info:
            pairs.append((info + "@", "<代理凭据>@"))
            if ":" in info:
                pw = info.split(":", 1)[1]
                pairs.append((pw, "<已隐去>"))
                pairs.append((unquote(pw), "<已隐去>"))
    patterns: list = list(bt_pats)
    patterns.append((_AUTH_BEARER_RE, r"\1<已隐去>"))
    bridge_state = _load_json(base / "browser_bridge.json", None)
    if isinstance(bridge_state, dict):
        bridge_tok = bridge_state.get("token")
        if isinstance(bridge_tok, str) and len(bridge_tok.strip()) >= 16:
            patterns.append((re.compile(re.escape(bridge_tok.strip())), "<已隐去>"))
    hifi_prefs_raw = _load_json(base / _HIFI_AUDIO_PREFS_FILENAME, None)
    if isinstance(hifi_prefs_raw, dict):
        for dev_k in ("preferred_device_id", "device_id", "device_name", "display_name", "device_label"):
            raw_dev = hifi_prefs_raw.get(dev_k)
            if isinstance(raw_dev, str):
                dev_val = raw_dev.strip()
                if len(dev_val) >= 6 and dev_val.lower() not in _HIFI_SCRUB_SKIP_WORDS:
                    pairs.append((dev_val, "<音频设备>"))
    music_dl_prefs_raw = _load_json(base / "music_downloader_prefs.json", None)
    if isinstance(music_dl_prefs_raw, dict):
        raw_dl_dir = music_dl_prefs_raw.get("download_dir")
        if isinstance(raw_dl_dir, str):
            dl_dir = raw_dl_dir.strip()
            if len(dl_dir) >= 4 and ("\\" in dl_dir or "/" in dl_dir):
                pairs.append((dl_dir, OUT_DIR_TOKEN))
    v = os.environ.get("USERPROFILE", "")
    if len(v) >= 3:
        pairs.append((v, HOME_TOKEN))
    user_re = username_pattern(os.environ.get("USERNAME", ""))
    if user_re is not None:
        patterns.append((user_re, "<用户>"))
    if nicknames is None:
        nicknames = _nicknames(base)
    patterns.extend(nickname_patterns(nicknames))
    return _Scrubber(pairs, patterns)


def scrub_text(text: str, settings_dict: Optional[dict] = None, nicknames: Optional[Iterable[str]] = None,
               app_dir: Optional[os.PathLike | str] = None) -> str:
    """``text`` with the bundle's redaction applied (「复制日志（已脱敏）」); never raises."""
    try:
        root = Path(app_dir) if app_dir is not None else _settings.app_dir()
        raw = settings_dict if settings_dict is not None else _load_json(root / "settings.json", {})
        return make_scrubber(raw, nicknames, root)(str(text or ""))
    except Exception:  # noqa: BLE001 - the copy must still work; fall back to the share-token rule alone
        return _LOG_SHARE_PARAM_RE.sub(r"\1=<已隐去>", str(text or ""))


def _is_quarantine_name(name: str, db_filename: str) -> bool:
    low = name.lower()
    db_low = db_filename.lower()
    stem_low = Path(db_filename).stem.lower()
    if not (low.startswith(db_low) or low.startswith(f"{stem_low}-damaged-")):
        return False
    if low == db_low or low in (f"{db_low}-wal", f"{db_low}-shm", f"{db_low}-journal"):
        return False
    return (
        ".corrupt" in low
        or "-damaged-" in low
        or low.endswith(".bad")
        or bool(_NEVER_BAD_RE.search(low))
    )


def _exec_fetch_one_ro(conn: sqlite3.Connection, sql: str) -> Any:
    with contextlib.closing(conn.execute(sql)) as cur:
        row = cur.fetchone()
        return row[0] if row is not None and len(row) > 0 else None


def _close_sqlite_quietly(conn: sqlite3.Connection | None) -> None:
    if conn is not None:
        close_fn = getattr(conn, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:  # noqa: BLE001
                pass


def _file_size_or_zero(path: Path) -> int:
    try:
        return int(path.stat().st_size) if path.is_file() else 0
    except OSError:
        return 0


def _inspect_sqlite_readonly(db_path: Path) -> tuple[str, str]:
    try:
        uri = f"file:{quote(db_path.as_posix(), safe='/:')}?mode=ro"
        need_query_only = False
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        except sqlite3.Error:
            conn = sqlite3.connect(str(db_path), timeout=2.0)
            need_query_only = True
        try:
            if need_query_only:
                try:
                    _exec_fetch_one_ro(conn, "PRAGMA query_only=ON")
                except sqlite3.Error:
                    pass
            try:
                _exec_fetch_one_ro(conn, "PRAGMA busy_timeout=2000")
            except sqlite3.Error:
                pass
            qval = _exec_fetch_one_ro(conn, "PRAGMA quick_check(1)")
            res = str(qval).strip() if qval is not None else "ok"
            qc = "ok" if res.lower() == "ok" else res[:160]
            journal_mode = ""
            try:
                jval = _exec_fetch_one_ro(conn, "PRAGMA journal_mode")
                if jval is not None:
                    journal_mode = str(jval).strip().lower()
            except sqlite3.Error:
                journal_mode = ""
            return qc, journal_mode
        finally:
            _close_sqlite_quietly(conn)
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        err_name = type(exc).__name__
        del exc
        if "locked" in msg or "busy" in msg:
            return "busy", ""
        return f"error: {err_name}", ""
    except (sqlite3.DatabaseError, OSError) as exc:
        err_name = type(exc).__name__
        del exc
        return f"error: {err_name}", ""


def _file_intact_binary(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _file_intact_json(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
        return isinstance(parsed, dict)
    except Exception:  # noqa: BLE001
        return False


_SOURCE_TELEMETRY_FILENAME = "source_health_telemetry.json"
_HIFI_AUDIO_PREFS_FILENAME = "hifi_audio_prefs.json"
_HIFI_SCRUB_SKIP_WORDS: frozenset[str] = frozenset(
    {
        "default",
        "system",
        "unknown",
        "wasapi_exclusive",
        "wasapi_shared_hifi",
        "qt_multimedia",
        "bit_perfect_bypass",
        "custom_peq",
        "producing",
        "mixing",
        "standard",
        "exhigh",
        "lossless",
    }
)
_MUSIC_TASTE_REQUIRED_TABLES: frozenset[str] = frozenset(
    {
        "music_taste_events",
        "music_genre_bandit_stats",
        "music_disliked_entities",
        "music_cooccurrence",
    }
)
_KNOWN_TELEMETRY_NAMESPACES: frozenset[str] = frozenset(
    {
        "aggregation",
        "bt",
        "bulk_queue",
        "cinema",
        "cnhifi",
        "comic",
        "custom",
        "default",
        "ebook",
        "javdb",
        "library",
        "live",
        "music",
        "netdisk",
        "opds",
        "podcast",
        "resource",
        "sites",
        "vhub",
        "zlib",
    }
)
_FORBIDDEN_NS_SCHEMES: frozenset[str] = frozenset(
    {"http", "https", "ws", "wss", "ftp", "ftps", "file", "magnet", "socks", "socks4", "socks5", "bearer", "token"}
)
_SAFE_TELEMETRY_NS_RE = re.compile(r"^[a-z][a-z0-9_-]{0,19}$")
_TELEMETRY_META_KEYS: frozenset[str] = frozenset(
    {"schema", "version", "updated_at", "saved_at", "generated_at", "created_at", "ts", "timestamp"}
)
_TELEMETRY_METRIC_HINT_KEYS: frozenset[str] = frozenset(
    {
        "ewma_ms",
        "ewma_latency_ms",
        "avg_ewma_ms",
        "avg_ms",
        "latency_ewma_ms",
        "latency_ms",
        "cool_until",
        "cooldown_until",
        "open_until",
        "circuit_open_until",
        "blocked_until",
        "mute_until",
        "cooldown_remaining_s",
        "cooldown_remaining",
        "is_cooling",
        "cooled_down",
        "breaker_open",
        "circuit_open",
        "is_open",
        "ok",
        "fail",
        "fails",
        "streak",
        "consecutive_failures",
        "success_count",
        "failure_count",
        "status",
        "state",
        "circuit_state",
        "last_ok",
        "last_fail",
        "last_error",
    }
)
_TELEMETRY_COOL_UNTIL_KEYS: tuple[str, ...] = (
    "cool_until",
    "cooldown_until",
    "open_until",
    "circuit_open_until",
    "blocked_until",
    "mute_until",
)
_TELEMETRY_COOL_BOOL_KEYS: tuple[str, ...] = (
    "is_cooling",
    "cooled_down",
    "breaker_open",
    "circuit_open",
    "is_open",
)
_TELEMETRY_COOL_STATUSES: frozenset[str] = frozenset(
    {"open", "open_circuit", "cooling", "cooldown", "cooled_down", "tripped", "circuit_open"}
)
_TELEMETRY_LATENCY_KEYS: tuple[str, ...] = (
    "ewma_ms",
    "ewma_latency_ms",
    "avg_ewma_ms",
    "avg_ms",
    "latency_ewma_ms",
    "latency_ms",
)
_MAX_TELEMETRY_MS = 3_600_000.0


def _shannon_bits(text: str) -> float:
    if not text:
        return 0.0
    counts: dict[str, int] = {}
    for ch in text:
        counts[ch] = counts.get(ch, 0) + 1
    n = float(len(text))
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _sanitize_telemetry_namespace(raw_ns: Any, *, fallback: str = "custom") -> str:
    """Return a clean namespace tag, collapsing any URL, host, IP, or token-like string into ``fallback``."""
    if not isinstance(raw_ns, str):
        return fallback
    low = raw_ns.strip().lower()
    if not low:
        return fallback
    if low in _KNOWN_TELEMETRY_NAMESPACES:
        return low
    if low in _FORBIDDEN_NS_SCHEMES:
        return fallback
    if any(ch in low for ch in (".", ":", "/", "\\", "@", "?", "=", "&", "#")):
        return fallback
    if not _SAFE_TELEMETRY_NS_RE.fullmatch(low):
        return fallback
    digit_count = sum(1 for ch in low if ch.isdigit())
    if digit_count > 2:
        return fallback
    if len(low) >= 12 and _shannon_bits(low) >= 3.2:
        return fallback
    return low


def _finite_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) else None


def _is_metric_leaf_dict(obj: Any) -> bool:
    if not isinstance(obj, dict) or not obj:
        return False
    if any(k in _TELEMETRY_METRIC_HINT_KEYS for k in obj):
        return True
    return all(not isinstance(v, (dict, list)) for v in obj.values())


def _extract_source_metric(entry: dict[str, Any], ts: float) -> tuple[bool, float | None]:
    is_cooling = False
    saw_until_key = False
    for uk in _TELEMETRY_COOL_UNTIL_KEYS:
        if uk in entry:
            saw_until_key = True
            uval = _finite_float(entry.get(uk))
            if uval is not None and uval > ts:
                is_cooling = True
                break
    if not is_cooling:
        for bk in _TELEMETRY_COOL_BOOL_KEYS:
            if entry.get(bk) is True:
                is_cooling = True
                break
    if not is_cooling:
        for sk in ("status", "state", "circuit_state"):
            sval = entry.get(sk)
            if isinstance(sval, str) and sval.strip().lower() in _TELEMETRY_COOL_STATUSES:
                is_cooling = True
                break
    if not is_cooling and not saw_until_key:
        for rk in ("cooldown_remaining_s", "cooldown_remaining", "remaining_cooldown_s"):
            rval = _finite_float(entry.get(rk))
            if rval is not None and rval > 0.0:
                is_cooling = True
                break

    ewma_ms: float | None = None
    for lk in _TELEMETRY_LATENCY_KEYS:
        if lk in entry:
            lval = _finite_float(entry.get(lk))
            if lval is not None and lval > 0.0:
                ewma_ms = min(_MAX_TELEMETRY_MS, lval)
                break
    return is_cooling, ewma_ms


def _infer_namespace_from_composite_key(raw_key: Any, entry: dict[str, Any]) -> str:
    for nk in ("namespace", "ns", "subsystem", "domain"):
        if isinstance(entry.get(nk), str) and entry[nk].strip():
            return _sanitize_telemetry_namespace(entry[nk], fallback="custom")
    if isinstance(raw_key, str) and ":" in raw_key:
        prefix, rest = raw_key.split(":", 1)
        p_low = prefix.strip().lower()
        if p_low and p_low not in _FORBIDDEN_NS_SCHEMES and not rest.startswith("//"):
            cand = _sanitize_telemetry_namespace(p_low, fallback="")
            if cand:
                return cand
    return "default"


def collect_source_health_summary(root: Path | None = None, *, now: float | None = None) -> dict[str, Any]:
    """Build a strictly desensitized per-namespace source health aggregation.

    Reports ONLY namespace counts (healthy sources, circuit-breaker cooling sources) and average
    EWMA latency in milliseconds.  Strips 100% of custom source IDs, URLs, tokens, hosts, and error strings.
    """
    ts = time.time() if now is None else float(now)
    base = Path(root) if root is not None else _settings.app_dir()
    buckets: dict[str, list[tuple[bool, float | None]]] = {}

    def _record_entry(ns: str, entry: Any) -> None:
        if not isinstance(entry, dict):
            return
        buckets.setdefault(ns, []).append(_extract_source_metric(entry, ts))

    def _ingest_namespace_container(ns: str, container: Any) -> None:
        if isinstance(container, list):
            for item in container:
                if isinstance(item, dict):
                    item_ns = (
                        _sanitize_telemetry_namespace(item.get("namespace"), fallback=ns)
                        if isinstance(item.get("namespace"), str) and item.get("namespace", "").strip()
                        else ns
                    )
                    _record_entry(item_ns, item)
            return
        if not isinstance(container, dict):
            return
        if _is_metric_leaf_dict(container):
            _record_entry(ns, container)
            return
        inner_sources = container.get("sources")
        if isinstance(inner_sources, (dict, list)) and not _is_metric_leaf_dict(inner_sources):
            _ingest_namespace_container(ns, inner_sources)
            return
        for _src_id, val in container.items():
            if isinstance(val, dict):
                _record_entry(ns, val)

    telemetry_path = base / _SOURCE_TELEMETRY_FILENAME
    telemetry_present = False
    try:
        telemetry_present = telemetry_path.is_file()
    except OSError:
        telemetry_present = False

    raw_tel = _load_json(telemetry_path, None) if telemetry_present else None
    if isinstance(raw_tel, dict):
        if isinstance(raw_tel.get("namespaces"), dict):
            for raw_ns, ns_val in raw_tel["namespaces"].items():
                ns = _sanitize_telemetry_namespace(raw_ns, fallback="custom")
                _ingest_namespace_container(ns, ns_val)
        elif any(isinstance(raw_tel.get(k), (dict, list)) for k in ("sources", "records", "entries")):
            for list_key in ("sources", "records", "entries"):
                coll = raw_tel.get(list_key)
                if isinstance(coll, dict):
                    for comp_k, item in coll.items():
                        if isinstance(item, dict):
                            ns = _infer_namespace_from_composite_key(comp_k, item)
                            _record_entry(ns, item)
                elif isinstance(coll, list):
                    for item in coll:
                        if isinstance(item, dict):
                            ns = _infer_namespace_from_composite_key("", item)
                            _record_entry(ns, item)
        else:
            for top_k, top_v in raw_tel.items():
                if str(top_k).strip().lower() in _TELEMETRY_META_KEYS:
                    continue
                if isinstance(top_v, dict) and _is_metric_leaf_dict(top_v):
                    ns = _infer_namespace_from_composite_key(top_k, top_v)
                    _record_entry(ns, top_v)
                elif isinstance(top_v, (dict, list)):
                    ns = _sanitize_telemetry_namespace(top_k, fallback="custom")
                    _ingest_namespace_container(ns, top_v)
    elif isinstance(raw_tel, list):
        for item in raw_tel:
            if isinstance(item, dict):
                ns = _infer_namespace_from_composite_key("", item)
                _record_entry(ns, item)

    # Supplement with legacy bt_source_health.json / netdisk_source_health.json if those namespaces are absent
    for fallback_ns, fallback_fname in (
        ("bt", "bt_source_health.json"),
        ("netdisk", "netdisk_source_health.json"),
    ):
        if fallback_ns in buckets:
            continue
        fb_data = _load_json(base / fallback_fname, None)
        if isinstance(fb_data, dict) and fb_data:
            _ingest_namespace_container(fallback_ns, fb_data)

    namespaces_out: dict[str, dict[str, Any]] = {}
    total_healthy = 0
    total_cooling = 0
    all_latencies: list[float] = []

    for ns in sorted(buckets):
        rows = buckets[ns]
        cooling_n = sum(1 for cooling, _ms in rows if cooling)
        healthy_n = len(rows) - cooling_n
        ns_lats = [ms for _cooling, ms in rows if ms is not None and ms > 0.0]
        avg_ms = round(sum(ns_lats) / len(ns_lats), 2) if ns_lats else 0.0
        namespaces_out[ns] = {
            "total_count": len(rows),
            "healthy_count": healthy_n,
            "cooling_count": cooling_n,
            "avg_ewma_ms": avg_ms,
        }
        total_healthy += healthy_n
        total_cooling += cooling_n
        all_latencies.extend(ns_lats)

    return {
        "telemetry_present": telemetry_present,
        "namespace_count": len(namespaces_out),
        "total_sources": total_healthy + total_cooling,
        "healthy_count": total_healthy,
        "cooling_count": total_cooling,
        "avg_ewma_ms": round(sum(all_latencies) / len(all_latencies), 2) if all_latencies else 0.0,
        "namespaces": namespaces_out,
    }


def _inspect_music_taste_tables_readonly(db_path: Path) -> bool:
    """Return True iff ``music_library.db`` exists, passes quick_check, and has all 4 taste profile tables."""
    try:
        if not db_path.is_file():
            return False
    except OSError:
        return False

    try:
        abs_path = Path(os.path.abspath(os.fspath(db_path)))
        posix = abs_path.as_posix()
        if not posix.startswith("/"):
            posix = "/" + posix
        uri = f"file:{quote(posix, safe='/:')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            try:
                _exec_fetch_one_ro(conn, "PRAGMA busy_timeout=2000")
                _exec_fetch_one_ro(conn, "PRAGMA query_only=ON")
            except sqlite3.Error:
                pass
            qval = _exec_fetch_one_ro(conn, "PRAGMA quick_check(1)")
            if str(qval or "").strip().lower() != "ok":
                return False
            with contextlib.closing(conn.execute("SELECT name FROM sqlite_master WHERE type='table'")) as cur:
                tables = {str(row[0]) for row in cur.fetchall() if row and row[0]}
            return _MUSIC_TASTE_REQUIRED_TABLES.issubset(tables)
        finally:
            _close_sqlite_quietly(conn)
    except (sqlite3.Error, OSError):
        return False


def collect_hifi_audio_summary(
    root: Path | None = None,
    *,
    endpoints: Optional[Iterable[Any]] = None,
) -> dict[str, Any]:
    """Build a strictly sanitized HiFi audio & taste-profile capability summary.

    Reports ONLY generic capability flags and closed-enum preference values
    (``wasapi_supported``, ``usb_dac_present``, ``transport_mode``, ``dsp_preset_id``,
    ``gapless_enabled``, ``music_taste_tables_ok``, etc.) — NEVER raw ``preferred_device_id``
    or personal OS endpoint/DAC/headset names.
    """
    base = Path(root) if root is not None else _settings.app_dir()
    prefs_path = base / _HIFI_AUDIO_PREFS_FILENAME
    try:
        prefs_present = prefs_path.is_file()
    except OSError:
        prefs_present = False

    transport_mode = "wasapi_exclusive"
    dsp_preset_id = "bit_perfect_bypass"
    gapless_enabled = True
    dop_enabled = True
    crossfeed_enabled = False
    replaygain_enabled = False
    preferred_quality = "hires"
    bit_perfect_configured = True

    try:
        from .music_playback import (
            HIFI_DSP_PRESET_IDS,
            HIFI_QUALITY_PREFERENCES,
            HIFI_TRANSPORT_MODES,
            load_hifi_audio_prefs,
        )

        prefs = load_hifi_audio_prefs(prefs_path)
        sanitized = prefs.to_anonymized_backup_dict()
        raw_tm = str(sanitized.get("transport_mode") or "")
        transport_mode = raw_tm if raw_tm in HIFI_TRANSPORT_MODES else "wasapi_exclusive"
        raw_dsp = str(sanitized.get("dsp_preset_id") or "")
        dsp_preset_id = raw_dsp if raw_dsp in HIFI_DSP_PRESET_IDS else "bit_perfect_bypass"
        raw_qual = str(sanitized.get("preferred_quality") or "")
        preferred_quality = raw_qual if raw_qual in HIFI_QUALITY_PREFERENCES else "hires"
        gapless_enabled = bool(sanitized.get("gapless_enabled", True))
        dop_enabled = bool(sanitized.get("dop_enabled", True))
        crossfeed_enabled = bool(sanitized.get("crossfeed_enabled", False))
        replaygain_enabled = bool(sanitized.get("replaygain_enabled", False))
        bit_perfect_configured = bool(prefs.is_bit_perfect_configured())
    except Exception:  # noqa: BLE001
        pass

    # HiFi WASAPI acoustic console removed in v1.2.4 (music workspace slimmed to pure downloader).
    wasapi_supported = False
    usb_dac_present = False
    if endpoints is not None:
        ep_list = list(endpoints)
        wasapi_supported = any(bool(getattr(ep, "supports_exclusive", False)) for ep in ep_list)
        usb_dac_present = any(bool(getattr(ep, "is_usb_dac", False)) for ep in ep_list)

    music_taste_tables_ok = _inspect_music_taste_tables_readonly(base / "music_library.db")

    return {
        "wasapi_supported": bool(wasapi_supported),
        "usb_dac_present": bool(usb_dac_present),
        "prefs_present": bool(prefs_present),
        "transport_mode": transport_mode,
        "dsp_preset_id": dsp_preset_id,
        "gapless_enabled": bool(gapless_enabled),
        "dop_enabled": bool(dop_enabled),
        "crossfeed_enabled": bool(crossfeed_enabled),
        "replaygain_enabled": bool(replaygain_enabled),
        "preferred_quality": preferred_quality,
        "bit_perfect_configured": bool(bit_perfect_configured),
        "music_taste_tables_ok": bool(music_taste_tables_ok),
    }


def collect_subsystem_health(root: Path | None = None, *, now: float | None = None) -> dict[str, Any]:
    """Offline health matrix for all 7 SQLite subsystems, settings recovery, BT breakers & credential presence.

    Never touches the network, never leaks secrets, and always closes SQLite handles cleanly.
    """
    ts = time.time() if now is None else float(now)
    base = Path(root) if root is not None else _settings.app_dir()
    try:
        dir_names = sorted(p.name for p in base.iterdir() if p.is_file()) if base.is_dir() else []
    except OSError:
        dir_names = []

    databases: dict[str, dict[str, Any]] = {}
    for subsystem, filename in SUBSYSTEM_DBS:
        db_path = base / filename
        wal_path = Path(f"{db_path}-wal")
        shm_path = Path(f"{db_path}-shm")
        exists = db_path.is_file()
        wal_exists = wal_path.is_file()
        shm_exists = shm_path.is_file()
        db_bytes = _file_size_or_zero(db_path) if exists else 0
        wal_bytes = _file_size_or_zero(wal_path) if wal_exists else 0
        shm_bytes = _file_size_or_zero(shm_path) if shm_exists else 0
        quarantined = [name for name in dir_names if _is_quarantine_name(name, filename)]
        is_legacy_optional = filename in LEGACY_OPTIONAL_SUBSYSTEM_DBS
        if exists:
            qc, journal_mode = _inspect_sqlite_readonly(db_path)
            if is_legacy_optional:
                status = "legacy_ok" if qc == "ok" else ("legacy_busy" if qc == "busy" else "legacy_error")
            else:
                status = "ok" if qc == "ok" else ("busy" if qc == "busy" else "degraded")
        else:
            qc, journal_mode = ("legacy_optional", "") if is_legacy_optional else ("missing", "")
            status = "legacy_optional" if is_legacy_optional else "missing"
        databases[filename] = {
            "name": filename,
            "subsystem": subsystem,
            "exists": exists,
            "ok": (not exists) or (qc == "ok"),
            "status": status,
            "legacy_optional": is_legacy_optional,
            "retired": is_legacy_optional,
            "quick_check": qc,
            "journal_mode": journal_mode,
            "db_bytes": db_bytes,
            "wal_exists": wal_exists,
            "wal_bytes": wal_bytes,
            "shm_exists": shm_exists,
            "shm_bytes": shm_bytes,
            "quarantined_files": quarantined,
            "quarantined_count": len(quarantined),
        }

    settings_recovered = any(
        n.lower() == "settings.json.bad" or n.lower().startswith("settings.json.bad-")
        for n in dir_names
    )

    bt_health = _load_json(base / "bt_source_health.json", {})
    bt_breaker_open_count = 0
    if isinstance(bt_health, dict):
        for entry in bt_health.values():
            if not isinstance(entry, dict):
                continue
            cool_until = _finite_float(entry.get("cool_until"))
            if cool_until is not None and cool_until > ts:
                bt_breaker_open_count += 1

    proxy_dpapi = (
        base / "proxy" / "subscriptions.dpapi"
        if root is not None and (base / "proxy" / "subscriptions.dpapi").exists()
        else _settings.cache_dir() / "proxy" / "subscriptions.dpapi"
    )
    javdb_intact = _file_intact_binary(base / "javdb_credentials.bin") or _file_intact_binary(
        base / "db-module" / "javdb_credentials.bin"
    )
    credential_files_status: dict[str, bool] = {
        "javdb_credentials": javdb_intact,
        "cnhifi_account": _file_intact_binary(base / "cnhifi_account.bin"),
        "zlib_account": _file_intact_binary(base / "zlib_account.bin"),
        "password_vault": _file_intact_json(base / "password_vault.json"),
        "browser_bridge": _file_intact_json(base / "browser_bridge.json"),
        "proxy_subscriptions": _file_intact_binary(proxy_dpapi),
    }

    return {
        "generated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
        "databases": databases,
        "wal_bytes_by_db": {fname: d["wal_bytes"] for fname, d in databases.items()},
        "total_db_bytes": sum(d["db_bytes"] for d in databases.values()),
        "total_wal_bytes": sum(d["wal_bytes"] for d in databases.values()),
        "existing_count": sum(1 for d in databases.values() if d["exists"]),
        "healthy_count": sum(1 for d in databases.values() if d["exists"] and d["quick_check"] == "ok"),
        "unhealthy_count": sum(
            1 for d in databases.values() if d["exists"] and d["quick_check"] not in ("ok", "busy")
        ),
        "legacy_optional_dbs": sorted(LEGACY_OPTIONAL_SUBSYSTEM_DBS),
        "active_subsystem_count": sum(
            1 for _sub, fname in SUBSYSTEM_DBS if fname not in LEGACY_OPTIONAL_SUBSYSTEM_DBS
        ),
        "legacy_optional_present_count": sum(
            1 for d in databases.values() if d["legacy_optional"] and d["exists"]
        ),
        "legacy_optional_absent_count": sum(
            1 for d in databases.values() if d["legacy_optional"] and not d["exists"]
        ),
        "quarantined_count": sum(len(d["quarantined_files"]) for d in databases.values()),
        "settings_recovered": settings_recovered,
        "bt_breaker_open_count": bt_breaker_open_count,
        "credential_files_status": credential_files_status,
        "db_tuning_profile": studio_db_tuning_profile(),
        "source_health_summary": collect_source_health_summary(base, now=ts),
        "hifi_audio_summary": collect_hifi_audio_summary(base),
    }


def checkpoint_subsystem_databases(root: Path | None = None) -> dict[str, Any]:
    """Run bounded SQLite WAL TRUNCATE/PASSIVE checkpoints across all existing subsystem DBs."""
    base = Path(root) if root is not None else _settings.app_dir()
    results: dict[str, dict[str, Any]] = {}
    checked = 0
    checkpointed = 0
    reclaimed_wal_bytes = 0

    for subsystem, filename in SUBSYSTEM_DBS:
        db_path = base / filename
        if not db_path.is_file():
            continue
        checked += 1
        wal_path = Path(f"{db_path}-wal")
        before_wal = _file_size_or_zero(wal_path)
        ok = False
        mode_used = "TRUNCATE"
        err_text = ""
        busy_flag = 0
        try:
            conn = sqlite3.connect(str(db_path), timeout=5.0)
            try:
                _exec_fetch_one_ro(conn, "PRAGMA busy_timeout=5000")
                bval = _exec_fetch_one_ro(conn, "PRAGMA wal_checkpoint(TRUNCATE)")
                busy_flag = int(bval) if bval is not None else 0
                if busy_flag != 0:
                    mode_used = "PASSIVE"
                    bval = _exec_fetch_one_ro(conn, "PRAGMA wal_checkpoint(PASSIVE)")
                    busy_flag = int(bval) if bval is not None else 0
                ok = True
                checkpointed += 1
            finally:
                _close_sqlite_quietly(conn)
        except sqlite3.Error as exc:
            err_text = f"{type(exc).__name__}: {exc}"[:120]
            del exc
        after_wal = _file_size_or_zero(wal_path)
        reclaimed = max(0, before_wal - after_wal)
        reclaimed_wal_bytes += reclaimed
        results[filename] = {
            "subsystem": subsystem,
            "ok": ok,
            "mode": mode_used,
            "busy": bool(busy_flag),
            "before_wal_bytes": before_wal,
            "after_wal_bytes": after_wal,
            "reclaimed_wal_bytes": reclaimed,
            "error": err_text,
        }

    return {
        "checked": checked,
        "checkpointed": checkpointed,
        "reclaimed_wal_bytes": reclaimed_wal_bytes,
        "databases": results,
    }


def _guard_summary(root: Path) -> Optional[dict]:
    d = _load_json(root / "login_guard.json", None)
    if not isinstance(d, dict):
        return None
    out = {}
    for k, v in d.items():
        if isinstance(v, dict):
            out[str(k)] = {"since": _fmt_ts(v.get("since")), "reason": str(v.get("reason") or "")[:300],
                           "url": truncate_url(str(v.get("url") or ""))}
    return out


def _notify_summary(root: Path) -> Optional[dict]:
    """notify_state.json (v0.12, core.notify_policy): per notice key when its balloon was last told, its sig and the
    day's count.  The keys are platform-level (login:<platform>, local:disk, auto:quiet ...), no account ids."""
    d = _load_json(root / "notify_state.json", None)
    if not isinstance(d, dict):
        return None
    out = {}
    for k, v in list(d.items())[:NOTIFY_KEYS]:
        if isinstance(v, dict):
            out[str(k)[:80]] = {"day": str(v.get("day") or "")[:10], "at": _fmt_ts(v.get("at")),
                                "sig": str(v.get("sig") or "")[:80], "n": _int(v.get("n"))}
    return out


def _strip_never_derivatives(base: str) -> str:
    cur = base
    while True:
        for suf in NEVER_DERIVATIVE_SUFFIXES:
            if cur.endswith(suf):
                cur = cur[: -len(suf)]
                break
        else:
            return cur


def never_bundled(name) -> bool:
    """v0.17 / v1.0.5: a file of this name (or its SQLite/backup derivatives) never goes into the bundle."""
    base = str(name or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()
    if not base:
        return False
    never_set = _NEVER_NAMES_SET if NEVER_NAMES is _DEFAULT_NEVER_NAMES else frozenset(n.lower() for n in NEVER_NAMES)
    if base in never_set or base.endswith(NEVER_SUFFIXES) or bool(_NEVER_BAD_RE.search(base)):
        return True
    stripped = _strip_never_derivatives(base)
    if stripped != base and stripped in never_set:
        return True
    if base.endswith(".tmp") and any(base.startswith(f"{n}.") for n in never_set):
        return True
    if _NEVER_CORRUPT_RE.search(base) and any(
        base.startswith(f"{n}.") or base.startswith(f"{n}-") for n in never_set
    ):
        return True
    if any(_is_quarantine_name(base, fn) for _sub, fn in SUBSYSTEM_DBS):
        return True
    return False


def _capture_files(root: Path) -> list[Path]:
    folder = root / "captures"
    try:
        files = [p for p in folder.rglob("*.json") if p.is_file() and not never_bundled(p.name)] \
            if folder.is_dir() else []
    except OSError:
        return []
    files.sort(key=lambda p: p.name, reverse=True)          # YYYYMMDD-HHMMSS prefix: newest first
    return files


# ====================================================================== bundle
def build_bundle(dest_dir: Optional[os.PathLike | str] = None, lib=None, sched_summary=None, *,
                 app_dir: Optional[os.PathLike | str] = None, settings_dict: Optional[dict] = None,
                 log_cap: int = LOG_CAP, log_days: int = LOG_DAYS, now: Optional[float] = None) -> Path:
    """Write the diagnostics zip and return its path.

    ``sched_summary`` is the scheduler's ``snapshot()`` (a list of task dicts) or an object with a
    ``snapshot()`` method; when omitted, ``tasks.json`` is read.  ``lib`` is the :class:`Library`
    (optional).  The keyword-only arguments exist for tests (``app_dir`` / ``settings_dict`` default to
    the real ones under %APPDATA%; ``log_cap`` / ``log_days`` are the per-task log budget)."""
    now = time.time() if now is None else now
    root = Path(app_dir) if app_dir is not None else _settings.app_dir()
    dest = Path(dest_dir) if dest_dir is not None else diagnostics_dir()
    dest.mkdir(parents=True, exist_ok=True)

    raw_settings = settings_dict if settings_dict is not None else _load_json(root / "settings.json", {})
    if not isinstance(raw_settings, dict):
        raw_settings = {}
    if sched_summary is None:
        tasks = _load_json(root / "tasks.json", [])
    elif hasattr(sched_summary, "snapshot"):
        try:
            tasks = sched_summary.snapshot()
        except Exception:  # noqa: BLE001
            tasks = []
    else:
        tasks = sched_summary
    # every proxy URL with credentials (global ``proxy`` AND ``proxy_custom.<platform>``): the whole URL, the
    # ``user:pass@`` part on its own (a ProxyError may quote it with another scheme) and the bare password; the
    # saved account nicknames (v0.11); v0.14: the BT names of these tasks -- see make_scrubber
    scrub = make_scrubber(raw_settings, None, root, tasks=tasks if isinstance(tasks, list) else [])
    subs = _load_json(root / "subscriptions.json", [])

    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    path = dest / f"COZONE-诊断-{stamp}.zip"
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".tmp", dir=str(dest))
    os.close(fd)                              # a private temp file per build: concurrent builds never share one
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o644)                  # mkstemp is 0600; the bundle is meant to be attached to a report
    except OSError:
        pass
    claimed: Optional[Path] = None            # the final name reserved with O_EXCL once the zip is complete
    replaced = False
    try:
        manifest: list[str] = []
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            def put(name: str, text: str) -> None:
                if never_bundled(name):             # v0.17: whoever asks
                    return
                z.writestr(name, scrub(text))
                manifest.append(name)

            def put_json(name: str, obj) -> None:
                put(name, json.dumps(obj, ensure_ascii=False, indent=1, default=str))

            put_json("info.json", collect_info())
            put_json("settings.json", redact_settings(raw_settings))
            health = _load_json(root / "health.json", None)
            if health is not None:
                put_json("health.json", health)
            put("env.txt", env_dump())
            put_json("tasks_summary.json", tasks_summary(tasks if isinstance(tasks, list) else []))
            put_json("subscriptions_summary.json", subscriptions_summary(subs if isinstance(subs, list) else []))
            put_json("library_stats.json", library_stats(lib))
            put_json("subsystem_health.json", collect_subsystem_health(root, now=now))
            guard = _guard_summary(root)
            if guard is not None:
                put_json("login_guard.json", guard)
            reminders = _notify_summary(root)
            if reminders is not None:
                put_json("notify_state.json", reminders)
            budget = int(CAPTURE_CAP)
            for f in _capture_files(root):            # already values-free; scrubbed like every text anyway
                text = _read_text(f)
                raw_len = len(text.encode("utf-8")) if text else 0
                if not raw_len or raw_len > budget:
                    continue
                budget -= raw_len
                try:
                    rel = f.relative_to(root).as_posix()
                except ValueError:
                    rel = f"captures/{f.name}"
                put(rel, text)

            logs = root / "logs"
            if logs.is_dir():
                for f in sorted(logs.iterdir()):
                    if f.is_file() and f.name.startswith(PROGRAM_LOGS):
                        put(f"logs/{f.name}", _read_text_tail(f, PROGRAM_LOG_CAP))    # bounded: tail + marker
                budget = int(log_cap)
                skipped = 0
                for day in _log_folders(logs, log_days, now):
                    files = [f for f in day.iterdir() if f.is_file() and not never_bundled(f.name)]
                    files.sort(key=lambda f: f.name, reverse=True)       # HHMMSS_ prefix: newest first
                    for f in files:
                        text = scrub(_read_text(f))
                        size = len(text.encode("utf-8"))
                        if size > budget:
                            skipped += 1
                            continue
                        budget -= size
                        z.writestr(f"logs/{day.name}/{f.name}", text)
                        manifest.append(f"logs/{day.name}/{f.name}")
                if skipped:
                    put("logs/README.txt", f"{skipped} 个任务日志因超出 {log_cap // 1048576} MB 上限未包含。\n")
            put("MANIFEST.txt", "\n".join(manifest) + "\n")
        n = 1
        while True:                           # claim the final name atomically: two builds never overwrite each other
            try:
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            except FileExistsError:
                n += 1
                path = dest / f"COZONE-诊断-{stamp}-{n}.zip"
                continue
            claimed = path
            break
        os.replace(tmp, path)
        replaced = True
        return path
    finally:
        try:
            tmp.unlink()                      # (after os.replace the temp name is gone already)
        except OSError:
            pass
        if claimed is not None and not replaced:
            try:
                claimed.unlink()              # a reserved, still empty final name of a failed build
            except OSError:
                pass


__all__ = ["build_bundle", "redact_settings", "redact_proxy", "redact_path", "truncate_url", "collect_info",
           "collect_subsystem_health", "collect_source_health_summary", "collect_hifi_audio_summary",
           "checkpoint_subsystem_databases",
           "SUBSYSTEM_DBS", "LEGACY_OPTIONAL_SUBSYSTEM_DBS", "NEVER_NAMES", "NEVER_SUFFIXES", "NEVER_DERIVATIVE_SUFFIXES",
           "proxy_credentials", "username_pattern", "nickname_patterns", "make_scrubber", "scrub_text",
           "tasks_summary", "subscriptions_summary", "library_stats", "env_dump", "diagnostics_dir",
           "LOG_CAP", "LOG_DAYS", "PROGRAM_LOG_CAP", "RECENT_TASKS", "CAPTURE_CAP", "NICK_TOKEN", "never_bundled",
           "short_magnet", "bt_patterns", "TORRENT_TOKEN", "FILE_TOKEN", "BT_DIR_TOKEN", "BT_FILES_TOKEN"]
