"""小红书 (Xiaohongshu / RED) page parsing: pure functions, no network (see ``xiaohongshu_engine``).

Two page renderers carry the same note:
  * H5 (mobile user agent) ``/discovery/item/<id>``: ``window.__INITIAL_STATE__.noteData.data.noteData``
  * desktop ``/explore/<id>``: ``window.__INITIAL_STATE__.note.noteDetailMap[<id>].note``
Both describe images as ``imageList[]`` entries with a ``fileId`` (the CDN token of the uploaded original,
also recoverable from ``urlDefault`` / ``url``: ``http://<host>/<yyyymmddhhmm>/<32 hex>/<token>!<style>``),
live photos as image entries with ``livePhoto: true`` and their own ``stream``, and videos as
``video.media.stream.{h264,h265,av1,h266}[]`` (``masterUrl`` + ``backupUrls``, width / height / size) plus,
on the H5 page, ``video.consumer.originVideoKey`` = the uploaded original video (its size is in ``mediaV2``).

Profiles (desktop ``user.userPageData`` + ``user.notes[0]`` cards, H5 ``profile.userInfo`` + ``profile.noteData``)
are parsed into :class:`Profile`; a card whose id is not a real 24-hex note id (anonymous visitors get ``""`` /
a random 32-hex id) cannot be fetched and counts as ``masked``.
"""
from __future__ import annotations

import json
import re
import zlib
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import parse_qs, urlencode, urlsplit

from .base import pick_quality, quality_of

SITE = "https://www.xiaohongshu.com"
SITE_HOSTS = ("xiaohongshu.com", "rednote.com")          # rednote.com: the same site for overseas visitors
SHORT_HOSTS = ("xhslink.com", "xhslink.cn", "xhsurl.com", "xhsurl.cn")
NOTE_ID_RE = re.compile(r"[0-9a-f]{24}")
USER_ID_RE = re.compile(r"[0-9a-f]{24}")
# originals: every host serves the same object (same ETag); ci.xiaohongshu.com first
IMAGE_HOSTS = ("https://ci.xiaohongshu.com/", "https://sns-img-bd.xhscdn.com/")
VIDEO_HOSTS = ("https://sns-video-bd.xhscdn.com/", "https://sns-video-hw.xhscdn.com/",
               "https://sns-video-qc.xhscdn.com/")
CODECS = ("h264", "h265", "av1", "h266")
# equal quality: H.264 first (plays everywhere on Windows without the HEVC extension), like the Douyin engine
CODEC_RANK = {"h264": 3, "h265": 2, "av1": 1, "h266": 0}
IMAGE_EXTS = (".jpg", ".png", ".webp", ".gif", ".heic", ".avif")


# ---------------------------------------------------------------- URLs
def host_of(url: str) -> str:
    try:
        h = (urlsplit(url if "://" in url else "https://" + url).hostname or "").lower()
    except ValueError:
        return ""
    return h[4:] if h.startswith("www.") else h


def is_host(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def query_params(url: str) -> dict[str, str]:
    """First value of every query parameter (``xsec_token`` keeps its ``=`` padding)."""
    try:
        q = parse_qs(urlsplit(url).query, keep_blank_values=True)
    except ValueError:
        return {}
    return {k: v[0] for k, v in q.items() if v}


def _parts(url: str) -> list[str]:
    try:
        return [p for p in urlsplit(url if "://" in url else "https://" + url).path.split("/") if p]
    except ValueError:
        return []


def note_target(url: str) -> str:
    """The note id of ``/explore/<id>``, ``/discovery/item/<id>`` or ``/user/profile/<uid>/<id>``; '' otherwise."""
    p = _parts(url)
    cand = ""
    if len(p) >= 2 and p[0] == "explore":
        cand = p[1]
    elif len(p) >= 3 and p[0] == "discovery" and p[1] == "item":
        cand = p[2]
    elif len(p) >= 4 and p[0] == "user" and p[1] == "profile":
        cand = p[3]
    return cand if NOTE_ID_RE.fullmatch(cand or "") else ""


def profile_target(url: str) -> str:
    """The user id of ``/user/profile/<uid>`` (no note id after it); '' otherwise."""
    p = _parts(url)
    if len(p) >= 3 and p[0] == "user" and p[1] == "profile" and USER_ID_RE.fullmatch(p[2]) and len(p) == 3:
        return p[2]
    return ""


def note_page_url(note_id: str, token: str = "", source: str = "", h5: bool = False, site: str = SITE) -> str:
    """The note page (H5 ``/discovery/item/``, desktop ``/explore/``) with only the access parameters: the
    share-tracking ones of an app link (``appuid``, ``shareRedId``, ``share_id`` ...) are dropped."""
    q = {k: v for k, v in (("xsec_token", token), ("xsec_source", source)) if v}
    return f"{site or SITE}/{'discovery/item' if h5 else 'explore'}/{note_id}" + (f"?{urlencode(q)}" if q else "")


def profile_page_url(user_id: str, token: str = "", source: str = "", site: str = SITE) -> str:
    q = {k: v for k, v in (("xsec_token", token), ("xsec_source", source)) if v}
    return f"{site or SITE}/user/profile/{user_id}" + (f"?{urlencode(q)}" if q else "")


# ---------------------------------------------------------------- the two sites
# Visitors outside mainland China are sent to www.rednote.com (API host webapi.rednote.com) -- measured
# 2026-11-02 from a Japanese network: the built-in browser lands there, so a login made in it carries
# ``.rednote.com`` cookies, which xiaohongshu.com never receives.
REDNOTE_SITE = "https://www.rednote.com"


def site_of_host(host: str) -> str:
    """``https://www.<domain>`` for a xiaohongshu.com / rednote.com host (or cookie domain), '' otherwise."""
    h = (host or "").lower().lstrip(".")
    if is_host(h, ("rednote.com",)):
        return REDNOTE_SITE
    if is_host(h, ("xiaohongshu.com",)):
        return SITE
    return ""


def login_sites(cookies) -> list[str]:
    """The sites holding a ``web_session`` cookie, xiaohongshu.com first ([] without one).  Note: the site gives
    visitors a guest ``web_session`` too, so this says where a login *could* be, not that there is one."""
    found = {site_of_host(getattr(c, "domain", "") or "") for c in cookies
             if getattr(c, "name", "") == "web_session" and getattr(c, "value", "")}
    return [s for s in (SITE, REDNOTE_SITE) if s in found]


# ---------------------------------------------------------------- __INITIAL_STATE__
_STATE_RE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*")


_NEW_CALL = re.compile(r"new\s+(Set|Map|Date)\s*\(")


def _word_edge(text: str, i: int, j: int) -> bool:
    """``text[i:j]`` is a whole word (no identifier character right before / after it)."""
    before, after = text[i - 1:i], text[j:j + 1]
    return not (before.isalnum() or before in ("_", "$")) and not (after.isalnum() or after in ("_", "$"))


def js_to_json(text: str) -> str:
    """The page's JS object literal -> JSON, outside strings: bare ``undefined`` becomes ``null`` and
    ``new Set([…])`` / ``new Map([…])`` / ``new Date(…)`` become their argument (rednote.com pages carry
    ``"originalCommentIds":new Set([])``, seen 2026-11-02)."""
    out: list[str] = []
    i, n = 0, len(text)
    in_str = False
    start = 0
    depth = 0
    calls: list[int] = []                  # paren depth of each open ``new X(`` whose ``)`` is dropped
    while i < n:
        c = text[i]
        if in_str:
            if c == "\\":
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            i += 1
            continue
        if c == "u" and text.startswith("undefined", i) and _word_edge(text, i, i + 9):
            out.append(text[start:i])
            out.append("null")
            i += 9
            start = i
            continue
        if c == "n" and text.startswith("new", i):
            m = _NEW_CALL.match(text, i)
            if m and _word_edge(text, i, i + 3):
                out.append(text[start:i])
                calls.append(depth)
                depth += 1
                i = m.end()
                start = i
                if text[i:i + 1] == ")":           # ``new Set()`` -> []
                    out.append("[]")
                continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if calls and calls[-1] == depth:
                calls.pop()
                out.append(text[start:i])
                i += 1
                start = i
                continue
        i += 1
    out.append(text[start:])
    return "".join(out)


def extract_state(html: str) -> Optional[dict]:
    """``window.__INITIAL_STATE__`` of a page as a dict, or None (no state / unparsable)."""
    m = _STATE_RE.search(html or "")
    if not m:
        return None
    end = html.find("</script>", m.end())
    raw = html[m.end():end if end >= 0 else len(html)].strip().rstrip(";").strip()
    try:
        data = json.loads(js_to_json(raw))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------- page problems
@dataclass
class PageIssue:
    """Why a page gave no note / profile: ``login`` (redirect to /login), ``captcha`` (security check, e.g.
    verifyBiz 461), ``risk`` (安全限制 / IP 风险 / 频次异常), ``unavailable`` (404 「当前笔记暂时无法浏览」 or the
    security 404 of an expired / app-only link), ``not_found`` (HTTP 404), ``rate`` (HTTP 461 / 471 / 429 / 403),
    ``server`` (HTTP 5xx), ``empty`` (a page without data)."""
    kind: str
    code: str = ""
    msg: str = ""


RISK_CODES = {"300011", "300012", "300013", "300015", "300016", "300017"}
_RISK_WORDS = re.compile(r"安全|风险|频次|频繁|异常|验证|限制|稍后")
RATE_STATUSES = {403, 429, 461, 471}


def classify_final_url(url: str) -> Optional[PageIssue]:
    """The problem a redirect target names, or None for an ordinary page."""
    try:
        sp = urlsplit(url or "")
    except ValueError:
        return None
    path = sp.path or ""
    q = {k: v[0] for k, v in parse_qs(sp.query, keep_blank_values=True).items() if v}
    if path.startswith("/website-login/captcha"):
        return PageIssue("captcha", q.get("verifyBiz", "") or q.get("verifyType", ""), "需要安全验证")
    if path.startswith("/website-login/error"):
        return PageIssue("risk", q.get("error_code", ""), q.get("error_msg", ""))
    if path.startswith("/login") or path.startswith("/website-login"):
        return PageIssue("login")
    if path.startswith("/404"):
        code, msg = q.get("error_code", ""), q.get("error_msg", "")
        if code in RISK_CODES or (msg and _RISK_WORDS.search(msg) and "无法浏览" not in msg):
            return PageIssue("risk", code, msg)
        if q.get("source") == "xhs_sec_server" or path.startswith("/404/sec_"):
            return PageIssue("unavailable", code or "sec", msg)
        return PageIssue("unavailable", code, msg)
    return None


def issue_from_status(status: int) -> Optional[PageIssue]:
    if status in RATE_STATUSES:
        return PageIssue("rate", str(status))
    if status == 404:
        return PageIssue("not_found", "404")
    if status >= 500:
        return PageIssue("server", str(status))
    return None


def server_issue(state: dict) -> Optional[PageIssue]:
    """``note.serverRequestInfo`` of a desktop page that holds no note ({state, errorCode, errMsg})."""
    info = ((state or {}).get("note") or {}).get("serverRequestInfo") or {}
    code = str(info.get("errorCode") or "")
    msg = str(info.get("errMsg") or "")
    if info.get("state") in (None, "", "success") and code in ("", "0"):
        return None
    if code in RISK_CODES or (msg and _RISK_WORDS.search(msg)):
        return PageIssue("risk", code, msg)
    return PageIssue("unavailable", code, msg)


# ---------------------------------------------------------------- notes
def raw_note(state: Optional[dict], note_id: str = "") -> Optional[dict]:
    """The note dict of a page state (H5 or desktop shape), or None when the page carries none."""
    if not isinstance(state, dict):
        return None
    nd = state.get("noteData")
    if isinstance(nd, dict):                                   # H5
        n = ((nd.get("data") or {}).get("noteData")) if isinstance(nd.get("data"), dict) else None
        if isinstance(n, dict) and (n.get("noteId") or n.get("imageList") or n.get("video")):
            return n
    note = state.get("note")
    if isinstance(note, dict):                                 # desktop
        m = note.get("noteDetailMap")
        if isinstance(m, dict) and m:
            keys = [k for k in (note_id, note.get("currentNoteId"), note.get("firstNoteId")) if k] + list(m)
            for k in keys:
                entry = m.get(k)
                n = entry.get("note") if isinstance(entry, dict) else None
                if isinstance(n, dict) and (n.get("noteId") or n.get("imageList") or n.get("video")):
                    return n
    return None


def _int(v) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def https(url: str) -> str:
    """xhscdn hosts serve the same objects over https (checked 2026-11): use it."""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http://"):
        return "https://" + url[7:]
    return url


def _url_list(*urls) -> list[str]:
    """https first, the page's own http address as a last resort; duplicates removed."""
    out: list[str] = []
    plain: list[str] = []
    for u in urls:
        if not isinstance(u, str) or not u.strip():
            continue
        u = u.strip()
        hu = https(u)
        if hu not in out:
            out.append(hu)
        if hu != u and u not in plain:
            plain.append(u)
    return out + [u for u in plain if u not in out]


@dataclass
class Stream:
    urls: list[str]
    width: int = 0
    height: int = 0
    size: Optional[int] = None
    codec: str = "h264"
    bitrate: int = 0

    @property
    def q(self) -> int:
        return quality_of(self.width, self.height)


@dataclass
class Image:
    token: str
    urls: list[str]                       # the original (token on every image host) or the page's own address
    width: int = 0
    height: int = 0
    live: list[Stream] = field(default_factory=list)       # the motion part of a live photo


@dataclass
class Video:
    streams: list[Stream] = field(default_factory=list)
    origin_key: str = ""
    origin_width: int = 0
    origin_height: int = 0
    duration: float = 0.0


@dataclass
class Note:
    note_id: str
    type: str = "normal"                  # normal (图文) | video
    title: str = ""
    desc: str = ""
    user_id: str = ""
    nickname: str = ""
    user_token: str = ""                  # xsec_token of the author's profile (desktop page only)
    time_ms: int = 0
    xsec_token: str = ""
    xsec_source: str = ""
    tags: list[str] = field(default_factory=list)
    images: list[Image] = field(default_factory=list)
    video: Optional[Video] = None


def streams_of(stream: Any) -> list[Stream]:
    """``{h264: [...], h265: [...], av1: [...], h266: [...]}`` -> streams with at least one address."""
    out: list[Stream] = []
    if not isinstance(stream, dict):
        return out
    for codec in CODECS:
        for e in stream.get(codec) or []:
            if not isinstance(e, dict):
                continue
            urls = _url_list(e.get("masterUrl"), *(e.get("backupUrls") or []))
            if not urls:
                continue
            size = _int(e.get("size")) or None
            out.append(Stream(urls=urls, width=_int(e.get("width")), height=_int(e.get("height")), size=size,
                              codec=codec, bitrate=_int(e.get("avgBitrate") or e.get("videoBitrate"))))
    return out


_TOKEN_OK = re.compile(r"[A-Za-z0-9_\-]+(?:/[A-Za-z0-9_\-]+)*")


def token_from_url(url: str) -> str:
    """CDN token of a page image address: ``http://sns-webpic-qc.xhscdn.com/202611021528/<32 hex>/<token>!h5_1080jpg``
    or ``http://sns-na-i6.xhscdn.com/<token>?imageView2/...`` -> ``<token>`` ('' when it does not look like one)."""
    try:
        path = urlsplit(https(url or "")).path.lstrip("/")
    except ValueError:
        return ""
    path = path.split("!", 1)[0]
    parts = [p for p in path.split("/") if p]
    if len(parts) >= 3 and re.fullmatch(r"\d{8,14}", parts[0]) and re.fullmatch(r"[0-9a-f]{32}", parts[1]):
        parts = parts[2:]
    tok = "/".join(parts)
    return tok if len(tok) >= 16 and _TOKEN_OK.fullmatch(tok) else ""


def image_token(img: dict) -> str:
    fid = img.get("fileId")
    if isinstance(fid, str) and fid.strip() and _TOKEN_OK.fullmatch(fid.strip()):
        return fid.strip()
    cands = [img.get("urlDefault"), img.get("url"), img.get("urlPre")]
    cands += [i.get("url") for i in img.get("infoList") or [] if isinstance(i, dict)]
    for u in cands:
        if isinstance(u, str) and u:
            tok = token_from_url(u)
            if tok:
                return tok
    return ""


def image_urls(token: str) -> list[str]:
    return [h + token for h in IMAGE_HOSTS]


def _page_image_url(img: dict) -> str:
    """Best address the page itself shows (used only when no token can be recovered)."""
    infos = {str(i.get("imageScene") or ""): i.get("url") for i in img.get("infoList") or [] if isinstance(i, dict)}
    for key in ("WB_DFT", "H5_DTL", "CRD_WM_WEBP"):
        if infos.get(key):
            return infos[key]
    return img.get("urlDefault") or img.get("url") or img.get("urlPre") or ""


def _origin_size(video: dict) -> tuple[int, int]:
    """Width / height of the uploaded original: ``mediaV2`` (a JSON string) ``video.width / height``."""
    mv = video.get("mediaV2")
    try:
        d = json.loads(mv) if isinstance(mv, str) else (mv if isinstance(mv, dict) else {})
    except ValueError:
        d = {}
    v = (d or {}).get("video") or {}
    return _int(v.get("width")), _int(v.get("height"))


def note_from_raw(raw: dict) -> Note:
    """Normalise a note dict of either page shape."""
    user = raw.get("user") or {}
    n = Note(note_id=str(raw.get("noteId") or raw.get("id") or ""), type=str(raw.get("type") or "normal"),
             title=str(raw.get("title") or "").strip(), desc=str(raw.get("desc") or ""),
             user_id=str(user.get("userId") or user.get("id") or ""),
             nickname=str(user.get("nickname") or user.get("nickName") or user.get("name") or "").strip(),
             user_token=str(user.get("xsecToken") or ""), time_ms=_int(raw.get("time")),
             xsec_token=str(raw.get("xsecToken") or ""))
    n.tags = [str(t.get("name")) for t in raw.get("tagList") or [] if isinstance(t, dict) and t.get("name")]
    for img in raw.get("imageList") or []:
        if not isinstance(img, dict):
            continue
        tok = image_token(img)
        urls = image_urls(tok) if tok else _url_list(_page_image_url(img))
        if not urls:
            continue
        live = streams_of(img.get("stream")) if img.get("livePhoto") else []
        n.images.append(Image(token=tok, urls=urls, width=_int(img.get("width")), height=_int(img.get("height")),
                              live=live))
    video = raw.get("video")
    if isinstance(video, dict) and (video.get("media") or video.get("consumer")):
        media = video.get("media") or {}
        ow, oh = _origin_size(video)
        key = str((video.get("consumer") or {}).get("originVideoKey") or "").strip()
        n.video = Video(streams=streams_of(media.get("stream")),
                        origin_key=key if key and _TOKEN_OK.fullmatch(key) else "",
                        origin_width=ow, origin_height=oh,
                        duration=float(_int((video.get("capa") or {}).get("duration"))))
    return n


def video_choice(video: Optional[Video], max_height: int = 0) -> dict:
    """-> ``{"urls", "q", "best_q", "size", "origin", "fallback"}`` for a video note.

    Candidates are the platform's streams and the uploaded original (``originVideoKey`` on every video host;
    its quality comes from ``mediaV2``).  ``base.pick_quality``: the best one not above ``max_height`` (else the
    smallest), equal quality -> the original, then H.264, then the higher bitrate.  An original of unknown size
    only competes when there is no cap (原画 = the original).  When the original is chosen, ``fallback`` holds
    the best stream under the cap (used when the original cannot be fetched)."""
    empty = {"urls": [], "q": 0, "best_q": 0, "size": None, "origin": False, "fallback": None}
    if video is None:
        return empty
    cands = [{"urls": s.urls, "q": s.q, "size": s.size, "origin": False,
              "rank": (0, CODEC_RANK.get(s.codec, 0), s.bitrate, s.size or 0)} for s in video.streams if s.urls]
    oq = quality_of(video.origin_width, video.origin_height)
    origin = None
    if video.origin_key:
        origin = {"urls": [h + video.origin_key for h in VIDEO_HOSTS], "q": oq, "size": None, "origin": True,
                  "rank": (1, 9, 0, 0)}
        if oq:
            cands.append(origin)
    chosen, best = pick_quality(cands, max_height, rank=lambda c: c["rank"])
    if origin is not None and not oq and max_height <= 0:
        chosen = origin                        # 原画: the original, whatever its (unknown) size
    if chosen is None:
        return empty
    out = {"urls": list(chosen["urls"]), "q": chosen["q"], "best_q": (best or chosen)["q"], "size": chosen["size"],
           "origin": bool(chosen["origin"]), "fallback": None}
    if chosen["origin"]:
        streams = [c for c in cands if not c["origin"]]
        fb, _ = pick_quality(streams, max_height, rank=lambda c: c["rank"])
        if fb is not None:
            out["fallback"] = {"urls": list(fb["urls"]), "q": fb["q"], "size": fb["size"]}
    return out


def live_choice(streams: list[Stream], max_height: int = 0) -> dict:
    """The motion part of a live photo: best stream under the cap -> ``{"urls", "q", "best_q", "size"}``."""
    cands = [{"urls": s.urls, "q": s.q, "size": s.size, "rank": (CODEC_RANK.get(s.codec, 0), s.bitrate)}
             for s in streams if s.urls]
    chosen, best = pick_quality(cands, max_height, rank=lambda c: c["rank"])
    if chosen is None:
        return {"urls": [], "q": 0, "best_q": 0, "size": None}
    return {"urls": list(chosen["urls"]), "q": chosen["q"], "best_q": best["q"], "size": chosen["size"]}


_TOPIC = re.compile(r"#([^#\[\]\n]{1,60})\[话题\]#?")


def clean_desc(desc: str) -> str:
    """Caption text as the app shows it: ``#佳能[话题]#`` -> ``#佳能``; other text unchanged."""
    s = _TOPIC.sub(lambda m: f"#{m.group(1)} ", str(desc or ""))
    s = re.sub(r"(?<=\S) {2,}", " ", s)                 # "#佳能  #佳能r8" (topic + its old space) -> one space
    return re.sub(r"[ \t]+(?=\n|$)", "", s).strip()


# ---------------------------------------------------------------- images on disk
def sniff_ext(head: bytes) -> Optional[str]:
    """File type of an image from its first bytes (the CDN answers ``application/octet-stream``)."""
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"avif", b"avis"):
            return ".avif"
        if brand in (b"heic", b"heix", b"mif1", b"msf1", b"heim", b"heis", b"hevc"):
            return ".heic"
    return None


# ---------------------------------------------------------------- profiles
@dataclass
class Card:
    note_id: str                          # '' when the page masks it (anonymous visitors)
    token: str = ""
    type: str = ""
    title: str = ""
    time_ms: int = 0
    sticky: bool = False


@dataclass
class Profile:
    user_id: str
    nickname: str = ""
    red_id: str = ""
    posted: Optional[int] = None          # note count the profile shows
    cards: list[Card] = field(default_factory=list)
    has_more: Optional[bool] = None       # the page says more cards follow (signed API)

    @property
    def usable(self) -> list[Card]:
        return [c for c in self.cards if c.note_id]

    @property
    def masked(self) -> int:
        return sum(1 for c in self.cards if not c.note_id)


def _note_id_or_blank(v) -> str:
    v = str(v or "").strip()
    return v if NOTE_ID_RE.fullmatch(v) else ""


def profile_from_state(state: Optional[dict], user_id: str = "") -> Optional[Profile]:
    """The profile of a desktop (``user.userPageData``) or H5 (``profile.userInfo``) page; None without one."""
    if not isinstance(state, dict):
        return None
    u = state.get("user")
    upd = u.get("userPageData") if isinstance(u, dict) else None
    notes = u.get("notes") if isinstance(u, dict) else None
    has_cards = isinstance(notes, list) and bool(notes) and isinstance(notes[0], list) and bool(notes[0])
    # the profile data may be missing from the state (the page then asks user/otherinfo): the cards still count
    if isinstance(u, dict) and ((isinstance(upd, dict) and upd.get("basicInfo")) or has_cards):
        upd = upd if isinstance(upd, dict) else {}
        basic = upd.get("basicInfo") or {}
        posted = upd.get("posted")
        prof = Profile(user_id=user_id, nickname=str(basic.get("nickname") or "").strip(),
                       red_id=str(basic.get("redId") or ""),
                       posted=_int(posted) if posted not in (None, "") else None)
        notes = u.get("notes")
        tab = notes[0] if isinstance(notes, list) and notes and isinstance(notes[0], list) else []
        for c in tab:
            if not isinstance(c, dict):
                continue
            nc = c.get("noteCard") if isinstance(c.get("noteCard"), dict) else {}
            prof.cards.append(Card(
                note_id=_note_id_or_blank(nc.get("noteId")) or _note_id_or_blank(c.get("id")),
                token=str(c.get("xsecToken") or nc.get("xsecToken") or ""), type=str(nc.get("type") or ""),
                title=str(nc.get("displayTitle") or nc.get("title") or "").strip(), time_ms=_int(nc.get("time")),
                sticky=bool((nc.get("interactInfo") or {}).get("sticky"))))
        queries = u.get("noteQueries")
        if isinstance(queries, list) and queries and isinstance(queries[0], dict) and "hasMore" in queries[0]:
            prof.has_more = bool(queries[0].get("hasMore"))
        return prof
    p = state.get("profile")
    if isinstance(p, dict) and isinstance(p.get("userInfo"), dict) and (p["userInfo"].get("nickname")
                                                                         or p.get("noteData")):
        ui = p["userInfo"]
        prof = Profile(user_id=user_id, nickname=str(ui.get("nickname") or "").strip(),
                       red_id=str(ui.get("redId") or ""))
        for c in p.get("noteData") or []:
            if not isinstance(c, dict):
                continue
            prof.cards.append(Card(note_id=_note_id_or_blank(c.get("noteId")) or _note_id_or_blank(c.get("id")),
                                   token=str(c.get("xsecToken") or ""), type=str(c.get("type") or ""),
                                   title=str(c.get("title") or "").strip(), time_ms=_int(c.get("time")),
                                   sticky=bool(c.get("sticky"))))
        return prof
    return None


# ---------------------------------------------------------------- API answers seen by the hidden browser
LOGIN_CODES = {"-100", "-101", "-104"}        # 登录已过期 / 无登录信息 / 没有权限访问


@dataclass
class PostedPage:
    """One ``/api/sns/web/v1/user_posted`` answer: the cards, or ``issue`` when the API refused."""
    cards: list[Card] = field(default_factory=list)
    has_more: Optional[bool] = None
    cursor: str = ""
    issue: Optional[PageIssue] = None


def api_issue(status: int, body: Any) -> Optional[PageIssue]:
    """Why an API answer carries no data (HTTP status first, then the JSON ``code`` / ``msg``), or None."""
    if status != 200:
        if status == 461:
            return PageIssue("captcha", "461", "需要安全验证")
        return issue_from_status(int(status or 0)) or PageIssue("server", str(status))
    if not isinstance(body, dict):
        return PageIssue("empty", msg="接口返回的不是 JSON")
    code = str(body.get("code") if body.get("code") is not None else "0")
    msg = str(body.get("msg") or "")
    if body.get("success") is True or code == "0":
        return None
    if code in LOGIN_CODES or "登录" in msg:
        return PageIssue("login", code, msg)
    if code in RISK_CODES or code in ("461", "471") or _RISK_WORDS.search(msg):
        return PageIssue("risk", code, msg)
    return PageIssue("server", code, msg)


def posted_page(status: int, body: Any) -> PostedPage:
    """``user_posted`` -> cards (``note_id`` / ``xsec_token`` / ``type`` / ``display_title`` /
    ``interact_info.sticky``; the API carries no date, the note page does).  Visitors get blank ids."""
    issue = api_issue(status, body)
    if issue is not None:
        return PostedPage(issue=issue)
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    page = PostedPage(has_more=bool(data.get("has_more")), cursor=str(data.get("cursor") or ""))
    for n in data.get("notes") or []:
        if not isinstance(n, dict):
            continue
        page.cards.append(Card(note_id=_note_id_or_blank(n.get("note_id") or n.get("noteId")),
                               token=str(n.get("xsec_token") or n.get("xsecToken") or ""),
                               type=str(n.get("type") or ""),
                               title=str(n.get("display_title") or n.get("displayTitle") or "").strip(),
                               sticky=bool((n.get("interact_info") or n.get("interactInfo") or {}).get("sticky"))))
    return page


def state_logged_in(state: Optional[dict]) -> Optional[bool]:
    """``user.loggedIn`` of a page state (the server's view of the visitor), None when the page has none."""
    u = (state or {}).get("user") if isinstance(state, dict) else None
    v = u.get("loggedIn") if isinstance(u, dict) else None
    return v if isinstance(v, bool) else None


def profile_from_otherinfo(status: int, body: Any, user_id: str = "") -> Optional[Profile]:
    """``/api/sns/web/v1/user/otherinfo`` (the page asks for it itself) -> nickname / red id / note count."""
    if api_issue(status, body) is not None:
        return None
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    basic = data.get("basic_info") if isinstance(data.get("basic_info"), dict) else {}
    if not basic.get("nickname"):
        return None
    posted = data.get("posted")
    return Profile(user_id=user_id, nickname=str(basic.get("nickname") or "").strip(),
                   red_id=str(basic.get("red_id") or ""),
                   posted=_int(posted) if isinstance(posted, (int, float, str)) and str(posted).strip() else None)


def me_answer(status: int, body: Any) -> Optional[dict]:
    """``/api/sns/web/v2/user/me`` -> ``{"guest": bool, "nickname": str}`` (None when it says nothing usable).
    A visitor gets ``guest: true``; a code -101 answer (no session yet) is a visitor too."""
    if status != 200 or not isinstance(body, dict):
        return None
    if str(body.get("code")) in LOGIN_CODES:
        return {"guest": True, "nickname": ""}
    data = body.get("data")
    if not isinstance(data, dict) or not (body.get("success") is True or str(body.get("code")) == "0"):
        return None
    return {"guest": bool(data.get("guest")), "nickname": str(data.get("nickname") or "").strip()}


# ---------------------------------------------------------------- anonymous device id
_A1_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789"


def make_a1(now_ms: int, rand: str) -> str:
    """The page's device id cookie ``a1``: hex millisecond time + 30 random [a-z0-9] + platform code ``50000``,
    followed by the CRC32 (decimal) of that prefix, cut to 52 characters.  ``webId`` is its MD5."""
    prefix = format(int(now_ms), "x") + "".join(ch if ch in _A1_CHARS else "0" for ch in rand[:30]).ljust(30, "0") \
        + "50000"
    return (prefix + str(zlib.crc32(prefix.encode("ascii"))))[:52]
