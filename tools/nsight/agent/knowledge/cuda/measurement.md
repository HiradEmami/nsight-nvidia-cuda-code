# CUDA measurement knowledge

## What counts as an authoritative speedup

- **The session's bench metric**, when `commands.bench` prints one, is the claim's value:
  both sides like-for-like (same input, same substrate (`<kind>:<gpu>`), interleaved in one
  job), from runs with no profiler attached.
- **nsys wall-clock** — the timed region's NVTX range, or the kernel and pipeline durations, on
  the timeline — is the value when there is no bench metric, and the evidence of where the time
  moved when there is.
- **ncu per-iteration timings are not a speedup.** During ncu's serialized multi-pass replay
  the bench binary's printed `ms/iter` runs many times slower than normal (the factor depends
  on the sections collected and the kernel count). ncu data is for bottleneck classification
  and roofline, not wall-clock comparison.

## A performance claim needs a collected nsys rep

This binds a claim whose `claim.kind` is `objective`. A `correctness`-only claim
is exempt; its evidence is the gate.

- Collect a `.nsys-rep` of both sides in the measuring job and list it in the record's
  `artifacts`.
- Report the timeline's kernel/pipeline durations beside a bench number; a bench delta the
  timeline does not show is an anomaly to name in the analysis.
- Never take the number from any other printed timer (one the change or the verification
  added, a harness other than `commands.bench`) or from an ncu rep.
- If no `.nsys-rep` can be collected on this substrate, report the measurement failure — no
  number without one.

## Measurement hygiene

- Kernel launches are asynchronous — a timer read before `cudaDeviceSynchronize()` (or an
  event bracket) measures launch overhead, not execution.
- The first launch pays one-time costs (context init, module load, JIT); steady-state runs
  are the ones that count.
- Total timed work must far exceed per-launch overhead (~µs), or wall-clock is dominated by
  launch latency.
- Clock throttling (`nvidia-smi -q -d CLOCK`) can look like a regression on longer runs — the
  GPU downclocking (thermal/power), not the code.
- Run order biases a comparison inside one job. An unlocked GPU starts each job at an idle
  clock and ramps up over the first runs, and an ncu replay leaves clocks and caches in a
  state the next run inherits. Take every nsys capture before the job's first ncu, run the
  sides interleaved as the verify role's comparison rule says, and record, in the job, the SM
  clock beside each run (`nvidia-smi --query-gpu=clocks.sm --format=csv,noheader`). A comparison from one
  capture per side, in a fixed order, is not a measurement of the code.

## Comparison validity

A candidate is compared against the current checkpoint, not the previous candidate. A valid
comparison requires baseline and candidate profiled on the **same substrate** (`<kind>:<gpu>`)
— a comparison across GPUs is not a valid speedup. The same holds for a limiter verdict: an ncu report from
another GPU, or from a standalone harness instead of the program, does not describe the
kernel's cost in this program on the session's GPU.

Device memory layout moves kernel time on its own: adding, removing or reordering a device
allocation shifts where buffers land, and a kernel with byte-identical SASS can change by
10% or more. Diff the kernel's SASS (`cuobjdump -sass`) between the two builds before
crediting or blaming a code change for a delta; when the SASS is identical, the delta is not
the kernel's code.

A comparison's interleaved rounds give its noise, as each side's spread. An A/A control (one
commit as two sides) adds evidence only for a difference within about twice those spreads.

## Reading an nsys timeline

Use a profile-analysis skill when one is installed, else `nsys stats` and the SQLite
export, to compare per-kernel GPU time, launch geometry, and dispatch/idle gaps. Both handle
SQLite joins and overlapping streams. Waves per kernel come from ncu
(`launch__waves_per_multiprocessor`) or an occupancy calculation
(`/usr/local/share/nsight/knowledge/cuda/altitude.md`), not from nsys.
Attribute the objective using its timed operation and warm/cold regime; whole-program
idle fractions or kernel-only durations do not explain a differently scoped measurement.
A dispatch gap over ~30% of span indicates launch/sync overhead as the primary bottleneck.
A step's GPU time is its NVTX range projected onto the GPU (`nsys stats -r
nvtx_gpu_proj_sum`), not the range's host duration, which ends before kernels it launched.
For kernel-internal limiters, read the `.ncu-rep` with a profile-analysis skill when one is installed, or `ncu --import` (no SQLite export);
nsys cannot see inside a kernel.

A report opens only in a tool at least as new as the one that wrote it; the `nsight-run` skill's
**Tools** says when a capture needs its export taken in the job.
