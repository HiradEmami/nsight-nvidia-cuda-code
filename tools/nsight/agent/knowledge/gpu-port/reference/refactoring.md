# Preparing code to move to the GPU

A preparatory change restructures code without changing what it computes, so that a later
change can move it. Program output is unchanged — the gate is the check — and no GPU code is
added. The language's standard features only; every caller of a changed signature is updated;
the build stays working. The source language's domain has the forms and examples of each.

## When code needs preparing first

1. **Orchestration mixed with compute.** A routine does I/O, communication, allocation, or
   configuration around its hot loop nest. Extract the loop nest into its own routine with
   explicit arguments; the original calls it.
2. **A host-parallel region spanning several calls.** A threaded region (OpenMP or a threading
   wrapper) encloses several calls; the region, not the individual calls, is what a device
   version replaces. Extract the region into a routine.
3. **Host code between parallel nests.** Communication, I/O, or library calls sit between two
   independent loop nests. Extract each nest into its own routine so each can move.
4. **Loop dimensions split across caller and callee.** A driver loops over one or two
   dimensions and calls a routine that loops over the rest (see "Strided blocks" below). The
   target is the level that owns all the grid dimensions.
5. **Code that reads its enclosing scope.** A routine nested in another, or bound to an object,
   reads variables it is not passed. Move it where it can be called on its own, with every
   variable it uses as an explicit argument.
6. **Structured data that cannot be flattened.** A routine's hot loop reads fields of an array
   of records, a deeply nested component, or a polymorphic object. Usually the fields can be
   passed as separate arrays at the call site; when they cannot, extract an entry point that
   takes flat arrays.
7. **Too little exposed parallelism.** The routine is callable, but its loop nest maps poorly
   to the device: the only parallel dimension is short, a scalar carried across iterations
   serializes the loop, the wide independent dimension is innermost and strided, or bounds are
   triangular. Apply a transform from "Exposing parallelism" below.
8. **A routine too long to move in one change.** Split it along its natural phases — the
   separate loop nests or process stages inside it — into subroutines called in the same
   order, with the local arrays the phases share passed as explicit arguments. Each split is
   its own change, gated for unchanged output.

## Strided blocks

When a driver loops over outer dimensions and calls a callee per point or per column, a
device version of the callee alone gets a fraction of the parallelism per launch. Restructure
so one routine owns all the dimensions: the driver loops over blocks of the outer dimensions
with a `stride`, and passes the callee the declared bounds of each array and the loop bounds of
the block, so the callee loops over every dimension itself. With `stride = 1` the CPU behaviour
is the original. A device version replaces the whole driver loop with one kernel over the outer
dimensions (and the inner one, where independent); the callee becomes a device routine called
per thread.

## Exposing parallelism

| Transform | When | Effect |
|---|---|---|
| Loop interchange | the large independent dimension is innermost and strided | moves it outward to carry threads |
| Loop fission | a nest mixes an independent part with a recurrence | the independent part becomes its own parallel loop; only the recurrence stays sequential |
| Loop fusion | many small loops over the same index, each a launch, or one loop writing an array the next reads | one loop, one launch, more work per launch, fewer transfers; the passed array stays in registers instead of crossing device memory |
| Scalar expansion | a scalar written then read across iterations | a per-iteration value or small per-point array; iterations become independent |
| Rectangular bounds | triangular or data-dependent inner bounds | padded or hoisted bounds so loops collapse into one iteration space |
| Local layout change | the contiguous dimension is not the one threads should vary along | a packed working copy inside the routine; a global transpose touches every access in the code |

## Extracting a compute routine

The extracted routine takes every array and extent it uses as an explicit argument, holds no
I/O, and lives where a test program can call it; the original routine keeps its signature and
calls it between its orchestration. The extracted routine can then be translated, tested in
isolation against the original, and moved.

## A flat entry point for structured callers

When the caller holds data in records or objects and their fields cannot simply be passed, a
flat entry point takes every array, every extent, and every non-default lower bound explicitly.
The original keeps its signature and calls the flat entry point with the fields.
