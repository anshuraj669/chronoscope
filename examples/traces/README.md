# Sample traces

`traceprinter` output recorded on QNX 8.0 (QEMU x86_64, KVM, `--keep-warm`),
xz-compressed. They let you try verification and the HTML report without a
QNX target:

```bash
chronoscope verify examples/brake_by_wire.yaml examples/traces/brake_by_wire.trace.txt.xz
chronoscope verify examples/brake_by_wire_fixed_prio.yaml examples/traces/brake_by_wire_fixed.trace.txt.xz
# -> build/brake_by_wire.report.html, build/brake_by_wire_fixed.report.html
```

| trace | system | result |
|---|---|---|
| `brake_by_wire.trace.txt.xz` | CAN-bus driver with priority inheritance | brake_ctrl worst 3.02 ms vs. predicted 3.70; blocked ≤ 2.06 ms (B = 2.0) |
| `brake_by_wire_fixed.trace.txt.xz` | same, `_NTO_CHF_FIXED_PRIORITY` | 180 deadline misses, up to 9.3 ms priority inversion, as predicted |
| `drone.trace.txt.xz` | codelab step 2 (`examples/codelab/drone_2_server.yaml`) | setpoint chain: worst data age 27.24 ms vs. bound 33 ms |
| `mc_brake_by_wire.trace.txt.xz` | `examples/multicore_brake_by_wire.yaml`, two CPUs | brake_ctrl's bus calls served remotely on CPU 1; worst 2.42 ms vs. predicted 3.70 |
| `flight.trace.txt.xz` | `examples/instrumented/flight.c`, hand-written code with `chrono_flight.h` | all tasks PASS, worst job uses 35–42 % of its WCET budget |
