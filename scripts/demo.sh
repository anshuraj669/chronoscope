#!/usr/bin/env bash
# Chronoscope demo, step by step: press Enter to advance. For screen recording.
#
#   HOST=192.168.122.193 K=~/qnxprojects/targets/qemu-qnx800-x86_64/local/ssh-ident scripts/demo.sh
#
# Without HOST the target runs are replaced by the recorded traces in
# examples/traces/ (same output, offline).
cd "$(dirname "$0")/.." || exit 2
CS=${CHRONOSCOPE:-chronoscope}
command -v "$CS" >/dev/null || CS=.venv/bin/chronoscope
TARGET=()
[ -n "$HOST" ] && TARGET=(--host "$HOST" ${K:+--known-hosts "$K"} --keep-warm)
OPEN=${OPEN:-$(command -v xdg-open || command -v open || echo true)}

step() {
  printf '\n\033[1;34m== %s\033[0m\n' "$1"
  read -r -p "   (Enter) " _
}
show() { printf '\033[2m$ %s\033[0m\n' "$*"; "$@"; }
table() { grep -vE '^(R_pred|C =|hp_task|block|inv|hp_sys|late|L =|All times|  [A-Z-]+ {2,})'; }

run_or_replay() {   # yaml, recorded trace
  if [ -n "$HOST" ]; then
    show "$CS" run "$1" "${TARGET[@]}" 2>&1 | grep -v '^HTML' | table
  else
    show "$CS" verify "$1" "$2" 2>&1 | grep -v '^HTML' | table
  fi
}

clear
step "1. A brake-by-wire design: 5 tasks share one CAN-bus driver (a QNX message-passing server)"
show sed -n '/^servers:/,$p' examples/brake_by_wire.yaml | grep -v '^ *#'

step "2. Analyse: response times, blocking under QNX priority inheritance, chain latency"
show "$CS" analyze examples/brake_by_wire.yaml | head -17

step "3. Generate C, build with qcc, run on QNX under tracelogger, verify every job"
run_or_replay examples/brake_by_wire.yaml examples/traces/brake_by_wire.trace.txt.xz

step "4. The report: brake_ctrl's worst job, thread by thread"
"$OPEN" "build/brake_by_wire.report.html#task=brake_ctrl" >/dev/null 2>&1 &

step "5. Now switch priority inheritance off on the driver (_NTO_CHF_FIXED_PRIORITY)"
show diff examples/brake_by_wire.yaml examples/brake_by_wire_fixed_prio.yaml | grep -E '^[<>] +(name|priority|inherit)'
show "$CS" analyze examples/brake_by_wire_fixed_prio.yaml | sed -n '/^server/,/^NOT/p'

step "6. ... and the target agrees"
run_or_replay examples/brake_by_wire_fixed_prio.yaml examples/traces/brake_by_wire_fixed.trace.txt.xz

step "7. The inversion, thread by thread"
"$OPEN" "build/brake_by_wire_fixed.report.html#task=brake_ctrl" >/dev/null 2>&1 &

if [ -n "$HOST" ]; then
  step "8. Fault injection: is the predicted breaking point real?"
  show "$CS" sweep examples/car_controller.yaml --task lane_keep "${TARGET[@]}" 2>&1 | grep -vE '^(running|HTML)'
fi
printf '\n\033[1;34m== github.com/<you>/chronoscope · docs/codelab.md\033[0m\n'
