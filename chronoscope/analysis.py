"""Fixed-priority schedulability analysis for a single CPU.

Response-time analysis (Joseph & Pandya / Audsley et al.):

    w_i = C_i + sum_{j in hp(i)} ceil((w_i + J_j) / T_j) * C_j
    R_i = J_i + w_i

iterated to a fixed point, with release jitter J (Audsley/Tindell) and
blocking B (below). On QNX,
timer-driven releases happen on clock-tick boundaries, so every task gets
J = one clock period (1 ms by default; measured from the trace when verifying).
A task is schedulable iff R_i <= D_i (constrained deadlines, D_i <= T_i, which
the model enforces).

Message passing. A task's calls (MsgSend) to a single-threaded server cost
C += server work, because on QNX the server runs at the client's priority
(priority inheritance). A server busy with a lower-priority client delays a
higher-priority one; QNX boosts the server to the highest waiting client, so
this is the classic priority-inheritance bound: task i is blocked at most
once per server s whose ceiling (highest caller priority) is >= P_i:

    B_i = sum_{s : ceil(s) >= P_i}  max_{j in lp(i) calling s} call_wcet(j, s)

This includes push-through blocking (i does not call s, but s was boosted
above i on behalf of a higher caller). A server created with
_NTO_CHF_FIXED_PRIORITY (inherit: false) serves every call at its own
priority P_s: its calls block tasks with P_i <= P_s, and while a client with
P_i > P_s waits for it, every task above P_s can run first. That is priority
inversion; the analysis bounds it by adding those tasks to the client's
interference and names them.

Chains: a job reads its input when it starts and publishes when it ends, with
no synchronisation between tasks. The worst-case age of the data at the end of
a chain a -> b -> ... -> z, from the release of the source job, is

    L = sum_{x before z} (T_x + R_x) + R_z

Each job uses the newest output its producer has published, and keeps using
it until the next one arrives. The producer's next output is out at most
T_x + R_x after the release of the job that produced the current one, so a
consumer starting just before then still uses data that old; it finishes
within R_z. Applied hop by hop this gives L (maximum data age, Davare et
al. 2007 / Duerr et al. 2019).

Also computes per-task sensitivity: how much a task's WCET can grow before
*any* task in the system misses its deadline. That is the number the demo
checks on the real target ("predicted 34% headroom -> fails at 35%").
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .model import Chain, System, Task

_EPS = 1e-9


@dataclass(frozen=True)
class TaskResult:
    task: Task
    response: float | None      # ms; None if the iteration exceeded the deadline
    schedulable: bool
    blocking: float = 0.0       # B: worst blocking by lower-priority server calls
    inversion: tuple[str, ...] = ()   # lower-priority tasks that can run while we
                                      # wait for a fixed-priority server
    unbounded: bool = False     # a higher-priority task can overrun its period: its
                                # backlog makes this task's response time unbounded
                                # by this analysis
    remote: float = 0.0         # worst time waiting for servers on other CPUs

    @property
    def slack(self) -> float | None:
        return None if self.response is None else self.task.deadline - self.response


@dataclass(frozen=True)
class ChainResult:
    chain: Chain
    latency: float | None       # worst-case data age (ms); None if a task is unschedulable

    @property
    def ok(self) -> bool:
        return self.latency is not None and (self.chain.deadline is None
                                             or self.latency <= self.chain.deadline + _EPS)


@dataclass(frozen=True)
class Analysis:
    system: System
    results: tuple[TaskResult, ...]   # highest priority first
    jitter: float = 0.0               # release jitter (ms) used for every task
    chains: tuple[ChainResult, ...] = ()

    @property
    def schedulable(self) -> bool:
        return all(r.schedulable for r in self.results) and all(c.ok for c in self.chains)

    def result(self, name: str) -> TaskResult:
        for r in self.results:
            if r.task.name == name:
                return r
        raise KeyError(name)


def rta(c: float, jitter: float, interferers: list[tuple[float, float, float]],
        limit: float, blocking: float = 0.0) -> float | None:
    """Core iteration. interferers = [(C_j, T_j, J_j)]. Returns R or None if
    R would exceed `limit`."""
    w = c + blocking + sum(x[0] for x in interferers)
    while True:
        if w + jitter > limit + _EPS:
            return None
        nxt = c + blocking + sum(math.ceil((w + jj) / tj - _EPS) * cj for cj, tj, jj in interferers)
        if abs(nxt - w) < _EPS:
            return nxt + jitter
        w = nxt


def response_time(task: Task, higher: list[Task], jitter: float = 0.0,
                  limit: float | None = None, blocking: float = 0.0) -> float | None:
    """Worst-case response time of `task` given higher-priority tasks, with the
    same release jitter for every task. Returns None if it exceeds `limit`
    (default: the deadline).
    """
    limit = task.deadline if limit is None else limit
    return rta(task.cost, jitter, [(h.cost, h.period, jitter) for h in higher], limit, blocking)


def ceilings(system: System) -> dict[str, int]:
    """Highest priority a server can execute a call at."""
    out = {}
    for s in system.servers:
        callers = [t.priority for t in system.tasks if any(c.server == s.name for c in t.calls)]
        out[s.name] = max(callers, default=0) if s.inherit else s.priority
    return out


def local_cost(system: System, t: Task) -> float:
    """CPU demand of a job on its own CPU: own work + calls to servers there."""
    return t.wcet + sum(c.wcet for c in t.calls if system.call_cpu(c) == t.cpu)


def remote_calls(system: System, t: Task) -> list:
    return [c for c in t.calls if system.call_cpu(c) != t.cpu]


def exec_prio(system: System, t: Task, call) -> int:
    """Priority the server runs this call at."""
    s = system.server(call.server)
    return t.priority if s.inherit else s.priority


def blocking(system: System, task: Task) -> float:
    """Worst-case blocking of `task` on its own CPU by lower-priority tasks'
    calls to servers on that CPU (one call per server)."""
    ceil = ceilings(system)
    mine = {c.server for c in task.calls}
    total = 0.0
    for s in system.servers:
        if s.cpu != task.cpu or not (ceil[s.name] >= task.priority or s.name in mine):
            continue
        total += max((c.wcet for t in system.tasks if t.priority < task.priority
                      for c in t.calls if c.server == s.name), default=0.0)
    return total


def inversion_tasks(system: System, task: Task) -> list[Task]:
    """Lower-priority tasks that may run while `task` waits for a server that
    does not inherit its priority (on the server's CPU)."""
    out = []
    for c in task.calls:
        s = system.server(c.server)
        if s.inherit or s.priority >= task.priority:
            continue
        out += [t for t in system.on_cpu(s.cpu) if s.priority < t.priority < task.priority
                and t is not task and t not in out]
    return out


def analyze(system: System, jitter: float | None = None) -> Analysis:
    """Analyse `system`. `jitter` (ms) overrides the system's release jitter,
    e.g. with the clock period measured on the target.

    Partitioned multicore: each CPU is analysed on its own. A call to a server
    on another CPU is a *remote* call: the client suspends while the server
    runs there (at the client's priority, with priority inheritance), so the
    call's own response time on the server's CPU is added to the client's, and
    the server work appears on that CPU as extra interference. A suspending
    task delays lower-priority tasks on its CPU less regularly than a periodic
    one; it is modelled soundly as release jitter R - C_local. Response times
    and jitters depend on each other across CPUs, so the analysis iterates to a
    fixed point (holistic analysis).
    """
    j = system.jitter if jitter is None else jitter
    order = system.by_priority()
    _check_distinct_priorities(order)
    loc = {t.name: local_cost(system, t) for t in order}
    rem = {t.name: remote_calls(system, t) for t in order}
    # remote work landing on each CPU: (client, call, exec priority)
    landing = {cpu: [(t, c, exec_prio(system, t, c)) for t in order for c in rem[t.name]
                     if system.call_cpu(c) == cpu] for cpu in system.cpus}

    # start from the smallest possible response times and iterate upwards
    resp: dict[str, float | None] = {
        t.name: j + loc[t.name] + sum(c.wcet for c in rem[t.name]) for t in order}
    results: list[TaskResult] = []
    for _ in range(100):
        results = _analyze_round(system, order, j, loc, rem, landing, resp)
        new = {r.task.name: r.response for r in results}
        if new == resp:
            break
        resp = new
    by_name = {r.task.name: r for r in results}
    results = [by_name[t.name] for t in order]
    chains = tuple(ChainResult(c, chain_latency(c, system, by_name)) for c in system.chains)
    return Analysis(system=system, results=tuple(results), jitter=j, chains=chains)


def _analyze_round(system, order, j, loc, rem, landing, resp):
    def jit(t: Task) -> float | None:
        """Release jitter of t as an interferer (self-suspension as jitter)."""
        if not rem[t.name]:
            return j
        r = resp[t.name]
        return None if r is None else max(j, r - loc[t.name])

    def remote_jit(t: Task, call) -> float | None:
        r = resp[t.name]
        return None if r is None else j + max(0.0, r - call.wcet)

    def remote_response(t: Task, call) -> float | None:
        """Response time of one remote call on the server's CPU."""
        s = system.server(call.server)
        p = exec_prio(system, t, call)
        interf = []
        for x in system.on_cpu(s.cpu):
            if x.priority > p:
                jx = jit(x)
                if jx is None:
                    return None
                interf.append((loc[x.name], x.period, jx))
        for y, c2, ep in landing[s.cpu]:
            if y is t:
                continue
            competes = (y.priority > t.priority) if c2.server == call.server else ep > p
            if competes:
                jy = remote_jit(y, c2)
                if jy is None:
                    return None
                interf.append((c2.wcet, y.period, jy))
        b = max((c2.wcet for y in system.tasks if y is not t and y.priority < t.priority
                 for c2 in y.calls if c2.server == call.server), default=0.0)
        return rta(call.wcet, 0.0, interf, t.deadline, b)

    results = []
    for cpu in system.cpus:
        overload = False
        local = system.on_cpu(cpu)
        for i, t in enumerate(local):
            inv = inversion_tasks(system, t)
            b = blocking(system, t)
            if overload:
                # RTA assumes every higher-priority job finishes within its
                # period. Once one can miss, its backlog carries into later
                # windows and no finite bound follows from this analysis.
                results.append(TaskResult(task=t, response=None, schedulable=False, blocking=b,
                                          inversion=tuple(x.name for x in inv), unbounded=True))
                continue
            interf, unbounded = [], False
            for h in local[:i] + [x for x in inv if x.cpu == cpu]:
                jh = jit(h)
                if jh is None:
                    unbounded = True
                    break
                interf.append((loc[h.name], h.period, jh))
            for y, c, ep in landing[cpu]:
                if ep > t.priority and not unbounded:
                    jy = remote_jit(y, c)
                    if jy is None:
                        unbounded = True
                        break
                    interf.append((c.wcet, y.period, jy))
            if unbounded:
                results.append(TaskResult(task=t, response=None, schedulable=False, blocking=b,
                                          inversion=tuple(x.name for x in inv), unbounded=True))
                overload = True
                continue
            rr = [remote_response(t, c) for c in rem[t.name]]
            if any(x is None for x in rr):
                r = None
            else:
                r = rta(loc[t.name] + sum(rr), j, interf, t.deadline, b)
            ok = r is not None and r <= t.deadline + _EPS
            overload = overload or not ok
            results.append(TaskResult(task=t, response=r, schedulable=ok, blocking=b,
                                      inversion=tuple(x.name for x in inv),
                                      remote=sum(x for x in rr if x is not None)))
    return results


def chain_latency(chain: Chain, system: System, results: dict[str, TaskResult]) -> float | None:
    rs = [results[n].response for n in chain.tasks]
    if any(r is None for r in rs):
        return None
    return sum(system.task(n).period + r for n, r in zip(chain.tasks[:-1], rs[:-1])) + rs[-1]


def _check_distinct_priorities(order: list[Task]) -> None:
    # Equal priorities under SCHED_FIFO make the order depend on arrival, which
    # plain RTA does not model. Refuse rather than give a wrong answer. (Server
    # calls compare client priorities across CPUs, so keep them distinct
    # system-wide.)
    seen = {}
    for t in order:
        if t.priority in seen:
            raise ValueError(f"tasks '{seen[t.priority]}' and '{t.name}' share priority "
                             f"{t.priority}; give them distinct priorities")
        seen[t.priority] = t.name


def liu_layland_bound(n: int) -> float:
    return n * (2 ** (1.0 / n) - 1)


def sensitivity(system: System, name: str, hi: float = 64.0, tol: float = 1e-4,
                jitter: float | None = None) -> float:
    """Largest factor k such that scaling task `name`'s WCET by k keeps the
    whole system schedulable. k < 1 means it is already unschedulable.
    """
    def ok(k: float) -> bool:
        s = system.scaled({name: k})
        t = s.task(name)
        if t.cost > t.deadline + _EPS:
            return False
        return all(r.schedulable for r in analyze(s, jitter).results)

    if not ok(_EPS):
        return 0.0
    if ok(hi):
        return hi
    lo, top = _EPS, hi
    while top - lo > tol:
        mid = (lo + top) / 2
        if ok(mid):
            lo = mid
        else:
            top = mid
    return lo


def all_sensitivities(system: System, jitter: float | None = None) -> dict[str, float]:
    return {t.name: sensitivity(system, t.name, jitter=jitter) for t in system.tasks}
