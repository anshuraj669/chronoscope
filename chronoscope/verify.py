"""Compare a traced run with the response-time analysis.

For every job k of task i (release r_k = t0 + offset_i + k*T_i) the window
[r_k, end_k] is split by who held the CPU:

    own      our thread, or a server doing work for us      (modelled: C_i)
    hp_task  our higher-priority tasks, or a server serving them (modelled)
    blocked  a server finishing a LOWER-priority task's call  (modelled: B_i)
    hp_sys   other QNX threads at >= our priority            (not in the model)
    inv      a lower-priority thread ran while we waited for a server:
             priority inversion                              (only bounded if the
                                                              analysis predicted it)
    late     CPU idle, or a lower-priority thread ran, before we got going:
             the release itself was delayed (timer tick / VM)

Under fixed-priority scheduling a lower-priority thread can never run while a
higher-priority job is ready, so outside a server call `late` means the release
was delayed, and inside one it means the server is not running at our priority.

Verdicts. Every job is compared with the analysis (R_pred, allowing REL_TOL +
ABS_TOL_MS). For a job that took longer, the time the model has no term for

    unmodelled = hp_sys + inv + (blocked beyond B)

says why:

    PASS     no job exceeded R_pred
    OVERRUN  jobs exceeded R_pred, but none lost more than ABS_TOL_MS to
             unmodelled causes: the scheduler did what the model says, the
             inputs were wrong (jobs ran longer than C, or were released later
             than J, also in higher-priority tasks). On a VM that is usually
             time stolen by the host; on hardware, update the WCETs (the report
             suggests values).
    FAIL     a job exceeded R_pred AND lost time to unmodelled causes: other
             QNX threads, priority inversion, or longer blocking; see findings.

`external` (late beyond one tick + own overrun + overruns of higher-priority
jobs in the window) is still computed per job to tell how disturbed a run was.
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass, field

from .analysis import Analysis, analyze
from .codegen import EV_SRV_BEGIN, EV_SRV_END, SERVER_THREAD_BASE
from .model import Chain
from .trace import Trace

REL_TOL = 0.05      # 5 %
KERNEL_PID = 1      # procnto: interrupt/clock handling threads
ABS_TOL_MS = 0.25   # tick granularity + calibration error


@dataclass
class Job:
    k: int
    release: int
    start: int
    end: int
    response_ms: float
    own_ms: float = 0.0
    hp_task_ms: float = 0.0
    blocked_ms: float = 0.0
    hp_sys_ms: float = 0.0
    hp_kernel_ms: float = 0.0    # part of hp_sys spent in the kernel (procnto, pid 1)
    inversion_ms: float = 0.0
    late_ms: float = 0.0
    remote_ms: float = 0.0       # waiting for a server on another CPU (modelled)
    overrun_ms: float = 0.0      # own run beyond modelled work
    external_ms: float = 0.0

    blocking_model_ms: float = 0.0
    backlog_ms: float = 0.0      # waiting for this task's own previous job
    window_start: int = 0        # max(release, previous job's end), cycles

    @property
    def adjusted_ms(self) -> float:
        return self.response_ms - self.external_ms

    @property
    def unmodelled_ms(self) -> float:
        return (self.hp_sys_ms + self.inversion_ms
                + max(0.0, self.blocked_ms - self.blocking_model_ms * (1 + REL_TOL)))


def _bound(r: float | None) -> float | None:
    return None if r is None else r * (1 + REL_TOL) + ABS_TOL_MS


@dataclass
class TaskVerdict:
    name: str
    priority: int
    period_ms: float
    wcet_ms: float               # modelled cost per job (own + server calls)
    deadline_ms: float
    predicted_ms: float | None
    jobs: list[Job] = field(default_factory=list)
    blocking_ms: float = 0.0     # modelled B
    unbounded: bool = False      # analysis gave no bound (higher-priority overload)
    skipped: int = 0             # releases with no job (timer expiries collapsed)
    cpu: int = 0

    @property
    def n(self) -> int:
        return len(self.jobs)

    def _max(self, attr):
        return max((getattr(j, attr) for j in self.jobs), default=0.0)

    @property
    def max_response(self): return self._max("response_ms")
    @property
    def max_adjusted(self): return self._max("adjusted_ms")
    @property
    def max_external(self): return self._max("external_ms")
    @property
    def max_hp_task(self): return self._max("hp_task_ms")
    @property
    def max_hp_sys(self): return self._max("hp_sys_ms")
    @property
    def max_blocked(self): return self._max("blocked_ms")
    @property
    def max_inversion(self): return self._max("inversion_ms")
    @property
    def max_own(self): return self._max("own_ms")
    @property
    def max_late(self): return self._max("late_ms")
    @property
    def max_remote(self): return self._max("remote_ms")
    @property
    def max_unmodelled(self): return self._max("unmodelled_ms")

    def late_jobs(self) -> list[Job]:
        b = _bound(self.predicted_ms)
        return [] if b is None else [j for j in self.jobs if j.response_ms > b]

    def own_quantile(self, q: float) -> float:
        xs = sorted(j.own_ms for j in self.jobs)
        return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else 0.0

    @property
    def kernel_share(self) -> float:
        """Fraction of all unmodelled interference that was the kernel itself."""
        tot = sum(j.hp_sys_ms for j in self.jobs)
        return sum(j.hp_kernel_ms for j in self.jobs) / tot if tot else 0.0

    @property
    def avg_response(self) -> float:
        return sum(j.response_ms for j in self.jobs) / self.n if self.n else 0.0

    @property
    def misses(self) -> int:
        return sum(j.response_ms > self.deadline_ms for j in self.jobs) + self.skipped

    @property
    def verdict(self) -> str:
        if self.unbounded:
            return "NO-BOUND"
        if self.predicted_ms is None:
            # no completed job at all = starved: every deadline was missed
            return "MISS-CONFIRMED" if self.misses or not self.jobs else "MISS-NOT-SEEN"
        if not self.jobs:
            return "NO-DATA"
        bad = self.late_jobs()
        if not bad:
            return "PASS"
        if any(j.unmodelled_ms > ABS_TOL_MS for j in bad):
            return "FAIL"
        return "OVERRUN"


@dataclass
class ChainVerdict:
    chain: Chain
    predicted_ms: float | None
    task_verdicts: tuple[str, ...] = ()
    samples: list[float] = field(default_factory=list)   # measured latencies

    @property
    def max_latency(self) -> float:
        return max(self.samples, default=0.0)

    @property
    def avg_latency(self) -> float:
        return sum(self.samples) / len(self.samples) if self.samples else 0.0

    @property
    def verdict(self) -> str:
        if not self.samples:
            return "NO-DATA"
        if self.predicted_ms is None:
            dl = self.chain.deadline
            return "MISS-CONFIRMED" if dl and self.max_latency > dl else "MISS-NOT-SEEN"
        if self.max_latency <= _bound(self.predicted_ms):
            return "PASS"
        if "FAIL" in self.task_verdicts:
            return "FAIL"
        return "OVERRUN"


@dataclass
class Report:
    system_name: str
    schedulable_predicted: bool
    tasks: list[TaskVerdict]
    cycles_per_sec: int
    calibration: float | None
    scale: dict[str, float]
    jitter_ms: float = 0.0
    clock_period_ms: float | None = None
    chains: list[ChainVerdict] = field(default_factory=list)
    observed_analysis: Analysis | None = None    # replay with observed C/J/B, deadlines enforced
    dropped_events: int = 0
    index: "TraceIndex | None" = field(default=None, repr=False, compare=False)

    @property
    def ok(self) -> bool:
        """The target did not contradict the analysis (it may still confirm
        that the design misses deadlines: see schedulable_predicted)."""
        good = {"PASS", "OVERRUN", "MISS-CONFIRMED", "MISS-NOT-SEEN", "NO-BOUND"}
        return (all(t.verdict in good for t in self.tasks)
                and all(c.verdict in good | {"NO-DATA"} for c in self.chains))

    @property
    def multicore(self) -> bool:
        return len({t.cpu for t in self.tasks}) > 1 or any(t.max_remote for t in self.tasks)

    @property
    def noisy_job_ratio(self) -> float:
        """Share of jobs that lost more than the tolerance to external causes."""
        jobs = [j for t in self.tasks for j in t.jobs]
        if not jobs:
            return 0.0
        return sum(j.external_ms > ABS_TOL_MS for j in jobs) / len(jobs)

    def wcet_suggestions(self) -> dict[str, float]:
        """Tasks whose observed execution time exceeded the model: suggested
        total cost per job (own + server work), rounded up to 0.05 ms."""
        out = {}
        for t in self.tasks:
            if t.n and t.max_own > t.wcet_ms * (1 + REL_TOL):
                out[t.name] = -(-t.max_own // 0.05) * 0.05
        return out

    def findings(self) -> list[str]:
        out = []
        if self.dropped_events:
            out.append(f"INCOMPLETE TRACE: tracelogger dropped {self.dropped_events} events, so some "
                       "jobs are missing or mis-measured. Use a shorter --duration.")
        from .model import SYSTEM_DAEMON_PRIO
        for t in self.tasks:
            if t.max_inversion > ABS_TOL_MS:
                out.append(f"PRIORITY INVERSION: '{t.name}' waited up to {t.max_inversion:.2f} ms for a "
                           f"server while lower-priority threads ran. The server is not running at "
                           f"its client's priority (channel created with _NTO_CHF_FIXED_PRIORITY?).")
            if t.verdict == "FAIL" and t.max_hp_sys > ABS_TOL_MS:
                if t.kernel_share > 0.8:
                    out.append(f"'{t.name}': up to {t.max_hp_sys:.2f} ms per job went to the QNX kernel's "
                               f"interrupt/clock handling (procnto). Model it as extra WCET, or expect "
                               f"less on real hardware (VMs inflate interrupt handling).")
                else:
                    hint = (f" Its priority {t.priority} is not above typical QNX system daemons "
                            f"({SYSTEM_DAEMON_PRIO}); raise it." if t.priority <= SYSTEM_DAEMON_PRIO else "")
                    out.append(f"'{t.name}' was preempted by other QNX threads for up to "
                               f"{t.max_hp_sys:.2f} ms that the task set does not model.{hint}")
            if t.max_blocked > t.blocking_ms * (1 + REL_TOL) + ABS_TOL_MS:
                out.append(f"'{t.name}' was blocked by a server for {t.max_blocked:.2f} ms, more than "
                           f"the modelled B = {t.blocking_ms:.2f} ms (a lower-priority call ran long).")
        sug = self.wcet_suggestions()
        if self.calibration is None and not sug and any(t.n for t in self.tasks):
            # the user's own instrumented code: how much of each budget it used
            used = ", ".join(f"{t.name} {t.max_own / t.wcet_ms:.0%}" for t in self.tasks if t.n)
            out.append(f"Measured execution stayed within every WCET budget (worst job: {used}).")
        if sug:
            parts = ", ".join(f"{n} {self._task(n).wcet_ms:g} -> {v:.2f}" for n, v in sug.items())
            out.append(f"Observed execution times exceed the model (WCET per job incl. server work): "
                       f"{parts} ms.")
            oa = self.observed_analysis
            if oa is not None:
                bad = [r.task.name for r in oa.results if not r.schedulable]
                out.append("With the observed values the task set is "
                           + ("still schedulable." if not bad
                              else f"NOT schedulable: {', '.join(bad)} would miss."))
        if self.noisy_job_ratio > 0.2:
            out.append(f"{self.noisy_job_ratio:.0%} of jobs lost time outside QNX (VM/host). "
                       "Response times are unreliable: re-run on a quiet host or real hardware "
                       "(or try --keep-warm).")
        return out

    def _task(self, name: str) -> TaskVerdict:
        return next(t for t in self.tasks if t.name == name)


class _Intervals:
    """Sorted, non-overlapping [begin, end) intervals with a label."""

    def __init__(self, items: list[tuple[int, int, int]]):
        self.items = sorted(items)
        self.begins = [b for b, _, _ in self.items]

    def split(self, a: int, b: int):
        """Yield (label or None, lo, hi) pieces covering [a, b)."""
        i = max(0, bisect.bisect_right(self.begins, a) - 1)
        pos = a
        while pos < b and i < len(self.items):
            ib, ie, lab = self.items[i]
            if ie <= pos:
                i += 1
                continue
            if ib >= b:
                break
            if ib > pos:
                yield None, pos, ib
                pos = ib
            hi = min(ie, b)
            yield lab, pos, hi
            pos = hi
            i += 1
        if pos < b:
            yield None, pos, b

    def covers(self, t: int) -> bool:
        i = bisect.bisect_right(self.begins, t) - 1
        return i >= 0 and self.items[i][0] <= t < self.items[i][1]


class TraceIndex:
    """Everything the generated program recorded, indexed for attribution."""

    def __init__(self, system, trace: Trace):
        if trace.release0 is None:
            raise ValueError("trace has no Chronoscope release marker; was it recorded "
                             "while the generated program ran?")
        self.tls = trace.timelines
        missing = [c for c in system.cpus if c not in self.tls]
        if missing:
            raise ValueError(f"trace has no scheduling events for CPU {', '.join(map(str, missing))}")
        self.tl = self.tls[system.cpu]
        self.system, self.trace = system, trace
        cps = trace.cycles_per_sec
        self.cyc = lambda ms: int(round(ms * cps / 1000.0))
        self.starts, self.ends, self.call_b, self.call_e = {}, {}, {}, {}
        srv_open: dict[int, tuple[int, int]] = {}
        service: dict[int, list[tuple[int, int, int]]] = {}
        for t, _cpu, code, d0, d1 in trace.user_events:
            if code == EV_SRV_BEGIN:
                srv_open[d0] = (t, d1)
                continue
            if code == EV_SRV_END:
                if d0 in srv_open:
                    b, client = srv_open.pop(d0)
                    service.setdefault(d0, []).append((b, t, client))
                continue
            idx, kind = divmod(code, 10)
            if 1 <= idx <= 99:
                if kind == 1:
                    self.starts[(idx, d0)] = t
                elif kind == 2:
                    self.ends[(idx, d0)] = t
                elif kind == 3:
                    self.call_b.setdefault((idx, d0), []).append((t, d1))
                elif kind == 4:
                    self.call_e.setdefault((idx, d0), []).append(t)
        self.by_index = {t.index: t for t in system.tasks}
        self.thread_task = {th: idx for idx, th in trace.task_threads.items() if idx in self.by_index}
        self.thread_server = {th: idx - SERVER_THREAD_BASE for idx, th in trace.task_threads.items()
                              if idx > SERVER_THREAD_BASE}
        self.services = {s: _Intervals(v) for s, v in service.items()}
        self.server_by_index = {s.index: s for s in system.servers}

    def release(self, task, k: int) -> int:
        return self.trace.release0 + self.cyc(task.offset + k * task.period)

    def calls(self, task, k: int, remote: bool | None = None) -> _Intervals:
        """The job's server calls, labelled with the server index; remote=True/False
        keeps only calls to servers on other CPUs / on the task's CPU."""
        out = []
        for (b, srv), e in zip(self.call_b.get((task.index, k), []), self.call_e.get((task.index, k), [])):
            sv = self.server_by_index.get(srv)
            is_remote = sv is not None and sv.cpu != task.cpu
            if remote is None or remote == is_remote:
                out.append((b, e, srv))
        return _Intervals(out)

    def client_at(self, seg, a: int, b: int):
        """For a server thread's segment: (client index or None, lo, hi) pieces."""
        srv = self.thread_server.get((seg.pid, seg.tid))
        if srv is None:
            return None
        return list(self.services[srv].split(a, b)) if srv in self.services else [(None, a, b)]

    def attribute(self, task, k: int, a: int, b: int):
        """Split [a, b) from the point of view of job k of `task`.
        Yields (category, segment, lo, hi); category is one of
        own, hp_task, blocked, hp_sys, inv, late, remote. While the job waits
        for a server on another CPU, that CPU's timeline is used."""
        remote = self.calls(task, k, remote=True)
        local = self.calls(task, k, remote=False)
        for srv, pa, pb in remote.split(a, b):
            if srv is None:
                yield from self._local(task, local, pa, pb)
            else:
                yield from self._remote(task, self.server_by_index[srv], pa, pb)

    def _remote(self, task, server, a: int, b: int):
        """The job waits for `server` on another CPU during [a, b)."""
        for seg, _c in self.tls[server.cpu].overlap(a, b):
            lo, hi = max(a, seg.start), min(b, seg.end)
            th = (seg.pid, seg.tid)
            pieces = self.client_at(seg, lo, hi)
            if pieces is not None:
                for client, pa, pb in pieces:
                    if client is None or client == task.index:
                        yield "own", seg, pa, pb
                    else:
                        yield "remote", seg, pa, pb      # other clients: in the call's response time
                continue
            ours = th in self.thread_task
            if seg.idle:
                yield "remote", seg, lo, hi              # cross-CPU wake-up latency
            elif seg.prio >= task.priority:
                yield ("remote" if ours else "hp_sys"), seg, lo, hi
            else:
                yield "inv", seg, lo, hi                 # lower priority ran while we waited

    def _local(self, task, calls: _Intervals, a: int, b: int):
        me = self.trace.task_threads.get(task.index)
        by_index = self.by_index
        for seg, _c in self.tls[task.cpu].overlap(a, b):
            lo, hi = max(a, seg.start), min(b, seg.end)
            th = (seg.pid, seg.tid)
            pieces = self.client_at(seg, lo, hi)
            if pieces is not None:
                for client, pa, pb in pieces:
                    yield _server_category(task, client, seg.prio, pa, pb, by_index, calls), seg, pa, pb
                continue
            owner = self.thread_task.get(th)
            if me and th == me:
                yield "own", seg, lo, hi
            elif owner is not None and by_index[owner].priority > task.priority:
                yield "hp_task", seg, lo, hi
            elif not seg.idle and seg.prio >= task.priority:
                yield "hp_sys", seg, lo, hi
            else:
                for lab, pa, pb in calls.split(lo, hi):
                    yield ("inv" if lab is not None and not seg.idle else "late"), seg, pa, pb


def verify(analysis: Analysis, trace: Trace, scale: dict[str, float] | None = None) -> Report:
    system = analysis.system
    ix = TraceIndex(system, trace)
    starts, ends, by_index, cyc = ix.starts, ix.ends, ix.by_index, ix.cyc
    field_of = {"own": "own_ms", "hp_task": "hp_task_ms", "blocked": "blocked_ms",
                "hp_sys": "hp_sys_ms", "inv": "inversion_ms", "late": "late_ms",
                "remote": "remote_ms"}

    # Pass 1: split every job window by CPU owner.
    verdicts: list[TaskVerdict] = []
    for res in analysis.results:            # highest priority first
        task = res.task
        v = TaskVerdict(task.name, task.priority, task.period, task.cost, task.deadline,
                        res.response, blocking_ms=res.blocking, unbounded=res.unbounded, cpu=task.cpu)
        prev_end = 0
        ks = sorted(kk for (ii, kk) in ends if ii == task.index)
        # releases with no job in the trace count as misses
        v.skipped = (ks[-1] + 1 - len(ks)) if ks else 0
        for k in ks:
            s, e = starts.get((task.index, k)), ends[(task.index, k)]
            rel = ix.release(task, k)
            if s is None or e <= rel:
                continue
            job = Job(k, rel, s, e, trace.ms(e - rel), blocking_model_ms=res.blocking)
            # A job cannot start before the previous one of the same task has
            # finished: time before that is backlog, already accounted to it.
            w0 = max(rel, prev_end)
            job.window_start = w0
            job.backlog_ms = trace.ms(w0 - rel)
            prev_end = e
            for cat, seg, lo, hi in ix.attribute(task, k, w0, e):
                c_ms = trace.ms(hi - lo)
                setattr(job, field_of[cat], getattr(job, field_of[cat]) + c_ms)
                if cat == "hp_sys" and seg.pid == KERNEL_PID:
                    job.hp_kernel_ms += c_ms
            job.overrun_ms = max(0.0, job.own_ms - task.cost * (1 + REL_TOL))
            v.jobs.append(job)
        verdicts.append(v)

    # Pass 2: external = late beyond the modelled jitter + own overrun +
    # overruns of higher-priority jobs inside this job's window (pro rata).
    jit = analysis.jitter
    for i, v in enumerate(verdicts):
        higher = [j for hv in verdicts[:i] for j in hv.jobs if j.overrun_ms > 0]
        for job in v.jobs:
            ext = max(0.0, job.late_ms - jit) + job.overrun_ms if not job.backlog_ms else job.overrun_ms
            for h in higher:
                lo, hi = max(job.release, h.start), min(job.end, h.end)
                if hi > lo and h.end > h.start:
                    ext += h.overrun_ms * (hi - lo) / (h.end - h.start)
            job.external_ms = min(ext, job.response_ms)

    # Would the task set still be schedulable with the worst values observed?
    observed = {v.name: {"cost": v.max_own, "jitter": v.max_late} for v in verdicts if v.n}
    strict = _strict_replay(system, jit, observed)

    tv = {v.name: v.verdict for v in verdicts}
    chains = [_chain_verdict(c, analysis, tv, starts, ends, trace, by_index, cyc)
              for c in system.chains]

    return Report(system.name, analysis.schedulable, verdicts, trace.cycles_per_sec, trace.calibration,
                  dict(scale or {}), jitter_ms=jit, clock_period_ms=trace.clock_period_ms,
                  chains=chains, observed_analysis=strict, dropped_events=trace.dropped, index=ix)


def _server_category(task, client, prio: int, a: int, b: int, by_index, calls: _Intervals) -> str:
    """Category of server time [a, b) inside a job's window."""
    waiting = any(lab is not None for lab, _, _ in calls.split(a, b))
    if client is not None and client == task.index:
        return "own"
    if client is not None and client in by_index and by_index[client].priority > task.priority:
        return "hp_task"
    if client is None:                      # receive/reply overhead between calls
        if waiting:
            return "own"
        return "hp_sys" if prio >= task.priority else "late"
    if prio >= task.priority or waiting:
        # finishing a lower-priority client's call while it outranks us
        # (inherited boost / fixed high priority), or while we wait for it
        return "blocked"
    return "late"                           # it ran below us: we were not ready


def _strict_replay(system, jitter, observed) -> Analysis:
    """Observed values with deadlines enforced: 'would it still be schedulable?'"""
    from dataclasses import replace
    s2 = replace(system, tasks=tuple(
        replace(t, wcet=t.wcet + max(0.0, observed.get(t.name, {}).get("cost", 0.0) - t.cost))
        for t in system.tasks))
    worst_j = max([jitter] + [o.get("jitter", 0.0) for o in observed.values()])
    return analyze(s2, worst_j)


def _chain_verdict(chain: Chain, analysis: Analysis, task_verdicts, starts, ends, trace, by_index, cyc):
    system = analysis.system
    pred = next((c.latency for c in analysis.chains if c.chain is chain), None)
    v = ChainVerdict(chain, pred, tuple(task_verdicts[n] for n in chain.tasks))
    idx = [system.task(n).index for n in chain.tasks]
    # completed jobs per task: sorted (end, start, k)
    done = {}
    for i in idx:
        lst = sorted((ends[(ii, k)], starts.get((ii, k)), k) for (ii, k) in ends if ii == i)
        done[i] = (lst, [x[0] for x in lst])
    src = by_index[idx[0]]
    for end_z, start_z, _k in done[idx[-1]][0]:
        if start_z is None:
            continue
        read_at = start_z
        origin = None
        for i in reversed(idx[:-1]):
            lst, keys = done[i]
            j = bisect.bisect_right(keys, read_at) - 1
            if j < 0:
                break
            _e, s, k = lst[j]
            if s is None:
                break
            read_at, origin = s, k
        else:
            rel = trace.release0 + cyc(src.offset + origin * src.period)
            v.samples.append(trace.ms(end_z - rel))
    return v


def analysis_for_trace(system, trace: Trace) -> Analysis:
    """Analyse with the release jitter measured on the target (its clock
    period) unless the task set pins an explicit value."""
    if system.release_jitter is None and trace.clock_period_ms:
        return analyze(system, trace.clock_period_ms)
    return analyze(system)
