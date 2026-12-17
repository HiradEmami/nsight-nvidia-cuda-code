# Choosing what compute to move to the GPU

The objective is the program's speed; moving code to the GPU is a means to it. A move is worth
proposing when the evidence says the moved code holds enough of the runtime, exposes enough
parallel work for the device, and can have its data kept on the device (see the residency
knowledge). Code that is cheap, serial, or called with tiny extents stays on the CPU however
portable it is.

## The shape of the port

A port is in place, region by region inside the running program, or onto a device framework, as
new code beside the original (`/usr/local/share/nsight/knowledge/gpu-port/strategies.md`). The
project's evidence decides which: a device framework its maintainers already build on, and how
much of the computation that framework already provides. The first porting proposal names the
shape in its `PORTED` block, and later proposals carry it.

## Start from where the time is

A CPU program has no kernel timeline, so the baseline's evidence is a CPU profile: a sampling
profile (`nsys profile --trace=nvtx,osrt`, which samples a launched program by default, or
`perf record -g`) of the benchmark workload, read as inclusive time per routine down the call
tree from the time-step loop. The routines that hold the time,
and the call paths to them, are the candidates. A profile of a workload too small or too short
to resemble the real one ranks the wrong routines; the benchmark command's workload is the one
that counts.

Read inclusive time at the level of a loop nest over the grid, not of a leaf routine. Two
shapes recur:

- **A driver loops over one dimension and calls a routine that loops over the others** (a
  column routine called per horizontal point, or a 2-D routine called per level). The target is
  the driver level that covers the whole grid; the callee becomes a device routine called from
  inside the kernel. Porting the callee alone launches a kernel per call with a fraction of the
  parallelism.
- **One routine holds a whole grid sweep** — the routine is the target.

Walking the call tree, scoring candidates, and when a caller/callee split needs restructuring
first: `/usr/local/share/nsight/knowledge/gpu-port/reference/planning.md`.

## A target has to be movable

In place, before a routine can move it has to be callable on its own, with explicit arguments:
reachable from a separate compilation unit, not reading variables of a scope that encloses it,
not dependent on global state it cannot be handed, not taking structured data whose fields
cannot be flattened to arrays. The source language's domain names the forms these take. Code
that is not movable needs a preparatory change first — extract the loop nest into a routine with
explicit arguments, separate I/O or communication from the compute, split a nest that mixes a
recurrence with independent work. That change is a proposal of its own, verified like any other,
and its value is that the next move becomes possible. The patterns are in
`/usr/local/share/nsight/knowledge/gpu-port/reference/refactoring.md`.

Onto a framework, what matters is which of the target's operations the framework already
provides; the rest are new operations written in it, each checked against the original on
captured inputs.

## Units of work that fit a cycle

A cycle applies one change and gates it. Units that fit:

- **Preparing a target** — one refactor that makes a region callable or exposes its
  parallelism (`intent: refactor`). Program output must not change.
- **Porting a target** — one region moved, behind a build switch that still selects the
  original. When the device code is in another language than the original, optionally
  preceded by a separate cycle that translates it to that language on the CPU first, which
  catches translation errors before device errors.
- **Making data resident** — allocating shared arrays on the device or in managed memory,
  mapping them across the time loop, removing per-call transfers.
- **Moving a helper** — a small routine called from inside a target, made callable on the
  device.
- **Onto a framework: the first slice** — the smallest case the new code runs end to end,
  compared against the original program's outputs on the same inputs.
- **Onto a framework: widening** — one more case, equation, boundary condition or option the
  new code covers, checked the same way.

A porting proposal's `CHECKS:` names the replay of the region against the original, and the
input that drives any code the gate cases leave inactive (a zero coefficient, a count of one,
an unused boundary branch). "What the gate cannot see" in
`/usr/local/share/nsight/knowledge/gpu-port/reference/correctness.md` lists them. `CHECKS:` also
names the compute-sanitizer run `/usr/local/share/nsight/knowledge/cuda/reference/sanitizer.md`
gives a port step. Verify runs exactly what `CHECKS:` names. When the same inactive code lies
under several regions still to move, or a rejected port of it is waiting to be re-landed,
closing the gap first with a harden cycle makes the gate see it for every one of those moves.

A routine of many hundreds or thousands of lines does not fit one cycle. It is split first —
preparatory cycles that cut it into subroutines along its natural phases (the separate loops
or process stages inside it), each gated for unchanged output — and the pieces then move one
per cycle, the first piece usually the most expensive one. A long routine whose phases share
many local arrays carries those arrays as explicit arguments between the pieces.

## Order

- A callee runs on the device before a kernel that calls it can be built; a preparatory change
  precedes the move it enables.
- Within a coupled computation, move in the order that keeps the most data resident soonest —
  regions that exchange the largest arrays every step together or adjacently — and declare the
  arc (`/usr/local/share/nsight/knowledge/gpu-port/residency.md`) when the payoff needs several
  steps.
- Independent hot regions can move in any order; the one holding the most time first.
- Onto a framework, the first slice is the thinnest path through the benchmark's own
  computation, and widening goes toward the benchmark case, so the arc's payoff — the benchmark
  run on the new code — comes as early as the coverage allows.

## When not to move code

- The region's share of runtime is small: a perfect port of a region that is a fraction f of
  the step bounds the whole-program speedup at 1/(1−f).
- The region is called with extents too small to occupy the device, or its work is inherently
  sequential.
- The time is not in compute: I/O, communication, memory allocation and page-fault churn,
  serial setup. These are CPU-side changes and may be the better move.
- The device already runs most of the step and the remaining time is in the device code; that
  is optimization of existing GPU code — the cuda domain.

## What has moved: the PORTED block

A proposal in a port domain carries, in its proposal document, the state of the port as of the
checkpoint it builds on:

```
PORTED:       shape: in place | onto <framework>
              in place: <one line per region that has changed: region — file — state — commit>
                states: prepared / translated on CPU / on device / data resident
              onto a framework: <what the new code covers — cases, equations, options — and
                what it does not yet; the commit of each widening>
```

The block is written from the tree and the accepted commits, not copied from an earlier
proposal: `git log` on the checkpoint names what each accepted cycle moved, and the build
switches compiled into the checkpoint show which ports are live. The previous cycle's
proposal document (the latest `.nsight/summaries/*-propose.md`) holds the last block, and a
proposal that disagrees with it says what changed. The sequence of proposal documents is the
port's history; there is no separate ledger file. Regions that do not pay are not listed —
the block records what moved, not a plan to move everything.

A proposal that is a step of an arc also carries the `ARC` block beside it
(`/usr/local/share/nsight/knowledge/gpu-port/residency.md`).
