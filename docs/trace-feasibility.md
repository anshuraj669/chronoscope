# What the kernel trace taught us

Before building Chronoscope we checked the riskiest assumption: that a QNX 8.0
kernel trace can be captured on the target and turned into per-job response
times on the host. **Result: yes.** This page records what we measured and what
it changed in the design; items 7-13 come from running the full pipeline.

## Setup

- Target: QEMU x86_64 image built with `mkqnximage`
  (`--ssh-ident=~/.ssh/id_ed25519.pub` so `ssh root@<ip>` works).
- Target side: `tracelogger -w -s <seconds> -f <file>.kev` (shipped in the image).
- Host side: `traceprinter -f <file>.kev` (SDP host tools) → text → Python parser.

## What we learned

1. **No binary parser needed.** `traceprinter` output has everything: cycle
   timestamps (`TRACE_CYCLES_PER_SEC` in the header), `THRUNNING`/`THREADY`
   scheduling events, and our own user events
   (`TraceEvent(_NTO_TRACE_INSERTSUSEREVENT, code, d0, d1)`).
2. **QNX schedules exactly as modelled.** For a 3-task set (U = 0.6) the CPU
   time each task received on its CPU over 2 s was 391 / 405 / 393 ms against
   400 ms expected, with all other threads < 20 ms.
3. **Timer releases have one clock tick of jitter.** Release→ready latency
   was min 0.848 ms, mean 1.03 ms: periodic timers fire on the 1 ms tick.
   → Chronoscope's analysis includes release jitter `J` and the generated
   program records the target's real `ClockPeriod()` in the trace.
4. **Priorities ≤ 21 compete with the OS.** Tasks at priorities 10 and 20 were
   preempted by system daemons at 21 (io-sock, drivers). → the verifier reports
   unmodelled higher-priority interference, and examples use priorities ≥ 30.
5. **The kernel itself takes small slices** (procnto, prio 254: ~0.03 ms per
   job on average). → reported separately from other threads.
6. **A busy host corrupts wall-clock timings in QEMU.** With the host at load
   10–22 (a video encode using ~9 of 16 cores) worst-case responses were 2–3×
   the prediction even with tracing switched off. The guest cannot see time
   stolen from its virtual CPU.
   → generated tasks perform a *fixed amount of calibrated work* rather than
   spinning on CPU time, so stolen time shows up as a job running longer than
   its modelled work; the verifier subtracts that (and lateness beyond one
   tick) as *external*, reports NOISY instead of FAIL when that explains the
   excess, and warns when too many jobs were disturbed.

7. **Host CPU frequency scaling looks like stolen time.** Even on a quiet
   host (load < 1) the first jobs after an idle gap ran up to 2× their
   modelled time, with *no* guest event in between (not even the 1 ms clock
   interrupt): the whole vCPU was slow. The host uses the `powersave` governor
   (amd-pstate-epp); when the guest idles the core clocks down. A priority-1
   spinner that keeps the task CPU busy (`--keep-warm`) removed most of it
   (worst brake_ctrl response 2.94 → 2.30 ms; lane_keep FAIL → PASS).
8. **Subtracting stolen time is not enough.** A job stretched by an overrun
   lets *more* higher-priority releases into its window, so lower-priority
   tasks still exceeded the bound after the overrun was removed. Chronoscope
   now judges each late job by what delayed it: if nothing the model lacks
   (other QNX threads, priority inversion, excess blocking) took more than
   0.25 ms, the verdict is OVERRUN (inputs wrong), otherwise FAIL.
9. **Calibrate to the median, not the fastest run.** Fastest-of-15
   calibration made typical jobs 3.5 % longer than modelled; enough to push
   a task over an RTA "cliff" (one more higher-priority release in its
   window, +3 ms).
10. **QNX priority inheritance through message passing is visible in the
    trace.** A server working for a priority-56 client is raised to 60 in
    the same microsecond a priority-60 client becomes SEND-blocked on it
    (`THREADY ... priority:60` then `THSEND`). With `_NTO_CHF_FIXED_PRIORITY`
    the boost disappears and lower-priority tasks run while the client waits.
11. **Timer pulses queue.** When a task falls behind, QNX still delivers one
    pulse per timer expiry, so "pulse k = release k" holds even in overload.
    (Renumbering jobs from the clock produced jobs that "ended before their
    release".)
12. **tracelogger drops events when the traced CPU is overloaded** (it cannot
    flush its kernel buffers in time): an overload run lost 29 840 events and
    four fifths of the jobs. Chronoscope now allocates enough kernel buffers
    for the whole run (`tracelogger -k`) and reports `DROPPED` records.
13. **Response-time analysis is only valid while higher-priority tasks keep
    up.** In an overload sweep a task below an overloaded one measured 99 ms
    against a "bound" of 73 ms. Tasks below a task that can miss now get
    *no bound* instead of a wrong one.

14. **Priority inheritance works across CPUs, with a wake-up cost.** A
    client on CPU 0 sending to a server pinned to CPU 1 gets served there at
    its own priority; the trace shows ~0.1 ms between the send and the server
    running on CPU 1 (the inter-processor interrupt and the reschedule), during
    which CPU 1 still runs whatever was there. Below the 0.25 ms tolerance,
    but visible in the timeline.
15. **Real code is not the budget.** The hand-written flight controller used 35–42 %
    of its WCET budgets; growing one workload made it need 1.52 ms against a
    1 ms budget while every response time still met its (pessimistic)
    prediction. A PASS alone would have hidden that, so the result now says
    "over budget" whenever measured execution exceeds a declared WCET.

## Gotchas

- `ThreadCtl(_NTO_TCTL_RUNMASK, ...)` is per thread: pin every task thread.
- `ssh` inside a heredoc swallows the rest of the script; use `ssh -n`.
- `mkqnximage --run` stops any VM already running from the same directory
  (e.g. one started by the VS Code QNX Toolkit).
- QEMU networking needs `qemu-bridge-helper` setuid and `allow virbr0` in
  `/etc/qemu/bridge.conf`; `check-net` run as root calls `net.sh` without
  arguments, so run `net.sh <helper> /etc/qemu/bridge.conf nat` directly.
