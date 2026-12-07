"""Task-set model: load and validate a tasks.yaml description.

All times in the YAML are milliseconds (floats allowed).

    system:
      name: car_controller
      cpu: 0            # default CPU for tasks and servers (each may set its own)
      duration_s: 3     # how long the generated program runs
      arch: x86_64      # x86_64 | aarch64le
      release_jitter: auto  # ms, or 'auto' = the target's clock tick (QNX timers
                            # fire on tick boundaries; 1 ms by default)
    tasks:
      - name: brake_ctrl
        period: 5
        wcet: 1.0
        deadline: 5     # optional, defaults to period (must be <= period)
        priority: auto  # optional: auto (deadline-monotonic) or an int 1..254
        offset: 0       # optional first-release offset
        cpu: 0          # optional: the CPU this task is pinned to (partitioned
                        # multicore; default system.cpu)
        calls:          # optional: synchronous QNX messages (MsgSend) per job
          - {server: can_bus, wcet: 0.2}   # server-side work done for this call

    servers:            # optional: single-threaded QNX message-passing servers
      - name: can_bus
        priority: 25    # priority while idle; while serving it runs at the
                        # client's priority (QNX priority inheritance)
        inherit: true   # false = channel created with _NTO_CHF_FIXED_PRIORITY
        cpu: 1          # optional; clients on other CPUs make remote calls

    chains:             # optional: cause-effect chains (a job reads its input
      - name: steering  # when it starts and publishes its output when it ends)
        tasks: [sensor_fusion, lane_keep]
        deadline: 60    # optional end-to-end latency budget
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

# Priority band used for automatic assignment. QNX priorities are 1..254 for
# root (1..63 for normal users). Auto-assigned tasks start at 60 and go down,
# which keeps the top tasks above most system daemons (typically 10..21).
AUTO_PRIO_TOP = 60
AUTO_PRIO_FLOOR = 11
ARCHES = ("x86_64", "aarch64le")
# QNX's default clock period. Timer-driven releases can be up to one tick late.
DEFAULT_TICK_MS = 1.0
# Typical QNX system daemons (io-sock, drivers, pipe, ...) run at priority 21.
SYSTEM_DAEMON_PRIO = 21
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,30}$")
MAX_SERVERS = 9
MAX_CALLS = 8
MAX_CPU = 31


class ModelError(ValueError):
    pass


@dataclass(frozen=True)
class Call:
    server: str
    wcet: float            # ms of server-side work per call


@dataclass(frozen=True)
class Server:
    name: str
    priority: int          # base priority (while waiting for messages)
    inherit: bool = True   # QNX default: run at the sending client's priority
    index: int = 0         # 1-based
    cpu: int = 0


@dataclass(frozen=True)
class Chain:
    name: str
    tasks: tuple[str, ...]
    deadline: float | None = None


@dataclass(frozen=True)
class Task:
    name: str
    period: float          # ms
    wcet: float            # ms of the task's own computation
    deadline: float        # ms
    priority: int          # QNX priority (higher = more urgent)
    offset: float = 0.0    # ms
    index: int = 0         # 1-based id used in trace events
    calls: tuple[Call, ...] = ()
    cpu: int = 0

    @property
    def cost(self) -> float:
        """Total CPU demand per job: own work plus work servers do for it."""
        return self.wcet + sum(c.wcet for c in self.calls)

    @property
    def utilization(self) -> float:
        return self.cost / self.period


@dataclass(frozen=True)
class System:
    name: str
    tasks: tuple[Task, ...]
    cpu: int = 0
    duration_s: float = 3.0
    arch: str = "x86_64"
    release_jitter: float | None = None   # ms; None = auto (target clock tick)
    source: str | None = field(default=None, compare=False)
    servers: tuple[Server, ...] = ()
    chains: tuple[Chain, ...] = ()

    @property
    def cpus(self) -> list[int]:
        """CPUs in use, sorted."""
        return sorted({t.cpu for t in self.tasks} | {s.cpu for s in self.servers})

    @property
    def multicore(self) -> bool:
        return len(self.cpus) > 1

    def on_cpu(self, cpu: int) -> list[Task]:
        """Tasks pinned to `cpu`, highest priority first."""
        return [t for t in self.by_priority() if t.cpu == cpu]

    def call_cpu(self, call: "Call") -> int:
        return self.server(call.server).cpu

    @property
    def jitter(self) -> float:
        """Release jitter used when no measured clock period is available."""
        return DEFAULT_TICK_MS if self.release_jitter is None else self.release_jitter

    def with_jitter(self, ms: float) -> "System":
        return replace(self, release_jitter=ms)

    @property
    def utilization(self) -> float:
        return sum(t.utilization for t in self.tasks)

    def by_priority(self) -> list[Task]:
        """Highest priority first."""
        return sorted(self.tasks, key=lambda t: (-t.priority, t.index))

    def task(self, name: str) -> Task:
        for t in self.tasks:
            if t.name == name:
                return t
        raise KeyError(name)

    def server(self, name: str) -> Server:
        for s in self.servers:
            if s.name == name:
                return s
        raise KeyError(name)

    def scaled(self, factors: dict[str, float]) -> "System":
        """Return a copy with some tasks' own WCET multiplied (fault injection).
        Server-side call costs are not scaled."""
        unknown = set(factors) - {t.name for t in self.tasks}
        if unknown:
            raise ModelError(f"--scale names unknown task(s): {', '.join(sorted(unknown))}")
        return replace(self, tasks=tuple(
            replace(t, wcet=t.wcet * factors.get(t.name, 1.0)) for t in self.tasks))


def _num(d: dict, key: str, where: str, default=None, positive=True) -> float:
    if key not in d:
        if default is None:
            raise ModelError(f"{where}: missing '{key}'")
        return default
    v = d[key]
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ModelError(f"{where}: '{key}' must be a number, got {v!r}")
    if positive and v <= 0:
        raise ModelError(f"{where}: '{key}' must be > 0")
    if v < 0:
        raise ModelError(f"{where}: '{key}' must be >= 0")
    return float(v)


def from_dict(doc: dict, source: str | None = None) -> System:
    if not isinstance(doc, dict) or "tasks" not in doc:
        raise ModelError("top level must be a mapping with a 'tasks' list")
    sysd = doc.get("system") or {}
    name = str(sysd.get("name", "taskset"))
    if not _NAME.match(name):
        raise ModelError(f"system.name {name!r} must be a C identifier (max 31 chars)")
    arch = sysd.get("arch", "x86_64")
    if arch not in ARCHES:
        raise ModelError(f"system.arch must be one of {ARCHES}")
    cpu = _cpu(sysd.get("cpu", 0), "system")
    duration = _num(sysd, "duration_s", "system", default=3.0)
    jitter = None
    if sysd.get("release_jitter", "auto") != "auto":
        jitter = _num(sysd, "release_jitter", "system", positive=False)

    servers = _servers(doc.get("servers") or [], cpu)
    raw = doc["tasks"]
    if not isinstance(raw, list) or not raw:
        raise ModelError("'tasks' must be a non-empty list")
    if len(raw) > 99:
        raise ModelError("at most 99 tasks are supported")

    pending = []
    seen = set()
    for i, td in enumerate(raw, 1):
        where = f"tasks[{i - 1}]"
        if not isinstance(td, dict):
            raise ModelError(f"{where}: must be a mapping")
        tname = td.get("name")
        if not isinstance(tname, str) or not _NAME.match(tname):
            raise ModelError(f"{where}: 'name' must be a C identifier (max 31 chars)")
        if tname in seen:
            raise ModelError(f"{where}: duplicate task name {tname!r}")
        seen.add(tname)
        where = f"task '{tname}'"
        period = _num(td, "period", where)
        wcet = _num(td, "wcet", where)
        deadline = _num(td, "deadline", where, default=period)
        offset = _num(td, "offset", where, default=0.0, positive=False)
        if deadline > period:
            raise ModelError(f"{where}: deadline > period is not supported (constrained deadlines only)")
        calls = _calls(td.get("calls") or [], where, {sv.name for sv in servers})
        cost = wcet + sum(c.wcet for c in calls)
        if cost > deadline:
            raise ModelError(f"{where}: wcet {cost:g} (incl. server calls) exceeds deadline "
                             f"{deadline:g}; can never meet it")
        prio = td.get("priority", "auto")
        if prio != "auto":
            _prio(prio, where)
        pending.append(dict(name=tname, period=period, wcet=wcet, deadline=deadline,
                            offset=offset, priority=prio, index=i, calls=calls,
                            cpu=_cpu(td.get("cpu", cpu), where)))

    _assign_priorities(pending)
    tasks = tuple(Task(**p) for p in pending)
    names = {t.name for t in tasks}
    clash = names & {sv.name for sv in servers}
    if clash:
        raise ModelError(f"name(s) used for both a task and a server: {', '.join(sorted(clash))}")
    chains = _chains(doc.get("chains") or [], names)
    return System(name=name, tasks=tasks, cpu=cpu, duration_s=duration, arch=arch,
                  release_jitter=jitter, source=source, servers=servers, chains=chains)


def _prio(v, where: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 254:
        raise ModelError(f"{where}: priority must be an integer 1..254")
    return v


def _cpu(v, where: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= MAX_CPU:
        raise ModelError(f"{where}: cpu must be an integer 0..{MAX_CPU}")
    return v


def _servers(raw, default_cpu: int = 0) -> tuple[Server, ...]:
    if not isinstance(raw, list):
        raise ModelError("'servers' must be a list")
    if len(raw) > MAX_SERVERS:
        raise ModelError(f"at most {MAX_SERVERS} servers are supported")
    out, seen = [], set()
    for i, sd in enumerate(raw, 1):
        where = f"servers[{i - 1}]"
        if not isinstance(sd, dict):
            raise ModelError(f"{where}: must be a mapping")
        name = sd.get("name")
        if not isinstance(name, str) or not _NAME.match(name):
            raise ModelError(f"{where}: 'name' must be a C identifier (max 31 chars)")
        if name in seen:
            raise ModelError(f"{where}: duplicate server name {name!r}")
        seen.add(name)
        inherit = sd.get("inherit", True)
        if not isinstance(inherit, bool):
            raise ModelError(f"server '{name}': 'inherit' must be true or false")
        out.append(Server(name, _prio(sd.get("priority"), f"server '{name}'"), inherit, i,
                          _cpu(sd.get("cpu", default_cpu), f"server '{name}'")))
    return tuple(out)


def _calls(raw, where: str, servers: set[str]) -> tuple[Call, ...]:
    if not isinstance(raw, list):
        raise ModelError(f"{where}: 'calls' must be a list")
    if len(raw) > MAX_CALLS:
        raise ModelError(f"{where}: at most {MAX_CALLS} calls per task")
    out = []
    for cd in raw:
        if not isinstance(cd, dict) or cd.get("server") not in servers:
            raise ModelError(f"{where}: each call needs 'server' naming one of: "
                             f"{', '.join(sorted(servers)) or '(no servers defined)'}")
        out.append(Call(cd["server"], _num(cd, "wcet", f"{where} call to {cd['server']}")))
    return tuple(out)


def _chains(raw, tasks: set[str]) -> tuple[Chain, ...]:
    if not isinstance(raw, list):
        raise ModelError("'chains' must be a list")
    out = []
    for i, cd in enumerate(raw):
        where = f"chains[{i}]"
        if not isinstance(cd, dict):
            raise ModelError(f"{where}: must be a mapping")
        name = str(cd.get("name", f"chain{i + 1}"))
        seq = cd.get("tasks")
        if not isinstance(seq, list) or len(seq) < 2 or any(t not in tasks for t in seq):
            raise ModelError(f"chain '{name}': 'tasks' must list at least two task names")
        if len(set(seq)) != len(seq):
            raise ModelError(f"chain '{name}': a task appears twice")
        dl = _num(cd, "deadline", f"chain '{name}'") if "deadline" in cd else None
        out.append(Chain(name, tuple(seq), dl))
    return tuple(out)


def _assign_priorities(pending: list[dict]) -> None:
    """Deadline-monotonic assignment for tasks marked 'auto'.

    Explicit priorities are kept. Auto tasks get distinct priorities from
    AUTO_PRIO_TOP downward (shorter deadline -> higher), skipping values that
    are already taken explicitly.
    """
    taken = {p["priority"] for p in pending if p["priority"] != "auto"}
    auto = sorted((p for p in pending if p["priority"] == "auto"),
                  key=lambda p: (p["deadline"], p["period"], p["index"]))
    prio = AUTO_PRIO_TOP
    for p in auto:
        while prio in taken:
            prio -= 1
        if prio < AUTO_PRIO_FLOOR:
            raise ModelError("ran out of priorities for automatic assignment")
        p["priority"] = prio
        taken.add(prio)
        prio -= 1


def load(path: str | Path) -> System:
    path = Path(path)
    try:
        doc = yaml.safe_load(path.read_text())
    except yaml.YAMLError as e:
        raise ModelError(f"{path}: invalid YAML: {e}") from e
    return from_dict(doc, source=str(path))


def parse_scale(items: list[str] | None) -> dict[str, float]:
    """Parse ['lane_keep=1.2', ...] into {'lane_keep': 1.2}."""
    out = {}
    for item in items or []:
        name, sep, val = item.partition("=")
        try:
            f = float(val)
        except ValueError:
            f = -1
        if not sep or f <= 0:
            raise ModelError(f"bad --scale {item!r}; expected NAME=FACTOR, e.g. lane_keep=1.2")
        out[name] = f
    return out
