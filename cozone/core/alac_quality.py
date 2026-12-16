"""Bounded ALAC-in-MP4 header and local sample-layout validation.

This module performs no path, settings, network or decoder access. The caller
supplies the same bounded reader used by audio_quality. A successful result
describes container declarations; publication still needs full native decoding.

Format references: Apple's ALACMagicCookieDescription.txt / ALACAudioTypes.h
and the FFmpeg project's mov.c / movenc.c (ISO BMFF box and sample tables).
"""
from __future__ import annotations

from dataclasses import dataclass
import struct


MAX_MOOV_BYTES = 16 * 1024 * 1024
MAX_FILE_BYTES = 64 * 1024 * 1024 * 1024
MAX_BOXES = 1024
MAX_PACKETS = 262144
MAX_CHUNKS = 262144
MAX_RUNS = 4096
MAX_PACKET_BYTES = 8 * 1024 * 1024
_BRANDS = {b"M4A ", b"isom", b"iso2", b"mp41", b"mp42", b"qt  "}
_TAGS = {b"\xa9nam", b"\xa9ART", b"aART", b"\xa9alb", b"\xa9day", b"\xa9cmt", b"\xa9gen",
         b"\xa9too", b"\xa9wrt", b"\xa9grp", b"\xa9lyr", b"trkn", b"disk", b"gnre", b"cpil",
         b"tmpo", b"covr", b"cprt", b"pgap", b"stik", b"rtng", b"purd", b"desc", b"ldes",
         b"soar", b"soaa", b"soal", b"sonm", b"soco", b"----"}


class AlacFormatError(ValueError):
    """The file is not a supported, complete, self-contained ALAC layout."""


@dataclass(frozen=True)
class AlacHeader:
    sample_rate: int
    bit_depth: int
    channels: int
    total_samples: int
    frame_length: int
    packet_count: int


@dataclass(frozen=True)
class _Box:
    kind: bytes
    body: int
    end: int


def _need(value, message):
    if not value:
        raise AlacFormatError(message)


class _Context:
    def __init__(self, reader):
        self.reader, self.boxes = reader, 0

    def check(self):
        # The caller's reader checks cancellation even for a zero-byte read.
        self.reader.read(0)

    def box(self):
        self.boxes += 1
        _need(self.boxes <= MAX_BOXES, "ALAC box count exceeds the inspection budget")
        self.check()


def _boxes(data, start, end, context):
    offset = start
    while offset < end:
        context.box()
        _need(end - offset >= 8, "Truncated ALAC box header")
        size, kind = struct.unpack_from(">I4s", data, offset)
        header = 8
        if size == 1:
            _need(end - offset >= 16, "Truncated extended ALAC box header")
            size, header = struct.unpack_from(">Q", data, offset + 8)[0], 16
        _need(size >= header and size <= end - offset, "Invalid ALAC box boundary")
        yield _Box(kind, offset + header, offset + size)
        offset += size
    _need(offset == end, "ALAC box boundary does not match its parent")


def _children(data, parent, allowed, context, required=()):
    result = {}
    for box in _boxes(data, parent.body, parent.end, context):
        _need(box.kind in allowed and box.kind not in result, "Unsupported or duplicate ALAC control box")
        result[box.kind] = box
    _need(all(kind in result for kind in required), "Required ALAC box is missing")
    return result


def _body(data, box, length=None):
    raw = data[box.body:box.end]
    _need(length is None or len(raw) == length, "ALAC box has an invalid length")
    return raw


def _full(data, box, lengths, versions=(0,)):
    raw = _body(data, box)
    _need(len(raw) >= 4 and raw[0] in versions and bytes(raw[1:4]) == b"\0\0\0",
          "Unsupported ALAC full-box version or flags")
    _need(len(raw) == lengths[raw[0]], "ALAC full-box has an invalid length")
    return raw


def _clock(data, box, kind):
    lengths = {0: 100, 1: 112} if kind == b"mvhd" else {0: 24, 1: 36}
    raw = _full(data, box, lengths, (0, 1))
    offset = 12 if raw[0] == 0 else 20
    rate = struct.unpack_from(">I", raw, offset)[0]
    duration = int.from_bytes(raw[offset + 4:offset + (8 if raw[0] == 0 else 12)], "big")
    _need(0 < rate <= 1_048_575 and 0 < duration < (1 << 48), "Invalid ALAC clock or duration")
    return rate, duration


def _metadata(data, box, context, *, allow_cover=True):
    if box.kind == b"udta":
        for child in _boxes(data, box.body, box.end, context):
            _need(child.kind in _TAGS | {b"meta"}, "Unsupported ALAC user-data box")
            _need(allow_cover or child.kind != b"covr", "ALAC track metadata must not add a cover stream")
            if child.kind == b"meta":
                _metadata(data, child, context, allow_cover=allow_cover)
    elif box.kind == b"meta":
        raw = _body(data, box)
        _need(len(raw) >= 4 and bytes(raw[:4]) == b"\0" * 4, "Unsupported ALAC metadata version")
        children = _children(data, _Box(b"meta", box.body + 4, box.end),
                             {b"hdlr", b"ilst"}, context, (b"hdlr", b"ilst"))
        # The MOV demuxer's metadata compatibility scan searches for the first
        # aligned hdlr marker. Keep that marker at the real, standard header;
        # otherwise opaque text could be mistaken for decoder control boxes.
        _need(children[b"hdlr"].body == box.body + 12, "Ambiguous ALAC metadata handler placement")
        hdlr = _body(data, children[b"hdlr"])
        _need(len(hdlr) >= 24 and bytes(hdlr[:8]) == b"\0" * 8
              and bytes(hdlr[8:12]) in {b"mdir", b"mdta"}, "Unsupported ALAC metadata handler")
        for tag in _boxes(data, children[b"ilst"].body, children[b"ilst"].end, context):
            _need(tag.kind in _TAGS, "Unsupported ALAC metadata tag")
            _need(allow_cover or tag.kind != b"covr", "ALAC track metadata must not add a cover stream")
            allowed = {b"mean", b"name", b"data"} if tag.kind == b"----" else {b"data"}
            fields = _children(data, tag, allowed, context, (b"data",))
            for child in fields.values():
                _need(child.end - child.body >= (8 if child.kind == b"data" else 4),
                      "Truncated ALAC metadata value")


def _handler(data, box):
    raw = _body(data, box)
    _need(len(raw) >= 24 and bytes(raw[:8]) == b"\0" * 8 and bytes(raw[8:12]) == b"soun",
          "ALAC track is not an unambiguous audio track")


def _dref(data, box, context):
    children = _children(data, box, {b"dref"}, context, (b"dref",))
    entry = children[b"dref"]
    raw = _body(data, entry)
    _need(len(raw) >= 8 and bytes(raw[:8]) == b"\0\0\0\0\0\0\0\1", "Invalid ALAC data references")
    entries = list(_boxes(data, entry.body + 8, entry.end, context))
    _need(len(entries) == 1 and entries[0].kind == b"url " and entries[0].body == entry.body + 16
          and bytes(_body(data, entries[0])) == b"\0\0\0\1", "External ALAC data references are not supported")


def _channel_layout(raw, channels):
    tags = (100, 101, 113, 116, 120, 124, 142, 127)
    _need(len(raw) == 24 and bytes(raw[:12]) == b"\0\0\0\x18chan\0\0\0\0"
          and int.from_bytes(raw[12:16], "big") == (tags[channels - 1] << 16) | channels
          and bytes(raw[16:]) == b"\0" * 8, "Unsupported ALAC channel layout")


def _description(data, box, context):
    raw = _body(data, box)
    _need(len(raw) >= 8 and bytes(raw[:8]) == b"\0\0\0\0\0\0\0\1", "ALAC needs one sample description")
    entries = list(_boxes(data, box.body + 8, box.end, context))
    _need(len(entries) == 1 and entries[0].kind == b"alac" and entries[0].body == box.body + 16,
          "The audio sample entry is not a supported ALAC description")
    entry = entries[0]
    raw = _body(data, entry)
    _need(len(raw) >= 28 and bytes(raw[:8]) == b"\0" * 6 + b"\0\1"
          and bytes(raw[8:16]) == b"\0" * 8 and bytes(raw[20:24]) == b"\0" * 4,
          "Unsupported ALAC audio sample-entry layout")
    declared_channels, declared_depth = struct.unpack_from(">HH", raw, 16)
    children = _children(data, _Box(b"entry", entry.body + 28, entry.end),
                         {b"alac", b"btrt", b"chan"}, context, (b"alac",))
    cookie = _body(data, children[b"alac"])
    _need(len(cookie) in (28, 52) and bytes(cookie[:4]) == b"\0" * 4, "Invalid ALAC magic cookie")
    frame, version, depth, pb, mb, kb, channels, max_run, max_bytes, _bitrate, rate = struct.unpack_from(
        ">IBBBBBBHIII", cookie, 4)
    _need(version == 0 and depth in (16, 20, 24, 32) and 1 <= channels <= 8
          and 1 <= rate <= 1_048_575 and 1 <= frame <= 65536 and (pb, mb, kb) == (40, 10, 14)
          and max_run in (0, 255)
          and max_bytes <= MAX_PACKET_BYTES, "Unsupported ALAC magic-cookie parameters")
    # Some muxers retain the legacy outer sample-size/rate fields. ALAC's
    # mandatory cookie is authoritative; mdhd and full decode are checked too.
    _need(declared_channels == channels and declared_depth in {16, depth}, "Conflicting ALAC sample-entry parameters")
    if len(cookie) == 52:
        _channel_layout(cookie[28:], channels)
    if b"chan" in children:
        _need(len(cookie) == 28, "Duplicate ALAC channel-layout declarations")
        child = children[b"chan"]
        _channel_layout(struct.pack(">I4s", child.end - child.body + 8, b"chan") + _body(data, child), channels)
    if b"btrt" in children:
        _body(data, children[b"btrt"], 12)
    return rate, depth, channels, frame, max_bytes


def _table(data, box, width, maximum):
    raw = _body(data, box)
    _need(len(raw) >= 8 and bytes(raw[:4]) == b"\0" * 4, "Invalid ALAC sample-table header")
    count = int.from_bytes(raw[4:8], "big")
    _need(1 <= count <= maximum and len(raw) == 8 + count * width, "Invalid ALAC sample-table count")
    return raw, count


def _sample_sizes(data, box, context):
    raw = _body(data, box)
    _need(len(raw) >= 12 and bytes(raw[:4]) == b"\0" * 4, "Invalid ALAC sample-size header")
    fixed, count = struct.unpack_from(">II", raw, 4)
    _need(1 <= count <= MAX_PACKETS and fixed <= MAX_PACKET_BYTES
          and len(raw) == (12 if fixed else 12 + count * 4), "Invalid ALAC sample-size count")
    sizes = []
    if not fixed:
        for index in range(count):
            if index % 1024 == 0:
                context.check()
            size = struct.unpack_from(">I", raw, 12 + index * 4)[0]
            _need(1 <= size <= MAX_PACKET_BYTES, "Invalid ALAC packet size")
            sizes.append(size)
    return fixed, count, sizes


def _sample_layout(data, tables, media, frame, max_bytes, mdhd, context):
    fixed, packet_count, sizes = _sample_sizes(data, tables[b"stsz"], context)
    times, count = _table(data, tables[b"stts"], 8, MAX_RUNS)
    total_samples = total_packets = 0
    for index in range(count):
        context.check()
        number, delta = struct.unpack_from(">II", times, 8 + index * 8)
        _need(1 <= number <= MAX_PACKETS and 1 <= delta <= frame, "Invalid ALAC sample timing")
        total_packets += number
        total_samples += number * delta
    _need(total_packets == packet_count and total_samples == mdhd, "ALAC timing and packet tables disagree")
    offset_kind = b"stco" if b"stco" in tables else b"co64"
    offsets, chunks = _table(data, tables[offset_kind], 4 if offset_kind == b"stco" else 8, MAX_CHUNKS)
    mapping, runs = _table(data, tables[b"stsc"], 12, MAX_RUNS)
    entries = [struct.unpack_from(">III", mapping, 8 + index * 12) for index in range(runs)]
    _need(entries[0][0] == 1, "ALAC first chunk must be one")
    for index, (first, number, description) in enumerate(entries):
        _need(1 <= first <= chunks and 1 <= number <= packet_count and description == 1
              and (index == 0 or first > entries[index - 1][0]), "Invalid ALAC sample-to-chunk table")
    packet = previous_end = run = 0
    for chunk in range(chunks):
        context.check()
        while run + 1 < runs and chunk + 1 >= entries[run + 1][0]:
            run += 1
        number = entries[run][1]
        _need(packet + number <= packet_count, "ALAC chunk table exceeds packet count")
        width = 4 if offset_kind == b"stco" else 8
        start = int.from_bytes(offsets[8 + chunk * width:8 + (chunk + 1) * width], "big")
        length = fixed * number
        if fixed:
            _need(not max_bytes or fixed <= max_bytes, "ALAC packet exceeds magic-cookie bound")
        else:
            for sample in range(packet, packet + number):
                if sample % 1024 == 0:
                    context.check()
                _need(not max_bytes or sizes[sample] <= max_bytes, "ALAC packet exceeds magic-cookie bound")
                length += sizes[sample]
        end = start + length
        _need(start >= previous_end and any(left <= start < end <= right for left, right in media),
              "ALAC sample chunks overlap or point outside local media data")
        packet, previous_end = packet + number, end
    _need(packet == packet_count, "ALAC sample-to-chunk table does not cover every packet")
    if b"stss" in tables:
        sync, sync_count = _table(data, tables[b"stss"], 4, MAX_PACKETS)
        _need(sync_count == packet_count and all(struct.unpack_from(">I", sync, 8 + index * 4)[0] == index + 1
              for index in range(sync_count)), "Unsupported ALAC partial synchronization table")
    return total_samples, packet_count


def _track(data, box, movie_rate, movie_duration, media, context):
    track = _children(data, box, {b"tkhd", b"mdia", b"edts", b"udta", b"meta"}, context,
                      (b"tkhd", b"mdia"))
    tkhd = _body(data, track[b"tkhd"])
    _need(len(tkhd) >= 4 and tkhd[0] in (0, 1)
          and int.from_bytes(tkhd[1:4], "big") & ~7 == 0 and tkhd[3] & 1
          and len(tkhd) == (84 if tkhd[0] == 0 else 96), "Unsupported ALAC track header")
    start = 20 if tkhd[0] == 0 else 28
    duration = int.from_bytes(tkhd[start:start + (4 if tkhd[0] == 0 else 8)], "big")
    _need(duration == movie_duration and bytes(tkhd[-8:]) == b"\0" * 8, "Conflicting ALAC track duration or type")
    mdia = _children(data, track[b"mdia"], {b"mdhd", b"hdlr", b"minf", b"elng"}, context,
                     (b"mdhd", b"hdlr", b"minf"))
    rate, declared_samples = _clock(data, mdia[b"mdhd"], b"mdhd")
    _handler(data, mdia[b"hdlr"])
    minf = _children(data, mdia[b"minf"], {b"smhd", b"dinf", b"stbl"}, context,
                     (b"smhd", b"dinf", b"stbl"))
    _full(data, minf[b"smhd"], {0: 8})
    _dref(data, minf[b"dinf"], context)
    tables = _children(data, minf[b"stbl"], {b"stsd", b"stts", b"stsc", b"stsz", b"stco", b"co64", b"stss"},
                       context, (b"stsd", b"stts", b"stsc", b"stsz"))
    _need((b"stco" in tables) != (b"co64" in tables), "ALAC needs one chunk-offset table")
    cookie_rate, depth, channels, frame, max_bytes = _description(data, tables[b"stsd"], context)
    _need(rate == cookie_rate, "ALAC cookie and track sample rates disagree")
    samples, packets = _sample_layout(data, tables, media, frame, max_bytes, declared_samples, context)
    rounded = (samples * movie_rate + rate - 1) // rate
    _need(rounded == movie_duration, "ALAC movie timeline is not the complete audio timeline")
    if b"edts" in track:
        edit = _children(data, track[b"edts"], {b"elst"}, context, (b"elst",))[b"elst"]
        raw = _full(data, edit, {0: 20, 1: 28}, (0, 1))
        _need(int.from_bytes(raw[4:8], "big") == 1, "ALAC edit lists must contain one identity edit")
        width = 4 if raw[0] == 0 else 8
        segment = int.from_bytes(raw[8:8 + width], "big")
        media_time = int.from_bytes(raw[8 + width:8 + width * 2], "big", signed=True)
        _need(segment == rounded and media_time == 0 and bytes(raw[-4:]) == b"\0\1\0\0",
              "ALAC edit list trims, delays or retimes the audio")
    for kind in (b"udta", b"meta"):
        if kind in track:
            controls_end = max(track[name].end for name in (b"tkhd", b"mdia", b"edts") if name in track)
            _need(track[kind].body >= controls_end, "ALAC track metadata precedes decoder control boxes")
            _metadata(data, track[kind], context, allow_cover=False)
    return AlacHeader(rate, depth, channels, samples, frame, packets)


def read_alac_header(reader) -> AlacHeader:
    """Validate a complete, single-track ALAC M4A/MP4 using a bounded reader.

    The file must start with ftyp. Header success does not decode audio packets
    or prove that the original recording was never lossy or upsampled.
    """
    _need(type(reader.size) is int and 16 <= reader.size <= MAX_FILE_BYTES, "Invalid ALAC file size")
    context, offset, moov, media, seen_ftyp = _Context(reader), 0, None, [], False
    reader.seek(0)
    while offset < reader.size:
        context.box()
        _need(reader.size - offset >= 8, "Truncated ALAC top-level header")
        reader.seek(offset)
        size, kind = struct.unpack(">I4s", reader.read(8))
        header = 8
        if size == 1:
            _need(reader.size - offset >= 16, "Truncated ALAC extended top-level header")
            size, header = struct.unpack(">Q", reader.read(8))[0], 16
        elif size == 0:
            _need(kind == b"mdat", "Unsupported open-ended ALAC control box")
            size = reader.size - offset
        _need(size >= header and size <= reader.size - offset, "Invalid ALAC top-level boundary")
        _need(kind in {b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide"}, "Unsupported ALAC top-level box")
        if not seen_ftyp:
            _need(offset == 0 and kind == b"ftyp" and header == 8, "ALAC file must begin with ftyp")
        if kind == b"ftyp":
            _need(not seen_ftyp and 16 <= size <= 1024 and (size - 16) % 4 == 0, "Invalid ALAC file-type box")
            raw = reader.read(size - header)
            brands = {raw[:4]} | {raw[index:index + 4] for index in range(8, len(raw), 4)}
            _need(bool(brands & _BRANDS), "Unsupported ALAC container brand")
            seen_ftyp = True
        elif kind == b"moov":
            _need(moov is None and size - header <= MAX_MOOV_BYTES, "Missing, duplicate or oversized ALAC movie header")
            moov = reader.read(size - header)
        elif kind == b"mdat":
            _need(len(media) < 8 and size > header, "Invalid ALAC media-data box")
            media.append((offset + header, offset + size))
        else:
            _need(size - header <= 65536 and (kind != b"wide" or size == header), "Unsupported ALAC padding box")
            _need(not any(reader.read(size - header)), "Nonzero ALAC padding could hide control boxes")
        offset += size
    _need(moov is not None and media, "ALAC movie or media data is missing")
    data = memoryview(moov)
    root = _Box(b"moov", 0, len(data))
    children = _children(data, root, {b"mvhd", b"trak", b"udta", b"meta"}, context, (b"mvhd", b"trak"))
    movie_rate, movie_duration = _clock(data, children[b"mvhd"], b"mvhd")
    result = _track(data, children[b"trak"], movie_rate, movie_duration, media, context)
    for kind in (b"udta", b"meta"):
        if kind in children:
            _metadata(data, children[kind], context)
    return result


def parse_alac_magic_cookie(cookie: bytes | memoryview) -> dict[str, int] | None:
    """Parse a 24-, 28- or 52-byte ALAC magic cookie without requiring a full file.

    Returns ``{"sample_rate", "bit_depth", "channels", "frame_length",
    "avg_bitrate", "max_packet_bytes"}`` when every mandatory cookie field is
    valid, or ``None`` otherwise.
    """
    raw = bytes(cookie)
    if len(raw) in (28, 52):
        if raw[:4] != b"\0\0\0\0":
            return None
        offset = 4
    elif len(raw) == 24:
        offset = 0
    else:
        return None
    frame, version, depth, pb, mb, kb, channels, max_run, max_bytes, avg_bitrate, rate = struct.unpack_from(
        ">IBBBBBBHIII", raw, offset
    )
    if not (
        version == 0
        and depth in (16, 20, 24, 32)
        and 1 <= channels <= 8
        and 1 <= rate <= 1_048_575
        and 1 <= frame <= 65536
        and (pb, mb, kb) == (40, 10, 14)
        and max_run in (0, 255)
        and max_bytes <= MAX_PACKET_BYTES
    ):
        return None
    return {
        "sample_rate": int(rate),
        "bit_depth": int(depth),
        "channels": int(channels),
        "frame_length": int(frame),
        "avg_bitrate": int(avg_bitrate),
        "max_packet_bytes": int(max_bytes),
    }


def _iter_prefix_boxes(data: bytes, start: int, end: int, budget: list[int]):
    """Yield ``(kind, body_start, box_end, truncated)`` within a bounded prefix."""
    offset = start
    limit = min(end, len(data))
    while offset + 8 <= limit and budget[0] > 0:
        budget[0] -= 1
        size, kind = struct.unpack_from(">I4s", data, offset)
        header = 8
        if size == 1:
            if offset + 16 > limit:
                break
            size = struct.unpack_from(">Q", data, offset + 8)[0]
            header = 16
        elif size == 0:
            size = limit - offset
        if size < header:
            break
        box_end = offset + size
        truncated = box_end > limit
        clamped_end = min(box_end, limit)
        yield kind, offset + header, clamped_end, truncated
        if truncated or box_end <= offset:
            break
        offset = box_end


def sniff_alac_cookie_bytes(data: bytes) -> dict[str, int] | None:
    """Safely extract ALAC cookie facts from a bounded M4A/MP4 prefix buffer.

    Designed for faststart remote Range headers (<= 64 KiB) where ``mdat`` or
    the tail of ``moov`` may be truncated. Only follows real ISO BMFF box
    containers (``moov -> trak -> mdia -> minf -> stbl -> stsd -> alac``) and
    never trusts raw ``b"alac"`` patterns inside opaque metadata or payload.
    """
    if len(data) < 24 or data[4:8] != b"ftyp":
        return None
    budget = [256]

    def _walk(start: int, end: int, path: tuple[bytes, ...]) -> dict[str, int] | None:
        if not path:
            return None
        target = path[0]
        rest = path[1:]
        for kind, body, box_end, _trunc in _iter_prefix_boxes(data, start, end, budget):
            if kind != target:
                continue
            if rest:
                found = _walk(body, box_end, rest)
                if found is not None:
                    return found
            else:
                # Inside stsd: 4-byte version/flags + 4-byte entry_count + sample entries
                if box_end - body < 8:
                    continue
                for e_kind, e_body, e_end, _etrunc in _iter_prefix_boxes(data, body + 8, box_end, budget):
                    if e_kind != b"alac" or e_end - e_body < 28:
                        continue
                    # AudioSampleEntry fixed header is 28 bytes; inner boxes follow
                    for c_kind, c_body, c_end, c_trunc in _iter_prefix_boxes(data, e_body + 28, e_end, budget):
                        if c_kind == b"alac" and not c_trunc:
                            parsed = parse_alac_magic_cookie(data[c_body:c_end])
                            if parsed is not None:
                                return parsed
        return None

    return _walk(0, len(data), (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stsd"))
