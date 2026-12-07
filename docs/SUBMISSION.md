# Devpost submission draft

**Name:** Chronoscope
**Tagline:** Prove a QNX 8.0 real-time design meets its deadlines, on the target, not just on paper.
**Category:** Developer Tooling & Host Tools

## Inspiration

Real-time systems are designed with numbers: this task runs every 5 ms, takes
at most 0.8 ms, must finish within 5 ms. Those numbers live in spreadsheets and
in analysis tools that never see the running system; the code is written
separately, and the two drift apart. When a deadline is missed in the field,
nobody can say whether the design was wrong, the code was wrong, or the
platform did something unexpected. We wanted one tool that predicts, runs, and
checks: on QNX, using what QNX already gives you.

## What it does

From one YAML description of tasks, message-passing servers and cause-effect
chains, Chronoscope:

1. **analyses** it: fixed-priority response-time analysis that knows QNX:
   clock-tick release jitter, blocking under QNX's message-passing priority
   inheritance (including push-through blocking), priority inversion with
   `_NTO_CHF_FIXED_PRIORITY` channels, end-to-end data age of chains, and how
   far each task's WCET may grow (headroom);
2. **generates** a real QNX C program: one `SCHED_FIFO` thread per task released
   by timer pulses, servers as `MsgReceive`/`MsgReply` loops, clients calling
   them with `MsgSend`, every job instrumented with kernel-trace user events;
3. **builds** it with `qcc` (x86_64 and aarch64le), **runs** it on the target under
   `tracelogger`, and decodes the trace with `traceprinter`;
4. **verifies** every job from the kernel trace: it splits each response time into
   own work, higher-priority tasks, blocking, release delay, other QNX threads
   and priority inversion, and compares it with the prediction. Verdicts tell
   *why*: PASS, OVERRUN (the scheduler did what the model says, jobs simply ran
   longer than declared, with suggested WCETs), FAIL (something outside the model
   delayed it), MISS-CONFIRMED;
5. **reports** in the terminal, as JSON, and as a self-contained HTML page with
   each task's worst job drawn thread by thread;
6. **sweeps** a task's WCET on the target around the predicted breaking point
   (fault injection), and gates CI on the analysis and on recorded traces.
7. **verifies your own code**: `chronoscope header` generates a C header with
   the task table and a small runtime (release timers, priorities, CPU pinning,
   trace events); four calls per task loop and `run --source app.c` checks
   hand-written QNX code against the same budget and reports how much of each
   WCET it used;
8. **handles multicore**: tasks and servers pinned to CPUs, with remote calls to
   servers on other CPUs analysed holistically and traced on the server's CPU.

## How we built it

Python on the host (analysis, code generation, trace parsing, verification,
report), generated C on QNX 8.0. Developed against the QNX SDP 8.0 QEMU
target (`mkqnximage`, KVM, two vCPUs) with the QNX VS Code toolkit. 73 tests, including
synthetic kernel traces for blocking and inversion, and regression tests on
real traces recorded on QNX.

## Challenges we ran into

The hard part was making the measurements honest. Every one of these came from
reading real QNX kernel traces:

- **Timer releases are up to one clock tick late**, so the analysis models release jitter
  and the program records `ClockPeriod()` so the verifier uses the target's real tick.
- **Tasks at priority ≤ 21 compete with QNX system daemons**, and the verifier reports that.
- **A VM on a laptop slows down after idle** (the host clocks down) and steals time the guest
  cannot see. Jobs do a fixed, calibrated amount of work, so stolen time shows up
  as a longer job and is reported as OVERRUN, not as a scheduling failure;
  `--keep-warm` keeps the CPU out of idle.
- **`tracelogger` silently dropped ~30,000 events in an overload run**: we size its kernel
  buffers for the whole run and report `DROPPED` records.
- **Response-time analysis stops being valid below a task that misses**: such tasks now
  get "no bound" instead of a wrong number (a sweep caught 99 ms against a "bound" of 73).
- **Our first chain-latency formula was wrong.** A codelab run measured 27 ms against a
  bound of 18. The consumer keeps reusing old data for a full producer period. Fixed,
  and the trace that caught it is now a regression test.

## Accomplishments that we're proud of

- Watching QNX priority inheritance happen in the kernel trace: the CAN driver
  goes from priority 56 to 60 in the same microsecond the brake controller
  SEND-blocks on it, and the measured wait (2.06 ms) matches the analysis bound (2 ms).
- Flipping one channel flag and having the analysis predict, and the trace confirm,
  180 missed brake deadlines with up to 9.3 ms of priority inversion per job.
- A predicted breaking point (+20% WCET) that shows up on the target.

## What we learned

QNX gives you everything needed to check timing on the real system: a kernel
tracer with user events, cycle-accurate timestamps, message passing with
priority inheritance you can see in the trace. The difficult part is
attribution: saying *why* a job was late. A number alone doesn't tell you that.

## What's next

- Run on a Raspberry Pi 5 for real-hardware numbers (the generated code already
  compiles for aarch64le).
- Multi-threaded server pools and nested server calls.
- Global (non-partitioned) multicore scheduling.

## Built with

QNX SDP 8.0 · QNX Neutrino microkernel · qcc · tracelogger / traceprinter ·
mkqnximage (QEMU/KVM) · QNX VS Code toolkit · Python · C · GitHub Actions

## Links

- Repository: https://github.com/anshuraj669/chronoscope
- Codelab: `docs/codelab.md`
- Demo video: `<youtube url>`
