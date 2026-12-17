# Planning moves from a CPU profile

## Getting the profile

- `perf record -g` and `perf report --children` give inclusive and self time per symbol.
  `nsys profile --trace=nvtx,osrt -o <out> <benchmark command>` records CPU call stacks too
  (sampling is on by default for a launched program); `nsys stats` has no CPU-sampling report,
  so its inclusive and self time come from a query on the sampling tables of the SQLite export,
  which `sqlite3` runs.
- `nsys stats` reuses an existing SQLite export beside the report; after re-profiling to the same
  name, `--force-export=true` regenerates it, or the summaries describe the previous run.
- **CPU sampling needs the kernel's perf events.** In a container or a VM they are often
  blocked: `perf_event_paranoid` above 2, or a seccomp profile that denies `perf_event_open`.
  `nsys status --environment` reports whether sampling is available. A profile with no samples
  from a blocked environment is not a run too short to sample; it goes to the operator as an
  environment fault.
- A sampling profile is only as good as its sample count: a run of a few seconds at the default
  rate gives thousands of samples; a sub-second run gives too few to rank anything. Lengthen
  the run (more steps, a larger grid) rather than trusting a thin profile.
- The first steps include initialization; a profile of a short run over-weights setup.
- A profile file is large and binary; summaries and short query results are what to read, not
  the file.

## NVTX ranges for later comparison

Ranges pushed around the time-step loop body and its major phases make a CPU profile and later
device timelines speak about the same regions. Ranges added as their own change keep later
diffs about the port, not the instrumentation. One range for the repeating unit (the step),
nested ranges for its phases, and one for each region considered for moving. A language without
C linkage reaches `nvtxRangePushA`/`nvtxRangePop` through a small binding, which its domain's
build reference gives.

## What makes a good target

- Loops over grid points or array elements with real arithmetic in the body.
- Iterations independent of each other, or dependent only through a reduction, or along one
  dimension (a column) with the others independent.
- Enough work per call to amortize a launch and synchronization — thousands of grid points or
  more per call, not tens.
- No I/O, allocation, or communication inside the loop nest.

Rough suitability:

| | Signals |
|---|---|
| high | deep loop nests over the grid, large trip counts, no I/O or allocation, independent iterations |
| medium | reductions, per-iteration scalar temporaries, moderate trip counts, one sequential dimension |
| low | I/O or communication in the loop, irregular control flow throughout, recursion, small trip counts |

Not targets: routines called only from inside another target's loops (they become device
routines of that target), I/O, initialization and teardown, pure dispatch wrappers.

## Walking the call tree

From each hot routine in the profile:

1. Does this routine's loop nest cover the grid dimensions? If yes, it is the candidate.
2. If its caller owns some of the grid dimensions in a loop around the call, walk up: the
   caller is the candidate, and this routine becomes a device routine of it (with a strided
   block preparation if the dimensions need regrouping).
3. Callees invoked inside the candidate's loops become device routines.
4. Two hot routines neither of which is called inside the other's loops are independent
   candidates.

Pick one level per loop hierarchy — not every routine in a call chain that contains a loop.

## Callability

A candidate must be callable from a separate test program: reachable from another compilation
unit, with every input and output as an explicit argument (no enclosing-scope or private global
state it cannot be handed), and without structured data it cannot be given as flat arrays. A
candidate that is not callable gets a preparatory change first
(`/usr/local/share/nsight/knowledge/gpu-port/reference/refactoring.md`, and the source language's
forms in its domain). A preparation that would be disproportionately large is a reason to pick
a different candidate.

## Moving a whole coupled computation

When the hot code is one tightly coupled computation — a time-step whose phases all read and
write the same state arrays — moving any one phase pays residency cost until most of them move.
Plan it as an arc (`/usr/local/share/nsight/knowledge/gpu-port/residency.md`): the order that makes
the largest shared arrays resident soonest, the phase whose move is expected to turn the
whole-step time around, and the preparatory changes each phase needs. Physics-style processes
that read state, compute a tendency or an update per column, and write it back are usually more
separable than dynamics-style stencils that exchange neighbour values between every sub-step.
