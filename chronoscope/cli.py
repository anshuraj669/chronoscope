"""Command line: python -m chronoscope <command> ...

  analyze  tasks.yaml                 response-time analysis + WCET headroom
  generate tasks.yaml -o build/       write the QNX C program + manifest
  build    tasks.yaml -o build/       generate + compile with qcc
  run      tasks.yaml --host IP       build, run traced on target, verify
  sweep    tasks.yaml --task T --host IP   run at several WCET scales around the
                                      predicted breaking point (fault injection)
  verify   tasks.yaml trace.txt       verify an existing traceprinter output
  header   tasks.yaml -o build/       instrumentation header for your own QNX code
           (then: build/run --source app.c, or run --binary prog)

Exit status: 0 = schedulable and the target agrees; 1 = not schedulable, or the
target contradicts the analysis (sweep: a miss the analysis did not predict);
2 = usage / build / target error.
"""
from __future__ import annotations

import argparse
import shlex
import sys
from pathlib import Path

from . import __version__, analysis, codegen, html_report, instrument, report, target, trace, verify
from .model import ModelError, load, parse_scale


def _load(args):
    system = load(args.tasks)
    scale = parse_scale(getattr(args, "scale", None))
    return system, scale


def cmd_analyze(args) -> int:
    system, scale = _load(args)
    system = system.scaled(scale)
    a = analysis.analyze(system)
    sens = analysis.all_sensitivities(system)
    if args.json:
        sys.stdout.write(report.dumps(report.analysis_json(a, sens)))
    else:
        print(report.analysis_text(a, sens))
    return 0 if a.schedulable else 1


def cmd_generate(args) -> int:
    system, _ = _load(args)
    c = codegen.write(system, args.out)
    print(f"wrote {c} and {c.with_suffix('').name}.manifest.json")
    return 0


def _program(system, args, out: Path) -> Path:
    """The program to run: the user's binary, the user's sources built against
    the instrumentation header, or the generated one."""
    if getattr(args, "binary", None):
        exe = Path(args.binary)
        if not exe.is_file():
            raise FileNotFoundError(f"--binary {exe} not found")
        return exe
    if getattr(args, "source", None):
        h = instrument.write_header(system, out)
        return target.build_sources([Path(x) for x in args.source], h.parent, out / system.name,
                                    system.arch)
    return target.build(codegen.write(system, out), system.arch)


def cmd_build(args) -> int:
    system, _ = _load(args)
    exe = _program(system, args, Path(args.out))
    print(f"built {exe} ({system.arch})")
    return 0


def cmd_header(args) -> int:
    system, _ = _load(args)
    h = instrument.write_header(system, args.out)
    print(f"wrote {h}: #include it, #define CHRONO_IMPLEMENTATION in one .c file")
    return 0


def _verify(system, scale, txt: Path, out_dir: Path, tag: str = ""):
    scaled = system.scaled(scale)
    tr = trace.parse_file(txt)
    a = verify.analysis_for_trace(scaled, tr)
    r = verify.verify(a, tr, scale)
    (out_dir / f"{system.name}{tag}.report.json").write_text(report.dumps(report.report_json(r)))
    page = html_report.write(a, r, out_dir / f"{system.name}{tag}.report.html")
    print(f"HTML report: {page}", file=sys.stderr)
    return r


def _verify_and_print(system, scale, txt: Path, out_dir: Path, as_json: bool) -> int:
    r = _verify(system, scale, txt, out_dir)
    if as_json:
        sys.stdout.write(report.dumps(report.report_json(r)))
    else:
        print(report.report_text(r))
    return 0 if r.ok and r.schedulable_predicted else 1


def _target(args) -> target.Target:
    opts = shlex.split(args.ssh_opts or "")
    if args.known_hosts:
        opts += ["-o", f"UserKnownHostsFile={Path(args.known_hosts).expanduser()}"]
    return target.Target(args.host, user=args.user, ssh_opts=opts)


def _run_traced(system, scale, args, exe: Path, tgt, out: Path, tag: str = "") -> Path:
    duration = args.duration if args.duration else system.duration_s
    prog_args = ["--duration-ms", str(int(duration * 1000))]
    for name, f in scale.items():
        prog_args += ["--scale", f"{name}={f:g}"]
    if args.keep_warm:
        prog_args.append("--keep-warm")
    print(f"running '{system.name}'"
          + (f" ({', '.join(f'{k}x{v:g}' for k, v in scale.items())})" if scale else "")
          + f" on {tgt.dest} for {duration:g}s under tracelogger ...", file=sys.stderr)
    kev = out / f"{system.name}{tag}.kev"
    stdout = tgt.run_traced(exe, prog_args, duration, kev)
    if args.verbose:
        print(stdout, file=sys.stderr)
    return target.traceprinter(kev, out / f"{system.name}{tag}.trace.txt")


def cmd_run(args) -> int:
    system, scale = _load(args)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    if scale and (args.source or args.binary):
        raise ModelError("--scale needs the generated program; it cannot change your own code")
    exe = _program(system, args, out)
    txt = _run_traced(system, scale, args, exe, _target(args), out)
    return _verify_and_print(system, scale, txt, out, args.json)


def cmd_sweep(args) -> int:
    system, _ = _load(args)
    name = args.task
    try:
        system.task(name)
    except KeyError:
        raise ModelError(f"--task: no task named {name!r}") from None
    k = analysis.sensitivity(system, name)
    if args.factors:
        factors = [float(x) for x in args.factors.split(",")]
    else:
        factors = sorted({1.0, round(k * 0.9, 3), round(k * 0.98, 3), round(k * 1.02, 3),
                          round(k * 1.15, 3)})
    print(f"'{name}': analysis predicts the first deadline miss when its WCET is scaled "
          f"beyond {k:.3f}x ({system.task(name).wcet:g} -> {system.task(name).wcet * k:.3f} ms)")
    out = Path(args.out)
    exe = target.build(codegen.write(system, out), system.arch)
    tgt = _target(args)
    rows = []
    for f in factors:
        scale = {name: f}
        a = analysis.analyze(system.scaled(scale))
        pred_miss = [r.task.name for r in a.results if not r.schedulable and not r.unbounded]
        tag = f".{name}x{f:g}"
        r = _verify(system, scale, _run_traced(system, scale, args, exe, tgt, out, tag), out, tag)
        seen = {t.name: t.misses for t in r.tasks if t.misses}
        rows.append((f, pred_miss, seen, r))
    verd = lambda r, n: next(t.verdict for t in r.tasks if t.name == n)
    print()
    print(f"{'scale':>7}  {'predicted':30}  {'observed misses':30}")
    agree, unsafe = 0, []
    for f, pred, seen, r in rows:
        ps = "ok" if not pred else "miss: " + ",".join(pred)
        ss = "none" if not seen else ", ".join(f"{n}:{c}" for n, c in seen.items())
        nobound = {t.name for t in r.tasks if t.unbounded}
        surprise = [n for n in seen if n not in pred and n not in nobound]
        note = ""
        if not surprise and (not pred) == (not seen):
            agree += 1
        elif surprise and all(verd(r, n) == "OVERRUN" for n in surprise):
            note = "   <- platform overrun (jobs ran longer than modelled)"
        elif surprise:
            note = "   <- UNPREDICTED MISS"
            unsafe.append(f)
        else:
            note = "   <- worst case not hit"
        print(f"{f:>7.3f}  {ps:30}  {ss:30}" + note)
    print()
    print(f"predicted and observed agree on {agree}/{len(rows)} runs. The analysis is a worst-case "
          "bound: a predicted miss shows up only if the run hits the worst-case alignment, and a miss "
          "it did not predict is either the platform overrunning the declared WCETs or a real error.")
    return 1 if unsafe else 0


def cmd_verify(args) -> int:
    system, scale = _load(args)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    return _verify_and_print(system, scale, Path(args.trace), out, args.json)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="chronoscope",
                                description="Prove a QNX real-time design meets its deadlines.")
    p.add_argument("--version", action="version", version=f"chronoscope {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, out=True, scale=False):
        sp.add_argument("tasks", help="tasks.yaml")
        if out:
            sp.add_argument("-o", "--out", default="build", help="output directory (default: build)")
        if scale:
            sp.add_argument("--scale", action="append", metavar="TASK=FACTOR",
                            help="multiply a task's WCET (fault injection); repeatable")

    def target_opts(sp):
        sp.add_argument("--host", required=True, help="target IP or hostname")
        sp.add_argument("--user", default="root")
        sp.add_argument("--known-hosts", metavar="FILE",
                        help="ssh known_hosts file for the target (e.g. a mkqnximage local/ssh-ident)")
        sp.add_argument("--ssh-opts", default="",
                        help='extra ssh/scp options; use the = form: --ssh-opts="-o Port=2222"')
        sp.add_argument("--duration", type=float, help="seconds (default: system.duration_s)")
        sp.add_argument("--keep-warm", action="store_true",
                        help="run a priority-1 spinner so the CPU never idles (VMs / laptops "
                             "with frequency scaling slow down after idle)")
        sp.add_argument("-v", "--verbose", action="store_true", help="show the program's own output")

    sp = sub.add_parser("analyze", help="response-time analysis")
    common(sp, out=False, scale=True)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_analyze)

    sp = sub.add_parser("generate", help="generate the QNX C program")
    common(sp)
    sp.set_defaults(func=cmd_generate)

    def program_opts(sp, binary=True):
        sp.add_argument("--source", nargs="+", metavar="FILE.c",
                        help="your own QNX C sources, instrumented with the header from "
                             "'chronoscope header' (built against it automatically)")
        if binary:
            sp.add_argument("--binary", metavar="PROG",
                            help="your own already-built, instrumented QNX program")

    sp = sub.add_parser("build", help="generate and compile with qcc")
    common(sp)
    program_opts(sp, binary=False)
    sp.set_defaults(func=cmd_build)

    sp = sub.add_parser("header", help="instrumentation header for your own QNX code")
    common(sp)
    sp.set_defaults(func=cmd_header)

    sp = sub.add_parser("run", help="build, run on target under tracelogger, verify")
    common(sp, scale=True)
    target_opts(sp)
    program_opts(sp)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("sweep", help="fault injection: run at several WCET scales of one task")
    common(sp)
    target_opts(sp)
    sp.add_argument("--task", required=True, help="task whose WCET is scaled")
    sp.add_argument("--factors", help="comma-separated scales (default: around the predicted "
                                      "breaking point)")
    sp.set_defaults(func=cmd_sweep)

    sp = sub.add_parser("verify", help="verify an existing traceprinter text file")
    common(sp, scale=True)
    sp.add_argument("trace", help="traceprinter output (.txt)")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_verify)

    args = p.parse_args(argv)
    try:
        return args.func(args)
    except (ModelError, ValueError, target.TargetError, trace.TraceError, FileNotFoundError) as e:
        print(f"chronoscope: error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
