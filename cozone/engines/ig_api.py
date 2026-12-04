"""Anonymous (logged-out) Instagram web client.

Uses the same GraphQL operations that www.instagram.com itself runs for
visitors who are NOT logged in (verified working 2026-10):

  * PolarisLoggedOutDesktopWWWPostRootContentQuery  - one post / reel by media id
  * PolarisOwnerToTimelineMediaLoggedOutQuery_connection
        - a user's grid ("more posts from <user>"), cursor-paginated, 12/page,
          full media data (carousels, video_versions, DASH manifest)

The profile id comes from the profile HTML ("profile_id") or, as a fallback,
/api/v1/users/web_profile_info/.  doc_ids change from time to time; when the
built-in ones stop working the current ones are looked up in the site's JS
bundles.  Written from scratch for COZONE (no third-party code copied).
"""
from __future__ import annotations

import html
import json
import random
import re
import secrets
import time
import xml.etree.ElementTree as ET
from typing import Callable, Iterator, Optional

from ..core.errors import NeedVerifyError, TransientError
from .base import pick_quality, quality_of

ROOT = "https://www.instagram.com"
APP_ID = "936619743392459"
ASBD_ID = "359341"

Q_POST = "PolarisLoggedOutDesktopWWWPostRootContentQuery"
Q_TIMELINE = "PolarisOwnerToTimelineMediaLoggedOutQuery_connection"
DOC_IDS = {
    Q_POST: ["28919877754295492", "27130156389949648"],
    Q_TIMELINE: ["28846128828373170"],
}
_TL_PROVIDERS = ("PolarisShortDramaEnabled", "PolarisThreadsStyleCommentsEnabled")
# v0.16: the part of each answer the client reads (a field_exception elsewhere is a server note, not a failure), and
# where its records are (the step under it, the path length of one record: the post; root, edges, i, node)
ROOTS = {Q_POST: "xig_polaris_media", Q_TIMELINE: "xdt_get_owner_to_timeline_media_logged_out"}
RECORDS = {Q_POST: ("if_not_gated_logged_out", 2), Q_TIMELINE: ("edges", 4)}

_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"

NAV_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-User": "?1",
    "Sec-Fetch-Dest": "document",
    "Upgrade-Insecure-Requests": "1",
}


class RateLimited(Exception):
    """Instagram refuses further anonymous requests for now."""


class Gated(Exception):
    """Content exists but is not shown to logged-out visitors."""


class GraphQLServiceError(TransientError):
    """Instagram returned a server error or an incomplete listing, rather than an invalid operation id."""


def refusal_of_response(response) -> str:
    """A refused Instagram API response, before an extractor can hide it or retry it. No response body is logged."""
    raw = str(getattr(response, "text", "") or "")
    try:
        payload = json.loads(re.sub(r"^\s*for\s*\(;;\);\s*", "", raw))
    except (TypeError, ValueError):
        payload = None
    if isinstance(payload, dict):
        # An ordinary caption can itself say “please wait” or “checkpoint_required”. Only error-envelope fields
        # classify a successful JSON reply, never user-authored text inside the returned media data.
        messages = [str(payload.get(k) or "") for k in ("message", "error", "error_type")]
        errors = payload.get("errors")
        if isinstance(errors, list):
            messages.extend(str(e.get("message") or "") for e in errors if isinstance(e, dict))
        text = " ".join(messages).lower()
        checkpoint = bool(payload.get("checkpoint_url") or payload.get("challenge_url"))
        require_login = payload.get("require_login") is True
    else:
        text, checkpoint, require_login = raw[:65536].lower(), False, False
    location = str((getattr(response, "headers", None) or {}).get("Location", "")).lower()
    if (checkpoint or "checkpoint_required" in text or "challenge_required" in text
            or "/challenge/" in location or "/checkpoint/" in location):
        return "verify"
    if (getattr(response, "status_code", 0) in (401, 429) or "please wait a few minutes" in text
            or require_login or "feedback_required" in text or re.search(r'"require_login"\s*:\s*true', text)
            or "rate limit exceeded" in text):
        return "rate"
    return ""


def _has_login(session) -> bool:
    return any(getattr(c, "name", "") == "sessionid" and bool(getattr(c, "value", ""))
               for c in getattr(session, "cookies", ()))


def _profile_error(detail: str) -> GraphQLServiceError:
    return GraphQLServiceError(
        f"Instagram 暂时无法返回这个主页的帖子列表（{detail}）。可稍后重试；"
        "若浏览器中已登录并能查看该主页，可点程序上方「登录」→ Instagram，"
        "在程序内登录或导入 Cookie 后重试。浏览器里的登录不会自动同步到程序。")


def shortcode_to_id(code: str) -> str:
    if len(code) > 28:  # private-post links carry 28 extra chars
        code = code[:-28]
    if not code or any(ch not in _ALPHABET for ch in code):
        raise ValueError(f"无法识别的 Instagram 帖子代码: {code!r}")
    n = 0
    for ch in code:
        n = n * 64 + _ALPHABET.index(ch)
    return str(n)


# ------------------------------------------------------------------ media
def best_image(item: dict) -> Optional[str]:
    cands = [c for c in (((item.get("image_versions2") or {}).get("candidates")) or [])
             if isinstance(c, dict) and c.get("url")]
    if not cands:
        return item.get("display_uri") or item.get("display_url")
    if any(c.get("width") for c in cands):
        return max(cands, key=lambda c: (c.get("width") or 0) * (c.get("height") or 0))["url"]
    # no sizes given: the first candidate is the original (no "sNNNxNNN" resize marker)
    for c in cands:
        if not re.search(r"[_=]([sp])\d+x\d+", c["url"].split("?", 1)[-1]):
            return c["url"]
    return cands[0]["url"]


def dash_reps(mpd: str) -> tuple[list[dict], list[dict]]:
    """Every (video, audio) representation of a DASH manifest:
    ``{"url", "bw", "h", "w", "codecs", "q", "size"}`` - ``q`` = the quality cap's ``p`` number
    (``FBQualityLabel`` when given, else the short side), ``size`` = ``FBContentLength`` (bytes) or None."""
    try:
        root = ET.fromstring(mpd.encode("utf-8"))
    except Exception:
        return [], []
    vids, auds = [], []
    for aset in root.iter():
        if not aset.tag.endswith("AdaptationSet"):
            continue
        ctype = aset.get("contentType") or ""
        for rep in aset:
            if not rep.tag.endswith("Representation"):
                continue
            base = next((c.text for c in rep if c.tag.endswith("BaseURL") and c.text), None)
            if not base:
                continue
            mime = rep.get("mimeType") or ""
            try:
                size = int(rep.get("FBContentLength") or 0) or None
            except ValueError:
                size = None
            r = {
                "url": html.unescape(base.strip()),
                "bw": int(rep.get("bandwidth") or 0),
                "h": int(rep.get("height") or 0),
                "w": int(rep.get("width") or 0),
                "codecs": rep.get("codecs") or "",
                "size": size,
            }
            r["q"] = quality_of(r["w"], r["h"], rep.get("FBQualityLabel"))
            if ctype == "audio" or mime.startswith("audio"):
                auds.append(r)
            elif ctype == "video" or mime.startswith("video"):
                vids.append(r)
    return vids, auds


def parse_dash(mpd: str) -> tuple[Optional[dict], Optional[dict]]:
    """Return (best video rep, best audio rep) from a DASH manifest."""
    vids, auds = dash_reps(mpd)
    v = max(vids, key=lambda r: (r["h"] * r["w"], r["bw"])) if vids else None
    a = max(auds, key=lambda r: r["bw"]) if auds else None
    return v, a


def video_plan(item: dict, can_mux: bool, max_height: int = 0) -> Optional[dict]:
    """Pick the best way to fetch a video item.

    -> {"url": progressive_url, "dash": (video_url, audio_url|None) or None,
        "q": chosen p, "best_q": best p, "sizes": (video bytes, audio bytes) of the DASH pair or None}

    Without a cap: the DASH pair (needs ffmpeg) when its best representation is taller than the
    progressive file (or the progressive size is unknown), else the progressive file.
    ``max_height``: among the progressive file and every DASH video representation the best one not
    above the cap (``base.pick_quality``; on a tie the progressive file, no mux needed), else the
    smallest; a progressive file of unknown size class is only a fallback then.
    """
    versions = [v for v in (item.get("video_versions") or []) if isinstance(v, dict) and v.get("url")]
    prog, prog_h, prog_q = None, 0, 0
    if versions:
        if any(v.get("height") for v in versions):
            best = max(versions, key=lambda v: (v.get("width") or 0) * (v.get("height") or 0))
            prog, prog_h = best["url"], best.get("height") or 0
            prog_q = quality_of(best.get("width"), best.get("height"))
        else:
            prog = versions[0]["url"]
    vids, auds = [], []
    mpd = item.get("video_dash_manifest")
    if mpd and can_mux:
        vids, auds = dash_reps(mpd)
        if not (auds or not item.get("has_audio", False)):
            vids = []                              # muted DASH of a video with sound: unusable
    a = max(auds, key=lambda r: r["bw"]) if auds else None

    def plan(v: Optional[dict], q: int, best_q: int) -> dict:
        if v is None:
            return {"url": prog, "dash": None, "q": q, "best_q": best_q, "sizes": None}
        return {"url": prog, "dash": (v["url"], a["url"] if a else None), "q": q, "best_q": best_q,
                "sizes": (v.get("size"), a.get("size") if a else None)}

    if not max_height:
        v = max(vids, key=lambda r: (r["h"] * r["w"], r["bw"])) if vids else None
        if v and (not prog_h or v["h"] > prog_h):
            return plan(v, v["q"], max(v["q"], prog_q))
        if not prog:
            return None
        return plan(None, prog_q, max([prog_q] + [r["q"] for r in vids]))
    cands = [{"rep": r, "q": r["q"], "rank": (0, r["h"] * r["w"], r["bw"])} for r in vids]
    if prog and (prog_q or not cands):
        cands.append({"rep": None, "q": prog_q, "rank": (1, 0, 0)})
    chosen, best = pick_quality(cands, max_height, rank=lambda c: c["rank"])
    if chosen is None:
        return None
    return plan(chosen["rep"], chosen["q"], best["q"])


def media_items(node: dict) -> list[dict]:
    """Flatten a post into its media items (carousel children or the post itself)."""
    return list(node.get("carousel_media") or []) or [node]


def is_video(item: dict) -> bool:
    return item.get("media_type") == 2 or bool(item.get("video_versions"))


def caption_text(node: dict) -> str:
    """Caption of a post. Both logged-out queries return ``caption: {"text": ...} | null``;
    the legacy GraphQL shape (``edge_media_to_caption``) is accepted as a fallback."""
    cap = node.get("caption")
    if isinstance(cap, dict) and cap.get("text"):
        return str(cap["text"])
    if isinstance(cap, str):
        return cap
    edges = ((node.get("edge_media_to_caption") or {}).get("edges")) or []
    for e in edges:
        t = ((e or {}).get("node") or {}).get("text")
        if t:
            return str(t)
    return ""


# ------------------------------------------------------------------ client
class IGClient:
    def __init__(self, session, log: Callable[[str, str], None] = None,
                 sleep: float = 0.0, timeout: float = 30.0):
        self.s = session
        self.s.headers.setdefault("Accept-Language", "en-US,en;q=0.9")
        self.log = log or (lambda m, lvl="info": None)
        self.sleep = sleep
        self.timeout = timeout
        self.lsd: Optional[str] = None
        self._pages: dict[str, str] = {}
        self._docs = {k: list(v) for k, v in DOC_IDS.items()}
        self._discovered = False

    # -- basics -------------------------------------------------------------
    @property
    def csrf(self) -> str:
        tok = self.s.cookies.get("csrftoken", domain=".instagram.com") or self.s.cookies.get("csrftoken")
        if not tok:
            tok = secrets.token_urlsafe(24)[:32]
            self.s.cookies.set("csrftoken", tok, domain=".instagram.com", path="/")
        return tok

    def page(self, path: str) -> str:
        if path in self._pages:
            return self._pages[path]
        r = self.s.get(ROOT + path, headers=NAV_HEADERS, timeout=self.timeout)
        if _has_login(self.s) and ("/challenge" in r.url or refusal_of_response(r) == "verify"):
            raise NeedVerifyError("Instagram 要求验证这个账号：请在「登录管理」里完成验证后再试")
        if "/accounts/login" in r.url or "/challenge" in r.url:
            raise RateLimited(f"页面被重定向到登录页 ({r.url.split('?')[0]})")
        if r.status_code == 429:
            raise RateLimited("HTTP 429")
        if r.status_code == 404:
            self._pages[path] = ""
            return ""
        r.raise_for_status()
        text = r.text
        lsd = (re.search(r'"LSD",\[\],\{"token":"([^"]+)"', text)
               or re.search(r'id="__eqmc"[^>]*>\{[^<]*?"l":"([^"]+)"', text)
               or re.search(r'"lsd":"([^"]+)"', text))
        if lsd:
            self.lsd = lsd.group(1)
        self._pages[path] = text
        return text

    def _ensure_lsd(self, path: str = "/instagram/") -> None:
        if not self.lsd:
            self.page(path)

    def pause(self, base: float = 2.0) -> None:
        time.sleep(max(self.sleep, base) + random.uniform(0, 1.2))

    # -- GraphQL ------------------------------------------------------------
    def graphql(self, opname: str, variables: dict, referer: str) -> dict:
        self._ensure_lsd()
        waits = [] if _has_login(self.s) else [30, 90]
        tried: set[str] = set()
        while True:
            doc = next((d for d in self._docs[opname] if d not in tried), None)
            if doc is None:
                if not self._discovered and self._discover_doc_ids():
                    continue
                raise RuntimeError(f"Instagram 接口已变化，无法调用 {opname}")
            headers = {
                "Accept": "*/*",
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": ROOT,
                "Referer": referer,
                "X-ASBD-ID": ASBD_ID,
                "X-CSRFToken": self.csrf,
                "X-FB-Friendly-Name": opname,
                "X-FB-LSD": self.lsd or "",
                "X-IG-App-ID": APP_ID,
                "X-Requested-With": "XMLHttpRequest",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Dest": "empty",
            }
            body = {
                "lsd": self.lsd or "",
                "fb_api_caller_class": "RelayModern",
                "fb_api_req_friendly_name": opname,
                "server_timestamps": "true",
                "variables": json.dumps(variables, separators=(",", ":")),
                "doc_id": doc,
            }
            r = self.s.post(ROOT + "/api/graphql", headers=headers, data=body, timeout=self.timeout)
            text = r.text or ""
            try:
                data = json.loads(text)
            except ValueError:
                data = None
            errors = data.get("errors") if isinstance(data, dict) else None
            errors = [e for e in errors if isinstance(e, dict)] if isinstance(errors, list) else []
            refusal = refusal_of_response(r)
            if refusal == "verify":
                if _has_login(self.s):
                    raise NeedVerifyError("Instagram 要求验证这个账号：请在「登录管理」里完成验证后再试")
                raise RateLimited("Instagram 要求人机验证，已停止匿名请求")
            limited = (r.status_code in (401, 429)
                       or refusal == "rate"
                       or '"require_login":true' in text
                       or (isinstance(data, dict) and data.get("require_login") is True)
                       or "Please wait a few minutes" in text
                       or any(e.get("code") == 1675004 or "rate limit exceeded" in str(e.get("message", "")).lower()
                              for e in errors))
            if limited:
                if not waits:
                    raise RateLimited(f"HTTP {r.status_code}")
                w = waits.pop(0)
                self.log(f"Instagram 匿名请求被限流 (HTTP {r.status_code})，{w} 秒后重试…", "warn")
                time.sleep(w)
                continue
            if any("field_exception" in str(e.get("message", "")).lower() for e in errors) \
                    and not _only_a_note(data, errors, ROOTS.get(opname, ""), RECORDS.get(opname)):
                # A resolver failed (also possible with a partial dict in data). Replacing doc_ids cannot establish
                # that this profile is private or needs a login, and must not hide the actual server error.
                if opname == Q_TIMELINE:
                    raise _profile_error("服务端 field_exception")
                raise GraphQLServiceError("Instagram 服务端暂时无法返回帖子数据（field_exception），可稍后重试。")
            if isinstance(data, dict) and isinstance(data.get("data"), dict):
                return data["data"]
            # wrong / outdated doc_id, or HTML error page -> try the next one
            msg = ""
            if isinstance(data, dict) and data.get("errors"):
                msg = str(data["errors"][0].get("message", ""))[:120]
            self.log(f"{opname} doc_id {doc} 无效 (HTTP {r.status_code}) {msg}", "debug")
            tried.add(doc)

    def _discover_doc_ids(self) -> bool:
        """Look up current doc_ids in the JS bundles referenced by a public page."""
        self._discovered = True
        self.log("正在从 Instagram 网页脚本中查找最新的接口 ID…", "info")
        pages = [p for p in self._pages.values() if p] or [self.page("/instagram/")]
        urls: list[str] = []
        for p in pages:
            for u in re.findall(r'"(https:\\?/\\?/static\.cdninstagram\.com\\?/rsrc\.php\\?/[^"]+?\.js[^"]*)"', p):
                u = html.unescape(u.replace("\\/", "/"))
                if u not in urls:
                    urls.append(u)
        want = set(self._docs)
        found: dict[str, str] = {}
        for u in urls[:700]:
            try:
                js = self.s.get(u, timeout=self.timeout).text
            except Exception:
                continue
            for name in want - set(found):
                m = re.search(r'__d\("' + re.escape(name)
                              + r'_instagramRelayOperation",\[\],\(function\([^)]*\)\{[^}]{0,80}?exports="(\d+)"', js)
                if m:
                    found[name] = m.group(1)
            if len(found) == len(want):
                break
        new = False
        for name, doc in found.items():
            if doc not in self._docs[name]:
                self._docs[name].insert(0, doc)
                new = True
        return new

    # -- high level ---------------------------------------------------------
    def post(self, code: str) -> dict:
        """Return the media dict of a post/reel. Raises Gated if hidden from logged-out visitors."""
        media_id = shortcode_to_id(code)
        referer = f"{ROOT}/p/{code}/"
        data = self.graphql(Q_POST, {"media_id": media_id}, referer)
        root = data.get("xig_polaris_media") or {}
        media = root.get("if_not_gated_logged_out")
        if media:
            return media
        # fallback: data prefetched into the post page itself
        try:
            page = self.page(f"/p/{code}/")
        except RateLimited:
            page = ""
        media = _find_prefetched_media(page)
        if media:
            return media
        if root or data:
            raise Gated(code)
        raise RuntimeError("Instagram 返回了空数据")

    def embed_images(self, code: str) -> list[str]:
        """Last resort: full-size image URLs from the public embed page (no video)."""
        r = self.s.get(f"{ROOT}/p/{code}/embed/captioned/", headers=NAV_HEADERS, timeout=self.timeout)
        if not r.ok:
            return []
        out = []
        for m in re.finditer(r'class="EmbeddedMediaImage"[^>]*?srcset="([^"]+)"', r.text):
            best, bw = None, -1
            for part in html.unescape(m.group(1)).split(","):
                bits = part.strip().rsplit(" ", 1)
                w = int(bits[1].rstrip("w")) if len(bits) == 2 and bits[1].rstrip("w").isdigit() else 0
                if w > bw:
                    best, bw = bits[0], w
            if best:
                out.append(best)
        return out

    def user_info(self, username: str) -> dict:
        """-> {"id", "username", "is_private"}; raises LookupError if the user doesn't exist."""
        info: dict = {"username": username}
        page = ""
        try:
            page = self.page(f"/{username}/")
        except RateLimited:
            pass
        m = re.search(r'"profile_id":"(\d+)"', page) or re.search(r'"page_id":"profilePage_(\d+)"', page)
        if m:
            info["id"] = m.group(1)
            # only meaningful when the timeline comes back empty
            info["is_private"] = '"is_private":true' in page
            return info
        # fallback: the public profile API (often rate-limited anonymously)
        try:
            r = self.s.get(f"{ROOT}/api/v1/users/web_profile_info/", params={"username": username},
                           headers={"X-IG-App-ID": APP_ID, "X-ASBD-ID": ASBD_ID, "Accept": "*/*",
                                    "X-Requested-With": "XMLHttpRequest", "X-CSRFToken": self.csrf,
                                    "Referer": f"{ROOT}/{username}/"},
                           timeout=self.timeout)
            if r.status_code == 404:
                raise LookupError(username)
            if r.ok:
                u = (r.json().get("data") or {}).get("user")
                if not u:
                    raise LookupError(username)
                info.update(id=u["id"], username=u.get("username") or username,
                            is_private=bool(u.get("is_private")))
                return info
        except LookupError:
            raise
        except Exception:
            pass
        if page and ("PolarisErrorRoot" in page or "Page Not Found" in page or "isn&#039;t available" in page or "isn't available" in page):
            raise LookupError(username)
        raise RateLimited("无法获取用户 ID")

    def timeline(self, owner_id: str, referer: str) -> Iterator[dict]:
        after = None
        first = True
        cursors: set[str] = set()
        while True:
            if not first:
                self.pause(2.0)
            first = False
            variables = {
                "additional_media_to_fetch": None,
                "after": after,
                "first": 12,
                "media_id_to_filter": None,
                "owner_id": str(owner_id),
            }
            for p in _TL_PROVIDERS:
                variables[f"__relay_internal__pv__{p}relayprovider"] = False
            data = self.graphql(Q_TIMELINE, variables, referer)
            conn = data.get("xdt_get_owner_to_timeline_media_logged_out")
            if (not isinstance(conn, dict) or not isinstance(conn.get("edges"), list)
                    or not isinstance(conn.get("page_info"), dict)):
                raise _profile_error("返回数据缺少帖子列表或分页信息")
            for edge in conn["edges"]:
                node = edge.get("node")
                if node:
                    yield node
            info = conn["page_info"]
            if info.get("has_next_page") is False:
                return
            cursor = info.get("end_cursor")
            if info.get("has_next_page") is not True or not isinstance(cursor, str) or not cursor:
                raise _profile_error("列表尚未结束，但没有返回下一页游标")
            if cursor in cursors:
                raise _profile_error("下一页游标重复，列表未完整")
            cursors.add(cursor)
            after = cursor


def _only_a_note(data, errors: list, root: str, records=None) -> bool:
    """v0.16: the field_exception errors of a GraphQL answer are a server note beside complete data: the part the
    client reads (``root``, with ``edges`` and ``page_info`` for a listing) is there and no error's path names it, its
    edges or its page info (a deeper path or another part of the answer).  ``records`` (step, length): an error about a
    record (one post of the page, the post) is a note only for a field inside a record that is there."""
    body = data.get("data") if isinstance(data, dict) else None
    part = body.get(root) if isinstance(body, dict) and root else None
    if not isinstance(part, dict) or not part:
        return False
    if "edges" in part or "page_info" in part:
        if not isinstance(part.get("edges"), list) or not isinstance(part.get("page_info"), dict):
            return False
    for e in errors:
        if "field_exception" not in str(e.get("message", "")).lower():
            continue
        path = e.get("path")
        if not isinstance(path, list) or not path:
            return False
        if path[0] == root and (len(path) == 1 or path[1] in ("edges", "page_info") and len(path) == 2):
            return False
        if path[0] == root and records and path[1] == records[0] and (
                len(path) <= records[1] or not _record_there(body, path[:records[1]])):
            return False                    # (the error took that post - or the post - away: not complete)
    return True


def _record_there(body: dict, path: list) -> bool:
    """The value at ``path`` in ``body`` is a non-empty dict (a record the answer does carry)."""
    obj = body
    for step in path:
        if isinstance(obj, dict) and isinstance(step, str):
            obj = obj.get(step)
        elif isinstance(obj, list) and isinstance(step, int) and not isinstance(step, bool) and 0 <= step < len(obj):
            obj = obj[step]
        else:
            return False
    return isinstance(obj, dict) and bool(obj)


def _find_conn(obj):
    if isinstance(obj, dict):
        if "edges" in obj and "page_info" in obj:
            return obj
        for v in obj.values():
            r = _find_conn(v)
            if r:
                return r
    return None


def _find_prefetched_media(page: str) -> Optional[dict]:
    if not page or "xig_polaris_media" not in page:
        return None
    for m in re.finditer(r'<script type="application/json"[^>]*>(.*?)</script>', page, re.S):
        blob = m.group(1)
        if "xig_polaris_media" not in blob:
            continue
        try:
            data = json.loads(blob)
        except ValueError:
            continue
        stack = [data]
        while stack:
            o = stack.pop()
            if isinstance(o, dict):
                x = o.get("xig_polaris_media")
                if isinstance(x, dict) and x.get("if_not_gated_logged_out"):
                    return x["if_not_gated_logged_out"]
                stack.extend(o.values())
            elif isinstance(o, list):
                stack.extend(o)
    return None
