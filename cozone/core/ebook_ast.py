"""Shared data contracts, constants, and document AST nodes for the ebook subsystem."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from html.parser import HTMLParser
import re

STANDARD_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("all", "全部精选"),
    ("xuanhuan", "玄幻奇幻"),
    ("xianxia", "武侠仙侠"),
    ("dushi", "都市言情"),
    ("lishi", "历史军事"),
    ("kehuan", "科幻悬疑"),
    ("qingxs", "游戏轻小"),
    ("classic", "古典国学"),
    ("literature", "出版名著"),
    ("academic", "学术技术"),
)

CATEGORY_LABELS: dict[str, str] = dict(STANDARD_CATEGORIES)

EXPORT_FORMATS: tuple[str, ...] = ("txt", "pdf", "epub", "mobi", "azw3", "md", "html", "fb2")

ANNOTATION_COLORS: dict[str, str] = {
    "sand": "#e7d8b9",
    "sage": "#a7b8b0",
    "lavender": "#c4b5fd",
    "clay": "#d9a7a7",
}

BLOCK_KINDS: tuple[str, ...] = ("p", "h1", "h2", "h3", "quote", "code", "image", "hr")
_VALID_BLOCK_KINDS: frozenset[str] = frozenset(BLOCK_KINDS)

_CONCRETE_CATEGORY_KEYS: frozenset[str] = frozenset(
    key for key, _ in STANDARD_CATEGORIES if key != "all"
)

# Ordered from specific genres to general literature so tags like "轻小说", "科幻小说",
# or "古典文学" match their specific category before the general "小说"/"文学" rule.
_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...], re.Pattern[str]], ...] = (
    (
        "xuanhuan",
        ("玄幻", "奇幻", "魔幻", "异界", "东方玄幻", "西方奇幻", "异世"),
        re.compile(r"\b(?:xuanhuan|fantasy|magical)\b", re.IGNORECASE),
    ),
    (
        "xianxia",
        ("武侠", "仙侠", "修真", "修仙", "洪荒", "古典仙侠", "现代修真"),
        re.compile(r"\b(?:xianxia|wuxia|cultivation)\b", re.IGNORECASE),
    ),
    (
        "dushi",
        ("都市", "言情", "现言", "古言", "青春", "耽美", "纯爱", "百合", "豪门", "职场", "婚恋"),
        re.compile(r"\b(?:dushi|romance|urban)\b", re.IGNORECASE),
    ),
    (
        "lishi",
        ("历史", "军事", "架空", "传记", "三国", "两宋", "明朝", "唐朝", "秦汉", "抗战", "谍战"),
        re.compile(r"\b(?:lishi|history|historical|military|biography|biographies)\b", re.IGNORECASE),
    ),
    (
        "kehuan",
        ("科幻", "悬疑", "推理", "灵异", "末世", "惊悚", "侦探", "星际", "克苏鲁", "未来", "无限"),
        re.compile(
            r"\b(?:kehuan|sci-fi|scifi|science\s+fiction|mystery|detective|thriller|horror|suspense)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "qingxs",
        ("游戏", "竞技", "网游", "轻小说", "轻小", "二次元", "同人", "动漫", "衍生", "电竞"),
        re.compile(
            r"\b(?:qingxs|light\s*novel|game|gaming|esports|acg|anime|fanfic|fanfiction)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "classic",
        ("古典", "国学", "古籍", "诗词", "文言", "史书", "经史", "诸子", "四书", "古文"),
        re.compile(r"\b(?:classic|classics|classical|poetry|sinology|ancient)\b", re.IGNORECASE),
    ),
    (
        "academic",
        (
            "学术",
            "计算机",
            "编程",
            "科学",
            "教材",
            "论文",
            "经济",
            "技术",
            "数学",
            "物理",
            "化学",
            "医学",
            "工程",
            "人工智能",
            "算法",
            "法律",
            "金融",
        ),
        re.compile(
            r"\b(?:academic|computer|programming|software|science|scientific|textbook|paper|papers|"
            r"economics|technology|engineering|mathematics|physics|medicine|arxiv)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "literature",
        ("出版", "名著", "文学", "散文", "小说", "随笔", "杂文", "纪实", "当代", "人文", "社科"),
        re.compile(r"\b(?:literature|literary|fiction|novel|novels|essay|essays|prose)\b", re.IGNORECASE),
    ),
)

_WS_RE = re.compile(r"\s+")
_IGNORED_HTML_BLOCKS_RE = re.compile(
    r"<(script|style|head|noscript|template|svg)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_BLOCK_HTML_TAGS: frozenset[str] = frozenset({
    "p",
    "div",
    "br",
    "hr",
    "li",
    "tr",
    "blockquote",
    "pre",
    "section",
    "article",
    "header",
    "footer",
    "aside",
    "nav",
    "dd",
    "dt",
    "figcaption",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
})
_SKIP_HTML_TAGS: frozenset[str] = frozenset({
    "script",
    "style",
    "head",
    "noscript",
    "template",
    "svg",
})


def normalize_category_key(raw_kind: str) -> str:
    """Map raw Chinese or English genre tags onto a canonical category key."""
    if not raw_kind:
        return "literature"
    cleaned = str(raw_kind).strip()
    if not cleaned:
        return "literature"
    lowered = cleaned.lower()
    if lowered in _CONCRETE_CATEGORY_KEYS:
        return lowered
    for cat_key, cjk_tokens, ascii_re in _CATEGORY_RULES:
        if any(tok in cleaned for tok in cjk_tokens):
            return cat_key
        if ascii_re.search(cleaned):
            return cat_key
    return "literature"


def _count_non_ws(text: str) -> int:
    if not text:
        return 0
    return len(_WS_RE.sub("", text))


def _split_clean_paragraphs(text: str) -> list[str]:
    if not text:
        return []
    paragraphs: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.replace("\xa0", " ").strip()
        if line:
            paragraphs.append(line)
    return paragraphs


class _HtmlParagraphParser(HTMLParser):
    """Lightweight stdlib HTML-to-paragraph extractor with zero external deps."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _SKIP_HTML_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and lower in _BLOCK_HTML_TAGS:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if self._skip_depth == 0 and lower in _BLOCK_HTML_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _SKIP_HTML_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth == 0 and lower in _BLOCK_HTML_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def paragraphs(self) -> list[str]:
        return _split_clean_paragraphs("".join(self._parts))


def _html_to_paragraphs(raw_html: str) -> list[str]:
    if not raw_html:
        return []
    cleaned = _IGNORED_HTML_BLOCKS_RE.sub("", raw_html)
    parser = _HtmlParagraphParser()
    parser.feed(cleaned)
    parser.close()
    return parser.paragraphs()


@dataclass
class MediaResource:
    media_id: str
    href: str
    mime_type: str
    data: bytes = b""


@dataclass
class InlineSpan:
    text: str
    bold: bool = False
    italic: bool = False
    code: bool = False
    link_href: str = ""


@dataclass
class BlockNode:
    kind: str = "p"
    text: str = ""
    level: int = 0
    image_href: str = ""
    spans: tuple[InlineSpan, ...] = ()

    def __post_init__(self) -> None:
        raw_kind = (self.kind or "p").strip().lower()
        if raw_kind in ("h4", "h5", "h6"):
            raw_kind = "h3"
        elif raw_kind == "blockquote":
            raw_kind = "quote"
        elif raw_kind == "pre":
            raw_kind = "code"
        elif raw_kind == "img":
            raw_kind = "image"
        self.kind = raw_kind if raw_kind in _VALID_BLOCK_KINDS else "p"
        if not isinstance(self.spans, tuple):
            self.spans = tuple(self.spans)


@dataclass
class ChapterNode:
    index: int
    title: str
    content_text: str = ""
    content_html: str = ""
    level: int = 1
    source_url: str = ""
    href: str = ""
    word_count: int = 0
    blocks: list[BlockNode] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not isinstance(self.blocks, list):
            self.blocks = list(self.blocks)
        if self.word_count <= 0:
            self.word_count = self._compute_word_count()

    def _compute_word_count(self) -> int:
        if self.content_text and self.content_text.strip():
            return _count_non_ws(self.content_text)
        if self.content_html and self.content_html.strip():
            return sum(_count_non_ws(p) for p in _html_to_paragraphs(self.content_html))
        if self.blocks:
            return sum(
                _count_non_ws(b.text or "".join(sp.text for sp in b.spans))
                for b in self.blocks
            )
        return 0

    def plain_paragraphs(self) -> list[str]:
        """Return clean plain-text paragraphs, stripping HTML tags if content_text is empty."""
        if self.content_text and self.content_text.strip():
            return _split_clean_paragraphs(self.content_text)
        if self.content_html and self.content_html.strip():
            return _html_to_paragraphs(self.content_html)
        if self.blocks:
            result: list[str] = []
            for blk in self.blocks:
                raw = blk.text or "".join(sp.text for sp in blk.spans)
                result.extend(_split_clean_paragraphs(raw))
            return result
        return []


@dataclass
class BookMetadata:
    title: str
    authors: tuple[str, ...] = ()
    book_id: str = ""
    subtitle: str = ""
    isbn: str = ""
    language: str = "zh"
    publisher: str = ""
    pub_year: str = ""
    category: str = ""
    description: str = ""
    source_id: str = ""
    source_name: str = ""
    source_url: str = ""
    cover_url: str = ""
    cover_bytes: bytes = b""
    cover_mime: str = "image/jpeg"
    format_hint: str = "epub"

    def __post_init__(self) -> None:
        if isinstance(self.authors, str):
            item = self.authors.strip()
            self.authors = (item,) if item else ()
        else:
            self.authors = tuple(
                str(author).strip()
                for author in self.authors
                if author and str(author).strip()
            )

    @property
    def primary_author(self) -> str:
        return self.authors[0] if self.authors else ""

    @property
    def authors_display(self) -> str:
        return "、".join(self.authors) or "佚名"

    def stable_book_id(self) -> str:
        """Return book_id if set, otherwise a deterministic SHA-256 hex identifier."""
        existing = (self.book_id or "").strip()
        if existing:
            return existing
        parts = (
            (self.isbn or "").strip().lower(),
            (self.source_id or "").strip().lower(),
            (self.source_url or "").strip(),
            (self.title or "").strip().lower(),
            self.primary_author.strip().lower(),
            (self.format_hint or "").strip().lower(),
        )
        payload = "\x1f".join(parts).encode("utf-8", errors="surrogatepass")
        return hashlib.sha256(payload).hexdigest()[:24]


@dataclass
class BookDocument:
    metadata: BookMetadata
    chapters: list[ChapterNode] = field(default_factory=list)
    resources: dict[str, MediaResource] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.chapters, list):
            self.chapters = list(self.chapters)
        if not isinstance(self.resources, dict):
            self.resources = dict(self.resources)

    def total_words(self) -> int:
        total = 0
        for chapter in self.chapters:
            count = chapter.word_count if chapter.word_count > 0 else chapter._compute_word_count()
            total += max(0, count)
        return total

    def plain_text(self) -> str:
        sections: list[str] = []
        for chapter in self.chapters:
            heading = (chapter.title or "").strip()
            paragraphs = chapter.plain_paragraphs()
            lines: list[str] = []
            if heading and (not paragraphs or paragraphs[0] != heading):
                lines.append(heading)
            lines.extend(paragraphs)
            if lines:
                sections.append("\n\n".join(lines))
        return "\n\n".join(sections)


@dataclass
class AnnotationItem:
    annotation_id: str
    book_id: str
    chapter_index: int
    chapter_title: str = ""
    page_index: int = 0
    start_offset: int = 0
    end_offset: int = 0
    quote_text: str = ""
    note_text: str = ""
    color_key: str = "sand"
    created_at: float = 0.0
    updated_at: float = 0.0

    def __post_init__(self) -> None:
        key = (self.color_key or "sand").strip().lower()
        self.color_key = key if key in ANNOTATION_COLORS else "sand"

    @property
    def color_hex(self) -> str:
        return ANNOTATION_COLORS.get(self.color_key, ANNOTATION_COLORS["sand"])


@dataclass
class ExportOptions:
    fmt: str = "epub"
    txt_encoding: str = "utf-8"
    line_ending: str = "\n"
    include_toc: bool = True
    include_cover: bool = True
    include_annotations: bool = False
    page_preset: str = "A5"
    font_family: str = "Microsoft YaHei"
    font_size_pt: float = 11.5
    line_spacing: float = 1.75
    indent_paragraphs: bool = True

    def __post_init__(self) -> None:
        self.fmt = (self.fmt or "epub").strip().lower().lstrip(".") or "epub"


__all__ = [
    "ANNOTATION_COLORS",
    "BLOCK_KINDS",
    "BlockNode",
    "BookDocument",
    "BookMetadata",
    "CATEGORY_LABELS",
    "ChapterNode",
    "EXPORT_FORMATS",
    "ExportOptions",
    "InlineSpan",
    "MediaResource",
    "STANDARD_CATEGORIES",
    "AnnotationItem",
    "normalize_category_key",
]
