"""Verifier tests on a synthetic traceprinter transcript.

Clock: 1,000,000 cycles/sec, so 1 ms = 1000 cycles.
Task 'hi' (prio 30, T=10, C=2) and 'lo' (prio 10, T=20, C=5) on CPU 0.
Predicted R: hi = 2, lo = 2 + 5 = 7.
"""
from chronoscope import analysis, verify
from chronoscope.model import from_dict
from chronoscope.trace import parse_text

PID = 4242
HI, LO = 2, 3          # tids


def run(t, pid, tid, prio):
    return f"t:0x{t:x} CPU:00 THREAD          :THRUNNING          pid:{pid} tid:{tid} priority:{prio} policy:1"


def usr(t, code, d0=0, d1=0):
    return f"t:0x{t:x} CPU:00 USREVENT        :EVENT:{code}          , d0:0x{d0:08x} d1:0x{d1:08x}"


def idle(t):
    return run(t, 1, 1, 0)


def build_trace(hi_extra_ms=0.0, lo_starts_late_ms=0.0):
    """One 20 ms window starting at t0=100000: hi jobs at 0 and 10, lo job at 0."""
    t0 = 100_000
    ms = lambda x: int(round(x * 1000))
    L = ["TRACEPRINTER version 1.02", "  TRACE_CYCLES_PER_SEC:: 1000000", " -- KERNEL EVENTS -- "]
    # thread map + markers (emitted by the threads themselves)
    L += [run(1000, PID, HI, 30), usr(1001, 997, 1, HI),
          run(1002, PID, LO, 10), usr(1003, 997, 2, LO),
          run(1004, PID, 1, 31), usr(1005, 999, 20, 2), usr(1006, 996, 1234567),
          usr(1007, 998, t0 >> 32, t0 & 0xffffffff), idle(1008)]
    # hi job 0: runs 0 .. 2(+extra)
    hi_end = t0 + ms(2 + hi_extra_ms)
    L += [run(t0, PID, HI, 30), usr(t0 + 1, 11, 0), usr(hi_end - 1, 12, 0)]
    # lo job 0: may start late (CPU idle in between = timer latency)
    lo_start = hi_end + ms(lo_starts_late_ms)
    if lo_starts_late_ms:
        L += [idle(hi_end)]
    L += [run(lo_start, PID, LO, 10), usr(lo_start + 1, 21, 0)]
    lo_end = lo_start + ms(5)
    L += [usr(lo_end - 1, 22, 0), idle(lo_end)]
    # hi job 1 at t=10 ms
    L += [run(t0 + ms(10), PID, HI, 30), usr(t0 + ms(10) + 1, 11, 1),
          usr(t0 + ms(12) - 1, 12, 1), idle(t0 + ms(12))]
    L += [usr(t0 + ms(25), 1)]      # trailing event so the last segment closes
    return "\n".join(L)


SYSTEM = from_dict({"system": {"name": "t", "cpu": 0, "release_jitter": 0}, "tasks": [
    {"name": "hi", "period": 10, "wcet": 2, "priority": 30},
    {"name": "lo", "period": 20, "wcet": 5, "priority": 10}]})


def check(text):
    return verify.verify(analysis.analyze(SYSTEM), parse_text(text))


def test_parse_markers():
    tr = parse_text(build_trace())
    assert tr.cycles_per_sec == 1_000_000
    assert tr.release0 == 100_000
    assert tr.task_threads == {1: (PID, HI), 2: (PID, LO)}
    assert tr.calibration == 1234.567


def test_clean_run_passes():
    r = check(build_trace())
    hi, lo = r.tasks
    assert (hi.name, hi.n, lo.n) == ("hi", 2, 1)
    assert abs(hi.max_response - 2.0) < 0.01
    assert abs(lo.max_response - 7.0) < 0.01
    assert abs(lo.max_hp_task - 2.0) < 0.01        # preempted by hi for 2 ms
    assert lo.max_hp_sys == 0.0
    assert [t.verdict for t in r.tasks] == ["PASS", "PASS"]
    assert r.ok


def test_idle_gap_is_overrun_not_failure():
    r = check(build_trace(lo_starts_late_ms=3.0))   # lo R = 10 > predicted 7
    lo = r.tasks[1]
    assert abs(lo.max_response - 10.0) < 0.01
    assert abs(lo.max_external - 3.0) < 0.01
    assert lo.verdict == "OVERRUN"
    assert r.ok


def test_long_own_run_counts_as_external():
    # hi "ran" 4 ms instead of 2: invisible steal inside the guest
    r = check(build_trace(hi_extra_ms=2.0))
    hi, lo = r.tasks
    assert hi.max_response > 3.9
    assert hi.max_external > 1.8
    assert hi.verdict == "OVERRUN"
    # lo was delayed by hi's overrun: that delay is external for lo too
    assert lo.max_response > 8.9 and lo.max_external > 1.8
    assert lo.verdict == "OVERRUN"


def test_lower_priority_running_after_release_is_late_release():
    # hi's job 1 is released at t=10 ms but its thread only starts at 11 ms;
    # an unrelated low-priority thread ran in between.
    text = build_trace()
    t10, t11 = 100_000 + 10_000, 100_000 + 11_000
    text = text.replace(run(t10, PID, HI, 30), run(t10, 777, 1, 5) + "\n" + run(t11, PID, HI, 30))
    text = text.replace(usr(t10 + 1, 11, 1), usr(t11 + 1, 11, 1))
    r = check(text)
    hi = r.tasks[0]
    assert abs(hi.max_response - 2.0) < 0.01      # job 1 still ends at 12 ms -> R=2
    j1 = hi.jobs[1]
    assert abs(j1.late_ms - 1.0) < 0.01 and j1.hp_sys_ms == 0.0


def test_higher_priority_system_thread_is_reported_separately():
    text = build_trace()
    # an unrelated prio-50 thread steals 1 ms in the middle of lo's job
    lo_mid = 100_000 + 4_000
    lines = text.splitlines()
    i = next(n for n, l in enumerate(lines) if ":EVENT:21 " in l)
    lines[i + 1:i + 1] = [run(lo_mid, 999, 1, 50), run(lo_mid + 1000, PID, LO, 10)]
    r = check("\n".join(lines))
    lo = r.tasks[1]
    assert abs(lo.max_hp_sys - 1.0) < 0.01


def test_real_overrun_fails_when_model_is_scaled_wrong():
    # Same 4 ms hi job but we *claim* the model scaled hi by 2x: then 4 ms is
    # expected work, nothing is external, and lo must be judged against R=9.
    s2 = SYSTEM.scaled({"hi": 2.0})
    r = verify.verify(analysis.analyze(s2), parse_text(build_trace(hi_extra_ms=2.0)), {"hi": 2.0})
    hi, lo = r.tasks
    assert hi.max_external < 0.01
    assert hi.verdict == "PASS"
    assert lo.predicted_ms == 9.0


def test_lateness_within_one_tick_is_modelled_not_noise():
    # Model with J = 1 ms: lo starting 0.8 ms late is inside the jitter budget.
    s = from_dict({"system": {"name": "t", "cpu": 0, "release_jitter": 1}, "tasks": [
        {"name": "hi", "period": 10, "wcet": 2, "priority": 30},
        {"name": "lo", "period": 20, "wcet": 5, "priority": 10}]})
    r = verify.verify(analysis.analyze(s), parse_text(build_trace(lo_starts_late_ms=0.8)))
    lo = r.tasks[1]
    assert lo.predicted_ms == 8.0                 # 1 + 2 + 5
    assert lo.max_external < 0.01                 # 0.8 ms late is within J
    assert lo.verdict == "PASS"


def test_clock_period_from_trace_sets_jitter():
    text = build_trace().replace(usr(1006, 996, 1234567), usr(1006, 996, 1234567) + "\n" + usr(1006, 995, 1_000_000))
    tr = parse_text(text)
    assert tr.clock_period_ms == 1.0
    auto = from_dict({"system": {"name": "t"}, "tasks": [{"name": "hi", "period": 10, "wcet": 2}]})
    assert verify.analysis_for_trace(auto, tr).jitter == 1.0
    assert verify.analysis_for_trace(auto.with_jitter(0.0), tr).jitter == 0.0


def test_dropped_events_reported():
    text = build_trace() + "\nt:0x30000 CPU:00 CONTROL         :DROPPED            dropped_events = 42"
    tr = parse_text(text)
    assert tr.dropped == 42
    r = verify.verify(analysis.analyze(SYSTEM), tr)
    assert any("INCOMPLETE TRACE" in f and "42" in f for f in r.findings())
