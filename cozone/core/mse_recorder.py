"""MSE recording assembly (P6): turn appended SourceBuffer bytes into playable runs.

Pure bytes logic — the page hook and the base64 transport feed decoded append payloads here;
FFmpeg remux happens elsewhere.  Each SourceBuffer is a track; an init segment (fMP4 ftyp/moov
or WebM EBML) starts a run, a *different* init closes the current run and starts another
(resolution switch), a repeated init is stripped.  Media appended before any init is dropped
(unplayable).  finish() picks each track's largest run; runs are self-contained (init + media).
Original implementation; the init-recognition and run rules are protocol facts observed in an
AGPL-3.0 reference, no code ported.
"""
from __future__ import annotations

from dataclasses import dataclass, field

MAX_RECORD_BYTES = 2 * 1024 * 1024 * 1024
MAX_INIT_BYTES = 4 * 1024 * 1024
_EBML_MAGIC = b"\x1a\x45\xdf\xa3"
_SEGMENT_ID = 0x18538067
_CLUSTER_ID = 0x1F43B675
_INIT_BOXES = frozenset({b"ftyp", b"moov", b"free", b"skip", b"pdin", b"uuid", b"udta", b"meta", b"wide"})


def is_init(data: bytes) -> bool:
    return data[4:8] in (b"ftyp", b"moov") or data[:4] == _EBML_MAGIC


def _box(data: bytes, offset: int) -> tuple[int, bytes, int] | None:
    """(total_size, type, header_len) of the MP4 box at offset; None when truncated."""
    if offset + 8 > len(data):
        return None
    size = int.from_bytes(data[offset:offset + 4], "big")
    kind = data[offset + 4:offset + 8]
    header = 8
    if size == 1:
        if offset + 16 > len(data):
            return None
        size = int.from_bytes(data[offset + 8:offset + 16], "big")
        header = 16
    elif size == 0:
        size = len(data) - offset
    if size < header or offset + size > len(data):
        return None
    return size, kind, header


def fmp4_init_length(data: bytes) -> int | None:
    """Length of the leading ftyp/moov init portion; None until a moov has been seen."""
    offset, seen_moov = 0, False
    while True:
        box = _box(data, offset)
        if box is None:
            break
        size, kind, _header = box
        if kind not in _INIT_BOXES:
            break
        if kind == b"moov":
            seen_moov = True
        offset += size
    return offset if seen_moov else None


def _vint(data: bytes, offset: int, *, keep_marker: bool) -> tuple[int, int, bool] | None:
    """(value, next_offset, unknown) for an EBML variable-size integer at offset."""
    if offset >= len(data):
        return None
    first = data[offset]
    if first == 0:
        return None
    length = 1
    mask = 0x80
    while length <= 8 and not (first & mask):
        mask >>= 1
        length += 1
    if length > 8 or offset + length > len(data):
        return None
    value = first if keep_marker else first & (mask - 1)
    for byte in data[offset + 1:offset + length]:
        value = (value << 8) | byte
    unknown = not keep_marker and value == (1 << (7 * length)) - 1
    return value, offset + length, unknown


def webm_init_length(data: bytes) -> int | None:
    """Offset of the first Cluster (the init ends there); whole data when there is no Cluster."""
    if data[:4] != _EBML_MAGIC:
        return None
    head = _vint(data, 4, keep_marker=False)
    if head is None:
        return None
    size, offset, unknown = head
    if unknown:
        return None
    offset += size  # skip the EBML header content; the Segment element follows it
    segment = _vint(data, offset, keep_marker=True)
    if segment is None or segment[0] != _SEGMENT_ID:
        return None
    offset = segment[1]
    seg_size = _vint(data, offset, keep_marker=False)
    if seg_size is None:
        return None
    _size, offset, _seg_unknown = seg_size
    while offset < len(data):
        element = _vint(data, offset, keep_marker=True)
        if element is None:
            break
        element_id, after_id, _ = element
        if element_id == _CLUSTER_ID:
            return offset
        size = _vint(data, after_id, keep_marker=False)
        if size is None:
            break
        value, next_offset, unknown = size
        if unknown:
            break
        offset = next_offset + value
    return len(data)


def init_length(data: bytes) -> int | None:
    if data[:4] == _EBML_MAGIC:
        return webm_init_length(data)
    return fmp4_init_length(data)


def extension_for(mime: str) -> str:
    mime = (mime or "").split(";", 1)[0].strip().lower()
    if mime == "video/webm" or mime == "audio/webm":
        return "webm"
    if mime == "video/mp2t":
        return "ts"
    if mime.startswith("audio/"):
        return "m4a"
    return "mp4"


@dataclass
class _Run:
    mime: str = ""
    data: bytearray = field(default_factory=bytearray)
    closed: bool = False

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass
class _Track:
    mime: str
    runs: list[_Run] = field(default_factory=list)
    last_init: bytes = b""
    has_init: bool = False

    @property
    def current(self) -> _Run | None:
        return self.runs[-1] if self.runs and not self.runs[-1].closed else None

    def new_run(self) -> _Run:
        if self.runs and not self.runs[-1].closed:
            self.runs[-1].closed = True
        run = _Run(mime=self.mime)
        self.runs.append(run)
        return run


@dataclass(frozen=True)
class TrackResult:
    sb: str
    mime: str
    extension: str
    data: bytes
    switched: bool


class MSERecorder:
    """Serial append assembly; the caller decodes transport chunks before appending."""

    def __init__(self, max_bytes: int = MAX_RECORD_BYTES):
        self.tracks: dict[str, _Track] = {}
        self.total = 0
        self.capped = False
        self.max_bytes = max_bytes

    def set_mime(self, sb: str, mime: str) -> None:
        track = self.tracks.get(sb)
        if track is None:
            self.tracks[sb] = _Track(mime)
        elif track.mime != mime:
            self.change_type(sb, mime)

    def change_type(self, sb: str, mime: str) -> None:
        track = self.tracks.get(sb)
        if track is None:
            self.tracks[sb] = _Track(mime)
            return
        track.mime = mime
        track.last_init = b""
        track.has_init = False
        if track.runs and not track.runs[-1].closed:
            track.runs[-1].closed = True

    def append(self, sb: str, mime: str, data: bytes) -> bool:
        """Record one append payload; False when dropped (capped / no init / duplicate init)."""
        if self.capped or not data:
            return False
        track = self.tracks.get(sb)
        if track is None:
            track = self.tracks[sb] = _Track(mime)
        if is_init(data):
            length = init_length(data)
            init = data[:length] if length else data
            trailing = data[length:] if (length is not None and 0 < length < len(data)) else b""
            if len(init) > MAX_INIT_BYTES:
                return False
            if track.last_init and init == track.last_init:
                if not trailing or not track.has_init:
                    return False  # repeated init with no media payload: strip
                run = track.current or track.new_run()
                run.data.extend(trailing)
                self.total += len(trailing)
            else:
                run = track.new_run()
                run.data.extend(init)
                if trailing:
                    run.data.extend(trailing)
                track.last_init = init
                track.has_init = True
                self.total += len(init) + len(trailing)
        else:
            if not track.has_init:
                return False  # media without init is unplayable
            run = track.current or track.new_run()
            run.data.extend(data)
            self.total += len(data)
        if self.total > self.max_bytes:
            self.capped = True
        return True

    def finish(self) -> list[TrackResult]:
        """Each track's largest run (self-contained init + media); empty tracks dropped."""
        results = []
        for sb, track in self.tracks.items():
            for run in track.runs:
                run.closed = True
            usable = [run for run in track.runs if run.size >= 4096]
            if not usable:
                continue
            best = max(usable, key=lambda run: run.size)
            run_mime = best.mime or track.mime
            results.append(TrackResult(sb, run_mime, extension_for(run_mime), bytes(best.data),
                                       len(track.runs) > 1))
        return results