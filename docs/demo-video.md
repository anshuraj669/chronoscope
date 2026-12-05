# Demo video: shot list (target 2:45, limit 3:00)

Record the terminal with `scripts/demo.sh` (press Enter between steps) and a
browser window for the reports. Set the terminal to ~100 columns, font 16 pt+.

```bash
HOST=$(cd ~/qnxprojects/targets/qemu-qnx800-x86_64 && ./mkqnximage-wrapper.sh --noprompt --getip | tail -1)
K=~/qnxprojects/targets/qemu-qnx800-x86_64/local/ssh-ident
HOST=$HOST K=$K scripts/demo.sh        # or without HOST: replays the recorded traces
```

Before recording: quiet host (no encodes running), VM booted, run the demo once
so the reports exist, close other browser tabs.

| time | screen | voice-over |
|---|---|---|
| 0:00–0:15 | README title, the pipeline diagram | "Real-time systems are sized in spreadsheets: period, worst-case time, deadline. Nobody checks the running system against the plan. Chronoscope does, on QNX 8." |
| 0:15–0:35 | step 1: the YAML | "A brake-by-wire controller: five periodic tasks. Three of them share a CAN-bus driver, a QNX message-passing server: MsgReceive, MsgReply." |
| 0:35–1:00 | step 2: `analyze` | "Chronoscope predicts every task's worst-case response time. It knows QNX: timers fire on the clock tick, so up to a millisecond of jitter. And the driver inherits the caller's priority, so brake control waits at most for one of telemetry's 2 ms bus transactions: blocking B, 3.7 ms worst case against a 5 ms deadline." |
| 1:00–1:25 | step 3: `run` output | "One command generates the C program, builds it with qcc, runs it on QNX under tracelogger and rebuilds all 1,200 jobs from the kernel trace. Every task within the prediction; brake control blocked 2.06 ms against a bound of 2." |
| 1:25–1:45 | step 4: report, brake_ctrl | "Here is brake control's worst job, thread by thread: it runs, waits in teal while the driver, boosted to priority 60, finishes telemetry's request, gets served, done at 3 ms." |
| 1:45–2:05 | step 5: diff + analysis | "Now one flag: the driver's channel gets _NTO_CHF_FIXED_PRIORITY, no inheritance. Before running anything, the analysis names the priority inversion and the tasks that cause it." |
| 2:05–2:25 | step 6 + 7: run, report | "On the target: 180 missed brake deadlines, up to 9 ms of inversion per job. In green: four lower-priority tasks running while the brake controller waits for the bus." |
| 2:25–2:40 | step 8: sweep (or the README sweep table) | "And fault injection: lane keeping may grow 20% before anything misses. Scaled on the target, the misses start just past that point." |
| 2:40–2:55 | GitHub: CI badge/run, docs/codelab.md | "It runs in CI on recorded traces, and there is a 45-minute codelab. Chronoscope: QNX timing, proven on the target." |

Tips: cut the waiting while `run` executes (~8 s each); zoom the browser to
110% for the report; hover one teal block to show the tooltip.
