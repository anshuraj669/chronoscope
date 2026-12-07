# Chronoscope

**Prove a QNX 8.0 real-time design meets its deadlines — on the target, not just on paper.**

Engineers size real-time systems in spreadsheets: task, period, worst-case
execution time, deadline. The maths is done by hand, the code is written
separately, and nobody checks that the running system matches the plan.

Chronoscope closes that loop:

```
 tasks.yaml ──► analyze ──────────► generate ─────────► run on QNX ─────────► verify
 (tasks,        response-time       C program: one      tracelogger          every job rebuilt
  servers,      analysis: tick      SCHED_FIFO thread   kernel trace         from the trace and
  chains)       jitter, blocking,   per task, MsgSend   (.kev)               compared with the
                chains, headroom    servers, pulses                          prediction
```

Category: **Developer Tooling & Host Tools** (QNX Everywhere hackathon).

**New here? Start with the [codelab](docs/codelab.md)** (45 min, no hardware):
describe a quadcopter flight controller, run it on QNX 8.0, and catch a priority
inversion in the kernel trace. No QNX target at hand? The recorded traces in
[`examples/traces/`](examples/traces/) work offline, and `scripts/demo.sh` walks
through the whole story.

## Quick start

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'
source ~/qnx800/qnxsdp-env.sh          # or set QNX_SDP=/path/to/qnx800
K=~/qnxprojects/targets/qemu-qnx800-x86_64/local/ssh-ident   # mkqnximage known_hosts

# 1. analyse
chronoscope analyze examples/brake_by_wire.yaml

# 2. generate + compile the QNX program (qcc)
chronoscope build examples/brake_by_wire.yaml -o build/

# 3. run on a QNX target under tracelogger and verify
chronoscope run examples/brake_by_wire.yaml --host 192.168.122.193 --known-hosts $K --keep-warm

# fault injection: run lane_keep at several WCET scales around its predicted breaking point
chronoscope sweep examples/car_controller.yaml --task lane_keep --host 192.168.122.193 --known-hosts $K --keep-warm

# no QNX target? verify a recorded trace (examples/traces/)
chronoscope verify examples/brake_by_wire.yaml examples/traces/brake_by_wire.trace.txt.xz
```

Every `run`, `verify` and `sweep` writes `build/<name>.report.html` (a
self-contained page, below) and `build/<name>.report.json`.

Exit status: 0 = schedulable and the target agrees, 1 = not schedulable or the
target contradicts the analysis, 2 = error. Usable as a CI gate (see
[`.github/workflows/ci.yml`](.github/workflows/ci.yml), which gates on the
analysis and on the recorded traces).

## The report

One HTML file, no external assets, light and dark mode. For each task it shows
the predicted against the measured response time, then the task's **worst
job**: a bar that splits its response time by cause, and the thread-by-thread
timeline of that window, coloured from the task's point of view. Hover anything
for the numbers; `report.html#task=brake_ctrl` opens a given task.

With priority inheritance, brake_ctrl's worst job: it runs, waits (teal,
*blocking*) while the CAN-bus driver finishes telemetry's request at the
boosted priority, gets served (blue), and finishes at 3.02 ms against a
predicted 3.70 ms:

![Chronoscope report: priority inheritance](docs/img/report-priority-inheritance.png)

The same system with `_NTO_CHF_FIXED_PRIORITY`: while brake_ctrl waits for the
driver, stability, sensor_fusion, lane_keep and telemetry all run first (green,
*priority inversion*), and the job finishes at 11.09 ms against a 5 ms deadline:

![Chronoscope report: priority inversion](docs/img/report-priority-inversion.png)

## Example: a brake-by-wire controller sharing a CAN-bus driver

`examples/brake_by_wire.yaml`: five periodic tasks; three of them talk to a
single-threaded QNX server (`can_bus`, a `MsgReceive`/`MsgReply` loop).

```
$ chronoscope analyze examples/brake_by_wire.yaml
task             prio       T       C       D      B       R   slack  C headroom  verdict
brake_ctrl         60    5.00    0.70    5.00   2.00    3.70    1.30+     240.0%  ok
stability          59   10.00    1.20   10.00   2.00    4.90    5.10+     200.0%  ok
sensor_fusion      58   20.00    3.00   20.00   2.00    8.60   11.40+     192.0%  ok
lane_keep          57   25.00    4.00   25.00   2.00   14.50   10.50+     122.5%  ok
telemetry          56  100.00    7.00  100.00   0.00   29.80   70.20+     700.0%  ok

server can_bus: priority inheritance, ceiling 60; callers: brake_ctrl(0.2), sensor_fusion(0.5), telemetry(2)

chain             latency  budget  verdict
steering            43.10   60.00  ok   sensor_fusion -> lane_keep
SCHEDULABLE
```

`B` is blocking: telemetry's 2 ms bus transaction can be in progress when
brake_ctrl needs the bus. QNX makes the server inherit the priority of the
highest waiting client, so the wait is bounded by one call. The trace shows
it happening: the driver runs at telemetry's priority 56, brake_ctrl sends
and becomes SEND-blocked, and in the same microsecond the driver goes to 60:

```
15.295 THREAD :THREADY   pid:4599829 tid:2 priority:60    <- can_bus boosted
15.296 THREAD :THSEND    pid:4599829 tid:3 priority:60    <- brake_ctrl waits
```

Measured on QNX 8.0 (QEMU/KVM, `--keep-warm`):

```
task             jobs  R_pred   R_max   R_avg      C  C_obs hp_task  block   inv hp_sys  late miss  verdict
brake_ctrl        600    3.70    3.02    1.05   0.70   1.27    0.00   2.06  0.00   0.04  0.29    0  PASS
stability         300    4.90    4.23    2.24   1.20   1.59    1.26   1.68  0.00   0.05  0.26    0  PASS
sensor_fusion     150    8.60    8.64    6.19   3.00   4.52    3.27   1.68  0.00   0.06  0.26    0  PASS
lane_keep         120   14.50   14.98    8.23   4.00   4.92    9.85   0.00  0.00   0.08  0.23    0  PASS
telemetry          30   29.80   39.13   31.06   7.00   8.72   30.06   0.00  0.00   0.18  0.23    0  OVERRUN
steering chain: 120 samples, worst 26.89 ms (bound 43.10, budget 60)  PASS
```

### …and with priority inheritance switched off

`examples/brake_by_wire_fixed_prio.yaml` is the same system with the driver's
channel created with `_NTO_CHF_FIXED_PRIORITY`. The analysis names the
problem before anything runs:

```
server can_bus: FIXED priority 30 (_NTO_CHF_FIXED_PRIORITY); callers: ...
  PRIORITY INVERSION: while 'brake_ctrl' (prio 60) waits for a fixed-priority server,
  stability, sensor_fusion, lane_keep, telemetry can run first
NOT SCHEDULABLE
```

and the target confirms it: brake_ctrl misses 180 of 600 deadlines, and the
trace attributes up to 9.3 ms per job to *lower-priority* tasks running
while brake_ctrl waited for the bus:

```
brake_ctrl        600       -   11.09    4.22   0.70   1.12    0.00   1.66  9.34   0.03  1.00  180  MISS-CONFIRMED
  - PRIORITY INVERSION: 'brake_ctrl' waited up to 9.34 ms for a server while lower-priority threads ran.
RESULT: NOT SCHEDULABLE - the target missed deadlines as the analysis predicted
```

### Fault injection: is the predicted breaking point real?

`C headroom` says how far a task's WCET can grow before *any* task misses.
`sweep` checks it on the target:

```
$ chronoscope sweep examples/car_controller.yaml --task lane_keep --host ... --keep-warm
'lane_keep': analysis predicts the first deadline miss when its WCET is scaled beyond 1.200x (4 -> 4.800 ms)

  scale  predicted                       observed misses
  1.000  ok                              none
  1.080  ok                              none
  1.176  ok                              adaptive_cruise:2   <- platform overrun (jobs ran longer than modelled)
  1.224  miss: adaptive_cruise           adaptive_cruise:10
  1.380  miss: adaptive_cruise           adaptive_cruise:12, telemetry:2
```

## Verify your own code

The generated program is for checking a design before any code exists. To check
*your* QNX code against the same budget, generate an instrumentation header and
put four calls into your task loops:

```bash
chronoscope header examples/instrumented/flight.yaml -o build/flight     # -> chrono_flight.h
```

```c
#define CHRONO_IMPLEMENTATION          /* in exactly one .c file */
#include "chrono_flight.h"

static void *attitude_main(void *arg) {
    chrono_task_t t;
    chrono_task_start(&t, CHRONO_TASK_attitude_ctrl);   /* priority, CPU, release timer */
    while (chrono_next_job(&t) >= 0) {
        ... your control code ...
        chrono_job_end(&t);
    }
    return NULL;
}
int main(int argc, char **argv) { chrono_init(&argc, argv); /* start your threads */ }
```

Server threads use `chrono_server_start()` (it creates the channel with or without
priority inheritance, as the YAML says) and bracket each request with
`chrono_serve_begin/end(server, chrono_client_of(&info))`; clients bracket
`MsgSend()` with `chrono_call_begin/end()`. Then build, run and verify in one step:

```
$ chronoscope run examples/instrumented/flight.yaml --source examples/instrumented/flight.c --host ... --keep-warm
task             jobs  R_pred   R_max   R_avg      C  C_obs hp_task  block   inv hp_sys  late miss  verdict
attitude_ctrl     600    4.00    0.89    0.63   1.00   0.42    0.00   0.00  0.00   0.03  0.48    0  PASS
position_ctrl     150    9.00    2.34    1.46   4.00   1.62    0.42   0.00  0.00   0.04  0.48    0  PASS
telemetry          60   14.00    3.54    3.01   6.00   2.08    1.05   0.00  0.00   0.02  0.46    0  PASS
setpoint chain: 599 samples, worst 20.89 ms (bound 33.00, budget 40)  PASS
  - Measured execution stayed within every WCET budget (worst job: attitude_ctrl 42%, position_ctrl 41%, telemetry 35%).
```

[`examples/instrumented/flight.c`](examples/instrumented/flight.c) is a small
hand-written flight controller (IMU over an SPI-bus server, complementary
filter and PIDs, a Kalman filter, CRC'd flash logging); the only
Chronoscope-specific lines in it are the `chrono_*` calls. When the code does not
fit its budget, the verdict is OVERRUN and the report suggests the WCET to put in
the YAML. `run --binary prog` runs an already-built program instead.

## Multicore

Pin tasks and servers to CPUs (partitioned scheduling); each CPU is analysed on
its own, and a call to a server on another CPU is a **remote call**:

```yaml
servers:
  - {name: can_bus, priority: 30, cpu: 1}
tasks:
  - {name: brake_ctrl, period: 5, wcet: 0.5, cpu: 0, calls: [{server: can_bus, wcet: 0.2}]}
  - {name: telemetry, period: 100, wcet: 5, cpu: 1, calls: [{server: can_bus, wcet: 2.0}]}
```

```
$ chronoscope analyze examples/multicore_brake_by_wire.yaml
task             cpu prio       T       C       D      B  remote       R   slack  C headroom  verdict
brake_ctrl         0   60    5.00    0.70    5.00   0.00    2.20    3.70    1.30+     260.0%  ok
stability          0   59   10.00    1.20   10.00   0.00    0.00    2.70    7.30+     420.8%  ok
sensor_fusion      1   58   20.00    3.00   20.00   2.00    0.00    6.40   13.60+     520.0%  ok
lane_keep          0   57   25.00    4.00   25.00   0.00    0.00    7.20   17.80+     335.0%  ok
telemetry          1   56  100.00    7.00  100.00   0.00    0.00   11.80   88.20+    1456.0%  ok
```

brake_ctrl's `remote` 2.2 ms is its own 0.2 ms call plus one 2 ms telemetry
request the driver may be finishing on CPU 1 (QNX boosts it across CPUs).
stability no longer shares a CPU with the boosted driver, so it loses its 2 ms
push-through blocking: its worst case drops from 4.90 ms (one CPU) to 2.70. On QEMU with two vCPUs every task stayed within its
prediction or was an explained OVERRUN, and the timeline shows both CPUs: brake_ctrl on
CPU 0, the driver serving it on CPU 1.

## Task-set format

```yaml
system:
  name: brake_by_wire    # C identifier; names the generated program
  cpu: 0                 # default CPU for tasks and servers
  duration_s: 3
  arch: x86_64           # or aarch64le (Raspberry Pi 5)
  release_jitter: auto   # ms; auto = target clock tick (measured from the trace)

servers:                 # optional: single-threaded QNX message-passing servers
  - name: can_bus
    priority: 30         # idle priority; serves at the caller's priority
    inherit: true        # false = _NTO_CHF_FIXED_PRIORITY
    cpu: 1               # optional; clients on other CPUs make remote calls

tasks:
  - name: brake_ctrl
    period: 5            # ms
    wcet: 0.5            # ms of the task's own work
    deadline: 5          # optional, defaults to period (must be <= period)
    priority: auto       # optional; auto = deadline-monotonic from 60 down
    offset: 0            # optional first release offset, ms
    cpu: 0               # optional: pin to a CPU (partitioned multicore)
    calls:               # optional: MsgSend()s per job, halfway through its work
      - {server: can_bus, wcet: 0.2}   # server-side work for this call

chains:                  # optional: cause-effect chains
  - name: steering       # a job reads its input when it starts, publishes when it ends
    tasks: [sensor_fusion, lane_keep]
    deadline: 60         # optional end-to-end budget
```

## The analysis

- **Response time** (fixed priority, per CPU):
  `w = C + B + Σ_hp ⌈(w + J)/T_j⌉·C_j`, `R = J + w`, where `C` includes the
  server work done for the task's calls.
- **Release jitter J** = one QNX clock tick: periodic timers fire on tick
  boundaries. Measured from the target when verifying.
- **Blocking B** (priority inheritance): one lower-priority call per server whose
  ceiling is at or above the task, including *push-through* blocking of tasks
  that never call the server.
- **Fixed-priority servers**: calls run at the server's priority; while a client
  waits, every task above that priority can run — reported as priority
  inversion and added to the client's interference.
- **Multicore** (partitioned): a remote call adds its own response time on the
  server's CPU (server work at the caller's priority, the server CPU's higher
  priorities and one lower-priority request in progress); on that CPU the call is
  extra interference. A task suspended on a remote call is modelled for the
  tasks below it as release jitter `R − C_local` (sound for self-suspension), and
  the whole system is iterated to a fixed point (holistic analysis).
- **Chains**: worst-case data age `Σ_all but last (T + R) + R_last` for unsynchronised
  periodic tasks.
- **Overload**: once a task can miss, tasks below it get *no bound* rather than
  a wrong number (its backlog carries over).
- **WCET headroom**: binary search on each task's WCET scale.

## How verification works

The generated program brackets every job, call and server request with user
trace events and records the release time, thread ids, the work calibration and
the target's `ClockPeriod()`. From the kernel trace Chronoscope rebuilds every
job and splits its response time by who held the CPU:

| part | meaning |
|---|---|
| `own` (`C_obs`) | the task's thread, or a server working on its request |
| `hp_task` | our higher-priority tasks, or a server working for them (modelled) |
| `block` | a server finishing a lower-priority task's request while it outranks us or we wait for it (modelled as `B`) |
| `inv` | a lower-priority thread ran while we waited for a server: **priority inversion** |
| `hp_sys` | other QNX threads at ≥ our priority — **not** in the model (kernel time reported separately) |
| `late` | CPU idle or a lower-priority thread ran before the job got going: release delay (tick, VM) |
| `remote` | waiting for a server on another CPU, which was running other modelled work (that CPU's timeline is used for the call) |

Verdicts:

- **PASS** — every job within the prediction
- **OVERRUN** — late jobs, but none lost time to anything the model lacks: the scheduler did exactly what the model says, jobs simply ran longer (or started later) than declared. The report suggests WCETs from the trace and says whether the set would still be schedulable with them.
- **FAIL** — late *and* delayed by something unmodelled (`hp_sys`, `inv`, blocking beyond `B`); findings say what
- **MISS-CONFIRMED / MISS-NOT-SEEN** — the analysis predicted a miss; did the target miss?
- **NO-BOUND** — a higher-priority task was predicted to miss, so no bound exists

Findings also flag tasks at priorities ≤ 21 (QNX system daemons), disturbed runs
(VM steal) and incomplete traces.

## QNX-specific technology used

| Where | What |
|---|---|
| generated C (`chronoscope/codegen.py`) | `ChannelCreate`/`ConnectAttach` + `SIGEV_PULSE_INIT` + `timer_create`/`timer_settime(TIMER_ABSTIME)` + `MsgReceivePulse` for periodic releases; servers as `MsgReceive`/`MsgReply` loops, clients `MsgSend`, `_NTO_CHF_FIXED_PRIORITY` to switch priority inheritance off; `ThreadCtl(_NTO_TCTL_RUNMASK)` CPU pinning; `SCHED_FIFO`; `TraceEvent(_NTO_TRACE_INSERTSUSEREVENT)`; `ClockCycles()`, `SYSPAGE_ENTRY(qtime)`, `ClockPeriod()` |
| `chronoscope/target.py` | `qcc -Vgcc_nto<arch>`; `tracelogger -w -k` on the target; `traceprinter` on the host |
| `chronoscope/trace.py` | QNX kernel events (`THRUNNING`, `USREVENT`, `DROPPED`) → per-CPU occupancy timelines |
| `chronoscope/analysis.py` | QNX message-passing priority inheritance (incl. push-through), fixed-priority channels, clock-tick release jitter |
| `chronoscope/verify.py` | per-job attribution: server work by client, blocking vs. inversion, procnto kernel time, system-daemon band |
| `chronoscope/html_report.py` | the same attribution drawn as a thread timeline of each task's worst job |

## Running on a VM or a laptop

A QEMU guest cannot see time the host steals from its virtual CPU, and a
laptop's CPU clocks down while the guest idles; the first job after an idle
period then runs up to 2× slower. `--keep-warm` adds a priority-1 spinner on the
task CPU so it never idles (any real priority preempts it). Remaining
disturbances show up as `OVERRUN`, not `FAIL`. Real hardware (e.g. a
Raspberry Pi 5, `arch: aarch64le`) gives tighter numbers.

See [docs/trace-feasibility.md](docs/trace-feasibility.md) for the measurements
behind these design decisions.

## Documentation

- [docs/codelab.md](docs/codelab.md): step-by-step tutorial
- [docs/trace-feasibility.md](docs/trace-feasibility.md): what the QNX kernel trace taught us
- [docs/demo-video.md](docs/demo-video.md) and `scripts/demo.sh`: the demo
- [docs/SUBMISSION.md](docs/SUBMISSION.md): project write-up

## Status

Working end to end on QNX 8.0 in QEMU (x86_64): analysis, code generation
(compiles warning-free for x86_64 and aarch64le), deployment, tracing, trace
parsing, verification, sweep, the HTML report, partitioned multicore and
instrumentation of your own code. 73 tests (`pytest`), including synthetic-trace
tests for blocking, push-through, priority inversion and remote calls, and
regression tests on the recorded QNX traces in `examples/traces/`.

### Roadmap

- [x] QNX message passing: servers with priority inheritance, blocking, inversion detection
- [x] end-to-end chain latency (analysis + measured)
- [x] measured WCET feedback
- [x] sensitivity sweep on the target
- [x] HTML report with a predicted-vs-measured timeline
- [x] CI gate on the analysis and on recorded traces
- [x] verify your own code (instrumentation header)
- [x] partitioned multicore with remote server calls
- [ ] multi-threaded servers and nested calls (server → server)
- [ ] run on Raspberry Pi 5 hardware

## License

Apache-2.0
