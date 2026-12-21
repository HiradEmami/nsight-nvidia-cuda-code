# CUDA interpretation gotchas

- **Occupancy is a means, not a goal.** High occupancy hides latency; it does not by itself
  make a kernel faster. A kernel can sit at 100% occupancy and be memory-bound, or be fast at
  low occupancy. The binding limiter (ncu's verdict) is what to optimize, not occupancy for
  its own sake.
- **Achieved vs theoretical.** ncu's "achieved" metrics are what happened; "theoretical/peak"
  are the device ceiling. The gap between them is the opportunity, not a defect.
- **The binding-limiter classification** (memory-bandwidth-bound / compute-bound /
  latency-bound) comes from ncu's own verdict — read it from the artifact (a profile-analysis skill's summary of the `.ncu-rep` when one is installed, or
  `ncu --import <rep> --page details`), not from a label alone. Utilization, stall reasons, and occupancy are the evidence behind it. This verdict is
  a *kernel-interior* signal: it is what to optimize once altitude analysis has placed the time
  inside a full kernel. The *altitude* signals — the dispatch gap from the nsys timeline, and
  waves per kernel — come first (`/usr/local/share/nsight/knowledge/cuda/altitude.md`).
- **The bound from Speed of Light.** Memory Throughput near peak and above Compute (SM)
  Throughput is memory-bound; the reverse is compute-bound; both well below peak is neither
  (latency or fill). A kernel-interior move helps only when it attacks the named bound — fewer
  bytes for memory, fewer instructions for compute. A move credited to the bound reports both
  percentages for the kernel on both sides; without them the credit is `judgment`-level.
- **Duration decides, not the percentages.** A kernel that does less work can get faster while
  its throughput percentages fall. Judge the change on kernel and objective time; the
  percentages explain it.
- **A failed profile has no verdict.** An ncu call that errored or captured no kernels yields
  no metrics; describe no limiter or bound from it.

## Changes with their own checks

Read the file for a change of that kind before proposing, measuring or judging it; each holds its
evidence and the adversary's verdicts:

- changes device code — its memory accesses, shared memory, synchronization, atomics, or a device
  buffer's lifetime or stream ordering: the compute-sanitizer run in
  `/usr/local/share/nsight/knowledge/cuda/reference/sanitizer.md`;
- fuses kernels: `/usr/local/share/nsight/knowledge/cuda/reference/fusion.md`;
- claims a phase got faster, or rests on phase time:
  `/usr/local/share/nsight/knowledge/cuda/reference/attribution.md`;
- adds NVTX ranges: "Checking the change" in `/usr/local/share/nsight/knowledge/cuda/instrumentation.md`.
