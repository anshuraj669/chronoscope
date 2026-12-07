# Codelab: prove a QNX flight controller meets its deadlines

**Duration:** about 60 minutes · **Level:** intermediate · **You need:** Linux
host, QNX SDP 8.0, no hardware

You will describe a small quadcopter flight controller as periodic tasks,
let Chronoscope predict each task's worst-case response time, run it on QNX 8.0,
and check the prediction against the QNX kernel trace. Then you will add a
shared SPI-bus driver (a QNX message-passing server), see how QNX priority
inheritance keeps the controller safe, switch it off, and watch the trace catch
the priority inversion.

Every output in this codelab is real: recorded on QNX 8.0 in QEMU/KVM on a
laptop. Your numbers will differ a little.

**What you'll learn**

- how fixed-priority response-time analysis works, and what QNX adds to it (clock-tick
  release jitter, message-passing priority inheritance)
- how to generate, build and run a QNX real-time program from a description
- how to read a QNX kernel trace (`tracelogger`/`traceprinter`) job by job
- how to spot priority inversion, and how to test a design's safety margin with fault injection

---

## 1. Set up a QNX 8.0 target (15 min)

1. Install **QNX SDP 8.0** with the QNX Software Center (free non-commercial
   licence from [qnx.com](https://www.qnx.com/)). This codelab assumes
   `~/qnx800`.
2. Build and boot a QEMU image with your SSH key baked in:

   ```bash
   source ~/qnx800/qnxsdp-env.sh
   mkdir -p ~/qnxprojects/targets/qemu-qnx800-x86_64 && cd ~/qnxprojects/targets/qemu-qnx800-x86_64
   mkqnximage --type=qemu --arch=x86_64 --ssh-ident=$HOME/.ssh/id_ed25519.pub --run=-h &
   mkqnximage --getip            # e.g. 192.168.122.193
   ```

   > **Networking.** QEMU needs `qemu-bridge-helper` to be setuid and
   > `allow virbr0` in `/etc/qemu/bridge.conf`. If the bridge check fails when
   > run as root, call the SDP's `net.sh <helper> /etc/qemu/bridge.conf nat`
   > directly. If you use the VS Code QNX Toolkit, let it start the VM: a
   > second `mkqnximage --run` stops the running one.

3. Check you can log in:

   ```bash
   ssh -o UserKnownHostsFile=local/ssh-ident root@192.168.122.193 uname -a
   ```

## 2. Install Chronoscope (2 min)

```bash
git clone <this repository> chronoscope && cd chronoscope
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'
source .venv/bin/activate
export QNX_SDP=~/qnx800
HOST=192.168.122.193
K=~/qnxprojects/targets/qemu-qnx800-x86_64/local/ssh-ident
```

No target yet? Steps 4–6 also work offline on the recorded traces in
`examples/traces/` (`chronoscope verify ... examples/traces/drone.trace.txt.xz`).

## 3. Describe the controller and analyse it (5 min)

`examples/codelab/drone_1_tasks.yaml`:

```yaml
system:
  name: drone_tasks
  duration_s: 3

tasks:
  - name: attitude_ctrl    # stabilise roll/pitch/yaw
    period: 5              # ms
    wcet: 1                # worst-case execution time, ms
  - name: position_ctrl    # hold position, produce attitude setpoints
    period: 20
    wcet: 4
  - name: telemetry        # send state to the ground station
    period: 50
    wcet: 6
```

Deadlines default to the period, and priorities are assigned deadline-monotonically
(shortest deadline gets the highest priority), starting at 60.

```
$ chronoscope analyze examples/codelab/drone_1_tasks.yaml
Task set 'drone_tasks': 3 tasks on CPU 0
Utilization U = 0.520  (Liu-Layland bound for n=3: 0.780)
Release jitter J = 1 ms (assumed default QNX tick; measured on target when verifying)

task             prio       T       C       D       R   slack  C headroom  verdict
attitude_ctrl      60    5.00    1.00    5.00    2.00    3.00+     212.5%  ok
position_ctrl      59   20.00    4.00   20.00    7.00   13.00+     212.5%  ok
telemetry          58   50.00    6.00   50.00   14.00   36.00+     350.0%  ok

SCHEDULABLE
```

How `R` is computed: a task's worst case starts when every task is released at
the same instant (the *critical instant*). It then waits for one QNX clock tick
`J` (periodic timers fire on the 1 ms tick), runs its own `C`, and is preempted
by every higher-priority release in that window:

```
R = J + w,   w = C + Σ_higher ⌈(w + J) / T_j⌉ · C_j
telemetry:  w = 6 + ⌈(w+1)/5⌉·1 + ⌈(w+1)/20⌉·4  →  w = 13,  R = 14
```

**C headroom** is how far one task's WCET can grow before *any* task misses.

## 4. Run it on QNX and read the trace (5 min)

```bash
chronoscope run examples/codelab/drone_1_tasks.yaml --host $HOST --known-hosts $K --keep-warm
```

This generates `build/drone_tasks.c` (one `SCHED_FIFO` thread per task,
released by a QNX timer pulse), compiles it with `qcc`, copies it to the
target, runs it under `tracelogger`, fetches the trace, decodes it with
`traceprinter`, and rebuilds every job:

```
task             jobs  R_pred   R_max   R_avg      C  C_obs hp_task hp_sys  late miss  verdict
attitude_ctrl     600    2.00    3.01    1.96   1.00   2.11    0.00   0.02  0.91    0  OVERRUN
position_ctrl     150    7.00    9.36    7.37   4.00   6.28    3.14   0.04  0.91    0  OVERRUN
telemetry          60   14.00   18.55   12.30   6.00   8.09   10.00   0.08  0.91    0  OVERRUN

Findings:
  - Observed execution times exceed the model (WCET per job incl. server work):
    attitude_ctrl 1 -> 2.15, position_ctrl 4 -> 6.30, telemetry 6 -> 8.10 ms.
  - With the observed values the task set is still schedulable.

RESULT: OK (scheduling as modelled) - but jobs exceeded their declared WCET/jitter on this platform
```

Read it column by column:

- `R_max` is above `R_pred`, but `hp_sys` (other QNX threads) is ~0 and there is
  no priority inversion: QNX scheduled exactly as the model says.
- `C_obs` shows why: a 1 ms job sometimes took 2.1 ms. A virtual CPU on a
  laptop gets slowed down by the host now and then. That is the verdict
  **OVERRUN**: *your inputs were wrong for this platform*, not the scheduler.
- The report suggests measured WCETs and says the set would still be
  schedulable with them.

`--keep-warm` runs a priority-1 spinner so the CPU never idles; without it a
laptop clocks down between jobs and the first job after an idle gap runs up to
2× slower. On real hardware (`arch: aarch64le` for a Raspberry Pi 5) you will
see tighter numbers.

Open `build/drone_tasks.report.html` in a browser: every task's predicted against
measured response time, and its worst job drawn thread by thread.

## 5. Share a bus: QNX message passing and priority inheritance (8 min)

Both the attitude controller (IMU read) and telemetry (flash log) use the SPI
bus, owned by one driver: a single-threaded QNX server that loops on
`MsgReceive`/`MsgReply`. Clients call it with `MsgSend`.
`examples/codelab/drone_2_server.yaml`:

```yaml
servers:
  - name: spi_bus
    priority: 30

tasks:
  - name: attitude_ctrl
    period: 5
    wcet: 0.8
    calls:
      - {server: spi_bus, wcet: 0.2}    # read the IMU
  - name: position_ctrl
    period: 20
    wcet: 4
  - name: telemetry
    period: 50
    wcet: 4
    calls:
      - {server: spi_bus, wcet: 2}      # write a 2 ms log block to flash

chains:
  - name: setpoint                      # how old can attitude_ctrl's setpoint be?
    tasks: [position_ctrl, attitude_ctrl]
    deadline: 40
```

```
$ chronoscope analyze examples/codelab/drone_2_server.yaml
task             prio       T       C       D      B       R   slack  C headroom  verdict
attitude_ctrl      60    5.00    1.00    5.00   2.00    4.00    1.00+     125.0%  ok
position_ctrl      59   20.00    4.00   20.00   2.00    9.00   11.00+     212.5%  ok
telemetry          58   50.00    6.00   50.00   0.00   14.00   36.00+     525.0%  ok

server spi_bus: priority inheritance, ceiling 60; callers: attitude_ctrl(0.2), telemetry(2)

chain             latency  budget  verdict
setpoint            33.00   40.00  ok   position_ctrl -> attitude_ctrl
```

Two new things:

- **`B` = blocking.** If telemetry's 2 ms flash write is in progress when
  attitude_ctrl needs the bus, attitude_ctrl must wait for it. On QNX the
  server runs at the priority of the client it serves, and is *boosted* to the
  highest waiting client, so the wait is at most one call: B = 2 ms.
  position_ctrl never touches the bus but gets `B = 2` too: while the boosted
  driver runs at 60 on telemetry's behalf, it outranks position_ctrl
  (*push-through blocking*).
- **Chain latency.** attitude_ctrl uses the latest setpoint position_ctrl has
  published. The oldest it can be: position's period plus its response time
  (the next setpoint is that far away), plus attitude's response time:
  20 + 9 + 4 = 33 ms.

Run it:

```
$ chronoscope run examples/codelab/drone_2_server.yaml --host $HOST --known-hosts $K --keep-warm
task             jobs  R_pred   R_max   R_avg      C  C_obs hp_task  block   inv hp_sys  late miss  verdict
attitude_ctrl     600    4.00    3.36    1.52   1.00   1.87    0.00   1.53  0.00   0.03  0.49    0  PASS
position_ctrl     150    9.00    8.12    6.63   4.00   5.44    3.00   0.00  0.00   0.06  0.48    0  PASS
telemetry          60   14.00   17.34   11.53   6.00   7.81    9.12   0.00  0.00   0.07  0.47    0  OVERRUN

chain            samples  L_pred   L_max   L_avg  budget  verdict
setpoint             598   33.00   27.24   18.87   40.00  PASS   position_ctrl -> attitude_ctrl
```

attitude_ctrl was blocked for up to 1.53 ms (bound: 2) and never missed. In the
kernel trace you can watch QNX do it: the driver runs at telemetry's priority,
attitude_ctrl sends and becomes SEND-blocked, and in the same microsecond the
driver's priority goes to 60. In the HTML report pick **attitude_ctrl**:
teal = blocking, blue = its own work and the driver serving it.

## 6. Break it: switch priority inheritance off (5 min)

QNX lets a server opt out of priority inheritance with
`ChannelCreate(_NTO_CHF_FIXED_PRIORITY)`. In YAML that is `inherit: false`
(`examples/codelab/drone_3_no_inheritance.yaml`). Analyse first:

```
$ chronoscope analyze examples/codelab/drone_3_no_inheritance.yaml
attitude_ctrl      60    5.00    1.00    5.00   2.00       -       -          -  MISSES DEADLINE
position_ctrl      59   20.00    4.00   20.00   0.00       -       -          -  NO BOUND (higher-priority overload)
telemetry          58   50.00    6.00   50.00   0.00       -       -          -  NO BOUND (higher-priority overload)

server spi_bus: FIXED priority 30 (_NTO_CHF_FIXED_PRIORITY); callers: attitude_ctrl(0.2), telemetry(2)
  PRIORITY INVERSION: while 'attitude_ctrl' (prio 60) waits for a fixed-priority server,
  position_ctrl, telemetry can run first
NOT SCHEDULABLE
```

The driver now serves attitude_ctrl at priority 30, so while attitude_ctrl waits
for its IMU read, position_ctrl and telemetry (59, 58) run first. Confirm it on the target:

```
$ chronoscope run examples/codelab/drone_3_no_inheritance.yaml --host $HOST --known-hosts $K --keep-warm
task             jobs  R_pred   R_max   R_avg      C  C_obs hp_task  block   inv hp_sys  late miss  verdict
attitude_ctrl     600       -    8.46    3.40   1.00   1.56    0.00   1.10  6.59   0.04  0.72  152  MISS-CONFIRMED

Findings:
  - PRIORITY INVERSION: 'attitude_ctrl' waited up to 6.59 ms for a server while lower-priority threads ran.
RESULT: NOT SCHEDULABLE - the target missed deadlines as the analysis predicted
```

152 of 600 attitude updates were late, with up to 6.59 ms of inversion per job.
Open `build/drone_fixed.report.html` and pick attitude_ctrl: the green blocks are
position_ctrl and telemetry running while the attitude controller waits. Put
`inherit: true` back (QNX's default) and the problem is gone.

## 7. How much margin is there? Fault injection (5 min)

Step 5 said attitude_ctrl's WCET can grow by 125% (×2.25) before something
misses. `sweep` runs the real program with the task's work scaled around that point:

```
$ chronoscope sweep examples/codelab/drone_2_server.yaml --task attitude_ctrl --host $HOST --known-hosts $K --keep-warm
'attitude_ctrl': analysis predicts the first deadline miss when its WCET is scaled beyond 2.250x (0.8 -> 1.800 ms)

  scale  predicted                       observed misses
  1.000  ok                              none
  2.025  ok                              none
  2.205  ok                              none
  2.295  miss: attitude_ctrl             none                <- worst case not hit
  2.588  miss: attitude_ctrl             attitude_ctrl:1
```

The analysis is a *guarantee*: below 2.25× no miss is possible. Above it a
miss is possible but needs the worst alignment: telemetry's flash write in
progress *and* a late timer tick *and* every task released together. At 2.295×
the 3-second run never lined those up; at 2.588× it did. That is why you
analyse instead of only testing: a test only shows the cases it happened to hit.

## 8. Put it in CI (2 min)

`chronoscope` exits 0 only when the task set is schedulable and the target
agrees. `.github/workflows/ci.yml` in this repository runs the analysis on
every example and verifies the recorded traces, failing the build if a change
breaks a deadline, and uploads the HTML reports.

## 9. Bring your own code (8 min)

So far the program was generated. Now verify real code: `examples/instrumented/flight.c`
is a hand-written controller for the same task set (`flight.yaml`): an IMU burst
read through the SPI driver, a complementary filter, PID loops and a motor mixer,
a Kalman filter, and a CRC-checked flash log.

Generate the header for your task set:

```bash
chronoscope header examples/instrumented/flight.yaml -o build/flight
```

It holds the task table and a small runtime. Each task thread needs four calls:

```c
#define CHRONO_IMPLEMENTATION          // in one .c file only
#include "chrono_flight.h"

chrono_task_t t;
chrono_task_start(&t, CHRONO_TASK_attitude_ctrl);   // priority 60, CPU, 5 ms timer
while (chrono_next_job(&t) >= 0) {                  // waits for the next release
    ... your code ...
    chrono_job_end(&t);
}
```

The SPI server thread calls `chrono_server_start(CHRONO_SERVER_spi_bus)` for its
channel and brackets each request with `chrono_serve_begin/end`; clients bracket
`MsgSend()` with `chrono_call_begin/end`. Build it against the header, run it, verify:

```
$ chronoscope run examples/instrumented/flight.yaml --source examples/instrumented/flight.c --host $HOST --known-hosts $K --keep-warm
task             jobs  R_pred   R_max   R_avg      C  C_obs hp_task  block   inv hp_sys  late miss  verdict
attitude_ctrl     600    4.00    0.89    0.63   1.00   0.42    0.00   0.00  0.00   0.03  0.48    0  PASS
position_ctrl     150    9.00    2.34    1.46   4.00   1.62    0.42   0.00  0.00   0.04  0.48    0  PASS
telemetry          60   14.00    3.54    3.01   6.00   2.08    1.05   0.00  0.00   0.02  0.46    0  PASS

Findings:
  - Measured execution stayed within every WCET budget (worst job: attitude_ctrl 42%, position_ctrl 41%, telemetry 35%).
```

`C_obs` is now your code's measured execution time. Make the IMU burst bigger:
change `#define IMU_BURST 640` to `2400` in `flight.c` and run again:

```
attitude_ctrl     600    4.00    1.91    1.03   1.00   1.52    0.00   0.16  0.00   0.04  0.39    0  PASS
  - Observed execution times exceed the model (WCET per job incl. server work): attitude_ctrl 1 -> 1.55 ms.
  - With the observed values the task set is still schedulable.
RESULT: OK - every job within its predicted response time, but measured execution exceeded the declared WCET of attitude_ctrl; update the task set (see findings)
```

attitude_ctrl now needs 1.52 ms, more than its 1 ms budget. This run still met
every predicted response time (the analysis assumes the worst alignment, which
this run never hit), but the design's numbers are wrong. The report tells you
the `wcet` to put in the YAML (1.55) and that the system stays schedulable
with it.

## 10. Use both CPUs (5 min)

QNX 8 is built for multicore. Give tasks and servers a `cpu:`
(`examples/multicore_brake_by_wire.yaml` puts the CAN driver, sensor fusion and
telemetry on CPU 1, the control loops on CPU 0):

```
$ chronoscope analyze examples/multicore_brake_by_wire.yaml
task             cpu prio       T       C       D      B  remote       R   slack  C headroom  verdict
brake_ctrl         0   60    5.00    0.70    5.00   0.00    2.20    3.70    1.30+     260.0%  ok
stability          0   59   10.00    1.20   10.00   0.00    0.00    2.70    7.30+     420.8%  ok
sensor_fusion      1   58   20.00    3.00   20.00   2.00    0.00    6.40   13.60+     520.0%  ok
```

brake_ctrl's bus access is now a *remote call*: it waits on CPU 0 while the driver
serves it on CPU 1 at priority 60. `remote` = its own 0.2 ms plus one telemetry
request in progress (2 ms). stability no longer shares a CPU with the driver, so
its push-through blocking is gone: 2.70 ms instead of 4.90. Run it and open the
report: the timeline has a row group per CPU, and brake_ctrl's worst job shows
the driver working for it on CPU 1.

## What's next

- Change a `wcet` and see the headroom and the report change.
- Describe your own system: tasks, the servers they talk to, the chains you care about.
- Instrument your own QNX application with `chronoscope header` (step 9).
- Run on a Raspberry Pi 5 (`arch: aarch64le`) for real-hardware numbers.

**Recap:** you predicted response times with QNX-aware analysis, generated and
ran a real QNX program, rebuilt every job from the kernel trace, watched QNX
priority inheritance bound a shared-bus wait, caught priority inversion when it
was switched off, and probed the safety margin with fault injection.
