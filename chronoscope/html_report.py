"""Self-contained HTML report: predicted vs. measured, and a timeline of every
task's worst job that shows where its response time went.

One file, no external assets: open it in any browser, attach it to a CI run,
or put it in a demo. Colours: categorical slots 1-6 of the reference palette
(validated for CVD and normal-vision separation, light and dark), status
colours only for verdicts, always with an icon and a label.
"""
from __future__ import annotations

import html
import json
from pathlib import Path

from .analysis import Analysis
from .trace import Trace
from .verify import KERNEL_PID, Report

# Stack / legend order (fixed): the colour follows the category everywhere.
CATEGORIES = [
    ("own", "own work", "the task itself, or a server working on its request"),
    ("hp_task", "higher-priority tasks", "modelled interference"),
    ("blocked", "blocking", "a server finishing a lower-priority request (modelled as B)"),
    ("late", "release delay", "CPU idle or lower-priority work before the job got going"),
    ("hp_sys", "other QNX threads", "at or above the task's priority; not in the model"),
    ("inv", "priority inversion", "lower-priority work while the task waited for a server"),
    ("remote", "remote server", "waiting for a server on another CPU, which runs other modelled work"),
]

_SEVERITY = {"FAIL": 0, "MISS-CONFIRMED": 1, "OVERRUN": 2, "MISS-NOT-SEEN": 3,
             "NO-BOUND": 4, "PASS": 5, "NO-DATA": 6}


def _ms(trace: Trace, cycles: int) -> float:
    return round(trace.ms(cycles), 4)


def build_data(analysis: Analysis, report: Report) -> dict:
    ix = report.index
    trace = ix.trace
    system = analysis.system
    names = {t.index: t.name for t in system.tasks}
    servers = {s.index: s.name for s in system.servers}
    task_pid = next(iter(trace.task_threads.values()), (None, None))[0]

    mc = system.multicore
    sfx = (lambda cpu: f" · CPU {cpu}") if mc else (lambda cpu: "")

    def row_of(seg) -> str | None:
        th = (seg.pid, seg.tid)
        if th in ix.thread_task:
            return names[ix.thread_task[th]]
        if th in ix.thread_server:
            return servers.get(ix.thread_server[th], "server")
        if seg.idle:
            return None
        if seg.pid == KERNEL_PID:
            return "QNX kernel" + sfx(seg.cpu)
        return "other threads" + sfx(seg.cpu)

    def who(seg, client=None) -> str:
        th = (seg.pid, seg.tid)
        if th in ix.thread_task:
            return names[ix.thread_task[th]]
        if th in ix.thread_server:
            s = servers.get(ix.thread_server[th], "server")
            return f"{s} serving {names.get(client, '-')}" if client else f"{s} (between requests)"
        if seg.pid == KERNEL_PID:
            return f"procnto tid {seg.tid}"
        if seg.pid == task_pid and seg.prio == 1:
            return "keep-warm spinner"
        return f"pid {seg.pid} tid {seg.tid}"

    rows, row_cpu = [], []
    for cpu in system.cpus:
        for r in ([t.name for t in system.on_cpu(cpu)] + [s.name for s in system.servers if s.cpu == cpu]
                  + ["QNX kernel" + sfx(cpu), "other threads" + sfx(cpu)]):
            rows.append(r)
            row_cpu.append(cpu)
    prio_of = {t.name: t.priority for t in system.tasks}
    prio_of.update({s.name: s.priority for s in system.servers})

    tasks, gantts = [], {}
    for v, res in zip(report.tasks, analysis.results):
        task = res.task
        worst = max(v.jobs, key=lambda j: j.response_ms, default=None)
        entry = {
            "name": v.name, "prio": v.priority, "T": v.period_ms, "C": v.wcet_ms, "D": v.deadline_ms,
            "B": v.blocking_ms, "R_pred": v.predicted_ms, "R_max": v.max_response if v.n else None,
            "R_avg": v.avg_response if v.n else None, "C_obs": v.max_own if v.n else None,
            "jobs": v.n, "misses": v.misses, "verdict": v.verdict,
            "max": {c: round(getattr(v, f"max_{a}"), 3) for c, a in
                    [("hp_task", "hp_task"), ("blocked", "blocked"), ("inv", "inversion"),
                     ("hp_sys", "hp_sys"), ("late", "late"), ("remote", "remote")]},
            "cpu": v.cpu,
        }
        tasks.append(entry)
        if worst is None:
            continue
        rel = worst.release
        span_ms = max(worst.response_ms, v.predicted_ms or 0, v.deadline_ms)
        pad = span_ms * 0.04
        a = rel - ix.cyc(pad)
        b = rel + ix.cyc(span_ms + pad)
        segs, sums = [], {c: 0.0 for c, _, _ in CATEGORIES}

        def add(seg, lo, hi, cat, client=None):
            row = row_of(seg)
            if row is None or hi <= lo or row not in rows:
                return
            segs.append([rows.index(row), _ms(trace, lo - rel), _ms(trace, hi - rel), cat,
                         who(seg, client), seg.prio])

        def plain(lo_c, hi_c, cat):
            for cpu in system.cpus:
                for seg, _c in ix.tls[cpu].overlap(lo_c, hi_c):
                    lo, hi = max(lo_c, seg.start), min(hi_c, seg.end)
                    pieces = ix.client_at(seg, lo, hi)
                    if pieces is None:
                        add(seg, lo, hi, cat)
                    else:
                        for client, pa, pb in pieces:
                            add(seg, pa, pb, cat, client)

        # everything on every CPU in grey, then what made up the job on top
        plain(a, b, "outside")
        for cat, seg, lo, hi in ix.attribute(task, worst.k, worst.window_start, worst.end):
            sums[cat] += trace.ms(hi - lo)
            pieces = ix.client_at(seg, lo, hi)
            client = pieces[0][0] if pieces else None
            add(seg, lo, hi, cat, client)

        releases = []
        for t in system.tasks:
            k0 = max(0, int((trace.ms(a - trace.release0) - t.offset) // t.period))
            for k in range(k0, k0 + int(span_ms // t.period) + 3):
                r = ix.release(t, k)
                if a <= r <= b:
                    releases.append([rows.index(t.name), _ms(trace, r - rel)])
        gantts[v.name] = {
            "k": worst.k, "from": round(-pad, 4), "to": round(span_ms + pad, 4),
            "end": round(worst.response_ms, 4), "backlog": round(worst.backlog_ms, 4),
            "sums": {c: round(x, 4) for c, x in sums.items()}, "segs": segs, "releases": releases,
        }

    chains = [{"name": c.chain.name, "tasks": list(c.chain.tasks), "L_pred": c.predicted_ms,
               "L_max": c.max_latency if c.samples else None,
               "L_avg": c.avg_latency if c.samples else None, "samples": len(c.samples),
               "budget": c.chain.deadline, "verdict": c.verdict} for c in report.chains]
    focus = min((t for t in tasks if t["name"] in gantts),
                key=lambda t: (_SEVERITY.get(t["verdict"], 9), -t["prio"]), default=None)
    return {
        "system": system.name, "source": Path(system.source).name if system.source else "",
        "cpu": system.cpu, "ok": report.ok, "schedulable": report.schedulable_predicted,
        "result": _result(report), "jitter": report.jitter_ms, "clock": report.clock_period_ms,
        "calibration": report.calibration, "scale": report.scale,
        "servers": [{"name": s.name, "prio": s.priority, "inherit": s.inherit} for s in system.servers],
        "rows": rows, "row_prio": [prio_of.get(r) for r in rows], "row_cpu": row_cpu,
        "multicore": mc, "cpus": system.cpus,
        "tasks": tasks, "gantt": gantts, "chains": chains, "findings": report.findings(),
        "categories": [{"key": k, "label": l, "help": h} for k, l, h in CATEGORIES],
        "focus": focus["name"] if focus else None,
        "noisy": report.noisy_job_ratio, "dropped": report.dropped_events,
    }


def _result(r: Report) -> dict:
    over = any(t.verdict == "OVERRUN" for t in r.tasks + r.chains)
    if not r.ok:
        return {"status": "critical", "title": "Mismatch",
                "text": "The target does not behave as the analysis predicts."}
    if not r.schedulable_predicted:
        seen = any(t.verdict == "MISS-CONFIRMED" for t in r.tasks + r.chains)
        return {"status": "critical", "title": "Not schedulable",
                "text": "The target missed deadlines, as the analysis predicted." if seen
                else "The analysis predicts misses; this run did not hit the worst case."}
    if over:
        return {"status": "warning", "title": "Scheduling as modelled",
                "text": "Some jobs ran longer or started later than declared on this platform."}
    if r.wcet_suggestions():
        return {"status": "warning", "title": "Within prediction, over budget",
                "text": "Every job met its predicted response time, but measured execution exceeded "
                        "the declared WCET of " + ", ".join(r.wcet_suggestions()) + "."}
    return {"status": "good", "title": "Verified",
            "text": "The target behaves as the analysis predicts."}


def render(analysis: Analysis, report: Report) -> str:
    data = build_data(analysis, report)
    payload = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    title = html.escape(f"Chronoscope - {data['system']}")
    return _TEMPLATE.replace("__TITLE__", title).replace("__DATA__", payload)


def write(analysis: Analysis, report: Report, path: str | Path) -> Path:
    path = Path(path)
    path.write_text(render(analysis, report))
    return path


_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
.viz-root {
  color-scheme: light;
  --page: #f9f9f9; --surface-1: #ffffff; --text-primary: #191919; --text-secondary: #666666;
  --grid: #e7e7e7; --axis: #c2c2c2; --border: rgba(11,11,11,0.10); --neutral: #d6d6d6;
  --c-own: #257de0; --c-hp_task: #f47230; --c-blocked: #00b894; --c-late: #f2a600;
  --c-hp_sys: #ee7fac; --c-inv: #008a17; --c-remote: #6a4ce2;
  --good: #0aac23; --warning: #fbb315; --serious: #f18a59; --critical: #dc3c3d;
  --good-text: #006c10;
}
@media (prefers-color-scheme: dark) {
  :root:where(:not([data-theme="light"])) .viz-root {
    color-scheme: dark;
    --page: #0b0b0b; --surface-1: #191919; --text-primary: #efefef; --text-secondary: #9c9c9c;
    --grid: #303030; --axis: #474747; --border: rgba(255,255,255,0.10); --neutral: #3a3a3a;
    --c-own: #338ced; --c-hp_task: #e76624; --c-blocked: #00a888; --c-late: #d28e05;
    --c-hp_sys: #e24d8b; --c-inv: #0aac23; --c-remote: #9887ef; --good-text: #53c556;
  }
}
:root[data-theme="dark"] .viz-root {
  color-scheme: dark;
  --page: #0b0b0b; --surface-1: #191919; --text-primary: #efefef; --text-secondary: #9c9c9c;
  --grid: #303030; --axis: #474747; --border: rgba(255,255,255,0.10); --neutral: #3a3a3a;
  --c-own: #338ced; --c-hp_task: #e76624; --c-blocked: #00a888; --c-late: #d28e05;
  --c-hp_sys: #e24d8b; --c-inv: #0aac23; --c-remote: #9887ef; --good-text: #53c556;
}
* { box-sizing: border-box; }
body { margin: 0; }
.viz-root { background: var(--page); color: var(--text-primary); min-height: 100vh;
  font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; padding: 24px; }
.wrap { max-width: 1040px; margin: 0 auto; display: grid; gap: 16px; }
.wrap > * { min-width: 0; }
header h1 { font-size: 22px; margin: 0 0 4px; font-weight: 600; }
.sub { color: var(--text-secondary); }
.card { background: var(--surface-1); border: 1px solid var(--border); border-radius: 12px; padding: 16px 20px; }
.card h2 { font-size: 15px; margin: 0 0 2px; font-weight: 600; }
.card .sub { margin-bottom: 12px; font-size: 13px; }
.banner { display: flex; gap: 12px; align-items: flex-start; }
.banner .icon { flex: none; width: 28px; height: 28px; border-radius: 50%; display: grid; place-items: center;
  color: #fff; font-weight: 700; }
.banner .icon.warning { color: #0b0b0b; }
.banner b { display: block; font-size: 16px; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 16px; }
.tile .label { color: var(--text-secondary); font-size: 13px; }
.tile .value { font-size: 28px; font-weight: 600; }
.tile .note { color: var(--text-secondary); font-size: 12px; }
svg { display: block; width: 100%; height: auto; overflow: visible; }
svg text { fill: var(--text-secondary); font-size: 12px; font-family: inherit; }
svg text.primary { fill: var(--text-primary); }
.legend { display: flex; flex-wrap: wrap; gap: 6px 16px; margin: 8px 0 4px; font-size: 13px; color: var(--text-secondary); }
.legend span { display: inline-flex; align-items: center; gap: 6px; }
.sw { width: 12px; height: 12px; border-radius: 3px; display: inline-block; }
.sw.dot { border-radius: 50%; }
.sw.tick { width: 3px; height: 14px; border-radius: 1px; background: var(--text-primary); }
.seg { display: inline-flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; }
.seg button { font: inherit; font-size: 13px; padding: 4px 10px; border-radius: 8px; cursor: pointer;
  border: 1px solid var(--border); background: var(--surface-1); color: var(--text-primary); }
.seg button[aria-pressed="true"] { background: var(--text-primary); color: var(--surface-1); }
.status { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.status i { font-style: normal; width: 16px; height: 16px; border-radius: 50%; display: inline-grid;
  place-items: center; font-size: 11px; font-weight: 700; color: #fff; }
.status i.warning { color: #0b0b0b; }
.status i.none { background: var(--neutral); color: var(--text-primary); }
table { border-collapse: collapse; width: 100%; font-size: 13px; font-variant-numeric: tabular-nums; }
th, td { text-align: right; padding: 6px 8px; border-bottom: 1px solid var(--grid); }
th { color: var(--text-secondary); font-weight: 500; }
th:first-child, td:first-child { text-align: left; }
td.l, th.l { text-align: left; }
.scroll { overflow-x: auto; }
ul.findings { margin: 0; padding-left: 18px; }
ul.findings li { margin: 4px 0; }
#tip { position: fixed; pointer-events: none; z-index: 10; background: var(--surface-1); color: var(--text-primary);
  border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; font-size: 12px;
  box-shadow: 0 4px 16px rgba(0,0,0,0.12); display: none; max-width: 300px; }
#tip .k { color: var(--text-secondary); }
.toggle { float: right; }
footer { color: var(--text-secondary); font-size: 12px; text-align: center; }
</style>
</head>
<body>
<div class="viz-root">
<div class="wrap" id="app"></div>
<div id="tip" role="tooltip"></div>
</div>
<script type="application/json" id="data">__DATA__</script>
<script>
(() => {
const D = JSON.parse(document.getElementById('data').textContent);
const app = document.getElementById('app');
const tip = document.getElementById('tip');
const NS = 'http://www.w3.org/2000/svg';
const esc = s => String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmt = (x, p = 2) => x === null || x === undefined ? '–' : Number(x).toFixed(p);
const CAT = Object.fromEntries(D.categories.map(c => [c.key, c]));
const STATUS = {
  'PASS': ['good', '✓', 'Pass'], 'OVERRUN': ['warning', '!', 'Overrun'], 'FAIL': ['critical', '✕', 'Fail'],
  'MISS-CONFIRMED': ['critical', '✕', 'Miss confirmed'], 'MISS-NOT-SEEN': ['none', '–', 'Miss not seen'],
  'NO-BOUND': ['none', '–', 'No bound'], 'NO-DATA': ['none', '?', 'No data'],
};
const statusHTML = v => {
  const [s, icon, label] = STATUS[v] || ['none', '?', v];
  const bg = s === 'none' ? '' : ` style="background:var(--${s})"`;
  return `<span class="status"><i class="${s}"${bg} aria-hidden="true">${icon}</i>${esc(label)}</span>`;
};
function el(tag, attrs = {}, parent) {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (parent) parent.appendChild(e);
  return e;
}
function text(parent, x, y, s, attrs = {}) {
  const t = el('text', {x, y, ...attrs}, parent); t.textContent = s; return t;
}
function card(title, sub) {
  const c = document.createElement('section'); c.className = 'card';
  c.innerHTML = `<h2>${esc(title)}</h2>` + (sub ? `<div class="sub">${sub}</div>` : '');
  app.appendChild(c); return c;
}
function showTip(ev, html) {
  tip.innerHTML = html; tip.style.display = 'block';
  const r = tip.getBoundingClientRect();
  let x = ev.clientX + 14, y = ev.clientY + 14;
  if (x + r.width > innerWidth - 8) x = ev.clientX - r.width - 14;
  if (y + r.height > innerHeight - 8) y = ev.clientY - r.height - 14;
  tip.style.left = x + 'px'; tip.style.top = y + 'px';
}
const hideTip = () => { tip.style.display = 'none'; };
function hover(node, html) {
  node.addEventListener('mousemove', ev => showTip(ev, html));
  node.addEventListener('mouseleave', hideTip);
}
function niceStep(range, target) {
  const raw = range / target, mag = Math.pow(10, Math.floor(Math.log10(raw)));
  for (const m of [1, 2, 2.5, 5, 10]) if (raw <= m * mag) return m * mag;
  return 10 * mag;
}

/* ---------- header ---------- */
const hdr = document.createElement('header');
const scale = Object.entries(D.scale || {}).map(([k, v]) => `${k} ×${v}`).join(', ');
hdr.innerHTML = `<h1>Chronoscope report: ${esc(D.system)}</h1>
  <div class="sub">${esc(D.source)} · ${D.multicore ? `CPUs ${D.cpus.join(', ')} (partitioned)` : `CPU ${D.cpu}`} · release jitter ${fmt(D.jitter, 2)} ms`
  + (D.clock ? ` (target clock period ${fmt(D.clock, 3)} ms)` : '')
  + (scale ? ` · fault injection: ${esc(scale)}` : '') + `</div>`;
app.appendChild(hdr);

const res = D.result;
const banner = card('', '');
banner.innerHTML = `<div class="banner"><div class="icon ${res.status}" style="background:var(--${res.status})"
  aria-hidden="true">${res.status === 'good' ? '✓' : res.status === 'warning' ? '!' : '✕'}</div>
  <div><b>${esc(res.title)}</b><span class="sub">${esc(res.text)}</span></div></div>`;

/* ---------- tiles ---------- */
const jobs = D.tasks.reduce((a, t) => a + t.jobs, 0);
const misses = D.tasks.reduce((a, t) => a + t.misses, 0);
const within = D.tasks.filter(t => t.verdict === 'PASS').length;
const tiles = document.createElement('div'); tiles.className = 'tiles';
const tile = (label, value, note) => `<div class="card tile"><div class="label">${label}</div>
  <div class="value">${value}</div><div class="note">${note}</div></div>`;
tiles.innerHTML = tile('Jobs traced', jobs.toLocaleString(), `${D.tasks.length} task${D.tasks.length === 1 ? '' : 's'}` + (D.servers.length ? `, ${D.servers.length} server${D.servers.length === 1 ? '' : 's'}` : ''))
  + tile('Deadline misses', misses.toLocaleString(), D.schedulable ? 'analysis predicts none' : 'analysis predicts misses')
  + tile('Tasks within prediction', `${within} / ${D.tasks.length}`, 'every job ≤ predicted worst case');
app.appendChild(tiles);

/* ---------- predicted vs measured (% of deadline) ---------- */
{
  const c = card('Response time vs. deadline',
    'Each task on one scale: 100% is its deadline. Hover a row for the numbers in ms.');
  const leg = document.createElement('div'); leg.className = 'legend';
  leg.innerHTML = `<span><i class="sw tick"></i>predicted worst case</span>
    <span><i class="sw dot" style="background:var(--c-own)"></i>measured worst</span>
    <span><i class="sw dot" style="background:var(--axis)"></i>measured average</span>`;
  c.appendChild(leg);
  const W = 960, L = 150, R = 150, rowH = 34, top = 24;
  const H = top + rowH * D.tasks.length + 8;
  const pct = t => [t.R_pred, t.R_max, t.R_avg].filter(x => x !== null).map(x => 100 * x / t.D);
  const maxP = Math.max(120, ...D.tasks.flatMap(pct));
  const xmax = Math.ceil(maxP / 20) * 20;
  const X = p => L + (W - L - R) * p / xmax;
  const svg = el('svg', {viewBox: `0 0 ${W} ${H}`, role: 'img',
    'aria-label': 'Predicted and measured response time of each task as a percentage of its deadline'}, c);
  const step = niceStep(xmax, 6);
  for (let p = 0; p <= xmax + 1e-9; p += step) {
    el('line', {x1: X(p), x2: X(p), y1: top - 6, y2: H - 8, stroke: p === 100 ? 'var(--axis)' : 'var(--grid)',
      'stroke-width': 1}, svg);
    text(svg, X(p), top - 10, p === 100 ? 'deadline' : `${p}%`, {'text-anchor': 'middle'});
  }
  D.tasks.forEach((t, i) => {
    const y = top + rowH * i + rowH / 2;
    const g = el('g', {}, svg);
    el('rect', {x: 0, y: y - rowH / 2, width: W, height: rowH, fill: 'transparent'}, g);
    text(g, L - 12, y + 4, t.name, {'text-anchor': 'end', class: 'primary'});
    text(g, L - 12, y + 16, `prio ${t.prio}`, {'text-anchor': 'end', 'font-size': 10});
    if (t.R_avg !== null && t.R_max !== null)
      el('line', {x1: X(100 * t.R_avg / t.D), x2: X(100 * t.R_max / t.D), y1: y, y2: y,
        stroke: 'var(--axis)', 'stroke-width': 2, 'stroke-linecap': 'round'}, g);
    if (t.R_avg !== null)
      el('circle', {cx: X(100 * t.R_avg / t.D), cy: y, r: 4.5, fill: 'var(--axis)',
        stroke: 'var(--surface-1)', 'stroke-width': 2}, g);
    if (t.R_pred !== null)
      el('rect', {x: X(100 * t.R_pred / t.D) - 1.5, y: y - 9, width: 3, height: 18, rx: 1,
        fill: 'var(--text-primary)'}, g);
    if (t.R_max !== null)
      el('circle', {cx: X(100 * t.R_max / t.D), cy: y, r: 5.5, fill: 'var(--c-own)',
        stroke: 'var(--surface-1)', 'stroke-width': 2}, g);
    const fo = el('foreignObject', {x: W - R + 12, y: y - 10, width: R - 12, height: 22}, g);
    fo.innerHTML = `<div xmlns="http://www.w3.org/1999/xhtml" style="font-size:12px">${statusHTML(t.verdict)}</div>`;
    hover(g, `<b>${esc(t.name)}</b> · prio ${t.prio}<br>
      <span class="k">deadline</span> ${fmt(t.D)} ms · <span class="k">predicted</span> ${fmt(t.R_pred)} ms<br>
      <span class="k">measured worst</span> ${fmt(t.R_max)} ms · <span class="k">average</span> ${fmt(t.R_avg)} ms<br>
      <span class="k">jobs</span> ${t.jobs} · <span class="k">misses</span> ${t.misses}`);
  });
}

/* ---------- worst job: where the time went ---------- */
let focus = D.focus;
const fromHash = decodeURIComponent((location.hash.match(/task=([^&]+)/) || [])[1] || '');
if (D.gantt[fromHash]) focus = fromHash;
const gcard = card('Where the time went: worst job of each task',
  'The bar sums the job\'s response time by cause; the timeline below shows the same window thread by thread, coloured from the chosen task\'s point of view. Grey = outside the job.');
const pick = document.createElement('div'); pick.className = 'seg'; pick.setAttribute('role', 'group');
pick.setAttribute('aria-label', 'Task');
gcard.appendChild(pick);
const catLeg = document.createElement('div'); catLeg.className = 'legend';
catLeg.innerHTML = D.categories.map(k => `<span title="${esc(k.help)}"><i class="sw" style="background:var(--c-${k.key})"></i>${esc(k.label)}</span>`).join('')
  + `<span><i class="sw" style="background:var(--neutral)"></i>outside the job</span>`;
gcard.appendChild(catLeg);
const gHost = document.createElement('div'); gcard.appendChild(gHost);
for (const t of D.tasks) {
  if (!D.gantt[t.name]) continue;
  const b = document.createElement('button'); b.textContent = t.name;
  b.setAttribute('aria-pressed', String(t.name === focus));
  b.onclick = () => { focus = t.name; history.replaceState(null, '', '#task=' + encodeURIComponent(t.name)); [...pick.children].forEach(x => x.setAttribute('aria-pressed', String(x === b))); drawGantt(); };
  pick.appendChild(b);
}

function drawGantt() {
  gHost.innerHTML = '';
  const G = D.gantt[focus]; if (!G) return;
  const t = D.tasks.find(x => x.name === focus);
  const rows = D.rows.map((r, i) => ({r, i})).filter(({i}) => G.segs.some(s => s[0] === i) || G.releases.some(s => s[0] === i));
  const ri = Object.fromEntries(rows.map(({i}, n) => [i, n]));
  const W = 960, L = 150, R = 20, top = 70, rowH = 26, barH = 16;
  const H = top + rows.length * rowH + 34;
  const X = ms => L + (W - L - R) * (ms - G.from) / (G.to - G.from);
  const svg = el('svg', {viewBox: `0 0 ${W} ${H}`, role: 'img',
    'aria-label': `Timeline of the worst job of ${focus}`}, gHost);
  const step = niceStep(G.to - G.from, 10);
  const yAxis = top + rows.length * rowH + 4;
  for (let v = Math.ceil(G.from / step) * step; v <= G.to + 1e-9; v += step) {
    el('line', {x1: X(v), x2: X(v), y1: top - 4, y2: yAxis, stroke: 'var(--grid)', 'stroke-width': 1}, svg);
    text(svg, X(v), yAxis + 16, `${+v.toFixed(3)} ms`, {'text-anchor': 'middle'});
  }
  // summary bar: the response time split by category, same time axis
  let x0 = 0;
  text(svg, L - 12, 26, `job ${G.k}`, {'text-anchor': 'end', class: 'primary'});
  text(svg, L - 12, 38, `R = ${fmt(G.end)} ms`, {'text-anchor': 'end', 'font-size': 10});
  if (G.backlog > 0) {
    el('rect', {x: X(0), y: 18, width: Math.max(1, X(G.backlog) - X(0) - 2), height: barH, rx: 2, fill: 'var(--neutral)'}, svg);
    x0 = G.backlog;
  }
  for (const k of D.categories) {
    const v = G.sums[k.key]; if (!v) continue;
    const w = X(x0 + v) - X(x0);
    const r = el('rect', {x: X(x0), y: 18, width: Math.max(1, w - 2), height: barH, rx: 2, fill: `var(--c-${k.key})`}, svg);
    hover(r, `<b>${esc(k.label)}</b>: ${fmt(v, 3)} ms<br><span class="k">${esc(k.help)}</span>`);
    x0 += v;
  }
  // reference lines: release, predicted R, deadline
  const ref = (ms, label, color, anchor) => {
    if (ms === null || ms < G.from || ms > G.to) return;
    el('line', {x1: X(ms), x2: X(ms), y1: 10, y2: yAxis, stroke: color, 'stroke-width': 1.5}, svg);
    if (anchor === 'start' && X(ms) > W - 110) anchor = 'end';
    text(svg, X(ms) + (anchor === 'end' ? -4 : 4), 52, label, {'text-anchor': anchor, class: 'primary', 'font-size': 11});
  };
  ref(0, 'release', 'var(--axis)', 'start');
  const predEnd = t.R_pred !== null && Math.abs(t.R_pred - t.D) < 0.02 * t.D;
  ref(t.R_pred, `predicted ${fmt(t.R_pred)}`, 'var(--text-primary)', 'end');
  if (!predEnd) ref(t.D, `deadline ${fmt(t.D)}`, 'var(--critical)', 'start');
  else text(svg, X(t.D) + 4, 52, '= deadline', {class: 'primary', 'font-size': 11});
  // rows
  let prevCpu = null;
  rows.forEach(({r, i}, n) => {
    const y = top + n * rowH;
    if (n % 2 === 0) el('rect', {x: L, y, width: W - L - R, height: rowH, fill: 'var(--grid)', opacity: 0.35}, svg);
    if (D.multicore && D.row_cpu[i] !== prevCpu) {
      if (prevCpu !== null) el('line', {x1: 0, x2: W - R, y1: y, y2: y, stroke: 'var(--axis)', 'stroke-width': 1}, svg);
      text(svg, 0, y + rowH / 2 + 4, `CPU ${D.row_cpu[i]}`, {class: 'primary', 'font-weight': 600});
      prevCpu = D.row_cpu[i];
    }
    const lab = text(svg, L - 12, y + rowH / 2 + 4, r, {'text-anchor': 'end', class: r === focus ? 'primary' : '',
      'font-weight': r === focus ? 600 : 400});
    if (D.row_prio[i] !== null && D.row_prio[i] !== undefined) {
      const ts = el('tspan', {'font-size': 10, 'font-weight': 400, class: ''}, lab);
      ts.textContent = `  ${D.row_prio[i]}`;
    }
  });
  for (const [row, a, b, cat, who, prio] of G.segs) {
    if (!(row in ri) || b < G.from || a > G.to) continue;
    const xa = X(Math.max(a, G.from)), xb = X(Math.min(b, G.to));
    const w = xb - xa;
    const y = top + ri[row] * rowH + (rowH - barH) / 2;
    const fill = cat === 'outside' ? 'var(--neutral)' : `var(--c-${cat})`;
    const r = el('rect', {x: xa, y, width: Math.max(1, w > 4 ? w - 2 : w), height: barH, rx: w > 6 ? 2 : 0, fill}, svg);
    hover(r, `<b>${esc(who)}</b> · prio ${prio}<br>${fmt(a, 3)} → ${fmt(b, 3)} ms (${fmt(b - a, 3)} ms)<br>
      <span class="k">${cat === 'outside' ? 'outside the job' : esc(CAT[cat].label) + ' for ' + esc(focus)}</span>`);
  }
  for (const [row, ms] of G.releases) {
    if (!(row in ri)) continue;
    const y = top + ri[row] * rowH + rowH - 2, x = X(ms);
    const m = el('path', {d: `M${x - 4},${y} L${x + 4},${y} L${x},${y - 6} Z`, fill: 'var(--text-primary)'}, svg);
    hover(m, `release of <b>${esc(D.rows[row])}</b> at ${fmt(ms, 3)} ms`);
  }
  const note = document.createElement('div'); note.className = 'legend';
  note.innerHTML = `<span>▲ release</span><span>Time is relative to the release of job ${G.k}.</span>`
    + (G.backlog > 0 ? `<span>The first ${fmt(G.backlog)} ms waited for the previous job of the same task.</span>` : '');
  gHost.appendChild(note);
}
drawGantt();

/* ---------- chains ---------- */
if (D.chains.length) {
  const c = card('End-to-end chains', 'Age of the data at the end of the chain, from the release of the job that produced it.');
  c.innerHTML += `<div class="scroll"><table><thead><tr><th>chain</th><th class="l">tasks</th><th>samples</th>
    <th>predicted bound</th><th>measured worst</th><th>average</th><th>budget</th><th class="l">verdict</th></tr></thead><tbody>`
    + D.chains.map(ch => `<tr><td>${esc(ch.name)}</td><td class="l">${ch.tasks.map(esc).join(' → ')}</td><td>${ch.samples}</td>
      <td>${fmt(ch.L_pred)}</td><td>${fmt(ch.L_max)}</td><td>${fmt(ch.L_avg)}</td><td>${fmt(ch.budget)}</td>
      <td class="l">${statusHTML(ch.verdict)}</td></tr>`).join('') + `</tbody></table></div>`;
}

/* ---------- findings ---------- */
if (D.findings.length) {
  const c = card('Findings', '');
  c.innerHTML += `<ul class="findings">${D.findings.map(f => `<li>${esc(f)}</li>`).join('')}</ul>`;
}

/* ---------- table view ---------- */
{
  const c = card('All tasks', 'Times in ms. Worst values over all jobs; C includes server work done for the task.');
  const cols = [['task', t => esc(t.name), 'l'], ['prio', t => t.prio], ['T', t => fmt(t.T)], ['C', t => fmt(t.C)],
    ['C obs.', t => fmt(t.C_obs)], ['D', t => fmt(t.D)], ['B', t => fmt(t.B)], ['R pred.', t => fmt(t.R_pred)],
    ['R worst', t => fmt(t.R_max)], ['R avg.', t => fmt(t.R_avg)], ['hp tasks', t => fmt(t.max.hp_task)],
    ['blocking', t => fmt(t.max.blocked)], ['inversion', t => fmt(t.max.inv)], ['other QNX', t => fmt(t.max.hp_sys)],
    ['rel. delay', t => fmt(t.max.late)], ['jobs', t => t.jobs], ['misses', t => t.misses],
    ['verdict', t => statusHTML(t.verdict), 'l']];
  c.innerHTML += `<div class="scroll"><table><thead><tr>${cols.map(([h, , a]) => `<th${a ? ' class="l"' : ''}>${h}</th>`).join('')}</tr></thead>
    <tbody>${D.tasks.map(t => `<tr>${cols.map(([, f, a]) => `<td${a ? ' class="l"' : ''}>${f(t)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
  if (D.servers.length)
    c.innerHTML += `<p class="sub">Servers: ${D.servers.map(s => `${esc(s.name)} (prio ${s.prio}, ${s.inherit ? 'priority inheritance' : 'fixed priority'})`).join(', ')}</p>`;
}

const ft = document.createElement('footer');
ft.textContent = 'Generated by Chronoscope from a QNX kernel trace (tracelogger/traceprinter).'
  + (D.calibration ? ` Work calibration ${D.calibration.toFixed(1)} units/µs.` : '');
app.appendChild(ft);
})();
</script>
</body>
</html>
"""
