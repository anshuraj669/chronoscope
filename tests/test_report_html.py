"""HTML report data, and end-to-end verification of the recorded sample traces."""
import json
import re
from pathlib import Path

from chronoscope import analysis, html_report, verify
from chronoscope.cli import main
from chronoscope.trace import parse_file, parse_text

from test_servers_verify import check, model, trace_inherit

ROOT = Path(__file__).resolve().parent.parent
TRACES = ROOT / "examples" / "traces"


def payload(page: str) -> dict:
    m = re.search(r'<script type="application/json" id="data">(.*?)</script>', page, re.S)
    return json.loads(m.group(1))


def test_report_data_explains_every_worst_job():
    a = analysis.analyze(model())
    r = verify.verify(a, parse_text(trace_inherit()))
    d = html_report.build_data(a, r)
    assert d["result"]["status"] == "good"
    assert d["rows"][:4] == ["hi", "mid", "lo", "bus"]
    for t in d["tasks"]:
        g = d["gantt"][t["name"]]
        # the categories add up to the response time (minus own backlog)
        assert abs(sum(g["sums"].values()) + g["backlog"] - g["end"]) < 1e-3, t["name"]
    hi = d["gantt"]["hi"]
    assert abs(hi["sums"]["blocked"] - 1.5) < 1e-3
    # the bus row carries who it was serving
    whos = {s[4] for s in hi["segs"] if d["rows"][s[0]] == "bus"}
    assert "bus serving lo" in whos and "bus serving hi" in whos
    assert d["focus"] is not None


def test_render_is_self_contained():
    a = analysis.analyze(model())
    r = check(trace_inherit())
    page = html_report.render(a, r)
    assert page.startswith("<!DOCTYPE html>")
    assert "http" not in re.sub(r'http://www\.w3\.org/[^"\']*', "", page)   # no external assets
    assert payload(page)["system"] == "t"


def test_xz_trace_parses():
    tr = parse_file(TRACES / "brake_by_wire.trace.txt.xz")
    assert tr.release0 is not None and tr.clock_period_ms == 1.0


def test_recorded_priority_inheritance_run(tmp_path):
    rc = main(["verify", str(ROOT / "examples" / "brake_by_wire.yaml"),
               str(TRACES / "brake_by_wire.trace.txt.xz"), "-o", str(tmp_path)])
    assert rc == 0
    rep = json.loads((tmp_path / "brake_by_wire.report.json").read_text())
    brake = next(t for t in rep["tasks"] if t["name"] == "brake_ctrl")
    assert brake["verdict"] == "PASS" and brake["max_inversion_ms"] == 0
    assert brake["max_blocked_ms"] <= 2.0 * 1.05 + 0.25          # bounded by B
    assert (tmp_path / "brake_by_wire.report.html").exists()


def test_recorded_fixed_priority_run_shows_inversion(tmp_path):
    rc = main(["verify", str(ROOT / "examples" / "brake_by_wire_fixed_prio.yaml"),
               str(TRACES / "brake_by_wire_fixed.trace.txt.xz"), "-o", str(tmp_path)])
    assert rc == 1
    rep = json.loads((tmp_path / "brake_by_wire_fixed.report.json").read_text())
    brake = next(t for t in rep["tasks"] if t["name"] == "brake_ctrl")
    assert brake["verdict"] == "MISS-CONFIRMED" and brake["misses"] > 100
    assert brake["max_inversion_ms"] > 5
    assert any(f.startswith("PRIORITY INVERSION: 'brake_ctrl'") for f in rep["findings"])
    assert rep["ok"]                      # the target agrees with the (negative) prediction


def test_recorded_chain_data_age_within_bound(tmp_path):
    # Regression: attitude_ctrl (T=5) keeps using position_ctrl's (T=20) last
    # setpoint until the next one arrives, so the data age includes the
    # producer's period. Measured 27.2 ms; the bound must cover it.
    rc = main(["verify", str(ROOT / "examples" / "codelab" / "drone_2_server.yaml"),
               str(TRACES / "drone.trace.txt.xz"), "-o", str(tmp_path)])
    assert rc == 0
    ch = json.loads((tmp_path / "drone.report.json").read_text())["chains"][0]
    assert ch["predicted_ms"] == 33.0                  # (20 + 9) + 4
    assert 20 < ch["max_latency_ms"] <= ch["predicted_ms"]
    assert ch["verdict"] == "PASS"


def test_recorded_multicore_run(tmp_path):
    rc = main(["verify", str(ROOT / "examples" / "multicore_brake_by_wire.yaml"),
               str(TRACES / "mc_brake_by_wire.trace.txt.xz"), "-o", str(tmp_path)])
    assert rc == 0
    rep = json.loads((tmp_path / "mc_brake_by_wire.report.json").read_text())
    brake = next(t for t in rep["tasks"] if t["name"] == "brake_ctrl")
    assert brake["cpu"] == 0 and brake["verdict"] == "PASS"
    assert brake["max_inversion_ms"] < 0.25
    page = (tmp_path / "mc_brake_by_wire.report.html").read_text()
    d = payload(page)
    assert d["multicore"] and d["cpus"] == [0, 1]
    assert "can_bus" in d["rows"] and d["row_cpu"][d["rows"].index("can_bus")] == 1


def test_recorded_instrumented_code_run(tmp_path):
    rc = main(["verify", str(ROOT / "examples" / "instrumented" / "flight.yaml"),
               str(TRACES / "flight.trace.txt.xz"), "-o", str(tmp_path)])
    assert rc == 0
    rep = json.loads((tmp_path / "flight.report.json").read_text())
    assert rep["calibration_units_per_us"] is None           # not a generated program
    assert all(t["verdict"] == "PASS" for t in rep["tasks"])
    assert any(f.startswith("Measured execution stayed within every WCET budget") for f in rep["findings"])
