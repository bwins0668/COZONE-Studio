"""Minimal Threads web client (plain HTTP, works without login).

How the Threads web app exposes data to logged-out visitors (verified 2026-10):
  * Every page embeds Relay "preloader" results in ``<script type="application/json" data-sjs>``
    blobs. A post page contains ``data.media`` (BarcelonaPostPageTargetQuery), a profile page
    contains the first 4 threads in ``data.mediaData`` (BarcelonaProfileThreadsTabDirectQuery).
  * ``POST /api/graphql`` accepts anonymous requests with the page's ``LSD`` token. The profile
    feed paginates with BarcelonaProfileThreadsTabRefetchableDirectQuery (``after`` cursor,
    max 25 threads per page). Its doc_id is not in the HTML, so a known value is used and, if it
    stops working, it is re-discovered from the site's JS bundles and cached.
"""
from __future__ import annotations

import base64
import html as htmlmod
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterator, Optional

from .base import pick_quality, quality_of

BASE = "https://www.threads.com"
APP_ID = "238260118697367"

Q_PROFILE_DIRECT = "BarcelonaProfileThreadsTabDirectQuery"
Q_PROFILE_REFETCH = "BarcelonaProfileThreadsTabRefetchableDirectQuery"
Q_POST = "BarcelonaPostPageTargetQuery"

# Known doc_ids (2026-10-31). Overridden by the page preloaders / the discovery cache.
KNOWN_DOCS = {
    Q_PROFILE_REFETCH: "30052483217673456",
    Q_PROFILE_DIRECT: "39634282946217079",
    Q_POST: "28873012262365569",
}

NAV_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}

_SJS_RE = re.compile(r'<script type="application/json"[^>]*\bdata-sjs\b[^>]*>(.*?)</script>', re.S)
_CACHE_FILE = os.path.join(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(),
                           "COZONE", "cache", "threads_docs.json")
_cache_lock = threading.Lock()


class ApiError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = int(status or 0)

    @property
    def rate_limited(self) -> bool:
        return self.status == 429 or "429" in str(self)


# ------------------------------------------------------------------ html helpers
def sjs_blobs(html: str) -> list[Any]:
    out = []
    for raw in _SJS_RE.findall(html):
        if "__bbox" not in raw:
            continue
        try:
            out.append(json.loads(raw))
        except ValueError:
            pass
    return out


def preloader(html: str, query_name: str) -> Optional[dict]:
    """Return {"queryID", "variables", ...} of a Relay preloader announced in the page."""
    i = html.find(f'"queryName":"{query_name}"')
    while i >= 0:
        st = html.rfind('{"actorID"', 0, i)
        if st >= 0:
            try:
                obj, _ = json.JSONDecoder().raw_decode(html[st:])
                if obj.get("queryName") == query_name:
                    return obj
            except ValueError:
                pass
        i = html.find(f'"queryName":"{query_name}"', i + 1)
    return None


def page_tokens(html: str) -> dict:
    t = {}
    m = re.search(r'"LSD",\[\],\{"token":"([^"]+)"', html)
    t["lsd"] = m.group(1) if m else ""
    m = re.search(r'"DTSGInitialData",\[\],\{"token":"([^"]+)"', html)
    t["dtsg"] = m.group(1) if m else ""
    m = re.search(r'"USER_ID":"(\d+)"', html)
    t["viewer"] = m.group(1) if m else "0"
    return t


def walk(obj: Any) -> Iterator[dict]:
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            yield o
            stack.extend(o.values())
        elif isinstance(o, list):
            stack.extend(o)


def is_post(d: dict) -> bool:
    return ("code" in d and "pk" in d and "taken_at" in d and isinstance(d.get("user"), dict))


def find_post(blobs: list, code: str) -> Optional[dict]:
    for b in blobs:
        for d in walk(b):
            if d.get("code") == code and is_post(d):
                return d
    return None


def find_media_data(blobs: list) -> Optional[dict]:
    for b in blobs:
        for d in walk(b):
            md = d.get("mediaData")
            if isinstance(md, dict) and isinstance(md.get("edges"), list):
                return md
    return None


def is_private(html: str) -> bool:
    return '"text_post_app_is_private":true' in html


_ALPH = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def code_to_pk(code: str) -> str:
    code = code[:11]
    if not code or any(c not in _ALPH for c in code):
        raise ValueError(f"无法识别的 Threads 帖子代码: {code!r}")
    n = 0
    for c in code:
        n = n * 64 + _ALPH.index(c)
    return str(n)


# ------------------------------------------------------------------ media
def best_image(node: dict) -> Optional[str]:
    cands = (node.get("image_versions2") or {}).get("candidates") or []
    cands = [c for c in cands if c.get("url")]
    if not cands:
        return None
    return max(cands, key=lambda c: (c.get("width") or 0) * (c.get("height") or 0))["url"]


def _prog_long_side(v: dict) -> int:
    if v.get("width") and v.get("height"):
        return max(int(v["width"]), int(v["height"]))
    m = re.search(r"[?&]efg=([^&]+)", v.get("url", ""))
    if m:
        try:
            from urllib.parse import unquote
            tag = json.loads(base64.b64decode(unquote(m.group(1)) + "==")).get("vencode_tag", "")
            m2 = re.search(r"\.(\d{3,4})\.", tag)
            if m2:
                return int(m2.group(1))
        except Exception:  # noqa: BLE001
            pass
    return 0


def dash_reps(manifest: str) -> tuple[list[dict], Optional[dict]]:
    """Every video representation of a DASH manifest + the best audio one:
    ``{"url", "rank": (pixels, avc, bandwidth), "long", "q", "size"}`` - ``q`` = the quality cap's
    ``p`` number (``FBQualityLabel`` when given, else the short side), ``size`` = ``FBContentLength``."""
    if not manifest:
        return [], None
    vids, auds = [], []
    for m in re.finditer(r"<Representation\b([^>]*)>(.*?)</Representation>", manifest, re.S):
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
        bu = re.search(r"<BaseURL>(.*?)</BaseURL>", m.group(2), re.S)
        if not bu:
            continue
        url = htmlmod.unescape(bu.group(1).strip())
        bw = int(attrs.get("bandwidth") or 0)
        mime = attrs.get("mimeType", "")
        try:
            size = int(attrs.get("FBContentLength") or 0) or None
        except ValueError:
            size = None
        if mime.startswith("video"):
            w, h = int(attrs.get("width") or 0), int(attrs.get("height") or 0)
            avc = attrs.get("codecs", "").startswith("avc")
            vids.append({"url": url, "rank": (w * h, avc, bw), "long": max(w, h),
                         "q": quality_of(w, h, attrs.get("FBQualityLabel")), "size": size})
        elif mime.startswith("audio"):
            auds.append({"url": url, "bw": bw, "size": size})
    a = max(auds, key=lambda x: x["bw"]) if auds else None
    return vids, a


def _dash(v: dict, a: Optional[dict]) -> dict:
    return {"video": v["url"], "audio": a["url"] if a else None, "long": v["long"], "q": v["q"],
            "sizes": (v["size"], a["size"] if a else None)}


def parse_dash(manifest: str) -> Optional[dict]:
    """Best video + best audio representation of a DASH manifest."""
    vids, a = dash_reps(manifest)
    if not vids:
        return None
    return _dash(max(vids, key=lambda x: x["rank"]), a)


def video_info(node: dict, max_height: int = 0, can_mux: bool = True) -> Optional[dict]:
    """-> {"url": progressive mp4, "long", "dash": parse_dash()-like dict | None, "q", "best_q"}.

    Without a cap the DASH pair is used when its best representation's long side beats the
    progressive file's.  ``max_height``: among the progressive file (``q`` = short side, or the
    number of its ``vencode_tag``) and every DASH video representation the best one not above the
    cap, else the smallest (``base.pick_quality``; on a tie the progressive file, no mux needed);
    a progressive file of unknown quality is only the fallback of the DASH pair then.
    ``can_mux=False`` (no ffmpeg): the DASH pair cannot be used, the progressive file is the choice."""
    vv = [v for v in (node.get("video_versions") or []) if v.get("url")]
    if not vv:
        return None
    best = max(vv, key=lambda v: ((v.get("width") or 0) * (v.get("height") or 0), -(v.get("type") or 999)))
    info = {"url": best["url"], "long": _prog_long_side(best), "dash": None}
    prog_q = quality_of(best.get("width"), best.get("height")) or info["long"]
    vids, a = dash_reps(node.get("video_dash_manifest") or "") if can_mux else ([], None)
    if not max_height:
        if vids:
            dash = _dash(max(vids, key=lambda x: x["rank"]), a)
            if dash["long"] > info["long"]:
                info["dash"] = dash
        info["q"] = info["dash"]["q"] if info["dash"] else prog_q
        info["best_q"] = max([prog_q] + [v["q"] for v in vids])
        return info
    cands = [{"rep": v, "q": v["q"], "rank": (0,) + tuple(v["rank"])} for v in vids]
    if prog_q or not cands:
        cands.append({"rep": None, "q": prog_q, "rank": (1, 0, 0, 0)})
    chosen, top = pick_quality(cands, max_height, rank=lambda c: c["rank"])
    if chosen["rep"] is not None:
        info["dash"] = _dash(chosen["rep"], a)
    info["q"], info["best_q"] = chosen["q"], top["q"]
    return info


def media_of(post: dict, max_height: int = 0, can_mux: bool = True) -> list[dict]:
    """[{"kind": "image"|"video", "url": str, "dash": dict|None}] in display order
    (videos also carry ``q`` / ``best_q``, see ``video_info``)."""
    nodes = post.get("carousel_media") or [post]
    out = []
    for node in nodes:
        vi = video_info(node, max_height, can_mux)
        if vi:
            out.append({"kind": "video", **vi})
            continue
        mt = node.get("media_type")
        if mt in (1, 8) or node is not post:
            url = best_image(node)
            if url:
                out.append({"kind": "image", "url": url, "dash": None})
    return out


def share_info(post: dict) -> dict:
    return ((post.get("text_post_app_info") or {}).get("share_info") or {})


# ------------------------------------------------------------------ client
class Client:
    def __init__(self, session, timeout: float = 30, log: Callable[[str], None] = print):
        self.s = session
        self.timeout = timeout
        self.log = log
        self.tokens: dict = {"lsd": "", "dtsg": "", "viewer": "0"}
        self.referer = BASE + "/"

    def get_page(self, url: str) -> tuple[str, str]:
        r = self.s.get(url, headers=NAV_HEADERS, timeout=self.timeout)
        r.raise_for_status()
        html = r.text
        tok = page_tokens(html)
        if tok["lsd"]:
            self.tokens = tok
        self.referer = r.url
        return html, r.url

    def graphql(self, doc_id: str, variables: dict, friendly: str) -> dict:
        if not self.tokens.get("lsd"):
            raise ApiError("缺少 LSD token")
        viewer = self.tokens.get("viewer") or "0"
        data = {
            "av": viewer, "__user": viewer, "__a": "1", "__comet_req": "29",
            "lsd": self.tokens["lsd"], "doc_id": doc_id,
            "variables": json.dumps(variables, separators=(",", ":")),
            "fb_api_req_friendly_name": friendly, "fb_api_caller_class": "RelayModern",
            "server_timestamps": "true",
        }
        if self.tokens.get("dtsg"):
            data["fb_dtsg"] = self.tokens["dtsg"]
        headers = {
            "Accept": "*/*", "Origin": BASE, "Referer": self.referer,
            "X-FB-LSD": self.tokens["lsd"], "X-IG-App-ID": APP_ID,
            "X-CSRFToken": self.s.cookies.get("csrftoken", domain=".threads.com") or self.s.cookies.get("csrftoken") or "",
            "X-FB-Friendly-Name": friendly,
            "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty",
        }
        r = self.s.post(BASE + "/api/graphql", data=data, headers=headers, timeout=self.timeout)
        txt = r.text.lstrip()
        if txt.startswith("for (;;);"):
            txt = txt[9:]
        if r.status_code == 429:
            raise ApiError("HTTP 429 请求过于频繁", 429)
        try:
            obj, _ = json.JSONDecoder().raw_decode(txt)
        except ValueError:
            raise ApiError(f"HTTP {r.status_code}: 非 JSON 响应", r.status_code) from None
        if not obj.get("data"):
            errs = obj.get("errors") or [{"message": obj.get("error_summary") or obj.get("message") or "无数据"}]
            raise ApiError("; ".join(str(e.get("description") or e.get("message")) for e in errs)[:300])
        return obj

    # -------------------------------------------------------------- doc_id discovery
    @staticmethod
    def cached_doc(name: str) -> str:
        try:
            with open(_CACHE_FILE, encoding="utf-8") as f:
                return json.load(f).get(name) or KNOWN_DOCS.get(name, "")
        except Exception:  # noqa: BLE001
            return KNOWN_DOCS.get(name, "")

    @staticmethod
    def _store_doc(name: str, doc: str) -> None:
        with _cache_lock:
            try:
                with open(_CACHE_FILE, encoding="utf-8") as f:
                    d = json.load(f)
            except Exception:  # noqa: BLE001
                d = {}
            d[name] = doc
            try:
                from ..core.durable import atomic_write_text
                atomic_write_text(Path(_CACHE_FILE), json.dumps(d), keep_bak=0)
            except OSError:
                pass

    def discover_doc(self, html: str, name: str, skip: str = "") -> Optional[str]:
        """Scan the page's JS bundles for ``__d("<name>_...RelayOperation",...exports="<id>"``."""
        urls = list(dict.fromkeys(re.findall(
            r'"(https://static\.cdninstagram\.com/rsrc\.php/v[^"]+?\.js[^"]*)"', html.replace("\\/", "/"))))
        pat = re.compile(re.escape(name) + r'_[A-Za-z]*RelayOperation",\[\],\(function\([^)]*\)\{[a-z]\.exports="(\d+)"')
        self.log(f"正在从 {len(urls)} 个脚本中查找 {name} 的 doc_id …")
        found: list[str] = []
        stop = threading.Event()

        def scan(u):
            if stop.is_set():
                return
            try:
                t = self.s.get(u, timeout=self.timeout).text
            except Exception:  # noqa: BLE001
                return
            if name in t:
                m = pat.search(t)
                if m and m.group(1) != skip:
                    found.append(m.group(1))
                    stop.set()

        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(scan, urls))
        if found:
            self._store_doc(name, found[0])
            return found[0]
        return None
