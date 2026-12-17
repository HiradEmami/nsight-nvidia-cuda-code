# Changing CUDA code

A speedup on wrong output is worthless, and an optimization that breaks correctness must be
caught before it is trusted. A kernel that passes its gate on one input can still carry a
race or out-of-bounds access that only shows up under different scheduling or shapes.

`compute-sanitizer` surfaces these. Which changes need it, the tools each kind of change
calls for, and the case to run it on are in
`/usr/local/share/nsight/knowledge/cuda/reference/sanitizer.md`.

A gate PASS covers only the code the gate's inputs run. A kernel they never launch, or a
branch behind a size or shape threshold they never cross, passes untested. Show the changed
code ran on a gate input (its launches in an nsys capture of the gate run, or a counter), or
name the input that reaches it and run the change's correctness checks on that input.

Common CUDA correctness bugs:

- **Missing `__syncthreads()`** before reading shared memory another thread wrote — a
  `racecheck` hit, or intermittent wrong output.
- **Grid that does not evenly divide the problem** — an unguarded kernel over-runs on the
  last block; a bounds check (`if (idx < n)`) is required.
- **Integer overflow in index arithmetic** — `int` overflows past ~2.1 G elements; offsets
  into large buffers need `size_t`.
- **Reading device results without synchronizing** — the kernel may not have finished.
- **Run-to-run variation from floating-point atomics** — their order changes between runs, and
  with it the rounding of the sum.
- **Drift from a reference under `--use_fast_math`** — the same on every run, and different from
  a build without it.

## Builds

- **`-lineinfo`** gives a profileable build: ncu and nsys map metrics back to source lines, at
  near-normal performance.
- **`-G` builds are not profileable.** `-G` disables device optimization for cuda-gdb; its
  timings are meaningless. It belongs under a debugger, never a profiler or benchmark.
- **A device architecture other than `$NSIGHT_CUDA_ARCH`** (the `nsight-run` build contract) fails to
  launch or JIT-compiles at first run, polluting the first timing.
