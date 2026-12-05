"""Verifier tests for message-passing servers and chains on synthetic traces.

Clock: 1,000,000 cycles/sec (1 ms = 1000 cycles). Release jitter 0.

    hi   idx 1  prio 60  T 10  wcet 1  calls bus 1   offset 1
    mid  idx 2  prio 50  T 20  wcet 2                offset 2
    lo   idx 3  prio 40  T 40  wcet 1  calls bus 2   offset 0
    bus  server 1, thread tid 9, base priority 10

Analysis with priority inheritance: B_hi = B_mid = 2 (lo's call; push-through
for mid), R = hi 4, mid 6, lo 7.
"""
from chronoscope import analysis, verify
from chronoscope.model import from_dict
from chronoscope.trace import parse_text

PID = 500
TID = {"hi": 2, "mid": 3, "lo": 4, "bus": 9}
IDX = {"hi": 1, "mid": 2, "lo": 3}
PRIO = {"hi": 60, "mid": 50, "lo": 40}
T0 = 100_000


def model(inherit=True):
    return from_dict({
        "system": {"name": "t", "release_jitter": 0},
        "servers": [{"name": "bus", "priority": 10, "inherit": inherit}],
        "tasks": [
            {"name": "hi", "period": 10, "wcet": 1, "priority": 60, "offset": 1,
             "calls": [{"server": "bus", "wcet": 1}]},
            {"name": "mid", "period": 20, "wcet": 2, "priority": 50, "offset": 2},
            {"name": "lo", "period": 40, "wcet": 1, "priority": 40,
             "calls": [{"server": "bus", "wcet": 2}]},
        ],
        "chains": [{"name": "c", "tasks": ["lo", "hi"]}],
    })


def c(ms):
    return T0 + int(round(ms * 1000))


def run(t, who, prio):
    pid, tid = (1, 1) if who == "idle" else (PID, TID[who])
    return f"t:0x{t:x} CPU:00 THREAD          :THRUNNING          pid:{pid} tid:{tid} priority:{prio} policy:1"


def usr(t, code, d0=0, d1=0):
    return f"t:0x{t:x} CPU:00 USREVENT        :EVENT:{code}          , d0:0x{d0:08x} d1:0x{d1:08x}"


def header():
    L = ["TRACEPRINTER version 1.02", "  TRACE_CYCLES_PER_SEC:: 1000000", " -- KERNEL EVENTS -- "]
    t = 1000
    for name in ("hi", "mid", "lo"):
        L += [run(t, name, PRIO[name]), usr(t + 1, 997, IDX[name], TID[name])]
        t += 2
    L += [run(t, "bus", 10), usr(t + 1, 997, 101, TID["bus"])]
    L += [usr(t + 2, 999, 40, 3), usr(t + 3, 998, T0 >> 32, T0 & 0xffffffff), run(t + 4, "idle", 0)]
    return L


def start(name, ms, k=0): return usr(c(ms), IDX[name] * 10 + 1, k)
def end(name, ms, k=0): return usr(c(ms), IDX[name] * 10 + 2, k)
def call(name, ms, k=0): return usr(c(ms), IDX[name] * 10 + 3, k, 1)
def ret(name, ms, k=0): return usr(c(ms), IDX[name] * 10 + 4, k, 1)
def sbeg(client, ms): return usr(c(ms), 993, 1, IDX[client])
def send(client, ms): return usr(c(ms), 994, 1, IDX[client])


def trace_inherit():
    """lo is in its bus call when hi needs the bus; the bus is boosted to 60."""
    return "\n".join(header() + [
        run(c(0), "lo", 40), start("lo", 0.001), call("lo", 0.5),
        run(c(0.5), "bus", 40), sbeg("lo", 0.501),
        run(c(1), "hi", 60), start("hi", 1.001), call("hi", 1.5),
        run(c(1.5), "bus", 60), send("lo", 3.0), sbeg("hi", 3.001), send("hi", 4.0),
        run(c(4.0), "hi", 60), ret("hi", 4.001), end("hi", 4.5),
        run(c(4.5), "mid", 50), start("mid", 4.501), end("mid", 6.5),
        run(c(6.5), "lo", 40), ret("lo", 6.501), end("lo", 7.0),
        run(c(7.0), "idle", 0),
        # hi job 1 (released at 11) reads lo's output from job 0
        run(c(11), "hi", 60), start("hi", 11.001, k=1), end("hi", 13.0, k=1),
        run(c(13), "idle", 0), usr(c(20), 1),
    ])


def trace_fixed():
    """Same, but the bus keeps priority 10: mid runs while hi waits for it."""
    return "\n".join(header() + [
        run(c(0), "lo", 40), start("lo", 0.001), call("lo", 0.5),
        run(c(0.5), "bus", 10), sbeg("lo", 0.501),
        run(c(1), "hi", 60), start("hi", 1.001), call("hi", 1.5),
        run(c(1.5), "bus", 10),
        run(c(2.0), "mid", 50), start("mid", 2.001), end("mid", 4.0),
        run(c(4.0), "bus", 10), send("lo", 5.5), sbeg("hi", 5.501), send("hi", 6.5),
        run(c(6.5), "hi", 60), ret("hi", 6.501), end("hi", 7.0),
        run(c(7.0), "lo", 40), ret("lo", 7.001), end("lo", 7.5),
        run(c(7.5), "idle", 0), usr(c(12), 1),
    ])


def check(text, inherit=True):
    return verify.verify(analysis.analyze(model(inherit)), parse_text(text))


def test_server_thread_mapped():
    tr = parse_text(trace_inherit())
    assert tr.task_threads[101] == (PID, TID["bus"])


def test_priority_inheritance_blocking_is_modelled():
    a = analysis.analyze(model())
    assert [r.response for r in a.results] == [4, 6, 7]
    r = check(trace_inherit())
    hi, mid, lo = r.tasks
    assert abs(hi.max_response - 3.5) < 0.01
    assert abs(hi.max_blocked - 1.5) < 0.01         # bus finishing lo's call at prio 60
    assert abs(hi.max_own - 2.0) < 0.01             # own 1 + bus serving hi 1
    assert abs(mid.max_blocked - 1.0) < 0.01        # push-through blocking
    assert abs(mid.max_hp_task - 1.5) < 0.01        # bus serving hi + hi itself
    assert abs(lo.max_own - 3.0) < 0.01             # own 1 + its call 2 (part boosted)
    assert all(t.max_inversion == 0 for t in r.tasks)
    assert [t.verdict for t in r.tasks] == ["PASS", "PASS", "PASS"]
    assert r.ok and not any("INVERSION" in f for f in r.findings())


def test_inversion_detected_and_fails_inherit_model():
    r = check(trace_fixed())                        # judged against the PI model
    hi = r.tasks[0]
    assert abs(hi.max_response - 6.0) < 0.01        # > R_pred 4
    assert abs(hi.max_inversion - 2.0) < 0.01       # mid ran while hi waited
    assert hi.verdict == "FAIL"
    assert any("PRIORITY INVERSION: 'hi'" in f for f in r.findings())
    assert not r.ok


def test_fixed_priority_model_predicts_the_inversion():
    a = analysis.analyze(model(inherit=False))
    hi = a.results[0]
    assert hi.inversion == ("mid", "lo") and hi.response == 9   # 2 + B 2 + mid 2 + lo 3
    r = check(trace_fixed(), inherit=False)
    assert r.tasks[0].verdict == "PASS"             # 6 <= 9: bounded as predicted


def test_chain_latency_measured():
    r = check(trace_inherit())
    ch = r.chains[0]
    # hi job 0 starts at 1.0, before lo's job 0 finished (7.0): no data yet.
    # hi job 1 starts at 11 and uses lo job 0 (released at 0): L = 13 - 0.
    assert len(ch.samples) == 1 and abs(ch.samples[0] - 13.0) < 0.01
    assert abs(ch.predicted_ms - 51.0) < 0.01      # T_lo 40 + R_lo 7 + R_hi 4
    assert ch.verdict == "PASS"


def test_backlog_not_counted_twice():
    # hi job 0 runs 1..12 (overrun), job 1 released at 11 finishes at 13
    text = "\n".join(header() + [
        run(c(1), "hi", 60), start("hi", 1.001), end("hi", 12.0),
        start("hi", 12.001, k=1), end("hi", 13.0, k=1),
        run(c(13), "idle", 0), usr(c(20), 1),
    ])
    hi = check(text).tasks[0]
    j1 = hi.jobs[1]
    assert abs(j1.response_ms - 2.0) < 0.01
    assert abs(j1.backlog_ms - 1.0) < 0.01
    assert abs(j1.own_ms - 1.0) < 0.01 and j1.late_ms == 0.0


def test_collapsed_timer_expiries_count_as_misses():
    # hi has jobs 0 and 2 only: release 1 collapsed into the next pulse
    text = "\n".join(header() + [
        run(c(1), "hi", 60), start("hi", 1.001), end("hi", 3.0),
        run(c(21), "hi", 60), start("hi", 21.001, k=2), end("hi", 23.0, k=2),
        run(c(23), "idle", 0), usr(c(30), 1),
    ])
    hi = check(text).tasks[0]
    assert [j.k for j in hi.jobs] == [0, 2]
    assert hi.skipped == 1 and hi.misses == 1
