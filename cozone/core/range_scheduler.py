"""Elastic range-chunk scheduling (P7): the multi-connection download algorithm, pure logic.

A file is split into byte ranges; workers claim ranges, and an idle worker steals half of the
largest remaining range (so a slow connection cannot hold up the tail).  A watchdog samples
each active range's speed and preempts ones that are slow relative to the task average, reconnecting
from the received offset.  The transport layer owns the actual sockets/security; this module owns
only the planning.  Original implementation; the thresholds are protocol facts observed in an
AGPL-3.0 reference, no code ported.
"""
from __future__ import annotations

from dataclasses import dataclass

MIN_CHUNK = 2 * 1024 * 1024          # a file below 2x this stays single-stream
MIN_STEAL = 1 * 1024 * 1024          # smallest piece worth stealing
SLOW_ABSOLUTE = 12 * 1024            # bytes/s floor for the slow threshold
SAMPLE_INTERVAL = 2.0                # watchdog sampling period (s)
SLOW_MIN_RUNTIME = 15.0              # a range must run this long before judged slow
SLOW_MIN_REMAINING = 128 * 1024      # ...with at least this much left
TAIL_MIN_RUNTIME = 3.0               # tail relaxation (no unclaimed ranges, a worker exited)
TAIL_MIN_REMAINING = 16 * 1024
MAX_PREEMPTS = 3                     # per range
MAX_MARKS_PER_ROUND = 2
PREEMPT_COOLDOWN = 10.0              # s between preempts of the same range


def plan_chunks(total: int, connections: int) -> list[tuple[int, int]]:
    """(start, end) inclusive ranges. total>4MB and connections>1 -> equal split (each >=2MB);
    otherwise a single open-ended range (-1 end = read to EOF)."""
    if total <= MIN_CHUNK * 2 or connections <= 1:
        return [(0, -1)]
    count = max(1, min(connections, total // MIN_CHUNK))
    size = total // count
    ranges = []
    start = 0
    for i in range(count):
        end = total - 1 if i == count - 1 else start + size - 1
        ranges.append((start, end))
        start = end + 1
    return ranges


@dataclass
class Chunk:
    index: int
    start: int
    end: int                          # -1 = open-ended
    received: int = 0
    claimed: bool = False
    done: bool = False
    preempts: int = 0
    last_preempt: float = -1e9
    runtime: float = 0.0
    last_sample_bytes: int = 0
    last_sample_time: float = 0.0
    speed: float = 0.0

    @property
    def length(self) -> int:
        return -1 if self.end < 0 else self.end - self.start + 1

    @property
    def remaining(self) -> int:
        return -1 if self.end < 0 else max(0, self.length - self.received)

    @property
    def offset(self) -> int:
        return self.start + self.received


@dataclass
class ChunkScheduler:
    chunks: list[Chunk]
    total: int = 0
    _next: int = 0

    @classmethod
    def from_plan(cls, total: int, connections: int) -> "ChunkScheduler":
        ranges = plan_chunks(total, connections)
        return cls([Chunk(i, s, e) for i, (s, e) in enumerate(ranges)], total)

    def claim(self) -> Chunk | None:
        """Take the next unclaimed range; if none, steal half of the largest remaining range."""
        for chunk in self.chunks:
            if not chunk.claimed and not chunk.done:
                chunk.claimed = True
                return chunk
        victim = None
        for chunk in self.chunks:
            if chunk.claimed and not chunk.done and chunk.remaining >= MIN_STEAL * 2:
                if victim is None or chunk.remaining > victim.remaining:
                    victim = chunk
        if victim is None:
            return None
        half = victim.remaining // 2
        new_start = victim.offset + half
        new_end = victim.end
        victim.end = new_start - 1                 # victim keeps the first half
        stolen = Chunk(len(self.chunks), new_start, new_end, claimed=True)
        self.chunks.append(stolen)
        return stolen

    def complete(self, chunk: Chunk) -> None:
        chunk.done = True
        chunk.claimed = False

    def all_done(self) -> bool:
        return all(c.done for c in self.chunks)

    def received_total(self) -> int:
        return sum(c.received for c in self.chunks)

    def sample(self, now: float) -> None:
        """Update each active range's instantaneous speed from bytes received since last sample."""
        for chunk in self.chunks:
            if not chunk.claimed or chunk.done:
                continue
            chunk.runtime += now - chunk.last_sample_time if chunk.last_sample_time else 0.0
            elapsed = now - chunk.last_sample_time
            if chunk.last_sample_time and elapsed > 0:
                chunk.speed = (chunk.received - chunk.last_sample_bytes) / elapsed
            chunk.last_sample_bytes = chunk.received
            chunk.last_sample_time = now

    def slow_marks(self, now: float, *, tail: bool = False) -> list[Chunk]:
        """Ranges to preempt this round: slower than max(12KB/s, task avg / 2), run long enough,
        enough remaining, under the preempt cap and cooldown. At most MAX_MARKS_PER_ROUND."""
        min_runtime = TAIL_MIN_RUNTIME if tail else SLOW_MIN_RUNTIME
        min_remaining = TAIL_MIN_REMAINING if tail else SLOW_MIN_REMAINING
        active = [c for c in self.chunks
                  if c.claimed and not c.done and c.speed >= 0 and (c.speed > 0 or c.runtime >= min_runtime)]
        if not active:
            return []
        average = sum(c.speed for c in active) / len(active)
        threshold = max(SLOW_ABSOLUTE, average / 2)
        candidates = [c for c in active
                      if c.speed < threshold and c.runtime >= min_runtime
                      and c.remaining >= min_remaining and c.preempts < MAX_PREEMPTS
                      and now - c.last_preempt >= PREEMPT_COOLDOWN]
        candidates.sort(key=lambda c: c.speed)
        return candidates[:MAX_MARKS_PER_ROUND]

    def preempt(self, chunk: Chunk, now: float) -> None:
        """Reconnect a slow range from its received offset (does not count as a failure)."""
        chunk.preempts += 1
        chunk.last_preempt = now
        chunk.runtime = 0.0
        chunk.last_sample_time = now
        chunk.last_sample_bytes = chunk.received
        chunk.speed = 0.0