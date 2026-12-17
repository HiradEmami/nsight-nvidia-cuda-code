# Correctness of moved compute

The repository's gate decides whether a change is correct; the facts below are about what the
gate can and cannot see when compute moves, and how to get evidence closer to the moved code.

## The reference is the original

Every port is checked against the original code. A device version checked only against a CPU
translation is checked against something that may share its mistake; a check between two
translated paths confirms nothing about either. When a region goes through an intermediate CPU
translation, both it and the device version are compared against the original, and the
comparison between them localizes a failure:

| device vs original | CPU translation vs original | the defect is in |
|---|---|---|
| fails | passes | the device code |
| fails | fails | the translation (fix it first) or the build |
| passes | fails | the CPU translation regressed |

## A focused test per moved region

The whole-program gate is the arbiter, but it is far from the moved code: a long run blurs a
small error, and a chaotic model amplifies roundoff until a correct and an incorrect change
look alike unless the gate was calibrated for exactly that. A test that calls the original
region and the port on the same inputs and compares their outputs is closer evidence:

- **Main in the original language.** The test program is written in the original language; it
  calls the original routine directly and the port through the same interface the production
  call site uses, so the interface layer is under test too.
- **Real inputs.** Inputs that resemble the run exercise the code paths the run exercises.
  Random values in `[0,1)` rarely do in physics code — a temperature of 0.3 K, a pressure of
  0.7 Pa, a mixing ratio of 0.5 take branches the model never takes and skip the ones it does.
  The dependable source is the program itself: dump the region's input arguments (and its
  outputs, for the reference) at its call site during a real run of the gate or benchmark
  workload, at a time when the processes the region implements are active, and replay them in
  the test. A capture point behind a build switch or an environment variable leaves the
  production path untouched.
- **Each output compared**, with the comparison described below. Inputs the routine modifies
  in place are copied before each call so both implementations start from the same state.
- The test lives in the repository beside the port and runs in the verification of the cycle
  that adds or changes the port.
- **A moved helper is tested on its own,** against the original helper, over a range that
  includes the inputs a run rarely produces: negative values, values past the extents, the
  wrap-around of a periodic index (`i` from `-10` to `n+10`). A helper's defect at those inputs
  reads valid memory at the wrong place.

**A replay at the call site** is the cheapest form of this test. Behind a check switch, the
production call site snapshots the region's inputs, runs the device version, runs the original
on the snapshot, and reports the comparison for every output (count over tolerance,
worst difference and its location), for a fixed number of calls. It needs no capture files or
separate program, and it sees exactly the inputs, bounds and tiling of the real run. Off by
default; the production build never carries the check switch.

## What the gate cannot see

A gate passes a port of any term its inputs leave inactive. Before relying on the gate
for a moved region, read the gate cases for what reaches the region:

- **Zero coefficients.** A term multiplied by a parameter that is zero in every case — a
  coefficient field left at zero, a source term whose switch is off — is never compared.
- **Counts of one.** A loop over fields, components or tiles that runs once in every case hides
  indexing that is wrong only from the second iteration.
- **Boundaries the cases do not use.** A boundary-condition branch no case selects is never run,
  nor are the edge rows and columns it owns.
- **Margin.** A small numerical defect — a wrong constant in a transcendental, a dropped term in
  a sum — can stay within tolerances calibrated for roundoff.

When a region's change reaches code the gate does not exercise, the focused test or replay
drives that code: an input with the coefficient set, a second field, the boundary branch
selected. The project's own tests and CI configuration often hold a maintained case that
already does; it is the first place to look. It is the evidence for that code in that cycle,
and the proposal names it in its `CHECKS:` line. A perturbation build — the port deliberately broken in the term in question —
shows that the test fails when it should; a test that cannot fail is not evidence.

Each such gap is a coverage finding, which a harden cycle closes with a gate case carrying the
input that activates the code. A focused test already written, with the perturbation that
showed it can fail, is most of that case and its witness. A replay at the call site lives in
the code behind its check switch, so it lands in a refactor cycle first (output unchanged with
the switch off); the harden that follows adds the gate case that turns it on.

`/usr/local/share/nsight/knowledge/gpu-port/reference/comparison.md` has the comparison design
in detail.

## How close is close enough

Bit-identical results are not expected once code moves: the order of floating-point
operations, fused multiply-add contraction, and the math library differ between compilers and
between CPU and device. What distinguishes a correct port from a wrong one is the
pattern of the differences, not their absence.

- **Measure relative to the field:** a weighted mean absolute difference over the field
  (Σ|a−ref| / Σ|ref|) as the primary statistic, the worst element and its location, and the
  count of elements over an element-wise tolerance — never a single global sum, which can hide
  cancelling errors.
- **Scale tolerances to precision.** Double: about 1e-12 relative on the mean statistic.
  Single: about 1e-6, and element-wise differences of 1e-5 to 1e-4 relative are ordinary for
  transcendental-heavy code. The device's `expf`/`powf`/`logf` and the host's differ by a few
  units in the last place, and two compilers differ the same way on the CPU (gfortran against
  g++ or nvcc, for one), so a CPU translation of single-precision physics is not expected to
  match its original exactly either. A CPU translation built by the same compiler family, with
  no reordering, agrees far more tightly than a device port; an exceedance there points at the
  translation (an index, a precision, a loop order) before roundoff.
- **Thresholds amplify last-bit differences.** Physics code branches on thresholds — a
  saturation test, `if (q > qmin)`, a temperature crossing freezing, a `max(x, 0.)` limiter.
  When a value sits within roundoff of a threshold, the two implementations take different
  branches and that one element differs by a large amount, while its neighbours agree. Such
  outliers are isolated (scattered single points, no spatial structure), few, and located
  where the thresholded quantity is near its threshold; they do not grow with problem size.
  They are expected and are not by themselves a defect — and they are why element-wise
  tolerances alone cannot gate physics code.
- **Defects look different.** Any NaN or Inf; differences in a contiguous run, a face, a
  stride, a boundary row or column (indexing, halo, bounds); differences concentrated where the
  field is largest; a count of differing elements that grows with problem size, iteration
  count, or thread count (races and indexing scale; roundoff and threshold flips do not); a
  failure of the mean statistic. These are bugs regardless of the element-wise numbers.
- **Exactly zero difference deserves suspicion.** For elementwise work with no reordering,
  identical results are possible; for anything with reductions, transcendental functions, or a
  different compiler, a difference of exactly zero usually means both sides ran the same code —
  the reference dispatched to the port, or the switch never reached the compiler. Say
  which case applies.

## Evidence the device code ran

A program that builds and passes its gate may still run the original path: the switch did not
reach a compiler, a dispatcher fell back to the host body, or a build tree from another
configuration was linked. Positive evidence that the device code executed is a device-ran
marker printed from inside the device implementation and seen in the run's output, or kernel
launches in an nsys timeline. A passing gate on a device configuration without such evidence
has not verified a device port.

- On a directive route (OpenACC, OpenMP offload) or a portability layer (Kokkos), the routine
  that prints a marker is host code: it prints in a build where the directives compiled as
  comments or the layer ran on its host backend. There the evidence is launches, a probe
  evaluated inside the device region, or the layer's report of its execution space
  (`/usr/local/share/nsight/knowledge/gpu-port/reference/directives.md`,
  `/usr/local/share/nsight/knowledge/cpp-gpu/reference/kokkos.md`).
- A marker on standard output changes the program's output. A gate that compares output as
  text fails a correct port; a gate compares the data it extracts from the output, numerically,
  against outputs captured from the untouched original.
- In an MPI program the marker prints on one rank, through the program's existing rank query.

## Device-code defects

`compute-sanitizer` finds defects a matching result can hide. A port step runs `memcheck`
(out-of-bounds and misaligned accesses) and `initcheck` (reads of device memory before the copy
or kernel that fills it); `racecheck` only when the moved code uses shared memory, `synccheck`
only when it has barriers or warp-level synchronization. Run them on the smallest workload that
launches the moved code, at a problem size the block size does not divide evenly, so a missing
bounds check reads out of range, and confine them to the moved kernels
(`/usr/local/share/nsight/knowledge/cuda/reference/sanitizer.md`).

Common device-code defects: a grid that over-runs the compute extent; a host pointer passed to
a kernel (a host array that was never made device-accessible); reading device results before
synchronizing; a thread-local scratch array sized by a compile-time constant smaller than the
vertical extent; a reduction implemented with unsynchronized writes; a boolean of the original
language read with the device language's representation.
