"""Human-readable and JSON renderings of analyses and verification reports."""
from __future__ import annotations

import json

from .analysis import Analysis, liu_layland_bound
from .verify import Report


def _f(x, w=8, p=2):
    return f"{'-':>{w}}" if x is None else f"{x:>{w}.{p}f}"


def analysis_text(a: Analysis, sens: dict[str, float] | None = None) -> str:
    s = a.system
    n = len(s.tasks)
    src = "configured" if s.release_jitter is not None else "assumed default QNX tick; measured on target when verifying"
    srv = bool(s.servers)
    mc = s.multicore
    rem = any(r.remote for r in a.results)
    lines = [
        f"Task set '{s.name}': {n} tasks"
        + (f", {len(s.servers)} server{'s' if len(s.servers) > 1 else ''}" if srv else "")
        + (f" on CPUs {', '.join(map(str, s.cpus))} (partitioned)" if mc else f" on CPU {s.cpu}"),
        f"Utilization U = {s.utilization:.3f}  (Liu-Layland bound for n={n}: {liu_layland_bound(n):.3f})",
        f"Release jitter J = {a.jitter:g} ms ({src})",
        "",
        f"{'task':16}" + (f"{'cpu':>4}" if mc else "") + f"{'prio':>5}{'T':>8}{'C':>8}{'D':>8}"
        + (f"{'B':>7}" if srv else "") + (f"{'remote':>8}" if rem else "")
        + f"{'R':>8}{'slack':>8}" + (f"{'C headroom':>12}" if sens else "") + "  verdict",
    ]
    for r in a.results:
        t = r.task
        row = (f"{t.name:16}" + (f"{t.cpu:>4}" if mc else "")
               + f"{t.priority:>5}{_f(t.period)}{_f(t.cost)}{_f(t.deadline)}")
        if srv:
            row += _f(r.blocking, 7)
        if rem:
            row += _f(r.remote) if r.remote or r.response is not None else f"{'-':>8}"
        row += f"{_f(r.response)}{_f(r.slack)}"
        if sens:
            k = sens[t.name]
            row += (f"{'+' if k >= 1 else ''}{(k - 1) * 100:>10.1f}%" if k > 0 else f"{'-':>11}")
        row += "  " + ("ok" if r.schedulable else
                       "NO BOUND (higher-priority overload)" if r.unbounded else "MISSES DEADLINE")
        lines.append(row)
    if srv:
        lines.append("")
        lines += _server_lines(a)
    if a.chains:
        lines.append("")
        lines.append(f"{'chain':16}{'latency':>9}{'budget':>8}  verdict")
        for c in a.chains:
            lines.append(f"{c.chain.name:16}{_f(c.latency, 9)}{_f(c.chain.deadline)}  "
                         + ("ok" if c.ok else "OVER BUDGET") + "   " + " -> ".join(c.chain.tasks))
    lines.append("")
    lines.append("SCHEDULABLE" if a.schedulable else "NOT SCHEDULABLE")
    if srv:
        lines.append("C includes the server work done for the task's calls; "
                     "B = worst blocking by lower-priority tasks holding a server.")
    if rem:
        lines.append("remote = worst time waiting for servers on other CPUs (included in R; the "
                     "client's CPU is free meanwhile).")
    if sens:
        lines.append("C headroom: how much that task's own WCET may grow before any task misses.")
    if a.chains:
        lines.append("Chain latency: worst-case age of the data at the end of the chain, from the "
                     "release of the first task's job.")
    lines.append("All times in ms.")
    return "\n".join(lines)


def _server_lines(a: Analysis) -> list[str]:
    from .analysis import ceilings
    s = a.system
    ceil = ceilings(s)
    out = []
    for sv in s.servers:
        callers = [f"{t.name}({'+'.join(f'{c.wcet:g}' for c in t.calls if c.server == sv.name)})"
                   for t in s.by_priority() if any(c.server == sv.name for c in t.calls)]
        mode = (f"priority inheritance, ceiling {ceil[sv.name]}" if sv.inherit
                else f"FIXED priority {sv.priority} (_NTO_CHF_FIXED_PRIORITY)")
        where = f" on CPU {sv.cpu}" if s.multicore else ""
        out.append(f"server {sv.name}{where}: {mode}; callers: {', '.join(callers) or 'none'}")
    for r in a.results:
        if r.inversion:
            out.append(f"  PRIORITY INVERSION: while '{r.task.name}' (prio {r.task.priority}) waits "
                       f"for a fixed-priority server, {', '.join(r.inversion)} can run first")
    return out


def analysis_json(a: Analysis, sens: dict[str, float] | None = None) -> dict:
    return {
        "system": a.system.name,
        "utilization": a.system.utilization,
        "release_jitter_ms": a.jitter,
        "schedulable": a.schedulable,
        "tasks": [
            {"name": r.task.name, "priority": r.task.priority, "period_ms": r.task.period,
             "wcet_ms": r.task.wcet, "cost_ms": r.task.cost, "deadline_ms": r.task.deadline,
             "calls": [{"server": c.server, "wcet_ms": c.wcet} for c in r.task.calls],
             "blocking_ms": r.blocking, "inversion_by": list(r.inversion),
             "cpu": r.task.cpu, "remote_ms": r.remote,
             "response_ms": r.response, "slack_ms": r.slack, "schedulable": r.schedulable,
             **({"wcet_headroom_factor": sens[r.task.name]} if sens else {})}
            for r in a.results
        ],
        "servers": [{"name": s.name, "priority": s.priority, "inherit": s.inherit}
                    for s in a.system.servers],
        "chains": [{"name": c.chain.name, "tasks": list(c.chain.tasks), "latency_ms": c.latency,
                    "deadline_ms": c.chain.deadline, "ok": c.ok} for c in a.chains],
    }


_VERDICT_HELP = {
    "PASS": "measured worst case within prediction",
    "OVERRUN": "late only because jobs ran longer / were released later than declared: "
               "scheduling was as modelled (see WCET suggestions)",
    "FAIL": "late AND delayed by something the model lacks (hp_sys, inv, block > B)",
    "MISS-CONFIRMED": "analysis predicted a deadline miss and the target missed",
    "MISS-NOT-SEEN": "analysis predicted a miss but none was observed (worst case not hit in this run)",
    "NO-DATA": "no jobs for this task found in the trace",
    "NO-BOUND": "a higher-priority task was predicted to miss, so no bound was predicted for this one",
}


def report_text(r: Report) -> str:
    srv = any(t.blocking_ms or t.max_blocked or t.max_inversion for t in r.tasks)
    mc = r.multicore
    lines = [f"Verification of '{r.system_name}'"
             + (f"  (scaled: {', '.join(f'{k}x{v:g}' for k, v in r.scale.items())})" if r.scale else "")]
    lines.append(f"analysis: {'schedulable' if r.schedulable_predicted else 'NOT schedulable'}"
                 f" with release jitter {r.jitter_ms:g} ms"
                 + (f" (target clock period {r.clock_period_ms:g} ms)" if r.clock_period_ms else "")
                 + (f";  work calibration {r.calibration:.1f} units/us" if r.calibration else ""))
    lines.append("")
    lines.append(f"{'task':16}" + (f"{'cpu':>4}" if mc else "")
                 + f"{'jobs':>5}{'R_pred':>8}{'R_max':>8}{'R_avg':>8}{'C':>7}{'C_obs':>7}"
                 f"{'hp_task':>8}" + (f"{'block':>7}{'inv':>6}" if srv else "")
                 + (f"{'remote':>7}" if mc else "")
                 + f"{'hp_sys':>7}{'late':>6}{'miss':>5}  verdict")
    for t in r.tasks:
        lines.append(f"{t.name:16}" + (f"{t.cpu:>4}" if mc else "")
                     + f"{t.n:>5}{_f(t.predicted_ms)}{_f(t.max_response)}{_f(t.avg_response)}"
                     f"{_f(t.wcet_ms, 7)}{_f(t.max_own, 7)}{_f(t.max_hp_task)}"
                     + (f"{_f(t.max_blocked, 7)}{_f(t.max_inversion, 6)}" if srv else "")
                     + (_f(t.max_remote, 7) if mc else "")
                     + f"{_f(t.max_hp_sys, 7)}{_f(t.max_late, 6)}"
                     f"{t.misses:>5}  {t.verdict}")
    if r.chains:
        lines.append("")
        lines.append(f"{'chain':16}{'samples':>8}{'L_pred':>8}{'L_max':>8}{'L_avg':>8}"
                     f"{'budget':>8}  verdict")
        for c in r.chains:
            lines.append(f"{c.chain.name:16}{len(c.samples):>8}{_f(c.predicted_ms)}{_f(c.max_latency)}"
                         f"{_f(c.avg_latency)}{_f(c.chain.deadline)}  {c.verdict}"
                         f"   {' -> '.join(c.chain.tasks)}")
    lines.append("")
    used = []
    for v in [t.verdict for t in r.tasks] + [c.verdict for c in r.chains]:
        if v not in used:
            used.append(v)
    for v in used:
        lines.append(f"  {v:15} {_VERDICT_HELP[v]}")
    lines.append("")
    lines.append("R_pred = response-time analysis; R_max/R_avg = measured (end - release);")
    lines.append("C = modelled execution per job, C_obs = worst measured (own thread + server work for it);")
    lines.append("hp_task = worst preemption by our higher-priority tasks (modelled);")
    if srv:
        lines.append("block = worst wait for a server busy with a lower-priority call (modelled as B);")
        lines.append("inv = worst time lower-priority threads ran while we waited for a server (priority inversion);")
    if mc:
        lines.append("remote = worst wait for a server on another CPU, spent on other modelled work there;")
    lines.append("hp_sys = worst preemption by other QNX threads at >= our priority (not modelled);")
    lines.append("late = worst release delay (timer tick, VM; J is modelled).")
    if r.chains:
        lines.append("L = chain latency: end of the last job minus release of the job whose data it used.")
    lines.append("All times in ms.")
    findings = r.findings()
    if findings:
        lines.append("")
        lines.append("Findings:")
        lines += [f"  - {f}" for f in findings]
    lines.append("")
    over = any(t.verdict == "OVERRUN" for t in r.tasks + r.chains)
    if not r.ok:
        res = "MISMATCH - the target does not match the analysis"
    elif not r.schedulable_predicted:
        seen = any(t.verdict == "MISS-CONFIRMED" for t in r.tasks + r.chains)
        res = ("NOT SCHEDULABLE - " + ("the target missed deadlines as the analysis predicted"
                                       if seen else "predicted; this run did not hit the worst case"))
    elif over:
        res = ("OK (scheduling as modelled) - but jobs exceeded their declared WCET/jitter "
               "on this platform; see findings")
    elif r.wcet_suggestions():
        res = ("OK - every job within its predicted response time, but measured execution "
               "exceeded the declared WCET of " + ", ".join(r.wcet_suggestions())
               + "; update the task set (see findings)")
    else:
        res = "OK - the target behaves as the analysis predicts"
    lines.append("RESULT: " + res)
    return "\n".join(lines)


def report_json(r: Report) -> dict:
    return {
        "system": r.system_name,
        "scale": r.scale,
        "schedulable_predicted": r.schedulable_predicted,
        "ok": r.ok,
        "calibration_units_per_us": r.calibration,
        "release_jitter_ms": r.jitter_ms,
        "clock_period_ms": r.clock_period_ms,
        "noisy_job_ratio": r.noisy_job_ratio,
        "dropped_events": r.dropped_events,
        "findings": r.findings(),
        "wcet_suggestions_ms": r.wcet_suggestions(),
        "tasks": [
            {"name": t.name, "priority": t.priority, "period_ms": t.period_ms, "wcet_ms": t.wcet_ms,
             "deadline_ms": t.deadline_ms, "predicted_ms": t.predicted_ms,
             "jobs": t.n, "late_jobs": len(t.late_jobs()),
             "max_response_ms": t.max_response, "avg_response_ms": t.avg_response,
             "max_own_ms": t.max_own, "p99_own_ms": t.own_quantile(0.99),
             "max_hp_task_ms": t.max_hp_task, "max_blocked_ms": t.max_blocked,
             "modelled_blocking_ms": t.blocking_ms, "max_inversion_ms": t.max_inversion,
             "max_hp_sys_ms": t.max_hp_sys, "max_late_ms": t.max_late, "cpu": t.cpu,
             "max_remote_ms": t.max_remote,
             "max_external_ms": t.max_external, "misses": t.misses, "verdict": t.verdict}
            for t in r.tasks
        ],
        "chains": [
            {"name": c.chain.name, "tasks": list(c.chain.tasks), "predicted_ms": c.predicted_ms,
             "max_latency_ms": c.max_latency,
             "avg_latency_ms": c.avg_latency, "samples": len(c.samples),
             "deadline_ms": c.chain.deadline, "verdict": c.verdict}
            for c in r.chains
        ],
    }


def dumps(obj) -> str:
    return json.dumps(obj, indent=2) + "\n"
