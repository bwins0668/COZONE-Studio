"""Bounded binary source frames with real byte ranges; no Qt, network or router."""
from __future__ import annotations

import csv
import hashlib
import re
from collections import deque
from dataclasses import dataclass
from pathlib import Path

MAX_CHARS = 1_048_576
SAMPLE_BYTES = 2048
READ_BYTES = 65536
PARSER_VERSION = 1


def source_hash(path: Path, cancel=None) -> str:
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(READ_BYTES), b''):
            if cancel is not None and (cancel() if callable(cancel) else cancel.is_set()):
                raise InterruptedError('已取消读取来源')
            digest.update(chunk)
    return digest.hexdigest()


def text_sample(text: str, limit: int = SAMPLE_BYTES) -> tuple[str, bool]:
    raw = text.encode('utf-8')
    return raw[:limit].decode('utf-8', errors='ignore'), len(raw) > limit


@dataclass(frozen=True)
class SourceRecord:
    seq: int
    physical_start: int
    physical_end: int
    byte_start: int
    byte_end: int
    raw_sha256: str
    text: str
    sample: str
    truncated: bool
    parse_state: str = 'ok'
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Line:
    number: int
    start: int
    end: int
    text: str
    raw: bytes | None
    digest: str
    sample: str
    truncated: bool
    oversized: bool
    decode_replaced: bool


class SourceReader:
    """Physical ranges are counted from actual binary segments, including BOM/newlines.

    UTF16 scans aligned code units; UTF8/GB18030 cannot contain CR/LF inside a
    valid multibyte code point. Oversized lines are drained and hashed in chunks.
    ``digest`` becomes available only after the entire input has been consumed.
    """
    def __init__(self, path, encoding: str, kind: str, *, max_chars=MAX_CHARS, cancel=None):
        self.path, self.encoding, self.kind = Path(path), encoding, kind
        self.max_chars, self.cancel = max_chars, cancel
        self.digest = None

    def _stopped(self):
        return self.cancel is not None and (self.cancel() if callable(self.cancel) else self.cancel.is_set())

    def _lines(self):
        total = hashlib.sha256()
        line_hash = hashlib.sha256()
        parts, prefix = [], bytearray()
        offset = start = number = 0
        stored = 0
        overflow = False
        codec, unit = self.encoding, 1
        first_line = True

        def append(raw):
            nonlocal offset, stored, overflow
            offset += len(raw)
            line_hash.update(raw)
            if len(prefix) < SAMPLE_BYTES:
                prefix.extend(raw[:SAMPLE_BYTES - len(prefix)])
            if not overflow:
                stored += len(raw)
                if stored > 4 * self.max_chars + 8:
                    parts.clear()
                    overflow = True
                else:
                    parts.append(raw)

        def finish():
            nonlocal line_hash, parts, prefix, start, number, stored, overflow, first_line
            number += 1
            raw = None if overflow else b''.join(parts)
            actual_codec = codec
            data = raw if raw is not None else bytes(prefix)
            if actual_codec in ('utf-8-sig', 'utf_8_sig'):
                actual_codec = 'utf-8-sig' if first_line else 'utf-8'
            try:
                text = data.decode(actual_codec, errors='strict')
                replaced = False
            except UnicodeDecodeError:
                text = data.decode(actual_codec, errors='replace')
                replaced = True
            if first_line and self.encoding.lower().replace('_', '-') == 'utf-16':
                text = text.removeprefix('\ufeff')
            oversized = overflow or len(text) > self.max_chars
            sample, clipped = text_sample(text)
            result = _Line(number, start, offset, '\ufffd\n' if oversized else text,
                           None if oversized else raw, line_hash.hexdigest(), sample,
                           oversized or clipped, oversized, replaced)
            line_hash, parts, prefix = hashlib.sha256(), [], bytearray()
            start, stored, overflow, first_line = offset, 0, False, False
            return result

        with self.path.open('rb') as stream:
            carry = b''
            first = True
            pattern = None
            while True:
                if self._stopped():
                    raise InterruptedError('已取消读取来源')
                block = stream.read(READ_BYTES)
                total.update(block)
                data = carry + block
                if first:
                    enc = self.encoding.lower().replace('_', '-')
                    if enc.startswith('utf-16'):
                        unit = 2
                        codec = 'utf-16-be' if data.startswith(b'\xfe\xff') or enc.endswith('-be') else 'utf-16-le'
                    cr, nl = ('\r'.encode(codec), '\n'.encode(codec)) if unit == 2 else (b'\r', b'\n')
                    pattern = re.compile(re.escape(cr + nl) + b'|' + re.escape(cr) + b'|' + re.escape(nl))
                    first = False
                eof = not block
                safe_end = len(data) if eof else len(data) - len(data) % unit
                if not eof and safe_end >= unit and data[safe_end - unit:safe_end] == cr:
                    safe_end -= unit             # CR may be followed by LF in the next read
                last = 0
                for match in pattern.finditer(data, 0, safe_end):
                    if match.start() % unit:
                        continue
                    append(data[last:match.end()])
                    yield finish()
                    last = match.end()
                append(data[last:safe_end])
                carry = data[safe_end:]
                if eof:
                    if start != offset:
                        yield finish()
                    self.digest = total.hexdigest()
                    return

    def _record(self, seq, lines, text, parse_state='ok'):
        start, end = lines[0].start, lines[-1].end
        if len(lines) == 1:
            digest = lines[0].digest
        elif all(line.raw is not None for line in lines):
            h = hashlib.sha256()
            for line in lines:
                h.update(line.raw)
            digest = h.hexdigest()
        else:
            # Rare CSV recovery spanning an oversized physical line: hash its real
            # byte range through a separate bounded reader, never materialize it.
            h = hashlib.sha256()
            with self.path.open('rb') as stream:
                stream.seek(start)
                remaining = end - start
                while remaining:
                    if self._stopped():
                        raise InterruptedError('已取消读取来源')
                    block = stream.read(min(READ_BYTES, remaining))
                    if not block:
                        raise OSError('来源片段已改变')
                    h.update(block)
                    remaining -= len(block)
            digest = h.hexdigest()
        sample, clipped = text_sample(''.join(line.sample if line.oversized else line.text for line in lines))
        return SourceRecord(seq, lines[0].number, lines[-1].number, start, end, digest,
                            text, sample, clipped or any(line.truncated for line in lines), parse_state,
                            ('encoding_replaced',) if any(line.decode_replaced for line in lines) else ())

    def records(self):
        lines, seq = iter(self._lines()), 0
        if self.kind != 'csv':
            for line in lines:
                seq += 1
                yield self._record(seq, [line], line.text, 'overlong' if line.oversized else 'ok')
            return
        pending, buffered = deque(), []
        exhausted = False
        csv.field_size_limit(self.max_chars)
        while pending or not exhausted or buffered:
            line = pending.popleft() if pending else next(lines, None)
            if line is None:
                exhausted = True
                if not buffered:
                    break
            else:
                buffered.append(line)
            try:
                cells = next(csv.reader([r.text for r in buffered], strict=True))
                if sum(map(len, cells)) > self.max_chars:
                    raise csv.Error('record too large')
            except csv.Error as exc:
                if ('unexpected end of data' in str(exc) and not exhausted and len(buffered) < 64
                        and sum(len(r.text) for r in buffered) <= self.max_chars):
                    continue
                seq += 1
                yield self._record(seq, buffered[:1], buffered[0].text, 'csv_recovered')
                pending.extendleft(reversed(buffered[1:]))
            except StopIteration:
                seq += 1
                yield self._record(seq, buffered, '', 'empty')
            else:
                seq += 1
                state = 'overlong' if any(r.oversized for r in buffered) else 'ok'
                yield self._record(seq, buffered, '\n'.join(cells), state)
            buffered = []


def read_verified_fragment(path, start: int, end: int, digest: str, *, limit=MAX_CHARS * 4 + 8):
    """Return only a verified bounded fragment; oversized data stays represented by its sample."""
    if start < 0 or end < start or end - start > limit:
        raise ValueError('来源片段过长，请用已保存样本拆分修正')
    with Path(path).open('rb') as stream:
        stream.seek(start)
        raw = stream.read(end - start)
    if len(raw) != end - start or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('源文件内容已改变，不能使用旧位置；已保存问题样本仍可导出')
    return raw
