"""Parse `traceprinter` text output into jobs and CPU-occupancy timelines.

We rely on two kinds of kernel-trace lines:

    t:0x105a55e1a18 CPU:01 THREAD :THRUNNING pid:856086 tid:1 priority:10 policy:2
    t:0x106b007f5f0 CPU:01 USREVENT :EVENT:11  STR:"", d0:0x00000000 d1:0x00000000

THRUNNING marks the thread that starts running on that CPU; it keeps the CPU
until the next THRUNNING on the same CPU. That gives a gap-free occupancy
timeline per CPU, from which we measure, for every job, how long it ran
itself, how long other threads ran, and how long the CPU sat idle while the
job was pending (a sign of timer latency or time stolen by a hypervisor).
"""
from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from pathlib import Path

from .codegen import EV_CALIB, EV_CLOCK, EV_RELEASE, EV_RUN, EV_THREAD

_CPS = re.compile(r"TRACE_CYCLES_PER_SEC::\s*(\d+)")
_RUN = re.compile(r"^t:0x([0-9a-f]+) CPU:(\d+) THREAD\s+:THRUNNING\s+pid:(\d+) tid:(\d+) priority:(\d+)")
_DROP = re.compile(r"CONTROL\s+:DROPPED\s+dropped_events\s*=\s*(\d+)")
_USR = re.compile(r"^t:0x([0-9a-f]+) CPU:(\d+) USREVENT\s+:EVENT:(\d+).*?d0:0x([0-9a-f]+) d1:0x([0-9a-f]+)")

IDLE_PID = 1
IDLE_PRIO = 0


class TraceError(ValueError):
    pass


@dataclass
class Segment:
    start: int          # cycles
    end: int            # cycles
    pid: int
    tid: int
    prio: int
    cpu: int = 0

    @property
    def idle(self) -> bool:
        return self.pid == IDLE_PID and self.prio == IDLE_PRIO


@dataclass
class Timeline:
    """Gap-free occupancy of one CPU."""
    segments: list[Segment] = field(default_factory=list)
    _starts: list[int] = field(default_factory=list, repr=False)

    def finalize(self) -> None:
        self._starts = [s.start for s in self.segments]

    def overlap(self, a: int, b: int):
        """Yield (segment, overlap_cycles) for segments intersecting [a, b)."""
        if b <= a or not self.segments:
            return
        i = max(0, bisect.bisect_right(self._starts, a) - 1)
        while i < len(self.segments):
            s = self.segments[i]
            if s.start >= b:
                break
            lo, hi = max(a, s.start), min(b, s.end)
            if hi > lo:
                yield s, hi - lo
            i += 1


@dataclass
class Trace:
    cycles_per_sec: int
    timelines: dict[int, Timeline]
    user_events: list[tuple[int, int, int, int, int]]   # (t, cpu, code, d0, d1)
    current_at_event: list[tuple[int, int] | None]      # (pid, tid) running when each user event fired
    release0: int | None = None
    duration_ms: int | None = None
    calibration: float | None = None
    clock_period_ms: float | None = None
    task_threads: dict[int, tuple[int, int]] = field(default_factory=dict)  # index -> (pid, tid)
    dropped: int = 0           # events tracelogger could not record

    def ms(self, cycles: int) -> float:
        return cycles * 1000.0 / self.cycles_per_sec


def parse_text(text: str) -> Trace:
    m = _CPS.search(text)
    if not m:
        raise TraceError("not traceprinter output (no TRACE_CYCLES_PER_SEC header)")
    cps = int(m.group(1))

    open_seg: dict[int, Segment] = {}
    timelines: dict[int, Timeline] = {}
    last_t: dict[int, int] = {}
    user_events, current = [], []
    dropped = 0

    for line in text.splitlines():
        if not line.startswith("t:0x"):
            continue
        r = _RUN.match(line)
        if r:
            t, cpu = int(r[1], 16), int(r[2])
            prev = open_seg.get(cpu)
            if prev is not None:
                prev.end = t
                if prev.end > prev.start:
                    timelines.setdefault(cpu, Timeline()).segments.append(prev)
            open_seg[cpu] = Segment(t, t, int(r[3]), int(r[4]), int(r[5]), cpu)
            last_t[cpu] = t
            continue
        u = _USR.match(line)
        if u:
            t, cpu = int(u[1], 16), int(u[2])
            user_events.append((t, cpu, int(u[3]), int(u[4], 16), int(u[5], 16)))
            seg = open_seg.get(cpu)
            current.append((seg.pid, seg.tid) if seg else None)
            last_t[cpu] = t
            continue
        d = _DROP.search(line)
        if d:
            dropped += int(d[1])
        # any other timestamped line still advances that CPU's clock
        try:
            t = int(line[4:line.index(" ")], 16)
            cpu = int(line.split("CPU:", 1)[1][:2])
            last_t[cpu] = max(last_t.get(cpu, 0), t)
        except (ValueError, IndexError):
            pass

    for cpu, seg in open_seg.items():
        seg.end = last_t.get(cpu, seg.start)
        if seg.end > seg.start:
            timelines.setdefault(cpu, Timeline()).segments.append(seg)
    for tl in timelines.values():
        tl.segments.sort(key=lambda s: s.start)
        tl.finalize()

    tr = Trace(cps, timelines, user_events, current, dropped=dropped)
    for (t, cpu, code, d0, d1), cur in zip(user_events, current):
        if code == EV_RELEASE:
            tr.release0 = ((d0 & 0xffffffff) << 32) | (d1 & 0xffffffff)
        elif code == EV_RUN:
            tr.duration_ms = d0
        elif code == EV_CALIB:
            tr.calibration = d0 / 1000.0
        elif code == EV_CLOCK:
            tr.clock_period_ms = d0 / 1e6
        elif code == EV_THREAD:
            pid = cur[0] if cur else -1
            tr.task_threads[d0] = (pid, d1)
    return tr


def parse_file(path: str | Path) -> Trace:
    """Parse a traceprinter text file; .xz and .gz are decompressed."""
    path = Path(path)
    if path.suffix == ".xz":
        import lzma
        return parse_text(lzma.open(path, "rt", errors="replace").read())
    if path.suffix == ".gz":
        import gzip
        return parse_text(gzip.open(path, "rt", errors="replace").read())
    return parse_text(path.read_text(errors="replace"))
