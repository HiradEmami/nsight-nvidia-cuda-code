# Measuring a program as it moves to the GPU

## The objective is whole-program time

The benchmark's whole-step (or whole-run) time on its workload is the measure of a port step. A
region's own kernel time says how well the moved code runs; it does not say whether the program
got faster, because the cost of a partial port is mostly outside the kernels — transfers,
synchronization, page migration, launch overhead
(`/usr/local/share/nsight/knowledge/gpu-port/residency.md`). A port step's claim is the
whole-program time against the checkpoint, with the region's kernel time and the
transfer/synchronization time reported beside it as the explanation.

## Profiling a CPU program

Before any code is on the device there are no kernels; the evidence is where CPU time goes:

- `nsys profile --trace=nvtx,osrt` (CPU sampling is on by default for a launched program) or
  `perf record -g` on the benchmark command, read as
  inclusive time per routine under the time-step loop. A sampling profile needs enough samples
  — a run of seconds, not milliseconds — and a workload shaped like the real one.
- Time outside compute is visible too: system time, page faults, memory allocation and
  zeroing, I/O. A large share there is CPU-side work the device will not help with.
- NVTX ranges around the time-step loop and the major phases inside it (added once, as their
  own change, so later profiles attribute time to the same named regions) make later device
  timelines comparable with the CPU baseline.

## Profiling a partial port

Once kernels exist, `/usr/local/share/nsight/knowledge/cuda/measurement.md` governs the device
side; read it before measuring a step that runs kernels. Its sections that apply: "What counts
as an authoritative speedup", "A performance claim needs a collected nsys rep", "Measurement
hygiene" (every nsys capture before the job's first ncu, the SM clock beside each run) and
"Comparison validity" (the same substrate; a delta on byte-identical SASS is layout, not code).
For a port step, read from the timeline, through a profile-analysis skill when one is installed,
or `nsys stats`:

- whole-step time — the bench metric when `commands.bench` prints one, otherwise the time-step
  loop's NVTX range — the objective;
- the moved region's kernel time;
- host↔device copy time and count inside the step, and managed-memory page faults or
  migrations;
- synchronization and idle gaps around the moved region;
- the CPU time remaining in unported code.

These are what tell a residency-cost regression (transfers and gaps around a cheap kernel)
from an inefficient kernel (kernel time itself large) — the distinction the adversary's
judgment of a slower port step turns on.

## Comparing like with like

- The checkpoint and the candidate run the same workload with the same thread count, pinning,
  and build flags apart from the change. A CPU baseline that uses several threads is compared
  against the port with the same host threading.
- The program's own per-step timing lines are the claim's value when `commands.bench` prints
  them: they are then the bench metric. Repeated runs and a median make their run-to-run spread
  small. A single run of a
  multi-threaded CPU code on a machine with several core types or cache clusters can vary by
  tens of percent.
- The first steps of a run carry start-up cost (allocation, first-touch of memory, device
  context creation, first kernel load); steady-state steps are the ones that count.
