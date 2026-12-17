# Partial ports and data residency

Moving compute to the GPU pays only when the data the moved code touches stays on the device
between uses. An in-place port proceeds one region at a time, so most intermediate states have
some of a coupled computation on the device and the rest on the host. Those states are usually
slower than the all-CPU original, and the slowdown is a property of the partial state, not of
the moved code. A port onto a device framework holds its data on the device from its first
slice; a widening that reads or writes host data every step — I/O, or an operation the framework
runs on the host — brings the same cost back.

## Why a partial port regresses

A region that reads and writes arrays the unported code also touches pays, on every call, for
moving those arrays to the device and back (or, on coherent and managed-memory systems, for
page migration and synchronization in their place). A time-stepping code calls each region
every step, so the transfer cost repeats with the step count. Per-launch overhead adds to it:
a loop nest that took microseconds on the CPU becomes a launch plus a synchronization.

The cost falls as neighbouring regions move: two adjacent regions on the device exchange
their shared arrays in device memory, and the transfers between them disappear. A region
pays off when the arrays it touches are device-resident across the calls around it — either
because everything that touches them between steps is on the device, or because the arrays
are made resident once (allocated in device or managed memory, or mapped for the duration of
the time loop) and only the data the host genuinely needs comes back.

The usual trajectory is therefore a J-curve: whole-step time rises as regions move, then falls
below the original once enough of the step is on the device that transfers stop dominating.
Codes whose hot regions are independent (little shared data, called once) do not have the dip.

## Recognizing residency cost in a measurement

The mechanism shows in the timeline, and a verification of a slower port step names it from
there rather than asserting it:

- Host↔device copies (`cudaMemcpy*`, managed-memory page faults/migrations) inside the step,
  sized like the region's arrays and repeating every step.
- Synchronization stalls around each call to the ported region; GPU idle between short
  kernels while the host runs unported code.
- Kernel time for the ported region small relative to the transfer and synchronization time
  around it.
- On managed memory, CPU-side page-fault time in the unported code that touches the same
  arrays.

A slowdown whose time sits in the kernels themselves (the device code is slower than the CPU
code it replaced, transfers negligible) is a different mechanism: an inefficient kernel or a
region with too little parallelism for the device. That is a property of the port, not of the
partial state.

## Judging a regressing port step

A port step that stays correct and runs slower is evidence about how much of the coupled
computation is on the device, not by itself evidence that porting this code is a dead end:

- **Residency cost, with more of the coupled computation still on the host** — addressable:
  the cost disappears as neighbouring regions move or as the shared arrays are made resident.
  The direction stays open.
- **Residency cost after the arrays are already resident and the neighbours ported** — the
  transfers should be gone; if they are not, something still moves data every step (a host
  read of a device array, an unported touch in between). Addressable, and the measurement
  names where.
- **Kernel time itself slower than the CPU code, transfers negligible** — the device code is
  the cost. Addressable when the kernel can be restructured (more parallelism, coalescing — the
  cuda domain's territory once the code is on the device); intrinsic when the region exposes
  too little parallel work for the device at the problem sizes the code runs.

A string of port steps that each regress is consistent with progress when each step moves
more of the coupled computation and the regression is residency cost. It is not consistent
with progress when the steps move unrelated regions, none of which can share residency with
another, or when the per-step regression grows without the ported fraction growing.

## A declared port arc

A port of a coupled region spans several cycles, and its payoff arrives at the end. Its
proposal declares the arc it starts or continues in the proposal's `ARC` block, so the steps are
judged against the plan rather than against the previous checkpoint alone. For a port:

- `ARC` names the region being moved, e.g. "time-step dynamics: tendencies + small step".
- `ARC_STEP` says what this step moves.
- `ARC_EXPECT` gives the whole-step direction expected at this step and its cause, e.g. "slower
  than checkpoint: shared arrays U,V,W,T still round-trip to host each step until step 4 makes
  them resident".
- `ARC_PAYOFF` names the step at which the port is expected to beat the checkpoint and why: the
  step that makes the shared arrays resident.

Each proposal in the arc carries the block beside the PORTED block (see
`/usr/local/share/nsight/knowledge/gpu-port/targeting.md`), so the arc's history is the sequence of
its proposal documents. Each step is verified for correctness and measured; the measurement says
whether the step behaved as declared (the regression is the named residency cost, of roughly the
expected size), and the arc is abandoned — not extended — when a step contradicts its
declaration or the payoff step arrives without the payoff. An arc's steps are the recovery steps
of one direction; a new arc on unrelated code is a new direction.

## Making a step not regress

The alternative to an arc is a step that does not dip: move a region whose arrays can be made
resident on their own, or bracket the moved region so its data stays on the device across the
time loop and only the values the unported code reads come back. A region with a narrow
interface — little data crossing it relative to the work inside — is the natural first move. A
larger first step costs more per cycle and avoids the dip; a smaller one is easier to get right
and dips. Which is better depends on how coupled the code is; the measurement after the first
step shows which situation the code is in.
