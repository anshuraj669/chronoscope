import json
import subprocess
from pathlib import Path

import pytest

from chronoscope import codegen
from chronoscope.model import load

ROOT = Path(__file__).resolve().parent.parent
SDP = Path.home() / "qnx800" / "qnxsdp-env.sh"


def test_generated_c_contains_every_task(tmp_path):
    s = load(ROOT / "examples" / "car_controller.yaml")
    c = codegen.write(s, tmp_path)
    src = c.read_text()
    for t in s.tasks:
        assert f'.name = "{t.name}"' in src
        assert f".prio = {t.priority}," in src
    m = json.loads((tmp_path / "car_controller.manifest.json").read_text())
    assert [t["event_start"] for t in m["tasks"]] == [i * 10 + 1 for i in range(1, 7)]


def test_servers_and_calls_generated(tmp_path):
    s = load(ROOT / "examples" / "brake_by_wire.yaml")
    src = codegen.generate_c(s)
    assert '.name = "can_bus", .prio = 30, .inherit = 1' in src
    assert ".ncalls = 1, .calls = { { 1, 200000ULL } }" in src      # brake_ctrl -> can_bus 0.2 ms
    assert "MsgSend(" in src and "MsgReceive(" in src
    fixed = codegen.generate_c(load(ROOT / "examples" / "brake_by_wire_fixed_prio.yaml"))
    assert ".inherit = 0" in fixed and "_NTO_CHF_FIXED_PRIORITY" in fixed


EXAMPLES = sorted(str(p.relative_to(ROOT / "examples").with_suffix("")) for p in (ROOT / "examples").rglob("*.yaml"))


@pytest.mark.skipif(not SDP.exists(), reason="QNX SDP not installed")
@pytest.mark.parametrize("arch", ["x86_64", "aarch64le"])
@pytest.mark.parametrize("example", EXAMPLES)
def test_generated_c_compiles_with_qcc(tmp_path, arch, example):
    s = load(ROOT / "examples" / f"{example}.yaml")
    c = codegen.write(s, tmp_path)
    cmd = f"source {SDP} >/dev/null && qcc -Vgcc_nto{arch} -O2 -Wall -Werror -o prog {c.name}"
    p = subprocess.run(["bash", "-c", cmd], cwd=tmp_path, capture_output=True, text=True)
    assert p.returncode == 0, p.stdout + p.stderr
    assert (tmp_path / "prog").exists()
