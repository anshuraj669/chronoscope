"""Build with the QNX SDP and run on a target over SSH under tracelogger."""
from __future__ import annotations

import os
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


class TargetError(RuntimeError):
    pass


def sdp_root() -> Path:
    root = Path(os.environ.get("QNX_SDP", Path.home() / "qnx800"))
    if not (root / "qnxsdp-env.sh").exists():
        raise TargetError(f"QNX SDP not found at {root}; set QNX_SDP=/path/to/qnx800")
    return root


def _sdp_bash(cmd: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    script = f"source {shlex.quote(str(sdp_root() / 'qnxsdp-env.sh'))} >/dev/null && {cmd}"
    return subprocess.run(["bash", "-c", script], cwd=cwd, capture_output=True, text=True)


def build(c_path: Path, arch: str = "x86_64") -> Path:
    out = c_path.with_suffix("")
    p = _sdp_bash(f"qcc -Vgcc_nto{arch} -O2 -Wall -o {shlex.quote(out.name)} {shlex.quote(c_path.name)}",
                  cwd=c_path.parent)
    if p.returncode != 0:
        raise TargetError(f"qcc failed:\n{p.stdout}{p.stderr}")
    return out


def build_sources(sources: list[Path], include_dir: Path, out: Path, arch: str = "x86_64") -> Path:
    """Compile the user's own C sources against the generated header."""
    srcs = " ".join(shlex.quote(str(Path(x).resolve())) for x in sources)
    p = _sdp_bash(f"qcc -Vgcc_nto{arch} -O2 -Wall -I {shlex.quote(str(include_dir.resolve()))} "
                  f"-o {shlex.quote(str(out.resolve()))} {srcs} -lm")
    if p.returncode != 0:
        raise TargetError(f"qcc failed:\n{p.stdout}{p.stderr}")
    return out


def traceprinter(kev: Path, txt: Path) -> Path:
    p = _sdp_bash(f"traceprinter -f {shlex.quote(str(kev))}")
    if p.returncode != 0 or "TRACE_CYCLES_PER_SEC" not in p.stdout:
        raise TargetError(f"traceprinter failed:\n{p.stderr[-2000:]}")
    txt.write_text(p.stdout)
    return txt


@dataclass
class Target:
    host: str                       # e.g. 192.168.122.193
    user: str = "root"
    ssh_opts: list[str] = field(default_factory=list)
    workdir: str = "/tmp/chronoscope"

    @property
    def dest(self) -> str:
        return f"{self.user}@{self.host}"

    def _base(self) -> list[str]:
        return ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "LogLevel=ERROR", *self.ssh_opts]

    def ssh(self, cmd: str, timeout: float = 120) -> str:
        p = subprocess.run(["ssh", "-n", *self._base(), self.dest, cmd],
                           capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            raise TargetError(f"ssh {self.dest} failed ({p.returncode}): {cmd}\n{p.stderr.strip()}")
        return p.stdout

    def put(self, local: Path, remote: str) -> None:
        self._scp([str(local), f"{self.dest}:{remote}"])

    def get(self, remote: str, local: Path) -> None:
        self._scp([f"{self.dest}:{remote}", str(local)])

    def _scp(self, args: list[str]) -> None:
        p = subprocess.run(["scp", "-q", *self._base(), *args], capture_output=True, text=True, timeout=120)
        if p.returncode != 0:
            raise TargetError(f"scp failed: {' '.join(args)}\n{p.stderr.strip()}")

    def run_traced(self, binary: Path, args: list[str], duration_s: float, kev_out: Path) -> str:
        """Run `binary` under tracelogger; fetch the .kev to `kev_out`; return program stdout."""
        wd = self.workdir
        rbin = f"{wd}/{binary.name}"
        rkev = f"{wd}/{binary.name}.kev"
        self.ssh(f"mkdir -p {wd} && rm -f {rkev}")
        self.put(binary, rbin)
        # 0.2 s program start-up + 0.2 s lead-in before t=0 + run + margin
        trace_s = duration_s + 1.5
        # Enough kernel buffers per CPU to hold the whole run: when the task set
        # overloads the CPU, tracelogger cannot flush in time and drops events.
        kbufs = max(64, int(160 * trace_s))
        qargs = " ".join(shlex.quote(a) for a in args)
        cmd = (f"chmod +x {rbin} && "
               f"(tracelogger -w -k {kbufs} -s {trace_s:.1f} -f {rkev} >{wd}/tracelogger.log 2>&1 &) && "
               f"sleep 0.5 && {rbin} {qargs}; rc=$?; "
               f"sleep 1.2; "          # tracelogger stops by itself after trace_s
               f"exit $rc")
        out = self.ssh(cmd, timeout=duration_s + 60)
        self.get(rkev, kev_out)
        return out
