"""Partitioned multicore verification, and the instrumentation header."""
import subprocess
from pathlib import Path

import pytest

from chronoscope import analysis, instrument, verify
from chronoscope.cli import main
from chronoscope.model import load
from chronoscope.trace import parse_text

from test_analysis import dual

ROOT = Path(__file__).resolve().parent.parent
SDP = Path.home() / "qnx800" / "qnxsdp-env.sh"
PID, T0 = 700, 100_000
TID = {"hi": 2, "x": 3, "lo0": 4, "bus": 9}


def c(ms):
    return T0 + int(round(ms * 1000))


def run(t, cpu, pid, tid, prio):
    return (f"t:0x{t:x} CPU:{cpu:02d} THREAD          :THRUNNING          "
            f"pid:{pid} tid:{tid} priority:{prio} policy:1")


def usr(t, cpu, code, d0=0, d1=0):
    return f"t:0x{t:x} CPU:{cpu:02d} USREVENT        :EVENT:{code}          , d0:0x{d0:08x} d1:0x{d1:08x}"


def dual_trace(lower_on_server_cpu=False):
    """hi (CPU0) runs 0..0.5, calls bus on CPU1, resumes 1.6..2.1.
    Meanwhile CPU0 runs lo0 (prio 40): normal, hi is suspended on a remote call.
    Optionally a prio-20 thread on CPU1 delays the bus by 0.5 ms: inversion."""
    L = ["TRACEPRINTER version 1.02", "  TRACE_CYCLES_PER_SEC:: 1000000", " -- KERNEL EVENTS -- ",
         run(1000, 0, PID, TID["hi"], 60), usr(1001, 0, 997, 1, TID["hi"]),
         run(1002, 0, PID, TID["lo0"], 40), usr(1003, 0, 997, 3, TID["lo0"]),
         run(1004, 1, PID, TID["x"], 50), usr(1005, 1, 997, 2, TID["x"]),
         run(1006, 1, PID, TID["bus"], 10), usr(1007, 1, 997, 101, TID["bus"]),
         usr(1008, 0, 999, 40, 3), usr(1009, 0, 998, T0 >> 32, T0 & 0xffffffff),
         run(1010, 0, 1, 1, 0), run(1011, 1, 1, 1, 0)]
    L += [run(c(0), 0, PID, TID["hi"], 60), usr(c(0.001), 0, 11, 0),
          usr(c(0.5), 0, 13, 0, 1), run(c(0.5), 0, PID, TID["lo0"], 40)]
    bus_from = 0.5
    if lower_on_server_cpu:
        L += [run(c(0.5), 1, 999, 1, 20)]
        bus_from = 1.0
    L += [run(c(bus_from), 1, PID, TID["bus"], 60), usr(c(bus_from + 0.001), 1, 993, 1, 1),
          usr(c(bus_from + 1.0), 1, 994, 1, 1), run(c(bus_from + 1.0), 1, 1, 1, 0)]
    back = bus_from + 1.1
    L += [run(c(back), 0, PID, TID["hi"], 60), usr(c(back + 0.001), 0, 14, 0, 1),
          usr(c(back + 0.5), 0, 12, 0), run(c(back + 0.5), 0, 1, 1, 0),
          usr(c(10), 0, 1), usr(c(10), 1, 1)]
    return "\n".join(L)


def hi_of(text):
    a = analysis.analyze(dual())
    r = verify.verify(a, parse_text(text))
    return next(t for t in r.tasks if t.name == "hi"), r


def test_remote_call_attributed_on_server_cpu():
    hi, r = hi_of(dual_trace())
    assert r.multicore
    j = hi.jobs[0]
    assert abs(j.response_ms - 2.1) < 0.01
    assert abs(j.own_ms - 2.0) < 0.01            # 0.5 + bus serving hi 1.0 + 0.5
    assert j.inversion_ms == 0                   # lo0 on CPU0 while hi waits remotely: fine
    assert abs(j.remote_ms - 0.1) < 0.01         # CPU1 idle before the reply reached CPU0
    assert hi.verdict == "PASS"


def test_inversion_on_the_server_cpu_detected():
    hi, r = hi_of(dual_trace(lower_on_server_cpu=True))
    assert abs(hi.jobs[0].inversion_ms - 0.5) < 0.01
    assert hi.verdict == "FAIL"                  # 2.6 > 2.35 and 0.5 ms unmodelled
    assert any("PRIORITY INVERSION: 'hi'" in f for f in r.findings())


def test_header_contents():
    s = load(ROOT / "examples" / "instrumented" / "flight.yaml")
    h = instrument.generate_header(s)
    assert "CHRONO_TASK_attitude_ctrl = 1," in h and "CHRONO_SERVER_spi_bus = 1," in h
    assert "#ifdef CHRONO_IMPLEMENTATION" in h
    assert instrument.header_name(s) == "chrono_flight.h"
    # task table: name, prio, cpu, period 5 ms, offset 0, deadline 5 ms, cost 1 ms
    assert '{ 1, "attitude_ctrl", 60, 0, 5000000ULL, 0ULL, 5000000ULL, 1000000ULL },' in h


@pytest.mark.skipif(not SDP.exists(), reason="QNX SDP not installed")
@pytest.mark.parametrize("arch", ["x86_64", "aarch64le"])
def test_instrumented_example_compiles(tmp_path, arch):
    s = load(ROOT / "examples" / "instrumented" / "flight.yaml")
    instrument.write_header(s, tmp_path)
    src = ROOT / "examples" / "instrumented" / "flight.c"
    cmd = (f"source {SDP} >/dev/null && qcc -Vgcc_nto{arch} -O2 -Wall -Werror -I {tmp_path} "
           f"-o {tmp_path}/flight {src} -lm")
    p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
    assert p.returncode == 0, p.stdout + p.stderr


def test_scale_rejected_for_own_code(tmp_path, capsys):
    rc = main(["run", str(ROOT / "examples" / "instrumented" / "flight.yaml"), "--host", "203.0.113.1",
               "--source", str(ROOT / "examples" / "instrumented" / "flight.c"),
               "--scale", "telemetry=2", "-o", str(tmp_path)])
    assert rc == 2 and "--scale" in capsys.readouterr().err
