# Instrumenting with NVTX ranges

A refactor that adds NVTX ranges marks the code's phases in the trace and changes nothing it
computes. With no profiler attached the calls return immediately.

## Adding ranges

- NVTX v3 is header-only: `#include <nvtx3/nvToolsExt.h>`, no library to link. CUDA 13 ships
  only this header, not the classic `nvToolsExt.h` or `-lnvToolsExt`.
- `nvtxRangePushA("name")` / `nvtxRangePop()` must balance on every exit path, including early
  returns and exceptions. A scoped helper whose destructor pops does that by construction; use
  one where the codebase already prefers RAII.
- Name a range for the phase it marks, the same at every call site, so ranges aggregate by
  name across instances.
- Mark phases, not individual short kernels.
- Follow the project's conventions for where such calls go — a header the project already uses
  for utilities, its build switches, its naming — and keep NVTX out of device code.

## Checking the change

- **Outputs**: the gate passes unchanged; the ranges touch no computed value.
- **The ranges are present**: a capture that traces NVTX reports each new range by name, with
  the instance count expected (one per call of the phase) and the GPU work the phase launches.
  A range that reports no GPU operations marks host code only, or is placed outside the
  launches it names.
- **Timing**: with no profiler attached, the objective holds within noise.

## Not instrumentation

A range that brackets a single few-µs kernel, adds a synchronization or a device-to-host copy
to make a range line up, or changes which kernels launch is not a refactor — it moves the
timeline it was meant to observe.
