# CUDA optimization altitude

Altitude is the level you attack the problem at, chosen **before** any technique. Locate it
every cycle — the right altitude shifts as the pipeline changes, and a win at one altitude
often opens the next. A technique applied at the wrong altitude wastes the cycle no matter how
well it is executed.

## Locate the altitude before the kernel interior

Read the pipeline shape before reaching for a kernel-internal verdict. Three numbers place the
altitude:

- **Per-kernel time share** and the **dispatch/idle gap**, from the nsys timeline — summarized
  by a profile-analysis skill when one is installed, or `nsys stats` and the SQLite export.
- **Waves per kernel** for the hot kernels: the blocks launched ÷ (SMs × blocks resident per
  SM). ncu reports it as Launch Statistics "Waves Per SM" (`launch__waves_per_multiprocessor`,
  in the default section set). Without a profile, compute it: the resident blocks per SM follow
  from the kernel's registers and shared memory (`cuobjdump --dump-resource-usage`) and block
  size against the device limits, or from `cudaOccupancyMaxActiveBlocksPerMultiprocessor`. nsys
  reports grid and block sizes (`cuda_gpu_kern_gb_sum`), not waves.

They place it:

- **Dispatch/idle gap > ~30% of span** → the machine is waiting between kernels, not computing.
  The bottleneck is the *pipeline*, not any kernel. Go to the pipeline altitude.
- **Hot kernels at waves < 1** → fewer blocks than the machine holds at once, so SMs or block
  slots sit empty for the kernel's whole duration. Look up an altitude (pipeline or algorithm)
  first.
- **Hot kernels between 1 and 2 waves** → the machine is full except in the last, partial wave.
  With W waves and a nonzero fractional part f, the tail leaves block slots idle for up to
  (1 − f) ÷ ⌈W⌉ of the kernel's time. Weigh that tail against the interior before tuning the
  interior; a grid-stride or persistent kernel runs at about one wave by design and has no tail.
- **Hot kernel at waves ≥ 1 with a small gap and a small tail** → the machine is full and busy
  on one kernel. This is where kernel-internal work pays off — drop to `ncu` for the limiter.

Descend to the kernel interior once the machine is full and the time is inside a kernel. ncu
sees stalls and occupancy; it cannot see that the kernel was the wrong thing to optimize.

## The three altitudes

**Algorithm — am I computing the right thing?** The highest-leverage and most-overlooked level.
For standard ops (dense GEMM, batched conv, FFT), a well-tuned NVIDIA library call almost always
beats a custom kernel — settle library-vs-custom before writing a kernel. Also here: doing less
work, a better-complexity algorithm, computing at lower precision when the gate allows.

**Pipeline — how do the kernels relate?** The productive level whenever the machine is underfilled
or idle between launches, or when kernels pass intermediates through device memory. Techniques:
fuse a producer into its consumer (see **Fusing kernels** below), overlap independent kernels
across streams (fills the machine several small kernels at a time), CUDA graphs (cuts per-launch dispatch cost on a long chain), or restructure the launch
so a kernel spans more blocks. **A pipeline move is a first-class proposal, not a fallback:** when
several hot kernels are each at waves < 1 and sit on one serial dependency chain, the machine is
idle-by-construction — no per-kernel interior fix raises the ceiling, because the ceiling is the
serialization itself. Propose the restructuring directly.

**Kernel interior — within one full kernel, why is it slow?** Registers, occupancy, warp stalls,
memory-access patterns, instruction-level parallelism. Wins here are full-sized **when the kernel
fills the machine** (waves ≥ 1, with a small tail). At waves < 1 a per-warp latency cut still
shortens a serial critical path, but that is a low ceiling — take it only when the higher
altitudes are exhausted, not as the default move.

## Name the bound before choosing a kernel-interior move

A full kernel is limited by moving data, by doing math, or by neither. ncu's Speed of Light
section gives both sides as a percentage of the device's peak: Memory Throughput
(`gpu__compute_memory_throughput.avg.pct_of_peak_sustained_elapsed`) and Compute (SM)
Throughput (`sm__throughput.avg.pct_of_peak_sustained_elapsed`). Read them for the hot kernel
and name the bound in the proposal:

- **Memory** — memory near peak and above compute. Moves that cut bytes moved can help: fusing
  with a neighbour, reusing loaded data, a narrower type the gate allows. Faster math cannot.
- **Compute** — compute near peak and above memory. Moves that cut instructions can help:
  tensor cores, a better algorithm, a library call. Fewer bytes cannot.
- **Neither** — both well below peak. The kernel waits on latency, or underfills the machine.
  Re-check waves, then take ncu's stall and occupancy verdict as the limiter.

The proposal's move attacks the named bound; a move that does not says why. A kernel whose
bound resource is near peak, with no other findings, is near its floor for that algorithm:
further gains need a higher altitude, and with none left that is evidence for `goal-met` or
`no-move`.

## Fusing kernels

Fusing a producer into its consumer saves a launch and keeps the intermediate on chip instead
of writing it to device memory for the next kernel to read back. The bytes are usually the
larger saving, and they pay on a full machine too: a chain of memory-bound kernels at
waves ≥ 1 with no idle gap still writes and re-reads every intermediate. ncu profiles one
kernel at a time and never shows this; read it from the pair on the timeline.

- **Size the round trip.** Writing the intermediate and reading it back costs about
  `2 × intermediate bytes ÷ bandwidth`, at the DRAM bandwidth the producer achieves
  (`dram__bytes.sum.per_second` in its ncu report). When that is a large share of the two
  kernels' combined time and both are memory-bound, the pair is a fusion candidate.
- **Fold the cheap side into the library.** When one side is a library GEMM, convolution or
  FFT, put the elementwise work in the library's epilogue (cuBLASLt epilogues, CUTLASS epilogue
  fusion) or keep it a small separate kernel. A hand-written kernel that replaces the library
  call to absorb it is usually slower.
- **Do not fuse** when the fused kernel needs enough registers or shared memory to drop
  occupancy below either original, when the consumer needs the whole intermediate before it
  starts (a reduction and its broadcast, a sort, anything that needs a grid-wide sync), or when
  the two kernels want different launch shapes.
- **Generated kernels count.** In a directive or standard-parallelism port each parallel loop
  is a kernel; adjacent loops over the same index that pass an array between them are the same
  candidate, fused by merging the loops.

A fusion is checked as `/usr/local/share/nsight/knowledge/cuda/reference/fusion.md` says; a
proposal that credits fewer bytes names the DRAM-bytes measurement of both sides in `CHECKS:`.

## Instrumenting is a move

Altitude is located from where the time goes. When the next proposal depends on *which phase*
dominates or changed — a fusion across phases, a pipeline restructure, a claim that one stage
got faster — and the trace has no NVTX ranges, marking the phases is the
move that makes the next one measurable. It changes no result and costs nothing without a
profiler attached, so it is a refactor, not an advance.

- Mark **phases, not kernels**: the measured region first (the timed loop or solve), then the
  stages inside one step or iteration. A range around every few-µs kernel costs more than it
  tells you; a phase that launches a single kernel needs no range, its kernel name already
  marks it.
- Instrument once, early: every later cycle then attributes time, scopes its profiles, and
  bounds its GPU-metric windows by the same ranges.

## Reconsider altitude after every accepted change

An accepted change alters the timeline: shares shift, a former bottleneck recedes, the dispatch
gap or waves move. Re-read the timeline and re-locate the altitude before the next proposal. Do not
keep applying the same-altitude technique down a list of kernels — a string of kernel-internal
tweaks on an underfilled pipeline is the signature of an altitude that was never re-examined.
